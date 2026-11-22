"""Essais sans réseau des décodeurs SYNOP du DWD (synop_bufr.py : BUFR ; synop_tac.py : bulletins en clair).

Les fichiers de donnees_synop/ sont des messages réels du dossier des données ouvertes du DWD (relevés du 22 novembre 2026,
12 h UTC, "Source : Deutscher Wetterdienst", CC BY 4.0), enregistrés tels quels avec leur en-tête de transmission. Les cas
abîmés sont fabriqués ici en altérant ces messages réels (coupure, longueur fausse, faux "BUFR", bits changés)."""
import datetime as dt
import os

import pytest

import synop_bufr
import synop_tac

pytest.importorskip("eccodes")  # sans ecCodes, seuls les essais du clair tourneraient : on le dit plutôt que de les mêler
DONNEES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "donnees_synop")
H12 = dt.datetime(2026, 11, 22, 12, 0, tzinfo=dt.timezone.utc)
RECEPTION = dt.datetime(2026, 11, 22, 12, 20, tzinfo=dt.timezone.utc)


def donnees(nom, mode="rb"):
    with open(os.path.join(DONNEES, nom), mode) as source:
        return source.read()


def clair(nom="clair_exemple.txt"):
    return donnees(nom).decode("latin-1")


def un(releves, identifiant):
    found = [r for r in releves if r["id"] == identifiant]
    assert len(found) == 1, f"{identifiant} : {len(found)} relevés"
    return found[0]


# ---------------------------------------------------------------------------------------------------------------------
# BUFR : découpe

def test_a_file_is_split_into_its_messages_with_their_bulletin_headings():
    data = donnees("bufr_abu.bin") + donnees("bufr_multi.bin")
    messages, ecartes = synop_bufr.split_messages(data)
    assert ecartes == 0
    assert [entete for _, entete in messages] == [("ISMD10", "OMAA", "221200", None), ("ISMN23", "LFPW", "221200", None)]
    assert all(raw[:4] == b"BUFR" and raw[-4:] == b"7777" for raw, _ in messages)


def test_a_correction_bulletin_keeps_its_marker():
    messages, _ = synop_bufr.split_messages(donnees("bufr_concordia.bin"))
    assert messages[0][1] == ("ISMK02", "LIIB", "221200", "RRA")


def test_a_truncated_message_is_set_aside_without_losing_its_neighbours():
    abu, multi = donnees("bufr_abu.bin"), donnees("bufr_multi.bin")
    messages, ecartes = synop_bufr.split_messages(abu[:-30] + multi)
    # le message coupé déclare une longueur qui engloberait le suivant : sa fin n'est pas "7777", il est écarté, et le
    # suivant (retrouvé après lui) est lu
    assert ecartes == 1
    assert len(messages) == 1 and messages[0][1][1] == "LFPW"


def test_a_false_bufr_marker_inside_the_data_is_not_a_message():
    # Cas vu dans un vrai fichier du DWD : "BUFR" suivi d'une longueur absurde (855 306) et d'une édition 12 au milieu des données.
    faux = b"BUFR" + (855306).to_bytes(3, "big") + bytes([12]) + b"\x00" * 20
    data = donnees("bufr_abu.bin") + faux + donnees("bufr_ile_yeu.bin")
    messages, ecartes = synop_bufr.split_messages(data)
    assert ecartes == 1
    assert [entete[1] for _, entete in messages] == ["OMAA", "LFPW"]


def test_garbage_and_empty_files_give_nothing_and_do_not_raise():
    for data in (b"", b"\x00" * 500, b"BUFR", b"BUFR\x00\x00\x10\x04", os.urandom(2000)):
        releves, bilan = synop_bufr.decode_file(data)
        assert releves == [] and bilan["messages"] == 0


# ---------------------------------------------------------------------------------------------------------------------
# BUFR : décodage de messages réels

