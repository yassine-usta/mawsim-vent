"""Éclairs (LI AFA) et masque de nuages (FCI CLM) du Data Store d'EUMETSAT pour le satellite composé (B', contrat section 7).

Choix de l'utilisateur du 3 décembre 2026 (rapport A7, R10 et R11) :
  - éclairs LI AFA (collection EO:EUM:DAT:0687) aux niveaux 0 et 1 seulement, somme des deux fichiers de 10 minutes qui
    encadrent l'heure de l'image (de H - 10 à H + 10 : "éclairs en 20 min"), gardés 6 heures, sur un troisième Worker
    (mawsim-satellite-eclairs), tuiles e/{time}/{level}/{row}-{col}.png, rouge en racine jusqu'à ECLAIRS_MAX ;
  - masque de nuages FCI CLM (EO:EUM:DAT:0678) sur toute la grille de calcul, même recette partout : l'opacité est fermée
    (0) là où le masque dit ciel clair ou neige, gardée ailleurs. Il ne sert qu'au calcul (rien de publié).

Les deux produits sont sur la grille de 2 km de FCI (5 568 x 5 568 points, projection géostationnaire à 0°), la même que
H40B. Leur nom porte l'heure de création : on les trouve par la recherche publique du Data Store (sans compte), à la fenêtre
exacte, puis on télécharge le fichier netCDF avec le compte (satellite_eumetsat.Connexion).

LI AFA, d'après le lecteur li_l2_nc de satpy (**à confirmer sur un vrai fichier**, entrée diagnostic de satellite.yml) : le
fichier BODY porte une liste creuse de pixels, x et y entiers bruts (origine au sud-ouest, à partir de 1 ; ligne depuis le
nord = 5568 - y, colonne = x - 1) et accumulated_flash_area, le nombre de flashs dont l'emprise couvre le pixel ; 20
accumulations de 30 s dans un fichier de 10 minutes, sommées ici. CLM : la variable qui porte flag_values et flag_meanings
(CF) ; ses classes se lisent dans flag_meanings ("clear", "snow" ou "ice", "cloud"), rien n'est supposé d'autre.

Vu sur les vrais fichiers (passage diagnostic du 3 décembre 2026, run 47112724427) : LI AFA, fichier BODY de 5 Mo (pas 0,5),
accumulated_flash_area uint32 "Number of contributing unique flashes to each pixel", décodé tel quel ; CLM, cloud_state int8
(5 568 x 5 568, valeurs 0 à 8) SANS flag_values ni flag_meanings : comme le lecteur fci_l2_nc de satpy
(import_enum_information), les sens sont dans le type énuméré netCDF de la variable, lus ici par h5py.check_enum_dtype ;
x et y entiers avec scale_factor négatif (radians) : satpy prend -x comme coordonnée geos (_get_area_extent : ll_x = -x[0]),
la colonne 0 est donc à l'ouest, et la ligne 0 au nord (ur_y = y[0]). Le passage diagnostic mesure l'accord du masque avec
l'opacité de l'infrarouge dans les quatre orientations, pour le confirmer sur l'image.
"""
import datetime as dt
import io
import json
import math
import urllib.parse
import urllib.request

import numpy as np

import satellite_calcul as calc
import satellite_pluie as pluie

RECHERCHE = "https://api.eumetsat.int/data/search-products/1.0.0/os"
AGENT = "mawsim-atelier (satellite)"
ECLAIRS = "EO:EUM:DAT:0687"
MASQUE = "EO:EUM:DAT:0678"
FENETRE = dt.timedelta(minutes=10)
NIVEAUX_ECLAIRS = (0, 1)
ECLAIRS_MAX = 200.0  # éclairs en 20 minutes codés en racine jusqu'à cette valeur (contrat, 7)
TUILES_ECLAIRS = "e/{time}/{level}/{row}-{col}.png"

# La grille de 2 km de FCI (comme H40B, diagnostic du 3 décembre 2026) : angles de balayage des centres des pixels.
FCI_N = 5568
FCI_BORD = 0.15558527
FCI_PAS = 2 * FCI_BORD / (FCI_N - 1)
GEOS_H, GEOS_A, GEOS_B = 35785831.0, 6378169.0, 6356584.0

