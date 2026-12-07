"""Essais sans réseau du masque de la mer (masque.py, masque_publier.py, masque.yml) : la grille et ses niveaux, le dessin, la règle des
350 m (une lagune derrière un chenal étroit reste fermée, une passe large reste ouverte), le calcul par tuiles identique au calcul d'un
seul tenant, le codage, la fabrication entière sur de petits niveaux (comptes, tuiles absentes, manifeste), la publication et le workflow."""
import io
import json
import math
import os

import numpy as np
import pytest
from PIL import Image

import masque
import relief

shapely = pytest.importorskip("shapely")
pytest.importorskip("scipy")

ORIGIN = relief.ORIGIN


def box_px(lvl, left, top, right, bottom):
    """Un rectangle en mètres Mercator, donné en pixels globaux du niveau (colonnes, lignes)."""
    size = masque.pixel_size(lvl)
    return shapely.box(-ORIGIN + left * size, ORIGIN - bottom * size, -ORIGIN + right * size, ORIGIN - top * size)


def polygon_px(lvl, points):
    size = masque.pixel_size(lvl)
    return shapely.Polygon([(-ORIGIN + x * size, ORIGIN - y * size) for x, y in points])


def lonlat_px(lvl, col, row):
    """(longitude, latitude) du centre du pixel global (col, row) du niveau."""
    n = lvl["size"] * 2 ** lvl["zoom"]
    lon = (col + 0.5) / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (row + 0.5) / n))))
    return lon, lat


def coast_file(tmp_path, geoms, name="cote.pkl"):
    path = str(tmp_path / name)
    masque.save_coast(geoms, path)
    return path


# --- la grille ----------------------------------------------------------------------------------------------------------------------

