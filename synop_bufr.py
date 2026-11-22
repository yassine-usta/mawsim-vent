"""Décodage des relevés SYNOP du service météo allemand (DWD) : messages BUFR, gabarits de la table 307xxx.

Deux étapes, séparées pour qu'un message abîmé ne retienne jamais les autres :

  1. `split_messages` découpe un fichier du DWD en messages BUFR. Les fichiers du DWD sont des "bulletins GTS" mis bout à
     bout : devant chaque message, un en-tête de transmission (longueur, numéro de séquence, entête "ISIA01 EDZW 221200")
     et, derrière, quelques octets de fin. La découpe lit la longueur écrite dans chaque message et vérifie qu'il finit
     par "7777" : une suite "BUFR" qui se trouve au milieu des données d'un autre message n'en est pas un, et un message
     tronqué est écarté sans emporter ses voisins (la lecture de ecCodes, elle, s'arrête à la première erreur de fichier).
  2. `decode_message` décode un message avec ecCodes (la bibliothèque de référence de l'ECMWF, publiée sous licence
     Apache 2.0, installée par `pip install eccodes`) et rend un relevé par sous-ensemble (un message peut en porter
     plusieurs : un par station).

Les gabarits ne sont pas tous les mêmes (307080 des stations manuelles et automatiques, 307086 et 307096 des stations
automatiques à l'européenne, 307079, etc.) et un même nom de grandeur y revient plusieurs fois (la température à 1,5 m,
puis un minimum au sol). Le décodage lit donc les clés dans l'ordre du message et ne garde que la première occurrence de
chaque grandeur ; seules les rafales et les pluies, qui reviennent pour plusieurs durées, sont gardées avec la durée
qui les précède.

Unités du résultat (celles que publie `stations.py`) : température et point de rosée en °C, humidité en %, pression en
hPa, vent en m/s, direction en degrés, nébulosité en huitièmes, visibilité en mètres, pluie en mm.
"""
import datetime as dt
import re

try:  # ecCodes est facultatif à l'import : les essais de découpe et de fusion n'en ont pas besoin
    import eccodes
except Exception:  # pragma: no cover - dépend de l'environnement
    eccodes = None

MAGIC = b"BUFR"
FIN = b"7777"
MANQUE_LONG = 2147483647
MANQUE_REEL = -1e100
KELVIN = 273.15
# Éditions de BUFR que lit ecCodes.
EDITIONS = (2, 3, 4)
# En-tête de bulletin GTS écrit devant chaque message : "ISIA01 EDZW 221200" (type, centre, jour-heure-minute) et, pour
# une correction ou un retard, un groupe "CCA" ou "RRA".
ENTETE = re.compile(rb"([A-Z]{4}\d{2}) ([A-Z]{4}) (\d{6})(?: ([A-Z]{3}))?")

# Bornes physiques : une valeur en dehors est écartée (le champ reste vide), et comptée.
BORNES = {
    "t": (-90.0, 60.0),
    "td": (-100.0, 50.0),
    "rh": (0.0, 100.0),
    "slp": (870.0, 1090.0),
    "sp": (100.0, 1100.0),
    "ws": (0.0, 80.0),  # un vent moyen de plus de 80 m/s n'existe pas (un message du 22 novembre 2026 donnait 97 m/s)
    "wd": (0.0, 360.0),
    "wg": (0.0, 150.0),
    "cc": (0, 9),
    "vis": (0.0, 200000.0),
    "pr": (-0.1, 500.0),  # -0,1 : traces ; un cumul de 604 mm en 12 h (Antarctique, 22 novembre 2026) est une erreur de la source
    "dp3": (-25.0, 25.0),  # variation de pression sur trois heures : -30 hPa dans un message du 22 novembre 2026
}
# Durée (heures) des cumuls de pluie gardés, du plus court au plus long : le relevé garde le plus court qui existe.
DUREES_PLUIE = (1, 3, 6, 12, 24)


def split_messages(data):
    """(messages, ecartes) : les messages BUFR entiers d'un fichier du DWD, chacun avec son en-tête de bulletin.

    `messages` est une liste de (octets du message, en-tête ou None) où l'en-tête est (type, centre, jhm, correction).
    `ecartes` compte les suites "BUFR" qui ne sont pas un message entier (longueur impossible, fin absente, édition
    inconnue)."""
    messages, ecartes = [], 0
    position = 0  # fin du dernier message : ce qui la sépare du suivant est l'en-tête de transmission
    search = 0
    while True:
        start = data.find(MAGIC, search)
        if start < 0:
            break
        length = int.from_bytes(data[start + 4:start + 7], "big")
        edition = data[start + 7] if start + 7 < len(data) else None
        end = start + length
        if edition not in EDITIONS or length < 24 or end > len(data) or data[end - 4:end] != FIN:
            ecartes += 1
            search = start + 4
            continue
        # le dernier en-tête avant le message : celui d'un message écarté juste avant (coupé) ne doit pas lui être attribué
        found = None
        for found in ENTETE.finditer(data[max(position, start - 120):start]):
            pass
        entete = None
        if found:
            entete = (found.group(1).decode(), found.group(2).decode(), found.group(3).decode(),
                      found.group(4).decode() if found.group(4) else None)
        messages.append((data[start:end], entete))
        position = search = end
    return messages, ecartes


