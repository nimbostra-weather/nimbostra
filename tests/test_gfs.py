"""Tests for NOAA GFS open data: lead times, .idx index, range client, conversion, API."""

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
from test_mf_paquets_zarr import NI, NJ, make_message
from test_point import make_store

from api.app import KNOWN_MODELS, Settings, attribution, create_app
from ingest.ecmwf_opendata import OpenDataError, estimate
from ingest.health import max_age_for
from ingest.meteofrance_paquets import RunStage, staged_runs
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy
from ingest.mf_paquets_convert import main as convert_main
from ingest.mf_paquets_zarr import PROFILES, convert_run
from ingest.noaa_fetch import main as fetch_main
from ingest.noaa_opendata import (
    GFS_025,
    GFS_SOURCES,
    IdxField,
    NoaaClient,
    env_sources,
    parse_idx,
    select_idx,
)

RUN = datetime(2026, 12, 6, 12, tzinfo=UTC)
AWS = GFS_SOURCES["aws"]
GOOGLE = GFS_SOURCES["google"]

# Real lines of gfs.t12z.pgrb2.0p25.f001.idx (2026-12-06), offsets shortened.
REAL_IDX = """\
1:0:d=2026120612:PRMSL:mean sea level:1 hour fcst:
2:100:d=2026120612:GUST:surface:1 hour fcst:
3:200:d=2026120612:HGT:500 mb:1 hour fcst:
4:300:d=2026120612:PRES:surface:1 hour fcst:
5:400:d=2026120612:HGT:surface:1 hour fcst:
6:500:d=2026120612:TMP:2 m above ground:1 hour fcst:
7:600:d=2026120612:RH:2 m above ground:1 hour fcst:
8:700:d=2026120612:UGRD:10 m above ground:1 hour fcst:
9:800:d=2026120612:VGRD:10 m above ground:1 hour fcst:
10:900:d=2026120612:APCP:surface:0-1 hour acc fcst:
11:1000:d=2026120612:APCP:surface:0-1 hour acc fcst:
12:1100:d=2026120612:LCDC:low cloud layer:1 hour fcst:
13:1200:d=2026120612:LCDC:low cloud layer:0-1 hour ave fcst:
14:1300:d=2026120612:TCDC:entire atmosphere:1 hour fcst:
15:1400:d=2026120612:TCDC:entire atmosphere:0-1 hour ave fcst:
"""


# --------------------------------------------------------------------------- lead times, URLs


def test_steps_are_hourly_to_120_then_three_hourly_to_204():
    steps = GFS_025.steps(RUN)
    assert steps[:3] == [0, 1, 2] and steps[119:124] == [119, 120, 123, 126, 129]
    assert steps[-1] == 204 and len(steps) == 149
    assert replace(GFS_025, max_lead_hours=6).steps(RUN) == [0, 1, 2, 3, 4, 5, 6]


def test_file_and_index_urls():
    assert GFS_025.file_url(AWS, RUN, 5) == (
        "https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.20261206/12/atmos/gfs.t12z.pgrb2.0p25.f005"
    )
    assert GFS_025.index_url(GOOGLE, RUN, 123).endswith("/gfs.t12z.pgrb2.0p25.f123.idx")


def test_env_sources():
    assert env_sources({}) == ("aws", "google")
    assert env_sources({"NOAA_SOURCES": "google, aws"}) == ("google", "aws")


def test_estimate_counts_messages():
    text = estimate(replace(GFS_025, max_lead_hours=6), RUN)
    assert text.startswith("7 lead times (+0..+6 h)")


# --------------------------------------------------------------------------- index


def test_parse_idx_lengths_come_from_the_next_offset():
    recs = parse_idx(REAL_IDX)
    assert len(recs) == 15
    assert recs[0].name == "PRMSL:mean sea level" and recs[0].length == 100
    assert recs[9].time == "0-1 hour acc fcst" and recs[9].date == "2026120612"
    assert recs[-1].length is None  # last message: to the end of the file


def test_parse_idx_rejects_garbage():
    with pytest.raises(OpenDataError):
        parse_idx("1:0:d=2026120612\n")
    with pytest.raises(OpenDataError):
        parse_idx("1:x:d=2026120612:TMP:2 m above ground:anl:\n")
    with pytest.raises(OpenDataError):
        parse_idx("1:100:d=1:A:b:anl:\n2:50:d=1:B:b:anl:\n")


