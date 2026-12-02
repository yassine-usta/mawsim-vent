"""Essais sans réseau d'ICON sur sa grille native : le regrillage (regrille.py), la lecture partielle (lecture_natif.py)
et un passage complet de prepare.py sur un petit fichier natif d'essai, écrit par omfiles. Les erreurs du réseau sont
jouées par un petit serveur HTTP local (127.0.0.1), qui échoue quand on le lui demande.

La vraie grille d'ICON a 2 949 120 triangles ; ces essais prennent 20 000 points répartis sur la sphère (une spirale de
Fibonacci, environ 1,6° entre voisins), assez pour mesurer l'erreur du regrillage sans attendre.
"""
import datetime as dt
import http.client
import http.server
import json
import os
import threading
import urllib.error

import numpy as np
import pytest

import lecture_natif
import outils
import prepare
import regrille
import source_icon
from conftest import fake_latest

omfiles = pytest.importorskip("omfiles")
if getattr(omfiles, "OmFileWriter", None) is None:
    pytest.skip("omfiles n'est pas installé", allow_module_level=True)
pytest.importorskip("scipy")

POINTS = 20_000


def fibonacci(count=POINTS):
    """Des points presque également espacés sur la sphère : latitudes et longitudes en degrés."""
    k = np.arange(count) + 0.5
    lat = np.degrees(np.arcsin(1 - 2 * k / count))
    lon = (np.degrees(np.pi * (1 + 5 ** 0.5) * k) + 180.0) % 360.0 - 180.0
    return lat.astype(np.float32), lon.astype(np.float32)


