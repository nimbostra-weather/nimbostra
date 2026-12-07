"""GeoNames -> static place index for the web front (no server route).

The front searches places in plain JavaScript, from JSON files served by Caddy
next to the pages: no Python at request time (docs/lieux.md).

Sources (GeoNames dumps, https://download.geonames.org/export/dump/, licence
CC BY 4.0, attribution required):
- ``<CC>.zip``: one ``<CC>.txt`` per country, tab-separated, 19 columns
  (geonameid, name, asciiname, alternatenames, latitude, longitude, feature
  class, feature code, country code, cc2, admin1..admin4 codes, population,
  elevation, dem, timezone, modification date);
- ``admin1CodesASCII.txt`` / ``admin2Codes.txt``: ``CC.A1`` / ``CC.A1.A2``, name;
- ``alternatenames/<CC>.zip``: alternate names with their language, used for
  the French names of foreign places (Genève, Turin, Bâle...).

Kept: populated places (class P, without historical, abandoned or destroyed
ones) and peaks, mountains and passes (PK, MT, PASS), inside the France +
~100 km box. Foreign towns below ``--foreign-min-population`` are dropped to
keep the files small; every French place is kept.

Output (``--out``, default ``web/public/data/places``, ignored by git):
- ``index.json``: format version, attribution, normalisation rule, shard and
  tile lists, counts;
- ``search/<p>.json``: places whose normalised name (or French alternate name)
  starts with the two characters ``<p>`` (space written ``_``), best ranked
  first; one row per (place, name) pair;
- ``near/<lat>_<lon>.json``: places of the 1° tile whose south-west corner is
  (lat, lon), for the nearest place to a point (map click, geolocation).

Run: ``python -m ingest.places build`` (downloads into ``--cache``, then writes
``--out``); ``--offline`` uses the cache only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import os
import shutil
import unicodedata
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ingest.dotenv import load_dotenv
from ingest.meteofrance_wcs import FRANCE_BBOX, BBox

logger = logging.getLogger(__name__)

DUMP_URL = "https://download.geonames.org/export/dump"
FORMAT_VERSION = 1
PREFIX_LEN = 2
ATTRIBUTION = (
    "Lieux : GeoNames (https://www.geonames.org/), licence CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/), filtrés et recadrés par Nimbostra."
)
NORMALISATION = (
    "NFKD, diacritics removed, lower case, œ→oe, æ→ae, ß→ss, every character "
    "outside [a-z0-9] replaced by a space, spaces collapsed and trimmed; shard = "
    "first 2 characters, space written _"
)
# Countries with land inside FRANCE_BBOX, with their French names.
COUNTRIES = {
    "FR": "France",
    "BE": "Belgique",
    "LU": "Luxembourg",
    "NL": "Pays-Bas",
    "DE": "Allemagne",
    "CH": "Suisse",
    "LI": "Liechtenstein",
    "AT": "Autriche",
    "IT": "Italie",
    "ES": "Espagne",
    "AD": "Andorre",
    "MC": "Monaco",
    "GB": "Royaume-Uni",
    "JE": "Jersey",
    "GG": "Guernesey",
}
POPULATED_EXCLUDED = {"PPLH", "PPLQ", "PPLW", "PPLCH"}
RELIEF = {"PK": "peak", "MT": "peak", "PASS": "pass"}
FOREIGN_MIN_POPULATION = 1000

_FOLD = str.maketrans({"œ": "oe", "Œ": "oe", "æ": "ae", "Æ": "ae", "ß": "ss"})


def normalise(text: str) -> str:
    """Search key of a name; docs/lieux.md gives the same rule for the front."""
    text = unicodedata.normalize("NFKD", text.translate(_FOLD))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    out = "".join(c if ("a" <= c <= "z" or "0" <= c <= "9") else " " for c in text)
    return " ".join(out.split())


def shard_of(key: str) -> str:
    return key[:PREFIX_LEN].replace(" ", "_")


@dataclass
class Place:
    id: int
    name: str
    country: str
    admin: str
    lat: float
    lon: float
    elevation: int | None
    population: int
    kind: str  # "town" or a RELIEF value
    names: list[str] = field(default_factory=list)  # extra names (French alternates)

    def row(self) -> list:
        return [
            self.id,
            self.name,
            self.admin,
            self.country,
            round(self.lat, 5),
            round(self.lon, 5),
            self.elevation,
            self.population,
            self.kind,
        ]


def _int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _zip_lines(path: Path, member: str) -> Iterator[str]:
    with zipfile.ZipFile(path) as zf, zf.open(member) as raw:
        yield from io.TextIOWrapper(raw, encoding="utf-8", newline="")


def _rows(lines: Iterable[str]) -> Iterator[list[str]]:
    for line in lines:
        if line and not line.startswith("#"):
            yield line.rstrip("\r\n").split("\t")


def read_admin_names(path: Path) -> dict[str, str]:
    """``CC.A1`` or ``CC.A1.A2`` -> name, from admin1CodesASCII.txt / admin2Codes.txt."""
    with path.open(encoding="utf-8", newline="") as fh:
        return {r[0]: r[1] for r in csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE) if r}


def read_french_names(path: Path, ids: set[int]) -> dict[int, list[str]]:
    """French alternate names (preferred first), without historic or colloquial ones."""
    found: dict[int, list[tuple[int, str]]] = defaultdict(list)
    member = path.stem + ".txt"
    for r in _rows(_zip_lines(path, member)):
        if len(r) < 4 or r[2] != "fr":
            continue
        geoname_id = _int(r[1])
        if geoname_id not in ids:
            continue
        preferred, colloquial, historic = (r[i] == "1" if len(r) > i else False for i in (4, 6, 7))
        if colloquial or historic:
            continue
        found[geoname_id].append((0 if preferred else 1, r[3]))
    return {k: [n for _, n in sorted(v)] for k, v in found.items()}


def read_country(
    path: Path,
    country: str,
    admin_names: dict[str, str],
    bbox: BBox,
    min_population: int,
) -> list[Place]:
    places = []
    for r in _rows(_zip_lines(path, f"{country}.txt")):
        if len(r) < 17:
            continue
        fclass, fcode = r[6], r[7]
        if fclass == "P" and fcode not in POPULATED_EXCLUDED:
            kind = "town"
        elif fclass == "T" and fcode in RELIEF:
            kind = RELIEF[fcode]
        else:
            continue
        lat, lon = float(r[4]), float(r[5])
        if not (bbox.lat_min <= lat <= bbox.lat_max and bbox.lon_min <= lon <= bbox.lon_max):
            continue
        population = _int(r[14]) or 0
        if kind == "town" and population < min_population:
            continue
        elevation = _int(r[15])
        if elevation is None:
            dem = _int(r[16])
            elevation = None if dem is None or dem <= -9999 else dem
        places.append(
            Place(
                id=int(r[0]),
                name=r[1],
                country=r[8],
                admin=_admin_label(r[8], r[10], r[11], admin_names),
                lat=lat,
                lon=lon,
                elevation=elevation,
                population=population,
                kind=kind,
            )
        )
    return places


def _admin_label(country: str, a1: str, a2: str, admin_names: dict[str, str]) -> str:
    """French place: its département; elsewhere: region, country."""
    if country == "FR":
        return admin_names.get(f"FR.{a1}.{a2}") or admin_names.get(f"FR.{a1}", "")
    parts = [admin_names.get(f"{country}.{a1}", ""), COUNTRIES.get(country, country)]
    return ", ".join(p for p in parts if p)


def apply_french_names(places: list[Place], french: dict[int, list[str]]) -> None:
    """Foreign places shown under their French name, local names still searchable."""
    for p in places:
        names = french.get(p.id)
        if not names:
            continue
        if p.country != "FR" and names[0] != p.name:
            p.names.append(p.name)
            p.name = names[0]
        p.names.extend(n for n in names[1:] if n != p.name)


def _rank(p: Place) -> tuple:
    # Towns by population, then reliefs by elevation; id for a stable order.
    return (p.kind != "town", -p.population, -(p.elevation or 0), p.id)


def build_index(places: list[Place]) -> tuple[dict[str, list], dict[str, list]]:
    search: dict[str, list[tuple[tuple, list]]] = defaultdict(list)
    near: dict[str, list[tuple[tuple, list]]] = defaultdict(list)
    for p in places:
        row = p.row()
        keys = dict.fromkeys(k for k in (normalise(n) for n in [p.name, *p.names]) if k)
        for key in keys:
            search[shard_of(key)].append((_rank(p), [key, *row]))
        tile = f"{math.floor(p.lat)}_{math.floor(p.lon)}"
        near[tile].append((_rank(p), row))
    sort = {k: [r for _, r in sorted(v, key=lambda x: x[0])] for k, v in search.items()}
    tiles = {k: [r for _, r in sorted(v, key=lambda x: x[0])] for k, v in near.items()}
    return sort, tiles


SEARCH_COLUMNS = [
    "key",
    "id",
    "name",
    "admin",
    "country",
    "lat",
    "lon",
    "elevation",
    "population",
    "kind",
]
NEAR_COLUMNS = SEARCH_COLUMNS[1:]


def write_index(out: Path, places: list[Place], now: datetime | None = None) -> dict:
    """Writes the whole tree into a temporary directory, then swaps it in."""
    search, near = build_index(places)
    tmp = out.with_name(out.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "search").mkdir(parents=True)
    (tmp / "near").mkdir()
    for name, rows in search.items():
        _dump(tmp / "search" / f"{name}.json", {"columns": SEARCH_COLUMNS, "rows": rows})
    for name, rows in near.items():
        _dump(tmp / "near" / f"{name}.json", {"columns": NEAR_COLUMNS, "rows": rows})
    meta = {
        "version": FORMAT_VERSION,
        "generated": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": ATTRIBUTION,
        "normalisation": NORMALISATION,
        "prefix_length": PREFIX_LEN,
        "places": len(places),
        "by_country": dict(sorted(_count(p.country for p in places).items())),
        "search": sorted(search),
        "near": sorted(near),
    }
    _dump(tmp / "index.json", meta)
    old = out.with_name(out.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if out.exists():
        out.rename(old)
    tmp.rename(out)
    shutil.rmtree(old, ignore_errors=True)
    return meta


def _count(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for v in values:
        counts[v] += 1
    return counts


def _dump(path: Path, obj: object) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), "utf-8")


def source_files(countries: Iterable[str]) -> list[str]:
    files = ["admin1CodesASCII.txt", "admin2Codes.txt"]
    for cc in countries:
        files += [f"{cc}.zip", f"alternatenames/{cc}.zip"]
    return files


def download(cache: Path, files: Iterable[str], http: httpx.Client) -> None:
    for name in files:
        target = cache / name
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        logger.info("downloading %s", name)
        with http.stream("GET", f"{DUMP_URL}/{name}") as resp:
            resp.raise_for_status()
            with part.open("wb") as fh:
                for chunk in resp.iter_bytes(1 << 20):
                    fh.write(chunk)
        part.rename(target)


def load_places(
    cache: Path,
    countries: Iterable[str] = COUNTRIES,
    bbox: BBox = FRANCE_BBOX,
    foreign_min_population: int = FOREIGN_MIN_POPULATION,
) -> list[Place]:
    admin = read_admin_names(cache / "admin1CodesASCII.txt")
    admin.update(read_admin_names(cache / "admin2Codes.txt"))
    places: list[Place] = []
    for cc in countries:
        min_pop = 0 if cc == "FR" else foreign_min_population
        found = read_country(cache / f"{cc}.zip", cc, admin, bbox, min_pop)
        alt = cache / "alternatenames" / f"{cc}.zip"
        if alt.exists():
            apply_french_names(found, read_french_names(alt, {p.id for p in found}))
        logger.info("%s: %d places", cc, len(found))
        places += found
    return places


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="download GeoNames and write the static index")
    build.add_argument(
        "--cache",
        type=Path,
        default=Path(os.environ.get("DATA_DIR", "data")) / "places" / "geonames",
        help="GeoNames dumps (default $DATA_DIR/places/geonames)",
    )
    build.add_argument("--out", type=Path, default=Path("web/public/data/places"))
    build.add_argument("--offline", action="store_true", help="use the cache only")
    build.add_argument("--countries", default=",".join(COUNTRIES))
    build.add_argument("--foreign-min-population", type=int, default=FOREIGN_MIN_POPULATION)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    countries = [c.strip().upper() for c in args.countries.split(",") if c.strip()]
    if not args.offline:
        with httpx.Client(timeout=120, follow_redirects=True) as http:
            download(args.cache, source_files(countries), http)
    places = load_places(args.cache, countries, foreign_min_population=args.foreign_min_population)
    meta = write_index(args.out, places)
    logger.info(
        "%d places, %d search shards, %d tiles -> %s",
        meta["places"],
        len(meta["search"]),
        len(meta["near"]),
        args.out,
    )


if __name__ == "__main__":
    main()
