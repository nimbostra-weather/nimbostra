"""Download client for ECMWF open data (IFS), staged like an API Paquets run.

Facts this module relies on (ECMWF Confluence "ECMWF open data: real-time
forecasts from IFS and AIFS" and "what's new at 0.1°", the ECMWF open data
page, and listings of the AWS mirror, checked 2026-11-27):
- the same files are served by ``https://data.ecmwf.int/forecasts`` (kept 2 to
  4 days, 500 to 2000 simultaneous connections for everyone) and by cloud
  mirrors, Google ``https://storage.googleapis.com/ecmwf-open-data`` and AWS
  ``https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com`` (kept much longer);
  no key, no quota, but S3 answers ``503 SlowDown``, at times to almost every
  request (2026-11-30): a source still throttled after the retries is dropped
  for the rest of the run and the next one is used;
- path ``{root}/{YYYYMMDD}/{HH}z/ifs/{0p25|0p1}/{stream}/{YYYYMMDDHH}0000-{step}h-{stream}-{type}[-sfc|-pl].grib2``;
  at 0.1° (since 2026-10-20, published ~2 h after 0.25°) surface and pressure
  fields are in separate ``-sfc`` and ``-pl`` files;
- each GRIB file has a ``.index`` next to it: one JSON record per message with
  ``_offset`` and ``_length``; messages are global fields in no useful order,
  so each wanted message costs one HTTP ``Range`` request;
- ``stream=oper, type=fc`` is the IFS control forecast (formerly HRES), also the
  control member of the ensemble; runs 00/12z go to +144 h by 3 h then to
  +360 h by 6 h, runs 06/18z stop at +144 h;
- licence CC BY 4.0 with the ECMWF terms of use: attribution required.

A run is staged under ``<root>/<run tag>/sfc/<step>H.grib2``, one file per lead
time holding only the wanted messages, plus an atomically written
``manifest.json`` in the API Paquets format, so ``ingest.mf_paquets_zarr``
converts it unchanged (profile ``ifs``).
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ingest.meteofrance_paquets import (
    GRIB_HEAD,
    GRIB_TAIL,
    MANIFEST,
    RunStage,
    format_run,
)
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy, _atomic_write

logger = logging.getLogger(__name__)

SOURCES = {
    "aws": "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    "ecmwf": "https://data.ecmwf.int/forecasts",
    "google": "https://storage.googleapis.com/ecmwf-open-data",
}
# data.ecmwf.int first: from the production server on 2026-11-30 it served one
# ENS lead time (550 messages, 268 MB) in 6.6 s at 83 req/s without a single
# 503. Google served the same files from another host (200, Range, 404 for a
# missing file). AWS answered 503 SlowDown to most GETs, even at 1 req/s.
DEFAULT_SOURCES = ("ecmwf", "google", "aws")
DEFAULT_TIMEOUT = httpx.Timeout(30.0, read=120.0)
PACKAGE = "sfc"


@dataclass(frozen=True)
class OpenDataModel:
    """One ECMWF open data product: which file family, which messages, which lead times."""

    name: str
    grid: str
    resol: str  # path segment: 0p1 or 0p25
    stream: str
    type: str
    params: tuple[str, ...]
    # Read at lead time 0 only (orography).
    static_params: tuple[str, ...] = ()
    # Accumulations and maxima: may be absent at lead time 0.
    optional_at_zero: tuple[str, ...] = ()
    # Fields a run may lack at any lead time: staged without them (with a
    # warning), stored as NaN by the conversion. The whole 2026-11-30 18z oper
    # run (0.1° and 0.25°) came without ``sf``, which failed every lead time.
    optional: tuple[str, ...] = ()
    # Other index names of a parameter, by lead time range (e.g. the 3-hourly gust).
    aliases: tuple[tuple[str, str], ...] = ()
    run_hours: tuple[int, ...] = (0, 6, 12, 18)
    max_lead_hours: int = 168
    # Lead time from which the step becomes 6-hourly, and last lead time of 06/18z runs.
    three_hourly_until: int = 144
    short_run_max_lead: int = 144
    rate_per_second: float = 10.0
    workers: int = 4
    # Ensembles: number of perturbed members expected for each parameter (0: a
    # single deterministic or control field), and other file families fetched
    # for each lead time (the control forecast of an ensemble).
    members: int = 0
    package: str = PACKAGE
    extra: tuple[OpenDataModel, ...] = ()
    # Written in the staging manifest.
    source_label: str = "ECMWF open data"

    def steps(self, run: datetime) -> list[int]:
        """Lead times (hours) of ``run`` up to ``max_lead_hours``."""
        last = self.max_lead_hours
        if run.hour in (6, 18):
            last = min(last, self.short_run_max_lead)
        steps = list(range(0, min(last, self.three_hourly_until) + 1, 3))
        steps += list(range(self.three_hourly_until + 6, last + 1, 6))
        return steps

    def file_url(self, base: str, run: datetime, step: int) -> str:
        suffix = "-sfc" if self.resol == "0p1" else ""
        return (
            f"{base}/{run:%Y%m%d}/{run:%H}z/ifs/{self.resol}/{self.stream}/"
            f"{run:%Y%m%d%H}0000-{step}h-{self.stream}-{self.type}{suffix}.grib2"
        )

    def index_url(self, base: str, run: datetime, step: int) -> str:
        return self.file_url(base, run, step).removesuffix(".grib2") + ".index"

    def canonical(self, param: str) -> str:
        return dict(self.aliases).get(param, param)

    def wanted(self, step: int) -> frozenset[str]:
        names = set(self.params)
        if step == 0:
            names |= set(self.static_params)
        return frozenset(names)


# Surface fields of the CLAUDE.md list; humidity comes from the dewpoint
# (no 2 m relative humidity in the open data). The gust is ``10fg`` "since the
# previous post-processing" up to +90 h (hourly there, so the last hour only:
# stepRange 23-24 at +24 h), ``10fg3`` from +93 to +144 h (3 h: 93-96 at +96 h),
# then ``10fg`` again over 6 h (144-150 at +150 h); checked 2026-11-30.
IFS_PARAMS = ("2t", "2d", "10u", "10v", "10fg", "msl", "sp", "tp", "sf", "tcc", "lcc")
# Outside the cluster distance (display only): a run lacking one is still used.
IFS_OPTIONAL = ("2d", "10fg", "msl", "sp", "sf")
IFS_01 = OpenDataModel(
    name="ifs",
    grid="0.1",
    resol="0p1",
    stream="oper",
    type="fc",
    params=IFS_PARAMS,
    static_params=("z",),
    optional_at_zero=("tp", "sf", "10fg"),
    optional=IFS_OPTIONAL,
    aliases=(("10fg3", "10fg"), ("10fg6", "10fg")),
)
# Last lead time of the ensemble: +204 h (2026-12-15, Lionel) so that J+7 has
# IFS-ENS beside GFS/GEFS in the clusters, also from the previous day's 12z run
# (in use until the 00z is published); open data goes on to +360 h by 6 h.
IFS_ENS_MAX_LEAD = 204
# IFS ensemble at 0.25°, runs 00z and 12z (Lionel's choice, 2026-11-27): the 50
# perturbed members of ``enfo ef`` (type pf in the index) plus the control
# forecast ``oper fc`` at the same resolution as member 0, which also carries
# the orography. ``enfo`` has no control member and no surface geopotential.
IFS_ENS_CONTROL = OpenDataModel(
    name="ifs-ens",
    grid="0.25",
    resol="0p25",
    stream="oper",
    type="fc",
    params=IFS_PARAMS,
    static_params=("z",),
    optional_at_zero=("tp", "sf", "10fg"),
    optional=IFS_OPTIONAL,
    aliases=(("10fg3", "10fg"), ("10fg6", "10fg")),
    max_lead_hours=IFS_ENS_MAX_LEAD,
    package="control",
)
IFS_ENS_025 = OpenDataModel(
    name="ifs-ens",
    grid="0.25",
    resol="0p25",
    stream="enfo",
    type="ef",
    params=IFS_PARAMS,
    optional_at_zero=("tp", "sf", "10fg"),
    optional=IFS_OPTIONAL,
    aliases=(("10fg3", "10fg"), ("10fg6", "10fg")),
    run_hours=(0, 12),
    max_lead_hours=IFS_ENS_MAX_LEAD,
    # ~33 000 range requests per run; 40 req/s keeps it around 14 min.
    rate_per_second=40.0,
    workers=8,
    members=50,
    package="members",
    extra=(IFS_ENS_CONTROL,),
)
MODELS = {m.name: m for m in (IFS_01, IFS_ENS_025)}


# --------------------------------------------------------------------------- errors


class OpenDataError(RuntimeError):
    pass


class NotPublished(OpenDataError):
    pass


class RetriesExhausted(OpenDataError):
    pass


class BadMessage(OpenDataError):
    """A fetched range is not one whole GRIB message."""


# --------------------------------------------------------------------------- index


@dataclass(frozen=True)
class IndexRecord:
    param: str
    levtype: str
    offset: int
    length: int
    number: int | None = None
    levelist: str | None = None


def parse_index(text: str) -> list[IndexRecord]:
    """Records of a ``.index`` file (one JSON object per line)."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            out.append(
                IndexRecord(
                    param=rec["param"],
                    levtype=rec.get("levtype", ""),
                    offset=int(rec["_offset"]),
                    length=int(rec["_length"]),
                    number=int(rec["number"]) if "number" in rec else None,
                    levelist=rec.get("levelist"),
                )
            )
        except (ValueError, KeyError) as exc:
            raise OpenDataError(f"index line {n}: {exc}") from exc
    return out


