"""Essais sans réseau du passage des stations : dossier du DWD (liste, téléchargement), fusion BUFR et clair, état d'un passage
à l'autre, fichiers écrits (cases, séries, manifeste), publication sur Cloudflare, workflow et catalogue.

Les relevés viennent des messages réels de donnees_synop/ (DWD, 22 novembre 2026, CC BY 4.0)."""
import argparse
import datetime as dt
import functools
import gzip
import json
import os
import re
import shutil
import urllib.parse

import pytest

import publier
import stations
import stations_catalogue
import stations_publier
import synop_bufr
import synop_dwd
import synop_tac

pytest.importorskip("eccodes")
RACINE = os.path.dirname(os.path.abspath(__file__))
DONNEES = os.path.join(RACINE, "donnees_synop")
H12 = dt.datetime(2026, 11, 22, 12, 0, tzinfo=dt.timezone.utc)
MAINTENANT = dt.datetime(2026, 11, 22, 12, 40, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Aucun essai ne sort sur le réseau : un essai qui en a besoin passe sa propre fonction de lecture."""
    def refuse(*args, **kwargs):
        raise AssertionError("appel réseau dans un essai")
    monkeypatch.setattr(synop_dwd.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(publier.urllib.request, "urlopen", refuse)


def lire(nom):
    with open(os.path.join(DONNEES, nom), "rb") as source:
        return source.read()


@functools.lru_cache(maxsize=None)
def releves_reels():
    """Tous les relevés des messages réels enregistrés : BUFR (7 stations d'abord, puis le message compressé) et clair."""
    found = []
    for nom in ("bufr_abu.bin", "bufr_ile_yeu.bin", "bufr_concordia.bin", "bufr_multi.bin", "bufr_comprime.bin"):
        found += synop_bufr.decode_file(lire(nom))[0]
    found += synop_tac.decode_text(lire("clair_exemple.txt").decode("latin-1"), MAINTENANT)[0]
    return found


def jeu_reel():
    jeu = stations.Jeu()
    jeu.ajouter(releves_reels(), MAINTENANT)
    return jeu


def lire_json(chemin):
    with open(chemin, encoding="utf-8") as source:
        return json.load(source)


# ---------------------------------------------------------------------------------------------------------------------
# Le dossier du DWD

def test_the_directory_page_is_read_into_files_in_publication_order():
    with open(os.path.join(DONNEES, "dwd_liste_exemple.html"), encoding="utf-8") as source:
        liste = synop_dwd.lire_liste(source.read())
    assert sorted(f.kind for f in liste) == ["bufr"] * 5 + ["clair"] * 3  # ni "latest", ni les noms d'une autre forme
    premier = next(f for f in liste if f.name.endswith("MW_353.bin"))
    assert premier.name == "Z__C_EDZW_20261122163504_bda01,synop_bufr_999999_999999__MW_353.bin"
    assert premier.mtime == dt.datetime(2026, 11, 22, 16, 40, 6, tzinfo=dt.timezone.utc)
    assert premier.stamp == dt.datetime(2026, 11, 22, 16, 35, 4, tzinfo=dt.timezone.utc)
    assert premier.url == synop_dwd.URL + "Z__C_EDZW_20261122163504_bda01%2Csynop_bufr_999999_999999__MW_353.bin"
    clair = next(f for f in liste if f.kind == "clair")
    assert clair.stamp == dt.datetime(2026, 11, 22, 16, 38, tzinfo=dt.timezone.utc) and clair.url.endswith("gda01-synop-202611221638.txt")
    assert [f.mtime for f in liste] == sorted(f.mtime for f in liste)


def test_only_files_published_after_the_last_pass_are_new():
    with open(os.path.join(DONNEES, "dwd_liste_exemple.html"), encoding="utf-8") as source:
        liste = synop_dwd.lire_liste(source.read())
    limite = dt.datetime(2026, 11, 22, 16, 50, tzinfo=dt.timezone.utc)
    assert [f.mtime.strftime("%H:%M:%S") for f in synop_dwd.nouveaux(liste, limite)] == ["16:52:06", "16:56:04", "16:58:05"]
    assert all(f.mtime > limite for f in synop_dwd.nouveaux(liste, limite))
    assert len(synop_dwd.nouveaux(liste, None)) == len(liste)


def test_a_download_is_kept_in_the_cache_and_never_fetched_twice(tmp_path):
    fichier = synop_dwd.Fichier("Z__C_EDZW_20261122120203_bda01,synop_bufr_999999_999999__MW_306.bin", "bufr", H12, H12, 3)
    appels = []

    def lire_url(url):
        appels.append(url)
        return b"BUFR..."
    assert synop_dwd.telecharger(fichier, str(tmp_path), lire_url, pause=0) == b"BUFR..."
    assert synop_dwd.telecharger(fichier, str(tmp_path), lire_url, pause=0) == b"BUFR..."
    assert len(appels) == 1 and "%2C" in appels[0]
    assert os.listdir(tmp_path) == ["Z__C_EDZW_20261122120203_bda01_synop_bufr_999999_999999__MW_306.bin"]


def test_a_download_is_retried_then_given_up_and_a_404_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(synop_dwd.time, "sleep", lambda s: None)
    fichier = synop_dwd.Fichier("gda01-synop-202611221200.txt", "clair", H12, H12, 3)
    appels = []

    def instable(url):
        appels.append(url)
        if len(appels) < 3:
            raise OSError("coupure")
        return b"AAXX"
    assert synop_dwd.telecharger(fichier, None, instable, pause=0) == b"AAXX" and len(appels) == 3

    class NonTrouve(Exception):
        code = 404
    appels.clear()

    def absent(url):
        appels.append(url)
        raise NonTrouve()
    assert synop_dwd.telecharger(fichier, None, absent, pause=0) is None and len(appels) == 1
    appels.clear()

    def toujours(url):
        appels.append(url)
        raise OSError("coupure")
    assert synop_dwd.telecharger(fichier, None, toujours, pause=0) is None and len(appels) == 3


def test_the_agent_has_a_name_and_no_personal_detail():
    assert synop_dwd.AGENT.startswith("mawsim-atelier") and "@" not in synop_dwd.AGENT and "github.com" not in synop_dwd.AGENT


# ---------------------------------------------------------------------------------------------------------------------
# Fusion et état

def releve(**champs):
    base = {"id": "60715", "time": H12, "t": None, "td": None, "rh": None, "slp": None, "sp": None, "dp3": None, "ws": None,
            "wd": None, "wg": None, "wgp": None, "cc": None, "vis": None, "ww": None, "pr": None, "prp": None, "src": "c"}
    base.update(champs)
    return base


def test_bufr_wins_over_the_text_value_by_value_and_missing_values_are_filled():
    texte = {"t": 28.1, "slp": 1016.6, "ws": 9.3, "cc": 2, "src": "c"}
    bufr = {"t": 28.0, "slp": None, "ws": 9.2, "src": "b"}
    for ancien, nouveau in ((texte, bufr), (bufr, texte)):  # quel que soit l'ordre d'arrivée
        fusion = stations.fusionner(ancien, nouveau)
        assert fusion["t"] == 28.0 and fusion["ws"] == 9.2  # le BUFR l'emporte
        assert fusion["slp"] == 1016.6 and fusion["cc"] == 2  # ce que seul le texte avait est gardé
        assert fusion["src"] == "bc"


def test_between_two_reports_of_the_same_kind_the_later_one_wins():
    assert stations.fusionner({"t": 10.0, "src": "c"}, {"t": 11.0, "src": "c"})["t"] == 11.0
    assert stations.fusionner({"t": 10.0, "src": "c"}, {"t": None, "src": "c"})["t"] == 10.0


def test_a_report_outside_the_window_in_the_future_or_empty_is_set_aside():
    jeu = stations.Jeu()
    ajoutes, ecartes = jeu.ajouter([
        releve(t=20.0),                                                             # bon
        releve(id="60720", time=MAINTENANT - dt.timedelta(hours=25), t=20.0),       # trop vieux
        releve(id="60721", time=MAINTENANT + dt.timedelta(hours=1), t=20.0),        # dans le futur
        releve(id="60722"),                                                         # sans aucune valeur
        releve(id="60723", time=None, t=20.0),                                      # sans heure
    ], MAINTENANT)
    assert (ajoutes, ecartes) == (1, 4) and list(jeu.releves) == ["60715"]


def test_old_reports_are_pruned_and_a_station_without_reports_disappears():
    jeu = stations.Jeu()
    jeu.ajouter([releve(t=20.0, time=MAINTENANT - dt.timedelta(hours=23)), releve(id="60720", t=18.0, time=MAINTENANT - dt.timedelta(minutes=30))],
                MAINTENANT)
    jeu.stations["60715"] = {"name": "Tunis", "lat": 36.8, "lon": 10.2, "elev": 7}
    jeu.elaguer(MAINTENANT + dt.timedelta(hours=2))
    assert list(jeu.releves) == ["60720"] and "60715" not in jeu.stations


def test_the_state_goes_through_a_file_unchanged(tmp_path):
    jeu = jeu_reel()
    jeu.limite = MAINTENANT
    stations.ecrire_etat(jeu, str(tmp_path))
    retrouve = stations.charger_etat(str(tmp_path))
    assert retrouve.vers_etat() == jeu.vers_etat()
    assert retrouve.limite == MAINTENANT and len(retrouve.releves) == len(jeu.releves) > 20


def test_a_missing_corrupt_or_foreign_state_starts_from_nothing(tmp_path, capsys):
    assert stations.charger_etat(None).releves == {} and stations.charger_etat(str(tmp_path / "absent")).releves == {}
    (tmp_path / "etat.json.gz").write_bytes(b"pas du gzip")
    assert stations.charger_etat(str(tmp_path)).releves == {}
    assert "illisible" in capsys.readouterr().out
    with gzip.open(tmp_path / "etat.json.gz", "wt", encoding="utf-8") as out:
        json.dump({"version": 99}, out)
    assert stations.charger_etat(str(tmp_path)).releves == {}


def test_fetching_only_new_files_overlaps_the_last_pass_and_a_stale_state_reads_everything():
    liste = [synop_dwd.Fichier(f"gda01-synop-{i}.txt", "clair", H12, H12 + dt.timedelta(minutes=5 * i), 1) for i in range(30)]
    jeu = stations.Jeu()
    jeu.limite = H12 + dt.timedelta(minutes=100)
    choisis, point = stations.choisir(liste, jeu, H12 + dt.timedelta(minutes=110))
    assert point == jeu.limite - stations.RECOUVREMENT and choisis[0].mtime > point and choisis[0].mtime <= jeu.limite  # relit les derniers fichiers
    choisis, point = stations.choisir(liste, jeu, H12 + dt.timedelta(hours=24))  # état de plus de 22 h : tout
    assert point is None and len(choisis) == 30
    choisis, point = stations.choisir(liste, jeu, H12 + dt.timedelta(minutes=110), repartir=True)
    assert point is None and len(choisis) == 30
    choisis, _ = stations.choisir(liste, stations.Jeu(), H12, limite=4)
    assert len(choisis) == 4


def test_a_failed_download_holds_back_the_pass_limit_so_the_file_is_read_next_time(tmp_path):
    f1 = synop_dwd.Fichier("gda01-synop-1.txt", "clair", H12, H12 + dt.timedelta(minutes=5), 1)
    f2 = synop_dwd.Fichier("gda01-synop-2.txt", "clair", H12, H12 + dt.timedelta(minutes=10), 1)
    f3 = synop_dwd.Fichier("gda01-synop-3.txt", "clair", H12, H12 + dt.timedelta(minutes=15), 1)
    texte = b"AAXX 22124\n60715 12560 22718 10281 20074 30153 40166=\n"

    def lire_url(url):
        if url.endswith("-2.txt"):
            raise OSError("coupure")
        return texte
    jeu = stations.Jeu()
    bilan = stations.lire_fichiers([f1, f2, f3], jeu, MAINTENANT, None, lire_url, pause=0)
    assert bilan["fichiers"] == 2 and bilan["echecs"] == 1
    assert jeu.limite == f1.mtime  # pas au-delà du fichier manquant : le prochain passage le relira
    assert list(jeu.releves) == ["60715"]


# ---------------------------------------------------------------------------------------------------------------------
# Les fichiers écrits

def test_cells_are_named_by_their_south_west_corner():
    assert stations.case(36.851, 10.227) == "N35E010"
    assert stations.case(35.0, 5.0) == "N35E005"
    assert stations.case(34.999, 4.999) == "N30E000"
    assert stations.case(-0.1, -0.1) == "S05W005"
    assert stations.case(-75.1016, 123.4119) == "S80E120"
    assert stations.case(90.0, 180.0) == "N85W180"  # les pôles et l'antiméridien restent dans une case
    assert stations.case(0.0, 0.0) == "N00E000"


def ecrire(tmp_path, jeu=None, catalogue=None):
    jeu = jeu or jeu_reel()
    sortie = str(tmp_path / "site")
    bilan = stations.ecrire_site(jeu, stations_catalogue.charger() if catalogue is None else catalogue, sortie, MAINTENANT)
    return sortie, bilan


def test_the_site_has_a_manifest_cells_and_series(tmp_path):
    sortie, bilan = ecrire(tmp_path)
    manifeste = lire_json(os.path.join(sortie, "latest.json"))
    assert manifeste["version"] == 1 and manifeste["generated"] == "2026-11-22T12:40Z" and manifeste["newest"] == "2026-11-22T12:00Z"
    assert manifeste["source"] == "Source : Deutscher Wetterdienst" and manifeste["license"] == "CC BY 4.0"
    assert manifeste["path"] == {"cell": "dernier/{cell}.json", "series": "serie/{id}.json"}
    assert manifeste["cell_degrees"] == 5 and manifeste["window_hours"] == 24
    assert manifeste["stations"] == bilan["stations"] and manifeste["observations"] == bilan["releves"]
    assert manifeste["columns"][0] == "time" and manifeste["columns"][-1] == "src"
    for case in manifeste["cells"]:
        assert os.path.isfile(os.path.join(sortie, "dernier", f"{case}.json"))
    ecrits = {n[:-5] for n in os.listdir(os.path.join(sortie, "serie"))}
    assert len(ecrits) == manifeste["stations"] and "60715" in ecrits
    assert bilan["fichiers"] == manifeste["stations"] + len(manifeste["cells"]) + 1


def test_a_station_entry_has_its_position_name_last_report_and_the_raw_text_of_a_clear_report(tmp_path):
    sortie, _ = ecrire(tmp_path)
    cellule = lire_json(os.path.join(sortie, "dernier", "N35E010.json"))
    assert cellule["cell"] == "N35E010" and cellule["version"] == 1
    tunis = next(s for s in cellule["stations"] if s["id"] == "60715")
    assert tunis["name"] == "Tunis-Carthage" and tunis["lat"] == 36.851 and tunis["lon"] == 10.227 and tunis["elev"] == 7
    assert tunis["icao"] == "DTTA" and tunis["time"] == "2026-11-22T12:00Z" and tunis["n"] == 1 and tunis["src"] == "c"
    assert "step" not in tunis  # un seul relevé : pas de rythme connu
    assert tunis["t"] == 28.1 and tunis["slp"] == 1016.6 and tunis["ws"] == 9.3 and tunis["wd"] == 270 and tunis["wg"] == 17.5
    assert tunis["wgp"] == 60 and tunis["cc"] == 2 and tunis["vis"] == 10000 and tunis["pr"] == 0.0 and tunis["prp"] == 6
    assert tunis["raw"].startswith("AAXX 22124 60715 12560")
    assert "rh" not in tunis and "ww" not in tunis  # une valeur manquante est une clé absente, pas un null
    assert all(isinstance(v, (int, float, str)) for v in tunis.values())


def test_a_bufr_station_takes_its_name_and_position_from_the_message_and_has_no_raw_text(tmp_path):
    sortie, _ = ecrire(tmp_path, catalogue={})
    abu = next(s for c in os.listdir(os.path.join(sortie, "dernier")) for s in lire_json(os.path.join(sortie, "dernier", c))["stations"] if s["id"] == "41217")
    assert abu["name"] == "Abu Dhabi Inter. Air" and abu["lat"] == 24.4333 and abu["src"] == "b" and "raw" not in abu


def test_a_clear_only_station_without_catalogue_entry_has_no_position_and_is_left_out_and_counted(tmp_path):
    sortie, bilan = ecrire(tmp_path, catalogue={})
    assert "60715" in bilan["sans_position"]  # aucun message BUFR, pas de catalogue : on n'invente pas une position
    assert not os.path.exists(os.path.join(sortie, "serie", "60715.json"))


def test_a_catalogue_entry_that_is_another_station_gives_neither_its_code_nor_its_name(tmp_path):
    # Cas vu le 22 novembre 2026 : le message BUFR du 02245 dit Vilhelmina (64,58 N, 16,84 E), le catalogue y met Lycksele (ESNL), à 100 km.
    jeu = stations.Jeu()
    jeu.stations["02245"] = {"name": "VILHELMINA", "lat": 64.5798, "lon": 16.8386, "elev": 348.0}
    jeu.ajouter([releve(id="02245", t=-4.9, src="b")], MAINTENANT)
    autre = {"02245": {"name": "Lycksele", "lat": 64.548, "lon": 18.716, "elev": 223, "icao": "ESNL"}}
    sortie, _ = ecrire(tmp_path, jeu, autre)
    entree = lire_json(os.path.join(sortie, "dernier", "N60E015.json"))["stations"][0]
    assert entree["name"] == "Vilhelmina" and "icao" not in entree and entree["elev"] == 348
    # la même station à 1 km du catalogue : le code OACI est repris
    autre["02245"].update(lat=64.585, lon=16.85)
    sortie, _ = ecrire(tmp_path / "2", jeu, autre)
    assert lire_json(os.path.join(sortie, "dernier", "N60E015.json"))["stations"][0]["icao"] == "ESNL"


def test_the_tunisian_network_names_win_over_the_catalogue_source(tmp_path):
    catalogue = {"60715": {"name": "Carthage", "lat": 36.851, "lon": 10.227, "elev": 7, "icao": "DTTA"}}
    jeu = jeu_reel()
    sortie, _ = ecrire(tmp_path, jeu, {**stations_catalogue.charger(), **catalogue})
    cellule = lire_json(os.path.join(sortie, "dernier", "N35E010.json"))
    assert next(s for s in cellule["stations"] if s["id"] == "60715")["name"] == "Tunis-Carthage"


def test_a_series_is_a_table_of_columns_sorted_by_time(tmp_path):
    jeu = stations.Jeu()
    jeu.stations["07300"] = {"name": "L ILE D YEU", "lat": 46.69, "lon": -2.33, "elev": 32}
    for minutes, t in ((120, 14.0), (0, 13.0), (60, 13.5)):
        jeu.ajouter([releve(id="07300", time=H12 - dt.timedelta(minutes=minutes), t=t, ws=5.0, src="b")], MAINTENANT)
    sortie, _ = ecrire(tmp_path, jeu, {})
    serie = lire_json(os.path.join(sortie, "serie", "07300.json"))
    assert serie["cols"] == stations.COLONNES and serie["id"] == "07300"
    assert [ligne[0] for ligne in serie["rows"]] == ["2026-11-22T10:00Z", "2026-11-22T11:00Z", "2026-11-22T12:00Z"]
    colonne_t = serie["cols"].index("t")
    assert [ligne[colonne_t] for ligne in serie["rows"]] == [14.0, 13.5, 13.0]
    assert all(len(ligne) == len(serie["cols"]) for ligne in serie["rows"]) and serie["rows"][0][serie["cols"].index("rh")] is None
    entree = lire_json(os.path.join(sortie, "dernier", "N45W005.json"))["stations"][0]
    assert entree["n"] == 3 and entree["step"] == 60  # relevés horaires : une heure entre les deux derniers


def test_the_latest_rain_total_is_carried_to_a_later_hourly_report_with_its_own_time(tmp_path):
    jeu = stations.Jeu()
    jeu.stations["60715"] = {"name": "Tunis", "lat": 36.85, "lon": 10.23, "elev": 7}
    jeu.ajouter([releve(time=H12 - dt.timedelta(hours=2), t=20.0, pr=1.2, prp=6), releve(time=H12, t=21.0)], MAINTENANT)
    sortie, _ = ecrire(tmp_path, jeu, {})
    entree = lire_json(os.path.join(sortie, "dernier", "N35E010.json"))["stations"][0]
    assert entree["time"] == "2026-11-22T12:00Z" and entree["t"] == 21.0
    assert entree["pr"] == 1.2 and entree["prp"] == 6 and entree["prt"] == "2026-11-22T10:00Z"
    jeu.releves["60715"]["2026-11-22T12:00Z"]["pr"] = 0.0  # un cumul propre au dernier relevé n'est pas remplacé
    sortie, _ = ecrire(tmp_path / "2", jeu, {})
    entree = lire_json(os.path.join(sortie, "dernier", "N35E010.json"))["stations"][0]
    assert entree["pr"] == 0.0 and "prt" not in entree


def test_a_rain_total_older_than_six_hours_is_not_carried(tmp_path):
    jeu = stations.Jeu()
    jeu.stations["60715"] = {"name": "Tunis", "lat": 36.85, "lon": 10.23, "elev": 7}
    jeu.ajouter([releve(time=H12 - dt.timedelta(hours=7), t=20.0, pr=1.2, prp=6), releve(time=H12, t=21.0)], MAINTENANT)
    sortie, _ = ecrire(tmp_path, jeu, {})
    assert "pr" not in lire_json(os.path.join(sortie, "dernier", "N35E010.json"))["stations"][0]


def test_a_site_rewritten_in_the_same_folder_keeps_no_file_of_a_vanished_station(tmp_path):
    jeu = jeu_reel()
    sortie, _ = ecrire(tmp_path, jeu)
    assert os.path.isfile(os.path.join(sortie, "serie", "60715.json"))
    del jeu.releves["60715"]
    stations.ecrire_site(jeu, stations_catalogue.charger(), sortie, MAINTENANT)
    assert not os.path.exists(os.path.join(sortie, "serie", "60715.json"))
    assert all("60715" not in [e["id"] for e in lire_json(os.path.join(sortie, "dernier", f))["stations"]] for f in os.listdir(os.path.join(sortie, "dernier")))


def test_the_whole_real_hour_site_is_consistent_between_cells_series_and_manifest(tmp_path):
    sortie, bilan = ecrire(tmp_path)
    manifeste = lire_json(os.path.join(sortie, "latest.json"))
    vues = 0
    for case in manifeste["cells"]:
        for entree in lire_json(os.path.join(sortie, "dernier", f"{case}.json"))["stations"]:
            vues += 1
            assert stations.case(entree["lat"], entree["lon"]) == case  # chaque station est dans la case de son fichier
            serie = lire_json(os.path.join(sortie, "serie", f"{entree['id']}.json"))
            assert serie["rows"][-1][0] == entree["time"] and len(serie["rows"]) == entree["n"]
            colonne = {nom: i for i, nom in enumerate(serie["cols"])}
            for champ in ("t", "slp", "ws", "cc"):
                if champ in entree:
                    assert serie["rows"][-1][colonne[champ]] == entree[champ]
    assert vues == manifeste["stations"] == bilan["stations"]


def test_the_written_json_has_no_non_ascii_escapes_and_no_nan(tmp_path):
    sortie, _ = ecrire(tmp_path)
    for dossier, _, noms in os.walk(sortie):
        for nom in noms:
            with open(os.path.join(dossier, nom), encoding="utf-8") as source:
                texte = source.read()
            assert "NaN" not in texte and "Infinity" not in texte and "\\u" not in texte


# ---------------------------------------------------------------------------------------------------------------------
# Publication

@pytest.fixture
def site_stations(tmp_path):
    """Un site de stations qui passe le contrôle du nombre minimal : le vrai site de l'heure réelle, dont on gonfle le compte."""
    sortie, _ = ecrire(tmp_path)
    chemin = os.path.join(sortie, "latest.json")
    manifeste = lire_json(chemin)
    manifeste["stations"] = 5000
    with open(chemin, "w", encoding="utf-8") as out:
        json.dump(manifeste, out)
    return sortie


def test_a_site_is_checked_before_publication(tmp_path, site_stations):
    assert stations_publier.verifier(site_stations) == []
    os.remove(os.path.join(site_stations, "latest.json"))
    assert "latest.json illisible" in stations_publier.verifier(site_stations)[0]


def test_a_nearly_empty_site_is_refused(tmp_path):
    sortie, _ = ecrire(tmp_path)  # une trentaine de stations seulement
    assert "stations seulement" in stations_publier.verifier(sortie)[0]
    assert stations_publier.publier_stations(sortie, str(tmp_path / "envoi"), deploy=lambda dossier: True) == 1
    assert not os.path.exists(tmp_path / "envoi")


def test_a_missing_cell_file_or_manifest_field_is_refused(site_stations):
    manifeste = lire_json(os.path.join(site_stations, "latest.json"))
    os.remove(os.path.join(site_stations, "dernier", manifeste["cells"][0] + ".json"))
    assert any("annoncée sans fichier" in p for p in stations_publier.verifier(site_stations))
    del manifeste["cells"]
    with open(os.path.join(site_stations, "latest.json"), "w", encoding="utf-8") as out:
        json.dump(manifeste, out)
    assert stations_publier.verifier(site_stations) == ["latest.json : champ cells absent"]


def test_the_worker_is_assets_only_and_serves_exactly_the_site_files(tmp_path, site_stations):
    envoi = str(tmp_path / "envoi")
    dossier, nombre, octets = stations_publier.ranger(site_stations, envoi)
    assert os.path.basename(dossier) == "mawsim-stations"
    config = lire_json(os.path.join(dossier, "wrangler.json"))
    assert config["name"] == "mawsim-stations" and config["assets"] == {"directory": "./public"}
    assert "main" not in config and "scripts" not in config  # aucun code : une requête de fichier statique est gratuite
    publics = sorted(os.path.relpath(os.path.join(d, f), os.path.join(dossier, "public")).replace(os.sep, "/")
                     for d, _, fs in os.walk(os.path.join(dossier, "public")) for f in fs)
    site = stations_publier.fichiers(site_stations)
    assert publics == sorted(site + ["_headers"]) and nombre == len(site)
    for relatif in site:
        with open(os.path.join(site_stations, *relatif.split("/")), "rb") as a, open(os.path.join(dossier, "public", *relatif.split("/")), "rb") as b:
            assert a.read() == b.read()
    with open(os.path.join(dossier, "public", "_headers"), encoding="utf-8") as source:
        en_tetes = source.read()
    assert "max-age=300" in en_tetes and "/latest.json" in en_tetes and "max-age=60" in en_tetes


def test_publication_sends_the_one_worker_and_reports_a_failure(tmp_path, site_stations):
    envoyes = []
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e1"), deploy=lambda d: envoyes.append(os.path.basename(d)) or True) == 0
    assert envoyes == ["mawsim-stations"]
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e2"), deploy=lambda d: False) == 1


def test_a_refused_token_stops_publication_without_a_trace_of_the_account(tmp_path, site_stations, capsys):
    def refuse(dossier):
        raise publier.RefusAuthentification("mawsim-stations")
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e"), deploy=refuse) == 1
    sortie = capsys.readouterr().out
    assert "refuse le jeton" in sortie and "@" not in sortie


def test_a_dry_run_sends_nothing(tmp_path, site_stations):
    def jamais(dossier):
        raise AssertionError("envoi pendant un essai à blanc")
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e"), sans_envoi=True, deploy=jamais) == 0


def test_too_many_files_or_a_huge_file_send_nothing(tmp_path, site_stations, monkeypatch):
    monkeypatch.setattr(publier, "MARGE_FICHIERS", 10)
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e"), deploy=lambda d: True) == 1
    monkeypatch.undo()
    monkeypatch.setattr(publier, "LIMITE_OCTETS", 100)
    assert stations_publier.publier_stations(site_stations, str(tmp_path / "e"), deploy=lambda d: True) == 1


def test_the_biggest_foreseen_site_fits_the_worker_margin():
    # 7 000 stations (le monde entier d'une heure de pointe) : un fichier de série par station, une case par 5 degrés (2 592 au plus)
    assert 7000 + 2592 + 1 + 1 < publier.MARGE_FICHIERS


# ---------------------------------------------------------------------------------------------------------------------
# Entrée de l'index

def test_the_index_gets_a_stations_entry_when_the_worker_answers():
    index = {"layers": {"air": {"path": "a/{time}"}}}
    lues = []

    def lire_url(url):
        lues.append(url)
        return {"version": 1}
    publier.add_stations(index, None, "essai.workers.dev", lire_url)
    assert lues == ["https://mawsim-stations.essai.workers.dev/latest.json"]
    entree = index["layers"]["stations"]
    assert entree == {"kind": "stations", "base": "https://mawsim-stations.essai.workers.dev/", "latest": "latest.json",
                      "source": "Source : Deutscher Wetterdienst", "kept": True}
    assert index["layers"]["air"] == {"path": "a/{time}"}


def test_the_online_entry_is_carried_when_the_worker_is_silent_and_there_is_none_before_the_first_publication():
    def muet(url):
        raise OSError("hors ligne")
    en_ligne = {"layers": {"stations": {"kind": "stations", "base": "https://mawsim-stations.essai.workers.dev/", "kept": True}}}
    index = {"layers": {}}
    publier.add_stations(index, en_ligne, "essai.workers.dev", muet)
    assert index["layers"]["stations"] == en_ligne["layers"]["stations"]
    index = {"layers": {}}
    publier.add_stations(index, None, "essai.workers.dev", muet)
    assert "stations" not in index["layers"]


def test_an_old_app_reading_the_index_finds_nothing_new_in_the_tile_fields():
    index = {"version": 1, "layers": {}}
    publier.add_stations(index, None, "essai.workers.dev", lambda url: {})
    assert set(index) == {"version", "layers"}  # rien à la racine, rien dans les familles existantes : une entrée de plus seulement


# ---------------------------------------------------------------------------------------------------------------------
# Workflow et dépendances

def lire_workflow():
    import yaml
    with open(os.path.join(RACINE, ".github", "workflows", "stations.yml"), encoding="utf-8") as source:
        return yaml.safe_load(source)


def test_the_workflow_runs_twice_an_hour_apart_from_the_tile_workflow():
    flux = lire_workflow()
    cron = flux[True]["schedule"][0]["cron"]  # YAML lit "on" comme vrai
    assert cron == "22,52 * * * *"
    assert flux["concurrency"] == {"group": "stations", "cancel-in-progress": False}
    with open(os.path.join(RACINE, ".github", "workflows", "vent.yml"), encoding="utf-8") as source:
        assert "stations" not in source.read().split("concurrency:")[1].split("\n")[1]  # un autre groupe que celui de vent.yml


def test_the_workflow_only_runs_when_cloudflare_is_on_and_never_touches_pages():
    flux = lire_workflow()
    job = flux["jobs"]["stations"]
    assert job["if"] == "vars.CLOUDFLARE_ACTIF == 'oui'"
    texte = json.dumps(flux)
    assert "deploy-pages" not in texte and "upload-pages-artifact" not in texte and "pages" not in flux["permissions"]
    assert flux["permissions"] == {"contents": "read", "actions": "write"}


def test_the_workflow_keeps_the_state_before_publishing_and_publishes_only_the_stations_worker():
    etapes = lire_workflow()["jobs"]["stations"]["steps"]
    noms = [e.get("uses", "") + e.get("run", "") for e in etapes]
    sauver = next(i for i, e in enumerate(etapes) if e.get("uses", "").startswith("actions/cache/save"))
    publier_index = next(i for i, e in enumerate(etapes) if "stations_publier.py" in e.get("run", ""))
    decoder = next(i for i, e in enumerate(etapes) if "stations.py" in e.get("run", "") and "stations_publier" not in e.get("run", ""))
    assert decoder < sauver < publier_index
    assert not any("publier.py" in n.replace("stations_publier.py", "") for n in noms)  # jamais le passage des tuiles
    assert not any("prepare.py" in n for n in noms)
    checkout = next(e for e in etapes if e.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"] == {"persist-credentials": False}
    publication = etapes[publier_index]
    assert set(publication["env"]) == {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_SOUS_DOMAINE"}
    assert "::add-mask::" in publication["run"]


def test_the_workflow_cache_restores_the_most_recent_state():
    etapes = lire_workflow()["jobs"]["stations"]["steps"]
    restaurer = next(e for e in etapes if e.get("uses", "").startswith("actions/cache/restore"))
    sauver = next(e for e in etapes if e.get("uses", "").startswith("actions/cache/save"))
    assert restaurer["with"]["restore-keys"] == "stations-etat-" and sauver["with"]["key"].startswith("stations-etat-")
    assert restaurer["with"]["path"] == sauver["with"]["path"] == "stations-etat"


def test_the_stations_requirements_pin_the_decoder_without_weighing_down_the_tile_workflow():
    with open(os.path.join(RACINE, "requirements-stations.txt"), encoding="utf-8") as source:
        stations_txt = source.read()
    with open(os.path.join(RACINE, "requirements.txt"), encoding="utf-8") as source:
        tuiles_txt = source.read()
    assert "eccodes==" in stations_txt and "eccodes" not in tuiles_txt


def test_the_generated_folders_are_not_committed():
    with open(os.path.join(RACINE, ".gitignore"), encoding="utf-8") as source:
        lignes = source.read().split()
    assert {"stations-site/", "stations-etat/", "cloudflare-envoi-stations/"} <= set(lignes)


# ---------------------------------------------------------------------------------------------------------------------
# Catalogue

def test_the_catalogue_has_the_tunisian_network_with_its_names_and_positions():
    catalogue = stations_catalogue.charger()
    assert len(catalogue) > 5000
    for identifiant, nom, latitude, longitude in stations_catalogue.TUNISIE:
        assert catalogue[identifiant]["name"] == nom
        assert (catalogue[identifiant]["lat"], catalogue[identifiant]["lon"]) == (latitude, longitude)
    assert len(stations_catalogue.TUNISIE) == 28 and catalogue["60715"]["icao"] == "DTTA"
    for identifiant, valeur in catalogue.items():
        assert re.fullmatch(r"\d{5}", identifiant) and -90 <= valeur["lat"] <= 90 and -180 <= valeur["lon"] <= 180


def test_station_names_get_a_capital_initial_and_proper_names_are_left_alone():
    assert stations_catalogue.joli_nom("TENERIFE NORTE/CIUDA") == "Tenerife Norte/Ciuda"
    assert stations_catalogue.joli_nom("  ABU  DHABI INTER. AIR ") == "Abu Dhabi Inter. Air"
    assert stations_catalogue.joli_nom("Kélibia") == "Kélibia" and stations_catalogue.joli_nom("Gabès-Matmata") == "Gabès-Matmata"
    assert stations_catalogue.joli_nom(None) is None and stations_catalogue.joli_nom("") is None


def test_the_catalogue_is_built_from_the_noaa_station_list(tmp_path):
    csv_texte = "\n".join([
        '"USAF","WBAN","STATION NAME","CTRY","STATE","ICAO","LAT","LON","ELEV(M)","BEGIN","END"',
        '"607150","99999","CARTHAGE","TS","","DTTA","+36.851","+010.227","+0006.7","19430608","20261121"',
        '"123456","99999","STATION VIEILLE","XX","","","+10.000","+020.000","+0001.0","19430608","20120101"',  # plus active
        '"007018","99999","WXPOD 7018","","","","+00.000","+000.000","+7018.0","20110309","20261121"',        # position nulle
        '"06610","99999","COURT","XX","","","+10.000","+020.000","+0001.0","19430608","20261121"',           # indicatif de 5 chiffres : écarté
        '"036110","99999","DEUX LIGNES","GB","","","+51.000","+000.000","+0010.0","19430608","20201231"',
        '"036110","99999","DEUX LIGNES","GB","","EGXX","+51.500","+001.000","+0010.0","20210101","20261121"',  # la dernière fin de série gagne
    ])
    chemin = tmp_path / "isd.csv"
    chemin.write_text(csv_texte, encoding="utf-8")
    catalogue = stations_catalogue.construire(str(chemin), 2025)
    assert catalogue["60715"][0] == "Tunis-Carthage"  # le nom de l'INM remplace celui de NOAA
    assert catalogue["03611"] == ["Deux Lignes", 51.5, 1.0, 10, "EGXX"]
    assert "12345" not in catalogue and "00701" not in catalogue and "06610" not in catalogue
