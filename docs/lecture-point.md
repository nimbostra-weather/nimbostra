# Lecture d'un point (AROME, ARPEGE, IFS, ICON-D2)

Code : `src/point/reader.py` (lecture et interpolation) et
`src/point/derived.py` (grandeurs dérivées). Aucune lecture de GRIB :
seuls les chunks Zarr publiés par `ingest.mf_paquets_convert` sont lus, pour
AROME (`$DATA_DIR/arome`) comme pour ARPEGE (`$DATA_DIR/arpege`) et IFS
(`$DATA_DIR/ifs`).

## Étapes

1. **Run à lire** : `RunStore` lit `$DATA_DIR/arome/latest.json` et garde
   en cache les runs ouverts (deux par défaut) : `RunStore.open` renvoie un
   `OpenRun` (groupe `surface`, axes lat/lon/time/member déjà lus, poignées
   et unités des tableaux). Un nouveau run a un nouveau chemin, donc le
   cache ne sert jamais un run périmé ; une requête ne lit plus que les
   chunks de données.
2. **Interpolation** (`read_raw`) : bilinéaire sur la grille native 0,01°
   (ou point le plus proche avec `method="nearest"`). Un coin manquant (NaN)
   est écarté et les poids des autres coins renormalisés ; si les coins
   valides pèsent moins de 25 %, la valeur est absente. Un point hors grille
   lève `OutOfDomain`.

   **Grille native ICON (ICON-D2)** : pas d'axes lat/lon mais une dimension
   `cell` (centres des triangles, ~2,2 km). À l'ouverture du run, les
   cellules sont rangées par case de 0,05° (`point/cells.py`) ; une requête
   ne mesure que les distances aux cellules des cases voisines. Le point est
   la moyenne des 4 cellules les plus proches pondérées par l'inverse du
   carré de la distance (`method="nearest"` : la plus proche seule), lues en
   une sélection orthogonale. `OutOfDomain` si aucune cellule n'est à moins
   de 5 km, ou si la plus proche est à moins de 20 km du bord du domaine
   (`edge_distance`, choix de Lionel du 2026-12-05). La réponse indique
   `grid_distance_km` (point → cellule la plus proche) et `domain_edge_km`.
3. **Altitude cible** (`derive`) : l'altitude donnée (`elevation`, futur
   paramètre `alt=` de l'API), sinon le MNT, sinon l'orographie du modèle
   (pas de correction). La réponse indique `elevation.source` :
   `user`, `dem` ou `model`.
4. **Correction d'altitude** : température −0,0065 K/m × (altitude cible −
   orographie du modèle) ; pression de surface par la formule hypsométrique.
   L'humidité relative est gardée : point de rosée et thermomètre mouillé sont
   recalculés à partir de la température corrigée.

## Grandeurs servies par `derive`

| Nom | Unité | Calcul |
|-----|-------|--------|
| temperature | °C | t2m corrigée de l'altitude |
| humidity | % | r2 ; IFS : déduite de t2m et d2m (Magnus inversée), avant correction d'altitude |
| dewpoint | °C | Magnus (Alduchov et Eskridge 1996) |
| wet_bulb | °C | Stull (2011), précision ~1 °C |
| wind_speed, wind_direction | m/s, ° | à partir de u10, v10 ; direction d'où vient le vent |
| wind_gust | m/s | rafale `gust10` si le modèle la fournit (ARPEGE, IFS, IFS-ENS), sinon hypot des composantes (AROME, AROME-PE) |
| feels_like | °C | refroidissement éolien (JAG/TI) si T ≤ 10 °C, indice de chaleur (Rothfusz) si T ≥ 27 °C et HR ≥ 40 % |
| precipitation, rain, snow, graupel | mm par pas | AROME : somme des phases du modèle ; ARPEGE : `precip_total`, pluie `tirf` (à défaut total − neige) ; IFS, IFS-ENS : `precip_total`, neige `sf`, pluie = total − neige ; AROME-PE : `precip` (total), neige, pluie = total − neige |
| precipitation_type | texte | phase ≥ 80 % du total, sinon `mixed` ; `none` sous 0,1 mm |
| rain_snow_limit | m | **estimation** : altitude où le thermomètre mouillé atteint 1 °C, extrapolé à 6,5 K/km |
| cloud_total | % | tcc, si le modèle la fournit |
| cloud_l, cloud_m, cloud_h | % | lcc, mcc, hcc |
| surface_pressure, pressure_msl | hPa | sp corrigée, prmsl |
| cape | J/kg | |

Ensembles (IFS-ENS, AROME-PE) : `read_raw(..., member=None)` lit tous les
membres (séries membre × échéance) et `derive` calcule chaque membre à part,
avec la même altitude cible (le MNT n'est interrogé qu'une fois).

## Limites connues

- **Limite pluie-neige** : les paquets de surface n'ont pas de profil
  vertical. L'extrapolation est fausse en cas d'inversion ou de lac d'air
  froid en vallée. Une vraie limite demande un paquet en altitude (HP ou IP).
- **Pas de nébulosité totale** dans AROME : seules les couches basse,
  moyenne et haute sont servies.
- **MNT** : Copernicus GLO-90 est un modèle de surface (arbres et
  bâtiments compris), lissé à ~90 m : le Mont-Blanc y culmine à 4 790 m.

## Temps de lecture

Mesuré en local sur un Zarr de 15 variables × 52 échéances, chunks 32 × 32 :
18 ms en médiane et 24 ms au 95e centile par point, dérivés et JSON compris.

Les chunks de toutes les variables sont lus en une seule passe de la boucle
asynchrone de zarr (`point.reader.fetch`, `read_many`) : lire tableau par
tableau coûte un aller-retour vers le fil d'entrées-sorties de zarr par
tableau, et les lectures et décompressions s'enchaînent au lieu de se
recouvrir. Les clusters lisent ainsi tous les modèles d'un coup
(`clusters.engine.read_models`). `fetch` s'appuie sur `zarr.core.sync.sync`,
la fonction interne qu'utilise `Array.__getitem__` : à revérifier lors d'une
montée de version majeure de zarr (les tests de `test_point.py` la
couvrent).

## MNT Copernicus GLO-90

Code : `src/ingest/dem.py`. Construction unique (dépendances optionnelles
`pip install .[dem]`, soit tifffile et imagecodecs) :

```bash
cd src
python -m ingest.dem download   # ~216 tuiles de 1°, ~5 Mo chacune, vers $RAW_DIR/dem
python -m ingest.dem build      # -> $DATA_DIR/dem/glo90.zarr
```

- Source : bucket public `copernicus-dem-90m` (AWS Open Data), liste des
  tuiles dans `tileList.txt`, fichier `<nom>/<nom>.tif`. Pas de tuile en mer :
  altitude 0. Vérifié le 2026-11-27 sur le readme du bucket et une tuile.
- Grille : 3 secondes d'arc (1/1200°), 40–52 N et 7 W–11 E, chunks 300 × 300
  alignés sur les tuiles. Les tuiles au nord de 50° N (800 colonnes) sont
  rééchantillonnées en longitude.
- Lecture : bilinéaire, ~1,5 ms. L'API l'utilise automatiquement si
  `$DATA_DIR/dem/glo90.zarr` existe.
- Contrôle sur une vraie tuile : Chamonix 1 041 m, lac d'Annecy 446 m.
- Licence : Copernicus DEM, gratuite ; citation demandée : « Copernicus
  Digital Elevation Model (DEM) was accessed on DATE from
  https://registry.opendata.aws/copernicus-dem ».
