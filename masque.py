"""Le masque exact de la mer, fait une fois par l'atelier : pour chaque pixel, sa part de mer ouverte et sa part d'eau fermée.

Pour quoi : la température corrigée par le relief (l'app) sépare la terre de la mer. La côte d'un modèle météo est fausse d'une
maille (2 à 13 km) : là où il la place au large, la vraie mer prend la valeur de la terre. Ce masque donne la côte que dessine le
fond de carte (les polygones de terre d'OpenStreetMap, ceux du relief, relief.py) et dit quelles eaux sont reliées au large.

Chaque pixel (PNG RVB, sans alpha) : rouge = part du pixel en mer ouverte, vert = part en eau fermée, bleu = part en eau intérieure,
en 255es ; la terre est le reste (255 - rouge - vert - bleu). Un lecteur qui ignore le bleu y voit de la terre.

  - mer ouverte : l'eau reliée au large par la règle de la carte de la mer de l'app (SeaReach) : un passage de moins de
    2 x CLEARANCE (350 m) ne relie rien. Le large : les points où les quatre mailles du modèle de température de l'eau sont en
    mer (mer.open_sea, les départs de la carte de la mer) et, là où ce modèle n'a pas d'eau à moins d'une maille (la mer
    Caspienne), l'eau à plus de FAR (10 km) de toute terre ;
  - eau fermée : la mer d'OpenStreetMap que la règle ne relie pas au large (une lagune derrière un passage étroit, un port
    fermé, un chenal) ;
  - eau intérieure (avec --eaux, dans la zone fine) : une eau dormante et permanente qu'OpenStreetMap dessine dans la terre (lac, lagune
    cartographiée en lac, réservoir, étang), lue chez Overture Maps (masque.py eaux ; règle : inland_reason) ; elle ne passe pas par la
    règle de SeaReach. Au niveau fin, un pixel n'a qu'une eau : un pixel de jonction prend toute son eau dans la plus grande part ;
  - terre : le reste (les sebkhas, les chotts, les salines, les zones humides, les cours d'eau sont de la terre).

Les niveaux (LEVELS), du plus large au plus fin, chacun sur la grille z/x/y de Web Mercator avec sa taille de tuile :

  racine  zoom 0, 256 px   (un pixel : une tuile du zoom 8)        le monde, toujours publiée ;
  monde   zoom 6, 1 024 px (le pixel du zoom 8 : 490 m à 37° N)     le monde ;
  zone    zoom 8, 1 024 px (le pixel du zoom 10 : 122 m)            la zone fine ;
  fin     zoom 10, 1 024 px (le pixel du zoom 12 : 30,5 m)          la zone fine.

La zone fine est celle du relief au zoom 10 (relief.LAYERS : Méditerranée, Maghreb, Proche-Orient), calée sur les bords des tuiles
du zoom 8. Un pixel d'un niveau est la moyenne de 4 x 4 pixels du niveau plus fin (256 x 256 pour la racine), tous dans une même
tuile de ce niveau : une tuile uniforme n'est pas publiée, le niveau plus large a sa valeur au même endroit. La racine l'est
toujours. Le format pour l'app : couloirs/format-masque-mer.md.

Comment, par blocs avec marges (une tuile et une bande autour), la connexité étant celle de toute la zone :

  1. passe A, chaque tuile avec sa marge : les polygones dessinés à 4 x 4 puis comptés (seizièmes de terre : bord fondu) ;
     l'eau profonde, à plus du rayon (350 m) de tout pixel qui n'est pas entièrement de l'eau ; ses morceaux numérotés ;
  2. les morceaux sont joints d'une tuile à l'autre par leurs bords (union-find) : un morceau est relié au large s'il est joint,
     par n'importe quel chemin de la zone, à un morceau qui contient un point du large. Rien ne dépend de la fenêtre d'une tuile ;
  3. passe B, chaque tuile : l'eau reliée reprend son bord jusqu'à la côte, comme dans SeaReach (l'eau entière à moins du rayon,
     quelques pas de plus dans les angles, les pixels de côte qui la touchent), avec les bandes des tuiles voisines. Le rayon et le
     nombre de pas sont pris ligne par ligne : le résultat ne dépend pas du découpage en tuiles.

Le niveau fin est calculé sur la zone et un anneau d'une tuile autour (les bords de la zone ont leurs voisines). Le niveau du monde
est calculé de même à sa propre finesse (polygones simplifiés) : le rayon y passe sous le pixel aux latitudes moyennes, un
passage d'un pixel d'eau entière relie. Dans la zone fine, le monde et la racine sont les moyennes du niveau fin.

Usage :
    python masque.py large --sortie FICHIER.om
    python masque.py eaux --sortie EAUX.pkl [--bornes O S E N] [--cache DOSSIER]   (les eaux intérieures, chez Overture Maps)
    python masque.py fabriquer --simplifies DOSSIER --complets DOSSIER --large FICHIER.om [--eaux EAUX.pkl] --sortie TUILES [--travail D] [--processus N]
    python masque.py essai --bornes O S E N --complets DOSSIER --large FICHIER.om [--eaux EAUX.pkl] --sortie DOSSIER [--travail D] [--processus N]
"""
import argparse
import concurrent.futures
import datetime as dt
import io
import json
import math
import os
import pickle
import re
import shutil
import sys
import time

import numpy as np
from PIL import Image

import relief

ORIGIN = relief.ORIGIN
CLEARANCE = 350.0  # m : demi-largeur du plus étroit passage qui relie encore deux eaux (SeaReach.CLEARANCE_METERS de l'app)
FAR = 10_000.0  # m : là où le modèle de la mer n'a pas d'eau du tout, le large est l'eau à plus de 10 km de toute terre
SUPERSAMPLE = 4
FULL = SUPERSAMPLE * SUPERSAMPLE  # en seizièmes : un pixel entièrement de terre
RELIEF_ZONE = (-18.0, 14.0, 62.0, 48.0)  # la zone fine du relief (relief.LAYERS, zoom 10)
WORKER = "mawsim-masque"
MANIFEST = "masque.json"
KIND = "seamask"
MANIFEST_VERSION = 1
ENCODING = "rg-parts"  # rouge : part de mer ouverte, vert : part d'eau fermée, bleu : part d'eau intérieure (champ "inland"), en 255es
SOURCE_TEXT = ("Masque de la mer : côtes (c) contributeurs OpenStreetMap (ODbL), large d'après le modèle océanique de Météo-France "
               "(Open-Meteo, CC BY 4.0)")
# La mention que demande Overture pour son thème base : "(c) OpenStreetMap contributors, Overture Maps Foundation" (docs.overturemaps.org/attribution).
SOURCE_TEXT_INLAND = ("Masque de la mer : côtes et eaux intérieures (c) contributeurs OpenStreetMap (ODbL), eaux intérieures par Overture Maps "
                      "Foundation, large d'après le modèle océanique de Météo-France (Open-Meteo, CC BY 4.0)")
OVERTURE = "s3://overturemaps-us-west-2/release/{release}/theme=base/type=water/*.parquet"
OVERTURE_CATALOG = "https://stac.overturemaps.org/catalog.json"
# Les eaux dormantes et permanentes : natural=water, sans water=* ou avec l'une de ces valeurs (lacs, lagunes cartographiées en lac,
# bras morts, étangs, réservoirs). Pas les cours d'eau, les canaux, les bassins de rétention, les eaux usées, les piscines.
STANDING = ("lake", "lagoon", "oxbow", "pond", "reservoir", "fishpond")
# Les valeurs qui disent seulement "de l'eau" : comme sans water=*. Une valeur composée ("lake;pond", "pond/lake") est gardée si chacune
# de ses parties l'est.
GENERIC = ("yes", "water", "natural")
# Une sebkha ou un chott est une eau salée intermittente : OpenStreetMap ne le dit pas toujours (la sebkha de Séjoumi et celle de l'Ariana
# ne portent que natural=water, le 1er novembre 2026). Le nom le dit : sebkha, sabkha, sebkhet, chott, en lettres latines ou arabes.
SALT_FLAT = re.compile(r"sebkh|sabkh|sebkr|sabkr|sebkha|chott|shott|سبخ|شط")
# Les valeurs d'un pixel, cumulées : (rouge, rouge + vert, rouge + vert + bleu), soit (mer ouverte, toute la mer, toute l'eau). Cumulées,
# leurs moyennes arrondies gardent l'ordre (rouge <= rouge + vert <= toute l'eau <= 255) et une valeur uniforme le reste exactement.
# Les valeurs uniformes : terre, mer ouverte, eau fermée, eau intérieure.
LAND, OPEN, CLOSED, INLAND = (0, 0, 0), (255, 255, 255), (0, 255, 255), (0, 0, 255)
# Seizièmes d'eau d'un pixel (0 à 16) en 255es.
WATER = np.rint(np.arange(FULL + 1) * 255.0 / FULL).astype(np.uint8)


# --- la grille -----------------------------------------------------------------------------------------------------------------------

def tile_columns(z, bounds):
    """Les colonnes des tuiles du zoom [z] dont le centre est dans [bounds] (ouest inclus, est exclu)."""
    (x0, x1), _ = relief.tile_range(z, bounds)
    west, _, east, _ = bounds
    return [x for x in range(x0, x1 + 1) if west <= (x + 0.5) / 2 ** z * 360.0 - 180.0 < east]


def tile_rows(z, bounds):
    """Les lignes des tuiles du zoom [z] dont le centre est dans [bounds] (sud inclus, nord exclu)."""
    _, (y0, y1) = relief.tile_range(z, bounds)
    _, south, _, north = bounds
    return [y for y in range(y0, y1 + 1) if south <= relief.tile_center(z, 0, y)[1] < north]


