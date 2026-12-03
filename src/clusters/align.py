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
