"""Modèles fins de l'atelier : ECMWF IFS 9 km, GFS 0,13°, ARPEGE Europe 0,1°, ICON-EU 7 km et ICON-2I 2,2 km.

ICON mondial reste le modèle principal, à la racine de l'index et dans `layers`, comme avant (prepare.py, familles/).
Chaque modèle de ce module a son propre passage, son calcul, ses heures, sa grille et son manifeste (`<clé>/manifeste.json`),
servi par son Worker ; l'index ne porte qu'une entrée fixe par modèle (`index_entry`), qui dit où lire ce manifeste (voir
la note de format couloirs/format-tuiles-a4.md et le README, "Les modèles fins"). Leurs tuiles sont codées par les
fonctions des familles d'ICON (vent.wind_channels, air.air_channels...) : mêmes canaux, mêmes codages, mêmes clés ;
seuls changent le dossier (`<clé>/t/...`), les niveaux et la zone.

Relevé du 2 décembre 2026 (data_spatial d'Open-Meteo : latest.json, meta.json de chaque calcul, static/meta.json) :

| Clé      | Jeu d'Open-Meteo                | Grille                     | Domaine                 | Calculs, horizon            | Parution  |
|----------|---------------------------------|----------------------------|-------------------------|-----------------------------|-----------|
| `ifs`    | `ecmwf_ifs`                     | Gauss réduite O1280, ~9 km | monde                   | 0 et 12 h : 360 h ; 6 et 18 h : 144 h | 5,9 à 6,4 h |
| `gfs`    | `ncep_gfs013` (+ `ncep_gfs025`) | Gauss T1534, 0,117°        | monde                   | 4 par jour, 384 h           | 5,2 à 7,8 h |
| `arpege` | `meteofrance_arpege_europe`     | régulière 0,1°             | 20 à 72 N, 32 O à 42 E  | 4 par jour, 102 h           | 3,6 à 4,4 h |
| `iconeu` | `dwd_icon_eu_native`            | native ICON, ~6,5 km       | Europe, 25 à 71,5 N     | 4 principaux par jour, 120 h | 3,2 à 5,6 h |
| `icon2i` | `italia_meteo_arpae_icon_2i`    | régulière 0,02° x 0,025°   | 33,7 à 48,9 N, 3 à 22 E | 2 par jour, 72 h            | 2,0 h     |

(La parution : l'écart entre l'heure du calcul et `last_modified_time` de son meta.json, sur 8 calculs.)

`dwd_icon_eu` (grille régulière) est figé au calcul du 30 novembre 2026 12 h, comme `dwd_icon` : ICON-EU se lit sur sa
grille native. Les calculs intermédiaires d'ICON-EU (3, 9, 15 et 21 h) ne vont qu'à 30 h : on prend le dernier calcul
principal (0, 6, 12 ou 18 h). Ceux de 6 et 18 h d'ECMWF s'arrêtent à 144 h : la fin de la semaine vient du calcul d'avant,
comme pour ICON mondial (source_icon.older_times).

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

import grilles
import source_icon

# Les niveaux de tuiles, communs à tout l'index : un identifiant désigne toujours la même maille, mais il n'est qu'une
# étiquette (la maille se lit dans le champ `step` de chaque niveau). 0 à 2 sont ceux du vent d'ICON mondial, 3 celui de
# la mer, du feu et des vagues (le douzième de degré).
LEVELS = {0: 1.0, 1: 0.5, 2: 0.25, 3: 1.0 / 12.0, 4: 0.125, 5: 1.0 / 16.0, 6: 1.0 / 48.0}
CELLS = 180
LAST_HOUR = source_icon.LAST_HOUR  # sept jours et demi, comme ICON mondial
MANIFEST = "manifeste.json"  # dans le dossier de chaque modèle (`<clé>/manifeste.json`), servi par son Worker
# Garde des fichiers d'un Worker (publier.MARGE_FICHIERS, 15 000 sous les 20 000 permis), moins _headers et empreinte.json.
WORKER_FILES = 15000 - 2


def hourly_hours():
    """Heure par heure jusque-là, puis toutes les trois heures : le pas d'ICON mondial (source_icon), lu à chaque appel
    pour qu'un changement là-bas (48 h, puis 78 h) vaille ici aussi."""
    return source_icon.HOURLY_HOURS


