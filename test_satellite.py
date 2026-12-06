"""Essais du satellite composé, sans réseau : codage, interpolation, moyennes, gardes, fond, manifeste, envoi."""
import base64
import datetime as dt
import inspect
import io
import json
import os
import urllib.parse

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
    def knot(vis, d):
        out = np.zeros((2, 4, 4), np.uint8)
        out[0] = vis
        out[1] = calc.encode_d(np.full((4, 4), d)) if d is not None else 0
        return out

    fv, fd = calc.fond_at(knot(40, 2.0), knot(60, 4.0), 0.25)
    assert fv[1, 1] == pytest.approx(45) and fd[1, 1] == pytest.approx(2.5)
    fv, fd = calc.fond_at(knot(0, None), knot(70, None), 0.25)  # un nœud inconnu laisse la place à l'autre
    assert fv[1, 1] == pytest.approx(70) and np.isnan(fd[1, 1])
    # Médiane 3 x 3 (prototype de C6) : un point de bruit disparaît, un inconnu reste inconnu.
    noisy = np.full((5, 5), 40, np.uint8)
    noisy[2, 2] = 120
    noisy[0, 0] = 0
    med = calc.median_codes(noisy)
    assert med[2, 2] == 40 and med[0, 0] == 0 and med[4, 4] == 40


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
    window = [newest - k * sat.PAS for k in range(18)] + [t("2026-12-02T06:00") - dt.timedelta(hours=h) for h in range(80)]
    coarse = [m for m in window if sat.kept(m, newest)[0]]
    assert len([m for m in window if sat.kept(m, newest)[1]]) == 18  # 18 images à 20 minutes sur 6 h
    assert len(coarse) == 18 + 66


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


VUS = []  # ce que fake_compute a reçu : (heure, visible, pluie résolue)


def fake_compute(moment, t2m, read_knot, rain=None, visible=True, log=print, mask=None, mask_check=None):
    if callable(mask):
        mask()  # comme compute_image : le masque se lit après EUMETView
    if callable(rain):
        rain = rain()  # comme compute_image : la seconde demande de pluie, après la lecture d'EUMETView
    VUS.append((moment, visible, rain))
    shape = {lid: calc.level_grid(lid).shape for lid in range(6)}
    value = 0.2 + (moment.hour * 60 + moment.minute) / 2000  # des tuiles différentes d'une heure à l'autre
    levels = {lid: (np.full(shape[lid], value, np.float32), np.full(shape[lid], 100.0, np.float32), np.zeros(shape[lid], np.float32))
              for lid in range(6)}
    knot = read_knot("g3", 12)
    return levels, True, {("g3", 12): knot + 1}, {"lecture": 0.0, "calcul": 0.0}


def test_premier_passage_puis_second_n_envoie_que_le_neuf(tmp_path, monkeypatch):
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    first = make_passage(tmp_path / "a", {})
    assert first.new_worker(sat.WORKER_PRINCIPAL) and first.new_worker(sat.WORKER_FIN)
    newest = t("2026-12-02T12:40")
    assert sat.process(first, newest, "index", log=lambda *_: None, compute=fake_compute)
    api = FakeApi()
    sat.send(first, newest, newest, api, log=lambda *_: None)
    sessions = [c for c in api.calls if c[1].endswith("assets-upload-session")]
    puts = [c[1] for c in api.calls if c[0] == "PUT"]
    assert [p.split("/")[-1] for p in puts] == list(sat.ordre_envoi())  # le manifeste en dernier
    assert len(sessions) == len(sat.ordre_envoi())
    assert sum(1 for c in api.calls if c[1].endswith("/subdomain")) == len(sat.ordre_envoi())  # premier envoi : adresse workers.dev
    app = first.manifest
    assert app["times"] == [sat.fmt(newest)]
    # Ce que le second passage relira : le manifeste et les deux états, tels qu'envoyés.
    live = {(sat.WORKER_PRINCIPAL, sat.MANIFESTE): first.new[sat.WORKER_PRINCIPAL]["/" + sat.MANIFESTE],
            (sat.WORKER_PRINCIPAL, sat.ETAT): first.new[sat.WORKER_PRINCIPAL]["/" + sat.ETAT]}  # le principal part en dernier : son état
    for worker in [w for w in sat.ordre_envoi() if w != sat.WORKER_PRINCIPAL]:  # le corps vraiment envoyé à chacun
        live[(worker, sat.ETAT)] = first.new[worker]["/" + sat.ETAT]
    assert len(json.loads(live[(sat.WORKER_FIN, sat.ETAT)])["fichiers"]) == 160 + 63 + 36
    for path in sat.fond_paths("g3", 12):
        live[(sat.WORKER_PRINCIPAL, path.lstrip("/"))] = first.new[sat.WORKER_PRINCIPAL][path]
    second = make_passage(tmp_path / "b", live)
    assert not second.new_worker(sat.WORKER_PRINCIPAL)
    assert second.read_knot("g3", 12).max() == 1  # le fond relu du Worker
    following = newest + sat.PAS
    assert sat.process(second, following, "index", log=lambda *_: None, compute=fake_compute)
    api.calls.clear()
    files, app = second.bundle(following, following)
    assert app["times"] == [sat.fmt(newest), sat.fmt(following)]
    total_new = sum(1 for w in sat.ordre_envoi() for p in second.new[w] if p.startswith("/s/"))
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
    with pytest.raises(sat.EtatManquant):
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
    # L'air n'encadre pas 14 h 30 : en secours, l'heure la plus proche (13 h), à 3 h au plus ; au-delà, rien.
    alone, *_ = sat.air_field("https://x/index.json", t("2026-12-02T14:30"), read=read)
    assert alone[:, 0] == pytest.approx(np.linspace(90, -90, 5) / 10 + 2, abs=0.06)
    assert sat.air_field("https://x/index.json", t("2026-12-02T16:30"), read=read) is None


# --- Entrée fixe de l'index (publier.py, sur le modèle des stations) ----------------------------------------------------------

def test_entree_satellite_de_l_index():
    import publier

    def answers(url):
        if url == "https://mawsim-satellite.exemple.workers.dev/satellite.json":
            return {"version": 1}
        if url == "https://mawsim-satellite.exemple.workers.dev/etat.json":
            return {"version": 1, "fond_pret": True}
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
    data = sat.read_inputs(t("2026-12-02T12:40"), read_piece=piece, log=lambda *_: None)
    assert data["ir3"].shape == calc.G3.shape and data["vis4"].shape == calc.G4.shape
    assert data["ir3"][1, 1] == pytest.approx(100 + calc.G3.lats()[1])
    assert not any(layer == lecture.INFRAROUGE and grid == "g4" for layer, grid in calls)  # l'infrarouge fin n'est pas relu
    assert not any(c[0] == "pluie" for c in calls)  # la pluie ne se lit plus chez EUMETView
    piece, rain_reader, calls = fake_reads(vis=False, rain=False)
    night = sat.read_inputs(t("2026-12-02T00:40"), read_piece=piece, log=lambda *_: None)
    assert night["vis3"] is None and night["visD"] is None and night.get("vis4") is None
    assert not any(layer == lecture.VISIBLE and grid == "g4" for layer, grid in calls)  # zone fine de nuit : pas lue
    # 17 h UTC le 2 décembre : nuit sur toute la zone fine (le visible y garde des gris de 1 ou 2), pas de niveau 4.
    assert not sat.sun_over(calc.G4, t("2026-12-02T17:00")) and sat.sun_over(calc.G4, t("2026-12-02T12:40"))
    assert night["irD"].shape == calc.DISQUE_LU.shape
    piece, rain_reader, _ = fake_reads(ir=False)
    with pytest.raises(lecture.ImageAbsente):
        sat.read_inputs(t("2026-12-02T12:40"), read_piece=piece, log=lambda *_: None)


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


def test_disque_lu_a_0_04_aux_points_du_niveau_1():
    """Depuis le 3 décembre 2026 (vérification, rapport A7 R11) : le disque se lit directement aux points de G1E, 0,04°,
    sans marge ni moyenne ; quatre fois moins de points qu'à 0,02°."""
    if os.environ.get("SATELLITE_PAS_DISQUE"):
        pytest.skip("pas du disque réglé par l'environnement")
    assert calc.PAS_DISQUE == 0.04 and calc.FACTEUR_DISQUE == 1
    assert calc.DISQUE_LU.shape == calc.G1E.shape and calc.DISQUE_LU.lat_n == calc.G1E.lat_n
    values = np.arange(12, dtype=np.float32).reshape(3, 4)
    assert (calc.disc_to_g1(values) == values).all()
    assert calc.DISQUE_LU.nlat * calc.DISQUE_LU.nlon < 17e6


def test_disque_lu_rapporte_aux_points_du_niveau_1():
    grid = calc.DISQUE_LU
    lats = np.repeat(grid.lats()[:, None], 3, axis=1)
    g1e = calc.disc_to_g1(np.pad(lats, ((0, 0), (0, grid.nlon - 3)), mode="edge"))
    assert g1e.shape == calc.G1E.shape and calc.G1E.lat_n == 81.0
    assert g1e[:, 0] == pytest.approx(calc.G1E.lats(), abs=1e-3)  # chaque point au même lieu
    level1 = calc.level1_from_g1e(g1e)
    assert level1.shape == calc.G1.shape and level1[:, 0] == pytest.approx(calc.G1.lats(), abs=1e-3)
    # Niveaux 0 et 0,08° tirés du disque jusqu'à 81° : le point de 78° N, 0° E a une valeur (hors du niveau 1).
    lat_e, lon_e = np.meshgrid(calc.G1E.lats(), calc.G1E.lons(), indexing="ij")
    l0 = calc.coarse_from_level1((lat_e + lon_e).astype(np.float32), 0, calc.G1E)
    g0 = calc.level_grid(0)
    r, c = int(round((90 - 78.08) / 0.16)), int(round((0 + 120) / 0.16))
    assert l0[r, c] == pytest.approx(g0.lats()[r] + g0.lons()[c], abs=1e-3)
    assert calc.disc_to_g1(None) is None


def test_image_absente_notee_seulement_si_elle_est_vieille(tmp_path, monkeypatch):
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))

    def missing(moment, t2m, read_knot, rain=None, visible=True, log=print):
        raise lecture.ImageAbsente("No nearest match")

    def neighbour(moment, t2m, read_knot, rain=None, visible=True, log=print):
        raise lecture.Voisine("le serveur a pris l'heure d'avant")

    passage = make_passage(tmp_path, {})
    fresh = dt.datetime.now(UTC).replace(second=0, microsecond=0) - dt.timedelta(minutes=20)
    assert sat.process(passage, fresh, "index", log=lambda *_: None, compute=missing) is None
    assert passage.absent == set()  # toute neuve : relue plus tard
    old = fresh - dt.timedelta(hours=1)
    assert sat.process(passage, old, "index", log=lambda *_: None, compute=missing) is None
    assert passage.absent == {sat.fmt(old)}
    # Une voisine (ou le visible pas encore paru) : relue, notée absente au troisième échec seulement.
    other = fresh - dt.timedelta(minutes=30)
    for attempt in range(sat.ECHECS_MAX):
        assert sat.fmt(other) not in passage.absent
        assert sat.process(passage, other, "index", log=lambda *_: None, compute=neighbour) is None
    assert sat.fmt(other) in passage.absent

    def striped(moment, t2m, read_knot, rain=None, visible=True, log=print):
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

    def broken(moment, t2m, read_knot, rain=None, visible=True, log=print):
        raise urllib.error.HTTPError("https://view.eumetsat.int/x", 404, "", {}, None)

    passage = make_passage(tmp_path, {})
    old = t("2026-12-02T10:00")
    assert sat.process(passage, old, "index", log=lambda *_: None, compute=broken) is None
    assert passage.absent == set()



# --- Relecture du 2 décembre 2026 au soir ---------------------------------------------------------------------------------------

def test_entree_de_l_index_sans_attendre_le_fond_et_manifeste_qui_le_dit():
    """6 décembre 2026 : l'entrée de l'index n'attend plus le fond de ciel clair (la pluie, les éclairs et l'infrarouge n'en
    ont pas besoin) ; le manifeste dit s'il est prêt ("fond_pret"), et l'app garde les images d'EUMETView pour la seule
    couche Satellite tant qu'il ne l'est pas. L'état n'est plus lu pour écrire l'entrée."""
    import publier
    asked = []

    def young(url):
        asked.append(url)
        return {"version": 1, "fond_pret": False} if url.endswith("etat.json") else {"version": 1}

    index = {"layers": {}}
    publier.add_satellite(index, None, "exemple.workers.dev", read=young)
    assert index["layers"]["satellite"]["base"] == "https://mawsim-satellite.exemple.workers.dev/"
    assert asked == ["https://mawsim-satellite.exemple.workers.dev/satellite.json"]
    passage = make_passage(".", {})
    assert not passage.fond_ready()
    for name in ("g3", "g1"):
        passage.counts[name] = [sat.SEUIL_FOND] * calc.KNOTS
    assert passage.fond_ready()
    # Le manifeste porte "fond_pret" quand on le lui donne, et rien sinon (outil d'essai sans passage).
    newest = dt.datetime(2026, 12, 6, 9, 0, tzinfo=dt.timezone.utc)
    states = {w: {} for w in sat.ordre_envoi()}
    bases = {w: w for w in sat.ordre_envoi()}
    assert sat.manifest(states, set(), newest, newest, bases, fond_pret=False)["fond_pret"] is False
    assert sat.manifest(states, set(), newest, newest, bases, fond_pret=True)["fond_pret"] is True
    assert "fond_pret" not in sat.manifest(states, set(), newest, newest, bases)


# Empreintes calculées le 2 décembre 2026 par la vraie fonction de wrangler 4.166.0 (createFileHasher de wrangler-dist/cli.js,
# chargé tel quel par node depuis couloirs\a5-synop\cloudflare\node_modules) sur ces trois fichiers.
WRANGLER = [(b"\x89PNG\r\n\x1a\nabc", "/tuile.png", "b9374436209ffd0b47a4a012b8757ce7"),
            (b'{"version":1}', "/satellite.json", "b26a4979c677e651cdebb38add880520"),
            (b"Cache-Control: no-store\n", "/notes.txt", "e540cfdc9227bad9add60a0da1dd25db")]


@pytest.mark.parametrize("data,path,expected", WRANGLER)
def test_empreinte_de_reference_du_vrai_wrangler(data, path, expected):
    assert envoi.empreinte(data, path) == expected


def live_after(passage, extra=None):
    """Ce que serviraient les Workers après l'envoi de [passage] (manifeste, états, fond), plus [extra]."""
    live = {(sat.WORKER_PRINCIPAL, sat.MANIFESTE): passage.new[sat.WORKER_PRINCIPAL]["/" + sat.MANIFESTE]}
    for worker in sat.ordre_envoi():
        live[(worker, sat.ETAT)] = passage.new[worker]["/" + sat.ETAT]  # le corps vraiment envoyé à ce Worker
    live.update(extra or {})
    return live


def published(tmp_path, monkeypatch, moment=None):
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    first = make_passage(tmp_path / "a", {})
    moment = moment or t("2026-12-02T12:40")
    sat.process(first, moment, "index", log=lambda *_: None, compute=fake_compute)
    sat.send(first, moment, moment, FakeApi(), log=lambda *_: None)
    return first, moment


def test_etat_absent_avec_un_manifeste_ne_touche_a_rien(tmp_path, monkeypatch):
    first, _ = published(tmp_path, monkeypatch)
    live = live_after(first)
    for worker in sat.WORKERS_IMAGE:  # sans l'état du Worker des éclairs, rien ne manque à l'image
        broken = {k: v for k, v in live.items() if k != (worker, sat.ETAT)}
        with pytest.raises(sat.EtatManquant):
            make_passage(tmp_path / f"b-{worker}", broken)
    def reader(served):
        return lambda url: served.get((url.split("//")[1].split(".")[0], url.split(".exemple.workers.dev/")[1]))

    # Remise à zéro explicite (entrée repartir), état du Worker fin absent : seul le fin est vidé, le principal garde ses
    # tuiles, son état et le décompte du fond.
    fin_files = dict(first.state[sat.WORKER_FIN]["fichiers"])
    main_files = dict(first.state[sat.WORKER_PRINCIPAL]["fichiers"])
    broken = {k: v for k, v in live.items() if k != (sat.WORKER_FIN, sat.ETAT)}
    passage = sat.Passage(str(tmp_path / "c"), "exemple.workers.dev", read=reader(broken), repartir=True)
    assert passage.manifest is None and passage.state[sat.WORKER_FIN]["fichiers"] == {}
    assert passage.state[sat.WORKER_PRINCIPAL]["fichiers"] == main_files and not passage.fond_vide
    assert passage.counts["g3"][12] == 1
    # État du principal absent : le principal est vidé, le fin gardé ; le fond repart de zéro (comptes à 0, fond_pret faux,
    # nœuds plus relus chez le Worker même s'il les sert encore).
    broken = {k: v for k, v in live.items() if k != (sat.WORKER_PRINCIPAL, sat.ETAT)}
    passage = sat.Passage(str(tmp_path / "d"), "exemple.workers.dev", read=reader(broken), repartir=True)
    assert passage.state[sat.WORKER_PRINCIPAL]["fichiers"] == {} and passage.state[sat.WORKER_FIN]["fichiers"] == fin_files
    assert passage.fond_vide and passage.counts["g3"] == [0] * calc.KNOTS and not passage.fond_ready()
    assert passage.read_knot("g3", 12).max() == 0  # le nœud servi n'est pas relu
    files, _ = passage.bundle(t("2026-12-02T12:40"), t("2026-12-02T12:40"))
    assert json.loads(passage.new[sat.WORKER_PRINCIPAL]["/" + sat.ETAT])["fond_pret"] is False
    # Les deux états présents : repartir ne vide rien.
    passage = sat.Passage(str(tmp_path / "e"), "exemple.workers.dev", read=reader(live), repartir=True)
    assert passage.manifest is not None and passage.state[sat.WORKER_FIN]["fichiers"] == fin_files


