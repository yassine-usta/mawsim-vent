"""Satellite composé : géométrie des niveaux, codage des tuiles, moyennes, recette et fond de ciel clair (sans réseau).

Contrat : couloirs/format-tuiles-satellite.md, tenu à côté de l'application (sections citées entre parenthèses). Ce module
ne lit ni n'écrit sur le réseau : satellite_lecture.py lit EUMETView, satellite.py mène le passage, satellite_envoi.py
envoie sur Cloudflare.

Grilles de calcul (tableaux "nord en haut" : ligne 0 au nord, colonne 0 à l'ouest) :
  - G4 : les points du niveau 4 (0,005°, zone fine), lus tels quels chez EUMETView ;
  - G3 : les points du niveau 3 (0,01°, Europe et Méditerranée), lus tels quels ; le niveau 2 en est la moyenne ;
  - G1 : les points du niveau 1 (0,04°, disque), lus à 0,04° (6.3, depuis le 3 décembre 2026) ; le niveau 0 en est la moyenne.
L'opacité se calcule sur ces trois grilles, avec un fond de ciel clair à leur maille ; les niveaux 2 et 0 sont des moyennes
des trois canaux de sortie (opacité, gris de l'infrarouge, pluie).
"""
import math
import os

import numpy as np
from PIL import Image
from scipy import ndimage

CELLS = 375  # mailles par tuile : 376 points de côté (2)

# Niveaux du contrat (3) : maille, tuiles du globe, zone publiée en indices de tuiles (bornes comprises), Worker.
LEVELS = [
    {"id": 0, "step": 0.16, "rows": 3, "cols": 6, "row_min": 0, "row_max": 2, "col_min": 1, "col_max": 4, "worker": "principal"},
    {"id": 1, "step": 0.04, "rows": 12, "cols": 24, "row_min": 1, "row_max": 10, "col_min": 7, "col_max": 16, "worker": "principal"},
    {"id": 2, "step": 0.02, "rows": 24, "cols": 48, "row_min": 15, "row_max": 19, "col_min": 22, "col_max": 29, "worker": "principal"},
    {"id": 3, "step": 0.01, "rows": 48, "cols": 96, "row_min": 30, "row_max": 39, "col_min": 44, "col_max": 59, "worker": "fin"},
    {"id": 4, "step": 0.005, "rows": 96, "cols": 192, "row_min": 64, "row_max": 70, "col_min": 98, "col_max": 106, "worker": "fin"},
    # Ajouté le 2 décembre 2026 à la demande de la relecture de l'app (C6) : un pas de finesse de 2 entre 0,16° et 0,04° au lieu
    # de 4. Tuiles de 30°, 90° S à 90° N et 90° O à 90° E (le disque et sa marge). Identifiant 5 pour ne changer ni les chemins
    # ni les identifiants des autres niveaux ; le manifeste range les niveaux du plus grossier au plus fin. Dans le Worker fin :
    # avec le principal, celui-ci passerait la garde de 15 000 fichiers (16 802).
    {"id": 5, "step": 0.08, "rows": 6, "cols": 12, "row_min": 0, "row_max": 5, "col_min": 3, "col_max": 8, "worker": "fin"},
]
LEVEL_FINE = (2, 3, 4)  # niveaux qui n'ont que les images à 20 minutes des 6 dernières heures (5)
LEVELS_BY_STEP = sorted(LEVELS, key=lambda lv: -lv["step"])
# La grille de la pluie H40B chez EUMETView (9 000 x 9 000 points de 0,01556°) : hors d'elle, la pluie est inconnue
# (contrat, rain.zone).
RAIN_ZONE = {"south": -70.0, "north": 70.0, "west": -70.0, "east": 70.0}

# Codage des canaux (4).
IR_LOW, IR_HIGH = -80.0, 30.0
RAIN_MAX = 60.0


