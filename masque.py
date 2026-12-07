"""Le masque exact de la mer, fait une fois par l'atelier : pour chaque pixel, sa part de mer ouverte et sa part d'eau fermée.

Pour quoi : la température corrigée par le relief (l'app) sépare la terre de la mer. La côte d'un modèle météo est fausse d'une
maille (2 à 13 km) : là où il la place au large, la vraie mer prend la valeur de la terre. Ce masque donne la côte que dessine le
fond de carte (les polygones de terre d'OpenStreetMap, ceux du relief, relief.py) et dit quelles eaux sont reliées au large.

Chaque pixel (PNG RVB, sans alpha) : rouge = part du pixel en mer ouverte, vert = part en eau fermée, en 255es ; la terre est le
reste (255 - rouge - vert) ; le bleu vaut 0 (réservé : une part d'eau intérieure pourrait y venir sans gêner un lecteur d'aujourd'hui).

  - mer ouverte : l'eau reliée au large par la règle de la carte de la mer de l'app (SeaReach) : un passage de moins de
    2 x CLEARANCE (350 m) ne relie rien. Le large : les points où les quatre mailles du modèle de température de l'eau sont en
    mer (mer.open_sea, les départs de la carte de la mer) et, là où ce modèle n'a pas d'eau à moins d'une maille (la mer
    Caspienne), l'eau à plus de FAR (10 km) de toute terre ;
  - eau fermée : la mer d'OpenStreetMap que la règle ne relie pas au large (une lagune derrière un passage étroit, un port
    fermé, un chenal) ;
  - terre : le reste, lacs et sebkhas compris (pour OpenStreetMap, un lac est de la terre).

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
    python masque.py fabriquer --simplifies DOSSIER --complets DOSSIER --large FICHIER.om --sortie TUILES [--travail D] [--processus N]
    python masque.py essai --bornes O S E N --complets DOSSIER --large FICHIER.om --sortie DOSSIER [--travail D] [--processus N]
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
ENCODING = "rg-parts"  # rouge : part de mer ouverte, vert : part d'eau fermée, en 255es ; bleu à 0
SOURCE_TEXT = ("Masque de la mer : côtes (c) contributeurs OpenStreetMap (ODbL), large d'après le modèle océanique de Météo-France "
               "(Open-Meteo, CC BY 4.0)")
# Les valeurs uniformes : terre, mer ouverte, eau fermée, en (rouge, eau) où eau = rouge + vert.
LAND, OPEN, CLOSED = (0, 0), (255, 255), (0, 255)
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

def draw_rings(rings, lvl, col0, row0, width, height, supersample=SUPERSAMPLE):
    """Les seizièmes de terre (0 à 16) des pixels [row0, row0 + height) x [col0, col0 + width) du niveau : chaque pixel a [supersample] x
    [supersample] sous-pixels, de la terre si leur centre est dans un polygone ([rings] : (contour en mètres Mercator, plein), relief.clip_rings).

    Un remplissage par lignes, exact : pour chaque ligne de sous-pixels, les croisements de son centre avec les arêtes, puis le nombre
    d'enroulement non nul (deux polygones qui se recouvrent, comme les morceaux d'OpenStreetMap découpés avec 50 m de recouvrement, restent
    de la terre ; un trou est de l'eau). Les coordonnées sont celles de la grille entière, pas de la fenêtre : deux fenêtres qui se
    recouvrent dessinent les mêmes sous-pixels, et une tuile a la même côte que ses voisines dans leurs marges. Le dessin de Pillow
    (relief.draw_rings) compte au contraire les bords (un sous-pixel de terre en trop en moyenne) et arrondit les sommets dans la fenêtre."""
    sub = pixel_size(lvl) / supersample
    cols, rows = width * supersample, height * supersample
    starts_x, starts_y, ends_x, ends_y = [], [], [], []
    for coords, filled in rings:
        if len(coords) < 4:
            continue
        xs = (coords[:, 0] + ORIGIN) / sub - col0 * supersample
        ys = (ORIGIN - coords[:, 1]) / sub - row0 * supersample
        area = float(np.dot(xs[:-1], ys[1:]) - np.dot(xs[1:], ys[:-1]))
        if (area > 0) != filled:  # contour extérieur dans un sens, trou dans l'autre
            xs, ys = xs[::-1], ys[::-1]
        starts_x.append(xs[:-1])
        starts_y.append(ys[:-1])
        ends_x.append(xs[1:])
        ends_y.append(ys[1:])
    cover = np.zeros((height, cols + 1), dtype=np.int16)
    if starts_x:
        x0, y0, x1, y1 = (np.concatenate(v) for v in (starts_x, starts_y, ends_x, ends_y))
        # Les lignes r dont le centre r + 0,5 est dans [bas, haut) de l'arête : chaque contour fermé y croise autant de fois vers le haut
        # que vers le bas, et le nombre d'enroulement revient à zéro au bout de chaque ligne.
        low, high = np.minimum(y0, y1), np.maximum(y0, y1)
        first = np.clip(np.ceil(low - 0.5), 0, rows).astype(np.int64)
        last = np.clip(np.ceil(high - 0.5), 0, rows).astype(np.int64)
        count = last - first
        keep = count > 0
        x0, y0, x1, y1, first, count = x0[keep], y0[keep], x1[keep], y1[keep], first[keep], count[keep]
        if len(count):
            edge = np.repeat(np.arange(len(count)), count)
            row = first[edge] + np.arange(int(count.sum())) - np.repeat(np.cumsum(count) - count, count)
            x = x0[edge] + (row + 0.5 - y0[edge]) * ((x1 - x0) / (y1 - y0))[edge]
            wind = np.where(y1[edge] < y0[edge], 1, -1).astype(np.int32)
            order = np.lexsort((x, row))
            row, x, wind = row[order], x[order], wind[order]
            inside = np.flatnonzero(np.cumsum(wind)[:-1] > 0)
            begin = np.clip(np.ceil(x[inside] - 0.5), 0, cols).astype(np.int64)
            end = np.clip(np.ceil(x[inside + 1] - 0.5), 0, cols).astype(np.int64)
            span = end > begin
            line = row[inside][span] // supersample
            np.add.at(cover, (line, begin[span]), 1)
            np.add.at(cover, (line, end[span]), -1)
    cover = np.cumsum(cover, axis=1, dtype=np.int16)[:, :cols]
    return cover.reshape(height, width, supersample).sum(axis=2).astype(np.uint8)


def draw_land(coast, lvl, col0, row0, width, height):
    """Les seizièmes de terre des pixels [row0, row0 + height) x [col0, col0 + width) du niveau (uint8, 0 : eau entière, FULL : terre
    entière), d'après les polygones de [coast] (relief.Coast). Sans rien dessiner : "mer" si aucun polygone ne touche la fenêtre,
    "terre" si elle est dans un polygone (land_array en fait un tableau)."""
    import shapely

    size = pixel_size(lvl)
    left = -ORIGIN + col0 * size
    top = ORIGIN - row0 * size
    box = (left, top - height * size, left + width * size, top)
    window = shapely.box(*box)
    with coast.lock:
        found = coast.tree.query(window, predicate="intersects")
        if not len(found):
            return "mer"
        if any(shapely.contains(coast.geoms[i], window) for i in found):
            return "terre"
        rings = relief.clip_rings([coast.geoms[i] for i in found], box)
    return draw_rings(rings, lvl, col0, row0, width, height)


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


# --- passe A : l'eau profonde et ses morceaux, tuile par tuile ---------------------------------------------------------------------

_COASTS = {}


def coast_from(path):
    """La relief.Coast des polygones rangés dans [path] (pickle), lue une fois par processus."""
    coast = _COASTS.get(path)
    if coast is None:
        with open(path, "rb") as source:
            coast = relief.Coast(pickle.load(source))
        _COASTS[path] = coast
    return coast


def label_dtype(count):
    return np.uint8 if count < 256 else (np.uint16 if count < 65536 else np.uint32)


def survey(task):
    """Passe A d'une tuile : sa terre (avec la marge), son eau profonde et ses morceaux. Rend un résumé : "terre" (aucune eau dans la
    fenêtre), "mer" (aucune terre dans la fenêtre : un seul morceau, toute la tuile), ou "cote" (morceaux numérotés de 1 à n, leurs
    bords, ceux qui contiennent un départ ; la terre, les numéros et les bandes des bords rangés dans un fichier pour la passe B)."""
    lvl, (x, y), coast_path, seeds, folder, margin, radius = task
    ndi = _ndi()
    size = lvl["size"]
    span = size + 2 * margin
    land = draw_land(coast_from(coast_path), lvl, x * size - margin, y * size - margin, span, span)
    if isinstance(land, str):
        kind = land
    else:
        kind = "mer" if not land.any() else ("terre" if (land == FULL).all() else "cote")
    if kind == "mer":
        return {"tile": (x, y), "kind": "mer", "labels": 1, "seeded": [1] if seeds is not None and len(seeds[0]) else []}
    if kind == "terre":
        return {"tile": (x, y), "kind": "terre", "labels": 0, "seeded": []}
    rows = np.full(span, radius) if radius is not None else radius_px(lvl, row_latitudes(lvl, y * size - margin, span))
    deep = deep_water(land, rows)[margin:margin + size, margin:margin + size]
    labels, count = ndi.label(deep, structure=four())
    labels = labels.astype(label_dtype(count))
    seeded = []
    if seeds is not None and len(seeds[0]):
        found = labels[seeds[1], seeds[0]]
        seeded = np.unique(found[found > 0]).tolist()
    np.savez_compressed(tile_file(folder, x, y), land=land, labels=labels, top=labels[:margin], bottom=labels[size - margin:],
                        left=labels[:, :margin], right=labels[:, size - margin:])
    edges = (labels[0].copy(), labels[-1].copy(), labels[:, 0].copy(), labels[:, -1].copy())  # haut, bas, gauche, droite
    return {"tile": (x, y), "kind": "cote", "labels": int(count), "seeded": seeded, "edges": edges}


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


def plate(red, water):
    """Une tuile : (rouge, eau) en tableaux, ou deux entiers si elle est uniforme. Eau = rouge + vert, la part d'eau du pixel."""
    if red.min() == red.max() and water.min() == water.max():
        return int(red.flat[0]), int(water.flat[0])
    return red, water


