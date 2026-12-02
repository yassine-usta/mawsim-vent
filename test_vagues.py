"""Essais sans réseau de la famille des vagues (familles/vagues.py) : codage aller-retour, direction sans saut à 360 degrés,
convention de Météo-France, mer découpée à la côte, heures préparées, famille enregistrée et passage complet."""
import datetime as dt
import json
import os

import numpy as np
import pytest
from PIL import Image

import mer
import outils
import prepare
from conftest import RECEIVED, fake_latest
from contexte import Contexte
from familles import vagues
from test_familles import make_context

RUN = "2026-12-02T00:00:00Z"


def circular(a, b):
    """Écart entre deux directions en degrés, de 0 à 180."""
    return np.abs((np.asarray(a, dtype=np.float64) - b + 180.0) % 360.0 - 180.0)


def mf_times(run="2026-12-02T00:00:00Z", back=21, ahead=240):
    """Les échéances de latest.json de Météo-France : toutes les 3 heures, dont 21 heures avant le calcul (vu le 2 décembre 2026)."""
    start = outils.parse_time(run)
    return [f"{start + dt.timedelta(hours=h):%Y-%m-%dT%H:%MZ}" for h in range(-back, ahead + 1, 3)]


# --- le codage --------------------------------------------------------------------------------------------------------

class TestCodage:
    def test_tenth_of_a_meter_round_trip_up_to_the_storms(self):
        values = np.round(np.arange(0, 256) * 0.1, 1)  # 0,0 à 25,5 m
        octets = vagues.encode_tenths(values)
        assert list(octets) == list(range(256))
        assert np.allclose(octets / 10.0, values)

    def test_a_storm_keeps_its_tenth(self):
        # Les plus fortes vagues prévues à 10 jours dépassent rarement 20 m : 18,7 m reste 18,7 m (et 3,7 m, 3,7 m).
        assert list(vagues.encode_tenths(np.array([18.7, 3.7, 0.04, 0.05, 0.06]))) == [187, 37, 0, 0, 1]

    def test_values_are_cut_at_the_ends_of_the_byte(self):
        assert list(vagues.encode_tenths(np.array([-0.5, 25.5, 30.0, 400.0]))) == [0, 255, 255, 255]

    def test_missing_values_are_zero(self):
        assert list(vagues.encode_tenths(np.array([np.nan, 1.0]))) == [0, 10]

    def test_period_has_its_own_tenth_of_a_second(self):
        assert list(vagues.encode_tenths(np.array([8.3, 26.2]), vagues.PERIOD_QUANTUM)) == [83, 255]

    def test_heading_sectors(self):
        assert list(vagues.encode_heading([0, 2.8, 2.9, 90, 180, 270, 358, 359.9])) == [0, 0, 1, 16, 32, 48, 0, 0]

    def test_heading_round_trip_is_within_half_a_sector_all_around_the_circle(self):
        degrees = np.arange(0.0, 360.0, 0.37)
        assert circular(vagues.decode_heading(vagues.encode_heading(degrees)), degrees).max() <= vagues.BUCKET / 2 + 1e-9

    def test_pack_and_unpack(self):
        height = np.array([[0.0, 1.2, 18.7, np.nan]])
        period = np.array([[0.0, 8.3, 14.6, np.nan]])
        sine, cosine = vagues.vector_of(np.array([[10.0, 270.0, 95.0, 0.0]]))
        deep = np.array([[1.0, 1.0, 0.25, 0.0]])
        red, green, blue = (a.astype(np.int32) for a in vagues.pack(height, period, sine, cosine, deep))
        h, t, d, state = vagues.unpack(red, green, blue)
        assert list(state[0]) == [vagues.OPEN, vagues.OPEN, vagues.EDGE, vagues.NONE]
        assert np.allclose(h[0, :3], [0.0, 1.2, 18.7]) and np.allclose(t[0, :3], [0.0, 8.3, 14.6])
        assert circular(d[0, :3], [10.0, 270.0, 95.0]).max() <= vagues.BUCKET / 2
        assert (red[0, 3], green[0, 3], blue[0, 3]) == (0, 0, 0)  # pas de valeur : trois octets nuls, la tuile se compresse

    def test_state_and_sector_do_not_overlap_in_the_blue(self):
        for sector in range(64):
            for state in (vagues.NONE, vagues.EDGE, vagues.OPEN):
                blue = (sector << 2) | state
                assert blue < 256 and blue & 3 == state and blue >> 2 == sector


