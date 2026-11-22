"""Décodage des bulletins SYNOP en clair (FM 12, "AAXX") des fichiers `gda01-synop-*.txt` du service météo allemand.

Pourquoi ce décodeur : les relevés de beaucoup de pays (la Tunisie, le Maroc, l'Algérie, la Libye...) ne passent pas en
BUFR chez le DWD mais seulement en clair, par exemple (bulletin "SMTS01 DTTA 221200" de Tunis) :

    AAXX 22124
    60715 12560 22718 10281 20074 30153 40166 56010 60001 81202=

Un bulletin ne porte ni nom ni position de station : `stations_catalogue.py` les donne. Le résultat a la même forme
que celui de `synop_bufr.py` (mêmes clés, mêmes unités), pour que `stations.py` les fusionne.

Ce qui est lu (section 1, puis section 3) : visibilité, nébulosité, vent (direction, vitesse, rafale), température, point
de rosée ou humidité, pression à la station et au niveau de la mer, tendance, pluie (une durée), temps présent. Un
groupe illisible n'est pas deviné : le champ reste vide. Un vent dont l'unité n'est pas dite (indicateur absent) n'est pas
lu, car ce serait un facteur 1,94 de risque.

Références : OMM, Manuel des codes (n° 306), volume I.1, FM 12 SYNOP et tables de code 4377 (visibilité), 4019 (durée
de la pluie), 0200 (tendance), 3590 (rafales de la section 3 : les groupes 910ff et 911ff).
"""
import datetime as dt
import re

KNOT = 0.514444  # m/s
# Durée des cumuls de pluie du groupe 6RRRtR (table 4019), en heures.
DUREE_PLUIE = {"1": 6, "2": 12, "3": 18, "4": 24, "5": 1, "6": 2, "7": 3, "8": 9, "9": 15}
# Les durées gardées sont les mêmes que pour le BUFR.
DUREES_PLUIE = (1, 3, 6, 12, 24)
ENTETE = re.compile(r"^([A-Z]{4}\d{2}) ([A-Z]{4}) (\d{6})(?: ([A-Z]{3}))?\s*$")
LONGUEUR = re.compile(r"^\d{10}\s*$")
BORNES = {"t": (-90.0, 60.0), "td": (-100.0, 50.0), "rh": (0.0, 100.0), "slp": (870.0, 1090.0), "sp": (100.0, 1100.0),
          "ws": (0.0, 80.0), "wg": (0.0, 150.0), "pr": (-0.1, 500.0),
          "dp3": (-25.0, 25.0)}  # mêmes bornes que synop_bufr.py ; pr : -0,1 pour des traces
# Groupes qui ouvrent une section ou en sautent une : la lecture de la section 1 s'arrête au premier.
SECTIONS = ("222", "333", "444", "555")


def visibilite(code):
    """Visibilité, en mètres, d'après le code VV (table 4377), ou None."""
    if not code.isdigit():
        return None
    value = int(code)
    if value == 0:
        return 50.0  # moins de 100 m : on garde la valeur du milieu
    if value <= 50:
        return value * 100.0
    if 56 <= value <= 80:
        return (value - 50) * 1000.0
    if 81 <= value <= 88:
        return (30 + (value - 80) * 5) * 1000.0
    if value == 89:
        return 75000.0
    return {90: 25.0, 91: 50.0, 92: 200.0, 93: 500.0, 94: 1000.0, 95: 2000.0, 96: 4000.0, 97: 10000.0, 98: 20000.0,
            99: 50000.0}.get(value)


def _signe(group):
    """Température "1snTTT" : (valeur en °C, ou None). sn : 0 positif, 1 négatif (9 : humidité, voir le point de rosée)."""
    digits = group[2:]
    if not digits.isdigit():
        return None
    value = int(digits) / 10.0
    if group[1] == "0":
        return value
    if group[1] == "1":
        return -value
    return None


def _pression(group):
    """Pression "3PPPP" ou "4PPPP" en hPa : dixièmes de hPa sans le chiffre des milliers."""
    digits = group[1:]
    if not digits.isdigit():
        return None
    value = int(digits) / 10.0
    return value + 1000.0 if value < 500.0 else value


def _borne(champ, value):
    if value is None:
        return None
    low, high = BORNES[champ]
    return value if low <= value <= high else None


def _vent_vers_ms(speed, knots):
    return speed * KNOT if knots else float(speed)


def _groupe(group):
    """Un groupe de 5 caractères fait de chiffres et de barres obliques."""
    return len(group) == 5 and all(c.isdigit() or c == "/" for c in group)


