"""Prépare les tuiles des modèles fins (modeles.py) : lecture partielle de chaque heure, regrillage au plus proche voisin
vers la fenêtre du modèle (grilles.py), puis les familles d'ICON (vent, air, ciel, nuages, précipitations, soleil) par
leurs propres fonctions de codage, à chaque niveau du modèle et sur les seules tuiles de sa zone.

Une famille absente d'un modèle (le soleil d'ARPEGE) ou une heure sans ses grandeurs (l'heure du calcul n'a ni pluie ni
rayonnement) est laissée ; un modèle qui échoue ne retient ni les autres ni ICON mondial (prepare.py).
"""
import concurrent.futures
import dataclasses
import datetime as dt
import os
import time

import numpy as np
from PIL import Image

import grilles
import lecture_natif
import modeles
import outils
import regrille
from familles import air, ciel, nuages, precipitations, soleil, vent

WIND = ("wind_u_component_10m", "wind_v_component_10m")
WIND_POLAR = ("wind_speed_10m", "wind_direction_10m")
PASCALS = 5000.0  # une pression médiane au-dessus de ce nombre est en pascals (la mer est vers 101 300 Pa, 1013 hPa)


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
    """Les grandeurs à lire pour les familles du modèle, parmi celles que publie son jeu de données."""
    wanted = set()
    if "vent" in model.families:
        wanted |= set(WIND) | set(WIND_POLAR) | {"wind_gusts_10m"}
    if "air" in model.families:
        wanted |= {"temperature_2m", "cloud_cover"}
    if "ciel" in model.families:
        wanted |= {"pressure_msl", "precipitation"}
    if "nuages" in model.families:
        wanted |= {"cloud_cover_low", "cloud_cover_mid", "cloud_cover_high"}
    if "precipitations" in model.families:
        wanted |= {"precipitation", "rain", "showers", "snowfall_water_equivalent"}
    if "soleil" in model.families:
        wanted |= {"direct_radiation", "diffuse_radiation", "shortwave_radiation"}
    if set(WIND) <= set(variables):
        wanted -= set(WIND_POLAR)
    wanted -= set(complement)
    return tuple(name for name in sorted(wanted) if name in variables)


@dataclasses.dataclass
class Layout:
    """Où écrire : la fenêtre du modèle, ses niveaux et les tuiles de chaque niveau."""
    model: modeles.Modele
    window: grilles.Window
    zone: tuple

    def factor(self, level):
        return int(round(modeles.LEVELS[level] / self.window.step))

    def tiles(self, level):
        return self.model.tiles(level, self.zone)


WRITERS = min(8, os.cpu_count() or 2)  # fils qui encodent les PNG : Pillow lâche le verrou de Python pendant l'encodage


def save_tile(rgb, path):
    Image.fromarray(rgb[::-1], "RGB").save(path, optimize=True)  # ligne 0 : le sud ; le nord en haut
    return os.path.getsize(path)


def write_family(layout, folder, fields, peaks, channels):
    """Écrit les tuiles d'une famille pour une heure : [fields] sur la fenêtre fine, [peaks] (maximum plutôt que
    moyenne aux niveaux larges, pour les rafales), [channels(*champs)] rend les trois octets par point (la fonction de
    la famille, appelée au facteur 1 : les champs sont déjà à la maille du niveau). Rend (tuiles, octets).

    Les PNG sont encodés par WRITERS fils (les mêmes octets qu'un seul : l'encodage ne dépend que de l'image)."""
    window = layout.window
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(WRITERS) as pool:
        for level in layout.model.levels:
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


