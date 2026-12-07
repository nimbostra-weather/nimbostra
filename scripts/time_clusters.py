"""Time /v1/clusters/point on the server's real stores, in process (no HTTP).

    python scripts/time_clusters.py --lat 45.9 --lon 6.12 --repeat 5
    python scripts/time_clusters.py --lat 45.9 --lon 6.12 --profile   # top functions

Prints the median of each ``timing`` step, with the direct chunk reads and
then with ``NIMBOSTRA_ZARR_READ=1`` (everything through zarr), and the time of
the reads per model. Reads only the published Zarr stores (DATA_DIR of .env).
"""

import argparse
import cProfile
import os
import pstats
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient

from api.app import create_app
from clusters.engine import _request
from point.reader import read_many


def median_timing(client, params, repeat):
    runs = []
    for k in range(repeat + 1):
        # Move the point a little: no reuse of the same chunks between calls.
        p = params | {"lat": round(params["lat"] + 0.003 * k, 4)}
        r = client.get("/v1/clusters/point", params=p)
        r.raise_for_status()
        if k:  # the first call opens the runs
            runs.append(r.json()["timing"])
    return {key: round(statistics.median(t[key] for t in runs), 1) for key in runs[0]}


def per_model(settings, lat, lon):
    out = {}
    for name in settings.models:
        store = settings.store(name)
        try:
            reqs = [_request(store, lat, lon)]
            try:
                reqs.append(_request(store, lat, lon, reqs[0].run))
            except (LookupError, ValueError):
                pass
        except (LookupError, ValueError):
            continue
        read_many(reqs)
        t = time.perf_counter()
        read_many(reqs)
        out[name] = round((time.perf_counter() - t) * 1000, 1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lat", type=float, default=45.9)
    ap.add_argument("--lon", type=float, default=6.12)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--profile", action="store_true")
    args = ap.parse_args()
    app = create_app()
    client = TestClient(app)
    params = {"lat": args.lat, "lon": args.lon, "tz": "Europe/Paris"}
    if args.profile:
        client.get("/v1/clusters/point", params=params)
        pr = cProfile.Profile()
        pr.enable()
        client.get("/v1/clusters/point", params=params | {"lat": args.lat + 0.01})
        pr.disable()
        pstats.Stats(pr).sort_stats("tottime").print_stats(25)
        return
    print("lecture directe :", median_timing(client, params, args.repeat))
    print("par modèle (2 runs, ms) :", per_model(app.state.settings, args.lat, args.lon))
    os.environ["NIMBOSTRA_ZARR_READ"] = "1"
    print("tout par zarr   :", median_timing(client, params, args.repeat))


if __name__ == "__main__":
    main()