def test_select_keeps_instantaneous_fields_and_the_run_total():
    recs, lacking = select_idx(parse_idx(REAL_IDX), GFS_025, RUN, 1)
    names = [(r.name, r.time) for r in recs]
    assert ("APCP:surface", "0-1 hour acc fcst") in names
    assert names.count(("APCP:surface", "0-1 hour acc fcst")) == 1  # first of the two
    assert ("LCDC:low cloud layer", "1 hour fcst") in names
    assert all("ave" not in t for _, t in names)
    assert "HGT:surface" not in [n for n, _ in names]  # static: at +0 h only
    assert [r.offset for r in recs] == sorted(r.offset for r in recs)
    assert lacking == []


def test_select_at_zero_reads_the_analysis_and_the_orography():
    idx = "\n".join(
        f"{i + 1}:{i * 10}:d=2026120612:{f.var}:{f.level}:anl:"
        for i, f in enumerate(GFS_025.fields)
        if f.kind != "accum"
    )
    recs, lacking = select_idx(parse_idx(idx), GFS_025, RUN, 0)
    assert {r.name for r in recs} == {f.name for f in GFS_025.fields if f.kind != "accum"}
    assert lacking == []


def test_select_reports_missing_and_lacking_fields():
    no_gust = "\n".join(line for line in REAL_IDX.splitlines() if "GUST" not in line)
    _, lacking = select_idx(parse_idx(no_gust), GFS_025, RUN, 1)
    assert lacking == ["GUST:surface"]
    no_t2m = "\n".join(line for line in REAL_IDX.splitlines() if "TMP:2 m" not in line)
    with pytest.raises(OpenDataError, match="TMP:2 m above ground"):
        select_idx(parse_idx(no_t2m), GFS_025, RUN, 1)


def test_select_refuses_the_index_of_another_run():
    with pytest.raises(OpenDataError, match="2026120606"):
        select_idx(parse_idx(REAL_IDX.replace("2026120612", "2026120606")), GFS_025, RUN, 1)


def test_time_labels():
    apcp = IdxField("APCP", "surface", "accum")
    assert apcp.time_labels(0) == ()
    assert apcp.time_labels(123) == ("0-123 hour acc fcst",)
    # Real f048 index of 2026-12-06 12z: "42-48 hour acc fcst" then "0-2 day acc fcst".
    assert "0-2 day acc fcst" in apcp.time_labels(48)
    assert IdxField("TMP", "2 m above ground").time_labels(0) == ("anl",)
    assert IdxField("TMP", "2 m above ground").time_labels(48) == ("48 hour fcst",)
    assert IdxField("HGT", "surface", "static").time_labels(3) == ()


def test_select_reads_the_run_total_written_in_days():
    idx = (
        REAL_IDX.replace("1 hour fcst", "24 hour fcst")
        .replace(
            "10:900:d=2026120612:APCP:surface:0-1 hour acc fcst:",
            "10:900:d=2026120612:APCP:surface:18-24 hour acc fcst:",
        )
        .replace(
            "11:1000:d=2026120612:APCP:surface:0-1 hour acc fcst:",
            "11:1000:d=2026120612:APCP:surface:0-1 day acc fcst:",
        )
    )
    recs, _ = select_idx(parse_idx(idx), GFS_025, RUN, 24)
    assert [r.time for r in recs if r.var == "APCP"] == ["0-1 day acc fcst"]


# --------------------------------------------------------------------------- fake server


def full(value):
    return np.full((NJ, NI), value, dtype=float)


CUM_TP = {1: 0.5, 2: 1.5, 3: 1.5}  # kg m-2 since the run start


