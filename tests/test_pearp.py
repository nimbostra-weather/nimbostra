"""Tests for the PEARP partial download: GRIB2 header reader, field selection, Range client."""

from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import UTC, datetime

import httpx
import numpy as np
import pytest

eccodes = pytest.importorskip("eccodes")

from ingest.grib2_header import NeedMore, NotGrib2, iter_headers, parse_header, total_length
from ingest.meteofrance_paquets import RunStage
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy
from ingest.pearp import (
    LEAD_TIMES,
    PACKAGE,
    PEARP_FIELDS,
    PREFIX,
    FieldSpec,
    IncompleteFile,
    PearpClient,
    candidate_runs,
    expected_fields,
    file_name,
    lead_times,
    merge_spans,
    previous_lead,
    run_key,
)
from ingest.pearp_fetch import calibrate

RUN = datetime(2026, 11, 30, 12, tzinfo=UTC)
LEADS = [0, 1, 2]
MEMBERS = 3


def message(spec_base, *, member, lead, stat=None, start=None, run=RUN, template=None, size=24):
    """A small GRIB2 message with the codes of ``spec_base`` (``d.c.n/surface/level``)."""
    codes, surface, level = spec_base.split("/")
    d, c, n = (int(x) for x in codes.split("."))
    g = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        tpl = template if template is not None else (11 if stat is not None else 1)
        eccodes.codes_set(g, "productDefinitionTemplateNumber", tpl)
        eccodes.codes_set(g, "discipline", d)
        eccodes.codes_set(g, "parameterCategory", c)
        eccodes.codes_set(g, "parameterNumber", n)
        eccodes.codes_set(g, "typeOfFirstFixedSurface", int(surface))
        if float(level):
            eccodes.codes_set(g, "scaleFactorOfFirstFixedSurface", 0)
            eccodes.codes_set(g, "scaledValueOfFirstFixedSurface", int(float(level)))
        if tpl in (1, 11):
            eccodes.codes_set(g, "perturbationNumber", member)
            eccodes.codes_set(g, "numberOfForecastsInEnsemble", 35)
        eccodes.codes_set(g, "dataDate", int(run.strftime("%Y%m%d")))
        eccodes.codes_set(g, "dataTime", int(run.strftime("%H%M")))
        if stat is not None:
            eccodes.codes_set(g, "typeOfStatisticalProcessing", stat)
            eccodes.codes_set(g, "startStep", start)
        eccodes.codes_set(g, "endStep", lead)
        eccodes.codes_set(g, "Ni", size)
        eccodes.codes_set(g, "Nj", size)
        eccodes.codes_set_values(g, np.random.default_rng(member + lead).random(size * size))
        return eccodes.codes_get_message(g)
    finally:
        eccodes.codes_release(g)


def wanted_message(f: FieldSpec, member: int, lead: int) -> bytes:
    if f.stat is None:
        return message(f.base, member=member, lead=lead)
    start = 0 if f.span == "run" else previous_lead(lead, LEADS)
    return message(f.base, member=member, lead=lead, stat=f.stat, start=start)


def lead_file(lead, *, members=MEMBERS, drop=(), seed=0):
    """One lead-time file: member blocks, wanted and unwanted messages, shuffled per member."""
    rng = random.Random(seed + lead)
    out = []
    for m in range(members):
        msgs = [
            wanted_message(f, m, lead)
            for f in PEARP_FIELDS
            if f.name in expected_fields(lead) and (f.name, m) not in drop
        ]
        msgs += [
            message("0.0.0/1/0", member=m, lead=lead),  # surface temperature: unwanted
            message("0.1.1/100/850", member=m, lead=lead),  # 850 hPa humidity: unwanted
        ]
        if lead > 0:  # a 3-hour maximum gust: unwanted when the step is 1 h
            msgs.append(
                message("0.2.23/103/10", member=m, lead=lead, stat=2, start=max(lead - 3, 0))
            )
        rng.shuffle(msgs)
        out += msgs
    return b"".join(out)


