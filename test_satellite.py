"""Essais du satellite composé, sans réseau : codage, interpolation, moyennes, gardes, fond, manifeste, envoi."""
import base64
import datetime as dt
import io
import json
import os

import numpy as np
import pytest
from PIL import Image

import satellite as sat
import satellite_calcul as calc
import satellite_envoi as envoi
import satellite_lecture as lecture

UTC = dt.timezone.utc


def t(text):
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)


# --- Codage (contrat, section 4) -----------------------------------------------------------------------------------------

def test_codage_aller_retour_des_trois_canaux():
    opacity = np.array([[0.0, 0.5, 1.0, 0.25]])
    gray = np.array([[1.0, 128.0, 255.0, np.nan]])
    rain = np.array([[0.0, 0.1, 60.0, 5.0]])
    rgb = calc.encode(opacity, gray, rain)
    assert rgb[0, 0].tolist() == [0, 1, 0]
    assert rgb[0, 1].tolist() == [128, 128, round(255 * np.sqrt(0.1 / 60))]
    assert rgb[0, 2].tolist() == [255, 255, 255]
    assert rgb[0, 3].tolist() == [0, 0, 0]  # sans donnée : les trois canaux à 0
    op, c, mm = calc.decode(rgb)
    assert op[0, :3] == pytest.approx([0, 128 / 255, 1])
    assert c[0, 0] == pytest.approx(-80) and c[0, 2] == pytest.approx(30)
    assert np.isnan(op[0, 3]) and np.isnan(c[0, 3]) and np.isnan(mm[0, 3])
    assert mm[0, 1] == pytest.approx(0.1, abs=0.012)  # 0,1 mm/h gardé (octet 10 ou 11)
    # La pluie au-delà de 60 est écrêtée ; la température suit la rampe exacte.
    assert calc.encode(np.zeros((1, 1)), np.full((1, 1), 50.0), np.full((1, 1), 99.0))[0, 0, 2] == 255
    assert calc.celsius(np.array([1.0, 255.0, 0.0]))[:2] == pytest.approx([-80, 30])
    assert np.isnan(calc.celsius(np.array([0.0]))[0])
    assert calc.gray_of(calc.celsius(np.array([77.0]))) == pytest.approx([77.0])


def test_tuile_png_rvb_sans_alpha(tmp_path):
    rgb = np.random.default_rng(1).integers(0, 256, (376, 376, 3), dtype=np.uint8)
    path = tmp_path / "x.png"
    calc.save_tile(rgb, str(path))
    image = Image.open(path)
    assert image.mode == "RGB" and image.size == (376, 376)
    assert np.array_equal(np.array(image), rgb)


# --- Géométrie (section 3) -------------------------------------------------------------------------------------------------

def test_zones_et_nombre_de_tuiles():
    assert [len(calc.tiles_of(i)) for i in range(6)] == [12, 100, 40, 160, 63, 36]
    assert sum(len(calc.tiles_of(i)) for i in range(6)) == 411  # 375 du contrat, plus 36 au niveau 0,08°
    g5 = calc.level_grid(5)
    assert (g5.lat_s, g5.lat_n, g5.lon_o, g5.lon_e) == pytest.approx((-90, 90, -90, 90))
    assert [lv["step"] for lv in calc.LEVELS_BY_STEP] == [0.16, 0.08, 0.04, 0.02, 0.01, 0.005]
    g4 = calc.level_grid(4)
    assert (g4.lat_s, g4.lat_n, g4.lon_o, g4.lon_e) == pytest.approx((30, 43.125, 3.75, 20.625))
    assert g4.shape == (7 * 375 + 1, 9 * 375 + 1)
    g0 = calc.level_grid(0)
    assert (g0.lat_s, g0.lat_n, g0.lon_o, g0.lon_e) == pytest.approx((-90, 90, -120, 120))


@pytest.mark.parametrize("level", range(6))
def test_tuile_et_points(level):
    """Le point (y, x) de l'image de la tuile (row, col) est bien celui du tableau du niveau à la même position."""
    grid = calc.level_grid(level)
    lats, lons = grid.lats(), grid.lons()
    for row, col in (calc.tiles_of(level)[0], calc.tiles_of(level)[-1]):
        ys, xs = calc.tile_slice(level, row, col)
        for y, x in ((0, 0), (375, 375), (100, 200)):
            lat, lon = calc.point_of(level, row, col, y, x)
            assert lats[ys.start + y] == pytest.approx(lat, abs=1e-9)
            assert lons[xs.start + x] == pytest.approx(lon, abs=1e-9)


# --- Interpolation et moyennes (6.3) ---------------------------------------------------------------------------------------

