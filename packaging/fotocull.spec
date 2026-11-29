# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-Beschreibung: App-Bundle (macOS), Ordner mit Exe (Windows).

py2app waere der naheliegende Weg gewesen; PyInstaller bringt die Hooks fuer
pyobjc, pywebview und uvicorn mit, und genau daran haengt dieses Bundle.

Gebaut wird immer fuer das System, auf dem PyInstaller laeuft; es gibt kein Cross-Build.
macOS: nur Apple Silicon (arm64); Intel-Macs werden nicht unterstuetzt.
"""

import os
import platform
import sys

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

# SPECPATH statt relativer Pfade: sonst haengt der Bau davon ab, aus welchem
# Verzeichnis pyinstaller gerufen wurde, und ".." zeigt einmal auf das Projekt
# und einmal daneben.
ROOT = os.path.dirname(SPECPATH)  # noqa: F821 - von PyInstaller gesetzt

MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"
if MAC and platform.machine() != "arm64":
    raise SystemExit("Das macOS-Bundle gibt es nur fuer Apple Silicon (arm64); Intel-Macs werden nicht unterstuetzt.")

datas = [(os.path.join(ROOT, "fotocull", "static"), "fotocull/static"),
         # Die Requirements der Laufzeit, die die App fuer die lokalen Modelle baut
         # (fotocull/runtime.py liest sie aus dem Bundle).
         *[(os.path.join(ROOT, "fotocull", "measure", f), "fotocull/measure") for f in (
             "requirements-lokal.txt", "overrides-lokal.txt")],
         # Zertifikate fuer HTTPS (fotocull/netz.py): cacert.pem von certifi, sonst zeigt das
         # OpenSSL des Bau-Pythons auf einen Ordner, den es auf dem Mac des Benutzers nicht gibt.
         *collect_data_files("certifi")]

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
    "fotocull.cli", "fotocull.mcpserver", "fotocull.lock", "fotocull.netz", "fotocull.installlog",
    "certifi",
    # uvicorn laedt seine Bestandteile ueber Strings, der Analysator sieht sie nicht
    *collect_submodules("uvicorn"),
    "anyio._backends._asyncio",
]
# Fensterhuelle und Plattform-Anbindungen. Fehlt eines (z.B. WebView2 unter Windows),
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
# fotocull-cli.exe (Konsole) fuer Kommandozeile und MCP.
ICO = os.path.join(SPECPATH, "fotocull.ico") if WINDOWS else None  # noqa: F821
exes = [EXE(pyz, a.scripts, [], exclude_binaries=True, name="fotocull",
            console=not (MAC or WINDOWS), icon=ICO, codesign_identity=None,
            entitlements_file=None)]
if WINDOWS:
    exes.append(EXE(pyz, a.scripts, [], exclude_binaries=True, name="fotocull-cli",
                    console=True, icon=ICO, codesign_identity=None, entitlements_file=None))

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
