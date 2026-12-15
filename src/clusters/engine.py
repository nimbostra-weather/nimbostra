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
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from clusters import align
from clusters.config import BoxSpec, ClusterConfig, DistanceVariable
from clusters.tubing import TubingResult, tubing
from point import derived
from point.reader import BoxRequest, PointData, PointRequest, RunStore, read_boxes, read_many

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
        "mslp",
    }
)
# Finest grid first: its orography is the target when no DEM nor altitude is given.
RESOLUTION_ORDER = (
    "arome",
    "arome-pe",
    "icon-d2",
    "icon-d2-eps",
    "arpege",
    "pearp",
    "ifs",
    "ifs-ens",
)
DISPLAY_UNITS = {
    "temperature": "degC",
    "precipitation": "mm",
    "wind_speed": "m s-1",
    "wind_direction": "deg",
    "wind_gust": "m s-1",
    "cloud_l": "%",
    "cloud_total": "%",
    "pressure_msl": "hPa",
}
# Cloud series of the synoptic engine: share of the weight under ``BIMODAL_LOW``
# and above ``BIMODAL_HIGH`` (%), both at least ``BIMODAL_SHARE``: "bimodal"
# (stratus or sun): the mean describes neither.
BIMODAL_LOW, BIMODAL_HIGH, BIMODAL_SHARE = 20.0, 60.0, 0.25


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
    # Box variables (``read_models`` with a ``BoxPlan``): (member, time, point).
    box: dict[str, np.ndarray] = field(default_factory=dict)
    box_times: list[datetime] = field(default_factory=list)  # times of ``box``
    # Time of the box pass alone (part of ``read_ms``; 0 without a box).
    box_ms: float = 0.0
    # Previous run of the model (``read_models(previous=True)``): hours between
    # the model's latest run and this one (0 for the latest run).
    previous: bool = False
    age_hours: float = 0.0

    @property
    def ensemble(self) -> bool:
        return len(self.members) > 1

    @property
    def last_time(self) -> datetime:
        return self.times[-1]


def _request(
    store: RunStore, lat: float, lon: float, latest: datetime | None = None
) -> PointRequest:
    """Request of the latest run, or with ``latest`` (its run time) of the run before it."""
    run, path = store.latest() if latest is None else store.previous(latest)
    opened = store.open(path)  # axes and array handles cached per run
    names = sorted(NEEDED & opened.arrays.keys())
    return PointRequest(opened, store.model, run, lat, lon, variables=names, member=None)


def _model_read(raw: PointData, read_ms: float) -> ModelRead:
    return ModelRead(
        raw.model,
        raw.run,
        list(raw.members or [0]),
        raw.times,
        {k: np.asarray(v, dtype=float) for k, v in raw.series.items()},
        raw.static.get("orog"),
        read_ms,
    )


@dataclass(frozen=True)
class BoxPlan:
    """What ``read_models`` reads on a box: target points, variables, and the
    first valid time of a window that uses them (a run ending before cannot
    enter such a window: its box is not read)."""

    lats: np.ndarray
    lons: np.ndarray
    variables: tuple[str, ...]
    after: datetime | None = None
    # Start of the first window with a box variable: earlier times are not read.
    start: datetime | None = None


def box_grid(lat: float, lon: float, spec: BoxSpec) -> tuple[np.ndarray, np.ndarray]:
    """Target points of the box: centred on the 1 degree tile of (lat, lon), so
    that every point of a tile shares the box (and its clusters, when only box
    variables are in the distance)."""
    clat, clon = np.floor(lat) + 0.5, np.floor(lon) + 0.5
    ny, nx = round(spec.half_lat / spec.grid), round(spec.half_lon / spec.grid)
    lats = clat + spec.grid * np.arange(-ny, ny + 1)
    lons = clon + spec.grid * np.arange(-nx, nx + 1)
    return np.round(lats, 6), np.round(lons, 6)


def box_plan(
    lat: float,
    lon: float,
    config: ClusterConfig,
    now: datetime,
    tz: str | None = None,
    until_day: int | None = None,
) -> BoxPlan | None:
    """Box to read for ``cluster_days`` at ``now``; None if no window uses one.

    A run must last at least ``min_coverage`` of a day past the start of the
    first window with a box variable, else it cannot enter it.
    """
    names = config.box_variables
    if not names:
        return None
    after = None
    for w in day_windows(now, config, tz, until_day):
        if any(v.box and v.weight > 0 for v in config.variables_for(w.days).values()):
            start = w.after or now
            after = start + timedelta(hours=24 * config.min_coverage)
            break
    if after is None:
        return None
    lats, lons = box_grid(lat, lon, config.box)
    return BoxPlan(lats, lons, tuple(sorted(names)), after, start)


def read_model(store: RunStore, lat: float, lon: float) -> ModelRead:
    """One model alone (the bench's per-model timing); see ``read_models``."""
    reads, errors = read_models({store.model: store}, lat, lon)
    if errors:
        raise errors[store.model]
    return reads[0]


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
    by_model: dict[str, ModelRead] = {}
    for r in sorted(reads, key=lambda r: r.previous):  # latest run first
        by_model.setdefault(r.model, r)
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
    run: datetime | None = None
    # Previous run of the model, and its age factor (config.age_factor).
    previous: bool = False
    age: float = 1.0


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
    hourly: Hourly | None = None


@dataclass
class Hourly:
    """Hourly series of the members on the short range: arrays are (member, hour).

    ``native`` is True where the model has the value at that hour, False where
    it was smoothed from a coarser step.
    """

    times: list[datetime]
    fields: dict[str, np.ndarray]
    native: dict[str, np.ndarray]


