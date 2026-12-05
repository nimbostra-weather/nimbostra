"""Convert one staged ICON-D2 or ICON-D2-EPS run (``ingest.dwd_icon``) into Zarr, native grid.

Input: ``<raw>/<run tag>/<PARAM>/<HHH>H.grib2`` (one GRIB message per file, DWD
parameter names), ``<PARAM>/e<NN>/<HHH>H.grib2`` for ensemble member NN, and
``manifest.json``. Fields are on the native triangular
grid: one value per cell, no latitude/longitude axes. Messages are matched by
their staged parameter name, not by the eccodes short name.

Output: ``<out>/<run tag>.zarr`` with one group ``surface`` (Lionel's choice,
2026-12-05: native grid kept, only cropped):
- coordinates ``member`` (0 for ICON-D2; 1..20 for ICON-D2-EPS, which has
  no control run), ``time`` (seconds since run),
  ``cell`` (index of the cell in the DWD grid), and per cell ``lat``, ``lon``
  (degrees, from CLAT/CLON);
- the cells kept are those whose centre is inside France + ~100 km, sorted
  along a Z-order (Morton) curve so that a chunk of consecutive cells is a
  compact patch: chunks of 1 member x all lead times x 1024 cells for a
  deterministic run (the 32 x 32 points of the other models), 64 cells for an
  ensemble (8 x 8);
- one array per variable, dims (member, time, cell), zstd;
- ``orog`` (cell): model orography (HSURF), for the altitude correction;
- ``edge_distance`` (cell): km from the cell to the edge of the model domain
  (cells without data count as outside), capped at ``EDGE_CAP_KM``, so that the
  reader can exclude points near the boundary (20 km, Lionel's choice).

Normalisation as for the other models: accumulations since run start -> per
step, K -> °C, Pa -> hPa; cloud covers are already in %.
"""

from __future__ import annotations

import logging
import shutil
import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import zarr
from zarr.codecs import ZstdCodec

from ingest.meteofrance_paquets import RunStage, format_run, parse_run, run_tag
from ingest.meteofrance_wcs import FRANCE_BBOX, BBox
from ingest.mf_paquets_zarr import (
    ZSTD_LEVEL,
    MessageMeta,
    SumSpec,
    VarSpec,
    _meta,
    _Spool,
    _sum_spec,
    _var_attrs,
    accumulated_units,
    convert_units,
    per_step,
)
from ingest.zarr_writer import _publish

logger = logging.getLogger(__name__)

DETERMINISTIC_CHUNK = 1024
ENSEMBLE_CHUNK = 64
# 1-D arrays along ``cell`` (orog, edge_distance): 16 384 cells (64 KB) a chunk.
STATIC_CHUNK = 16384
EDGE_CAP_KM = 100.0
EARTH_RADIUS_KM = 6371.0
# Raster used to find the domain edge: 0.05° (~5.6 x 3.5 km) holds ~4 ICON-D2 cells.
EDGE_RASTER_DEG = 0.05

ICON_ATTRS = {
    "source": "Deutscher Wetterdienst, open data (https://opendata.dwd.de)",
    "license": "CC BY 4.0",
    "attribution": "Quelle: Deutscher Wetterdienst",
    "modifications": "cropped to France + ~100 km, accumulations per step, units converted",
}


# Staged DWD parameter name -> stored variable; ``short_names`` holds the DWD name.
def _v(name: str, param: str, units: str, kind="instant", description: str = "") -> VarSpec:
    return VarSpec(name, (param,), units, kind, description=description)


