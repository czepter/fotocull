"""Wo die Gewichte liegen und wie Dateien dorthin kommen.

Der Download ist aus Facets ``models/weights.py`` uebernommen (MIT, Copyright
(c) 2026 Nicolas Coevoet): in eine Temporaerdatei, SHA-256 pruefen, dann atomar
umbenennen. Ein halber Download wird so nie als Gewicht geladen.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.request

from pathlib import Path

from .. import db, netz
from ..pathutil import replace_file

ENV = "FOTOCULL_MODELS_DIR"
TIMEOUT = 60
ATTEMPTS = 3


def models_dir(cfg: dict | None = None) -> Path:
    """``measure.models_dir`` aus der Konfiguration, sonst ``$FOTOCULL_MODELS_DIR``,
    sonst ``~/.fotocull/models``. ``db.STATE`` wird beim Aufruf gelesen, damit
    Tests den Zustand umlenken koennen."""
    given = ((cfg or {}).get("measure") or {}).get("models_dir") or os.environ.get(ENV)
    return Path(given).expanduser() if given else db.STATE / "models"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _transient(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    return isinstance(exc, (ConnectionError, TimeoutError, urllib.error.URLError))


def download(url: str, dest: Path, sha256: str | None = None) -> Path:
    """``url`` nach ``dest`` laden. Passt die Pruefsumme nicht, bleibt nichts liegen."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".part")
    os.close(fd)
    try:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(url, timeout=TIMEOUT, context=netz.ssl_context()) as resp, \
                        open(tmp, "wb") as out:
                    shutil.copyfileobj(resp, out, 1 << 20)
                    got = out.tell()
                    declared = resp.headers.get("Content-Length")
                if declared and declared.strip().isdigit() and got != int(declared):
                    raise ConnectionError(f"{url}: abgeschnitten ({got} von {declared} Bytes)")
                break
            except Exception as exc:                       # noqa: BLE001
                if attempt == ATTEMPTS or not _transient(exc):
                    raise
                time.sleep(2 ** attempt)
        if sha256 and sha256_of(Path(tmp)) != sha256:
            raise ValueError(f"{url}: Pruefsumme stimmt nicht - Datei verworfen")
        replace_file(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return dest
