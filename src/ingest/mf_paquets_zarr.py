"""Convert one staged run (API Paquets AROME 0.01°, ARPEGE 0.1°, PEARP; ECMWF IFS; NOAA GFS, GEFS) into Zarr.

Input: a complete staging directory written by ``ingest.meteofrance_paquets``
(``<raw>/<run tag>/<package>/<time>.grib2`` plus ``manifest.json``). Each file
holds many GRIB messages: one per parameter and lead time (AROME files hold one
lead time, ARPEGE files a 12 h range). ``ingest.ecmwf_opendata`` stages ECMWF
open data runs in the same layout (one ``sfc`` file per lead time), and
``ingest.pearp`` the PEARP ensemble (one ``EURAT01`` file per lead time, all
35 members).
``PROFILES`` gives, per model, the variable table, the packages read only for
static fields and the source attributes of the store.

Output: ``<out>/<run tag>.zarr`` with one group ``surface``:
- coordinates ``member`` (a single member 0, to share the ensemble layout),
  ``time`` (seconds since run), ``lat``, ``lon`` (ascending, native 0.01° grid
  cropped to France + ~100 km); ``time`` is the union of the lead times of all
  variables, a variable missing at a lead time holds NaN there (ARPEGE: some
  fields become 3-hourly after +48 h);
- one array per variable, dims (member, time, lat, lon), chunks of
  1 x all lead times x 32 x 32 points, zstd; for ensembles (``ifs-ens``,
  ``pearp``) all members x all lead times x 8 x 8 points, members from the
  GRIB ``number``; a variable may be the sum of several GRIB parameters
  (``SumSpec``: PEARP rain = convective + large-scale);
- ``orog`` (lat, lon): model orography (AROME SP3, or an optional constants
  file), for the altitude correction.

Normalisation at ingestion (see CLAUDE.md): accumulations since run start are
turned into amounts per step, K -> °C, Pa -> hPa, cloud fractions -> %.
Units are converted from the GRIB ``units`` key, and an unexpected unit is an
error rather than a silent mistake.

Memory: decoded fields are not kept in RAM. Each cropped field is appended to
a per-variable spool file (raw float32, ``<run tag>.zarr.spool`` next to the
store), then each variable is assembled, converted and written in turn. The
peak is about three times one variable: ~400 MB per variable on the cropped
AROME grid (52 lead times x ~1150 x 1700 float32), ~190 MB for PEARP
(35 members x 67 lead times x 116 x 171), ~8 MB for ARPEGE. The spool takes
on disk the size of the uncompressed run (PEARP ~3 GB) until the store is
published.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import warnings
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import numpy as np
import zarr
from zarr.codecs import ZstdCodec

from ingest.meteofrance_paquets import RunStage, format_run, parse_run, run_tag, staged_runs
from ingest.meteofrance_wcs import FRANCE_BBOX, BBox, _atomic_write
from ingest.zarr_writer import DecodedField, _publish, crop, field_from_handle

logger = logging.getLogger(__name__)

SPATIAL_CHUNK = 32
ZSTD_LEVEL = 3
GRAVITY = 9.80665
LATEST = "latest.json"
# Pseudo package name of the optional constants file in ``convert_run``.
CONSTANTS_PACKAGE = "constants"
_STORE = re.compile(r"^(\d{8}T\d{2}Z)\.zarr$")

Kind = Literal["instant", "max", "accum", "mean", "static"]


# --------------------------------------------------------------------------- variables


@dataclass(frozen=True)
class VarSpec:
    """How to recognise one variable among the GRIB messages, and its stored unit."""

    name: str
    short_names: tuple[str, ...]
    units: str
    kind: Kind = "instant"
    type_of_level: str | None = None
    level: int | None = None
    description: str = ""
    # GRIB unit assumed when eccodes does not know the parameter (``units`` is
    # "unknown"), e.g. the AROME-IFS total cloud cover (WMO 0/6/1, in %).
    units_if_unknown: str | None = None
    # Accumulations ("accum") and time means ("mean") that restart every
    # ``bucket_hours`` (GEFS: 6 h buckets) instead of covering the whole run.
    bucket_hours: int | None = None
    # A coarser grid than the rest of the run (GEFS low cloud cover at 0.5°):
    # interpolated bilinearly onto the run grid instead of refused.
    regrid: bool = False

    def grib_units(self, meta_units: str) -> str:
        if self.units_if_unknown and meta_units in ("unknown", ""):
            return self.units_if_unknown
        return meta_units

    def matches(self, meta: MessageMeta) -> bool:
        if meta.short_name not in self.short_names:
            return False
        if self.type_of_level is not None and meta.type_of_level != self.type_of_level:
            return False
        return self.level is None or meta.level == self.level


# eccodes 2.50 short names; MF local names (e.g. CAPE_INS) accepted as aliases.
# Time-maximum gusts come out as ``max_10efg`` / ``max_10nfg`` on real AROME files.
# Run ``python -m ingest.mf_paquets_convert inventory`` on a real run to check them.
AROME_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust_u10",
        ("10efg", "max_10efg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m eastward gust component, max over the past step",
    ),
    VarSpec(
        "gust_v10",
        ("10nfg", "max_10nfg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m northward gust component, max over the past step",
    ),
    VarSpec("rain", ("tirf",), "mm", "accum", description="liquid precipitation per step"),
    VarSpec("snow", ("tsnowp",), "mm", "accum", description="snowfall (water equivalent) per step"),
    VarSpec("graupel", ("tgrp",), "mm", "accum", description="graupel per step"),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("mcc", ("mcc",), "%", description="medium cloud cover"),
    VarSpec("hcc", ("hcc",), "%", description="high cloud cover"),
    VarSpec("cape", ("CAPE_INS", "cape"), "J kg-1", description="convective available energy"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec("orog", ("orog", "h", "z"), "m", "static", description="model orography"),
)
REQUIRED = frozenset({"t2m", "u10", "v10", "orog"})
# Packages read only for static fields.
STATIC_PACKAGES = frozenset({"SP3"})

# ARPEGE 0.1° SP1/SP2, names checked with ``mf_paquets_convert inventory --model arpege``
# on the real run of 2026-11-27 12z. ``tp`` is the total precipitation (all
# phases), stored as ``precip_total``; ``tirf`` (rain) and ``tsnowp`` (snow) are
# its phases. The gust speed ``max_i10fg`` is stored next to its components.
# The packages carry neither total cloud cover nor orography: ``tcc`` is kept in
# case it appears, the orography comes from ``constant-eurat01.grib2``.
ARPEGE_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("d2m", ("2d",), "degC", "instant", "heightAboveGround", 2, "2 m dewpoint"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust_u10",
        ("10efg", "max_10efg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m eastward gust component, max over the past step",
    ),
    VarSpec(
        "gust_v10",
        ("10nfg", "max_10nfg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m northward gust component, max over the past step",
    ),
    VarSpec(
        "gust10",
        ("max_i10fg", "i10fg", "10fg", "max_10fg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m gust speed, max over the past step",
    ),
    VarSpec("precip_total", ("tp",), "mm", "accum", description="total precipitation per step"),
    VarSpec("rain", ("tirf",), "mm", "accum", description="liquid precipitation per step"),
    VarSpec("snow", ("tsnowp",), "mm", "accum", description="snowfall (water equivalent) per step"),
    VarSpec("tcc", ("tcc",), "%", description="total cloud cover"),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("mcc", ("mcc",), "%", description="medium cloud cover"),
    VarSpec("hcc", ("hcc",), "%", description="high cloud cover"),
    VarSpec("cape", ("CAPE_INS", "cape"), "J kg-1", description="convective available energy"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec("orog", ("orog", "h", "z"), "m", "static", description="model orography"),
)


# AROME-IFS 0.025° SP1/SP2, names checked on the real files of 2026-12-05 12z
# (scripts/probe_arome_ifs.py): AROME names, plus the total precipitation
# ``tp``, the gust speed ``max_i10fg`` and the dewpoint. The total cloud cover
# is WMO 0/6/1 (surface, from +1 h like lcc), unknown to eccodes 2.50: read as
# ``d0c6n1`` with units "unknown", stored in %. The orography is ``h`` at +0 h
# in SP2 (``t`` surface, ``max_2t``/``min_2t``, ``2sh``, ``blh`` are not kept).
AROME_IFS_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("d2m", ("2d",), "degC", "instant", "heightAboveGround", 2, "2 m dewpoint"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust_u10",
        ("10efg", "max_10efg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m eastward gust component, max over the past step",
    ),
    VarSpec(
        "gust_v10",
        ("10nfg", "max_10nfg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m northward gust component, max over the past step",
    ),
    VarSpec(
        "gust10",
        ("max_i10fg", "i10fg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m gust speed, max over the past step",
    ),
    VarSpec("precip_total", ("tp",), "mm", "accum", description="total precipitation per step"),
    VarSpec("rain", ("tirf",), "mm", "accum", description="liquid precipitation per step"),
    VarSpec("snow", ("tsnowp",), "mm", "accum", description="snowfall (water equivalent) per step"),
    VarSpec("graupel", ("tgrp",), "mm", "accum", description="graupel per step"),
    VarSpec(
        "tcc",
        ("tcc", "d0c6n1"),
        "%",
        type_of_level="surface",
        description="total cloud cover",
        units_if_unknown="%",
    ),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("mcc", ("mcc",), "%", description="medium cloud cover"),
    VarSpec("hcc", ("hcc",), "%", description="high cloud cover"),
    VarSpec("cape", ("CAPE_INS", "cape"), "J kg-1", description="convective available energy"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec(
        "orog", ("orog", "h"), "m", "static", type_of_level="surface", description="model orography"
    ),
)


# ECMWF IFS 0.1° open data (``ingest.ecmwf_opendata``), names checked on the
# real files of 2026-11-27 00z. No 2 m relative humidity: the reader derives it
# from the dewpoint. ``tp`` is the total precipitation, ``sf`` its snow part.
# The gust is ``10fg``, the maximum over the last hour up to +90 h (stepRange
# 23-24 at +24 h): two hours out of three are not seen; ``10fg3`` over 3 h from
# +93 to +144 h; ``10fg`` over 6 h after (144-150 at +150 h). The orography is
# the geopotential ``z`` at +0 h.
IFS_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("d2m", ("2d",), "degC", "instant", "heightAboveGround", 2, "2 m dewpoint"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust10",
        ("10fg", "10fg3", "10fg6"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m gust speed, max over the last hour up to +90 h (not the whole step), "
        "over the step after",
    ),
    VarSpec("precip_total", ("tp",), "mm", "accum", description="total precipitation per step"),
    VarSpec("snow", ("sf",), "mm", "accum", description="snowfall (water equivalent) per step"),
    VarSpec("tcc", ("tcc",), "%", description="total cloud cover"),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("msl",), "hPa", description="mean sea level pressure"),
    VarSpec("orog", ("z",), "m", "static", type_of_level="surface", description="model orography"),
)

# NOAA GFS 0.25° (``ingest.noaa_opendata``), names checked on the real files
# of 2026-12-06 12z: only the instantaneous cloud covers and the precipitation
# accumulated since the run start are staged (the files also hold time means
# and 6 h buckets under the same short names). The gust is instantaneous. The
# orography is ``orog`` (HGT surface) at +0 h. ``gh`` at 500 hPa is staged but
# not converted until the pressure group exists.
GFS_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust10",
        ("gust",),
        "m s-1",
        "instant",
        "surface",
        description="instantaneous wind gust at the lead time (not a maximum over the step)",
    ),
    VarSpec("precip_total", ("tp",), "mm", "accum", description="total precipitation per step"),
    VarSpec("tcc", ("tcc",), "%", description="total cloud cover"),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec(
        "orog", ("orog",), "m", "static", type_of_level="surface", description="model orography"
    ),
)
GFS_REQUIRED = frozenset({"t2m", "u10", "v10", "precip_total", "orog"})

# NOAA GEFS (``ingest.noaa_opendata``, 31 members: 0 control, 1-30
# perturbed), names checked on the real files of 2026-12-06 12z: surface
# fields at 0.25°; the precipitation and both cloud covers are a total or a
# time mean over the current 6 h bucket, turned into 3 h values; the low cloud
# cover (``tcc`` on ``lowCloudLayer`` for eccodes) is at 0.5°, interpolated
# onto the 0.25° grid. No cloud cover at +0 h.
GEFS_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust10",
        ("gust",),
        "m s-1",
        "instant",
        "surface",
        description="instantaneous wind gust at the lead time (not a maximum over the step)",
    ),
    VarSpec(
        "precip_total",
        ("tp",),
        "mm",
        "accum",
        description="total precipitation per step",
        bucket_hours=6,
    ),
    VarSpec(
        "tcc",
        ("tcc",),
        "%",
        "mean",
        "atmosphere",
        description="total cloud cover, mean over the step",
        bucket_hours=6,
    ),
    VarSpec(
        "lcc",
        ("tcc", "lcc"),
        "%",
        "mean",
        "lowCloudLayer",
        description="low cloud cover, mean over the step (0.5° source grid)",
        bucket_hours=6,
        regrid=True,
    ),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec(
        "orog", ("orog",), "m", "static", type_of_level="surface", description="model orography"
    ),
)

# PEARP (ARPEGE ensemble, EURAT01 0.1°) files staged by ``ingest.pearp``: only
# the 16 fields of ``pearp.PEARP_FIELDS``, short names checked with
# ``pearp_fetch calibrate`` on the real +6 h file of 2026-11-30 12z. Rain and
# snow come in convective and large-scale parts, summed by ``PEARP_SUMS``. The
# rain parts are declared as rates (``kg m**-2 s**-1``) but hold the amount
# accumulated since the run start, in kg m-2: checked on 2026-12-01 with
# scripts/pearp_rain_units.py (domain mean x1.97 from +6 h to +12 h, no
# decrease; see docs/ingestion-pearp.md, "Unité trompeuse"). No total cloud cover and no gust speed (the reader
# derives it from its components); the orography comes from the ARPEGE
# constants file (same EURAT01 grid).
PEARP_VARIABLES: tuple[VarSpec, ...] = (
    VarSpec("t2m", ("2t",), "degC", "instant", "heightAboveGround", 2, "2 m temperature"),
    VarSpec("r2", ("2r",), "%", "instant", "heightAboveGround", 2, "2 m relative humidity"),
    VarSpec("u10", ("10u",), "m s-1", "instant", "heightAboveGround", 10, "10 m eastward wind"),
    VarSpec("v10", ("10v",), "m s-1", "instant", "heightAboveGround", 10, "10 m northward wind"),
    VarSpec(
        "gust_u10",
        ("10efg", "max_10efg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m eastward gust component, max over the past step (1 h to +48 h, then 3 h)",
    ),
    VarSpec(
        "gust_v10",
        ("10nfg", "max_10nfg"),
        "m s-1",
        "max",
        "heightAboveGround",
        10,
        "10 m northward gust component, max over the past step (1 h to +48 h, then 3 h)",
    ),
    VarSpec("rain_conv", ("crr",), "mm", "accum", description="convective rain per step"),
    VarSpec("rain_ls", ("lsrr",), "mm", "accum", description="large-scale rain per step"),
    VarSpec("snow_conv", ("csfwe",), "mm", "accum", description="convective snowfall per step"),
    VarSpec("snow_ls", ("lsfwe",), "mm", "accum", description="large-scale snowfall per step"),
    VarSpec("lcc", ("lcc",), "%", description="low cloud cover"),
    VarSpec("mcc", ("mcc",), "%", description="medium cloud cover"),
    VarSpec("hcc", ("hcc",), "%", description="high cloud cover"),
    VarSpec("cape", ("CAPE_INS", "cape"), "J kg-1", description="convective available energy"),
    VarSpec("sp", ("sp",), "hPa", type_of_level="surface", description="surface pressure"),
    VarSpec("mslp", ("prmsl",), "hPa", description="mean sea level pressure"),
    VarSpec("orog", ("orog", "h", "z"), "m", "static", description="model orography"),
)


@dataclass(frozen=True)
class SumSpec:
    """A stored variable that is the sum of other variables (its parts are not stored)."""

    name: str
    parts: tuple[str, ...]
    description: str = ""


PEARP_SUMS: tuple[SumSpec, ...] = (
    SumSpec("rain", ("rain_conv", "rain_ls"), "liquid precipitation per step"),
    SumSpec("snow", ("snow_conv", "snow_ls"), "snowfall (water equivalent) per step"),
)
PEARP_REQUIRED = frozenset({"t2m", "u10", "v10", "rain", "orog"})

METEOFRANCE_ATTRS = {"source": "Météo-France", "license": "Licence Ouverte Etalab 2.0"}
ECMWF_ATTRS = {
    "source": "ECMWF open data (https://www.ecmwf.int)",
    "license": "CC BY 4.0",
    "modifications": "cropped to France + ~100 km, accumulations per step, units converted",
}
NOAA_ATTRS = {
    "source": "NOAA/NWS/NCEP open data (https://registry.opendata.aws/noaa-gfs-bdp-pds/)",
    "license": "NOAA open data, attribution requested",
    "modifications": "cropped to France + ~100 km, accumulations per step, units converted",
}


@dataclass(frozen=True)
class ConvertProfile:
    """What to read in the staged packages of one model."""

    variables: tuple[VarSpec, ...]
    static_packages: frozenset[str] = frozenset()
    required: frozenset[str] = REQUIRED
    attrs: dict[str, str] = field(default_factory=lambda: dict(METEOFRANCE_ATTRS))
    # Points per chunk side: 32 for deterministic models (1 member x all lead
    # times x 32 x 32), 8 for ensembles (all members x all lead times x 8 x 8).
    spatial_chunk: int = SPATIAL_CHUNK
    sums: tuple[SumSpec, ...] = ()
    # Environment variables naming the constants file, tried in order after
    # ``<MODEL>_CONSTANTS`` (PEARP shares the ARPEGE EURAT01 grid).
    constants_env: tuple[str, ...] = ()


ENSEMBLE_CHUNK = 8

PROFILES: dict[str, ConvertProfile] = {
    "arome": ConvertProfile(AROME_VARIABLES, STATIC_PACKAGES),
    "arpege": ConvertProfile(ARPEGE_VARIABLES),
    # Deterministic, 1 member: 32 x 32 chunks like AROME. No static package.
    "arome-ifs": ConvertProfile(AROME_IFS_VARIABLES, static_packages=frozenset()),
    "ifs": ConvertProfile(IFS_VARIABLES, attrs=dict(ECMWF_ATTRS)),
    "gfs": ConvertProfile(GFS_VARIABLES, required=GFS_REQUIRED, attrs=dict(NOAA_ATTRS)),
    # Members 0 (control) to 30 from the GRIB ``number`` key.
    "gefs": ConvertProfile(
        GEFS_VARIABLES,
        required=GFS_REQUIRED | {"lcc"},
        attrs={**NOAA_ATTRS, "source": NOAA_ATTRS["source"].replace("gfs-bdp-pds", "gefs")},
        spatial_chunk=ENSEMBLE_CHUNK,
    ),
    # Members 1-50 from the GRIB ``number`` key, the control (``number`` 0) and
    # the orography from the ``control`` package.
    "ifs-ens": ConvertProfile(IFS_VARIABLES, attrs=dict(ECMWF_ATTRS), spatial_chunk=ENSEMBLE_CHUNK),
    # Members 0 (control) to 34 from the GRIB ``number`` key.
    "pearp": ConvertProfile(
        PEARP_VARIABLES,
        required=PEARP_REQUIRED,
        spatial_chunk=ENSEMBLE_CHUNK,
        sums=PEARP_SUMS,
        constants_env=("ARPEGE_CONSTANTS",),
    ),
}


def normalize_units(units: str) -> str:
    """Spelling-independent form of a unit string.

    eccodes writes exponents as ``m**2 s**-2`` while other tables use
    ``m2 s-2``: drop ``**`` and collapse whitespace so both compare equal.
    """
    return " ".join(units.replace("**", "").split())


# Conversions from the (normalized) GRIB ``units`` key to the stored unit.
# Keyed on the target too: ``m2 s-2`` is a geopotential for ``m`` (divided by g)
# but a specific energy for ``J kg-1`` (1 J kg-1 = 1 m2 s-2, identity).
_CONVERSIONS: dict[tuple[str, str], Callable[[np.ndarray], np.ndarray]] = {
    ("K", "degC"): lambda v: v - np.float32(273.15),
    ("Pa", "hPa"): lambda v: v / np.float32(100.0),
    ("(0 - 1)", "%"): lambda v: v * np.float32(100.0),
    ("0-1", "%"): lambda v: v * np.float32(100.0),
    ("1", "%"): lambda v: v * np.float32(100.0),
    ("Proportion", "%"): lambda v: v * np.float32(100.0),
    ("m2 s-2", "m"): lambda v: v / np.float32(GRAVITY),
    # Precipitation as a water depth (ECMWF-style ``tp`` in m, ``sf`` in m of water).
    ("m", "mm"): lambda v: v * np.float32(1000.0),
    ("m of water equivalent", "mm"): lambda v: v * np.float32(1000.0),
}
# Same quantity, same scale: stored as is.
_SAME_UNITS = {
    ("kg m-2", "mm"),
    ("m2 s-2", "J kg-1"),
}


def accumulated_units(grib_units: str) -> str:
    """Unit of a rate accumulated over time: ``kg m-2 s-1`` summed over seconds is ``kg m-2``.

    Météo-France encodes PEARP rain as the rate parameters (convective and
    large-scale rain rate) with an accumulation since the run start.
    """
    norm = normalize_units(grib_units)
    return norm[: -len(" s-1")] if norm.endswith(" s-1") else grib_units


def convert_units(values: np.ndarray, grib_units: str, target: str) -> np.ndarray:
    key = (normalize_units(grib_units), normalize_units(target))
    if key[0] == key[1] or key in _SAME_UNITS:
        return values
    fn = _CONVERSIONS.get(key)
    if fn is None:
        raise ValueError(f"no conversion from GRIB units {grib_units!r} to {target!r}")
    return fn(values)


def from_buckets(
    values: np.ndarray, steps: np.ndarray, bucket: int, *, mean: bool = False
) -> np.ndarray:
    """Bucket totals or means (time first) -> amount or mean over each step.

    Each value covers the time since the start of its bucket: ``(end - 1) //
    bucket * bucket`` (GEFS, 6 h: 0-3 at +3 h, 0-6 at +6 h, 6-9 at +9 h). The
    result covers the time since the previous lead time with a value: the
    difference with that value when it is in the same bucket (for a mean,
    weighted by the durations), the value itself otherwise. NaN at lead time
    0 and where the field is missing; small negatives from packing clipped to 0.
    """
    out = np.full_like(values, np.nan)
    prev_step, prev = None, None
    for i, step in enumerate(steps):
        cur = values[i]
        if step == 0 or np.isnan(cur).all():
            if step == 0:
                prev_step, prev = None, None
            continue
        start = (int(step) - 1) // bucket * bucket
        if prev_step is not None and prev_step > start:
            if mean:
                span = step - prev_step
                out[i] = (cur * (step - start) - prev * (prev_step - start)) / span
            else:
                out[i] = cur - prev
        else:
            out[i] = cur
        prev_step, prev = int(step), cur
    np.maximum(out, 0, out=out, where=~np.isnan(out))
    return out


def regrid_bilinear(f: DecodedField, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Values of a regular lat/lon field at the points of another regular grid inside it."""
    eps = 1e-6
    if (
        lats[0] < f.lats[0] - eps
        or lats[-1] > f.lats[-1] + eps
        or lons[0] < f.lons[0] - eps
        or lons[-1] > f.lons[-1] + eps
    ):
        raise ValueError("target grid is not inside the field to regrid")
    rows = np.stack([np.interp(lons, f.lons, row) for row in f.values])
    return np.stack([np.interp(lats, f.lats, col) for col in rows.T], axis=1).astype(np.float32)


