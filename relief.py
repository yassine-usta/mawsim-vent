"""Le relief de la carte de Mawsim : des tuiles d'altitude de la terre seule, faites une fois, servies par Cloudflare.

Pourquoi : les Terrain Tiles d'AWS (codage Terrarium) que l'app ombrait jusqu'ici contiennent aussi les fonds marins (ETOPO1 et
d'autres), ombrés comme des montagnes : la mer paraît en relief. L'atelier reprend ces tuiles, garde l'altitude sur la terre, met
la mer à 0 m (plate : MapLibre n'y trace aucune ombre) et ne publie pas les tuiles qui n'ont que de la mer.

Comment, tuile par tuile (même grille que celle d'AWS : z/x/y, 256 pixels, Mercator) :

  1. la tuile d'AWS (altitude = R x 256 + G + B / 256 - 32768, en mètres) ;
  2. la part de terre de chaque pixel, prise dans les polygones de terre d'OpenStreetMap (osmdata.openstreetmap.de, licence ODbL),
     les mêmes côtes que le fond de carte de l'app (OpenFreeMap, tiré d'OpenStreetMap) ; dessinés à quatre fois la taille puis
     moyennés : le bord de côte est fondu au pixel près, sans escalier ;
  3. altitude publiée = part de terre x altitude d'AWS : la mer à 0 m, la terre telle quelle, y compris sous le niveau de la mer
     (une dépression, la mer Morte à -430 m) ; une terre plus basse que LOWEST_LAND est un fond marin qui a débordé sur un pixel
     côtier : elle passe à 0 m.

Les lacs ne sont pas retirés : pour OpenStreetMap un lac est de la terre (seule la côte compte), et AWS les donne plats, à leur
altitude (vérifié sur les dix plus grands, le 2 décembre 2026). Les mers que OpenStreetMap classe comme côte (mer Noire, mer
Caspienne) sont de la mer.

Couverture : voir LAYERS. Une couche = des zooms, une zone, et les polygones qui la dessinent. Chaque couche est découpée en PARTS
d'au plus MAX_FILES fichiers (un Worker de Cloudflare par partie : 20 000 fichiers au plus, garde de 15 000), par zooms puis par
bandes de latitude. Une tuile est dans une partie si son zoom est dans ses zooms et si son centre est dans ses bornes. Hors de toute
partie (zoom plus fin que la couche, zone non couverte) l'app agrandit la tuile du zoom plus grossier ; dans la zone d'une
partie, une tuile absente est de la mer (0 m). Le manifeste `relief.json` donne les parties à l'app.

Usage :
    python relief.py plan   --simplifies DOSSIER --complets DOSSIER --sortie plan.json
    python relief.py parties plan.json                       (la liste des parties)
    python relief.py matrice plan.json [--parties 3,1]       (la matrice du workflow : les parties sauf la première, ou celles qu'on reprend)
    python relief.py premiere plan.json [--parties 3,1]      ("oui" si la première partie et le manifeste sont à refaire)
    python relief.py partage plan.json --sortie f.json       (le manifeste et des tuiles rangées, pour l'essai croisé de l'app)
    python relief.py fabriquer plan.json NUMERO --simplifies DOSSIER --complets DOSSIER --sortie DOSSIER [--cache DOSSIER]
    python relief.py essai --sortie DOSSIER --bornes O S E N --zooms MIN MAX --simplifies DOSSIER [--complets DOSSIER]
    python relief.py telecharger --dossier DOSSIER [--complets]
"""
import argparse
import concurrent.futures
import datetime as dt
import io
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

import numpy as np
from PIL import Image

AWS = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
OSM_SIMPLIFIES = "https://osmdata.openstreetmap.de/download/simplified-land-polygons-complete-3857.zip"
OSM_COMPLETS = "https://osmdata.openstreetmap.de/download/land-polygons-split-3857.zip"
AGENT = "mawsim-atelier"
SIZE = 256
ORIGIN = math.pi * 6378137.0  # demi-circonférence de la Terre en Mercator, en mètres
MAX_LAT = 85.0511287798066
WORLD = (-180.0, -MAX_LAT, 180.0, MAX_LAT)
SEA_LEVEL = 0.0
LOWEST_LAND = -450.0  # m : la terre la plus basse du monde est la rive de la mer Morte, vers -430 m
SUPERSAMPLE = 4
MAX_FILES = 14500  # par partie : sous la garde de 15 000 de publier.py (marge de _headers, empreinte.json et relief.json)
MAX_ZOOM = 10  # le plus fin des zooms publiés : AWS l'a continu aux raccords (le 11 a des tuiles vides à côté de la terre)