def test_abu_dhabi_template_307080_is_decoded_to_the_published_units():
    releves, bilan = synop_bufr.decode_file(donnees("bufr_abu.bin"))
    assert bilan["releves"] == 1 and bilan["illisibles"] == 0
    r = un(releves, "41217")
    assert r["name"] == "ABU DHABI INTER. AIR" and r["lat"] == 24.4333 and r["lon"] == 54.65 and r["elev"] == 16
    assert r["time"] == H12 and r["src"] == "b" and r["bulletin"] == ("ISMD10", "OMAA", "221200", None)
    assert r["t"] == pytest.approx(28.9, abs=0.05) and r["td"] == pytest.approx(18.9, abs=0.05)   # 302,05 K et 292,05 K
    assert r["slp"] == pytest.approx(1015.1, abs=0.05) and r["sp"] == pytest.approx(1012.3, abs=0.05)  # 101510 Pa, 101230 Pa
    assert r["ws"] == pytest.approx(5.1, abs=0.05) and r["wd"] == 300
    assert r["cc"] == 3  # 38 % : trois huitièmes
    assert r["vis"] == 10000
    assert r["pr"] == 0.0 and r["prp"] == 1  # 0,0 mm en une heure
    assert r["ww"] is None  # 508 : "aucun phénomène, temps omis", pas un temps présent
    assert r["rh"] is None and r["wg"] is None and r["dp3"] is None  # absents du message : vides, jamais inventés


def test_the_automatic_station_template_307096_gives_the_hourly_gust_and_the_shortest_rain():
    r = un(synop_bufr.decode_file(donnees("bufr_ile_yeu.bin"))[0], "07300")
    assert r["name"] == "L ILE D YEU" and r["elev"] == 32
    assert r["t"] == pytest.approx(14.2, abs=0.05)
    assert r["ws"] == pytest.approx(11.3, abs=0.05) and r["wd"] == 290
    # deux rafales dans le message : 16,4 m/s sur 10 minutes et 18,5 m/s sur 60 minutes : on garde la plus longue, de 60 minutes
    assert r["wg"] == pytest.approx(18.5, abs=0.05) and r["wgp"] == 60
    # cumuls de 1, 3, 6, 12 et 24 h : 0,0 ; 0,0 ; traces ; 9,3 ; 17,8 : on garde le plus court
    assert r["pr"] == 0.0 and r["prp"] == 1


def test_a_high_altitude_station_has_station_pressure_but_no_sea_level_pressure():
    r = un(synop_bufr.decode_file(donnees("bufr_concordia.bin"))[0], "89625")
    assert r["name"] == "CONCORDIA" and r["lat"] == -75.1016 and r["lon"] == 123.4119 and r["elev"] == 3233
    assert r["sp"] == pytest.approx(652.3, abs=0.05) and r["slp"] is None
    assert r["t"] == pytest.approx(-35.6, abs=0.05) and r["rh"] == 66
    assert r["ws"] == pytest.approx(3.1, abs=0.05) and r["wd"] == 170


def test_a_message_with_several_uncompressed_subsets_gives_one_report_per_station():
    releves, bilan = synop_bufr.decode_file(donnees("bufr_multi.bin"))
    assert bilan["messages"] == 1 and bilan["releves"] == 3
    assert sorted(r["name"] for r in releves) == ["CHAMBERY-AIX", "GRENOBLE-ST GEOIRS", "LYON-BRON"]
    temperatures = {r["name"]: r["t"] for r in releves}
    assert temperatures == {"CHAMBERY-AIX": pytest.approx(11.3, abs=0.05), "LYON-BRON": pytest.approx(13.3, abs=0.05),
                            "GRENOBLE-ST GEOIRS": pytest.approx(11.1, abs=0.05)}
    assert len({r["id"] for r in releves}) == 3  # des stations différentes, pas trois fois la première


def test_a_compressed_message_gives_each_subset_its_own_values():
    releves, bilan = synop_bufr.decode_file(donnees("bufr_comprime.bin"))
    assert bilan["releves"] == len(releves) >= 15
    first = un(releves, "37609")
    assert first["name"] == "ASHOTSK" and first["lat"] == 41.0243 and first["t"] == pytest.approx(1.5, abs=0.05)
    assert len({r["id"] for r in releves}) == len(releves)  # un bloc commun (37) mais des numéros de station distincts
    assert len({r["t"] for r in releves}) > 5  # des valeurs distinctes, pas le premier sous-ensemble répété