def test_bilineaire_exact_sur_un_champ_plan_et_prudent_au_bord_d_un_trou():
    rows, cols = np.mgrid[0:20, 0:30].astype(float)
    field = 3 * rows - 2 * cols + 7
    rr = np.array([[2.25, 10.5]])
    cc = np.array([[4.75, 20.1]])
    assert calc.bilinear(field, rr, cc) == pytest.approx(3 * rr - 2 * cc + 7)
    holed = field.copy()
    holed[10, 20] = np.nan
    assert np.isnan(calc.bilinear(holed, rr, cc)[0, 1])  # un des quatre voisins manque : pas de valeur
    assert np.isfinite(calc.bilinear(holed, rr, cc)[0, 0])
    assert np.isnan(calc.bilinear(field, np.array([[-1.0]]), np.array([[3.0]]))[0, 0])  # hors du tableau


def test_moyenne_des_points_fins():
    fine = np.add.outer(np.arange(9.0), np.arange(11.0) * 10)  # plan : la moyenne centrée garde la valeur du centre
    coarse = calc.average_down(fine, 2)
    assert coarse.shape == (5, 6)
    assert coarse[1:-1, 1:-1] == pytest.approx(fine[2:-2:2, 2:-2:2])
    # Un pic d'un seul point fin est réparti, pas pris ni manqué au hasard comme au plus proche voisin.
    spike = np.zeros((9, 9))
    spike[4, 4] = 16
    assert calc.average_down(spike, 2)[2, 2] == pytest.approx(16 / 4 / 4 * 4 / 4 * 4)  # poids 1/2 x 1/2 du centre
    assert calc.average_down(spike, 4)[1, 1] == pytest.approx(16 * (2 / 8) ** 2)
    # Un point fin manquant est ignoré ; le centre manquant laisse le point grossier sans donnée.
    holed = np.ones((9, 9))
    holed[3, 4] = np.nan
    assert calc.average_down(holed, 2)[2, 2] == pytest.approx(1)
    holed[4, 4] = np.nan
    assert np.isnan(calc.average_down(holed, 2)[2, 2])


def test_niveau0_cale_sur_le_niveau1():
    """Le point du niveau 0 à (lat, lon) prend la moyenne du niveau 1 autour du même lieu ; hors du disque : sans donnée."""
    g1 = calc.G1
    lat1, lon1 = np.meshgrid(g1.lats(), g1.lons(), indexing="ij")
    values = (lat1 + 2 * lon1).astype(np.float32)
    out = calc.level0_from_level1(values)
    g0 = calc.level_grid(0)
    assert out.shape == g0.shape
    lat0, lon0 = np.meshgrid(g0.lats(), g0.lons(), indexing="ij")
    inside = (np.abs(lat0) < 74) & (np.abs(lon0) < 74)
    assert out[inside] == pytest.approx((lat0 + 2 * lon0)[inside], abs=1e-3)
    assert np.isnan(out[np.abs(lat0) > 76]).all() and np.isnan(out[np.abs(lon0) > 76]).all()


# --- Recette et fond ---------------------------------------------------------------------------------------------------------

def test_recette_jour_et_nuit():
    elevation = np.array([[40.0, 40.0, -20.0]])
    gray = calc.gray_of(np.array([[15.0, -45.0, -45.0]]))
    vis = np.array([[30.0, 200.0, np.nan]])
    fond_vis = np.array([[30.0, 30.0, np.nan]])
    t2m = np.array([[15.0, 15.0, 15.0]])
    op, g = calc.compose(vis, gray, elevation, fond_vis, np.zeros((1, 3)), t2m)
    assert op[0, 0] == pytest.approx(0)  # ciel clair
    assert op[0, 1] == pytest.approx(1)  # nuage épais, de jour
    assert op[0, 2] == pytest.approx(1)  # la nuit : l'infrarouge seul, 60 °C sous le fond
    op2, _ = calc.compose(None, gray, elevation, fond_vis, np.full((1, 3), np.nan), None)
    assert np.isnan(op2).all()  # ni visible ni température à 2 m : pas d'opacité inventée


def test_suivi_du_fond_vers_le_quantile_bas():
    rng = np.random.default_rng(3)
    knot = np.zeros((2, 1, 2000), dtype=np.uint8)
    for _ in range(300):
        ground = 30 + rng.normal(0, 2, 2000)
        cloudy = rng.random(2000) < 0.5
        vis = np.where(cloudy, 170 + rng.normal(0, 10, 2000), ground)[None, :]
        knot = calc.update_knot(knot, vis, np.full((1, 2000), 40.0), np.full((1, 2000), 10.0), np.full((1, 2000), 15.0))
    fond = knot[0].astype(float)
    assert 24 <= np.median(fond) <= 32  # le sol, pas les nuages (quantile 1/9 de la moitié claire)
    d = calc.decode_d(knot[1])
    assert d == pytest.approx(-5.0, abs=0.6)  # D = T - T2m, sans bruit
    # Sans soleil, le visible ne nourrit pas le fond.
    night = calc.update_knot(np.zeros((2, 1, 3), np.uint8), np.full((1, 3), 99.0), np.full((1, 3), -5.0), np.full((1, 3), 0.0), None)
    assert night[0].tolist() == [[0, 0, 0]] and night[1].tolist() == [[0, 0, 0]]


