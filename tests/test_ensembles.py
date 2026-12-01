"""Tests for ensembles at a point: every member read, derived per member, served by the API."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest
import zarr
from fastapi.testclient import TestClient
from test_point import LATS, LONS, NT, make_store

from api.app import KNOWN_MODELS, Settings, create_app
from point.reader import derive, read_raw

RUN = datetime(2026, 11, 27, 9, tzinfo=UTC)
M = 4  # members 0..3


def make_ensemble_store(root, *, model: str, members: int = M, orog: float = 1000.0):
    """A store with the ensemble layout (all members x all lead times x 8 x 8 chunks).

    Member ``m`` is ``m`` degrees warmer and rains ``m`` mm per step.
    ``arome-pe`` stores ``precip`` and gust components, ``ifs-ens``
    ``precip_total``, ``gust10``, ``tcc`` and the dewpoint.
    """
    path = root / f"{RUN:%Y%m%dT%HZ}.zarr"
    g = zarr.open_group(str(path), mode="w", zarr_format=3).create_group("surface")
    for name, values in (
        ("member", np.arange(members, dtype="int16")),
        ("time", np.arange(NT, dtype="int32") * 3600),
        ("lat", LATS),
        ("lon", LONS),
    ):
        a = g.create_array(name, shape=values.shape, dtype=values.dtype, dimension_names=[name])
        a[...] = values
    shape = (members, NT, LATS.size, LONS.size)
    by_member = np.arange(members, dtype=float)[:, None, None, None]
    fields = {
        "t2m": (np.broadcast_to(10.0 + by_member, shape), "degC"),
        "u10": (np.full(shape, -3.0), "m s-1"),
        "v10": (np.full(shape, -4.0), "m s-1"),
        "lcc": (np.full(shape, 75.0), "%"),
        "snow": (np.where(np.arange(NT)[None, :, None, None] == 0, np.nan, np.zeros(shape)), "mm"),
    }
    rain = np.broadcast_to(by_member, shape).copy()
    rain[:, 0] = np.nan  # no accumulation at +0 h
    if model == "arome-pe":
        fields |= {
            "r2": (np.full(shape, 50.0), "%"),
            "precip": (rain, "mm"),
            "gust_u10": (np.full(shape, 6.0), "m s-1"),
            "gust_v10": (np.full(shape, 8.0), "m s-1"),
        }
    else:
        fields |= {
            "d2m": (np.broadcast_to(0.0 + by_member, shape), "degC"),
            "precip_total": (rain, "mm"),
            "gust10": (np.full(shape, 15.0), "m s-1"),
            "tcc": (np.full(shape, 90.0), "%"),
        }
    for name, (values, units) in fields.items():
        a = g.create_array(
            name,
            shape=shape,
            dtype="float32",
            chunks=(members, NT, 8, 8),
            fill_value=np.nan,
            dimension_names=["member", "time", "lat", "lon"],
        )
        a[...] = np.asarray(values, dtype="float32")
        a.attrs["units"] = units
    o = g.create_array(
        "orog", shape=(LATS.size, LONS.size), dtype="float32", dimension_names=["lat", "lon"]
    )
    o[...] = orog
    o.attrs["units"] = "m"
    (root / "latest.json").write_text(
        json.dumps({"run": RUN.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": path.name})
    )
    return path


def surface(path):
    return zarr.open_group(str(path), mode="r")["surface"]


# --------------------------------------------------------------------------- reading


def test_read_every_member(tmp_path):
    g = surface(make_ensemble_store(tmp_path, model="arome-pe"))
    raw = read_raw(g, "arome-pe", RUN, 45.2, 6.2, member=None)
    assert raw.members == [0, 1, 2, 3]
    assert raw.series["t2m"].shape == (M, NT)
    assert raw.series["t2m"][:, 1] == pytest.approx([10.0, 11.0, 12.0, 13.0])
    assert raw.static["orog"] == pytest.approx(1000.0)


def test_read_one_member_or_an_unknown_one(tmp_path):
    g = surface(make_ensemble_store(tmp_path, model="arome-pe"))
    raw = read_raw(g, "arome-pe", RUN, 45.2, 6.2, member=2)
    assert raw.members is None and raw.series["t2m"].shape == (NT,)
    assert raw.series["t2m"][0] == pytest.approx(12.0)
    with pytest.raises(KeyError, match="unknown member 7"):
        read_raw(g, "arome-pe", RUN, 45.2, 6.2, member=7)


def test_derive_member_by_member(tmp_path):
    g = surface(make_ensemble_store(tmp_path, model="arome-pe"))
    raw = read_raw(g, "arome-pe", RUN, 45.2, 6.2, member=None)
    calls = []

    def dem(lat, lon):
        calls.append((lat, lon))
        return 1100.0

    out = derive(raw, dem=dem)
    assert calls == [(45.2, 6.2)]  # the DEM is asked once for all members
    assert out.members == [0, 1, 2, 3]
    assert out.meta["elevation"] == {"model": 1000.0, "target": 1100.0, "source": "dem"}
    t = out.series["temperature"]
    assert t.shape == (M, NT)
    np.testing.assert_allclose(t[:, 1] - t[0, 1], [0.0, 1.0, 2.0, 3.0], atol=1e-5)
    assert t[0, 1] < 10.0  # corrected 100 m up
    # AROME-PE ``precip`` is the total, rain the remainder of the snow.
    assert out.series["precipitation"][:, 1] == pytest.approx([0.0, 1.0, 2.0, 3.0])
    assert out.series["rain"][3, 2] == pytest.approx(3.0)
    kinds = out.series["precipitation_type"]
    assert kinds.shape == (M, NT) and kinds[0, 1] == "none" and kinds[3, 1] == "rain"
    assert kinds[0, 0] is None
    assert out.series["wind_gust"][0, 0] == pytest.approx(10.0)
    body = out.to_json()
    assert body["members"] == [0, 1, 2, 3]
    assert body["variables"]["precipitation"]["values"][0][0] is None
    assert len(body["variables"]["temperature"]["values"]) == M


# --------------------------------------------------------------------------- API


@pytest.fixture
def client(tmp_path):
    make_store(tmp_path / "arome")
    make_ensemble_store(tmp_path / "arome-pe", model="arome-pe")
    make_ensemble_store(tmp_path / "ifs-ens", model="ifs-ens")
    settings = Settings(data_dir=tmp_path, models=("arome", "arome-pe", "ifs-ens"))
    return TestClient(create_app(settings))


def test_models_flag_the_ensembles(client):
    models = {m["name"]: m for m in client.get("/v1/models").json()["models"]}
    assert models["arome"]["ensemble"] is False and models["arome"]["members"] == [0]
    assert models["arome-pe"]["ensemble"] is True
    assert models["arome-pe"]["members"] == [0, 1, 2, 3]
    assert models["ifs-ens"]["label"] == "IFS-ENS (ECMWF)"
    assert "ECMWF" in models["ifs-ens"]["attribution"]
    assert "Météo-France" in models["arome-pe"]["attribution"]
    assert KNOWN_MODELS["arome-pe"].resolution == "0.025°"


def test_raw_ensemble_point(client):
    r = client.get("/v1/raw/arome-pe/point", params={"lat": 45.2, "lon": 6.2})
    assert r.status_code == 200
    body = r.json()
    assert body["members"] == [0, 1, 2, 3]
    assert [v[1] for v in body["variables"]["t2m"]["values"]] == [10.0, 11.0, 12.0, 13.0]
    assert "timing" in body and "Server-Timing" in r.headers
    one = client.get("/v1/raw/arome-pe/point", params={"lat": 45.2, "lon": 6.2, "member": 1})
    assert "members" not in one.json()
    assert one.json()["variables"]["t2m"]["values"][1] == 11.0
    assert one.headers["ETag"] != r.headers["ETag"]
    bad = client.get("/v1/raw/arome-pe/point", params={"lat": 45.2, "lon": 6.2, "member": 9})
    assert bad.status_code == 422 and "unknown member 9" in bad.json()["detail"]


def test_forecast_ensemble_point(client):
    params = {"lat": 45.2, "lon": 6.2, "model": "ifs-ens"}
    r = client.get("/v1/forecast/point", params=params)
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "ifs-ens" and body["members"] == [0, 1, 2, 3]
    assert "ECMWF" in body["attribution"]
    v = body["variables"]
    assert len(v["temperature"]["values"]) == M and len(v["temperature"]["values"][0]) == NT
    assert v["humidity"]["values"][0][0] is not None  # from the dewpoint
    assert v["wind_gust"]["values"][2][1] == 15.0
    assert v["cloud_total"]["values"][0][0] == 90.0
    # Revalidation before any read, as for the deterministic models.
    again = client.get(
        "/v1/forecast/point", params=params, headers={"If-None-Match": r.headers["ETag"]}
    )
    assert again.status_code == 304
    control = client.get("/v1/forecast/point", params={**params, "member": 0}).json()
    assert "members" not in control
    assert control["variables"]["temperature"]["values"] == v["temperature"]["values"][0]


def test_deterministic_model_is_unchanged(client):
    body = client.get("/v1/forecast/point", params={"lat": 45.2, "lon": 6.2}).json()
    assert body["model"] == "arome" and "members" not in body
    assert isinstance(body["variables"]["temperature"]["values"][0], float)
