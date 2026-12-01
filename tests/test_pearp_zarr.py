"""Tests for the PEARP Zarr conversion (profile ``pearp``): members, summed rain and snow."""

from __future__ import annotations

import json

import numpy as np
import pytest
import zarr

eccodes = pytest.importorskip("eccodes")

from test_mf_paquets_zarr import NI, NJ, RUN, make_message

from ingest.meteofrance_paquets import RunStage, format_run, run_tag
from ingest.mf_paquets_convert import main as cli_main
from ingest.mf_paquets_zarr import (
    PROFILES,
    accumulated_units,
    convert_run,
    convert_units,
)

MEMBERS = (0, 1, 2)
HOURS = (0, 1, 2, 3)
PROFILE = PROFILES["pearp"]


def full(value):
    return np.full((NJ, NI), float(value))


def as_member(msg: bytes, number: int) -> bytes:
    """The same message as member ``number`` (ensemble product templates 4.1 / 4.11)."""
    gid = eccodes.codes_new_from_message(msg)
    try:
        instant = eccodes.codes_get(gid, "stepType") == "instant"
        eccodes.codes_set(gid, "productDefinitionTemplateNumber", 1 if instant else 11)
        eccodes.codes_set(gid, "number", number)
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


def cumulative(h: int, member: int, scale: float) -> float:
    """Cumulative amount since run start: per step 1, 2, 3 times ``scale * (member + 1)``."""
    return scale * (member + 1) * h * (h + 1) / 2


def lead_messages(h: int, member: int, *, skip=()) -> list[bytes]:
    hag = {"type_of_level": "heightAboveGround"}
    msgs = {
        "2t": make_message("2t", full(273.15 + h + member), end_step=h, level=2, **hag),
        "2r": make_message("2r", full(70.0), end_step=h, level=2, **hag),
        "10u": make_message("10u", full(3.0), end_step=h, level=10, **hag),
        "10v": make_message("10v", full(-1.0), end_step=h, level=10, **hag),
        "sp": make_message("sp", full(100000.0), end_step=h, type_of_level="surface"),
        "lcc": make_message("lcc", full(0.25), end_step=h),
    }
    if h > 0:
        msgs["10efg"] = make_message(
            "10efg", full(8.0 + h), end_step=h, step_type="max", level=10, **hag
        )
        msgs["10nfg"] = make_message(
            "10nfg", full(0.0), end_step=h, step_type="max", level=10, **hag
        )
        # Rain parts as rates accumulated since the run start (kg m-2 s-1 in eccodes).
        for short, scale in (("crr", 1.0), ("lsrr", 0.5), ("csfwe", 0.2), ("lsfwe", 0.1)):
            msgs[short] = make_message(
                short, full(cumulative(h, member, scale)), end_step=h, step_type="accum"
            )
    return [as_member(m, member) for k, m in msgs.items() if k not in skip]


def stage_pearp(raw_root, *, skip=()):
    stage = RunStage(raw_root, RUN)
    labels = []
    for h in HOURS:
        label = f"{h:03d}H"
        p = stage.path / "EURAT01" / f"{label}.grib2"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"".join(m for n in MEMBERS for m in lead_messages(h, n, skip=skip)))
        labels.append(label)
    manifest = {
        "model": "pearp",
        "grid": "0.1",
        "run": format_run(RUN),
        "packages": {"EURAT01": labels},
    }
    (stage.path / "manifest.json").write_text(json.dumps(manifest))
    return stage


def constants_file(tmp_path):
    p = tmp_path / "constant-eurat01.grib2"
    p.write_bytes(make_message("h", full(321.0)))
    return p


def convert(tmp_path, **kw):
    return convert_run(
        tmp_path / "raw",
        RUN,
        tmp_path / "zarr",
        variables=PROFILE.variables,
        static_packages=PROFILE.static_packages,
        required=PROFILE.required,
        constants=constants_file(tmp_path),
        attrs=PROFILE.attrs,
        spatial_chunk=PROFILE.spatial_chunk,
        sums=PROFILE.sums,
        bbox=None,
        **kw,
    )


def test_accumulated_rate_is_an_amount():
    assert accumulated_units("kg m**-2 s**-1") == "kg m-2"
    assert accumulated_units("kg m**-2") == "kg m**-2"
    values = np.array([2.5], dtype=np.float32)
    assert convert_units(values, accumulated_units("kg m**-2 s**-1"), "mm") is values


