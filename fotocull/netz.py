"""HTTPS aus der App heraus: Zertifikate, die auch in der eingefrorenen App stimmen.

Das Python im DMG (setup-python, macOS) zeigt mit seinem OpenSSL auf ein Verzeichnis des
Baurechners, das auf einem fremden Mac fehlt. Ohne eigene Zertifikate scheitert dann jeder
``urlopen`` mit CERTIFICATE_VERIFY_FAILED. Darum bringt die App das Bundle von certifi mit
und gibt es ausdruecklich weiter: an ``urlopen`` (``ssl_context``) und an die Kindprozesse
(``SSL_CERT_FILE``, aber nur, wo der Benutzer nichts eigenes gesetzt hat).
"""

from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path


def cafile() -> str | None:
    """Der Pfad zu ``cacert.pem`` von certifi, sonst ``None`` (nicht installiert oder die Datei fehlt)."""
    candidates: list[Path] = []
    try:
        import certifi

        candidates.append(Path(certifi.where()))
    except Exception:                                  # noqa: BLE001 - nicht da oder defekt
        pass
    if getattr(sys, "frozen", False):                  # PyInstaller legt die Datei unter _MEIPASS/certifi ab
        candidates.append(Path(getattr(sys, "_MEIPASS", "")) / "certifi" / "cacert.pem")
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def ssl_context() -> ssl.SSLContext:
    """Der Kontext fuer jeden ``urlopen`` der App: das Bundle von certifi, sonst die
    Standardorte des Systems. Mit certifi zaehlen nur dessen Zertifikate, nicht die des
    Rechners: so haengt es nicht davon ab, wohin das gebaute OpenSSL zeigt."""
    path = cafile()
    if path:
        return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


def _usable(path: str | None) -> bool:
    """Eine Zertifikatsdatei, die es gibt und nicht leer ist."""
    try:
        return bool(path) and Path(path).is_file() and Path(path).stat().st_size > 0
    except OSError:
        return False


def with_ca_env(env: dict, bundle: str | None = None) -> dict:
    """``env`` mit ``SSL_CERT_FILE`` auf ``bundle`` (Standard: certifi dieser App), aber nur,
    wenn der Benutzer keines gesetzt hat: was er eingestellt hat (Firmen-Proxy mit eigener
    Stelle), gilt weiter. Eine Angabe, die auf nichts zeigt (Datei fehlt oder ist leer), zaehlt
    nicht: uv 0.13 ersetzt damit seine eigenen Wurzeln und scheitert an jedem Server
    (``UnknownIssuer``). Die Angabe wird dann ersetzt, ohne Bundle entfernt. Aendert ``env``
    und gibt es zurueck."""
    if _usable(env.get("SSL_CERT_FILE")):
        return env
    bundle = bundle if bundle is not None else cafile()
    if _usable(bundle):
        env["SSL_CERT_FILE"] = bundle
    else:
        env.pop("SSL_CERT_FILE", None)
    return env


def venv_cafile(venv: Path) -> str | None:
    """``cacert.pem`` von certifi im venv der Laufzeit (``Lib`` unter Windows, ``lib/pythonX.Y``
    sonst), ``None`` wenn dort keines liegt."""
    patterns = ("Lib/site-packages/certifi/cacert.pem", "lib/python*/site-packages/certifi/cacert.pem")
    for pattern in patterns:
        for found in sorted(venv.glob(pattern)):
            if found.is_file():
                return str(found)
    return None


def diagnose() -> dict:
    """Was ``ssl`` an Standardorten sucht und ob es sie gibt; fuer ``fotocull diag`` und den CI-Lauf."""
    paths = ssl.get_default_verify_paths()
    def exists(p: str | None) -> bool | None:
        return None if not p else os.path.exists(p)

    return {
        "openssl": ssl.OPENSSL_VERSION,
        "cafile": paths.cafile, "cafile_exists": exists(paths.cafile),
        "capath": paths.capath, "capath_exists": exists(paths.capath),
        "openssl_cafile_env": paths.openssl_cafile_env, "openssl_cafile": paths.openssl_cafile,
        "openssl_cafile_exists": exists(paths.openssl_cafile),
        "openssl_capath_env": paths.openssl_capath_env, "openssl_capath": paths.openssl_capath,
        "openssl_capath_exists": exists(paths.openssl_capath),
        "SSL_CERT_FILE": os.environ.get("SSL_CERT_FILE"), "SSL_CERT_DIR": os.environ.get("SSL_CERT_DIR"),
        "certifi_cafile": cafile(),
    }
