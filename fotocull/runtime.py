"""Eigene Laufzeit fuer die lokalen Modelle unter ``~/.fotocull/runtime/``.

Nur Standardbibliothek: dieses Modul laeuft auch in der eingefrorenen App (DMG),
die torch und Freunde mit Absicht nicht mitbringt. Es baut dort, wo die Pakete des
Extras `lokal` fehlen, ein venv mit einem von uv geholten Python und installiert
die festgelegten Versionen aus ``measure/requirements-lokal.txt`` hinein. Die
Messung laeuft danach in einem Unterprozess dieses venv (``measure/worker.py``).

Eine Markierung ``ready.json`` entsteht erst als letzter Schritt. Ein Abbruch
hinterlaesst darum nie eine halbe Laufzeit, die sich fuer fertig ausgibt.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import re
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from . import __version__, db, installlog, netz
from .pathutil import replace_file

# uv: fest eingetragene Fassung. Die Pruefsummen stammen von der Release-Seite
# (die `.sha256`-Dateien der Assets, gegen die Digests der Release-API abgeglichen).
UV_VERSION = "0.13.10"
UV_TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    # platform.machine() meldet unter Windows "AMD64"; je nach Python-Bau auch "x86_64".
    ("Windows", "AMD64"): "x86_64-pc-windows-msvc",
    ("Windows", "x86_64"): "x86_64-pc-windows-msvc",
}
UV_SHA256 = {
    "aarch64-apple-darwin": "e419bf07533bdbf48795fc793601c834dd79db57a8c49ce8e25cfe3a8639958d",
    "x86_64-unknown-linux-gnu": "bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c",
    "aarch64-unknown-linux-gnu": "14590f644805a6234ffe071154340669e38137f38e60aa9629690119704107d2",
    # Windows: ein .zip mit uv.exe, uvw.exe, uvx.exe (die .sha256-Datei des Release-Assets).
    "x86_64-pc-windows-msvc": "297b3881fe1adfb922becc2c1613202abb41dc83ea5ff43d472aa087ca1f8683",
}
UV_URL = "https://github.com/astral-sh/uv/releases/download/{v}/uv-{target}.{ext}"

PYTHON = "3.12"
PACKAGES_MB = 3000                       # Schaetzung fuer Pakete, Cache und Python
# Wohin torch/torchvision kommen (``uv pip install --torch-backend``). Erlaubt sind nur Werte, fuer
# die es die gepinnten Fassungen (torch 2.15.0, torchvision 0.29.2 aus requirements-lokal.txt) auf
# download.pytorch.org gibt UND die das gepinnte uv kennt: ``cpu`` und ``cu132``. Den Index gibt
# es auch fuer ``cu134``, aber uv 0.13.10 kennt ``--torch-backend`` nur bis ``cu132`` und bricht
# bei cu134 mit einem Fehler ab. Wer die Pins oder UV_VERSION hebt, prueft diese Liste neu
# (tests/test_wheels_netz.py rechnet es nach). Mit FOTOCULL_TORCH_BACKEND laesst es sich erzwingen.
TORCH_BACKEND_ENV = "FOTOCULL_TORCH_BACKEND"
TORCH_BACKENDS = ("cpu", "cu132")
_NO_WINDOW = 0x08000000                  # CREATE_NO_WINDOW: kein Konsolenfenster aus der GUI-App
_NEW_GROUP = 0x00000200                  # CREATE_NEW_PROCESS_GROUP
IMPORT_CHECK = ("torch", "torchvision", "transformers", "pyiqa", "onnxruntime", "cv2",
                "timm", "einops", "kornia", "PIL", "numpy")


class InstallError(RuntimeError):
    """Etwas ist schiefgegangen; der Text ist fuer die Oberflaeche gedacht."""

    tail = ""                # bei einem fehlgeschlagenen Kommando: das Ende seiner Ausgabe


class Cancelled(Exception):
    """Die Installation wurde abgebrochen."""


Progress = Callable[[dict], None]


# ------------------------------------------------------------------ Pfade

def runtime_dir() -> Path:
    return db.STATE / "runtime"


def is_windows() -> bool:
    return platform.system() == "Windows"


def intel_mac() -> bool:
    """Intel-Mac (auch ein x86_64-Prozess unter Rosetta). Dort gibt es keine Laufzeit: PyTorch
    veroeffentlicht fuer macOS x86_64 nichts nach 2.2.x."""
    return platform.system() == "Darwin" and platform.machine() == "x86_64"


def venv_python() -> Path:
    venv = runtime_dir() / "venv"
    return venv / "Scripts" / "python.exe" if is_windows() else venv / "bin" / "python"


def marker_path() -> Path:
    return runtime_dir() / "ready.json"


def _package_dir() -> Path:
    """Das Paket-Verzeichnis, auch in der eingefrorenen App (dort liegen die
    Datendateien unter sys._MEIPASS/fotocull)."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "fotocull"          # type: ignore[attr-defined]
    return Path(__file__).parent


