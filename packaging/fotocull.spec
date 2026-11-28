# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-Beschreibung: App-Bundle (macOS), Ordner mit Exe (Windows) oder Ordner (Linux).

py2app waere der naheliegende Weg gewesen; PyInstaller bringt die Hooks fuer
pyobjc, pywebview und uvicorn mit, und genau daran haengt dieses Bundle.

Gebaut wird immer fuer das System, auf dem PyInstaller laeuft; es gibt kein Cross-Build.
Umgebungsvariable (nur macOS): ``FOTOCULL_ARCH`` = ``arm64`` oder ``x86_64`` (Standard:
die des Rechners). Der Python-Interpreter des Bau-venv muss dazu passen.
"""

import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules

# SPECPATH statt relativer Pfade: sonst haengt der Bau davon ab, aus welchem
# Verzeichnis pyinstaller gerufen wurde, und ".." zeigt einmal auf das Projekt
# und einmal daneben.
ROOT = os.path.dirname(SPECPATH)  # noqa: F821 - von PyInstaller gesetzt

MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"
ARCH = os.environ.get("FOTOCULL_ARCH") or None
if ARCH is not None and (not MAC or ARCH not in ("arm64", "x86_64")):
    raise SystemExit("FOTOCULL_ARCH gilt nur auf macOS und ist arm64 oder x86_64.")

datas = [(os.path.join(ROOT, "fotocull", "static"), "fotocull/static"),
         # Die Requirements der Laufzeit, die die App fuer die lokalen Modelle baut
         # (fotocull/runtime.py liest sie aus dem Bundle).
         # Alle Varianten: runtime.py waehlt zur Laufzeit je nach Rechner (Intel-Mac: eigener Satz).
         *[(os.path.join(ROOT, "fotocull", "measure", f), "fotocull/measure") for f in (
             "requirements-lokal.txt", "overrides-lokal.txt",
             "requirements-lokal-macos-x86_64.txt", "overrides-lokal-macos-x86_64.txt")]]

# Die .py-Quellen von fotocull als Daten (Resources/fotocull-src/fotocull/...): der
# Worker der Laufzeit ist ein eigener Python-Prozess ausserhalb des Bundles und
# importiert fotocull von dort, mit PYTHONPATH (runtime.source_path). torch und
# Freunde bleiben unten ausgeschlossen - sie installiert die App erst auf Wunsch.
for _dir, _subdirs, _files in os.walk(os.path.join(ROOT, "fotocull")):
    _rel = os.path.relpath(_dir, ROOT)
    _subdirs[:] = [d for d in _subdirs if d not in ("__pycache__", "static")]
    datas += [(os.path.join(_dir, f), os.path.join("fotocull-src", _rel))
              for f in _files if f.endswith(".py")]
binaries = []
hiddenimports = [
    "fotocull", "fotocull.app", "fotocull.server", "fotocull.runtime", "fotocull.installer",
    "fotocull.cli", "fotocull.mcpserver", "fotocull.lock",
    # uvicorn laedt seine Bestandteile ueber Strings, der Analysator sieht sie nicht
    *collect_submodules("uvicorn"),
    "anyio._backends._asyncio",
]
# Fensterhuelle und Plattform-Anbindungen. Fehlt eines (z.B. pywebview unter Linux ohne GTK/Qt),
# laeuft das Bundle ohne; app.run oeffnet dann den Browser.
PACKAGES = ["webview"]
if MAC:
    PACKAGES += ["objc", "Foundation", "AppKit", "WebKit", "Quartz", "Vision"]
if WINDOWS:
    PACKAGES += ["clr_loader", "pythonnet"]      # pywebview spricht WebView2 ueber .NET
for package in PACKAGES:
    try:
        d, b, h = collect_all(package)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as exc:            # nicht installiert: Bundle laeuft ohne
        print(f"[spec] {package} nicht eingesammelt: {exc}")

a = Analysis(
    [os.path.join(SPECPATH, "fotocull_app.py")],  # noqa: F821
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    # torch und Freunde bleiben draussen, das Bundle waere mehrere Gigabyte gross. Die
    # Modelle der Messung (torch, pyiqa, onnxruntime, ...) installiert die App auf
    # Wunsch selbst in eine Laufzeit unter ~/.fotocull/runtime (installer.py); sie
    # gehoeren nicht ins Bundle und bleiben hier ausgeschlossen.
    excludes=["tkinter", "pytest", "PyInstaller", "py2app", "numpy.tests",
              "mlx", "mlx_vlm", "torch", "timm", "transformers", "llguidance",
              # Das Extra `lokal`: auch wenn der Bau-venv es hat, kommt es nicht ins Bundle.
              "torchvision", "pyiqa", "insightface", "onnxruntime", "kornia", "einops", "cv2"],
    noarchive=False,
)
pyz = PYZ(a.pure)

# macOS: ein Fenster ohne Terminal, und `<app>/Contents/MacOS/fotocull mcp` spricht trotzdem ueber
# stdio. Windows: die GUI-Exe hat keine brauchbare Standardein-/-ausgabe, darum liegt daneben
# fotocull-cli.exe (Konsole) fuer Kommandozeile und MCP. Linux: eine Konsolen-Exe.
exes = [EXE(pyz, a.scripts, [], exclude_binaries=True, name="fotocull",
            console=not (MAC or WINDOWS), target_arch=ARCH, codesign_identity=None,
            entitlements_file=None)]
if WINDOWS:
    exes.append(EXE(pyz, a.scripts, [], exclude_binaries=True, name="fotocull-cli",
                    console=True, codesign_identity=None, entitlements_file=None))

coll = COLLECT(*exes, a.binaries, a.datas, strip=False, upx=False, name="fotocull")

if MAC:
    app = BUNDLE(
        coll,
        name="fotocull.app",
        icon=os.path.join(SPECPATH, "fotocull.icns"),  # noqa: F821
        bundle_identifier="de.christianzepter.fotocull",
        version="0.1.0",
        info_plist={
            "CFBundleName": "fotocull",
            "CFBundleDisplayName": "fotocull",
            "CFBundleShortVersionString": "0.1.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "13.0",
            # Der Ordner mit den ARWs liegt auf einem Netzlaufwerk oder einer
            # externen Platte: beides fragt macOS beim Prozess ab, der zugreift.
            "NSDesktopFolderUsageDescription":
                "fotocull liest die ARW-Dateien des Shootings.",
            "NSDocumentsFolderUsageDescription":
                "fotocull liest die ARW-Dateien des Shootings.",
            "NSDownloadsFolderUsageDescription":
                "fotocull liest die ARW-Dateien des Shootings.",
            "NSRemovableVolumesUsageDescription":
                "Shootings liegen oft auf einer externen Platte.",
            "NSNetworkVolumesUsageDescription":
                "Shootings liegen auf dem NAS.",
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
    )
