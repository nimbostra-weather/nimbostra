# Index des lieux du site

Le site (web/README.md) charge en mémoire un index des lieux pour la
recherche (`/places/search`), le lieu le plus proche d'un point
(`/places/nearest`) et les pages `/prevision/{lieu}/{code}`. L'index est un
fichier, `$DATA_DIR/places/places.json.gz`, construit une fois par
`python -m web.build_places build`. Pour les adresses précises en France, le
front peut compléter avec le géocodage de la Géoplateforme IGN
(`https://data.geopf.fr/geocodage/search`, 50 requêtes/s par IP, France
seulement), appelé directement depuis le navigateur.

## Sources et licences

- GeoNames (<https://download.geonames.org/export/dump/>), licence CC BY 4.0 :
  lieux, noms français des lieux étrangers, altitude.
- La Poste, base officielle des codes postaux (data.gouv.fr, Licence Ouverte
  2.0), export CSV de data.laposte.fr : codes postaux par code INSEE.

La mention `attribution` de l'index est passée à tous les gabarits
(`{{ attribution }}`) et renvoyée par `/places/*` : elle doit rester visible
sur le site.

## Lieux retenus

Zone France + ~100 km (40,5-52° N, 6,5° O-10,5° E) :

- lieux habités (classe P, hors lieux historiques, abandonnés ou détruits) :
  tous en France, ceux d'au moins 1 000 habitants ailleurs
  (`--foreign-min-population`) ;
- sommets, montagnes et cols (`PK`, `MT`, `PASS`), dans tous les pays.

Pays lus : FR, BE, LU, NL, DE, CH, LI, AT, IT, ES, AD, MC, GB, JE, GG
(`--countries`). Les lieux étrangers sont affichés sous leur nom français
quand GeoNames en a un (Genève, Turin, Bâle) ; le nom local reste cherchable.
Libellé `admin` : le département en France, « région, pays » ailleurs.
Classement : villes par population décroissante, puis sommets et cols par
altitude.

## Adresse des pages

`/prevision/<lieu>/<code>`, `<lieu>` = nom sans accents ni majuscules, mots
séparés par des tirets (`saint-jorioz`) :

| Lieu | `<code>` | Exemple |
|------|----------|---------|
| ville française | plus petit code postal de la commune | `/prevision/chambery/73000` |
| ville française sans code postal trouvé (Paris, Lyon, Marseille : La Poste ne liste que les arrondissements) | département | `/prevision/paris/75` |
| lieu étranger, sommet, col | pays en minuscules | `/prevision/geneve/ch`, `/prevision/mont-blanc/fr` |

Le code postal est trouvé par le code INSEE de la commune (colonne admin4 de
GeoNames), sinon par le couple (département, nom). Un code postal est partagé
par plusieurs communes : c'est le couple lieu/code qui est unique. Si deux
lieux tombent sur le même couple (hameau homonyme de la commune), le mieux
classé garde l'adresse simple et les suivants prennent `-2`, `-3`…

Redirections 301 vers l'adresse canonique : autre code postal de la même
commune (`/prevision/annecy/74960` → `/prevision/annecy/74000`), lieu écrit
avec accents ou majuscules, code pays en majuscules.

**Les adresses dépendent des données** : régénérer l'index peut en changer
quelques-unes (nouvelle commune, homonyme). À surveiller si des liens sont
partagés.

## Génération

```
# depuis la racine du dépôt
PYTHONPATH=src python -m web.build_places build            # télécharge dans $DATA_DIR/places/sources
PYTHONPATH=src python -m web.build_places build --offline  # régénère depuis les fichiers téléchargés
```

Puis redémarrer le site (`systemctl restart nimbostra-web`). À relancer de
temps en temps : GeoNames et La Poste changent peu. Le journal donne le
nombre de lieux, ceux qui ont un code postal et la taille du fichier.

À vérifier au premier lancement : les noms de colonnes du CSV de La Poste
(`code_commune_insee`, `nom_de_la_commune`, `code_postal`, casse et
séparateur indifférents) ; une colonne absente arrête le script avec la liste
des colonnes trouvées.

## Recherche

`/places/search?q=&limit=` : lieux dont un nom commence par la saisie, sans
tenir compte des accents, de la casse ni de la ponctuation (« st jo » ne
trouve pas Saint-Jorioz, « saint jo » oui). Normalisation : `œ`→`oe`,
`æ`→`ae`, `ß`→`ss`, NFKD sans diacritiques, minuscules, tout caractère hors
`[a-z0-9]` remplacé par une espace, espaces réduites.