def step_messages(step: int) -> list[tuple[str, str, str, bytes]]:
    """(VAR, level, time, message) of one GFS lead time, in the real file order."""
    t = "anl" if step == 0 else f"{step} hour fcst"

    def hag(short, value, level):
        return make_message(
            short, full(value), end_step=step, type_of_level="heightAboveGround", level=level
        )

    msgs = [
        ("PRMSL", "mean sea level", t, make_message("prmsl", full(101300.0), end_step=step)),
        (
            "GUST",
            "surface",
            t,
            make_message("gust", full(8.0 + step), end_step=step, type_of_level="surface"),
        ),
        (
            "HGT",
            "500 mb",
            t,
            make_message(
                "gh", full(5600.0), end_step=step, type_of_level="isobaricInhPa", level=500
            ),
        ),
        (
            "PRES",
            "surface",
            t,
            make_message("sp", full(95000.0), end_step=step, type_of_level="surface"),
        ),
        (
            "HGT",
            "surface",
            t,
            make_message("orog", full(250.0), end_step=step, type_of_level="surface"),
        ),
        ("TMP", "2 m above ground", t, hag("2t", 273.15 + step, 2)),
        ("RH", "2 m above ground", t, hag("2r", 80.0, 2)),
        ("UGRD", "10 m above ground", t, hag("10u", 3.0, 10)),
        ("VGRD", "10 m above ground", t, hag("10v", -4.0, 10)),
    ]
    if step > 0:
        tp = make_message(
            "tp", full(CUM_TP[step]), end_step=step, step_type="accum", param_id=228228
        )
        # The 6 h bucket comes first in the real files only from +7 h; here the
        # bucket (a different value) is second, so the run total must be first.
        bucket = make_message("tp", full(99.0), end_step=step, step_type="accum", param_id=228228)
        msgs += [
            ("APCP", "surface", f"0-{step} hour acc fcst", tp),
            ("APCP", "surface", f"0-{step} hour acc fcst", bucket),
        ]
    # The real GFS covers are in % (paramId of the NCEP table); the test sample
    # encodes the ECMWF ones, in (0 - 1): stored as % either way.
    msgs += [
        ("LCDC", "low cloud layer", t, make_message("lcc", full(0.4), end_step=step)),
        ("TCDC", "entire atmosphere", t, make_message("tcc", full(0.75), end_step=step)),
    ]
    if step > 0:
        # Time mean under the same short name: must not be staged.
        mean = make_message("tcc", full(1.0), end_step=step)
        msgs.append(("TCDC", "entire atmosphere", f"0-{step} hour ave fcst", mean))
    return msgs


class FakeBucket:
    """Serves GFS files (with Range, open-ended included) and their ``.idx``."""

    def __init__(self, base, steps, *, missing=frozenset(), drop=frozenset(), run=RUN):
        self.base = base
        self.files: dict[str, bytes] = {}
        self.indexes: dict[str, str] = {}
        self.requests: list[tuple[str, str | None]] = []
        for step in steps:
            if step in missing:
                continue
            blob, lines = b"", []
            for n, (var, level, t, msg) in enumerate(step_messages(step), 1):
                if var in drop:
                    continue
                lines.append(f"{n}:{len(blob)}:d={run:%Y%m%d%H}:{var}:{level}:{t}:")
                blob += msg
            url = GFS_025.file_url(base, run, step)
            self.files[url] = blob
            self.indexes[url + ".idx"] = "\n".join(lines) + "\n"

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        rng = request.headers.get("Range")
        self.requests.append((url, rng))
        if url in self.indexes:
            return httpx.Response(200, text=self.indexes[url])
        if url in self.files and rng:
            start, end = rng.removeprefix("bytes=").split("-")
            stop = int(end) + 1 if end else None
            return httpx.Response(206, content=self.files[url][int(start) : stop])
        return httpx.Response(404)


def make_client(buckets, model=GFS_025) -> NoaaClient:
    def handler(request):
        for b in buckets:
            if str(request.url).startswith(b.base):
                return b.handle(request)
        return httpx.Response(404)

    return NoaaClient(
        model,
        httpx.Client(transport=httpx.MockTransport(handler)),
        sources=[b.base for b in buckets],
        limiter=RateLimiter(1e6, sleep=lambda s: None),
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        sleep=lambda s: None,
        workers=2,
    )


@pytest.fixture
def short_model():
    return replace(GFS_025, max_lead_hours=3)


def test_unknown_source_name_is_refused():
    with pytest.raises(ValueError, match="aws"):
        NoaaClient(GFS_025, httpx.Client(), sources=["ecmwf"])


def test_download_run_stages_only_wanted_messages(tmp_path, short_model):
    aws = FakeBucket(AWS, [0, 1, 2, 3])
    report = make_client([aws], short_model).download_run(RUN, tmp_path)
    assert report.complete and report.fetched == 4 and not report.failed
    # 10 instantaneous fields, plus the orography at +0 h or APCP after.
    assert report.messages == 4 * 11
    manifest = json.loads((RunStage(tmp_path, RUN).path / "manifest.json").read_text())
    assert manifest["model"] == "gfs" and manifest["source"].startswith("NOAA")
    assert manifest["packages"] == {"sfc": ["000H", "001H", "002H", "003H"]}
    ranges = [r for _, r in aws.requests if r]
    assert any(r.endswith("-") for r in ranges)  # last message of a file: open-ended


def test_missing_step_falls_back_to_the_mirror(tmp_path, short_model):
    aws = FakeBucket(AWS, [0, 1, 2, 3], missing={2})
    google = FakeBucket(GOOGLE, [0, 1, 2, 3])
    report = make_client([aws, google], short_model).download_run(RUN, tmp_path)
    assert report.complete
    assert any(u.startswith(GOOGLE) and "f002" in u for u, _ in google.requests)


