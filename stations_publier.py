"""Publie le site de `stations.py` sur Cloudflare : un seul Worker à fichiers statiques, `mawsim-stations`.

    python stations_publier.py SITE [--dossier ENVOI] [--sans-envoi]

C'est un passage à part de celui des tuiles (`publier.py`), pour deux raisons :

  - Les relevés changent à chaque heure, sans rapport avec les calculs d'ICON (quatre par jour). Le passage qui les
    publie est léger (une douzaine de petits fichiers lus chez le DWD, quelques secondes de décodage, un seul Worker
    renvoyé) et peut tourner toutes les demi-heures sans refaire les tuiles.
  - Sur GitHub Pages, c'est impossible : chaque mise en ligne y remplace tout le site. Publier les relevés toutes les
    demi-heures obligerait à renvoyer à chaque fois les 800 Mo de tuiles (et GitHub limite à une dizaine le nombre de
    mises en ligne par heure), ou à effacer les tuiles à chaque passage. Sur Cloudflare, chaque Worker est indépendant :
    renvoyer `mawsim-stations` ne touche à aucun autre.

L'index des tuiles (`mawsim-index`) n'est pas renvoyé ici : son entrée `layers.stations` (adresse du Worker) est écrite par
`publier.py` (add_stations), qui la reprend à chaque passage d'ICON tant que le Worker répond. Tout le reste (date, cases
présentes, chemins) est dans `latest.json`, publié avec les relevés.

Le Worker est de même nature que ceux des familles de tuiles (voir publier.py) : fichiers statiques seuls, adresse
`https://mawsim-stations.<sous-domaine du compte>.workers.dev/`, rien de propre au compte écrit dans ce dépôt. wrangler
est celui que fige `cloudflare/package-lock.json` ; le jeton se lit dans CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.
Les sorties de wrangler sont réduites et les adresses électroniques masquées, comme pour les tuiles : les journaux
d'Actions de ce dépôt sont publics.
"""
import argparse
import json
import os
import sys

import publier

WORKER = publier.STATIONS_WORKER
# Les relevés se renouvellent chaque demi-heure : cinq minutes de cache pour les fichiers, une pour le manifeste.
EN_TETES = ("/*\n  ! Cache-Control\n  Cache-Control: public, max-age=300\n"
            "/latest.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n")
# Un passage qui ne porte presque aucune station est un passage cassé (le DWD n'a rien donné, le décodage a échoué) :
# on garde en ligne ce qui y est plutôt que de le remplacer par un monde vide.
STATIONS_MINIMUM = 1000
CHAMPS_MANIFESTE = ("version", "generated", "path", "stations", "cells", "source")


def lire_manifeste(site):
    """(manifeste, défaut en phrase)."""
    try:
        with open(os.path.join(site, "latest.json"), encoding="utf-8") as source:
            return json.load(source), None
    except (OSError, ValueError) as error:
        return None, f"latest.json illisible ({error})"


def verifier(site):
    """Les défauts du site en phrases ; liste vide s'il peut être publié. Contrôle le manifeste, le nombre de stations, et
    que chaque case annoncée a son fichier."""
    manifeste, defaut = lire_manifeste(site)
    if defaut:
        return [defaut]
    problemes = [f"latest.json : champ {nom} absent" for nom in CHAMPS_MANIFESTE if nom not in manifeste]
    if problemes:
        return problemes
    if manifeste["stations"] < STATIONS_MINIMUM:
        problemes.append(f"{manifeste['stations']} stations seulement (au moins {STATIONS_MINIMUM} attendues)")
    for case in manifeste["cells"]:
        if not os.path.isfile(os.path.join(site, "dernier", f"{case}.json")):
            problemes.append(f"case {case} annoncée sans fichier")
            if len(problemes) > 5:
                break
    return problemes


def fichiers(site):
    """Les fichiers du site en chemins relatifs (barres obliques), dans un ordre fixe."""
    found = []
    for dossier, _, noms in os.walk(site):
        for nom in noms:
            found.append(os.path.relpath(os.path.join(dossier, nom), site).replace(os.sep, "/"))
    return sorted(found)


def ranger(site, envoi):
    """Range le site dans le dossier du Worker (`envoi/mawsim-stations/public/`, liens durs ou copies) avec son wrangler.json.
    Rend (dossier du Worker, nombre de fichiers, octets). Lève ValueError au-delà de la marge de fichiers ou de la limite de
    taille de Cloudflare, avant tout envoi."""
    liste = fichiers(site)
    if len(liste) + 1 > publier.MARGE_FICHIERS:  # + _headers
        raise ValueError(f"{len(liste)} fichiers, plus que la marge de {publier.MARGE_FICHIERS} sous les "
                         f"{publier.LIMITE_FICHIERS} d'un Worker : passer à des cases plus grandes")
    octets = 0
    for relatif in liste:
        taille = os.path.getsize(os.path.join(site, *relatif.split("/")))
        if taille > publier.LIMITE_OCTETS:
            raise ValueError(f"{relatif} pèse {taille} octets, plus que les 25 Mio permis par fichier")
        octets += taille
    dossier = os.path.join(envoi, WORKER)
    publier.write_worker(dossier, WORKER, EN_TETES)
    for relatif in liste:
        publier.place_file(os.path.join(site, *relatif.split("/")), os.path.join(dossier, "public", *relatif.split("/")))
    return dossier, len(liste), octets


def publier_stations(site, envoi, sans_envoi=False, deploy=publier.wrangler_deploy):
    """Vérifie, range, puis envoie (sauf [sans_envoi]). Rend 0 si le Worker est en ligne (ou prêt), 1 sinon."""
    problemes = verifier(site)
    if problemes:
        print("Le site des stations n'est pas publiable :")
        for probleme in problemes:
            print(f"  - {probleme}")
        return 1
    try:
        dossier, nombre, octets = ranger(site, envoi)
    except ValueError as error:
        print(f"Le site des stations ne tient pas dans les limites de Cloudflare : {error}")
        return 1
    print(f"{WORKER} : {nombre} fichiers, {octets / 1048576:.2f} Mio.", flush=True)
    if sans_envoi:
        print(f"Dossier d'envoi prêt, rien n'est envoyé : {dossier}")
        return 0
    try:
        if not deploy(dossier):
            print(f"{WORKER} n'a pas pu être envoyé : l'app lit encore les relevés d'avant.")
            return 1
    except publier.RefusAuthentification:
        print("Cloudflare refuse le jeton : rien n'est envoyé. Vérifier CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID.")
        return 1
    print(f"{WORKER} est en ligne.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publie les relevés des stations sur Cloudflare (Worker mawsim-stations).")
    parser.add_argument("site", help="dossier écrit par stations.py")
    parser.add_argument("--dossier", default="cloudflare-envoi-stations", help="où ranger le Worker à envoyer")
    parser.add_argument("--sans-envoi", action="store_true", help="ranger sans rien envoyer (essais)")
    args = parser.parse_args(argv)
    return publier_stations(args.site, args.dossier, args.sans_envoi)


if __name__ == "__main__":
    sys.exit(main())
