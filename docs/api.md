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
~245 Ko de JSON avant compression. Pas de moyenne ni de quantiles sur ces
routes : les scénarios multi-modèles sont servis par `/v1/clusters/point`.

```json
{
  "model": "ifs-ens",
  "members": [0, 1, 2],
  "times": ["2026-11-30T00:00:00Z", "2026-11-30T03:00:00Z"],
  "variables": {"temperature": {"units": "degC", "values": [[3.1, 2.8], [3.4, 2.6], [2.9, 3.0]]}}
}
```

### `GET /v1/clusters/point?lat=&lon=[&alt=][&tz=Europe/Paris][&models=pearp,ifs-ens][&until_day=7][&engine=synoptic][&detail=true][&alt_clusters=true]`

Clusters multi-modèles au point (tubing d'Atger pondéré, méthode et
paramètres dans `docs/clusters.md`), calculés à la demande sur le dernier
run de chaque modèle servi et, avec `previous_run` dans `config/clusters.yml`,
sur le run précédent, de poids plus faible (`docs/clusters.md`, « Run précédent »). Pas de Redis : ~35 ms de lecture et ~35 ms de
calcul par point mesurés sur le serveur (banc du 2026-12-04).

- `alt` (m) : altitude cible de la correction de t2m ; sinon le MNT, sinon
  l'orographie du modèle le plus fin. `elevation.source` dit laquelle a servi.
- `tz` : fuseau IANA de l'appelant. Il fixe seulement le minuit qui termine
  la série horaire (fin de J+1) ; **toutes les heures restent en UTC** et le
  site les convertit. UTC par défaut ; fuseau inconnu : `422`.
- `models` : sous-ensemble des modèles servis, séparés par des virgules (tous
  par défaut). Un modèle non servi renvoie `404`.
- `until_day` (0 à 7) : dernier jour local calculé, 7 par défaut
  (`windows.until_day`). `until_day=1` : la première fenêtre seule.
- `engine` : `surface` (défaut, décrit ci-dessous) ou `synoptic` : pluie
  seule à J-J+1, pluie et pression mer sur une boîte de J+2 à J+4,
  pression mer de J+5 à J+7 (section `synoptic` de `config/clusters.yml`,
  `docs/clusters.md`). La réponse porte alors `engine: "synoptic"`, une
  série `pressure_msl` (hPa) et, par série, `spread` (p10, p50, p90) ;
  `cloud_l` et `cloud_total` ajoutent `prob_above_50` et `bimodal`. Fenêtre
  sèche : un seul cluster (`distance.single`). Valeur inconnue : `422` ;
  section `synoptic` absente du fichier : `400`.
- `detail=true` : pour chaque cluster, série et échéance, une ligne par
  membre `[modèle, run, membre, valeur brute, poids dans la moyenne]`
  (`detail`, `hourly.detail`, colonnes dans `detail_columns`) ; t2m sans
  correction d'altitude. Plusieurs Mo par réponse (3,2 Mo, 268 Ko
  compressés en synthétique) : pour le débogage. Absent ou `false` :
  réponse et `ETag` inchangés.
- `alt_clusters=true` : tous les scénarios de chaque fenêtre (tubes et
  « autres »). **Par défaut (depuis le 2026-12-07, choix de Lionel), seul le
  scénario le plus probable** : `clusters` n'a qu'une entrée, `most_likely`
  vaut 0, et `alternatives` résume les scénarios masqués (`count`,
  `probability` totale, « autres » compris). La probabilité du scénario
  affiché est celle du tubing complet, sans renormalisation : avec
  `alternatives`, la somme fait 1. Les scénarios masqués peuvent peser plus
  que le scénario affiché (ex. 0,43 affiché, 0,57 répartis en deux tubes).

Paramètres du calcul (fichiers `config/clusters.yml` et `config/means.yml`, empreinte dans
`config`) : **un tubing par fenêtre**, J-J+1 puis un par jour local jusqu'à
J+7 ; dans chaque fenêtre, tous les modèles qui en couvrent au moins 75 %,
au pas de 3 h (6 h quand seuls IFS/IFS-ENS au-delà de +144 h restent) ; rayon absolu
2, poids de distance précipitations 3, nébulosité basse 2, t2m 1, vent
(u, v) 0,5 ; tubes de moins de 5 % regroupés dans un cluster `others`.

Réponse (listes colonnaires, alignées sur `times` ou `hourly.times`) :

