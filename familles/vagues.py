"""Famille des vagues : hauteur, période et direction de l'état de la mer, tuiles w/ (couche Vagues et houle de l'app).

Source : les grilles publiques d'Open-Meteo (data_spatial, licence CC BY 4.0), modèle de vagues de Météo-France
`meteofrance_wave`, au douzième de degré, mondial, deux calculs par jour (0 h et 12 h UTC), échéances de 3 heures jusqu'à
10 jours. Voir README.md ("Les vagues") pour le choix de cette source contre `ecmwf_wam025` et `ncep_gfswave016`.

Un point de tuile tient sur trois octets, tous utiles :

  rouge : hauteur significative des vagues, au dixième de mètre (octet = hauteur x 10, de 0 à 25,5 m) ;
  vert  : période moyenne, au dixième de seconde (octet = période x 10, de 0 à 25,5 s) ;
  bleu  : direction d'où viennent les vagues (6 bits forts, par pas de 5,625 degrés) et ce que vaut le point (2 bits
          faibles : 0 pas de valeur, 1 valeur de bord ou prolongée vers la terre, 2 le large du modèle).

La direction est celle de l'API marine d'Open-Meteo (degrés dans le sens des aiguilles d'une montre depuis le nord, d'où
viennent les vagues : 270 pour des vagues d'ouest). Le fichier de Météo-France donne l'inverse, vers où elles vont, de -180 à
180 degrés : l'atelier ajoute 180 (vérifié sur 20 points et quatre directions contre l'API, voir README.md).

L'atelier moyenne et prolonge les directions comme des vecteurs (sinus et cosinus), jamais comme des angles : la moyenne de
359 et de 1 degré est 0, pas 180. Il en va de même pour l'app, qui doit transformer chaque point en vecteur avant
d'interpoler.

Comme la mer (mer.py), la terre n'a pas de valeur, la mer est prolongée de trois mailles vers la terre pour que l'app la
colorie jusqu'à la vraie côte, et il y a un niveau de plus que le vent, au douzième de degré, la maille du modèle.
"""
import concurrent.futures
import datetime as dt
import json
import os
import shutil
import threading
import time

import numpy as np
from omfiles import OmFileReader

import mer

NAME = "vagues"
LAYER = "waves"  # sa clé dans index["layers"]
FOLDER = "w"
MODEL = "meteofrance_wave"
HEIGHT = "wave_height"
PERIOD = "wave_period"
DIRECTION = "wave_direction"
HEIGHT_QUANTUM = 0.1  # m
PERIOD_QUANTUM = 0.1  # s
BUCKETS = 64  # directions : 64 secteurs de 5,625 degrés
BUCKET = 360.0 / BUCKETS
NONE, EDGE, OPEN = 0, 1, 2  # ce que vaut un point (deux bits faibles du bleu)
# Heures préparées, à partir de l'heure du calcul : toutes les 3 heures pendant 48 h, puis toutes les 6 heures jusqu'à
# 8 jours et demi. Le calcul de 0 h n'arrive chez Open-Meteo que vers 12 h et son suivant 12 heures plus tard, au passage
# d'ICON d'après : l'app garde au moins 7 jours et quart devant elle. 43 heures de 330 tuiles (toutes celles du monde), soit
# 14 190 fichiers, sous la garde de 15 000 d'un Worker de Cloudflare (publier.MARGE_FICHIERS) ; heure par heure, elle la dépasserait.
EVERY_FINE = 3
FINE_UNTIL = 48
EVERY_COARSE = 6
HORIZON = 204
WORKERS = 3  # heures en cours en même temps : téléchargement, calcul (une à la fois), écriture des PNG
DEADLINE = 20 * 60  # secondes : passé ce délai depuis le début de l'étape des vagues (après la lecture de latest.json), plus aucune heure n'est ouverte
clock = time.monotonic  # lue à l'appel : les essais la remplacent
CACHE_META = "vagues.json"
CACHE_VERSION = 1


