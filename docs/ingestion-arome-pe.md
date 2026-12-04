# Ingestion AROME-PE (services WCS Météo-France)

Module : `src/ingest/arome_pe.py`, au-dessus du client WCS
(`meteofrance_wcs.py`) et de l'écrivain Zarr (`zarr_writer.py`).

## Source

- API « AROME Prévision d'Ensemble » du portail Météo-France,
  un service WCS par membre : `MF-NWP-HIGHRES-PEARO000-0025-FRANCE-WCS`
  à `...PEARO024...`, grille 0,025°.
- Quota affiché sur data.gouv et sur l'abonnement : 900 requêtes par minute.
  Constaté lors du premier run complet (27-28/11/2026) : environ 30
  `GetCoverage` par minute seulement, avec des 429 même à 1 requête par
  seconde. Cause trouvée le 2026-12-02 : le client baissait son débit à
  chaque 429 et ne profitait plus du quota. Une sonde à plein débit, qui
  s'arrête au premier 429 jusqu'à la minute suivante, a obtenu 4 292 champs
  en 15 min (286 par minute, de 97 à 574 selon la minute), pour 15 refus.
- 25 membres (1 contrôle + 24 perturbés), runs 03, 09, 15 et 21 UTC.
  Échéance maximale 51 h pour 09z et 21z, 45 h pour 03z et 15z (page
  PE-AROME de Meteociel). Le module lit la vraie liste d'échéances par
  `DescribeCoverage` ; ces valeurs ne servent qu'à défaut.
- Seuls les appels unitaires fonctionnent (un membre, une échéance, une
  variable) ; le découpage lat/long est fait côté serveur.

Sources consultées le 2026-11-27 : fiche data.gouv « API Modèle AROME
Prévision d'ensemble », page PE-AROME de Meteociel, code de meteole 0.2.8.

## Variables

Les noms d'indicateurs WCS ne sont pas publiés en dehors de
`GetCapabilities`. Les noms ci-dessous ont été vérifiés sur la liste
renvoyée le 2026-11-27 (run 09z). Le module retient, pour chaque variable,
le premier candidat présent pour le run.
Une variable facultative introuvable est ignorée et notée dans l'attribut
`unresolved` du Zarr ; une variable obligatoire introuvable arrête tout.

| Nom | Indicateur candidat | Unité stockée | Obligatoire |
|-----|---------------------|---------------|-------------|
| t2m | TEMPERATURE__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND (2 m) | °C | oui |
| r2 | RELATIVE_HUMIDITY__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND (2 m) | % | non |
| u10, v10 | U/V_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND (10 m) | m/s | oui |
| gust_u10, gust_v10 | U/V_COMPONENT_OF_WIND_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND (10 m) | m/s | non |
| precip | TOTAL_PRECIPITATION__GROUND_OR_WATER_SURFACE, PT1H de préférence | mm par pas | oui |
| snow | TOTAL_SNOW_PRECIPITATION__GROUND_OR_WATER_SURFACE | mm par pas | non |
| lcc | LOW_CLOUD_COVER__GROUND_OR_WATER_SURFACE | % | oui |
| mslp | PRESSURE__MEAN_SEA_LEVEL | hPa | non |

- AROME-PE ne fournit que la nébulosité basse (`lcc`), pas la totale (`tcc`).
  Les clusters utilisent les deux (décision du 2026-11-27) : la basse est
  importante et mal vue par certains modèles. Pour AROME-PE, `tcc` manque ;
  la façon de traiter ce manque dans la distance reste à décider à l'étape
  des clusters.
- Cumuls : avec l'intervalle PT1H, la valeur est déjà « par pas ». Sans
  intervalle, le cumul depuis le début du run est converti par différence.
  Pas de champ à l'échéance 0 pour les cumuls, les rafales et `lcc`
  (404 constaté le 2026-11-27) : ils ne sont pas demandés.
- Unités converties d'après la clé GRIB `units` (K → °C, Pa → hPa,
  fraction → %, kg/m² → mm). Une unité inconnue arrête la conversion.
- Rafales : seulement en composantes U et V, comme AROME déterministe ;
  la vitesse se calcule à la lecture.
- Orographie : **aucun indicateur** dans le WCS AROME-PE (le géopotentiel
  n'existe qu'en niveaux pression). Elle vient du fichier des champs
  constants de la grille, voir ci-dessous.

## Orographie et masque terre-mer

