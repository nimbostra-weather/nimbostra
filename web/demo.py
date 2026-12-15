"""Demo data for working on the site offline (web/developpement.md).

``python -m web.demo build`` writes, into ``web/demo-data`` (ignored by git):

- one synthetic run of six models, in the layout of the real stores
  (``<model>/<run>.zarr`` with a ``surface`` group, ``latest.json``):
  AROME, ARPEGE, IFS (deterministic) and AROME-PE, PEARP, IFS-ENS (ensembles),
  over France + ~100 km on coarse grids (0.1°, ensembles 0.5°);
- a small place index (``places/places.json.gz``, about forty places).

The weather is invented but coherent, and the same on every build (fixed
seed): a cold front crosses France from the west between the evening of J and J+1 (rain, wind
veering north-west, colder air, snow on the Alps), with a second scenario in
part of each ensemble where the front comes about a day later, so the clusters
show two scenarios. Mountains (Alps, Pyrenees, Massif Central, Jura, Vosges)
cool the model temperatures like real orography.

The run is the last 00 UTC before the build: ``python -m web.dev`` rebuilds
the data once it is more than a day old, so the dates follow the calendar
while the weather stays the same.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import zarr

from web.build_places import Place, slugify, write_index

logger = logging.getLogger(__name__)

DEMO_DIR = Path(__file__).resolve().parent / "demo-data"
STAMP = "demo.json"
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 41.0, 51.5, -5.5, 10.0


@dataclass(frozen=True)
class DemoModel:
    name: str
    members: int  # 1 = deterministic
    grid: float  # degrees
    leads: tuple[int, ...]  # hours
    front_shift: float = 0.0  # model bias on the front timing, hours
    t_bias: float = 0.0  # degC
    cloud_total: bool = True  # AROME-PE has no total cloud cover


def _leads(*parts: tuple[int, int, int]) -> tuple[int, ...]:
    out: list[int] = []
    for start, stop, step in parts:
        out += [h for h in range(start, stop + 1, step) if not out or h > out[-1]]
    return tuple(out)


MODELS = (
    DemoModel("arome", 1, 0.1, _leads((0, 51, 1))),
    DemoModel("arpege", 1, 0.1, _leads((0, 102, 1)), front_shift=2.0, t_bias=-0.3),
    DemoModel("ifs", 1, 0.1, _leads((0, 144, 3), (150, 240, 6)), front_shift=-1.0, t_bias=0.4),
    DemoModel("arome-pe", 25, 0.5, _leads((0, 51, 1)), cloud_total=False),
    DemoModel("pearp", 35, 0.5, _leads((0, 48, 1), (51, 102, 3)), front_shift=2.0),
    DemoModel("ifs-ens", 51, 0.5, _leads((0, 144, 3), (150, 240, 6)), t_bias=0.4),
)
SERVED = ",".join(m.name for m in MODELS)

# (name, département or region, country, lat, lon, elevation, population, kind, code)
PLACES = [
    ("Paris", "Paris", "FR", 48.8534, 2.3488, 42, 2138551, "town", "75"),
    ("Marseille", "Bouches-du-Rhône", "FR", 43.2965, 5.3698, 28, 870731, "town", "13"),
    ("Lyon", "Rhône", "FR", 45.7485, 4.8467, 173, 522969, "town", "69"),
    ("Toulouse", "Haute-Garonne", "FR", 43.6043, 1.4437, 146, 504078, "town", "31000"),
    ("Nice", "Alpes-Maritimes", "FR", 43.7031, 7.2661, 25, 342669, "town", "06000"),
    ("Nantes", "Loire-Atlantique", "FR", 47.2172, -1.5534, 8, 320732, "town", "44000"),
    ("Strasbourg", "Bas-Rhin", "FR", 48.5839, 7.7455, 142, 290576, "town", "67000"),
    ("Montpellier", "Hérault", "FR", 43.6109, 3.8772, 27, 299096, "town", "34000"),
    ("Bordeaux", "Gironde", "FR", 44.8404, -0.5805, 15, 260958, "town", "33000"),
    ("Lille", "Nord", "FR", 50.633, 3.0586, 21, 236234, "town", "59000"),
    ("Rennes", "Ille-et-Vilaine", "FR", 48.1113, -1.68, 40, 222485, "town", "35000"),
    ("Brest", "Finistère", "FR", 48.3903, -4.4863, 52, 139926, "town", "29200"),
    ("Grenoble", "Isère", "FR", 45.1715, 5.7224, 212, 158198, "town", "38000"),
    ("Dijon", "Côte-d'Or", "FR", 47.3167, 5.0167, 245, 159346, "town", "21000"),
    ("Clermont-Ferrand", "Puy-de-Dôme", "FR", 45.7797, 3.0863, 358, 147284, "town", "63000"),
    ("Annecy", "Haute-Savoie", "FR", 45.8992, 6.1294, 448, 130721, "town", "74000"),
    ("Chambéry", "Savoie", "FR", 45.5646, 5.9178, 270, 60456, "town", "73000"),
    ("Perpignan", "Pyrénées-Orientales", "FR", 42.6976, 2.8954, 30, 119656, "town", "66000"),
    ("Ajaccio", "Corse-du-Sud", "FR", 41.9192, 8.7386, 5, 72647, "town", "20000"),
    ("Pau", "Pyrénées-Atlantiques", "FR", 43.3, -0.3667, 200, 75665, "town", "64000"),
    ("Chamonix-Mont-Blanc", "Haute-Savoie", "FR", 45.9237, 6.8694, 1035, 8640, "town", "74400"),
    ("Saint-Jorioz", "Haute-Savoie", "FR", 45.8304, 6.1727, 450, 6000, "town", "74410"),
    ("Val-d'Isère", "Savoie", "FR", 45.4481, 6.9798, 1850, 1600, "town", "73150"),
    ("Briançon", "Hautes-Alpes", "FR", 44.8986, 6.6436, 1326, 11000, "town", "05100"),
    ("Gérardmer", "Vosges", "FR", 48.0717, 6.8786, 669, 8000, "town", "88400"),
    ("Les Rousses", "Jura", "FR", 46.4833, 6.0667, 1110, 3600, "town", "39220"),
    ("Le Mont-Dore", "Puy-de-Dôme", "FR", 45.5754, 2.8091, 1050, 1300, "town", "63240"),
    ("Cauterets", "Hautes-Pyrénées", "FR", 42.8879, -0.1146, 932, 900, "town", "65110"),
    ("Saint-Malo", "Ille-et-Vilaine", "FR", 48.6493, -2.0257, 10, 46000, "town", "35400"),
    ("Biarritz", "Pyrénées-Atlantiques", "FR", 43.4832, -1.5586, 19, 25500, "town", "64200"),
    ("Genève", "Genève, Suisse", "CH", 46.2022, 6.1457, 375, 183981, "town", "ch"),
    ("Lausanne", "Vaud, Suisse", "CH", 46.516, 6.6328, 526, 139111, "town", "ch"),
    ("Turin", "Piémont, Italie", "IT", 45.0705, 7.6868, 239, 870456, "town", "it"),
    ("Bruxelles", "Bruxelles-Capitale, Belgique", "BE", 50.8505, 4.3488, 70, 1019022, "town", "be"),
    ("Luxembourg", "Luxembourg, Luxembourg", "LU", 49.6117, 6.1319, 300, 76684, "town", "lu"),
    ("Barcelone", "Catalogne, Espagne", "ES", 41.3888, 2.159, 12, 1620343, "town", "es"),
    ("Mont Blanc", "Haute-Savoie", "FR", 45.8326, 6.8652, 4808, 0, "peak", "fr"),
    ("Puy de Dôme", "Puy-de-Dôme", "FR", 45.7725, 2.9644, 1465, 0, "peak", "fr"),
    ("Pic du Midi de Bigorre", "Hautes-Pyrénées", "FR", 42.9364, 0.1411, 2877, 0, "peak", "fr"),
    ("Col du Galibier", "Savoie", "FR", 45.064, 6.4078, 2642, 0, "pass", "fr"),
]

# Mountain ranges: (lat, lon, height m, radius lat °, radius lon °).
MOUNTAINS = [
    (45.8, 7.0, 2400, 0.8, 0.6),  # Alps (north)
    (44.5, 6.8, 1900, 0.7, 0.45),  # Alps (south)
    (42.8, 0.6, 1900, 0.35, 2.2),  # Pyrenees
    (45.3, 2.9, 1000, 0.9, 0.7),  # Massif Central
    (46.6, 6.2, 900, 0.5, 0.5),  # Jura
    (48.1, 7.0, 800, 0.5, 0.3),  # Vosges
    (42.1, 9.0, 1300, 0.4, 0.2),  # Corsica
]


def demo_run(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _grid(step: float) -> tuple[np.ndarray, np.ndarray]:
    lats = np.round(np.arange(LAT_MIN, LAT_MAX + step / 2, step), 3)
    lons = np.round(np.arange(LON_MIN, LON_MAX + step / 2, step), 3)
    return lats, lons


def orography(lat2d: np.ndarray, lon2d: np.ndarray) -> np.ndarray:
    h = np.zeros_like(lat2d)
    for lat, lon, height, rlat, rlon in MOUNTAINS:
        h += height * np.exp(-(((lat2d - lat) / rlat) ** 2 + ((lon2d - lon) / rlon) ** 2))
    return h


def _fields(
    model: DemoModel, lat2d: np.ndarray, lon2d: np.ndarray, rng: np.random.Generator
) -> dict[str, np.ndarray]:
    """(member, time, lat, lon) fields of one model."""
    hours = np.asarray(model.leads, dtype=float)
    nm = model.members
    # Front timing (hours, at lon 0): spread grows with the lead; in ensembles,
    # a third of the members bring it ~24 h later (second scenario).
    delay = np.full(nm, model.front_shift)
    temp_offset = np.full(nm, model.t_bias)
    if nm > 1:
        late = rng.random(nm) < 0.35
        delay = delay + rng.normal(0, 1.5, nm) + np.where(late, 24.0, 0.0)
        # The late scenario stays in the mild, dry south-westerly flow longer.
        temp_offset = temp_offset + rng.normal(0, 0.4, nm) + np.where(late, 3.0, 0.0)
    t = hours[None, :, None, None]
    lat = lat2d[None, None]
    lon = lon2d[None, None]
    d = delay[:, None, None, None]
    # Front position: longitude of the front at each time (west -> east, 0.45°/h),
    # tilted so that it reaches the north first.
    front_lon = -6.0 + 0.45 * (t - 12.0 - d) + 0.25 * (lat - 46.0)
    behind = 1.0 / (1.0 + np.exp(-(front_lon - lon) / 0.8))  # 0 ahead, 1 behind
    band = np.exp(-(((lon - front_lon) / 1.1) ** 2))  # rain band
    orog = orography(lat2d, lon2d)[None, None]

    utc_hour = t % 24
    diurnal = 3.5 * np.cos((utc_hour - 14.0) / 24.0 * 2 * np.pi)
    t2m = (
        13.0
        - 0.7 * (lat - 43.0)
        + 1.5 * np.exp(-(((lon - 7.0) / 3.0) ** 2) - ((lat - 43.0) / 1.5) ** 2)  # mild south-east
        - 6.5e-3 * orog
        + diurnal
        - 5.0 * behind
        - 0.02 * t  # slow cooling through the week
        + temp_offset[:, None, None, None]
    )
    rate = 1.8 * band * (1.0 + 0.6 * orog / 1000.0)  # mm/h, heavier on the slopes
    showers = 0.25 * behind * np.clip(np.sin(lat * 3.1 + lon * 2.3 + t / 5.0), 0, None)
    rate = rate + showers * np.exp(-t / 60.0)
    step = np.diff(hours, prepend=np.nan)[None, :, None, None]  # per-step totals
    precip = rate * step
    cold = t2m < 0.5
    rain = np.where(cold, 0.0, precip)
    snow = np.where(cold, precip, 0.0)
    speed = 4.0 + 7.0 * band + 2.0 * behind
    direction = np.radians(225.0 + 90.0 * behind)  # from SW, then NW
    u10 = -speed * np.sin(direction)
    v10 = -speed * np.cos(direction)
    lcc = np.clip(25.0 + 70.0 * band + 20.0 * behind * np.exp(-t / 48.0), 0, 100)
    out = {
        "t2m": t2m,
        "r2": np.clip(68.0 + 25.0 * band - 6.0 * behind, 5, 100),
        "u10": u10,
        "v10": v10,
        "gust_u10": 1.6 * u10,
        "gust_v10": 1.6 * v10,
        "rain": rain,
        "snow": snow,
        "lcc": lcc,
        "mslp": 1022.0 - 14.0 * band - 5.0 * (1 - behind) * np.exp(-(((lat - 51.0) / 3.0) ** 2)),
    }
    if model.cloud_total:
        out["tcc"] = np.clip(lcc + 25.0 * band + 15.0, 0, 100)
    shape = (nm, hours.size, *lat2d.shape)
    return {k: np.round(np.broadcast_to(v, shape), 2) for k, v in out.items()}


def write_model(root: Path, model: DemoModel, run: datetime, seed: int) -> Path:
    lats, lons = _grid(model.grid)
    lat2d, lon2d = np.meshgrid(lats, lons, indexing="ij")
    rng = np.random.default_rng(seed)
    path = root / model.name / f"{run:%Y%m%dT%HZ}.zarr"
    g = zarr.open_group(str(path), mode="w", zarr_format=3).create_group("surface")
    for name, values in (
        ("member", np.arange(model.members, dtype="int16")),
        ("time", np.asarray(model.leads, dtype="int32") * 3600),
        ("lat", lats),
        ("lon", lons),
    ):
        a = g.create_array(name, shape=values.shape, dtype=values.dtype, dimension_names=[name])
        a[...] = values
    nt = len(model.leads)
    # Chunks of the real stores: 1 member x all leads x 32 x 32 (deterministic),
    # all members x all leads x 8 x 8 (ensembles).
    chunks = (1, nt, 32, 32) if model.members == 1 else (model.members, nt, 8, 8)
    units = {"t2m": "degC", "r2": "%", "rain": "mm", "snow": "mm", "lcc": "%", "tcc": "%"}
    for name, values in _fields(model, lat2d, lon2d, rng).items():
        values = values.astype("float32")
        if name in ("rain", "snow"):
            values[:, 0] = np.nan  # no total over the first lead time, as in the real stores
        a = g.create_array(
            name,
            shape=values.shape,
            dtype="float32",
            chunks=chunks,
            fill_value=np.nan,
            dimension_names=["member", "time", "lat", "lon"],
        )
        a[...] = values
        a.attrs["units"] = units.get(name, "hPa" if name == "mslp" else "m s-1")
    o = g.create_array("orog", shape=lat2d.shape, dtype="float32", dimension_names=["lat", "lon"])
    o[...] = orography(lat2d, lon2d).astype("float32")
    o.attrs["units"] = "m"
    (root / model.name / "latest.json").write_text(
        json.dumps({"run": run.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": path.name})
    )
    return path


def write_places(root: Path) -> None:
    places = []
    for i, (name, admin, cc, lat, lon, elev, pop, kind, code) in enumerate(PLACES, 1):
        p = Place(i, name, cc, admin, lat, lon, elev, pop, kind)
        p.code, p.slug = code, slugify(name)  # same slugs as the real index
        places.append(p)
    write_index(root / "places" / "places.json.gz", places)


def build(root: Path = DEMO_DIR, now: datetime | None = None) -> datetime:
    """Writes the whole demo tree into ``root`` (replaced), returns the run."""
    run = demo_run(now)
    tmp = root.with_name(root.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for seed, model in enumerate(MODELS):
        write_model(tmp, model, run, seed)
        logger.info("%s: %d member(s), %d lead times", model.name, model.members, len(model.leads))
    write_places(tmp)
    (tmp / STAMP).write_text(json.dumps({"run": run.strftime("%Y-%m-%dT%H:%M:%SZ")}))
    shutil.rmtree(root, ignore_errors=True)
    tmp.rename(root)
    return run


def is_stale(root: Path = DEMO_DIR, now: datetime | None = None) -> bool:
    """True if the demo data is missing or older than today's 00 UTC run."""
    try:
        stamp = json.loads((root / STAMP).read_text())["run"]
    except (OSError, ValueError, KeyError):
        return True
    return stamp != demo_run(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Synthetic data for the site, offline.")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="write the demo data (replaces it)")
    b.add_argument("--out", type=Path, default=DEMO_DIR)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    run = build(args.out)
    logger.info("demo run %s -> %s", f"{run:%Y-%m-%dT%HZ}", args.out)


if __name__ == "__main__":
    main()