def _manque(value):
    return value is None or value == MANQUE_LONG or (isinstance(value, float) and value <= MANQUE_REEL / 10)


def _lire(handle, name):
    """La valeur d'une clé à une seule valeur, ou None si elle manque ou si ce n'est pas un nombre ou un texte."""
    try:
        if eccodes.codes_get_size(handle, name) != 1:
            return None
        value = eccodes.codes_get(handle, name)
    except eccodes.CodesInternalError:
        return None
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    if isinstance(value, str):
        return value.strip() or None
    return None if _manque(value) else value


def _minutes(handle, name, value):
    """La valeur d'un `timePeriod` en minutes (le même nom sert aux heures, 004024, et aux minutes, 004025)."""
    try:
        unit = eccodes.codes_get_string(handle, name + "->units")
    except eccodes.CodesInternalError:
        return None
    unit = unit.strip().lower()
    if unit in ("h", "hour"):
        return int(round(value * 60))
    if unit in ("min", "minute"):
        return int(round(value))
    return None


def _cles(handle):
    """(nom complet, nom de la grandeur, rang) des clés du message dans l'ordre des données, sans les attributs."""
    iterator = eccodes.codes_bufr_keys_iterator_new(handle)
    try:
        while eccodes.codes_bufr_keys_iterator_next(iterator):
            name = eccodes.codes_bufr_keys_iterator_get_name(iterator)
            if "->" in name:
                continue
            found = re.match(r"#(\d+)#(.*)", name)
            yield (name, found.group(2), int(found.group(1))) if found else (name, name, 1)
    finally:
        eccodes.codes_bufr_keys_iterator_delete(iterator)


def _bornee(champ, value, ecarts):
    low, high = BORNES[champ]
    if value is None:
        return None
    if value < low or value > high:
        ecarts[champ] = ecarts.get(champ, 0) + 1
        return None
    return value


def _arrondi(value, digits=1):
    return None if value is None else round(float(value), digits)


# Les grandeurs que le décodage lit : les autres clés du message ne sont que parcourues (les lire toutes coûte cinq fois
# plus cher, et un message d'une centaine de stations porte plus de dix mille clés).
NECESSAIRES = frozenset((
    "blockNumber", "stationNumber", "stationOrSiteName", "year", "month", "day", "hour", "minute", "latitude", "longitude",
    "heightOfStationGroundAboveMeanSeaLevel", "nonCoordinatePressure", "pressureReducedToMeanSeaLevel", "3HourPressureChange",
    "airTemperature", "dewpointTemperature", "relativeHumidity", "horizontalVisibility", "cloudCoverTotal", "presentWeather",
    "windDirection", "windSpeed", "maximumWindGustSpeed", "totalPrecipitationOrTotalWaterEquivalent", "timePeriod",
    "wigosIdentifierSeries", "wigosIssuerOfIdentifier", "wigosIssueNumber", "wigosLocalIdentifierCharacter"))


class Accumulateur:
    """Les grandeurs d'un sous-ensemble, lues dans l'ordre du message : la première occurrence de chacune, plus les
    rafales et les pluies avec la durée qui les précède (le même nom revient pour plusieurs durées)."""

    def __init__(self, handle):
        self.handle = handle
        self.premier = {}
        self.rafales, self.pluies = [], []
        self.periode = None  # (nom de la clé, valeur) du dernier timePeriod : convertie en minutes si on en a besoin

    def alimenter(self, base, name, value):
        if value is None:
            if base == "timePeriod":
                self.periode = None
            return
        if base == "timePeriod":
            self.periode = (name, value)
        elif base == "maximumWindGustSpeed":
            self.rafales.append((self._minutes(), value))
        elif base == "totalPrecipitationOrTotalWaterEquivalent":
            minutes = self._minutes()
            if minutes is not None:
                self.pluies.append((minutes, value))
        elif base not in self.premier:
            self.premier[base] = value

    def _minutes(self):
        """La durée en minutes, positive (le message l'écrit négative : elle remonte dans le passé) ; None si elle est inconnue."""
        minutes = None if self.periode is None else _minutes(self.handle, *self.periode)
        return None if minutes is None else abs(minutes)

    def releve(self):
        return _assembler(self.premier, self.rafales, self.pluies)


