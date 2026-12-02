"""Contrôle de la pluie H40B lue au Data Store, à lancer à la main au premier passage réel (relecture, point 7).

Compare, pour une même heure, la pluie décodée du fichier du Data Store (satellite_pluie, projection géostationnaire puis
bilinéaire) à la même pluie servie par le WCS d'EUMETView (couverture mtg_fd__h40b, déjà rapportée en latitude et longitude
par le serveur, en ligne environ 40 minutes après l'heure nominale). Les deux viennent du même produit : un décodage juste
donne presque les mêmes valeurs ; une grille retournée ou décalée se voit tout de suite (corrélation des variantes
retournées, écart moyen).

    python satellite_comparer_pluie.py --heure 2026-12-03T12:00 [--boite 20,-20,60,40] [--pas 0.05]

Demande les secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD dans l'environnement (jamais sur la ligne de commande) et le paquet
tifffile (pip install tifffile) pour lire le GeoTIFF du WCS. N'écrit que des statistiques à l'écran : aucune valeur du fichier
du Data Store n'est gardée ni republiée, aucune réponse du Data Store n'est affichée. Sortie 0 si la pluie est conforme, 1
sinon.
"""
import argparse
import datetime as dt
import io
import sys
import urllib.parse

import numpy as np

import satellite_eumetsat as eumetsat
import satellite_lecture as lecture
import satellite_pluie as pluie

SEUIL_PLUIE = 0.1  # mm/h : pluie ou pas
CORRELATION_MIN = 0.85
ACCORD_MIN = 0.90  # part des points où les deux disent la même chose (pluie ou pas)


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


def compare(rain, reference, lats, lons):
    """Statistiques de la pluie décodée [rain] (Pluie) face à [reference] (valeurs du WCS aux points lats x lons), et celles
    des variantes retournées du fichier (nord-sud, est-ouest) pour voir une orientation fausse."""
    def stats(values):
        both = np.isfinite(values) & np.isfinite(reference)
        a, b = values[both], reference[both]
        out = {"points": int(both.sum()), "part_commune": float(both.sum()) / max(int(np.isfinite(reference).sum()), 1)}
        if out["points"] < 100:
            return {**out, "correlation": float("nan"), "ecart_moyen": float("nan"), "accord": float("nan")}
        wet_a, wet_b = a >= SEUIL_PLUIE, b >= SEUIL_PLUIE
        corr = float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else float("nan")
        return {**out, "correlation": corr, "ecart_moyen": float(np.abs(a - b).mean()),
                "accord": float((wet_a == wet_b).mean()), "pluie_dans_fichier": float(wet_a.mean()),
                "pluie_au_wcs": float(wet_b.mean())}

    result = {"tel_quel": stats(rain.on(lats, lons))}
    for name, flipped in (("nord_sud_retourne", rain.rain[::-1]), ("est_ouest_retourne", rain.rain[:, ::-1])):
        variant = pluie.Pluie(np.ascontiguousarray(flipped), rain.nx, rain.ny, rain.h, rain.a, rain.b, rain.lon0, rain.sweep)
        result[name] = stats(variant.on(lats, lons))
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
        if np.isfinite(other) and np.isfinite(main["correlation"]) and other > main["correlation"]:
            reasons.append(f"la variante {name.replace('_', ' ')} colle mieux ({other:.2f})")
    return not reasons, reasons


def run(moment, box, step, connexion, read_reference=read_wcs, log=print):
    south, west, north, east = box
    if connexion is None:
        log("Secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD absents : rien à comparer.")
        return 1
    rain = eumetsat.read_rain(moment, connexion, log=log)
    if rain is None:
        log("Pluie du Data Store illisible ou absente (voir la ligne d'avant) : rien à comparer.")
        return 1
    log(f"Fichier du Data Store : grille {rain.rain.shape[1]} x {rain.rain.shape[0]}, "
        f"{rain.finite_share():.1%} de valeurs à moins de {pluie.GARDE_RAYON:.0f}° du point sous le satellite")
    reference, lats, lons = read_reference(south, west, north, east, moment)
    if step:
        keep_r = max(1, int(round(step / abs(lats[1] - lats[0])))) if len(lats) > 1 else 1
        keep_c = max(1, int(round(step / abs(lons[1] - lons[0])))) if len(lons) > 1 else 1
        reference, lats, lons = reference[::keep_r, ::keep_c], lats[::keep_r], lons[::keep_c]
    result = compare(rain, reference, lats, lons)
    for name, values in result.items():
        log(f"  {name.replace('_', ' ')} : " + ", ".join(
            f"{key.replace('_', ' ')} {value:.3f}" if isinstance(value, float) else f"{key.replace('_', ' ')} {value}"
            for key, value in values.items()))
    ok, reasons = verdict(result)
    log("Conforme : le décodage du Data Store rend la pluie du WCS d'EUMETView." if ok else
        "Pas conforme : " + " ; ".join(reasons))
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pluie H40B : Data Store décodé face au WCS d'EUMETView (même heure).")
    parser.add_argument("--heure", required=True, help="heure nominale UTC, par exemple 2026-12-03T12:00 (en ligne au WCS "
                        "environ 40 minutes après)")
    parser.add_argument("--boite", default="20,-20,60,40", help="sud,ouest,nord,est en degrés")
    parser.add_argument("--pas", type=float, default=0.05, help="pas des points comparés, en degrés (0 : tous)")
    args = parser.parse_args(argv)
    moment = dt.datetime.strptime(args.heure, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)
    box = tuple(float(v) for v in args.boite.split(","))
    return run(moment, box, args.pas, eumetsat.Connexion.from_env())


if __name__ == "__main__":
    sys.exit(main())