def smooth(lat, lon):
    """Un champ doux (amplitude 1) : ce que le regrillage doit rendre à une erreur près."""
    la, lo = np.radians(np.asarray(lat, dtype=np.float64)), np.radians(np.asarray(lon, dtype=np.float64))
    return np.cos(la) * np.cos(lo) + 0.5 * np.sin(2 * la) * np.sin(lo)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Ni ETag demandé à Open-Meteo, ni attente entre deux reprises."""
    monkeypatch.setattr(regrille, "fetch_tag", lambda url, tries=3: "")
    monkeypatch.setattr(lecture_natif, "PAUSE", 0.0)


@pytest.fixture(scope="module")
def grid():
    lat, lon = fibonacci()
    return lat, lon, regrille.build(lat, lon, step=2.0, log=lambda text: None, linear=True)


class TestRegrillage:
    def test_the_target_grid_is_the_one_the_families_read(self):
        lat, lon, shape = regrille.target_points()
        assert shape == (1441, 2880) and regrille.STEP == 0.125
        assert lat[0] == -90.0 and lat[-1] == 90.0 and lon[0] == -180.0 and lon[-1] == 180.0 - 0.125
        # Les familles déduisent la maille du nombre de lignes et complètent le tour (outils.full_circle) : rien à
        # compléter ici, la grille a déjà ses 2880 colonnes.
        field = np.zeros(shape, dtype=np.float32)
        assert source_icon.native_step(field) == 0.125
        assert outils.full_circle(field, 0.125).shape == shape

    def test_weights_are_a_convex_combination(self, grid):
        _, _, weights = grid
        assert weights.shape == (91, 180) and weights.cells == POINTS
        assert weights.fallback == 0  # chaque point a trouvé son triangle
        assert np.all(weights.weight >= 0) and np.all(weights.weight <= 1)
        assert np.allclose(weights.weight.sum(axis=1), 1.0, atol=1e-6)
        assert weights.index.min() >= 0 and weights.index.max() < POINTS

    def test_a_smooth_field_is_regridded_with_a_bounded_error(self, grid):
        lat, lon, weights = grid
        out = weights.apply(smooth(lat, lon), regrille.LINEAR)
        tlat, tlon, shape = regrille.target_points(2.0)
        truth = smooth(tlat, tlon).reshape(shape)
        error = np.abs(out - truth)
        # Erreur de l'interpolation linéaire : de l'ordre de h² x courbure / 8, h = 1,6° = 0,028 rad.
        assert error.max() < 2e-3 and error.mean() < 3e-4

    def test_a_constant_stays_constant_and_values_stay_between_their_neighbours(self, grid):
        lat, lon, weights = grid
        assert np.allclose(weights.apply(np.full(POINTS, 1013.25, dtype=np.float32), regrille.LINEAR), 1013.25, atol=1e-3)
        rng = np.random.default_rng(1)
        noise = rng.uniform(0.0, 100.0, POINTS).astype(np.float32)  # une nébulosité au hasard
        out = weights.apply(noise, regrille.LINEAR)
        assert out.min() >= 0.0 and out.max() <= 100.0
        near = noise[weights.index].reshape(91, 180, 3)
        assert np.all(out >= near.min(axis=-1) - 1e-3) and np.all(out <= near.max(axis=-1) + 1e-3)

    def test_the_nearest_neighbour_is_the_nearest_centre(self, grid):
        lat, lon, weights = grid
        codes = np.arange(POINTS, dtype=np.float32)
        out = weights.apply(codes, regrille.NEAREST)
        assert np.all(np.isin(out, codes))  # des codes, jamais un mélange
        tlat, tlon, _ = regrille.target_points(2.0)
        source = regrille.unit_vectors(lat.astype(np.float64), lon.astype(np.float64))
        for point in (0, 777, 9000, 16199):
            target = regrille.unit_vectors(tlat[point], tlon[point])
            assert int(out.reshape(-1)[point]) == int(np.argmax(source @ target))

    def test_the_method_of_each_field(self):
        assert regrille.DEFAULT == regrille.NEAREST  # choix du 2 décembre 2026 : les valeurs de l'API, les tuiles d'avant
        assert regrille.method_of("weather_code") == regrille.NEAREST  # un code ne s'interpole jamais
        for name in source_icon.NATIVE_FIELDS:  # les grandeurs des familles suivent toutes la méthode par défaut
            assert regrille.method_of(name) == regrille.DEFAULT

    def test_a_field_of_another_grid_is_refused(self, grid):
        with pytest.raises(regrille.GridError):
            grid[2].apply(np.zeros(POINTS + 1, dtype=np.float32))
        # Pas une ValueError : Frame.raw la prendrait pour une grandeur absente du fichier.
        assert not issubclass(regrille.GridError, ValueError)

    def test_the_linear_part_is_only_computed_when_a_field_uses_it(self, grid, monkeypatch):
        lat, lon, linear = grid
        assert not regrille.needs_linear()  # le réglage du 2 décembre 2026 : plus proche voisin pour tout
        alone = regrille.build(lat, lon, step=2.0, log=lambda text: None)
        assert not alone.linear and alone.index is None and np.array_equal(alone.nearest, linear.nearest)
        with pytest.raises(regrille.GridError):
            alone.apply(np.zeros(POINTS, dtype=np.float32), regrille.LINEAR)
        monkeypatch.setitem(regrille.METHODS, "cloud_cover", regrille.LINEAR)  # une seule grandeur suffit
        assert regrille.needs_linear() and regrille.build(lat, lon, step=2.0, log=lambda text: None).linear


def write_coordinates(path, lat, lon):
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(a, dtype=np.float32)[None, :], chunks=[1, min(4096, len(a))], name=name,
                                   compression="fpx_xor_2d") for name, a in (("lat", lat), ("lon", lon))]
    writer.close(writer.write_group("", children))


class Coordinates:
    """Le fichier des coordonnées chez Open-Meteo : ce qu'il contient et son ETag, que l'essai change à volonté."""

    URL = "https://openmeteo.s3.us-west-2.amazonaws.com/data/essai_native/static/coordinates.om"

    def __init__(self, monkeypatch, lat, lon, tag="v1"):
        self.lat, self.lon, self.tag = lat, lon, tag
        self.downloads = 0
        monkeypatch.setattr(regrille, "fetch_tag", lambda url, tries=3: self.tag)

    def download(self, url, path):
        assert url == self.URL
        self.downloads += 1
        write_coordinates(path, self.lat, self.lon)


def load(tmp_path, cells, server, logs=None):
    return regrille.load_or_build(str(tmp_path), "essai_native", cells, server.download, step=5.0,
                                  log=(logs.append if logs is not None else lambda t: None))


class TestPoidsGardes:
    def test_weights_are_saved_read_back_and_reused(self, tmp_path, monkeypatch):
        lat, lon = fibonacci(3000)
        server = Coordinates(monkeypatch, lat, lon)
        first = load(tmp_path, 3000, server)
        assert server.downloads == 1
        assert os.path.exists(tmp_path / "poids-essai_native-5.npz")
        again = load(tmp_path, 3000, server)
        assert server.downloads == 1  # relus, pas recalculés
        assert np.array_equal(first.nearest, again.nearest) and again.shape == first.shape
        assert again.grid_hash == regrille.grid_hash(lat, lon) and again.tag == "v1"
        assert not again.linear  # plus proche voisin seul : pas de triangulation gardée
        # Une grandeur passée en linéaire : les poids sont refaits avec leur partie linéaire, puis relus tels quels.
        monkeypatch.setitem(regrille.METHODS, "cloud_cover", regrille.LINEAR)
        logs = []
        linear = load(tmp_path, 3000, server, logs)
        assert linear.linear and any("partie linéaire" in line for line in logs)
        assert load(tmp_path, 3000, server).linear and server.downloads == 1

    def test_a_broken_file_is_rebuilt_without_downloading_again(self, tmp_path, monkeypatch):
        lat, lon = fibonacci(3000)
        server = Coordinates(monkeypatch, lat, lon)
        load(tmp_path, 3000, server)
        (tmp_path / "poids-essai_native-5.npz").write_bytes(b"abime")
        logs = []
        weights = load(tmp_path, 3000, server, logs)
        assert weights.cells == 3000 and server.downloads == 1  # coordonnées déjà là : rien téléchargé
        assert any("illisibles" in line for line in logs)

    def test_a_grid_with_more_centres_fetches_the_coordinates_again(self, tmp_path, monkeypatch):
        old = fibonacci(3000)
        server = Coordinates(monkeypatch, *old)
        load(tmp_path, 3000, server)
        # Open-Meteo passe à une grille de 3200 centres : le fichier horaire en a 3200, les coordonnées gardées 3000.
        server.lat, server.lon = fibonacci(3200)
        logs = []
        weights = load(tmp_path, 3200, server, logs)
        assert weights.cells == 3200 and server.downloads == 2
        assert weights.grid_hash == regrille.grid_hash(server.lat, server.lon)
        assert any("3000 centres" in line for line in logs)

    def test_coordinates_that_never_match_raise_a_grid_error(self, tmp_path, monkeypatch):
        server = Coordinates(monkeypatch, *fibonacci(3000))
        with pytest.raises(regrille.GridError):  # le fichier horaire a 3001 centres, les coordonnées 3000
            load(tmp_path, 3001, server)
        assert server.downloads == 2  # retéléchargées une fois avant de renoncer

    def test_republished_coordinates_are_compared_by_their_hash(self, tmp_path, monkeypatch):
        lat, lon = fibonacci(3000)
        server = Coordinates(monkeypatch, lat, lon, tag="v1")
        first = load(tmp_path, 3000, server)
        # Même fichier republié (autre ETag, mêmes centres) : poids gardés, ETag noté, coordonnées relues une fois.
        server.tag = "v2"
        logs = []
        same = load(tmp_path, 3000, server, logs)
        assert server.downloads == 2 and np.array_equal(same.nearest, first.nearest)
        assert any("identique" in line for line in logs)
        assert load(tmp_path, 3000, server).tag == "v2" and server.downloads == 2
        # Centres déplacés, même nombre : les poids sont refaits.
        server.tag, server.lat = "v3", np.clip(lat + 2.5, -90, 90).astype(np.float32)
        moved = load(tmp_path, 3000, server)
        assert server.downloads == 3 and moved.grid_hash != first.grid_hash and moved.tag == "v3"
        assert not np.array_equal(moved.nearest, first.nearest)
        # ETag illisible (serveur muet) : les poids gardés servent tels quels.
        server.tag = ""
        assert load(tmp_path, 3000, server).grid_hash == moved.grid_hash and server.downloads == 3


def write_native_hour(path, fields, cells):
    """Un fichier horaire natif d'essai, rangé comme ceux d'Open-Meteo : un groupe, une grandeur (1, cellules) par
    enfant, découpée en morceaux de 1024, et quelques attributs."""
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(values, dtype=np.float32).reshape(1, cells), chunks=[1, 1024],
                                   scale_factor=100.0, name=name) for name, values in fields.items()]
    children.append(writer.write_scalar("lat lon", name="coordinates"))
    writer.close(writer.write_group("", children))


class LocalServer:
    """Le serveur d'Open-Meteo remplacé par des fichiers locaux : rend les plages d'octets demandées et les compte."""

    def __init__(self, files):
        self.files = files  # adresse -> chemin
        self.requests = []
        self.tails = []

    def fetch(self, url, start, end, tries=4):
        self.requests.append((url, start, end))
        with open(self.files[url], "rb") as source:
            source.seek(start)
            return source.read(end - start)

    def tail(self, url, length, tries=4):
        total = self.size(url)
        start = max(0, total - length)
        self.tails.append((url, start, total))
        with open(self.files[url], "rb") as source:
            source.seek(start)
            return source.read(), total

    def size(self, url):
        return os.path.getsize(self.files[url])


class TestLecturePartielle:
    @pytest.fixture()
    def hour(self, tmp_path):
        cells = 50_000
        rng = np.random.default_rng(2)
        fields = {f"grandeur_{i}": rng.uniform(-10, 10, cells).round(2) for i in range(12)}
        path = tmp_path / "heure.om"
        write_native_hour(path, fields, cells)
        return LocalServer({"https://serveur.test/heure.om": str(path)}), fields, cells

    def test_only_the_wanted_fields_are_read_in_blocks(self, hour):
        server, fields, cells = hour
        source = lecture_natif.RangeSource("https://serveur.test/heure.om", block=16384, fetch=server.fetch, tail=server.tail)
        values = lecture_natif.read_native(source, "grandeur_3")
        assert np.allclose(values, fields["grandeur_3"], atol=0.006)
        assert lecture_natif.read_native(source, "absente") is None
        total = server.size("https://serveur.test/heure.om")
        assert source.downloaded < total / 2  # une grandeur sur douze, plus l'en-tête et la fin du fichier
        assert all((end - start) % 16384 == 0 or end == total for _, start, end in server.requests)
        # La taille vient de la première requête, sur la fin du fichier, dont le dernier bloc n'est jamais redemandé.
        assert server.tails == [("https://serveur.test/heure.om", total - 16384, total)]
        assert all(end <= (total - 1) // 16384 * 16384 for _, start, end in server.requests)

    def test_a_block_is_never_downloaded_twice_even_from_several_threads(self, hour):
        server, fields, cells = hour
        reader = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, tuple(fields), block=8192,
                                            fetch=server.fetch, tail=server.tail)
        starts = [start for _, start, _ in server.requests]
        blocks = [b for _, start, end in server.requests for b in range(start // 8192, (end - 1) // 8192 + 1)]
        assert len(blocks) == len(set(blocks)) and len(starts) == len(set(starts))
        for name, expected in fields.items():
            assert np.allclose(reader.values(name), expected, atol=0.006)
        assert reader.downloaded == sum(end - start for _, start, end in server.requests + server.tails)

    def test_the_reader_regrids_and_tells_missing_fields(self, hour):
        server, fields, cells = hour
        seen = []

        class Weights:
            def apply(self, values, method):
                seen.append((values.size, method))
                return values[:6].reshape(2, 3)

        reader = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: Weights(), ("grandeur_0",),
                                            fetch=server.fetch, tail=server.tail)
        grid = reader.get_child_by_name("grandeur_0").read_array((slice(None), slice(None)))
        assert grid.shape == (2, 3) and seen == [(cells, regrille.method_of("grandeur_0"))]
        with pytest.raises(ValueError):
            reader.get_child_by_name("absente")
        frame = source_icon.Frame(reader, None, None, "dwd_icon")
        assert frame.raw("absente") is None and frame.raw("grandeur_0").shape == (2, 3)

    def test_a_grid_error_is_not_taken_for_a_missing_field(self, hour):
        server, fields, cells = hour

        class Mismatch:
            def apply(self, values, method):
                raise regrille.GridError("grille native de 50000 points, poids faits pour 49000")

        reader = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: Mismatch(), ("grandeur_0",),
                                            fetch=server.fetch, tail=server.tail)
        with pytest.raises(regrille.GridError):
            source_icon.Frame(reader, None, None, "dwd_icon").raw("grandeur_0")

    def test_kept_blocks_are_read_back_without_network(self, hour, tmp_path):
        server, fields, cells = hour
        local = str(tmp_path / "heure.blocs.npz")
        first = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, ("grandeur_5",), local=local,
                                           fetch=server.fetch, tail=server.tail)
        first.close()
        assert os.path.exists(local)

        def no_network(*_):
            raise AssertionError("réseau appelé")

        again = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, ("grandeur_5",), local=local,
                                           fetch=no_network, tail=no_network)
        assert np.array_equal(again.values("grandeur_5"), first.values("grandeur_5")) and again.downloaded == 0

    def test_runs_of_blocks(self):
        assert lecture_natif.runs([7, 1, 2, 3, 9, 10]) == [(1, 3), (7, 7), (9, 10)]
        assert lecture_natif.runs([]) == []


class TestPassageNatif:
    """prepare.py sur la source native : un petit fichier horaire d'essai, regrillé vers une grille de 0,25° (au lieu de
    0,125°, pour aller vite), écrit par les familles d'ICON comme avant."""

    def test_a_native_hour_goes_through_all_the_icon_families(self, tmp_path, monkeypatch):
        lat, lon = fibonacci()
        latest = fake_latest(hours=2)
        run = outils.parse_time(latest["reference_time"])
        files = {}
        fields = {
            "wind_u_component_10m": 8.0 * smooth(lat, lon), "wind_v_component_10m": -4.0 * smooth(lon, lat),
            "wind_gusts_10m": 12.0 + 6.0 * smooth(lat, lon),
            "temperature_2m": 15.0 + 20.0 * np.cos(np.radians(lat)) - 20.0, "cloud_cover": 50.0 + 50.0 * smooth(lat, lon),
            "pressure_msl": 1013.0 + 10.0 * smooth(lat, lon), "precipitation": np.clip(3.0 * smooth(lat, lon), 0, None),
            "cloud_cover_low": 40.0 + 40.0 * smooth(lat, lon), "cloud_cover_mid": np.full(POINTS, 20.0),
            "cloud_cover_high": np.full(POINTS, 70.0), "rain": np.clip(2.0 * smooth(lat, lon), 0, None),
            "showers": np.zeros(POINTS), "snowfall_water_equivalent": np.zeros(POINTS),
            "direct_radiation": np.clip(400.0 * smooth(lat, lon), 0, None), "diffuse_radiation": np.full(POINTS, 80.0),
        }
        for hours in range(2):
            valid = run + __import__("datetime").timedelta(hours=hours)
            path = tmp_path / f"natif-{hours}.om"
            write_native_hour(path, fields, POINTS)
            files[outils.source_url("dwd_icon_global_native", run, valid)] = str(path)
        server = LocalServer(files)
        coordinates = []

        def download(url, path, tries=4):
            coordinates.append(url)
            write_coordinates(path, lat, lon)

        monkeypatch.setattr(prepare, "fetch_json", lambda url, timeout=60: latest)
        monkeypatch.setattr(outils, "download", download)
        monkeypatch.setattr(lecture_natif, "fetch_range", server.fetch)
        monkeypatch.setattr(lecture_natif, "fetch_tail", server.tail)
        monkeypatch.setattr(regrille, "STEP", 0.25)
        site = str(tmp_path / "site")
        weights = str(tmp_path / "poids")
        code = prepare.main([site, "--limit", "2", "--no-sea", "--no-fire", "--poids", weights,
                             "--familles", "vent,air,ciel,nuages,precipitations,soleil"])
        assert code == 0
        assert coordinates == ["https://openmeteo.s3.us-west-2.amazonaws.com/data/dwd_icon_global_native/static/coordinates.om"]
        assert sorted(os.listdir(weights)) == ["coordonnees-dwd_icon_global_native.om", "poids-dwd_icon_global_native-0.25.npz"]
        with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
            index = json.load(source)
        assert index["model"] == "dwd_icon" and index["source_model"] == "dwd_icon_global_native"
        assert index["source"] == "Open-Meteo (CC BY 4.0), modèle ICON du DWD"
        assert len(index["times"]) == 2 and set(index["layers"]) == {"air", "sky", "clouds", "precipitation", "sun"}
        for layer in index["layers"].values():
            assert layer["model"] == "dwd_icon"
        # Mêmes chemins et même nombre de tuiles qu'avant : 2 + 8 + 32 par heure et par famille.
        for folder in ("t", "a", "s", "n"):
            hours = sorted(os.listdir(os.path.join(site, folder)))
            assert len(hours) == 2
            for hour in hours:
                assert [len(os.listdir(os.path.join(site, folder, hour, str(level)))) for level in range(3)] == [2, 8, 32]
        # Le vent lu dans une tuile est celui du champ d'essai, à l'erreur du regrillage et du codage près.
        from PIL import Image
        tile = np.asarray(Image.open(os.path.join(site, "t", hours[1], "2", "2-3.png")))[::-1]  # 0° à 45° N, -45° à 0°
        x = (tile[90, 90, 0] - 127.5) / 127.5
        u = np.sign(x) * x * x * 50.0
        assert abs(u - 8.0 * smooth(22.5, -22.5)) < 0.3
        # Un second passage relit les poids et ne retélécharge pas les coordonnées.
        assert prepare.main([site, "--limit", "1", "--no-sea", "--no-fire", "--poids", weights, "--familles", "vent"]) == 0
        assert len(coordinates) == 1


