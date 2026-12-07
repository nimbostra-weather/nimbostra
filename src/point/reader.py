"""Read a forecast at one point from the published Zarr stores (one run per model).

- ``RunStore`` finds the run to read (``latest.json``) and caches open groups.
- ``read_raw`` interpolates every stored variable at (lat, lon): bilinear on the
  native grid, or nearest grid point. A NaN corner is dropped and the weights of
  the others renormalised, so coastal and edge points still get a value.
- ``derive`` adds the read-time quantities of CLAUDE.md: altitude correction,
  wind, gusts, dewpoint, wet-bulb, precipitation type, rain-snow limit
  estimate and apparent temperature.

Unstructured grids (ICON, dimension ``cell``): the point is read from its 4
nearest cells, weighted by inverse squared distance (``bilinear``), or from the
nearest one (``nearest``). A point with no cell within ``MAX_CELL_KM``, or whose
nearest cell lies less than ``MIN_EDGE_KM`` from the edge of the model domain
(``edge_distance`` stored by the conversion), is ``OutOfDomain``: the edge of a
limited-area model is driven by its parent model and not worth serving.

Ensembles (IFS-ENS, AROME-PE): ``read_raw(..., member=None)`` reads every member,
each series is then (member, time), and ``derive`` works member by member. A
deterministic store has a single member 0, read by default.

No GRIB is read here: only Zarr chunks (deterministic: 1 x all lead times x
32 x 32 points; ensembles: all members x all lead times x 8 x 8 points;
ICON: all lead times x 1024 cells, read with an orthogonal selection of the
nearest cells).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
import zarr
from numcodecs import Zstd
from zarr.codecs import BytesCodec, ZstdCodec
from zarr.core.sync import sync as zarr_sync
from zarr.storage import LocalStore

from point import derived
from point.cells import CellIndex

LATEST = "latest.json"
# Published stores of a model: ``<run tag>.zarr`` (a store being written has another name).
STORE_NAME = re.compile(r"^(\d{8}T\d{2}Z)\.zarr$")
Method = Literal["bilinear", "nearest"]
# Below this share of the total bilinear weight, valid corners are too far: NaN.
MIN_WEIGHT = 0.25
# Unstructured grids: cells interpolated, farthest cell read (km), minimum
# distance of the nearest cell to the edge of the model domain (km).
CELL_NEIGHBOURS = 4
MAX_CELL_KM = 5.0
MIN_EDGE_KM = 20.0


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


@dataclass(frozen=True)
class OpenRun:
    """A published run opened once: ``surface`` group, axes and array handles.

    Stores are replaced by rename, never modified in place, so the axes and the
    array metadata read here stay valid as long as the run is published: each
    point read then only fetches the data chunks.
    """

    group: zarr.Group
    lats: np.ndarray
    lons: np.ndarray
    seconds: np.ndarray  # lead times, seconds after the run
    members: list[int]
    arrays: dict[str, zarr.Array]  # stored variables (axes excluded)
    dims: dict[str, tuple[str, ...]]
    units: dict[str, str]
    # Unstructured grid (ICON): nearest-cell index and distance of each cell to
    # the domain edge (km, None if not stored). None on a regular grid, whose
    # ``lats``/``lons`` are then the axes; here they are per cell. ``edge`` is
    # left on disk (a zarr array) and only the nearest cell's value is read.
    cells: CellIndex | None = None
    edge: np.ndarray | zarr.Array | None = None

    def bounds(self) -> tuple[float, float, float, float]:
        """(lat_min, lat_max, lon_min, lon_max) of the grid points or cell centres."""
        if self.cells is not None:
            return self.cells.bounds()
        return (
            float(self.lats.min()),
            float(self.lats.max()),
            float(self.lons.min()),
            float(self.lons.max()),
        )


AXES = ("lat", "lon", "time", "member")
# Unstructured stores: per-cell coordinates and the DWD cell numbers, not served.
CELL_AXES = (*AXES, "cell")
EDGE = "edge_distance"


def open_run(group: zarr.Group) -> OpenRun:
    """Read the axes (one concurrent fetch) and the array metadata of a ``surface`` group.

    A store with a ``cell`` axis (ICON) also builds the nearest-cell index, once
    per opened run. Its ``edge_distance`` is not loaded: the first ICON-D2-EPS
    stores chunk it by 64 cells, ~3000 files read in ~1.3 s; a point reads
    only the value of its nearest cell (one chunk).
    """
    handles = dict(group.arrays())
    unstructured = "cell" in handles
    lats, lons, seconds, members = fetch([(handles[a], (slice(None),)) for a in AXES])
    skip = (*CELL_AXES, EDGE) if unstructured else AXES
    arrays = {n: a for n, a in handles.items() if n not in skip}
    cells = CellIndex(lats, lons) if unstructured else None
    edge = handles.get(EDGE) if unstructured else None
    return OpenRun(
        group,
        np.asarray(lats),
        np.asarray(lons),
        np.asarray(seconds),
        [int(m) for m in members],
        arrays,
        {n: tuple(a.metadata.dimension_names or ()) for n, a in arrays.items()},
        {n: a.attrs.get("units", "") for n, a in arrays.items()},
        cells,
        edge,
    )


class RunStore:
    """Published runs of one model under ``root`` (e.g. ``$DATA_DIR/arome``)."""

    def __init__(self, root: Path, model: str, cache_size: int = 3) -> None:
        self.root = Path(root)
        self.model = model
        self._cache: OrderedDict[str, OpenRun] = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()

    def latest(self) -> tuple[datetime, Path]:
        p = self.root / LATEST
        try:
            payload = json.loads(p.read_text())
        except FileNotFoundError as exc:
            raise NoRun(f"{self.model}: no published run ({p} missing)") from exc
        return _parse_run(payload["run"]), self.root / payload["path"]

    def previous(self, latest: datetime | None = None) -> tuple[datetime, Path]:
        """The published store just before ``latest`` (default: the one of
        ``latest.json``), e.g. kept by ``convert --keep 2``; ``NoRun`` if none."""
        if latest is None:
            latest = self.latest()[0]
        best: tuple[datetime, Path] | None = None
        try:
            entries = list(self.root.iterdir())
        except FileNotFoundError as exc:
            raise NoRun(f"{self.model}: {self.root} missing") from exc
        for p in entries:
            m = STORE_NAME.match(p.name)
            if not m:
                continue
            run = datetime.strptime(m.group(1), "%Y%m%dT%HZ").replace(tzinfo=UTC)
            if run < latest and (best is None or run > best[0]) and p.is_dir():
                best = (run, p)
        if best is None:
            raise NoRun(f"{self.model}: no run before {latest:%Y-%m-%dT%HZ}")
        return best

    def open(self, path: Path) -> OpenRun:
        """Open a store (``surface`` group, axes, array handles), caching the most recent ones.

        Stores are replaced by rename, never modified in place, so a cached
        handle stays valid until its directory is pruned; the key is the path,
        and a new run always has a new path.
        """
        key = str(path)
        with self._lock:
            run = self._cache.get(key)
            if run is not None:
                self._cache.move_to_end(key)
                return run
        if not path.exists():
            raise NoRun(f"{self.model}: store {path} missing")
        run = open_run(zarr.open_group(str(path), mode="r")["surface"])
        with self._lock:
            self._cache[key] = run
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return run

    def group(self, path: Path) -> zarr.Group:
        """The cached ``surface`` group of a store (see ``open``)."""
        return self.open(path).group


def _async(array: zarr.Array):
    """The ``AsyncArray`` behind an array: public property since zarr 3.2."""
    return array.async_array if hasattr(array, "async_array") else array._async_array


def _zarr_fetch(items: Sequence[tuple[zarr.Array, tuple]]) -> list[np.ndarray]:
    """Read several (array, selection) with Zarr: one pass of its event loop."""
    if not items:
        return []

    def get(array: zarr.Array, sel: tuple):
        if any(isinstance(x, np.ndarray) for x in sel):  # nearest cells of an ICON grid
            return _async(array).get_orthogonal_selection(sel)
        return _async(array).getitem(sel)

    async def gather() -> list:
        return await asyncio.gather(*(get(a, sel) for a, sel in items))

    return [np.asarray(v) for v in zarr_sync(gather())]


# Direct chunk reads. Zarr's Python machinery costs ~1.5-2 ms per array read,
# whatever its size; the clusters read ~200 arrays (11 models x 2 runs x ~9
# variables), so this overhead, not the I/O or the decompression, was most of
# the read time (docs/lecture-point.md, "Lecture directe des chunks"). Arrays
# written by the conversions (Zarr v3, local store, regular chunks, bytes +
# zstd) are read here: chunk files read and decompressed in a thread pool
# (numcodecs releases the GIL), then sliced with numpy. Any other array
# (sharding, other codecs, remote store) goes through Zarr.
_ZSTD = Zstd()
_POOL: ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            workers = min(8, os.cpu_count() or 1)
            _POOL = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="chunks")
        return _POOL


@dataclass
class _Direct:
    """Plan of a direct read: wanted indices per axis and chunk files to read."""

    dtype: np.dtype
    chunk_shape: tuple[int, ...]
    fill: object
    index: list[np.ndarray]  # wanted indices along each axis
    squeeze: tuple  # integer selections: axis dropped from the result
    keys: list[tuple[int, ...]]  # chunk coordinates
    files: list[str]


def _direct_plan(array: zarr.Array, sel: tuple) -> _Direct | None:
    """Plan of ``array[sel]`` read without Zarr, or None if the array needs Zarr."""
    meta = array.metadata
    store = array.store_path.store
    if getattr(meta, "zarr_format", None) != 3 or not isinstance(store, LocalStore):
        return None
    # Regular grid only (``RegularChunkGrid``, ``RegularChunkGridMetadata`` since zarr 3.4).
    chunks = getattr(meta.chunk_grid, "chunk_shape", None)
    if chunks is None or not type(meta.chunk_grid).__name__.startswith("Regular"):
        return None
    codecs = meta.codecs
    if not codecs or not isinstance(codecs[0], BytesCodec) or len(codecs) > 2:
        return None  # sharding, transpose, filters...
    if len(codecs) == 2 and not isinstance(codecs[1], ZstdCodec):
        return None
    dtype = np.dtype(array.dtype)
    if dtype.kind not in "biuf":
        return None
    if dtype.itemsize > 1:
        endian = getattr(codecs[0].endian, "value", codecs[0].endian)  # enum before zarr 3.4
        dtype = dtype.newbyteorder(">" if endian == "big" else "<")
    shape = array.shape
    if len(sel) < len(shape):
        sel = (*sel, *(slice(None),) * (len(shape) - len(sel)))
    if len(sel) != len(shape):
        return None
    index, squeeze = [], []
    for size, s in zip(shape, sel, strict=True):
        if isinstance(s, slice):
            index.append(np.arange(*s.indices(size)))
            squeeze.append(slice(None))
        elif isinstance(s, (int, np.integer)) and 0 <= s < size:
            index.append(np.array([int(s)]))
            squeeze.append(0)
        elif isinstance(s, np.ndarray) and s.ndim == 1 and s.dtype.kind in "iu":
            if s.size and (s.min() < 0 or s.max() >= size):
                return None
            index.append(s.astype(np.int64))
            squeeze.append(slice(None))
        else:
            return None
    keys = list(
        itertools.product(*(np.unique(i // c).tolist() for i, c in zip(index, chunks, strict=True)))
    )
    base = os.path.join(str(store.root), array.store_path.path)
    files = [os.path.join(base, meta.encode_chunk_key(k)) for k in keys]
    return _Direct(dtype, tuple(chunks), meta.fill_value, index, tuple(squeeze), keys, files)


def _read_chunk(path: str, compressed: bool) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:  # never written: fill value
        return None
    return _ZSTD.decode(data) if compressed else data


def _contiguous(i: np.ndarray) -> bool:
    return i.size > 0 and int(i[-1]) - int(i[0]) == i.size - 1 and bool(np.all(np.diff(i) == 1))


def _as_slice(i: np.ndarray) -> slice:
    return slice(int(i[0]), int(i[-1]) + 1)


def _assemble(plan: _Direct, raws: list[bytes | None]) -> np.ndarray:
    out = np.full([i.size for i in plan.index], plan.fill, dtype=plan.dtype.newbyteorder("="))
    for key, raw in zip(plan.keys, raws, strict=True):
        if raw is None:
            continue
        block = np.frombuffer(raw, dtype=plan.dtype).reshape(plan.chunk_shape)
        dst, src = [], []
        for i, k, c in zip(plan.index, key, plan.chunk_shape, strict=True):
            inside = (i // c) == k
            dst.append(np.flatnonzero(inside))
            src.append(i[inside] - k * c)
        if all(_contiguous(d) and _contiguous(x) for d, x in zip(dst, src, strict=True)):
            # Plain slices (regular grids): a view, much cheaper than np.ix_.
            out[tuple(_as_slice(d) for d in dst)] = block[tuple(_as_slice(x) for x in src)]
        else:  # scattered cells of an ICON grid
            out[np.ix_(*dst)] = block[np.ix_(*src)]
    return out[plan.squeeze]


def fetch(items: Sequence[tuple[zarr.Array, tuple]]) -> list[np.ndarray]:
    """Read several (array, selection) at once.

    Arrays in the conversions' layout are read directly (``_direct_plan``):
    every chunk file of every array read and decompressed in one thread pool
    pass. The others go through one pass of Zarr's event loop
    (``array[selection]`` alone costs a round trip to Zarr's I/O thread per
    call). ``NIMBOSTRA_ZARR_READ=1`` sends everything through Zarr.
    """
    if not items:
        return []
    if os.environ.get("NIMBOSTRA_ZARR_READ") == "1":
        return _zarr_fetch(items)
    plans = [_direct_plan(a, sel) for a, sel in items]
    out: list[np.ndarray | None] = [None] * len(items)
    slow = [k for k, p in enumerate(plans) if p is None]
    for k, v in zip(slow, _zarr_fetch([items[k] for k in slow]), strict=True):
        out[k] = v
    tasks = [
        (path, len(items[k][0].metadata.codecs) == 2)
        for k, p in enumerate(plans)
        if p is not None
        for path in p.files
    ]
    raws = list(_pool().map(lambda t: _read_chunk(*t), tasks)) if tasks else []
    pos = 0
    for k, p in enumerate(plans):
        if p is None:
            continue
        out[k] = _assemble(p, raws[pos : pos + len(p.files)])
        pos += len(p.files)
    return out  # type: ignore[return-value]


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


@dataclass(frozen=True)
class CellStencil:
    """Nearest cells of an unstructured grid and their weights."""

    cells: np.ndarray  # positions along ``cell``, ascending
    weights: np.ndarray  # (k,), same order, sum 1
    grid_lat: float  # nearest cell centre, for information
    grid_lon: float
    distance_km: float  # to the nearest cell centre
    edge_km: float | None  # nearest cell to the domain edge (None: not stored)


def make_cell_stencil(
    cells: CellIndex,
    edge: np.ndarray | zarr.Array | None,
    lat: float,
    lon: float,
    method: Method = "bilinear",
    *,
    min_edge_km: float = MIN_EDGE_KM,
    max_cell_km: float = MAX_CELL_KM,
) -> CellStencil:
    """Nearest cells of (lat, lon): inverse squared distance weights, or nearest only.

    Raises ``OutOfDomain`` when no cell lies within ``max_cell_km`` (outside the
    model domain or the stored crop) or when the nearest cell is closer than
    ``min_edge_km`` to the edge of the model domain.
    """
    if method not in ("bilinear", "nearest"):
        raise ValueError(f"unknown method {method!r}")
    k = CELL_NEIGHBOURS if method == "bilinear" else 1
    idx, dist = cells.nearest(lat, lon, k, max_cell_km)
    if idx.size == 0:
        raise OutOfDomain(f"no model cell within {max_cell_km:g} km of ({lat}, {lon})")
    edge_km = None if edge is None else float(edge[int(idx[0])])
    if edge_km is not None and not edge_km >= min_edge_km:  # NaN: unknown, refused
        raise OutOfDomain(
            f"({lat}, {lon}) is {edge_km:.0f} km from the edge of the model domain "
            f"(minimum {min_edge_km:g} km)"
        )
    if dist[0] < 1e-3:  # on a cell centre
        w = np.zeros(idx.size)
        w[0] = 1.0
    else:
        w = 1.0 / dist**2
        w /= w.sum()
    order = np.argsort(idx)
    return CellStencil(
        idx[order],
        w[order],
        float(cells.lats[idx[0]]),
        float(cells.lons[idx[0]]),
        float(dist[0]),
        edge_km,
    )


def apply_stencil(block: np.ndarray, s: Stencil | CellStencil) -> np.ndarray:
    """Weighted value of a (..., 2, 2) block (regular grid) or a (..., k) block
    (nearest cells), renormalised over non-NaN corners or cells."""
    block = np.asarray(block, dtype=float)
    valid = ~np.isnan(block)
    w = np.broadcast_to(s.weights, block.shape)
    axes = tuple(range(-s.weights.ndim, 0))
    den = np.sum(np.where(valid, w, 0.0), axis=axes)
    num = np.sum(np.where(valid, block * w, 0.0), axis=axes)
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


@dataclass
class PointRequest:
    """One read of ``read_many``: a run, a point and what to read (see ``read_raw``)."""

    source: OpenRun | zarr.Group
    model: str
    run: datetime
    lat: float
    lon: float
    method: Method = "bilinear"
    variables: Iterable[str] | None = None
    member: int | None = 0
    # Unstructured grids only: minimum distance to the edge of the model domain.
    min_edge_km: float = MIN_EDGE_KM


@dataclass
class _Plan:
    data: PointData
    stencil: Stencil | CellStencil
    names: list[str]  # variables to fetch, in the order of ``items``
    items: list[tuple[zarr.Array, tuple]]


def _plan(req: PointRequest) -> _Plan:
    """Stencil and chunk selections of one request; raises before any data read."""
    src = req.source if isinstance(req.source, OpenRun) else open_run(req.source)
    s: Stencil | CellStencil
    if src.cells is not None:
        s = make_cell_stencil(
            src.cells, src.edge, req.lat, req.lon, req.method, min_edge_km=req.min_edge_km
        )
        static_dims: tuple = ("cell",)
        field_dims: tuple = ("member", "time", "cell")
        space: tuple = (s.cells,)
    else:
        s = make_stencil(src.lats, src.lons, req.lat, req.lon, req.method)
        static_dims, field_dims = ("lat", "lon"), ("member", "time", "lat", "lon")
        space = (slice(s.i, s.i + 2), slice(s.j, s.j + 2))
    times = [req.run + timedelta(seconds=int(x)) for x in src.seconds]
    numbers = src.members
    if req.member is None:
        m_sel: slice | int = slice(None)
    elif req.member in numbers:
        m_sel = numbers.index(req.member)
    else:
        raise KeyError(f"unknown member {req.member} (members: {numbers[0]}..{numbers[-1]})")
    wanted = set(req.variables) if req.variables is not None else None
    if wanted is not None:
        unknown = {n for n in wanted if src.dims.get(n) not in (static_dims, field_dims)}
        if unknown:
            raise KeyError(f"unknown variables: {sorted(unknown)}")
    data = PointData(
        req.model, req.run, req.lat, req.lon, req.method, s.grid_lat, s.grid_lon, times
    )
    if req.member is None:
        data.members = list(numbers)
    if isinstance(s, CellStencil):
        data.meta["grid_distance_km"] = round(s.distance_km, 2)
        if s.edge_km is not None:
            data.meta["domain_edge_km"] = round(s.edge_km, 1)
    plan = _Plan(data, s, [], [])
    for name, arr in src.arrays.items():
        if wanted is not None and name not in wanted and name != "orog":
            continue
        dims = src.dims[name]
        if dims == static_dims:
            sel: tuple = space
        elif dims == field_dims:
            sel = (m_sel, slice(None), *space)
        else:
            continue
        plan.names.append(name)
        plan.items.append((arr, sel))
        data.units[name] = src.units[name]
    return plan


def _finish(plan: _Plan, blocks: list[np.ndarray]) -> PointData:
    data, s = plan.data, plan.stencil
    for name, block in zip(plan.names, blocks, strict=True):
        value = apply_stencil(block, s)
        if value.ndim == 0:
            data.static[name] = float(value)
        else:
            data.series[name] = value.astype(np.float32)
    return data


def read_many(requests: Sequence[PointRequest]) -> list[PointData | Exception]:
    """Several point reads with every chunk fetched in one concurrent pass.

    A request that cannot be served (``OutOfDomain``, unknown member or
    variable) gets its exception in the result, in place of its data; the
    others are read. I/O errors on the data chunks propagate.
    """
    plans: list[_Plan | Exception] = []
    for req in requests:
        try:
            plans.append(_plan(req))
        except (OutOfDomain, KeyError) as exc:
            plans.append(exc)
    items = [it for p in plans if isinstance(p, _Plan) for it in p.items]
    blocks = fetch(items)
    out: list[PointData | Exception] = []
    k = 0
    for p in plans:
        if isinstance(p, Exception):
            out.append(p)
            continue
        out.append(_finish(p, blocks[k : k + len(p.items)]))
        k += len(p.items)
    return out


@dataclass
class BoxRequest:
    """Every member of some variables on a box of target points (``read_boxes``)."""

    source: OpenRun
    model: str
    run: datetime
    lats: np.ndarray  # target latitudes, ascending
    lons: np.ndarray  # target longitudes, ascending
    variables: Iterable[str]
    # Only the lead times from this one on (None: every lead time).
    start: datetime | None = None


@dataclass
class BoxData:
    """Values on the box: ``series[name]`` is (member, time, lat x lon), row-major
    over (``lats``, ``lons``); NaN at target points outside the model grid."""

    model: str
    run: datetime
    times: list[datetime]
    members: list[int]
    lats: np.ndarray
    lons: np.ndarray
    series: dict[str, np.ndarray] = field(default_factory=dict)


def _axis_interp(axis: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Lower index, fraction and validity of each target ``x`` on an ascending axis."""
    eps = 1e-9
    ok = (x >= axis[0] - eps) & (x <= axis[-1] + eps)
    i = np.clip(np.searchsorted(axis, x, side="right") - 1, 0, axis.size - 2)
    frac = np.clip((x - axis[i]) / (axis[i + 1] - axis[i]), 0.0, 1.0)
    return i, frac, ok


