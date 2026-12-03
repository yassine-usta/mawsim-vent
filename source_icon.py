"""Le fichier horaire d'ICON, partagé par les familles qui le lisent (vent, air, ciel, nuages, précipitations, soleil).

Open-Meteo publie, pour chaque heure de prévision, un fichier mondial qui contient toutes les grandeurs. Le lire une fois
par famille coûterait six fois plus ; ce module le lit donc une seule fois par heure et le prête à toutes les familles
"horaires", l'une après l'autre.

Deux formes de ce fichier :

- native (`dwd_icon_global_native`, la source depuis le 30 novembre 2026, quand le DWD a cessé de publier ICON sur grille
  régulière) : une valeur par triangle de la grille icosaédrique d'ICON. Seules les grandeurs des familles
  (NATIVE_FIELDS) sont lues, par requêtes partielles (lecture_natif.py), puis regrillées vers la grille régulière de
  0,125° (regrille.py, poids calculés une fois et gardés dans le dossier `ctx.weights`) ;
- régulière (`dwd_icon`, figée sur le calcul du 30 novembre 12 h UTC ; gardée pour comparer) : le fichier entier est
  téléchargé, lu puis effacé.

Les familles voient la même chose dans les deux cas : une grille régulière du pôle Sud au pôle Nord, depuis -180°.

Une famille horaire est un module de familles/ qui expose, en plus de NAME et LAYER (voir README.md) :

    write_hour(ctx, frame)  écrit les tuiles de cette heure ; rend (nombre de tuiles, poids en octets), ou None si
                            l'heure ne peut pas servir à cette famille (valeurs manquantes) : elle est laissée
    entry(ctx, times)       rend l'entrée d'index de la famille, d'après les heures réellement préparées
    ESSENTIAL (facultatif)  vrai si le passage doit échouer quand moins de la moitié des heures a pu être préparée

et la famille lit dans [frame] les grandeurs qu'elle veut : frame.raw("temperature_2m") rend la grille, ou None si
cette heure ne l'a pas.
"""
import concurrent.futures
import datetime as dt
import itertools
import os
import time

import numpy as np
from omfiles import OmFileReader

import lecture_natif
import regrille
from outils import full_circle

# Heures après le calcul où le modèle passe de l'heure aux trois heures, par nom de modèle de l'index (ctx.model).
HOURLY_UNTIL = {"dwd_icon": 78}
# Nom du modèle dans l'index pour chaque jeu de données d'Open-Meteo lu. L'app installée connaît "dwd_icon" (elle affiche
# "ICON") : la grille native d'ICON garde ce nom, et le jeu de données lu est noté à part (champ "source_model").
PUBLISHED = {"dwd_icon_global_native": "dwd_icon"}
# Les grandeurs que lisent les familles horaires : lues ensemble, en parallèle, dans un fichier natif. Une famille qui en
# demande une autre l'obtient quand même, lue à part et plus lentement : ajouter alors son nom ici.
NATIVE_FIELDS = (
    "wind_u_component_10m", "wind_v_component_10m", "wind_gusts_10m",  # vent
    "temperature_2m", "cloud_cover",  # air
    "pressure_msl", "precipitation",  # ciel
    "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",  # nuages
    "rain", "showers", "snowfall_water_equivalent",  # précipitations (avec "precipitation")
    "direct_radiation", "diffuse_radiation",  # soleil
)
HOURLY_HOURS = 78  # heure par heure jusque-là (tout ce qu'ICON calcule à l'heure), puis toutes les trois heures
LAST_HOUR = 180  # sept jours et demi


def published_model(dataset):
    """Le nom du modèle dans l'index pour le jeu de données [dataset] d'Open-Meteo."""
    return PUBLISHED.get(dataset, dataset)


def is_native(dataset):
    """Vrai pour un jeu de données sur la grille native d'ICON (une valeur par triangle)."""
    return dataset.endswith("_native")


def wanted_times(run, valid_times, parse_time):
    """Heure par heure sur 78 h, puis toutes les trois heures jusqu'à sept jours et demi."""
    kept = []
    for text in valid_times:
        valid = parse_time(text)
        hours = round((valid - run).total_seconds() / 3600)
        if hours < 0 or hours > LAST_HOUR:
            continue
        if hours <= HOURLY_HOURS or hours % 3 == 0:
            kept.append(valid)
    return kept


