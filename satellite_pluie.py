"""Pluie instantanée H40B du H SAF pour le satellite composé, lue au Data Store d'EUMETSAT avec le compte de l'utilisateur.

Pourquoi pas EUMETView : H40B y paraît vers 39 min 30 s après l'heure nominale, 15 à 20 minutes après l'infrarouge (relevé de
la relecture, 2 décembre 2026) ; au moment du passage, son WCS répond 404 ("does not intersect the declared range") ou 500.
Au Data Store (collection EO:EUM:DAT:1086), le fichier paraît 17 min 40 s à 18 min 30 s après l'heure nominale (rapport C6),
avant l'infrarouge d'EUMETView. Choix de l'utilisateur du 2 décembre 2026 : la pluie vient du Data Store.

Licence : produit du H SAF, "Core" dans la politique des données d'EUMETSAT (tous les produits des SAF ; rapport C6, section
2) ; l'attribut "license" du fichier demande la mention "Copyright EUMETSAT" sous chaque produit affiché.

Le fichier (manuel du produit, PUM-40B du 17 mars 2025, section 4.4) : netCDF 4, CF-1.7, nommé
"W_IT-HSAF-ROME,SATELLITE,h40B_C_LIIB_AAAAMMJJhhmm_PINFCI.nc", environ 3,5 Mo, sur la grille native de l'imageur FCI
(5 568 x 5 568 points, 2 km au nadir), projection géostationnaire ("geostationary_projection" : hauteur 35 785 831 m, demi-axes
6 378 169 et 6 356 584 m, longitude 0, balayage autour de l'axe y). Variables : nx et ny (coordonnées de projection en mètres
selon le manuel ; **en radians dans le vrai fichier**, angles de balayage, convertis par axes_in_metres),
rr (short, pluie en dixièmes de mm/h : scale_factor 0,1, missing_value -990), qind (qualité, %). Pas de latitude ni de
longitude : on calcule pour chaque point voulu sa position dans la grille (projection géostationnaire de PROJ, sens direct),
puis la pluie en bilinéaire. Structure vue sur un vrai fichier (diagnostic du 3 décembre 2026, image de 9 h 10, 3 314 782
octets) : celle du manuel, sauf l'unité de nx et ny ; ny va du nord au sud (ligne 0 au nord). L'orientation des axes est
prise dans nx et ny eux-mêmes, et le lecteur s'arrête si la grille n'est pas régulière.

La connexion (version 2, identifiant et mot de passe du compte) est dans satellite_eumetsat.py. Une pluie illisible n'arrête
jamais une image : elle part sans pluie (absente de rain_times, "pluie inconnue").
"""
import io
import math

import numpy as np

import satellite_calcul as calc

COLLECTION = "EO:EUM:DAT:1086"
VARIABLE = "rr"
GARDE_RAYON = 60.0  # degrés autour du point sous le satellite : pas de -99 ni de trou attendu en deçà (relevé du 2 décembre)
GARDE_PART = 0.90  # part de valeurs finies au moins dans ce rayon, sinon la pluie est illisible


class PluieIllisible(Exception):
    pass


RADIANS_MAX = 1.0  # étendue de nx et ny en deçà de laquelle ce sont des angles de balayage (le disque : 0,156 rad)
METRES_MIN = 1.0e5  # au-delà, des mètres (le disque : 5 568 km) ; entre les deux (kilomètres, numéros de pixel), inconnue


def axes_in_metres(nx, ny, h):
    """(nx, ny en mètres, unité lue). Le vrai fichier H40B (diagnostic du 3 décembre 2026, run 47079351997) donne nx et ny en
    angles de balayage, en radians (de -0,15558527 à 0,15558527, pas de 5,5894256e-05), malgré l'attribut units = "m" et le
    manuel (PUM-40B) : un angle fois la hauteur du satellite [h] est exactement la coordonnée geos de PROJ (x = h x angle).
    L'unité se lit à l'étendue des valeurs, pour qu'un fichier conforme au manuel (mètres) marche aussi."""
    extent = float(max(np.nanmax(np.abs(nx)), np.nanmax(np.abs(ny))))
    if extent < RADIANS_MAX:
        return nx * h, ny * h, "radians"
    if extent > METRES_MIN:
        return nx, ny, "mètres"
    raise PluieIllisible(f"H40B : unité de nx et ny inconnue (étendue {extent:g}, ni radians ni mètres)")