def _tableau(handle, name, base, count):
    """Les valeurs d'une clé d'un message compressé : une par sous-ensemble (None si elle manque)."""
    try:
        if base == "stationOrSiteName":
            values = list(eccodes.codes_get_string_array(handle, name))
        else:
            values = [None if _manque(v) else v for v in eccodes.codes_get_array(handle, name).tolist()]
    except eccodes.CodesInternalError:
        return [None] * count
    if len(values) == 1:  # valeur commune à tous les sous-ensembles : un message compressé ne l'écrit qu'une fois
        values = values * count
    if len(values) != count:
        return [None] * count
    return [(v.strip() or None) if isinstance(v, str) else v for v in values]


def lire_releves(handle, count, compresse):
    """Les relevés (dicts) d'un message déjà décompressé, un par sous-ensemble.

    Message compressé : tous les sous-ensembles ont la même structure, chaque clé donne un tableau d'une valeur par
    sous-ensemble. Message non compressé : les sous-ensembles se suivent dans la liste des clés, chacun annoncé par la clé
    `subsetNumber`, et le rang (#12#) des clés compte depuis le début du message."""
    if compresse and count > 1:
        accumulateurs = [Accumulateur(handle) for _ in range(count)]
        for name, base, rang in _cles(handle):
            if base not in NECESSAIRES:
                continue
            valeurs = _tableau(handle, name, base, count)
            for accumulateur, valeur in zip(accumulateurs, valeurs):
                accumulateur.alimenter(base, name, valeur)
    else:
        accumulateurs = []
        for name, base, rang in _cles(handle):
            if base == "subsetNumber":
                accumulateurs.append(Accumulateur(handle))
                continue
            if base not in NECESSAIRES:
                continue
            if not accumulateurs:
                accumulateurs.append(Accumulateur(handle))
            accumulateurs[-1].alimenter(base, name, _lire(handle, name))
    return [releve for releve in (accumulateur.releve() for accumulateur in accumulateurs) if releve]


def _identifiant(premier):
    block, number = premier.get("blockNumber"), premier.get("stationNumber")
    if block is not None and number is not None:
        return f"{int(block):02d}{int(number):03d}"
    series, issuer, issue, local = (premier.get(name) for name in (
        "wigosIdentifierSeries", "wigosIssuerOfIdentifier", "wigosIssueNumber", "wigosLocalIdentifierCharacter"))
    if local and series is not None and issuer is not None and issue is not None:
        return f"0-{int(issuer)}-{int(issue)}-{local}"
    return None


