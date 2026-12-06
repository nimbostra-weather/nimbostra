"""Command line entry point: stage the latest published NOAA open data run (GFS).

Usage (from ``src``):
  python -m ingest.noaa_fetch plan             # read-only: latest published run and its cost
  python -m ingest.noaa_fetch fetch            # download it (no-op if already staged)
  python -m ingest.noaa_fetch fetch --keep 2   # then keep only the 2 latest staged runs

Then convert with ``python -m ingest.mf_paquets_convert convert --model gfs``:
the staging layout is the API Paquets one.

No credentials. ``NOAA_SOURCES`` (or ``--sources``) orders the mirrors,
default ``aws,google``. Exit status: 0 complete or nothing new (possibly an
older run, when the newest could not be staged: see the log), 1 incomplete or
failed download, 2 configuration.
"""

from __future__ import annotations

import logging
import sys

from ingest.dotenv import load_dotenv
from ingest.ecmwf_fetch import run_cli
from ingest.noaa_opendata import GFS_SOURCES, MODELS, NoaaClient, env_sources

logger = logging.getLogger("ingest.noaa_fetch")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # before argparse: defaults read RAW_DIR / NOAA_SOURCES
    return run_cli(
        argv,
        description=__doc__.splitlines()[0],
        models=MODELS,
        default_model="gfs",
        client_cls=NoaaClient,
        sources=env_sources(),
        known_sources=sorted(GFS_SOURCES),
        log=logger,
    )


if __name__ == "__main__":
    sys.exit(main())