# Les couches, de la plus grossière à la plus fine : (nom, (zoom min, zoom max), zone (ouest, sud, est, nord), polygones).
# Les noms sont ceux des régions, jamais d'un lieu précis. Polygones : "simplifies" (OpenStreetMap généralisé pour les zooms 0 à 9 :
# la côte à 0,14 à 0,33 pixel de la complète, mesuré le 2 décembre 2026) ou "complets" (la côte entière, plus lourde).
LAYERS = (
    ("monde", (0, 7), WORLD, "simplifies"),
    # Le zoom 8 sans l'Antarctique : sa glace seule prendrait un Worker (10 000 tuiles) pour un relief que personne ne regarde de
    # près ; l'app y agrandit le zoom 7.
    ("monde sauf l'antarctique", (8, 8), (-180.0, -60.0, 180.0, MAX_LAT), "simplifies"),
    ("europe, afrique du nord, moyen-orient", (9, 9), (-25.0, 10.0, 65.0, 72.0), "simplifies"),
    ("mediterranee, maghreb, proche-orient", (10, 10), (-18.0, 14.0, 62.0, 48.0), "complets"),
)
WORKER = "mawsim-relief"  # la première partie ; les suivantes : mawsim-relief-2, mawsim-relief-3...
MANIFEST = "relief.json"
MANIFEST_VERSION = 1
SOURCE_TEXT = ("Relief : Terrain Tiles (SRTM, GMTED2010, ETOPO1 et autres, Mapzen et AWS), côtes (c) contributeurs OpenStreetMap (ODbL)")


# --- la grille ---------------------------------------------------------------------------------------------------------------

def tile_box(z, x, y):
    """(ouest, sud, est, nord) d'une tuile, en mètres Mercator."""
    size = 2 * ORIGIN / 2 ** z
    left = -ORIGIN + x * size
    top = ORIGIN - y * size
    return left, top - size, left + size, top


def merc(lon, lat):
    lat = np.clip(lat, -MAX_LAT, MAX_LAT)
    return np.radians(lon) * 6378137.0, np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)) * 6378137.0


def tile_center(z, x, y):
    """(longitude, latitude) du centre d'une tuile, en degrés."""
    n = 2 ** z
    lon = (x + 0.5) / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 0.5) / n))))
    return lon, lat


def row_latitude(z, y):
    """Latitude du bord nord de la ligne [y] de tuiles (y = 2**z : le bord sud de la dernière)."""
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / 2 ** z))))


def tile_range(z, bounds):
    """((x0, x1), (y0, y1)) : les tuiles de zoom [z] dont le centre est dans [bounds] (ouest, sud, est, nord), bornes incluses
    des deux côtés des tuiles, à filtrer ensuite par [in_bounds]."""
    west, south, east, north = bounds
    n = 2 ** z
    x0 = max(0, int(math.floor((west + 180.0) / 360.0 * n)) - 1)
    x1 = min(n - 1, int(math.ceil((east + 180.0) / 360.0 * n)) + 1)
    y0 = max(0, int(math.floor((1 - math.asinh(math.tan(math.radians(min(north, MAX_LAT)))) / math.pi) / 2 * n)) - 1)
    y1 = min(n - 1, int(math.ceil((1 - math.asinh(math.tan(math.radians(max(south, -MAX_LAT)))) / math.pi) / 2 * n)) + 1)
    return (x0, x1), (y0, y1)


def in_bounds(bounds, z, x, y):
    """Vrai si le centre de la tuile est dans [bounds] : ouest et sud inclus, est et nord exclus."""
    lon, lat = tile_center(z, x, y)
    west, south, east, north = bounds
    return west <= lon < east and south <= lat < north


def touches(bounds, z, x, y):
    """Vrai si la tuile touche [bounds] (ouest, sud, est, nord en degrés)."""
    n = 2 ** z
    tile_west, tile_east = x / n * 360.0 - 180.0, (x + 1) / n * 360.0 - 180.0
    tile_north, tile_south = row_latitude(z, y), row_latitude(z, y + 1)
    west, south, east, north = bounds
    return tile_east > west and tile_west < east and tile_north > south and tile_south < north


