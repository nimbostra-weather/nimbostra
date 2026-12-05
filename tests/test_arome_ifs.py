"""Tests for AROME-IFS 0.025° through the API Paquets: catalogue, conversion, API."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest
import zarr

eccodes = pytest.importorskip("eccodes")

from fastapi.testclient import TestClient
from test_mf_paquets_zarr import LAT_N, LON_W, NI, NJ, STEP, gradient, make_message
from test_point import make_store

from api.app import KNOWN_MODELS, Settings, create_app
from ingest.health import max_age_for
from ingest.meteofrance_paquets import (
    AROME_IFS_0025,
    MODELS,
    RunStage,
    format_run,
    parse_files,
    parse_runs,
)
from ingest.mf_paquets_zarr import AROME_IFS_VARIABLES, PROFILES, MessageMeta, _match, convert_run

RUN = datetime(2026, 12, 5, 12, tzinfo=UTC)
# Two staged files as in the real packages (6 lead times per file).
FILES = {"00H06H": [0, 1, 2, 3], "07H12H": [7, 8]}
CUM_TP = {1: 1.0, 2: 1.5, 3: 3.0, 7: 5.0, 8: 5.5}  # mm since run start
OROG = 456.0
BASE = "https://public-api.meteofrance.fr/previnum/DPPaquetAROMEIFS/models/AROMEIFS/grids/0.025"


# --------------------------------------------------------------------------- catalogue


def test_arome_ifs_model_urls():
    assert MODELS["arome-ifs"] is AROME_IFS_0025
    assert AROME_IFS_0025.product_url("SP1") == (
        "https://public-api.meteofrance.fr/previnum/DPPaquetAROMEIFS/v1"
        "/models/AROMEIFS/grids/0.025/packages/SP1/productAROIFS"
    )
    assert [p.name for p in AROME_IFS_0025.packages] == ["SP1", "SP2"]


def test_arome_ifs_catalogue_as_seen_on_2026_12_05():
    # Hrefs of the real catalogue: no /v1, a leading "?&" before referencetime.
    runs = parse_runs(
        {
            "links": [
                {"href": f"{BASE}/packages/SP1", "rel": "self"},
                {"href": f"{BASE}/packages/SP1?&referencetime=2026-12-05T06:00:00Z"},
                {"href": f"{BASE}/packages/SP1?&referencetime=2026-12-05T12:00:00Z"},
            ]
        }
    )
    assert runs == [datetime(2026, 12, 5, 6, tzinfo=UTC), RUN]
    payload = {
        "links": [
            {
                "href": f"{BASE}/packages/SP1/productAROIFS?&referencetime=2026-12-05T12:00:00Z"
                f"&time={label}&format=grib2"
            }
            for label in ("07H12H", "00H06H")
        ]
    }
    files = parse_files(payload, AROME_IFS_0025, "SP1", RUN)
    assert [f.time for f in files] == ["00H06H", "07H12H"]
    assert all("/DPPaquetAROMEIFS/v1/models/AROMEIFS/" in f.url for f in files)


# --------------------------------------------------------------------------- conversion


def hag(short, values, h, level, step_type="instant"):
    return make_message(
        short,
        values,
        end_step=h,
        step_type=step_type,
        type_of_level="heightAboveGround",
        level=level,
    )


def full(value):
    return np.full((NJ, NI), value, dtype=float)


def wmo_message(discipline, category, number, values, end_step):
    """A surface parameter eccodes 2.50 does not name (``shortName`` "unknown")."""
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        eccodes.codes_set(gid, "Ni", NI)
        eccodes.codes_set(gid, "Nj", NJ)
        eccodes.codes_set(gid, "iScansNegatively", 0)
        eccodes.codes_set(gid, "jScansPositively", 0)
        eccodes.codes_set_double(gid, "latitudeOfFirstGridPointInDegrees", LAT_N)
        eccodes.codes_set_double(gid, "latitudeOfLastGridPointInDegrees", LAT_N - STEP * (NJ - 1))
        eccodes.codes_set_double(gid, "longitudeOfFirstGridPointInDegrees", LON_W)
        eccodes.codes_set_double(gid, "longitudeOfLastGridPointInDegrees", LON_W + STEP * (NI - 1))
        eccodes.codes_set_double(gid, "iDirectionIncrementInDegrees", STEP)
        eccodes.codes_set_double(gid, "jDirectionIncrementInDegrees", STEP)
        eccodes.codes_set(gid, "discipline", discipline)
        eccodes.codes_set(gid, "parameterCategory", category)
        eccodes.codes_set(gid, "parameterNumber", number)
        eccodes.codes_set(gid, "typeOfFirstFixedSurface", 1)
        eccodes.codes_set(gid, "endStep", end_step)
        eccodes.codes_set(gid, "bitsPerValue", 24)
        eccodes.codes_set_values(gid, np.asarray(values, dtype=float).ravel())
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


def test_wmo_total_cloud_cover_is_unknown_to_eccodes():
    gid = eccodes.codes_new_from_message(wmo_message(0, 6, 1, full(50.0), 1))
    try:
        assert eccodes.codes_get(gid, "shortName") == "unknown"
        assert eccodes.codes_get(gid, "units") == "unknown"
    finally:
        eccodes.codes_release(gid)


def stage_arome_ifs(raw_root, run=RUN):
    stage = RunStage(raw_root, run)
    packages = {"SP1": {}, "SP2": {}}
    for label, hours in FILES.items():
        sp1, sp2 = [], []
        for h in hours:
            sp1 += [
                hag("2t", full(273.15 + h), h, 2),
                hag("2r", full(80.0), h, 2),
                hag("10u", gradient(), h, 10),
                hag("10v", full(-3.0), h, 10),
                make_message("prmsl", full(101500.0), end_step=h),
            ]
            if h > 0:
                sp1 += [
                    hag("10efg", full(6.0), h, 10, "max"),
                    hag("10nfg", full(8.0), h, 10, "max"),
                    hag("10fg", full(10.0 + h), h, 10, "max"),
                    make_message(
                        "tp", full(CUM_TP[h]), end_step=h, step_type="accum", param_id=228228
                    ),
                    make_message("tsnowp", full(0.0), end_step=h, step_type="accum"),
                    make_message("tgrp", full(0.0), end_step=h, step_type="accum"),
                    wmo_message(0, 6, 1, full(10.0 * h), h),  # total cloud cover, %
                ]
            sp2 += [
                hag("2d", full(268.15), h, 2),
                make_message("sp", full(95000.0), end_step=h, type_of_level="surface"),
                make_message("t", full(280.0), end_step=h, type_of_level="surface"),
            ]
            if h == 0:
                sp2.append(make_message("h", full(OROG), type_of_level="surface"))
            else:
                sp2 += [
                    make_message("lcc", full(25.0), end_step=h),
                    make_message("mcc", full(5.0), end_step=h),
                    make_message("hcc", full(0.0), end_step=h),
                    make_message("tirf", full(CUM_TP[h]), end_step=h, step_type="accum"),
                ]
        packages["SP1"][label] = sp1
        packages["SP2"][label] = sp2
    for package, files in packages.items():
        for label, msgs in files.items():
            p = stage.path / package / f"{label}.grib2"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"".join(msgs))
    manifest = {
        "model": "arome-ifs",
        "grid": "0.025",
        "run": format_run(run),
        "packages": {k: list(v) for k, v in packages.items()},
    }
    (stage.path / "manifest.json").write_text(json.dumps(manifest))
    return stage


def convert(tmp_path):
    profile = PROFILES["arome-ifs"]
    return convert_run(
        tmp_path / "raw",
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        static_packages=profile.static_packages,
        required=profile.required,
        spatial_chunk=profile.spatial_chunk,
        bbox=None,
    )


def test_convert_arome_ifs(tmp_path):
    stage_arome_ifs(tmp_path / "raw")
    report = convert(tmp_path)

    assert report.steps == [0, 1, 2, 3, 7, 8]
    assert set(report.variables) >= {
        "t2m",
        "r2",
        "d2m",
        "u10",
        "v10",
        "gust_u10",
        "gust_v10",
        "precip_total",
        "rain",
        "tcc",
        "lcc",
        "mcc",
        "hcc",
        "sp",
        "mslp",
        "orog",
    }
    root = zarr.open_group(str(report.path), mode="r")
    g = root["surface"]
    # The total cloud cover, unknown to eccodes, is kept in % as given.
    tcc = g["tcc"][0, :, 0, 0]
    assert np.isnan(tcc[0])
    np.testing.assert_allclose(tcc[1:], [10.0, 20.0, 30.0, 70.0, 80.0], atol=1e-2)
    # Cumulated precipitation becomes per step, across the two files.
    tp = g["precip_total"][0, :, 4, 4]
    np.testing.assert_allclose(tp[1:], [1.0, 0.5, 1.5, 2.0, 0.5], atol=1e-3)
    # Orography from SP2 at +0 h, no SP3 and no constants file needed.
    assert g["orog"][0, 0] == pytest.approx(OROG, abs=1e-2)
    assert g["t2m"][0, 1, 0, 0] == pytest.approx(1.0, abs=1e-3)
    assert g["mslp"][0, 1, 0, 0] == pytest.approx(1015.0, abs=1e-2)
    # Surface skin temperature is not kept.
    assert "t" not in report.variables


def test_arome_ifs_variable_table():
    def match(short, tol, level, step="instant", units=""):
        spec = _match(MessageMeta(short, tol, level, step, 1, units), AROME_IFS_VARIABLES)
        return spec.name if spec else None

    assert match("max_i10fg", "heightAboveGround", 10, "max") == "gust10"
    assert match("d0c6n1", "surface", 0) == "tcc"
    assert match("d0c1n64", "surface", 0) is None
    assert match("h", "surface", 0) == "orog"
    assert match("t", "surface", 0) is None


# ``probe_arome_ifs.py --download`` on the real files of 2026-12-05 12z, 00H06H:
# (shortName, typeOfLevel, level, stepType, units, stored as).
REAL_INVENTORY = [
    ("10si", "heightAboveGround", 10, "instant", "m s**-1", None),
    ("10u", "heightAboveGround", 10, "instant", "m s**-1", "u10"),
    ("10v", "heightAboveGround", 10, "instant", "m s**-1", "v10"),
    ("10wdir", "heightAboveGround", 10, "instant", "Degree true", None),
    ("2r", "heightAboveGround", 2, "instant", "%", "r2"),
    ("2t", "heightAboveGround", 2, "instant", "K", "t2m"),
    ("max_10efg", "heightAboveGround", 10, "max", "m s**-1", "gust_u10"),
    ("max_10nfg", "heightAboveGround", 10, "max", "m s**-1", "gust_v10"),
    ("max_i10fg", "heightAboveGround", 10, "max", "m s**-1", "gust10"),
    ("prmsl", "meanSea", 0, "instant", "Pa", "mslp"),
    ("ssrd", "surface", 0, "accum", "J m**-2", None),
    ("tgrp", "surface", 0, "accum", "kg m**-2", "graupel"),
    ("tp", "surface", 0, "accum", "kg m**-2", "precip_total"),
    ("tsnowp", "surface", 0, "accum", "kg m**-2", "snow"),
    ("d0c6n1", "surface", 0, "instant", "unknown", "tcc"),
    ("2d", "heightAboveGround", 2, "instant", "K", "d2m"),
    ("2sh", "heightAboveGround", 2, "instant", "kg kg**-1", None),
    ("CAPE_INS", "unknown", 0, "instant", "m**2 s**-2", "cape"),
    ("blh", "surface", 0, "instant", "m", None),
    ("h", "surface", 0, "instant", "m", "orog"),
    ("hcc", "surface", 0, "instant", "%", "hcc"),
    ("lcc", "surface", 0, "instant", "%", "lcc"),
    ("max_2t", "heightAboveGround", 2, "max", "K", None),
    ("mcc", "surface", 0, "instant", "%", "mcc"),
    ("min_2t", "heightAboveGround", 2, "min", "K", None),
    ("sp", "surface", 0, "instant", "Pa", "sp"),
    ("t", "surface", 0, "instant", "K", None),
    ("tirf", "surface", 0, "accum", "kg m**-2", "rain"),
]


@pytest.mark.parametrize(("short", "tol", "level", "step", "units", "expected"), REAL_INVENTORY)
def test_real_arome_ifs_inventory(short, tol, level, step, units, expected):
    from ingest.mf_paquets_zarr import accumulated_units, convert_units

    spec = _match(MessageMeta(short, tol, level, step, 1, units), AROME_IFS_VARIABLES)
    assert (spec.name if spec else None) == expected
    if spec is not None:
        grib = spec.grib_units(units)
        grib = accumulated_units(grib) if spec.kind == "accum" else grib
        convert_units(np.float32([1.0]), grib, spec.units)


# --------------------------------------------------------------------------- API and health


def test_api_lists_arome_ifs_as_deterministic(tmp_path):
    info = KNOWN_MODELS["arome-ifs"]
    assert not info.ensemble and info.resolution == "0.025°"
    make_store(tmp_path / "arome")
    make_store(tmp_path / "arome-ifs")
    settings = Settings(data_dir=tmp_path, models=("arome", "arome-ifs"))
    client = TestClient(create_app(settings))
    models = {m["name"]: m for m in client.get("/v1/models").json()["models"]}
    assert set(models) == {"arome", "arome-ifs"}
    r = client.get("/v1/forecast/point", params={"lat": 45.2, "lon": 6.2, "model": "arome-ifs"})
    assert r.status_code == 200 and r.json()["model"] == "arome-ifs"


def test_health_threshold_for_arome_ifs():
    assert max_age_for("arome-ifs", {}) == 16.0
    assert max_age_for("arome-ifs", {"ALERT_MAX_AGE_HOURS_AROME_IFS": "20"}) == 20.0
