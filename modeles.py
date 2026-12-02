"""Modèles fins de l'atelier : ECMWF IFS 9 km, GFS 0,13°, ARPEGE Europe 0,1°, ICON-EU 7 km et ICON-2I 2,2 km.

ICON mondial reste le modèle principal, à la racine de l'index et dans `layers`, comme avant (prepare.py, familles/). Les
modèles de ce module ont chacun leur calcul, leurs heures, leur grille et leur entrée d'index, sous `models.<clé>` (voir
la note de format couloirs/format-tuiles-a4.md et le README, "Les modèles fins"). Leurs tuiles sont codées par les
fonctions des familles d'ICON (vent.wind_channels, air.air_channels...) : mêmes canaux, mêmes codages, mêmes clés
d'index ; seuls changent le dossier (`<clé>/t/...`), les niveaux et la zone.

Relevé du 2 décembre 2026 (data_spatial d'Open-Meteo, latest.json et static/meta.json de chaque jeu) :

| Clé      | Jeu d'Open-Meteo             | Grille                         | Domaine                 | Calculs, horizon      |
|----------|------------------------------|--------------------------------|-------------------------|-----------------------|
| `ifs`    | `ecmwf_ifs`                  | Gauss réduite O1280, ~9 km     | monde                   | 4 par jour, 144 à 360 h |
| `gfs`    | `ncep_gfs013` (+ `ncep_gfs025`) | Gauss T1534, 0,117°         | monde                   | 4 par jour, 384 h     |
| `arpege` | `meteofrance_arpege_europe`  | régulière 0,1°                 | 20 à 72 N, 32 O à 42 E  | 4 par jour, 102 h     |
| `iconeu` | `dwd_icon_eu_native`         | native ICON, ~6,5 km           | Europe, 25 à 71 N       | 4 principaux par jour, 120 h |
| `icon2i` | `italia_meteo_arpae_icon_2i` | régulière 0,02° x 0,025°       | 33,7 à 48,9 N, 3 à 22 E | 2 par jour, 72 h      |

`dwd_icon_eu` (grille régulière) est figé au calcul du 30 novembre 2026 12 h, comme `dwd_icon` : ICON-EU se lit sur sa
grille native. Les calculs intermédiaires d'ICON-EU (3, 9, 15 et 21 h) ne vont qu'à 30 h : on prend le dernier calcul
principal (0, 6, 12 ou 18 h).

Grandeurs absentes, et comment elles sont faites (relevé des `variables` de chaque latest.json) :

- vent d'ICON-2I : vitesse et direction à 10 m, pas les composantes : u et v en sont tirés ;
- rafales et pression de GFS 0,13° : absentes de `ncep_gfs013`, lues dans `ncep_gfs025` (même calcul, 0,25°) ;
- pluie liquide d'ECMWF, de GFS et d'ARPEGE (pas de `rain`) : le total moins la neige ;
- rayonnement diffus d'ECMWF et d'ICON-2I : global (`shortwave_radiation`) moins direct ; direct de GFS : global moins
  diffus ; ARPEGE n'a que le global : pas de famille du soleil (l'ensoleillement demande le direct).
"""
import dataclasses
import datetime as dt
import re
import urllib.request

import grilles

# Les niveaux de tuiles, communs à tout l'index : un identifiant désigne toujours la même maille. 0 à 2 sont ceux du
# vent d'ICON mondial, 3 celui de la mer, du feu et des vagues (le douzième de degré).
LEVELS = {0: 1.0, 1: 0.5, 2: 0.25, 3: 1.0 / 12.0, 4: 0.125, 5: 1.0 / 16.0, 6: 1.0 / 48.0}
CELLS = 180
HOURLY_HOURS = 48  # heure par heure jusque-là, puis toutes les trois heures, comme ICON mondial
LAST_HOUR = 180


def span(level):
    return LEVELS[level] * CELLS


@dataclasses.dataclass(frozen=True)
class Modele:
    key: str  # clé dans index["models"] et dossier des tuiles
    dataset: str  # jeu de données d'Open-Meteo
    name: str  # nom montré
    km: float  # finesse annoncée
    source: grilles.Source
    levels: tuple  # identifiants des niveaux écrits, du plus large au plus fin
    zone: tuple = None  # (sud, nord, ouest, est) du domaine ; None : le monde
    fine_zone: tuple = None  # pour un modèle mondial : où écrire le niveau le plus fin ; None : partout
    families: tuple = ("vent", "air", "ciel", "nuages", "precipitations", "soleil")
    complement: tuple = ()  # (jeu, grille, grandeurs) : grandeurs prises à un autre jeu du même calcul
    main_runs: tuple = ()  # heures des calculs à prendre (vide : tous)
    attribution: str = ""
    native_zone: bool = False  # zone valide déduite des centres (grille native d'un domaine qui n'est pas un rectangle)

    @property
    def step(self):
        return LEVELS[self.levels[-1]]

    @property
    def coarse(self):
        return self.levels[0]

    def window(self):
        """La fenêtre de la grille fine : la Terre pour un modèle mondial, sinon les tuiles du niveau le plus large qui
        touchent son domaine."""
        return grilles.window_for(self.step, span(self.coarse), self.zone)

    def tiles(self, level, zone=None):
        """(première ligne, dernière ligne, première colonne, dernière colonne) des tuiles écrites au niveau [level]."""
        area = self.fine_zone if (level == self.levels[-1] and self.fine_zone) else (zone or self.zone)
        if area is None:
            return 0, int(round(180.0 / span(level))) - 1, 0, int(round(360.0 / span(level))) - 1
        return grilles.tiles_for(span(level), area)


