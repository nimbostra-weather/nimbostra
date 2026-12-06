"""Tests for NOAA GEFS: one file per member, 6 h buckets, low cloud cover on a coarser grid."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import numpy as np
import pytest
import zarr

eccodes = pytest.importorskip("eccodes")

from fastapi.testclient import TestClient
from test_mf_paquets_zarr import LAT_N, LON_W, NI, NJ, STEP
from test_point import make_store

from api.app import KNOWN_MODELS, Settings, create_app
from ingest.ecmwf_opendata import estimate
from ingest.health import max_age_for
from ingest.meteofrance_paquets import RunStage
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy
from ingest.mf_paquets_zarr import PROFILES, convert_run, from_buckets, regrid_bilinear
from ingest.noaa_opendata import (
    GEFS_025,
    GEFS_SOURCES,
    IdxField,
    NoaaClient,
    gefs_model,
    parse_idx,
    select_idx,
)
from ingest.zarr_writer import DecodedField

RUN = datetime(2026, 12, 6, 12, tzinfo=UTC)
AWS = GEFS_SOURCES["aws"]


# --------------------------------------------------------------------------- model


def test_gefs_has_one_part_per_member_and_product():
    parts = (GEFS_025, *GEFS_025.extra)
    assert len(parts) == 62
    assert [p.package for p in parts[:2]] == ["sp00", "sp01"]
    assert parts[31].package == "lc00" and parts[-1].package == "lc30"
    assert GEFS_025.file_url(AWS, RUN, 9) == (
        "https://noaa-gefs-pds.s3.amazonaws.com/gefs.20261206/12/atmos/pgrb2sp25/"
        "gec00.t12z.pgrb2s.0p25.f009"
    )
    assert parts[-1].index_url(AWS, RUN, 204).endswith("/pgrb2bp5/gep30.t12z.pgrb2b.0p50.f204.idx")
    assert GEFS_025.file_workers > 1


def test_gefs_steps_are_three_hourly_to_204():
    steps = GEFS_025.steps(RUN)
    assert steps[:3] == [0, 3, 6] and steps[-1] == 204 and len(steps) == 69


def test_estimate_counts_every_member_file():
    text = estimate(gefs_model(2), RUN)
    assert text.startswith("69 lead times")


def test_bucket_labels():
    apcp = IdxField("APCP", "surface", "bucket_accum")
    assert apcp.time_labels(0) == ()
    assert apcp.time_labels(3) == ("0-3 hour acc fcst",)
    assert apcp.time_labels(6) == ("0-6 hour acc fcst",)
    assert apcp.time_labels(9) == ("6-9 hour acc fcst",)
    assert apcp.time_labels(204) == ("198-204 hour acc fcst",)
    lcc = IdxField("TCDC", "low cloud layer", "bucket_mean")
    assert lcc.time_labels(12) == ("6-12 hour ave fcst",)


# Real lines of gep01.t12z.pgrb2s.0p25.f009.idx (2026-12-06), offsets shortened.
REAL_SP_IDX = """\
1:0:d=2026120612:VIS:surface:9 hour fcst:ENS=+1
2:10:d=2026120612:GUST:surface:9 hour fcst:ENS=+1
3:20:d=2026120612:MSLET:mean sea level:9 hour fcst:ENS=+1
4:30:d=2026120612:PRES:surface:9 hour fcst:ENS=+1
10:40:d=2026120612:TMP:2 m above ground:9 hour fcst:ENS=+1
12:50:d=2026120612:RH:2 m above ground:9 hour fcst:ENS=+1
15:60:d=2026120612:UGRD:10 m above ground:9 hour fcst:ENS=+1
16:70:d=2026120612:VGRD:10 m above ground:9 hour fcst:ENS=+1
18:80:d=2026120612:APCP:surface:6-9 hour acc fcst:ENS=+1
28:90:d=2026120612:TCDC:entire atmosphere:6-9 hour ave fcst:ENS=+1
38:100:d=2026120612:PRMSL:mean sea level:9 hour fcst:ENS=+1
"""


def test_select_reads_the_bucket_fields():
    recs, lacking = select_idx(parse_idx(REAL_SP_IDX), GEFS_025, RUN, 9)
    assert [r.name for r in recs] == [
        "GUST:surface",
        "PRES:surface",
        "TMP:2 m above ground",
        "RH:2 m above ground",
        "UGRD:10 m above ground",
        "VGRD:10 m above ground",
        "APCP:surface",
        "TCDC:entire atmosphere",
        "PRMSL:mean sea level",
    ]
    assert lacking == []


# --------------------------------------------------------------------------- conversion helpers


def test_from_buckets_accumulation():
    steps = np.array([0, 3, 6, 9, 12])
    buckets = np.array([np.nan, 1.0, 3.0, 2.0, 2.5])[:, None]  # 0-3, 0-6, 6-9, 6-12
    out = from_buckets(buckets, steps, 6)[:, 0]
    assert np.isnan(out[0]) and out[1:] == pytest.approx([1.0, 2.0, 2.0, 0.5])


def test_from_buckets_mean():
    steps = np.array([0, 3, 6, 9, 12])
    # 0-3 mean 20, 0-6 mean 50 (so 3-6: 80), 6-9 mean 10, 6-12 mean 40 (so 9-12: 70).
    means = np.array([np.nan, 20.0, 50.0, 10.0, 40.0])[:, None]
    out = from_buckets(means, steps, 6, mean=True)[:, 0]
    assert out[1:] == pytest.approx([20.0, 80.0, 10.0, 70.0])


def test_from_buckets_skips_a_missing_step():
    steps = np.array([0, 3, 6, 9])
    vals = np.array([np.nan, np.nan, 3.0, 2.0])[:, None]
    out = from_buckets(vals, steps, 6)[:, 0]
    # +3 h missing: the +6 h bucket total covers 0-6, +9 h starts a new bucket.
    assert np.isnan(out[1]) and out[2:] == pytest.approx([3.0, 2.0])


def test_regrid_bilinear():
    lats, lons = np.array([0.0, 1.0]), np.array([0.0, 1.0, 2.0])
    f = DecodedField(np.array([[0.0, 10.0, 20.0], [100.0, 110.0, 120.0]]), lats, lons)
    out = regrid_bilinear(f, np.array([0.0, 0.5, 1.0]), np.array([0.5, 1.5]))
    assert out.tolist() == [[5.0, 15.0], [55.0, 65.0], [105.0, 115.0]]
    with pytest.raises(ValueError):
        regrid_bilinear(f, np.array([0.0, 1.5]), np.array([0.5]))


# --------------------------------------------------------------------------- fake bucket

N_MEMBERS = 2


def ncep_message(
    cat: int,
    num: int,
    value: float,
    *,
    step: int,
    number: int,
    tol: str,
    level: int | None = None,
    st: str = "instant",
    coarse: bool = False,
) -> bytes:
    """A GEFS-like message (NCEP centre, ensemble template) on the test grid or a 2x coarser one."""
    nj, ni, d = (NJ // 2 + 1, NI // 2 + 1, 2 * STEP) if coarse else (NJ, NI, STEP)
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        eccodes.codes_set(gid, "centre", 7)
        eccodes.codes_set(gid, "Ni", ni)
        eccodes.codes_set(gid, "Nj", nj)
        eccodes.codes_set(gid, "iScansNegatively", 0)
        eccodes.codes_set(gid, "jScansPositively", 0)
        eccodes.codes_set_double(gid, "latitudeOfFirstGridPointInDegrees", LAT_N)
        eccodes.codes_set_double(gid, "latitudeOfLastGridPointInDegrees", LAT_N - d * (nj - 1))
        eccodes.codes_set_double(gid, "longitudeOfFirstGridPointInDegrees", LON_W)
        eccodes.codes_set_double(gid, "longitudeOfLastGridPointInDegrees", LON_W + d * (ni - 1))
        eccodes.codes_set_double(gid, "iDirectionIncrementInDegrees", d)
        eccodes.codes_set_double(gid, "jDirectionIncrementInDegrees", d)
        eccodes.codes_set(gid, "productDefinitionTemplateNumber", 1 if st == "instant" else 11)
        eccodes.codes_set(gid, "discipline", 0)
        eccodes.codes_set(gid, "parameterCategory", cat)
        eccodes.codes_set(gid, "parameterNumber", num)
        eccodes.codes_set(gid, "typeOfLevel", tol)
        if level is not None:
            eccodes.codes_set(gid, "level", level)
        eccodes.codes_set(gid, "number", number)
        if st != "instant":
            eccodes.codes_set(gid, "stepType", st)
            eccodes.codes_set(gid, "startStep", (step - 1) // 6 * 6)
        eccodes.codes_set(gid, "endStep", step)
        eccodes.codes_set(gid, "bitsPerValue", 24)
        eccodes.codes_set_values(gid, np.full(nj * ni, value, dtype=float))
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


BUCKET_TP = {3: 1.0, 6: 3.0, 9: 2.0, 12: 2.5}  # kg m-2 over the current 6 h bucket
BUCKET_LCC = {3: 20.0, 6: 50.0, 9: 10.0, 12: 40.0}  # % mean over the current bucket


def sp_messages(step: int, m: int) -> list[tuple[str, str, str, bytes]]:
    t = "anl" if step == 0 else f"{step} hour fcst"

    def msg(cat, num, value, tol, level=None, st="instant"):
        return ncep_message(cat, num, value, step=step, number=m, tol=tol, level=level, st=st)

    out = [
        ("GUST", "surface", t, msg(2, 22, 6.0, "surface")),
        ("PRES", "surface", t, msg(3, 0, 95000.0, "surface")),
    ]
    if step == 0:
        out.append(("HGT", "surface", t, msg(3, 5, 300.0, "surface")))
    out += [
        ("TMP", "2 m above ground", t, msg(0, 0, 273.15 + step + m, "heightAboveGround", 2)),
        ("RH", "2 m above ground", t, msg(1, 1, 70.0, "heightAboveGround", 2)),
        ("UGRD", "10 m above ground", t, msg(2, 2, 3.0, "heightAboveGround", 10)),
        ("VGRD", "10 m above ground", t, msg(2, 3, -4.0, "heightAboveGround", 10)),
    ]
    if step > 0:
        b = (step - 1) // 6 * 6
        out += [
            (
                "APCP",
                "surface",
                f"{b}-{step} hour acc fcst",
                msg(1, 8, BUCKET_TP[step] * (1 + m), "surface", st="accum"),
            ),
            (
                "TCDC",
                "entire atmosphere",
                f"{b}-{step} hour ave fcst",
                msg(6, 1, 60.0, "atmosphere", st="avg"),
            ),
        ]
    out.append(("PRMSL", "mean sea level", t, msg(3, 1, 101300.0, "meanSea")))
    return out


def lc_messages(step: int, m: int) -> list[tuple[str, str, str, bytes]]:
    if step == 0:
        return []
    b = (step - 1) // 6 * 6
    msg = ncep_message(
        6, 1, BUCKET_LCC[step], step=step, number=m, tol="lowCloudLayer", st="avg", coarse=True
    )
    return [("TCDC", "low cloud layer", f"{b}-{step} hour ave fcst", msg)]


class FakeGefsBucket:
    def __init__(self, model, steps, *, missing=frozenset()):
        self.files: dict[str, bytes] = {}
        self.indexes: dict[str, str] = {}
        self.requests: list[str] = []
        for part in (model, *model.extra):
            m = int(part.package[2:])
            make = sp_messages if part.package.startswith("sp") else lc_messages
            for step in steps:
                if (part.package, step) in missing:
                    continue
                blob, lines = b"", []
                for n, (var, level, t, msg) in enumerate(make(step, m), 1):
                    lines.append(f"{n}:{len(blob)}:d={RUN:%Y%m%d%H}:{var}:{level}:{t}:ENS=+{m}")
                    blob += msg
                url = part.file_url(AWS, RUN, step)
                self.files[url] = blob
                self.indexes[url + ".idx"] = "\n".join(lines) + "\n"

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        rng = request.headers.get("Range")
        if url in self.indexes:
            return httpx.Response(200, text=self.indexes[url])
        if url in self.files and rng:
            start, end = rng.removeprefix("bytes=").split("-")
            stop = int(end) + 1 if end else None
            return httpx.Response(206, content=self.files[url][int(start) : stop])
        return httpx.Response(404)


@pytest.fixture
def small_gefs():
    return replace(gefs_model(N_MEMBERS), max_lead_hours=12)


def make_client(bucket, model) -> NoaaClient:
    return NoaaClient(
        model,
        httpx.Client(transport=httpx.MockTransport(bucket.handle)),
        sources=["aws"],
        limiter=RateLimiter(1e6, sleep=lambda s: None),
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        sleep=lambda s: None,
        workers=2,
    )


def test_download_stages_every_member_file(tmp_path, small_gefs):
    steps = small_gefs.steps(RUN)
    report = make_client(FakeGefsBucket(small_gefs, steps), small_gefs).download_run(RUN, tmp_path)
    assert report.complete and not report.failed
    assert report.fetched == 4 * len(steps)  # 2 members x 2 products
    manifest = json.loads((RunStage(tmp_path, RUN).path / "manifest.json").read_text())
    assert sorted(manifest["packages"]) == ["lc00", "lc01", "sp00", "sp01"]
    assert manifest["model"] == "gefs"


def test_a_missing_member_file_leaves_the_run_incomplete(tmp_path, small_gefs):
    steps = small_gefs.steps(RUN)
    bucket = FakeGefsBucket(small_gefs, steps, missing={("lc01", 6)})
    report = make_client(bucket, small_gefs).download_run(RUN, tmp_path)
    assert not report.complete and [s for s, _ in report.failed] == [6]
    assert RunStage(tmp_path, RUN).read_manifest() is None


def test_convert_gefs_run(tmp_path, small_gefs):
    raw = tmp_path / "raw"
    steps = small_gefs.steps(RUN)
    make_client(FakeGefsBucket(small_gefs, steps), small_gefs).download_run(RUN, raw)
    profile = PROFILES["gefs"]
    report = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        static_packages=profile.static_packages,
        required=profile.required,
        bbox=None,
        attrs=profile.attrs,
        spatial_chunk=profile.spatial_chunk,
    )
    assert report.steps == [0, 3, 6, 9, 12]
    assert not report.unknown
    root = zarr.open_group(str(report.path), mode="r")
    assert "gefs" in root.attrs["source"]
    g = root["surface"]
    assert list(g["member"][:]) == [0, 1]
    assert g["t2m"].chunks[2:] == (8, 8)
    # Member 1 is 1 °C warmer; 6 h buckets turned into 3 h values.
    assert g["t2m"][1, 2, 0, 0] == pytest.approx(7.0, abs=1e-3)
    tp0 = g["precip_total"][0, :, 5, 5]
    assert np.isnan(tp0[0]) and tp0[1:] == pytest.approx([1.0, 2.0, 2.0, 0.5], abs=1e-3)
    tp1 = g["precip_total"][1, :, 5, 5]
    assert tp1[1:] == pytest.approx([2.0, 4.0, 4.0, 1.0], abs=1e-3)
    # Low cloud cover: on the 0.25°-like grid although sent on a coarser one.
    assert g["lcc"].shape == g["t2m"].shape
    lcc = g["lcc"][0, :, NJ - 1, NI - 1]
    assert np.isnan(lcc[0]) and lcc[1:] == pytest.approx([20.0, 80.0, 10.0, 70.0], abs=1e-2)
    assert g["lcc"].attrs["kind"] == "mean" and "regridded" in g["lcc"].attrs
    assert g["tcc"][0, 2, 0, 0] == pytest.approx(60.0, abs=1e-2)
    assert g["orog"][0, 0] == pytest.approx(300.0, abs=0.01)
    assert g["gust10"][1, 0, 0, 0] == pytest.approx(6.0, abs=1e-3)


def test_cover_means_are_capped_at_100(tmp_path, small_gefs, monkeypatch):
    # Rounded bucket means can give a little more than 100 % once differenced.
    monkeypatch.setitem(BUCKET_LCC, 6, 50.6)
    monkeypatch.setitem(BUCKET_LCC, 3, 0.0)
    raw = tmp_path / "raw"
    steps = small_gefs.steps(RUN)
    make_client(FakeGefsBucket(small_gefs, steps), small_gefs).download_run(RUN, raw)
    profile = PROFILES["gefs"]
    report = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        required=profile.required,
        static_packages=profile.static_packages,
        bbox=None,
    )
    g = zarr.open_group(str(report.path), mode="r")["surface"]
    assert np.nanmax(g["lcc"][:]) == pytest.approx(100.0)


# --------------------------------------------------------------------------- API, health


def test_api_lists_gefs_as_an_ensemble(tmp_path):
    assert KNOWN_MODELS["gefs"].ensemble and KNOWN_MODELS["gefs"].provider == "noaa"
    make_store(tmp_path / "gefs")
    client = TestClient(create_app(Settings(data_dir=tmp_path, models=("gefs",))))
    models = client.get("/v1/models").json()
    assert models["models"][0]["name"] == "gefs" and "GEFS" in models["attribution"]


def test_gefs_alert_threshold():
    assert max_age_for("gefs", {}) == 14.0
