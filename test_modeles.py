"""Essais sans réseau des modèles fins (couloir A4) : les grilles des sources (grilles.py), le catalogue (modeles.py),
les grandeurs tirées des autres (source_modeles.Hour), le choix du calcul, le seuil d'un passage, et des passages complets
de prepare.py --modeles sur de petits modèles d'essai (régulier, mondial, icosaédrique, avec complément, calcul court
complété par le précédent), écrits par omfiles et servis par un faux serveur."""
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
import source_icon
import source_modeles
from familles import ciel, nuages, precipitations, soleil, vent

pytest.importorskip("scipy")
UTC = dt.timezone.utc
quiet = lambda text: None  # noqa: E731
RUN = "2026-12-02T12:00Z"
NOW = outils.parse_time(RUN) + dt.timedelta(hours=1)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    """L'heure du passage : une heure après le calcul d'essai (la fraîcheur et les heures à venir se jugent par elle)."""
    monkeypatch.setattr(source_modeles, "utcnow", lambda: NOW)
    monkeypatch.setattr(regrille, "fetch_tag", lambda url, tries=3: "")


def hours_after(run, *spans):
    """Les heures d'un calcul : spans = (début, fin comprise, pas), en heures après [run]."""
    return [run + dt.timedelta(hours=h) for first, last, step in spans for h in range(first, last + 1, step)]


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
        assert np.array_equal(first.index, again.index) and "relus" in logs[-1] and first.fresh and not again.fresh
        other = grilles.Window(0.25, 480, 41, 720, 62)
        grilles.load_or_build(str(tmp_path), "essai", source, other, log=logs.append)
        assert "calculés" in logs[-1]
        with pytest.raises(grilles.GridError):
            first.apply(np.zeros(10))

    def test_native_indices_follow_the_etag_and_the_grid_hash(self, tmp_path):
        """Comme les poids d'ICON (regrille.py) : un ETag changé fait relire les coordonnées ; mêmes centres, indices
        gardés ; centres déplacés, indices refaits ; un ETag illisible garde les indices."""
        lat, lon = grilles.regular_points(self.source())
        source = grilles.Source("icosaedrique", (1, lat.size))
        window = grilles.Window(0.25, 480, 41, 720, 61)
        served = {"lat": lat, "lon": lon}
        asked = []

        def coordinates(refresh=False):
            asked.append(refresh)
            return served["lat"], served["lon"]

        logs = []
        first = grilles.load_or_build(str(tmp_path), "essai_natif", source, window, coordinates, logs.append, tag="v1")
        assert first.fresh and first.tag == "v1" and asked == [False]
        again = grilles.load_or_build(str(tmp_path), "essai_natif", source, window, coordinates, logs.append, tag="v1")
        assert not again.fresh and asked == [False]
        same = grilles.load_or_build(str(tmp_path), "essai_natif", source, window, coordinates, logs.append, tag="v2")
        assert "à l'identique" in logs[-1] and not same.fresh and asked == [False, True]
        assert grilles.Nearest.load(os.path.join(tmp_path, f"indices-essai_natif-{window.key()}.npz")).tag == "v2"
        served["lon"] = lon + 0.1
        moved = grilles.load_or_build(str(tmp_path), "essai_natif", source, window, coordinates, logs.append, tag="v3")
        assert "changées" in logs[-2] and moved.fresh and moved.grid_hash != first.grid_hash and moved.tag == "v3"
        kept = grilles.load_or_build(str(tmp_path), "essai_natif", source, window, coordinates, logs.append, tag="")
        assert not kept.fresh and kept.grid_hash == moved.grid_hash and len(asked) == 3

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

# Les heures de chaque calcul, telles que les donnent les latest.json et meta.json d'Open-Meteo (relevé du 2 décembre
# 2026) : ECMWF horaire jusqu'à 90 h, puis de 3 en 3 jusqu'à 144 h, puis de 6 en 6 jusqu'à 360 h (calculs de 0 et 12 h) ;
# GFS horaire jusqu'à 120 h, puis de 3 en 3 ; ARPEGE et ICON-2I horaires ; ICON-EU horaire jusqu'à 78 h, puis de 3 en 3.
NOMINAL = {
    "ifs": ((0, 90, 1), (93, 144, 3), (150, 360, 6)),
    "ifs_court": ((0, 90, 1), (93, 144, 3)),
    "gfs": ((0, 120, 1), (123, 384, 3)),
    "arpege": ((0, 102, 1),),
    "iconeu": ((0, 78, 1), (81, 120, 3)),
    "icon2i": ((0, 72, 1),),
}


def planned_hours(key):
    """Le plus d'heures qu'un passage du modèle prépare (pour ECMWF, le plus grand des calculs longs et des calculs
    courts complétés par le précédent)."""
    run = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
    counts = [len(modeles.wanted_times(run, hours_after(run, *NOMINAL[key])))]
    if key == "ifs":
        short = dt.datetime(2026, 12, 2, 6, tzinfo=UTC)
        own = modeles.wanted_times(short, hours_after(short, *NOMINAL["ifs_court"]))
        counts.append(len(own) + len(modeles.older_times(run, hours_after(run, *NOMINAL["ifs"]), own[-1])))
    return max(counts)