def geos_forward(lats, lons, h, a, b, lon0=0.0, sweep="y"):
    """Position (x, y) en mètres dans la projection géostationnaire (formules de PROJ, geos, ellipsoïde) des points lats x
    lons (grille), NaN pour un point que le satellite ne voit pas."""
    es = 1 - (b * b) / (a * a)
    radius_p2 = 1 - es
    radius_p = math.sqrt(radius_p2)
    radius_p_inv2 = 1 / radius_p2
    radius_g_1 = h / a
    radius_g = 1 + radius_g_1
    lat = np.radians(np.asarray(lats, dtype=float))[:, None]
    lam = np.radians(np.asarray(lons, dtype=float) - lon0)[None, :]
    phi = np.arctan(radius_p2 * np.tan(lat))
    r = radius_p / np.hypot(radius_p * np.cos(phi), np.sin(phi))
    vx = r * np.cos(lam) * np.cos(phi)
    vy = r * np.sin(lam) * np.cos(phi)
    vz = np.broadcast_to(r * np.sin(phi), vx.shape)
    visible = (radius_g - vx) * vx - vy * vy - vz * vz * radius_p_inv2 >= 0
    tmp = radius_g - vx
    if sweep == "x":
        x = radius_g_1 * np.arctan(vy / np.hypot(vz, tmp))
        y = radius_g_1 * np.arctan(vz / tmp)
    else:
        x = radius_g_1 * np.arctan(vy / tmp)
        y = radius_g_1 * np.arctan(vz / np.hypot(vy, tmp))
    return np.where(visible, x * a, np.nan), np.where(visible, y * a, np.nan)


def _attr(obj, name, default=None):
    value = obj.attrs.get(name, default)
    if isinstance(value, bytes):
        value = value.decode()
    if isinstance(value, np.ndarray) and value.size == 1:
        value = value.item()
    return value


class Pluie:
    """Une pluie H40B décodée : rr en mm/h (NaN sans donnée), coordonnées nx, ny en mètres, projection."""

    unit = "mètres"  # unité de nx et ny dans le fichier (axes_in_metres)

    def __init__(self, rain, nx, ny, h, a, b, lon0, sweep):
        self.rain, self.nx, self.ny = rain, nx, ny
        self.h, self.a, self.b, self.lon0, self.sweep = h, a, b, lon0, sweep
        for axis, name in ((nx, "nx"), (ny, "ny")):
            steps = np.diff(axis.astype(float))
            if len(steps) < 2 or not np.allclose(steps, steps[0], rtol=1e-3):
                raise PluieIllisible(f"H40B : grille {name} irrégulière")
        self._prepared = calc.prepare_bilinear(rain)  # une fois par fichier, pas à chaque bloc de lignes

    def positions(self, lats, lons):
        """(lignes, colonnes) fractionnaires des points lats x lons dans la grille du fichier ; NaN hors du disque vu."""
        x, y = geos_forward(lats, lons, self.h, self.a, self.b, self.lon0, self.sweep)
        return (y - self.ny[0]) / (self.ny[1] - self.ny[0]), (x - self.nx[0]) / (self.nx[1] - self.nx[0])

    def on(self, lats, lons):
        """La pluie aux points lats x lons, en bilinéaire entre les points du fichier (6.2, point 6) ; NaN hors du disque
        vu, hors de la grille, ou au bord d'un trou."""
        rows, cols = self.positions(lats, lons)
        return calc.bilinear(None, np.nan_to_num(rows, nan=-10.0), np.nan_to_num(cols, nan=-10.0), prepared=self._prepared)

    def finite_share(self, radius=GARDE_RAYON, step=1.0):
        """Part des points finis (pluie ou pas de pluie, mais une valeur) à moins de [radius] degrés (grand cercle) du point
        sous le satellite, sur une grille de [step] degrés, au point du fichier le plus proche."""
        lats = np.arange(-radius, radius + step / 2, step)
        lons = np.arange(self.lon0 - radius, self.lon0 + radius + step / 2, step)
        lat_r, lon_r = np.meshgrid(np.radians(lats), np.radians(lons - self.lon0), indexing="ij")
        inside = np.degrees(np.arccos(np.clip(np.cos(lat_r) * np.cos(lon_r), -1, 1))) < radius
        rows, cols = self.positions(lats, lons)
        ok = inside & np.isfinite(rows) & np.isfinite(cols)
        r = np.rint(rows[ok]).astype(int)
        c = np.rint(cols[ok]).astype(int)
        within = (r >= 0) & (r < self.rain.shape[0]) & (c >= 0) & (c < self.rain.shape[1])
        values = np.full(r.shape, np.nan)
        values[within] = self.rain[r[within], c[within]]
        return float(np.isfinite(values).sum()) / max(int(inside.sum()), 1)


