"""Public HTTP API (FastAPI).

Routes:
- ``GET /v1/models``: available models, their current run, grid extent and variables;
- ``GET /v1/raw/{model}/point``: stored values interpolated at a point, no correction;
- ``GET /v1/forecast/point``: altitude-corrected forecast with derived quantities
  (one model, AROME by default);
- ``GET /v1/clusters/point``: multi-model clusters at a point (weighted Atger
  tubing over every served model, docs/clusters.md), computed on demand;
  ``engine=synoptic`` for the synoptic engine (rain, then sea-level pressure).

Ensembles (``ifs-ens``, ``arome-pe``, ``pearp``, ``gefs``, ``icon-d2-eps`` with members
1 to 20, no control): both point routes return every member
(``members`` and one list of values per member) unless ``member=`` picks one;
a deterministic model has the single member 0.

Run with ``uvicorn api.app:app`` from ``src``. Paths come from ``DATA_DIR``
(environment or ``.env``), the served models from ``NIMBOSTRA_MODELS``
(comma-separated, default ``arome,arpege``; add ``ifs``, ``ifs-ens``, ``arome-pe``, ``pearp``,
``icon-d2``, ``icon-d2-eps``, ``gfs``, ``gefs``).
Every response names its data sources in ``attribution``: the CC BY 4.0
terms of ECMWF (IFS) and DWD (ICON) require it, NOAA (GFS, GEFS) asks for it.

ICON-D2 and ICON-D2-EPS cover only part of France (north, east, centre) up to +48 h: a point
outside its domain or less than 20 km from its edge is refused (422 on the
point routes, ``unavailable_models`` in the clusters). Endpoints are plain ``def``: FastAPI runs them in its
thread pool, which suits the blocking Zarr reads.

Responses carry ``Cache-Control`` and an ``ETag`` derived from the run and the
query, so Caddy or the browser can reuse them until the next run is published.
The ETag never depends on the body, so the per-request ``timing`` field (also
sent as a ``Server-Timing`` header) does not defeat revalidation; a matching
``If-None-Match`` is answered with 304 before any Zarr read.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse

from clusters import config as cluster_config
from clusters.config import ClusterConfig
from clusters.engine import box_plan, cluster_days, read_models
from ingest.dem import open_dem
from ingest.dotenv import load_dotenv
from ingest.health import (
    check_disk,
    check_freshness,
    configured_models,
    disk_thresholds,
    max_age_for,
)
from point.reader import (
    MIN_EDGE_KM,
    ElevationSource,
    NoRun,
    OutOfDomain,
    RunStore,
    derive,
    read_raw,
)

API_VERSION = "v1"
CACHE_SECONDS = 300
METEOFRANCE_ATTRIBUTION = "Source : Météo-France (Licence Ouverte Etalab 2.0)"
# Wording required by the ECMWF open data terms (CC BY 4.0): the English
# sentence, copyright, source, licence, disclaimer and the changes made.
ECMWF_ATTRIBUTION = (
    "This service is based on data and products of the European Centre for "
    "Medium-Range Weather Forecasts (ECMWF). Source : www.ecmwf.int, © {year} ECMWF, "
    "licence CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
    "Données recadrées, interpolées au point et converties d'unités par Nimbostra ; "
    "l'ECMWF n'est pas responsable de leur exactitude ni de leur utilisation."
)
# DWD open data: CC BY 4.0, source named ("Quelle: Deutscher Wetterdienst") and
# the changes made.
DWD_ATTRIBUTION = (
    "Quelle : Deutscher Wetterdienst (DWD), licence CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/). "
    "Données recadrées, interpolées au point et converties d'unités par Nimbostra."
)
# NOAA open data: free of use; NOAA asks for attribution and that modified data
# are not presented as the original (AWS Open Data registry, NODD).
NOAA_ATTRIBUTION = (
    "Source : NOAA/NWS/NCEP (GFS, GEFS), données ouvertes NOAA. "
    "Données recadrées, interpolées au point et converties d'unités par Nimbostra ; "
    "ce ne sont pas les données d'origine et la NOAA ne les cautionne pas."
)
ATTRIBUTIONS = {
    "meteofrance": METEOFRANCE_ATTRIBUTION,
    "ecmwf": ECMWF_ATTRIBUTION,
    "dwd": DWD_ATTRIBUTION,
    "noaa": NOAA_ATTRIBUTION,
}

Lat = Annotated[float, Query(ge=-90, le=90, description="Latitude en degrés décimaux")]
Lon = Annotated[float, Query(ge=-180, le=180, description="Longitude en degrés décimaux")]
Method = Annotated[Literal["bilinear", "nearest"], Query(description="Interpolation")]
Member = Annotated[
    int | None,
    Query(
        ge=0,
        description="Membre d'un ensemble (0 = contrôle) ; tous les membres par défaut. "
        "Sans effet utile pour un modèle déterministe (membre 0 seul).",
    ),
]


@dataclass(frozen=True)
class ModelInfo:
    name: str
    label: str
    resolution: str
    provider: str = "meteofrance"
    ensemble: bool = False

    def attribution(self, year: int | None = None) -> str:
        year = year or datetime.now(UTC).year
        return ATTRIBUTIONS[self.provider].format(year=year)


KNOWN_MODELS = {
    "arome": ModelInfo("arome", "AROME (Météo-France)", "0.01°"),
    "arpege": ModelInfo("arpege", "ARPEGE (Météo-France)", "0.1°"),
    "ifs": ModelInfo("ifs", "IFS (ECMWF)", "0.1°", provider="ecmwf"),
    "ifs-ens": ModelInfo("ifs-ens", "IFS-ENS (ECMWF)", "0.25°", provider="ecmwf", ensemble=True),
    "arome-pe": ModelInfo("arome-pe", "AROME-PE (Météo-France)", "0.025°", ensemble=True),
    "arome-ifs": ModelInfo("arome-ifs", "AROME-IFS (Météo-France)", "0.025°"),
    "pearp": ModelInfo("pearp", "PEARP (Météo-France)", "0.1°", ensemble=True),
    "icon-d2": ModelInfo("icon-d2", "ICON-D2 (DWD)", "2.2 km", provider="dwd"),
    "icon-d2-eps": ModelInfo(
        "icon-d2-eps", "ICON-D2-EPS (DWD)", "2.2 km", provider="dwd", ensemble=True
    ),
    "gfs": ModelInfo("gfs", "GFS (NOAA)", "0.25°", provider="noaa"),
    "gefs": ModelInfo("gefs", "GEFS (NOAA)", "0.25°", provider="noaa", ensemble=True),
}


def attribution(models: Iterable[str]) -> str:
    """Attributions of the given models' providers, each once, in model order."""
    texts = [KNOWN_MODELS[m].attribution() for m in models if m in KNOWN_MODELS]
    return " | ".join(dict.fromkeys(texts))


