"""Stufe 4 fuer die Hochzeit, lokal: Szenen, Quote je Phase, Establisher zuerst, MMR mit
hoechstens einem Bild je Szene, Folge nach Aufnahmezeit, Entscheidungen von Hand."""

from __future__ import annotations

import numpy as np
import pytest

from fotocull import config, select
from test_genres import add_image, cfg_for, con, one_series, unit  # noqa: F401


def zeit(h, m, s=0):
    return f"2026-07-12T{h:02d}:{m:02d}:{s:02d}"


def rows_at(*stamps, phase="01 Trauung"):
    return [{"id": i, "captured_at": t, "phase": phase} for i, t in enumerate(stamps, start=1)]


# ------------------------------------------------------------------ Szenen

def test_eine_grosse_luecke_beginnt_eine_neue_szene():
    cfg = config.load()
    cfg["scenes"]["adaptive"] = False
    rows = rows_at(zeit(14, 0), zeit(14, 1), zeit(14, 2), zeit(15, 30), zeit(15, 31))
    s = select.scenes(rows, cfg)
    assert s[1] == s[2] == s[3] and s[4] == s[5] and s[1] != s[4]


def test_adaptive_luecke_weitet_sich_beim_lockeren_tag():
    cfg = config.load()
    rows = rows_at(*[zeit(10 + i, 0) for i in range(6)])       # ein Bild je Stunde
    assert len(set(select.scenes(rows, cfg).values())) == 1     # 6 x Median = 6 h: eine Szene
    cfg["scenes"]["adaptive"] = False
    assert len(set(select.scenes(rows, cfg).values())) == 6


def test_zu_grosse_szene_wird_an_der_groessten_luecke_geteilt():
    cfg = config.load()
    cfg["scenes"].update(max_scene_size=4, adaptive=False, gap_minutes=600)
    stamps = [zeit(14, 0, i) for i in range(4)] + [zeit(14, 5, i) for i in range(4)]
    s = select.scenes(rows_at(*stamps), cfg)
    assert len(set(s.values())) == 2 and s[1] == s[4] and s[5] == s[8] and s[4] != s[5]


def test_bilder_ohne_zeit_bilden_je_eine_szene():
    s = select.scenes([{"id": 1, "captured_at": None}, {"id": 2, "captured_at": None}], config.load())
    assert s[1] != s[2]


# ------------------------------------------------------------------ Quoten

def test_quote_je_phase_nach_anteil_mindestens_eins():
    rows = ([{"phase": "A"}] * 60 + [{"phase": "B"}] * 30 + [{"phase": "C"}] * 9 + [{"phase": "D"}])
    q = select.phase_quotas(rows, 20)
    assert sum(q.values()) == 20 and q["A"] > q["B"] > q["C"] >= 1 and q["D"] >= 1
    assert select.phase_quotas(rows, 2) == {"A": 1, "B": 1}, "mehr Phasen als Highlights: die groessten"
    assert select.phase_quotas([], 5) == {} and select.phase_quotas(rows, 0) == {}


# ------------------------------------------------------- Highlights, gesamt

def szene(con, i, h, m, phase, emotion, role="anchor", vec=None, aesthetic=5.0):
    add_image(con, i, t=f"2026-07-12T{h:02d}:{m:02d}:%02d", sec=0, phase=phase,
              aesthetic=aesthetic, vec=vec)
    con.execute("INSERT INTO score (image_id, emotion, moment, composition, role, tags) "
                "VALUES (?, ?, 5, 5, ?, '[]')", (i, emotion, role))
    one_series(con, [i])


def wahl(con, shoot, genre="hochzeit", **kw):
    cfg = cfg_for(shoot, genre)
    kw.setdefault("highlights", 4)
    kw.setdefault("full", 6)
    select.run(shoot, con, cfg, **kw)
    return {r["image_id"]: (r["tier"], r["rank"], r["source"])
            for r in con.execute("SELECT * FROM decision")}


