"""Grilles des modèles fins et regrillage vers les tuiles, au plus proche voisin.

Chaque modèle publie ses valeurs sur sa propre grille ; les tuiles de Mawsim sont sur des grilles régulières alignées sur
les degrés ronds depuis 90° sud et 180° ouest (outils.py). Ce module décrit les grilles des sources, calcule une fois pour
chaque modèle l'indice du centre le plus proche de chaque point de tuile (comme regrille.py pour ICON mondial, couloir
A6 : la valeur d'une cellule du modèle, celle que l'API d'Open-Meteo rend au point), et garde ces indices dans un fichier.

Grilles des sources (relevées le 2 décembre 2026 dans data_spatial d'Open-Meteo, ordre des points vérifié par l'altitude
des modèles, HSURF.om : l'Everest, les Alpes et le Groenland tombent à leur place, la mer à -999) :

- "reguliere" : latitudes et longitudes à pas constants, du sud au nord, d'ouest en est (ICON-2I, ARPEGE Europe) ;
- "gaussienne" : longitudes à pas constant depuis -180°, latitudes de Gauss du sud au nord (GFS 0,13°, T1534 :
  1536 x 3072) ;
- "octaedrique" : grille de Gauss réduite octaédrique d'ECMWF (O1280, 6 599 680 points, environ 9 km) : 2560
  latitudes de Gauss du nord au sud, 4 i + 16 points sur la i-ème depuis le pôle, depuis 0° de longitude ;
- "icosaedrique" : grille native d'ICON (ICON-EU, 768 608 triangles d'environ 6,5 km), centres lus dans le fichier
  fixe d'Open-Meteo (data/<jeu>/static/coordinates.om), comme regrille.py.

La fenêtre d'arrivée est un rectangle de la grille fine d'un modèle (pas `step`), aligné sur les tuiles du niveau le plus
large écrit, pour que les niveaux plus larges se déduisent par moyenne (`coarsen`) sans décalage. Une fenêtre qui fait le
tour de la Terre ("globale") est périodique en longitude, comme les grilles d'ICON mondial.

Hors du domaine d'un modèle régional, le plus proche voisin prolonge les valeurs du bord : les tuiles n'ont jamais de
trou, et l'entrée d'index donne la zone valide (`zone`), que l'app ne dépasse pas.
"""
import dataclasses
import hashlib
import os
import time

import numpy as np

import regrille

VERSION = 1  # change quand le calcul des indices change : les indices gardés sont refaits
EARTH_KM = 6371.0


class GridError(regrille.GridError):
    """La grille d'une heure ne correspond pas à celle que décrit le catalogue des modèles."""


@dataclasses.dataclass(frozen=True)
class Source:
    """La grille d'un jeu de données d'Open-Meteo."""
    kind: str  # "reguliere", "gaussienne", "octaedrique", "icosaedrique"
    shape: tuple = ()  # forme des grandeurs dans le fichier horaire
    south: float = -90.0  # grille régulière : premier et dernier point
    north: float = 90.0
    west: float = -180.0
    east: float = 180.0
    octahedral: int = 0  # N de la grille octaédrique (1280 pour O1280)

    @property
    def cells(self):
        return int(np.prod(self.shape))


def octahedral_points(n):
    """Latitudes et longitudes (degrés, à plat) de la grille de Gauss réduite octaédrique O[n] d'ECMWF, dans l'ordre du
    fichier : du nord au sud, chaque latitude depuis 0° de longitude vers l'est."""
    from scipy.special import roots_legendre

    x, _ = roots_legendre(2 * n)
    lats = np.degrees(np.arcsin(x))[::-1]  # du nord au sud
    counts = [4 * i + 16 for i in range(1, n + 1)]
    counts = counts + counts[::-1]
    lat = np.repeat(lats, counts)
    lon = np.concatenate([360.0 * np.arange(count) / count for count in counts])
    return lat, (lon + 180.0) % 360.0 - 180.0


