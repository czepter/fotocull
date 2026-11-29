# fotocull — Design

> **Teilweise überholt (2026-11-28).** Bewertung und Auswahl über Claude (API, Abo,
> Batch) und über FastVLM entfallen: fotocull arbeitet seitdem ganz lokal, nach Facet,
> auf vorgerenderten JPEG/DNG-Sidecars. Maßgeblich für Stufen 1b bis 4, die
> Arbeitsweisen und die Installation ist
> [2026-11-28-lokale-modelle.md](2026-11-28-lokale-modelle.md). Dieser Entwurf bleibt
> als Geschichte stehen; Index, Preview, Export und Oberfläche gelten weiter.

Stand: 2026-08-30

## 1. Zweck

Nach einer Hochzeit liegen 2500–3500 ARW auf dem NAS. Daraus müssen zwei
Auswahlen entstehen:

| Auswahl | Umfang | Zweck | Zeitdruck |
|---|---|---|---|
| Highlights | 20–40 Bilder | Blogpost, Social, schnelle Vorschau für das Paar | hoch, am Tag danach |
| Vollauswahl | 400–700 Bilder | fertige Galerie für das Paar | normal |

Der Umfang der Vollauswahl richtet sich nach Länge der Hochzeit und
Dichte der Ereignisse und wird pro Shooting vorgegeben, nicht berechnet.

fotocull erzeugt beide Auswahlen als Vorschlag, den ein Mensch in einer
lokalen Web-UI durchgeht und korrigiert. Das Ergebnis landet als
XMP-Sidecar neben den ARWs, sodass Lightroom es beim Import übernimmt.

## 2. Nicht-Ziele

- **Keine Bildbearbeitung.** Keine Entwicklungseinstellungen, keine
  Presets, keine Retusche. fotocull wählt aus, mehr nicht.
- **Kein Schreiben in den Lightroom-Katalog.** Eine `.lrcat` ist eine
  SQLite-Datei, die sich beschreiben ließe, aber das erzwingt ein
  geschlossenes Lightroom und riskiert den Katalog. XMP-Sidecars
  erreichen dasselbe ohne dieses Risiko.
- **Kein Ersatz für die Endkontrolle.** Die Vorauswahl spart Zeit, sie
  entscheidet nicht.
- **Keine Gesichtserkennung im Sinne von Identifikation.** Gesichter
  werden lokalisiert und auf Bildqualität bewertet, nicht identifiziert
  oder über Bilder hinweg zugeordnet.

## 3. Gemessene Grundlagen

Gemessen am 2026-08-30 auf MacBook mit M3 Pro, 12 Kerne, 18 GB RAM,
gegen ein TrueNAS über SMB per Gigabit-Kabel. Datensatz:
`2026/08 Viola + Chris Hochzeit`, 2923 ARW.

| Messung | Ergebnis |
|---|---|
| Volle ARW sequenziell lesen | 99 MB/s, ~50 MB pro Datei |
| Eingebetteter Preview | 1616×1080, 0,33 MB |
| Preview-Extraktion, 1 Thread | 47 ms/Datei → 2,3 min für 2923 |
| Preview-Extraktion, 8 Threads | 20 ms/Datei → **1,0 min für 2923** |
| Preview-Extraktion, 16 Threads | 22 ms/Datei — keine weitere Verbesserung |

Daraus folgen drei Entwurfsentscheidungen:

1. **Nur der eingebettete Preview wird gelesen, nie die volle ARW.**
   Faktor 150 weniger Daten. Die ARW wird ausschließlich angefasst, um
   den Preview-Offset aus dem TIFF-IFD zu lesen.
2. **8 parallele Leser.** Der Sprung von 1 auf 4 Threads halbiert die
   Zeit, ab 8 ist Schluss. Bei 14 MB/s ist die Leitung zu 11 % ausgelastet
   — begrenzend ist die SMB-Latenz pro Dateiöffnung, nicht die Bandbreite.
   Mehr Threads verstecken mehr Wartezeit, bis die Latenz gesättigt ist.
3. **Alles läuft auf 1616×1080.** Sony legt keinen Preview in voller
   Auflösung in die ARW, anders als Canon. Das ist keine Einschränkung:
   das Vision-Modell bekommt ohnehin ~800 px, und die UI zeigt nicht mehr.

