"""Run the site locally with auto-reload (web/developpement.md).

    python -m web.dev            # demo data (web/demo-data), works offline
    python -m web.dev --real     # real data: DATA_DIR and NIMBOSTRA_MODELS of .env
    python -m web.dev --no-reload --port 8002

From the repository root. ``src`` is put on the path here, for this process
and for the reloaded one, so no ``PYTHONPATH`` is needed. In demo mode the
demo data is (re)built first when it is missing or older than today's 00 UTC
run (a few seconds); ``--rebuild`` forces it.

The server restarts when a ``.py`` file of ``web/`` or ``src/`` changes.
Templates, CSS and JavaScript need no restart: reload the page.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _setup_path() -> None:
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    # The reloaded server is a new process: it reads PYTHONPATH.
    parts = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if str(SRC) not in parts:
        os.environ["PYTHONPATH"] = os.pathsep.join([str(SRC), str(ROOT), *parts])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Nimbostra site, locally.")
    parser.add_argument("--real", action="store_true", help="real data (.env) instead of the demo")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the demo data first")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-reload", action="store_true", help="one process (for breakpoints)")
    args = parser.parse_args(argv)

    os.chdir(ROOT)  # .env is looked for from the current directory
    _setup_path()
    if not args.real:
        from web import demo

        if args.rebuild or demo.is_stale():
            print("Données de démo : construction…", flush=True)
            demo.build()
        # Set before the app reads .env: load_dotenv never overrides them.
        os.environ["DATA_DIR"] = str(demo.DEMO_DIR)
        os.environ["NIMBOSTRA_MODELS"] = demo.SERVED
        # The demo run is today's 00 UTC: /v1/health must not call it late.
        os.environ["ALERT_MAX_AGE_HOURS"] = "48"
        print(f"Données de démo : {demo.DEMO_DIR}", flush=True)
    else:
        print("Vraies données : DATA_DIR et NIMBOSTRA_MODELS du .env", flush=True)

    import uvicorn

    print(f"Site : http://{args.host}:{args.port}/prevision/chambery/73000", flush=True)
    uvicorn.run(
        "web.app:app",
        host=args.host,
        port=args.port,
        reload=not args.no_reload,
        reload_dirs=[str(ROOT / "web"), str(SRC)],
        reload_excludes=["demo-data/*", "tests/*"],
    )


if __name__ == "__main__":
    main()