def decode(data, check=True):
    """Un fichier H40B (octets du netCDF 4) -> Pluie. Lève PluieIllisible, aussi quand moins de GARDE_PART des points à
    moins de GARDE_RAYON du point sous le satellite ont une valeur ([check] faux : pas cette garde, pour les petits fichiers
    d'essai)."""
    import h5py

    try:
        with h5py.File(io.BytesIO(data), "r") as nc:
            if VARIABLE not in nc:
                raise PluieIllisible(f"H40B : pas de variable {VARIABLE}")
            var = nc[VARIABLE]
            raw = var[()].astype(np.float32)
            scale = float(_attr(var, "scale_factor", 1.0))
            offset = float(_attr(var, "add_offset", 0.0))
            missing = [_attr(var, k) for k in ("missing_value", "_FillValue") if _attr(var, k) is not None]
            bad = np.zeros(raw.shape, bool)
            for value in missing:
                bad |= raw == float(value)
            rain = raw * scale + offset
            rain[bad | (rain < 0)] = np.nan
            nx = nc["nx"][()].astype(float)
            ny = nc["ny"][()].astype(float)
            proj = nc[_attr(var, "grid_mapping", "geostationary_projection")]
            h = float(_attr(proj, "perspective_point_height"))
            nx, ny, unit = axes_in_metres(nx, ny, h)
            a = float(_attr(proj, "semi_major_axis"))
            b = float(_attr(proj, "semi_minor_axis"))
            lon0 = float(_attr(proj, "longitude_of_projection_origin", 0.0))
            sweep = str(_attr(proj, "sweep_angle_axis", "y"))
    except PluieIllisible:
        raise
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise PluieIllisible(f"H40B illisible ({type(error).__name__} : {error})") from error
    if rain.shape != (len(ny), len(nx)):
        raise PluieIllisible(f"H40B : rr de {rain.shape}, coordonnées de {len(ny)} x {len(nx)}")
    out = Pluie(rain, nx, ny, h, a, b, lon0, sweep)
    out.unit = unit
    if check:
        share = out.finite_share()
        if share < GARDE_PART:
            raise PluieIllisible(f"H40B : {share:.0%} de valeurs à moins de {GARDE_RAYON:.0f}° du point sous le satellite "
                                 f"(au moins {GARDE_PART:.0%} attendues)")
    return out


CENTILES = (0, 1, 5, 25, 50, 75, 95, 99, 100)
POINTS_DIAGNOSTIC = (("point sous le satellite", 0.0, 0.0), ("45° N 0°", 45.0, 0.0), ("0° 45° E", 0.0, 45.0),
                     ("Tunis", 36.8, 10.2), ("45° S 30° O", -45.0, -30.0))


def _shown(value, width=100):
    """Une valeur d'attribut lisible, bornée à [width] caractères (la licence est longue)."""
    if isinstance(value, (bytes, np.bytes_)):
        value = value.decode(errors="replace")
    if isinstance(value, np.ndarray):
        if value.size == 1:
            value = value.item()
        else:
            value = value.tolist() if value.size <= 8 else f"tableau {value.dtype} {value.shape}"
    if type(value).__name__ in ("Reference", "RegionReference"):
        value = "référence HDF5"
    text = repr(value)
    return text if len(text) <= width else text[:width - 3] + "..."


def _axis(dim):
    """Le nom de l'échelle de dimension attachée à un axe (nx, ny), sinon son étiquette, sinon "?"."""
    try:
        return dim[0].name.lstrip("/") if len(dim) else (dim.label or "?")
    except Exception:  # noqa: BLE001
        return "?"


def _summary(values):
    """Nombre, minimum, maximum et centiles bruts d'un tableau (sans les NaN)."""
    finite = values[np.isfinite(values)] if values.dtype.kind == "f" else values.ravel()
    if finite.size == 0:
        return "aucune valeur finie"
    cents = np.percentile(finite, CENTILES)
    return (f"{finite.size} valeurs, min {finite.min():g}, max {finite.max():g}, centiles "
            + " ".join(f"p{c}={v:g}" for c, v in zip(CENTILES, cents)))


