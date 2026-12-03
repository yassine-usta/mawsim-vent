"""Prépare les tuiles des modèles fins (modeles.py) : lecture partielle de chaque heure, regrillage au plus proche voisin
vers la fenêtre du modèle (grilles.py), puis les familles d'ICON (vent, air, ciel, nuages, précipitations, soleil) par
leurs propres fonctions de codage, à chaque niveau du modèle et sur les seules tuiles de sa zone.

Chaque modèle écrit son manifeste (`<clé>/manifeste.json`) : son calcul, ses familles, son altitude. L'index n'en porte
qu'une entrée fixe (modeles.index_entry). Un modèle qui échoue n'écrit pas de manifeste : celui en ligne reste, et le
passage finit en échec pour que le minuteur relance. Les échecs nets : calcul figé (Fige), grandeur ou grille changée
chez Open-Meteo (SourceChangee), heures trop peu nombreuses (Incomplet).

Une famille absente d'un modèle (le soleil d'ARPEGE) ou une heure sans ses grandeurs (l'heure du calcul n'a ni pluie ni
rayonnement) est laissée et notée au journal ; un modèle qui échoue ne retient ni les autres ni ICON mondial (prepare.py).
"""
import concurrent.futures
import dataclasses
import datetime as dt
import itertools
import json
import math
import os
import shutil
import time

import numpy as np

import grilles
import lecture_natif
import modeles
import outils
import regrille
from familles import air, ciel, nuages, precipitations, soleil, vent

WIND = modeles.WIND
WIND_POLAR = ("wind_speed_10m", "wind_direction_10m")
PASCALS = 5000.0  # une pression médiane au-dessus de ce nombre est en pascals (la mer est vers 101 300 Pa, 1013 hPa)
MANIFEST_VERSION = 1
FULL_HOURS = 48  # seuil d'un passage : toutes les heures jusque-là...
REST_SHARE = 0.9  # ... et 90 % des suivantes, pour chaque famille


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


class Fige(Exception):
    """Le dernier calcul complet est plus vieux que deux cycles plus le délai de parution : la source est figée."""


class SourceChangee(Exception):
    """Une grandeur attendue manque, ou la grille du jeu n'est plus celle du catalogue."""


class Incomplet(Exception):
    """Trop d'heures manquent à une famille : le manifeste en ligne reste, le minuteur relancera."""


class Hour:
    """Une heure d'un modèle, regrillée sur sa fenêtre : `get(nom)` rend la grandeur (lignes du sud au nord) ou None."""

    def __init__(self, readers, variables):
        self.readers = readers  # [(lecteur, noms qu'il porte)]
        self.variables = variables
        self._cache = {}

    def raw(self, name):
        if name not in self._cache:
            value = None
            for reader, names in self.readers:
                if name in names:
                    try:
                        value = reader.get_child_by_name(name).read_array(None)
                    except ValueError:  # grandeur absente de ce fichier (l'heure du calcul n'a pas de cumuls)
                        value = None
                    break
            self._cache[name] = None if value is None else np.asarray(value, dtype=np.float32)
        return self._cache[name]

    def get(self, name):
        """Les grandeurs du fichier, et celles qu'on en tire quand le modèle ne les publie pas (modeles.py)."""
        if name in ("u", "v"):
            u, v = self.raw(WIND[0]), self.raw(WIND[1])
            if u is None or v is None:
                speed, direction = self.raw(WIND_POLAR[0]), self.raw(WIND_POLAR[1])
                if speed is None or direction is None:
                    return None
                # La direction est celle d'où vient le vent (0 : du nord, 90 : de l'est).
                angle = np.radians(direction)
                u, v = -speed * np.sin(angle), -speed * np.cos(angle)
            return u if name == "u" else v
        if name == "liquid":
            rain, showers = self.raw("rain"), self.raw("showers")
            total, snow = self.raw("precipitation"), self.raw("snowfall_water_equivalent")
            if rain is not None and showers is not None:
                return rain + showers
            if total is None:
                return None
            return np.maximum(total - (0.0 if snow is None else snow), 0.0)
        if name == "pressure_msl":
            pressure = self.raw(name)
            if pressure is not None and np.nanmedian(pressure) > PASCALS:
                # ECMWF (ecmwf_ifs) publie la pression en pascals, les autres en hectopascals (relevé du 2 décembre
                # 2026, face à l'API) : l'unité se lit dans les valeurs, pour qu'un changement chez Open-Meteo ne passe pas.
                pressure = pressure / 100.0
            return pressure
        if name == "direct":
            direct = self.raw("direct_radiation")
            if direct is None and self.raw("shortwave_radiation") is not None and self.raw("diffuse_radiation") is not None:
                direct = np.maximum(self.raw("shortwave_radiation") - self.raw("diffuse_radiation"), 0.0)
            return direct
        if name == "diffuse":
            diffuse = self.raw("diffuse_radiation")
            if diffuse is None and self.raw("shortwave_radiation") is not None and self.raw("direct_radiation") is not None:
                diffuse = np.maximum(self.raw("shortwave_radiation") - self.raw("direct_radiation"), 0.0)
            return diffuse
        return self.raw(name)

    def close(self):
        for reader, _ in self.readers:
            reader.close()


