"""Lecture partielle d'un fichier horaire d'ICON sur sa grille native, chez Open-Meteo.

Un fichier horaire natif (`data_spatial/dwd_icon_global_native/.../2026-12-02T0100.om`) pèse environ 130 Mo pour 123
grandeurs ; les familles de l'atelier n'en lisent que 15 (NATIVE_FIELDS de source_icon.py). Le format .om range chaque
grandeur d'un seul tenant et se lit par morceaux : omfiles accepte un "système de fichiers" à la manière de fsspec, qui
lui rend les octets demandés. `RangeSource` en est un, minimal : il demande au serveur des blocs de BLOCK octets
(requêtes HTTP `Range`), les garde en mémoire, et ne redemande jamais un bloc déjà reçu. Les grandeurs sont lues en
parallèle (WORKERS fils), chacune par son propre lecteur, sur la même source.

Mesures du 2 décembre 2026 : 16 à 26 Mo par heure (15 grandeurs, blocs de 1 Mio ; moins à l'heure du calcul, sans
pluie ni rayonnement) au lieu de 128 à 139 Mo pour le fichier entier.

Réseau : environ 28 requêtes par heure, 2 600 par passage. La taille du fichier n'est pas demandée à part (pas de HEAD) :
elle vient de l'en-tête Content-Range de la première requête, qui demande le dernier bloc. Chaque requête est reprise
après une erreur passagère (coupure, délai, 5xx, réponse tronquée en plein corps ou plus courte que la plage), TRIES
fois en tout ; 403, 404 et 416 ne sont pas repris. Une coupure qui persiste lève son erreur, jamais "grandeur absente".

`NativeReader` présente l'heure aux familles comme le lecteur d'un fichier régulier d'avant : `get_child_by_name(nom)`
rend une grandeur dont `read_array` donne la grille régulière (regrille.py), ou lève ValueError si le fichier ne l'a pas.
"""
import concurrent.futures
import http.client
import os
import threading
import time
import urllib.error
import urllib.request

import numpy as np

import regrille

BLOCK = 1 << 20  # 1 Mio : assez gros pour peu de requêtes, assez petit pour ne pas tirer les grandeurs voisines
WORKERS = 8
AGENT = "mawsim-atelier"
TRIES = 4
PAUSE = 2.0  # secondes d'attente avant une reprise, fois le numéro de l'essai (les essais la mettent à 0)
# Erreurs reprises : coupures, délais, réponses 5xx (HTTPError est une URLError), réponses tronquées en plein corps
# (http.client.IncompleteRead est une HTTPException) ou plus courtes que la plage demandée (TruncatedRange).
RETRIED = (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError)
FINAL = (403, 404, 416)  # le fichier ou la plage n'existe pas : inutile d'insister


class TruncatedRange(OSError):
    """Le serveur a rendu moins d'octets que demandé, ou une réponse partielle sans la taille du fichier."""


def request(url, byte_range, check, tries=TRIES):
    """Une requête GET avec l'en-tête Range [byte_range], reprise après une erreur passagère ; [check(données, en-têtes,
    statut)] valide la réponse (en levant TruncatedRange) et rend le résultat."""
    for attempt in range(1, tries + 1):
        try:
            sent = urllib.request.Request(url, headers={"Range": byte_range, "User-Agent": AGENT})
            with urllib.request.urlopen(sent, timeout=120) as response:
                data = response.read()
                headers, status = response.headers, response.status
            return check(data, headers, status)
        except RETRIED as error:
            if isinstance(error, urllib.error.HTTPError) and error.code in FINAL:
                raise
            if attempt == tries:
                raise
            time.sleep(PAUSE * attempt)


def fetch_range(url, start, end, tries=TRIES):
    """Les octets [start, end) de [url]."""
    def check(data, headers, status):
        if len(data) != end - start:
            raise TruncatedRange(f"{len(data)} octets reçus sur {end - start}")
        return data

    return request(url, f"bytes={start}-{end - 1}", check, tries)


