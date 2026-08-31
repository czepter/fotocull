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

datas = [(os.path.join(ROOT, "fotocull", "static"), "fotocull/static")]
binaries = []
hiddenimports = [
    "fotocull", "fotocull.app", "fotocull.server",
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
    # nicht an. Wer lokal bewerten will, nimmt die CLI aus dem venv.
    excludes=["tkinter", "pytest", "PyInstaller", "py2app", "numpy.tests",
              "mlx", "mlx_vlm", "torch", "timm", "transformers", "llguidance"],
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