class TestCatalogue:
    def test_level_ids_mean_the_same_step_everywhere(self):
        assert [modeles.LEVELS[i] for i in range(3)] == list(outils.LEVELS)
        assert modeles.LEVELS[3] == pytest.approx(1 / 12)  # celui de la mer, du feu et des vagues

    def test_models_are_chosen_by_name(self):
        assert [m.key for m in modeles.choose("icon2i,ifs")] == ["ifs", "icon2i"]
        assert len(modeles.choose("tous")) == len(modeles.MODELS) and modeles.choose(None) == []
        with pytest.raises(SystemExit):
            modeles.choose("ifs,inconnu")

    def test_hours_follow_the_hourly_step_of_icon(self, monkeypatch):
        run = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        valid = hours_after(run, *NOMINAL["ifs"])
        monkeypatch.setattr(source_icon, "HOURLY_HOURS", 48)
        hours = [modeles.lead(run, t) for t in modeles.wanted_times(run, valid)]
        assert hours[:49] == list(range(49)) and hours[49:52] == [51, 54, 57] and hours[-1] == 180
        assert 150 in hours and 153 not in hours and len(hours) == 87
        monkeypatch.setattr(source_icon, "HOURLY_HOURS", 78)  # le pas que prépare le couloir H : lu, pas recopié
        hours = [modeles.lead(run, t) for t in modeles.wanted_times(run, valid)]
        assert hours[:79] == list(range(79)) and hours[79] == 81 and len(hours) == 107

    def test_steps_follow_the_files_of_the_run(self):
        run = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        valid = [run + dt.timedelta(hours=h) for h in (0, 1, 2, 5, 11)]
        assert list(modeles.steps(valid).values()) == [1, 1, 3, 6] and valid[0] not in modeles.steps(valid)

    def test_a_short_ecmwf_run_ends_the_week_with_the_previous_one(self):
        previous = dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        run = previous + dt.timedelta(hours=6)
        own = modeles.wanted_times(run, hours_after(run, *NOMINAL["ifs_court"]))
        older = modeles.older_times(previous, hours_after(previous, *NOMINAL["ifs"]), own[-1])
        assert modeles.lead(run, own[-1]) == 144
        assert [modeles.lead(run, t) for t in older] == [150, 156, 162, 168, 174]  # de 6 en 6, comme le calcul d'avant

    def test_runs_are_aligned_on_the_runs_the_model_takes(self):
        at = dt.datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
        assert modeles.align(modeles.MODELS["iconeu"], at).hour == 12
        assert modeles.align(modeles.MODELS["icon2i"], at.replace(hour=11)).hour == 0
        assert modeles.align(modeles.MODELS["ifs"], at.replace(hour=2)) == at.replace(hour=0)

    def test_a_run_is_stale_after_two_cycles_and_its_delay(self):
        assert modeles.stale_after(modeles.MODELS["ifs"]) == dt.timedelta(hours=19)
        assert modeles.stale_after(modeles.MODELS["icon2i"]) == dt.timedelta(hours=27)

    @pytest.mark.parametrize("key", list(modeles.MODELS))
    def test_every_worker_stays_under_the_guard_at_78_hours(self, key, monkeypatch):
        """Chaque Worker de chaque famille, au pas horaire de 78 h, avec la fin de semaine d'ECMWF : sous la garde de
        15 000 fichiers (moins _headers et empreinte.json). Le Worker du modèle (manifeste et altitude) aussi."""
        monkeypatch.setattr(source_icon, "HOURLY_HOURS", 78)
        model = modeles.MODELS[key]
        hours = planned_hours(key)
        for worker in model.worker_plan():
            assert model.worker_tiles(worker) * hours <= modeles.WORKER_FILES, (worker, hours)
        assert sum(model.worker_tiles(w) for w in model.worker_plan()) + 1 <= modeles.WORKER_FILES  # h/ et manifeste
        assert sorted(level for w in model.worker_plan() for level in w.levels if not w.rows) + sorted(
            {level for w in model.worker_plan() if w.rows for level in w.levels}) == sorted(model.levels)

    def test_the_fine_ecmwf_level_covers_europe_africa_and_the_middle_east_in_one_worker(self, monkeypatch):
        """Décision du 3 décembre : le niveau 3 d'ECMWF sur l'Europe, l'Afrique et le Moyen-Orient, bornes alignées sur
        les tuiles de 15° (la zone écrite est exactement fine_zone) ; les niveaux 0 à 2 restent mondiaux ; un seul Worker
        par famille tient au pas horaire de 78 h."""
        monkeypatch.setattr(source_icon, "HOURLY_HOURS", 78)
        model = modeles.MODELS["ifs"]
        first_row, last_row, first_col, last_col = model.tiles(3)
        assert (first_row, last_row, first_col, last_col) == (3, 10, 10, 16)
        south, north, west, east = model.fine_zone
        assert (first_row * 15.0 - 90.0, (last_row + 1) * 15.0 - 90.0, first_col * 15.0 - 180.0, (last_col + 1) * 15.0 - 180.0) == (
            south, north, west, east)
        assert south <= -35.0 and north >= 71.0 and west <= -25.0 and east >= 63.0  # Afrique australe, Cap Nord, Açores, Iran
        assert model.tiles(2) == (0, 3, 0, 7) and model.tiles(0) == (0, 0, 0, 1)  # mondiaux
        assert model.worker_plan() == (modeles.Worker("", (0, 1, 2, 3)),)
        assert planned_hours("ifs") == 107 and model.worker_tiles(model.worker_plan()[0]) * 107 == 10486

    def test_the_index_entry_is_fixed(self):
        entry = modeles.index_entry("icon2i")
        assert entry == {"kind": "model", "name": "ICON-2I 2,2 km", "dataset": "italia_meteo_arpae_icon_2i", "km": 2.2,
                         "zone": {"south": 33.7, "north": 48.9, "west": 3.0, "east": 22.0}, "margin": 0.3,
                         "latest": "manifeste.json", "source": modeles.MODELS["icon2i"].attribution}
        assert modeles.index_entry("ifs")["zone"] is None and list(modeles.index_entries()) == list(modeles.MODELS)
        assert all("modifié (regrillé)" in m.attribution for m in modeles.MODELS.values())

    def test_the_grid_is_checked_against_the_catalogue(self):
        wkt = 'GEOGCRS["WGS 84", USAGE[SCOPE["grid"], BBOX[33.7,3.0,48.9,22.0]]]'
        assert modeles.check_crs(modeles.MODELS["icon2i"].crs, wkt, "x") is None
        assert "domaine" in modeles.check_crs(modeles.MODELS["icon2i"].crs, wkt.replace("48.9", "49.5"), "x")
        assert "BBOX" in modeles.check_crs(modeles.MODELS["icon2i"].crs, 'GEOGCRS["WGS 84"]', "x")
        assert modeles.check_crs(modeles.MODELS["ifs"].crs, 'REMARK["Reduced Gaussian Grid O1280 (ECMWF)"]', "x") is None
        assert "O1280" in modeles.check_crs(modeles.MODELS["ifs"].crs, 'REMARK["Reduced Gaussian Grid O1600"]', "x")
        assert modeles.check_crs(modeles.MODELS["ifs"].crs, "", "x") is None  # pas de crs_wkt : rien à comparer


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

    def test_gusts_are_never_below_the_mean_wind(self):
        u, v = np.array([3.0, 3.0, 3.0]), np.array([4.0, 4.0, 4.0])
        assert source_modeles.gusts_of(u, v, np.array([9.0, 2.0, np.nan])).tolist() == [9.0, 5.0, 5.0]
        assert source_modeles.gusts_of(u, v, None).tolist() == [5.0, 5.0, 5.0]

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

    def test_height_fields_mark_the_water(self):
        elevation, land = source_modeles.height_fields(np.array([-999.0, -24.0, 1500.0], dtype=np.float32))
        assert elevation.tolist() == [0.0, -24.0, 1500.0] and land.tolist() == [0.0, 1.0, 1.0]
        high, low, blue = source_modeles.height_channels(elevation * land, land)
        steps = high.astype(int) * 256 + low
        assert (-500.0 + steps * 0.5).tolist() == [0.0, -24.0, 1500.0] and blue.tolist() == [255, 0, 0]
        assert source_modeles.height_encoding()["water"]["unit"].startswith("part de la maille en eau (mer et lacs)")

    def test_a_wide_cell_takes_the_height_of_its_land_only(self):
        # Une maille large à un quart d'eau, sa terre à 300 m : 300 m (pas 225), et un quart d'eau.
        high, low, blue = source_modeles.height_channels(np.array([225.0]), np.array([0.75]))
        assert -500.0 + (int(high[0]) * 256 + int(low[0])) * 0.5 == 300.0 and blue[0] == 64
        assert source_modeles.land_mean(np.array([0.0]), np.array([0.0]))[0] == 0.0  # l'eau seule

    def test_needed_reads_what_the_catalogue_expects(self):
        names = source_modeles.needed(modeles.MODELS["icon2i"], ("wind_speed_10m", "wind_direction_10m", "temperature_2m",
                                                                  "shortwave_radiation", "weather_code"))
        assert names == ("shortwave_radiation", "temperature_2m", "wind_direction_10m", "wind_speed_10m")
        gfs = source_modeles.needed(modeles.MODELS["gfs"], ("wind_u_component_10m", "wind_v_component_10m",
                                                             "wind_speed_10m", "wind_gusts_10m", "pressure_msl"),
                                    complement=("wind_gusts_10m", "pressure_msl"))
        assert gfs == ("wind_u_component_10m", "wind_v_component_10m")


# Le choix du calcul


def meta(run, hours=3, completed=True, variables=None, crs="", spans=None):
    start = outils.parse_time(run)
    valid = hours_after(start, *spans) if spans else hours_after(start, (0, hours - 1, 1))
    return {"completed": completed, "reference_time": run, "last_modified_time": run, "crs_wkt": crs,
            "variables": list(variables or ()), "valid_times": [f"{t:%Y-%m-%dT%H:%MZ}" for t in valid]}


class Serveur:
    """Les latest.json et meta.json d'Open-Meteo : {jeu: latest} et {(jeu, calcul): meta} ; un meta.json absent est une
    erreur 404."""
    SOURCE = outils.SOURCE
    parse_time = staticmethod(outils.parse_time)

    def __init__(self, latest, metas=None):
        self.latest = latest
        self.metas = metas or {}
        self.asked = []

    def fetch_json(self, url, timeout=60):
        self.asked.append(url)
        parts = url.split("/")
        if parts[-1] == "latest.json":
            return self.latest[parts[-2]]
        dataset = parts[-6]
        run = dt.datetime.strptime("".join(parts[-5:-1]), "%Y%m%d%H%MZ").replace(tzinfo=UTC)
        if (dataset, run) not in self.metas:
            raise OSError(f"404 {url}")
        return self.metas[(dataset, run)]


def expected(key):
    return modeles.MODELS[key].variables


ARPEGE_CRS = 'GEOGCRS["WGS 84", USAGE[SCOPE["grid"], BBOX[20.0,-32.0,72.0,42.0]]]'


