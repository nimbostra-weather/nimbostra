"""Tests for ``GET /v1/clusters/point`` on small synthetic ensemble stores."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_clusters import RUN, H, _store

from api.app import Settings, create_app
from clusters.config import ClusterConfig

PARAMS = {"lat": 45.5, "lon": 6.5}


def _app(tmp_path, models=("pearp", "ifs-ens"), *, now=RUN + 1 * H, cfg=None):
    rng = np.random.default_rng(5)
    if "pearp" in models:
        _store(tmp_path, "pearp", 35, list(range(55)), t2m_by_member=rng.normal(3, 1, 35))
    if "ifs-ens" in models:
        leads = list(range(0, 55, 3))
        _store(tmp_path, "ifs-ens", 51, leads, t2m_by_member=rng.normal(3, 1, 51))
    clock = {"now": now}
    settings = Settings(
        data_dir=tmp_path,
        models=("pearp", "ifs-ens", "arome"),
        clusters=cfg or ClusterConfig(),
        clock=lambda: clock["now"],
    )
    return TestClient(create_app(settings)), clock


@pytest.fixture
def client(tmp_path):
    return _app(tmp_path)[0]


def test_clusters_point(client):
    r = client.get("/v1/clusters/point", params={**PARAMS, "alt": 800})
    assert r.status_code == 200
    body = r.json()
    assert body["members"] == 86
    assert [m["model"] for m in body["models"]] == ["pearp", "ifs-ens"]
    assert body["unavailable_models"] == [{"model": "arome", "reason": "no published run"}]
    assert body["elevation"] == {"target": 800.0, "source": "user"}
    assert body["window"]["start"] == "2026-12-03T03:00:00Z"
    # Hourly from the next full hour to midnight UTC at the end of tomorrow.
    hourly = body["hourly"]
    assert hourly["times"][0] == "2026-12-03T01:00:00Z"
    assert hourly["times"][-1] == "2026-12-05T00:00:00Z"
    assert hourly["timezone"] == "UTC"
    total = sum(c["probability"] for c in body["clusters"])
    assert total == pytest.approx(1.0, abs=0.01)
    best = body["clusters"][body["most_likely"]]
    assert len(best["series"]["temperature"]["values"]) == len(body["times"])
    assert len(best["hourly"]["series"]["temperature"]["values"]) == len(hourly["times"])
    assert "ECMWF" in body["attribution"] and "Météo-France" in body["attribution"]
    assert set(body["timing"]) == {"read_ms", "align_ms", "cluster_ms", "summary_ms", "total_ms"}
    assert r.headers["server-timing"].startswith("read;dur=")
    assert r.headers["cache-control"].startswith("public")


def test_clusters_timezone_moves_the_hourly_limit(client):
    body = client.get("/v1/clusters/point", params={**PARAMS, "tz": "Europe/Paris"}).json()
    # Midnight in Paris at the end of tomorrow is 23:00 UTC.
    assert body["hourly"]["times"][-1] == "2026-12-04T23:00:00Z"
    assert body["hourly"]["timezone"] == "Europe/Paris"
    r = client.get("/v1/clusters/point", params={**PARAMS, "tz": "Mars/Olympus"})
    assert r.status_code == 422 and "fuseau" in r.json()["detail"]


def test_clusters_model_selection(client):
    body = client.get("/v1/clusters/point", params={**PARAMS, "models": "pearp"}).json()
    assert [m["model"] for m in body["models"]] == ["pearp"]
    assert body["members"] == 35 and body["unavailable_models"] == []
    assert "ECMWF" not in body["attribution"]
    r = client.get("/v1/clusters/point", params={**PARAMS, "models": "pearp,icon"})
    assert r.status_code == 404


def test_clusters_errors(tmp_path):
    client, _ = _app(tmp_path)
    r = client.get("/v1/clusters/point", params={"lat": 48.8, "lon": 2.3})
    assert r.status_code == 422 and "hors du domaine" in r.json()["detail"]
    r = client.get("/v1/clusters/point", params={**PARAMS, "models": "arome"})
    assert r.status_code == 503
    # Requested hours beyond every run: no model covers the window.
    late, _ = _app(tmp_path / "late", now=RUN + 40 * H)
    r = late.get("/v1/clusters/point", params=PARAMS)
    assert r.status_code == 503 and "clusters impossibles" in r.json()["detail"]


def test_clusters_etag_follows_hour_and_query(tmp_path):
    client, clock = _app(tmp_path)
    first = client.get("/v1/clusters/point", params=PARAMS)
    etag = first.headers["etag"]
    again = client.get("/v1/clusters/point", params=PARAMS, headers={"If-None-Match": etag})
    assert again.status_code == 304 and "server-timing" not in again.headers
    clock["now"] = RUN + 1 * H - 0.5 * H  # same next full hour
    assert client.get("/v1/clusters/point", params=PARAMS).headers["etag"] == etag
    clock["now"] = RUN + 2 * H  # the hourly series starts one hour later
    assert client.get("/v1/clusters/point", params=PARAMS).headers["etag"] != etag
    other = client.get("/v1/clusters/point", params={**PARAMS, "tz": "Europe/Paris"})
    assert other.headers["etag"] != etag


def test_clusters_etag_follows_config(tmp_path):
    a, _ = _app(tmp_path / "a")
    b, _ = _app(tmp_path / "b", cfg=ClusterConfig(central_radius=3.0))
    ea = a.get("/v1/clusters/point", params=PARAMS).headers["etag"]
    eb = b.get("/v1/clusters/point", params=PARAMS).headers["etag"]
    assert ea != eb
