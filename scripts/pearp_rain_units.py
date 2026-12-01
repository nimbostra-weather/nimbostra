"""Decide whether PEARP crr/lsrr hold an amount accumulated since the run start or a rate.

Usage:
  python scripts/pearp_rain_units.py PEARP_06.grib PEARP_12.grib [--member 0] [--arpege SP1_000H012H.grib2]

Both PEARP files must come from the same run. For each file it prints, for crr,
lsrr, csfwe and lsfwe of one member, the GRIB statistical keys (type 1 =
accumulation, 0 = average; start/end of the time range) and min/mean/max.
Then it compares rain (crr + lsrr) at the two lead times:
- an amount accumulated since the run start never decreases from +6 h to +12 h
  at any point (except GRIB packing noise) and its domain mean grows;
- a rate (mean or instantaneous, per hour or per second) goes down at many
  points where the rain stops.
With ``--arpege`` (ARPEGE 0.1° SP1 file of the same run holding +6 h and +12 h),
the domain mean of ARPEGE ``tp`` (total precipitation since run start, kg m-2)
is printed next to the PEARP total crr + lsrr + csfwe + lsfwe.
"""

from __future__ import annotations

import argparse

import eccodes

PARTS = ("crr", "lsrr", "csfwe", "lsfwe")
STAT_KEYS = ("typeOfStatisticalProcessing", "startStep", "endStep", "stepRange", "units")


def get(gid, key):
    try:
        return eccodes.codes_get(gid, key)
    except eccodes.KeyValueNotFoundError:
        return None


def read(path, names, member=None):
    """{shortName: (keys, values)} for the wanted names (and member, if given)."""
    out = {}
    with open(path, "rb") as fh:
        while (gid := eccodes.codes_grib_new_from_file(fh)) is not None:
            try:
                name = get(gid, "shortName")
                if name not in names or name in out:
                    continue
                if member is not None and (get(gid, "perturbationNumber") or 0) != member:
                    continue
                keys = {k: get(gid, k) for k in STAT_KEYS}
                out[name] = (keys, eccodes.codes_get_values(gid))
            finally:
                eccodes.codes_release(gid)
    return out


def show(label, fields):
    print(label)
    for name, (keys, v) in fields.items():
        stat = ", ".join(f"{k}={keys[k]}" for k in STAT_KEYS)
        print(f"  {name:<6} {stat}  min={v.min():.4g} mean={v.mean():.4g} max={v.max():.4g}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("early", help="PEARP file at the earlier lead time (e.g. +6 h)")
    ap.add_argument("late", help="PEARP file at the later lead time of the same run (e.g. +12 h)")
    ap.add_argument("--member", type=int, default=0)
    ap.add_argument("--arpege", help="ARPEGE SP1 file of the same run with both lead times")
    args = ap.parse_args()

    early = read(args.early, PARTS, args.member)
    late = read(args.late, PARTS, args.member)
    show(f"{args.early} (member {args.member})", early)
    show(f"{args.late} (member {args.member})", late)
    missing = [n for n in PARTS if n not in early or n not in late]
    if missing:
        print(f"missing fields: {missing}")
        return 1

    r6 = early["crr"][1] + early["lsrr"][1]
    r12 = late["crr"][1] + late["lsrr"][1]
    down = r12 < r6 - 0.05  # GRIB packing noise is far below 0.05
    wet = r6 > 0.5
    print("\nrain = crr + lsrr")
    print(
        f"  domain mean: {r6.mean():.4g} -> {r12.mean():.4g} (ratio {r12.mean() / r6.mean():.3g})"
    )
    print(f"  points where it decreases: {down.sum()} of {down.size} ({100 * down.mean():.2f} %)")
    print(f"  among points > 0.5 at the earlier time: {100 * down[wet].mean():.2f} % decrease")
    if down.mean() < 0.001:
        print("VERDICT: never decreases -> amount accumulated since the run start (mm)")
    else:
        print("VERDICT: decreases at many points -> NOT a cumulative amount (rate or per-step)")
    print("  (cumulative: ratio of means ~2 from +6 h to +12 h; a mean rate since run start: ~1)")

    if args.arpege:
        tp = {}
        with open(args.arpege, "rb") as fh:
            while (gid := eccodes.codes_grib_new_from_file(fh)) is not None:
                try:
                    if get(gid, "shortName") == "tp":
                        tp[int(get(gid, "endStep"))] = eccodes.codes_get_values(gid)
                finally:
                    eccodes.codes_release(gid)
        e6, e12 = (int(early["crr"][0]["endStep"]), int(late["crr"][0]["endStep"]))
        p6 = sum(early[n][1] for n in PARTS)
        p12 = sum(late[n][1] for n in PARTS)
        print("\nARPEGE tp vs PEARP crr+lsrr+csfwe+lsfwe (domain means, same grid)")
        for h, p in ((e6, p6), (e12, p12)):
            a = tp.get(h)
            arp = f"{a.mean():.4g} (max {a.max():.4g})" if a is not None else "absent"
            print(f"  +{h} h: ARPEGE {arp}   PEARP {p.mean():.4g} (max {p.max():.4g})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
