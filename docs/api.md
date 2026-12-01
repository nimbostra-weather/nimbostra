# API Nimbostra (v1)

Application FastAPI : `src/api/app.py`. Lancement depuis `src` :

```bash
uvicorn api.app:app --host 127.0.0.1 --port 8000
```

`DATA_DIR` (environnement ou `.env`) désigne le dossier des Zarr publiés
(`$DATA_DIR/<modèle>/latest.json`) ; `NIMBOSTRA_MODELS` la liste des modèles
servis (`arome,arpege` par défaut ; ajouter `ifs` pour ECMWF IFS, et les
ensembles `ifs-ens`, `arome-pe` et `pearp`). La documentation interactive est servie sur
`/v1/docs`, le schéma sur `/v1/openapi.json`. L'API est publique, sans clé
et, pour l'instant, sans limite de débit (voir `docs/exploitation.md`).

## Routes

### `GET /v1/models`

Modèles disponibles, run courant, emprise de la grille, échéances et
variables stockées avec leur unité. `run` vaut `null` si aucun run n'est publié.
`ensemble` dit si le modèle est un ensemble, `members` liste les numéros de
membres du run (`[0]` pour un modèle déterministe).

### `GET /v1/raw/{model}/point?lat=&lon=[&method=bilinear|nearest][&variables=t2m,u10][&member=]`

Valeurs stockées interpolées au point, **sans correction** : unités du Zarr
(°C, %, m/s, mm par pas, hPa). `static.orog` donne l'altitude du modèle au point.

### `GET /v1/forecast/point?lat=&lon=[&alt=][&model=arome|arpege|ifs|ifs-ens|arome-pe|pearp][&member=]`

Prévision corrigée de l'altitude, avec les grandeurs dérivées décrites dans
`docs/lecture-point.md`. `alt` (m) l'emporte sur le MNT, puis sur
l'orographie du modèle ; `elevation.source` dit laquelle a servi.

### Ensembles

`ifs-ens` (51 membres : 0 = contrôle, 1 à 50 perturbés, 0,25°), `arome-pe`
(25 membres, 0 à 24, 0,025°) et `pearp` (35 membres, 0 à 34, 0,1°) sont servis par les deux routes de point :

- sans `member`, tous les membres : la réponse a une clé `members` (numéros,
  dans l'ordre) et chaque `values` devient une liste par membre, chacune
  alignée sur `times` ;
- avec `member=N`, un seul membre, au même format qu'un modèle déterministe ;
  un numéro absent du run renvoie `422`.

La correction d'altitude et les grandeurs dérivées sont calculées membre par
membre, avec la même altitude cible pour tous. Lecture d'un point IFS-ENS
complet (51 membres × 53 échéances) : ~35 ms de lecture, ~13 ms de calcul,
~245 Ko de JSON avant compression. Pas de moyenne ni de quantiles pour
l'instant ; les clusters viendront plus tard.

```json
{
  "model": "ifs-ens",
  "members": [0, 1, 2],
  "times": ["2026-11-30T00:00:00Z", "2026-11-30T03:00:00Z"],
  "variables": {"temperature": {"units": "degC", "values": [[3.1, 2.8], [3.4, 2.6], [2.9, 3.0]]}}
}
```

## Format de réponse (point)

```json
{
  "model": "arome",
  "run": "2026-11-27T06:00:00Z",
  "point": {"lat": 45.2, "lon": 6.2},
  "grid": {"method": "bilinear", "nearest_lat": 45.2, "nearest_lon": 6.2},
  "elevation": {"model": 1000.0, "target": 1200.0, "source": "user"},
  "times": ["2026-11-27T06:00:00Z", "2026-11-27T07:00:00Z"],
  "variables": {
    "temperature": {"units": "degC", "values": [3.1, 2.8]},
    "precipitation": {"units": "mm", "values": [null, 0.4]}
  },
  "attribution": "Source : Météo-France (Licence Ouverte Etalab 2.0)",
  "timing": {"read_ms": 18.4, "derive_ms": 1.2, "total_ms": 19.9}
}
```

- `attribution` : sources et licence du modèle de la réponse. Pour IFS, le
  texte exigé par l'ECMWF (CC BY 4.0, ©, non-responsabilité, modifications).
  `/v1/models` donne l'attribution de chaque modèle et, au niveau racine,
  celles de tous les fournisseurs servis.
- Colonnes : une liste de valeurs par variable, alignée sur `times` (UTC).
- `null` = valeur absente (cumuls et rafales à l'échéance 0, champ manquant).
- Une précipitation à l'instant t est le cumul depuis l'instant précédent qui a
  une valeur. AROME : l'heure qui se termine à t. ARPEGE : horaire jusqu'à
  +48 h puis, pour les paramètres qui passent au pas de 3 h, `null` aux heures
  intermédiaires et cumul de 3 h à t. IFS : cumul de 3 h jusqu'à +144 h,
  puis de 6 h.

## Temps de traitement

Chaque réponse 200 de `/v1/models`, `/v1/raw/{model}/point` et
`/v1/forecast/point` porte un objet `timing`, en millisecondes (1 décimale),
mesuré côté serveur :

| Champ | Contenu | Routes |
|-------|---------|--------|
| `read_ms` | ouverture du run courant et lecture Zarr du point (ou des métadonnées pour `/v1/models`) | toutes |
| `derive_ms` | correction d'altitude et grandeurs dérivées | `/v1/forecast/point` |
| `total_ms` | du début du traitement jusqu'à la construction de la réponse (seul l'encodage JSON final n'est pas compté) | toutes |

Les mêmes valeurs sont envoyées dans l'en-tête standard `Server-Timing`
(`read;dur=18.4, derive;dur=1.2, total;dur=19.9`), visible dans l'onglet
Réseau des navigateurs. Le temps réseau et celui de Caddy ne sont pas comptés.
Une réponse servie depuis un cache (navigateur, `max-age=300`) garde le
`timing` de l'appel qui l'a produite.

## Erreurs

| Code | Cas |
|------|-----|
| 404 | modèle inconnu |
| 422 | paramètre invalide, point hors du domaine du modèle, variable inconnue, membre absent du run |
| 503 | aucun run publié pour ce modèle |

## Cache

Chaque réponse porte `Cache-Control: public, max-age=300` et un `ETag` qui
dépend du run et des paramètres : un client qui renvoie `If-None-Match`
reçoit `304` tant qu'aucun nouveau run n'est publié. L'`ETag` est calculé à
partir du run et des paramètres seulement, jamais du corps : le `timing`, qui
change à chaque appel, ne le modifie donc pas. Le `304` est renvoyé avant toute
lecture Zarr, sans corps ni `Server-Timing`. Pas de Redis à ce stade
(lecture d'un point en ~20 ms).
