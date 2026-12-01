"""Command line entry point: stage the latest PEARP (ARPEGE ensemble) run by partial download.

Usage (from ``src``):
  python -m ingest.pearp_fetch plan                 # read-only: runs in the bucket
  python -m ingest.pearp_fetch fetch --keep 2       # stage the newest 00z/12z run
  python -m ingest.pearp_fetch calibrate FILE --lead 6   # check field codes on a local file

No credentials: the bucket is public. Staging root: ``$RAW_DIR/pearp``.
``calibrate`` reads a whole lead-time file downloaded by hand with eccodes and
with the header reader used for the partial download, and shows which messages
the wanted-field table selects.
Exit status: 0 complete or nothing new, 1 incomplete or failed download.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import httpx

from ingest.dotenv import load_dotenv
from ingest.grib2_header import iter_headers
from ingest.meteofrance_paquets import format_run, prune_runs
from ingest.pearp import (
    LEAD_TIMES,
    MEMBERS,
    PEARP_FIELDS,
    PearpClient,
    PearpError,
    base_signature,
    expected_fields,
    match_field,
    previous_lead,
)

logger = logging.getLogger("ingest.pearp_fetch")


def calibrate(path: Path, lead: int) -> int:
    """Print, per distinct product of a local file, eccodes keys, header signature and match."""
    import eccodes  # local import: heavy native dependency

    prev = previous_lead(lead) if lead in LEAD_TIMES else max(lead - 1, 0)
    rows: dict[str, dict] = {}
    selected: dict[str, set[int]] = {}
    with open(path, "rb") as fh:
        for h in iter_headers(path):
            gid = eccodes.codes_grib_new_from_file(fh)
            if gid is None:
                print("eccodes found fewer messages than the header reader")
                return 1
            try:
                keys = []
                for k in ("shortName", "typeOfLevel", "level", "stepRange"):
                    try:
                        keys.append(str(eccodes.codes_get(gid, k)))
                    except Exception:  # noqa: BLE001 - eccodes raises many key-not-found variants
                        keys.append("?")
                try:
                    number = int(eccodes.codes_get(gid, "perturbationNumber"))
                except Exception:  # noqa: BLE001 - deterministic template: no member key
                    number = 0
            finally:
                eccodes.codes_release(gid)
            if (h.member or 0) != number:
                print(f"@{h.offset}: member {h.member} by header, {number} by eccodes")
                return 1
            f = match_field(h, lead, prev)
            label = "/".join(keys)
            row = rows.setdefault(
                label,
                {
                    "sig": base_signature(h),
                    "stat": h.stat,
                    "range": f"{h.start_hours:g}-{h.end_hours:g}",
                    "field": f.name if f else "-",
                    "count": 0,
                },
            )
            row["count"] += 1
            if f:
                selected.setdefault(f.name, set()).add(h.member or 0)
    for label, r in sorted(rows.items()):
        stat = "" if r["stat"] is None else f" stat={r['stat']} {r['range']}h"
        print(f"  {label:<50} {r['sig']:<18}{stat:<16} x{r['count']:<3} -> {r['field']}")
    wanted = expected_fields(lead)
    missing = sorted(n for n in wanted if len(selected.get(n, ())) != MEMBERS)
    extra = sorted(n for n, members in selected.items() if len(members) != MEMBERS)
    print(
        f"selected: {sum(len(m) for m in selected.values())} messages for "
        f"{len(selected)}/{len(wanted)} fields"
    )
    if missing or extra:
        print(f"MISSING or incomplete: {sorted(set(missing) | set(extra))}")
        return 1
    print("all wanted fields found for every member")
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["plan", "fetch", "calibrate"])
    ap.add_argument("file", nargs="?", type=Path, help="local GRIB file (calibrate)")
    ap.add_argument("--lead", type=int, default=6, help="lead time of FILE in hours (calibrate)")
    ap.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("RAW_DIR", "data/raw")) / "pearp",
        help="staging root (default: $RAW_DIR/pearp)",
    )
    ap.add_argument("--keep", type=int, default=None, help="staged runs to keep after fetch")
    ap.add_argument("--workers", type=int, default=12, help="files walked in parallel")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # ~340 000 range requests per run: one INFO line each would flood the journal.
    # Progress is logged by the client every minute instead (and per file).
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.command == "calibrate":
        if args.file is None:
            ap.error("calibrate needs a local GRIB file")
        return calibrate(args.file, args.lead)

    with httpx.Client(follow_redirects=True) as http:
        client = PearpClient(http, workers=args.workers)
        try:
            if args.command == "plan":
                for run in client.list_runs():
                    state = "complete" if client.is_published(run) else "incomplete"
                    print(f"{format_run(run)} {state}")
                print(
                    f"{len(LEAD_TIMES)} lead times, {len(PEARP_FIELDS)} fields x {MEMBERS} members"
                )
                return 0
            report = client.fetch_latest(args.root)
        except PearpError as exc:
            logger.error("%s", exc)
            return 1
    if report.run is None:
        logger.info("pearp: no new run to stage")
        return 0
    logger.info(
        "pearp %s: %d files (%.1f GB), %d skipped, %d failed, %d requests, %d throttled",
        format_run(report.run),
        len(report.files),
        report.bytes_fetched / 1e9,
        report.skipped,
        len(report.failed),
        report.http_calls,
        report.throttled,
    )
    for lead, why in sorted(report.failed):
        logger.error("+%dh: %s", lead, why)
    if args.keep and report.ok:
        for run in prune_runs(args.root, args.keep):
            logger.info("pruned %s", format_run(run))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
