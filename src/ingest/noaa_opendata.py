"""Download client for NOAA open data (GFS, GEFS), staged like an API Paquets run.

Facts this module relies on (listings and ``.idx`` files of the run 2026-12-06
12z, NOAA Open Data Dissemination pages on the AWS registry, SCN 21-32 for
NOMADS, checked 2026-12-06):
- the files are on AWS ``https://noaa-gfs-bdp-pds.s3.amazonaws.com`` (us-east-1)
  and on the Google mirror ``https://storage.googleapis.com/global-forecast-system``;
  no key and no announced quota; ``Range`` is accepted, a missing file is a 404.
  NOMADS (server-side crop) is not used: 120 hits per minute and per IP;
- path ``{root}/gfs.{YYYYMMDD}/{HH}/atmos/gfs.t{HH}z.pgrb2.0p25.f{FFF}``, with
  a text index ``….idx`` next to it: one line per message,
  ``n:offset:d=YYYYMMDDHH:VAR:level:time:``; a message ends where the next
  one starts (the last one at the end of the file);
- 4 runs a day, lead times hourly up to +120 h, then 3-hourly up to +384 h;
  the 12z run was complete to +192 h 4 h 33 after the run time;
- a run total over whole days is labelled in days (``0-2 day acc fcst`` at
  +48 h);
- the same field may come twice: ``APCP`` as the accumulation since the run
  start (``0-N hour acc``) and over the current 6 h bucket (identical for the
  first lead times of a bucket), ``LCDC``/``TCDC`` instantaneous and as a time
  mean; the instantaneous fields and the accumulation since the run start
  are kept, the first one in the file wins;
- licence: open data, NOAA asks for attribution and that modified data are not
  presented as the original.

A run is staged under ``<root>/<run tag>/sfc/<step>H.grib2`` (wanted messages
only) plus ``manifest.json``, so ``ingest.mf_paquets_zarr`` converts it
unchanged (profile ``gfs``). The download machinery (pacing, retries, source
fallback, previous run when the newest fails) is ``ecmwf_opendata.OpenDataClient``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from ingest.ecmwf_opendata import BadMessage, OpenDataClient, OpenDataError
from ingest.meteofrance_paquets import GRIB_HEAD, GRIB_TAIL, format_run
from ingest.meteofrance_wcs import _atomic_write

logger = logging.getLogger(__name__)

GFS_SOURCES = {
    "aws": "https://noaa-gfs-bdp-pds.s3.amazonaws.com",
    "google": "https://storage.googleapis.com/global-forecast-system",
}
DEFAULT_SOURCES = ("aws", "google")

GEFS_SOURCES = {
    "aws": "https://noaa-gefs-pds.s3.amazonaws.com",
    "google": "https://storage.googleapis.com/gfs-ensemble-forecast-system",
}
GFS_PATH = "gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}"

# accum: since the run start (GFS); bucket_accum / bucket_mean: total or time
# mean since the start of the current 6 h bucket (GEFS: 0-3 at +3 h, 0-6 at
# +6 h, 6-9 at +9 h...); static: at +0 h only.
Kind = Literal["instant", "accum", "bucket_accum", "bucket_mean", "static"]
BUCKET_HOURS = 6


@dataclass(frozen=True)
class IdxField:
    """One wanted message, as named in the ``.idx`` file (``VAR:level``)."""

    var: str
    level: str
    kind: Kind = "instant"
    # Staged without it (with a warning) when a run lacks it.
    optional: bool = False

    @property
    def name(self) -> str:
        return f"{self.var}:{self.level}"

    def time_labels(self, step: int) -> tuple[str, ...]:
        """Accepted ``time`` columns at ``step``; empty when not fetched there.

        A run total over whole days is written in days: ``0-1 day acc fcst``
        at +24 h, ``0-5 day acc fcst`` at +120 h (instantaneous fields stay in
        hours: ``24 hour fcst``).
        """
        if self.kind in ("bucket_accum", "bucket_mean"):
            if step == 0:
                return ()
            start = (step - 1) // BUCKET_HOURS * BUCKET_HOURS
            what = "acc" if self.kind == "bucket_accum" else "ave"
            return (f"{start}-{step} hour {what} fcst",)
        if self.kind == "accum":
            if step == 0:
                return ()
            hours = f"0-{step} hour acc fcst"
            return (hours, f"0-{step // 24} day acc fcst") if step % 24 == 0 else (hours,)
        if self.kind == "static" and step != 0:
            return ()
        return ("anl",) if step == 0 else (f"{step} hour fcst",)


@dataclass(frozen=True)
class NoaaModel:
    """One NOAA product: file family, wanted messages, lead times.

    Duck-types ``ecmwf_opendata.OpenDataModel`` for ``OpenDataClient``.
    """

    name: str
    grid: str
    fields: tuple[IdxField, ...]
    sources: dict[str, str]
    # File path under the source root, formatted with ``run`` and ``step``.
    path: str = GFS_PATH
    run_hours: tuple[int, ...] = (0, 6, 12, 18)
    max_lead_hours: int = 204
    hourly_until: int = 120
    step_after: int = 3
    rate_per_second: float = 20.0
    workers: int = 8
    members: int = 0
    package: str = "sfc"
    extra: tuple = ()
    source_label: str = "NOAA open data (NODD)"
    stream: str = "gfs"  # in log lines
    # Files fetched in parallel (``OpenDataClient.download_run``).
    file_workers: int = 1

    def steps(self, run: datetime) -> list[int]:
        """Lead times (hours) up to ``max_lead_hours``."""
        last = self.max_lead_hours
        steps = list(range(min(last, self.hourly_until) + 1))
        steps += list(range(self.hourly_until + self.step_after, last + 1, self.step_after))
        return steps

    def file_url(self, base: str, run: datetime, step: int) -> str:
        return f"{base}/{self.path.format(run=run, step=step)}"

    def index_url(self, base: str, run: datetime, step: int) -> str:
        return self.file_url(base, run, step) + ".idx"

    # For ``ecmwf_opendata.estimate``.
    @property
    def params(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fields if f.kind != "static")

    @property
    def static_params(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fields if f.kind == "static")


# Surface fields of the CLAUDE.md list, names checked on the real run of
# 2026-12-06 12z (eccodes: 2t, 2r, 10u, 10v, gust, prmsl, sp, tp, lcc, tcc,
# orog, gh). The gust is instantaneous. ``HGT:500 mb`` is staged for the
# pressure group to come (not converted yet).
GFS_FIELDS = (
    IdxField("TMP", "2 m above ground"),
    IdxField("RH", "2 m above ground"),
    IdxField("UGRD", "10 m above ground"),
    IdxField("VGRD", "10 m above ground"),
    IdxField("GUST", "surface", optional=True),
    IdxField("PRMSL", "mean sea level", optional=True),
    IdxField("PRES", "surface", optional=True),
    IdxField("APCP", "surface", "accum"),
    IdxField("LCDC", "low cloud layer"),
    IdxField("TCDC", "entire atmosphere", optional=True),
    IdxField("HGT", "500 mb", optional=True),
    IdxField("HGT", "surface", "static"),
)
GFS_025 = NoaaModel(name="gfs", grid="0.25", fields=GFS_FIELDS, sources=GFS_SOURCES)

# GEFS: one file per member and lead time (``gec00`` control, number 0 in
# the GRIB, ``gep01``..``gep30``), 3-hourly up to +240 h. Surface fields from
# ``pgrb2sp25`` (0.25°); the low cloud cover only exists in ``pgrb2bp5``
# (0.5°), as a time mean over the 6 h bucket like the total cloud cover and
# the precipitation (checked on 2026-12-06 12z). Neither cover exists at +0 h.
# ``HGT:500 mb`` (``pgrb2ap5``) is not fetched until the pressure group exists.
GEFS_MEMBERS = 31
GEFS_SP_FIELDS = (
    IdxField("TMP", "2 m above ground"),
    IdxField("RH", "2 m above ground"),
    IdxField("UGRD", "10 m above ground"),
    IdxField("VGRD", "10 m above ground"),
    IdxField("GUST", "surface", optional=True),
    IdxField("PRMSL", "mean sea level", optional=True),
    IdxField("PRES", "surface", optional=True),
    IdxField("APCP", "surface", "bucket_accum"),
    IdxField("TCDC", "entire atmosphere", "bucket_mean", optional=True),
    IdxField("HGT", "surface", "static"),
)
GEFS_LCC_FIELDS = (IdxField("TCDC", "low cloud layer", "bucket_mean"),)


def _member_tag(member: int) -> str:
    return "gec00" if member == 0 else f"gep{member:02d}"


def gefs_parts(members: int = GEFS_MEMBERS) -> tuple[NoaaModel, ...]:
    """One part per member and product: surface (0.25°) then low cloud (0.5°)."""
    parts = []
    for product, fields, grid, path in (
        ("sp", GEFS_SP_FIELDS, "0.25", "pgrb2sp25/{tag}.t{{run:%H}}z.pgrb2s.0p25.f{{step:03d}}"),
        ("lc", GEFS_LCC_FIELDS, "0.5", "pgrb2bp5/{tag}.t{{run:%H}}z.pgrb2b.0p50.f{{step:03d}}"),
    ):
        for m in range(members):
            tag = _member_tag(m)
            parts.append(
                NoaaModel(
                    name="gefs",
                    grid=grid,
                    fields=fields,
                    sources=GEFS_SOURCES,
                    path="gefs.{run:%Y%m%d}/{run:%H}/atmos/" + path.format(tag=tag),
                    hourly_until=0,
                    package=f"{product}{m:02d}",
                    stream=f"gefs {tag} {product}",
                )
            )
    return tuple(parts)


def gefs_model(members: int = GEFS_MEMBERS) -> NoaaModel:
    """GEFS as one model: the first part (control surface file) plus the others in ``extra``.

    ~26 000 range requests per run (~13 GB): 8 files at a time, 50 req/s.
    """
    first, *rest = gefs_parts(members)
    return replace(
        first, grid="0.25", extra=tuple(rest), rate_per_second=50.0, workers=4, file_workers=8
    )


GEFS_025 = gefs_model()
MODELS = {m.name: m for m in (GFS_025, GEFS_025)}


# --------------------------------------------------------------------------- index


@dataclass(frozen=True)
class IdxRecord:
    var: str
    level: str
    time: str
    offset: int
    length: int | None  # None for the last message of the file
    date: str = ""

    @property
    def name(self) -> str:
        return f"{self.var}:{self.level}"


def parse_idx(text: str) -> list[IdxRecord]:
    """Records of a NCEP ``.idx`` file, with each message length from the next offset."""
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split(":")
        if len(parts) < 6:
            raise OpenDataError(f"idx line {n}: {line[:80]!r}")
        try:
            offset = int(parts[1])
        except ValueError as exc:
            raise OpenDataError(f"idx line {n}: {exc}") from exc
        rows.append((parts, offset))
    out = []
    for i, (parts, offset) in enumerate(rows):
        end = rows[i + 1][1] if i + 1 < len(rows) else None
        if end is not None and end <= offset:
            raise OpenDataError(f"idx: offsets not increasing at message {parts[0]}")
        out.append(
            IdxRecord(
                var=parts[3],
                level=parts[4],
                time=parts[5],
                offset=offset,
                length=None if end is None else end - offset,
                date=parts[2].removeprefix("d="),
            )
        )
    return out


def select_idx(
    records: Sequence[IdxRecord], model: NoaaModel, run: datetime, step: int
) -> tuple[list[IdxRecord], list[str]]:
    """Wanted records at ``step`` in file order, and the optional fields lacking.

    Error if a required field is missing or if the index is for another run.
    """
    want = f"{run:%Y%m%d%H}"
    wrong = {r.date for r in records if r.date and r.date != want}
    if wrong:
        raise OpenDataError(f"+{step}h: index is for run {sorted(wrong)}, not {want}")
    chosen: list[IdxRecord] = []
    missing, lacking = [], []
    for f in model.fields:
        labels = f.time_labels(step)
        if not labels:
            continue
        found = [r for r in records if r.name == f.name and r.time in labels]
        if found:
            chosen.append(found[0])  # first one wins (APCP bucket = run total early on)
        elif f.optional:
            lacking.append(f.name)
        else:
            missing.append(f.name)
    if missing:
        raise OpenDataError(f"+{step}h: index lacks {missing}")
    return sorted(chosen, key=lambda r: r.offset), lacking


def check_message(data: bytes, rec: IdxRecord) -> None:
    if rec.length is not None and len(data) != rec.length:
        raise BadMessage(f"{rec.name}: got {len(data)} bytes, expected {rec.length}")
    if not data.startswith(GRIB_HEAD) or not data.endswith(GRIB_TAIL):
        raise BadMessage(f"{rec.name}: range is not a whole GRIB message")


# --------------------------------------------------------------------------- client


class NoaaClient(OpenDataClient):
    """``OpenDataClient`` reading NCEP ``.idx`` indexes."""

    @staticmethod
    def known_sources(model: NoaaModel) -> dict[str, str]:
        return model.sources

    def _fetch_step_from(
        self, base: str, run: datetime, step: int, dest: Path, part: NoaaModel
    ) -> tuple[int, int]:
        url = part.file_url(base, run, step)
        tag = f"{format_run(run)} {part.stream} +{step}h"
        index = self._get(part.index_url(base, run, step), what=f"{tag} index")
        records, lacking = select_idx(parse_idx(index.decode()), part, run, step)
        for name in lacking:
            log = logger.debug if name in self.lacking else logger.warning
            log("%s: %s absent from the index, staged without it", tag, name)
            self.lacking.setdefault(name, []).append(step)

        def fetch(rec: IdxRecord) -> bytes:
            end = "" if rec.length is None else str(rec.offset + rec.length - 1)
            rng = f"bytes={rec.offset}-{end}"
            for _ in range(2):
                data = self._get(url, {"Range": rng}, what=f"{tag} {rec.name}")
                try:
                    check_message(data, rec)
                    return data
                except BadMessage as exc:
                    logger.warning("%s %s, refetching", tag, exc)
            raise BadMessage(f"{tag} {rec.name}: bad message twice")

        with ThreadPoolExecutor(self.workers) as pool:
            parts = list(pool.map(fetch, records))
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"".join(parts)
        _atomic_write(dest, data)
        return len(parts), len(data)


def env_sources(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """``NOAA_SOURCES`` (comma-separated names or URLs), default aws, google."""
    env = os.environ if env is None else env
    raw = env.get("NOAA_SOURCES", "")
    names = tuple(s.strip() for s in raw.split(",") if s.strip())
    return names or DEFAULT_SOURCES
