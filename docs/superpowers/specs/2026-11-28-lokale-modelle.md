# fotocull — Lokale Modelle aus Facet

Stand: 2026-11-28

## 1. Zweck

fotocull bewertet heute in Stufe 3 über Claude (API oder Abo) oder grob über
FastVLM. Alles, was sich ohne Sprachmodell messen lässt — Ästhetik, Bildaufbau,
technische Qualität, offene Augen, Schärfe auf dem Motiv, Ähnlichkeit — misst
es nur mit Laplacian, Median und pHash.

Facet (MIT, github.com/czepter/facet, Fork von ncoevoet/facet) hat dafür
erprobte Modelle. Dieses Dokument legt fest, welche davon fotocull übernimmt,
wie sie ohne Docker auf einem Mac mit Apple Silicon (und jedem anderen Rechner)
laufen, und wie aus einer Hochzeitsvorauswahl drei Arbeitsweisen werden:
**Hochzeit, Portrait, Landschaft**.

Übernommen wird Code, nicht Facet als Ganzes: kein Angular, keine
Facet-Datenbank, kein Docker, keine Benutzerverwaltung. fotocull bleibt
eine Pipeline mit Stufen und einer Datei Oberfläche.

## 2. Warum Python und nicht Rust

Die Zeit einer Hochzeit (3000 Raws) geht in drei Posten:

1. Preview lesen über SMB — begrenzt durch die Latenz pro Dateiöffnung
   (Design 2026-08-30, Abschnitt 3). Eine andere Sprache ändert daran nichts.
2. Modellrechnung — läuft in nativen Kernen: Metal über torch MPS, die
   MLX für das Sprachmodell. Aus
   Rust würden dieselben Kerne aufgerufen.
3. Claude — Netz.

Was Python selbst kostet, ist der Klebstoff dazwischen, geschätzt unter 5 %.
Ein Rewrite in Rust müsste jede Vorverarbeitung (Skalierung, Normierung,
Farbraum) Bit für Bit nachbauen; jede Abweichung verschiebt Werte, ohne dass
ein Test es merkt. Der Gewinn auf dem M3 liegt woanders:

- **Ein Modell nach dem anderen über alle Bilder**, gebündelt, danach
  entladen. 18 GB gemeinsamer Speicher reichen für jedes Modell einzeln, nicht
  für alle gleichzeitig.
- **Das passende Rechenwerk je Modell:** die torch-Modelle laufen über MPS in
  float16, wo das Ergebnis gleich bleibt. InsightFace liegt als ONNX vor und läuft
  auch auf dem Mac auf der **CPU**: mit `ctx_id=-1` zwingt InsightFace seine
  Sitzungen ohnehin dorthin, und CoreML-Sitzungen für den dynamischen Detektor zu
  bauen wäre verschwendet und unsicher (wie Facet: CUDA, wenn da, sonst CPU).
- **Messen statt schätzen:** `fotocull bench <shoot>` misst je Durchgang
  Millisekunden pro Bild auf dem Rechner, auf dem es läuft.

## 3. Was aus Facet kommt

| Durchgang | Modell | Rechenwerk Mac | Ergebnis | Lizenz der Gewichte |
|---|---|---|---|---|
| `faces` | InsightFace buffalo_l | ONNX Runtime, CPU (CUDA wo da) | Gesichter, Augen offen/zu, Augenschärfe, Gesichtsanteil | nur nicht-kommerziell |
| `face_iqa` | TOPIQ-NR-Face (pyiqa) | MPS | Gesichtsqualität 0..1 | nur nicht-kommerziell |
| `saliency` | BiRefNet_dynamic | MPS | Motivmaske → Motivschärfe, Motivanteil | MIT |
| `aesthetic` | TOPIQ-IAA (pyiqa) | MPS | Ästhetik 1..10 (AVA) | nur nicht-kommerziell |
| `quality` | LIQE (pyiqa) | MPS | technische Qualität 1..5 | nur nicht-kommerziell |
| `composition` | SAMP-Net | MPS | Bildaufbau | unklar |
| `embedding` | SigLIP 2 so400m NaFlex | MPS | 1152-d-Vektor → Ähnlichkeit, Textsuche | Apache-2.0 |

Dazu ohne Modell, mit numpy auf dem Preview: **Dynamikumfang** (Spanne der
Luminanz zwischen 1. und 99. Perzentil) und **Kontrast** (Standardabweichung
der Luminanz).

