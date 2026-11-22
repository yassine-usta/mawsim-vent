"""Accès aux relevés SYNOP du monde sur le serveur de données ouvertes du service météo allemand (DWD).

    https://opendata.dwd.de/weather/weather_reports/synoptic/international/

Le dossier garde les dernières 24 heures, en fichiers écrits toutes les cinq minutes environ (un fichier de plus à
chaque fois, rien n'est jamais réécrit) :

  - `Z__C_EDZW_AAAAMMJJhhmmss_bda01,synop_bufr_999999_999999__MW_NNN.bin` : des messages BUFR (le monde, avec le nom et la
    position des stations), 250 fichiers par jour, de 0,5 à 1 Mo par heure ;
  - `gda01-synop-AAAAMMJJhhmm.txt` : des bulletins en clair (AAXX), 250 fichiers par jour, environ 0,25 Mo par heure. Ce
    sont les seuls à porter les relevés de la Tunisie, du Maroc, de l'Algérie, de la Libye et de quelques autres pays ;
  - `...latest...` : une copie du dernier fichier de chaque sorte, qu'on laisse de côté (elle répète un fichier daté).

L'heure d'un fichier est celle que le serveur écrit dans sa liste (`mtime`, en UTC) : l'instant où il est apparu, quelques
minutes après celui de son nom. C'est elle qui dit si un fichier est nouveau depuis le dernier passage.

Licence : Creative Commons BY 4.0, avec la mention "Source : Deutscher Wetterdienst" (voir `stations.py`, SOURCE).
Les téléchargements sont ménagés : un fichier à la fois, une pause entre deux, un nom d'agent honnête.
"""
import datetime as dt
import os
import re
import time
import urllib.parse
import urllib.request

URL = "https://opendata.dwd.de/weather/weather_reports/synoptic/international/"
AGENT = "mawsim-atelier/1.0 (releves SYNOP)"
PAUSE = 0.25  # secondes entre deux téléchargements
LIGNE = re.compile(r'<a href="([^"]+)">[^<]*</a>\s+(\d\d-\w{3}-\d{4} \d\d:\d\d:\d\d)\s+(\d+)')
BUFR = re.compile(r"^Z__C_EDZW_(\d{14})_bda01,synop_bufr_\d+_\d+__MW_(\d+)\.bin$")
CLAIR = re.compile(r"^gda01-synop-(\d{12})\.txt$")


class Fichier:
    """Un fichier de la liste du DWD : son nom, sa sorte ("bufr" ou "clair"), l'instant de son nom et celui de sa mise en ligne."""

    def __init__(self, name, kind, stamp, mtime, size):
        self.name, self.kind, self.stamp, self.mtime, self.size = name, kind, stamp, mtime, size

    def __repr__(self):
        return f"Fichier({self.name!r}, {self.kind}, mtime={self.mtime:%Y-%m-%dT%H:%M}Z, {self.size} o)"

    @property
    def url(self):
        return URL + urllib.parse.quote(self.name, safe="")


def lire_liste(html):
    """Les fichiers de la page d'index du dossier, par ordre de mise en ligne. Les lignes illisibles, les copies "latest" et les
    noms d'une autre forme sont laissés de côté."""
    found = []
    for href, date, size in LIGNE.findall(html):
        name = urllib.parse.unquote(href)
        if "latest" in name:
            continue
        for pattern, kind, form in ((BUFR, "bufr", "%Y%m%d%H%M%S"), (CLAIR, "clair", "%Y%m%d%H%M")):
            match = pattern.match(name)
            if match:
                try:
                    stamp = dt.datetime.strptime(match.group(1), form).replace(tzinfo=dt.timezone.utc)
                    mtime = dt.datetime.strptime(date, "%d-%b-%Y %H:%M:%S").replace(tzinfo=dt.timezone.utc)
                except ValueError:
                    break
                found.append(Fichier(name, kind, stamp, mtime, int(size)))
                break
    return sorted(found, key=lambda fichier: (fichier.mtime, fichier.name))


def nouveaux(fichiers, depuis):
    """Les fichiers mis en ligne après [depuis] (instant aware, ou None : tous)."""
    return [f for f in fichiers if depuis is None or f.mtime > depuis]


def _lire_octets(url, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def lire_page(lire=_lire_octets):
    return lire(URL).decode("utf-8", errors="replace")


def telecharger(fichier, cache=None, lire=_lire_octets, essais=3, pause=PAUSE):
    """Les octets d'un fichier, lus dans [cache] s'il y est (un fichier du DWD ne change jamais), sinon téléchargés
    (jusqu'à [essais] fois) puis gardés. Rend None si le serveur ne le donne pas."""
    chemin = os.path.join(cache, fichier.name.replace(",", "_")) if cache else None
    if chemin and os.path.isfile(chemin):
        with open(chemin, "rb") as source:
            return source.read()
    for essai in range(1, essais + 1):
        try:
            data = lire(fichier.url)
        except Exception as error:  # réseau coupé, 404 d'un fichier effacé entre-temps...
            if essai == essais or getattr(error, "code", None) == 404:
                return None
            time.sleep(2 * essai)
            continue
        if pause:
            time.sleep(pause)
        if chemin:
            os.makedirs(cache, exist_ok=True)
            with open(chemin, "wb") as out:
                out.write(data)
        return data
    return None
