"""Tests for the freshness and disk checks, alerts, /v1/health and the deploy files."""

from __future__ import annotations

import importlib
import json
import re
import shutil
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_point import RUN, make_store

from api.app import Settings, create_app
from ingest.health import (
    DiskUsage,
    check_disk,
    check_freshness,
    configured_models,
    disk_thresholds,
    main,
    max_age_for,
    send_alert,
)

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def _disk_never_full(monkeypatch):
    """Keep the freshness tests independent of the test machine's disk."""
    monkeypatch.setattr(
        shutil, "disk_usage", lambda p: Usage(1000 * 10**9, 100 * 10**9, 900 * 10**9)
    )


def _fake_disk(monkeypatch, used_percent: float, total_gb: float = 1000):
    used = int(total_gb * used_percent / 100 * 10**9)
    total = int(total_gb * 10**9)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(total, used, total - used))


def test_fresh_and_stale(tmp_path):
    make_store(tmp_path)
    fresh = check_freshness(tmp_path, now=RUN + timedelta(hours=5))
    assert fresh.ok and fresh.age_hours == pytest.approx(5.0)
    assert "à jour" in fresh.message()
    stale = check_freshness(tmp_path, now=RUN + timedelta(hours=13))
    assert not stale.ok and "en retard" in stale.message()


@pytest.mark.parametrize(
    "run_text",
    ["2026-11-27T06:00:00Z", "2026-11-27T06:00:00+00:00", "2026-11-27T07:00:00+01:00"],
)
def test_freshness_accepts_z_and_offset_runs(tmp_path, run_text):
    # AROME-PE wrote latest.json with isoformat() ("+00:00"): it crashed /v1/health.
    (tmp_path / "latest.json").write_text(json.dumps({"run": run_text, "path": "x.zarr"}))
    f = check_freshness(tmp_path, "arome-pe", now=RUN + timedelta(hours=5))
    assert f.run == RUN and f.age_hours == pytest.approx(5.0)


def test_unreadable_run_is_not_ok(tmp_path):
    (tmp_path / "latest.json").write_text(json.dumps({"run": "pas une date", "path": "x"}))
    f = check_freshness(tmp_path, "arome-pe")
    assert not f.ok and f.run is None


def test_no_run_is_not_ok(tmp_path):
    f = check_freshness(tmp_path)
    assert not f.ok and f.run is None and "aucun run" in f.message()


def test_send_alert_posts_text():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content.decode())
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert send_alert("arome : en retard", "https://example.invalid/topic", http)
    assert seen == ["arome : en retard"]
    assert not send_alert("no url", None)


def test_send_alert_failure_is_not_fatal():
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert not send_alert("x", "https://example.invalid/topic", http)


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    make_store(tmp_path / "arome", datetime.now(UTC).replace(minute=0, second=0, microsecond=0))
    monkeypatch.setenv("NIMBOSTRA_MODELS", "arome")
    assert main(["check", "--data", str(tmp_path)]) == 0
    assert main(["check", "--data", str(tmp_path / "empty"), "--notify"]) == 1
    assert main(["alert", "échec de test"]) == 0
    assert "aucun run" in capsys.readouterr().out


def test_configured_models():
    assert configured_models({}) == ("arome", "arpege")
    assert configured_models({"NIMBOSTRA_MODELS": " arome , "}) == ("arome",)
    assert configured_models({"NIMBOSTRA_MODELS": ""}) == ("arome", "arpege")


