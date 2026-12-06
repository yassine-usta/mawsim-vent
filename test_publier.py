"""Essais sans réseau de publier.py : un site abîmé n'est jamais publié ; la cible cloudflare publie les tuiles de la
préparation octet pour octet, l'index en dernier, et ne casse pas l'index en ligne quand un envoi échoue."""
import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import urllib.parse

import pytest

import prepare
import publier


@pytest.fixture
def site(small_site, tmp_path):
    """Une copie du petit site préparé, que chaque essai peut abîmer."""
    source, _ = small_site
    copy = str(tmp_path / "site")
    shutil.copytree(source, copy)
    return copy


def rewrite_index(site, change):
    path = os.path.join(site, "index.json")
    with open(path, encoding="utf-8") as source:
        index = json.load(source)
    change(index)
    with open(path, "w", encoding="utf-8") as out:
        json.dump(index, out)


def test_a_prepared_site_can_be_published(site):
    assert publier.check_site(site) == []
    assert publier.main([site, "--verifier"]) == 0


def test_publishing_changes_nothing_in_the_folder(site):
    before = sorted((os.path.relpath(os.path.join(d, f), site), os.path.getsize(os.path.join(d, f))) for d, _, files in os.walk(site) for f in files)
    publier.main([site, "--verifier"])
    after = sorted((os.path.relpath(os.path.join(d, f), site), os.path.getsize(os.path.join(d, f))) for d, _, files in os.walk(site) for f in files)
    assert before == after


def test_a_missing_index_is_refused(site):
    os.remove(os.path.join(site, "index.json"))
    assert "index.json illisible" in publier.check_site(site)[0]
    assert publier.main([site, "--verifier"]) == 1


def test_an_unreadable_index_is_refused(site):
    with open(os.path.join(site, "index.json"), "w", encoding="utf-8") as out:
        out.write("{pas du json")
    assert publier.main([site, "--verifier"]) == 1


def test_a_missing_root_field_is_refused(site):
    rewrite_index(site, lambda index: index.pop("encoding"))
    assert publier.check_site(site) == ["index.json : champ encoding absent"]


def test_a_site_without_the_wind_is_refused(site):
    """Ce que donne `prepare.py --familles air` : pas de vent, pas de publication."""
    def drop_wind(index):
        for name in ("encoding", "tile", "levels", "path", "times"):
            del index[name]
    rewrite_index(site, drop_wind)
    assert publier.main([site, "--verifier"]) == 1


def test_a_missing_tile_of_the_first_or_last_hour_is_refused(site):
    os.remove(os.path.join(site, "t", "2026112106", "0", "0-0.png"))
    problems = publier.check_site(site)
    assert len(problems) == 1 and "vent : tuile absente pour 2026-11-21T06:00Z, niveau 0" in problems[0]


def test_a_missing_tile_in_another_family_names_it(site):
    shutil.rmtree(os.path.join(site, "s", "2026112106", "2"))
    problems = publier.check_site(site)
    assert len(problems) == 1 and problems[0].startswith("sky : tuile absente")


def test_a_family_without_hours_is_refused(site):
    rewrite_index(site, lambda index: index["layers"]["air"].update(times=[]))
    assert publier.check_site(site) == ["air : aucune heure"]


def test_the_targets_are_listed():
    assert set(publier.CIBLES) == {"cloudflare"}  # GitHub Pages n'est plus publié depuis décembre 2026
    with pytest.raises(SystemExit):
        publier.main(["site", "--cible", "github-pages"])


def test_a_target_must_be_chosen():
    with pytest.raises(SystemExit):
        publier.main(["site"])


# ---------------------------------------------------------------------------------------------------------------------
# Cible cloudflare (aucun réseau : l'envoi par wrangler et l'index en ligne sont remplacés).

SUFFIX = "essai.workers.dev"


@pytest.fixture
def suffix(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_SOUS_DOMAINE", SUFFIX)
    return SUFFIX


def options(tmp_path, sans_envoi=False):
    return argparse.Namespace(dossier=str(tmp_path / "envoi"), sans_envoi=sans_envoi)


class FakeWrangler:
    """Retient les Workers envoyés, dans l'ordre ; échoue pour ceux qu'on lui donne. Tient aussi ce que "sert" chaque
    Worker après un envoi réussi (son empreinte.json), que lit read() à la place du réseau."""

    def __init__(self, failing=(), served=None, refused=(), late=(), flaky=()):
        """[late] : en ligne, mais wrangler rend un échec (délai dépassé après l'envoi). [flaky] : échoue au premier envoi
        seulement."""
        self.sent, self.failing, self.refused = [], set(failing), set(refused)
        self.late, self.flaky = set(late), set(flaky)
        self.served = {} if served is None else served

    def __call__(self, folder):
        name = os.path.basename(folder)
        self.sent.append(name)
        if name in self.refused:
            raise publier.RefusAuthentification(name)
        if name in self.failing:
            return False
        if name in self.flaky:
            self.flaky.discard(name)
            return False
        marker = os.path.join(folder, "public", publier.EMPREINTE)
        if os.path.isfile(marker):
            with open(marker, encoding="utf-8") as source:
                self.served[publier.base_url(name, SUFFIX) + publier.EMPREINTE] = json.load(source)
        return name not in self.late

    def read(self, url):
        return self.served[url]  # KeyError : Worker absent, comme un 404


def publish(site, tmp_path, wrangler, live):
    return publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read)