def select(records: Sequence[IndexRecord], model: OpenDataModel, step: int) -> list[IndexRecord]:
    """Surface records wanted at ``step``, in file order; error if one is missing.

    For an ensemble every wanted parameter must come with ``model.members``
    distinct member numbers, once each.
    """
    wanted = model.wanted(step)
    chosen = [r for r in records if r.levtype == "sfc" and model.canonical(r.param) in wanted]
    found = {model.canonical(r.param) for r in chosen}
    optional = set(model.optional) | (set(model.optional_at_zero) if step == 0 else set())
    missing = sorted(wanted - found - optional)
    if missing:
        raise OpenDataError(f"+{step}h: index lacks {missing}")
    keys = [(model.canonical(r.param), r.number) for r in chosen]
    dupes = sorted({k[0] for k in keys if keys.count(k) > 1})
    if dupes:
        raise OpenDataError(f"+{step}h: several messages for {dupes}")
    expected = max(model.members, 1)
    short = sorted(p for p in found if sum(k[0] == p for k in keys) != expected)
    if short:
        raise OpenDataError(f"+{step}h: not {expected} member(s) for {short}")
    return sorted(chosen, key=lambda r: r.offset)


def lacking(records: Sequence[IndexRecord], model: OpenDataModel, step: int) -> list[str]:
    """Optional fields absent from the index at ``step`` (``select`` tolerates them)."""
    found = {model.canonical(r.param) for r in records if r.levtype == "sfc"}
    at_zero = set(model.optional_at_zero) if step == 0 else set()
    return sorted(set(model.optional) - at_zero - found)


