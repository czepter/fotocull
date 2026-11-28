#!/bin/bash
# Baut fotocull fuer Linux x86_64 und packt den Ordner in ein tar.gz.
#
# Aufruf: build-linux.sh
# Ergebnis: packaging/dist/fotocull-<version>-linux-x86_64.tar.gz
#
# Das Bundle bringt kein Fenster-Toolkit mit (GTK/Qt haengen an Systembibliotheken):
# `./fotocull` startet den Server und oeffnet die Oberflaeche im Browser. Die Modelle
# installiert die App danach selbst (NVIDIA CUDA mit Karte und Treiber, sonst CPU).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
ARCH="$(uname -m)"
if [ "$ARCH" != "x86_64" ]; then
  echo "!!  Nur Linux x86_64 ist vorgesehen (hier: $ARCH)." >&2
  exit 1
fi
# Der Pfad geht als Argument hinein, nicht in den Python-Text: ein Anfuehrungszeichen im Pfad bricht ihn nicht.
VERSION="$("$PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); import fotocull; print(fotocull.__version__)' "$ROOT" | tail -n 1)"
if [ -z "$VERSION" ]; then
  echo "!!  Die Version von fotocull laesst sich nicht lesen ($PY)." >&2
  exit 1
fi
OUT="$HERE/dist/fotocull-$VERSION-linux-$ARCH.tar.gz"

if [ "$ROOT/fotocull/static/index.html" -nt "$ROOT/fotocull/static/app.css" ]; then
  echo "!!  app.css ist aelter als index.html. Erst \`npm run css\` laufen lassen." >&2
  exit 1
fi

echo "==> Bundle bauen"
rm -rf "$HERE/dist" "$HERE/build"
"$PY" -m PyInstaller --noconfirm --clean \
  --distpath "$HERE/dist" --workpath "$HERE/build" "$HERE/fotocull.spec"

echo "==> tar.gz schreiben"
cp "$ROOT/README.md" "$HERE/dist/fotocull/LIESMICH.md"
tar -C "$HERE/dist" -czf "$OUT" fotocull

echo "==> fertig: $OUT ($(du -h "$OUT" | cut -f1))"