INTEL_MAC_NOTE = ("Intel-Macs werden nicht unterstützt: PyTorch gibt es für macOS x86_64 nur bis "
                  "Version 2.2, die gepinnten Modelle brauchen 2.15. fotocull läuft auf Macs mit "
                  "Apple Silicon, unter Windows und unter Linux.")


# ------------------------------------------------------------------ NVIDIA und macOS

# torch 2.15.0 gibt es fuer Linux und Windows nur mit CUDA 13.2 (cu132) und fuer den Prozessor.
# cu132 verlangt einen NVIDIA-Treiber ab 580; ein aelterer bekommt von uv still torch fuer den
# Prozessor (``--torch-backend auto`` nimmt den hoechsten Index, den der Treiber kann).
CUDA_MIN_DRIVER = 580

# Mindestversion von macOS fuer die gepinnten Raeder auf Apple Silicon (requirements-lokal.txt),
# je Paket das kleinste ``macosx_N_0_arm64`` auf PyPI fuer Python 3.12. Gilt, bis die Pins
# wechseln (ein Test haelt die Pins fest). uv nimmt nur Raeder bis zur laufenden Version und
# bricht sonst mit einem Aufloesungsfehler ab oder versucht, OpenCV zu bauen.
MAC_ARM_WHEELS = {"torch": ("2.15.0", 14), "torchvision": ("0.29.2", 14),
                  "onnxruntime": ("1.32.0", 14), "opencv-python-headless": ("5.1.0.95", 15)}
MAC_ARM_MIN = max(v[1] for v in MAC_ARM_WHEELS.values())


def apple_silicon() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def mac_version() -> tuple[int, int] | None:
    """Die laufende macOS-Version, oder ``None``, wenn sie sich nicht sicher sagen laesst
    (nicht macOS; ``10.16`` ist die Notversion, die ein aelteres Python unter macOS 11 und neuer
    meldet)."""
    if platform.system() != "Darwin":
        return None
    parts = platform.mac_ver()[0].split(".")
    try:
        major, minor = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    return None if (major, minor) == (10, 16) or major < 10 else (major, minor)


def install_block() -> str:
    """Warum sich die Laufzeit auf diesem Rechner gar nicht bauen laesst (deutscher Text),
    sonst ``""``: ein Intel-Mac, oder Apple Silicon mit einem macOS, fuer das es die Raeder
    nicht gibt."""
    if intel_mac():
        return INTEL_MAC_NOTE
    version = mac_version()
    if not apple_silicon() or version is None or version[0] >= MAC_ARM_MIN:
        return ""
    wheels = ", ".join(f"{name} {ver}" for name, (ver, need) in MAC_ARM_WHEELS.items()
                       if need > version[0])
    return (f"Die lokalen Modelle brauchen auf einem Apple-Silicon-Mac macOS {MAC_ARM_MIN} oder neuer "
            f"(PyTorch 2.15 und onnxruntime ab macOS 14, OpenCV 5.1 ab macOS 15). Dieser Mac hat macOS "
            f"{version[0]}.{version[1]}; für {wheels} gibt es hier kein Paket. "
            "Nach einem Update von macOS lässt sich installieren.")


_gpu_cache: dict = {}


def nvidia_gpu() -> dict | None:
    """Die erste NVIDIA-Karte mit Treiber (``nvidia-smi``), sonst ``None`` (keine Karte, kein
    Treiber, nicht auffindbar). Kurz zwischengespeichert: die Oberflaeche fragt oft."""
    now = time.monotonic()
    if _gpu_cache and now - _gpu_cache["at"] < 30:
        return _gpu_cache["value"]
    value = None
    if platform.system() != "Darwin":
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                **({"creationflags": _NO_WINDOW} if is_windows() else {}))
            line = res.stdout.strip().splitlines()[0] if res.returncode == 0 and res.stdout.strip() else ""
            name, _, driver = (part.strip() for part in line.partition(","))
            if name and re.match(r"^\d+", driver):
                value = {"name": name, "driver": driver, "driver_major": int(driver.split(".")[0])}
        except (OSError, subprocess.SubprocessError, IndexError, ValueError):
            value = None
    _gpu_cache.update(at=now, value=value)
    return value


