"""Put the members of every model on one valid-time grid (docs/clusters.md, "Alignement").

Models differ in run hour, time step (AROME hourly, PEARP hourly then 3-hourly
after +48 h, IFS-ENS 3-hourly) and range. The common grid is a list of valid
times at multiples of ``step`` hours UTC:

- instantaneous fields (t2m, u10, v10, lcc, tcc) are taken at the grid time
  itself, NaN if the model has no value there (no time interpolation);
- precipitation is the amount over the ``step`` hours ending at the grid time,
  from the stored "per step" amounts: their running sum gives the total since
  the run start, known at each time with a value (and 0 at the run start), and
  the window amount is a difference of two known totals, NaN otherwise. A value
  that follows a NaN covers both steps (``ingest.mf_paquets_zarr.per_step``),
  which this running sum respects;
- gusts are the maximum of the stored values falling in the window.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

import numpy as np

from point import derived


def time_grid(start: datetime, end: datetime, step_hours: int) -> list[datetime]:
    """Valid times at multiples of ``step_hours`` UTC, ``start`` rounded up, up to ``end``."""
    step = timedelta(hours=step_hours)
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    t = midnight + step * -(-(start - midnight) // step)  # ceil
    out = []
    while t <= end:
        out.append(t)
        t += step
    return out


def instant(values: np.ndarray, times: Sequence[datetime], grid: Sequence[datetime]) -> np.ndarray:
    """(member, time) values picked at the grid times; NaN where the model has none."""
    index = {t: i for i, t in enumerate(times)}
    out = np.full((values.shape[0], len(grid)), np.nan)
    for g, t in enumerate(grid):
        i = index.get(t)
        if i is not None:
            out[:, g] = values[:, i]
    return out


def accumulate(
    per_step: np.ndarray,
    times: Sequence[datetime],
    run: datetime,
    grid: Sequence[datetime],
    step_hours: int,
) -> np.ndarray:
    """(member, time) amounts per stored step -> amounts over the window ending at each grid time."""
    m = per_step.shape[0]
    known = ~np.isnan(per_step)
    total = np.cumsum(np.where(known, per_step, 0.0), axis=1)
    total = np.where(known, total, np.nan)
    # Total since the run start, by valid time; the run start itself is 0.
    at = {run: np.zeros(m)}
    for i, t in enumerate(times):
        if t == run:
            continue
        at[t] = total[:, i]
    out = np.full((m, len(grid)), np.nan)
    width = timedelta(hours=step_hours)
    for g, t in enumerate(grid):
        a, b = at.get(t - width), at.get(t)
        if a is not None and b is not None:
            out[:, g] = np.maximum(b - a, 0.0)
    return out


def window_max(
    values: np.ndarray, times: Sequence[datetime], grid: Sequence[datetime], step_hours: int
) -> np.ndarray:
    """Maximum of the stored values in (t - step, t]; NaN if none."""
    t_arr = np.array([t.timestamp() for t in times])
    out = np.full((values.shape[0], len(grid)), np.nan)
    for g, t in enumerate(grid):
        sel = (t_arr > t.timestamp() - step_hours * 3600) & (t_arr <= t.timestamp())
        if sel.any():
            block = values[:, sel]
            ok = ~np.all(np.isnan(block), axis=1)
            out[ok, g] = np.nanmax(block[ok], axis=1)
    return out


def total_precipitation(series: dict[str, np.ndarray]) -> np.ndarray | None:
    """Total precipitation per step, whatever the model stores (as ``point.reader.derive``)."""
    stored = series.get("precip_total", series.get("precip"))
    if stored is not None:
        return np.asarray(stored, dtype=float)
    parts = [series.get(n) for n in ("rain", "snow", "graupel")]
    if all(p is None for p in parts):
        return None
    return derived.total_precipitation(*parts)


def gust(series: dict[str, np.ndarray]) -> np.ndarray | None:
    if "gust10" in series:
        return np.asarray(series["gust10"], dtype=float)
    if "gust_u10" in series and "gust_v10" in series:
        return derived.wind_speed(series["gust_u10"], series["gust_v10"])
    return None


# --------------------------------------------------------------------------- hourly service
# Hourly series per member for the short range. A model without a value at an
# hour gets one smoothed from its coarser steps, flagged ``native=False`` so the
# cluster means can give it a lower weight.


def _mask_groups(values: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Members grouped by their pattern of stored values: (member rows, known times).

    Members of one model nearly always share it (NaN at the run start only), so
    the time search below runs once per group, not once per member.
    """
    known = ~np.isnan(values)
    if known.shape[0] == 0:
        return []
    if (known == known[0]).all():
        return [(np.arange(known.shape[0]), known[0])]
    patterns, inverse = np.unique(known, axis=0, return_inverse=True)
    inverse = inverse.reshape(-1)
    return [(np.flatnonzero(inverse == k), patterns[k]) for k in range(len(patterns))]