class Grille:
    """Points de [lat_s, lat_n] x [lon_o, lon_e] au pas [step] (bornes comprises), nord en haut."""

    def __init__(self, nom, lat_s, lat_n, lon_o, lon_e, step):
        self.nom, self.step = nom, step
        self.lat_s, self.lat_n, self.lon_o, self.lon_e = lat_s, lat_n, lon_o, lon_e
        self.nlat = int(round((lat_n - lat_s) / step)) + 1
        self.nlon = int(round((lon_e - lon_o) / step)) + 1

    @property
    def shape(self):
        return self.nlat, self.nlon

    def lats(self):
        return self.lat_n - np.arange(self.nlat) * self.step

    def lons(self):
        return self.lon_o + np.arange(self.nlon) * self.step

    def __repr__(self):
        return f"Grille({self.nom}, {self.nlat} x {self.nlon} points de {self.step}°)"


def level(identifier):
    return LEVELS[identifier]


def level_grid(identifier):
    """La grille des points de la zone publiée d'un niveau."""
    lv = LEVELS[identifier]
    side = CELLS * lv["step"]
    return Grille(f"n{identifier}", -90 + lv["row_min"] * side, -90 + (lv["row_max"] + 1) * side,
                  -180 + lv["col_min"] * side, -180 + (lv["col_max"] + 1) * side, lv["step"])


# Les grilles de calcul (voir en tête) et la grille de lecture du disque : directement aux points du niveau 1 (0,04°), le
# serveur interpolant en bilinéaire (contrat, 6.3, après la vérification du 3 décembre 2026, rapport A7 section R11 : même
# image lue des deux façons, écart d'opacité moyen 0,009 et de température 0,43 °C au niveau 1, sans biais ; disque lu en
# 55 s au lieu de 236). SATELLITE_PAS_DISQUE=0.02 rend l'ancienne lecture : 0,02°, un point de plus de chaque côté, puis
# moyenne de quatre points par maille.
G4 = level_grid(4)
G3 = level_grid(3)
G1 = level_grid(1)
G4.nom, G3.nom, G1.nom = "g4", "g3", "g1"
# Le disque entier pour les niveaux 0 et 0,08° (contrat : tout le disque au niveau 0) : la Terre se voit de Meteosat jusqu'à
# 81,3° de son point sous le satellite (0°, 0°). G1E prolonge G1 (0,04°) jusqu'à 81° ; le niveau 1 en est découpé (zone du
# contrat, 75°), les niveaux 0 et 0,08° en sont la moyenne. Coût : 17 % de points du disque en plus (rapport A7).
DISQUE_BORD = 81.0
G1E = Grille("g1", -DISQUE_BORD, DISQUE_BORD, -DISQUE_BORD, DISQUE_BORD, G1.step)
G1_DANS_G1E = int(round((G1E.lat_n - G1.lat_n) / G1.step))  # 150 points de G1E au nord et à l'ouest de G1
PAS_DISQUE = float(os.environ.get("SATELLITE_PAS_DISQUE", "0.04"))
FACTEUR_DISQUE = int(round(G1.step / PAS_DISQUE))
_MARGE_DISQUE = PAS_DISQUE if FACTEUR_DISQUE > 1 else 0.0
DISQUE_LU = Grille("disque", G1E.lat_s - _MARGE_DISQUE, G1E.lat_n + _MARGE_DISQUE, G1E.lon_o - _MARGE_DISQUE,
                   G1E.lon_e + _MARGE_DISQUE, PAS_DISQUE)


