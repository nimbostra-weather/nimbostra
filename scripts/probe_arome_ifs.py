"""Probe the Météo-France AROME-IFS 0.025° products before writing the ingestion.

AROME-IFS is AROME initialised from and coupled to ECMWF IFS (instead of ARPEGE),
published since 2026 at 0.025° through:
- the API Paquets "PaquetAROMEIFS" (data.gouv dataservice "API Paquet AROME IFS",
  100 req/min); paths from the portal swagger (2026-12-05): base
  ``https://public-api.meteofrance.fr/previnum/DPPaquetAROMEIFS/v1``, model
  ``AROMEIFS``, catalogue ``/models/AROMEIFS/grids[/{grid}/packages[/{package}]]``,
  download ``.../packages/{package}/productAROIFS?referencetime=..&time=..&format=grib2``;
- the WCS of the AROME API, coverage service ``MF-NWP-HIGHRES-AROMEIFS-0025-FRANCE-WCS``
  (from meteole 0.2.8, ``AromeIFSForecast``).

What it prints (and saves under ``--out``):
1. the grids and package names listed by the catalogue (raw JSON saved);
2. the runs listed (reference times, insert times when given);
3. for the latest run, the files listed per package (SP1..SP3, IP1..IP5, HP1..HP3);
4. with ``--download``: the first SP1, SP2 and SP3 files (capped at ``--max-mb``)
   and a GRIB inventory (variables, levels, steps, units, grid);
5. with ``--wcs``: one WCS GetCapabilities call, indicators and runs found.

About 20 calls without ``--download``, well under the 100 req/min quota. It asks
for ONE token with ``METEOFRANCE_APPLICATION_ID``: this invalidates the token
held by the AROME/ARPEGE/AROME-PE timers, which renew theirs on the next 401.
Run it outside an AROME-PE fetch if possible.

Usage, from the repository root (``.env`` with METEOFRANCE_APPLICATION_ID):
  PYTHONPATH=src python scripts/probe_arome_ifs.py
  PYTHONPATH=src python scripts/probe_arome_ifs.py --download --wcs
  PYTHONPATH=src python scripts/probe_arome_ifs.py --run 2026-12-05T06:00:00Z --packages SP1
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ingest.dotenv import load_dotenv
from ingest.meteofrance_wcs import ApplicationTokenAuth, WcsAuthError

PREVINUM = "https://public-api.meteofrance.fr/previnum"
GRID = "0.025"  # the swagger types it as a number; try "0.025" first
API = f"{PREVINUM}/DPPaquetAROMEIFS/v1/models/AROMEIFS"
PRODUCT = "productAROIFS"
PACKAGES = ["SP1", "SP2", "SP3", "IP1", "IP2", "IP3", "IP4", "IP5", "HP1", "HP2", "HP3"]
WCS_URL = (
    "https://public-api.meteofrance.fr/public/arome/1.0/wcs/"
    "MF-NWP-HIGHRES-AROMEIFS-0025-FRANCE-WCS/GetCapabilities"
)
MIN_INTERVAL = 0.8  # seconds between calls (75 req/min at most)


class Probe:
    def __init__(self, http: httpx.Client, auth: ApplicationTokenAuth, out: Path) -> None:
        self.http = http
        self.auth = auth
        self.out = out
        self.calls = 0
        self._last = 0.0

    def get(
        self,
        url: str,
        params: dict | None = None,
        accept: str = "application/json",
        stream_to: Path | None = None,
        max_bytes: int | None = None,
    ) -> httpx.Response:
        """GET with pacing, one token refresh on 401 and waits on 429."""
        refreshed = False
        for _ in range(6):
            wait = MIN_INTERVAL - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            headers = {"accept": accept, **self.auth.headers()}
            self.calls += 1
            if stream_to is None:
                resp = self.http.get(url, params=params, headers=headers, timeout=60.0)
            else:
                resp = self._stream(url, params, headers, stream_to, max_bytes)
            if resp.status_code == 401 and not refreshed:
                print(f"    401, renewing the token once: {resp.text[:120]!r}")
                self.auth.refresh(headers)
                refreshed = True
                continue
            if resp.status_code == 429:
                pause = 61 - datetime.now(UTC).second
                print(f"    429, waiting {pause}s: {resp.text[:160]!r}")
                time.sleep(pause)
                continue
            return resp
        return resp

    def _stream(self, url, params, headers, path: Path, max_bytes):
        with self.http.stream(
            "GET", url, params=params, headers=headers, timeout=httpx.Timeout(30.0, read=180.0)
        ) as resp:
            if resp.status_code not in (200, 206):
                resp.read()
                return resp
            size = 0
            with open(path, "wb") as fh:
                for chunk in resp.iter_bytes(1 << 20):
                    fh.write(chunk)
                    size += len(chunk)
                    if max_bytes and size >= max_bytes:
                        print(f"    stopped at {size / 1e6:.0f} MB (--max-mb)")
                        break
            print(
                f"    Content-Length={resp.headers.get('content-length')} "
                f"Content-Disposition={resp.headers.get('content-disposition')}"
            )
            return resp

    def save(self, name: str, text: str) -> None:
        (self.out / name).write_text(text, encoding="utf-8")


def show(resp: httpx.Response, n: int = 300) -> str:
    return f"HTTP {resp.status_code} {resp.headers.get('content-type', '')} {resp.text[:n]!r}"


def find_base(p: Probe) -> str | None:
    """Print the catalogue tree; return the base URL of the first grid that answers."""
    print("== 1. Paquets catalogue")
    for url, name in ((API, "model"), (f"{API}/grids", "grids")):
        r = p.get(url)
        print(f"  GET {url}\n    {show(r, 600)}")
        if r.status_code == 200:
            p.save(f"{name}.json", r.text)
    for grid in (GRID, "0.03", "0025"):
        base = f"{API}/grids/{grid}"
        r = p.get(f"{base}/packages")
        print(f"  GET {base}/packages\n    {show(r, 600)}")
        if r.status_code == 200:
            p.save("packages.json", r.text)
            names = sorted(set(re.findall(r"packages/([A-Za-z0-9]+)", r.text)))
            if names:
                print(f"  packages listed: {' '.join(names)}")
                PACKAGES[:] = names
            return base
    return None


def entries(payload) -> list[dict]:
    """Catalogue items, whatever the wrapper key."""
    if isinstance(payload, list):
        return [e for e in payload if isinstance(e, dict)]
    if isinstance(payload, dict):
        for value in payload.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
    return []


def list_runs(p: Probe, base: str) -> str | None:
    print("\n== 2. Runs listed by SP1")
    r = p.get(f"{base}/packages/SP1")
    payload = r.json()
    items = entries(payload)
    print(f"  top-level keys: {list(payload) if isinstance(payload, dict) else type(payload)}")
    if items:
        print(f"  first item keys: {sorted(items[0])}")
    refs = []
    for e in items:
        ref = e.get("reference_time") or e.get("referencetime")
        if ref is None:
            m = re.search(r"referencetime=([^&\"]+)", json.dumps(e))
            ref = m.group(1) if m else None
        if ref:
            refs.append(ref)
        print(f"  {json.dumps(e)[:220]}")
    refs = sorted(set(refs))
    hours = Counter(ref[11:13] for ref in refs)
    print(f"  {len(refs)} runs, hours of day: {dict(sorted(hours.items()))}")
    return refs[-1] if refs else None


def list_files(p: Probe, base: str, run: str) -> dict[str, list[str]]:
    print(f"\n== 3. Files per package, run {run}")
    found: dict[str, list[str]] = {}
    for pkg in PACKAGES:
        r = p.get(f"{base}/packages/{pkg}", params={"referencetime": run})
        if r.status_code != 200:
            print(f"  {pkg}: {show(r, 120)}")
            continue
        p.save(f"files_{pkg}.json", r.text)
        times = sorted(set(re.findall(r"[?&]time=([0-9H]+)", r.text)), key=_lead)
        found[pkg] = times
        print(f"  {pkg}: {len(times)} files: {' '.join(times)}")
        m = re.search(r'"insert_time"\s*:\s*"([^"]+)"', r.text)
        if m:
            print(f"      first insert_time {m.group(1)}")
    return found


def _lead(label: str) -> int:
    m = re.match(r"(\d+)H", label)
    return int(m.group(1)) if m else 0


def download(p: Probe, base: str, run: str, files: dict[str, list[str]], max_mb: int) -> None:
    print("\n== 4. Download and inventory")
    for pkg in ("SP1", "SP2", "SP3"):
        if not files.get(pkg):
            continue
        label = files[pkg][0]
        path = p.out / f"{pkg}_{label}.grib2"
        url = f"{base}/packages/{pkg}/{PRODUCT}"
        params = {"referencetime": run, "time": label, "format": "grib2"}
        print(f"  GET {url} {params}")
        r = p.get(
            url,
            params=params,
            accept="application/octet-stream",
            stream_to=path,
            max_bytes=max_mb * 1_000_000,
        )
        if r.status_code in (200, 206):
            print(f"    saved {path} ({path.stat().st_size / 1e6:.1f} MB)")
            inventory(path)
        else:
            print(f"    {show(r, 200)}")


def inventory(path: Path) -> None:
    try:
        import eccodes
    except ImportError:
        print("    eccodes not installed: no inventory (pip install eccodes)")
        return
    groups: dict[tuple, list[str]] = defaultdict(list)
    grid = None
    count = 0
    with open(path, "rb") as fh:
        while True:
            try:
                gid = eccodes.codes_grib_new_from_file(fh)
            except Exception as exc:  # truncated last message (--max-mb)
                print(f"    stopped reading: {type(exc).__name__}")
                break
            if gid is None:
                break
            count += 1

            def g(key, gid=gid):
                try:
                    return str(eccodes.codes_get(gid, key))
                except Exception:
                    return "?"

            key = (
                g("shortName"),
                g("name"),
                g("typeOfLevel"),
                g("level"),
                g("stepType"),
                g("units"),
                g("discipline"),
                g("parameterCategory"),
                g("parameterNumber"),
            )
            groups[key].append(g("stepRange"))
            if grid is None:
                grid = {
                    k: g(k)
                    for k in (
                        "gridType",
                        "Ni",
                        "Nj",
                        "latitudeOfFirstGridPointInDegrees",
                        "longitudeOfFirstGridPointInDegrees",
                        "latitudeOfLastGridPointInDegrees",
                        "longitudeOfLastGridPointInDegrees",
                        "iDirectionIncrementInDegrees",
                        "dataDate",
                        "dataTime",
                        "centre",
                        "generatingProcessIdentifier",
                    )
                }
            eccodes.codes_release(gid)
    print(f"    {count} messages; grid {grid}")
    for key, steps in sorted(groups.items()):
        short, name, tol, lev, stype, units, d, c, n = key
        print(
            f"    {short:10} {tol}:{lev:6} {stype:6} [{units}] ({d}/{c}/{n}) {name} "
            f"steps {steps[0]}..{steps[-1]} ({len(steps)})"
        )


def wcs(p: Probe) -> None:
    print("\n== 5. WCS GetCapabilities (1 call)")
    r = p.get(
        WCS_URL,
        params={"service": "WCS", "version": "2.0.1", "language": "eng"},
        accept="application/xml",
    )
    print(f"  {show(r, 200)}")
    if r.status_code != 200:
        return
    p.save("wcs_capabilities.xml", r.text)
    ids = [
        el.text
        for el in ET.fromstring(r.content).iter()
        if el.tag.endswith("CoverageId") and el.text
    ]
    indicators = Counter(i.split("___")[0] for i in ids)
    runs = Counter(i.split("___")[1][:20] for i in ids if "___" in i)
    print(f"  {len(ids)} coverage ids, {len(indicators)} indicators, runs: {sorted(runs)}")
    for name in sorted(indicators):
        flag = "  <== cloud" if "CLOUD" in name else ""
        print(f"    {name}{flag}")


def main() -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path("data/probe-arome-ifs"))
    ap.add_argument("--download", action="store_true", help="fetch the first SP1/SP2/SP3 files")
    ap.add_argument("--max-mb", type=int, default=300, help="cap per downloaded file")
    ap.add_argument("--wcs", action="store_true", help="also call WCS GetCapabilities once")
    ap.add_argument("--run", help="run to list (default: the latest), e.g. 2026-12-05T06:00:00Z")
    ap.add_argument("--packages", help="comma-separated packages to list (default: all)")
    args = ap.parse_args()
    app_id = os.environ.get("METEOFRANCE_APPLICATION_ID")
    if not app_id:
        print("METEOFRANCE_APPLICATION_ID is not set (.env)")
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True) as http:
        p = Probe(http, ApplicationTokenAuth(app_id, http), args.out)
        try:
            base = find_base(p)
            if base is None:
                print(
                    "\nNo grid answered 200 (401/403: is the application subscribed to "
                    "'PaquetAROMEIFS' on portail-api.meteofrance.fr?)"
                )
            else:
                print(f"\n  ==> base {base}")
                run = list_runs(p, base)
                run = args.run or run
                if args.packages:
                    PACKAGES[:] = args.packages.split(",")
                if run:
                    files = list_files(p, base, run)
                    if args.download:
                        download(p, base, run, files, args.max_mb)
            if args.wcs:
                wcs(p)
        except WcsAuthError as exc:
            print(f"token error: {exc}")
            return 2
    print(f"\n{p.calls} calls; responses saved in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