def snap(bounds, z):
    """Les bornes des tuiles du zoom [z] dont le centre est dans [bounds] : la zone calée sur leurs bords. Les tuiles des zooms plus
    fins de centre dans la zone calée sont alors exactement les filles de celles du zoom [z]."""
    xs, ys = tile_columns(z, bounds), tile_rows(z, bounds)
    n = 2 ** z
    return (xs[0] / n * 360.0 - 180.0, relief.row_latitude(z, ys[-1] + 1), (xs[-1] + 1) / n * 360.0 - 180.0, relief.row_latitude(z, ys[0]))


ZONE = snap(RELIEF_ZONE, 8)  # (-18,28125, 13,92 N, 61,875, 47,99 N)

# Les niveaux, du plus large au plus fin. "pixel" : le zoom dont la tuile de 256 px a les mêmes pixels.
LEVELS = (
    {"id": "racine", "zoom": 0, "size": 256, "bounds": relief.WORLD},
    {"id": "monde", "zoom": 6, "size": 1024, "bounds": relief.WORLD},
    {"id": "zone", "zoom": 8, "size": 1024, "bounds": ZONE},
    # Tuiles de 1 024 pixels au zoom 10 (choix de l'utilisateur, 7 décembre 2026) : quatre fois moins de pixels à décoder par tuile sur le
    # téléphone que celles de 2 048 au zoom 9 recommandées par l'étude, pour les mêmes pixels et un seul Worker.
    {"id": "fin", "zoom": 10, "size": 1024, "bounds": ZONE},
)


def level(ident, levels=LEVELS):
    return next(item for item in levels if item["id"] == ident)


def pixel_zoom(lvl):
    """Le zoom dont la tuile de 256 pixels a les pixels du niveau : 0, 8, 10 et 12."""
    return lvl["zoom"] + int(round(math.log2(lvl["size"] / 256)))


def pixel_size(lvl):
    """Le côté d'un pixel du niveau, en mètres Mercator (au sol : multiplier par le cosinus de la latitude)."""
    return 2 * ORIGIN / (lvl["size"] * 2 ** lvl["zoom"])


def row_latitudes(lvl, row0, count):
    """Latitude (degrés) du centre des lignes de pixels [row0, row0 + count) du niveau, bornée à la grille."""
    n = lvl["size"] * 2 ** lvl["zoom"]
    rows = np.clip(np.arange(row0, row0 + count), 0, n - 1) + 0.5
    return np.degrees(np.arctan(np.sinh(np.pi * (1.0 - 2.0 * rows / n))))


def radius_px(lvl, lat):
    """Le rayon (CLEARANCE) en pixels du niveau, à la latitude [lat] (degrés, nombre ou tableau)."""
    return CLEARANCE / (pixel_size(lvl) * np.cos(np.radians(lat)))


def steps_for(radius):
    """Les pas de plus dans l'eau entière qui rattrapent le fond des angles rentrants (SeaReach)."""
    return max(2, int(0.45 * radius) + 1)


def steps_rows(radius_rows):
    """steps_for ligne par ligne, comme le rayon : le résultat ne dépend pas du découpage en tuiles (pris à la ligne du milieu de chaque
    tuile, le nombre de pas changeait vers 34,6° N d'une rangée de tuiles de 1 024 pixels à sa mère de 2 048, le 7 décembre 2026)."""
    return np.maximum(2, np.floor(0.45 * np.asarray(radius_rows, dtype=np.float64)).astype(np.int64) + 1)


def margin_for(lvl, max_lat):
    """La marge (pixels) d'une tuile : le rayon, les pas des angles et deux pixels, au rayon le plus grand du niveau (le plus au nord).
    La passe B lit les voisines sur cette largeur, la passe A dessine la tuile avec elle : l'eau profonde y est exacte dans la tuile."""
    radius = float(radius_px(lvl, max_lat))
    return math.ceil(radius) + steps_for(radius) + 2


def tile_file(folder, x, y):
    return os.path.join(folder, f"{x}-{y}.npz")


# --- le dessin -------------------------------------------------------------------------------------------------------------------------

def _edges(rings, sub, col0, row0, supersample):
    """Les arêtes orientées (x0, y0, x1, y1) des contours, en sous-pixels de la fenêtre : extérieur dans un sens, trou dans l'autre."""
    starts_x, starts_y, ends_x, ends_y = [], [], [], []
    for coords, filled in rings:
        if len(coords) < 4:
            continue
        xs = (coords[:, 0] + ORIGIN) / sub - col0 * supersample
        ys = (ORIGIN - coords[:, 1]) / sub - row0 * supersample
        area = float(np.dot(xs[:-1], ys[1:]) - np.dot(xs[1:], ys[:-1]))
        if (area > 0) != filled:
            xs, ys = xs[::-1], ys[::-1]
        starts_x.append(xs[:-1])
        starts_y.append(ys[:-1])
        ends_x.append(xs[1:])
        ends_y.append(ys[1:])
    if not starts_x:
        return np.zeros((4, 0))
    return np.stack([np.concatenate(v) for v in (starts_x, starts_y, ends_x, ends_y)])


def _crossings(edges, rows):
    """(ligne, x, sens) des croisements du centre de chaque ligne de sous-pixels avec les arêtes : les lignes r dont le centre r + 0,5 est
    dans [bas, haut) de l'arête. Chaque contour fermé y croise autant de fois vers le haut que vers le bas : le nombre d'enroulement revient
    à zéro au bout de chaque ligne."""
    x0, y0, x1, y1 = edges
    low, high = np.minimum(y0, y1), np.maximum(y0, y1)
    first = np.clip(np.ceil(low - 0.5), 0, rows).astype(np.int64)
    count = np.clip(np.ceil(high - 0.5), 0, rows).astype(np.int64) - first
    keep = count > 0
    x0, y0, x1, y1, first, count = x0[keep], y0[keep], x1[keep], y1[keep], first[keep], count[keep]
    edge = np.repeat(np.arange(len(count)), count)
    row = first[edge] + np.arange(int(count.sum())) - np.repeat(np.cumsum(count) - count, count)
    x = x0[edge] + (row + 0.5 - y0[edge]) * ((x1 - x0) / (y1 - y0))[edge]
    return row, x, np.where(y1[edge] < y0[edge], 1, -1).astype(np.int32)


def draw_rings(rings, lvl, col0, row0, width, height, supersample=SUPERSAMPLE, waters=None):
    """Les seizièmes de terre (0 à 16) des pixels [row0, row0 + height) x [col0, col0 + width) du niveau : chaque pixel a [supersample] x
    [supersample] sous-pixels, de la terre si leur centre est dans un polygone ([rings] : (contour en mètres Mercator, plein), relief.clip_rings).
    Avec [waters] (les contours des eaux intérieures, de même forme), rend (terre, eau intérieure) : un sous-pixel d'eau intérieure est
    dans la terre ET dans une eau intérieure (une eau intérieure qui déborderait sur la mer n'y compte pas).

    Un remplissage par lignes, exact : pour chaque ligne de sous-pixels, les croisements de son centre avec les arêtes, puis le nombre
    d'enroulement non nul de chaque classe (deux polygones qui se recouvrent, comme les morceaux d'OpenStreetMap découpés avec 50 m de
    recouvrement, restent de la terre ; un trou est de l'eau). Les coordonnées sont celles de la grille entière, pas de la fenêtre : deux
    fenêtres qui se recouvrent dessinent les mêmes sous-pixels, et une tuile a la même côte que ses voisines dans leurs marges. Le dessin
    de Pillow (relief.draw_rings) compte au contraire les bords (un sous-pixel de terre en trop en moyenne) et arrondit les sommets."""
    sub = pixel_size(lvl) / supersample
    cols, rows = width * supersample, height * supersample
    land_row, land_x, land_wind = _crossings(_edges(rings, sub, col0, row0, supersample), rows)
    classes = [(land_row, land_x, land_wind, np.zeros(len(land_row), dtype=np.int32))]
    if waters is not None:
        water_row, water_x, water_wind = _crossings(_edges(waters, sub, col0, row0, supersample), rows)
        classes.append((water_row, water_x, np.zeros(len(water_row), dtype=np.int32), water_wind))
    row = np.concatenate([c[0] for c in classes])
    x = np.concatenate([c[1] for c in classes])
    wind_land = np.concatenate([c[2] for c in classes])
    wind_water = np.concatenate([c[3] for c in classes])
    covers = [np.zeros((height, cols + 1), dtype=np.int16) for _ in classes]
    if len(row) > 1:
        order = np.lexsort((x, row))
        row, x = row[order], x[order]
        on_land = np.cumsum(wind_land[order])[:-1] > 0
        states = [on_land]
        if waters is not None:
            states.append(on_land & (np.cumsum(wind_water[order])[:-1] > 0))
        for cover, state in zip(covers, states):
            inside = np.flatnonzero(state)
            begin = np.clip(np.ceil(x[inside] - 0.5), 0, cols).astype(np.int64)
            end = np.clip(np.ceil(x[inside + 1] - 0.5), 0, cols).astype(np.int64)
            span = end > begin
            line = row[inside][span] // supersample
            np.add.at(cover, (line, begin[span]), 1)
            np.add.at(cover, (line, end[span]), -1)
    out = [np.cumsum(cover, axis=1, dtype=np.int16)[:, :cols].reshape(height, width, supersample).sum(axis=2).astype(np.uint8) for cover in covers]
    return out[0] if waters is None else (out[0], out[1])


