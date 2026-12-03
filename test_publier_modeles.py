"""Essais sans réseau de la publication des modèles fins : publier_modeles.py (manifeste, Workers des familles, empreinte
commune, manifeste renvoyé après chaque famille, échecs), l'entrée fixe des modèles et l'altitude d'ICON dans publier.py,
le workflow modeles.yml, vent.yml, et la table des modèles du minuteur face au catalogue de l'atelier."""
import argparse
import datetime as dt
import json
import os
import re

import pytest

import modeles
import publier
import publier_modeles as pm

ROOT = os.path.dirname(os.path.abspath(__file__))
SUFFIX = "essai.workers.dev"
NOW = dt.datetime(2026, 12, 3, 10, tzinfo=dt.timezone.utc)
TIMES = ["2026-12-03T09:00Z", "2026-12-03T10:00Z", "2026-12-03T11:00Z"]
# Deux niveaux : le 0 dans le Worker de la famille, le 3 découpé en deux parts (comme le niveau 3 d'ECMWF), et pour le vent
# un niveau 4 servi à part ("fin", comme GFS).
LEVELS = [
    {"id": 0, "step": 1.0, "span": 180.0, "rows": 1, "cols": 2, "first_row": 0, "last_row": 0, "first_col": 0, "last_col": 1, "worker": ""},
    {"id": 3, "step": 1 / 12, "span": 15.0, "rows": 12, "cols": 24, "first_row": 3, "last_row": 6, "first_col": 3, "last_col": 4,
     "parts": [{"first_row": 3, "last_row": 4, "worker": "fin1"}, {"first_row": 5, "last_row": 6, "worker": "fin2"}]},
]
FINE = {"id": 4, "step": 0.125, "span": 22.5, "rows": 8, "cols": 16, "first_row": 1, "last_row": 3, "first_col": 8, "last_col": 9, "worker": "fin"}
FAMILIES = {"wind": "t", "air": "a", "sun": "r"}


def tile_names(levels):
    for level in levels:
        for row in range(level["first_row"], level["last_row"] + 1):
            for col in range(level["first_col"], level["last_col"] + 1):
                yield level["id"], row, col


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as out:
        out.write(data)


def make_site(root, key="ifs", times=TIMES, run="2026-12-03T00:00Z", stamp=b""):
    """Un site de modèle comme celui de prepare.py --seulement-modeles : manifeste, tuiles des familles, altitude."""
    site = str(root)
    layers = {}
    for layer, folder in FAMILIES.items():
        levels = LEVELS + ([FINE] if layer == "wind" else [])
        layers[layer] = {"path": f"{key}/{folder}/{{time}}/{{level}}/{{row}}-{{col}}.png", "times": list(times), "run": run,
                         "levels": [dict(level) for level in levels], "zone": None}
        for time_text in times:
            hour = dt.datetime.strptime(time_text, "%Y-%m-%dT%H:%MZ").strftime("%Y%m%d%H")
            for level, row, col in tile_names(levels):
                write(os.path.join(site, key, folder, hour, str(level), f"{row}-{col}.png"),
                      f"{key} {layer} {hour} {level} {row} {col} ".encode() + stamp)
    height = {"dataset": "ecmwf_ifs", "path": f"{key}/h/{{level}}/{{row}}-{{col}}.png", "levels": [dict(level) for level in LEVELS],
              "zone": None}
    for level, row, col in tile_names(LEVELS):
        write(os.path.join(site, key, "h", str(level), f"{row}-{col}.png"), f"altitude {level} {row} {col}".encode())
    manifest = {"version": 1, "kind": "model", "key": key, "name": "Essai", "dataset": "ecmwf_ifs", "run": run, "created": run,
                "source": "essai", "zone": None, "margin": 0.0, "levels": [0, 3], "layers": layers, "height": height}
    with open(os.path.join(site, key, pm.MANIFESTE), "w", encoding="utf-8") as out:
        json.dump(manifest, out)
    return site


