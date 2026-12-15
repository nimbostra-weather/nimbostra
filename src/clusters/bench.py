"""Measure the clusters on the published Zarr stores (real data, on the server).

From ``src``, with ``DATA_DIR`` in the environment or ``.env``::

    python -m clusters.bench --models ifs-ens,pearp
    python -m clusters.bench --models arome,arpege,ifs,arome-pe,pearp,ifs-ens \\
        --points 30 --repeat 3 --window 0:48 --window 48:96
    python -m clusters.bench --models arome,arome-pe,icon-d2,icon-d2-eps,... \\
        --preset diag --repeat 0 --window 0:36 --bias
    python -m clusters.bench --models arome,arpege,ifs,arome-pe,pearp,ifs-ens,... \\
        --preset diag --repeat 0 --engine both

``--engine synoptic`` (or ``both``) runs the synoptic engine of the
``synoptic`` section of the config: day windows J-J+1, then one per day to J+7
(``cluster_days``, as the API), with the box variables read once per point;
``--window`` only applies to the surface engine.

``--point name=lat,lon`` (repeatable) or ``--preset diag`` (plains, valleys
and summits inside the ICON-D2 domain, ``PRESETS``) replace Annecy and the
random points; ``--points`` then adds random points after them.

For each point (Annecy, then random points over France), it reads every model
as the API route does, all models in one concurrent pass (first read = cold,
then ``--repeat`` warm reads), then each model alone for its own time
(``read <model> alone``), clusters each window and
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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from clusters import config as cluster_config
from clusters.engine import box_plan, cluster_days, cluster_point, read_model, read_models
from ingest.dem import open_dem
from ingest.dotenv import load_dotenv
from point.reader import RunStore

ANNECY = (45.899, 6.129)
FRANCE = (42.5, 50.8, -4.5, 7.8)  # lat_min, lat_max, lon_min, lon_max


@dataclass(frozen=True)
class Point:
    name: str
    kind: str  # plain, valley, mountain, random
    lat: float
    lon: float


# Named points to tell a model bias from a real disagreement: plains, valleys
# (night inversions) and summits, all inside the ICON-D2 domain (more than
# 20 km from its edge). The Semnoz is the summit above Annecy.
PRESETS: dict[str, list[Point]] = {
    "diag": [
        Point("paris", "plain", 48.822, 2.338),
        Point("lille", "plain", 50.570, 3.098),
        Point("reims", "plain", 49.209, 4.155),
        Point("orleans", "plain", 47.988, 1.778),
        Point("strasbourg", "plain", 48.549, 7.628),
        Point("toulouse", "plain", 43.621, 1.379),
        Point("annecy", "valley", 45.899, 6.129),
        Point("chambery", "valley", 45.641, 5.877),
        Point("grenoble", "valley", 45.188, 5.725),
        Point("clermont", "valley", 45.787, 3.149),
        Point("lyon", "valley", 45.727, 4.944),
        Point("chamonix", "valley", 45.924, 6.870),
        Point("semnoz", "mountain", 45.797, 6.106),
        Point("puy-de-dome", "mountain", 45.772, 2.964),
        Point("grand-ballon", "mountain", 47.901, 7.098),
        Point("aigoual", "mountain", 44.121, 3.581),
    ],
}

# Hours UTC (3-hourly grid) of the night and afternoon means of --bias:
# 01-07 h and 13-16 h in France in winter.
NIGHT_UTC = (0, 3, 6)
DAY_UTC = (12, 15)


def _point(text: str) -> Point:
    """``name=lat,lon`` or ``lat,lon``; ``name=lat,lon,kind`` sets the kind."""
    name, _, coords = text.rpartition("=")
    parts = coords.split(",")
    lat, lon = float(parts[0]), float(parts[1])
    kind = parts[2] if len(parts) > 2 else "named"
    return Point(name or f"{lat:.3f},{lon:.3f}", kind, lat, lon)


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
    parser.add_argument(
        "--points",
        type=int,
        default=None,
        help="random points after the named ones (default: 20 after Annecy, 0 after "
        "--point/--preset)",
    )
    parser.add_argument(
        "--point",
        type=_point,
        action="append",
        help="named point name=lat,lon[,kind] (repeatable; replaces Annecy)",
    )
    parser.add_argument("--preset", choices=sorted(PRESETS), help="named points, see PRESETS")
    parser.add_argument("--repeat", type=int, default=3, help="warm reads per point")
    parser.add_argument(
        "--window",
        type=_window,
        action="append",
        help="hours after the latest run start, e.g. 0:48 (repeatable; default 0:48)",
    )
    parser.add_argument(
        "--config", type=Path, default=None, help="clusters.yml to use (means.yml next to it)"
    )
    parser.add_argument(
        "--criterion",
        action="append",
        help="central cluster criterion to compare, e.g. fraction=0.5, std=0.5, radius=1 "
        "(repeatable; default: the one of clusters.yml)",
    )
    parser.add_argument(
        "--centering",
        action="append",
        choices=("none", "family"),
        help="distance on raw values or on anomalies from each family's mean "
        "(repeatable, combined with every --criterion; default: clusters.yml)",
    )
    parser.add_argument(
        "--weights",
        action="append",
        help="distance weights to compare, e.g. precip3h=1,lcc=1 (repeatable, combined "
        "with the other options; unnamed variables keep clusters.yml)",
    )
    parser.add_argument(
        "--bias",
        action="store_true",
        help="print the mean of each model and each family's offset from the other "
        "families, per window and point, then their medians by kind of point",
    )
    parser.add_argument(
        "--engine",
        choices=("surface", "synoptic", "both"),
        default="surface",
        help="surface: --window tubings of the fixed vector (default); synoptic: day "
        "windows with the synoptic section's variables; both: each",
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--verbose", action="store_true", help="print every point's clusters")
    parser.add_argument(
        "--no-previous",
        action="store_true",
        help="latest runs only, even with previous_run in clusters.yml",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    data_dir = Path(os.environ.get("DATA_DIR", "data/zarr"))
    base = cluster_config.load(args.config)
    syn = cluster_config.load(args.config, engine="synoptic") if args.engine != "surface" else None
    if args.no_previous:
        base = replace(base, previous_half_life=None, fingerprint="")
        syn = None if syn is None else replace(syn, previous_half_life=None, fingerprint="")
    previous = base.previous_run
    run_surface = args.engine != "synoptic"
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
    named = (PRESETS[args.preset] if args.preset else []) + (args.point or [])
    n_random = args.points if args.points is not None else (0 if named else 20)
    points = (named or [Point("annecy", "valley", *ANNECY)]) + [
        Point(f"random{i + 1}", "random", rng.uniform(*FRANCE[:2]), rng.uniform(*FRANCE[2:]))
        for i in range(n_random)
    ]
    shown = {p.name for p in named} or {"annecy"}
    alone: dict[str, list[float]] = {m: [] for m in models}
    read_total_cold: list[float] = []
    read_total_warm: list[float] = []
    read_box: list[float] = []  # box pass of the synoptic engine, within read all
    totals: list[float] = []
    steps: dict[str, list[float]] = {"align_ms": [], "cluster_ms": [], "summary_ms": []}
    quality = {_label(cfg): Quality() for cfg in configs} if run_surface else {}
    bias = Bias()
    families = FamilyBias()
    for k, point in enumerate(points):
        lat, lon = point.lat, point.lon
        show = point.name in shown or args.verbose
        box = None
        if syn is not None:
            now = _latest(stores) + timedelta(hours=1)
            box = box_plan(lat, lon, syn, now)
        t0 = time.perf_counter()
        reads, errors = read_models(stores, lat, lon, box, previous=previous)
        read_total_cold.append((time.perf_counter() - t0) * 1000)
        for _ in range(args.repeat):
            t0 = time.perf_counter()
            reads, errors = read_models(stores, lat, lon, box, previous=previous)
            read_total_warm.append((time.perf_counter() - t0) * 1000)
            if box is not None and reads and any(r.box for r in reads):
                read_box.append(reads[0].box_ms)
            for r in reads:
                if r.previous:
                    continue
                alone[r.model].append(read_model(stores[r.model], lat, lon).read_ms)
        if errors and show:
            for m, e in errors.items():
                print(f"[{point.name}] [{m}] {e}")
        if not reads:
            continue
        latest = max(r.run for r in reads)
        if syn is not None:
            _synoptic_point(reads, point, syn, dem, now, quality, show)
        for cfg in configs if run_surface else ():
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
                    if show:
                        print(f"[{point.name}] window {a}:{b}: {exc}")
                    continue
                totals.append((time.perf_counter() - t0) * 1000)
                for name, values in steps.items():
                    values.append(res.timing[name])
                quality[_label(cfg)].add(res.body, cfg)
                if cfg is configs[0]:
                    rows = model_means(res, reads)
                    bias.add(rows)
                    fam = family_offsets(res, reads, cfg)
                    families.add(point, (a, b), fam)
                    if args.bias and show:
                        _print_bias(rows, point, a, b, res.target)
                        _print_family_offsets(fam)
                if show:
                    _print_point(res.body, point, a, b, cfg)

    print("\n=== timings (read = Zarr read and interpolation of every member) ===")
    for m in models:
        print(_stats(f"read {m} alone", alone[m]))
    print(_stats("read all cold", read_total_cold))
    print(_stats("read all warm", read_total_warm))
    if read_box:
        print(_stats("  of which box (warm)", read_box))
    for name, values in steps.items():
        print(_stats(name, values))
    print(_stats("align+cluster+summary", totals))
    print("\n=== model offsets (first pair of models, per point and window) ===")
    print(bias)
    if args.bias:
        print("\n=== family offsets from the other families (medians by kind of point) ===")
        print(families)
    print("\n=== clusters (per point and window) ===")
    for label, q in quality.items():
        print(f"{label:<26} {q}")
    return 0


def _latest(stores) -> datetime:
    """Most recent published run of the stores (the bench's request time - 1 h)."""
    runs = []
    for store in stores.values():
        try:
            runs.append(store.latest()[0])
        except LookupError:
            continue
    if not runs:
        raise SystemExit("no published run")
    return max(runs)


def _synoptic_point(reads, point: Point, cfg, dem, now, quality: dict, show: bool) -> None:
    """Synoptic engine at one point: every day window, counted per window kind."""
    try:
        res = cluster_days(reads, point.lat, point.lon, cfg, dem=dem, now=now)
    except ValueError as exc:
        if show:
            print(f"[{point.name}] synoptic: {exc}")
        return
    for w in res.body["windows"]:
        days = w["days"]
        label = f"synoptic J+{days[0]}" + (f"-J+{days[-1]}" if len(days) > 1 else "")
        if "error" in w:
            if show:
                print(f"[{point.name}] {label}: {w['error']}")
            continue
        quality.setdefault(label, Quality()).add(w, cfg)
        if show:
            _print_synoptic(w, point, label)


def _print_synoptic(w: dict, point: Point, label: str) -> None:
    d = w["distance"]
    print(
        f"\n{point.name} ({point.kind}) {point.lat:.3f},{point.lon:.3f} {label} "
        f"{w['window']['start']}..{w['window']['end']}  {w['members']} members, "
        f"variables {d['variables']} radius {d['radius']} dropped {d['dropped']}"
    )
    for m in w["excluded_models"]:
        print(f"  excluded {_run_label(m)}: {m['reason']}")
    for i, c in enumerate(w["clusters"]):
        mark = "*" if i == w["most_likely"] else " "
        s = c["series"]
        t = s["temperature"]["values"]
        p = s["precipitation"]["values"]
        msl = s.get("pressure_msl", {}).get("values") or [None]
        lcc = s["cloud_l"]
        bimodal = sum(lcc.get("bimodal", []))
        print(
            f" {mark}{c['kind']:<8} p={c['probability']:.2f} n={c['size']:<3} {c['by_model']}  "
            f"T {t[0]}..{t[-1]}  pluie {sum(x or 0 for x in p):.1f} mm  "
            f"mslp {msl[0]}..{msl[-1]}  lcc bimodale {bimodal}/{len(t)} pas"
        )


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
        spread = _col_std(t) if len(idx) > 1 else np.zeros(t.shape[1])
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
                "tcc": _nanmean(a.fields["tcc"][idx]),
            }
        )
    return rows