**Bekannte Schwäche daraus:** Schärfe wird auf 1616 px beurteilt, nicht
auf 100 %. Bei Portraits zuverlässig. Bei Gruppenbildern, wo ein Gesicht
60 px groß ist, rutschen leicht verwackelte Bilder durch. Bewusst
akzeptiert. Ausbaupfad, falls es in der Praxis stört: für Bilder, die es
in die engere Auswahl schaffen, die volle ARW nachladen und die
Schärfemessung auf den Gesichtsregionen wiederholen — das betrifft ~150
Bilder und kostet damit unter einer Minute.

## 4. Warum eine Pipeline mit Stufen

Die naheliegende Lösung wäre, alle 2923 Bilder an ein Vision-Modell zu
geben. Das funktioniert, verschwendet aber Geld für eine Erkenntnis, die
lokal gratis zu haben ist: dass ein Bild verwackelt ist oder dass es das
vierte von sieben aus derselben Serie ist.

Die Stufen sind deshalb nach Kosten sortiert. Jede Stufe wirft weg, was
die nächste sonst bezahlen müsste.

```
2923 ARW
  │
  ├─ Stufe 0  Index          Preview + EXIF lesen               ~1 min, 0 €
  ├─ Stufe 1  Technik        Schärfe, Belichtung, Augen         ~2 min, 0 €
  ├─ Stufe 2  Serien         Cluster bilden, Bester pro Cluster ~10 s, 0 €
  │                                            ↓ ~1000 übrig
  ├─ Stufe 3  Bewertung      Claude Haiku, Batch-API            Minuten bis Stunden, ~0,55 $
  │                                            ↓ Top ~150
  ├─ Stufe 4  Highlights     Claude Opus, ein Aufruf            ~1 min, ~0,30 $
  ├─ Stufe 5  UI             Mensch korrigiert                  variabel
  └─ Stufe 6  Export         XMP-Sidecars                       ~5 s, 0 €
```

Jede Stufe ist einzeln aufrufbar und schreibt ihr Ergebnis in die
Datenbank. Ein Abbruch in Stufe 4 wirft Stufe 0–3 nicht weg. Das ist bei
einer Stufe, die Geld kostet und zehn Minuten läuft, keine Bequemlichkeit
sondern Voraussetzung.

## 5. Datenhaltung

Zwei Orte, nach Lebensdauer getrennt:

**Zustand — im Heimatverzeichnis.**
`~/.fotocull/<shoot-id>/index.sqlite`, etwa 1–2 MB. Enthält Index, alle
Messwerte, alle Modellbewertungen, alle menschlichen Entscheidungen.
`<shoot-id>` ist ein Hash des absoluten Shooting-Pfads; daneben liegt
`shoot.txt` mit dem Pfad im Klartext, weil ein Hash allein niemandem sagt,
wozu er gehört.

Ursprünglich lag der Index als `<shoot>/.fotocull/index.sqlite` neben den
Bildern, damit die teuer erkauften Bewertungen ein Verschieben oder
Archivieren überleben. Diese Entscheidung ist gekippt: liegt das Shooting
auf einem SMB-Laufwerk, verweigert macOS jedem Prozess ohne die Freigabe
für Netzwerkbände den Zugriff — und dann war nicht nur das Bild
unerreichbar, sondern auch alles, was fotocull darüber schon wusste. Der
neue Preis dafür: wer den Shooting-Ordner verschiebt, ändert den Hash und
damit die Zuordnung. Dagegen steht `fotocull relink <shoot>` — es sucht
unter `~/.fotocull` nach Zuständen, deren Ordner verschwunden ist, und
gleicht deren `rel_path`-Einträge gegen die Dateien im neuen Ordner ab.
Passt die Stichprobe, hängt `--von <kennung>` den Zustand um; die
Oberfläche bietet dasselbe beim Öffnen als Knopf an. Übernommen wird nie
von selbst: Bewertungen aus einem fremden Shooting wäre man teuer wieder
los.

**Previews — wegwerfbar.**
`~/.fotocull/<shoot-id>/previews/<sha1>.jpg`, ~960 MB pro Hochzeit.
Lokale SSD, weil die UI hier zufällig zugreift und SMB-Latenz das Blättern
zäh machen würde. Löschbar; ein erneuter Lauf von Stufe 0 stellt sie in
einer Minute wieder her.

Beim Öffnen eines Shootings zieht `db.relocate()` einen vorhandenen alten
Index aus `<shoot>/.fotocull/` und alte Previews aus
`~/Library/Caches/fotocull/` einmalig an den neuen Ort.

