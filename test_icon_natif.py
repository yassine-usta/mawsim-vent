"""Essais sans réseau d'ICON sur sa grille native : le regrillage (regrille.py), la lecture partielle (lecture_natif.py)
et un passage complet de prepare.py sur un petit fichier natif d'essai, écrit par omfiles.

La vraie grille d'ICON a 2 949 120 triangles ; ces essais prennent 20 000 points répartis sur la sphère (une spirale de
Fibonacci, environ 1,6° entre voisins), assez pour mesurer l'erreur du regrillage sans attendre.
"""
import json
import os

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


@pytest.fixture(scope="module")
def grid():
    lat, lon = fibonacci()
    return lat, lon, regrille.build(lat, lon, step=2.0, log=lambda text: None)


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
        out = weights.apply(smooth(lat, lon))
        tlat, tlon, shape = regrille.target_points(2.0)
        truth = smooth(tlat, tlon).reshape(shape)
        error = np.abs(out - truth)
        # Erreur de l'interpolation linéaire : de l'ordre de h² x courbure / 8, h = 1,6° = 0,028 rad.
        assert error.max() < 2e-3 and error.mean() < 3e-4

    def test_a_constant_stays_constant_and_values_stay_between_their_neighbours(self, grid):
        lat, lon, weights = grid
        assert np.allclose(weights.apply(np.full(POINTS, 1013.25, dtype=np.float32)), 1013.25, atol=1e-3)
        rng = np.random.default_rng(1)
        noise = rng.uniform(0.0, 100.0, POINTS).astype(np.float32)  # une nébulosité au hasard
        out = weights.apply(noise)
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
        with pytest.raises(ValueError):
            grid[2].apply(np.zeros(POINTS + 1, dtype=np.float32))


def write_coordinates(path, lat, lon):
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(a, dtype=np.float32)[None, :], chunks=[1, min(4096, len(a))], name=name,
                                   compression="fpx_xor_2d") for name, a in (("lat", lat), ("lon", lon))]
    writer.close(writer.write_group("", children))


class TestPoidsGardes:
    def test_weights_are_saved_read_back_and_reused(self, tmp_path):
        lat, lon = fibonacci(3000)
        downloads = []

        def download(url, path):
            downloads.append(url)
            write_coordinates(path, lat, lon)

        first = regrille.load_or_build(str(tmp_path), "essai_native", 3000, download, step=5.0, log=lambda t: None)
        assert downloads == ["https://openmeteo.s3.us-west-2.amazonaws.com/data/essai_native/static/coordinates.om"]
        saved = os.path.join(tmp_path, "poids-essai_native-5.npz")
        assert os.path.exists(saved)
        again = regrille.load_or_build(str(tmp_path), "essai_native", 3000, download, step=5.0, log=lambda t: None)
        assert len(downloads) == 1  # relus, pas recalculés
        assert np.array_equal(first.index, again.index) and np.array_equal(first.weight, again.weight)
        assert np.array_equal(first.nearest, again.nearest) and again.shape == first.shape
        assert again.grid_hash == regrille.grid_hash(lat, lon)

    def test_weights_of_another_grid_or_a_broken_file_are_rebuilt(self, tmp_path):
        lat, lon = fibonacci(3000)
        write_coordinates(tmp_path / "coordonnees-essai_native.om", lat, lon)
        built = []
        logs = []
        regrille.load_or_build(str(tmp_path), "essai_native", 3000, lambda url, path: built.append(url), step=5.0,
                               log=logs.append)
        with pytest.raises(ValueError):  # la grille du fichier horaire a 3001 centres, les coordonnées 3000
            regrille.load_or_build(str(tmp_path), "essai_native", 3001, lambda url, path: None, step=5.0, log=logs.append)
        (tmp_path / "poids-essai_native-5.npz").write_bytes(b"abime")
        weights = regrille.load_or_build(str(tmp_path), "essai_native", 3000, lambda url, path: None, step=5.0, log=logs.append)
        assert weights.cells == 3000 and built == []  # coordonnées déjà là : rien téléchargé
        assert any("illisibles" in line for line in logs)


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

    def fetch(self, url, start, end, tries=4):
        self.requests.append((url, start, end))
        with open(self.files[url], "rb") as source:
            source.seek(start)
            return source.read(end - start)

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
        source = lecture_natif.RangeSource("https://serveur.test/heure.om", block=16384, fetch=server.fetch, size=server.size)
        values = lecture_natif.read_native(source, "grandeur_3")
        assert np.allclose(values, fields["grandeur_3"], atol=0.006)
        assert lecture_natif.read_native(source, "absente") is None
        total = server.size("https://serveur.test/heure.om")
        assert source.downloaded < total / 2  # une grandeur sur douze, plus l'en-tête et la fin du fichier
        assert all((end - start) % 16384 == 0 or end == total for _, start, end in server.requests)

    def test_a_block_is_never_downloaded_twice_even_from_several_threads(self, hour):
        server, fields, cells = hour
        reader = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, tuple(fields), block=8192,
                                            fetch=server.fetch, size=server.size)
        starts = [start for _, start, _ in server.requests]
        blocks = [b for _, start, end in server.requests for b in range(start // 8192, (end - 1) // 8192 + 1)]
        assert len(blocks) == len(set(blocks)) and len(starts) == len(set(starts))
        for name, expected in fields.items():
            assert np.allclose(reader.values(name), expected, atol=0.006)
        assert reader.downloaded == sum(end - start for _, start, end in server.requests)

    def test_the_reader_regrids_and_tells_missing_fields(self, hour):
        server, fields, cells = hour
        seen = []

        class Weights:
            def apply(self, values, method):
                seen.append((values.size, method))
                return values[:6].reshape(2, 3)

        reader = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: Weights(), ("grandeur_0",),
                                            fetch=server.fetch, size=server.size)
        grid = reader.get_child_by_name("grandeur_0").read_array((slice(None), slice(None)))
        assert grid.shape == (2, 3) and seen == [(cells, regrille.method_of("grandeur_0"))]
        with pytest.raises(ValueError):
            reader.get_child_by_name("absente")
        frame = source_icon.Frame(reader, None, None, "dwd_icon")
        assert frame.raw("absente") is None and frame.raw("grandeur_0").shape == (2, 3)

    def test_kept_blocks_are_read_back_without_network(self, hour, tmp_path):
        server, fields, cells = hour
        local = str(tmp_path / "heure.blocs.npz")
        first = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, ("grandeur_5",), local=local,
                                           fetch=server.fetch, size=server.size)
        first.close()
        assert os.path.exists(local)

        def no_network(*_):
            raise AssertionError("réseau appelé")

        again = lecture_natif.NativeReader("https://serveur.test/heure.om", lambda n: None, ("grandeur_5",), local=local,
                                           fetch=no_network, size=no_network)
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
        monkeypatch.setattr(lecture_natif, "fetch_size", server.size)
        monkeypatch.setattr(regrille, "STEP", 0.25)
        site = str(tmp_path / "site")
        weights = str(tmp_path / "poids")
        code = prepare.main([site, "--limit", "2", "--no-sea", "--no-fire", "--poids", weights,
                             "--familles", "vent,air,ciel,nuages,precipitations,soleil"])
        assert code == 0
        assert coordinates == ["https://openmeteo.s3.us-west-2.amazonaws.com/data/dwd_icon_global_native/static/coordinates.om"]
        assert os.listdir(weights) == ["coordonnees-dwd_icon_global_native.om", "poids-dwd_icon_global_native-0.25.npz"]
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