def hourly_times(now: datetime, config: ClusterConfig, tz: str | None = None) -> list[datetime]:
    """Hours (UTC) from ``now`` (rounded up to the hour) to midnight at the end of
    day J + ``hourly_until_day``, J being the date of ``now`` in time zone ``tz``.

    ``tz`` (IANA name, e.g. Europe/Paris) defaults to ``config.timezone`` (UTC):
    the API works in UTC and can pass the caller's zone so that "tomorrow
    midnight" is the local one. ``hourly_until_day`` 1 (default): hourly through
    today and tomorrow, 3-hourly from the day after (J+2).
    """
    if config.hourly_until_day is None:
        return []
    zone = ZoneInfo(tz or config.timezone)
    day = now.astimezone(zone).date() + timedelta(days=config.hourly_until_day + 1)
    end = datetime.combine(day, datetime.min.time(), zone).astimezone(UTC)
    t = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if t < now:
        t += timedelta(hours=1)
    out = []
    while t <= end:
        out.append(t)
        t += timedelta(hours=1)
    return out


def _transform(values: np.ndarray, how: str) -> np.ndarray:
    if how == "sqrt":
        return np.sqrt(values)
    if how == "log1p":
        return np.log1p(values)
    return values


def coverage(r: ModelRead, grid: list[datetime], step: int) -> float:
    """Share of the grid times where the model has an instantaneous value and the
    amount over the ``step`` hours ending there (the previous step stored, or the
    run start)."""
    if not grid:
        return 0.0
    times = set(r.times)
    dt = timedelta(hours=step)
    ok = sum(1 for g in grid if g in times and (g - dt in times or g - dt == r.run))
    return ok / len(grid)


def _excluded(r: ModelRead, cov: float, config: ClusterConfig) -> dict:
    """An ``excluded_models`` entry; ``previous`` marks the previous run of a model."""
    return {
        "model": r.model,
        "run": r.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "coverage": round(cov, 3),
        "reason": "window outside the run's range"
        if cov == 0
        else f"covers {cov:.0%} of the window (< {config.min_coverage:.0%})",
    } | ({"previous": True} if r.previous else {})