### Schema

```sql
CREATE TABLE image (
  id            INTEGER PRIMARY KEY,
  rel_path      TEXT NOT NULL UNIQUE,  -- relativ zum Shooting-Ordner
  filename      TEXT NOT NULL,         -- ILCE-7M4_06644679_DSC04079.ARW
  phase         TEXT,                  -- aus dem Ordnernamen: "01 Trauung"
  captured_at   TEXT,                  -- ISO 8601, aus EXIF, nicht Dateidatum
  camera_serial TEXT,                  -- trennt die zwei Bodies
  preview_sha1  TEXT,                  -- Dateiname im Cache
  width         INTEGER,
  height        INTEGER
);

CREATE TABLE technical (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  sharpness     REAL,     -- Laplacian-Varianz, auf Gesichtern falls vorhanden
  exposure      REAL,     -- Median-Luminanz 0..1
  clipping      REAL,     -- Anteil ausgefressener/abgesoffener Pixel
  face_count    INTEGER,
  face_quality  REAL,     -- bestes Gesicht, Vision.framework, 0..1
  phash         TEXT,     -- 64 bit hex
  verdict       TEXT      -- 'ok' | 'soft' | 'dark' | 'eyes' | 'noface'
);

CREATE TABLE cluster (
  id            INTEGER PRIMARY KEY,
  representative INTEGER REFERENCES image(id)
);
CREATE TABLE cluster_member (
  cluster_id    INTEGER REFERENCES cluster(id),
  image_id      INTEGER REFERENCES image(id),
  PRIMARY KEY (cluster_id, image_id)
);

CREATE TABLE score (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  model         TEXT,     -- 'claude-haiku-4-5'
  emotion       INTEGER,  -- 0..10
  moment        INTEGER,  -- 0..10
  composition   INTEGER,  -- 0..10
  tags          TEXT,     -- JSON-Array
  reason        TEXT,     -- ein Satz, erscheint in der UI
  scored_at     TEXT
);

CREATE TABLE decision (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  tier          TEXT,     -- 'highlight' | 'full' | 'out'
  source        TEXT,     -- 'model' | 'human'
  rank          INTEGER,  -- nur bei 'highlight': Reihenfolge im Erzählbogen
  decided_at    TEXT
);
```

`decision.source` ist der Kern der UI: eine menschliche Entscheidung
überschreibt die des Modells und wird von einem erneuten Lauf der Stufen
3–4 **nicht** angefasst. Wer 200 Bilder durchgeklickt hat, verliert das
nicht, weil er die Bewertung noch einmal laufen lässt.

## 6. Stufen im Einzelnen

### Stufe 0 — Index

Rekursiv alle `*.ARW` finden. Ordner, deren Name mit `Neuer Ordner`
beginnt oder die leer sind, werden übersprungen — im Testdatensatz lagen
drei davon herum.

Pro Datei: TIFF-Header lesen, Endianness aus den ersten zwei Bytes, IFD0
anspringen, Tag `0x0201` (Preview-Offset) und `0x0202` (Länge) lesen,
Preview extrahieren, in den Cache schreiben. EXIF-Aufnahmezeit und
Kamera-Seriennummer aus derselben IFD-Struktur.

`phase` kommt aus dem ersten Pfadsegment unterhalb des Shooting-Ordners
(`01 Trauung`, `02 Mittag`, …). Liegen Bilder direkt im Wurzelverzeichnis
oder in `99 Import`, ist die Phase `null` — solche Bilder nehmen an der
Phasen-Quotierung in Stufe 4 nicht teil, sind aber sonst gleichberechtigt.

8 Threads. Idempotent: bereits indizierte Dateien werden übersprungen,
ein zweiter Lauf nach Nachschub kostet nur die neuen.

### Stufe 1 — Technik

Auf dem Preview, keine ARW-Zugriffe.

- **Schärfe:** Varianz des Laplacian. Wenn Gesichter erkannt wurden, nur
  auf deren Regionen — ein Portrait mit unscharfem Hintergrund ist scharf,
  eine global gemessene Varianz sagt das Gegenteil.
- **Belichtung:** Median-Luminanz und Anteil geclippter Pixel.
- **Gesichter:** Apple Vision.framework über `pyobjc-framework-Vision`.
  `VNDetectFaceRectanglesRequest` für die Positionen,
  `VNDetectFaceCaptureQualityRequest` für einen Qualitätswert pro Gesicht,
  der Unschärfe, Belichtung und Augenöffnung bereits zusammenfasst. Läuft
  auf der Neural Engine, kein Modell-Download, keine Zusatzabhängigkeit
  über pyobjc hinaus.