def wanted(valid_times, run, parse_time):
    """Les heures utiles : de l'heure du calcul à [HORIZON] heures plus tard, toutes les [EVERY_FINE] heures jusqu'à
    [FINE_UNTIL], puis toutes les [EVERY_COARSE] heures. Ne dépend ni de l'heure du passage ni de rien d'autre que du
    calcul : deux passages sur le même calcul écrivent les mêmes fichiers, et un Worker déjà à jour n'est pas renvoyé."""
    out = []
    for text in valid_times:
        valid = parse_time(text)
        ahead = (valid - run).total_seconds() / 3600.0
        if ahead < 0 or ahead > HORIZON:
            continue
        if valid.hour % (EVERY_FINE if ahead <= FINE_UNTIL else EVERY_COARSE) == 0 and valid.minute == 0:
            out.append(valid)
    return sorted(out)


def heading_from(raw):
    """Direction d'où viennent les vagues (degrés, 0 au nord, vers l'est), depuis celle du fichier de Météo-France
    (vers où elles vont, de -180 à 180)."""
    return np.mod(raw + 180.0, 360.0)


def check_convention(raw):
    """Refuse un fichier dont la direction n'a plus la forme connue : celle de Météo-France va de -180 à 180, celle des autres
    modèles (et de l'API) de 0 à 360. Si Open-Meteo la changeait, ajouter 180 renverserait les vagues sans que rien le dise."""
    low = np.nanmin(raw)
    if not (low < -90.0 and np.nanmax(raw) <= 180.0 + 1e-3):
        raise ValueError(f"direction inattendue (de {low:g} à {np.nanmax(raw):g}) : la convention a-t-elle changé ?")


def vector_of(heading):
    """Sinus et cosinus d'une direction en degrés (le cap : 0 nord, 90 est), absents là où elle l'est."""
    radians = np.radians(heading)
    return np.sin(radians).astype(np.float32), np.cos(radians).astype(np.float32)


def heading_of(sine, cosine):
    """Direction en degrés [0, 360[ d'un vecteur ; 0 là où il est nul."""
    return np.mod(np.degrees(np.arctan2(sine, cosine)), 360.0)


def encode_heading(degrees):
    """Secteur de 5,625 degrés (0 à 63) d'une direction : 0 pour 0 degré (± 2,8), 16 pour l'est, 32 pour le sud, 48 pour l'ouest."""
    return (np.round(np.asarray(degrees, dtype=np.float64) / BUCKET).astype(np.int64) % BUCKETS).astype(np.uint8)


def decode_heading(sector):
    return np.asarray(sector, dtype=np.float64) * BUCKET


def encode_tenths(values, quantum=HEIGHT_QUANTUM):
    """Valeur au dixième sur un octet : 0 à 25,5."""
    return np.clip(np.round(np.nan_to_num(values) / quantum), 0, 255).astype(np.uint8)


def pack(height, period, sine, cosine, deep):
    """Les trois octets d'un point : rouge la hauteur, vert la période, bleu le secteur de la direction (6 bits forts) et ce
    que vaut le point (2 bits faibles). [deep] : la part de large autour du point, comme mer.valid_channel."""
    state = np.where(np.isnan(height), NONE, np.where(deep >= 0.5, OPEN, EDGE)).astype(np.uint8)
    sector = np.where(state == NONE, 0, encode_heading(heading_of(np.nan_to_num(sine), np.nan_to_num(cosine))))
    return [encode_tenths(height, HEIGHT_QUANTUM), encode_tenths(period, PERIOD_QUANTUM), ((sector << 2) | state).astype(np.uint8)]


def unpack(red, green, blue):
    """L'inverse de pack, pour les essais et la note de format : hauteur (m), période (s), direction (degrés), état du point."""
    state = blue & 3
    return red / 10.0, green / 10.0, decode_heading(blue >> 2), state