class TestDirection:
    def test_mean_of_359_and_1_degree_is_north_not_south(self):
        sine, cosine = vagues.vector_of(np.array([359.0, 1.0]))
        assert circular(vagues.heading_of(sine.mean(), cosine.mean()), 0.0) < 0.01
        # Moyenner les angles, c'est ce que l'atelier et l'app ne font jamais : 180 degrés, le sens inverse.
        assert np.mean([359.0, 1.0]) == 180.0

    def test_vector_round_trip(self):
        degrees = np.arange(0.0, 360.0, 7.0)
        sine, cosine = vagues.vector_of(degrees)
        assert circular(vagues.heading_of(sine, cosine), degrees).max() < 1e-4

    def test_a_null_vector_has_a_direction_zero_not_an_error(self):
        assert vagues.heading_of(0.0, 0.0) == 0.0

    def test_meteo_france_goes_toward_the_api_comes_from(self):
        # Convention vérifiée le 2 décembre 2026 contre l'API marine (meteofrance_wave, 20 points, 4 directions) : fichier = API - 180.
        raw = np.array([-128.0, 118.0, -180.0, 180.0, 0.0, 90.0, -90.0, -1.0])
        assert list(vagues.heading_from(raw)) == [52.0, 298.0, 0.0, 0.0, 180.0, 270.0, 90.0, 179.0]

    def test_the_convention_is_checked_on_each_file(self):
        vagues.check_convention(np.array([-180.0, -3.0, 77.0, 180.0, np.nan]))
        for bad in (np.array([0.0, 90.0, 360.0]), np.array([0.0, 90.0, 180.0, np.nan]), np.array([-180.0, 270.0])):
            with pytest.raises(ValueError, match="convention"):
                vagues.check_convention(bad)


# --- les heures -------------------------------------------------------------------------------------------------------

class TestHeures:
    def hours(self, run="2026-12-02T00:00:00Z", **kw):
        start = outils.parse_time(run)
        return [round((t - start).total_seconds() / 3600) for t in vagues.wanted(mf_times(run, **kw), start, outils.parse_time)]

    def test_three_hourly_for_two_days_then_six_hourly_from_the_hour_of_the_run(self):
        hours = self.hours()
        assert hours[:17] == list(range(0, 49, 3))
        assert hours[17:20] == [54, 60, 66]
        assert hours[-1] == 204
        assert len(hours) == 43

    def test_the_hours_before_the_run_and_after_the_horizon_are_left(self):
        assert min(self.hours()) == 0 and max(self.hours()) <= vagues.HORIZON

    def test_the_run_of_12_h_gives_the_same_count(self):
        assert self.hours("2026-12-02T12:00:00Z") == self.hours("2026-12-02T00:00:00Z")

    def test_the_plan_does_not_depend_on_the_time_of_the_pass(self):
        # wanted() n'a pas d'heure de passage : deux passages sur le même calcul écrivent les mêmes fichiers, et un Worker
        # déjà à jour n'est pas renvoyé (empreinte.json de publier.py).
        run = outils.parse_time(RUN)
        assert vagues.wanted(mf_times(), run, outils.parse_time) == vagues.wanted(mf_times(), run, outils.parse_time)

    def test_a_missing_hour_is_just_missing(self):
        times = [t for t in mf_times() if not t.startswith("2026-12-03T06")]
        run = outils.parse_time(RUN)
        assert 30 not in [round((t - run).total_seconds() / 3600) for t in vagues.wanted(times, run, outils.parse_time)]

    def test_a_full_calculation_stays_under_the_guard_of_one_worker(self):
        import publier
        tiles_per_hour = sum(level["rows"] * level["cols"] for level in mer.levels())
        assert tiles_per_hour == 330  # toutes les tuiles du monde sont écrites : l'app compte sur leur présence
        files = tiles_per_hour * len(self.hours())
        assert files == 14190
        assert files + 2 <= publier.MARGE_FICHIERS  # + _headers et empreinte.json, comme publier.py


# --- la famille ---------------------------------------------------------------------------------------------------------

class TestFamille:
    def test_it_is_registered_with_its_own_place_in_the_index(self):
        assert "vagues" in prepare.FAMILIES
        module = prepare.load_families(["vagues"])[0]
        assert (module.NAME, module.LAYER, module.FOLDER) == ("vagues", "waves", "w")
        assert callable(module.prepare)
        assert not hasattr(module, "write_hour")  # source à elle : pas le fichier horaire d'ICON

    def test_the_sea_option_leaves_it_out_with_the_other_sea_families(self):
        assert "vagues" not in prepare.choose_families(no_sea=True)
        assert "vagues" in prepare.choose_families(no_fire=True)


# --- la mer découpée à la côte ----------------------------------------------------------------------------------------------

I0, I1, J0, J1 = 1000, 1100, 2000, 2200  # un rectangle de mer du modèle (lignes et colonnes de la grille)
JUNCTION = 2100  # à l'ouest : d'où viennent les vagues ? à 1 degré ; à l'est : à 359 degrés


def synthetic_file():
    """Un faux fichier de Météo-France : un rectangle de mer au milieu de la terre (NaN), vagues de 3,7 m de 8,3 s, deux
    carrés de tempête (18,7 m, et 30 m qui dépasse ce que l'atelier sait écrire) ; direction de Météo-France (vers où),
    de -180 à 180 : -179 degrés (d'où : 1) à l'ouest de la jonction, 179 degrés (d'où : 359) à l'est."""
    height = np.full(mer.SHAPE, np.nan, dtype=np.float32)
    height[I0:I1, J0:J1] = 3.7
    height[1020:1030, 2020:2030] = 18.7
    height[1020:1030, 2060:2070] = 30.0
    period = np.where(np.isnan(height), np.nan, 8.3).astype(np.float32)
    period[1020:1030, 2060:2070] = 26.2
    direction = np.full(mer.SHAPE, np.nan, dtype=np.float32)
    direction[I0:I1, J0:JUNCTION] = -179.0
    direction[I0:I1, JUNCTION:J1] = 179.0
    return height, period, direction