- `hourly.times` : heures pleines de l'heure de la requête jusqu'à minuit
  fin de J+1 (dans `tz`) ; seules les séries de la première fenêtre s'y
  alignent ;
- `windows` : une entrée par fenêtre, `days` (0 = J ; `[0, 1]` pour la
  première), `dates` (dates locales), `window` (`start`, `end`,
  `step_hours`), `times` (grille de la fenêtre ; la première commence 3 h
  après le run le plus récent), puis :
  - `clusters` : `kind` (`central`, `tube`, `others`), `probability`,
    `members` (numéros par modèle), `sourcing` (membres par modèle et par
    échéance), `series` (moyennes pondérées au pas de la fenêtre), `hourly`
    (première fenêtre seulement ; `smoothed` : modèles lissés depuis le pas
    de 3 h, de poids 0,5) ; `window_mean_steps` (indices dans `times`) et
    `hourly.window_mean_hours` (indices dans `hourly.times`) : pas qu'aucun
    membre du cluster n'atteint (runs qui s'arrêtent avant la fin de la
    fenêtre), où la valeur est la moyenne de tous les membres de la
    fenêtre au lieu de `null` ; `most_likely` est l'indice du scénario le
    plus probable de la fenêtre (jamais `others`) ;
  - `models` (poids et `coverage` de chaque modèle retenu),
    `excluded_models` (`coverage` sous 75 % ; `run`, et `previous: true`
    pour le run précédent d'un modèle), `distance` (variables
    retenues ou écartées, rayon, dispersion) ;
  - une fenêtre qu'aucun modèle ne couvre a `error` et `excluded_models` à
    la place ;
- `unavailable_models` (pas de run publié, ou point hors de la grille du
  modèle) ;
- `attribution` : textes des fournisseurs des modèles **retenus** dans au
  moins une fenêtre ;
- `timing` : `read_ms`, `align_ms`, `cluster_ms`, `summary_ms` (sommés sur
  les fenêtres), `total_ms`.

Les clusters de deux fenêtres sont indépendants : le cluster le plus
probable d'un jour n'est pas la suite de celui de la veille.

Le schéma détaillé d'un cluster est dans `docs/clusters.md` (« Format de
sortie et sourcing »). Erreurs propres à cette route : `422` si le point est
hors de la grille de tous les modèles demandés, `503` si aucun run n'est
publié ou si aucune fenêtre n'a pu être calculée (runs trop anciens).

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

Chaque réponse 200 de `/v1/models`, `/v1/raw/{model}/point`,
`/v1/forecast/point` et `/v1/clusters/point` porte un objet `timing`, en millisecondes (1 décimale),
mesuré côté serveur :

| Champ | Contenu | Routes |
|-------|---------|--------|
| `read_ms` | ouverture du run courant et lecture Zarr du point (ou des métadonnées pour `/v1/models`) | toutes |
| `derive_ms` | correction d'altitude et grandeurs dérivées | `/v1/forecast/point` |
| `align_ms` | correction d'altitude et mise des membres sur la grille commune (3 h et horaire) | `/v1/clusters/point` |
| `cluster_ms` | tubing | `/v1/clusters/point` |
| `summary_ms` | moyennes et sourcing par cluster | `/v1/clusters/point` |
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
| 422 | paramètre invalide, point hors du domaine du modèle, variable inconnue, membre absent du run, fuseau inconnu |
| 503 | aucun run publié pour ce modèle ; clusters : aucun modèle ne couvre la fenêtre |

## Cache

Chaque réponse porte `Cache-Control: public, max-age=300` et un `ETag` qui
dépend du run et des paramètres : un client qui renvoie `If-None-Match`
reçoit `304` tant qu'aucun nouveau run n'est publié. L'`ETag` est calculé à
partir du run et des paramètres seulement, jamais du corps : le `timing`, qui
change à chaque appel, ne le modifie donc pas. Le `304` est renvoyé avant toute
lecture Zarr, sans corps ni `Server-Timing`. Pour `/v1/clusters/point`,
l'`ETag` dépend aussi du run de chaque modèle (et du run précédent quand il sert), de `detail`, d'`alt_clusters`, de l'empreinte de
`config/clusters.yml` et `config/means.yml` et de la première heure de la série horaire : il change
à chaque heure pleine. Pas de Redis à ce stade (lecture d'un point en
~20 ms, clusters en moins de 0,1 s).
