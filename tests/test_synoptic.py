"""Tests for the synoptic cluster engine: config, box reads, windows, single cluster, spread."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import zarr

from clusters import config
from clusters.engine import (
    BoxPlan,
    ModelRead,
    box_grid,
    box_plan,
    cloud_modes,
    cluster_days,
    cluster_point,
    read_models,
    weighted_quantiles,
)
from point.reader import BoxRequest, OutOfDomain, RunStore, read_boxes

H = timedelta(hours=1)
RUN = datetime(2026, 12, 6, 0, tzinfo=UTC)


def test_synoptic_section_loads_with_day_windows():
    surface = config.load()
    syn = config.load(engine="synoptic")
    assert surface.engine == "surface" and syn.engine == "synoptic"
    assert list(syn.variables_for([0])) == ["precip3h"]
    assert syn.variables_for([1]) is syn.variables_for([0])
    assert set(syn.variables_for([3])) == {"precip3h", "mslp"}
    assert syn.variables_for([3])["mslp"].box
    assert list(syn.variables_for([6])) == ["mslp"]
    # mslp scale grows with the lead time: 3 hPa J+2-J+3, 6 at J+4, 8 from J+5
    assert [syn.variables_for([d])["mslp"].scale for d in (2, 3, 4, 5, 7)] == [3, 3, 6, 8, 8]
    assert syn.others_min_tubes == 1 and surface.others_min_tubes == 2
    assert syn.box_variables == {"mslp"} and surface.box_variables == frozenset()
    assert syn.single_when_empty and syn.spread and not surface.spread
    assert syn.fingerprint != surface.fingerprint
    # families and windows come from the shared part of the file
    assert syn.families == surface.families and syn.until_day == surface.until_day


def test_window_radius_grows_with_the_distance_weights():
    syn = config.load(engine="synoptic")
    assert syn.radius_per_weight == pytest.approx(0.75)
    j3 = syn.variables_for([3])
    assert syn.window_radius(["precip3h"], syn.variables_for([0])) == pytest.approx(0.75)
    assert syn.window_radius(["precip3h", "mslp"], j3) == pytest.approx(0.75 * 3**0.5)
    assert syn.window_radius(["mslp"], j3) == pytest.approx(0.75)  # rain left: dry
    assert syn.window_radius([], j3) == syn.central_radius
    # surface engine: fixed radius whatever the variables
    surface = config.load()
    assert surface.radius_per_weight is None
    assert surface.window_radius(["t2m"]) == surface.central_radius == 2.0
    # without radius_per_weight, the synoptic engine keeps the fixed radius
    from dataclasses import replace

    fixed = replace(syn, radius_per_weight=None, fingerprint="")
    assert fixed.window_radius(["mslp"], j3) == 2.0
    assert fixed.fingerprint != syn.fingerprint
    with pytest.raises(ValueError):
        replace(syn, radius_per_weight=0.0, fingerprint="")


def test_synoptic_config_rejects_bad_windows(tmp_path):
    p = tmp_path / "w.yml"
    p.write_text("synoptic:\n  windows: []\n")
    with pytest.raises(ValueError):
        config.load(p, engine="synoptic")
    p.write_text("distance: {}\n")
    with pytest.raises(ValueError):
        config.load(p, engine="synoptic")
    with pytest.raises(ValueError):
        config.load(engine="other")


def test_box_grid_is_shared_by_the_points_of_a_tile():
    spec = config.BoxSpec(half_lat=1.0, half_lon=1.5, grid=0.5)
    lats, lons = box_grid(45.9, 6.1, spec)
    assert list(lats) == [44.5, 45.0, 45.5, 46.0, 46.5]
    assert list(lons) == [5.0, 5.5, 6.0, 6.5, 7.0, 7.5, 8.0]
    lats2, lons2 = box_grid(45.1, 6.9, spec)
    assert np.array_equal(lats, lats2) and np.array_equal(lons, lons2)


def _mslp_store(root, model, members, leads):
    """Regular 0.25 deg grid 44-48 N, 4-9 E; mslp = 1000 + lat + 2 lon + member."""
    lats = np.round(np.arange(44.0, 48.01, 0.25), 2)
    lons = np.round(np.arange(4.0, 9.01, 0.25), 2)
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
    la, lo = np.meshgrid(lats, lons, indexing="ij")
    mslp = 1000.0 + la + 2 * lo + np.arange(members)[:, None, None, None] + 0 * np.zeros(shape)
    for name, values in (("mslp", mslp), ("t2m", np.full(shape, 5.0))):
        a = g.create_array(
            name,
            shape=shape,
            dtype="float32",
            chunks=(members, len(leads), 8, 8),
            fill_value=np.nan,
            dimension_names=["member", "time", "lat", "lon"],
        )
        a[...] = np.asarray(values, dtype="float32")
    (root / model / "latest.json").write_text(
        json.dumps({"run": RUN.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": path.name})
    )
    return RunStore(root / model, model)


def test_read_boxes_bilinear_and_outside_points(tmp_path):
    store = _mslp_store(tmp_path, "ifs-ens", 3, [0, 3, 6])
    run, path = store.latest()
    src = store.open(path)
    lats = np.array([43.5, 45.1, 46.3])  # 43.5 is south of the grid
    lons = np.array([5.05, 8.9, 9.5])  # 9.5 is east of the grid
    (res,) = read_boxes([BoxRequest(src, "ifs-ens", run, lats, lons, ["mslp", "absent"])])
    v = res.series["mslp"]
    assert v.shape == (3, 3, 9) and "absent" not in res.series
    grid = v.reshape(3, 3, 3, 3)  # member, time, lat, lon
    expect = 1000 + lats[1:, None] + 2 * lons[None, :2]
    assert np.allclose(grid[0, 0, 1:, :2], expect, atol=1e-3)
    assert np.allclose(grid[2, 1, 1:, :2], expect + 2, atol=1e-3)
    assert np.isnan(grid[:, :, 0, :]).all() and np.isnan(grid[:, :, :, 2]).all()
    far = read_boxes([BoxRequest(src, "ifs-ens", run, np.array([30.0]), np.array([0.0]), ["mslp"])])
    assert isinstance(far[0], OutOfDomain)
    # from start on only; a run ending before start has no box
    (late,) = read_boxes([BoxRequest(src, "ifs-ens", run, lats, lons, ["mslp"], run + 3 * H)])
    assert late.times == [run + 3 * H, run + 6 * H] and late.series["mslp"].shape == (3, 2, 9)
    assert np.allclose(late.series["mslp"], v[:, 1:], equal_nan=True)
    gone = read_boxes([BoxRequest(src, "ifs-ens", run, lats, lons, ["mslp"], run + 9 * H)])
    assert isinstance(gone[0], OutOfDomain)


def test_read_models_reads_the_box_of_long_runs_only(tmp_path):
    long = _mslp_store(tmp_path, "ifs-ens", 2, list(range(0, 121, 3)))
    short = _mslp_store(tmp_path, "arome-pe", 2, list(range(0, 49, 3)))
    lats, lons = np.array([45.5, 46.0]), np.array([6.0, 6.5, 7.0])
    plan = BoxPlan(lats, lons, ("mslp",), after=RUN + 60 * H)
    reads, errors = read_models({"ifs-ens": long, "arome-pe": short}, 45.6, 6.4, plan)
    assert not errors
    by = {r.model: r for r in reads}
    assert by["ifs-ens"].box["mslp"].shape == (2, 41, 6)  # no start: every time
    late = BoxPlan(lats, lons, ("mslp",), after=RUN + 60 * H, start=RUN + 48 * H)
    reads2, _ = read_models({"ifs-ens": long}, 45.6, 6.4, late)
    assert reads2[0].box["mslp"].shape == (2, 25, 6)
    assert reads2[0].box_times[0] == RUN + 48 * H and len(reads2[0].times) == 41
    assert by["arome-pe"].box == {}
    assert by["ifs-ens"].series["mslp"].shape == (2, 41)  # mslp at the point too
    assert by["ifs-ens"].box_ms > 0 and by["ifs-ens"].box_ms <= by["ifs-ens"].read_ms
    reads, _ = read_models({"ifs-ens": long}, 45.6, 6.4)
    assert reads[0].box_ms == 0.0


def test_box_plan_starts_at_the_first_box_window():
    syn = config.load(engine="synoptic")
    now = datetime(2026, 12, 6, 10, tzinfo=UTC)
    plan = box_plan(45.9, 6.1, syn, now)
    # J+2 starts on 2026-12-08 00 UTC; a run must last 75 % of that day
    assert plan.after == datetime(2026, 12, 8, 18, tzinfo=UTC)
    assert plan.variables == ("mslp",)
    assert plan.start == datetime(2026, 12, 8, 0, tzinfo=UTC)
    assert box_plan(45.9, 6.1, config.load(), now) is None


def _read(model, members, *, step=3, last=168, rain=0.0, mslp=1010.0, box=True, lcc=50.0):
    times = [RUN + i * step * H for i in range(last // step + 1)]
    m, t = len(members), len(times)
    r = np.full((m, t), rain)
    r[:, 0] = np.nan
    series = {
        "t2m": np.full((m, t), 5.0),
        "u10": np.full((m, t), 2.0),
        "v10": np.zeros((m, t)),
        "lcc": np.broadcast_to(np.asarray(lcc, dtype=float).reshape(-1, 1), (m, t)).copy(),
        "precip_total": r,
        "mslp": np.broadcast_to(np.asarray(mslp, dtype=float).reshape(-1, 1), (m, t)).copy(),
    }
    out = ModelRead(model, RUN, list(members), times, series, 500.0)
    if box:
        p = np.broadcast_to(np.asarray(mslp, dtype=float).reshape(-1, 1, 1), (m, t, 6))
        out.box = {"mslp": p + np.linspace(0, 1, 6)}
    return out


def test_synoptic_days_single_dry_cluster_then_pressure_scenarios():
    syn = config.load(engine="synoptic")
    # IFS-ENS: two pressure scenarios 12 hPa apart, dry everywhere; ARPEGE
    # without a box (as an unstructured grid would be) is left out of the box windows.
    mslp = np.where(np.arange(1, 51) <= 30, 1005.0, 1017.0)
    reads = [
        _read("ifs-ens", range(1, 51), mslp=mslp),
        _read("arpege", [0], step=1, last=102, box=False),
    ]
    now = RUN + 4 * H
    res = cluster_days(reads, 45.9, 6.1, syn, elevation=500.0, now=now)
    body = res.body
    assert body["engine"] == "synoptic"
    first = body["windows"][0]
    assert first["days"] == [0, 1] and len(first["clusters"]) == 1
    assert first["clusters"][0]["probability"] == 1.0
    assert first["distance"]["variables"] == [] and "precip3h" in first["distance"]["dropped"]
    assert first["distance"]["single"]
    assert {m["model"] for m in first["models"]} == {"ifs-ens", "arpege"}
    j3 = next(w for w in body["windows"] if w["days"] == [3])
    assert j3["distance"]["variables"] == ["mslp"]  # rain dry: pressure decides
    assert [e["model"] for e in j3["excluded_models"]] == ["arpege"]
    assert "no mslp on the box" in j3["excluded_models"][0]["reason"]
    # Two scenarios 12 hPa apart: the mean (1009.8 hPa) lies between them, no
    # member within the radius (0.75): the central cluster keeps the closest
    # member only (at least one), the two scenarios are the tubes.
    probs = sorted(c["probability"] for c in j3["clusters"])
    assert probs == pytest.approx([0.02, 0.4, 0.58])
    msl = j3["clusters"][j3["most_likely"]]["series"]["pressure_msl"]["values"]
    assert msl[0] == pytest.approx(1005.0)
    j6 = next(w for w in body["windows"] if w["days"] == [6])
    assert j6["distance"]["variables"] == ["mslp"]
    assert j3["distance"]["radius"] == pytest.approx(0.75)


def test_surface_engine_output_unchanged_by_synoptic_fields():
    reads = [_read("ifs-ens", range(1, 51), rain=1.0)]
    res = cluster_point(reads, 45.9, 6.1, config.ClusterConfig(), elevation=500.0)
    assert "engine" not in res.body
    series = res.body["clusters"][0]["series"]
    assert "pressure_msl" not in series and "spread" not in series["temperature"]
    with pytest.raises(ValueError):  # dry and no other variable: still an error
        cluster_point(
            [_read("ifs-ens", range(1, 51))],
            45.9,
            6.1,
            config.ClusterConfig(variables={"precip3h": config.DistanceVariable(1.0, 1.0)}),
        )


def test_weighted_quantiles_and_cloud_modes():
    v = np.array([[0.0], [10.0], [90.0], [95.0]])
    w = np.array([1.0, 1.0, 1.0, 1.0])
    q = weighted_quantiles(v, w, (0.1, 0.5, 0.9))
    assert q[:, 0].tolist() == [0.0, 10.0, 95.0]
    modes = cloud_modes(v, w)
    assert modes["bimodal"] == [True] and modes["prob_above_50"] == [0.5]
    assert cloud_modes(np.array([[40.0], [45.0]]), np.ones(2))["bimodal"] == [False]


def test_synoptic_cluster_series_carry_spread_and_bimodal_clouds():
    syn = config.load(engine="synoptic")
    lcc = np.where(np.arange(1, 51) <= 25, 0.0, 95.0)
    reads = [_read("ifs-ens", range(1, 51), lcc=lcc)]
    res = cluster_days(reads, 45.9, 6.1, syn, elevation=500.0, now=RUN + 4 * H, until_day=1)
    (c,) = res.body["windows"][0]["clusters"]
    cloud = c["series"]["cloud_l"]
    assert all(cloud["bimodal"]) and cloud["prob_above_50"][0] == 0.5
    assert cloud["spread"]["p10"][0] == 0.0 and cloud["spread"]["p90"][0] == 95.0
    assert "spread" in c["series"]["temperature"]


def test_lone_small_tube_goes_to_others_in_the_synoptic_engine():
    from dataclasses import replace

    syn = config.load(engine="synoptic")
    mslp = np.where(np.arange(1, 51) == 50, 1060.0, 1015.0)  # one member far away
    reads = [_read("ifs-ens", range(1, 51), mslp=mslp)]

    def j6(cfg):
        body = cluster_days(reads, 45.9, 6.1, cfg, elevation=500.0, now=RUN + 4 * H).body
        return next(w for w in body["windows"] if w["days"] == [6])

    kinds = [c["kind"] for c in j6(syn)["clusters"]]
    assert kinds == ["central", "others"]
    kinds = [c["kind"] for c in j6(replace(syn, others_min_tubes=2, fingerprint=""))["clusters"]]
    assert kinds == ["central", "tube"]


def test_cluster_of_short_runs_takes_the_window_mean_where_it_has_no_member():
    # IFS-ENS to +54 h at 5 degC; AROME-PE ending at +42 h at 15 degC: its own
    # cluster, with no member at 45 and 48 h of the 0-48 h window.
    long = _read("ifs-ens", range(1, 51), step=3, last=54, rain=1.0)
    short = _read("arome-pe", range(1, 26), step=1, last=42, rain=1.0)
    short.series["t2m"][:] = 15.0
    res = cluster_point(
        [long, short],
        45.9,
        6.1,
        config.ClusterConfig(),
        elevation=500.0,
        start=RUN + 3 * H,
        end=RUN + 48 * H,
        hourly=True,
        now=RUN + 1 * H,
    )
    body = res.body
    times = body["times"]
    warm = next(c for c in body["clusters"] if "arome-pe" in c["by_model"])
    values = warm["series"]["temperature"]["values"]
    assert None not in values
    gap = [k for k, t in enumerate(times) if t > "2026-12-07T18:00:00Z"]  # after +42 h
    assert gap and warm["window_mean_steps"] == gap
    assert values[gap[0]] == pytest.approx(5.0, abs=0.1)  # window mean: IFS-ENS only there
    assert values[0] == pytest.approx(15.0, abs=0.1)
    cold = next(c for c in body["clusters"] if "arome-pe" not in c["by_model"])
    assert "window_mean_steps" not in cold
    hourly = warm["hourly"]
    assert None not in hourly["series"]["temperature"]["values"]
    assert hourly["window_mean_hours"]  # the hours after +42 h
    assert None not in hourly["series"]["wind_speed"]["values"]


def test_excluded_previous_run_is_marked():
    from clusters.bench import _run_label

    syn = config.load(engine="synoptic")
    now = RUN + 4 * H
    current = _read("arome-pe", range(1, 26), step=1, last=48)
    old = _read("arome-pe", range(1, 26), step=1, last=48)
    old.run, old.previous, old.age_hours = RUN - 6 * H, True, 6.0
    old.times = [t - 6 * H for t in old.times]
    ens = _read("ifs-ens", range(1, 51), last=168, rain=1.0)
    body = cluster_days([ens, current, old], 45.9, 6.1, syn, elevation=500.0, now=now).body
    j3 = next(w for w in body["windows"] if w["days"] == [3])
    pe = [e for e in j3["excluded_models"] if e["model"] == "arome-pe"]
    assert sorted(e.get("previous", False) for e in pe) == [False, True]
    assert {e["run"] for e in pe} == {"2026-12-06T00:00:00Z", "2026-12-05T18:00:00Z"}
    old_entry = next(e for e in pe if e.get("previous"))
    assert _run_label(old_entry) == "arome-pe 05/12 18Z (previous)"
