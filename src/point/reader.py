"""Read a forecast at one point from the published Zarr stores (one run per model).

- ``RunStore`` finds the run to read (``latest.json``) and caches open groups.
- ``read_raw`` interpolates every stored variable at (lat, lon): bilinear on the
  native grid, or nearest grid point. A NaN corner is dropped and the weights of
  the others renormalised, so coastal and edge points still get a value.
- ``derive`` adds the read-time quantities of CLAUDE.md: altitude correction,
  wind, gusts, dewpoint, wet-bulb, precipitation type, rain-snow limit
  estimate and apparent temperature.

Ensembles (IFS-ENS, AROME-PE): ``read_raw(..., member=None)`` reads every member,
each series is then (member, time), and ``derive`` works member by member. A
deterministic store has a single member 0, read by default.

No GRIB is read here: only Zarr chunks (deterministic: 1 x all lead times x
32 x 32 points; ensembles: all members x all lead times x 8 x 8 points).
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
import zarr

from point import derived

LATEST = "latest.json"
Method = Literal["bilinear", "nearest"]
# Below this share of the total bilinear weight, valid corners are too far: NaN.
MIN_WEIGHT = 0.25


class OutOfDomain(ValueError):
    """The point is outside the model grid."""


class NoRun(LookupError):
    """No published run to read."""


# --------------------------------------------------------------------------- stores


def _parse_run(value: str) -> datetime:
    """Run time of a ``latest.json``, in UTC: ``...Z`` or ``...+00:00`` (``isoformat()``)."""
    run = datetime.fromisoformat(value)
    if run.tzinfo is None:
        return run.replace(tzinfo=UTC)
    return run.astimezone(UTC)


class RunStore:
    """Published runs of one model under ``root`` (e.g. ``$DATA_DIR/arome``)."""

    def __init__(self, root: Path, model: str, cache_size: int = 2) -> None:
        self.root = Path(root)
        self.model = model
        self._cache: OrderedDict[str, zarr.Group] = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()

    def latest(self) -> tuple[datetime, Path]:
        p = self.root / LATEST
        try:
            payload = json.loads(p.read_text())
        except FileNotFoundError as exc:
            raise NoRun(f"{self.model}: no published run ({p} missing)") from exc
        return _parse_run(payload["run"]), self.root / payload["path"]

    def group(self, path: Path) -> zarr.Group:
        """Open the ``surface`` group of a store, caching the most recent ones.

        Stores are replaced by rename, never modified in place, so a cached
        handle stays valid until its directory is pruned; the key is the path,
        and a new run always has a new path.
        """
        key = str(path)
        with self._lock:
            g = self._cache.get(key)
            if g is not None:
                self._cache.move_to_end(key)
                return g
        if not path.exists():
            raise NoRun(f"{self.model}: store {path} missing")
        g = zarr.open_group(str(path), mode="r")["surface"]
        with self._lock:
            self._cache[key] = g
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return g


# --------------------------------------------------------------------------- interpolation


@dataclass(frozen=True)
class Stencil:
    """Grid cell around the point: lower-left indices and the 2x2 weights."""

    i: int  # latitude index of the southern row
    j: int  # longitude index of the western column
    weights: np.ndarray  # (2, 2), rows south->north, cols west->east
    grid_lat: float  # nearest grid point, for information
    grid_lon: float


def _axis_position(axis: np.ndarray, x: float, what: str) -> tuple[int, float]:
    if axis.size < 2:
        raise OutOfDomain(f"{what} axis has fewer than 2 points")
    eps = 1e-9
    if x < axis[0] - eps or x > axis[-1] + eps:
        raise OutOfDomain(f"{what} {x} outside [{axis[0]:.3f}, {axis[-1]:.3f}]")
    i = int(np.clip(np.searchsorted(axis, x, side="right") - 1, 0, axis.size - 2))
    frac = float(np.clip((x - axis[i]) / (axis[i + 1] - axis[i]), 0.0, 1.0))
    return i, frac


def make_stencil(
    lats: np.ndarray, lons: np.ndarray, lat: float, lon: float, method: Method = "bilinear"
) -> Stencil:
    i, fy = _axis_position(lats, lat, "latitude")
    j, fx = _axis_position(lons, lon, "longitude")
    if method == "bilinear":
        w = np.array([[(1 - fy) * (1 - fx), (1 - fy) * fx], [fy * (1 - fx), fy * fx]])
    elif method == "nearest":
        w = np.zeros((2, 2))
        w[int(fy >= 0.5), int(fx >= 0.5)] = 1.0
    else:
        raise ValueError(f"unknown method {method!r}")
    gi, gj = i + int(fy >= 0.5), j + int(fx >= 0.5)
    return Stencil(i, j, w, float(lats[gi]), float(lons[gj]))


def apply_stencil(block: np.ndarray, s: Stencil) -> np.ndarray:
    """Weighted value of a (..., 2, 2) block, renormalised over non-NaN corners."""
    block = np.asarray(block, dtype=float)
    valid = ~np.isnan(block)
    w = np.broadcast_to(s.weights, block.shape)
    den = np.sum(np.where(valid, w, 0.0), axis=(-2, -1))
    num = np.sum(np.where(valid, block * w, 0.0), axis=(-2, -1))
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    if s.weights.max() == 1.0:  # nearest: no fallback to another point
        return np.where(den > 0.5, out, np.nan)
    return np.where(den >= MIN_WEIGHT, out, np.nan)


# --------------------------------------------------------------------------- reading


@dataclass
class PointData:
    """Values at one point. ``series`` are per lead time, ``static`` scalars."""

    model: str
    run: datetime
    lat: float
    lon: float
    method: Method
    grid_lat: float
    grid_lon: float
    times: list[datetime]
    series: dict[str, np.ndarray] = field(default_factory=dict)
    units: dict[str, str] = field(default_factory=dict)
    static: dict[str, float] = field(default_factory=dict)
    meta: dict[str, object] = field(default_factory=dict)
    # Ensemble read: member numbers, series are then (member, time). None: one member.
    members: list[int] | None = None

    def to_json(self) -> dict:
        """Columnar JSON-ready dict; NaN become null.

        For an ensemble read, ``members`` lists the member numbers and each
        ``values`` is one list per member, in that order.
        """

        def clean(a) -> list:
            if isinstance(a, list):
                return [clean(x) for x in a]
            return None if (isinstance(a, float) and np.isnan(a)) else a

        variables = {}
        for name, values in self.series.items():
            if values.dtype.kind == "f":
                values = clean(np.round(values.astype(float), 2).tolist())
            else:
                values = clean(values.tolist())
            variables[name] = {"units": self.units.get(name, ""), "values": values}
        members = {} if self.members is None else {"members": self.members}
        return {
            "model": self.model,
            "run": self.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "point": {"lat": self.lat, "lon": self.lon},
            "grid": {
                "method": self.method,
                "nearest_lat": self.grid_lat,
                "nearest_lon": self.grid_lon,
            },
            **self.meta,
            **members,
            "times": [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in self.times],
            "variables": variables,
            "attribution": "Source : Météo-France (Licence Ouverte Etalab 2.0)",
        }


def read_raw(
    group: zarr.Group,
    model: str,
    run: datetime,
    lat: float,
    lon: float,
    *,
    method: Method = "bilinear",
    variables: Iterable[str] | None = None,
    member: int | None = 0,
) -> PointData:
    """Interpolate the stored variables of one run at (lat, lon), without correction.

    ``member`` is the member number to read (0: the deterministic run or an
    ensemble's control), or None for every member: each series is then
    (member, time) and ``members`` lists the numbers. An absent number raises
    ``KeyError``.
    """
    lats, lons = group["lat"][:], group["lon"][:]
    s = make_stencil(lats, lons, lat, lon, method)
    seconds = group["time"][:]
    times = [run + timedelta(seconds=int(x)) for x in seconds]
    wanted = set(variables) if variables is not None else None
    numbers = [int(m) for m in group["member"][:]]
    if member is None:
        m_sel: slice | int = slice(None)
    elif member in numbers:
        m_sel = numbers.index(member)
    else:
        raise KeyError(f"unknown member {member} (members: {numbers[0]}..{numbers[-1]})")
    data = PointData(model, run, lat, lon, method, s.grid_lat, s.grid_lon, times)
    if member is None:
        data.members = numbers
    for name, arr in group.arrays():
        if name in ("lat", "lon", "time", "member"):
            continue
        if wanted is not None and name not in wanted and name != "orog":
            continue
        dims = tuple(arr.metadata.dimension_names or ())
        if dims == ("lat", "lon"):
            value = apply_stencil(arr[s.i : s.i + 2, s.j : s.j + 2], s)
            data.static[name] = float(value)
        elif dims == ("member", "time", "lat", "lon"):
            block = arr[m_sel, :, s.i : s.i + 2, s.j : s.j + 2]
            data.series[name] = apply_stencil(block, s).astype(np.float32)
        else:
            continue
        data.units[name] = arr.attrs.get("units", "")
    if wanted is not None:
        unknown = wanted - set(data.series) - set(data.static)
        if unknown:
            raise KeyError(f"unknown variables: {sorted(unknown)}")
    return data


ElevationSource = Callable[[float, float], float | None]


def derive(
    raw: PointData, *, elevation: float | None = None, dem: ElevationSource | None = None
) -> PointData:
    """Altitude-corrected forecast with derived quantities.

    Target elevation: ``elevation`` if given, else ``dem(lat, lon)``, else the
    model orography (no correction). An ensemble read is derived member by
    member, the DEM being asked once.
    """
    if raw.members is not None:
        return _derive_members(raw, elevation=elevation, dem=dem)
    model_elev = raw.static.get("orog")
    if elevation is not None:
        target, source = float(elevation), "user"
    elif dem is not None and (dem_value := dem(raw.lat, raw.lon)) is not None:
        target, source = float(dem_value), "dem"
    else:
        target, source = model_elev, "model"
    s = raw.series
    out = PointData(
        raw.model, raw.run, raw.lat, raw.lon, raw.method, raw.grid_lat, raw.grid_lon, raw.times
    )
    out.meta["elevation"] = {
        "model": None if model_elev is None else round(model_elev, 1),
        "target": None if target is None else round(target, 1),
        "source": source,
    }

    def put(name: str, values, units: str) -> None:
        out.series[name] = np.asarray(values, dtype=float)
        out.units[name] = units

    t = s.get("t2m")
    if t is not None and model_elev is not None and target is not None:
        t = derived.correct_temperature(t, model_elev, target)
    if t is not None:
        put("temperature", t, "degC")
    rh = s.get("r2")
    if rh is None and "d2m" in s and "t2m" in s:
        # IFS has no 2 m humidity: from the model dewpoint and temperature, before
        # the altitude correction (the air mass is the same, only T is shifted).
        rh = derived.relative_humidity(s["t2m"], s["d2m"])
    if rh is not None:
        put("humidity", rh, "%")
    if t is not None and rh is not None:
        put("dewpoint", derived.dewpoint(t, rh), "degC")
        tw = derived.wet_bulb(t, rh)
        put("wet_bulb", tw, "degC")
        if target is not None:
            put("rain_snow_limit", derived.rain_snow_limit_estimate(tw, target), "m")
    wind = None
    if "u10" in s and "v10" in s:
        wind = derived.wind_speed(s["u10"], s["v10"])
        put("wind_speed", wind, "m s-1")
        put("wind_direction", derived.wind_direction(s["u10"], s["v10"]), "deg")
    if "gust10" in s:
        # Max of the speed: hypot of separately maximised components overestimates it.
        put("wind_gust", s["gust10"], "m s-1")
    elif "gust_u10" in s and "gust_v10" in s:
        put("wind_gust", derived.wind_speed(s["gust_u10"], s["gust_v10"]), "m s-1")
    if t is not None and rh is not None and wind is not None:
        put("feels_like", derived.feels_like(t, rh, wind), "degC")
    rain, snow, graupel = s.get("rain"), s.get("snow"), s.get("graupel")
    total = None
    # ARPEGE and IFS store ``precip_total``, AROME-PE ``precip``: the total of
    # all phases, with the snow beside it; rain is the remainder.
    stored_total = s.get("precip_total", s.get("precip"))
    if stored_total is not None:
        total = stored_total
        if rain is None:
            rain = derived.liquid_remainder(total, snow, graupel)
    elif rain is not None:
        total = derived.total_precipitation(rain, snow, graupel)
    if total is not None:
        put("precipitation", total, "mm")
        for name, values in (("rain", rain), ("snow", snow), ("graupel", graupel)):
            if values is not None:
                put(name, values, "mm")
        out.series["precipitation_type"] = np.array(
            derived.precipitation_type(rain, snow, graupel), dtype=object
        )
        out.units["precipitation_type"] = "|".join(derived.PRECIP_TYPES)
    if "tcc" in s:
        put("cloud_total", s["tcc"], "%")
    for name in ("lcc", "mcc", "hcc"):
        if name in s:
            put(f"cloud_{name[0]}", s[name], "%")
    if "sp" in s:
        sp = s["sp"]
        if model_elev is not None and target is not None and "t2m" in s:
            sp = derived.correct_pressure(sp, s["t2m"], model_elev, target)
        put("surface_pressure", sp, "hPa")
    if "mslp" in s:
        put("pressure_msl", s["mslp"], "hPa")
    if "cape" in s:
        put("cape", s["cape"], "J kg-1")
    return out


def _derive_members(
    raw: PointData, *, elevation: float | None, dem: ElevationSource | None
) -> PointData:
    """``derive`` applied to each member of an ensemble read, series stacked (member, time)."""
    members = raw.members or []
    fixed: ElevationSource | None = None
    if elevation is None and dem is not None:
        value = dem(raw.lat, raw.lon)  # once for all members

        def fixed(_lat: float, _lon: float) -> float | None:
            return value

    outs = []
    for k in range(len(members)):
        one = PointData(
            raw.model,
            raw.run,
            raw.lat,
            raw.lon,
            raw.method,
            raw.grid_lat,
            raw.grid_lon,
            raw.times,
            series={n: v[k] for n, v in raw.series.items()},
            units=raw.units,
            static=raw.static,
        )
        outs.append(derive(one, elevation=elevation, dem=fixed))
    first = outs[0]
    out = PointData(
        raw.model, raw.run, raw.lat, raw.lon, raw.method, raw.grid_lat, raw.grid_lon, raw.times
    )
    out.meta = first.meta
    out.units = first.units
    out.members = list(members)
    for name, values in first.series.items():
        if values.dtype == object:
            stacked = np.empty((len(outs), values.size), dtype=object)
            for k, o in enumerate(outs):
                stacked[k] = o.series[name]
            out.series[name] = stacked
        else:
            out.series[name] = np.stack([o.series[name] for o in outs])
    return out