**Lizenz:** fotocull ist für den eigenen Gebrauch. Vier der Modelle dürfen
nicht in ein verkauftes Produkt. Jeder Durchgang trägt seine Lizenz im Code,
`fotocull models` zeigt sie an. Wer später verkaufen will, findet in Facets
`licensing.py` die kommerziell freien Ersatzmodelle (YuNet/SFace für
Gesichter, CLIP-MLP für Ästhetik).

Was bewusst **nicht** kommt: Qwen-VLM-Tagging (Stufe 3 hat dafür Claude und
FastVLM), Gesichter-Clustering über Personen (Design 2026-08-30, Nicht-Ziele:
keine Identifikation), Karten, Kapseln, Alben, Gewichtsoptimierung.

Facets Code steht unter MIT; übernommene Dateien behalten den Hinweis, und
`THIRD_PARTY.md` nennt Facet und jedes Modell mit Quelle und Lizenz.

## 4. Einbau in die Pipeline

```
Stufe 0  Index          unverändert
Stufe 1  Technik        unverändert (Laplacian, Belichtung, Apple Vision, pHash)
Stufe 1b Messung   NEU  lokale Modelle, je nach Arbeitsweise
Stufe 2  Serien         + Ähnlichkeit über Embeddings
Stufe 2.5 Vorauswahl    Hochzeit unverändert; Portrait und Landschaft
                        wählen je Serie nach Wertung, ohne Modellaufruf
Stufe 3  Bewertung      + Backend `lokal`: Wertung aus Stufe 1b, ohne Netz
Stufe 4  Auswahl        Gewichte je Arbeitsweise; Highlights für Portrait und
                        Landschaft ohne Sprachmodell
```

### Stufe 1b — Messung

Modul `fotocull/measure/`. Je Durchgang eine Datei mit derselben
Schnittstelle:

```python
class Pass:
    name: str                 # 'faces', 'aesthetic', ...
    licence: str
    def load(self, device: Device) -> None: ...
    def run(self, images: list[Path]) -> list[dict]: ...   # gebündelt
    def unload(self) -> None: ...
```

`measure.run(shoot, con, cfg, progress)` nimmt die Durchgänge der
Arbeitsweise, lädt einen, schickt alle noch nicht gemessenen Bilder in Bündeln
durch, schreibt, entlädt, nimmt den nächsten. Idempotent je Durchgang: ein
Abbruch nach `faces` wirft `faces` nicht weg, ein zweiter Lauf misst nur, was
fehlt. Ein Durchgang, dessen Paket fehlt, wird mit Vermerk übersprungen, nicht
zum Fehler — wie Apple Vision heute.

Gemessen wird auf dem Preview im Cache, nie auf dem Raw.

**Rechenwerk** (`fotocull/measure/device.py`): torch `mps` > `cuda` > `cpu`,
ONNX Runtime (nur die Gesichter) `CUDAExecutionProvider` >
`CPUExecutionProvider`, auf dem Mac also CPU. `FOTOCULL_DEVICE=cpu` erzwingt die CPU. float16 nur,
wo der Durchgang es ausdrücklich verträgt.

**Gewichte** liegen unter `~/.fotocull/models/` (Hugging Face über `cache_dir`,
InsightFace über `root`, SAMP-Net als Datei mit SHA-256). `fotocull models`
zeigt Rechenwerk, Pakete, Gewichte und Lizenzen; `fotocull models --download`
lädt alles vorab, damit der erste Lauf nicht mitten in der Hochzeit 3 GB zieht.

**Tabelle:**

```sql
CREATE TABLE IF NOT EXISTS measure (
  image_id        INTEGER PRIMARY KEY REFERENCES image(id),
  -- faces
  faces           INTEGER,  -- Anzahl, InsightFace
  face_ratio      REAL,     -- Fläche des größten Gesichts / Bildfläche
  eyes_closed     INTEGER,  -- Gesichter mit geschlossenen Augen (EAR)
  eye_sharpness   REAL,     -- Laplacian auf den Augen des größten Gesichts
  -- face_iqa
  face_iqa        REAL,     -- 0..1
  -- saliency
  subject_sharpness REAL,   -- Laplacian innerhalb der Motivmaske
  subject_ratio   REAL,     -- Anteil der Maske am Bild
  -- aesthetic / quality / composition
  aesthetic       REAL,     -- 1..10
  quality         REAL,     -- 1..5
  composition     REAL,     -- SAMP-Net, roh
  -- ohne Modell
  dynamic_range   REAL,     -- 0..1
  contrast        REAL,     -- 0..1
  -- welcher Durchgang ist gelaufen (JSON-Objekt name -> Modellkennung)
  passes          TEXT
);
CREATE TABLE IF NOT EXISTS embedding (
  image_id  INTEGER PRIMARY KEY REFERENCES image(id),
  model     TEXT,
  vector    BLOB              -- float16, L2-normiert
);
```