def _run_label(entry: dict) -> str:
    """``model run`` of an excluded_models entry, ``(previous)`` for a previous run."""
    run = entry.get("run", "")
    run = f" {run[8:10]}/{run[5:7]} {run[11:13]}Z" if run else ""  # " 15/12 06Z"
    return f"{entry['model']}{run}" + (" (previous)" if entry.get("previous") else "")


def _col_std(t: np.ndarray) -> np.ndarray:
    """Standard deviation per column (member, time), NaN where no member has a
    value (a step past the end of every run): no numpy warning."""
    out = np.full(t.shape[1], np.nan)
    ok = (~np.isnan(t)).any(axis=0)
    if ok.any():
        out[ok] = np.nanstd(t[:, ok], axis=0)
    return out


def _nanmean(values: np.ndarray) -> float:
    """Mean ignoring NaN; NaN (no warning) when every value is NaN."""
    values = np.asarray(values, dtype=float)
    ok = ~np.isnan(values)
    return float(values[ok].mean()) if ok.any() else float("nan")


def _print_bias(rows, point: Point, a, b, target) -> None:
    print(
        f"\nbias {point.name} ({point.kind}) {point.lat:.3f},{point.lon:.3f} window {a}:{b} h, "
        f"target elevation {target}"
    )
    for r in rows:
        print(
            f"  {r['model']:<11} orog {r['orog'] or 0:6.0f} m  t2m {r['t2m']:5.1f} "
            f"(raw {r['t2m_raw']:5.1f}, spread {r['t2m_spread']:.2f})  "
            f"rain {r['rain']:5.1f} mm  wind {r['wind']:4.1f} m/s  lcc {r['lcc']:4.0f} %  "
            f"tcc {_fmt('{:4.0f}', r['tcc'])} %"
        )