def gaussian_points(rows, cols, west=-180.0):
    """Grille de Gauss régulière (GFS) : [rows] latitudes de Gauss du sud au nord, [cols] longitudes depuis [west]."""
    from scipy.special import roots_legendre

    x, _ = roots_legendre(rows)
    lats = np.degrees(np.arcsin(x))  # du sud au nord
    lons = west + 360.0 * np.arange(cols) / cols
    return np.repeat(lats, cols), np.tile((lons + 180.0) % 360.0 - 180.0, rows)


def regular_points(source):
    rows, cols = source.shape
    lats = np.linspace(source.south, source.north, rows)
    lons = np.linspace(source.west, source.east, cols)
    return np.repeat(lats, cols), np.tile(lons, rows)


def source_points(source, coordinates=None):
    """Latitudes et longitudes des points d'une source, dans l'ordre du fichier horaire (à plat). [coordinates] : pour
    une grille icosaédrique, une fonction qui rend (lat, lon) du fichier fixe d'Open-Meteo."""
    if source.kind == "reguliere":
        return regular_points(source)
    if source.kind == "gaussienne":
        return gaussian_points(*source.shape, west=source.west)
    if source.kind == "octaedrique":
        return octahedral_points(source.octahedral)
    if source.kind == "icosaedrique":
        lat, lon = coordinates()
        if lat.size != source.cells:
            raise GridError(f"coordonnées de {lat.size} centres, le catalogue en attend {source.cells}")
        return lat, lon
    raise ValueError(f"grille inconnue : {source.kind}")


@dataclasses.dataclass(frozen=True)
class Window:
    """Un rectangle de la grille de pas [step] (degrés) alignée sur 90° sud et 180° ouest : lignes [row, row + rows) et
    colonnes [col, col + cols). Globale : toutes les longitudes, sans la colonne du méridien 180 répétée (comme les
    grilles d'ICON mondial) ; sinon la dernière ligne et la dernière colonne sont comprises."""
    step: float
    row: int
    rows: int
    col: int
    cols: int

    @property
    def is_global(self):
        return self.col == 0 and self.cols == int(round(360.0 / self.step))

    def latitudes(self):
        return -90.0 + self.step * (self.row + np.arange(self.rows, dtype=np.float64))

    def longitudes(self):
        return -180.0 + self.step * (self.col + np.arange(self.cols, dtype=np.float64))

    def key(self):
        return f"{self.step:.10g}-{self.row}-{self.rows}-{self.col}-{self.cols}"


def window_for(step, span, zone):
    """La fenêtre de pas [step] qui couvre les tuiles de côté [span] (degrés) touchant [zone] = (sud, nord, ouest, est),
    ou toute la Terre si [zone] est None."""
    per = int(round(span / step))
    if zone is None:
        return Window(step, 0, int(round(180.0 / step)) + 1, 0, int(round(360.0 / step)))
    first_row, last_row, first_col, last_col = tiles_for(span, zone)
    return Window(step, first_row * per, (last_row - first_row + 1) * per + 1, first_col * per,
                  (last_col - first_col + 1) * per + 1)


def tiles_for(span, zone):
    """Première et dernière ligne, première et dernière colonne des tuiles de côté [span] qui touchent [zone]."""
    south, north, west, east = zone
    rows, cols = int(round(180.0 / span)), int(round(360.0 / span))
    eps = 1e-9
    first_row = max(0, int(np.floor((south + 90.0) / span + eps)))
    last_row = min(rows - 1, int(np.ceil((north + 90.0) / span - eps)) - 1)
    first_col = max(0, int(np.floor((west + 180.0) / span + eps)))
    last_col = min(cols - 1, int(np.ceil((east + 180.0) / span - eps)) - 1)
    return first_row, max(first_row, last_row), first_col, max(first_col, last_col)


