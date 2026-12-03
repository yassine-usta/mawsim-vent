"""Essais sans réseau du relief de la terre seule (relief.py, relief_publier.py, relief.yml) : la grille, le codage Terrarium, la mer à 0 m
et les dépressions gardées, le trait de côte, le plan des parties et leur compte de fichiers, les tuiles, le manifeste, la publication."""
import io
import json
import os
import random
import threading
import urllib.error
import zipfile

import numpy as np
import pytest
from PIL import Image

import publier
import relief
import relief_publier

shapely = pytest.importorskip("shapely")
yaml = pytest.importorskip("yaml")  # PyYAML : pip install pyyaml (essais seulement)
WORKFLOW = os.path.join(os.path.dirname(__file__), ".github", "workflows", "relief.yml")


# --- la grille ------------------------------------------------------------------------------------------------------------

class TestGrille:
    def test_the_world_tile_spans_the_whole_mercator_square(self):
        left, bottom, right, top = relief.tile_box(0, 0, 0)
        assert (left, right) == (-relief.ORIGIN, relief.ORIGIN) and (bottom, top) == (-relief.ORIGIN, relief.ORIGIN)

    def test_tiles_of_a_zoom_tile_the_square_without_gap(self):
        a, b = relief.tile_box(3, 2, 4), relief.tile_box(3, 3, 4)
        assert a[2] == pytest.approx(b[0]) and a[1] == b[1] and a[3] == b[3]
        assert relief.tile_box(3, 2, 5)[3] == pytest.approx(a[1])  # la ligne du dessous commence où finit celle-ci

    def test_centers_and_row_edges_follow_web_mercator(self):
        assert relief.tile_center(1, 0, 0) == pytest.approx((-90.0, 66.51326044311186))
        assert relief.row_latitude(0, 0) == pytest.approx(relief.MAX_LAT)
        assert relief.row_latitude(1, 1) == pytest.approx(0.0, abs=1e-9)
        assert relief.row_latitude(2, 4) == pytest.approx(-relief.MAX_LAT)

    def test_a_tile_belongs_to_a_zone_by_its_center_west_and_south_included(self):
        zone = (0.0, 0.0, 180.0, 66.6)
        assert relief.in_bounds(zone, 1, 1, 0)  # centre (90 E, 66,51 N)
        assert not relief.in_bounds(zone, 1, 0, 0)  # centre à l'ouest de 0
        assert not relief.in_bounds(zone, 1, 1, 1)  # centre au sud de 0
        assert relief.in_bounds((90.0, 66.0, 91.0, 67.0), 1, 1, 0)  # le centre vaut la borne ouest : dedans
        assert not relief.in_bounds((89.0, 66.0, 90.0, 67.0), 1, 1, 0)  # le centre vaut la borne est : dehors

    def test_a_tile_touches_a_zone_even_by_a_corner(self):
        assert relief.touches((10.0, 40.0, 11.0, 41.0), 0, 0, 0)
        assert not relief.touches((-179.0, -10.0, -178.0, 10.0), 1, 1, 0)

    def test_the_rule_for_a_part_is_zoom_range_and_center(self):
        part = {"zooms": [2, 3], "bounds": [-180.0, -85.06, 0.0, 85.06]}
        assert relief.in_part(part, 2, 0, 1) and relief.in_part(part, 3, 3, 4)
        assert not relief.in_part(part, 4, 0, 0)  # zoom plus fin
        assert not relief.in_part(part, 2, 3, 1)  # centre à l'est de 0
        assert relief.part_of([part], 2, 3, 1) is None
        assert relief.part_of([part, {"zooms": [2, 2], "bounds": [0.0, -85.06, 180.0, 85.06]}], 2, 3, 1)["zooms"] == [2, 2]

    def test_the_tile_range_contains_every_tile_of_the_zone(self):
        zone = (9.6, 36.4, 11.9, 38.2)
        for z in (5, 8, 10):
            (x0, x1), (y0, y1) = relief.tile_range(z, zone)
            seen = {(x, y) for x in range(2 ** z) for y in range(2 ** z) if relief.in_bounds(zone, z, x, y)} if z <= 8 else None
            if seen:
                assert all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in seen)


# --- le codage ---------------------------------------------------------------------------------------------------------------------

class TestCodage:
    def test_sea_level_is_the_terrarium_zero(self):
        pixel = np.asarray(Image.open(io.BytesIO(relief.encode(np.zeros((2, 2))))))[0, 0]
        assert list(pixel) == [128, 0, 0]

    def test_round_trip_keeps_a_256th_of_a_meter_from_the_dead_sea_to_the_peaks(self):
        heights = np.array([[-430.0, -17.0, 0.0], [0.4, 123.456, 8848.0]])
        back = relief.decode(relief.encode(heights))
        assert np.abs(back - heights).max() <= 1 / 256 + 1e-9

    def test_the_encoding_is_exactly_aws_terrarium(self):
        # altitude = R x 256 + G + B / 256 - 32768 : 1 m au-dessus de la mer, 0,5 m en plus
        image = np.asarray(Image.open(io.BytesIO(relief.encode(np.array([[1.5]])))))
        r, g, b = (int(v) for v in image[0, 0])
        assert r * 256 + g + b / 256 - 32768 == 1.5

    def test_the_tile_has_no_alpha(self):
        assert Image.open(io.BytesIO(relief.encode(np.zeros((256, 256))))).mode == "RGB"


