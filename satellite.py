"""Satellite composé : un passage de l'atelier (workflow satellite.yml), une image nouvelle de Meteosat toutes les 10 minutes.

    python satellite.py passage --dossier DOSSIER [--sans-envoi] [--attente SECONDES]
    python satellite.py essai --dossier DOSSIER --heure 2026-12-02T12:40 [--fond DOSSIER]   (local, rien n'est envoyé)

Contrat : couloirs/format-tuiles-satellite.md, tenu à côté de l'application. Le passage :
  1. relit ce que servent les deux Workers (`mawsim-satellite` : manifeste satellite.json, niveaux 0 à 2, fond de ciel clair,
     état des empreintes etat.json ; `mawsim-satellite-fin` : niveaux 3, 4 et 5 (0,08°), son etat.json) ;
  2. attend chez EUMETView l'image qui suit la dernière publiée (capacités relues toutes les 15 s, ATTENTE au plus) ;
  3. relit la légende de l'infrarouge (rien n'est publié si elle change), lit le visible, l'infrarouge et la pluie H40B,
     écarte une image rayée, calcule l'opacité (satellite_calcul.py), nourrit le fond de ciel clair, écrit les 411 tuiles ;
  4. envoie `mawsim-satellite-fin` puis `mawsim-satellite` (manifeste dans la même version que ses tuiles) par l'API
     d'envoi direct (satellite_envoi.py) : seuls les fichiers neufs partent ;
  5. s'il reste du temps, rattrape une image manquée des 6 dernières heures (jamais remplacée par une voisine) et renvoie.

Rien sur GitHub Pages ; index.json n'est jamais réécrit ici (son entrée layers.satellite est écrite par publier.py).
Variables : CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_SOUS_DOMAINE (adresses des Workers et de l'index où
se lit la température à 2 m, famille air) ; SATELLITE_INDEX (facultative) : l'adresse d'un autre index.json pour l'air.
"""
import argparse
import datetime as dt
import io
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

import numpy as np
from PIL import Image

import satellite_calcul as calc
import satellite_envoi as envoi
import satellite_lecture as lecture

WORKER_PRINCIPAL = "mawsim-satellite"
WORKER_FIN = "mawsim-satellite-fin"
WORKERS = {"principal": WORKER_PRINCIPAL, "fin": WORKER_FIN}
ORDRE_ENVOI = (WORKER_FIN, WORKER_PRINCIPAL)  # le manifeste en dernier, avec ses tuiles
MANIFESTE = "satellite.json"
ETAT = "etat.json"
DATE_COMPATIBILITE = "2026-11-01"
MARGE_FICHIERS = 15000  # garde du couloir H, sous les 20 000 fichiers d'une version de Worker (6.4)
LIMITE_OCTETS = 25 * 1024 * 1024
PAS = dt.timedelta(minutes=10)
FENETRE_FINE = dt.timedelta(hours=6)  # 36 images à 10 minutes (5)
FENETRE_HORAIRE = dt.timedelta(hours=72)  # puis les heures rondes jusqu'à 72 h
ATTENTE = 9 * 60  # secondes d'attente au plus de l'image suivante
RATTRAPAGE_AVANT = 5 * 60  # un rattrapage seulement si le passage a duré moins que cela
ABSENTE_APRES = dt.timedelta(minutes=40)  # une image manquante plus vieille que cela n'est plus relue
BANDE = 1000  # lignes par fichier du fond de ciel clair
AGENT = "mawsim-atelier (satellite)"
SOURCE = "Contient des données Meteosat modifiées, EUMETSAT {an} (CC BY 4.0) ; pluie : H SAF (EUMETSAT)"
TUILES = "s/{time}/{level}/{row}-{col}.png"
IMMUABLE = "  ! Cache-Control\n  Cache-Control: public, max-age=86400, immutable\n"
SANS_CACHE = "  ! Cache-Control\n  Cache-Control: no-store\n"
EN_TETES = {
    WORKER_PRINCIPAL: ("/s/*\n" + IMMUABLE + "/satellite.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n"
                       "/etat.json\n" + SANS_CACHE + "/fond/*\n" + SANS_CACHE),
    WORKER_FIN: "/s/*\n" + IMMUABLE + "/etat.json\n" + SANS_CACHE,
}
# Le Worker de chaque niveau.
WORKER_DU_NIVEAU = {lv["id"]: WORKERS[lv["worker"]] for lv in calc.LEVELS}


def fmt(moment):
    return moment.strftime("%Y-%m-%dT%H:%MZ")


