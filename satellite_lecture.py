"""Lectures chez EUMETView pour le satellite composé (contrat, section 6.1) : sans compte, licence CC BY 4.0.

  - visible 0,6 µm (vis06_hrfi) et infrarouge 10,5 µm (ir105_hrfi) de Meteosat 12 : WMS GetMap, style brut "raster" (le
    gris stocké, sans palette), EPSG:4326, une boîte centrée sur les points voulus (le centre de chaque pixel est un point),
    interpolation bilinéaire demandée au serveur, par morceaux d'au plus MORCEAU x MORCEAU points ;
  - pluie H40B du H SAF : WCS 2.0.1 GetCoverage, GeoTIFF compressé (Deflate), deux bandes (pluie en mm/h, qualité) ;
  - capacités de ir105_hrfi (8 Ko) : la dernière image parue ;
  - légende JSON de ir105_hrfi (garde de la rampe, 6.4).

Le serveur rend l'image la plus proche quand l'heure demandée n'existe pas, et le dit dans l'en-tête "Warning" ("99 Nearest
value used: time=..."). Chaque lecture compare cette heure à l'heure demandée : une voisine n'est jamais prise pour l'image
(5 : pas de remplacement par une voisine). Le visible n'existe pas la nuit : le serveur répond "No nearest match".

Requêtes séquentielles ou deux à la fois (FLUX), avec un User-Agent qui nomme le client.
"""
import datetime as dt
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image

WMS = "https://view.eumetsat.int/geoserver/mtg_fd/wms"
OWS = "https://view.eumetsat.int/geoserver/ows"
CAPACITES = "https://view.eumetsat.int/geoserver/mtg_fd/ir105_hrfi/ows?service=WMS&version=1.3.0&request=GetCapabilities"
AGENT = "mawsim-atelier (satellite)"
VISIBLE, INFRAROUGE = "vis06_hrfi", "ir105_hrfi"
MORCEAU = 3000  # points de côté d'un morceau (le serveur refuse environ 32 millions de points d'un coup)
FLUX = 2  # requêtes simultanées au plus
DELAI = 240  # secondes par requête
ESSAIS = 3


class ImageAbsente(Exception):
    """L'heure demandée n'existe pas chez EUMETView (pas encore parue, cycle sauté, visible la nuit)."""


class Voisine(ImageAbsente):
    """Le serveur a rendu une autre heure que celle demandée."""


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:00.000Z")


def _open(url, timeout=DELAI):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=timeout)


def _with_retries(action, tries=ESSAIS, pause=5.0):
    """Un essai de plus après une erreur du réseau ou du serveur (5xx) ; une image absente n'est pas réessayée."""
    for attempt in range(tries):
        try:
            return action()
        except ImageAbsente:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
            # 404 compris : vu une fois le 2 décembre 2026 sur une image parue, la lecture suivante a réussi.
            if isinstance(error, urllib.error.HTTPError) and error.code < 500 and error.code not in (404, 429):
                raise
            if attempt == tries - 1:
                raise
            time.sleep(pause * (attempt + 1))


def nearest_time(warning):
    """L'heure que le serveur dit avoir prise ("... time=2026-12-02T15:10:00.000Z ..."), ou None."""
    found = re.search(r"time=(\d{4}-\d\d-\d\dT\d\d:\d\d)", warning or "")
    return found.group(1) if found else None


def check_time(headers, moment):
    used = nearest_time(headers.get("Warning"))
    if used is not None and used != moment.strftime("%Y-%m-%dT%H:%M"):
        raise Voisine(f"le serveur a pris {used} au lieu de {moment:%Y-%m-%dT%H:%M}")


def getmap_url(layer, south, west, north, east, width, height, moment):
    query = {"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": layer, "STYLES": "raster",
             "FORMAT": "image/png", "CRS": "EPSG:4326", "BBOX": f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}",
             "WIDTH": str(width), "HEIGHT": str(height), "TIME": stamp(moment), "interpolations": "bilinear",
             # Sans donnée (hors du disque) : le serveur peint la couleur de fond, blanc par défaut, soit le gris 255 (+30 °C
             # pour l'infrarouge). Fond noir : 0, la valeur "sans donnée" du contrat ; les autres valeurs ne changent pas
             # (vérifié le 2 décembre 2026 sur trois boîtes, dans et hors du disque).
             "BGCOLOR": "0x000000", "TRANSPARENT": "FALSE"}
    return WMS + "?" + urllib.parse.urlencode(query)


def read_piece(layer, grid, row0, row1, col0, col1, moment, opener=_open):
    """Les points [row0, row1) x [col0, col1) de la grille (nord en haut), en gris (flottants ; 0 du serveur : NaN)."""
    lats, lons = grid.lats(), grid.lons()
    half = grid.step / 2
    url = getmap_url(layer, lats[row1 - 1] - half, lons[col0] - half, lats[row0] + half, lons[col1 - 1] + half,
                     col1 - col0, row1 - row0, moment)

    def action():
        with opener(url) as response:
            data = response.read()
            if not data.startswith(b"\x89PNG"):
                text = data[:600].decode("utf-8", "replace")
                if "No nearest match" in text or "InvalidDimensionValue" in text:
                    raise ImageAbsente(f"{layer} {moment:%Y-%m-%dT%H:%M} : pas d'image")
                raise OSError(f"{layer} : réponse inattendue du serveur ({text[:200]!r})")
            check_time(response.headers, moment)
        image = np.array(Image.open(io.BytesIO(data)).convert("L"), dtype=float)
        if image.shape != (row1 - row0, col1 - col0):
            raise OSError(f"{layer} : image de {image.shape} au lieu de {(row1 - row0, col1 - col0)}")
        image[image == 0] = np.nan
        return image

    return _with_retries(action)


