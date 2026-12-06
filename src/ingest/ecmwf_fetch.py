"""Command line entry point: stage the latest published ECMWF open data run (IFS).

Usage (from ``src``):
  python -m ingest.ecmwf_fetch plan             # read-only: latest published run and its cost
  python -m ingest.ecmwf_fetch fetch            # download it (no-op if already staged)
  python -m ingest.ecmwf_fetch fetch --keep 2   # then keep only the 2 latest staged runs

Then convert with ``python -m ingest.mf_paquets_convert convert --model ifs``:
the staging layout is the API Paquets one.

No credentials. ``ECMWF_SOURCES`` (or ``--sources``) orders the mirrors,
default ``ecmwf,google,aws``. Exit status: 0 complete or nothing new
(possibly an older run, when the newest could not be staged: see the log), 1
incomplete or failed download, 2 configuration.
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
from ingest.ecmwf_opendata import (
    MODELS,
    SOURCES,
    OpenDataClient,
    OpenDataError,
    env_sources,
    estimate,
)
from ingest.meteofrance_paquets import format_run, prune_runs
from ingest.meteofrance_wcs import RateLimiter

logger = logging.getLogger("ingest.ecmwf_fetch")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # before argparse: defaults read RAW_DIR / ECMWF_SOURCES
    return run_cli(
        argv,
        description=__doc__.splitlines()[0],
        models=MODELS,
        default_model="ifs",
        client_cls=OpenDataClient,
        sources=env_sources(),
        known_sources=sorted(SOURCES),
        log=logger,
    )


def run_cli(
    argv: list[str] | None,
    *,
    description: str,
    models: dict,
    default_model: str,
    client_cls: type[OpenDataClient],
    sources: tuple[str, ...],
    known_sources: list[str],
    log: logging.Logger,
) -> int:
    """``plan`` / ``fetch`` for any open data client (ECMWF, NOAA)."""
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("command", choices=["plan", "fetch"])
    ap.add_argument("--model", default=default_model, choices=sorted(models))
    ap.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("RAW_DIR", "data/raw")),
        help="staging root; the model name is appended (default: $RAW_DIR or data/raw)",
    )
    ap.add_argument("--keep", type=int, default=None, help="staged runs to keep after fetch")
    ap.add_argument("--candidates", type=int, default=4, help="recent runs to consider")
    ap.add_argument(
        "--sources",
        default=",".join(sources),
        help=f"mirrors in order, names among {known_sources} or URLs (default: {','.join(sources)})",
    )
    ap.add_argument("--max-lead", type=int, default=None, help="last lead time in hours")
    ap.add_argument("--rate", type=float, default=None, help="requests per second, all workers")
    ap.add_argument("--workers", type=int, default=None, help="parallel range requests")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    model = models[args.model]
    if args.max_lead is not None:
        model = replace(model, max_lead_hours=args.max_lead)
    chosen = [s.strip() for s in args.sources.split(",") if s.strip()]
    root = args.root / model.name
    try:
        with httpx.Client(follow_redirects=True) as http:
            client = client_cls(
                model,
                http,
                sources=chosen,
                limiter=RateLimiter(args.rate) if args.rate else None,
                workers=args.workers,
            )
            if args.command == "plan":
                run = client.latest_published_run(max_candidates=args.candidates)
                if run is None:
                    print("no published run")
                    return 0
                print(f"{model.name} {format_run(run)}: {estimate(model, run)}")
                print(f"sources: {', '.join(client.sources)}")
                return 0
            report = client.fetch_latest(root, max_candidates=args.candidates)
    except ValueError as exc:
        log.error("%s", exc)
        return 2
    except OpenDataError as exc:
        log.error("%s", exc)
        return 1

    if report.run is None:
        return 0
    log.info(
        "%s %s: %d lead times fetched (%d messages, %.2f GB), %d skipped, %d failed, "
        "%d calls, %d throttled",
        model.name,
        format_run(report.run),
        report.fetched,
        report.messages,
        report.bytes_fetched / 1e9,
        report.skipped,
        len(report.failed),
        report.http_calls,
        report.throttled,
    )
    if report.newer_failed:
        # Exit 0 so that the conversion of the fallback run still happens; the
        # freshness alert (health) reports a run that stays too old.
        log.warning(
            "%s: fell back to %s, newer run(s) %s could not be staged",
            model.name,
            format_run(report.run),
            ", ".join(format_run(r) for r in report.newer_failed),
        )
    for name, steps in report.lacking.items():
        log.warning(
            "%s %s: %s absent from the source at %d lead time(s) (+%d..+%d h), missing from the store there",
            model.name,
            format_run(report.run),
            name,
            len(steps),
            steps[0],
            steps[-1],
        )
    if args.keep and report.ok:
        for run in prune_runs(root, args.keep):
            log.info("pruned %s", format_run(run))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