- **pHash:** 8×8-DCT auf dem Graustufenbild, 64 Bit. Grundlage für Stufe 2.

`verdict` ist eine Ampel, kein Urteil. Ein Bild mit `verdict = 'soft'`
fliegt nicht raus, es startet in Stufe 3 mit Nachteil und wird in der UI
entsprechend einsortiert.

Schwellenwerte gehören in eine Konfigurationsdatei, nicht in den Code.
Kameras, Objektive und Lichtsituationen unterscheiden sich; was auf einer
Sommerhochzeit im Freien richtig ist, ist in einer dunklen Kirche falsch.
Ein fester Wert im Quelltext wäre eine Annahme, die niemand nachjustieren
kann. Startwerte in `fotocull.toml`, pro Shooting überschreibbar.

### Stufe 2 — Serien

Zwei Bilder gehören zum selben Cluster, wenn beide gelten:

- Aufnahmezeit weniger als 3 s auseinander (konfigurierbar), **und**
- Hamming-Abstand der pHashes unter 8 (konfigurierbar).

Beide Bedingungen sind nötig. Zeit allein wirft zwei Kameras zusammen, die
gleichzeitig in verschiedene Richtungen fotografieren — bei zwei Bodies der
Normalfall. Hash allein wirft die Zeremonie mit dem Sektempfang zusammen,
wenn beide vor derselben Wand stattfinden.

Sortiert wird nach `captured_at`, nicht nach Dateinamen: die zwei Bodies
haben unabhängige Zähler, `DSC04079` und `DSC02311` können dieselbe Sekunde
sein.

Pro Cluster geht der Beste weiter, gewichtet aus `face_quality`, `sharpness`
und Gesichtsanzahl. Der Rest bleibt in der Datenbank und ist in der UI
hinter dem Repräsentanten aufklappbar — bei Gruppenbildern ist der
technisch beste nicht immer der, bei dem alle gucken.

Erwartete Reduktion auf Basis des Testdatensatzes: 2923 → 900–1200. Das
ist eine Schätzung, keine Messung; sie wird beim ersten echten Lauf geprüft
und dieses Dokument entsprechend korrigiert.

### Stufe 3 — Bewertung

Die Cluster-Repräsentanten gehen an Claude Haiku 4.5 über die Batch-API.
Preview auf 800 px längste Kante, das sind ~570 Bild-Token.

Batch, nicht einzeln: halber Preis, und die Latenz ist gleichgültig, weil
zwischen Bewertung und Durchsehen ohnehin eine Pause liegt. Die Batch-API
sagt nur zu, innerhalb von 24 h fertig zu werden; in der Praxis sind es
Minuten bis wenige Stunden. Wer das Ergebnis sofort braucht, ruft
`score --no-batch` auf und zahlt den doppelten Preis. **Ergebnisse
kommen in beliebiger Reihenfolge zurück und werden über `custom_id`
zugeordnet, nie über die Position.**

Structured Outputs mit festem Schema:

```json
{
  "emotion":     0,   // 0-10: echtes Gefühl im Bild. Lachen, Tränen,
                      //       Zärtlichkeit. Ein neutrales Gesicht ist 2,
                      //       kein Gesicht ist 0.
  "moment":      0,   // 0-10: passiert etwas Erzählbares? Ringtausch,
                      //       Kuss, Anschnitt. Ein schönes Portrait ohne
                      //       Handlung ist 4, ein Detail ohne Menschen 2.
  "composition": 0,   // 0-10: Bildaufbau, Licht, Hintergrund, Ablenkungen.
  "tags":        [],  // aus fester Liste, siehe unten
  "reason":      ""   // ein Satz Deutsch, erscheint in der UI
}
```

Feste Tag-Liste, damit die UI danach filtern kann:
`kiss`, `tears`, `laughter`, `hug`, `dance`, `ring`, `cake`, `speech`,
`group`, `portrait`, `couple`, `detail`, `venue`, `guest`, `child`,
`candid`, `posed`.

`reason` ist kein Beiwerk. Wer 1000 Vorschläge durchgeht, muss sehen
können, *warum* ein Bild vorgeschlagen wurde, sonst klickt er blind.