def test_a_north_wind_written_as_zero_is_published_as_360_and_a_calm_one_has_no_direction():
    base = {"year": 2026, "month": 11, "day": 22, "hour": 12, "blockNumber": 7, "stationNumber": 1, "windSpeed": 4.0, "windDirection": 0}
    assert synop_bufr._assembler(dict(base), [], [])["wd"] == 360
    calme = dict(base, windSpeed=0.0)
    assert synop_bufr._assembler(calme, [], [])["wd"] is None and synop_bufr._assembler(calme, [], [])["ws"] == 0.0


def test_cloud_cover_percentages_become_oktas_and_seven_is_not_eight():
    def oktas(pct):
        return synop_bufr._assembler({"year": 2026, "month": 11, "day": 22, "hour": 12, "blockNumber": 7, "stationNumber": 1,
                                      "airTemperature": 280.0, "cloudCoverTotal": pct}, [], [])["cc"]
    assert [oktas(p) for p in (0, 13, 25, 38, 50, 63, 75, 88, 94, 100, 113)] == [0, 1, 2, 3, 4, 5, 6, 7, 7, 8, 9]


def test_values_outside_physical_bounds_are_dropped_and_counted():
    r = synop_bufr._assembler({"year": 2026, "month": 11, "day": 22, "hour": 12, "blockNumber": 7, "stationNumber": 1,
                               "airTemperature": 400.0, "pressureReducedToMeanSeaLevel": 20000.0, "windSpeed": 300.0,
                               "relativeHumidity": 55}, [], [])
    assert r["t"] is None and r["slp"] is None and r["ws"] is None and r["rh"] == 55
    assert r["ecarts"] == {"t": 1, "slp": 1, "ws": 1}


def test_a_subset_without_station_number_or_time_gives_no_report():
    assert synop_bufr._assembler({"year": 2026, "month": 11, "day": 22, "hour": 12, "airTemperature": 280.0}, [], []) is None
    assert synop_bufr._assembler({"blockNumber": 7, "stationNumber": 1, "airTemperature": 280.0}, [], []) is None
    assert synop_bufr._assembler({"year": 2026, "month": 2, "day": 31, "hour": 12, "blockNumber": 7, "stationNumber": 1}, [], []) is None


def test_a_station_known_only_by_its_wigos_identifier_gets_a_stable_id():
    r = synop_bufr._assembler({"year": 2026, "month": 11, "day": 22, "hour": 12, "airTemperature": 280.0, "wigosIdentifierSeries": 0,
                               "wigosIssuerOfIdentifier": 20000, "wigosIssueNumber": 0, "wigosLocalIdentifierCharacter": "ABC12"}, [], [])
    assert r["id"] == "0-20000-0-ABC12"


# ---------------------------------------------------------------------------------------------------------------------
# BUFR : messages abîmés

def test_a_message_with_flipped_bits_never_raises_and_never_publishes_an_impossible_value():
    framed = donnees("bufr_abu.bin")
    start = framed.index(b"BUFR")
    rng = __import__("random").Random(1)
    for _ in range(120):
        data = bytearray(framed)
        for _ in range(rng.choice((1, 3, 8))):
            data[rng.randrange(start + 8, len(framed) - 4)] ^= 1 << rng.randrange(8)  # ni l'entête ni "7777" : le cas du bruit de ligne
        releves, bilan = synop_bufr.decode_file(bytes(data))
        assert bilan["illisibles"] + bilan["releves"] <= bilan["messages"] + 1
        for r in releves:
            for champ, (bas, haut) in synop_bufr.BORNES.items():
                assert r[champ] is None or bas <= r[champ] <= haut, (champ, r[champ])