def test_noeuds_et_interpolation():
    assert calc.knots_around(t("2026-12-02T12:40")) == (12, 13, pytest.approx(40 / 60), 13)
    assert calc.knots_around(t("2026-12-02T23:10"))[:2] == (23, 0)
    a = np.zeros((2, 1, 3), np.uint8)
    b = np.zeros((2, 1, 3), np.uint8)
    a[0] = [[40, 0, 50]]
    b[0] = [[60, 70, 0]]
    a[1] = calc.encode_d(np.array([[2.0, 2.0, np.nan]]))
    b[1] = calc.encode_d(np.array([[4.0, np.nan, np.nan]]))
    fv, fd = calc.fond_at(a, b, 0.25)
    assert fv[0].tolist() == pytest.approx([45, 70, 50])
    assert fd[0, :2].tolist() == pytest.approx([2.5, 2.0]) and np.isnan(fd[0, 2])


# --- Gardes (6.4) -------------------------------------------------------------------------------------------------------------

LEGENDE = {"Legend": [{"rules": [{"symbolizers": [{"Raster": {"colormap": {"type": "ramp", "entries": [
    {"quantity": "0", "color": "#000000", "opacity": "0.0"}, {"quantity": "1", "color": "#FEFEFE"},
    {"quantity": "255", "color": "#010101"}]}}}]}]}]}


def test_legende_relue():
    assert calc.legend_ok(LEGENDE)
    changed = json.loads(json.dumps(LEGENDE))
    changed["Legend"][0]["rules"][0]["symbolizers"][0]["Raster"]["colormap"]["entries"][2]["quantity"] = "250"
    assert not calc.legend_ok(changed)
    assert not calc.legend_ok({"Legend": []})


def test_image_rayee():
    rng = np.random.default_rng(5)
    image = 80 + rng.normal(0, 3, (60, 400))
    image[:, :150] = 160  # un vrai nuage : des colonnes, pas une rangée
    assert calc.striped_rows(image) == []
    image[30] += 15
    assert calc.striped_rows(image) == [30]
    darker = 80 + rng.normal(0, 3, (60, 400))
    darker[30] -= 15  # une rangée plus sombre ne fait pas de nuage (planche de C6)
    assert calc.striped_rows(darker) == []


def test_voisine_refusee():
    class H(dict):
        def get(self, k, d=None):
            return super().get(k, d)
    lecture.check_time(H(Warning="99 Nearest value used: time=2026-12-02T15:10:00.000Z ISO8601"), t("2026-12-02T15:10"))
    with pytest.raises(lecture.Voisine):
        lecture.check_time(H(Warning="99 Nearest value used: time=2026-12-02T15:10:00.000Z ISO8601"), t("2026-12-02T15:20"))


# --- Heures, manifeste, état -------------------------------------------------------------------------------------------------

def full_state(moments, levels=(0, 1, 2), digest="h"):
    state = {}
    for m in moments:
        for level in levels:
            for row, col in calc.tiles_of(level):
                state[sat.tile_path(m, level, row, col)] = [f"{digest}{m:%H%M}{level}{row}{col}", 1000]
    return state


def test_heures_gardees():
    newest = t("2026-12-02T12:40")
    assert sat.kept(newest, newest) == (True, True)
    assert sat.kept(newest - dt.timedelta(minutes=350), newest) == (True, True)
    assert sat.kept(t("2026-12-02T06:40"), newest) == (False, False)  # 6 h pile : hors de la fenêtre fine, pas ronde
    assert sat.kept(t("2026-12-02T06:00"), newest) == (True, False)
    assert sat.kept(t("2026-11-29T13:00"), newest) == (True, False)
    assert sat.kept(t("2026-11-29T12:00"), newest) == (False, False)  # 72 h 40 min
    window = [newest - k * sat.PAS for k in range(36)] + [t("2026-12-02T06:00") - dt.timedelta(hours=h) for h in range(80)]
    coarse = [m for m in window if sat.kept(m, newest)[0]]
    assert len([m for m in window if sat.kept(m, newest)[1]]) == 36
    assert len(coarse) == 36 + 66


