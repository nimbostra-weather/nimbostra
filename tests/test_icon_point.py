"""Point reading on an unstructured ICON grid: nearest cells, edge exclusion, API."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest
import zarr
from fastapi.testclient import TestClient
from test_point import make_store

from api.app import Settings, create_app
from clusters.engine import read_models
from point.cells import CellIndex, haversine_km
from point.reader import (
    MIN_EDGE_KM,
    OutOfDomain,
    PointRequest,
    RunStore,
    derive,
    make_cell_stencil,
    read_many,
    read_raw,
)

RUN = datetime(2026, 12, 5, 18, tzinfo=UTC)
NT = 3
WEST = 2.0  # western edge of the synthetic domain
KM_PER_DEG_LON = 111.195 * np.cos(np.radians(45.5))


def make_cells(seed: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """Staggered rows of cells (~2 km apart) over 45-46 N, 2-3 E, in shuffled order."""
    lats, lons = [], []
    for k, lat in enumerate(np.arange(45.0, 46.0001, 0.02)):
        offset = 0.0125 if k % 2 else 0.0
        for lon in np.arange(WEST + offset, 3.0001, 0.025):
            lats.append(lat)
            lons.append(lon)
    order = np.random.default_rng(seed).permutation(len(lats))
    return np.array(lats)[order], np.array(lons)[order]


def t2m_of(lat, lon):
    return 10 + 100 * (np.asarray(lat) - 45) + 10 * (np.asarray(lon) - 2)


def make_icon_store(root, run=RUN, *, edge=True, chunk=64):
    """Store with the layout of ingest.icon_zarr (surface group, member/time/cell)."""
    lat, lon = make_cells()
    n = lat.size
    path = root / f"{run.strftime('%Y%m%dT%HZ')}.zarr"
    top = zarr.open_group(str(path), mode="w", zarr_format=3)
    top.attrs.update({"model": "icon-d2", "grid_type": "unstructured"})
    g = top.create_group("surface")
    for name, values, dims in (
        ("member", np.zeros(1, "int16"), ["member"]),
        ("time", np.arange(NT, dtype="int32") * 3600, ["time"]),
        ("cell", np.arange(n, dtype="int32") * 7, ["cell"]),
        ("lat", lat, ["cell"]),
        ("lon", lon, ["cell"]),
    ):
        a = g.create_array(name, shape=values.shape, dtype=values.dtype, dimension_names=dims)
        a[...] = values
    shape = (1, NT, n)
    t = np.broadcast_to(t2m_of(lat, lon), shape) + np.arange(NT)[None, :, None]
    fields = {
        "t2m": (t, "degC"),
        "r2": (np.full(shape, 60.0), "%"),
        "u10": (np.full(shape, 3.0), "m s-1"),
        "v10": (np.full(shape, 4.0), "m s-1"),
        "gust10": (np.full(shape, 9.0), "m s-1"),
        "precip_total": (np.stack([np.full(n, v) for v in (np.nan, 1.0, 0.0)])[None], "mm"),
        "snow": (np.stack([np.full(n, v) for v in (np.nan, 0.0, 0.0)])[None], "mm"),
        "lcc": (np.full(shape, 40.0), "%"),
        "tcc": (np.full(shape, 80.0), "%"),
    }
    for name, (values, units) in fields.items():
        a = g.create_array(
            name,
            shape=shape,
            dtype="float32",
            chunks=(1, NT, chunk),
            fill_value=np.nan,
            dimension_names=["member", "time", "cell"],
        )
        a[...] = np.asarray(values, dtype="float32")
        a.attrs["units"] = units
    statics = {"orog": (np.full(n, 500.0), "m")}
    if edge:
        statics["edge_distance"] = ((lon - WEST) * KM_PER_DEG_LON, "km")
    for name, (values, units) in statics.items():
        a = g.create_array(
            name,
            shape=(n,),
            dtype="float32",
            chunks=(chunk,),
            fill_value=np.nan,
            dimension_names=["cell"],
        )
        a[...] = values.astype("float32")
        a.attrs["units"] = units
    (root / "latest.json").write_text(
        json.dumps({"run": run.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": path.name})
    )
    return path, lat, lon


# --------------------------------------------------------------------------- cell index


def test_cell_index_matches_brute_force():
    lat, lon = make_cells()
    index = CellIndex(lat, lon)
    rng = np.random.default_rng(1)
    for qlat, qlon in zip(rng.uniform(44.9, 46.1, 200), rng.uniform(1.9, 3.1, 200), strict=True):
        idx, d = index.nearest(qlat, qlon, 4, 5.0)
        all_d = haversine_km(qlat, qlon, lat, lon)
        expected = np.sort(all_d[all_d <= 5.0])[:4]
        np.testing.assert_allclose(d, expected, atol=1e-9)
        np.testing.assert_allclose(all_d[idx], d, atol=1e-9)


def test_cell_index_far_point_and_empty_index():
    lat, lon = make_cells()
    idx, d = CellIndex(lat, lon).nearest(50.0, 8.0, 4, 5.0)
    assert idx.size == 0 and d.size == 0
    idx, _ = CellIndex(np.zeros(0), np.zeros(0)).nearest(45.0, 2.0, 4, 5.0)
    assert idx.size == 0


def test_cell_stencil_weights_and_edge():
    lat, lon = make_cells()
    index = CellIndex(lat, lon)
    edge = (lon - WEST) * KM_PER_DEG_LON
    s = make_cell_stencil(index, edge, 45.51, 2.51)
    assert s.cells.size == 4 and np.all(np.diff(s.cells) > 0)
    assert s.weights.sum() == pytest.approx(1.0)
    assert s.distance_km < 2.0 and s.edge_km == pytest.approx(39.5, abs=2)
    # On a cell centre: that cell only.
    k = int(np.argmax(edge))
    s = make_cell_stencil(index, edge, float(lat[k]), float(lon[k]))
    assert s.weights.max() == 1.0
    with pytest.raises(OutOfDomain, match="edge"):
        make_cell_stencil(index, edge, 45.5, 2.1)  # ~8 km from the edge
    with pytest.raises(OutOfDomain, match="no model cell"):
        make_cell_stencil(index, edge, 45.5, 1.5)
    # NaN edge distance: refused rather than served blindly.
    with pytest.raises(OutOfDomain):
        make_cell_stencil(index, np.full(lat.size, np.nan), 45.5, 2.5)


# --------------------------------------------------------------------------- reading


def test_read_on_cell_centre_is_exact(tmp_path):
    _path, lat, lon = make_icon_store(tmp_path)
    store = RunStore(tmp_path, "icon-d2")
    run, p = store.latest()
    k = int(np.argmin(np.abs(lat - 45.5) + np.abs(lon - 2.5)))
    data = read_raw(store.open(p), "icon-d2", run, float(lat[k]), float(lon[k]))
    np.testing.assert_allclose(data.series["t2m"], t2m_of(lat[k], lon[k]) + np.arange(NT), 1e-4)
    assert data.static["orog"] == pytest.approx(500.0)
    assert (data.grid_lat, data.grid_lon) == (pytest.approx(lat[k]), pytest.approx(lon[k]))
    assert "edge_distance" not in data.static and "lat" not in data.series


def test_read_interpolates_between_cells(tmp_path):
    make_icon_store(tmp_path)
    store = RunStore(tmp_path, "icon-d2")
    run, p = store.latest()
    opened = store.open(p)
    qlat, qlon = 45.507, 2.613
    data = read_raw(opened, "icon-d2", run, qlat, qlon)
    s = make_cell_stencil(opened.cells, opened.edge, qlat, qlon)
    around = t2m_of(opened.cells.lats[s.cells], opened.cells.lons[s.cells])
    assert around.min() <= data.series["t2m"][0] <= around.max()
    # Close to the linear field (cells ~2 km apart).
    assert data.series["t2m"][0] == pytest.approx(float(t2m_of(qlat, qlon)), abs=1.0)
    nearest = read_raw(opened, "icon-d2", run, qlat, qlon, method="nearest")
    assert nearest.series["t2m"][0] == pytest.approx(
        float(t2m_of(nearest.grid_lat, nearest.grid_lon)), abs=1e-3
    )
    assert data.meta["grid_distance_km"] < 2.0
    assert data.meta["domain_edge_km"] > MIN_EDGE_KM


def test_variable_selection_and_out_of_domain(tmp_path):
    make_icon_store(tmp_path)
    store = RunStore(tmp_path, "icon-d2")
    run, p = store.latest()
    data = read_raw(store.open(p), "icon-d2", run, 45.5, 2.5, variables=["t2m"])
    assert set(data.series) == {"t2m"} and "orog" in data.static
    with pytest.raises(KeyError):
        read_raw(store.open(p), "icon-d2", run, 45.5, 2.5, variables=["edge_distance"])
    with pytest.raises(OutOfDomain):
        read_raw(store.open(p), "icon-d2", run, 45.5, 2.1)


def test_open_run_leaves_edge_distance_on_disk(tmp_path):
    make_icon_store(tmp_path, chunk=16)
    store = RunStore(tmp_path, "icon-d2")
    _, p = store.latest()
    opened = store.open(p)
    assert isinstance(opened.edge, zarr.Array)  # read per point, not at open
    assert "edge_distance" not in opened.arrays


def test_store_without_edge_distance_reads_up_to_the_edge(tmp_path):
    make_icon_store(tmp_path, edge=False)
    store = RunStore(tmp_path, "icon-d2")
    run, p = store.latest()
    data = read_raw(store.open(p), "icon-d2", run, 45.5, 2.01)
    assert "domain_edge_km" not in data.meta


def test_derive_keeps_grid_meta(tmp_path):
    make_icon_store(tmp_path)
    store = RunStore(tmp_path, "icon-d2")
    run, p = store.latest()
    raw = read_raw(store.open(p), "icon-d2", run, 45.5, 2.5)
    f = derive(raw, elevation=600.0)
    assert f.meta["elevation"] == {"model": 500.0, "target": 600.0, "source": "user"}
    assert "domain_edge_km" in f.meta
    np.testing.assert_allclose(f.series["temperature"], raw.series["t2m"] - 0.65, atol=1e-3)
    assert f.series["cloud_total"][0] == pytest.approx(80.0)
    assert f.series["wind_gust"][0] == pytest.approx(9.0)


def test_read_many_mixes_regular_and_unstructured(tmp_path):
    make_store(tmp_path / "arome")
    make_icon_store(tmp_path / "icon-d2")
    a = RunStore(tmp_path / "arome", "arome")
    i = RunStore(tmp_path / "icon-d2", "icon-d2")
    ra, pa = a.latest()
    ri, pi = i.latest()
    out = read_many(
        [
            PointRequest(a.open(pa), "arome", ra, 45.3, 6.3),
            PointRequest(i.open(pi), "icon-d2", ri, 45.5, 2.5),
            PointRequest(i.open(pi), "icon-d2", ri, 45.5, 2.1),
        ]
    )
    assert out[0].model == "arome" and out[1].model == "icon-d2"
    assert isinstance(out[2], OutOfDomain)


def test_clusters_read_reports_icon_out_of_domain(tmp_path):
    make_icon_store(tmp_path / "icon-d2")
    stores = {"icon-d2": RunStore(tmp_path / "icon-d2", "icon-d2")}
    reads, errors = read_models(stores, 45.5, 2.5)
    assert [r.model for r in reads] == ["icon-d2"] and not errors
    reads, errors = read_models(stores, 45.5, 2.1)
    assert not reads and isinstance(errors["icon-d2"], OutOfDomain)


# --------------------------------------------------------------------------- API


@pytest.fixture
def client(tmp_path):
    make_icon_store(tmp_path / "icon-d2")
    return TestClient(create_app(Settings(data_dir=tmp_path, models=("icon-d2",))))


def test_api_models_lists_icon_domain(client):
    r = client.get("/v1/models")
    assert r.status_code == 200
    m = r.json()["models"][0]
    assert m["name"] == "icon-d2" and m["run"] == "2026-12-05T18:00:00Z"
    d = m["domain"]
    assert d["grid"] == "unstructured" and d["min_edge_km"] == MIN_EDGE_KM
    assert d["lat_min"] == pytest.approx(45.0) and d["lon_max"] == pytest.approx(3.0, abs=0.02)
    assert "edge_distance" not in m["variables"] and "cell" not in m["variables"]
    assert "Deutscher Wetterdienst" in r.json()["attribution"]


def test_api_raw_and_forecast_point(client):
    r = client.get("/v1/raw/icon-d2/point", params={"lat": 45.5, "lon": 2.5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == "icon-d2" and "CC BY 4.0" in body["attribution"]
    assert len(body["variables"]["t2m"]["values"]) == NT
    assert body["domain_edge_km"] > MIN_EDGE_KM
    r = client.get("/v1/forecast/point", params={"lat": 45.5, "lon": 2.5, "model": "icon-d2"})
    assert r.status_code == 200, r.text
    assert "temperature" in r.json()["variables"]


def test_api_refuses_points_near_the_edge_or_outside(client):
    r = client.get("/v1/raw/icon-d2/point", params={"lat": 45.5, "lon": 2.1})
    assert r.status_code == 422 and "edge" in r.text
    r = client.get("/v1/forecast/point", params={"lat": 48.8, "lon": 2.3, "model": "icon-d2"})
    assert r.status_code == 422