def needed(model, variables, complement=()):
    """Les grandeurs à lire dans le jeu du modèle : celles du catalogue (modeles.Modele.variables), moins celles du
    complément, parmi celles que le jeu publie."""
    return tuple(sorted(name for name in model.variables if name in variables and name not in complement))


# Grandeurs dont une maille large prend le maximum des points natifs plutôt que leur moyenne (grilles.Block) : les
# rafales, comme aux niveaux larges des tuiles (les "peaks" de write_family).
PEAKS = ("wind_gusts_10m",)


class View:
    """Une heure native déjà ouverte (lecture_natif.NativeReader), regrillée sur une fenêtre : les grandeurs ne sont lues
    qu'une fois, chaque fenêtre applique sa propre grille (grilles.Nearest ou grilles.Block) (modèle à deux fenêtres,
    modeles.Modele.windows)."""

    def __init__(self, reader, grid):
        self.reader, self.grid, self.grids = reader, grid, {}

    def get_child_by_name(self, name):
        if name not in self.grids:
            values = self.reader.values(name)
            if values is None:
                raise ValueError(f"variable absente : {name}")
            self.grids[name] = self.grid.apply(values, regrille.method_of(name), peak=name in PEAKS)
        return lecture_natif._Regridded(self.grids[name])

    def close(self):
        pass


@dataclasses.dataclass
class Layout:
    """Où écrire : une fenêtre du modèle, les niveaux qu'elle porte et les tuiles de chaque niveau."""
    model: modeles.Modele
    window: grilles.Window
    zone: tuple
    levels: tuple = None  # par défaut, tous les niveaux du modèle

    def __post_init__(self):
        if self.levels is None:
            self.levels = self.model.levels

    def factor(self, level):
        return int(round(modeles.LEVELS[level] / self.window.step))

    def tiles(self, level):
        return self.model.tiles(level, self.zone)


WRITERS = outils.WRITERS  # fils qui encodent les PNG, partagés avec ICON (outils.writer_pool)
# Heures en cours à la fois : pendant qu'une heure encode ses tuiles, la suivante se lit (téléchargement, décodage) et se
# regrille. La première heure passe seule (indices, caches) ; les tuiles sont les mêmes octets. Mesuré le 3 décembre 2026.
HOURS_IN_FLIGHT = 2


def save_tile(rgb, path):
    return outils.save_png(rgb, path)


def write_family(layout, folder, fields, peaks, channels):
    """Écrit les tuiles d'une famille pour une heure : [fields] sur la fenêtre fine, [peaks] (maximum plutôt que
    moyenne aux niveaux larges, pour les rafales), [channels(*champs)] rend les trois octets par point (la fonction de
    la famille, appelée au facteur 1 : les champs sont déjà à la maille du niveau). Rend (tuiles, octets).

    Les PNG sont encodés par les fils partagés du passage (outils.writer_pool), les mêmes octets qu'un seul fil."""
    window = layout.window
    jobs = []
    pool = outils.writer_pool()
    for level in layout.levels:
        factor = layout.factor(level)
        if window.row % factor or window.col % factor:
            raise grilles.GridError(f"fenêtre {window} mal alignée sur le niveau {level}")
        level_fields = [grilles.coarsen(field, factor, peak, periodic=window.is_global)
                        for field, peak in zip(fields, peaks)]
        layers = channels(*level_fields)
        if window.is_global:  # la colonne du méridien 180, égale à celle du -180
            layers = [np.concatenate([a, a[:, :1]], axis=1) for a in layers]
        row0, col0 = window.row // factor, window.col // factor
        height, width = layers[0].shape
        first_row, last_row, first_col, last_col = layout.tiles(level)
        os.makedirs(os.path.join(folder, str(level)), exist_ok=True)
        for row in range(first_row, last_row + 1):
            for col in range(first_col, last_col + 1):
                r, c = row * modeles.CELLS - row0, col * modeles.CELLS - col0
                if r < 0 or c < 0 or r + modeles.CELLS >= height or c + modeles.CELLS >= width:
                    raise grilles.GridError(f"tuile {level}/{row}-{col} hors de la fenêtre {window}")
                part = (slice(r, r + modeles.CELLS + 1), slice(c, c + modeles.CELLS + 1))
                rgb = np.dstack([layer[part] for layer in layers])
                jobs.append(pool.submit(save_tile, rgb, os.path.join(folder, str(level), f"{row}-{col}.png")))
    sizes = [job.result() for job in jobs]
    return len(sizes), sum(sizes)


def complete(*fields):
    return all(field is not None and not np.isnan(field).any() for field in fields)