def gpu_note(backend: str | None) -> str:
    """Ein deutscher Hinweis, wenn eine NVIDIA-Karte da ist, die Modelle aber auf dem Prozessor
    rechnen (oder rechnen werden): der Treiber ist aelter als ``CUDA_MIN_DRIVER``. ``backend`` ist
    das gebaute torch-Backend (``cpu``, ``cu132``) oder ``None``, solange noch nichts gebaut ist:
    dann gilt die Vorhersage nach dem Treiber. Sonst ``""``."""
    gpu = nvidia_gpu()
    if gpu is None or (backend or "").startswith("cu") or gpu["driver_major"] >= CUDA_MIN_DRIVER:
        return ""                                  # CUDA, oder der Treiber ist neu genug
    return (f"NVIDIA-Grafikkarte gefunden ({gpu['name']}, Treiber {gpu['driver']}). Die Modelle "
            f"brauchen für CUDA einen Treiber ab Version {CUDA_MIN_DRIVER}; bis dahin rechnen sie auf dem "
            "Prozessor. Nach einem Treiber-Update die Laufzeit entfernen und neu installieren.")


def requirements_path() -> Path:
    return _package_dir() / "measure" / "requirements-lokal.txt"


def overrides_path() -> Path:
    return _package_dir() / "measure" / "overrides-lokal.txt"


def _requirement_lines(path: Path) -> list[str]:
    """Die Zeilen einer Requirements-Datei ohne Kommentare (auch am Zeilenende), Leerzeilen
    und Leerraum an den Raendern: nur was uv auch liest."""
    lines = []
    for raw in path.read_text("utf-8").splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if line:
            lines.append(line)
    return lines


def requirements_hash() -> str:
    """Pruefsumme der Pins des gewaehlten Satzes (Requirements und Overrides). Ein geaenderter
    Kommentar aendert sie nicht: sonst meldete jede Runtime "Aktualisierung noetig"."""
    digest = hashlib.sha256()
    for path in (requirements_path(), overrides_path()):
        digest.update(f"[{path.name}]\n".encode())
        digest.update("\n".join(_requirement_lines(path)).encode("utf-8") + b"\n")
    return digest.hexdigest()


