"""Contrôle de la pluie H40B publiée, à lancer à la main après le premier passage réel. Sans compte EUMETSAT : le mot de passe
n'est jamais sur l'ordinateur.

Compare, pour une même heure, le canal bleu des tuiles publiées sur Cloudflare (`mawsim-satellite`, lisibles par tous : la
pluie décodée du fichier du Data Store par l'atelier) à la même pluie servie par le WCS public d'EUMETView (couverture
mtg_fd__h40b, déjà rapportée en latitude et longitude par le serveur, en ligne environ 40 minutes après l'heure nominale).
Les deux viennent du même produit : un décodage juste donne presque les mêmes valeurs. Une grille retournée se voit tout de
suite : la pluie des tuiles en (lat, lon) colle alors à celle du WCS en (-lat, lon) (nord-sud) ou en (lat, -lon) (est-ouest),
la projection géostationnaire étant symétrique autour du point sous le satellite (0°, 0°).

    python satellite_comparer_pluie.py --base https://mawsim-satellite.<sous-domaine>.workers.dev/ [--heure 2026-12-03T12:00]
        [--niveau 2] [--boite 37,0,52,25] [--pas 0.1]

--base : l'adresse du Worker principal (ou la variable SATELLITE_BASE) ; jamais écrite dans le dépôt. Sans --heure, la
dernière image du manifeste qui a sa pluie (rain_times), qui est au niveau choisi et qui a plus de 40 minutes. Il faut le
paquet tifffile (pip install tifffile) pour lire le GeoTIFF du WCS. N'écrit que des statistiques à l'écran. Sortie 0 si la
pluie est conforme, 1 sinon.
"""
import argparse
import datetime as dt
import io
import json
import math
import os
import sys
import urllib.parse

import numpy as np
from PIL import Image

import satellite_calcul as calc
import satellite_lecture as lecture

SEUIL_PLUIE = 0.1  # mm/h : pluie ou pas
CORRELATION_MIN = 0.85
ACCORD_MIN = 0.90  # part des points où les deux disent la même chose (pluie ou pas)
DELAI_WCS = dt.timedelta(minutes=40)  # H40B au WCS d'EUMETView : en ligne vers H + 39 min 30 s
BOITE = (37.0, 0.0, 52.0, 25.0)  # sud, ouest, nord, est : l'Europe du niveau 2, à moins de 60° du point sous le satellite


def read_bytes(url, timeout=60):
    with lecture._open(url, timeout=timeout) as response:
        return response.read()


def read_wcs(south, west, north, east, moment, opener=lecture._open):
    """La pluie H40B du WCS d'EUMETView sur une boîte : (valeurs nord en haut, latitudes des centres, longitudes des
    centres). -99 et moins : NaN (pas de donnée) ; autres négatifs : 0."""
    try:
        import tifffile
    except ImportError as error:
        raise SystemExit("il faut le paquet tifffile (pip install tifffile) pour lire le GeoTIFF du WCS") from error
    query = [("service", "WCS"), ("version", "2.0.1"), ("request", "GetCoverage"), ("coverageId", "mtg_fd__h40b"),
             ("format", "image/tiff"), ("subset", f"Lat({south},{north})"), ("subset", f"Long({west},{east})"),
             ("subset", f'time("{lecture.stamp(moment)}")'), ("geotiff:compression", "Deflate")]
    url = lecture.OWS + "?" + urllib.parse.urlencode(query)

    def action():
        with opener(url) as response:
            data = response.read()
        if not data.startswith((b"II", b"MM")):
            raise lecture.ImageAbsente(f"H40B {moment:%Y-%m-%dT%H:%M} : pas encore au WCS d'EUMETView")
        with tifffile.TiffFile(io.BytesIO(data)) as tiff:
            page = tiff.pages[0]
            values = page.asarray()
            values = (values[..., 0] if values.ndim == 3 else values).astype(float)
            transform = page.geotiff_tags["ModelTransformation"]
        return values, transform

    values, transform = lecture._with_retries(action)
    step_lon, west_edge, step_lat, north_edge = transform[0][0], transform[0][3], abs(transform[1][1]), transform[1][3]
    missing = values <= -98
    values[values < 0] = 0
    values[missing] = np.nan
    lats = north_edge - (np.arange(values.shape[0]) + 0.5) * step_lat
    lons = west_edge + (np.arange(values.shape[1]) + 0.5) * step_lon
    return values, lats, lons