class TestCalcul:
    def arpege(self, **changes):
        return meta(changes.pop("run", RUN), variables=changes.pop("variables", expected("arpege")), crs=ARPEGE_CRS,
                    **changes)

    def test_the_last_complete_run(self):
        choice = source_modeles.find_run(modeles.MODELS["arpege"], Serveur({"meteofrance_arpege_europe": self.arpege()}),
                                         NOW)
        assert choice.calcul.run == outils.parse_time(RUN) and len(choice.calcul.times) == 3
        assert choice.complement is None and choice.previous is None

    def test_a_run_in_progress_falls_back_on_the_previous_one_by_its_meta(self):
        previous = outils.parse_time(RUN) - dt.timedelta(hours=6)
        server = Serveur({"meteofrance_arpege_europe": self.arpege(completed=False)},
                         {("meteofrance_arpege_europe", previous): self.arpege(run="2026-12-02T06:00Z")})
        choice = source_modeles.find_run(modeles.MODELS["arpege"], server, NOW)
        assert choice.calcul.run == previous
        assert server.asked[-1].endswith("/meteofrance_arpege_europe/2026/12/02/0600Z/meta.json")
        # Le précédent pas encore écrit (ou en cours) : rien de complet.
        assert source_modeles.find_run(modeles.MODELS["arpege"], Serveur(
            {"meteofrance_arpege_europe": self.arpege(completed=False)}), NOW) is None

    def test_icon_eu_takes_its_last_main_run_by_its_meta(self):
        main = dt.datetime(2026, 12, 2, 12, tzinfo=UTC)
        server = Serveur({"dwd_icon_eu_native": meta("2026-12-02T15:00Z", variables=expected("iconeu"))},
                         {("dwd_icon_eu_native", main): meta("2026-12-02T12:00Z", hours=93, variables=expected("iconeu"),
                                                             crs='GEOGCRS["ICON Native Grid"]')})
        choice = source_modeles.find_run(modeles.MODELS["iconeu"], server, NOW)
        assert choice.calcul.run == main and len(choice.calcul.times) == 93

    def test_a_stale_run_is_refused(self):
        late = NOW + dt.timedelta(hours=17)  # le calcul de 12 h a 18 h : plus que 2 x 6 h + 5 h pour ARPEGE
        with pytest.raises(source_modeles.Fige, match="figée"):
            source_modeles.find_run(modeles.MODELS["arpege"], Serveur({"meteofrance_arpege_europe": self.arpege()}), late)
        assert source_modeles.find_run(modeles.MODELS["arpege"], Serveur({"meteofrance_arpege_europe": self.arpege()}),
                                       NOW + dt.timedelta(hours=15)) is not None  # 16 h : encore frais

    def test_a_missing_variable_or_a_moved_grid_stops_the_model(self):
        names = [n for n in expected("arpege") if n != "pressure_msl"]
        with pytest.raises(source_modeles.SourceChangee, match="pressure_msl"):
            source_modeles.find_run(modeles.MODELS["arpege"],
                                    Serveur({"meteofrance_arpege_europe": self.arpege(variables=names)}), NOW)
        moved = self.arpege()
        moved["crs_wkt"] = ARPEGE_CRS.replace("72.0", "75.0")
        with pytest.raises(source_modeles.SourceChangee, match="domaine"):
            source_modeles.find_run(modeles.MODELS["arpege"], Serveur({"meteofrance_arpege_europe": moved}), NOW)

    def gfs(self, complement):
        crs13 = 'BBOX[-89.912125,-180.0,89.912125,179.88281]'
        return Serveur({"ncep_gfs013": meta(RUN, variables=expected("gfs"), crs=crs13), "ncep_gfs025": complement})

    def test_gfs_takes_its_complement_when_it_has_the_same_run(self):
        complement = meta(RUN, variables=("wind_gusts_10m", "pressure_msl"), crs="BBOX[-90.0,-180.0,90.0,179.75]")
        choice = source_modeles.find_run(modeles.MODELS["gfs"], self.gfs(complement), NOW)
        assert choice.calcul.run == outils.parse_time(RUN) and choice.complement.run == choice.calcul.run

    def test_gfs_goes_alone_when_its_complement_is_late(self):
        logs = []
        late = meta(RUN, completed=False, variables=("wind_gusts_10m", "pressure_msl"))
        choice = source_modeles.find_run(modeles.MODELS["gfs"], self.gfs(late), NOW, logs.append)
        assert choice.calcul.run == outils.parse_time(RUN) and choice.complement is None
        assert "sans la famille du ciel" in logs[-1]
        behind = meta("2026-12-02T06:00Z", variables=("wind_gusts_10m", "pressure_msl"))
        assert source_modeles.find_run(modeles.MODELS["gfs"], self.gfs(behind), NOW).complement is None

    def test_a_short_ecmwf_run_takes_the_previous_one_for_the_end_of_the_week(self):
        run, previous = "2026-12-02T06:00Z", dt.datetime(2026, 12, 2, 0, tzinfo=UTC)
        wkt = 'REMARK["Reduced Gaussian Grid O1280 (ECMWF)"]'
        server = Serveur({"ecmwf_ifs": meta(run, variables=expected("ifs"), crs=wkt, spans=NOMINAL["ifs_court"])},
                         {("ecmwf_ifs", previous): meta("2026-12-02T00:00Z", variables=expected("ifs"), crs=wkt,
                                                        spans=NOMINAL["ifs"])})
        choice = source_modeles.find_run(modeles.MODELS["ifs"], server, outils.parse_time(run) + dt.timedelta(hours=7))
        assert choice.previous.run == previous
        planned = source_modeles.schedule(choice)
        origins = [origin for _, origin in planned]
        assert origins.count(previous) == 5 and origins[-1] == previous and planned[-1][0] - planned[-2][0] == dt.timedelta(hours=6)
        # Un calcul long (0 ou 12 h) n'en a pas besoin.
        long_run = Serveur({"ecmwf_ifs": meta("2026-12-02T00:00Z", variables=expected("ifs"), crs=wkt, spans=NOMINAL["ifs"])})
        assert source_modeles.find_run(modeles.MODELS["ifs"], long_run, previous + dt.timedelta(hours=7)).previous is None


class TestSeuil:
    run = outils.parse_time(RUN)

    def planned(self):
        return hours_after(self.run, (0, 48, 1), (51, 80, 3))  # 49 heures jusqu'à 48 h, puis 10

    def test_all_hours_to_48_and_90_percent_of_the_rest(self):
        planned = self.planned()
        done = {"vent": planned, "precipitations": planned[1:], "air": planned[:-1]}
        source_modeles.check_threshold(modeles.MODELS["arpege"], self.run, planned, done)  # rien ne manque de grave

    def test_a_missing_early_hour_or_too_few_late_ones_fail(self):
        planned = self.planned()
        with pytest.raises(source_modeles.Incomplet, match="vent"):
            source_modeles.check_threshold(modeles.MODELS["arpege"], self.run, planned, {"vent": planned[1:]})
        with pytest.raises(source_modeles.Incomplet, match="air"):
            source_modeles.check_threshold(modeles.MODELS["arpege"], self.run, planned,
                                           {"air": planned[:20] + planned[21:]})
        with pytest.raises(source_modeles.Incomplet, match="8 sur 10"):
            source_modeles.check_threshold(modeles.MODELS["arpege"], self.run, planned, {"ciel": planned[:-2]})

    def test_families_without_a_future_hour_leave_the_manifest(self):
        logs = []
        manifest = {"key": "essai", "layers": {"wind": {"times": ["2026-12-02T18:00Z"]},
                                               "sky": {"times": ["2026-12-02T12:00Z"]}, "air": {"times": []}}}
        source_modeles.future_layers(manifest, NOW, logs.append)
        assert list(manifest["layers"]) == ["wind"] and len(logs) == 2 and "sans heure à venir" in logs[0]


# Des passages complets sur de petits modèles d'essai

omfiles = pytest.importorskip("omfiles")
needs_writer = pytest.mark.skipif(getattr(omfiles, "OmFileWriter", None) is None, reason="omfiles n'est pas installé")