@dataclass
class Settings:
    data_dir: Path
    models: tuple[str, ...] = ("arome",)
    dem: ElevationSource | None = None
    stores: dict[str, RunStore] = field(default_factory=dict)
    # Cluster parameters (config/clusters.yml + means.yml), loaded once at start-up.
    clusters: ClusterConfig | None = None
    # Synoptic engine (section ``synoptic`` of config/clusters.yml): None at
    # start-up loads it; absent from the file, ``engine=synoptic`` answers 400.
    synoptic: ClusterConfig | None = None
    # Request time of the clusters' hourly series; replaced in tests.
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def store(self, model: str) -> RunStore:
        if model not in self.models or model not in KNOWN_MODELS:
            raise HTTPException(404, f"modèle inconnu : {model}")
        if model not in self.stores:
            self.stores[model] = RunStore(self.data_dir / model, model)
        return self.stores[model]


class Timer:
    """Wall-clock steps of one request, in milliseconds.

    ``step(name)`` closes the step started at the previous call (or at creation);
    ``total_ms`` runs from creation.
    """

    def __init__(self) -> None:
        self.start = self._last = time.perf_counter()
        self.steps: dict[str, float] = {}

    def step(self, name: str) -> None:
        now = time.perf_counter()
        self.steps[name] = self.steps.get(name, 0.0) + (now - self._last) * 1000
        self._last = now

    def record(self, steps: dict[str, float]) -> None:
        """Add steps timed elsewhere (``{"align_ms": 3.2}``) and restart the clock,
        so that the next ``step`` does not count them twice."""
        for name, ms in steps.items():
            key = name.removesuffix("_ms")
            self.steps[key] = self.steps.get(key, 0.0) + ms
        self._last = time.perf_counter()

    def as_json(self) -> dict[str, float]:
        out = {f"{k}_ms": round(v, 1) for k, v in self.steps.items()}
        out["total_ms"] = round((time.perf_counter() - self.start) * 1000, 1)
        return out

    @staticmethod
    def header(timing: dict[str, float]) -> str:
        """``Server-Timing`` value, e.g. ``read;dur=12.3, total;dur=14.1``."""
        return ", ".join(f"{k.removesuffix('_ms')};dur={v}" for k, v in timing.items())


