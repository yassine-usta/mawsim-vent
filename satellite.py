"""Satellite composé : un passage de l'atelier (workflow satellite.yml), une image nouvelle de Meteosat toutes les 20 minutes
(heures nominales :00, :20 et :40, une sur deux d'EUMETView).

    python satellite.py passage --dossier DOSSIER [--jeton FICHIER] [--repartir] [--sans-envoi] [--attente SECONDES]
    python satellite.py essai --dossier DOSSIER --heure 2026-12-02T12:40 [--fond DOSSIER]   (local, rien n'est envoyé)

Contrat : couloirs/format-tuiles-satellite.md, tenu à côté de l'application. Le passage :
  1. relit ce que servent les deux Workers (`mawsim-satellite` : manifeste satellite.json, niveaux 0 à 2, fond de ciel clair,
     état des empreintes etat.json ; `mawsim-satellite-fin` : niveaux 3, 4 et 5 (0,08°), son etat.json) ;
  2. attend chez EUMETView l'image du créneau qui suit la dernière publiée (capacités de l'infrarouge et du visible, relues
     toutes les 15 s, ATTENTE au plus, 4 minutes : le minuteur lance le passage quand l'image doit être là ; sans elle, sortie
     en succès ; le visible n'est attendu que s'il est encore produit, lecture.expected_layers) ;
  3. relit la légende de l'infrarouge (rien n'est publié si elle change), lit le visible et l'infrarouge chez EUMETView et la
     pluie H40B au Data Store (satellite_eumetsat.py ; redemandée une fois après la lecture d'EUMETView si elle n'y était pas
     encore ; sans elle, l'image part sans pluie ; jeton gardé chiffré d'un passage à l'autre ; mot de passe refusé : plus de
     connexion pendant REFUS_PAUSE), écarte une image rayée, calcule
     l'opacité (satellite_calcul.py), nourrit le fond de ciel clair, écrit les 411 tuiles ;
  4. envoie `mawsim-satellite-fin` puis `mawsim-satellite` (manifeste dans la même version que ses tuiles) par l'API
     d'envoi direct (satellite_envoi.py) : seuls les fichiers neufs partent ;
  5. s'il reste le temps d'une image avant la parution de la suivante, rattrape une image manquée des 6 dernières heures
     (jamais remplacée par une voisine) et renvoie.
Rien n'est envoyé quand rien n'a changé. Une panne extérieure (EUMETView, Data Store, Cloudflare injoignable) finit en succès
avec un avertissement, et en échec seulement quand il faut agir : plus de 80 minutes sans image publiée alors qu'EUMETView a
une image d'une heure plus récente (panne ici), ou plus de 3 heures sans image quelle qu'en soit la cause (stale_exit).

Rien sur GitHub Pages ; index.json n'est jamais réécrit ici (son entrée layers.satellite est écrite par publier.py).
Variables : CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_SOUS_DOMAINE (adresses des Workers et de l'index où
se lit la température à 2 m, famille air) ; EUMETSAT_USERNAME et EUMETSAT_PASSWORD (la pluie) ; SATELLITE_INDEX
(facultative) : l'adresse d'un autre index.json pour l'air.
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
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image

import satellite_calcul as calc
import satellite_eclairs as eclairs
import satellite_envoi as envoi
import satellite_eumetsat as eumetsat
import satellite_lecture as lecture
import satellite_pluie as pluie

WORKER_PRINCIPAL = "mawsim-satellite"
WORKER_FIN = "mawsim-satellite-fin"
WORKER_ECLAIRS = "mawsim-satellite-eclairs"  # B' : tuiles e/ des éclairs, niveaux 0 et 1, 6 heures (choix du 3 décembre 2026)
WORKERS = {"principal": WORKER_PRINCIPAL, "fin": WORKER_FIN}
WORKERS_IMAGE = (WORKER_FIN, WORKER_PRINCIPAL)  # ceux des tuiles s/ (le manifeste ne peut citer une image sans eux)
# B' (éclairs, masque de nuages) : éteint par défaut (variable SATELLITE_B_PRIME du workflow, "0") tant que le contrôle du
# passage diagnostic n'a pas été jugé (session principale, 3 décembre 2026). Éteint, rien ne change : ni Worker des éclairs,
# ni masque, ni champ du manifeste. L'entrée diagnostic fait le contrôle sans rien publier de B'.
B_PRIME = os.environ.get("SATELLITE_B_PRIME", "0").strip() == "1"


def ordre_envoi():
    """L'ordre d'envoi des Workers : le fin, celui des éclairs si B' est allumé, le principal en dernier (son manifeste ne
    cite jamais une tuile que les autres n'ont pas encore)."""
    return (WORKER_FIN, WORKER_ECLAIRS, WORKER_PRINCIPAL) if B_PRIME else WORKERS_IMAGE
MANIFESTE = "satellite.json"
ETAT = "etat.json"
DATE_COMPATIBILITE = "2026-11-01"
MARGE_FICHIERS = 15000  # garde du couloir H, sous les 20 000 fichiers d'une version de Worker (6.4)
LIMITE_OCTETS = 25 * 1024 * 1024
PAS = dt.timedelta(minutes=20)  # une image sur deux d'EUMETView (:00, :20, :40), décision du 3 décembre 2026 (charge d'Actions)
FENETRE_FINE = dt.timedelta(hours=6)  # 18 images à 20 minutes (5)
FENETRE_HORAIRE = dt.timedelta(hours=72)  # puis les heures rondes jusqu'à 72 h
ATTENTE = 4 * 60  # secondes d'attente au plus : le minuteur lance le passage quand l'image doit être là (H + 20 min)
ABSENTE_APRES = dt.timedelta(minutes=40)  # une image vraiment absente plus vieille que cela n'est plus relue
ECHECS_MAX = 3  # échecs passagers (réseau, voisine, visible en retard) après lesquels une image est notée absente
PARUTION_MIN = dt.timedelta(minutes=17, seconds=30)  # parution la plus rapide relevée chez EUMETView (2 décembre 2026)
OUBLIS_MAX = 20  # fichiers oubliés par Cloudflare retirés de l'état dans un même envoi, au plus
SEUIL_FOND = 12  # images par nœud avant d'écrire layers.satellite dans l'index : 3 images par nœud et par jour à 20 minutes
# (H - 20 min, H, H + 20 min nourrissent le nœud H), quatre jours environ (deux à 10 minutes) ; seuil gardé en images, la
# qualité du fond ne dépend que du nombre d'images vues
ALERTE = dt.timedelta(minutes=80)  # sans image publiée depuis plus longtemps : avertissement, ou échec si la panne est ici
AVANCE_EUMETVIEW = dt.timedelta(minutes=60)  # EUMETView a une image d'au moins cela plus récente que la nôtre : panne ici
ALERTE_MAX = dt.timedelta(hours=3)  # sans image publiée depuis plus longtemps, échec (courriel de GitHub) quelle qu'en soit la cause
REFUS_PAUSE = dt.timedelta(hours=6)  # après un refus du compte EUMETSAT par le CAS, pas de nouvelle connexion avant
AIR_ECART_MAX = dt.timedelta(hours=3)  # température à 2 m : heure de l'air la plus proche, à 3 h au plus, en secours
BANDE = 1000  # lignes par fichier du fond de ciel clair
AGENT = "mawsim-atelier (satellite)"
SOURCE = "Contient des données Meteosat modifiées, EUMETSAT {an} (CC BY 4.0) ; pluie : H SAF (EUMETSAT)"
TUILES = "s/{time}/{level}/{row}-{col}.png"
TUILES_PLUIE = "r/{time}/{level}/{row}-{col}.png"  # tuiles d'une image dont la pluie a été rattrapée (bleu rempli)
RATTRAPAGE_PLUIE = dt.timedelta(hours=3)  # une image partie sans pluie est complétée au plus tard à cet âge (H40B a
# paru jusqu'à 82 min après l'heure nominale le 3 décembre 2026) ; ses tuiles r/ restent 6 h
DUREE_PASSAGE = dt.timedelta(minutes=15)  # temps de travail d'un passage : le minuteur lance le suivant 20 min après
DUREE_PLUIE = 90  # secondes prévues pour compléter la pluie d'une image (lecture des tuiles, calcul, écriture)
IMMUABLE = "  ! Cache-Control\n  Cache-Control: public, max-age=86400, immutable\n"
SANS_CACHE = "  ! Cache-Control\n  Cache-Control: no-store\n"
EN_TETES = {
    WORKER_PRINCIPAL: ("/s/*\n" + IMMUABLE + "/r/*\n" + IMMUABLE + "/satellite.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n"
                       "/etat.json\n" + SANS_CACHE + "/fond/*\n" + SANS_CACHE),
    WORKER_FIN: "/s/*\n" + IMMUABLE + "/r/*\n" + IMMUABLE + "/etat.json\n" + SANS_CACHE,
    WORKER_ECLAIRS: "/e/*\n" + IMMUABLE + "/etat.json\n" + SANS_CACHE,
}
# Le Worker de chaque niveau.
WORKER_DU_NIVEAU = {lv["id"]: WORKERS[lv["worker"]] for lv in calc.LEVELS}


def fmt(moment):
    return moment.strftime("%Y-%m-%dT%H:%MZ")