ESSAI_SOURCE = grilles.Source("reguliere", (41, 61), 30.0, 40.0, 0.0, 15.0)
ESSAI_CRS = 'GEOGCRS["WGS 84", USAGE[SCOPE["grid"], BBOX[30.0,0.0,40.0,15.0]]]'
ESSAI_FIELDS = ("wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "temperature_2m", "cloud_cover",
                "pressure_msl", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high", "precipitation",
                "snowfall_water_equivalent", "shortwave_radiation", "direct_radiation")
ESSAI = modeles.Modele(
    "essai", "essai_reg", "Essai 0,25°", 25.0, ESSAI_SOURCE, levels=(1, 2), every=6, delay=4, variables=ESSAI_FIELDS,
    crs=("bbox", (30.0, 0.0, 40.0, 15.0)), zone=(30.0, 40.0, 0.0, 15.0), margin=0.5,
    attribution="Open-Meteo (CC BY 4.0), essai, modifié (regrillé)")


def chunks_of(shape):
    """Morceaux de 16 x 16 pour une grille, de 1 x 1024 pour une ligne de centres natifs (comme Open-Meteo)."""
    return [1, min(1024, shape[1])] if shape[0] == 1 else [16, 16]


def write_hour_file(path, fields, shape):
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(values, dtype=np.float32).reshape(shape), chunks=chunks_of(shape),
                                   scale_factor=100.0, name=name) for name, values in fields.items()]
    writer.close(writer.write_group("", children))


def write_hsurf(path, values, shape):
    """Un HSURF.om d'essai, rangé comme celui d'Open-Meteo : la racine est le tableau."""
    writer = omfiles.OmFileWriter.at_path(str(path))
    root = writer.write_array(np.asarray(values, dtype=np.float32).reshape(shape), chunks=chunks_of(shape),
                              scale_factor=1.0, name="")
    writer.close(root)


def write_coordinates(path, lat, lon):
    writer = omfiles.OmFileWriter.at_path(str(path))
    children = [writer.write_array(np.asarray(a, dtype=np.float32)[None, :], chunks=[1, min(4096, len(a))], name=name,
                                   compression="fpx_xor_2d") for name, a in (("lat", lat), ("lon", lon))]
    writer.close(writer.write_group("", children))


def essai_fields(lat, lon, lead):
    """Les grandeurs d'une heure du modèle d'essai : l'heure du calcul n'a ni cumuls ni rayonnement."""
    fields = {"wind_speed_10m": 5.0 + (lat - 30.0), "wind_direction_10m": np.full(lat.size, 270.0),
              "wind_gusts_10m": 12.0 + 0 * lat, "temperature_2m": lon, "cloud_cover": np.full(lat.size, 40.0),
              "pressure_msl": 1000.0 + lat, "cloud_cover_low": np.full(lat.size, 10.0),
              "cloud_cover_mid": np.full(lat.size, 20.0), "cloud_cover_high": np.full(lat.size, 30.0)}
    if lead:
        fields.update({"precipitation": np.full(lat.size, 2.0), "snowfall_water_equivalent": np.full(lat.size, 0.5),
                       "shortwave_radiation": np.full(lat.size, 300.0), "direct_radiation": np.full(lat.size, 200.0)})
    return fields


class Jeu:
    """Un jeu de données d'Open-Meteo d'essai : ses calculs (meta.json), leurs fichiers horaires, son latest.json et
    son altitude (HSURF.om)."""

    def __init__(self, folder, dataset, lat, lon, shape, fields, crs, variables, height=None):
        self.folder, self.dataset, self.lat, self.lon, self.shape = folder, dataset, lat, lon, shape
        self.fields, self.crs, self.variables, self.height = fields, crs, variables, height
        self.metas, self.files, self.latest = {}, {}, None

    def add_run(self, run, leads, completed=True, latest=True, missing=()):
        start = outils.parse_time(run)
        for lead in leads:
            valid = start + dt.timedelta(hours=lead)
            if lead in missing:
                continue
            path = os.path.join(self.folder, f"{self.dataset}-{start:%Y%m%d%H}-{lead}.om")
            write_hour_file(path, self.fields(self.lat, self.lon, lead, start), self.shape)
            self.files[outils.source_url(self.dataset, start, valid)] = path
        info = {"completed": completed, "reference_time": run, "last_modified_time": run, "crs_wkt": self.crs,
                "variables": list(self.variables),
                "valid_times": [f"{start + dt.timedelta(hours=h):%Y-%m-%dT%H:%MZ}" for h in leads]}
        self.metas[start] = info
        if latest:
            self.latest = info
        return self


class Monde:
    """Le serveur d'Open-Meteo d'essai : les jeux, leurs fichiers et les téléchargements demandés."""

    def __init__(self, monkeypatch, *jeux, coordinates=None):
        self.jeux = {jeu.dataset: jeu for jeu in jeux}
        self.files = {url: path for jeu in jeux for url, path in jeu.files.items()}
        self.coordinates = coordinates or {}
        self.downloads = []
        monkeypatch.setattr(outils, "download", self.download)
        monkeypatch.setattr(outils, "fetch_json", self.fetch_json)
        monkeypatch.setattr(lecture_natif, "fetch_range", self.fetch)
        monkeypatch.setattr(lecture_natif, "fetch_tail", self.tail)
        monkeypatch.setattr(lecture_natif, "PAUSE", 0.0)

    def fetch_json(self, url, timeout=60):
        parts = url.split("/")
        if parts[-1] == "latest.json":
            return self.jeux[parts[-2]].latest
        run = dt.datetime.strptime("".join(parts[-5:-1]), "%Y%m%d%H%MZ").replace(tzinfo=UTC)
        try:
            return self.jeux[parts[-6]].metas[run]
        except KeyError:
            raise OSError(f"404 {url}") from None

    def download(self, url, path, tries=4):
        self.downloads.append(url)
        for dataset, jeu in self.jeux.items():
            if url == source_modeles.HSURF.format(dataset=dataset) and jeu.height is not None:
                return write_hsurf(path, jeu.height, jeu.shape)
            if url == regrille.STATIC.format(dataset=dataset) and dataset in self.coordinates:
                return write_coordinates(path, *self.coordinates[dataset])
        raise OSError(f"hors ligne : {url}")

    def fetch(self, url, start, end, tries=4):
        with open(self.files[url], "rb") as source:
            source.seek(start)
            return source.read(end - start)

    def tail(self, url, length, tries=4):
        total = os.path.getsize(self.files[url])
        with open(self.files[url], "rb") as source:
            source.seek(max(0, total - length))
            return source.read(), total


def essai_jeu(tmp_path, dataset="essai_reg", variables=ESSAI_FIELDS):
    lat, lon = grilles.regular_points(ESSAI_SOURCE)
    # La moitié sud (30 à 35° N) en mer, puis 100 m par degré au-delà de 35° N.
    height = np.where(lat < 35.0, -999.0, (lat - 35.0) * 100.0)
    return Jeu(str(tmp_path), dataset, lat, lon, ESSAI_SOURCE.shape, lambda la, lo, lead, run: essai_fields(la, lo, lead),
               ESSAI_CRS, variables, height)


def run_models(tmp_path, keys, *extra):
    site = str(tmp_path / "site")
    code = prepare.main([site, "--modeles", ",".join(keys), "--seulement-modeles", "--poids", str(tmp_path / "poids"),
                         "--received", "2026-12-02T15:00Z", *extra])
    return code, site


def manifest_of(site, key):
    with open(os.path.join(site, key, "manifeste.json"), encoding="utf-8") as source:
        return json.load(source)


def pixel(site, *parts):
    return np.asarray(Image.open(os.path.join(site, *parts)))[::-1].astype(float)


def decode_wind(value):
    x = (value - 127.5) / 127.5
    return np.sign(x) * x * x * vent.U_MAX


def decode_positive(value, top):
    return (value / 255.0) ** 2 * top