class FakeBucket:
    """S3-like server: ListObjectsV2 and Range GETs, counting requests."""

    def __init__(self, files: dict[str, bytes], fail: dict[str, int] | None = None):
        self.files = files
        self.fail = dict(fail or {})
        self.requests = 0
        self.ranges = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        path = request.url.path.lstrip("/")
        if path == "":
            return self.listing(request.url.params)
        for key, n in list(self.fail.items()):
            if key in path and n > 0:
                self.fail[key] = n - 1
                return httpx.Response(503, text="SlowDown")
        data = self.files.get(path)
        if data is None:
            return httpx.Response(404)
        rng = request.headers.get("range")
        if not rng:
            return httpx.Response(200, content=data)
        self.ranges += 1
        a, b = re.match(r"bytes=(\d+)-(\d+)", rng).groups()
        a, b = int(a), min(int(b), len(data) - 1)
        if a >= len(data):
            return httpx.Response(416)
        return httpx.Response(206, content=data[a : b + 1])

    def listing(self, params) -> httpx.Response:
        prefix = params.get("prefix", "")
        ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
        if params.get("delimiter") == "/":
            dirs = sorted(
                {k[len(prefix) :].split("/")[0] for k in self.files if k.startswith(prefix)}
            )
            body = "".join(
                f"<CommonPrefixes><Prefix>{prefix}{d}/</Prefix></CommonPrefixes>" for d in dirs
            )
            body = f"<CommonPrefixes><Prefix>{prefix}</Prefix></CommonPrefixes>" + body
        else:
            body = "".join(
                f"<Contents><Key>{k}</Key><Size>{len(v)}</Size></Contents>"
                for k, v in sorted(self.files.items())
                if k.startswith(prefix)
            )
        return httpx.Response(200, text=f"<ListBucketResult {ns}>{body}</ListBucketResult>")


def bucket(leads=LEADS, run=RUN, **kwargs):
    return {
        f"{PREFIX}{run_key(run)}/{file_name(run, lead)}": lead_file(lead, **kwargs)
        for lead in leads
    }


def make_client(server, **kwargs):
    http = httpx.Client(transport=httpx.MockTransport(server))
    return PearpClient(
        http,
        base="https://bucket.invalid",
        leads=LEADS,
        members=MEMBERS,
        limiter=RateLimiter(1e6),
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        workers=2,
        sleep=lambda s: None,
        **kwargs,
    )


# --------------------------------------------------------------------------- header reader


def test_header_matches_eccodes_for_member_and_statistics():
    m = message("0.2.23/103/10", member=17, lead=6, stat=2, start=5)
    h = parse_header(m[:1024], offset=1000)
    assert h.length == len(m) == total_length(m[:16])
    assert h.offset == 1000 and h.end == 1000 + len(m)
    assert (h.discipline, h.category, h.number, h.surface, h.level) == (0, 2, 23, 103, 10)
    assert h.member == 17 and h.stat == 2
    assert (h.start_hours, h.end_hours) == (5, 6)
    assert h.reference_time == RUN
    assert h.signature == "0.2.23/103/10/max1"


def test_header_instant_and_missing_level():
    h = parse_header(message("0.3.0/1/0", member=0, lead=12)[:1024])
    assert h.level is None and h.stat is None and h.end_hours == 12
    assert h.signature == "0.3.0/1/-"


def test_header_errors():
    m = message("0.0.0/103/2", member=1, lead=1)
    with pytest.raises(NeedMore) as exc:
        parse_header(m[:40])
    assert exc.value.size > 40
    with pytest.raises(NotGrib2):
        parse_header(b"GRIX" + m[4:1024])
    with pytest.raises(NotGrib2):
        parse_header(m[:7] + b"\x01" + m[8:1024])


def test_iter_headers_walks_a_local_file(tmp_path):
    data = lead_file(1)
    p = tmp_path / "f.grib"
    p.write_bytes(data)
    headers = list(iter_headers(p))
    assert headers[-1].end == len(data)
    assert {h.member for h in headers} == set(range(MEMBERS))


# --------------------------------------------------------------------------- selection


def test_lead_times_hourly_then_three_hourly():
    assert LEAD_TIMES[:3] == [0, 1, 2] and LEAD_TIMES[48] == 48 and LEAD_TIMES[49] == 51
    assert LEAD_TIMES[-1] == 102 and len(LEAD_TIMES) == 67
    assert previous_lead(51) == 48 and previous_lead(0) == 0
    assert lead_times(2, 8, 3) == [0, 1, 2, 5, 8]


def test_merge_spans():
    class H:
        def __init__(self, a, b):
            self.offset, self.end = a, b

    assert merge_spans([H(0, 10), H(15, 20), H(1000, 1100)], gap=10) == [(0, 20), (1000, 1100)]


def test_candidate_runs_and_file_names():
    now = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    assert candidate_runs(now, 3) == [
        datetime(2026, 12, 1, 12, tzinfo=UTC),
        datetime(2026, 12, 1, 0, tzinfo=UTC),
        datetime(2026, 11, 30, 12, tzinfo=UTC),
    ]
    assert file_name(RUN, 6) == "arpege_eurat01_202611301200_06:00.grib"
    assert file_name(RUN, 102) == "arpege_eurat01_202611301200_102:00.grib"