def uniform(value):
    return isinstance(value[0], int)


def finish(task):
    """Passe B d'une tuile : les pixels que garde l'eau reliée (son bord rendu jusqu'à la côte, avec les bandes des voisines), puis
    (rouge, eau) de chaque pixel. Rend ((x, y), tuile ou valeur uniforme)."""
    lvl, (x, y), kinds, opens, folder, margin, radius = task
    size = lvl["size"]
    kind = kinds[(0, 0)]
    if kind == "terre":
        return (x, y), LAND
    if kind == "mer" and opens[(0, 0)][1]:
        return (x, y), OPEN
    span = size + 2 * margin
    reached = np.zeros((span, span), dtype=bool)
    if kind == "cote":
        with np.load(tile_file(folder, x, y)) as data:
            land, labels = data["land"], data["labels"]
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
    water = WATER[FULL - land[core]]
    red = np.where(kept[core], water, 0).astype(np.uint8)
    return (x, y), plate(red, water)


def finish_task(lvl, tile, surveys, opens, folder, margin, radius):
    x, y = tile
    kinds, near = {}, {}
    for dx, dy in ((0, 0),) + NEIGHBOURS:
        info = surveys.get((x + dx, y + dy))
        if info is not None:
            kinds[(dx, dy)] = info["kind"]
            near[(dx, dy)] = opens[(x + dx, y + dy)]
    return lvl, tile, kinds, near, folder, margin, radius