class TestTerreSeule:
    def test_the_sea_is_flat_at_zero_whatever_the_sea_floor(self):
        out = relief.land_only(np.full((2, 2), -3500.0), np.zeros((2, 2)))
        assert (out == 0).all()

    def test_the_land_keeps_its_altitude(self):
        out = relief.land_only(np.array([[812.0, 3.0]]), np.ones((1, 2)))
        assert list(out[0]) == [812.0, 3.0]

    def test_depressions_are_kept(self):
        # Une dépression intérieure vers -17 m et la mer Morte vers -430 m : de la terre sous le niveau de la mer.
        out = relief.land_only(np.array([[-17.0, -430.0]]), np.ones((1, 2)))
        assert list(out[0]) == [-17.0, -430.0]

    def test_a_sea_floor_that_spilled_onto_a_coastal_pixel_is_cut(self):
        out = relief.land_only(np.array([[-903.0, -451.0, -449.0]]), np.ones((1, 3)))
        assert list(out[0]) == [0.0, 0.0, -449.0]

    def test_the_coast_is_blended_by_the_land_share_of_the_pixel(self):
        out = relief.land_only(np.array([[100.0, 100.0, -40.0]]), np.array([[0.25, 0.5, 0.5]]))
        assert list(out[0]) == [25.0, 50.0, -20.0]


# --- le trait de côte ---------------------------------------------------------------------------------------------------------------

def square(left, bottom, right, top):
    return shapely.box(left, bottom, right, top)


def island_over(z, x, y, fraction=0.5):
    """Un polygone de terre qui couvre la moitié ouest (ou [fraction]) de la tuile (z, x, y), et rien au-delà."""
    left, bottom, right, top = relief.tile_box(z, x, y)
    return square(left - 1000.0, bottom - 1000.0, left + (right - left) * fraction, top + 1000.0)