def in_part(part, z, x, y):
    """Vrai si la tuile est de cette partie : son zoom est dans ses zooms, et son centre dans ses bornes. C'est la seule règle,
    celle de l'atelier comme celle de l'app (couloirs/format-relief-a8.md)."""
    low, high = part["zooms"]
    return low <= z <= high and in_bounds(part["bounds"], z, x, y)


def part_of(parts, z, x, y):
    """La première partie qui porte la tuile, ou None."""
    return next((part for part in parts if in_part(part, z, x, y)), None)


# --- la terre ------------------------------------------------------------------------------------------------------------------

class Coast:
    """Les polygones de terre (Mercator, mètres) d'une source, avec un index : la part de terre de chaque pixel d'une tuile.

    Les opérations de géométrie (index, prédicats, découpe) passent par un verrou : GEOS construit ses index à la première
    utilisation d'un polygone préparé, et plusieurs fils qui s'y mettent ensemble font tomber le processus (erreur de segmentation
    vue sur les polygones complets, le 2 décembre 2026). Le dessin des pixels et l'encodage se font hors du verrou."""

    def __init__(self, geoms):
        import shapely

        self.geoms = list(geoms)
        shapely.prepare(self.geoms)
        self.tree = shapely.STRtree(self.geoms)
        self.lock = threading.Lock()

    def candidates(self, z, x, y):
        import shapely

        with self.lock:
            return self.tree.query(shapely.box(*tile_box(z, x, y)), predicate="intersects")

    def land_tiles(self, z, bounds, touching=False):
        """[(x, y)] des tuiles de zoom [z], de centre dans [bounds], qui touchent de la terre. [touching] : toutes celles qui touchent
        [bounds], même par un coin (l'essai local d'une petite zone en a besoin aux zooms où aucun centre n'y tombe)."""
        import shapely

        (x0, x1), (y0, y1) = tile_range(z, bounds)
        size = 2 * ORIGIN / 2 ** z
        xs = np.arange(x0, x1 + 1)
        found = []
        for y in range(y0, y1 + 1):
            top = ORIGIN - y * size
            boxes = shapely.box(-ORIGIN + xs * size, top - size, -ORIGIN + (xs + 1) * size, top)
            with self.lock:
                hits = self.tree.query(boxes, predicate="intersects")
            for index in sorted(set(hits[0].tolist())):
                x = int(xs[index])
                if touches(bounds, z, x, y) if touching else in_bounds(bounds, z, x, y):
                    found.append((x, y))
        return found

    def cover(self, z, x, y):
        """Part de terre (0 à 1) de chaque pixel de la tuile : un tableau 256 x 256, ou None s'il n'y a pas de terre."""
        import shapely

        box = tile_box(z, x, y)
        with self.lock:
            found = self.tree.query(shapely.box(*box), predicate="intersects")
            if not len(found):
                return None
            window = shapely.box(*box)
            if any(shapely.contains(self.geoms[i], window) for i in found):
                return np.ones((SIZE, SIZE), dtype=np.float32)
            rings = clip_rings([self.geoms[i] for i in found], box)
        return draw_rings(rings, box)


def clip_rings(geoms, box):
    """Les contours (extérieur puis trous) des polygones découpés à [box], en tableaux de coordonnées : [(contour, plein)]."""
    import shapely

    left, bottom, right, top = box
    rings = []
    for geom in geoms:
        part = shapely.clip_by_rect(geom, left, bottom, right, top)
        if part.is_empty:
            continue
        for polygon in getattr(part, "geoms", [part]):
            if polygon.geom_type != "Polygon" or polygon.is_empty:
                continue
            rings.append((np.asarray(polygon.exterior.coords, dtype=np.float64), True))
            rings += [(np.asarray(ring.coords, dtype=np.float64), False) for ring in polygon.interiors]
    return rings


def draw_rings(rings, box, size=SIZE, supersample=SUPERSAMPLE):
    """La part de terre de chaque pixel de [box] (ouest, sud, est, nord, en mètres) : les contours dessinés à [supersample] fois la
    taille (terre : 255, trou : 0), puis moyennés. Un pixel de côté entier vaut un quart à 4 x 4 : le bord de côte est fondu."""
    from PIL import ImageDraw

    left, bottom, right, top = box
    big = size * supersample
    image = Image.new("L", (big, big), 0)
    draw = ImageDraw.Draw(image)
    scale = big / (right - left)
    for array, filled in rings:
        draw.polygon(np.column_stack([(array[:, 0] - left) * scale, (top - array[:, 1]) * scale]).ravel().tolist(), fill=255 if filled else 0)
    values = np.asarray(image, dtype=np.float32) / 255.0
    return values.reshape(size, supersample, size, supersample).mean(axis=(1, 3))


