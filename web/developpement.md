# Travailler sur le site en local (hors ligne)

Le site tourne sur ton ordinateur avec des **données de démonstration** :
six modèles factices (AROME, ARPEGE, IFS, AROME-PE, PEARP, IFS-ENS) et une
quarantaine de lieux. Toutes les routes marchent (pages, recherche de lieux,
`/v1/forecast`, `/v1/clusters`…), sans connexion, sans le serveur et sans
les API de Météo-France, de l'ECMWF ou du DWD.

## Installation (une fois, avec une connexion)

Python 3.12 ou plus récent, depuis la racine du dépôt :

```bash
python -m venv .venv
source .venv/bin/activate            # Windows : .venv\Scripts\activate
python -m pip install -r web/requirements-dev.txt
```

`web/requirements-dev.txt` installe seulement ce dont le site a besoin, sans
eccodes (outils d'ingestion, parfois difficile à installer sur un portable).
Dans VS Code : installe les extensions proposées (Python, Python Debugger,
Ruff), puis choisis `.venv` comme interpréteur (`Ctrl+Maj+P` ›
« Python: Select Interpreter »).

## Lancer le site

**Dans VS Code** : onglet « Exécuter et déboguer » (`Ctrl+Maj+D`), choisis
**« Site : données de démo »**, puis `F5`. Ou bien `Ctrl+Maj+B`, qui lance la
tâche « Site : lancer (démo) ».

**En ligne de commande**, depuis la racine :

```bash
python -m web.dev
```

Puis ouvre <http://127.0.0.1:8001/prevision/chambery/73000>.

- Les **gabarits, le CSS et le JavaScript** se modifient sans redémarrer :
  il suffit de recharger la page.
- Un **fichier `.py`** modifié dans `web/` ou `src/` relance le serveur tout
  seul.
- Pour **arrêter** : `Ctrl+C` dans le terminal, ou le carré rouge de VS Code.

Configurations VS Code (`.vscode/launch.json`) :

| Configuration | Usage |
|---------------|-------|
| Site : données de démo | usage courant, rechargement automatique |
| Site : démo, points d'arrêt (sans rechargement) | pour s'arrêter dans le code Python (`F9` sur une ligne) |
| Site : vraies données (.env) | données réelles copiées en local, voir plus bas |
| Tests du site | `pytest web/tests` |

Options de `python -m web.dev` : `--port 8002`, `--no-reload`,
`--rebuild` (refait les données de démo), `--real`.

## Les données de démonstration

Elles sont générées par `python -m web.demo build` dans `web/demo-data/`
(ignoré par git, environ 25 Mo, quelques secondes). `python -m web.dev` les
construit tout seul la première fois, puis les refait chaque jour : le run
factice est toujours celui de 00 UTC du jour, pour que les dates affichées
suivent le calendrier. **La météo, elle, reste toujours la même** (graine
fixe), ce qui permet de comparer deux versions d'une page :

- un front froid traverse la France d'ouest en est entre le soir de J et J+1 :
  pluie, vent qui passe du sud-ouest au nord-ouest, baisse de température,
  neige sur les Alpes ;
- dans environ un tiers des membres des ensembles, le front arrive un jour
  plus tard dans un air plus doux : les clusters montrent un scénario
  principal à ~70 % et des alternatives ;
- les montagnes (Alpes, Pyrénées, Massif central, Jura, Vosges, Corse)
  refroidissent les températures du modèle ;
- portées : AROME et AROME-PE +51 h, ARPEGE +102 h, PEARP +102 h, IFS et
  IFS-ENS +240 h ;
- lieux : grandes villes, quelques stations (Chamonix, Val-d'Isère, Les
  Rousses…), Genève, Lausanne, Turin, Bruxelles, Barcelone, et des sommets.

Les valeurs sont inventées : elles ne servent qu'au design. Pas de MNT en
démo : l'altitude d'un lieu est celle du modèle, sauf si la page passe `alt=`.

## Basculer vers les vraies données

`python -m web.dev --real` (ou la configuration « Site : vraies données ») lit
`DATA_DIR` et `NIMBOSTRA_MODELS` dans le `.env` à la racine, comme sur le
serveur. Pour avoir des données réelles en local, copie le dernier run d'un
ou deux modèles légers et l'index des lieux depuis le serveur, par exemple :

```bash
SRV=hermouparis@serveur:src/nimbostra/data
mkdir -p data/arpege data/places
run=$(ssh ${SRV%%:*} cat ${SRV#*:}/arpege/latest.json | python -c "import json,sys; print(json.load(sys.stdin)['path'])")
rsync -a $SRV/arpege/latest.json data/arpege/
rsync -a $SRV/arpege/$run data/arpege/
rsync -a $SRV/places/places.json.gz data/places/
```

et dans `.env` : `DATA_DIR=data` et `NIMBOSTRA_MODELS=arpege`. Les runs
d'ensemble pèsent plusieurs Go (PEARP ~2,8 Go, ICON-D2-EPS ~4,7 Go) : la démo
suffit pour le design.

## Hors ligne : ce qu'il faut garder en tête

- Les bibliothèques JavaScript, polices et icônes doivent être **copiées dans
  `web/static/`** (par exemple `web/static/vendor/`), pas chargées depuis un
  CDN. C'est aussi ce qu'impose la CSP de production (`default-src 'self'`).
- Le géocodage IGN (adresses précises) demande une connexion : en démo, seule
  la recherche `/places/search` répond.
- Les tuiles de carte, s'il y en a, demandent une connexion (ou des tuiles
  locales).
