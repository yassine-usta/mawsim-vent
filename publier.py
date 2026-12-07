"""Publie le site que prepare.py a écrit : étape distincte de la préparation, avec ses propres jobs dans vent.yml.

Usage : python publier.py SITE --cible cloudflare [--dossier ENVOI] [--sans-envoi]
        python publier.py SITE --verifier        (vérifie seulement, ne publie nulle part)

L'étape fait deux choses :

  1. elle vérifie le site : index.json lisible, champs de la racine présents, et pour chaque famille décrite, les
     tuiles de ses premières et dernières heures présentes. Un site abîmé ou incomplet n'est jamais publié ;
  2. elle l'envoie vers la CIBLE choisie (CIBLES).

GitHub Pages n'est plus publié depuis décembre 2026 : l'app ne lit que Cloudflare.

Cloudflare (fichiers statiques des Workers, offre gratuite) : un Worker par famille, plus un pour l'index.
  - Pourquoi pas un seul site : un Worker garde au plus 20 000 fichiers par version et le site en compte davantage ; et
    les fichiers statiques ne répondent pas aux requêtes partielles (Range), si bien qu'une archive de tuiles ne
    pourrait être lue que par du code, compté dans les 100 000 requêtes par jour de l'offre gratuite. Les tuiles
    restent donc des fichiers à part, servis gratuitement et sans plafond, une requête par tuile.
  - Chaque famille vit dans le Worker "mawsim-<famille>" (WORKERS), sous un dossier à son empreinte : l'adresse d'une
    tuile est le champ "base" de son entrée d'index suivi de son gabarit "path" rempli, et ce gabarit commence par
    l'empreinte ("<empreinte>/t/{time}/..."). Une app qui tient encore l'index d'avant reçoit un 404 net au lieu de
    mêler deux calculs, et relit l'index. Les champs "base" et "fingerprint" (l'empreinte des tuiles de la famille), et
    le "path" préfixé, ne sont écrits que dans l'index publié sur Cloudflare.
  - Les tuiles publiées sont celles de la préparation, octet pour octet (liens durs ou copies du dossier du site).
  - Une famille nouvelle a son Worker d'elle-même ("mawsim-<clé d'index>"). Garde : une famille de plus de
    MARGE_FICHIERS fichiers (15 000, sous les 20 000 permis) ou un fichier de plus de 25 Mio n'est pas envoyée, et elle
    seule : le message du journal la nomme, l'index garde son entrée en ligne si elle en a une (sinon la retire), le reste
    part, et le job finit en échec. Le vent, lui, arrête tout (sans lui, pas d'index). Ce jour-là, on la découpera par
    niveaux (README, "Publication").
  - CLOUDFLARE_SEUL : les familles (clés d'index) d'un autre calcul que celui d'ICON (les vagues de Météo-France). Le nom
    date du temps où GitHub Pages ne les recevait pas ; il est gardé pour les couloirs qui le citent. Quand le site n'en
    a pas une (calcul pas encore prêt, serveur muet), l'index de Cloudflare garde l'entrée en ligne, marquée "kept",
    tant que ses heures ne sont pas toutes passées.
  - Envoi par wrangler (figé par cloudflare/package-lock.json) : les familles d'abord, l'index en dernier, toujours.
    Chaque Worker de famille sert un fichier empreinte.json (ses tuiles, ses en-têtes, sa configuration) ; une famille
    dont le Worker sert déjà la même empreinte n'est pas renvoyée (le feu dans la journée), et une empreinte illisible
    fait envoyer. Si l'envoi d'une famille échoue (le vent
    compris), l'index publié garde son entrée en ligne, que son Worker sert encore : l'index ne cite jamais une heure
    absente, sauf pendant les minutes de l'envoi, et seulement des heures déjà passées.
  - Familles faites une fois : leur entrée d'index porte "kept": true, et un passage qui ne les a pas la reprend de
    l'index en ligne sans toucher à leur Worker. L'altitude d'ICON (layers.height, "kind": "height", sans heure, Worker
    mawsim-altitude) en est une : vent.yml la prépare à chaque passage (--altitude-icon, 42 tuiles), elle est vérifiée
    sans heure (check_height), et son Worker n'est renvoyé que si elle a changé (même empreinte : pas d'envoi).
  - Modèles fins (index["models"], entrées fixes de prepare.py --entrees-modeles) : publiés par leur propre passage
    (publier_modeles.py, modeles.yml), jamais par celui-ci. Il leur ajoute seulement l'adresse de leur Worker d'index
    ("base") quand leur manifeste répond avec une heure à venir, et retire les autres (add_models).
  - Variables d'environnement : CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID (lues par wrangler), et
    CLOUDFLARE_SOUS_DOMAINE (par exemple "exemple.workers.dev") pour les adresses des Workers. Aucune n'est écrite
    dans ce dépôt public.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

# Champs que la racine de l'index doit avoir (format 1 : ceux que lit l'app).
ROOT_FIELDS = ("version", "model", "run", "created", "source", "encoding", "tile", "levels", "path", "times", "layers")


def tile_path(site, template, time_text, level=0, row=0, col=0):
    """Le fichier d'une tuile : le gabarit du chemin ("t/{time}/{level}/{row}-{col}.png") rempli pour cette heure."""
    stamp = dt.datetime.strptime(time_text[:16], "%Y-%m-%dT%H:%M").strftime("%Y%m%d%H")
    return os.path.join(site, *template.format(time=stamp, level=level, row=row, col=col).split("/"))


