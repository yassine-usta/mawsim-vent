"""Essais sans réseau des modèles fins (couloir A4) : les grilles des sources (grilles.py), le catalogue (modeles.py),
les grandeurs tirées des autres (source_modeles.Hour), le choix du calcul et un passage complet de prepare.py
--modeles sur un petit modèle régulier d'essai, écrit par omfiles et servi par un faux serveur."""
import datetime as dt
import json
import os

import numpy as np
import pytest
from PIL import Image

import grilles
import lecture_natif
import modeles
import outils
import prepare
import regrille
import source_modeles
from familles import ciel, nuages, precipitations, soleil, vent

pytest.importorskip("scipy")
UTC = dt.timezone.utc
quiet = lambda text: None  # noqa: E731


# Les grilles des sources


class TestGrilles:
    def test_octahedral_grid_has_the_ecmwf_counts(self):
        lat, lon = grilles.octahedral_points(4)
        # 20, 24, 28, 32 points du pôle Nord à l'équateur, puis la même chose vers le pôle Sud.
        assert lat.size == 2 * (20 + 24 + 28 + 32)
        assert lat[0] > 0 and lat[-1] < 0 and np.all(np.diff(lat) <= 0)
        assert np.count_nonzero(lat == lat[0]) == 20 and lon[0] == 0.0
        assert lon.min() >= -180.0 and lon.max() < 180.0

    def test_o1280_has_the_size_of_the_ecmwf_file(self):
        lat, _ = grilles.octahedral_points(1280)
        assert lat.size == 6_599_680  # (1, 6599680) dans les fichiers de ecmwf_ifs

    def test_gaussian_grid_goes_south_to_north_from_minus_180(self):
        lat, lon = grilles.gaussian_points(8, 16)
        assert lat.size == 128 and lat[0] < 0 < lat[-1] and lon[0] == -180.0 and lon[15] == pytest.approx(157.5)

    def test_regular_grid_matches_the_open_meteo_bounds(self):
        lat, lon = grilles.regular_points(grilles.Source("reguliere", (761, 761), 33.7, 48.9, 3.0, 22.0))
        assert (lat[0], lon[0]) == (33.7, 3.0)
        assert lat[-1] == pytest.approx(48.9) and lon[-1] == pytest.approx(22.0)
        assert lat[761] == pytest.approx(33.72) and lon[1] == pytest.approx(3.025)

    def test_native_grid_needs_its_coordinates(self):
        source = grilles.Source("icosaedrique", (1, 3))
        coordinates = lambda: (np.zeros(3), np.zeros(3))  # noqa: E731
        assert grilles.source_points(source, coordinates)[0].size == 3
        with pytest.raises(grilles.GridError):
            grilles.source_points(grilles.Source("icosaedrique", (1, 4)), coordinates)


class TestFenetres:
    def test_global_window_is_periodic(self):
        window = grilles.window_for(0.25, 45.0, None)
        assert (window.rows, window.cols, window.is_global) == (721, 1440, True)

    def test_regional_window_covers_the_tiles_of_its_coarsest_level(self):
        window = grilles.window_for(1 / 48, 11.25, (33.7, 48.9, 3.0, 22.0))
        # Tuiles de 11,25° : lignes 10 à 12 (22,5° N à 56,25° N), colonnes 16 et 17 (0° à 22,5° E).
        assert grilles.tiles_for(11.25, (33.7, 48.9, 3.0, 22.0)) == (10, 12, 16, 17)
        assert (window.row, window.rows, window.col, window.cols) == (10 * 540, 3 * 540 + 1, 16 * 540, 2 * 540 + 1)
        assert window.latitudes()[0] == pytest.approx(22.5) and window.longitudes()[-1] == pytest.approx(22.5)
        assert not window.is_global

    def test_a_zone_on_a_tile_border_does_not_take_the_next_tile(self):
        assert grilles.tiles_for(45.0, (0.0, 45.0, 0.0, 45.0)) == (2, 2, 4, 4)

    @pytest.mark.parametrize("key", list(modeles.MODELS))
    def test_every_level_of_every_model_lies_in_its_window(self, key):
        model = modeles.MODELS[key]
        window = model.window()
        for level in model.levels:
            factor = modeles.LEVELS[level] / window.step
            assert factor == pytest.approx(round(factor)) and round(factor) >= 1
            factor = round(factor)
            assert window.row % factor == 0 and window.col % factor == 0
            first_row, last_row, first_col, last_col = model.tiles(level)
            height = (window.rows - 1) // factor + 1
            width = window.cols // factor + 1 if window.is_global else (window.cols - 1) // factor + 1
            assert first_row * 180 - window.row // factor >= 0
            assert (last_row + 1) * 180 - window.row // factor <= height - 1
            assert first_col * 180 - window.col // factor >= 0
            assert (last_col + 1) * 180 - window.col // factor <= width - 1