def step_label(step: int) -> str:
    return f"{step:03d}H"


def check_message(data: bytes, rec: IndexRecord) -> None:
    if len(data) != rec.length:
        raise BadMessage(f"{rec.param}: got {len(data)} bytes, expected {rec.length}")
    if not data.startswith(GRIB_HEAD) or not data.endswith(GRIB_TAIL):
        raise BadMessage(f"{rec.param}: range is not a whole GRIB message")


# --------------------------------------------------------------------------- client


@dataclass
class DownloadReport:
    run: datetime | None = None
    fetched: int = 0  # lead-time files
    skipped: int = 0
    messages: int = 0
    bytes_fetched: int = 0
    http_calls: int = 0
    throttled: int = 0
    failed: list[tuple[int, str]] = field(default_factory=list)
    complete: bool = False
    # Optional fields missing from the source, with the lead times concerned.
    lacking: dict[str, list[int]] = field(default_factory=dict)
    # Newer runs that could not be staged before this one (fallback).
    newer_failed: list[datetime] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


class OpenDataClient:
    """Range-request client with shared pacing, retries and a fallback source.

    The sources are tried in order for each lead-time file: a file that cannot
    be fetched from the first one (not published there, or still failing after
    the retries) is fetched from the next one.
    """

    def __init__(
        self,
        model: OpenDataModel,
        http: httpx.Client,
        *,
        sources: Sequence[str] = DEFAULT_SOURCES,
        limiter: RateLimiter | None = None,
        retry: RetryPolicy | None = None,
        workers: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
    ) -> None:
        known = self.known_sources(model)
        unknown = [s for s in sources if s not in known and not s.startswith("https://")]
        if unknown or not sources:
            raise ValueError(f"unknown sources {unknown}; known: {sorted(known)}")
        self.model = model
        self.http = http
        self.sources = [known.get(s, s).rstrip("/") for s in sources]
        self.down: set[str] = set()  # sources dropped after persistent throttling
        self._own_limiter = limiter is None
        self.limiter = limiter or RateLimiter(model.rate_per_second)
        self.retry = retry or RetryPolicy(max_attempts=6, base_delay=1.0, max_delay=60.0)
        self.workers = workers or model.workers
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._timeout = timeout
        self._lock = threading.Lock()
        self.http_calls = 0
        self.throttled = 0
        self.lacking: dict[str, list[int]] = {}

    @staticmethod
    def known_sources(model: OpenDataModel) -> dict[str, str]:
        """Source names accepted by ``sources``, with their base URL."""
        return SOURCES

    # ----------------------------------------------------------------- low level

    def _get(self, url: str, headers: dict[str, str] | None = None, what: str = "") -> bytes:
        what = what or url
        last = "no attempt"
        for attempt in range(self.retry.max_attempts):
            self.limiter.acquire()
            with self._lock:
                self.http_calls += 1
            try:
                resp = self.http.get(url, headers=headers, timeout=self._timeout)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
                self._sleep(self.retry.backoff(attempt, self._rng))
                continue
            status = resp.status_code
            if status in (200, 206):
                if headers and "Range" in headers and status != 206:
                    raise OpenDataError(f"{what}: Range ignored by the server")
                return resp.content
            if status in (429, 503):
                # S3 "SlowDown" is a 503: slow every worker down, not just this one.
                with self._lock:
                    self.throttled += 1
                rate = self.limiter.slow_down(0.7, min_rate=1.0)
                wait = max(2.0, self.retry.backoff(attempt, self._rng))
                logger.warning("%d on %s, pausing %.1fs, rate now %.1f/s", status, what, wait, rate)
                self.limiter.pause(wait)
                last = f"HTTP {status}"
                continue
            if status in (500, 502, 504):
                last = f"HTTP {status}"
                self._sleep(self.retry.backoff(attempt, self._rng))
                continue
            if status in (403, 404):
                # S3 answers 403 for a missing key when listing is not allowed.
                raise NotPublished(f"{what}: HTTP {status}")
            raise OpenDataError(f"{what}: HTTP {status} {resp.text[:200]!r}")
        raise RetriesExhausted(f"{what}: {self.retry.max_attempts} attempts, last: {last}")

    def active_sources(self) -> list[str]:
        active = [b for b in self.sources if b not in self.down]
        if not active:
            raise OpenDataError(f"every source is throttled or failing: {', '.join(self.sources)}")
        return active

    def _drop(self, base: str, exc: Exception) -> None:
        """Stop using a source that is still throttled after the retries."""
        self.down.add(base)
        logger.warning("%s: %s; source dropped for this run", base, exc)
        if self._own_limiter:
            # The pace was lowered for the throttling source, not for the next one.
            self.limiter = RateLimiter(self.model.rate_per_second)

    # ----------------------------------------------------------------- run discovery

    def is_published(self, run: datetime) -> bool:
        """True if the index of the run's last lead time exists on a source.

        The first source that answers decides, 404 included: the mirrors get the
        files within minutes of each other, and asking a throttled AWS about a
        run Google does not have yet cost ~25 s of 503 at every timer tick
        (2026-11-30). A source that keeps failing is dropped for the rest of the
        run and the next one asked.
        """
        last = self.model.steps(run)[-1]
        for base in self.active_sources():
            url = self.model.index_url(base, run, last)
            try:
                self._get(url, what=f"{format_run(run)} +{last}h index")
                return True
            except NotPublished:
                logger.info("%s: %s not published", base, format_run(run))
                return False
            except RetriesExhausted as exc:
                self._drop(base, exc)
            except OpenDataError as exc:
                logger.warning("%s", exc)
        return False

    def latest_published_run(
        self, now: datetime | None = None, max_candidates: int = 4
    ) -> datetime | None:
        for run in candidate_runs(self.model, now or datetime.now(UTC), max_candidates):
            if self.is_published(run):
                return run
        return None

    # ----------------------------------------------------------------- download

    def fetch_step(
        self, run: datetime, step: int, dest: Path, part: OpenDataModel | None = None
    ) -> tuple[int, int]:
        """Stage the wanted messages of one lead time of ``part`` (default: the model).

        Returns (messages, bytes).
        """
        part = part or self.model
        errors = []
        for base in self.active_sources():
            try:
                return self._fetch_step_from(base, run, step, dest, part)
            except RetriesExhausted as exc:
                errors.append(str(exc))
                self._drop(base, exc)
            except OpenDataError as exc:
                errors.append(str(exc))
                logger.warning("%s", exc)
        raise OpenDataError(" ; ".join(errors) or "no source left")

    def _fetch_step_from(
        self, base: str, run: datetime, step: int, dest: Path, part: OpenDataModel
    ) -> tuple[int, int]:
        url = part.file_url(base, run, step)
        tag = f"{format_run(run)} {part.stream} +{step}h"
        index = self._get(part.index_url(base, run, step), what=f"{tag} index")
        parsed = parse_index(index.decode())
        records = select(parsed, part, step)
        for name in lacking(parsed, part, step):
            # Once per field and run at warning level: a field usually lacks everywhere.
            log = logger.debug if name in self.lacking else logger.warning
            log("%s: %s absent from the index, staged without it", tag, name)
            self.lacking.setdefault(name, []).append(step)

        def fetch(rec: IndexRecord) -> bytes:
            rng = f"bytes={rec.offset}-{rec.offset + rec.length - 1}"
            for _ in range(2):
                data = self._get(url, {"Range": rng}, what=f"{tag} {rec.param}")
                try:
                    check_message(data, rec)
                    return data
                except BadMessage as exc:
                    logger.warning("%s %s, refetching", tag, exc)
            raise BadMessage(f"{tag} {rec.param}: bad message twice")

        with ThreadPoolExecutor(self.workers) as pool:
            parts = list(pool.map(fetch, records))
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"".join(parts)
        _atomic_write(dest, data)
        return len(parts), len(data)

    def download_run(self, run: datetime, root: Path) -> DownloadReport:
        """Stage every lead time of ``run`` not yet staged; write the manifest when all are.

        Safe to rerun: staged lead times are skipped.
        """
        stage = RunStage(Path(root), run)
        report = DownloadReport(run=run)
        calls0, throttled0 = self.http_calls, self.throttled
        self.lacking = {}
        steps = self.model.steps(run)
        parts = (self.model, *self.model.extra)
        jobs = []
        for step in steps:
            for part in parts:
                dest = stage.path / part.package / f"{step_label(step)}.grib2"
                if dest.exists():
                    report.skipped += 1
                else:
                    jobs.append((step, part, dest))
        lock = threading.Lock()

        def run_job(job: tuple[int, OpenDataModel, Path]) -> None:
            step, part, dest = job
            try:
                n, size = self.fetch_step(run, step, dest, part)
            except OpenDataError as exc:
                with lock:
                    report.failed.append((step, str(exc)))
                logger.error("%s +%dh %s: %s", format_run(run), step, part.package, exc)
                return
            with lock:
                report.fetched += 1
                report.messages += n
                report.bytes_fetched += size

        try:
            # Files in parallel too when a model has many small ones (one per
            # ensemble member: GEFS); one at a time otherwise.
            file_workers = getattr(self.model, "file_workers", 1)
            if file_workers > 1:
                with ThreadPoolExecutor(file_workers) as pool:
                    list(pool.map(run_job, jobs))
            else:
                for job in jobs:
                    run_job(job)
        finally:
            report.http_calls = self.http_calls - calls0
            report.throttled = self.throttled - throttled0
            report.lacking = {k: sorted(set(v)) for k, v in self.lacking.items()}
        if not report.failed:
            write_manifest(stage, self.model, steps)
            report.complete = True
        return report

    def fetch_latest(
        self, root: Path, now: datetime | None = None, max_candidates: int = 4
    ) -> DownloadReport:
        """Stage the latest fully published run (no-op if already complete).

        When it cannot be staged, the previous published runs are tried, newest
        first, down to the first one already complete: a broken run no longer
        blocks ingestion until the next one is published (2026-11-30 18z,
        without ``sf``, left IFS without a new run, and once it was published
        the 12z was never tried again). The report is the one of the run staged
        in the end, with ``newer_failed`` naming the runs that failed before
        it; or, if none could be staged, the report of the newest attempt.
        """
        root = Path(root)
        newest: DownloadReport | None = None
        failed: list[datetime] = []
        for run in candidate_runs(self.model, now or datetime.now(UTC), max_candidates):
            if not self.is_published(run):
                continue
            stage = RunStage(root, run)
            if stage.is_complete():
                logger.info("%s %s already staged", self.model.name, format_run(run))
                files = len(self.model.steps(run)) * (1 + len(self.model.extra))
                report = DownloadReport(run=run, skipped=files, complete=True)
            else:
                report = self.download_run(run, root)
            if report.complete:
                report.newer_failed = failed
                return report
            newest = newest or report
            failed.append(run)
            logger.warning(
                "%s %s incomplete (%d lead times failed), trying the previous run",
                self.model.name,
                format_run(run),
                len(report.failed),
            )
        if newest is None:
            logger.info("%s: no published run among the last %d", self.model.name, max_candidates)
            return DownloadReport()
        return newest