Source : `constant-eurw1s40.grib2`, fichier Météo-France des champs
constants de la grille EURW1S40 (0,025°, 1121 × 717 points, 37,5–55,4 N,
12 W–16 E), publié dans la documentation de l'API sur le Confluence
de Météo-France et fourni par Lionel le 2026-11-27. Licence Ouverte
Etalab 2.0, mention « Météo-France ».

- Deux messages : `h` (hauteur géométrique, m) et `lsm` (masque
  terre-mer, fraction, stocké en %).
- Recadré sur France + ~100 km, il donne exactement la grille du WCS
  (461 × 681 points, 40,5–52 N, 6,5 W–10,5 E) ; la conversion refuse un
  champ dont la grille diffère.
- Valeurs vérifiées : 4 119 m au plus haut (massif du Mont-Blanc),
  48 m à Paris, 0 en mer, -133 m au plus bas, vers 50,9 N 6,5 E, ce qui
  correspond aux mines de lignite à ciel ouvert de Rhénanie.
- C'est le relief de la grille, commun aux produits 0,025° de Météo-France.
  Il est peut-être un peu plus fin que celui qu'utilise réellement
  AROME-PE à 2,5 km ; pour la correction d'altitude, l'écart reste faible
  devant celui du MNT.

Emplacement sur le serveur (jamais dans le dépôt) :
`$DATA_DIR/static/arome-pe/constant-eurw1s40.grib2`, ou le chemin donné
par `AROME_PE_CONSTANTS` ou `--constants`. Sans ce fichier, la conversion
fonctionne mais le Zarr n'a ni `orog` ni `lsm`.

## Coût d'un run

| Run | Appels |
|-----|--------|
| 09z, 21z (51 h) | 12 875 champs + 0 à 2 métadonnées + 2 sondes |
| 03z, 15z (45 h) | 11 375 champs + 0 à 4 |

Soit environ 43 minutes à 5 requêtes par seconde (réglage par défaut),
22 minutes à 10 par seconde, si le quota de 900 par minute est tenu (à
confirmer sur un run complet avec le client corrigé le 2026-12-02). Au
quota constaté de ~30 par minute, un run complet a pris 6 h 40 (12 875
champs, aucun manquant, Zarr de 8 Go, brut de 6,1 Go).

Runs ingérés : **09z et 21z seulement**, au pas horaire complet (choix du
2026-11-30). Ce sont les deux runs qui vont jusqu'à +51 h, et 4 runs ne
tiennent pas au quota constaté. Sans `--run`, `check`, `plan` et `fetch`
prennent le dernier run 09z ou 21z complet ; `--hours 3,9,15,21` rétablit
les quatre runs. Les rafales en composantes coûtent à elles
seules 2 550 appels par run de 51 h. Le budget par défaut est de 14 000 appels :
au-delà, rien n'est lancé.

## Garde-fous

- Deux sondes (t2m à la dernière échéance, membres 0 et 24) avant un
  run complet : si elles renvoient 404, le run n'est pas encore publié et
  rien d'autre n'est demandé.
- Téléchargement membre par membre : si plus de 20 % des champs d'un
  membre manquent, l'ingestion s'arrête au lieu de brûler le quota.
- Arrêt immédiat sur erreur d'authentification.
- Arrêt propre si plus de 10 % des 300 dernières réponses `GetCoverage`
  sont des 429 : le quota est alors tombé à quelques dizaines d'appels par
  minute. À plein débit, un run sain en compte ~0,4 %. Les champs reçus sont
  gardés, la relance reprend là.
- Une 429 met en pause tous les fils jusqu'à l'heure de reprise donnée par
  le serveur, sinon jusqu'au début de la minute suivante, puis le
  téléchargement repart au même débit (pas de baisse : elle bridait le
  fetch à ~8 champs par minute le 2026-12-01).
- AROME et ARPEGE (API Paquets) utilisent le même identifiant d'application
  et redemandent un token à chaque passage, ce qui invalide celui du fetch
  AROME-PE : le client en redemande un sur le 401 suivant.

## Appels de métadonnées

`GetCapabilities` et `DescribeCoverage` sont limités à part, et bien plus
tôt que `GetCoverage` : le 2026-11-27, 8 refus 429 de suite en 35 s alors que
les champs passaient sans problème. D'où :

- un cache disque dans le dossier brut : `capabilities.xml`, réutilisé tel
  quel pendant 5 minutes ; et `time_axes.json`, qui garde les échéances par
  heure de run (03, 09, 15, 21 UTC), demandées une seule fois ;