`passes` statt einer Spalte je Durchgang „gelaufen": ein Bild ohne Gesicht
hat `faces = 0`, das ist ein Messwert und nicht „nicht gemessen".

### Stufe 2 — Serien

Bisher gehören zwei Bilder zusammen, wenn Zeit **und** pHash passen. Neu
kommt eine zweite Regel dazu, nur wenn Embeddings da sind:

- Aufnahmezeit unter `cluster.scene_seconds` (20 s) auseinander **und**
  Kosinus-Ähnlichkeit über `cluster.min_cosine` (0,93).

Das fängt, was pHash nicht sieht: dieselbe Szene aus der zweiten Kamera, eine
Belichtungsreihe (Landschaft), den Kuss zwei Sekunden später mit anderem
Ausschnitt. Ohne Embeddings rechnet die Stufe wie bisher.

Der Repräsentant einer Serie ist bei vorhandener Messung das Bild mit der
höchsten Wertung der Arbeitsweise (Abschnitt 5), sonst wie bisher.

### Stufe 3 — Backend `lokal`

Ein Backend wie die anderen, aber ohne Modellaufruf: es liest die Messung und
schreibt die Wertung der Arbeitsweise. Kein Netz, deshalb auch unter
`--offline` erlaubt. `auto` wählt es nie für Hochzeiten (dort fehlen ohne
Sprachmodell Emotion, Moment, Rolle und Minderjährige) und immer für Portrait
und Landschaft, wenn die Messung gelaufen ist.

Für Hochzeiten bleibt Claude die Bewertung; die Messung geht als vierter
Summand in Stufe 4 ein und ersetzt `technik_normalisiert`.

### Stufe 4 — Auswahl

Jede Messgröße wird **innerhalb des Shootings** auf 0..1 gerankt
(Perzentilrang). Die Modelle haben verschiedene Skalen, und ein dunkles
Kirchenshooting soll nicht gegen eine Sommerwiese verlieren. Fehlt eine Größe,
fällt ihr Gewicht weg und die übrigen werden auf 1 umgelegt.

## 5. Drei Arbeitsweisen

`shoot.genre` in der Konfiguration, pro Shooting in `<shoot>/fotocull.toml`,
Vorgabe `hochzeit`. Die Oberfläche fragt beim ersten Öffnen eines Ordners.

### Hochzeit

Wie bisher, mit drei Änderungen:

- **Durchgänge:** faces, face_iqa, saliency, aesthetic, quality, embedding.
- **Augen zu** beim größten Gesicht oder bei mehr als einem Drittel einer
  Gruppe setzt `verdict = 'eyes'` (heute nur über die Vision-Qualität).
- **Stufe 4:**
  `0,35·emotion + 0,25·moment + 0,15·composition + 0,25·messung`, mit
  `messung = 0,30·aesthetic + 0,25·eye_sharpness + 0,20·face_iqa +
  0,15·subject_sharpness + 0,10·quality`. Die Highlights gehen weiter an
  Claude, weil nur ein Sprachmodell den Tag als Erzählung sieht.

### Portrait

Ein Mensch, viele Posen. Entscheidend sind Augen und Gesicht; Emotion und
Moment liefern die Modelle aus Facet nicht, und ein Portraitshooting braucht
sie weniger als eine Hochzeit.

- **Durchgänge:** faces, face_iqa, aesthetic, quality, composition, embedding.
- **Wertung** (nach Facets Kategorie `portrait`, auf die Messgrößen hier
  umgelegt): `0,35·aesthetic + 0,18·eye_sharpness + 0,16·face_iqa +
  0,14·composition + 0,09·quality + 0,04·contrast + 0,04·exposure_ok`.
