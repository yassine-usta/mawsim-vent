"""Les relevés des stations du monde, pour la carte de Mawsim : lit les SYNOP du service météo allemand (DWD), les décode,
garde 24 heures par station et écrit un petit site de fichiers JSON que publie `stations_publier.py`.

    python stations.py SORTIE [--etat DOSSIER] [--cache DOSSIER] [--repartir]

Un passage est léger : il ne lit que les fichiers du DWD apparus depuis le passage d'avant (une douzaine de fichiers de
BUFR et autant de bulletins en clair par heure, 1 Mo environ), les ajoute à l'état gardé dans --etat (tout ce qui a été
décodé sur les 24 dernières heures) et réécrit le site. Sans état (premier passage, état perdu ou vieux de plus de 22 h),
il relit les 24 heures du dossier du DWD (500 fichiers, 23 Mo).

Ce qui est écrit dans SORTIE (voir `couloirs/format-stations-a5.md` pour le détail à l'usage de l'app) :

    latest.json          le manifeste : date, nombre de stations, liste des cases, gabarits des chemins, mention de source
    dernier/N35E005.json les stations d'une case de 5 degrés (sud-ouest à 35 N, 5 E) : position, nom et dernier relevé
    serie/60715.json     les relevés des 24 dernières heures d'une station, en colonnes

Mention de source (licence CC BY 4.0 du DWD) : "Source : Deutscher Wetterdienst" ; les données sont décodées et mises en
forme par Mawsim, ce que dit le texte "Based on data from Deutscher Wetterdienst" demandé par le DWD pour les données
modifiées.
"""
import argparse
import datetime as dt
import gzip
import json
import math
import os
import shutil
import sys
import time

import stations_catalogue
import synop_bufr
import synop_dwd
import synop_tac

VERSION = 1
FENETRE = dt.timedelta(hours=24)
CASE = 5  # degrés de côté des cases de `dernier/`
# Le plus vieux état qu'on prolonge : au-delà, des fichiers du DWD ont disparu entre-temps (il n'en garde que 24 h).
ETAT_MAXIMUM = dt.timedelta(hours=22)
RECOUVREMENT = dt.timedelta(minutes=12)  # on relit les derniers fichiers du passage d'avant : la fusion est idempotente
AVANCE_MAXIMALE = dt.timedelta(minutes=30)  # un relevé daté plus tard que ça dans le futur est une erreur
SOURCE = "Source : Deutscher Wetterdienst"
NOTE_SOURCE = ("Relevés SYNOP du Deutscher Wetterdienst (licence CC BY 4.0), décodés et mis en forme par Mawsim : "
               "Based on data from Deutscher Wetterdienst, values converted and regrouped.")
LICENCE = "https://creativecommons.org/licenses/by/4.0/"
# Les grandeurs d'un relevé, dans l'ordre des colonnes de `serie/`, avec leur nombre de décimales (None : entier).
CHAMPS = (("t", 1), ("td", 1), ("rh", None), ("slp", 1), ("sp", 1), ("dp3", 1), ("ws", 1), ("wd", None), ("wg", 1),
          ("wgp", None), ("cc", None), ("vis", None), ("ww", None), ("pr", 1), ("prp", None))
MESURES = tuple(nom for nom, _ in CHAMPS if nom not in ("wgp", "prp"))  # un relevé sans aucune de ces valeurs est écarté
NOMS_INM = {identifiant: nom for identifiant, nom, _, _ in stations_catalogue.TUNISIE}
COLONNES = ["time"] + [nom for nom, _ in CHAMPS] + ["src"]


def heure_texte(moment):
    return moment.strftime("%Y-%m-%dT%H:%MZ")


def heure_lue(texte):
    return dt.datetime.strptime(texte, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)


def case(latitude, longitude):
    """Le nom de la case de 5 degrés qui contient le point : coin sud-ouest, "N35E005" (S et W au sud et à l'ouest du 0)."""
    latitude = min(max(latitude, -90.0), 89.999)
    longitude = (longitude + 180.0) % 360.0 - 180.0
    south = math.floor(latitude / CASE) * CASE
    west = math.floor(longitude / CASE) * CASE
    return f"{'N' if south >= 0 else 'S'}{abs(south):02d}{'E' if west >= 0 else 'W'}{abs(west):03d}"