# --------------------------------------------------------------------------- client


def test_download_run_stages_only_wanted_messages(tmp_path):
    server = FakeBucket(bucket())
    client = make_client(server)
    assert client.list_runs() == [RUN]
    assert client.is_published(RUN)
    report = client.download_run(RUN, tmp_path)
    assert report.ok and not report.failed and len(report.files) == 3

    stage = RunStage(tmp_path, RUN)
    manifest = json.loads((stage.path / "manifest.json").read_text())
    assert manifest["packages"] == {PACKAGE: ["000H", "001H", "002H"]}
    assert manifest["model"] == "pearp"

    for lead in LEADS:
        staged = list(iter_headers(stage.path / PACKAGE / f"{lead:03d}H.grib2"))
        assert len(staged) == len(expected_fields(lead)) * MEMBERS
        # The 3-hour gust and the unwanted fields are left out.
        assert all(h.signature != "0.0.0/1/-" for h in staged)
        if lead:
            gusts = [h for h in staged if h.number == 23]
            assert gusts and all(h.end_hours - h.start_hours == 1 for h in gusts)
    # Header walk (one request per message) plus a few span requests per file.
    messages = sum(r.messages for r in report.files)
    assert report.http_calls < messages + 3 * 40


def test_rerun_skips_staged_files(tmp_path):
    server = FakeBucket(bucket())
    client = make_client(server)
    client.download_run(RUN, tmp_path)
    before = server.requests
    report = make_client(server).fetch_latest(tmp_path, now=datetime(2026, 11, 30, 18, tzinfo=UTC))
    assert report.ok and report.run == RUN
    assert server.requests - before <= 1  # nothing downloaded again


def test_missing_member_field_fails_the_file(tmp_path):
    files = bucket()
    key = f"{PREFIX}{run_key(RUN)}/{file_name(RUN, 1)}"
    files[key] = lead_file(1, drop={("2t", 2)})
    report = make_client(FakeBucket(files)).download_run(RUN, tmp_path)
    assert not report.ok and [lead for lead, _ in report.failed] == [1]
    assert "2t" in report.failed[0][1]
    assert not (RunStage(tmp_path, RUN).path / "manifest.json").exists()


def test_incomplete_run_is_not_published(tmp_path):
    files = bucket(leads=[0, 1])
    client = make_client(FakeBucket(files))
    assert not client.is_published(RUN)
    report = client.fetch_latest(tmp_path, now=datetime(2026, 11, 30, 13, tzinfo=UTC), candidates=1)
    assert report.run is None


def test_download_run_logs_progress_not_requests(tmp_path, caplog):
    server = FakeBucket(bucket())

    def slow(request):
        time.sleep(0.002)
        return server(request)

    client = make_client(slow, progress_seconds=0.01)
    with caplog.at_level(logging.INFO, logger="ingest.pearp"):
        report = client.download_run(RUN, tmp_path)
    assert report.ok
    progress = [r.getMessage() for r in caplog.records if "files done" in r.getMessage()]
    assert progress, "no progress line"
    assert re.search(
        r"\d/3 files done, 0 failed, [\d.]+ GB read, \d+ requests \(\d+/s\)", progress[0]
    )
    assert client.bytes_read > sum(r.bytes_fetched for r in report.files)


def test_throttling_is_retried(tmp_path):
    server = FakeBucket(bucket(), fail={"_01:00.grib": 2})
    client = make_client(server)
    report = client.download_run(RUN, tmp_path)
    assert report.ok and report.throttled == 2


def test_select_rejects_another_run():
    client = make_client(FakeBucket({}))
    data = lead_file(1, seed=1)
    headers = []
    offset = 0
    while offset < len(data):
        h = parse_header(data[offset : offset + 1024], offset)
        headers.append(h)
        offset = h.end
    with pytest.raises(IncompleteFile):
        client.select(RUN, 1, headers[:5])
    other = datetime(2026, 11, 30, 0, tzinfo=UTC)
    with pytest.raises(Exception, match="not"):
        client.select(other, 1, headers)


def test_calibrate_on_a_local_file(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("ingest.pearp_fetch.MEMBERS", MEMBERS)
    p = tmp_path / "f.grib"
    p.write_bytes(lead_file(1))
    assert calibrate(p, 1) == 0
    out = capsys.readouterr().out
    assert "all wanted fields found" in out and "-> crr" in out
    p.write_bytes(lead_file(1, drop={("lcc", 0)}))
    assert calibrate(p, 1) == 1