def published_index(envoi):
    with open(os.path.join(envoi, publier.INDEX_WORKER, "public", "index.json"), encoding="utf-8") as source:
        return json.load(source)


def all_files(folder):
    return sorted(os.path.relpath(os.path.join(d, f), folder).replace(os.sep, "/") for d, _, files in os.walk(folder) for f in files)


def read_bytes(path):
    with open(path, "rb") as source:
        return source.read()


def level_grid(entry, index):
    """(lignes, colonnes) de chaque niveau d'une famille : ses niveaux, ou ceux du vent."""
    levels = entry.get("levels") or index["levels"]
    return [(int(round(180 / (level["step"] * 180))), int(round(360 / (level["step"] * 180)))) for level in levels]


def test_the_workers_follow_the_families():
    """La table des Workers suit les modules de familles/ : un Worker "mawsim-<nom du module>" par place dans l'index."""
    for module in prepare.load_families():
        assert publier.WORKERS[module.LAYER] == module.NAME
    assert publier.worker_name(None) == "mawsim-vent"
    assert publier.worker_name("wave") == "mawsim-wave"  # une famille nouvelle prend sa clé d'index


def test_cloudflare_round_trip_is_byte_for_byte(site, tmp_path, suffix):
    """Chaque fichier du site est servi par un seul Worker, sous le dossier de l'empreinte de sa famille, avec les mêmes
    octets ; chaque tuile de l'index se retrouve en suivant base + path de son entrée ; les entrées ne gagnent que base
    et fingerprint, et leur path est celui du site préfixé par l'empreinte."""
    envoi = options(tmp_path).dossier
    assert publier.main([site, "--cible", "cloudflare", "--dossier", envoi, "--sans-envoi"]) == 0
    index = published_index(envoi)

    served = {}
    for worker in os.listdir(envoi):
        public = os.path.join(envoi, worker, "public")
        for relative in all_files(public):
            if relative in ("_headers", "index.json", publier.EMPREINTE):
                continue
            assert relative not in served, f"{relative} servi par deux Workers"
            served[relative] = worker
            original = relative.split("/", 1)[1]  # sans le dossier de l'empreinte
            assert read_bytes(os.path.join(public, *relative.split("/"))) == read_bytes(os.path.join(site, *original.split("/")))
    assert sorted(name.split("/", 1)[1] for name in served) == [f for f in all_files(site) if f != "index.json"]

    with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
        prepared = json.load(source)
    checked = 0
    for key, entry in publier.site_families(index):
        url = urllib.parse.urlsplit(entry["base"])
        worker = url.hostname.split(".")[0]
        assert (url.scheme, url.hostname, url.path) == ("https", f"{worker}.{SUFFIX}", "/")
        for time_text in entry["times"]:
            for level, (rows, cols) in enumerate(level_grid(entry, index)):
                for row in range(rows):
                    for col in range(cols):
                        relative = os.path.relpath(publier.tile_path(".", entry["path"], time_text, level, row, col), ".")
                        assert served.get(relative.replace(os.sep, "/")) == worker, f"{key} : {relative} n'est pas chez {worker}"
                        checked += 1
        before = prepared if key is None else prepared["layers"][key]
        assert entry["path"] == f"{entry['fingerprint']}/{before['path']}"
        after = {name: value for name, value in entry.items() if name not in ("base", "fingerprint", "path", "layers")}
        assert after == {name: value for name, value in before.items() if name not in ("path", "layers")}
    assert checked == len(served)  # chaque fichier servi est une tuile décrite par l'index


def test_cloudflare_writes_assets_only_workers(site, tmp_path, suffix):
    envoi = options(tmp_path).dossier
    assert publier.cloudflare(site, options(tmp_path, sans_envoi=True)) == 0
    assert sorted(os.listdir(envoi)) == ["mawsim-air", "mawsim-ciel", "mawsim-index", "mawsim-vent"]
    for worker in os.listdir(envoi):
        with open(os.path.join(envoi, worker, "wrangler.json"), encoding="utf-8") as source:
            config = json.load(source)
        assert config["name"] == worker
        assert config["assets"] == {"directory": "./public"} and "main" not in config
        assert config["workers_dev"] is True
        with open(os.path.join(envoi, worker, "public", "_headers"), encoding="utf-8") as source:
            headers = source.read()
        assert "! Cache-Control" in headers and "Cache-Control: public, max-age=" in headers


def test_cloudflare_sends_the_families_then_the_index(site, tmp_path, suffix):
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 0
    assert wrangler.sent[-1] == "mawsim-index"
    assert sorted(wrangler.sent[:-1]) == ["mawsim-air", "mawsim-ciel", "mawsim-vent"]


def test_an_unchanged_family_is_not_sent_again(site, tmp_path, suffix):
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    live = published_index(options(tmp_path).dossier)
    again = FakeWrangler(served=first.served)
    assert publish(site, tmp_path, again, live) == 0
    assert again.sent == ["mawsim-index"]


def test_a_changed_tile_changes_the_fingerprint(site, tmp_path, suffix):
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    live = published_index(options(tmp_path).dossier)
    tile = os.path.join(site, "a", "2026112106", "0", "0-0.png")
    data = bytearray(read_bytes(tile))
    data[-1] ^= 1
    os.remove(tile)  # le fichier est peut-être lié (lien dur) au dossier d'envoi : on en écrit un nouveau
    with open(tile, "wb") as out:
        out.write(data)
    again = FakeWrangler(served=first.served)
    assert publish(site, tmp_path, again, live) == 0
    assert again.sent == ["mawsim-air", "mawsim-index"]