def test_hoechstens_ein_highlight_je_szene_und_eines_je_phase_mindestens(con, shoot):
    v = lambda *a: unit(*a)                      # noqa: E731
    # Phase 1: eine Szene (14:00..14:02) mit drei Bildern, zwei Szenen danach.
    szene(con, 1, 14, 0, "01 Trauung", 9, vec=v(1, 0, 0, 0))
    szene(con, 2, 14, 1, "01 Trauung", 8, vec=v(0, 1, 0, 0))
    szene(con, 3, 14, 2, "01 Trauung", 7, vec=v(0, 0, 1, 0))
    szene(con, 4, 16, 0, "01 Trauung", 6, vec=v(0, 0, 0, 1))
    # Phase 2: zwei Bilder, eine Szene.
    szene(con, 5, 19, 0, "02 Feier", 5, vec=v(1, 1, 0, 0))
    szene(con, 6, 19, 1, "02 Feier", 4, vec=v(0, 1, 1, 0))
    con.commit()
    d = wahl(con, shoot, highlights=3)
    hl = sorted(i for i, (t, *_r) in d.items() if t == "highlight")
    assert len(hl) == 3
    # Die Szene 14:00-14:02 stellt nur ein Bild (das beste: 1), 16:00 eines (4), und die
    # Feier (19:00, eine Szene) eines von 5 und 6 - nicht beide.
    assert hl[:2] == [1, 4] and len([i for i in hl if i in (5, 6)]) == 1


def test_jede_phase_beginnt_mit_ihrem_establisher(con, shoot):
    szene(con, 1, 14, 0, "01 Trauung", 9, role="anchor")
    szene(con, 2, 15, 0, "01 Trauung", 3, role="establisher")       # schwach bewertet, aber Establisher
    szene(con, 3, 16, 0, "01 Trauung", 8, role="anchor")
    szene(con, 4, 19, 0, "02 Feier", 9, role="anchor")
    szene(con, 5, 20, 0, "02 Feier", 2, role="establisher")
    con.commit()
    d = wahl(con, shoot, highlights=4)
    hl = {i for i, (t, *_r) in d.items() if t == "highlight"}
    assert {2, 5} <= hl, "der Establisher kommt trotz niedriger Wertung durch"
    # In der Folge steht er vorn in seiner Phase, auch wenn er spaeter aufgenommen wurde.
    rang = {i: r for i, (t, r, _s) in d.items() if t == "highlight"}
    assert rang[2] < rang[1] and rang[5] < rang[4]


def test_folge_ist_die_aufnahmezeit_phase_fuer_phase(con, shoot):
    szene(con, 1, 19, 0, "02 Feier", 9)
    szene(con, 2, 14, 0, "01 Trauung", 8)
    szene(con, 3, 14, 30, "01 Trauung", 7)
    szene(con, 4, 20, 0, "02 Feier", 6)
    con.commit()
    d = wahl(con, shoot, highlights=4)
    ordnung = [i for i, _ in sorted(((i, v[1]) for i, v in d.items() if v[0] == "highlight"), key=lambda t: t[1])]
    assert ordnung == [2, 3, 1, 4], "erst die Trauung, dann die Feier, je nach Uhrzeit"


def test_mmr_waehlt_innerhalb_der_quote_das_verschiedene(con, shoot):
    a, b = unit(1, 0, 0), unit(0, 1, 0)
    szene(con, 1, 14, 0, "01 Trauung", 9, vec=a)
    szene(con, 2, 16, 0, "01 Trauung", 8.9, vec=a)           # gleiches Motiv, andere Szene
    szene(con, 3, 18, 0, "01 Trauung", 4, vec=b)
    con.commit()
    d = wahl(con, shoot, highlights=2)
    hl = {i for i, (t, *_r) in d.items() if t == "highlight"}
    assert hl == {1, 3}, "die Dublette 2 verliert gegen das Verschiedene"


