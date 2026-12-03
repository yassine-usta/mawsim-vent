"""Publie une partie du relief (relief.py) sur Cloudflare : un Worker à fichiers statiques, `mawsim-relief` pour la première,
`mawsim-relief-2`, `-3`... pour les suivantes.

    python relief_publier.py PLAN NUMERO TUILES [--dossier ENVOI] [--sans-envoi]

Le relief est fait une fois (relief.yml, lancé à la main), pas à chaque calcul d'ICON : ses Workers ne bougent plus ensuite, et leur
adresse n'est dans l'index que par l'entrée fixe `layers.relief` que `publier.py` (add_relief) écrit à partir du manifeste.

Chaque partie a son Worker, de même nature que ceux des familles (publier.py) : fichiers statiques seuls, garde de
MARGE_FICHIERS, empreinte.json (une partie dont le Worker sert déjà la même empreinte n'est pas renvoyée). La première partie sert en
plus `relief.json`, le manifeste que l'app lit pour savoir quelle partie porte quelle tuile : elle est publiée EN DERNIER (le
workflow lance les autres parties d'abord), pour que le manifeste ne cite jamais un Worker qui n'existe pas encore.
"""
import argparse
import json
import os
import sys

import publier
import relief

EN_TETES = ("/*\n  ! Cache-Control\n  Cache-Control: public, max-age=86400\n"
            "/relief.json\n  ! Cache-Control\n  Cache-Control: public, max-age=300\n")


def tile_files(tiles):
    """Les tuiles du dossier [tiles], en chemins relatifs (barres obliques) "z/x/y.png", dans un ordre fixe."""
    found = []
    for directory, _, names in os.walk(tiles):
        for name in names:
            if name.endswith(".png"):
                found.append(os.path.relpath(os.path.join(directory, name), tiles).replace(os.sep, "/"))
    return sorted(found)


def check_tiles(part, tiles, files):
    """Les défauts d'une partie en phrases ; liste vide si elle peut être publiée : le bon nombre de tuiles, chacune dans la partie."""
    problems = []
    if len(files) > part["tiles"]:
        problems.append(f"{len(files)} tuiles, le plan en annonce {part['tiles']} : une tuile hors du plan")
    for name in files:
        try:
            z, x, y = (int(piece) for piece in name[:-4].split("/"))
        except ValueError:
            problems.append(f"{name} : chemin inattendu")
            continue
        if not relief.in_part(part, z, x, y):
            problems.append(f"{name} : tuile hors de la partie {part['number']}")
        if len(problems) > 5:
            break
    return problems


def stage(plan, part, tiles, envoi, suffix, built=None):
    """Range la partie dans `envoi/<Worker>/public/` (liens durs ou copies) avec son wrangler.json, son empreinte, et pour la première
    partie le manifeste. Rend (dossier du Worker, fichiers, octets, empreinte de ce que le Worker doit servir). Lève ValueError au-delà
    de la marge de fichiers ou de la limite de taille, avant tout envoi."""
    files = tile_files(tiles)
    manifest = part["number"] == 1
    if len(files) + 2 + (1 if manifest else 0) > publier.MARGE_FICHIERS:  # + _headers, empreinte.json, relief.json
        raise ValueError(f"{len(files)} fichiers, plus que la marge de {publier.MARGE_FICHIERS} sous les {publier.LIMITE_FICHIERS} d'un Worker")
    total = 0
    for name in files:
        size = os.path.getsize(os.path.join(tiles, *name.split("/")))
        if size > publier.LIMITE_OCTETS:
            raise ValueError(f"{name} pèse {size} octets, plus que les 25 Mio permis par fichier")
        total += size
    folder = os.path.join(envoi, part["worker"])
    publier.write_worker(folder, part["worker"], EN_TETES)
    for name in files:
        publier.place_file(os.path.join(tiles, *name.split("/")), os.path.join(folder, "public", *name.split("/")))
    fingerprint = publier.fingerprint(tiles, files)
    if manifest:
        text = json.dumps(relief.manifest(plan, suffix, built), ensure_ascii=False, indent=1)
        with open(os.path.join(folder, "public", relief.MANIFEST), "w", encoding="utf-8") as out:
            out.write(text)
        fingerprint = publier.hashlib.sha256((fingerprint + text).encode()).hexdigest()[:32]
    deployed = publier.deployment_fingerprint(fingerprint, part["worker"], EN_TETES)
    with open(os.path.join(folder, "public", publier.EMPREINTE), "w", encoding="utf-8") as out:
        json.dump({"empreinte": deployed, "tuiles": fingerprint, "ecart": len(files) - part["tiles"]}, out)
    return folder, len(files), total, deployed