def _box_plan(req: BoxRequest) -> tuple[BoxData, list, list[tuple[zarr.Array, tuple]], tuple]:
    src = req.source
    if src.cells is not None:
        raise OutOfDomain(f"{req.model}: box reads need a regular grid")
    if src.lats.size < 2 or src.lons.size < 2:
        raise OutOfDomain(f"{req.model}: grid too small")
    lats, lons = np.asarray(req.lats, dtype=float), np.asarray(req.lons, dtype=float)
    i, fy, oky = _axis_interp(src.lats, lats)
    j, fx, okx = _axis_interp(src.lons, lons)
    if not oky.any() or not okx.any():
        raise OutOfDomain(f"{req.model}: box outside the grid")
    rows = np.unique(np.concatenate([i[oky], i[oky] + 1]))
    cols = np.unique(np.concatenate([j[okx], j[okx] + 1]))
    times = [req.run + timedelta(seconds=int(x)) for x in src.seconds]
    t0 = 0 if req.start is None else next((k for k, t in enumerate(times) if t >= req.start), None)
    if t0 is None:
        raise OutOfDomain(f"{req.model}: run ends before {req.start:%Y-%m-%dT%H:%MZ}")
    data = BoxData(req.model, req.run, times[t0:], list(src.members), lats, lons)
    field_dims = ("member", "time", "lat", "lon")
    names, items = [], []
    for name in req.variables:
        arr = src.arrays.get(name)
        if arr is None or src.dims[name] != field_dims:
            continue
        names.append(name)
        items.append((arr, (slice(None), slice(t0, None), rows, cols)))
    geo = (
        np.searchsorted(rows, i),
        np.searchsorted(rows, np.minimum(i + 1, rows[-1])),
        fy,
        oky,
        np.searchsorted(cols, j),
        np.searchsorted(cols, np.minimum(j + 1, cols[-1])),
        fx,
        okx,
    )
    return data, names, items, geo


