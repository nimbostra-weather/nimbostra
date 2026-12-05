"""Nearest cells of an unstructured grid (ICON): a bucket index on latitude/longitude.

The ICON stores keep the native triangular cells (dimension ``cell``, one
latitude and longitude per cell, see ``ingest.icon_zarr``). A point is read from
its nearest cells: ``CellIndex`` sorts the cells by 0.05° box once, when a run
is opened, and a query only measures the distances to the cells of the boxes
around the point. No scipy needed; a query costs a few microseconds.
"""

from __future__ import annotations

import math

import numpy as np

EARTH_RADIUS_KM = 6371.0
KM_PER_DEG = math.pi * EARTH_RADIUS_KM / 180.0


def haversine_km(lat: float, lon: float, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Great-circle distances (km) from (lat, lon) to each (lats, lons)."""
    p1, p2 = math.radians(lat), np.radians(lats)
    dp = p2 - p1
    dl = np.radians(lons) - math.radians(lon)
    a = np.sin(dp / 2) ** 2 + math.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


class CellIndex:
    """Cells sorted by box of ``box_deg`` degrees, for nearest-cell queries."""

    def __init__(self, lats: np.ndarray, lons: np.ndarray, box_deg: float = 0.05) -> None:
        self.lats = np.asarray(lats, dtype=np.float64)
        self.lons = np.asarray(lons, dtype=np.float64)
        if self.lats.shape != self.lons.shape or self.lats.ndim != 1:
            raise ValueError("lats and lons must be 1-D arrays of the same size")
        self.box = float(box_deg)
        if self.lats.size == 0:
            self.lat0 = self.lon0 = 0.0
            self.ny = self.nx = 0
            self._keys = np.zeros(0, dtype=np.int64)
            self._order = np.zeros(0, dtype=np.int64)
            return
        self.lat0 = float(self.lats.min())
        self.lon0 = float(self.lons.min())
        iy = np.floor((self.lats - self.lat0) / self.box).astype(np.int64)
        ix = np.floor((self.lons - self.lon0) / self.box).astype(np.int64)
        self.ny = int(iy.max()) + 1
        self.nx = int(ix.max()) + 1
        keys = iy * self.nx + ix
        self._order = np.argsort(keys, kind="stable")
        self._keys = keys[self._order]

    @property
    def size(self) -> int:
        return int(self.lats.size)

    def bounds(self) -> tuple[float, float, float, float]:
        """(lat_min, lat_max, lon_min, lon_max) of the cell centres."""
        if self.size == 0:
            raise ValueError("no cell")
        return (
            float(self.lats.min()),
            float(self.lats.max()),
            float(self.lons.min()),
            float(self.lons.max()),
        )

    def _candidates(self, lat: float, lon: float, radius_km: float) -> np.ndarray:
        """Indices of the cells in the boxes that may lie within ``radius_km``."""
        if self.size == 0:
            return np.zeros(0, dtype=np.int64)
        r_lat = radius_km / KM_PER_DEG
        r_lon = radius_km / (KM_PER_DEG * max(math.cos(math.radians(lat)), 0.05))
        y0 = max(math.floor((lat - r_lat - self.lat0) / self.box), 0)
        y1 = min(math.floor((lat + r_lat - self.lat0) / self.box), self.ny - 1)
        x0 = max(math.floor((lon - r_lon - self.lon0) / self.box), 0)
        x1 = min(math.floor((lon + r_lon - self.lon0) / self.box), self.nx - 1)
        if y0 > y1 or x0 > x1:
            return np.zeros(0, dtype=np.int64)
        parts = []
        for y in range(y0, y1 + 1):
            lo = np.searchsorted(self._keys, y * self.nx + x0, side="left")
            hi = np.searchsorted(self._keys, y * self.nx + x1, side="right")
            if hi > lo:
                parts.append(self._order[lo:hi])
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int64)

    def nearest(
        self, lat: float, lon: float, k: int, radius_km: float
    ) -> tuple[np.ndarray, np.ndarray]:
        """The ``k`` nearest cells within ``radius_km``, closest first: (indices, km)."""
        cand = self._candidates(lat, lon, radius_km)
        if cand.size == 0:
            return cand, np.zeros(0)
        d = haversine_km(lat, lon, self.lats[cand], self.lons[cand])
        keep = d <= radius_km
        cand, d = cand[keep], d[keep]
        order = np.argsort(d, kind="stable")[:k]
        return cand[order], d[order]