def check_family(site, label, entry, problems, root_levels=()):
    template, times = entry.get("path"), entry.get("times")
    if not template or not isinstance(times, list):
        problems.append(f"{label} : chemin ou heures absents de l'index")
        return
    if not times:
        problems.append(f"{label} : aucune heure")
        return
    levels = entry.get("levels") or root_levels  # l'air et le ciel n'ont pas de niveaux à eux : ceux du vent
    last_level = len(levels) - 1 if levels else 0
    for time_text in sorted({times[0], times[-1]}):
        for level in sorted({0, last_level}):
            path = tile_path(site, template, time_text, level)
            if not os.path.isfile(path):
                problems.append(f"{label} : tuile absente pour {time_text}, niveau {level} ({os.path.relpath(path, site)})")


def read_index(site):
    """L'index du site, ou (None, défaut en phrase)."""
    try:
        with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
            return json.load(source), None
    except (OSError, ValueError) as error:
        return None, f"index.json illisible ({error})"


def check_height(site, label, entry, problems):
    """Une famille sans heure (l'altitude, "kind": "height") : la première tuile de chaque niveau."""
    template, levels = entry.get("path"), entry.get("levels")
    if not template or not levels:
        problems.append(f"{label} : chemin ou niveaux absents de l'index")
        return
    for level in levels:
        path = os.path.join(site, *template.format(level=level["id"], row=level.get("first_row", 0),
                                                   col=level.get("first_col", 0)).split("/"))
        if not os.path.isfile(path):
            problems.append(f"{label} : tuile absente au niveau {level['id']} ({os.path.relpath(path, site)})")


def check_site(site):
    """Les défauts du site, en phrases ; liste vide s'il peut être publié."""
    index, problem = read_index(site)
    if problem:
        return [problem]
    problems = [f"index.json : champ {name} absent" for name in ROOT_FIELDS if name not in index]
    if problems:
        return problems
    if not isinstance(index["layers"], dict):
        return ["index.json : layers n'est pas un objet"]
    check_family(site, "vent", index, problems)
    for key, entry in index["layers"].items():
        if isinstance(entry, dict) and entry.get("kind") == "height":
            check_height(site, key, entry, problems)
        else:
            check_family(site, key, entry, problems, index["levels"])
    return problems


# ---------------------------------------------------------------------------------------------------------------------
# Cloudflare : un Worker à fichiers statiques par famille, plus un pour l'index (voir en tête du fichier).

# Le Worker de chaque famille, d'après sa place dans l'index (None : la racine, le vent). Les noms sont ceux des modules
# de familles/ (test_publier.py vérifie que la table les suit). Une famille absente de la table prend sa clé d'index.
WORKERS = {None: "vent", "air": "air", "sky": "ciel", "clouds": "nuages", "precipitation": "precipitations", "sun": "soleil",
           "dust": "poussiere", "uv": "uv", "sea": "eau", "current": "courants", "waves": "vagues", "fire": "feu",
           "height": "altitude"}
