"""Tests for ECMWF IFS open data: lead times, index, range client, conversion, API."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest
import zarr

eccodes = pytest.importorskip("eccodes")

from fastapi.testclient import TestClient
from test_mf_paquets_zarr import NI, NJ, make_message
from test_point import make_store

from api.app import KNOWN_MODELS, Settings, attribution, create_app
from ingest.ecmwf_fetch import main as fetch_main
from ingest.ecmwf_opendata import (
    IFS_01,
    IFS_ENS_025,
    IFS_ENS_CONTROL,
    IFS_PARAMS,
    MODELS,
    SOURCES,
    IndexRecord,
    NotPublished,
    OpenDataClient,
    OpenDataError,
    candidate_runs,
    env_sources,
    estimate,
    lacking,
    parse_index,
    select,
)
from ingest.health import max_age_for
from ingest.meteofrance_paquets import RunStage, staged_runs
from ingest.meteofrance_wcs import RateLimiter, RetryPolicy
from ingest.mf_paquets_convert import main as convert_main
from ingest.mf_paquets_zarr import PROFILES, convert_run
from point import derived
from point.reader import derive, read_raw

RUN = datetime(2026, 11, 27, 0, tzinfo=UTC)
AWS = SOURCES["aws"]
ECMWF = SOURCES["ecmwf"]


# --------------------------------------------------------------------------- lead times, URLs


def test_steps_follow_the_open_data_schedule():
    steps = IFS_01.steps(RUN)
    assert steps[:3] == [0, 3, 6] and steps[-6:] == [141, 144, 150, 156, 162, 168]
    assert len(steps) == 53
    ens = IFS_ENS_025.steps(RUN)  # ensemble: 36 h further (J+7, also from a 12z run)
    assert ens[-7:] == [168, 174, 180, 186, 192, 198, 204] and len(ens) == 59
    assert IFS_ENS_025.extra[0].steps(RUN) == ens  # the control follows
    short = IFS_01.steps(RUN.replace(hour=6))
    assert short[-1] == 144 and len(short) == 49


def test_steps_respect_a_shorter_horizon():
    from dataclasses import replace

    model = replace(IFS_01, max_lead_hours=24)
    assert model.steps(RUN) == [0, 3, 6, 9, 12, 15, 18, 21, 24]


def test_file_url_at_0p1_has_the_level_suffix():
    url = IFS_01.file_url(AWS, RUN, 24)
    assert url == (
        "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com/20261127/00z/ifs/0p1/oper/"
        "20261127000000-24h-oper-fc-sfc.grib2"
    )


def test_candidate_runs_are_the_nominal_hours_newest_first():
    now = datetime(2026, 11, 27, 9, 40, tzinfo=UTC)
    assert [r.hour for r in candidate_runs(IFS_01, now, 3)] == [6, 0, 18]


def test_env_sources():
    assert env_sources({}) == ("ecmwf", "google", "aws")
    assert env_sources({"ECMWF_SOURCES": "ecmwf, google"}) == ("ecmwf", "google")


# --------------------------------------------------------------------------- index


def index_line(param, offset, length, levtype="sfc", **extra):
    return json.dumps(
        {"param": param, "levtype": levtype, "_offset": offset, "_length": length, **extra}
    )


def test_parse_index_and_select():
    text = "\n".join(
        [
            index_line("2t", 100, 10),
            index_line("t", 0, 50, levtype="pl", levelist="850"),
            *(index_line(p, 200 + 20 * i, 20) for i, p in enumerate(IFS_01.params[1:])),
            index_line("skt", 900, 5),
        ]
    )
    records = parse_index(text)
    assert records[1] == IndexRecord("t", "pl", 0, 50, levelist="850")
    chosen = select(records, IFS_01, 24)
    assert {r.param for r in chosen} == set(IFS_01.params)
    assert [r.offset for r in chosen] == sorted(r.offset for r in chosen)


def test_select_reports_missing_fields_but_tolerates_accumulations_at_zero():
    recs = [IndexRecord(p, "sfc", i * 10, 10) for i, p in enumerate(IFS_01.params)]
    with pytest.raises(OpenDataError, match="z"):
        select(recs, IFS_01, 0)  # orography is wanted at +0 h
    no_accum = [r for r in recs if r.param not in ("tp", "sf", "10fg")]
    z = IndexRecord("z", "sfc", 999, 10)
    assert {r.param for r in select([*no_accum, z], IFS_01, 0)} == set(IFS_01.params) - {
        "tp",
        "sf",
        "10fg",
    } | {"z"}
    with pytest.raises(OpenDataError, match="tp"):
        select(no_accum, IFS_01, 3)


def test_select_takes_the_three_hourly_gust_under_its_own_name():
    params = [p for p in IFS_01.params if p != "10fg"]
    recs = [IndexRecord(p, "sfc", i * 10, 10) for i, p in enumerate(params)]
    gust3 = IndexRecord("10fg3", "sfc", 900, 10)
    chosen = select([*recs, gust3], IFS_01, 96)
    assert gust3 in chosen and len(chosen) == len(IFS_01.params)
    with pytest.raises(OpenDataError, match="several"):
        select([*recs, gust3, IndexRecord("10fg", "sfc", 950, 10)], IFS_01, 96)


def test_parse_index_rejects_garbage():
    with pytest.raises(OpenDataError):
        parse_index('{"param": "2t"}')


# --------------------------------------------------------------------------- fake server


def full(value):
    return np.full((NJ, NI), value, dtype=float)


def hag(short, values, step, level, step_type="instant"):
    return make_message(
        short,
        values,
        end_step=step,
        step_type=step_type,
        type_of_level="heightAboveGround",
        level=level,
    )


CUM_TP = {0: 0.0, 3: 0.002, 6: 0.005}  # m since run start
CUM_SF = {0: 0.0, 3: 0.0, 6: 0.001}


def step_messages(step: int) -> dict[str, bytes]:
    """IFS-like surface messages of one lead time, with the open data units."""
    msgs = {
        "2t": hag("2t", full(273.15 + step), step, 2),
        "2d": hag("2d", full(268.15), step, 2),
        "10u": hag("10u", full(3.0), step, 10),
        "10v": hag("10v", full(-4.0), step, 10),
        "msl": make_message("msl", full(101300.0), end_step=step),
        "sp": make_message("sp", full(90000.0), end_step=step, type_of_level="surface"),
        "tcc": make_message("tcc", full(0.5), end_step=step),
        "lcc": make_message("lcc", full(0.25), end_step=step),
        "skt": make_message("skt", full(270.0), end_step=step),  # not wanted
        "tp": make_message("tp", full(CUM_TP[step]), end_step=step, step_type="accum"),
        "sf": make_message("sf", full(CUM_SF[step]), end_step=step, step_type="accum"),
        "10fg": hag("10fg", full(10.0 + step), step, 10, "max"),
    }
    if step == 0:
        msgs["z"] = make_message("z", full(9.80665 * 500), type_of_level="surface")
    return msgs


class FakeMirror:
    """Serves ``.grib2`` files (with Range) and their ``.index``, recording requests."""

    def __init__(
        self,
        base: str,
        steps,
        *,
        slow_down: int = 0,
        missing: set[int] = frozenset(),
        drop: set[str] = frozenset(),
        runs=(RUN,),
    ):
        self.base = base
        self.files: dict[str, bytes] = {}
        self.indexes: dict[str, str] = {}
        self.requests: list[tuple[str, str | None]] = []
        self.slow_down = slow_down
        for run, step in ((r, st) for r in runs for st in steps):
            if step in missing:
                continue
            url = IFS_01.file_url(base, run, step)
            blob, lines = b"", []
            for param, msg in step_messages(step).items():
                if param in drop:
                    continue
                lines.append(index_line(param, len(blob), len(msg)))
                blob += msg
            self.files[url] = blob
            self.indexes[url.removesuffix(".grib2") + ".index"] = "\n".join(lines)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        rng = request.headers.get("Range")
        self.requests.append((url, rng))
        if self.slow_down:
            self.slow_down -= 1
            return httpx.Response(503, text="<Code>SlowDown</Code>")
        if url in self.indexes:
            return httpx.Response(200, text=self.indexes[url])
        if url in self.files and rng:
            start, end = map(int, rng.removeprefix("bytes=").split("-"))
            return httpx.Response(206, content=self.files[url][start : end + 1])
        return httpx.Response(404)


def make_client(mirrors: list[FakeMirror], model=IFS_01, **kwargs) -> OpenDataClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for m in mirrors:
            if str(request.url).startswith(m.base):
                return m.handle(request)
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenDataClient(
        model,
        http,
        sources=[m.base for m in mirrors],
        limiter=RateLimiter(1e6, sleep=lambda s: None),
        retry=RetryPolicy(max_attempts=4, base_delay=0.0, max_delay=0.0),
        sleep=lambda s: None,
        workers=2,
        **kwargs,
    )


@pytest.fixture
def short_model():
    from dataclasses import replace

    return replace(IFS_01, max_lead_hours=6)


def test_download_run_stages_only_wanted_messages(tmp_path, short_model):
    aws = FakeMirror(AWS, [0, 3, 6], slow_down=2)
    client = make_client([aws], short_model)
    report = client.download_run(RUN, tmp_path)
    assert report.ok and report.complete
    assert report.fetched == 3 and report.throttled == 2
    # 11 surface messages per lead time, plus the orography at +0 h.
    assert report.messages == 12 + 11 + 11
    stage = RunStage(tmp_path, RUN)
    manifest = stage.read_manifest()
    assert manifest["model"] == "ifs" and manifest["packages"] == {"sfc": ["000H", "003H", "006H"]}
    data = (stage.path / "sfc" / "003H.grib2").read_bytes()
    assert data.count(b"GRIB") == 11 and data.endswith(b"7777")
    # The unwanted message is never requested.
    skt = [r for r in aws.requests if r[1] and "skt" in r[1]]
    assert not skt
    # Rerun: nothing fetched again.
    again = client.download_run(RUN, tmp_path)
    assert again.skipped == 3 and again.fetched == 0


def test_fallback_source_serves_a_step_missing_on_the_first(tmp_path, short_model):
    aws = FakeMirror(AWS, [0, 3, 6], missing={6})
    ecmwf = FakeMirror(ECMWF, [0, 3, 6])
    client = make_client([aws, ecmwf], short_model)
    report = client.download_run(RUN, tmp_path)
    assert report.complete
    assert all(u.startswith(ECMWF) for u, _ in ecmwf.requests)
    assert any("-6h-" in u for u, _ in ecmwf.requests)
    assert not any("-3h-" in u for u, _ in ecmwf.requests)


def test_throttled_source_is_dropped_once_for_the_run(tmp_path, short_model):
    # AWS answers 503 SlowDown to everything, as on 2026-11-30.
    aws = FakeMirror(AWS, [0, 3, 6], slow_down=10**6)
    google = FakeMirror(SOURCES["google"], [0, 3, 6])
    client = make_client([aws, google], short_model)
    now = datetime(2026, 11, 27, 11, tzinfo=UTC)
    assert client.latest_published_run(now) == RUN
    assert client.down == {AWS}
    report = client.download_run(RUN, tmp_path)
    assert report.complete
    # AWS cost its retries once (discovery of the newest candidate), never again.
    assert len(aws.requests) == client.retry.max_attempts
    assert any("-6h-" in u for u, _ in google.requests)


def test_every_source_down_is_an_error(short_model):
    aws = FakeMirror(AWS, [0, 3, 6], slow_down=10**6)
    client = make_client([aws], short_model)
    assert not client.is_published(RUN)
    with pytest.raises(OpenDataError, match="every source"):
        client.is_published(RUN)


def test_incomplete_run_has_no_manifest(tmp_path, short_model):
    aws = FakeMirror(AWS, [0, 3, 6], missing={3})
    report = make_client([aws], short_model).download_run(RUN, tmp_path)
    assert not report.ok and not report.complete
    assert report.failed[0][0] == 3
    assert staged_runs(tmp_path) == []


def test_bad_range_is_refetched_then_fails(tmp_path, short_model):
    aws = FakeMirror(AWS, [0])

    def broken(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Range"):
            return httpx.Response(206, content=b"GRIBxx")
        return aws.handle(request)

    http = httpx.Client(transport=httpx.MockTransport(broken))
    client = OpenDataClient(
        short_model,
        http,
        sources=[AWS],
        limiter=RateLimiter(1e6, sleep=lambda s: None),
        sleep=lambda s: None,
    )
    with pytest.raises(OpenDataError, match="bad message twice"):
        client.fetch_step(RUN, 0, tmp_path / "x.grib2")
    assert not (tmp_path / "x.grib2").exists()


def test_latest_published_run_checks_the_last_lead_time(short_model):
    aws = FakeMirror(AWS, [0, 3, 6])
    client = make_client([aws], short_model)
    now = datetime(2026, 11, 27, 11, tzinfo=UTC)  # 06z not on the mirror, 00z is
    assert client.latest_published_run(now) == RUN
    assert aws.requests[0][0].endswith("20261127060000-6h-oper-fc-sfc.index")


def test_not_published_on_404():
    client = make_client([FakeMirror(AWS, [])])
    with pytest.raises(NotPublished):
        client._get(AWS + "/nothing.index")


# --------------------------------------------------------------------------- conversion


def stage_ifs(tmp_path, short_model) -> Path:
    raw = tmp_path / "raw" / "ifs"
    make_client([FakeMirror(AWS, [0, 3, 6])], short_model).download_run(RUN, raw)
    return raw


def test_convert_ifs_run(tmp_path, short_model):
    raw = stage_ifs(tmp_path, short_model)
    profile = PROFILES["ifs"]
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
    assert report.steps == [0, 3, 6]
    root = zarr.open_group(str(report.path), mode="r")
    assert root.attrs["model"] == "ifs" and root.attrs["license"] == "CC BY 4.0"
    assert root.attrs["source"].startswith("ECMWF")
    g = root["surface"]
    assert list(g["time"][:]) == [0, 3 * 3600, 6 * 3600]
    assert set(report.variables) == {
        "t2m",
        "d2m",
        "u10",
        "v10",
        "gust10",
        "precip_total",
        "snow",
        "tcc",
        "lcc",
        "sp",
        "mslp",
        "orog",
    }
    assert g["t2m"][0, 1, 0, 0] == pytest.approx(3.0, abs=1e-3)
    assert g["mslp"][0, 0, 0, 0] == pytest.approx(1013.0, abs=1e-3)
    assert g["tcc"][0, 0, 0, 0] == pytest.approx(50.0, abs=1e-3)
    assert g["orog"][0, 0] == pytest.approx(500.0, abs=0.01)
    # Accumulations since the run start (m) -> mm per step.
    tp = g["precip_total"][0, :, 0, 0]
    assert np.isnan(tp[0]) and tp[1:] == pytest.approx([2.0, 3.0], abs=1e-3)
    sf = g["snow"][0, :, 0, 0]
    assert sf[1:] == pytest.approx([0.0, 1.0], abs=1e-3)
    assert g["snow"].attrs["grib_units"] == "m of water equivalent"
    assert "last hour" in g["gust10"].attrs["description"]
    gust = g["gust10"][0, :, 0, 0]
    assert np.isnan(gust[0]) and gust[1:] == pytest.approx([13.0, 16.0], abs=1e-3)


def test_cli_fetch_then_convert(tmp_path, monkeypatch, short_model):
    # The CLI builds its own client: plug the fake mirror into httpx.
    aws = FakeMirror(AWS, IFS_01.steps(RUN)[:3])
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs.pop("follow_redirects", None)
        return real_client(transport=httpx.MockTransport(aws.handle))

    monkeypatch.setattr(httpx, "Client", fake_client)
    monkeypatch.setattr("ingest.ecmwf_opendata.datetime", _FrozenDatetime)
    raw, out = tmp_path / "raw", tmp_path / "zarr"
    args = ["--root", str(raw), "--max-lead", "6", "--sources", "aws", "--rate", "1000"]
    assert fetch_main(["fetch", *args]) == 0
    assert staged_runs(raw / "ifs") == [RUN]
    assert convert_main(["convert", "--model", "ifs", "--raw", str(raw), "--out", str(out)]) == 0
    latest = json.loads((out / "ifs" / "latest.json").read_text())
    assert latest["run"] == "2026-11-27T00:00:00Z"
    # A second fetch finds the run already staged.
    assert fetch_main(["fetch", *args]) == 0


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 27, 11, tzinfo=UTC)


# --------------------------------------------------------------------------- reading, API, health


def test_relative_humidity_inverts_dewpoint():
    t = np.array([-5.0, 10.0, 25.0])
    rh = np.array([40.0, 75.0, 95.0])
    np.testing.assert_allclose(derived.relative_humidity(t, derived.dewpoint(t, rh)), rh, rtol=1e-6)
    assert derived.relative_humidity(np.array([5.0]), np.array([5.0]))[0] == pytest.approx(100.0)


def ifs_extra(plane, nt):
    shape = (1, nt, *plane)
    return {
        "d2m": (np.full(shape, 0.0), "degC"),
        "precip_total": (np.full(shape, 1.0), "mm"),
        "gust10": (np.full(shape, 15.0), "m s-1"),
        "tcc": (np.full(shape, 80.0), "%"),
    }


def make_ifs_store(root):
    from test_point import LATS, LONS, NT

    path = make_store(root, RUN, extra=ifs_extra((LATS.size, LONS.size), NT))
    g = zarr.open_group(str(path), mode="a")["surface"]
    for name in ("r2", "rain", "gust_u10", "gust_v10"):
        del g[name]
    return path


def test_derive_humidity_from_dewpoint(tmp_path):
    path = make_ifs_store(tmp_path)
    g = zarr.open_group(str(path), mode="r")["surface"]
    raw = read_raw(g, "ifs", RUN, 45.2, 6.2)
    out = derive(raw)
    s = out.series
    expected = derived.relative_humidity(raw.series["t2m"], raw.series["d2m"])
    np.testing.assert_allclose(s["humidity"], expected, rtol=1e-5)
    assert "dewpoint" in s and "feels_like" in s
    assert s["wind_gust"][0] == pytest.approx(15.0)


def test_api_serves_ifs_with_ecmwf_attribution(tmp_path):
    make_store(tmp_path / "arome")
    make_ifs_store(tmp_path / "ifs")
    client = TestClient(create_app(Settings(data_dir=tmp_path, models=("arome", "ifs"))))
    models = client.get("/v1/models").json()
    assert [m["name"] for m in models["models"]] == ["arome", "ifs"]
    assert "Météo-France" in models["attribution"] and "ECMWF" in models["attribution"]
    assert "ECMWF" in models["models"][1]["attribution"]
    r = client.get("/v1/forecast/point", params={"lat": 45.2, "lon": 6.2, "model": "ifs"})
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "ifs"
    assert "European Centre for Medium-Range Weather Forecasts" in body["attribution"]
    assert "© 2026 ECMWF" in body["attribution"] and "CC BY 4.0" in body["attribution"]
    raw = client.get("/v1/raw/ifs/point", params={"lat": 45.2, "lon": 6.2}).json()
    assert "ECMWF" in raw["attribution"] and "d2m" in raw["variables"]
    arome = client.get("/v1/forecast/point", params={"lat": 45.2, "lon": 6.2}).json()
    assert "ECMWF" not in arome["attribution"]


def test_attribution_lists_each_provider_once():
    text = attribution(["arome", "arpege", "ifs"])
    assert text.count("Météo-France") == 1 and text.count("ECMWF)") == 1
    assert KNOWN_MODELS["ifs"].attribution(2027).count("© 2027 ECMWF") == 1


def test_ifs_alert_threshold_has_a_floor():
    assert max_age_for("arome", {}) == 12.0
    assert max_age_for("ifs", {}) == 18.0
    assert max_age_for("ifs", {"ALERT_MAX_AGE_HOURS": "24"}) == 24.0
    assert max_age_for("ifs", {"ALERT_MAX_AGE_HOURS_IFS": "10"}) == 10.0


def test_first_source_answering_404_decides(short_model):
    google = FakeMirror(SOURCES["google"], [])
    aws = FakeMirror(AWS, [0, 3, 6], slow_down=10**6)
    client = make_client([google, aws], short_model)
    assert not client.is_published(RUN)
    assert aws.requests == [] and client.down == set()


def test_three_hourly_gust_message_is_stored_as_gust10():
    from ingest.mf_paquets_zarr import IFS_VARIABLES, MessageMeta, _match

    # Keys of the real message at +96 h (run 2026-11-27 00z, paramId 228028).
    meta = MessageMeta("10fg3", "heightAboveGround", 10, "max", 96, "m s**-1")
    assert _match(meta, IFS_VARIABLES).name == "gust10"


# --------------------------------------------------------------------------- ensemble (IFS-ENS)

N_MEMBERS = 3


def as_member(msg: bytes, number: int) -> bytes:
    """The same message as perturbed member ``number`` (ensemble product template)."""
    gid = eccodes.codes_new_from_message(msg)
    try:
        instant = eccodes.codes_get(gid, "stepType") == "instant"
        eccodes.codes_set(gid, "productDefinitionTemplateNumber", 1 if instant else 11)
        eccodes.codes_set(gid, "number", number)
        return eccodes.codes_get_message(gid)
    finally:
        eccodes.codes_release(gid)


def member_messages(step: int, number: int) -> dict[str, bytes]:
    """Member ``number`` of one lead time: 2 m temperature shifted by the number, rain scaled."""
    msgs = step_messages(step)
    msgs.pop("z", None)  # enfo has no surface geopotential
    msgs["2t"] = hag("2t", full(273.15 + step + number), step, 2)
    msgs["tp"] = make_message(
        "tp", full(CUM_TP[step] * (1 + number)), end_step=step, step_type="accum"
    )
    return {p: as_member(m, number) for p, m in msgs.items()}


class FakeEnsMirror(FakeMirror):
    """``enfo ef`` with members 1..N (``number`` in the index) and the ``oper fc`` control."""

    def __init__(self, base: str, steps, *, members: int = N_MEMBERS, missing=frozenset()):
        super().__init__(base, [])
        for step in steps:
            if step in missing:
                continue
            url = IFS_ENS_025.file_url(base, RUN, step)
            blob, lines = b"", []
            for n in range(1, members + 1):
                for param, msg in member_messages(step, n).items():
                    lines.append(index_line(param, len(blob), len(msg), number=str(n)))
                    blob += msg
            self.files[url] = blob
            self.indexes[url.removesuffix(".grib2") + ".index"] = "\n".join(lines)
            ctl = IFS_ENS_CONTROL.file_url(base, RUN, step)
            blob, lines = b"", []
            for param, msg in step_messages(step).items():
                lines.append(index_line(param, len(blob), len(msg)))
                blob += msg
            self.files[ctl] = blob
            self.indexes[ctl.removesuffix(".grib2") + ".index"] = "\n".join(lines)


@pytest.fixture
def short_ens():
    from dataclasses import replace

    return replace(IFS_ENS_025, members=N_MEMBERS, max_lead_hours=6)


def test_ens_model_definition():
    assert MODELS["ifs-ens"] is IFS_ENS_025
    assert IFS_ENS_025.members == 50 and IFS_ENS_025.run_hours == (0, 12)
    assert IFS_ENS_025.file_url(ECMWF, RUN, 24).endswith(
        "/20261127/00z/ifs/0p25/enfo/20261127000000-24h-enfo-ef.grib2"
    )
    assert IFS_ENS_CONTROL.file_url(ECMWF, RUN, 24).endswith(
        "/20261127/00z/ifs/0p25/oper/20261127000000-24h-oper-fc.grib2"
    )
    assert len(IFS_ENS_025.steps(RUN)) == 59  # to +204 h
    # 59 lead times x 11 parameters x (50 members + control), plus the orography.
    assert "about 33100 messages" in estimate(IFS_ENS_025, RUN)


def test_select_wants_every_member_once():
    recs = [
        IndexRecord(p, "sfc", 100 * n + i, 1, number=n)
        for n in range(1, N_MEMBERS + 1)
        for i, p in enumerate(IFS_PARAMS)
    ]
    from dataclasses import replace

    model = replace(IFS_ENS_025, members=N_MEMBERS)
    assert len(select(recs, model, 24)) == N_MEMBERS * len(IFS_PARAMS)
    with pytest.raises(OpenDataError, match="not 3 member"):
        select([r for r in recs if not (r.param == "2t" and r.number == 2)], model, 24)
    with pytest.raises(OpenDataError, match="several"):
        select([*recs, recs[0]], model, 24)


def test_download_ens_run_stages_members_and_control(tmp_path, short_ens):
    mirror = FakeEnsMirror(ECMWF, [0, 3, 6])
    client = make_client([mirror], short_ens)
    now = datetime(2026, 11, 27, 11, tzinfo=UTC)
    assert client.latest_published_run(now) == RUN
    report = client.download_run(RUN, tmp_path)
    assert report.complete and report.fetched == 6
    # 11 parameters x 3 lead times for each member and the control, plus z.
    assert report.messages == (N_MEMBERS + 1) * 11 * 3 + 1
    stage = RunStage(tmp_path, RUN)
    manifest = stage.read_manifest()
    assert manifest["model"] == "ifs-ens" and manifest["grid"] == "0.25"
    assert manifest["packages"] == {
        "members": ["000H", "003H", "006H"],
        "control": ["000H", "003H", "006H"],
    }
    assert (stage.path / "members" / "003H.grib2").read_bytes().count(b"GRIB") == 33
    assert client.download_run(RUN, tmp_path).skipped == 6


def test_ens_run_with_a_missing_control_step_is_incomplete(tmp_path, short_ens):
    mirror = FakeEnsMirror(ECMWF, [0, 3, 6])
    del mirror.indexes[IFS_ENS_CONTROL.file_url(ECMWF, RUN, 3).removesuffix(".grib2") + ".index"]
    report = make_client([mirror], short_ens).download_run(RUN, tmp_path)
    assert not report.complete and [s for s, _ in report.failed] == [3]
    assert staged_runs(tmp_path) == []


def test_convert_ens_run(tmp_path, short_ens):
    raw = tmp_path / "raw" / "ifs-ens"
    make_client([FakeEnsMirror(ECMWF, [0, 3, 6])], short_ens).download_run(RUN, raw)
    profile = PROFILES["ifs-ens"]
    report = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        static_packages=profile.static_packages,
        required=profile.required,
        bbox=None,
        attrs=profile.attrs,
        spatial_chunk=profile.spatial_chunk,
    )
    assert report.steps == [0, 3, 6] and not report.missing
    root = zarr.open_group(str(report.path), mode="r")
    assert root.attrs["model"] == "ifs-ens"
    g = root["surface"]
    assert list(g["member"][:]) == [0, 1, 2, 3]
    t2m = g["t2m"]
    assert t2m.shape == (N_MEMBERS + 1, 3, NJ, NI)
    assert t2m.chunks == (N_MEMBERS + 1, 3, min(8, NJ), min(8, NI))
    # Member 0 is the control; member n is shifted by n degrees.
    assert t2m[:, 2, 0, 0] == pytest.approx([6.0, 7.0, 8.0, 9.0], abs=1e-3)
    # Rain since the run start -> per step, member by member.
    tp = g["precip_total"][:, :, 0, 0]
    assert np.isnan(tp[:, 0]).all()
    assert tp[0, 1:] == pytest.approx([2.0, 3.0], abs=1e-3)
    assert tp[2, 1:] == pytest.approx([6.0, 9.0], abs=1e-3)
    assert np.isnan(g["gust10"][:, 0, 0, 0]).all()
    assert g["orog"][0, 0] == pytest.approx(500.0, abs=0.01)


def test_convert_reports_a_member_missing_at_a_lead_time(tmp_path, short_ens):
    raw = tmp_path / "raw" / "ifs-ens"
    make_client([FakeEnsMirror(ECMWF, [0, 3, 6])], short_ens).download_run(RUN, raw)
    # Drop member 2's temperature at +6 h from the staged file.
    path = RunStage(raw, RUN).path / "members" / "006H.grib2"
    kept = []
    with path.open("rb") as f:
        while (gid := eccodes.codes_grib_new_from_file(f)) is not None:
            drop = (
                eccodes.codes_get(gid, "shortName") == "2t"
                and eccodes.codes_get(gid, "number") == 2
            )
            if not drop:
                kept.append(eccodes.codes_get_message(gid))
            eccodes.codes_release(gid)
    path.write_bytes(b"".join(kept))
    profile = PROFILES["ifs-ens"]
    report = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        required=frozenset(),
        bbox=None,
        attrs=profile.attrs,
        spatial_chunk=profile.spatial_chunk,
    )
    assert report.missing == {"t2m": [6]}


def test_api_lists_ifs_ens_with_ecmwf_attribution():
    info = KNOWN_MODELS["ifs-ens"]
    assert info.provider == "ecmwf" and info.resolution == "0.25°"
    assert attribution(["ifs", "ifs-ens"]).count("ECMWF)") == 1


def test_ens_alert_threshold_covers_two_runs_a_day():
    assert max_age_for("ifs-ens", {}) == 24.0
    assert max_age_for("ifs-ens", {"ALERT_MAX_AGE_HOURS_IFS_ENS": "30"}) == 30.0


# --------------------------------------------------------------------------- optional fields


def test_select_tolerates_an_optional_field_missing():
    recs = [IndexRecord(p, "sfc", i * 10, 10) for i, p in enumerate(IFS_01.params) if p != "sf"]
    assert {r.param for r in select(recs, IFS_01, 24)} == set(IFS_01.params) - {"sf"}
    assert lacking(recs, IFS_01, 24) == ["sf"]
    # Absent at +0 h is normal for an accumulation: not reported.
    z = IndexRecord("z", "sfc", 999, 10)
    assert lacking([*recs, z], IFS_01, 0) == []
    # The fields of the cluster distance stay required.
    for name in ("2t", "10u", "10v", "tp", "tcc", "lcc"):
        with pytest.raises(OpenDataError, match=name):
            select([r for r in recs if r.param != name], IFS_01, 24)


def test_run_without_snow_is_staged_and_converted(tmp_path, short_model, caplog):
    # As the 2026-11-30 18z oper run: no sf at any lead time.
    raw = tmp_path / "raw"
    client = make_client([FakeMirror(AWS, [0, 3, 6], drop={"sf"})], short_model)
    with caplog.at_level("WARNING", logger="ingest.ecmwf_opendata"):
        report = client.download_run(RUN, raw)
    assert report.ok and report.complete
    assert report.lacking == {"sf": [3, 6]}
    assert sum("sf absent" in r.getMessage() for r in caplog.records) == 1
    profile = PROFILES["ifs"]
    out = convert_run(
        raw,
        RUN,
        tmp_path / "zarr",
        variables=profile.variables,
        static_packages=profile.static_packages,
        required=profile.required,
        bbox=None,
        attrs=profile.attrs,
    )
    assert "snow" not in out.variables and "precip_total" in out.variables


# --------------------------------------------------------------------------- fallback

RUN_06 = datetime(2026, 11, 27, 6, tzinfo=UTC)
NOW_06 = datetime(2026, 11, 27, 17, tzinfo=UTC)  # candidates 12z (absent), 06z, 00z, 18z


def broken_06z(mirror: FakeMirror) -> FakeMirror:
    """The 06z index at +3 h lacks the precipitation (a required field)."""
    url = IFS_01.file_url(mirror.base, RUN_06, 3).removesuffix(".grib2") + ".index"
    mirror.indexes[url] = "\n".join(
        line for line in mirror.indexes[url].splitlines() if '"tp"' not in line
    )
    return mirror


def test_broken_newest_run_falls_back_to_the_previous(tmp_path, short_model):
    mirror = broken_06z(FakeMirror(AWS, [0, 3, 6], runs=(RUN, RUN_06)))
    client = make_client([mirror], short_model)
    report = client.fetch_latest(tmp_path, now=NOW_06)
    assert report.run == RUN and report.complete and report.ok
    assert report.newer_failed == [RUN_06]
    assert staged_runs(tmp_path) == [RUN]
    # Next tick: the 06z is tried again, the 00z is found staged, nothing older asked.
    mirror.requests.clear()
    again = client.fetch_latest(tmp_path, now=NOW_06)
    assert again.run == RUN and again.fetched == 0 and again.newer_failed == [RUN_06]
    assert not any("20261126" in u for u, _ in mirror.requests)


def test_every_run_broken_reports_the_newest(tmp_path, short_model):
    mirror = FakeMirror(AWS, [0, 3, 6], runs=(RUN, RUN_06), missing={3})
    report = make_client([mirror], short_model).fetch_latest(tmp_path, now=NOW_06)
    assert report.run == RUN_06 and not report.ok and not report.complete