def gusts_of(u, v, gust):
    """Les rafales, jamais sous le vent moyen (un modèle peut les donner plus faibles par endroits, ou à une autre
    maille : GFS les lit à 0,25°) ; le vent moyen là où elles manquent."""
    speed = np.hypot(u, v)
    if gust is None:
        return speed
    return np.maximum(np.where(np.isnan(gust), speed, gust), speed)


def write_hour(ctx, layout, hour, valid, span, coordinates, families=None):
    """Les familles du modèle pour une heure : {nom de la famille: (tuiles, octets)} des familles écrites. [families] :
    celles à écrire (par défaut, celles du modèle)."""
    model = layout.model
    families = model.families if families is None else families
    stamp = f"{valid:%Y%m%d%H}"
    done = {}

    def folder(module):
        return os.path.join(ctx.out, model.key, module.FOLDER, stamp)

    if "vent" in families:
        u, v = hour.get("u"), hour.get("v")
        if complete(u, v):
            gust = gusts_of(u, v, hour.get("wind_gusts_10m"))
            done["vent"] = write_family(layout, folder(vent), [u, v, gust], [False, False, True],
                                        lambda a, b, g: vent.wind_channels(a, b, g, 1))
    if "air" in families:
        temperature, cloud = hour.get("temperature_2m"), hour.get("cloud_cover")
        if complete(temperature, cloud):
            done["air"] = write_family(layout, folder(air), [temperature, cloud], [False, False],
                                       lambda t, c: air.air_channels(t, c, 1))
    if "ciel" in families:
        pressure, total = hour.get("pressure_msl"), hour.get("precipitation")
        if complete(pressure):
            rate = np.zeros_like(pressure) if total is None or span is None else total / span
            done["ciel"] = write_family(layout, folder(ciel), [pressure, rate], [False, False],
                                        lambda p, r: ciel.sky_channels(p, r, 1))
    if "nuages" in families:
        floors = [hour.get(name) for name in nuages.FIELDS]
        if complete(*floors):
            done["nuages"] = write_family(layout, folder(nuages), floors, [False] * 3,
                                          lambda a, b, c: nuages.cloud_channels(a, b, c, 1))
    if "precipitations" in families and span:
        total, liquid, snow = hour.get("precipitation"), hour.get("liquid"), hour.get("snowfall_water_equivalent")
        if complete(total, liquid):
            # Bornée au total : chez ECMWF et GFS (sans pluie séparée), la neige le dépasse parfois de quelques mm.
            snow = np.zeros_like(total) if snow is None else np.minimum(snow, total)
            rest = total - liquid - snow
            rest = np.where(rest > precipitations.ROUNDING, rest, 0.0).astype(np.float32)
            parts = [liquid / span, snow / span, rest / span]
            done["precipitations"] = write_family(layout, folder(precipitations), parts, [False] * 3,
                                                  lambda a, b, c: precipitations.precipitation_channels(a, b, c, 1))
    if "soleil" in families and span:
        direct, diffuse = hour.get("direct"), hour.get("diffuse")
        if complete(direct, diffuse):
            latitude, longitude = coordinates
            minutes = soleil.sunshine_per_hour(direct, latitude, longitude, valid, span).astype(np.float32)
            done["soleil"] = write_family(layout, folder(soleil), [direct + diffuse, minutes], [False, False],
                                          lambda r, m: soleil.sun_channels(r, m, 1))
    return done


# L'altitude de chaque modèle et sa part d'eau (tuiles fixes, sans heure), pour que l'app corrige la température par le
# relief (l'écart entre l'altitude du modèle et celle du lieu) et sépare la terre de l'eau comme le modèle les voit.

HSURF = "https://openmeteo.s3.us-west-2.amazonaws.com/data/{dataset}/static/HSURF.om"
HEIGHT_FOLDER = "h"
HEIGHT_LOW = -500.0  # m (la mer Morte est vers -430 m)
HEIGHT_QUANTUM = 0.5  # m par pas : jusqu'à 32 267 m sur deux octets
# Open-Meteo met -999 aux mailles d'eau du modèle, mer et lacs (relevé du 2 décembre 2026 sur les six jeux : Léman,
# Garde, Balaton, Ladoga, Caspienne, Victoria, lac Supérieur, lac de Tunis selon la finesse ; le chott el Djerid,
# lac salé presque toujours à sec, est de la terre).
WATER_MARK = -998.0


def read_hsurf(path):
    """L'altitude du modèle (m), à plat, du fichier fixe d'Open-Meteo (HSURF.om : la racine est le tableau)."""
    from omfiles import OmFileReader

    reader = OmFileReader.from_path(path)
    try:
        return np.asarray(reader.read_array(tuple(slice(None) for _ in reader.shape)), dtype=np.float32).reshape(-1)
    finally:
        reader.close()