def test_the_tiles_live_under_the_folder_of_their_fingerprint(site, tmp_path, suffix):
    """Chemins versionnés : le path de chaque famille commence par son empreinte, et son Worker range ses tuiles sous ce
    dossier. Le gabarit après l'empreinte reste celui du site : l'app le remplit sans rien savoir de plus."""
    prepared = {key: entry["path"] for key, entry in publier.site_families(layers_of_index(site))}
    publish(site, tmp_path, FakeWrangler(), {})
    envoi = options(tmp_path).dossier
    index = published_index(envoi)
    for key, entry in publier.site_families(index):
        prefix, template = entry["path"].split("/", 1)
        assert prefix == entry["fingerprint"] and template == prepared[key]
        public = os.path.join(envoi, publier.worker_name(key), "public")
        assert sorted(os.listdir(public)) == sorted([prefix, "_headers", publier.EMPREINTE])


def test_a_new_calculation_moves_the_tiles_to_a_new_folder(site, tmp_path, suffix):
    """Un calcul nouveau d'une famille change son empreinte, donc son dossier : l'index d'avant ne cite plus aucune de ses
    tuiles dans le Worker renvoyé (404 net), au lieu de tuiles d'un autre calcul au même chemin."""
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    old = published_index(options(tmp_path).dossier)
    tile = os.path.join(site, "a", "2026112106", "0", "0-0.png")
    data = bytearray(read_bytes(tile))
    data[-1] ^= 1
    os.remove(tile)
    with open(tile, "wb") as out:
        out.write(data)
    assert publish(site, tmp_path, FakeWrangler(served=first.served), old) == 0
    new = published_index(options(tmp_path).dossier)
    assert new["layers"]["air"]["path"] != old["layers"]["air"]["path"]
    public = os.path.join(options(tmp_path).dossier, "mawsim-air", "public")
    assert not os.path.exists(os.path.join(public, old["layers"]["air"]["fingerprint"]))
    assert os.path.isdir(os.path.join(public, new["layers"]["air"]["fingerprint"]))
    # Le vent n'a pas changé : même empreinte, même chemin, pas renvoyé.
    assert new["path"] == old["path"]


def test_workers_laid_out_before_versioned_paths_are_sent_again(site, tmp_path, suffix):
    """Un Worker qui sert les mêmes tuiles à l'ancienne place (sans dossier d'empreinte) n'est pas "inchangé" : l'index
    nouveau citerait des chemins qu'il n'a pas. Son empreinte d'envoi d'avant, sans la disposition, fait tout renvoyer."""
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    for url, served in first.served.items():
        worker = urllib.parse.urlsplit(url).hostname.split(".")[0]
        text = json.dumps({"tiles": served["tuiles"], "headers": publier.EN_TETES_TUILES, "config": publier.worker_config(worker)}, sort_keys=True)
        served["empreinte"] = hashlib.sha256(text.encode()).hexdigest()[:32]  # la formule d'avant les chemins versionnés
    again = FakeWrangler(served=first.served)
    assert publish(site, tmp_path, again, published_index(options(tmp_path).dossier)) == 0
    assert sorted(again.sent) == sorted(first.sent)


def test_a_failed_family_keeps_the_versioned_path_its_worker_still_serves(site, tmp_path, suffix):
    """Un calcul nouveau dont l'envoi échoue : l'index garde l'entrée en ligne, path compris (l'ancien dossier, que le
    Worker sert encore), jamais le path du calcul qui n'est pas parti."""
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    live = published_index(options(tmp_path).dossier)
    tile = os.path.join(site, "a", "2026112106", "0", "0-0.png")
    data = bytearray(read_bytes(tile))
    data[-1] ^= 1
    os.remove(tile)
    with open(tile, "wb") as out:
        out.write(data)
    assert publish(site, tmp_path, FakeWrangler(failing={"mawsim-air"}, served=first.served), live) == 1
    air = published_index(options(tmp_path).dossier)["layers"]["air"]
    assert air == live["layers"]["air"]
    assert air["path"].startswith(live["layers"]["air"]["fingerprint"] + "/")


def test_entries_without_tiles_are_left_as_they_are(site, tmp_path, suffix):
    """Les entrées sans tuiles à elles (stations, satellite à manifeste, familles faites une fois) ne sont pas touchées :
    ni dossier d'empreinte, ni path ajouté."""
    satellite = {"kind": "satellite", "base": "https://mawsim-satellite.essai.workers.dev/", "latest": "satellite.json", "kept": True}
    stations = {"kind": "stations", "base": "https://mawsim-stations.essai.workers.dev/", "latest": "latest.json", "kept": True}
    live = {"run": "2026-11-21T00:00Z", "layers": {"relief": kept_entry(), "satellite": satellite, "stations": stations}}
    publish(site, tmp_path, FakeWrangler(), live)
    layers = published_index(options(tmp_path).dossier)["layers"]
    assert layers["relief"] == kept_entry()
    assert layers["satellite"] == satellite
    assert layers["stations"] == stations


def layers_of_index(site):
    with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
        return json.load(source)


def test_a_failed_layer_keeps_its_online_entry(site, tmp_path, suffix):
    publish(site, tmp_path, FakeWrangler(), {})
    live = published_index(options(tmp_path).dossier)
    live["layers"]["air"]["fingerprint"] = "ancienne"
    live["layers"]["air"]["run"] = "2026-11-21T00:00Z"
    wrangler = FakeWrangler(failing={"mawsim-air"})
    assert publish(site, tmp_path, wrangler, live) == 1
    assert wrangler.sent[-1] == "mawsim-index"
    assert published_index(options(tmp_path).dossier)["layers"]["air"] == live["layers"]["air"]


