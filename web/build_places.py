"""GeoNames + La Poste postal codes -> place index of the web site (web/lieux.md).

Built once (``python -m web.build_places build``, from the repository root
with ``PYTHONPATH=src``) into
``$DATA_DIR/places/places.json.gz``; the site (``web.app``) loads it in memory
for the place search, the nearest place and the ``/prevision/{slug}/{code}``
pages.

Sources:
- GeoNames dumps (https://download.geonames.org/export/dump/, CC BY 4.0,
  attribution required): ``<CC>.zip`` (one ``<CC>.txt``, tab-separated, 19
  columns: geonameid, name, asciiname, alternatenames, latitude, longitude,
  feature class, feature code, country code, cc2, admin1..admin4 codes,
  population, elevation, dem, timezone, modification date),
  ``admin1CodesASCII.txt`` / ``admin2Codes.txt`` (``CC.A1`` / ``CC.A1.A2``,
  name) and ``alternatenames/<CC>.zip`` (French names of foreign places:
  Genève, Turin, Bâle...);
- La Poste, base officielle des codes postaux (data.gouv.fr, Licence Ouverte
  2.0), CSV with the INSEE code, the commune name and the postal code of every
  commune. Read with tolerant column names (case, ``;`` or ``,``).

Kept: populated places (class P, without historical, abandoned or destroyed
ones) and peaks, mountains and passes (PK, MT, PASS), inside the France +
~100 km box. Foreign towns below ``--foreign-min-population`` are dropped;
every French place is kept.

URL of a place: ``/prevision/<slug>/<code>``, slug = normalised name with
hyphens; code = postal code for a French place (lowest one of its commune,
the others kept as aliases), else the département for a French place without
one (Paris, Lyon, Marseille: arrondissements only in La Poste), else the
lower-case country code (``geneve/ch``). Peaks and passes use the country
code. A (slug, code) pair already taken by a better ranked place gets
``-2``, ``-3``... appended to the slug.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import logging
import os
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
POSTCODES_URL = (
    "https://data.laposte.fr/data-fair/api/v1/datasets/laposte-hexasmal/"
    "metadata-attachments/base-officielle-codes-postaux.csv"
)
POSTCODES_FILE = "laposte-codes-postaux.csv"
OUTPUT_NAME = "places.json.gz"
FORMAT_VERSION = 2
ATTRIBUTION = (
    "Lieux : GeoNames (https://www.geonames.org/), licence CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/) ; codes postaux : La Poste, "
    "Licence Ouverte 2.0. Données filtrées et recadrées par Nimbostra."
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
COLUMNS = [
    "id",
    "slug",
    "code",
    "name",
    "admin",
    "country",
    "lat",
    "lon",
    "elevation",
    "population",
    "kind",
    "keys",
    "aliases",
]

_FOLD = str.maketrans({"œ": "oe", "Œ": "oe", "æ": "ae", "Æ": "ae", "ß": "ss"})


def normalise(text: str) -> str:
    """Search key of a name: no accents, lower case, words split by one space."""
    text = unicodedata.normalize("NFKD", text.translate(_FOLD))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    out = "".join(c if ("a" <= c <= "z" or "0" <= c <= "9") else " " for c in text)
    return " ".join(out.split())


def slugify(text: str) -> str:
    return normalise(text).replace(" ", "-")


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
    admin2: str = ""  # French département code
    insee: str = ""  # GeoNames admin4 (French commune code), may be empty
    names: list[str] = field(default_factory=list)  # extra searchable names
    slug: str = ""
    code: str = ""
    aliases: list[str] = field(default_factory=list)  # other postal codes

    def rank(self) -> tuple:
        # Towns by population, then reliefs by elevation; id for a stable order.
        return (self.kind != "town", -self.population, -(self.elevation or 0), self.id)

    def keys(self) -> list[str]:
        return list(dict.fromkeys(k for k in map(normalise, [self.name, *self.names]) if k))

    def row(self) -> list:
        return [
            self.id,
            self.slug,
            self.code,
            self.name,
            self.admin,
            self.country,
            round(self.lat, 5),
            round(self.lon, 5),
            self.elevation,
            self.population,
            self.kind,
            self.keys(),
            self.aliases,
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
    for r in _rows(_zip_lines(path, path.stem + ".txt")):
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
                admin2=r[11] if r[8] == "FR" else "",
                insee=r[13] if r[8] == "FR" else "",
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
        p.names.extend(n for n in names[1:] if n != p.name and n not in p.names)


@dataclass
class PostalCodes:
    """La Poste base: postal codes by INSEE code and by (département, name)."""

    by_insee: dict[str, list[str]] = field(default_factory=dict)
    by_name: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def lookup(self, place: Place) -> list[str]:
        if place.insee and place.insee in self.by_insee:
            return self.by_insee[place.insee]
        return self.by_name.get((place.admin2, normalise(place.name)), [])


def _department(insee: str) -> str:
    # 2A/2B (Corse) are kept as is; the overseas 97x have three characters.
    return insee[:3] if insee.startswith("97") else insee[:2]


def read_postcodes(path: Path) -> PostalCodes:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    delimiter = ";" if text.split("\n", 1)[0].count(";") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    columns = {normalise(c).replace(" ", "_"): c for c in reader.fieldnames or []}
    try:
        insee_col = columns["code_commune_insee"]
        code_col = columns["code_postal"]
        name_col = columns["nom_de_la_commune"]
    except KeyError as exc:
        raise SystemExit(f"{path}: column {exc} not found in {reader.fieldnames}") from exc
    by_insee: dict[str, set[str]] = defaultdict(set)
    by_name: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in reader:
        insee = (row[insee_col] or "").strip().zfill(5)
        code = (row[code_col] or "").strip().zfill(5)
        if not code.strip("0"):
            continue
        by_insee[insee].add(code)
        by_name[(_department(insee), normalise(row[name_col] or ""))].add(code)
    return PostalCodes(
        by_insee={k: sorted(v) for k, v in by_insee.items()},
        by_name={k: sorted(v) for k, v in by_name.items()},
    )


def assign_urls(places: list[Place], postcodes: PostalCodes | None) -> None:
    """Sets ``slug``, ``code`` and ``aliases``; best ranked places get the plain slug."""
    taken: set[tuple[str, str]] = set()
    for p in sorted(places, key=Place.rank):
        codes: list[str] = []
        if p.country == "FR" and p.kind == "town" and postcodes is not None:
            codes = postcodes.lookup(p)
        if codes:
            p.code, p.aliases = codes[0], codes[1:]
        elif p.country == "FR" and p.kind == "town" and p.admin2:
            p.code = p.admin2.lower()
        else:
            p.code = p.country.lower()
        base = slugify(p.name) or str(p.id)
        slug, n = base, 1
        while (slug, p.code) in taken:
            n += 1
            slug = f"{base}-{n}"
        p.slug = slug
        taken.add((slug, p.code))


def write_index(path: Path, places: list[Place], now: datetime | None = None) -> dict:
    """Writes ``path`` (gzip JSON) through a temporary file."""
    ordered = sorted(places, key=Place.rank)
    meta = {
        "version": FORMAT_VERSION,
        "generated": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": ATTRIBUTION,
        "places": len(ordered),
        "by_country": dict(sorted(_count(p.country for p in ordered).items())),
        "with_postcode": sum(1 for p in ordered if p.code.isdigit() and len(p.code) == 5),
    }
    body = {**meta, "columns": COLUMNS, "rows": [p.row() for p in ordered]}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(body, fh, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)
    return meta


def _count(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for v in values:
        counts[v] += 1
    return counts


def source_files(countries: Iterable[str]) -> list[tuple[str, str]]:
    """(URL, file name in the cache) of every source."""
    files = [(f"{DUMP_URL}/{n}", n) for n in ("admin1CodesASCII.txt", "admin2Codes.txt")]
    for cc in countries:
        files += [
            (f"{DUMP_URL}/{cc}.zip", f"{cc}.zip"),
            (f"{DUMP_URL}/alternatenames/{cc}.zip", f"alternatenames/{cc}.zip"),
        ]
    files.append((POSTCODES_URL, POSTCODES_FILE))
    return files


def download(cache: Path, files: Iterable[tuple[str, str]], http: httpx.Client) -> None:
    for url, name in files:
        target = cache / name
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        logger.info("downloading %s", url)
        with http.stream("GET", url) as resp:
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
    postcodes_path = cache / POSTCODES_FILE
    postcodes = read_postcodes(postcodes_path) if postcodes_path.exists() else None
    if postcodes is None:
        logger.warning("%s missing: French places get their département code", postcodes_path)
    assign_urls(places, postcodes)
    return places


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="download the sources and write the place index")
    build.add_argument(
        "--cache",
        type=Path,
        default=data_dir / "places" / "sources",
        help="downloaded sources (default $DATA_DIR/places/sources)",
    )
    build.add_argument("--out", type=Path, default=data_dir / "places" / OUTPUT_NAME)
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
        "%d places (%d with a postal code), %.1f MB -> %s",
        meta["places"],
        meta["with_postcode"],
        args.out.stat().st_size / 1e6,
        args.out,
    )


if __name__ == "__main__":
    main()