class TestPlusProcheVoisin:
    def source(self):
        return grilles.Source("reguliere", (41, 61), 30.0, 40.0, 0.0, 15.0)

    def test_each_point_takes_the_value_of_the_nearest_cell(self, tmp_path):
        source = self.source()
        lat, lon = grilles.regular_points(source)
        window = grilles.Window(0.125, 960, 81, 1440, 121)  # 30° à 40° N, 0° à 15° E
        nearest = grilles.load_or_build(str(tmp_path), "essai", source, window, log=quiet)
        field = nearest.apply(lat * 1000.0 + lon, regrille.NEAREST)
        expected = np.round(window.latitudes() * 4)[:, None] / 4 * 1000.0 + np.round(window.longitudes() * 4)[None, :] / 4
        # À mi-chemin de deux cellules, l'une ou l'autre : on ne compare que les points qui ne sont pas à égalité.
        clear = (np.abs(window.latitudes() * 4 % 1 - 0.5) > 1e-6)[:, None] & (np.abs(window.longitudes() * 4 % 1 - 0.5) > 1e-6)[None, :]
        assert np.allclose(field[clear], expected[clear], atol=1e-3)
        assert nearest.covered(20.0).all()

    def test_kept_indices_are_read_back_and_checked(self, tmp_path):
        source = self.source()
        window = grilles.Window(0.25, 480, 41, 720, 61)
        logs = []
        first = grilles.load_or_build(str(tmp_path), "essai", source, window, log=logs.append)
        again = grilles.load_or_build(str(tmp_path), "essai", source, window, log=logs.append)
        assert np.array_equal(first.index, again.index) and "relus" in logs[-1]
        other = grilles.Window(0.25, 480, 41, 720, 62)
        grilles.load_or_build(str(tmp_path), "essai", source, other, log=logs.append)
        assert "calculés" in logs[-1]
        with pytest.raises(grilles.GridError):
            first.apply(np.zeros(10))

    def test_outside_the_domain_the_border_is_carried_and_measured(self, tmp_path):
        source = self.source()
        window = grilles.Window(0.25, 400, 81, 720, 61)  # 10° à 30° N : la moitié sud hors du domaine
        nearest = grilles.load_or_build(str(tmp_path), "essai", source, window, log=quiet)
        lat, _ = grilles.regular_points(source)
        field = nearest.apply(lat)
        assert np.allclose(field[:40], 30.0) and field[-1, 0] == pytest.approx(30.0)
        covered = nearest.covered(20.0)
        assert not covered[:39].any() and covered[-1].all()
        zone = grilles.inner_zone(covered, window, (10.0, 30.0, 0.0, 15.0))
        assert zone[0] == pytest.approx(30.0) and zone[3] == pytest.approx(15.0)

    def test_inner_zone_trims_the_worst_side_first(self):
        window = grilles.Window(1.0, 90, 11, 180, 11)  # 0° à 10° N, 0° à 10° E
        covered = np.ones((11, 11), dtype=bool)
        covered[:, :3] = False  # l'ouest hors du domaine
        covered[10, 5] = False  # un point au nord
        assert grilles.inner_zone(covered, window, (0.0, 10.0, 0.0, 10.0)) == (0.0, 9.0, 3.0, 10.0)