- `GetCapabilities` n'est redemandé qu'une fois par jour, et pas dans les
  6 h qui suivent un échec (le 2026-12-04, tous les appels étaient refusés
  pendant des heures alors que `GetCoverage` passait). Entre-temps, les noms
  d'indicateurs viennent de la copie en cache (valable 7 jours ; ils ne
  changent pas d'un run à l'autre) et le run visé est le run attendu : le
  dernier 09z ou 21z vieux d'au moins 3 h. Ce sont les deux sondes
  `GetCoverage` de `fetch` qui disent s'il est publié ;
- sur un 429, des essais rapprochés (1, 2, 4, 8, 16 puis 32 s, sans jamais
  dépasser le début de la minute suivante, où le compteur repart), 15 fois
  au plus (~7 min). Réglables par `--metadata-tries` et
  `--metadata-max-wait`, ou `AROME_PE_METADATA_TRIES` et
  `AROME_PE_METADATA_MAX_WAIT` ;
- en cas d'échec, les échéances par défaut, et un message clair avec le
  code de sortie 1 au lieu d'une trace Python.

## Reprise

```
$RAW_DIR/arome-pe/20261127T09Z/resolution.json
                              /t2m/m000/0003600.grib2
                              /precip/m000/...
```

Relancer `fetch` ne redemande ni `GetCapabilities` ni un champ déjà
présent. Un champ en 404 est redemandé à la relance suivante.

## Exploitation (lancement par un timer)

- `fetch` sort en code 0 quand le run n'est pas encore publié en entier
  (sondes en 404) : c'est le cas normal entre deux runs, sans alerte. Il
  sort en 1 seulement sur un vrai problème (quota épuisé, champs en échec,
  coupe-circuit) et en 2 sur une erreur d'authentification ou une variable
  obligatoire introuvable. Sur un run déjà téléchargé, il ne fait aucun
  appel de champ.
- `fetch` écrit `fetched.json` dans le dossier brut du run une fois tous
  les champs prévus téléchargés. `convert` ne prend que les runs qui ont ce
  fichier : sans lui, le passage du timer qui suit les deux sondes d'un run
  pas encore publié convertirait un run presque vide, puis l'ignorerait
  ensuite comme déjà converti. Sans run complet, `convert` sort en 0.
  Un dossier brut téléchargé avant cette règle n'a pas `fetched.json` :
  relancer `fetch --run <run>` l'écrit sans retélécharger.
- `convert` ignore un run déjà converti : le Zarr est publié de façon
  atomique, donc s'il existe il est complet. `--force` le réécrit (environ
  8 Go d'écriture).
- Unités : `deploy/systemd/nimbostra-arome-pe.service` et `.timer`, toutes
  les 30 min ; systemd ne lance pas un deuxième passage pendant qu'un run
  se télécharge.
- `convert --keep N` garde les N derniers Zarr ; `--keep-raw N` garde les
  N derniers dossiers de GRIB bruts (environ 6 Go chacun). Les fichiers de
  cache (`capabilities.xml`, `time_axes.json`) sont conservés.
- Fraîcheur : avec 2 runs par jour et ~6 h 40 de téléchargement, le dernier
  run publié a jusqu'à ~24 h juste avant le suivant. Le seuil d'alerte de
  `arome-pe` est donc d'au moins 26 h (`ALERT_MAX_AGE_HOURS_AROME_PE` pour
  le changer). L'API ne sert pas encore `arome-pe` : elle ne lit que le
  premier membre d'un ensemble, la lecture de tous les membres viendra avec
  les clusters.

## Utilisation

```bash
cd src
python -m ingest.arome_pe plan --offline            # aucun appel
python -m ingest.arome_pe check                     # 3 appels
python -m ingest.arome_pe fetch --members 0 --max-lead 2   # essai réduit
python -m ingest.arome_pe fetch                     # run complet
python -m ingest.arome_pe convert --keep 2 --keep-raw 1
```

Sortie : `$DATA_DIR/arome-pe/20261127T09Z.zarr` (groupe `surface`,
dimensions `member, time, lat, lon`, chunks tous membres × toutes
échéances × 8 × 8 points ; `orog` et `lsm` en `lat, lon`), puis `latest.json`.
Mémoire : environ 1,6 Go par variable pendant la conversion.

Lecture : ajouter `arome-pe` à `NIMBOSTRA_MODELS`, puis
`/v1/raw/arome-pe/point` ou `/v1/forecast/point?model=arome-pe` (les
25 membres, ou un seul avec `member=`). `precip` y est traité comme le total
de toutes les phases ; la pluie est le reste après la neige. Voir
« Ensembles » dans `docs/api.md`.
