# Ingestion GEFS (NOAA open data, 31 membres)

GEFS passe par `ingest.noaa_fetch --model gefs` (même client que GFS, voir
`docs/ingestion-gfs.md`) puis par la conversion commune
`ingest.mf_paquets_convert --model gefs` (Zarr d'ensemble). La lecture d'un
point, l'API (`member=`) et les clusters sont communs. Aucune clé.

## Source

Vérifié le 2026-12-06 sur les listings et les index réels du run 12z.

- Miroirs (`NOAA_SOURCES=aws,google`) : AWS `https://noaa-gefs-pds.s3.amazonaws.com`
  et Google `https://storage.googleapis.com/gfs-ensemble-forecast-system`.
- **Un fichier par membre et par échéance** :
  `gefs.20261206/12/atmos/pgrb2sp25/gep01.t12z.pgrb2s.0p25.f009` (+ `.idx`).
  `gec00` est le contrôle du GEFS (membre 0 dans le GRIB, « low-res ctl »),
  ce n'est pas GFS : il compte comme un membre. `gep01` à `gep30` sont les
  membres perturbés 1 à 30.
- 4 runs par jour (00, 06, 12, 18z) ; `pgrb2sp25` (0,25°) au pas de 3 h
  jusqu'à +240 h. Nimbostra s'arrête à +204 h : **69 échéances**.
- Publication (run 12z du 06/12) : +0 h à 15:48 UTC (+3 h 48), +240 h à
  17:31 UTC (+5 h 31).
- Licence : celle de GFS (données ouvertes NOAA, citation demandée).

## Produits et champs

| Produit | Grille | Champs pris |
|---------|--------|-------------|
| `pgrb2sp25` | 0,25° | TMP et RH à 2 m, UGRD/VGRD à 10 m, GUST, PRMSL, PRES, APCP, TCDC (nébulosité totale), HGT surface à +0 h |
| `pgrb2bp5` | 0,5° | TCDC « low cloud layer » (nébulosité basse) : **seul produit qui l'a** |

`pgrb2ap5` (z500 à 0,5°) n'est pas encore téléchargé : il le sera avec le
groupe `pressure`.

**Seaux de 6 h** : la pluie (`APCP`) et les deux nébulosités sont un cumul ou
une **moyenne depuis le début du seau de 6 h en cours** (`0-3 hour acc` à
+3 h, `0-6` à +6 h, `6-9` à +9 h, `6-12` à +12 h…). La conversion les ramène
au pas de 3 h : à +6 h, cumul 3-6 h = seau 0-6 − seau 0-3, et moyenne 3-6 h =
(6 × moyenne 0-6 − 3 × moyenne 0-3) / 3. Les écarts d'arrondi peuvent donner
un peu plus de 100 % : les nébulosités sont plafonnées à 100. Aucune
nébulosité à +0 h.

**Nébulosité basse** : moyenne sur le pas (et non valeur instantanée comme
chez les autres modèles), sur la grille 0,5°, ramenée par interpolation
bilinéaire sur la grille 0,25° du reste du run. Elle est plus lisse que
celle des autres modèles ; elle reste dans la distance des clusters (choix de
Lionel, 2026-12-06), sinon `lcc` sortirait de la distance pour tous les
modèles dès que GEFS est présent.

## Ce qui est téléchargé

| | Par échéance | Par run (69 échéances) |
|---|---|---|
| Fichiers | 62 (31 membres × 2 produits) | ~4 280 |
| Requêtes HTTP | ~370 (index compris) | ~25 700 |
| Volume | ~180 Mo | ~12,5 Go |
| Zarr | | ~150 Mo |

Mesuré le 2026-12-06 depuis un hôte cloud jusqu'à +72 h (25 échéances) :
4,5 Go et 9 238 requêtes en 3 min 05, sans aucun 503, soit environ 8 à 9 min
pour un run complet à 50 requêtes par seconde (8 fichiers en parallèle, 4
requêtes par fichier). Conversion : 1 min 56 pour ces 25 échéances (~5 min
pour un run complet), Zarr de 55 Mo. `--keep 1` ne garde que le dernier run
brut (~12,5 Go).

## Variables

| Variable | GRIB (eccodes) | Unité stockée | Remarque |
|----------|----------------|---------------|----------|
| t2m, r2 | 2t, 2r | °C, % | |
| u10, v10 | 10u, 10v | m/s | |
| gust10 | gust | m/s | instantanée, comme GFS |
| precip_total | tp (seau 6 h) | mm par pas de 3 h | toutes phases |
| tcc | tcc, `atmosphere` (moyenne) | % | moyenne sur le pas |
| lcc | tcc, `lowCloudLayer` (moyenne, 0,5°) | % | moyenne sur le pas, interpolée |
| sp, mslp | sp, prmsl | hPa | |
| orog | orog à +0 h | m | |

## Commandes

```bash
cd src
python -m ingest.noaa_fetch plan --model gefs
python -m ingest.noaa_fetch fetch --model gefs --keep 1
python -m ingest.mf_paquets_convert inventory --model gefs
python -m ingest.mf_paquets_convert convert --model gefs --keep 2
```

## Clusters

Famille `gfs` : GFS + 31 membres GEFS, 1/32 par membre dans le tubing.
Ajouter `gefs` à `NIMBOSTRA_MODELS` une fois le premier run converti.
