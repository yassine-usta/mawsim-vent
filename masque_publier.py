"""Publie le masque de la mer (masque.py) sur Cloudflare : un Worker à fichiers statiques, mawsim-masque.

    python masque_publier.py TUILES [--dossier ENVOI] [--sans-envoi]

Le masque est fait une fois (masque.yml, lancé à la main), pas à chaque calcul d'ICON : son Worker ne bouge plus ensuite, et son adresse
n'est dans l'index que par l'entrée fixe `layers.seamask` que `publier.py` (add_seamask) écrit quand le manifeste répond.

TUILES est le dossier de `masque.py fabriquer` : les tuiles z/x/y.png de tous les niveaux et le manifeste masque.json, dont les adresses
sont relatives (l'app les lit sous l'adresse du Worker que donne l'index). Avant tout envoi, la partie est vérifiée : chaque tuile est d'un
niveau du manifeste (son zoom, son centre dans ses bornes), chaque niveau a le compte que dit le manifeste, la racine est là, le tout tient
dans la garde de fichiers de publier.py et sous 25 Mio par fichier. Le Worker sert aussi empreinte.json : un Worker qui sert déjà la même
empreinte n'est pas renvoyé. La date de fabrication du manifeste (built) n'entre pas dans l'empreinte : refaire le masque à l'identique
n'envoie rien.
"""
import argparse
import hashlib
import json
import os
import sys

import masque
import publier
import relief

EN_TETES = ("/*\n  ! Cache-Control\n  Cache-Control: public, max-age=86400\n"
            f"/{masque.MANIFEST}\n  ! Cache-Control\n  Cache-Control: public, max-age=300\n")


def tile_files(tiles):
    """Les tuiles du dossier, en chemins relatifs "z/x/y.png", dans un ordre fixe."""
    found = []
    for directory, _, names in os.walk(tiles):
        for name in names:
            if name.endswith(".png"):
                found.append(os.path.relpath(os.path.join(directory, name), tiles).replace(os.sep, "/"))
    return sorted(found)


def read_manifest(tiles):
    with open(os.path.join(tiles, masque.MANIFEST), encoding="utf-8") as source:
        return json.load(source)


def check(manifest, files):
    """Les défauts du masque en phrases ; liste vide s'il peut être publié."""
    if manifest.get("kind") != masque.KIND or manifest.get("version") != masque.MANIFEST_VERSION or not manifest.get("levels"):
        return ["manifeste illisible (genre, version ou niveaux)"]
    levels = {lvl["zoom"]: lvl for lvl in manifest["levels"]}
    counts, problems = {}, []
    for name in files:
        try:
            z, x, y = (int(piece) for piece in name[:-4].split("/"))
        except ValueError:
            problems.append(f"{name} : chemin inattendu")
            continue
        lvl = levels.get(z)
        if lvl is None or not relief.in_bounds(lvl["bounds"], z, x, y):
            problems.append(f"{name} : hors des niveaux du manifeste")
            continue
        counts[z] = counts.get(z, 0) + 1
    for z, lvl in sorted(levels.items()):
        if counts.get(z, 0) != lvl["tiles"]:
            problems.append(f"niveau {lvl['id']} : {counts.get(z, 0)} tuiles, le manifeste en annonce {lvl['tiles']}")
    if "0/0/0.png" not in files:
        problems.append("la racine (0/0/0.png) manque : une tuile absente n'aurait plus de niveau plus large")
    return problems[:8]