def source_path() -> Path:
    """Wo der Worker fotocull selbst findet: in der App die als Daten gebuendelten
    Quellen, aus dem Quellbaum die Projektwurzel."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "fotocull-src"      # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ Zustand

def _marker() -> dict | None:
    try:
        return json.loads(marker_path().read_text("utf-8"))
    except (OSError, ValueError):
        return None


def state() -> dict:
    """``none`` (nichts da), ``incomplete`` (Reste ohne Markierung), ``ready``,
    ``update`` (steht, aber die Requirements haben sich geaendert: kein Defekt)."""
    marker = _marker()
    if marker and venv_python().exists():
        stale = marker.get("requirements_sha256") != requirements_hash()
        return {"state": "update" if stale else "ready", "python": marker.get("python"),
                "fotocull": marker.get("fotocull"), "built": marker.get("built"),
                "uv": marker.get("uv"), "torch": marker.get("torch"),
                # None bei einer Laufzeit aus der Zeit vor dieser Angabe
                "torch_backend": marker.get("torch_backend"),
                # Warum es nicht CUDA ist, wenn die Erkennung scheiterte; sonst ""
                "torch_backend_note": marker.get("torch_backend_note") or ""}
    d = runtime_dir()
    # Das Protokoll allein ist kein Rest einer Installation.
    return {"state": "incomplete" if d.exists() and any(p.name != installlog.NAME for p in d.iterdir())
            else "none"}


def usable() -> bool:
    """Kann der Worker laufen? Auch eine veraltete Laufzeit rechnet noch."""
    return state()["state"] in ("ready", "update")


def dir_mb(path: Path, unique: bool = False) -> float:
    """Groesse in MB. Harte Links zaehlen einmal: uv verlinkt seinen Cache ins venv,
    sonst stuende dort das Doppelte. Mit ``unique`` zaehlt jede Datei (Geraet, Inode) einmal,
    auch ohne Link: benennt Hugging Face eine ``.incomplete``-Datei gerade um, sieht der Lauf
    sie nicht an zwei Orten."""
    total = 0
    seen: set[tuple[int, int]] = set()
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            if unique or st.st_nlink > 1:
                                if (st.st_dev, st.st_ino) in seen:
                                    continue
                                seen.add((st.st_dev, st.st_ino))
                            # Belegter Platz wie `du`, nicht die scheinbare Groesse
                            total += getattr(st, "st_blocks", 0) * 512 or st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total / 1e6


def free_mb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / 1e6


# --------------------------------------------------------------- Umgebung

# Windows braucht mehr als PATH und HOME: ohne SYSTEMROOT scheitern Sockets, ohne die
# Benutzerordner Pfade wie ``Path.home()``.
_WIN_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
            "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
            "TEMP", "TMP", "USERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")


def _env_keys(*names: str) -> dict:
    keys = [*names, *(_WIN_ENV if is_windows() else ())]
    return {k: os.environ[k] for k in keys if k in os.environ}


def worker_env(extra: dict | None = None) -> dict:
    """Saubere Umgebung fuer den Worker: nichts aus dem Benutzer-Site, nichts aus
    der eingefrorenen App (DYLD_*, PYTHONHOME), dafuer fotocull selbst."""
    env = _env_keys("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "HTTPS_PROXY", "HTTP_PROXY",
                    "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "HF_HOME", "FOTOCULL_DEVICE",
                    "FOTOCULL_MODELS_DIR")
    env["PYTHONPATH"] = str(source_path())
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"                  # JSON-Zeilen mit Umlauten, auch unter Windows (cp1252)
    # Downloads der Modelle (torch.hub, facexlib, urllib): die Zertifikate von certifi im venv,
    # sofern dort welche liegen und der Benutzer nichts gesetzt hat.
    bundle = netz.venv_cafile(runtime_dir() / "venv")
    if bundle:
        netz.with_ca_env(env, bundle)
    env.update(extra or {})
    return env


def _uv_env() -> dict:
    root = runtime_dir()
    env = _env_keys("PATH", "HOME", "LANG", "TMPDIR", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
                    "NO_PROXY", "SSL_CERT_FILE")
    env.update({
        "UV_NO_CONFIG": "1",                     # keine Einstellungen des Benutzers
        "UV_CACHE_DIR": str(root / "cache"),
        "UV_PYTHON_INSTALL_DIR": str(root / "python"),
        "UV_PYTHON_PREFERENCE": "only-managed",  # ein eigenes Python, nicht das des Systems
        "UV_NO_PROGRESS": "1", "NO_COLOR": "1",
    })
    # uv bringt eigene Wurzelzertifikate mit; SSL_CERT_FILE kommt dazu, damit auch ein Rechner
    # hinter einem Proxy mit eigenem Zertifikat oder ohne Systemzertifikate durchkommt.
    return netz.with_ca_env(env)


# --------------------------------------------------------------- Download

def _download(url: str, dest: Path, sha256: str, progress: Progress, cancel: threading.Event,
              label: str) -> None:
    """Streamen, pruefen, erst dann an den Zielort. Passt die Summe nicht, bleibt nichts liegen."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    digest = hashlib.sha256()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"fotocull/{__version__}"})
        installlog.write(f"Download: {url}")
        try:
            resp_cm = urllib.request.urlopen(req, timeout=60, context=netz.ssl_context())
        except urllib.error.HTTPError as exc:
            raise InstallError(f"{label}: Der Server antwortet mit {exc.code} {exc.reason} ({url}).") from exc
        except (urllib.error.URLError, OSError) as exc:
            why = getattr(exc, "reason", exc)
            hint = (" Die Zertifikate des Servers lassen sich nicht prüfen."
                    if "CERTIFICATE_VERIFY_FAILED" in str(why) else "")
            raise InstallError(f"{label}: Kein Download von {url} möglich ({type(why).__name__}: {why}).{hint}") from exc
        with resp_cm as resp, tmp.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while True:
                if cancel.is_set():
                    raise Cancelled()
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                # Echte Bytes gegen die echte Content-Length des Servers
                progress({"step": "runtime", "label": label, "done": got / 1e6,
                          "total": total / 1e6 or None, "unit": "MB", "phase": "uv"})
        if digest.hexdigest() != sha256:
            raise InstallError("Die Prüfsumme des heruntergeladenen uv stimmt nicht. "
                               "Nichts wurde installiert.")
        replace_file(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def uv_target() -> str | None:
    return UV_TARGETS.get((platform.system(), platform.machine()))


def uv_exe_name() -> str:
    return "uv.exe" if is_windows() else "uv"


def find_uv() -> Path | None:
    """Das eigene, geprueft entpackte uv unter ``runtime/bin``. Ein uv aus dem PATH zaehlt nicht:
    eine andere Fassung kann die Aufloesung (``--torch-backend``) aendern oder gar nicht kennen."""
    own = runtime_dir() / "bin" / uv_exe_name()
    return own if own.is_file() else None


def ensure_uv(progress: Progress, cancel: threading.Event) -> Path:
    """Das fest eingetragene uv: vorhanden oder geladen, gegen die Pruefsumme geprueft, entpackt."""
    uv = find_uv()
    if uv:
        return uv
    target = uv_target()
    if target is None or target not in UV_SHA256:
        raise InstallError(
            f"Für {platform.system()} {platform.machine()} gibt es kein geprüftes uv. "
            "Die lokalen Modelle lassen sich auf diesem System nicht installieren.")
    ext = "zip" if "windows" in target else "tar.gz"
    archive = runtime_dir() / "download" / f"uv-{target}.{ext}"
    _download(UV_URL.format(v=UV_VERSION, target=target, ext=ext), archive, UV_SHA256[target],
              progress, cancel, "Laufzeit laden: uv")
    dest = runtime_dir() / "bin" / ("uv.exe" if ext == "zip" else "uv")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if ext == "zip":
        with zipfile.ZipFile(archive) as z:                # uv.exe liegt oben im Archiv
            if "uv.exe" not in z.namelist():
                raise InstallError("Das Archiv von uv hat nicht den erwarteten Aufbau.")
            with z.open("uv.exe") as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
    else:
        wanted = f"uv-{target}/uv"
        with tarfile.open(archive) as tar:
            member = next((m for m in tar.getmembers() if m.name == wanted and m.isfile()), None)
            if member is None:
                raise InstallError("Das Archiv von uv hat nicht den erwarteten Aufbau.")
            with tar.extractfile(member) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
    dest.chmod(0o755)
    archive.unlink(missing_ok=True)
    return dest


# ------------------------------------------------------------- Unterprozess

def group_kwargs() -> dict:
    """Popen-Argumente, mit denen ein Prozess samt Kindern beendet werden kann: unter
    POSIX eine eigene Sitzung (``os.killpg``), unter Windows eine eigene Prozessgruppe
    (``taskkill /T``)."""
    if is_windows():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _NEW_GROUP)
                | getattr(subprocess, "CREATE_NO_WINDOW", _NO_WINDOW)}
    return {"start_new_session": True}


