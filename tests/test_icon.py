"""DWD ICON-D2: download client (v1 feed) and conversion to Zarr on the native grid."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from pathlib import Path

import eccodes
import httpx
import numpy as np
import pytest
import zarr

from ingest import icon_convert
from ingest.dwd_icon import (
    BASE_URL,
    ICON_D2,
    ICON_D2_EPS,
    IconClient,
    IconFile,
    IconModel,
    candidate_runs,
    estimate,
    step_label,
)
from ingest.icon_zarr import (
    ICON_D2_VARIABLES,
    STATIC_CHUNK,
    IconProfile,
    convert_run,
    edge_distance_km,
    label_member,
    morton_order,
    select_cells,
    to_degrees,
)
from ingest.meteofrance_paquets import RunStage
from ingest.meteofrance_wcs import BBox, RateLimiter, RetryPolicy
from ingest.mf_paquets_zarr import end_step_hours
from point.reader import read_raw

RUN = datetime(2026, 12, 5, 12, tzinfo=UTC)
UUID = "c6b12daa91ad64045b26c1b6452a2a20"

# --------------------------------------------------------------------------- GRIB helpers

# DWD parameter -> (category, number, (level type, level), kind) in discipline 0.
PARAMS = {
    "T_2M": (0, 0, (103, 2), "instant"),
    "U_10M": (2, 2, (103, 10), "instant"),
    "V_10M": (2, 3, (103, 10), "instant"),
    "VMAX_10M": (2, 22, (103, 10), "max"),
    "TOT_PREC": (1, 52, (1, 0), "accum"),
    "SNOW_GSP": (1, 56, (1, 0), "accum"),
    "SNOW_CON": (1, 55, (1, 0), "accum"),
    "CLCL": (6, 3, (1, 0), "instant"),
    "PMSL": (3, 1, (101, 0), "instant"),
    "HSURF": (3, 6, (1, 0), "instant"),
    "CLAT": (191, 1, (1, 0), "instant"),
    "CLON": (191, 2, (1, 0), "instant"),
}


def cell_message(param: str, step: int, values: np.ndarray, uuid: str = UUID) -> bytes:
    cat, num, (ltype, level), kind = PARAMS[param]
    gid = eccodes.codes_grib_new_from_samples("GRIB2")
    try:
        eccodes.codes_set_string(gid, "centre", "edzw")
        eccodes.codes_set(gid, "gridDefinitionTemplateNumber", 101)
        eccodes.codes_set(gid, "numberOfGridUsed", 47)
        eccodes.codes_set(gid, "numberOfGridInReference", 1)
        eccodes.codes_set_string(gid, "uuidOfHGrid", uuid)
        if kind != "instant":
            eccodes.codes_set(gid, "productDefinitionTemplateNumber", 8)
        eccodes.codes_set(gid, "discipline", 0)
        eccodes.codes_set(gid, "parameterCategory", cat)
        eccodes.codes_set(gid, "parameterNumber", num)
        eccodes.codes_set(gid, "typeOfFirstFixedSurface", ltype)
        eccodes.codes_set(gid, "scaledValueOfFirstFixedSurface", level)
        # Real DWD files count steps in minutes: eccodes reads endStep as "1440m".
        eccodes.codes_set(gid, "stepUnits", 0)
        if kind == "instant":
            eccodes.codes_set(gid, "step", step * 60)
        else:
            eccodes.codes_set_string(gid, "stepType", kind)
            start = 0 if kind == "accum" else max(step - 1, 0)
            eccodes.codes_set(gid, "startStep", start * 60)
            eccodes.codes_set(gid, "endStep", step * 60)
        eccodes.codes_set(gid, "bitsPerValue", 24)
        v = np.asarray(values, dtype=np.float64)
        if np.isnan(v).any():
            eccodes.codes_set(gid, "bitmapPresent", 1)
            eccodes.codes_set_double(gid, "missingValue", 9999.0)
            v = np.where(np.isnan(v), 9999.0, v)
        eccodes.codes_set_values(gid, v)
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


# A small "domain": cells every 0.04° over 44..47.96 N, 0..5.96 E, the 3 western
# columns masked (no data), as a DWD bitmap would.
LATS = np.arange(44.0, 48.0, 0.04)
LONS = np.arange(0.0, 6.0, 0.04)
GLAT, GLON = (a.ravel() for a in np.meshgrid(LATS, LONS, indexing="ij"))
rng = np.random.default_rng(0)
PERM = rng.permutation(GLAT.size)  # DWD cells come in no geographic order
CLAT, CLON = GLAT[PERM], GLON[PERM]
N = CLAT.size
MASKED = CLON < 0.11


def field_values(param: str, step: int) -> np.ndarray:
    if param == "CLAT":
        return np.radians(CLAT)  # DWD may send radians: the converter handles both
    if param == "CLON":
        return np.radians(CLON)
    base = {
        "T_2M": 280.0 + step,  # K
        "U_10M": 3.0,
        "V_10M": -2.0,
        "VMAX_10M": 10.0 + step,
        "TOT_PREC": 1.5 * step,  # kg m-2 since run start
        "SNOW_GSP": 0.5 * step,
        "SNOW_CON": 0.25 * step,
        "CLCL": 40.0,
        "PMSL": 101300.0,
        "HSURF": 0.0,
    }[param]
    v = np.full(N, base) + (CLAT - 44.0) * (100.0 if param == "HSURF" else 0.0)
    if param != "HSURF":
        v = np.where(MASKED, np.nan, v)
    return v


SMALL_PARAMS = (
    "T_2M",
    "U_10M",
    "V_10M",
    "VMAX_10M",
    "TOT_PREC",
    "SNOW_GSP",
    "SNOW_CON",
    "CLCL",
    "PMSL",
)
SMALL = IconModel(
    name="icon-d2",
    path="icon-d2",
    grid="test grid",
    params=SMALL_PARAMS,
    no_step_zero=("VMAX_10M", "TOT_PREC", "SNOW_GSP", "SNOW_CON"),
    max_lead_hours=3,
    rate_per_second=1000.0,
)
SMALL_PROFILE = IconProfile(
    variables=tuple(v for v in ICON_D2_VARIABLES if v.short_names[0] in (*SMALL_PARAMS, "HSURF"))
)
SMALL_EPS = IconModel(
    name="icon-d2-eps",
    path="icon-d2-eps",
    grid="test grid",
    params=SMALL_PARAMS,
    no_step_zero=("VMAX_10M", "TOT_PREC", "SNOW_GSP", "SNOW_CON"),
    max_lead_hours=3,
    rate_per_second=1000.0,
    run_hours=(0, 6, 12, 18),
    members=(1, 2),
    static_path="icon-d2",
)
SMALL_EPS_PROFILE = IconProfile(variables=SMALL_PROFILE.variables, chunk_cells=64)


class FakeDwd:
    """opendata.dwd.de v1: files present in ``self.files`` (URL -> bytes)."""

    def __init__(self, model: IconModel = SMALL, runs=(RUN,), last_step: int | None = None):
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_once: set[str] = set()
        for run in runs:
            for e in model.entries():
                if last_step is not None and run == runs[0] and e.step > last_step:
                    continue
                url = model.file_url(BASE_URL, run, e.param, e.step, e.member)
                values = field_values(e.param, e.step)
                if e.param == "T_2M":
                    values = values + e.member  # members told apart
                self.files[url] = cell_message(e.param, e.step, values)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((request.method, url))
        if url in self.fail_once:
            self.fail_once.discard(url)
            return httpx.Response(503)
        if url not in self.files:
            return httpx.Response(404)
        body = b"" if request.method == "HEAD" else self.files[url]
        return httpx.Response(200, content=body)


def make_client(fake: FakeDwd, model: IconModel = SMALL) -> IconClient:
    http = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return IconClient(
        model,
        http,
        limiter=RateLimiter(1000.0),
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        sleep=lambda s: None,
        rng=random.Random(0),
        workers=2,
    )


def stage_run(tmp_path: Path, model: IconModel = SMALL) -> Path:
    raw = tmp_path / "raw" / model.name
    report = make_client(FakeDwd(model), model).download_run(RUN, raw)
    assert report.complete, report.failed
    return raw


# --------------------------------------------------------------------------- client


def test_file_url_follows_the_v1_layout():
    url = ICON_D2.file_url(BASE_URL, RUN, "T_2M", 21)
    assert url == (
        "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/T_2M/r/"
        "2026-12-05T12%3A00/s/PT021H00M.grib2"
    )


def test_files_skip_step_zero_of_accumulations_and_read_statics_once():
    files = ICON_D2.files()
    assert files[:3] == [("CLAT", 0), ("CLON", 0), ("HSURF", 0)]
    assert ("TOT_PREC", 0) not in files and ("TOT_PREC", 1) in files
    assert ("T_2M", 0) in files and ("T_2M", 48) in files
    assert len(files) == 3 + 15 * 49 - 4


def test_candidate_runs_are_every_three_hours_newest_first():
    model = IconModel("x", "x", "g", ("T_2M",), candidates=3)
    now = datetime(2026, 12, 5, 13, 50, tzinfo=UTC)
    assert candidate_runs(model, now) == [datetime(2026, 12, 5, h, tzinfo=UTC) for h in (12, 9, 6)]


def test_download_run_stages_every_file_and_the_manifest(tmp_path):
    fake = FakeDwd()
    raw = tmp_path / "raw"
    report = make_client(fake).download_run(RUN, raw)
    assert report.complete and report.fetched == len(SMALL.files()) and not report.failed
    stage = RunStage(raw, RUN)
    manifest = stage.read_manifest()
    assert manifest["model"] == "icon-d2"
    assert manifest["packages"]["TOT_PREC"] == ["001H", "002H", "003H"]
    assert manifest["packages"]["T_2M"] == ["000H", "001H", "002H", "003H"]
    assert (stage.path / "CLAT" / "000H.grib2").read_bytes().startswith(b"GRIB")
    # Rerun: nothing fetched again.
    again = make_client(fake).download_run(RUN, raw)
    assert again.fetched == 0 and again.skipped == len(SMALL.files())


def test_a_missing_file_leaves_the_run_incomplete(tmp_path):
    fake = FakeDwd()
    del fake.files[SMALL.file_url(BASE_URL, RUN, "CLCL", 2)]
    report = make_client(fake).download_run(RUN, tmp_path)
    assert not report.complete
    assert [(p, s) for p, s, _ in report.failed] == [("CLCL", 2)]
    assert RunStage(tmp_path, RUN).read_manifest() is None


def test_a_503_is_retried(tmp_path):
    fake = FakeDwd()
    url = SMALL.file_url(BASE_URL, RUN, "T_2M", 1)
    fake.fail_once.add(url)
    client = make_client(fake)
    report = client.download_run(RUN, tmp_path)
    assert report.complete and report.throttled == 1


def test_fetch_latest_skips_a_run_still_being_published(tmp_path):
    older = datetime(2026, 12, 5, 9, tzinfo=UTC)
    fake = FakeDwd(runs=(RUN, older), last_step=2)  # 12z lacks +3 h
    client = make_client(fake)
    report = client.fetch_latest(tmp_path, now=datetime(2026, 12, 5, 14, tzinfo=UTC))
    assert report.run == older and report.complete
    assert not RunStage(tmp_path, RUN).path.exists()  # nothing fetched for 12z
    # Next call, 12z complete now: it is staged; then nothing more to do.
    for param, step in SMALL.files():
        url = SMALL.file_url(BASE_URL, RUN, param, step)
        fake.files[url] = cell_message(param, step, field_values(param, step))
    report = client.fetch_latest(tmp_path, now=datetime(2026, 12, 5, 14, tzinfo=UTC))
    assert report.run == RUN and report.fetched == len(SMALL.files())
    report = client.fetch_latest(tmp_path, now=datetime(2026, 12, 5, 14, tzinfo=UTC))
    assert report.run == RUN and report.fetched == 0 and report.complete


def test_is_published_only_heads_the_last_lead_time(tmp_path):
    fake = FakeDwd()
    assert make_client(fake).is_published(RUN)
    assert all(m == "HEAD" and "PT003H00M" in u for m, u in fake.calls)
    assert len(fake.calls) == len(SMALL.params)


# --------------------------------------------------------------------------- cells


def test_to_degrees_converts_radians_only():
    lat, lon = to_degrees(np.radians([45.0]), np.radians([2.0]))
    assert lat[0] == pytest.approx(45.0) and lon[0] == pytest.approx(2.0)
    lat, lon = to_degrees(np.array([45.0]), np.array([2.0]))
    assert lat[0] == 45.0 and lon[0] == 2.0


def test_morton_order_keeps_chunks_compact():
    order = morton_order(CLAT, CLON)
    first = order[:64]
    # 64 consecutive cells of a 0.04° lattice: an 8 x 8 patch, 0.28° wide.
    assert np.ptp(CLAT[first]) < 0.3 and np.ptp(CLON[first]) < 0.3


def test_select_cells_crops_to_the_box():
    idx = select_cells(CLAT, CLON, BBox(44.99, 46.01, 0.99, 2.01))
    assert idx.size == 26 * 26
    assert CLAT[idx].min() >= 44.99 and CLON[idx].max() <= 2.01
    with pytest.raises(ValueError, match="no model cell"):
        select_cells(CLAT, CLON, BBox(30.0, 31.0, 1.0, 2.0))


def test_edge_distance_is_small_at_the_edge_and_capped_inside():
    valid = ~MASKED
    pts = np.array(
        [
            np.argmin(np.hypot(CLAT - la, CLON - lo))
            for la, lo in ((46.0, 3.0), (44.02, 3.0), (46.0, 0.2), (47.5, 3.0))
        ]
    )
    d = edge_distance_km(CLAT, CLON, valid, pts, cap_km=100.0)
    assert d[0] == 100.0  # centre: > 100 km from every edge
    assert d[1] < 8.0  # south edge
    assert d[2] < 12.0  # next to the masked columns
    assert 45.0 < d[3] < 65.0  # ~0.5° from the north edge (~55 km)


def test_edge_distance_ignores_holes_inside_the_domain():
    hole = (np.abs(CLAT - 46.5) < 0.1) & (np.abs(CLON - 3.0) < 0.1)
    pts = np.array([np.argmin(np.hypot(CLAT - 46.0, CLON - 3.0))])
    d = edge_distance_km(CLAT, CLON, ~MASKED & ~hole, pts, cap_km=100.0)
    assert d[0] == 100.0  # the hole 55 km away is not an edge


# --------------------------------------------------------------------------- conversion


def test_convert_run_writes_the_native_grid_store(tmp_path):
    raw = stage_run(tmp_path)
    out = tmp_path / "zarr" / "icon-d2"
    report = convert_run(raw, RUN, out, profile=SMALL_PROFILE)
    assert report.path == out / "20261205T12Z.zarr"
    assert report.cells == N and report.steps == [0, 1, 2, 3]
    assert set(report.variables) == {
        "t2m",
        "u10",
        "v10",
        "gust10",
        "precip_total",
        "snow",
        "lcc",
        "mslp",
        "orog",
        "edge_distance",
    }
    root = zarr.open_group(str(report.path), mode="r")
    assert root.attrs["grid_type"] == "unstructured" and root.attrs["grid_uuid"] == UUID
    assert root.attrs["license"] == "CC BY 4.0"
    g = root["surface"]
    assert g["t2m"].shape == (1, 4, N)
    assert list(g["t2m"].metadata.dimension_names) == ["member", "time", "cell"]
    assert g["t2m"].chunks == (1, 4, 1024)
    cell = g["cell"][:]
    lat, lon = g["lat"][:], g["lon"][:]
    # CLAT/CLON go through GRIB packing: equal to ~1e-6 degree.
    np.testing.assert_allclose(lat, CLAT[cell], atol=1e-5)
    np.testing.assert_allclose(lon, CLON[cell], atol=1e-5)
    assert g["time"][:].tolist() == [0, 3600, 7200, 10800]

    ok = ~MASKED[cell]
    t2m = g["t2m"][0]
    expected = np.broadcast_to(np.array([[6.85], [7.85], [8.85], [9.85]]), t2m[:, ok].shape)
    np.testing.assert_allclose(t2m[:, ok], expected, atol=1e-3)
    assert np.isnan(t2m[:, ~ok]).all()  # bitmap cells stay NaN
    np.testing.assert_allclose(g["mslp"][0][:, ok], 1013.0, atol=1e-3)
    precip = g["precip_total"][0]
    assert np.isnan(precip[0]).all()
    np.testing.assert_allclose(precip[1:, ok], 1.5, atol=1e-3)  # per step
    np.testing.assert_allclose(g["snow"][0][1:, ok], 0.75, atol=1e-3)  # GSP + CON
    gust = g["gust10"][0]
    assert np.isnan(gust[0]).all()
    np.testing.assert_allclose(gust[3, ok], 13.0, atol=1e-3)
    np.testing.assert_allclose(g["orog"][:], (lat - 44.0) * 100.0, atol=0.01)
    edge = g["edge_distance"][:]
    assert edge.shape == (N,) and edge.max() <= 100.0
    assert edge[np.argmin(np.hypot(lat - 46.0, lon - 3.0))] == 100.0
    assert g["precip_total"].attrs["units"] == "mm"
    assert g["t2m"].attrs["units"] == "degC"


def test_convert_run_crops_to_the_bounding_box(tmp_path):
    raw = stage_run(tmp_path)
    report = convert_run(
        raw, RUN, tmp_path / "z", profile=SMALL_PROFILE, bbox=BBox(44.99, 46.01, 0.99, 2.01)
    )
    assert report.cells == 676
    g = zarr.open_group(str(report.path), mode="r")["surface"]
    assert g["t2m"].shape == (1, 4, 676) and g["t2m"].chunks == (1, 4, 676)


def test_convert_run_rejects_a_field_on_another_grid(tmp_path):
    raw = stage_run(tmp_path)
    path = RunStage(raw, RUN).path / "CLCL" / "002H.grib2"
    path.write_bytes(cell_message("CLCL", 2, field_values("CLCL", 2), uuid="00" * 16))
    with pytest.raises(ValueError, match="grid differs"):
        convert_run(raw, RUN, tmp_path / "z", profile=SMALL_PROFILE)
    assert not (tmp_path / "z" / "20261205T12Z.zarr").exists()


def test_convert_run_requires_the_core_variables(tmp_path):
    raw = stage_run(tmp_path)
    stage = RunStage(raw, RUN)
    manifest = stage.read_manifest()
    del manifest["packages"]["TOT_PREC"]
    stage.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="precip_total"):
        convert_run(raw, RUN, tmp_path / "z", profile=SMALL_PROFILE)


def test_cli_convert_publishes_and_points_latest(tmp_path, monkeypatch):
    stage_run(tmp_path)
    monkeypatch.setitem(icon_convert.PROFILES, "icon-d2", SMALL_PROFILE)
    code = icon_convert.main(
        ["convert", "--raw", str(tmp_path / "raw"), "--out", str(tmp_path / "zarr")]
    )
    assert code == 0
    latest = json.loads((tmp_path / "zarr" / "icon-d2" / "latest.json").read_text())
    assert latest == {"run": "2026-12-05T12:00:00Z", "path": "20261205T12Z.zarr"}
    # Nothing new the second time.
    assert (
        icon_convert.main(
            ["convert", "--raw", str(tmp_path / "raw"), "--out", str(tmp_path / "zarr")]
        )
        == 0
    )


def test_step_label():
    assert step_label(7) == "007H"


def test_staged_messages_count_steps_in_minutes_like_dwd():
    # The DWD files of 2026-12-05 18z made eccodes answer "0m" at +0 h, which
    # broke ``int(endStep)``; whole hours come back as plain numbers.
    def end_step(param: str, step: int):
        gid = eccodes.codes_new_from_message(cell_message(param, step, field_values(param, step)))
        try:
            return eccodes.codes_get(gid, "endStep")
        finally:
            eccodes.codes_release(gid)

    assert end_step("CLAT", 0) == "0m"
    assert end_step("T_2M", 24) == 24


@pytest.mark.parametrize(
    ("value", "units", "hours"),
    [
        ("0m", "0", 0),
        ("1440m", "0", 24),
        (24, "1", 24),
        ("24", "1", 24),
        ("90m", "0", 1),
        ("1440", "0", 24),
        ("2D", "1", 48),
        ("7200s", "13", 2),
    ],
)
def test_end_step_hours(value, units, hours):
    assert end_step_hours(value, units) == hours


def test_end_step_hours_rejects_unknown_units():
    with pytest.raises(ValueError):
        end_step_hours("3x", "1")


# --------------------------------------------------------------------------- ensemble


def test_eps_urls_have_the_member_and_take_the_grid_from_icon_d2():
    url = ICON_D2_EPS.file_url(BASE_URL, RUN, "T_2M", 21, 6)
    assert url == (
        "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2-eps/p/T_2M/"
        "r/2026-12-05T12%3A00/e/06/s/PT021H00M.grib2"
    )
    assert ICON_D2_EPS.file_url(BASE_URL, RUN, "CLAT", 0) == (
        "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/CLAT/"
        "r/2026-12-05T12%3A00/s/PT000H00M.grib2"
    )
    assert ICON_D2_EPS.members == tuple(range(1, 21))
    assert ICON_D2_EPS.run_hours == (0, 6, 12, 18)


def test_eps_entries_cover_every_member_and_statics_once():
    entries = ICON_D2_EPS.entries()
    statics = [e for e in entries if e.param in ("CLAT", "CLON", "HSURF")]
    assert [(e.param, e.member) for e in statics] == [("CLAT", 0), ("CLON", 0), ("HSURF", 0)]
    n_params = len(ICON_D2_EPS.params)
    per_member = n_params * 49 - len(ICON_D2_EPS.no_step_zero)
    assert len(entries) == 3 + 20 * per_member
    assert IconFile("T_2M", 7, 3).label == "e03/007H"
    assert IconFile("T_2M", 7).label == "007H"
    assert "members" in estimate(ICON_D2_EPS)


def test_label_member():
    assert label_member("012H") == 0
    assert label_member("e07/012H") == 7
    with pytest.raises(ValueError):
        label_member("x7/012H")


def test_eps_download_stages_members_and_is_published_heads_the_last_member(tmp_path):
    fake = FakeDwd(SMALL_EPS)
    client = make_client(fake, SMALL_EPS)
    assert client.is_published(RUN)
    heads = [u for m, u in fake.calls if m == "HEAD"]
    assert heads and all("/e/02/" in u for u in heads)
    raw = tmp_path / "raw"
    report = client.download_run(RUN, raw)
    assert report.complete and report.fetched == len(SMALL_EPS.entries())
    stage = RunStage(raw, RUN)
    assert (stage.path / "T_2M" / "e02" / "003H.grib2").exists()
    assert (stage.path / "CLAT" / "000H.grib2").exists()
    manifest = stage.read_manifest()
    assert manifest["packages"]["T_2M"][:2] == ["e01/000H", "e02/000H"]
    assert manifest["packages"]["CLAT"] == ["000H"]


def test_convert_eps_run_stacks_members(tmp_path):
    raw = stage_run(tmp_path, SMALL_EPS)
    report = convert_run(raw, RUN, tmp_path / "z", profile=SMALL_EPS_PROFILE)
    g = zarr.open_group(str(report.path), mode="r")["surface"]
    assert g["member"][:].tolist() == [1, 2]
    assert g["t2m"].shape == (2, 4, N) and g["t2m"].chunks == (2, 4, 64)
    ok = ~MASKED[g["cell"][:]]
    t2m = g["t2m"][:]
    np.testing.assert_allclose(t2m[1, :, ok] - t2m[0, :, ok], 1.0, atol=1e-3)
    precip = g["precip_total"][:]
    assert np.isnan(precip[:, 0]).all()
    np.testing.assert_allclose(precip[:, 1:][:, :, ok], 1.5, atol=1e-3)  # per step, both
    assert g["orog"].shape == (N,) and g["edge_distance"].shape == (N,)
    # Statics are not chunked like the data: ~3000 files per array otherwise.
    assert g["edge_distance"].chunks == (min(STATIC_CHUNK, N),)


def test_eps_store_reads_every_member_at_a_point(tmp_path):
    raw = stage_run(tmp_path, SMALL_EPS)
    report = convert_run(raw, RUN, tmp_path / "z", profile=SMALL_EPS_PROFILE)
    g = zarr.open_group(str(report.path), mode="r")["surface"]
    lat, lon = g["lat"][:], g["lon"][:]
    edge = g["edge_distance"][:]
    k = int(np.argmax(np.where(MASKED[g["cell"][:]], -1, edge)))
    data = read_raw(g, "icon-d2-eps", RUN, float(lat[k]), float(lon[k]), member=None)
    assert data.members == [1, 2] and data.series["t2m"].shape == (2, 4)
    np.testing.assert_allclose(data.series["t2m"][1] - data.series["t2m"][0], 1.0, atol=1e-3)
