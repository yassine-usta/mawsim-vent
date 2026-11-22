"""Catalogue des stations : nom et position des stations dont le relevé n'arrive qu'en clair.

Un message BUFR du DWD porte le nom et la position de sa station ; un bulletin SYNOP en clair (AAXX) n'en porte aucun.
Ce catalogue, un petit fichier JSON gardé dans le dépôt (`catalogue-stations.json`), les donne aux stations qui n'ont
pas de BUFR, comme celles de l'INM tunisien. Il se refait à la main, rarement (les stations ne bougent pas) :

    python stations_catalogue.py ISD-HISTORY.CSV catalogue-stations.json

Sources :
  - NOAA NCEI, "Integrated Surface Database, station history" (isd-history.csv, domaine public des États-Unis) : le
    numéro OMM est les cinq premiers chiffres du champ USAF. On garde les stations encore actives (fin de série au
    1er janvier de l'année précédente ou après), à leur dernière position connue ;
  - le réseau tunisien de l'INM : noms et positions de l'application (les 28 stations qui publient des SYNOP), qui
    l'emportent sur ceux de NOAA (noms propres, accents).

Format : {"version": 1, "stations": {"60715": ["Tunis-Carthage", 36.851, 10.227, 7, "DTTA"], ...}} avec, dans l'ordre,
le nom, la latitude, la longitude, l'altitude en mètres (ou null) et le code OACI (ou null).
"""
import csv
import json
import os
import re
import sys

NOM_FICHIER = "catalogue-stations.json"
# Le réseau de l'INM (Institut national de la météorologie de Tunisie) : indicatif OMM, nom, latitude, longitude.
TUNISIE = [
    ("60710", "Tabarka", 36.980, 8.877), ("60714", "Bizerte", 37.245, 9.791), ("60715", "Tunis-Carthage", 36.851, 10.227),
    ("60720", "Kélibia", 36.850, 11.083), ("60723", "Béja", 36.733, 9.183), ("60725", "Jendouba", 36.483, 8.800),
    ("60728", "Nabeul", 36.467, 10.700), ("60729", "Zaghouan", 36.433, 10.083), ("60731", "Enfidha", 36.083, 10.433),
    ("60732", "Le Kef", 36.133, 8.700), ("60734", "Siliana", 36.067, 9.367), ("60735", "Kairouan", 35.667, 10.100),
    ("60738", "Thala", 35.550, 8.683), ("60739", "Kasserine", 35.167, 8.833), ("60740", "Monastir", 35.667, 10.750),
    ("60742", "Mahdia", 35.500, 11.067), ("60745", "Gafsa", 34.422, 8.823), ("60748", "Sidi Bouzid", 35.000, 9.483),
    ("60750", "Sfax", 34.718, 10.691), ("60760", "Tozeur", 33.940, 8.111), ("60764", "Kébili", 33.700, 8.967),
    ("60765", "Gabès", 33.883, 10.100), ("60767", "Gabès-Matmata", 33.733, 9.917), ("60769", "Djerba", 33.875, 10.775),
    ("60770", "Médenine", 33.350, 10.483), ("60772", "Tataouine", 32.917, 10.450), ("60775", "Remada", 32.306, 10.382),
    ("60780", "El Borma", 31.704, 9.255),
]


def joli_nom(nom):
    """Un nom de station mis en majuscule initiale mot par mot ("TENERIFE NORTE/CIUDA" donne "Tenerife Norte/Ciuda"). Les
    noms déjà en casse mixte (ceux du catalogue tunisien) ne sont pas touchés."""
    if not nom:
        return None
    nom = re.sub(r"\s+", " ", nom).strip()
    if nom != nom.upper() and nom != nom.lower():
        return nom
    return re.sub(r"[A-Za-zÀ-ÿ]+", lambda found: found.group(0).capitalize(), nom.lower())


def construire(isd_csv, annee_minimale):
    """Le catalogue (dict id -> [nom, lat, lon, altitude, oaci]) d'après isd-history.csv, plus la Tunisie."""
    found = {}
    with open(isd_csv, encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            usaf = row["USAF"]
            if len(usaf) != 6 or not usaf.isdigit() or not row["END"][:4].isdigit() or int(row["END"][:4]) < annee_minimale:
                continue
            try:
                latitude, longitude = float(row["LAT"]), float(row["LON"])
            except ValueError:
                continue
            if (latitude == 0 and longitude == 0) or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                continue
            try:
                elevation = round(float(row["ELEV(M)"]))
            except ValueError:
                elevation = None
            identifiant = usaf[:5]
            # Plusieurs lignes par station (déplacements, réseaux) : la dernière fin de série gagne.
            if identifiant not in found or row["END"] > found[identifiant][0]:
                found[identifiant] = (row["END"], joli_nom(row["STATION NAME"]), round(latitude, 4), round(longitude, 4),
                                      elevation, row["ICAO"].strip() or None)
    catalogue = {identifiant: list(value[1:]) for identifiant, value in sorted(found.items())}
    for identifiant, nom, latitude, longitude in TUNISIE:
        previous = catalogue.get(identifiant)
        catalogue[identifiant] = [nom, latitude, longitude, previous[3] if previous else None, previous[4] if previous else None]
    return catalogue


def charger(chemin=None):
    """Le catalogue gardé dans le dépôt : dict id -> {"name", "lat", "lon", "elev", "icao"}. Vide s'il manque."""
    chemin = chemin or os.path.join(os.path.dirname(os.path.abspath(__file__)), NOM_FICHIER)
    try:
        with open(chemin, encoding="utf-8") as source:
            brut = json.load(source)["stations"]
    except (OSError, ValueError, KeyError):
        return {}
    return {identifiant: {"name": v[0], "lat": v[1], "lon": v[2], "elev": v[3], "icao": v[4]} for identifiant, v in brut.items()}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print(__doc__)
        return 2
    import datetime as dt
    catalogue = construire(argv[0], dt.date.today().year - 1)
    with open(argv[1], "w", encoding="utf-8", newline="\n") as out:
        json.dump({"version": 1, "stations": catalogue}, out, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(catalogue)} stations écrites dans {argv[1]} ({os.path.getsize(argv[1]) / 1024:.0f} Ko).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
