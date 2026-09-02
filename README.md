# fotocull

Vorauswahl für Hochzeits-Shootings: aus 2500–3500 Raws (ARW, CR2, CR3, DNG)
werden ein Vorschlag für 20–40 Highlights und einer für 400–700 Bilder der
Vollauswahl. Das Ergebnis landet als XMP-Sidecar neben den Raws, sodass
Lightroom es beim Import übernimmt.

Entwurf: [docs/superpowers/specs/2026-08-30-fotocull-design.md](docs/superpowers/specs/2026-08-30-fotocull-design.md),
Oberfläche: [docs/superpowers/specs/2026-08-30-fotocull-ui-flow.md](docs/superpowers/specs/2026-08-30-fotocull-ui-flow.md).

## Installation

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[api,faces,desktop]'
```

`faces` (Apple Vision) und `desktop` (pywebview) sind optional — ohne sie läuft
alles weiter, nur ohne Gesichtserkennung beziehungsweise ohne eigenes Fenster.

## Ablauf

```bash
fotocull scan   "/Volumes/foto/2026/08 Viola + Chris Hochzeit"
fotocull score  "/Volumes/foto/2026/08 Viola + Chris Hochzeit"
fotocull select "/Volumes/foto/2026/08 Viola + Chris Hochzeit" --highlights 30 --full 550
fotocull ui     "/Volumes/foto/2026/08 Viola + Chris Hochzeit" --desktop
fotocull export "/Volumes/foto/2026/08 Viola + Chris Hochzeit" --xmp --write
fotocull status "/Volumes/foto/2026/08 Viola + Chris Hochzeit"
```

`export` ist ohne `--write` ein Probelauf und schreibt nichts. `--list` gibt die
Dateinamen für das Suchfeld in Lightroom aus — dort **Text → Dateiname →
„Enthält eines"** benutzen, nicht „Enthält": das verknüpft mit UND und findet
nichts.

## Wer bewertet: API-Schlüssel, das eigene Claude-Abo, oder dieser Rechner

Die Stufen 3 und 4 sind die einzigen, die das Netz brauchen — außer beim
lokalen Modell, das gar nicht erst hinausgeht. Es gibt vier Wege:

| Backend | Anmeldung | Kosten | Tempo |
|---|---|---|---|
| `api-batch` | `ANTHROPIC_API_KEY` | ~0,55 $ pro Hochzeit | Minuten bis Stunden |
| `api` | `ANTHROPIC_API_KEY` | doppelt | sofort |
| `claude-cli` | die installierte Claude-Anmeldung | kein Rechnungsposten | ~7 s pro Bild |
| `fastvlm` | keine, rechnet hier | keine | ~4,5 s pro Bild, nur Stufe 3 |

`claude-cli` ruft das auf dem Rechner installierte `claude` im
Nicht-interaktiven Modus auf und benutzt damit die Anmeldung, die dort schon
liegt — also das Abo statt eines API-Schlüssels.

```bash
fotocull score "<shoot>" --backend claude-cli
```

oder dauerhaft in `<shoot>/fotocull.toml` beziehungsweise
`~/.config/fotocull/fotocull.toml`:

```toml
[score]
backend = "claude-cli"
cli_model = "haiku"
cli_batch = 6      # Bilder pro Aufruf
cli_workers = 3    # gleichzeitige Aufrufe
```

Ohne Angabe gilt `auto`: mit gesetztem `ANTHROPIC_API_KEY` die Batch-API, sonst
die installierte Claude-Umgebung.

Was beim Abo-Weg anders ist:

- **Kein Batch.** Die Batch-API gibt es nur über einen API-Schlüssel. Gemessen
  am 2026-08-30 mit Claude Code 2.1.251: ein Bild pro Aufruf 10,5 s, sechs
  Bilder pro Aufruf rund 6,7 s je Bild. Der Aufruf trägt rund 23k Cache-Token
  Grundlast, unabhängig von der Zahl der Bilder — deshalb bündelt fotocull.
  Für 1000 Repräsentanten bei drei gleichzeitigen Aufrufen sind das etwa
  40 Minuten.
- **Die Auswahl (Stufe 4) läuft ohne Bilder.** 150 Bilder in einer
  CLI-Sitzung sprengen das Fenster; das Modell bekommt stattdessen die
  Bewertungen, Phasen, Uhrzeiten und Begründungen aus Stufe 3 als Text. Beim
  API-Backend gehen die Bilder mit.
- **`fotocull status` weist keine Kosten aus**, sondern „über Abo, keine
  Rechnung". Die Token stehen trotzdem da.
- **Der API-Schlüssel wird bewusst aus der Umgebung des Unterprozesses
  entfernt**, damit nicht doch der Schlüssel zahlt.

## Lokal bewerten mit Apples FastVLM

`fastvlm` rechnet Stufe 3 auf diesem Rechner. Kein Schlüssel, keine Rechnung,
und kein Bild verlässt das Gerät. Es ist ein Modell von Apple, das über MLX auf
der Apple-Silicon-GPU läuft.

```bash
pip install -e '.[local]'
python -m mlx_vlm convert --hf-path apple/FastVLM-7B -q --q-bits 4 \
  --mlx-path ~/Library/Caches/fotocull/models/FastVLM-7B-4bit