def older_times(run, last):
    """Heures qui manquent au bout du calcul (ceux de 6 h et 18 h UTC s'arrêtent à cinq jours), à prendre dans le
    calcul d'avant, qui va plus loin : rend ce calcul et ses heures, de trois en trois."""
    previous = run - dt.timedelta(hours=6)
    end = previous + dt.timedelta(hours=LAST_HOUR)
    times = []
    valid = last + dt.timedelta(hours=3)
    while valid <= end:
        times.append(valid)
        valid += dt.timedelta(hours=3)
    return previous, times


def native_step(field):
    """La maille d'une grille ICON, en degrés (du pôle Sud au pôle Nord, un point à chaque bout)."""
    return 180.0 / (field.shape[0] - 1)


class Plan:
    """Les heures à préparer : [times] = (heure, calcul d'origine) ; [previous] et [older] : le calcul d'avant et les
    heures qu'on lui prend pour compléter le bout de la semaine."""

    def __init__(self, times, previous, older):
        self.times = times
        self.previous = previous
        self.older = older

    @property
    def from_run(self):
        return len(self.times) - len(self.older)


def plan(ctx):
    """Le plan du passage, calculé une fois (les familles horaires le partagent) d'après latest.json du modèle."""
    if "icon_plan" in ctx.shared:
        return ctx.shared["icon_plan"]
    run = ctx.run
    times = [(valid, run) for valid in wanted_times(run, ctx.latest["valid_times"], ctx.tools.parse_time)]
    # Le bout de la semaine que ce calcul ne couvre pas vient du calcul précédent : six heures plus vieux,
    # ce qui ne change presque rien à six ou sept jours d'échéance.
    previous, older = older_times(run, times[-1][0]) if times else (None, [])
    if ctx.limit:
        times = times[:ctx.limit]
        older = older[:1] if ctx.limit < 0 else []
    times += [(valid, previous) for valid in older]
    ctx.shared["icon_plan"] = Plan(times, previous, older)
    return ctx.shared["icon_plan"]


class Frame:
    """Une heure du modèle, ouverte : les familles y lisent leurs grandeurs."""

    def __init__(self, reader, valid, origin, model):
        self.reader = reader
        self.valid = valid  # l'heure de la prévision
        self.origin = origin  # le calcul dont vient le fichier (le plus récent, ou le précédent pour le bout de la semaine)
        self.model = model
        self._fields = {}

    def raw(self, name):
        """La grille de la grandeur [name] (du sud au nord, en float32), ou None si ce fichier ne l'a pas."""
        if name not in self._fields:
            try:
                variable = self.reader.get_child_by_name(name)
                self._fields[name] = np.asarray(variable.read_array((slice(None), slice(None))), dtype=np.float32)
            except ValueError:
                self._fields[name] = None
        return self._fields[name]


def complete_field(frame, name):
    """La grille de [name], complétée sur un tour de longitudes ; None si l'heure ne l'a pas ou si elle a des valeurs
    manquantes (une grandeur absente n'empêche pas les autres familles de l'heure)."""
    field = frame.raw(name)
    if field is None or np.isnan(field).any():
        return None
    return full_circle(field, native_step(field))


def prepare_alone(family, ctx):
    """Le `prepare(ctx)` d'une famille horaire prise seule : télécharge les heures pour elle et rend son entrée d'index
    (None si aucune heure n'a pu être préparée). Dans un passage complet, prepare.py partage plutôt les fichiers."""
    done = run_hours(ctx, [family])[family.NAME]
    return family.entry(ctx, done) if done else None


def open_reader(path):
    return OmFileReader.from_path(path)


def weights(ctx, cells):
    """Les poids du regrillage de la grille native (gardés dans ctx.weights, ou à défaut dans ctx.work), chargés une
    fois par passage."""
    key = ("icon_weights", ctx.dataset, cells)
    if key not in ctx.shared:
        ctx.shared[key] = regrille.load_or_build(ctx.weights or ctx.work, ctx.dataset, cells, ctx.tools.download)
    return ctx.shared[key]


def open_native(ctx, url, stem):
    """Une heure native : les grandeurs des familles lues par requêtes partielles, regrillées à la demande. Les blocs
    reçus ne sont gardés (dans stem + ".blocs.npz") qu'avec --cache ; sans lui, rien n'est écrit sur le disque."""
    local = stem + ".blocs.npz" if ctx.keep_files else None
    return lecture_natif.NativeReader(url, lambda cells: weights(ctx, cells), NATIVE_FIELDS, local)