class TestCoarsen:
    def test_regional_grid_is_averaged_with_its_borders_carried(self):
        field = np.arange(25, dtype=np.float32).reshape(5, 5)
        wide = grilles.coarsen(field, 2)
        assert wide.shape == (3, 3)
        assert wide[1, 1] == pytest.approx(field[1:4, 1:4].mean())
        assert grilles.coarsen(field, 2, peak=True)[1, 1] == 18.0

    def test_global_grid_goes_through_the_icon_coarsening(self):
        field = np.random.default_rng(1).random((9, 16)).astype(np.float32)
        assert np.array_equal(grilles.coarsen(field, 2, periodic=True), outils.coarser(field, 2))

    def test_factor_one_is_the_field_itself(self):
        field = np.ones((3, 3))
        assert grilles.coarsen(field, 1) is field


# Le catalogue


class TestCatalogue:
    def test_level_ids_mean_the_same_step_everywhere(self):
        assert [modeles.LEVELS[i] for i in range(3)] == list(outils.LEVELS)
        assert modeles.LEVELS[3] == pytest.approx(1 / 12)  # celui de la mer, du feu et des vagues

    def test_models_are_chosen_by_name(self):
        assert [m.key for m in modeles.choose("icon2i,ifs")] == ["ifs", "icon2i"]
        assert len(modeles.choose("tous")) == len(modeles.MODELS) and modeles.choose(None) == []
        with pytest.raises(SystemExit):
            modeles.choose("ifs,inconnu")

    def test_hours_are_hourly_for_two_days_then_three_hourly(self):
        run = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        valid = [run + dt.timedelta(hours=h) for h in list(range(0, 91)) + list(range(93, 145, 3)) + list(range(150, 361, 6))]
        kept = modeles.wanted_times(run, valid)
        hours = [round((t - run).total_seconds() / 3600) for t in kept]
        assert hours[:49] == list(range(49)) and hours[49:52] == [51, 54, 57] and hours[-1] == 180
        assert 150 in hours and 153 not in hours and len(kept) == 87

    def test_steps_follow_the_files_of_the_run(self):
        run = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        valid = [run + dt.timedelta(hours=h) for h in (0, 1, 2, 5, 11)]
        assert list(modeles.steps(valid).values()) == [1, 1, 3, 6] and valid[0] not in modeles.steps(valid)

    def test_server_listing_gives_the_hours_of_an_older_run(self):
        run = dt.datetime(2026, 12, 2, 6, tzinfo=UTC)
        text = ("<Key>data_spatial/x/2026/12/02/0600Z/2026-12-02T0700.om</Key>"
                "<Key>data_spatial/x/2026/12/02/0600Z/2026-12-02T0600.om</Key><Key>data_spatial/x/meta.json</Key>")
        asked = []
        times = modeles.listed_times("x", run, lambda url: asked.append(url) or text)
        assert times == [run, run + dt.timedelta(hours=1)]
        assert asked[0].endswith("prefix=data_spatial/x/2026/12/02/0600Z/")

    def test_ifs_fine_level_stays_under_the_worker_guard(self):
        model = modeles.MODELS["ifs"]
        first_row, last_row, first_col, last_col = model.tiles(3)
        assert (last_row - first_row + 1) * (last_col - first_col + 1) * 87 <= 15_000


# Les grandeurs tirées des autres


class FakeChild:
    def __init__(self, value):
        self.value = value

    def read_array(self, _):
        return self.value


class FakeFile:
    def __init__(self, fields):
        self.fields = fields
        self.closed = False

    def get_child_by_name(self, name):
        if name not in self.fields:
            raise ValueError(name)
        return FakeChild(np.asarray(self.fields[name], dtype=np.float32))

    def close(self):
        self.closed = True


def hour(**fields):
    reader = FakeFile(fields)
    return source_modeles.Hour([(reader, set(fields))], tuple(fields))