def draw_parts(coast, waters, lvl, col0, row0, width, height):
    """(terre, eau intérieure) des pixels [row0, row0 + height) x [col0, col0 + width) du niveau. Terre : les seizièmes de terre (uint8,
    0 : eau entière, FULL : terre entière) d'après les polygones de [coast] (relief.Coast), ou sans rien dessiner "mer" si aucun polygone ne
    touche la fenêtre, "terre" si elle est dans un polygone (land_array en fait un tableau). Eau intérieure : None s'il n'y en a pas, sinon
    ses seizièmes, dans la terre seulement ([waters] : relief.Coast des eaux intérieures, ou None)."""
    import shapely

    size = pixel_size(lvl)
    left = -ORIGIN + col0 * size
    top = ORIGIN - row0 * size
    box = (left, top - height * size, left + width * size, top)
    window = shapely.box(*box)
    with coast.lock:
        found = coast.tree.query(window, predicate="intersects")
        if not len(found):
            return "mer", None
        contained = any(shapely.contains(coast.geoms[i], window) for i in found)
        rings = None if contained else relief.clip_rings([coast.geoms[i] for i in found], box)
    wet = []
    if waters is not None:
        with waters.lock:
            near = waters.tree.query(window, predicate="intersects")
            if len(near):
                wet = relief.clip_rings([waters.geoms[i] for i in near], box)
    if not wet:
        return ("terre" if contained else draw_rings(rings, lvl, col0, row0, width, height)), None
    if contained:  # la fenêtre entière est de la terre : son cadre en est le contour
        rings = [(np.array([[box[0], box[1]], [box[0], box[3]], [box[2], box[3]], [box[2], box[1]], [box[0], box[1]]]), True)]
    land, inland = draw_rings(rings, lvl, col0, row0, width, height, waters=wet)
    return ("terre" if contained else land), (inland if inland.any() else None)


def draw_land(coast, lvl, col0, row0, width, height):
    """Les seizièmes de terre seuls (draw_parts sans eaux intérieures)."""
    return draw_parts(coast, None, lvl, col0, row0, width, height)[0]


def land_array(land, height, width):
    """Le tableau des seizièmes de terre, même quand draw_land a répondu "mer" ou "terre"."""
    if isinstance(land, str):
        return np.full((height, width), FULL if land == "terre" else 0, dtype=np.uint8)
    return land


# --- la règle de la mer (SeaReach) --------------------------------------------------------------------------------------------------

def _ndi():
    from scipy import ndimage

    return ndimage


def four():
    return _ndi().generate_binary_structure(2, 1)


def deep_water(land, radius_rows):
    """L'eau profonde : les pixels d'eau entière à plus du rayon (pixels, un par ligne) de tout pixel qui n'est pas de l'eau entière.
    On n'y passe que là : un passage plus étroit que deux fois le rayon ne relie rien."""
    full = land == 0
    if full.all():
        return full
    if not full.any():
        return full
    return _ndi().distance_transform_edt(full) > np.asarray(radius_rows)[:, None]


def restore(land, reached, radius_rows, steps):
    """Les pixels que garde l'eau reliée (SeaReach, point 4) : l'eau entière à moins du rayon d'un pixel relié (une boule autour d'un
    pixel profond ne contient que de l'eau : rien n'est traversé), puis des pas dans l'eau entière (le fond des angles : [steps], un
    nombre ou un par ligne ; le pas k n'entre que dans les lignes qui en ont au moins k), puis les pixels de côte (ni eau ni terre
    entières) qui touchent le tout, même en diagonale."""
    ndi = _ndi()
    if not reached.any():
        return reached.copy()
    full = land == 0
    grown = reached | (full & (ndi.distance_transform_edt(~reached) <= np.asarray(radius_rows)[:, None]))
    allowed = np.broadcast_to(np.asarray(steps), (land.shape[0],))[:, None]
    for step in range(1, int(allowed.max()) + 1):
        ring = ndi.binary_dilation(grown, structure=four()) & full & ~grown & (allowed >= step)
        if not ring.any():
            break
        grown = grown | ring
    partial = (land > 0) & (land < FULL)
    return grown | (partial & ndi.binary_dilation(grown, structure=ndi.generate_binary_structure(2, 2)))


def reach_array(land, radius_rows, seeds, steps):
    """La règle sur un seul tableau (essais et contrôle) : l'eau profonde, ses morceaux qui contiennent un départ ([seeds], tableau de
    booléens), puis leur bord rendu. Le calcul par tuiles (passes A et B) doit rendre exactement ceci, loin des bords du tableau."""
    ndi = _ndi()
    deep = deep_water(land, radius_rows)
    labels, _ = ndi.label(deep, structure=four())
    found = np.unique(labels[seeds & deep])
    reached = np.isin(labels, found[found > 0])
    return restore(land, reached, radius_rows, steps)


# --- les départs : le large ----------------------------------------------------------------------------------------------------------

def read_large(path):
    """Le large du modèle de température de l'eau, sur les points du douzième de degré (lignes depuis le pôle Sud, colonnes depuis
    180° ouest) : (large, eau). Large : les quatre mailles autour du point sont en mer (mer.open_sea) ; eau : au moins une l'est."""
    import mer

    raw = mer.read(path, "sea_surface_temperature")
    return mer.open_sea(raw) > 0, ~np.isnan(mer.lattice(raw))


def lattice_points(mask, bounds):
    """(longitudes, latitudes) des points du douzième de degré où [mask] est vrai, dans [bounds] (bornes incluses)."""
    rows, cols = np.nonzero(mask)
    lon = cols / 12.0 - 180.0
    lat = rows / 12.0 - 90.0
    west, south, east, north = bounds
    keep = (lon >= west) & (lon <= east) & (lat >= south) & (lat <= north)
    return lon[keep], lat[keep]


def departs(large, water, coast, bounds, log=print):
    """Les points du large (longitudes, latitudes) et leur compte : le large du modèle et, là où le modèle n'a pas d'eau (ni dans les
    quatre mailles du point, ni dans les mailles voisines : pas une côte qu'il dessine un peu trop au large), les points que les polygones
    de [coast] mettent en mer à plus de FAR de toute terre (une mer que le modèle ne calcule pas : la Caspienne, des eaux antarctiques, le
    lac de Maracaibo, des fjords). Un départ ne sert que s'il tombe dans l'eau profonde du masque."""
    import shapely
    from scipy import ndimage

    lon, lat = lattice_points(large, bounds)
    dry = ~ndimage.binary_dilation(water, structure=np.ones((3, 3), dtype=bool))
    other_lon, other_lat = lattice_points(dry, bounds)
    far = np.zeros(0, dtype=np.int64)
    if len(other_lon):
        points = shapely.points(*relief.merc(other_lon, other_lat))
        polygons = np.asarray(coast.geoms, dtype=object)
        # Les polygones (préparés) interrogent un index des points, et non l'inverse : un point contre un polygone non préparé de
        # 200 000 sommets coûte une milliseconde, et il y a près de trois millions de points (le 7 décembre 2026 : 3 s au lieu de 44 min).
        with coast.lock:
            on_land = shapely.STRtree(points).query(polygons, predicate="contains")[1]
        sea = np.ones(len(points), dtype=bool)
        sea[on_land] = False
        far = np.nonzero(sea)[0]
        if len(far):
            # 10 km au sol, en mètres Mercator : au plus loin de l'équateur de chaque polygone (un degré de plus) pour la recherche, puis à
            # la latitude de chaque point pour la décision.
            edges = shapely.bounds(polygons)
            poleward = np.degrees(np.arctan(np.sinh(np.maximum(np.abs(edges[:, 1]), np.abs(edges[:, 3])) / 6378137.0)))
            with coast.lock:
                pairs = shapely.STRtree(points[far]).query(polygons, predicate="dwithin",
                                                           distance=FAR / np.cos(np.radians(np.minimum(poleward + 1.0, 89.0))))
                close = shapely.dwithin(polygons[pairs[0]], points[far][pairs[1]], FAR / np.cos(np.radians(other_lat[far][pairs[1]])))
            alone = np.ones(len(far), dtype=bool)
            alone[pairs[1][close]] = False
            far = far[alone]
    log(f"départs : {len(lon)} points du large du modèle, {len(far)} loin de toute terre là où le modèle n'a pas d'eau")
    return (np.concatenate([lon, other_lon[far]]), np.concatenate([lat, other_lat[far]]),
            {"modele": int(len(lon)), "loin": int(len(far))})


