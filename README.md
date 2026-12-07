# Atelier du vent de Mawsim

Prépare les valeurs du monde (vent, air, ciel, mer, feu) en petites tuiles que l'application Mawsim télécharge pour
sa carte.

## Ce que fait l'atelier

Toutes les heures, une tâche planifiée regarde si Open-Meteo a publié un nouveau calcul du modèle ICON
(quatre par jour). Si oui, deux temps, séparés :

1. **Préparer** (`prepare.py`) : lit, heure par heure, le fichier mondial de la prévision (une seule lecture par
   heure, partagée par les familles qui le lisent ; pour ICON, seules les grandeurs utiles, regrillées depuis la
   grille native du modèle, voir "ICON sur sa grille native"), écrit les tuiles PNG de 181 x 181 points à trois
   finesses (1°, 0,5° et 0,25°) puis `index.json`, qui décrit le calcul, les heures et les tuiles. Le site est écrit
   dans un dossier. Deux heures sont en cours à la fois, et les PNG s'encodent sur des fils partagés
   (`outils.writer_pool`), au niveau 7 de zlib (`outils.PNG_LEVEL`, décision du 3 décembre 2026 : 3,7 fois plus rapide que
   le niveau 9 pour 1,2 % de poids en plus, mêmes pixels).
2. **Publier** (`publier.py`) : vérifie ce dossier et le publie sur Cloudflare (voir "Publication"). GitHub Pages
   n'est plus publié depuis décembre 2026.

Une heure d'ICON pèse environ 130 Mo chez Open-Meteo, dont l'atelier ne lit qu'une vingtaine. L'application ne
télécharge que les tuiles de la partie de la carte qu'elle montre : quelques dizaines de Ko par image.

## Les familles

Chaque grandeur est une **famille**, un module du dossier `familles/` qui écrit ses tuiles et rend son entrée
d'index. La liste des familles est `FAMILIES`, dans `prepare.py`, et nulle part ailleurs.

| Famille    | Module                 | Source                              | Tuiles | Place dans l'index |
|------------|------------------------|-------------------------------------|--------|--------------------|
| `vent`     | `familles/vent.py`     | ICON : vent à 10 m, rafales         | `t/`   | racine             |
| `air`      | `familles/air.py`      | ICON : température, nébulosité      | `a/`   | `layers.air`       |
| `ciel`     | `familles/ciel.py`     | ICON : pression, pluie              | `s/`   | `layers.sky`       |
| `nuages`   | `familles/nuages.py`   | ICON : nuages bas, moyens, hauts    | `n/`   | `layers.clouds`    |
| `precipitations` | `familles/precipitations.py` | ICON : pluie, neige, reste du total | `p/` | `layers.precipitation` |
| `soleil`   | `familles/soleil.py`   | ICON : rayonnement, ensoleillement  | `r/`   | `layers.sun`       |
| `poussiere` | `familles/poussiere.py` | CAMS : poussière au sol, épaisseur optique | `d/` | `layers.dust` |
| `uv`       | `familles/uv.py`       | CAMS : indice UV, indice UV par ciel clair | `u/` | `layers.uv` |
| `eau`      | `familles/eau.py`      | Météo-France : température de l'eau | `m/`   | `layers.sea`       |
| `courants` | `familles/courants.py` | Météo-France : courants de surface  | `c/`   | `layers.current`   |
| `vagues`   | `familles/vagues.py`   | Météo-France : hauteur, période et direction des vagues | `w/` | `layers.waves` |
| `feu`      | `familles/feu.py`      | GWIS : danger de feu                | `f/`   | `layers.fire`      |

Les familles `vent`, `air`, `ciel`, `nuages`, `precipitations` et `soleil` lisent le même fichier horaire d'ICON :
`source_icon.py` le lit une fois par heure (les grandeurs de `NATIVE_FIELDS`, regrillées) et le prête à chacune. `poussiere` et `uv` lisent le fichier horaire de CAMS (`cams_global` chez Open-Meteo, son propre calcul) :
`source_cams.py` le télécharge une fois par heure pour les deux. `eau`, `courants`, `vagues` et `feu` ont chacune leur
source ; la logique de l'eau et des courants est dans `mer.py`, celle du feu dans `feu.py` (celle des vagues, dans son module), les
modules de `familles/` en sont l'entrée.