def test_entscheidung_von_hand_steht_fest_und_zaehlt_zur_quote(con, shoot):
    szene(con, 1, 14, 0, "01 Trauung", 9)
    szene(con, 2, 15, 0, "01 Trauung", 8)
    szene(con, 3, 19, 0, "02 Feier", 7)
    szene(con, 4, 20, 0, "02 Feier", 6)
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                "VALUES (4, 'highlight', 'human', 1, 'x')")
    con.commit()
    d = wahl(con, shoot, highlights=3)
    hl = {i for i, (t, *_r) in d.items() if t == "highlight"}
    assert 4 in hl and d[4][2] == "human"
    # Phase 2 hat ihre Quote mit dem Bild von Hand erfuellt: kein weiteres Bild von dort.
    assert 3 not in hl and len(hl) == 3 and {1, 2} <= hl


def test_rollenquote_hebt_details_in_grosse_quoten(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    for i in range(1, 7):
        szene(con, i, 14 + i, 0, "01 Trauung", 9 - i, role="anchor")
    for i in range(7, 13):
        szene(con, i, 14 + i, 0, "01 Trauung", 1, role="detail")        # schlecht bewertet
    con.commit()
    d = wahl(con, shoot, highlights=8)
    hl = {i for i, (t, *_r) in d.items() if t == "highlight"}
    details = {i for i in hl if i >= 7}
    assert len(hl) == 8 and details, "ohne die Rollenquote kaemen nur Anker durch"
    cfg["select"]["role_floor"] = 0.0
    con.execute("DELETE FROM decision")
    con.commit()
    select.run(shoot, con, cfg, highlights=8, full=6)
    hl0 = {r[0] for r in con.execute("SELECT image_id FROM decision WHERE tier = 'highlight'")}
    assert len({i for i in hl0 if i >= 7}) < len(details)


def test_lauf_ist_wiederholbar_und_laesst_menschen_in_ruhe(con, shoot):
    for i, (h, ph) in enumerate([(14, "01 Trauung"), (16, "01 Trauung"), (19, "02 Feier")], start=1):
        szene(con, i, h, 0, ph, 9 - i)
    con.commit()
    a = wahl(con, shoot, highlights=2)
    b = wahl(con, shoot, highlights=2)
    assert a == b


def hand(con, *ids, tier="highlight"):
    for n, i in enumerate(ids, start=1):
        con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                    "VALUES (?, ?, 'human', ?, 'x')", (i, tier, n))


def n_highlights(con):
    return con.execute("SELECT COUNT(*) FROM decision WHERE tier = 'highlight'").fetchone()[0]


def test_highlights_von_hand_ueberschreiten_nie_n(con, shoot):
    """N = 10, sieben von Hand in einer Phase: genau 10, nicht 17 und nicht 13."""
    for i in range(1, 9):                                          # Phase A: acht Bilder
        szene(con, i, 8 + i, 0, "01 Trauung", 9 - i % 5)
    for i in range(9, 15):                                         # Phase B
        szene(con, i, 15 + i - 9, 0, "02 Feier", 5)
    for i in range(15, 21):                                        # Phase C
        szene(con, i, 22 + (i - 15) % 2, i - 15, "03 Abend", 4)
    hand(con, 1, 2, 3, 4, 5, 6, 7)                                 # sieben in Phase A
    con.commit()
    d = wahl(con, shoot, highlights=10, full=12)
    assert n_highlights(con) == 10
    menschen = [i for i, (t, _r, src) in d.items() if t == "highlight" and src == "human"]
    assert len(menschen) == 7
    modell = [i for i, (t, _r, src) in d.items() if t == "highlight" and src == "model"]
    assert len(modell) == 3 and all(i >= 9 for i in modell), "den Rest holen die anderen Phasen"
    # Ein zweiter Lauf aendert nichts daran.
    wahl(con, shoot, highlights=10, full=12)
    assert n_highlights(con) == 10


