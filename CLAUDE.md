# Nimbostra : contexte pour Claude

## Projet
Site météo français (nimbostra.fr) : API de données brutes par modèle,
météogrammes par point (coordonnées), avec scénario le plus probable
issu d'un clustering multi-modèles. Open source, non commercial.

## Stack
Python 3.12+ (FastAPI, xarray, zarr, eccodes/cfgrib), Postgres, Redis,
Caddy. Front en JS vanilla (ES6, sans bundler) ; pages de nimbostra.fr
rendues par FastAPI + Jinja2 : tout le site (Python, gabarits, statiques,
doc) dans web/ (web/README.md). Serveur Debian 13.

## Décisions
- Zone : France + ~100 km. Horizon : J+5 à J+7.
- Phase 1 : AROME(+ENS), ARPEGE(+PEARP), IFS(+ENS), ICON-D2(+EPS)
  (à la place d'ICON-EU, mis de côté le 2026-12-05 ; domaine partiel :
  nord, est et centre de la France, +48 h ; exclu à < 20 km du bord),
  GFS(+GEFS) ajoutés le 2026-12-06 pour J+4 à J+7 (AWS NOAA, 4 runs,
  +204 h ; lcc GEFS en 0,5° moyennée, gardée dans la distance).
  Phase 2 : AIFS. Phase 3 : ICON-CH.
- AROME en 0,01° ; runs 0/3/6/12/18z ; AROME-ENS 3/9/15/21z.
- Stockage : un Zarr par modèle/run, deux groupes `surface`
  (member,time,lat,lon) et `pressure` (member,time,level,lat,lon).
  Grille native conservée, interpolation au point à la lecture.
  Chunks : ensembles tous membres+toutes échéances sur ~8x8 points.
  AROME déterministe : chunks 1 membre × toutes échéances × 32x32 points, zstd.
  ICON : grille native triangulaire (dimension `cell`, lat/lon par cellule),
  cellules recadrées rangées en courbe en Z (1024 par chunk, 64 en ensemble).
- Cumuls convertis en « par pas » et unités normalisées à l'ingestion.
- Correction d'altitude à la lecture (MNT vs orographie du modèle).
- Clusters (docs/clusters.md) : à la demande, par point, avec cache ;
  tubing d'Atger pondéré, vecteur fixe de variables présentes chez tous
  les modèles : t2m (corrigée d'altitude), précipitations (cumul 3 h,
  transformées), vent (u,v), nébulosité basse (`lcc`). Variable absente
  d'un modèle (`tcc`…) : hors distance, sans imputation, moyennée par
  cluster sur les modèles qui l'ont. Humidité, pression, rafales :
  stockées mais hors distance.
- Poids : un poids par famille (déterministe + son ensemble,
  config/clusters.yml) ; dans le tubing, poids par membre = poids_famille /
  membres de la famille (AROME 1/26, ARPEGE 1/36, IFS 1/51), avec
  décroissance en fin de portée. Moyennes de cluster seulement (jamais le
  tubing ni les probabilités) : config/means.yml, commun aux deux moteurs
  (deterministic_boost 3, interpolated_weight, family_weights arome 3,
  icon 3, arpege 2, ifs 1, variable_weights par modèle ou famille : lcc
  icon 3).
- Run précédent de chaque modèle dans les clusters (tubing et moyennes) :
  facteur d'âge 0,5^(âge/12 h), poids de famille inchangé (réparti au
  prorata), section `previous_run` de config/clusters.yml. Route clusters :
  `detail=true` = une ligne par valeur (modèle, run, membre, valeur brute
  sans correction d'altitude, poids) ; défaut sans détail.

## Conventions
Code et commentaires en anglais, documentation en français.
Tests avec pytest, lint avec ruff. Pas de secret dans le dépôt.

## À ne pas faire
Ne pas lire de GRIB à la requête. Ne pas committer de données
(GRIB, Zarr). Ne pas toucher à la production sans demande explicite.
