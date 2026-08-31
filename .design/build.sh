#!/bin/zsh
# Setzt jede *.body.html zu einer .dc.html zusammen: gleicher Kopf, gleiche Basis-CSS.
for f in *.body.html; do
  name="${f%.body.html}"
  { printf '%s\n' '<!doctype html>' '<html>' '<head>' '  <meta charset="utf-8">' \
      '  <script src="./support.js"></script>' '</head>' '<body>' '<x-dc>' '<helmet>' '  <style>'
    cat _base.css
    printf '%s\n' '  </style>' '</helmet>'
    cat "$f"
    printf '%s\n' '</x-dc>' '</body>' '</html>'
  } > "$name.dc.html"
done
ls -la *.dc.html
