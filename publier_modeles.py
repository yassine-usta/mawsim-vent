"""Publie un modèle fin que `prepare.py --seulement-modeles` a préparé : son manifeste et ses tuiles, sur Cloudflare.

Usage : python publier_modeles.py SITE --modele CLÉ [--dossier ENVOI] [--sans-envoi]
        python publier_modeles.py SITE --modele CLÉ --verifier

Lancé par .github/workflows/modeles.yml, un passage par modèle (README, "Les modèles fins" ; note de format du couloir A4).
Ce module ne touche jamais à index.json : l'index porte une entrée fixe par modèle (`models.<clé>`), qui dit où lire son
manifeste, et c'est le passage du vent (publier.py) qui y ajoute l'adresse ("base") quand le manifeste répond.

Workers d'un modèle (offre gratuite, fichiers statiques seuls, comme publier.py) :
  - `mawsim-<clé>-index` : le manifeste (`manifeste.json`, une minute de cache) et l'altitude du modèle (`h/`) ;
  - `mawsim-<clé>-<famille>` pour chaque famille (vent, air, ciel, nuages, precipitations, soleil), et
    `mawsim-<clé>-<famille>-<suffixe>` pour un niveau servi à part (`"worker": "fin"`) ou découpé par lignes de tuiles
    (`"parts"`, `fin1` et `fin2` pour le niveau 3 d'ECMWF) : le catalogue (`modeles.MODELS[...].workers`) en décide pour
    que chaque Worker reste sous la garde de 15 000 fichiers au pas horaire de 78 h.

Chemins versionnés, comme le vent d'ICON (couloir H) : une empreinte par famille, calculée sur les fichiers de tous ses
Workers ; dans chacun, ses tuiles sont rangées sous `<empreinte>/`, et la `base` de chaque niveau ou part se termine par
cette empreinte ("https://mawsim-ifs-vent-fin1.<sous-domaine>/<empreinte>/"). L'app colle la `base` devant le `path`
rempli. L'altitude a de même son empreinte, dans le Worker d'index.

L'empreinte précédente n'est pas gardée (décision du 3 décembre 2026 : elle doublait les fichiers de chaque Worker). Ordre
d'envoi : une famille (tous ses Workers), puis le manifeste renvoyé aussitôt, qui la décrit avec ses nouvelles adresses ;
puis la famille suivante. Entre les deux (une vingtaine de secondes, plus la minute de cache du manifeste), les tuiles de
l'ancienne empreinte de cette famille répondent 404 : l'app relit le manifeste et garde ses tuiles sur le téléphone. Les
familles pas encore envoyées gardent dans le manifeste leur entrée en ligne, que leurs Workers servent encore.

Envoi par wrangler (publier.wrangler_deploy), comme le vent, et pas par l'envoi direct du satellite
(satellite_envoi.py) : chaque passage d'un modèle remplace toutes ses tuiles (un nouveau calcul n'a aucune tuile en commun
avec le précédent), si bien que l'avantage de l'envoi direct, n'envoyer que les fichiers neufs, ne joue pas ; et les
tuiles sont de toute façon sur le disque. wrangler fait déjà la même chose (session d'envoi, seules les empreintes que
Cloudflare n'a pas partent : le Worker d'index renvoyé après chaque famille n'envoie que son manifeste) et il est éprouvé
sur ce compte par vent.yml depuis novembre.

Échecs :
  - une famille dont un Worker dépasse la garde ou un fichier les 25 Mio n'est pas envoyée, elle seule ; le manifeste garde
    son entrée en ligne (ou ne l'a pas), le reste part, le passage finit en échec (sortie 1) ;
  - une famille dont l'envoi échoue avant qu'aucun de ses Workers ne serve la nouvelle empreinte garde son entrée en ligne ;
    si une partie de ses Workers la sert déjà, l'entrée est retirée du manifeste (ses niveaux mêleraient deux calculs) ;
  - un manifeste qui ne part pas (deux envois de deux essais) arrête le passage : les familles suivantes ne partent pas ;
  - un refus du jeton arrête tout.
"""
import argparse
import copy
import datetime as dt
import json
import os
import sys
import time

import modeles
import publier
import source_modeles