def test_a_damaged_message_between_two_good_ones_does_not_stop_the_file():
    bon1, bon2 = donnees("bufr_abu.bin"), donnees("bufr_ile_yeu.bin")
    abime = bytearray(donnees("bufr_concordia.bin"))
    start = abime.index(b"BUFR")
    for position in range(start + 30, start + 90):  # toute la section des données est brouillée
        abime[position] = 0xFF
    releves, bilan = synop_bufr.decode_file(bon1 + bytes(abime) + bon2)
    assert {"41217", "07300"} <= {r["id"] for r in releves}
    assert bilan["messages"] == 3


# ---------------------------------------------------------------------------------------------------------------------
# Bulletins en clair

def test_the_tunisian_bulletin_is_decoded_from_the_text_alone():
    releves, bilan = synop_tac.decode_text(clair(), RECEPTION)
    r = un(releves, "60715")
    assert r["time"] == H12 and r["src"] == "c" and r["bulletin"] == ("SMTS01", "DTTA", "221200", None)
    assert r["t"] == 28.1 and r["td"] == 7.4 and r["slp"] == 1016.6 and r["sp"] == 1015.3
    assert r["dp3"] == -1.0  # 56010 : pression en baisse (a = 6), 1,0 hPa en trois heures
    assert r["ws"] == pytest.approx(18 * 0.514444) and r["wd"] == 270  # indicateur 4 : nœuds
    assert r["cc"] == 2 and r["vis"] == 10000.0
    assert r["pr"] == 0.0 and r["prp"] == 6
    assert r["wg"] == pytest.approx(34 * 0.514444) and r["wgp"] == 60  # 911 34 (dernière heure) l'emporte sur 910 33 (dix minutes)
    assert r["name"] is None and r["lat"] is None  # un bulletin n'a ni nom ni position : le catalogue les donne
    assert r["raw"].startswith("AAXX 22124 60715 12560 22718")


def test_a_bulletin_in_metres_per_second_and_an_isobaric_height_group():
    releves, _ = synop_tac.decode_text(clair(), RECEPTION)
    slovaque = un(releves, "11812")
    assert slovaque["ws"] == 3.0 and slovaque["wd"] == 70  # indicateur 1 : mètres par seconde
    assert slovaque["slp"] is None  # 42712 : 4a3hhh (925 hPa, 712 m), pas une pression marine de 1027,1
    assert slovaque["sp"] == 940.8 and slovaque["t"] == 2.9 and slovaque["td"] == -0.2
    variable = un(releves, "11813")
    assert variable["ws"] == 2.0 and variable["wd"] is None  # dd = 99 : vent variable
    assert variable["slp"] == 1010.1
    malgache = un(releves, "67295")
    assert malgache["slp"] is None and malgache["sp"] == 935.6  # 48538 : hauteur du 850 hPa


def test_the_shortest_rain_duration_wins_and_the_third_section_is_read():
    r = un(synop_tac.decode_text(clair(), RECEPTION)[0], "16597")
    assert r["pr"] == 0.0 and r["prp"] == 3  # 60001 (0 mm, 6 h) en section 1 et 60007 (0 mm, 3 h) en section 3 : on garde 3 h
    assert r["wg"] == pytest.approx(22 * 0.514444) and r["wgp"] == 60  # 91122 ; 91212 est une autre durée, laissée


def test_a_bulletin_without_wind_indicator_keeps_the_pressure_but_never_guesses_a_wind_unit():
    releves, _ = synop_tac.decode_text(clair(), RECEPTION)
    r = un(releves, "89767")
    assert r["sp"] == 969.6 and r["ws"] is None and r["wd"] is None


def test_nil_messages_give_no_report_and_are_counted():
    releves, bilan = synop_tac.decode_text(clair(), RECEPTION)
    assert bilan["nil"] == 1  # le bulletin "NIL" seul de la fin du fichier
    texte = "0000001\n1\nSMTS01 DTTA 221200\nAAXX 22124\n60780 NIL=\n"
    releves, bilan = synop_tac.decode_text(texte, RECEPTION)
    assert releves == [] and bilan["nil"] == 1