def align_members(
    reads: list[ModelRead],
    config: ClusterConfig,
    target: float | None,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    now: datetime | None = None,
    tz: str | None = None,
    step: int | None = None,
    hourly: bool = True,
    variables: dict[str, DistanceVariable] | None = None,
) -> Aligned:
    """Members of every model covering the window, on its ``step``-hourly grid.

    A model enters when it covers at least ``config.min_coverage`` of the grid
    (``coverage``); its missing steps are NaN, and ``features`` keeps out of the
    distance every step some member lacks.

    With ``hourly``, also builds the hourly series from ``now`` (the request
    time; default: one hour after the latest run) to the end of local day J+1
    (``hourly_times``). The default window lasts ``window_hours`` and at least
    covers those hours.

    Box variables of ``variables`` (default ``config.variables``) come from each
    read's ``box``, flattened to (member, point x time); a model without them
    is excluded from the window (an ICON grid, or a run too short to be read).
    """
    step = step or config.step_hours
    variables = config.variables if variables is None else variables
    box_names = sorted(n for n, v in variables.items() if v.box and v.weight > 0)
    latest = max(r.run for r in reads)
    if start is None:
        start = latest + timedelta(hours=step)
    if now is None:
        now = latest + timedelta(hours=1)
    hours = hourly_times(now, config, tz) if hourly else []
    if end is None:
        end = start + timedelta(hours=config.window_hours)
        if hours:
            end = max(end, hours[-1] + timedelta(hours=step - 1))
    grid = align.time_grid(start, end, step)
    if not grid:
        raise ValueError("empty window")
    # Keyed by read: with ``previous_run`` a model has two runs.
    covered = {id(r): coverage(r, grid, step) for r in reads}
    eps = 1e-9
    used = {id(r) for r in reads if covered[id(r)] >= config.min_coverage - eps}
    h_parts: dict[str, list[np.ndarray]] = {}
    h_native: dict[str, list[np.ndarray]] = {}
    members: list[Member] = []
    parts: dict[str, list[np.ndarray]] = {}
    providers: dict[str, set[str]] = {}
    models, excluded = [], []
    for r in reads:
        if id(r) in used and (lacking := [n for n in box_names if n not in r.box]):
            used.discard(id(r))
            excluded.append(
                {
                    "model": r.model,
                    "run": r.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "coverage": round(covered[id(r)], 3),
                    "reason": f"no {', '.join(lacking)} on the box",
                }
                | ({"previous": True} if r.previous else {})
            )
    used_runs = {(r.model, r.run) for r in reads if id(r) in used}
    for r in reads:
        if id(r) not in used:
            if not any(
                e["model"] == r.model and e.get("previous", False) == r.previous for e in excluded
            ):
                excluded.append(_excluded(r, covered[id(r)], config))
            continue
        keep = np.ones(len(r.members), dtype=bool)
        dropped = []
        dup = config.duplicates.get(r.model)
        # Same forecast only when both come from the same run.
        if dup is not None and (dup[1], r.run) in used_runs and dup[0] in r.members:
            keep[r.members.index(dup[0])] = False
            dropped.append(dup[0])
        n = int(keep.sum())
        share = (min(grid[-1], r.last_time) - r.run) / (r.last_time - r.run)
        factor = config.range_factor(share)
        age = config.age_factor(r.age_hours) if r.previous else 1.0
        if config.family_weight(config.family(r.model)) * factor <= 0:
            excluded.append(_excluded(r, covered[id(r)], config) | {"reason": "weight 0"})
            continue
        s = {k: v[keep] for k, v in r.series.items()}
        t2m_raw = s.get("t2m")
        t2m = t2m_raw
        if t2m is not None and target is not None and r.orog is not None:
            t2m = derived.correct_temperature(t2m, r.orog, target)
        fields: dict[str, np.ndarray | None] = {
            "t2m": None if t2m is None else align.instant(t2m, r.times, grid),
            # Without altitude correction: the raw values of ``detail``.
            "t2m_raw": None if t2m_raw is None else align.instant(t2m_raw, r.times, grid),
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
        p = s.get("mslp")
        fields["mslp_point"] = None if p is None else align.instant(p, r.times, grid)
        for name in box_names:
            fields[name] = _box_field(r.box[name][keep], r.box_times or r.times, grid)
        for name, values in fields.items():
            if values is None:
                values = np.full((n, len(grid)), np.nan)
            elif not np.all(np.isnan(values)):
                providers.setdefault(name, set()).add(r.model)
            parts.setdefault(name, []).append(values)
        if hours:
            hourly = _hourly_fields(s, t2m, t2m_raw, r, hours, n, config.step_hours)
            for name, (values, native) in hourly.items():
                h_parts.setdefault(name, []).append(values)
                h_native.setdefault(name, []).append(native)
        # Weight set below, once every member of the family is known.
        members += [
            Member(r.model, m, factor, not r.ensemble, r.run, r.previous, age)
            for m, k in zip(r.members, keep, strict=True)
            if k
        ]
        entry = {
            "model": r.model,
            "run": r.run.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ensemble": r.ensemble,
            "family": config.family(r.model),
            "members": n,
            "coverage": round(covered[id(r)], 3),
            "dropped_members": dropped,
            "range_factor": round(factor, 3),
            "orog": None if r.orog is None else round(float(r.orog), 1),
        }
        if r.previous:
            entry |= {"previous": True, "age_hours": r.age_hours, "age_factor": round(age, 3)}
        models.append(entry)
    if not members:
        raise ValueError("no model covers the window")
    _family_weights(members, models, config)
    stacked = {k: np.concatenate(v, axis=0) for k, v in parts.items()}
    hourly = None
    if hours:
        hourly = Hourly(
            hours,
            {k: np.concatenate(v, axis=0) for k, v in h_parts.items()},
            {k: np.concatenate(v, axis=0) for k, v in h_native.items()},
        )
    return Aligned(grid, members, stacked, providers, models, excluded, hourly)


def _box_field(values: np.ndarray, times: list[datetime], grid: list[datetime]) -> np.ndarray:
    """(member, time, point) on the window's grid, flattened to (member, point x step)."""
    m, _, p = values.shape
    flat = np.transpose(values, (0, 2, 1)).reshape(m * p, -1)
    out = align.instant(flat, times, grid)
    return out.reshape(m, p * len(grid))


def _family_weights(members: list[Member], models: list[dict], config: ClusterConfig) -> None:
    """Member weight = family weight x range factor / members of the family in the window.

    A deterministic run counts as one more member of its ensemble (AROME is
    1/26 of the AROME family with the 25 AROME-PE members): in the tubing it
    weighs like any member. ``deterministic_boost`` only applies to the means.
    """
    count: dict[str, int] = {}
    ages: dict[str, float] = {}
    for m in members:
        f = config.family(m.model)
        count[f] = count.get(f, 0) + 1
        ages[f] = ages.get(f, 0.0) + m.age
    # Without previous runs every age is 1: weight = family weight x range / members.
    for m in members:
        f = config.family(m.model)
        m.weight = config.family_weight(f) * m.weight * m.age / ages[f]
    by_run = {(m.model, m.run): m.weight for m in members}
    for entry in models:
        run = datetime.strptime(entry["run"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        entry["family_weight"] = config.family_weight(entry["family"])
        entry["family_members"] = count[entry["family"]]
        entry["member_weight"] = round(by_run[(entry["model"], run)], 5)


def _hourly_fields(
    s: dict[str, np.ndarray],
    t2m: np.ndarray | None,
    t2m_raw: np.ndarray | None,
    r: ModelRead,
    hours: list[datetime],
    n: int,
    step: int,
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Hourly (values, native) of one model's kept members; NaN where absent."""
    empty = (np.full((n, len(hours)), np.nan), np.zeros((n, len(hours)), dtype=bool))
    out = {}
    sources = {
        "t2m": t2m,
        "t2m_raw": t2m_raw,
        **{k: s.get(k) for k in ("u10", "v10", "lcc", "tcc")},
    }
    for name, values in sources.items():
        out[name] = empty if values is None else align.hourly_instant(values, r.times, hours, step)
    rain = align.total_precipitation(s)
    out["precip"] = (
        empty if rain is None else align.hourly_precipitation(rain, r.times, r.run, hours, step)
    )
    g = align.gust(s)
    out["gust"] = empty if g is None else align.hourly_max(g, r.times, hours, step)
    return out


@dataclass
class Features:
    x: np.ndarray  # (member, feature)
    variables: list[str]
    dropped: dict[str, str]
    entries: int


def features(
    a: Aligned, config: ClusterConfig, variables: dict[str, DistanceVariable] | None = None
) -> Features:
    """Normalised member vectors, such that the squared distance between two members is

        sum over variables of  weight * mean over valid steps of (difference / scale)^2

    Each variable is averaged over its own steps (the window length does not
    matter), and the variables are summed, not averaged: raising the weight of
    one (rain: 3) adds to the distance without diluting the others. A distance
    of 1 is one ``scale`` of difference on one variable of weight 1, all along.

    A distance variable missing from one model is dropped (the vector must be
    the same for every member, no imputation). A (variable, time) entry where a
    member has NaN is dropped for every member. A box variable's entries are
    (point, step) pairs: the mean runs over the box and the window alike.

    ``variables`` defaults to ``config.variables``. With none left, ``x`` has no
    column (the caller decides: one cluster, or an error).
    """
    model_names = {m["model"] for m in a.models}
    blocks, names, dropped = [], [], {}
    variables = config.variables if variables is None else variables
    for name, spec in variables.items():
        if spec.weight == 0:
            continue
        if name not in a.fields:
            dropped[name] = "not available to the clusters"
            continue
        missing = model_names - a.providers.get(name, set())
        if missing:
            dropped[name] = "absent from " + ", ".join(sorted(missing))
            continue
        values = a.fields[name]
        valid = ~np.any(np.isnan(values), axis=0)
        if name == "precip3h":
            # A step dry for every member says nothing about scenarios: kept in
            # the vector it would only dilute the other variables (the distance
            # is an average over entries), all the more with a heavy weight.
            wet = np.nanmax(np.where(np.isnan(values), 0.0, values), axis=0)
            valid &= wet >= config.dry_threshold
            values = _transform(values, config.precip_transform)
            if not valid.any() and (~np.any(np.isnan(a.fields[name]), axis=0)).any():
                dropped[name] = f"dry for every member (< {config.dry_threshold} mm / step)"
                continue
        if not valid.any():
            dropped[name] = "no time step valid for every member"
            continue
        n = int(valid.sum())
        blocks.append(values[:, valid] / spec.scale * np.sqrt(spec.weight / n))
        names.append(name)
    if not blocks:
        return Features(np.zeros((len(a.members), 0)), names, dropped, 0)
    x = np.concatenate(blocks, axis=1)
    if config.centering == "family":
        x = center_by_family(x, a.members, config)
    return Features(x, names, dropped, x.shape[1])


def center_by_family(x: np.ndarray, members: list[Member], config: ClusterConfig) -> np.ndarray:
    """Anomalies from each family's weighted mean, shifted back to the overall mean.

    A family whose forecast is offset as a whole (one model warmer at a point)
    then lands on the others: only the spread around its own mean, i.e. its
    scenarios, separates members. The price: a scenario carried by a whole
    family, not by the others, disappears too.
    """
    w = np.array([m.weight for m in members])
    fam = np.array([config.family(m.model) for m in members])
    overall = (w[:, None] * x).sum(axis=0) / w.sum()
    out = x.copy()
    for f in np.unique(fam):
        sel = fam == f
        mean = (w[sel, None] * x[sel]).sum(axis=0) / w[sel].sum()
        out[sel] = x[sel] - mean + overall
    return out


def _weighted_nanmean(values: np.ndarray, w: np.ndarray) -> np.ndarray:
    ok = ~np.isnan(values)
    num = np.sum(np.where(ok, values, 0.0) * w[:, None], axis=0)
    den = np.sum(np.where(ok, 1.0, 0.0) * w[:, None], axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(den > 0, num / den, np.nan)


def _round(values: np.ndarray, ndigits: int = 1) -> list:
    return [None if np.isnan(v) else round(float(v), ndigits) for v in values]


def mean_weights(
    members: list[Member], config: ClusterConfig, field_name: str | None = None
) -> np.ndarray:
    """Weights of ``members`` in a cluster mean of ``field_name``.

    Tubing weight (family weight x range factor / members of the family)
    times ``config.mean_factor``: family weight in the means, deterministic
    boost, per-parameter multiplier (config/means.yml).
    Membership and probabilities never use these factors.
    """
    factors: dict[tuple[str, bool], float] = {}  # a few models, many members
    out = np.empty(len(members))
    for k, m in enumerate(members):
        key = (m.model, m.deterministic)
        f = factors.get(key)
        if f is None:
            f = factors[key] = config.mean_factor(m.model, m.deterministic, field_name)
        out[k] = m.weight * f
    return out


def weighted_quantiles(values: np.ndarray, w: np.ndarray, qs: tuple[float, ...]) -> np.ndarray:
    """Weighted quantiles per column of ``values`` (member, time), NaN ignored:
    (len(qs), time). The value whose cumulative weight first reaches q."""
    out = np.full((len(qs), values.shape[1]), np.nan)
    for t in range(values.shape[1]):
        col = values[:, t]
        ok = ~np.isnan(col)
        if not ok.any():
            continue
        order = np.argsort(col[ok], kind="stable")
        v, ww = col[ok][order], w[ok][order]
        cum = np.cumsum(ww) / ww.sum()
        for k, q in enumerate(qs):
            out[k, t] = v[min(int(np.searchsorted(cum, q - 1e-12)), v.size - 1)]
    return out


def spread_entry(values: np.ndarray, w: np.ndarray) -> dict:
    """p10, p50 and p90 of the members of a cluster, per time."""
    q = weighted_quantiles(values, w, (0.1, 0.5, 0.9))
    return {"p10": _round(q[0]), "p50": _round(q[1]), "p90": _round(q[2])}


def cloud_modes(values: np.ndarray, w: np.ndarray) -> dict:
    """Per time: weight share above 50 % and the ``bimodal`` flag (a share at
    least ``BIMODAL_SHARE`` under ``BIMODAL_LOW`` and another above
    ``BIMODAL_HIGH``): stratus or sun, the mean describes neither."""
    ok = ~np.isnan(values)
    ww = np.where(ok, w[:, None], 0.0)
    den = ww.sum(axis=0)

    def share(mask: np.ndarray) -> np.ndarray:
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(den > 0, (ww * mask).sum(axis=0) / den, np.nan)

    v = np.where(ok, values, np.nan)
    with np.errstate(invalid="ignore"):
        low, high = share(v < BIMODAL_LOW), share(v > BIMODAL_HIGH)
        above = share(v > 50.0)
    bimodal = (low >= BIMODAL_SHARE) & (high >= BIMODAL_SHARE)
    return {
        "prob_above_50": _round(above, 2),
        "bimodal": [bool(b) for b in bimodal],
    }


DETAIL_COLUMNS = ("model", "run", "member", "value", "weight")


def detail_rows(members: list[Member], values: np.ndarray, w: np.ndarray) -> list[list[list]]:
    """Per time, one row per member with a value: model, run, member, raw value
    and its weight in the cluster mean at that time (shares summing to 1).

    ``w`` is one weight per member, or (member, time) for the hourly means.
    """
    ww = w if w.ndim == 2 else np.broadcast_to(w[:, None], values.shape)
    ok = ~np.isnan(values)
    ww = np.where(ok, ww, 0.0)
    den = ww.sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        share = np.where(den > 0, ww / den, 0.0)
    runs = [None if m.run is None else m.run.strftime("%Y-%m-%dT%H:%M:%SZ") for m in members]
    out = []
    for t in range(values.shape[1]):
        out.append(
            [
                [
                    m.model,
                    runs[k],
                    m.number,
                    round(float(values[k, t]), 2),
                    round(float(share[k, t]), 5),
                ]
                for k, m in enumerate(members)
                if ok[k, t]
            ]
        )
    return out


def summarise(
    idx: np.ndarray,
    a: Aligned,
    config: ClusterConfig,
    members: list[Member],
    detail: bool = False,
) -> dict:
    """Weighted mean series of one cluster (weights of config/means.yml).

    ``detail``: also every member's raw value (t2m without altitude correction)
    and weight in each mean (``detail_rows``), under ``detail``.

    A step that no member of the cluster reaches (runs ending before the end
    of the window: a cluster of AROME-PE and ICON-D2-EPS members) takes the
    mean of every member of the window there, listed in ``window_mean_steps``,
    instead of a null in the middle of a series.
    """
    sub = [members[i] for i in idx]
    f = {k: v[idx] for k, v in a.fields.items()}
    in_cluster = sorted({m.model for m in sub})
    series = {}
    rows: dict[str, list] = {}
    gap = _uncovered(f["t2m"], a.fields["t2m"])

    def mean(
        source: str, values: np.ndarray | None = None, everyone: np.ndarray | None = None
    ) -> np.ndarray:
        values = f[source] if values is None else values
        out = _weighted_nanmean(values, mean_weights(sub, config, source))
        if gap.any():
            allv = a.fields[source] if everyone is None else everyone
            w_all = mean_weights(members, config, source)
            out[gap] = _weighted_nanmean(allv[:, gap], w_all)
        return out

    def put(name: str, values: np.ndarray, source: str, raw: np.ndarray | None = None) -> None:
        provided = sorted(set(in_cluster) & a.providers.get(source, set()))
        entry = {"units": DISPLAY_UNITS[name], "values": _round(values)}
        if config.spread and raw is not None and len(idx) > 1:
            w = mean_weights(sub, config, source)
            entry["spread"] = spread_entry(raw, w)
            if name.startswith("cloud_"):
                entry |= cloud_modes(raw, w)
        if len(provided) < len(in_cluster):
            entry["provided_by"] = f"fournie par {len(provided)} modèles sur {len(in_cluster)}"
            entry["models"] = provided
        series[name] = entry
        if detail and name != "wind_direction":
            shown = f["t2m_raw"] if name == "temperature" else raw
            if shown is None:
                shown = f[source]
            rows[name] = detail_rows(sub, shown, mean_weights(sub, config, source))

    put("temperature", mean("t2m"), "t2m", f["t2m"])
    put("precipitation", mean("precip3h"), "precip3h", f["precip3h"])
    speed = derived.wind_speed(f["u10"], f["v10"])
    speed_all = derived.wind_speed(a.fields["u10"], a.fields["v10"])
    put("wind_speed", mean("u10", speed, speed_all), "u10", speed)
    u, v = mean("u10"), mean("v10")
    put("wind_direction", derived.wind_direction(u, v), "u10")
    put("wind_gust", mean("gust"), "gust", f["gust"])
    put("cloud_l", mean("lcc"), "lcc", f["lcc"])
    put("cloud_total", mean("tcc"), "tcc", f["tcc"])
    if config.engine == "synoptic":
        put("pressure_msl", mean("mslp_point"), "mslp_point")
    by_model: dict[str, int] = {}
    for i in idx:
        by_model[members[i].model] = by_model.get(members[i].model, 0) + 1
    previous = [m for m in sub if m.previous]
    out = {
        "size": len(idx),
        "by_model": by_model,
        "members": _member_ids([m for m in sub if not m.previous]),
        "sourcing": _sourcing(sub, f["t2m"]),
        "series": series,
    }
    if previous:
        # Members of the previous runs (counted in by_model and sourcing too).
        out["previous_members"] = _member_ids(previous)
    if gap.any():
        out["window_mean_steps"] = [int(k) for k in np.nonzero(gap)[0]]
    if detail:
        out["detail"] = rows
    if a.hourly is not None:
        out["hourly"] = summarise_hourly(idx, a.hourly, config, sub, detail, members)
    return out


def _uncovered(cluster_t2m: np.ndarray, window_t2m: np.ndarray) -> np.ndarray:
    """Steps where no member of the cluster has a value but some member of the window has."""
    none_in = np.all(np.isnan(cluster_t2m), axis=0)
    some_out = ~np.all(np.isnan(window_t2m), axis=0)
    return none_in & some_out


def _member_ids(members: list[Member]) -> dict[str, list[int]]:
    """Member numbers of a cluster, by model."""
    out: dict[str, list[int]] = {}
    for m in members:
        out.setdefault(m.model, []).append(m.number)
    return {k: sorted(v) for k, v in out.items()}


def _sourcing(members: list[Member], values: np.ndarray, keep=None) -> dict[str, list[int]]:
    """Per model, how many of the cluster's members have a value at each time.

    ``values`` (member, time) is the temperature; ``keep`` (same shape, bool)
    further restricts the count (e.g. native or smoothed hourly values).
    """
    ok = ~np.isnan(values)
    if keep is not None:
        ok &= keep
    out: dict[str, np.ndarray] = {}
    for k, m in enumerate(members):
        out[m.model] = out.get(m.model, 0) + ok[k].astype(int)
    return {model: [int(x) for x in counts] for model, counts in out.items() if counts.any()}


def summarise_hourly(
    idx: np.ndarray,
    h: Hourly,
    config: ClusterConfig,
    members: list[Member],
    detail: bool = False,
    everyone: list[Member] | None = None,
) -> dict:
    """Hourly weighted means of one cluster; smoothed values weigh ``interpolated_weight``.

    Each series says which models of the cluster were smoothed from a coarser
    step there (``smoothed``) and the share of the weight they carry. With
    ``everyone`` (every member of the window), an hour that no member of the
    cluster reaches takes the mean of the window (``window_mean_hours``).
    """
    f = {k: v[idx] for k, v in h.fields.items()}
    nat = {k: v[idx] for k, v in h.native.items()}
    gap = (
        _uncovered(f["t2m"], h.fields["t2m"])
        if everyone is not None
        else np.zeros(f["t2m"].shape[1], dtype=bool)
    )

    def weights(name: str) -> np.ndarray:
        factor = np.where(nat[name], 1.0, config.interpolated_weight)
        w = mean_weights(members, config, name)
        return w[:, None] * np.where(np.isnan(f[name]), 0.0, factor)

    def mean_of(values: np.ndarray, ww: np.ndarray) -> np.ndarray:
        den = ww.sum(axis=0)
        num = np.where(ww > 0, values, 0.0) * ww
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(den > 0, num.sum(axis=0) / den, np.nan)

    def window_mean(name: str, values: np.ndarray) -> np.ndarray:
        factor = np.where(h.native[name], 1.0, config.interpolated_weight)
        w = mean_weights(everyone, config, name)
        return mean_of(values, w[:, None] * np.where(np.isnan(h.fields[name]), 0.0, factor))

    def mean(values: np.ndarray, ww: np.ndarray, name: str = "", all_values=None) -> np.ndarray:
        out = mean_of(values, ww)
        if gap.any() and name:
            full = h.fields[name] if all_values is None else all_values
            out[gap] = window_mean(name, full)[gap]
        return out

    series = {}
    rows: dict[str, list] = {}

    def put(name: str, values: np.ndarray, source: str, all_values=None) -> None:
        ww = weights(source)
        if detail:
            shown = f["t2m_raw"] if source == "t2m" else values
            rows[name] = detail_rows(members, shown, ww)
        entry = {
            "units": DISPLAY_UNITS[name],
            "values": _round(mean(values, ww, source, all_values)),
        }
        smoothed_rows = ~nat[source] & ~np.isnan(f[source])
        smoothed = sorted({members[i].model for i in np.nonzero(smoothed_rows.any(axis=1))[0]})
        if smoothed:
            total = ww.sum()
            entry["smoothed"] = smoothed
            entry["smoothed_share"] = (
                round(float(ww[smoothed_rows].sum() / total), 2) if total else None
            )
        series[name] = entry

    sourcing = {
        "native": _sourcing(members, f["t2m"], nat["t2m"]),
        "smoothed": _sourcing(members, f["t2m"], ~nat["t2m"]),
    }
    put("temperature", f["t2m"], "t2m")
    put("precipitation", f["precip"], "precip")
    speed_all = derived.wind_speed(h.fields["u10"], h.fields["v10"])
    put("wind_speed", derived.wind_speed(f["u10"], f["v10"]), "u10", speed_all)
    u = mean(f["u10"], weights("u10"), "u10")
    v = mean(f["v10"], weights("v10"), "v10")
    series["wind_direction"] = {
        "units": DISPLAY_UNITS["wind_direction"],
        "values": _round(derived.wind_direction(u, v)),
    }
    put("wind_gust", f["gust"], "gust")
    put("cloud_l", f["lcc"], "lcc")
    put("cloud_total", f["tcc"], "tcc")
    out = {"sourcing": sourcing, "series": series}
    if gap.any():
        out["window_mean_hours"] = [int(k) for k in np.nonzero(gap)[0]]
    if detail:
        out["detail"] = rows
    return out


def _member_ref(m: Member) -> dict:
    """A member in the output: model and number (and run, for a previous run)."""
    out: dict = {"model": m.model, "member": m.number}
    if m.previous and m.run is not None:
        out |= {"run": m.run.strftime("%Y-%m-%dT%H:%M:%SZ"), "previous": True}
    return out


@dataclass
class ClusterResult:
    body: dict
    tubing: TubingResult
    timing: dict[str, float] = field(default_factory=dict)
    aligned: Aligned | None = None
    target: float | None = None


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
    now: datetime | None = None,
    tz: str | None = None,
    step: int | None = None,
    hourly: bool = True,
    variables: dict[str, DistanceVariable] | None = None,
    detail: bool = False,
) -> ClusterResult:
    """One window: tubing and cluster summaries (``cluster_days`` for the API).

    ``variables``: the window's distance variables (default ``config.variables``).
    ``detail``: every member's raw value and weight in each cluster mean.
    With none usable (rain only, dry everywhere), ``config.single_when_empty``
    gives one cluster of every member; otherwise ``ValueError``.
    """
    timing: dict[str, float] = {}
    t0 = time.perf_counter()
    target, source = target_elevation(reads, lat, lon, elevation=elevation, dem=dem)
    a = align_members(
        reads,
        config,
        target,
        start=start,
        end=end,
        now=now,
        tz=tz,
        step=step,
        hourly=hourly,
        variables=variables,
    )
    t1 = time.perf_counter()
    timing["align_ms"] = (t1 - t0) * 1000
    feats = features(a, config, variables)
    w = np.array([m.weight for m in a.members])
    if feats.x.shape[1] == 0:
        if not config.single_when_empty:
            raise ValueError("no distance variable available for every model")
        n = len(a.members)
        tb = TubingResult(np.zeros(0), np.zeros(n), 0.0, 0.0, np.arange(n))
    else:
        tb = tubing(
            feats.x,
            w,
            fraction=config.central_variance_fraction,
            max_std=config.central_std,
            radius=config.window_radius(feats.variables, variables),
        )
    t2 = time.perf_counter()
    timing["cluster_ms"] = (t2 - t1) * 1000
    central_share, tube_shares = tb.shares(w)
    clusters = [
        {"kind": "central", "probability": round(central_share, 3)}
        | summarise(tb.central, a, config, a.members, detail)
    ]
    best = max([central_share, *tube_shares])
    small = [
        (t, p)
        for t, p in zip(tb.tubes, tube_shares, strict=True)
        if p < config.min_probability and p < best
    ]
    small_ids = {id(t) for t, _ in small}
    grouped = len(small) >= config.others_min_tubes
    for tube, share in zip(tb.tubes, tube_shares, strict=True):
        if config.min_probability > 0 and id(tube) in small_ids and grouped:
            continue
        ext = a.members[tube.extreme]
        clusters.append(
            {
                "kind": "tube",
                "probability": round(share, 3),
                "extreme": _member_ref(ext),
                "distance": round(float(tb.distances[tube.extreme]), 3),
            }
            | summarise(tube.members, a, config, a.members, detail)
        )
    if small and len(small) >= config.others_min_tubes:
        # Tubes below min_probability are grouped: one "others" entry, shown
        # after the scenarios, with the extremes it gathers.
        idx = np.unique(np.concatenate([t.members for t, _ in small]))
        clusters.append(
            {
                "kind": "others",
                "probability": round(sum(p for _, p in small), 3),
                "tubes": len(small),
                "extremes": [_member_ref(a.members[t.extreme]) for t, _ in small],
            }
            | summarise(idx, a, config, a.members, detail)
        )
    candidates = [k for k, c in enumerate(clusters) if c["kind"] != "others"]
    order = sorted(candidates, key=lambda k: -clusters[k]["probability"])
    timing["summary_ms"] = (time.perf_counter() - t2) * 1000
    body = {
        "point": {"lat": lat, "lon": lon},
        "elevation": {"target": None if target is None else round(target, 1), "source": source},
        "window": {
            "start": a.times[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": a.times[-1].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "step_hours": step or config.step_hours,
        },
        "times": [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in a.times],
        "hourly": None
        if a.hourly is None
        else {
            "times": [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in a.hourly.times],
            "until_day": config.hourly_until_day,
            "timezone": tz or config.timezone,
            "interpolated_weight": config.interpolated_weight,
        },
        "models": a.models,
        "excluded_models": a.excluded,
        "distance": {
            "variables": feats.variables,
            "dropped": feats.dropped,
            "entries": feats.entries,
            "criterion": config.criterion,
            "centering": config.centering,
            "radius": round(tb.radius, 3),
            "spread": round(float(np.sqrt(tb.total_variance)), 3),
        },
        "members": len(a.members),
        "clusters": clusters,
        "most_likely": order[0],
        "config": config.fingerprint,
    }
    if detail:
        body["detail_columns"] = list(DETAIL_COLUMNS)
    if config.engine != "surface":
        body["engine"] = config.engine
        if not feats.variables:
            body["distance"]["single"] = "no distance variable left: one cluster"
    return ClusterResult(body, tb, timing, a, target)


def _midnight_after(now: datetime, days: int, zone: ZoneInfo) -> datetime:
    """Midnight (UTC) at the end of local day J + ``days``, J the local date of ``now``."""
    day = now.astimezone(zone).date() + timedelta(days=days + 1)
    return datetime.combine(day, datetime.min.time(), zone).astimezone(UTC)


@dataclass
class DayWindow:
    """One API window: local days ``days`` (0 = J), valid times after ``after``
    (exclusive, None for the first window) up to ``end``."""

    days: list[int]
    after: datetime | None
    end: datetime


def day_windows(
    now: datetime, config: ClusterConfig, tz: str | None = None, until_day: int | None = None
) -> list[DayWindow]:
    """The first window (J to J + ``first_until_day``), then one window per local day."""
    zone = ZoneInfo(tz or config.timezone)
    last = config.until_day if until_day is None else until_day
    first = min(config.first_until_day, last)
    out = [DayWindow(list(range(first + 1)), None, _midnight_after(now, first, zone))]
    for d in range(first + 1, last + 1):
        out.append(DayWindow([d], out[-1].end, _midnight_after(now, d, zone)))
    return out


@dataclass
class DaysResult:
    body: dict
    windows: list[ClusterResult]
    timing: dict[str, float] = field(default_factory=dict)


_SHARED = ("point", "elevation", "hourly", "config")


def cluster_days(
    reads: list[ModelRead],
    lat: float,
    lon: float,
    config: ClusterConfig,
    *,
    elevation: float | None = None,
    dem: Callable[[float, float], float | None] | None = None,
    now: datetime | None = None,
    tz: str | None = None,
    until_day: int | None = None,
    detail: bool = False,
) -> DaysResult:
    """Clusters per window (``day_windows``): one tubing each, with the models
    covering at least ``min_coverage`` of the window.

    The first window starts one step after the latest run, ends at midnight
    (local) at the end of J + ``first_until_day`` and carries the hourly series;
    it is stretched to the step that holds the last hourly value, and the next
    window starts after its last time. A day window takes the finest of
    ``window_steps`` admitting the same models as the coarsest. A window that
    no model covers is listed with an ``error``; ``ValueError`` if none works.
    """
    latest = max(r.run for r in reads)
    if now is None:
        now = latest + timedelta(hours=1)
    base = config.step_hours
    results: list[ClusterResult] = []
    windows: list[dict] = []
    shared: dict = {}
    timing: dict[str, float] = {}
    previous_end: datetime | None = None
    errors = []
    zone = ZoneInfo(tz or config.timezone)
    for w in day_windows(now, config, tz, until_day):
        first = w.after is None
        dates = [(now.astimezone(zone).date() + timedelta(days=d)).isoformat() for d in w.days]
        entry: dict = {"days": w.days, "dates": dates}
        if first:
            start = latest + timedelta(hours=base)
            end = w.end + timedelta(hours=base - 1)  # step holding the last hourly value
            step = base
        else:
            after = max(w.after, previous_end or w.after)
            start = after + timedelta(seconds=1)
            end = w.end
            step = _window_step(reads, config, start, end)
        try:
            res = cluster_point(
                reads,
                lat,
                lon,
                config,
                elevation=elevation,
                dem=dem,
                start=start,
                end=end,
                now=now,
                tz=tz,
                step=step,
                hourly=first,
                variables=config.variables_for(w.days),
                detail=detail,
            )
        except ValueError as exc:
            errors.append(str(exc))
            grid = align.time_grid(start, end, step)
            entry["window"] = {
                "start": grid[0].strftime("%Y-%m-%dT%H:%M:%SZ") if grid else None,
                "end": grid[-1].strftime("%Y-%m-%dT%H:%M:%SZ") if grid else None,
                "step_hours": step,
            }
            entry["error"] = str(exc)
            entry["excluded_models"] = [
                _excluded(r, cov, config)
                for r in reads
                if (cov := coverage(r, grid, step)) < config.min_coverage - 1e-9
            ]
            windows.append(entry)
            previous_end = grid[-1] if grid else end
            continue
        previous_end = res.aligned.times[-1]
        results.append(res)
        for k, v in res.timing.items():
            timing[k] = timing.get(k, 0.0) + v
        body = res.body
        for k in _SHARED:
            if k in body and (k not in shared or shared[k] is None):
                shared[k] = body[k]
        windows.append(entry | {k: v for k, v in body.items() if k not in _SHARED})
    if not results:
        raise ValueError(errors[0] if errors else "no window")
    out = {
        "point": shared["point"],
        "elevation": shared["elevation"],
        "timezone": tz or config.timezone,
        "hourly": shared.get("hourly"),
        "windows": windows,
        "config": config.fingerprint,
    }
    if config.engine != "surface":
        out["engine"] = config.engine
    return DaysResult(out, results, timing)


def _window_step(
    reads: list[ModelRead], config: ClusterConfig, start: datetime, end: datetime
) -> int:
    """Finest of ``window_steps`` admitting the same models as the coarsest."""
    steps = sorted(set(config.window_steps) | {config.step_hours})
    eps = 1e-9

    def admitted(step: int) -> set[str]:
        grid = align.time_grid(start, end, step)
        return {r.model for r in reads if coverage(r, grid, step) >= config.min_coverage - eps}

    coarse = admitted(steps[-1])
    for step in steps[:-1]:
        if admitted(step) >= coarse:
            return step
    return steps[-1]


def read_models(
    stores: Mapping[str, RunStore],
    lat: float,
    lon: float,
    box: BoxPlan | None = None,
    previous: bool = False,
) -> tuple[list[ModelRead], dict[str, Exception]]:
    """Read every model; a model without run or outside its grid is reported, not fatal.

    Every chunk of every model is fetched in one concurrent pass of Zarr's
    event loop (``point.reader.read_many``): the file reads and decompressions
    overlap. Python threads gave no gain, Zarr serialising them on its loop.
    ``read_ms`` of each read is then the time of the whole pass, ``box_ms``
    that of the box pass in it.

    With ``box``, a second pass reads its variables on the box for every model
    whose run lasts past ``box.after`` (``ModelRead.box``); a model whose box
    cannot be read (ICON grid) simply has none.

    With ``previous``, the run before the latest one of each model is read in
    the same pass (``ModelRead.previous``, after the latest reads); a model
    without one, or whose previous run fails, simply has none (no error).
    """
    t0 = time.perf_counter()
    requests, keys, errors = [], [], {}
    for name, store in stores.items():
        try:
            req = _request(store, lat, lon)
        except (LookupError, ValueError) as exc:  # NoRun
            errors[name] = exc
            continue
        requests.append(req)
        keys.append((name, False))
    if previous:
        for (name, _), req in list(zip(keys, requests, strict=True)):
            try:
                requests.append(_request(stores[name], lat, lon, req.run))
            except (LookupError, ValueError):  # no previous run
                continue
            keys.append((name, True))
    results = read_many(requests)
    by_key = dict(zip(keys, requests, strict=True))
    latest_run = {name: req.run for (name, prev), req in by_key.items() if not prev}
    box_reqs, box_keys = [], []
    if box is not None:
        for key, res in zip(keys, results, strict=True):
            if isinstance(res, Exception) or (box.after is not None and res.times[-1] < box.after):
                continue
            req = by_key[key]
            box_reqs.append(
                BoxRequest(
                    req.source, key[0], req.run, box.lats, box.lons, box.variables, box.start
                )
            )
            box_keys.append(key)
    t_box = time.perf_counter()
    boxes = {
        k: b
        for k, b in zip(box_keys, read_boxes(box_reqs), strict=True)
        if not isinstance(b, Exception)
    }
    box_ms = (time.perf_counter() - t_box) * 1000 if box_reqs else 0.0
    read_ms = (time.perf_counter() - t0) * 1000
    reads = []
    for key, res in zip(keys, results, strict=True):
        name, prev = key
        if isinstance(res, Exception):  # OutOfDomain
            if not prev:
                errors[name] = res
            continue
        r = _model_read(res, read_ms)
        r.box_ms = box_ms
        if prev:
            r.previous = True
            r.age_hours = (latest_run[name] - r.run).total_seconds() / 3600
        b = boxes.get(key)
        if b is not None:
            r.box = {k: np.asarray(v, dtype=float) for k, v in b.series.items()}
            r.box_times = list(b.times)
        reads.append(r)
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