def _etag(*parts: object) -> str:
    digest = hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:20]
    return f'"{digest}"'


def _cache_headers(etag: str) -> dict[str, str]:
    return {"Cache-Control": f"public, max-age={CACHE_SECONDS}", "ETag": etag}


def _not_modified(request: Request, etag: str) -> Response | None:
    """304 if the client already holds this ETag, else None."""
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=_cache_headers(etag))
    return None


def _cached(request: Request, body: dict, etag: str, timer: Timer) -> Response:
    """JSON response with cache headers and timings (body ``timing`` + ``Server-Timing``).

    The ETag is computed from the run and the query only, never from the body,
    so the timings changing on every call leave it stable.
    """
    if (hit := _not_modified(request, etag)) is not None:
        return hit
    timing = timer.as_json()
    body["timing"] = timing
    headers = _cache_headers(etag) | {"Server-Timing": Timer.header(timing)}
    return JSONResponse(body, headers=headers)


def _member(model: str, member: int | None) -> int | None:
    """Member to read: the one asked, else every member of an ensemble, else 0."""
    if member is not None:
        return member
    return None if KNOWN_MODELS[model].ensemble else 0


def _timezone(tz: str | None) -> str | None:
    """Validated IANA zone name (``Europe/Paris``), or None."""
    if tz is None:
        return None
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(422, f"fuseau horaire inconnu : {tz}") from exc
    return tz


def _next_hour(now: datetime) -> datetime:
    """First full hour at or after ``now``: the first hour of the hourly series."""
    t = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return t if t >= now else t + timedelta(hours=1)