def unit_vectors(lat, lon):
    la, lo = np.radians(np.asarray(lat, dtype=np.float64)), np.radians(np.asarray(lon, dtype=np.float64))
    c = np.cos(la)
    return np.stack([c * np.cos(lo), c * np.sin(lo), np.sin(la)], axis=-1)


@dataclasses.dataclass
class Nearest:
    """Pour chaque point d'une fenêtre, l'indice (à plat) du point de la source le plus proche, et sa distance (km)."""
    index: np.ndarray  # (rows, cols) int32
    distance: np.ndarray  # (rows, cols) float32, km
    window: Window
    cells: int
    grid_hash: str = ""
    tag: str = ""  # ETag du fichier des coordonnées d'une grille native, quand les indices ont été faits
    fresh: bool = False  # faits pendant ce passage (pas relus) : les fichiers gardés de la même grille sont à refaire

    def apply(self, values, method=None, peak=False):
        """La grandeur [values] (à plat, dans l'ordre du fichier) sur la fenêtre. [method] est accepté pour suivre
        regrille.Weights.apply (lecture_natif.NativeReader le donne), [peak] pour suivre Block.apply : ici, toujours le
        plus proche voisin."""
        values = np.asarray(values, dtype=np.float32).reshape(-1)
        if values.size != self.cells:
            raise GridError(f"grandeur de {values.size} points, indices faits pour {self.cells}")
        return values[self.index]

    def covered(self, km):
        """Les points de la fenêtre à moins de [km] d'un point de la source (le domaine du modèle)."""
        return self.distance <= km

    def save(self, path):
        partial = path + ".part.npz"
        np.savez(partial, index=self.index, distance=self.distance.astype(np.float16),
                 meta=np.array([VERSION, self.window.row, self.window.rows, self.window.col, self.window.cols, self.cells]),
                 step=np.array(self.window.step), grid_hash=np.array(self.grid_hash), tag=np.array(self.tag))
        os.replace(partial, path)

    @classmethod
    def load(cls, path):
        with np.load(path) as data:
            version, row, rows, col, cols, cells = (int(x) for x in data["meta"])
            if version != VERSION:
                raise ValueError(f"indices de la version {version}, attendue {VERSION}")
            window = Window(float(data["step"]), row, rows, col, cols)
            tag = str(data["tag"]) if "tag" in data.files else ""
            return cls(data["index"], data["distance"].astype(np.float32), window, cells, str(data["grid_hash"]), tag)