def test_a_failed_layer_without_online_entry_leaves_the_index(site, tmp_path, suffix):
    wrangler = FakeWrangler(failing={"mawsim-ciel"})
    assert publish(site, tmp_path, wrangler, {}) == 1
    layers = published_index(options(tmp_path).dossier)["layers"]
    assert "sky" not in layers and "air" in layers


def test_a_failed_wind_keeps_its_online_entry(site, tmp_path, suffix):
    """Le vent raté : l'index part quand même, avec les champs du vent en ligne (que sert encore son Worker) et les
    autres familles du nouveau calcul."""
    publish(site, tmp_path, FakeWrangler(), {})
    live = published_index(options(tmp_path).dossier)
    live.update(run="2026-11-21T00:00Z", times=["2026-11-21T00:00Z"], fingerprint="ancienne", created="2026-11-21T04:00Z")
    live["layers"]["air"]["fingerprint"] = "ancienne"
    wrangler = FakeWrangler(failing={"mawsim-vent"})
    assert publish(site, tmp_path, wrangler, live) == 1
    assert wrangler.sent[-1] == "mawsim-index"
    index = published_index(options(tmp_path).dossier)
    assert (index["run"], index["times"], index["fingerprint"]) == ("2026-11-21T00:00Z", ["2026-11-21T00:00Z"], "ancienne")
    assert index["layers"]["air"]["run"] == "2026-11-21T06:00Z"  # l'air, envoyé, est celui du nouveau calcul


def test_a_failed_wind_without_online_entry_never_sends_the_index(site, tmp_path, suffix):
    wrangler = FakeWrangler(failing={"mawsim-vent"})
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert "mawsim-index" not in wrangler.sent


def test_a_failed_index_is_a_failure(site, tmp_path, suffix):
    wrangler = FakeWrangler(failing={"mawsim-index"})
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert wrangler.sent.count("mawsim-index") == publier.ESSAIS_INDEX  # deux envois, de deux essais de wrangler chacun


def test_the_index_is_sent_again_after_a_failure(site, tmp_path, suffix):
    wrangler = FakeWrangler(flaky={"mawsim-index"})
    assert publish(site, tmp_path, wrangler, {}) == 0
    assert wrangler.sent[-2:] == ["mawsim-index", "mawsim-index"]


def test_a_worker_online_despite_a_failed_wrangler_keeps_its_new_entry(site, tmp_path, suffix):
    """wrangler rend un échec, mais le Worker sert déjà le nouvel envoi (son empreinte.json le dit) : l'index prend la
    nouvelle entrée, celle dont le Worker sert les dossiers, pas celle en ligne."""
    publish(site, tmp_path, FakeWrangler(), {})
    live = published_index(options(tmp_path).dossier)
    live.update(fingerprint="ancienne", path="ancienne/t/{time}/{level}/{row}-{col}.png")
    wrangler = FakeWrangler(late={"mawsim-vent"})
    assert publish(site, tmp_path, wrangler, live) == 0
    index = published_index(options(tmp_path).dossier)
    assert index["fingerprint"] != "ancienne" and index["path"].startswith(index["fingerprint"] + "/")


def test_the_wind_goes_last_just_before_the_index(site, tmp_path, suffix):
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 0
    assert wrangler.sent[-2:] == ["mawsim-vent", "mawsim-index"]
    families = [{"key": key} for key in ("air", None, "nouvelle", "fire", "sky")]
    assert [family["key"] for family in publier.send_order(families)] == ["nouvelle", "fire", "sky", "air", None]
    assert set(publier.WORKERS) <= set(publier.ORDRE_ENVOI)  # toute famille connue a sa place


def test_a_family_over_the_margin_sends_nothing(site, tmp_path, suffix, monkeypatch):
    monkeypatch.setattr(publier, "MARGE_FICHIERS", 10)
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert wrangler.sent == []


def test_a_file_over_the_size_limit_sends_nothing(site, tmp_path, suffix, monkeypatch):
    monkeypatch.setattr(publier, "LIMITE_OCTETS", 100)
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert wrangler.sent == []


def test_without_the_account_subdomain_nothing_is_sent(site, tmp_path, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_SOUS_DOMAINE", raising=False)
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert wrangler.sent == []
    # Sans envoi, une adresse d'exemple suffit.
    assert publier.cloudflare(site, options(tmp_path, sans_envoi=True)) == 0
    assert published_index(options(tmp_path).dossier)["base"] == f"https://mawsim-vent.{publier.SOUS_DOMAINE_ESSAI}/"


def kept_entry(base="https://mawsim-relief.essai.workers.dev/"):
    return {"path": "k/{time}/{level}/{row}-{col}.png", "times": ["2026-01-01T00:00Z"], "levels": [{"id": 0, "step": 1.0}],
            "kept": True, "base": base, "fingerprint": "relief"}


def test_a_kept_family_is_carried_from_the_online_index(site, tmp_path, suffix):
    live = {"run": "2026-11-21T00:00Z", "layers": {"relief": kept_entry(), "old": {"path": "o/{time}"}}}
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, live) == 0
    layers = published_index(options(tmp_path).dossier)["layers"]
    assert layers["relief"] == kept_entry()
    assert "old" not in layers  # une couche ordinaire disparue du site n'est pas reprise
    assert "mawsim-relief" not in wrangler.sent


