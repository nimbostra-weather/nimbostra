"""Partial download of the PEARP (ARPEGE ensemble) EURAT01 files over HTTP ``Range``.

Facts this module relies on (Météo-France data.gouv dataset "PE Arpege
EURAT01", checked 2026-11-27, and measurements by Lionel on 2026-11-30/12-01):
- public bucket, no key, no announced quota:
  ``https://meteofrance-pe.s3.rbx.io.cloud.ovh.net/prod/data/arpege/eurat01/{YYYYMMDDHHMM}/``
  ``arpege_eurat01_{YYYYMMDDHHMM}_{H:02d}:00.grib``, one file per lead time
  (0 to 102 h), S3 ``ListObjectsV2`` allowed, ``Accept-Ranges: bytes``;
- runs kept ~2.5 days (29/11 06z to 01/12 06z listed on 2026-12-01): a run
  not staged within that window is lost;
- 35 members (control 0 and 34 perturbed) in contiguous blocks of ~134
  messages, in an order that differs between members; no index file;
- grid 741 x 521 (0.1°, 20-72 N, 32 W-42 E); a full file is ~1.5 GB (+0 h:
  0.96 GB; after +48 h the hours between 3-hourly ones hold only ~35 MB);
- the 16 wanted fields are ~10 % of a file (~160 MB); a sequential header
  walk took 23 ms per request (median) from the server.

So each file is walked message by message (one small Range request per
message, ``grib2_header`` identifies it), then the wanted messages are fetched
in merged byte spans. Files are processed in parallel, each walk is sequential.
Lead times: hourly to +48 h, then 3-hourly to +102 h (Lionel, 2026-12-01).

A run is staged as ``<root>/<run tag>/EURAT01/<HHH>H.grib2`` (only the wanted
messages) plus a ``manifest.json`` in the API Paquets format, so
``ingest.mf_paquets_zarr`` can convert it.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ingest.grib2_header import HEAD_BYTES, Header, NeedMore, NotGrib2, parse_header
from ingest.meteofrance_paquets import GRIB_HEAD, GRIB_TAIL, MANIFEST, RunStage, format_run
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy, _atomic_write

logger = logging.getLogger(__name__)

BUCKET_URL = "https://meteofrance-pe.s3.rbx.io.cloud.ovh.net"
PREFIX = "prod/data/arpege/eurat01/"
PACKAGE = "EURAT01"
MEMBERS = 35
RUN_HOURS = (0, 12)  # Lionel, 2026-12-01: 2 runs a day for now
# Spans of wanted messages closer than this are fetched in one request.
GAP_MERGE = 256 * 1024
DEFAULT_TIMEOUT = httpx.Timeout(30.0, read=120.0)
_S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
_RUN_RE = re.compile(r"/(\d{12})/$")  # ``prod/data/arpege/eurat01/202612010600/``


def lead_times(hourly_until: int = 48, last: int = 102, step: int = 3) -> list[int]:
    """Hourly to ``hourly_until``, then every ``step`` hours to ``last``."""
    return list(range(hourly_until + 1)) + list(range(hourly_until + step, last + 1, step))


LEAD_TIMES = lead_times()


def run_key(run: datetime) -> str:
    return run.astimezone(UTC).strftime("%Y%m%d%H%M")


def file_name(run: datetime, lead: int) -> str:
    return f"arpege_eurat01_{run_key(run)}_{lead:02d}:00.grib"


def file_url(run: datetime, lead: int, base: str = BUCKET_URL) -> str:
    return f"{base}/{PREFIX}{run_key(run)}/{file_name(run, lead)}"


def step_label(lead: int) -> str:
    return f"{lead:03d}H"


def previous_lead(lead: int, leads: Sequence[int] = LEAD_TIMES) -> int:
    i = list(leads).index(lead)
    return leads[i - 1] if i else 0


# --------------------------------------------------------------------------- wanted fields


@dataclass(frozen=True)
class FieldSpec:
    """A wanted product, recognised from its GRIB2 header.

    ``base`` is ``discipline.category.number/surface/level`` (see
    ``Header.signature``, a missing level reads 0). ``stat`` is the statistical
    processing (1 accumulation, 2 maximum), ``span`` how its time range must
    relate to the lead time: ``"run"`` from the run start, ``"step"`` since the
    previous staged lead time.
    """

    name: str
    base: str
    stat: int | None = None
    span: str | None = None

    def matches(self, h: Header, lead: int, prev: int) -> bool:
        if base_signature(h) != self.base or h.stat != self.stat:
            return False
        if self.span == "run":
            return h.start_hours == 0 and h.end_hours == lead
        if self.span == "step":
            return h.start_hours == prev and h.end_hours == lead
        return True


def base_signature(h: Header) -> str:
    level = 0 if h.level is None else h.level
    return f"{h.discipline}.{h.category}.{h.number}/{h.surface}/{level:g}"


# WMO GRIB2 codes. To check on a real file with ``pearp_fetch calibrate``: the
# cloud covers (lcc, mcc, hcc) and the instantaneous CAPE are Météo-France
# local codes and may differ.
PEARP_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("2t", "0.0.0/103/2"),
    FieldSpec("2r", "0.1.1/103/2"),
    FieldSpec("10u", "0.2.2/103/10"),
    FieldSpec("10v", "0.2.3/103/10"),
    FieldSpec("max_10efg", "0.2.23/103/10", stat=2, span="step"),
    FieldSpec("max_10nfg", "0.2.24/103/10", stat=2, span="step"),
    FieldSpec("crr", "0.1.76/1/0", stat=1, span="run"),
    FieldSpec("lsrr", "0.1.77/1/0", stat=1, span="run"),
    FieldSpec("csfwe", "0.1.55/1/0", stat=1, span="run"),
    FieldSpec("lsfwe", "0.1.56/1/0", stat=1, span="run"),
    FieldSpec("lcc", "0.6.3/1/0"),
    FieldSpec("mcc", "0.6.4/1/0"),
    FieldSpec("hcc", "0.6.5/1/0"),
    FieldSpec("sp", "0.3.0/1/0"),
    FieldSpec("prmsl", "0.3.1/101/0"),
    FieldSpec("CAPE_INS", "0.7.6/1/0"),
)
# Accumulations and maxima do not exist at lead time 0.
NOT_AT_ZERO = frozenset(f.name for f in PEARP_FIELDS if f.stat is not None)


def match_field(
    h: Header, lead: int, prev: int, fields: Iterable[FieldSpec] = PEARP_FIELDS
) -> FieldSpec | None:
    for f in fields:
        if f.matches(h, lead, prev):
            return f
    return None


def expected_fields(lead: int, fields: Sequence[FieldSpec] = PEARP_FIELDS) -> set[str]:
    return {f.name for f in fields if not (lead == 0 and f.name in NOT_AT_ZERO)}


def merge_spans(headers: Sequence[Header], gap: int = GAP_MERGE) -> list[tuple[int, int]]:
    """Byte spans ``[start, end)`` covering the headers, merging close neighbours."""
    spans: list[list[int]] = []
    for h in sorted(headers, key=lambda x: x.offset):
        if spans and h.offset - spans[-1][1] <= gap:
            spans[-1][1] = max(spans[-1][1], h.end)
        else:
            spans.append([h.offset, h.end])
    return [(a, b) for a, b in spans]


# --------------------------------------------------------------------------- errors


class PearpError(RuntimeError):
    pass


class NotPublished(PearpError):
    pass


class RetriesExhausted(PearpError):
    pass


class IncompleteFile(PearpError):
    """A wanted field or member is missing from a lead-time file."""


# --------------------------------------------------------------------------- client


@dataclass
class FileReport:
    lead: int
    messages: int = 0
    wanted: int = 0
    bytes_fetched: int = 0
    requests: int = 0
    seconds: float = 0.0


@dataclass
class DownloadReport:
    run: datetime | None = None
    files: list[FileReport] = field(default_factory=list)
    skipped: int = 0
    failed: list[tuple[int, str]] = field(default_factory=list)
    http_calls: int = 0
    throttled: int = 0
    complete: bool = False

    @property
    def ok(self) -> bool:
        return self.complete and not self.failed

    @property
    def bytes_fetched(self) -> int:
        return sum(f.bytes_fetched for f in self.files)


class PearpClient:
    """Header walk and span download for one run, paced and retried."""

    def __init__(
        self,
        http: httpx.Client,
        *,
        base: str = BUCKET_URL,
        leads: Sequence[int] = LEAD_TIMES,
        fields: Sequence[FieldSpec] = PEARP_FIELDS,
        members: int = MEMBERS,
        limiter: RateLimiter | None = None,
        retry: RetryPolicy | None = None,
        workers: int = 12,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        progress_seconds: float = 60.0,
    ) -> None:
        self.http = http
        self.base = base.rstrip("/")
        self.leads = list(leads)
        self.fields = tuple(fields)
        self.members = members
        # 12 walks at ~40 req/s each would be ~480 req/s: keep a global cap.
        self.limiter = limiter or RateLimiter(250.0)
        self.retry = retry or RetryPolicy(max_attempts=6, base_delay=1.0, max_delay=60.0)
        self.workers = workers
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._timeout = timeout
        self._lock = threading.Lock()
        self.http_calls = 0
        self.throttled = 0
        self.bytes_read = 0
        # A progress line every ``progress_seconds`` during ``download_run``.
        self.progress_seconds = progress_seconds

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
                    raise PearpError(f"{what}: Range ignored by the server")
                with self._lock:
                    self.bytes_read += len(resp.content)
                return resp.content
            if status in (429, 503):
                with self._lock:
                    self.throttled += 1
                rate = self.limiter.slow_down(0.7, min_rate=5.0)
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
            if status == 416:
                raise PearpError(f"{what}: range outside the file (HTTP 416)")
            raise PearpError(f"{what}: HTTP {status} {resp.text[:200]!r}")
        raise RetriesExhausted(f"{what}: {self.retry.max_attempts} attempts, last: {last}")

    def _range(self, url: str, start: int, end: int, what: str) -> bytes:
        """Bytes ``[start, end)``; the server may return fewer at the end of the file."""
        return self._get(url, {"Range": f"bytes={start}-{end - 1}"}, what)

    # ----------------------------------------------------------------- listing

    def list_runs(self) -> list[datetime]:
        """Runs present in the bucket, oldest first."""
        runs: list[datetime] = []
        token = None
        while True:
            params = {"list-type": "2", "prefix": PREFIX, "delimiter": "/"}
            if token:
                params["continuation-token"] = token
            root = ET.fromstring(self._get(f"{self.base}/?{_query(params)}", what="run list"))
            for p in root.iter(f"{_S3_NS}Prefix"):
                m = _RUN_RE.search(p.text or "")
                if m:
                    runs.append(datetime.strptime(m.group(1), "%Y%m%d%H%M").replace(tzinfo=UTC))
            token = _text(root, "NextContinuationToken")
            if not token:
                break
        return sorted(set(runs))

    def list_files(self, run: datetime) -> dict[str, int]:
        """File name -> size for one run."""
        out: dict[str, int] = {}
        token = None
        while True:
            params = {"list-type": "2", "prefix": f"{PREFIX}{run_key(run)}/"}
            if token:
                params["continuation-token"] = token
            root = ET.fromstring(
                self._get(f"{self.base}/?{_query(params)}", what=f"{format_run(run)} files")
            )
            for c in root.iter(f"{_S3_NS}Contents"):
                key = _text(c, "Key") or ""
                out[key.rsplit("/", 1)[-1]] = int(_text(c, "Size") or 0)
            token = _text(root, "NextContinuationToken")
            if not token:
                break
        return out

    def is_published(self, run: datetime) -> bool:
        """All wanted lead-time files of ``run`` are listed (S3 objects appear whole)."""
        names = self.list_files(run)
        return all(file_name(run, lead) in names for lead in self.leads)

    # ----------------------------------------------------------------- one file

    def walk(self, run: datetime, lead: int, size: int) -> list[Header]:
        """Headers of every message of one lead-time file (``size`` bytes, from the listing).

        One Range request per message, necessarily sequential: the offset of a
        message is known only once the previous header is read.
        """
        url = file_url(run, lead, self.base)
        what = f"{format_run(run)} +{lead}h"
        headers: list[Header] = []
        offset = 0
        while offset < size:
            end = min(size, offset + HEAD_BYTES)
            head = self._range(url, offset, end, f"{what} @{offset}")
            try:
                h = parse_header(head, offset)
            except NeedMore as exc:
                h = parse_header(self._range(url, offset, offset + exc.size, what), offset)
            except NotGrib2 as exc:
                raise PearpError(f"{what} @{offset}: {exc}") from exc
            if h.end > size:
                raise PearpError(f"{what} @{offset}: message runs past the end of the file")
            headers.append(h)
            offset = h.end
        return headers

    def select(self, run: datetime, lead: int, headers: Sequence[Header]) -> list[Header]:
        """Wanted messages of one file; checks every field is there for every member."""
        prev = previous_lead(lead, self.leads)
        chosen: dict[tuple[str, int], Header] = {}
        for h in headers:
            f = match_field(h, lead, prev, self.fields)
            if f is None:
                continue
            if h.reference_time != run:
                raise PearpError(f"+{lead}h: message of run {h.reference_time}, not {run}")
            member = h.member if h.member is not None else 0
            chosen[(f.name, member)] = h
        wanted = expected_fields(lead, self.fields)
        missing = sorted(
            (name, m) for name in wanted for m in range(self.members) if (name, m) not in chosen
        )
        if missing:
            names = sorted({n for n, _ in missing})
            raise IncompleteFile(
                f"{format_run(run)} +{lead}h: {len(missing)} fields missing ({', '.join(names)})"
            )
        return sorted(chosen.values(), key=lambda h: h.offset)

    def fetch_file(self, run: datetime, lead: int, stage: RunStage, size: int) -> FileReport:
        t0 = time.perf_counter()
        calls0 = self.http_calls
        url = file_url(run, lead, self.base)
        what = f"{format_run(run)} +{lead}h"
        headers = self.walk(run, lead, size)
        chosen = self.select(run, lead, headers)
        dest = stage.path / PACKAGE / f"{step_label(lead)}.grib2"
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        fetched = 0
        with open(part, "wb") as out:
            for start, end in merge_spans(chosen):
                data = self._range(url, start, end, f"{what} [{start}-{end})")
                if len(data) != end - start:
                    raise PearpError(f"{what}: span {start}-{end} returned {len(data)} bytes")
                fetched += len(data)
                for h in chosen:
                    if start <= h.offset and h.end <= end:
                        msg = data[h.offset - start : h.end - start]
                        if msg[:4] != GRIB_HEAD or msg[-4:] != GRIB_TAIL:
                            raise PearpError(f"{what} @{h.offset}: message is not whole")
                        out.write(msg)
            out.flush()
            os.fsync(out.fileno())
        os.replace(part, dest)
        return FileReport(
            lead,
            messages=len(headers),
            wanted=len(chosen),
            bytes_fetched=fetched,
            requests=self.http_calls - calls0,
            seconds=time.perf_counter() - t0,
        )

    # ----------------------------------------------------------------- one run

    def _log_progress(
        self,
        run: datetime,
        report: DownloadReport,
        total: int,
        calls0: int,
        bytes0: int,
        t0: float,
    ) -> None:
        """One line instead of one log line per HTTP request (httpx is kept at WARNING)."""
        elapsed = max(time.perf_counter() - t0, 1e-9)
        calls = self.http_calls - calls0
        logger.info(
            "pearp %s: %d/%d files done, %d failed, %.2f GB read, %d requests (%.0f/s), "
            "%d throttled, %.0f min",
            format_run(run),
            len(report.files),
            total,
            len(report.failed),
            (self.bytes_read - bytes0) / 1e9,
            calls,
            calls / elapsed,
            self.throttled,
            elapsed / 60,
        )

    def download_run(self, run: datetime, root: Path) -> DownloadReport:
        stage = RunStage(Path(root), run)
        report = DownloadReport(run=run)
        calls0, throttled0 = self.http_calls, self.throttled
        sizes = self.list_files(run)
        todo = []
        for lead in self.leads:
            if (stage.path / PACKAGE / f"{step_label(lead)}.grib2").exists():
                report.skipped += 1
            elif file_name(run, lead) not in sizes:
                report.failed.append((lead, "file not in the bucket listing"))
            else:
                todo.append(lead)
        bytes0, t0 = self.bytes_read, time.perf_counter()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self.fetch_file, run, lead, stage, sizes[file_name(run, lead)]): lead
                for lead in todo
            }
            pending = set(futures)
            while pending:
                done, pending = wait(
                    pending, timeout=self.progress_seconds, return_when=FIRST_COMPLETED
                )
                for fut in done:
                    lead = futures[fut]
                    try:
                        fr = fut.result()
                    except PearpError as exc:
                        report.failed.append((lead, str(exc)))
                        logger.error("%s", exc)
                        continue
                    report.files.append(fr)
                    logger.info(
                        "+%dh: %d/%d messages, %.0f MB, %d requests, %.0f s",
                        lead,
                        fr.wanted,
                        fr.messages,
                        fr.bytes_fetched / 1e6,
                        fr.requests,
                        fr.seconds,
                    )
                if not done:
                    self._log_progress(run, report, len(todo), calls0, bytes0, t0)
        report.http_calls = self.http_calls - calls0
        report.throttled = self.throttled - throttled0
        done = all(
            (stage.path / PACKAGE / f"{step_label(lead)}.grib2").exists() for lead in self.leads
        )
        if done and not report.failed:
            write_manifest(stage, self.leads)
            report.complete = True
        return report

    def fetch_latest(
        self, root: Path, now: datetime | None = None, candidates: int = 2
    ) -> DownloadReport:
        """Stage the newest published run among the last nominal ones (no-op if staged)."""
        now = now or datetime.now(UTC)
        for run in candidate_runs(now, candidates):
            stage = RunStage(Path(root), run)
            if stage.is_complete():
                logger.info("pearp %s already staged", format_run(run))
                return DownloadReport(run=run, skipped=len(self.leads), complete=True)
            if not self.is_published(run):
                logger.info("pearp %s not fully published yet", format_run(run))
                continue
            return self.download_run(run, root)
        return DownloadReport()


def candidate_runs(now: datetime, count: int, hours: Sequence[int] = RUN_HOURS) -> list[datetime]:
    """The ``count`` most recent nominal runs at or before ``now``, newest first."""
    t = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out: list[datetime] = []
    while len(out) < count:
        if t.hour in hours:
            out.append(t)
        t -= timedelta(hours=1)
    return out


def write_manifest(stage: RunStage, leads: Sequence[int]) -> None:
    """Manifest in the API Paquets format read by ``mf_paquets_zarr.convert_run``."""
    manifest = {
        "model": "pearp",
        "grid": "0.1",
        "run": format_run(stage.run),
        "packages": {PACKAGE: [step_label(lead) for lead in leads]},
        "source": "Météo-France PEARP open data (meteofrance-pe bucket)",
        "completed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_write(stage.path / MANIFEST, json.dumps(manifest, indent=2).encode())


def _query(params: dict[str, str]) -> str:
    return str(httpx.QueryParams(params))


def _text(node: ET.Element, tag: str) -> str | None:
    child = node.find(f"{_S3_NS}{tag}")
    return child.text if child is not None else None