# Les familles d'un autre calcul que celui d'ICON (clés d'index), dont l'entrée en ligne est gardée quand le site ne les a
# pas (carry_kept). Le nom vient du temps où GitHub Pages ne les recevait pas.
CLOUDFLARE_SEUL = ("waves",)
# Ordre d'envoi (clés d'index) : les familles les moins regardées d'abord, le vent (None) en dernier, juste avant l'index.
# Avec les chemins versionnés, un Worker envoyé sert déjà les nouveaux dossiers alors que l'index en ligne donne encore
# les anciens : ses tuiles pas encore sur le téléphone rendent 404 jusqu'à l'index. Le vent, couche d'ouverture de la
# carte, n'a plus que le temps de l'envoi de l'index (une vingtaine de secondes). Une famille absente de la liste (un
# modèle ajouté) part la première.
ORDRE_ENVOI = ("height", "fire", "dust", "uv", "sun", "current", "sea", "waves", "sky", "clouds", "precipitation", "air", None)
ESSAIS_INDEX = 2  # envois de l'index après un échec, de deux essais de wrangler chacun : quatre essais en tout
PREFIXE = "mawsim-"
INDEX_WORKER = PREFIXE + "index"
# Limites des fichiers statiques des Workers, offre gratuite (https://developers.cloudflare.com/workers/platform/limits/).
LIMITE_FICHIERS = 20000
MARGE_FICHIERS = 15000  # garde : de la place pour le pas horaire de 78 h et les familles qui grossissent
LIMITE_OCTETS = 25 * 1024 * 1024
DATE_COMPATIBILITE = "2026-11-01"
# wrangler et ses dépendances sont figés par cloudflare/package-lock.json, installés par `npm ci --prefix cloudflare`.
DOSSIER_OUTILS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloudflare")
WRANGLER_DELAI = 900  # secondes : un envoi bloqué compte comme un échec
AGENT = "mawsim-atelier"  # workers.dev refuse les clients sans nom (contrôle d'intégrité du navigateur)
SOUS_DOMAINE_ESSAI = "exemple.workers.dev"
EMPREINTE = "empreinte.json"  # dans chaque Worker de famille : ce qu'il sert, relu avant de décider d'un envoi
DISPOSITION = "empreinte/chemin"  # tuiles rangées sous le dossier de leur empreinte (chemins versionnés)
# En-têtes des fichiers servis (_headers). Les tuiles : dix minutes (leur chemin change avec chaque calcul, sous le dossier
# de leur empreinte, et l'app les garde elle-même sur le téléphone). L'index change à chaque calcul : une minute.
EN_TETES_TUILES = "/*\n  ! Cache-Control\n  Cache-Control: public, max-age=600\n"
EN_TETES_INDEX = "/index.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n"
# Ce que wrangler écrit quand Cloudflare refuse le jeton : inutile d'essayer les Workers suivants.
REFUS = re.compile(r"Authentication error|Unable to authenticate|Invalid access token|code: (10000|10001|9106|9109)\]")
ADRESSE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


class RefusAuthentification(Exception):
    """Cloudflare refuse le jeton : plus aucun envoi dans ce passage."""


def worker_name(key):
    return PREFIXE + WORKERS.get(key, str(key).lower().replace("_", "-"))


def base_url(worker, suffix):
    return f"https://{worker}.{suffix}/"


def family_folder(entry):
    """Le dossier des tuiles d'une famille : le premier élément de son gabarit ("t/{time}/..." : "t")."""
    return entry["path"].split("/")[0]


def site_families(index):
    """(clé, entrée) de chaque famille de l'index : None pour le vent (la racine), puis les couches."""
    found = [(None, index)] if "path" in index else []
    return found + list(index.get("layers", {}).items())


def family_files(site, folder):
    """Les fichiers d'une famille, en chemins relatifs au site (barres obliques), dans un ordre fixe."""
    found = []
    for directory, _, files in os.walk(os.path.join(site, folder)):
        for name in files:
            found.append(os.path.relpath(os.path.join(directory, name), site).replace(os.sep, "/"))
    return sorted(found)


def file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fingerprint(site, files):
    """L'empreinte des tuiles d'une famille : leurs chemins et leur contenu. Même empreinte, mêmes tuiles."""
    digest = hashlib.sha256()
    for relative in files:
        digest.update(f"{relative}\0{file_digest(os.path.join(site, *relative.split('/')))}\n".encode())
    return digest.hexdigest()[:32]