@needs_writer
class TestPassage:
    def site(self, tmp_path, monkeypatch, *extra):
        jeu = essai_jeu(tmp_path).add_run(RUN, range(3))
        self.monde = Monde(monkeypatch, jeu)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        code, site = run_models(tmp_path, ["essai"], *extra)
        assert code == 0
        return site, manifest_of(site, "essai")

    def test_the_manifest_has_its_own_run_zone_levels_and_layers(self, tmp_path, monkeypatch):
        site, entry = self.site(tmp_path, monkeypatch)
        assert entry["version"] == 1 and entry["kind"] == "model" and entry["key"] == "essai"
        assert entry["run"] == RUN and entry["received"] == "2026-12-02T15:00Z" and entry["source_modified"] == RUN
        assert entry["zone"] == {"south": 30.0, "north": 40.0, "west": 0.0, "east": 15.0} and entry["margin"] == 0.5
        assert entry["levels"] == [1, 2] and entry["grid"] == "reguliere" and entry["completed_from"] is None
        assert entry["complement"] is None and entry["source"].endswith("modifié (regrillé)")
        layers = entry["layers"]
        assert set(layers) == {"wind", "air", "sky", "clouds", "precipitation", "sun"}
        wind = layers["wind"]
        assert wind["encoding"]["kind"] == "sqrt" and wind["model"] == "essai_reg" and wind["run"] == RUN
        assert wind["path"] == "essai/t/{time}/{level}/{row}-{col}.png" and "gusts" not in wind
        assert [(lv["id"], lv["first_row"], lv["first_col"], lv["worker"]) for lv in wind["levels"]] == [
            (1, 1, 2, ""), (2, 2, 4, "")]
        assert len(wind["times"]) == 3 and len(layers["precipitation"]["times"]) == 2 and len(layers["sun"]["times"]) == 2
        # Mêmes clés que la famille d'ICON : l'app décode les tuiles d'un modèle comme celles d'ICON mondial.
        sky = ciel.entry(prepare.Contexte(out="", work="", run=outils.parse_time(RUN), received=outils.parse_time(RUN)), [])
        assert set(sky) <= set(layers["sky"]) | {"model"}
        for name, module in (("clouds", nuages), ("precipitation", precipitations), ("sun", soleil)):
            assert layers[name]["moment"] == module.entry(prepare.Contexte(out="", work="", run=outils.parse_time(RUN),
                                                                           received=outils.parse_time(RUN)), [])["moment"]
        assert sorted(os.listdir(site)) == ["essai"]  # ni index.json ni modeles.json : le manifeste seul

    def test_tiles_hold_the_values_of_the_nearest_cells(self, tmp_path, monkeypatch):
        site, _ = self.site(tmp_path, monkeypatch)
        for folder in ("t", "a", "s", "n", "p", "r"):
            hours = sorted(os.listdir(os.path.join(site, "essai", folder)))
            assert len(hours) == (2 if folder in "pr" else 3)
            assert sorted(os.listdir(os.path.join(site, "essai", folder, hours[-1], "2"))) == ["2-4.png"]
            assert sorted(os.listdir(os.path.join(site, "essai", folder, hours[-1], "1"))) == ["1-2.png"]
        stamp = "2026120213"
        # Tuile 2-4 du niveau 2 : 0° à 45° N, 0° à 45° E, au quart de degré ; le point (35° N, 10° E).
        wind = pixel(site, "essai", "t", stamp, "2", "2-4.png")[140, 40]
        assert decode_wind(wind[0]) == pytest.approx(10.0, abs=0.3)  # vent d'ouest de 5 + 5 m/s
        assert abs(wind[1] - 127.5) <= 1
        assert decode_positive(wind[2], vent.GUST_MAX) == pytest.approx(12.0, abs=0.3)
        air = pixel(site, "essai", "a", stamp, "2", "2-4.png")[140, 40].astype(int)
        assert -90.0 + (air[0] * 256 + air[1]) * 0.1 == pytest.approx(10.0, abs=0.06)
        sky = pixel(site, "essai", "s", stamp, "2", "2-4.png").astype(int)
        assert 850.0 + (sky[140, 40, 0] * 256 + sky[140, 40, 1]) * 0.1 == pytest.approx(1035.0, abs=0.06)
        # Hors du domaine (10° N), le bord sud est prolongé.
        assert 850.0 + (sky[40, 40, 0] * 256 + sky[40, 40, 1]) * 0.1 == pytest.approx(1030.0, abs=0.06)
        rain = pixel(site, "essai", "p", stamp, "2", "2-4.png")[140, 40]
        assert decode_positive(rain[0], precipitations.RATE_MAX) == pytest.approx(1.5, abs=0.1)  # 2 mm moins 0,5 de neige
        assert decode_positive(rain[1], precipitations.RATE_MAX) == pytest.approx(0.5, abs=0.1)
        sun = pixel(site, "essai", "r", stamp, "2", "2-4.png")[140, 40]
        assert sun[0] * soleil.RADIATION_QUANTUM == pytest.approx(300.0, abs=5.0)  # direct 200 + diffus 100

    def test_model_height_and_water_share(self, tmp_path, monkeypatch):
        site, entry = self.site(tmp_path, monkeypatch)
        height = entry["height"]
        assert height["path"] == "essai/h/{level}/{row}-{col}.png" and height["dataset"] == "essai_reg"
        assert height["height"]["low"] == source_modeles.HEIGHT_LOW and [lv["id"] for lv in height["levels"]] == [1, 2]
        assert "water" in height and "sea" not in height and height["height"]["mean"] == "terre seule"
        tile = pixel(site, "essai", "h", "2", "2-4.png").astype(int)
        land, water = tile[152, 40], tile[128, 40]  # 38° N (300 m) et 32° N (mer)
        assert -500.0 + (land[0] * 256 + land[1]) * 0.5 == pytest.approx(300.0) and land[2] == 0
        assert -500.0 + (water[0] * 256 + water[1]) * 0.5 == 0.0 and water[2] == 255
        coast = pixel(site, "essai", "h", "1", "1-2.png").astype(int)[70, 20]
        # 35° N au demi-degré : les 9 points de 34,75 à 35,25° N, dont 6 de terre (0 et 25 m) : 12,5 m, un tiers d'eau.
        assert -500.0 + (coast[0] * 256 + coast[1]) * 0.5 == pytest.approx(12.5) and coast[2] == 85
        # Un second passage relit l'altitude gardée sans la retélécharger.
        first = self.monde.downloads.count(source_modeles.HSURF.format(dataset="essai_reg"))
        self.site(tmp_path, monkeypatch)
        assert first == 1 and self.monde.downloads.count(source_modeles.HSURF.format(dataset="essai_reg")) == 0

    def test_an_incomplete_passage_fails_and_leaves_no_manifest(self, tmp_path, monkeypatch, capsys):
        jeu = essai_jeu(tmp_path).add_run(RUN, range(4), missing=(2,))  # une heure avant 48 h absente du serveur
        Monde(monkeypatch, jeu)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        code, site = run_models(tmp_path, ["essai"])
        assert code == 1 and os.listdir(site) == []
        assert "Incomplet" in capsys.readouterr().out

    def test_a_failing_model_leaves_the_others(self, tmp_path, monkeypatch, capsys):
        good = essai_jeu(tmp_path).add_run(RUN, range(3))
        broken = essai_jeu(tmp_path, "essai_bis", [n for n in ESSAI_FIELDS if n != "pressure_msl"]).add_run(RUN, range(3))
        Monde(monkeypatch, good, broken)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        monkeypatch.setitem(modeles.MODELS, "bis", __import__("dataclasses").replace(ESSAI, key="bis", dataset="essai_bis"))
        code, site = run_models(tmp_path, ["essai", "bis"])
        assert code == 1 and sorted(os.listdir(site)) == ["essai"]
        assert "SourceChangee" in capsys.readouterr().out and manifest_of(site, "essai")["run"] == RUN

    def test_a_stale_model_fails(self, tmp_path, monkeypatch, capsys):
        jeu = essai_jeu(tmp_path).add_run("2026-12-01T12:00Z", range(3))
        Monde(monkeypatch, jeu)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        code, site = run_models(tmp_path, ["essai"])
        assert code == 1 and os.listdir(site) == [] and "figée" in capsys.readouterr().out


