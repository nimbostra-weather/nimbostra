"""In-memory place index of the site, read from ``places.json.gz`` (web.build_places).

- ``search(q)``: places whose name (or another name) starts with the query,
  accents and case ignored, best ranked first (towns by population, then peaks
  and passes by elevation);
- ``nearest(lat, lon)``: closest town to a point (map click, geolocation);
- ``by_url(slug, code)``: the place of a ``/prevision/{slug}/{code}`` page,
  with ``canonical`` False when ``code`` is another postal code of the commune.
"""

from __future__ import annotations

import bisect
import gzip
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from web.build_places import normalise

TILE_DEG = 0.5
EARTH_KM = 6371.0


@dataclass(frozen=True)
class SitePlace:
    id: int
    slug: str
    code: str
    name: str
    admin: str
    country: str
    lat: float
    lon: float
    elevation: int | None
    population: int
    kind: str

    @property
    def url(self) -> str:
        return f"/prevision/{self.slug}/{self.code}"

    def as_json(self) -> dict:
        return {
            "name": self.name,
            "admin": self.admin,
            "country": self.country,
            "lat": self.lat,
            "lon": self.lon,
            "elevation": self.elevation,
            "population": self.population,
            "kind": self.kind,
            "slug": self.slug,
            "code": self.code,
            "url": self.url,
        }


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


def _tile(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat / TILE_DEG), math.floor(lon / TILE_DEG)


class PlaceIndex:
    def __init__(self, rows: list[list], columns: list[str], attribution: str = "") -> None:
        col = {name: i for i, name in enumerate(columns)}
        self.attribution = attribution
        self.places: list[SitePlace] = []  # in rank order (the file is sorted)
        keys: list[tuple[str, int]] = []
        self._urls: dict[tuple[str, str], tuple[int, bool]] = {}
        self._tiles: dict[tuple[int, int], list[int]] = defaultdict(list)
        for i, r in enumerate(rows):
            p = SitePlace(
                id=r[col["id"]],
                slug=r[col["slug"]],
                code=r[col["code"]],
                name=r[col["name"]],
                admin=r[col["admin"]],
                country=r[col["country"]],
                lat=r[col["lat"]],
                lon=r[col["lon"]],
                elevation=r[col["elevation"]],
                population=r[col["population"]],
                kind=r[col["kind"]],
            )
            self.places.append(p)
            keys += [(k, i) for k in r[col["keys"]]]
            self._urls[(p.slug, p.code)] = (i, True)
            for alias in r[col["aliases"]]:
                self._urls.setdefault((p.slug, alias), (i, False))
            if p.kind == "town":
                self._tiles[_tile(p.lat, p.lon)].append(i)
        keys.sort()
        self._keys = [k for k, _ in keys]
        self._key_place = [i for _, i in keys]

    @classmethod
    def load(cls, path: Path) -> PlaceIndex:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            body = json.load(fh)
        return cls(body["rows"], body["columns"], body.get("attribution", ""))

    def __len__(self) -> int:
        return len(self.places)

    def search(self, query: str, limit: int = 10) -> list[SitePlace]:
        q = normalise(query)
        if not q:
            return []
        lo = bisect.bisect_left(self._keys, q)
        hi = bisect.bisect_left(self._keys, q + "￿", lo)
        # Smallest index = best rank; a place matched by several names counts once.
        found = sorted(set(self._key_place[lo:hi]))
        return [self.places[i] for i in found[:limit]]

    def nearest(
        self, lat: float, lon: float, max_km: float = 30.0
    ) -> tuple[SitePlace, float] | None:
        ti, tj = _tile(lat, lon)
        best: tuple[float, int] | None = None
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for i in self._tiles.get((ti + di, tj + dj), ()):
                    p = self.places[i]
                    d = distance_km(lat, lon, p.lat, p.lon)
                    if best is None or d < best[0]:
                        best = (d, i)
        if best is None or best[0] > max_km:
            return None
        return self.places[best[1]], best[0]

    def by_url(self, slug: str, code: str) -> tuple[SitePlace, bool] | None:
        """(place, canonical) for a page URL, None if unknown."""
        hit = self._urls.get((slug, code.lower()))
        if hit is None:
            return None
        i, canonical = hit
        return self.places[i], canonical
