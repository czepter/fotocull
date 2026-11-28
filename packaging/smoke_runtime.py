"""Rauchtest der Laufzeit-Installation, ohne die rund 3 GB Pakete zu laden.

Prueft mit dem fest eingetragenen uv (nicht dem aus dem PATH) und dem echten Netz:

1. ``runtime.ensure_uv``: Download des uv fuer dieses System, Pruefsumme, Entpacken.
2. ``uv venv`` mit dem von uv geholten Python 3.12 (unter Windows ``venv\\Scripts\\python.exe``).
3. ``runtime.torch_backend``: die CUDA-Erkennung ueber ``uv pip compile --torch-backend auto``.
   Auf einem Rechner ohne NVIDIA-Karte muss ``cpu`` herauskommen, ohne Hinweis.
4. Die Aufloesung der festgelegten Pakete (``uv pip compile ... --no-build``) fuer ``cpu`` und fuer
   ``cu132``: nur fertige Raeder, torch und torchvision in den gepinnten Fassungen.
5. ``runtime.check_disk``/``free_mb`` und ``kill_group`` an einem echten Prozessbaum.

Der Zustand liegt in einem eigenen Heimatverzeichnis, nie im echten.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def fail(msg: str) -> None:
    print(f"FEHLER: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(1)


def ok(msg: str) -> None:
    print(f"ok  {msg}", flush=True)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="fotocull-rt-") as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
        os.environ.pop("FOTOCULL_TORCH_BACKEND", None)

        from fotocull import db, runtime

        db.STATE = home / ".fotocull"
        events: list[dict] = []
        cancel = threading.Event()

        # 1. uv
        uv = runtime.ensure_uv(events.append, cancel)
        if uv.name != runtime.uv_exe_name() or not uv.is_file():
            fail(f"uv nicht entpackt: {uv}")
        version = subprocess.run([str(uv), "--version"], capture_output=True, text=True, timeout=60).stdout
        if runtime.UV_VERSION not in version:
            fail(f"uv meldet {version!r}, erwartet {runtime.UV_VERSION}")
        ok(f"ensure_uv: {version.strip()} ({runtime.uv_target()}, Pruefsumme stimmt)")
        if runtime.find_uv() != uv:
            fail("find_uv findet das entpackte uv nicht")

        # 2. venv
        env = runtime._uv_env()
        root = runtime.runtime_dir()
        runtime._run([str(uv), "venv", str(root / "venv"), "--python", runtime.PYTHON, "--color", "never"],
                     env, events.append, cancel, "Laufzeit laden: Python", watch=root, expect_mb=60,
                     timeout=600)
        py = runtime.venv_python()
        if not py.is_file():
            fail(f"venv ohne {py}")
        out = subprocess.run([str(py), "-c", "import sys; print(sys.version.split()[0])"],
                             capture_output=True, text=True, timeout=60, env=runtime.worker_env()).stdout
        if not out.startswith(runtime.PYTHON):
            fail(f"venv-Python meldet {out!r}")
        ok(f"uv venv: {py} ({out.strip()})")

        # 3. CUDA-Erkennung
        backend, note = runtime.torch_backend(uv, py, env, events.append, cancel)
        nvidia = runtime.nvidia_gpu()
        print(f"    nvidia_gpu: {nvidia}", flush=True)
        if nvidia is None and (backend != "cpu" or note):
            fail(f"ohne NVIDIA-Karte muss cpu ohne Hinweis herauskommen: {backend!r} {note!r}")
        ok(f"torch_backend: {backend!r}, Hinweis {note!r}")

        # 4. Aufloesung der gepinnten Pakete
        for want in ("cpu", "cu132"):
            cmd = [str(uv), "pip", "compile", str(runtime.requirements_path()), "--override",
                   str(runtime.overrides_path()), "--python", str(py), "--python-platform",
                   "x86_64-pc-windows-msvc", "--torch-backend", want, "--no-build", "--color", "never", "-q"]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=900)
            if res.returncode != 0:
                fail(f"uv pip compile ({want}) scheitert:\n{res.stderr[-2000:]}")
            wheels = dict(re.findall(r"^([A-Za-z0-9_.\-]+)==(\S+)\s*$", res.stdout, re.M))
            pins = dict(re.findall(r"^([A-Za-z0-9_.\-]+)==(\S+)", runtime.requirements_path().read_text("utf-8"), re.M))
            for pkg, ver in pins.items():
                got = wheels.get(pkg) or wheels.get(pkg.lower())
                if got is None or got.split("+")[0] != ver:
                    fail(f"{want}: {pkg} soll {ver} sein, ist {got}")
            if not (wheels["torch"].endswith("+" + want) and wheels["torchvision"].endswith("+" + want)):
                fail(f"{want}: torch {wheels['torch']}, torchvision {wheels['torchvision']}")
            ok(f"Aufloesung {want}: torch {wheels['torch']}, {len(wheels)} Pakete, nur fertige Raeder")

        # 5. Platz und Prozessbaum
        free = runtime.free_mb(runtime.runtime_dir())
        if free <= 0:
            fail(f"free_mb: {free}")
        runtime.check_disk(0.0, packages_mb=1.0)
        ok(f"free_mb: {free / 1000:.1f} GB frei, check_disk laeuft")
        child = ("import subprocess, sys, time; "
                 "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); time.sleep(120)")
        proc = runtime.track(subprocess.Popen([sys.executable, "-c", child], **runtime.group_kwargs()))
        time.sleep(2)
        started = time.monotonic()
        runtime.kill_group(proc, 5)
        if proc.poll() is None:
            fail("kill_group hat den Prozess nicht beendet")
        ok(f"kill_group beendet den Prozessbaum in {time.monotonic() - started:.1f} s")
    print("\nAlles in Ordnung.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
