"""Kommandozeile. Jede Stufe einzeln aufrufbar (Design, Abschnitt 4)."""

from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

from . import installlog, netz, plattform
from . import cluster, config, db, export, index, lock, measure, runtime, score, select, server, technical


def _progress(done: int, total: int, current: str) -> None:
    print(f"\r{done}/{total} {current[:40]:40s}", end="", file=sys.stderr, flush=True)
    if done == total:
        print(file=sys.stderr)


def _load(args) -> dict:
    """Konfiguration des Shootings; ``--genre`` wird dort festgehalten, damit die
    folgenden Stufen dieselbe Arbeitsweise sehen."""
    cfg = config.load(args.shoot)
    if getattr(args, "offline", False):
        cfg["offline"] = True              # sperrt nur Installation und Downloads
    genre = getattr(args, "genre", None)
    if genre:
        config.save(args.shoot / "fotocull.toml", "shoot", {"genre": genre})
        cfg["shoot"]["genre"] = genre
    return cfg


def cmd_scan(args) -> int:
    with lock.shoot_lock(args.shoot):       # ein Lauf je Shooting, auch gegen die Oberfläche
        return _scan(args)


def _scan(args) -> int:
    shoot = args.shoot
    cfg = _load(args)
    con = db.connect(shoot)
    total, notes = index.run(shoot, con, cfg, _progress, retry_failed=args.retry_dng)
    print(f"Eingelesen: {total} neu")
    measured, tnotes = technical.run(shoot, con, cfg, _progress)
    print(f"Technik: {measured} auf Schärfe geprüft")
    if measure.is_enabled(cfg):
        gemessen, mnotes = measure.run(shoot, con, cfg, _progress)
        print(f"Messung: {gemessen} Messungen")
        tnotes = [*tnotes, *mnotes]
    images, groups = cluster.run(con, cfg)
    print(f"Serien: {groups} aus {images} Bildern")
    for note in [*[f"{n.rel_path}: {n.reason}" for n in notes], *tnotes]:
        print(f"  Anmerkung: {note}", file=sys.stderr)
    con.close()
    return 0


def cmd_measure(args) -> int:
    with lock.shoot_lock(args.shoot):
        return _measure(args)


def _measure(args) -> int:
    cfg = _load(args)
    if args.passes:
        cfg["measure"]["passes"] = args.passes.split(",")
    con = db.connect(args.shoot, create=False)
    gemessen, notes = measure.run(args.shoot, con, cfg, _progress, genre=args.genre,
                                  allow_download=args.download)
    con.close()
    print(f"Messung: {gemessen} Messungen")
    for note in notes:
        print(f"  Anmerkung: {note}", file=sys.stderr)
    return 0


def cmd_models(args) -> int:
    cfg = config.load()
    if args.download:
        if args.offline:
            raise ValueError("--offline: Gewichte lassen sich nicht ohne Netz laden")
        notes = measure.download(cfg, progress=lambda m: print(m, file=sys.stderr))
        for note in notes:
            print(f"  Anmerkung: {note}", file=sys.stderr)
    dev = measure.device.pick()
    print(f"Rechenwerk: {dev.name}" + (f" ({dev.note})" if dev.note else ""))
    print(f"Modus:      {measure.mode()} (inprocess = Pakete hier, runtime = eigene "
          f"Laufzeit unter ~/.fotocull/runtime, missing = nichts installiert)")
    print(f"Gewichte:   {measure.weights.models_dir(cfg)}")
    print("Gesichter (InsightFace) rechnen auf der CPU, auch auf dem Mac; "
          "die torch-Durchgänge auf dem Rechenwerk oben.")
    for hint in (runtime.install_block(), measure.gpu_note()):
        if hint:
            print(f"Hinweis:    {hint}")
    print()
    for row in measure.info(cfg):
        state = ("Paket fehlt: " + ", ".join(row["missing"]) if row["missing"]
                 else "da" if row["cached"] else "noch nicht geladen")
        print(f"{row['name']:12s} {state}")
        print(f"{'':12s} {row['source']}" + (f", {row['size']}" if row["size"] else ""))
        print(f"{'':12s} Lizenz der Gewichte: {row['licence']}")
    if any(r["missing"] for r in measure.info(cfg)):
        print("\nFehlende Pakete: pip install -e '.[lokal]' (oder in der App unter "
              "Einstellungen › Lokale Modelle installieren)")
    if not args.download and not all(r["cached"] for r in measure.info(cfg)):
        print("Gewichte vorab laden: fotocull models --download")
    return 0


