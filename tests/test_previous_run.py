"""Previous run of each model in the clusters (lagged ensemble) and ``detail``."""

from __future__ import annotations

import shutil
from dataclasses import replace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_clusters import RUN, H, _read, _store

from api.app import Settings, create_app
from clusters import config
from clusters.engine import DETAIL_COLUMNS, align_members, cluster_point, read_models
from point.reader import NoRun, RunStore

CFG = replace(config.ClusterConfig(), previous_half_life=12.0, fingerprint="")


def _previous(read, hours, t2m=None):
    """``read`` as the run ``hours`` older (same values unless ``t2m``)."""
    r = _read(
        read.model,
        read.members,
        run=read.run - hours * H,
        step=int((read.times[1] - read.times[0]) / H),
        last=int((read.times[-1] - read.run) / H) + 0,
        t2m=read.series["t2m"][:, :1] if t2m is None else t2m,
        orog=read.orog,
    )
    r.previous = True
    r.age_hours = float(hours)
    return r


# --------------------------------------------------------------------------- config


def test_config_previous_run_section_and_fingerprint():
    base = config.from_dict({})
    cfg = config.from_dict({"previous_run": {"half_life_hours": 12}})
    assert not base.previous_run and cfg.previous_run
    assert cfg.previous_half_life == 12.0
    # Absent (or empty): fingerprint, hence cache and ETag, unchanged.
    assert config.from_dict({"previous_run": {}}).fingerprint == base.fingerprint
    assert cfg.fingerprint != base.fingerprint
    assert cfg.age_factor(0) == 1.0
    assert cfg.age_factor(12) == pytest.approx(0.5)
    assert cfg.age_factor(3) == pytest.approx(0.5**0.25)
    with pytest.raises(ValueError, match="previous_half_life"):
        config.from_dict({"previous_run": {"half_life_hours": 0}})
    with pytest.raises(ValueError, match="unknown key"):
        config.from_dict({"previous_run": {"half_life": 12}})


def test_shipped_config_uses_previous_run():
    assert config.load().previous_half_life == 12.0


# --------------------------------------------------------------------------- weights


def test_previous_run_shares_the_family_weight_by_age():
    pearp = _read("pearp", range(35), last=102)
    arpege = _read("arpege", [0], last=102)
    reads = [pearp, arpege, _previous(pearp, 12), _previous(arpege, 6)]
    a = align_members(reads, CFG, 500.0, start=RUN + 3 * H, end=RUN + 48 * H)
    # One family, weight 1 whatever the number of runs.
    assert sum(m.weight for m in a.members) == pytest.approx(1.0)
    w = {(m.model, m.previous): m.weight for m in a.members}
    assert w[("pearp", True)] / w[("pearp", False)] == pytest.approx(0.5)
    assert w[("arpege", True)] / w[("arpege", False)] == pytest.approx(0.5**0.5)
    assert w[("arpege", False)] == pytest.approx(w[("pearp", False)])
    prev = [m for m in a.models if m.get("previous")]
    assert {m["model"] for m in prev} == {"pearp", "arpege"}
    pe = next(m for m in prev if m["model"] == "pearp")
    assert pe["age_hours"] == 12 and pe["age_factor"] == 0.5
    assert pe["run"] == "2026-12-02T12:00:00Z"
    assert pe["member_weight"] == pytest.approx(w[("pearp", True)], abs=1e-5)
    assert "orog" in pe


def test_without_previous_reads_weights_are_unchanged():
    reads = [_read("pearp", range(35), last=102), _read("arpege", [0], last=102)]
    a = align_members(reads, CFG, 500.0, start=RUN + 3 * H, end=RUN + 48 * H)
    assert all(m.weight == pytest.approx(1 / 36) for m in a.members)


def test_duplicate_member_dropped_only_with_the_same_run():
    ens, ifs = _read("ifs-ens", range(51), step=3, last=144), _read("ifs", [0], step=3, last=144)
    # IFS latest 06z, IFS-ENS latest 00z: the ENS control is a duplicate of
    # the previous IFS (00z), not of the 06z run.
    ifs06 = _read("ifs", [0], run=RUN + 6 * H, step=3, last=144)
    ifs06_prev = _previous(ifs06, 6)
    a = align_members([ens, ifs06, ifs06_prev], CFG, None, start=RUN + 9 * H, end=RUN + 48 * H)
    by = {(m["model"], m.get("previous", False)): m for m in a.models}
    assert by[("ifs-ens", False)]["dropped_members"] == [0]
    a = align_members([ens, ifs06], CFG, None, start=RUN + 9 * H, end=RUN + 48 * H)
    assert next(m for m in a.models if m["model"] == "ifs-ens")["dropped_members"] == []
    a = align_members([ens, ifs], CFG, None, start=RUN + 3 * H, end=RUN + 48 * H)
    assert next(m for m in a.models if m["model"] == "ifs-ens")["dropped_members"] == [0]


def test_clusters_list_previous_members_apart():
    main = _read("pearp", range(35), last=102)
    # The previous run had a warm scenario: its members form their own tube.
    old = _previous(main, 12, t2m=np.full((35, 1), 15.0))
    res = cluster_point([main, old], 45.5, 6.5, CFG, elevation=500.0, end=RUN + 48 * H)
    body = res.body
    warm = next(c for c in body["clusters"] if c["kind"] == "tube")
    assert warm["by_model"] == {"pearp": 35}
    assert warm["members"] == {} and warm["previous_members"] == {"pearp": list(range(35))}
    assert warm["extreme"]["previous"] and warm["extreme"]["run"] == "2026-12-02T12:00:00Z"
    # Probability = the previous run's share of the family weight: 0.5 / 1.5.
    assert warm["probability"] == pytest.approx(1 / 3, abs=1e-3)
    assert "previous_members" not in body["clusters"][0]