class Block:
    """Pour une fenêtre plus large que la maille de la source : chaque point de la fenêtre prend la moyenne (ou le maximum,
    [peak]) des points de la source qui tombent dans sa maille (± un demi-pas autour de lui, la même empreinte que la
    moyenne des points d'une fenêtre fine, grilles.coarsen). Un point sans aucun point de la source (près des pôles) prend
    le plus proche voisin. Sert aux niveaux larges d'un modèle à deux fenêtres (modeles.Modele.windows) : ECMWF au 0,25°
    depuis ses 6,6 millions de points natifs, au lieu de 9,3 millions de points regrillés au 1/12° puis réduits.

    Le tri des points par maille se fait une fois par passage (environ une seconde) ; chaque grandeur coûte ensuite une
    lecture dans cet ordre et une somme (ou un maximum) par maille."""

    def __init__(self, nearest, lat, lon):
        window = nearest.window
        lat = np.asarray(lat, dtype=np.float64).reshape(-1)
        lon = (np.asarray(lon, dtype=np.float64).reshape(-1) + 180.0) % 360.0 - 180.0
        if lat.size != nearest.cells:
            raise GridError(f"{lat.size} points de source, indices faits pour {nearest.cells}")
        row = np.rint((lat + 90.0) / window.step).astype(np.int64) - window.row
        col = np.rint((lon + 180.0) / window.step).astype(np.int64)
        col = col % window.cols if window.is_global else col - window.col
        inside = np.flatnonzero((row >= 0) & (row < window.rows) & (col >= 0) & (col < window.cols))
        flat = row[inside] * window.cols + col[inside]
        # Moyennes par np.bincount (18 ms par grandeur pour ECMWF), maximums par np.maximum.reduceat dans l'ordre trié.
        self.inside = None if inside.size == lat.size else inside
        self.flat = flat
        self.size = window.rows * window.cols
        sort = np.argsort(flat, kind="stable")
        self.order = inside[sort]
        bins = flat[sort]
        self.starts = np.flatnonzero(np.r_[True, bins[1:] != bins[:-1]]) if bins.size else np.zeros(0, dtype=np.int64)
        self.present = bins[self.starts]
        self.counts = np.diff(np.r_[self.starts, bins.size])
        self.nearest = nearest
        self.window, self.cells, self.fresh = window, nearest.cells, nearest.fresh

    @property
    def empty(self):
        """Nombre de points de la fenêtre sans point de la source (pris au plus proche voisin)."""
        return self.window.rows * self.window.cols - self.present.size

    def apply(self, values, method=None, peak=False):
        values = np.asarray(values, dtype=np.float32).reshape(-1)
        if values.size != self.cells:
            raise GridError(f"grandeur de {values.size} points, indices faits pour {self.cells}")
        out = values[self.nearest.index]  # les mailles vides, puis les autres écrasées
        if peak:
            found = np.maximum.reduceat(values[self.order], self.starts)
        else:
            weights = values if self.inside is None else values[self.inside]
            found = (np.bincount(self.flat, weights=weights, minlength=self.size)[self.present] / self.counts).astype(np.float32)
        out.reshape(-1)[self.present] = found
        return out

    def covered(self, km):
        return self.nearest.covered(km)


def points_hash(lat, lon):
    digest = hashlib.sha256()
    digest.update(np.ascontiguousarray(lat, dtype=np.float32).tobytes())
    digest.update(np.ascontiguousarray(lon, dtype=np.float32).tobytes())
    return digest.hexdigest()[:16]


