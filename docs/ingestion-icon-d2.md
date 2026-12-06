# Ingestion ICON-D2 et ICON-D2-EPS (DWD open data, grille native)

ICON-D2 passe par `ingest.icon_fetch` (téléchargement fichier par fichier
depuis le flux « v1 » du DWD) puis par `ingest.icon_convert` (Zarr sur la
grille native). Aucune clé ni aucun compte n'est nécessaire.

La lecture d'un point sur la grille native est décrite dans
`docs/lecture-point.md`. Une fois le premier run converti, ajouter `icon-d2`
à `NIMBOSTRA_MODELS` : l'API le sert (`/v1/raw/icon-d2/point`,
`/v1/forecast/point?model=icon-d2`), `/v1/health` le surveille (alerte au-delà
de 12 h, 8 runs par jour) et les clusters le prennent dans la famille
`icon` de `config/clusters.yml`. Unités systemd : `nimbostra-icon-d2.service`
et `.timer` (`docs/exploitation.md`).

## Source

Vérifié le 2026-12-05 (reformatters #1007, open-meteo #2160, et sondes
`probe_icon_d2.py` lancées sur le serveur le même jour) :

- Fichier : `https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/<PARAM>/r/2026-12-05T12%3A00/s/PT021H00M.grib2`.
  Un message GRIB par fichier, non compressé (plus de `.bz2`), empaquetage
  CCSDS, ~0,1 à 0,8 Mo. Les listings de répertoires existent mais les noms
  sont prévisibles : le client ne les lit pas.
- Grille native triangulaire seulement depuis le 1/12/2026 (l'ancien flux
  lat-lon est arrêté) : grille 47, R19B07, 542 040 cellules (~2,2 km),
  `uuidOfHGrid` c6b12daa91ad64045b26c1b6452a2a20. Coordonnées des centres :
  paramètres `CLAT`/`CLON` à +0 h ; orographie : `HSURF`.
- 8 runs par jour (00, 03, …, 21 UTC), tous jusqu'à +48 h, fichiers horaires
  (les précipitations existent aussi au quart d'heure : seuls les fichiers
  horaires sont pris). Un run est publié en ~1 h à partir de ~+45 min.
  Rétention ~24 h.
- Licence CC BY 4.0, mention obligatoire « Quelle: Deutscher Wetterdienst »
  (attributs `license` et `attribution` du Zarr).

## Emprise : la France n'est pas entièrement couverte

Mesuré le 2026-12-05 avec `CLAT`/`CLON` : domaine 43,04–58,16 N,
4,16 W–20,54 E, mais de forme non rectangulaire. Il couvre **54 % de la boîte
France + 100 km** : le bord ouest passe vers 2,2° W à 51° N et vers 0,5° W à
43,5° N, rien n'est couvert au sud de 43° N.

- Hors domaine : Bretagne (Brest, Quimper, Rennes), Nantes, Biarritz,
  Marseille, Perpignan, Corse.
- À moins de 50 km du bord : Bordeaux, Pau, Nice, Montpellier.
- Couverts : Paris, Lille, Strasbourg, Lyon, Clermont, Chamonix, Toulouse.