def cmd_bench(args) -> int:
    from .measure import bench

    cfg = config.load(args.shoot)
    con = db.connect(args.shoot, create=False)
    names = args.passes.split(",") if args.passes else None
    result = bench.run(args.shoot, con, cfg, args.n, names,
                       progress=lambda m: print(m, file=sys.stderr),
                       allow_download=args.download)
    con.close()
    print(f"Rechenwerk: {result['device']}, {result['images']} Bilder")
    print(f"{'Durchgang':12s} {'Bündel':>6s} {'Laden':>8s} {'ms/Bild':>9s} {'3000 Bilder':>12s}")
    for row in result["passes"]:
        if "ms_per_image" in row:
            minutes = row["ms_per_image"] * 3000 / 60000
            print(f"{row['name']:12s} {row['batch']:>6d} {row['load_s']:>7.1f}s "
                  f"{row['ms_per_image']:>9.0f} {minutes:>9.0f} min")
        else:
            print(f"{row['name']:12s} {'-':>6s} {'-':>8s} {'-':>9s}  {row.get('note', '')}")
    slow = next((r for r in result["passes"] if r["name"] == "saliency"
                 and r.get("ms_per_image", 0) > 5000), None)
    if slow and result["device"].startswith("torch cpu"):
        print("\nBiRefNet auf der CPU braucht bei 1024 px rund 15 s je Bild. "
              "Mit `saliency_px = 512` im Abschnitt [measure] geht es etwa viermal schneller.")
    return 0


def cmd_score(args) -> int:
    with lock.shoot_lock(args.shoot):
        return _score(args)


def _score(args) -> int:
    cfg = _load(args)
    if args.offline:
        cfg["offline"] = True
    con = db.connect(args.shoot, create=False)
    result = score.run(args.shoot, con, cfg, _progress, rescore=args.neu)
    con.close()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


def cmd_select(args) -> int:
    with lock.shoot_lock(args.shoot):
        return _select(args)


def _select(args) -> int:
    cfg = _load(args)
    if args.offline:
        cfg["offline"] = True
    con = db.connect(args.shoot, create=False)
    result = select.run(args.shoot, con, cfg, args.highlights, args.full)
    con.close()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


def cmd_ui(args) -> int:
    cfg = config.load(args.shoot)
    if args.desktop:
        from . import app
        app.run(args.shoot, args.port or cfg["ui"]["port"])
        return 0
    port = args.port or cfg["ui"]["port"]
    print(f"http://127.0.0.1:{port}/")
    server.serve(args.shoot, port)
    return 0


def cmd_export(args) -> int:
    con = db.connect(args.shoot, create=False)
    if args.xmp or not args.list:
        result = export.run(args.shoot, con, dry_run=args.dry_run)
        print(json.dumps(result.as_dict(), ensure_ascii=False, indent=1))
        if args.dry_run:
            print("Probelauf. Nichts geschrieben.", file=sys.stderr)
    if args.list:
        print(export.name_list(con))
        print('In Lightroom: Text -> Dateiname -> "Enthält eines"', file=sys.stderr)
    con.close()
    return 0


def cmd_mcp(args) -> int:
    """MCP-Server auf stdin/stdout. Nichts als Protokoll darf auf stdout."""
    from . import mcpserver

    return mcpserver.main(offline=getattr(args, "offline", False))