# --- les tuiles, les niveaux larges ------------------------------------------------------------------------------------------------

def expand(value, size):
    """(rouge, eau) en tableaux [size] x [size], même pour une tuile uniforme."""
    if uniform(value):
        return np.full((size, size), value[0], dtype=np.uint8), np.full((size, size), value[1], dtype=np.uint8)
    return value


def shrink(value, factor):
    """Le niveau [factor] fois plus large : chaque pixel est la moyenne de [factor] x [factor] pixels, arrondie (rouge et eau à part :
    l'ordre rouge <= eau est gardé). Une valeur uniforme le reste, exactement."""
    if uniform(value):
        return value
    red, water = value
    height, width = red.shape
    shape = (height // factor, factor, width // factor, factor)
    return plate(np.rint(red.reshape(shape).mean(axis=(1, 3))).astype(np.uint8),
                 np.rint(water.reshape(shape).mean(axis=(1, 3))).astype(np.uint8))


def assemble(parts, count, size):
    """Une tuile faite de [count] x [count] morceaux ([parts] : {(colonne, ligne) : valeur}) de [size] pixels."""
    values = list(parts.values())
    if all(uniform(v) for v in values) and len(set(values)) == 1 and len(values) == count * count:
        return values[0]
    red = np.zeros((count * size, count * size), dtype=np.uint8)
    water = np.zeros((count * size, count * size), dtype=np.uint8)
    for (i, j), value in parts.items():
        r, w = expand(value, size)
        red[j * size:(j + 1) * size, i * size:(i + 1) * size] = r
        water[j * size:(j + 1) * size, i * size:(i + 1) * size] = w
    return plate(red, water)


def encode(value, size):
    """PNG RVB sans alpha : rouge = mer ouverte, vert = eau fermée (eau - rouge), bleu à 0."""
    red, water = expand(value, size)
    rgb = np.zeros((size, size, 3), dtype=np.uint8)
    rgb[..., 0] = red
    rgb[..., 1] = water - red
    out = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(out, format="PNG", compress_level=9)
    return out.getvalue()


def decode(png):
    """(mer ouverte, eau fermée) d'une tuile, en 255es."""
    rgb = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))
    return rgb[..., 0], rgb[..., 1]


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
            name = {LAND: "terre", OPEN: "mer ouverte", CLOSED: "eau fermée"}.get(value, "autre")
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
    lvl, tile, kinds, near, folder, margin, radius, out, later, per = task
    _, value = finish((lvl, tile, kinds, near, folder, margin, radius))
    tally = Tally()
    if later:
        return tile, value, tally, None
    publish_value(out, lvl, tile[0], tile[1], value, tally)
    return tile, None, tally, shrink(value, lvl["size"] // per)


# --- la fabrication ------------------------------------------------------------------------------------------------------------------

def run(function, tasks, processes, log=print, label="", every=500):
    """Les résultats de [function] sur [tasks], dans l'ordre ; en parallèle sur [processes] processus (1 : dans ce processus)."""
    started = time.time()
    total = len(tasks)
    if processes <= 1:
        results = map(function, tasks)
        pool = None
    else:
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=processes)
        results = pool.map(function, tasks, chunksize=2)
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