- **Harte Regel:** Augen zu beim Hauptgesicht → nie Highlight, in der
  Vollauswahl nur, wenn die Serie kein anderes Bild hat.
- **Serien** sind Posen: pro Serie bis zu `shortlist.max_picks` Bilder nach
  Wertung, ohne Modellaufruf.
- **Highlights** ohne Sprachmodell: Auswahl nach Wertung mit Vielfalt über
  Embeddings (MMR, λ = 0,7) — sonst sind die zehn besten zehn Mal dieselbe
  Pose.

### Landschaft

Keine Gesichter, dafür Licht, Aufbau und Belichtungsreihen.

- **Durchgänge:** saliency, aesthetic, quality, composition, embedding.
- **Wertung** (nach Facets Kategorie `landscape`): `0,55·aesthetic +
  0,14·dynamic_range + 0,12·composition + 0,10·quality +
  0,06·subject_sharpness + 0,03·contrast`.
- **Serien** fangen Belichtungsreihen über die Embedding-Regel; der
  Repräsentant ist das Bild mit dem höchsten Dynamikumfang ohne Clipping.
- **Highlights** wie Portrait: Wertung mit Vielfalt über Embeddings.
- **Kein `verdict = 'noface'`:** in der Landschaft ist das kein Hinweis.

Alle Gewichte stehen in `config.DEFAULTS["genre"]` und sind wie die übrigen
Schwellen pro Shooting überschreibbar.

## 6. Suche und Ähnliche

Mit Embeddings kommen zwei Dinge in die Oberfläche, die heute fehlen:

- **Textsuche:** `GET /api/search?q=ringtausch` rechnet den Text mit
  SigLIP 2 und sortiert die Bilder nach Kosinus. Das Textmodell bleibt nach
  dem ersten Aufruf geladen.
- **Ähnliche:** `GET /api/images/{id}/similar` — die nächsten Bilder im
  ganzen Shooting, nicht nur in der Serie.

