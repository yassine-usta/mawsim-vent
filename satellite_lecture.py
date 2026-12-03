"""Lectures chez EUMETView pour le satellite composé (contrat, section 6.1) : sans compte, licence CC BY 4.0.

  - visible 0,6 µm (vis06_hrfi) et infrarouge 10,5 µm (ir105_hrfi) de Meteosat 12 : WMS GetMap, style brut "raster" (le
    gris stocké, sans palette), EPSG:4326, une boîte centrée sur les points voulus (le centre de chaque pixel est un point),
    interpolation bilinéaire demandée au serveur, par morceaux d'au plus MORCEAU x MORCEAU points ;
  - (la pluie H40B ne se lit plus ici : chez EUMETView elle paraît 15 à 20 minutes après l'infrarouge ; voir satellite_pluie.py) ;
  - capacités de ir105_hrfi et de vis06_hrfi (8 Ko) : la dernière image parue de chacune (le visible n'est attendu que s'il
    est encore produit, expected_layers) ;
  - légende JSON de ir105_hrfi (garde de la rampe, 6.4).

Le serveur rend l'image la plus proche quand l'heure demandée n'existe pas, et le dit dans l'en-tête "Warning" ("99 Nearest
value used: time=..."). Chaque lecture compare cette heure à l'heure demandée : une voisine n'est jamais prise pour l'image
(5 : pas de remplacement par une voisine). Le visible n'existe pas la nuit : le serveur répond "No nearest match".

Requêtes séquentielles ou deux à la fois (FLUX), avec un User-Agent qui nomme le client.
"""
import datetime as dt
import http.client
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
CAPACITES = "https://view.eumetsat.int/geoserver/mtg_fd/{layer}/ows?service=WMS&version=1.3.0&request=GetCapabilities"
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


class Passagere(Exception):
    """Une lecture qui a échoué pour une raison qui peut passer (réseau, serveur) après les nouveaux essais : l'image est
    laissée au passage suivant, sans être notée absente (sauf après plusieurs échecs)."""


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:00.000Z")


def _open(url, timeout=DELAI):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=timeout)


RESEAU = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError, SyntaxError)


def _with_retries(action, tries=ESSAIS, pause=5.0, sleep=time.sleep):
    """Nouveaux essais après une erreur du réseau ou du serveur : erreur d'adresse ou de connexion, délai dépassé, réponse
    coupée (IncompleteRead, http.client.HTTPException), PNG tronqué ou illisible (OSError de Pillow), 5xx, 429 et 404 (vu une
    fois le 2 décembre 2026 sur une image parue, la lecture suivante a réussi). Une image absente n'est pas réessayée. Après
    le dernier essai : Passagere."""
    for attempt in range(tries):
        try:
            return action()
        except ImageAbsente:
            raise
        except RESEAU as error:
            if isinstance(error, urllib.error.HTTPError) and error.code < 500 and error.code not in (404, 429):
                raise Passagere(f"HTTP {error.code}") from error
            if attempt == tries - 1:
                raise Passagere(f"{type(error).__name__} : {str(error)[:120]}") from error
            sleep(pause * (attempt + 1))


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


def latest_time(opener=_open, clock=time.time, layer=None):
    """La dernière image de l'infrarouge parue (capacités, valeur par défaut de la dimension du temps). Les capacités passent
    par un cache Varnish de 120 s (en-tête "cache-control: public, max-age=120", relevé du 2 décembre 2026) : une image
    nouvelle y paraîtrait jusqu'à 2 minutes plus tard. Un paramètre qui change toutes les 15 s fait lire la réponse fraîche,
    une fois par relecture, sans charger davantage le serveur."""
    url = CAPACITES.format(layer=layer or INFRAROUGE)
    with opener(f"{url}&mawsim={int(clock() // 15)}", timeout=60) as response:
        text = response.read().decode("utf-8", "replace")
    found = re.search(r'name="time"\s+default="(\d{4}-\d\d-\d\dT\d\d:\d\d)', text)
    if not found:
        raise OSError("capacités d'EUMETView sans heure par défaut")
    return dt.datetime.strptime(found.group(1), "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)


DECROCHE = dt.timedelta(minutes=20)  # une couche dont la dernière image a ce retard sur l'infrarouge n'est plus produite


def expected_layers(latest, first=INFRAROUGE):
    """Les couches attendues d'après leurs capacités : l'infrarouge toujours ; une autre couche (le visible) seulement si sa
    dernière image a moins de DECROCHE de retard sur la dernière de l'infrarouge. La nuit, le visible n'est plus produit : sa
    dernière image est celle du soir, des heures avant ; il n'est alors ni attendu ni lu. Pas d'après le soleil : la grille
    du disque descend à 81° S, où le soleil ne se couche pas en décembre. Le visible paraît parfois quelques minutes après
    l'infrarouge (une image de retard) : 20 minutes laissent passer ce retard et lâchent le visible au plus tard à la seconde
    image de l'infrarouge après le dernier visible du soir."""
    return tuple(layer for layer in latest if layer == first or latest[first] - latest[layer] < DECROCHE)


def wait_for(moment, deadline, pause=15.0, opener=_open, clock=time.time, sleep=time.sleep, layers=None, report=None):
    """Attend que l'image [moment] paraisse dans les capacités de chaque couche attendue de [layers] (l'infrarouge seul par
    défaut ; avec le visible, celui-ci n'est attendu que s'il est encore produit, expected_layers), relues toutes les [pause]
    secondes jusqu'à [deadline] (horloge [clock]). Rend l'heure la plus récente présente dans toutes les couches attendues
    (la plus petite de leurs dernières heures, >= moment), ou None à l'échéance. Chaque couche se lit à part : des capacités de
    l'infrarouge illisibles font relire (relecture en échec) ; celles d'une autre couche (le visible) illisibles reprennent sa
    dernière heure lue pendant cette attente, ou, sans elle, la couche n'est pas attendue (une panne des seules capacités du
    visible ne bloque pas l'image). [report] (dict) reçoit "illisibles" (relectures dont l'infrarouge a échoué), "lectures",
    "attendues" (couches attendues à la dernière relecture) et "dernieres" ({couche: dernière heure connue})."""
    layers = tuple(layers or (INFRAROUGE,))
    report = report if report is not None else {}
    report.setdefault("illisibles", 0)
    report.setdefault("lectures", 0)
    known = {}
    while True:
        report["lectures"] += 1
        for layer in layers:
            try:
                known[layer] = latest_time(opener, clock, layer)
            except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
                if layer == layers[0]:
                    known.pop(layer, None)
                    report["illisibles"] += 1
                    print(f"  capacités illisibles ({type(error).__name__}), nouvel essai", flush=True)
                    break
                print(f"  capacités de {layer} illisibles ({type(error).__name__}) : "
                      f"{'dernière heure lue reprise' if layer in known else 'couche pas attendue'}", flush=True)
        if layers[0] in known:
            latest = {layer: known[layer] for layer in layers if layer in known}
            wanted = expected_layers(latest, layers[0])
            report["attendues"], report["dernieres"] = wanted, latest
            present = min(latest[layer] for layer in wanted)
            if present >= moment:
                return present
        if clock() + pause > deadline:
            return None
        sleep(pause)


def legend(opener=_open):
    url = WMS + "?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetLegendGraphic&LAYER=" + INFRAROUGE + "&FORMAT=application/json"
    with opener(url, timeout=60) as response:
        return json.load(response)