fotocull score "<shoot>" --backend fastvlm
```

Das Umwandeln lädt einmalig rund 15 GB und legt 4,3 GB im Cache ab. Danach
findet fotocull das Modell selbst, und die Oberfläche bietet `fastvlm` als
vierte Möglichkeit an. Wer weniger Platz oder RAM hat, nimmt
`apple/FastVLM-1.5B` ohne `-q` (3,2 GB, 3 s pro Bild) und trägt den Ordnernamen
ein:

```toml
[score]
backend = "fastvlm"
local_model = "FastVLM-7B-4bit"   # Ordnername, Pfad, oder Kennung bei Hugging Face
```

Was dabei anders ist:

- **Die Antwort wird beim Erzeugen auf das Schema gezwungen** (llguidance).
  Ohne diesen Zwang schreibt ein Modell dieser Größe Fließtext statt JSON —
  gemessen an FastVLM-1.5B waren vier von fünf Antworten Prosa. Mit Zwang
  waren es acht von acht gültige Objekte, bei beiden Größen.
- **Nur Stufe 3.** Die Highlight-Folge braucht ein Modell, das den ganzen Tag
  als Erzählung sieht. Stufe 4 läuft weiter über `api` oder `claude-cli`.
- **Das Urteil ist deutlich gröber als Haiku.** Gemessen an acht Bildern eines
  Standesamts: die Werte streuen brauchbar (`emotion` 4–6, `composition` 7–9),
  aber die Tags raten mit — `hug` für ein Paar, das nebeneinander steht. Die
  Begründung kommt trotz deutscher Anweisung meist auf Englisch. Als
  Vorsortierung ohne Netz taugt das, als Ersatz für die Cloud nicht.
- **`auto` wählt es nie von selbst.** Sonst bewertet das kleine Modell eine
  ganze Hochzeit, nur weil gerade kein Schlüssel gesetzt war. `fastvlm` muss
  ausdrücklich gewählt werden.
- **`--offline` blockiert es nicht**, denn es geht nicht ins Netz. Alle anderen
  Backends bleiben unter `--offline` gesperrt.

`--offline` lässt jeden Netzaufruf fehlschlagen, statt ihn still zu tun. Die
Stufen 0–2 laufen ohnehin vollständig lokal und sind für sich brauchbar: wer
`score` und `select` nicht aufruft, bekommt eine rein technische Vorauswahl
ohne jede Datenübertragung.

## Oberfläche

Die Oberfläche ist eine Datei, `fotocull/static/index.html`, und benutzt
Utility-Klassen. Das Stylesheet dazu erzeugt UnoCSS:

```bash
npm install && npm run css
```

Das Ergebnis, `fotocull/static/app.css`, ist eingecheckt. Die App braucht also
kein Node, nur wer die Oberfläche ändert. Farben, Schriftstapel und die
zusammengesetzten Klassen (`chip`, `btn`, `card`, `tile`) stehen in
`uno.config.mjs`; der Bau des DMG bricht ab, wenn das CSS älter ist als das
HTML.

## Als App bauen

```bash
packaging/build-dmg.sh
```

Erzeugt `packaging/dist/fotocull.app` und daraus
`packaging/dist/fotocull-0.1.0.dmg` (~33 MB). Die App bringt Python, Pillow,
numpy, den Server und die Oberfläche mit; das installierte `claude` braucht sie
weiterhin von außen, wenn über das Abo bewertet werden soll.

Gebaut wird mit PyInstaller statt py2app, weil dessen Hooks für pyobjc,
pywebview und uvicorn mitkommen — und genau daran hängt dieses Bundle.

**Nicht signiert und nicht notarisiert.** Dafür braucht es ein
Entwicklerzertifikat. Auf dem Rechner, der das DMG gebaut hat, startet die App
ohne Umweg. Ein weitergegebenes oder heruntergeladenes DMG trägt das
Quarantäne-Merkmal, dort greift Gatekeeper: einmalig Rechtsklick → *Öffnen*,
oder `xattr -dr com.apple.quarantine /Applications/fotocull.app`. Solange die
Signatur ad-hoc ist, fragt macOS den Zugriff auf Netzlaufwerke und externe
Platten nach jedem Neubau erneut ab.

## Tastatur

| Taste | Wirkung |
|---|---|
| `g` `e` `v` | Raster, Einzel, Vergleich |
| `p` | akzeptiert (Vollauswahl) |
| `⇧P` | Highlight |
| `x` | abgelehnt |
| `h` | Markierung löschen |
| `u` | rückgängig |
| ← → | blättern, Leertaste markiert für den Vergleich |

## Prüfung

```bash
.venv/bin/python -m pytest tests -q
```

Geprüft wird, was still falsch sein kann: der IFD-Parser gegen ein echtes TIFF
(Preview-Größe gegen den JPEG-SOF-Marker), die pHash-Abstände, dass zwei
Kameras in derselben Sekunde nicht zu einem Cluster verschmelzen, dass eine
bestehende XMP-Sidecar ihre Entwicklungseinstellungen behält, dass Antworten
über den Namen und nicht über die Position zugeordnet werden, und dass eine
menschliche Entscheidung einen erneuten Lauf der Stufen 3–4 überlebt.