def test_manifeste_coherent_avec_les_fichiers():
    newest = t("2026-12-02T12:40")
    fine_times = [newest - k * sat.PAS for k in range(3)]
    old = t("2026-12-01T09:00")
    main = full_state(fine_times + [old], levels=(0, 1, 2))
    fin = full_state(fine_times + [old], levels=(5,)) | full_state(fine_times[:2], levels=(3, 4)) | full_state(fine_times[2:], levels=(3,))
    del main[sat.tile_path(fine_times[1], 2, *calc.tiles_of(2)[5])]  # une tuile manque au niveau 2
    states = {sat.WORKER_PRINCIPAL: main, sat.WORKER_FIN: fin}
    bases = {sat.WORKER_PRINCIPAL: "https://p/", sat.WORKER_FIN: "https://f/"}
    app = sat.manifest(states, {sat.fmt(newest)}, newest, newest, bases)
    assert app["times"] == [sat.fmt(m) for m in [old] + fine_times[::-1]]
    # "times" absent : toutes les images du manifeste (niveaux 0, 0,08° et 1, contrat 2).
    assert all("times" not in lv for lv in app["levels"] if lv["id"] in (0, 5, 1))
    by_level = {lv["id"]: lv.get("times", app["times"]) for lv in app["levels"]}
    assert by_level[2] == [sat.fmt(fine_times[2]), sat.fmt(newest)]
    assert by_level[3] == [sat.fmt(m) for m in fine_times[::-1]]
    assert by_level[4] == [sat.fmt(fine_times[1]), sat.fmt(newest)]
    assert app["rain_times"] == [sat.fmt(newest)]
    assert [lv["id"] for lv in app["levels"]] == [0, 5, 1, 2, 3, 4]  # du plus grossier au plus fin
    assert [lv["base"] for lv in app["levels"]] == ["https://p/", "https://f/", "https://p/", "https://p/", "https://f/", "https://f/"]
    assert app["rain"]["zone"] == {"south": -70.0, "north": 70.0, "west": -70.0, "east": 70.0}
    assert "rain_area" not in app
    # Chaque heure listée a toutes ses tuiles à ce niveau, et seulement elles.
    by_base = {"https://p/": main, "https://f/": fin}
    for lv in app["levels"]:
        state = by_base[lv["base"]]
        for text in by_level[lv["id"]]:
            for row, col in calc.tiles_of(lv["id"]):
                assert sat.tile_path(sat.parse(text), lv["id"], row, col) in state


def test_elagage_et_worker_fin_qui_garde_les_heures_encore_en_ligne():
    newest = t("2026-12-02T12:40")
    gone = newest - dt.timedelta(hours=6)  # sorti de la fenêtre fine avec cette image
    state = full_state([gone, newest], levels=(3,))
    assert all("/202612020640/" not in p for p in sat.prune(state, newest))
    assert any("/202612020640/" in p for p in sat.prune(state, newest, keep={3: {gone}}))
    assert all("/202612020640/" not in p for p in sat.prune(state, newest, keep={4: {gone}}))  # à son niveau seulement


# --- Passage, sans réseau : ordre des envois, état des empreintes ---------------------------------------------------------------

class FakeApi:
    def __init__(self, known=()):
        self.known = set(known)
        self.calls = []
        self.appels = 0
        self.compte = "compte"

    def appel(self, methode, chemin, corps=None, type_corps=None, jeton=None, requete=None):
        self.appels += 1
        self.calls.append((methode, chemin))
        if chemin.endswith("assets-upload-session"):
            manifest = json.loads(corps)["manifest"]
            missing = sorted({v["hash"] for v in manifest.values()} - self.known)
            return {"jwt": "x.e30.y", "buckets": [missing[i:i + 50] for i in range(0, len(missing), 50)]}
        if chemin.endswith("/assets/upload"):
            text = corps.decode("latin-1")
            for h in set(__import__("re").findall(r'name="([0-9a-f]{32})"', text)):
                self.known.add(h)
            return {"jwt": "fin"}
        return {}


def make_passage(tmp_path, live):
    def read(url):
        key = url.split(".exemple.workers.dev/")[1]
        worker = url.split("//")[1].split(".")[0]
        return live.get((worker, key))
    return sat.Passage(str(tmp_path), "exemple.workers.dev", read=read)


def fake_compute(moment, t2m, read_knot, log=print):
    shape = {lid: calc.level_grid(lid).shape for lid in range(6)}
    levels = {lid: (np.full(shape[lid], 0.5, np.float32), np.full(shape[lid], 100.0, np.float32), np.zeros(shape[lid], np.float32))
              for lid in range(6)}
    knot = read_knot("g3", 12)
    return levels, True, {("g3", 12): knot + 1}, {"lecture": 0.0, "calcul": 0.0}