# Alles, was fotocull in einer eigenen Prozessgruppe gestartet hat (DNG Converter, Worker der
# Laufzeit, uv). Wird der Prozess beendet (SIGTERM des MCP-Servers), raeumt ``kill_all`` sie ab:
# sie haengen sonst als Waisen unter init weiter.
_children: set[subprocess.Popen] = set()
_children_lock = threading.Lock()


def _finished(proc) -> bool:
    try:
        return proc.poll() is not None
    except Exception:                                  # noqa: BLE001 - kein echter Prozess (Test)
        return False


def track(proc: subprocess.Popen) -> subprocess.Popen:
    """Einen mit ``group_kwargs`` gestarteten Prozess fuer ``kill_all`` merken."""
    with _children_lock:
        for old in [p for p in _children if _finished(p)]:
            _children.discard(old)
        _children.add(proc)
    return proc


def kill_all(wait: float = 3.0) -> int:
    """Alle gemerkten Prozessgruppen beenden. Gibt zurueck, wie viele noch liefen."""
    with _children_lock:
        alive = [p for p in _children if not _finished(p)]
        _children.clear()
    threads = [threading.Thread(target=kill_group, args=(p, wait), daemon=True) for p in alive]
    for t in threads:
        t.start()
    for t in threads:
        t.join(wait + 5)
    return len(alive)


def _taskkill(proc: subprocess.Popen) -> None:
    """Windows: den Prozessbaum hart beenden. ``terminate`` traefe nur den einen Prozess."""
    try:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                       timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", _NO_WINDOW))
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()


def kill_group(proc: subprocess.Popen, wait: float = 5.0) -> None:
    """Prozess samt Kindern beenden (uv startet Python, Compiler, ...): unter POSIX
    erst SIGTERM, nach ``wait`` Sekunden SIGKILL; unter Windows ``taskkill /T /F``."""
    if proc.poll() is not None:
        return
    if is_windows():
        _taskkill(proc)
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError, AttributeError):
        proc.terminate()
    try:
        proc.wait(wait)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError, AttributeError):
            proc.kill()
        proc.wait()


class UvLines:
    """Liest die Zeilen von uv (ohne Terminal: kein Balken, nur Zeilen) und macht daraus die
    Bezeichnung des Schritts. Echte Zeilen, keine erfundene Zahl: "Resolved 89 packages",
    "Downloading torch (64.2MiB)", " Downloaded torch", "Prepared 5 packages", "Installed 89 packages"."""

    STARTS = ("Downloading", "Building", "Using CPython", "Installed", "Prepared", "Resolved",
              "Uninstalled", "Audited", "Checked")

    def __init__(self, label: str) -> None:
        self.label = label
        self.text = label
        self.loading: dict[str, str] = {}            # Name -> "torch (64.2MiB)"
        self.loaded = 0
        self.installed = False                       # "Installed N packages" ist gefallen

    def feed(self, line: str) -> None:
        line = line.strip()
        if line.startswith("Downloading "):
            what = line[len("Downloading "):]
            self.loading[what.split(" ", 1)[0]] = what
        elif line.startswith("Downloaded "):
            self.loading.pop(line[len("Downloaded "):].strip(), None)
            self.loaded += 1
            if self.loading:                         # die Zeile von einem, der noch laeuft
                line = "Downloading " + list(self.loading.values())[-1]
            else:
                line = f"{self.loaded} Pakete geladen" if self.loaded > 1 else "1 Paket geladen"
        elif not line.startswith(self.STARTS):
            return
        if line.startswith(("Installed", "Uninstalled")):
            self.installed = True
        self.text = f"{self.label}: {line[:70]}"


