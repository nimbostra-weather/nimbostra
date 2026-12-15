# Clusters multi-modèles (conception, tranche 1)

Objectif : pour un point, regrouper les membres de tous les modèles
(déterministes et ensembles) en quelques scénarios, avec leur probabilité,
et désigner le **scénario le plus probable** affiché sur le météogramme.

Code : `src/clusters/` (`align.py`, `tubing.py`, `engine.py`, `config.py`,
`bench.py`), paramètres dans `config/clusters.yml` (formation des clusters)
et `config/means.yml` (moyennes), tests dans
`tests/test_clusters.py`. Route d'API : `GET /v1/clusters/point`
(`docs/api.md`, tests dans `tests/test_api_clusters.py`), calcul à la
demande, sans cache Redis (coût mesuré sous 0,1 s par point).

## Décisions déjà prises (rappel)

- Calcul **à la volée par point**, pas de « run » de clusters précalculé sur
  la grille. Cache Redis prévu (clé : cellule, runs, variables, empreinte
  de `clusters.yml` + `means.yml`) ; voir « Mesures » : il n'est peut-être pas nécessaire tout
  de suite.
- Clustering **multivarié**, un seul vecteur par membre, **vecteur fixe** :
  seulement des variables présentes chez tous les modèles. Une variable
  absente d'un modèle est hors distance, sans imputation, et calculée après
  coup par cluster sur les modèles qui la fournissent (« fournie par N
  modèles sur M »).
- Modèles : AROME, ARPEGE, IFS (déterministes), AROME-PE, PEARP, IFS-ENS
  (ensembles). ICON plus tard.
- Poids par **famille** (un déterministe et son ensemble) dans
  `config/clusters.yml` ; dans le tubing, un déterministe pèse comme un
  membre de son ensemble (décision de Lionel, 2026-12-04), décroissance en
  fin de portée.
- Poids plus fort pour les déterministes dans les **moyennes** de cluster
  seulement : `deterministic_boost` (3,0) dans `config/means.yml`, avec les
  poids de famille et par paramètre des moyennes (2026-12-06).

## Algorithme

1. **Lecture** : dernier run de chaque modèle au point, tous les membres
   (`point.reader.read_raw(member=None)`), seulement les variables utiles.
2. **Altitude** : t2m de chaque modèle ramenée à une même altitude cible
   (paramètre, sinon MNT, sinon orographie du modèle le plus fin présent)
   avec −6,5 K/km. Sans cela, en montagne, l'écart d'orographie entre IFS-ENS
   à 0,25° et AROME-PE à 0,025° (plusieurs centaines de mètres) séparerait les
   modèles et non les scénarios.
3. **Alignement temporel** sur une grille commune (ci-dessous).
4. **Vecteur** de chaque membre : variables de distance × échéances,
   normalisées.
5. **Tubing d'Atger** pondéré.
6. **Résumé** : par cluster, moyennes pondérées de toutes les grandeurs
   affichées, probabilité, composition par modèle.

### Alignement temporel

Grille commune : heures multiples de `step_hours` (3 h) en UTC, sur une
fenêtre `[début, fin]`.