**Wer bewertet, ist eine Wahl, keine Annahme.** Die Batch-API setzt einen
API-Schlüssel voraus. Wer stattdessen ein Claude-Abo hat und Claude Code
installiert, ruft dieselbe Bewertung über `--backend claude-cli` auf: fotocull
startet `claude -p` im Nicht-interaktiven Modus und benutzt damit die Anmeldung,
die auf dem Rechner schon liegt. Kein Rechnungsposten, dafür kein Batch.

| Backend | Anmeldung | Kosten | Tempo |
|---|---|---|---|
| `api-batch` | `ANTHROPIC_API_KEY` | ~0,55 $ | Minuten bis Stunden |
| `api` | `ANTHROPIC_API_KEY` | doppelt | sofort |
| `claude-cli` | installierte Claude-Anmeldung | keine Rechnung | ~6,7 s pro Bild |

Gemessen am 2026-08-30 mit Claude Code 2.1.251, Modell `haiku`: ein Bild pro
Aufruf 10,5 s, vier Bilder pro Aufruf 27 s. Der Aufruf trägt rund 23k
Cache-Token Grundlast, unabhängig von der Zahl der Bilder — die Grundlast ist
der Systemprompt der CLI, nicht das Bild. Daraus folgt, dass mehrere Bilder pro
Aufruf gehen: sechs, konfigurierbar. Für 1000 Repräsentanten bei drei
gleichzeitigen Aufrufen rund 40 Minuten.

Zwei Eigenheiten, die den Weg prägen:

1. **Die Bilder werden in ein Arbeitsverzeichnis kopiert, nicht verlinkt.** Ein
   Symlink, der aus dem Arbeitsverzeichnis herauszeigt, wird vom `Read`-Werkzeug
   abgelehnt — der Aufruf läuft durch und meldet „Datei nicht gefunden", also
   ein stiller Fehlschlag. Die Kopie wird gleich auf 800 px verkleinert.
2. **`ANTHROPIC_API_KEY` wird aus der Umgebung des Unterprozesses entfernt.**
   Sonst zahlt der Schlüssel, obwohl das Abo gewählt wurde. Umgekehrt ist
   `--bare` unbrauchbar: es liest laut CLI-Hilfe OAuth und Keychain nie und
   erzwingt genau den Schlüssel.

Die Zuordnung läuft auch hier über einen Namen, nie über die Position: jedes
Bild bekommt im Arbeitsverzeichnis einen kurzen Namen (`01.jpg`), und eine
Antwort ohne passenden Namen wird vermerkt, nicht geraten.

Der Prompt bekommt neben dem Bild die Phase (`01 Trauung`) mit — ein
Detailfoto während der Trauung ist anders zu bewerten als dasselbe Foto
beim Sektempfang.

**Was das Modell nicht bekommt und nicht tut:** es entscheidet nicht über
Aufnahme oder Ausschluss und sieht die technischen Messwerte nicht. Es
bewertet nur, was es sieht. Die Zusammenführung passiert in Stufe 4, im
Code, nachvollziehbar.

### Stufe 4 — Auswahl

**Vollauswahl** (Zielgröße als Parameter, 400–700). Reine Rechnung, kein
Modell:

```
gesamt = 0.40 * emotion + 0.30 * moment + 0.20 * composition
       + 0.10 * technik_normalisiert
```

Absteigend sortieren, bis die Zielgröße erreicht ist, mit einer
Nebenbedingung: pro Phase mindestens der Anteil, den die Phase am
Gesamtbestand hat, halbiert. Ohne das gewinnen die Portraits, weil
Portraits durchweg besser bewertet werden als Sektempfang-Schnappschüsse,
und die Galerie erzählt den Tag nicht mehr.

**Highlights** (20–40). Hier reicht Sortieren nicht. Die 30
höchstbewerteten Bilder sind mit hoher Wahrscheinlichkeit acht Varianten
desselben Kussmoments — Cluster-Bildung fängt Serien ab, aber nicht
dieselbe Szene aus zwei Kameras oder zwei Minuten später noch einmal.

Deshalb geht die Auswahl an Claude Opus 5: die Top ~150 nach Punktzahl,
als Bilder plus Phase, Uhrzeit und Bewertung, mit dem Auftrag, daraus eine
Folge von N Bildern zu wählen, die den Tag chronologisch erzählt, jede
Phase vertritt und keine Szene doppelt zeigt. Rückgabe ist eine geordnete
Liste von `custom_id` plus je ein Satz Begründung.