ICON_D2_VARIABLES: tuple[VarSpec, ...] = (
    _v("t2m", "T_2M", "degC", description="2 m temperature"),
    _v("r2", "RELHUM_2M", "%", description="2 m relative humidity"),
    _v("u10", "U_10M", "m s-1", description="10 m eastward wind"),
    _v("v10", "V_10M", "m s-1", description="10 m northward wind"),
    _v("gust10", "VMAX_10M", "m s-1", "max", "10 m gust speed, max over the past hour"),
    _v("precip_total", "TOT_PREC", "mm", "accum", "total precipitation per step"),
    _v("snow_ls", "SNOW_GSP", "mm", "accum", "grid-scale snowfall per step"),
    _v("snow_conv", "SNOW_CON", "mm", "accum", "convective snowfall per step"),
    _v("lcc", "CLCL", "%", description="low cloud cover"),
    _v("mcc", "CLCM", "%", description="medium cloud cover"),
    _v("hcc", "CLCH", "%", description="high cloud cover"),
    _v("tcc", "CLCT", "%", description="total cloud cover"),
    _v("mslp", "PMSL", "hPa", description="mean sea level pressure"),
    _v("sp", "PS", "hPa", description="surface pressure"),
    _v("cape", "CAPE_ML", "J kg-1", description="mixed-layer convective available energy"),
    _v("orog", "HSURF", "m", "static", "model orography"),
)
ICON_SUMS: tuple[SumSpec, ...] = (
    SumSpec("snow", ("snow_conv", "snow_ls"), "snowfall (water equivalent) per step"),
)
ICON_REQUIRED = frozenset({"t2m", "u10", "v10", "precip_total", "orog"})


@dataclass(frozen=True)
class IconProfile:
    variables: tuple[VarSpec, ...] = ICON_D2_VARIABLES
    sums: tuple[SumSpec, ...] = ICON_SUMS
    required: frozenset[str] = ICON_REQUIRED
    chunk_cells: int = DETERMINISTIC_CHUNK
    attrs: dict[str, str] = field(default_factory=lambda: dict(ICON_ATTRS))


PROFILES = {
    "icon-d2": IconProfile(),
    # Same variables; those not downloaded for the ensemble are simply absent.
    "icon-d2-eps": IconProfile(chunk_cells=ENSEMBLE_CHUNK),
}


def label_member(label: str) -> int:
    """Member of a staged file label: ``e07/012H`` -> 7, ``012H`` -> 0."""
    head, sep, _ = label.partition("/")
    if not sep:
        return 0
    if not (head.startswith("e") and head[1:].isdigit()):
        raise ValueError(f"unexpected staged label {label!r}")
    return int(head[1:])


# --------------------------------------------------------------------------- GRIB


@dataclass(frozen=True)
class CellField:
    meta: MessageMeta
    values: np.ndarray  # (cell,) float32, NaN where the bitmap masks a cell
    uuid: str


def read_field(path: Path) -> CellField:
    """Decode a single-message GRIB file on an unstructured grid."""
    import eccodes  # local import: heavy native dependency

    with open(path, "rb") as fh:
        gid = eccodes.codes_grib_new_from_file(fh)
        if gid is None:
            raise ValueError(f"{path}: no GRIB message")
        try:
            grid_type = eccodes.codes_get(gid, "gridType")
            if grid_type != "unstructured_grid":
                raise ValueError(f"{path}: gridType {grid_type!r}, expected unstructured_grid")
            meta = _meta(eccodes, gid)
            uuid = str(eccodes.codes_get(gid, "uuidOfHGrid"))
            values = eccodes.codes_get_double_array(gid, "values").astype(np.float32)
            if eccodes.codes_get(gid, "bitmapPresent"):
                missing = eccodes.codes_get_double(gid, "missingValue")
                values[values == np.float32(missing)] = np.nan
        finally:
            eccodes.codes_release(gid)
        if eccodes.codes_grib_new_from_file(fh) is not None:
            raise ValueError(f"{path}: more than one GRIB message")
    return CellField(meta, values, uuid)


# --------------------------------------------------------------------------- cells