def create_app(settings: Settings | None = None) -> FastAPI:
    if settings is None:
        load_dotenv()
        data_dir = Path(os.environ.get("DATA_DIR", "data/zarr"))
        models = tuple(m for m in configured_models() if m in KNOWN_MODELS)
        settings = Settings(data_dir=data_dir, models=models, dem=open_dem(data_dir))
    app = FastAPI(
        title="Nimbostra API",
        version="0.1.0",
        description="Prévisions météo par point issues de modèles en données ouvertes.",
        docs_url="/v1/docs",
        openapi_url="/v1/openapi.json",
    )
    if settings.clusters is None:
        # Fails at start-up, not on the first request, if a config file is invalid.
        settings.clusters = cluster_config.load()
    if settings.synoptic is None:
        try:
            settings.synoptic = cluster_config.load(engine="synoptic")
        except ValueError as exc:
            if "no synoptic section" not in str(exc):
                raise  # an invalid section fails at start-up too
    app.state.settings = settings

    def open_latest(model: str):
        store = settings.store(model)
        try:
            run, path = store.latest()
            return run, store.open(path)
        except NoRun as exc:
            raise HTTPException(503, f"aucun run disponible pour {model}") from exc

    @app.get("/v1/health")
    def health() -> Response:
        """Freshness of each model's latest run and disk usage of ``DATA_DIR``.

        ``status`` is, by priority: ``critical`` (disk at ``DISK_CRIT_PERCENT``
        or more), ``stale`` (a model is late), ``warning`` (disk at
        ``DISK_WARN_PERCENT`` or more), ``ok``. HTTP 503 for ``critical`` and
        ``stale``, 200 otherwise: a disk warning is reported by the local alert
        and in the body, without making an external uptime monitor page.
        Never cached; the data path is not exposed.
        """
        checks = [
            check_freshness(settings.data_dir / name, name, max_age_hours=max_age_for(name))
            for name in settings.models
        ]
        warn, crit = disk_thresholds()
        disk = check_disk(settings.data_dir, warn_percent=warn, crit_percent=crit)
        if disk.level == "critical":
            status = "critical"
        elif not all(c.ok for c in checks):
            status = "stale"
        else:
            status = disk.level
        body = {
            "status": status,
            "disk": disk.as_json(),
            "models": {
                c.model: {
                    "run": c.run.strftime("%Y-%m-%dT%H:%M:%SZ") if c.run else None,
                    "age_hours": None if c.age_hours is None else round(c.age_hours, 2),
                    "max_age_hours": c.max_age_hours,
                }
                for c in checks
            },
        }
        code = 503 if status in ("critical", "stale") else 200
        return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})

    @app.get("/v1/models")
    def models(request: Request) -> Response:
        timer = Timer()
        out, runs = [], []
        for name in settings.models:
            info = KNOWN_MODELS[name]
            entry: dict = {
                "name": name,
                "label": info.label,
                "resolution": info.resolution,
                "attribution": info.attribution(),
                "ensemble": info.ensemble,
            }
            try:
                run, opened = open_latest(name)
            except HTTPException:
                entry["run"] = None
                out.append(entry)
                continue
            lat_min, lat_max, lon_min, lon_max = opened.bounds()
            domain: dict = {
                "lat_min": round(lat_min, 4),
                "lat_max": round(lat_max, 4),
                "lon_min": round(lon_min, 4),
                "lon_max": round(lon_max, 4),
            }
            if opened.cells is not None:
                # Bounding box of the stored cells: the domain itself is not a
                # rectangle, points near its edge are refused.
                domain["grid"] = "unstructured"
                domain["cells"] = opened.cells.size
                if opened.edge is not None:
                    domain["min_edge_km"] = MIN_EDGE_KM
            entry.update(
                {
                    "run": run.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "domain": domain,
                    "lead_hours": [int(s) // 3600 for s in opened.seconds],
                    "members": list(opened.members),
                    "variables": dict(opened.units),
                }
            )
            runs.append(entry["run"])
            out.append(entry)
        timer.step("read")
        body = {"models": out, "attribution": attribution(settings.models)}
        return _cached(request, body, _etag("models", *runs), timer)

    @app.get("/v1/raw/{model}/point")
    def raw_point(
        request: Request,
        model: Annotated[str, PathParam(description="Nom du modèle, ex. arome")],
        lat: Lat,
        lon: Lon,
        method: Method = "bilinear",
        variables: Annotated[
            str | None, Query(description="Liste séparée par des virgules, ex. t2m,u10")
        ] = None,
        member: Member = None,
    ) -> Response:
        timer = Timer()
        run, opened = open_latest(model)
        etag = _etag("raw", model, run, lat, lon, method, variables, member)
        if (hit := _not_modified(request, etag)) is not None:
            return hit
        wanted = [v for v in variables.split(",") if v] if variables else None
        try:
            data = read_raw(
                opened,
                model,
                run,
                lat,
                lon,
                method=method,
                variables=wanted,
                member=_member(model, member),
            )
        except OutOfDomain as exc:
            raise HTTPException(422, f"point hors du domaine de {model} : {exc}") from exc
        except KeyError as exc:
            raise HTTPException(422, str(exc.args[0])) from exc
        timer.step("read")
        body = data.to_json()
        body["static"] = {k: round(v, 1) for k, v in data.static.items()}
        body["attribution"] = KNOWN_MODELS[model].attribution(run.year)
        return _cached(request, body, etag, timer)

    @app.get("/v1/forecast/point")
    def forecast_point(
        request: Request,
        lat: Lat,
        lon: Lon,
        alt: Annotated[
            float | None,
            Query(ge=-500, le=5000, description="Altitude du lieu en m (sinon MNT ou modèle)"),
        ] = None,
        model: Annotated[
            str,
            Query(
                description="Modèle : arome, arpege, ifs, icon-d2, gfs, ou un ensemble "
                "(ifs-ens, arome-pe, pearp, icon-d2-eps, gefs)"
            ),
        ] = "arome",
        member: Member = None,
    ) -> Response:
        timer = Timer()
        run, opened = open_latest(model)
        etag = _etag("forecast", model, run, lat, lon, alt, member)
        if (hit := _not_modified(request, etag)) is not None:
            return hit
        try:
            raw = read_raw(opened, model, run, lat, lon, member=_member(model, member))
        except OutOfDomain as exc:
            raise HTTPException(422, f"point hors du domaine de {model} : {exc}") from exc
        except KeyError as exc:
            raise HTTPException(422, str(exc.args[0])) from exc
        timer.step("read")
        forecast = derive(raw, elevation=alt, dem=settings.dem)
        timer.step("derive")
        body = forecast.to_json()
        body["attribution"] = KNOWN_MODELS[model].attribution(run.year)
        return _cached(request, body, etag, timer)

    @app.get("/v1/clusters/point")
    def clusters_point(
        request: Request,
        lat: Lat,
        lon: Lon,
        alt: Annotated[
            float | None,
            Query(ge=-500, le=5000, description="Altitude du lieu en m (sinon MNT ou modèle)"),
        ] = None,
        tz: Annotated[
            str | None,
            Query(
                description="Fuseau IANA de l'appelant (ex. Europe/Paris) : fixe le minuit "
                "qui termine la série horaire (fin de J+1). Les heures restent en UTC."
            ),
        ] = None,
        models: Annotated[
            str | None,
            Query(
                description="Modèles à prendre, séparés par des virgules "
                "(par défaut tous les modèles servis)"
            ),
        ] = None,
        until_day: Annotated[
            int | None,
            Query(
                ge=0,
                le=7,
                description="Dernier jour local calculé (0 = aujourd'hui, défaut "
                "windows.until_day de config/clusters.yml, 7)",
            ),
        ] = None,
        engine: Annotated[
            Literal["surface", "synoptic"],
            Query(
                description="surface : t2m, pluie, vent, nébulosité basse (défaut) ; "
                "synoptic : pluie à J-J+1, pluie et pression mer sur une boîte de "
                "J+2 à J+4, pression mer de J+5 à J+7 (docs/clusters.md)"
            ),
        ] = "surface",
        detail: Annotated[
            bool,
            Query(
                description="true : pour chaque cluster, variable et échéance, une ligne par "
                "membre (modèle, run, membre, valeur brute sans correction d'altitude, poids "
                "dans la moyenne). Réponse de plusieurs Mo : débogage seulement."
            ),
        ] = False,
        alt_clusters: Annotated[
            bool,
            Query(
                description="true : tous les scénarios de chaque fenêtre. Par défaut, seul "
                "le plus probable, avec le nombre et la probabilité totale des autres "
                "(alternatives)."
            ),
        ] = False,
    ) -> Response:
        """Weighted Atger tubing over every model at the point (docs/clusters.md).

        One tubing per window: J to J+1 with the hourly series, then one window
        per local day up to ``until_day``. Computed on demand from the latest run
        of each model, without Redis. Models without a run or whose grid misses
        the point are listed in ``unavailable_models``; in each window, models
        covering less than ``min_coverage`` of it in ``excluded_models``.
        """
        timer = Timer()
        cfg = settings.synoptic if engine == "synoptic" else settings.clusters
        if cfg is None:
            raise HTTPException(400, "moteur synoptique non configuré (section synoptic absente)")
        tz = _timezone(tz)
        if models:
            names = list(dict.fromkeys(m.strip() for m in models.split(",") if m.strip()))
        else:
            names = list(settings.models)
        stores = {m: settings.store(m) for m in names}  # 404 if not served
        unavailable: list[dict] = []
        runs: dict[str, datetime] = {}
        previous: dict[str, datetime] = {}  # previous runs (clusters.yml previous_run)
        for name, store in stores.items():
            try:
                runs[name] = store.latest()[0]
            except NoRun:
                unavailable.append({"model": name, "reason": "no published run"})
                continue
            if cfg.previous_run:
                with contextlib.suppress(NoRun):
                    previous[name] = store.previous(runs[name])[0]
        if not runs:
            raise HTTPException(503, "aucun run disponible pour les modèles demandés")
        now = settings.clock()
        # The hourly series starts at the next full hour: the ETag changes with it.
        etag = _etag(
            "clusters",
            *(f"{m}@{runs[m]:%Y%m%dT%H%M}" for m in sorted(runs)),
            *(f"{m}@prev@{previous[m]:%Y%m%dT%H%M}" for m in sorted(previous)),
            lat,
            lon,
            alt,
            tz,
            until_day,
            engine,
            cfg.fingerprint,
            f"{_next_hour(now):%Y%m%dT%H}",
            *(["detail"] if detail else []),
            *(["alt"] if alt_clusters else []),
        )
        if (hit := _not_modified(request, etag)) is not None:
            return hit
        # Synoptic: second pass on the box (pressure), from J+2, for long runs only.
        box = box_plan(lat, lon, cfg, now, tz, until_day) if engine == "synoptic" else None
        reads, errors = read_models(
            {m: stores[m] for m in runs}, lat, lon, box, previous=cfg.previous_run
        )
        for name, exc in errors.items():
            reason = (
                "point outside the model grid"
                if isinstance(exc, OutOfDomain)
                else "no published run"  # run removed between latest() and the read
            )
            unavailable.append({"model": name, "reason": reason})
        timer.step("read")
        if not reads:
            if any(u["reason"].startswith("point outside") for u in unavailable):
                raise HTTPException(422, "point hors du domaine de tous les modèles demandés")
            raise HTTPException(503, "aucun run disponible pour les modèles demandés")
        try:
            result = cluster_days(
                reads,
                lat,
                lon,
                cfg,
                elevation=alt,
                dem=settings.dem,
                now=now,
                tz=tz,
                until_day=until_day,
                detail=detail,
            )
        except ValueError as exc:  # no model covers any window, no common variable
            raise HTTPException(503, f"clusters impossibles : {exc}") from exc
        timer.record(result.timing)
        body = result.body
        if not alt_clusters:
            _most_likely_only(body)
        body["unavailable_models"] = unavailable
        used = {m["model"] for w in body["windows"] for m in w.get("models", [])}
        body["attribution"] = attribution(m for m in runs if m in used)
        return _cached(request, body, etag, timer)

    return app


def _most_likely_only(body: dict) -> None:
    """Keep each window's most likely cluster only (the default of the clusters route).

    Its probability is unchanged (the tubing ran on every member); the others,
    "others" included, are summed up in ``alternatives``: how many, their
    total probability. ``most_likely`` becomes 0.
    """
    for w in body["windows"]:
        clusters = w.get("clusters")
        if not clusters:
            continue
        best = clusters[w["most_likely"]]
        rest = [c for k, c in enumerate(clusters) if k != w["most_likely"]]
        w["clusters"] = [best]
        w["most_likely"] = 0
        w["alternatives"] = {
            "count": len(rest),
            "probability": round(sum(c["probability"] for c in rest), 3),
        }


app = create_app()