def arrondir(nom, valeur):
    if valeur is None:
        return None
    decimales = dict(CHAMPS)[nom]
    return int(round(valeur)) if decimales is None else round(float(valeur), decimales)


def a_une_mesure(releve):
    return any(releve.get(nom) is not None for nom in MESURES)


def fusionner(ancien, nouveau):
    """Deux relevés de la même station à la même heure : le BUFR l'emporte sur le clair (valeur par valeur), et entre deux
    relevés de même sorte le plus récent. Une valeur absente d'un côté vient de l'autre. Rend le relevé fusionné."""
    rang = {"b": 2, "c": 1}
    garder_ancien = rang.get(ancien.get("src", "c"), 0) > rang.get(nouveau.get("src", "c"), 0)
    premier, second = (ancien, nouveau) if garder_ancien else (nouveau, ancien)
    fusion = dict(second)
    for nom, valeur in premier.items():
        if valeur is not None or nom not in fusion:
            fusion[nom] = valeur
    sources = {ancien.get("src", "c"), nouveau.get("src", "c")}
    fusion["src"] = "".join(sorted(sources))  # "b", "c" ou "bc"
    return fusion


class Jeu:
    """Tout ce que le passage sait : les stations (nom, position) et leurs relevés des 24 dernières heures."""

    def __init__(self):
        self.stations = {}  # id -> {"name", "lat", "lon", "elev"}
        self.releves = {}  # id -> {heure texte -> relevé (champs, "src")}
        self.bruts = {}  # id -> (heure texte, message en clair du dernier relevé)
        self.limite = None  # date de mise en ligne du dernier fichier du DWD lu

    def ajouter(self, relevés, maintenant):
        """Ajoute des relevés décodés. Rend (ajoutés, écartés) : un relevé hors de la fenêtre, sans valeur ou sans heure est écarté."""
        ajoutes = ecartes = 0
        for releve in relevés:
            moment = releve.get("time")
            if (moment is None or moment < maintenant - FENETRE or moment > maintenant + AVANCE_MAXIMALE
                    or not a_une_mesure(releve) or not releve.get("id")):
                ecartes += 1
                continue
            identifiant = releve["id"]
            if releve.get("lat") is not None and releve.get("lon") is not None:
                self.stations[identifiant] = {"name": releve.get("name"), "lat": releve["lat"], "lon": releve["lon"],
                                              "elev": releve.get("elev")}
            cle = heure_texte(moment)
            valeurs = {nom: arrondir(nom, releve.get(nom)) for nom, _ in CHAMPS}
            valeurs["src"] = releve.get("src", "c")
            serie = self.releves.setdefault(identifiant, {})
            serie[cle] = fusionner(serie[cle], valeurs) if cle in serie else valeurs
            brut = releve.get("raw")
            if brut and (identifiant not in self.bruts or cle >= self.bruts[identifiant][0]):
                self.bruts[identifiant] = (cle, brut)
            ajoutes += 1
        return ajoutes, ecartes

    def elaguer(self, maintenant):
        """Retire les relevés de plus de 24 heures et les stations qui n'en ont plus."""
        limite = heure_texte(maintenant - FENETRE)
        for identifiant in list(self.releves):
            serie = {cle: valeurs for cle, valeurs in self.releves[identifiant].items() if cle >= limite}
            if serie:
                self.releves[identifiant] = serie
            else:
                del self.releves[identifiant]
                self.stations.pop(identifiant, None)
                self.bruts.pop(identifiant, None)

    def vers_etat(self):
        return {"version": VERSION, "limite": heure_texte(self.limite) if self.limite else None,
                "stations": self.stations, "bruts": self.bruts,
                "releves": {identifiant: [[cle] + [valeurs.get(nom) for nom, _ in CHAMPS] + [valeurs["src"]]
                                          for cle, valeurs in sorted(serie.items())]
                            for identifiant, serie in self.releves.items()}}

    @classmethod
    def depuis_etat(cls, etat):
        jeu = cls()
        jeu.limite = heure_lue(etat["limite"]) if etat.get("limite") else None
        jeu.stations = etat.get("stations", {})
        jeu.bruts = {identifiant: tuple(valeur) for identifiant, valeur in etat.get("bruts", {}).items()}
        for identifiant, lignes in etat.get("releves", {}).items():
            jeu.releves[identifiant] = {ligne[0]: {**{nom: ligne[1 + index] for index, (nom, _) in enumerate(CHAMPS)},
                                                   "src": ligne[-1]} for ligne in lignes}
        return jeu


