"""Regrillage d'ICON : de sa grille native (des triangles sur la sphère) à la grille régulière que lisent les familles.

Depuis le 30 novembre 2026, le DWD ne publie plus ICON que sur sa grille native icosaédrique (R03B07 pour le modèle mondial :
2 949 120 triangles d'environ 13 km). Open-Meteo la publie telle quelle (`data_spatial/dwd_icon_global_native`) : chaque
fichier horaire donne une valeur par triangle, au centre du triangle, dont la position est dans un fichier fixe
(`data/dwd_icon_global_native/static/coordinates.om`, latitude et longitude de chaque centre, 18 Mo).

Ce module refait la grille régulière d'avant : 0,125° (la finesse native d'ICON), 1441 lignes du pôle Sud au pôle Nord
et 2880 colonnes depuis -180° (un tour complet ; l'ancienne grille du DWD s'arrêtait une colonne avant 180°, que
`outils.full_circle` complétait).

Méthode, par grandeur (METHODS, et DEFAULT pour les autres). Le fichier de poids sert aux deux méthodes ci-dessous :
passer de l'une à l'autre ne demande aucun recalcul.

- "proche" (plus proche voisin), la méthode par défaut : chaque point de la grille régulière prend la valeur de la
  cellule native la plus proche. C'est la méthode du script de regrillage du DWD (CDO `gennn`), et celle de l'ancienne
  grille régulière d'ICON chez Open-Meteo : mesuré le 2 décembre 2026 sur le calcul du 30 novembre 12 h, le plus proche
  voisin de la grille native redonne l'ancienne grille à 0,0005 °C près en moyenne (seuls diffèrent les pôles, la
  colonne de 179,875° que l'ancienne grille n'avait pas, et quelques points à égale distance de deux centres), et les
  tuiles d'avant à 99,5 % des octets près. L'API d'Open-Meteo, qui nourrit l'accueil de l'app, rend elle aussi la valeur
  de la cellule la plus proche : la carte et l'accueil montrent donc le même chiffre au même endroit. C'est aussi la
  seule méthode juste pour ce qui ne s'interpole pas (codes, classes). Les niveaux plus larges des tuiles sont moyennés
  ensuite par `outils.coarser`, comme avant.
- "lineaire" (barycentrique), disponible pour une grandeur continue (dans METHODS, ou pour toutes par DEFAULT) : les
  centres des triangles sont reliés en triangles (triangulation de Delaunay sur la sphère, c'est-à-dire l'enveloppe
  convexe des points sur la sphère unité) ; chaque point de la grille régulière prend la moyenne des trois centres du
  triangle qui le contient, pondérée par ses coordonnées barycentriques. Continue et sans dépassement (une moyenne de
  trois valeurs reste entre elles), elle efface la marche d'escalier du plus proche voisin, mais elle lisse un peu et
  s'écarte de l'API : sur le même calcul, 0,12 °C d'écart moyen à l'ancienne grille (2,8 °C au 99e centile sur les
  côtes), et 12,96 °C à Tunis contre 12,1 °C pour l'API. Écartée par défaut pour cela le 2 décembre 2026.

Les poids (trois centres et trois poids par point, et le plus proche voisin) se calculent une fois, en 40 s environ,
puis sont gardés dans un fichier (`POIDS`, environ 115 Mo) que le workflow garde dans le cache d'Actions. Les appliquer à
une grandeur prend quelques dizaines de millisecondes.
"""
import hashlib
import os
import time

import numpy as np

VERSION = 1  # change quand le calcul des poids ou la grille d'arrivée change : les poids gardés sont alors refaits
STEP = 0.125  # degrés
ROWS = int(round(180 / STEP)) + 1  # 1441, du pôle Sud au pôle Nord
COLS = int(round(360 / STEP))  # 2880, depuis -180°
POIDS = "poids-{dataset}-{step}.npz"
STATIC = "https://openmeteo.s3.us-west-2.amazonaws.com/data/{dataset}/static/coordinates.om"
LINEAR, NEAREST = "lineaire", "proche"
# Méthode des grandeurs absentes de METHODS. Mesure du 2 décembre 2026 : l'ancienne grille régulière d'ICON chez
# Open-Meteo était un plus proche voisin de la grille native (écart moyen 0,0005 °C) ; NEAREST refait les tuiles
# d'avant à 99,5 % des octets près et rend au point les valeurs de l'API (l'accueil de l'app). LINEAR lisse un peu.
DEFAULT = NEAREST
# Méthode par grandeur, quand elle n'est pas DEFAULT. Le code du temps reste au plus proche voisin même si DEFAULT change.
METHODS = {"weather_code": NEAREST}
EPS = 1e-7  # tolérance des coordonnées barycentriques (un point sur une arête appartient aux deux triangles)
BATCH = 200_000


def method_of(name):
    return METHODS.get(name, DEFAULT)