def test_fichier_oublie_par_cloudflare_retire_et_envoi_qui_continue(tmp_path, monkeypatch):
    first, moment = published(tmp_path, monkeypatch)
    live = live_after(first)  # les tuiles elles-mêmes ne sont pas servies : toutes "introuvables" si réclamées
    second = make_passage(tmp_path / "b", live)
    following = moment + sat.PAS
    sat.process(second, following, "index", log=lambda *_: None, compute=fake_compute)
    api = FakeApi()  # Cloudflare a tout oublié : il réclame aussi les tuiles de la première image
    warnings = []
    monkeypatch.setattr(sat, "annonce", lambda kind, message: warnings.append(message))
    sat.send(second, following, following, api, log=lambda *_: None)
    assert warnings and all("introuvable" in w for w in warnings)
    assert second.manifest["times"] == [sat.fmt(following)]  # la première image sort du manifeste, l'envoi a abouti
    assert [c[1].split("/")[-1] for c in api.calls if c[0] == "PUT"][-len(sat.ordre_envoi()):] == list(sat.ordre_envoi())


def test_rien_a_envoyer_quand_rien_n_a_change(tmp_path, monkeypatch):
    first, moment = published(tmp_path, monkeypatch)
    second = make_passage(tmp_path / "b", live_after(first))
    assert not second.dirty()
    second.note_failure(moment + sat.PAS, log=lambda *_: None)
    assert second.dirty()  # un échec compté doit être gardé dans etat.json


def test_rayures_dans_le_sens_des_nuages():
    rng = np.random.default_rng(7)
    ir = 150 + rng.normal(0, 2, (40, 300))
    ir[20] -= 15  # infrarouge : une rangée trop froide (gris plus bas) ferait des nuages
    assert calc.striped_rows(ir, sens=-1) == [20]
    assert calc.striped_rows(ir, sens=1) == []
    warm = 150 + rng.normal(0, 2, (40, 300))
    warm[20] += 15  # trop chaude : pas de faux nuage
    assert calc.striped_rows(warm, sens=-1) == []


def test_bord_du_disque_erode_d_un_point():
    values = np.full((7, 7), 100.0, np.float32)
    values[:, :2] = np.nan  # hors du disque à gauche
    out = calc.erode_edge(values)
    assert np.isnan(out[:, 2]).all() and np.isfinite(out[:, 3:]).all()  # le premier point valide est retiré
    assert np.isfinite(out[0, 3]) and np.isfinite(out[6, 6])  # les bords de la grille ne sont pas touchés
    assert calc.erode_edge(None) is None


def test_fond_au_demarrage_n_apprend_pas_les_nuages():
    shape = (1, 3)
    knot = np.zeros((2,) + shape, np.uint8)
    t2m = np.full(shape, 15.0)
    # Point 0 : ciel clair (sol à 25 °C, 10 °C au-dessus de l'air) ; point 1 : nuage épais (T = -40 °C, visible très clair) ;
    # point 2 : nuit.
    temperature = np.array([[25.0, -40.0, 10.0]])
    vis = np.array([[30.0, 190.0, np.nan]])
    elevation = np.array([[40.0, 40.0, -10.0]])
    out = calc.update_knot(knot, vis, elevation, temperature, t2m)
    assert out[0, 0, 0] == 30 and out[0, 0, 1] == 0  # le nuage n'est pas appris comme sol
    d = calc.decode_d(out[1])
    assert d[0, 0] == pytest.approx(4.0)  # D part de 0 et monte d'au plus 4 °C (8 demi-degrés)
    assert d[0, 1] == pytest.approx(-0.5)  # D part de 0 et descend d'au plus 0,5 °C, pas -55 d'un coup
    op, _ = calc.compose(np.array([[30.0, 190.0, np.nan]]), calc.gray_of(temperature), elevation,
                         *calc.fond_at(out, out, 0.0), t2m)
    assert op[0, 1] > 0.9  # la deuxième image voit encore le nuage


def test_retry_after_et_en_tetes_sans_casse():
    assert envoi.retry_after({"retry-after": "7"}, 2) == 7
    assert envoi.retry_after({"Retry-After": "pas un nombre"}, 2) == 2
    assert envoi.retry_after({}, 3) == 3
    assert 0 <= envoi.retry_after({"RETRY-AFTER": "Wed, 21 Oct 2015 07:28:00 GMT"}, 2) <= 1  # date passée : 0
    pauses = []
    answers = iter([(0, b"URLError", {}), (429, b"", {"retry-after": "4"}),
                    (200, b'{"success": true, "result": {"jwt": "j", "buckets": []}}', {}), (200, b'{"success": true, "result": {}}', {})])
    api = envoi.Api("jeton", "compte", lambda *a: next(answers), pause=pauses.append)
    envoi.publier_worker(api, "w", {"/a.png": ("h" * 32, 1)}, lambda p: b"", "", "2026-11-01")
    assert pauses == [2.0, 4.0]  # erreur du réseau réessayée, puis 429 avec Retry-After en minuscules


def test_envoi_un_par_un_en_parallele_sous_plafond():
    files = {f"/t{i}.png": bytes([i]) for i in range(30)}
    manifest = {p: (envoi.empreinte(d, p), len(d)) for p, d in files.items()}
    claims = base64.urlsafe_b64encode(json.dumps({"wrangler_single_asset_uploads": True, "edge_kv_upload_concurrency": 8}).encode()).decode().rstrip("=")
    jwt = f"x.{claims}.y"
    seen = []

    def ouvrir(methode, url, entetes, corps):
        if url.endswith("assets-upload-session"):
            return 200, json.dumps({"success": True, "result": {"jwt": jwt, "buckets": [[h for h, _ in manifest.values()]]}}).encode(), {}
        if "/assets/upload/" in url:
            seen.append(url.rsplit("/", 1)[1])
            return 201, json.dumps({"success": True, "result": {"jwt": "fin"} if len(seen) == 30 else {}}).encode(), {}
        return 200, b'{"success": true, "result": {}}', {}

    result = envoi.publier_worker(envoi.Api("jeton", "compte", ouvrir), "w", manifest, lambda p: files[p], "", "2026-11-01")
    assert result["envoyes"] == 30 and sorted(seen) == sorted(h for h, _ in manifest.values())
    clock = [0.0]
    api = envoi.Api("j", "c", lambda *a: (200, b'{"success": true, "result": {}}', {}), pause=lambda s: clock.__setitem__(0, clock[0] + s),
                    clock=lambda: clock[0])
    old = envoi.PLAFOND_APPELS
    try:
        envoi.PLAFOND_APPELS = 3
        for _ in range(4):
            api.appel("GET", "/x")
    finally:
        envoi.PLAFOND_APPELS = old
    assert clock[0] >= envoi.FENETRE_APPELS  # le quatrième appel a attendu la fin de la fenêtre


class Reponse(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_vraies_reponses_d_eumetview_et_erreurs_du_reseau():
    import http.client
    grid = calc.Grille("x", 0, 0.02, 0, 0.02, 0.01)
    m = t("2026-12-01T10:00")
    # Réponse réelle du 2 décembre 2026 pour une heure absente de l'archive.
    absent = (b'<?xml version="1.0" encoding="UTF-8"?><ServiceExceptionReport version="1.3.0"><ServiceException '
              b'code="InvalidDimensionValue" locator="time">No nearest match found on mtg_fd:ir105_hrfi for time dimension'
              b'</ServiceException></ServiceExceptionReport>')
    with pytest.raises(lecture.ImageAbsente):
        lecture.read_piece(lecture.INFRAROUGE, grid, 0, 3, 0, 3, m, opener=lambda url, timeout=0: Reponse(absent))
    # Voisine : l'en-tête Warning (réel) dit une autre heure.
    png = io.BytesIO()
    Image.fromarray(np.full((3, 3), 120, np.uint8), "L").save(png, format="PNG")
    voisine = {"Warning": "99 Nearest value used: time=2026-12-01T09:50:00.000Z ISO8601 (mtg_fd:ir105_hrfi)"}
    with pytest.raises(lecture.Voisine):
        lecture.read_piece(lecture.INFRAROUGE, grid, 0, 3, 0, 3, m, opener=lambda url, timeout=0: Reponse(png.getvalue(), voisine))
    # Réponse coupée, PNG tronqué, HTTPException : réessayés, puis Passagere.
    for error in (http.client.IncompleteRead(b"abc"), http.client.RemoteDisconnected("fermé"), TimeoutError()):
        def raiser(url, timeout=0, error=error):
            raise error
        with pytest.raises(lecture.Passagere):
            lecture._with_retries(lambda: raiser(""), tries=2, sleep=lambda s: None)
    truncated = png.getvalue()[:30]
    with pytest.raises(lecture.Passagere):  # PNG tronqué : Pillow lève une OSError, réessayée
        lecture._with_retries(lambda: np.array(Image.open(io.BytesIO(truncated)).convert("L")), tries=2, sleep=lambda s: None)
    calls = []

    def flaky(url, timeout=0):
        calls.append(url)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"")
        return Reponse(png.getvalue(), {"Warning": "99 Nearest value used: time=2026-12-01T10:00:00.000Z ISO8601"})

    lecture_sleep = lecture.time.sleep
    try:
        lecture.time.sleep = lambda s: None
        values = lecture.read_piece(lecture.INFRAROUGE, grid, 0, 3, 0, 3, m, opener=flaky)
    finally:
        lecture.time.sleep = lecture_sleep
    assert len(calls) == 2 and values[0, 0] == 120


# --- Data Store et pluie H40B -----------------------------------------------------------------------------------------------------

LOGIN_PAGE = (b'<html><body><form id="fm1" action="login?service=x" method="post">'
              b'<input type="text" name="username"/><input type="password" name="password"/>'
              b'<input type="hidden" name="execution" value="e1s1&amp;z"/><input type="hidden" name="geolocation" value=""/>'
              b'</form></body></html>')


class FakeCas:
    """Le Data Store et le CAS, d'après le code d'EUMDAC 4.0.0 (aucun essai réel : pas de compte en local)."""

    def __init__(self, password="bon", product=b"", refuse=False, redirect=None):
        self.password, self.product, self.refuse, self.redirect = password, product, refuse, redirect
        self.calls, self.tokens, self.headers = [], 0, []
        self.calls_refused = False
        self.state = None

    def __call__(self, method, url, data=None, headers=None, follow=True):
        self.calls.append((method, url.split("?")[0]))
        self.headers.append((url.split("?")[0], dict(headers or {})))
        if self.redirect and url.startswith(self.redirect):
            return (200, {}, self.product, url) if self.product else (404, {}, b"", url)
        if url.startswith("https://user.eumetsat.int/cas/oidc/oidcAuthorize"):
            self.state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
            assert urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["code_challenge_method"] == ["S256"]
            return 200, {}, LOGIN_PAGE, "https://user.eumetsat.int/cas/login?service=x"
        if url.startswith("https://user.eumetsat.int/cas/login"):
            form = urllib.parse.parse_qs(data.decode())
            assert form["execution"] == ["e1s1&z"] and form["_eventId"] == ["submit"] and not follow
            if form["password"] != [self.password]:
                return 401, {}, b"Invalid credentials.", url
            return 302, {"location": "/cas/oidc/callbackAuthorize?x=1"}, b"", url
        if url.startswith("https://user.eumetsat.int/cas/oidc/callbackAuthorize"):
            return 302, {"location": f"https://api.eumetsat.int/cli#code=OC-1&state={self.state}"}, b"", url
        if url == "https://user.eumetsat.int/cas/oauth2.0/accessToken":
            form = urllib.parse.parse_qs(data.decode())
            assert form["grant_type"] == ["authorization_code"] and form["code"] == ["OC-1"] and form["code_verifier"][0]
            self.tokens += 1
            return 200, {"content-type": "application/json"}, json.dumps(
                {"access_token": f"jeton{self.tokens}", "refresh_token": "r", "token_type": "Bearer", "expires_in": 28800, "scope": "openid"}).encode(), url
        if url.startswith("https://api.eumetsat.int/data/download/2.0.0/collections/EO%3AEUM%3ADAT%3A1086/products/"):
            if self.refuse and not self.calls_refused:  # le premier jeton présenté est refusé (401)
                self.calls_refused = True
                return 401, {}, b"", url
            if self.redirect:
                return 302, {"location": self.redirect + "fichier.nc?signature=x"}, b"", url
            return (200, {}, self.product, url) if self.product else (404, {}, b"", url)
        raise AssertionError(url)


def h40b_file(rain_of_xy=lambda x, y: 0.0 * x + 2.5, hole=None):
    """Un fichier H40B synthétique au format du PUM-40B (netCDF 4 : rr en dixièmes de mm/h, -990 sans donnée, nx et ny en
    mètres, projection géostationnaire), sur tout le disque mais à 55 km au lieu de 2 km (201 x 201 points). [hole] : une
    tranche de colonnes mise à -990."""
    import h5py
    n = 201
    x = np.linspace(-5.5e6, 5.5e6, n).astype(np.float32)
    y = np.linspace(5.5e6, -5.5e6, n).astype(np.float32)  # nord en haut, comme on l'attend (non vérifié sur un vrai fichier)
    rr = np.round((rain_of_xy(x[None, :], y[:, None]) + np.zeros((n, n))) * 10).astype(np.int16)
    rr[0, 0] = -990
    if hole is not None:
        rr[:, hole] = -990
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        f["nx"], f["ny"] = x, y
        proj = f.create_dataset("geostationary_projection", data=np.int8(0))
        for key, value in (("perspective_point_height", 35785831.0), ("semi_major_axis", 6378169.0),
                           ("semi_minor_axis", 6356584.0), ("longitude_of_projection_origin", 0.0), ("sweep_angle_axis", "y")):
            proj.attrs[key] = value
        var = f.create_dataset("rr", data=rr)
        var.attrs["scale_factor"], var.attrs["add_offset"], var.attrs["missing_value"] = 0.1, 0.0, np.int16(-990)
        var.attrs["grid_mapping"] = "geostationary_projection"
    return buffer.getvalue()


H_GEOS = 35785831.0
ANGLE_BORD = 0.15558527  # radians : bornes de nx et ny du vrai fichier (diagnostic du 3 décembre 2026)