def _assembler(premier, rafales, pluies):
    """Met les grandeurs lues aux unités du résultat, hors bornes écartées."""
    ecarts = {}
    try:
        heure = dt.datetime(int(premier["year"]), int(premier["month"]), int(premier["day"]), int(premier["hour"]),
                            int(premier.get("minute", 0)), tzinfo=dt.timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None
    identifiant = _identifiant(premier)
    if identifiant is None:
        return None
    latitude, longitude = premier.get("latitude"), premier.get("longitude")
    if latitude is not None and not -90 <= latitude <= 90:
        latitude = None
    if longitude is not None and not -180 <= longitude <= 360:
        longitude = None
    elif longitude is not None and longitude > 180:
        longitude -= 360

    def celsius(name):
        value = premier.get(name)
        return None if value is None else value - KELVIN

    def hpa(name):
        value = premier.get(name)
        return None if value is None else value / 100.0

    cloud = premier.get("cloudCoverTotal")
    if cloud is not None:
        # Pourcentage (table 020010) vers huitièmes : 0 et 100 % sont 0 et 8 ; 88 % et plus sont 7 huitièmes (un ciel presque
        # couvert n'est pas couvert) ; 113 : ciel invisible (brouillard).
        cloud = 9 if cloud == 113 else 0 if cloud <= 0 else 8 if cloud >= 100 else min(7, max(1, round(cloud / 12.5)))
    wind_dir = premier.get("windDirection")
    wind_speed = _bornee("ws", premier.get("windSpeed"), ecarts)
    # Une direction sans vitesse n'est pas gardée ; un vent nul n'a pas de direction. Avec un vent non nul, plusieurs pays
    # écrivent 0 pour le nord (le même relevé en clair dit 36, soit 360) : on le range à 360.
    if wind_speed is None or wind_speed == 0:
        wind_dir = None
    elif wind_dir is not None:
        wind_dir = _bornee("wd", float(wind_dir), ecarts)
        if wind_dir == 0:
            wind_dir = 360
    gust = None
    for periode, value in sorted((r for r in rafales if r[0] is not None and 0 < r[0] <= 60), key=lambda r: -r[0]):
        gust = (periode, value)  # la plus longue durée jusqu'à 60 minutes (la dernière heure, sinon les 10 minutes)
        break
    rain = None
    for hours in DUREES_PLUIE:
        found = [value for periode, value in pluies if periode is not None and abs(periode) == hours * 60]
        if found:
            rain = (hours, found[0])
            break
    precip = None if rain is None else (-0.1 if rain[1] < 0 else rain[1])  # -0,1 : traces (le message écrit déjà -0,1)
    record = {
        "id": identifiant,
        "name": premier.get("stationOrSiteName"),
        "lat": _arrondi(latitude, 4),
        "lon": _arrondi(longitude, 4),
        "elev": _arrondi(premier.get("heightOfStationGroundAboveMeanSeaLevel"), 0),
        "time": heure,
        "t": _arrondi(_bornee("t", celsius("airTemperature"), ecarts)),
        "td": _arrondi(_bornee("td", celsius("dewpointTemperature"), ecarts)),
        "rh": _arrondi(_bornee("rh", premier.get("relativeHumidity"), ecarts), 0),
        "slp": _arrondi(_bornee("slp", hpa("pressureReducedToMeanSeaLevel"), ecarts)),
        "sp": _arrondi(_bornee("sp", hpa("nonCoordinatePressure"), ecarts)),
        "dp3": _arrondi(_bornee("dp3", hpa("3HourPressureChange"), ecarts)),
        "ws": _arrondi(wind_speed),
        "wd": None if wind_dir is None else int(wind_dir),
        "wg": _arrondi(_bornee("wg", gust[1], ecarts)) if gust else None,
        "wgp": gust[0] if gust else None,
        "cc": _bornee("cc", cloud, ecarts),
        "vis": _arrondi(_bornee("vis", premier.get("horizontalVisibility"), ecarts), 0),
        "ww": _present(premier.get("presentWeather")),
        "pr": None if precip is None else _arrondi(_bornee("pr", precip, ecarts)),
        "prp": None if rain is None else rain[0],
        "ecarts": ecarts,
    }
    return record


def _present(value):
    """Temps présent en code ww de l'OMM (0 à 99), le seul que publie l'atelier.

    La table 020003 écrit 0 à 99 pour une station avec observateur (le code ww), et 100 à 199 pour une station automatique
    (100 plus le code wawa de la table 4680, qui n'est pas le même que ww en dessous de 50). On garde 100 (aucun phénomène :
    ww 0) et 150 à 199 (bruine, pluie, neige, averses, orage : les mêmes sens que ww 50 à 99) ; les autres codes automatiques
    (brume, brouillard, précipitation sans précision, phénomènes de l'heure passée) ne sont pas traduits. 508 et 509 veulent
    dire "pas de phénomène" et "pas d'observation" : pas de temps présent."""
    if value is None:
        return None
    value = int(value)
    if 0 <= value <= 99:
        return value
    if value == 100:
        return 0
    if 150 <= value <= 199:
        return value - 100
    return None


def decode_message(raw):
    """Les relevés d'un message BUFR (liste de dicts, un par sous-ensemble), ou lève ValueError si ecCodes ne le lit pas.
    Un message d'une autre catégorie que la surface terrestre (navires, bouées) ne donne rien."""
    if eccodes is None:
        raise RuntimeError("ecCodes n'est pas installé (pip install eccodes)")
    try:
        handle = eccodes.codes_new_from_message(bytes(raw))
    except eccodes.CodesInternalError as error:
        raise ValueError(f"message illisible : {error}") from error
    try:
        if eccodes.codes_get(handle, "dataCategory") != 0:  # 0 : surface terrestre
            return []
        eccodes.codes_set(handle, "unpack", 1)
        count = eccodes.codes_get(handle, "numberOfSubsets")
        return lire_releves(handle, count, bool(eccodes.codes_get(handle, "compressedData")))
    except eccodes.CodesInternalError as error:
        raise ValueError(f"message illisible : {error}") from error
    finally:
        eccodes.codes_release(handle)


def decode_file(data):
    """(relevés, bilan) d'un fichier du DWD. Le bilan compte : messages, illisibles (ecCodes ne les lit pas), ecartes (suites "BUFR"
    qui ne sont pas un message entier), valeurs_ecartees (hors des bornes physiques) et releves."""
    messages, ecartes = split_messages(data)
    records, bilan = [], {"messages": len(messages), "illisibles": 0, "ecartes": ecartes, "valeurs_ecartees": 0}
    for raw, entete in messages:
        try:
            found = decode_message(raw)
        except Exception:  # ecCodes lève des erreurs de plusieurs sortes sur un message abîmé : aucune ne retient les autres
            bilan["illisibles"] += 1
            continue
        for record in found:
            record["bulletin"] = entete
            record["src"] = "b"
            bilan["valeurs_ecartees"] += sum(record["ecarts"].values())
            records.append(record)
    bilan["releves"] = len(records)
    return records, bilan