def test_satellite_entry_written_whatever_the_fond_through_cloudflare_even_after_carry_kept(site, tmp_path, suffix):
    """L'entrée "satellite" en ligne porte "kept" : carry_kept la remet dans l'index. Depuis le 6 décembre 2026, elle est écrite
    dès que le Worker sert son manifeste, fond de ciel clair prêt ou non (le manifeste le dit, l'app ne garde les images
    d'EUMETView que pour la couche Satellite), en passant par cloudflare() entier ; Worker muet, l'entrée en ligne est reprise
    telle quelle."""
    base = publier.base_url(publier.SATELLITE_WORKER, SUFFIX)
    online = {"kind": "satellite", "base": base, "manifest": "satellite.json", "kept": True, "ancienne": True}
    live = {"run": "2026-11-21T00:00Z", "layers": {"satellite": online}}

    def run(served, folder):
        wrangler = FakeWrangler(served=dict(served))
        opts = argparse.Namespace(dossier=str(tmp_path / folder), sans_envoi=False)
        assert publier.cloudflare(site, opts, deploy=wrangler, live=live, read=wrangler.read) == 0
        assert publier.SATELLITE_WORKER not in wrangler.sent  # jamais envoyé par ce passage
        return published_index(opts.dossier)["layers"]

    young = {base + "satellite.json": {"version": 1, "fond_pret": False}, base + "etat.json": {"version": 1, "fond_pret": False}}
    entry = run(young, "jeune")["satellite"]
    assert entry["base"] == base and entry["kept"] is True and "ancienne" not in entry
    ready = {base + "satellite.json": {"version": 1, "fond_pret": True}, base + "etat.json": {"version": 1, "fond_pret": True}}
    assert run(ready, "pret")["satellite"] == entry
    assert run({}, "muet")["satellite"] == online


# ---------------------------------------------------------------------------------------------------------------------
# Les vagues, famille d'un autre calcul (CLOUDFLARE_SEUL) : gardée en ligne quand elle manque, et seule refusée quand elle
# dépasse la garde.

WAVES_TIMES = ["2026-11-21T06:00Z", "2026-11-21T09:00Z"]


def waves_entry(times=WAVES_TIMES, base="https://mawsim-vagues.essai.workers.dev/"):
    return {"path": "w/{time}/{level}/{row}-{col}.png", "times": list(times), "levels": [{"id": 0, "step": 1.0, "span": 180.0, "rows": 1, "cols": 2}],
            "model": "meteofrance_wave", "run": "2026-11-21T00:00Z", "fingerprint": "vagues-en-ligne", "base": base}


def add_waves(site, files=3):
    """Ajoute au site la famille des vagues : [files] petits fichiers sous w/ (les heures 06 h et 09 h, niveau 0), son entrée d'index."""
    names = [f"w/2026112106/0/0-{col}.png" for col in range(files)] + ["w/2026112109/0/0-0.png"]
    for name in names:
        path = os.path.join(site, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as out:
            out.write(b"png")
    rewrite_index(site, lambda index: index["layers"].update(waves=waves_entry()))
    return len(names)


def layers_of(site):
    with open(os.path.join(site, "index.json"), encoding="utf-8") as source:
        return json.load(source)["layers"]


def test_waves_are_one_of_the_cloudflare_only_families():
    assert publier.CLOUDFLARE_SEUL == ("waves",)
    assert publier.worker_name("waves") == "mawsim-vagues"


def test_the_waves_go_to_cloudflare(site, tmp_path, suffix):
    add_waves(site)
    assert publier.main([site, "--verifier"]) == 0
    assert os.path.isdir(os.path.join(site, "w"))  # vérifier ne retire rien
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 0
    assert "mawsim-vagues" in wrangler.sent
    assert "waves" in published_index(options(tmp_path).dossier)["layers"]


def test_github_pages_is_gone():
    """Plus de cible ni de retrait pour GitHub Pages, et plus aucun job de vent.yml ne le publie."""
    assert not hasattr(publier, "github_pages") and not hasattr(publier, "retirer_cloudflare_seul")
    with open(os.path.join(os.path.dirname(__file__), ".github", "workflows", "vent.yml"), encoding="utf-8") as source:
        text = source.read()
    for word in ("pages", "github.io", "deploy-pages", "upload-pages-artifact", "id-token"):
        assert word not in text.replace("GitHub Pages n'est plus publié", ""), word


def test_a_cloudflare_only_family_that_does_not_fit_is_the_only_one_left_out(site, tmp_path, suffix, monkeypatch, capsys):
    add_waves(site, files=100)
    others = max(len(publier.family_files(site, folder)) for folder in ("t", "a", "s"))
    assert others + 2 < 100
    monkeypatch.setattr(publier, "MARGE_FICHIERS", others + 3)
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1  # le job finit en échec, mais le reste part
    assert wrangler.sent[-1] == "mawsim-index" and "mawsim-vagues" not in wrangler.sent
    assert {"mawsim-vent", "mawsim-air", "mawsim-ciel"} <= set(wrangler.sent)
    out = capsys.readouterr().out
    assert "NON ENVOYÉE" in out and "vagues" in out and "retirée de l'index" in out
    assert "waves" not in published_index(options(tmp_path).dossier)["layers"]  # pas d'entrée en ligne : retirée


def test_a_family_that_does_not_fit_keeps_its_online_entry(site, tmp_path, suffix, monkeypatch):
    add_waves(site, files=100)
    others = max(len(publier.family_files(site, folder)) for folder in ("t", "a", "s"))
    monkeypatch.setattr(publier, "MARGE_FICHIERS", others + 3)
    online = waves_entry(times=["2026-11-20T00:00Z"])
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {"layers": {"waves": online}}) == 1
    assert "mawsim-vagues" not in wrangler.sent and wrangler.sent[-1] == "mawsim-index"
    assert published_index(options(tmp_path).dossier)["layers"]["waves"] == online