MANIFESTE = modeles.MANIFEST
# Familles d'un modèle (clés du manifeste), dans l'ordre d'envoi : les moins regardées d'abord, le vent en dernier, comme
# publier.ORDRE_ENVOI. Une famille absente de la liste part la première.
ORDRE_FAMILLES = ("sun", "sky", "clouds", "precipitation", "air", "wind")
# Le nom de Worker de chaque famille : celui de la même famille d'ICON (publier.WORKERS, le vent étant sa racine).
NOMS = {"wind": publier.WORKERS[None], **{key: name for key, name in publier.WORKERS.items() if key}}
EN_TETES_INDEX = (publier.EN_TETES_TUILES + "/manifeste.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n")


def index_worker(key):
    return f"{publier.PREFIXE}{key}-index"


def family_worker(key, layer, suffix=""):
    name = f"{publier.PREFIXE}{key}-{NOMS.get(layer, layer)}"
    return f"{name}-{suffix}" if suffix else name


def read_manifest(site, key):
    """Le manifeste préparé, ou (None, défaut en phrase)."""
    try:
        with open(os.path.join(site, key, MANIFESTE), encoding="utf-8") as source:
            return json.load(source), None
    except (OSError, ValueError) as error:
        return None, f"{key}/{MANIFESTE} illisible ({error})"


def tile_file(site, template, level, row, col, time_text=None):
    stamp = dt.datetime.strptime(time_text[:16], "%Y-%m-%dT%H:%M").strftime("%Y%m%d%H") if time_text else ""
    return os.path.join(site, *template.format(time=stamp, level=level, row=row, col=col).split("/"))


def first_tiles(level):
    """(ligne, colonne) de la première tuile de chaque Worker d'un niveau : la sienne, ou celle de chaque part."""
    parts = level.get("parts") or [{"first_row": level["first_row"]}]
    return [(part["first_row"], level["first_col"]) for part in parts]


def check_model_site(site, key):
    """Les défauts d'un site de modèle, en phrases ; liste vide s'il peut être publié. Pour chaque famille, ses premières
    et dernières heures, à chaque niveau et dans chaque part ; pour l'altitude, chaque niveau."""
    manifest, problem = read_manifest(site, key)
    if problem:
        return [problem]
    problems = []
    if manifest.get("kind") != "model" or manifest.get("key") != key:
        return [f"{key}/{MANIFESTE} : ce n'est pas le manifeste du modèle {key}"]
    layers = manifest.get("layers")
    if not isinstance(layers, dict) or not layers:
        return [f"{key} : aucune famille dans le manifeste"]
    for name, entry in layers.items():
        template, times, levels = entry.get("path"), entry.get("times"), entry.get("levels")
        if not template or not isinstance(times, list) or not times or not levels:
            problems.append(f"{key} {name} : chemin, heures ou niveaux absents")
            continue
        for time_text in sorted({times[0], times[-1]}):
            for level in levels:
                for row, col in first_tiles(level):
                    path = tile_file(site, template, level["id"], row, col, time_text)
                    if not os.path.isfile(path):
                        problems.append(f"{key} {name} : tuile absente ({os.path.relpath(path, site)})")
    height = manifest.get("height")
    if height:
        for level in height.get("levels", ()):
            for row, col in first_tiles(level):
                path = tile_file(site, height["path"], level["id"], row, col)
                if not os.path.isfile(path):
                    problems.append(f"{key} altitude : tuile absente ({os.path.relpath(path, site)})")
    return problems


def suffix_of(level, row):
    """Le suffixe du Worker qui sert la ligne [row] d'un niveau."""
    if "parts" not in level:
        return level.get("worker", "")
    for part in level["parts"]:
        if part["first_row"] <= row <= part["last_row"]:
            return part["worker"]
    raise ValueError(f"niveau {level['id']} : ligne {row} hors de ses parts")


def split_family(site, entry):
    """{suffixe: [fichiers]} d'une famille, d'après le Worker de chaque niveau ou part (chemins relatifs au site)."""
    folder = "/".join(entry["path"].split("/")[:2])  # "ifs/t"
    levels = {str(level["id"]): level for level in entry["levels"]}
    found = {}
    for relative in publier.family_files(site, folder):
        parts = relative.split("/")
        level = levels.get(parts[-2])
        if level is None:
            raise ValueError(f"{relative} : niveau absent du manifeste")
        found.setdefault(suffix_of(level, int(parts[-1].split("-")[0])), []).append(relative)
    return found