def reach_level(lvl, tiles, ring, coast_path, seeds, work, processes, radius=None, log=print):
    """Passes A et jointures d'un niveau sur [tiles] et [ring] : rend (résumés, morceaux reliés, dossier, marge, comptes)."""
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
    tasks = [(lvl, tile, coast_path, seeds.get(tile), folder, margin, radius) for tile in list(tiles) + list(ring)]
    surveys = {}
    for info in run(survey, tasks, processes, log, f"passe A, {lvl['id']}"):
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


def fine_level(zones, coast_path, lon, lat, work, out, processes, levels=LEVELS, radius=None, log=print):
    """Le niveau fin sur les tuiles [zones] du niveau "zone" (leurs filles), puis le niveau "zone" : rend ({tuile de la zone : sa
    valeur}, comptes). [out] None : rien n'est écrit (les valeurs seules)."""
    zone, fine = level("zone", levels), level("fin", levels)
    ratio = 2 ** (fine["zoom"] - zone["zoom"])
    tiles = [(ratio * x + i, ratio * y + j) for x, y in zones for j in range(ratio) for i in range(ratio)]
    ring = ring_of(tiles, 2 ** fine["zoom"])
    seeds = seeds_by_tile(fine, lon, lat, set(tiles) | set(ring))
    surveys, opens, folder, margin, counts = reach_level(fine, tiles, ring, coast_path, seeds, work, processes, radius, log)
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


def manifest(tallies, built=None, osm=None, levels=LEVELS):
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
        "source": SOURCE_TEXT,
    }