class Fields:
    """Les grandeurs d'une heure, prêtes à écrire : hauteur, période et direction (sinus, cosinus) sur les points ronds
    des tuiles, prolongées vers la terre, et le large du modèle."""

    def __init__(self, height, period, direction):
        check_convention(direction)
        sea = ~np.isnan(height)
        sine, cosine = vector_of(heading_from(direction))
        # Une seule forme de mer pour les quatre grandeurs : celle de la hauteur. Une période ou une direction absentes dans la
        # mer restent absentes (la moyenne des voisines les remplit), et celles que le fichier donne au-delà de la mer de la
        # hauteur (vu : la direction a un peu plus de points) sont ignorées.
        self.deep = mer.open_sea(height)
        self.height = mer.extend(mer.lattice(height))
        self.period = mer.extend(mer.lattice(np.where(sea, period, np.nan).astype(np.float32)))
        self.sine = mer.extend(mer.lattice(np.where(sea, sine, np.nan).astype(np.float32)))
        self.cosine = mer.extend(mer.lattice(np.where(sea, cosine, np.nan).astype(np.float32)))

    def channels(self, factor):
        """Les trois octets de chaque point pour une maille [factor] fois plus large que celle du modèle."""
        height = mer.coarser(self.height, factor)
        return pack(height, mer.coarser(self.period, factor), mer.coarser(self.sine, factor), mer.coarser(self.cosine, factor),
                    mer.coarser(self.deep, factor))


def read(path, name):
    reader = OmFileReader.from_path(path)
    try:
        field = np.asarray(reader.get_child_by_name(name).read_array((slice(None), slice(None))), dtype=np.float32)
    finally:
        reader.close()
    if field.shape != mer.SHAPE:
        raise ValueError(f"grille inattendue {field.shape}")
    return field


def cache_key(run):
    """La clé du cache d'Actions : le calcul de Météo-France ("2026120200"), sans rien d'autre."""
    return f"{run:%Y%m%d%H}"