def h40b_pum_file(n=201, rain_of_xy=lambda x, y: 0.0 * x + 2.5, x_descending=False, y_south_up=False, step=None,
                  radians=False):
    """Un faux H40B qui reprend exactement la structure du ncdump du PUM-40B (17 mars 2025, pages 13 à 15) : netCDF 4 écrit
    comme par la bibliothèque netCDF (nx et ny en échelles de dimension attachées à rr et qind), mêmes noms, mêmes types
    (float nx et ny en "m", byte geostationary_projection aux attributs entiers, byte qind, short rr à scale_factor et
    add_offset doubles, valid_min et valid_max, missing_value -990), mêmes attributs globaux (textes), blocs et compression.
    Seule la taille change : [n] x [n] points au lieu de 5 568, la même étendue (pas de [step] mètres, 2 000 m x 5 568 / n
    par défaut). [x_descending] et [y_south_up] : axes retournés, pour couvrir l'orientation que dira le vrai fichier.
    [radians] : nx et ny en angles de balayage, comme le vrai fichier (de -ANGLE_BORD à ANGLE_BORD, ny du nord au sud ;
    attribut units toujours "m", comme dans le vrai) ; [rain_of_xy] reçoit toujours des mètres."""
    import h5py
    if radians:
        x = np.linspace(-ANGLE_BORD, ANGLE_BORD, n).astype(np.float32)
        y = np.linspace(ANGLE_BORD, -ANGLE_BORD, n).astype(np.float32)
    else:
        step = step or 2000.0 * 5568 / n
        half = step * (n - 1) / 2
        x = np.linspace(-half, half, n).astype(np.float32)
        y = np.linspace(half, -half, n).astype(np.float32)
    if x_descending:
        x = x[::-1].copy()
    if y_south_up:
        y = y[::-1].copy()
    scale = H_GEOS if radians else 1.0
    xm, ym = x.astype(float) * scale, y.astype(float) * scale
    rr = np.round((rain_of_xy(xm[None, :], ym[:, None]) + np.zeros((n, n))) * 10)
    xg, yg = np.meshgrid(xm, ym)
    outside = xg ** 2 + yg ** 2 > (5.43e6) ** 2  # hors du disque vu : -990, comme les coins du vrai fichier
    rr = np.where(outside, -990, rr).astype(np.int16)
    qind = np.where(outside, -99, 80).astype(np.int8)
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        def text(obj, key, value):
            obj.attrs.create(key, np.bytes_(value))  # attribut texte du netCDF : chaîne de longueur fixe

        for name, values, long_name in (("nx", x, "X Georeferenced Coordinate for each pixel count"),
                                        ("ny", y, "Y Georeferenced Coordinate for each pixel count")):
            axis = f.create_dataset(name, data=values, dtype="f4", chunks=(n,))
            axis.make_scale(name)
            text(axis, "units", "m")
            text(axis, "standard_name", "projection_x_coordinate" if name == "nx" else "projection_y_coordinate")
            text(axis, "long_name", long_name)
        proj = f.create_dataset("geostationary_projection", data=np.int8(0), dtype="i1")
        text(proj, "grid_mapping_name", "geostationary")
        proj.attrs.create("latitude_of_projection_origin", np.array([0.0]))
        proj.attrs.create("longitude_of_projection_origin", np.array([0.0]))
        proj.attrs.create("perspective_point_height", np.array([35785831], np.int32))
        proj.attrs.create("semi_major_axis", np.array([6378169], np.int32))
        proj.attrs.create("semi_minor_axis", np.array([6356584], np.int32))
        text(proj, "sweep_angle_axis", "y")
        text(proj, "long_name", "satellite view parameters")
        chunk = (max(n // 3, 1),) * 2
        q = f.create_dataset("qind", data=qind, dtype="i1", chunks=chunk, compression="gzip", shuffle=True)
        q.attrs.create("valid_min", np.array([0], np.int8))
        q.attrs.create("valid_max", np.array([100], np.int8))
        text(q, "long_name", "pixel quality index")
        text(q, "units", "percent")
        q.attrs.create("missing_value", np.array([-99], np.int8))
        text(q, "grid_mapping", "geostationary_projection")
        r = f.create_dataset("rr", data=rr, dtype="i2", chunks=chunk, compression="gzip", shuffle=True)
        r.attrs.create("valid_min", np.array([0], np.int16))
        r.attrs.create("valid_max", np.array([2000], np.int16))
        text(r, "long_name", "Instantaneous rain rate")
        text(r, "units", "mm/h")
        r.attrs.create("add_offset", np.array([0.0]))
        r.attrs.create("scale_factor", np.array([0.1]))
        r.attrs.create("missing_value", np.array([-990], np.int16))
        text(r, "grid_mapping", "geostationary_projection")
        for var in (q, r):
            var.dims[0].attach_scale(f["ny"])
            var.dims[1].attach_scale(f["nx"])
        for key, value in (("title", "Instantaneous rain rate"), ("license", "All intellectual property rights of the Hydrology "
                           "and Water Management SAF products belong to EUMETSAT."), ("creator_name", "H SAF"),
                           ("platform", "MTG1"), ("algorithm_version", "1.0"), ("parallax_correction", "Mode_on"),
                           ("satellite_identifier", "MTG1"), ("sub_satellite_longitude", "0.0f"),
                           ("satellite_altitude", "35785831"), ("satellite_altitude_unit", "m"), ("r_eq", "6378.169000"),
                           ("r_eq_unit", "Km"), ("r_pol", "6356.583800"), ("r_pol_unit", "Km"),
                           ("gdal_projection", "+proj=geos +a=6378169.000000 +b=6356583.800000 +lon_0=0.000000 "
                                               "+h=35785831.000000 +sweep=y"), ("Conventions", "CF-1.7")):
            text(f, key, value)
        f.attrs.create("resolution", np.array([5568], np.int16))
    return buffer.getvalue()


def test_faux_h40b_a_la_structure_du_pum_decode():
    """Le décodeur lit le fichier à la structure exacte du PUM-40B : pluie au point sous le satellite et au nord, garde
    passée, quelle que soit l'orientation des axes (prise dans nx et ny)."""
    import satellite_pluie as pluie
    field = lambda x, y: 6.0 + 0.0 * x + y / 1.0e6  # noqa: E731 (6 + y en Mm : varie du sud au nord)
    _, y30 = pluie.geos_forward(np.array([30.0]), np.array([0.0]), 35785831.0, 6378169.0, 6356584.0)
    x20, _ = pluie.geos_forward(np.array([0.0]), np.array([20.0]), 35785831.0, 6378169.0, 6356584.0)
    for flips in ({}, {"x_descending": True}, {"y_south_up": True}, {"x_descending": True, "y_south_up": True}):
        rain = pluie.decode(h40b_pum_file(rain_of_xy=field, **flips))
        assert rain.finite_share() > 0.99, flips
        assert rain.on(np.array([0.0]), np.array([0.0]))[0, 0] == pytest.approx(6.0, abs=0.06), flips
        assert rain.on(np.array([30.0]), np.array([0.0]))[0, 0] == pytest.approx(6.0 + y30[0, 0] / 1e6, abs=0.06), flips
        east = pluie.decode(h40b_pum_file(rain_of_xy=lambda x, y: 6.0 + x / 1.0e6 + 0.0 * y, **flips))
        assert east.on(np.array([0.0]), np.array([20.0]))[0, 0] == pytest.approx(6.0 + x20[0, 0] / 1e6, abs=0.06), flips


def test_diagnostic_de_structure_du_h40b_une_fois_par_passage_sans_rien_du_data_store():
    import satellite_eumetsat as eum
    cas = FakeCas(product=h40b_pum_file())
    connexion = eum.Connexion("utilisateur", "bon", http=cas)
    logs = []
    describe = sat.once_describe(logs.append)
    rain = eum.read_rain(t("2026-12-02T12:20"), connexion, log=logs.append, describe=describe)
    assert rain is not None  # le passage continue : le fichier est décodé après le diagnostic
    text = "\n".join(logs)
    for expected in ("variable rr : int16 (201, 201)", "compression gzip", "échelle de dimension oui",
                     "missing_value = -990", "scale_factor = 0.1", "sweep_angle_axis = 'y'", "perspective_point_height = 35785831",
                     "global Conventions = 'CF-1.7'", "nx : premier -5540298.5, dernier 5540298.5", "pas premier 55403", "axes ['ny', 'nx']",
                     "rr brut : 40401 points ; manquantes (-990 : 10220)", "rr brut, sans les manquantes : 30181 valeurs, min 25, max 25", "p50=25",
                     "qind brut", "point sous le satellite (0, 0) : ligne 100.0, colonne 100.0", "pluie 2.50 mm/h",
                     "part de valeurs à moins de 60° : 100.0%"):
        assert expected in text, expected
    assert "license = 'All intellectual" in text and max(len(line) for line in logs) < 400  # textes bornés
    for secret in ("utilisateur", "'bon'", "jeton1", "Bearer", "api.eumetsat.int"):
        assert secret not in text
    # Une image rattrapée du même passage : pas de second diagnostic.
    size = len(logs)
    eum.read_rain(t("2026-12-02T12:30"), connexion, log=logs.append, describe=describe)
    assert not any("diagnostic" in line or "variable " in line for line in logs[size:])

    # Un diagnostic qui casse n'arrête rien ; sans diagnostic, rien de plus au journal.
    def broken(data):
        raise RuntimeError("corps : utilisateur@exemple.org")
    logs.clear()
    assert eum.read_rain(t("2026-12-02T12:40"), connexion, log=logs.append, describe=broken) is not None
    assert logs == ["  diagnostic H40B en échec (RuntimeError)"]
    logs.clear()
    assert eum.read_rain(t("2026-12-02T12:50"), connexion, log=logs.append) is not None and logs == []
    assert '"--diagnostic"' in inspect.getsource(sat.main) and "once_describe(log) if getattr(args, \"diagnostic\"" in inspect.getsource(sat.run_pass)


def test_diagnostic_montre_des_coordonnees_d_une_autre_unite():
    """nx et ny ni en radians ni en mètres (ici en kilomètres) : decode le dit (unité inconnue) au lieu de rendre 0 % de
    valeurs ; le diagnostic montre les bornes et l'échec, sans lever d'exception."""
    import satellite_pluie as pluie
    import h5py
    data = bytearray(h40b_pum_file())
    buffer = io.BytesIO(bytes(data))
    with h5py.File(buffer, "r+") as f:
        f["nx"][...] = f["nx"][()] / 1000.0
        f["ny"][...] = f["ny"][()] / 1000.0
    logs = []
    pluie.describe(buffer.getvalue(), logs.append)
    text = "\n".join(logs)
    assert "nx : premier -5540.2983, dernier 5540.2983" in text
    assert "decode() en échec (PluieIllisible : H40B : unité de nx et ny inconnue (étendue 5540.3" in text
    with pytest.raises(pluie.PluieIllisible, match="unité de nx et ny inconnue"):
        pluie.decode(buffer.getvalue())
    logs.clear()
    pluie.describe(b"pas un netCDF", logs.append)
    assert logs[-1] == "  diagnostic H40B : structure illisible (OSError)"


def test_entree_diagnostic_du_workflow():
    with open(os.path.join(os.path.dirname(sat.__file__), ".github", "workflows", "satellite.yml"), encoding="utf-8") as source:
        workflow = source.read()
    assert "      diagnostic:\n" in workflow and "default: false" in workflow
    assert 'if [ "$DIAGNOSTIC" = "true" ]; then set -- "$@" --diagnostic; fi' in workflow
    assert "DIAGNOSTIC: ${{ inputs.diagnostic }}" in workflow


def test_projection_geostationnaire():
    import satellite_pluie as pluie
    x, y = pluie.geos_forward(np.array([0.0, 45.0]), np.array([0.0, 20.0, 100.0]), 35785831.0, 6378169.0, 6356584.0)
    assert x[0, 0] == pytest.approx(0, abs=1) and y[0, 0] == pytest.approx(0, abs=1)
    assert x[0, 1] > 1e6 and y[1, 0] > 1e6  # l'est et le nord en positif
    assert np.isnan(x[0, 2]) and np.isnan(y[0, 2])  # 100° E : invisible depuis 0°
    edge_x, _ = pluie.geos_forward(np.array([0.0]), np.array([80.0]), 35785831.0, 6378169.0, 6356584.0)
    assert 5.2e6 < edge_x[0, 0] < 5.6e6  # près du bord du disque (5 568 points de 2 km)


def test_pluie_h40b_decodee_et_rapportee_aux_points():
    import satellite_pluie as pluie
    rain = pluie.decode(h40b_file(lambda x, y: 6.0 + 0.0 * x + y / 1.0e6))  # 6 + y en Mm (positif partout) : varie du sud au nord
    lats, lons = np.array([0.0, 10.0]), np.array([0.0, 5.0])
    values = rain.on(lats, lons)
    _, y10 = pluie.geos_forward(np.array([10.0]), np.array([0.0]), rain.h, rain.a, rain.b)
    assert values[0, 0] == pytest.approx(6.0, abs=0.06)
    assert values[1, 0] == pytest.approx(6.0 + y10[0, 0] / 1e6, abs=0.06)
    assert np.isnan(rain.on(np.array([0.0]), np.array([100.0]))[0, 0])  # 100° E : hors du disque vu
    with pytest.raises(pluie.PluieIllisible):
        pluie.decode(b"pas un netCDF")
    # Garde : toutes les valeurs à moins de 60° du point sous le satellite ; un trou d'un tiers du disque rend la pluie
    # illisible (moins de 90 % de valeurs finies).
    assert rain.finite_share() == pytest.approx(1.0)
    with pytest.raises(pluie.PluieIllisible, match="90"):
        pluie.decode(h40b_file(hole=slice(60, 130)))
    # Interpolation : le tableau préparé (float64) une fois par fichier rend les mêmes valeurs que sans préparation.
    rows, cols = rain.positions(np.array([10.0, 30.0]), np.array([-5.0, 12.0]))
    assert rain.on(np.array([10.0, 30.0]), np.array([-5.0, 12.0])) == pytest.approx(calc.bilinear(rain.rain, rows, cols))
    assert rain._prepared[0].dtype == np.float64
    zone = sat.rain_on(rain, np.array([75.0, 0.0]), np.array([0.0]))
    assert np.isnan(zone[0, 0]) and np.isfinite(zone[1, 0])  # hors de rain.zone : inconnue


def test_connexion_v2_et_telechargement():
    import satellite_eumetsat as eum
    cas = FakeCas(product=h40b_file())
    connexion = eum.Connexion("utilisateur", "bon", http=cas)
    rain = eum.read_rain(t("2026-12-02T12:20"), connexion, log=lambda *_: None)
    assert rain is not None and rain.rain.shape == (201, 201)
    name = "W_IT-HSAF-ROME,SATELLITE,h40B_C_LIIB_202612021220_PINFCI.nc"
    assert any(urllib.parse.quote(name, safe="") in url for _, url in cas.calls)
    # Le jeton est gardé pour l'image suivante (pas de seconde connexion).
    eum.read_rain(t("2026-12-02T12:30"), connexion, log=lambda *_: None)
    assert cas.tokens == 1
    # Jeton refusé par le téléchargement (401) : une nouvelle connexion, une seule.
    cas = FakeCas(product=h40b_file(), refuse=True)
    made = []

    def factory():
        made.append(1)
        return cas

    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", nouvelle_http=factory), log=lambda *_: None) is not None
    assert cas.tokens == 2
    assert len(made) == 2  # une Http neuve (boîte à témoins vide) pour chaque connexion
    # Une redirection du téléchargement vers un autre hôte est suivie sans l'en-tête Authorization.
    cas = FakeCas(product=h40b_file(), redirect="https://stockage.exemple.org/")
    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", http=cas), log=lambda *_: None) is not None
    sent = [h for url, h in cas.headers if url.startswith("https://stockage.exemple.org/")]
    assert sent and all("Authorization" not in h for h in sent)
    assert any("Authorization" in h for url, h in cas.headers if url.startswith("https://api.eumetsat.int/data/"))


def test_jeton_garde_chiffre_et_repris(tmp_path, monkeypatch, capsys):
    import satellite_eumetsat as eum
    path = str(tmp_path / "jeton" / "jeton.bin")
    garde = eum.JetonGarde(path, "jeton-cloudflare", "u")
    garde.save("jeton-secret", 2_000_000_000.0)
    raw = open(path, "rb").read()
    assert b"jeton-secret" not in raw and b"bon" not in raw and b"u\"" not in raw  # chiffré, sans le mot de passe
    assert garde.load() == ("jeton-secret", 2_000_000_000.0)
    assert eum.JetonGarde(path, "autre-jeton-cloudflare", "u").load() is None  # jeton de Cloudflare changé : illisible
    assert eum.JetonGarde(path, "jeton-cloudflare", "v").load() is None  # autre compte EUMETSAT
    with open(path, "r+b") as f:  # un octet changé : refusé
        f.seek(len(raw) - 1)
        f.write(bytes([raw[-1] ^ 1]))
    assert garde.load() is None
    assert eum.JetonGarde(str(tmp_path / "absent.bin"), "jeton-cloudflare", "u").load() is None
    # Jeton gardé et valable : aucune connexion au CAS ; masqué dans les journaux d'Actions.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    garde.save("ancien", 2_000_000_000.0)
    cas = FakeCas(product=h40b_file())
    connexion = eum.Connexion("u", "bon", http=cas, garde=garde, clock=lambda: 1_999_000_000.0)
    assert eum.read_rain(t("2026-12-02T12:20"), connexion, log=lambda *_: None) is not None
    assert cas.tokens == 0 and connexion.connexions == 0 and not connexion.renouvele
    assert "::add-mask::ancien" in capsys.readouterr().out
    # Jeton gardé refusé (401) : connexion neuve, jeton neuf gardé et masqué.
    cas = FakeCas(product=h40b_file(), refuse=True)
    connexion = eum.Connexion("u", "bon", http=cas, garde=garde, clock=lambda: 1_999_000_000.0)
    assert eum.read_rain(t("2026-12-02T12:20"), connexion, log=lambda *_: None) is not None
    assert cas.tokens == 1 and connexion.renouvele and garde.load()[0] == "jeton1"
    assert "::add-mask::jeton1" in capsys.readouterr().out
    # Jeton gardé expiré : connexion neuve.
    garde.save("vieux", 1000.0)
    cas = FakeCas(product=h40b_file())
    connexion = eum.Connexion("u", "bon", http=cas, garde=garde, clock=lambda: 1_999_000_000.0)
    eum.read_rain(t("2026-12-02T12:20"), connexion, log=lambda *_: None)
    assert cas.tokens == 1
    capsys.readouterr()
    # Hors d'Actions, rien n'est écrit pour masquer (la commande afficherait le jeton).
    monkeypatch.delenv("GITHUB_ACTIONS")
    eum.mask("x")
    assert "::add-mask::" not in capsys.readouterr().out
    env = {"EUMETSAT_USERNAME": "u", "EUMETSAT_PASSWORD": "p", "CLOUDFLARE_API_TOKEN": "c"}
    assert eum.Connexion.from_env(env, jeton=path).garde.path == path
    assert eum.Connexion.from_env({"EUMETSAT_USERNAME": "u", "EUMETSAT_PASSWORD": "p"}, jeton=path).garde is None


def test_mot_de_passe_refuse_erreur_une_fois_puis_pause(tmp_path, monkeypatch, capsys):
    import satellite_eumetsat as eum
    cas = FakeCas(password="nouveau", product=h40b_file())
    connexion = eum.Connexion("u", "ancien", http=cas)
    logs = []
    assert eum.read_rain(t("2026-12-02T12:20"), connexion, log=logs.append) is None
    assert eum.read_rain(t("2026-12-02T12:30"), connexion, log=logs.append) is None  # rattrapage du même passage
    assert connexion.refus and connexion.connexions == 1  # une seule tentative au CAS
    assert "ancien" not in capsys.readouterr().out and "ancien" not in " ".join(logs)
    # Le passage note le refus dans etat.json et ne se reconnecte plus pendant REFUS_PAUSE.
    first, moment = published(tmp_path, monkeypatch)
    now = moment + dt.timedelta(minutes=25)
    sat.note_connexion(first, connexion, now)
    sat.note_connexion(first, connexion, now)  # rattrapage du même passage : rien de plus
    out = capsys.readouterr().out
    assert out.count("::error::") == 1 and "ancien" not in out
    assert first.refus_nouveau and sat.refusal_exit(first, 0) == 1  # premier refus : le passage échoue (courriel)
    assert first.refus == sat.fmt(now) and first.dirty() and first.rain_paused(now + dt.timedelta(hours=5))
    assert not first.rain_paused(now + sat.REFUS_PAUSE + dt.timedelta(minutes=1))
    first.bundle(moment, moment)
    assert json.loads(first.new[sat.WORKER_PRINCIPAL]["/" + sat.ETAT])["refus_compte"] == sat.fmt(now)
    # Après la pause, encore refusé : avertissement seulement, pas d'échec.
    later = make_passage(tmp_path / "suite", {})
    later.refus = sat.fmt(now)
    again = eum.Connexion("u", "ancien", http=FakeCas(password="nouveau"))
    eum.read_rain(t("2026-12-02T18:20"), again, log=lambda *_: None)
    sat.note_connexion(later, again, now + dt.timedelta(hours=7))
    out = capsys.readouterr().out
    assert "::warning::" in out and "::error::" not in out and sat.refusal_exit(later, 0) == 0
    # Une connexion réussie plus tard efface le refus.
    ok = eum.Connexion("u", "bon", http=FakeCas(product=h40b_file()))
    eum.read_rain(t("2026-12-02T18:20"), ok, log=lambda *_: None)
    sat.note_connexion(first, ok, now + dt.timedelta(hours=7))
    assert first.refus is None


def test_pluie_redemandee_apres_la_lecture_et_erreur_imprevue_sans_message(tmp_path, monkeypatch):
    import satellite_eumetsat as eum
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    asked = []

    def reader(moment, last=True):
        asked.append(last)
        return "pluie" if len(asked) == 2 else eum.PAS_ENCORE

    passage = make_passage(tmp_path / "a", {})
    VUS.clear()
    sat.process(passage, t("2026-12-02T12:40"), "index", reader, log=lambda *_: None, compute=fake_compute)
    assert asked == [False, True] and VUS[-1][2] == "pluie"  # seconde demande, après la lecture
    # Toujours pas là à la seconde demande : image sans pluie.
    asked.clear()
    sat.process(passage, t("2026-12-02T12:50"), "index", lambda m, last=True: (asked.append(last), eum.PAS_ENCORE)[1],
                log=lambda *_: None, compute=fake_compute)
    assert asked == [False, True] and VUS[-1][2] is None
    # Une erreur imprévue de la lecture de la pluie : l'image part sans pluie, le journal ne dit que le type.
    logs = []

    def broken(moment, last=True):
        raise RuntimeError("réponse avec utilisateur@exemple.org")

    assert sat.process(passage, t("2026-12-02T13:00"), "index", broken, log=logs.append, compute=fake_compute)
    assert VUS[-1][2] is None and any("RuntimeError" in line for line in logs) and "exemple.org" not in " ".join(logs)

    class Boom:
        refus, connexions = False, 0

        def download(self, *a, **k):
            raise RuntimeError("corps de la réponse : utilisateur@exemple.org")

    logs.clear()
    assert eum.read_rain(t("2026-12-02T12:20"), Boom(), log=logs.append) is None
    assert "RuntimeError" in logs[-1] and "exemple.org" not in logs[-1]


def test_data_store_en_echec_image_sans_pluie_jamais_d_exception():
    import satellite_eumetsat as eum
    logs = []
    assert eum.read_rain(t("2026-12-02T12:20"), None, log=logs.append) is None  # pas de secrets
    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "faux", http=FakeCas()), log=logs.append) is None
    assert "refusé" in logs[-1] and "faux" not in " ".join(logs)  # jamais le mot de passe ni une réponse dans le journal
    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", http=FakeCas(product=b"")), log=logs.append) is None
    assert "toujours pas" in logs[-1]
    first_try = eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", http=FakeCas(product=b"")), log=logs.append,
                              last=False)
    assert first_try is eum.PAS_ENCORE and "redemandée" in logs[-1]

    def down(method, url, data=None, headers=None, follow=True):
        return 500, {}, b"<html>erreur avec utilisateur@exemple.org</html>", url

    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", http=down), log=logs.append) is None
    assert "exemple.org" not in logs[-1]

    def broken_net(method, url, data=None, headers=None, follow=True):
        raise ConnectionError("réseau")

    assert eum.read_rain(t("2026-12-02T12:20"), eum.Connexion("u", "bon", http=broken_net), log=logs.append) is None
    assert eum.Connexion.from_env({}) is None and eum.Connexion.from_env({"EUMETSAT_USERNAME": "u", "EUMETSAT_PASSWORD": "p"})


