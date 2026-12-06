# Ingestion GFS 0,25° (NOAA open data)

GFS passe par `ingest.noaa_fetch` (téléchargement par requêtes Range) puis par
la conversion commune `ingest.mf_paquets_convert --model gfs` (Zarr). Le
dossier de staging a le même format que celui de l'API Paquets. La lecture
d'un point, l'API et les clusters sont communs
(`/v1/forecast/point?model=gfs`). Aucune clé ni aucun compte n'est nécessaire.

GEFS (ensemble, 31 membres) : `docs/ingestion-gefs.md`.

## Source

Vérifié le 2026-12-06 sur les listings et les index réels du run 12z, sur la
page du registre AWS Open Data (NODD) et sur l'avis NWS SCN 21-32.

- Miroirs, dans l'ordre d'essai par défaut (`NOAA_SOURCES=aws,google`) :
  - AWS `https://noaa-gfs-bdp-pds.s3.amazonaws.com` (us-east-1), sans clé,
    sans quota annoncé, `Range` accepté, 404 pour un fichier absent ;
  - Google `https://storage.googleapis.com/global-forecast-system` : mêmes
    fichiers et index.
  - NOMADS n'est pas utilisé : son `grib_filter` recadre côté serveur, mais
    la limite est de 120 requêtes par minute et par IP, et une IP qui la
    dépasse est bloquée.
- Fichier d'une échéance :
  `{racine}/gfs.20261206/12/atmos/gfs.t12z.pgrb2.0p25.f024`, avec son index
  texte `….f024.idx` : une ligne par message,
  `n:offset:d=2026120612:VAR:niveau:échéance:`. Un message s'arrête où le
  suivant commence ; le dernier va jusqu'à la fin du fichier (Range ouvert).
- 4 runs par jour (00, 06, 12, 18z), tous jusqu'à +384 h : pas horaire jusqu'à
  +120 h, puis 3 h. Nimbostra s'arrête à +204 h, pour couvrir J+7 entier
  depuis n'importe quel run, soit **149 échéances**.
- Publication (run 12z du 06/12) : +0 h à 15:33 UTC (+3 h 33), +192 h à
  16:33 UTC, +384 h à 17:18 UTC. Un run est jugé publié quand l'index de
  +204 h existe.
- Licence : données ouvertes NOAA, libres d'usage ; la NOAA demande d'être
  citée et interdit de présenter des données modifiées comme les données
  d'origine ou de laisser croire à son soutien.
- GFSv17 (C1152, ~9 km) est annoncé pour fin 2027 avec des changements de
  dossiers et de noms de fichiers (PNS 26-29) : les URL sont dans
  `NoaaModel.file_url` seulement.

## Ce qui est téléchargé

Chaque message est un champ **global** (1440 × 721 points). On télécharge les
champs utiles par Range, puis on les recadre sur France + ~100 km (40,5–52 N,
6,5 W–10,5 E, 47 × 69 points) à la conversion.

| | Par échéance | Par run (149 échéances) |
|---|---|---|
| Messages | 11 (orographie à +0 h, pluie après) | ~1 640 |
| Requêtes HTTP | 12 (index compris) | ~1 790 |
| Volume téléchargé | ~8,5 Mo | ~1,3 Go |
| Zarr | | ~10 Mo |

Mesuré le 2026-12-06 depuis un hôte cloud : le run 12z complet en moins de
2 min, la conversion en 23 s. `--keep 1` ne garde que le dernier run brut.

## Pièges des index NCEP

- **Doublons** : `APCP` apparaît deux fois, en cumul depuis le début du run
  (`0-N hour acc fcst`) et en cumul du « seau » de 6 h en cours (`18-24 hour
  acc fcst`, identique au premier au début d'un seau) ; `LCDC` et `TCDC`
  apparaissent en valeur instantanée et en moyenne (`0-N hour ave fcst`).
  Les deux ont le même nom court pour eccodes : on ne télécharge que la
  valeur instantanée et le cumul depuis le début du run, le premier trouvé.
- **Jours** : aux échéances multiples de 24 h, le cumul du run s'écrit en
  jours (`0-2 day acc fcst` à +48 h, `0-5 day acc fcst` à +120 h).
- L'index doit être celui du run demandé (`d=AAAAMMJJHH`), sinon erreur.
- Champs facultatifs (hors distance des clusters) : `GUST`, `PRMSL`, `PRES`,
  `TCDC`, `HGT:500 mb`. S'ils manquent, l'échéance est prise sans eux, avec
  un avertissement. `TMP`, `RH`, `UGRD`, `VGRD`, `APCP`, `LCDC` et
  l'orographie sont obligatoires.

Le débit, les reprises, le repli sur le miroir suivant et sur le run
précédent sont ceux d'IFS (`docs/ingestion-ifs.md`, même client) : 8 requêtes
en parallèle, 20 par seconde au plus (`--workers`, `--rate`).

## Variables

Noms vérifiés sur les fichiers réels du run 2026-12-06 12z
(`mf_paquets_convert inventory --model gfs`).

| Variable | Index NCEP | GRIB (eccodes) | Unité stockée | Remarque |
|----------|-----------|----------------|---------------|----------|
| t2m | TMP:2 m above ground | 2t (K) | °C | |
| r2 | RH:2 m above ground | 2r (%) | % | |
| u10, v10 | UGRD, VGRD:10 m above ground | 10u, 10v | m/s | |
| gust10 | GUST:surface | gust | m/s | rafale **instantanée** à l'échéance, pas un maximum sur le pas |
| precip_total | APCP:surface (cumul du run) | tp (kg m⁻²) | mm par pas | toutes phases ; pas de neige séparée : la lecture compte tout en pluie |
| lcc | LCDC:low cloud layer | lcc (%) | % | instantanée |
| tcc | TCDC:entire atmosphere | tcc (%) | % | instantanée |
| sp, mslp | PRES:surface, PRMSL | sp, prmsl (Pa) | hPa | |
| orog | HGT:surface à +0 h | orog (m) | m | |
| (z500) | HGT:500 mb | gh (gpm) | — | téléchargé, pas encore converti : attend le groupe `pressure` |

Le pas de la pluie suit celui des échéances : 1 h jusqu'à +120 h, 3 h après.

## Commandes

```bash
cd src
python -m ingest.noaa_fetch plan                 # lecture seule : dernier run publié et coût
python -m ingest.noaa_fetch fetch --keep 1
python -m ingest.mf_paquets_convert inventory --model gfs
python -m ingest.mf_paquets_convert convert --model gfs --keep 2
```

Options utiles de `noaa_fetch` : `--sources google`, `--max-lead 24` (essai
court), `--workers`, `--rate`, `-v`.

## Clusters

GFS entre dans la famille `gfs` (`config/clusters.yml`, avec GEFS à venir) et
dans `family_weights` de `config/means.yml` (1, comme IFS). Ajouter `gfs` à
`NIMBOSTRA_MODELS` le fait entrer dans les clusters : tant que GEFS n'est pas
ingéré, GFS seul porte le poids de toute sa famille dans le tubing ; avec
GEFS, 1/32 par membre.

## Attribution

L'API renvoie dans le champ `attribution` de chaque réponse GFS et de
`/v1/models` la source (NOAA/NWS/NCEP), la mention des modifications et le
fait que la NOAA ne les cautionne pas. Le Zarr porte `source`, `license` et
`modifications` dans ses attributs.