def restore_cache(ctx, run, times):
    """Les tuiles et l'entrée d'index gardées pour ce calcul et ces heures, remises dans ctx.out/w/ ; None si le cache ne les a pas
    (vide, un autre calcul, d'autres heures, des tuiles qui manquent) : on prépare alors."""
    cache = ctx.waves_cache
    if not cache:
        return None
    try:
        with open(os.path.join(cache, CACHE_META), encoding="utf-8") as source:
            meta = json.load(source)
        wanted_times = [ctx.tools.format_time(valid) for valid in times]
        if meta.get("version") != CACHE_VERSION or meta.get("cle") != cache_key(run) or meta["entry"]["times"] != wanted_times:
            return None
        per_hour = sum(level["rows"] * level["cols"] for level in mer.levels())
        for valid in times:
            folder = os.path.join(cache, FOLDER, f"{valid:%Y%m%d%H}")
            if sum(len(files) for _, _, files in os.walk(folder)) != per_hour:
                return None
        shutil.copytree(os.path.join(cache, FOLDER), os.path.join(ctx.out, FOLDER), dirs_exist_ok=True)
        return meta["entry"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cache(ctx, run, entry_):
    """Garde les tuiles préparées et leur entrée d'index (un calcul entier seulement : jamais une préparation coupée). L'entrée
    est écrite en dernier : un cache à moitié copié n'est jamais lu."""
    cache = ctx.waves_cache
    if not cache:
        return
    try:
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(cache)
        shutil.copytree(os.path.join(ctx.out, FOLDER), os.path.join(cache, FOLDER))
        meta = {"version": CACHE_VERSION, "cle": cache_key(run), "entry": entry_}
        with open(os.path.join(cache, CACHE_META), "w", encoding="utf-8") as out:
            json.dump(meta, out, ensure_ascii=False)
    except OSError as error:  # un cache qui ne s'écrit pas ne retient pas la publication
        print(f"  vagues : cache non gardé ({error})", flush=True)
        shutil.rmtree(cache, ignore_errors=True)


def prepare(ctx):
    """Écrit les tuiles de chaque heure dans ctx.out/w/ et rend l'entrée d'index, ou None si rien n'a pu être préparé : le
    vent et le reste sont publiés quand même, et l'index de Cloudflare garde l'entrée en ligne (publier.py, CLOUDFLARE_SEUL).

    Deux garde-fous : le cache de ctx.waves_cache (les tuiles du calcul de Météo-France déjà préparé, avec son entrée : un
    passage d'ICON sans nouveau calcul de Météo-France ne retélécharge rien) et l'échéance DEADLINE (passée, plus aucune heure
    n'est ouverte : les familles qui suivent et la publication ne dépendent pas du serveur de Météo-France)."""
    tools = ctx.tools
    try:
        latest = tools.fetch_json(f"{tools.SOURCE}/{MODEL}/latest.json")
        received = dt.datetime.now(dt.timezone.utc)  # le moment où l'atelier a vu ce calcul chez Open-Meteo
        if not latest.get("completed", True):
            print("  vagues : calcul pas encore complet, famille laissée", flush=True)
            return None
        run = tools.parse_time(latest["reference_time"])
        times = wanted(latest["valid_times"], run, tools.parse_time)
        if ctx.limit:
            times = times[:abs(ctx.limit)]
        kept = restore_cache(ctx, run, times)
        if kept:
            print(f"  vagues : calcul du {run:%d/%m %H h} UTC repris du cache ({len(times)} heures), rien à télécharger", flush=True)
            return kept
        deadline = clock() + DEADLINE
        late = []

        def one_hour(valid):
            """Écrit les tuiles d'une heure : (heure, nombre de tuiles, poids), ou None si l'heure est laissée."""
            if clock() > deadline:
                late.append(valid)
                return None
            name = f"{valid:%Y%m%d%H}"
            local = os.path.join(ctx.work, f"{MODEL}-{run:%Y%m%d%H}-{name}.om")
            try:
                if not (ctx.keep_files and os.path.exists(local)):
                    tools.download(tools.source_url(MODEL, run, valid), local)
                with compute:  # le calcul d'une heure à la fois : mer.nan_mean coupe les avertissements de numpy pour tout le processus
                    fields = Fields(read(local, HEIGHT), read(local, PERIOD), read(local, DIRECTION))
                    channels = {round(step / mer.NATIVE): fields.channels(round(step / mer.NATIVE)) for step in mer.LEVELS}
                return (valid, *tools.write_tiles(lambda factor: channels[factor], mer.NATIVE, os.path.join(ctx.out, FOLDER, name), mer.LEVELS))
            except Exception as error:  # une heure illisible n'empêche pas les autres
                print(f"  vagues {valid:%d/%m %H h} : laissée ({error})", flush=True)
                return None
            finally:
                if not ctx.keep_files and os.path.exists(local):
                    os.remove(local)

        # Le téléchargement d'une heure et l'écriture des PNG d'une autre (zlib libère le GIL) se font en même temps que le calcul
        # d'une troisième : une heure coûte 12 s de calcul et d'écriture, le passage entier quelques minutes.
        compute = threading.Lock()
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            results = [result for result in pool.map(one_hour, times) if result]
        done = [valid for valid, _, _ in results]
        tiles = sum(count for _, count, _ in results)
        weight = sum(size for _, _, size in results)
        if late:
            print(f"  vagues : échéance de {DEADLINE / 60:.0f} minutes atteinte, {len(late)} heures sur {len(times)} pas ouvertes "
                  "(les suivantes au prochain passage) : le reste est publié sans attendre", flush=True)
        if not done:
            print("  vagues : aucune heure préparée, famille laissée", flush=True)
            return None
        print(f"  vagues : {len(done)} heures, {tiles} tuiles, {weight / 1048576:.1f} Mo", flush=True)
        result = entry(ctx, latest, run, done, received)
        if len(done) == len(times):
            save_cache(ctx, run, result)
        return result
    except Exception as error:
        print(f"  vagues : famille laissée ({error})", flush=True)
        return None


def entry(ctx, latest, run, times, received):
    tools = ctx.tools
    return {
        "path": FOLDER + "/{time}/{level}/{row}-{col}.png",
        "times": [tools.format_time(valid) for valid in times],
        "levels": mer.levels(),
        **ctx.provenance(run=run, received=received, latest=latest, model=MODEL),
        "source": "Open-Meteo (CC BY 4.0), modèle de vagues de Météo-France",
        "height": {"channel": "red", "quantum": HEIGHT_QUANTUM, "unit": "m", "grandeur": "hauteur significative des vagues"},
        "period": {"channel": "green", "quantum": PERIOD_QUANTUM, "unit": "s", "grandeur": "période moyenne des vagues"},
        "direction": {"channel": "blue", "shift": 2, "step": BUCKET, "unit": "°", "from": True,
                      "grandeur": "direction d'où viennent les vagues, 0 nord, 90 est"},
        "valid": {"channel": "blue", "mask": 3, "none": NONE, "edge": EDGE, "open_sea": OPEN},
        "moment": "instant",
    }
