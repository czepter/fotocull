"""Loesen sich die gepinnten Requirements auf jeder Plattform zu fertigen Raedern auf?

Der Aufruf der Laufzeit nimmt ``--no-build``: fehlt fuer die neueste Fassung eines Pakets ein Rad,
weicht uv auf eine aeltere aus, statt zu kompilieren. Dieser Test rechnet das fuer jede Plattform
nach (``uv pip compile``, ohne etwas zu installieren) und prueft ausserdem, dass die Aufloesung
mit und ohne ``--no-build`` dieselbe ist. Sonst fehlt in den Requirements ein Pin, und die
Installation haette je nach Stand des PyPI eine andere Fassung als die gemessene.

Braucht Netz und uv in genau der Fassung ``runtime.UV_VERSION`` (``FOTOCULL_TEST_UV`` oder PATH);
ohne eins von beiden wird uebersprungen.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from fotocull import runtime

pytestmark = pytest.mark.network

MEASURE = Path(__file__).parent.parent / "fotocull" / "measure"
INTEL = (MEASURE / "requirements-lokal-macos-x86_64.txt", MEASURE / "overrides-lokal-macos-x86_64.txt")
NORMAL = (MEASURE / "requirements-lokal.txt", MEASURE / "overrides-lokal.txt")


def _uv() -> str:
    uv = os.environ.get("FOTOCULL_TEST_UV") or shutil.which("uv")
    if not uv:
        pytest.skip("kein uv (FOTOCULL_TEST_UV setzen)")
    try:
        out = subprocess.run([uv, "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("uv laesst sich nicht starten")
    if f"uv {runtime.UV_VERSION} " not in out + " ":
        pytest.skip(f"uv {runtime.UV_VERSION} noetig, gefunden: {out.strip()}")
    return uv


def _netz() -> None:
    try:
        socket.create_connection(("pypi.org", 443), timeout=5).close()
    except OSError:
        pytest.skip("kein Netz zum PyPI")


@pytest.fixture(scope="module")
def compile_uv(tmp_path_factory):
    uv = _uv()
    _netz()
    cache = Path(os.environ.get("FOTOCULL_TEST_UV_CACHE") or tmp_path_factory.mktemp("uvcache"))

    def run(files, platform: str, backend: str | None = None, no_build: bool = True,
            macos: str | None = None) -> dict[str, str]:
        cmd = [uv, "pip", "compile", str(files[0]), "--override", str(files[1]),
               "--python-platform", platform, "--python-version", runtime.PYTHON,
               "--color", "never", "-q", *(["--no-build"] if no_build else []),
               *(["--torch-backend", backend] if backend else [])]
        env = {**os.environ, "UV_NO_CONFIG": "1", "UV_CACHE_DIR": str(cache)}
        if macos:
            env["MACOSX_DEPLOYMENT_TARGET"] = macos          # uv liest die Mindestversion daraus
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        assert res.returncode == 0, f"{' '.join(cmd)}\n{res.stderr[-1500:]}"
        return dict(re.findall(r"^([A-Za-z0-9_.\-]+)==(\S+)\s*$", res.stdout, re.M))

    return run


# (Name, Dateien, Plattform, torch-Backend, macOS-Mindestversion, Tag von torch)
FAELLE = [
    ("intel-mac", INTEL, "x86_64-apple-darwin", None, "13.0", None),
    ("apple-silicon-macos15", NORMAL, "aarch64-apple-darwin", None, "15.0", None),
    ("linux-cpu", NORMAL, "x86_64-unknown-linux-gnu", "cpu", None, "+cpu"),
    ("linux-cu132", NORMAL, "x86_64-unknown-linux-gnu", "cu132", None, "+cu132"),
    ("windows-cpu", NORMAL, "x86_64-pc-windows-msvc", "cpu", None, "+cpu"),
    ("windows-cu132", NORMAL, "x86_64-pc-windows-msvc", "cu132", None, "+cu132"),
]


@pytest.mark.parametrize("name,files,platform,backend,macos,tag", FAELLE, ids=[f[0] for f in FAELLE])
def test_die_requirements_loesen_sich_zu_fertigen_raedern_auf(compile_uv, name, files, platform,
                                                              backend, macos, tag):
    wheels = compile_uv(files, platform, backend, True, macos)
    pins = dict(re.findall(r"^([A-Za-z0-9_.\-]+)==(\S+)", files[0].read_text("utf-8"), re.M))
    for pkg, ver in pins.items():                       # die gepinnten Pakete selbst
        got = wheels.get(pkg) or wheels.get(pkg.lower())
        assert got is not None and got.split("+")[0] == ver, (pkg, ver, got)
    if tag:
        assert wheels["torch"].endswith(tag) and wheels["torchvision"].endswith(tag)
    # Ohne --no-build darf nichts anderes herauskommen: sonst ist die neueste Fassung eines
    # mitgezogenen Pakets hier nur Quelltext, und ihm fehlt ein Pin.
    assert compile_uv(files, platform, backend, False, macos) == wheels


def test_der_intel_satz_pinnt_die_pakete_ohne_rad_fuer_macos_x86_64(compile_uv):
    wheels = compile_uv(INTEL, "x86_64-apple-darwin", None, True, "13.0")
    assert (wheels["llvmlite"], wheels["numba"], wheels["sentencepiece"]) == ("0.45.1", "0.62.1", "0.2.2")


def test_apple_silicon_unter_macos_14_findet_kein_opencv_rad(compile_uv):
    """Die Grenze von ``MAC_ARM_MIN``: OpenCV 5.1 gibt es erst ab macOS 15."""
    with pytest.raises(AssertionError, match="opencv-python-headless"):
        compile_uv(NORMAL, "aarch64-apple-darwin", None, True, "14.0")


def test_uv_kennt_jedes_erlaubte_torch_backend_und_cu134_nicht():
    """Die Liste ``TORCH_BACKENDS`` ist die Schnittmenge aus dem Index und dem, was uv kennt."""
    uv = _uv()
    out = subprocess.run([uv, "pip", "install", "--help"], capture_output=True, text=True,
                         timeout=60).stdout
    known = set(re.findall(r"\b(cpu|cu\d+|rocm[\d.]+|xpu)\b",
                           out[out.index("--torch-backend"):][:1500]))
    assert set(runtime.TORCH_BACKENDS) <= known
    assert "cu134" not in known              # der Index hat es, uv 0.13.10 nicht: darum nicht erlaubt