def _fmt(fmt: str, value: float) -> str:
    """``fmt`` applied to ``value``, or a dash as wide as a typical value for NaN."""
    if value is None or np.isnan(value):
        return "-".rjust(len(fmt.format(0.0)))
    return fmt.format(value)


# Variables of the family offsets: (key, label, format).
OFFSET_VARS = (
    ("t2m", "t2m", "{:+5.1f}"),
    ("t2m_raw", "raw", "{:+5.1f}"),
    ("t2m_night", "night", "{:+5.1f}"),
    ("t2m_day", "day", "{:+5.1f}"),
    ("orog", "orog", "{:+5.0f}"),
    ("rain", "rain", "{:+5.1f}"),
    ("wind", "wind", "{:+5.1f}"),
    ("lcc", "lcc", "{:+4.0f}"),
    ("tcc", "tcc", "{:+4.0f}"),
)


def family_offsets(res, reads, config) -> dict[str, dict]:
    """Per family: means over the window and its members, and offsets from the
    other families (each family one vote: the mean of their family means).

    t2m is the altitude-corrected value the distance uses, ``t2m_raw`` the model's
    own value (the correction removed), ``t2m_night``/``t2m_day`` the corrected
    value at ``NIGHT_UTC``/``DAY_UTC`` only, ``orog`` the mean model orography.
    ``z`` is the t2m offset in units of the other families' mean member spread:
    a family above about 1 forms its own cluster even with no scenario of its own.
    """
    a = res.aligned
    orog = {r.model: r.orog for r in reads}
    fam = np.array([config.family(m.model) for m in a.members])
    hours = np.array([t.hour for t in a.times])
    night, day = np.isin(hours, NIGHT_UTC), np.isin(hours, DAY_UTC)
    t = a.fields["t2m"]
    member_orog = np.array(
        [np.nan if orog.get(m.model) is None else orog[m.model] for m in a.members]
    )
    raw = t
    if res.target is not None:
        raw = t + LAPSE * (res.target - member_orog)[:, None]
    speed = np.hypot(a.fields["u10"], a.fields["v10"])
    rain = np.nansum(a.fields["precip3h"], axis=1)
    means: dict[str, dict] = {}
    for f in dict.fromkeys(fam.tolist()):
        sel = fam == f
        means[f] = {
            "models": sorted({m.model for m, s in zip(a.members, sel, strict=True) if s}),
            "members": int(sel.sum()),
            "t2m": _nanmean(t[sel]),
            "t2m_raw": _nanmean(raw[sel]),
            "t2m_night": _nanmean(t[sel][:, night]) if night.any() else float("nan"),
            "t2m_day": _nanmean(t[sel][:, day]) if day.any() else float("nan"),
            "orog": _nanmean(member_orog[sel]),
            "rain": float(np.mean(rain[sel])),
            "wind": _nanmean(speed[sel]),
            "lcc": _nanmean(a.fields["lcc"][sel]),
            "tcc": _nanmean(a.fields["tcc"][sel]),
            "spread": _nanmean(_col_std(t[sel])) if sel.sum() > 1 else 0.0,
        }
    out = {}
    for f, row in means.items():
        others = [r for g, r in means.items() if g != f]
        offsets = {}
        for key, _, _ in OFFSET_VARS:
            ref = _nanmean(np.array([r[key] for r in others])) if others else float("nan")
            offsets[key] = row[key] - ref
        spread = _nanmean(np.array([r["spread"] for r in others])) if others else float("nan")
        offsets["z"] = offsets["t2m"] / max(spread, 0.1)
        out[f] = {**row, "offset": offsets}
    return out