def test_a_big_file_in_one_family_is_not_the_end_of_the_others(site, tmp_path, suffix, monkeypatch):
    add_waves(site)
    with open(os.path.join(site, "w", "2026112106", "0", "0-0.png"), "wb") as out:
        out.write(b"x" * 5000)
    monkeypatch.setattr(publier, "LIMITE_OCTETS", 4000)
    others = max(os.path.getsize(os.path.join(d, f)) for folder in ("t", "a", "s") for d, _, files in os.walk(os.path.join(site, folder)) for f in files)
    assert others < 4000
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert "mawsim-vagues" not in wrangler.sent and "mawsim-index" in wrangler.sent


def test_a_wind_over_the_margin_still_stops_everything(site, tmp_path, suffix, monkeypatch, capsys):
    add_waves(site)
    monkeypatch.setattr(publier, "MARGE_FICHIERS", 10)
    wrangler = FakeWrangler()
    assert publish(site, tmp_path, wrangler, {}) == 1
    assert wrangler.sent == [] and "Le vent ne tient pas" in capsys.readouterr().out


NOW = dt.datetime(2026, 11, 21, 7, 0, tzinfo=dt.timezone.utc)


def test_waves_missing_from_the_site_keep_their_online_entry_marked_kept(site, tmp_path, suffix, capsys):
    online = waves_entry()
    wrangler = FakeWrangler()
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live={"layers": {"waves": online}}, read=wrangler.read, now=NOW) == 0
    assert published_index(options(tmp_path).dossier)["layers"]["waves"] == {**online, "kept": True}
    assert "mawsim-vagues" not in wrangler.sent  # son Worker n'est pas touché
    assert "marquée kept" in capsys.readouterr().out


def test_an_online_entry_with_every_hour_past_is_not_kept(site, tmp_path, suffix, capsys):
    wrangler = FakeWrangler()
    late = dt.datetime(2026, 11, 22, tzinfo=dt.timezone.utc)
    live = {"layers": {"waves": waves_entry()}}
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read, now=late) == 0
    assert "waves" not in published_index(options(tmp_path).dossier)["layers"]
    assert "plus d'heure à venir" in capsys.readouterr().out


def test_an_entry_already_kept_with_every_hour_past_is_removed(site, tmp_path, suffix, capsys):
    """Au deuxième passage sans vagues, l'entrée en ligne est déjà "kept" : elle ne reste pas pour toujours, heures passées."""
    wrangler = FakeWrangler()
    live = {"layers": {"waves": {**waves_entry(), "kept": True}}}
    late = dt.datetime(2026, 11, 22, tzinfo=dt.timezone.utc)
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read, now=late) == 0
    assert "waves" not in published_index(options(tmp_path).dossier)["layers"]
    assert "plus d'heure à venir" in capsys.readouterr().out
    # Tant qu'il lui reste une heure, elle reste, et reste marquée.
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read, now=NOW) == 0
    assert published_index(options(tmp_path).dossier)["layers"]["waves"] == live["layers"]["waves"]


def test_waves_present_in_the_site_replace_the_online_entry(site, tmp_path, suffix):
    add_waves(site)
    wrangler = FakeWrangler()
    live = {"layers": {"waves": {**waves_entry(times=["2026-11-20T00:00Z", "2026-11-25T00:00Z"]), "kept": True}}}
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read, now=NOW) == 0
    entry = published_index(options(tmp_path).dossier)["layers"]["waves"]
    assert entry["times"] == WAVES_TIMES and "kept" not in entry and "mawsim-vagues" in wrangler.sent


def test_other_missing_families_are_still_dropped_from_the_index(site, tmp_path, suffix):
    """Seules les familles de CLOUDFLARE_SEUL sont gardées en ligne : une famille absente d'ordinaire (la mer) retombe sur Copernicus."""
    wrangler = FakeWrangler()
    live = {"layers": {"sea": {"path": "m/{time}/{level}/{row}-{col}.png", "times": ["2026-11-25T00:00Z"]}}}
    assert publier.cloudflare(site, options(tmp_path), deploy=wrangler, live=live, read=wrangler.read, now=NOW) == 0
    assert "sea" not in published_index(options(tmp_path).dossier)["layers"]