class TestGrandeurs:
    def test_wind_components_from_speed_and_direction(self):
        h = hour(wind_speed_10m=[10.0, 10.0], wind_direction_10m=[0.0, 270.0])
        assert np.allclose(h.get("u"), [0.0, 10.0], atol=1e-5)  # du nord : vers le sud ; de l'ouest : vers l'est
        assert np.allclose(h.get("v"), [-10.0, 0.0], atol=1e-5)

    def test_components_are_preferred_when_present(self):
        h = hour(wind_u_component_10m=[1.0], wind_v_component_10m=[2.0], wind_speed_10m=[9.0], wind_direction_10m=[0.0])
        assert h.get("u")[0] == 1.0 and h.get("v")[0] == 2.0

    def test_liquid_is_total_minus_snow_without_rain(self):
        assert np.allclose(hour(precipitation=[3.0, 1.0], snowfall_water_equivalent=[1.0, 2.0]).get("liquid"), [2.0, 0.0])
        assert np.allclose(hour(precipitation=[3.0], rain=[1.0], showers=[0.5]).get("liquid"), [1.5])
        assert hour(rain=[1.0]).get("liquid") is None

    def test_direct_and_diffuse_from_the_global_radiation(self):
        assert np.allclose(hour(shortwave_radiation=[500.0], direct_radiation=[350.0]).get("diffuse"), [150.0])
        assert np.allclose(hour(shortwave_radiation=[500.0], diffuse_radiation=[120.0]).get("direct"), [380.0])
        assert hour(shortwave_radiation=[500.0]).get("direct") is None

    def test_pressure_in_pascals_is_brought_to_hectopascals(self):
        assert np.allclose(hour(pressure_msl=[101300.0, 99000.0]).get("pressure_msl"), [1013.0, 990.0])
        assert np.allclose(hour(pressure_msl=[1013.0, 990.0]).get("pressure_msl"), [1013.0, 990.0])

    def test_a_missing_field_is_none_and_readers_are_closed(self):
        h = hour(temperature_2m=[1.0])
        assert h.get("pressure_msl") is None
        h.close()
        assert h.readers[0][0].closed

    def test_height_fields_mark_the_sea(self):
        elevation, sea = source_modeles.height_fields(np.array([-999.0, -24.0, 1500.0], dtype=np.float32))
        assert elevation.tolist() == [0.0, -24.0, 1500.0] and sea.tolist() == [1.0, 0.0, 0.0]
        high, low, blue = source_modeles.height_channels(elevation, sea)
        steps = high.astype(int) * 256 + low
        assert (-500.0 + steps * 0.5).tolist() == [0.0, -24.0, 1500.0] and blue.tolist() == [255, 0, 0]

    def test_needed_reads_only_what_the_dataset_has(self):
        names = source_modeles.needed(modeles.MODELS["icon2i"], ("wind_speed_10m", "wind_direction_10m", "temperature_2m",
                                                                  "shortwave_radiation", "weather_code"))
        assert names == ("shortwave_radiation", "temperature_2m", "wind_direction_10m", "wind_speed_10m")
        gfs = source_modeles.needed(modeles.MODELS["gfs"], ("wind_u_component_10m", "wind_v_component_10m",
                                                             "wind_speed_10m", "wind_gusts_10m", "pressure_msl"),
                                    complement=("wind_gusts_10m", "pressure_msl"))
        assert gfs == ("wind_u_component_10m", "wind_v_component_10m")


# Le choix du calcul


class FakeTools:
    SOURCE = outils.SOURCE
    parse_time = staticmethod(outils.parse_time)

    def __init__(self, latest):
        self.latest = latest

    def fetch_json(self, url, timeout=60):
        return self.latest[url.split("/")[-2]]


def latest(run, hours=3, completed=True):
    start = outils.parse_time(run)
    return {"completed": completed, "reference_time": run, "last_modified_time": run, "variables": ["temperature_2m"],
            "valid_times": [f"{start + dt.timedelta(hours=h):%Y-%m-%dT%H:%MZ}" for h in range(hours)]}