INCONNU, CLAIR, NUAGE, NEIGE = 0, 1, 2, 3


class ProduitIllisible(Exception):
    pass


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _open(url, timeout=60):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=timeout)


def search(collection, start, end, opener=_open):
    """Le produit de [collection] dont la fenêtre est exactement [start, end] : (identifiant, [noms des fichiers]) ou None.
    Recherche publique du Data Store, sans compte. Lève OSError (réseau) ou ValueError (réponse illisible)."""
    query = {"pi": collection, "format": "json", "dtstart": _iso(start), "dtend": _iso(end), "c": 10}
    with opener(RECHERCHE + "?" + urllib.parse.urlencode(query)) as response:
        found = json.loads(response.read())
    wanted = f"{_iso(start)}/{_iso(end)}"
    for feature in found.get("features", []):
        props = feature.get("properties", {})
        if props.get("date") == wanted:
            entries = [e.get("title", "") for e in props.get("links", {}).get("sip-entries", [])]
            return props.get("identifier") or feature.get("id"), entries
    return None


def body_entry(entries):
    """Le fichier netCDF de données d'un produit : BODY pour LI (le TRAIL et les aperçus ne servent pas), le seul .nc sinon."""
    nc = [e for e in entries if e.endswith(".nc") and "QCK" not in e]
    body = [e for e in nc if "BODY" in e]
    return (body or nc or [None])[0]


def fetch(connexion, collection, start, end, opener=_open):
    """Les octets du fichier de données du produit de la fenêtre [start, end], ou None (pas encore au Data Store)."""
    found = search(collection, start, end, opener)
    if found is None:
        return None
    identifier, entries = found
    entry = body_entry(entries)
    if identifier is None or entry is None:
        return None
    return connexion.download(collection, identifier, entry=entry)


# ---------------------------------------------------------------------------------------------------------------------
# Géométrie : grille de FCI et projection géostationnaire inverse (formules de PROJ, geos, ellipsoïde)

def geos_inverse(x, y, h=GEOS_H, a=GEOS_A, b=GEOS_B, sweep="y"):
    """(latitudes, longitudes) en degrés des coordonnées geos (x, y) en mètres ; NaN hors du disque vu."""
    x = np.asarray(x, dtype=float) / a
    y = np.asarray(y, dtype=float) / a
    radius_g_1 = h / a
    radius_g = 1 + radius_g_1
    radius_p = b / a
    radius_p_inv2 = (a / b) ** 2
    c = radius_g * radius_g - 1.0
    vx = -np.ones_like(x)
    if sweep == "x":
        vz = np.tan(y / radius_g_1)
        vy = np.tan(x / radius_g_1) * np.hypot(1.0, vz)
    else:
        vy = np.tan(x / radius_g_1)
        vz = np.tan(y / radius_g_1) * np.hypot(1.0, vy)
    aa = vy * vy + (vz / radius_p) ** 2 + vx * vx
    bb = 2 * radius_g * vx
    det = bb * bb - 4 * aa * c
    ok = det >= 0
    k = (-bb - np.sqrt(np.where(ok, det, 0))) / (2 * aa)
    vx2 = radius_g + k * vx
    vy2, vz2 = vy * k, vz * k
    lam = np.arctan2(vy2, vx2)
    phi = np.arctan(vz2 * np.cos(lam) / vx2)
    phi = np.arctan(radius_p_inv2 * np.tan(phi))
    return np.where(ok, np.degrees(phi), np.nan), np.where(ok, np.degrees(lam), np.nan)


def fci_lonlat(rows, cols):
    """Latitudes et longitudes des centres des pixels (ligne depuis le nord, colonne depuis l'ouest) de la grille de FCI."""
    centre = (FCI_N - 1) / 2
    x = (np.asarray(cols, dtype=float) - centre) * FCI_PAS * GEOS_H
    y = (centre - np.asarray(rows, dtype=float)) * FCI_PAS * GEOS_H
    return geos_inverse(x, y)