def per_step(cumulative: np.ndarray, steps: np.ndarray) -> np.ndarray:
    """Accumulations since run start (time first) -> amount since the previous field.

    The value at lead time 0 is NaN (nothing accumulated yet). Each value is
    the amount accumulated since the previous lead time that has a field, or
    since the run start for the first one. A missing field (NaN) stays NaN and
    the next present field covers both steps: ARPEGE precipitation becomes
    3-hourly after +48 h on an hourly time axis, and totals are preserved.
    Small negative values from GRIB packing are clipped to 0.
    """
    out = np.full_like(cumulative, np.nan)
    prev = np.zeros_like(cumulative[0])
    for i, step in enumerate(steps):
        if step == 0:
            prev = np.zeros_like(cumulative[0])
            continue
        cur = cumulative[i]
        present = ~np.isnan(cur)
        out[i] = np.where(present, cur - prev, np.nan)
        prev = np.where(present, cur, prev)
    np.maximum(out, 0, out=out, where=~np.isnan(out))
    return out


# --------------------------------------------------------------------------- GRIB reading


@dataclass(frozen=True)
class MessageMeta:
    short_name: str
    type_of_level: str
    level: int
    step_type: str
    end_step: int  # hours
    units: str
    name: str = ""
    number: int = 0  # ensemble member (GRIB ``number``), 0 for a control or deterministic run

    @property
    def key(self) -> str:
        base = f"{self.short_name}_{self.type_of_level}_{self.level}"
        return base if self.step_type == "instant" else f"{base}_{self.step_type}"