def fetch_hsurf(folder, dataset, download, cells=None, log=print, refresh=False):
    """L'altitude de [dataset], téléchargée une fois dans [folder] ; retéléchargée si [refresh] (la grille a changé),
    ou une fois si elle est illisible ou n'a pas [cells] points."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"altitude-{dataset}.om")
    if refresh and os.path.exists(path):
        os.remove(path)
    for attempt in (1, 2):
        if not os.path.exists(path):
            download(HSURF.format(dataset=dataset), path)
        try:
            values = read_hsurf(path)
        except Exception as error:
            if attempt == 2:
                raise grilles.GridError(f"altitude illisible ({error})") from error
        else:
            if cells is None or values.size == cells:
                return values
            if attempt == 2:
                raise grilles.GridError(f"altitude de {values.size} points, la grille en a {cells}")
        log(f"  Altitude gardée de {dataset} illisible ou d'une autre grille : retéléchargée.")
        os.remove(path)


def height_fields(values):
    """(altitude, part de terre) d'une altitude d'Open-Meteo : l'eau (-999) compte 0 m et 0 de terre."""
    water = values <= WATER_MARK
    return np.where(water, 0.0, values).astype(np.float32), (~water).astype(np.float32)


def land_mean(weighted, land):
    """L'altitude moyenne des seuls points de terre, d'après la moyenne de (altitude x terre) et celle de la terre : une
    maille large à moitié en mer a l'altitude de sa terre, pas la moitié. 0 sur l'eau seule."""
    return np.where(land > 0.0, weighted / np.maximum(land, 1e-6), 0.0).astype(np.float32)


def height_channels(weighted, land):
    """Rouge et vert : altitude moyenne de la terre sur deux octets (demi-mètres depuis -500 m) ; bleu : part d'eau
    (0 à 255). [weighted] : altitude x part de terre, [land] : part de terre, au niveau voulu."""
    high, low = outils.encode_wide(land_mean(weighted, land), HEIGHT_LOW, HEIGHT_QUANTUM)
    return [high, low, np.round(np.clip(1.0 - land, 0.0, 1.0) * 255.0).astype(np.uint8)]


def height_encoding():
    return {"height": {"channels": "red,green", "low": HEIGHT_LOW, "quantum": HEIGHT_QUANTUM, "unit": "m",
                       "mean": "terre seule"},
            "water": {"channel": "blue", "scale": 255, "unit": "part de la maille en eau (mer et lacs), de 0 à 1"},
            "tile": {"cells": outils.CELLS, "north_up": True}}


def model_height(ctx, layouts, nearests, folder, log=print):
    """Les tuiles fixes de l'altitude d'un modèle fin (`<clé>/h/`) et leur entrée (manifeste, "height"), fenêtre par
    fenêtre (chacune ses niveaux)."""
    layout = layouts[0]
    model = layout.model
    values = fetch_hsurf(folder, model.dataset, ctx.tools.download, model.source.cells, log,
                         refresh=any(nearest.fresh for nearest in nearests))
    # Altitude et terre sur les points natifs d'abord (l'eau y vaut -999), puis sur chaque fenêtre : au plus proche voisin,
    # c'est la même chose qu'après ; en moyenne par maille (grilles.Block), la moyenne de la terre seule et la part d'eau.
    elevation, land = height_fields(np.asarray(values, dtype=np.float32).reshape(-1))
    for each, grid in zip(layouts, nearests):
        write_family(each, os.path.join(ctx.out, model.key, HEIGHT_FOLDER), [grid.apply(elevation * land), grid.apply(land)],
                     [False, False], height_channels)
    return {"dataset": model.dataset, "path": f"{model.key}/{HEIGHT_FOLDER}/{{level}}/{{row}}-{{col}}.png",
            **height_encoding(), "levels": [level_entry(layout, level) for level in model.levels],
            "zone": zone_entry(layout.zone)}


def icon_height(ctx, dataset="dwd_icon_global_native", log=print):
    """Les tuiles fixes de l'altitude d'ICON mondial (h/, niveaux 0 à 2 comme le vent) et leur entrée
    (layers.height, une famille faite une fois : "kept"), regrillées par les poids d'ICON (regrille.py) : la même maille
    que ses tuiles."""
    folder = ctx.weights or ctx.work
    values = fetch_hsurf(os.path.join(folder, "modeles"), dataset, ctx.tools.download, log=log)
    weights = regrille.load_or_build(folder, dataset, values.size, ctx.tools.download, log=log)
    elevation, land = height_fields(weights.apply(values, regrille.NEAREST))
    weighted = elevation * land
    outils.write_tiles(lambda factor: height_channels(outils.coarser(weighted, factor), outils.coarser(land, factor)),
                       weights.step, os.path.join(ctx.out, HEIGHT_FOLDER))
    return {"kind": "height", "kept": True, "dataset": dataset, "path": HEIGHT_FOLDER + "/{level}/{row}-{col}.png",
            **height_encoding(),
            "levels": [{"id": i, "step": step, "span": step * outils.CELLS, "rows": int(round(180 / (step * outils.CELLS))),
                        "cols": int(round(360 / (step * outils.CELLS)))} for i, step in enumerate(outils.LEVELS)],
            "zone": None}