@pytest.fixture
def suffix(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_SOUS_DOMAINE", SUFFIX)
    return SUFFIX


def options(tmp_path, sans_envoi=False):
    return argparse.Namespace(dossier=str(tmp_path / "envoi"), sans_envoi=sans_envoi)


class FakeCloudflare:
    """wrangler et les Workers en ligne : chaque envoi réussi fait servir au Worker son empreinte.json et, pour le Worker
    d'index, son manifeste ; [read] les lit comme le réseau (KeyError : 404)."""

    def __init__(self, failing=(), refused=(), served=None):
        self.sent, self.failing, self.refused = [], set(failing), set(refused)
        self.served = {} if served is None else served
        self.manifests = []  # chaque manifeste envoyé, dans l'ordre

    def __call__(self, folder):
        name = os.path.basename(folder)
        self.sent.append(name)
        if name in self.refused:
            raise publier.RefusAuthentification(name)
        if name in self.failing:
            return False
        public = os.path.join(folder, "public")
        for file in (publier.EMPREINTE, pm.MANIFESTE):
            path = os.path.join(public, file)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as source:
                    self.served[publier.base_url(name, SUFFIX) + file] = json.load(source)
                if file == pm.MANIFESTE:
                    self.manifests.append(self.served[publier.base_url(name, SUFFIX) + file])
        return True

    def read(self, url):
        return self.served[url]


def publish(site, tmp_path, cloud, live=None, key="ifs"):
    return pm.publish(site, key, options(tmp_path), deploy=cloud, live=live, read=cloud.read, now=NOW)


def files_in(folder):
    return sorted(os.path.relpath(os.path.join(d, f), folder).replace(os.sep, "/") for d, _, files in os.walk(folder) for f in files)


# --- Vérification -------------------------------------------------------------------------------------------------------


def test_a_prepared_model_can_be_published(tmp_path):
    site = make_site(tmp_path / "site")
    assert pm.check_model_site(site, "ifs") == []
    assert pm.main([site, "--modele", "ifs", "--verifier"]) == 0


def test_a_missing_tile_of_a_part_or_of_the_height_is_refused(tmp_path):
    site = make_site(tmp_path / "site")
    os.remove(os.path.join(site, "ifs", "a", "2026120311", "3", "5-3.png"))  # première tuile de la part fin2, dernière heure
    os.remove(os.path.join(site, "ifs", "h", "0", "0-0.png"))
    problems = pm.check_model_site(site, "ifs")
    assert len(problems) == 2
    assert "ifs air : tuile absente" in problems[0] and "5-3.png" in problems[0]
    assert problems[1].startswith("ifs altitude : tuile absente")
    assert pm.main([site, "--modele", "ifs", "--verifier"]) == 1


def test_a_missing_or_foreign_manifest_is_refused(tmp_path):
    site = make_site(tmp_path / "site")
    assert "illisible" in pm.check_model_site(site, "gfs")[0]
    path = os.path.join(site, "ifs", pm.MANIFESTE)
    manifest = json.load(open(path, encoding="utf-8"))
    manifest["key"] = "gfs"
    json.dump(manifest, open(path, "w", encoding="utf-8"))
    assert "pas le manifeste du modèle ifs" in pm.check_model_site(site, "ifs")[0]


# --- Rangement par Worker -------------------------------------------------------------------------------------------------


def test_each_family_is_split_over_its_workers_under_one_fingerprint(tmp_path, suffix):
    site = make_site(tmp_path / "site")
    assert pm.publish(site, "ifs", options(tmp_path, sans_envoi=True), now=NOW) == 0
    envoi = str(tmp_path / "envoi")
    workers = sorted(os.listdir(envoi))
    assert workers == ["mawsim-ifs-air", "mawsim-ifs-air-fin1", "mawsim-ifs-air-fin2", "mawsim-ifs-index",
                       "mawsim-ifs-soleil", "mawsim-ifs-soleil-fin1", "mawsim-ifs-soleil-fin2",
                       "mawsim-ifs-vent", "mawsim-ifs-vent-fin", "mawsim-ifs-vent-fin1", "mawsim-ifs-vent-fin2"]
    manifest = json.load(open(os.path.join(envoi, "mawsim-ifs-index", "public", pm.MANIFESTE), encoding="utf-8"))
    served = {}
    for layer, folder in FAMILIES.items():
        entry = manifest["layers"][layer]
        fingerprint = entry["fingerprint"]
        assert entry["path"] == f"ifs/{folder}/{{time}}/{{level}}/{{row}}-{{col}}.png"  # le chemin ne change pas
        for level in entry["levels"]:
            for holder in level.get("parts") or [level]:
                assert holder["base"].endswith(f".{SUFFIX}/{fingerprint}/")
                name = holder["base"].split("//")[1].split(".")[0]
                rows = range(holder.get("first_row", level["first_row"]), holder.get("last_row", level["last_row"]) + 1)
                for time_text in TIMES:
                    hour = dt.datetime.strptime(time_text, "%Y-%m-%dT%H:%MZ").strftime("%Y%m%d%H")
                    for row in rows:
                        for col in range(level["first_col"], level["last_col"] + 1):
                            url = holder["base"] + entry["path"].format(time=hour, level=level["id"], row=row, col=col)
                            relative = url.split(f".{SUFFIX}/")[1]
                            path = os.path.join(envoi, name, "public", *relative.split("/"))
                            assert os.path.isfile(path), url
                            served[relative] = name
    # Chaque tuile de famille est servie par un seul Worker, et chaque fichier de Worker est une tuile décrite.
    tiles = [f for name in os.listdir(envoi) if name != "mawsim-ifs-index"
             for f in files_in(os.path.join(envoi, name, "public")) if f.endswith(".png")]
    assert sorted(tiles) == sorted(served)
    # Les Workers d'une famille partagent son empreinte.
    for layer in FAMILIES:
        name = pm.family_worker("ifs", layer)
        marks = {json.load(open(os.path.join(envoi, worker, "public", publier.EMPREINTE)))["tuiles"]
                 for worker in os.listdir(envoi) if worker.startswith(name)}
        assert marks == {manifest["layers"][layer]["fingerprint"]}


def test_the_height_lives_in_the_index_worker_under_its_fingerprint(tmp_path, suffix):
    site = make_site(tmp_path / "site")
    pm.publish(site, "ifs", options(tmp_path, sans_envoi=True), now=NOW)
    public = os.path.join(str(tmp_path / "envoi"), "mawsim-ifs-index", "public")
    manifest = json.load(open(os.path.join(public, pm.MANIFESTE), encoding="utf-8"))
    height = manifest["height"]
    for level in height["levels"]:
        for holder in level.get("parts") or [level]:
            assert holder["base"] == f"https://mawsim-ifs-index.{SUFFIX}/{height['fingerprint']}/"
    assert os.path.isfile(os.path.join(public, height["fingerprint"], "ifs", "h", "3", "5-3.png"))
    with open(os.path.join(public, "_headers"), encoding="utf-8") as source:
        headers = source.read()
    assert "/manifeste.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60" in headers


def test_a_worker_over_the_guard_holds_back_its_family_only(tmp_path, suffix, monkeypatch, capsys):
    site = make_site(tmp_path / "site")
    # Le Worker "fin" du vent a 18 fichiers (+ 2) ; les autres Workers, 12 au plus : une garde de 15 ne refuse que le vent.
    monkeypatch.setattr(publier, "MARGE_FICHIERS", 15)
    cloud = FakeCloudflare()
    assert publish(site, tmp_path, cloud) == 1
    assert "Famille ifs wind NON ENVOYÉE" in capsys.readouterr().out
    assert not any(name.startswith("mawsim-ifs-vent") for name in cloud.sent)
    assert set(cloud.manifests[-1]["layers"]) == {"air", "sun"}


def test_a_guard_refusing_every_family_sends_no_manifest(tmp_path, suffix, monkeypatch):
    monkeypatch.setattr(publier, "MARGE_FICHIERS", 7)
    cloud = FakeCloudflare()
    assert publish(make_site(tmp_path / "site"), tmp_path, cloud) == 1
    assert cloud.sent == []


def test_the_guard_counts_each_worker_alone(tmp_path):
    site = make_site(tmp_path / "site")
    split = pm.split_family(site, json.load(open(os.path.join(site, "ifs", pm.MANIFESTE)))["layers"]["wind"])
    assert {k: len(v) for k, v in split.items()} == {"": 6, "fin": 18, "fin1": 12, "fin2": 12}


# --- Envoi --------------------------------------------------------------------------------------------------------------


def test_each_family_is_followed_by_the_manifest_wind_last(tmp_path, suffix):
    site = make_site(tmp_path / "site")
    cloud = FakeCloudflare()
    assert publish(site, tmp_path, cloud) == 0
    families = [name for name in cloud.sent if name != "mawsim-ifs-index"]
    order = []
    for name in cloud.sent:
        if name == "mawsim-ifs-index":
            order.append("manifeste")
        elif not order or order[-1] != name.split("-")[2]:
            order.append(name.split("-")[2])
    assert order == ["soleil", "manifeste", "air", "manifeste", "vent", "manifeste"]
    assert sorted(families) == sorted(set(families))  # chaque Worker une fois
    # Le premier manifeste ne décrit que la famille envoyée (aucune n'était en ligne) ; le dernier, toutes.
    assert list(cloud.manifests[0]["layers"]) == ["sun"]
    assert set(cloud.manifests[-1]["layers"]) == {"wind", "air", "sun"}


def test_families_not_yet_sent_keep_their_online_entry(tmp_path, suffix):
    old = make_site(tmp_path / "old", times=["2026-12-03T05:00Z", "2026-12-03T11:00Z"], run="2026-12-02T18:00Z", stamp=b"ancien")
    first = FakeCloudflare()
    assert publish(old, tmp_path / "a", first) == 0
    live = first.manifests[-1]
    new = make_site(tmp_path / "new", run="2026-12-03T00:00Z")
    second = FakeCloudflare(served=first.served)
    assert publish(new, tmp_path / "b", second, live=live) == 0
    after_sun = second.manifests[0]["layers"]
    assert after_sun["sun"]["run"] == "2026-12-03T00:00Z"
    assert after_sun["air"] == live["layers"]["air"] and after_sun["wind"] == live["layers"]["wind"]
    assert second.manifests[-1]["layers"]["wind"]["fingerprint"] != live["layers"]["wind"]["fingerprint"]


def test_an_online_entry_without_future_hours_is_not_kept(tmp_path, suffix, capsys):
    old = make_site(tmp_path / "old", times=["2026-12-03T05:00Z", "2026-12-03T06:00Z"], run="2026-12-02T18:00Z", stamp=b"ancien")
    first = FakeCloudflare()
    publish(old, tmp_path / "a", first)
    second = FakeCloudflare(served=first.served)
    assert publish(make_site(tmp_path / "new"), tmp_path / "b", second, live=first.manifests[-1]) == 0
    assert list(second.manifests[0]["layers"]) == ["sun"]
    assert "sans heure à venir" in capsys.readouterr().out


def test_an_unchanged_model_sends_only_its_manifest(tmp_path, suffix):
    site = make_site(tmp_path / "site")
    first = FakeCloudflare()
    publish(site, tmp_path / "a", first)
    again = FakeCloudflare(served=first.served)
    assert publish(site, tmp_path / "b", again, live=first.manifests[-1]) == 0
    assert again.sent == ["mawsim-ifs-index"]
    assert again.manifests[-1] == first.manifests[-1]


def test_a_failed_family_keeps_its_online_entry_and_the_others_go(tmp_path, suffix):
    old = make_site(tmp_path / "old", run="2026-12-02T18:00Z", stamp=b"ancien")
    first = FakeCloudflare()
    publish(old, tmp_path / "a", first)
    live = first.manifests[-1]
    second = FakeCloudflare(failing={"mawsim-ifs-air"}, served=first.served)
    assert publish(make_site(tmp_path / "new"), tmp_path / "b", second, live=live) == 1
    final = second.manifests[-1]["layers"]
    assert final["air"] == live["layers"]["air"]
    assert final["wind"]["run"] == "2026-12-03T00:00Z" and final["sun"]["run"] == "2026-12-03T00:00Z"
    assert "mawsim-ifs-vent" in second.sent


def test_a_family_half_sent_leaves_the_manifest(tmp_path, suffix, capsys):
    """Le Worker principal du vent est parti, sa part fin2 échoue : ses niveaux mêleraient deux calculs, il sort."""
    old = make_site(tmp_path / "old", run="2026-12-02T18:00Z", stamp=b"ancien")
    first = FakeCloudflare()
    publish(old, tmp_path / "a", first)
    second = FakeCloudflare(failing={"mawsim-ifs-vent-fin2"}, served=first.served)
    assert publish(make_site(tmp_path / "new"), tmp_path / "b", second, live=first.manifests[-1]) == 1
    assert "wind" not in second.manifests[-1]["layers"]
    assert "retirée du manifeste" in capsys.readouterr().out


def test_a_manifest_that_cannot_be_sent_stops_the_passage(tmp_path, suffix):
    cloud = FakeCloudflare(failing={"mawsim-ifs-index"})
    assert publish(make_site(tmp_path / "site"), tmp_path, cloud) == 1
    # Le soleil, puis deux envois du manifeste : rien d'autre.
    assert cloud.sent == ["mawsim-ifs-soleil", "mawsim-ifs-soleil-fin1", "mawsim-ifs-soleil-fin2", "mawsim-ifs-index", "mawsim-ifs-index"]


def test_a_refused_token_stops_everything(tmp_path, suffix):
    cloud = FakeCloudflare(refused={"mawsim-ifs-soleil"})
    assert publish(make_site(tmp_path / "site"), tmp_path, cloud) == 1
    assert cloud.sent == ["mawsim-ifs-soleil"]


def test_without_subdomain_nothing_is_sent(tmp_path, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_SOUS_DOMAINE", raising=False)
    cloud = FakeCloudflare()
    assert publish(make_site(tmp_path / "site"), tmp_path, cloud) == 1
    assert cloud.sent == []


def test_worker_names_stay_valid_for_every_model():
    """Noms de Workers : 63 caractères au plus, lettres minuscules, chiffres et tirets."""
    for key, model in modeles.MODELS.items():
        for layer in pm.NOMS:
            for worker in model.worker_plan():
                name = pm.family_worker(key, layer, worker.suffix)
                assert re.fullmatch(r"[a-z0-9-]{1,63}", name), name
        assert re.fullmatch(r"[a-z0-9-]{1,63}", pm.index_worker(key))


# --- publier.py : l'entrée fixe des modèles et l'altitude d'ICON ----------------------------------------------------------


def models_index():
    return {"layers": {}, "models": {key: modeles.index_entry(key) for key in ("ifs", "gfs", "icon2i")}}


def test_model_entries_get_their_base_when_their_manifest_answers():
    base = f"https://mawsim-ifs-index.{SUFFIX}/"
    online = {base + "manifeste.json": {"layers": {"wind": {"times": TIMES}}},
              f"https://mawsim-gfs-index.{SUFFIX}/manifeste.json": {"layers": {"wind": {"times": ["2026-12-03T05:00Z"]}}}}
    index = models_index()
    publier.add_models(index, SUFFIX, read=lambda url: online[url], now=NOW)
    assert set(index["models"]) == {"ifs"}  # gfs : plus d'heure à venir ; icon2i : manifeste absent
    assert index["models"]["ifs"]["base"] == base
    assert index["models"]["ifs"]["latest"] == "manifeste.json"


def test_model_entries_without_check_get_their_base_and_none_leaves():
    index = models_index()
    publier.add_models(index, SUFFIX, read=None, check=False)
    assert {key: entry["base"] for key, entry in index["models"].items()} == {
        key: f"https://mawsim-{key}-index.{SUFFIX}/" for key in ("ifs", "gfs", "icon2i")}


def test_no_model_answering_removes_the_field():
    index = models_index()
    publier.add_models(index, SUFFIX, read=lambda url: (_ for _ in ()).throw(OSError("404")), now=NOW)
    assert "models" not in index


def test_the_icon_height_is_checked_without_hours(tmp_path):
    entry = {"kind": "height", "kept": True, "path": "h/{level}/{row}-{col}.png",
             "levels": [{"id": 0, "rows": 1, "cols": 2}, {"id": 2, "rows": 4, "cols": 8}]}
    problems = []
    publier.check_height(str(tmp_path), "height", entry, problems)
    assert len(problems) == 2
    for level in (0, 2):
        write(os.path.join(str(tmp_path), "h", str(level), "0-0.png"), b"x")
    problems = []
    publier.check_height(str(tmp_path), "height", entry, problems)
    assert problems == []
    assert publier.worker_name("height") == "mawsim-altitude"


# --- Workflows et minuteur ------------------------------------------------------------------------------------------------


def read(path):
    with open(os.path.join(ROOT, *path.split("/")), encoding="utf-8") as source:
        return source.read()


def test_the_models_workflow_runs_one_model_alone_within_90_minutes():
    yaml = pytest.importorskip("yaml")
    flow = yaml.safe_load(read(".github/workflows/modeles.yml"))
    on = flow.get("on", flow.get(True))
    assert set(on) == {"workflow_dispatch"}
    assert on["workflow_dispatch"]["inputs"]["modele"]["options"] == list(modeles.MODELS)
    assert flow["concurrency"] == {"group": "modeles-${{ inputs.modele }}", "cancel-in-progress": False}
    assert flow["permissions"] == {"contents": "read"}
    job = flow["jobs"]["modele"]
    assert job["timeout-minutes"] <= 90
    assert job["if"] == "vars.CLOUDFLARE_ACTIF == 'oui'"
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert 'python prepare.py site --modeles "$MODELE" --seulement-modeles' in scripts
    assert 'python publier_modeles.py site --modele "$MODELE"' in scripts
    assert "index.json" not in scripts
    # Le titre du passage porte la clé du calcul que le minuteur lit.
    assert "inputs.calcul" in flow["run-name"]
    publish_step = next(step for step in job["steps"] if "publier_modeles.py" in step.get("run", ""))
    assert set(publish_step["env"]) == {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_SOUS_DOMAINE"}


def test_the_wind_workflow_writes_the_model_entries_and_the_icon_height():
    assert "--entrees-modeles tous --altitude-icon" in read(".github/workflows/vent.yml")


def test_the_timer_table_follows_the_catalogue():
    source = read("cloudflare/minuteur/src/minuteur.js")
    block = source[source.index("export const MODELES = {"):]
    block = block[:block.index("};")]
    found = {}
    for key, body in re.findall(r"(\w+): \{ ([^}]*) \}", block):
        jeu = re.search(r'jeu: "([^"]+)"', body).group(1)
        calculs = tuple(int(x) for x in re.search(r"calculs: \[([^\]]*)\]", body).group(1).split(","))
        fige = int(re.search(r"fige: (\d+)", body).group(1))
        complement = re.search(r'complement: "([^"]+)"', body)
        found[key] = (jeu, calculs, fige, complement.group(1) if complement else None)
    expected = {key: (m.dataset, m.runs, int(modeles.stale_after(m).total_seconds() // 3600),
                      m.complement[0] if m.complement else None) for key, m in modeles.MODELS.items()}
    assert found == expected
    assert 'WORKFLOW_MODELES = "modeles.yml"' in read("cloudflare/minuteur/wrangler.toml")
