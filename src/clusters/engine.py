"""Multi-model clusters at one point, computed on demand (docs/clusters.md).

Steps, each timed:
1. ``read``: every model's latest run at the point, all members (Zarr only);
2. ``align``: altitude correction of t2m to one target elevation, members put
   on the common valid-time grid of the window (``clusters.align``);
3. ``cluster``: fixed vector of variables present in every model, normalised by
   fixed scales, weighted Atger tubing (``clusters.tubing``);
4. ``summary``: weighted mean series per cluster, including the variables kept
   out of the distance (gusts, total cloud cover), with the number of models
   that provide them.

No Redis yet: ``cache_key`` gives the key the API will use.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np

from clusters import align
from clusters.config import ClusterConfig
from clusters.tubing import TubingResult, tubing
from point import derived
from point.reader import RunStore, read_raw

# Stored variables the clusters read; each model has a subset.
NEEDED = frozenset(
    {
        "t2m",
        "u10",
        "v10",
        "lcc",
        "tcc",
        "precip_total",
        "precip",
        "rain",
        "snow",
        "graupel",
        "gust10",
        "gust_u10",
        "gust_v10",
    }
)
# Finest grid first: its orography is the target when no DEM nor altitude is given.
RESOLUTION_ORDER = ("arome", "arome-pe", "arpege", "pearp", "ifs", "ifs-ens")
DISPLAY_UNITS = {
    "temperature": "degC",
    "precipitation": "mm",
    "wind_speed": "m s-1",
    "wind_direction": "deg",
    "wind_gust": "m s-1",
    "cloud_l": "%",
    "cloud_total": "%",
}


@dataclass
class ModelRead:
    """One model's run at the point: series are (member, time)."""

    model: str
    run: datetime
    members: list[int]
    times: list[datetime]
    series: dict[str, np.ndarray]
    orog: float | None
    read_ms: float = 0.0

    @property
    def ensemble(self) -> bool:
        return len(self.members) > 1

    @property
    def last_time(self) -> datetime:
        return self.times[-1]


# Array names per published store path: stores are never modified in place, so
# the listing (a Zarr metadata read per array) is done once per run.
_NAMES: dict[str, frozenset[str]] = {}


def _array_names(path, group) -> frozenset[str]:
    key = str(path)
    names = _NAMES.get(key)
    if names is None:
        if len(_NAMES) > 64:
            _NAMES.clear()
        names = _NAMES[key] = frozenset(name for name, _ in group.arrays())
    return names


def read_model(store: RunStore, lat: float, lon: float) -> ModelRead:
    t0 = time.perf_counter()
    run, path = store.latest()
    group = store.group(path)
    available = _array_names(path, group)
    raw = read_raw(
        group, store.model, run, lat, lon, variables=sorted(NEEDED & available), member=None
    )
    return ModelRead(
        store.model,
        run,
        list(raw.members or [0]),
        raw.times,
        {k: np.asarray(v, dtype=float) for k, v in raw.series.items()},
        raw.static.get("orog"),
        (time.perf_counter() - t0) * 1000,
    )


def target_elevation(
    reads: Iterable[ModelRead],
    lat: float,
    lon: float,
    *,
    elevation: float | None = None,
    dem: Callable[[float, float], float | None] | None = None,
) -> tuple[float | None, str]:
    if elevation is not None:
        return float(elevation), "user"
    if dem is not None and (value := dem(lat, lon)) is not None:
        return float(value), "dem"
    by_model = {r.model: r for r in reads}
    for name in (*RESOLUTION_ORDER, *by_model):
        r = by_model.get(name)
        if r is not None and r.orog is not None:
            return float(r.orog), f"model:{name}"
    return None, "none"


@dataclass
class Member:
    model: str
    number: int
    weight: float
    deterministic: bool


@dataclass
class Aligned:
    """Every member used, on the window's grid: arrays are (member, time)."""

    times: list[datetime]
    members: list[Member]
    fields: dict[str, np.ndarray]
    # field -> models providing it (all-NaN columns count as absent)
    providers: dict[str, set[str]]
    models: list[dict]
    excluded: list[dict]


def _transform(values: np.ndarray, how: str) -> np.ndarray:
    if how == "sqrt":
        return np.sqrt(values)
    if how == "log1p":
        return np.log1p(values)
    return values