def to_degrees(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """CLAT/CLON may come in radians: values within ±π are converted."""
    lat = np.asarray(lat, dtype=np.float64)
    lon = np.asarray(lon, dtype=np.float64)
    if np.nanmax(np.abs(lat)) <= np.pi / 2 + 1e-6 and np.nanmax(np.abs(lon)) <= np.pi + 1e-6:
        return np.degrees(lat), np.degrees(lon)
    return lat, lon


def morton_order(lat: np.ndarray, lon: np.ndarray, resolution: float = 0.005) -> np.ndarray:
    """Permutation sorting points along a Z-order curve (compact chunks of consecutive points)."""
    y = np.round((lat - lat.min()) / resolution).astype(np.uint64)
    x = np.round((lon - lon.min()) / resolution).astype(np.uint64)
    key = np.zeros(lat.shape, dtype=np.uint64)
    for bit in range(21):
        key |= ((x >> np.uint64(bit)) & np.uint64(1)) << np.uint64(2 * bit)
        key |= ((y >> np.uint64(bit)) & np.uint64(1)) << np.uint64(2 * bit + 1)
    return np.argsort(key, kind="stable")


def select_cells(lat: np.ndarray, lon: np.ndarray, bbox: BBox | None) -> np.ndarray:
    """Indices of the cells inside ``bbox``, in Z-order."""
    inside = np.isfinite(lat) & np.isfinite(lon)
    if bbox is not None:
        inside &= (lat >= bbox.lat_min) & (lat <= bbox.lat_max)
        inside &= (lon >= bbox.lon_min) & (lon <= bbox.lon_max)
    idx = np.flatnonzero(inside)
    if idx.size == 0:
        raise ValueError("no model cell inside the bounding box")
    return idx[morton_order(lat[idx], lon[idx])]


def _connected_to_border(empty: np.ndarray) -> np.ndarray:
    """Boxes of ``empty`` reachable from the raster border through empty boxes (4-connected)."""
    reach = np.zeros_like(empty)
    reach[0, :], reach[-1, :], reach[:, 0], reach[:, -1] = (
        empty[0, :],
        empty[-1, :],
        empty[:, 0],
        empty[:, -1],
    )
    while True:
        grown = reach.copy()
        grown[1:, :] |= reach[:-1, :]
        grown[:-1, :] |= reach[1:, :]
        grown[:, 1:] |= reach[:, :-1]
        grown[:, :-1] |= reach[:, 1:]
        grown &= empty
        if np.array_equal(grown, reach):
            return reach
        reach = grown


def edge_distance_km(
    lat: np.ndarray,
    lon: np.ndarray,
    valid: np.ndarray,
    points: np.ndarray,
    *,
    res: float = EDGE_RASTER_DEG,
    cap_km: float = EDGE_CAP_KM,
) -> np.ndarray:
    """Distance (km) from the cells ``points`` to the nearest place outside the domain.

    The domain is rasterised at ``res`` degrees: a raster box holding a valid
    cell is inside; an empty box is outside when it connects to the margin
    around the domain (an isolated empty box inside the domain, possible where
    the cells are sparse, is a hole of the raster, not an edge). The distance
    of a cell is the one from its box centre to the nearest outside box
    centre, searched up to ``cap_km`` (then ``cap_km``): accurate to about one
    box (~5 km), enough for a 20 km exclusion.
    """
    margin = 2
    la, lo = lat[valid], lon[valid]
    lat0 = np.floor(la.min() / res) * res - margin * res
    lon0 = np.floor(lo.min() / res) * res - margin * res
    ny = int(np.ceil((la.max() - lat0) / res)) + margin + 1
    nx = int(np.ceil((lo.max() - lon0) / res)) + margin + 1
    inside = np.zeros((ny, nx), dtype=bool)
    inside[((la - lat0) / res).astype(int), ((lo - lon0) / res).astype(int)] = True
    outside = _connected_to_border(~inside)

    row_lat = np.radians(lat0 + (np.arange(ny) + 0.5) * res)
    km_y = np.radians(res) * EARTH_RADIUS_KM
    km_x_min = km_y * np.cos(np.abs(row_lat).max())
    ry = int(np.ceil(cap_km / km_y))
    rx = int(np.ceil(cap_km / km_x_min))
    best = np.full((ny, nx), cap_km, dtype=np.float32)
    # Pad so that shifted windows past the raster count as outside.
    pad = np.pad(outside, ((ry, ry), (rx, rx)), constant_values=True)
    cos_rows = np.cos(row_lat)[:, None]
    for dy in range(-ry, ry + 1):
        for dx in range(-rx, rx + 1):
            d = np.sqrt((dy * km_y) ** 2 + (dx * km_y * cos_rows) ** 2)  # (ny, 1)
            if d.min() >= cap_km:
                continue
            hit = pad[ry + dy : ry + dy + ny, rx + dx : rx + dx + nx]
            np.minimum(best, np.where(hit, d, cap_km), out=best)
    py = ((lat[points] - lat0) / res).astype(int)
    px = ((lon[points] - lon0) / res).astype(int)
    return best[py, px]


# --------------------------------------------------------------------------- conversion


@dataclass
class ConvertReport:
    path: Path
    run: datetime
    variables: list[str]
    steps: list[int]
    cells: int = 0
    fields: int = 0
    missing: dict[str, list[int]] = field(default_factory=dict)


def convert_run(
    raw_root: Path,
    run: datetime,
    out_root: Path,
    *,
    profile: IconProfile | None = None,
    bbox: BBox | None = FRANCE_BBOX,
) -> ConvertReport:
    """Build ``<out_root>/<run tag>.zarr`` from a complete staged run and publish it."""
    profile = profile or IconProfile()
    stage = RunStage(Path(raw_root), run)
    manifest = stage.read_manifest()
    if manifest is None:
        raise ValueError(f"{stage.path}: run is not complete (no manifest)")
    if parse_run(manifest["run"]) != run:
        raise ValueError(f"{stage.path}: manifest is for {manifest['run']}")
    packages: dict[str, list[str]] = manifest["packages"]

    def path(param: str, label: str) -> Path:
        return stage.path / param / f"{label}.grib2"

    # Grid: cell centres, the cells kept and their distance to the domain edge.
    for p in ("CLAT", "CLON"):
        if p not in packages:
            raise ValueError(f"{stage.path}: {p} not staged")
    clat_f = read_field(path("CLAT", packages["CLAT"][0]))
    clon_f = read_field(path("CLON", packages["CLON"][0]))
    uuid = clat_f.uuid
    if clon_f.uuid != uuid or clat_f.values.size != clon_f.values.size:
        raise ValueError(f"{stage.path}: CLAT and CLON are on different grids")
    lat, lon = to_degrees(clat_f.values, clon_f.values)
    idx = select_cells(lat, lon, bbox)

    by_param = {s.short_names[0]: s for s in profile.variables}
    specs = {s.name: s for s in profile.variables}
    final = Path(out_root) / f"{run_tag(run)}.zarr"
    Path(out_root).mkdir(parents=True, exist_ok=True)
    tmp = final.with_name(final.name + ".tmp")
    spool = _Spool(final.with_name(final.name + ".spool"))
    static: dict[str, np.ndarray] = {}
    units_seen: dict[str, str] = {}
    valid_full: np.ndarray | None = None
    n_fields = 0
    try:
        for param, labels in packages.items():
            spec = by_param.get(param)
            if spec is None:
                continue  # CLAT/CLON, or a parameter this profile does not store
            for label in labels:
                f = read_field(path(param, label))
                if f.uuid != uuid or f.values.size != lat.size:
                    raise ValueError(f"{param}/{label}: grid differs from CLAT/CLON")
                prev = units_seen.setdefault(spec.name, f.meta.units)
                if prev != f.meta.units:
                    raise ValueError(
                        f"{spec.name}: units changed from {prev!r} to {f.meta.units!r}"
                    )
                if spec.kind != "static" and valid_full is None:
                    valid_full = np.isfinite(f.values)  # cells with data: the domain
                grib_units = (
                    accumulated_units(f.meta.units) if spec.kind == "accum" else f.meta.units
                )
                values = convert_units(f.values[idx], grib_units, spec.units)
                if spec.kind == "static":
                    static[spec.name] = values.astype(np.float32)
                else:
                    spool.add(spec.name, (label_member(label), f.meta.end_step), values)
                n_fields += 1
        spool.finish()

        stored: dict[str, tuple[str, ...]] = {n: (n,) for n in spool.index}
        for total in profile.sums:
            specs[total.name] = _sum_spec(total, specs)
            for p in total.parts:
                stored.pop(p, None)
            if all(p in spool.index for p in total.parts):
                stored[total.name] = total.parts
                units_seen[total.name] = " + ".join(units_seen[p] for p in total.parts)
        absent = sorted(profile.required - set(stored) - set(static))
        if absent:
            raise ValueError(f"{stage.path}: required variables missing: {absent}")
        if valid_full is None:
            raise ValueError(f"{stage.path}: no time-dependent field")

        keys = set().union(
            *(set.intersection(*(set(spool.index[p]) for p in parts)) for parts in stored.values())
        )
        steps = np.array(sorted({h for _, h in keys}), dtype=np.int32)
        t_idx = {int(h): i for i, h in enumerate(steps)}
        members = np.array(sorted({m for m, _ in keys}), dtype=np.int16)
        m_idx = {int(m): i for i, m in enumerate(members)}
        shape = (members.size, steps.size, idx.size)
        edge = edge_distance_km(lat, lon, valid_full, idx)

        report = ConvertReport(
            final,
            run,
            variables=[],
            steps=[int(h) for h in steps],
            cells=int(idx.size),
            fields=n_fields,
        )
        if tmp.exists():
            logger.warning("removing stale %s", tmp)
            shutil.rmtree(tmp)
        try:
            root = zarr.open_group(store=str(tmp), mode="w", zarr_format=3)
            root.attrs.update(
                {
                    "model": manifest["model"],
                    "grid": manifest["grid"],
                    "grid_type": "unstructured",
                    "grid_uuid": uuid,
                    "run": format_run(run),
                    "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    **profile.attrs,
                }
            )
            g = root.create_group("surface")
            codec = ZstdCodec(level=ZSTD_LEVEL)
            chunk = min(profile.chunk_cells, idx.size)
            coords = [
                ("member", members, ["member"], {}),
                ("time", steps.astype("int32") * 3600, ["time"], {"units": "seconds since run"}),
                ("cell", idx.astype("int32"), ["cell"], {"description": "index in the DWD grid"}),
                ("lat", lat[idx], ["cell"], {"units": "degrees_north"}),
                ("lon", lon[idx], ["cell"], {"units": "degrees_east"}),
            ]
            for name, values, dims, cattrs in coords:
                a = g.create_array(
                    name, shape=values.shape, dtype=values.dtype, dimension_names=dims
                )
                a[...] = values
                a.attrs.update(cattrs)

            for name, parts in stored.items():
                spec = specs[name]
                data = spool.assemble(parts[0], m_idx, t_idx, shape)
                for part in parts[1:]:
                    data += spool.assemble(part, m_idx, t_idx, shape)
                for part in parts:
                    spool.drop(part)
                if spec.kind == "accum":
                    for k in range(data.shape[0]):
                        data[k] = per_step(data[k], steps)
                elif spec.kind == "max" and 0 in t_idx:
                    data[:, t_idx[0]] = np.nan
                expected = [int(h) for h in steps if not (spec.kind in ("accum", "max") and h == 0)]
                gaps = [h for h in expected if np.isnan(data[:, t_idx[h]]).all(axis=1).any()]
                if gaps:
                    report.missing[name] = gaps
                arr = g.create_array(
                    name,
                    shape=shape,
                    dtype="float32",
                    chunks=(shape[0], shape[1], chunk),
                    fill_value=np.nan,
                    compressors=codec,
                    dimension_names=["member", "time", "cell"],
                )
                arr[...] = data
                arr.attrs.update(_var_attrs(spec, units_seen[name]))
                report.variables.append(name)
                del data

            extra = {**static, "edge_distance": edge.astype(np.float32)}
            for name, values in extra.items():
                arr = g.create_array(
                    name,
                    shape=values.shape,
                    dtype="float32",
                    # Not the data chunk: 64 cells would make ~3000 files per array.
                    chunks=(min(STATIC_CHUNK, idx.size),),
                    fill_value=np.nan,
                    compressors=codec,
                    dimension_names=["cell"],
                )
                arr[...] = values
                if name == "edge_distance":
                    arr.attrs.update(
                        {
                            "units": "km",
                            "description": "distance to the edge of the model domain, "
                            f"~{EDGE_RASTER_DEG}° accuracy, capped at {EDGE_CAP_KM:g} km",
                        }
                    )
                else:
                    arr.attrs.update(_var_attrs(specs[name], units_seen[name]))
                report.variables.append(name)

            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Consolidated metadata")
                zarr.consolidate_metadata(str(tmp))
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    finally:
        spool.close()
    _publish(tmp, final)
    return report