Über `claude-cli` läuft dieser Schritt **ohne Bilder**: 150 Bilder in einer
CLI-Sitzung sprengen das Fenster. Das Modell bekommt stattdessen Punktzahl,
Phase, Uhrzeit, Tags und die Begründung aus Stufe 3 als Text — es entscheidet
also auf dem Urteil, das in Stufe 3 am Bild gefällt wurde. Schlechter als der
Blick auf die Bilder, aber der einzige Weg, der in eine Sitzung passt.

Die Ordnung ist Teil des Ergebnisses und landet in `decision.rank` — für
einen Blogpost ist die Reihenfolge die halbe Arbeit.

Menschliche Entscheidungen aus früheren Läufen bleiben unangetastet. Sind
schon 12 Highlights von Hand gesetzt, wählt das Modell nur die restlichen
und bekommt die 12 als gesetzt mitgeteilt, damit es nicht dieselbe Szene
noch einmal vorschlägt.

### Stufe 5 — UI

Lokaler Server, Browser. Backend siehe Abschnitt 7. Das Frontend wird
separat entworfen; dieses Dokument legt nur die Schnittstelle fest.

Was die UI können muss, damit die Pipeline ihren Zweck erfüllt:

- Raster über alle Kandidaten, nach Phase und Zeit sortiert
- Filter auf Tier, Phase, Tags, `verdict`
- Große Ansicht mit Tastatursteuerung, ohne Maus bedienbar —
  Pfeiltasten blättern, Zifferntasten setzen das Tier
- `reason` und die Messwerte sichtbar am Bild
- Cluster aufklappbar: „7 weitere aus dieser Serie"
- Highlights in ihrer Reihenfolge, per Drag umsortierbar
- Laufender Zähler gegen die Zielgröße

### Stufe 6 — Export

Pro ausgewähltem Bild ein XMP-Sidecar neben der ARW:
`ILCE-7M4_06644679_DSC04079.xmp` — Basisname ohne Endung, so erwartet
Lightroom es bei Raw-Dateien.

| Tier | `xmp:Rating` | `xmp:Label` | `dc:subject` |
|---|---|---|---|
| highlight | 5 | Rot | `fotocull:highlight`, plus die Tags |
| full | 3 | Gelb | `fotocull:full`, plus die Tags |
| out | — | — | keine Datei |

Für `out` wird bewusst nichts geschrieben. Ein Ausschluss ist eine
Meinung, die niemand in die Dateien neben den Originalen tragen muss.

**Sicherung vor bestehenden Sidecars:** Existiert bereits eine `.xmp` —
etwa weil das Shooting schon einmal in Lightroom war — wird sie **nicht**
überschrieben. Stattdessen werden `Rating`, `Label` und `dc:subject` in
die vorhandene Datei gemischt und alle anderen Felder unverändert
gelassen. Schlägt das Einlesen fehl, wird die Datei übersprungen und am
Ende gemeldet. Entwicklungseinstellungen eines Kunden zu zerstören ist der
einzige wirklich teure Fehler, den dieses Tool machen kann.

Zusätzlich `--list`: die Dateinamen ohne Endung, komma-getrennt, für das
Suchfeld in Lightroom. Zu benutzen mit **Text → Dateiname → „Enthält
eines"**, nicht mit „Enthält" — letzteres verknüpft mit UND und findet
nichts.

## 7. Schnittstellen

### CLI

```
fotocull scan   <shoot>                      Stufe 0+1+2
fotocull score  <shoot> [--model MODELL]     Stufe 3
fotocull select <shoot> --highlights 30 --full 550
fotocull ui     <shoot> [--port 8420]        Stufe 5
fotocull export <shoot> [--xmp] [--list]     Stufe 6
fotocull status <shoot>                      Was ist gelaufen, was kostete es
```

`--dry-run` auf `export`, weil das die einzige Stufe ist, die außerhalb des
eigenen Verzeichnisses schreibt.

### HTTP-API

Der Server ist ausschließlich an `127.0.0.1` gebunden. Keine
Authentifizierung, weil er nicht erreichbar ist; das ist eine bewusste
Entscheidung, die gilt, solange die Bindung bleibt.