def sample(values, lats, lons, at_lats, at_lons):
    """Les valeurs d'une grille régulière (centres lats x lons, nord en haut) aux points at_lats x at_lons, en bilinéaire."""
    rows = (lats[0] - np.asarray(at_lats, dtype=float)) / (lats[0] - lats[1])
    cols = (np.asarray(at_lons, dtype=float) - lons[0]) / (lons[1] - lons[0])
    rr, cc = np.meshgrid(rows, cols, indexing="ij")
    return calc.bilinear(values, rr, cc)


def rain_table(max_mm):
    """La pluie relue de chaque octet du bleu, comme l'app (SatelliteValues.RAIN_BY_CODE, 6 décembre 2026) : (B / 255)² x max,
    ramenée au dixième de mm/h quand les pluies que l'atelier code par cet octet en contiennent un. H40B donne la pluie au
    dixième ; relu sans cela, 0,1 mm/h (octet 10) vaut 0,092, sous SEUIL_PLUIE, et la part de pluie des tuiles tombait à
    la moitié de celle du WCS."""
    table = np.empty(256)
    for code in range(256):
        plain = (code / 255.0) ** 2 * max_mm
        low = 0.0 if code == 0 else ((code - 0.5) / 255.0) ** 2 * max_mm
        high = ((code + 0.5) / 255.0) ** 2 * max_mm
        first, last = math.ceil(low * 10 - 1e-9), math.ceil(high * 10 - 1e-9) - 1
        table[code] = plain if first > last else min(max(math.floor(plain * 10 + 0.5), first), last) / 10
    return table


def published_rain(manifest, moment, level_id, box, read=read_bytes):
    """La pluie des tuiles publiées (mm/h, canal bleu) aux points du niveau dans la boîte : (valeurs, latitudes, longitudes)."""
    entry = next((lv for lv in manifest["levels"] if lv["id"] == level_id), None)
    if entry is None:
        raise SystemExit(f"niveau {level_id} absent du manifeste")
    stamp = moment.strftime("%Y-%m-%dT%H:%MZ")
    if stamp not in entry.get("times", manifest["times"]):
        raise SystemExit(f"{stamp} absente du niveau {level_id}")
    if stamp not in manifest.get("rain_times", []):
        raise SystemExit(f"{stamp} sans pluie (absente de rain_times) : rien à comparer")
    grid = calc.level_grid(level_id)
    lats_all, lons_all = grid.lats(), grid.lons()
    south, west, north, east = box
    rows = np.where((lats_all >= south) & (lats_all <= north))[0]
    cols = np.where((lons_all >= west) & (lons_all <= east))[0]
    if not len(rows) or not len(cols):
        raise SystemExit(f"la boîte {box} est hors de la zone du niveau {level_id}")
    out = np.full(grid.shape, np.nan)
    table = rain_table(manifest["rain"]["max"])
    side = calc.CELLS * entry["step"]
    for row, col in calc.tiles_of(level_id):
        tile_s, tile_w = -90 + row * side, -180 + col * side
        if tile_s > north or tile_s + side < south or tile_w > east or tile_w + side < west:
            continue
        path = manifest["path"].format(time=moment.strftime("%Y%m%d%H%M"), level=level_id, row=row, col=col)
        rgb = np.array(Image.open(io.BytesIO(read(entry["base"] + path))).convert("RGB"))
        ys, xs = calc.tile_slice(level_id, row, col)
        out[ys, xs] = table[rgb[..., 2]]
    return out[np.ix_(rows, cols)], lats_all[rows], lons_all[cols]


def stats(values, reference):
    both = np.isfinite(values) & np.isfinite(reference)
    a, b = values[both], reference[both]
    out = {"points": int(both.sum())}
    if out["points"] < 100:
        return {**out, "correlation": float("nan"), "ecart_moyen": float("nan"), "accord": float("nan")}
    corr = float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else float("nan")
    return {**out, "correlation": corr, "ecart_moyen": float(np.abs(a - b).mean()),
            "accord": float(((a >= SEUIL_PLUIE) == (b >= SEUIL_PLUIE)).mean()),
            "pluie_dans_les_tuiles": float((a >= SEUIL_PLUIE).mean()), "pluie_au_wcs": float((b >= SEUIL_PLUIE).mean())}