class TestCalcul:
    def test_the_last_complete_run(self):
        calcul = source_modeles.find_run(modeles.MODELS["arpege"],
                                         FakeTools({"meteofrance_arpege_europe": latest("2026-12-02T12:00Z")}))
        assert calcul.run == dt.datetime(2026, 12, 2, 12, tzinfo=UTC) and len(calcul.times) == 3 and calcul.latest
        assert source_modeles.find_run(modeles.MODELS["arpege"], FakeTools(
            {"meteofrance_arpege_europe": latest("2026-12-02T12:00Z", completed=False)})) is None

    def test_icon_eu_takes_its_last_main_run(self, monkeypatch):
        asked = []
        monkeypatch.setattr(modeles, "listed_times", lambda dataset, run, fetch=None: asked.append(run) or [run])
        calcul = source_modeles.find_run(modeles.MODELS["iconeu"], FakeTools({"dwd_icon_eu_native": latest("2026-12-02T15:00Z")}))
        assert calcul.run == dt.datetime(2026, 12, 2, 12, tzinfo=UTC) and asked == [calcul.run] and calcul.latest == {}

    def test_gfs_waits_for_its_complement(self, monkeypatch):
        monkeypatch.setattr(modeles, "listed_times", lambda dataset, run, fetch=None: [run])
        tools = FakeTools({"ncep_gfs013": latest("2026-12-02T12:00Z"),
                           "ncep_gfs025": latest("2026-12-02T12:00Z", completed=False)})
        assert source_modeles.find_run(modeles.MODELS["gfs"], tools).run == dt.datetime(2026, 12, 2, 6, tzinfo=UTC)
        tools.latest["ncep_gfs025"] = latest("2026-12-02T12:00Z")
        assert source_modeles.find_run(modeles.MODELS["gfs"], tools).run == dt.datetime(2026, 12, 2, 12, tzinfo=UTC)


# Un passage complet sur un petit modèle d'essai

omfiles = pytest.importorskip("omfiles")
needs_writer = pytest.mark.skipif(getattr(omfiles, "OmFileWriter", None) is None, reason="omfiles n'est pas installé")

ESSAI = modeles.Modele(
    "essai", "essai_reg", "Essai 0,25°", 25.0, grilles.Source("reguliere", (41, 61), 30.0, 40.0, 0.0, 15.0),
    levels=(1, 2), zone=(30.0, 40.0, 0.0, 15.0), attribution="Open-Meteo (CC BY 4.0), essai")
RUN = "2026-12-02T12:00Z"


def write_hour_file(path, fields, shape):
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(values, dtype=np.float32).reshape(shape), chunks=[16, 16],
                                   scale_factor=100.0, name=name) for name, values in fields.items()]
    writer.close(writer.write_group("", children))


def write_hsurf(path, values, shape):
    """Un HSURF.om d'essai, rangé comme celui d'Open-Meteo : la racine est le tableau."""
    writer = omfiles.OmFileWriter.at_path(str(path))
    root = writer.write_array(np.asarray(values, dtype=np.float32).reshape(shape), chunks=[16, 16], scale_factor=1.0,
                              name="")
    writer.close(root)


class Server:
    def __init__(self, files):
        self.files = files

    def fetch(self, url, start, end, tries=4):
        with open(self.files[url], "rb") as source:
            source.seek(start)
            return source.read(end - start)

    def tail(self, url, length, tries=4):
        total = os.path.getsize(self.files[url])
        with open(self.files[url], "rb") as source:
            source.seek(max(0, total - length))
            return source.read(), total