def disc_to_g1(values):
    """Le disque lu, rapporté aux points de G1E (0,04°, jusqu'à 81°) : moyenne des points fins (6.3), ou tel quel au pas de
    0,04°."""
    if values is None:
        return None
    if FACTEUR_DISQUE == 1:
        return np.asarray(values, dtype=np.float32)
    return average_down(values, FACTEUR_DISQUE, FACTEUR_DISQUE // 2, FACTEUR_DISQUE // 2, G1E.nlat, G1E.nlon)


def level1_from_g1e(values):
    """Le niveau 1 (zone du contrat, 75°) découpé dans G1E."""
    k = G1_DANS_G1E
    return values[k:k + G1.nlat, k:k + G1.nlon]


def tiles_of(identifier):
    """(ligne, colonne) de chaque tuile de la zone d'un niveau, du sud au nord puis d'ouest en est."""
    lv = LEVELS[identifier]
    return [(r, c) for r in range(lv["row_min"], lv["row_max"] + 1) for c in range(lv["col_min"], lv["col_max"] + 1)]


def tile_slice(identifier, row, col):
    """La part du tableau du niveau (nord en haut, zone publiée) qui forme la tuile (row, col) : 376 x 376 points."""
    lv = LEVELS[identifier]
    y0 = (lv["row_max"] - row) * CELLS
    x0 = (col - lv["col_min"]) * CELLS
    return slice(y0, y0 + CELLS + 1), slice(x0, x0 + CELLS + 1)


def point_of(identifier, row, col, y, x):
    """Latitude et longitude du point (y, x) de l'image de la tuile (row, col) (3)."""
    step = LEVELS[identifier]["step"]
    return -90 + (row * CELLS + CELLS - y) * step, -180 + (col * CELLS + x) * step


# ---------------------------------------------------------------------------------------------------------------------
# Codage (4)

def encode(opacity, gray, rain):
    """Les trois octets d'une tuile. [gray] : le gris de l'infrarouge d'EUMETView interpolé (1 à 255, NaN sans donnée) ;
    [opacity] de 0 à 1 ; [rain] en mm/h (NaN : pluie inconnue, codée 0). Sans donnée : les trois canaux à 0."""
    nodata = ~np.isfinite(gray) | (gray < 0.5)
    r = np.round(np.clip(np.nan_to_num(opacity), 0, 1) * 255)
    g = np.clip(np.round(np.nan_to_num(gray)), 1, 255)
    b = np.round(255 * np.sqrt(np.clip(np.nan_to_num(rain), 0, RAIN_MAX) / RAIN_MAX))
    for channel in (r, g, b):
        channel[nodata] = 0
    return np.stack([r, g, b], -1).astype(np.uint8)


def decode(rgb, rain_known=True):
    """Lecture d'une tuile comme l'app (8) : (opacité, température en °C, pluie en mm/h), NaN sans donnée."""
    rgb = np.asarray(rgb, dtype=float)
    g = rgb[..., 1]
    nodata = g == 0
    opacity = rgb[..., 0] / 255
    celsius = IR_LOW + (g - 1) / 254 * (IR_HIGH - IR_LOW)
    rain = (rgb[..., 2] / 255) ** 2 * RAIN_MAX if rain_known else np.full(g.shape, np.nan)
    for value in (opacity, celsius, rain):
        value[nodata] = np.nan
    return opacity, celsius, rain


def save_tile(rgb, path):
    """PNG RVB sans alpha (3)."""
    Image.fromarray(rgb, "RGB").save(path, optimize=False, compress_level=6)


def celsius(gray):
    """Température de brillance (°C) depuis le gris de l'infrarouge (rampe de la légende, 4) ; NaN sans donnée."""
    gray = np.asarray(gray, dtype=float)
    out = IR_LOW + (gray - 1) / 254 * (IR_HIGH - IR_LOW)
    return np.where(np.isfinite(gray) & (gray >= 0.5), out, np.nan)


def gray_of(temperature):
    """L'inverse de celsius (flottant, non arrondi)."""
    return 1 + (np.asarray(temperature, dtype=float) - IR_LOW) / (IR_HIGH - IR_LOW) * 254


# ---------------------------------------------------------------------------------------------------------------------
# Interpolation et moyennes (3, 6.3)

def prepare_bilinear(values):
    """Ce que bilinear calcule une fois par tableau (valeurs en float64, trous à 0, masque des valeurs) : à garder quand un
    même tableau est lu bloc par bloc (la pluie H40B, 5 568 x 5 568 points)."""
    values = np.asarray(values, dtype=float)
    valid = np.isfinite(values)
    return np.where(valid, values, 0.0), valid.astype(float)


def bilinear(values, rows, cols, prepared=None):
    """Valeurs d'un tableau aux positions fractionnaires (ligne, colonne), en bilinéaire ; NaN hors du tableau ou si un des
    quatre voisins manque (pas de valeur inventée au bord d'un trou). [prepared] : prepare_bilinear(values) déjà fait."""
    filled, valid = prepared if prepared is not None else prepare_bilinear(values)
    out = ndimage.map_coordinates(filled, [rows, cols], order=1, mode="constant", cval=np.nan)
    ok = ndimage.map_coordinates(valid, [rows, cols], order=1, mode="constant", cval=0.0)
    return np.where(ok > 0.999, out, np.nan)


def _kernel(factor):
    """Poids de la moyenne des points fins sur une maille grossière centrée : demi-poids aux bords ([1, 2, 1] / 4 pour 2,
    [1, 2, 2, 2, 1] / 8 pour 4)."""
    half = factor // 2
    weights = np.ones(2 * half + 1)
    weights[0] = weights[-1] = 0.5
    return weights / weights.sum()


def average_down(values, factor, offset_rows=0, offset_cols=0, count_rows=None, count_cols=None):
    """Moyenne des points fins autour de chaque point grossier. Le point grossier (i, j) est sur le point fin
    (offset_rows + i x factor, offset_cols + j x factor) ; un point grossier dont le point fin du centre est sans donnée
    reste sans donnée, sinon la moyenne porte sur les points fins valides. Hors du tableau fin : sans donnée."""
    values = np.asarray(values, dtype=np.float32)  # le disque lu à 0,02° (ancienne lecture) comptait 66 millions de points
    valid = np.isfinite(values)
    weights = _kernel(factor)
    num = np.where(valid, values, np.float32(0))
    den = valid.astype(np.float32)
    for axis in (0, 1):
        num = ndimage.correlate1d(num, weights, axis=axis, mode="constant", cval=0.0)
        den = ndimage.correlate1d(den, weights, axis=axis, mode="constant", cval=0.0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(valid, num / np.maximum(den, 1e-12), np.nan)
    count_rows = count_rows if count_rows is not None else (values.shape[0] - 1 - offset_rows) // factor + 1
    count_cols = count_cols if count_cols is not None else (values.shape[1] - 1 - offset_cols) // factor + 1
    rows = offset_rows + np.arange(count_rows) * factor
    cols = offset_cols + np.arange(count_cols) * factor
    out = np.full((count_rows, count_cols), np.nan, dtype=np.float32)
    rin = (rows >= 0) & (rows < values.shape[0])
    cin = (cols >= 0) & (cols < values.shape[1])
    out[np.ix_(rin, cin)] = mean[np.ix_(rows[rin], cols[cin])]
    return out


def coarse_from_level1(values1, identifier, base=None):
    """Un niveau plus grossier (0 : 0,16°, 5 : 0,08°) par moyenne des points de 0,04° de [base] (G1E, le disque jusqu'à 81° ;
    G1 par défaut). Les zones sont calées : le point k (du nord) du niveau grossier tombe sur le point f x k + décalage de la
    base (G1 : -375, G1E : -225), de même en longitude. Hors de la base : sans donnée."""
    base = base or G1
    grid = level_grid(identifier)
    factor = int(round(grid.step / base.step))
    off_r = int(round((base.lat_n - grid.lat_n) / base.step))
    off_c = int(round((grid.lon_o - base.lon_o) / base.step))
    return average_down(values1, factor, off_r, off_c, grid.nlat, grid.nlon)


def level0_from_level1(values1):
    return coarse_from_level1(values1, 0)


# ---------------------------------------------------------------------------------------------------------------------
# Soleil, recette (6.2)

def sun_elevation(when, lats, lons):
    """Hauteur du soleil en degrés (formules de la NOAA) sur la grille lats (colonne) x lons (ligne)."""
    day = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60 + when.second / 3600
    g = 2 * math.pi / 365 * (day - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g)
                    - 0.040849 * math.sin(2 * g))
    lats = np.radians(np.asarray(lats, dtype=float))[:, None]
    hour_angle = np.radians((hour * 60 + eqt + 4 * np.asarray(lons, dtype=float))[None, :] / 4 - 180)
    cz = np.sin(lats) * math.sin(decl) + np.cos(lats) * math.cos(decl) * np.cos(hour_angle)
    return np.degrees(np.arcsin(np.clip(cz, -1, 1)))


def smooth(x, a, b):
    t = np.clip((np.asarray(x, dtype=float) - a) / (b - a), 0, 1)
    return t * t * (3 - 2 * t)


def opacity_visible(vis, fond):
    """ov (6.2, point 3) ; NaN là où le visible ou son fond manquent."""
    vis = np.asarray(vis, dtype=float)
    fond = np.asarray(fond, dtype=float)
    with np.errstate(invalid="ignore"):
        ov = np.clip((vis - fond - (6 + 0.1 * fond)) / np.maximum(185 - fond, 50), 0, 1) ** 0.85
    return np.where(np.isfinite(vis) & np.isfinite(fond), ov, np.nan)


def opacity_infrared(temperature, fond_temperature):
    """oi (6.2, point 4) : montée en S de 6 à 36 °C sous le fond."""
    return np.where(np.isfinite(temperature) & np.isfinite(fond_temperature),
                    smooth(np.asarray(fond_temperature) - np.asarray(temperature), 6, 36), np.nan)


def combine(ov, oi, elevation):
    """Opacité (6.2, point 5) : de jour le plus fort des deux, la nuit (ou sans visible) l'infrarouge seul."""
    day = smooth(elevation, 3, 15)
    with_vis = np.maximum(np.nan_to_num(ov) * day, oi * (1 - 0.15 * day))
    return np.where(np.isfinite(ov), with_vis, oi)


# ---------------------------------------------------------------------------------------------------------------------
# Fond de ciel clair (écart au contrat, voir README "Satellite" et le rapport A7)
#
# Le fond du contrat (deuxième plus sombre des 14 jours au même créneau de 10 minutes) demande de garder 14 x 144 images
# à la maille de calcul : environ 140 Go. Il est remplacé par un fond par heure de la journée (24 nœuds, lus en interpolant
# entre les deux nœuds qui encadrent l'image), tenu à jour image après image par un suivi de quantile : vers le bas d'au plus
# DESCENTE gris quand l'image est plus sombre, vers le haut d'au plus MONTEE gris quand elle est plus claire. L'équilibre est
# le quantile MONTEE / (MONTEE + DESCENTE) = 1/9 des observations récentes, celui du deuxième plus sombre sur 14 (1/7 à 1/14).
# Le fond de l'infrarouge porte sur l'écart D = T - T2m (température de brillance moins température à 2 m d'ICON, famille
# air), suivi vers le haut (deuxième plus chaud : quantile 8/9) ; le fond du moment vaut T2m du moment + D. C'est la
# correction de la dérive voulue par le contrat : T_fond + (T2m aujourd'hui - T2m du jour du fond) = D + T2m aujourd'hui.
#
# Stockage : deux octets par point et par nœud (canal L : visible, canal A : D codé), 0 = inconnu.

KNOTS = 24
DESCENTE, MONTEE = 8, 1  # gris (visible) ; demi-degrés pour D
D_LOW, D_QUANTUM = -60.0, 0.5  # D codé : octet = 1 + arrondi((D - D_LOW) / D_QUANTUM), de -60 à +67 °C
VIS_SUN_MIN = 3.0  # le visible ne nourrit le fond qu'avec le soleil à plus de 3°


def knots_around(when):
    """Les deux nœuds qui encadrent l'heure, le poids du second, et le nœud le plus proche (celui que l'image nourrit)."""
    hours = when.hour + when.minute / 60
    k0 = int(math.floor(hours)) % KNOTS
    k1 = (k0 + 1) % KNOTS
    weight = hours - math.floor(hours)
    nearest = k1 if weight >= 0.5 else k0
    return k0, k1, weight, nearest


def decode_d(code):
    code = np.asarray(code, dtype=float)
    return np.where(code > 0, D_LOW + (code - 1) * D_QUANTUM, np.nan)


def encode_d(values):
    values = np.asarray(values, dtype=float)
    code = 1 + np.round((values - D_LOW) / D_QUANTUM)
    return np.where(np.isfinite(values), np.clip(code, 1, 255), 0).astype(np.uint8)


def median_codes(code):
    """Médiane 3 x 3 des codes d'un nœud (celle du prototype de C6 sur le fond : le bruit d'un point ne fait ni faux nuage ni
    trou). Un point inconnu (0) reste inconnu ; un point connu dont la médiane tomberait sur un voisin inconnu garde son code."""
    code = np.asarray(code)
    med = ndimage.median_filter(code, size=3, mode="nearest")
    return np.where(code == 0, 0, np.where(med == 0, code, med)).astype(np.uint8)


def fond_at(knot0, knot1, weight):
    """Fond du moment entre deux nœuds (tableaux (2, n, m) uint8 : visible, D codé), après la médiane 3 x 3 de chaque nœud.
    Rend (visible, D) en flottants, NaN si inconnu ; un nœud inconnu laisse la place à l'autre."""
    out = []
    for channel, decoder in ((0, lambda c: np.where(c > 0, c.astype(float), np.nan)), (1, decode_d)):
        a, b = decoder(median_codes(knot0[channel])), decoder(median_codes(knot1[channel]))
        mix = a * (1 - weight) + b * weight
        out.append(np.where(np.isfinite(a) & np.isfinite(b), mix, np.where(np.isfinite(a), a, b)))
    return out[0], out[1]


def track(current, observed, down, up, low_quantile=True, start=None):
    """Un pas du suivi de quantile (codes uint8, 0 = inconnu) : il descend (quantile bas) d'au plus [down] vers une
    observation plus basse et monte d'au plus [up] vers une plus haute (l'inverse pour un quantile haut). Un code inconnu part
    de [start] (puis fait le même pas) ; sans [start], il prend l'observation telle quelle. [observed] : flottant, NaN = pas
    d'observation."""
    cur = current.astype(float)
    if start is not None:
        cur = np.where(cur == 0, start, cur)
    obs = np.asarray(observed, dtype=float)
    seen = np.isfinite(obs)
    obs_c = np.clip(np.round(np.nan_to_num(obs)), 1, 255)
    lower = obs_c < cur
    step_down, step_up = (down, up) if low_quantile else (up, down)
    new = np.where(lower, cur - np.minimum(cur - obs_c, step_down), cur + np.minimum(obs_c - cur, step_up))
    new = np.where(cur == 0, obs_c, new)
    return np.where(seen, new, current.astype(float)).astype(np.uint8)


D_ZERO = 1 + round(-D_LOW / D_QUANTUM)  # code de D = 0
CLAIR_ECART = 3.0  # °C : un point est "clair" pour l'infrarouge s'il est à moins de 3 °C sous son fond (l'opacité monte dès 6)


def update_knot(knot, vis, elevation, temperature, t2m):
    """Nourrit un nœud (2, n, m) uint8 avec une image. Départ (point encore inconnu) : D part de 0, comme dans compose (le
    fond de l'infrarouge vaut alors T2m), et le visible ne prend une première valeur que là où l'infrarouge dit "clair"
    (moins de CLAIR_ECART sous son fond) : sans cela, un nuage présent à la première image serait appris comme du sol. Ensuite,
    le visible suit son quantile bas où le soleil passe VIS_SUN_MIN, et D = T - T2m son quantile haut."""
    out = knot.copy()
    d = None
    if t2m is not None:
        d = np.asarray(temperature, dtype=float) - np.asarray(t2m, dtype=float)
        code = np.where(np.isfinite(d), 1 + (np.clip(d, D_LOW, D_LOW + 254 * D_QUANTUM) - D_LOW) / D_QUANTUM, np.nan)
        out[1] = track(knot[1], code, DESCENTE, MONTEE, low_quantile=False, start=D_ZERO)
    if vis is not None:
        vis = np.asarray(vis, dtype=float)
        vis_obs = np.where(np.isfinite(vis) & (vis > 0) & (elevation > VIS_SUN_MIN), vis, np.nan)
        known_d = decode_d(knot[1])
        fond_d = np.where(np.isfinite(known_d), known_d, 0.0)
        clear = np.isfinite(d) & (fond_d - d < CLAIR_ECART) if d is not None else np.zeros(vis.shape, bool)
        vis_obs = np.where((knot[0] == 0) & ~clear, np.nan, vis_obs)
        out[0] = track(knot[0], vis_obs, DESCENTE, MONTEE, low_quantile=True)
    return out


def compose(vis, gray, elevation, fond_vis, fond_d, t2m):
    """La recette (6.2) sur une grille : rend (opacité, gris de l'infrarouge) en flottants. Sans fond du visible, l'opacité
    vient de l'infrarouge seul ; sans fond de l'infrarouge (D inconnu), le fond vaut T2m (D = 0) ; sans T2m, pas
    d'opacité par l'infrarouge (NaN), et sans visible non plus : sans donnée."""
    temperature = celsius(gray)
    if t2m is None:
        fond_t = np.full(temperature.shape, np.nan)
    else:
        fond_t = np.asarray(t2m, dtype=float) + np.where(np.isfinite(fond_d), fond_d, 0.0)
    oi = opacity_infrared(temperature, fond_t)
    ov = opacity_visible(vis, fond_vis) if vis is not None else np.full(temperature.shape, np.nan)
    op = combine(ov, np.nan_to_num(oi), elevation)
    op = np.where(np.isfinite(oi) | np.isfinite(ov), op, np.nan)
    gray = np.where(np.isfinite(temperature), gray, np.nan)
    return op, gray


# ---------------------------------------------------------------------------------------------------------------------
# Gardes (6.4)

STRIPE_GRAYS = 10.0


def striped_rows(image, span=3, min_valid=0.5, sens=1):
    """Rangées entières qui s'écartent de leurs voisines de plus de STRIPE_GRAYS gris dans le sens qui ferait des nuages :
    plus claires pour le visible (sens = 1), plus froides pour l'infrarouge, c'est-à-dire un gris plus bas (sens = -1). La
    moyenne de chaque rangée (points valides, au moins [min_valid] de la rangée) est comparée à la moyenne des rangées
    voisines à [span] de part et d'autre (elle exclue). Rend les indices des rangées suspectes."""
    image = np.asarray(image, dtype=float)
    valid = np.isfinite(image) & (image > 0)
    counts = valid.sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        means = np.where(counts >= min_valid * image.shape[1], np.where(valid, image, 0).sum(axis=1) / np.maximum(counts, 1), np.nan)
    found = []
    for i in range(len(means)):
        if not np.isfinite(means[i]):
            continue
        around = [means[j] for j in range(max(0, i - span), min(len(means), i + span + 1)) if j != i and np.isfinite(means[j])]
        if len(around) >= 2 and sens * (means[i] - np.mean(around)) > STRIPE_GRAYS:
            found.append(i)
    return found


def erode_edge(values):
    """Retire d'une grille lue le premier point valide au bord d'une zone sans donnée (le bord du disque) : la bilinéaire du
    serveur y mêle un point sans donnée (0) et des valeurs, ce qui fait un anneau trop froid, donc de faux nuages. Les bords
    de la grille elle-même ne sont pas touchés."""
    if values is None:
        return None
    valid = np.isfinite(values)
    kept = ndimage.binary_erosion(valid, structure=np.ones((3, 3), bool), border_value=1)
    out = np.array(values, dtype=np.float32, copy=True)
    out[valid & ~kept] = np.nan
    return out


# Légende attendue de l'infrarouge (6.4).
LEGEND_EXPECTED = [("0", "#000000", "0.0"), ("1", "#FEFEFE", None), ("255", "#010101", None)]


def legend_ok(legend):
    """Vrai si la légende JSON de ir105_hrfi est la rampe attendue : 0 transparent, 1 #FEFEFE, 255 #010101."""
    try:
        raster = legend["Legend"][0]["rules"][0]["symbolizers"][0]["Raster"]["colormap"]
        entries = raster["entries"]
        if raster.get("type") != "ramp" or len(entries) != 3:
            return False
        for entry, (quantity, color, opacity) in zip(entries, LEGEND_EXPECTED):
            if str(entry.get("quantity")) != quantity or str(entry.get("color", "")).upper() != color:
                return False
            if opacity is not None and float(entry.get("opacity", 1)) != float(opacity):
                return False
        return True
    except (KeyError, IndexError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------------------------------------------------
# Température à 2 m (famille air de l'atelier, README "Lire une tuile" et familles/air.py)

def decode_air_temperature(rgb):
    """°C depuis une tuile a/ : rouge et vert, dixièmes de degré depuis -90 °C."""
    rgb = np.asarray(rgb, dtype=np.int64)
    return -90.0 + (rgb[..., 0] * 256 + rgb[..., 1]) * 0.1


def field_on(grid_values, lat_n, lon_o, step, lats, lons):
    """Un champ global nord en haut (ligne 0 à lat_n, colonne 0 à lon_o, pas [step]) rapporté aux points lats x lons en
    bilinéaire."""
    rows = (lat_n - np.asarray(lats, dtype=float)) / step
    cols = (np.asarray(lons, dtype=float) - lon_o) / step
    rr, cc = np.meshgrid(rows, cols, indexing="ij")
    return bilinear(grid_values, rr, cc)