def _timestamps(times: Sequence[datetime]) -> np.ndarray:
    return np.array([x.timestamp() for x in times], dtype=float)


def hourly_instant(
    values: np.ndarray, times: Sequence[datetime], hours: Sequence[datetime], max_gap_hours: int
) -> tuple[np.ndarray, np.ndarray]:
    """(member, hour) values and native mask: exact value, else linear in time between
    the surrounding stored values if at most ``max_gap_hours`` apart, else NaN."""
    t = _timestamps(times)
    h = _timestamps(hours)
    out = np.full((values.shape[0], len(hours)), np.nan)
    native = np.zeros(out.shape, dtype=bool)
    max_gap = max_gap_hours * 3600
    for rows, ok in _mask_groups(values):
        tk = t[ok]
        n = tk.size
        if n == 0:
            continue
        vk = values[np.ix_(rows, np.flatnonzero(ok))]
        i = np.searchsorted(tk, h, side="left")
        hi = np.minimum(i, n - 1)
        lo = np.maximum(i - 1, 0)
        exact = (i < n) & (tk[hi] == h)
        inner = ~exact & (i > 0) & (i < n) & (tk[hi] - tk[lo] <= max_gap)
        a = np.where(exact, hi, lo)
        span = np.where(inner, tk[hi] - tk[a], 1.0)
        x = (h - tk[a]) / span
        va, vb = vk[:, a], vk[:, hi]
        value = np.where(exact, va, va + x * (vb - va))
        cols = np.flatnonzero(exact | inner)
        out[np.ix_(rows, cols)] = value[:, cols]
        native[np.ix_(rows, np.flatnonzero(exact))] = True
    return out, native


def hourly_precipitation(
    per_step: np.ndarray,
    times: Sequence[datetime],
    run: datetime,
    hours: Sequence[datetime],
    max_gap_hours: int,
) -> tuple[np.ndarray, np.ndarray]:
    """(member, hour) amounts over the hour ending at each time, and native mask.

    The total since the run start is known at each stored time with a value
    (0 at the run start); it is interpolated linearly in between, so a 3 h
    amount is spread evenly over its three hours. Native when both ends of the
    hour are stored times.
    """
    m = per_step.shape[0]
    known = ~np.isnan(per_step)
    total = np.where(known, np.cumsum(np.where(known, per_step, 0.0), axis=1), np.nan)
    t = [run, *(x for x in times if x != run)]
    cols = [np.zeros(m), *(total[:, i] for i, x in enumerate(times) if x != run)]
    cum = np.stack(cols, axis=1)
    edges = [hours[0] - timedelta(hours=1), *hours]
    c, n = hourly_instant(cum, t, edges, max_gap_hours)
    amount = np.maximum(c[:, 1:] - c[:, :-1], 0.0)
    return amount, n[:, 1:] & n[:, :-1]


def hourly_max(
    values: np.ndarray, times: Sequence[datetime], hours: Sequence[datetime], max_gap_hours: int
) -> tuple[np.ndarray, np.ndarray]:
    """Hourly maximum: the stored value at the hour, else the next stored value within
    ``max_gap_hours`` (the maximum over the longer step that contains the hour)."""
    t = _timestamps(times)
    h = _timestamps(hours)
    out = np.full((values.shape[0], len(hours)), np.nan)
    native = np.zeros(out.shape, dtype=bool)
    for rows, ok in _mask_groups(values):
        tk = t[ok]
        if tk.size == 0:
            continue
        vk = values[np.ix_(rows, np.flatnonzero(ok))]
        i = np.searchsorted(tk, h, side="left")
        ic = np.minimum(i, tk.size - 1)
        hit = (i < tk.size) & (tk[ic] - h < max_gap_hours * 3600)
        cols = np.flatnonzero(hit)
        out[np.ix_(rows, cols)] = vk[:, ic[cols]]
        native[np.ix_(rows, cols)] = (tk[ic[cols]] == h[cols])[None, :]
    return out, native