class TestGrid:
    def test_the_levels_nest_four_by_four(self):
        zooms = [masque.pixel_zoom(lvl) for lvl in masque.LEVELS]
        assert zooms == [0, 8, 10, 12]
        sizes = [masque.pixel_size(lvl) for lvl in masque.LEVELS]
        assert sizes[0] / sizes[1] == pytest.approx(256) and sizes[1] / sizes[2] == pytest.approx(4) and sizes[2] / sizes[3] == pytest.approx(4)
        # Une tuile d'un niveau couvre un nombre entier de pixels du niveau plus large : une tuile uniforme y laisse des pixels entiers.
        for coarse, finer in zip(masque.LEVELS, masque.LEVELS[1:]):
            covered = finer["size"] * masque.pixel_size(finer) / masque.pixel_size(coarse)
            assert covered == pytest.approx(round(covered)) and round(covered) >= 1

    def test_the_fine_zone_is_the_relief_zone_snapped_on_zoom_8(self):
        west, south, east, north = masque.ZONE
        assert west == pytest.approx(-18.28125) and east == pytest.approx(61.875)
        assert south == pytest.approx(relief.row_latitude(8, 118)) and north == pytest.approx(relief.row_latitude(8, 89))
        zones = masque.zone_tiles(masque.ZONE, 8)
        assert len(zones) == 57 * 29 == len(masque.zone_tiles(masque.RELIEF_ZONE, 8))
        # Les tuiles du zoom 9 de centre dans la zone sont exactement les filles de celles du zoom 8.
        fine = {(x, y) for x in masque.tile_columns(10, masque.ZONE) for y in masque.tile_rows(10, masque.ZONE)}
        assert fine == {(4 * x + i, 4 * y + j) for x, y in zones for i in range(4) for j in range(4)}
        assert masque.level("fin")["zoom"] == 10 and masque.level("fin")["size"] == 1024

    def test_the_radius_is_350_m_on_the_ground(self):
        fine = masque.level("fin")
        assert float(masque.radius_px(fine, 0.0)) == pytest.approx(350 / 38.2185, rel=1e-4)
        assert float(masque.radius_px(fine, 37.0)) == pytest.approx(11.468, abs=0.01)
        assert masque.steps_for(11.47) == 6 and masque.steps_for(1.0) == 2
        assert masque.steps_rows([1.0, 11.47, 13.4]).tolist() == [2, 6, 7]  # ligne par ligne, comme le rayon
        # La marge couvre le rayon, les pas des angles et la côte au plus grand rayon du niveau.
        assert masque.margin_for(fine, 49.0) == 14 + 7 + 2

    def test_row_latitudes_follow_mercator(self):
        fine = masque.level("fin")
        n = fine["size"] * 2 ** fine["zoom"]
        assert masque.row_latitudes(fine, n // 2, 1)[0] == pytest.approx(-math.degrees(math.atan(math.sinh(math.pi / n))), abs=1e-9)
        assert abs(masque.row_latitudes(fine, -5, 1)[0]) < 85.06  # bornée à la grille


# --- le dessin --------------------------------------------------------------------------------------------------------------------------

class TestDrawing:
    def test_half_a_pixel_of_land_is_eight_sixteenths(self):
        fine = masque.level("fin")
        col, row = 4_400_000, 1_600_000
        half = box_px(fine, col + 2, row, col + 2.5, row + 6)  # la moitié ouest de la colonne col + 2, sur six lignes
        whole = box_px(fine, col + 4, row + 1, col + 6, row + 3)
        coast = relief.Coast([half, whole])
        land = masque.draw_land(coast, fine, col, row, 8, 8)
        assert land.dtype == np.uint8 and land.shape == (8, 8)
        assert (land[0:6, 2] == 8).all() and land[6:, 2].sum() == 0
        assert (land[1:3, 4:6] == masque.FULL).all()
        assert land.sum() == 6 * 8 + 4 * masque.FULL

    def test_a_hole_is_water(self):
        fine = masque.level("fin")
        col, row = 4_400_000, 1_600_000
        outer = box_px(fine, col - 10, row - 10, col + 20, row + 20)
        hole = box_px(fine, col + 2, row + 2, col + 5, row + 5)
        coast = relief.Coast([outer.difference(hole)])
        land = masque.draw_land(coast, fine, col, row, 8, 8)
        assert (land[2:5, 2:5] == 0).all() and land.sum() == (64 - 9) * masque.FULL

    def test_no_polygon_is_sea_and_a_window_inside_one_is_land(self):
        fine = masque.level("fin")
        col, row = 4_400_000, 1_600_000
        coast = relief.Coast([box_px(fine, col, row, col + 100, row + 100)])
        assert masque.draw_land(coast, fine, col + 10, row + 10, 8, 8) == "terre"
        assert masque.draw_land(coast, fine, col + 500, row, 8, 8) == "mer"
        assert (masque.land_array("terre", 3, 4) == masque.FULL).all() and not masque.land_array("mer", 3, 4).any()


# --- la règle des 350 m ----------------------------------------------------------------------------------------------------------------

def channel_map(width, radius=11.47):
    """Une mer à droite, une lagune à gauche, reliées par un chenal de [width] pixels d'eau entière (tableau de seizièmes)."""
    land = np.full((200, 300), masque.FULL, dtype=np.uint8)
    land[:, 200:] = 0  # la mer
    land[40:160, 20:120] = 0  # la lagune
    top = 100 - width // 2
    land[top:top + width, 120:200] = 0  # le chenal
    seeds = np.zeros_like(land, dtype=bool)
    seeds[100, 280] = True
    return land, np.full(200, radius), seeds


class TestRule:
    def test_a_channel_narrower_than_twice_350_m_links_nothing(self):
        # À 37° N, un pixel fait 30,5 m : 22 pixels font 671 m (fermé), 23 pixels 702 m (ouvert).
        for width, opened in ((22, False), (23, True)):
            land, radius, seeds = channel_map(width)
            kept = masque.reach_array(land, radius, seeds, masque.steps_for(11.47))
            assert kept[100, 250] and kept[100, 199]  # la mer, jusqu'à la côte
            assert kept[100, 70] == opened, width

    def test_the_sea_keeps_its_edge_up_to_the_coast_but_a_closed_lagoon_does_not(self):
        land, radius, seeds = channel_map(10)
        land[60, 199] = 8  # un pixel de côte (moitié terre) contre la mer
        land[60, 119] = 8  # un autre contre la lagune fermée
        kept = masque.reach_array(land, radius, seeds, 6)
        assert kept[60, 199] and not kept[60, 119]
        assert kept[:, 200:].all()  # toute la mer, même à moins du rayon de la côte
        assert not kept[40:160, 20:120].any()

    def test_no_seed_means_nothing_is_open(self):
        land, radius, seeds = channel_map(40)
        assert not masque.reach_array(land, radius, np.zeros_like(seeds), 6).any()


# --- le calcul par tuiles est celui d'un seul tenant ------------------------------------------------------------------------------------

AREA = 512  # le domaine de la scène, en pixels du zoom 12 sur un côté
BOUNDS = (19.0, 36.0, 21.0, 38.0)
X0, Y0 = 4550 * 128, 3188 * 128  # son coin en haut à gauche, en pixels du zoom 12 (37° N, 20° E, en pleine mer)


def fine_of(size):
    """Le niveau fin de la scène : le pixel du zoom 12, comme le vrai, en tuiles de [size] pixels (128 : zoom 13 ; 256 : zoom 12)."""
    return {"id": "fin", "zoom": 12 + int(round(math.log2(256 / size))), "size": size, "bounds": BOUNDS}


FINE = fine_of(128)


def coast_scene():
    """Une côte nord-sud au pixel 380 du domaine (près d'un bord de tuile, 384), une lagune fermée par un chenal de 18 pixels (550 m),
    une lagune ouverte par une passe de 30 pixels (915 m), une baie en biais, une île en losange dans la mer."""
    ox, oy = X0, Y0

    def b(left, top, right, bottom):
        return box_px(FINE, ox + left, oy + top, ox + right, oy + bottom)

    water = shapely.union_all([
        b(120, 60, 250, 200), b(249, 121, 381, 139),  # lagune fermée, chenal de 18 pixels
        b(120, 280, 250, 440), b(249, 335, 381, 365),  # lagune ouverte, passe de 30 pixels
        polygon_px(FINE, [(ox + 381, oy + 460), (ox + 300.3, oy + 497.7), (ox + 381, oy + 541)]),  # baie en biais
    ])
    land = b(-600, -600, 380, 1200).difference(water)
    island = polygon_px(FINE, [(ox + 470.5, oy + 80.2), (ox + 500.7, oy + 110.1), (ox + 470.2, oy + 140.9), (ox + 440.4, oy + 110.6)])
    return [land, island], (ox, oy)


def tiled(tmp_path, geoms, seeds_lonlat, size=128):
    """Les passes A et B sur le domaine découpé en tuiles de [size] pixels, et un anneau d'une tuile : (rouge, eau) du domaine."""
    fine = fine_of(size)
    count = AREA // size
    tiles = [(X0 // size + i, Y0 // size + j) for i in range(count) for j in range(count)]
    ring = masque.ring_of(tiles, 2 ** fine["zoom"])
    lon, lat = seeds_lonlat
    seeds = masque.seeds_by_tile(fine, np.array(lon), np.array(lat), set(tiles) | set(ring))
    surveys, opens, folder, margin, counts = masque.reach_level(fine, tiles, ring, coast_file(tmp_path, geoms, f"cote-{size}.pkl"), seeds,
                                                                str(tmp_path / f"w{size}"), 1, log=lambda *a: None)
    values = {}
    for tile in tiles:
        _, value = masque.finish(masque.finish_task(fine, tile, surveys, opens, folder, margin, None))
        values[tile] = value
    red = np.zeros((AREA, AREA), np.uint8)
    water = np.zeros_like(red)
    for (x, y), value in values.items():
        r, w = masque.expand(value, size)
        top, left = y * size - Y0, x * size - X0
        red[top:top + size, left:left + size] = r
        water[top:top + size, left:left + size] = w
    return red, water, values, margin, counts


def single(geoms, seeds_px, margin, size=128):
    """La même règle sur un seul tableau : le domaine, l'anneau d'une tuile de [size] pixels, et la marge."""
    fine = fine_of(size)
    span = AREA + 2 * size + 2 * margin
    col0, row0 = X0 - size - margin, Y0 - size - margin
    land = masque.land_array(masque.draw_land(relief.Coast(geoms), fine, col0, row0, span, span), span, span)
    radius = masque.radius_px(fine, masque.row_latitudes(fine, row0, span))
    deep = masque.deep_water(land, radius)
    inside = np.zeros_like(deep)
    inside[margin:span - margin, margin:span - margin] = True  # le calcul par tuiles ne relie qu'à travers le domaine et l'anneau
    seeds = np.zeros_like(deep)
    for col, row in seeds_px:
        seeds[row - row0, col - col0] = True
    ndi = masque._ndi()
    labels, _ = ndi.label(deep & inside, structure=masque.four())
    found = np.unique(labels[seeds])
    kept = masque.restore(land, np.isin(labels, found[found > 0]), radius, masque.steps_rows(radius))
    core = (slice(margin + size, margin + size + AREA), slice(margin + size, margin + size + AREA))
    water = masque.WATER[masque.FULL - land[core]]
    return np.where(kept[core], water, 0).astype(np.uint8), water


class TestTiles:
    @pytest.mark.parametrize("size", [128, 256])
    def test_the_tiles_give_exactly_the_single_array(self, tmp_path, size):
        geoms, (ox, oy) = coast_scene()
        seed_px = [(ox + 600, oy + 300)]  # dans l'anneau, à l'est : le départ passe d'une tuile à l'autre
        red, water, values, margin, counts = tiled(tmp_path, geoms, tuple(zip(*[lonlat_px(FINE, c, r) for c, r in seed_px])), size)
        ref_red, ref_water = single(geoms, seed_px, margin, size)
        assert (water == ref_water).all()
        assert (red == ref_red).all(), int((red != ref_red).sum())
        assert counts["genres"]["cote"] >= 2 and counts["jointures"] > 0
        # Ce que la scène doit dire.
        assert red[130, 180] == 0 and water[130, 180] == 255  # la lagune derrière le chenal de 550 m : fermée
        assert red[360, 180] == 255  # la lagune derrière la passe de 915 m : ouverte
        assert red[300, 450] == 255 and red[300, 380] == 255  # la mer, jusqu'au bord de la côte (à 380, un bord de tuile à 384)
        assert water[300, 379] == 0 and water[300, 100] == 0  # la terre
        edge = (water > 0) & (water < 255)
        assert edge[:, 300:381].any() and (red[edge[:, :]] == water[edge]).sum() > 0
        assert ((red == water) | (red == 0)).all()  # chaque pixel est d'une seule eau
        island = (water[80:142, 440:502] < 255) & (water[80:142, 440:502] > 0)
        assert island.any() and (red[80:142, 440:502][island] == water[80:142, 440:502][island]).all()  # la côte de l'île suit la mer

    def test_two_tilings_give_the_same_pixels(self, tmp_path):
        """Le niveau fin passé de 2 048 à 1 024 pixels : les mêmes pixels, quel que soit le découpage (le rayon et les pas pris ligne par ligne)."""
        geoms, (ox, oy) = coast_scene()
        seeds = tuple(zip(*[lonlat_px(FINE, ox + 600, oy + 300)]))
        small = tiled(tmp_path, geoms, seeds, 128)
        large = tiled(tmp_path, geoms, seeds, 256)
        assert (small[0] == large[0]).all() and (small[1] == large[1]).all()

    def test_without_a_seed_in_reach_everything_is_closed(self, tmp_path):
        geoms, _ = coast_scene()
        red, water, _, _, counts = tiled(tmp_path, geoms, ([], []))
        assert not red.any() and water.max() == 255 and counts["morceaux_relies"] == 0

    def test_a_tile_of_closed_water_gets_its_edge_back_from_an_open_neighbour(self, tmp_path):
        """Une tuile toute d'eau non reliée par elle-même (sa voisine porte le départ) : elle est jointe par son bord, donc ouverte."""
        far_land = box_px(FINE, X0 - 2000, Y0 - 2000, X0 - 1000, Y0 - 1000)
        seed_px = [(X0 + 10, Y0 + 10)]
        red, water, values, _, counts = tiled(tmp_path, [far_land], tuple(zip(*[lonlat_px(FINE, c, r) for c, r in seed_px])))
        assert all(value == masque.OPEN for value in values.values()) and counts["genres"] == {"mer": 36}


# --- le codage, les niveaux larges -------------------------------------------------------------------------------------------------------

class TestEncoding:
    def test_red_is_open_sea_green_is_closed_water_blue_is_zero_without_alpha(self):
        red = np.array([[0, 255, 0, 128]] * 4, dtype=np.uint8)
        water = np.array([[0, 255, 255, 128]] * 4, dtype=np.uint8)
        png = masque.encode((red, water), 4)
        image = Image.open(io.BytesIO(png))
        assert image.mode == "RGB" and image.size == (4, 4)
        rgb = np.asarray(image)
        assert (rgb[..., 2] == 0).all() and (rgb[..., 0] == red).all() and (rgb[..., 1] == water - red).all()
        opened, closed = masque.decode(png)
        assert (opened == red).all() and (closed.astype(int) + opened <= 255).all()

    def test_a_uniform_tile_stays_exactly_uniform_in_the_wider_levels(self):
        for value in (masque.LAND, masque.OPEN, masque.CLOSED, (17, 200)):
            assert masque.shrink(value, 4) == value
            red, water = masque.expand(value, 8)
            assert masque.shrink((red, water), 4) == value  # la moyenne de pixels égaux, sans écart d'arrondi
        parts = {(0, 0): masque.CLOSED, (1, 0): masque.OPEN, (0, 1): masque.LAND, (1, 1): masque.LAND}
        red, water = masque.shrink(masque.assemble(parts, 2, 8), 4)
        assert red.shape == (4, 4) and (red[:2, :2] == 0).all() and (water[:2, :2] == 255).all() and (red[:2, 2:] == 255).all()

    def test_the_mean_keeps_red_under_water(self):
        rng = np.random.default_rng(3)
        water = rng.integers(0, 256, (64, 64)).astype(np.uint8)
        red = np.where(rng.random((64, 64)) < 0.5, water, 0).astype(np.uint8)
        small_red, small_water = masque.shrink((red, water), 4)
        assert (small_red <= small_water).all()
        assert small_red[0, 0] == round(red[:4, :4].mean())

    def test_water_sixteenths_in_255ths(self):
        assert masque.WATER[0] == 0 and masque.WATER[masque.FULL] == 255 and masque.WATER[8] == 128 and len(masque.WATER) == 17


# --- les départs -------------------------------------------------------------------------------------------------------------------------

class TestSeeds:
    def test_the_model_sea_and_far_water_where_the_model_has_none(self):
        large = np.zeros((2161, 4320), dtype=bool)
        water = np.zeros_like(large)
        large[90 * 12 + 5 * 12, 180 * 12 + 2 * 12] = True  # (2° E, 5° N) : le large du modèle
        water[90 * 12 + 5 * 12, 180 * 12 + 2 * 12] = True
        # Une mer que le modèle ne voit pas : le point (40° E, 40° N), à 30 km d'une côte ; et (40° E, 40,25° N), à 2 km.
        coast_y = relief.merc(40.0, 40.3)[1]
        land = shapely.box(relief.merc(39.0, 0)[0], coast_y, relief.merc(41.0, 0)[0], relief.merc(0, 41.0)[1])
        coast = relief.Coast([land])
        lon, lat, counts = masque.departs(large, water, coast, (35.0, 35.0, 45.0, 45.0), log=lambda *a: None)
        points = set(zip(np.round(lon, 3).tolist(), np.round(lat, 3).tolist()))
        assert (40.0, 40.0) in points and (40.0, 40.25) not in points  # loin de toute terre, ou trop près
        assert (40.0, 40.5) not in points  # dans la terre
        assert counts["modele"] == 0  # le point du modèle est hors des bornes
        lon, _, counts = masque.departs(large, water, coast, (0.0, 0.0, 10.0, 10.0), log=lambda *a: None)
        assert counts["modele"] == 1 and counts["loin"] == len(lon) - 1

    def test_seeds_are_sorted_by_tile_in_tile_pixels(self):
        fine = masque.level("fin")
        size = fine["size"]
        lon, lat = lonlat_px(fine, size * 813 + 5, size * 597 + 7)
        found = masque.seeds_by_tile(fine, np.array([lon]), np.array([lat]))
        assert list(found) == [(813, 597)] and found[(813, 597)][0][0] == 5 and found[(813, 597)][1][0] == 7
        assert masque.seeds_by_tile(fine, np.array([lon]), np.array([lat]), {(0, 0)}) == {}


# --- la fabrication entière, sur de petits niveaux --------------------------------------------------------------------------------------

SMALL = (
    {"id": "racine", "zoom": 0, "size": 64, "bounds": relief.WORLD},
    {"id": "monde", "zoom": 4, "size": 256, "bounds": relief.WORLD},
    {"id": "zone", "zoom": 6, "size": 256, "bounds": masque.snap((0.0, 0.0, 12.0, 12.0), 6)},
    {"id": "fin", "zoom": 7, "size": 512, "bounds": masque.snap((0.0, 0.0, 12.0, 12.0), 6)},
)


def lookup(out, levels, lon, lat):
    """Ce que lira l'app : la tuile du niveau le plus fin qui porte le point, sinon le niveau plus large (une tuile absente est
    uniforme). Rend (rouge, vert, niveau)."""
    for lvl in reversed(levels):
        z, size = lvl["zoom"], lvl["size"]
        n = 2 ** z
        fx = (lon + 180.0) / 360.0 * n
        fy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
        x, y = int(fx), int(fy)
        if not relief.in_bounds(lvl["bounds"], z, x, y):
            continue
        path = os.path.join(out, str(z), str(x), f"{y}.png")
        if os.path.exists(path):
            rgb = np.asarray(Image.open(path).convert("RGB"))
            px, py = int((fx - x) * size), int((fy - y) * size)
            return int(rgb[py, px, 0]), int(rgb[py, px, 1]), lvl["id"]
    raise AssertionError("aucun niveau ne porte le point : la racine manque")


@pytest.fixture(scope="module")
def small_build(tmp_path_factory):
    root = tmp_path_factory.mktemp("masque")
    world_level, fine_level = SMALL[1], SMALL[3]
    # Dans la zone fine : une île de 120 x 80 km et une lagune fermée en son milieu (un trou du polygone : de la mer pour OSM, sans passage).
    island = shapely.box(*relief.merc(3.0, 4.0), *relief.merc(4.1, 4.7)).difference(shapely.box(*relief.merc(3.4, 4.2), *relief.merc(3.7, 4.45)))
    # Hors de la zone : une île au milieu de l'océan, pour le niveau du monde à sa propre finesse.
    far = shapely.box(*relief.merc(-30.0, 30.0), *relief.merc(-28.0, 31.5))
    seeds = (np.array([2.0, 8.0, -40.0]), np.array([6.0, 2.0, 20.0]))
    out, work = str(root / "tuiles"), str(root / "travail")
    summary = masque.fabriquer({}, None, out, work, 1, log=lambda *a: None, levels=SMALL, world_geoms=[island, far], fine_geoms=[island],
                               seeds=seeds)
    return out, summary


class TestBuild:
    def test_every_published_tile_is_not_uniform_and_the_counts_match(self, small_build):
        out, summary = small_build
        written = {}
        for lvl in SMALL:
            folder = os.path.join(out, str(lvl["zoom"]))
            names = [os.path.join(d, f) for d, _, files in os.walk(folder) for f in files] if os.path.isdir(folder) else []
            written[lvl["id"]] = len(names)
            for name in names:
                opened, closed = masque.decode(open(name, "rb").read())
                assert opened.shape == (lvl["size"], lvl["size"])
                if lvl["id"] != "racine":
                    assert opened.min() != opened.max() or closed.min() != closed.max(), name
        assert written == {name: summary["niveaux"][name]["tuiles"] for name in written}
        assert written["racine"] == 1 and written["fin"] >= 1 and written["zone"] >= 1 and written["monde"] >= 2

    def test_the_app_reads_land_open_sea_and_closed_water_at_every_point(self, small_build):
        out, _ = small_build
        assert lookup(out, SMALL, 3.55, 4.32)[:2] == (0, 255)  # la lagune fermée
        assert lookup(out, SMALL, 3.2, 4.6)[:2] == (0, 0)  # l'île
        assert lookup(out, SMALL, 5.0, 4.4)[:2] == (255, 0)  # la mer à côté de l'île, dans la zone fine
        assert lookup(out, SMALL, 5.0, 4.4)[2] in ("fin", "zone", "monde", "racine")
        assert lookup(out, SMALL, -29.0, 30.7)[:2] == (0, 0)  # l'île hors de la zone, au niveau du monde
        assert lookup(out, SMALL, -29.0, 30.7)[2] == "monde"
        assert lookup(out, SMALL, 100.0, -40.0)[:2] == (255, 0)  # le large, lu à la racine

    def test_an_absent_tile_is_uniform_and_the_wider_level_says_which(self, small_build):
        out, _ = small_build
        for coarse, finer in zip(SMALL, SMALL[1:]):
            ratio = 2 ** (finer["zoom"] - coarse["zoom"])
            piece = coarse["size"] // ratio  # pixels du niveau large par tuile du plus fin
            for fx in range(2 ** finer["zoom"]):
                for fy in range(2 ** finer["zoom"]):
                    if not relief.in_bounds(finer["bounds"], finer["zoom"], fx, fy):
                        continue
                    if os.path.exists(os.path.join(out, str(finer["zoom"]), str(fx), f"{fy}.png")):
                        continue
                    path = os.path.join(out, str(coarse["zoom"]), str(fx // ratio), f"{fy // ratio}.png")
                    if not os.path.exists(path):
                        continue  # absente elle aussi : vérifiée au niveau d'au-dessus
                    opened, closed = masque.decode(open(path, "rb").read())
                    i, j = fx % ratio, fy % ratio
                    block_o = opened[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece]
                    block_c = closed[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece]
                    assert block_o.min() == block_o.max() and block_c.min() == block_c.max(), (finer["id"], fx, fy)

    def test_the_world_inside_the_fine_zone_is_the_mean_of_the_zone(self, small_build):
        out, _ = small_build
        world, zone = SMALL[1], SMALL[2]
        # La lagune fermée est vue par le niveau du monde, mêlée : la moyenne des tuiles de la zone.
        x, y = (int(v) for v in ((3.55 + 180) / 360 * 16, (1 - math.asinh(math.tan(math.radians(4.32))) / math.pi) / 2 * 16))
        opened, closed = masque.decode(open(os.path.join(out, str(world["zoom"]), str(x), f"{y}.png"), "rb").read())
        assert closed.max() > 0  # l'eau fermée de la zone fine est passée au monde
        zx, zy = (int(v) for v in ((3.55 + 180) / 360 * 64, (1 - math.asinh(math.tan(math.radians(4.32))) / math.pi) / 2 * 64))
        z_open, z_closed = masque.decode(open(os.path.join(out, str(zone["zoom"]), str(zx), f"{zy}.png"), "rb").read())
        piece = world["size"] // 4
        block = z_closed.reshape(piece, 4, piece, 4).mean(axis=(1, 3))
        i, j = zx % 4, zy % 4
        assert np.abs(closed[j * piece:(j + 1) * piece, i * piece:(i + 1) * piece].astype(int) - np.rint(block)).max() <= 1

    def test_the_manifest_says_the_levels_and_their_counts(self, small_build):
        out, summary = small_build
        data = json.load(open(os.path.join(out, masque.MANIFEST), encoding="utf-8"))
        assert data["version"] == 1 and data["kind"] == "seamask" and data["encoding"] == "rg-parts"
        assert data["path"] == "{z}/{x}/{y}.png" and data["absent"] == "uniform"
        assert [lvl["id"] for lvl in data["levels"]] == ["racine", "monde", "zone", "fin"]
        assert [lvl["tiles"] for lvl in data["levels"]] == [summary["niveaux"][lvl["id"]]["tuiles"] for lvl in data["levels"]]
        assert data["levels"][3]["tile_size"] == 512 and data["levels"][3]["pixel_zoom"] == 8
        assert data["clearance_m"] == 350.0 and data["far_m"] == 10000.0 and "OpenStreetMap" in data["source"]
        assert data["levels"][2]["bounds"] == [round(v, 6) for v in SMALL[2]["bounds"]]

    def test_the_real_manifest_levels(self):
        tallies = {name: masque.Tally() for name in ("racine", "monde", "zone", "fin")}
        data = masque.manifest(tallies, osm="2026-12-06")
        assert [(lvl["zoom"], lvl["tile_size"], lvl["pixel_zoom"]) for lvl in data["levels"]] == [(0, 256, 0), (6, 1024, 8), (8, 1024, 10), (10, 1024, 12)]
        assert data["levels"][3]["bounds"] == [-18.28125, round(masque.ZONE[1], 6), 61.875, round(masque.ZONE[3], 6)]
        assert data["osm"] == "2026-12-06"


# --- la publication (masque_publier.py) --------------------------------------------------------------------------------------------------

import shutil  # noqa: E402

import masque_publier  # noqa: E402
import publier  # noqa: E402


class FakeDeploy:
    def __init__(self, ok=True, refused=False):
        self.sent, self.ok, self.refused = [], ok, refused

    def __call__(self, folder):
        if self.refused:
            raise publier.RefusAuthentification(os.path.basename(folder))
        self.sent.append(os.path.basename(folder))
        return self.ok


@pytest.fixture
def built(small_build, tmp_path):
    """Une copie du petit masque fabriqué ; ses niveaux sont ceux des essais (SMALL), pas ceux du vrai masque."""
    out, _ = small_build
    copy = str(tmp_path / "tuiles")
    shutil.copytree(out, copy)
    return copy


class TestPublication:
    def test_the_worker_serves_the_tiles_the_manifest_and_its_fingerprint(self, built, tmp_path):
        folder, count, size, deployed = masque_publier.stage(built, str(tmp_path / "envoi"))
        public = os.path.join(folder, "public")
        assert os.path.basename(folder) == "mawsim-masque" and count == len(masque_publier.tile_files(built)) and size > 0
        assert {"_headers", "empreinte.json", "masque.json", "0"} <= set(os.listdir(public))
        assert json.load(open(os.path.join(public, "empreinte.json"), encoding="utf-8"))["empreinte"] == deployed
        headers = open(os.path.join(public, "_headers"), encoding="utf-8").read()
        assert "/masque.json" in headers and "max-age=300" in headers and "max-age=86400" in headers
        assert json.load(open(os.path.join(folder, "wrangler.json"), encoding="utf-8"))["name"] == "mawsim-masque"

    def test_a_new_build_date_alone_does_not_resend(self, built, tmp_path):
        _, _, _, first = masque_publier.stage(built, str(tmp_path / "a"))
        path = os.path.join(built, masque.MANIFEST)
        data = json.load(open(path, encoding="utf-8"))
        data["built"] = "2030-01-01T00:00Z"
        json.dump(data, open(path, "w", encoding="utf-8"))
        _, _, _, second = masque_publier.stage(built, str(tmp_path / "b"))
        assert first == second
        data["clearance_m"] = 351.0
        json.dump(data, open(path, "w", encoding="utf-8"))
        assert masque_publier.stage(built, str(tmp_path / "c"))[3] != first

    def test_a_worker_already_serving_the_same_mask_is_not_sent_again(self, built, tmp_path):
        served = {}
        deploy = FakeDeploy()

        def read(url):
            return served[url]

        assert masque_publier.publish(built, str(tmp_path / "envoi"), "essai.workers.dev", deploy=deploy, read=read) == 0
        assert deploy.sent == ["mawsim-masque"]
        marker = json.load(open(tmp_path / "envoi" / "mawsim-masque" / "public" / "empreinte.json", encoding="utf-8"))
        served["https://mawsim-masque.essai.workers.dev/empreinte.json"] = marker
        again = FakeDeploy()
        assert masque_publier.publish(built, str(tmp_path / "envoi"), "essai.workers.dev", deploy=again, read=read) == 0 and again.sent == []

    def test_wrong_counts_a_stray_tile_or_a_missing_root_are_refused(self, built, tmp_path, capsys):
        manifest = json.load(open(os.path.join(built, masque.MANIFEST), encoding="utf-8"))
        files = masque_publier.tile_files(built)
        assert masque_publier.check(manifest, files) == []
        assert any("le manifeste en annonce" in p for p in masque_publier.check(manifest, files[:-1]))
        assert any("hors des niveaux" in p for p in masque_publier.check(manifest, files + ["3/0/0.png"]))
        assert any("racine" in p for p in masque_publier.check(manifest, [f for f in files if f != "0/0/0.png"]))
        assert masque_publier.check({**manifest, "kind": "relief"}, files) == ["manifeste illisible (genre, version ou niveaux)"]
        os.remove(os.path.join(built, files[-1]))
        deploy = FakeDeploy()
        assert masque_publier.publish(built, str(tmp_path / "envoi"), "s", deploy=deploy) == 1 and deploy.sent == []
        assert "n'est pas publiable" in capsys.readouterr().out

    def test_over_the_file_guard_or_the_size_limit_nothing_is_sent(self, built, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(publier, "MARGE_FICHIERS", 3)
        deploy = FakeDeploy()
        assert masque_publier.publish(built, str(tmp_path / "envoi"), "s", deploy=deploy) == 1 and deploy.sent == []
        assert "marge" in capsys.readouterr().out
        monkeypatch.setattr(publier, "MARGE_FICHIERS", 15000)
        monkeypatch.setattr(publier, "LIMITE_OCTETS", 10)
        assert masque_publier.publish(built, str(tmp_path / "envoi"), "s", deploy=deploy) == 1 and deploy.sent == []

    def test_a_failed_send_and_a_refused_token_are_failures(self, built, tmp_path):
        for deploy in (FakeDeploy(ok=False), FakeDeploy(refused=True)):
            assert masque_publier.publish(built, str(tmp_path / "envoi"), "s", deploy=deploy, read=lambda url: {}[url]) == 1

    def test_the_command_line_needs_the_account_subdomain_to_send(self, built, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("CLOUDFLARE_SOUS_DOMAINE", raising=False)
        assert masque_publier.main([built, "--dossier", str(tmp_path / "e")]) == 1
        assert "CLOUDFLARE_SOUS_DOMAINE absent" in capsys.readouterr().out
        assert masque_publier.main([built, "--dossier", str(tmp_path / "e"), "--sans-envoi"]) == 0
        assert (tmp_path / "e" / "mawsim-masque" / "public" / "masque.json").exists()


# --- l'entrée de l'index (publier.py) ---------------------------------------------------------------------------------------------------

class TestIndexEntry:
    BASE = "https://mawsim-masque.essai.workers.dev/"

    def manifest(self):
        return {"kind": "seamask", "levels": [{"id": "racine"}], "source": "Masque de la mer : côtes"}

    def test_the_entry_is_written_from_the_manifest_when_it_answers(self):
        index = {"layers": {}}
        publier.add_seamask(index, None, "essai.workers.dev",
                            read=lambda url: self.manifest() if url == self.BASE + "masque.json" else pytest.fail(url))
        assert index["layers"]["seamask"] == {"kind": "seamask", "base": self.BASE, "latest": "masque.json",
                                              "source": "Masque de la mer : côtes", "kept": True}

    def test_it_is_taken_from_the_online_index_when_the_manifest_does_not_answer(self):
        live = {"layers": {"seamask": {"kind": "seamask", "base": self.BASE, "latest": "masque.json", "kept": True}}}
        index = {"layers": {}}

        def read(url):
            raise OSError("injoignable")

        publier.add_seamask(index, live, "essai.workers.dev", read=read)
        assert index["layers"]["seamask"] == live["layers"]["seamask"]

    def test_without_manifest_nor_online_entry_there_is_no_entry(self):
        index = {"layers": {}}
        publier.add_seamask(index, {}, "essai.workers.dev", read=lambda url: (_ for _ in ()).throw(OSError("non")))
        assert "seamask" not in index["layers"]

    def test_a_manifest_of_another_kind_is_not_believed(self):
        index = {"layers": {}}
        publier.add_seamask(index, None, "essai.workers.dev", read=lambda url: {"kind": "relief", "levels": [1]})
        publier.add_seamask(index, None, "essai.workers.dev", read=lambda url: {"kind": "seamask", "levels": []})
        assert "seamask" not in index["layers"]

    def test_the_worker_name_is_the_one_of_the_mask(self):
        assert publier.MASQUE_WORKER == masque.WORKER == "mawsim-masque"

    def test_the_index_publication_writes_the_entry(self, small_site, tmp_path, monkeypatch):
        """publier.py --cible cloudflare : l'entrée est écrite à côté de celle du relief, sans envoyer le Worker du masque."""
        import argparse

        monkeypatch.setenv("CLOUDFLARE_SOUS_DOMAINE", "essai.workers.dev")
        site = str(tmp_path / "site")
        shutil.copytree(small_site[0], site)
        deploy = FakeDeploy()

        def read(url):
            if url == self.BASE + "masque.json":
                return self.manifest()
            raise OSError("pas servi")

        options = argparse.Namespace(dossier=str(tmp_path / "envoi"), sans_envoi=False)
        assert publier.cloudflare(site, options, deploy=deploy, live={}, read=read) == 0
        index = json.load(open(tmp_path / "envoi" / publier.INDEX_WORKER / "public" / "index.json", encoding="utf-8"))
        assert index["layers"]["seamask"]["base"] == self.BASE and index["layers"]["seamask"]["latest"] == "masque.json"
        assert "mawsim-masque" not in deploy.sent  # le masque se publie à part (masque.yml)


# --- le workflow ---------------------------------------------------------------------------------------------------------------------------

WORKFLOW = os.path.join(os.path.dirname(__file__), ".github", "workflows", "masque.yml")


@pytest.fixture(scope="module")
def flow():
    yaml = pytest.importorskip("yaml")
    with open(WORKFLOW, encoding="utf-8") as source:
        return yaml.safe_load(source)


class TestWorkflow:
    def test_it_is_started_by_hand_only(self, flow):
        triggers = flow.get(True, flow.get("on"))  # PyYAML lit "on" comme True
        assert list(triggers) == ["workflow_dispatch"]
        assert triggers["workflow_dispatch"]["inputs"]["essai"]["default"] is False

    def test_it_builds_then_publishes_with_the_scripts_of_the_workshop(self, flow):
        runs = [step.get("run", "") for step in flow["jobs"]["masque"]["steps"]]
        commands = ("requirements-masque.txt", "relief.py telecharger", "masque.py large", "masque.py fabriquer", "npm ci", "masque_publier.py tuiles")
        order = [next(i for i, run in enumerate(runs) if command in run) for command in commands]
        assert order == sorted(order)
        assert "--complets" in runs[order[1]] and "--sans-envoi" in runs[order[-1]]

    def test_the_account_secrets_are_read_not_written(self):
        text = open(WORKFLOW, encoding="utf-8").read()
        for name in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_SOUS_DOMAINE"):
            assert f"secrets.{name}" in text
        assert "wrangler login" not in text and "gh workflow run" not in text and "schedule" not in text

    def test_the_requirements_cover_the_imports(self):
        path = os.path.join(os.path.dirname(__file__), "requirements-masque.txt")
        names = {line.split(">=")[0].strip() for line in open(path, encoding="utf-8") if line.strip() and not line.startswith("#")}
        assert {"numpy", "pillow", "scipy", "shapely", "pyshp", "omfiles"} <= names


# --- l'essai en ligne de commande, de bout en bout --------------------------------------------------------------------------------------

def test_the_trial_command_on_a_small_coast(tmp_path, monkeypatch):
    """masque.py essai : un shapefile écrit par pyshp (une île et sa lagune fermée), le large du modèle simulé ; tuiles, image, comptes."""
    shapefile = pytest.importorskip("shapefile")
    folder = tmp_path / "complets" / "land-polygons-split-3857"
    folder.mkdir(parents=True)
    island = shapely.box(*relief.merc(20.40, 36.80), *relief.merc(20.60, 36.95)).difference(
        shapely.box(*relief.merc(20.47, 36.85), *relief.merc(20.53, 36.90)))
    island = shapely.geometry.polygon.orient(island, sign=-1.0)  # le sens des shapefiles : extérieur horaire, trou dans l'autre sens
    with shapefile.Writer(str(folder / "land_polygons"), shapeType=shapefile.POLYGON) as writer:
        writer.field("id", "N")
        writer.poly([list(island.exterior.coords), list(island.interiors[0].coords)])
        writer.record(1)
    large = np.zeros((2161, 4320), dtype=bool)
    large[(90 + 37) * 12, (180 + 20) * 12] = True  # (20° E, 37° N) : en mer, au nord-ouest de l'île
    monkeypatch.setattr(masque, "read_large", lambda path: (large, np.ones_like(large)))
    out = tmp_path / "essai"
    assert masque.main(["essai", "--bornes", "20.4", "36.8", "20.6", "36.95", "--complets", str(tmp_path / "complets"), "--large", "x.om",
                        "--sortie", str(out), "--processus", "1"]) == 0
    summary = json.load(open(out / "compte.json", encoding="utf-8"))
    assert summary["departs"] == {"modele": 1, "loin": 0} and summary["fin"]["tuiles"] >= 1 and summary["zone"]["tuiles"] >= 1
    assert (out / "controle.png").exists()
    zone = np.load(out / "zone.npz")
    x8, y8 = summary["tuiles_zone"][:2]
    col = int(((20.50 + 180) / 360 * 256 - x8) * 1024)
    row = int(((1 - math.asinh(math.tan(math.radians(36.875))) / math.pi) / 2 * 256 - y8) * 1024)
    assert zone["red"][row, col] == 0 and zone["water"][row, col] == 255  # la lagune fermée
    row_sea = int(((1 - math.asinh(math.tan(math.radians(36.99))) / math.pi) / 2 * 256 - y8) * 1024)
    assert zone["red"][row_sea, col] == 255  # la mer au nord de l'île