@pytest.fixture(scope="module")
def fields():
    height, period, direction = synthetic_file()
    return vagues.Fields(height, period, direction)


def lattice_pixel(fields, row, col, factor=1):
    """Les trois octets et l'état du point de tuile de la ligne [row] et de la colonne [col] (mailles du modèle, au centre de la
    maille : le point rond est entre elle et sa voisine du sud-ouest) à la maille de [factor] mailles."""
    if not hasattr(fields, "memo"):
        fields.memo = {}
    if factor not in fields.memo:
        fields.memo[factor] = fields.channels(factor)
    r, g, b = (a[(121 + row) // factor, col // factor] for a in fields.memo[factor])
    return vagues.unpack(np.int32(r), np.int32(g), np.int32(b))


class TestMerDecoupee:
    def test_an_open_sea_point_keeps_its_tenth_its_period_and_its_direction(self, fields):
        h, t, d, state = lattice_pixel(fields, 1050, 2050)
        assert (round(float(h), 1), round(float(t), 1), int(state)) == (3.7, 8.3, vagues.OPEN)
        assert circular(d, 1.0) <= vagues.BUCKET / 2  # à l'ouest : d'où 1 degré

    def test_the_east_side_comes_from_359_degrees(self, fields):
        h, t, d, state = lattice_pixel(fields, 1050, 2150)
        assert circular(d, 359.0) <= vagues.BUCKET / 2 and state == vagues.OPEN

    def test_a_storm_keeps_its_tenth_and_a_larger_one_is_cut(self, fields):
        assert round(float(lattice_pixel(fields, 1025, 2025)[0]), 1) == 18.7
        h, t, d, state = lattice_pixel(fields, 1025, 2065)
        assert (float(h), float(t)) == (25.5, 25.5) and state == vagues.OPEN

    def test_the_direction_does_not_jump_where_359_meets_1_degree(self, fields):
        # À la jonction, les quatre mailles voisines se partagent entre 1 et 359 degrés : la moyenne des vecteurs est le nord (0
        # degré), la moyenne des angles serait le sud (180).
        d = lattice_pixel(fields, 1050, JUNCTION)[2]
        assert circular(d, 0.0) <= vagues.BUCKET / 2
        row = [float(lattice_pixel(fields, 1050, col)[2]) for col in range(JUNCTION - 6, JUNCTION + 7)]
        assert max(circular(value, 0.0) for value in row) <= 1.5 * vagues.BUCKET, row

    def test_the_direction_does_not_jump_at_coarser_levels_either(self, fields):
        for factor in (3, 6, 12):
            cols = range(JUNCTION - 2 * factor, JUNCTION + 2 * factor + 1, factor)
            assert max(circular(lattice_pixel(fields, 1050, col, factor)[2], 0.0) for col in cols) <= 2 * vagues.BUCKET

    def test_the_land_has_no_value_and_the_state_says_so(self, fields):
        for row, col in ((500, 500), (1050, 1500), (1500, 2050)):
            h, t, d, state = lattice_pixel(fields, row, col)
            assert state == vagues.NONE and (h, t) == (0.0, 0.0)
        red, green, blue = (a[121 + 500, 500] for a in fields.memo[1])
        assert (red, green, blue) == (0, 0, 0)

    def test_the_sea_is_prolonged_three_cells_inland_and_flagged_as_edge(self, fields):
        # La colonne J1 (2200) est la première de terre : son point rond touche encore une maille de mer ; les trois suivantes
        # prennent la moyenne de leurs voisines (prolongées), la quatrième reste sans valeur. Toutes sont "de bord".
        for col, expected in ((J1, vagues.EDGE), (J1 + 1, vagues.EDGE), (J1 + 3, vagues.EDGE), (J1 + 4, vagues.NONE)):
            h, t, d, state = lattice_pixel(fields, 1050, col)
            assert state == expected, (col, state)
            if expected == vagues.EDGE:
                assert round(float(h), 1) == 3.7 and circular(d, 359.0) <= vagues.BUCKET / 2

    def test_the_edge_of_the_model_sea_is_not_the_open_sea(self, fields):
        # Le dernier point entouré de quatre mailles de mer est du large (colonne 2199) ; celui d'après touche la terre : de bord.
        assert lattice_pixel(fields, 1050, J1 - 1)[3] == vagues.OPEN
        assert lattice_pixel(fields, 1050, J1)[3] == vagues.EDGE
        assert lattice_pixel(fields, I0 - 1, 2050)[3] == vagues.EDGE and lattice_pixel(fields, I0, 2050)[3] == vagues.OPEN
        assert lattice_pixel(fields, I1 - 1, 2050)[3] == vagues.EDGE and lattice_pixel(fields, I1 - 2, 2050)[3] == vagues.OPEN

    def test_a_land_cell_between_two_seas_is_not_open_sea(self):
        height, period, direction = synthetic_file()
        height[1050, 2050] = np.nan  # une maille de terre (un îlot) : les quatre points qui la touchent sont de bord
        sea = vagues.Fields(height, np.where(np.isnan(height), np.nan, period), direction)
        r, g, b = (a[121 + 1050, 2050] for a in sea.channels(1))
        assert vagues.unpack(np.int32(r), np.int32(g), np.int32(b))[3] == vagues.EDGE

    def test_a_missing_period_in_the_sea_does_not_hide_the_waves_nor_pull_the_period_to_zero(self):
        height, period, direction = synthetic_file()
        period[1050, 2050] = np.nan
        direction[1050, 2050] = np.nan
        sea = vagues.Fields(height, period, direction)
        r, g, b = (int(a[121 + 1050, 2050]) for a in sea.channels(1))
        assert (r, g, b & 3) == (37, 83, vagues.OPEN)  # la moyenne des trois mailles voisines qui l'ont
        assert circular(vagues.decode_heading(b >> 2), 1.0) <= vagues.BUCKET / 2

    def test_a_file_that_changed_convention_is_refused(self):
        height, period, direction = synthetic_file()
        direction = np.where(direction < 0, direction + 360.0, direction).astype(np.float32)  # 0 à 360 : celle de l'API
        with pytest.raises(ValueError, match="convention"):
            vagues.Fields(height, period, direction)


# --- le passage ---------------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    """Un passage de la famille sur un faux fichier de Météo-France : deux heures, sans réseau."""
    mp = pytest.MonkeyPatch()
    root = tmp_path_factory.mktemp("vagues")
    downloads = []
    latest = {"completed": True, "reference_time": RUN, "last_modified_time": "2026-12-02T12:03:10Z", "valid_times": mf_times()}
    height, period, direction = synthetic_file()

    def download(url, path, tries=4):
        downloads.append(url)
        with open(path, "wb") as out:
            out.write(b"om")

    mp.setattr(outils, "fetch_json", lambda url, timeout=60: latest)
    mp.setattr(outils, "download", download)
    mp.setattr(vagues, "read", lambda path, name: {vagues.HEIGHT: height, vagues.PERIOD: period, vagues.DIRECTION: direction}[name])
    try:
        ctx = Contexte(out=str(root / "site"), work=str(root / "work"), latest=fake_latest(), run=outils.parse_time("2026-11-21T06:00:00Z"),
                       received=outils.parse_time(RECEIVED), limit=2)
        os.makedirs(ctx.out)
        os.makedirs(ctx.work)
        entry = vagues.prepare(ctx)
    finally:
        mp.undo()
    return ctx, entry, downloads


class TestPassage:
    def test_the_entry_describes_the_tiles_the_hours_and_the_dates_of_its_own_run(self, prepared):
        ctx, entry, _ = prepared
        assert entry["path"] == "w/{time}/{level}/{row}-{col}.png"
        assert entry["times"] == ["2026-12-02T00:00Z", "2026-12-02T03:00Z"]
        assert (entry["model"], entry["run"], entry["source_modified"]) == ("meteofrance_wave", "2026-12-02T00:00Z", "2026-12-02T12:03Z")
        assert "received" in entry and entry["received"] != RECEIVED  # l'heure de la lecture de latest.json de ce modèle, pas celle d'ICON
        assert entry["moment"] == "instant" and "CC BY 4.0" in entry["source"]

    def test_the_entry_says_how_to_read_the_bytes(self, prepared):
        entry = prepared[1]
        assert entry["height"] == {"channel": "red", "quantum": 0.1, "unit": "m", "grandeur": "hauteur significative des vagues"}
        assert entry["period"]["channel"] == "green" and entry["period"]["quantum"] == 0.1
        assert (entry["direction"]["channel"], entry["direction"]["shift"], entry["direction"]["step"], entry["direction"]["from"]) == ("blue", 2, 5.625, True)
        assert entry["valid"] == {"channel": "blue", "mask": 3, "none": 0, "edge": 1, "open_sea": 2}

    def test_the_levels_go_down_to_the_twelfth_of_a_degree_of_the_source_and_no_further(self, prepared):
        levels = prepared[1]["levels"]
        assert [level["step"] for level in levels] == [1.0, 0.5, 0.25, pytest.approx(1 / 12)]
        assert [level["rows"] * level["cols"] for level in levels] == [2, 8, 32, 288]

    def test_every_tile_of_every_hour_and_level_exists(self, prepared):
        ctx, entry, _ = prepared
        total = 0
        for text in entry["times"]:
            name = text.replace("-", "").replace("T", "").replace(":", "").replace("Z", "")[:10]
            for level in entry["levels"]:
                for row in range(level["rows"]):
                    for col in range(level["cols"]):
                        path = os.path.join(ctx.out, entry["path"].format(time=name, level=level["id"], row=row, col=col))
                        assert os.path.isfile(path), path
                        total += 1
        assert total == 660

    def test_a_tile_is_181_by_181_in_red_green_blue_without_alpha(self, prepared):
        ctx, entry, _ = prepared
        image = Image.open(os.path.join(ctx.out, "w", "2026120200", "3", "0-0.png"))
        assert image.size == (181, 181) and image.mode == "RGB"

    def test_the_tile_of_the_sea_decodes_to_what_was_written(self, prepared):
        ctx = prepared[0]
        # Le point rond (ligne 1050, colonne 2050 de la grille du modèle) est dans la tuile 3 de ligne (121 + 1050) // 180 = 6.
        row, col = (121 + 1050) // 180, 2050 // 180
        image = np.array(Image.open(os.path.join(ctx.out, "w", "2026120200", "3", f"{row}-{col}.png")))
        y, x = (121 + 1050) % 180, 2050 % 180
        red, green, blue = image[180 - y, x].astype(np.int32)
        h, t, d, state = vagues.unpack(red, green, blue)
        assert (round(float(h), 1), round(float(t), 1), int(state)) == (3.7, 8.3, vagues.OPEN)

    def test_the_model_file_is_not_kept_without_a_cache(self, prepared):
        ctx, _, downloads = prepared
        assert len(downloads) == 2 and os.listdir(ctx.work) == []
        assert downloads[0].endswith("/meteofrance_wave/2026/12/02/0000Z/2026-12-02T0000.om")

    def test_a_second_pass_on_the_same_run_writes_the_same_bytes(self, prepared, tmp_path, monkeypatch):
        ctx, entry, _ = prepared
        height, period, direction = synthetic_file()
        latest = {"completed": True, "reference_time": RUN, "last_modified_time": "2026-12-02T12:03:10Z", "valid_times": mf_times()}
        monkeypatch.setattr(outils, "fetch_json", lambda url, timeout=60: latest)
        monkeypatch.setattr(outils, "download", lambda url, path, tries=4: open(path, "wb").write(b"om"))
        monkeypatch.setattr(vagues, "read", lambda path, name: {vagues.HEIGHT: height, vagues.PERIOD: period, vagues.DIRECTION: direction}[name])
        again = make_context(tmp_path, limit=1)
        vagues.prepare(again)
        first = os.path.join(ctx.out, "w", "2026120200", "3", "6-11.png")
        second = os.path.join(again.out, "w", "2026120200", "3", "6-11.png")
        with open(first, "rb") as a, open(second, "rb") as b:
            assert a.read() == b.read()


class TestEchecs:
    @pytest.fixture
    def network(self, monkeypatch):
        height, period, direction = synthetic_file()
        state = {"latest": {"completed": True, "reference_time": RUN, "last_modified_time": "2026-12-02T12:03:10Z", "valid_times": mf_times()},
                 "failing": set(), "read_fails": False}

        def download(url, path, tries=4):
            if any(text in url for text in state["failing"]):
                raise OSError("coupure")
            with open(path, "wb") as out:
                out.write(b"om")

        def read(path, name):
            if state["read_fails"]:
                raise ValueError("grille inattendue (3, 3)")
            return {vagues.HEIGHT: height, vagues.PERIOD: period, vagues.DIRECTION: direction}[name]

        monkeypatch.setattr(outils, "fetch_json", lambda url, timeout=60: state["latest"])
        monkeypatch.setattr(outils, "download", download)
        monkeypatch.setattr(vagues, "read", read)
        return state

    def test_an_incomplete_run_leaves_the_family(self, network, tmp_path, capsys):
        network["latest"]["completed"] = False
        assert vagues.prepare(make_context(tmp_path, limit=1)) is None
        assert "pas encore complet" in capsys.readouterr().out

    def test_the_server_not_answering_leaves_the_family_and_does_not_raise(self, network, tmp_path, monkeypatch, capsys):
        def broken(url, timeout=60):
            raise OSError("délai dépassé")
        monkeypatch.setattr(outils, "fetch_json", broken)
        assert vagues.prepare(make_context(tmp_path, limit=1)) is None
        assert "famille laissée" in capsys.readouterr().out

    def test_an_hour_that_fails_is_left_and_the_next_ones_stay(self, network, tmp_path, capsys):
        network["failing"] = {"2026-12-02T0000"}
        entry = vagues.prepare(make_context(tmp_path, limit=2))
        assert entry["times"] == ["2026-12-02T03:00Z"]
        assert "02/12 00 h : laissée" in capsys.readouterr().out

    def test_no_hour_prepared_means_no_entry(self, network, tmp_path):
        network["read_fails"] = True
        assert vagues.prepare(make_context(tmp_path, limit=1)) is None

    def test_a_pass_goes_through_the_full_chain_of_prepare(self, network, tmp_path):
        ctx = make_context(tmp_path, limit=1)
        modules = prepare.load_families(["vagues"])
        entries = prepare.run_families(ctx, modules)
        index = prepare.build_index(ctx, modules, entries)
        assert index["layers"]["waves"]["times"] == ["2026-12-02T00:00Z"]
        assert json.loads(json.dumps(index))["layers"]["waves"]["levels"][3]["cols"] == 24


# --- le cache d'Actions et l'échéance -----------------------------------------------------------------------------------------

class FastWaves:
    """Le réseau, le calcul et l'écriture des PNG remplacés (une heure en quelques millisecondes) : on essaie le cache et l'échéance,
    pas le codage, que les essais d'au-dessus couvrent."""

    def __init__(self, monkeypatch):
        self.downloads, self.written, self.fail = [], [], set()
        self.latest = {"completed": True, "reference_time": RUN, "last_modified_time": "2026-12-02T12:03:10Z", "valid_times": mf_times()}

        def download(url, path, tries=4):
            if any(text in url for text in self.fail):
                raise OSError("coupure")
            self.downloads.append(url)
            with open(path, "wb") as out:
                out.write(b"om")

        def write_tiles(channels_of, native, folder, levels=outils.LEVELS):
            count = 0
            for level, step in enumerate(levels):
                for row in range(int(round(1 / step))):
                    for col in range(int(round(2 / step))):
                        path = os.path.join(folder, str(level), f"{row}-{col}.png")
                        os.makedirs(os.path.dirname(path), exist_ok=True)
                        with open(path, "wb") as out:
                            out.write(os.path.basename(folder).encode() + bytes([level, row, col]))
                        count += 1
            self.written.append(os.path.basename(folder))
            return count, count * 10

        monkeypatch.setattr(outils, "fetch_json", lambda url, timeout=60: self.latest)
        monkeypatch.setattr(outils, "download", download)
        monkeypatch.setattr(outils, "write_tiles", write_tiles)
        monkeypatch.setattr(vagues, "read", lambda path, name: None)
        monkeypatch.setattr(vagues, "Fields", lambda height, period, direction: type("F", (), {"channels": lambda self, factor: None})())
        monkeypatch.setattr(vagues, "WORKERS", 1)


def tree(folder):
    found = []
    for directory, _, files in os.walk(folder):
        for name in files:
            with open(os.path.join(directory, name), "rb") as source:
                found.append((os.path.relpath(os.path.join(directory, name), folder), source.read()))
    return sorted(found)


class TestCacheDActions:
    @pytest.fixture
    def fast(self, monkeypatch):
        return FastWaves(monkeypatch)

    def pass_(self, tmp_path, name, cache, limit=2):
        ctx = make_context(tmp_path / name, limit=limit, waves_cache=str(cache))
        return ctx, vagues.prepare(ctx)

    def test_a_first_pass_writes_the_cache_with_the_run_in_its_key(self, fast, tmp_path):
        ctx, entry = self.pass_(tmp_path, "un", tmp_path / "cache")
        assert len(fast.downloads) == 2 and len(entry["times"]) == 2
        with open(tmp_path / "cache" / "vagues.json", encoding="utf-8") as source:
            meta = json.load(source)
        assert meta["cle"] == "2026120200" and meta["entry"] == entry and meta["version"] == 1
        assert tree(str(tmp_path / "cache" / "w")) == tree(os.path.join(ctx.out, "w"))

    def test_a_second_pass_on_the_same_run_downloads_nothing_and_writes_the_same_site(self, fast, tmp_path, capsys):
        first, entry = self.pass_(tmp_path, "un", tmp_path / "cache")
        fast.downloads.clear()
        fast.written.clear()
        second, again = self.pass_(tmp_path, "deux", tmp_path / "cache")
        assert fast.downloads == [] and fast.written == []
        assert again == entry  # la même entrée, `received` compris : l'empreinte du Worker ne change pas
        assert tree(os.path.join(second.out, "w")) == tree(os.path.join(first.out, "w"))
        assert "repris du cache" in capsys.readouterr().out

    def test_a_new_calculation_of_meteo_france_is_prepared_and_replaces_the_cache(self, fast, tmp_path):
        self.pass_(tmp_path, "un", tmp_path / "cache")
        fast.downloads.clear()
        fast.latest = {**fast.latest, "reference_time": "2026-12-02T12:00:00Z", "valid_times": mf_times("2026-12-02T12:00:00Z")}
        _, entry = self.pass_(tmp_path, "deux", tmp_path / "cache")
        assert len(fast.downloads) == 2 and entry["run"] == "2026-12-02T12:00Z"
        with open(tmp_path / "cache" / "vagues.json", encoding="utf-8") as source:
            assert json.load(source)["cle"] == "2026120212"
        assert sorted(os.listdir(tmp_path / "cache" / "w")) == ["2026120212", "2026120215"]

    def test_other_hours_are_not_taken_from_the_cache(self, fast, tmp_path):
        self.pass_(tmp_path, "un", tmp_path / "cache", limit=1)
        fast.downloads.clear()
        self.pass_(tmp_path, "deux", tmp_path / "cache", limit=2)
        assert len(fast.downloads) == 2

    def test_a_damaged_cache_is_prepared_again(self, fast, tmp_path):
        self.pass_(tmp_path, "un", tmp_path / "cache")
        os.remove(tmp_path / "cache" / "w" / "2026120203" / "3" / "5-5.png")
        fast.downloads.clear()
        _, entry = self.pass_(tmp_path, "deux", tmp_path / "cache")
        assert len(fast.downloads) == 2 and len(entry["times"]) == 2
        assert (tmp_path / "cache" / "w" / "2026120203" / "3" / "5-5.png").exists()

    def test_an_unreadable_cache_is_prepared_again(self, fast, tmp_path):
        self.pass_(tmp_path, "un", tmp_path / "cache")
        (tmp_path / "cache" / "vagues.json").write_text("{pas du json", encoding="utf-8")
        fast.downloads.clear()
        self.pass_(tmp_path, "deux", tmp_path / "cache")
        assert len(fast.downloads) == 2

    def test_a_pass_with_a_missing_hour_is_not_kept(self, fast, tmp_path):
        fast.fail = {"2026-12-02T0000"}
        _, entry = self.pass_(tmp_path, "un", tmp_path / "cache")
        assert len(entry["times"]) == 1  # l'heure ratée est laissée...
        assert not (tmp_path / "cache" / "vagues.json").exists()  # ...et le passage d'après la reprend, au lieu de la figer

    def test_without_a_cache_folder_nothing_is_written(self, fast, tmp_path):
        ctx = make_context(tmp_path / "un", limit=1)
        assert vagues.prepare(ctx)["times"] == ["2026-12-02T00:00Z"]
        assert sorted(os.listdir(tmp_path / "un")) == ["site", "work"]

    def test_a_cache_that_cannot_be_written_does_not_stop_the_family(self, fast, tmp_path, monkeypatch, capsys):
        def refuse(*args, **kwargs):
            raise OSError("disque plein")
        monkeypatch.setattr(vagues.shutil, "copytree", refuse)
        _, entry = self.pass_(tmp_path, "un", tmp_path / "cache")
        assert len(entry["times"]) == 2 and "cache non gardé" in capsys.readouterr().out
        assert not (tmp_path / "cache").exists()

    def test_an_incomplete_run_leaves_the_family_even_with_a_cache(self, fast, tmp_path):
        self.pass_(tmp_path, "un", tmp_path / "cache")
        fast.latest = {**fast.latest, "completed": False}
        assert self.pass_(tmp_path, "deux", tmp_path / "cache")[1] is None


class TestEcheance:
    @pytest.fixture
    def fast(self, monkeypatch):
        return FastWaves(monkeypatch)

    @staticmethod
    def ticking(monkeypatch, step):
        """Une horloge qui avance de [step] secondes à chaque lecture : la première fixe l'échéance, chaque heure ouverte en lit une."""
        now = {"t": 0.0}

        def clock():
            value = now["t"]
            now["t"] += step
            return value
        monkeypatch.setattr(vagues, "clock", clock)

    def test_it_is_twenty_minutes(self):
        assert vagues.DEADLINE == 20 * 60

    def test_after_the_deadline_no_new_hour_is_opened_and_the_ones_done_are_published(self, fast, tmp_path, monkeypatch, capsys):
        self.ticking(monkeypatch, 400)  # échéance à 1200 s ; heures ouvertes à 400, 800, 1200 (pas dépassée), puis 1600...
        entry = vagues.prepare(make_context(tmp_path, waves_cache=str(tmp_path / "cache")))
        assert len(fast.downloads) == 3 and len(entry["times"]) == 3
        assert entry["times"] == ["2026-12-02T00:00Z", "2026-12-02T03:00Z", "2026-12-02T06:00Z"]  # les premières : le début de la liste
        assert "échéance de 20 minutes atteinte, 40 heures sur 43 pas ouvertes" in capsys.readouterr().out
        assert not (tmp_path / "cache" / "vagues.json").exists()  # un passage coupé n'est pas gardé : le suivant le reprend

    def test_a_server_that_is_slow_on_every_hour_cannot_hold_the_rest_of_the_pass(self, fast, tmp_path, monkeypatch):
        self.ticking(monkeypatch, 5000)  # chaque lecture de l'horloge saute de 5000 s : seule la première heure s'ouvre
        entry = vagues.prepare(make_context(tmp_path))
        assert entry is None or len(entry["times"]) <= 1
        assert len(fast.downloads) <= 1

    def test_a_deadline_already_past_leaves_the_family(self, fast, tmp_path, monkeypatch):
        monkeypatch.setattr(vagues, "DEADLINE", -1)
        assert vagues.prepare(make_context(tmp_path)) is None
        assert fast.downloads == []

    def test_in_time_every_hour_is_prepared_and_kept(self, fast, tmp_path, monkeypatch):
        self.ticking(monkeypatch, 1)
        entry = vagues.prepare(make_context(tmp_path, limit=5, waves_cache=str(tmp_path / "cache")))
        assert len(entry["times"]) == 5
        assert (tmp_path / "cache" / "vagues.json").exists()


# --- les étapes de vent.yml ------------------------------------------------------------------------------------------------------------

yaml = pytest.importorskip("yaml")  # PyYAML : pip install pyyaml (essais seulement)
WORKFLOW = os.path.join(os.path.dirname(__file__), ".github", "workflows", "vent.yml")


def workflow_jobs():
    with open(WORKFLOW, encoding="utf-8") as source:
        return yaml.safe_load(source)["jobs"]


def prepare_steps():
    return workflow_jobs()["preparer"]["steps"]


def step(identifier):
    return next(item for item in prepare_steps() if item.get("id") == identifier)


def run_step(tmp_path, identifier, curl_output=None, curl_fails=False, files=None):
    """Lance le script d'une étape par bash, avec un faux curl (et le vrai Python sous le nom python3) ; rend ce qu'elle écrit dans
    GITHUB_OUTPUT."""
    import subprocess
    import sys
    shell = next((candidate for candidate in (r"C:\Program Files\Git\bin\bash.exe", "/bin/bash", "/usr/bin/bash") if os.path.isfile(candidate)), None)
    if not shell:
        pytest.skip("bash introuvable")
    tmp_path.mkdir(parents=True, exist_ok=True)
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "curl").write_text("#!/bin/sh\n" + ("exit 22\n" if curl_fails else f"cat <<'FIN'\n{curl_output}\nFIN\n"), encoding="utf-8", newline="\n")
    (shim / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable.replace(chr(92), "/")}" "$@"\n', encoding="utf-8", newline="\n")
    for name in ("curl", "python3"):
        os.chmod(shim / name, 0o755)
    for name, text in (files or {}).items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    script = tmp_path / "etape.sh"
    script.write_text(step(identifier)["run"], encoding="utf-8", newline="\n")
    output = tmp_path / "sortie.txt"
    output.write_text("", encoding="utf-8")
    shim_path = subprocess.run([shell, "-c", f"cygpath -u '{shim}' 2>/dev/null || echo '{shim.as_posix()}'"], capture_output=True, text=True).stdout.strip()
    env = {**os.environ, "SOURCE": "https://source.test", "GITHUB_OUTPUT": output.as_posix()}
    result = subprocess.run([shell, "-c", f'cd "{tmp_path.as_posix()}"; PATH="{shim_path}:$PATH"; . "{script.as_posix()}"'], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return output.read_text(encoding="utf-8").strip()


class TestEtapesDuWorkflow:
    def test_the_key_is_the_complete_run_of_meteo_france(self, tmp_path):
        latest = json.dumps({"completed": True, "reference_time": "2026-12-02T00:00:00Z", "valid_times": []})
        assert run_step(tmp_path, "vagues-calcul", curl_output=latest) == "calcul=2026120200"

    def test_an_incomplete_run_gives_no_key_so_no_cache_is_read(self, tmp_path):
        latest = json.dumps({"completed": False, "reference_time": "2026-12-02T12:00:00Z"})
        assert run_step(tmp_path, "vagues-calcul", curl_output=latest) == "calcul="

    def test_a_server_that_does_not_answer_gives_no_key_and_does_not_fail_the_step(self, tmp_path):
        assert run_step(tmp_path, "vagues-calcul", curl_fails=True) == "calcul="

    def test_the_key_to_save_is_read_from_the_cache_itself(self, tmp_path):
        meta = json.dumps({"version": 1, "cle": "2026120212", "entry": {}})
        assert run_step(tmp_path, "vagues-apres", files={"vagues-cache/vagues.json": meta}) == "cle=2026120212"
        assert run_step(tmp_path / "vide", "vagues-apres") == ""  # pas de cache écrit (calcul coupé) : pas de clé, rien n'est sauvé

    def test_the_cache_is_restored_before_preparing_and_saved_after(self):
        steps = prepare_steps()
        names = [item.get("id") or item.get("name") for item in steps]
        restore = next(item for item in steps if item.get("id") == "vagues-avant")
        assert restore["uses"].startswith("actions/cache/restore")
        assert restore["with"] == {"path": "vagues-cache", "key": "vagues-${{ steps.vagues-calcul.outputs.calcul }}"}
        save = next(item for item in steps if item.get("uses", "").startswith("actions/cache/save") and item["with"]["path"] == "vagues-cache")
        assert save["with"]["key"] == "vagues-${{ steps.vagues-apres.outputs.cle }}"
        prepare_step = next(item for item in steps if item.get("name") == "Préparer les tuiles")
        assert "--vagues-cache vagues-cache" in prepare_step["run"]
        assert names.index("vagues-avant") < names.index("Préparer les tuiles") < names.index("vagues-apres") < steps.index(save)
        assert "cache-hit" in save["if"] and "cancelled()" in save["if"]

    def test_the_jobs_go_through_publier_which_leaves_the_cloudflare_only_families_out_of_pages(self):
        jobs = workflow_jobs()
        pages = next(item for item in jobs["publier-pages"]["steps"] if item.get("name") == "Vérifier le site")
        assert pages["run"] == "python publier.py site --cible github-pages"
        cloudflare = next(item for item in jobs["publier-cloudflare"]["steps"] if item.get("name") == "Publier sur Cloudflare")
        assert "--cible cloudflare" in cloudflare["run"]