def write_hour(ctx, layout, hour, valid, span, coordinates):
    """Les familles du modèle pour une heure : {nom de la famille: (tuiles, octets)} des familles écrites."""
    model = layout.model
    stamp = f"{valid:%Y%m%d%H}"
    done = {}

    def folder(module):
        return os.path.join(ctx.out, model.key, module.FOLDER, stamp)

    if "vent" in model.families:
        u, v = hour.get("u"), hour.get("v")
        if complete(u, v):
            gust = hour.get("wind_gusts_10m")
            gust = np.hypot(u, v) if gust is None else np.where(np.isnan(gust), np.hypot(u, v), gust)
            done["vent"] = write_family(layout, folder(vent), [u, v, gust], [False, False, True],
                                        lambda a, b, g: vent.wind_channels(a, b, g, 1))
    if "air" in model.families:
        temperature, cloud = hour.get("temperature_2m"), hour.get("cloud_cover")
        if complete(temperature, cloud):
            done["air"] = write_family(layout, folder(air), [temperature, cloud], [False, False],
                                       lambda t, c: air.air_channels(t, c, 1))
    if "ciel" in model.families:
        pressure, total = hour.get("pressure_msl"), hour.get("precipitation")
        if complete(pressure):
            rate = np.zeros_like(pressure) if total is None or span is None else total / span
            done["ciel"] = write_family(layout, folder(ciel), [pressure, rate], [False, False],
                                        lambda p, r: ciel.sky_channels(p, r, 1))
    if "nuages" in model.families:
        floors = [hour.get(name) for name in nuages.FIELDS]
        if complete(*floors):
            done["nuages"] = write_family(layout, folder(nuages), floors, [False] * 3,
                                          lambda a, b, c: nuages.cloud_channels(a, b, c, 1))
    if "precipitations" in model.families and span:
        total, liquid, snow = hour.get("precipitation"), hour.get("liquid"), hour.get("snowfall_water_equivalent")
        if complete(total, liquid):
            # Bornée au total : chez ECMWF et GFS (sans pluie séparée), la neige le dépasse parfois de quelques mm.
            snow = np.zeros_like(total) if snow is None else np.minimum(snow, total)
            rest = total - liquid - snow
            rest = np.where(rest > precipitations.ROUNDING, rest, 0.0).astype(np.float32)
            parts = [liquid / span, snow / span, rest / span]
            done["precipitations"] = write_family(layout, folder(precipitations), parts, [False] * 3,
                                                  lambda a, b, c: precipitations.precipitation_channels(a, b, c, 1))
    if "soleil" in model.families and span:
        direct, diffuse = hour.get("direct"), hour.get("diffuse")
        if complete(direct, diffuse):
            latitude, longitude = coordinates
            minutes = soleil.sunshine_per_hour(direct, latitude, longitude, valid, span).astype(np.float32)
            done["soleil"] = write_family(layout, folder(soleil), [direct + diffuse, minutes], [False, False],
                                          lambda r, m: soleil.sun_channels(r, m, 1))
    return done


MODULES = {"vent": vent, "air": air, "ciel": ciel, "nuages": nuages, "precipitations": precipitations, "soleil": soleil}


def level_entry(layout, level):
    step = modeles.LEVELS[level]
    span = modeles.span(level)
    first_row, last_row, first_col, last_col = layout.tiles(level)
    return {"id": level, "step": step, "span": span, "rows": int(round(180.0 / span)), "cols": int(round(360.0 / span)),
            "first_row": first_row, "last_row": last_row, "first_col": first_col, "last_col": last_col}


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
    latest: dict  # latest.json, pour source_modified ; vide pour un calcul pris à la liste du serveur
    variables: tuple


COMPLEMENT_EVERY = 6  # heures entre deux calculs du jeu complémentaire (GFS 0,25° : 0, 6, 12 et 18 h)


def find_run(model, tools, fetch_text=None):
    """Le calcul à préparer : le dernier complet ; pour ICON-EU, le dernier calcul principal (modeles.py) ; pour GFS, le
    dernier que les deux jeux (0,13° et 0,25°) ont complet. Un calcul plus ancien que celui de latest.json est décrit
    par la liste des fichiers du serveur. None si le serveur n'a rien de complet."""
    latest = tools.fetch_json(f"{tools.SOURCE}/{model.dataset}/latest.json")
    if not latest.get("completed", False):
        return None
    run = tools.parse_time(latest["reference_time"])
    variables = tuple(latest.get("variables", ()))
    target = run
    if model.main_runs and run.hour not in model.main_runs:
        target = run - dt.timedelta(hours=min((run.hour - h) % 24 for h in model.main_runs))
    if model.complement:
        other = tools.fetch_json(f"{tools.SOURCE}/{model.complement[0]}/latest.json")
        other_run = tools.parse_time(other["reference_time"])
        if not other.get("completed", False):
            other_run -= dt.timedelta(hours=COMPLEMENT_EVERY)
        target = min(target, other_run)
    if target == run:
        return Calcul(run, [tools.parse_time(t) for t in latest["valid_times"]], latest, variables)
    times = modeles.listed_times(model.dataset, target, fetch_text)
    return Calcul(target, times, {}, variables) if times else None