def build(lat, lon, window, log=print):
    """Le plus proche voisin de chaque point de [window] parmi les points (lat, lon) de la source."""
    from scipy.spatial import cKDTree

    started = time.time()
    tree = cKDTree(unit_vectors(lat, lon))
    lats, lons = window.latitudes(), window.longitudes()
    index = np.empty((window.rows, window.cols), dtype=np.int32)
    distance = np.empty((window.rows, window.cols), dtype=np.float32)
    band = max(1, 2_000_000 // window.cols)  # par bandes de lignes, pour la mémoire
    for start in range(0, window.rows, band):
        part = slice(start, min(window.rows, start + band))
        la, lo = np.meshgrid(lats[part], lons, indexing="ij")
        chord, nearest = tree.query(unit_vectors(la.reshape(-1), lo.reshape(-1)), k=1, workers=-1)
        index[part] = nearest.reshape(la.shape)
        distance[part] = (2.0 * EARTH_KM * np.arcsin(np.minimum(chord / 2.0, 1.0))).reshape(la.shape)
    log(f"  Indices du plus proche voisin calculés : {window.rows} x {window.cols} points, {len(lat)} points de source, "
        f"en {time.time() - started:.0f} s.")
    return Nearest(index, distance, window, len(lat), points_hash(lat, lon), fresh=True)


def load_or_build(folder, dataset, source, window, coordinates=None, log=print, tag=""):
    """Les indices de [dataset] vers [window], relus de [folder] s'ils conviennent, sinon calculés et gardés.

    Grille native ([coordinates] : une fonction (refresh) qui rend lat et lon du fichier fixe) : [tag] est l'ETag de ce
    fichier, lu à chaque passage, comme regrille.load_or_build. Un ETag changé fait retélécharger les coordonnées : même
    empreinte (grid_hash), les indices restent ; autre empreinte, ils sont refaits. Un ETag illisible ("") garde les
    indices tels quels : un passage n'échoue pas pour cela."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"indices-{dataset}-{window.key()}.npz")
    refresh = False
    if os.path.exists(path):
        try:
            kept = Nearest.load(path)
        except Exception as error:  # fichier abîmé ou d'une autre version
            log(f"  Indices gardés illisibles ({error}) : ils sont refaits.")
        else:
            if kept.cells != source.cells or kept.window != window:
                log("  Indices gardés pour une autre grille ou une autre fenêtre : ils sont refaits.")
                refresh = True
            elif source.kind == "icosaedrique" and tag and kept.tag != tag:
                lat, lon = source_points(source, lambda: coordinates(True))
                if points_hash(lat, lon) == kept.grid_hash:
                    first = not kept.tag
                    kept.tag = tag
                    kept.save(path)
                    log("  ETag des coordonnées relevé pour la première fois, mêmes centres : indices gardés." if first
                        else "  Coordonnées republiées à l'identique (même empreinte) : indices gardés.")
                    return kept
                log("  Coordonnées changées chez Open-Meteo (autre empreinte) : indices refaits.")
                nearest = build(lat, lon, window, log)
                nearest.tag = tag
                nearest.save(path)
                return nearest
            else:
                log(f"  Indices du plus proche voisin relus ({os.path.getsize(path) / 1048576:.0f} Mo).")
                return kept
    lat, lon = source_points(source, (lambda: coordinates(refresh)) if coordinates else None)
    nearest = build(lat, lon, window, log)
    nearest.tag = tag
    nearest.save(path)
    return nearest


def coarsen(field, factor, peak=False, periodic=False):
    """La grille [factor] fois plus large d'une fenêtre : moyenne (ou maximum, [peak]) des points autour de chaque point
    gardé, comme outils.coarser. Une fenêtre périodique (globale) passe par outils.coarser lui-même ; une fenêtre
    régionale prolonge ses bords au lieu de faire le tour de la Terre."""
    import outils

    if factor == 1:
        return field
    if periodic:
        return outils.coarser(field, factor, peak)
    pad = factor // 2
    wide = np.pad(field, pad, mode="edge")
    rows = (field.shape[0] - 1) // factor + 1
    cols = (field.shape[1] - 1) // factor + 1
    windows = [wide[dy:dy + (rows - 1) * factor + 1:factor, dx:dx + (cols - 1) * factor + 1:factor]
               for dy in range(2 * pad + 1) for dx in range(2 * pad + 1)]
    return np.max(windows, axis=0) if peak else np.mean(windows, axis=0)


def inner_zone(covered, window, outer):
    """Le plus grand rectangle (sud, nord, ouest, est), dans [outer], dont tous les points de [window] sont couverts,
    trouvé en rognant les bords un à un (d'abord le côté qui a la plus grande part de ses points hors du domaine : en
    nombre de points, un long côté presque couvert passerait avant un court côté vide). Pour une grille native dont le
    domaine n'est pas un rectangle (ICON-EU)."""
    lats, lons = window.latitudes(), window.longitudes()
    rows = np.nonzero((lats >= outer[0] - 1e-9) & (lats <= outer[1] + 1e-9))[0]
    cols = np.nonzero((lons >= outer[2] - 1e-9) & (lons <= outer[3] + 1e-9))[0]
    r0, r1, c0, c1 = rows[0], rows[-1], cols[0], cols[-1]
    while r0 < r1 and c0 < c1:
        block = covered[r0:r1 + 1, c0:c1 + 1]
        if block.all():
            break
        misses = [(~block[0]).mean(), (~block[-1]).mean(), (~block[:, 0]).mean(), (~block[:, -1]).mean()]
        side = int(np.argmax(misses))
        if side == 0:
            r0 += 1
        elif side == 1:
            r1 -= 1
        elif side == 2:
            c0 += 1
        else:
            c1 -= 1
    return float(lats[r0]), float(lats[r1]), float(lons[c0]), float(lons[c1])