# ---------------------------------------------------------------------------------------------------------------------
# Éclairs

def _raw(dataset):
    return np.asarray(dataset[()])


def decode_afa(data):
    """Un fichier BODY de LI AFA -> {indice linéaire du pixel (ligne x 5568 + colonne) : nombre de flashs}, accumulations
    sommées. Lève ProduitIllisible."""
    import h5py

    try:
        with h5py.File(io.BytesIO(data), "r") as nc:
            for name in ("accumulated_flash_area", "x", "y"):
                if name not in nc:
                    raise ProduitIllisible(f"LI AFA : pas de variable {name}")
            counts = _raw(nc["accumulated_flash_area"]).astype(np.float64).ravel()
            xs = _raw(nc["x"]).astype(np.int64).ravel()
            ys = _raw(nc["y"]).astype(np.int64).ravel()
    except ProduitIllisible:
        raise
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise ProduitIllisible(f"LI AFA illisible ({type(error).__name__})") from error
    if not (len(counts) == len(xs) == len(ys)):
        raise ProduitIllisible(f"LI AFA : longueurs différentes ({len(counts)}, {len(xs)}, {len(ys)})")
    rows, cols = FCI_N - ys, xs - 1
    keep = (rows >= 0) & (rows < FCI_N) & (cols >= 0) & (cols < FCI_N) & np.isfinite(counts) & (counts > 0)
    index = rows[keep] * FCI_N + cols[keep]
    unique, inverse = np.unique(index, return_inverse=True)
    return dict(zip(unique.tolist(), np.bincount(inverse, weights=counts[keep]).tolist()))


def add_counts(*parts):
    """La somme de plusieurs fichiers décodés (fenêtres de 10 minutes qui se suivent)."""
    total = {}
    for part in parts:
        for key, value in part.items():
            total[key] = total.get(key, 0.0) + value
    return total