def check_sizes(site, label, files):
    """Octets d'un Worker ; ValueError au-delà de la garde ou des 25 Mio par fichier."""
    if len(files) + 2 > publier.MARGE_FICHIERS:  # + _headers et empreinte.json
        raise ValueError(f"{label} : {len(files)} fichiers, plus que la garde de {publier.MARGE_FICHIERS} sous les "
                         f"{publier.LIMITE_FICHIERS} d'un Worker ; découper ce niveau (modeles.MODELS[...].workers)")
    total = 0
    for relative in files:
        size = os.path.getsize(os.path.join(site, *relative.split("/")))
        if size > publier.LIMITE_OCTETS:
            raise ValueError(f"{label} : {relative} pèse {size} octets, plus que les 25 Mio permis par fichier")
        total += size
    return total


def with_bases(entry, bases, fingerprint):
    """L'entrée d'une famille (ou de l'altitude) avec la `base` de chaque niveau et de chaque part, et son empreinte."""
    entry = copy.deepcopy(entry)
    for level in entry["levels"]:
        if "parts" in level:
            for part in level["parts"]:
                part["base"] = bases[part["worker"]]
        else:
            level["base"] = bases[level.get("worker", "")]
    entry["fingerprint"] = fingerprint
    return entry


def bundle_family(site, envoi, key, layer, entry, suffix):
    """Range une famille dans les dossiers de ses Workers ; rend sa description. ValueError si un Worker dépasse la garde."""
    split = split_family(site, entry)
    if not split:
        raise ValueError(f"{key} {layer} : aucun fichier")
    files = sorted(f for chunk in split.values() for f in chunk)
    tiles = publier.fingerprint(site, files)
    workers, bases = [], {}
    for worker_suffix in sorted(split):
        name = family_worker(key, layer, worker_suffix)
        size = check_sizes(site, name, split[worker_suffix])
        workers.append({"worker": name, "suffix": worker_suffix, "files": split[worker_suffix], "bytes": size,
                        "base": publier.base_url(name, suffix)})
        bases[worker_suffix] = publier.base_url(name, suffix) + tiles + "/"
    for level in entry["levels"]:
        for wanted in ([p["worker"] for p in level["parts"]] if "parts" in level else [level.get("worker", "")]):
            if wanted not in bases:
                raise ValueError(f"{key} {layer} : le Worker {wanted or 'principal'} du niveau {level['id']} n'a aucun fichier")
    for worker in workers:
        target = os.path.join(envoi, worker["worker"])
        publier.write_worker(target, worker["worker"], publier.EN_TETES_TUILES)
        for relative in worker["files"]:
            publier.place_file(os.path.join(site, *relative.split("/")),
                               os.path.join(target, "public", *publier.versioned(tiles, relative).split("/")))
        worker["deployed"] = publier.deployment_fingerprint(tiles, worker["worker"], publier.EN_TETES_TUILES)
        with open(os.path.join(target, "public", publier.EMPREINTE), "w", encoding="utf-8") as out:
            json.dump({"empreinte": worker["deployed"], "tuiles": tiles}, out)
        worker["folder"] = target
        worker["files"] = len(worker["files"])
    return {"layer": layer, "label": f"{key} {NOMS.get(layer, layer)}", "fingerprint": tiles, "workers": workers,
            "entry": with_bases(entry, bases, tiles)}


def bundle_height(site, key, height, suffix):
    """(fichiers, empreinte, entrée avec ses adresses) de l'altitude du modèle, servie par le Worker d'index."""
    folder = "/".join(height["path"].split("/")[:2])  # "ifs/h"
    files = publier.family_files(site, folder)
    if not files:
        raise ValueError(f"{key} altitude : aucun fichier dans {folder}/")
    tiles = publier.fingerprint(site, files)
    base = publier.base_url(index_worker(key), suffix) + tiles + "/"
    levels = height["levels"]
    bases = {w: base for level in levels for w in ([p["worker"] for p in level["parts"]] if "parts" in level
                                                     else [level.get("worker", "")])}
    return files, tiles, with_bases(height, bases, tiles)


