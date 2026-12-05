"""Command line entry point: convert the latest staged ICON-D2 or ICON-D2-EPS run into Zarr.

Usage (from ``src``):
  python -m ingest.icon_convert inventory        # GRIB keys and units of the latest staged run
  python -m ingest.icon_convert convert          # latest staged run without a store
  python -m ingest.icon_convert convert --keep 2 # then keep only the 2 latest stores
  python -m ingest.icon_convert convert --model icon-d2-eps --keep 2

Exit status: 0 converted or nothing new, 1 failure.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from ingest.dotenv import load_dotenv
from ingest.icon_zarr import PROFILES, convert_run, read_field
from ingest.meteofrance_paquets import RunStage, format_run, staged_runs
from ingest.mf_paquets_zarr import next_run_to_convert, prune_stores, write_latest

logger = logging.getLogger("ingest.icon_convert")


def inventory(raw_root: Path) -> int:
    runs = staged_runs(raw_root)
    if not runs:
        print("no complete staged run")
        return 0
    stage = RunStage(raw_root, runs[-1])
    manifest = stage.read_manifest()
    print(f"run {manifest['run']}")
    for param, labels in manifest["packages"].items():
        # Accumulations and maxima start at +1 h: show the second file when there is one.
        label = labels[1] if len(labels) > 1 else labels[0]
        f = read_field(stage.path / param / f"{label}.grib2")
        m = f.meta
        print(
            f"  {param:<10} {label}  {m.short_name:<10} {m.type_of_level}:{m.level} "
            f"{m.step_type:<8} {m.units:<12} cells {f.values.size} uuid {f.uuid}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # before argparse: defaults read RAW_DIR / DATA_DIR
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["inventory", "convert"])
    ap.add_argument("--model", default="icon-d2", choices=sorted(PROFILES))
    ap.add_argument("--raw", type=Path, default=Path(os.environ.get("RAW_DIR", "data/raw")))
    ap.add_argument("--out", type=Path, default=Path(os.environ.get("DATA_DIR", "data/zarr")))
    ap.add_argument("--keep", type=int, default=None, help="Zarr stores to keep after convert")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    raw_root = args.raw / args.model
    out_root = args.out / args.model
    if args.command == "inventory":
        return inventory(raw_root)

    run = next_run_to_convert(raw_root, out_root)
    if run is None:
        logger.info("nothing new to convert")
        return 0
    try:
        report = convert_run(raw_root, run, out_root, profile=PROFILES[args.model])
    except (ValueError, OSError) as exc:
        logger.error("%s: %s", format_run(run), exc)
        return 1
    write_latest(out_root, run)
    logger.info(
        "%s: %d fields, %d variables, %d lead times, %d cells -> %s",
        format_run(run),
        report.fields,
        len(report.variables),
        len(report.steps),
        report.cells,
        report.path,
    )
    for name, hours in report.missing.items():
        logger.warning("%s: no data at +%s h", name, ",".join(map(str, hours)))
    if args.keep:
        for old in prune_stores(out_root, args.keep):
            logger.info("pruned %s", format_run(old))
    return 0


if __name__ == "__main__":
    sys.exit(main())