def fabriquer(dirs, large_path, out, work, processes, log=print, levels=LEVELS, world_geoms=None, fine_geoms=None, seeds=None, built=None):
    """Le masque entier : le monde (polygones simplifiés), la zone fine (polygones complets), la zone, la racine, et masque.json.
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
    values, fine_counts = fine_level(zones, fine_path, lon, lat, work, out, processes, levels, log=log)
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
        json.dump(manifest(tallies, built, osm, levels), target, ensure_ascii=False, indent=1)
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
    red, water = value
    return plate(red[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece], water[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece])


# --- l'essai : la zone fine sur une petite région --------------------------------------------------------------------------------------

def control_image(values, zones, size, path):
    """L'image de contrôle du niveau "zone" sur l'essai : terre gris clair, mer ouverte bleue, eau fermée orange (les couleurs de la planche
    du 7 décembre 2026), mêlées selon les parts de chaque pixel."""
    xs = sorted({x for x, _ in zones})
    ys = sorted({y for _, y in zones})
    rgb = np.zeros((len(ys) * size, len(xs) * size, 3), dtype=np.float32)
    for (x, y), value in values.items():
        red, water = expand(value, size)
        opened = red.astype(np.float32) / 255.0
        closed = (water.astype(np.float32) - red) / 255.0
        landed = 1.0 - opened - closed
        block = (np.array([226, 226, 218], np.float32) * landed[..., None] + np.array([62, 122, 198], np.float32) * opened[..., None]
                 + np.array([226, 128, 40], np.float32) * closed[..., None])
        row, col = ys.index(y), xs.index(x)
        rgb[row * size:(row + 1) * size, col * size:(col + 1) * size] = block
    Image.fromarray(np.clip(np.rint(rgb), 0, 255).astype(np.uint8), "RGB").save(path, optimize=True)


def essai(dirs, large_path, bounds, out, work, processes, log=print):
    """Le niveau fin et le niveau "zone" sur les tuiles du zoom 8 qui touchent [bounds], sans le monde : tuiles, image de contrôle
    (controle.png), valeurs du niveau "zone" (zone.npz) et comptes (compte.json) dans [out]."""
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
    values, counts = fine_level(zones, coast_path, lon, lat, work, os.path.join(out, "tuiles"), processes, log=log)
    control_image(values, zones, zone["size"], os.path.join(out, "controle.png"))
    xs, ys = sorted(set(xs)), sorted(set(ys))
    red = np.zeros((len(ys) * zone["size"], len(xs) * zone["size"]), dtype=np.uint8)
    wat = np.zeros_like(red)
    for (x, y), value in values.items():
        r, w = expand(value, zone["size"])
        row, col = ys.index(y), xs.index(x)
        red[row * zone["size"]:(row + 1) * zone["size"], col * zone["size"]:(col + 1) * zone["size"]] = r
        wat[row * zone["size"]:(row + 1) * zone["size"], col * zone["size"]:(col + 1) * zone["size"]] = w
    np.savez_compressed(os.path.join(out, "zone.npz"), red=red, water=wat, tiles=np.array([min(xs), min(ys), max(xs), max(ys)]))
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

    for name in ("fabriquer", "essai"):
        p = sub.add_parser(name)
        p.add_argument("--complets", required=True)
        p.add_argument("--large", required=True, help="une heure du modèle de température de l'eau (python masque.py large)")
        p.add_argument("--sortie", required=True)
        p.add_argument("--travail", default=None, help="fichiers de calcul (par défaut : <sortie>-travail)")
        p.add_argument("--processus", type=int, default=os.cpu_count() or 1)
        if name == "fabriquer":
            p.add_argument("--simplifies", required=True)
        else:
            p.add_argument("--bornes", nargs=4, type=float, metavar=("OUEST", "SUD", "EST", "NORD"), required=True)

    args = parser.parse_args(argv)
    if args.commande == "large":
        download_large(args.sortie)
        return 0
    work = args.travail or args.sortie.rstrip("/\\") + "-travail"
    if args.commande == "essai":
        essai({"complets": args.complets}, args.large, args.bornes, args.sortie, work, args.processus)
        return 0
    summary = fabriquer({"simplifies": args.simplifies, "complets": args.complets}, args.large, args.sortie, work, args.processus)
    with open(os.path.join(work, "compte.json"), "w", encoding="utf-8") as target:
        json.dump(summary, target, ensure_ascii=False, indent=1)
    print(json.dumps(summary["niveaux"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