| Methode | Pfad | Zweck |
|---|---|---|
| `GET` | `/api/shoot` | Name, Phasen, Zählwerte, Zielgrößen, Stand der Stufen |
| `GET` | `/api/images` | Liste. Parameter: `phase`, `tier`, `tag`, `verdict`, `sort`, `limit`, `offset` |
| `GET` | `/api/images/{id}` | Ein Bild mit allen Messwerten, Bewertung, Cluster-Geschwistern |
| `GET` | `/api/preview/{id}?w=800` | JPEG aus dem Cache, skaliert |
| `PUT` | `/api/images/{id}/decision` | `{tier, rank?}` → setzt `source='human'` |
| `PUT` | `/api/highlights/order` | `{ids: [...]}` → schreibt `rank` neu |
| `POST` | `/api/export` | `{xmp: bool, list: bool, dry_run: bool}` |

`GET /api/images` liefert pro Eintrag alles, was eine Kachel braucht —
`id`, `filename`, `phase`, `captured_at`, `tier`, `source`, die drei
Bewertungswerte, `tags`, `reason`, `verdict`, `cluster_size`. Ein
Nachladen pro Kachel wäre bei 1000 Kacheln eine Kaskade von 1000
Anfragen; die Liste ist der einzige Ort, an dem das verhindert werden kann.

## 8. Abhängigkeiten

| Paket | Wofür | Warum nicht anders |
|---|---|---|
| `pillow` | JPEG dekodieren und skalieren | — |
| `numpy` | Laplacian, pHash, Statistik | — |
| `pyobjc-framework-Vision` | Gesichter, Qualität | Apple-Bordmittel, Neural Engine |
| `anthropic` | Stufe 3+4 | offizielles SDK |
| `fastapi`, `uvicorn` | Stufe 5 | — |
| `pywebview` | Desktop-Fenster, nativer Ordnerdialog | ein Fenster mit WKWebView statt einer Node-Toolchain; siehe UI-Flow, Abschnitt 4 |

`pyobjc-framework-Vision` und `pywebview` sind optional. Fehlt Vision, wird die
Schärfe global statt auf den Gesichtern gemessen und `face_count` bleibt 0 —
die Pipeline läuft weiter, statt auszufallen. Fehlt pywebview, bleibt
`fotocull ui` im Browser.

Die Bewertung über `--backend claude-cli` braucht kein Paket, sondern das
installierte `claude` im PATH.

**Kein OpenCV.** Ursprünglich vorgesehen, dann gestrichen: Vision.framework
macht die Gesichtserkennung besser und ohne Modell-Download, und Laplacian
und pHash sind in numpy je unter zehn Zeilen. OpenCV wäre eine
90-MB-Abhängigkeit für zwei Faltungen gewesen.

Das TIFF-IFD wird direkt gelesen, ohne `exiftool` und ohne
`rawpy`/`libraw` — es sind rund 20 Zeilen `struct.unpack`, im Messlauf
bereits erprobt, und es hält eine Systemabhängigkeit aus dem Projekt
heraus.

## 9. Kosten

Pro Hochzeit mit 2923 ARW, ~1000 Repräsentanten, ~570 Bild-Token bei
800 px. Stufe 3 sind ~1000 unabhängige Aufrufe und geht über die
Batch-API mit 50 % Rabatt. Stufe 4 ist ein einzelner Aufruf, der alle
Kandidaten gemeinsam sieht — Batch bringt dort nichts und kostet nur
Wartezeit:

| Stufe | Umfang | Modell | Kosten |
|---|---|---|---|
| 0–2 | 2923 | lokal | 0 $ |
| 3 | ~1000 | Claude Haiku 4.5, Batch | ~0,55 $ |
| 4 | ~150 in einem Aufruf | Claude Opus 5, ohne Batch | ~0,30 $ |
| **Summe** | | | **~0,85 $** |

Über `--backend claude-cli` entfällt diese Rechnung vollständig; die Aufrufe
zählen stattdessen gegen die Grenzen des Abos. `fotocull status` weist für
diese Läufe „über Abo, keine Rechnung" aus und zeigt trotzdem die Token.

Zum Vergleich: Imagen liegt bei etwa 0,05 $ pro Bild, für dieselbe Hochzeit
also rund 150 $.

Alle Werte sind gerechnet, nicht gemessen. Sie hängen an der
Reduktionsrate aus Stufe 2, die ihrerseits geschätzt ist — verdoppelt
sich die Zahl der Repräsentanten, verdoppelt sich Stufe 3.

`fotocull status` zeigt die tatsächlich angefallenen Token und Kosten aus
`response.usage`, damit die Schätzung nach dem ersten echten Lauf durch
gemessene Werte ersetzt werden kann.