def parse(text):
    return dt.datetime.strptime(text[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)


def time_key(moment):
    return moment.strftime("%Y%m%d%H%M")


def tile_path(moment, level, row, col, template=TUILES):
    return "/" + template.format(time=time_key(moment), level=level, row=row, col=col)


def floor10(moment):
    return moment.replace(minute=moment.minute - moment.minute % 10, second=0, microsecond=0)


def slot(moment):
    """L'heure nominale de la cadence (PAS) à [moment] ou juste avant : :00, :20 ou :40."""
    step = int(PAS.total_seconds() // 60)
    return moment.replace(minute=moment.minute - moment.minute % step, second=0, microsecond=0)


# ---------------------------------------------------------------------------------------------------------------------
# Heures gardées, fichiers et manifeste

def kept(moment, newest):
    """(aux niveaux 0 et 1, aux niveaux fins) : une image des 6 dernières heures va partout, une heure ronde de 6 à 72 h
    aux niveaux 0 et 1 seulement (5)."""
    age = newest - moment
    fine = dt.timedelta(0) <= age < FENETRE_FINE
    coarse = fine or (moment.minute == 0 and dt.timedelta(0) <= age < FENETRE_HORAIRE)
    return coarse, fine


def files_by_time(state, prefix="s"):
    """{heure: {niveau: nombre de tuiles}} d'après les chemins d'un état {"/s/AAAAMMJJHHMM/niveau/l-c.png": ...} ([prefix] :
    "s", les tuiles de l'image ; "r", celles dont la pluie a été rattrapée)."""
    found = {}
    for path in state:
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == prefix:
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
        if len(parts) == 4 and parts[0] in ("s", "r", "e"):
            moment = dt.datetime.strptime(parts[1], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
            coarse, fine = kept(moment, newest)
            level = int(parts[2])
            # Les tuiles à pluie rattrapée (r/) ne restent que les 6 dernières heures, à tous les niveaux : au-delà, l'heure
            # ronde garde ses tuiles s/ et sa pluie redevient inconnue (le compte de fichiers reste sous la garde).
            normal = fine if (level in calc.LEVEL_FINE or parts[0] in ("r", "e")) else coarse
            cited = keep.get(level, ()) if parts[0] == "s" else keep.get((parts[0], level), ())
            if not (normal or moment in cited):
                continue
        out[path] = value
    return out


def manifest(states, rain_times, received, created, bases, mask_times=(), fond_pret=None):
    """Le manifeste (2), tiré des fichiers eux-mêmes ([states] : {Worker: état}, [bases] : {Worker: adresse}) : une heure n'est
    listée à un niveau que si toutes ses tuiles y sont, et seulement si elle a au moins les niveaux 0 et 1 ; les niveaux fins
    ne listent que les heures des 6 dernières heures. "times" d'un niveau (contrat, 2) : absent quand le niveau a toutes les
    images du manifeste (niveaux 0, 0,08° et 1), vide ([]) quand il n'en a aucune (le niveau 4 la nuit), sinon la liste.
    Niveaux rangés du plus grossier au plus fin. [fond_pret] (contrat, 2, depuis le 6 décembre 2026) : vrai quand le fond de
    ciel clair est assez nourri pour l'opacité de la couche Satellite ; écrit tel quel quand il est donné. L'entrée de l'index
    ne l'attend plus : la pluie, les éclairs et l'infrarouge se lisent avant, l'app garde les images d'EUMETView pour la seule
    couche Satellite tant qu'il est faux."""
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
    # Pluie rattrapée (contrat, 5) : une heure dont les tuiles r/ sont complètes à chaque niveau où elle est listée.
    filled_counts = {}
    for state in states.values():
        for moment, levels in files_by_time(state, "r").items():
            filled_counts.setdefault(moment, {}).update(levels)
    listed_at = {m: {lv["id"] for lv in calc.LEVELS_BY_STEP if lv["id"] in complete[m]
                     and (lv["id"] not in calc.LEVEL_FINE or kept(m, newest)[1])} for m in times}
    filled = [m for m in times if m in filled_counts and fmt(m) not in set(rain_times)
              and listed_at[m] <= complete_levels(filled_counts[m]) and kept(m, newest)[1]]
    # Éclairs (contrat, 7) : une heure des 6 dernières heures dont les tuiles e/ sont complètes aux niveaux 0 et 1.
    e_counts = {}
    for state in states.values():
        for moment, levels in files_by_time(state, "e").items():
            e_counts.setdefault(moment, {}).update(levels)
    lightning = [m for m in times if m in e_counts and set(eclairs.NIVEAUX_ECLAIRS) <= complete_levels(e_counts[m])
                 and kept(m, newest)[1]]
    year = (newest or created).year
    return {
        "version": 1, "kind": "satellite", "created": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "received": received.strftime("%Y-%m-%dT%H:%M:%SZ") if received else None,
        "platform": "Meteosat 12", "source": SOURCE.format(an=year), "path": TUILES, "time_format": "yyyyMMddHHmm",
        "cells": calc.CELLS, "north_up": True, "times": [fmt(m) for m in times],
        "rain_times": [fmt(m) for m in times if fmt(m) in set(rain_times)],
        "rain_fill": {"path": TUILES_PLUIE, "times": [fmt(m) for m in filled]},
        **({"lightning": {"base": bases[WORKER_ECLAIRS], "path": eclairs.TUILES_ECLAIRS,
                          "levels": list(eclairs.NIVEAUX_ECLAIRS), "times": [fmt(m) for m in lightning],
                          "flashes": {"channel": "red", "kind": "sqrt", "max": eclairs.ECLAIRS_MAX,
                                      "unit": "éclairs en 20 min"}},
            "cloud_mask_times": [fmt(m) for m in times if fmt(m) in set(mask_times)]}
           if WORKER_ECLAIRS in bases else {}),
        "levels": levels_out,
        "opacity": {"channel": "red", "scale": 255, "unit": "1"},
        "brightness": {"channel": "green", "kind": "linear", "min": calc.IR_LOW, "max": calc.IR_HIGH, "nodata": 0, "unit": "°C"},
        # zone : la grille de H40B (degrés) ; hors d'elle, un bleu à 0 veut dire "pluie inconnue", pas "pas de pluie".
        "rain": {"channel": "blue", "kind": "sqrt", "max": calc.RAIN_MAX, "unit": "mm/h", "zone": dict(calc.RAIN_ZONE)},
        **({"fond_pret": bool(fond_pret)} if fond_pret is not None else {}),
    }


# ---------------------------------------------------------------------------------------------------------------------
# Température à 2 m (famille air de l'atelier)

def read_bytes(url, timeout=120):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def air_field(index_url, moment, read=read_bytes, level=1):
    """La température à 2 m d'ICON à l'heure [moment] (interpolée entre les deux heures de la famille air qui l'encadrent ;
    en secours, l'heure de l'air la plus proche, à AIR_ECART_MAX au plus), en champ global nord en haut au pas du niveau
    [level] de l'air ; rend (champ, lat_n, lon_o, pas) ou None."""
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
    alone = None
    if before not in hours or (moment != before and after not in hours):
        near = min(hours, key=lambda h: abs(h - moment), default=None)
        if near is None or abs(near - moment) > AIR_ECART_MAX:
            print(f"  température à 2 m : l'air n'a pas d'heure à moins de 3 h de {fmt(moment)}", flush=True)
            return None
        print(f"  température à 2 m : l'air n'encadre pas {fmt(moment)}, heure la plus proche prise ({fmt(near)})", flush=True)
        alone = near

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
        if alone is not None:
            return field(alone), 90.0, -180.0, step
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

GRILLES = {"g4": calc.G4, "g3": calc.G3, "g1": calc.G1E}  # g1 : le disque jusqu'à 81°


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


SI_PRESENT = "si_present"  # read_inputs : une image plus récente du visible existe, une voisine veut dire "cycle sauté"


def visible_state(moment, produced, last_visible):
    """Ce que read_inputs fait du visible pour cette heure : SI_PRESENT si le visible a déjà une image aussi récente (elle
    existe, ou ce cycle a été sauté), sinon True s'il est encore produit (elle peut encore paraître), False sinon (la nuit)."""
    if last_visible is not None and last_visible >= moment:
        return SI_PRESENT
    return bool(produced)


class VisibleEnRetard(Exception):
    """De jour, le serveur a rendu la voisine du visible : l'image visible n'est pas encore parue (elle paraît parfois
    après l'infrarouge, parfois avant). L'image est laissée pour un passage suivant."""


def sun_over(grid, moment, step=50):
    """Vrai si le soleil passe VIS_SUN_MIN quelque part sur la grille (points pris de [step] en [step], bords compris)."""
    lats = np.append(grid.lats()[::step], grid.lat_s)
    lons = np.append(grid.lons()[::step], grid.lon_e)
    return bool(calc.sun_elevation(moment, lats, lons).max() > calc.VIS_SUN_MIN)


def read_inputs(moment, visible=True, read_piece=lecture.read_piece, flux=lecture.FLUX, log=print):
    """Toutes les lectures d'EUMETView d'une image dans une seule file de [flux] requêtes (les gros morceaux d'abord) :
    l'infrarouge et le visible de G3 (Europe, 0,01°) et du disque (0,04°, jusqu'à 81°), le visible de G4 (0,005°) quand le
    soleil passe sur la zone fine. [visible] : True, le visible est encore produit et cette heure peut encore paraître (une
    voisine lève VisibleEnRetard) ; SI_PRESENT, une image plus récente du visible existe déjà (une voisine veut dire "cycle
    sauté" : pas de visible) ; False, il n'est plus produit (la nuit) et n'est pas lu du tout. L'infrarouge de G4 n'est pas
    relu : G3 l'a à sa maille native (0,01°), il en est interpolé. Chaque grille perd le premier point au bord d'une zone sans
    donnée (bord du disque, calc.erode_edge). Rend {clé: tableau, ou None si le visible manque}. L'infrarouge absent ou voisin
    lève ImageAbsente ou Voisine ; une erreur du réseau après les nouveaux essais lève lecture.Passagere."""
    from concurrent.futures import ThreadPoolExecutor

    grids = {"ir3": (lecture.INFRAROUGE, calc.G3), "irD": (lecture.INFRAROUGE, calc.DISQUE_LU)}
    if visible:
        grids["vis3"] = (lecture.VISIBLE, calc.G3)
        grids["visD"] = (lecture.VISIBLE, calc.DISQUE_LU)
        if sun_over(calc.G4, moment):
            grids["vis4"] = (lecture.VISIBLE, calc.G4)  # le niveau 4 ne se fait que de jour (contrat, 3)
    jobs = []
    for key, (layer, grid) in grids.items():
        for part in lecture.pieces(grid):
            jobs.append(((part[1] - part[0]) * (part[3] - part[2]), key, part, (lambda l=layer, g=grid, p=part: read_piece(l, g, *p, moment))))
    jobs.sort(key=lambda job: -job[0])

    def run(job):
        try:
            return job[3]()
        except (lecture.ImageAbsente, lecture.Passagere) as error:
            return error

    with ThreadPoolExecutor(flux) as pool:
        results = list(pool.map(run, jobs))
    out = {key: np.empty(grid.shape, dtype=np.float32) for key, (_, grid) in grids.items()}
    for (_, key, part, _), value in zip(jobs, results):
        if isinstance(value, lecture.Passagere):
            raise value
        if isinstance(value, lecture.ImageAbsente):
            if key.startswith("ir"):
                raise value
            if isinstance(value, lecture.Voisine) and visible is True:
                raise VisibleEnRetard(f"visible de {moment:%H:%M} : {value}")
            out[key] = None
            continue
        if out.get(key) is None:
            continue  # un autre morceau de cette grille manquait
        out[key][part[0]:part[1], part[2]:part[3]] = value
    out = {key: calc.erode_edge(value) for key, value in out.items()}
    for key in ("vis3", "visD"):
        out.setdefault(key, None)
    return out


def compute_image(moment, t2m, read_knot, rain=None, visible=True, read=read_inputs, log=print, mask=None,
                  mask_check=None):
    """Lit et compose une image. [rain] : la pluie H40B (satellite_pluie.Pluie), None, ou une fonction sans argument qui la
    rend, appelée après la lecture d'EUMETView (seconde demande au Data Store, 2 à 4 minutes après la première). [visible] :
    le visible est encore produit (read_inputs). Rend (niveaux {id: (opacité, gris, pluie)}, pluie connue, nœuds mis à jour
    {(grille, nœud): tableau}, durées). Lève lecture.ImageAbsente, Rayee, VisibleEnRetard, lecture.Passagere."""
    durations = {"lecture": 0.0, "calcul": 0.0}
    k0, k1, weight, nearest = calc.knots_around(moment)
    started = time.time()
    data = read(moment, visible=visible, log=log)
    if callable(rain):
        rain = rain()
    if callable(mask):
        mask = mask()  # masque de nuages (B'), lu après EUMETView comme la pluie
    # Garde de l'image rayée, sur toutes les grilles lues, dans le sens qui ferait des nuages (6.4).
    for key, sens, name in (("vis3", 1, "visible"), ("visD", 1, "visible du disque"), ("vis4", 1, "visible fin"),
                            ("ir3", -1, "infrarouge"), ("irD", -1, "infrarouge du disque")):
        image = data.get(key)
        if image is not None:
            rows = calc.striped_rows(image, sens=sens)
            if rows:
                raise Rayee(f"{name} : {len(rows)} rangée(s) {'plus claires' if sens > 0 else 'plus froides'} que leurs voisines "
                            f"(première : {rows[0]})")
    vis3, gray3 = data["vis3"], data["ir3"]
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
    durations["lecture"] = time.time() - started

    started = time.time()
    disc_g1 = [calc.disc_to_g1(a) for a in (vis_disc, gray_disc)]
    sources = {"g3": (vis3, gray3), "g1": (disc_g1[0], disc_g1[1])}
    if gray4 is not None:
        sources["g4"] = (vis4, gray4)
    out, knots = {}, {}
    for name, (vis, gray) in sources.items():
        grid = GRILLES[name]
        lats, lons = grid.lats(), grid.lons()
        elevation = calc.sun_elevation(moment, lats, lons)
        before, after = read_knot(name, k0), read_knot(name, k1)
        fond_vis, fond_d = calc.fond_at(before, after, weight)
        t2 = calc.field_on(*t2m, lats, lons)
        op, g = calc.compose(vis, gray, elevation, fond_vis, fond_d, t2)
        if mask is not None:
            masked = eclairs.apply_mask(op, eclairs.mask_on(mask, lats, lons))
            if mask_check is not None:
                record_mask_check(mask_check, name, grid, op, masked)
                if name == "g1":  # le disque entier : orientation du masque contrôlée sur l'image
                    mask_check["orientation"] = eclairs.orientation_agreement(mask, op, lats, lons)
            if mask_check is None or mask_check.get("appliquer"):
                op = masked
        values = rain_on(rain, lats, lons) if rain is not None else np.full(grid.shape, np.nan, dtype=np.float32)
        out[name] = (op, g, values)
        current = before if nearest == k0 else after
        knots[(name, nearest)] = calc.update_knot(current, vis, elevation, calc.celsius(gray), t2)
    levels = derive_levels(out)
    if mask_check is not None and callable(mask_check.get("eclairs")):
        # Passage diagnostic : orientation des éclairs de cette heure contrôlée sur les sommets froids de l'image.
        try:
            counts = mask_check["eclairs"](moment)
        except Exception as error:  # noqa: BLE001 (le contrôle n'arrête jamais une image)
            log(f"  contrôle des éclairs : erreur ({type(error).__name__})")
            counts = None
        if counts:
            mask_check["orientation_eclairs"] = eclairs.lightning_orientation(counts, calc.celsius(levels[1][1]))
    durations["calcul"] = time.time() - started
    return levels, rain is not None, knots, durations


def derive_levels(out):
    """Les niveaux publiés depuis les grilles de calcul {grille: (tableaux...)} : 3 et 4 tels quels, 2 depuis le 3, 1, 0 et
    0,08° depuis le disque. Chaque tableau du tuple suit le même chemin."""
    levels = {3: out["g3"], 1: tuple(calc.level1_from_g1e(a) for a in out["g1"])}
    if "g4" in out:
        levels[4] = out["g4"]
    levels[2] = tuple(calc.average_down(a, 2) for a in out["g3"])
    levels[0] = tuple(calc.coarse_from_level1(a, 0, calc.G1E) for a in out["g1"])
    levels[5] = tuple(calc.coarse_from_level1(a, 5, calc.G1E) for a in out["g1"])
    return levels


def rain_levels_of(rain, fine):
    """La pluie (mm/h, NaN inconnue) de chaque niveau publié, calculée comme dans compute_image ; [fine] : aussi le niveau 4."""
    names = ("g3", "g1", "g4") if fine else ("g3", "g1")
    out = {name: (rain_on(rain, GRILLES[name].lats(), GRILLES[name].lons()),) for name in names}
    return {level: values[0] for level, values in derive_levels(out).items()}


def rain_on(rain, lats, lons, rows_per_block=500):
    """La pluie aux points lats x lons, par blocs de lignes (la projection géostationnaire d'une grille entière prendrait
    plusieurs Go) ; NaN hors de la zone de la pluie du contrat (rain.zone)."""
    lats = np.asarray(lats, dtype=float)
    lons = np.asarray(lons, dtype=float)
    out = np.full((len(lats), len(lons)), np.nan, dtype=np.float32)
    zone = calc.RAIN_ZONE
    col_ok = (lons >= zone["west"]) & (lons <= zone["east"])
    for start in range(0, len(lats), rows_per_block):
        block = lats[start:start + rows_per_block]
        values = rain.on(block, lons).astype(np.float32)
        values[:, ~col_ok] = np.nan
        values[(block < zone["south"]) | (block > zone["north"]), :] = np.nan
        out[start:start + len(block)] = values
    return out


ZONES_CONTROLE = {"g1": "disque", "g3": "Europe", "g4": "zone fine"}
MEDITERRANEE = (46.0, 30.0, -6.0, 36.0)  # nord, sud, ouest, est : la planche du contrôle du masque sur l'Europe


def record_mask_check(check, name, grid, op, masked):
    """Le contrôle du masque sur une grille (passage diagnostic) : part des points dont l'opacité baisse, baisse moyenne,
    opacité moyenne sans masque ; et, pour la planche, la Méditerranée (G3) et la zone fine (G4) avec et sans masque."""
    both = np.isfinite(op) & np.isfinite(masked)
    down = both & (masked < op - 1e-6)
    check.setdefault("zones", {})[ZONES_CONTROLE.get(name, name)] = {
        "points": int(both.sum()), "baisse": float(down.sum() / max(int(both.sum()), 1)),
        "baisse_moyenne": float((op - masked)[down].mean()) if down.any() else 0.0,
        "opacite_moyenne": float(op[both].mean()) if both.any() else float("nan")}
    if name == "g3":
        north, south, west, east = MEDITERRANEE
        r0, r1 = int(round((grid.lat_n - north) / grid.step)), int(round((grid.lat_n - south) / grid.step))
        c0, c1 = int(round((west - grid.lon_o) / grid.step)), int(round((east - grid.lon_o) / grid.step))
        check.setdefault("planches", {})["mediterranee"] = (op[r0:r1, c0:c1].astype(np.float16),
                                                            masked[r0:r1, c0:c1].astype(np.float16))
    elif name == "g4":
        check.setdefault("planches", {})["zone-fine"] = (op.astype(np.float16), masked.astype(np.float16))


def _font(size=16):
    from PIL import ImageFont
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def write_mask_boards(check, folder, moment, log=print, width=900):
    """Les planches du contrôle du masque (artefact du passage diagnostic) : sans masque, avec masque, et la baisse
    d'opacité (rouge plein à 0,5), côte à côte ; rend les chemins écrits."""
    from PIL import ImageDraw
    written = []
    os.makedirs(folder, exist_ok=True)
    for tag, (op, masked) in sorted(check.get("planches", {}).items()):
        op, masked = op.astype(np.float32), masked.astype(np.float32)
        gray = [np.where(np.isfinite(a), np.clip(a, 0, 1) * 255, 30).astype(np.uint8) for a in (op, masked)]
        drop = np.clip(np.nan_to_num(op - masked) / 0.5, 0, 1)
        rgb = np.zeros(op.shape + (3,), np.uint8)
        rgb[..., 0] = (drop * 255).astype(np.uint8)
        panels = [("sans masque", Image.fromarray(gray[0], "L").convert("RGB")),
                  ("avec masque", Image.fromarray(gray[1], "L").convert("RGB")),
                  ("baisse d'opacité (rouge plein à 0,5)", Image.fromarray(rgb, "RGB"))]
        h, w = op.shape
        scale = min(1.0, width / w)
        w2, h2 = max(1, int(w * scale)), max(1, int(h * scale))
        sheet = Image.new("RGB", (3 * w2 + 40, h2 + 70), (245, 245, 245))
        draw = ImageDraw.Draw(sheet)
        draw.text((10, 8), f"Masque de nuages CLM, {tag}, image {moment:%Y-%m-%d %H:%M} UTC (opacité 0 noir, 1 blanc)",
                  fill=(0, 0, 0), font=_font())
        for i, (label, img) in enumerate(panels):
            x = 10 + i * (w2 + 10)
            draw.text((x, 34), label, fill=(0, 0, 0), font=_font(14))
            sheet.paste(img.resize((w2, h2)), (x, 56))
        path = os.path.join(folder, f"masque-{tag}-{time_key(moment)}.png")
        sheet.save(path)
        written.append(path)
        log(f"  contrôle du masque : planche {os.path.basename(path)}")
    return written


def log_mask_check(check, log=print):
    if check.get("orientation_eclairs"):
        log("  contrôle des éclairs, orientation (part des points d'éclairs sous -30 °C, niveau 1) : "
            + ", ".join(f"{k} {v:.1%}" for k, v in check["orientation_eclairs"].items()))
    if check.get("orientation"):
        log("  contrôle du masque, orientation (accord nuage du masque et opacité > 0,3, disque) : "
            + ", ".join(f"{k} {v:.1%}" for k, v in check["orientation"].items()))
    for zone, z in check.get("zones", {}).items():
        log(f"  contrôle du masque, {zone} : opacité en baisse sur {z['baisse']:.1%} de {z['points']} points, baisse moyenne "
            f"{z['baisse_moyenne']:.3f} (opacité moyenne sans masque {z['opacite_moyenne']:.3f})")


def write_lightning_tile(levels, folder, moment, log=print):
    """Le contrôle des éclairs (artefact du passage diagnostic) : la tuile e/ du niveau 1 qui a le plus d'éclairs, codée puis
    décodée comme le ferait l'app (rouge en racine jusqu'à ECLAIRS_MAX), sur un fond gris uni ; rend le chemin écrit."""
    from PIL import ImageDraw
    os.makedirs(folder, exist_ok=True)
    counts = levels[1]
    best, best_max = calc.tiles_of(1)[0], -1.0
    for row, col in calc.tiles_of(1):
        ys, xs = calc.tile_slice(1, row, col)
        top = float(counts[ys, xs].max())
        if top > best_max:
            best, best_max = (row, col), top
    ys, xs = calc.tile_slice(1, *best)
    red = eclairs.red_of(counts[ys, xs])
    decoded = (red.astype(np.float32) / 255) ** 2 * eclairs.ECLAIRS_MAX
    shown = np.full(red.shape + (3,), 60, np.uint8)
    lit = decoded > 0
    level = np.clip(np.sqrt(decoded / max(float(decoded.max()), 1.0)), 0, 1)
    shown[lit] = np.stack([255 * np.ones(lit.sum()), 200 * level[lit] + 55, 40 * np.ones(lit.sum())], -1).astype(np.uint8)
    img = Image.fromarray(shown, "RGB").resize((752, 752), Image.NEAREST)
    sheet = Image.new("RGB", (772, 812), (245, 245, 245))
    draw = ImageDraw.Draw(sheet)
    grid = calc.level_grid(1)
    north = grid.lat_n - ys.start * grid.step
    west = grid.lon_o + xs.start * grid.step
    draw.text((10, 8), f"Éclairs en 20 min, image {moment:%Y-%m-%d %H:%M} UTC, tuile 1/{best[0]}-{best[1]} "
              f"(nord {north:.1f}°, ouest {west:.1f}°)", fill=(0, 0, 0), font=_font(14))
    draw.text((10, 30), f"{int(lit.sum())} points avec des éclairs, au plus {float(decoded.max()):.0f} (après codage)",
              fill=(0, 0, 0), font=_font(14))
    sheet.paste(img, (10, 52))
    path = os.path.join(folder, f"eclairs-{time_key(moment)}.png")
    sheet.save(path)
    log(f"  contrôle des éclairs : {os.path.basename(path)}, tuile 1/{best[0]}-{best[1]}, {int(lit.sum())} points")
    return path


def add_lightning(passage, moment, reader, log=print):
    """Les tuiles e/ des éclairs de l'image [moment] (niveaux 0 et 1) au Worker des éclairs ; rend leur nombre, 0 si les
    fichiers de LI AFA ne sont pas encore au Data Store (rattrapés aux passages suivants, fill_lightning)."""
    try:
        levels = reader(moment)
    except Exception as error:  # noqa: BLE001 (les éclairs n'arrêtent jamais une image)
        log(f"  éclairs : erreur imprévue ({type(error).__name__})")
        return 0
    if not levels:
        return 0
    folder = os.path.join(passage.folder, "eclairs")
    files, payload = {}, {}
    for level, counts in sorted(levels.items()):
        red_all = eclairs.red_of(counts)
        for row, col in calc.tiles_of(level):
            ys, xs = calc.tile_slice(level, row, col)
            rgb = np.zeros(red_all[ys, xs].shape + (3,), dtype=np.uint8)
            rgb[..., 0] = red_all[ys, xs]
            path = tile_path(moment, level, row, col, eclairs.TUILES_ECLAIRS)
            target = os.path.join(folder, *path.strip("/").split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            calc.save_tile(rgb, target)
            with open(target, "rb") as source:
                data = source.read()
            files[path] = (envoi.empreinte(data, path), len(data))
            payload[path] = target
    passage.add(WORKER_ECLAIRS, files, payload)
    flashes = int(sum(float(v.max()) > 0 for v in levels.values()))
    log(f"  éclairs : {len(files)} tuiles e/ ({'des éclairs' if flashes else 'aucun éclair'} sur le disque)")
    return len(files)


def fill_lightning(passage, reader, now, log=print, budget=None, most=3):
    """Les éclairs des images publiées sans eux depuis moins de RATTRAPAGE_PLUIE (fichiers de LI AFA en retard au Data
    Store), la plus récente d'abord, [most] au plus. Rend le nombre d'images complétées."""
    if reader is None or not passage.manifest or WORKER_ECLAIRS not in passage.state:
        return 0
    have = set((passage.manifest.get("lightning") or {}).get("times", []))
    have |= {fmt(m) for m in files_by_time(passage.state[WORKER_ECLAIRS]["fichiers"], "e")}
    done = 0
    for moment in [m for m in sorted(passage.published_times(), reverse=True)
                   if dt.timedelta(0) <= now - m <= RATTRAPAGE_PLUIE and fmt(m) not in have][:most]:
        if budget is not None and budget() < 60:
            break
        if add_lightning(passage, moment, reader, log):
            done += 1
            log(f"Éclairs de {fmt(moment)} rattrapés")
    return done


def blue_of(rain):
    """Le bleu d'une tuile (contrat, 4) : racine jusqu'à RAIN_MAX ; pluie inconnue (NaN) à 0."""
    return np.round(255 * np.sqrt(np.clip(np.nan_to_num(rain), 0, calc.RAIN_MAX) / calc.RAIN_MAX)).astype(np.uint8)


def fill_one(passage, moment, rain, log=print, rain_levels=None, flux=8):
    """Complète la pluie d'une image publiée sans elle : chaque tuile s/ de l'heure, relue chez son Worker, part sous r/ avec
    le même rouge et le même vert, le bleu calculé depuis [rain] (H40B) ; rien n'est relu chez EUMETView. Rend le nombre de
    tuiles. Lève OSError si une tuile ne se relit pas (l'image reste sans pluie)."""
    key = time_key(moment)
    tiles = {worker: sorted(p for p in passage.state[worker]["fichiers"] if p.startswith(f"/s/{key}/"))
             for worker in passage.workers}
    present = {int(p.split("/")[3]) for paths in tiles.values() for p in paths}
    values = (rain_levels or rain_levels_of)(rain, 4 in present)
    folder = os.path.join(passage.folder, "pluie")
    jobs = [(worker, path) for worker in passage.workers for path in tiles[worker]]

    def one(job):
        worker, path = job
        data = passage.read(passage.base[worker] + path.lstrip("/"))
        if data is None:
            raise OSError(f"{worker} : {path} ne se relit pas")
        rgb = np.array(Image.open(io.BytesIO(data)).convert("RGB"))
        _, _, level, name = path.strip("/").split("/")
        row, col = (int(v) for v in name[:-4].split("-"))
        ys, xs = calc.tile_slice(int(level), row, col)
        blue = blue_of(values[int(level)][ys, xs])
        blue[rgb[..., 1] == 0] = 0  # sans donnée : les trois canaux à 0
        rgb[..., 2] = blue
        target_path = tile_path(moment, int(level), row, col, TUILES_PLUIE)
        target = os.path.join(folder, *target_path.strip("/").split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        calc.save_tile(rgb, target)
        with open(target, "rb") as source:
            written = source.read()
        return worker, target_path, (envoi.empreinte(written, target_path), len(written)), target

    with ThreadPoolExecutor(flux) as pool:
        results = list(pool.map(one, jobs))  # nos propres Workers : plusieurs à la fois
    for worker in passage.workers:
        mine = [r for r in results if r[0] == worker]
        passage.add(worker, {p: v for _, p, v, _ in mine}, {p: target for _, p, _, target in mine})
    return len(results)


def fill_rain(passage, read_rain, now, log=print, budget=None, rain_levels=None, most=3):
    """Rattrapage de la pluie (contrat, 5) : les images publiées sans pluie depuis moins de RATTRAPAGE_PLUIE, la plus
    récente d'abord, [most] au plus, tant que [budget]() (secondes qui restent) laisse DUREE_PLUIE avec une marge. Une pluie
    encore absente au Data Store laisse l'image pour le passage suivant. Rend le nombre d'images complétées."""
    if read_rain is None or not passage.manifest:
        return 0
    already = set((passage.manifest.get("rain_fill") or {}).get("times", [])) | passage.rain_filled
    candidates = [m for m in sorted(passage.published_times(), reverse=True)
                  if dt.timedelta(0) <= now - m <= RATTRAPAGE_PLUIE and fmt(m) not in passage.rain_times and fmt(m) not in already]
    done = 0
    for moment in candidates[:most]:
        if budget is not None and budget() < DUREE_PLUIE + 60:
            log(f"Pluie de {fmt(moment)} pas rattrapée : plus le temps dans ce passage")
            break
        started = time.time()
        rain = read_rain(moment)
        if rain is None:
            log(f"Pluie de {fmt(moment)} pas encore au Data Store : rattrapée au passage suivant")
            continue
        try:
            count = fill_one(passage, moment, rain, log, rain_levels)
        except (OSError, ValueError) as error:
            log(f"Pluie de {fmt(moment)} pas rattrapée ({type(error).__name__}) : l'image reste sans pluie")
            continue
        passage.rain_filled.add(fmt(moment))
        done += 1
        log(f"Pluie de {fmt(moment)} rattrapée : {count} tuiles r/ en {time.time() - started:.0f} s")
    return done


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


def read_live(url, read=None):
    """Un fichier en ligne : ses octets, None si le Worker répond 404 (pas encore publié). Lève OSError si injoignable."""
    try:
        return (read or read_bytes)(url)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


class EtatManquant(Exception):
    """Un Worker sert le manifeste (ou des heures à ses niveaux) mais pas son etat.json : rien n'est fait. Repartir de zéro
    demande l'entrée "repartir" de satellite.yml (--repartir)."""


def owner(path):
    """Le Worker d'un chemin de l'état : une tuile, celui de son niveau ; le fond, le principal ; autre chose, None."""
    parts = path.strip("/").split("/")
    if len(parts) == 4 and parts[0] == "e":
        return WORKER_ECLAIRS
    if len(parts) == 4 and parts[0] in ("s", "r"):
        try:
            return WORKER_DU_NIVEAU.get(int(parts[2]))
        except ValueError:
            return None
    if parts[0] == "fond":
        return WORKER_PRINCIPAL
    return None


def own_paths(worker, files):
    """Retire de l'état [files] d'un Worker (sur place) les chemins qui ne sont pas à lui : tuiles des niveaux de l'autre,
    fond chez le fin, chemins inconnus. Rend le nombre retiré. Répare sans intervention l'état du fin écrasé par celui du
    principal (3 décembre 2026) : le passage suivant renvoie un état juste."""
    wrong = [path for path in files if owner(path) != worker]
    for path in wrong:
        del files[path]
    return len(wrong)


class Passage:
    """L'état d'un passage : ce que servent les Workers, ce qui part. [read] : lecture d'une adresse (octets, None si 404)."""

    def __init__(self, folder, suffix, read=None, clock=time.time, repartir=False):
        read = read or read_live
        self.folder, self.suffix, self.read, self.clock = folder, suffix, read, clock
        self.started = clock()
        self.workers = ordre_envoi()
        self.base = {w: worker_base(w, suffix) for w in self.workers}
        data = read(self.base[WORKER_PRINCIPAL] + MANIFESTE)
        self.manifest = json.loads(data) if data else None
        self.state, self.served = {}, {}
        for worker in self.workers:
            data = read(self.base[worker] + ETAT)
            self.served[worker] = data is not None
            self.state[worker] = json.loads(data) if data else {"version": 1, "fichiers": {}}
        if self.manifest is None and self.state[WORKER_PRINCIPAL]["fichiers"]:
            raise EtatManquant("etat.json publié sans manifeste")
        if self.manifest is not None and not repartir:
            # Garde symétrique : un manifeste sans l'état de ses Workers ferait tout effacer au prochain envoi.
            for worker in self.workers:
                levels = [lv for lv in self.manifest.get("levels", []) if WORKER_DU_NIVEAU.get(lv.get("id")) == worker]
                cited = self.manifest.get("times") and any(lv.get("times", self.manifest["times"]) for lv in levels)
                if cited and not self.served[worker]:
                    raise EtatManquant(f"{worker} : le manifeste cite des heures à ses niveaux mais etat.json manque")
        self.rain_times = set(self.manifest.get("rain_times", [])) if self.manifest else set()
        self.rain_filled = set()  # images dont la pluie a été rattrapée dans ce passage (r/)
        self.mask_times = set(self.manifest.get("cloud_mask_times", [])) if self.manifest else set()
        # Repartir : seul le Worker dont l'état manque est vidé (l'autre garde ses tuiles et son état). Sans l'état du
        # principal, les fichiers du fond de ciel clair et leurs comptes sont inconnus : le fond repart de zéro (comptes à 0,
        # fond_pret faux, nœuds plus relus chez le Worker) et l'entrée de l'index attend qu'il soit de nouveau nourri.
        self.fond_vide = False
        if repartir:
            emptied = [worker for worker in self.workers if not self.served[worker]]
            if set(emptied) & set(WORKERS_IMAGE):
                self.manifest = None  # les heures se relisent dans les états ; le rattrapage refait les images manquantes
            for worker in emptied:
                self.state[worker] = {"version": 1, "fichiers": {}}
            self.fond_vide = WORKER_PRINCIPAL in emptied
        # Fichiers neufs, par Worker : {worker: {chemin: octets, ou chemin du fichier sur le disque}}. Un seul dictionnaire par
        # chemin faisait partir l'etat.json du principal sous l'empreinte de celui du fin (même chemin), du 2 au 3 décembre 2026.
        self.new = {worker: {} for worker in self.workers}
        self.repaired = {worker: own_paths(worker, self.state[worker]["fichiers"]) for worker in self.workers}
        main = self.state[WORKER_PRINCIPAL]
        self.absent = set(main.get("absentes", []))
        self.failures = dict(main.get("echecs", {}))
        self.counts = {name: list(main.get("fond", {}).get(name, [0] * calc.KNOTS)) for name in GRILLES}
        self.refus = main.get("refus_compte")  # dernier refus du compte EUMETSAT par le CAS (heure), ou None
        self.refus_nouveau = False  # premier refus vu dans ce passage : le passage finit en échec (courriel)
        self.knots = {}
        self.changed = any(self.repaired.values())  # un état réparé repart même sans image nouvelle
        self._initial = (set(self.absent), dict(self.failures), self.refus)

    def published_times(self):
        return [parse(t) for t in self.manifest.get("times", [])] if self.manifest else []

    def new_worker(self, worker):
        """Premier envoi de ce Worker (aucun état servi) : son adresse workers.dev est à activer."""
        return not self.served[worker]

    def read_knot(self, name, knot):
        if (name, knot) not in self.knots:
            if self.fond_vide:
                read = lambda p: None  # noqa: E731 (fond vidé par repartir : un nœud servi encore n'est plus suivi)
            else:
                read = lambda p: self.read(self.base[WORKER_PRINCIPAL] + p.lstrip("/"))  # noqa: E731
            self.knots[(name, knot)] = load_knot(name, knot, read)
        return self.knots[(name, knot)]

    def fond_ready(self):
        """Vrai quand chaque nœud des grilles de l'Europe et du disque a été nourri par SEUIL_FOND images au moins (la zone
        fine n'a de nœuds que de jour)."""
        return all(n >= SEUIL_FOND for name in ("g3", "g1") for n in self.counts[name])

    def content(self, worker):
        new = self.new[worker]

        def get(path):
            if path in new:
                value = new[path]
                if isinstance(value, bytes):
                    return value
                with open(value, "rb") as source:
                    return source.read()
            data = self.read(self.base[worker] + path.lstrip("/"))  # un ancien fichier que Cloudflare aurait oublié
            if data is None:
                raise envoi.Introuvable(worker, path)
            return data
        return get

    def forget(self, worker, path):
        """Retire de l'état un fichier que Cloudflare réclame et que le Worker ne sert plus : pour une tuile, toutes celles de
        la même heure au même niveau (l'heure sort du manifeste à ce niveau)."""
        parts = path.strip("/").split("/")
        state = self.state[worker]["fichiers"]
        if len(parts) == 4 and parts[0] in ("s", "r", "e"):
            prefix = f"/{parts[0]}/{parts[1]}/{parts[2]}/"
            for key in [k for k in state if k.startswith(prefix)]:
                del state[key]
        else:
            state.pop(path, None)
        self.changed = True

    def add(self, worker, files, payload):
        """Ajoute des fichiers neufs : [files] {chemin: (empreinte, taille)}, [payload] {chemin: octets ou fichier}."""
        self.state[worker]["fichiers"].update({p: list(v) for p, v in files.items()})
        self.new[worker].update(payload)
        self.changed = True

    def note_failure(self, moment, log=print):
        """Une image qui a échoué pour une raison passagère : notée absente au ECHECS_MAX-ième échec."""
        key = fmt(moment)
        self.failures[key] = self.failures.get(key, 0) + 1
        if self.failures[key] >= ECHECS_MAX:
            self.absent.add(key)
            log(f"{key} : {self.failures[key]} échecs, notée absente (plus relue)")

    def dirty(self):
        return self.changed or (self.absent, self.failures, self.refus) != self._initial

    def rain_paused(self, now):
        """Vrai pendant REFUS_PAUSE après un refus du compte EUMETSAT par le CAS : pas de nouvelle connexion."""
        return bool(self.refus) and now - parse(self.refus) < REFUS_PAUSE

    def bundle(self, newest, received):
        """Les deux manifestes d'envoi ({chemin: (empreinte, taille)}) et le manifeste de l'app, gardes comprises."""
        online = {}
        if self.manifest:
            for lv in self.manifest.get("levels", []):
                if isinstance(lv.get("id"), int):
                    online[lv["id"]] = {parse(t) for t in lv.get("times", self.manifest.get("times", []))}
            filled_online = {parse(t) for t in (self.manifest.get("rain_fill") or {}).get("times", [])}
            for level_id in [k for k in online if isinstance(k, int)]:
                online[("r", level_id)] = online[level_id] & filled_online
            lightning_online = {parse(t) for t in (self.manifest.get("lightning") or {}).get("times", [])}
            for level_id in eclairs.NIVEAUX_ECLAIRS:
                online[("e", level_id)] = lightning_online
        states = {}
        for worker in self.workers:
            kept_online = None if worker == WORKER_PRINCIPAL else online
            states[worker] = prune(self.state[worker]["fichiers"], newest, keep=kept_online)
        states[WORKER_PRINCIPAL] = {p: v for p, v in states[WORKER_PRINCIPAL].items() if p not in (f"/{MANIFESTE}", f"/{ETAT}")}
        app = manifest(states, self.rain_times, received, dt.datetime.now(dt.timezone.utc), self.base, self.mask_times,
                       fond_pret=self.fond_ready())
        listed = set(app["times"])
        self.rain_times &= listed
        self.mask_times &= listed
        files = {}
        for worker in self.workers:
            state = states[worker]
            extra = {}
            if worker == WORKER_PRINCIPAL:
                extra[f"/{MANIFESTE}"] = json.dumps(app, ensure_ascii=False, separators=(",", ":")).encode()
            body = {"version": 1, "fichiers": state}
            if worker == WORKER_PRINCIPAL:
                recent = newest - FENETRE_FINE
                body["absentes"] = sorted(t for t in self.absent if parse(t) > recent)
                body["echecs"] = {t: n for t, n in sorted(self.failures.items()) if parse(t) > recent and t not in self.absent}
                body["fond"] = self.counts
                body["fond_pret"] = self.fond_ready()  # lu par publier.add_satellite avant d'écrire layers.satellite
                if self.refus:
                    body["refus_compte"] = self.refus
            extra[f"/{ETAT}"] = json.dumps(body, separators=(",", ":")).encode()
            for path, data in extra.items():
                self.new[worker][path] = data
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


def safe_rain(reader, moment, log, last):
    """La pluie de [reader] (eumetsat.read_rain), sans jamais d'exception : une erreur imprévue ne journalise que son type (un
    message pourrait porter une réponse du Data Store). [last] : dernière demande, "pas encore là" devient None."""
    try:
        value = reader(moment, last=last)
    except Exception as error:  # noqa: BLE001 (la pluie n'arrête jamais une image)
        log(f"  pluie : erreur imprévue ({type(error).__name__}), image sans pluie")
        return None
    return None if (last and value is eumetsat.PAS_ENCORE) else value


def process(passage, moment, t2m_url, rain_reader=None, log=print, compute=None, now=None, visible=True,
            mask_reader=None, lightning_reader=None, mask_check=None):
    """Lit, compose et range une image dans le passage ; rend un résumé, ou None si l'image manque, est rayée ou a échoué.
    Une image vraiment absente chez EUMETView (pas de réponse à l'heure) est notée absente si elle a plus de ABSENTE_APRES ;
    une rayée tout de suite ; un échec passager (réseau, voisine, visible pas encore paru, pas de température à 2 m) est compté,
    et l'image notée absente au ECHECS_MAX-ième. Une pluie illisible n'arrête jamais l'image (elle part sans pluie) ; une pluie
    pas encore au Data Store est redemandée une fois, après la lecture d'EUMETView. [visible] : le visible est encore produit."""
    now = now or dt.datetime.now(dt.timezone.utc)
    compute = compute or compute_image
    t2m = air_field(t2m_url, moment) if t2m_url else None
    if t2m is None:
        log(f"{fmt(moment)} : pas de température à 2 m, image laissée pour un passage suivant")
        passage.note_failure(moment, log)
        return None
    try:
        rain = safe_rain(rain_reader, moment, log, last=False) if rain_reader else None
        if rain is eumetsat.PAS_ENCORE:
            rain = lambda: safe_rain(rain_reader, moment, log, last=True)  # noqa: E731
        mask_used = []
        extra = {}
        if mask_reader is not None:
            def mask():
                found = mask_reader(moment)
                mask_used.append(found is not None)
                return found
            extra["mask"] = mask
            if mask_check is not None:
                extra["mask_check"] = mask_check  # passage diagnostic : avec et sans masque, rien de changé si B' est éteint
        levels, rain_ok, knots, durations = compute(moment, t2m, passage.read_knot, rain=rain, visible=visible, log=log, **extra)
    except lecture.Voisine as error:
        log(f"{fmt(moment)} : voisine rendue à sa place ({error}), pas de voisine publiée ; image laissée pour plus tard")
        passage.note_failure(moment, log)
        return None
    except lecture.ImageAbsente as error:
        old = now - moment > ABSENTE_APRES
        log(f"{fmt(moment)} : absente chez EUMETView ({error}) ; {'notée absente' if old else 'à relire plus tard'}")
        if old:
            passage.absent.add(fmt(moment))
        else:
            passage.note_failure(moment, log)
        return None
    except VisibleEnRetard as error:
        log(f"{fmt(moment)} : {error} ; visible pas encore paru, image laissée pour plus tard")
        passage.note_failure(moment, log)
        return None
    except (lecture.Passagere, OSError, ValueError) as error:
        log(f"{fmt(moment)} : lecture impossible ({type(error).__name__} : {str(error)[:120]}), image laissée pour plus tard")
        passage.note_failure(moment, log)
        return None
    except Rayee as error:
        log(f"{fmt(moment)} : image rayée, sautée ({error})")
        passage.absent.add(fmt(moment))
        return None
    if any(mask_used) and (mask_check is None or mask_check.get("appliquer")):
        passage.mask_times.add(fmt(moment))
    folder = os.path.join(passage.folder, "tuiles")
    files, writing = write_tiles(moment, levels, folder)
    if lightning_reader is not None:
        add_lightning(passage, moment, lightning_reader, log)
    for worker in passage.workers:
        mine = {p: v for p, v in files.items() if WORKER_DU_NIVEAU[int(p.split("/")[3])] == worker}
        passage.add(worker, mine, {p: os.path.join(folder, *p.strip("/").split("/")) for p in mine})
    for (name, knot), values in knots.items():
        passage.knots[(name, knot)] = values
        passage.counts[name][knot] += 1
        payload = knot_files(name, knot, values)
        passage.add(WORKER_PRINCIPAL, {p: (envoi.empreinte(d, p), len(d)) for p, d in payload.items()}, payload)
    if rain_ok:
        passage.rain_times.add(fmt(moment))
    passage.failures.pop(fmt(moment), None)
    size = sum(v[1] for v in files.values())
    log(f"{fmt(moment)} : {len(files)} tuiles, {size / 1048576:.1f} Mio ; lecture {durations['lecture']:.0f} s, calcul "
        f"{durations['calcul']:.0f} s, écriture {writing:.0f} s ; niveaux {sorted(levels)} ; pluie {'oui' if rain_ok else 'non'}")
    return {"tuiles": len(files), "octets": size, **durations, "ecriture": writing}


def send(passage, newest, received, api, log=print):
    """Envoie le Worker fin puis le principal (manifeste avec ses tuiles). Un ancien fichier que Cloudflare réclame et que le
    Worker ne sert plus est retiré de l'état (l'heure sort du manifeste à ce niveau), le journal le dit, et l'envoi reprend."""
    for attempt in range(OUBLIS_MAX + 1):
        files, app = passage.bundle(newest, received)
        try:
            for worker in passage.workers:
                started = time.time()
                result = envoi.publier_worker(api, worker, files[worker], passage.content(worker), EN_TETES[worker],
                                              DATE_COMPATIBILITE, nouveau=passage.new_worker(worker))
                passage.served[worker] = True
                log(f"{worker} : {len(files[worker])} fichiers décrits, {result['envoyes']} envoyés "
                    f"({result['octets'] / 1048576:.1f} Mio), {result['appels']} appels, {time.time() - started:.0f} s")
            break
        except envoi.Introuvable as error:
            if attempt == OUBLIS_MAX:
                raise
            annonce("warning", f"{error} : retiré de l'état, l'heure sort du manifeste à ce niveau")
            passage.forget(error.worker, error.path)
    passage.manifest = app
    passage.changed = False
    passage._initial = (set(passage.absent), dict(passage.failures), passage.refus)
    log(f"Manifeste en ligne : {len(app['times'])} images, la dernière {app['times'][-1] if app['times'] else 'aucune'}")
    return 0


def annonce(kind, message):
    """Un avertissement ou une erreur visible dans le résumé du passage d'Actions."""
    print(f"::{kind}::{message}", flush=True)


def index_url(suffix):
    return os.environ.get("SATELLITE_INDEX") or f"https://mawsim-index.{suffix}/index.json"


def safe_folder(path):
    """Le dossier de travail du passage, qu'on peut vider : jamais le dossier courant, un parent, la racine, ni un dossier
    hors du dossier courant."""
    target = os.path.realpath(path)
    here = os.path.realpath(os.getcwd())
    if target == here or not target.startswith(here + os.sep) or os.path.dirname(target) == target:
        raise SystemExit(f"--dossier {path!r} : il faut un sous-dossier du dossier courant (il est vidé)")
    return target


def stale_exit(passage, now, seen=None, log=print):
    """Code de sortie après une panne : le courriel de GitHub (1, erreur) seulement pour ce qui demande une action.
    - Dernière image publiée de moins de ALERTE (80 min) : 0.
    - Plus de ALERTE_MAX (3 h), ou rien de publié : 1, quelle qu'en soit la cause.
    - Entre les deux : 1 si la panne est ici, c'est-à-dire si EUMETView ([seen] : {couche: dernière heure} de ses capacités)
      a une image d'au moins AVANCE_EUMETVIEW (60 min) plus récente que notre dernière. Ses images paraissent dans l'ordre,
      toutes les 10 minutes : la suivante de la nôtre y est alors depuis 40 minutes au moins, quel que soit son propre
      retard (le 3 décembre 2026, EUMETView listait ses images 60 à 70 min après leur heure). Sinon (EUMETView en retard,
      ou ses capacités inconnues) : 0 avec un avertissement."""
    times = passage.published_times() if passage else []
    if times and now - max(times) <= ALERTE:
        return 0
    if not times:
        annonce("error", "aucune image publiée")
        return 1
    last = max(times)
    age = int((now - last).total_seconds() // 60)
    if now - last > ALERTE_MAX:
        annonce("error", f"aucune image publiée depuis {age} minutes (plus de {int(ALERTE_MAX.total_seconds() // 3600)} h)")
        return 1
    newest = (seen or {}).get(lecture.INFRAROUGE)
    if newest is not None and newest - last >= AVANCE_EUMETVIEW:
        annonce("error", f"aucune image publiée depuis {age} minutes alors qu'EUMETView a celle de {fmt(newest)} : la panne "
                f"est de notre côté (l'image qui suit la nôtre y est depuis 40 minutes au moins)")
        return 1
    where = (f"EUMETView n'a rien de plus récent que {fmt(newest)}" if newest is not None
             else "dernières images d'EUMETView inconnues")
    annonce("warning", f"aucune image publiée depuis {age} minutes ; {where} : pas d'échec avant {int(ALERTE_MAX.total_seconds() // 3600)} h")
    return 0


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def write_output(name, value):
    """Une sortie de l'étape d'Actions (GITHUB_OUTPUT), lue par les étapes suivantes du flux."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"{name}={value}\n")


RETARD_EUMETVIEW = dt.timedelta(minutes=45)  # parution relevée de 17 à 24 min ; au-delà de 45, une image au moins manque
DIAGNOSTIC_ESSAIS = 12  # heures nominales essayées en remontant, pour le dernier fichier H40B paru (2 heures)
H40B_PAS = dt.timedelta(minutes=10)  # le H SAF publie H40B toutes les 10 minutes, quelle que soit la cadence du satellite


def no_new_image(last, seen, now, log=print):
    """Pas d'image nouvelle : ce que disent les capacités d'EUMETView. Une dernière image vieille de plus de RETARD_EUMETVIEW
    est un retard d'EUMETView lui-même (vu le 3 décembre 2026 : toutes ses couches arrêtées à 7 h 40 ou 7 h 45, Meteosat 12
    comme MSG) : avertissement, pour qu'on ne cherche pas la faute ici."""
    detail = ", ".join(f"{layer} {fmt(moment)}" for layer, moment in sorted(seen.items()))
    newest = max(seen.values()) if seen else None
    if newest is not None and now - newest > RETARD_EUMETVIEW:
        annonce("warning", f"EUMETView en retard : sa dernière image date de {fmt(newest)}, il y a "
                f"{(now - newest).total_seconds() / 60:.0f} minutes ({detail}) ; rien de neuf à publier.")
    else:
        seen_text = f" (capacités d'EUMETView : {detail})" if detail else ""
        log(f"Pas d'image nouvelle après {fmt(last) if last else 'rien'} : rien à faire{seen_text}.")


def diagnose_latest(connexion, now, log=print, describe=None, tries=DIAGNOSTIC_ESSAIS):
    """Le diagnostic de structure (entrée diagnostic) sur le dernier fichier H40B paru au Data Store : heures nominales essayées
    en remontant depuis 15 minutes avant [now] (le fichier paraît vers H + 18 min), jusqu'à [tries] ; un 404 passe à l'heure
    d'avant. Rien n'est gardé ni décodé pour une image. Jamais d'exception : d'une erreur, le type seul."""
    if connexion is None:
        log("  diagnostic H40B : secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD absents, pas de fichier à décrire")
        return None
    start = floor10(now - dt.timedelta(minutes=15))
    for k in range(tries):
        moment = start - k * H40B_PAS
        name = pluie.file_name(moment)
        try:
            data = connexion.download(pluie.COLLECTION, name, entry=name)
        except eumetsat.RefusCompte as error:
            log(f"  diagnostic H40B : {error}")
            return None
        except Exception as error:  # noqa: BLE001 (réseau ou imprévu : le type seulement)
            log(f"  diagnostic H40B : Data Store en échec ({type(error).__name__})")
            return None
        if data is not None:
            log(f"  diagnostic H40B : dernier fichier paru, image de {fmt(moment)} ({k} heure(s) plus récente(s) absente(s))")
            try:
                describe(data)
            except Exception as error:  # noqa: BLE001
                log(f"  diagnostic H40B en échec ({type(error).__name__})")
            return moment
    log(f"  diagnostic H40B : aucun fichier de {fmt(start - (tries - 1) * H40B_PAS)} à {fmt(start)} au Data Store")
    return None


def make_mask_check(connexion, log):
    """Le contrôle de B' d'un passage diagnostic : masque appliqué à côté (ou pour de bon si B' est allumé), éclairs de l'heure
    de l'image pour l'orientation."""
    return {"appliquer": B_PRIME, "eclairs": lambda moment: eclairs.read_lightning_counts(moment, connexion, log)}


def flush_mask_check(check, folder, moment, log=print):
    """Écrit le contrôle d'une image (journal, planches) et le vide pour l'image suivante du même passage."""
    if check.get("zones") or check.get("orientation_eclairs"):
        log(f"  contrôle de B' sur l'image de {fmt(moment)} :")
        log_mask_check(check, log)
        if check.get("planches"):
            write_mask_boards(check, diagnostic_folder(folder), moment, log)
    else:
        log(f"  contrôle du masque : pas d'image de {fmt(moment)} composée avec le masque (image ou masque manquant)")
    for key in ("zones", "planches", "orientation", "orientation_eclairs"):
        check.pop(key, None)


def missing_images(passage, newest):
    """Les images manquées des 6 dernières heures avant [newest], la plus récente d'abord (ni publiées ni notées absentes)."""
    listed = set(passage.published_times())
    return [newest - k * PAS for k in range(1, int(FENETRE_FINE / PAS))
            if (newest - k * PAS) not in listed and fmt(newest - k * PAS) not in passage.absent]


def diagnostic_folder(folder):
    """Le dossier des planches du passage diagnostic, envoyé en artefact par satellite.yml (rétention 3 jours)."""
    return os.path.join(folder, "diagnostic")


def once_describe(log):
    """Le diagnostic de structure (entrée diagnostic de satellite.yml), une seule fois par passage : sur le dernier fichier
    H40B paru, au début du passage (diagnose_latest) ; pas sur les fichiers lus ensuite pour les images."""
    done = [False]

    def describe(data):
        if not done[0]:
            done[0] = True
            pluie.describe(data, log)

    return describe


def run_pass(args, log=print, clock=utc_now):
    """Un passage. [clock] : l'heure UTC (datetime), passée jusqu'au calcul du temps qui reste avant l'image suivante."""
    now = clock()
    # Budget des rattrapages (pluie, éclairs, image manquée) : le temps qui reste au passage lui-même, pas l'heure de parution
    # de l'image suivante (fausse quand EUMETView a une heure de retard, comme le 3 décembre 2026).
    deadline = now + DUREE_PASSAGE

    def budget():
        return (deadline - clock()).total_seconds()

    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        annonce("error", "CLOUDFLARE_SOUS_DOMAINE absent : adresses des Workers inconnues, rien n'est fait.")
        return 1
    jeton, compte = os.environ.get("CLOUDFLARE_API_TOKEN"), os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not args.sans_envoi and not (jeton and compte):
        annonce("error", "CLOUDFLARE_API_TOKEN ou CLOUDFLARE_ACCOUNT_ID absent : rien n'est fait.")
        return 1
    folder = safe_folder(args.dossier)
    if getattr(args, "jeton", None) and os.path.realpath(args.jeton).startswith(folder + os.sep):
        annonce("error", "--jeton dans le dossier de travail (vidé à chaque passage) : rien n'est fait.")
        return 1
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(folder)
    try:
        passage = Passage(folder, suffix, repartir=args.repartir)
    except EtatManquant as error:
        annonce("error", f"{error} : rien n'est fait. Pour repartir de zéro : lancer satellite.yml avec l'entrée repartir.")
        return 1
    except (OSError, ValueError) as error:
        annonce("warning", f"Workers du satellite illisibles ({type(error).__name__}) : rien n'est fait, le passage suivant réessaiera.")
        return 0
    for worker, count in passage.repaired.items():
        if count:
            annonce("warning", f"{worker} : {count} chemins d'un autre Worker retirés de son état (réparation automatique)")
    if args.repartir:
        emptied = [w for w in passage.workers if not passage.served[w]]
        what = ", ".join(emptied) + " vidé(s)" if emptied else "les deux Workers ont leur état, rien n'est vidé"
        log(f"Repartir : {what}{' ; fond de ciel clair repris de zéro' if passage.fond_vide else ''}")
    published = passage.published_times()
    last = max(published) if published else None
    try:
        if not calc.legend_ok(lecture.legend()):
            annonce("error", "La légende de l'infrarouge d'EUMETView a changé : rien n'est publié (contrat, 6.4).")
            return 1
    except (OSError, ValueError, lecture.Passagere) as error:
        annonce("warning", f"Légende de l'infrarouge illisible ({type(error).__name__}) : rien n'est publié.")
        return stale_exit(passage, now)
    connexion = None
    describe = once_describe(log) if getattr(args, "diagnostic", False) else None
    if describe is not None:
        # Diagnostic d'abord, sur le dernier fichier H40B paru : il tourne même sans image nouvelle chez EUMETView.
        if passage.rain_paused(now):
            log(f"  diagnostic H40B : compte EUMETSAT refusé à {passage.refus}, pas de connexion")
        else:
            connexion = eumetsat.Connexion.from_env(jeton=getattr(args, "jeton", None))
            diagnose_latest(connexion, now, log, describe)
            eclairs.diagnose(connexion, now, log)  # B' : structure de LI AFA et du masque de nuages
            # Contrôle des éclairs, sans rien publier : la tuile du niveau 1 qui en a le plus, décodée, en artefact.
            # Les deux dernières fenêtres parues (la plus récente et celle d'avant), pas celles de l'heure de l'image.
            try:
                latest = eclairs.latest_window(eclairs.ECLAIRS, now)
            except Exception as error:  # noqa: BLE001
                log(f"  contrôle des éclairs : recherche en échec ({type(error).__name__})")
                latest = None
            lightning = eclairs.read_lightning(latest, connexion, log) if latest else None
            if lightning:
                write_lightning_tile(lightning, diagnostic_folder(folder), latest, log)
            else:
                log("  contrôle des éclairs : pas de fenêtres parues à décoder")
            note_connexion(passage, connexion, clock())
    # L'heure de la cadence qui suit la dernière publiée (une image à :10, :30 ou :50 d'avant le passage à 20 minutes compte
    # pour son créneau).
    wanted = slot(last) + PAS if last else slot(now - dt.timedelta(minutes=21))
    # Le visible n'est attendu que s'il est encore produit (ses capacités, lecture.expected_layers), pas d'après le soleil.
    report = {}
    available = lecture.wait_for(wanted, passage.started + args.attente, layers=(lecture.INFRAROUGE, lecture.VISIBLE),
                                 report=report)
    if available is None:
        if report.get("lectures") and report.get("illisibles") == report.get("lectures"):
            annonce("warning", f"capacités d'EUMETView illisibles pendant {args.attente / 60:.0f} minutes")
        else:
            no_new_image(last, report.get("dernieres") or {}, clock(), log)
        if any(passage.repaired.values()) and last and not args.sans_envoi:
            # Un état réparé part tout de suite, sans attendre une image nouvelle.
            try:
                send(passage, last, passage_received(passage), envoi.Api(jeton, compte), log)
            except envoi.RefusJeton as error:
                annonce("error", f"Cloudflare refuse le jeton ({error}) : vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
                return 1
            except envoi.ErreurCloudflare as error:
                annonce("warning", f"Envoi de l'état réparé en échec ({error}) : les Workers servent encore la version d'avant.")
        # Sans image nouvelle : la pluie des images parties sans elle, si H40B a paru depuis.
        if last and not args.sans_envoi and not passage.rain_paused(clock()):
            if connexion is None:
                connexion = eumetsat.Connexion.from_env(jeton=getattr(args, "jeton", None))
        if connexion is not None and last and not args.sans_envoi and not passage.rain_paused(clock()):
            code = fill_and_send(passage, connexion, last, clock, envoi.Api(jeton, compte), log,
                                 budget=budget)
            note_connexion(passage, connexion, clock())
            if code:
                return code
        if describe is not None and connexion is not None and last and not args.sans_envoi:
            # Passage diagnostic sans image nouvelle : une image manquée est rattrapée pour que le contrôle de B' ait lieu.
            code = diagnostic_catch_up(passage, last, report, connexion, log, clock, budget, folder, suffix,
                                       envoi.Api(jeton, compte))
            if code:
                return code
        return refusal_exit(passage, stale_exit(passage, clock(), report.get("dernieres")))
    # EUMETView publie toutes les 10 minutes : sa dernière image (:10, :30, :50) compte pour le créneau de la cadence qui la
    # précède, toujours paru lui aussi (>= wanted, qui est un créneau).
    available = slot(available)
    seen = report.get("dernieres") or {}
    produced = lecture.VISIBLE in report.get("attendues", (lecture.VISIBLE,))
    last_visible = report.get("dernieres", {}).get(lecture.VISIBLE)

    def visible_for(moment):
        return visible_state(moment, produced, last_visible)

    received = clock()
    api = None if args.sans_envoi else envoi.Api(jeton, compte)
    if passage.rain_paused(received):
        log(f"  pluie : compte EUMETSAT refusé à {passage.refus}, pas de connexion avant {fmt(parse(passage.refus) + REFUS_PAUSE)}")
        connexion = None
        rain_reader = None
    else:
        if connexion is None:
            connexion = eumetsat.Connexion.from_env(jeton=getattr(args, "jeton", None))
        rain_reader = lambda moment, last=True: eumetsat.read_rain(moment, connexion, log, last=last, describe=describe)  # noqa: E731
    mask_reader, lightning_reader = b_readers(connexion, log)
    mask_check = None
    if describe is not None and connexion is not None:
        # Passage diagnostic : l'image se compose aussi avec le masque, pour le contrôle ; publiée sans lui si B' est éteint.
        mask_check = make_mask_check(connexion, log)
        mask_reader = mask_reader or (lambda moment: eclairs.read_mask(moment, connexion, log))
    t2m_url = index_url(suffix)
    image_started = time.time()
    done = process(passage, available, t2m_url, rain_reader, log, now=clock(), visible=visible_for(available),
                   mask_reader=mask_reader, lightning_reader=lightning_reader, mask_check=mask_check)
    if mask_check is not None:
        flush_mask_check(mask_check, folder, available, log)
    image_duration = time.time() - image_started
    note_connexion(passage, connexion, clock())
    newest_published = available if done else last
    if newest_published is None:
        return refusal_exit(passage, stale_exit(passage, clock(), seen))
    if args.sans_envoi:
        files, _ = passage.bundle(newest_published, received)
        log(f"Rien n'est envoyé (--sans-envoi) : {', '.join(f'{w} {len(f)} fichiers' for w, f in files.items())}")
        return refusal_exit(passage, 0)
    try:
        if passage.dirty():
            send(passage, newest_published, received, api, log)
        else:
            log("Rien de neuf à envoyer.")
        # Rattrapage de la pluie (moins cher qu'une image) : les images parties sans pluie, si H40B a paru depuis.
        if connexion is not None:
            fill_rain(passage, quiet_rain(connexion, log), clock(), log,
                      budget=budget)
            fill_lightning(passage, lightning_reader, clock(), log, budget=budget)
            note_connexion(passage, connexion, clock())
            if passage.dirty():
                send(passage, newest_published, passage_received(passage), api, log)
        # Rattrapage : une image manquée des 6 dernières heures, si le temps qui reste au passage (DUREE_PASSAGE) suffit pour
        # une image comme celle-ci (avec une marge).
        remaining = budget()
        if remaining > image_duration * 1.2 + 60:
            missing = missing_images(passage, newest_published)
            if missing:
                log(f"Rattrapage de {fmt(missing[0])} ({len(missing)} images manquent sur 6 h ; {remaining:.0f} s restantes dans ce passage)")
                process(passage, missing[0], t2m_url, rain_reader, log, now=clock(), visible=visible_for(missing[0]),
                        mask_reader=mask_reader, lightning_reader=lightning_reader, mask_check=mask_check)
                if mask_check is not None:
                    flush_mask_check(mask_check, folder, missing[0], log)
                note_connexion(passage, connexion, clock())
                if passage.dirty():
                    send(passage, newest_published, passage_received(passage), api, log)
    except envoi.RefusJeton as error:
        annonce("error", f"Cloudflare refuse le jeton ({error}) : vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    except envoi.ErreurCloudflare as error:
        annonce("warning", f"Envoi en échec ({error}) : les Workers servent encore la version d'avant.")
        return refusal_exit(passage, stale_exit(passage, clock(), seen))
    return refusal_exit(passage, stale_exit(passage, clock(), seen) if not done else 0)



def quiet_rain(connexion, log):
    """La lecture de la pluie du rattrapage : un fichier absent rend None sans ligne (fill_rain le dit)."""
    return lambda moment: eumetsat.read_rain(moment, connexion, log, last=True, quiet_missing=True)


def b_readers(connexion, log):
    """Les lectures de B' (masque de nuages, éclairs) au Data Store, ou (None, None) sans connexion ou B' éteint."""
    if connexion is None or not B_PRIME:
        return None, None
    return (lambda moment: eclairs.read_mask(moment, connexion, log),
            lambda moment: eclairs.read_lightning(moment, connexion, log))


def fill_and_send(passage, connexion, newest, clock, api, log, budget):
    """Rattrapage de la pluie et des éclairs dans un passage sans image nouvelle, puis envoi. Rend un code de sortie (1 : jeton de
    Cloudflare refusé), ou None."""
    rain = fill_rain(passage, quiet_rain(connexion, log), clock(), log, budget=budget)
    lightning = fill_lightning(passage, b_readers(connexion, log)[1], clock(), log, budget=budget)
    if not (rain or lightning) or not passage.dirty():
        return None
    try:
        send(passage, newest, passage_received(passage), api, log)
    except envoi.RefusJeton as error:
        annonce("error", f"Cloudflare refuse le jeton ({error}) : vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    except envoi.ErreurCloudflare as error:
        annonce("warning", f"Envoi de la pluie rattrapée en échec ({error}) : les Workers servent encore la version d'avant.")
    return None


def diagnostic_catch_up(passage, last, report, connexion, log, clock, budget, folder, suffix, api):
    """Passage diagnostic sans image nouvelle : rattrape la plus récente des images manquées (contrôle de B' sur elle), puis
    envoie. Rend un code de sortie (1 : jeton de Cloudflare refusé), ou None."""
    missing = missing_images(passage, last)
    if not missing:
        log("  contrôle du masque : pas d'image nouvelle ni manquée à composer dans ce passage")
        return None
    if budget() < 6 * 60:
        log("  contrôle du masque : plus le temps de rattraper une image dans ce passage")
        return None
    produced = lecture.VISIBLE in report.get("attendues", (lecture.VISIBLE,))
    last_visible = (report.get("dernieres") or {}).get(lecture.VISIBLE)
    mask_check = make_mask_check(connexion, log)
    moment = missing[0]
    log(f"Rattrapage de {fmt(moment)} pour le contrôle de B' ({len(missing)} images manquent sur 6 h)")
    rain_reader = lambda m, last=True: eumetsat.read_rain(m, connexion, log, last=last)  # noqa: E731
    mask_reader, lightning_reader = b_readers(connexion, log)
    process(passage, moment, index_url(suffix), rain_reader, log, now=clock(),
            visible=visible_state(moment, produced, last_visible),
            mask_reader=mask_reader or (lambda m: eclairs.read_mask(m, connexion, log)),
            lightning_reader=lightning_reader, mask_check=mask_check)
    note_connexion(passage, connexion, clock())
    flush_mask_check(mask_check, folder, moment, log)
    if not passage.dirty():
        return None
    try:
        send(passage, last, passage_received(passage), api, log)
    except envoi.RefusJeton as error:
        annonce("error", f"Cloudflare refuse le jeton ({error}) : vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    except envoi.ErreurCloudflare as error:
        annonce("warning", f"Envoi en échec ({error}) : les Workers servent encore la version d'avant.")
    return None


def refusal_exit(passage, code):
    """Le code de sortie, 1 si le compte EUMETSAT vient d'être refusé pour la première fois (un seul passage en échec, pour le
    courriel de GitHub ; le refus est noté dans etat.json par l'envoi, les passages suivants ne retentent qu'après REFUS_PAUSE)."""
    return 1 if passage.refus_nouveau else code


def note_connexion(passage, connexion, now):
    """Après une image : un refus du compte par le CAS est noté (etat.json, refus_compte : plus de connexion pendant
    REFUS_PAUSE). Le premier refus (aucun refus en cours) est une erreur et fait échouer le passage, une seule fois, pour que
    GitHub envoie un courriel (passage.refus_nouveau) ; les refus suivants, toutes les REFUS_PAUSE, ne sont qu'un avertissement,
    jusqu'à une connexion réussie, qui efface le refus. Un jeton neuf est signalé à satellite.yml (sortie jeton_neuf), qui
    garde son fichier chiffré dans le cache d'Actions."""
    if connexion is None:
        return
    if connexion.renouvele and not getattr(connexion, "sortie_ecrite", False):
        connexion.sortie_ecrite = True
        write_output("jeton_neuf", "oui")
    if connexion.refus:
        if getattr(connexion, "refus_note", False):
            return  # déjà noté dans ce passage (rattrapage)
        connexion.refus_note = True
        new = passage.refus is None
        passage.refus = fmt(now)
        if new:
            passage.refus_nouveau = True
            annonce("error", "Data Store d'EUMETSAT : identifiant ou mot de passe refusé. Ce passage échoue une fois (ce "
                    "courriel) ; les images partent sans pluie, nouvel essai toutes les 6 heures, sans échec, jusqu'à une "
                    "connexion réussie. Vérifier EUMETSAT_USERNAME et EUMETSAT_PASSWORD.")
        else:
            annonce("warning", "Data Store d'EUMETSAT : identifiant ou mot de passe toujours refusé (premier refus déjà signalé) ; "
                    "images sans pluie, prochain essai dans 6 heures.")
    elif connexion.connexions and connexion.renouvele:
        passage.refus = None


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
    states = {worker: {} for worker in ordre_envoi()}
    root = os.path.join(folder, "tuiles")
    for directory, _, names in os.walk(root):
        for name in names:
            path = "/" + os.path.relpath(os.path.join(directory, name), root).replace(os.sep, "/")
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "s":
                states[WORKER_DU_NIVEAU[int(parts[2])]][path] = ["", 0]
    suffix = suffix or os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/") or "exemple.workers.dev"
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    app = manifest(states, rain, now, now, {w: worker_base(w, suffix) for w in ordre_envoi()})
    with open(os.path.join(folder, MANIFESTE), "w", encoding="utf-8") as out:
        json.dump(app, out, ensure_ascii=False, indent=1)
    return app


def run_trial(args, log=print):
    """Essai local : compose une image réelle, écrit ses tuiles, le fond et le manifeste dans le dossier, sans rien envoyer.
    La pluie se lit au Data Store si EUMETSAT_USERNAME et EUMETSAT_PASSWORD sont posés ; sinon l'image part sans pluie."""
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
    latest = {layer: lecture.latest_time(layer=layer) for layer in (lecture.INFRAROUGE, lecture.VISIBLE)}
    visible = visible_state(moment, lecture.VISIBLE in lecture.expected_layers(latest), latest[lecture.VISIBLE])
    rain = eumetsat.read_rain(moment, eumetsat.Connexion.from_env(), log,
                              describe=once_describe(log) if getattr(args, "diagnostic", False) else None)
    levels, rain_ok, new_knots, durations = compute_image(moment, t2m, read_knot, rain=rain, visible=visible, log=log)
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
    parser.add_argument("--repartir", action="store_true", help="passage : repartir de zéro même si un manifeste est en ligne "
                        "sans l'état de ses Workers (entrée repartir de satellite.yml)")
    parser.add_argument("--jeton", help="passage : fichier du jeton du Data Store gardé d'un passage à l'autre (chiffré, cache "
                        "d'Actions) ; hors du dossier de travail, qui est vidé")
    parser.add_argument("--diagnostic", action="store_true", help="écrire au journal, au début du passage et même sans image "
                        "nouvelle, la structure seule du dernier fichier H40B paru (dimensions, variables, attributs, bornes "
                        "de nx et ny, valeurs brutes de rr), puis continuer normalement (entrée diagnostic de satellite.yml)")
    parser.add_argument("--attente", type=float, default=ATTENTE)
    parser.add_argument("--heure", help="essai : l'heure nominale de l'image (UTC)")
    parser.add_argument("--fond", help="essai : dossier du fond de ciel clair (gardé d'un essai à l'autre)")
    args = parser.parse_args(argv)
    return run_pass(args) if args.action == "passage" else run_trial(args)


if __name__ == "__main__":
    sys.exit(main())