Options de `prepare.py` : `--limit N` (nombre d'heures, pour les essais), `--cache DOSSIER` (garde les fichiers
téléchargés), `--no-sea` (l'eau, les courants et les vagues), `--no-fire`, `--published URL` (rien n'est refait si ce calcul est déjà publié),
`--fire-cache DOSSIER`, `--model` (le jeu de données d'Open-Meteo du modèle principal : `dwd_icon_global_native` par
défaut ; `dwd_icon`, l'ancienne grille régulière, figée depuis le 30 novembre 2026), `--poids DOSSIER` (où garder les
poids du regrillage ; par défaut le dossier des téléchargements), et pour les essais `--familles vent,air` (seulement ces familles : un site sans le vent
n'est pas publiable, `publier.py` le refuse) et `--received AAAA-MM-JJThh:mmZ` (voir "L'index").

### Ajouter une famille

1. Créer `familles/<nom>.py`. Le nom du fichier est le nom de la famille (en français, sans accent).
2. Y écrire `NAME` (le nom du fichier) et `LAYER` (sa clé dans `index["layers"]`, par exemple `"wave"`), puis l'un
   des deux contenus :
   - **famille autonome** (sa propre source, comme la mer ou le feu) : une fonction `prepare(ctx)` qui écrit ses
     tuiles dans `ctx.out` (par exemple `ctx.out/w/<heure>/<niveau>/<ligne>-<colonne>.png`, avec
     `outils.write_tiles`) et rend son entrée d'index, ou `None` si rien n'a pu être préparé ;
   - **famille horaire d'ICON** (elle lit le fichier horaire du modèle, partagé avec le vent) : `FOLDER`,
     `write_hour(ctx, frame)` (écrit les tuiles de l'heure, lit ses grandeurs par `frame.raw("nom_omfiles")`,
     rend `(nombre de tuiles, poids)` ou `None` pour laisser l'heure), `entry(ctx, heures)` (son entrée d'index) et
     `prepare = lambda ctx: source_icon.prepare_alone(sys.modules[__name__], ctx)`. Voir `familles/air.py`.
3. Ajouter son nom à `FAMILIES` dans `prepare.py`, à la place voulue : c'est la seule ligne à ajouter.
4. L'entrée d'index rendue porte le gabarit des chemins (`"w/{time}/{level}/{row}-{col}.png"`), les heures
   (`"times"`, au format `2026-11-21T06:00Z`), les niveaux si ce ne sont pas ceux du vent (`"levels"`), la façon de
   lire les octets, et les champs de date : `**ctx.provenance(model="...")` donne `run`, `received` et, quand le
   serveur le dit, `source_modified` (pour une source qui a son propre `latest.json`, passer `latest=` et son
   `run`). Les champs existants de l'index ne changent jamais de nom, de sens ni de format.
5. Une famille qui échoue ne retient pas les autres : une exception ou `None` suffit, le passage la laisse de côté
   et publie le reste.
6. Écrire ses essais sans réseau en suivant `test_familles.py` (famille de démonstration, faux fichier ICON de
   `conftest.py`), puis `python -m pytest`.

`ctx` est un `Contexte` (`contexte.py`) : `out` (dossier du site), `work` (téléchargements), `model`, `run` (calcul
du modèle principal), `received`, `limit`, `keep_files`, `fire_cache`, `now`, `tools` (les outils communs de
`outils.py`).

## L'index

`index.json` est écrit en dernier. Champs de la racine (l'application installée les lit : on en ajoute, on n'en
change jamais le nom, le sens ni le format, ni les chemins des tuiles) :

- `version`, `model`, `source`, `encoding`, `tile`, `levels`, `path`, `times` : le vent et son codage ;
- `completed_from` : le calcul précédent qui complète la fin de la semaine, ou `null` ;
- `layers` : une entrée par famille autre que le vent (`air`, `sky`, `sea`, `current`, `fire`...) ; `layers.height` :
  l'altitude d'ICON mondial et sa part d'eau, famille sans heure faite une fois (`"kind": "height"`, `"kept": true`) ;
- `models` (ajouté le 2 décembre 2026) : l'entrée fixe de chaque modèle fin (`kind` `"model"`, nom, jeu, finesse, `zone`,
  `margin`, `source`, `latest` : le nom de son manifeste ; `base`, l'adresse de son Worker, ajoutée à la publication). Son
  calcul, ses heures et ses couches sont dans le manifeste, pas dans l'index ("Les modèles fins") ;
- trois dates, au format `2026-11-21T06:00Z`, pour l'ensemble **et pour chaque famille** :
  - `run` : l'heure du calcul du modèle ;
  - `received` (nouveau) : l'heure à laquelle l'atelier a vu ce calcul complet chez Open-Meteo. C'est l'heure du
    passage de l'atelier : quand celui qui le lance connaît mieux l'instant, il le donne par `--received` (la tâche
    planifiée y met l'heure de sa vérification) ;
  - `source_modified` (nouveau, quand le serveur le donne) : la dernière modification de `latest.json` chez
    Open-Meteo, soit le moment où le calcul s'est terminé ; l'écart avec `received` est le retard de l'atelier ;
- `created` : l'heure de la publication (racine seulement).

Pour le feu, `received` est l'heure où les images du jour ont été reçues du GWIS (elle reste la même tant que le
cache du jour est repris).

Sens de `received` selon la famille :

- ICON (racine, `air`, `sky`) : l'heure où le contrôle du workflow (`vent.yml`, étape "Y a-t-il un nouveau calcul ?") a
  vu le calcul complet, passée par `--received` ; sans cette option, l'heure où `prepare.py` lit `latest.json` ;
- mer et courants (`sea`, `current`) : l'heure où la préparation a lu leur `latest.json`, propre à chaque modèle ;
- feu (`fire`) : l'heure de fabrication des tuiles (`built` de `fire.json`), gardée tant que le cache du jour est repris.

Heures préparées : heure par heure sur 78 h après le calcul (`source_icon.HOURLY_HOURS`, tout ce qu'ICON calcule à
l'heure), puis toutes les trois heures jusqu'à sept jours et demi, soit 113 heures par calcul (93 avec les 48 h d'avant
décembre 2026). Un calcul suivi par l'app a au plus 30 heures : les 48 heures de sa frise, au pas d'une heure, tombent
toujours dans la partie horaire. Les modèles fins suivent ce même pas.

## ICON sur sa grille native

Depuis le 30 novembre 2026, le service météo allemand (DWD) ne publie plus ICON sur grille régulière, seulement sur sa
grille native icosaédrique ([annonce du DWD](https://www.dwd.de/DE/leistungen/opendata/neuigkeiten/opendata_november2026_1.html),
[ticket d'Open-Meteo](https://github.com/open-meteo/open-meteo/issues/2377)). `data_spatial/dwd_icon` chez Open-Meteo est
figé sur le calcul du 30 novembre 12 h UTC ; l'atelier lit à la place `data_spatial/dwd_icon_global_native` (variable
`MODELE` de `vent.yml` et du minuteur) et le regrille lui-même.

- **La grille native** (R03B07) : 2 949 120 triangles d'environ 13 km. Chaque fichier horaire donne, pour chacune de ses
  123 grandeurs, un tableau (1, 2 949 120) : une valeur par triangle, prise à son centre. La position des centres est dans
  un fichier fixe d'Open-Meteo, `data/dwd_icon_global_native/static/coordinates.om` (latitude et longitude, 18 Mo).
- **Lecture partielle** (`lecture_natif.py`) : un fichier horaire pèse environ 130 Mo, mais le format .om range chaque
  grandeur d'un seul tenant. omfiles lit le fichier à travers une petite source de type fsspec qui demande au serveur des
  blocs de 1 Mio (requêtes `Range`) et ne redemande jamais un bloc reçu ; les 15 grandeurs des familles sont lues en
  parallèle. Mesure : 16 à 26 Mo par heure au lieu de 128 à 139 Mo pour le fichier natif entier (165 Mo pour
  l'ancien fichier régulier). Avec `--cache`, les blocs reçus sont gardés
  (`<modèle>-<calcul>-<heure>.blocs.npz`).
- **Regrillage** (`regrille.py`) : vers la grille régulière d'avant, 0,125° (1441 lignes du pôle Sud au pôle Nord,
  2880 colonnes depuis -180°), que les familles reçoivent comme avant. Deux méthodes, choisies par grandeur
  (`regrille.METHODS`, et `regrille.DEFAULT` pour les autres) :
  - plus proche voisin, par défaut : la valeur de la cellule native la plus proche. C'est ce qu'était l'ancienne grille
    régulière d'ICON chez Open-Meteo (mesure du 2 décembre 2026 : 0,0005 °C d'écart moyen, tuiles identiques à 99,5 %
    des octets) et ce que rend l'API au point : la carte montre le même chiffre que l'accueil de l'app ;
  - barycentrique (linéaire), disponible : les centres des triangles sont reliés par une triangulation de Delaunay sur
    la sphère (l'enveloppe convexe des points de la sphère unité, par scipy), et chaque point régulier prend la moyenne
    pondérée des trois centres du triangle qui le contient. Continue et sans dépassement, elle lisse un peu et s'écarte
    de l'API (0,12 °C d'écart moyen à l'ancienne grille, 12,96 °C à Tunis contre 12,1 °C) ; c'est pourquoi elle n'est
    pas la méthode par défaut.
- **Les poids** : le plus proche voisin seul tant qu'aucune grandeur n'est en barycentrique (16 Mio, 2 s, 0,5 Gio de
  mémoire) ; la partie barycentrique (trois centres et trois poids par point) n'est calculée que si une grandeur la
  demande (111 Mio, 40 s environ, 2,2 Gio). Ils sont gardés dans le dossier `--poids`, que `vent.yml` garde dans le cache
  d'Actions (clé `poids-<modèle>-<empreinte de regrille.py>-<ETag des coordonnées>`). Ils sont refaits quand ils ne
  conviennent plus : autre version, autre maille, autre nombre de centres que le fichier horaire (les coordonnées sont
  alors retéléchargées), partie barycentrique manquante, ou coordonnées republiées par Open-Meteo avec d'autres centres
  (ETag changé et empreinte `grid_hash` différente). Une faute qui demeure lève `regrille.GridError`, et non une
  `ValueError` : le journal dit que la grille a changé, pas qu'une grandeur manque. Les appliquer prend quelques dizaines
  de millisecondes par grandeur.
- **Le réseau** : environ 28 requêtes par heure, 2 600 par passage. La taille du fichier vient de l'en-tête
  `Content-Range` de la première requête, qui demande le dernier bloc (pas de requête HEAD). Chaque requête est reprise
  quatre fois en tout après une erreur passagère (coupure, délai, 5xx, réponse tronquée en plein corps ou plus courte que
  la plage) ; 403, 404 et 416 ne sont pas repris. Une coupure qui persiste fait échouer l'heure avec son erreur, jamais
  avec "grandeur absente".
- **L'index** garde `"model": "dwd_icon"`, que l'app connaît (elle affiche "ICON"), à la racine et dans chaque famille
  d'ICON ; il gagne à la racine `"source_model": "dwd_icon_global_native"`, le jeu de données lu. Chemins, canaux, codages
  et autres champs ne changent pas.
- Pour comparer, `python prepare.py sortie --model dwd_icon --limit 2` refait encore les tuiles depuis l'ancienne grille
  régulière (le calcul du 30 novembre 12 h, tant qu'Open-Meteo le garde).

## Les modèles fins

En plus d'ICON mondial, l'atelier prépare cinq modèles, chacun avec son calcul, ses heures, sa zone et son manifeste, pour
que la carte suive la source de l'accueil et zoome à la finesse du modèle (`modeles.py`, `grilles.py`, `source_modeles.py`) :

| Clé      | Modèle             | Jeu d'Open-Meteo             | Zone                   | Niveaux        | Calculs, horizon |
|----------|--------------------|------------------------------|------------------------|----------------|------------------|
| `ifs`    | ECMWF IFS 9 km     | `ecmwf_ifs`                  | monde ; niveau 3 sur l'Europe, l'Afrique et le Moyen-Orient (45° S à 75° N, 30° O à 75° E) | 0, 1, 2, 3 | 4 par jour ; 360 h à 0 et 12 h, 144 h à 6 et 18 h |
| `gfs`    | GFS 0,13°          | `ncep_gfs013`, `ncep_gfs025` | monde ; niveau 4 sur la même zone fine qu'ECMWF (tuiles de 22,5° : 45° S à 90° N, 45° O à 90° E) | 0, 1, 2, 4 | 4 par jour, 384 h |
| `arpege` | ARPEGE Europe 0,1° | `meteofrance_arpege_europe`  | 20 à 72° N, 32° O à 42° E | 2, 3        | 4 par jour, 102 h |
| `iconeu` | ICON-EU 7 km       | `dwd_icon_eu_native`         | 25 à 71,5° N, 25,125° O à 63,625° E | 2, 4, 5 | 4 principaux par jour, 120 h |
| `icon2i` | ICON-2I 2,2 km     | `italia_meteo_arpae_icon_2i` | 33,7 à 48,9° N, 3 à 22° E | 5, 6        | 2 par jour, 72 h |

L'atelier en garde 180 h au plus, au pas d'ICON mondial (heure par heure jusqu'à `source_icon.HOURLY_HOURS`, puis de 3 en 3).

```
python prepare.py sortie --modeles icon2i --seulement-modeles --limit 2 --cache cache
        un passage de modèle : ses tuiles, son altitude et icon2i/manifeste.json (pas d'index.json) ;
        sortie 0 : fait, 1 : un modèle a échoué (le minuteur relance), 2 : aucun calcul complet
python prepare.py sortie --entrees-modeles tous --altitude-icon
        le passage d'ICON mondial, avec les entrées fixes des modèles dans l'index et l'altitude d'ICON (layers.height)
```

- **Un manifeste par modèle**, comme le satellite et les stations : chaque passage d'un modèle écrit `<clé>/manifeste.json`
  (son calcul, ses couches, ses niveaux, son altitude) et rien d'autre ; l'index ne porte que l'entrée fixe de chaque modèle
  (`models.<clé>`, `modeles.index_entry`), qui dit où lire ce manifeste. Aucun passage de modèle ne réécrit `index.json`.
- **Mêmes tuiles que les familles d'ICON** : chaque modèle écrit vent, air, ciel, nuages, précipitations et soleil (pas de
  soleil pour ARPEGE, qui n'a pas le rayonnement direct) par les fonctions de codage de ces familles, dans
  `<clé>/<dossier>/` (`ifs/t/...`). Les familles d'ICON ne changent pas : `comparer.py` trouve les tuiles d'ICON mondial
  identiques octet pour octet avec ou sans les options des modèles, une fois retirés du nouveau site les dossiers que ces
  options ajoutent (`<clé>/` et `h/`), et ne relève dans l'index que les champs ajoutés (`models`, `layers.height`).
- **Regrillage au plus proche voisin**, comme ICON mondial : les indices de chaque modèle vers sa fenêtre (la grille de son
  niveau le plus fin, alignée sur les tuiles de son niveau le plus large) sont calculés une fois (quelques secondes) et
  gardés dans `--poids` (ou le dossier des téléchargements), sous-dossier `modeles/`. Pour ICON-EU (grille native), l'ETag
  du fichier des coordonnées est relu à chaque passage, comme pour ICON mondial : coordonnées changées, indices et altitude
  refaits. Hors de la zone d'un modèle régional, les tuiles prolongent le bord ; le manifeste donne la `zone` que l'app ne
  dépasse pas, et `margin`, la bande du bord qu'elle évite (ICON-2I).
- **Deux fenêtres pour ECMWF** (`modeles.Modele.windows`, `split`, décision du 3 décembre 2026 : alléger GitHub Actions) :
  son niveau 3 ne couvre qu'une zone, si bien que regriller toute la Terre au 1/12° (9,3 millions de points) ne servait qu'à
  en tirer les niveaux 0 à 2 par moyennes. Les niveaux 0 à 2 viennent maintenant d'une fenêtre mondiale au 0,25° (1 million de
  points) où chaque maille prend la **moyenne des points natifs qui y tombent** (`grilles.Block`, le maximum pour les rafales,
  le plus proche voisin pour une maille vide près des pôles), et le niveau 3 d'une fenêtre au 1/12° sur sa seule zone
  (1,8 million de points), au plus proche voisin comme avant. Chaque heure n'est lue qu'une fois (`source_modeles.View`).
  Mesuré sur 3 heures réelles depuis le cache : calcul des tuiles 6,1 s au lieu de 11,2 s, soleil 0,36 s au lieu
  de 1,2 ; niveau 3 identique octet pour octet ; niveaux 0 à 2 proches (au niveau 2 : 0,06 °C, 0,07 m/s, 1,2 % de nuages
  bas d'écart moyen). Les autres modèles gardent une seule fenêtre.
- **Lecture partielle** des fichiers horaires (`lecture_natif.py`) : seules les grandeurs utiles sont lues (49 Mo pour une
  heure d'ECMWF sur 129 Mo).
- **Grandeurs absentes** tirées des autres : vent d'ICON-2I (vitesse et direction), rafales et pression de GFS (`ncep_gfs025`),
  pluie sans `rain` (total moins neige), rayonnement direct ou diffus (global moins l'autre), pression d'ECMWF publiée en
  pascals (ramenée en hectopascals, l'unité se lit dans les valeurs). Les rafales ne descendent jamais sous le vent moyen.
- **Choix du calcul** : le dernier complet, décrit par `latest.json`, ou par le `meta.json` du calcul visé
  (`data_spatial/<jeu>/AAAA/MM/JJ/HHMMZ/meta.json`, même forme) ; quand `latest.json` est en cours, le calcul précédent. Pour
  ICON-EU, le dernier calcul principal (0, 6, 12, 18 h : les autres ne vont qu'à 30 h). Pour GFS, le complément à 0,25° du
  même calcul ; s'il est en retard, GFS part sans la couche du ciel et avec `wind.gusts: false`. Les calculs de 6 et 18 h
  d'ECMWF (144 h) finissent la semaine avec le calcul d'avant (`completed_from`).
- **Échecs nets** (pas de manifeste, sortie 1, celui en ligne reste) : calcul plus vieux que deux cycles plus son délai de
  parution ("source figée") ; grandeur attendue absente (`Modele.variables`) ou grille changée (`crs_wkt` comparé au
  catalogue, ou zone d'ICON-EU plus couverte) ; trop peu d'heures (toutes jusqu'à 48 h, 90 % des suivantes, couche par
  couche). Les familles laissées sont écrites au journal, heure par heure.
- **L'altitude et la part d'eau** de chaque modèle (fichier fixe `HSURF.om`, où l'eau, mer et lacs, vaut -999), en tuiles
  sans heure : `<clé>/h/` (champ `height` du manifeste) et, pour ICON mondial, `h/` (`layers.height`, famille faite une fois,
  `"kept": true`, avec `--altitude-icon`). Rouge et vert : altitude moyenne de la terre en demi-mètres depuis -500 m ;
  bleu : part d'eau. L'app s'en sert pour refaire le choix de cellule et la correction d'altitude de l'API d'Open-Meteo, et
  séparer la terre de l'eau comme le modèle les voit.
- Un modèle qui échoue est laissé (son dossier effacé), sans retenir les autres ni ICON mondial.
- Les tuiles sont encodées par plusieurs fils (`WRITERS`, au plus 8) : Pillow lâche le verrou de Python pendant l'encodage.

Le format, les niveaux, le manifeste et la règle de l'API sont décrits dans la note du couloir A4 (`format-tuiles-a4.md`,
hors du dépôt).

**Publication** (`publier_modeles.py`, lancé par `.github/workflows/modeles.yml`, un passage par modèle qui prépare et
publie dans le même job ; jamais par `vent.yml`) :

- `mawsim-<clé>-index` sert le manifeste (une minute de cache) et l'altitude du modèle ; `mawsim-<clé>-<famille>` chaque
  famille. Le code permet aussi `mawsim-<clé>-<famille>-<suffixe>` pour un niveau servi à part (`"worker": "fin"`) ou
  découpé par lignes de tuiles (`"parts"`), ce dont aucun modèle ne se sert depuis que les niveaux fins d'ECMWF et de GFS se
  limitent à la zone fine (`modeles.FINE_ZONE`, l'Europe, l'Afrique et le Moyen-Orient ; décisions du 3 décembre 2026).
  34 Workers pour les modèles (35 avec `mawsim-altitude`, celle d'ICON), chacun sous la garde de
  15 000 fichiers au pas horaire de 78 h (essai `test_every_worker_stays_under_the_guard_at_78_hours`).
- Chemins versionnés : une empreinte par famille, sur les fichiers de tous ses Workers ; ses tuiles sont rangées sous
  `<empreinte>/` dans chacun, et la `base` de chaque niveau ou part se termine par l'empreinte. Adresse d'une tuile :
  `base` (de la part qui contient sa ligne, sinon du niveau) suivie du `path` rempli, qui ne change pas.
- Envoi en deux temps par l'API de Cloudflare (`satellite_envoi.py`, `envoyer_fichiers` puis `mettre_en_ligne`), famille
  par famille, le soleil d'abord, le vent en dernier : les octets de tous les Workers de la famille, puis ceux du manifeste
  qui la décrit, rien ne changeant en ligne ; puis leurs mises en ligne à la suite (un PUT sans fichier par Worker) et celle
  du manifeste. L'empreinte précédente n'est pas gardée (elle doublerait les fichiers de chaque Worker) : seules ces mises
  en ligne, quelques secondes, plus la minute de cache du manifeste, ouvrent une fenêtre de 404 sur les anciennes tuiles de
  la famille ; l'app relit alors le manifeste sans son cache. Les familles pas encore envoyées gardent leur entrée en ligne
  (si elle a une heure à venir). wrangler, qui envoie et met en ligne Worker par Worker, ouvrirait une fenêtre de la durée
  de tout l'envoi de la famille (une minute ou plus pour les niveaux fins d'ECMWF et de GFS) ; il reste pour le vent.
- Échecs : une famille au-delà de la garde n'est pas envoyée, elle seule ; une famille dont les octets ne partent pas n'a
  rien changé en ligne et garde son entrée ; une famille dont une mise en ligne échoue après une autre réussie sort du
  manifeste ; un manifeste qui ne part pas arrête le passage ; un manifeste en ligne illisible autrement que par un 404
  (deux lectures) arrête le passage avant tout envoi. Toute famille en échec fait finir le passage en échec.
- Une famille dont tous les Workers servent déjà l'empreinte (`empreinte.json`) n'est pas renvoyée.
- `index.json` n'est jamais écrit par ces passages : son entrée fixe `models.<clé>` reçoit sa `base` (l'adresse de
  `mawsim-<clé>-index`) au passage du vent, par `publier.add_models`, si le manifeste répond avec une heure à venir ; un 404
  ou un manifeste sans heure à venir la retire, une autre erreur reprend l'entrée de l'index en ligne (règle des stations).

Essai à blanc : `python publier_modeles.py SITE --modele ifs --sans-envoi` range les Workers dans `cloudflare-envoi/` et
écrit le nombre de fichiers de chacun face à la garde. Essais : `test_publier_modeles.py`.

## Lire une tuile

Le nord est en haut. Chaque tuile partage sa dernière ligne et sa dernière colonne avec ses voisines.

- rouge : vent vers l'est (u), de -50 à 50 m/s ;
- vert : vent vers le nord (v), de -50 à 50 m/s ;
- bleu : rafales, de 0 à 70 m/s.

Codage par une racine, fin près de zéro : pour le rouge et le vert, `x = (octet - 127,5) / 127,5`, puis
`valeur = signe(x) * x² * 50` ; pour le bleu, `x = octet / 255`, puis `valeur = x² * 70`.

## Nuages, précipitations et soleil

Trois familles horaires d'ICON pour les couches Nuages et Soleil de l'application. Mêmes heures, mêmes niveaux et mêmes
tuiles que l'air et le ciel. La note de format complète (décodage, plages, exemples) est tenue à côté de l'application.

- `n/` (nuages) : rouge, nuages bas ; vert, moyens ; bleu, hauts. De 0 à 100 %, octet = % x 2,5. Valeurs de l'instant.
- `p/` (précipitations) : rouge, pluie (pluie et averses) ; vert, neige (en eau) ; bleu, le reste du total d'ICON,
  gardé au-delà de 0,25 mm sur le pas (clé d'index `graupel`). Ce reste, pris d'abord pour de la neige roulée, n'était que
  la pluie ou la neige faibles que perdait l'ancienne grille régulière ; sur la grille native il ne dépasse pas 0,10 mm et
  le canal bleu reste vide (mesure du 2 décembre 2026). En mm par heure,
  moyenne du pas écoulé, racine jusqu'à 60 comme la pluie du ciel : `valeur = (octet / 255)² x 60`. La pluie du ciel (`s/`)
  reste le total, inchangée.
- `r/` (soleil) : rouge, rayonnement global (direct + diffus, W/m², octet x 5) ; vert, ensoleillement (minutes de soleil par
  heure, octet / 4) ; bleu, 0. Moyennes du pas écoulé.

L'ensoleillement n'est pas dans ICON : `familles/soleil.py` le calcule comme Open-Meteo calcule son `sunshine_duration`
(portage de `Zensun.calculateBackwardsSunshineDuration`) : le rayonnement direct est ramené à un plan perpendiculaire au soleil
(DNI) avec la hauteur moyenne du soleil sur la partie du pas où il est levé, et la part ensoleillée du pas monte de 0 à 1
entre 60 et 180 W/m² autour du seuil de 120 W/m² de l'OMM. Sur un pas de trois heures, le rayonnement est d'abord réparti sur
chaque heure selon la hauteur du soleil, puis l'ensoleillement est compté heure par heure.

L'heure du calcul (la première) n'a ni précipitations ni rayonnement dans le fichier d'ICON : `p/` et `r/` commencent une
heure plus tard que `n/`.

## Poussière et UV (CAMS)

Deux familles tirées de CAMS, le service de surveillance de l'atmosphère de Copernicus (calculé par ECMWF), que publie
Open-Meteo sous le nom `cams_global` : un calcul toutes les 12 heures (0 h et 12 h UTC), terminé vers 10 h 30 UTC pour celui
de 0 h, 121 échéances horaires (0 à 120 h), une grille mondiale à 0,4° (451 x 900 points). Ce calcul n'est pas celui d'ICON :
chaque entrée d'index porte `run`, `received` et `source_modified` de CAMS. La note de format complète (décodage, plages,
exemples) est tenue à côté de l'application.

- `d/` (poussière) : rouge, poussière près du sol en µg/m³ (`dust`), codée par un logarithme qui garde les quelques µg/m³ des
  jours calmes et les tempêtes de plusieurs milliers : `valeur = 1 x (exp(octet / 255 x ln(10001)) - 1)`, de 0 à 10000 ; vert,
  épaisseur optique des aérosols (`aerosol_optical_depth`, racine jusqu'à 5) ; bleu, 0. CAMS ne calcule la poussière que
  toutes les trois heures (les fichiers des heures intermédiaires ne l'ont pas) : `d/` n'a que les heures rondes de 3 en 3.
- `u/` (UV) : rouge, indice UV (`uv_index`) ; vert, indice UV par ciel clair (`uv_index_clear_sky`) ; au dixième
  (`indice = octet / 10`, de 0 à 25,5) ; bleu, 0. Heure par heure sur 78 h à partir du calcul d'ICON, puis toutes les trois
  heures, comme les familles d'ICON.

Deux niveaux de tuiles seulement, ceux du vent à 1° (niveau 0) et à 0,5° (niveau 1) : la grille de CAMS est à 0,4°, un niveau
au quart de degré serait du lissage pur. Le niveau 1 est un rééchantillonnage bilinéaire de la source sur la maille de 0,5° ;
le niveau 0 en est la moyenne 3 x 3. Les heures commencent au calcul d'ICON (celui du vent) : les heures de CAMS d'avant sont
passées.

## La mer

`mer.py` ajoute deux familles de tuiles, prises dans les modèles océaniques de Météo-France que publie
Open-Meteo (un douzième de degré, mondiaux) :

- `m/` : température de l'eau, toutes les 6 heures. Rouge et vert : centièmes de degré depuis -5 °C, sur
  deux octets (fort puis faible).
- `c/` : courants de surface, toutes les 3 heures. Rouge : courant vers l'est ; vert : courant vers le nord,
  de -3 à 3 m/s, codés par la même racine que le vent.

Dans les deux, le bleu dit ce que vaut le point : 0, pas de valeur (la terre) ; 255, le large (les quatre
mailles du modèle autour du point sont en mer) ; 128, une valeur de bord. Les valeurs sont prolongées de
trois mailles vers la terre, pour que l'application colorie la mer jusqu'à la vraie côte et efface
elle-même ce qui dépasse. Elle ne garde que les eaux reliées au large : une lagune fermée, que le modèle
ne voit pas, reste sans couleur.

La mer a un niveau de plus que le vent, le niveau 3, au douzième de degré : tuiles de 15° de côté (288 pour
le monde). `index.json` décrit ces familles sous `layers.sea` et `layers.current`, avec leurs propres
niveaux et leurs heures. Une famille qui n'a pas pu être préparée est simplement absente de l'index.

## Les vagues

`familles/vagues.py` écrit la famille `w/` (`layers.waves`) pour la couche Vagues et houle de l'application : l'état total de la
mer (vagues, houle et mer du vent réunies) en **hauteur** (rouge, au dixième de mètre jusqu'à 25,5 m), **période** moyenne (vert,
au dixième de seconde) et **direction** d'où viennent les vagues (bleu, 6 bits forts, secteurs de 5,625 degrés), avec dans les 2
bits faibles du bleu ce que vaut le point (0 rien, 1 bord ou prolongé vers la terre, 2 large). Tous les octets servent : un seul PNG
par tuile. La note de format complète (décodage, direction, exemples) est tenue à côté de l'application
(`couloirs/format-tuiles-a3.md`).

**La source** (mesures du 2 décembre 2026 sur les fichiers `data_spatial` d'Open-Meteo) :

| | `meteofrance_wave` | `ecmwf_wam025` | `ncep_gfswave016` |
|---|---|---|---|
| Maille | 1/12° (9 km), 2041 x 4320 | 0,25° (28 km), 721 x 1440 | 1/6° (18 km), 406 x 2160 |
| Couverture | monde, de 80° S à 90° N | monde | **15° S à 52,5° N seulement** : ni océan Austral, ni Islande, ni Norvège |
| Calculs | 0 h et 12 h UTC, publié 12 h plus tard | 0, 6, 12, 18 h, publié 8 h plus tard | 0, 6, 12, 18 h, publié 4 à 5 h plus tard |
| Échéances | 88 : toutes les 3 h, de 21 h avant le calcul à 10 jours | 85 : 3 h puis 6 h, 15 jours | 209 : 1 h puis 3 h, 16 jours |
| Grandeurs | 12 : hauteur, période, direction des vagues, de la houle, de la houle secondaire, de la mer du vent | 4 : hauteur, période, période du pic, direction (vagues seules) | 15 : les mêmes que Météo-France, plus la troisième houle |
| Direction | **vers où** vont les vagues, de -180 à 180 | d'où elles viennent, 0 à 360 | d'où elles viennent, 0 à 360 |
| Mailles de mer, golfe de Tunis et cap Bon (36 à 38° N, 9,5 à 11,5° E) | 337 | 53 | 113 |
| Fichier d'une échéance | 26,8 Mo | 1,4 Mo | 4,4 Mo |

Météo-France est retenu : la maille la plus fine (6 fois plus de mailles de mer au cap Bon qu'à 0,25°), le monde entier, toutes les
grandeurs (la houle et la mer du vent, pour plus tard), dix jours, et les mêmes mailles que la température de l'eau et les courants
de `mer.py` (même grille de 2041 x 4320 points : on réutilise `mer.lattice`, `mer.open_sea`, `mer.extend`, `mer.coarser`, donc le
même découpage à la côte). Ce que ce choix coûte : un calcul qui arrive 12 heures après son heure (à sa publication, l'heure présente est déjà
à 12 h d'échéance, et le calcul sert jusqu'à 24 h d'âge), et une côte tenue à distance (le premier point de mer du modèle est parfois à 2 mailles, 18 km, de la côte tunisienne : le prolongement de 3 mailles
la rattrape). `ecmwf_wam025` est le repli naturel (même convention que l'API, plus rapide à arriver, mais trois fois plus grossier) ;
`ncep_gfswave016` est écarté pour sa couverture.

**La convention de direction** : le fichier de Météo-France donne la direction **vers où** vont les vagues, de -180 à 180 degrés ;
les autres modèles, et l'API marine d'Open-Meteo, d'où elles viennent, de 0 à 360. Vérifié le 2 décembre 2026 sur 20 points du
globe tirés au hasard parmi ceux où la mer du vent domine, et quatre directions (vagues, vagues du vent, houle, houle secondaire) :
`API = fichier + 180 (modulo 360)` sur les 80 valeurs, sans une exception. Contrôle indépendant : les vagues du vent, là où elles
dominent, viennent de la direction du vent de l'API d'Open-Meteo à 3,8° près en moyenne. L'atelier ajoute 180 et publie la
convention de l'API, que l'application affiche déjà. Si Open-Meteo changeait la convention du fichier, `check_convention`
refuserait l'heure (la direction de Météo-France a des valeurs négatives) plutôt que d'écrire des vagues renversées.

**La direction**, comme les courants, est moyennée en vecteur (sinus et cosinus), jamais en angle : la moyenne de 359 et de 1 degré
est le nord, pas le sud. Le secteur (6 bits) n'est que le codage du résultat : l'app doit décoder chaque point en vecteur avant
d'interpoler.

**La mer, découpée à la côte** comme `mer.py` : la terre sans valeur, la mer prolongée de trois mailles vers la terre, le large
distingué du bord. Niveaux de tuiles : 1°, 0,5°, 0,25° et 1/12° (la finesse du modèle, pas plus : 288 tuiles de 15° pour le
monde au niveau le plus fin). Toutes les tuiles du monde sont écrites, celles de la terre aussi (500 octets) : l'app ne rencontre
jamais de tuile absente, ce que son lecteur de tuiles ne supporte pas. Le bord prolongé grandit avec le niveau : les niveaux 0 à 2
sont des moyennes du niveau 3 sur des fenêtres de 13, 7 et 3 points, et un point existe dès qu'un seul point de sa fenêtre a une valeur
(distance maximale à la mer du modèle : 4,2 points de 1/12° au niveau 3, 5,7 au niveau 2, 8,5 au niveau 1, 12,7 soit 118 km au niveau 0) ;
l'état 1 dit "une valeur, pas du large", jamais "près de la côte" (note de format, "Ce que l'état 1 garantit").

**Les heures** : à partir de l'heure du calcul de Météo-France, toutes les 3 heures pendant 48 h puis toutes les 6 heures jusqu'à 8
jours et demi (43 heures). La liste ne dépend que du calcul, pas de l'heure du passage : deux passages sur le même calcul écrivent
exactement les mêmes fichiers, et `publier.py` ne renvoie pas le Worker (son empreinte est la même). Les tuiles d'une heure sont
`w/AAAAMMJJHH/<niveau>/<ligne>-<colonne>.png`.

**Poids** (mesure du 2 décembre 2026, calcul de 0 h UTC, voir le rapport A3 pour le détail) : 2,65 Mio par heure, 330 tuiles par
heure, soit 14 190 fichiers et 114 Mio (119,5 Mo) pour un calcul entier, dont 86 Mio au niveau le plus fin (12 384 fichiers de 7 Ko
en moyenne ; le plus gros fichier pèse 30 Ko). C'est sous la garde de 15 000 fichiers par Worker de
`publier.py` (14 192 avec `_headers` et `empreinte.json`) : la famille a son Worker, `mawsim-vagues`, sans découpage par niveaux.
Elle ne tient que parce que les heures sont de 3 h puis de 6 h : heure par heure, 330 tuiles dépasseraient la garde dès 46 heures.
Passer à plus de 45 heures par calcul demandera le découpage par niveaux de la section "Cloudflare" ci-dessous. Une heure demande 27 Mo de téléchargement et 12 s de calcul : le passage entier a pris 8 à 10 minutes sur un
ordinateur de bureau (1,15 Go à télécharger : c'est le réseau qui limite, pas le calcul).

**Quand**, côté hébergement : le calcul de 0 h de Météo-France est publié chez Open-Meteo vers 12 h UTC, celui de 12 h vers minuit.
L'atelier le lit au prochain passage d'ICON (le minuteur ne regarde pas `meteofrance_wave/latest.json`) : jusqu'à 6 heures de
retard. Faire lancer le passage par le minuteur dès que le calcul de Météo-France est complet reste à faire (couloir H).

**Le cache d'Actions** (`--vagues-cache DOSSIER`, `vent.yml`) : un passage d'ICON sans nouveau calcul de Météo-France ne retélécharge pas
1,15 Go. Après un calcul entier, `familles/vagues.py` garde dans le dossier les tuiles `w/` et leur entrée d'index (`vagues.json`, avec
la clé du calcul, `2026120200`) ; le workflow le sauve sous la clé `vagues-<calcul>`, le restaure au passage suivant
(étape "Calcul de Météo-France (vagues)", qui lit `latest.json` et ne rend rien tant que le calcul n'est pas complet), et la famille
le reprend si le calcul, les heures et le nombre de tuiles de chaque heure sont les mêmes. L'entrée reprise est celle du premier
passage, `received` compris : les tuiles et l'index sont les mêmes d'un passage à l'autre, et le Worker n'est pas renvoyé. Un cache abîmé,
d'un autre calcul ou d'autres heures est refait ; une préparation coupée (heure ratée, échéance) n'est pas gardée.

**L'échéance** : l'étape des vagues n'ouvre plus aucune heure passé `DEADLINE` (20 minutes) depuis son début. Les heures en cours se
terminent, l'entrée ne porte que les heures faites (le début de la liste), le journal dit combien n'ont pas été ouvertes, et le vent, le
feu et la publication ne dépendent pas du serveur de Météo-France. Le passage suivant (ICON) refait le reste.

**Entrée gardée quand le calcul manque** : `publier.CLOUDFLARE_SEUL = ("waves",)` (le nom date du temps où GitHub Pages ne recevait pas
les vagues ; il est gardé pour les couloirs qui le citent). Quand une de ces familles manque au site (calcul de Météo-France pas prêt,
serveur muet, échéance sans aucune heure faite), l'index de Cloudflare garde son entrée en ligne, marquée `"kept": true`, que son Worker
sert encore, tant qu'il lui reste une heure à venir (sinon elle est retirée).

**Houle et mer du vent** ne sont pas préparées : le pixel est plein. Au même format, la houle principale (`swell_wave_*`) pèse
4,2 Mo par heure et la mer du vent (`wind_wave_*`) 4,0 Mo (mesures d'une heure) ; chacune serait une famille de plus, avec son
Worker de 14 190 fichiers.

Essai : `python prepare.py sortie --limit 2 --familles vagues` (deux heures, une demi-minute plus le téléchargement) ; essais sans réseau :
`python -m pytest test_vagues.py`.

## Le relief

`relief.py` fabrique **une fois** les tuiles d'altitude de la **terre seule** que l'application ombre (couche "hillshade" de MapLibre) :
les Terrain Tiles d'AWS qu'elle lisait jusqu'ici contiennent aussi les fonds marins (ETOPO1 et d'autres), ombrés comme des montagnes, et la
mer paraissait en relief. Ce n'est pas une famille de tuiles du calcul d'ICON : elle ne change pas d'un passage à l'autre, se fait par le
workflow `relief.yml` (lancé à la main, sans calendrier) et vit dans ses propres Workers.

**Comment, tuile par tuile** (même grille qu'AWS : `z/x/y`, 256 pixels, Mercator, codage Terrarium `altitude = R x 256 + G + B / 256 - 32768`) :

1. la tuile d'AWS ;
2. la part de terre de chaque pixel, dans les polygones de terre d'OpenStreetMap (osmdata.openstreetmap.de, licence ODbL, mention
   "(c) contributeurs OpenStreetMap"), les mêmes côtes que le fond de carte (OpenFreeMap) : dessinés à 4 x 4 fois la taille puis moyennés, le
   bord de côte est fondu au pixel près ;
3. altitude publiée = part de terre x altitude d'AWS : la **mer à 0 m** (plate : l'ombrage n'y trace rien), la terre telle quelle, **y compris
   sous le niveau de la mer** (une dépression intérieure vers -17 m, la mer Morte vers -430 m). Une terre plus basse que `LOWEST_LAND` (-450 m,
   sous la rive de la mer Morte) est un fond marin qui a débordé sur un pixel côtier : elle passe à 0 m.

Une tuile qui n'a que de la mer **n'est pas publiée**. Pourquoi 0 m plutôt qu'un trou : MapLibre ne sait pas ombrer un pixel "absent" ; 0 m est
plat, sans ombre. Planches (couloirs/planches/a8-relief/) : AWS tel quel contre mer à 0 m avec masque dur, puis avec bord fondu (retenu), sur une
côte basse et une île montagneuse ; une dépression intérieure reste telle quelle.

**Le trait de côte** (mesuré le 2 décembre 2026, 10 côtes du monde, aux zooms 8, 9 et 10 ; écart moyen de la côte à celle des polygones complets
d'OpenStreetMap, en pixels de tuile, médiane et pire cas) :

| Source | Zoom 8 | Zoom 9 | Zoom 10 |
|---|---|---|---|
| OpenStreetMap simplifié (24 Mo, pour les zooms 0 à 9) | 0,16 px (74 m), pire 0,27 | 0,26 px (62 m), pire 0,33 | 0,43 px (53 m), pire 0,52 |
| Natural Earth 10 m | 0,84 px (401 m), pire 2,2 | 1,6 px (386 m), pire 6,8 | 2,8 px (315 m), pire 7,6 |
| masque au douzième de degré (`masque-mer.png`) | 3,2 px (1,6 km), pire 12 | 5,4 px (1,2 km), pire 60 | 6,0 px (0,7 km), pire 41 |

Natural Earth et le masque de `masque_mer.py` sont trop grossiers dès le zoom 8. Les polygones **simplifiés** d'OpenStreetMap suffisent aux zooms 0 à 9
(moins d'un tiers de pixel d'écart) ; le zoom 10 lit les polygones **complets** (950 Mo, 850 000 polygones, lus en 15 s).
**Les lacs** : pour OpenStreetMap un lac est de la terre (seule la côte compte) et AWS les donne plats, à leur altitude (vérifié sur les dix plus grands :
Supérieur 179 m, Michigan et Huron 175 m, Baïkal 449 m, Victoria 1134 m...), sans fonds : ils restent tels quels. La mer Noire, la mer d'Azov, la mer
Baltique et la **mer Caspienne** sont des côtes pour OpenStreetMap : de la mer, à 0 m (la Caspienne est à -28 m, la côte y fait une marche de 28 m).

**La couverture** (`LAYERS`, de la plus grossière à la plus fine ; une tuile n'est publiée que si elle touche de la terre) :

| Couche | Zooms | Zone | Tuiles de terre | Workers |
|---|---|---|---|---|
| monde | 0 à 7 | monde | 11 664 | 1 |
| monde sauf l'Antarctique | 8 | de 60 S à 85 N | 16 688 (30 574 avec la glace) | 2 |
| europe, Afrique du Nord, Moyen-Orient | 9 | de 25 O à 65 E, de 10 à 72 N | 11 466 | 1 |
| Méditerranée, Maghreb, Proche-Orient | 10 | de 18 O à 62 E, de 14 à 48 N | 20 316 | 2 |

Soit **60 134 fichiers dans 6 Workers**, au plus 14 500 chacun (garde de 15 000, `MAX_FILES`) : `mawsim-relief` (zooms 0 à 7, et le manifeste),
`mawsim-relief-2` et `-3` (zoom 8, deux bandes de latitude), `-4` (zoom 9), `-5` et `-6` (zoom 10, deux bandes). Une vingtaine de Workers sont déjà pris sur
les 100 du compte. Tailles mesurées sur des tuiles prises au hasard : 42 Ko au zoom 2, 22 au 5, 35 au 7, 50 au 8, 69 au 9, 53 au 10 ; soit environ
**3,2 Go** en tout. Une tuile prend 0,75 s à lire chez AWS (douze fils en parallèle) et 13 à 22 ms de calcul : une partie de 10 000 tuiles, environ un quart d'heure.
Le monde entier au zoom 9 coûterait 116 150 tuiles (8 Workers de plus), au zoom 10 des centaines de milliers : ces zooms ne sont publiés que pour des zones
(une ligne de `LAYERS` de plus). **Au-delà de ce qui est publié**, l'app agrandit : hors de toute partie (zoom plus fin, région non couverte), elle lit la tuile
du zoom plus grossier qui la couvre et en agrandit un morceau en interpolant les altitudes ; dans la zone d'une partie, une tuile absente est de la mer, plate.

**Les parties** : `python relief.py plan` compte les tuiles de terre de chaque couche et les range en parties d'au plus `MAX_FILES` fichiers, par zooms puis
par bandes de latitude aux bords de tuiles. Une tuile est de la partie dont les zooms contiennent le sien et dont les bornes contiennent **son centre**
(ouest et sud inclus, est et nord exclus) : la même règle côté atelier (`in_part`) et côté application, essayée sur 7 101 tuiles qui lui sont données
(`python relief.py partage`, `app/src/test/resources/relief/partage.json`).

**Le manifeste** `relief.json`, servi par `mawsim-relief` : le codage, la taille des tuiles, les zooms, et pour chaque partie son adresse, ses zooms et ses bornes.
L'index n'en porte qu'une **entrée fixe**, `layers.relief` (`kind`, `base`, `latest`, `source`, `kept`), que `publier.py` (`add_relief`) écrit quand le manifeste répond et
reprend de l'index en ligne sinon, comme `layers.stations` : aucun calcul d'ICON ne refait le relief, et l'app garde les tuiles d'AWS tant que l'entrée manque.
Contrat pour l'app : `couloirs/format-relief-a8.md`.

**Le workflow** `relief.yml` (à la main) : `plan` lit les polygones et écrit `plan.json` ; `fabriquer` fabrique et publie chaque partie sauf la première, en parallèle ;
`premiere` fabrique et publie `mawsim-relief` et son manifeste **en dernier** : l'app ne voit le manifeste qu'une fois toutes les autres parties en ligne.
`relief_publier.py` range une partie comme les autres familles (liens durs, `_headers`, `empreinte.json` : une partie déjà servie à l'identique n'est pas renvoyée),
vérifie son compte de fichiers contre le plan et la règle de partage, refuse une partie hors de la garde de fichiers ou de taille.
Un passage d'essai sur une petite zone, sans rien envoyer : `python relief.py essai --sortie S --bornes OUEST SUD EST NORD --zooms 0 10 --simplifies DOSSIER`.
Dépendances : `requirements-relief.txt` (shapely, pyshp). Essais sans réseau : `python -m pytest test_relief.py`.

**Reprendre quelques parties** : l'entrée `parties` de `relief.yml` ("3,1" : la partie 3 puis la première ; vide : toutes) ne refait que celles-là, les autres Workers restent
tels quels ; "1" seule refait la première et le manifeste, sans matrice. Un numéro hors du plan arrête le plan. **Le plan et la fabrication suivent la même règle** : les polygones sont lus
avec une marge d'une tuile (`coast_for`), car une tuile dont le centre est dans la bande déborde d'une demi-tuile et sa terre peut n'être que dans ce débord (lancement du 3 décembre 2026 : la partie 3
a produit 8 283 tuiles pour 8 284 annoncées, la fabrication ne lisant que les polygones de sa bande). Une partie qui a **moins** de tuiles que le plan (sans terre à la fabrication) est publiée avec
un avertissement dans le journal et `"ecart"` dans son `empreinte.json` : une tuile absente est de la mer ; une partie qui en a **plus** est refusée.

**À savoir** : un trou d'AWS (des zéros là où la côte dit de la terre) est signalé dans le journal ("suspectes") sans arrêter la partie ; une tuile
qu'AWS n'a pas (404) n'est pas publiée et est comptée ; les polygones d'OpenStreetMap sont ceux du jour du lancement (la côte bouge peu, un nouveau lancement refait tout).
Les segfaults de GEOS (prédicats préparés lus par plusieurs fils) sont évités par un verrou autour des opérations de géométrie.

## Le masque de la mer

`masque.py` fabrique **une fois** le masque exact de la mer : pour chaque pixel, sa part en **mer ouverte** (reliée au large), sa part en **eau fermée** (de la
mer pour OpenStreetMap, mais que la règle ne relie pas au large : une lagune derrière un passage étroit, un port fermé, un chenal) et, dans la zone fine, sa part en
**eau intérieure** (un lac, une lagune cartographiée en lac, un réservoir, un étang : pour la côte d'OpenStreetMap, de la terre) ; la terre est le reste, sebkhas
et salines comprises. L'application s'en sert pour séparer la terre de la mer là où la côte d'un modèle météo est fausse
d'une maille. Comme le relief, ce n'est pas une famille du calcul d'ICON : workflow `masque.yml` (lancé à la main, sans calendrier), Worker `mawsim-masque`, entrée
fixe `layers.seamask` de l'index (`publier.py`, `add_seamask`, écrite quand le manifeste répond, reprise de l'index en ligne sinon). Contrat pour l'app :
`couloirs/format-masque-mer.md`.

**Les niveaux**, chacun sur la grille `z/x/y` de Web Mercator avec sa taille de tuile. Un pixel d'un niveau est la moyenne de 4 x 4 pixels du niveau plus fin
(256 x 256 pour la racine), tous dans une même tuile : **une tuile uniforme n'est pas publiée**, le niveau plus large a exactement sa valeur au même endroit, et la
racine est toujours publiée.

| Niveau | Zoom | Taille | Pixel (équateur ; 37° N) | Zone |
|---|---|---|---|---|
| `racine` | 0 | 256 px | 156 km (une tuile du zoom 8) | le monde |
| `monde` | 6 | 1 024 px | 611 m ; 488 m | le monde |
| `zone` | 8 | 1 024 px | 153 m ; 122 m | de 18,28° O à 61,88° E, de 13,92 à 47,99° N |
| `fin` | 10 | 1 024 px | 38 m ; 30,5 m | la même |

La zone fine est celle du relief au zoom 10 (Méditerranée, Maghreb, Proche-Orient), calée sur les bords des tuiles du zoom 8 : les tuiles du niveau `fin` sont
exactement les filles de celles du niveau `zone`. Une tuile est d'un niveau si son zoom est celui du niveau et son centre dans ses bornes (la règle du relief).

**Le codage** : PNG RVB sans canal alpha ; rouge = part de mer ouverte, vert = part d'eau fermée, bleu = part d'eau intérieure, en 255es ; terre = 255 - rouge -
vert - bleu. Le manifeste a un champ `inland` quand le bleu est rempli (zone fine) ; un lecteur qui ignore le bleu y voit de la terre.

**Les eaux intérieures** (le bleu) : les eaux dormantes et permanentes qu'OpenStreetMap dessine dans la terre (lacs, lagunes cartographiées en lac, réservoirs,
étangs), lues chez **Overture Maps** (type `water` du thème `base`, tiré d'OpenStreetMap, ODbL ; fichiers GeoParquet publics lus par emprise avec DuckDB, fichier par
fichier avec reprises : `python masque.py eaux`). Écartés : cours d'eau, canaux, bassins, eaux usées, piscines, eaux intermittentes, salines, zones humides, et les
sebkhas et chotts par leur nom (OpenStreetMap ne les dit pas toujours intermittents). Elles sont dessinées comme la côte (dans la terre seulement) et ne passent
pas par la règle de la mer ; au niveau fin, un pixel n'a qu'une eau (un pixel de jonction prend toute son eau dans la plus grande part).

**La règle**, celle de la carte de la mer de l'app (`SeaReach`) faite une fois pour toute la zone :

1. le dessin : chaque pixel a 4 x 4 sous-pixels, de la terre si leur centre est dans un polygone de terre d'OpenStreetMap (complets dans la zone fine, simplifiés
   pour le monde ; nombre d'enroulement non nul, car les morceaux découpés se recouvrent de 50 m). Le remplissage est calculé sur les coordonnées de la grille
   entière : deux fenêtres qui se recouvrent dessinent les mêmes sous-pixels. Le dessin de Pillow (celui du relief) compte les bords d'un polygone et arrondit
   ses sommets dans la fenêtre ; il n'est pas employé ici ;
2. l'eau profonde : l'eau entière à plus de 350 m au sol (`CLEARANCE`) de tout pixel qui n'est pas de l'eau entière (distance euclidienne exacte, rayon ligne par
   ligne selon la latitude) : un passage de moins de 700 m ne relie rien ;
3. le large : les points où les quatre mailles du modèle de température de l'eau sont en mer (`mer.open_sea`, les départs de la carte de la mer) et, là où ce modèle
   n'a pas d'eau à moins d'une maille, les points d'eau à plus de 10 km de toute terre (`FAR` : la Caspienne, des eaux antarctiques) ;
4. la connexité de toute la zone : passe A, chaque tuile avec une marge (le rayon, les pas des angles et deux pixels) : son eau profonde et ses morceaux numérotés ;
   puis les morceaux de deux tuiles voisines qui se touchent par leur bord sont joints (union-find) ; un morceau est relié s'il est joint à un point du large par
   n'importe quel chemin. Le niveau fin est calculé sur la zone et un anneau d'une tuile autour. Rien ne dépend d'une fenêtre : une lagune ou un estuaire est
   ouvert ou fermé d'un seul tenant, sans couture aux bords des tuiles ;
5. passe B, chaque tuile : l'eau reliée reprend son bord jusqu'à la côte (l'eau entière à moins de 350 m, quelques pas de plus dans les angles, les pixels de côte qui
   la touchent), avec les bandes des huit tuiles voisines. Le reste de l'eau est fermé.

Le niveau du monde est fait de même à sa propre finesse hors de la zone fine (le rayon y passe sous le pixel aux latitudes moyennes : un passage d'un pixel d'eau
entière relie) ; dans la zone fine, le monde et la racine sont les moyennes du niveau fin. Le bord de 180° n'est pas raccordé.

**Mesures** (7 décembre 2026, côtes du 6 décembre, eaux intérieures d'Overture du 18 novembre, planète d'OpenStreetMap du 1er novembre ; ordinateur à
8 processus) : 12 209 tuiles (racine 1, monde 1 144, zone 1 129, fin 9 935) et le manifeste, 110 Mio, un seul Worker (12 212 fichiers avec `_headers` et
`empreinte.json`, sous la garde de 15 000), en 787 s de calcul, mesurées avec l'ordinateur à la limite de sa mémoire (jusqu'à 11 Go pour la fabrication et ses
processus, dont 4,8 Go pour ranger les eaux par tuile). Sans les eaux intérieures : 3 758 tuiles, 41 Mio, 249 s. Une tuile fine pèse 7,8 Ko en moyenne (99 Ko au
plus). Les eaux de la zone : 1 015 311 gardées sur 1 224 163 lues chez Overture, en 38 min depuis l'ordinateur au débit de sa liaison (1,5 à 3,6 Mo/s) et
3,2 Go de mémoire. Le rayon et le nombre de pas des angles sont pris ligne par ligne : le masque fait en tuiles fines de 2 048 pixels au zoom 9 a exactement
les mêmes pixels. Sur un runner de GitHub (4 processeurs, 16 Go), durée et mémoire non mesurées. Rien n'est refait par les passages d'ICON : relancer
`masque.yml` refait tout avec les côtes du jour et la dernière version d'Overture, et une tuile identique garde son empreinte (le Worker n'est pas renvoyé si
rien ne change, la date de fabrication du manifeste mise à part).

Un passage d'essai sur une petite zone, sans le monde et sans rien envoyer :
`python masque.py essai --bornes OUEST SUD EST NORD --complets DOSSIER --large FICHIER.om --sortie S` (tuiles, image de contrôle `controle.png`, comptes). Une heure du
modèle de la mer : `python masque.py large --sortie FICHIER.om`. Les eaux intérieures d'une emprise (la zone fine par défaut) :
`python masque.py eaux --sortie EAUX.pkl [--bornes OUEST SUD EST NORD] [--cache DOSSIER]`, à donner à `fabriquer` ou `essai` par `--eaux EAUX.pkl`. Dépendances :
`requirements-masque.txt` (scipy, shapely, pyshp, omfiles, duckdb). Essais sans réseau :
`python -m pytest test_masque.py` (le calcul par tuiles est comparé au même calcul sur un seul tableau, pixel à pixel).

## Le feu

`feu.py` ajoute la famille `f/` : le danger de feu, donné par l'indice forêt-météo (FWI, "Fire Weather
Index"), une image par jour, d'aujourd'hui (UTC) au dernier jour que sert le serveur (dix au plus), datée de
12 h UTC.

- Rouge et vert : l'indice sur deux octets (fort puis faible), par pas de 0,01 depuis 0 :
  `indice = (rouge * 256 + vert) * 0,01`.
- Bleu : 0, pas de valeur (la mer, un lac, un chott, le désert ou la glace, que le modèle ne calcule pas) ; 255, pleine
  terre du modèle (les quatre mailles du serveur autour du point ont une valeur) ; 128, une valeur de bord
  ou prolongée vers la mer. L'application ne lit une valeur que si le bleu vaut au moins 128.

Les données viennent du serveur cartographique du GWIS (Global Wildfire Information System) du service de
gestion des urgences de Copernicus : couche `ecmwf.fwi`, calculée par ECMWF, lue en image TIFF du monde
(5120 x 2560 mailles de 0,07°, 52 Mo par jour, une requête par jour). Dans ce TIFF, la valeur 0 veut dire
"pas de valeur". Chaque point des tuiles (1/12 de degré) est interpolé entre les quatre mailles qui
l'entourent, en ne comptant que celles qui ont une valeur, puis les valeurs sont prolongées de deux points
(environ 18 km) vers la mer, et vers la mer seulement : un point vide n'est rempli que s'il est à deux points
au plus d'un point de mer du modèle océanique de `mer.py` (`masque-mer.png`). L'application efface ce qui
dépasse sur l'eau avec la côte de son fond de carte. Les points vides de l'intérieur des terres (désert,
chott, lac, glace) restent sans valeur. Le masque ne couvre ni les grands lacs (lac Victoria) ni la mer
Caspienne : leurs bords ne sont pas prolongés. Quatre niveaux, comme la mer ; environ 330 tuiles et 3 Mo par
jour. `index.json` décrit la famille sous `layers.fire`.

`masque-mer.png` (4320 x 2161 points au 1/12 de degré, nord en haut ; blanc : mer) est fabriqué une fois par
`python masque_mer.py`, à partir d'une heure du modèle `meteofrance_sea_surface_temperature` : les côtes ne
changent pas. S'il manque, le feu est publié sans prolongement.

Le serveur renouvelle ses données une fois par jour, alors que le site est refait à chaque calcul d'ICON :
la tâche planifiée garde `f/` et son entrée d'index dans un cache (une clé par jour UTC), et `feu.py` les
reprend tant que le serveur n'a pas publié de jour de plus. Si le serveur du feu ne répond pas, le vent et
le reste sont publiés quand même, sans la famille `f/` (l'application retombe sur les images du serveur).

Essai, un jour : `python feu.py sortie --days 1`. Essais sans réseau : `python -m pytest` (ou `python -m unittest test_feu`).

## Les stations (SYNOP du service météo allemand)

Un passage à part, qui n'a rien à voir avec les calculs d'ICON : il publie les relevés mesurés des stations du monde pour
les bulles de la carte et la feuille de 24 heures. Il tourne dans son propre workflow, `.github/workflows/stations.yml`, à
:22 et :52 de chaque heure, et ne publie que le Worker `mawsim-stations` de Cloudflare.

**Source.** Le dossier de données ouvertes du Deutscher Wetterdienst (DWD), sans inscription :
`https://opendata.dwd.de/weather/weather_reports/synoptic/international/` (le sous-dossier `germany/`, qui ne couvre que
l'Allemagne, n'est pas lu). Il garde 24 heures en fichiers écrits toutes les cinq minutes, de deux sortes :

- `Z__C_EDZW_AAAAMMJJhhmmss_bda01,synop_bufr_..._MW_NNN.bin` : des messages BUFR (le monde, avec le nom et la position
  des stations) ;
- `gda01-synop-AAAAMMJJhhmm.txt` : des bulletins SYNOP en clair (`AAXX`). **Ce sont les seuls à porter la Tunisie**, le Maroc,
  l'Algérie, la Libye et quelques autres pays, qui n'envoient pas de BUFR au DWD.

Un message pour l'heure H arrive de 2 à 100 minutes après H (médiane 17 minutes, 9 sur 10 en moins de 40 minutes ; les
stations de l'INM tunisien arrivent ensemble, 18 minutes après l'heure ; elles ne relèvent que toutes les trois heures).

**Modules.** `synop_dwd.py` (liste du dossier, téléchargement ménagé : un fichier à la fois, 0,25 s de pause, cache ; seuls
les fichiers apparus depuis le passage d'avant sont lus), `synop_bufr.py` (BUFR par ecCodes, `pip install eccodes`, licence
Apache 2.0 ; découpe des messages par leur longueur et leur "7777", pour qu'un message abîmé ne retienne pas les autres),
`synop_tac.py` (bulletins en clair), `stations_catalogue.py` et `catalogue-stations.json` (nom et position des stations
dont le relevé n'arrive qu'en clair : NOAA ISD, plus le réseau de l'INM ; se refait à la main par
`python stations_catalogue.py isd-history.csv catalogue-stations.json`), `stations.py` (fusion, état, fichiers écrits),
`stations_publier.py` (le Worker). Les dépendances sont dans `requirements-stations.txt`, à part de `requirements.txt` pour
ne pas alourdir le passage des tuiles.

**Fusion.** Un même relevé (station, heure) peut arriver en BUFR et en clair, et plusieurs fois : on le fusionne valeur par
valeur, le BUFR l'emportant sur le clair. Accord des deux décodeurs sur 7 732 relevés lus des deux façons le 22 novembre
2026 (9 h à 18 h UTC) : nébulosité 100 %, temps présent 99,9 %, vent 99 %, température, point de rosée et pression 98 %,
direction 97 %, visibilité 93 %, rafale 90 %, à une tolérance de 0,15 °C, 0,15 hPa, 0,6 m/s ou 5 degrés. Les écarts de
température et de pression viennent surtout de stations australiennes (94xxx, 95xxx), ceux de visibilité de la Corée (47xxx) et
de l'Arménie (37xxx) où les deux messages ne disent pas la même chose.

**Fichiers écrits** (`couloirs/format-stations-a5.md` en donne le détail pour l'app) :

- `latest.json` : date, nombre de stations, liste des cases, gabarits des chemins, mention de source ;
- `dernier/N35E005.json` : les stations d'une case de 5 degrés (coin sud-ouest à 35 N et 5 E), avec leur position, leur nom
  et leur dernier relevé ;
- `serie/60715.json` : les relevés des 24 dernières heures d'une station, en colonnes.

**L'état** (tout ce qui a été décodé sur 24 heures, environ 1,5 Mo) passe d'un passage au suivant par le cache d'Actions
(`stations-etat/`, clé `stations-etat-<passage>`, le plus récent est repris). Sans état, ou avec un état de plus de 22
heures, le passage relit les 24 heures du DWD (500 fichiers, 23 Mo). `python stations.py SORTIE --etat ETAT --cache CACHE`,
et pour les essais `--maintenant`, `--depuis`, `--jusqua`, `--limit`.

**Cloudflare.** Un seul Worker à fichiers statiques, `mawsim-stations` (`python stations_publier.py SORTIE`), de même
nature que ceux des tuiles. L'index n'est pas renvoyé par ce passage : `publier.py` (fonction `add_stations`) écrit
l'entrée `layers.stations` (`kind`, `base`, `latest`, `source`, `kept`) quand le Worker répond, et la reprend de l'index en
ligne sinon. Une app installée qui lit `layers` y trouve une famille sans `path` et sans `times`, qu'elle ignore.

**Pourquoi pas sur GitHub Pages.** Chaque mise en ligne de Pages remplace tout le site. Publier les relevés toutes les demi-heures y
obligerait à renvoyer à chaque fois les 800 Mo de tuiles, ou à les effacer ; et GitHub limite les mises en ligne de Pages à
une dizaine par heure. Les Workers de Cloudflare sont indépendants : renvoyer `mawsim-stations` ne touche à aucun autre.

## Le satellite (Meteosat 12, EUMETView et Data Store)

Une image toutes les 20 minutes (heures nominales :00, :20 et :40 ; EUMETView en publie toutes les 10 minutes, une sur deux est
prise pour alléger la charge de GitHub Actions, décision du 3 décembre 2026) : l'opacité des nuages (rouge), la température de brillance à 10,5 µm (vert, le gris d'EUMETView
tel quel) et la pluie estimée H40B du H SAF (bleu, racine jusqu'à 60 mm/h), en tuiles de 375 mailles (376 points), RVB sans
alpha. Le contrat (zones, niveaux, codage, manifeste) est la note `format-tuiles-satellite.md`, tenue à côté de l'application.
Modules : `satellite.py` (le passage), `satellite_lecture.py` (EUMETView), `satellite_calcul.py` (géométrie, recette, fond),
`satellite_pluie.py` (fichier H40B, projection géostationnaire), `satellite_eumetsat.py` (connexion au Data Store),
`satellite_envoi.py` (envoi direct sur Cloudflare). Essais : `test_satellite.py` et `minuteur.test.mjs`.

**Le passage** (`.github/workflows/satellite.yml`, à part de `vent.yml`, un seul à la fois). Le minuteur le lance quand aucun
passage n'attend ni ne tourne et qu'aucun n'a commencé depuis 8 minutes (`WORKFLOW_SATELLITE`), et seulement quand l'image
doit être là : aux tours de H + 20 et H + 25 min pour les heures nominales :00, :20 et :40 (tours de :00, :05, :20, :25, :40 et
:45) ; celui de H + 25 ne relance que si celui de H + 20 n'a rien lancé. Si le dernier passage a été sauté (Cloudflare pas
allumé), il n'en relance qu'un par heure. EUMETView publie l'image de l'heure nominale H entre H + 17 min
30 s et H + 24 min 20 s (dix images relevées le 2 décembre 2026, le plus souvent vers 19 à 20 min ; le visible paraît parfois
avant l'infrarouge, parfois après). Le passage relit les capacités de `ir105_hrfi` et de `vis06_hrfi` toutes les 15 secondes
(avec un paramètre qui évite le cache de 120 s du serveur), 4 minutes au plus, et prend la plus récente des heures présentes
dans toutes les couches attendues, ramenée à son créneau de 20 minutes ; sans image, il sort en succès avec une ligne au journal. Le visible n'est attendu que s'il est encore produit : sa dernière image a moins de 20
minutes de retard sur celle de l'infrarouge. La nuit, sa dernière image est celle du soir : il n'est ni attendu ni lu. Le
soleil ne peut pas en décider, car le disque descend à 81° S, où il ne se couche pas en décembre. Puis le passage :

1. relit la légende de l'infrarouge (rampe 0 transparent, 1 `#FEFEFE`, 255 `#010101`) : si elle change, rien n'est publié ;
2. lit chez EUMETView, en une seule file de deux requêtes, les plus gros morceaux d'abord : l'infrarouge et le visible sur les
   points du niveau 3 (Europe et Méditerranée, 0,01°), du disque à 0,04° jusqu'à 81° (la Terre se voit jusqu'à 81,3° ; lu à
   0,02° puis moyenné jusqu'au 3 décembre 2026, quatre fois plus de points pour un écart sans biais), le
   visible sur les points du niveau 4 (zone fine, 0,005°) quand le soleil y passe 3° (son infrarouge est interpolé de la grille
   de 0,01°, sa maille native). Fond noir demandé (`BGCOLOR=0x000000`) : hors du disque, le serveur peindrait sinon du blanc
   (gris 255, +30 °C). Chaque réponse est contrôlée : le serveur rend l'image la plus proche quand l'heure demandée n'existe
   pas et le dit dans l'en-tête `Warning` ; une voisine n'est jamais prise. Une voisine du visible quand il est encore produit
   veut dire "pas encore paru" : l'image est relue plus tard. Le premier point valide au bord du disque est retiré (anneau trop
   froid) ;
3. lit la pluie H40B au Data Store d'EUMETSAT (ci-dessous), avant la lecture d'EUMETView, et la redemande une fois après si
   elle n'y était pas encore ; sans elle, l'image part sans pluie, absente de `rain_times` ;
4. écarte une image rayée (une rangée plus claire que ses voisines de plus de 10 gris au visible, plus froide à
   l'infrarouge, sur toutes les grilles lues) ;
5. compose l'opacité sur trois grilles (niveau 4 ; niveau 3 ; disque à 0,04° jusqu'à 81°), puis fait
   le niveau 2 depuis le 3, le niveau 1 en découpant le disque à 75°, et les niveaux 0,08° (tuiles de 30°) et 0,16° par moyenne
   des points fins (demi-poids aux bords de la maille) ;
6. écrit les 411 tuiles (375 du contrat et 36 au niveau 0,08°), envoie `mawsim-satellite-fin` (niveaux 3, 4 et 0,08°) puis
   `mawsim-satellite` (niveaux 0 à 2, manifeste `satellite.json`, fond de ciel clair, état). Rien n'est envoyé quand rien n'a
   changé ;
7. rattrape une image manquée des 6 dernières heures si le temps qui reste avant la parution de l'image suivante suffit pour une
   image comme celle qui vient d'être faite (avec une marge).

Heures publiées : les 18 images à 20 minutes des 6 dernières heures à tous les niveaux (le niveau 4 seulement de jour, sa
liste `times` est alors vide), puis les heures rondes jusqu'à 72 h aux niveaux 0, 0,08° et 1 (ces trois niveaux omettent
`times` : toutes les images). Le manifeste range les niveaux du plus grossier au plus fin et donne la zone de la grille de
H40B (`rain.zone`, 70° S à 70° N, 70° O à 70° E) : hors d'elle, la pluie est inconnue. Une image vraiment absente chez
EUMETView (pas de réponse à l'heure, plus de 40 minutes après) ou rayée n'est pas remplacée : elle manque au manifeste et
`etat.json` la note (`absentes`) pour ne pas la relire. Un échec passager (réseau, voisine, visible pas encore paru,
température à 2 m absente) est compté (`echecs`) ; au troisième, l'image est notée absente. Le manifeste est tiré des
fichiers eux-mêmes : une heure n'est listée à un niveau que si toutes ses tuiles y sont. Exemples :
`format-tuiles-satellite-exemple.json` (deux vraies images de nuit) et `format-tuiles-satellite-exemple-72h.json` (102 images,
synthétique), à côté de l'application.

**Sorties du passage.** Une panne extérieure (EUMETView, Data Store, Cloudflare injoignable, capacités illisibles pendant 4
minutes, EUMETView lui-même en retard de plus de 45 minutes) finit en succès avec un avertissement (`::warning::`) ; le passage finit en échec (un courriel de GitHub) seulement
quand il faut agir : plus de 80 minutes sans image publiée alors qu'EUMETView a une image d'au moins une heure plus récente
que notre dernière (la suivante de la nôtre y est alors depuis 40 minutes au moins : la panne est ici), plus de 3 heures sans
image quelle qu'en soit la cause, ou ce qui demande une personne : légende changée, jeton de Cloudflare refusé, mot
de passe EUMETSAT refusé, `etat.json` absent alors que le manifeste est en ligne. Ce dernier cas ne touche à rien. L'entrée
`repartir` de `satellite.yml` vide seulement le Worker dont `etat.json` manque ; l'autre garde ses tuiles et son état. Si c'est
le principal, ses fichiers du fond de ciel clair sont inconnus : le fond repart de zéro (comptes à 0, `fond_pret` faux, entrée
`layers.satellite` retirée de l'index jusqu'à ce qu'il soit de nouveau nourri). Les deux états présents : rien n'est vidé.
L'entrée `diagnostic` (fausse par défaut) écrit au journal, au début du passage et même sans image nouvelle chez EUMETView, la
structure seule du dernier fichier H40B paru au Data Store (heures essayées en remontant sur 2 heures) : dimensions,
variables et attributs, bornes et pas de `nx` et `ny`, et pour `rr` et `qind` les valeurs manquantes, le minimum, le maximum
et des centiles bruts, puis la position de quelques points dans la grille et la part de valeurs dans la garde ; rien du Data
Store (ni réponse, ni identifiant, ni jeton). Le passage continue ensuite normalement.

**Éclairs et masque de nuages (B').** Choix de l'utilisateur du 3 décembre 2026. **Éteint par défaut** (`SATELLITE_B_PRIME: "0"` dans
`satellite.yml`) tant que son contrôle n'a pas été jugé : éteint, le passage est celui d'avant B' (deux Workers, ni masque,
ni champ du manifeste). L'entrée `diagnostic` fait le contrôle sans rien publier de B' : structure et décodage du dernier
LI AFA et du dernier CLM, image composée aussi avec le masque (au journal, par zone, la part des points dont l'opacité
baisse et la baisse moyenne ; en artefact du passage, trois jours, les planches avec et sans masque sur la Méditerranée et
la zone fine, et la tuile d'éclairs du niveau 1 la plus fournie, décodée). Les deux produits du Data Store (sur la
grille de 2 km de FCI) se trouvent par la recherche publique, à la fenêtre exacte (leur nom porte l'heure de création), puis
se téléchargent avec le compte (`satellite_eclairs.py`). Éclairs LI AFA (`EO:EUM:DAT:0687`, fichier BODY d'environ 5 Mo par 10 minutes,
en ligne vers H + 10 min 45 s, jusqu'à une heure plus tard certains jours) : somme des deux fichiers de H - 10 à H + 10 (éclairs en 20 min), chaque pixel au point le
plus proche des niveaux 0 et 1 (le plus grand nombre), tuiles `e/` sur un troisième Worker, `mawsim-satellite-eclairs`,
gardées 6 heures, rouge en racine jusqu'à 200 ; fichiers en retard : rattrapés aux passages suivants tant que l'image a
moins de 3 heures. Masque de nuages CLM (`EO:EUM:DAT:0678`, 5,6 Mo, en ligne vers H + 17 min 50 s) : classes lues dans
`flag_meanings`, opacité fermée là où il dit ciel clair ou neige, sur toute la grille ; le manifeste liste les images
calculées avec lui (`cloud_mask_times`). La structure de LI AFA vient de satpy ; l'entrée `diagnostic` décrit les vrais
fichiers pour la confirmer.

**Pluie rattrapée.** H40B paraît au Data Store 22 à 29 minutes après l'heure nominale (36 à 54 minutes certains jours,
recherche publique du Data Store du 3 décembre 2026), souvent après le passage de l'image, qui part alors sans pluie. Chaque
passage suivant, avec ou sans image nouvelle, complète d'abord (`fill_rain`, trois images au plus, la plus récente d'abord,
s'il reste au passage 90 s avec une marge, sur ses 15 minutes) les images parties sans pluie depuis moins de 3 heures dont H40B a paru : il relit ses
propres tuiles `s/` de l'image chez les deux Workers (huit à la fois), garde le rouge et le vert à l'octet, met le bleu de
H40B (calculé comme pour une image), et publie le tout sous `r/{time}/{level}/{row}-{col}.png` (les tuiles `s/` sont
servies immuables, elles ne changent jamais à leur chemin ; `r/` l'est aussi), sans relire EUMETView. Le manifeste liste
l'heure dans `rain_fill.times` (pas dans `rain_times`) : l'app lit alors `rain_fill.path` pour cette heure. Les tuiles `r/`
ne restent que 6 heures. Coût mesuré hors réseau : décodage de H40B 1,4 s, pluie des niveaux 6,5 s, 375 tuiles relues et
réécrites 5,6 s ; avec la relecture et l'envoi des tuiles (environ 37 Mio dans chaque sens), 30 à 45 s par image complétée.

**La pluie, au Data Store.** Chez EUMETView, H40B paraît vers H + 39 min 30 s, trop tard pour le passage ; au Data Store
(collection `EO:EUM:DAT:1086`) elle paraît vers H + 17 min 40 s à H + 18 min 30 s. Licence : produit du H SAF, "Core" dans la
politique des données d'EUMETSAT ; le fichier demande la mention "Copyright EUMETSAT". Connexion version 2 avec le compte de
l'utilisateur (secrets `EUMETSAT_USERNAME` et `EUMETSAT_PASSWORD`) : le même échange que le client officiel EUMDAC 4.0.0
(formulaire du CAS, code PKCE pris dans le fragment de l'adresse de retour, jeton d'accès), codé avec la bibliothèque standard
dans `satellite_eumetsat.py`. Le jeton (8 h) est gardé d'un passage à l'autre dans le cache d'Actions (`jeton-eumetsat`),
chiffré avec une clé tirée de `CLOUDFLARE_API_TOKEN` (jamais du mot de passe ; ce jeton changé, le cache devient illisible et l'atelier se reconnecte) : environ 3 connexions au CAS par jour au lieu de 144 ; illisible, expiré ou refusé, le
passage se reconnecte, chaque fois avec une boîte à témoins vide. Un premier mot de passe refusé fait échouer un seul passage (un courriel), puis se
note dans `etat.json` (`refus_compte`) : plus de connexion pendant 6 heures, pour ne pas faire verrouiller le compte. Le
fichier n'est pas toujours au Data Store à la première demande (médiane de parution 17,7 min, 13 % entre 26 et 36 min,
catalogue public) : il est redemandé une fois après la lecture d'EUMETView, 2 à 4 minutes plus tard. Le fichier (manuel PUM-40B,
section 4.4) : netCDF 4, `rr` en dixièmes de mm/h (-990 sans donnée), sur la grille native de l'imageur (5 568 x 5 568 points)
en projection géostationnaire. Dans le vrai fichier (diagnostic du 3 décembre 2026), `nx` et `ny` sont des angles de
balayage en radians (de -0,15558527 à 0,15558527, pas de 5,5894256e-05, `ny` du nord au sud), malgré `units = "m"` et le
manuel : `satellite_pluie.py` les convertit en mètres (angle x hauteur du satellite, la coordonnée geos de PROJ), d'après
leur étendue (moins de 1 : radians ; plus de 100 000 : mètres ; entre les deux : unité inconnue, pluie illisible). Il
projette ensuite chaque point voulu dans cette grille (formules de PROJ) et interpole en bilinéaire. Garde : moins de 90 % de
valeurs à moins de 60° du point sous le satellite, la pluie est illisible. Aucune réponse du Data Store n'est écrite dans les
journaux, le jeton y est masqué, et une redirection vers un autre hôte est suivie sans l'en-tête `Authorization`. Connexion
et téléchargement vérifiés au premier passage réel (3 décembre 2026) ; les valeurs de pluie restent à comparer au WCS
d'EUMETView (même produit, en ligne vers H + 40 min) avec `satellite_comparer_pluie.py --base <Worker mawsim-satellite>`, qui
dit si elles sont conformes (orientation de la grille comprise).
Dépendances figées avec leurs empreintes (`pip install --require-hashes`).

**Le fond de ciel clair.** La recette compare chaque image à un fond (le sol vu sans nuage) : le visible à son fond, la
température de brillance au fond de l'infrarouge. Le fond du contrat (deuxième plus sombre des 14 jours au même créneau de
10 minutes) demanderait de garder 14 x 144 images aux trois grilles de calcul (environ 47 millions de points, deux canaux) :
près de 180 Go. Il est remplacé par 24 nœuds par jour (un par heure, l'image lit le fond entre les deux nœuds qui l'encadrent,
après une médiane 3 x 3 comme le prototype, et nourrit le plus proche), tenus à jour à chaque image par un suivi de quantile :
vers une observation plus basse d'au plus 8 gris, vers une plus haute d'au plus 1 gris (équilibre au quantile 1/9, celui du
deuxième plus sombre de 14). Le fond de l'infrarouge porte sur l'écart D = T - T2m entre la température de brillance et la
température à 2 m d'ICON (famille `air`, lue dans l'index de Cloudflare ; en secours l'heure de l'air la plus proche, à 3 h au
plus), suivi vers le haut : le fond du moment vaut T2m + D. C'est la correction de dérive voulue par le contrat. Au départ, un
point inconnu prend D = 0 (le fond vaut T2m) et son visible ne prend une première valeur que là où l'infrarouge dit "clair" :
un nuage présent aux premières images n'est pas appris comme du sol. Chaque nœud compte ses images (`etat.json`, `fond`) ;
l'entrée `layers.satellite` de l'index n'est écrite qu'une fois chaque nœud nourri par 12 images (quatre jours environ à une image
toutes les 20 minutes, trois images par nœud et par jour ; deux jours à 10 minutes ; `fond_pret`) : d'ici là, l'app garde les images d'EUMETView.

Poids : deux octets par point et par nœud, environ 2,2 Go bruts pour les 24 nœuds, environ 0,8 Go en PNG (un nœud mesuré :
32 Mo). Il vit dans `mawsim-satellite` sous `fond/` (264 fichiers, `no-store`) : pas dans le cache d'Actions (10 Go pour tout
le dépôt, entrées figées : une entrée de 32 Mo par passage en évincerait les poids d'ICON, le feu et les vagues), et R2
demanderait une action sur le compte. Chaque passage relit deux nœuds et renvoie le plus proche.

**L'envoi sans wrangler.** wrangler décrit le dossier qu'on lui donne : il faudrait 1,8 Go de tuiles sur le disque à chaque
passage pour en ajouter 411. `satellite_envoi.py` parle à l'API d'envoi direct des fichiers statiques
(https://developers.cloudflare.com/workers/static-assets/direct-upload/) : session d'envoi avec le manifeste de tous les
fichiers (chemin, empreinte, taille), Cloudflare ne réclame que les empreintes qu'il n'a pas, puis une version du Worker dont
la partie `metadata` n'a que `assets` (pas de `main_module` : fichiers statiques seuls ; le paramètre `excludeScript=true`,
repris de wrangler, demande seulement que la réponse ne renvoie pas le code). Empreinte : celle de wrangler 4.166.0, BLAKE3 du
contenu en base64 suivi de l'extension, 32 caractères (vérifiée contre la vraie fonction de wrangler). Si Cloudflare demande un
fichier par requête, ils partent à plusieurs à la fois comme dans wrangler (50 au plus) ; un plafond de 500 appels par 5
minutes laisse de la place à `vent.yml` sous les 1 200 du compte. L'état des empreintes publiées (`etat.json`, servi par chaque
Worker) est relu au passage suivant ; un ancien fichier que Cloudflare réclamerait est relu sur le Worker en ligne, et s'il n'y
est plus, retiré de l'état (son heure sort du manifeste à ce niveau, le journal le dit). Le Worker fin garde les heures que cite
encore le manifeste en ligne. Garde : pas plus de 15 000 fichiers par Worker (au plus 13 130 pour `mawsim-satellite`, 11 996
pour `mawsim-satellite-fin`), rien n'est envoyé au-delà. L'adresse workers.dev d'un Worker est activée à son premier envoi.
Le jeton est celui de `vent.yml` (droit "Workers Scripts Write").

**L'index.** `publier.py` (fonction `add_satellite`) écrit l'entrée fixe `layers.satellite` (`kind`, `base`, `latest`,
`source`, `kept`) quand `mawsim-satellite` répond et que son fond est prêt, sur le modèle des stations. Le passage du
satellite ne touche jamais à `index.json`.

**Essai sur son ordinateur.** `SATELLITE_INDEX=<adresse d'un index.json qui a la famille air> python satellite.py essai --dossier
DOSSIER --heure 2026-12-02T12:30 [--fond DOSSIER]` lit une vraie image, écrit ses tuiles, le fond nourri, les valeurs
(`valeurs-*.npz`) et le manifeste (`satellite.json`, tiré de toutes les tuiles du dossier), sans rien envoyer. La pluie se lit
au Data Store si `EUMETSAT_USERNAME` et `EUMETSAT_PASSWORD` sont posés.

## Publication

`prepare.py` ne publie rien : il écrit le site dans un dossier. `publier.py` le vérifie (index lisible, champs de la
racine, tuiles des premières et dernières heures de chaque famille présentes) puis l'envoie vers une cible. Un
site abîmé ou sans le vent n'est jamais publié.

```
python publier.py site --verifier
python publier.py site --cible cloudflare --dossier envoi --sans-envoi   (range sans rien envoyer)
python publier.py site --cible cloudflare --dossier envoi                (envoie, voir plus bas)
```

Dans `.github/workflows/vent.yml` :

- `preparer` : vérifie s'il y a un nouveau calcul, prépare le site (`prepare.py site ...`) et le dépose en
  artefact `site` ;
- `publier-cloudflare` : reprend l'artefact et le publie sur Cloudflare. Il ne tourne que si la variable du dépôt
  `CLOUDFLARE_ACTIF` vaut `oui` ; sinon, le contrôle ne prépare rien (aucun hébergement).

GitHub Pages n'est plus publié depuis décembre 2026 (jobs `publier-pages` et `deployer-pages` retirés, avec les droits
`pages` et `id-token` du workflow) : l'app ne lit que Cloudflare. Les tuiles déjà en ligne sur Pages y restent tant que
Pages n'est pas désactivé dans les réglages du dépôt.

### Cloudflare

Les tuiles sont servies par les fichiers statiques des Workers de Cloudflare (offre gratuite) : une requête servie
comme fichier statique est gratuite et sans plafond. Il n'y a pas d'archive : les fichiers statiques ne répondent pas
aux requêtes partielles (`Range`), et un Worker qui découperait une archive compterait chaque tuile dans les 100 000
requêtes par jour de l'offre gratuite. Un Worker garde au plus 20 000 fichiers de 25 Mio, et le site en compte plus de
30 000 : chaque famille a donc son propre Worker, à fichiers statiques seuls.

| Worker | Contenu |
|--------|---------|
| `mawsim-index` | `index.json` |
| `mawsim-vent`, `mawsim-air`, `mawsim-ciel`, `mawsim-nuages`, `mawsim-precipitations`, `mawsim-soleil`, `mawsim-poussiere`, `mawsim-uv`, `mawsim-eau`, `mawsim-courants`, `mawsim-vagues`, `mawsim-feu` | les tuiles de la famille, sous le dossier de leur empreinte (`<empreinte>/t/...`, `<empreinte>/a/...`) |
| `mawsim-relief`, `mawsim-relief-2` à `-6` | le relief de la terre seule (`relief.py`, `relief.yml`), fait une fois : tuiles `z/x/y.png` et manifeste `relief.json` |
| `mawsim-masque` | le masque exact de la mer (`masque.py`, `masque.yml`), fait une fois : tuiles `z/x/y.png` de quatre niveaux et manifeste `masque.json` |
| `mawsim-minuteur` | le minuteur (voir plus bas), sans adresse publique |

Le nom d'un Worker est celui du module de la famille (table `WORKERS` de `publier.py`). Une famille nouvelle crée son
Worker d'elle-même au premier envoi, sous sa clé d'index (`mawsim-wave`), sans rien retoucher. Chaque Worker a
l'adresse `https://<worker>.<sous-domaine du compte>.workers.dev/`.

L'index publié sur Cloudflare est celui de la préparation, plus deux champs par famille (à la racine pour le vent,
dans chaque entrée de `layers` pour les autres) : `base`, l'adresse du Worker de la famille, et `fingerprint`,
l'empreinte de ses tuiles. Son `path` est celui du site précédé de cette empreinte (**chemins versionnés**,
`"<empreinte>/t/{time}/{level}/{row}-{col}.png"`) : l'adresse d'une tuile est `base` suivi de `path` rempli, et l'app
le remplit sans rien savoir de l'empreinte. Un nouveau calcul d'une famille change donc toutes ses adresses. Les
entrées sans tuiles à elles (stations, satellite à manifeste, familles `kept` reprises de l'index en ligne) ne sont pas
touchées.

`publier.py --cible cloudflare` :

1. vérifie le site, puis range chaque famille dans `ENVOI/<worker>/public/` (liens durs vers les
   fichiers du site, ou copies) avec un `wrangler.json` à côté. Une famille de plus de 15 000 fichiers (la marge
   `MARGE_FICHIERS`, sous les 20 000 permis) ou avec un fichier de plus de 25 Mio n'est pas envoyée, elle seule : le journal la nomme
   ("NON ENVOYÉE"), l'index garde son entrée en ligne si elle en a une (sinon la retire), les autres familles et l'index partent, et
   le job finit en échec. Pour le vent, qui porte l'index, cela arrête tout avant le premier envoi ;
2. envoie par `wrangler deploy` les familles qui ont changé, les moins regardées d'abord et le vent en dernier
   (`ORDRE_ENVOI`), puis l'index, toujours en dernier (deux envois de deux essais au plus). Chaque Worker de
   famille sert un fichier `empreinte.json` (ses tuiles, ses en-têtes et sa configuration) : une famille dont le Worker
   sert déjà la même empreinte n'est pas renvoyée (le feu, refait une fois par jour), et une empreinte illisible fait
   envoyer. La décision croit donc ce que sert le Worker, pas l'index ;
3. si l'envoi d'une famille échoue (deux essais), son `empreinte.json` est relu : s'il dit déjà le nouvel envoi
   (wrangler a dépassé son délai après la mise en ligne), la nouvelle entrée est gardée. Sinon l'index garde l'entrée
   en ligne de cette famille, que son Worker sert toujours : c'est vrai aussi du vent, dont les champs de la racine restent alors ceux d'avant. Sans entrée en
   ligne, une couche est retirée de l'index ; pour le vent, l'index n'est pas renvoyé. Le job finit en échec. Si
   Cloudflare refuse le jeton, plus rien n'est envoyé dans ce passage, et l'index en ligne n'est pas touché.

wrangler et toutes ses dépendances sont figés par `cloudflare/package.json` et `cloudflare/package-lock.json`, installés
par `npm ci --prefix cloudflare` (jamais de `npx` sans verrou dans le job). Chaque envoi a 15 minutes au plus, et deux
essais. Le journal de wrangler est réduit aux avertissements (`WRANGLER_LOG=warn`) : sur un refus du jeton, wrangler
afficherait sinon le nom du compte dans les journaux publics d'Actions. `publier.py` chronomètre lui-même chaque envoi
et masque les adresses électroniques qui resteraient.

Au plus gros passage prévu (pas horaire de 78 h), la famille la plus lourde compte 4 746 fichiers (`test_publier.py`
le vérifie). Le jour où une famille dépassera la marge (par exemple des vagues au douzième de degré, heure par heure),
on la découpera **par niveaux** : les niveaux 0 à 2 dans `mawsim-<famille>`, le niveau 3 dans `mawsim-<famille>-fin`
(au besoin découpé par bandes de lignes), et l'entrée d'index gagnera un champ `level_bases` (`{"3": adresse}`) que
l'app lira avant `base`. Une même tuile reste alors toujours dans le même Worker, d'un calcul à l'autre.

Les chemins portent l'empreinte des tuiles, donc le calcul. Entre l'envoi d'une famille et celui de l'index, une app qui tient l'index d'avant reçoit un 404
net pour cette famille, au lieu de tuiles d'un autre calcul au même chemin (le vent de 12 h sous les heures de l'index
de 6 h). Elle relit alors l'index au bout de 2 minutes et suit le nouveau. Le 2 décembre 2026 à 12 h, le vent, alors envoyé le
premier, a eu 2 min 17 s de ce trou ; envoyé en dernier, il n'a plus que le temps de l'index (4 s mesurées, une
vingtaine au plus avec les essais). L'index part toujours en dernier, il garde
l'entrée en ligne d'une famille ratée (son `path` compris, que son Worker sert encore), et une famille n'est sautée que
si son Worker sert déjà l'empreinte voulue, disposition comprise (`DISPOSITION` entre dans l'empreinte d'envoi : un
Worker rangé à l'ancienne est renvoyé) : l'index publié ne cite donc que des tuiles que les Workers servent, hors des
minutes de l'envoi. Le trou ne persiste que si le job est coupé entre les deux, et seulement jusqu'au passage suivant.

Familles faites une fois : leur entrée d'index porte `"kept": true`, et un passage qui ne les a pas la reprend de l'index
en ligne sans toucher à leur Worker. L'altitude d'ICON (`layers.height`, `"kind": "height"`, Worker `mawsim-altitude`) en
est une : `vent.yml` la prépare à chaque passage (`--altitude-icon`, 42 tuiles), `check_height` la vérifie sans heure, et
son Worker n'est renvoyé que si elle a changé (même empreinte, pas d'envoi).

Rien de propre au compte n'est écrit dans ce dépôt. Le job lit trois secrets (`CLOUDFLARE_API_TOKEN`,
`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_SOUS_DOMAINE`, ce dernier sous la forme `exemple.workers.dev`) et la variable
`CLOUDFLARE_ACTIF`. L'étape "Y a-t-il un nouveau calcul ?" lance `controle.py` : le calcul en ligne est celui de
l'index de Cloudflare (un index absent compte comme "aucun", et le calcul est refait). Sans `CLOUDFLARE_ACTIF` à `oui`,
l'étape ne lance pas le contrôle et ne prépare rien : il n'y a plus d'autre hébergement. Pour un passage forcé dont le calcul d'ICON est déjà en
ligne (relancé pour CAMS), `received` reprend celui de l'index en ligne. Le libellé du sous-domaine est masqué dans
les journaux. Essais : `test_controle.py` (il lance aussi le script de l'étape avec bash ; PyYAML est nécessaire).

### Qui lance l'atelier

Le minuteur (`cloudflare/minuteur/`) est un Worker de Cloudflare lancé toutes les cinq minutes par un cron. Il lit le
`latest.json` d'ICON et de CAMS chez Open-Meteo, lit l'index en ligne par une liaison de service vers `mawsim-index`,
et lance `vent.yml` par `workflow_dispatch` :

- quand un calcul complet d'ICON est plus récent que celui de l'index (entrée `calcul` : `icon 2026-11-22T06:00Z`) ;
- sinon, quand un calcul complet de CAMS est plus récent que celui de la poussière ou de l'UV publiés (passage forcé,
  `cams 2026-11-22T00:00Z`).

Il ne lance rien si un passage de `vent.yml` est en attente ou en cours. Il ne lance pas plus de deux passages pour un
même calcul en 12 heures, succès compris, et attend 30 minutes entre deux essais : un échec ne tourne pas en boucle.
Le titre de chaque passage porte la clé du calcul, ce qui lui permet de compter ses essais sans rien stocker. Ses
secrets (`GITHUB_TOKEN`, un jeton limité à ce dépôt avec le droit Actions en écriture, et `DEPOT`) sont rangés dans
le Worker, jamais ici. Il lit l'index de Cloudflare, comme le contrôle de la tâche planifiée.

Le minuteur est envoyé par le workflow `.github/workflows/minuteur.yml`, lancé seulement à la main (onglet Actions,
"Minuteur", "Run workflow") : au premier envoi, après un changement du minuteur, ou pour remplacer son jeton GitHub.
Aucune connexion à Cloudflare ne reste sur un ordinateur. Le workflow :

1. s'arrête avant tout envoi, avec un message "Secret absent" qui nomme le secret, si `MINUTEUR_GITHUB_TOKEN`,
   `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` ou `CLOUDFLARE_SOUS_DOMAINE` manque, et avec "Index absent" si
   `mawsim-index` ne répond pas (la liaison de service du minuteur en a besoin) ;
2. envoie le Worker par le wrangler figé (`npm ci --prefix cloudflare`, `WRANGLER_LOG=warn`), avec le jeton Cloudflare
   du dépôt ;
3. range ses secrets par l'entrée standard de `wrangler secret put` : `GITHUB_TOKEN` depuis le secret
   `MINUTEUR_GITHUB_TOKEN` du dépôt, `DEPOT` depuis le nom du dépôt. Aucune valeur n'est écrite dans le journal.

Le jeton Cloudflare n'a besoin que de "Workers Scripts Write" (Workers Scripts : Edit) : la référence de l'API l'accepte
pour l'envoi du code et de ses liaisons, le cron, les secrets et l'adresse workers.dev. Le workflow ne demande que la
lecture du dépôt, et sa copie ne garde aucun identifiant GitHub. Essais : `test_minuteur_workflow.py`. Essais du
minuteur lui-même, sans réseau :
`node --test cloudflare/minuteur/test/minuteur.test.mjs`.

La tâche planifiée de `vent.yml` reste un filet de secours, si le minuteur se tait.

**Les stations** : la planification de GitHub n'a jamais lancé `stations.yml` depuis son envoi (2 décembre 2026) alors qu'il était actif ; le
minuteur le lance donc aussi (variable `WORKFLOW_STATIONS` de `wrangler.toml`), par des décisions séparées de celles de `vent.yml` (l'erreur de
l'un ne retient pas l'autre ; le tour la relance à la fin pour qu'elle reste dans les journaux). Il le lance dans les fenêtres où le DWD a publié,
**de :20 à :34 et de :50 à :04** (UTC : les ticks de :20, :25, :30, :50, :55 et :00), seulement si aucun passage de `stations.yml` n'est en
attente ou en cours et qu'aucun n'a commencé depuis 25 minutes, **quel que soit son déclencheur** (la planification de GitHub, gardée telle quelle en
secours, comprise) : les deux voies ne se doublent pas. Hors fenêtre, aucune requête n'est faite. Sans `WORKFLOW_STATIONS`, le minuteur ne touche
pas aux stations. Le lancement n'a pas d'entrée (`{"ref": "main"}`) ; le jeton est le même que celui de `vent.yml`. Essais : `minuteur.test.mjs`.

**Les modèles fins** : le minuteur lance aussi `modeles.yml` (variable `WORKFLOW_MODELES`), une décision par modèle
(`deciderModele`), séparée de celles de `vent.yml`, `stations.yml` et `satellite.yml` et d'un modèle à l'autre. Il lit le
`latest.json` de chaque jeu (six, avec le complément de GFS) et les passages de `modeles.yml` des 30 dernières heures (40 au
plus, en une requête). Un modèle part quand le dernier de ses calculs pris qui soit complet (ICON-EU : ses calculs
principaux ; un calcul en cours : celui d'avant) est plus récent que celui de son dernier passage réussi, lu dans le titre
(`Modèles, ifs 2026-12-03T00:00Z`) : un passage ne réussit que si toutes ses familles et son manifeste sont en ligne. Le
manifeste lui-même n'est pas lu : un Worker ne lit pas un autre Worker par workers.dev (erreur 1042), et une liaison de
service vers un Worker de modèle pas encore créé ferait échouer l'envoi du minuteur. Mêmes garde-fous que le vent (pas de
second passage du même modèle en cours, deux essais par calcul, 30 minutes entre deux), un calcul figé (plus vieux que deux
cycles plus son délai de parution) n'est pas lancé, et un passage sauté (Cloudflare pas allumé) n'est relancé qu'une fois
par heure. GFS dont le complément (`ncep_gfs025`) est en retard part avec la clé `gfs <calcul> sans complément`, puis repart
en entier quand le complément est complet. Un tour où tout part à la fois (vent, stations, satellite, cinq modèles) fait 21
sous-requêtes sur les 50 permises (essai).

## Essayer sur son ordinateur

```
pip install -r requirements.txt pytest
python prepare.py sortie --limit 2 --cache cache --poids poids
python prepare.py sortie --limit 2 --familles vent,air --no-fire
python -m pytest
```

Le premier passage calcule les poids du regrillage (2 s environ au plus proche voisin) ; les suivants les relisent du
dossier `--poids`.

`python comparer.py ANCIEN NOUVEAU` compare deux sites préparés : mêmes tuiles octet pour octet, mêmes champs
d'index (hors `created`), et liste les champs que le nouveau ajoute. C'est la preuve qu'un changement de
l'atelier ne modifie pas ce que lit l'application.

## Sources et licence des données

Données météo : [Open-Meteo](https://open-meteo.com) (CC BY 4.0), modèle ICON du Deutscher Wetterdienst, lu sur sa
grille native et regrillé par l'atelier. Open-Meteo ne garantit ni l'exactitude ni la continuité de ces fichiers.

Modèles fins (lus chez Open-Meteo, CC BY 4.0, et **modifiés : regrillés** par l'atelier au plus proche voisin, codés en
tuiles, rafales bornées au vent moyen, grandeurs absentes tirées des autres ; la licence CC BY demande de dire qu'ils sont
modifiés, ce que fait le champ `source` de chaque manifeste, "modifié (regrillé)") :

| Modèle | Producteur | Licence (selon la page du modèle chez Open-Meteo, relevée le 2 décembre 2026) |
|--------|------------|------------------------------------------------------------------------------------|
| ECMWF IFS | Centre européen (ECMWF) | CC BY 4.0 |
| GFS | NOAA (service météo des États-Unis) | Open-Meteo renvoie à https://www.weather.gov/disclaimer, sans nommer de licence ; la page dit les informations du NWS du domaine public, sauf mention contraire |
| ARPEGE Europe | Météo-France | Open-Meteo renvoie aux données publiques de Météo-France, sans nommer de licence ; Météo-France publie ses données ouvertes sous Licence Ouverte (Etalab 2.0), à confirmer pour ce jeu |
| ICON-EU | Deutscher Wetterdienst | "CC-BY" chez Open-Meteo ; le DWD publie ses données ouvertes sous CC BY 4.0 (voir les stations ci-dessous) |
| ICON-2I | ItaliaMeteo et ARPAE | CC BY 4.0 (lien d'Open-Meteo) |

Relevés des stations : "Source : Deutscher Wetterdienst". Le DWD publie ses données ouvertes sous licence Creative Commons
BY 4.0 (conditions d'utilisation : https://www.dwd.de/EN/service/legal_notice/legal_notice_node.html ; règles de mention de la
source : https://www.dwd.de/EN/service/legal_notice/templates_dwd_as_source.html). Pour des données modifiées, il demande
"Based on data from Deutscher Wetterdienst", suivi de la nature de la modification ; `latest.json` porte les deux mentions
(`source` et `source_note`). Les relevés eux-mêmes viennent des services météorologiques nationaux et sont échangés par la
Veille météorologique mondiale ; les noms et positions du catalogue viennent de NOAA NCEI (ISD, domaine public) et, pour
la Tunisie, de l'INM.

Danger de feu : "Contient des informations modifiées du service Copernicus de gestion des urgences (2026).
Indice forêt-météo d'ECMWF." L'année est celle des données ; `index.json` porte la même mention dans
`layers.fire.source`. Les conditions du service demandent "Contains modified Copernicus Emergency Management
Service information [Year]" ou une mention proche. Réutilisation sous licence CC BY 4.0
([licence des données d'EFFIS et du GWIS](https://forest-fire.emergency.copernicus.eu/about-effis/data-license),
[conditions du CEMS](https://ewds.climate.copernicus.eu/licences/terms-of-use-cems)). Les valeurs sont
interpolées et prolongées vers la mer par l'atelier. Elles sont fournies à titre d'information : ce ne sont
pas des alertes, que seuls les services nationaux peuvent émettre.

Masque de la mer : côtes (c) contributeurs OpenStreetMap, polygones de terre d'osmdata.openstreetmap.de (ODbL) ; eaux intérieures
(c) contributeurs OpenStreetMap, Overture Maps Foundation (thème `base` d'Overture, ODbL ; la mention que demande
[Overture](https://docs.overturemaps.org/attribution)) ; le large d'après le modèle océanique de Météo-France publié par Open-Meteo
(CC BY 4.0). `masque.json` porte la mention dans `source`.