def charger_etat(dossier):
    """Le jeu gardé dans [dossier], ou un jeu vide si l'état manque, est illisible ou d'une autre version."""
    chemin = os.path.join(dossier, "etat.json.gz") if dossier else None
    if chemin and os.path.isfile(chemin):
        try:
            with gzip.open(chemin, "rt", encoding="utf-8") as source:
                etat = json.load(source)
            if etat.get("version") == VERSION:
                return Jeu.depuis_etat(etat)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            print("État illisible : on repart des 24 heures du DWD.", flush=True)
    return Jeu()


def ecrire_etat(jeu, dossier):
    os.makedirs(dossier, exist_ok=True)
    chemin = os.path.join(dossier, "etat.json.gz")
    with gzip.open(chemin + ".tmp", "wt", encoding="utf-8") as out:
        json.dump(jeu.vers_etat(), out, ensure_ascii=False, separators=(",", ":"))
    os.replace(chemin + ".tmp", chemin)


def ecrire_json(chemin, contenu):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    with open(chemin, "w", encoding="utf-8", newline="\n") as out:
        json.dump(contenu, out, ensure_ascii=False, separators=(",", ":"))
    return os.path.getsize(chemin)


def sans_vide(dictionnaire):
    return {nom: valeur for nom, valeur in dictionnaire.items() if valeur is not None}


ECART_CATALOGUE_KM = 5.0  # au-delà, la position du message et celle du catalogue ne sont pas la même station


def distance_km(a, b):
    """Distance approchée en kilomètres entre deux points {"lat", "lon"} (assez juste sous 100 km pour décider de 5 km)."""
    return 111.2 * math.hypot(a["lat"] - b["lat"], (a["lon"] - b["lon"]) * math.cos(math.radians(a["lat"])))


