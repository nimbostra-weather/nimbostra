"""Download client for DWD open data ICON-D2 (native grid, "v1" feed), staged per parameter.

Facts this module relies on (reformatters issue #1007, open-meteo PR #2160, and
probes run on the production server on 2026-12-05, see docs/ingestion-icon-d2.md):
- ``https://opendata.dwd.de/weather/nwp/v1/m/<model>/p/<PARAM>/r/<YYYY-MM-DD>T<HH>%3A00/s/PT<HHH>H00M.grib2``
  for ICON-D2, with an extra ``e/<NN>/`` member directory before ``s/`` for
  ICON-D2-EPS (members 01..20); no key, no published quota, plain GRIB2
  (no bz2), one message per file, CCSDS packing;
- since 2026-12-01 ICON-D2 is only published on its native triangular grid
  (grid 47, R19B07, 542 040 cells, ~2.2 km, ``uuidOfHGrid``
  c6b12daa91ad64045b26c1b6452a2a20); cell centres are the ``CLAT``/``CLON``
  parameters (lead time 0) and the orography is ``HSURF``;
- 8 runs a day (00, 03, ..., 21 UTC), every one to +48 h, hourly files
  (precipitation also every 15 min: only the hourly files are fetched); a run
  is published over ~1 h starting ~+45 min, and kept ~24 h;
- licence CC BY 4.0, attribution "Quelle: Deutscher Wetterdienst".

A run is staged under ``<root>/<run tag>/<PARAM>/<HHH>H.grib2`` (one GRIB
message per file) with an atomically written ``manifest.json`` listing the
files per parameter, once all of them are there. ``ingest.icon_zarr`` converts
it. Directory listings are not used: file names are fully predictable.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ingest.meteofrance_paquets import GRIB_HEAD, GRIB_TAIL, MANIFEST, RunStage, format_run
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy, _atomic_write

logger = logging.getLogger(__name__)

BASE_URL = "https://opendata.dwd.de/weather/nwp/v1/m"
DEFAULT_TIMEOUT = httpx.Timeout(30.0, read=120.0)
# Parameters read at lead time 0 only.
GRID_PARAMS = ("CLAT", "CLON")


@dataclass(frozen=True)
class IconModel:
    """One ICON product of the v1 feed: which parameters, which runs, which lead times."""

    name: str  # our model name (store directory, API)
    path: str  # model segment of the DWD URL
    grid: str
    params: tuple[str, ...]
    # Accumulations and maxima: nothing at lead time 0, not fetched there.
    no_step_zero: tuple[str, ...] = ()
    # Read at lead time 0 only: cell coordinates and orography.
    static_params: tuple[str, ...] = (*GRID_PARAMS, "HSURF")
    run_hours: tuple[int, ...] = tuple(range(0, 24, 3))
    max_lead_hours: int = 48
    # Most recent runs considered by ``fetch_latest``.
    candidates: int = 4
    rate_per_second: float = 10.0
    workers: int = 4

    def steps(self) -> list[int]:
        return list(range(self.max_lead_hours + 1))

    def files(self) -> list[tuple[str, int]]:
        """Every (parameter, lead time) of a run, statics first."""
        out = [(p, 0) for p in self.static_params]
        for p in self.params:
            out += [(p, s) for s in self.steps() if not (s == 0 and p in self.no_step_zero)]
        return out

    def file_url(self, base: str, run: datetime, param: str, step: int) -> str:
        return f"{base}/{self.path}/p/{param}/r/{run:%Y-%m-%dT%H}%3A00/s/PT{step:03d}H00M.grib2"


# Surface fields for the point reader and the clusters (CLAUDE.md list), names
# from the parameter list of the v1 feed (probe of 2026-12-05). ``TOT_PREC`` is
# the total precipitation (all phases) accumulated since the run start,
# ``SNOW_GSP`` + ``SNOW_CON`` its snow part; ``VMAX_10M`` the maximum 10 m wind
# over the past hour.
ICON_D2_PARAMS = (
    "T_2M",
    "RELHUM_2M",
    "U_10M",
    "V_10M",
    "VMAX_10M",
    "TOT_PREC",
    "SNOW_GSP",
    "SNOW_CON",
    "CLCL",
    "CLCM",
    "CLCH",
    "CLCT",
    "PMSL",
    "PS",
    "CAPE_ML",
)
ICON_D2 = IconModel(
    name="icon-d2",
    path="icon-d2",
    grid="ICON-D2 R19B07 (grid 47, native triangles)",
    params=ICON_D2_PARAMS,
    no_step_zero=("VMAX_10M", "TOT_PREC", "SNOW_GSP", "SNOW_CON"),
)
MODELS = {m.name: m for m in (ICON_D2,)}


# --------------------------------------------------------------------------- errors


class IconError(RuntimeError):
    pass


class NotPublished(IconError):
    pass


class RetriesExhausted(IconError):
    pass


def step_label(step: int) -> str:
    return f"{step:03d}H"


def check_message(data: bytes, what: str) -> None:
    if not data.startswith(GRIB_HEAD) or not data.endswith(GRIB_TAIL):
        raise IconError(f"{what}: not a whole GRIB message ({len(data)} bytes)")


# --------------------------------------------------------------------------- client


@dataclass
class DownloadReport:
    run: datetime | None = None
    fetched: int = 0
    skipped: int = 0
    bytes_fetched: int = 0
    http_calls: int = 0
    throttled: int = 0
    failed: list[tuple[str, int, str]] = field(default_factory=list)
    complete: bool = False
    newer_failed: list[datetime] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


class IconClient:
    """Paced, retried downloads of whole files from opendata.dwd.de."""

    def __init__(
        self,
        model: IconModel,
        http: httpx.Client,
        *,
        base: str = BASE_URL,
        limiter: RateLimiter | None = None,
        retry: RetryPolicy | None = None,
        workers: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
    ) -> None:
        self.model = model
        self.http = http
        self.base = base.rstrip("/")
        self.limiter = limiter or RateLimiter(model.rate_per_second)
        self.retry = retry or RetryPolicy(max_attempts=6, base_delay=1.0, max_delay=60.0)
        self.workers = workers or model.workers
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._timeout = timeout
        self._lock = threading.Lock()
        self.http_calls = 0
        self.throttled = 0

    def _request(self, method: str, url: str, what: str) -> httpx.Response:
        last = "no attempt"
        for attempt in range(self.retry.max_attempts):
            self.limiter.acquire()
            with self._lock:
                self.http_calls += 1
            try:
                resp = self.http.request(method, url, timeout=self._timeout)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
                self._sleep(self.retry.backoff(attempt, self._rng))
                continue
            status = resp.status_code
            if status == 200:
                return resp
            if status in (429, 503):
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
                raise NotPublished(f"{what}: HTTP {status}")
            raise IconError(f"{what}: HTTP {status}")
        raise RetriesExhausted(f"{what}: {self.retry.max_attempts} attempts, last: {last}")

    # ----------------------------------------------------------------- run discovery

    def is_published(self, run: datetime) -> bool:
        """True when the last lead time of every parameter is on the server.

        Files of a run appear lead time by lead time over about an hour: the
        last lead time of each parameter (one HEAD each) tells a complete run.
        """
        last = self.model.steps()[-1]
        for param in self.model.params:
            url = self.model.file_url(self.base, run, param, last)
            try:
                self._request("HEAD", url, f"{format_run(run)} {param} +{last}h")
            except NotPublished:
                logger.info(
                    "%s %s: %s +%dh not published yet",
                    self.model.name,
                    format_run(run),
                    param,
                    last,
                )
                return False
        return True

    def latest_published_run(self, now: datetime | None = None) -> datetime | None:
        for run in candidate_runs(self.model, now or datetime.now(UTC)):
            if self.is_published(run):
                return run
        return None

    # ----------------------------------------------------------------- download

    def fetch_file(self, run: datetime, param: str, step: int, dest: Path) -> int:
        what = f"{format_run(run)} {param} +{step}h"
        data = self._request("GET", self.model.file_url(self.base, run, param, step), what).content
        check_message(data, what)
        _atomic_write(dest, data)
        return len(data)

    def download_run(self, run: datetime, root: Path) -> DownloadReport:
        """Stage every file of ``run`` not yet staged; write the manifest when all are.

        Safe to rerun: staged files are skipped.
        """
        stage = RunStage(Path(root), run)
        report = DownloadReport(run=run)
        calls0, throttled0 = self.http_calls, self.throttled
        todo = []
        for param, step in self.model.files():
            dest = stage.path / param / f"{step_label(step)}.grib2"
            if dest.exists():
                report.skipped += 1
            else:
                todo.append((param, step, dest))

        def one(item: tuple[str, int, Path]) -> tuple[str, int, int | str]:
            param, step, dest = item
            try:
                return param, step, self.fetch_file(run, param, step, dest)
            except IconError as exc:
                return param, step, str(exc)

        try:
            with ThreadPoolExecutor(self.workers) as pool:
                for param, step, result in pool.map(one, todo):
                    if isinstance(result, str):
                        report.failed.append((param, step, result))
                        logger.error("%s", result)
                    else:
                        report.fetched += 1
                        report.bytes_fetched += result
        finally:
            report.http_calls = self.http_calls - calls0
            report.throttled = self.throttled - throttled0
        if not report.failed:
            write_manifest(stage, self.model)
            report.complete = True
        return report

    def fetch_latest(self, root: Path, now: datetime | None = None) -> DownloadReport:
        """Stage the latest fully published run (no-op if already complete).

        As for ECMWF: when it cannot be staged, older published runs are tried,
        newest first, down to the first one already complete.
        """
        root = Path(root)
        newest: DownloadReport | None = None
        failed: list[datetime] = []
        for run in candidate_runs(self.model, now or datetime.now(UTC)):
            stage = RunStage(root, run)
            if stage.is_complete():
                logger.info("%s %s already staged", self.model.name, format_run(run))
                return DownloadReport(
                    run=run, skipped=len(self.model.files()), complete=True, newer_failed=failed
                )
            if not self.is_published(run):
                continue
            report = self.download_run(run, root)
            if report.complete:
                report.newer_failed = failed
                return report
            newest = newest or report
            failed.append(run)
            logger.warning(
                "%s %s incomplete (%d files failed), trying the previous run",
                self.model.name,
                format_run(run),
                len(report.failed),
            )
        if newest is None:
            logger.info(
                "%s: no published run among the last %d", self.model.name, self.model.candidates
            )
            return DownloadReport()
        return newest


def candidate_runs(model: IconModel, now: datetime) -> list[datetime]:
    """The ``model.candidates`` most recent nominal runs at or before ``now``, newest first."""
    t = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out: list[datetime] = []
    while len(out) < model.candidates:
        if t.hour in model.run_hours:
            out.append(t)
        t -= timedelta(hours=1)
    return out


def write_manifest(stage: RunStage, model: IconModel) -> None:
    packages: dict[str, list[str]] = {}
    for param, step in model.files():
        packages.setdefault(param, []).append(step_label(step))
    manifest = {
        "model": model.name,
        "grid": model.grid,
        "run": format_run(stage.run),
        "packages": packages,
        "source": "DWD open data (opendata.dwd.de, v1 feed)",
        "completed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_write(stage.path / MANIFEST, json.dumps(manifest, indent=2).encode())


def estimate(model: IconModel) -> str:
    files = model.files()
    steps = model.steps()
    return (
        f"{len(steps)} lead times (+{steps[0]}..+{steps[-1]} h), {len(model.params)} parameters, "
        f"{len(files)} files (~{len(files) * 0.6:.0f} MB at ~0.6 MB a file)"
    )