def rasterize(geoms, box, size=SIZE, supersample=SUPERSAMPLE):
    """La part de terre de chaque pixel de [box] pour une liste de polygones (sans verrou : à l'usage d'un seul fil)."""
    return draw_rings(clip_rings(geoms, box), box, size, supersample)


def load_polygons(folder, name, bounds=None, margin=0.0):
    """Les polygones d'un fichier (pyshp), en Mercator ; seuls ceux qui touchent [bounds] (ouest, sud, est, nord en degrés), élargis de
    [margin] mètres, si la zone est donnée : le fichier complet pèse 1,3 Go et ses 850 000 polygones se lisent en 15 s."""
    import shapefile
    from shapely.geometry import shape

    path = os.path.join(folder, name)
    reader = shapefile.Reader(path)
    box = None
    if bounds:
        (west, south, east, north) = bounds
        box = [*(float(v) for v in merc(west, south)), *(float(v) for v in merc(east, north))]
        box = [box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin]
    geoms = []
    for item in reader.iterShapes():
        if box is not None:
            b = item.bbox
            if b[2] < box[0] or b[0] > box[2] or b[3] < box[1] or b[1] > box[3]:
                continue
        geoms.append(shape(item.__geo_interface__))
    reader.close()
    return geoms


def find_polygons(folder, shapefile_name):
    """Le dossier qui contient [shapefile_name].shp, à n'importe quelle profondeur sous [folder] (les archives en ont un de plus)."""
    for directory, _, names in os.walk(folder):
        if shapefile_name + ".shp" in names:
            return directory
    raise FileNotFoundError(f"{shapefile_name}.shp introuvable sous {folder}")


def coast_for(kind, dirs, bounds, zoom=0):
    """La Coast de la source [kind] ("simplifies" ou "complets") pour la zone [bounds] et les tuiles du zoom [zoom] et des suivants.
    Les polygones sont lus avec une marge d'une tuile du zoom [zoom] : une tuile dont le centre est dans la zone déborde de la zone
    d'une demi-tuile, et sa terre peut n'être que dans ce débord. Sans cette marge, le plan (qui lit la zone de la couche) et la
    fabrication (qui lit celle de la partie, plus étroite) ne comptaient pas les mêmes tuiles : une tuile de bord de bande manquait
    (relief.yml du 3 décembre 2026, partie 3 : 8 283 tuiles pour 8 284 annoncées)."""
    margin = 2 * ORIGIN / 2 ** zoom
    if kind == "simplifies":
        folder = find_polygons(dirs["simplifies"], "simplified_land_polygons")
        return Coast(load_polygons(folder, "simplified_land_polygons", bounds, margin))
    folder = find_polygons(dirs["complets"], "land_polygons")
    return Coast(load_polygons(folder, "land_polygons", bounds, margin))


# --- le plan ---------------------------------------------------------------------------------------------------------------------

def make_part(layer, zooms, bounds, tiles):
    return {"layer": layer, "zooms": [zooms[0], zooms[1]], "bounds": [round(v, 6) for v in bounds], "tiles": tiles}


