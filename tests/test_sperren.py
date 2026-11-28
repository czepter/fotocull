"""Sperren, Sidecars und Merkliste unter gleichzeitigem Zugriff (Befunde der MCP-Pruefung)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fotocull import db, export, lock, server

BESTEHEND = """<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
 xmlns:xmp="http://ns.adobe.com/xap/1.0/" crs:Exposure2012="+0.75" xmp:Rating="1">
</rdf:Description></rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>"""


@pytest.fixture
def ui(shoot, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    monkeypatch.setattr(server, "state", server.State())
    client = TestClient(server.app)
    assert client.post("/api/shoot/open", json={"path": str(shoot)}).status_code == 200
    return client


# ------------------------------------------------------------------ Windows-Zweig (Befund 2)

def _windows_lock_module(monkeypatch):
    """``lock.py`` mit ``sys.platform == "win32"`` und einem ``msvcrt``, das auf flock sitzt."""
    import fcntl

    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK, fake.LK_UNLCK = 2, 0

    def locking(fd, mode, nbytes):
        if mode == fake.LK_UNLCK:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    fake.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(os, "pwrite", raising=False)       # gibt es unter Windows nicht
    spec = importlib.util.spec_from_file_location("fotocull._lock_win", lock.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(sys.platform == "win32", reason="ahmt msvcrt mit fcntl nach; auf Windows laufen die echten Sperrtests")
def test_windows_zweig_die_sperre_bleibt_loesbar_auch_wenn_die_auskunft_scheitert(tmp_path, monkeypatch):
    win = _windows_lock_module(monkeypatch)
    assert win._try_lock.__module__ == "fotocull._lock_win"
    path = tmp_path / "locks" / "x.lock"
    # Die Auskunft ist nur Beiwerk: schlaegt sie mit etwas anderem als OSError fehl
    # (AttributeError, wie os.pwrite unter Windows), haelt die Sperre trotzdem und laesst sich loesen.
    monkeypatch.setattr(os, "ftruncate", lambda *a: (_ for _ in ()).throw(AttributeError("pwrite")))
    first = win.FileLock(path, "belegt{halter}").acquire()
    assert first.fd is not None
    with pytest.raises(win.Busy):
        win.FileLock(path, "belegt{halter}").acquire()
    first.release()
    assert first.fd is None
    with win.FileLock(path, "belegt{halter}"):               # wieder frei
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="ahmt msvcrt mit fcntl nach; auf Windows laufen die echten Sperrtests")
def test_windows_zweig_schreibt_die_prozessnummer(tmp_path, monkeypatch):
    win = _windows_lock_module(monkeypatch)
    path = tmp_path / "l.lock"
    with win.FileLock(path, "x"):
        assert path.read_text() == str(os.getpid())


# ------------------------------------------------------------------ Ablage der Sperren (Befund 5)

def test_streunende_sperrdatei_stoert_das_umhaengen_nicht(shoot, tmp_path):
    """Frueher lag die Sperre im Zustandsverzeichnis: wer ein neues Shooting sperrte, legte es an,
    und ``db.adopt`` verweigerte danach ("hat schon einen Zustand")."""
    alt = tmp_path / "alt"
    (alt / "01 Trauung").mkdir(parents=True)
    con = db.connect(alt)
    con.execute("INSERT INTO image (rel_path, filename) VALUES ('01 Trauung/A.ARW', 'A.ARW')")
    con.commit()
    con.close()
    (db.state_dir(alt) / "shoot.txt").write_text(f"{alt}\n")
    kennung = db.shoot_id(alt)
    with lock.shoot_lock(shoot):                # sperren, bevor es einen Zustand gibt
        assert not db.state_dir(shoot).exists()
        assert db.adopt(shoot, kennung) == str(alt)
    assert db.db_path(shoot).is_file()


def test_oberflaeche_haengt_um_obwohl_gesperrt_wurde(ui, shoot, tmp_path):
    alt = tmp_path / "alt2"
    alt.mkdir()
    con = db.connect(alt)
    con.execute("INSERT INTO image (rel_path, filename) VALUES ('A.ARW', 'A.ARW')")
    con.commit()
    con.close()
    (db.state_dir(alt) / "shoot.txt").write_text(f"{alt}\n")
    import shutil
    shutil.rmtree(db.state_dir(shoot), ignore_errors=True)
    assert not db.state_dir(shoot).exists()
    reply = ui.post("/api/shoot/adopt", params={"shoot": str(shoot)}, json={"id": db.shoot_id(alt)})
    assert reply.status_code == 200, reply.text
    assert db.db_path(shoot).is_file()


# ------------------------------------------------------------------ Kurze Belegung (Befund 7)

def test_acquire_ueberbrueckt_eine_kurze_belegung(tmp_path):
    path = tmp_path / "locks" / "kurz.lock"
    holder = lock.FileLock(path, "belegt").acquire()
    threading.Timer(0.05, holder.release).start()           # z. B. der Test von ``is_held``
    started = time.monotonic()
    with lock.FileLock(path, "belegt"):
        pass
    assert time.monotonic() - started < lock.RETRY_SECONDS + 0.5


def test_acquire_meldet_busy_wenn_die_belegung_bleibt(tmp_path):
    path = tmp_path / "locks" / "lang.lock"
    with lock.FileLock(path, "belegt{halter}"):
        started = time.monotonic()
        with pytest.raises(lock.Busy, match=f"belegt \\(Prozess {os.getpid()}\\)"):
            lock.FileLock(path, "belegt{halter}").acquire()
        assert 0.1 <= time.monotonic() - started < 2


def test_is_held_stoert_kein_acquire(tmp_path):
    """Viele Abfragen und ein ``acquire`` gleichzeitig: nie ein Busy, solange niemand haelt."""
    path = tmp_path / "locks" / "probe.lock"
    lock.FileLock(path, "x").acquire().release()
    stop = threading.Event()

    def probe():
        while not stop.is_set():
            lock.is_held(path)

    threads = [threading.Thread(target=probe) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        for _ in range(40):
            with lock.FileLock(path, "x"):
                pass
    finally:
        stop.set()
        for t in threads:
            t.join()


# ------------------------------------------------------------------ Auftrag und Sperre (Befund 8)

def test_auftrag_gibt_die_sperre_frei_bevor_er_fertig_meldet(ui, shoot, monkeypatch):
    seen: list[str] = []
    real = lock.FileLock.release

    def spy(self):
        had = self.fd is not None
        if had:
            seen.append(next((j.state for j in server.state.jobs.values()), None))
        real(self)

    monkeypatch.setattr(lock.FileLock, "release", spy)
    job = ui.post("/api/jobs", params={"shoot": str(shoot)}, json={"stage": "prepare"}).json()
    deadline = time.monotonic() + 30
    while server.state.jobs[job["id"]].state == "läuft":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    # Wer "fertig" sieht, darf sofort neu starten.
    assert server.state.jobs[job["id"]].state == "fertig"
    assert seen and seen[0] == "läuft", seen          # beim Freigeben war noch nichts gemeldet
    assert not lock.is_held(lock.shoot_path(shoot))
    again = ui.post("/api/jobs", params={"shoot": str(shoot)}, json={"stage": "cluster"})
    assert again.status_code == 200
    while server.state.jobs[again.json()["id"]].state == "läuft":     # nicht ueber den Test hinaus
        assert time.monotonic() < deadline
        time.sleep(0.01)


# ------------------------------------------------------------------ Umhaengen und Zusammenfuehren (Befund 9)

def test_zusammenfuehren_und_umhaengen_brauchen_die_sperre(ui, shoot, tmp_path):
    with lock.shoot_lock(shoot):
        # dieselbe Datei, ein zweiter Halter: ein anderer Prozess saehe es genauso
        merge = ui.post("/api/shoot/merge", params={"shoot": str(shoot)}, json={"path": str(shoot / "01 Trauung")})
        adopt = ui.post("/api/shoot/adopt", params={"shoot": str(shoot)}, json={"id": "0" * 16})
    assert merge.status_code == 409 and "läuft schon" in merge.json()["detail"]
    assert adopt.status_code == 409
    # Frei: dieselben Anfragen erreichen ihre eigene Pruefung (400, nicht 409).
    assert ui.post("/api/shoot/adopt", params={"shoot": str(shoot)}, json={"id": "0" * 16}).status_code == 400


# ------------------------------------------------------------------ Arbeitsweise unter der Sperre (Befund 4)

def test_arbeitsweise_der_oberflaeche_braucht_die_sperre(ui, shoot):
    toml = shoot / "fotocull.toml"
    with lock.shoot_lock(shoot):
        reply = ui.post("/api/shoot/genre", params={"shoot": str(shoot)}, json={"genre": "portrait"})
    assert reply.status_code == 409
    assert not toml.exists()
    reply = ui.post("/api/shoot/genre", params={"shoot": str(shoot)}, json={"genre": "portrait"})
    assert reply.status_code == 200 and "portrait" in toml.read_text()


# ------------------------------------------------------------------ Sidecars (Befund 3)

def _decide(shoot: Path, names: list[str], tier: str = "highlight"):
    con = db.connect(shoot)
    for i, name in enumerate(names, start=1):
        cur = con.execute("INSERT INTO image (rel_path, filename) VALUES (?, ?)", (name, Path(name).name))
        con.execute("INSERT INTO decision (image_id, tier, source, rank) VALUES (?, ?, 'human', ?)",
                    (cur.lastrowid, tier, i))
    con.commit()
    return con


def test_leere_sidecar_wird_uebersprungen_und_nie_neu_angelegt(tmp_path):
    shoot = tmp_path / "s"
    shoot.mkdir()
    con = _decide(shoot, ["A.ARW", "B.ARW"])
    leer, gut = shoot / "A.xmp", shoot / "B.xmp"
    leer.write_text("")
    gut.write_text(BESTEHEND)
    result = export.run(shoot, con, dry_run=False)
    assert leer.read_text() == ""                               # unberuehrt
    assert [f for f, _ in result.skipped] == ["A.xmp"] and "leer" in result.skipped[0][1]
    assert result.merged == ["B.xmp"] and not result.written
    assert 'crs:Exposure2012="+0.75"' in gut.read_text() and 'xmp:Rating="5"' in gut.read_text()
    # kein Rest der Temp-Datei
    assert sorted(p.name for p in shoot.iterdir()) == ["A.xmp", "B.xmp"]


def test_unlesbare_sidecar_wird_gemeldet(tmp_path):
    shoot = tmp_path / "s"
    shoot.mkdir()
    con = _decide(shoot, ["A.ARW"])
    (shoot / "A.xmp").write_text("das ist kein xmp")
    result = export.run(shoot, con, dry_run=False)
    assert result.skipped and (shoot / "A.xmp").read_text() == "das ist kein xmp"


def test_schreiben_geht_ueber_eine_temp_datei_und_ersetzt_atomar(tmp_path, monkeypatch):
    shoot = tmp_path / "s"
    shoot.mkdir()
    con = _decide(shoot, ["A.ARW"])
    (shoot / "A.xmp").write_text(BESTEHEND)
    replaced = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (replaced.append((Path(a).parent, Path(b))), real(a, b))[1])
    export.run(shoot, con, dry_run=False)
    assert replaced == [(shoot, shoot / "A.xmp")]


def test_scheitert_das_schreiben_bleibt_die_alte_sidecar_ganz(tmp_path, monkeypatch):
    shoot = tmp_path / "s"
    shoot.mkdir()
    con = _decide(shoot, ["A.ARW"])
    (shoot / "A.xmp").write_text(BESTEHEND)

    def boom(a, b):
        raise OSError("Platte voll")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        export.run(shoot, con, dry_run=False)
    assert (shoot / "A.xmp").read_text() == BESTEHEND
    assert sorted(p.name for p in shoot.iterdir()) == ["A.xmp"]


def test_schreiben_braucht_die_sperre_der_probelauf_nicht(tmp_path):
    shoot = tmp_path / "s"
    shoot.mkdir()
    con = _decide(shoot, ["A.ARW"])
    with lock.shoot_lock(shoot):
        assert export.run(shoot, con, dry_run=True).written == ["A.xmp"]
        with pytest.raises(lock.Busy):
            export.run(shoot, con, dry_run=False)
    assert not (shoot / "A.xmp").exists()
    export.run(shoot, con, dry_run=False)
    assert (shoot / "A.xmp").exists()


def test_oberflaeche_exportiert_nicht_in_ein_laufendes_shooting(ui, shoot):
    with lock.shoot_lock(shoot):
        ok = ui.post("/api/export", params={"shoot": str(shoot)}, json={"dry_run": True})
        busy = ui.post("/api/export", params={"shoot": str(shoot)}, json={"dry_run": False})
    assert ok.status_code == 200 and busy.status_code == 409


# ------------------------------------------------------------------ Merkliste (Befund 10)

def test_merkliste_ueberlebt_gleichzeitige_schreiber(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    errors = []

    def touch(i: int):
        try:
            server.touch_recent(tmp_path / f"s{i}", f"s{i}", i)
        except Exception as exc:                      # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=touch, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(json.loads(server.RECENT.read_text())) == 12
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_unlesbare_merkliste_wird_nicht_auf_einen_eintrag_gekuerzt(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    kaputt = '[{"path": "/a", "name": "a"}, {"path": "/b", "na'
    server.RECENT.write_text(kaputt)
    server.touch_recent(tmp_path / "neu", "neu", 3)
    assert (tmp_path / "recent.json.kaputt").read_text() == kaputt        # nichts ging verloren
    assert [e["path"] for e in json.loads(server.RECENT.read_text())] == [str(tmp_path / "neu")]


def test_ein_kurzer_lesefehler_wird_einmal_wiederholt(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    server.RECENT.write_text('[{"path": "/a", "na')
    threading.Timer(0.02, lambda: server.RECENT.write_text(
        json.dumps([{"path": "/a", "name": "a"}]))).start()
    assert server.read_recent() == [{"path": "/a", "name": "a"}]