def _run(cmd: list[str], env: dict, progress: Progress, cancel: threading.Event,
         label: str, watch: Path | list[Path] | None = None, expect_mb: float = 0.0,
         step: str = "runtime", timeout: float | None = None, phase: str | None = None) -> str:
    """Ein Kommando laufen lassen, seine Ausgabe in Fortschritt uebersetzen.
    Gibt die Ausgabe zurueck. Abbruch beendet den ganzen Prozessbaum. Ein Fehler
    (``InstallError``) traegt das Ende der Ausgabe in ``.tail``; ``timeout`` (Sekunden) beendet
    ein Kommando, das nicht fertig wird.

    Ohne erfundene Summe: ``done`` ist das Wachstum von ``watch`` (bei uv der Cache, in dem nur
    ankommt, was geladen wurde), ``total`` bleibt leer. ``expect_mb`` gibt es nur noch, damit
    alte Aufrufe laufen; es wird nicht mehr gemeldet."""
    installlog.write(f"Kommando ({label}): {' '.join(cmd)}")
    proc = track(subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace", bufsize=1,
                                  **group_kwargs()))
    lines: list[str] = []
    uv = UvLines(label)

    def read() -> None:
        for line in proc.stdout:                      # type: ignore[union-attr]
            line = line.rstrip()
            lines.append(line)
            uv.feed(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    dirs = [watch] if isinstance(watch, Path) else list(watch or [])

    def size() -> float:
        return sum(dir_mb(d) for d in dirs)

    base = size()
    best = 0.0
    started = time.monotonic()
    try:
        while proc.poll() is None:
            if cancel.is_set():
                kill_group(proc)
                raise Cancelled()
            if timeout is not None and time.monotonic() - started > timeout:
                kill_group(proc)
                reader.join(5)
                err = InstallError(f"{label} hat nach {timeout:.0f} Sekunden nicht geantwortet.")
                err.tail = "\n".join(lines[-12:])
                installlog.write(f"{label}: Zeitgrenze erreicht. Ausgabe:\n" + "\n".join(lines[-80:]))
                raise err
            ev = {"step": step, "label": uv.text, "done": 0.0, "total": None, "unit": None}
            if dirs:
                best = max(best, size() - base)       # nie zurueck, auch wenn uv aufraeumt
                ev.update(done=best, unit="MB", phase=phase)
            progress(ev)
            time.sleep(0.7)
    except BaseException:
        kill_group(proc)
        raise
    reader.join(5)
    out = "\n".join(lines)
    if proc.returncode != 0:
        tail = "\n".join(lines[-12:])
        err = InstallError(f"{label} ist fehlgeschlagen (Code {proc.returncode}):\n{tail}")
        err.tail = tail
        installlog.write(f"{label}: Code {proc.returncode}. Ausgabe:\n" + "\n".join(lines[-80:]))
        raise err
    return out


# ------------------------------------------------------------------ Bauen

def _pins(names: tuple[str, ...]) -> list[str]:
    out = []
    for line in requirements_path().read_text("utf-8").splitlines():
        if line.split("==")[0].strip().lower() in names:
            out.append(line.strip())
    return out


def accept_backend(value: str | None) -> str:
    """``value`` (ein von uv genanntes Backend) wenn es in ``TORCH_BACKENDS`` steht, sonst ``cpu``:
    ROCm, XPU, andere CUDA-Fassungen und Unbekanntes sind weder gemessen noch von den gepinnten
    Paketen gedeckt."""
    value = (value or "").strip().lower()
    return value if value in TORCH_BACKENDS else "cpu"


def forced_backend() -> str | None:
    """Der mit FOTOCULL_TORCH_BACKEND erzwungene Wert, ``None`` ohne Angabe. Ein Wert ausserhalb
    von ``TORCH_BACKENDS`` ist ein Fehler mit deutschem Text, kein stilles ``cpu``: wer ein
    Backend verlangt, soll nicht unbemerkt etwas anderes bekommen."""
    raw = os.environ.get(TORCH_BACKEND_ENV, "").strip().lower()
    if not raw:
        return None
    if raw not in TORCH_BACKENDS:
        raise InstallError(
            f"{TORCH_BACKEND_ENV}={raw} wird nicht unterstützt. Möglich sind: {', '.join(TORCH_BACKENDS)}. "
            f"Nur dafür gibt es torch und torchvision in den gepinnten Fassungen, und nur diese "
            f"kennt das mitgelieferte uv {UV_VERSION}.")
    return raw


CHECK_LABEL = "Pakete prüfen – der erste Start von torch kann eine Minute dauern"
CUDA_CHECK_LABEL = "CUDA prüfen"
CUDA_CHECK_FAILED = "CUDA-Erkennung fehlgeschlagen, läuft auf dem Prozessor"


def torch_backend(uv: Path, py: Path, env: dict, progress: Progress | None = None,
                  cancel: threading.Event | None = None) -> tuple[str | None, str]:
    """Welche torch-Fassung gehoert auf diesen Rechner? Gibt ``(backend, hinweis)`` zurueck.
    ``backend`` ist ``None`` auf dem Mac (das PyPI-Rad, Metal inklusive), sonst ein Wert aus ``TORCH_BACKENDS``. ``hinweis`` ist
    leer oder ein deutscher Satz, wenn die Erkennung scheiterte oder etwas Ungeprueftes fand:
    dann steht ``cpu`` da und der Text gehoert in die Markierung und die Oberflaeche.

    uv waehlt selbst anhand von Treiber und Karte (``--torch-backend auto``: CUDA-Treiber
    ueber nvidia-smi bzw. /proc, mit dem hoechsten Index, der die gepinnte torch-Fassung
    fuehrt). Wir lassen es nur aufloesen (``uv pip compile --no-deps``, ohne etwas zu
    installieren), lesen die lokale Version (``torch==2.15.0+cu132``) und geben sie
    ausdruecklich an jeden Aufruf weiter. Das laeuft wie jeder andere Schritt ueber ``_run``:
    mit Fortschritt, abbrechbar, mit Zeitgrenze. FOTOCULL_TORCH_BACKEND erzwingt einen Wert."""
    if platform.system() == "Darwin":
        return None, ""
    forced = forced_backend()
    if forced:
        return forced, ""
    progress = progress or (lambda event: None)
    cancel = cancel or threading.Event()
    progress({"step": "runtime", "label": CUDA_CHECK_LABEL, "done": 0, "total": None, "phase": "cuda"})
    pins = runtime_dir() / "torch-pins.txt"
    pins.parent.mkdir(parents=True, exist_ok=True)
    pins.write_text("\n".join(_pins(("torch", "torchvision"))) + "\n", "utf-8")
    try:
        out = _run([str(uv), "pip", "compile", str(pins), "--no-deps", "--no-build", "--python", str(py),
                    "--torch-backend", "auto", "--color", "never", "-q"],
                   env, progress, cancel, CUDA_CHECK_LABEL, timeout=120)
    except InstallError as exc:
        return "cpu", _detect_note(exc.tail or str(exc))
    except OSError as exc:                                  # uv laesst sich nicht starten
        return "cpu", _detect_note(f"{type(exc).__name__}: {exc}")
    finally:
        pins.unlink(missing_ok=True)
    found = re.search(r"^torch==[^+\s]+\+(\S+)\s*$", out, re.M)
    if not found:
        return "cpu", _detect_note("uv nannte keine torch-Fassung:\n" + "\n".join(out.splitlines()[-6:]))
    seen = found.group(1)
    backend = accept_backend(seen)
    if backend != seen:
        return backend, (f"uv wählte {seen}; dafür gibt es keine geprüften Pakete "
                         f"(möglich: {', '.join(TORCH_BACKENDS)}). Es läuft auf dem Prozessor.")
    return backend, ""


def _detect_note(tail: str) -> str:
    return f"{CUDA_CHECK_FAILED}.\n{tail.strip()}".strip()


def check_disk(weights_mb: float, packages_mb: float = PACKAGES_MB) -> None:
    """Platz vorab: Pakete plus Gewichte, mit 10 % Luft."""
    need = packages_mb + weights_mb
    have = free_mb(runtime_dir())
    if have < need * 1.1:
        raise InstallError(f"Zu wenig freier Platz: {have / 1000:.1f} GB frei, "
                           f"gebraucht werden rund {need / 1000:.1f} GB.")


def build(progress: Progress, cancel: threading.Event, offline: bool = False,
          weights_mb: float = 0.0) -> None:
    """Laufzeit bauen oder auf die festgelegten Versionen bringen. Gibt es das
    venv schon (Aktualisierung), wird es weiterbenutzt."""
    if offline:
        raise InstallError("--offline ist gesetzt: Die Installation braucht das Netz.")
    if install_block():
        raise InstallError(install_block())
    if platform.system() != "Darwin":
        forced_backend()                           # ein ungueltiger Wert scheitert vor dem Download
    check_disk(weights_mb)
    root = runtime_dir()
    root.mkdir(parents=True, exist_ok=True)
    marker_path().unlink(missing_ok=True)          # waehrend des Baus gilt nichts als fertig
    if cancel.is_set():
        raise Cancelled()

    progress({"step": "runtime", "label": "Laufzeit laden: uv", "done": 0, "total": None})
    uv = ensure_uv(progress, cancel)
    env = _uv_env()
    py = venv_python()
    if not py.exists():
        _run([str(uv), "venv", str(root / "venv"), "--python", PYTHON, "--color", "never"],
             env, progress, cancel, "Laufzeit laden: Python", phase="python",
             watch=[root / "python", root / "cache"])
    backend, backend_note = torch_backend(uv, py, env, progress, cancel)
    # Jeder Aufruf, der torch oder torchvision beruehren kann, bekommt dasselbe --torch-backend.
    # --no-build: nur fertige Raeder. Fehlt fuer die neueste Fassung eines Pakets ein Rad
    # (llvmlite, numba, sentencepiece), weicht der Aufloeser auf eine aeltere
    # aus, statt einen Compiler zu verlangen, den ein normaler Rechner nicht hat.
    base = [str(uv), "pip", "install", "--no-build", "--python", str(py), "--color", "never",
            *(["--torch-backend", backend] if backend else [])]
    label = {"cpu": " (Prozessor)", None: ""}.get(backend, f" (NVIDIA CUDA, {backend})")
    if backend_note.startswith(CUDA_CHECK_FAILED):
        label = f" ({CUDA_CHECK_FAILED})"

    def install(label: str, extra: tuple[str, ...] = (), step: str = "packages") -> None:
        # Nur der Cache von uv wird beobachtet: dort landet, was wirklich geladen wurde. Das venv
        # (entpackt, verlinkt) und eine erratene Gesamtgroesse waeren keine ehrliche Zahl.
        _run([*base, *extra, "-r", str(requirements_path()), "--override", str(overrides_path())],
             env, progress, cancel, label, watch=[root / "cache"], step=step,
             phase="reinstall" if extra else None)

    install(f"Pakete installieren{label}")
    progress({"step": "check", "label": CHECK_LABEL})
    python_version, torch_version = _import_check(py)
    installed = installed_backend(torch_version)
    if backend and installed != backend:
        # uv haelt eine schon installierte torch-Fassung fuer erfuellt: ``torch==2.15.0`` passt
        # auf ``2.15.0+cpu`` ("Checked 1 package"), auch wenn --torch-backend cu132 verlangt war.
        # Dann torch und torchvision ausdruecklich neu installieren.
        # Als Teil des Pruefens gemeldet: die Schrittnummer geht nie zurueck.
        install(f"Pakete installieren (torch auf {backend} umstellen)",
                ("--reinstall-package", "torch", "--reinstall-package", "torchvision"), step="check")
        progress({"step": "check", "label": CHECK_LABEL})
        python_version, torch_version = _import_check(py)
        installed = installed_backend(torch_version)
        if installed != backend:
            backend_note = (backend_note + "\n" if backend_note else "") + (
                f"Angefordert war {backend}, installiert ist torch {torch_version}.")
    if cancel.is_set():
        raise Cancelled()
    tmp = marker_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "fotocull": __version__, "requirements_sha256": requirements_hash(),
        "python": python_version, "torch": torch_version,
        # Was wirklich installiert ist (aus torch.__version__), nicht was verlangt war:
        # die Oberflaeche nennt danach CUDA oder Prozessor.
        "torch_backend": installed if backend else "pypi", "torch_backend_note": backend_note,
        "uv": UV_VERSION, "built": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, indent=1), "utf-8")
    replace_file(tmp, marker_path())


