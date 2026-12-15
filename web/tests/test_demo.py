"""Demo data (web.demo) served by the site: every route works on it."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from api.app import Settings
from api.app import create_app as create_api
from web import demo
from web.app import WEB_DIR, create_app
from web.places import PlaceIndex

NOW = datetime(2026, 12, 15, 16, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def demo_dir(tmp_path_factory):
    root = tmp_path_factory.mktemp("demo") / "demo-data"
    assert demo.build(root, now=NOW) == datetime(2026, 12, 15, tzinfo=UTC)
    return root


@pytest.fixture(scope="module")
def client(demo_dir):
    models = tuple(m.name for m in demo.MODELS)
    api = create_api(Settings(data_dir=demo_dir, models=models, clock=lambda: NOW))
    places = PlaceIndex.load(demo_dir / "places" / "places.json.gz")
    return TestClient(create_app(api=api, places=places, web_dir=WEB_DIR))


def test_stale_after_midnight(demo_dir):
    assert not demo.is_stale(demo_dir, now=NOW)
    assert demo.is_stale(demo_dir, now=datetime(2026, 12, 16, 0, 5, tzinfo=UTC))
    assert demo.is_stale(demo_dir.with_name("absent"), now=NOW)


def test_pages_and_places(client):
    r = client.get("/prevision/chambery/73000")
    assert r.status_code == 200 and "Chambéry" in r.text
    assert client.get("/places/search", params={"q": "gen"}).json()["places"][0]["slug"] == "geneve"


def test_models_and_forecast(client):
    models = client.get("/v1/models").json()["models"]
    assert [m["name"] for m in models] == [m.name for m in demo.MODELS]
    assert all(m["run"] == "2026-12-15T00:00:00Z" for m in models)
    body = client.get("/v1/forecast/point", params={"lat": 45.92, "lon": 6.87}).json()
    temperature = body["variables"]["temperature"]
    values = temperature["values"] if isinstance(temperature, dict) else temperature
    assert -30 < min(values) < max(values) < 30
    assert "cloud_total" in body["variables"]


def test_clusters_show_a_second_scenario(client):
    r = client.get("/v1/clusters/point", params={"lat": 48.85, "lon": 2.35, "tz": "Europe/Paris"})
    assert r.status_code == 200
    body = r.json()
    assert body["unavailable_models"] == []
    first = body["windows"][0]
    assert len(first["models"]) == len(demo.MODELS)
    # The late front of part of each ensemble: the main scenario is far from certain.
    assert first["clusters"][first["most_likely"]]["probability"] < 0.9
