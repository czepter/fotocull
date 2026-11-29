"""Arbeitsbilder ueber Adobe DNG Converter: verkleinerte, verlustbehaftete DNG-Sidecars.

Nach dem Oeffnen eines Ordners wandelt fotocull jedes Raw mit dem Adobe DNG Converter in
ein DNG mit reduzierter Groesse (``-lossy -side <px>``). Diese DNG-Sidecars sind Temp-
Dateien im Cache des Shootings (``~/.fotocull/<id>/dng/``), nie im Shooting-Ordner und
nie etwas, das der Benutzer sieht. (Mit "Sidecar" ist hier immer dieses DNG gemeint; die
XMP-Sidecars des Exports sind etwas anderes.) Das Arbeitsbild, das Modelle und Oberflaeche
sehen, ist der von Adobe gerechnete JPEG-Preview darin (``-p2``), gelesen mit dem
vorhandenen TIFF/DNG-Parser.

Aufruf, nach Adobes "Command Line Support in Adobe DNG Converter 16"
(https://helpx.adobe.com/content/dam/help/en/camera-raw/digital-negative/jcr_content/root/content/flex/items/position/position-par/download_section/download-1/dng_converter_commandline.pdf):

    <Converter> -dng1.6 -lossy -side <px> -p2 -fl -mp -d <Ausgabeordner> <Raw> <Raw> ...

Aus der Optionsliste des PDF:

- ``-dng1.6`` die DNG-Rueckwaertsversion. Sie ist **Teil des Aufrufs**, weil die Version
  bestimmt, wie ``-lossy`` komprimiert: laut den Beispielen des PDF ergibt ``-dng1.6 -lossy``
  "8-bit lossy JPEG compression", ``-dng1.7 -lossy`` (auch mit ``-side 3000``) dagegen
  "16-bit lossy JPEG XL compression", ohne ``-jxl``. JPEG XL kann der Parser nicht lesen
  (Compression 52546), und ein Converter, dessen Vorgabe 1.7 oder neuer ist, schriebe es
  stillschweigend. Darum steht ``-dng1.6`` immer da, und es gehoert zum Fingerabdruck;
- ``-lossy``   "Use lossy compression.";
- ``-side N``  "Limit size to <num> pixels/side.";
- ``-p2``      "Set JPEG preview size to full size." (hier die reduzierte Groesse);
- ``-fl``      Fast-Load-Daten einbetten;
- ``-mp``      "Process multiple raw files in parallel." Das haelt die Kerne schon
  beschaeftigt, darum laufen die Aufrufe hintereinander, nicht nebeneinander;
- ``-d DIR``   Ausgabeordner; ohne ``-o`` heisst die Datei wie die Eingabe, mit der Endung
  ".dng" ("Default is the name of the input file with the extension changed to '.dng'.").

Und: "Options must precede the names of any raw files that they apply to." Die Optionen
stehen deshalb alle vor den Dateien. Der Converter meldet Fehler still, darum zaehlt allein,
ob die Ausgabedatei da ist - nicht der Exit-Code.

Auf Linux gibt es keinen Converter; ein ueber ``dng.converter`` eingestellter Pfad wird wie
jeder andere behandelt. Er muss eine **ausfuehrbare Datei** sein: ein wine-Aufruf gehoert in
ein Wrapper-Skript (``exec wine "Adobe DNG Converter.exe" "$@"``), nicht in den Pfad.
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
from .pathutil import replace_file

DNG_VERSION = "1.6"         # -dng1.6: 8-bit lossy JPEG; ab 1.7 schreibt -lossy JPEG XL (siehe oben)
MIN_SIDE = 1536             # so gross ist das Arbeitsbild; ein kleineres DNG waere nur Verlust
MAX_COMMAND_CHARS = 24000   # Windows erlaubt 32 767 Zeichen je Befehlszeile


MIN_FREE = 200 * 1024 * 1024          # darunter gilt die Platte als voll


class LaunchFailed(str):
    """Fehlertext: der Converter liess sich nicht starten oder brach ab (nicht: er scheiterte an
    einem Raw). Das ist kein Merkmal der Datei und wird darum nicht fuer sie vermerkt."""


def side_px(cfg: dict) -> int:
    return max(MIN_SIDE, int((cfg.get("dng") or {}).get("side_px", 1600)))


def params_of(fp: str | None) -> str | None:
    """Der Teil des Fingerabdrucks, von dem ein *fertiger* Sidecar abhaengt: DNG-Version und
    Seitenlaenge. Der Stand des Converters (``exe=``) gehoert nicht dazu."""
    return None if fp is None else fp.rsplit(";exe=", 1)[0]


def fingerprint(cfg: dict, exe: Path) -> str:
    """Wovon ein Sidecar abhaengt ausser dem Raw. Fertige Sidecars gelten, solange DNG-Version
    und Seitenlaenge gleich sind (``params_of``): ein Update des Converters wandelt nicht
    tausend Raws neu. Der ganze Fingerabdruck mit Groesse und Stand des Converters entscheidet
    nur, ob ein vermerkter *Fehler* neu versucht wird: ein neuer Converter kann ihn behoben haben."""
    try:
        st = exe.stat()
        stand = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        stand = "?"
    return f"dng={DNG_VERSION};side={side_px(cfg)};exe={stand}"

MAC = "/Applications/Adobe DNG Converter.app/Contents/MacOS/Adobe DNG Converter"
WINDOWS = r"C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe"
DOWNLOAD_PAGE = "https://helpx.adobe.com/photoshop/using/adobe-dng-converter.html"


def _windows_candidates() -> list[str]:
    """Der uebliche Ort, auch wenn Windows nicht auf C: liegt oder der Converter als 32-Bit-Programm
    unter ``Program Files (x86)`` steht."""
    found = [WINDOWS]
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if base:
            found.append(str(Path(base) / "Adobe" / "Adobe DNG Converter" / "Adobe DNG Converter.exe"))
    return list(dict.fromkeys(found))


def converter_path(cfg: dict) -> Path | None:
    """Der Converter: ``dng.converter`` aus der Konfiguration, sonst der uebliche Ort
    des Systems. ``None``, wenn es keinen gibt (Linux ohne eingestellten Pfad)."""
    chosen = ((cfg.get("dng") or {}).get("converter") or "").strip()
    system = platform.system()
    for candidate in ([chosen] if chosen else []) + (
            [MAC] if system == "Darwin" else _windows_candidates() if system == "Windows" else []):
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


def batches(items: list[tuple[str, Path]], size: int,
            max_chars: int = MAX_COMMAND_CHARS) -> list[list[tuple[str, Path]]]:
    """In Aufrufe zu hoechstens ``size`` Dateien. Der Converter benennt die Ausgabe nach
    dem Raw ohne Endung, also darf kein Name zweimal in einem Aufruf vorkommen
    (A.ARW und A.CR2, oder dieselbe Nummer aus zwei Unterordnern): solche Dateien
    kommen in den naechsten Aufruf. Die Befehlszeile bleibt unter ``max_chars`` Zeichen
    (Windows: 32 767), auch bei langen Pfaden auf einem Netzlaufwerk."""
    out: list[list[tuple[str, Path]]] = []
    pending = list(items)
    while pending:
        batch, seen, rest, chars = [], set(), [], 0
        for rel, path in pending:
            key = path.stem.lower()
            need = len(str(path)) + 3
            if key in seen or len(batch) >= size or (batch and chars + need > max_chars):
                rest.append((rel, path))
            else:
                seen.add(key)
                batch.append((rel, path))
                chars += need
        out.append(batch)
        pending = rest
    return out


# Windows: ist ein Aufruf mit mehreren Dateien durch, aber weniger DNGs da als verlangt, wartet
# fotocull, bis sich zwei Sekunden-Zaehler lang nichts mehr tut (Anzahl und Groessen). Adobes
# Anleitung sagt nichts dazu, ob der Prozess, den wir starten, bis zum Ende laeuft; ein Programm
# ohne Konsole, das sich von seinem Starter loest, wuerde ``poll()`` zu frueh beenden.
SETTLE_QUIET = 5.0
SETTLE_COMPLETE = 1.0
SETTLE_STEP = 0.25
# NTSTATUS-Codes eines abgestuerzten Prozesses (0xC0000005 Zugriffsverletzung, ...): unter Windows
# das, was unter POSIX ein negativer Exit-Code (Signal) ist.
WIN_CRASH_MIN = 0xC0000000


def _sizes(tmp: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in tmp.glob("*.dng"):
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if size > 0:
            out[f.name] = size
    return out


def settle(tmp: Path, expected: int, tick: Callable[[int], None] | None = None) -> None:
    """Warten, bis die Ausgabe im Ordner ``tmp`` fertig aussieht: ``expected`` DNGs, deren Groesse
    sich eine Sekunde nicht aendert, oder (fehlen welche, weil eine Datei nicht lesbar war) nichts
    Neues mehr seit ``SETTLE_QUIET`` Sekunden. ``tick`` bekommt die Anzahl und darf abbrechen."""
    last: dict[str, int] | None = None
    since = time.monotonic()
    while True:
        files = _sizes(tmp)
        if files != last:
            last, since = files, time.monotonic()
            if tick:
                tick(len(files))
        limit = SETTLE_COMPLETE if len(files) >= expected else SETTLE_QUIET
        if time.monotonic() - since >= limit:
            return
        time.sleep(SETTLE_STEP)


def _spawn(cmd: list[str]) -> subprocess.Popen:
    return runtime.track(subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **runtime.group_kwargs()))


def convert(shoot: Path, items: list[tuple[str, Path]], cfg: dict,
            progress: Callable[[int, int, str], None] | None = None,
            on_batch: Callable[[dict[str, "Path | str"]], None] | None = None
            ) -> dict[str, Path | str]:
    """Raws in DNG-Sidecars wandeln. ``items``: (rel_path, Pfad). Gibt je rel_path den
    Pfad des Sidecars oder einen Fehlertext zurueck (``LaunchFailed``, wenn der Converter gar
    nicht startete). ``on_batch`` bekommt die Ergebnisse jedes fertigen Aufrufs sofort, damit
    der Index sie festschreiben kann: ein Abbruch bei 90 % verliert nichts. Ein Abbruch (die
    ``progress``-Funktion wirft KeyboardInterrupt) beendet den Converter samt Kindprozessen."""
    exe = converter_path(cfg)
    if exe is None:
        return {rel: LaunchFailed("Adobe DNG Converter nicht gefunden") for rel, _ in items}
    d = cfg["dng"]
    side, size = side_px(cfg), max(1, int(d["batch"]))
    root = sidecar_dir(shoot)
    root.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path | str] = {}
    done = 0
    broken: str | None = None
    for batch in batches(items, size):
        got: dict[str, Path | str] = {}
        if broken:                          # der Start scheiterte schon einmal: nicht weiter versuchen
            got = {rel: LaunchFailed(broken) for rel, _ in batch}
        else:
            tmp = Path(tempfile.mkdtemp(prefix="batch-", dir=root))
            cmd = [str(exe), f"-dng{DNG_VERSION}", "-lossy", "-side", str(side), "-p2", "-fl", "-mp",
                   "-d", str(tmp),
                   *[str(p) for _, p in batch]]
            try:
                try:
                    proc = _spawn(cmd)
                except OSError as exc:
                    broken = f"Converter startet nicht: {exc}"
                    got = {rel: LaunchFailed(broken) for rel, _ in batch}
                else:
                    try:
                        while proc.poll() is None:
                            time.sleep(0.4)
                            if progress:
                                made = sorted(tmp.glob("*.dng"), key=lambda f: f.stat().st_mtime)
                                progress(done + len(made), len(items),
                                         f"DNG: {made[-1].stem}" if made else "DNG: warte auf den Converter")
                    except BaseException:
                        runtime.kill_group(proc)
                        raise
                    if runtime.is_windows():
                        settle(tmp, len(batch), lambda n: progress(done + n, len(items), "DNG: warte auf den Converter")
                               if progress else None)
                    outputs = [f for f in tmp.glob("*.dng") if f.stat().st_size > 0]
                    # Ein Abbruch des Converters ist kein Merkmal der Raws: er stuerzte ab (Signal),
                    # lieferte ueberhaupt nichts, oder die Platte ist voll. Das wird nicht je Datei
                    # vermerkt; sonst bliebe ein ganzer Aufruf Raws fuer immer im Rueckfall.
                    abort = None
                    if proc.returncode is not None and proc.returncode < 0:
                        abort = f"Converter-Abbruch: Signal {-proc.returncode}"
                    elif runtime.is_windows() and (proc.returncode or 0) >= WIN_CRASH_MIN:
                        abort = f"Converter-Abbruch: Absturz (Code {proc.returncode:#x})"
                    elif not outputs and len(batch) > 1:
                        # Ein Aufruf mit mehreren Raws ohne jede Ausgabe: der Converter selbst ist
                        # gescheitert. Bei einem einzelnen Raw ist es die Datei (nicht lesbar).
                        abort = f"Converter-Abbruch: kein DNG erzeugt (Exit-Code {proc.returncode})"
                    elif shutil.disk_usage(root).free < MIN_FREE:
                        abort = "Converter-Abbruch: Platte fast voll"
                    for rel, path in batch:
                        made = tmp / f"{path.stem}.dng"
                        if not made.exists():             # Gross-/Kleinschreibung des Namens
                            made = next((f for f in tmp.glob("*.dng")
                                         if f.stem.lower() == path.stem.lower()), made)
                        if made.exists() and made.stat().st_size > 0:
                            final = sidecar_path(shoot, rel)
                            replace_file(made, final)
                            got[rel] = final
                        elif abort:
                            got[rel] = LaunchFailed(abort)
                        else:
                            got[rel] = f"kein DNG erzeugt (Exit-Code {proc.returncode})"
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        out.update(got)
        done += len(batch)
        if on_batch:
            on_batch(got)                       # festschreiben, bevor der naechste Aufruf beginnt
        if progress:
            progress(done, len(items), f"DNG: {batch[-1][1].name}")
    return out