def plan_layer(layer, zooms, bounds, tiles_by_zoom, max_files=MAX_FILES):
    """Les parties d'une couche. [tiles_by_zoom] : {zoom: [(x, y)]} des tuiles de terre de la couche. Les zooms se groupent tant
    que le total tient dans [max_files] ; un zoom plus lourd est coupé en bandes de latitude (aux bords de tuiles de ce zoom),
    en gardant les bandes aussi égales que possible. Les bornes d'une partie sont celles de la couche, resserrées en latitude pour
    une bande : la règle "le centre est dans les bornes" porte exactement les mêmes tuiles que celles qu'on a comptées."""
    west, south, east, north = bounds
    parts = []
    group, group_count = [], 0

    def flush():
        nonlocal group, group_count
        if group:
            parts.append(make_part(layer, (group[0], group[-1]), bounds, group_count))
            group, group_count = [], 0

    for z in range(zooms[0], zooms[1] + 1):
        count = len(tiles_by_zoom.get(z, ()))
        if count == 0:
            group.append(z)  # un zoom sans terre ne coûte rien et garde la couverture continue
            continue
        if count <= max_files:
            if group_count + count > max_files:
                flush()
            group.append(z)
            group_count += count
            continue
        flush()
        rows = {}
        for x, y in tiles_by_zoom[z]:
            rows[y] = rows.get(y, 0) + 1
        needed = math.ceil(count / max_files)
        target = count / needed
        starts, total = [min(rows)], 0
        for y in sorted(rows):
            if total > 0 and (total + rows[y] > max_files or (len(starts) < needed and total >= target)):
                starts.append(y)
                total = 0
            total += rows[y]
        # La bande k va de sa première ligne de terre à la veille de la première de la suivante (des lignes sans terre s'y glissent
        # sans coûter un fichier) : les bandes se touchent, et la première monte jusqu'au nord de la couche, la dernière descend au sud.
        ends = [s - 1 for s in starts[1:]] + [2 ** z - 1]
        for k, (first, last) in enumerate(zip(starts, ends)):
            band_north = north if k == 0 else min(north, row_latitude(z, first))
            band_south = south if k == len(starts) - 1 else max(south, row_latitude(z, last + 1))
            count_band = sum(rows[y] for y in rows if first <= y <= last)
            parts.append(make_part(layer, (z, z), (west, band_south, east, band_north), count_band))
    flush()
    return parts


def plan(dirs, layers=LAYERS, max_files=MAX_FILES, log=print):
    """Le plan : les couches, leurs parties et le nombre de tuiles de terre de chacune. Charge les polygones de chaque couche."""
    parts = []
    for name, zooms, bounds, kind in layers:
        started = time.time()
        coast = coast_for(kind, dirs, bounds, zooms[0])
        tiles = {z: coast.land_tiles(z, bounds) for z in range(zooms[0], zooms[1] + 1)}
        layer_parts = plan_layer(name, zooms, bounds, tiles, max_files)
        for part in layer_parts:
            part["polygons"] = kind
        parts += layer_parts
        log(f"couche {name} : zooms {zooms[0]} à {zooms[1]}, {sum(len(v) for v in tiles.values())} tuiles de terre, "
            f"{len(layer_parts)} partie(s), {time.time() - started:.0f} s")
    for number, part in enumerate(parts, start=1):
        part["number"] = number
        part["worker"] = worker_name(number)
    return {"version": MANIFEST_VERSION, "parts": parts, "max_zoom": max(p["zooms"][1] for p in parts),
            "files": sum(p["tiles"] for p in parts)}


def sample_tiles(plan_, count, seed=7):
    """[(z, x, y, numéro de la partie ou 0)] : des tuiles du monde à tous les zooms du plan et au-delà, dont celles que la règle "centre dans
    les bornes" départage de justesse (les deux côtés de chaque bord de bande et de zone). Sert à vérifier que l'app range les tuiles
    comme l'atelier (essai croisé : app/src/test/resources/relief/partage.json)."""
    import random

    rng = random.Random(seed)
    parts = plan_["parts"]
    zooms = sorted({z for p in parts for z in range(p["zooms"][0], p["zooms"][1] + 1)} | {plan_["max_zoom"] + 1, plan_["max_zoom"] + 2})
    chosen = set()
    for _ in range(count):
        z = rng.choice(zooms)
        n = 2 ** z
        chosen.add((z, rng.randrange(n), rng.randrange(n)))
    for part in parts:  # les tuiles de part et d'autre de chaque bord de la partie, au zoom de ses tuiles
        west, south, east, north = part["bounds"]
        for z in range(part["zooms"][0], part["zooms"][1] + 1):
            (x0, x1), (y0, y1) = tile_range(z, part["bounds"])
            for y in range(max(0, y0 - 1), min(2 ** z, y1 + 2)):
                for x in (x0 - 1, x0, x0 + 1, x1 - 1, x1, x1 + 1):
                    if 0 <= x < 2 ** z and rng.random() < 0.5:
                        chosen.add((z, x, y))
            for x in range(max(0, x0 - 1), min(2 ** z, x1 + 2)):
                for y in (y0 - 1, y0, y0 + 1, y1 - 1, y1, y1 + 1):
                    if 0 <= y < 2 ** z and rng.random() < 0.5:
                        chosen.add((z, x, y))
    out = []
    for z, x, y in sorted(chosen):
        part = part_of(parts, z, x, y)
        out.append([z, x, y, part["number"] if part else 0])
    return out