MessageReader = Callable[
    [Path, Callable[[MessageMeta], bool]], Iterator[tuple[MessageMeta, DecodedField | None]]
]


def read_messages_eccodes(
    path: Path, want: Callable[[MessageMeta], bool]
) -> Iterator[tuple[MessageMeta, DecodedField | None]]:
    """Yield every message of a multi-message GRIB file; decode values only when wanted."""
    import eccodes  # local import: heavy native dependency

    with open(path, "rb") as fh:
        while True:
            gid = eccodes.codes_grib_new_from_file(fh)
            if gid is None:
                return
            try:
                meta = _meta(eccodes, gid)
                yield meta, (field_from_handle(gid) if want(meta) else None)
            finally:
                eccodes.codes_release(gid)


# GRIB stepUnits code -> seconds per unit (code table 4.4).
_STEP_UNIT_SECONDS = {
    "0": 60,
    "1": 3600,
    "2": 86400,
    "10": 3 * 3600,
    "11": 6 * 3600,
    "12": 12 * 3600,
    "13": 1,
}
# Unit suffix eccodes appends to a step that is not in hours (e.g. DWD ICON ``0m``).
_STEP_SUFFIX_SECONDS = {"s": 1, "m": 60, "h": 3600, "D": 86400}


def end_step_hours(value: str, step_units: str = "1") -> int:
    """The ``endStep`` key in whole hours.

    eccodes returns ``24`` for an hourly step but ``1440m`` when the message
    counts in minutes (DWD ICON-D2, 2026-12-05): the suffix wins over
    ``stepUnits``, a bare number is in ``stepUnits``.
    """
    m = re.fullmatch(r"\s*(-?\d+)\s*([A-Za-z]*)\s*", str(value))
    if not m:
        raise ValueError(f"unexpected endStep {value!r}")
    number, suffix = int(m.group(1)), m.group(2)
    if suffix:
        if suffix not in _STEP_SUFFIX_SECONDS:
            raise ValueError(f"unexpected endStep unit {value!r}")
        seconds = number * _STEP_SUFFIX_SECONDS[suffix]
    else:
        seconds = number * _STEP_UNIT_SECONDS.get(str(step_units), 3600)
    return seconds // 3600


