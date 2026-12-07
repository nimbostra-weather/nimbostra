# Index des lieux (recherche côté front)

La recherche de lieux du site est entièrement statique : aucune route Python.
Le front cherche dans des fichiers JSON servis par Caddy, générés une fois par
`python -m ingest.places build`. Pour les adresses précises en France, le front
peut compléter avec le géocodage de la Géoplateforme IGN
(`https://data.geopf.fr/geocodage/search`, 50 requêtes/s par IP, France
seulement), appelé directement depuis le navigateur.

## Source et licence

GeoNames (dumps de <https://download.geonames.org/export/dump/>), licence
CC BY 4.0 : la mention `attribution` de `index.json` doit être affichée sur le
site (page des sources ou pied de page).

Lieux retenus dans la zone France + ~100 km (40,5-52° N, 6,5° O-10,5° E) :

- lieux habités (classe P, hors lieux historiques, abandonnés ou détruits) :
  tous en France, ceux d'au moins 1 000 habitants ailleurs
  (`--foreign-min-population`) ;
- sommets, montagnes et cols (`PK`, `MT`, `PASS`), dans tous les pays.

Pays lus : FR, BE, LU, NL, DE, CH, LI, AT, IT, ES, AD, MC, GB, JE, GG
(`--countries`). Les lieux étrangers sont affichés sous leur nom français
quand GeoNames en a un (Genève, Turin, Bâle) ; le nom local reste cherchable.
Libellé `admin` : le département en France, « région, pays » ailleurs.

## Génération

```
python -m ingest.places build            # télécharge dans $DATA_DIR/places/geonames
python -m ingest.places build --offline  # régénère depuis les fichiers déjà téléchargés
```

Sortie par défaut : `web/public/data/places/` (ignoré par git, comme tout
dossier `data/`). L'arbre est écrit à côté puis échangé d'un coup. À relancer
de temps en temps (GeoNames change peu), puis à copier avec le reste de
`web/public/`.

## Format

- `index.json` : `version` (1), `generated`, `attribution`, `normalisation`,
  `prefix_length` (2), `places`, `by_country`, listes `search` et `near` des
  fichiers présents.
- `search/<p>.json` : `{"columns": [...], "rows": [...]}` avec les colonnes
  `key, id, name, admin, country, lat, lon, elevation, population, kind`.
  `<p>` = les 2 premiers caractères de la clé normalisée, espace écrit `_`.
  Une ligne par couple (lieu, nom) : un lieu à plusieurs noms apparaît
  plusieurs fois, avec le même `id`. Lignes déjà classées : villes par
  population décroissante, puis sommets et cols par altitude.
- `near/<lat>_<lon>.json` : mêmes colonnes sans `key`, lieux de la tuile de
  1° dont le coin sud-ouest est (`lat`, `lon`), en degrés entiers (arrondi
  vers le bas, `-1_5` pour 0,5° S). Pour le lieu le plus proche d'un point :
  lire la tuile du point et ses 8 voisines.
- `kind` : `town`, `peak` ou `pass`. `elevation` en m, `null` si inconnue.

## Normalisation (à reproduire à l'identique dans le front)

1. remplacer `œ`→`oe`, `æ`→`ae`, `ß`→`ss` (majuscules comprises) ;
2. décomposer en NFKD et retirer les diacritiques ;
3. passer en minuscules ;
4. remplacer tout caractère hors `[a-z0-9]` par une espace ;
5. réduire les espaces multiples, retirer celles du début et de la fin.

Exemples : « Saint-Étienne-de-Tinée » → `saint etienne de tinee`,
« L'Haÿ-les-Roses » → `l hay les roses`.

Recherche : normaliser la saisie, charger `search/<2 premiers caractères>.json`
(dès 2 caractères tapés), garder les lignes dont `key` commence par la saisie,
dédoublonner par `id`, prendre les N premières (déjà classées).