def parse(text):
    return dt.datetime.strptime(text[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)


def time_key(moment):
    return moment.strftime("%Y%m%d%H%M")


def tile_path(moment, level, row, col):
    return "/" + TUILES.format(time=time_key(moment), level=level, row=row, col=col)


def floor10(moment):
    return moment.replace(minute=moment.minute - moment.minute % 10, second=0, microsecond=0)


# ---------------------------------------------------------------------------------------------------------------------
# Heures gardées, fichiers et manifeste

def kept(moment, newest):
    """(aux niveaux 0 et 1, aux niveaux fins) : une image des 6 dernières heures va partout, une heure ronde de 6 à 72 h
    aux niveaux 0 et 1 seulement (5)."""
    age = newest - moment
    fine = dt.timedelta(0) <= age < FENETRE_FINE
    coarse = fine or (moment.minute == 0 and dt.timedelta(0) <= age < FENETRE_HORAIRE)
    return coarse, fine


def files_by_time(state):
    """{heure: {niveau: nombre de tuiles}} d'après les chemins d'un état {"/s/AAAAMMJJHHMM/niveau/l-c.png": ...}."""
    found = {}
    for path in state:
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "s":
            moment = dt.datetime.strptime(parts[1], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
            level = int(parts[2])
            found.setdefault(moment, {}).setdefault(level, 0)
            found[moment][level] += 1
    return found


def complete_levels(counts):
    """Les niveaux complets d'une heure (toutes les tuiles de la zone présentes)."""
    return {level for level, n in counts.items() if n == len(calc.tiles_of(level))}


def prune(state, newest, keep=None):
    """Retire d'un état les tuiles des heures qui ne sont plus gardées (newest : la plus récente des images publiées).
    [keep] : {niveau: heures} gardées en plus (un Worker envoyé avant le principal garde les heures que cite encore le
    manifeste en ligne, à leur niveau : entre les deux envois, ce manifeste ne cite jamais une tuile disparue)."""
    keep = keep or {}
    out = {}
    for path, value in state.items():
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "s":
            moment = dt.datetime.strptime(parts[1], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
            coarse, fine = kept(moment, newest)
            level = int(parts[2])
            normal = fine if level in calc.LEVEL_FINE else coarse
            if not (normal or moment in keep.get(level, ())):
                continue
        out[path] = value
    return out


def manifest(states, rain_times, received, created, bases):
    """Le manifeste (2), tiré des fichiers eux-mêmes ([states] : {Worker: état}, [bases] : {Worker: adresse}) : une heure n'est
    listée à un niveau que si toutes ses tuiles y sont, et seulement si elle a au moins les niveaux 0 et 1 ; les niveaux fins
    ne listent que les heures des 6 dernières heures. "times" d'un niveau (contrat, 2) : absent quand le niveau a toutes les
    images du manifeste (niveaux 0, 0,08° et 1), vide ([]) quand il n'en a aucune (le niveau 4 la nuit), sinon la liste.
    Niveaux rangés du plus grossier au plus fin."""
    counts = {}
    for state in states.values():
        for moment, levels in files_by_time(state).items():
            counts.setdefault(moment, {}).update(levels)
    complete = {moment: complete_levels(levels) for moment, levels in counts.items()}
    times = sorted(m for m, levels in complete.items() if {0, 1} <= levels)
    newest = times[-1] if times else None
    levels_out = []
    for lv in calc.LEVELS_BY_STEP:
        listed = [m for m in times if lv["id"] in complete[m] and (lv["id"] not in calc.LEVEL_FINE or kept(m, newest)[1])]
        base = bases[WORKER_DU_NIVEAU[lv["id"]]]
        entry = {**{k: lv[k] for k in ("id", "step", "rows", "cols")}, "base": base,
                 **{k: lv[k] for k in ("row_min", "row_max", "col_min", "col_max")}}
        if listed != times or not times:
            entry["times"] = [fmt(m) for m in listed]
        levels_out.append(entry)
    year = (newest or created).year
    return {
        "version": 1, "kind": "satellite", "created": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "received": received.strftime("%Y-%m-%dT%H:%M:%SZ") if received else None,
        "platform": "Meteosat 12", "source": SOURCE.format(an=year), "path": TUILES, "time_format": "yyyyMMddHHmm",
        "cells": calc.CELLS, "north_up": True, "times": [fmt(m) for m in times],
        "rain_times": [fmt(m) for m in times if fmt(m) in set(rain_times)],
        "levels": levels_out,
        "opacity": {"channel": "red", "scale": 255, "unit": "1"},
        "brightness": {"channel": "green", "kind": "linear", "min": calc.IR_LOW, "max": calc.IR_HIGH, "nodata": 0, "unit": "°C"},
        # zone : la grille de H40B (degrés) ; hors d'elle, un bleu à 0 veut dire "pluie inconnue", pas "pas de pluie".
        "rain": {"channel": "blue", "kind": "sqrt", "max": calc.RAIN_MAX, "unit": "mm/h", "zone": dict(calc.RAIN_ZONE)},
    }


# ---------------------------------------------------------------------------------------------------------------------
# Température à 2 m (famille air de l'atelier)

def read_bytes(url, timeout=120):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def air_field(index_url, moment, read=read_bytes, level=1):
    """La température à 2 m d'ICON à l'heure [moment] (interpolée entre les deux heures de la famille air qui l'encadrent),
    en champ global nord en haut au pas du niveau [level] de l'air ; rend (champ, lat_n, lon_o, pas) ou None."""
    try:
        index = json.loads(read(index_url))
        entry = index["layers"]["air"]
        grid = index["levels"][level]  # {"id", "step", "span", "rows", "cols"}, comme le vent
        step, rows, cols = float(grid["step"]), int(grid["rows"]), int(grid["cols"])
        cells = int(index["tile"]["cells"])
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(f"  température à 2 m : index illisible ({type(error).__name__})", flush=True)
        return None
    base = entry.get("base") or index_url.rsplit("/", 1)[0] + "/"
    hours = {parse(text) for text in entry.get("times", [])}
    before = moment.replace(minute=0, second=0, microsecond=0)
    after = before + dt.timedelta(hours=1)
    if before not in hours or (moment != before and after not in hours):
        print(f"  température à 2 m : l'air n'a pas l'heure {fmt(before)}", flush=True)
        return None

    def field(hour):
        out = np.empty((rows * cells + 1, cols * cells + 1))
        for r in range(rows):
            for c in range(cols):
                url = base + entry["path"].format(time=hour.strftime("%Y%m%d%H"), level=level, row=r, col=c)
                rgb = np.array(Image.open(io.BytesIO(read(url))).convert("RGB"))
                top = (rows - 1 - r) * cells
                out[top:top + cells + 1, c * cells:c * cells + cells + 1] = calc.decode_air_temperature(rgb)
        return out

    try:
        values = field(before)
        if moment != before:
            weight = (moment - before).total_seconds() / 3600
            values = values * (1 - weight) + field(after) * weight
    except (OSError, ValueError) as error:
        print(f"  température à 2 m : tuile illisible ({type(error).__name__})", flush=True)
        return None
    return values, 90.0, -180.0, step


# ---------------------------------------------------------------------------------------------------------------------
# Fond de ciel clair : 24 nœuds par grille, en bandes PNG "LA" (visible, D codé), servis par mawsim-satellite sous fond/

GRILLES = {"g4": calc.G4, "g3": calc.G3, "g1": calc.G1}


def fond_paths(name, knot):
    grid = GRILLES[name]
    return [f"/fond/{name}/{knot:02d}/{b}.png" for b in range((grid.nlat + BANDE - 1) // BANDE)]


def load_knot(name, knot, read):
    """Un nœud (2, n, m) uint8 ; zéros (inconnu) s'il n'existe pas encore. [read](chemin) rend les octets ou None."""
    grid = GRILLES[name]
    out = np.zeros((2,) + grid.shape, dtype=np.uint8)
    for b, path in enumerate(fond_paths(name, knot)):
        data = read(path)
        if data is None:
            return np.zeros((2,) + grid.shape, dtype=np.uint8)
        la = np.array(Image.open(io.BytesIO(data)).convert("LA"))
        out[:, b * BANDE:b * BANDE + la.shape[0]] = np.moveaxis(la, -1, 0)
    return out


def knot_files(name, knot, values):
    """Les octets PNG de chaque bande d'un nœud : {chemin: octets}."""
    files = {}
    for b, path in enumerate(fond_paths(name, knot)):
        part = np.moveaxis(values[:, b * BANDE:(b + 1) * BANDE], 0, -1)
        buffer = io.BytesIO()
        Image.fromarray(np.ascontiguousarray(part), "LA").save(buffer, format="PNG", compress_level=6)
        files[path] = buffer.getvalue()
    return files


# ---------------------------------------------------------------------------------------------------------------------
# Une image

class Rayee(Exception):
    pass


def sun_over(grid, moment, step=50):
    """Vrai si le soleil passe VIS_SUN_MIN quelque part sur la grille (points pris de [step] en [step], bords compris)."""
    lats = np.append(grid.lats()[::step], grid.lat_s)
    lons = np.append(grid.lons()[::step], grid.lon_e)
    return bool(calc.sun_elevation(moment, lats, lons).max() > calc.VIS_SUN_MIN)


def read_inputs(moment, read_piece=lecture.read_piece, read_rain=lecture.read_rain, flux=lecture.FLUX, log=print):
    """Toutes les lectures d'une image dans une seule file de [flux] requêtes (les gros morceaux d'abord) : l'infrarouge et
    le visible de G3 (Europe, 0,01°) et du disque (0,02°), le visible de G4 (0,005°), la pluie de l'Europe (maille native) et
    du disque (réduite de moitié). L'infrarouge de G4 n'est pas relu : la grille G3 l'a déjà à sa maille native (0,01°), il
    en est interpolé. Rend {clé: tableau, ou None si l'image manque (visible la nuit, pluie absente)} ; l'infrarouge absent
    lève ImageAbsente."""
    from concurrent.futures import ThreadPoolExecutor

    grids = {"ir3": (lecture.INFRAROUGE, calc.G3), "vis3": (lecture.VISIBLE, calc.G3), "irD": (lecture.INFRAROUGE, calc.DISQUE_LU),
             "visD": (lecture.VISIBLE, calc.DISQUE_LU)}
    if sun_over(calc.G4, moment):
        grids["vis4"] = (lecture.VISIBLE, calc.G4)  # le niveau 4 ne se fait que de jour (contrat, 3)
    jobs = []
    for key, (layer, grid) in grids.items():
        for part in lecture.pieces(grid):
            jobs.append(((part[1] - part[0]) * (part[3] - part[2]), key, part, (lambda l=layer, g=grid, p=part: read_piece(l, g, *p, moment))))
    rain_boxes = {"pluie3": ((calc.G3.lat_s - 0.05, calc.G3.lon_o - 0.05, calc.G3.lat_n + 0.05, calc.G3.lon_e + 0.05), None),
                  "pluieD": ((-70, -70, 70, 70), 0.5)}
    for key, (box, scale) in rain_boxes.items():
        jobs.append((8e6, key, None, (lambda b=box, s=scale: read_rain(*b, moment, scale=s))))
    jobs.sort(key=lambda job: -job[0])

    def run(job):
        try:
            return job[3]()
        except lecture.ImageAbsente as error:
            return error

    with ThreadPoolExecutor(flux) as pool:
        results = list(pool.map(run, jobs))
    out = {key: np.empty(grid.shape, dtype=np.float32) for key, (_, grid) in grids.items()}
    for (_, key, part, _), value in zip(jobs, results):
        if isinstance(value, lecture.ImageAbsente):
            if key.startswith("ir"):
                raise value
            out[key] = None
            continue
        if out.get(key) is None and key in grids:
            continue  # un autre morceau de cette grille manquait
        if part is None:
            out[key] = value
        else:
            out[key][part[0]:part[1], part[2]:part[3]] = value
    if out["pluie3"] is None or out["pluieD"] is None:
        log("  pluie H40B absente : image publiée sans pluie")
        out["pluie3"] = out["pluieD"] = None
    return out


def compute_image(moment, t2m, read_knot, read=read_inputs, log=print):
    """Lit et compose une image. Rend (niveaux {id: (opacité, gris, pluie)}, pluie connue, nœuds mis à jour
    {(grille, nœud): tableau}, durées). Lève lecture.ImageAbsente, Rayee."""
    durations = {"lecture": 0.0, "calcul": 0.0}
    k0, k1, weight, nearest = calc.knots_around(moment)
    started = time.time()
    data = read(moment, log=log)
    vis3, gray3 = data["vis3"], data["ir3"]
    for name, image in (("visible", vis3), ("infrarouge", gray3)):
        if image is not None:
            rows = calc.striped_rows(image)
            if rows:
                raise Rayee(f"{name} : {len(rows)} rangée(s) plus claires que leurs voisines (première : {rows[0]})")
    vis_disc, gray_disc = data["visD"], data["irD"]
    # La zone fine (niveau 4) ne se fait qu'avec le visible (contrat, 3) ; son infrarouge vient de G3.
    vis4 = data.get("vis4")
    vis4 = vis4 if vis4 is not None and np.isfinite(vis4).any() else None
    gray4 = None
    if vis4 is not None:
        rows = (calc.G3.lat_n - calc.G4.lats()) / calc.G3.step
        cols = (calc.G4.lons() - calc.G3.lon_o) / calc.G3.step
        rr, cc = np.meshgrid(rows, cols, indexing="ij")
        gray4 = calc.bilinear(gray3, rr, cc).astype(np.float32)
    rain_ok = data["pluie3"] is not None
    europe, disc = (data["pluie3"], data["pluieD"]) if rain_ok else (None, None)
    durations["lecture"] = time.time() - started

    started = time.time()
    disc_g1 = [calc.disc_to_g1(a) for a in (vis_disc, gray_disc)]
    sources = {"g3": (vis3, gray3, europe), "g1": (disc_g1[0], disc_g1[1], disc)}
    if gray4 is not None:
        sources["g4"] = (vis4, gray4, europe)
    out, knots = {}, {}
    for name, (vis, gray, rain_src) in sources.items():
        grid = GRILLES[name]
        lats, lons = grid.lats(), grid.lons()
        elevation = calc.sun_elevation(moment, lats, lons)
        before, after = read_knot(name, k0), read_knot(name, k1)
        fond_vis, fond_d = calc.fond_at(before, after, weight)
        t2 = calc.field_on(*t2m, lats, lons)
        op, g = calc.compose(vis, gray, elevation, fond_vis, fond_d, t2)
        rain = lecture.rain_on(*rain_src, lats, lons) if rain_src is not None else np.full(grid.shape, np.nan)
        out[name] = (op, g, rain)
        current = before if nearest == k0 else after
        knots[(name, nearest)] = calc.update_knot(current, vis, elevation, calc.celsius(gray), t2)
    levels = {3: out["g3"], 1: out["g1"]}
    if "g4" in out:
        levels[4] = out["g4"]
    levels[2] = tuple(calc.average_down(a, 2) for a in out["g3"])
    levels[0] = tuple(calc.coarse_from_level1(a, 0) for a in out["g1"])
    levels[5] = tuple(calc.coarse_from_level1(a, 5) for a in out["g1"])
    durations["calcul"] = time.time() - started
    return levels, rain_ok, knots, durations


def write_tiles(moment, levels, folder):
    """Écrit les tuiles d'une image ; rend {chemin: (empreinte, taille)} et la durée."""
    started = time.time()
    files = {}
    for level_id, (op, gray, rain) in sorted(levels.items()):
        rgb_all = calc.encode(op, gray, rain)
        for row, col in calc.tiles_of(level_id):
            ys, xs = calc.tile_slice(level_id, row, col)
            rgb = np.ascontiguousarray(rgb_all[ys, xs])
            path = tile_path(moment, level_id, row, col)
            target = os.path.join(folder, *path.strip("/").split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            calc.save_tile(rgb, target)
            with open(target, "rb") as source:
                data = source.read()
            files[path] = (envoi.empreinte(data, path), len(data))
    return files, time.time() - started


# ---------------------------------------------------------------------------------------------------------------------
# Le passage

def worker_base(worker, suffix):
    return f"https://{worker}.{suffix}/"


def read_live(url, read=read_bytes):
    """Un fichier en ligne : ses octets, None si le Worker répond 404 (pas encore publié). Lève OSError si injoignable."""
    try:
        return read(url)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


class Passage:
    """L'état d'un passage : ce que servent les Workers, ce qui part. [read] : lecture d'une adresse (octets, None si 404)."""

    def __init__(self, folder, suffix, read=read_live, clock=time.time):
        self.folder, self.suffix, self.read, self.clock = folder, suffix, read, clock
        self.started = clock()
        self.base = {w: worker_base(w, suffix) for w in ORDRE_ENVOI}
        data = read(self.base[WORKER_PRINCIPAL] + MANIFESTE)
        self.manifest = json.loads(data) if data else None
        self.state = {}
        for worker in ORDRE_ENVOI:
            data = read(self.base[worker] + ETAT)
            self.state[worker] = json.loads(data) if data else {"version": 1, "fichiers": {}}
        if self.manifest is None and self.state[WORKER_PRINCIPAL]["fichiers"]:
            raise OSError("état publié sans manifeste : rien n'est fait")
        self.first = not self.state[WORKER_PRINCIPAL]["fichiers"]
        self.new = {}  # chemin -> octets des fichiers neufs (tuiles écrites sur le disque : chemin du fichier)
        self.rain_times = set(self.manifest.get("rain_times", [])) if self.manifest else set()
        self.absent = set(self.state[WORKER_PRINCIPAL].get("absentes", []))
        self.knots = {}

    def published_times(self):
        return [parse(t) for t in self.manifest.get("times", [])] if self.manifest else []

    def read_knot(self, name, knot):
        if (name, knot) not in self.knots:
            self.knots[(name, knot)] = load_knot(name, knot, lambda p: None if self.first else self.read(self.base[WORKER_PRINCIPAL] + p.lstrip("/")))
        return self.knots[(name, knot)]

    def content(self, worker):
        def get(path):
            if path in self.new:
                value = self.new[path]
                if isinstance(value, bytes):
                    return value
                with open(value, "rb") as source:
                    return source.read()
            data = self.read(self.base[worker] + path.lstrip("/"))  # un ancien fichier que Cloudflare aurait oublié
            if data is None:
                raise envoi.ErreurCloudflare(f"{worker} : {path} réclamé mais introuvable en ligne")
            return data
        return get

    def add(self, worker, files, payload):
        """Ajoute des fichiers neufs : [files] {chemin: (empreinte, taille)}, [payload] {chemin: octets ou fichier}."""
        self.state[worker]["fichiers"].update({p: list(v) for p, v in files.items()})
        self.new.update(payload)

    def bundle(self, newest, received):
        """Les deux manifestes d'envoi ({chemin: (empreinte, taille)}) et le manifeste de l'app, gardes comprises."""
        online = {}
        if self.manifest:
            for lv in self.manifest.get("levels", []):
                if isinstance(lv.get("id"), int):
                    online[lv["id"]] = {parse(t) for t in lv.get("times", self.manifest.get("times", []))}
        states = {}
        for worker in ORDRE_ENVOI:
            kept_online = None if worker == WORKER_PRINCIPAL else online
            states[worker] = prune(self.state[worker]["fichiers"], newest, keep=kept_online)
        states[WORKER_PRINCIPAL] = {p: v for p, v in states[WORKER_PRINCIPAL].items() if p not in (f"/{MANIFESTE}", f"/{ETAT}")}
        app = manifest(states, self.rain_times, received, dt.datetime.now(dt.timezone.utc), self.base)
        listed = set(app["times"])
        self.rain_times &= listed
        files = {}
        for worker in ORDRE_ENVOI:
            state = states[worker]
            extra = {}
            if worker == WORKER_PRINCIPAL:
                extra[f"/{MANIFESTE}"] = json.dumps(app, ensure_ascii=False, separators=(",", ":")).encode()
            body = {"version": 1, "fichiers": state}
            if worker == WORKER_PRINCIPAL:
                body["absentes"] = sorted(t for t in self.absent if parse(t) > newest - FENETRE_FINE)
            extra[f"/{ETAT}"] = json.dumps(body, separators=(",", ":")).encode()
            for path, data in extra.items():
                self.new[path] = data
            listing = {p: tuple(v) for p, v in state.items()}
            listing.update({p: (envoi.empreinte(d, p), len(d)) for p, d in extra.items()})
            if len(listing) > MARGE_FICHIERS:
                raise SystemExit(f"{worker} : {len(listing)} fichiers, plus que la marge de {MARGE_FICHIERS} : rien n'est envoyé")
            big = [p for p, (_, size) in listing.items() if size > LIMITE_OCTETS]
            if big:
                raise SystemExit(f"{worker} : {big[0]} dépasse 25 Mio : rien n'est envoyé")
            files[worker] = listing
            self.state[worker]["fichiers"] = state
        return files, app


def process(passage, moment, t2m_url, log=print, compute=compute_image):
    """Lit, compose et range une image dans le passage ; rend un résumé ou None si l'image est absente ou rayée."""
    t2m = air_field(t2m_url, moment) if t2m_url else None
    if t2m is None:
        log(f"{fmt(moment)} : pas de température à 2 m, image laissée pour un passage suivant")
        return None
    try:
        levels, rain_ok, knots, durations = compute(moment, t2m, passage.read_knot, log=log)
    except lecture.ImageAbsente as error:
        # Une image toute neuve peut être dans les capacités avant d'être servie partout : elle n'est notée absente (plus
        # relue) que si elle a plus de ABSENTE_APRES ; sinon un passage suivant la rattrape.
        old = dt.datetime.now(dt.timezone.utc) - moment > ABSENTE_APRES
        kind = "voisine rendue à sa place" if isinstance(error, lecture.Voisine) else "absente chez EUMETView"
        log(f"{fmt(moment)} : {kind} ({error}) ; {'notée absente' if old else 'à relire plus tard'}, pas de voisine à sa place")
        if old:
            passage.absent.add(fmt(moment))
        return None
    except (OSError, ValueError) as error:
        # Serveur injoignable ou réponse illisible après les nouveaux essais : l'image n'est pas notée absente, un passage
        # suivant la rattrape.
        log(f"{fmt(moment)} : lecture impossible ({type(error).__name__} : {str(error)[:120]}), image laissée pour plus tard")
        return None
    except Rayee as error:
        log(f"{fmt(moment)} : image rayée, sautée ({error})")
        passage.absent.add(fmt(moment))
        return None
    folder = os.path.join(passage.folder, "tuiles")
    files, writing = write_tiles(moment, levels, folder)
    for worker in ORDRE_ENVOI:
        mine = {p: v for p, v in files.items() if WORKER_DU_NIVEAU[int(p.split("/")[3])] == worker}
        passage.add(worker, mine, {p: os.path.join(folder, *p.strip("/").split("/")) for p in mine})
    for (name, knot), values in knots.items():
        passage.knots[(name, knot)] = values
        payload = knot_files(name, knot, values)
        passage.add(WORKER_PRINCIPAL, {p: (envoi.empreinte(d, p), len(d)) for p, d in payload.items()}, payload)
    if rain_ok:
        passage.rain_times.add(fmt(moment))
    size = sum(v[1] for v in files.values())
    log(f"{fmt(moment)} : {len(files)} tuiles, {size / 1048576:.1f} Mio ; lecture {durations['lecture']:.0f} s, calcul "
        f"{durations['calcul']:.0f} s, écriture {writing:.0f} s ; niveaux {sorted(levels)} ; pluie {'oui' if rain_ok else 'non'}")
    return {"tuiles": len(files), "octets": size, **durations, "ecriture": writing}


def send(passage, newest, received, api, log=print):
    """Envoie le Worker fin puis le principal (manifeste avec ses tuiles). Rend 0 si tout est en ligne."""
    files, app = passage.bundle(newest, received)
    for worker in ORDRE_ENVOI:
        started = time.time()
        result = envoi.publier_worker(api, worker, files[worker], passage.content(worker), EN_TETES[worker],
                                      DATE_COMPATIBILITE, nouveau=passage.first)
        log(f"{worker} : {len(files[worker])} fichiers décrits, {result['envoyes']} envoyés ({result['octets'] / 1048576:.1f} Mio), "
            f"{result['appels']} appels, {time.time() - started:.0f} s")
    passage.manifest = app
    passage.first = False
    log(f"Manifeste en ligne : {len(app['times'])} images, la dernière {app['times'][-1] if app['times'] else 'aucune'}")
    return 0


def index_url(suffix):
    return os.environ.get("SATELLITE_INDEX") or f"https://mawsim-index.{suffix}/index.json"


def run_pass(args, log=print):
    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        log("CLOUDFLARE_SOUS_DOMAINE absent : adresses des Workers inconnues, rien n'est fait.")
        return 1
    jeton, compte = os.environ.get("CLOUDFLARE_API_TOKEN"), os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not args.sans_envoi and not (jeton and compte):
        log("CLOUDFLARE_API_TOKEN ou CLOUDFLARE_ACCOUNT_ID absent : rien n'est fait.")
        return 1
    if os.path.isdir(args.dossier):
        shutil.rmtree(args.dossier)
    os.makedirs(args.dossier)
    try:
        passage = Passage(args.dossier, suffix)
    except (OSError, ValueError) as error:
        log(f"Workers du satellite illisibles ({type(error).__name__}) : rien n'est fait, le passage suivant réessaiera.")
        return 1
    published = passage.published_times()
    last = max(published) if published else None
    try:
        if not calc.legend_ok(lecture.legend()):
            log("La légende de l'infrarouge d'EUMETView a changé : rien n'est publié (contrat, 6.4).")
            return 1
    except (OSError, ValueError) as error:
        log(f"Légende de l'infrarouge illisible ({type(error).__name__}) : rien n'est publié.")
        return 1
    wanted = last + PAS if last else floor10(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=21))
    available = lecture.wait_for(wanted, passage.started + args.attente)
    if available is None:
        log(f"Pas d'image nouvelle après {fmt(last) if last else 'rien'} : rien à faire.")
        return 0
    received = dt.datetime.now(dt.timezone.utc)
    api = None if args.sans_envoi else envoi.Api(jeton, compte)
    t2m_url = index_url(suffix)
    done = process(passage, available, t2m_url, log)
    # Une image absente ou rayée n'est pas publiée ; l'état est renvoyé quand même pour qu'elle ne soit pas relue.
    newest_published = available if done else last
    if newest_published is None:
        return 1
    if args.sans_envoi:
        files, _ = passage.bundle(newest_published, received)
        log(f"Rien n'est envoyé (--sans-envoi) : {', '.join(f'{w} {len(f)} fichiers' for w, f in files.items())}")
        return 0
    try:
        send(passage, newest_published, received, api, log)
        # Rattrapage : une image manquée des 6 dernières heures, s'il reste du temps.
        if passage.clock() - passage.started < RATTRAPAGE_AVANT:
            listed = {parse(t) for t in passage.manifest["times"]}
            missing = [newest_published - k * PAS for k in range(1, 36)
                       if (newest_published - k * PAS) not in listed and fmt(newest_published - k * PAS) not in passage.absent]
            if missing:
                log(f"Rattrapage de {fmt(missing[0])} ({len(missing)} images manquent sur 6 h)")
                # Envoyé même si l'image manque : etat.json la note, elle ne sera pas relue.
                process(passage, missing[0], t2m_url, log)
                send(passage, newest_published, passage_received(passage), api, log)
    except envoi.RefusJeton as error:
        log(f"Cloudflare refuse le jeton ({error}) : vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    except envoi.ErreurCloudflare as error:
        log(f"Envoi en échec ({error}) : les Workers servent encore la version d'avant.")
        return 1
    return 0


def passage_received(passage):
    received = passage.manifest.get("received") if passage.manifest else None
    return parse(received) if received else None


def write_trial_manifest(folder, moment, rain_ok, suffix=None):
    """Essai local : le manifeste que publierait un passage, tiré de toutes les tuiles du dossier (une ou plusieurs images
    composées par des essais successifs), écrit dans DOSSIER/satellite.json. Les heures de la pluie sont gardées d'un essai à
    l'autre dans DOSSIER/pluie.json."""
    rain_path = os.path.join(folder, "pluie.json")
    rain = set(json.load(open(rain_path, encoding="utf-8"))) if os.path.isfile(rain_path) else set()
    rain = (rain | {fmt(moment)}) if rain_ok else (rain - {fmt(moment)})
    with open(rain_path, "w", encoding="utf-8") as out:
        json.dump(sorted(rain), out)
    states = {worker: {} for worker in ORDRE_ENVOI}
    root = os.path.join(folder, "tuiles")
    for directory, _, names in os.walk(root):
        for name in names:
            path = "/" + os.path.relpath(os.path.join(directory, name), root).replace(os.sep, "/")
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "s":
                states[WORKER_DU_NIVEAU[int(parts[2])]][path] = ["", 0]
    suffix = suffix or os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/") or "exemple.workers.dev"
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    app = manifest(states, rain, now, now, {w: worker_base(w, suffix) for w in ORDRE_ENVOI})
    with open(os.path.join(folder, MANIFESTE), "w", encoding="utf-8") as out:
        json.dump(app, out, ensure_ascii=False, indent=1)
    return app


def run_trial(args, log=print):
    """Essai local : compose une image réelle, écrit ses tuiles et le fond dans le dossier, sans rien envoyer."""
    moment = parse(args.heure)
    os.makedirs(args.dossier, exist_ok=True)
    fond_dir = args.fond or os.path.join(args.dossier, "fond")

    def read_local(path):
        target = os.path.join(fond_dir, *path.strip("/").split("/"))
        return open(target, "rb").read() if os.path.isfile(target) else None

    knots = {}

    def read_knot(name, knot):
        if (name, knot) not in knots:
            knots[(name, knot)] = load_knot(name, knot, read_local)
        return knots[(name, knot)]

    t2m_url = os.environ.get("SATELLITE_INDEX")
    t2m = air_field(t2m_url, moment) if t2m_url else None
    if t2m is None:
        log("Essai sans température à 2 m : SATELLITE_INDEX absente ou illisible.")
        return 1
    started = time.time()
    levels, rain_ok, new_knots, durations = compute_image(moment, t2m, read_knot, log=log)
    files, writing = write_tiles(moment, levels, os.path.join(args.dossier, "tuiles"))
    for (name, knot), values in new_knots.items():
        for path, data in knot_files(name, knot, values).items():
            target = os.path.join(fond_dir, *path.strip("/").split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as out:
                out.write(data)
    size = sum(v[1] for v in files.values())
    write_trial_manifest(args.dossier, moment, rain_ok)
    np.savez_compressed(os.path.join(args.dossier, f"valeurs-{time_key(moment)}.npz"),
                        **{f"n{k}_{c}": v[i].astype(np.float32) for k, v in levels.items() for i, c in enumerate(("op", "gris", "pluie"))})
    log(f"Essai {fmt(moment)} : {len(files)} tuiles, {size / 1048576:.1f} Mio ; lecture {durations['lecture']:.0f} s, calcul "
        f"{durations['calcul']:.0f} s, écriture {writing:.0f} s, en tout {time.time() - started:.0f} s ; pluie {'oui' if rain_ok else 'non'}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Satellite composé (contrat format-tuiles-satellite.md).")
    parser.add_argument("action", choices=("passage", "essai"))
    parser.add_argument("--dossier", required=True)
    parser.add_argument("--sans-envoi", action="store_true")
    parser.add_argument("--attente", type=float, default=ATTENTE)
    parser.add_argument("--heure", help="essai : l'heure nominale de l'image (UTC)")
    parser.add_argument("--fond", help="essai : dossier du fond de ciel clair (gardé d'un essai à l'autre)")
    args = parser.parse_args(argv)
    return run_pass(args) if args.action == "passage" else run_trial(args)


if __name__ == "__main__":
    sys.exit(main())