# --------------------------------------------------------------------------- reading


def _two_runs(root, model="pearp", members=35):
    rng = np.random.default_rng(3)
    store = _store(root, model, members, list(range(49)), t2m_by_member=rng.normal(3, 1, members))
    shutil.copytree(root / model / "20261203T00Z.zarr", root / model / "20261202T12Z.zarr")
    (root / model / "20261202T12Z.zarr.tmp").mkdir()  # a store being written: ignored
    return store


def test_run_store_previous(tmp_path):
    store = _two_runs(tmp_path)
    run, path = store.previous()
    assert run == RUN - 12 * H and path.name == "20261202T12Z.zarr"
    with pytest.raises(NoRun):
        store.previous(run)
    with pytest.raises(NoRun):
        RunStore(tmp_path / "arome", "arome").previous(RUN)


def test_read_models_reads_previous_runs(tmp_path):
    stores = {"pearp": _two_runs(tmp_path), "arome": RunStore(tmp_path / "arome", "arome")}
    stores["ifs-ens"] = _store(
        tmp_path, "ifs-ens", 51, list(range(0, 49, 3)), t2m_by_member=[3] * 51
    )
    reads, errors = read_models(stores, 45.5, 6.5)
    assert not any(r.previous for r in reads)
    reads, errors = read_models(stores, 45.5, 6.5, previous=True)
    assert list(errors) == ["arome"]  # IFS-ENS without previous run: no error
    assert [(r.model, r.previous, r.age_hours) for r in reads] == [
        ("pearp", False, 0.0),
        ("ifs-ens", False, 0.0),
        ("pearp", True, 12.0),
    ]


# --------------------------------------------------------------------------- detail


def test_detail_rows_raw_values_and_weights():
    cfg = config.ClusterConfig()
    arome = _read("arome", [0], last=51, orog=1000.0, t2m=2.0)
    pe = _read("arome-pe", range(25), last=51, orog=1000.0, t2m=2.0)
    res = cluster_point([arome, pe], 45.5, 6.5, cfg, elevation=500.0, end=RUN + 48 * H, detail=True)
    body = res.body
    assert body["detail_columns"] == list(DETAIL_COLUMNS)
    c = body["clusters"][0]
    temp = c["detail"]["temperature"]
    assert len(temp) == len(body["times"])
    rows = temp[0]
    assert len(rows) == 26
    # Raw value, without the altitude correction of the mean (+3.25 degC).
    assert {r[3] for r in rows} == {2.0}
    assert c["series"]["temperature"]["values"][0] == pytest.approx(5.2, abs=0.1)
    assert rows[0][:3] == ["arome", "2026-12-03T00:00:00Z", 0]
    assert sum(r[4] for r in rows) == pytest.approx(1.0, abs=1e-3)
    # deterministic_boost 3: AROME weighs 3 members.
    assert rows[0][4] == pytest.approx(3 / 28, abs=1e-4)
    assert set(c["detail"]) == {
        "temperature",
        "precipitation",
        "wind_speed",
        "wind_gust",
        "cloud_l",
        "cloud_total",
    }
    hourly = c["hourly"]["detail"]["temperature"]
    assert len(hourly) == len(body["hourly"]["times"])
    assert sum(r[4] for r in hourly[0]) == pytest.approx(1.0, abs=1e-3)
    plain = cluster_point([arome, pe], 45.5, 6.5, cfg, elevation=500.0, end=RUN + 48 * H).body
    assert "detail" not in plain["clusters"][0] and "detail_columns" not in plain
    assert "detail" not in plain["clusters"][0]["hourly"]


def test_api_detail_and_previous_runs(tmp_path):
    _two_runs(tmp_path)
    settings = Settings(
        data_dir=tmp_path, models=("pearp",), clusters=CFG, clock=lambda: RUN + 1 * H
    )
    client = TestClient(create_app(settings))
    params = {"lat": 45.5, "lon": 6.5, "until_day": 1}
    r = client.get("/v1/clusters/point", params=params)
    assert r.status_code == 200
    first = r.json()["windows"][0]
    assert [(m["model"], m.get("previous", False)) for m in first["models"]] == [
        ("pearp", False),
        ("pearp", True),
    ]
    assert first["members"] == 70
    assert "detail" not in first["clusters"][0]
    d = client.get("/v1/clusters/point", params={**params, "detail": "true"})
    assert d.status_code == 200 and d.headers["etag"] != r.headers["etag"]
    assert d.json()["windows"][0]["clusters"][0]["detail"]["temperature"][0][0][0] == "pearp"
    assert (
        client.get("/v1/clusters/point", params={**params, "detail": "false"}).headers["etag"]
        == r.headers["etag"]
    )
    # Previous run removed: another ETag, latest run only.
    shutil.rmtree(tmp_path / "pearp" / "20261202T12Z.zarr")
    settings.stores.clear()
    r2 = client.get("/v1/clusters/point", params=params)
    assert r2.headers["etag"] != r.headers["etag"]
    assert r2.json()["windows"][0]["members"] == 35