def prepare_model(ctx, model, log=print):
    """Prépare un modèle fin et rend son entrée d'index (index["models"][clé]), ou None si rien n'a pu l'être."""
    tools = ctx.tools
    started = time.time()
    calcul = find_run(model, tools)
    if calcul is None:
        log(f"Modèle {model.key} ({model.dataset}) : pas de calcul complet chez Open-Meteo, laissé.")
        return None
    # Vu complet par l'atelier : maintenant (chaque modèle a le sien), sauf si celui qui lance l'atelier le donne.
    received = ctx.received or ctx.now or dt.datetime.now(dt.timezone.utc)
    times = modeles.wanted_times(calcul.run, calcul.times)
    if ctx.limit:
        times = times[:abs(ctx.limit)]
    steps = modeles.steps(calcul.times)
    folder = os.path.join(ctx.weights or ctx.work, "modeles")
    window = model.window()

    def coordinates():
        return regrille.coordinates(folder, model.dataset, model.source.cells, tools.download, log=log)

    nearest = grilles.load_or_build(folder, model.dataset, model.source, window, coordinates, log)
    zone = model.zone
    if model.native_zone:
        zone = grilles.inner_zone(nearest.covered(model.km), window, model.zone)
    layout = Layout(model, window, zone)
    extra = None
    if model.complement:
        dataset, source, names = model.complement
        extra = (dataset, grilles.load_or_build(folder, dataset, source, window, None, log), names)
    names = needed(model, calcul.variables, extra[2] if extra else ())
    latitude = window.latitudes()[:, None]
    longitude = window.longitudes()[None, :]
    log(f"Modèle {model.key} ({model.dataset}), calcul du {calcul.run:%d/%m/%Y à %H h} UTC, {len(times)} heures, "
        f"fenêtre {window.rows} x {window.cols} au pas de {window.step:.4g}°, zone {zone_entry(zone)}.")
    done = {name: [] for name in model.families}
    tiles = weight = downloaded = 0
    for valid in times:
        hour_started = time.time()
        stem = os.path.join(ctx.work, f"{model.dataset}-{calcul.run:%Y%m%d%H}-{valid:%Y%m%d%H}")
        local = stem + ".blocs.npz" if ctx.keep_files else None
        readers = []
        try:
            main = lecture_natif.NativeReader(tools.source_url(model.dataset, calcul.run, valid), lambda cells: nearest,
                                              names, local)
            readers.append((main, set(calcul.variables)))
            if extra:
                dataset, other, other_names = extra
                stem2 = os.path.join(ctx.work, f"{dataset}-{calcul.run:%Y%m%d%H}-{valid:%Y%m%d%H}")
                second = lecture_natif.NativeReader(tools.source_url(dataset, calcul.run, valid), lambda cells: other,
                                                    other_names, stem2 + ".blocs.npz" if ctx.keep_files else None)
                readers.append((second, set(other_names)))
        except Exception as error:
            for reader, _ in readers:
                reader.close()
            if valid == times[0]:
                raise
            log(f"  {valid:%d/%m %H h} : heure illisible ({error}), laissée")
            continue
        hour = Hour(readers, calcul.variables)
        try:
            written = write_hour(ctx, layout, hour, valid, steps.get(valid), (latitude, longitude))
        finally:
            got = sum(reader.downloaded for reader, _ in readers)
            hour.close()
        downloaded += got
        for name, (count, size) in written.items():
            done[name].append(valid)
            tiles, weight = tiles + count, weight + size
        log(f"  {valid:%d/%m %H h} : {sum(c for c, _ in written.values())} tuiles, "
            f"{sum(s for _, s in written.values()) / 1024:.0f} Ko, {got / 1048576:.1f} Mo lus, "
            f"{time.time() - hour_started:.0f} s ({time.time() - started:.0f} s en tout)")
    ctx.shared.setdefault("models_stats", {})[model.key] = {"tiles": tiles, "weight": weight, "downloaded": downloaded,
                                                            "seconds": round(time.time() - started)}
    if not any(done.values()):
        return None
    sub = dataclasses.replace(ctx, model=model.dataset, source=None, latest=calcul.latest, run=calcul.run,
                              received=received)
    layers = {}
    for name in model.families:
        if done[name]:
            layers["wind" if name == "vent" else MODULES[name].LAYER] = family_entry(sub, layout, name, done[name])
    return {"name": model.name, "dataset": model.dataset, "km": model.km, "grid": model.source.kind,
            **sub.provenance(), "source": model.attribution, "zone": zone_entry(zone),
            "levels": list(model.levels), "layers": layers}


def prepare_models(ctx, models, log=print):
    """Les modèles fins, chacun pour soi : {clé: entrée d'index} de ceux qui ont pu être préparés."""
    entries = {}
    for model in models:
        try:
            entry = prepare_model(ctx, model, log)
        except Exception as error:
            log(f"Modèle {model.key} laissé ({type(error).__name__} : {error})")
            continue
        if entry:
            entries[model.key] = entry
    return entries
