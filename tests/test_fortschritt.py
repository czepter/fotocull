"""Der Fortschritt der Installation: Schrittnummern, Zaehler ohne Rueckschritt, keine erfundene
Summe fuer die Pakete, die Pruefen-Zeile, Gewichte ueber alle Durchgaenge und der Hinweis bei Stille."""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

from conftest import make_exe
from fotocull import installer, measure, runtime, server
from fotocull.fortschritt import Frame
from test_plattformen import pretend


class Uhr:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def frame(steps=("runtime", "packages", "check", "weights"), **kw):
    uhr = kw.pop("clock", None) or Uhr()
    out: list[dict] = []
    return Frame(out.append, list(steps), clock=uhr, **kw), out, uhr


# ------------------------------------------------------------ Schritte und Zaehler

def test_schritte_sind_nummeriert_und_gehen_nie_zurueck():
    f, out, _ = frame(plan_mb=11000)
    f({"step": "runtime", "label": "Laufzeit laden: uv", "done": 1, "total": 17, "unit": "MB"})
    f({"step": "packages", "label": "Pakete installieren"})
    f({"step": "check", "label": runtime.CHECK_LABEL})
    f({"step": "packages", "label": "Nachzuegler"})              # ein frueherer Schritt bleibt im aktuellen
    f({"step": "weights", "label": "Gewichte: tonal"})
    assert [(e["n"], e["of"], e["title"]) for e in out] == [
        (1, 4, "Laufzeit"), (2, 4, "Pakete"), (3, 4, "Prüfen"), (3, 4, "Prüfen"), (4, 4, "Gewichte")]
    assert all(e["plan_mb"] == 11000 for e in out)


def test_ohne_neue_laufzeit_gibt_es_nur_den_schritt_gewichte():
    f, out, _ = frame(steps=["weights"])
    f({"step": "weights", "label": "Gewichte: tonal", "done": 0, "total": 5, "unit": "MB"})
    assert (out[0]["n"], out[0]["of"]) == (1, 1)


def test_zaehler_geht_im_schritt_nie_zurueck_und_eine_neue_phase_zaehlt_oben_drauf():
    f, out, _ = frame()
    for done in (1, 8, 17.1, 17.1):                              # uv: echte Bytes gegen echte Content-Length
        f({"step": "runtime", "label": "uv", "done": done, "total": 17.1, "unit": "MB", "phase": "uv"})
    for done in (0, 20, 15, 40):                                 # Python beginnt bei 0, ein Wert faellt zurueck
        f({"step": "runtime", "label": "Python", "done": done, "total": None, "unit": "MB", "phase": "python"})
    f({"step": "runtime", "label": "CUDA prüfen", "done": 0, "total": None})
    dones = [e["done"] for e in out]
    assert dones == sorted(dones), dones
    assert dones[3] == pytest.approx(17.1) and dones[-2] == pytest.approx(17.1 + 40)
    assert out[-1]["done"] == pytest.approx(57.1) and out[-1]["unit"] == "MB"   # bleibt stehen, verschwindet nicht
    assert out[4]["total"] is None                                # ab Python keine Summe mehr


def test_ein_neuer_schritt_beginnt_seinen_zaehler_neu():
    f, out, _ = frame()
    f({"step": "runtime", "label": "a", "done": 50, "unit": "MB"})
    f({"step": "packages", "label": "b", "done": 3, "unit": "MB"})
    assert out[-1]["done"] == 3


# ------------------------------------------------------------ Pakete: keine erfundene Summe

def _uv_attrappe(tmp_path, cache):
    """Ein Programm, das sich wie uv ohne Terminal verhaelt: Zeilen, und der Cache waechst."""
    return make_exe(tmp_path / "fakeuv", f'''
import pathlib, sys, time
cache = pathlib.Path({str(cache)!r})
def zeile(t): print(t, flush=True)
zeile("Resolved 89 packages in 628ms")
zeile("Downloading torch (64.2MiB)")
zeile("Downloading sympy (6.0MiB)")
(cache / "a").write_bytes(b"x" * 3_000_000); time.sleep(1.0)
zeile(" Downloaded sympy")
(cache / "b").write_bytes(b"x" * 3_000_000); time.sleep(1.0)
zeile(" Downloaded torch")
zeile("Prepared 89 packages in 12s")
zeile("Installed 89 packages in 428ms")
''')