def span(level):
    return LEVELS[level] * CELLS


@dataclasses.dataclass(frozen=True)
class Worker:
    """Un Worker d'une famille d'un modèle : son suffixe (`mawsim-<clé>-<famille>` suivi de `-<suffixe>` s'il en a un),
    ses niveaux, et pour un niveau découpé, ses lignes de tuiles (première, dernière, comprises)."""
    suffix: str
    levels: tuple
    rows: tuple = None


@dataclasses.dataclass(frozen=True)
class Modele:
    key: str  # clé de l'entrée dans index["models"], dossier des tuiles et nom des Workers
    dataset: str  # jeu de données d'Open-Meteo
    name: str  # nom montré
    km: float  # finesse annoncée
    source: grilles.Source
    levels: tuple  # identifiants des niveaux écrits, du plus large au plus fin
    every: int  # heures entre deux calculs pris (ICON-EU : ses calculs principaux)
    delay: int  # heures, arrondies au-dessus, entre un calcul et sa parution complète chez Open-Meteo (relevé)
    variables: tuple  # grandeurs que le jeu doit publier : une qui manque arrête le modèle (échec net)
    crs: tuple  # ("bbox", (sud, ouest, nord, est)) ou ("nom", texte) : ce que doit dire le crs_wkt du jeu
    zone: tuple = None  # (sud, nord, ouest, est) du domaine ; None : le monde
    fine_zone: tuple = None  # pour un modèle mondial : où écrire le niveau le plus fin ; None : partout
    families: tuple = ("vent", "air", "ciel", "nuages", "precipitations", "soleil")
    complement: tuple = ()  # (jeu, grille, grandeurs, crs) : grandeurs prises à un autre jeu du même calcul
    sky_needs_complement: bool = False  # la pression vient du complément : sans lui, pas de famille du ciel
    main_runs: tuple = ()  # heures des calculs à prendre (vide : toutes les `every` heures depuis 0 h)
    complete_from_previous: bool = False  # les calculs courts (6 et 18 h d'ECMWF) finissent la semaine avec le précédent
    workers: tuple = None  # Workers de chaque famille ; None : un seul, tous les niveaux
    margin: float = 0.0  # degrés, près du bord du domaine, où l'app prend plutôt un autre modèle (note de format)
    attribution: str = ""
    two_windows: bool = True  # pour un modèle mondial à fine_zone : niveaux larges sur leur propre fenêtre (split)
    native_zone: bool = False  # zone fixe vérifiée à chaque passage contre les centres (grille native, domaine non
    # rectangulaire)

    @property
    def step(self):
        return LEVELS[self.levels[-1]]

    @property
    def coarse(self):
        return self.levels[0]

    @property
    def runs(self):
        return self.main_runs or tuple(range(0, 24, self.every))

    def window(self):
        """La fenêtre de la grille fine : la Terre pour un modèle mondial, sinon les tuiles du niveau le plus large qui
        touchent son domaine."""
        return grilles.window_for(self.step, span(self.coarse), self.zone)

    @property
    def split(self):
        """Vrai pour un modèle mondial dont le niveau le plus fin ne couvre qu'une zone (fine_zone : ECMWF) : deux
        fenêtres au lieu d'une (windows)."""
        return self.two_windows and self.zone is None and self.fine_zone is not None and len(self.levels) > 1

    def windows(self):
        """((niveaux, fenêtre), ...) : où regriller chaque niveau. Une seule fenêtre, au pas du niveau le plus fin, pour
        la plupart des modèles : les niveaux larges en sont des moyennes. Pour un modèle partagé (split), une fenêtre
        mondiale au pas de l'avant-dernier niveau pour les niveaux larges, et une au pas le plus fin sur les seules tuiles
        de fine_zone pour le dernier : ECMWF, 1 million de points plus 1,8 million au lieu de 9,3 millions sur la Terre
        au 1/12° (décision du 3 décembre 2026 : alléger GitHub Actions)."""
        if not self.split:
            return ((self.levels, self.window()),)
        coarse = self.levels[:-1]
        fine = self.levels[-1]
        return ((coarse, grilles.window_for(LEVELS[coarse[-1]], span(self.coarse), None)),
                ((fine,), grilles.window_for(self.step, span(fine), self.fine_zone)))

    def tiles(self, level, zone=None):
        """(première ligne, dernière ligne, première colonne, dernière colonne) des tuiles écrites au niveau [level]."""
        area = self.fine_zone if (level == self.levels[-1] and self.fine_zone) else (zone or self.zone)
        if area is None:
            return 0, int(round(180.0 / span(level))) - 1, 0, int(round(360.0 / span(level))) - 1
        return grilles.tiles_for(span(level), area)

    def worker_plan(self):
        return self.workers or (Worker("", self.levels),)

    def worker_tiles(self, worker):
        """Les tuiles d'une heure dans un Worker d'une famille."""
        count = 0
        for level in worker.levels:
            first_row, last_row, first_col, last_col = self.tiles(level)
            if worker.rows:
                first_row, last_row = max(first_row, worker.rows[0]), min(last_row, worker.rows[1])
            count += (last_row - first_row + 1) * (last_col - first_col + 1)
        return count