def candidate_runs(model: OpenDataModel, now: datetime, count: int) -> list[datetime]:
    """The ``count`` most recent nominal runs at or before ``now``, newest first."""
    t = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out: list[datetime] = []
    while len(out) < count:
        if t.hour in model.run_hours:
            out.append(t)
        t -= timedelta(hours=1)
    return out


def write_manifest(stage: RunStage, model: OpenDataModel, steps: Sequence[int]) -> None:
    """Manifest in the API Paquets format read by ``mf_paquets_zarr.convert_run``."""
    manifest = {
        "model": model.name,
        "grid": model.grid,
        "run": format_run(stage.run),
        "packages": {
            part.package: [step_label(s) for s in steps] for part in (model, *model.extra)
        },
        "source": model.source_label,
        "completed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_write(stage.path / MANIFEST, json.dumps(manifest, indent=2).encode())


def estimate(model: OpenDataModel, run: datetime) -> str:
    steps = model.steps(run)
    parts = (model, *model.extra)
    messages = sum(
        len(steps) * len(p.params) * max(p.members, 1) + len(p.static_params) for p in parts
    )
    requests = messages + len(steps) * len(parts)
    return (
        f"{len(steps)} lead times (+{steps[0]}..+{steps[-1]} h), about {messages} messages, "
        f"{requests} requests with the indexes"
    )


def env_sources(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """``ECMWF_SOURCES`` (comma-separated names or URLs), default ecmwf, google, aws."""
    env = os.environ if env is None else env
    raw = env.get("ECMWF_SOURCES", "")
    names = tuple(s.strip() for s in raw.split(",") if s.strip())
    return names or DEFAULT_SOURCES