# --- Le passage de bout en bout (run_pass), sans réseau -----------------------------------------------------------------------

def end_to_end(tmp_path, monkeypatch, newest, attendues=None):
    """Prépare run_pass sans réseau : rend (api, store, args). [attendues] : les couches que wait_for dit attendues."""
    import argparse
    import urllib.error
    store = {}

    def read_bytes(url, timeout=120):
        key = (url.split("//")[1].split(".")[0], url.split(".exemple.workers.dev/")[1])
        if key in store:
            return store[key]
        raise urllib.error.HTTPError(url, 404, "absent", {}, None)

    def wait_for(moment, deadline, layers=None, report=None, **kw):
        if report is not None and attendues is not None:
            report["attendues"] = attendues
            report["dernieres"] = {lecture.INFRAROUGE: newest, lecture.VISIBLE: t("2026-12-02T16:50")}
        return newest

    api = FakeApi()
    (tmp_path / "w").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "w")
    for name, value in (("CLOUDFLARE_SOUS_DOMAINE", "exemple.workers.dev"), ("CLOUDFLARE_API_TOKEN", "j"), ("CLOUDFLARE_ACCOUNT_ID", "c")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(sat, "read_bytes", read_bytes)
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    monkeypatch.setattr(sat, "compute_image", fake_compute)
    monkeypatch.setattr(sat.envoi, "Api", lambda jeton, compte: api)
    monkeypatch.setattr(sat.eumetsat.Connexion, "from_env", classmethod(lambda cls, env=None, jeton=None: None))
    monkeypatch.setattr(lecture, "legend", lambda: LEGENDE)
    monkeypatch.setattr(lecture, "wait_for", wait_for)
    monkeypatch.setattr(sat.eclairs, "search", lambda *a, **k: None)  # jamais de réseau : rien au Data Store
    real_send = sat.send

    def send_and_serve(passage, *a, **kw):
        result = real_send(passage, *a, **kw)
        store.update(live_after(passage))  # ce que les Workers servent après l'envoi
        for worker in sat.ordre_envoi():  # et les tuiles envoyées (s/, r/)
            for path, value in passage.new[worker].items():
                if path.startswith(("/s/", "/r/")):
                    if not isinstance(value, bytes):
                        with open(value, "rb") as source:
                            value = source.read()
                    store[(worker, path.lstrip("/"))] = value
        for path in [p for p in passage.new[sat.WORKER_PRINCIPAL] if p.startswith("/fond/")]:
            store[(sat.WORKER_PRINCIPAL, path.lstrip("/"))] = passage.new[sat.WORKER_PRINCIPAL][path]
        return result

    monkeypatch.setattr(sat, "send", send_and_serve)
    return api, store, argparse.Namespace(dossier="envoi", sans_envoi=False, repartir=False, attente=1, jeton=None)


def test_rattrapage_selon_le_temps_qui_reste_au_passage(tmp_path, monkeypatch):
    """Le rattrapage d'une image manquée se fait s'il reste au passage (DUREE_PASSAGE, 15 min depuis son début) le temps
    d'une image ; l'heure de parution de l'image suivante n'y entre plus (fausse quand EUMETView a une heure de retard)."""
    newest = t("2026-12-02T12:40")
    for spent, catch_up in ((1, True), (14, False), (10, True)):
        api, _, args = end_to_end(tmp_path / f"r{spent}", monkeypatch, newest)
        calls = []

        def clock(spent=spent):
            calls.append(1)  # le début du passage, puis le temps passé à l'image
            return newest + dt.timedelta(minutes=70 if len(calls) == 1 else 70 + spent)

        VUS.clear()
        assert sat.run_pass(args, log=lambda *_: None, clock=clock) == 0
        assert [m for m, _, _ in VUS] == [newest] + ([newest - sat.PAS] if catch_up else []), spent


def test_passage_de_nuit_sans_visible(tmp_path, monkeypatch):
    """De 22 h à 2 h UTC en décembre : le soleil ne se couche pas à 81° S (bas du disque) mais EUMETView ne produit pas de
    visible. Le passage ne l'attend pas et ne le lit pas : l'image part avec l'infrarouge seul."""
    for moment in (t("2026-12-02T22:30"), t("2026-12-03T00:30"), t("2026-12-03T01:30")):
        assert sat.sun_over(calc.DISQUE_LU, moment)  # pourquoi le soleil ne pouvait pas décider
        api, _, args = end_to_end(tmp_path / moment.strftime("%d%H%M"), monkeypatch, moment, attendues=(lecture.INFRAROUGE,))
        VUS.clear()
        assert sat.run_pass(args, log=lambda *_: None, clock=lambda m=moment: m + dt.timedelta(minutes=21)) == 0
        assert VUS and all(visible is False for _, visible, _ in VUS)
        assert [c[1].split("/")[-1] for c in api.calls if c[0] == "PUT"][:len(sat.ordre_envoi())] == list(sat.ordre_envoi())


def test_passage_de_bout_en_bout(tmp_path, monkeypatch):
    newest = t("2026-12-02T12:40")
    api, store, args = end_to_end(tmp_path, monkeypatch, newest)
    clock = lambda: newest + dt.timedelta(minutes=21)  # noqa: E731
    VUS.clear()
    assert sat.run_pass(args, log=lambda *_: None, clock=clock) == 0
    assert VUS and all(visible is True for _, visible, _ in VUS)  # de jour, le visible est attendu et lu
    puts = [c[1].split("/")[-1] for c in api.calls if c[0] == "PUT"]
    # L'image nouvelle, puis (le calcul d'essai étant instantané) le rattrapage d'une image manquée : fin puis principal.
    assert puts == list(sat.ordre_envoi()) * 2
    # Pas d'image nouvelle : rien n'est envoyé, sortie 0 (la dernière image est récente).
    api.calls.clear()
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)
    assert sat.run_pass(args, log=lambda *_: None, clock=clock) == 0
    assert not any(c[0] == "PUT" for c in api.calls)
    # Le dossier de travail n'est jamais le dossier courant ni un dossier hors de lui.
    for bad in (".", "..", str(tmp_path.parent)):
        with pytest.raises(SystemExit):
            sat.safe_folder(bad)


def test_panne_exterieure_courriel_seulement_quand_il_faut_agir(tmp_path, monkeypatch):
    """Le 3 décembre 2026, EUMETView listait ses images 60 à 70 min après leur heure : l'alerte de 80 minutes partait à presque
    chaque passage. Échec (courriel) seulement si EUMETView a une image d'au moins une heure plus récente que notre dernière
    (la panne est ici), ou après 3 heures sans image ; sinon un avertissement."""
    first, moment = published(tmp_path, monkeypatch, moment=t("2026-12-03T10:00"))
    said = []
    monkeypatch.setattr(sat, "annonce", lambda kind, message: said.append((kind, message)))
    IR = lecture.INFRAROUGE
    assert sat.stale_exit(first, moment + dt.timedelta(minutes=60)) == 0 and said == []  # moins de 80 min : rien
    # 11 h 20 : EUMETView n'a que 10 h 20 (son propre retard) ; la lecture de 10 h 20 a échoué ici : avertissement.
    assert sat.stale_exit(first, t("2026-12-03T11:21"), {IR: t("2026-12-03T10:20")}) == 0
    assert said[-1][0] == "warning" and "EUMETView n'a rien de plus récent que 2026-12-03T10:20Z" in said[-1][1]
    # Capacités inconnues : avertissement aussi.
    assert sat.stale_exit(first, t("2026-12-03T11:21")) == 0 and "inconnues" in said[-1][1]
    # EUMETView a une image d'une heure plus récente que la nôtre : 10 h 20 y est depuis 40 min au moins, panne ici.
    assert sat.stale_exit(first, t("2026-12-03T11:30"), {IR: t("2026-12-03T11:00")}) == 1
    assert said[-1][0] == "error" and "la panne est de notre côté" in said[-1][1]
    assert sat.stale_exit(first, t("2026-12-03T11:30"), {IR: t("2026-12-03T10:50")}) == 0  # 50 min d'avance : pas encore
    # Plus de 3 heures sans image : échec quelle qu'en soit la cause.
    assert sat.stale_exit(first, t("2026-12-03T13:01"), {IR: t("2026-12-03T10:00")}) == 1 and "plus de 3 h" in said[-1][1]
    assert sat.stale_exit(first, t("2026-12-03T12:59"), {IR: t("2026-12-03T10:00")}) == 0
    assert sat.stale_exit(None, moment) == 1


def test_manifeste_de_72_heures_liste_les_heures_des_niveaux_fins():
    newest = t("2026-12-02T12:40")
    fine = [newest - k * sat.PAS for k in range(18)]  # 18 images à 20 minutes
    hourly = [m for m in (t("2026-12-02T06:00") - dt.timedelta(hours=h) for h in range(80)) if sat.kept(m, newest)[0]]
    main = full_state(fine + hourly, levels=(0, 1)) | full_state(fine, levels=(2,))
    fin = full_state(fine + hourly, levels=(5,)) | full_state(fine, levels=(3, 4))
    app = sat.manifest({sat.WORKER_PRINCIPAL: main, sat.WORKER_FIN: fin}, set(), newest, newest, {w: w for w in sat.ordre_envoi()})
    assert len(app["times"]) == 84  # 18 + 66 heures rondes
    by_level = {lv["id"]: lv for lv in app["levels"]}
    for level in (0, 5, 1):
        assert "times" not in by_level[level]
    for level in (2, 3, 4):
        assert by_level[level]["times"] == [sat.fmt(m) for m in sorted(fine)]


# --- Relecture du 2 décembre 2026, seconde passe ------------------------------------------------------------------------------