# La zone des niveaux fins des modèles mondiaux (ECMWF, puis GFS) : l'Europe, l'Afrique et le Moyen-Orient (décisions de
# l'utilisateur du 3 décembre 2026, alléger GitHub Actions). Bornes générales, alignées sur les tuiles de 15° (le niveau 3
# d'ECMWF) ; les tuiles de 22,5° de GFS qui la touchent vont de 45° S à 90° N et de 45° O à 90° E.
FINE_ZONE = (-45.0, 75.0, -30.0, 75.0)

GFS025 = grilles.Source("reguliere", (721, 1440), -90.0, 90.0, -180.0, 179.75)
WIND = ("wind_u_component_10m", "wind_v_component_10m")
COMMON = ("temperature_2m", "cloud_cover", "precipitation", "snowfall_water_equivalent", "cloud_cover_low",
          "cloud_cover_mid", "cloud_cover_high")

MODELS = {
    "ifs": Modele(
        "ifs", "ecmwf_ifs", "ECMWF IFS 9 km", 9.0,
        grilles.Source("octaedrique", (1, 6599680), octahedral=1280),
        levels=(0, 1, 2, 3), every=6, delay=7,
        variables=WIND + COMMON + ("wind_gusts_10m", "pressure_msl", "direct_radiation", "shortwave_radiation"),
        crs=("nom", "Reduced Gaussian Grid O1280"),
        # Le niveau fin (1/12°, tuiles de 15°) sur l'Europe, l'Afrique et le Moyen-Orient seulement (décision du 3 décembre
        # 2026 : alléger GitHub Actions ; ce niveau faisait 80 % du volume) : bornes générales alignées sur les tuiles,
        # 45° S à 75° N, 30° O à 75° E, lignes 3 à 10, colonnes 10 à 16, 56 tuiles par heure. Les niveaux 0 à 2 restent
        # mondiaux. Avec eux, 98 tuiles par heure, 10 486 fichiers à 107 heures : un seul Worker par famille.
        fine_zone=FINE_ZONE,
        complete_from_previous=True,
        attribution="Open-Meteo (CC BY 4.0), modèle IFS d'ECMWF (CC BY 4.0), modifié (regrillé)"),
    "gfs": Modele(
        "gfs", "ncep_gfs013", "GFS 0,13°", 13.0,
        grilles.Source("gaussienne", (1536, 3072), west=-180.0),
        levels=(0, 1, 2, 4), every=6, delay=8,
        variables=WIND + COMMON + ("shortwave_radiation", "diffuse_radiation"),
        crs=("bbox", (-89.912125, -180.0, 89.912125, 179.88281)),
        complement=("ncep_gfs025", GFS025, ("wind_gusts_10m", "pressure_msl"), ("bbox", (-90.0, -180.0, 90.0, 179.75))),
        sky_needs_complement=True,
        # Le niveau fin (0,125°, tuiles de 22,5°) sur la zone fine seulement (FINE_ZONE, décision du 3 décembre 2026) : 36
        # tuiles par heure au lieu de 128 ; hors de la zone, GFS garde son 0,25°. Avec les niveaux 0 à 2, 78 tuiles par
        # heure, 8 814 fichiers à 113 heures : un seul Worker par famille (plus de "-fin"). Une seule fenêtre (0,125° sur
        # la Terre) : ses niveaux 0 à 2 restent les mêmes pixels qu'avant. Deux fenêtres, comme ECMWF, auraient fait 18 %
        # de calcul en moins mais changé leurs valeurs (moyenne plus étroite, rafales sans le maximum des voisines).
        fine_zone=FINE_ZONE,
        two_windows=False,
        attribution="Open-Meteo (CC BY 4.0), modèle GFS de la NOAA (domaine public), modifié (regrillé)"),
    "arpege": Modele(
        "arpege", "meteofrance_arpege_europe", "ARPEGE Europe 0,1°", 11.0,
        grilles.Source("reguliere", (521, 741), 20.0, 72.0, -32.0, 42.0),
        levels=(2, 3), every=6, delay=5,
        variables=WIND + COMMON + ("wind_gusts_10m", "pressure_msl"),
        crs=("bbox", (20.0, -32.0, 72.0, 42.0)),
        zone=(20.0, 72.0, -32.0, 42.0),
        families=("vent", "air", "ciel", "nuages", "precipitations"),
        attribution="Open-Meteo (CC BY 4.0), modèle ARPEGE de Météo-France (Licence Ouverte 2.0), modifié (regrillé)"),
    "iconeu": Modele(
        "iconeu", "dwd_icon_eu_native", "ICON-EU 7 km", 7.0,
        grilles.Source("icosaedrique", (1, 768608)),
        levels=(2, 4, 5), every=6, delay=6,
        variables=WIND + COMMON + ("wind_gusts_10m", "pressure_msl", "rain", "showers", "direct_radiation",
                                   "diffuse_radiation"),
        crs=("nom", "ICON Native Grid"),
        # La zone fixe : le plus grand rectangle couvert par les centres d'ICON-EU (grilles.inner_zone, calculé le 2
        # décembre 2026), vérifiée à chaque passage.
        zone=(25.0, 71.5, -25.125, 63.625), main_runs=(0, 6, 12, 18), native_zone=True,
        attribution="Open-Meteo (CC BY 4.0), modèle ICON-EU du DWD (CC BY 4.0), modifié (regrillé)"),
    "icon2i": Modele(
        "icon2i", "italia_meteo_arpae_icon_2i", "ICON-2I 2,2 km", 2.2,
        grilles.Source("reguliere", (761, 761), 33.7, 48.9, 3.0, 22.0),
        levels=(5, 6), every=12, delay=3,
        variables=COMMON + ("wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "pressure_msl", "rain", "showers",
                            "direct_radiation", "shortwave_radiation"),
        crs=("bbox", (33.7, 3.0, 48.9, 22.0)),
        zone=(33.7, 48.9, 3.0, 22.0),
        # La bande du bord où un modèle à domaine limité est rappelé vers le modèle qui le pilote (inférée des réglages
        # habituels d'ICON-LAM, pas mesurée) : Gabès, Djerba et Tozeur y sont (note de format).
        margin=0.3,
        attribution="Open-Meteo (CC BY 4.0), modèle ICON-2I d'ItaliaMeteo-ARPAE (CC BY 4.0), modifié (regrillé)"),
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


def lead(run, valid):
    return round((valid - run).total_seconds() / 3600)


def wanted_times(run, valid_times):
    """Heure par heure sur hourly_hours(), puis toutes les trois heures jusqu'à sept jours et demi, parmi les heures du
    calcul (un calcul au pas de six heures au-delà de 144 h, ECMWF, n'en donne que celles qu'il a)."""
    hourly = hourly_hours()
    return [valid for valid in valid_times if 0 <= lead(run, valid) <= LAST_HOUR
            and (lead(run, valid) <= hourly or lead(run, valid) % 3 == 0)]


def older_times(previous, previous_times, last):
    """Les heures que le calcul d'avant ([previous], ses heures [previous_times]) ajoute après [last], la dernière du
    calcul court, choisies comme les siennes (wanted_times) : chacune garde ses propres pas."""
    return [valid for valid in wanted_times(previous, previous_times) if valid > last]


def steps(valid_times):
    """{heure: durée en heures du pas qui finit à cette heure}, d'après la suite des heures du calcul : les cumuls
    (pluie, rayonnement) d'un fichier couvrent le pas depuis le fichier précédent. L'heure du calcul n'a pas de pas."""
    ordered = sorted(valid_times)
    return {b: round((b - a).total_seconds() / 3600) for a, b in zip(ordered, ordered[1:])}


def align(model, moment):
    """Le dernier calcul pris par le modèle à [moment] ou avant (ICON-EU : le dernier principal)."""
    moment = moment.replace(minute=0, second=0, microsecond=0)
    back = min((moment.hour - hour) % 24 for hour in model.runs)
    return moment - dt.timedelta(hours=back)


def stale_after(model):
    """Âge au-delà duquel un calcul est figé : deux cycles plus le délai de parution."""
    return dt.timedelta(hours=2 * model.every + model.delay)


META = "{source}/{dataset}/{run:%Y/%m/%d/%H%M}Z/meta.json"


def meta_url(source, dataset, run):
    """Le meta.json d'un calcul (même forme que latest.json) : ses heures, ses grandeurs et s'il est complet."""
    return META.format(source=source, dataset=dataset, run=run)


BBOX = re.compile(r"BBOX\[\s*([-\d.]+)\s*,\s*([-\d.]+)\s*,\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\]")


def check_crs(expected, wkt, label):
    """Rend la raison si le crs_wkt d'un jeu ne dit plus ce que le catalogue attend (domaine ou grille changés chez
    Open-Meteo), sinon None. Un crs_wkt absent ne bloque pas (les anciens meta.json n'en ont pas toujours)."""
    if not wkt:
        return None
    kind, value = expected
    if kind == "nom":
        return None if value in wkt else f"{label} : la grille n'est plus \"{value}\" ({wkt[:80]}...)"
    found = BBOX.search(wkt)
    if not found:
        return f"{label} : le crs_wkt n'a plus de BBOX"
    bbox = tuple(float(x) for x in found.groups())
    if any(abs(a - b) > 1e-3 for a, b in zip(bbox, value)):
        return f"{label} : domaine {bbox}, le catalogue attend {value}"
    return None


def index_entry(key):
    """L'entrée fixe d'un modèle dans index["models"] : de quoi trouver son manifeste. Elle ne change qu'avec le
    catalogue ; `base` (l'adresse du Worker `mawsim-<clé>-index`) est ajoutée à la publication."""
    model = MODELS[key]
    zone = None if model.zone is None else {"south": model.zone[0], "north": model.zone[1], "west": model.zone[2],
                                            "east": model.zone[3]}
    return {"kind": "model", "name": model.name, "dataset": model.dataset, "km": model.km, "zone": zone,
            "margin": model.margin, "latest": MANIFEST, "source": model.attribution}


def index_entries(keys=None):
    return {key: index_entry(key) for key in (keys or MODELS)}