def rythme(serie):
    """Les minutes entre les deux derniers relevés d'une station (son rythme : 60 pour un relevé horaire, 180 pour un relevé toutes
    les trois heures), ou None si elle n'en a qu'un. Dit à l'app à partir de quand un relevé est vieux pour cette station."""
    cles = sorted(serie)[-2:]
    if len(cles) < 2:
        return None
    return int((heure_lue(cles[1]) - heure_lue(cles[0])).total_seconds() // 60)


def ecrire_site(jeu, catalogue, sortie, maintenant):
    """Écrit `latest.json`, `dernier/` et `serie/` dans [sortie]. Rend le bilan : stations écrites, sans position, cases,
    relevés, poids."""
    generated = heure_texte(maintenant)
    for ancien in ("dernier", "serie"):  # un site refait de zéro : pas de fichier d'une station disparue depuis le passage d'avant
        shutil.rmtree(os.path.join(sortie, ancien), ignore_errors=True)
    cases, ecrites, sans_position, releves, poids = {}, 0, [], 0, 0
    for identifiant, serie in sorted(jeu.releves.items()):
        meta = jeu.stations.get(identifiant)
        connue = catalogue.get(identifiant)
        if meta is None and connue:
            meta = {"name": connue["name"], "lat": connue["lat"], "lon": connue["lon"], "elev": connue["elev"]}
        elif meta is not None and connue and distance_km(meta, connue) > ECART_CATALOGUE_KM:
            connue = None  # le numéro désigne une autre station dans le catalogue (numéro réattribué) : ni son nom ni son code OACI
        if meta is None:
            sans_position.append(identifiant)
            continue
        nom = meta.get("name") or (connue or {}).get("name")
        if identifiant in NOMS_INM:
            nom = NOMS_INM[identifiant]  # les noms propres de l'INM l'emportent sur ceux, tronqués ou abrégés, des messages et de NOAA
        nom = stations_catalogue.joli_nom(nom)
        lignes = [[cle] + [valeurs.get(champ) for champ, _ in CHAMPS] + [valeurs["src"]] for cle, valeurs in sorted(serie.items())]
        poids += ecrire_json(os.path.join(sortie, "serie", f"{identifiant}.json"),
                             {"version": VERSION, "id": identifiant, "generated": generated, "cols": COLONNES, "rows": lignes})
        dernier_cle = max(serie)
        dernier = serie[dernier_cle]
        entree = {"id": identifiant, "name": nom, "lat": round(meta["lat"], 4), "lon": round(meta["lon"], 4),
                  "elev": meta.get("elev") if meta.get("elev") is not None else (connue or {}).get("elev"),
                  "icao": (connue or {}).get("icao"), "time": dernier_cle, "n": len(serie), "step": rythme(serie)}
        entree.update(sans_vide({champ: dernier.get(champ) for champ, _ in CHAMPS}))
        if dernier.get("pr") is None:
            # La pluie n'est écrite qu'aux heures de synthèse (cumul de 3 ou de 6 heures) : un relevé horaire plus récent n'en
            # a pas. On reprend le dernier cumul de moins de 6 heures, avec l'heure de son relevé ("prt").
            limite = heure_texte(heure_lue(dernier_cle) - dt.timedelta(hours=6))
            for cle in sorted(serie, reverse=True):
                if cle < limite:
                    break
                if serie[cle].get("pr") is not None:
                    entree.update({"pr": serie[cle]["pr"], "prp": serie[cle].get("prp"), "prt": cle})
                    break
        brut = jeu.bruts.get(identifiant)
        if brut and brut[0] == dernier_cle:
            entree["raw"] = brut[1]
        entree["src"] = dernier["src"]
        cases.setdefault(case(meta["lat"], meta["lon"]), []).append(sans_vide(entree))
        ecrites += 1
        releves += len(serie)
    for nom, liste in cases.items():
        poids += ecrire_json(os.path.join(sortie, "dernier", f"{nom}.json"),
                             {"version": VERSION, "cell": nom, "generated": generated, "stations": liste})
    plus_recent = max((entree["time"] for liste in cases.values() for entree in liste), default=None)
    manifeste = {
        "version": VERSION, "generated": generated, "newest": plus_recent,
        "source": SOURCE, "source_note": NOTE_SOURCE, "license": "CC BY 4.0", "license_url": LICENCE,
        "window_hours": int(FENETRE.total_seconds() // 3600), "cell_degrees": CASE,
        "files_until": heure_texte(jeu.limite) if jeu.limite else None,
        "path": {"cell": "dernier/{cell}.json", "series": "serie/{id}.json"},
        "columns": COLONNES, "stations": ecrites, "observations": releves, "cells": sorted(cases),
    }
    poids += ecrire_json(os.path.join(sortie, "latest.json"), manifeste)
    return {"stations": ecrites, "sans_position": sans_position, "cases": len(cases), "releves": releves, "octets": poids,
            "fichiers": ecrites + len(cases) + 1}


def lire_fichiers(fichiers, jeu, maintenant, cache, lire=synop_dwd._lire_octets, pause=synop_dwd.PAUSE):
    """Télécharge, décode et ajoute les fichiers du DWD à [jeu]. Rend le bilan (comptes) ; avance jeu.limite jusqu'au dernier
    fichier lu, sans passer au-dessus d'un fichier qui n'a pas pu être téléchargé (il sera relu au passage suivant)."""
    bilan = {"fichiers": 0, "echecs": 0, "bufr": {}, "clair": {}, "releves": 0, "ajoutes": 0, "ecartes": 0}
    premier_echec = None
    for fichier in fichiers:
        data = synop_dwd.telecharger(fichier, cache, lire, pause=pause)
        if data is None:
            bilan["echecs"] += 1
            premier_echec = premier_echec or fichier.mtime
            continue
        bilan["fichiers"] += 1
        if fichier.kind == "bufr":
            releves, compte = synop_bufr.decode_file(data)
        else:
            releves, compte = synop_tac.decode_text(data.decode("latin-1"), fichier.mtime)
        for nom, valeur in compte.items():
            bilan[fichier.kind][nom] = bilan[fichier.kind].get(nom, 0) + valeur
        bilan["releves"] += len(releves)
        ajoutes, ecartes = jeu.ajouter(releves, maintenant)
        bilan["ajoutes"] += ajoutes
        bilan["ecartes"] += ecartes
        if premier_echec is None and (jeu.limite is None or fichier.mtime > jeu.limite):
            jeu.limite = fichier.mtime
    return bilan


def choisir(liste, jeu, maintenant, repartir=False, depuis=None, jusqua=None, limite=None):
    """Les fichiers à lire ce passage et le point de départ : tous les fichiers apparus depuis le dernier passage (moins le
    recouvrement), ou les 24 heures du DWD sans état, avec un état trop vieux ou avec --repartir."""
    point = depuis
    if point is None and not repartir and jeu.limite is not None and maintenant - jeu.limite <= ETAT_MAXIMUM:
        point = jeu.limite - RECOUVREMENT
    choisis = synop_dwd.nouveaux(liste, point)
    if jusqua is not None:
        choisis = [fichier for fichier in choisis if fichier.mtime <= jusqua]
    if limite:
        choisis = choisis[:limite]
    return choisis, point


def main(argv=None):
    parser = argparse.ArgumentParser(description="Décode les SYNOP du DWD et écrit les relevés des stations.")
    parser.add_argument("sortie", help="dossier du site à écrire")
    parser.add_argument("--etat", help="dossier de l'état gardé d'un passage à l'autre (sans lui : tout est relu)")
    parser.add_argument("--cache", help="dossier où garder les fichiers téléchargés du DWD")
    parser.add_argument("--repartir", action="store_true", help="ignorer l'état et relire les 24 heures du DWD")
    parser.add_argument("--maintenant", help="essais : l'instant du passage, AAAA-MM-JJThh:mmZ")
    parser.add_argument("--depuis", help="essais : seulement les fichiers mis en ligne après cet instant")
    parser.add_argument("--jusqua", help="essais : seulement les fichiers mis en ligne jusqu'à cet instant")
    parser.add_argument("--limit", type=int, help="essais : au plus N fichiers")
    parser.add_argument("--catalogue", help="catalogue des stations (défaut : celui du dépôt)")
    args = parser.parse_args(argv)

    debut = time.time()
    maintenant = heure_lue(args.maintenant) if args.maintenant else dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    jeu = Jeu() if args.repartir else charger_etat(args.etat)
    catalogue = stations_catalogue.charger(args.catalogue)
    print(f"Catalogue : {len(catalogue)} stations. État : {len(jeu.releves)} stations, dernier fichier lu "
          f"{heure_texte(jeu.limite) if jeu.limite else 'aucun'}.", flush=True)
    try:
        liste = synop_dwd.lire_liste(synop_dwd.lire_page())
    except Exception as error:
        print(f"Le dossier du DWD n'a pas pu être lu ({type(error).__name__}).")
        return 1
    fichiers, point = choisir(liste, jeu, maintenant, args.repartir,
                              heure_lue(args.depuis) if args.depuis else None,
                              heure_lue(args.jusqua) if args.jusqua else None, args.limit)
    print(f"{len(liste)} fichiers dans le dossier du DWD, {len(fichiers)} à lire (depuis "
          f"{heure_texte(point) if point else 'le début'}).", flush=True)
    bilan = lire_fichiers(fichiers, jeu, maintenant, args.cache)
    jeu.elaguer(maintenant)
    if not jeu.releves:
        print("Aucun relevé : rien n'est écrit.")
        return 1
    if args.etat:
        ecrire_etat(jeu, args.etat)
    site = ecrire_site(jeu, catalogue, args.sortie, maintenant)
    print(f"Fichiers lus : {bilan['fichiers']} (échecs : {bilan['echecs']}). BUFR : {bilan['bufr']}. En clair : {bilan['clair']}.")
    print(f"Relevés décodés : {bilan['releves']}, ajoutés : {bilan['ajoutes']}, écartés : {bilan['ecartes']}.")
    print(f"Site : {site['stations']} stations, {site['cases']} cases, {site['releves']} relevés, {site['fichiers']} fichiers, "
          f"{site['octets'] / 1048576:.2f} Mio ; {len(site['sans_position'])} stations sans position (écartées). "
          f"Durée : {time.time() - debut:.0f} s.")
    return 1 if bilan["echecs"] and not bilan["fichiers"] else 0


if __name__ == "__main__":
    sys.exit(main())
