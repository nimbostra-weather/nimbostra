"""Measure the clusters on the published Zarr stores (real data, on the server).

From ``src``, with ``DATA_DIR`` in the environment or ``.env``::

    python -m clusters.bench --models ifs-ens,pearp
    python -m clusters.bench --models arome,arpege,ifs,arome-pe,pearp,ifs-ens \\
        --points 30 --repeat 3 --window 0:48 --window 48:96

For each point (Annecy, then random points over France), it reads every model
(first read = cold, then ``--repeat`` warm reads), clusters each window and
prints the timings (median, 95th percentile, max) and a composition summary:
how many clusters, their probability and models. A cluster made of a single
model is the sign that the distance separates models rather than scenarios.
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import time
from datetime import timedelta
from pathlib import Path

from clusters import config as cluster_config
from clusters.engine import cluster_point, read_models
from ingest.dem import open_dem
from ingest.dotenv import load_dotenv
from point.reader import RunStore

ANNECY = (45.899, 6.129)
FRANCE = (42.5, 50.8, -4.5, 7.8)  # lat_min, lat_max, lon_min, lon_max


def _pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, round(q * (len(values) - 1)))]


def _stats(name: str, values: list[float]) -> str:
    if not values:
        return f"{name:<22} -"
    return (
        f"{name:<22} median {statistics.median(values):7.1f} ms   "
        f"p95 {_pct(values, 0.95):7.1f} ms   max {max(values):7.1f} ms   (n={len(values)})"
    )


def _window(text: str) -> tuple[int, int]:
    a, b = text.split(":")
    return int(a), int(b)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--models", default="ifs-ens,pearp", help="comma-separated")
    parser.add_argument("--points", type=int, default=20, help="random points after Annecy")
    parser.add_argument("--repeat", type=int, default=3, help="warm reads per point")
    parser.add_argument(
        "--window",
        type=_window,
        action="append",
        help="hours after the latest run start, e.g. 0:48 (repeatable; default 0:48)",
    )
    parser.add_argument("--config", type=Path, default=None, help="weights.yml to use")
    parser.add_argument(
        "--criterion",
        action="append",
        help="central cluster criterion to compare, e.g. fraction=0.5, std=0.5, radius=1 "
        "(repeatable; default: the one of weights.yml)",
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--verbose", action="store_true", help="print every point's clusters")
    args = parser.parse_args(argv)

    load_dotenv()
    data_dir = Path(os.environ.get("DATA_DIR", "data/zarr"))
    base = cluster_config.load(args.config)
    configs = [base.with_criterion(c) for c in args.criterion] if args.criterion else [base]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    stores = {m: RunStore(data_dir / m, m) for m in models}
    dem = open_dem(data_dir)
    windows = args.window or [(0, 48)]

    rng = random.Random(args.seed)
    points = [ANNECY] + [
        (rng.uniform(*FRANCE[:2]), rng.uniform(*FRANCE[2:])) for _ in range(args.points)
    ]
    cold: dict[str, list[float]] = {m: [] for m in models}
    warm: dict[str, list[float]] = {m: [] for m in models}
    read_total_cold: list[float] = []
    read_total_warm: list[float] = []
    totals: list[float] = []
    steps: dict[str, list[float]] = {"align_ms": [], "cluster_ms": [], "summary_ms": []}
    quality = {cfg.criterion: Quality() for cfg in configs}
    for k, (lat, lon) in enumerate(points):
        t0 = time.perf_counter()
        reads, errors = read_models(stores, lat, lon)
        read_total_cold.append((time.perf_counter() - t0) * 1000)
        for r in reads:
            cold[r.model].append(r.read_ms)
        for _ in range(args.repeat):
            t0 = time.perf_counter()
            reads, errors = read_models(stores, lat, lon)
            read_total_warm.append((time.perf_counter() - t0) * 1000)
            for r in reads:
                warm[r.model].append(r.read_ms)
        if errors and k == 0:
            for m, e in errors.items():
                print(f"[{m}] {e}")
        if not reads:
            continue
        latest = max(r.run for r in reads)
        for cfg in configs:
            for a, b in windows:
                t0 = time.perf_counter()
                try:
                    res = cluster_point(
                        reads,
                        lat,
                        lon,
                        cfg,
                        dem=dem,
                        start=latest + timedelta(hours=max(a, cfg.step_hours)),
                        end=latest + timedelta(hours=b),
                    )
                except ValueError as exc:
                    if k == 0:
                        print(f"window {a}:{b}: {exc}")
                    continue
                totals.append((time.perf_counter() - t0) * 1000)
                for name, values in steps.items():
                    values.append(res.timing[name])
                quality[cfg.criterion].add(res.body)
                if k == 0 or args.verbose:
                    _print_point(res.body, lat, lon, a, b)

    print("\n=== timings (read = Zarr read and interpolation of every member) ===")
    for m in models:
        print(_stats(f"read {m} cold", cold[m]))
        print(_stats(f"read {m} warm", warm[m]))
    print(_stats("read all cold", read_total_cold))
    print(_stats("read all warm", read_total_warm))
    for name, values in steps.items():
        print(_stats(name, values))
    print(_stats("align+cluster+summary", totals))
    print("\n=== clusters (per point and window) ===")
    for criterion, q in quality.items():
        print(f"{criterion:<14} {q}")
    return 0


class Quality:
    """Cluster counts, central probability and single-model clusters, per criterion."""

    def __init__(self) -> None:
        self.counts: list[int] = []
        self.central: list[float] = []
        self.single = 0
        self.seen = 0

    def add(self, body: dict) -> None:
        self.counts.append(len(body["clusters"]))
        self.central.append(body["clusters"][0]["probability"])
        for c in body["clusters"]:
            self.seen += 1
            self.single += len(c["by_model"]) == 1 and len(body["models"]) > 1

    def __str__(self) -> str:
        if not self.counts:
            return "-"
        return (
            f"clusters median {statistics.median(self.counts)} max {max(self.counts)}; "
            f"central p median {statistics.median(self.central):.2f}; "
            f"single-model clusters {self.single}/{self.seen}"
        )


def _print_point(body: dict, lat: float, lon: float, a: int, b: int) -> None:
    print(
        f"\n{lat:.3f},{lon:.3f} window {a}:{b} h  {body['members']} members, "
        f"elevation {body['elevation']}, distance {body['distance']}"
    )
    for m in body["models"]:
        print(f"  model {m}")
    for m in body["excluded_models"]:
        print(f"  excluded {m}")
    for i, c in enumerate(body["clusters"]):
        mark = "*" if i == body["most_likely"] else " "
        t = c["series"]["temperature"]["values"]
        p = c["series"]["precipitation"]["values"]
        print(
            f" {mark}{c['kind']:<8} p={c['probability']:.2f} n={c['size']:<3} "
            f"{c['by_model']}  T {t[0]}..{t[-1]}  pluie {sum(x or 0 for x in p):.1f} mm"
        )


if __name__ == "__main__":
    raise SystemExit(main())