Choix de Lionel (2026-12-05) : ICON-D2 est exclu pour un point hors domaine
ou à moins de 20 km du bord (zone forcée par le modèle pilote). La distance au
bord de chaque cellule est stockée dans le Zarr (`edge_distance`) ; le
lecteur de point refuse (`OutOfDomain`, réponse 422 de l'API) un point dont la
cellule la plus proche est à moins de 20 km du bord, ou qui n'a aucune
cellule à moins de 5 km (hors domaine ou hors du recadrage France).

## Ce qui est téléchargé

15 paramètres de surface (+ `CLAT`, `CLON`, `HSURF` à +0 h) :

| DWD | Stocké | Unité | Remarque |
|---|---|---|---|
| `T_2M` | `t2m` | °C | |
| `RELHUM_2M` | `r2` | % | |
| `U_10M`, `V_10M` | `u10`, `v10` | m s-1 | |
| `VMAX_10M` | `gust10` | m s-1 | max sur l'heure écoulée |
| `TOT_PREC` | `precip_total` | mm par pas | toutes phases, cumul depuis le début converti par pas |
| `SNOW_GSP` + `SNOW_CON` | `snow` | mm par pas | neige (équivalent en eau), somme grande échelle + convective |
| `CLCL`, `CLCM`, `CLCH`, `CLCT` | `lcc`, `mcc`, `hcc`, `tcc` | % | |
| `PMSL` | `mslp` | hPa | |
| `PS` | `sp` | hPa | |
| `CAPE_ML` | `cape` | J kg-1 | |
| `HSURF` | `orog` | m | statique |

Les cumuls et la rafale n'existent pas à +0 h et n'y sont pas demandés.

| | Par run |
|---|---|
| Fichiers | 3 + 15 × 49 − 4 = 734 |
| Volume téléchargé | ~0,45 Go (estimation sur les tailles de la sonde) |
| Requêtes HTTP | ~750 (plus 15 HEAD pour savoir si le run est complet) |

Staging : `$RAW_DIR/icon-d2/20261205T12Z/<PARAM>/<HHH>H.grib2` et
`manifest.json`, écrit seulement quand tous les fichiers sont là.

## Débit et reprises

- 4 téléchargements en parallèle, 10 requêtes par seconde au plus
  (`--workers`, `--rate`). Le DWD ne publie aucun quota : on reste poli.
- Un run est « publié » quand la dernière échéance (+48 h) de chaque
  paramètre répond à un HEAD. Sinon on prend le run précédent (4 runs
  examinés, `--candidates`).
- 429/503 : pause partagée et ralentissement, 6 essais. 404 : fichier pas
  (encore) publié, le run reste incomplet et sera repris au passage suivant
  (les fichiers déjà là ne sont pas retéléchargés).

## Zarr (grille native recadrée)

Choix de Lionel (2026-12-05) : on garde les cellules natives, sans
regrillage. `$DATA_DIR/icon-d2/20261205T12Z.zarr`, groupe `surface` :

- coordonnées `member` (0), `time` (secondes depuis le run), `cell` (indice
  de la cellule dans la grille DWD), `lat`/`lon` par cellule ;
- seules les cellules dont le centre est dans France + ~100 km
  (40,5–52 N, 6,5 W–10,5 E) sont gardées, rangées selon une courbe en Z :
  1024 cellules consécutives forment une tache compacte (~70 × 70 km), comme
  les 32 × 32 points des autres modèles déterministes ;
- une variable = un tableau (member, time, cell), morceaux de 1 × toutes
  les échéances × 1024 cellules, zstd ;
- `orog` (cell) et `edge_distance` (cell, km jusqu'au bord du domaine,
  précision ~5 km, plafonnée à 100 km). Les cellules sans données (bitmap
  DWD) restent en NaN et comptent comme hors domaine.

Taille mesurée sur le run 18z du 2026-12-05 : 230 Mo de Zarr pour 404 Mo de
GRIB téléchargés.

## Commandes (depuis `src`, venv actif)

```
python -m ingest.icon_fetch plan               # dernier run complet et son coût
python -m ingest.icon_fetch fetch --keep 2     # télécharge (rien si déjà fait)
python -m ingest.icon_convert inventory        # clés GRIB et unités du dernier run
python -m ingest.icon_convert convert --keep 2 # Zarr + latest.json
```

`inventory` sert à vérifier, sur un vrai run, les unités lues par la
conversion : une unité inattendue est une erreur, pas une conversion
silencieuse.

## ICON-D2-EPS (ensemble)

Même chaîne avec `--model icon-d2-eps` (`ingest.icon_fetch`,
`ingest.icon_convert`), unités `nimbostra-icon-d2-eps.service` et `.timer`.

- 20 membres (`e/01` à `e/20` dans l'URL), pas de membre de contrôle : le
  Zarr range les membres 1 à 20 (`member`), l'API les sert tous par défaut.
- Runs 00/06/12/18 seulement (choix de Lionel, 2026-12-05), +48 h horaire.
- `CLAT`/`CLON` n'existent pas dans le flux EPS (404, sonde du 2026-12-05) :
  la grille est celle d'ICON-D2 (même `uuidOfHGrid`), donc `CLAT`, `CLON`
  et `HSURF` sont pris dans le répertoire `icon-d2` du même run. La
  conversion vérifie que chaque champ est bien sur cette grille.
- Les mêmes 15 paramètres qu'ICON-D2, mêmes noms stockés et mêmes unités
  (choix de Lionel, 2026-12-05 : `CLCH` sert notamment à signaler les voiles
  nuageux).
- Staging : `$RAW_DIR/icon-d2-eps/<run>/<PARAM>/e<NN>/<HHH>H.grib2`.
- Zarr : (member, time, cell) avec des morceaux de 20 membres × toutes les
  échéances × 64 cellules (~8 × 8 points comme les autres ensembles),
  même recadrage, `orog` et `edge_distance` que ICON-D2.

| | Par run |
|---|---|
| Fichiers | 3 + 20 × (15 × 49 − 4) = 14 623 |
| Volume téléchargé | ~8,8 Go (~0,6 Mo par fichier, à mesurer) |
| Débit | 8 téléchargements en parallèle, 15 requêtes/s au plus : ~16 min si la bande passante suit |
| Zarr | à mesurer sur le premier run (estimation : 3 à 5 Go) |

Le journal donne une ligne de progression par minute pendant le
téléchargement.