@needs_writer
class TestPasDeTroisEtSixHeures:
    """Un calcul court (comme ceux de 6 et 18 h d'ECMWF) au pas de 1 puis 3 h, complété par le calcul d'avant au pas
    de 6 h : chaque heure garde son calcul d'origine et son propre pas, et les cumuls sont divisés par lui."""

    def test_rates_follow_the_step_of_each_hour_and_its_run(self, tmp_path, monkeypatch):
        model = __import__("dataclasses").replace(ESSAI, key="court", complete_from_previous=True)

        def fields(lat, lon, lead, run):
            values = essai_fields(lat, lon, lead)
            if lead:  # 3 mm par heure de pas : pas de 3 h, 9 mm ; pas de 6 h, 18 mm
                step = 6 if run.hour == 0 else (3 if lead == 5 else 1)
                values.update({"precipitation": np.full(lat.size, 3.0 * step), "snowfall_water_equivalent": np.zeros(lat.size)})
            return values

        jeu = essai_jeu(tmp_path)
        jeu.fields = fields
        jeu.add_run("2026-12-02T00:00Z", (0, 6, 12, 18), latest=False)
        jeu.add_run("2026-12-02T06:00Z", (0, 1, 2, 5))
        Monde(monkeypatch, jeu)
        monkeypatch.setattr(source_modeles, "utcnow", lambda: dt.datetime(2026, 12, 2, 8, tzinfo=UTC))
        monkeypatch.setitem(modeles.MODELS, "court", model)
        code, site = run_models(tmp_path, ["court"])
        assert code == 0
        entry = manifest_of(site, "court")
        assert entry["run"] == "2026-12-02T06:00Z" and entry["completed_from"] == "2026-12-02T00:00Z"
        assert entry["layers"]["wind"]["times"][-2:] == ["2026-12-02T12:00Z", "2026-12-02T18:00Z"]
        assert entry["layers"]["precipitation"]["times"] == ["2026-12-02T07:00Z", "2026-12-02T08:00Z", "2026-12-02T11:00Z",
                                                             "2026-12-02T12:00Z", "2026-12-02T18:00Z"]
        for stamp in ("2026120207", "2026120211", "2026120212", "2026120218"):
            rain = pixel(site, "court", "p", stamp, "2", "2-4.png")[140, 40]
            assert decode_positive(rain[0], precipitations.RATE_MAX) == pytest.approx(3.0, abs=0.15), stamp
        # Le soleil aussi : son rayonnement est la moyenne du pas (300 W/m² sur 3 ou 6 h restent 300 W/m²).
        assert len(entry["layers"]["sun"]["times"]) == 5


@needs_writer
class TestComplementDeGFS:
    """Un modèle à complément, comme GFS 0,13° : rafales et pression lues dans un jeu plus large du même calcul."""

    MAIN = ("wind_speed_10m", "wind_direction_10m", "temperature_2m", "cloud_cover", "cloud_cover_low", "cloud_cover_mid",
            "cloud_cover_high", "precipitation", "snowfall_water_equivalent", "shortwave_radiation", "direct_radiation")
    SOURCE = grilles.Source("reguliere", (21, 31), 30.0, 40.0, 0.0, 15.0)

    def site(self, tmp_path, monkeypatch, complement_completed):
        main = essai_jeu(tmp_path, "essai_fin", self.MAIN).add_run(RUN, range(3))
        lat, lon = grilles.regular_points(self.SOURCE)

        def coarse(la, lo, lead, run):
            # Rafales de 20 m/s à l'ouest de 7,5° E, de 1 m/s (sous le vent moyen) à l'est ; pression de 1 020 hPa.
            return {"wind_gusts_10m": np.where(lo < 7.5, 20.0, 1.0), "pressure_msl": np.full(la.size, 1020.0)}

        other = Jeu(str(tmp_path), "essai_large", lat, lon, self.SOURCE.shape, coarse,
                    'BBOX[30.0,0.0,40.0,15.0]', ("wind_gusts_10m", "pressure_msl"))
        other.add_run(RUN, range(3), completed=complement_completed)
        Monde(monkeypatch, main, other)
        model = __import__("dataclasses").replace(
            ESSAI, key="fin", dataset="essai_fin", variables=self.MAIN, sky_needs_complement=True,
            complement=("essai_large", self.SOURCE, ("wind_gusts_10m", "pressure_msl"), ("bbox", (30.0, 0.0, 40.0, 15.0))))
        monkeypatch.setitem(modeles.MODELS, "fin", model)
        code, site = run_models(tmp_path, ["fin"])
        assert code == 0
        return site, manifest_of(site, "fin")

    def test_gusts_and_pressure_come_from_the_complement(self, tmp_path, monkeypatch):
        site, entry = self.site(tmp_path, monkeypatch, True)
        assert entry["complement"] == {"dataset": "essai_large", "run": RUN} and "gusts" not in entry["layers"]["wind"]
        assert "sky" in entry["layers"]
        wind = pixel(site, "fin", "t", "2026120213", "2", "2-4.png")
        assert decode_positive(wind[140, 20, 2], vent.GUST_MAX) == pytest.approx(20.0, abs=0.4)  # 5° E
        # À 10° E, la rafale du complément (1 m/s) est sous le vent moyen (10 m/s) : le vent moyen.
        assert decode_positive(wind[140, 40, 2], vent.GUST_MAX) == pytest.approx(decode_wind(wind[140, 40, 0]), abs=0.4)
        sky = pixel(site, "fin", "s", "2026120213", "2", "2-4.png").astype(int)[140, 40]
        assert 850.0 + (sky[0] * 256 + sky[1]) * 0.1 == pytest.approx(1020.0, abs=0.06)

    def test_without_its_complement_the_model_goes_without_sky_and_known_gusts(self, tmp_path, monkeypatch):
        site, entry = self.site(tmp_path, monkeypatch, False)
        assert entry["complement"] is None and "sky" not in entry["layers"] and entry["layers"]["wind"]["gusts"] is False
        assert not os.path.exists(os.path.join(site, "fin", "s"))