MODULES = {"vent": vent, "air": air, "ciel": ciel, "nuages": nuages, "precipitations": precipitations, "soleil": soleil}


def level_entry(layout, level):
    """Un niveau d'une famille : sa maille, ses tuiles, et le Worker qui le sert (`worker` : le suffixe du nom,
    "" pour le Worker principal de la famille ; `parts` : les lignes de tuiles de chaque Worker, quand un niveau est
    découpé). La publication ajoute à chacun son adresse (`base`)."""
    step = modeles.LEVELS[level]
    span = modeles.span(level)
    first_row, last_row, first_col, last_col = layout.tiles(level)
    entry = {"id": level, "step": step, "span": span, "rows": int(round(180.0 / span)), "cols": int(round(360.0 / span)),
             "first_row": first_row, "last_row": last_row, "first_col": first_col, "last_col": last_col}
    workers = [w for w in layout.model.worker_plan() if level in w.levels]
    if len(workers) == 1 and not workers[0].rows:
        entry["worker"] = workers[0].suffix
    else:
        entry["parts"] = [{"first_row": max(first_row, w.rows[0]), "last_row": min(last_row, w.rows[1]),
                           "worker": w.suffix} for w in workers]
    return entry


def zone_entry(zone):
    return None if zone is None else {"south": round(zone[0], 4), "north": round(zone[1], 4),
                                      "west": round(zone[2], 4), "east": round(zone[3], 4)}


def family_entry(sub, layout, name, times):
    """L'entrée d'une famille d'un modèle : celle de la famille d'ICON (mêmes champs, mêmes codages), avec le dossier,
    les niveaux et la zone du modèle, et les dates de son calcul."""
    module = MODULES[name]
    entry = module.entry(sub, times)
    if name == "vent":
        entry = {**entry, **sub.provenance(model=sub.model)}
    entry["path"] = f"{layout.model.key}/{module.FOLDER}/{{time}}/{{level}}/{{row}}-{{col}}.png"
    entry["levels"] = [level_entry(layout, level) for level in layout.model.levels]
    entry["zone"] = zone_entry(layout.zone)
    return entry


@dataclasses.dataclass
class Calcul:
    run: dt.datetime
    times: list  # toutes les heures du calcul
    meta: dict  # latest.json ou meta.json du calcul (source_modified, crs_wkt, variables)
    variables: tuple


@dataclasses.dataclass
class Choix:
    """Ce que le passage prépare : le calcul, celui du complément (GFS 0,25°) s'il est à jour, et le calcul d'avant
    qui finit la semaine d'un calcul court (6 et 18 h d'ECMWF), s'il le faut et s'il est complet."""
    calcul: Calcul
    complement: Calcul = None
    previous: Calcul = None


def read_calcul(tools, dataset, run, latest=None):
    """Le calcul [run] de [dataset] : latest.json s'il le décrit, sinon son meta.json. None s'il n'est pas complet ou
    pas lisible."""
    if latest is not None and tools.parse_time(latest["reference_time"]) == run:
        meta = latest
    else:
        try:
            meta = tools.fetch_json(modeles.meta_url(tools.SOURCE, dataset, run))
        except Exception:  # pas encore écrit (404), ou serveur muet : comme un calcul en cours
            return None
    if not meta.get("completed", False):
        return None
    return Calcul(run, [tools.parse_time(t) for t in meta.get("valid_times", ())], meta, tuple(meta.get("variables", ())))


def last_complete(model, tools, dataset=None):
    """Le dernier calcul complet que prend le modèle : celui de latest.json, sinon (en cours) le précédent, par son
    meta.json ; pour ICON-EU, le dernier calcul principal. None si aucun des deux n'est complet."""
    dataset = dataset or model.dataset
    latest = tools.fetch_json(f"{tools.SOURCE}/{dataset}/latest.json")
    target = modeles.align(model, tools.parse_time(latest["reference_time"]))
    calcul = read_calcul(tools, dataset, target, latest)
    if calcul is None:
        calcul = read_calcul(tools, dataset, modeles.align(model, target - dt.timedelta(hours=1)), latest)
    return calcul


def check_source(model, calcul, dataset, expected, crs, log=print):
    """Échec net (SourceChangee) si une grandeur attendue manque au calcul ou si sa grille n'est plus celle du
    catalogue."""
    missing = [name for name in expected if name not in calcul.variables]
    if missing:
        raise SourceChangee(f"{dataset} : grandeurs absentes du calcul du {calcul.run:%d/%m %H} h : {', '.join(missing)}")
    reason = modeles.check_crs(crs, calcul.meta.get("crs_wkt", ""), dataset)
    if reason:
        raise SourceChangee(reason)