def _box_finish(data: BoxData, names: list, blocks: list[np.ndarray], geo: tuple) -> BoxData:
    r0, r1, fy, oky, c0, c1, fx, okx = geo
    r0, r1 = np.where(oky, r0, 0), np.where(oky, r1, 0)
    c0, c1 = np.where(okx, c0, 0), np.where(okx, c1, 0)
    for name, block in zip(names, blocks, strict=True):
        b = np.asarray(block, dtype=float)  # (member, time, rows, cols)
        lat = b[:, :, r0, :] * (1 - fy)[:, None] + b[:, :, r1, :] * fy[:, None]
        v = lat[..., c0] * (1 - fx) + lat[..., c1] * fx  # (member, time, ny, nx)
        v[:, :, ~oky, :] = np.nan
        v[:, :, :, ~okx] = np.nan
        data.series[name] = v.reshape(v.shape[0], v.shape[1], -1).astype(np.float32)
    return data


def read_boxes(requests: Sequence[BoxRequest]) -> list[BoxData | Exception]:
    """Bilinear values on target boxes, every chunk fetched in one concurrent pass.

    Only the grid rows and columns around the target points are selected
    (orthogonal selection), so a coarse box over a fine grid reads few chunks
    in latitude and longitude, every member of each, and the lead times from
    ``start`` on (a chunk holds every lead time: this saves the
    interpolation and the memory, not the chunk reads). A request
    on an unstructured grid (ICON) or wholly outside the grid gets
    ``OutOfDomain`` in the result; a variable the store lacks is left out.
    """
    plans: list = []
    for req in requests:
        try:
            plans.append(_box_plan(req))
        except OutOfDomain as exc:
            plans.append(exc)
    items = [it for p in plans if not isinstance(p, Exception) for it in p[2]]
    blocks = fetch(items)
    out: list[BoxData | Exception] = []
    k = 0
    for p in plans:
        if isinstance(p, Exception):
            out.append(p)
            continue
        data, names, its, geo = p
        out.append(_box_finish(data, names, blocks[k : k + len(its)], geo))
        k += len(its)
    return out


def read_raw(
    source: OpenRun | zarr.Group,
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

    ``source`` is a run opened by ``RunStore.open`` (axes and array handles
    cached) or a bare ``surface`` group. ``member`` is the member number to read
    (0: the deterministic run or an ensemble's control), or None for every
    member: each series is then (member, time) and ``members`` lists the
    numbers. An absent number or variable raises ``KeyError``.
    """
    (result,) = read_many([PointRequest(source, model, run, lat, lon, method, variables, member)])
    if isinstance(result, Exception):
        raise result
    return result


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
    out.meta = {k: v for k, v in raw.meta.items() if k != "elevation"}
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
            meta=raw.meta,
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