@needs_writer
class TestPassage:
    def site(self, tmp_path, monkeypatch, extra_args=()):
        lat, lon = grilles.regular_points(ESSAI.source)
        run = outils.parse_time(RUN)
        files = {}
        for h in range(3):
            fields = {"wind_speed_10m": 5.0 + (lat - 30.0), "wind_direction_10m": np.full(lat.size, 270.0),
                      "wind_gusts_10m": 12.0 + 0 * lat, "temperature_2m": lon, "cloud_cover": np.full(lat.size, 40.0),
                      "pressure_msl": 1000.0 + lat, "cloud_cover_low": np.full(lat.size, 10.0),
                      "cloud_cover_mid": np.full(lat.size, 20.0), "cloud_cover_high": np.full(lat.size, 30.0)}
            if h:  # l'heure du calcul n'a ni cumuls ni rayonnement
                fields.update({"precipitation": np.full(lat.size, 2.0), "snowfall_water_equivalent": np.full(lat.size, 0.5),
                               "shortwave_radiation": np.full(lat.size, 300.0),
                               "direct_radiation": np.full(lat.size, 200.0)})
            path = tmp_path / f"essai-{h}.om"
            write_hour_file(path, fields, ESSAI.source.shape)
            files[outils.source_url("essai_reg", run, run + dt.timedelta(hours=h))] = str(path)
        server = Server(files)
        info = latest(RUN)
        info["variables"] = ["wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "temperature_2m", "cloud_cover",
                             "pressure_msl", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high", "precipitation",
                             "snowfall_water_equivalent", "shortwave_radiation", "direct_radiation"]
        downloads = []

        def download(url, path, tries=4):
            downloads.append(url)
            if url != source_modeles.HSURF.format(dataset="essai_reg"):
                raise OSError(f"hors ligne : {url}")  # ICON mondial : son altitude est laissée
            # La moitié sud (30 à 35° N) en mer, puis 100 m par degré au-delà de 35° N.
            write_hsurf(path, np.where(lat < 35.0, -999.0, (lat - 35.0) * 100.0), ESSAI.source.shape)

        monkeypatch.setattr(outils, "download", download)
        monkeypatch.setattr(outils, "fetch_json", lambda url, timeout=60: info)
        monkeypatch.setattr(lecture_natif, "fetch_range", server.fetch)
        monkeypatch.setattr(lecture_natif, "fetch_tail", server.tail)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        site = str(tmp_path / "site")
        code = prepare.main([site, "--modeles", "essai", "--seulement-modeles", "--poids", str(tmp_path / "poids"),
                             "--received", "2026-12-02T15:00Z", *extra_args])
        assert code == 0
        with open(os.path.join(site, "modeles.json"), encoding="utf-8") as source:
            self.downloads = downloads
            return site, json.load(source)

    def test_entry_has_its_own_run_zone_levels_and_layers(self, tmp_path, monkeypatch):
        site, index = self.site(tmp_path, monkeypatch)
        entry = index["models"]["essai"]
        assert entry["run"] == RUN and entry["received"] == "2026-12-02T15:00Z" and entry["source_modified"] == RUN
        assert entry["zone"] == {"south": 30.0, "north": 40.0, "west": 0.0, "east": 15.0}
        assert entry["levels"] == [1, 2] and entry["grid"] == "reguliere"
        layers = entry["layers"]
        assert set(layers) == {"wind", "air", "sky", "clouds", "precipitation", "sun"}
        wind = layers["wind"]
        assert wind["encoding"]["kind"] == "sqrt" and wind["model"] == "essai_reg" and wind["run"] == RUN
        assert wind["path"] == "essai/t/{time}/{level}/{row}-{col}.png"
        assert [(lv["id"], lv["first_row"], lv["first_col"]) for lv in wind["levels"]] == [(1, 1, 2), (2, 2, 4)]
        assert len(wind["times"]) == 3 and len(layers["precipitation"]["times"]) == 2 and len(layers["sun"]["times"]) == 2
        # Mêmes clés que la famille d'ICON : l'app décode les tuiles d'un modèle comme celles d'ICON mondial.
        sky = ciel.entry(prepare.Contexte(out="", work="", run=outils.parse_time(RUN), received=outils.parse_time(RUN)), [])
        assert set(sky) <= set(layers["sky"]) | {"model"}
        for name, module in (("clouds", nuages), ("precipitation", precipitations), ("sun", soleil)):
            assert layers[name]["moment"] == module.entry(prepare.Contexte(out="", work="", run=outils.parse_time(RUN),
                                                                           received=outils.parse_time(RUN)), [])["moment"]
        assert not os.path.exists(os.path.join(site, "index.json"))

    def test_tiles_hold_the_values_of_the_nearest_cells(self, tmp_path, monkeypatch):
        site, _ = self.site(tmp_path, monkeypatch)
        for folder in ("t", "a", "s", "n", "p", "r"):
            hours = sorted(os.listdir(os.path.join(site, "essai", folder)))
            assert len(hours) == (2 if folder in "pr" else 3)
            assert sorted(os.listdir(os.path.join(site, "essai", folder, hours[-1], "2"))) == ["2-4.png"]
            assert sorted(os.listdir(os.path.join(site, "essai", folder, hours[-1], "1"))) == ["1-2.png"]
        stamp = "2026120213"
        # Tuile 2-4 du niveau 2 : 0° à 45° N, 0° à 45° E, au quart de degré ; le point (35° N, 10° E).
        wind = np.asarray(Image.open(os.path.join(site, "essai", "t", stamp, "2", "2-4.png")))[::-1]
        pixel = wind[140, 40].astype(float)
        x = (pixel[0] - 127.5) / 127.5
        assert np.sign(x) * x * x * vent.U_MAX == pytest.approx(10.0, abs=0.3)  # vent d'ouest de 5 + 5 m/s
        assert abs(pixel[1] - 127.5) <= 1
        air = np.asarray(Image.open(os.path.join(site, "essai", "a", stamp, "2", "2-4.png")))[::-1][140, 40].astype(int)
        assert -90.0 + (air[0] * 256 + air[1]) * 0.1 == pytest.approx(10.0, abs=0.06)
        sky = np.asarray(Image.open(os.path.join(site, "essai", "s", stamp, "2", "2-4.png")))[::-1][140, 40].astype(int)
        assert 850.0 + (sky[0] * 256 + sky[1]) * 0.1 == pytest.approx(1035.0, abs=0.06)
        # Hors du domaine (10° N), le bord sud est prolongé.
        assert 850.0 + (lambda p: p[0] * 256 + p[1])(
            np.asarray(Image.open(os.path.join(site, "essai", "s", stamp, "2", "2-4.png")))[::-1][40, 40].astype(int)) * 0.1 \
            == pytest.approx(1030.0, abs=0.06)
        rain = np.asarray(Image.open(os.path.join(site, "essai", "p", stamp, "2", "2-4.png")))[::-1][140, 40].astype(float)
        assert (rain[0] / 255) ** 2 * precipitations.RATE_MAX == pytest.approx(1.5, abs=0.1)  # 2 mm moins 0,5 de neige
        assert (rain[1] / 255) ** 2 * precipitations.RATE_MAX == pytest.approx(0.5, abs=0.1)
        sun = np.asarray(Image.open(os.path.join(site, "essai", "r", stamp, "2", "2-4.png")))[::-1][140, 40].astype(float)
        assert sun[0] * soleil.RADIATION_QUANTUM == pytest.approx(300.0, abs=5.0)  # direct 200 + diffus 100

    def test_model_height_and_sea_share(self, tmp_path, monkeypatch):
        site, index = self.site(tmp_path, monkeypatch)
        height = index["models"]["essai"]["height"]
        assert height["path"] == "essai/h/{level}/{row}-{col}.png" and height["dataset"] == "essai_reg"
        assert height["height"]["low"] == source_modeles.HEIGHT_LOW and [lv["id"] for lv in height["levels"]] == [1, 2]
        assert "height" not in index  # l'altitude d'ICON mondial n'a pu être téléchargée : laissée, sans rien retenir
        tile = np.asarray(Image.open(os.path.join(site, "essai", "h", "2", "2-4.png")))[::-1].astype(int)
        land, sea = tile[152, 40], tile[128, 40]  # 38° N (300 m) et 32° N (mer)
        assert -500.0 + (land[0] * 256 + land[1]) * 0.5 == pytest.approx(300.0) and land[2] == 0
        assert -500.0 + (sea[0] * 256 + sea[1]) * 0.5 == 0.0 and sea[2] == 255
        coarse = np.asarray(Image.open(os.path.join(site, "essai", "h", "1", "1-2.png")))[::-1].astype(int)
        assert 0 < coarse[70, 20, 2] < 255  # 35° N au demi-degré : la côte, une part de mer entre les deux
        # Un second passage relit l'altitude gardée sans la retélécharger.
        first = self.downloads.count(source_modeles.HSURF.format(dataset="essai_reg"))
        self.site(tmp_path, monkeypatch)
        assert first == 1 and self.downloads.count(source_modeles.HSURF.format(dataset="essai_reg")) == 0

    def test_a_failing_model_leaves_the_others(self, tmp_path, monkeypatch):
        monkeypatch.setattr(outils, "fetch_json", lambda url, timeout=60: (_ for _ in ()).throw(OSError("hors ligne")))
        logs = []
        ctx = prepare.Contexte(out=str(tmp_path), work=str(tmp_path))
        assert source_modeles.prepare_models(ctx, [ESSAI], log=logs.append) == {}
        assert "laissé" in logs[-1]
