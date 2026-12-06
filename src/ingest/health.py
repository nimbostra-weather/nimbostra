"""Freshness check of the published runs, disk space check, and alerts.

``python -m ingest.health`` exits 1 when the latest published run of a model in
``NIMBOSTRA_MODELS`` (default ``arome,arpege``) is older than
``ALERT_MAX_AGE_HOURS`` (default 12 h: runs every 3 to 6 h, plus the publication
delay), or when the volume holding ``DATA_DIR`` is used at
``DISK_WARN_PERCENT`` (default 80) or more; ``DISK_CRIT_PERCENT`` (default 90)
marks the critical level. With ``--notify`` it sends one alert listing every
problem.
A model published later than that keeps a higher floor (IFS 0.1°: about 9.5 h
after the run, every 6 h, so up to ~16 h old just before the next one);
AROME-PE (2 runs a day, slow download) has a 26 h floor.
``ALERT_MAX_AGE_HOURS_<MODEL>`` (e.g. ``ALERT_MAX_AGE_HOURS_IFS``,
``ALERT_MAX_AGE_HOURS_AROME_PE``) overrides both.
``python -m ingest.health alert "<text>"`` only sends an alert (used by the
systemd ``OnFailure=`` unit).

Alerts are a plain-text POST to ``ALERT_WEBHOOK_URL`` (for example an ntfy
topic, or any endpoint that accepts a text body). Without that variable the
message only goes to the log, hence to the systemd journal.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ingest.dotenv import load_dotenv

logger = logging.getLogger("ingest.health")

DEFAULT_MAX_AGE_HOURS = 12.0
DEFAULT_MODELS = ("arome", "arpege")
DEFAULT_DISK_WARN_PERCENT = 80.0
DEFAULT_DISK_CRIT_PERCENT = 90.0
GB = 1e9
# Lowest threshold that does not raise false alerts for slowly published models.
# AROME-PE: 2 runs a day (09z, 21z) and ~6 h 40 of download at the quota seen in
# 2026-11, so the published run is up to ~24 h old just before the next one.
# PEARP: 2 runs a day (00z, 12z), the last lead time published some hours after
# the run, then ~20 min of download and the conversion.
# AROME-IFS: published ~6 h 30 after the run time (06z run of 2026-12-05:
# first files at 12:34Z), so ~13 h old just before the next run is published.
MIN_MAX_AGE_HOURS = {
    "ifs": 18.0,
    "ifs-ens": 24.0,
    "arome-pe": 26.0,
    "pearp": 24.0,
    "arome-ifs": 16.0,
    # GEFS: +204 h published ~5 h 10 after the run time (12z of 2026-12-06),
    # then ~10 min of download and ~5 min of conversion, 4 runs a day.
    "gefs": 14.0,
}


def max_age_for(model: str, env: dict[str, str] | None = None) -> float:
    """Alert threshold of ``model``: its own variable, else max(global, model floor)."""
    env = os.environ if env is None else env
    # ifs-ens -> ALERT_MAX_AGE_HOURS_IFS_ENS (no hyphen in a variable name).
    specific = env.get(f"ALERT_MAX_AGE_HOURS_{model.upper().replace('-', '_')}")
    if specific:
        return float(specific)
    base = float(env.get("ALERT_MAX_AGE_HOURS") or DEFAULT_MAX_AGE_HOURS)
    return max(base, MIN_MAX_AGE_HOURS.get(model, 0.0))


def configured_models(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """Models served and checked: ``NIMBOSTRA_MODELS`` (comma-separated) or the default."""
    env = os.environ if env is None else env
    raw = env.get("NIMBOSTRA_MODELS", "")
    models = tuple(m.strip() for m in raw.split(",") if m.strip())
    return models or DEFAULT_MODELS


@dataclass(frozen=True)
class Freshness:
    model: str
    run: datetime | None
    age_hours: float | None
    max_age_hours: float

    @property
    def ok(self) -> bool:
        return self.age_hours is not None and self.age_hours <= self.max_age_hours

    def message(self) -> str:
        if self.run is None:
            return f"{self.model} : aucun run publié"
        state = "à jour" if self.ok else "en retard"
        return (
            f"{self.model} : dernier run {self.run:%Y-%m-%d %H} UTC, "
            f"âge {self.age_hours:.1f} h ({state}, seuil {self.max_age_hours:g} h)"
        )


def parse_run_time(value: str) -> datetime:
    """Parse the ``run`` of a ``latest.json``, in UTC.

    Accepts ``2026-12-04T21:00:00Z`` (most models) as well as
    ``2026-12-04T21:00:00+00:00`` (``isoformat()``, written by AROME-PE before
    the format was aligned). A value without offset is taken as UTC.
    """
    run = datetime.fromisoformat(value)
    if run.tzinfo is None:
        return run.replace(tzinfo=UTC)
    return run.astimezone(UTC)


def check_freshness(
    model_root: Path,
    model: str = "arome",
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    now: datetime | None = None,
) -> Freshness:
    """Age of the run named in ``<model_root>/latest.json``."""
    now = now or datetime.now(UTC)
    p = Path(model_root) / "latest.json"
    try:
        run = parse_run_time(json.loads(p.read_text())["run"])
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return Freshness(model, None, None, max_age_hours)
    age = (now - run).total_seconds() / 3600
    return Freshness(model, run, age, max_age_hours)


def disk_thresholds(env: dict[str, str] | None = None) -> tuple[float, float]:
    """``(warn, crit)`` percentages from ``DISK_WARN_PERCENT`` / ``DISK_CRIT_PERCENT``."""
    env = os.environ if env is None else env
    warn = float(env.get("DISK_WARN_PERCENT") or DEFAULT_DISK_WARN_PERCENT)
    crit = float(env.get("DISK_CRIT_PERCENT") or DEFAULT_DISK_CRIT_PERCENT)
    if not 0 < warn <= crit <= 100:
        raise ValueError(
            f"seuils disque invalides : DISK_WARN_PERCENT={warn:g}, DISK_CRIT_PERCENT={crit:g}"
            " (attendu 0 < warn <= crit <= 100)"
        )
    return warn, crit


@dataclass(frozen=True)
class DiskUsage:
    """Space on the volume holding the data directory.

    ``used_percent`` follows ``df``: used / (used + available to non-root
    users), so the blocks reserved for root (5 % on ext4 by default) count as
    unavailable, and the figure matches the ``Use%`` column of ``df``.
    """

    total_bytes: int
    used_bytes: int
    free_bytes: int
    warn_percent: float = DEFAULT_DISK_WARN_PERCENT
    crit_percent: float = DEFAULT_DISK_CRIT_PERCENT

    @property
    def used_percent(self) -> float:
        usable = self.used_bytes + self.free_bytes
        return 100.0 * self.used_bytes / usable if usable else 100.0

    @property
    def level(self) -> str:
        """``ok``, ``warning`` or ``critical``."""
        if self.used_percent >= self.crit_percent:
            return "critical"
        if self.used_percent >= self.warn_percent:
            return "warning"
        return "ok"

    @property
    def ok(self) -> bool:
        return self.level == "ok"

    def message(self) -> str:
        state = {"ok": "normal", "warning": "alerte", "critical": "critique"}[self.level]
        return (
            f"disque : {self.used_percent:.1f} % utilisé, {self.free_bytes / GB:.1f} Go libres "
            f"({state}, seuils {self.warn_percent:g} % / {self.crit_percent:g} %)"
        )

    def as_json(self) -> dict:
        return {
            "status": self.level,
            "used_percent": round(self.used_percent, 1),
            "free_gb": round(self.free_bytes / GB, 1),
            "total_gb": round(self.total_bytes / GB, 1),
            "warn_percent": self.warn_percent,
            "crit_percent": self.crit_percent,
        }


def check_disk(
    path: Path,
    *,
    warn_percent: float = DEFAULT_DISK_WARN_PERCENT,
    crit_percent: float = DEFAULT_DISK_CRIT_PERCENT,
) -> DiskUsage:
    """Usage of the volume holding ``path`` (or its nearest existing parent)."""
    p = Path(path).absolute()
    while not p.exists() and p != p.parent:
        p = p.parent
    usage = shutil.disk_usage(p)
    return DiskUsage(usage.total, usage.used, usage.free, warn_percent, crit_percent)


def send_alert(text: str, url: str | None, http: httpx.Client | None = None) -> bool:
    """POST ``text`` to ``url``; always log it. Returns True if the POST succeeded."""
    logger.warning("ALERT: %s", text)
    if not url:
        return False
    client = http or httpx.Client()
    try:
        resp = client.post(
            url,
            content=text.encode(),
            headers={"Title": "Nimbostra", "Content-Type": "text/plain; charset=utf-8"},
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        logger.error("alert not delivered: %s", exc)
        return False
    finally:
        if http is None:
            client.close()


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description="Run freshness check and alerts")
    ap.add_argument("command", nargs="?", default="check", choices=["check", "alert"])
    ap.add_argument("text", nargs="?", default="", help="alert text (command alert)")
    ap.add_argument("--notify", action="store_true", help="send an alert when stale")
    ap.add_argument(
        "--model",
        action="append",
        default=None,
        help="model to check, repeatable (default: $NIMBOSTRA_MODELS or arome,arpege)",
    )
    ap.add_argument("--data", type=Path, default=Path(os.environ.get("DATA_DIR", "data/zarr")))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    url = os.environ.get("ALERT_WEBHOOK_URL") or None
    host = socket.gethostname()

    if args.command == "alert":
        send_alert(f"[{host}] {args.text or 'échec sans détail'}", url)
        return 0

    warn, crit = disk_thresholds()
    checks: list[Freshness | DiskUsage] = [
        check_freshness(args.data / m, m, max_age_hours=max_age_for(m))
        for m in (args.model or configured_models())
    ]
    checks.append(check_disk(args.data, warn_percent=warn, crit_percent=crit))
    for c in checks:
        print(c.message())
    problems = [c for c in checks if not c.ok]
    if not problems:
        return 0
    if args.notify:
        send_alert(f"[{host}] " + " ; ".join(c.message() for c in problems), url)
    return 1


if __name__ == "__main__":
    sys.exit(main())
