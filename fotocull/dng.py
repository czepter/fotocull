"""Arbeitsbilder ueber Adobe DNG Converter: verkleinerte, verlustbehaftete DNG-Sidecars.

Nach dem Oeffnen eines Ordners wandelt fotocull jedes Raw mit dem Adobe DNG Converter in
ein DNG mit reduzierter Groesse (``-lossy -side <px>``). Diese DNG-Sidecars sind Temp-
Dateien im Cache des Shootings (``~/.fotocull/<id>/dng/``), nie im Shooting-Ordner und
nie etwas, das der Benutzer sieht. (Mit "Sidecar" ist hier immer dieses DNG gemeint; die
XMP-Sidecars des Exports sind etwas anderes.) Das Arbeitsbild, das Modelle und Oberflaeche
sehen, ist der von Adobe gerechnete JPEG-Preview darin (``-p2``), gelesen mit dem
vorhandenen TIFF/DNG-Parser.

Aufruf (Adobes "DNG Converter Command Line", Flags geprueft an der Dokumentation
und an Anwenderberichten, siehe Hinweis unten):

    <Converter> -lossy -side <px> -p2 -fl -mp -d <Ausgabeordner> <Raw> <Raw> ...

- ``-lossy``  verlustbehaftete Kompression; mit ``-side`` zusammen ein DNG mit begrenzter
  Pixelzahl ("-side 2000 ... limited to 2000 pixels on the long side");
- ``-side N`` lange Kante in Pixel (32..65000);
- ``-p2``     JPEG-Preview in voller (hier: reduzierter) Groesse statt "mittel" (``-p1``);
- ``-fl``     Fast-Load-Daten einbetten;
- ``-mp``     mehrere Dateien gleichzeitig verarbeiten. Das haelt die Kerne schon
  beschaeftigt, darum laufen die Aufrufe hintereinander, nicht nebeneinander;
- ``-d DIR``  Ausgabeordner (Dateiname: ``<Raw-Name ohne Endung>.dng``).

Hinweis: Adobes PDF (dng_commandline.pdf) liess sich hier nicht abrufen; ``-fl``, ``-mp``,
``-d``, ``-c``, ``-u``, ``-l``, ``-e``, ``-p0``/``-p2`` und ``-lossy`` stehen in
dokumentierten Beispielen, ``-side`` nur in Anwenderberichten. Der Converter meldet Fehler
still, darum zaehlt allein, ob die Ausgabedatei da ist - nicht der Exit-Code.

Auf Linux gibt es keinen Converter; ein ueber ``dng.converter`` eingestellter Pfad (etwa
ein wine-Aufruf) wird wie jeder andere behandelt.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import db, runtime

MAC = "/Applications/Adobe DNG Converter.app/Contents/MacOS/Adobe DNG Converter"
WINDOWS = r"C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe"
DOWNLOAD_PAGE = "https://helpx.adobe.com/photoshop/using/adobe-dng-converter.html"


def converter_path(cfg: dict) -> Path | None:
    """Der Converter: ``dng.converter`` aus der Konfiguration, sonst der uebliche Ort
    des Systems. ``None``, wenn es keinen gibt (Linux ohne eingestellten Pfad)."""
    chosen = ((cfg.get("dng") or {}).get("converter") or "").strip()
    system = platform.system()
    for candidate in ([chosen] if chosen else []) + (
            [MAC] if system == "Darwin" else [WINDOWS] if system == "Windows" else []):
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def sidecar_dir(shoot: Path) -> Path:
    return db.state_dir(shoot) / "dng"


def sidecar_path(shoot: Path, rel_path: str) -> Path:
    """Der Name haengt am Pfad im Shooting, nicht am Dateinamen: zwei Unterordner mit
    demselben Namen kollidieren so nicht."""
    return sidecar_dir(shoot) / f"{hashlib.sha1(rel_path.encode('utf-8')).hexdigest()[:16]}.dng"


def batches(items: list[tuple[str, Path]], size: int) -> list[list[tuple[str, Path]]]:
    """In Aufrufe zu hoechstens ``size`` Dateien. Der Converter benennt die Ausgabe nach
    dem Raw ohne Endung, also darf kein Name zweimal in einem Aufruf vorkommen
    (A.ARW und A.CR2, oder dieselbe Nummer aus zwei Unterordnern): solche Dateien
    kommen in den naechsten Aufruf."""
    out: list[list[tuple[str, Path]]] = []
    pending = list(items)
    while pending:
        batch, seen, rest = [], set(), []
        for rel, path in pending:
            key = path.stem.lower()
            if key in seen or len(batch) >= size:
                rest.append((rel, path))
            else:
                seen.add(key)
                batch.append((rel, path))
        out.append(batch)
        pending = rest
    return out


def _spawn(cmd: list[str]) -> subprocess.Popen:
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=os.name == "posix")


def convert(shoot: Path, items: list[tuple[str, Path]], cfg: dict,
            progress: Callable[[int, int, str], None] | None = None) -> dict[str, Path | str]:
    """Raws in DNG-Sidecars wandeln. ``items``: (rel_path, Pfad). Gibt je rel_path den
    Pfad des Sidecars oder einen Fehlertext zurueck. Ein Abbruch (die ``progress``-
    Funktion wirft KeyboardInterrupt) beendet den Converter samt Kindprozessen."""
    exe = converter_path(cfg)
    if exe is None:
        return {rel: "Adobe DNG Converter nicht gefunden" for rel, _ in items}
    d = cfg["dng"]
    side, size = int(d["side_px"]), max(1, int(d["batch"]))
    root = sidecar_dir(shoot)
    root.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path | str] = {}
    done = 0
    for batch in batches(items, size):
        tmp = Path(tempfile.mkdtemp(prefix="batch-", dir=root))
        cmd = [str(exe), "-lossy", "-side", str(side), "-p2", "-fl", "-mp", "-d", str(tmp),
               *[str(p) for _, p in batch]]
        try:
            proc = _spawn(cmd)
            try:
                while proc.poll() is None:
                    time.sleep(0.4)
                    if progress:
                        got = sorted(tmp.glob("*.dng"), key=lambda f: f.stat().st_mtime)
                        progress(done + len(got), len(items),
                                 f"DNG: {got[-1].stem}" if got else "DNG: warte auf den Converter")
            except BaseException:
                runtime.kill_group(proc)
                raise
            for rel, path in batch:
                made = tmp / f"{path.stem}.dng"
                if not made.exists():                 # die Dateinamen-Gross/Klein-Schreibung
                    made = next((f for f in tmp.glob("*.dng") if f.stem.lower() == path.stem.lower()),
                                made)
                if made.exists() and made.stat().st_size > 0:
                    final = sidecar_path(shoot, rel)
                    os.replace(made, final)
                    out[rel] = final
                else:
                    out[rel] = f"kein DNG erzeugt (Exit-Code {proc.returncode})"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        done += len(batch)
        if progress:
            progress(done, len(items), f"DNG: {batch[-1][1].name}")
    return out