def test_cli_checks_every_model_and_alerts_once(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NIMBOSTRA_MODELS", raising=False)
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    sent = []
    monkeypatch.setattr("ingest.health.send_alert", lambda text, url: sent.append(text))
    make_store(tmp_path / "arome", datetime.now(UTC).replace(minute=0, second=0, microsecond=0))
    assert main(["check", "--data", str(tmp_path), "--notify"]) == 1
    out = capsys.readouterr().out
    assert "arome : dernier run" in out and "arpege : aucun run" in out
    assert len(sent) == 1 and "arpege" in sent[0] and "arome" not in sent[0]
    assert main(["check", "--data", str(tmp_path), "--model", "arome"]) == 0


def test_health_endpoint(tmp_path, monkeypatch):
    monkeypatch.delenv("ALERT_MAX_AGE_HOURS", raising=False)
    client = TestClient(create_app(Settings(data_dir=tmp_path)))
    r = client.get("/v1/health")
    assert r.status_code == 503 and r.json()["status"] == "stale"
    make_store(tmp_path / "arome", datetime.now(UTC) - timedelta(hours=2))
    r = client.get("/v1/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.json()["models"]["arome"]["age_hours"] == pytest.approx(2.0, abs=0.1)
    assert r.headers["cache-control"] == "no-store"


def test_deploy_units_point_to_real_modules():
    units = list((DEPLOY / "systemd").glob("*.service"))
    assert units
    modules = set()
    for unit in units:
        text = unit.read_text()
        modules |= set(re.findall(r"python -m ([\w.]+)", text))
        assert re.search(r"uvicorn (api|web)\.app:app", text) or "python -m" in text
    assert modules == {
        "ingest.mf_paquets_fetch",
        "ingest.mf_paquets_convert",
        "ingest.ecmwf_fetch",
        "ingest.noaa_fetch",
        "ingest.arome_pe",
        "ingest.pearp_fetch",
        "ingest.icon_fetch",
        "ingest.icon_convert",
        "ingest.health",
    }
    for name in modules:
        assert hasattr(importlib.import_module(name), "main")
    for timer in (DEPLOY / "systemd").glob("*.timer"):
        assert (timer.with_suffix(".service")).exists()


def test_deploy_files_hold_no_secret_or_address():
    for path in DEPLOY.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert not re.search(
                r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text.replace("127.0.0.1", "")
            ), path
            assert "API_KEY=" not in text and "APPLICATION_ID=" not in text, path


def test_disk_levels(tmp_path, monkeypatch):
    for percent, level in ((50, "ok"), (80, "warning"), (89.9, "warning"), (90, "critical")):
        _fake_disk(monkeypatch, percent)
        d = check_disk(tmp_path)
        assert d.level == level and d.used_percent == pytest.approx(percent)
        assert d.ok is (level == "ok")
    assert "critique" in d.message() and "100.0 Go libres" in d.message()


def test_disk_percent_matches_df():
    # ext4 reserves blocks for root: used + free < total, df divides by used + free.
    d = DiskUsage(total_bytes=1000, used_bytes=760, free_bytes=190)
    assert d.used_percent == pytest.approx(80.0) and d.level == "warning"
    assert DiskUsage(0, 0, 0).level == "critical"


def test_disk_missing_path_uses_parent(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(shutil, "disk_usage", lambda p: seen.append(p) or Usage(10, 1, 9))
    check_disk(tmp_path / "not" / "yet")
    assert seen == [tmp_path]


def test_disk_thresholds():
    assert disk_thresholds({}) == (80.0, 90.0)
    assert disk_thresholds({"DISK_WARN_PERCENT": "70", "DISK_CRIT_PERCENT": "85"}) == (70.0, 85.0)
    assert disk_thresholds({"DISK_WARN_PERCENT": ""}) == (80.0, 90.0)
    with pytest.raises(ValueError):
        disk_thresholds({"DISK_WARN_PERCENT": "95", "DISK_CRIT_PERCENT": "90"})


def test_cli_alerts_on_disk(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NIMBOSTRA_MODELS", "arome")
    monkeypatch.delenv("DISK_WARN_PERCENT", raising=False)
    monkeypatch.delenv("DISK_CRIT_PERCENT", raising=False)
    sent = []
    monkeypatch.setattr("ingest.health.send_alert", lambda text, url: sent.append(text))
    make_store(tmp_path / "arome", datetime.now(UTC).replace(minute=0, second=0, microsecond=0))
    assert main(["check", "--data", str(tmp_path), "--notify"]) == 0
    assert "disque : 10.0 % utilisé" in capsys.readouterr().out and not sent
    _fake_disk(monkeypatch, 85)
    assert main(["check", "--data", str(tmp_path), "--notify"]) == 1
    assert len(sent) == 1 and "disque : 85.0 %" in sent[0] and "arome" not in sent[0]


def test_health_endpoint_disk(tmp_path, monkeypatch):
    monkeypatch.delenv("ALERT_MAX_AGE_HOURS", raising=False)
    monkeypatch.delenv("DISK_WARN_PERCENT", raising=False)
    monkeypatch.delenv("DISK_CRIT_PERCENT", raising=False)
    make_store(tmp_path / "arome", datetime.now(UTC) - timedelta(hours=2))
    client = TestClient(create_app(Settings(data_dir=tmp_path)))
    r = client.get("/v1/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.json()["disk"] == {
        "status": "ok",
        "used_percent": 10.0,
        "free_gb": 900.0,
        "total_gb": 1000.0,
        "warn_percent": 80.0,
        "crit_percent": 90.0,
    }
    _fake_disk(monkeypatch, 82)
    r = client.get("/v1/health")
    assert r.status_code == 200 and r.json()["status"] == "warning"
    _fake_disk(monkeypatch, 95)
    r = client.get("/v1/health")
    assert r.status_code == 503 and r.json()["status"] == "critical"
    assert str(tmp_path) not in r.text


def test_health_endpoint_stale_beats_disk_warning(tmp_path, monkeypatch):
    _fake_disk(monkeypatch, 85)
    client = TestClient(create_app(Settings(data_dir=tmp_path)))
    r = client.get("/v1/health")
    assert r.status_code == 503 and r.json()["status"] == "stale"
    assert r.json()["disk"]["status"] == "warning"


def test_arome_pe_alert_threshold():
    assert max_age_for("arome-pe", {}) == 26.0
    assert max_age_for("arome-pe", {"ALERT_MAX_AGE_HOURS": "30"}) == 30.0
    assert max_age_for("arome-pe", {"ALERT_MAX_AGE_HOURS_AROME_PE": "20"}) == 20.0