def fingerprint(tiles, files, manifest):
    """L'empreinte des tuiles et du manifeste sans sa date : même masque, même empreinte."""
    stable = {key: value for key, value in manifest.items() if key != "built"}
    text = json.dumps(stable, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256((publier.fingerprint(tiles, files) + text).encode()).hexdigest()[:32]


def stage(tiles, envoi):
    """Range le masque dans `envoi/mawsim-masque/public/` (liens durs ou copies) avec son wrangler.json, son manifeste et son empreinte.
    Rend (dossier du Worker, fichiers, octets, empreinte de ce que le Worker doit servir). Lève ValueError au-delà de la marge de fichiers
    ou de la limite de taille, avant tout envoi."""
    files = tile_files(tiles)
    manifest = read_manifest(tiles)
    if len(files) + 3 > publier.MARGE_FICHIERS:  # + masque.json, _headers, empreinte.json
        raise ValueError(f"{len(files)} fichiers, plus que la marge de {publier.MARGE_FICHIERS} sous les {publier.LIMITE_FICHIERS} d'un Worker")
    total = 0
    for name in files + [masque.MANIFEST]:
        size = os.path.getsize(os.path.join(tiles, *name.split("/")))
        if size > publier.LIMITE_OCTETS:
            raise ValueError(f"{name} pèse {size} octets, plus que les 25 Mio permis par fichier")
        total += size
    folder = os.path.join(envoi, masque.WORKER)
    publier.write_worker(folder, masque.WORKER, EN_TETES)
    for name in files + [masque.MANIFEST]:
        publier.place_file(os.path.join(tiles, *name.split("/")), os.path.join(folder, "public", *name.split("/")))
    stable = fingerprint(tiles, files, manifest)
    deployed = publier.deployment_fingerprint(stable, masque.WORKER, EN_TETES)
    with open(os.path.join(folder, "public", publier.EMPREINTE), "w", encoding="utf-8") as out:
        json.dump({"empreinte": deployed, "tuiles": stable, "fichiers": len(files)}, out)
    return folder, len(files), total, deployed


def publish(tiles, envoi, suffix, sans_envoi=False, deploy=publier.wrangler_deploy, read=publier.read_json):
    """Vérifie, range, puis envoie (sauf [sans_envoi]) le masque. Rend 0 si le Worker est en ligne (ou prêt), 1 sinon."""
    try:
        manifest = read_manifest(tiles)
    except (OSError, ValueError) as error:
        print(f"Le masque n'est pas publiable : manifeste absent ou illisible ({error}).")
        return 1
    problems = check(manifest, tile_files(tiles))
    if problems:
        print("Le masque n'est pas publiable :")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    try:
        folder, count, size, deployed = stage(tiles, envoi)
    except ValueError as error:
        print(f"Le masque ne tient pas dans les limites de Cloudflare : {error}")
        return 1
    print(f"{masque.WORKER} : {count} tuiles et le manifeste, {size / 1048576:.0f} Mio.", flush=True)
    if sans_envoi:
        print(f"Dossier d'envoi prêt, rien n'est envoyé : {folder}")
        return 0
    if publier.served_fingerprint(publier.base_url(masque.WORKER, suffix), read) == deployed:
        print(f"{masque.WORKER} : inchangé (d'après l'empreinte qu'il sert), pas renvoyé")
        return 0
    try:
        if not deploy(folder):
            print(f"{masque.WORKER} n'a pas pu être envoyé.")
            return 1
    except publier.RefusAuthentification:
        print("Cloudflare refuse le jeton : rien n'est envoyé. Vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    print(f"{masque.WORKER} est en ligne.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publie le masque de la mer sur Cloudflare.")
    parser.add_argument("tuiles", help="dossier z/x/y.png et masque.json écrit par masque.py fabriquer")
    parser.add_argument("--dossier", default="cloudflare-envoi-masque")
    parser.add_argument("--sans-envoi", action="store_true")
    args = parser.parse_args(argv)
    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        if not args.sans_envoi:
            print("CLOUDFLARE_SOUS_DOMAINE absent : l'adresse du Worker est inconnue, rien n'est envoyé.")
            return 1
        suffix = publier.SOUS_DOMAINE_ESSAI
    return publish(args.tuiles, args.dossier, suffix, args.sans_envoi)


if __name__ == "__main__":
    sys.exit(main())