def place_file(source, target):
    """Le fichier du site dans le dossier d'un Worker : un lien dur (rien n'est copié) ou, à défaut, une copie."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def worker_config(worker):
    return {"name": worker, "compatibility_date": DATE_COMPATIBILITE, "workers_dev": True, "preview_urls": False,
            "assets": {"directory": "./public"}}


def write_worker(folder, worker, headers):
    """Le dossier d'envoi d'un Worker à fichiers statiques seuls : public/ (servi tel quel) et wrangler.json à côté."""
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(os.path.join(folder, "public"))
    with open(os.path.join(folder, "public", "_headers"), "w", encoding="utf-8", newline="\n") as out:
        out.write(headers)
    with open(os.path.join(folder, "wrangler.json"), "w", encoding="utf-8") as out:
        json.dump(worker_config(worker), out, indent=1)


def versioned(tiles, relative):
    """Le chemin d'un fichier de famille dans son Worker : sous le dossier de l'empreinte de ses tuiles."""
    return f"{tiles}/{relative}"


def deployment_fingerprint(tiles, worker, headers):
    """L'empreinte de ce que sert un Worker de famille : ses tuiles, leur disposition, ses en-têtes et sa configuration.
    La disposition (DISPOSITION) compte : un Worker qui sert les mêmes tuiles à d'autres chemins est renvoyé."""
    text = json.dumps({"tiles": tiles, "layout": DISPOSITION, "headers": headers, "config": worker_config(worker)}, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def bundle_family(site, envoi, key, entry, suffix):
    """Range une famille dans le dossier de son Worker ; rend sa description. Lève ValueError si elle dépasse la marge
    ou les limites de Cloudflare."""
    worker = worker_name(key)
    label = WORKERS.get(key, key)
    folder = family_folder(entry)
    files = family_files(site, folder)
    if not files:
        raise ValueError(f"{label} : aucun fichier dans {folder}/")
    if len(files) + 2 > MARGE_FICHIERS:  # + _headers et empreinte.json
        raise ValueError(f"{label} : {len(files)} fichiers, plus que la marge de {MARGE_FICHIERS} sous les {LIMITE_FICHIERS} "
                         "d'un Worker ; la découper par niveaux (README, \"Publication\")")
    total = 0
    for relative in files:
        size = os.path.getsize(os.path.join(site, *relative.split("/")))
        if size > LIMITE_OCTETS:
            raise ValueError(f"{label} : {relative} pèse {size} octets, plus que les 25 Mio permis par fichier")
        total += size
    target = os.path.join(envoi, worker)
    write_worker(target, worker, EN_TETES_TUILES)
    tiles = fingerprint(site, files)
    for relative in files:
        place_file(os.path.join(site, *relative.split("/")), os.path.join(target, "public", *versioned(tiles, relative).split("/")))
    deployed = deployment_fingerprint(tiles, worker, EN_TETES_TUILES)
    with open(os.path.join(target, "public", EMPREINTE), "w", encoding="utf-8") as out:
        json.dump({"empreinte": deployed, "tuiles": tiles}, out)
    return {"key": key, "label": label, "worker": worker, "folder": target, "files": len(files), "bytes": total,
            "base": base_url(worker, suffix), "fingerprint": tiles, "deployed": deployed,
            "path": versioned(tiles, entry["path"])}


def get_entry(index, key):
    """L'entrée d'une famille dans un index (pour le vent : les champs de la racine, sans layers)."""
    if not index:
        return None
    if key is None:
        return {name: value for name, value in index.items() if name != "layers"} if "path" in index else None
    return index.get("layers", {}).get(key)


def set_entry(index, key, entry):
    if key is None:
        index.update(entry)
    else:
        index.setdefault("layers", {})[key] = entry


def expired(entry, now):
    """Vrai si toutes les heures d'une entrée sont passées (ou illisibles) : l'app n'y trouverait plus rien."""
    try:
        last = max(dt.datetime.strptime(text[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc) for text in entry["times"])
    except (KeyError, TypeError, ValueError):
        return True
    return last < now


def carry_kept(index, live, now=None):
    """Les familles faites une fois ("kept": true) de l'index en ligne et absentes du site : leur entrée est reprise. Et
    les familles de CLOUDFLARE_SEUL que le site n'a pas (calcul pas prêt, serveur muet) : leur entrée en ligne est reprise
    et marquée "kept", son Worker servant encore les tuiles, tant qu'il lui reste une heure à venir."""
    now = now or dt.datetime.now(dt.timezone.utc)
    carried = []
    for key, entry in ((live or {}).get("layers") or {}).items():
        if not isinstance(entry, dict) or key in index.get("layers", {}):
            continue
        if key in CLOUDFLARE_SEUL and entry.get("path"):
            # Marquée "kept" ou non (une entrée déjà gardée au passage d'avant l'est), elle doit avoir une heure à venir.
            if expired(entry, now):
                print(f"{worker_name(key)} : absente du site, et l'entrée en ligne n'a plus d'heure à venir : retirée de l'index", flush=True)
                continue
            print(f"{worker_name(key)} : absente du site (calcul pas prêt ?), l'index garde l'entrée en ligne, marquée kept", flush=True)
            index.setdefault("layers", {})[key] = {**entry, "kept": True}
            carried.append(key)
        elif entry.get("kept"):
            index.setdefault("layers", {})[key] = entry
            carried.append(key)
    return carried


def write_index(envoi, index):
    target = os.path.join(envoi, INDEX_WORKER)
    write_worker(target, INDEX_WORKER, EN_TETES_INDEX)
    with open(os.path.join(target, "public", "index.json"), "w", encoding="utf-8") as out:
        json.dump(index, out, ensure_ascii=False, indent=1)
    return target


def read_json(url, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def fetch_live(suffix, read=read_json):
    """L'index en ligne sur Cloudflare, ou None (premier passage, ou injoignable)."""
    try:
        return read(base_url(INDEX_WORKER, suffix) + "index.json")
    except Exception as error:  # premier passage, ou Cloudflare injoignable
        print(f"Index en ligne illisible ({type(error).__name__}) : pas d'entrée à garder en cas d'échec.", flush=True)
        return None


def served_fingerprint(base, read=read_json):
    """L'empreinte que sert le Worker d'une famille, ou None (Worker absent, ancien, ou injoignable : on envoie)."""
    try:
        value = read(base + EMPREINTE).get("empreinte")
        return value if isinstance(value, str) else None
    except Exception:
        return None


STATIONS_WORKER = PREFIXE + "stations"  # relevés des stations : un Worker à part, publié par stations_publier.py, hors de ce site


def add_stations(index, live, suffix, read=read_json):
    """L'entrée "stations" de l'index : l'adresse du Worker des relevés des stations, que `stations.yml` renvoie toutes les
    demi-heures sans toucher à l'index (une mise en ligne de l'index par ce passage-ci ne doit pas l'effacer). L'entrée est
    écrite quand le Worker répond, et reprise de l'index en ligne quand il ne répond pas ce soir-là. Tant qu'il n'existe pas,
    il n'y a pas d'entrée."""
    base = base_url(STATIONS_WORKER, suffix)
    try:
        read(base + "latest.json")
        entry = {"kind": "stations", "base": base, "latest": "latest.json", "source": "Source : Deutscher Wetterdienst", "kept": True}
    except Exception:
        entry = get_entry(live, "stations")
    if entry:
        index.setdefault("layers", {})["stations"] = entry


RELIEF_WORKER = PREFIXE + "relief"  # la première partie du relief (relief.py) : elle sert aussi relief.json, qui nomme les autres


def add_relief(index, live, suffix, read=read_json):
    """L'entrée "relief" de l'index : l'adresse du Worker qui sert le manifeste du relief de la terre seule (relief.py, relief.yml,
    fait une fois et lancé à la main). Comme les stations, elle est écrite quand le manifeste répond et reprise de l'index en ligne
    quand il ne répond pas ce soir-là ; tant qu'il n'existe pas, il n'y a pas d'entrée (l'app garde alors les tuiles d'AWS). Le
    manifeste dit les parties (Worker, zooms, bornes) ; l'index n'en porte que l'adresse et la mention de la source."""
    base = base_url(RELIEF_WORKER, suffix)
    try:
        manifest = read(base + "relief.json")
        if manifest.get("kind") != "relief" or not manifest.get("parts"):
            raise ValueError("manifeste du relief illisible")
        entry = {"kind": "relief", "base": base, "latest": "relief.json", "source": manifest.get("source", ""), "kept": True}
    except Exception:
        entry = get_entry(live, "relief")
    if entry:
        index.setdefault("layers", {})["relief"] = entry


MASQUE_WORKER = PREFIXE + "masque"  # le masque exact de la mer (masque.py) : un Worker à part, fait une fois, qui sert masque.json


def add_seamask(index, live, suffix, read=read_json):
    """L'entrée "seamask" de l'index : l'adresse du Worker du masque de la mer et de son manifeste (masque.py, masque.yml, fait une fois
    et lancé à la main). Comme le relief : écrite quand le manifeste répond, reprise de l'index en ligne sinon ; tant qu'il n'existe pas,
    pas d'entrée (l'app garde alors sa règle d'avant)."""
    base = base_url(MASQUE_WORKER, suffix)
    try:
        manifest = read(base + "masque.json")
        if manifest.get("kind") != "seamask" or not manifest.get("levels"):
            raise ValueError("manifeste du masque illisible")
        entry = {"kind": "seamask", "base": base, "latest": "masque.json", "source": manifest.get("source", ""), "kept": True}
    except Exception:
        entry = get_entry(live, "seamask")
    if entry:
        index.setdefault("layers", {})["seamask"] = entry


SATELLITE_WORKER = PREFIXE + "satellite"  # satellite composé : Workers à part, publiés toutes les 20 minutes par satellite.py


def add_satellite(index, live, suffix, read=read_json):
    """L'entrée "satellite" de l'index, sur le modèle exact de "stations" : l'adresse du Worker du satellite et de son manifeste
    satellite.json, que `satellite.yml` renvoie toutes les 20 minutes sans toucher à l'index. Écrite dès que le Worker sert
    son manifeste : la pluie estimée, les éclairs et l'infrarouge n'attendent pas le fond de ciel clair (6 décembre 2026,
    choix de l'utilisateur). Le manifeste dit si le fond est assez nourri ("fond_pret" : chaque nœud a vu 12 images, quatre
    jours environ) ; tant qu'il ne l'est pas, ou qu'il a été vidé par l'entrée "repartir" de satellite.yml, l'app garde les
    images d'EUMETView pour la seule couche Satellite. Worker injoignable : entrée de l'index en ligne reprise ; tant qu'il
    n'existe pas, pas d'entrée."""
    base = base_url(SATELLITE_WORKER, suffix)
    try:
        read(base + "satellite.json")
    except Exception:
        entry = get_entry(live, "satellite")
    else:
        entry = {"kind": "satellite", "base": base, "latest": "satellite.json", "source": "EUMETSAT (Meteosat, H SAF)",
                 "kept": True}
    if entry:
        index.setdefault("layers", {})["satellite"] = entry
    else:
        index.get("layers", {}).pop("satellite", None)


MODELES_MANIFESTE = "manifeste.json"


def model_has_future(manifest, now):
    """Vrai si une famille du manifeste d'un modèle a encore une heure à venir. Un manifeste mal formé (pas un objet, couches
    qui n'en sont pas) n'en a pas : il ne fait jamais tomber le passage du vent."""
    layers = manifest.get("layers") if isinstance(manifest, dict) else None
    if not isinstance(layers, dict):
        return False
    return any(isinstance(entry, dict) and not expired(entry, now) for entry in layers.values())


def not_found(error):
    """Vrai pour un 404 (le Worker n'existe pas, ou ne sert pas ce fichier)."""
    return isinstance(error, urllib.error.HTTPError) and error.code == 404


def add_models(index, live, suffix, read=read_json, now=None, check=True):
    """Les entrées fixes des modèles fins (index["models"], écrites par prepare.py --entrees-modeles) : chacune reçoit
    l'adresse de son Worker d'index ("base", où l'app lit "latest" : manifeste.json), que publier_modeles.py tient à jour
    à chaque passage du modèle (modeles.yml). Même règle que les stations et le satellite (add_stations) : le manifeste
    répond avec une heure à venir, l'entrée est écrite ; il répond 404 (modèle jamais publié) ou sans heure à venir (ou mal
    formé), elle est retirée de l'index publié ; il ne répond pas pour une autre raison (réseau, 5xx, réponse illisible),
    l'entrée de l'index en ligne est reprise si elle existe. Le journal dit chaque cas. [check] faux (essai sans envoi) :
    l'adresse est écrite sans lire le manifeste."""
    now = now or dt.datetime.now(dt.timezone.utc)
    models = index.get("models")
    if not isinstance(models, dict):
        return
    online = (live or {}).get("models") if isinstance(live, dict) else None
    online = online if isinstance(online, dict) else {}
    for key in list(models):
        base = base_url(f"{PREFIXE}{key}-index", suffix)
        if check:
            try:
                manifest = read(base + models[key].get("latest", MODELES_MANIFESTE))
            except Exception as error:
                kept = online.get(key)
                if not not_found(error) and isinstance(kept, dict) and kept.get("base"):
                    print(f"Modèle {key} : manifeste illisible ({type(error).__name__}), entrée de l'index en ligne reprise",
                          flush=True)
                    models[key] = kept
                else:
                    print(f"Modèle {key} : manifeste absent ou illisible ({type(error).__name__}), entrée retirée de l'index",
                          flush=True)
                    del models[key]
                continue
            if not model_has_future(manifest, now):
                print(f"Modèle {key} : plus aucune heure à venir dans son manifeste (ou manifeste mal formé), entrée retirée "
                      "de l'index", flush=True)
                del models[key]
                continue
        models[key] = {**models[key], "base": base}
    if not models:
        del index["models"]


def wrangler_command(folder):
    name = "wrangler.cmd" if os.name == "nt" else "wrangler"
    return [os.path.join(DOSSIER_OUTILS, "node_modules", ".bin", name), "deploy", "--config", os.path.join(folder, "wrangler.json")]


def wrangler_deploy(folder, tries=2, run=subprocess.run):
    """Envoie le dossier d'un Worker par le wrangler figé ; rend True s'il est en ligne. Un second essai après un échec,
    aucun après un refus du jeton (RefusAuthentification). Le journal de wrangler est réduit aux avertissements
    (WRANGLER_LOG=warn : sur un refus, wrangler afficherait sinon le nom du compte), et les adresses électroniques qui
    resteraient sont masquées : les journaux d'Actions de ce dépôt sont publics."""
    command = wrangler_command(folder)
    if not os.path.isfile(command[0]):
        print(f"wrangler absent ({command[0]}) : lancer d'abord `npm ci --prefix cloudflare`.", flush=True)
        return False
    env = {**os.environ, "WRANGLER_LOG": "warn", "WRANGLER_SEND_METRICS": "false", "CI": "true"}
    for attempt in range(1, tries + 1):
        started = time.time()
        try:
            result = run(command, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=WRANGLER_DELAI, check=False)
        except subprocess.TimeoutExpired:
            print(f"  wrangler bloqué plus de {WRANGLER_DELAI} s (essai {attempt} sur {tries})", flush=True)
            continue
        output = ADRESSE.sub("[adresse masquée]", (result.stdout or "") + (result.stderr or ""))
        if output.strip():
            print(output.rstrip(), flush=True)
        if result.returncode == 0:
            print(f"  en ligne en {time.time() - started:.0f} s", flush=True)
            return True
        if REFUS.search(output):
            raise RefusAuthentification(os.path.basename(folder))
        print(f"  wrangler a échoué en {time.time() - started:.0f} s (essai {attempt} sur {tries})", flush=True)
    return False


def print_report(families, carried):
    print(f"{'Worker':<26}{'fichiers':>10}{'Mio':>10}")
    for family in families:
        print(f"{family['worker']:<26}{family['files']:>10}{family['bytes'] / 1048576:>10.1f}")
    for key in carried:
        print(f"{worker_name(key):<26}  repris de l'index en ligne, pas renvoyé")
    total_files = sum(family["files"] for family in families)
    total_bytes = sum(family["bytes"] for family in families)
    print(f"{'total':<26}{total_files:>10}{total_bytes / 1048576:>10.1f}", flush=True)


def send_order(families):
    """Les familles dans l'ordre d'envoi (ORDRE_ENVOI) : inconnues d'abord, dans leur ordre, le vent en dernier."""
    rank = {key: place for place, key in enumerate(ORDRE_ENVOI)}
    return sorted(families, key=lambda family: rank.get(family["key"], -1))


def publish_families(families, index, live, deploy, read):
    """Envoie les familles (dans l'ordre de send_order) et tient leur entrée à jour dans [index]. Rend les noms des
    familles en échec, et si l'index reste publiable (faux seulement si le vent échoue sans entrée en ligne à garder).
    Laisse passer RefusAuthentification."""
    failures, publishable = [], True
    for family in send_order(families):
        key = family["key"]
        if served_fingerprint(family["base"], read) == family["deployed"]:
            print(f"{family['worker']} : inchangé (d'après l'empreinte qu'il sert), pas renvoyé", flush=True)
            continue
        print(f"{family['worker']} : envoi de {family['files']} fichiers ({family['bytes'] / 1048576:.0f} Mio)", flush=True)
        if deploy(family["folder"]):
            continue
        # wrangler a pu échouer après la mise en ligne (délai dépassé pendant l'attente de la réponse) : si le Worker sert
        # déjà le nouvel envoi, l'ancienne entrée pointerait vers des dossiers qu'il n'a plus. La nouvelle est gardée.
        if served_fingerprint(family["base"], read) == family["deployed"]:
            print(f"{family['worker']} : wrangler a échoué, mais le Worker sert déjà le nouvel envoi : nouvelle entrée gardée",
                  flush=True)
            continue
        failures.append(family["label"])
        online = get_entry(live, key)
        if online:
            print(f"{family['worker']} : échec, l'index garde l'entrée en ligne", flush=True)
            set_entry(index, key, online)
        elif key is None:
            publishable = False
        else:
            print(f"{family['worker']} : échec, famille retirée de l'index", flush=True)
            index.get("layers", {}).pop(key, None)
    return failures, publishable


def deploy_index(deploy, folder):
    """Envoie l'index, jusqu'à ESSAIS_INDEX fois : les familles sont déjà en ligne, et un index en retard laisse l'app sur
    des chemins que leurs Workers ne servent plus."""
    for attempt in range(1, ESSAIS_INDEX + 1):
        if deploy(folder):
            return True
        if attempt < ESSAIS_INDEX:
            print(f"L'index n'est pas parti (envoi {attempt} sur {ESSAIS_INDEX}) : nouvel envoi.", flush=True)
    return False


def cloudflare(site, options=None, deploy=wrangler_deploy, live=None, read=read_json, now=None):
    """Range le site par Worker dans options.dossier, puis l'envoie (sauf avec options.sans_envoi). Rend 0 si tout est
    en ligne, 1 sinon. [deploy], [live], [read] et [now] servent aux essais, sans réseau."""
    options = options or argparse.Namespace(dossier="cloudflare-envoi", sans_envoi=True)
    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        if not options.sans_envoi:
            print("CLOUDFLARE_SOUS_DOMAINE absent : les adresses des Workers sont inconnues, rien n'est envoyé.")
            return 1
        suffix = SOUS_DOMAINE_ESSAI
    index, problem = read_index(site)
    if problem:
        print(problem)
        return 1
    envoi = options.dossier
    os.makedirs(envoi, exist_ok=True)
    families, refused = [], {}
    for key, entry in site_families(index):
        try:
            families.append(bundle_family(site, envoi, key, entry, suffix))
        except ValueError as error:
            if key is None:  # sans le vent, pas d'index : tout s'arrête
                print(f"Le vent ne tient pas dans les limites de Cloudflare, rien n'est envoyé : {error}")
                return 1
            print(f"Famille {WORKERS.get(key, key)} NON ENVOYÉE, les autres partent : {error}", flush=True)
            refused[key] = str(error)
    for family in families:
        set_entry(index, family["key"], {**get_entry(index, family["key"]), "base": family["base"], "fingerprint": family["fingerprint"],
                                         "path": family["path"]})

    if live is None and not options.sans_envoi:
        live = fetch_live(suffix, read)
    for key in refused:
        online = get_entry(live, key)
        if online:
            print(f"{worker_name(key)} : refusée, l'index garde l'entrée en ligne (son Worker sert encore le calcul d'avant)", flush=True)
            set_entry(index, key, online)
        else:
            index.get("layers", {}).pop(key, None)
            print(f"{worker_name(key)} : refusée, sans entrée en ligne : retirée de l'index", flush=True)
    carried = carry_kept(index, live, now)
    if not options.sans_envoi:
        add_stations(index, live, suffix, read)
        add_satellite(index, live, suffix, read)
        add_relief(index, live, suffix, read)
        add_seamask(index, live, suffix, read)
    add_models(index, live, suffix, read, now, check=not options.sans_envoi)
    print_report(families, carried)

    if options.sans_envoi:
        write_index(envoi, index)
        print(f"Dossier d'envoi prêt, rien n'est envoyé : {envoi}")
        return 1 if refused else 0
    started = time.time()
    try:
        failures, publishable = publish_families(families, index, live, deploy, read)
        if not publishable:
            print("Le vent n'a pas pu être envoyé, et aucun index en ligne ne dit ce que sert son Worker : l'index n'est pas "
                  "renvoyé.")
            return 1
        if not deploy_index(deploy, write_index(envoi, index)):
            print("L'index n'a pas pu être envoyé : l'app lit encore celui d'avant.")
            return 1
    except RefusAuthentification as refused:
        print(f"Cloudflare refuse le jeton ({refused}) : plus aucun envoi. L'index en ligne n'est pas touché ; vérifier "
              "CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    print(f"Envoi terminé en {time.time() - started:.0f} s.")
    if failures or refused:
        names = failures + [WORKERS.get(key, key) for key in refused]
        print(f"Index en ligne, mais familles en échec (entrée d'avant gardée ou retirée) : {', '.join(names)}")
        return 1
    print("Tout est en ligne sur Cloudflare.")
    return 0


# Les cibles de publication : nom -> fonction(dossier du site, options) qui rend 0 si tout va bien. Une cible de plus =
# une ligne ici. GitHub Pages n'en est plus une depuis décembre 2026.
CIBLES = {"cloudflare": cloudflare}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vérifie et publie le site préparé par prepare.py.")
    parser.add_argument("site", help="dossier écrit par prepare.py")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--cible", choices=sorted(CIBLES), help="où publier")
    group.add_argument("--verifier", action="store_true", help="vérifier seulement")
    parser.add_argument("--dossier", default="cloudflare-envoi", help="cloudflare : où ranger les Workers à envoyer")
    parser.add_argument("--sans-envoi", action="store_true", help="cloudflare : ranger sans rien envoyer (essais)")
    args = parser.parse_args(argv)

    problems = check_site(args.site)
    if problems:
        print("Le site n'est pas publiable :")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"Site vérifié : {args.site}")
    if args.cible:
        code = CIBLES[args.cible](args.site, args)
        if code:
            return code
        print(f"Site prêt pour la cible {args.cible}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