def test_pakete_melden_nie_eine_summe_und_der_zaehler_ist_der_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "alt").write_bytes(b"x" * 9_000_000)               # lag schon da: zaehlt nicht
    exe = _uv_attrappe(tmp_path, cache)
    events: list[dict] = []
    runtime._run([str(exe)], dict(os.environ), events.append, threading.Event(),
                 "Pakete installieren", watch=[cache], step="packages")
    assert events and all(e["step"] == "packages" and e["total"] is None for e in events)
    dones = [e["done"] for e in events]
    assert dones == sorted(dones) and 0 <= dones[0] < 1 and 5.5 < dones[-1] < 7, dones
    labels = [e["label"] for e in events]
    assert any("Downloading" in x and "MiB" in x for x in labels)
    assert not any("Downloaded" in x for x in labels)             # "Downloaded" wird zum Zaehler der geladenen


def test_uv_zeilen_werden_zur_bezeichnung():
    uv = runtime.UvLines("Pakete installieren")
    for line in ("Using Python 3.12.16 environment at: x", "Resolved 89 packages in 628ms",
                 "Downloading torch (64.2MiB)", "Downloading sympy (6.0MiB)"):
        uv.feed(line)
    assert uv.text.endswith("Downloading sympy (6.0MiB)") and not uv.installed
    uv.feed(" Downloaded sympy")
    assert uv.text.endswith("Downloading torch (64.2MiB)")      # torch laeuft noch
    uv.feed(" Downloaded torch")
    assert uv.text.endswith("2 Pakete geladen")
    uv.feed("Prepared 89 packages in 12s")
    assert uv.text.endswith("Prepared 89 packages in 12s")
    uv.feed("Installed 89 packages in 428ms")
    assert uv.installed and uv.text.endswith("Installed 89 packages in 428ms")
    uv.feed(" + numpy==2.5.5")                                   # Zeilen dieser Art aendern nichts
    assert uv.text.endswith("Installed 89 packages in 428ms")


# ------------------------------------------------------------ Pruefen

def test_nach_den_paketen_kommt_die_pruefzeile_und_die_umstellung_bleibt_im_schritt(tmp_path, monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    monkeypatch.delenv(runtime.TORCH_BACKEND_ENV, raising=False)
    monkeypatch.setattr(runtime, "free_mb", lambda p: 1e6)
    monkeypatch.setattr(runtime, "ensure_uv", lambda progress, cancel: tmp_path / "uv")
    py = runtime.venv_python()
    py.parent.mkdir(parents=True)
    py.write_text("")
    steps: list[tuple] = []

    def fake_run(cmd, env, progress, cancel, label, **kw):
        steps.append(("run", kw.get("step", "runtime"), label))
        progress({"step": kw.get("step", "runtime"), "label": label})
        return "torch==2.15.0+cu132\n" if cmd[1:3] == ["pip", "compile"] else ""

    outs = ["3.12.3\n2.15.0+cpu\n", "3.12.3\n2.15.0+cu132\n"]            # erst cpu: wird umgestellt
    monkeypatch.setattr(runtime, "_run", fake_run)
    monkeypatch.setattr(runtime.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, outs.pop(0), ""))
    f, out, _ = frame()
    runtime.build(f, threading.Event())
    seq = [(e["step"], e["label"]) for e in out]
    pruef = [i for i, (st, lb) in enumerate(seq) if lb == runtime.CHECK_LABEL]
    assert len(pruef) == 2 and all(seq[i][0] == "check" for i in pruef)
    assert seq[pruef[0] - 1][0] == "packages"                    # erst Pakete, dann Pruefen
    umstellen = [e for e in out if "umstellen" in e["label"]]
    assert umstellen and umstellen[0]["step"] == "check" and umstellen[0]["n"] == 3
    assert [e["n"] for e in out] == sorted(e["n"] for e in out)     # die Nummer geht nie zurueck
    assert "Prozessor" not in runtime.CHECK_LABEL and "eine Minute" in runtime.CHECK_LABEL


