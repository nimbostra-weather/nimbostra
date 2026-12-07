"""Site pages and place routes (web.app) on a synthetic place index."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_build_places import make_cache

from api.app import Settings
from api.app import create_app as create_api
from web.app import WEB_DIR, create_app
from web.build_places import load_places, write_index
from web.places import PlaceIndex


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("places")
    path = tmp / "places.json.gz"
    write_index(path, load_places(make_cache(tmp), ["FR", "CH"]))
    return PlaceIndex.load(path)


@pytest.fixture
def client(tmp_path, index):
    api = create_api(Settings(data_dir=tmp_path))
    return TestClient(create_app(api=api, places=index, web_dir=WEB_DIR))


def test_index_search(index):
    assert [p.name for p in index.search("cham")] == ["Chambéry", "Chambéry"]
    assert [p.name for p in index.search("GENF")] == []  # German name not kept
    assert [p.name for p in index.search("genev")] == ["Genève"]  # Geneva and Genève: once
    assert [p.name for p in index.search("geneva")] == ["Genève"]
    assert index.search("   ") == []
    assert len(index.search("a", limit=1)) == 1


def test_index_nearest_and_urls(index):
    place, km = index.nearest(45.57, 5.92)
    assert place.name == "Chambéry" and km < 1
    assert index.nearest(41.0, -6.0) is None
    assert index.by_url("annecy", "74000")[1] is True
    assert index.by_url("annecy", "74960")[1] is False  # other postal code
    assert index.by_url("annecy", "73000") is None


def test_forecast_page(client):
    r = client.get("/prevision/chambery/73000")
    assert r.status_code == 200
    assert "<title>Prévisions Chambéry (73000) · Nimbostra</title>" in r.text
    assert '"lat": 45.566' in r.text
    assert "GeoNames" in r.text  # attribution in the footer
    assert r.headers["cache-control"] == "no-cache"


def test_forecast_page_redirects_to_canonical(client):
    for url in ("/prevision/annecy/74960", "/prevision/Chambéry/73000", "/prevision/geneve/CH"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 301, url
    assert (
        client.get("/prevision/annecy/74960", follow_redirects=False).headers["location"]
        == "/prevision/annecy/74000"
    )


def test_unknown_page_is_html_404(client):
    r = client.get("/prevision/nulle-part/00000")
    assert r.status_code == 404 and "Page introuvable" in r.text
    r = client.get("/pas/une/page")
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]


def test_places_routes(client):
    r = client.get("/places/search", params={"q": "saint jo"})
    assert r.status_code == 200
    (place,) = r.json()["places"]
    assert place["url"] == "/prevision/saint-jorioz/74410"
    r = client.get("/places/nearest", params={"lat": 46.2, "lon": 6.14})
    assert r.json()["place"]["name"] == "Genève"
    assert client.get("/places/search").status_code == 422


def test_api_is_served_by_the_site(client):
    r = client.get("/v1/models")
    # No run published in this test: the model is listed without one.
    assert r.status_code == 200 and r.json()["models"][0]["run"] is None
    r = client.get("/v1/raw/inconnu/point", params={"lat": 45, "lon": 5})
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")


def test_without_index(tmp_path):
    api = create_api(Settings(data_dir=tmp_path))
    client = TestClient(create_app(api=api, places=None, web_dir=WEB_DIR))
    assert client.get("/").status_code == 200
    assert client.get("/places/search", params={"q": "x"}).status_code == 503
    assert client.get("/prevision/chambery/73000").status_code == 404