def test_pearp_members_and_summed_precipitation(tmp_path):
    stage_pearp(tmp_path / "raw")
    report = convert(tmp_path)
    assert report.missing == {}
    g = zarr.open_group(str(tmp_path / "zarr" / f"{run_tag(RUN)}.zarr"), mode="r")["surface"]
    assert list(g["member"][:]) == list(MEMBERS)
    assert list(g["time"][:] // 3600) == list(HOURS)
    names = set(g.array_keys())
    assert {"t2m", "rain", "snow", "gust_u10", "lcc", "orog"} <= names
    # Parts are summed, not stored.
    assert not names & {"rain_conv", "rain_ls", "snow_conv", "snow_ls"}

    rain, snow = g["rain"][:], g["snow"][:]
    assert rain.shape == (len(MEMBERS), len(HOURS), NJ, NI)
    assert g["rain"].chunks == (len(MEMBERS), len(HOURS), 8, 8)
    assert np.isnan(rain[:, 0]).all()
    for m in MEMBERS:
        for i, h in enumerate(HOURS[1:], start=1):
            # Per step h: crr 1 + lsrr 0.5 = 1.5 * h * (m + 1); snow 0.3 * h * (m + 1).
            np.testing.assert_allclose(rain[m, i], 1.5 * h * (m + 1), rtol=1e-4)
            np.testing.assert_allclose(snow[m, i], 0.3 * h * (m + 1), rtol=1e-4)
    assert g["rain"].attrs["units"] == "mm"
    assert g["rain"].attrs["kind"] == "accum"
    assert "+" in g["rain"].attrs["grib_units"]

    np.testing.assert_allclose(g["t2m"][2, 3], 3 + 2, atol=1e-3)
    np.testing.assert_allclose(g["orog"][:], 321.0)
    assert np.isnan(g["gust_u10"][:, 0]).all()
    np.testing.assert_allclose(g["gust_u10"][:, 2], 10.0, atol=1e-3)


def test_pearp_without_large_scale_rain_fails(tmp_path):
    stage_pearp(tmp_path / "raw", skip={"lsrr"})
    with pytest.raises(ValueError, match="rain"):
        convert(tmp_path)


def test_cli_pearp_uses_arpege_constants(tmp_path, monkeypatch):
    stage_pearp(tmp_path / "raw" / "pearp")
    monkeypatch.delenv("PEARP_CONSTANTS", raising=False)
    monkeypatch.setenv("ARPEGE_CONSTANTS", str(constants_file(tmp_path)))
    argv = ["convert", "--model", "pearp", "--raw", str(tmp_path / "raw")]
    assert cli_main([*argv, "--out", str(tmp_path / "zarr")]) == 0
    store = tmp_path / "zarr" / "pearp" / f"{run_tag(RUN)}.zarr"
    g = zarr.open_group(str(store), mode="r")["surface"]
    np.testing.assert_allclose(g["orog"][:], 321.0)
    assert json.loads((tmp_path / "zarr" / "pearp" / "latest.json").read_text())["path"] == (
        store.name
    )


def test_pearp_store_is_served_as_an_ensemble(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from api.app import Settings, create_app

    stage_pearp(tmp_path / "raw" / "pearp")
    monkeypatch.setenv("ARPEGE_CONSTANTS", str(constants_file(tmp_path)))
    argv = ["convert", "--model", "pearp", "--raw", str(tmp_path / "raw")]
    assert cli_main([*argv, "--out", str(tmp_path / "zarr")]) == 0
    client = TestClient(create_app(Settings(data_dir=tmp_path / "zarr", models=("pearp",))))

    models = {m["name"]: m for m in client.get("/v1/models").json()["models"]}
    assert models["pearp"]["ensemble"] is True
    assert models["pearp"]["members"] == list(MEMBERS)
    r = client.get("/v1/forecast/point", params={"lat": 45.2, "lon": 5.2, "model": "pearp"})
    assert r.status_code == 200
    body = r.json()
    assert body["members"] == list(MEMBERS)
    v = body["variables"]
    # Rain 1.5 + snow 0.3 per mm of member scale at +1 h; gust from its components.
    assert v["precipitation"]["values"][1][1] == pytest.approx(1.8 * 2, rel=1e-3)
    assert v["wind_gust"]["values"][0][2] == pytest.approx(10.0, abs=1e-3)
    assert "Météo-France" in body["attribution"]