GFS025 = grilles.Source("reguliere", (721, 1440), -90.0, 90.0, -180.0, 179.75)

MODELS = {
    "ifs": Modele(
        "ifs", "ecmwf_ifs", "ECMWF IFS 9 km", 9.0,
        grilles.Source("octaedrique", (1, 6599680), octahedral=1280),
        levels=(0, 1, 2, 3),
        # Le niveau fin (1/12°, tuiles de 15°) sur la Terre habitée hors du Pacifique nord et des pôles : 168 tuiles par
        # heure, 87 heures, 14 616 fichiers, sous la garde de 15 000 d'un Worker (voir le README).
        fine_zone=(-45.0, 75.0, -135.0, 180.0),
        attribution="Open-Meteo (CC BY 4.0), modèle IFS d'ECMWF (CC BY 4.0)"),
    "gfs": Modele(
        "gfs", "ncep_gfs013", "GFS 0,13°", 13.0,
        grilles.Source("gaussienne", (1536, 3072), west=-180.0),
        levels=(0, 1, 2, 4),
        complement=("ncep_gfs025", GFS025, ("wind_gusts_10m", "pressure_msl")),
        attribution="Open-Meteo (CC BY 4.0), modèle GFS de la NOAA"),
    "arpege": Modele(
        "arpege", "meteofrance_arpege_europe", "ARPEGE Europe 0,1°", 11.0,
        grilles.Source("reguliere", (521, 741), 20.0, 72.0, -32.0, 42.0),
        levels=(2, 3), zone=(20.0, 72.0, -32.0, 42.0),
        families=("vent", "air", "ciel", "nuages", "precipitations"),
        attribution="Open-Meteo (CC BY 4.0), modèle ARPEGE de Météo-France (Licence Ouverte)"),
    "iconeu": Modele(
        "iconeu", "dwd_icon_eu_native", "ICON-EU 7 km", 7.0,
        grilles.Source("icosaedrique", (1, 768608)),
        levels=(2, 4, 5), zone=(24.8, 71.7, -25.5, 64.0), main_runs=(0, 6, 12, 18), native_zone=True,
        attribution="Open-Meteo (CC BY 4.0), modèle ICON-EU du DWD"),
    "icon2i": Modele(
        "icon2i", "italia_meteo_arpae_icon_2i", "ICON-2I 2,2 km", 2.2,
        grilles.Source("reguliere", (761, 761), 33.7, 48.9, 3.0, 22.0),
        levels=(5, 6), zone=(33.7, 48.9, 3.0, 22.0),
        attribution="Open-Meteo (CC BY 4.0), modèle ICON-2I d'ItaliaMeteo-ARPAE (CC BY 4.0)"),
}


def choose(names):
    """Les modèles nommés ("ifs,gfs" ou "tous"), dans l'ordre du catalogue."""
    if not names:
        return []
    wanted = list(MODELS) if names.strip() in ("tous", "all") else [n.strip() for n in names.split(",") if n.strip()]
    unknown = [n for n in wanted if n not in MODELS]
    if unknown:
        raise SystemExit(f"modèle inconnu : {', '.join(unknown)} (connus : {', '.join(MODELS)})")
    return [MODELS[n] for n in MODELS if n in wanted]


def wanted_times(run, valid_times):
    """Heure par heure sur 48 h, puis toutes les trois heures jusqu'à sept jours et demi, parmi les heures du calcul."""
    kept = []
    for valid in valid_times:
        hours = round((valid - run).total_seconds() / 3600)
        if 0 <= hours <= LAST_HOUR and (hours <= HOURLY_HOURS or hours % 3 == 0):
            kept.append(valid)
    return kept


def steps(valid_times):
    """{heure: durée en heures du pas qui finit à cette heure}, d'après la suite des heures du calcul : les cumuls
    (pluie, rayonnement) d'un fichier couvrent le pas depuis le fichier précédent. L'heure du calcul n'a pas de pas."""
    ordered = sorted(valid_times)
    return {b: round((b - a).total_seconds() / 3600) for a, b in zip(ordered, ordered[1:])}


LISTING = "https://openmeteo.s3.us-west-2.amazonaws.com/?list-type=2&prefix=data_spatial/{dataset}/{run:%Y/%m/%d/%H%M}Z/"


def listed_times(dataset, run, fetch=None):
    """Les heures d'un calcul, d'après la liste des fichiers du serveur (pour un calcul que latest.json ne décrit plus)."""
    def default(url):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mawsim-atelier"}), timeout=60) as r:
            return r.read().decode("utf-8")

    text = (fetch or default)(LISTING.format(dataset=dataset, run=run))
    found = re.findall(r"/(\d{4}-\d{2}-\d{2}T\d{4})\.om</Key>", text)
    return sorted(dt.datetime.strptime(t, "%Y-%m-%dT%H%M").replace(tzinfo=dt.timezone.utc) for t in found)
