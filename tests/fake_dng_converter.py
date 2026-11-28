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
                                 "files": [Path(f).name for f in files], "pid": os.getpid()}) + "\n")
    time.sleep(float(os.environ.get("FAKE_DNG_SLEEP", "0")))
    skip = set(filter(None, os.environ.get("FAKE_DNG_SKIP", "").split(",")))
    for f in files:
        p = Path(f)
        if p.stem in skip:
            continue
        info = raw.read(p)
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
