"""Ein Ersatz fuer den Adobe DNG Converter: dieselben Flags, schreibt kleine DNG-artige
TIFFs mit eingebettetem Preview (conftest.build_dng). Gesteuert ueber Umgebungsvariablen:

- FAKE_DNG_LOG    Datei, in die jeder Aufruf als JSON-Zeile geschrieben wird
- FAKE_DNG_SLEEP  Sekunden warten, bevor etwas entsteht (fuer den Abbruch-Test)
- FAKE_DNG_SKIP   kommagetrennte Namen ohne Endung, fuer die kein DNG entsteht
- FAKE_DNG_NOPREVIEW  1: DNG ohne brauchbaren Preview
"""

import io
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from PIL import Image  # noqa: E402

from conftest import build_dng  # noqa: E402
from fotocull import raw  # noqa: E402


def write_jxl_dng(path: Path) -> None:
    """Ein DNG, wie ein Converter mit Vorgabe 1.7 es schriebe: Sensordaten und Preview als JPEG XL
    (TIFF-Compression 52546), nirgends ein JPEG mit SOI. Reicht, damit der Parser es sehen muss."""
    import struct
    blob = b"\xff\x0a" + b"\x00" * 4000                     # JPEG-XL-Codestream-Signatur
    entries = [(0x0103, 3, 1, 52546), (0x0106, 3, 1, 34892), (0x0112, 3, 1, 1),
               (0x0111, 4, 1, 8 + 2 + 12 * 5 + 4), (0x0117, 4, 1, len(blob))]
    ifd = struct.pack("<H", len(entries))
    for tag, typ, count, value in sorted(entries):
        ifd += struct.pack("<HHII", tag, typ, count, value)
    ifd += struct.pack("<I", 0)
    path.write_bytes(struct.pack("<2sHI", b"II", 42, 8) + ifd + blob)


def main(argv: list[str]) -> int:
    args = argv[1:]
    side, out, files, flags = 0, None, [], []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-side":
            side = int(args[i + 1]); i += 2
        elif a == "-d":
            out = Path(args[i + 1]); i += 2
        elif a.startswith("-"):
            flags.append(a); i += 1
        else:
            files.append(a); i += 1
    if os.environ.get("FAKE_DNG_LOG"):
        with open(os.environ["FAKE_DNG_LOG"], "a") as fh:
            fh.write(json.dumps({"flags": flags, "side": side, "out": str(out),
                                 "files": [Path(f).name for f in files], "pid": os.getpid(),
                                 "argv": [Path(a).name if a in files else a for a in args]}) + "\n")
    time.sleep(float(os.environ.get("FAKE_DNG_SLEEP", "0")))
    skip = set(filter(None, os.environ.get("FAKE_DNG_SKIP", "").split(",")))
    for f in files:
        p = Path(f)
        if p.stem in skip:
            continue
        info = raw.read(p)
        if os.environ.get("FAKE_DNG_JXL") == "1":
            write_jxl_dng(out / f"{p.stem}.dng")
            continue
        if os.environ.get("FAKE_DNG_NOPREVIEW") == "1":
            preview = b"\xff\xd8not-a-jpeg"
        else:
            im = Image.open(io.BytesIO(info.preview)).convert("RGB")
            im.thumbnail((side, side))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            preview = buf.getvalue()
        captured = (info.captured_at or "2026-01-01T00:00:00").replace("-", ":").replace("T", " ")
        build_dng(out / f"{p.stem}.dng", preview, captured=captured,
                  orientation=info.orientation or 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