def target_points(step=STEP):
    """Latitudes et longitudes (degrés) des points de la grille régulière, ligne par ligne du sud au nord."""
    rows, cols = int(round(180 / step)) + 1, int(round(360 / step))
    lat = -90.0 + step * np.arange(rows, dtype=np.float64)
    lon = -180.0 + step * np.arange(cols, dtype=np.float64)
    return np.repeat(lat, cols), np.tile(lon, rows), (rows, cols)


def unit_vectors(lat, lon):
    """Points de la sphère unité (x, y, z) pour des latitudes et longitudes en degrés."""
    la, lo = np.radians(lat), np.radians(lon)
    c = np.cos(la)
    return np.stack([c * np.cos(lo), c * np.sin(lo), np.sin(la)], axis=-1)


def barycentric(points, a, b, c):
    """Coordonnées barycentriques de [points] (n, 3) dans les triangles sphériques (a, b, c) (n, k, 3) : le rayon qui
    passe par le point coupe le plan du triangle ; trois nombres positifs ou nuls si le point est dans le triangle."""
    p = points[:, None, :] if points.ndim == 2 else points
    bc = np.cross(b, c)
    det = np.einsum("...i,...i->...", a, bc)
    det = np.where(det == 0.0, np.nan, det)  # triangle plat : jamais retenu
    wa = np.einsum("...i,...i->...", p, bc) / det
    wb = np.einsum("...i,...i->...", a, np.cross(p, c)) / det
    wc = np.einsum("...i,...i->...", a, np.cross(b, p)) / det
    return np.stack([wa, wb, wc], axis=-1)


class Weights:
    """Les poids d'un regrillage : pour chaque point de la grille d'arrivée, trois centres (index) et leurs poids
    (linéaire), et le centre le plus proche (proche voisin)."""

    def __init__(self, index, weight, nearest, shape, cells, step=STEP, grid_hash="", fallback=0):
        self.index = index  # (n, 3) int32
        self.weight = weight  # (n, 3) float32, somme 1
        self.nearest = nearest  # (n,) int32
        self.shape = tuple(shape)  # (lignes, colonnes) de la grille d'arrivée
        self.cells = int(cells)  # nombre de centres de la grille native
        self.step = float(step)
        self.grid_hash = grid_hash  # empreinte des coordonnées natives
        self.fallback = int(fallback)  # points placés par les trois plus proches voisins, faute de triangle

    def apply(self, values, method=LINEAR):
        """La grille régulière (lignes du sud au nord) d'une grandeur native [values] (un tableau de [cells] valeurs)."""
        values = np.asarray(values, dtype=np.float32).reshape(-1)
        if values.size != self.cells:
            raise ValueError(f"grille native de {values.size} points, poids faits pour {self.cells}")
        if method == NEAREST:
            out = values[self.nearest]
        else:
            g = values[self.index]
            out = g[:, 0] * self.weight[:, 0] + g[:, 1] * self.weight[:, 1] + g[:, 2] * self.weight[:, 2]
        return out.reshape(self.shape)

    def save(self, path):
        partial = path + ".part.npz"
        np.savez(partial, index=self.index, weight=self.weight, nearest=self.nearest,
                 meta=np.array([VERSION, self.shape[0], self.shape[1], self.cells, self.fallback], dtype=np.int64),
                 step=np.array(self.step), grid_hash=np.array(self.grid_hash))
        os.replace(partial, path)

    @classmethod
    def load(cls, path):
        with np.load(path) as data:
            version, rows, cols, cells, fallback = (int(x) for x in data["meta"])
            if version != VERSION:
                raise ValueError(f"poids de la version {version}, attendue {VERSION}")
            return cls(data["index"], data["weight"], data["nearest"], (rows, cols), cells, float(data["step"]),
                       str(data["grid_hash"]), fallback)


def grid_hash(lat, lon):
    digest = hashlib.sha256()
    digest.update(np.ascontiguousarray(lat, dtype=np.float32).tobytes())
    digest.update(np.ascontiguousarray(lon, dtype=np.float32).tobytes())
    return digest.hexdigest()[:16]