def capabilities_opener(sequence):
    """Capacités d'EUMETView qui suivent [sequence] : une liste de {couche: heure} lue à chaque relecture."""
    calls = [0]

    def opener(url, timeout=60):
        layer = lecture.VISIBLE if "/vis06_hrfi/" in url else lecture.INFRAROUGE
        step = sequence[min(calls[0] // 2, len(sequence) - 1)]  # chaque relecture lit l'infrarouge puis le visible
        calls[0] += 1
        return Reponse(f'<Dimension name="time" default="{step[layer]}:00Z" units="ISO8601">'.encode())

    return opener


def run_wait(sequence, moment, deadline=2000):
    now = [1000.0]
    report = {}
    found = lecture.wait_for(t(moment), deadline=deadline, pause=15, opener=capabilities_opener(sequence),
                             clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
                             layers=(lecture.INFRAROUGE, lecture.VISIBLE), report=report)
    return found, report


def test_visible_attendu_d_apres_ses_capacites_et_non_le_soleil():
    IR, VIS = lecture.INFRAROUGE, lecture.VISIBLE
    # La nuit : le dernier visible est celui du soir ; seul l'infrarouge est attendu, son heure est rendue.
    found, report = run_wait([{IR: "2026-12-02T22:30", VIS: "2026-12-02T16:50"}], "2026-12-02T22:30")
    assert found == t("2026-12-02T22:30") and report["attendues"] == (IR,)
    # De jour, le visible en retard d'une image : on l'attend ; rendu dès qu'il paraît.
    found, report = run_wait([{IR: "2026-12-02T12:40", VIS: "2026-12-02T12:30"}] * 3 + [{IR: "2026-12-02T12:40", VIS: "2026-12-02T12:40"}],
                             "2026-12-02T12:40")
    assert found == t("2026-12-02T12:40") and report["attendues"] == (IR, VIS) and report["lectures"] == 4
    # L'heure rendue est la plus récente présente dans toutes les couches attendues (la plus petite des dernières).
    found, _ = run_wait([{IR: "2026-12-02T12:50", VIS: "2026-12-02T12:40"}], "2026-12-02T12:40")
    assert found == t("2026-12-02T12:40")
    # Au soir, le visible cesse à 16:50 : encore attendu quand l'infrarouge a 17:00 (10 minutes de retard), lâché quand
    # l'infrarouge a 17:10 (20 minutes) ; l'heure de l'infrarouge seul est alors rendue, dans le même passage.
    found, report = run_wait([{IR: "2026-12-02T17:00", VIS: "2026-12-02T16:50"}] * 2 + [{IR: "2026-12-02T17:10", VIS: "2026-12-02T16:50"}],
                             "2026-12-02T17:00")
    assert found == t("2026-12-02T17:10") and report["attendues"] == (IR,)
    assert lecture.expected_layers({IR: t("2026-12-02T17:00"), VIS: t("2026-12-02T16:50")}) == (IR, VIS)
    assert lecture.expected_layers({IR: t("2026-12-02T17:10"), VIS: t("2026-12-02T16:50")}) == (IR,)
    # Échéance sans le visible attendu : rien.
    found, _ = run_wait([{IR: "2026-12-02T12:40", VIS: "2026-12-02T12:30"}], "2026-12-02T12:40", deadline=1040)
    assert found is None


def test_capacites_du_visible_illisibles_veulent_dire_visible_non_attendu():
    """Une panne des capacités du seul visible ne bloque rien : jamais lues pendant cette attente, le visible n'est pas
    attendu et l'heure de l'infrarouge est rendue à la première relecture ; lues une fois puis illisibles, la dernière
    heure lue est reprise. Aucune n'est comptée comme relecture illisible (réservé à l'infrarouge)."""
    IR, VIS = lecture.INFRAROUGE, lecture.VISIBLE

    def opener_with(visible_times):
        calls = {"vis": 0}

        def opener(url, timeout=60):
            if "/vis06_hrfi/" in url:
                calls["vis"] += 1
                if calls["vis"] > len(visible_times):
                    raise OSError("capacités du visible en panne")
                return Reponse(f'<Dimension name="time" default="{visible_times[calls["vis"] - 1]}:00Z" units="ISO8601">'.encode())
            return Reponse(b'<Dimension name="time" default="2026-12-02T12:40:00Z" units="ISO8601">')

        return opener

    def wait(opener, moment="2026-12-02T12:40", deadline=2000):
        now, report = [1000.0], {}
        found = lecture.wait_for(t(moment), deadline=deadline, pause=15, opener=opener, clock=lambda: now[0],
                                 sleep=lambda s: now.__setitem__(0, now[0] + s), layers=(IR, VIS), report=report)
        return found, report

    # De jour, visible jamais lisible : l'infrarouge seul est attendu, son heure rendue tout de suite.
    found, report = wait(opener_with([]))
    assert found == t("2026-12-02T12:40") and report["attendues"] == (IR,) and report["lectures"] == 1
    assert report["illisibles"] == 0 and VIS not in report["dernieres"]
    # Visible lu une fois en retard d'une image (attendu), puis illisible : sa dernière heure lue est reprise, donc il
    # reste attendu et l'échéance passe sans image plutôt que de rendre une heure sans le visible.
    found, report = wait(opener_with(["2026-12-02T12:30"]), deadline=1040)
    assert found is None and report["attendues"] == (IR, VIS) and report["dernieres"][VIS] == t("2026-12-02T12:30")
    assert report["illisibles"] == 0 and report["lectures"] > 1
    # Visible lu à l'heure puis illisible aux relectures suivantes : rien ne bloque, l'heure est rendue.
    found, report = wait(opener_with(["2026-12-02T12:40"]))
    assert found == t("2026-12-02T12:40") and report["attendues"] == (IR, VIS)


def test_lecture_sans_visible_et_visible_voisin_quand_il_est_produit():
    piece, _, calls = fake_reads()
    night = sat.read_inputs(t("2026-12-02T22:30"), visible=False, read_piece=piece, log=lambda *_: None)
    assert not any(layer == lecture.VISIBLE for layer, _ in calls)  # pas une requête du visible
    assert night["vis3"] is None and night["visD"] is None and "vis4" not in night and night["ir3"] is not None

    def neighbour(layer, grid, r0, r1, c0, c1, moment):
        if layer == lecture.VISIBLE:
            raise lecture.Voisine("le serveur a pris 22:20")
        return np.ones((r1 - r0, c1 - c0), np.float32)

    # Visible produit (ses capacités le disent) mais voisin pour cette heure : pas encore paru, quel que soit le soleil.
    with pytest.raises(sat.VisibleEnRetard):
        sat.read_inputs(t("2026-12-02T22:30"), visible=True, read_piece=neighbour, log=lambda *_: None)
    # Une image plus récente du visible existe déjà (cycle sauté de jour, rattrapé) : la voisine veut dire "pas de visible",
    # l'image part avec l'infrarouge seul au lieu d'être perdue après trois échecs.
    skipped = sat.read_inputs(t("2026-12-02T12:40"), visible=sat.SI_PRESENT, read_piece=neighbour, log=lambda *_: None)
    assert skipped["vis3"] is None and skipped["visD"] is None and skipped["ir3"] is not None
    assert sat.visible_state(t("2026-12-02T12:40"), True, t("2026-12-02T12:50")) == sat.SI_PRESENT
    assert sat.visible_state(t("2026-12-02T12:40"), True, t("2026-12-02T12:30")) is True
    assert sat.visible_state(t("2026-12-02T22:30"), False, t("2026-12-02T16:50")) is False
    assert sat.visible_state(t("2026-12-02T16:50"), False, t("2026-12-02T16:50")) == sat.SI_PRESENT  # rattrapage du soir


def test_dependances_figees_avec_empreintes_et_jeton_garde_dans_le_cache():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "requirements-satellite.txt"), encoding="utf-8") as source:
        text = source.read()
    lines = [line for line in text.replace("\\\n", " ").splitlines() if line.strip() and not line.startswith("#")]
    names = set()
    for line in lines:
        spec = line.split()[0]
        assert "==" in spec and "--hash=sha256:" in line, line  # version figée, empreintes
        names.add(spec.split("==")[0])
    assert names == {"numpy", "pillow", "scipy", "h5py", "blake3"}
    yaml = pytest.importorskip("yaml")
    with open(os.path.join(here, ".github", "workflows", "satellite.yml"), encoding="utf-8") as source:
        flow = yaml.safe_load(source)
    steps = flow["jobs"]["satellite"]["steps"]
    runs = "\n".join(s.get("run", "") for s in steps)
    assert "pip install --quiet --require-hashes -r requirements-satellite.txt" in runs
    assert "--jeton jeton-eumetsat/jeton.bin" in runs
    restore = [s for s in steps if s.get("uses", "").startswith("actions/cache/restore")]
    save = [s for s in steps if s.get("uses", "").startswith("actions/cache/save")]
    assert restore and restore[0]["with"]["path"] == "jeton-eumetsat" and restore[0]["with"]["restore-keys"] == "eumetsat-jeton-"
    assert save and "steps.passage.outputs.jeton_neuf == 'oui'" in save[0]["if"] and "!cancelled()" in save[0]["if"]
    assert [s for s in steps if s.get("id") == "passage"]
    # Le jeton gardé n'est jamais dans le dossier de travail (vidé à chaque passage).
    assert not "jeton-eumetsat/jeton.bin".startswith("satellite-envoi")


def test_sortie_jeton_neuf_pour_le_cache(tmp_path, monkeypatch):
    out = tmp_path / "sortie.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))

    class Neuve:
        refus, connexions, renouvele = False, 1, True

    passage = make_passage(tmp_path / "p", {})
    connexion = Neuve()
    sat.note_connexion(passage, connexion, t("2026-12-02T12:40"))
    sat.note_connexion(passage, connexion, t("2026-12-02T12:50"))  # une seule ligne par passage
    assert out.read_text(encoding="utf-8") == "jeton_neuf=oui\n"


def test_outil_de_comparaison_de_la_pluie_sans_compte(tmp_path):
    import satellite_comparer_pluie as comparer

    def field(lats, lons):
        la, lo = np.meshgrid(lats, lons, indexing="ij")
        return np.clip(4 * np.sin(la / 1.3 + 0.4) * np.cos(lo / 1.7 + 0.2), 0, None)

    moment = t("2026-12-02T12:00")
    grid = calc.level_grid(2)
    rain = field(grid.lats(), grid.lons())
    files = {}
    for row, col in calc.tiles_of(2):
        ys, xs = calc.tile_slice(2, row, col)
        if not (17 <= row <= 18 and 24 <= col <= 25):
            continue
        rgb = calc.encode(np.zeros_like(rain[ys, xs]), np.full_like(rain[ys, xs], 100.0), rain[ys, xs])
        buffer = io.BytesIO()
        Image.fromarray(np.ascontiguousarray(rgb), "RGB").save(buffer, format="PNG")
        files[f"https://base/s/{moment:%Y%m%d%H%M}/2/{row}-{col}.png"] = buffer.getvalue()
    app = {"times": [sat.fmt(moment)], "rain_times": [sat.fmt(moment)], "path": sat.TUILES, "rain": {"max": calc.RAIN_MAX},
           "levels": [{"id": 2, "step": 0.02, "base": "https://base/", "times": [sat.fmt(moment)]}]}
    files["https://base/satellite.json"] = json.dumps(app).encode()

    def reference(flip):
        def read(s, w, n, e, m):
            lats, lons = np.arange(n, s, -0.05), np.arange(w, e, 0.05)
            return (field(-lats, lons) if flip else field(lats, lons)), lats, lons
        return read

    logs = []
    box = (40.0, 1.0, 47.0, 14.0)
    assert comparer.run("https://base", None, 2, box, 0.1, read=files.__getitem__, read_reference=reference(False),
                        log=logs.append, now=moment + dt.timedelta(hours=1)) == 0
    assert "Conforme" in logs[-1]
    assert comparer.run("https://base", moment, 2, box, 0.1, read=files.__getitem__, read_reference=reference(True),
                        log=logs.append) == 1
    assert "nord sud retourne colle mieux" in logs[-1]


def test_outil_de_comparaison_relit_les_dixiemes_de_h40b_comme_l_app():
    """6 décembre 2026 : 0,1 mm/h (octet 10 par calc.encode) se relisait 0,092, sous le seuil de pluie ; la table le relit 0,1,
    comme l'app, et laisse aux octets sans dixième (bords, moyennes) leur valeur."""
    import satellite_comparer_pluie as comparer
    table = comparer.rain_table(calc.RAIN_MAX)
    for tenth in range(21):
        mm = tenth / 10
        code = int(calc.encode(np.zeros((1, 1)), np.full((1, 1), 100.0), np.full((1, 1), mm))[0, 0, 2])
        assert table[code] == pytest.approx(mm, abs=1e-9)
    for code in (1, 7, 8, 9, 11, 14):
        assert table[code] == pytest.approx((code / 255) ** 2 * calc.RAIN_MAX)
    assert all(table[i] >= table[i - 1] for i in range(1, 256))
    assert table[0] == 0 and table[255] == pytest.approx(calc.RAIN_MAX)


# --- Premier passage réel, 3 décembre 2026 : EUMETView arrêté, rattrapage, diagnostic sans image nouvelle -----------------

def test_eumetview_en_retard_annonce_et_capacites_au_journal(capsys):
    """Le 3 décembre 2026, toutes les couches d'EUMETView se sont arrêtées vers 7 h 40 (Meteosat 12 et MSG) : le passage le
    dit en avertissement, avec l'heure de chaque couche, au lieu d'un simple "rien à faire"."""
    IR, VIS = lecture.INFRAROUGE, lecture.VISIBLE
    seen = {IR: t("2026-12-03T07:40"), VIS: t("2026-12-03T07:40")}
    logs = []
    sat.no_new_image(t("2026-12-03T07:40"), seen, t("2026-12-03T08:41"), logs.append)
    out = capsys.readouterr().out
    assert out.startswith("::warning::EUMETView en retard : sa dernière image date de 2026-12-03T07:40Z, il y a 61 minutes")
    assert "ir105_hrfi 2026-12-03T07:40Z" in out and "vis06_hrfi 2026-12-03T07:40Z" in out and logs == []
    # Retard ordinaire (image parue il y a 30 minutes, la suivante pas encore) : une ligne au journal, pas d'avertissement.
    sat.no_new_image(t("2026-12-03T07:40"), {IR: t("2026-12-03T07:40")}, t("2026-12-03T08:10"), logs.append)
    assert capsys.readouterr().out == ""
    assert logs == ["Pas d'image nouvelle après 2026-12-03T07:40Z : rien à faire (capacités d'EUMETView : ir105_hrfi 2026-12-03T07:40Z)."]


def test_reprise_apres_une_panne_d_eumetview_l_image_la_plus_recente_d_abord(tmp_path, monkeypatch):
    """Après une heure d'arrêt d'EUMETView, ses capacités listent 8 h 50 : le passage traite le créneau de 20 minutes le plus
    récent, 8 h 40 (pas 8 h 00, le suivant de la dernière publiée, ni 8 h 50, hors de la cadence), puis, s'il reste du temps,
    rattrape la plus récente des manquées (8 h 20), jamais la plus vieille."""
    api, store, args = end_to_end(tmp_path, monkeypatch, t("2026-12-03T07:40"))
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T08:01")) == 0
    seen_now = [t("2026-12-03T08:50")]
    asked = []

    def wait_for(moment, deadline, **kw):
        asked.append(moment)
        return seen_now[0] if seen_now[0] >= moment else None

    monkeypatch.setattr(lecture, "wait_for", wait_for)
    VUS.clear()
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T09:08")) == 0
    assert asked == [t("2026-12-03T08:00")]
    assert [moment for moment, _, _ in VUS] == [t("2026-12-03T08:40"), t("2026-12-03T08:20")]
    # Plus de temps pour un rattrapage (le passage a déjà travaillé 14 de ses 15 minutes) : l'image seule.
    seen_now[0] = t("2026-12-03T09:30")
    VUS.clear()
    times = iter([t("2026-12-03T09:47")] + [t("2026-12-03T10:01")] * 50)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: next(times)) == 0
    assert [moment for moment, _, _ in VUS] == [t("2026-12-03T09:20")]


def test_cadence_de_20_minutes_et_attente_courte():
    """Une image toutes les 20 minutes (:00, :20, :40) ; le passage n'attend que 4 minutes (le minuteur le lance quand l'image
    doit être là). Une image à :10, :30 ou :50 publiée avant le passage à 20 minutes compte pour son créneau : la suivante
    demandée est le créneau d'après, jamais une heure hors de la cadence."""
    assert sat.PAS == dt.timedelta(minutes=20) and sat.ATTENTE == 240
    assert [sat.slot(t(f"2026-12-03T08:{m:02d}")).minute for m in (0, 10, 19, 20, 39, 40, 50, 59)] == [0, 0, 0, 20, 20, 40, 40, 40]
    assert sat.slot(t("2026-12-03T07:50")) + sat.PAS == t("2026-12-03T08:00")
    assert sat.H40B_PAS == dt.timedelta(minutes=10)  # H40B reste aux 10 minutes pour le diagnostic


class DiagConnexion:
    """Un Data Store où seul le fichier de [present] existe ; retient les produits demandés."""
    refus, connexions, renouvele = None, 0, False

    def __init__(self, present, data=b"octets du fichier", error=None):
        self.present, self.data, self.error, self.asked = present, data, error, []

    def download(self, collection, product, entry=None):
        self.asked.append(product)
        if self.error:
            raise self.error
        return self.data if product == pluie_file_name(self.present) else None


def pluie_file_name(moment):
    import satellite_pluie as pluie
    return pluie.file_name(moment)


def test_diagnostic_du_dernier_fichier_h40b_paru():
    import satellite_eumetsat as eum
    described, logs = [], []
    connexion = DiagConnexion(t("2026-12-03T08:00"))
    # À 8 h 42, on essaie 8 h 20, 8 h 10, puis 8 h 00 (paru) : décrit, puis on s'arrête.
    assert sat.diagnose_latest(connexion, t("2026-12-03T08:42"), logs.append, described.append) == t("2026-12-03T08:00")
    assert [name[-22:-10] for name in connexion.asked] == ["202612030820", "202612030810", "202612030800"]
    assert connexion.asked[0].endswith("202612030820_PINFCI.nc") and described == [b"octets du fichier"]
    assert "image de 2026-12-03T08:00Z (2 heure(s) plus récente(s) absente(s))" in logs[-1]
    # Rien sur deux heures : dit, sans exception.
    logs.clear()
    assert sat.diagnose_latest(DiagConnexion(t("2026-12-01T00:00")), t("2026-12-03T08:42"), logs.append, described.append) is None
    assert "aucun fichier de 2026-12-03T06:30Z à 2026-12-03T08:20Z" in logs[-1]
    # Erreurs : le type seul, jamais le message (il pourrait porter une réponse du Data Store).
    logs.clear()
    boom = DiagConnexion(t("2026-12-03T08:00"), error=RuntimeError("réponse : utilisateur@exemple.org"))
    assert sat.diagnose_latest(boom, t("2026-12-03T08:42"), logs.append, described.append) is None
    assert logs == ["  diagnostic H40B : Data Store en échec (RuntimeError)"]
    refused = DiagConnexion(t("2026-12-03T08:00"), error=eum.RefusCompte("connexion : identifiant ou mot de passe refusé par le CAS"))
    logs.clear()
    sat.diagnose_latest(refused, t("2026-12-03T08:42"), logs.append, described.append)
    assert logs == ["  diagnostic H40B : connexion : identifiant ou mot de passe refusé par le CAS"]
    logs.clear()
    sat.diagnose_latest(None, t("2026-12-03T08:42"), logs.append, described.append)
    assert "secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD absents" in logs[-1]