def _print_family_offsets(fam: dict[str, dict]) -> None:
    print(
        "  family offsets from the other families (t2m degC, orog m, rain mm, wind m/s, clouds %):"
    )
    for f, row in fam.items():
        o = row["offset"]
        cells = "  ".join(f"{label} " + _fmt(fmt, o[key]) for key, label, fmt in OFFSET_VARS)
        print(
            f"    {f:<7} n={row['members']:<3} {cells}  z {o['z']:+5.1f}  "
            f"(spread {row['spread']:.2f})"
        )


class FamilyBias:
    """Family offsets gathered over the points: medians by kind of point.

    A model bias shows as an offset of the same sign at most points and hours
    (and in ``raw``, the model's own t2m, if the altitude correction is not the
    cause); a real disagreement on a situation (night inversion in valleys)
    shows in one kind of point or at night only.
    """

    def __init__(self) -> None:
        self.rows: list[tuple[Point, tuple[int, int], str, dict]] = []

    def add(self, point: Point, window: tuple[int, int], fam: dict[str, dict]) -> None:
        if len(fam) < 2:
            return
        for f, row in fam.items():
            self.rows.append((point, window, f, row["offset"]))

    def __str__(self) -> str:
        if not self.rows:
            return "- (needs at least two families at a point)"
        kinds = list(dict.fromkeys(p.kind for p, *_ in self.rows))
        families = list(dict.fromkeys(f for _, _, f, _ in self.rows))
        lines = [
            (
                "median offset [cases with the same sign as the median / cases]; "
                "z = t2m offset / spread of the others"
            )
        ]
        for kind in [*kinds, "all"] if len(kinds) > 1 else kinds:
            lines.append(f"{kind}:")
            for f in families:
                sel = [
                    o for p, _, g, o in self.rows if g == f and (kind == "all" or p.kind == kind)
                ]
                if not sel:
                    continue
                cells = []
                for key, label, fmt in (*OFFSET_VARS, ("z", "z", "{:+5.1f}")):
                    values = [o[key] for o in sel if not np.isnan(o[key])]
                    if not values:
                        cells.append(f"{label}     -")
                        continue
                    med = statistics.median(values)
                    same = sum(1 for v in values if np.sign(v) == np.sign(med))
                    cells.append(f"{label} {fmt.format(med)} [{same}/{len(values)}]")
                lines.append(f"  {f:<7} " + "  ".join(cells))
        return "\n".join(lines)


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
        self.alone = Counter()  # family -> clusters made of that family only
        self.alone_p: dict[str, list[float]] = {}

    def add(self, body: dict, config=None) -> None:
        self.counts.append(len(body["clusters"]))
        self.central.append(body["clusters"][0]["probability"])
        families = {m["model"]: m.get("family", m["model"]) for m in body["models"]}
        mixed = 0.0
        for c in body["clusters"]:
            self.seen += 1
            self.single += len(c["by_model"]) == 1 and len(body["models"]) > 1
            fams = {families[m] for m in c["by_model"]}
            if len(fams) > 1:
                mixed += c["probability"]
            elif len(set(families.values())) > 1:
                (f,) = fams
                self.alone[f] += 1
                self.alone_p.setdefault(f, []).append(c["probability"])
        self.mixed.append(mixed)
        d = body["distance"]
        if "precip3h" in d["dropped"]:
            kind = "dry"
        elif "precip3h" in d["variables"]:
            kind = "wet"
        else:
            kind = "no-rain"  # synoptic windows without rain in the distance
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
                for k in ("wet", "dry", "no-rain")
                if self.wet[k]
            )
            + f"single-model clusters {self.single}/{self.seen}"
            + (
                "; single-family clusters: "
                + ", ".join(
                    f"{f} {n} (p median {statistics.median(self.alone_p[f]):.2f})"
                    for f, n in self.alone.most_common()
                )
                if self.alone
                else ""
            )
        )


def _print_point(body: dict, point: Point, a: int, b: int, cfg) -> None:
    print(
        f"\n{point.name} ({point.kind}) {point.lat:.3f},{point.lon:.3f} window {a}:{b} h "
        f"[{_label(cfg)}]  {body['members']} members, "
        f"elevation {body['elevation']}, distance {body['distance']}"
    )
    for m in body["models"]:
        print(f"  model {m}")
    for m in body["excluded_models"]:
        print(f"  excluded {_run_label(m)}: {m['reason']}")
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
