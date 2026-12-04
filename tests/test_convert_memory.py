"""Memory use of the Zarr conversion: decoded fields must not pile up in RAM.

The PEARP convert of 2026-12-03 00z was killed by the OOM killer at 20 GB: every
cropped field was a numpy view that kept the whole uncropped EURAT01 field
(741 x 521) alive, ~46 GB for a run. These tests use a synthetic reader (no
GRIB, no eccodes) with a source grid much larger than the crop, and measure the
peak of Python allocations with ``tracemalloc``.
"""

from __future__ import annotations

import json
import logging
import tracemalloc
from datetime import UTC, datetime

import numpy as np
import pytest
import zarr

from ingest.meteofrance_paquets import RunStage, format_run, run_tag
from ingest.meteofrance_wcs import BBox
from ingest.mf_paquets_zarr import PROFILES, MessageMeta, convert_run
from ingest.zarr_writer import DecodedField, crop

RUN = datetime(2026, 12, 3, 0, tzinfo=UTC)
PROFILE = PROFILES["pearp"]
# Source grid 0.1° (300 x 400 points); the crop keeps 31 x 41 points (~1 %).
LATS = np.round(np.linspace(30.0, 59.9, 300), 6)
LONS = np.round(np.linspace(-15.0, 24.9, 400), 6)
BOX = BBox(lat_min=45.0, lat_max=48.0, lon_min=0.0, lon_max=4.0)
N_LAT, N_LON = 31, 41
MEMBERS = 6
HOURS = 8
# PEARP fields as eccodes names them (see PEARP_VARIABLES): most are stored as is.
FIELDS = (
    ("2t", "heightAboveGround", 2, "instant", "K"),
    ("2r", "heightAboveGround", 2, "instant", "%"),
    ("10u", "heightAboveGround", 10, "instant", "m s**-1"),
    ("10v", "heightAboveGround", 10, "instant", "m s**-1"),
    ("10efg", "heightAboveGround", 10, "max", "m s**-1"),
    ("10nfg", "heightAboveGround", 10, "max", "m s**-1"),
    ("crr", "surface", 0, "accum", "kg m**-2 s**-1"),
    ("lsrr", "surface", 0, "accum", "kg m**-2 s**-1"),
    ("csfwe", "surface", 0, "accum", "kg m**-2 s**-1"),
    ("lsfwe", "surface", 0, "accum", "kg m**-2 s**-1"),
    ("lcc", "surface", 0, "instant", "%"),
    ("mcc", "surface", 0, "instant", "%"),
    ("hcc", "surface", 0, "instant", "%"),
    ("CAPE_INS", "surface", 0, "instant", "J kg**-1"),
    ("sp", "surface", 0, "instant", "Pa"),
    ("prmsl", "meanSea", 0, "instant", "Pa"),
)


def value(short: str, member: int, hour: int) -> float:
    if short in ("crr", "lsrr", "csfwe", "lsfwe"):
        return float(hour * (member + 1))  # accumulated since the run start
    if short == "2t":
        return 273.15 + hour
    if short in ("sp", "prmsl"):
        return 100000.0
    return float(member + hour)


def reader(path, want):
    """Yield the run like ``read_messages_eccodes``: one new uncropped array per message."""
    if path.name.startswith("constant"):
        meta = MessageMeta("h", "surface", 0, "instant", 0, "m")
        yield meta, DecodedField(np.full((LATS.size, LONS.size), 100.0, np.float32), LATS, LONS)
        return
    hour = int(path.stem[:3])
    for member in range(MEMBERS):
        for short, level_type, level, step_type, units in FIELDS:
            if hour == 0 and step_type != "instant":
                continue
            meta = MessageMeta(short, level_type, level, step_type, hour, units, number=member)
            if not want(meta):
                yield meta, None
                continue
            values = np.full((LATS.size, LONS.size), value(short, member, hour), np.float32)
            yield meta, DecodedField(values, LATS, LONS)


def stage_run(tmp_path):
    stage = RunStage(tmp_path / "raw", RUN)
    labels = []
    for h in range(HOURS):
        p = stage.path / "EURAT01" / f"{h:03d}H.grib2"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")  # read by the synthetic reader, not by eccodes
        labels.append(f"{h:03d}H")
    manifest = {
        "model": "pearp",
        "grid": "0.1",
        "run": format_run(RUN),
        "packages": {"EURAT01": labels},
    }
    (stage.path / "manifest.json").write_text(json.dumps(manifest))
    constants = tmp_path / "constant-eurat01.grib2"
    constants.write_bytes(b"")
    return constants