def decode_report(tokens, day, hour, knots, ecarts):
    """Un relevé (dict de `synop_bufr`, sans nom ni position) d'après les mots d'un message : [indicatif, groupes...].
    Rend None pour un "NIL", un indicatif qui n'en est pas un ou un message sans la section 1."""
    if len(tokens) < 3 or not (len(tokens[0]) == 5 and tokens[0].isdigit()):
        return None
    if tokens[1] == "NIL":
        return None
    groups = tokens[1:]
    if re.fullmatch(r"\d{6}Z", groups[0]):
        groups = groups[1:]  # date et heure "221200Z" écrites après l'indicatif par certains pays (Guatemala, Costa Rica...)
    if len(groups) < 2:
        return None
    # Section 1 : iRiXhVV, puis Nddff, puis les groupes numérotés 1 à 9 dans l'ordre.
    first, wind = groups[0], groups[1] if len(groups) > 1 else ""
    if not _groupe(first) or not _groupe(wind):
        return None
    # Un groupe qui commence par 99 est une position (message de bouée ou de navire, BBXX), pas iRiXhVV : pas de relevé. Les
    # autres valeurs de iR et de iX hors table (3 0, 8 3, 8 2...) sont des usages nationaux (Inde, Russie, Arménie...) qui gardent
    # la suite des groupes de l'OMM : on les lit, mais sans temps présent, que seul iX = 1 ou 4 garantit.
    if first.startswith("99") or first[0] not in "0123456789/" or first[1] not in "0123456789/":
        return None
    ix = first[1]
    record = {"id": tokens[0], "name": None, "lat": None, "lon": None, "elev": None, "day": day, "hour": hour,
              "t": None, "td": None, "rh": None, "slp": None, "sp": None, "dp3": None, "ws": None, "wd": None,
              "wg": None, "wgp": None, "cc": None, "vis": visibilite(first[3:5]), "ww": None, "pr": None,
              "prp": None, "ecarts": ecarts}
    cloud = wind[0]
    if cloud.isdigit() and int(cloud) <= 9:
        record["cc"] = int(cloud)
    index = 2
    direction, speed = wind[1:3], wind[3:5]
    if speed == "99" and index < len(groups) and groups[index].startswith("00") and _groupe(groups[index]):
        speed = groups[index][2:]  # vitesse de 99 et plus : écrite sur trois chiffres dans le groupe 00fff
        index += 1
    if knots is not None and speed.isdigit():
        ms = _vent_vers_ms(int(speed), knots)
        record["ws"] = ms
        if direction.isdigit() and ms > 0:
            value = int(direction)
            if 1 <= value <= 36:  # 99 : variable, 00 : calme, au-delà de 36 : abîmé
                record["wd"] = value * 10  # 360 : le nord ; 0 (calme) et 99 (variable) n'ont pas de direction
    rain = []
    for group in groups[index:]:
        if group in SECTIONS or group.startswith("222"):
            break
        if not _groupe(group):
            continue
        kind = group[0]
        if kind == "1":
            record["t"] = _signe(group)
        elif kind == "2":
            if group[1] == "9":
                digits = group[2:]
                record["rh"] = float(int(digits)) if digits.isdigit() else None
            else:
                record["td"] = _signe(group)
        elif kind == "3":
            record["sp"] = _pression(group)
        elif kind == "4":
            if group[1] in "12578" and group[1:].isdigit():
                continue  # 4a3hhh : hauteur d'une surface isobare standard (stations d'altitude), pas la pression marine
            record["slp"] = _pression(group)
        elif kind == "5":
            if group[1].isdigit() and group[2:].isdigit():
                change = int(group[2:]) / 10.0
                a = int(group[1])
                record["dp3"] = 0.0 if a == 4 else (change if a <= 3 else -change)
        elif kind == "6":
            _pluie(group, rain)
        elif kind == "7":
            # Le temps présent n'est écrit que si iX le dit (1 ou 4) ; 2 et 5 : aucun phénomène, 3, 6 et 7 : pas d'observation.
            if ix in "14" and group[1:3].isdigit():
                record["ww"] = int(group[1:3])
    # Section 3 : rafales (910ff : 10 dernières minutes, 911ff : dernière heure), pluie et cumul de 24 h.
    if "333" in groups:
        for group in groups[groups.index("333") + 1:]:
            if group in SECTIONS or group.startswith("222"):
                break
            if not _groupe(group):
                continue
            if group.startswith(("910", "911")) and group[3:5].isdigit() and knots is not None:
                period = 10 if group[2] == "0" else 60
                if period == 60 or record["wgp"] is None:
                    record["wg"] = _vent_vers_ms(int(group[3:5]), knots)
                    record["wgp"] = period
            elif group[0] == "6":
                _pluie(group, rain)
            elif group[0] == "7" and group[1:].isdigit() and group[1:] != "9999":
                rain.append((24, int(group[1:]) / 10.0, False))
    choice = None
    for hours in DUREES_PLUIE:
        found = [item for item in rain if item[0] == hours]
        if found:
            choice = found[0]
            break
    if choice:  # _pluie écrit (heures, mm, traces)
        record["prp"], record["pr"] = choice[0], -0.1 if choice[2] else choice[1]  # -0,1 : traces, comme dans le BUFR
    for champ in ("t", "td", "rh", "slp", "sp", "ws", "wg", "pr", "dp3"):
        value = _borne(champ, record[champ])
        if value is None and record[champ] is not None:
            ecarts[champ] = ecarts.get(champ, 0) + 1
        record[champ] = value
    if record["ws"] is None:
        record["wd"] = None  # une direction sans vitesse n'est pas gardée (même règle que synop_bufr.py)
    return record


