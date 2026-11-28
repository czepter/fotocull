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
import tarfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__, db

# uv: fest eingetragene Fassung. Die Pruefsummen stammen von der Release-Seite
# (die `.sha256`-Dateien der Assets, gegen die Digests der Release-API abgeglichen).
UV_VERSION = "0.13.10"
UV_TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
}
UV_SHA256 = {
    "aarch64-apple-darwin": "e419bf07533bdbf48795fc793601c834dd79db57a8c49ce8e25cfe3a8639958d",
    "x86_64-apple-darwin": "153e03197588204c04fc4c81cc4bafbfa4280222a385e4ee36a87aeec0ae63b4",
    "x86_64-unknown-linux-gnu": "bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c",
    "aarch64-unknown-linux-gnu": "14590f644805a6234ffe071154340669e38137f38e60aa9629690119704107d2",
}
UV_URL = "https://github.com/astral-sh/uv/releases/download/{v}/uv-{target}.tar.gz"

PYTHON = "3.12"
PACKAGES_MB = 3000                       # Schaetzung fuer Pakete, Cache und Python
CPU_INDEX = "https://download.pytorch.org/whl/cpu"
IMPORT_CHECK = ("torch", "torchvision", "transformers", "pyiqa", "onnxruntime", "cv2",
                "timm", "einops", "kornia", "PIL", "numpy")


class InstallError(RuntimeError):
    """Etwas ist schiefgegangen; der Text ist fuer die Oberflaeche gedacht."""


class Cancelled(Exception):
    """Die Installation wurde abgebrochen."""


Progress = Callable[[dict], None]


# ------------------------------------------------------------------ Pfade

def runtime_dir() -> Path:
    return db.STATE / "runtime"


def venv_python() -> Path:
    return runtime_dir() / "venv" / "bin" / "python"


def marker_path() -> Path:
    return runtime_dir() / "ready.json"


def _package_dir() -> Path:
    """Das Paket-Verzeichnis, auch in der eingefrorenen App (dort liegen die
    Datendateien unter sys._MEIPASS/fotocull)."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "fotocull"          # type: ignore[attr-defined]
    return Path(__file__).parent


def requirements_path() -> Path:
    return _package_dir() / "measure" / "requirements-lokal.txt"


def overrides_path() -> Path:
    return _package_dir() / "measure" / "overrides-lokal.txt"


def requirements_hash() -> str:
    digest = hashlib.sha256()
    for path in (requirements_path(), overrides_path()):
        digest.update(path.read_bytes())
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
                "uv": marker.get("uv")}
    d = runtime_dir()
    return {"state": "incomplete" if d.exists() and any(d.iterdir()) else "none"}


def usable() -> bool:
    """Kann der Worker laufen? Auch eine veraltete Laufzeit rechnet noch."""
    return state()["state"] in ("ready", "update")


def dir_mb(path: Path) -> float:
    """Groesse in MB. Harte Links zaehlen einmal: uv verlinkt seinen Cache ins venv,
    sonst stuende dort das Doppelte."""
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
                            if st.st_nlink > 1:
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

def worker_env(extra: dict | None = None) -> dict:
    """Saubere Umgebung fuer den Worker: nichts aus dem Benutzer-Site, nichts aus
    der eingefrorenen App (DYLD_*, PYTHONHOME), dafuer fotocull selbst."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
                                        "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                                        "SSL_CERT_FILE", "HF_HOME", "FOTOCULL_DEVICE",
                                        "FOTOCULL_MODELS_DIR") if k in os.environ}
    env["PYTHONPATH"] = str(source_path())
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra or {})
    return env


def _uv_env() -> dict:
    root = runtime_dir()
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "HTTPS_PROXY",
                                        "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE")
           if k in os.environ}
    env.update({
        "UV_NO_CONFIG": "1",                     # keine Einstellungen des Benutzers
        "UV_CACHE_DIR": str(root / "cache"),
        "UV_PYTHON_INSTALL_DIR": str(root / "python"),
        "UV_PYTHON_PREFERENCE": "only-managed",  # ein eigenes Python, nicht das des Systems
        "UV_NO_PROGRESS": "1", "NO_COLOR": "1",
    })
    return env


# --------------------------------------------------------------- Download