class FlakyHandler(http.server.BaseHTTPRequestHandler):
    """Sert un fichier par plages d'octets (Range), en jouant d'abord les pannes de server.faults, une par requête :
    "503" (réponse 5xx), "coupure" (corps coupé net : IncompleteRead), "courte" (corps complet mais plus court que la
    plage), "sans-taille" (réponse partielle sans Content-Range), "404"."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        server = self.server
        data = server.data
        server.seen.append(self.headers["Range"])
        fault = server.faults.pop(0) if server.faults else None
        if fault in ("503", "404"):
            self.send_error(int(fault))
            return
        spec = self.headers["Range"].split("=", 1)[1]
        if spec.startswith("-"):
            start, end = max(0, len(data) - int(spec[1:])), len(data)
        else:
            a, z = spec.split("-")
            start, end = int(a), min(int(z) + 1, len(data))
        body = data[start:end]
        if fault == "courte":
            body = body[:len(body) // 2]
        self.send_response(206)
        if fault != "sans-taille":
            self.send_header("Content-Range", f"bytes {start}-{start + len(body) - 1}/{len(data)}")
        self.send_header("Content-Length", str(end - start if fault == "coupure" else len(body)))
        self.end_headers()
        self.wfile.write(body[:len(body) // 3] if fault == "coupure" else body)
        if fault == "coupure":
            self.close_connection = True


class TestReprisesDuReseau:
    """Les vraies fonctions du réseau (urllib), contre un serveur local qui échoue à la demande."""

    @pytest.fixture()
    def server(self, tmp_path):
        cells = 50_000
        rng = np.random.default_rng(3)
        fields = {f"grandeur_{i}": rng.uniform(-10, 10, cells).round(2) for i in range(6)}
        path = tmp_path / "heure.om"
        write_native_hour(path, fields, cells)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
        httpd.data, httpd.faults, httpd.seen, httpd.fields = path.read_bytes(), [], [], fields
        httpd.url = f"http://127.0.0.1:{httpd.server_address[1]}/heure.om"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        httpd.server_close()

    def test_the_size_comes_from_the_first_request_after_a_failed_header_and_a_cut(self, server):
        server.faults = ["503", "coupure", "sans-taille"]
        data, total = lecture_natif.fetch_tail(server.url, 4096)
        assert total == len(server.data) and data == server.data[-4096:]
        assert server.seen == ["bytes=-4096"] * 4  # trois pannes reprises, aucune requête HEAD

    def test_a_range_is_retried_after_a_5xx_a_cut_and_a_short_body(self, server):
        server.faults = ["503", "coupure", "courte"]
        assert lecture_natif.fetch_range(server.url, 1000, 9000) == server.data[1000:9000]
        assert len(server.seen) == 4

    def test_a_cut_in_the_body_is_an_http_exception_that_is_retried(self, server):
        assert issubclass(http.client.IncompleteRead, http.client.HTTPException)
        server.faults = ["coupure"]
        assert lecture_natif.fetch_range(server.url, 0, 20000) == server.data[:20000]

    def test_a_missing_file_is_not_retried(self, server):
        server.faults = ["404"]
        with pytest.raises(urllib.error.HTTPError):
            lecture_natif.fetch_range(server.url, 0, 100)
        assert len(server.seen) == 1

    def test_a_failure_that_persists_raises_after_all_tries(self, server):
        server.faults = ["503"] * lecture_natif.TRIES
        with pytest.raises(urllib.error.HTTPError):
            lecture_natif.fetch_range(server.url, 0, 100)
        assert len(server.seen) == lecture_natif.TRIES

    def test_a_whole_hour_survives_faults_on_the_header_and_in_the_body(self, server):
        server.faults = ["coupure", None, "503", None, "courte", None, "coupure"]
        reader = lecture_natif.NativeReader(server.url, lambda n: None, tuple(server.fields), block=8192)
        for name, expected in server.fields.items():
            assert np.allclose(reader.values(name), expected, atol=0.006)
        assert server.seen[0] == "bytes=-8192" and server.faults == []

    def test_a_network_failure_is_never_taken_for_a_missing_field(self, server):
        server.faults = [None] + ["503"] * 200  # la taille passe, puis plus rien
        with pytest.raises(urllib.error.HTTPError):
            lecture_natif.NativeReader(server.url, lambda n: None, ("grandeur_0",), block=8192)


class TestPasDeTroisHeures:
    """Les échéances avec la source native : heure par heure jusqu'à 48 h, puis de trois en trois ; le cumul des
    précipitations couvre une heure tant qu'ICON est horaire (78 h), trois heures ensuite."""

    def test_the_native_source_keeps_the_hourly_then_three_hourly_steps(self, tmp_path):
        run = dt.datetime(2026, 12, 2, 0, tzinfo=dt.timezone.utc)
        steps = list(range(0, 79)) + list(range(81, 181, 3))  # comme latest.json du jeu natif, le 2 décembre 2026
        latest = {"reference_time": f"{run:%Y-%m-%dT%H:%M:%SZ}",
                  "valid_times": [f"{run + dt.timedelta(hours=h):%Y-%m-%dT%H:%MZ}" for h in steps]}
        from contexte import Contexte
        ctx = Contexte(out=str(tmp_path), work=str(tmp_path), model="dwd_icon", source="dwd_icon_global_native",
                       latest=latest, run=run)
        hours = [round((valid - run).total_seconds() / 3600) for valid, _ in source_icon.plan(ctx).times]
        assert hours == list(range(0, 49)) + list(range(51, 181, 3))
        assert all(origin == run for _, origin in source_icon.plan(ctx).times)
        assert outils.source_url(ctx.dataset, run, run).startswith(f"{outils.SOURCE}/dwd_icon_global_native/")
        precipitations = prepare.load_families(["precipitations"])[0]

        def span(h):
            return precipitations.span_hours(ctx, source_icon.Frame(None, run + dt.timedelta(hours=h), run, ctx.model))

        assert [span(h) for h in (1, 51, 78, 81, 180)] == [1.0, 1.0, 1.0, 3.0, 3.0]