def build(lat, lon, step=STEP, log=print):
    """Calcule les poids du regrillage des centres natifs ([lat], [lon] en degrés) vers la grille régulière de [step]."""
    from scipy.spatial import ConvexHull, cKDTree  # seulement pour calculer les poids, une fois

    started = time.time()
    lat = np.asarray(lat, dtype=np.float64).reshape(-1)
    lon = np.asarray(lon, dtype=np.float64).reshape(-1)
    source = unit_vectors(lat, lon)
    # Triangulation de Delaunay sur la sphère : l'enveloppe convexe des points de la sphère unité.
    triangles = ConvexHull(source).simplices.astype(np.int64)
    tlat, tlon, shape = target_points(step)
    target = unit_vectors(tlat, tlon)
    tree = cKDTree(source)
    _, nearest = tree.query(target, k=1, workers=-1)
    # Pour chaque centre, les triangles dont il est un sommet (tableau complété par -1).
    flat = triangles.reshape(-1)
    order = np.argsort(flat, kind="stable")
    counts = np.bincount(flat, minlength=len(source))
    starts = np.concatenate([[0], np.cumsum(counts)[:-1]])
    around = np.full((len(source), int(counts.max())), -1, dtype=np.int64)
    around[flat[order], np.arange(flat.size) - starts[flat[order]]] = order // 3

    count = len(target)
    index = np.zeros((count, 3), dtype=np.int32)
    weight = np.zeros((count, 3), dtype=np.float32)
    found = np.zeros(count, dtype=bool)

    def locate(points, centres, batch):
        """Cherche le triangle de chaque point parmi ceux qui ont pour sommet l'un des [centres] (n, k) ; remplit
        index, weight et found pour les points trouvés."""
        for start in range(0, len(points), batch):
            part = points[start:start + batch]
            candidates = around[centres[start:start + batch]].reshape(len(part), -1)
            valid = candidates >= 0
            corners = triangles[np.where(valid, candidates, 0)]
            w = barycentric(target[part], source[corners[..., 0]], source[corners[..., 1]], source[corners[..., 2]])
            inside = valid & np.all(w >= -EPS, axis=-1)
            hit = inside.any(axis=1)
            first = np.argmax(inside, axis=1)
            rows = np.arange(len(part))
            chosen = np.clip(w[rows, first], 0.0, None)
            chosen = chosen / np.where(hit, chosen.sum(axis=1), 1.0)[:, None]
            index[part[hit]] = corners[rows, first][hit]
            weight[part[hit]] = chosen[hit]
            found[part[hit]] = True

    # Le triangle d'un point a presque toujours pour sommet le centre le plus proche ; sinon (triangles étirés, environ
    # un point sur six ici, la grille native ayant beaucoup de centres à égale distance), l'un des six plus proches.
    locate(np.arange(count), nearest[:, None], BATCH)
    missing = np.nonzero(~found)[0]
    retried = missing.size
    if missing.size:
        _, near = tree.query(target[missing], k=6, workers=-1)
        locate(missing, near, BATCH // 8)
    # En dernier recours (jamais vu sur la grille d'ICON) : les trois centres les plus proches, pondérés par l'inverse
    # de la distance.
    missing = np.nonzero(~found)[0]
    if missing.size:
        distances, near = tree.query(target[missing], k=3, workers=-1)
        inverse = 1.0 / np.maximum(distances, 1e-12)
        index[missing], weight[missing] = near, inverse / inverse.sum(axis=1, keepdims=True)
    log(f"  Poids du regrillage calculés : {count} points, {len(triangles)} triangles, {retried} points cherchés plus "
        f"loin, {missing.size} sans triangle, en {time.time() - started:.0f} s.")
    return Weights(index, weight, nearest.astype(np.int32), shape, len(source), step, grid_hash(lat, lon), missing.size)


def read_coordinates(path):
    """Latitudes et longitudes des centres natifs, du fichier fixe d'Open-Meteo (coordinates.om : lat et lon)."""
    from omfiles import OmFileReader

    reader = OmFileReader.from_path(path)
    try:
        def read(name):
            child = reader.get_child_by_name(name)
            return np.asarray(child.read_array(tuple(slice(None) for _ in child.shape)), dtype=np.float32).reshape(-1)
        return read("lat"), read("lon")
    finally:
        reader.close()


def download_coordinates(dataset, folder, download):
    path = os.path.join(folder, f"coordonnees-{dataset}.om")
    if not os.path.exists(path):
        download(STATIC.format(dataset=dataset), path)
    return path


def load_or_build(folder, dataset, cells, download, step=None, log=print):
    """Les poids pour [dataset] ([cells] centres natifs) : relus du dossier [folder] s'ils y sont et conviennent,
    sinon calculés (après le téléchargement des coordonnées) et gardés dans ce dossier. [step] : STEP par défaut."""
    step = STEP if step is None else step
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, POIDS.format(dataset=dataset, step=f"{step:g}"))
    if os.path.exists(path):
        try:
            weights = Weights.load(path)
            if weights.cells == cells and abs(weights.step - step) < 1e-9:
                log(f"  Poids du regrillage relus ({os.path.getsize(path) / 1048576:.0f} Mo).")
                return weights
            log(f"  Poids gardés pour {weights.cells} centres, la grille en a {cells} : ils sont refaits.")
        except Exception as error:  # fichier abîmé ou d'une autre version
            log(f"  Poids gardés illisibles ({error}) : ils sont refaits.")
    lat, lon = read_coordinates(download_coordinates(dataset, folder, download))
    if lat.size != cells:
        raise ValueError(f"coordonnées de {lat.size} centres, la grille en a {cells}")
    weights = build(lat, lon, step, log)
    weights.save(path)
    return weights
