"""Command line entry point: stage the latest published DWD ICON-D2 or ICON-D2-EPS run (v1 feed).

Usage (from ``src``):
  python -m ingest.icon_fetch plan             # read-only: latest published run and its cost
  python -m ingest.icon_fetch plan --model icon-d2-eps   # the ensemble (~7 GB a run)
  python -m ingest.icon_fetch fetch            # download it (no-op if already staged)
  python -m ingest.icon_fetch fetch --keep 2   # then keep only the 2 latest staged runs

Then convert with ``python -m ingest.icon_convert convert``.

No credentials. Exit status: 0 complete or nothing new (possibly an older run,
when the newest could not be staged: see the log), 1 incomplete or failed
download.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

import httpx

from ingest.dotenv import load_dotenv
from ingest.dwd_icon import MODELS, IconClient, IconError, estimate
from ingest.meteofrance_paquets import format_run, prune_runs
from ingest.meteofrance_wcs import RateLimiter

logger = logging.getLogger("ingest.icon_fetch")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # before argparse: defaults read RAW_DIR
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["plan", "fetch"])
    ap.add_argument("--model", default="icon-d2", choices=sorted(MODELS))
    ap.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("RAW_DIR", "data/raw")),
        help="staging root; the model name is appended (default: $RAW_DIR or data/raw)",
    )
    ap.add_argument("--keep", type=int, default=None, help="staged runs to keep after fetch")
    ap.add_argument("--candidates", type=int, default=None, help="recent runs to consider")
    ap.add_argument("--max-lead", type=int, default=None, help="last lead time in hours")
    ap.add_argument("--rate", type=float, default=None, help="requests per second, all workers")
    ap.add_argument("--workers", type=int, default=None, help="parallel downloads")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    model = MODELS[args.model]
    if args.max_lead is not None:
        model = replace(model, max_lead_hours=args.max_lead)
    if args.candidates is not None:
        model = replace(model, candidates=args.candidates)
    root = args.root / model.name
    try:
        with httpx.Client(follow_redirects=True) as http:
            client = IconClient(
                model,
                http,
                limiter=RateLimiter(args.rate) if args.rate else None,
                workers=args.workers,
            )
            if args.command == "plan":
                run = client.latest_published_run()
                if run is None:
                    print("no published run")
                    return 0
                print(f"{model.name} {format_run(run)}: {estimate(model)}")
                return 0
            report = client.fetch_latest(root)
    except IconError as exc:
        logger.error("%s", exc)
        return 1

    if report.run is None:
        return 0
    logger.info(
        "%s %s: %d files fetched (%.2f GB), %d skipped, %d failed, %d calls, %d throttled",
        model.name,
        format_run(report.run),
        report.fetched,
        report.bytes_fetched / 1e9,
        report.skipped,
        len(report.failed),
        report.http_calls,
        report.throttled,
    )
    if report.newer_failed:
        logger.warning(
            "%s: fell back to %s, newer run(s) %s could not be staged",
            model.name,
            format_run(report.run),
            ", ".join(format_run(r) for r in report.newer_failed),
        )
    if args.keep and report.ok:
        for run in prune_runs(root, args.keep):
            logger.info("pruned %s", format_run(run))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