def _pluie(group, rain):
    """Groupe 6RRRtR : cumul RRR (990 : traces, 991 à 999 : de 0,1 à 0,9 mm) sur la durée tR, ajouté à [rain] sous la forme
    (heures, mm, traces)."""
    digits, duration = group[1:4], DUREE_PLUIE.get(group[4])
    if not digits.isdigit() or duration is None:
        return
    value = int(digits)
    if value == 990:
        rain.append((duration, 0.0, True))
    elif value > 990:
        rain.append((duration, (value - 990) / 10.0, False))
    elif value <= 989:
        rain.append((duration, float(value), False))


def _heure(day, hour, reference):
    """L'instant UTC de l'observation : le jour et l'heure du message, dans le mois de [reference] (ou le précédent si le
    jour serait dans le futur de plus de deux jours)."""
    year, month = reference.year, reference.month
    for _ in range(2):
        try:
            moment = dt.datetime(year, month, day, hour, tzinfo=dt.timezone.utc)
        except ValueError:
            moment = None
        if moment is not None and moment <= reference + dt.timedelta(days=2):
            return moment
        month, year = (12, year - 1) if month == 1 else (month - 1, year)
    return None


def bulletins(text):
    """Les bulletins d'un fichier du DWD : liste de (en-tête, texte). L'en-tête est (type, centre, jhm, correction) ou
    None. Les lignes de longueur et de numéro d'ordre de la transmission sont laissées de côté."""
    text = text.replace("\r", "\n").replace("\x01", "").replace("\x03", "")
    found, entete, lines = [], None, []
    after_length = False
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if LONGUEUR.match(line):
            if lines:
                found.append((entete, "\n".join(lines)))
            entete, lines, after_length = None, [], True
            continue
        if after_length and re.fullmatch(r"\d{1,4}", line):
            after_length = False  # numéro d'ordre de la transmission
            continue
        after_length = False
        heading = ENTETE.match(line)
        if heading and not lines:
            entete = (heading.group(1), heading.group(2), heading.group(3), heading.group(4))
            continue
        lines.append(line)
    if lines:
        found.append((entete, "\n".join(lines)))
    return found


def decode_text(text, reference):
    """(relevés, bilan) d'un fichier `gda01-synop-*.txt`. [reference] : l'instant de réception du fichier (aware, UTC),
    qui donne le mois et l'année. Le bilan compte : bulletins, messages, nil, lus, illisibles, valeurs_ecartees."""
    records = []
    bilan = {"bulletins": 0, "messages": 0, "nil": 0, "illisibles": 0, "valeurs_ecartees": 0}
    for entete, body in bulletins(text):
        words = body.replace("=", " = ").split()
        if "AAXX" not in words:
            continue  # un bulletin d'un autre type (BBXX, OOXX...) n'est pas lu ici
        bilan["bulletins"] += 1
        day = hour = knots = moment = header = None
        reports, current = [], []

        def close():
            if current:
                reports.append((day, hour, knots, moment, header, list(current)))
            current.clear()

        position = 0
        while position < len(words):
            word = words[position]
            position += 1
            if word == "AAXX":  # section 0 : "AAXX YYGGi", valable pour les messages qui suivent
                close()
                header = words[position] if position < len(words) else ""
                position += 1
                day = hour = knots = moment = None
                if len(header) == 5 and header[:4].isdigit():
                    day, hour = int(header[0:2]), int(header[2:4])
                    knots = {"0": False, "1": False, "3": True, "4": True}.get(header[4])
                    if day > 50:
                        day -= 50
                        knots = True  # ancien usage : jour augmenté de 50 quand le vent est en nœuds
                    moment = _heure(day, hour, reference)
                continue
            if word == "=":
                close()
                continue
            current.append(word)
        close()
        for day, hour, knots, moment, header, report in reports:
            bilan["messages"] += 1
            if report == ["NIL"] or (len(report) >= 2 and report[1] == "NIL"):  # bulletin sans relevé, ou station sans relevé
                bilan["nil"] += 1
                continue
            ecarts = {}
            try:
                record = decode_report(report, day, hour, knots, ecarts) if day is not None else None
            except (ValueError, IndexError):
                record = None
            if record is None or moment is None:
                bilan["illisibles"] += 1
                continue
            record["time"] = moment
            record["bulletin"] = entete
            record["src"] = "c"
            record["raw"] = f"AAXX {header} " + " ".join(report)
            record.pop("day"), record.pop("hour")
            bilan["valeurs_ecartees"] += sum(ecarts.values())
            records.append(record)
    bilan["releves"] = len(records)
    return records, bilan