def test_diagnostic_tourne_meme_sans_image_nouvelle(tmp_path, monkeypatch):
    """L'entrée diagnostic décrit le dernier fichier H40B paru au début du passage, même quand EUMETView n'a rien de neuf ; une
    seule fois par passage (pas de second diagnostic pendant l'image) ; sans l'entrée, aucun téléchargement de diagnostic."""
    api, store, args = end_to_end(tmp_path, monkeypatch, t("2026-12-03T07:40"))
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T08:01")) == 0
    described = []
    monkeypatch.setattr(sat.pluie, "describe", lambda data, log=print: described.append(data))
    connexion = DiagConnexion(t("2026-12-03T08:10"))
    monkeypatch.setattr(sat.eumetsat.Connexion, "from_env", classmethod(lambda cls, env=None, jeton=None: connexion))
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)  # EUMETView arrêté
    args.diagnostic = True
    logs = []
    assert sat.run_pass(args, log=logs.append, clock=lambda: t("2026-12-03T08:38")) == 0
    assert described == [b"octets du fichier"] and connexion.asked[0].endswith("202612030820_PINFCI.nc")
    assert any("dernier fichier paru, image de 2026-12-03T08:10Z" in line for line in logs)
    # Avec une image nouvelle : le diagnostic au début, puis l'image lit sa pluie sans second diagnostic.
    described.clear()
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: t("2026-12-03T08:10"))
    monkeypatch.setattr(sat.eumetsat, "read_rain", lambda moment, conn, log, last=True, describe=None: (describe and describe(b"x"), None)[1])
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T08:31")) == 0
    assert described == [b"octets du fichier"]
    # Sans l'entrée : aucun téléchargement de diagnostic.
    args.diagnostic = False
    connexion.asked.clear()
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T08:48")) == 0
    assert connexion.asked == []


def test_fond_nourri_trois_fois_par_jour_a_20_minutes():
    """À 20 minutes, chaque nœud du fond (heure de la journée) est nourri par 3 images par jour (H - 20, H, H + 20), contre 6
    à 10 minutes : SEUIL_FOND (12 images, gardé en images) demande quatre jours au lieu de deux."""
    day = [t("2026-12-03T00:00") + k * sat.PAS for k in range(72)]
    fed = [0] * calc.KNOTS
    for moment in day:
        fed[calc.knots_around(moment)[3]] += 1
    assert fed == [3] * calc.KNOTS
    assert sat.SEUIL_FOND / 3 == 4


# --- Premier diagnostic réel, 3 décembre 2026 : nx et ny en radians ---------------------------------------------------------

POINTS_PLUIE = (("nadir", 0.0, 0.0), ("Tunis", 36.8, 10.2), ("45° N", 45.0, 0.0), ("45° S 30° O", -45.0, -30.0))


def check_rain_at_points(rain):
    """Pluie 12 + (x + y) / 1 Mm (x, y en mètres geos) retrouvée aux quatre points (au dixième de mm/h près)."""
    import satellite_pluie as pluie
    for label, lat, lon in POINTS_PLUIE:
        x, y = pluie.geos_forward(np.array([lat]), np.array([lon]), H_GEOS, 6378169.0, 6356584.0)
        expected = 12.0 + (x[0, 0] + y[0, 0]) / 1e6
        assert rain.on(np.array([lat]), np.array([lon]))[0, 0] == pytest.approx(expected, abs=0.06), label


def test_axes_en_radians_comme_le_vrai_fichier():
    """Le vrai H40B donne nx et ny en angles de balayage (radians) malgré units = "m" : convertis en mètres (angle x h), la
    pluie se retrouve au nadir, à Tunis, à 45° N et à 45° S 30° O, dans les quatre orientations ; la garde des 90 % passe.
    Un fichier conforme au manuel (mètres) marche toujours."""
    import satellite_pluie as pluie
    field = lambda x, y: 12.0 + (x + y) / 1.0e6  # noqa: E731
    for flips in ({}, {"x_descending": True}, {"y_south_up": True}, {"x_descending": True, "y_south_up": True}):
        rain = pluie.decode(h40b_pum_file(rain_of_xy=field, radians=True, **flips))
        assert rain.unit == "radians" and rain.finite_share() > 0.99, flips
        assert abs(rain.nx).max() == pytest.approx(ANGLE_BORD * H_GEOS, rel=1e-6)
        check_rain_at_points(rain)
    metres = pluie.decode(h40b_pum_file(rain_of_xy=field))
    assert metres.unit == "mètres"
    check_rain_at_points(metres)
    x, y, unit = pluie.axes_in_metres(np.array([-0.1, 0.1]), np.array([0.1, -0.1]), H_GEOS)
    assert unit == "radians" and list(x) == [-0.1 * H_GEOS, 0.1 * H_GEOS]
    with pytest.raises(pluie.PluieIllisible, match="unité"):
        pluie.axes_in_metres(np.array([-5.0, 5.0]), np.array([5.0, -5.0]), H_GEOS)


def test_vrai_format_du_h40b_en_taille_reelle():
    """Le faux fichier à la taille et aux axes exacts du vrai (5 568 x 5 568, nx de -0,15558527 à 0,15558527 rad, pas de
    5,5894256e-05, ny du nord au sud) : décodé avec la garde des 90 %, pluie aux quatre points ; le diagnostic dit radians."""
    import satellite_pluie as pluie
    data = h40b_pum_file(n=5568, rain_of_xy=lambda x, y: 12.0 + (x + y) / 1.0e6, radians=True)
    rain = pluie.decode(data)
    import h5py
    with h5py.File(io.BytesIO(data), "r") as f:
        nx, ny = f["nx"][()], f["ny"][()]
    assert nx[0] == pytest.approx(-ANGLE_BORD) and ny[0] == pytest.approx(ANGLE_BORD)
    assert float(nx[1] - nx[0]) == pytest.approx(5.5894256e-05, rel=1e-4)
    assert rain.rain.shape == (5568, 5568) and rain.finite_share() > 0.99
    check_rain_at_points(rain)
    logs = []
    pluie.describe(data, logs.append)
    text = "\n".join(logs)
    assert "nx et ny lus en radians" in text and "point sous le satellite (0, 0) : ligne 2783.6, colonne 2783.6" in text  # comme le vrai diagnostic
    assert "part de valeurs à moins de 60° : 100.0%" in text


# --- Panne du 3 décembre 2026 à 10 h : l'état du fin écrasé par celui du principal --------------------------------------------

class RecordingApi(FakeApi):
    """FakeApi qui retient, par Worker, les octets envoyés pour chaque empreinte."""

    def __init__(self, known=()):
        super().__init__(known)
        self.sent = {}
        self.worker = None

    def appel(self, methode, chemin, corps=None, type_corps=None, jeton=None, requete=None):
        if chemin.endswith("assets-upload-session"):
            self.worker = chemin.split("/scripts/")[1].split("/")[0]
        if chemin.endswith("/assets/upload"):
            import re
            for h, data in re.findall(rb'name="([0-9a-f]{32})".*?\r\n\r\n(.*?)\r\n--', corps, re.S):
                self.sent.setdefault(self.worker, {})[h.decode()] = base64.b64decode(data)
        return super().appel(methode, chemin, corps, type_corps, jeton, requete)


def test_chaque_worker_recoit_son_propre_etat(tmp_path, monkeypatch):
    """Les octets envoyés sous l'empreinte de l'etat.json du fin sont le corps du fin (ses seules tuiles, sans fond ni
    comptes), et ceux du principal, le sien : avant, le principal écrasait le fin (même chemin, un seul dictionnaire)."""
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    passage = make_passage(tmp_path / "a", {})
    moment = t("2026-12-03T09:40")
    sat.process(passage, moment, "index", log=lambda *_: None, compute=fake_compute)
    api = RecordingApi()
    sat.send(passage, moment, moment, api, log=lambda *_: None)
    files, _ = passage.bundle(moment, moment)
    for worker in sat.ordre_envoi():
        h = files[worker]["/" + sat.ETAT][0]
        body = json.loads(api.sent[worker][h])
        assert body == json.loads(passage.new[worker]["/" + sat.ETAT])
        assert all(sat.owner(p) == worker for p in body["fichiers"]), worker
        assert body["fichiers"] or worker == sat.WORKER_ECLAIRS, worker  # pas d'éclairs dans cet essai
    fin = json.loads(api.sent[sat.WORKER_FIN][files[sat.WORKER_FIN]["/" + sat.ETAT][0]])
    assert set(fin) == {"version", "fichiers"} and len(fin["fichiers"]) == 160 + 63 + 36
    main = json.loads(api.sent[sat.WORKER_PRINCIPAL][files[sat.WORKER_PRINCIPAL]["/" + sat.ETAT][0]])
    assert "fond" in main and not any(p.split("/")[3] in ("3", "4", "5") for p in main["fichiers"] if p.startswith("/s/"))


def test_jamais_un_fichier_sous_une_autre_empreinte():
    """Garde de l'envoi : les octets rendus pour un chemin doivent avoir son empreinte ; sinon ErreurCloudflare, avant tout
    envoi (Cloudflare ne vérifie pas)."""
    good, bad = b'{"version":1,"fichiers":{}}', b'{"version":1,"fichiers":{"/s/x":1}}'
    manifest = {"/etat.json": (envoi.empreinte(good, "/etat.json"), len(good))}
    api = FakeApi()
    with pytest.raises(envoi.ErreurCloudflare, match="contenu différent de son empreinte"):
        envoi.publier_worker(api, "mawsim-satellite-fin", manifest, lambda path: bad, "", "2026-11-01")
    assert not any(c[1].endswith("/assets/upload") or c[0] == "PUT" for c in api.calls)
    api = FakeApi()
    assert envoi.publier_worker(api, "mawsim-satellite-fin", manifest, lambda path: good, "", "2026-11-01")["envoyes"] == 1


def test_etat_du_fin_ecrase_repare_au_chargement_et_renvoye(tmp_path, monkeypatch, capsys):
    """L'état en ligne du 3 décembre : le fin sert l'état du principal (niveaux 0 à 2, fond, comptes). Au chargement, chaque
    Worker ne garde que ses chemins (avertissement au journal) ; le passage renvoie l'état réparé même sans image nouvelle,
    sans --repartir, et le fin sert de nouveau son propre état."""
    newest = t("2026-12-03T09:00")
    api, store, args = end_to_end(tmp_path, monkeypatch, newest)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T09:21")) == 0
    good_fin = json.loads(store[(sat.WORKER_FIN, sat.ETAT)])
    store[(sat.WORKER_FIN, sat.ETAT)] = store[(sat.WORKER_PRINCIPAL, sat.ETAT)]  # l'état en ligne de 10 h
    main_files = json.loads(store[(sat.WORKER_PRINCIPAL, sat.ETAT)])["fichiers"]

    def reader(url):
        return store.get((url.split("//")[1].split(".")[0], url.split(".exemple.workers.dev/")[1]))

    passage = sat.Passage(str(tmp_path / "p"), "exemple.workers.dev", read=reader)
    assert passage.repaired == {**{w: 0 for w in sat.ordre_envoi()}, sat.WORKER_FIN: len(main_files)}
    assert passage.state[sat.WORKER_FIN]["fichiers"] == {} and passage.state[sat.WORKER_PRINCIPAL]["fichiers"] == main_files
    assert passage.dirty()
    # Le passage suivant, sans image nouvelle : avertissement, envoi de l'état réparé, le fin sert un état à lui.
    capsys.readouterr()
    api.calls.clear()
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T09:41")) == 0
    out = capsys.readouterr().out
    assert f"::warning::{sat.WORKER_FIN} : {len(main_files)} chemins d'un autre Worker retirés de son état" in out
    assert [c[1].split("/")[-1] for c in api.calls if c[0] == "PUT"] == list(sat.ordre_envoi())
    repaired = json.loads(store[(sat.WORKER_FIN, sat.ETAT)])
    assert set(repaired) == {"version", "fichiers"} and all(sat.owner(p) == sat.WORKER_FIN for p in repaired["fichiers"])
    assert good_fin["fichiers"] and repaired["fichiers"] == {}  # ses tuiles d'avant ne sont plus suivies : elles repartent
    # Le passage d'après ne répare plus rien.
    again = sat.Passage(str(tmp_path / "q"), "exemple.workers.dev", read=reader)
    assert again.repaired == {w: 0 for w in sat.ordre_envoi()} and not again.dirty()


# --- Rattrapage de la pluie (H40B paru après le passage) -----------------------------------------------------------------------

def no_rain_compute(*args, **kwargs):
    levels, _, knots, durations = fake_compute(*args, **kwargs)
    return levels, False, knots, durations  # image partie sans pluie


def rain_everywhere(value):
    return lambda rain, fine: {lid: np.full(calc.level_grid(lid).shape, value, np.float32) for lid in range(6)}


def test_rattrapage_de_la_pluie_tuiles_r_et_manifeste(tmp_path, monkeypatch):
    """Une image partie sans pluie, H40B paru depuis : chaque tuile s/ est relue chez son Worker et repart sous r/ avec le
    même rouge et le même vert, le bleu rempli ; le manifeste liste l'heure dans rain_fill (pas dans rain_times : une app
    qui ne connaît pas r/ lit les tuiles s/, au bleu à 0, et doit garder "pluie inconnue")."""
    from PIL import Image
    api, store, args = end_to_end(tmp_path, monkeypatch, t("2026-12-03T09:40"))
    monkeypatch.setattr(sat, "compute_image", no_rain_compute)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T10:01")) == 0
    app = json.loads(store[(sat.WORKER_PRINCIPAL, sat.MANIFESTE)])
    assert app["rain_times"] == [] and app["rain_fill"] == {"path": sat.TUILES_PLUIE, "times": []}

    def reader(url):
        return store.get((url.split("//")[1].split(".")[0], url.split(".exemple.workers.dev/")[1]))

    passage = sat.Passage(str(tmp_path / "p"), "exemple.workers.dev", read=reader)
    logs, asked = [], []
    rain = lambda m: asked.append(m) or "pluie"  # noqa: E731
    # Plus de 3 heures après l'image : rien.
    assert sat.fill_rain(passage, rain, t("2026-12-03T12:41"), logs.append, rain_levels=rain_everywhere(4.0)) == 0 and asked == []
    # Les deux images parties sans pluie (9 h 40, et 9 h 20 rattrapée par le premier passage), la plus récente d'abord.
    assert sat.fill_rain(passage, rain, t("2026-12-03T10:21"), logs.append, rain_levels=rain_everywhere(4.0)) == 2
    assert asked == [t("2026-12-03T09:40"), t("2026-12-03T09:20")]
    assert "Pluie de 2026-12-03T09:40Z rattrapée : 411 tuiles r/" in logs[-2]
    assert sat.fill_rain(passage, rain, t("2026-12-03T10:21"), logs.append, rain_levels=rain_everywhere(4.0)) == 0  # déjà faite
    sat.send(passage, t("2026-12-03T09:40"), None, FakeApi(), log=lambda *_: None)
    app = passage.manifest
    assert app["rain_fill"]["times"] == ["2026-12-03T09:20Z", "2026-12-03T09:40Z"] and app["rain_times"] == []
    files, _ = passage.bundle(t("2026-12-03T09:40"), None)
    for worker in sat.WORKERS_IMAGE:
        s_tiles = sorted(p for p in files[worker] if p.startswith("/s/"))
        r_tiles = sorted(p for p in files[worker] if p.startswith("/r/"))
        assert [p[3:] for p in r_tiles] == [p[3:] for p in s_tiles] and r_tiles
    path = "s/202612030940/1/" + "-".join(map(str, calc.tiles_of(1)[0])) + ".png"
    before = np.array(Image.open(io.BytesIO(store[(sat.WORKER_PRINCIPAL, path)])))
    filled_path = "/r" + path[1:]
    filled = np.array(Image.open(io.BytesIO(passage.content(sat.WORKER_PRINCIPAL)(filled_path))))
    assert (filled[..., :2] == before[..., :2]).all() and (before[..., 2] == 0).all()
    assert (filled[..., 2] == sat.blue_of(np.array(4.0))).all()  # 4 mm/h : octet 66