def cmd_diag(args) -> int:
    """Zustand dieser Installation als Text, fuer Fehlersuche (versteckter Unterbefehl). Mit ``--uv``
    laedt es das geprueft eingetragene uv (echter HTTPS-Download), mit ``--https URL`` ruft es eine
    Adresse ab: beides mit den Zertifikaten der App, wie die Installation."""
    import urllib.request

    def line(key: str, value) -> None:
        print(f"{key}: {value}")

    line("fotocull", __import__("fotocull").__version__)
    line("system", f"{platform.system()} {platform.release()} {platform.machine()}")
    line("macOS", platform.mac_ver()[0] or "-")
    line("python", f"{sys.version.split()[0]} ({sys.executable})")
    line("frozen", bool(getattr(sys, "frozen", False)))
    for key, value in netz.diagnose().items():
        line(key if key != "openssl" else "openssl_version", value)
    line("uv_target", runtime.uv_target())
    line("uv_version", runtime.UV_VERSION)
    line("uv_vorhanden", runtime.find_uv())
    line("laufzeit", runtime.state())
    line("laufzeit_ordner", runtime.runtime_dir())
    line("install_block", runtime.install_block() or "-")
    line("install_log", installlog.path())
    log = installlog.path()
    if log.is_file():
        tail = log.read_text("utf-8", errors="replace").splitlines()[-15:]
        line("install_log_ende", "\n  " + "\n  ".join(tail))
    code = 0
    if args.uv:
        import threading

        try:
            uv = runtime.ensure_uv(lambda e: None, threading.Event())
            import subprocess

            out = subprocess.run([str(uv), "--version"], capture_output=True, text=True, timeout=60)
            line("uv_download", f"ok, {out.stdout.strip()} ({uv})")
        except Exception as exc:                        # noqa: BLE001
            line("uv_download", f"FEHLER {type(exc).__name__}: {exc}")
            code = 1
    if args.venv:
        code = max(code, _diag_venv(line))
    for url in args.https or []:
        try:
            import ssl

            # --ohne-certifi: der Standardkontext von Python, wie die App vor netz.py (Gegenprobe)
            context = ssl.create_default_context() if args.ohne_certifi else netz.ssl_context()
            req = urllib.request.Request(url, headers={"User-Agent": "fotocull-diag"})
            with urllib.request.urlopen(req, timeout=30, context=context) as resp:
                line(f"https {url}", f"ok, Status {resp.status}")
        except Exception as exc:                        # noqa: BLE001
            line(f"https {url}", f"FEHLER {type(exc).__name__}: {exc}")
            code = 1
    return code


def _diag_venv(line) -> int:
    """Baut ein venv mit dem von uv geholten Python, installiert certifi und ruft aus diesem venv eine
    HTTPS-Adresse ab: die Umgebungen von uv und Worker wie in der Installation, ohne die 3 GB Pakete."""
    import subprocess
    import threading

    try:
        uv = runtime.ensure_uv(lambda e: None, threading.Event())
        env = runtime._uv_env()
        line("uv_SSL_CERT_FILE", env.get("SSL_CERT_FILE"))
        cancel = threading.Event()
        runtime._run([str(uv), "venv", str(runtime.runtime_dir() / "venv"), "--python", runtime.PYTHON,
                      "--color", "never"], env, lambda e: None, cancel, "uv venv", timeout=600)
        py = runtime.venv_python()
        runtime._run([str(uv), "pip", "install", "--no-build", "--python", str(py), "--color", "never",
                      "certifi"], env, lambda e: None, cancel, "uv pip install", timeout=600)
        wenv = runtime.worker_env()
        line("worker_SSL_CERT_FILE", wenv.get("SSL_CERT_FILE"))
        probe = subprocess.run(
            [str(py), "-c", "import urllib.request; print(urllib.request.urlopen('https://huggingface.co/', "
                            "timeout=30).status)"], env=wenv, capture_output=True, text=True, timeout=120)
        ok = probe.returncode == 0 and probe.stdout.strip() == "200"
        line("venv_https", f"ok, Status {probe.stdout.strip()}" if ok else f"FEHLER {probe.stderr.strip()[-400:]}")
        return 0 if ok else 1
    except Exception as exc:                        # noqa: BLE001
        line("venv", f"FEHLER {type(exc).__name__}: {exc}")
        return 1