def describe(data, log=print):
    """Le diagnostic du fichier H40B (entrée diagnostic de satellite.yml) : sa structure seule, au journal. Dimensions,
    variables (type, forme, blocs, compression, attributs), attributs globaux, bornes et pas de nx et ny, et pour rr et qind
    le compte des valeurs manquantes, le minimum, le maximum et des centiles bruts ; puis ce qu'en tire decode() : position
    de quelques points dans la grille, pluie lue, part de valeurs dans la garde. Rien du Data Store (ni réponse, ni
    identifiant, ni jeton) : seulement le contenu du fichier du H SAF. Jamais d'exception : une erreur ne journalise que son
    type."""
    import h5py

    log(f"  diagnostic H40B : fichier de {len(data)} octets, signature {data[:8]!r}")
    try:
        with h5py.File(io.BytesIO(data), "r") as nc:
            for key in sorted(nc.attrs):
                log(f"    global {key} = {_shown(nc.attrs[key])}")
            for name in sorted(nc):
                obj = nc[name]
                if not isinstance(obj, h5py.Dataset):
                    log(f"    groupe {name} : {sorted(obj)[:20]}")
                    continue
                log(f"    variable {name} : {obj.dtype} {obj.shape}, blocs {obj.chunks}, compression {obj.compression}, "
                    f"échelle de dimension {'oui' if obj.is_scale else 'non'}, axes {[_axis(d) for d in obj.dims]}")
                for key in sorted(obj.attrs):
                    if key in ("DIMENSION_LIST", "REFERENCE_LIST", "_Netcdf4Dimid", "_Netcdf4Coordinates"):
                        log(f"      {key} : (attribut interne du netCDF)")
                        continue
                    log(f"      {key} = {_shown(obj.attrs[key])}")
            for name in ("nx", "ny"):
                if name not in nc:
                    log(f"    {name} absente")
                    continue
                axis = nc[name][()].astype(float)
                steps = np.diff(axis) if axis.size > 1 else np.array([np.nan])
                log(f"    {name} : premier {axis[0]:.8g}, dernier {axis[-1]:.8g}, min {np.nanmin(axis):.8g}, max {np.nanmax(axis):.8g}, "
                    f"pas premier {steps[0]:.8g}, pas min {np.nanmin(steps):.8g}, pas max {np.nanmax(steps):.8g}, "
                    f"NaN {int(np.isnan(axis).sum())}")
            for name in (VARIABLE, "qind"):
                if name not in nc:
                    log(f"    {name} absente")
                    continue
                var = nc[name]
                raw = var[()]
                missing = [_attr(var, k) for k in ("missing_value", "_FillValue") if _attr(var, k) is not None]
                counts = ", ".join(f"{float(v):g} : {int((raw == v).sum())}" for v in missing) or "aucune déclarée"
                valid = raw.astype(np.float64)
                for value in missing:
                    valid = np.where(raw == value, np.nan, valid)
                log(f"    {name} brut : {raw.size} points ; manquantes ({counts}) ; négatives {int((raw < 0).sum())} ; "
                    f"nulles {int((raw == 0).sum())} ; positives {int((raw > 0).sum())}")
                log(f"    {name} brut, tout : {_summary(raw.astype(np.float64))}")
                log(f"    {name} brut, sans les manquantes : {_summary(valid)}")
    except Exception as error:  # noqa: BLE001 (le type seulement)
        log(f"  diagnostic H40B : structure illisible ({type(error).__name__})")
        return
    try:
        rain = decode(data, check=False)
    except Exception as error:  # noqa: BLE001
        log(f"  diagnostic H40B : decode() en échec ({type(error).__name__} : {str(error)[:120]})")
        return
    log(f"    nx et ny lus en {rain.unit} (étendue convertie : {rain.nx.min():.0f} à {rain.nx.max():.0f} m)")
    for label, lat, lon in POINTS_DIAGNOSTIC:
        rows, cols = rain.positions(np.array([lat]), np.array([lon]))
        value = rain.on(np.array([lat]), np.array([lon]))[0, 0]
        log(f"    {label} ({lat:g}, {lon:g}) : ligne {rows[0, 0]:.1f}, colonne {cols[0, 0]:.1f} sur {rain.rain.shape}, "
            f"pluie {value:.2f} mm/h")
    log(f"    part de valeurs à moins de {GARDE_RAYON:.0f}° : {rain.finite_share():.1%} (garde {GARDE_PART:.0%})")


def file_name(moment):
    return f"W_IT-HSAF-ROME,SATELLITE,h40B_C_LIIB_{moment:%Y%m%d%H%M}_PINFCI.nc"