def publish(plan, part, tiles, envoi, suffix, sans_envoi=False, deploy=publier.wrangler_deploy, read=publier.read_json, built=None):
    """Vérifie, range, puis envoie (sauf [sans_envoi]) la partie. Rend 0 si le Worker est en ligne (ou prêt), 1 sinon."""
    problems = check_tiles(part, tiles, tile_files(tiles))
    if problems:
        print(f"La partie {part['number']} n'est pas publiable :")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    try:
        folder, count, size, deployed = stage(plan, part, tiles, envoi, suffix, built)
    except ValueError as error:
        print(f"La partie {part['number']} ne tient pas dans les limites de Cloudflare : {error}")
        return 1
    print(f"{part['worker']} : {count} fichiers, {size / 1048576:.0f} Mio.", flush=True)
    if count < part["tiles"]:
        # Une tuile du plan n'a pas de terre à la fabrication (les polygones ou la règle ont bougé d'un passage à l'autre) : dans la zone de
        # la partie une tuile absente est de la mer, la partie reste publiable. L'écart est dit ici, et dans son empreinte.json ("ecart").
        print(f"  ATTENTION : {part['tiles'] - count} tuile(s) de moins que le plan ({part['tiles']}) : sans terre à la fabrication, elles seront de la mer.", flush=True)
    if sans_envoi:
        print(f"Dossier d'envoi prêt, rien n'est envoyé : {folder}")
        return 0
    if publier.served_fingerprint(relief.base_url(part["worker"], suffix), read) == deployed:
        print(f"{part['worker']} : inchangé (d'après l'empreinte qu'il sert), pas renvoyé")
        return 0
    try:
        if not deploy(folder):
            print(f"{part['worker']} n'a pas pu être envoyé.")
            return 1
    except publier.RefusAuthentification:
        print("Cloudflare refuse le jeton : rien n'est envoyé. Vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    print(f"{part['worker']} est en ligne.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publie une partie du relief sur Cloudflare.")
    parser.add_argument("plan")
    parser.add_argument("numero", type=int)
    parser.add_argument("tuiles", help="dossier z/x/y.png écrit par relief.py fabriquer")
    parser.add_argument("--dossier", default="cloudflare-envoi-relief")
    parser.add_argument("--sans-envoi", action="store_true")
    args = parser.parse_args(argv)
    plan = relief.load_plan(args.plan)
    part = next((p for p in plan["parts"] if p["number"] == args.numero), None)
    if part is None:
        print(f"pas de partie {args.numero} dans {args.plan}")
        return 1
    suffix = os.environ.get("CLOUDFLARE_SOUS_DOMAINE", "").strip().strip("/")
    if not suffix:
        if not args.sans_envoi:
            print("CLOUDFLARE_SOUS_DOMAINE absent : les adresses des Workers sont inconnues, rien n'est envoyé.")
            return 1
        suffix = publier.SOUS_DOMAINE_ESSAI
    return publish(plan, part, args.tuiles, args.dossier, suffix, args.sans_envoi)


if __name__ == "__main__":
    sys.exit(main())