| Type | Règle |
|------|-------|
| Instantané (t2m, u10, v10, lcc, tcc) | valeur à l'heure exacte de la grille ; absente si le modèle n'a pas cette échéance (pas d'interpolation temporelle) |
| Précipitations | cumul sur les 3 h qui finissent à l'heure de grille, calculé par différence du cumul depuis le début du run ; une valeur qui suit un NaN couvre les deux pas (convention de `per_step`), ce qui gère PEARP et ARPEGE après +48 h |
| Rafales (hors distance) | maximum des valeurs stockées dans la fenêtre de 3 h |

Pourquoi 3 h : c'est le pas le plus fin commun à tous (IFS et IFS-ENS sont
tri-horaires jusqu'à +144 h, PEARP et ARPEGE après +48 h). Au-delà de
+144 h, IFS et IFS-ENS passent à 6 h : les fenêtres concernées prennent une
grille de 6 h (voir plus bas).

**Couverture d'une fenêtre** (décision de Lionel, 2026-12-05). Un modèle
entre dans une fenêtre s'il en couvre au moins `windows.min_coverage`
(75 %) des pas : un pas est couvert si le modèle a la valeur instantanée à
cette heure et le cumul sur le pas qui s'y termine (pas précédent stocké, ou
début du run). Chaque modèle retenu ou écarté donne sa `coverage`. Les pas
qu'un membre n'a pas sortent de la distance **pour tous les membres** (même
règle qu'avant pour les trous ponctuels) : la distance est une moyenne sur
les pas communs, donc déjà remise à l'échelle de la longueur réellement
comparée. Les moyennes de cluster, elles, utilisent à chaque pas les membres
qui ont une valeur (`sourcing`). La décroissance de poids en fin de portée
se calcule sur la dernière échéance couverte. Le membre 0 d'IFS-ENS n'est
retiré que si IFS est retenu **dans la fenêtre** (IFS 06z/18z s'arrête à
+144 h).

Avant ce changement, un modèle devait couvrir toute la fenêtre : AROME-PE
09z (+51 h) était écarté d'une fenêtre de 48 h ouverte après un run AROME
12z, pour 3 h manquantes.

**Fenêtres par jour** (route API, `cluster_days`, décision de Lionel du
2026-12-05). Un tubing par fenêtre :

| Fenêtre | Début | Fin | Pas |
|---------|-------|-----|-----|
| J à J+1 (`first_until_day: 1`) | run le plus récent + 3 h | minuit local fin de J+1, étendu au pas de 3 h qui contient la dernière heure de la série horaire | 3 h |
| J+2, J+3… jusqu'à J+`until_day` (7) | pas suivant la fin de la fenêtre précédente | minuit local fin du jour | le plus fin de `steps` (3, 6) qui admet les mêmes modèles que le plus grossier |

Seule la première fenêtre porte les séries horaires. Avec les portées
actuelles : J-J+1 les six modèles, J+2 sans AROME/AROME-PE (sauf s'ils
couvrent 75 % du jour), J+4 et au-delà IFS/IFS-ENS seuls (ARPEGE/PEARP
s'arrêtent à +102 h), J+6 souvent IFS-ENS seul au pas de 6 h. Une fenêtre
qu'aucun modèle ne couvre figure dans la réponse avec `error` et
`excluded_models` ; la route ne renvoie `503` que si aucune fenêtre n'a pu
être calculée. Avec `tz=Europe/Paris`, le minuit local (23 h UTC en hiver)
tombe entre deux heures de grille : le pas de 00 UTC (21-24 UTC) ouvre le
jour suivant. Quand une fenêtre de 6 h suit une fenêtre de 3 h, son premier
cumul (18-24 UTC) recouvre de 3 h le dernier de la précédente.

**Défaut connu** : les clusters de deux fenêtres sont indépendants. Le
scénario le plus probable de J+2 n'est pas la suite de celui de J-J+1, et
les séries peuvent sauter à la frontière. Piste (non codée) : relier chaque
cluster d'un jour à celui du jour suivant qui partage le plus de poids de
membres (IFS-ENS est présent dans toutes les fenêtres). Le calcul échéance
par échéance a été écarté (2026-12-05) : clusters bruités, scénario recousu
de membres différents d'un pas à l'autre.

`cluster_point` reste le calcul d'une seule fenêtre (`start`, `end`,
`step`), utilisé par le banc ; sans `start`/`end`, fenêtre par défaut :
run le plus récent + 3 h, durée `window_hours` (48 h).

### Service horaire sur J et J+1

Décision de Lionel (2026-12-04) : **un seul tubing à 3 h avec tous les
modèles**, puis des séries **horaires** par cluster sur la courte échéance.
Les segments horaires avec exclusion puis rattachement des modèles (essai
du 2026-12-03) sont abandonnés.

- **Limite** : de t0 (instant de la requête, arrondi à l'heure suivante)
  jusqu'à minuit à la fin de J + `until_day` (1 par défaut : aujourd'hui et
  demain), puis 3 h à partir de J+2. L'API travaille en **UTC** : par
  défaut, J et minuit sont ceux d'UTC (`hourly.timezone: UTC`).
  `cluster_point(..., tz="Europe/Paris")` prend le fuseau de l'appelant
  (futur paramètre `tz=` de la route) pour que « demain minuit » soit le
  minuit local ; les heures renvoyées restent en UTC et le site les
  convertit. `until_day: 0` = aujourd'hui seulement, `null` = pas de série
  horaire.
- **Membres** : les clusters (appartenance, probabilités) viennent du
  tubing à 3 h ; la série horaire d'un cluster est la moyenne pondérée de
  ses membres à chaque heure.
- **Modèles sans pas horaire** (IFS, IFS-ENS ; pluie d'ARPEGE et PEARP après
  +48 h de leur run) : valeurs **lissées** depuis leur pas de 3 h —
  interpolation linéaire pour les grandeurs instantanées, cumul de 3 h
  réparti également sur ses trois heures pour la pluie (le total est
  conservé), rafale max de la période de 3 h répétée sur chacune de ses
  heures. Une valeur lissée pèse `interpolated_weight` (0,5, `means.yml`) fois une valeur
  horaire native dans la moyenne. Chaque série horaire indique les modèles
  lissés (`smoothed`) et la part du poids qu'ils portent (`smoothed_share`).
- **Fenêtre** : par défaut, la fenêtre du tubing couvre au moins les heures
  servies.
- **Pas de transition** : quand la limite tombe hors de la grille de 3 h
  (minuit de Paris = 23 h UTC l'hiver), la première valeur à 3 h après la
  dernière heure (00 h UTC, pluie de 21 h à 00 h) recouvre en partie les
  dernières heures. Règle simple : le client affiche les heures jusqu'à
  `hourly.times[-1]`, puis les valeurs à 3 h dont l'heure est postérieure ;
  le cumul de pluie de ce premier pas « bâtard » couvre 3 h et non 1 h.
  Accepté par Lionel.

Limites : la distance du tubing est à 3 h, donc deux scénarios qui ne
diffèrent que par le calage horaire d'un front ne sont pas séparés ; et,
tant qu'ICON n'est pas là, la série horaire d'un cluster dominé par
IFS-ENS est surtout du lissage (le `smoothed_share` le montre). Coût mesuré
(synthétique, six modèles) : ~50 ms pour l'alignement horaire, contre
~2 ms avant ; à vectoriser si les mesures réelles le confirment.

### Distance et normalisation

Vecteur fixe proposé : **t2m, pluie sur 3 h, u10, v10, lcc**. `lcc` est
stockée par les six modèles (vérifié dans les profils d'ingestion), elle
peut donc rester dans la distance. `tcc` manque à AROME, AROME-PE, ARPEGE et
PEARP (absente des fichiers réels d'ARPEGE) : hors distance. **Écart avec CLAUDE.md** : il dit « tcc et lcc, toutes
deux avec leur poids plein » ; la décision du 2026-12-03 (vecteur fixe)
écarte tcc. CLAUDE.md est mis à jour en ce sens dans cette tranche.

Normalisation par **échelles fixes** (dans `clusters.yml`) : une différence
de 2 °C, de 1 unité de √(mm/3 h), de 3 m/s par composante de vent ou de
30 % de nébulosité basse compte pour 1. Carré de la distance = **somme sur
les variables** de poids × moyenne sur les échéances valides de
(écart / échelle)². Une distance de 1 = un écart d'une échelle sur une
variable de poids 1, tout au long de la fenêtre (2 °C de t2m, par exemple).
Avantages : unités comparables, distance indépendante de la longueur de la
fenêtre, seuils absolus interprétables, et augmenter le poids d'une
variable ajoute à la distance **sans diluer les autres**. (Jusqu'au
2026-12-04, les variables étaient moyennées entre elles : les distances et
rayons de cette version étaient environ deux fois plus petits.) L'alternative,
normaliser par l'écart-type de l'ensemble du jour, gonfle le bruit quand
la dispersion est quasi nulle (pluie nulle partout).

Poids des variables dans la distance : **pluie 3** (décision de Lionel,
2026-12-04 : la pluie est primordiale), **lcc 2** (idem), t2m 1, vent 0,5
par composante (le vent pèse donc comme une variable). Total des poids : 7,
dont 5 pour pluie et nébulosité basse. Avec la racine carrée et
l'échelle 1, le poids 3 revient à une échelle de 1/√3 ≈ 0,58 √mm : 0,3 mm
contre 0 mm sur 3 h pèse déjà autant que 2 °C d'écart permanent.

**Précipitations totales** (`precip3h`) : toutes phases en équivalent eau
(pluie + neige + graupel), jamais la pluie seule. Selon le modèle :
AROME = tirf + tsnowp + tgrp (pas de total dans les paquets) ; ARPEGE, IFS
et IFS-ENS = tp ; AROME-PE = TOTAL_PRECIPITATION ; PEARP = (crr + lsrr) +
(csfwe + lsfwe), sans graupel (aucun champ graupel dans les fichiers PEARP,
ni dans ARPEGE, IFS et AROME-PE en dehors de leur total). Testé modèle par
modèle. Cumul 3 h transformé par racine carrée (`precip_transform` :
`sqrt`, `log1p` ou `none`), pour qu'une averse de 20 mm n'écrase pas tout
le reste. Une entrée (variable, échéance) où un membre a un NaN est retirée
pour tous (ex. lcc d'AROME-PE absente à +0 h). Une échéance **sèche pour
tous les membres** (moins de `dry_threshold` = 0,1 mm) est aussi retirée
pour la pluie ; si toute la fenêtre est sèche, la pluie sort de la distance
(`dropped: dry for every member`) et le poids 3 ne change rien : par temps
sec (Annecy le 4/12), seuls t2m, vent et lcc décident.

### Pondération

- **Familles** : AROME + AROME-PE, ARPEGE + PEARP, IFS + IFS-ENS, chacune de
  poids 1 (`families`). Un modèle hors famille (ICON plus tard, tant qu'il
  n'est pas déclaré) forme sa propre famille de poids 1.
- Membre : `poids_famille × facteur_portée / membres de la famille dans la
  fenêtre`. Le déterministe compte comme un membre de plus de son ensemble.
- Facteur de portée : 1 tant que la fin de fenêtre est sous 75 % de la
  dernière échéance du modèle, puis baisse linéaire jusqu'à 0,5 à la
  dernière échéance (`range_decay`).
- **Doublon IFS** : le membre 0 d'IFS-ENS est le contrôle IFS, c'est-à-dire
  la même prévision qu'IFS déterministe (à 0,25° au lieu de 0,1°). Il est
  retiré quand IFS est utilisé (`duplicates`).
- `deterministic_boost` (3,0, `means.yml`) multiplie le poids des
  déterministes **dans les moyennes de cluster seulement** (séries 3 h et
  horaires) ; l'appartenance et les probabilités n'en dépendent pas. Les
  autres poids des moyennes sont décrits plus bas (« Poids des moyennes »).

Poids effectifs dans le tubing, six modèles présents, sans décroissance
(testé : `test_family_weights_effective_values`) :

| Famille | Membres | Poids d'un membre | Poids de la famille |
|---------|---------|-------------------|---------------------|
| AROME | AROME + 25 AROME-PE = 26 (27 avec AROME-IFS) | 1/26 ≈ 0,0385 (1/27 ≈ 0,0370) | 1 |
| ARPEGE | ARPEGE + 35 PEARP = 36 | 1/36 ≈ 0,0278 | 1 |
| IFS | IFS + 50 IFS-ENS (contrôle retiré) = 51 | 1/51 ≈ 0,0196 | 1 |
| ICON | ICON-D2 + 20 ICON-D2-EPS = 21 | 1/21 ≈ 0,0476 | 1 |
| GFS | GFS + 31 GEFS (contrôle GEFS compris, ce n'est pas GFS) = 32 | 1/32 ≈ 0,0313 | 1 |

GFS et GEFS sont ingérés depuis le 2026-12-06 (`docs/ingestion-gfs.md`,
`docs/ingestion-gefs.md`). La nébulosité basse de GEFS est une moyenne sur
le pas, à 0,5° : plus lisse que celle des autres modèles, elle reste dans la
distance (sans elle, `lcc` sortirait de la distance pour tous les modèles).

ICON-D2 ne couvre qu'une partie de la France jusqu'à +48 h : hors de son
domaine (ou à moins de 20 km du bord) la famille est absente
(`unavailable_models`), et la règle de couverture des fenêtres l'écarte
au-delà de J+1.

AROME-IFS (AROME initialisé et forcé par IFS, voir `docs/ingestion-arome-ifs.md`)
entre dans la famille AROME comme second déterministe : poids d'un membre
dans le tubing, `deterministic_boost` dans les moyennes comme AROME.

Si une partie d'une famille sort de la fenêtre (AROME-PE au-delà de +45/51 h),
le poids de la famille se répartit sur les membres restants. Si toute une
famille sort, les autres ne sont pas renormalisées (les probabilités sont
des parts du poids présent).

Dans une moyenne de cluster, avec le boost de 3, AROME compte comme trois
membres d'AROME-PE : un déterministe seul dans un cluster de 10 membres de
son ensemble y pèse 23 %.

### Run précédent (ensemble décalé, `previous_run`)

Décision de Lionel (2026-12-06) : le run précédent de **chaque** modèle,
gardé sur disque par `convert --keep 2`, entre aussi dans les clusters,
avec un poids plus faible que le run frais.

- Âge d'un run : heures entre le dernier run du modèle et celui-ci (AROME
  3 h, ARPEGE et ICON-D2-EPS 6 h, PEARP, IFS-ENS et AROME-PE 12 h aujourd'hui).
- Facteur d'âge : `0,5 ** (âge / half_life_hours)`, demi-vie de 12 h
  (`previous_run.half_life_hours` de `config/clusters.yml`, à recalibrer au
  banc) : 0,84 à 3 h, 0,71 à 6 h, 0,5 à 12 h. Le run frais vaut 1.
- **Le poids de la famille ne change pas** : il se répartit entre les membres
  des deux runs au prorata de ces facteurs. Membre :
  `poids_famille × facteur_portée × facteur_âge / Σ facteurs_âge de la famille`.
  Sans run précédent, la somme vaut le nombre de membres : poids d'avant.
  Exemple PEARP + ARPEGE avec les deux runs à 12 h : run frais 1/54, run
  précédent 0,5/54 par membre (famille = 1).
- Ce poids sert au tubing (appartenance, probabilités) **et** aux moyennes
  (où s'ajoutent les facteurs de `means.yml`).
- Doublon IFS : le membre 0 d'IFS-ENS n'est retiré que si IFS **du même run**
  est utilisé (IFS 06z et IFS-ENS 00z ne sont pas la même prévision).
- Lecture : `RunStore.previous()` prend le store `AAAAMMJJTHHZ.zarr` juste
  avant celui de `latest.json` ; un modèle sans run précédent n'en a pas,
  sans erreur. La lecture est faite dans la même passe que les derniers runs
  (mesuré en synthétique, 9 modèles : lecture 42 → 84 ms, calcul 93 → 177 ms).
- Sortie : dans `models` et `excluded_models`, une entrée par run, celle du
  run précédent avec `previous: true`, `age_hours`, `age_factor` ; dans un
  cluster, `by_model` et `sourcing` comptent les deux runs, `members` le run
  frais et `previous_members` le run précédent ; `extreme` porte `run` et
  `previous` s'il vient du run précédent. L'`ETag` dépend des deux runs.
- Le banc compare avec `--no-previous`. Supprimer la section revient aux
  derniers runs seuls (empreinte d'avant).

Pas sans membre du cluster : une fenêtre accepte un modèle qui en couvre
75 %, donc un cluster fait de modèles courts (AROME-PE, ICON-D2-EPS) peut
n'avoir aucun membre aux derniers pas. La moyenne y était `null` (banc du
2026-12-15 : « T 5.8..None ») ; elle prend désormais la moyenne de tous les
membres de la fenêtre, pas listés dans `window_mean_steps` (et
`hourly.window_mean_hours`), comme le repli « hors cluster » prévu pour la
nébulosité totale.

Risques connus : le run précédent peut garder en vie un scénario que le
nouveau run a abandonné (cluster fait surtout de membres `previous_members`),
et les deux runs d'un modèle sont corrélés à courte échéance.

### Poids des moyennes (`config/means.yml`)

Une fois les clusters formés, chaque cluster est résumé par des séries
moyennes pondérées (température, pluie, vent, rafales, nébulosités).
`config/means.yml` règle ces moyennes et **elles seules** : il ne change ni
l'appartenance des membres, ni les probabilités, ni le choix du scénario le
plus probable. Il est commun aux deux moteurs de clusters (moteur actuel et
moteur synoptique) : même fichier, même fonction
`ClusterConfig.mean_factor` (et `engine.mean_weights`). Séparation en deux
fichiers décidée par Lionel le 2026-12-06 (document de conception du moteur
synoptique).

Trois sortes de poids restent distinctes :

| Poids | Fichier, section | Sert à |
|-------|------------------|--------|
| Poids des variables de distance (pluie 3, lcc 2, t2m 1, vent 0,5) | `clusters.yml`, `distance.variables` | former les clusters |
| Poids de famille du tubing (1 chacune, membre = 1/N de sa famille) | `clusters.yml`, `families` | former les clusters, probabilités, base des moyennes |
| Poids des moyennes | `means.yml` | moyennes de cluster seulement |

Dans une moyenne, un membre pèse :

```
poids de tubing (poids_famille × facteur_portée / membres de la famille)
  × family_weights[famille]                           (1 par défaut)
  × deterministic_boost                               (déterministes seulement, 3 par défaut)
  × variable_weights[paramètre][modèle, sinon famille]  (1 par défaut)
  × interpolated_weight                               (valeurs horaires lissées seulement, 0,5)
```

Fichier livré (valeurs de Lionel, 2026-12-06) :

```yaml
deterministic_boost: 3.0
interpolated_weight: 0.5
family_weights: {arome: 3.0, icon: 3.0, arpege: 2.0, ifs: 1.0}
variable_weights:
  lcc: {icon: 3.0}
```

- Paramètres : `t2m`, `precip` (cumuls 3 h et horaires), `wind` (vitesse
  et direction : u10 et v10 ensemble, pour que la direction reste
  cohérente avec la vitesse), `gust`, `lcc`, `tcc` (`mslp` ajouté par le
  moteur synoptique).
- `family_weights` : familles déclarées dans `clusters.yml`.
  `variable_weights` : famille ou modèle (`icon-d2-eps: 2` l'emporte sur
  `icon: 3` pour ce modèle).
- Toute valeur doit être > 0. Pour retirer un modèle d'un paramètre, ce
  n'est pas le bon outil (une famille seule dans son cluster garderait
  sa valeur) ; ce serait une nouvelle décision.
- Les facteurs multiplient : lcc d'ICON 3 × 3 = 9 contre 2 pour ARPEGE,
  soit 4,5 fois (et non 6).
- Un facteur ne joue que sur le **mélange** des familles à l'intérieur d'un
  cluster. Un cluster formé de la seule famille ICON (cas du stratus vu au
  banc du 2026-12-06) garde la nébulosité d'ICON quel que soit le facteur.
- Sans `means.yml` (ou avec des facteurs à 1) : boost 3, valeurs lissées
  0,5, résultats et empreinte identiques à l'état d'avant le 2026-12-06.
  Le fichier livré, lui, change volontairement les moyennes (pas les
  clusters ni les probabilités).

Exemple : cluster de 10 AROME-PE (1/26 chacun) et 5 ICON-D2-EPS (1/21
chacun). Sans facteur, ICON porte 38 % de chaque moyenne. Avec le fichier
livré (AROME 3, ICON 3, lcc ICON × 3) : 38 % de la température, et
(5/21 × 9) / (10/26 × 3 + 5/21 × 9) ≈ 65 % de la nébulosité basse.

**Validation stricte** : `clusters.yml` et `means.yml` sont vérifiés au
chargement ; une clé inconnue (faute de frappe comme `central_raduis`),
une famille ou un modèle non déclaré, un paramètre inconnu ou une valeur
≤ 0 lèvent une erreur qui nomme la clé fautive. `deterministic_boost`,
`hourly.interpolated_weight` ou une section `averaging` dans
`clusters.yml` sont refusés avec un message qui renvoie vers `means.yml`.
`means.yml` est cherché à côté de `clusters.yml` (`config.load(path,
means)` pour un autre). L'API charge les fichiers au démarrage : un fichier
invalide l'empêche de démarrer. Vérifier avant de redémarrer (depuis
`src`) : `python -c "from clusters import config; print(config.load().fingerprint)"`.

### Tubing d'Atger

Référence : F. Atger, « Tubing: an alternative to clustering for EPS
classification », ECMWF Newsletter 79, 1998, p. 7–13.

- Centre : moyenne pondérée de tous les membres.
- **Cluster central** : les membres les plus proches de la moyenne, ajoutés
  tant que la variance du cluster reste sous 50 % de la variance totale
  (variante « dépendante de la dispersion » d'Atger). Variantes codées :
  écart-type maximal absolu (`central_std`, variante « saisonnière »
  qu'Atger juge plus adaptée à l'exploitation) et rayon absolu
  (`central_radius`).
- **Tubes** : le membre non classé le plus éloigné de la moyenne devient un
  extrême ; le tube regroupe les membres non centraux dans le cylindre de
  rayon R (celui du cluster central) dont l'axe va de la moyenne vers
  l'extrême. On recommence jusqu'à ce que tout soit classé. Un membre déjà
  dans un tube ne peut plus être extrême mais peut entrer dans un autre
  tube (règle d'Atger) : les tubes se recouvrent.
- **Probabilités** : somme des poids des membres ; un membre présent dans k
  tubes compte pour 1/k dans chacun, pour que le total fasse 1.
- **Représentation** : Atger représente un tube par son extrême ; ici, pour
  le météogramme, chaque cluster a sa **moyenne pondérée** et l'extrême est
  indiqué. Le scénario le plus probable est le cluster de plus forte
  probabilité (en pratique le central).

**Limite constatée (tests)** : les critères de variance (fraction ou
écart-type) laissent entrer dans le cluster central quelques membres d'un
second mode, car en rajouter un seul change peu la variance. Avec un
ensemble bimodal 75/25 à poids égaux, 3 membres sur 10 du mode minoritaire
entrent dans le cluster central. Avec les poids par famille, dans le test
bimodal à trois modèles (70 % à 5 °C, 30 % à 12 °C), le critère de 50 % de
variance laisse 9 membres « chauds » dans le cluster central, dont la
moyenne passe à 5,8 °C au lieu de 5,0 °C ; l'écart-type absolu de 0,25 en
laisse 1 (5,1 °C) ; le rayon de 1 aucun. Le critère de
rayon absolu n'a pas ce défaut. **Choix de Lionel (2026-12-04)** : rayon
absolu `central_radius: 2.0` par défaut, sans centrage par famille, à
revoir sur des situations perturbées (`--criterion` du banc).

Autre risque : sur données sans structure (bruit), les tubes de rayon R
fragmentent un mode en plusieurs tubes et le nombre de clusters explose
(10 à 70 sur données synthétiques). D'où le regroupement ci-dessous.

**Regroupement « autres »** (`tubing.min_probability`, 0,05 par défaut,
0 pour le désactiver) : quand au moins deux tubes ont une probabilité
inférieure au seuil, ils sont remplacés par une seule entrée
`kind: "others"` qui porte la somme de leurs probabilités, le nombre de
tubes regroupés (`tubes`), leurs extrêmes, et la moyenne pondérée de
l'union de leurs membres (mêmes séries et même sourcing qu'un tube). Un
tube isolé sous le seuil reste tel quel (rien à regrouper), et le cluster
le plus probable n'est jamais regroupé. « autres » n'est jamais le
scénario le plus probable (`most_likely`). La route d'API ne renvoie par
défaut que ce scénario, les autres étant résumés dans `alternatives`
(nombre, probabilité totale) ; `alt_clusters=true` les renvoie tous
(`docs/api.md`).

### Variables hors distance

`tcc`, rafales : moyenne pondérée sur les membres du cluster qui les ont.
Si tous les modèles du cluster ne les fournissent pas, la série porte
`provided_by: "fournie par N modèles sur M"` et la liste des modèles.

## Format de sortie et sourcing

Le moteur (`cluster_point`) renvoie, pour une fenêtre, un dictionnaire prêt
pour le JSON. La route `GET /v1/clusters/point` (`docs/api.md`) sert celui de
`cluster_days` : `point`, `elevation`, `timezone`, `hourly` (heures de la
série horaire), `config`, puis `windows`, une entrée par fenêtre avec `days`
(0 = J), `dates` (locales) et le contenu ci-dessous sans `point`,
`elevation`, `hourly` ni `config` ; la route ajoute `unavailable_models`,
`attribution` et `timing`. Schéma d'une fenêtre, colonnaire comme les autres
routes (les listes sont alignées sur `times` ou `hourly.times`, toutes les
heures en UTC) :

```json
{
  "times": ["2026-12-03T03:00:00Z", "2026-12-03T06:00:00Z"],
  "hourly": {"times": ["2026-12-03T01:00:00Z", "..."], "until_day": 1,
             "timezone": "UTC", "interpolated_weight": 0.5},
  "models": [{"model": "arome-pe", "family": "arome", "members": 25,
              "member_weight": 0.03846, "range_factor": 1.0, "...": "..."}],
  "excluded_models": [{"model": "arome", "coverage": 0.125,
                       "reason": "covers 12% of the window (< 75%)"}],
  "clusters": [{
    "kind": "central", "probability": 0.62, "size": 61,
    "by_model": {"arome-pe": 18, "ifs-ens": 35},
    "members": {"arome-pe": [0, 2, 5], "ifs-ens": [1, 4, 7]},
    "sourcing": {"arome-pe": [18, 18], "ifs-ens": [35, 35]},
    "series": {"temperature": {"units": "degC", "values": [5.1, 4.8]}},
    "hourly": {
      "sourcing": {"native": {"arome-pe": [18, 18, 18]},
                   "smoothed": {"ifs-ens": [35, 35, 0]}},
      "series": {"temperature": {"units": "degC", "values": [5.0, 4.9, 4.8],
                                 "smoothed": ["ifs-ens"], "smoothed_share": 0.41}}
    }
  }],
  "most_likely": 0
}
```

**Sourcing** (demande de Lionel, 2026-12-04) : pour chaque cluster,
- `members` : numéros des membres retenus, par modèle (l'appartenance vient
  du tubing et vaut pour toute la fenêtre) ;
- `sourcing` : à chaque échéance de 3 h, nombre de membres de chaque modèle
  qui ont une valeur (température) et entrent donc dans la moyenne ;
- `hourly.sourcing` : à chaque heure, membres à valeur horaire native et
  membres lissés depuis le pas de 3 h, par modèle ;
- au niveau de la réponse, `models` (poids de chaque modèle) et
  `excluded_models` (modèles écartés de la fenêtre et pourquoi).
Une variable absente d'un modèle à toutes les échéances est signalée dans sa
série (`provided_by`, `models`). Les comptes sont donnés pour la température :
un trou ponctuel d'une autre variable (lcc absente à +0 h chez AROME-PE) n'y
apparaît pas. Taille mesurée : ~6 Ko par cluster en JSON (test à trois modèles, 48 h), numéros de
membres compris ; `members` pourra passer sur demande si la réponse grossit.

**Détail par valeur** (`detail=true`, demande de Lionel, 2026-12-06) : chaque
cluster porte `detail` (et `hourly.detail` dans la première fenêtre), par
série (`temperature`, `precipitation`, `wind_speed`, `wind_gust`, `cloud_l`,
`cloud_total`, `pressure_msl` en synoptique ; pas `wind_direction`, tirée
des moyennes de u et v), une liste par échéance de lignes
`[modèle, run, membre, valeur, poids]` (colonnes dans `detail_columns` de la
fenêtre). La valeur est **brute** : t2m sans correction d'altitude
(l'orographie de chaque modèle est dans `models[].orog`), donc la moyenne
pondérée de ces valeurs n'est pas la température affichée. Le poids est la
part du membre dans la moyenne à cette échéance (somme 1), facteurs de
`means.yml` et poids 0,5 des valeurs lissées compris. Taille mesurée
(synthétique, 9 modèles, 135 membres en J-J+1) : 3,2 Mo, 268 Ko compressés,
~100 ms de plus. Sans `detail`, réponse et `ETag` inchangés.

## Premières mesures réelles (2026-12-04)

Banc lancé par Lionel sur le serveur, IFS-ENS + PEARP (runs 12z du
04/12), critère `fraction=0.5` seul.

- **Temps** : lecture des deux modèles 23 ms à froid, 36 ms à chaud ;
  alignement (séries horaires comprises) 39 ms ; tubing 0,4 ms. Total
  sous 0,1 s : **pas de Redis pour l'instant**.
- **Constat** : 148 clusters sur 204 ne contiennent qu'un modèle. À Annecy
  (fenêtre 0–48 h, temps sec), un tube PEARP pur (p = 0,46, 5,9 → 4,9 °C) et
  un tube IFS-ENS pur (p = 0,40, 7,3 → 6,5 °C), cluster central à 0,04 : les
  clusters séparent **les modèles**, pas des scénarios.

**Diagnostic :**

1. **Critère relatif.** Dispersion totale 0,38 en unités normalisées de
   l'époque (temps calme, pluie nulle), rayon central 0,29. Le critère
   `fraction=0.5` cale le rayon sur la dispersion du jour : quand tous les
   membres sont proches, le moindre écart systématique dépasse le rayon. Un
   écart de 1,4 °C de t2m seule valait 1,4 / 2 × √(1/4) = 0,35 > 0,29. Avec
   la distance actuelle (somme des variables), le même écart vaut 0,7 ; un
   rayon absolu de 2 (≈ 4 °C sur la seule t2m) réunirait les deux
   ensembles.
2. **Biais de modèle, cause probable : la correction d'altitude.** Même run
   (12z), donc pas de décalage de run. À Annecy (MNT 450 m), l'orographie
   lissée d'IFS-ENS à 0,25° est bien plus haute que celle de PEARP à 0,1° ;
   la correction à −6,5 K/km réchauffe donc plus IFS-ENS. Par inversion
   (décembre, vallée), l'air réel ne se réchauffe pas en descendant : la
   correction standard surestime la température de la vallée, d'autant plus
   que l'orographie du modèle est haute. À vérifier avec `--bias`, qui
   donne pour chaque modèle l'orographie, t2m corrigée et brute, la
   dispersion interne, la pluie, le vent et la nébulosité basse, et sur
   l'ensemble des points la corrélation entre écart de t2m et écart
   d'orographie. Si l'écart brut est faible et l'écart corrigé fort, c'est
   la correction.
3. Autres sources possibles, visibles dans `--bias` : nébulosité basse
   (stratus d'inversion traités différemment par Météo-France et l'ECMWF),
   vent faible.

**Options dans le banc :**

- `--criterion radius=R` (absolu), `std=S`, `fraction=F` ;
- `--centering family` (nouveau, `distance.centering` dans `clusters.yml`) :
  distance calculée sur les **anomalies** par rapport à la moyenne de chaque
  famille. Le décalage d'ensemble d'une famille disparaît, seuls ses
  scénarios internes comptent ; les moyennes de cluster restent en valeurs
  brutes. Prix : un désaccord réel entre familles (IFS voit un front, PEARP
  non) disparaît aussi de la distance. À réserver au cas où le biais
  domine.
- `--bias` : tableau des moyennes par modèle (voir ci-dessus).
- Résumé par configuration : clusters mono-modèle et probabilité portée
  par les clusters qui mélangent au moins deux familles.

Commande de comparaison :

```bash
cd src
python -m clusters.bench --models ifs-ens,pearp --points 30 --repeat 0 --bias \
    --window 0:48 --window 48:96 \
    --criterion fraction=0.5 --criterion radius=2 --criterion radius=3 \
    --weights precip3h=1,lcc=1 --weights precip3h=3,lcc=2 \
    --centering none --centering family
```

**Résultat du banc comparatif** (Lionel, 2026-12-04, IFS-ENS + PEARP,
62 cas, tous secs) :

- Écart de t2m entre modèles, médiane : 0,51 °C corrigé, 0,55 °C brut. La
  correction d'altitude n'est **pas** la cause générale du biais. Exception
  à Annecy (orographie 804 m vs 621 m, inversion) : 0,5 °C brut → 1,7 °C
  corrigé. Un gradient réduit ou plafonné par inversion reste à étudier
  (option `--lapse` à faire si demandé).
- Nébulosité basse : 21 % contre 2 %, un vrai désaccord entre modèles, pas
  un biais à retirer : pas de centrage par famille.
- Nombre de clusters : `fraction=0.5` 8 à 13 ; `radius=2` (poids pluie 3,
  lcc 2) ~3 ; `radius=3` ~1.

**Retenu (Lionel, 2026-12-04)** : rayon absolu 2, pas de centrage, tubes
< 5 % regroupés. À remesurer par temps perturbé et avec les six modèles.

## Risque principal à vérifier sur données réelles

Les modèles ont des biais systématiques (température d'AROME vs IFS en
vallée, pluie de PEARP vs IFS-ENS…). La distance peut séparer les
**modèles** plutôt que les **scénarios** : on obtiendrait un cluster
« IFS-ENS » et un cluster « PEARP ». Le banc de mesure compte les clusters
qui ne contiennent qu'un seul modèle (`single-model clusters`). Si ce
nombre est élevé sur données réelles, il faudra corriger le biais moyen de
chaque modèle avant la distance (retirer la moyenne de chaque ensemble, ou
un biais appris), ce qui serait une nouvelle décision.

## Clé de cache

`clusters.engine.cache_key` : point arrondi à 0,01° (la maille AROME, ~1 km),
altitude cible arrondie à 10 m, identifiant du run de chaque modèle,
empreinte de la configuration (`ClusterConfig.fingerprint`, une seule pour
`clusters.yml` et `means.yml`, calculée sur les paramètres, pas sur les
commentaires) et fenêtre.

Les facteurs de `means.yml` n'entrent dans l'empreinte que s'ils changent
un résultat : un facteur de 1 est ignoré. Ajouter `lcc: {arpege: 1.0}` ne
vide donc pas le cache ; tout autre changement de poids le vide.

## Mesures

Banc : `python -m clusters.bench` (depuis `src`, avec `DATA_DIR`). Il lit
Annecy puis des points tirés au hasard sur la France, mesure la lecture
groupée de tous les modèles (première lecture, puis lectures répétées),
celle de chaque modèle seul et le calcul,
et compare les critères du cluster central.

```bash
cd src
python -m clusters.bench --models ifs-ens,pearp --points 30 --window 0:48 --window 48:96 \
    --criterion fraction=0.5 --criterion std=0.5 --criterion radius=1
python -m clusters.bench --models arome,arpege,ifs,arome-pe,pearp,ifs-ens --window 0:36
```

Mesures **dans le conteneur de développement, sur des Zarr synthétiques**
de même forme, mêmes chunks et même compression que les vrais (les vraies
données sont sur le serveur), fichiers en cache disque :

| Étape | Médiane | p95 |
|-------|---------|-----|
| Lecture IFS-ENS (51 × 49 échéances) | 35 ms | 48 ms |
| Lecture PEARP (35 × 67 échéances) | 36 ms | 48 ms |
| Lecture des six modèles | 168 ms | 206 ms |
| Alignement + tubing + résumé | 7 ms | 10 ms |

- La **lecture Zarr domine** ; le tubing coûte ~1 ms. Le cache Redis
  n'économiserait que la lecture, ~0,2 s par point, pour un site de moins
  de 100 visiteurs par jour qui a déjà l'ETag et le cache HTTP. Je propose
  de reporter Redis tant que les mesures réelles restent sous ~0,5 s.
- La moitié du temps de lecture initial était la liste des tableaux du
  Zarr (une lecture de métadonnées par tableau), refaite à chaque requête
  (240 → 168 ms pour six modèles une fois mise en cache).
- Lecture groupée (2026-12-05) : `point.reader` garde par run les axes et
  les poignées de tableaux (`OpenRun`), et `read_models` lit les chunks de
  tous les modèles en une seule passe asynchrone de zarr (`read_many`).
  Mesuré sur les mêmes Zarr synthétiques (six modèles, 40 points, cache
  disque chaud) : **118 → 63 ms** en médiane, 164 → 97 ms au p95. Lire les
  modèles dans des threads Python n'apporte rien (zarr sérialise ses
  entrées-sorties sur une seule boucle) ; les régler (`async.concurrency`,
  `threading.max_workers`) non plus. Le reste est surtout la décompression
  : un chunk d'ensemble contient tous les membres et toutes les échéances
  (IFS-ENS : 51 × 85 × 8 × 8, ~1,1 Mo décompressé par variable et par
  chunk), soit ~40 Mo décompressés par requête pour six modèles. Aller
  plus bas demanderait des chunks plus petits ou le sharding zarr, donc
  une réingestion : pas fait.
- Le banc affiche la lecture groupée (`read all cold/warm`, comme la route)
  et chaque modèle lu seul (`read <modèle> alone`).
- Ces chiffres ne remplacent pas une mesure sur le serveur, disque froid
  compris (`sync; echo 3 > /proc/sys/vm/drop_caches` en root avant le banc
  pour une vraie première lecture).

## Piste future : t2m et champs synoptiques au-delà de 48 h

Idée de Lionel (2026-12-04, à réfléchir, rien de codé) : la t2m est
dominée par les effets locaux (inversions, altitude, nébulosité) et par les
biais de chaque modèle ; au-delà de ~48 h, les champs synoptiques
(géopotentiel à 500 hPa, pression au niveau de la mer, température à
850 hPa) décrivent mieux le scénario. Piste : distance par fenêtre, t2m
remplacée ou allégée au-delà de 48 h au profit de `z500`, `mslp`, `t850`,
calculés sur une petite zone autour du point plutôt qu'au seul point.

Ce que chaque modèle fournit (état du dépôt au 2026-12-04) :

| Modèle | `mslp` stocké | Niveaux pression stockés | Disponible à la source |
|--------|---------------|--------------------------|------------------------|
| AROME | non (absent de SP1/SP2) | aucun | paquets en altitude, à vérifier |
| AROME-PE | oui | aucun | WCS `pressure(..)`, à vérifier par indicateur |
| ARPEGE | oui | aucun | paquets en altitude, à vérifier |
| PEARP | oui (`prmsl`) | aucun | fichiers data.gouv, à vérifier |
| IFS | oui (`msl`) | aucun | open data : z, gh, t, u, v, q, r, w, vo, d sur 1000 à 10 hPa |
| IFS-ENS | oui (`msl`) | aucun | idem (membres perturbés `enfo`) |

Source ECMWF : [page open data](https://www.ecmwf.int/en/forecasts/datasets/open-data)
(niveaux 1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100, 50,
10 hPa, mêmes paramètres pour `oper` et `enfo`). Pour Météo-France, la
description technique des paquets n'est plus à l'adresse connue : à
vérifier avant de décider. Le groupe `pressure` du Zarr est prévu
(`zarr_writer`) mais aucune chaîne d'ingestion ne l'alimente encore.
Seule `mslp` est donc utilisable tout de suite, et pas pour AROME : la
sortir de la distance pour AROME ou ingérer les niveaux pression serait
une nouvelle décision.

## Moteur synoptique (tranche 1)

Second moteur, **en parallèle** du moteur actuel (« surface »), décidé par
Lionel le 2026-12-06 (document de conception « Moteur de clusters
synoptique »). Il définit les scénarios avec des variables peu dépendantes
du relief des modèles, pour qu'un modèle ne forme plus seul un cluster à
cause d'un désaccord sur la t2m corrigée d'altitude ou la nébulosité basse.
Les moyennes de toutes les variables sont ensuite calculées par cluster,
comme dans le moteur surface.

Paramètres : section `synoptic` de `config/clusters.yml` (familles, fenêtres
par jour, couverture et poids de membres repris du reste du fichier).
`config.load(engine="synoptic")` la lit ; l'empreinte diffère de celle du
moteur surface, qui ne change pas.

| Fenêtre (premier jour) | Variables de distance | Lecture |
|------------------------|-----------------------|---------|
| J et J+1 | pluie 3 h (poids 1) | point |
| J+2 et J+3 | pluie 3 h (poids 2), mslp (poids 1, échelle 3 hPa) | point ; boîte |
| J+4 | pluie 3 h (poids 2), mslp (poids 1, échelle 6 hPa) | point ; boîte |
| J+5 à J+7 | mslp (poids 1, échelle 8 hPa) | boîte |

- **Échelles de mslp croissantes avec l'échéance**, comme la dispersion.
  Banc du 2026-12-06 (9 modèles, 16 points) : à 4 hPa, J+5-J+6 donnait 5 à
  7 clusters (central 0,41-0,57) ; à 6 hPa, un même creusement était coupé
  en deux tubes ; à 8 hPa, au plus 3 scénarios lisibles (central
  0,87-0,90). Choix de Lionel : 8 hPa de J+5 à J+7, J+4 à part à 6 hPa
  (5 clusters et central 0,57 à 3 hPa), à revérifier au banc.
- **Petit tube isolé** (`synoptic.tubing.others_min_tubes: 1`) : un tube
  sous `min_probability` va dans « autres » même seul (1-2 membres PEARP
  plus pluvieux à J+2, p = 0,01, dans 11 fenêtres sur 27). Le moteur
  surface garde 2 (un petit tube seul reste un tube).

- **Rayon par fenêtre** (`synoptic.tubing.radius_per_weight`, 0,75) :
  rayon central = 0,75 × √(somme des poids des variables restées dans la
  distance). La distance est une somme sur les variables : le vecteur
  surface (poids 7) a le rayon 2 ≈ 0,75 × √7, la pluie seule ou la mslp
  seule (poids 1) ont 0,75, pluie + mslp (poids 3) 1,3, et 0,75 si la pluie
  sort d'une fenêtre sèche. Premier banc (2026-12-06, IFS-ENS + PEARP) :
  avec un rayon fixe de 2, la pluie seule ne séparait jamais les membres
  (17 cas pluvieux, toujours un cluster). Sans `radius_per_weight`, le
  rayon fixe `central_radius` s'applique. Le banc affiche le rayon de
  chaque fenêtre et le temps de la lecture de boîte (« of which box »).
- **Lecture de boîte à partir de la première fenêtre à boîte** (J+2) : les
  échéances antérieures ne sont ni interpolées ni gardées en mémoire. Un
  chunk contient toutes les échéances : les lectures de chunks, elles, ne
  diminuent pas (93 ms médiane sur 167 ms au banc du 2026-12-06).

z500 rejoindra les variables de boîte en tranche 2 (ingestion). Échelles
fixes par fenêtre pour commencer (choix de Lionel), à mesurer au banc.

- **Fenêtre sans variable** (J-J+1 sec partout) : un seul cluster de
  probabilité 1, `distance.single` l'indique. Le moteur surface, lui,
  renvoie toujours une erreur dans ce cas.
- **Boîte** (`box`) : ±2,5° de latitude, ±3,5° de longitude, pas de 0,5°,
  centrée sur la tuile de 1° du point : tous les points d'une tuile ont la
  même boîte. Valeurs bilinéaires (`point.reader.read_boxes`), seules les
  lignes et colonnes de grille utiles sont lues. Un point de boîte hors de
  la grille stockée (domaine France + 100 km) est NaN et sort de la distance
  pour tous les membres ; la distance d'une variable de boîte est la moyenne
  sur les couples (point, pas) valides.
- La boîte n'est lue que pour les modèles dont le run dure au moins 75 %
  d'un jour au-delà du début de la première fenêtre à boîte (`box_plan`) :
  AROME-PE et ICON ne sont pas lus pour rien.
- Un modèle sans la variable de boîte (grille ICON non structurée, AROME
  0,01° sans mslp, run trop court) est **écarté de la fenêtre**
  (`excluded_models`, raison « no mslp on the box ») au lieu de faire sortir
  la variable de la distance.
- **Sortie** : `engine: "synoptic"` dans la réponse et chaque fenêtre ;
  chaque série d'un cluster de plus d'un membre porte `spread` (quantiles
  pondérés p10, p50, p90 par pas) ; `cloud_l` et `cloud_total` portent
  `prob_above_50` et `bimodal` (au moins 25 % du poids sous 20 % de nuages
  et 25 % au-dessus de 60 %) : par anticyclone, le cluster unique de J-J+1
  peut mêler stratus et soleil, et la moyenne ne décrit alors ni l'un ni
  l'autre. Série `pressure_msl` (hPa, au point) en plus.
- **Banc** : `python -m clusters.bench --engine synoptic` (ou `both`) calcule
  les fenêtres par jour comme l'API et compte clusters, probabilité centrale
  et clusters d'une seule famille par type de fenêtre.
- **API** : `GET /v1/clusters/point?...&engine=synoptic` (`docs/api.md`) ;
  le moteur surface reste le défaut. La boîte n'est lue que pour ce moteur.
- Moyennes, quantiles et parts nuageuses utilisent les poids de
  `config/means.yml`, communs aux deux moteurs (`mean_weights`) ; la série
  `pressure_msl` prend le multiplicateur `mslp` de `variable_weights`.

## Choix ouverts (résumé)

1. Critère du cluster central : rayon absolu 2 retenu (2026-12-04), à
   revoir en situation perturbée.
2. Nombre de clusters affichés : tubes < 5 % regroupés en « autres »
   (retenu 2026-12-04), seuil à ajuster à l'usage.
3. Fenêtres : par jour local avec couverture ≥ 75 % et grille 6 h au-delà
   de +144 h (retenu 2026-12-05) ; liaison des clusters d'un jour au
   suivant à faire. Poids des valeurs lissées dans les séries horaires
   (`interpolated_weight`).
4. Échelles et poids des variables de distance ; transformation de la pluie.
5. Poids des moyennes : `config/means.yml` (boost des déterministes 3,
   familles AROME 3, ICON 3, ARPEGE 2, IFS 1, lcc ICON × 3 ; Lionel,
   2026-12-06), à ajuster à l'usage.
6. Correction des biais de modèle si les clusters séparent les modèles.
7. Cache Redis maintenant ou plus tard.