def compare(values, lats, lons, moment, read_reference=read_wcs):
    """Statistiques de la pluie des tuiles face au WCS aux mêmes points, et face au WCS aux points retournés autour du point
    sous le satellite (nord-sud : -lat ; est-ouest : -lon), pour voir une orientation fausse du décodage."""
    south, west, north, east = float(lats.min()), float(lons.min()), float(lats.max()), float(lons.max())
    margin = 0.1
    result = {}
    for name, flip_lat, flip_lon in (("tel_quel", 1, 1), ("nord_sud_retourne", -1, 1), ("est_ouest_retourne", 1, -1)):
        s, n = sorted((flip_lat * south, flip_lat * north))
        w, e = sorted((flip_lon * west, flip_lon * east))
        ref, ref_lats, ref_lons = read_reference(s - margin, w - margin, n + margin, e + margin, moment)
        result[name] = stats(values, sample(ref, ref_lats, ref_lons, flip_lat * lats, flip_lon * lons))
    return result


def verdict(result):
    """(conforme, raisons)."""
    main = result["tel_quel"]
    reasons = []
    if not main["points"] >= 100:
        reasons.append("trop peu de points communs")
    if not main["correlation"] >= CORRELATION_MIN:
        reasons.append(f"corrélation {main['correlation']:.2f} (au moins {CORRELATION_MIN} attendue)")
    if not main["accord"] >= ACCORD_MIN:
        reasons.append(f"accord pluie ou pas {main['accord']:.0%} (au moins {ACCORD_MIN:.0%} attendu)")
    for name in ("nord_sud_retourne", "est_ouest_retourne"):
        other = result[name]["correlation"]
        if np.isfinite(other) and (not np.isfinite(main["correlation"]) or other > main["correlation"]):
            reasons.append(f"la variante {name.replace('_', ' ')} colle mieux ({other:.2f})")
    return not reasons, reasons


def pick_time(manifest, level_id, now):
    entry = next((lv for lv in manifest["levels"] if lv["id"] == level_id), {})
    listed = set(entry.get("times", manifest["times"]))
    ready = [t for t in manifest.get("rain_times", []) if t in listed
             and dt.datetime.strptime(t, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc) <= now - DELAI_WCS]
    if not ready:
        raise SystemExit(f"aucune image du niveau {level_id} avec sa pluie et plus vieille de 40 minutes")
    return dt.datetime.strptime(max(ready), "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)


def run(base, moment, level_id, box, step, read=read_bytes, read_reference=read_wcs, log=print, now=None):
    base = base.rstrip("/") + "/"
    manifest = json.loads(read(base + "satellite.json"))
    moment = moment or pick_time(manifest, level_id, now or dt.datetime.now(dt.timezone.utc))
    values, lats, lons = published_rain(manifest, moment, level_id, box, read)
    if step:
        keep = max(1, int(round(step / calc.LEVELS[level_id]["step"])))
        values, lats, lons = values[::keep, ::keep], lats[::keep], lons[::keep]
    log(f"Image {moment:%Y-%m-%d %H:%M} UTC, niveau {level_id}, {values.size} points de {lats.min():.2f} à {lats.max():.2f}° N "
        f"et de {lons.min():.2f} à {lons.max():.2f}° E")
    result = compare(values, lats, lons, moment, read_reference)
    for name, numbers in result.items():
        log(f"  {name.replace('_', ' ')} : " + ", ".join(
            f"{key.replace('_', ' ')} {value:.3f}" if isinstance(value, float) else f"{key.replace('_', ' ')} {value}"
            for key, value in numbers.items()))
    ok, reasons = verdict(result)
    log("Conforme : la pluie publiée rend celle du WCS d'EUMETView." if ok else "Pas conforme : " + " ; ".join(reasons))
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pluie H40B : tuiles publiées face au WCS d'EUMETView (même heure).")
    parser.add_argument("--base", default=os.environ.get("SATELLITE_BASE"), help="adresse du Worker mawsim-satellite")
    parser.add_argument("--heure", help="heure nominale UTC, par exemple 2026-12-03T12:00 (par défaut : la dernière prête)")
    parser.add_argument("--niveau", type=int, default=2, help="niveau des tuiles (2 : 0,02° sur l'Europe ; 1 : 0,04°, 72 h)")
    parser.add_argument("--boite", default=",".join(str(v) for v in BOITE), help="sud,ouest,nord,est en degrés")
    parser.add_argument("--pas", type=float, default=0.1, help="pas des points comparés, en degrés (0 : tous)")
    args = parser.parse_args(argv)
    if not args.base:
        parser.error("--base (ou SATELLITE_BASE) : l'adresse du Worker mawsim-satellite")
    moment = dt.datetime.strptime(args.heure, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc) if args.heure else None
    box = tuple(float(v) for v in args.boite.split(","))
    return run(args.base, moment, args.niveau, box, args.pas)


if __name__ == "__main__":
    sys.exit(main())