def lightning_levels(counts, levels=NIVEAUX_ECLAIRS):
    """{niveau : nombre de flashs (float32) sur la grille du niveau}. Chaque pixel de FCI va au point du niveau le plus proche
    de son centre ; un point garde le plus grand nombre de ses pixels (un flash qui couvre un pixel couvre le point)."""
    keys = np.fromiter(counts.keys(), dtype=np.int64, count=len(counts))
    values = np.fromiter(counts.values(), dtype=np.float64, count=len(counts))
    lats, lons = fci_lonlat(keys // FCI_N, keys % FCI_N)
    out = {}
    for level in levels:
        grid = calc.level_grid(level)
        field = np.zeros(grid.shape, dtype=np.float32)
        ok = np.isfinite(lats) & np.isfinite(lons)
        r = np.rint((grid.lat_n - lats[ok]) / grid.step).astype(np.int64)
        c = np.rint((lons[ok] - grid.lon_o) / grid.step).astype(np.int64)
        inside = (r >= 0) & (r < grid.nlat) & (c >= 0) & (c < grid.nlon)
        np.maximum.at(field, (r[inside], c[inside]), values[ok][inside].astype(np.float32))
        out[level] = field
    return out


def red_of(counts):
    """Le rouge d'une tuile d'éclairs : racine jusqu'à ECLAIRS_MAX (contrat, 7)."""
    return np.round(255 * np.sqrt(np.clip(np.nan_to_num(counts), 0, ECLAIRS_MAX) / ECLAIRS_MAX)).astype(np.uint8)


def read_lightning(moment, connexion, log=print, opener=_open):
    """Les éclairs de l'image [moment], somme des fenêtres [H - 10, H] et [H, H + 10] : {niveau : nombre de flashs} ou None
    (un des deux fichiers pas encore au Data Store, ou illisible ; l'image attend un passage suivant). Jamais d'exception."""
    counts = read_lightning_counts(moment, connexion, log, opener)
    return lightning_levels(counts) if counts is not None else None


def read_lightning_counts(moment, connexion, log=print, opener=_open):
    """Comme read_lightning, mais les nombres par pixel de FCI (avant le report sur les niveaux), ou None."""
    if connexion is None:
        return None
    parts = []
    for start in (moment - FENETRE, moment):
        try:
            data = fetch(connexion, ECLAIRS, start, start + FENETRE, opener)
        except Exception as error:  # noqa: BLE001 (réseau ou Data Store : le type seulement)
            log(f"  éclairs : Data Store en échec ({type(error).__name__})")
            return None
        if data is None:
            log(f"  éclairs : fenêtre de {start:%H:%M} pas encore au Data Store")
            return None
        try:
            parts.append(decode_afa(data))
        except ProduitIllisible as error:
            log(f"  éclairs : {error}")
            return None
    return add_counts(*parts)


def flip_counts(counts, east_west=False, north_south=False):
    """Les mêmes éclairs retournés sur la grille de FCI (contrôle de l'orientation)."""
    out = {}
    for key, value in counts.items():
        row, col = divmod(key, FCI_N)
        row = FCI_N - 1 - row if north_south else row
        col = FCI_N - 1 - col if east_west else col
        out[row * FCI_N + col] = value
    return out


def lightning_orientation(counts, temperature, threshold=-30.0, level=1):
    """L'accord des éclairs avec les sommets froids de l'infrarouge (passage diagnostic), dans les quatre orientations : part
    des points du niveau [level] où il y a des éclairs et dont la température de brillance (°C, grille du niveau) est sous
    [threshold]. Les éclairs naissent sous les nuages d'orage, aux sommets froids : la bonne orientation l'emporte."""
    out = {}
    for label, ew, ns in (("tel quel", False, False), ("est-ouest retourné", True, False),
                          ("nord-sud retourné", False, True), ("les deux retournés", True, True)):
        field = lightning_levels(flip_counts(counts, ew, ns), levels=(level,))[level]
        lit = (field > 0) & np.isfinite(temperature)
        out[label] = float((temperature[lit] < threshold).mean()) if lit.any() else float("nan")
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Masque de nuages

def meanings_of(var):
    """{valeur : sens} d'une variable de classes : le type énuméré netCDF (comme satpy, import_enum_information), sinon
    flag_values et flag_meanings (CF). Lève ProduitIllisible sans l'un ni l'autre : rien n'est supposé."""
    import h5py

    enum = h5py.check_enum_dtype(var.dtype)
    if enum:
        return {int(value): str(name) for name, value in enum.items()}
    values, meanings = var.attrs.get("flag_values"), var.attrs.get("flag_meanings")
    if values is None or meanings is None:
        raise ProduitIllisible("CLM : ni type énuméré, ni flag_values et flag_meanings")
    if isinstance(meanings, (bytes, np.bytes_)):
        meanings = meanings.decode()
    words, values = str(meanings).split(), np.atleast_1d(values).tolist()
    if len(words) != len(values):
        raise ProduitIllisible(f"CLM : {len(values)} valeurs pour {len(words)} sens")
    return {int(value): word for value, word in zip(values, words)}


def class_of(meaning):
    """La classe de la recette d'un sens du fichier : NUAGE s'il parle de nuage sans dire qu'il n'y en a pas ; CLAIR pour un
    ciel clair ou sans nuage ; NEIGE pour la neige ou la glace sans nuage ; INCONNU pour le reste (espace, pas de donnée,
    poussière, cendre...), où l'opacité est gardée."""
    w = meaning.lower().replace("-", "_").replace(" ", "_")
    no_cloud = any(k in w for k in ("clear", "cloud_free", "cloudfree", "no_cloud", "not_cloud", "free"))
    if "cloud" in w and not no_cloud:
        return NUAGE
    if no_cloud:
        return CLAIR
    if "snow" in w or "ice" in w:
        return NEIGE
    return INCONNU


def classes_of(var):
    """{valeur : INCONNU, CLAIR, NUAGE ou NEIGE} d'après les sens du fichier (meanings_of). Lève ProduitIllisible si aucun
    sens ne dit clair ou nuage."""
    meanings = meanings_of(var)
    out = {value: class_of(meaning) for value, meaning in meanings.items()}
    if CLAIR not in out.values() or NUAGE not in out.values():
        raise ProduitIllisible(f"CLM : classes non reconnues ({', '.join(f'{v}={m}' for v, m in sorted(meanings.items()))})")
    return out


class Masque:
    """Un masque de nuages décodé : codes INCONNU, CLAIR, NUAGE, NEIGE sur la grille de FCI (axes en mètres geos). [sens] :
    {valeur du fichier : sens}, pour le journal."""

    def __init__(self, codes, nx, ny, h=GEOS_H, a=GEOS_A, b=GEOS_B, sens=None):
        self.codes, self.nx, self.ny, self.h, self.a, self.b = codes, nx, ny, h, a, b
        self.sens = sens or {}

    def mirrored(self, east_west=False, north_south=False):
        """Le même masque retourné (contrôle de l'orientation au passage diagnostic)."""
        return Masque(self.codes, -self.nx if east_west else self.nx, -self.ny if north_south else self.ny,
                      self.h, self.a, self.b, self.sens)

    def on(self, lats, lons):
        """Les codes aux points lats x lons, au pixel le plus proche ; INCONNU hors du disque ou de la grille."""
        x, y = pluie.geos_forward(lats, lons, self.h, self.a, self.b)
        rows = np.rint((y - self.ny[0]) / (self.ny[1] - self.ny[0]))
        cols = np.rint((x - self.nx[0]) / (self.nx[1] - self.nx[0]))
        ok = np.isfinite(rows) & np.isfinite(cols)
        r = np.where(ok, rows, -1).astype(np.int64)
        c = np.where(ok, cols, -1).astype(np.int64)
        inside = ok & (r >= 0) & (r < self.codes.shape[0]) & (c >= 0) & (c < self.codes.shape[1])
        out = np.zeros(r.shape, dtype=np.uint8)
        out[inside] = self.codes[r[inside], c[inside]]
        return out


def _scaled(dataset):
    """Les valeurs d'une variable avec scale_factor et add_offset appliqués (h5py lit les entiers bruts)."""
    raw = np.asarray(dataset[()], dtype=float)
    scale = dataset.attrs.get("scale_factor")
    offset = dataset.attrs.get("add_offset")
    scale = float(np.atleast_1d(scale)[0]) if scale is not None else 1.0
    offset = float(np.atleast_1d(offset)[0]) if offset is not None else 0.0
    return raw * scale + offset


def decode_clm(data):
    """Un fichier CLM -> Masque. La variable est cloud_state (sinon la seule variable 2D de classes) ; ses sens viennent de son
    type énuméré (ou de flag_values et flag_meanings) ; une valeur sans sens (le remplissage, -127) est INCONNU. Axes x et y du
    fichier, mis à l'échelle, x pris en -x comme le fait satpy (colonne 0 à l'ouest), en mètres geos ; sans eux, la grille de
    2 km de FCI. Lève ProduitIllisible."""
    import h5py

    try:
        with h5py.File(io.BytesIO(data), "r") as nc:
            def is_classes(obj):
                return isinstance(obj, h5py.Dataset) and obj.ndim == 2 and (
                    h5py.check_enum_dtype(obj.dtype) is not None or "flag_meanings" in obj.attrs)

            if "cloud_state" in nc and nc["cloud_state"].ndim == 2:
                var = nc["cloud_state"]
            else:
                candidates = [name for name, obj in nc.items() if is_classes(obj)]
                if not candidates:
                    raise ProduitIllisible("CLM : pas de variable 2D de classes")
                var = nc[candidates[0]]
            meanings = meanings_of(var)
            classes = classes_of(var)
            raw = np.asarray(var[()]).astype(np.int64)
            codes = np.full(raw.shape, INCONNU, dtype=np.uint8)
            for value, code in classes.items():
                codes[raw == value] = code
            if "x" in nc and "y" in nc and nc["x"].ndim == 1 and nc["y"].ndim == 1:
                nx, ny, _ = pluie.axes_in_metres(-_scaled(nc["x"]), _scaled(nc["y"]), GEOS_H)
            else:
                centre = (FCI_N - 1) / 2
                nx = (np.arange(codes.shape[1]) - centre) * FCI_PAS * GEOS_H
                ny = (centre - np.arange(codes.shape[0])) * FCI_PAS * GEOS_H
    except ProduitIllisible:
        raise
    except pluie.PluieIllisible as error:
        raise ProduitIllisible(f"CLM : {error}") from error
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise ProduitIllisible(f"CLM illisible ({type(error).__name__})") from error
    if codes.shape != (len(ny), len(nx)):
        raise ProduitIllisible(f"CLM : codes de {codes.shape}, axes de {len(ny)} x {len(nx)}")
    return Masque(codes, nx, ny, sens=meanings)


def orientation_agreement(mask, opacity, lats, lons, step=4):
    """L'accord du masque avec l'opacité de l'infrarouge (passage diagnostic), dans les quatre orientations : part des
    points décidés (clair ou nuage au masque, opacité connue) où "nuage" va avec une opacité de plus de 0,3. La bonne
    orientation doit l'emporter nettement. Un point sur [step] dans chaque sens."""
    lats, lons = np.asarray(lats)[::step], np.asarray(lons)[::step]
    op = np.asarray(opacity)[::step, ::step]
    out = {}
    for label, ew, ns in (("tel quel", False, False), ("est-ouest retourné", True, False),
                          ("nord-sud retourné", False, True), ("les deux retournés", True, True)):
        codes = mask_on(mask.mirrored(ew, ns), lats, lons)
        decided = ((codes == CLAIR) | (codes == NUAGE)) & np.isfinite(op)
        agree = ((codes == NUAGE) == (op > 0.3))[decided]
        out[label] = float(agree.mean()) if agree.size else float("nan")
    return out


def read_mask(moment, connexion, log=print, opener=_open):
    """Le masque de nuages du cycle de l'image [moment] (fenêtre [H, H + 10]), ou None. Jamais d'exception."""
    if connexion is None:
        return None
    try:
        data = fetch(connexion, MASQUE, moment, moment + FENETRE, opener)
    except Exception as error:  # noqa: BLE001
        log(f"  masque de nuages : Data Store en échec ({type(error).__name__})")
        return None
    if data is None:
        log(f"  masque de nuages : {moment:%H:%M} pas encore au Data Store, image sans masque")
        return None
    try:
        return decode_clm(data)
    except ProduitIllisible as error:
        log(f"  masque de nuages : {error}, image sans masque")
        return None


def mask_on(mask, lats, lons, rows_per_block=500):
    """Les codes du masque sur une grille lats x lons, par blocs de lignes (comme la pluie)."""
    lats = np.asarray(lats, dtype=float)
    out = np.zeros((len(lats), len(lons)), dtype=np.uint8)
    for start in range(0, len(lats), rows_per_block):
        out[start:start + rows_per_block] = mask.on(lats[start:start + rows_per_block], lons)
    return out


def apply_mask(opacity, codes):
    """La recette avec le masque (contrat, 7) : opacité fermée (0) là où le masque dit ciel clair ou neige, gardée ailleurs
    (nuage, inconnu, hors du disque). Les points sans donnée restent sans donnée."""
    closed = (codes == CLAIR) | (codes == NEIGE)
    return np.where(closed & np.isfinite(opacity), np.float32(0), opacity).astype(np.float32)


# ---------------------------------------------------------------------------------------------------------------------
# Diagnostic (entrée diagnostic de satellite.yml) : structure des vrais fichiers, pour confirmer ce que ce module suppose

def latest_window(collection, now, opener=_open, tries=12):
    """Le début de la dernière fenêtre de 10 minutes parue au Data Store pour [collection], en remontant depuis [now] ; None
    sur [tries] fenêtres. Les fichiers paraissent parfois une heure après la fin de leur fenêtre (3 décembre 2026)."""
    end = now.replace(minute=now.minute - now.minute % 10, second=0, microsecond=0)
    for k in range(tries):
        start = end - (k + 1) * FENETRE
        if search(collection, start, start + FENETRE, opener) is not None:
            return start
    return None


def describe_structure(data, label, log=print):
    """La structure seule d'un fichier netCDF du Data Store, au journal : attributs globaux (bornés), variables (type, forme,
    attributs), et pour chaque variable numérique le minimum, le maximum et des centiles bruts. Rien d'autre (ni réponse du
    Data Store, ni identifiant, ni jeton). Jamais d'exception : une erreur ne journalise que son type."""
    import h5py

    log(f"  diagnostic {label} : fichier de {len(data)} octets")
    try:
        with h5py.File(io.BytesIO(data), "r") as nc:
            for key in sorted(nc.attrs):
                log(f"    global {key} = {pluie._shown(nc.attrs[key])}")

            def visit(name, obj):
                if not isinstance(obj, h5py.Dataset):
                    return
                log(f"    variable {name} : {obj.dtype} {obj.shape}")
                enum = h5py.check_enum_dtype(obj.dtype)
                if enum:
                    log(f"      type énuméré : {', '.join(f'{v}={k}' for k, v in sorted(enum.items(), key=lambda kv: kv[1]))}")
                for key in sorted(obj.attrs):
                    if key in ("DIMENSION_LIST", "REFERENCE_LIST", "_Netcdf4Dimid", "_Netcdf4Coordinates"):
                        continue
                    log(f"      {key} = {pluie._shown(obj.attrs[key])}")
                if obj.dtype.kind in "iuf" and obj.size and obj.size <= 40_000_000:
                    log(f"      valeurs brutes : {pluie._summary(np.asarray(obj[()], dtype=np.float64))}")

            nc.visititems(visit)
    except Exception as error:  # noqa: BLE001 (le type seulement)
        log(f"  diagnostic {label} : structure illisible ({type(error).__name__})")


def diagnose(connexion, now, log=print, opener=_open, tries=6):
    """Le diagnostic de B' : la structure du dernier fichier de LI AFA et du dernier masque de nuages parus (fenêtres de 10
    minutes en remontant depuis [now]), puis ce qu'en tire le décodage de ce module. Jamais d'exception."""
    if connexion is None:
        log("  diagnostic B' : pas de connexion au Data Store")
        return
    end = now.replace(minute=now.minute - now.minute % 10, second=0, microsecond=0)
    for collection, label, decoder in ((ECLAIRS, "LI AFA", decode_afa), (MASQUE, "CLM", decode_clm)):
        for k in range(tries):
            start = end - (k + 1) * FENETRE
            try:
                data = fetch(connexion, collection, start, start + FENETRE, opener)
            except Exception as error:  # noqa: BLE001
                log(f"  diagnostic {label} : Data Store en échec ({type(error).__name__})")
                break
            if data is None:
                continue
            log(f"  diagnostic {label} : fenêtre de {start:%Y-%m-%d %H:%M} UTC")
            describe_structure(data, label, log)
            try:
                decoded = decoder(data)
            except ProduitIllisible as error:
                log(f"  diagnostic {label} : décodage en échec ({error})")
                break
            if isinstance(decoded, dict):
                log(f"  diagnostic {label} : {len(decoded)} pixels touchés, {sum(decoded.values()):.0f} flashs-pixels en tout")
            else:
                log(f"  diagnostic {label} : sens lus : {', '.join(f'{v}={m} ({class_of(m)})' for v, m in sorted(decoded.sens.items()))}"
                    f" (classes : 0 inconnu, 1 clair, 2 nuage, 3 neige)")
                shares = {name: float((decoded.codes == code).mean()) for name, code in
                          (("inconnu", INCONNU), ("clair", CLAIR), ("nuage", NUAGE), ("neige", NEIGE))}
                log(f"  diagnostic {label} : " + ", ".join(f"{n} {v:.1%}" for n, v in shares.items()))
            break
        else:
            log(f"  diagnostic {label} : aucun fichier sur les {tries} dernières fenêtres")
