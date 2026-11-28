# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-Beschreibung fuer das App-Bundle.

py2app waere der naheliegende Weg gewesen; PyInstaller bringt die Hooks fuer
pyobjc, pywebview und uvicorn mit, und genau daran haengt dieses Bundle.
"""

import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

# SPECPATH statt relativer Pfade: sonst haengt der Bau davon ab, aus welchem
# Verzeichnis pyinstaller gerufen wurde, und ".." zeigt einmal auf das Projekt
# und einmal daneben.
ROOT = os.path.dirname(SPECPATH)  # noqa: F821 - von PyInstaller gesetzt

datas = [(os.path.join(ROOT, "fotocull", "static"), "fotocull/static"),
         # Die Requirements der Laufzeit, die die App fuer die lokalen Modelle baut
         # (fotocull/runtime.py liest sie aus dem Bundle).
         (os.path.join(ROOT, "fotocull", "measure", "requirements-lokal.txt"), "fotocull/measure"),
         (os.path.join(ROOT, "fotocull", "measure", "overrides-lokal.txt"), "fotocull/measure")]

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
    # uvicorn laedt seine Bestandteile ueber Strings, der Analysator sieht sie nicht
    *collect_submodules("uvicorn"),
    "anyio._backends._asyncio",
]
for package in ("webview", "objc", "Foundation", "AppKit", "WebKit", "Quartz", "Vision"):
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
    # Das lokale Modell bleibt draussen: mlx-vlm zieht torch und transformers
    # nach, das Bundle waere mehrere Gigabyte gross. `backends.available()`
    # faengt den fehlenden Import ab, die App bietet `fastvlm` dann schlicht
    # nicht an. Die Modelle der Messung (torch, pyiqa, ...) installiert die App
    # auf Wunsch selbst in eine Laufzeit unter ~/.fotocull/runtime (installer.py);
    # sie gehoeren nicht ins Bundle und bleiben hier ausgeschlossen.
    excludes=["tkinter", "pytest", "PyInstaller", "py2app", "numpy.tests",
              "mlx", "mlx_vlm", "torch", "timm", "transformers", "llguidance",
              # Das Extra `lokal`: auch wenn der Bau-venv es hat, kommt es nicht ins Bundle.
              "torchvision", "pyiqa", "insightface", "onnxruntime", "kornia", "einops", "cv2"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="fotocull",
          console=False, target_arch=None, codesign_identity=None,
          entitlements_file=None)

coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="fotocull")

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