def write_index_worker(site, envoi, key, manifest, height_files, height_tiles):
    """Le dossier d'envoi du Worker d'index : le manifeste et l'altitude (sous son empreinte)."""
    name = index_worker(key)
    target = os.path.join(envoi, name)
    publier.write_worker(target, name, EN_TETES_INDEX)
    for relative in height_files:
        publier.place_file(os.path.join(site, *relative.split("/")),
                           os.path.join(target, "public", *publier.versioned(height_tiles, relative).split("/")))
    with open(os.path.join(target, "public", MANIFESTE), "w", encoding="utf-8") as out:
        json.dump(manifest, out, ensure_ascii=False, indent=1)
    return target


def fetch_live(key, suffix, read=publier.read_json):
    """Le manifeste en ligne du modèle, ou None (premier passage, ou injoignable)."""
    try:
        return read(publier.base_url(index_worker(key), suffix) + MANIFESTE)
    except Exception as error:
        print(f"Manifeste en ligne de {key} illisible ({type(error).__name__}) : aucune famille en ligne à garder.", flush=True)
        return None


def send_order(families):
    rank = {layer: place for place, layer in enumerate(ORDRE_FAMILLES)}
    return sorted(families, key=lambda family: rank.get(family["layer"], -1))


def print_report(families, height_files, key):
    print(f"{'Worker':<34}{'fichiers':>10}{'Mio':>10}{'garde':>8}")
    total_files = total_bytes = 0
    for family in families:
        for worker in family["workers"]:
            print(f"{worker['worker']:<34}{worker['files']:>10}{worker['bytes'] / 1048576:>10.1f}"
                  f"{'oui' if worker['files'] + 2 <= publier.MARGE_FICHIERS else 'NON':>8}")
            total_files, total_bytes = total_files + worker["files"], total_bytes + worker["bytes"]
    print(f"{index_worker(key):<34}{len(height_files) + 1:>10}{'':>10}{'oui':>8}")
    print(f"{'total':<34}{total_files + len(height_files) + 1:>10}{total_bytes / 1048576:>10.1f}", flush=True)


def starting_manifest(new, live, now):
    """Le manifeste du début de l'envoi : celui du nouveau calcul, ses familles remplacées par leur entrée en ligne (que
    leurs Workers servent encore) tant qu'elles ne sont pas envoyées, ou absentes faute d'entrée en ligne à venir."""
    current = {**copy.deepcopy(new), "layers": {}}
    online = copy.deepcopy((live or {}).get("layers") or {})
    source_modeles.future_layers({"key": new.get("key"), "layers": online}, now,
                                 log=lambda text: print(text.replace("du manifeste", "du manifeste en ligne"), flush=True))
    for layer in new["layers"]:
        if layer in online and isinstance(online[layer], dict):
            current["layers"][layer] = online[layer]
    return current


def served(worker, read):
    return publier.served_fingerprint(worker["base"], read) == worker["deployed"]