def test_in_der_pruefung_laeuft_die_uhr_des_schritts(tmp_path):
    f, out, uhr = frame()
    f({"step": "check", "label": runtime.CHECK_LABEL})
    uhr.t += 23
    f.tick()
    assert out[-1]["step_seconds"] == 23 and out[-1]["label"] == runtime.CHECK_LABEL
    assert out[-1].get("total") is None and out[-1]["note"] is None


# ------------------------------------------------------------ Stille

def test_nach_60_sekunden_ohne_neues_steht_ein_hinweis_und_neues_loescht_ihn():
    f, out, uhr = frame()
    f({"step": "packages", "label": "Pakete: Downloading torch", "done": 10, "unit": "MB"})
    uhr.t += 59
    f.tick()
    assert out[-1]["note"] is None and out[-1]["idle"] == 0
    uhr.t += 2
    f.tick()
    assert out[-1]["note"] == "läuft noch, keine neue Ausgabe seit 61 s" and out[-1]["idle"] == 61
    uhr.t += 30
    f({"step": "packages", "label": "Pakete: Downloading torch", "done": 10.04, "unit": "MB"})   # zu wenig
    assert out[-1]["note"].endswith("91 s")
    f({"step": "packages", "label": "Pakete: Downloading torch", "done": 12, "unit": "MB"})      # Bytes wachsen
    assert out[-1]["note"] is None
    uhr.t += 70
    f({"step": "packages", "label": "Pakete: Prepared 5 packages", "done": 12, "unit": "MB"})   # neue Zeile
    assert out[-1]["note"] is None


def test_der_herzschlag_meldet_auch_ohne_neue_ereignisse():
    out: list[dict] = []
    f = Frame(out.append, ["runtime"])
    with f:
        f({"step": "runtime", "label": "Laufzeit laden: uv"})
        n = len(out)
        for _ in range(60):
            if len(out) > n:
                break
            threading.Event().wait(0.1)
    assert len(out) > n


# ------------------------------------------------------------ Gewichte

SIZES = {"tonal": 100.0, "aesthetic": 400.0, "faces": 300.0}


def _gewichte(messwerte):
    seq = iter(messwerte)
    last = [0.0]

    def messen():
        last[0] = next(seq, last[0])
        return last[0]

    out: list[dict] = []
    return installer.WeightsProgress(list(SIZES), out.append, messen, SIZES), out


def test_gewichte_zaehlen_ueber_alle_durchgaenge_und_nie_rueckwaerts():
    # Messwerte in der Reihenfolge der Aufrufe: start(tonal) misst die Basis, jedes poll() misst.
    w, out = _gewichte([50, 50, 90, 150, 160,        # tonal: Basis 50, waechst auf 110 (gedeckelt 100)
                        160, 160, 300, 260, 800,      # aesthetic: Basis 160; ein Rueckgang (260), dann ueber der Groesse
                        0])
    w.poll()                                          # vor dem ersten Durchgang
    assert out[-1]["label"] == "Gewichte: Start" and out[-1]["done"] == 0 and out[-1]["total"] == 800
    w.start("tonal"); w.poll(); w.poll()
    assert out[-1]["detail"] == "tonal (1 von 3)" and out[-1]["passes_state"]["tonal"] == "lädt"
    w.start("aesthetic")
    assert out[-1]["passes_state"] == {"tonal": "fertig", "aesthetic": "lädt", "faces": "wartet"}
    assert out[-1]["done"] == 100                     # tonal gilt voll, auch wenn weniger gewachsen waere
    w.poll(); w.poll(); w.poll()
    w.finish()
    dones = [e["done"] for e in out]
    assert dones == sorted(dones), dones              # nie zurueck
    assert max(e["pass_done"] or 0 for e in out if e["pass"] == "aesthetic") <= SIZES["aesthetic"]
    assert out[-1]["done"] == out[-1]["total"] == 800 and set(out[-1]["passes_state"].values()) == {"fertig"}
    assert all(e["done"] <= e["total"] for e in out)


def test_ein_durchgang_unter_der_geschaetzten_groesse_geht_sauber_weiter():
    w, out = _gewichte([0, 10, 0, 10, 10])
    w.start("tonal"); w.poll()                         # tonal wuchs nur um 10 von 100
    w.start("aesthetic")                               # ... und ist trotzdem fertig
    assert out[-1]["done"] == 100 and out[-1]["pass_done"] == 0
    assert out[-1]["passes_state"]["tonal"] == "fertig"


