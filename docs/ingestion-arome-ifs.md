# Ingestion AROME-IFS 0,025° (API Paquets Météo-France)

AROME-IFS est le modèle AROME (même physique, maille de calcul 1,3 km)
**initialisé et forcé aux limites par IFS** (CEP) au lieu d'ARPEGE. Il passe
par la même chaîne qu'AROME et ARPEGE : `ingest.mf_paquets_fetch` puis
`ingest.mf_paquets_convert`, avec `--model arome-ifs`. La lecture d'un point
et l'API sont communes (`/v1/forecast/point?model=arome-ifs`).

Dans les clusters, AROME-IFS appartient à la famille AROME comme second
déterministe (`config/clusters.yml`, voir `docs/clusters.md`).

## Abonnement

Sur le portail Météo-France, souscrire l'API **« PaquetAROMEIFS »**
(`https://portail-api.meteofrance.fr/web/fr/api/PaquetAROMEIFS`) sur la même
application que les autres paquets. Le WCS AROME-IFS (API AROME) est un autre
abonnement, inutile ici.

## Source

- Base : `https://public-api.meteofrance.fr/previnum/DPPaquetAROMEIFS/v1/models/AROMEIFS/grids/0.025`.
- Catalogue : `/packages` (11 paquets : SP1–SP3, IP1–IP5, HP1–HP3), puis
  `/packages/{paquet}` (runs) et `/packages/{paquet}?referencetime=…` (fichiers).
  Les liens du catalogue n'ont pas le segment `/v1` : le client le remet.
- Téléchargement :
  `/packages/{paquet}/productAROIFS?referencetime=2026-12-05T12:00:00Z&time=00H06H&format=grib2`.
- Grille EURW1S40 : 0,025°, 1121 × 717 points, 55,4–37,5 N, 12 W–16 E
  (`regular_ll`). Recadrée à l'ingestion sur France + ~100 km.
- Runs 0, 6, 12 et 18 UTC ; environ 3 jours de runs dans le catalogue.
- Un fichier regroupe 6 échéances horaires : 9 fichiers par paquet,
  `00H06H`, `07H12H`, … `43H48H`, `49H51H`, soit jusqu'à +51 h (vérifié sur
  le run 06z du 2026-12-05). Le client attend ces 9 fichiers avant de prendre
  un run.
- Publication tardive, environ 6 h 30 après l'heure du run : premiers
  fichiers du run 06z du 2026-12-05 à 12:34Z, du run 12z à 18:33Z (AROME :
  environ 3 h). Un run publié a donc déjà 7 h ; il en a environ 13 juste
  avant le suivant.
- Quota : 100 requêtes par minute (fiche data.gouv « API Paquet AROME IFS »).
- Licence Ouverte Etalab 2.0, source « Météo-France ».

Sources : swagger « PaquetAROMEIFS » du portail (fourni le 2026-12-05), sonde
`scripts/probe_arome_ifs.py` sur le run du 2026-12-05 12z, page Confluence
Météo-France « Ouverture d'une nouvelle ressource AROME IFS dans l'API AROME ».

## Paquets récupérés

| Paquet | Fichiers par run | Taille d'un fichier de 6 h | Contenu utile |
|--------|------------------|----------------------------|---------------|
| SP1 | 9 | 57 Mo | t2m, r2, u10, v10, rafales (vitesse et composantes), prmsl, tp, tsnowp, tgrp, **nébulosité totale** |
| SP2 | 9 | 44 Mo | d2m, sp, lcc, mcc, hcc, CAPE, tirf, **orographie** (`h` à +0 h) |

Environ 0,9 Go par run (18 appels). SP3 (flux et rayonnement) n'est pas
téléchargé : l'orographie est dans SP2.

## Variables

Comme AROME, plus `precip_total` (`tp`), `gust10` (`max_i10fg`), `d2m` et
`tcc`. La nébulosité totale est le paramètre WMO 0/6/1, que eccodes 2.50 ne
nomme pas (`shortName` « unknown », unités « unknown ») : la conversion le lit
sous le nom `d0c6n1` et le stocke en %, comme `lcc` (même fichier de
paramètres Météo-France). Échéances : de +1 h, comme les autres nébulosités.

Non conservés : vitesse et direction du vent à 10 m (recalculées), `2sh`,
`blh`, `max_2t`/`min_2t`, température de surface `t`, `ssrd`, et deux
paramètres sans nom (0/1/6 cumulé dans SP3, 0/1/64 instantané).

## Utilisation

```bash
cd src
python -m ingest.mf_paquets_fetch plan --model arome-ifs      # lecture seule
python -m ingest.mf_paquets_fetch fetch --model arome-ifs --keep 2
python -m ingest.mf_paquets_convert inventory --model arome-ifs
python -m ingest.mf_paquets_convert convert --model arome-ifs --keep 2
```

Unités systemd : `nimbostra-arome-ifs.service` / `.timer` (toutes les
10 min, à :01). Ajouter `arome-ifs` à `NIMBOSTRA_MODELS` pour le servir et le
surveiller. Seuil de fraîcheur : 16 h (`ALERT_MAX_AGE_HOURS_AROME_IFS` pour le
changer) : ~13 h en régime normal, plus la marge du téléchargement ; un run
manqué déclenche l'alerte.

## Jeton partagé

Comme AROME, ARPEGE et AROME-PE, la chaîne utilise `METEOFRANCE_APPLICATION_ID` :
chaque nouveau jeton invalide les autres, qui se renouvellent au 401 suivant
(voir `docs/ingestion-arome-pe.md`).