def total_size(headers):
    """La taille du fichier, d'après l'en-tête Content-Range d'une réponse partielle ("bytes 10-19/130000")."""
    text = headers.get("Content-Range") or ""
    try:
        return int(text.rsplit("/", 1)[1])
    except (IndexError, ValueError):
        raise TruncatedRange(f"réponse partielle sans la taille du fichier (Content-Range : {text!r})") from None


def fetch_tail(url, length, tries=TRIES):
    """Les [length] derniers octets de [url] (là où omfiles commence sa lecture) et la taille du fichier, lue dans
    l'en-tête Content-Range de la même réponse : une seule requête, sans HEAD à part. Un serveur qui ignore la plage
    rend le fichier entier, accepté tel quel."""
    def check(data, headers, status):
        if status == 200:
            expected = headers.get("Content-Length")
            if expected is not None and len(data) != int(expected):
                raise TruncatedRange(f"{len(data)} octets reçus sur {expected}")
            return data, len(data)
        total = total_size(headers)
        if len(data) != min(length, total):
            raise TruncatedRange(f"{len(data)} octets reçus sur {min(length, total)}")
        return data, total

    return request(url, f"bytes=-{length}", check, tries)


class RangeSource:
    """Un fichier distant lu par blocs, pour omfiles (méthodes `size` et `cat_file` de fsspec). Sûr entre fils : un bloc
    demandé par deux fils à la fois n'est téléchargé qu'une fois."""

    def __init__(self, url, block=BLOCK, fetch=None, tail=None, blocks=None, length=None):
        self.url = url
        self.block = block
        self._fetch = fetch or fetch_range  # lus à l'appel : les essais remplacent le réseau
        self._tail = tail or fetch_tail
        self.blocks = dict(blocks or {})
        self.length = length
        self.downloaded = 0  # octets reçus du réseau
        self.requests = 0
        self.error = None  # la dernière erreur du réseau, que omfiles pourrait déguiser en "grandeur absente"
        self._lock = threading.Lock()
        self._size_lock = threading.Lock()
        self._pending = {}

    def size(self, path=None):
        """La taille du fichier. Inconnue, elle vient de la première requête, qui demande le dernier bloc (la fin du
        fichier, que omfiles lit d'abord) : ce bloc est gardé, rien n'est perdu."""
        with self._size_lock:
            if self.length is None:
                try:
                    data, total = self._tail(self.url, self.block)
                except Exception as error:
                    self.error = error
                    raise
                start = total - len(data)
                with self._lock:
                    self.downloaded += len(data)
                    self.requests += 1
                    for number in range(-(-start // self.block), (total - 1) // self.block + 1):
                        offset = number * self.block - start
                        self.blocks[number] = data[offset:offset + self.block]
                self.length = total
        return self.length

    def _download(self, first, last):
        start, end = first * self.block, min(self.size(), (last + 1) * self.block)
        data = self._fetch(self.url, start, end)
        with self._lock:
            self.downloaded += len(data)
            self.requests += 1
            for number in range(first, last + 1):
                offset = (number - first) * self.block
                self.blocks[number] = data[offset:offset + self.block]

    def cat_file(self, path=None, start=None, end=None, **_):
        size = self.size()
        start = 0 if start is None else (start + size if start < 0 else start)
        end = size if end is None else (end + size if end < 0 else min(end, size))
        if end <= start:
            return b""
        first, last = start // self.block, (end - 1) // self.block
        wanted = range(first, last + 1)
        while True:
            with self._lock:
                missing = [n for n in wanted if n not in self.blocks]
                if not missing:
                    break
                mine = [n for n in missing if n not in self._pending]
                event = threading.Event()
                for number in mine:
                    self._pending[number] = event
                others = {self._pending[n] for n in missing if n not in mine}
            try:
                for a, z in runs(mine):
                    self._download(a, z)
            except Exception as error:
                self.error = error
                raise
            finally:
                with self._lock:
                    for number in mine:
                        self._pending.pop(number, None)
                event.set()
            for other in others:
                other.wait()
        data = b"".join(self.blocks[n] for n in wanted)
        return data[start - first * self.block:end - first * self.block]

    def save(self, path):
        """Garde les blocs reçus dans un fichier (option --cache), pour un essai suivant sans réseau."""
        partial = path + ".part.npz"
        arrays = {f"bloc_{n}": np.frombuffer(data, dtype=np.uint8) for n, data in self.blocks.items()}
        np.savez(partial, length=np.array(self.size()), block=np.array(self.block), **arrays)
        os.replace(partial, path)

    @staticmethod
    def load(path):
        """Les blocs, la taille du fichier et celle des blocs gardés par save(), ou (None, None, None) si le fichier ne se
        lit pas."""
        try:
            with np.load(path) as data:
                blocks = {int(key[5:]): data[key].tobytes() for key in data.files if key.startswith("bloc_")}
                return blocks, int(data["length"]), int(data["block"])
        except (OSError, ValueError, KeyError):
            return None, None, None


def runs(numbers):
    """Les suites de numéros consécutifs : [1, 2, 3, 7] donne (1, 3), (7, 7)."""
    numbers = sorted(numbers)
    out = []
    for number in numbers:
        if out and number == out[-1][1] + 1:
            out[-1][1] = number
        else:
            out.append([number, number])
    return [tuple(run) for run in out]


def open_om(source):
    from omfiles import OmFileReader

    return OmFileReader.from_fsspec(source, source.url)


def read_native(source, name, open_reader=open_om):
    """Une grandeur native de [source], à plat (float32), ou None si le fichier ne l'a pas."""
    reader = open_reader(source)
    try:
        try:
            child = reader.get_child_by_name(name)
        except (ValueError, KeyError):
            if getattr(source, "error", None) is not None:
                raise source.error  # une coupure du réseau, pas une grandeur absente
            return None
        try:
            values = child.read_array(tuple(slice(None) for _ in child.shape))
        except Exception:
            if getattr(source, "error", None) is not None:
                raise source.error from None  # omfiles l'enveloppe dans une RuntimeError : on rend l'erreur du réseau
            raise
        return np.asarray(values, dtype=np.float32).reshape(-1)
    finally:
        reader.close()


class _Regridded:
    def __init__(self, grid):
        self.grid = grid

    def read_array(self, _slices):
        return self.grid


class NativeReader:
    """Une heure native, ouverte : [prefetch] (les grandeurs des familles) sont lues en parallèle dès l'ouverture, les
    autres à la demande. [weights_for(cells)] rend les poids du regrillage pour une grille de [cells] centres."""

    def __init__(self, url, weights_for, prefetch=(), local=None, workers=WORKERS, block=BLOCK, fetch=None, tail=None,
                 open_reader=open_om):
        blocks, length, kept_block = RangeSource.load(local) if local and os.path.exists(local) else (None, None, None)
        if kept_block not in (None, block):
            blocks, length = None, None
        self.source = RangeSource(url, block, fetch, tail, blocks, length)
        self.local = local
        self.weights_for = weights_for
        self.open_reader = open_reader
        self.native = {}
        self.grids = {}
        if prefetch:
            self.source.size()  # la taille et la fin du fichier, une fois, avant les fils
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for name, values in zip(prefetch, pool.map(lambda n: read_native(self.source, n, open_reader), prefetch)):
                    self.native[name] = values

    @property
    def downloaded(self):
        return self.source.downloaded

    def values(self, name):
        if name not in self.native:
            self.native[name] = read_native(self.source, name, self.open_reader)
        return self.native[name]

    def get_child_by_name(self, name):
        if name not in self.grids:
            values = self.values(name)
            if values is None:
                raise ValueError(f"variable absente : {name}")
            weights = self.weights_for(values.size)
            self.grids[name] = weights.apply(values, regrille.method_of(name))
        return _Regridded(self.grids[name])

    def close(self):
        if self.local and self.source.downloaded:
            self.source.save(self.local)