def test_hand_highlights_ausserhalb_der_kandidaten_zaehlen_mit(con, shoot):
    for i in range(1, 7):
        szene(con, i, 14 + i, 0, "01 Trauung", 9 - i)
    # Ein Highlight von Hand fuer ein Bild, das nicht mehr zur Vorauswahl gehoert.
    add_image(con, 99, t="2026-07-12T10:00:%02d", sec=0, phase="01 Trauung")
    hand(con, 99)
    con.commit()
    wahl(con, shoot, highlights=4, full=6)
    assert n_highlights(con) == 4


def test_n_kleiner_als_die_hand_highlights_gibt_dem_modell_nichts(con, shoot):
    for i in range(1, 6):
        szene(con, i, 14 + i, 0, "01 Trauung", 9 - i)
    hand(con, 1, 2, 3)
    con.commit()
    wahl(con, shoot, highlights=2, full=4)
    assert n_highlights(con) == 3, "von Hand gesetzt bleibt gesetzt, das Modell fuegt nichts hinzu"


def test_szenen_entstehen_aus_allen_kandidaten_nicht_nur_den_besten(con, shoot, monkeypatch):
    """Dicht fotografiert ist eine Szene; nur aus zwei entfernten 'besten' gerechnet waere die
    Luecke gross und die Szene geteilt. Darum bekommen die Szenen die Zeiten aller Kandidaten."""
    cfg = config.load()
    cfg["scenes"]["adaptive"] = False
    rows = rows_at(*[zeit(14, m) for m in range(0, 40, 4)])               # alle vier Minuten
    assert select.scenes(rows, cfg)[1] == select.scenes(rows, cfg)[10]
    assert select.scenes([rows[0], rows[-1]], cfg)[1] != select.scenes([rows[0], rows[-1]], cfg)[10]

    gesehen = []
    echt = select.scenes
    monkeypatch.setattr(select, "scenes", lambda rows, cfg: (gesehen.append(len(rows)), echt(rows, cfg))[1])
    for i in range(1, 13):
        szene(con, i, 14, i * 2, "01 Trauung", 12 - i)
    con.commit()
    cfg2 = cfg_for(shoot, "hochzeit")
    cfg2["select"]["candidates"] = 3                      # nur die drei besten gehen in die Wahl
    select.run(shoot, con, cfg2, highlights=2, full=4)
    assert gesehen and gesehen[0] >= 12, "die Szenen sehen alle zwoelf Bilder, nicht nur drei"


def test_rollenquote_hat_mindestens_eines_wo_material_ist(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    for i in range(1, 9):
        szene(con, i, 14 + i, 0, "01 Trauung", 9 - i, role="anchor")
    szene(con, 9, 23, 0, "01 Trauung", 1, role="detail")             # ein einziges, schwaches Detail
    con.commit()
    d = wahl(con, shoot, highlights=4, full=6)
    assert d[9][0] == "highlight", "ein Detail in 9 Bildern rundet nicht auf null"


def test_ein_bild_das_aus_der_vorauswahl_faellt_behaelt_kein_altes_highlight(con, shoot):
    for i in range(1, 5):
        szene(con, i, 14 + i, 0, "01 Trauung", 9 - i)
    con.commit()
    d = wahl(con, shoot, highlights=3, full=4)
    weg = next(i for i, (t, *_r) in d.items() if t == "highlight")
    con.execute("DELETE FROM cluster_member WHERE image_id = ?", (weg,))
    con.execute("DELETE FROM cluster WHERE representative = ?", (weg,))
    con.commit()
    wahl(con, shoot, highlights=3, full=4)
    row = con.execute("SELECT * FROM decision WHERE image_id = ?", (weg,)).fetchone()
    assert row is None, "kein stehengebliebenes Modell-Highlight"
    # Eine Entscheidung von Hand an einem solchen Bild bleibt dagegen.
    hand(con, weg, tier="full")
    con.commit()
    wahl(con, shoot, highlights=3, full=4)
    assert con.execute("SELECT source FROM decision WHERE image_id = ?", (weg,)).fetchone()[0] == "human"