def find_run(model, tools, now=None, log=print):
    """Le calcul à préparer (Choix), ou None si le serveur n'a rien de complet. Lève Fige si le dernier calcul complet
    a plus de deux cycles plus le délai de parution, SourceChangee si le jeu ne publie plus ce qu'on attend."""
    now = now or utcnow()
    calcul = last_complete(model, tools)
    if calcul is None:
        return None
    age = now - calcul.run
    if age > modeles.stale_after(model):
        raise Fige(f"{model.dataset} : dernier calcul complet du {calcul.run:%d/%m/%Y à %H h} UTC, vieux de "
                   f"{age.total_seconds() / 3600:.0f} h (plus que deux cycles et le délai de parution : "
                   f"{modeles.stale_after(model).total_seconds() / 3600:.0f} h) : source figée")
    check_source(model, calcul, model.dataset, model.variables, model.crs, log)
    choice = Choix(calcul)
    if model.complement:
        dataset, _, names, crs = model.complement
        other = read_calcul(tools, dataset, calcul.run, tools.fetch_json(f"{tools.SOURCE}/{dataset}/latest.json"))
        if other is None:
            log(f"  {dataset} n'a pas encore le calcul du {calcul.run:%d/%m %H} h : {model.key} sans ce qu'il apporte "
                f"({', '.join(names)}), donc sans la famille du ciel et avec les rafales du vent moyen")
        else:
            check_source(model, other, dataset, names, crs, log)
            choice.complement = other
    if model.complete_from_previous and calcul.times and modeles.lead(calcul.run, max(calcul.times)) < modeles.LAST_HOUR:
        previous = read_calcul(tools, model.dataset, calcul.run - dt.timedelta(hours=model.every))
        if previous is None:
            log(f"  Calcul d'avant ({calcul.run - dt.timedelta(hours=model.every):%d/%m %H} h) illisible : la semaine "
                f"s'arrête à {modeles.lead(calcul.run, max(calcul.times))} h")
        else:
            check_source(model, previous, model.dataset, model.variables, model.crs, log)
            choice.previous = previous
    return choice


def schedule(choice, limit=0):
    """Les heures à préparer, [(heure, calcul d'origine)] : celles du calcul, puis celles que le calcul d'avant ajoute
    au bout de la semaine. [limit] (essais) : comme source_icon.plan."""
    run = choice.calcul.run
    times = [(valid, run) for valid in modeles.wanted_times(run, choice.calcul.times)]
    older = []
    if choice.previous and times:
        older = [(valid, choice.previous.run)
                 for valid in modeles.older_times(choice.previous.run, choice.previous.times, times[-1][0])]
    if limit:
        times = times[:abs(limit)]
        older = older[:1] if limit < 0 else []
    return times + older


def check_threshold(model, run, planned, done, log=print):
    """Seuil d'un passage, famille par famille : toutes les heures prévues jusqu'à 48 h (l'heure du calcul n'est exigée
    que du vent : elle n'a pas de cumuls) et 90 % des suivantes. Lève Incomplet sinon."""
    short = []
    for name, written in done.items():
        written = set(written)
        early = [v for v in planned if modeles.lead(run, v) <= FULL_HOURS and (v != run or name == "vent")]
        late = [v for v in planned if modeles.lead(run, v) > FULL_HOURS]
        missing = [v for v in early if v not in written]
        kept = sum(1 for v in late if v in written)
        if missing or kept < math.ceil(REST_SHARE * len(late)):
            short.append(f"{name} ({len(missing)} heures manquent avant {FULL_HOURS} h, {kept} sur {len(late)} après)")
    if short:
        raise Incomplet(f"{model.key} : heures trop peu nombreuses : {' ; '.join(short)}")


def future_layers(manifest, now, log=print):
    """Retire d'un manifeste les familles qui n'ont plus d'heure à venir, et le dit ; rend le manifeste (le même
    dictionnaire). Sert à la préparation et à la publication (un manifeste en ligne repris)."""
    layers = manifest.get("layers", {})
    for key in list(layers):
        times = [outils.parse_time(t) for t in layers[key].get("times", ())]
        if not times or max(times) < now:
            log(f"  {manifest.get('key', '?')} : famille {key} sans heure à venir, retirée du manifeste")
            del layers[key]
    return manifest


def coverage(model, nearest, window):
    """La zone fixe d'une grille native, vérifiée : tous ses points doivent être à moins d'une maille d'un centre."""
    if not model.native_zone:
        return model.zone
    found = grilles.inner_zone(nearest.covered(model.km), window, model.zone)
    if any(abs(a - b) > 1e-6 for a, b in zip(found, model.zone)):
        raise SourceChangee(f"{model.dataset} : les centres ne couvrent plus la zone du catalogue {model.zone} "
                            f"(couverte : {tuple(round(x, 4) for x in found)})")
    return model.zone