@needs_writer
class TestModeleMondial:
    """Un modèle mondial de bout en bout : le tour de la Terre (la colonne du méridien 180 égale à celle du -180) et le
    niveau fin sur sa seule zone (fine_zone)."""

    def test_the_globe_wraps_and_the_fine_level_keeps_to_its_zone(self, tmp_path, monkeypatch):
        source = grilles.Source("reguliere", (181, 360), -90.0, 90.0, -180.0, 179.0)
        lat, lon = grilles.regular_points(source)

        def fields(la, lo, lead, run):
            values = essai_fields(la, lo, lead)
            values["temperature_2m"] = 10.0 * np.cos(np.radians(lo)) + la / 10.0  # doux et périodique
            return values

        jeu = Jeu(str(tmp_path), "essai_monde", lat, lon, source.shape, fields,
                  'BBOX[-90.0,-180.0,90.0,179.0]', ESSAI_FIELDS, np.full(lat.size, 100.0))
        jeu.add_run(RUN, range(2))
        Monde(monkeypatch, jeu)
        model = modeles.Modele("monde", "essai_monde", "Essai mondial", 100.0, source, levels=(0, 1), every=6, delay=4,
                               variables=ESSAI_FIELDS, crs=("bbox", (-90.0, -180.0, 90.0, 179.0)),
                               fine_zone=(0.0, 90.0, 0.0, 180.0))
        monkeypatch.setitem(modeles.MODELS, "monde", model)
        code, site = run_models(tmp_path, ["monde"])
        assert code == 0
        entry = manifest_of(site, "monde")
        assert entry["zone"] is None
        levels = {lv["id"]: lv for lv in entry["layers"]["air"]["levels"]}
        assert (levels[0]["first_col"], levels[0]["last_col"]) == (0, 1)
        assert (levels[1]["first_row"], levels[1]["last_row"], levels[1]["first_col"], levels[1]["last_col"]) == (1, 1, 2, 3)
        stamp = "2026120212"
        assert sorted(os.listdir(os.path.join(site, "monde", "a", stamp, "1"))) == ["1-2.png", "1-3.png"]
        assert sorted(os.listdir(os.path.join(site, "monde", "a", stamp, "0"))) == ["0-0.png", "0-1.png"]
        west = pixel(site, "monde", "a", stamp, "0", "0-0.png").astype(int)
        east = pixel(site, "monde", "a", stamp, "0", "0-1.png").astype(int)
        # La dernière colonne (180° E) de la tuile est égale à la première (180° O) de l'autre, ligne par ligne.
        assert np.array_equal(east[:, -1], west[:, 0]) and np.array_equal(west[:, -1], east[:, 0])
        # Au niveau fin, 90° à 180° E : la valeur à (45° N, 135° E) est celle du champ.
        fine = pixel(site, "monde", "a", stamp, "1", "1-3.png").astype(int)[90, 90]
        assert -90.0 + (fine[0] * 256 + fine[1]) * 0.1 == pytest.approx(10.0 * np.cos(np.radians(135.0)) + 4.5, abs=0.1)


    def test_two_windows_keep_the_fine_level_and_read_each_hour_once(self, tmp_path, monkeypatch):
        """Deux fenêtres (modeles.Modele.windows) : le niveau fin identique, octet pour octet, à celui d'une seule fenêtre
        mondiale ; chaque heure lue une seule fois (mêmes octets téléchargés) ; les niveaux larges regrillés sur leur
        propre fenêtre (au plus proche voisin, plus des moyennes de la fenêtre fine)."""
        source = grilles.Source("reguliere", (361, 720), -90.0, 90.0, -180.0, 179.5)
        lat, lon = grilles.regular_points(source)

        def fields(la, lo, lead, run):
            values = essai_fields(la, lo, lead)
            values["temperature_2m"] = 10.0 * np.cos(np.radians(3 * lo)) + la / 10.0
            return values

        model = modeles.Modele("monde", "essai_monde", "Essai mondial", 50.0, source, levels=(0, 1), every=6, delay=4,
                               variables=ESSAI_FIELDS, crs=("bbox", (-90.0, -180.0, 90.0, 179.5)),
                               fine_zone=(0.0, 90.0, 0.0, 180.0))
        assert model.split and [w.step for _, w in model.windows()] == [1.0, 0.5]
        sites, read = {}, {}
        original = lecture_natif.read_native
        for split in (True, False):
            calls = []
            monkeypatch.setattr(lecture_natif, "read_native", lambda *a, calls=calls: calls.append(a[1]) or original(*a))
            folder = tmp_path / ("deux" if split else "une")
            folder.mkdir()
            jeu = Jeu(str(folder), "essai_monde", lat, lon, source.shape, fields, 'BBOX[-90.0,-180.0,90.0,179.5]',
                      ESSAI_FIELDS, np.full(lat.size, 100.0))
            jeu.add_run(RUN, range(2))
            Monde(monkeypatch, jeu)
            monkeypatch.setitem(modeles.MODELS, "monde", model)
            if not split:
                monkeypatch.setattr(modeles.Modele, "split", property(lambda self: False))
            code, site = run_models(folder, ["monde"])
            assert code == 0
            sites[split] = site
            read[split] = sorted(calls)
        assert read[True] == read[False] and read[True]  # chaque grandeur de chaque heure lue une fois
        stamp = "2026120212"
        for family in ("t", "a", "s", "n", "h"):
            fine = sorted(os.listdir(os.path.join(sites[True], "monde", family, stamp, "1") if family != "h"
                                     else os.path.join(sites[True], "monde", "h", "1")))
            assert fine == ["1-2.png", "1-3.png"], family
            for name in fine:
                parts = (family, stamp, "1", name) if family != "h" else ("h", "1", name)
                with open(os.path.join(sites[True], "monde", *parts), "rb") as a_file, \
                        open(os.path.join(sites[False], "monde", *parts), "rb") as b_file:
                    assert a_file.read() == b_file.read(), (family, name)
        # Les niveaux larges existent et restent proches (plus proche voisin au lieu de moyennes de quatre points).
        coarse = pixel(sites[True], "monde", "a", stamp, "0", "0-1.png").astype(float)
        mean = pixel(sites[False], "monde", "a", stamp, "0", "0-1.png").astype(float)
        degrees = lambda p: -90.0 + (p[..., 0] * 256 + p[..., 1]) * 0.1  # noqa: E731
        assert np.abs(degrees(coarse) - degrees(mean)).max() < 1.0
        assert not np.array_equal(coarse, mean)

    def test_a_block_takes_the_mean_or_the_peak_of_the_points_in_each_cell(self):
        """grilles.Block : chaque point de la fenêtre prend la moyenne (rafales : le maximum) des points de la source à
        moins d'un demi-pas ; le méridien 180 fait le tour ; une maille sans point prend le plus proche voisin."""
        window = grilles.Window(1.0, 0, 181, 0, 360)  # la Terre au degré
        lat = np.array([10.2, 9.8, 10.4, 10.0, -89.6, 50.0, 10.6], dtype=np.float32)
        lon = np.array([20.1, 19.7, 20.4, 179.9, 0.0, -179.8, 20.0], dtype=np.float32)
        values = np.array([1.0, 3.0, 8.0, 5.0, 7.0, 6.0, 100.0], dtype=np.float32)
        nearest = grilles.build(lat, lon, window, log=lambda text: None)
        block = grilles.Block(nearest, lat, lon)
        mean, peak = block.apply(values), block.apply(values, peak=True)
        at = lambda field, la, lo: field[la + 90, (lo + 180) % 360]  # noqa: E731
        # (10 N, 20 E) : les trois points à moins d'un demi-degré ; celui de 10,6 N est dans la maille de 11 N.
        assert at(mean, 10, 20) == pytest.approx((1.0 + 3.0 + 8.0) / 3) and at(peak, 10, 20) == 8.0
        assert at(mean, 11, 20) == pytest.approx(100.0)
        assert at(mean, 10, 180) == pytest.approx(5.0)  # 179,9 E tombe sur le point du méridien 180 (colonne -180)
        assert at(mean, 50, -180) == pytest.approx(6.0)
        assert at(mean, -90, 0) == pytest.approx(7.0)
        # Une maille sans point (0 N, 0 E) : le plus proche voisin.
        assert at(mean, 0, 0) == values[nearest.index[90, 180]]
        assert block.empty == 181 * 360 - 5  # cinq mailles ont des points

    def test_ecmwf_is_split_and_gfs_keeps_one_window_on_its_fine_zone(self):
        """ECMWF : niveaux larges sur une fenêtre mondiale au 0,25°, niveau fin sur la zone fine (modeles.FINE_ZONE). GFS
        (décision du 3 décembre) : niveau fin sur la même zone, une seule fenêtre pour garder ses niveaux larges tels quels.
        Un seul Worker par famille pour les deux ; les autres modèles gardent une fenêtre."""
        ifs, gfs = modeles.MODELS["ifs"], modeles.MODELS["gfs"]
        (coarse_levels, coarse), (fine_levels, fine) = ifs.windows()
        assert coarse_levels == (0, 1, 2) and fine_levels == (3,)
        assert (coarse.step, coarse.rows, coarse.cols, coarse.is_global) == (0.25, 721, 1440, True)
        assert (fine.rows, fine.cols) == (8 * 180 + 1, 7 * 180 + 1)
        assert coarse.rows * coarse.cols + fine.rows * fine.cols < 0.32 * ifs.window().rows * ifs.window().cols
        assert not gfs.split and gfs.windows() == ((gfs.levels, gfs.window()),)
        assert gfs.tiles(4) == (2, 7, 6, 11) and gfs.tiles(2) == (0, 3, 0, 7)  # 45 S à 90 N, 45 O à 90 E ; mondial
        assert ifs.fine_zone == gfs.fine_zone == modeles.FINE_ZONE
        for model in (ifs, gfs):
            assert len(model.worker_plan()) == 1 and not model.worker_plan()[0].rows
        assert sum(gfs.worker_tiles(w) for w in gfs.worker_plan()) == 42 + 36
        for key, model in modeles.MODELS.items():
            assert model.split == (key == "ifs"), key
            if key != "ifs":
                assert model.windows() == ((model.levels, model.window()),)