def test_premier_passage_puis_second_n_envoie_que_le_neuf(tmp_path, monkeypatch):
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    first = make_passage(tmp_path / "a", {})
    assert first.first
    newest = t("2026-12-02T12:40")
    assert sat.process(first, newest, "index", log=lambda *_: None, compute=fake_compute)
    api = FakeApi()
    sat.send(first, newest, newest, api, log=lambda *_: None)
    sessions = [c for c in api.calls if c[1].endswith("assets-upload-session")]
    puts = [c[1] for c in api.calls if c[0] == "PUT"]
    assert [p.split("/")[-1] for p in puts] == [sat.WORKER_FIN, sat.WORKER_PRINCIPAL]  # le manifeste en dernier
    assert len(sessions) == 2
    assert sum(1 for c in api.calls if c[1].endswith("/subdomain")) == 2  # premier envoi : adresse workers.dev
    app = first.manifest
    assert app["times"] == [sat.fmt(newest)]
    # Ce que le second passage relira : le manifeste et les deux états, tels qu'envoyés.
    live = {(sat.WORKER_PRINCIPAL, sat.MANIFESTE): first.new["/" + sat.MANIFESTE],
            (sat.WORKER_PRINCIPAL, sat.ETAT): first.new["/" + sat.ETAT]}  # le principal part en dernier : son état
    live[(sat.WORKER_FIN, sat.ETAT)] = json.dumps({"version": 1, "fichiers": first.state[sat.WORKER_FIN]["fichiers"]}).encode()
    assert len(first.state[sat.WORKER_FIN]["fichiers"]) == 160 + 63 + 36
    for path in sat.fond_paths("g3", 12):
        live[(sat.WORKER_PRINCIPAL, path.lstrip("/"))] = first.new[path]
    second = make_passage(tmp_path / "b", live)
    assert not second.first
    assert second.read_knot("g3", 12).max() == 1  # le fond relu du Worker
    following = newest + sat.PAS
    assert sat.process(second, following, "index", log=lambda *_: None, compute=fake_compute)
    api.calls.clear()
    files, app = second.bundle(following, following)
    assert app["times"] == [sat.fmt(newest), sat.fmt(following)]
    total_new = sum(1 for p in second.new if p.startswith("/s/"))
    assert total_new == 411
    sat.send(second, following, following, api, log=lambda *_: None)
    assert not any(c[1].endswith("/subdomain") for c in api.calls)


def test_garde_des_fichiers(tmp_path, monkeypatch):
    monkeypatch.setattr(sat, "MARGE_FICHIERS", 500)
    passage = make_passage(tmp_path, {})
    newest = t("2026-12-02T12:40")
    passage.state[sat.WORKER_PRINCIPAL]["fichiers"] = full_state([newest - k * sat.PAS for k in range(5)])
    api = FakeApi()
    with pytest.raises(SystemExit):
        sat.send(passage, newest, newest, api, log=lambda *_: None)
    assert api.calls == []  # rien n'est parti


def test_etat_publie_sans_manifeste_arrete_tout(tmp_path):
    state = json.dumps({"version": 1, "fichiers": {"/s/x/0/0-1.png": ["a", 1]}}).encode()
    with pytest.raises(OSError):
        make_passage(tmp_path, {(sat.WORKER_PRINCIPAL, sat.ETAT): state})


# --- Envoi direct (satellite_envoi.py) ----------------------------------------------------------------------------------------

def test_empreinte_de_wrangler():
    import blake3
    data = b"\x89PNG\r\n\x1a\nabc"
    expected = blake3.blake3(base64.b64encode(data) + b"png").hexdigest()[:32]
    assert envoi.empreinte(data, "/s/1/0/0-1.png") == expected
    assert len(expected) == 32
    assert envoi.empreinte(data, "/x.json") != expected  # l'extension compte


def test_envoi_ne_demande_que_les_empreintes_inconnues_et_relit_un_oubli():
    files = {"/a.png": b"A", "/b.png": b"B", "/c.json": b"{}"}
    manifest = {p: (envoi.empreinte(d, p), len(d)) for p, d in files.items()}
    asked = []

    def content(path):
        asked.append(path)
        return files[path]

    api_calls = []

    def ouvrir(methode, url, entetes, corps):
        api_calls.append((methode, url, entetes.get("Content-Type", "")))
        if url.endswith("assets-upload-session"):
            return 200, json.dumps({"success": True, "result": {"jwt": "a.e30.b", "buckets": [[manifest["/b.png"][0]]]}}).encode(), {}
        if "/workers/assets/upload" in url:
            assert "base64=true" in url
            body = corps.decode()
            assert base64.b64encode(b"B").decode() in body
            return 201, json.dumps({"success": True, "result": {"jwt": "fin"}}).encode(), {}
        if "?excludeScript=true" in url:
            meta = corps.decode()
            assert '"jwt": "fin"' in meta and "_headers" in meta
            return 200, b'{"success": true, "result": {}}', {}
        raise AssertionError(url)

    result = envoi.publier_worker(envoi.Api("jeton", "compte", ouvrir), "mawsim-satellite", manifest, content, "/*\n", "2026-11-01")
    assert asked == ["/b.png"]
    assert result["envoyes"] == 1 and result["appels"] == 3
    assert [c[0] for c in api_calls] == ["POST", "POST", "PUT"]