def cmd_relink(args) -> int:
    """Verschobenes Shooting wieder mit seinem Zustand verbinden."""
    if args.von:
        voriger = db.adopt(args.shoot, args.von)
        print(f"{args.von} hängt jetzt an {args.shoot}"
              + (f"\n  vorher: {voriger}" if voriger else ""))
        return 0

    kandidaten = db.match(args.shoot)
    if not kandidaten:
        print(f"Kein verwaister Zustand passt zu {args.shoot}.")
        print("Verwaist heißt: sein Ordner ist weg. Ein Netzlaufwerk, das nur "
              "gerade nicht eingebunden ist, zählt auch dazu.", file=sys.stderr)
        return 1
    print(f"Passt zu {args.shoot}:")
    for k in kandidaten:
        print(f"  {k['id']}  {k['hits']}/{k['probed']} Dateien gefunden  "
              f"{k['images']} Bilder, {k['scored']} bewertet")
        print(f"      vorher: {k['shoot'] or 'unbekannt'}")
    print(f"\nÜbernehmen:\n  fotocull relink '{args.shoot}' --von {kandidaten[0]['id']}")
    return 0


def cmd_status(args) -> int:
    con = db.connect(args.shoot, create=False)
    counts = {
        "Bilder": con.execute("SELECT COUNT(*) FROM image").fetchone()[0],
        "auf Schärfe geprüft": con.execute("SELECT COUNT(*) FROM technical").fetchone()[0],
        "Serien": con.execute("SELECT COUNT(*) FROM cluster").fetchone()[0],
        "bewertet": con.execute("SELECT COUNT(*) FROM score").fetchone()[0],
        "Highlights": con.execute("SELECT COUNT(*) FROM decision WHERE tier='highlight'").fetchone()[0],
        "Vollauswahl": con.execute("SELECT COUNT(*) FROM decision WHERE tier='full'").fetchone()[0],
        "selbst entschieden": con.execute("SELECT COUNT(*) FROM decision WHERE source='human'").fetchone()[0],
    }
    for key, value in counts.items():
        print(f"{key:20s} {value}")
    print("\nLäufe (alles lokal, keine Kosten):")
    for row in con.execute("SELECT * FROM run ORDER BY id"):
        print(f"  {row['id']:>3} {row['stage']:10s} {row['model'] or '-':28s} {row['state']:10s} "
              f"{row['done']}/{row['items']}")
        # Die Luecke zwischen done und items braucht einen Grund, keine Ratearbeit.
        if row["note"]:
            print(f"      {row['note']}")
    con.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    plattform.utf8_console()               # Windows: Umlaute und Zeichen wie › in der Konsole
    parser = argparse.ArgumentParser(prog="fotocull", description=__doc__)
    parser.add_argument("--offline", action="store_true",
                        help="sperrt die Installation und die Downloads der Modelle; alles andere braucht kein Netz")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, func, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("shoot", type=lambda s: Path(s).expanduser())
        p.set_defaults(func=func)
        return p

    GENRES = sorted(measure.GENRE_PASSES)
    genre_help = "Arbeitsweise dieses Shootings (wird in <shoot>/fotocull.toml gemerkt)"

    p = add("scan", cmd_scan, "einlesen, auf Schärfe prüfen, messen, Serien bilden")
    p.add_argument("--retry-dng", action="store_true",
                   help="Raws, deren Wandlung mit dem Adobe DNG Converter scheiterte, neu versuchen")
    p.add_argument("--genre", choices=GENRES, help=genre_help)

    p = add("measure", cmd_measure, "lokale Modelle messen lassen (Stufe 1b)")
    p.add_argument("--genre", choices=GENRES, help=genre_help)
    p.add_argument("--passes", metavar="NAMEN",
                   help="kommagetrennt, ersetzt die Durchgänge der Arbeitsweise")
    p.add_argument("--download", action="store_true",
                   help="fehlende Gewichte laden (sonst wird der Durchgang übersprungen)")

    p = add("bench", cmd_bench, "Millisekunden je Bild und Durchgang auf diesem Rechner")
    p.add_argument("-n", type=int, default=12, help="so viele Previews messen (Vorgabe 12)")
    p.add_argument("--passes", metavar="NAMEN", help="kommagetrennt, sonst alle der Arbeitsweise")
    p.add_argument("--download", action="store_true",
                   help="fehlende Gewichte laden (sonst wird der Durchgang übersprungen)")

    p = sub.add_parser("models", help="lokale Modelle: Rechenwerk, Pakete, Gewichte, Lizenzen")
    p.add_argument("--download", action="store_true",
                   help="alle Gewichte vorab laden, damit der erste Lauf nicht mitten im Shooting lädt")
    p.set_defaults(func=cmd_models)

    p = add("relink", cmd_relink, "verschobenes Shooting wieder zuordnen")
    p.add_argument("--von", metavar="KENNUNG",
                   help="Zustand mit dieser Kennung übernehmen, ohne Rückfrage")

    p = add("score", cmd_score, "bewerten (lokal, Zero-Shot über die Vektoren)")
    p.add_argument("--neu", action="store_true",
                   help="alle Bewertungen des Modells verwerfen und neu rechnen (Entscheidungen "
                        "von Hand bleiben)")
    p.add_argument("--genre", choices=GENRES, help=genre_help)

    p = add("select", cmd_select, "auswählen")
    p.add_argument("--genre", choices=GENRES, help=genre_help)
    p.add_argument("--highlights", type=int, default=30)
    p.add_argument("--full", type=int, default=550)

    p = sub.add_parser("ui", help="Oberfläche öffnen")
    p.add_argument("shoot", nargs="?", type=lambda s: Path(s).expanduser())
    p.add_argument("--port", type=int)
    p.add_argument("--desktop", action="store_true", help="als Fenster statt im Browser")
    p.set_defaults(func=cmd_ui)

    p = add("export", cmd_export, "XMP-Sidecars schreiben")
    p.add_argument("--xmp", action="store_true")
    p.add_argument("--list", action="store_true", help="Dateinamen für das Suchfeld in Lightroom")
    p.add_argument("--dry-run", action="store_true", default=True)
    p.add_argument("--write", dest="dry_run", action="store_false",
                   help="wirklich schreiben, sonst Probelauf")

    p = sub.add_parser("diag", help=argparse.SUPPRESS)       # versteckt: Fehlersuche
    p.add_argument("--uv", action="store_true", help="das eingetragene uv wirklich laden (HTTPS)")
    p.add_argument("--venv", action="store_true", help="venv mit uv bauen, certifi hinein, HTTPS aus dem venv")
    p.add_argument("--https", action="append", metavar="URL", help="eine Adresse mit den App-Zertifikaten abrufen")
    p.add_argument("--ohne-certifi", action="store_true", help="--https mit dem Standardkontext von Python (Gegenprobe)")
    p.set_defaults(func=cmd_diag)

    add("status", cmd_status, "Was ist gelaufen, was kostete es")

    p = sub.add_parser("mcp", help="MCP-Server über stdin/stdout, damit ein MCP-Client fotocull "
                                   "bedienen kann (nichts wird heruntergeladen)")
    p.add_argument("--offline", action="store_true", default=argparse.SUPPRESS,
                   help="wie die globale Option --offline")
    p.set_defaults(func=cmd_mcp)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, measure.Busy) as exc:
        print(f"fotocull: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