def test_rattrapage_de_la_pluie_pas_encore_parue_et_gardes():
    """H40B toujours absent : l'image attend le passage suivant. Les tuiles r/ ne restent que 6 heures (puis l'heure ronde
    garde ses tuiles s/, pluie inconnue). Une heure n'est dans rain_fill que si ses tuiles r/ sont complètes à chaque niveau
    où elle est listée."""
    newest = t("2026-12-03T12:00")
    state = full_state([newest], levels=(0, 1, 2)) | {p.replace("/s/", "/r/"): v for p, v in full_state([newest], levels=(0, 1, 2)).items()}
    old = t("2026-12-03T05:00")
    state |= full_state([old], levels=(0, 1)) | {p.replace("/s/", "/r/"): v for p, v in full_state([old], levels=(0, 1)).items()}
    pruned = sat.prune(state, newest)
    assert any(p.startswith("/s/202612030500/") for p in pruned) and not any(p.startswith("/r/202612030500/") for p in pruned)
    bases = {w: w for w in sat.ordre_envoi()}
    app = sat.manifest({sat.WORKER_PRINCIPAL: pruned, sat.WORKER_FIN: {}}, set(), newest, newest, bases)
    assert app["rain_fill"]["times"] == ["2026-12-03T12:00Z"]
    partial = dict(pruned)
    del partial[sat.tile_path(newest, 2, *calc.tiles_of(2)[0], template=sat.TUILES_PLUIE)]
    app = sat.manifest({sat.WORKER_PRINCIPAL: partial, sat.WORKER_FIN: {}}, set(), newest, newest, bases)
    assert app["rain_fill"]["times"] == []
    assert sat.owner("/r/202612031200/3/1-2.png") == sat.WORKER_FIN and sat.owner("/r/202612031200/0/1-2.png") == sat.WORKER_PRINCIPAL
    for worker in sat.WORKERS_IMAGE:  # r/ servi immuable, comme s/
        assert "/r/*\n" + sat.IMMUABLE in sat.EN_TETES[worker]


def test_rattrapage_de_la_pluie_dans_un_passage_sans_image(tmp_path, monkeypatch):
    """Passage sans image nouvelle (EUMETView en retard) : la pluie de l'image précédente est rattrapée et envoyée."""
    api, store, args = end_to_end(tmp_path, monkeypatch, t("2026-12-03T09:40"))
    monkeypatch.setattr(sat, "compute_image", no_rain_compute)
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T10:01")) == 0

    class Conn:
        refus, connexions, renouvele = None, 1, False

    monkeypatch.setattr(sat.eumetsat.Connexion, "from_env", classmethod(lambda cls, env=None, jeton=None: Conn()))
    monkeypatch.setattr(sat.eumetsat, "read_rain", lambda moment, conn, log, **kw: "pluie")
    monkeypatch.setattr(sat, "rain_levels_of", rain_everywhere(1.0))
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)
    logs = []
    api.calls.clear()
    assert sat.run_pass(args, log=logs.append, clock=lambda: t("2026-12-03T10:21")) == 0
    assert any("Pluie de 2026-12-03T09:40Z rattrapée" in line for line in logs)
    assert [c[1].split("/")[-1] for c in api.calls if c[0] == "PUT"] == list(sat.ordre_envoi())
    app = json.loads(store[(sat.WORKER_PRINCIPAL, sat.MANIFESTE)])
    assert app["rain_fill"]["times"] == ["2026-12-03T09:20Z", "2026-12-03T09:40Z"]
    assert (sat.WORKER_FIN, "r/202612030940/3/" + "-".join(map(str, calc.tiles_of(3)[0])) + ".png") in store


# --- B' : éclairs (LI AFA) et masque de nuages (CLM), choix du 3 décembre 2026 -------------------------------------------------

import satellite_eclairs as ecl  # noqa: E402

REAL_SEARCH = ecl.search


@pytest.fixture(autouse=True)
def pas_de_reseau_au_data_store(monkeypatch):
    """Aucun essai ne cherche au vrai Data Store : la recherche publique est coupée, un essai qui la veut la remplace."""
    def refuse(*args, **kwargs):
        raise AssertionError("recherche au vrai Data Store pendant un essai")
    monkeypatch.setattr(ecl, "search", refuse)


def afa_file(pixels):
    """Un faux fichier BODY de LI AFA (structure lue dans satpy) : [pixels] = [(ligne depuis le nord, colonne, flashs)],
    rangés en x et y bruts (origine au sud-ouest, à partir de 1) ; un pixel peut revenir (plusieurs accumulations)."""
    import h5py
    rows = np.array([p[0] for p in pixels], dtype=np.int64)
    cols = np.array([p[1] for p in pixels], dtype=np.int64)
    counts = np.array([p[2] for p in pixels], dtype=np.uint16)
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        f["x"] = (cols + 1).astype(np.uint16)
        f["y"] = (ecl.FCI_N - rows).astype(np.uint16)
        f["x"].attrs["scale_factor"], f["x"].attrs["add_offset"] = 5.58871526031607e-05, -0.155617776423501
        f["accumulated_flash_area"] = counts
        f.attrs["title"] = np.bytes_("Accumulated Flash Area")
    return buffer.getvalue()


def pixel_of(lat, lon):
    import satellite_pluie as pluie
    x, y = pluie.geos_forward(np.array([lat]), np.array([lon]), ecl.GEOS_H, ecl.GEOS_A, ecl.GEOS_B)
    centre = (ecl.FCI_N - 1) / 2
    return int(round(centre - y[0, 0] / ecl.GEOS_H / ecl.FCI_PAS)), int(round(centre + x[0, 0] / ecl.GEOS_H / ecl.FCI_PAS))


def test_geometrie_de_la_grille_de_fci():
    import satellite_pluie as pluie
    lats, lons = np.array([0.0, 36.8, -45.0, 60.0]), np.array([0.0, 10.2, -30.0, 45.0])
    x, y = pluie.geos_forward(lats, lons, ecl.GEOS_H, ecl.GEOS_A, ecl.GEOS_B)
    back_lat, back_lon = ecl.geos_inverse(x, y)
    assert np.nanmax(np.abs(back_lat - lats[:, None])) < 1e-9 and np.nanmax(np.abs(back_lon - lons[None, :])) < 1e-9
    lat, lon = ecl.fci_lonlat(np.array([2783.5, 0]), np.array([2783.5, 0]))
    assert lat[0] == pytest.approx(0) and lon[0] == pytest.approx(0) and np.isnan(lat[1])  # coin : hors du disque
    row, col = pixel_of(36.8, 10.2)
    lat, lon = ecl.fci_lonlat(np.array([row]), np.array([col]))
    assert lat[0] == pytest.approx(36.8, abs=0.03) and lon[0] == pytest.approx(10.2, abs=0.03)


def test_eclairs_decodes_sommes_sur_20_minutes_et_reportes():
    import h5py
    tunis, nadir = pixel_of(36.8, 10.2), pixel_of(0.0, 0.0)
    first = ecl.decode_afa(afa_file([(*tunis, 3), (*tunis, 2), (*nadir, 1)]))  # Tunis compté deux fois : 5
    second = ecl.decode_afa(afa_file([(*tunis, 4)]))
    assert first[tunis[0] * ecl.FCI_N + tunis[1]] == 5
    total = ecl.add_counts(first, second)
    assert total[tunis[0] * ecl.FCI_N + tunis[1]] == 9
    levels = ecl.lightning_levels(total)
    assert set(levels) == {0, 1}
    for level in (1, 0):
        grid = calc.level_grid(level)
        r, c = int(round((grid.lat_n - 36.8) / grid.step)), int(round((10.2 - grid.lon_o) / grid.step))
        assert levels[level][r - 1:r + 2, c - 1:c + 2].max() == 9
        assert levels[level].sum() == pytest.approx(10.0)  # 9 à Tunis, 1 au nadir, rien ailleurs
    assert ecl.red_of(np.array([0.0, 2.0, 200.0, 500.0])).tolist() == [0, 26, 255, 255]
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        f["x"] = np.array([1], np.uint16)
    with pytest.raises(ecl.ProduitIllisible, match="accumulated_flash_area"):
        ecl.decode_afa(buffer.getvalue())


class Ouvreur:
    """La recherche publique du Data Store, enregistrée : une fenêtre -> un produit et ses fichiers."""

    def __init__(self, products, collection=None):
        self.products, self.urls, self.collection = products, [], collection or ecl.ECLAIRS

    def __call__(self, url, timeout=60):
        self.urls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        start, end = query["dtstart"][0], query["dtend"][0]
        features = []
        if query["pi"][0] != self.collection:
            return Reponse(json.dumps({"features": []}).encode())
        for (s, e), (identifier, entries) in self.products.items():
            if s <= end and e >= start:  # comme la vraie recherche : les fenêtres qui touchent
                features.append({"id": identifier, "properties": {"identifier": identifier, "date": f"{s}/{e}",
                                 "links": {"sip-entries": [{"title": n} for n in entries]}}})
        return Reponse(json.dumps({"features": features}).encode())


class FichiersDataStore:
    refus, connexions, renouvele = None, 1, False

    def __init__(self, files):
        self.files, self.asked = files, []

    def download(self, collection, product, entry=None):
        self.asked.append((collection, product, entry))
        return self.files.get(entry)


def test_eclairs_trouves_par_la_recherche_et_lus_sur_deux_fenetres(monkeypatch):
    monkeypatch.setattr(ecl, "search", REAL_SEARCH)
    tunis = pixel_of(36.8, 10.2)
    windows = (("2026-12-03T09:30:00Z", "2026-12-03T09:40:00Z"), ("2026-12-03T09:40:00Z", "2026-12-03T09:50:00Z"),
               ("2026-12-03T09:50:00Z", "2026-12-03T10:00:00Z"))
    names, products = {}, {}
    for start, end in windows:
        tag = start[11:16].replace(":", "")
        body, trail = f"LI-2-AFA--FD--CHK-BODY--{tag}.nc", f"LI-2-AFA--FD--CHK-TRAIL--{tag}.nc"
        products[(start, end)] = (f"produit-{tag}", [body, trail, "manifest.xml", f"QCK-IMAGE-{tag}.jpg"])
        names[tag] = body
    opener = Ouvreur(products)
    store = FichiersDataStore({names["0930"]: afa_file([(*tunis, 3)]), names["0940"]: afa_file([(*tunis, 4)])})
    levels = ecl.read_lightning(t("2026-12-03T09:40"), store, log=lambda *_: None, opener=opener)
    assert levels is not None and levels[1].max() == 7  # 09:30-09:40 et 09:40-09:50
    assert [a[1:] for a in store.asked] == [("produit-0930", names["0930"]), ("produit-0940", names["0940"])]
    assert all(a[0] == ecl.ECLAIRS for a in store.asked)
    # La seconde fenêtre pas encore au Data Store (fichier absent) : rien, l'image attend.
    logs = []
    assert ecl.read_lightning(t("2026-12-03T09:50"), store, log=logs.append, opener=opener) is None
    assert "pas encore au Data Store" in logs[-1]
    assert ecl.read_lightning(t("2026-12-03T09:40"), None) is None


CLM_SENS = {"pas_de_donnee": 0, "clear_sky": 1, "cloudy": 2, "clear_snow_ice": 3, "dust": 4}  # inventés : les vrais
# sens viendront du type énuméré du vrai fichier (journal du passage diagnostic)


def clm_file(codes, meanings=None, enum=True, axes="fichier"):
    """Un faux CLM à la structure du vrai (passage diagnostic du 3 décembre 2026) : cloud_state int8 à type énuméré (comme
    l'attend satpy, import_enum_information), remplissage -127, x et y int16 en radians avec scale_factor négatif et
    add_offset positif (colonne 0 à l'ouest une fois x pris en -x, ligne 0 au nord). [codes] : valeurs du fichier, colonne 0
    à l'ouest, ligne 0 au nord. [enum] faux : flag_values et flag_meanings à la place."""
    import h5py
    n = codes.shape[0]
    meanings = meanings or CLM_SENS
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        if enum:
            var = f.create_dataset("cloud_state", data=codes.astype(np.int8), dtype=h5py.enum_dtype(meanings, basetype="i1"))
        else:
            var = f.create_dataset("cloud_state", data=codes.astype(np.int8))
            var.attrs["flag_values"] = np.array(sorted(meanings.values()), np.int8)
            var.attrs["flag_meanings"] = np.bytes_(" ".join(k for k, _ in sorted(meanings.items(), key=lambda kv: kv[1])))
        var.attrs["long_name"] = np.bytes_("Cloud Mask")
        var.attrs["_FillValue"] = np.int8(-127)
        if axes == "fichier":
            scale = -2 * ecl.FCI_BORD / (n - 1)
            for name in ("x", "y"):
                axis = f.create_dataset(name, data=np.arange(n, dtype=np.int16))
                axis.attrs["scale_factor"], axis.attrs["add_offset"] = scale, ecl.FCI_BORD
    return buffer.getvalue()


def test_masque_de_nuages_lu_par_son_type_enumere_et_applique():
    """CLM à la structure du vrai fichier : les sens viennent du type énuméré (sinon de flag_values et flag_meanings), une
    valeur sans sens (-127) est inconnue, x pris en -x (colonne 0 à l'ouest) et y tel quel (ligne 0 au nord)."""
    n = 201
    codes = np.full((n, n), 2, np.int8)  # cloudy partout
    codes[:, :100] = 1  # clear_sky à l'ouest
    codes[:20, :] = 3  # clear_snow_ice au nord
    codes[100, 150] = -127  # remplissage
    codes[150, 150] = 4  # poussière : inconnu, l'opacité est gardée
    for enum in (True, False):
        mask = ecl.decode_clm(clm_file(codes, enum=enum))
        assert mask.sens == {0: "pas_de_donnee", 1: "clear_sky", 2: "cloudy", 3: "clear_snow_ice", 4: "dust"}
        got = ecl.mask_on(mask, np.array([70.0, 0.0]), np.array([0.0, -20.0, 20.0]))
        assert got[1, 1] == ecl.CLAIR and got[1, 2] == ecl.NUAGE and got[0, 0] == ecl.CLAIR, enum  # neige au sol : fermé
        assert mask.codes[100, 150] == ecl.INCONNU and mask.codes[150, 150] == ecl.INCONNU
    assert ecl.mask_on(mask, np.array([0.0]), np.array([100.0]))[0, 0] == ecl.INCONNU  # hors du disque
    assert [ecl.class_of(m) for m in ("clear_sky", "cloud_free", "Cloudy", "cloud over snow", "clear_snow_ice", "snow",
                                       "space", "no_data", "dust", "Not processed")] == [
        ecl.CLAIR, ecl.CLAIR, ecl.NUAGE, ecl.NUAGE, ecl.CLAIR, ecl.NEIGE, ecl.INCONNU, ecl.INCONNU, ecl.INCONNU, ecl.INCONNU]
    opacity = np.array([[0.8, 0.8, np.nan]], np.float32)
    closed = ecl.apply_mask(opacity, np.array([[ecl.CLAIR, ecl.NUAGE, ecl.CLAIR]], np.uint8))
    assert closed[0, 0] == 0 and closed[0, 1] == pytest.approx(0.8) and np.isnan(closed[0, 2])
    # Orientation contrôlée sur l'image : l'accord du masque avec l'opacité est le meilleur tel quel.
    lats, lons = np.arange(60.0, -60.0, -0.5), np.arange(-60.0, 60.0, 0.5)
    lat_g, lon_g = np.meshgrid(lats, lons, indexing="ij")
    op = np.where((lon_g > 0) & (lat_g < 60), 0.9, 0.0).astype(np.float32)  # nuages à l'est, comme le masque
    agreement = ecl.orientation_agreement(mask, op, lats, lons, step=1)
    assert max(agreement, key=agreement.get) == "tel quel" and agreement["tel quel"] > 0.95
    assert agreement["est-ouest retourné"] < 0.2
    # Sans axes dans le fichier : la grille de 2 km de FCI, à la taille du vrai.
    full = ecl.decode_clm(clm_file(np.zeros((ecl.FCI_N, ecl.FCI_N), np.int8), axes=None))
    assert full.nx[0] == pytest.approx(-ecl.FCI_BORD * ecl.GEOS_H)
    # Sans aucun sens, ou sans clair ni nuage reconnus : illisible, rien n'est supposé.
    import h5py
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as f:
        f["cloud_state"] = codes
    with pytest.raises(ecl.ProduitIllisible, match="ni type énuméré"):
        ecl.decode_clm(buffer.getvalue())
    with pytest.raises(ecl.ProduitIllisible, match="classes non reconnues"):
        ecl.decode_clm(clm_file(codes, meanings={"a": 0, "b": 1, "c": 2, "d": 3, "e": 4}))