## 10. Datenschutz

Hochzeitsfotos zeigen Gäste, die dem nicht zugestimmt haben. In Stufe 3
und 4 verlassen Bilder das eigene Netz.

Voraussetzungen, bevor das produktiv läuft:

- Auftragsverarbeitungsvertrag mit Anthropic
- Eintrag in der eigenen Datenschutzerklärung und im
  Verarbeitungsverzeichnis
- Prüfen, ob der Vertrag mit dem Brautpaar das abdeckt

Was das Tool dafür tut: Stufe 0–2 laufen vollständig lokal und sind für
sich brauchbar. Wer `score` und `select` nicht aufruft, bekommt eine rein
technische Vorauswahl ohne jede Datenübertragung. Ein
`--offline`-Schalter erzwingt das und lässt jeden Netzaufruf fehlschlagen,
statt ihn stillschweigend zu tun.

## 11. Fehlerverhalten

| Fall | Verhalten |
|---|---|
| NAS während `scan` weg | Stufe bricht ab, Datenbank behält alles Fertige, erneuter Aufruf macht weiter |
| ARW ohne Preview-Tag | Bild wird mit `verdict='nopreview'` markiert, nicht übersprungen — es taucht in der UI auf und geht nicht verloren |
| Batch-Eintrag mit Fehler | Bild bleibt ohne Bewertung, `select` behandelt es als Punktzahl 0, UI zeigt es als „nicht bewertet" |
| Batch-Antwort ohne passende `custom_id` | protokolliert, ignoriert |
| Modell liefert Schema-Verstoß | Structured Outputs verhindert das; passiert es doch, wird der Eintrag verworfen und einmal wiederholt |
| Sidecar existiert schon | zusammenführen, nie überschreiben, siehe Stufe 6 |
| Preview-Cache gelöscht | `scan` erkennt fehlende Dateien und holt nur diese nach |

Ein Bild verschwindet nie stillschweigend. Jedes indizierte Bild ist in der
UI auffindbar, notfalls mit dem Vermerk, warum es keine Bewertung hat.

## 12. Prüfung

Ein `pytest`-Lauf, keine Frameworks darüber hinaus. Was geprüft wird, ist
das, was still falsch sein kann:

- **IFD-Parser** gegen eine echte ARW: gefundene Preview-Größe stimmt mit
  dem JPEG-SOF-Marker überein.
- **pHash**: identisches Bild → Abstand 0; um 1 px verschoben → Abstand
  unter 8; anderes Motiv → über 20.
- **Clustering**: zwei Kameras, gleiche Sekunde, verschiedene Motive →
  zwei Cluster, nicht eins. Das ist der Fehler, der bei zwei Bodies am
  ehesten passiert und in der Auswahl unsichtbar bleibt.
- **XMP-Merge**: bestehende Sidecar mit Entwicklungseinstellungen behält
  sie, bekommt Rating und Label dazu.
- **Batch-Zuordnung**: Antworten in umgekehrter Reihenfolge werden korrekt
  zugeordnet.

Die Bewertungsqualität selbst wird nicht automatisiert geprüft. Sie wird
an einer Hochzeit gemessen, die bereits von Hand ausgewählt wurde: wie
viele der menschlichen Highlights findet das Tool in seinen Top 40? Dieser
Wert gehört in dieses Dokument, sobald er vorliegt.

## 13. Offene Punkte

Zu klären, bevor Stufe 3 gebaut wird:

1. **Zwei-Kamera-Winkel.** Beide Bodies fotografieren denselben Moment aus
   verschiedenen Richtungen. Das sind keine Duplikate — aber für die
   Highlights sollten sie nicht beide rein. Bislang fängt das nur Stufe 4
   ab, über das Modell. Ob das reicht, zeigt der erste Lauf.
2. **Reduktionsrate.** Die 900–1200 nach Stufe 2 sind geschätzt. Fällt die
   Zahl deutlich höher aus, steigen die Kosten von Stufe 3 proportional.
3. **Verlässlichkeit der Gesichtsqualität.** `VNDetectFaceCaptureQuality`
   ist auf Portraits trainiert. Wie gut der Wert bei Gesichtern von 60 px
   in Gruppenbildern trägt, ist unbekannt und sollte an einem bekannten
   Satz geprüft werden, bevor er 10 % der Gesamtpunktzahl bestimmt.