def test_el_borma_nil_followed_by_a_stray_group_is_not_read_as_a_wind():
    # Cas réel relevé chez OGIMET par le couloir C5 : "60780 NIL 0000023201" avait donné un vent de 23 201 m/s.
    texte = "AAXX 21154\n60780 NIL 0000023201=\n"
    releves, bilan = synop_tac.decode_text(texte, dt.datetime(2026, 11, 21, 16, tzinfo=dt.timezone.utc))
    assert releves == [] and bilan["nil"] == 1


def test_the_month_and_year_come_from_the_reception_time():
    texte = "AAXX 31124\n60715 12560 22718 10281 20074 30153 40166=\n"
    releves, _ = synop_tac.decode_text(texte, dt.datetime(2026, 11, 1, 0, 10, tzinfo=dt.timezone.utc))
    assert releves[0]["time"] == dt.datetime(2026, 10, 31, 12, tzinfo=dt.timezone.utc)  # le 31 d'un message reçu le 1er novembre : octobre
    assert synop_tac.decode_text(texte, dt.datetime(2026, 12, 1, 0, 10, tzinfo=dt.timezone.utc))[0] == []  # le 31 novembre n'existe pas : rien d'inventé
    releves, _ = synop_tac.decode_text("AAXX 01124\n60715 12560 22718 10281 20074 30153 40166=\n", dt.datetime(2027, 1, 1, 0, 10, tzinfo=dt.timezone.utc))
    assert releves[0]["time"] == dt.datetime(2027, 1, 1, 12, tzinfo=dt.timezone.utc)
    releves, _ = synop_tac.decode_text("AAXX 31234\n60715 12560 22718 10281 20074 30153 40166=\n", dt.datetime(2027, 1, 1, 0, 10, tzinfo=dt.timezone.utc))
    assert releves[0]["time"] == dt.datetime(2026, 12, 31, 23, tzinfo=dt.timezone.utc)  # reçu après minuit : le mois d'avant


def test_a_damaged_group_loses_only_itself():
    texte = "AAXX 22124\n60715 12560 22718 10281 2ABCD 30153 40166 56010=\n"
    r = synop_tac.decode_text(texte, RECEPTION)[0][0]
    assert r["t"] == 28.1 and r["td"] is None and r["sp"] == 1015.3 and r["slp"] == 1016.6 and r["dp3"] == -1.0


def test_a_truncated_message_gives_no_report_and_spares_its_neighbours():
    texte = "AAXX 22124\n60714 12568 42728 10248=\n60715 12560 227=\n60720 12960 02510 10272 20109=\n"
    releves, bilan = synop_tac.decode_text(texte, RECEPTION)
    assert sorted(r["id"] for r in releves) == ["60714", "60720"] and bilan["illisibles"] == 1


def test_a_buoy_or_ship_message_with_a_position_group_is_not_taken_for_a_station():
    texte = "BBXX\n44080 22121 99392 70765 46/// /0402 10121 40224=\n"
    assert synop_tac.decode_text(texte, RECEPTION)[0] == []
    # le même, étiqueté par erreur AAXX : le groupe de position (99...) n'est pas un groupe iRiXhVV, pas de relevé inventé
    texte = "AAXX 22121\n44080 99392 70765 46/// /0402 10121 40224=\n"
    assert synop_tac.decode_text(texte, RECEPTION)[0] == []


def test_a_wind_direction_beyond_36_is_kept_out_but_the_speed_is_read():
    r = synop_tac.decode_text("AAXX 22121\n60715 12560 25012 10281=\n", RECEPTION)[0][0]
    assert r["ws"] == 12.0 and r["wd"] is None  # dd = 50 : abîmé


def test_garbage_empty_and_binary_text_give_nothing_and_do_not_raise():
    for texte in ("", "\x00\x01\x03", "AAXX", "AAXX 22124", "AAXX 99999\n60715 12560 22718=", os.urandom(4000).decode("latin-1")):
        releves, bilan = synop_tac.decode_text(texte, RECEPTION)
        assert isinstance(releves, list)


