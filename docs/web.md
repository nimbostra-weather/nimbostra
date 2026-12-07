# Site web (nimbostra.fr)

Le site est une petite application FastAPI (`src/web/app.py`) qui rend des
gabarits Jinja2. Le HTML, le CSS et le JavaScript (vanilla, modules ES, sans
bundler) appartiennent au front ; le côté serveur ne fournit que les routes et
les données.

## Organisation

```
web/
├── templates/        gabarits Jinja2 (front)
│   ├── base.html     squelette commun
│   ├── index.html    accueil
│   ├── prevision.html  page d'un lieu
│   └── 404.html
└── static/           JS, CSS, images, bibliothèques copiées (front)
src/web/
├── app.py            routes des pages et de /places/*, API incluse sous /v1
└── places.py         index des lieux en mémoire (docs/lieux.md)
```

Les gabarits fournis sont des ébauches minimales, à remplacer.

## Routes

| Route | Réponse |
|-------|---------|
| `GET /` | `index.html` |
| `GET /prevision/{lieu}/{code}` | `prevision.html`, 301 vers l'adresse canonique, `404.html` si inconnu |
| `GET /places/search?q=&limit=10` | `{"places": [...], "attribution"}` |
| `GET /places/nearest?lat=&lon=` | `{"place", "distance_km", "attribution"}`, ville la plus proche à 30 km au plus, sinon `place: null` |
| `GET /v1/*` | toute l'API publique (docs/api.md), sur les processus du site |
| `GET /static/*` | `web/static` (servi par Caddy en production) |

Un lieu (`/places/*`, gabarit `prevision.html`) : `name`, `admin`, `country`,
`lat`, `lon`, `elevation` (m ou `null`), `population`, `kind`
(`town`, `peak`, `pass`), `slug`, `code`, `url`.

Variables des gabarits :

- tous : `attribution` (sources des lieux, à afficher) ;
- `prevision.html` : `place` (le lieu ci-dessus) et `place_json`, le même en
  JSON, à poser dans une balise `script` de type `application/json` que le
  script de la page lit avec `JSON.parse` ; le script appelle ensuite
  `/v1/clusters/point?lat=…&lon=…&alt=…` sur la même origine.

Les pages sont en `Cache-Control: no-cache`, `/places/*` en cache un jour.
Toute autre adresse rend `404.html` ; sous `/v1/` et `/places/`, les erreurs
restent en JSON.

## Développement local

```
cd src
uvicorn web.app:app --reload --port 8001
```

puis <http://127.0.0.1:8001/prevision/chambery/73000>. Pages, fichiers
statiques et API sont sur la même origine : pas de CORS, pas de Caddy en
local. Sans index des lieux (`python -m ingest.places build`), le site
démarre mais la recherche répond 503 et les pages de lieu 404.

## Production

Voir docs/exploitation.md (section Caddy) : `nimbostra-web.service` (port
8001), `/static/*` servi par Caddy depuis `/var/www/nimbostra/static`.