@needs_writer
class TestGrilleIcosaedrique:
    """Une grille native (centres en désordre, comme ICON-EU) de bout en bout : coordonnées téléchargées, indices, zone
    fixe vérifiée contre les centres, ETag suivi."""

    def setup(self, tmp_path, monkeypatch, tag, zone=(30.0, 40.0, 0.0, 15.0)):
        rng = np.random.default_rng(3)
        la, lo = np.meshgrid(np.arange(28.0, 42.01, 0.2), np.arange(-2.0, 17.01, 0.2), indexing="ij")
        lat = (la.reshape(-1) + rng.uniform(-0.05, 0.05, la.size)).astype(np.float32)
        lon = (lo.reshape(-1) + rng.uniform(-0.05, 0.05, la.size)).astype(np.float32)
        order = rng.permutation(lat.size)
        lat, lon = lat[order], lon[order]
        jeu = Jeu(str(tmp_path), "essai_natif", lat, lon, (1, lat.size),
                  lambda a, b, lead, run: essai_fields(a, b, lead), 'GEOGCRS["ICON Native Grid"]', ESSAI_FIELDS,
                  np.where(lat < 35.0, -999.0, 500.0))
        jeu.add_run(RUN, range(2))
        monde = Monde(monkeypatch, jeu, coordinates={"essai_natif": (lat, lon)})
        monkeypatch.setattr(regrille, "fetch_tag", lambda url, tries=3: tag)
        model = modeles.Modele("natif", "essai_natif", "Essai natif", 25.0, grilles.Source("icosaedrique", (1, lat.size)),
                               levels=(1, 2), every=6, delay=4, variables=ESSAI_FIELDS, crs=("nom", "ICON Native Grid"),
                               zone=zone, native_zone=True)
        monkeypatch.setitem(modeles.MODELS, "natif", model)
        return monde, lat, lon

    def test_a_native_grid_goes_through_every_family(self, tmp_path, monkeypatch):
        monde, lat, lon = self.setup(tmp_path, monkeypatch, "v1")
        code, site = run_models(tmp_path, ["natif"])
        assert code == 0
        entry = manifest_of(site, "natif")
        assert entry["grid"] == "icosaedrique" and set(entry["layers"]) == {"wind", "air", "sky", "clouds"} | {
            "precipitation", "sun"}
        assert entry["zone"] == {"south": 30.0, "north": 40.0, "west": 0.0, "east": 15.0}
        assert monde.downloads.count(regrille.STATIC.format(dataset="essai_natif")) == 1
        air = pixel(site, "natif", "a", "2026120213", "2", "2-4.png").astype(int)[140, 40]  # (35° N, 10° E)
        assert -90.0 + (air[0] * 256 + air[1]) * 0.1 == pytest.approx(10.0, abs=0.1)
        # Second passage, même ETag : ni coordonnées ni altitude retéléchargées.
        run_models(tmp_path, ["natif"])
        assert monde.downloads.count(regrille.STATIC.format(dataset="essai_natif")) == 1

    def test_a_zone_the_centres_no_longer_cover_stops_the_model(self, tmp_path, monkeypatch, capsys):
        self.setup(tmp_path, monkeypatch, "v1", zone=(25.0, 40.0, 0.0, 15.0))  # pas de centre au sud de 28° N
        code, site = run_models(tmp_path, ["natif"])
        assert code == 1 and "ne couvrent plus" in capsys.readouterr().out

    def test_new_coordinates_rebuild_the_indices_and_the_height(self, tmp_path, monkeypatch):
        monde, lat, lon = self.setup(tmp_path, monkeypatch, "v1")
        assert run_models(tmp_path, ["natif"])[0] == 0
        monde.coordinates["essai_natif"] = (lat, lon + np.float32(0.01))  # centres déplacés, publiés sous un autre ETag
        monkeypatch.setattr(regrille, "fetch_tag", lambda url, tries=3: "v2")
        assert run_models(tmp_path, ["natif"])[0] == 0
        assert monde.downloads.count(regrille.STATIC.format(dataset="essai_natif")) == 2
        assert monde.downloads.count(source_modeles.HSURF.format(dataset="essai_natif")) == 2


@needs_writer
class TestIconInchange:
    """prepare.py avec --modeles et --altitude-icon : ICON mondial écrit les mêmes tuiles et le même index qu'avant
    (hors des champs ajoutés), l'index porte les entrées fixes des modèles et l'altitude d'ICON en famille faite une
    fois."""

    def test_icon_tiles_and_index_do_not_change(self, tmp_path, monkeypatch):
        from conftest import fake_latest
        from test_icon_natif import fibonacci, write_native_hour

        icon_lat, icon_lon = fibonacci(4000)
        latest = fake_latest(hours=2)
        run = outils.parse_time(latest["reference_time"])
        icon_files = {}
        fields = {"wind_u_component_10m": np.full(4000, 3.0), "wind_v_component_10m": np.full(4000, -2.0),
                  "wind_gusts_10m": np.full(4000, 9.0), "temperature_2m": icon_lat / 3.0,
                  "cloud_cover": np.full(4000, 50.0)}
        for h in range(2):
            path = tmp_path / f"icon-{h}.om"
            write_native_hour(path, fields, 4000)
            icon_files[outils.source_url("dwd_icon_global_native", run, run + dt.timedelta(hours=h))] = str(path)
        jeu = essai_jeu(tmp_path).add_run(RUN, range(3))
        monde = Monde(monkeypatch, jeu)
        monde.files.update(icon_files)
        icon = {"lat": icon_lat, "lon": icon_lon}

        def download(url, path, tries=4):
            monde.downloads.append(url)
            if url == regrille.STATIC.format(dataset="dwd_icon_global_native"):
                return write_coordinates(path, icon["lat"], icon["lon"])
            if url == source_modeles.HSURF.format(dataset="dwd_icon_global_native"):
                return write_hsurf(path, np.where(icon["lat"] < 0, -999.0, 200.0), (1, 4000))
            return Monde.download(monde, url, path)

        monkeypatch.setattr(outils, "download", download)
        monkeypatch.setattr(prepare, "fetch_json", lambda url, timeout=60: latest)
        monkeypatch.setattr(regrille, "STEP", 0.25)
        monkeypatch.setitem(modeles.MODELS, "essai", ESSAI)
        monkeypatch.setattr(source_modeles, "utcnow", lambda: NOW)

        def prepare_site(name, *extra):
            site = str(tmp_path / name)
            assert prepare.main([site, "--limit", "2", "--no-sea", "--no-fire", "--poids", str(tmp_path / "poids"),
                                 "--familles", "vent,air", "--received", "2026-11-21T09:25Z", *extra]) == 0
            with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
                return site, json.load(source)

        before, old = prepare_site("seul")
        after, new = prepare_site("avec", "--modeles", "essai", "--altitude-icon", "--entrees-modeles", "ifs")
        height = new["layers"].pop("height")
        models = new.pop("models")
        for index in (old, new):
            index.pop("created")
        assert new == old
        for folder in ("t", "a"):
            for directory, _, files in os.walk(os.path.join(before, folder)):
                for name in files:
                    mine = os.path.join(directory, name)
                    with open(mine, "rb") as a, open(os.path.join(after, os.path.relpath(mine, before)), "rb") as b:
                        assert a.read() == b.read(), mine
        assert list(models) == ["ifs", "essai"] and models["essai"]["latest"] == "manifeste.json"
        assert "run" not in models["ifs"] and os.path.exists(os.path.join(after, "essai", "manifeste.json"))
        # L'altitude d'ICON : une famille faite une fois, sur les niveaux du vent, l'eau au sud de l'équateur.
        assert height["kind"] == "height" and height["kept"] is True and height["path"] == "h/{level}/{row}-{col}.png"
        assert [lv["id"] for lv in height["levels"]] == [0, 1, 2] and "water" in height
        north = pixel(after, "h", "2", "2-4.png").astype(int)[90, 90]  # (22,5° N, 22,5° E)
        assert -500.0 + (north[0] * 256 + north[1]) * 0.5 == pytest.approx(200.0) and north[2] == 0
        south = pixel(after, "h", "2", "1-4.png").astype(int)[90, 90]  # (22,5° S, 22,5° E)
        assert south[2] == 255