def publish(site, key, options=None, deploy=publier.wrangler_deploy, live=None, read=publier.read_json, now=None):
    """Range le modèle par Worker dans options.dossier, puis l'envoie (sauf avec options.sans_envoi). Rend 0 si tout est en
    ligne, 1 sinon. [deploy], [live], [read] et [now] servent aux essais, sans réseau."""
    options = options or argparse.Namespace(dossier="cloudflare-envoi", sans_envoi=True)
    now = now or dt.datetime.now(dt.timezone.utc)
    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        if not options.sans_envoi:
            print("CLOUDFLARE_SOUS_DOMAINE absent : les adresses des Workers sont inconnues, rien n'est envoyé.")
            return 1
        suffix = publier.SOUS_DOMAINE_ESSAI
    new, problem = read_manifest(site, key)
    if problem:
        print(problem)
        return 1
    envoi = options.dossier
    os.makedirs(envoi, exist_ok=True)
    families, refused = [], []
    for layer, entry in new["layers"].items():
        try:
            families.append(bundle_family(site, envoi, key, layer, entry, suffix))
        except ValueError as error:
            print(f"Famille {key} {layer} NON ENVOYÉE, les autres partent : {error}", flush=True)
            refused.append(layer)
    height_files, height_tiles = [], ""
    if new.get("height"):
        try:
            height_files, height_tiles, new["height"] = bundle_height(site, key, new["height"], suffix)
        except ValueError as error:
            print(f"Altitude de {key} laissée : {error}", flush=True)
            del new["height"]
    print_report(families, height_files, key)
    final = {**new, "layers": {}}
    for family in families:
        final["layers"][family["layer"]] = family["entry"]

    if options.sans_envoi:
        write_index_worker(site, envoi, key, final, height_files, height_tiles)
        print(f"Dossier d'envoi prêt, rien n'est envoyé : {envoi}")
        return 1 if refused else 0

    if live is None:
        live = fetch_live(key, suffix, read)
    current = starting_manifest(new, live, now)
    for layer in refused:
        if layer in current["layers"]:
            print(f"{key} {layer} : refusée, le manifeste garde l'entrée en ligne", flush=True)
    sent_manifest, failures, started = None, list(refused), time.time()

    def send_manifest():
        nonlocal sent_manifest
        text = json.dumps(current, sort_keys=True)
        if text == sent_manifest:
            return True
        print(f"{index_worker(key)} : envoi du manifeste ({len(current['layers'])} familles)", flush=True)
        if publier.deploy_index(deploy, write_index_worker(site, envoi, key, current, height_files, height_tiles)):
            sent_manifest = text
            return True
        return False

    try:
        for family in send_order(families):
            pending = [worker for worker in family["workers"] if not served(worker, read)]
            if not pending:
                print(f"{family['label']} : inchangée (d'après l'empreinte de ses Workers), pas renvoyée", flush=True)
            for worker in pending:
                print(f"{worker['worker']} : envoi de {worker['files']} fichiers ({worker['bytes'] / 1048576:.0f} Mio)", flush=True)
                if not deploy(worker["folder"]) and not served(worker, read):
                    break
            else:
                current["layers"][family["layer"]] = family["entry"]
                if not send_manifest():
                    print(f"Le manifeste de {key} n'a pas pu être envoyé : arrêt, les familles suivantes ne partent pas. "
                          f"Les tuiles de {family['label']} déjà envoyées répondent 404 jusqu'au passage suivant.")
                    return 1
                continue
            layer_name = family["layer"]
            failures.append(layer_name)
            if any(served(worker, read) for worker in family["workers"]):
                print(f"{family['label']} : échec après la mise en ligne d'une partie de ses Workers, retirée du manifeste "
                      "(ses niveaux mêleraient deux calculs)", flush=True)
                current["layers"].pop(layer_name, None)
            elif layer_name in current["layers"]:
                print(f"{family['label']} : échec, le manifeste garde l'entrée en ligne", flush=True)
            else:
                print(f"{family['label']} : échec, sans entrée en ligne", flush=True)
        if not current["layers"]:
            print(f"Aucune famille de {key} n'est en ligne : le manifeste n'est pas envoyé.")
            return 1
        if not send_manifest():
            print(f"Le manifeste de {key} n'a pas pu être envoyé.")
            return 1
    except publier.RefusAuthentification as error:
        print(f"Cloudflare refuse le jeton ({error}) : plus aucun envoi ; vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    print(f"Envoi de {key} terminé en {time.time() - started:.0f} s.")
    if failures:
        print(f"Manifeste en ligne, mais familles en échec (entrée d'avant gardée ou retirée) : {', '.join(failures)}")
        return 1
    print(f"Modèle {key} en ligne sur Cloudflare.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vérifie et publie un modèle fin préparé par prepare.py --seulement-modeles.")
    parser.add_argument("site", help="dossier écrit par prepare.py")
    parser.add_argument("--modele", required=True, choices=sorted(modeles.MODELS), help="la clé du modèle")
    parser.add_argument("--verifier", action="store_true", help="vérifier seulement")
    parser.add_argument("--dossier", default="cloudflare-envoi", help="où ranger les Workers à envoyer")
    parser.add_argument("--sans-envoi", action="store_true", help="ranger sans rien envoyer (essais)")
    args = parser.parse_args(argv)
    problems = check_model_site(args.site, args.modele)
    if problems:
        print(f"Le modèle {args.modele} n'est pas publiable :")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"Modèle {args.modele} vérifié : {args.site}")
    if args.verifier:
        return 0
    return publish(args.site, args.modele, args)


if __name__ == "__main__":
    sys.exit(main())
