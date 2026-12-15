# Ingestion IFS-ENS 0,25° (ECMWF open data)

L'ensemble IFS passe par la même chaîne qu'IFS déterministe
(`docs/ingestion-ifs.md`) : `ingest.ecmwf_fetch --model ifs-ens` puis
`ingest.mf_paquets_convert --model ifs-ens`. Aucune clé n'est nécessaire.

## Choix

Choix de Lionel du 2026-11-27 :

- 0,25°, runs 00z et 12z seulement ;
- 51 membres : les 50 membres perturbés de `enfo ef` et le contrôle `oper fc`
  à 0,25°, qui devient le membre 0 ;
- pas de niveaux de pression pour l'instant ;
- les clusters porteront sur l'ENS seul : le contrôle est déjà le membre 0,
  IFS 0,1° ne sera pas compté une deuxième fois.

## Source

Mêmes miroirs et même ordre d'essai qu'IFS (`ECMWF_SOURCES=ecmwf,google,aws`).
Pour chaque échéance, deux fichiers sont lus :

| Partie | Fichier | Contenu |
|--------|---------|---------|
| `members` | `…/ifs/0p25/enfo/20261130000000-24h-enfo-ef.grib2` | 50 membres `pf` (clé `number` 1 à 50 dans l'index), ni contrôle ni orographie |
| `control` | `…/ifs/0p25/oper/20261130000000-24h-oper-fc.grib2` | contrôle, et orographie (`z`) à +0 h |

Échéances : 0 à 144 h par 3 h, puis 150 à 204 h par 6 h, soit 59 échéances
(+168 h jusqu'au 2026-12-15 ; étendu à +204 h, choix de Lionel, pour que
J+7 ait IFS-ENS à côté de GFS/GEFS dans les clusters, y compris avec le run
12z de la veille, servi le matin tant que le 00z n'est pas publié). L'open data va
jusqu'à +360 h par 6 h pour les runs 00z et 12z.
Le run 00z est complet vers 08:00 UTC, le 12z vers 20:00 UTC (mesure sur
AWS du 2026-11-27). Un run est jugé publié quand l'index `enfo` de sa
dernière échéance existe : le contrôle est publié avant.

## Volumes

Les messages sont globaux (1440 × 721 points) et rangés sans ordre utile :
une requête Range par message, recadrage sur la France à la conversion.

| | Par échéance | Par run (59 échéances) |
|---|---|---|
| Messages | 561 (550 membres + 11 contrôle) | ~33 100 |
| Requêtes HTTP | 563 (deux index compris) | ~33 200 |
| Volume téléchargé | ~240 Mo | ~14,2 Go |
| Zarr (France, 51 membres) | | ~225 Mo |

Estimation de l'extension à +204 h (6 échéances de plus, +11 %) à partir
des mesures à 53 échéances : ~+3 400 requêtes, ~+1,4 Go téléchargé, ~+23 Mo
de Zarr par run, ~+1,5 min de fetch à 40 req/s (~14 min en tout). À confirmer sur le premier
run réel (`du -sh` du Zarr, durée dans le journal).

Essai réel du 2026-11-30 (run 00z, +0 et +3 h, depuis Google) : 1 123
messages, 0,48 Go en 30 s à ~37 req/s, aucun 503 ; conversion en 17 s.
Pour un run complet, compter environ 13 min de téléchargement à 40 req/s et
8 min de conversion. Depuis le serveur, data.ecmwf.int a tenu 83 req/s sans
503 (2026-11-30) ; 40 req/s, 8 fils, reste raisonnable pour un service
partagé (`--rate`, `--workers` pour changer).

Le staging garde les GRIB tels quels :
`$RAW_DIR/ifs-ens/20261130T00Z/members/024H.grib2`,
`…/control/024H.grib2` et `manifest.json`. L'unité systemd n'en garde qu'un
run (`--keep 1`) : pendant le téléchargement du suivant, deux runs coexistent
(~26 Go).

## Zarr

Même groupe `surface` et mêmes variables qu'IFS (`docs/ingestion-ifs.md`,
rafales comprises), avec :

- l'axe `member` = numéros GRIB `number` : 0 (contrôle), puis 1 à 50 ;
- des chunks de 51 membres × toutes les échéances × 8 × 8 points (zstd),
  pour lire tous les membres d'un point en un seul chunk ;
- les cumuls (`tp`, `sf`) convertis en « par pas » membre par membre ;
- un trou signalé dès qu'un membre manque à une échéance.

## Lecture et API

`ifs-ens` est servi par l'API (attribution ECMWF) une fois ajouté à
`NIMBOSTRA_MODELS` : `/v1/raw/ifs-ens/point` et
`/v1/forecast/point?model=ifs-ens` renvoient les 51 membres, ou un seul avec
`member=` (0 = contrôle). Voir « Ensembles » dans `docs/api.md`.

## Commandes

```bash
cd src
python -m ingest.ecmwf_fetch plan --model ifs-ens               # lecture seule
python -m ingest.ecmwf_fetch fetch --model ifs-ens --max-lead 3 # essai court, ~0,5 Go
python -m ingest.ecmwf_fetch fetch --model ifs-ens --keep 1
python -m ingest.mf_paquets_convert convert --model ifs-ens --keep 2
```

## Surveillance

Deux runs par jour, publiés environ 8 h après l'heure du run : juste avant le
run suivant, le dernier a près de 20 h. Le seuil d'alerte d'IFS-ENS est donc
d'au moins 24 h (`ALERT_MAX_AGE_HOURS_IFS_ENS` pour le changer).