def parse_selection(text, plan_):
    """Les numéros de parties demandés par "3,1" (ou "3 1"), ou None pour toutes (texte vide, "toutes"). Un numéro qui n'est pas dans le plan
    est une erreur : une reprise ne doit pas passer sous silence une partie qu'elle ne fera pas."""
    text = (text or "").strip().lower()
    if text in ("", "toutes", "tout", "all"):
        return None
    try:
        numbers = {int(piece) for piece in text.replace(",", " ").split()}
    except ValueError:
        raise SystemExit(f"parties illisibles : {text!r} (attendu : des numéros, par exemple 3,1)")
    unknown = sorted(numbers - {p["number"] for p in plan_["parts"]})
    if unknown:
        raise SystemExit(f"partie inconnue : {', '.join(str(n) for n in unknown)} (le plan en a {len(plan_['parts'])})")
    return numbers


def worker_name(number):
    """Le Worker de la partie [number] (à partir de 1) : mawsim-relief, mawsim-relief-2..."""
    return WORKER if number == 1 else f"{WORKER}-{number}"


# --- les tuiles --------------------------------------------------------------------------------------------------------------------

def decode(png):
    """Altitudes (m) d'un PNG Terrarium."""
    array = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"), dtype=np.float64)
    return array[..., 0] * 256.0 + array[..., 1] + array[..., 2] / 256.0 - 32768.0


def encode(heights):
    """PNG Terrarium (RVB, sans alpha) d'altitudes en mètres."""
    value = np.clip(np.asarray(heights, dtype=np.float64) + 32768.0, 0.0, 65535.99609375)
    red = np.floor(value / 256.0)
    green = np.floor(value - red * 256.0)
    blue = np.floor((value - np.floor(value)) * 256.0)
    out = io.BytesIO()
    Image.fromarray(np.dstack([red, green, blue]).astype(np.uint8), "RGB").save(out, format="PNG")
    return out.getvalue()


def land_only(heights, cover):
    """Altitudes de la terre seule : part de terre x altitude. La mer (part 0) est à 0 m. Une terre sous LOWEST_LAND est un fond marin
    qui a débordé sur un pixel côtier : elle passe à 0 m."""
    base = np.where(heights < LOWEST_LAND, SEA_LEVEL, heights)
    return cover * base + (1.0 - cover) * SEA_LEVEL


class TileAbsent(Exception):
    """AWS n'a pas cette tuile (404) : elle n'est pas publiée, et la partie le dit sans en être refusée."""


def fetch_tile(z, x, y, cache=None, tries=4, opener=urllib.request.urlopen):
    """Les octets du PNG d'AWS d'une tuile, repris après une coupure ; [cache] : un dossier où les garder."""
    path = os.path.join(cache, f"{z}-{x}-{y}.png") if cache else None
    if path and os.path.exists(path):
        with open(path, "rb") as source:
            return source.read()
    request = urllib.request.Request(AWS.format(z=z, x=x, y=y), headers={"User-Agent": AGENT})
    for attempt in range(1, tries + 1):
        try:
            with opener(request, timeout=30) as response:
                data = response.read()
            if path:
                os.makedirs(cache, exist_ok=True)
                with open(path + ".part", "wb") as out:
                    out.write(data)
                os.replace(path + ".part", path)
            return data
        except urllib.error.HTTPError as error:
            if error.code == 404 or attempt == tries:
                raise TileAbsent(f"{z}/{x}/{y} : {error.code}") if error.code == 404 else error
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if attempt == tries:
                raise
        time.sleep(2 * attempt)


def make_tile(z, x, y, coast, fetch):
    """(PNG, état) de la tuile : état "terre" (publiée), "mer" (aucune terre : pas de fichier) ou "suspecte" (publiée, mais AWS
    n'a que des zéros là où la côte dit de la terre : un trou d'AWS à signaler)."""
    cover = coast.cover(z, x, y)
    if cover is None or not (cover > 0).any():
        return None, "mer"
    heights = decode(fetch(z, x, y))
    state = "terre"
    land = cover > 0.5
    if land.sum() > 64 and not np.any(heights[land] != 0.0):
        state = "suspecte"
    return encode(land_only(heights, cover)), state