def test_envoi_reessaie_puis_refuse_le_jeton():
    pauses = []
    answers = iter([(503, b"", {}), (200, b'{"success": true, "result": {"jwt": "j", "buckets": []}}', {}),
                    (200, b'{"success": true, "result": {}}', {})])
    api = envoi.Api("jeton", "compte", lambda *a: next(answers), pause=pauses.append)
    envoi.publier_worker(api, "w", {"/a.png": ("h" * 32, 1)}, lambda p: b"", "", "2026-11-01")
    assert len(pauses) == 1
    refused = envoi.Api("jeton", "compte", lambda *a: (403, b'{"errors": [{"code": 10000, "message": "Authentication error"}]}', {}))
    with pytest.raises(envoi.RefusJeton):
        envoi.publier_worker(refused, "w", {"/a.png": ("h" * 32, 1)}, lambda p: b"", "", "2026-11-01")


def test_erreurs_sans_adresse():
    text = json.dumps({"errors": [{"code": 7003, "message": "compte de personne@exemple.org introuvable"}]})
    assert "personne@" not in envoi._errors(text)


# --- Température à 2 m (famille air) ------------------------------------------------------------------------------------------

def test_temperature_a_2_m_assemblee_depuis_les_tuiles_de_l_air():
    cells = 4
    index = {"levels": [], "tile": {"cells": cells}, "layers": {"air": {
        "path": "a/{time}/{level}/{row}-{col}.png", "times": ["2026-12-02T12:00Z", "2026-12-02T13:00Z"]}}}

    def tile(value_of):
        def build(row, col):
            # Tuile de [cells + 1] points, nord en haut ; valeur = latitude du point (pour vérifier l'assemblage).
            lats = -90 + (row * cells + cells - np.arange(cells + 1)) * 45.0
            temp = np.repeat(value_of(lats)[:, None], cells + 1, axis=1)
            steps = np.round((temp + 90) / 0.1).astype(int)
            rgb = np.dstack([steps >> 8, steps & 255, np.zeros_like(steps)]).astype(np.uint8)
            out = io.BytesIO()
            Image.fromarray(rgb, "RGB").save(out, format="PNG")
            return out.getvalue()
        return build

    noon, one = tile(lambda la: la / 10), tile(lambda la: la / 10 + 2)

    def read(url):
        if url.endswith("index.json"):
            return json.dumps(index).encode()
        hour, _, rc = url.split("/")[-3:]
        row, col = (int(v) for v in rc[:-4].split("-"))
        return (noon if hour == "2026120212" else one)(row, col)

    # Petites tuiles d'essai : 4 mailles de 45° (180° de côté), une rangée et deux colonnes pour le globe.
    index["levels"] = [{"id": 0, "step": 90.0, "rows": 1, "cols": 1}, {"id": 1, "step": 45.0, "span": 180.0, "rows": 1, "cols": 2}]
    values, lat_n, lon_o, step = sat.air_field("https://x/index.json", t("2026-12-02T12:30"), read=read)
    assert values.shape == (5, 9)
    assert values[:, 0] == pytest.approx(np.linspace(90, -90, 5) / 10 + 1, abs=0.06)
    assert sat.air_field("https://x/index.json", t("2026-12-02T14:30"), read=read) is None  # l'air n'a pas l'heure


# --- Entrée fixe de l'index (publier.py, sur le modèle des stations) ----------------------------------------------------------

def test_entree_satellite_de_l_index():
    import publier

    def answers(url):
        if url == "https://mawsim-satellite.exemple.workers.dev/satellite.json":
            return {"version": 1}
        raise OSError("absent")

    index = {"layers": {}}
    publier.add_satellite(index, None, "exemple.workers.dev", read=answers)
    assert index["layers"]["satellite"] == {"kind": "satellite", "base": "https://mawsim-satellite.exemple.workers.dev/",
                                            "latest": "satellite.json", "source": "EUMETSAT (Meteosat, H SAF)", "kept": True}

    def silent(url):
        raise OSError("injoignable")

    # Le Worker ne répond pas : l'entrée en ligne est reprise ; sans entrée en ligne, pas d'entrée.
    live = {"layers": {"satellite": {"kind": "satellite", "base": "https://ancien/", "latest": "satellite.json"}}}
    index = {"layers": {}}
    publier.add_satellite(index, live, "exemple.workers.dev", read=silent)
    assert index["layers"]["satellite"]["base"] == "https://ancien/"
    index = {"layers": {}}
    publier.add_satellite(index, None, "exemple.workers.dev", read=silent)
    assert "satellite" not in index["layers"]


