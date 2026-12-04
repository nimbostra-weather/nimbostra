# Ingestion PEARP (prévision d'ensemble ARPEGE, EURAT01 0,1°)

Chaîne PEARP en deux étapes : téléchargement **partiel** des fichiers publics,
en ne gardant que les champs utiles (`ingest.pearp_fetch`), puis conversion en
Zarr ensemble (profil `pearp` de `ingest.mf_paquets_zarr`).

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

Journal : une ligne par fichier terminé et, chaque minute, une ligne de
progression (fichiers faits sur le total, Go lus, requêtes et débit en
requêtes/s, réponses 429/503). Les requêtes HTTP une à une ne sont pas
journalisées (`httpx` et `httpcore` au niveau WARNING).

## Champs retenus

| Champ (eccodes) | Codes GRIB2 | Remarque |
|-----------------|-------------|----------|
| 2t, 2r | 0.0.0 et 0.1.1, 103/2 m | |
| 10u, 10v | 0.2.2 et 0.2.3, 103/10 m | |
| max_10efg, max_10nfg | 0.2.23 et 0.2.24, 103/10 m, maximum | sur le pas : 1 h jusqu'à +48 h, puis 3 h |
| crr, lsrr | 0.1.76 et 0.1.77, sol, cumul depuis le run | pluie convective et grande échelle |
| csfwe, lsfwe | 0.1.55 et 0.1.56, sol, cumul depuis le run | neige convective et grande échelle |
| lcc, mcc, hcc | 0.6.3, 0.6.4, 0.6.5, sol | |
| sp, prmsl | 0.3.0 (sol) et 0.3.1 (niveau de la mer) | |
| CAPE_INS | 0.7.6, sol | |

Les codes viennent des tables WMO. `calibrate` les a confirmés le 2026-12-01
sur le fichier +06 h du run 30/11 12z : les 16 champs sont trouvés pour les
35 membres.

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

## Conversion en Zarr

`python -m ingest.mf_paquets_convert convert --model pearp --keep 2` écrit
`$DATA_DIR/pearp/<run>.zarr` au format commun (groupe `surface`, dimensions
member × time × lat × lon), découpé sur la France + ~100 km.

- Membres 0 (contrôle) à 34, d'après la clé GRIB `number`. Chunks : 35 membres
  × 67 échéances × 8 × 8 points, zstd.
- Échéances : 0 à 48 h toutes les heures, puis toutes les 3 h jusqu'à 102 h.
  Les cumuls et maxima « par pas » couvrent donc 3 h après +48 h.
- Variables stockées : `t2m`, `r2`, `u10`, `v10`, `gust_u10`, `gust_v10`
  (maximum sur le pas), `rain`, `snow` (mm par pas), `lcc`, `mcc`, `hcc` (%),
  `cape`, `sp`, `mslp` (hPa) et `orog`.
- `rain` = `crr` + `lsrr`, `snow` = `csfwe` + `lsfwe` : les parties sont
  additionnées membre par membre puis converties en quantité par pas ; elles
  ne sont pas stockées.
- **Unité trompeuse** : eccodes annonce `crr` et `lsrr` en `kg m**-2 s**-1`
  (ce sont les paramètres « taux de pluie »), avec un traitement statistique
  « cumul » (type 1) sur la plage 0 à l'échéance. Ce sont bien des quantités
  cumulées depuis le début du run, en kg m⁻² (= mm) : la conversion lit
  l'unité sans le `s-1` (`accumulated_units`) et ne multiplie par aucune
  durée. Vérifié le 2026-12-01 avec `scripts/pearp_rain_units.py` sur les
  fichiers +6 h et +12 h du run 01/12 00z, membre 0 : moyenne du domaine de
  `crr` + `lsrr` 0,638 puis 1,256 (rapport 1,97, un taux moyen donnerait ~1),
  15 points sur 386 061 en baisse (bruit d'encodage, ramené à 0 par
  `per_step`), aucun parmi les points à plus de 0,5 mm.
- Pas de nébulosité totale (`tcc`) ni de vitesse de rafale : la lecture de
  point calcule la rafale à partir de ses composantes.
- Orographie : le fichier `constant-eurat01.grib2` d'ARPEGE (même grille),
  donné par `PEARP_CONSTANTS` ou, à défaut, `ARPEGE_CONSTANTS`.