def convert(tmp_path, constants, **kw):
    return convert_run(
        tmp_path / "raw",
        RUN,
        tmp_path / "zarr",
        reader=reader,
        variables=PROFILE.variables,
        static_packages=PROFILE.static_packages,
        constants=constants,
        attrs=PROFILE.attrs,
        spatial_chunk=PROFILE.spatial_chunk,
        sums=PROFILE.sums,
        bbox=BOX,
        **{"required": PROFILE.required, **kw},
    )


def test_crop_does_not_keep_the_source_field():
    f = DecodedField(np.zeros((LATS.size, LONS.size), np.float32), LATS, LONS)
    c = crop(f, BOX)
    assert c.values.shape == (N_LAT, N_LON)
    assert not np.shares_memory(c.values, f.values)
    assert c.values.base is None


def test_convert_peak_memory_stays_near_one_variable(tmp_path):
    constants = stage_run(tmp_path)
    source_field = LATS.size * LONS.size * 4  # 480 kB, uncropped float32
    variable = MEMBERS * HOURS * N_LAT * N_LON * 4  # 244 kB, one stored variable
    tracemalloc.start()
    try:
        report = convert(tmp_path, constants)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # ~700 decoded fields: keeping them as views of the source grid cost
    # ~280 MB here (the 2026-12-03 OOM); spooled, the peak is a few fields
    # plus a few copies of one variable.
    assert report.fields > 600
    kept_as_views = report.fields * source_field
    assert peak < 20 * source_field + 10 * variable, (peak, kept_as_views)
    assert peak < kept_as_views / 20

    # Same values as before the spool: members, summed rain per step, units.
    store = tmp_path / "zarr" / f"{run_tag(RUN)}.zarr"
    g = zarr.open_group(str(store), mode="r")["surface"]
    assert g["rain"].shape == (MEMBERS, HOURS, N_LAT, N_LON)
    rain = g["rain"][:, :, 0, 0]
    assert np.isnan(rain[:, 0]).all()
    # crr + lsrr accumulated = 2 * hour * (member + 1): 2 * (member + 1) per step.
    np.testing.assert_allclose(
        rain[:, 1:],
        np.repeat(2.0 * np.arange(1, MEMBERS + 1), HOURS - 1).reshape(MEMBERS, HOURS - 1),
    )
    np.testing.assert_allclose(g["t2m"][0, :, 0, 0], np.arange(HOURS), atol=1e-4)
    np.testing.assert_allclose(g["sp"][0, 0], 1000.0)
    assert np.isnan(g["gust_u10"][:, 0]).all()
    assert g["orog"].shape == (N_LAT, N_LON)
    assert "rain_conv" not in g and "snow_ls" not in g
    # The spool is gone once the store is published.
    assert not list((tmp_path / "zarr").glob("*.spool"))


def test_spool_is_removed_when_the_convert_fails(tmp_path):
    constants = stage_run(tmp_path)
    with pytest.raises(ValueError, match="required variables missing"):
        convert(tmp_path, constants, required=PROFILE.required | {"tcc"})
    assert not list((tmp_path / "zarr").glob("*.spool"))
    assert not list((tmp_path / "zarr").glob("*.tmp"))
    assert not (tmp_path / "zarr" / f"{run_tag(RUN)}.zarr").exists()


def test_duplicate_field_keeps_the_last(tmp_path, caplog):
    constants = stage_run(tmp_path)

    def twice(path, want):
        items = list(reader(path, want))
        yield from items
        for meta, decoded in items:
            if meta.short_name == "10u" and meta.number == 0 and decoded is not None:
                yield meta, DecodedField(decoded.values + 50.0, LATS, LONS)

    with caplog.at_level(logging.WARNING, logger="ingest.mf_paquets_zarr"):
        convert_run(
            tmp_path / "raw",
            RUN,
            tmp_path / "zarr",
            reader=twice,
            variables=PROFILE.variables,
            static_packages=PROFILE.static_packages,
            required=PROFILE.required,
            constants=constants,
            spatial_chunk=PROFILE.spatial_chunk,
            sums=PROFILE.sums,
            bbox=BOX,
        )
    assert "duplicate field" in caplog.text
    g = zarr.open_group(str(tmp_path / "zarr" / f"{run_tag(RUN)}.zarr"), mode="r")["surface"]
    np.testing.assert_allclose(g["u10"][0, :, 0, 0], np.arange(HOURS) + 50.0)
    np.testing.assert_allclose(g["u10"][1, :, 0, 0], np.arange(HOURS) + 1.0)
