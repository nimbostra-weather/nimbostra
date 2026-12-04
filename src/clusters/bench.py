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
from collections import Counter
from datetime import timedelta
from pathlib import Path

import numpy as np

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
    parser.add_argument(
        "--centering",
        action="append",
        choices=("none", "family"),
        help="distance on raw values or on anomalies from each family's mean "
        "(repeatable, combined with every --criterion; default: weights.yml)",
    )
    parser.add_argument(
        "--weights",
        action="append",
        help="distance weights to compare, e.g. precip3h=1,lcc=1 (repeatable, combined "
        "with the other options; unnamed variables keep weights.yml)",
    )
    parser.add_argument(
        "--bias", action="store_true", help="print the mean of each model per window and point"
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--verbose", action="store_true", help="print every point's clusters")
    args = parser.parse_args(argv)

    load_dotenv()
    data_dir = Path(os.environ.get("DATA_DIR", "data/zarr"))
    base = cluster_config.load(args.config)
    configs = [base.with_criterion(c) for c in args.criterion] if args.criterion else [base]
    if args.centering:
        configs = [c.with_centering(x) for c in configs for x in args.centering]
    if args.weights:
        configs = [c.with_weights(w) for c in configs for w in args.weights]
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
    quality = {_label(cfg): Quality() for cfg in configs}
    bias = Bias()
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
                quality[_label(cfg)].add(res.body)
                if cfg is configs[0]:
                    rows = model_means(res, reads)
                    bias.add(rows)
                    if args.bias and (k == 0 or args.verbose):
                        _print_bias(rows, lat, lon, a, b, res.target)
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
    print("\n=== model offsets (first pair of models, per point and window) ===")
    print(bias)
    print("\n=== clusters (per point and window) ===")
    for label, q in quality.items():
        print(f"{label:<26} {q}")
    return 0


def _label(cfg) -> str:
    v = cfg.variables
    return (
        f"{cfg.criterion} centering={cfg.centering} "
        f"rain={v['precip3h'].weight:g} lcc={v['lcc'].weight:g}"
    )


LAPSE = 0.0065


def model_means(res, reads) -> list[dict]:
    """Per model, means over the window and the members: t2m (corrected and raw),
    orography, 3 h rain, wind speed, lcc, and the members' t2m spread."""
    a = res.aligned
    orog = {r.model: r.orog for r in reads}
    rows = []
    for entry in a.models:
        model = entry["model"]
        idx = [i for i, m in enumerate(a.members) if m.model == model]
        t = a.fields["t2m"][idx]
        o = orog.get(model)
        t_mean = float(np.nanmean(t))
        raw = t_mean
        if res.target is not None and o is not None:
            raw = t_mean + LAPSE * (res.target - o)
        speed = np.hypot(a.fields["u10"][idx], a.fields["v10"][idx])
        spread = np.nanstd(t, axis=0) if len(idx) > 1 else np.zeros(t.shape[1])
        rows.append(
            {
                "model": model,
                "orog": o,
                "t2m": t_mean,
                "t2m_raw": raw,
                "t2m_spread": float(np.nanmean(spread)),
                "rain": float(np.nanmean(np.nansum(a.fields["precip3h"][idx], axis=1))),
                "wind": float(np.nanmean(speed)),
                "lcc": float(np.nanmean(a.fields["lcc"][idx])),
            }
        )
    return rows


def _print_bias(rows, lat, lon, a, b, target) -> None:
    print(f"\nbias {lat:.3f},{lon:.3f} window {a}:{b} h, target elevation {target}")
    for r in rows:
        print(
            f"  {r['model']:<9} orog {r['orog'] or 0:6.0f} m  t2m {r['t2m']:5.1f} "
            f"(raw {r['t2m_raw']:5.1f}, spread {r['t2m_spread']:.2f})  "
            f"rain {r['rain']:5.1f} mm  wind {r['wind']:4.1f} m/s  lcc {r['lcc']:4.0f} %"
        )


class Bias:
    """Offsets between the first two models, to tell a model bias from scenarios."""

    def __init__(self) -> None:
        self.pairs: list[tuple[dict, dict]] = []

    def add(self, rows: list[dict]) -> None:
        if len(rows) >= 2:
            self.pairs.append((rows[0], rows[1]))

    def __str__(self) -> str:
        if not self.pairs:
            return "-"
        a, b = self.pairs[0][0]["model"], self.pairs[0][1]["model"]

        def med(f) -> float:
            return statistics.median(f(x, y) for x, y in self.pairs)

        d_orog = [(x["orog"] or 0) - (y["orog"] or 0) for x, y in self.pairs]
        d_t = [x["t2m"] - y["t2m"] for x, y in self.pairs]
        corr = float(np.corrcoef(d_orog, d_t)[0, 1]) if len(self.pairs) > 2 else float("nan")
        return (
            f"{a} - {b}, medians over {len(self.pairs)} cases:\n"
            f"  |t2m| corrected {med(lambda x, y: abs(x['t2m'] - y['t2m'])):.2f} degC, "
            f"raw {med(lambda x, y: abs(x['t2m_raw'] - y['t2m_raw'])):.2f} degC; "
            f"mean t2m spread {med(lambda x, y: (x['t2m_spread'] + y['t2m_spread']) / 2):.2f} degC\n"
            f"  t2m {a} - {b}: median {statistics.median(d_t):+.2f} degC; "
            f"correlation with orography difference {corr:+.2f}\n"
            f"  |rain| {med(lambda x, y: abs(x['rain'] - y['rain'])):.1f} mm, "
            f"|wind| {med(lambda x, y: abs(x['wind'] - y['wind'])):.1f} m/s, "
            f"|lcc| {med(lambda x, y: abs(x['lcc'] - y['lcc'])):.0f} %"
        )


class Quality:
    """Cluster counts, central probability and single-model clusters, per criterion."""

    def __init__(self) -> None:
        self.counts: list[int] = []
        self.central: list[float] = []
        self.single = 0
        self.seen = 0
        self.mixed: list[float] = []
        self.wet = Counter()

    def add(self, body: dict) -> None:
        self.counts.append(len(body["clusters"]))
        self.central.append(body["clusters"][0]["probability"])
        families = {m["model"]: m.get("family", m["model"]) for m in body["models"]}
        mixed = 0.0
        for c in body["clusters"]:
            self.seen += 1
            self.single += len(c["by_model"]) == 1 and len(body["models"]) > 1
            if len({families[m] for m in c["by_model"]}) > 1:
                mixed += c["probability"]
        self.mixed.append(mixed)
        kind = "dry" if "precip3h" in body["distance"]["dropped"] else "wet"
        self.wet[kind] += 1
        self.wet[f"{kind}_clusters"] += len(body["clusters"])
        self.wet[f"{kind}_single"] += sum(
            len(c["by_model"]) == 1 and len(body["models"]) > 1 for c in body["clusters"]
        )

    def __str__(self) -> str:
        if not self.counts:
            return "-"
        return (
            f"clusters median {statistics.median(self.counts)} max {max(self.counts)}; "
            f"central p median {statistics.median(self.central):.2f}; "
            f"p in multi-family clusters median {statistics.median(self.mixed):.2f}; "
            + "".join(
                f"{k}: {self.wet[k]} cases, {self.wet[k + '_clusters'] / self.wet[k]:.1f} "
                f"clusters, single-model {self.wet[k + '_single']}/{self.wet[k + '_clusters']}; "
                for k in ("wet", "dry")
                if self.wet[k]
            )
            + f"single-model clusters {self.single}/{self.seen}"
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