class TestCoast:
    def test_a_tile_without_land_has_no_cover(self):
        coast = relief.Coast([island_over(4, 3, 5)])
        assert coast.cover(4, 12, 12) is None

    def test_a_tile_inside_a_polygon_is_all_land(self):
        coast = relief.Coast([square(-1e6, -1e6, 1e6, 1e6)])
        cover = coast.cover(6, 32, 32)
        assert cover.shape == (256, 256) and (cover == 1).all()

    def test_a_coast_through_the_middle_gives_half_land_with_a_blended_edge(self):
        coast = relief.Coast([island_over(4, 3, 5, 0.5)])
        cover = coast.cover(4, 3, 5)
        assert (cover[:, :120] == 1).all() and (cover[:, 136:] == 0).all()
        assert cover.mean() == pytest.approx(0.5, abs=1 / 256)

    def test_a_coast_inside_a_pixel_gives_its_fraction(self):
        left, bottom, right, top = relief.tile_box(4, 3, 5)
        pixel = (right - left) / 256
        coast = relief.Coast([square(left - 1000.0, bottom - 1000.0, left + 10 * pixel + pixel / 4, top + 1000.0)])  # 10,25 pixels de terre
        cover = coast.cover(4, 3, 5)
        assert cover[:, 9].min() == 1.0 and cover[:, 10].max() == pytest.approx(0.25, abs=1e-6) and cover[:, 11].max() == 0.0

    def test_a_hole_in_the_land_is_sea(self):
        left, bottom, right, top = relief.tile_box(4, 3, 5)
        cx, cy = (left + right) / 2, (bottom + top) / 2
        lake = square(cx - 1e5, cy - 1e5, cx + 1e5, cy + 1e5)
        land = square(left - 1000.0, bottom - 1000.0, right + 1000.0, top + 1000.0)
        # Le polygone entier ne contient pas la tuile : un trou au milieu.
        coast = relief.Coast([shapely.difference(land, lake)])
        cover = coast.cover(4, 3, 5)
        assert cover[128, 128] == 0.0 and cover[2, 2] == 1.0

    def test_several_polygons_make_one_land(self):
        left, bottom, right, top = relief.tile_box(4, 3, 5)
        middle = (left + right) / 2
        coast = relief.Coast([square(left - 1000.0, bottom - 1000.0, middle, top + 1000.0), square(middle, bottom - 1000.0, right + 1000.0, top + 1000.0)])
        cover = coast.cover(4, 3, 5)
        assert cover.min() == pytest.approx(1.0) and cover.max() == 1.0

    def test_the_land_tiles_of_an_island_follow_the_center_rule_and_touching(self):
        island = square(*relief.tile_box(6, 33, 24)[:2], *relief.tile_box(6, 33, 24)[2:])  # exactement une tuile du zoom 6
        coast = relief.Coast([island])
        found = coast.land_tiles(6, relief.WORLD)
        assert (33, 24) in found
        assert all(abs(x - 33) <= 1 and abs(y - 24) <= 1 for x, y in found)  # les voisines que la tuile touche par un bord
        zone = (relief.tile_center(6, 33, 24)[0] - 0.01, -80.0, relief.tile_center(6, 33, 24)[0] + 0.01, 80.0)
        assert (33, 24) in coast.land_tiles(6, zone)
        assert coast.land_tiles(6, (100.0, -10.0, 101.0, 10.0)) == []

    def test_touching_finds_tiles_whose_center_is_outside_a_small_zone(self):
        coast = relief.Coast([square(-1e6, -1e6, 1e6, 1e6)])
        zone = (-2.0, -2.0, 2.0, 2.0)
        assert coast.land_tiles(3, zone) == []  # aucun centre de tuile du zoom 3 dans un carré de 4 degrés
        assert len(coast.land_tiles(3, zone, touching=True)) == 4

    def test_threads_can_ask_for_the_cover_at_the_same_time(self):
        """Les prédicats préparés de GEOS tombent en erreur de segmentation quand plusieurs fils s'en servent à la fois : le verrou
        de Coast les sert un par un."""
        rng = random.Random(3)
        polygons = [square(x, y, x + 400000.0, y + 400000.0) for x in range(-3_000_000, 3_000_000, 700_000) for y in range(-3_000_000, 3_000_000, 700_000)]
        coast = relief.Coast(polygons)
        errors = []

        def ask(seed):
            r = random.Random(seed)
            try:
                for _ in range(40):
                    coast.cover(7, r.randrange(50, 80), r.randrange(50, 80))
            except Exception as error:  # pragma: no cover
                errors.append(error)

        pool = [threading.Thread(target=ask, args=(rng.random(),)) for _ in range(8)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
        assert errors == []


# --- le plan ----------------------------------------------------------------------------------------------------------------------------

def tiles_for(zooms, per_row, rows):
    """Des tuiles de terre fictives : [per_row] par ligne, sur [rows] lignes consécutives du zoom donné (haut de la grille)."""
    return {z: [(x, y) for y in rows[z] for x in range(per_row[z])] for z in zooms}


class TestPlan:
    def check(self, parts, tiles_by_zoom, bounds):
        """Chaque tuile de terre est dans une seule partie, les comptes sont ceux de la règle, aucune partie n'est trop pleine."""
        for z, tiles in tiles_by_zoom.items():
            for x, y in tiles:
                owners = [p for p in parts if relief.in_part(p, z, x, y)]
                assert len(owners) == 1, (z, x, y, [p["zooms"] for p in owners])
        for part in parts:
            counted = sum(1 for z, tiles in tiles_by_zoom.items() for x, y in tiles if relief.in_part(part, z, x, y))
            assert counted == part["tiles"]

    def test_small_zooms_share_one_part(self):
        tiles = {0: [(0, 0)], 1: [(0, 0), (1, 0)], 2: [(0, 0), (1, 1), (2, 2)]}
        parts = relief.plan_layer("monde", (0, 2), relief.WORLD, tiles, max_files=100)
        assert len(parts) == 1 and parts[0]["zooms"] == [0, 2] and parts[0]["tiles"] == 6
        self.check(parts, tiles, relief.WORLD)

    def test_zooms_are_grouped_while_they_fit_then_split(self):
        tiles = {0: [(0, 0)], 1: [(i, 0) for i in range(2)], 2: [(i, j) for i in range(4) for j in range(2)], 3: [(i, j) for i in range(8) for j in range(4)]}
        parts = relief.plan_layer("monde", (0, 3), relief.WORLD, tiles, max_files=12)
        assert [p["zooms"] for p in parts] == [[0, 2], [3, 3], [3, 3], [3, 3]] or len(parts) >= 3
        assert all(p["tiles"] <= 12 for p in parts)
        self.check(parts, tiles, relief.WORLD)

    def test_a_heavy_zoom_is_cut_into_latitude_bands_that_touch_and_balance(self):
        rng = random.Random(1)
        rows = sorted(rng.sample(range(0, 256), 120))
        tiles = {8: [(x, y) for y in rows for x in range(rng.randrange(20, 90))]}
        total = len(tiles[8])
        parts = relief.plan_layer("monde", (8, 8), relief.WORLD, tiles, max_files=total // 3 + 40)
        assert len(parts) >= 3
        assert max(p["tiles"] for p in parts) <= total // 3 + 40
        assert sum(p["tiles"] for p in parts) == total
        # Les bandes se touchent : le sud de l'une est le nord de la suivante, de la première (nord du monde) à la dernière (sud).
        assert parts[0]["bounds"][3] == pytest.approx(relief.MAX_LAT, abs=1e-5) and parts[-1]["bounds"][1] == pytest.approx(-relief.MAX_LAT, abs=1e-5)
        for upper, lower in zip(parts, parts[1:]):
            assert upper["bounds"][1] == pytest.approx(lower["bounds"][3], abs=1e-5)
        self.check(parts, tiles, relief.WORLD)

    def test_a_zone_layer_keeps_its_own_longitudes_and_latitudes(self):
        zone = (-18.0, 14.0, 62.0, 48.0)
        tiles = {10: [(x, y) for y in range(300, 340) for x in range(480, 520)]}
        tiles = {10: [(x, y) for x, y in tiles[10] if relief.in_bounds(zone, 10, x, y)]}
        parts = relief.plan_layer("zone", (10, 10), zone, tiles, max_files=max(1, len(tiles[10]) // 2 + 5))
        assert all(p["bounds"][0] == zone[0] and p["bounds"][2] == zone[2] for p in parts)
        assert parts[0]["bounds"][3] == zone[3] and parts[-1]["bounds"][1] == zone[1]
        self.check(parts, tiles, zone)

    def test_a_zoom_without_land_costs_nothing(self):
        parts = relief.plan_layer("monde", (0, 2), relief.WORLD, {0: [(0, 0)], 1: [], 2: []}, max_files=5)
        assert len(parts) == 1 and parts[0]["zooms"] == [0, 2] and parts[0]["tiles"] == 1

    def test_the_default_layers_fit_the_world_and_keep_the_workers_few(self):
        # Les comptes mesurés le 2 décembre 2026 (OpenStreetMap simplifié ; polygones complets pour le zoom 10) : 11 664 tuiles de terre
        # jusqu'au zoom 7 pour le monde, 16 688 au zoom 8 sans l'Antarctique (30 574 avec), 11 466 au zoom 9 dans la zone large, 20 316 au
        # zoom 10 dans la zone fine. Six Workers au total (le plan réel : 11 664, 8 404, 8 284, 11 466, 10 319, 9 997).
        counts = {"monde": 11_664, "monde sauf l'antarctique": 16_688, "europe": 11_466, "mediterranee": 20_316}
        needed = sum(-(-n // relief.MAX_FILES) for n in counts.values())
        assert needed == 6 and sum(counts.values()) == 60_134
        assert counts["monde sauf l'antarctique"] > relief.MAX_FILES  # le zoom 8 seul dépasse un Worker : il faut des bandes
        assert counts["europe"] <= relief.MAX_FILES and counts["monde"] <= relief.MAX_FILES

    def test_the_antarctic_is_left_out_of_the_zoom_8_layer_only(self):
        names = {layer[0]: layer for layer in relief.LAYERS}
        assert names["monde"][1] == (0, 7) and names["monde"][2] == relief.WORLD
        assert names["monde sauf l'antarctique"][1] == (8, 8) and names["monde sauf l'antarctique"][2][1] == -60.0

    def test_the_layers_are_data_not_places(self):
        names = [layer[0] for layer in relief.LAYERS]
        assert names[0] == "monde" and relief.LAYERS[0][2] == relief.WORLD and relief.LAYERS[0][3] == "simplifies"
        for (name, zooms, bounds, kind), (_, next_zooms, _, _) in zip(relief.LAYERS, relief.LAYERS[1:]):
            assert zooms[1] + 1 == next_zooms[0]  # les couches se suivent sans trou ni recouvrement de zoom
            assert kind in ("simplifies", "complets")
            west, south, east, north = bounds
            assert -180 <= west < east <= 180 and -relief.MAX_LAT <= south < north <= relief.MAX_LAT
        assert relief.LAYERS[-1][1][1] == relief.MAX_ZOOM == 10
        # Des régions seulement, jamais un lieu précis : le nom d'une couche est une zone large.
        assert all(len(name.split(",")) <= 3 and name == name.lower() for name in names)

    def test_plan_numbers_the_parts_and_names_their_workers(self, monkeypatch):
        layers = (("monde", (0, 1), relief.WORLD, "simplifies"), ("zone", (2, 2), (-30.0, 0.0, 30.0, 50.0), "complets"))
        coast = relief.Coast([square(-1e7, -1e7, 1e7, 1e7)])
        monkeypatch.setattr(relief, "coast_for", lambda kind, dirs, bounds, zoom=0: coast)
        result = relief.plan({}, layers=layers, max_files=5, log=lambda *_: None)
        parts = result["parts"]
        assert [p["number"] for p in parts] == list(range(1, len(parts) + 1))
        assert parts[0]["worker"] == "mawsim-relief" and parts[1]["worker"] == "mawsim-relief-2"
        assert parts[0]["polygons"] == "simplifies" and parts[-1]["polygons"] == "complets"
        assert result["files"] == sum(p["tiles"] for p in parts) and result["max_zoom"] == 2
        assert all(p["tiles"] <= 5 for p in parts)

    def test_worker_names(self):
        assert [relief.worker_name(n) for n in (1, 2, 12)] == ["mawsim-relief", "mawsim-relief-2", "mawsim-relief-12"]


class TestEssaiCroise:
    def test_the_shared_sample_agrees_with_the_rule_of_the_parts(self, tmp_path):
        plan = {"max_zoom": 2, "parts": [
            {"number": 1, "worker": "mawsim-relief", "zooms": [0, 1], "bounds": [-180.0, -85.06, 180.0, 85.06], "tiles": 0},
            {"number": 2, "worker": "mawsim-relief-2", "zooms": [2, 2], "bounds": [0.0, 0.0, 90.0, 66.0], "tiles": 0}]}
        sample = relief.sample_tiles(plan, 300)
        assert len(sample) > 50 and sample == sorted(sample)
        for z, x, y, number in sample:
            part = relief.part_of(plan["parts"], z, x, y)
            assert number == (part["number"] if part else 0)
        assert {n for *_, n in sample} == {0, 1, 2}  # des tuiles rangées dans chaque partie, et hors partie (zoom 3 et au-delà)
        assert any(z > 2 for z, *_ in sample)

    def test_the_command_writes_the_manifest_and_the_tiles(self, tmp_path):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({**PLAN, "parts": [{**p, "polygons": "simplifies"} for p in PLAN["parts"]]}), encoding="utf-8")
        out = tmp_path / "partage.json"
        assert relief.main(["partage", str(plan), "--tuiles", "50", "--sortie", str(out)]) == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["manifest"]["kind"] == "relief" and data["manifest"]["parts"][0]["base"].startswith("https://mawsim-relief.")
        assert all(len(row) == 4 for row in data["tiles"])


# --- les tuiles --------------------------------------------------------------------------------------------------------------------------

def aws_tile(value):
    return relief.encode(np.full((256, 256), float(value)))


class TestTuiles:
    def test_a_tile_of_sea_is_not_published(self):
        coast = relief.Coast([island_over(4, 3, 5)])
        png, state = relief.make_tile(4, 12, 12, coast, lambda *a: pytest.fail("AWS n'est pas lu pour une tuile de mer"))
        assert (png, state) == (None, "mer")

    def test_a_tile_of_land_is_the_land_altitude_and_a_flat_sea(self):
        coast = relief.Coast([island_over(4, 3, 5, 0.5)])
        png, state = relief.make_tile(4, 3, 5, coast, lambda *a: aws_tile(250.0))
        assert state == "terre"
        heights = relief.decode(png)
        assert heights[100, 10] == 250.0 and heights[100, 245] == 0.0 and 0.0 <= heights[100, 128] <= 250.0

    def test_a_sea_floor_under_a_sea_tile_never_shows(self):
        coast = relief.Coast([island_over(4, 3, 5, 0.25)])
        png, _ = relief.make_tile(4, 3, 5, coast, lambda *a: aws_tile(-2000.0))
        assert relief.decode(png)[:, 200:].max() == 0.0 and relief.decode(png)[:, 200:].min() == 0.0

    def test_a_hole_in_aws_under_land_is_reported(self):
        coast = relief.Coast([island_over(4, 3, 5, 1.0)])
        _, state = relief.make_tile(4, 3, 5, coast, lambda *a: aws_tile(0.0))
        assert state == "suspecte"

    def test_aws_is_fetched_with_retries_and_a_name(self, monkeypatch):
        calls = []

        class Response:
            def __init__(self, data):
                self.data = data

            def read(self):
                return self.data

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(request, timeout):
            calls.append((request.full_url, request.get_header("User-agent"), timeout))
            if len(calls) < 3:
                raise urllib.error.URLError("coupure")
            return Response(b"png")

        monkeypatch.setattr(relief.time, "sleep", lambda s: None)
        assert relief.fetch_tile(7, 67, 49, opener=opener) == b"png"
        assert calls[0][0] == "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/7/67/49.png"
        assert calls[0][1] == "mawsim-atelier" and len(calls) == 3

    def test_a_404_is_an_absent_tile_not_a_retry(self, monkeypatch):
        calls = []

        def opener(request, timeout):
            calls.append(1)
            raise urllib.error.HTTPError(request.full_url, 404, "absent", {}, None)

        with pytest.raises(relief.TileAbsent):
            relief.fetch_tile(7, 67, 49, opener=opener)
        assert len(calls) == 1

    def test_the_fetched_tile_is_kept_in_the_cache_folder(self, tmp_path):
        class Response:
            def read(self):
                return b"png"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        assert relief.fetch_tile(1, 0, 0, str(tmp_path), opener=lambda r, timeout: Response()) == b"png"
        assert relief.fetch_tile(1, 0, 0, str(tmp_path), opener=lambda r, timeout: pytest.fail("lu deux fois")) == b"png"


class TestPartie:
    @pytest.fixture
    def coast(self):
        return relief.Coast([square(*relief.tile_box(5, 16, 10)[:2], *relief.tile_box(5, 17, 11)[2:])])  # un carré de 2 x 2 tuiles du zoom 5

    def part(self):
        return {"number": 1, "zooms": [5, 6], "bounds": list(relief.WORLD), "tiles": 0}

    def test_only_land_tiles_are_written_and_counted(self, coast, tmp_path):
        files, size, suspect, failed = relief.build_part(self.part(), coast, str(tmp_path), lambda z, x, y: aws_tile(100.0), workers=4, log=lambda *_: None)
        written = sorted(os.path.relpath(os.path.join(d, f), tmp_path).replace(os.sep, "/") for d, _, names in os.walk(tmp_path) for f in names)
        assert files == len(written) and files > 0 and suspect == [] and failed == []
        assert all(name.startswith(("5/", "6/")) for name in written)
        assert "5/16/10.png" in written and "5/20/10.png" not in written

    def test_a_tile_aws_does_not_have_is_left_out_and_the_part_still_goes_on(self, coast, tmp_path):
        def fetch(z, x, y):
            if (z, x, y) == (5, 16, 10):
                raise relief.TileAbsent("5/16/10 : 404")
            return aws_tile(10.0)

        files, _, _, failed = relief.build_part(self.part(), coast, str(tmp_path), fetch, workers=2, log=lambda *_: None)
        assert failed == [] and not os.path.exists(tmp_path / "5" / "16" / "10.png") and files > 0

    def test_a_failure_is_reported_so_the_part_is_refused(self, coast, tmp_path):
        def fetch(z, x, y):
            raise OSError("coupure")

        files, _, _, failed = relief.build_part(self.part(), coast, str(tmp_path), fetch, workers=2, log=lambda *_: None)
        assert files == 0 and len(failed) > 0 and "coupure" in failed[0][1]

    def test_the_tiles_of_a_part_are_the_ones_its_rule_gives(self, coast, tmp_path):
        west = {"number": 3, "zooms": [6, 6], "bounds": [-180.0, -85.0, 0.0, 85.0], "tiles": 0}
        assert relief.build_part(west, coast, str(tmp_path / "ouest"), lambda z, x, y: aws_tile(1.0), workers=2, log=lambda *_: None)[0] == 0  # l'îlot est à l'est
        part = {"number": 2, "zooms": [6, 6], "bounds": [0.0, -85.0, 180.0, 85.0], "tiles": 0}
        relief.build_part(part, coast, str(tmp_path), lambda z, x, y: aws_tile(1.0), workers=2, log=lambda *_: None)
        assert os.listdir(tmp_path) == ["6"]  # pas de zoom 5 : hors des zooms de la partie
        written = [(int(x), int(name[:-4])) for x in os.listdir(tmp_path / "6") for name in os.listdir(tmp_path / "6" / x)]
        assert written and all(relief.in_part(part, 6, x, y) for x, y in written)

class TestManifeste:
    PLAN = {"max_zoom": 10, "parts": [
        {"number": 1, "worker": "mawsim-relief", "zooms": [0, 7], "bounds": [-180.0, -85.05, 180.0, 85.05], "tiles": 11664},
        {"number": 2, "worker": "mawsim-relief-2", "zooms": [8, 8], "bounds": [-180.0, -85.05, 180.0, 85.05], "tiles": 10000}]}

    def test_it_tells_the_app_how_to_read_and_where_to_look(self):
        import datetime as dt
        manifest = relief.manifest(self.PLAN, "exemple.workers.dev", dt.datetime(2026, 12, 2, 20, 30, tzinfo=dt.timezone.utc))
        assert (manifest["kind"], manifest["encoding"], manifest["tile_size"], manifest["path"]) == ("relief", "terrarium", 256, "{z}/{x}/{y}.png")
        assert (manifest["minzoom"], manifest["maxzoom"], manifest["built"], manifest["version"]) == (0, 10, "2026-12-02T20:30Z", 1)
        assert manifest["parts"][1] == {"base": "https://mawsim-relief-2.exemple.workers.dev/", "zooms": [8, 8], "bounds": [-180.0, -85.05, 180.0, 85.05], "tiles": 10000}
        assert "OpenStreetMap" in manifest["source"] and "Terrain Tiles" in manifest["source"]

    def test_a_missing_tile_inside_a_part_is_sea(self):
        assert relief.manifest(self.PLAN, "s")["sea"] == "absent"


class TestTelechargement:
    def make_zip(self, name):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(f"dossier/{name}.shp", b"shp")
        return buffer.getvalue()

    def test_the_polygons_are_downloaded_once_and_found_under_their_folder(self, tmp_path):
        calls = []

        class Response:
            def __init__(self, data):
                self.data = io.BytesIO(data)

            def read(self, n=-1):
                return self.data.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(request, timeout):
            calls.append(request.full_url)
            name = "simplified_land_polygons" if "simplified" in request.full_url else "land_polygons"
            return Response(self.make_zip(name))

        relief.download_polygons(str(tmp_path), complets=True, opener=opener, log=lambda *_: None)
        assert len(calls) == 2 and not any(f.endswith(".zip") for f in os.listdir(tmp_path))
        assert relief.find_polygons(str(tmp_path / "simplifies"), "simplified_land_polygons").endswith("dossier")
        relief.download_polygons(str(tmp_path), complets=True, opener=opener, log=lambda *_: None)
        assert len(calls) == 2  # déjà là : rien n'est retéléchargé

    def test_the_sources_are_the_osm_land_polygons_in_mercator(self):
        assert relief.OSM_SIMPLIFIES.endswith("simplified-land-polygons-complete-3857.zip")
        assert relief.OSM_COMPLETS.endswith("land-polygons-split-3857.zip")


# --- la publication ------------------------------------------------------------------------------------------------------------------

def write_tiles(folder, names, size=3):
    for name in names:
        path = os.path.join(folder, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as out:
            out.write(b"x" * size)


PLAN = {"max_zoom": 2, "parts": [
    {"number": 1, "worker": "mawsim-relief", "zooms": [0, 1], "bounds": [-180.0, -85.06, 180.0, 85.06], "tiles": 3},
    {"number": 2, "worker": "mawsim-relief-2", "zooms": [2, 2], "bounds": [-180.0, -85.06, 180.0, 85.06], "tiles": 2}]}


class FakeDeploy:
    def __init__(self, ok=True, refused=False):
        self.sent, self.ok, self.refused = [], ok, refused

    def __call__(self, folder):
        if self.refused:
            raise publier.RefusAuthentification(os.path.basename(folder))
        self.sent.append(os.path.basename(folder))
        return self.ok


class TestPublication:
    def tiles(self, tmp_path, number):
        folder = tmp_path / f"tuiles{number}"
        write_tiles(str(folder), ["0/0/0.png", "1/0/0.png", "1/1/0.png"] if number == 1 else ["2/0/1.png", "2/3/1.png"])
        return str(folder)

    def test_the_first_part_carries_the_manifest_the_others_do_not(self, tmp_path):
        folder, count, _, _ = relief_publier.stage(PLAN, PLAN["parts"][0], self.tiles(tmp_path, 1), str(tmp_path / "envoi"), "essai.workers.dev")
        assert count == 3 and sorted(os.listdir(os.path.join(folder, "public"))) == ["0", "1", "_headers", "empreinte.json", "relief.json"]
        manifest = json.load(open(os.path.join(folder, "public", "relief.json"), encoding="utf-8"))
        assert [p["base"] for p in manifest["parts"]] == ["https://mawsim-relief.essai.workers.dev/", "https://mawsim-relief-2.essai.workers.dev/"]
        folder2, _, _, _ = relief_publier.stage(PLAN, PLAN["parts"][1], self.tiles(tmp_path, 2), str(tmp_path / "envoi"), "essai.workers.dev")
        assert "relief.json" not in os.listdir(os.path.join(folder2, "public"))

    def test_a_worker_is_assets_only(self, tmp_path):
        folder, *_ = relief_publier.stage(PLAN, PLAN["parts"][0], self.tiles(tmp_path, 1), str(tmp_path / "envoi"), "essai.workers.dev")
        config = json.load(open(os.path.join(folder, "wrangler.json"), encoding="utf-8"))
        assert config["name"] == "mawsim-relief" and config["assets"] == {"directory": "./public"} and "main" not in config

    def test_the_part_is_sent_then_its_fingerprint_stops_a_second_send(self, tmp_path):
        deploy, served = FakeDeploy(), {}

        def run(deploy_):
            def read(url):
                return served[url]
            return relief_publier.publish(PLAN, PLAN["parts"][1], self.tiles(tmp_path, 2), str(tmp_path / "envoi"), "essai.workers.dev", deploy=deploy_, read=read)

        assert run(deploy) == 0 and deploy.sent == ["mawsim-relief-2"]
        marker = json.load(open(tmp_path / "envoi" / "mawsim-relief-2" / "public" / "empreinte.json", encoding="utf-8"))
        served["https://mawsim-relief-2.essai.workers.dev/empreinte.json"] = marker
        again = FakeDeploy()
        assert run(again) == 0 and again.sent == []

    def test_a_part_with_the_wrong_number_of_tiles_is_refused(self, tmp_path, capsys):
        tiles = self.tiles(tmp_path, 1)
        write_tiles(tiles, ["1/1/1.png"])
        deploy = FakeDeploy()
        assert relief_publier.publish(PLAN, PLAN["parts"][0], tiles, str(tmp_path / "envoi"), "s", deploy=deploy) == 1
        assert deploy.sent == [] and "le plan en annonce 3" in capsys.readouterr().out

    def test_a_tile_outside_its_part_is_refused(self, tmp_path, capsys):
        tiles = str(tmp_path / "hors")
        write_tiles(tiles, ["2/0/1.png", "3/0/0.png"])
        assert relief_publier.publish(PLAN, PLAN["parts"][1], tiles, str(tmp_path / "envoi"), "s", deploy=FakeDeploy()) == 1
        assert "hors de la partie 2" in capsys.readouterr().out

    def test_a_part_over_the_margin_is_refused_before_any_send(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(publier, "MARGE_FICHIERS", 4)
        deploy = FakeDeploy()
        assert relief_publier.publish(PLAN, PLAN["parts"][0], self.tiles(tmp_path, 1), str(tmp_path / "envoi"), "s", deploy=deploy) == 1  # 3 + 3 > 4
        assert deploy.sent == [] and "marge" in capsys.readouterr().out

    def test_a_file_over_the_size_limit_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(publier, "LIMITE_OCTETS", 2)
        assert relief_publier.publish(PLAN, PLAN["parts"][1], self.tiles(tmp_path, 2), str(tmp_path / "envoi"), "s", deploy=FakeDeploy()) == 1

    def test_a_failed_send_and_a_refused_token_are_failures(self, tmp_path):
        for deploy in (FakeDeploy(ok=False), FakeDeploy(refused=True)):
            assert relief_publier.publish(PLAN, PLAN["parts"][1], self.tiles(tmp_path, 2), str(tmp_path / "envoi"), "s", deploy=deploy, read=lambda url: {}[url]) == 1

    def test_without_sending_the_folder_is_ready_and_nothing_is_sent(self, tmp_path):
        deploy = FakeDeploy()
        assert relief_publier.publish(PLAN, PLAN["parts"][1], self.tiles(tmp_path, 2), str(tmp_path / "envoi"), "s", sans_envoi=True, deploy=deploy) == 0
        assert deploy.sent == [] and (tmp_path / "envoi" / "mawsim-relief-2" / "public" / "2").is_dir()

    def test_the_command_line_needs_the_account_subdomain_to_send(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("CLOUDFLARE_SOUS_DOMAINE", raising=False)
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps(PLAN), encoding="utf-8")
        assert relief_publier.main([str(plan), "2", self.tiles(tmp_path, 2), "--dossier", str(tmp_path / "e")]) == 1
        assert "CLOUDFLARE_SOUS_DOMAINE absent" in capsys.readouterr().out
        assert relief_publier.main([str(plan), "2", self.tiles(tmp_path, 2), "--dossier", str(tmp_path / "e"), "--sans-envoi"]) == 0
        assert relief_publier.main([str(plan), "9", self.tiles(tmp_path, 2), "--sans-envoi"]) == 1


class TestEntreeDIndex:
    BASE = "https://mawsim-relief.essai.workers.dev/"

    def manifest(self):
        return {"kind": "relief", "parts": [{"base": self.BASE}], "source": "Relief : Terrain Tiles"}

    def test_the_entry_is_written_from_the_manifest_when_it_answers(self):
        index = {"layers": {}}
        publier.add_relief(index, None, "essai.workers.dev", read=lambda url: self.manifest() if url == self.BASE + "relief.json" else pytest.fail(url))
        assert index["layers"]["relief"] == {"kind": "relief", "base": self.BASE, "latest": "relief.json", "source": "Relief : Terrain Tiles", "kept": True}

    def test_it_is_taken_from_the_online_index_when_the_manifest_does_not_answer(self):
        live = {"layers": {"relief": {"kind": "relief", "base": self.BASE, "latest": "relief.json", "kept": True}}}
        index = {"layers": {}}

        def read(url):
            raise OSError("injoignable")

        publier.add_relief(index, live, "essai.workers.dev", read=read)
        assert index["layers"]["relief"] == live["layers"]["relief"]

    def test_without_manifest_nor_online_entry_there_is_no_entry(self):
        index = {"layers": {}}
        publier.add_relief(index, {}, "essai.workers.dev", read=lambda url: (_ for _ in ()).throw(OSError("non")))
        assert "relief" not in index["layers"]

    def test_a_manifest_that_is_not_a_relief_one_is_not_believed(self):
        index = {"layers": {}}
        publier.add_relief(index, None, "essai.workers.dev", read=lambda url: {"kind": "autre", "parts": [1]})
        publier.add_relief(index, None, "essai.workers.dev", read=lambda url: {"kind": "relief", "parts": []})
        assert "relief" not in index["layers"]

    def test_the_worker_name_is_the_first_part_of_the_plan(self):
        assert publier.RELIEF_WORKER == relief.WORKER == "mawsim-relief"


# --- le workflow ----------------------------------------------------------------------------------------------------------------------

class TestWorkflow:
    @pytest.fixture(scope="class")
    def flow(self):
        with open(WORKFLOW, encoding="utf-8") as source:
            return yaml.safe_load(source)

    def test_it_is_started_by_hand_only(self, flow):
        triggers = flow.get(True, flow.get("on"))  # PyYAML lit "on" comme True
        assert list(triggers) == ["workflow_dispatch"]

    def test_the_first_part_goes_last_and_only_after_the_others(self, flow):
        jobs = flow["jobs"]
        assert set(jobs) == {"plan", "fabriquer", "premiere"}
        assert jobs["fabriquer"]["needs"] == "plan" and jobs["premiere"]["needs"] == ["plan", "fabriquer"]
        assert jobs["fabriquer"]["strategy"]["fail-fast"] is False
        assert "needs.fabriquer.result == 'success'" in jobs["premiere"]["if"] and "skipped" in jobs["premiere"]["if"]

    def test_it_runs_the_scripts_of_the_workshop(self, flow):
        runs = "\n".join(step.get("run", "") for job in flow["jobs"].values() for step in job["steps"])
        for command in ("relief.py telecharger", "relief.py plan", "relief.py matrice", "relief.py fabriquer", "relief_publier.py plan.json"):
            assert command in runs
        assert "requirements-relief.txt" in runs

    def test_the_account_secrets_are_read_not_written(self, flow):
        text = open(WORKFLOW, encoding="utf-8").read()
        for name in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_SOUS_DOMAINE"):
            assert f"secrets.{name}" in text
        assert "wrangler login" not in text and "gh workflow run" not in text

    def test_the_matrix_command_lists_every_part_but_the_first(self, tmp_path, capsys):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({**PLAN, "parts": [{**p, "polygons": "simplifies"} for p in PLAN["parts"]]}), encoding="utf-8")
        assert relief.main(["matrice", str(plan)]) == 0
        assert json.loads(capsys.readouterr().out) == {"include": [{"numero": 2, "worker": "mawsim-relief-2", "polygones": "simplifies"}]}
        assert relief.main(["parties", str(plan)]) == 0
        assert [p["numero"] for p in json.loads(capsys.readouterr().out)] == [1, 2]


# --- la reprise : le plan et la fabrication comptent les mêmes tuiles, et on peut ne refaire que certaines parties -----------------------------

def write_land_shapefile(folder, name, squares):
    """Un shapefile de carrés de terre en Mercator (pyshp), comme ceux d'OpenStreetMap."""
    shapefile = pytest.importorskip("shapefile")
    os.makedirs(folder, exist_ok=True)
    with shapefile.Writer(os.path.join(folder, name), shapeType=shapefile.POLYGON) as writer:
        writer.field("id", "N")
        for index, (left, bottom, right, top) in enumerate(squares):
            writer.poly([[[left, bottom], [left, top], [right, top], [right, bottom], [left, bottom]]])
            writer.record(index)


class TestReprise:
    def test_polygons_are_read_with_a_margin_of_one_tile(self, tmp_path):
        z = 6
        size = 2 * relief.ORIGIN / 2 ** z
        near = (0.0, 0.0, size / 10, size / 10)  # juste au nord-est de l'origine
        # Un carré à moins d'une tuile du zoom 6 au nord de la zone, et un autre à plus d'une tuile et demie.
        north = relief.merc(0.0, 10.0)[1]
        close = (0.0, north + size / 2, size / 10, north + size / 2 + size / 10)
        far = (0.0, north + 3 * size, size / 10, north + 3 * size + size / 10)
        write_land_shapefile(str(tmp_path), "simplified_land_polygons", [near, close, far])
        folder = str(tmp_path)
        none = relief.load_polygons(folder, "simplified_land_polygons", (-5.0, -5.0, 5.0, 10.0))
        wide = relief.load_polygons(folder, "simplified_land_polygons", (-5.0, -5.0, 5.0, 10.0), margin=size)
        assert len(none) == 1 and len(wide) == 2  # le carré proche entre avec la marge, le lointain jamais

    def test_the_part_reads_the_land_that_only_sits_in_the_overhang_of_its_edge_tile(self, tmp_path):
        """La partie 3 du 3 décembre 2026 : une tuile de centre dans la bande, dont la terre est dans le débord au-delà du bord de la bande,
        était comptée par le plan (zone de la couche) et pas par la fabrication (zone de la partie)."""
        z = 6
        size = 2 * relief.ORIGIN / 2 ** z
        x, y = 40, 20  # une tuile du zoom 6
        left, bottom, right, top = relief.tile_box(z, x, y)
        # Terre dans la moitié nord de la tuile ; la bande s'arrête à son centre (centre dans la bande, mais la bande ne couvre que le sud de la tuile).
        island = (left + size / 4, (bottom + top) / 2 + size / 8, left + size / 2, top - size / 8)
        write_land_shapefile(str(tmp_path / "simplifies"), "simplified_land_polygons", [island])
        centre_lon, centre_lat = relief.tile_center(z, x, y)
        band = [-180.0, -85.0, 180.0, centre_lat + 0.1]  # la bande dépasse le centre de la tuile d'un dixième de degré : le nord de la tuile est hors bande
        dirs = {"simplifies": str(tmp_path / "simplifies"), "complets": None}
        by_layer = relief.coast_for("simplifies", dirs, (-180.0, -85.0, 180.0, 85.0), z).land_tiles(z, (-180.0, -85.0, 180.0, 85.0))
        by_part = relief.coast_for("simplifies", dirs, band, z).land_tiles(z, band)
        assert (x, y) in by_layer
        assert [t for t in by_layer if relief.in_bounds(band, z, *t)] == by_part

    def test_selection_of_parts(self):
        plan = {"parts": [{"number": n} for n in range(1, 7)]}
        assert relief.parse_selection("", plan) is None and relief.parse_selection("toutes", plan) is None
        assert relief.parse_selection("3,1", plan) == {1, 3} and relief.parse_selection("3 1", plan) == {1, 3}
        with pytest.raises(SystemExit, match="inconnue : 9"):
            relief.parse_selection("3,9", plan)
        with pytest.raises(SystemExit, match="illisibles"):
            relief.parse_selection("trois", plan)

    def test_the_matrix_and_the_first_part_follow_the_selection(self, tmp_path, capsys):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({**PLAN, "parts": [{**p, "polygons": "simplifies"} for p in PLAN["parts"]]}), encoding="utf-8")
        assert relief.main(["matrice", str(plan), "--parties", "1"]) == 0
        assert json.loads(capsys.readouterr().out) == {"include": []}  # la 1 seule : rien dans la matrice
        assert relief.main(["premiere", str(plan), "--parties", "1"]) == 0 and capsys.readouterr().out.strip() == "oui"
        assert relief.main(["matrice", str(plan), "--parties", "2"]) == 0 and len(json.loads(capsys.readouterr().out)["include"]) == 1
        assert relief.main(["premiere", str(plan), "--parties", "2"]) == 0 and capsys.readouterr().out.strip() == "non"
        assert relief.main(["premiere", str(plan)]) == 0 and capsys.readouterr().out.strip() == "oui"

    def test_the_workflow_takes_the_parts_to_redo(self):
        with open(WORKFLOW, encoding="utf-8") as source:
            flow = yaml.safe_load(source)
        inputs = flow.get(True, flow.get("on"))["workflow_dispatch"]["inputs"]
        assert inputs["parties"]["default"] == "" and inputs["parties"]["type"] == "string"
        plan_step = next(step for step in flow["jobs"]["plan"]["steps"] if step.get("id") == "matrice")
        assert "--parties" in plan_step["run"] and "relief.py premiere" in plan_step["run"] and plan_step["env"]["PARTIES"] == "${{ inputs.parties }}"
        assert "needs.plan.outputs.premiere == 'oui'" in flow["jobs"]["premiere"]["if"]

    def test_a_part_with_a_tile_less_than_the_plan_is_published_with_the_gap_told(self, tmp_path, capsys):
        part = {**PLAN["parts"][0], "tiles": 4}  # le plan en annonce 4, la fabrication en a 3
        tiles = str(tmp_path / "t")
        write_tiles(tiles, ["0/0/0.png", "1/0/0.png", "1/1/0.png"])
        assert relief_publier.publish(PLAN, part, tiles, str(tmp_path / "envoi"), "s", sans_envoi=True) == 0
        assert "1 tuile(s) de moins que le plan (4)" in capsys.readouterr().out
        marker = json.loads((tmp_path / "envoi" / "mawsim-relief" / "public" / "empreinte.json").read_text(encoding="utf-8"))
        assert marker["ecart"] == -1

    def test_a_tile_beyond_the_plan_is_still_refused(self, tmp_path, capsys):
        part = {**PLAN["parts"][0], "tiles": 2}
        tiles = str(tmp_path / "t")
        write_tiles(tiles, ["0/0/0.png", "1/0/0.png", "1/1/0.png"])
        assert relief_publier.publish(PLAN, part, tiles, str(tmp_path / "envoi"), "s", sans_envoi=True) == 1
        assert "une tuile hors du plan" in capsys.readouterr().out