# ---------------------------------------------------------------------------------------------------------------------
# Réseau, wrangler, empreinte servie, en-têtes, plus gros passage.

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Aucun essai ne sort sur le réseau : un essai qui en a besoin remplace urlopen lui-même."""
    def refuse(*args, **kwargs):
        raise AssertionError("appel réseau dans un essai")
    monkeypatch.setattr(publier.urllib.request, "urlopen", refuse)


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, *args):
        return json.dumps(self.body).encode()


def test_fetch_live_reads_the_index_worker_with_a_user_agent(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen.update(url=request.full_url, agent=request.get_header("User-agent"), timeout=timeout)
        return FakeResponse({"run": "2026-11-22T06:00Z"})

    monkeypatch.setattr(publier.urllib.request, "urlopen", urlopen)
    assert publier.fetch_live(SUFFIX) == {"run": "2026-11-22T06:00Z"}
    assert seen == {"url": f"https://mawsim-index.{SUFFIX}/index.json", "agent": "mawsim-atelier", "timeout": 30}


def test_fetch_live_gives_none_when_cloudflare_does_not_answer(monkeypatch, capsys):
    def urlopen(request, timeout):
        raise OSError(f"injoignable : {request.full_url}")

    monkeypatch.setattr(publier.urllib.request, "urlopen", urlopen)
    assert publier.fetch_live(SUFFIX) is None
    assert SUFFIX not in capsys.readouterr().out  # l'adresse (le sous-domaine du compte) n'est pas recopiée


def test_the_served_fingerprint_is_read_from_the_worker():
    urls = []

    def read(url):
        urls.append(url)
        return {"empreinte": "abc", "tuiles": "def"}

    assert publier.served_fingerprint("https://mawsim-air.essai.workers.dev/", read) == "abc"
    assert urls == ["https://mawsim-air.essai.workers.dev/empreinte.json"]
    assert publier.served_fingerprint("https://x/", lambda url: {"autre": 1}) is None

    def missing(url):
        raise OSError("404")
    assert publier.served_fingerprint("https://x/", missing) is None


def test_a_worker_that_lost_its_tiles_is_sent_again_even_if_the_index_says_otherwise(site, tmp_path, suffix):
    """Le saut des familles inchangées croit le Worker, pas l'index : un Worker effacé à la main est renvoyé."""
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    live = published_index(options(tmp_path).dossier)
    del first.served[f"https://mawsim-ciel.{SUFFIX}/empreinte.json"]
    again = FakeWrangler(served=first.served)
    assert publish(site, tmp_path, again, live) == 0
    assert again.sent == ["mawsim-ciel", "mawsim-index"]


def test_changed_headers_send_the_family_again(site, tmp_path, suffix, monkeypatch):
    first = FakeWrangler()
    publish(site, tmp_path, first, {})
    monkeypatch.setattr(publier, "EN_TETES_TUILES", "/*\n  ! Cache-Control\n  Cache-Control: public, max-age=300\n")
    again = FakeWrangler(served=first.served)
    assert publish(site, tmp_path, again, {}) == 0
    assert sorted(again.sent) == ["mawsim-air", "mawsim-ciel", "mawsim-index", "mawsim-vent"]


def test_each_family_worker_serves_its_fingerprint(site, tmp_path, suffix):
    envoi = options(tmp_path).dossier
    publier.cloudflare(site, options(tmp_path, sans_envoi=True))
    index = published_index(envoi)
    with open(os.path.join(envoi, "mawsim-air", "public", "empreinte.json"), encoding="utf-8") as source:
        served = json.load(source)
    assert served["tuiles"] == index["layers"]["air"]["fingerprint"]
    assert len(served["empreinte"]) == 32 and served["empreinte"] != served["tuiles"]
    assert not os.path.exists(os.path.join(envoi, publier.INDEX_WORKER, "public", "empreinte.json"))


def test_the_index_worker_headers(site, tmp_path, suffix):
    envoi = options(tmp_path).dossier
    publier.cloudflare(site, options(tmp_path, sans_envoi=True))
    with open(os.path.join(envoi, publier.INDEX_WORKER, "public", "_headers"), encoding="utf-8") as source:
        assert source.read() == "/index.json\n  ! Cache-Control\n  Cache-Control: public, max-age=60\n"
    with open(os.path.join(envoi, "mawsim-vent", "public", "_headers"), encoding="utf-8") as source:
        assert source.read() == "/*\n  ! Cache-Control\n  Cache-Control: public, max-age=600\n"
    assert sorted(os.listdir(os.path.join(envoi, publier.INDEX_WORKER, "public"))) == ["_headers", "index.json"]


def test_a_refused_token_stops_every_send(site, tmp_path, suffix):
    wrangler = FakeWrangler(refused={"mawsim-air"})
    live = {"run": "2026-11-21T00:00Z"}
    assert publish(site, tmp_path, wrangler, live) == 1
    assert wrangler.sent[-1] == "mawsim-air"  # rien après le refus, ni l'index
    assert "mawsim-index" not in wrangler.sent


@pytest.fixture
def fake_wrangler_bin(tmp_path, monkeypatch):
    tools = tmp_path / "outils"
    bin_dir = tools / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    executable = bin_dir / ("wrangler.cmd" if os.name == "nt" else "wrangler")
    executable.write_text("", encoding="utf-8")
    monkeypatch.setattr(publier, "DOSSIER_OUTILS", str(tools))
    return str(executable)


class FakeRun:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        code, output = result
        return publier.subprocess.CompletedProcess(command, code, stdout=output, stderr="")


def test_wrangler_runs_the_locked_binary_quietly_with_a_timeout(fake_wrangler_bin, tmp_path):
    run = FakeRun([(0, "")])
    folder = str(tmp_path / "mawsim-air")
    assert publier.wrangler_deploy(folder, run=run) is True
    command, kwargs = run.calls[0]
    assert command == [fake_wrangler_bin, "deploy", "--config", os.path.join(folder, "wrangler.json")]
    assert kwargs["timeout"] == 900 and kwargs["check"] is False and kwargs["capture_output"] is True
    assert kwargs["env"]["WRANGLER_LOG"] == "warn" and kwargs["env"]["WRANGLER_SEND_METRICS"] == "false"