def test_optional_field_absent_is_reported(tmp_path, short_model):
    report = make_client([FakeBucket(AWS, [0, 1, 2, 3], drop={"GUST"})], short_model).download_run(
        RUN, tmp_path
    )
    assert report.complete and report.lacking == {"GUST:surface": [0, 1, 2, 3]}


def test_latest_published_run_checks_the_last_lead_time(short_model):
    client = make_client([FakeBucket(AWS, [0, 1, 2])], short_model)
    assert not client.is_published(RUN)
    client = make_client([FakeBucket(AWS, [0, 1, 2, 3])], short_model)
    assert client.is_published(RUN)


# --------------------------------------------------------------------------- conversion


def test_convert_gfs_run(tmp_path, short_model):
    raw = tmp_path / "raw" / "gfs"
    make_client([FakeBucket(AWS, [0, 1, 2, 3])], short_model).download_run(RUN, raw)
    profile = PROFILES["gfs"]
    report = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        static_packages=profile.static_packages,
        required=profile.required,
        bbox=None,
        attrs=profile.attrs,
    )
    assert report.steps == [0, 1, 2, 3]
    assert set(report.variables) == {
        "t2m",
        "r2",
        "u10",
        "v10",
        "gust10",
        "precip_total",
        "tcc",
        "lcc",
        "sp",
        "mslp",
        "orog",
    }
    assert "gh_isobaricInhPa_500" in report.unknown  # staged for the pressure group to come
    root = zarr.open_group(str(report.path), mode="r")
    assert root.attrs["source"].startswith("NOAA")
    g = root["surface"]
    assert g["t2m"][0, 2, 0, 0] == pytest.approx(2.0, abs=1e-3)
    assert g["mslp"][0, 0, 0, 0] == pytest.approx(1013.0, abs=1e-3)
    assert g["tcc"][0, 1, 0, 0] == pytest.approx(75.0, abs=1e-2)  # not the time mean
    assert g["lcc"][0, 1, 0, 0] == pytest.approx(40.0, abs=1e-2)
    assert g["orog"][0, 0] == pytest.approx(250.0, abs=0.01)
    assert "instantaneous" in g["gust10"].attrs["description"]
    tp = g["precip_total"][0, :, 0, 0]
    assert np.isnan(tp[0]) and tp[1:] == pytest.approx([0.5, 1.0, 0.0], abs=1e-3)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 6, 17, tzinfo=UTC)


def test_cli_fetch_then_convert(tmp_path, monkeypatch):
    aws = FakeBucket(AWS, [0, 1, 2, 3])
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs.pop("follow_redirects", None)
        return real_client(transport=httpx.MockTransport(aws.handle))

    monkeypatch.setattr(httpx, "Client", fake_client)
    monkeypatch.setattr("ingest.ecmwf_opendata.datetime", _FrozenDatetime)
    raw, out = tmp_path / "raw", tmp_path / "zarr"
    args = ["--root", str(raw), "--max-lead", "3", "--sources", "aws", "--rate", "1000"]
    assert fetch_main(["fetch", *args]) == 0
    assert staged_runs(raw / "gfs") == [RUN]
    assert convert_main(["convert", "--model", "gfs", "--raw", str(raw), "--out", str(out)]) == 0
    latest = json.loads((out / "gfs" / "latest.json").read_text())
    assert latest["run"] == "2026-12-06T12:00:00Z"
    assert fetch_main(["fetch", *args]) == 0  # already staged
    assert fetch_main(["fetch", *args, "--sources", "nowhere"]) == 2


# --------------------------------------------------------------------------- API, health


def test_api_serves_gfs_with_noaa_attribution(tmp_path):
    make_store(tmp_path / "gfs")
    client = TestClient(create_app(Settings(data_dir=tmp_path, models=("gfs",))))
    models = client.get("/v1/models").json()
    assert [m["name"] for m in models["models"]] == ["gfs"]
    assert "NOAA" in models["attribution"]
    raw = client.get("/v1/raw/gfs/point", params={"lat": 45.2, "lon": 6.2}).json()
    assert "NOAA" in raw["attribution"]


def test_attribution_and_alert_threshold():
    assert KNOWN_MODELS["gfs"].provider == "noaa"
    assert attribution(["gfs", "ifs"]).count("NOAA/NWS/NCEP") == 1
    assert max_age_for("gfs", {}) == 12.0