# --- Le workflow satellite.yml -------------------------------------------------------------------------------------------------

def test_workflow_a_part_sans_pages_ni_index():
    yaml = pytest.importorskip("yaml")
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".github", "workflows", "satellite.yml")
    with open(path, encoding="utf-8") as source:
        text = source.read()
    flow = yaml.safe_load(text)
    triggers = flow.get("on", flow.get(True))
    assert list(triggers) == ["workflow_dispatch"]  # lancé par le minuteur
    assert flow["concurrency"] == {"group": "satellite", "cancel-in-progress": False}  # un seul passage à la fois
    job = flow["jobs"]["satellite"]
    assert job["if"] == "vars.CLOUDFLARE_ACTIF == 'oui'"
    uses = [s.get("uses", "") for s in job["steps"]]
    runs = "\n".join(s.get("run", "") for s in job["steps"])
    assert not any("pages" in u for u in uses)
    assert "publier.py" not in runs and "wrangler" not in runs and "index.json" not in runs and "gh workflow" not in runs
    assert "python satellite.py passage" in runs
    assert flow["permissions"] == {"contents": "read"}


# --- Lectures d'une image (file unique, nuit, infrarouge de la zone fine) ------------------------------------------------------

def fake_reads(vis=True, ir=True, rain=True):
    calls = []

    def piece(layer, grid, r0, r1, c0, c1, moment):
        calls.append((layer, grid.nom))
        if layer == lecture.VISIBLE and not vis:
            raise lecture.ImageAbsente("nuit")
        if layer == lecture.INFRAROUGE and not ir:
            raise lecture.ImageAbsente("cycle sauté")
        lats = grid.lats()[r0:r1]
        return np.repeat((100 + lats)[:, None], c1 - c0, axis=1).astype(np.float32)

    def rain_reader(s, w, n, e, moment, scale=None):
        calls.append(("pluie", scale))
        if not rain:
            raise lecture.ImageAbsente("pas de pluie")
        return np.ones((10, 10)), n, w, (n - s) / 10, (e - w) / 10

    return piece, rain_reader, calls


def test_lectures_jour_nuit_et_infrarouge_absent():
    piece, rain_reader, calls = fake_reads()
    data = sat.read_inputs(t("2026-12-02T12:40"), read_piece=piece, read_rain=rain_reader, log=lambda *_: None)
    assert data["ir3"].shape == calc.G3.shape and data["vis4"].shape == calc.G4.shape
    assert data["ir3"][0, 0] == pytest.approx(100 + calc.G3.lat_n)
    assert not any(layer == lecture.INFRAROUGE and grid == "g4" for layer, grid in calls)  # l'infrarouge fin n'est pas relu
    assert sum(1 for c in calls if c[0] == "pluie") == 2
    piece, rain_reader, calls = fake_reads(vis=False, rain=False)
    night = sat.read_inputs(t("2026-12-02T00:40"), read_piece=piece, read_rain=rain_reader, log=lambda *_: None)
    assert night["vis3"] is None and night["visD"] is None and night.get("vis4") is None and night["pluie3"] is None
    assert not any(layer == lecture.VISIBLE and grid == "g4" for layer, grid in calls)  # zone fine de nuit : pas lue
    # 17 h UTC le 2 décembre : nuit sur toute la zone fine (le visible y garde des gris de 1 ou 2), pas de niveau 4.
    assert not sat.sun_over(calc.G4, t("2026-12-02T17:00")) and sat.sun_over(calc.G4, t("2026-12-02T12:40"))
    assert night["irD"].shape == calc.DISQUE_LU.shape
    piece, rain_reader, _ = fake_reads(ir=False)
    with pytest.raises(lecture.ImageAbsente):
        sat.read_inputs(t("2026-12-02T12:40"), read_piece=piece, read_rain=rain_reader, log=lambda *_: None)