def open_hour(ctx, valid, origin):
    """Ouvre l'heure [valid] du calcul [origin] : rend (lecteur, octets reçus du réseau, fichier à effacer ou None)."""
    tools = ctx.tools
    url = tools.source_url(ctx.dataset, origin, valid)
    stem = os.path.join(ctx.work, f"{ctx.dataset}-{origin:%Y%m%d%H}-{valid:%Y%m%d%H}")
    if is_native(ctx.dataset):
        reader = open_native(ctx, url, stem)
        return reader, getattr(reader, "downloaded", 0), None
    local = stem + ".om"
    downloaded = 0
    if not (ctx.keep_files and os.path.exists(local)):
        tools.download(url, local)
        downloaded = os.path.getsize(local)
    try:
        return open_reader(local), downloaded, (None if ctx.keep_files else local)
    except Exception:
        if not ctx.keep_files and os.path.exists(local):
            os.remove(local)
        raise


# Heures en cours à la fois (voir run_hours ; même règle que source_modeles.HOURS_IN_FLIGHT).
HOURS_IN_FLIGHT = 2


def run_hours(ctx, families):
    """Prépare les heures du plan pour toutes les [families] horaires, une seule lecture du modèle par heure. Rend
    {nom de la famille: heures préparées}."""
    schedule = plan(ctx)
    started = time.time()
    print(f"Modèle {ctx.model} ({ctx.dataset}), calcul du {ctx.run:%d/%m/%Y à %H h} UTC, {len(schedule.times)} heures"
          f" à préparer (dont {len(schedule.older)} du calcul précédent).", flush=True)
    done = {family.NAME: [] for family in families}

    def one_hour(valid, origin):
        """Une heure : (familles écrites, tuiles, octets, octets lus, secondes), ou None si le calcul précédent ne l'a
        plus."""
        hour_started = time.time()
        try:
            reader, downloaded, local = open_hour(ctx, valid, origin)
        except Exception as error:
            if origin == ctx.run:
                raise
            # Le calcul précédent n'est plus en ligne pour cette heure : la semaine s'arrête plus tôt, sans échec.
            print(f"  {valid:%d/%m %H h} : introuvable dans le calcul précédent ({error}), heure laissée", flush=True)
            return None
        count = size = 0
        written = []
        try:
            try:
                frame = Frame(reader, valid, origin, ctx.model)
                for family in families:
                    result = family.write_hour(ctx, frame)
                    if result is not None:
                        written.append(family.NAME)
                        count, size = count + result[0], size + result[1]
            finally:
                reader.close()
        finally:
            if local:
                os.remove(local)
        # Une grandeur hors de NATIVE_FIELDS est lue après l'ouverture : on compte tout ce qui est arrivé.
        downloaded = max(downloaded, getattr(reader, "downloaded", 0))
        return written, count, size, downloaded, time.time() - hour_started

    # La première heure seule (elle remplit les caches : poids du regrillage, CAMS), puis HOURS_IN_FLIGHT heures à la fois :
    # pendant qu'une heure encode ses tuiles (outils.writer_pool), la suivante se télécharge et se regrille. Mêmes tuiles,
    # mêmes octets ; les résultats et le journal arrivent dans l'ordre des heures.
    times = list(schedule.times)
    first = [one_hour(*times[0])] if times else []
    with concurrent.futures.ThreadPoolExecutor(max(1, HOURS_IN_FLIGHT), thread_name_prefix="heure") as pool:
        results = itertools.chain(first, pool.map(lambda item: one_hour(*item), times[1:]))
        for (valid, origin), result in zip(times, results):
            if result is None:
                continue
            written, count, size, downloaded, seconds = result
            for name in written:
                done[name].append(valid)
            ctx.shared["tiles"] = ctx.shared.get("tiles", 0) + count
            ctx.shared["weight"] = ctx.shared.get("weight", 0) + size
            ctx.shared["downloaded"] = ctx.shared.get("downloaded", 0) + downloaded
            if count:
                print(f"  {valid:%d/%m %H h} : {count} tuiles, {size / 1024:.0f} Ko, {downloaded / 1048576:.1f} Mo lus,"
                      f" {seconds:.0f} s ({time.time() - started:.0f} s en tout)", flush=True)
    for family in families:
        if getattr(family, "ESSENTIAL", False) and len(done[family.NAME]) < max(1, schedule.from_run // 2):
            raise SystemExit("Moins de la moitié des heures a pu être préparée : rien n'est publié.")
    ctx.shared["hours"] = max([len(times) for times in done.values()] or [0])
    return done