def test_ein_uebersprungener_durchgang_gilt_als_erledigt_wenn_der_naechste_beginnt():
    w, out = _gewichte([0, 0, 0])
    w.start("faces")                                   # tonal und aesthetic sind zwischengespeichert
    assert out[-1]["passes_state"] == {"tonal": "fertig", "aesthetic": "fertig", "faces": "lädt"}
    assert out[-1]["done"] == 500


def test_incomplete_und_umbenennen_zaehlt_die_datei_einmal(tmp_path):
    models = tmp_path / "models"
    blobs = models / "huggingface" / "hub" / "models--x" / "blobs"
    blobs.mkdir(parents=True)
    base = runtime.dir_mb(models, unique=True)
    part = blobs / "abc123.incomplete"
    part.write_bytes(b"x" * 8_000_000)
    wachsend = runtime.dir_mb(models, unique=True) - base
    assert 7.5 < wachsend < 8.5
    # Umbenennen: derselbe Inode, die Groesse bleibt
    os.rename(part, blobs / "abc123")
    snap = models / "huggingface" / "hub" / "models--x" / "snapshots" / "r1"
    snap.mkdir(parents=True)
    os.symlink(blobs / "abc123", snap / "model.bin")               # Verweise zaehlen nicht
    assert runtime.dir_mb(models, unique=True) - base == pytest.approx(wachsend)
    # Ein Scan, der die Datei an zwei Wegen sieht (hart verlinkt, wie ein Kopieren mit Link)
    os.link(blobs / "abc123", blobs / "abc123.copy")
    assert runtime.dir_mb(models, unique=True) - base == pytest.approx(wachsend)


def test_gewichte_zaehlen_nur_den_gewichteordner_und_enden_voll(tmp_path, monkeypatch):
    models = tmp_path / "models"
    runtime_dir = tmp_path / "runtime"
    models.mkdir(), runtime_dir.mkdir()
    names = [n for n, c in measure.REGISTRY.items() if c.size_mb and not c.optional][:2]
    events: list[dict] = []

    def fake_download(cfg, registry, on_step, passes, cancel):
        for i, name in enumerate(passes):
            on_step(f"{name}: lade x (1 MB)")
            (runtime_dir / f"fremd{i}").write_bytes(b"x" * 4_000_000)       # woanders: zaehlt nicht
            (models / f"{name}.incomplete").write_bytes(b"x" * 3_000_000)
            threading.Event().wait(1.0)
            os.rename(models / f"{name}.incomplete", models / name)
        return []

    monkeypatch.setattr(measure, "download_locked", fake_download)
    assert installer._weights(names, {}, models, events.append, threading.Event()) == []
    dones = [e["done"] for e in events]
    assert dones == sorted(dones)
    total = sum(measure.REGISTRY[n].size_mb for n in names)
    assert events[-1]["done"] == events[-1]["total"] == total
    pass_dones = [e["pass_done"] for e in events if e["pass_done"] is not None]
    assert max(pass_dones) < 4 and any(p > 2.5 for p in pass_dones)       # 3 MB aus models, nicht 4 aus runtime
    assert events[-1]["passes_state"] == {n: "fertig" for n in names}


# ------------------------------------------------------------ Server und alte Seite

def test_der_server_reicht_die_neuen_felder_durch_und_eine_alte_meldung_geht_auch():
    inst = server.Install(["tonal"])
    inst.progress({"step": "runtime", "label": "alt", "done": 1, "total": 2, "unit": "MB"})      # wie bisher
    p = inst.payload()
    assert p["label"] == "alt" and p["total"] == 2 and p["elapsed"] >= 0 and "n" not in p
    f = Frame(inst.progress, ["runtime", "weights"], plan_mb=900, passes=["tonal"])
    f({"step": "runtime", "label": "Laufzeit laden: uv"})
    p = inst.payload()
    assert (p["n"], p["of"], p["title"], p["plan_mb"]) == (1, 2, "Laufzeit", 900)
    assert p["passes_state"] == {"tonal": "wartet"} and p["note"] is None
    inst.ended = inst.started + 5
    assert inst.payload()["elapsed"] == 5                         # nach dem Ende steht die Uhr still