def build_part(part, coast, out, fetch, workers=8, log=print, touching=False):
    """Écrit les tuiles de la partie dans [out]/z/x/y.png ; rend (fichiers, octets, suspectes, échecs). Les tuiles qui n'ont que de la mer ne
    s'écrivent pas."""
    jobs = []
    for z in range(part["zooms"][0], part["zooms"][1] + 1):
        for x, y in coast.land_tiles(z, part["bounds"], touching):
            if touching or in_part(part, z, x, y):
                jobs.append((z, x, y))
    started = time.time()

    def work(job):
        z, x, y = job
        try:
            png, state = make_tile(z, x, y, coast, fetch)
        except TileAbsent as error:
            return job, None, f"absente : {error}"
        except Exception as error:  # une tuile en échec ne retient pas les autres : la partie sera refusée à la fin
            return job, None, f"échec : {error}"
        if png is not None:
            path = os.path.join(out, str(z), str(x), f"{y}.png")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as target:
                target.write(png)
        return job, png, state

    files = size = 0
    suspect, failed, absent = [], [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for done, (job, png, state) in enumerate(pool.map(work, jobs), start=1):
            if state.startswith("échec"):
                failed.append((job, state))
            elif state.startswith("absente"):
                absent.append(job)
            elif png is not None:
                files += 1
                size += len(png)
                if state == "suspecte":
                    suspect.append(job)
            if done % 2000 == 0:
                log(f"  {done} tuiles sur {len(jobs)} ({time.time() - started:.0f} s)")
    log(f"partie {part.get('number', '?')} : {files} fichiers, {size / 1048576:.0f} Mio, {len(suspect)} suspectes, {len(absent)} absentes d'AWS, "
        f"{len(failed)} échecs, {time.time() - started:.0f} s")
    return files, size, suspect, failed


# --- le manifeste -------------------------------------------------------------------------------------------------------------------

def base_url(worker, suffix):
    return f"https://{worker}.{suffix}/"


def manifest(plan_, suffix, built=None):
    """relief.json : ce que l'app lit pour trouver les tuiles. Servi par le Worker de la première partie, écrit avec lui."""
    built = built or dt.datetime.now(dt.timezone.utc)
    return {
        "version": MANIFEST_VERSION,
        "kind": "relief",
        "encoding": "terrarium",
        "tile_size": SIZE,
        "path": "{z}/{x}/{y}.png",
        "minzoom": min(p["zooms"][0] for p in plan_["parts"]),
        "maxzoom": plan_["max_zoom"],
        "sea": "absent",  # dans la zone d'une partie, une tuile absente est de la mer : 0 m
        "built": f"{built:%Y-%m-%dT%H:%MZ}",
        "source": SOURCE_TEXT,
        "parts": [{"base": base_url(p["worker"], suffix), "zooms": p["zooms"], "bounds": p["bounds"], "tiles": p["tiles"]} for p in plan_["parts"]],
    }


# --- les téléchargements ----------------------------------------------------------------------------------------------------------

def download_polygons(folder, complets=False, opener=urllib.request.urlopen, log=print):
    """Télécharge et décompresse les polygones de terre d'OpenStreetMap sous [folder] (une fois : un dossier déjà là sert)."""
    wanted = [("simplifies", OSM_SIMPLIFIES, "simplified_land_polygons")] + ([("complets", OSM_COMPLETS, "land_polygons")] if complets else [])
    for name, url, shp in wanted:
        target = os.path.join(folder, name)
        try:
            find_polygons(target, shp)
            log(f"{name} : déjà là")
            continue
        except FileNotFoundError:
            pass
        os.makedirs(target, exist_ok=True)
        archive = os.path.join(folder, name + ".zip")
        log(f"{name} : téléchargement de {url}")
        request = urllib.request.Request(url, headers={"User-Agent": AGENT})
        with opener(request, timeout=300) as response, open(archive, "wb") as out:
            while True:
                block = response.read(1 << 20)
                if not block:
                    break
                out.write(block)
        with zipfile.ZipFile(archive) as zipped:
            zipped.extractall(target)
        os.remove(archive)


# --- la ligne de commande ------------------------------------------------------------------------------------------------------------

def dirs_of(args):
    return {"simplifies": args.simplifies, "complets": args.complets}


def load_plan(path):
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Le relief de la terre seule (tuiles Terrarium).")
    sub = parser.add_subparsers(dest="commande", required=True)

    p = sub.add_parser("plan")
    p.add_argument("--simplifies", required=True)
    p.add_argument("--complets")
    p.add_argument("--sortie", default="plan.json")

    p = sub.add_parser("parties")
    p.add_argument("plan")

    p = sub.add_parser("matrice")
    p.add_argument("plan")
    p.add_argument("--parties", default="", help="seulement ces parties (par exemple 3,1) ; vide : toutes")

    p = sub.add_parser("premiere")
    p.add_argument("plan")
    p.add_argument("--parties", default="")

    p = sub.add_parser("partage")
    p.add_argument("plan")
    p.add_argument("--tuiles", type=int, default=3000)
    p.add_argument("--sortie", required=True)

    p = sub.add_parser("fabriquer")
    p.add_argument("plan")
    p.add_argument("numero", type=int)
    p.add_argument("--simplifies", required=True)
    p.add_argument("--complets")
    p.add_argument("--sortie", required=True)
    p.add_argument("--cache")

    p = sub.add_parser("essai")
    p.add_argument("--sortie", required=True)
    p.add_argument("--bornes", nargs=4, type=float, metavar=("OUEST", "SUD", "EST", "NORD"), required=True)
    p.add_argument("--zooms", nargs=2, type=int, metavar=("MIN", "MAX"), required=True)
    p.add_argument("--simplifies", required=True)
    p.add_argument("--complets")
    p.add_argument("--cache")

    p = sub.add_parser("telecharger")
    p.add_argument("--dossier", required=True)
    p.add_argument("--complets", action="store_true")

    args = parser.parse_args(argv)
    if args.commande == "telecharger":
        download_polygons(args.dossier, args.complets)
        return 0
    if args.commande == "parties":
        plan_ = load_plan(args.plan)
        print(json.dumps([{"numero": p["number"], "worker": p["worker"], "polygones": p["polygons"], "tuiles": p["tiles"]} for p in plan_["parts"]]))
        return 0
    if args.commande == "matrice":
        # La matrice de relief.yml : toutes les parties sauf la première, que le workflow publie en dernier (elle porte le manifeste).
        plan_ = load_plan(args.plan)
        chosen = parse_selection(args.parties, plan_)
        parts = [p for p in plan_["parts"] if p["number"] != 1 and (chosen is None or p["number"] in chosen)]
        print(json.dumps({"include": [{"numero": p["number"], "worker": p["worker"], "polygones": p["polygons"]} for p in parts]}))
        return 0
    if args.commande == "premiere":
        # "oui" si la première partie (et le manifeste) est à refaire : toutes les parties, ou la 1 demandée.
        plan_ = load_plan(args.plan)
        chosen = parse_selection(args.parties, plan_)
        print("oui" if chosen is None or 1 in chosen else "non")
        return 0
    if args.commande == "partage":
        plan_ = load_plan(args.plan)
        data = {"manifest": manifest(plan_, "essai.workers.dev", dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc)), "tiles": sample_tiles(plan_, args.tuiles)}
        with open(args.sortie, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
        print(f"{len(data['tiles'])} tuiles : {args.sortie}")
        return 0
    if args.commande == "plan":
        result = plan(dirs_of(args))
        with open(args.sortie, "w", encoding="utf-8") as out:
            json.dump(result, out, indent=1)
        print(f"{len(result['parts'])} parties, {result['files']} tuiles de terre : {args.sortie}")
        return 0
    if args.commande == "fabriquer":
        part = next((p for p in load_plan(args.plan)["parts"] if p["number"] == args.numero), None)
        if part is None:
            print(f"pas de partie {args.numero} dans {args.plan}")
            return 1
        coast = coast_for(part["polygons"], dirs_of(args), part["bounds"], part["zooms"][0])
        files, _, suspect, failed = build_part(part, coast, args.sortie, lambda z, x, y: fetch_tile(z, x, y, args.cache))
        if failed:
            print(f"{len(failed)} tuiles en échec, la partie n'est pas publiable : {failed[:5]}")
            return 1
        if files > MAX_FILES:
            print(f"{files} fichiers, plus que les {MAX_FILES} permis par partie")
            return 1
        if files != part["tiles"]:
            print(f"Écart avec le plan : {files} fichiers pour {part['tiles']} annoncés ({files - part['tiles']:+d}).")
        return 0
    if args.commande == "essai":
        kind = "complets" if args.complets and args.zooms[1] >= 10 else "simplifies"
        coast = coast_for(kind, dirs_of(args), args.bornes, args.zooms[0])
        part = make_part("essai", args.zooms, args.bornes, 0)
        part["number"] = 1
        files, size, suspect, failed = build_part(part, coast, args.sortie, lambda z, x, y: fetch_tile(z, x, y, args.cache), touching=True)
        return 1 if failed else 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