def _download(url: str, dest: Path, sha256: str, progress: Progress, cancel: threading.Event,
              label: str) -> None:
    """Streamen, pruefen, erst dann an den Zielort. Passt die Summe nicht, bleibt nichts liegen."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    digest = hashlib.sha256()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"fotocull/{__version__}"})
        with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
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
                progress({"step": "runtime", "label": label, "done": got / 1e6,
                          "total": total / 1e6 or None, "unit": "MB"})
        if digest.hexdigest() != sha256:
            raise InstallError("Die Prüfsumme des heruntergeladenen uv stimmt nicht. "
                               "Nichts wurde installiert.")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def uv_target() -> str | None:
    return UV_TARGETS.get((platform.system(), platform.machine()))


def find_uv() -> Path | None:
    own = runtime_dir() / "bin" / "uv"
    if own.is_file():
        return own
    found = shutil.which("uv")
    return Path(found) if found else None


def ensure_uv(progress: Progress, cancel: threading.Event) -> Path:
    """uv aus dem PATH, sonst die fest eingetragene Fassung, geprueft und entpackt."""
    uv = find_uv()
    if uv:
        return uv
    target = uv_target()
    if target is None or target not in UV_SHA256:
        raise InstallError(
            f"Für {platform.system()} {platform.machine()} gibt es kein geprüftes uv. "
            "Installiere uv selbst (https://docs.astral.sh/uv/) und versuche es noch einmal.")
    archive = runtime_dir() / "download" / f"uv-{target}.tar.gz"
    _download(UV_URL.format(v=UV_VERSION, target=target), archive, UV_SHA256[target],
              progress, cancel, "Laufzeit laden: uv")
    wanted = f"uv-{target}/uv"
    dest = runtime_dir() / "bin" / "uv"
    dest.parent.mkdir(parents=True, exist_ok=True)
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

def kill_group(proc: subprocess.Popen, wait: float = 5.0) -> None:
    """Prozess samt Kindern beenden (uv startet Python, Compiler, ...): erst
    SIGTERM, nach ``wait`` Sekunden SIGKILL."""
    if proc.poll() is not None:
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


def _run(cmd: list[str], env: dict, progress: Progress, cancel: threading.Event,
         label: str, watch: Path | None = None, expect_mb: float = 0.0,
         step: str = "runtime") -> str:
    """Ein Kommando laufen lassen, seine Ausgabe in Fortschritt uebersetzen.
    Gibt die Ausgabe zurueck. Abbruch beendet den ganzen Prozessbaum."""
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, start_new_session=True)
    lines: list[str] = []
    current = {"label": label}

    def read() -> None:
        for line in proc.stdout:                      # type: ignore[union-attr]
            line = line.rstrip()
            lines.append(line)
            # uv: "Downloading torch (700.1MiB)", "Using CPython 3.12.x", "Installed 60 packages"
            low = line.strip()
            if low.startswith(("Downloading", "Building", "Using CPython", "Installed",
                               "Prepared", "Resolved")):
                current["label"] = f"{label}: {low[:70]}"

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    base = dir_mb(watch) if watch else 0.0
    try:
        while proc.poll() is None:
            if cancel.is_set():
                kill_group(proc)
                raise Cancelled()
            done = (dir_mb(watch) - base) if watch else 0.0
            progress({"step": step, "label": current["label"], "done": max(0.0, done),
                      "total": expect_mb or None, "unit": "MB" if watch else None})
            time.sleep(0.7)
    except BaseException:
        kill_group(proc)
        raise
    reader.join(5)
    out = "\n".join(lines)
    if proc.returncode != 0:
        tail = "\n".join(lines[-12:])
        raise InstallError(f"{label} ist fehlgeschlagen (Code {proc.returncode}):\n{tail}")
    return out


# ------------------------------------------------------------------ Bauen

def _pins(names: tuple[str, ...]) -> list[str]:
    out = []
    for line in requirements_path().read_text("utf-8").splitlines():
        if line.split("==")[0].strip().lower() in names:
            out.append(line.strip())
    return out


def wants_cpu_torch() -> bool:
    """Linux ohne NVIDIA-Karte: der CPU-Index spart rund 2 GB CUDA-Bibliotheken."""
    return platform.system() == "Linux" and shutil.which("nvidia-smi") is None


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
             env, progress, cancel, "Laufzeit laden: Python", watch=root, expect_mb=60)
    base = [str(uv), "pip", "install", "--python", str(py), "--color", "never"]
    if wants_cpu_torch():
        _run([*base, "--index-url", CPU_INDEX, *_pins(("torch", "torchvision"))],
             env, progress, cancel, "Pakete installieren: torch (CPU)", watch=root,
             expect_mb=PACKAGES_MB, step="packages")
    _run([*base, "-r", str(requirements_path()), "--override", str(overrides_path())],
         env, progress, cancel, "Pakete installieren", watch=root, expect_mb=PACKAGES_MB, step="packages")

    check = subprocess.run([str(py), "-c", "import importlib,sys\n"
                            f"[importlib.import_module(m) for m in {IMPORT_CHECK!r}]\n"
                            "print(sys.version.split()[0])"],
                           env=worker_env(), capture_output=True, text=True, timeout=300)
    if check.returncode != 0:
        raise InstallError("Die Pakete lassen sich nicht importieren:\n"
                           + (check.stderr or check.stdout)[-600:])
    if cancel.is_set():
        raise Cancelled()
    tmp = marker_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "fotocull": __version__, "requirements_sha256": requirements_hash(),
        "python": check.stdout.strip(), "uv": UV_VERSION,
        "built": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, indent=1), "utf-8")
    os.replace(tmp, marker_path())


def remove() -> None:
    """Die Laufzeit samt Cache und Python loeschen. Die Gewichte liegen woanders
    (``models/``) und bleiben."""
    shutil.rmtree(runtime_dir(), ignore_errors=True)