def test_passage_avec_eclairs_et_masque(tmp_path, monkeypatch):
    """Une image avec ses éclairs (tuiles e/ au Worker des éclairs, niveaux 0 et 1, manifeste "lightning") et son masque
    (heure dans cloud_mask_times) ; une image dont les fichiers de LI AFA sont en retard est complétée au passage suivant ;
    les tuiles e/ ne restent que 6 heures."""
    monkeypatch.setattr(sat, "B_PRIME", True)  # allumé pour cet essai (éteint par défaut)
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    passage = make_passage(tmp_path / "a", {})
    moment = t("2026-12-03T09:40")
    seen_masks = []
    levels = {0: np.zeros(calc.level_grid(0).shape, np.float32), 1: np.zeros(calc.level_grid(1).shape, np.float32)}
    levels[1][100, 100] = 12.0
    assert sat.process(passage, moment, "index", log=lambda *_: None, compute=fake_compute,
                       mask_reader=lambda m: seen_masks.append(m) or "masque", lightning_reader=lambda m: levels)
    assert seen_masks == [moment]
    sat.send(passage, moment, moment, FakeApi(), log=lambda *_: None)
    app = passage.manifest
    assert app["lightning"]["times"] == ["2026-12-03T09:40Z"] and app["lightning"]["levels"] == [0, 1]
    assert app["lightning"]["base"] == passage.base[sat.WORKER_ECLAIRS]
    assert app["lightning"]["flashes"] == {"channel": "red", "kind": "sqrt", "max": 200.0, "unit": "éclairs en 20 min"}
    assert app["cloud_mask_times"] == ["2026-12-03T09:40Z"]
    e_tiles = list(passage.state[sat.WORKER_ECLAIRS]["fichiers"])
    assert len(e_tiles) == 12 + 100 and all(p.startswith("/e/202612030940/") for p in e_tiles)
    assert all(sat.owner(p) == sat.WORKER_ECLAIRS for p in e_tiles)
    assert not any(p.startswith("/e/") for w in sat.WORKERS_IMAGE for p in passage.state[w]["fichiers"])
    # Une image sans éclairs (fichiers en retard), complétée au passage suivant.
    later = moment + sat.PAS
    assert sat.process(passage, later, "index", log=lambda *_: None, compute=fake_compute, lightning_reader=lambda m: None)
    sat.send(passage, later, later, FakeApi(), log=lambda *_: None)
    assert passage.manifest["lightning"]["times"] == ["2026-12-03T09:40Z"]
    logs = []
    assert sat.fill_lightning(passage, lambda m: levels, later + dt.timedelta(minutes=21), logs.append) == 1
    sat.send(passage, later, later, FakeApi(), log=lambda *_: None)
    assert passage.manifest["lightning"]["times"] == ["2026-12-03T09:40Z", "2026-12-03T10:00Z"]
    assert "Éclairs de 2026-12-03T10:00Z rattrapés" in logs[-1]
    # Six heures plus tard, les tuiles e/ sortent de l'état.
    gone = sat.prune(passage.state[sat.WORKER_ECLAIRS]["fichiers"], later + dt.timedelta(hours=6))
    assert not any(p.startswith("/e/") for p in gone)
    assert sat.EN_TETES[sat.WORKER_ECLAIRS].startswith("/e/*\n" + sat.IMMUABLE)


def test_diagnostic_de_b_prime(monkeypatch):
    """L'entrée diagnostic décrit aussi le dernier fichier de LI AFA et le dernier masque parus (structure, puis ce qu'en
    tire le décodage), sans rien du Data Store."""
    monkeypatch.setattr(ecl, "search", REAL_SEARCH)
    tunis = pixel_of(36.8, 10.2)
    products = {("2026-12-03T09:50:00Z", "2026-12-03T10:00:00Z"): ("p-afa", ["LI-2-AFA--FD--CHK-BODY--x.nc"])}
    store = FichiersDataStore({"LI-2-AFA--FD--CHK-BODY--x.nc": afa_file([(*tunis, 3)])})
    logs = []
    ecl.diagnose(store, t("2026-12-03T10:05"), logs.append, opener=Ouvreur(products), tries=2)
    text = "\n".join(logs)
    assert "diagnostic LI AFA : fenêtre de 2026-12-03 09:50 UTC" in text
    assert "variable accumulated_flash_area : uint16 (1,)" in text
    assert "diagnostic LI AFA : 1 pixels touchés, 3 flashs-pixels en tout" in text
    assert "diagnostic CLM : aucun fichier sur les 2 dernières fenêtres" in text


def test_pluie_rattrapee_quand_eumetview_a_une_heure_de_retard(tmp_path, monkeypatch):
    """Le 3 décembre 2026 : EUMETView 70 min en retard, H40B 80 min. Le passage publie 10 h 40 à 11 h 50 (sans pluie), puis
    rattrape la pluie de ses images de moins de 3 h dans le temps qui lui reste (avant : budget compté jusqu'à la parution
    de l'image suivante, déjà passée, donc négatif : "plus le temps"). Plus de temps au passage : rien, l'image attend."""
    newest = t("2026-12-03T10:40")
    api, store, args = end_to_end(tmp_path, monkeypatch, newest)
    monkeypatch.setattr(sat, "compute_image", no_rain_compute)

    class Conn:
        refus, connexions, renouvele = None, 1, False

    monkeypatch.setattr(sat.eumetsat.Connexion, "from_env", classmethod(lambda cls, env=None, jeton=None: Conn()))
    monkeypatch.setattr(sat.eumetsat, "read_rain", lambda moment, conn, log, **kw: "pluie" if moment <= newest else None)
    monkeypatch.setattr(sat, "rain_levels_of", rain_everywhere(1.0))
    logs = []
    assert sat.run_pass(args, log=logs.append, clock=lambda: t("2026-12-03T11:50")) == 0
    assert any("Pluie de 2026-12-03T10:40Z rattrapée" in line for line in logs), logs
    assert not any("plus le temps" in line for line in logs)
    app = json.loads(store[(sat.WORKER_PRINCIPAL, sat.MANIFESTE)])
    assert "2026-12-03T10:40Z" in app["rain_fill"]["times"]
    # Un passage qui a déjà travaillé 15 minutes : pas de rattrapage, dit au journal.
    later = t("2026-12-03T11:00")
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: later)
    times = iter([t("2026-12-03T12:10")] + [t("2026-12-03T12:26")] * 50)
    logs.clear()
    assert sat.run_pass(args, log=logs.append, clock=lambda: next(times)) == 0
    assert any("Pluie de 2026-12-03T11:00Z pas rattrapée : plus le temps dans ce passage" in line for line in logs), logs
    assert sat.RATTRAPAGE_PLUIE == dt.timedelta(hours=3) and sat.DUREE_PASSAGE == dt.timedelta(minutes=15)


def test_b_prime_eteint_par_defaut_rien_ne_change(tmp_path, monkeypatch):
    """Sans SATELLITE_B_PRIME=1 : deux Workers comme avant, ni masque ni éclairs lus (même avec une connexion), ni champ
    lightning ou cloud_mask_times au manifeste. Allumé : le Worker des éclairs entre entre le fin et le principal."""
    assert sat.B_PRIME is (os.environ.get("SATELLITE_B_PRIME", "0").strip() == "1")
    monkeypatch.setattr(sat, "B_PRIME", False)
    assert sat.ordre_envoi() == (sat.WORKER_FIN, sat.WORKER_PRINCIPAL)
    assert sat.b_readers(object(), print) == (None, None)
    first, moment = published(tmp_path / "eteint", monkeypatch)
    assert "lightning" not in first.manifest and "cloud_mask_times" not in first.manifest
    assert set(first.state) == {sat.WORKER_FIN, sat.WORKER_PRINCIPAL}
    assert sat.fill_lightning(first, lambda m: {0: None}, moment, print) == 0
    monkeypatch.setattr(sat, "B_PRIME", True)
    assert sat.ordre_envoi() == (sat.WORKER_FIN, sat.WORKER_ECLAIRS, sat.WORKER_PRINCIPAL)
    assert all(r is not None for r in sat.b_readers(object(), print))
    lit, _ = published(tmp_path / "allume", monkeypatch)
    assert lit.manifest["lightning"]["times"] == [] and lit.manifest["cloud_mask_times"] == []


def test_controle_du_masque_avec_et_sans_sans_rien_changer(tmp_path):
    """Passage diagnostic, B' éteint : le masque est appliqué à côté pour le contrôle (part des points dont l'opacité baisse,
    baisse moyenne, planches Méditerranée et zone fine) ; l'image publiée garde son opacité sans masque."""
    check = {"appliquer": False}
    grid = calc.Grille("g3", 25.0, 50.0, -10.0, 40.0, 0.25)
    op = np.full(grid.shape, 0.6, np.float32)
    op[0, 0] = np.nan
    codes = np.full(grid.shape, ecl.NUAGE, np.uint8)
    codes[:, : grid.nlon // 4] = ecl.CLAIR  # un quart de la grille dit "clair"
    masked = ecl.apply_mask(op, codes)
    sat.record_mask_check(check, "g3", grid, op, masked)
    z = check["zones"]["Europe"]
    assert z["points"] == op.size - 1 and z["baisse"] == pytest.approx((codes == ecl.CLAIR).sum() / (op.size - 1), abs=1e-3)
    assert z["baisse_moyenne"] == pytest.approx(0.6) and z["opacite_moyenne"] == pytest.approx(0.6)
    sat.record_mask_check(check, "g4", calc.Grille("g4", 30.0, 31.0, 3.0, 4.0, 0.25), np.zeros((5, 5), np.float32),
                          np.zeros((5, 5), np.float32))
    assert check["zones"]["zone fine"]["baisse"] == 0 and set(check["planches"]) == {"mediterranee", "zone-fine"}
    logs = []
    sat.log_mask_check(check, logs.append)
    assert "contrôle du masque, Europe : opacité en baisse sur" in logs[0] and "baisse moyenne 0.600" in logs[0]
    paths = sat.write_mask_boards(check, str(tmp_path / "diag"), t("2026-12-03T12:40"), logs.append)
    assert sorted(os.path.basename(p) for p in paths) == ["masque-mediterranee-202612031240.png", "masque-zone-fine-202612031240.png"]
    from PIL import Image
    assert Image.open(paths[0]).size[0] > 30


def test_controle_dans_le_passage_n_ajoute_pas_cloud_mask_times(tmp_path, monkeypatch):
    """Le masque lu pour le contrôle (B' éteint) ne marque pas l'image : rien ne change au manifeste."""
    monkeypatch.setattr(sat, "B_PRIME", False)
    monkeypatch.setattr(sat, "air_field", lambda url, moment: (np.zeros((3, 3)), 90.0, -180.0, 180.0))
    monkeypatch.setattr(sat, "GRILLES", {"g3": calc.Grille("g3", 0, 0.02, 0, 0.02, 0.01)})
    passage = make_passage(tmp_path / "a", {})
    check = {"appliquer": False}
    assert sat.process(passage, t("2026-12-03T12:40"), "index", log=lambda *_: None, compute=fake_compute,
                       mask_reader=lambda m: "masque", mask_check=check)
    assert passage.mask_times == set()
    sat.send(passage, t("2026-12-03T12:40"), t("2026-12-03T12:40"), FakeApi(), log=lambda *_: None)
    assert "cloud_mask_times" not in passage.manifest and "lightning" not in passage.manifest


def test_controle_des_eclairs_tuile_decodee(tmp_path):
    levels = {lv: np.zeros(calc.level_grid(lv).shape, np.float32) for lv in (0, 1)}
    grid = calc.level_grid(1)
    r, c = int(round((grid.lat_n - 36.8) / grid.step)), int(round((10.2 - grid.lon_o) / grid.step))
    levels[1][r - 2:r + 3, c - 2:c + 3] = 30.0
    logs = []
    path = sat.write_lightning_tile(levels, str(tmp_path / "diag"), t("2026-12-03T12:40"), logs.append)
    assert os.path.basename(path) == "eclairs-202612031240.png" and "25 points" in logs[-1]
    ys, xs = calc.tile_slice(1, *[int(v) for v in logs[-1].split("tuile 1/")[1].split(",")[0].split("-")])
    assert levels[1][ys, xs].max() == 30.0  # la tuile qui a le plus d'éclairs


def test_diagnostic_decrit_le_type_enumere_et_prend_la_derniere_fenetre(monkeypatch):
    """Le diagnostic écrit les sens du type énuméré de CLM et ce que la recette en fait ; les éclairs du contrôle prennent
    les deux dernières fenêtres parues (le 3 décembre 2026, LI AFA paraissait une heure après sa fenêtre)."""
    monkeypatch.setattr(ecl, "search", REAL_SEARCH)
    n = 201
    codes = np.full((n, n), 2, np.int8)
    products = {("2026-12-03T12:50:00Z", "2026-12-03T13:00:00Z"): ("p-clm", ["FCI-2-CLM--FD.nc"])}
    store = FichiersDataStore({"FCI-2-CLM--FD.nc": clm_file(codes)})
    logs = []
    ecl.diagnose(store, t("2026-12-03T13:09"), logs.append, opener=Ouvreur(products, collection=ecl.MASQUE), tries=2)
    text = "\n".join(logs)
    assert "type énuméré : 0=pas_de_donnee, 1=clear_sky, 2=cloudy, 3=clear_snow_ice, 4=dust" in text
    assert "sens lus : 0=pas_de_donnee (0), 1=clear_sky (1), 2=cloudy (2), 3=clear_snow_ice (1), 4=dust (0)" in text
    windows = {("2026-12-03T12:00:00Z", "2026-12-03T12:10:00Z"): ("p", ["LI-2-AFA--FD--CHK-BODY--x.nc"])}
    assert ecl.latest_window(ecl.ECLAIRS, t("2026-12-03T13:09"), opener=Ouvreur(windows)) == t("2026-12-03T12:00")
    assert ecl.latest_window(ecl.ECLAIRS, t("2026-12-03T13:09"), opener=Ouvreur({}), tries=3) is None


def test_orientation_des_eclairs_sur_les_sommets_froids():
    """Les éclairs du bon côté tombent sous les sommets froids de l'infrarouge (moins de -30 °C) ; retournés, à côté."""
    storm_lat, storm_lon = -7.0, 22.0  # un orage sur l'Afrique centrale
    row, col = pixel_of(storm_lat, storm_lon)
    counts = {(row + dr) * ecl.FCI_N + (col + dc): 3.0 for dr in range(-3, 4) for dc in range(-3, 4)}
    grid = calc.level_grid(1)
    lat_g, lon_g = np.meshgrid(grid.lats(), grid.lons(), indexing="ij")
    temperature = np.where((np.abs(lat_g - storm_lat) < 1.5) & (np.abs(lon_g - storm_lon) < 1.5), -55.0, 15.0)
    agreement = ecl.lightning_orientation(counts, temperature)
    assert agreement["tel quel"] == 1.0
    assert agreement["nord-sud retourné"] == 0.0 and agreement["est-ouest retourné"] == 0.0
    assert ecl.flip_counts({5 * ecl.FCI_N + 7: 1.0}, east_west=True) == {5 * ecl.FCI_N + ecl.FCI_N - 1 - 7: 1.0}


def test_controle_sur_une_image_rattrapee_sans_image_nouvelle(tmp_path, monkeypatch):
    """Passage diagnostic sans image nouvelle : la plus récente des images manquées est rattrapée, composée avec le contrôle
    (masque de son heure, éclairs de son heure), écrit au journal ; B' reste éteint (rien de publié de lui)."""
    monkeypatch.setattr(sat, "B_PRIME", False)
    api, store, args = end_to_end(tmp_path, monkeypatch, t("2026-12-03T12:20"))
    assert sat.run_pass(args, log=lambda *_: None, clock=lambda: t("2026-12-03T12:41")) == 0
    seen = []

    def checking_compute(moment, t2m, read_knot, rain=None, visible=True, log=print, mask=None, mask_check=None):
        seen.append((moment, callable(mask), mask_check is not None))
        if mask_check is not None:
            mask_check["zones"] = {"disque": {"points": 10, "baisse": 0.25, "baisse_moyenne": 0.4, "opacite_moyenne": 0.5}}
            mask_check["orientation_eclairs"] = {"tel quel": 0.8, "est-ouest retourné": 0.1, "nord-sud retourné": 0.1,
                                                 "les deux retournés": 0.05}
        return fake_compute(moment, t2m, read_knot, rain=rain, visible=visible, log=log)

    monkeypatch.setattr(sat, "compute_image", checking_compute)
    monkeypatch.setattr(sat.eumetsat.Connexion, "from_env", classmethod(lambda cls, env=None, jeton=None: DiagConnexion(t("2026-12-01T00:00"))))
    monkeypatch.setattr(sat.eumetsat, "read_rain", lambda moment, conn, log, **kw: None)
    monkeypatch.setattr(lecture, "wait_for", lambda moment, deadline, **kw: None)  # EUMETView sans image nouvelle
    args.diagnostic = True
    logs = []
    assert sat.run_pass(args, log=logs.append, clock=lambda: t("2026-12-03T13:00")) == 0
    text = "\n".join(logs)
    published = set(json.loads(store[(sat.WORKER_PRINCIPAL, sat.MANIFESTE)])["times"])
    caught = [m for m, mask, check in seen if check]
    assert caught and all(mask for _, mask, check in seen if check)
    assert sat.fmt(caught[0]) in published  # rattrapée et publiée
    assert f"contrôle de B' sur l'image de {sat.fmt(caught[0])}" in text
    assert "contrôle du masque, disque : opacité en baisse sur 25.0% de 10 points" in text
    assert "contrôle des éclairs, orientation (part des points d'éclairs sous -30 °C, niveau 1) : tel quel 80.0%" in text
    assert "cloud_mask_times" not in json.loads(store[(sat.WORKER_PRINCIPAL, sat.MANIFESTE)])
