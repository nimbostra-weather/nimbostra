"""Web site nimbostra.fr (FastAPI + Jinja2), web/README.md.

Pages rendered from the templates of ``web/templates`` (owned by the front):
- ``GET /``: home page (``index.html``);
- ``GET /prevision/{slug}/{code}``: forecast page of a place (``prevision.html``),
  e.g. ``/prevision/chambery/73000``, ``/prevision/geneve/ch``. Another postal
  code of the same commune, or a slug written with capitals or accents,
  answers 301 to the canonical URL; an unknown place renders ``404.html``.

JSON for the pages' scripts:
- ``GET /places/search?q=&limit=``: place search (prefix, accents ignored);
- ``GET /places/nearest?lat=&lon=``: closest town, for a map click;
- ``/v1/*``: the whole public API (``api.app``), served by the site's own
  processes so that traffic on api.nimbostra.fr never slows the site.

``/static/*`` (``web/static``) is served here for local development; in
production Caddy serves it from ``/var/www/nimbostra/static``.

Run with ``PYTHONPATH=src uvicorn web.app:app`` from the repository root (port
8001 in production): ``web`` imports ``api``, ``ingest`` and ``point`` from ``src``. The
place index comes from ``$DATA_DIR/places/places.json.gz`` (``python -m
web.build_places build``); without it the site starts, the search answers 503 and
the forecast pages 404.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Query, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from ingest.dotenv import load_dotenv
from web.build_places import OUTPUT_NAME, slugify
from web.places import PlaceIndex

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent  # web/: templates and static next to the code
PAGE_CACHE = "no-cache"  # templates change with deployments only; ETag-less, cheap
JSON_CACHE = "public, max-age=86400"  # the place index changes rarely


def _load_places(data_dir: Path) -> PlaceIndex | None:
    path = data_dir / "places" / OUTPUT_NAME
    if not path.exists():
        logger.warning("%s missing: place search and forecast pages disabled", path)
        return None
    return PlaceIndex.load(path)


def create_app(
    api: FastAPI | None = None,
    places: PlaceIndex | None = None,
    web_dir: Path | None = None,
) -> FastAPI:
    load_dotenv()
    if api is None:
        from api.app import app as api  # the public API, built from the environment
    if places is None:
        places = _load_places(Path(os.environ.get("DATA_DIR", "data")))
    web_dir = web_dir or Path(os.environ.get("WEB_DIR", WEB_DIR))
    templates = Jinja2Templates(directory=web_dir / "templates")

    app = FastAPI(title="Nimbostra (site)", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.places = places

    def page(request: Request, name: str, status: int = 200, **context) -> Response:
        context["attribution"] = places.attribution if places else ""
        resp = templates.TemplateResponse(request, name, context, status_code=status)
        resp.headers["Cache-Control"] = PAGE_CACHE
        return resp

    def not_found(request: Request) -> Response:
        return page(request, "404.html", status=404)

    @app.get("/", include_in_schema=False)
    def home(request: Request) -> Response:
        return page(request, "index.html")

    @app.get("/prevision/{slug}/{code}", include_in_schema=False)
    def forecast_page(request: Request, slug: str, code: str) -> Response:
        if places is None:
            return not_found(request)
        clean = slugify(slug)
        hit = places.by_url(clean, code)
        if hit is None:
            return not_found(request)
        place, canonical = hit
        if not canonical or clean != slug or code != place.code:
            return RedirectResponse(place.url, status_code=301)
        data = place.as_json()
        return page(
            request,
            "prevision.html",
            place=data,
            # For a script tag: </ cannot close it, the page script reads it with JSON.parse.
            place_json=json.dumps(data, ensure_ascii=False).replace("</", "<\\/"),
        )

    @app.get("/places/search")
    def places_search(
        q: Annotated[str, Query(min_length=1, max_length=100)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> Response:
        if places is None:
            return JSONResponse({"detail": "index des lieux absent"}, status_code=503)
        found = [p.as_json() for p in places.search(q, limit)]
        body = {"places": found, "attribution": places.attribution}
        return JSONResponse(body, headers={"Cache-Control": JSON_CACHE})

    @app.get("/places/nearest")
    def places_nearest(
        lat: Annotated[float, Query(ge=-90, le=90)],
        lon: Annotated[float, Query(ge=-180, le=180)],
    ) -> Response:
        if places is None:
            return JSONResponse({"detail": "index des lieux absent"}, status_code=503)
        hit = places.nearest(lat, lon)
        body: dict = {"place": None, "distance_km": None, "attribution": places.attribution}
        if hit is not None:
            body["place"], body["distance_km"] = hit[0].as_json(), round(hit[1], 1)
        return JSONResponse(body, headers={"Cache-Control": JSON_CACHE})

    app.include_router(api.router)

    static = web_dir / "static"
    if static.is_dir():
        app.mount("/static", StaticFiles(directory=static), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404 and not _is_json(request):
            return not_found(request)
        return await http_exception_handler(request, exc)

    return app


def _is_json(request: Request) -> bool:
    path = request.url.path
    return path.startswith(("/v1/", "/places/"))


app = create_app()