def prepare_model(ctx, model, log=print):
    """Prépare un modèle fin : ses tuiles, son altitude et son manifeste (`<clé>/manifeste.json`), qu'il rend aussi.
    None si le serveur n'a aucun calcul complet. Lève Fige, SourceChangee ou Incomplet (pas de manifeste écrit)."""
    tools = ctx.tools
    started = time.time()
    now = ctx.now or utcnow()
    choice = find_run(model, tools, now, log)
    if choice is None:
        log(f"Modèle {model.key} ({model.dataset}) : pas de calcul complet chez Open-Meteo, laissé.")
        return None
    calcul = choice.calcul
    # Vu complet par l'atelier : maintenant (chaque modèle a le sien), sauf si celui qui lance l'atelier le donne.
    received = ctx.received or now
    planned = schedule(choice, ctx.limit)
    steps = {calcul.run: modeles.steps(calcul.times)}
    if choice.previous:
        steps[choice.previous.run] = modeles.steps(choice.previous.times)
    families = tuple(name for name in model.families
                     if not (name == "ciel" and model.sky_needs_complement and choice.complement is None))
    for name in model.families:
        if name not in families:
            log(f"  Famille {name} laissée : le complément manque à ce calcul")
    folder = os.path.join(ctx.weights or ctx.work, "modeles")
    windows = model.windows()

    def coordinates(refresh=False):
        return regrille.coordinates(folder, model.dataset, model.source.cells, tools.download, refresh=refresh, log=log)

    tag = regrille.fetch_tag(regrille.STATIC.format(dataset=model.dataset)) if model.source.kind == "icosaedrique" else ""
    nearests = [grilles.load_or_build(folder, model.dataset, model.source, window, coordinates, log, tag=tag)
                for _, window in windows]
    if model.split:
        # Les niveaux larges : moyenne des points natifs de chaque maille (grilles.Block), plus le plus proche voisin.
        block_started = time.time()
        lat, lon = grilles.source_points(model.source, coordinates)
        nearests[0] = grilles.Block(nearests[0], lat, lon)
        del lat, lon
        log(f"  Mailles des niveaux larges : {nearests[0].present.size} avec des points natifs, {nearests[0].empty} sans "
            f"(plus proche voisin), en {time.time() - block_started:.1f} s.")
    zone = coverage(model, nearests[0], windows[0][1])
    layouts = [Layout(model, window, zone, levels) for levels, window in windows]
    layout = layouts[0]
    try:
        height = model_height(ctx, layouts, nearests, folder, log)
    except Exception as error:  # l'altitude manque : les couches du modèle restent utiles
        log(f"  Altitude de {model.key} laissée ({type(error).__name__} : {error})")
        height = None
    extras = None
    if choice.complement:
        dataset, source, names, _ = model.complement
        extras = (dataset, [grilles.load_or_build(folder, dataset, source, window, None, log) for _, window in windows],
                  names)
    names = needed(model, calcul.variables, extras[2] if extras else ())
    places = [(window.latitudes()[:, None], window.longitudes()[None, :]) for _, window in windows]
    log(f"Modèle {model.key} ({model.dataset}), calcul du {calcul.run:%d/%m/%Y à %H h} UTC, {len(planned)} heures"
        + (f" (dont {sum(1 for _, o in planned if o != calcul.run)} du calcul de {choice.previous.run:%H} h)"
           if choice.previous else "")
        + ", " + " ; ".join(f"niveaux {','.join(map(str, levels))} : fenêtre {window.rows} x {window.cols} au pas de "
                            f"{window.step:.4g}°" for levels, window in windows)
        + f", zone {zone_entry(zone)}.")
    done = {name: [] for name in families}
    tiles = weight = downloaded = 0

    def one_hour(valid, origin):
        """Une heure : (familles écrites {nom: (tuiles, octets)}, octets lus, secondes), ou None si elle est illisible
        (sauf la première, qui arrête le modèle)."""
        hour_started = time.time()
        stem = os.path.join(ctx.work, f"{model.dataset}-{origin:%Y%m%d%H}-{valid:%Y%m%d%H}")
        local = stem + ".blocs.npz" if ctx.keep_files else None
        readers = []
        try:
            main = lecture_natif.NativeReader(tools.source_url(model.dataset, origin, valid), lambda cells: nearests[0],
                                              names, local)
            readers.append((main, set(calcul.variables), nearests))
            if extras and origin == calcul.run:
                dataset, others, other_names = extras
                stem2 = os.path.join(ctx.work, f"{dataset}-{origin:%Y%m%d%H}-{valid:%Y%m%d%H}")
                second = lecture_natif.NativeReader(tools.source_url(dataset, origin, valid), lambda cells: others[0],
                                                    other_names, stem2 + ".blocs.npz" if ctx.keep_files else None)
                readers.append((second, set(other_names), others))
        except Exception as error:
            for reader, _, _ in readers:
                reader.close()
            if valid == planned[0][0]:
                raise
            log(f"  {valid:%d/%m %H h} : heure illisible ({error}), laissée")
            return None
        # Une heure par fenêtre : la première lit et regrille (NativeReader), les autres reprennent les mêmes valeurs
        # natives avec leurs indices (View) ; rien n'est lu deux fois.
        hours = [Hour([(reader if i == 0 and not model.split else View(reader, grids[i]), kinds)
                       for reader, kinds, grids in readers], calcul.variables) for i in range(len(layouts))]
        try:
            parts = [write_hour(ctx, each, hour, valid, steps[origin].get(valid), place, families)
                     for each, hour, place in zip(layouts, hours, places)]
            written = {name: (sum(p[name][0] for p in parts), sum(p[name][1] for p in parts))
                       for name in parts[0] if all(name in p for p in parts)}
        finally:
            got = sum(reader.downloaded for reader, _, _ in readers)
            for hour in hours:
                hour.close()
        return written, got, time.time() - hour_started

    # La première heure seule (elle arrête le modèle si elle est illisible), puis HOURS_IN_FLIGHT heures à la fois :
    # pendant qu'une heure encode ses tuiles, la suivante se lit et se regrille. Les résultats arrivent dans l'ordre.
    first = [one_hour(*planned[0])] if planned else []
    with concurrent.futures.ThreadPoolExecutor(max(1, HOURS_IN_FLIGHT), thread_name_prefix="heure") as pool:
        results = itertools.chain(first, pool.map(lambda item: one_hour(*item), planned[1:]))
        for (valid, origin), result in zip(planned, results):
            if result is None:
                continue
            written, got, seconds = result
            downloaded += got
            for name, (count, size) in written.items():
                done[name].append(valid)
                tiles, weight = tiles + count, weight + size
            left = [name for name in families if name not in written]
            log(f"  {valid:%d/%m %H h} : {sum(c for c, _ in written.values())} tuiles, "
                f"{sum(s for _, s in written.values()) / 1024:.0f} Ko, {got / 1048576:.1f} Mo lus, "
                f"{seconds:.0f} s ({time.time() - started:.0f} s en tout)"
                + (f", laissées : {', '.join(left)}" if left else ""))
    ctx.shared.setdefault("models_stats", {})[model.key] = {"tiles": tiles, "weight": weight, "downloaded": downloaded,
                                                            "seconds": round(time.time() - started)}
    check_threshold(model, calcul.run, [valid for valid, _ in planned], done, log)
    sub = dataclasses.replace(ctx, model=model.dataset, source=None, latest=calcul.meta, run=calcul.run,
                              received=received)
    layers = {}
    for name in families:
        if done[name]:
            layers["wind" if name == "vent" else MODULES[name].LAYER] = family_entry(sub, layout, name, done[name])
    if "wind" in layers and model.complement and choice.complement is None:
        layers["wind"]["gusts"] = False  # bleu = vent moyen : rafales inconnues pour ce calcul (note de format)
    manifest = {"version": MANIFEST_VERSION, "kind": "model", "key": model.key, "name": model.name,
                "dataset": model.dataset, "km": model.km, "grid": model.source.kind, **sub.provenance(),
                "created": outils.format_time(utcnow()),
                "completed_from": outils.format_time(choice.previous.run) if choice.previous and any(
                    origin != calcul.run for _, origin in planned) else None,
                "complement": ({"dataset": model.complement[0], "run": outils.format_time(choice.complement.run)}
                               if choice.complement else None) if model.complement else None,
                "source": model.attribution, "zone": zone_entry(zone), "margin": model.margin,
                "levels": list(model.levels), "layers": layers, **({"height": height} if height else {})}
    if ctx.limit:  # essais : quelques heures d'un calcul parfois déjà passées ; on prévient sans rien retirer
        future_layers(json.loads(json.dumps(manifest)), now, lambda text: log(text.replace("retirée", "à retirer hors essai")))
    else:
        future_layers(manifest, now, log)
    if not manifest["layers"]:
        raise Incomplet(f"{model.key} : aucune famille n'a d'heure à venir")
    path = os.path.join(ctx.out, model.key, modeles.MANIFEST)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as out:
        json.dump(manifest, out, ensure_ascii=False, indent=1)
    return manifest


def prepare_models(ctx, models, log=print):
    """Les modèles fins, chacun pour soi : ({clé: manifeste} de ceux qui ont pu être préparés, {clé: raison} de ceux qui
    ont échoué). Un modèle sans calcul complet chez Open-Meteo n'est ni l'un ni l'autre."""
    entries, failures = {}, {}
    for model in models:
        try:
            entry = prepare_model(ctx, model, log)
        except Exception as error:
            failures[model.key] = f"{type(error).__name__} : {error}"
            log(f"Modèle {model.key} laissé ({failures[model.key]})")
            # Ses tuiles déjà écrites partent avec lui : un dossier de modèle sans manifeste ne se publie pas.
            shutil.rmtree(os.path.join(ctx.out, model.key), ignore_errors=True)
            continue
        if entry:
            entries[model.key] = entry
    return entries, failures