def test_wrangler_retries_once_and_counts_a_timeout_as_a_failure(fake_wrangler_bin, tmp_path):
    run = FakeRun([publier.subprocess.TimeoutExpired("wrangler", 900), (1, "Erreur réseau")])
    assert publier.wrangler_deploy(str(tmp_path / "w"), run=run) is False
    assert len(run.calls) == 2


def test_a_refused_token_is_not_retried_and_addresses_are_masked(fake_wrangler_bin, tmp_path, capsys):
    output = "X [ERROR] A request to the Cloudflare API failed.\n  Authentication error [code: 10000]\nmoi@exemple.org\n"
    run = FakeRun([(1, output)])
    with pytest.raises(publier.RefusAuthentification):
        publier.wrangler_deploy(str(tmp_path / "w"), run=run)
    assert len(run.calls) == 1
    printed = capsys.readouterr().out
    assert "moi@exemple.org" not in printed and "[adresse masquée]" in printed


def test_without_the_locked_wrangler_nothing_is_run(tmp_path, monkeypatch):
    monkeypatch.setattr(publier, "DOSSIER_OUTILS", str(tmp_path / "vide"))
    run = FakeRun([])
    assert publier.wrangler_deploy(str(tmp_path / "w"), run=run) is False
    assert run.calls == []


def tiles_per_hour(steps):
    """Tuiles d'une heure pour ces niveaux : 180° x 360° en tuiles de 180 mailles."""
    return sum(int(round(180 / (step * 180))) * int(round(360 / (step * 180))) for step in steps)


def test_the_biggest_pass_fits_the_margin(monkeypatch):
    """Au plus gros passage prévu, chaque famille tient sous la marge de 15 000 fichiers (elle-même sous les 20 000 d'un
    Worker). Heures et niveaux tirés du code des familles (pas horaire de 78 h)."""
    import datetime as dt

    import feu
    import mer
    import outils
    import source_cams
    import source_icon

    assert publier.MARGE_FICHIERS < publier.LIMITE_FICHIERS == 20000
    fmt = "%Y-%m-%dT%H:%MZ"
    run = dt.datetime(2026, 11, 22, 0, tzinfo=dt.timezone.utc)
    hourly = lambda start, hours: [f"{start + dt.timedelta(hours=h):{fmt}}" for h in range(hours + 1)]  # noqa: E731

    assert source_icon.HOURLY_HOURS == source_cams.HOURLY_HOURS == 78
    icon_hours = len(source_icon.wanted_times(run, hourly(run, source_icon.LAST_HOUR), outils.parse_time))
    cams_times = source_cams.wanted_times(hourly(run, 120), run, outils.parse_time)  # CAMS du même calcul : le plus long
    sea = cur = 0
    for minutes in range(0, 24 * 60, 10):
        now = run + dt.timedelta(minutes=minutes)
        sea = max(sea, len(mer.wanted(hourly(run - dt.timedelta(days=1), 240), now, 6, mer.TEMPERATURE_AHEAD, outils.parse_time)))
        cur = max(cur, len(mer.wanted(hourly(run - dt.timedelta(days=1), 240), now, 3, mer.CURRENT_AHEAD, outils.parse_time)))

    biggest = {
        "vent, air, ciel, nuages": icon_hours * tiles_per_hour(outils.LEVELS),
        "uv": len(cams_times) * tiles_per_hour(source_cams.LEVELS),
        "poussière": len([t for t in cams_times if t.hour % 3 == 0]) * tiles_per_hour(source_cams.LEVELS),
        "eau": sea * tiles_per_hour(mer.LEVELS),
        "courants": cur * tiles_per_hour(mer.LEVELS),
        "feu": feu.MAX_DAYS * tiles_per_hour(feu.LEVELS),
    }
    for name, count in biggest.items():
        assert count + 2 <= publier.MARGE_FICHIERS, f"{name} : {count} fichiers"
    assert (icon_hours, sea, cur) == (113, 4, 13)
    assert max(biggest.values()) == 4746


# ---------------------------------------------------------------------------------------------------------------------
# Le relief de la terre seule (relief.py) : l'entrée fixe layers.relief est écrite quand le manifeste répond.

def test_the_relief_entry_is_written_when_its_manifest_answers(site, tmp_path, suffix):
    base = publier.base_url(publier.RELIEF_WORKER, SUFFIX)
    wrangler = FakeWrangler(served={base + "relief.json": {"kind": "relief", "parts": [{"base": base}], "source": "Relief : Terrain Tiles"}})
    assert publish(site, tmp_path, wrangler, {}) == 0
    entry = published_index(options(tmp_path).dossier)["layers"]["relief"]
    assert entry == {"kind": "relief", "base": base, "latest": "relief.json", "source": "Relief : Terrain Tiles", "kept": True}
    assert "mawsim-relief" not in wrangler.sent  # le relief n'est pas envoyé par ce passage : il se fait à part (relief.yml)


def test_the_relief_entry_is_kept_from_the_online_index_when_the_manifest_is_silent(site, tmp_path, suffix):
    base = publier.base_url(publier.RELIEF_WORKER, SUFFIX)
    online = {"kind": "relief", "base": base, "latest": "relief.json", "source": "Relief", "kept": True}
    assert publish(site, tmp_path, FakeWrangler(), {"layers": {"relief": online}}) == 0
    assert published_index(options(tmp_path).dossier)["layers"]["relief"] == online


def test_without_a_relief_nothing_is_written_for_it(site, tmp_path, suffix):
    assert publish(site, tmp_path, FakeWrangler(), {}) == 0
    assert "relief" not in published_index(options(tmp_path).dossier)["layers"]
