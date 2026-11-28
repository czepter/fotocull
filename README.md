# fotocull

Vorauswahl für Hochzeits-Shootings: aus 2500–3500 Raws (ARW, CR2, CR3, DNG)
werden ein Vorschlag für 20–40 Highlights und einer für 400–700 Bilder der
Vollauswahl. Das Ergebnis landet als XMP-Sidecar neben den Raws, sodass
Lightroom es beim Import übernimmt.

**fotocull läuft ganz auf diesem Rechner**, wie [Facet](https://github.com/ncoevoet/facet):
kein Konto, kein Schlüssel, kein Netz nach der Installation der Modelle. Bewertet wird
mit Modellen, die auf den Bildern selbst rechnen (Ästhetik, offene Augen, Alter der
Gesichter) und mit Texten, die gegen die Bildvektoren gehalten werden (Gefühl, Moment,
Rolle, Tags). Ausgewählt wird im Code, nachvollziehbar.

Maßgeblich: [docs/superpowers/specs/2026-11-28-lokale-modelle.md](docs/superpowers/specs/2026-11-28-lokale-modelle.md).
Der frühere Entwurf ([2026-08-30](docs/superpowers/specs/2026-08-30-fotocull-design.md))
bleibt als Geschichte stehen; die Oberfläche beschreibt
[2026-08-30-fotocull-ui-flow.md](docs/superpowers/specs/2026-08-30-fotocull-ui-flow.md).

## Installation

Als App (DMG): öffnen, einen Ordner wählen, dann **Einstellungen › Lokale Modelle ›
Installieren** (siehe unten). Aus dem Quellbaum:

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[faces,desktop,lokal]'
```

`faces` (Apple Vision) und `desktop` (pywebview) sind optional — ohne sie läuft
alles weiter, nur ohne Gesichtserkennung über Vision beziehungsweise ohne eigenes
Fenster.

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
nichts. `--offline` sperrt nur noch die Installation und die Downloads der Modelle;
alles andere braucht kein Netz.

Die Stufen: **0** Arbeitsbilder, **1** Technik, **1b** Messung (Modelle), **2** Serien,
**2.5** Vorauswahl (Burst-Regel: offene Augen zuerst, dann nur Bilder, die sich
unterscheiden), **3** Bewertung (Zero-Shot über die Vektoren: Gefühl, Moment, Rolle,
Tags, Kinder), **4** Auswahl (Szenen, Quote je Phase, Establisher zuerst, MMR).

## Arbeitsbilder und der Adobe DNG Converter

Modelle und Oberfläche sehen nie das Raw, sondern ein **Arbeitsbild**. Nach dem Öffnen
eines Ordners wandelt fotocull jedes Raw einmal mit dem **Adobe DNG Converter** in ein
kleines, verlustbehaftetes DNG (`-dng1.6 -lossy -side 1600`, die DNG-Version ist festgelegt, damit
kein JPEG XL entsteht) und nimmt dessen von Adobe gerechneten
Preview. Diese DNGs liegen als Temp-Dateien in `~/.fotocull/<id>/dng/`, **nie im
Shooting-Ordner**, und sind jederzeit neu zu erzeugen.

- **Das erste Öffnen einer Hochzeit dauert länger**: der Converter liest jedes Raw ganz
  (rund 50 MB je Datei, über SMB spürbar), der frühere Weg nur den Preview. Dafür
  bekommt fotocull Adobes Farbrendering und ein einheitliches Format für ARW, CR2, CR3
  und DNG. Danach ist alles Zwischengespeichertes; ein zweiter Lauf wandelt nur, was neu
  oder geändert ist. Wie lange es je Datei dauert, ist hier nicht gemessen (kein Converter
  auf Linux).
- **Fehlgeschlagene Wandlungen** werden je Raw vermerkt und nicht bei jedem Scan neu versucht;
  **„Erneut versuchen“** in der Oberfläche (Kommandozeile: `fotocull scan <shoot> --retry-dng`)
  versucht sie noch einmal, ein neuer Stand des Converters ebenfalls. Fertige Arbeitsbilder
  bleiben dabei gültig: nur eine andere DNG-Version oder `dng.side_px` wandelt alles neu.
  Bricht der Converter selbst ab (Absturz, nichts erzeugt, Platte voll), steht eine Anmerkung
  „Converter-Abbruch“ da und es wird **nichts** je Raw vermerkt; der nächste Lauf versucht es wieder.
- **Ohne Converter** nimmt fotocull den eingebetteten Preview des Raws, mit Anmerkung.
  Ist der Converter später da, wertet der nächste Lauf diese Bilder auf und misst sie neu;
  Entscheidungen von Hand bleiben.
- Unter macOS und Windows findet fotocull den Converter am üblichen Ort; unter Linux gibt
  es keinen, ein Pfad in `dng.converter` geht trotzdem. Er muss eine ausführbare Datei sein: ein
  wine-Aufruf gehört in ein Wrapper-Skript, nicht in den Pfad. Die Karte
  „Lokale Modelle“ zeigt „gefunden“ oder „fehlt“ und öffnet Adobes Download-Seite im
  Browser; Adobes Installer lädt und startet fotocull nicht selbst.

## Lokale Modelle messen: Aufnahme für Aufnahme, ohne Netz

Stufe 1b misst mit Modellen aus [Facet](https://github.com/ncoevoet/facet) (MIT),
was Laplacian und pHash nicht sehen: Ästhetik, Bildaufbau, technische Qualität,
offene Augen, das Alter der Gesichter, Schärfe auf dem Motiv, Ähnlichkeit. Gemessen wird
auf dem Arbeitsbild, nie auf dem Raw. Ein Modell läuft nach dem anderen über alle Bilder und wird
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
python3 -m venv .venv && .venv/bin/pip install -e '.[faces,desktop,lokal]'
fotocull models --download      # Gewichte vorab laden, rund 7,5 GB
fotocull models                 # Rechenwerk, Pakete, Gewichte, Lizenzen
fotocull bench "<shoot>"        # Millisekunden je Bild und Durchgang auf diesem Rechner
```

Das Extra `lokal` zieht torch, transformers, pyiqa, onnxruntime und Zubehör. Das
Paket `insightface` gehört **nicht** dazu (kein Rad für macOS arm64, braucht einen
Compiler): fotocull rechnet die drei ONNX-Dateien aus `buffalo_l` selbst. Sind die Modelle da (Pakete oder Laufzeit), läuft die Messung im Scan mit (`measure.enabled =
"auto"`). Fehlen Gewichte, wird der Durchgang mit einem Hinweis übersprungen;
geladen wird nur ausdrücklich, mit `fotocull models --download` oder
`fotocull measure --download`, nie still mitten im Scan.

### Drei Arbeitsweisen

`[shoot] genre` in `<shoot>/fotocull.toml`, Vorgabe `hochzeit`; die Oberfläche
fragt beim ersten Öffnen eines Ordners, auf der Kommandozeile setzt
`--genre portrait` sie (bei `scan`, `measure`, `score`, `select`).

| | Durchgänge | Wertung | Serien | Highlights |
|---|---|---|---|---|
| **Hochzeit** | Gesichter, Gesichtsqualität, Motiv, Ästhetik, Qualität, Vektor | `0,35 emotion + 0,25 moment + 0,15 composition + 0,25 messung` | Zeit und Hash, dazu Vektor | Szenen, Quote je Phase, Establisher zuerst, MMR, höchstens eins je Szene; Folge nach Aufnahmezeit |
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

**Stufe 3 für alle Arbeitsweisen, ohne Modellaufruf** (`zeroshot.py`): Texte werden einmal
mit dem SigLIP-2-Textturm eingebettet, auf der Platte zwischengespeichert (Schlüssel:
Modell und Hash der Prompts) und gegen die gespeicherten Bildvektoren gehalten, kalibriert
wie SigLIP selbst, mit Sigmoid und `logit_scale`/`logit_bias`. Daraus entstehen **Gefühl**
und **Moment** (Kontrast gegen Neutral, im Shooting auf 0–10 gerankt; ohne Gesicht ist das
Gefühl 0), die **Rolle** (Establisher, Anker, Detail, Klammer, mit den Messwerten
verknüpft), bis zu drei **Tags** und **Kinder**: das Alter jedes Gesichts aus dem Modell
`genderage` und der Zero-Shot-Prompt „Kind“, **immer beide** und mit ODER verknüpft (das
Altersmodell übersieht Kinder; der Prompt gilt auch, wenn ein erwachsenes Gesicht im Bild ist);
im Zweifel „Kind“. „Kinder ausschließen“ lässt nur Bilder zu, deren Bewertung geantwortet hat:
ein Bild ohne Bewertung gilt als Kind, auch mit gemessenem Alter.

**Wann eine Bewertung veraltet ist.** Sie speichert ihre Grundlage und wird neu gerechnet,
sobald sich eine Eingabe ändert: das Modell oder der Wortlaut der Prompts, die Schwellen im
Abschnitt `[zeroshot]`, die Gesichtsmessung (Anzahl, Alter, Anteil), der Bildvektor, was die
Rolle bestimmt (Motivanteil, Bildaufbau), was die Klammer bestimmt (Serie, Phase, die
gesichtslosen Bilder derselben Phase) und, falls an, die Antwort von `vlm_tags`. Ein zweiter
Lauf ohne Änderung bewertet nichts neu. **„Neu bewerten“** in der Oberfläche (Kommandozeile:
`fotocull score <shoot> --neu`) rechnet alles neu und ersetzt die alten Bewertungen erst am
Ende; bricht man ab, bleiben sie. Entscheidungen von Hand bleiben immer. Bilder ohne Bildvektor
warten nicht, sondern stehen als „ohne Embedding“ auf der Karte: erst messen.

Mit den Vektoren kommen zwei Dinge in die Oberfläche: das Suchfeld
(`GET /api/search?q=ringtausch`) und „Ähnliche“ (`GET /api/images/{id}/similar`)
im Einzelbild. Das Textmodell bleibt nach der ersten Suche geladen.

### Optional: Bildbeschreibung (`vlm_tags`)

Ein kleines Sprachmodell (Qwen3.5-2B, Apache-2.0, rund 4,6 GB Gewichte, im Speicher rund 5 GB mit bfloat16 und rund 9 GB in float32; nur für Hochzeiten) kann jedes Arbeitsbild lesen und
Tags, Rolle und Minderjährige selbst benennen. Es ist **aus**, bis du es in den Einstellungen
unter „Lokale Modelle“ als Zusatz installierst (die Installation schaltet es ein, ein Knopf
schaltet es wieder aus; Konfiguration `measure.vlm_tags`). Seine Tags und seine Rolle gehen den
Zero-Shot-Werten vor; Kinder werden mit dem Zero-Shot und der Gesichtsmessung verodert. Auf dem
Prozessor kostet es rund 18 Sekunden je Bild, auf Metal oder CUDA deutlich weniger. Ungültige
Antworten werden verworfen, nicht zurechtgebogen.

### Lizenz der Gewichte

fotocull ist für den eigenen Gebrauch. Die Gewichte von InsightFace (Gesichter und Alter),
TOPIQ (Gesichtsqualität, Ästhetik) und LIQE (Qualität) sind **nur
nicht-kommerziell** nutzbar, die von SAMP-Net (Bildaufbau) sind lizenzrechtlich
ungeklärt. Wer fotocull oder seine Ergebnisse in ein verkauftes Produkt
einbaut, ersetzt sie; Facets `licensing.py` nennt freie Ersatzmodelle. Quelle und
Lizenz jedes Modells: [THIRD_PARTY.md](THIRD_PARTY.md), oder `fotocull models`.

### Auf dem Mac (M3) und auf der CPU

Die torch-Durchgänge (Motiv, Ästhetik, Qualität, Bildaufbau, Vektor) rechnen auf
`mps`. **Die Gesichter laufen auch auf dem Mac auf der CPU**: CoreML kommt für den
Detektor nicht zum Einsatz (CUDA, wo vorhanden). `FOTOCULL_DEVICE=cpu` erzwingt die CPU für alles. Es ist immer nur ein Modell
geladen, deshalb reichen 18 GB gemeinsamer Speicher für jedes einzeln. Zahlen für
den Mac stehen noch aus, `fotocull bench` misst sie dort.

Gemessen auf **einer Linux-CPU mit 12 Kernen, ohne GPU** (Arbeitsbilder mit 1616 px,
6 Bilder, nach einem Anlaufbild; die Gesichter rechnen seitdem ohne das Paket, die Zahl
von 272 ms stammt noch von früher):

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

### Plattformen und Rechenwerk

fotocull gibt es als Paket für vier Systeme. Die Pakete bringen kein torch mit; die Modelle
installiert die App danach selbst (siehe oben) und wählt dabei den Paketsatz.

| Paket | Rechenwerk der Modelle |
|---|---|
| macOS Apple Silicon (`fotocull-<version>-macos-arm64.dmg`) | Metal (MPS) |
| macOS Intel (`fotocull-<version>-macos-x86_64.dmg`) | Prozessor; Metal nur mit einer dafür unterstützten AMD-Karte |
| Windows x64 (`fotocull-<version>-windows-x64.zip`) | NVIDIA CUDA, wenn Karte und Treiber da sind, sonst Prozessor |
| Linux x64 (`fotocull-<version>-linux-x86_64.tar.gz`) | NVIDIA CUDA, wenn Karte und Treiber da sind, sonst Prozessor |

Die Gesichter rechnen überall auf dem Prozessor (die festgelegte onnxruntime ist die CPU-Fassung). Alle Pakete sind unsigniert.

**CUDA oder Prozessor** entscheidet uv bei der Installation (`--torch-backend auto`, nach dem
installierten NVIDIA-Treiber; der Schritt heißt „CUDA prüfen“ und lässt sich abbrechen). Die App
nimmt nur `cpu` oder `cu132` an: nur dafür gibt es die festgelegten torch- und
torchvision-Fassungen, und nur diese kennt das mitgelieferte uv (der PyTorch-Index hat sie auch
für CUDA 13.4, uv 0.13.10 aber nicht). Nennt uv etwas anderes (ROCm, XPU, eine andere
CUDA-Fassung), läuft es auf dem Prozessor, mit Hinweis. Scheitert die Erkennung, steht
„CUDA-Erkennung fehlgeschlagen, läuft auf dem Prozessor“ samt der Meldung von uv auf der Karte
„Lokale Modelle“ und in `~/.fotocull/runtime/ready.json` (`torch_backend_note`). Was
tatsächlich installiert ist (aus `torch.__version__`), steht in `torch_backend`; stimmt es nicht
mit dem Verlangten überein, installiert die App torch und torchvision noch einmal neu. Die
festgelegte torch-Fassung gibt es derzeit nur für CUDA 13.2 (Treiber ab 580); ältere Treiber
bekommen den Prozessor, bis die Pins auf eine ältere CUDA-Fassung passen. Erzwingen:
`FOTOCULL_TORCH_BACKEND=cpu` (oder `cu132`) vor dem Start der App; ein anderer Wert bricht die
Installation mit einer Fehlermeldung ab. Neu installieren, wenn eine Karte dazukommt
(Einstellungen › Lokale Modelle › Entfernen, dann Installieren). Die Installation benutzt immer
das fest eingetragene, per Prüfsumme geprüfte uv, nie eines aus dem PATH, und nur fertige
Räder (`--no-build`): fehlt eins, weicht uv auf eine ältere Fassung aus, statt zu kompilieren.
Ist eine NVIDIA-Karte da, aber der Treiber älter als 580, steht auf der Karte „Lokale Modelle“
(und bei `fotocull models`) ein Hinweis mit Karte und Treiber: die Modelle laufen dann auf
dem Prozessor.

**macOS Apple Silicon braucht macOS 15 oder neuer für die Modelle.** Die festgelegten Pakete
gibt es dort erst ab macOS 14 (torch 2.15, torchvision, onnxruntime) und ab macOS 15 (OpenCV 5.1).
Auf einem älteren macOS lehnt die Installation vorab ab und sagt es; die App selbst läuft ab
macOS 13. Der Intel-Mac (älterer Satz) braucht nur macOS 13.

**Intel-Mac.** PyTorch veröffentlicht für macOS x86_64 nichts nach torch 2.2.2. Die Laufzeit
bekommt darum einen eigenen, älteren Satz (`fotocull/measure/requirements-lokal-macos-x86_64.txt`:
torch 2.2.2, NumPy 1, transformers 4.57, onnxruntime 1.23). Geprüft ist, dass Motiv (BiRefNet),
Ästhetik, Qualität, Gesichtsqualität, Bildaufbau, Vektor (SigLIP 2) und Gesichter damit
laufen; die SigLIP-Vektoren sind identisch mit denen des neuen Satzes (Kosinus 1,0). **Nicht verfügbar ist die Bildbeschreibung
(`vlm_tags`)**: Qwen3.5 braucht transformers ab 5.2 und damit torch ab 2.6. Die Karte
„Lokale Modelle“ nennt das, die Installation lehnt sie ab, ein Lauf überspringt sie mit
Hinweis. Auf dem Prozessor ist das Motiv auch hier langsam (siehe oben).

**Windows.** `fotocull.exe` ist die Oberfläche (WebView2 des Systems, wie bei Edge). Für
Kommandozeile und MCP-Server liegt daneben `fotocull-cli.exe`: ein Programm ohne Konsole hat
keine brauchbare Standardein- und -ausgabe. Ein Ordner, auf `fotocull.exe` gezogen (oder
„Öffnen mit“), öffnet das Fenster mit diesem Shooting.

```json
{"mcpServers": {"fotocull": {"command": "C:\\Pfad\\zu\\fotocull\\fotocull-cli.exe", "args": ["mcp"]}}}
```

**Linux.** Das Paket bringt kein Fenster-Toolkit mit (GTK und Qt hängen an
Systembibliotheken). `./fotocull` startet den Server und öffnet die Oberfläche im Browser
(`http://127.0.0.1:8420/`); den Ordner des Shootings tippt man dort als Pfad ein, oder man
gibt ihn beim Start mit: `./fotocull /Pfad/zum/Shooting`. Beendet wird mit Strg+C im Terminal
oder, ohne Terminal, mit dem Knopf „Beenden“ oben rechts in der Oberfläche. Ist der Port
belegt, endet der Start mit einer Meldung (anderer Port: `fotocull ui --desktop --port 8421`).
Mit `pip install fotocull[desktop]` und GTK oder Qt öffnet sich stattdessen ein Fenster.
**Mindestens glibc 2.35** (Ubuntu 22.04, Debian 12, Fedora 36 oder neuer): das Paket entsteht
auf Ubuntu 22.04 und läuft nicht auf Systemen mit älterer glibc. Die Modelle brauchen glibc
2.28 (die Räder von torch).

### Das DMG

Das DMG bleibt schlank und ohne torch (PyInstaller schließt es mit Absicht aus).
Die Modelle kommen aus der App selbst, siehe „Installieren aus der App“. Die
`.py`-Quellen von fotocull liegen als Daten im Bundle (`fotocull-src`), damit der
Worker der Laufzeit sie findet.

## MCP-Server

`fotocull mcp` startet einen MCP-Server über stdin/stdout, damit ein MCP-Client (ein
KI-Agent) die Vorauswahl bedienen kann: Shootings ansehen, die Stufen laufen lassen,
Bilder durchsehen, Entscheidungen setzen und exportieren. Er braucht keine zusätzliche
Abhängigkeit und kein Netz: Modelle installiert oder lädt er nie, das bleibt Sache der
App (Einstellungen › Lokale Modelle). Gemessen und gezeigt werden nur die Arbeitsbilder,
nie die Raws. `--offline` gilt auch hier.

Eintrag in der Konfiguration des MCP-Clients, aus dem Quellbaum:

```json
{"mcpServers": {"fotocull": {"command": "fotocull", "args": ["mcp"]}}}
```

und mit der App (die Datei im Bundle versteht dasselbe Unterkommando; unter Windows
`fotocull-cli.exe`, siehe „Plattformen und Rechenwerk“):

```json
{"mcpServers": {"fotocull": {"command": "/Applications/fotocull.app/Contents/MacOS/fotocull", "args": ["mcp"]}}}
```

Jedes Werkzeug nimmt `shoot`, den absoluten Pfad des Ordners mit den Raws.

- `list_shoots`: die bekannten und zuletzt geöffneten Shootings mit nächstem Schritt
- `shoot_status`: Zahlen je Stufe, Arbeitsweise, Läufe, DNG-Arbeitsbilder, Modelle bereit?
- `set_genre`: Arbeitsweise (`hochzeit`, `portrait`, `landschaft`) festlegen
- `scan`: einlesen, prüfen, messen, Serien (`retry_dng`, `genre`); meldet Fortschritt
- `measure`: lokale Modelle messen lassen (`genre`, `passes`); fehlende werden übersprungen
- `score`: bewerten (`neu` rechnet alles neu, Entscheidungen von Hand bleiben)
- `select`: auswählen (`highlights`, `full`)
- `list_images`: Bilder mit Filtern (Entscheidung, Phase, Tag, Rolle, Augen zu, gesehen) und Sortierung, mit `limit` und `offset`
- `get_image`: alles zu einem Bild, ohne es als gesehen zu vermerken
- `get_preview`: das Arbeitsbild als JPEG, auf `max_edge` Pixel (höchstens 2048) verkleinert
- `search`: Textsuche über die Bildvektoren
- `similar`: die ähnlichsten Bilder zu einem Bild
- `set_decision`: `highlight`, `full`, `out` oder `clear`; zählt wie eine Entscheidung von Hand
- `export_xmp`: XMP-Sidecars schreiben; ohne `write` nur ein Probelauf
- `models_status`: welche Modelle da sind und ob sie für jede Arbeitsweise reichen

Die langen Werkzeuge (`scan`, `measure`, `score`, `select`) laufen in eigenen Threads: der
Server antwortet währenddessen auf `ping`, sendet `notifications/progress`, wenn die Anfrage
einen `progressToken` hat, und bricht bei `notifications/cancelled` ab. Dieselben Stufen, die
die Oberfläche startet, laufen hier; dateibasierte Sperren unter `~/.fotocull` sorgen dafür,
dass Oberfläche, Kommandozeile und MCP-Server nicht zugleich im selben Shooting arbeiten
und nie zwei Prozesse zugleich Modelle laden. Der zweite bekommt eine klare Meldung statt
einer Warteschlange. Auf stdout steht nur das Protokoll, alles andere im Log (stderr).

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
packaging/build-dmg.sh [arm64|x86_64]    # macOS; Standard: die Architektur des Rechners
packaging/build-linux.sh                 # Linux x86_64, tar.gz
packaging\build-windows.ps1              # Windows x64, zip (PowerShell)
```

Gebaut wird je für das System, auf dem das Skript läuft; ein Cross-Build gibt es nicht.
Für die jeweils andere Mac-Architektur braucht es ein Python dieser Architektur
(`PYTHON=…`, auf Apple Silicon für Intel mit `arch -x86_64`). Die Workflow-Datei
`.github/workflows/build.yml` baut alle vier Pakete (von Hand oder mit einem Tag `v*`) und
hängt sie als Artefakte an den Lauf; sie veröffentlicht nichts.

Erzeugt am Beispiel macOS `packaging/dist/fotocull.app` und daraus
`packaging/dist/fotocull-0.1.0-macos-arm64.dmg` (~33 MB). Die App bringt Python, Pillow,
numpy, den Server und die Oberfläche mit. Die Modelle installiert sie auf Wunsch selbst
(siehe oben).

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