def seeds_by_tile(lvl, lon, lat, tiles=None):
    """{(x, y): (colonnes, lignes)} : les départs rangés par tuile du niveau, en pixels de la tuile. [tiles] : seulement celles-là."""
    n = lvl["size"] * 2 ** lvl["zoom"]
    size = lvl["size"]
    lat = np.clip(lat, -relief.MAX_LAT, relief.MAX_LAT)
    cols = np.floor((np.asarray(lon) + 180.0) / 360.0 * n).astype(np.int64)
    rows = np.floor((1.0 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2.0 * n).astype(np.int64)
    keep = (cols >= 0) & (cols < n) & (rows >= 0) & (rows < n)
    cols, rows = cols[keep], rows[keep]
    key = (cols // size) * (2 ** lvl["zoom"]) + rows // size
    order = np.argsort(key, kind="stable")
    key, cols, rows = key[order], cols[order], rows[order]
    unique, starts = np.unique(key, return_index=True)
    ends = list(starts[1:]) + [len(key)]
    found = {}
    wanted = set(tiles) if tiles is not None else None
    for value, start, end in zip(unique.tolist(), starts.tolist(), ends):
        tile = (value // 2 ** lvl["zoom"], value % 2 ** lvl["zoom"])
        if wanted is None or tile in wanted:
            found[tile] = ((cols[start:end] % size).astype(np.int32), (rows[start:end] % size).astype(np.int32))
    return found


# --- les eaux intérieures (Overture Maps, tiré d'OpenStreetMap) --------------------------------------------------------------------

def inland_reason(tags, intermittent=None, names=()):
    """Pourquoi une eau n'est pas une eau intérieure dormante et permanente ("" : elle en est une), d'après ses étiquettes OpenStreetMap
    ([tags], les source_tags d'Overture), son drapeau is_intermittent et ses noms."""
    tags = dict(tags or {})
    water = tags.get("water")
    standing = water is None or _standing(water)
    if tags.get("natural") != "water" and tags.get("landuse") != "reservoir" and not (water is not None and standing):
        return "pas natural=water"
    if tags.get("waterway"):
        return "cours d'eau"
    if not standing:
        return f"water={water}"
    if intermittent or tags.get("intermittent", "no") != "no" or tags.get("seasonal", "no") != "no":
        return "intermittente"
    if tags.get("landuse") == "salt_pond" or tags.get("industrial") in ("salt_works", "salt_pond"):
        return "saline"
    labels = [name for name in names if name] + [value for key, value in tags.items() if key == "name" or key.startswith("name:")]
    if any(SALT_FLAT.search(label.lower()) for label in labels):
        return "sebkha ou chott (nom)"
    return ""


def _standing(water):
    parts = [part.strip() for part in re.split(r"[;/]", water.lower()) if part.strip()]
    return bool(parts) and all(part in STANDING or part in GENERIC for part in parts)


def overture_release(con):
    return con.execute(f"SELECT latest FROM read_json_auto('{OVERTURE_CATALOG}')").fetchone()[0]


def fetch_waters(bounds, release=None, log=print, cache=None, tries=6):
    """Les eaux intérieures de [bounds] (ouest, sud, est, nord) : les surfaces d'eau d'Overture Maps (type water du thème base, tiré
    d'OpenStreetMap, lu par emprise avec DuckDB sur ses fichiers publics) gardées par inland_reason, en mètres Mercator. Rend (géométries,
    résumé).

    La lecture se fait fichier par fichier (32 le 18 novembre 2026), chacun repris jusqu'à [tries] fois : le stockage d'Overture coupe parfois
    une connexion ou un nom ne se résout plus, et une lecture d'un seul tenant de toute la zone (4,3 Go) a échoué deux fois ainsi. Les eaux
    de chaque fichier sont triées aussitôt lues : seules les gardées restent en mémoire (les lignes lues de toute la zone, avec leurs
    étiquettes, tiendraient plusieurs Go). Avec [cache] (un dossier), les fichiers déjà lus pour la même version et la même emprise ne sont
    pas relus."""
    import duckdb
    import shapely

    started = time.time()
    con = duckdb.connect()
    # Reprises d'une requête : 1, 2, 4... 128 s (255 s au plus), puis le fichier entier est repris (tries).
    con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region = 'us-west-2'; SET http_retries = 8; SET http_retry_wait_ms = 1000; "
                "SET http_retry_backoff = 2; SET http_timeout = 120000; SET threads = 4;")
    release = release or overture_release(con)
    west, south, east, north = (float(v) for v in bounds)
    files = [row[0] for row in con.execute(f"SELECT file FROM glob('{OVERTURE.format(release=release)}') ORDER BY file").fetchall()]
    folder = None
    if cache:
        folder = os.path.join(cache, f"{release}_{west:.4f}_{south:.4f}_{east:.4f}_{north:.4f}")
        os.makedirs(folder, exist_ok=True)
    geoms, reasons, versions, count = [], {}, set(), 0
    for number, name in enumerate(files, start=1):
        kept_file = os.path.join(folder, os.path.basename(name) + ".pkl") if folder else None
        if kept_file and os.path.exists(kept_file):
            with open(kept_file, "rb") as source:
                found = pickle.load(source)
        else:
            found = _read_file(con, name, (west, south, east, north), tries, log)
            if kept_file:
                with open(kept_file + ".part", "wb") as out:
                    pickle.dump(found, out, protocol=pickle.HIGHEST_PROTOCOL)
                os.replace(kept_file + ".part", kept_file)
        count += len(found)
        kept, why, seen = select_waters(found)
        del found
        geoms += kept
        for reason, n in why.items():
            reasons[reason] = reasons.get(reason, 0) + n
        versions |= seen
        if kept or why:
            log(f"  Overture : fichier {number} sur {len(files)}, {count} eaux lues, {len(geoms)} gardées ({time.time() - started:.0f} s)")
    summary = {"release": release, "osm": max(versions) if versions else None, "bounds": [west, south, east, north],
               "fichiers": len(files), "lues": count, "gardees": len(geoms),
               "ecartees": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
               "sommets": int(shapely.get_num_coordinates(np.array(geoms, dtype=object)).sum()) if geoms else 0,
               "duree_s": round(time.time() - started)}
    log(f"eaux intérieures : {summary['gardees']} gardées sur {summary['lues']} lues (Overture {release}, OSM du {summary['osm']}), "
        f"{summary['sommets']} sommets, {summary['duree_s']} s")
    return geoms, summary


def _read_file(con, name, bounds, tries, log):
    """Les surfaces d'eau d'un fichier d'Overture dans [bounds] : [(is_intermittent, nom, étiquettes, version, WKB en degrés)]."""
    import duckdb

    west, south, east, north = bounds
    for attempt in range(1, tries + 1):
        try:
            found = con.execute(f"""
                SELECT is_intermittent, names.primary, source_tags, sources[1].version, geometry
                FROM read_parquet('{name}')
                WHERE bbox.xmin < {east!r} AND bbox.xmax > {west!r} AND bbox.ymin < {north!r} AND bbox.ymax > {south!r}
                  AND subtype IN ('lake', 'pond', 'reservoir', 'water')""").fetchall()
            break
        except (duckdb.IOException, duckdb.HTTPException) as error:
            if attempt == tries:
                raise
            log(f"  {os.path.basename(name)} : reprise {attempt} ({str(error)[:120]})")
            time.sleep(15 * attempt)
    return [(a, b, dict(c) if c else {}, d, bytes(e)) for a, b, c, d, e in found]


def select_waters(rows):
    """Les eaux intérieures parmi les lignes lues chez Overture ((is_intermittent, nom, étiquettes, version, WKB en degrés)) : rend (géométries
    en mètres Mercator, rendues valides ; comptes des écartées par raison ; versions d'OpenStreetMap)."""
    import shapely

    kept, reasons, versions = [], {}, set()
    for intermittent, name, tags, version, wkb in rows:
        reason = inland_reason(tags, intermittent, (name,))
        if not reason:
            geom = shapely.from_wkb(wkb)
            if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty:
                reason = "pas une surface"
            else:
                kept.append(geom)
                versions.add(str(version)[:10])
                continue
        reasons[reason] = reasons.get(reason, 0) + 1
    geoms = np.array(kept, dtype=object)
    if len(geoms):
        bad = ~shapely.is_valid(geoms)
        geoms[bad] = shapely.make_valid(geoms[bad])
        geoms = shapely.transform(geoms, lambda coords: np.column_stack(relief.merc(coords[:, 0], coords[:, 1])))
    return list(geoms), reasons, versions


def save_waters(geoms, summary, path):
    """Les eaux intérieures pour fabriquer et essai : les géométries (pickle, comme les côtes) et leur résumé à côté (path + ".json")."""
    save_coast(geoms, path)
    with open(path + ".json", "w", encoding="utf-8") as out:
        json.dump(summary, out, ensure_ascii=False, indent=1)


_WATERS = {}  # paquets d'eaux intérieures lus par ce processus, les derniers seulement


def waters_from(path):
    """La relief.Coast d'un paquet d'eaux intérieures ; un processus n'en garde que quelques-uns (les tuiles d'un paquet se suivent)."""
    coast = _WATERS.get(path)
    if coast is None:
        if len(_WATERS) >= 4:
            _WATERS.pop(next(iter(_WATERS)))
        coast = coast_from(path, keep=False)
        _WATERS[path] = coast
    return coast


def bucket_waters(waters, zones, zone, fine, margin, folder, log=print):
    """Les eaux intérieures rangées par tuile du niveau "zone" (avec la marge des tuiles fines) : un fichier par tuile qui en a, dans
    [folder]. Rend {tuile de la zone : fichier}. Un processus de calcul ne lit ainsi que les eaux de ses tuiles, pas celles de toute la zone
    (des centaines de milliers de polygones)."""
    import shapely

    started = time.time()
    with open(waters, "rb") as source:
        geoms = pickle.load(source)
    tree = shapely.STRtree(geoms)
    reach = (margin + 2) * pixel_size(fine)
    os.makedirs(folder, exist_ok=True)
    found = {}
    for x, y in zones:
        west, south, east, north = relief.tile_box(zone["zoom"], x, y)
        hits = tree.query(shapely.box(west - reach, south - reach, east + reach, north + reach))
        if len(hits):
            path = os.path.join(folder, f"{x}-{y}.pkl")
            save_coast([geoms[i] for i in sorted(hits)], path)
            found[(x, y)] = path
    log(f"eaux intérieures : {len(geoms)} polygones rangés dans {len(found)} tuiles de la zone ({time.time() - started:.0f} s)")
    return found


def inland_field(waters, bounds):
    """Le champ "inland" du manifeste : le bleu porte la part d'eau intérieure, dans [bounds] ; d'où elle vient."""
    info = {}
    if os.path.exists(waters + ".json"):
        with open(waters + ".json", encoding="utf-8") as source:
            info = json.load(source)
    return {"channel": "blue", "bounds": [round(v, 6) for v in bounds], "source": "OpenStreetMap par Overture Maps",
            "release": info.get("release"), "osm": info.get("osm")}


# --- passe A : l'eau profonde et ses morceaux, tuile par tuile ---------------------------------------------------------------------

_COASTS = {}


def coast_from(path, keep=True):
    """La relief.Coast des polygones rangés dans [path] (pickle), lue une fois par processus ([keep] : gardée pour la suite)."""
    coast = _COASTS.get(path)
    if coast is None:
        with open(path, "rb") as source:
            coast = relief.Coast(pickle.load(source))
        if keep:
            _COASTS[path] = coast
    return coast


def label_dtype(count):
    return np.uint8 if count < 256 else (np.uint16 if count < 65536 else np.uint32)


def survey(task):
    """Passe A d'une tuile : sa terre (avec la marge), son eau profonde et ses morceaux. Rend un résumé : "terre" (aucune mer dans la
    fenêtre), "mer" (aucune terre dans la fenêtre : un seul morceau, toute la tuile), ou "cote" (morceaux numérotés de 1 à n, leurs
    bords, ceux qui contiennent un départ ; la terre, les numéros et les bandes des bords rangés dans un fichier pour la passe B). Avec
    [waters_path] (les eaux intérieures), la part d'eau intérieure de la tuile est rangée aussi ("inland" du résumé : il y en a)."""
    lvl, (x, y), coast_path, seeds, folder, margin, radius, waters_path = task
    ndi = _ndi()
    size = lvl["size"]
    span = size + 2 * margin
    land, inland = draw_parts(coast_from(coast_path), waters_from(waters_path) if waters_path else None, lvl, x * size - margin,
                              y * size - margin, span, span)
    if inland is not None:
        inland = inland[margin:margin + size, margin:margin + size]
        inland = inland if inland.any() else None
    if isinstance(land, str):
        kind = land
    else:
        kind = "mer" if not land.any() else ("terre" if (land == FULL).all() else "cote")
    if kind == "mer":
        return {"tile": (x, y), "kind": "mer", "labels": 1, "seeded": [1] if seeds is not None and len(seeds[0]) else [], "inland": False}
    if kind == "terre":
        if inland is not None:
            np.savez_compressed(tile_file(folder, x, y), inland=inland)
        return {"tile": (x, y), "kind": "terre", "labels": 0, "seeded": [], "inland": inland is not None}
    rows = np.full(span, radius) if radius is not None else radius_px(lvl, row_latitudes(lvl, y * size - margin, span))
    deep = deep_water(land, rows)[margin:margin + size, margin:margin + size]
    labels, count = ndi.label(deep, structure=four())
    labels = labels.astype(label_dtype(count))
    seeded = []
    if seeds is not None and len(seeds[0]):
        found = labels[seeds[1], seeds[0]]
        seeded = np.unique(found[found > 0]).tolist()
    arrays = {"land": land, "labels": labels, "top": labels[:margin], "bottom": labels[size - margin:], "left": labels[:, :margin],
              "right": labels[:, size - margin:]}
    if inland is not None:
        arrays["inland"] = inland
    np.savez_compressed(tile_file(folder, x, y), **arrays)
    edges = (labels[0].copy(), labels[-1].copy(), labels[:, 0].copy(), labels[:, -1].copy())  # haut, bas, gauche, droite
    return {"tile": (x, y), "kind": "cote", "labels": int(count), "seeded": seeded, "edges": edges, "inland": inland is not None}


def edge(info, side, size):
    """Les numéros des morceaux le long d'un bord (0 : haut, 1 : bas, 2 : gauche, 3 : droite) ; None pour une tuile de terre."""
    if info["kind"] == "terre":
        return None
    if info["kind"] == "mer":
        return np.ones(size, dtype=np.uint8)
    return info["edges"][side]


def join(lvl, surveys):
    """Les morceaux reliés au large, sur toute la zone : les morceaux de deux tuiles voisines qui se touchent par leur bord (deux pixels
    profonds côte à côte) sont joints (union-find), puis un morceau est relié si son groupe contient un départ. Rend {tuile : tableau
    de booléens indexé par le numéro du morceau (0 : pas d'eau profonde)} et des comptes."""
    size = lvl["size"]
    offset, total = {}, 0
    for tile, info in surveys.items():
        offset[tile] = total
        total += info["labels"] + 1
    parent = list(range(total))

    def find(a):
        root = a
        while parent[root] != root:
            root = parent[root]
        while parent[a] != root:
            parent[a], a = root, parent[a]
        return root

    joins = 0
    for (x, y), info in surveys.items():
        for dx, dy, mine, theirs in ((1, 0, 3, 2), (0, 1, 1, 0)):
            other = surveys.get((x + dx, y + dy))
            if other is None:
                continue
            a, b = edge(info, mine, size), edge(other, theirs, size)
            if a is None or b is None:
                continue
            both = (a > 0) & (b > 0)
            if not both.any():
                continue
            pairs = np.unique(np.stack([a[both].astype(np.int64), b[both].astype(np.int64)], axis=1), axis=0)
            base_a, base_b = offset[(x, y)], offset[(x + dx, y + dy)]
            for label_a, label_b in pairs.tolist():
                root_a, root_b = find(base_a + label_a), find(base_b + label_b)
                if root_a != root_b:
                    parent[root_a] = root_b
                    joins += 1
    seeded = {find(offset[tile] + label) for tile, info in surveys.items() for label in info["seeded"]}
    opens = {}
    for tile, info in surveys.items():
        base = offset[tile]
        opens[tile] = np.array([False] + [find(base + label) in seeded for label in range(1, info["labels"] + 1)], dtype=bool)
    reached = sum(int(value[1:].sum()) for value in opens.values())
    return opens, {"morceaux": total - len(surveys), "jointures": joins, "morceaux_relies": reached}


# --- passe B : le bord rendu, la valeur de chaque pixel ------------------------------------------------------------------------------

NEIGHBOURS = tuple((dx, dy) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if (dx, dy) != (0, 0))


def band(d, size, margin):
    """La tranche de la fenêtre (tuile et marge) qui revient à la voisine décalée de [d] (-1, 0 ou 1)."""
    return slice(0, margin) if d < 0 else (slice(margin, margin + size) if d == 0 else slice(margin + size, size + 2 * margin))


def neighbour_strip(folder, x, y, dx, dy, size, margin):
    """Les numéros des morceaux de la voisine (x + dx, y + dy) dans la marge de la tuile (x, y), lus dans ses bandes."""
    with np.load(tile_file(folder, x + dx, y + dy)) as data:
        if dx == 0:
            return data["bottom"] if dy < 0 else data["top"]
        strip = data["right"] if dx < 0 else data["left"]
    rows = slice(size - margin, size) if dy < 0 else (slice(0, size) if dy == 0 else slice(0, margin))
    return strip[rows]


def plate(opened, sea, water):
    """Une tuile : ses trois parts cumulées en tableaux (mer ouverte, toute la mer, toute l'eau ; en 255es), ou trois entiers si elle est
    uniforme."""
    if all(a.min() == a.max() for a in (opened, sea, water)):
        return int(opened.flat[0]), int(sea.flat[0]), int(water.flat[0])
    return opened, sea, water


def compose(land, kept, inland):
    """Les parts cumulées des pixels du niveau fin, d'après leurs seizièmes de terre (dont [inland] : d'eau intérieure, ou None) et les
    pixels que garde la mer reliée ([kept]). Un pixel n'a qu'une eau : un pixel de jonction (de la mer et une eau intérieure) prend toute
    son eau dans la plus grande des deux (la mer si elles sont égales) ; sa part de terre ne change pas."""
    sea = FULL - land.astype(np.int16)
    lake = inland.astype(np.int16) if inland is not None else np.zeros_like(sea)
    water = WATER[sea + lake]
    to_lake = lake > sea
    sea_part = np.where(to_lake, 0, water).astype(np.uint8)
    return plate(np.where(to_lake | ~kept, 0, water).astype(np.uint8), sea_part, water)


def uniform(value):
    return isinstance(value[0], int)


def finish(task):
    """Passe B d'une tuile : les pixels que garde l'eau reliée (son bord rendu jusqu'à la côte, avec les bandes des voisines), puis les
    trois parts de chaque pixel (compose, avec sa part d'eau intérieure si [wet]). Rend ((x, y), tuile ou valeur uniforme)."""
    lvl, (x, y), kinds, opens, folder, margin, radius, wet = task
    size = lvl["size"]
    kind = kinds[(0, 0)]
    inland = None
    if wet or kind == "cote":
        with np.load(tile_file(folder, x, y)) as data:
            inland = data["inland"] if wet else None
            if kind == "cote":
                land, labels = data["land"], data["labels"]
    if kind == "terre":
        if inland is None:
            return (x, y), LAND
        return (x, y), compose(np.full((size, size), FULL, dtype=np.uint8), np.zeros((size, size), dtype=bool), inland)
    if kind == "mer" and opens[(0, 0)][1]:
        return (x, y), OPEN
    span = size + 2 * margin
    reached = np.zeros((span, span), dtype=bool)
    if kind == "cote":
        reached[margin:margin + size, margin:margin + size] = opens[(0, 0)][labels]
    else:  # une tuile toute d'eau, non reliée : une voisine reliée peut lui rendre un bord
        land = np.zeros((span, span), dtype=np.uint8)
    for dx, dy in NEIGHBOURS:
        other = kinds.get((dx, dy))
        if other is None or other == "terre":
            continue
        target = (band(dy, size, margin), band(dx, size, margin))
        if other == "mer":
            if opens[(dx, dy)][1]:
                reached[target] = True
            continue
        reached[target] |= opens[(dx, dy)][neighbour_strip(folder, x, y, dx, dy, size, margin)]
    if kind == "mer" and not reached.any():
        return (x, y), CLOSED
    rows = np.full(span, radius) if radius is not None else radius_px(lvl, row_latitudes(lvl, y * size - margin, span))
    kept = restore(land, reached, rows, steps_rows(rows))
    core = (slice(margin, margin + size), slice(margin, margin + size))
    return (x, y), compose(land[core], kept[core], inland)


def finish_task(lvl, tile, surveys, opens, folder, margin, radius):
    x, y = tile
    kinds, near = {}, {}
    for dx, dy in ((0, 0),) + NEIGHBOURS:
        info = surveys.get((x + dx, y + dy))
        if info is not None:
            kinds[(dx, dy)] = info["kind"]
            near[(dx, dy)] = opens[(x + dx, y + dy)]
    return lvl, tile, kinds, near, folder, margin, radius, bool(surveys[tile].get("inland"))


# --- les tuiles, les niveaux larges ------------------------------------------------------------------------------------------------

def expand(value, size):
    """Les trois parts cumulées en tableaux [size] x [size], même pour une tuile uniforme."""
    if uniform(value):
        return tuple(np.full((size, size), part, dtype=np.uint8) for part in value)
    return value


def shrink(value, factor):
    """Le niveau [factor] fois plus large : chaque pixel est la moyenne de [factor] x [factor] pixels, arrondie, part cumulée par part
    cumulée (l'ordre des parts est gardé). Une valeur uniforme le reste, exactement."""
    if uniform(value):
        return value
    height, width = value[0].shape
    shape = (height // factor, factor, width // factor, factor)
    return plate(*(np.rint(part.reshape(shape).mean(axis=(1, 3))).astype(np.uint8) for part in value))


def assemble(parts, count, size):
    """Une tuile faite de [count] x [count] morceaux ([parts] : {(colonne, ligne) : valeur}) de [size] pixels."""
    values = list(parts.values())
    if all(uniform(v) for v in values) and len(set(values)) == 1 and len(values) == count * count:
        return values[0]
    out = [np.zeros((count * size, count * size), dtype=np.uint8) for _ in range(3)]
    for (i, j), value in parts.items():
        for target, part in zip(out, expand(value, size)):
            target[j * size:(j + 1) * size, i * size:(i + 1) * size] = part
    return plate(*out)


def encode(value, size):
    """PNG RVB sans alpha : rouge = mer ouverte, vert = eau fermée, bleu = eau intérieure (les écarts des parts cumulées)."""
    opened, sea, water = expand(value, size)
    rgb = np.zeros((size, size, 3), dtype=np.uint8)
    rgb[..., 0] = opened
    rgb[..., 1] = sea - opened
    rgb[..., 2] = water - sea
    out = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(out, format="PNG", compress_level=9)
    return out.getvalue()


def decode(png):
    """(mer ouverte, eau fermée, eau intérieure) d'une tuile, en 255es."""
    rgb = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))
    return rgb[..., 0], rgb[..., 1], rgb[..., 2]


def write_tile(out, z, x, y, value, size):
    data = encode(value, size)
    path = os.path.join(out, str(z), str(x), f"{y}.png")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as target:
        target.write(data)
    return len(data)


class Tally:
    """Les comptes d'un niveau : tuiles publiées, octets, plus gros fichier, tuiles uniformes par valeur."""

    def __init__(self):
        self.files = self.bytes = self.biggest = 0
        self.uniform = {}

    def add(self, value, written=0):
        if written:
            self.files += 1
            self.bytes += written
            self.biggest = max(self.biggest, written)
        else:
            name = {LAND: "terre", OPEN: "mer ouverte", CLOSED: "eau fermée", INLAND: "eau intérieure"}.get(value, "autre")
            self.uniform[name] = self.uniform.get(name, 0) + 1

    def merge(self, other):
        self.files += other.files
        self.bytes += other.bytes
        self.biggest = max(self.biggest, other.biggest)
        for name, count in other.uniform.items():
            self.uniform[name] = self.uniform.get(name, 0) + count

    def as_dict(self):
        return {"tuiles": self.files, "octets": self.bytes, "plus_gros": self.biggest, "uniformes": dict(sorted(self.uniform.items()))}


def publish_value(out, lvl, x, y, value, tally):
    """Écrit la tuile si elle n'est pas uniforme, et la compte."""
    if uniform(value):
        tally.add(value)
    else:
        tally.add(value, write_tile(out, lvl["zoom"], x, y, value, lvl["size"]))


def finish_group(task):
    """Passe B des quatre tuiles fines d'une tuile du niveau "zone" : les tuiles fines, la tuile de la zone (moyenne de 4 x 4) et le
    morceau du monde qui lui revient (256 x 256 pixels). Rend ((x, y), comptes fin, comptes zone, morceau du monde)."""
    zone, fine, (x, y), children, out = task
    ratio = 2 ** (fine["zoom"] - zone["zoom"])  # tuiles fines par tuile de la zone, sur un côté
    fine_tally, zone_tally = Tally(), Tally()
    parts = {}
    for child in children:
        (cx, cy), value = finish(child)
        parts[(cx - ratio * x, cy - ratio * y)] = value
        if out is not None:
            publish_value(out, fine, cx, cy, value, fine_tally)
    mid = shrink(assemble(parts, ratio, fine["size"]), ratio * fine["size"] // zone["size"])
    if out is not None:
        publish_value(out, zone, x, y, mid, zone_tally)
    return (x, y), fine_tally, zone_tally, mid


def finish_world(task):
    """Passe B d'une tuile du monde : écrite (si elle n'est pas uniforme et hors de la zone fine) ; rend ((x, y), valeur si elle est à
    reprendre avec la zone fine, comptes, morceau de la racine)."""
    lvl, tile, kinds, near, folder, margin, radius, wet, out, later, per = task
    _, value = finish((lvl, tile, kinds, near, folder, margin, radius, wet))
    tally = Tally()
    if later:
        return tile, value, tally, None
    publish_value(out, lvl, tile[0], tile[1], value, tally)
    return tile, None, tally, shrink(value, lvl["size"] // per)


# --- la fabrication ------------------------------------------------------------------------------------------------------------------

def run(function, tasks, processes, log=print, label="", every=500, chunk=2):
    """Les résultats de [function] sur [tasks], dans l'ordre ; en parallèle sur [processes] processus (1 : dans ce processus), par paquets
    de [chunk] tâches qui se suivent."""
    started = time.time()
    total = len(tasks)
    if processes <= 1:
        results = map(function, tasks)
        pool = None
    else:
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=processes)
        results = pool.map(function, tasks, chunksize=chunk)
    try:
        for done, result in enumerate(results, start=1):
            if label and (done % every == 0 or done == total):
                log(f"  {label} : {done} sur {total} ({time.time() - started:.0f} s)")
            yield result
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)


def save_coast(geoms, path):
    with open(path, "wb") as out:
        pickle.dump(list(geoms), out, protocol=pickle.HIGHEST_PROTOCOL)


def ring_of(tiles, n):
    """Les tuiles voisines (huit directions) de [tiles] qui n'en sont pas, dans la grille de [n] x [n] tuiles."""
    inside = set(tiles)
    ring = set()
    for x, y in tiles:
        for dx, dy in NEIGHBOURS:
            other = (x + dx, y + dy)
            if 0 <= other[0] < n and 0 <= other[1] < n and other not in inside:
                ring.add(other)
    return sorted(ring)


def reach_level(lvl, tiles, ring, coast_path, seeds, work, processes, radius=None, log=print, waters=None, chunk=2):
    """Passes A et jointures d'un niveau sur [tiles] et [ring] : rend (résumés, morceaux reliés, dossier, marge, comptes). [waters] :
    {tuile : fichier de ses eaux intérieures}, dessinées pour [tiles] seulement (l'anneau ne sert qu'aux liaisons et aux bandes de la
    mer). [chunk] : tâches qui se suivent données ensemble à un processus (les filles d'une tuile de la zone partagent un paquet d'eaux,
    lu alors une fois)."""
    started = time.time()
    folder = os.path.join(work, lvl["id"])
    os.makedirs(folder, exist_ok=True)
    south, north = lvl["bounds"][1], lvl["bounds"][3]
    if radius is None:  # le rayon le plus grand du niveau, un degré au-delà de sa zone (l'anneau)
        margin = margin_for(lvl, min(relief.MAX_LAT, max(abs(south), abs(north)) + 1.0))
    else:
        margin = math.ceil(radius) + steps_for(radius) + 2
    if margin > lvl["size"]:  # les bandes ne lisent que les huit voisines
        raise ValueError(f"marge de {margin} pixels pour des tuiles de {lvl['size']} : le niveau {lvl['id']} va trop au nord")
    waters = waters or {}
    tasks = ([(lvl, tile, coast_path, seeds.get(tile), folder, margin, radius, waters.get(tile)) for tile in tiles]
             + [(lvl, tile, coast_path, seeds.get(tile), folder, margin, radius, None) for tile in ring])
    surveys = {}
    for info in run(survey, tasks, processes, log, f"passe A, {lvl['id']}", chunk=chunk):
        surveys[info["tile"]] = info
    survey_time = time.time() - started
    opens, counts = join(lvl, surveys)
    kinds = {}
    for info in surveys.values():
        kinds[info["kind"]] = kinds.get(info["kind"], 0) + 1
    counts.update({"tuiles_calculees": len(surveys), "anneau": len(ring), "genres": kinds, "marge_px": margin,
                   "passe_a_s": round(survey_time), "jointures_s": round(time.time() - started - survey_time)})
    log(f"{lvl['id']} : {len(surveys)} tuiles, {kinds}, {counts['morceaux']} morceaux d'eau profonde, {counts['morceaux_relies']} reliés "
        f"au large, passe A {survey_time:.0f} s")
    return surveys, opens, folder, margin, counts


def zone_tiles(bounds, z=8, touching=False):
    """Les tuiles du zoom [z] de la zone : de centre dans [bounds], ou qui la touchent ([touching], pour un essai)."""
    if not touching:
        return [(x, y) for x in tile_columns(z, bounds) for y in tile_rows(z, bounds)]
    n = 2 ** z
    west, south, east, north = bounds
    x0 = max(0, int(math.floor((west + 180.0) / 360.0 * n)))
    x1 = min(n - 1, int(math.floor((east + 180.0) / 360.0 * n - 1e-9)))
    y0 = max(0, int(math.floor((1 - math.asinh(math.tan(math.radians(north))) / math.pi) / 2 * n)))
    y1 = min(n - 1, int(math.floor((1 - math.asinh(math.tan(math.radians(south))) / math.pi) / 2 * n - 1e-9)))
    return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]