def _meta(eccodes, gid) -> MessageMeta:
    def get(key: str, default: str = "") -> str:
        try:
            return str(eccodes.codes_get(gid, key))
        except Exception:  # noqa: BLE001 - eccodes raises many key-not-found variants
            return default

    short = get("shortName", "unknown")
    if short in ("unknown", ""):
        short = "d{}c{}n{}".format(
            get("discipline"), get("parameterCategory"), get("parameterNumber")
        )
    end_step = end_step_hours(get("endStep", "0"), get("stepUnits", "1"))
    return MessageMeta(
        short_name=short,
        type_of_level=get("typeOfLevel"),
        level=int(get("level", "0")),
        step_type=get("stepType", "instant"),
        end_step=end_step,
        units=get("units"),
        name=get("name"),
        number=int(get("number", "0") or 0),
    )


# --------------------------------------------------------------------------- conversion


@dataclass
class ConvertReport:
    path: Path
    run: datetime
    variables: list[str]
    steps: list[int]
    fields: int = 0
    unknown: dict[str, int] = field(default_factory=dict)
    missing: dict[str, list[int]] = field(default_factory=dict)


class _Spool:
    """Decoded fields on disk, one raw float32 file per variable, read back variable by variable.

    Keeping every field of a run in RAM costs the whole uncompressed run (PEARP:
    ~3 GB, and ~46 GB when the fields were views of the uncropped grid). Here a
    field costs nothing once written; ``assemble`` rebuilds one variable as
    (member, time, lat, lon).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        if path.exists():
            logger.warning("removing stale %s", path)
            shutil.rmtree(path)
        path.mkdir(parents=True)
        self.index: dict[str, dict[tuple[int, int], int]] = {}
        self.shape: tuple[int, int] | None = None
        self._files: dict[str, object] = {}
        self._count: dict[str, int] = {}

    def add(self, name: str, key: tuple[int, int], values: np.ndarray) -> bool:
        """Append one field; return False when ``key`` was already there (the last one wins)."""
        if self.shape is None:
            self.shape = values.shape
        elif values.shape != self.shape:
            raise ValueError(f"{name}: field shape {values.shape} differs from {self.shape}")
        fh = self._files.get(name)
        if fh is None:
            fh = self._files[name] = open(self.path / f"{name}.f32", "wb")  # noqa: SIM115
            self._count[name] = 0
        np.ascontiguousarray(values, dtype=np.float32).tofile(fh)
        by_key = self.index.setdefault(name, {})
        new = key not in by_key
        by_key[key] = self._count[name]
        self._count[name] += 1
        return new

    def finish(self) -> None:
        for fh in self._files.values():
            fh.close()
        self._files.clear()

    def assemble(
        self,
        name: str,
        m_idx: dict[int, int],
        t_idx: dict[int, int],
        shape: tuple[int, int, int, int],
    ) -> np.ndarray:
        data = np.full(shape, np.nan, dtype=np.float32)
        by_key = self.index[name]
        mm = np.memmap(
            self.path / f"{name}.f32",
            dtype=np.float32,
            mode="r",
            shape=(self._count[name], *shape[2:]),
        )
        try:
            for (m, h), pos in by_key.items():
                if m in m_idx and h in t_idx:  # a sum part may have extra keys
                    data[m_idx[m], t_idx[h]] = mm[pos]
        finally:
            del mm
        return data

    def drop(self, name: str) -> None:
        self.index.pop(name, None)
        (self.path / f"{name}.f32").unlink(missing_ok=True)

    def close(self) -> None:
        self.finish()
        shutil.rmtree(self.path, ignore_errors=True)


def _match(meta: MessageMeta, specs: Iterable[VarSpec]) -> VarSpec | None:
    for spec in specs:
        if spec.matches(meta):
            return spec
    return None


def convert_run(
    raw_root: Path,
    run: datetime,
    out_root: Path,
    *,
    reader: MessageReader = read_messages_eccodes,
    variables: tuple[VarSpec, ...] = AROME_VARIABLES,
    bbox: BBox | None = FRANCE_BBOX,
    static_packages: frozenset[str] = STATIC_PACKAGES,
    required: frozenset[str] = REQUIRED,
    constants: Path | None = None,
    attrs: dict | None = None,
    spatial_chunk: int = SPATIAL_CHUNK,
    sums: tuple[SumSpec, ...] = (),
) -> ConvertReport:
    """Build ``<out_root>/<run tag>.zarr`` from a complete staged run and publish it.

    Ensembles: each message goes to the member of its GRIB ``number`` (0 for a
    deterministic run or a control forecast); the ``member`` axis holds every
    number found. Chunks are all members x all lead times x ``spatial_chunk``
    squared points.

    Packages in ``static_packages`` only provide static fields (orography): SP3
    also carries other parameters that must not override SP1/SP2 fields.
    ``constants`` is an optional GRIB file read for static fields only (e.g.
    Météo-France ``constant-eurat01.grib2`` for the ARPEGE orography); a static
    field found there wins over one found in the packages.

    ``sums`` replaces parts by their sum, member by member and lead time by
    lead time (NaN when a part is missing), before the per-step conversion.
    The parts must share kind and unit, and are not stored.
    """
    stage = RunStage(Path(raw_root), run)
    manifest = stage.read_manifest()
    if manifest is None:
        raise ValueError(f"{stage.path}: run is not complete (no manifest)")
    if parse_run(manifest["run"]) != run:
        raise ValueError(f"{stage.path}: manifest is for {manifest['run']}")
    files = [
        (package, stage.path / package / f"{label}.grib2")
        for package, labels in manifest["packages"].items()
        for label in labels
    ]
    if constants is not None:
        # Read first, so its static fields are kept over any found later.
        static_packages = static_packages | {CONSTANTS_PACKAGE}
        files.insert(0, (CONSTANTS_PACKAGE, Path(constants)))

    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    final = out_root / f"{run_tag(run)}.zarr"
    tmp = final.with_name(final.name + ".tmp")
    spool = _Spool(final.with_name(final.name + ".spool"))
    try:
        report = _convert_spooled(
            stage,
            manifest,
            run,
            files,
            spool,
            tmp,
            final,
            reader=reader,
            variables=variables,
            bbox=bbox,
            static_packages=static_packages,
            required=required,
            attrs=attrs,
            spatial_chunk=spatial_chunk,
            sums=sums,
        )
    finally:
        spool.close()
    _publish(tmp, final)
    return report


def _convert_spooled(
    stage: RunStage,
    manifest: dict,
    run: datetime,
    files: list[tuple[str, Path]],
    spool: _Spool,
    tmp: Path,
    final: Path,
    *,
    reader: MessageReader,
    variables: tuple[VarSpec, ...],
    bbox: BBox | None,
    static_packages: frozenset[str],
    required: frozenset[str],
    attrs: dict | None,
    spatial_chunk: int,
    sums: tuple[SumSpec, ...],
) -> ConvertReport:
    time_specs = tuple(v for v in variables if v.kind != "static")
    static_specs = tuple(v for v in variables if v.kind == "static")

    # Pass over every file, spooling fields per variable and (member, lead hour).
    static: dict[str, np.ndarray] = {}
    units_seen: dict[str, str] = {}
    unknown: dict[str, int] = {}
    grid: tuple[np.ndarray, np.ndarray] | None = None
    n_fields = 0

    for package, path in files:
        specs_here = static_specs if package in static_packages else variables

        def want(meta: MessageMeta, specs_here=specs_here) -> bool:
            spec = _match(meta, specs_here)
            return spec is not None and not (spec.kind == "static" and spec.name in static)

        for meta, decoded in reader(path, want):
            spec = _match(meta, specs_here)
            if spec is None and package in static_packages and _match(meta, time_specs):
                continue  # e.g. a 2 m temperature inside SP3: ignored on purpose
            if spec is None:
                unknown[meta.key] = unknown.get(meta.key, 0) + 1
                continue
            if decoded is None:
                continue  # static field already read
            f = crop(decoded, bbox)
            del decoded  # the uncropped field is not needed any more
            same_grid = grid is not None and (
                f.lats.shape == grid[0].shape
                and f.lons.shape == grid[1].shape
                and np.allclose(f.lats, grid[0], atol=1e-6)
                and np.allclose(f.lons, grid[1], atol=1e-6)
            )
            if spec.regrid and not same_grid:
                if grid is None:
                    raise ValueError(f"{path.name} {meta.key}: coarse field before the run grid")
                f = DecodedField(regrid_bilinear(f, *grid), grid[0], grid[1])
            elif grid is None:
                grid = (f.lats, f.lons)
            elif not same_grid:
                raise ValueError(f"{path.name} {meta.key}: grid differs from the rest of the run")
            prev_units = units_seen.setdefault(spec.name, meta.units)
            if prev_units != meta.units:
                raise ValueError(
                    f"{spec.name}: units changed from {prev_units!r} to {meta.units!r}"
                )
            units = spec.grib_units(meta.units)
            grib_units = accumulated_units(units) if spec.kind == "accum" else units
            values = convert_units(f.values.astype(np.float32, copy=False), grib_units, spec.units)
            if spec.kind == "static":
                static[spec.name] = np.array(values, dtype=np.float32)  # own copy, small
            else:
                key = (meta.number, meta.end_step)
                if not spool.add(spec.name, key, values):
                    logger.warning(
                        "%s: duplicate field for member %d at +%dh, keeping the last",
                        spec.name,
                        *key,
                    )
            n_fields += 1
    spool.finish()

    if grid is None:
        raise ValueError(f"{stage.path}: no known variable in the run")
    specs = {s.name: s for s in variables}
    # Stored variable -> spooled parts (itself, or the parts of a SumSpec).
    stored: dict[str, tuple[str, ...]] = {n: (n,) for n in spool.index}
    for total in sums:
        specs[total.name] = _sum_spec(total, specs)
        for p in total.parts:
            stored.pop(p, None)
        if all(p in spool.index for p in total.parts):
            stored[total.name] = total.parts
            units_seen[total.name] = " + ".join(units_seen[p] for p in total.parts)
    absent = sorted(required - set(stored) - set(static))
    if absent:
        raise ValueError(
            f"{stage.path}: required variables missing: {absent}; "
            f"unknown GRIB keys: {sorted(unknown)}"
        )

    # Lead times and members: every (member, hour) of a stored variable; a sum
    # only has the keys that all its parts have.
    keys = set().union(
        *(set.intersection(*(set(spool.index[p]) for p in parts)) for parts in stored.values())
    )
    steps = np.array(sorted({h for _, h in keys}), dtype=np.int32)
    t_idx = {int(h): i for i, h in enumerate(steps)}
    members = sorted({m for m, _ in keys})
    m_idx = {m: i for i, m in enumerate(members)}
    shape = (len(members), steps.size, grid[0].size, grid[1].size)

    if tmp.exists():
        logger.warning("removing stale %s", tmp)
        shutil.rmtree(tmp)

    report = ConvertReport(
        final, run, variables=[], steps=[int(h) for h in steps], fields=n_fields, unknown=unknown
    )
    try:
        root = zarr.open_group(store=str(tmp), mode="w", zarr_format=3)
        root.attrs.update(
            {
                "model": manifest["model"],
                "grid": manifest["grid"],
                "run": format_run(run),
                "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                **METEOFRANCE_ATTRS,
                **(attrs or {}),
            }
        )
        group = _create_surface_group(root, steps, grid, members)
        codec = ZstdCodec(level=ZSTD_LEVEL)
        chunk_ll = (min(spatial_chunk, shape[2]), min(spatial_chunk, shape[3]))

        for name, parts in stored.items():
            spec = specs[name]
            # One variable in RAM at a time; a sum is NaN where any part is missing.
            data = spool.assemble(parts[0], m_idx, t_idx, shape)
            for part in parts[1:]:
                data += spool.assemble(part, m_idx, t_idx, shape)
            for part in parts:
                spool.drop(part)
            if spec.bucket_hours and spec.kind in ("accum", "mean"):
                for i in range(len(members)):
                    data[i] = from_buckets(
                        data[i], steps, spec.bucket_hours, mean=spec.kind == "mean"
                    )
                if spec.kind == "mean" and spec.units == "%":
                    # Differences of rounded means overshoot a little (102 %).
                    np.minimum(data, 100.0, out=data, where=~np.isnan(data))
            elif spec.kind == "accum":
                for i in range(len(members)):
                    data[i] = per_step(data[i], steps)
            elif spec.kind == "max" and 0 in t_idx:
                # A maximum over an empty period: IFS writes 0 at +0 h, store "no value".
                data[:, t_idx[0]] = np.nan
            expected = [
                int(h) for h in steps if not (spec.kind in ("accum", "max", "mean") and h == 0)
            ]
            # A lead time is a gap when one member at least has no value anywhere.
            gaps = [h for h in expected if np.isnan(data[:, t_idx[h]]).all(axis=(1, 2)).any()]
            if gaps:
                report.missing[name] = gaps
            arr = group.create_array(
                name,
                shape=shape,
                dtype="float32",
                chunks=(shape[0], shape[1], *chunk_ll),
                fill_value=np.nan,
                compressors=codec,
                dimension_names=["member", "time", "lat", "lon"],
            )
            arr[...] = data
            arr.attrs.update(_var_attrs(spec, units_seen[name]))
            report.variables.append(name)
            del data

        for name, values in static.items():
            spec = specs[name]
            arr = group.create_array(
                name,
                shape=values.shape,
                dtype="float32",
                chunks=chunk_ll,
                fill_value=np.nan,
                compressors=codec,
                dimension_names=["lat", "lon"],
            )
            arr[...] = values
            arr.attrs.update(_var_attrs(spec, units_seen[name]))
            report.variables.append(name)

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Consolidated metadata")
            zarr.consolidate_metadata(str(tmp))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return report


def _sum_spec(total: SumSpec, specs: dict[str, VarSpec]) -> VarSpec:
    """The spec of a sum of parts; the parts must share kind and unit.

    A part with no field at all leaves the sum absent (so a required sum
    fails); a (member, lead time) missing in one part is NaN in the sum.
    """
    parts = [specs[p] for p in total.parts]
    first = parts[0]
    if any(p.kind != first.kind or p.units != first.units for p in parts):
        raise ValueError(f"{total.name}: parts {total.parts} differ in kind or unit")
    return VarSpec(total.name, (), first.units, first.kind, description=total.description)


def _var_attrs(spec: VarSpec, grib_units: str) -> dict:
    attrs = {"units": spec.units, "kind": spec.kind, "grib_units": grib_units}
    if spec.description:
        attrs["description"] = spec.description
    if spec.kind == "accum":
        attrs["accumulation"] = "since the previous time with a value, ending at this time"
    if spec.kind == "max":
        attrs["cell_method"] = "time: maximum over the step ending at the time coordinate"
    if spec.kind == "mean":
        attrs["cell_method"] = "time: mean over the step ending at the time coordinate"
    if spec.regrid:
        attrs["regridded"] = "bilinear from a coarser grid of the same model"
    return attrs


def _create_surface_group(
    root: zarr.Group,
    steps: np.ndarray,
    grid: tuple[np.ndarray, np.ndarray],
    members: list[int] | None = None,
) -> zarr.Group:
    g = root.create_group("surface")
    coords = [
        ("member", np.asarray(members or [0], dtype="int16"), {}),
        ("time", (steps.astype("int32") * 3600), {"units": "seconds since run"}),
        ("lat", grid[0].astype("float64"), {"units": "degrees_north"}),
        ("lon", grid[1].astype("float64"), {"units": "degrees_east"}),
    ]
    for cname, values, cattrs in coords:
        a = g.create_array(cname, shape=values.shape, dtype=values.dtype, dimension_names=[cname])
        a[...] = values
        a.attrs.update(cattrs)
    return g


# --------------------------------------------------------------------------- published runs


def published_runs(out_root: Path) -> list[datetime]:
    """Runs with a published Zarr under ``out_root``, oldest first."""
    out_root = Path(out_root)
    if not out_root.is_dir():
        return []
    runs = []
    for p in out_root.iterdir():
        m = _STORE.match(p.name)
        if m and p.is_dir():
            runs.append(datetime.strptime(m.group(1), "%Y%m%dT%HZ").replace(tzinfo=UTC))
    return sorted(runs)


def write_latest(out_root: Path, run: datetime) -> None:
    """Point readers at ``run``: ``latest.json`` is replaced atomically."""
    payload = {"run": format_run(run), "path": f"{run_tag(run)}.zarr"}
    _atomic_write(Path(out_root) / LATEST, json.dumps(payload).encode())


def read_latest(out_root: Path) -> datetime | None:
    p = Path(out_root) / LATEST
    if not p.exists():
        return None
    return parse_run(json.loads(p.read_text())["run"])


def prune_stores(out_root: Path, keep: int) -> list[datetime]:
    """Delete published stores except the ``keep`` most recent and the one in latest.json."""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    runs = published_runs(out_root)
    kept = set(runs[-keep:])
    latest = read_latest(out_root)
    if latest is not None:
        kept.add(latest)
    removed = []
    for run in runs:
        if run not in kept:
            shutil.rmtree(Path(out_root) / f"{run_tag(run)}.zarr")
            removed.append(run)
    return removed


def next_run_to_convert(raw_root: Path, out_root: Path) -> datetime | None:
    """Latest complete staged run that has no published store yet."""
    staged = staged_runs(raw_root)
    if not staged:
        return None
    latest = staged[-1]
    return None if latest in published_runs(out_root) else latest