def test_attente_de_l_image_par_les_capacites_fraiches():
    caps = iter(["2026-12-02T12:30", "2026-12-02T12:30", "2026-12-02T12:40"])
    urls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(url, timeout=60):
        urls.append(url)
        return Response(f'<Dimension name="time" default="{next(caps)}:00Z" units="ISO8601">'.encode())

    now = [1000.0]
    found = lecture.wait_for(t("2026-12-02T12:40"), deadline=2000, pause=15, opener=opener, clock=lambda: now[0],
                             sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert found == t("2026-12-02T12:40")
    assert len(urls) == 3 and len(set(urls)) == 3  # une adresse nouvelle à chaque relecture : pas la copie du cache
    caps = iter(["2026-12-02T12:30"] * 10)
    assert lecture.wait_for(t("2026-12-02T12:40"), deadline=1040, pause=15, opener=opener, clock=lambda: now[0],
                            sleep=lambda s: now.__setitem__(0, now[0] + s)) is None


def test_disque_lu_rapporte_aux_points_du_niveau_1():
    grid = calc.DISQUE_LU
    lats = np.repeat(grid.lats()[:, None], 3, axis=1)
    g1 = calc.disc_to_g1(np.pad(lats, ((0, 0), (0, grid.nlon - 3)), mode="edge"))
    assert g1.shape == calc.G1.shape
    assert g1[:, 0] == pytest.approx(calc.G1.lats(), abs=1e-3)  # chaque point du niveau 1 au même lieu
    assert calc.disc_to_g1(None) is None


def test_image_absente_notee_seulement_si_elle_est_vieille(tmp_path, monkeypatch):
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))

    def missing(moment, t2m, read_knot, log=print):
        raise lecture.Voisine("le serveur a pris l'heure d'avant")

    passage = make_passage(tmp_path, {})
    fresh = dt.datetime.now(UTC).replace(second=0, microsecond=0) - dt.timedelta(minutes=20)
    assert sat.process(passage, fresh, "index", log=lambda *_: None, compute=missing) is None
    assert passage.absent == set()  # toute neuve : relue plus tard
    old = fresh - dt.timedelta(hours=1)
    assert sat.process(passage, old, "index", log=lambda *_: None, compute=missing) is None
    assert passage.absent == {sat.fmt(old)}

    def striped(moment, t2m, read_knot, log=print):
        raise sat.Rayee("rangée claire")

    assert sat.process(passage, fresh, "index", log=lambda *_: None, compute=striped) is None
    assert sat.fmt(fresh) in passage.absent  # rayée : jamais relue



def test_niveau_008_cale_sur_le_niveau_1_et_niveau_4_vide_la_nuit():
    g1 = calc.G1
    lat1, lon1 = np.meshgrid(g1.lats(), g1.lons(), indexing="ij")
    out = calc.coarse_from_level1((lat1 - lon1).astype(np.float32), 5)
    g5 = calc.level_grid(5)
    lat5, lon5 = np.meshgrid(g5.lats(), g5.lons(), indexing="ij")
    inside = (np.abs(lat5) < 74) & (np.abs(lon5) < 74)
    assert out[inside] == pytest.approx((lat5 - lon5)[inside], abs=1e-3)
    assert np.isnan(out[np.abs(lat5) > 76]).all()
    # La nuit : pas de niveau 4 ; sa liste "times" est vide, jamais absente (absente voudrait dire "toutes").
    newest = t("2026-12-02T18:40")
    states = {sat.WORKER_PRINCIPAL: full_state([newest], levels=(0, 1, 2)), sat.WORKER_FIN: full_state([newest], levels=(3, 5))}
    app = sat.manifest(states, set(), newest, newest, {w: w for w in states})
    level4 = next(lv for lv in app["levels"] if lv["id"] == 4)
    assert "times" in level4 and level4["times"] == []
    assert [lv["id"] for lv in app["levels"] if "times" in lv] == [4]  # les autres ont toutes les images : champ omis
    # Aucune image : chaque niveau dit "aucune" ([]), jamais "toutes".
    empty = sat.manifest({w: {} for w in states}, set(), newest, newest, {w: w for w in states})
    assert all(lv.get("times") == [] for lv in empty["levels"])



def test_fond_noir_pour_l_absence_de_donnee():
    """Hors du disque, le serveur peint sa couleur de fond (blanc par défaut : gris 255, soit +30 °C) : fond noir demandé."""
    url = lecture.getmap_url(lecture.INFRAROUGE, 70, 70, 75, 75, 20, 20, t("2026-12-02T17:00"))
    assert "BGCOLOR=0x000000" in url and "STYLES=raster" in url and "TIME=2026-12-02T17%3A00%3A00.000Z" in url



def test_lecture_impossible_ni_plantage_ni_absente(tmp_path, monkeypatch):
    import urllib.error
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))

    def broken(moment, t2m, read_knot, log=print):
        raise urllib.error.HTTPError("https://view.eumetsat.int/x", 404, "", {}, None)

    passage = make_passage(tmp_path, {})
    old = t("2026-12-02T10:00")
    assert sat.process(passage, old, "index", log=lambda *_: None, compute=broken) is None
    assert passage.absent == set()