def align_members(
    reads: list[ModelRead],
    config: ClusterConfig,
    target: float | None,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Aligned:
    step = config.step_hours
    if start is None:
        start = max(r.run for r in reads) + timedelta(hours=step)
    if end is None:
        end = start + timedelta(hours=config.window_hours)
    grid = align.time_grid(start, end, step)
    if not grid:
        raise ValueError("empty window")
    used_models = {r.model for r in reads}
    members: list[Member] = []
    parts: dict[str, list[np.ndarray]] = {}
    providers: dict[str, set[str]] = {}
    models, excluded = [], []
    for r in reads:
        if r.last_time < grid[-1] or r.run > grid[0] - timedelta(hours=step):
            excluded.append(
                {
                    "model": r.model,
                    "run": r.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "reason": "window outside the run's range",
                }
            )
            continue
        keep = np.ones(len(r.members), dtype=bool)
        dropped = []
        dup = config.duplicates.get(r.model)
        if dup is not None and dup[1] in used_models and dup[0] in r.members:
            keep[r.members.index(dup[0])] = False
            dropped.append(dup[0])
        n = int(keep.sum())
        share = (grid[-1] - r.run) / (r.last_time - r.run)
        factor = config.range_factor(share)
        weight = config.model_weight(r.model) * factor / n
        if weight <= 0:
            excluded.append({"model": r.model, "reason": "weight 0"})
            continue
        s = {k: v[keep] for k, v in r.series.items()}
        t2m = s.get("t2m")
        if t2m is not None and target is not None and r.orog is not None:
            t2m = derived.correct_temperature(t2m, r.orog, target)
        fields: dict[str, np.ndarray | None] = {
            "t2m": None if t2m is None else align.instant(t2m, r.times, grid),
        }
        for name in ("u10", "v10", "lcc", "tcc"):
            v = s.get(name)
            fields[name] = None if v is None else align.instant(v, r.times, grid)
        rain = align.total_precipitation(s)
        fields["precip3h"] = (
            None if rain is None else align.accumulate(rain, r.times, r.run, grid, step)
        )
        g = align.gust(s)
        fields["gust"] = None if g is None else align.window_max(g, r.times, grid, step)
        for name, values in fields.items():
            if values is None:
                values = np.full((n, len(grid)), np.nan)
            elif not np.all(np.isnan(values)):
                providers.setdefault(name, set()).add(r.model)
            parts.setdefault(name, []).append(values)
        members += [
            Member(r.model, m, weight, not r.ensemble)
            for m, k in zip(r.members, keep, strict=True)
            if k
        ]
        models.append(
            {
                "model": r.model,
                "run": r.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ensemble": r.ensemble,
                "members": n,
                "dropped_members": dropped,
                "model_weight": config.model_weight(r.model),
                "range_factor": round(factor, 3),
                "member_weight": round(weight, 5),
            }
        )
    if not members:
        raise ValueError("no model covers the window")
    stacked = {k: np.concatenate(v, axis=0) for k, v in parts.items()}
    return Aligned(grid, members, stacked, providers, models, excluded)


@dataclass
class Features:
    x: np.ndarray  # (member, feature)
    variables: list[str]
    dropped: dict[str, str]
    entries: int


def features(a: Aligned, config: ClusterConfig) -> Features:
    """Normalised member vectors: (value / scale) * sqrt(weight), weighted RMS over entries.

    A distance variable missing from one model is dropped (the vector must be
    the same for every member, no imputation). A (variable, time) entry where a
    member has NaN is dropped for every member.
    """
    model_names = {m["model"] for m in a.models}
    blocks, names, dropped = [], [], {}
    total_weight = 0.0
    for name, spec in config.variables.items():
        if spec.weight == 0:
            continue
        missing = model_names - a.providers.get(name, set())
        if missing:
            dropped[name] = "absent from " + ", ".join(sorted(missing))
            continue
        values = a.fields[name]
        if name == "precip3h":
            values = _transform(values, config.precip_transform)
        valid = ~np.any(np.isnan(values), axis=0)
        if not valid.any():
            dropped[name] = "no time step valid for every member"
            continue
        blocks.append(values[:, valid] / spec.scale * np.sqrt(spec.weight))
        total_weight += spec.weight * int(valid.sum())
        names.append(name)
    if not blocks:
        raise ValueError("no distance variable available for every model")
    x = np.concatenate(blocks, axis=1) / np.sqrt(total_weight)
    return Features(x, names, dropped, x.shape[1])


def _weighted_nanmean(values: np.ndarray, w: np.ndarray) -> np.ndarray:
    ok = ~np.isnan(values)
    num = np.sum(np.where(ok, values, 0.0) * w[:, None], axis=0)
    den = np.sum(np.where(ok, 1.0, 0.0) * w[:, None], axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(den > 0, num / den, np.nan)


def _round(values: np.ndarray, ndigits: int = 1) -> list:
    return [None if np.isnan(v) else round(float(v), ndigits) for v in values]


def summarise(idx: np.ndarray, a: Aligned, config: ClusterConfig, members: list[Member]) -> dict:
    """Weighted mean series of one cluster (deterministic members boosted)."""
    w = np.array(
        [
            members[i].weight * (config.deterministic_boost if members[i].deterministic else 1.0)
            for i in idx
        ]
    )
    f = {k: v[idx] for k, v in a.fields.items()}
    in_cluster = sorted({members[i].model for i in idx})
    series = {}

    def put(name: str, values: np.ndarray, source: str) -> None:
        provided = sorted(set(in_cluster) & a.providers.get(source, set()))
        entry = {"units": DISPLAY_UNITS[name], "values": _round(values)}
        if len(provided) < len(in_cluster):
            entry["provided_by"] = f"fournie par {len(provided)} modèles sur {len(in_cluster)}"
            entry["models"] = provided
        series[name] = entry

    put("temperature", _weighted_nanmean(f["t2m"], w), "t2m")
    put("precipitation", _weighted_nanmean(f["precip3h"], w), "precip3h")
    speed = derived.wind_speed(f["u10"], f["v10"])
    put("wind_speed", _weighted_nanmean(speed, w), "u10")
    u, v = _weighted_nanmean(f["u10"], w), _weighted_nanmean(f["v10"], w)
    put("wind_direction", derived.wind_direction(u, v), "u10")
    put("wind_gust", _weighted_nanmean(f["gust"], w), "gust")
    put("cloud_l", _weighted_nanmean(f["lcc"], w), "lcc")
    put("cloud_total", _weighted_nanmean(f["tcc"], w), "tcc")
    by_model: dict[str, int] = {}
    for i in idx:
        by_model[members[i].model] = by_model.get(members[i].model, 0) + 1
    return {"size": len(idx), "by_model": by_model, "series": series}


@dataclass
class ClusterResult:
    body: dict
    tubing: TubingResult
    timing: dict[str, float] = field(default_factory=dict)


def cluster_point(
    reads: list[ModelRead],
    lat: float,
    lon: float,
    config: ClusterConfig,
    *,
    elevation: float | None = None,
    dem: Callable[[float, float], float | None] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> ClusterResult:
    timing: dict[str, float] = {}
    t0 = time.perf_counter()
    target, source = target_elevation(reads, lat, lon, elevation=elevation, dem=dem)
    a = align_members(reads, config, target, start=start, end=end)
    t1 = time.perf_counter()
    timing["align_ms"] = (t1 - t0) * 1000
    feats = features(a, config)
    w = np.array([m.weight for m in a.members])
    tb = tubing(
        feats.x,
        w,
        fraction=config.central_variance_fraction,
        max_std=config.central_std,
        radius=config.central_radius,
    )
    t2 = time.perf_counter()
    timing["cluster_ms"] = (t2 - t1) * 1000
    central_share, tube_shares = tb.shares(w)
    clusters = [
        {"kind": "central", "probability": round(central_share, 3)}
        | summarise(tb.central, a, config, a.members)
    ]
    for tube, share in zip(tb.tubes, tube_shares, strict=True):
        ext = a.members[tube.extreme]
        clusters.append(
            {
                "kind": "tube",
                "probability": round(share, 3),
                "extreme": {"model": ext.model, "member": ext.number},
                "distance": round(float(tb.distances[tube.extreme]), 3),
            }
            | summarise(tube.members, a, config, a.members)
        )
    order = sorted(range(len(clusters)), key=lambda k: -clusters[k]["probability"])
    timing["summary_ms"] = (time.perf_counter() - t2) * 1000
    body = {
        "point": {"lat": lat, "lon": lon},
        "elevation": {"target": None if target is None else round(target, 1), "source": source},
        "window": {
            "start": a.times[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": a.times[-1].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "step_hours": config.step_hours,
        },
        "times": [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in a.times],
        "models": a.models,
        "excluded_models": a.excluded,
        "distance": {
            "variables": feats.variables,
            "dropped": feats.dropped,
            "entries": feats.entries,
            "criterion": config.criterion,
            "radius": round(tb.radius, 3),
            "spread": round(float(np.sqrt(tb.total_variance)), 3),
        },
        "members": len(a.members),
        "clusters": clusters,
        "most_likely": order[0],
        "config": config.fingerprint,
    }
    return ClusterResult(body, tb, timing)


def read_models(
    stores: Mapping[str, RunStore], lat: float, lon: float
) -> tuple[list[ModelRead], dict[str, str]]:
    """Read every model; a model without run or outside its grid is reported, not fatal.

    Sequential: reading the models in threads gave no gain (Zarr runs its I/O
    on one event loop), see docs/clusters.md.
    """
    reads, errors = [], {}
    for name, store in stores.items():
        try:
            reads.append(read_model(store, lat, lon))
        except (LookupError, ValueError) as exc:  # NoRun, OutOfDomain
            errors[name] = str(exc)
    return reads, errors


def cache_key(
    lat: float,
    lon: float,
    elevation: float | None,
    runs: Mapping[str, datetime],
    config: ClusterConfig,
    window: tuple[datetime, datetime] | None = None,
) -> str:
    """Redis key: point rounded to the AROME 0.01° cell, target altitude, runs, config.

    The bilinear interpolation makes every exact point different: rounding to
    0.01° (about 1 km) is the cell shared by nearby requests.
    """
    parts = [
        f"{round(lat, 2):.2f}",
        f"{round(lon, 2):.2f}",
        "-" if elevation is None else f"{round(elevation / 10) * 10:.0f}",
        *(f"{m}@{runs[m]:%Y%m%dT%H}" for m in sorted(runs)),
        config.fingerprint,
        "" if window is None else f"{window[0]:%Y%m%dT%H}-{window[1]:%Y%m%dT%H}",
    ]
    digest = hashlib.sha1("|".join(parts).encode()).hexdigest()[:20]
    return f"nimbostra:clusters:v1:{digest}"
