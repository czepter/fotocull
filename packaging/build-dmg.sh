#!/bin/bash
# Baut fotocull.app und packt sie in ein DMG.
#
# Signieren und Notarisieren fehlen bewusst: beides braucht ein
# Entwicklerzertifikat. Ohne das zeigt macOS beim ersten Start eine
# Gatekeeper-Warnung, die per Rechtsklick -> Oeffnen einmalig weggeklickt wird.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
VERSION="$("$PY" -c 'import sys; sys.path.insert(0,"'"$ROOT"'"); import fotocull; print(fotocull.__version__)')"
DMG="$HERE/dist/fotocull-$VERSION.dmg"
STAGE="$HERE/dist/dmg"

echo "==> Bundle bauen"
"$ROOT/.venv/bin/pyinstaller" --noconfirm --clean "$HERE/fotocull.spec"

echo "==> DMG-Inhalt zusammenstellen"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$HERE/dist/fotocull.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cp "$ROOT/README.md" "$STAGE/LIESMICH.md"

echo "==> DMG schreiben"
hdiutil create -volname "fotocull $VERSION" -srcfolder "$STAGE" \
  -ov -format UDZO -fs HFS+ "$DMG" >/dev/null
rm -rf "$STAGE"

echo "==> fertig: $DMG ($(du -h "$DMG" | cut -f1))"
