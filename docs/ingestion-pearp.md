# Ingestion PEARP (prévision d'ensemble ARPEGE, EURAT01 0,1°)

Étape 1 de la chaîne PEARP : téléchargement **partiel** des fichiers publics,
en ne gardant que les champs utiles. La conversion en Zarr ensemble vient dans
la tranche suivante (profil `pearp` de `ingest.mf_paquets_zarr`).

## Choix

Choix de Lionel du 2026-12-01 :

- extraction partielle (requêtes HTTP `Range`) plutôt que téléchargement complet ;
- 2 runs par jour pour l'instant, 00z et 12z ;
- échéances horaires jusqu'à +48 h, puis toutes les 3 h jusqu'à +102 h (67 fichiers) ;
- pluie = `crr` + `lsrr`, neige = `csfwe` + `lsfwe`, rafale = maximum sur le pas.

## Source

- Bucket public, sans clé ni quota annoncé :
  `https://meteofrance-pe.s3.rbx.io.cloud.ovh.net/prod/data/arpege/eurat01/{YYYYMMDDHHMM}/arpege_eurat01_{YYYYMMDDHHMM}_{HH}:00.grib`
  (lien donné par le jeu data.gouv « PE Arpege EURAT01 », où les fichiers
  s'appellent `pearp_eurat01_…`). Liste S3 (`ListObjectsV2`) autorisée,
  `Accept-Ranges: bytes`.
- Un fichier par échéance (0 à 102 h) contenant les **35 membres** (contrôle 0
  et 34 perturbés), en blocs contigus d'environ 134 messages. **L'ordre des
  messages change d'un membre à l'autre.** Pas de fichier d'index.
- Grille 741 × 521 (0,1°, 20–72 N, 32 W–42 E). Environ 1,5 Go par fichier
  (0,96 Go à +0 h). Après +48 h, les heures intermédiaires ne pèsent que
  ~35 Mo : elles ne sont pas lues.
- Rétention : environ 2,5 jours (le 2026-12-01 à 14 h UTC, le plus ancien run
  listé était le 29/11 06z). Un run non récupéré dans ce délai est perdu.
- Publication : le fichier +06 h du run 30/11 12z datait de 15:10 UTC.
- Licence Ouverte Etalab 2.0, source « Météo-France ».

Mesures de Lionel (2026-11-30 et 2026-12-01, fichier +06 h du run 30/11 12z) :
4 690 messages, 1,61 Go ; téléchargement complet en 59 s (~27 Mo/s) ; lecture
d'un en-tête en 23 ms (médiane), 108 ms (95e centile).

## Méthode

1. Liste S3 du run : un run est publié quand ses 67 fichiers sont listés.
2. Pour chaque fichier, **parcours des en-têtes** : une requête `Range` de
   1 Ko par message. Les sections 0 à 4 du GRIB2 donnent la longueur du
   message (donc la position du suivant), le paramètre, le niveau, le membre
   et la plage de temps (`src/ingest/grib2_header.py`, sans eccodes). Ce
   parcours est forcément séquentiel dans un fichier ; 12 fichiers sont
   parcourus en parallèle, sous un plafond global de 250 requêtes/s.
3. Sélection des 16 champs de `PEARP_FIELDS` (`src/ingest/pearp.py`) ; un
   champ absent pour un membre fait échouer le fichier.
4. Téléchargement des messages retenus par plages contiguës (les trous de
   moins de 256 Ko sont lus avec), vérification `GRIB`…`7777` de chaque message.
5. Écriture de `$RAW_DIR/pearp/<run>/EURAT01/<HHH>H.grib2` (`.part` puis
   renommage) et, quand les 67 fichiers sont là, `manifest.json` au format
   des paquets.

Un 429 ou 503 ralentit tous les fils (×0,7) et met en pause ; relancer la
commande reprend là où elle s'était arrêtée (fichiers déjà écrits sautés).

## Champs retenus

| Champ (eccodes) | Codes GRIB2 | Remarque |
|-----------------|-------------|----------|
| 2t, 2r | 0.0.0 et 0.1.1, 103/2 m | |
| 10u, 10v | 0.2.2 et 0.2.3, 103/10 m | |
| max_10efg, max_10nfg | 0.2.23 et 0.2.24, 103/10 m, maximum | sur le pas : 1 h jusqu'à +48 h, puis 3 h |
| crr, lsrr | 0.1.76 et 0.1.77, sol, cumul depuis le run | pluie convective et grande échelle |
| csfwe, lsfwe | 0.1.55 et 0.1.56, sol, cumul depuis le run | neige convective et grande échelle |
| lcc, mcc, hcc | 0.6.3, 0.6.4, 0.6.5, sol | **codes à vérifier** |
| sp, prmsl | 0.3.0 (sol) et 0.3.1 (niveau de la mer) | |
| CAPE_INS | 0.7.6, sol | **code local Météo-France à vérifier** |

Les codes viennent des tables WMO. Ceux des nébulosités et de la CAPE peuvent
être des codes locaux Météo-France : les vérifier avec `calibrate` sur un
fichier entier téléchargé à la main (voir ci-dessous) avant le premier `fetch`.

## Utilisation

```bash
cd src
# Vérifier la table des champs sur un fichier entier (ici +06 h)
python -m ingest.pearp_fetch calibrate ~/pearp-probe/pearp_06.grib --lead 6
# Runs présents dans le bucket (lecture seule)
python -m ingest.pearp_fetch plan
# Récupérer le dernier run 00z ou 12z complet, garder 2 runs bruts
python -m ingest.pearp_fetch fetch --keep 2
```

`calibrate` affiche, pour chaque produit du fichier, les clés eccodes, la
signature lue par le parcours d'en-têtes et le champ retenu, puis dit si les
16 champs sont trouvés pour les 35 membres. Codes de sortie de `fetch` : 0 si
le run est complet ou s'il n'y a rien de nouveau, 1 sinon.

## Budget par run (estimation)

| | Par gros fichier | Par run (67 fichiers) |
|---|---|---|
| Messages parcourus | ~4 700 | ~315 000 requêtes d'en-tête |
| Messages retenus | 560 (16 × 35) | ~37 000 |
| Plages téléchargées | ~350 | ~23 000 requêtes |
| Volume | ~160 Mo | ~11 Go (au lieu de ~150 Go) |
| Durée | ~170 s de parcours | ~20 min avec 12 fichiers en parallèle |

Le nombre de requêtes est élevé (~340 000 par run) : si le bucket se met à
répondre 429 ou 503, réduire `--workers`.
