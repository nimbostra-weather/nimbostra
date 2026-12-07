"""Tests for the multi-model clusters: alignment, tubing, weights, end to end on Zarr stores."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import zarr

from clusters import align, config, engine, tubing
from clusters.engine import (
    ModelRead,
    align_members,
    cache_key,
    cluster_point,
    features,
    read_models,
)
from clusters.engine import (
    hourly_times as align_hourly_times,
)
from point.reader import RunStore

H = timedelta(hours=1)
RUN = datetime(2026, 12, 3, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- align


def test_time_grid_rounds_up_to_step_multiples():
    grid = align.time_grid(datetime(2026, 12, 3, 9, 30, tzinfo=UTC), RUN + 18 * H, 3)
    assert [t.hour for t in grid] == [12, 15, 18]


def test_instant_picks_grid_times_only():
    times = [RUN + i * H for i in range(7)]
    values = np.arange(7, dtype=float)[None]
    out = align.instant(values, times, [RUN + 3 * H, RUN + 6 * H, RUN + 9 * H])
    assert out[0, :2].tolist() == [3.0, 6.0]
    assert np.isnan(out[0, 2])


def test_accumulate_hourly_and_three_hourly_agree():
    # Hourly model: 1 mm every hour. 3-hourly model: 3 mm every 3 h.
    hourly = [RUN + i * H for i in range(13)]
    per_h = np.ones((1, 13))
    per_h[0, 0] = np.nan
    three = [RUN + i * 3 * H for i in range(5)]
    per_3 = np.full((1, 5), 3.0)
    per_3[0, 0] = np.nan
    grid = [RUN + 3 * H, RUN + 6 * H, RUN + 12 * H]
    a = align.accumulate(per_h, hourly, RUN, grid, 3)
    b = align.accumulate(per_3, three, RUN, grid, 3)
    assert a.tolist() == b.tolist() == [[3.0, 3.0, 3.0]]


def test_accumulate_value_after_nan_covers_both_steps():
    # PEARP/ARPEGE after +48 h: hourly axis, a value only every 3 h covering 3 h.
    times = [RUN + i * H for i in range(7)]
    v = np.array([[np.nan, 1, 1, 1, np.nan, np.nan, 6.0]])
    out = align.accumulate(v, times, RUN, [RUN + 3 * H, RUN + 6 * H], 3)
    assert out.tolist() == [[3.0, 6.0]]


def test_accumulate_unknown_when_window_not_covered():
    # 6-hourly steps cannot give 3 h amounts.
    times = [RUN, RUN + 6 * H]
    v = np.array([[np.nan, 6.0]])
    out = align.accumulate(v, times, RUN, [RUN + 3 * H, RUN + 6 * H], 3)
    assert np.isnan(out).all()


def test_window_max_takes_steps_inside_window():
    times = [RUN + i * H for i in range(7)]
    v = np.array([[np.nan, 5, 9, 4, 1, 2, 3.0]])
    out = align.window_max(v, times, [RUN + 3 * H, RUN + 6 * H], 3)
    assert out.tolist() == [[9.0, 3.0]]


def test_total_precipitation_from_any_layout():
    assert align.total_precipitation({"precip_total": np.ones((1, 2))}).tolist() == [[1, 1]]
    assert align.total_precipitation({"precip": np.ones((1, 2))}).tolist() == [[1, 1]]
    rain, snow = np.ones((1, 2)), np.full((1, 2), 2.0)
    assert align.total_precipitation({"rain": rain, "snow": snow}).tolist() == [[3, 3]]
    assert align.total_precipitation({"t2m": rain}) is None


# --------------------------------------------------------------------------- tubing


def _two_scenarios(n_main=30, n_alt=10, seed=0):
    rng = np.random.default_rng(seed)
    main = rng.normal(0.0, 0.3, (n_main, 4))
    alt = rng.normal(0.0, 0.3, (n_alt, 4)) + np.array([4.0, 0, 0, 0])
    return np.vstack([main, alt])


def test_tubing_every_member_classified_and_shares_sum_to_one():
    x = _two_scenarios()
    w = np.ones(len(x))
    res = tubing.tubing(x, w)
    seen = set(res.central.tolist())
    for t in res.tubes:
        seen |= set(t.members.tolist())
        assert t.extreme in t.members
        assert not set(t.members.tolist()) & set(res.central.tolist())
    assert seen == set(range(len(x)))
    central, tubes = res.shares(w)
    assert central + sum(tubes) == pytest.approx(1.0)


def test_tubing_finds_the_alternative_scenario():
    x = _two_scenarios()
    res = tubing.tubing(x, np.ones(len(x)))
    alt = set(range(30, 40))
    # Known limit of the variance criterion (docs/clusters.md): even with equal
    # weights, a 75/25 bimodal ensemble lets a few members of the minority
    # mode into the central cluster. The bulk stays outside.
    assert len(set(res.central.tolist()) & alt) <= 4
    assert set(range(30)) <= set(res.central.tolist())
    alt -= set(res.central.tolist())
    # The alternative is covered by tubes aimed at it; with a narrow central
    # radius it can be split in several tubes (cylinders of radius R).
    in_tubes = set().union(*(set(t.members.tolist()) for t in res.tubes))
    assert alt <= in_tubes
    biggest = max(len(set(t.members.tolist()) & alt) for t in res.tubes)
    assert biggest >= len(alt) - 2


def test_tubing_radius_criterion():
    x = _two_scenarios()
    res = tubing.tubing(x, np.ones(len(x)), radius=2.0)
    assert set(res.central.tolist()) == set(range(30))
    assert res.radius == 2.0
    assert [set(t.members.tolist()) for t in res.tubes] == [set(range(30, 40))]


def test_tubing_variance_limit_respected():
    x = _two_scenarios()
    w = np.ones(len(x))
    res = tubing.tubing(x, w, fraction=0.5)
    c = x[res.central]
    assert c.var(axis=0).sum() <= 0.5 * res.total_variance + 1e-9


def test_tubing_absolute_std_keeps_one_cluster_when_spread_is_small():
    rng = np.random.default_rng(3)
    x = rng.normal(0, 0.1, (20, 5))
    res = tubing.tubing(x, np.ones(20), max_std=1.0)
    assert len(res.central) == 20 and res.tubes == []


def test_tubing_weights_move_the_mean():
    x = np.array([[0.0], [10.0]])
    res = tubing.tubing(x, np.array([9.0, 1.0]))
    assert res.mean[0] == pytest.approx(1.0)
    assert res.central.tolist() == [0]
    assert res.tubes[0].extreme == 1


def test_tubing_rejects_bad_input():
    with pytest.raises(ValueError):
        tubing.tubing(np.zeros((3, 2)), np.ones(2))
    with pytest.raises(ValueError):
        tubing.tubing(np.zeros((2, 2)), np.array([1.0, 0.0]))


# --------------------------------------------------------------------------- config


def test_config_file_loads_and_fingerprint_changes(tmp_path):
    cfg = config.load()
    assert cfg.family("pearp") == "arpege" and cfg.family("icon-eps") == "icon-eps"
    assert cfg.family_weight("arpege") == 1.0 and cfg.deterministic_boost == 3.0
    assert cfg.duplicates["ifs-ens"] == (0, "ifs")
    assert cfg.variables["precip3h"].scale == 1.0
    p = tmp_path / "w.yml"
    p.write_text("families:\n  arpege: {weight: 2.0, models: [arpege, pearp]}\n")
    other = config.load(p)
    assert other.family_weight("arpege") == 2.0 and other.family("ifs") == "ifs"
    assert other.family_weight("ifs") == 1.0  # not listed: own family, weight 1
    assert other.fingerprint != cfg.fingerprint


def test_range_factor_decays_at_end_of_range():
    cfg = config.ClusterConfig()
    assert cfg.range_factor(0.5) == 1.0
    assert cfg.range_factor(1.0) == pytest.approx(0.5)
    assert cfg.range_factor(0.875) == pytest.approx(0.75)


def test_criterion_switch():
    cfg = config.ClusterConfig()
    assert cfg.criterion == "radius=2"
    assert config.load().criterion == "radius=2" and config.load().centering == "none"
    r = cfg.with_criterion("radius=1.5")
    assert r.criterion == "radius=1.5" and r.fingerprint != cfg.fingerprint
    assert r.with_criterion("std=0.4").criterion == "std=0.4"
    with pytest.raises(ValueError):
        cfg.with_criterion("gap=2")


def test_config_rejects_bad_values():
    with pytest.raises(ValueError):
        config.ClusterConfig(precip_transform="cube")
    with pytest.raises(ValueError):
        config.ClusterConfig(central_variance_fraction=0)


# --------------------------------------------------------------------------- engine


def _read(model, members, *, run=RUN, step=1, last=48, t2m=5.0, orog=500.0, extra=None):
    times = [run + i * step * H for i in range(last // step + 1)]
    m, t = len(members), len(times)
    rain = np.full((m, t), 0.5 * step)
    rain[:, 0] = np.nan
    series = {
        "t2m": np.broadcast_to(np.asarray(t2m, dtype=float).reshape(-1, 1), (m, t)).copy(),
        "u10": np.full((m, t), 2.0),
        "v10": np.full((m, t), 0.0),
        "lcc": np.full((m, t), 50.0),
        "precip_total": rain,
    }
    series |= extra or {}
    return ModelRead(model, run, list(members), times, series, orog)


def test_align_members_weights_duplicates_and_altitude():
    cfg = config.ClusterConfig()
    reads = [
        _read("ifs-ens", range(51), step=3, last=144, orog=1000.0),
        _read("ifs", [0], step=3, last=144, orog=500.0),
        _read("pearp", range(35), last=102),
    ]
    a = align_members(reads, cfg, 500.0, start=RUN + 3 * H, end=RUN + 48 * H)
    by_model = {m["model"]: m for m in a.models}
    # IFS-ENS member 0 is the IFS control forecast: dropped when IFS is used.
    assert by_model["ifs-ens"]["members"] == 50 and by_model["ifs-ens"]["dropped_members"] == [0]
    # Family weights: IFS counts as one more IFS-ENS member (1/51), the PEARP
    # family has no ARPEGE here (1/35).
    assert by_model["ifs-ens"]["member_weight"] == pytest.approx(1 / 51, abs=1e-5)
    assert by_model["ifs"]["member_weight"] == pytest.approx(1 / 51, abs=1e-5)
    assert by_model["ifs"]["family_members"] == 51
    assert by_model["pearp"]["member_weight"] == pytest.approx(1 / 35, abs=1e-5)
    weights = sum(m.weight for m in a.members)
    assert weights == pytest.approx(2.0)
    # IFS-ENS orography 1000 m, target 500 m: +3.25 degC.
    first = next(i for i, m in enumerate(a.members) if m.model == "ifs-ens")
    assert a.fields["t2m"][first, 0] == pytest.approx(5.0 + 0.0065 * 500)
    # 0.5 mm per hour everywhere: 1.5 mm per 3 h for hourly and 3-hourly models.
    assert np.allclose(a.fields["precip3h"], 1.5)


def test_align_members_excludes_models_outside_window_and_decays_weight():
    cfg = config.ClusterConfig()
    reads = [_read("arome-pe", range(25), last=51), _read("pearp", range(35), last=102)]
    a = align_members(reads, cfg, None, start=RUN + 54 * H, end=RUN + 96 * H)
    assert [e["model"] for e in a.excluded] == ["arome-pe"]
    pearp = a.models[0]
    assert pearp["range_factor"] == pytest.approx(cfg.range_factor(96 / 102), abs=1e-3)
    assert pearp["range_factor"] < 1


def test_variable_absent_from_one_model_is_out_of_distance_but_summarised():
    cfg = config.ClusterConfig()
    rng = np.random.default_rng(0)
    ens = _read(
        "ifs-ens",
        range(1, 51),
        step=3,
        last=144,
        t2m=rng.normal(5, 2, 50),
        extra={"tcc": np.full((50, 49), 80.0)},
    )
    pearp = _read("pearp", range(35), t2m=rng.normal(5, 2, 35), last=102)
    del pearp.series["lcc"]
    res = cluster_point([ens, pearp], 45.9, 6.1, cfg, start=RUN + 3 * H, end=RUN + 48 * H)
    dist = res.body["distance"]
    assert "lcc" not in dist["variables"] and "lcc" in dist["dropped"]
    assert "t2m" in dist["variables"]
    for c in res.body["clusters"]:
        tcc = c["series"]["cloud_total"]
        if "pearp" in c["by_model"] and "ifs-ens" in c["by_model"]:
            assert tcc["provided_by"] == "fournie par 1 modèles sur 2"
            assert tcc["values"][0] == pytest.approx(80.0)


def _bimodal_reads():
    # 70 % of the ensemble members at 5 degC, 30 % at 12 degC, ARPEGE at 5 degC.
    rng = np.random.default_rng(1)
    t_ens = np.where(np.arange(50) < 35, 5.0, 12.0) + rng.normal(0, 0.3, 50)
    t_pe = np.where(np.arange(35) < 25, 5.0, 12.0) + rng.normal(0, 0.3, 35)
    return [
        _read("ifs-ens", range(1, 51), step=3, last=144, t2m=t_ens),
        _read("pearp", range(35), last=102, t2m=t_pe),
        _read("arpege", [0], last=102, t2m=5.0),
    ]


def test_cluster_point_two_scenarios_end_to_end():
    cfg = config.ClusterConfig().with_criterion("radius=2")
    res = cluster_point(_bimodal_reads(), 45.9, 6.1, cfg, start=RUN + 3 * H, end=RUN + 48 * H)
    body = res.body
    assert body["members"] == 86
    assert body["distance"]["criterion"] == "radius=2"
    best = body["clusters"][body["most_likely"]]
    assert best["kind"] == "central"
    assert best["by_model"] == {"ifs-ens": 35, "pearp": 25, "arpege": 1}
    assert best["series"]["temperature"]["values"][0] == pytest.approx(5.0, abs=0.2)
    warm = [c for c in body["clusters"] if c["kind"] == "tube"]
    assert [c["size"] for c in warm] == [25]
    assert warm[0]["series"]["temperature"]["values"][0] == pytest.approx(12.0, abs=0.2)
    assert sum(c["probability"] for c in body["clusters"]) == pytest.approx(1.0, abs=0.01)
    assert set(res.timing) == {"align_ms", "cluster_ms", "summary_ms"}


def test_variance_criterion_absorbs_light_members_of_another_mode():
    # Known limit (docs/clusters.md): adding a few warm members hardly changes
    # the weighted variance, so they enter the central cluster and bias its mean.
    for criterion in ("fraction=0.5", "std=0.5"):
        cfg = config.ClusterConfig().with_criterion(criterion)
        body = cluster_point(
            _bimodal_reads(), 45.9, 6.1, cfg, start=RUN + 3 * H, end=RUN + 48 * H
        ).body
        central = body["clusters"][0]
        assert central["size"] > 61
        assert central["series"]["temperature"]["values"][0] > 5.05


def test_deterministic_boost_only_changes_means():
    rng = np.random.default_rng(2)
    reads = [
        _read("pearp", range(35), last=102, t2m=rng.normal(5, 0.2, 35)),
        _read("arpege", [0], last=102, t2m=6.0),
    ]
    base = config.ClusterConfig(central_variance_fraction=1.0)
    boosted = replace(base, deterministic_boost=10.0, fingerprint="")
    a = cluster_point(reads, 45.9, 6.1, base, start=RUN + 3 * H, end=RUN + 24 * H).body
    b = cluster_point(reads, 45.9, 6.1, boosted, start=RUN + 3 * H, end=RUN + 24 * H).body
    assert [c["probability"] for c in a["clusters"]] == [c["probability"] for c in b["clusters"]]
    ta = a["clusters"][0]["series"]["temperature"]["values"][0]
    tb = b["clusters"][0]["series"]["temperature"]["values"][0]
    assert tb > ta


def test_means_file_is_read_next_to_clusters_file(tmp_path):
    """means.yml sits next to clusters.yml; absent, the means are neutral and
    the fingerprint is the one clusters.yml had alone (cache unchanged)."""
    shipped = config.load()
    assert shipped.mean_family_weights == {"arome": 3.0, "icon": 3.0, "arpege": 2.0, "ifs": 1.0, "gfs": 1.0}
    assert shipped.mean_factor("icon-d2-eps", False, "lcc") == 9.0
    assert shipped.mean_factor("arpege", True, "lcc") == 6.0  # 2 x boost 3
    assert shipped.mean_factor("pearp", False, "t2m") == 2.0
    clusters = tmp_path / "clusters.yml"
    clusters.write_text(config.DEFAULT_PATH.read_text())
    alone = config.load(clusters)
    assert alone.averaging_is_default and alone.interpolated_weight == 0.5
    assert alone.fingerprint != shipped.fingerprint
    neutral = tmp_path / "means.yml"
    neutral.write_text(
        "deterministic_boost: 3.0\ninterpolated_weight: 0.5\n"
        "family_weights: {arome: 1.0, icon: 1}\nvariable_weights: {lcc: {icon-d2: 1.0}}\n"
    )
    assert config.load(clusters).fingerprint == alone.fingerprint
    (tmp_path / "other.yml").write_text("family_weights: {ifs: 2.0}\n")
    other = config.load(clusters, tmp_path / "other.yml")
    assert other.fingerprint != alone.fingerprint
    with pytest.raises(FileNotFoundError):
        config.load(clusters, tmp_path / "missing.yml")


def test_fingerprint_changes_with_any_means_weight():
    cfg = config.load()
    for change in (
        {"mean_family_weights": {"icon": 0.5}},
        {"mean_variable_weights": {"lcc": {"icon": 2.0}}},
        {"deterministic_boost": 2.0},
        {"interpolated_weight": 0.25},
    ):
        assert replace(cfg, **change, fingerprint="").fingerprint != cfg.fingerprint


def test_mean_factor_model_overrides_family():
    families = {"arome": (1.0, ("arome", "arome-pe")), "icon": (1.0, ("icon-d2", "icon-d2-eps"))}
    cfg = config.ClusterConfig(
        families=families,
        deterministic_boost=3.0,
        mean_family_weights={"icon": 0.5},
        mean_variable_weights={"lcc": {"icon": 4.0, "icon-d2": 2.0}, "wind": {"arome": 2.0}},
    )
    assert cfg.mean_factor("arome-pe", False) == 1.0
    assert cfg.mean_factor("arome", True, "t2m") == 3.0
    assert cfg.mean_factor("icon-d2", True, "t2m") == pytest.approx(0.5 * 3.0)
    assert cfg.mean_factor("icon-d2-eps", False, "lcc") == pytest.approx(0.5 * 4.0)
    assert cfg.mean_factor("icon-d2", False, "lcc") == pytest.approx(0.5 * 2.0)  # model wins
    assert cfg.mean_factor("icon-d2-eps", False, "tcc") == pytest.approx(0.5)
    # u10 and v10 share the "wind" multiplier; a model in no family gets 1.
    assert cfg.mean_factor("arome-pe", False, "u10") == cfg.mean_factor("arome-pe", False, "v10")
    assert cfg.mean_factor("arome-pe", False, "v10") == 2.0
    assert cfg.mean_factor("gfs", False, "lcc") == 1.0


@pytest.mark.parametrize(
    ("clusters", "means", "message"),
    [
        ("deterministic_boost: 3\n", None, "now in means.yml"),
        ("hourly: {interpolated_weight: 0.5}\n", None, "now in means.yml"),
        ("averaging: {}\n", None, "now in means.yml"),
        ("tubing: {central_raduis: 2}\n", None, "unknown key(s) central_raduis"),
        ("distance: {variables: {t2m: {weight: 1, scale: 2, unit: C}}}\n", None, "key(s) unit"),
        ("familles: {}\n", None, "unknown key(s) familles"),
        ("", "deterministic_boost: 0\n", "must be > 0"),
        ("", "boost: 3\n", "unknown key(s) boost"),
        ("", "family_weights: {arome: 0}\n", "must be > 0"),
        ("", "family_weights: {icone: 2}\n", "unknown family 'icone'"),
        ("", "family_weights: {pearp: 2}\n", "unknown family 'pearp'"),
        ("", "variable_weights: {lcc: {arome: -1}}\n", "must be > 0"),
        ("", "variable_weights: {lcc: {icon-d3: 2}}\n", "unknown family or model 'icon-d3'"),
        ("", "variable_weights: {clouds: {arome: 2}}\n", "unknown parameter 'clouds'"),
        ("", "variable_weights: {lcc: 2}\n", "expected a mapping"),
        ("", "interpolated_weight: 0\n", "interpolated_weight"),
    ],
)
def test_config_files_strict_validation(tmp_path, clusters, means, message):
    p = tmp_path / "clusters.yml"
    p.write_text(clusters)
    if means is not None:
        (tmp_path / "means.yml").write_text(means)
    with pytest.raises(ValueError, match=re.escape(message)):
        config.load(p)


def test_averaging_weights_change_means_not_probabilities():
    """A family multiplier on one parameter moves that mean only."""
    families = {"arpege": (1.0, ("arpege", "pearp")), "ifs": (1.0, ("ifs", "ifs-ens"))}
    reads = [_read("pearp", range(10), last=102), _read("ifs-ens", range(1, 11), last=144)]
    reads[0].series["lcc"][:] = 10.0
    reads[1].series["lcc"][:] = 50.0
    base = config.ClusterConfig(families=families, central_radius=100.0)
    tuned = replace(base, mean_variable_weights={"lcc": {"ifs": 3.0}}, fingerprint="")
    family = replace(base, mean_family_weights={"ifs": 3.0}, fingerprint="")
    kw = {"start": RUN + 3 * H, "end": RUN + 24 * H, "hourly": False}
    a = cluster_point(reads, 45.9, 6.1, base, **kw).body
    b = cluster_point(reads, 45.9, 6.1, tuned, **kw).body
    c = cluster_point(reads, 45.9, 6.1, family, **kw).body
    assert [x["probability"] for x in a["clusters"]] == [x["probability"] for x in b["clusters"]]
    assert len(a["clusters"]) == 1
    la = a["clusters"][0]["series"]["cloud_l"]["values"][0]
    lb = b["clusters"][0]["series"]["cloud_l"]["values"][0]
    lc = c["clusters"][0]["series"]["cloud_l"]["values"][0]
    assert la == pytest.approx(30.0)  # two families of weight 1
    assert lb == pytest.approx((10 + 3 * 50) / 4)  # ifs x3 on lcc only
    assert lc == pytest.approx(lb)  # same ratio through the family weight
    assert a["clusters"][0]["series"]["temperature"] == b["clusters"][0]["series"]["temperature"]
    assert a["config"] != b["config"]


def test_features_drop_steps_with_nan():
    cfg = config.ClusterConfig()
    r = _read("pearp", range(5), last=24)
    r.series["lcc"][:, 3] = np.nan  # lcc missing at +3 h
    a = align_members([r], cfg, None, start=RUN + 3 * H, end=RUN + 24 * H)
    f = features(a, cfg)
    assert f.entries == 8 * 5 - 1


def test_cache_key_depends_on_runs_config_and_cell():
    cfg = config.ClusterConfig()
    runs = {"pearp": RUN, "ifs-ens": RUN}
    k = cache_key(45.8991, 6.1291, None, runs, cfg)
    assert k == cache_key(45.9009, 6.1309, None, dict(reversed(runs.items())), cfg)
    assert k != cache_key(45.91, 6.13, None, runs, cfg)
    assert k != cache_key(45.9, 6.13, None, {"pearp": RUN + 12 * H, "ifs-ens": RUN}, cfg)
    assert k != cache_key(
        45.9, 6.13, None, runs, replace(cfg, deterministic_boost=2, fingerprint="")
    )


# --------------------------------------------------------------------------- Zarr


def _store(root, model, members, leads, *, t2m_by_member):
    lats = np.round(np.arange(45.0, 46.0, 0.1), 2)
    lons = np.round(np.arange(6.0, 7.0, 0.1), 2)
    path = root / model / f"{RUN:%Y%m%dT%HZ}.zarr"
    g = zarr.open_group(str(path), mode="w", zarr_format=3).create_group("surface")
    for name, values in (
        ("member", np.arange(members, dtype="int16")),
        ("time", np.array(leads, dtype="int32") * 3600),
        ("lat", lats),
        ("lon", lons),
    ):
        a = g.create_array(name, shape=values.shape, dtype=values.dtype, dimension_names=[name])
        a[...] = values
    shape = (members, len(leads), lats.size, lons.size)
    step = leads[1] - leads[0]
    rain = np.full(shape, 0.2 * step)  # 0.2 mm per hour
    rain[:, 0] = np.nan
    fields = {
        "t2m": np.broadcast_to(np.asarray(t2m_by_member)[:, None, None, None], shape),
        "u10": np.full(shape, 1.0),
        "v10": np.full(shape, 1.0),
        "lcc": np.full(shape, 40.0),
        "rain": rain,
        "snow": np.where(np.isnan(rain), np.nan, 0.0),
        "r2": np.full(shape, 70.0),
    }
    for name, values in fields.items():
        a = g.create_array(
            name,
            shape=shape,
            dtype="float32",
            chunks=(members, len(leads), 8, 8),
            fill_value=np.nan,
            dimension_names=["member", "time", "lat", "lon"],
        )
        a[...] = np.asarray(values, dtype="float32")
    o = g.create_array(
        "orog", shape=(lats.size, lons.size), dtype="float32", dimension_names=["lat", "lon"]
    )
    o[...] = 800.0
    (root / model / "latest.json").write_text(
        json.dumps({"run": RUN.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": path.name})
    )
    return RunStore(root / model, model)


def test_read_models_and_cluster_from_zarr(tmp_path):
    rng = np.random.default_rng(5)
    pearp = _store(tmp_path, "pearp", 35, list(range(49)), t2m_by_member=rng.normal(3, 1, 35))
    ens = _store(tmp_path, "ifs-ens", 51, list(range(0, 49, 3)), t2m_by_member=rng.normal(3, 1, 51))
    missing = RunStore(tmp_path / "arome", "arome")
    reads, errors = read_models({"pearp": pearp, "ifs-ens": ens, "arome": missing}, 45.5, 6.5)
    assert [r.model for r in reads] == ["pearp", "ifs-ens"] and "arome" in errors
    assert reads[0].series["t2m"].shape == (35, 49)
    assert "r2" not in reads[0].series  # only what the clusters need is read
    res = cluster_point(reads, 45.5, 6.5, config.ClusterConfig(), elevation=800.0, end=RUN + 48 * H)
    body = res.body
    assert body["members"] == 86  # no IFS: IFS-ENS keeps its control
    assert body["window"]["start"] == "2026-12-03T03:00:00Z"
    assert body["distance"]["variables"] == ["t2m", "precip3h", "u10", "v10", "lcc"]
    assert body["clusters"][0]["series"]["precipitation"]["values"][0] == pytest.approx(0.6)


# --------------------------------------------------------------------------- hourly service


def test_hourly_instant_interpolates_coarse_steps():
    times = [RUN + i * 3 * H for i in range(3)]
    v = np.array([[0.0, 3.0, 9.0]])
    hours = [RUN + i * H for i in range(1, 8)]
    out, native = align.hourly_instant(v, times, hours, 3)
    assert out[0, :6].tolist() == pytest.approx([1, 2, 3, 5, 7, 9])
    assert native[0].tolist() == [False, False, True, False, False, True, False]
    assert np.isnan(out[0, 6])  # past the last stored time


def test_hourly_precipitation_spreads_three_hour_amounts():
    three = [RUN + i * 3 * H for i in range(3)]
    per3 = np.array([[np.nan, 3.0, 6.0]])
    hours = [RUN + i * H for i in range(1, 7)]
    out, native = align.hourly_precipitation(per3, three, RUN, hours, 3)
    assert out[0].tolist() == pytest.approx([1, 1, 1, 2, 2, 2])
    assert not native.any()
    hourly = [RUN + i * H for i in range(7)]
    per1 = np.array([[np.nan, 1, 2, 3, 4, 5, 6.0]])
    out, native = align.hourly_precipitation(per1, hourly, RUN, hours, 3)
    assert out[0].tolist() == pytest.approx([1, 2, 3, 4, 5, 6]) and native.all()


def test_hourly_max_uses_containing_step():
    times = [RUN + i * 3 * H for i in range(3)]
    v = np.array([[np.nan, 10.0, 14.0]])
    out, native = align.hourly_max(v, times, [RUN + i * H for i in range(1, 7)], 3)
    assert out[0].tolist() == [10, 10, 10, 14, 14, 14]
    assert native[0].tolist() == [False, False, True, False, False, True]


def test_hourly_times_until_midnight_end_of_tomorrow_utc_by_default():
    cfg = config.ClusterConfig()
    now = datetime(2026, 12, 3, 20, 30, tzinfo=UTC)
    hours = align_hourly_times(now, cfg)
    assert hours[0] == datetime(2026, 12, 3, 21, tzinfo=UTC)
    assert hours[-1] == datetime(2026, 12, 5, 0, tzinfo=UTC)


def test_hourly_times_until_midnight_end_of_tomorrow_local():
    cfg = replace(config.ClusterConfig(), timezone="Europe/Paris", fingerprint="")
    # t0 = 3 Dec 20:30 UTC (21:30 Paris): hourly from 21 UTC to 5 Dec 00:00 Paris (4 Dec 23 UTC).
    now = datetime(2026, 12, 3, 20, 30, tzinfo=UTC)
    hours = align_hourly_times(now, cfg)
    assert hours[0] == datetime(2026, 12, 3, 21, tzinfo=UTC)
    assert hours[-1] == datetime(2026, 12, 4, 23, tzinfo=UTC)
    # Summer time: 5 Jul 00:00 Paris = 4 Jul 22 UTC.
    summer = align_hourly_times(datetime(2026, 7, 3, 6, tzinfo=UTC), cfg)
    assert summer[0].hour == 6 and summer[-1] == datetime(2026, 7, 4, 22, tzinfo=UTC)
    today = replace(cfg, hourly_until_day=0, fingerprint="")
    assert align_hourly_times(now, today)[-1] == datetime(2026, 12, 3, 23, tzinfo=UTC)
    off = replace(cfg, hourly_until_day=None, fingerprint="")
    assert align_hourly_times(now, off) == []


def test_cluster_hourly_series_weights_native_values_more():
    # AROME-PE hourly at 4 degC, IFS-ENS 3-hourly at 10 degC, one cluster.
    cfg = replace(config.ClusterConfig(), central_variance_fraction=1.0, fingerprint="")
    tz = "Europe/Paris"
    reads = [
        _read("arome-pe", range(25), last=51, t2m=4.0),
        _read("ifs-ens", range(1, 51), step=3, last=144, t2m=10.0),
    ]
    # t0 = 01 UTC on 3 Dec: hourly until 4 Dec 23 UTC (midnight Paris), 47 hours.
    now = RUN + H
    body = cluster_point(reads, 45.9, 6.1, cfg, now=now, end=RUN + 36 * H, tz=tz).body
    assert body["hourly"]["times"][0] == "2026-12-03T01:00:00Z"
    assert body["hourly"]["times"][-1] == "2026-12-04T23:00:00Z"
    assert len(body["hourly"]["times"]) == 47
    (c,) = body["clusters"]
    t = c["hourly"]["series"]["temperature"]
    # Both models weigh 1 (window end +36 h, no range decay). At 03 UTC both are native: mean 7. At 01 UTC IFS-ENS
    # is smoothed (weight 0.5): (4 * 1 + 10 * 0.5) / 1.5 = 6.
    assert t["values"][2] == pytest.approx(7.0)
    assert t["values"][0] == pytest.approx(6.0)
    assert t["smoothed"] == ["ifs-ens"]
    # Precipitation: 0.5 mm per hour for both, smoothing keeps the amounts.
    assert c["hourly"]["series"]["precipitation"]["values"] == pytest.approx([0.5] * 47)
    # Sourcing: members kept, and per hour which ones are native or smoothed.
    assert c["members"]["ifs-ens"] == list(range(1, 51))
    src = c["hourly"]["sourcing"]
    assert src["native"]["arome-pe"][:3] == [25, 25, 25]
    assert src["native"]["ifs-ens"][:3] == [0, 0, 50]
    assert src["smoothed"]["ifs-ens"][:3] == [50, 50, 0]
    assert "arome-pe" not in src["smoothed"]
    assert c["sourcing"]["ifs-ens"][0] == 50 and len(c["sourcing"]["arome-pe"]) == len(
        body["times"]
    )
    # The 3-hourly series of the tubing are unchanged.
    assert c["series"]["temperature"]["values"][0] == pytest.approx(7.0)


def test_family_weights_effective_values():
    """The weights shown in docs/clusters.md."""
    cfg = config.ClusterConfig()
    reads = [
        _read("arome", [0], last=51),
        _read("arome-pe", range(25), last=51),
        _read("arpege", [0], last=102),
        _read("pearp", range(35), last=102),
        _read("ifs", [0], step=3, last=144),
        _read("ifs-ens", range(51), step=3, last=144),
    ]
    a = align_members(reads, cfg, None, start=RUN + 3 * H, end=RUN + 36 * H)
    w = {m["model"]: m["member_weight"] for m in a.models}
    assert w["arome"] == w["arome-pe"] == pytest.approx(1 / 26, abs=1e-5)
    assert w["arpege"] == w["pearp"] == pytest.approx(1 / 36, abs=1e-5)
    assert w["ifs"] == w["ifs-ens"] == pytest.approx(1 / 51, abs=1e-5)
    assert sum(m.weight for m in a.members) == pytest.approx(3.0)
    # A family partly out of the window shares its weight among the rest.
    b = align_members(reads, cfg, None, start=RUN + 54 * H, end=RUN + 66 * H)
    assert {m["model"] for m in b.excluded} == {"arome", "arome-pe"}


def test_family_centering_removes_a_family_offset():
    # Same two scenarios (8 degC apart) in both ensembles, PEARP 6 degC colder.
    rng = np.random.default_rng(4)
    t_ens = np.where(np.arange(50) < 35, 5.0, 13.0) + rng.normal(0, 0.2, 50)
    t_pe = np.where(np.arange(35) < 25, -1.0, 7.0) + rng.normal(0, 0.2, 35)
    reads = [
        _read("ifs-ens", range(1, 51), step=3, last=144, t2m=t_ens),
        _read("pearp", range(35), last=102, t2m=t_pe),
    ]
    raw = config.ClusterConfig().with_criterion("radius=2")
    centred = raw.with_centering("family")
    assert centred.fingerprint != raw.fingerprint
    window = {"start": RUN + 3 * H, "end": RUN + 36 * H}

    def mixed(cfg):
        body = cluster_point(reads, 45.9, 6.1, cfg, **window).body
        return [c for c in body["clusters"] if len(c["by_model"]) == 2], body

    # Raw values: PEARP's warm members (7) join IFS-ENS's cold ones (5), the
    # same scenarios are not grouped.
    assert not any(c["by_model"] == {"ifs-ens": 35, "pearp": 25} for c in mixed(raw)[0])
    both, body = mixed(centred)
    assert body["distance"]["centering"] == "family"
    sizes = sorted(c["size"] for c in both)
    assert sizes == [25, 60]  # cold scenario 35 + 25, warm 15 + 10
    # Means stay on raw values: the cold cluster mixes 5 and -1 degC.
    cold = next(c for c in both if c["size"] == 60)
    assert -1.0 < cold["series"]["temperature"]["values"][0] < 5.0


def test_rain_weight_adds_without_diluting_and_dry_steps_leave():
    cfg = config.ClusterConfig()
    assert cfg.variables["precip3h"].weight == 3.0 and cfg.variables["lcc"].weight == 2.0
    with pytest.raises(ValueError):
        cfg.with_weights("rh=2")
    rng = np.random.default_rng(3)
    # Dry everywhere: rain leaves the distance, which is the same for weights 1 and 3.
    dry = [_read("pearp", range(35), last=102, t2m=rng.normal(5, 1, 35))]
    dry[0].series["precip_total"][:, 1:] = 0.0
    window = {"start": RUN + 3 * H, "end": RUN + 36 * H}
    x1 = features(align_members(dry, cfg.with_weights("precip3h=1"), None, **window), cfg)
    a3 = align_members(dry, cfg, None, **window)
    x3 = features(a3, cfg)
    assert "precip3h" in x3.dropped and x3.dropped["precip3h"].startswith("dry")
    assert np.allclose(x1.x, x3.x)
    # Wet: member 0 rains 2 mm per hour more; the t2m part of the distance is
    # unchanged by the rain weight, the rain part triples.
    wet = [_read("pearp", range(35), last=102, t2m=rng.normal(5, 1, 35))]
    wet[0].series["precip_total"][0, 1:] += 2.0
    d = {}
    for w in (1.0, 3.0):
        c = cfg.with_weights(f"precip3h={w}")
        f = features(align_members(wet, c, None, **window), c)
        d[w] = np.sum((f.x[0] - f.x[1]) ** 2)
    a = align_members(wet, cfg, None, **window)
    t = a.fields["t2m"]
    d_t2m = np.mean(((t[0] - t[1]) / 2.0) ** 2)
    assert d[3.0] - d_t2m == pytest.approx(3 * (d[1.0] - d_t2m))


@pytest.mark.parametrize(
    ("model", "stored"),
    [
        # AROME: no total in the packages, rain (tirf) + snow (tsnowp) + graupel (tgrp).
        ("arome", {"rain": 1.0, "snow": 2.0, "graupel": 0.5}),
        # ARPEGE: tp (all phases) as precip_total, rain and snow beside it.
        ("arpege", {"precip_total": 3.5, "rain": 1.0, "snow": 2.5}),
        # IFS, IFS-ENS: tp (all phases) as precip_total, sf (snow) beside it.
        ("ifs", {"precip_total": 3.5, "snow": 2.5}),
        ("ifs-ens", {"precip_total": 3.5, "snow": 2.5}),
        # AROME-PE: TOTAL_PRECIPITATION as precip, snow beside it.
        ("arome-pe", {"precip": 3.5, "snow": 2.5}),
        # PEARP: rain (crr + lsrr) + snow (csfwe + lsfwe), no graupel field.
        ("pearp", {"rain": 1.0, "snow": 2.5}),
    ],
)
def test_distance_uses_total_precipitation_of_every_model(model, stored):
    series = {k: np.full((1, 2), v) for k, v in stored.items()}
    total = align.total_precipitation(series)
    assert total.tolist() == [[3.5, 3.5]]  # all phases, water equivalent, never rain alone


def test_small_tubes_grouped_in_others():
    rng = np.random.default_rng(8)
    # 48 members around 5 degC, two far above and two far below: one main
    # cluster and two tubes of 4 % each, grouped in "others".
    t = np.concatenate([rng.normal(5, 0.3, 46), [15, 16, -5, -6]])
    reads = [_read("ifs-ens", range(1, 51), step=3, last=144, t2m=t)]
    window = {"start": RUN + 3 * H, "end": RUN + 36 * H}
    body = cluster_point(reads, 45.9, 6.1, config.ClusterConfig(), **window).body
    others = [c for c in body["clusters"] if c["kind"] == "others"]
    assert len(others) == 1 and others[0]["tubes"] >= 2
    assert all(c["probability"] >= 0.05 for c in body["clusters"] if c["kind"] == "tube")
    assert sum(c["probability"] for c in body["clusters"]) == pytest.approx(1.0, abs=0.01)
    assert body["clusters"][body["most_likely"]]["kind"] == "central"
    raw = replace(config.ClusterConfig(), min_probability=0.0, fingerprint="")
    body = cluster_point(reads, 45.9, 6.1, raw, **window).body
    assert not any(c["kind"] == "others" for c in body["clusters"])


# --------------------------------------------------------------------------- day windows


def test_partial_coverage_admits_model_and_keeps_common_steps():
    cfg = config.ClusterConfig()
    # AROME-PE ends at +51 h; window +3 to +60 h: 17 of 20 steps (85 %).
    reads = [_read("arome-pe", range(25), last=51), _read("pearp", range(35), last=102)]
    a = align_members(reads, cfg, None, start=RUN + 3 * H, end=RUN + 60 * H)
    by_model = {m["model"]: m for m in a.models}
    assert by_model["arome-pe"]["coverage"] == pytest.approx(17 / 20, abs=1e-3)
    assert by_model["pearp"]["coverage"] == 1.0
    # Steps after +51 h are NaN for AROME-PE and leave the distance for everyone.
    f = features(a, cfg)
    assert f.entries == 5 * 17
    # Below 75 %: excluded, with its coverage.
    b = align_members(reads, cfg, None, start=RUN + 3 * H, end=RUN + 72 * H)
    assert b.excluded[0]["model"] == "arome-pe"
    assert b.excluded[0]["coverage"] == pytest.approx(17 / 24, abs=1e-3)
    assert "covers 71%" in b.excluded[0]["reason"]


def test_duplicate_kept_when_the_deterministic_run_is_not_in_the_window():
    cfg = config.ClusterConfig()
    # IFS 06z-like run to +144 h, IFS-ENS to +168 h: on day +150..+168 only IFS-ENS.
    reads = [
        _read("ifs", [0], step=3, last=144),
        _read("ifs-ens", range(51), step=6, last=168),
    ]
    a = align_members(reads, cfg, None, start=RUN + 150 * H, end=RUN + 168 * H, step=6)
    assert [m["model"] for m in a.models] == ["ifs-ens"]
    assert a.models[0]["members"] == 51 and a.models[0]["dropped_members"] == []


def test_day_windows_utc_and_local():
    cfg = config.ClusterConfig()
    now = RUN + 10 * H  # 2026-12-03 10 UTC
    w = engine.day_windows(now, cfg)
    assert [x.days for x in w] == [[0, 1], [2], [3], [4], [5], [6], [7]]
    assert w[0].after is None and w[0].end == datetime(2026, 12, 5, tzinfo=UTC)
    assert w[1].after == w[0].end and w[-1].end == datetime(2026, 12, 11, tzinfo=UTC)
    paris = engine.day_windows(now, cfg, "Europe/Paris", until_day=3)
    assert paris[0].end == datetime(2026, 12, 4, 23, tzinfo=UTC)
    assert [x.days for x in paris] == [[0, 1], [2], [3]]
    assert [x.days for x in engine.day_windows(now, cfg, until_day=0)] == [[0]]


def _six_models():
    return [
        _read("arome", [0], last=51),
        _read("arome-pe", range(25), last=51),
        _read("arpege", [0], last=102),
        _read("pearp", range(35), last=102),
        _read("ifs", [0], step=3, last=144),
        _ifs_ens_to_168(),
    ]


def _ifs_ens_to_168():
    """IFS-ENS: 3-hourly to +144 h, then 6-hourly to +168 h."""
    r = _read("ifs-ens", range(51), step=3, last=168)
    keep = [i for i, t in enumerate(r.times) if t - RUN <= 144 * H or (t - RUN) % (6 * H) == 0 * H]
    r.times = [r.times[i] for i in keep]
    r.series = {k: v[:, keep] for k, v in r.series.items()}
    return r


def test_cluster_days_each_model_where_it_covers():
    cfg = config.ClusterConfig()
    res = engine.cluster_days(_six_models(), 45.9, 6.1, cfg, now=RUN + 1 * H)
    body = res.body
    windows = body["windows"]
    assert [w["days"] for w in windows] == [[0, 1], [2], [3], [4], [5], [6], [7]]
    by_day = {w["days"][-1]: w for w in windows}
    models = {d: [m["model"] for m in w.get("models", [])] for d, w in by_day.items()}
    # J..J+1 (to +48 h): every model. J+2 (+48..+72): AROME(-PE) cover +51 h only.
    assert models[1] == ["arome", "arome-pe", "arpege", "pearp", "ifs", "ifs-ens"]
    assert models[2] == ["arpege", "pearp", "ifs", "ifs-ens"]
    # J+4 (+96..+120): ARPEGE/PEARP to +102 h, 25 %.
    assert models[4] == ["ifs", "ifs-ens"]
    assert by_day[4]["excluded_models"][2]["coverage"] == 0.25
    # J+6 (+144..+168): IFS stops at +144 h, IFS-ENS is 6-hourly: 6 h grid,
    # and IFS-ENS keeps its control member without IFS.
    assert models[6] == ["ifs-ens"] and by_day[6]["window"]["step_hours"] == 6
    assert by_day[6]["models"][0]["dropped_members"] == []
    assert by_day[5]["window"]["step_hours"] == 3
    # J+7 is beyond every run.
    assert by_day[7]["error"] == "no model covers the window"
    # Windows tile the time axis: each starts one step after the previous end.
    ends = [w["window"]["end"] for w in windows[:6]]
    starts = [w["window"]["start"] for w in windows[1:6]]
    assert ends[0] == "2026-12-05T00:00:00Z" and starts[0] == "2026-12-05T03:00:00Z"
    assert ends[:-1] == [f"2026-12-{d:02d}T00:00:00Z" for d in range(5, 10)]
    assert starts[-1] == "2026-12-09T06:00:00Z"
    # Only the first window has hourly series.
    assert body["hourly"]["times"][0] == "2026-12-03T01:00:00Z"
    assert "hourly" in windows[0]["clusters"][0] and "hourly" not in windows[1]["clusters"][0]
    assert set(res.timing) == {"align_ms", "cluster_ms", "summary_ms"}


def test_cluster_days_fails_only_when_no_window_works():
    cfg = config.ClusterConfig()
    reads = [_read("arome", [0], last=12)]
    with pytest.raises(ValueError, match="no model covers"):
        engine.cluster_days(reads, 45.9, 6.1, cfg, now=RUN + 1 * H)


def _hourly_reference(values, times, hours, max_gap_hours):
    """Member by member, hour by hour: the reference of the vectorised version."""
    t = np.array([x.timestamp() for x in times])
    out = np.full((values.shape[0], len(hours)), np.nan)
    native = np.zeros(out.shape, dtype=bool)
    for m in range(values.shape[0]):
        ok = ~np.isnan(values[m])
        tk, vk = t[ok], values[m, ok]
        for j, h in enumerate(hours):
            x = h.timestamp()
            i = int(np.searchsorted(tk, x, side="left"))
            if i < tk.size and tk[i] == x:
                out[m, j], native[m, j] = vk[i], True
            elif 0 < i < tk.size and tk[i] - tk[i - 1] <= max_gap_hours * 3600:
                f = (x - tk[i - 1]) / (tk[i] - tk[i - 1])
                out[m, j] = vk[i - 1] + f * (vk[i] - vk[i - 1])
    return out, native


def test_hourly_instant_vectorised_matches_reference_with_mixed_gaps():
    rng = np.random.default_rng(5)
    for _ in range(50):
        leads = sorted(set(rng.integers(0, 60, 25).tolist()))
        times = [RUN + h * H for h in leads]
        v = rng.normal(size=(int(rng.integers(1, 6)), len(leads)))
        v[rng.random(v.shape) < 0.3] = np.nan  # a different gap pattern per member
        hours = [RUN + h * H + timedelta(minutes=30 * (h % 2)) for h in range(-2, 64)]
        gap = int(rng.integers(1, 6))
        got = align.hourly_instant(v, times, hours, gap)
        want = _hourly_reference(v, times, hours, gap)
        np.testing.assert_array_equal(got[0], want[0])
        np.testing.assert_array_equal(got[1], want[1])
