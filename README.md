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

## Lokale Modelle messen: Aufnahme für Aufnahme, ohne Netz

Stufe 1b misst mit Modellen aus [Facet](https://github.com/ncoevoet/facet) (MIT),
was Laplacian und pHash nicht sehen: Ästhetik, Bildaufbau, technische Qualität,
offene Augen, Schärfe auf dem Motiv, Ähnlichkeit. Gemessen wird auf dem Preview,
nie auf dem Raw. Ein Modell läuft nach dem anderen über alle Bilder und wird
danach entladen; ein Abbruch wirft keinen Durchgang weg, ein zweiter Lauf misst
nur, was fehlt.

### Installieren aus der App

Der Weg für alle, auch für das DMG: **Einstellungen › Lokale Modelle ›
Installieren**. Ein Klick, ein Lizenzhinweis zum Bestätigen, dann läuft ein
Fortschrittsbalken mit dem aktuellen Schritt („Laufzeit laden“, „Pakete
installieren“, „Gewichte: aesthetic 340/870 MB“), den man abbrechen kann.

- Hat die laufende App die Pakete schon (Start aus dem Quellbaum mit dem Extra
  `lokal`), lädt der Knopf nur die fehlenden Gewichte.
- Hat sie sie nicht (das DMG), baut sie eine eigene Laufzeit unter
  `~/.fotocull/runtime/` (uv, ein eigenes Python 3.12, die festgelegten Pakete aus
  `fotocull/measure/requirements-lokal.txt`) und lädt die Gewichte durch sie. Das
  DMG selbst bleibt ohne torch. Gebraucht werden rund 3 GB für die Pakete plus
  die Gewichte der gewählten Durchgänge; unter `--offline` geht es nicht.
  „Entfernen“ löscht die Laufzeit, die Gewichte bleiben.
- Ändern sich die festgelegten Versionen mit einer neuen fotocull-Fassung, zeigt
  die Karte „Aktualisieren“; die alte Laufzeit rechnet bis dahin weiter.

Gemessen wird dann in einem Unterprozess der Laufzeit; die Oberfläche merkt davon
nichts. Der Weg über die Kommandozeile bleibt für Entwickler:

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[api,faces,desktop,lokal]'
fotocull models --download      # Gewichte vorab laden, rund 7,5 GB
fotocull models                 # Rechenwerk, Pakete, Gewichte, Lizenzen
fotocull bench "<shoot>"        # Millisekunden je Bild und Durchgang auf diesem Rechner
```

Das Extra `lokal` zieht torch, transformers, pyiqa, insightface, onnxruntime und
Zubehör. Sind die Modelle da (Pakete oder Laufzeit), läuft die Messung im Scan mit (`measure.enabled =
"auto"`). Fehlen Gewichte, wird der Durchgang mit einem Hinweis übersprungen;
geladen wird nur ausdrücklich, mit `fotocull models --download` oder
`fotocull measure --download`, nie still mitten im Scan.

### Drei Arbeitsweisen

`[shoot] genre` in `<shoot>/fotocull.toml`, Vorgabe `hochzeit`; die Oberfläche
fragt beim ersten Öffnen eines Ordners, auf der Kommandozeile setzt
`--genre portrait` sie (bei `scan`, `measure`, `score`, `select`).

| | Durchgänge | Wertung | Serien | Highlights |
|---|---|---|---|---|
| **Hochzeit** | Gesichter, Gesichtsqualität, Motiv, Ästhetik, Qualität, Vektor | `0,35 emotion + 0,25 moment + 0,15 composition + 0,25 messung` | Zeit und Hash, dazu Vektor | Claude |
| **Portrait** | Gesichter, Gesichtsqualität, Ästhetik, Qualität, Bildaufbau, Vektor | Ästhetik, Augenschärfe, Gesichtsqualität, Bildaufbau, Qualität, Kontrast, Belichtung | Posen, bis zu `max_picks` je Serie nach Wertung | Wertung mit Vielfalt (MMR), ohne Modell |
| **Landschaft** | Motiv, Ästhetik, Qualität, Bildaufbau, Vektor | Ästhetik, Dynamikumfang, Bildaufbau, Qualität, Motivschärfe, Kontrast | Belichtungsreihen; Vertreter ist der größte Dynamikumfang ohne ausgefressene Lichter | wie Portrait |

Jede Messgröße wird vor dem Gewichten **im Shooting** auf 0 bis 1 gerankt: ein
dunkles Kirchenshooting verliert so nicht gegen eine Sommerwiese. Fehlt eine
Größe (die Landschaft hat keine Augen), fällt ihr Gewicht weg und die übrigen
zählen auf 1. Alle Gewichte stehen in `config.DEFAULTS["genre"]` und lassen sich
pro Shooting überschreiben.

Geschlossene Augen beim größten Gesicht, oder bei mehr als einem Drittel einer
Gruppe, setzen die Ampel auf „Augen zu“. Beim Portrait ist so ein Bild nie ein
Highlight und kommt in die Vollauswahl nur, wenn seine Serie nichts anderes hat.
In der Landschaft gibt es kein „kein Gesicht“. Was du von Hand entschieden hast,
überlebt jeden erneuten Lauf der Stufen 1b bis 4.

Für Portrait und Landschaft gibt es das Backend `lokal` (Stufe 3): es liest die
Messung und rechnet ohne Modellaufruf, auch unter `--offline`. `auto` nimmt es
dort, sobald gemessen wurde, bei der Hochzeit nie: ohne Sprachmodell fehlen
Emotion, Moment, Rolle und Kinder im Bild.

Mit den Vektoren kommen zwei Dinge in die Oberfläche: das Suchfeld
(`GET /api/search?q=ringtausch`) und „Ähnliche“ (`GET /api/images/{id}/similar`)
im Einzelbild. Das Textmodell bleibt nach der ersten Suche geladen.

### Lizenz der Gewichte

fotocull ist für den eigenen Gebrauch. Die Gewichte von InsightFace (Gesichter),
TOPIQ (Gesichtsqualität, Ästhetik) und LIQE (Qualität) sind **nur
nicht-kommerziell** nutzbar, die von SAMP-Net (Bildaufbau) sind lizenzrechtlich
ungeklärt. Wer fotocull oder seine Ergebnisse in ein verkauftes Produkt
einbaut, ersetzt sie; Facets `licensing.py` nennt freie Ersatzmodelle. Quelle und
Lizenz jedes Modells: [THIRD_PARTY.md](THIRD_PARTY.md), oder `fotocull models`.

### Auf dem Mac (M3) und auf der CPU

Die torch-Durchgänge (Motiv, Ästhetik, Qualität, Bildaufbau, Vektor) rechnen auf
`mps`. **Die Gesichter laufen auch auf dem Mac auf der CPU**: InsightFace zwingt
seine ONNX-Sitzungen dort ohnehin auf die CPU, CoreML kommt nicht zum Einsatz
(CUDA, wo vorhanden). `FOTOCULL_DEVICE=cpu` erzwingt die CPU für alles. Es ist immer nur ein Modell
geladen, deshalb reichen 18 GB gemeinsamer Speicher für jedes einzeln. Zahlen für
den Mac stehen noch aus, `fotocull bench` misst sie dort.

Gemessen auf **einer Linux-CPU mit 12 Kernen, ohne GPU** (Previews mit 1616 px,
6 Bilder, nach einem Anlaufbild):

| Durchgang | ms je Bild | 3000 Bilder |
|---|---|---|
| Dynamik, Kontrast | 17 | 1 min |
| Gesichter | 272 | 14 min |
| Gesichtsqualität | 1027 | 51 min |
| Ästhetik | 542 | 27 min |
| Qualität | 414 | 21 min |
| Bildaufbau | 199 | 10 min |
| Vektor | 509 | 25 min |
| Motiv, 1024 px | 15 528 | rund 13 h |
| Motiv, 512 px (`saliency_px = 512`) | 3 860 | rund 3 h 15 min |

Die Zahlen gelten für die CPU, nicht für den Mac. **Das Motiv bleibt auf der CPU
langsam**: BiRefNet braucht bei 1024 px rund 15 s je Bild. Mit `saliency_px =
512` im Abschnitt `[measure]` geht es etwa viermal schneller; die Auflösung ist
Teil der Modellkennung, eine Änderung misst also neu. Die Hochzeit braucht das
Motiv für die Motivschärfe; wer es auf der CPU nicht abwarten will, lässt es mit
`passes = [...]` im Abschnitt `[measure]` weg, die Wertung rechnet dann ohne.

### Das DMG

Das DMG bleibt schlank und ohne torch (PyInstaller schließt es mit Absicht aus).
Die Modelle kommen aus der App selbst, siehe „Installieren aus der App“. Die
`.py`-Quellen von fotocull liegen als Daten im Bundle (`fotocull-src`), damit der
Worker der Laufzeit sie findet.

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

Für die lokalen Modelle kommen dazu: der Perzentilrang hängt nicht von der Skala
ab, ein fehlendes Maß legt sein Gewicht auf die übrigen um statt mit 0 zu zählen,
die Embedding-Regel verbindet nur innerhalb von `scene_seconds`, ein Portrait mit
geschlossenen Augen wird kein Highlight (eine menschliche Entscheidung geht
trotzdem vor), MMR nimmt von zwei fast gleichen Bildern nur eins, und ein Lauf
von 1b bis 4 lässt Entscheidungen von Hand unangetastet. Der Rauchtest gegen die
echt geladenen Modelle läuft nur mit `FOTOCULL_REAL_MODELS=1`.