def pieces(grid, size=MORCEAU):
    return [(r, min(r + size, grid.nlat), c, min(c + size, grid.nlon))
            for r in range(0, grid.nlat, size) for c in range(0, grid.nlon, size)]


def read_grid(layer, grid, moment, opener=_open, flux=FLUX, size=MORCEAU):
    """Toute une grille, morceau par morceau (FLUX à la fois). Lève ImageAbsente si l'heure n'existe pas."""
    out = np.empty(grid.shape)
    parts = pieces(grid, size)
    with ThreadPoolExecutor(flux) as pool:
        results = list(pool.map(lambda p: read_piece(layer, grid, *p, moment, opener), parts))
    for (r0, r1, c0, c1), values in zip(parts, results):
        out[r0:r1, c0:c1] = values
    return out


def read_rain(south, west, north, east, moment, scale=None, opener=_open):
    """La pluie H40B (mm/h, négatifs et -99 mis à 0, NaN hors des données) sur une boîte ; rend (valeurs nord en haut,
    latitude du bord nord, longitude du bord ouest, pas en latitude, pas en longitude). [scale] : facteur de réduction du
    serveur (WCS 2.0, extension de mise à l'échelle) pour le disque."""
    import tifffile  # seulement pour la pluie

    query = [("service", "WCS"), ("version", "2.0.1"), ("request", "GetCoverage"), ("coverageId", "mtg_fd__h40b"),
             ("format", "image/tiff"), ("subset", f"Lat({south},{north})"), ("subset", f"Long({west},{east})"),
             ("subset", f'time("{stamp(moment)}")'), ("geotiff:compression", "Deflate")]
    if scale:
        query.append(("SCALEFACTOR", str(scale)))
    url = OWS + "?" + urllib.parse.urlencode(query)

    def action():
        with opener(url) as response:
            data = response.read()
        if not data.startswith((b"II", b"MM")):
            text = data[:600].decode("utf-8", "replace")
            if "time" in text and ("No" in text or "Invalid" in text or "not" in text):
                raise ImageAbsente(f"H40B {moment:%Y-%m-%dT%H:%M} : pas de donnée")
            raise OSError(f"H40B : réponse inattendue ({text[:200]!r})")
        with tifffile.TiffFile(io.BytesIO(data)) as tiff:
            page = tiff.pages[0]
            values = page.asarray()[..., 0].astype(float)
            transform = page.geotiff_tags["ModelTransformation"]
        return values, transform

    values, transform = _with_retries(action)
    step_lon, west_edge, step_lat, north_edge = transform[0][0], transform[0][3], transform[1][1], transform[1][3]
    missing = values <= -98
    values[values < 0] = 0
    values[missing] = np.nan
    return values, north_edge, west_edge, -step_lat if step_lat < 0 else step_lat, step_lon


def rain_on(values, north_edge, west_edge, step_lat, step_lon, lats, lons):
    """La pluie rapportée aux points lats x lons, en bilinéaire entre les centres des cellules (6.2, point 6)."""
    from satellite_calcul import bilinear

    rows = (north_edge - np.asarray(lats, dtype=float)) / step_lat - 0.5
    cols = (np.asarray(lons, dtype=float) - west_edge) / step_lon - 0.5
    rr, cc = np.meshgrid(rows, cols, indexing="ij")
    return bilinear(values, rr, cc)


def latest_time(opener=_open, clock=time.time):
    """La dernière image de l'infrarouge parue (capacités, valeur par défaut de la dimension du temps). Les capacités passent
    par un cache Varnish de 120 s (en-tête "cache-control: public, max-age=120", relevé du 2 décembre 2026) : une image
    nouvelle y paraîtrait jusqu'à 2 minutes plus tard. Un paramètre qui change toutes les 15 s fait lire la réponse fraîche,
    une fois par relecture, sans charger davantage le serveur."""
    with opener(f"{CAPACITES}&mawsim={int(clock() // 15)}", timeout=60) as response:
        text = response.read().decode("utf-8", "replace")
    found = re.search(r'name="time"\s+default="(\d{4}-\d\d-\d\dT\d\d:\d\d)', text)
    if not found:
        raise OSError("capacités d'EUMETView sans heure par défaut")
    return dt.datetime.strptime(found.group(1), "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)


def wait_for(moment, deadline, pause=15.0, opener=_open, clock=time.time, sleep=time.sleep):
    """Attend que l'image [moment] paraisse (capacités relues toutes les [pause] secondes) jusqu'à [deadline] (horloge
    [clock]). Rend la dernière heure parue (>= moment), ou None à l'échéance."""
    while True:
        try:
            last = latest_time(opener, clock)
            if last >= moment:
                return last
        except (OSError, urllib.error.URLError) as error:
            print(f"  capacités illisibles ({type(error).__name__}), nouvel essai", flush=True)
        if clock() + pause > deadline:
            return None
        sleep(pause)


def legend(opener=_open):
    url = WMS + "?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetLegendGraphic&LAYER=" + INFRAROUGE + "&FORMAT=application/json"
    with opener(url, timeout=60) as response:
        return json.load(response)
