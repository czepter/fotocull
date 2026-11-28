#!/bin/bash
# Baut fotocull.app und packt sie in ein DMG.
#
# Aufruf: build-dmg.sh
# Das DMG heisst fotocull-<version>-macos-arm64.dmg. Nur Apple Silicon: Intel-Macs werden
# nicht unterstuetzt (PyTorch gibt es fuer macOS x86_64 nicht in der benoetigten Fassung).
#
# Signieren und Notarisieren fehlen bewusst: beides braucht ein
# Entwicklerzertifikat. Ohne das zeigt macOS beim ersten Start eine
# Gatekeeper-Warnung, die per Rechtsklick -> Oeffnen einmalig weggeklickt wird.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
ARCH=arm64
PYARCH="$("$PY" -c 'import platform; print(platform.machine())')"
if [ "$PYARCH" != "$ARCH" ]; then
  echo "!!  $PY ist ein $PYARCH-Python. fotocull baut nur fuer Apple Silicon (arm64);" >&2
  echo "    Intel-Macs werden nicht unterstuetzt." >&2
  exit 1
fi
# Der Pfad geht als Argument hinein, nicht in den Python-Text: ein Anfuehrungszeichen im Pfad bricht ihn nicht.
VERSION="$("$PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); import fotocull; print(fotocull.__version__)' "$ROOT" | tail -n 1)"
if [ -z "$VERSION" ]; then
  echo "!!  Die Version von fotocull laesst sich nicht lesen ($PY)." >&2
  exit 1
fi
DMG="$HERE/dist/fotocull-$VERSION-macos-$ARCH.dmg"
STAGE="$HERE/dist/dmg"

if [ "$ROOT/fotocull/static/index.html" -nt "$ROOT/fotocull/static/app.css" ]; then
  echo "!!  app.css ist aelter als index.html. Erst \`npm run css\` laufen lassen." >&2
  exit 1
fi

echo "==> Bundle bauen ($ARCH)"
# dist vorher leeren: PyInstaller schreibt in ein bestehendes .app hinein und
# laesst alte Dateien unter Contents/Resources stehen. Genau die werden dann
# ausgeliefert, und das Bundle zeigt den Stand des vorletzten Baus.
# Erst umbenennen, dann loeschen: der Finder legt waehrend des Leerens eine
# neue .DS_Store an, und rm bricht mit "Directory not empty" ab. Unter dem
# neuen Namen sieht er nicht mehr hin.
# Der Muellplatz liegt ausserhalb des Projekts: bleibt er daneben liegen, legt
# der Finder waehrend des Loeschens eine neue .DS_Store hinein, und rm bricht
# mit "Directory not empty" ab.
MUELL="$(mktemp -d)"
for weg in dist build; do
  if [ -e "$HERE/$weg" ]; then
    mv "$HERE/$weg" "$MUELL/$weg"
  fi
done
rm -rf "$MUELL"
# dist und build ausdruecklich benennen: sonst legt PyInstaller sie relativ
# zum Aufrufverzeichnis an, und das ist nicht immer dieses hier.
"$PY" -m PyInstaller --noconfirm --clean \
  --distpath "$HERE/dist" --workpath "$HERE/build" "$HERE/fotocull.spec"

echo "==> DMG-Inhalt zusammenstellen"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$HERE/dist/fotocull.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cp "$ROOT/README.md" "$STAGE/LIESMICH.md"

echo "==> DMG schreiben"
# macOS 26 hat `hdiutil create` fuer verworfen erklaert und verweist auf
# `diskutil image create`. Das gibt es auf aelteren Systemen nicht, also erst
# fragen. Der neue Weg legt APFS an statt HFS+ - das Bundle verlangt ohnehin
# macOS 13, und APFS-Images mountet jedes System ab 10.13.
# Drei Wege, der Reihe nach: diskutil mit Namen des Volumes (macOS 26), diskutil ohne (aeltere
# Fassungen kennen --volumeName nicht; das Volume heisst dann wie der Ordner), hdiutil.
mach_dmg() {
  rm -f "$DMG"
  diskutil image create from --format UDZO --volumeName "fotocull $VERSION ($ARCH)" \
    "$STAGE" "$DMG" >/dev/null 2>&1 && return 0
  rm -f "$DMG"
  diskutil image create from --format UDZO "$STAGE" "$DMG" >/dev/null 2>&1 && return 0
  rm -f "$DMG"
  hdiutil create -volname "fotocull $VERSION ($ARCH)" -srcfolder "$STAGE" \
    -ov -format UDZO -fs HFS+ "$DMG" >/dev/null
}
mach_dmg
rm -rf "$STAGE"

echo "==> fertig: $DMG ($(du -h "$DMG" | cut -f1))"