## 7. Installation

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[api,faces,desktop,lokal]'
fotocull models --download
fotocull ui "<shoot>" --desktop
```

Das Extra `lokal` zieht torch, torchvision, transformers, pyiqa, insightface,
onnxruntime, opencv-python-headless, timm, einops und kornia. Auf macOS mit
Apple Silicon bringt das PyPI-Rad von torch MPS mit; die Gesichter rechnen über
onnxruntime auf der CPU. Docker braucht es nirgends.

Das DMG bleibt schlank und ohne torch (PyInstaller schließt torch, transformers
und timm aus, das bleibt so). Die Modelle kommen **aus der App selbst**, siehe
den nächsten Abschnitt; `pip install` und `fotocull models --download` bleiben
der Weg für Entwickler.

### Installation in der App

Wer fotocull als App bekommt, soll kein Terminal öffnen müssen. Die
Einstellungen haben dafür die Karte „Lokale Modelle“ mit einem Knopf:
„Installieren“, später „Aktualisieren“ und „Entfernen“. Der Knopf deckt zwei Fälle
ab, die der Prozess selbst unterscheidet (`measure.mode()`):

- **`inprocess`**: der laufende Prozess kann die Pakete des Extras `lokal`
  importieren (Installation aus dem Quellbaum). Installieren lädt nur die
  fehlenden Gewichte.
- **`runtime`** / **`missing`**: er kann es nicht (das DMG, oder ein Quellbaum ohne
  Extra). Dann baut die App eine eigene Laufzeit unter `~/.fotocull/runtime/` und
  lädt die Gewichte danach durch sie. `runtime` heißt, sie steht schon;
  `missing`, dass es noch nichts gibt.

**Laufzeit bauen** (`fotocull/runtime.py`, nur Standardbibliothek, damit es in der
eingefrorenen App läuft):

1. `uv` suchen: im `PATH`, sonst eine fest eingetragene Version von
   github.com/astral-sh/uv laden, gegen die SHA-256 prüfen und nach
   `runtime/bin/uv` entpacken. Unterstützt: macOS arm64 und x86_64, Linux x86_64
   und aarch64; für jede steht die Prüfsumme im Code. Andere Plattformen
   bekommen eine Fehlermeldung, kein ungeprüftes Binary.
2. `uv venv runtime/venv --python 3.12`: uv holt sich bei Bedarf selbst ein
   Python.
3. `uv pip install -r requirements-lokal.txt` aus dem Paket: festgelegte
   Versionen für pillow, numpy und das Extra `lokal`. OpenCV in der
   `headless`-Fassung (die Abhängigkeit von pyiqa und insightface auf
   `opencv-python` wird überschrieben). Unter Linux ohne `nvidia-smi` kommt torch
   vom CPU-Index.
4. uv läuft mit sauberer Umgebung (`UV_NO_CONFIG`, eigener Cache und eigenes
   Python-Verzeichnis unter `runtime/`); seine Ausgabe wird in Fortschritt
   übersetzt.
5. Zuletzt schreibt die App `runtime/ready.json` (Version von fotocull, Hash der
   Requirements, Python-Version). Ein anderer Hash heißt „Aktualisierung
   nötig“, nicht „kaputt“; ein Abbruch hinterlässt keine Markierung, die Laufzeit
   gilt dann als unvollständig und der nächste Lauf setzt sie fort.

Vorher prüft die App den freien Platz (rund 3 GB für die Pakete plus die Gewichte
der gewählten Durchgänge) und lehnt unter `--offline` ab.

**Messen durch die Laufzeit.** Hat der Prozess die Pakete nicht, die Laufzeit
aber steht, laufen Messung, Gewichte-Download und `bench` in einem Unterprozess,
`runtime/venv/bin/python -m fotocull.measure.worker`. Er schreibt je Ereignis
eine JSON-Zeile (Fortschritt, Anmerkung, Ergebnis) und arbeitet auf derselben
SQLite-Datei; der Elternprozess hält währenddessen nichts offen. Der Worker
braucht fotocull selbst: aus dem Quellbaum ist `PYTHONPATH` die Projektwurzel,
in der App liegen die `.py`-Quellen als Daten im Bundle (`fotocull-src`). Die
Textsuche braucht einen langlebigen Worker, der SigLIP geladen hält und Anfragen
zeilenweise beantwortet; er läuft hinter demselben Schloss wie der Prozess im
Prozess und startet neu, wenn er gestorben ist.

**Server und Oberfläche.** Die Installation ist ein globaler Auftrag, an kein
Shooting gebunden (`POST /api/models/install`, Fortschritt als Server-Sent
Events, `DELETE` bricht ab und beendet uv beziehungsweise den Worker). Höchstens
eine Installation zugleich, und keine, solange gemessen wird. Vor dem Start
bestätigt man den Lizenzhinweis (vier Modelle nur nicht-kommerziell) und sieht die
Größe des Downloads. Die Fortschrittsanzeige nennt den Schritt: „Laufzeit laden“,
„Pakete installieren“, „Gewichte: aesthetic 340/870 MB“. Wo die App früher
`fotocull models --download` nannte, steht jetzt ein Knopf oder ein Verweis auf
die Karte.

Offene Punkte: Auf dem Mac braucht `insightface` einen Compiler, wenn es für die
Plattform kein Rad gibt; ohne Xcode-Kommandozeilenwerkzeuge fällt dieser eine
Durchgang aus und die Installation meldet es, die anderen laufen. Die App ist
nicht signiert; ein von uv geholtes Python und die Pakete in `~/.fotocull`
unterliegen Gatekeeper nur, soweit sie ausführbar heruntergeladen werden.

## 8. Prüfung

Die Tests laufen ohne torch und ohne Gewichte: jeder Durchgang bekommt eine
Attrappe mit festen Werten. Geprüft wird, was still falsch sein kann:

- ein Durchgang ohne Paket fällt aus, ohne die anderen mitzunehmen
- ein zweiter Lauf misst nur, was fehlt; `faces = 0` gilt als gemessen
- der Perzentilrang hängt nicht von der Skala des Modells ab
- ein fehlendes Maß legt sein Gewicht auf die übrigen um, statt mit 0 zu zählen
- die Embedding-Regel verbindet Bilder nur innerhalb von `scene_seconds`
- Augen zu verhindert ein Portrait-Highlight, aber keine menschliche Entscheidung
- MMR nimmt von zwei fast gleichen Bildern nur eins in die Highlights
- eine menschliche Entscheidung überlebt einen erneuten Lauf von 1b bis 4

Dazu ein Rauchtest gegen die echten Modelle, nur wenn `FOTOCULL_REAL_MODELS=1`
gesetzt ist: zwei Bilder durch jeden Durchgang, Werte im erwarteten Bereich.