- Mémoire : les champs décodés sont écrits au fil de la lecture dans un
  fichier tampon par variable (`<run>.zarr.spool`, à côté du store, ~3 Go sur
  disque, supprimé à la fin), puis chaque variable est assemblée et écrite à
  son tour. Pic mesuré sur le vrai run 2026-12-03 00z (37 311 champs,
  15 variables, 67 échéances) : **757 Mo de RSS** (~0,65 Go sur un run
  synthétique de même taille). `MemoryMax=3G` dans l'unité est sûr (voir
  « Incident du 2026-12-03 »).
- Le « Mem peak » de `systemctl status` (ou `MemoryPeak`) n'est pas la
  mémoire du processus : il compte toute la mémoire du cgroup, cache de pages
  compris (fichiers GRIB lus, ~11 Go par run, tampon, Zarr écrit). Sur le même
  run, il affichait 13,1 Go avec `MemoryMax=20G`, pour 757 Mo de RSS. Ce cache
  est libéré à la demande : sous `MemoryMax=3G`, le noyau le récupère au lieu
  de tuer le processus. Pour mesurer le vrai pic, lire le RSS, par exemple :

  ```bash
  cd src && ../.venv/bin/python -c "
  import resource, subprocess, sys
  subprocess.run([sys.executable, '-m', 'ingest.mf_paquets_convert', 'convert',
                  '--model', 'pearp', '--out', '../data/oomtest'])
  print('pic RSS (Mo):', resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024)"
  rm -rf ../data/oomtest
  ```

  (conversion du dernier run brut dans un dossier jetable, sans `--keep` ;
  pas sous `/tmp`, en tmpfs sur Debian 13, donc en RAM ; adapter `../data`
  au `DATA_DIR` du `.env`).

Exploitation : `deploy/systemd/nimbostra-pearp.service` et `.timer` (toutes
les 10 min, un seul run brut gardé), seuil d'alerte de fraîcheur 24 h ; voir
`docs/exploitation.md`.

## Incident du 2026-12-03 : convert tué par l'OOM killer

Symptôme : `nimbostra-pearp.service` en `failed (Result: oom-kill)`, pic à
20 Go avec `MemoryMax=20G` (après un enlisement en swap avec `MemoryMax=6G`),
et un `<run>.zarr.tmp` partiel dans `$DATA_DIR/pearp`.

Cause : `crop` (`src/ingest/zarr_writer.py`) renvoyait une vue numpy du
champ décodé. Chaque champ recadré gardait donc en vie le champ EURAT01
complet (741 × 521 points, 1,5 Mo) au lieu de 116 × 171 (79 Ko), soit ×19.
Seuls les champs dont l'unité est convertie (t2m, sp, mslp, au moins) étaient
copiés ; les autres (jusqu'à 13 sur 16) restaient des vues. Pour un run (~37 000 champs) : ~46 Go au
lieu des ~3 Go prévus. Ce n'est lié ni à la PR #35 (WCS seulement), ni à
`--keep 2` (simple nettoyage après la conversion), ni à un changement de
profil : le code de conversion n'a pas changé depuis la PR #32. Les runs
convertis avant sont probablement passés grâce au swap (non vérifié).

Correctif : `crop` copie la zone recadrée, et la conversion n'accumule plus
les champs en mémoire (fichier tampon par variable, voir « Mémoire »
ci-dessus). Le test `tests/test_convert_memory.py` mesure le pic avec
`tracemalloc` sur des données synthétiques et échoue avec l'ancien code.

Reconvertir un run resté en `.tmp` (le run brut doit être encore présent ;
le fetch voit « already staged » et ne télécharge rien) :

```bash
sudo systemctl stop nimbostra-pearp.timer
# mettre à jour le code (git pull) dans le clone du serveur, puis :
rm -rf "$DATA_DIR"/pearp/20261203T00Z.zarr.tmp "$DATA_DIR"/pearp/20261203T00Z.zarr.spool
sudo systemctl start nimbostra-pearp.service   # même environnement et mêmes limites que le timer
journalctl -u nimbostra-pearp.service -n 20 --no-pager
systemctl show nimbostra-pearp.service -p MemoryPeak
sudo systemctl start nimbostra-pearp.timer
```

`$DATA_DIR` est celui du `.env`. La conversion supprime d'elle-même un `.tmp`
ou un `.spool` périmé, mais les effacer avant libère l'espace tout de suite.
Si un drop-in a relevé la limite (`MemoryMax=20G`), le ramener à la valeur de
l'unité : `sudo systemctl edit nimbostra-pearp.service`.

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