def installed_backend(torch_version: str) -> str:
    """Das torch-Backend einer installierten Fassung aus ihrem lokalen Zusatz
    (``2.15.0+cu132`` -> ``cu132``, ``2.15.0+cpu`` -> ``cpu``); ohne Zusatz (PyPI-Rad) ``pypi``."""
    found = re.search(r"\+(\S+)\s*$", torch_version)
    return found.group(1).lower() if found else "pypi"


def _import_check(py: Path) -> tuple[str, str]:
    """Importiert alle Pakete im venv. Gibt (Python-Version, ``torch.__version__``) zurueck."""
    check = subprocess.run([str(py), "-c", "import importlib,sys\n"
                            f"[importlib.import_module(m) for m in {IMPORT_CHECK!r}]\n"
                            "import torch\n"
                            "print(sys.version.split()[0]); print(torch.__version__)"],
                           env=worker_env(), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300,
                           **({"creationflags": _NO_WINDOW} if is_windows() else {}))
    if check.returncode != 0:
        raise InstallError("Die Pakete lassen sich nicht importieren:\n"
                           + (check.stderr or check.stdout)[-600:])
    out = check.stdout.split()
    return out[-2], out[-1]


def remove() -> None:
    """Die Laufzeit samt Cache und Python loeschen. Die Gewichte liegen woanders
    (``models/``) und bleiben."""
    root = runtime_dir()
    # Das Protokoll der Installation bleibt: wer neu installiert, will sehen, was vorher schiefging.
    for child in list(root.iterdir()) if root.is_dir() else []:
        if child.name == installlog.NAME:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
    try:
        root.rmdir()                                   # nur, wenn es leer ist
    except OSError:
        pass