def fine_level(zones, coast_path, lon, lat, work, out, processes, levels=LEVELS, radius=None, log=print, waters=None):
    """Le niveau fin sur les tuiles [zones] du niveau "zone" (leurs filles), puis le niveau "zone" : rend ({tuile de la zone : sa
    valeur}, comptes). [out] None : rien n'est écrit (les valeurs seules)."""
    zone, fine = level("zone", levels), level("fin", levels)
    ratio = 2 ** (fine["zoom"] - zone["zoom"])
    tiles = [(ratio * x + i, ratio * y + j) for x, y in zones for j in range(ratio) for i in range(ratio)]
    ring = ring_of(tiles, 2 ** fine["zoom"])
    seeds = seeds_by_tile(fine, lon, lat, set(tiles) | set(ring))
    by_tile = None
    if waters:
        south, north = fine["bounds"][1], fine["bounds"][3]
        margin = (math.ceil(radius) + steps_for(radius) + 2 if radius is not None else
                  margin_for(fine, min(relief.MAX_LAT, max(abs(south), abs(north)) + 1.0)))
        buckets = bucket_waters(waters, zones, zone, fine, margin, os.path.join(work, "eaux"), log)
        by_tile = {tile: buckets[(tile[0] // ratio, tile[1] // ratio)] for tile in tiles if (tile[0] // ratio, tile[1] // ratio) in buckets}
    surveys, opens, folder, margin, counts = reach_level(fine, tiles, ring, coast_path, seeds, work, processes, radius, log, by_tile,
                                                         chunk=ratio * ratio if by_tile else 2)
    counts["tuiles_avec_eau_interieure"] = sum(1 for tile in tiles if surveys[tile].get("inland"))
    started = time.time()
    tasks = []
    for x, y in zones:
        children = [finish_task(fine, (ratio * x + i, ratio * y + j), surveys, opens, folder, margin, radius)
                    for j in range(ratio) for i in range(ratio)]
        tasks.append((zone, fine, (x, y), children, out))
    fine_tally, zone_tally, values = Tally(), Tally(), {}
    for tile, f_tally, z_tally, mid in run(finish_group, tasks, processes, log, "passe B, fin et zone", every=100):
        fine_tally.merge(f_tally)
        zone_tally.merge(z_tally)
        values[tile] = mid
    counts["passe_b_s"] = round(time.time() - started)
    return values, {"fin": fine_tally, "zone": zone_tally, "calcul": counts}


def osm_date(folder):
    """La date des polygones d'OpenStreetMap (README.txt d'osmdata), ou None."""
    for directory, _, names in os.walk(folder):
        if "README.txt" in names:
            with open(os.path.join(directory, "README.txt"), encoding="utf-8", errors="replace") as source:
                found = re.search(r"Date of the data used is (\d{4}-\d{2}-\d{2})", source.read())
            if found:
                return found.group(1)
    return None


def manifest(tallies, built=None, osm=None, levels=LEVELS, inland=None):
    """masque.json : ce que l'app lit pour trouver les tuiles et lire leurs pixels (couloirs/format-masque-mer.md)."""
    built = built or dt.datetime.now(dt.timezone.utc)
    return {
        "version": MANIFEST_VERSION,
        "kind": KIND,
        "encoding": ENCODING,
        "path": "{z}/{x}/{y}.png",
        "absent": "uniform",  # une tuile absente d'un niveau est uniforme : le niveau plus large donne sa valeur
        "levels": [{"id": lvl["id"], "zoom": lvl["zoom"], "tile_size": lvl["size"], "pixel_zoom": pixel_zoom(lvl),
                    "bounds": [round(v, 6) for v in lvl["bounds"]], "tiles": tallies[lvl["id"]].files} for lvl in levels],
        "clearance_m": CLEARANCE,
        "far_m": FAR,
        "built": f"{built:%Y-%m-%dT%H:%MZ}",
        "osm": osm,
        "source": SOURCE_TEXT if inland is None else SOURCE_TEXT_INLAND,
        **({"inland": inland} if inland is not None else {}),
    }


def fabriquer(dirs, large_path, out, work, processes, log=print, levels=LEVELS, world_geoms=None, fine_geoms=None, seeds=None, built=None,
              waters=None):
    """Le masque entier : le monde (polygones simplifiés), la zone fine (polygones complets), la zone, la racine, et masque.json.
    [waters] : le fichier des eaux intérieures (masque.py eaux), dessinées dans la zone fine (bleu) ; sans lui, le bleu reste à 0.
    [world_geoms], [fine_geoms], [seeds] : pour les essais, à la place des fichiers. Rend les comptes."""
    started = time.time()
    os.makedirs(out, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    root, world, zone, fine = (level(name, levels) for name in ("racine", "monde", "zone", "fin"))
    if world_geoms is None:
        log("lecture des polygones simplifiés")
        folder = relief.find_polygons(dirs["simplifies"], "simplified_land_polygons")
        world_geoms = relief.load_polygons(folder, "simplified_land_polygons")
    world_path = os.path.join(work, "cote-monde.pkl")
    save_coast(world_geoms, world_path)
    if seeds is None:
        large, water = read_large(large_path)
        lon, lat, seed_counts = departs(large, water, relief.Coast(world_geoms), relief.WORLD, log)
    else:
        lon, lat = seeds
        seed_counts = {"donnes": int(len(lon))}
    del world_geoms
    timings = {"lecture_s": round(time.time() - started)}

    # Le monde, à sa propre finesse. Ses tuiles qui touchent la zone fine attendent ses moyennes.
    if root["zoom"] != 0:
        raise ValueError("la racine est une seule tuile, au zoom 0")
    count = 2 ** world["zoom"]  # tuiles du monde sur un côté
    per = root["size"] // count  # pixels de la racine par tuile du monde, sur un côté
    zones = zone_tiles(zone["bounds"], zone["zoom"])
    shared = {(x // 2 ** (zone["zoom"] - world["zoom"]), y // 2 ** (zone["zoom"] - world["zoom"])) for x, y in zones}
    tiles = [(x, y) for x in range(count) for y in range(count)]
    surveys, opens, folder, margin, world_counts = reach_level(world, tiles, [], world_path, seeds_by_tile(world, lon, lat), work, processes,
                                                              log=log)
    tasks = [finish_task(world, tile, surveys, opens, folder, margin, None) + (out, tile in shared, per) for tile in tiles]
    tallies = {name: Tally() for name in ("racine", "monde", "zone", "fin")}
    held, root_parts = {}, {}
    step = time.time()
    for tile, value, tally, part in run(finish_world, tasks, processes, log, "passe B, monde"):
        tallies["monde"].merge(tally)
        if part is None:
            held[tile] = value
        else:
            root_parts[tile] = part
    world_counts["passe_b_s"] = round(time.time() - step)
    del surveys, opens
    shutil.rmtree(folder, ignore_errors=True)

    # La zone fine, puis la zone.
    if fine_geoms is None:
        log("lecture des polygones complets de la zone fine")
        folder = relief.find_polygons(dirs["complets"], "land_polygons")
        reach = 2 * 2 * ORIGIN / 2 ** fine["zoom"]  # l'anneau et sa marge
        fine_geoms = relief.load_polygons(folder, "land_polygons", zone["bounds"], reach)
    fine_path = os.path.join(work, "cote-fin.pkl")
    save_coast(fine_geoms, fine_path)
    del fine_geoms
    values, fine_counts = fine_level(zones, fine_path, lon, lat, work, out, processes, levels, log=log, waters=waters)
    tallies["fin"], tallies["zone"] = fine_counts["fin"], fine_counts["zone"]
    shutil.rmtree(os.path.join(work, fine["id"]), ignore_errors=True)

    # Le monde dans la zone fine : la moyenne de la zone, morceau par morceau ; puis la racine.
    ratio = 2 ** (zone["zoom"] - world["zoom"])
    piece = world["size"] // ratio
    for (x, y), value in held.items():
        parts = {}
        for i in range(ratio):
            for j in range(ratio):
                mid = values.get((ratio * x + i, ratio * y + j))
                parts[(i, j)] = shrink(mid, zone["size"] // piece) if mid is not None else _part(value, i, j, piece)
        merged = assemble(parts, ratio, piece)
        publish_value(out, world, x, y, merged, tallies["monde"])
        root_parts[(x, y)] = shrink(merged, world["size"] // per)
    root_value = assemble(root_parts, count, per)
    tallies["racine"].add(root_value, write_tile(out, root["zoom"], 0, 0, expand(root_value, root["size"]), root["size"]))

    osm = osm_date(dirs["complets"]) if dirs.get("complets") else None
    with open(os.path.join(out, MANIFEST), "w", encoding="utf-8") as target:
        inland = inland_field(waters, zone["bounds"]) if waters else None
        json.dump(manifest(tallies, built, osm, levels, inland), target, ensure_ascii=False, indent=1)
    summary = {"niveaux": {name: tally.as_dict() for name, tally in tallies.items()}, "departs": seed_counts, "monde": world_counts,
               "fin": fine_counts["calcul"], **timings, "duree_s": round(time.time() - started)}
    files = sum(t.files for t in tallies.values())
    log(f"masque : {files} tuiles ({', '.join(f'{k} {v.files}' for k, v in tallies.items())}), "
        f"{sum(t.bytes for t in tallies.values()) / 1048576:.0f} Mio, {summary['duree_s']} s")
    return summary


def _part(value, i, j, piece):
    """Le morceau (i, j) de [piece] pixels d'une tuile."""
    if uniform(value):
        return value
    return plate(*(part[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece] for part in value))


# --- l'essai : la zone fine sur une petite région --------------------------------------------------------------------------------------

COLOURS = {"terre": (226, 226, 218), "mer ouverte": (62, 122, 198), "eau fermée": (226, 128, 40), "eau intérieure": (40, 170, 160)}


def colour(value, size):
    """Les couleurs de contrôle d'une tuile (celles de la planche du 7 décembre 2026, et un vert d'eau pour l'eau intérieure), mêlées selon
    les parts de chaque pixel."""
    opened, sea, water = (part.astype(np.float32) / 255.0 for part in expand(value, size))
    parts = {"mer ouverte": opened, "eau fermée": sea - opened, "eau intérieure": water - sea, "terre": 1.0 - water}
    return sum(np.array(COLOURS[name], np.float32) * part[..., None] for name, part in parts.items())


def control_image(values, zones, size, path):
    """L'image de contrôle du niveau "zone" sur l'essai : terre gris clair, mer ouverte bleue, eau fermée orange, eau intérieure vert d'eau."""
    xs = sorted({x for x, _ in zones})
    ys = sorted({y for _, y in zones})
    rgb = np.zeros((len(ys) * size, len(xs) * size, 3), dtype=np.float32)
    for (x, y), value in values.items():
        row, col = ys.index(y), xs.index(x)
        rgb[row * size:(row + 1) * size, col * size:(col + 1) * size] = colour(value, size)
    Image.fromarray(np.clip(np.rint(rgb), 0, 255).astype(np.uint8), "RGB").save(path, optimize=True)


def essai(dirs, large_path, bounds, out, work, processes, log=print, waters=None):
    """Le niveau fin et le niveau "zone" sur les tuiles du zoom 8 qui touchent [bounds], sans le monde : tuiles, image de contrôle
    (controle.png), parts du niveau "zone" (zone.npz : rouge, vert, bleu) et comptes (compte.json) dans [out]. [waters] : le fichier des
    eaux intérieures (masque.py eaux), ou None."""
    started = time.time()
    zone, fine = level("zone"), level("fin")
    zones = zone_tiles(bounds, zone["zoom"], touching=True)
    os.makedirs(out, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    xs = [x for x, _ in zones]
    ys = [y for _, y in zones]
    area = (min(xs) / 2 ** zone["zoom"] * 360 - 180, relief.row_latitude(zone["zoom"], max(ys) + 1),
            (max(xs) + 1) / 2 ** zone["zoom"] * 360 - 180, relief.row_latitude(zone["zoom"], min(ys)))
    folder = relief.find_polygons(dirs["complets"], "land_polygons")
    geoms = relief.load_polygons(folder, "land_polygons", area, 3 * 2 * ORIGIN / 2 ** fine["zoom"])
    coast_path = os.path.join(work, "cote-essai.pkl")
    save_coast(geoms, coast_path)
    large, water = read_large(large_path)
    margin_deg = 360.0 / 2 ** fine["zoom"]
    lon, lat, seed_counts = departs(large, water, relief.Coast(geoms), (area[0] - margin_deg, area[1] - margin_deg, area[2] + margin_deg,
                                                                      area[3] + margin_deg), log)
    del geoms
    values, counts = fine_level(zones, coast_path, lon, lat, work, os.path.join(out, "tuiles"), processes, log=log, waters=waters)
    control_image(values, zones, zone["size"], os.path.join(out, "controle.png"))
    xs, ys = sorted(set(xs)), sorted(set(ys))
    size = zone["size"]
    channels = [np.zeros((len(ys) * size, len(xs) * size), dtype=np.uint8) for _ in range(3)]
    for (x, y), value in values.items():
        opened, sea, water = expand(value, size)
        row, col = ys.index(y), xs.index(x)
        for channel, part in zip(channels, (opened, sea - opened, water - sea)):
            channel[row * size:(row + 1) * size, col * size:(col + 1) * size] = part
    np.savez_compressed(os.path.join(out, "zone.npz"), red=channels[0], green=channels[1], blue=channels[2],
                        tiles=np.array([min(xs), min(ys), max(xs), max(ys)]))
    summary = {"bornes": list(bounds), "tuiles_zone": [min(xs), min(ys), max(xs), max(ys)], "departs": seed_counts,
               "fin": counts["fin"].as_dict(), "zone": counts["zone"].as_dict(), "calcul": counts["calcul"],
               "duree_s": round(time.time() - started)}
    with open(os.path.join(out, "compte.json"), "w", encoding="utf-8") as target:
        json.dump(summary, target, ensure_ascii=False, indent=1)
    log(f"essai : {summary['fin']['tuiles']} tuiles fines, {summary['zone']['tuiles']} de la zone, {summary['duree_s']} s")
    return summary


# --- le téléchargement du large ----------------------------------------------------------------------------------------------------

def download_large(path, log=print):
    """Une heure du modèle de température de l'eau (2 Mo) : seule sa grille de mer sert, elle ne change pas d'une heure à l'autre."""
    import mer
    import outils

    latest = outils.fetch_json(f"{outils.SOURCE}/{mer.TEMPERATURE_MODEL}/latest.json")
    run_time = outils.parse_time(latest["reference_time"])
    valid = outils.parse_time(latest["valid_times"][0])
    log(f"{mer.TEMPERATURE_MODEL} : calcul du {run_time:%d/%m/%Y %H h}, heure du {valid:%d/%m %H h}")
    outils.download(outils.source_url(mer.TEMPERATURE_MODEL, run_time, valid), path)


# --- la ligne de commande ------------------------------------------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="Le masque exact de la mer (mer ouverte, eau fermée, terre).")
    sub = parser.add_subparsers(dest="commande", required=True)

    p = sub.add_parser("large")
    p.add_argument("--sortie", required=True)

    p = sub.add_parser("eaux")
    p.add_argument("--sortie", required=True, help="fichier des eaux intérieures (pickle ; son résumé à côté, .json)")
    p.add_argument("--bornes", nargs=4, type=float, metavar=("OUEST", "SUD", "EST", "NORD"), default=None,
                   help="par défaut : la zone fine et deux tuiles fines de marge")
    p.add_argument("--version", default=None, help="une version d'Overture (par défaut : la dernière)")
    p.add_argument("--cache", default=None, help="un dossier où garder chaque fichier lu (une lecture coupée reprend où elle en était)")

    for name in ("fabriquer", "essai"):
        p = sub.add_parser(name)
        p.add_argument("--complets", required=True)
        p.add_argument("--large", required=True, help="une heure du modèle de température de l'eau (python masque.py large)")
        p.add_argument("--sortie", required=True)
        p.add_argument("--travail", default=None, help="fichiers de calcul (par défaut : <sortie>-travail)")
        p.add_argument("--processus", type=int, default=os.cpu_count() or 1)
        p.add_argument("--eaux", default=None, help="les eaux intérieures (python masque.py eaux) ; sans elles, le bleu reste à 0")
        if name == "fabriquer":
            p.add_argument("--simplifies", required=True)
        else:
            p.add_argument("--bornes", nargs=4, type=float, metavar=("OUEST", "SUD", "EST", "NORD"), required=True)

    args = parser.parse_args(argv)
    if args.commande == "large":
        download_large(args.sortie)
        return 0
    if args.commande == "eaux":
        margin = 2 * 360.0 / 2 ** level("fin")["zoom"]
        bounds = args.bornes or (ZONE[0] - margin, ZONE[1] - margin, ZONE[2] + margin, ZONE[3] + margin)
        geoms, summary = fetch_waters(bounds, args.version, cache=args.cache)
        save_waters(geoms, summary, args.sortie)
        return 0
    work = args.travail or args.sortie.rstrip("/\\") + "-travail"
    if args.commande == "essai":
        essai({"complets": args.complets}, args.large, args.bornes, args.sortie, work, args.processus, waters=args.eaux)
        return 0
    summary = fabriquer({"simplifies": args.simplifies, "complets": args.complets}, args.large, args.sortie, work, args.processus,
                        waters=args.eaux)
    with open(os.path.join(work, "compte.json"), "w", encoding="utf-8") as target:
        json.dump(summary, target, ensure_ascii=False, indent=1)
    print(json.dumps(summary["niveaux"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