def test_visibility_codes_follow_table_4377():
    assert [synop_tac.visibilite(c) for c in ("00", "01", "50", "60", "80", "81", "88", "89", "90", "93", "94", "97", "99", "//", "55")] == \
        [50.0, 100.0, 5000.0, 10000.0, 30000.0, 35000.0, 70000.0, 75000.0, 25.0, 500.0, 1000.0, 10000.0, 50000.0, None, None]


def test_rain_groups_follow_table_4019():
    one = []
    synop_tac._pluie("69905", one)   # RRR = 990 : traces, tR = 5 : une heure
    synop_tac._pluie("69934", one)   # RRR = 993 : 0,3 mm, tR = 4 : 24 heures
    synop_tac._pluie("60124", one)   # RRR = 012 : 12 mm, 24 h
    synop_tac._pluie("6///1", one)   # illisible
    synop_tac._pluie("60123", one)   # tR = 3 : 18 heures
    assert one == [(1, 0.0, True), (24, 0.3, False), (24, 12.0, False), (18, 12.0, False)]


def test_the_bulletin_reader_ignores_the_transmission_lines_and_reads_every_bulletin():
    found = synop_tac.bulletins(clair())
    assert [entete[:2] for entete, _ in found] == [("SMTS01", "DTTA"), ("SMSQ01", "LZIB"), ("SMMZ01", "FQMA"), ("SMML01", "LMMM"),
                                                  ("SMAA17", "LFVW"), ("SIBZ36", "SBBR")]
    assert all("\x01" not in body and "0000" not in body.split("\n")[0] for _, body in found)


def test_traces_of_rain_are_published_as_minus_one_tenth_by_both_decoders():
    base = {"year": 2026, "month": 11, "day": 22, "hour": 12, "blockNumber": 7, "stationNumber": 1, "airTemperature": 280.0}
    bufr = synop_bufr._assembler(dict(base), [], [(60, -0.1), (180, 0.4)])
    assert bufr["pr"] == -0.1 and bufr["prp"] == 1  # le cumul le plus court : traces
    clair = synop_tac.decode_text("AAXX 22124\n60715 12560 22718 10281 20074 30153 40166 69905=\n", RECEPTION)[0][0]
    assert clair["pr"] == -0.1 and clair["prp"] == 1  # 6 990 5 : traces en une heure
    clair = synop_tac.decode_text("AAXX 22124\n60715 12560 22718 10281 20074 30153 40166 69937=\n", RECEPTION)[0][0]
    assert clair["pr"] == 0.3 and clair["prp"] == 3  # 6 993 7 : 0,3 mm en trois heures


def test_present_weather_is_published_as_a_ww_code_whatever_the_station_kind():
    assert [synop_bufr._present(v) for v in (None, 0, 61, 99, 100, 101, 130, 149, 150, 163, 199, 200, 508, 509)] == \
        [None, 0, 61, 99, 0, None, None, None, 50, 63, 99, None, None, None]


def test_values_that_cannot_exist_are_dropped_by_both_decoders():
    # Trois erreurs de la source relevées le 22 novembre 2026 : vent de 97 m/s, cumul de 604 mm en 12 h, variation de pression de -30 hPa en 3 h.
    base = {"year": 2026, "month": 11, "day": 22, "hour": 12, "blockNumber": 7, "stationNumber": 1, "airTemperature": 280.0}
    r = synop_bufr._assembler({**base, "windSpeed": 97.0, "windDirection": 290, "3HourPressureChange": -3000.0}, [], [(720, 604.0)])
    assert r["ws"] is None and r["wd"] is None and r["pr"] is None and r["dp3"] is None
    assert r["ecarts"] == {"ws": 1, "dp3": 1, "pr": 1}
    clair = synop_tac.decode_text("AAXX 22124\n60715 12560 22918 10281 20074 30153 40166 58300 66042=\n", RECEPTION)[0][0]
    assert clair["dp3"] is None and clair["slp"] == 1016.6  # 58300 : -30,0 hPa
    clair = synop_tac.decode_text("AAXX 22121\n60715 12560 22997 10281=\n", RECEPTION)[0][0]
    assert clair["ws"] is None and clair["wd"] is None and clair["t"] == 28.1  # 97 m/s : le vent est écarté, le reste est gardé
