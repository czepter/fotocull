# fotocull — Lokal, wie Facet

Stand: 2026-11-28 (zweite Fassung)

Diese Fassung ersetzt den Teil des Entwurfs vom 2026-08-30, der die Bewertung und
Auswahl über Claude beschreibt (Stufen 3, 4 und die Vorauswahl 2.5). Der Rest
dieses Entwurfs (Index, Preview, XMP-Export, Oberfläche) gilt weiter.

## 1. Zweck und Entscheidung

fotocull arbeitet **ganz lokal**, wie Facet (MIT, github.com/czepter/facet, Fork von
ncoevoet/facet): kein Claude, kein API-Schlüssel, kein Abo, kein FastVLM. Nach der
Installation der Modelle braucht fotocull **kein Netz** mehr. Nur die Installation und der
ausdrückliche Download (`fotocull models --download`) berühren das Netz; **jedes andere Laden
eines Modells ist lokal**, auch ohne `--offline`: Hugging Face (`HF_HUB_OFFLINE`,
`local_files_only`), der Downloader von torch.hub samt den Fassungen, die pyiqa und facexlib
daraus gebunden haben, der CLIP-Download von pyiqa (LIQE; eine vorhandene Datei mit passender
Prüfsumme gilt) sind während des Ladens gesperrt, und die eigenen Downloads (SAMP-Net,
Gesichtsmodelle) verweigern sich mit „Gewichte fehlen oder sind beschädigt“. Der ausdrückliche
Download (`fetch`, über `measure --download`, `bench --download`, den Messauftrag mit `download`
und die Installation) öffnet ein Netzfenster; es läuft nie zugleich mit einem lokalen Laden
(Schloss, gezählter Wächter), die Suche wartet also, solange ein Download läuft. Ein bewegter
`main`-Zweig lädt nie still neue Dateien.
`--offline` sperrt zusätzlich die Installation und die Downloads.

Bewertet wird in drei Schichten, die alle auf dem Preview laufen:

1. **Messung** (Stufe 1b): Modelle messen, was Laplacian und pHash nicht sehen
   (Ästhetik, Bildaufbau, Qualität, Augen, Gesichter und ihr Alter, Motivschärfe)
   und schreiben einen SigLIP-2-Vektor je Bild.
2. **Zero-Shot über die Vektoren** (Stufe 3): Texte werden einmal eingebettet und
   gegen die schon vorhandenen Bildvektoren gehalten. Daraus entstehen Emotion,
   Moment, Rolle, Tags und ein zweites Signal für Kinder. Kein weiterer Bilddurchlauf.
3. **Auswahl** (Stufe 4): Szenen aus Aufnahmezeiten, Quoten je Phase, MMR über die
   Vektoren. Alles Rechnung im Code, nachvollziehbar.

Drei Arbeitsweisen: **Hochzeit, Portrait, Landschaft**. Übernommen wird Code, nicht
Facet als Ganzes: kein Angular, keine Facet-Datenbank, kein Docker, keine
Benutzerverwaltung.

## 2. Warum Python und nicht Rust

Die Zeit einer Hochzeit (3000 Raws) geht in drei Posten:

1. Preview lesen über SMB — begrenzt durch die Latenz pro Dateiöffnung
   (Design 2026-08-30, Abschnitt 3). Eine andere Sprache ändert daran nichts.
2. Modellrechnung — läuft in nativen Kernen: Metal über torch MPS, CUDA oder die CPU. Aus
   Rust würden dieselben Kerne aufgerufen.
3. Die Installation der Modelle — Netz, einmalig. Danach rechnet alles lokal.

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

## 3. Arbeitsbilder: DNG-Sidecars mit dem Adobe DNG Converter

Facet entwickelt volle Raws. fotocull **dekodiert nie Sensordaten**: die Modelle und die
Oberfläche sehen ein fertig gerendertes Arbeitsbild, und das Raw wird nur einmal gelesen.

**Ablauf.** Sobald ein Ordner gewählt ist, wandelt fotocull jedes Raw (ARW, CR2, CR3, DNG)
mit dem **Adobe DNG Converter** in ein **verkleinertes, verlustbehaftetes DNG**
(`-lossy -side 1600`, konfigurierbar mit `dng.side_px`, mindestens 1536, der Größe des
Arbeitsbilds; der Wert gehört zum Fingerabdruck des Sidecars, eine Änderung wandelt neu). Diese
DNG-Sidecars sind Temp-Dateien im Cache des Shootings (`~/.fotocull/<id>/dng/`), nie im
Shooting-Ordner und nie etwas, das der Benutzer sieht. („Sidecar“ heißt in diesem Abschnitt
immer dieses DNG; die XMP-Sidecars des Exports sind etwas anderes.) Das Arbeitsbild ist der
**von Adobe gerechnete JPEG-Preview** in diesem DNG (`-p2`, volle Größe in der reduzierten
Auflösung), gelesen mit dem vorhandenen TIFF/DNG-Parser, nach EXIF gedreht und auf
`index.preview_px` (1536) lange Kante begrenzt, als JPEG q90 in `previews/`. Ein
DNG ohne brauchbaren Preview (abgeschnitten, preview-los) wird verworfen und einmal neu
gewandelt; gelingt es auch dann nicht, gilt der eingebettete Preview des Raws, mit
Anmerkung. rawpy ist nicht dabei: der Index läuft im Prozess der App, und das DMG hat
keine Pakete.

**Aufruf.** `<Converter> -dng1.6 -lossy -side <px> -p2 -fl -mp -d <Ausgabeordner> <Raw> ...`, viele
Dateien je Aufruf (der Start kostet einmal je Aufruf; `dng.batch`). `-mp` verarbeitet
mehrere Dateien gleichzeitig und hält die Kerne schon beschäftigt, darum laufen die
Aufrufe hintereinander. Der Converter benennt die Ausgabe nach dem Raw ohne Endung: ein
Aufruf enthält deshalb nie zwei gleiche Namen (dieselbe Dateinummer in zwei
Unterordnern), und jedes Ergebnis wird unter einem Namen aus dem Hash des Pfads im
Shooting abgelegt. Als fertig gilt, was als Datei dasteht, nicht der Exit-Code (der
Converter meldet Fehler still). Ein Abbruch beendet den Converter samt Kindprozessen.
Quelle der Flags: Adobes „Command Line Support in Adobe DNG Converter 16“
(https://helpx.adobe.com/content/dam/help/en/camera-raw/digital-negative/jcr_content/root/content/flex/items/position/position-par/download_section/download-1/dng_converter_commandline.pdf).
Daraus: `-lossy` „Use lossy compression.“, `-side <num>` „Limit size to <num> pixels/side.“,
`-p2` „Set JPEG preview size to full size.“, `-mp` „Process multiple raw files in parallel.“,
`-d <directory>`, und „Options must precede the names of any raw files that they apply to.“
**`-dng1.6` steht immer im Aufruf**: nach den Beispielen desselben PDF ergibt `-dng1.6 -lossy`
„8-bit lossy JPEG compression“, `-dng1.7 -lossy` (auch mit `-side 3000`) dagegen „16-bit lossy
JPEG XL compression“, ohne `-jxl`. JPEG XL (Compression 52546) liest der Parser nicht, und ein
Converter, dessen Vorgabe 1.7 oder neuer ist, schriebe es sonst stillschweigend (der Preview
könnte schrumpfen). Ein solches Sidecar wird sauber abgelehnt (kein Preview, Anmerkung,
eingebetteter Preview). Die DNG-Version gehört zum Fingerabdruck: eine Änderung wandelt neu.

**Wo er liegt.** macOS `/Applications/Adobe DNG Converter.app/Contents/MacOS/Adobe DNG
Converter`, Windows `C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe`,
oder der Pfad aus `dng.converter`. Unter Linux gibt es keinen; ein eingestellter Pfad gilt wie jeder andere. Er muss eine
**ausführbare Datei** sein: ein wine-Aufruf gehört in ein Wrapper-Skript
(`exec wine "Adobe DNG Converter.exe" "$@"`), nicht in den Pfad. fotocull lädt und startet Adobes Installer nicht
selbst (er braucht Administratorrechte und Adobes Bedingungen); die Karte „Lokale
Modelle“ zeigt „gefunden“ oder „fehlt“ und öffnet Adobes Seite im Browser.

**Festschreiben und Fehler.** Jeder fertige Aufruf des Converters wird sofort in die
Datenbank geschrieben (`image`, `dng_state`): ein Abbruch bei 90 % kostet bei der
Wiederholung nur die letzten 10 %. Ein gescheitertes Raw wird mit Größe, Zeit und Stand des
Converters vermerkt und erst wieder versucht, wenn sich eines davon ändert oder der Benutzer
„Erneut versuchen“ wählt; ein Startfehler des Converters gehört nicht zur Datei und wird nicht
vermerkt. Ein Lesefehler lässt die alte Zeile samt Messung stehen. Die Befehlszeile bleibt unter
24 000 Zeichen (Windows: 32 767), auch bei langen Netzpfaden.

**Ohne Converter** nimmt fotocull den eingebetteten Preview des Raws, mit Anmerkung
(`image.preview_source = 'embedded'`; mit Converter `'adobe-dng'`). Ein späterer Lauf nach
der Installation des Converters wertet diese Bilder auf und verwirft ihre Technik,
Messung, Vektoren und Bewertung (Entscheidungen von Hand bleiben). Idempotent: ein Raw,
dessen Arbeitsbild im Cache liegt und das sich nicht geändert hat (Größe, Zeit), wird
übersprungen.

**Kosten, ehrlich.** Der Converter muss jedes Raw ganz lesen (rund 50 MB je Datei, über
SMB spürbar), der alte Weg las nur den Preview. Das erste Öffnen einer Hochzeit dauert
deshalb länger, einmal. Dafür bekommt fotocull Adobes Farbrendering und ein einheitliches
Format für ARW, CR2, CR3 und DNG. Die Zeit je Datei ließ sich hier nicht messen (kein
Converter auf Linux).

**Lage.** Der Preview im DNG ist ungedreht; die Lage steht im IFD0 des DNG und wird immer
auf ihn angewandt (das Standardverfahren für Previews aus DNG, auch bei quadratischen und
Hochformaten; nichts wird geraten). Die Drehung steckt danach im Bild, `image.orientation`
steht auf 1.

**Öffnen und Messen.** Beim Öffnen eines Ordners startet Stufe 0 von selbst, mit
Fortschritt je Datei, danach die Messung, wenn die Modelle installiert sind. Nicht in der
Weiche und nicht im Schnellweg: dort beginnt der gewählte Auftrag selbst mit dem Einlesen.

## 4. Was aus Facet kommt

| Durchgang | Modell | Rechenwerk | Ergebnis | Lizenz der Gewichte |
|---|---|---|---|---|
| `faces` | InsightFace buffalo_l: SCRFD-Detektor, 106 Landmarks, Alter und Geschlecht | ONNX Runtime, CPU (CUDA wo da) | Gesichter, Augen offen/zu, Augenschärfe, Gesichtsanteil, **jüngstes Alter** | nur nicht-kommerziell |
| `face_iqa` | TOPIQ-NR-Face (pyiqa) | torch (MPS/CUDA/CPU) | Gesichtsqualität 0..1 | nur nicht-kommerziell |
| `saliency` | BiRefNet_dynamic | torch | Motivmaske, Motivschärfe, Motivanteil | MIT |
| `aesthetic` | TOPIQ-IAA (pyiqa) | torch | Ästhetik 1..10 (AVA) | nur nicht-kommerziell |
| `quality` | LIQE (pyiqa) | torch | technische Qualität 1..5 | nur nicht-kommerziell |
| `composition` | SAMP-Net | torch | Bildaufbau | unklar |
| `embedding` | SigLIP 2 so400m NaFlex | torch | 1152-d-Vektor | Apache-2.0 |
| `vlm_tags` (optional, Vorgabe aus) | Qwen3.5-2B | torch | Tags, Rolle, Kinder aus dem Bild | Apache-2.0 |

Dazu ohne Modell: **Dynamikumfang** und **Kontrast** (numpy auf dem Preview).

**InsightFace ohne das Paket `insightface`.** Das Paket hat kein Rad für macOS arm64
und braucht einen Compiler; das bräche die Installation in der App. fotocull nutzt
nur drei ONNX-Dateien aus `buffalo_l` (`det_10g`, `2d106det`, `genderage`) und
rechnet sie selbst mit onnxruntime: SCRFD-Anker und NMS, Landmark- und Alters-
Vorverarbeitung nach dem `model_zoo` von InsightFace (MIT). `buffalo_l.zip` kommt von
der Release-Seite von InsightFace mit fester SHA-256.

Was bewusst **nicht** kommt: Gesichter-Clustering über Personen (keine
Identifikation), Karten, Kapseln, Alben. Gewichte und Lizenzen: `THIRD_PARTY.md`.

## 5. Pipeline

```
Stufe 0   Index          Arbeitsbilder aus DNG-Sidecars (Adobe DNG Converter), 1536 px
Stufe 1   Technik        Laplacian, Belichtung, Apple Vision, pHash
Stufe 1b  Messung        lokale Modelle, je nach Arbeitsweise
Stufe 2   Serien         Zeit + pHash, dazu Zeit + Kosinus
Stufe 2.5 Vorauswahl     je Serie die Bilder, die sich unterscheiden (Burst-Regel)
Stufe 3   Bewertung      Zero-Shot über die Vektoren: Emotion, Moment, Rolle, Tags, Kinder
Stufe 4   Auswahl        Szenen, Quoten, MMR; Vollauswahl nach Wertung
```

### Stufe 1b — Messung

Modul `fotocull/measure/`, je Durchgang eine Datei mit derselben Schnittstelle
(`load`, `run`, `unload`). Ein Modell nach dem anderen über alle noch nicht
gemessenen Bilder, danach entladen; idempotent je Durchgang (`measure.passes`).
Ein Durchgang ohne Paket oder Gewichte wird mit Vermerk übersprungen. Rechenwerk:
torch `mps` > `cuda` > `cpu`; `FOTOCULL_DEVICE=cpu` erzwingt die CPU. Die Gesichter
laufen über ONNX Runtime auf der CPU (CUDA, wo vorhanden), auch auf dem Mac.

Tabelle `measure`: `faces`, `face_ratio`, `eyes_closed`, `main_eyes_closed`,
`eye_sharpness`, `min_age`, `face_iqa`, `subject_sharpness`, `subject_ratio`,
`aesthetic`, `quality`, `composition`, `dynamic_range`, `contrast`, `score`,
`score_genre`, `passes`; abgeleitet (`wertung.refresh`, nie gemessen): `focus_signal`, `focus_miss`. `faces = 0` ist ein Messwert, kein Fehlen.
Tabelle `embedding`: Modell, Vektor (float16, L2-normiert).

### Stufe 2 — Serien

Zwei Bilder gehören zusammen, wenn Zeit **und** pHash passen, oder (mit Vektoren)
die Aufnahmezeit unter `cluster.scene_seconds` (20 s) liegt **und** die
Kosinus-Ähnlichkeit `cluster.min_cosine` (0,93) erreicht. Der Vertreter ist das
Bild mit der höchsten Wertung der Arbeitsweise, in der Landschaft das mit dem
größten Dynamikumfang ohne ausgefressene Lichter.

### Stufe 2.5 — Vorauswahl, jede Arbeitsweise

Nach Facets Burst-Regel (`processing/burst_score.py`, Auto-Cull): je Serie zuerst die
Bilder mit scharfem Motiv (nicht „Motiv unscharf“, siehe unten) und offenen Augen beim
Hauptgesicht, dann nach Augenschärfe, Gesichtsqualität und Ästhetik. Bis zu `shortlist.max_picks` Bilder, aber nur, solange sie sich
unterscheiden: liegt die Kosinus-Ähnlichkeit eines Kandidaten zu einem schon
gewählten über `shortlist.distinct_cosine` (0,97), reicht eines von beiden. Ohne
Vektoren zählt allein die Reihenfolge. Kein Modellaufruf.

### Stufe 3 — Zero-Shot über die Vektoren

Facets Weg (`models/prompt_scorer.py`, `tagger.py`, `moment_classifier.py`): Texte
einmal mit dem SigLIP-2-Textturm einbetten (feste Länge 64, kleingeschrieben),
gegen die gespeicherten Bildvektoren halten, je Label über die Prompts maximal
poolen. Kalibriert wird wie bei SigLIP selbst, mit Sigmoid statt Softmax:
`p = sigmoid(exp(logit_scale) * cos + logit_bias)`; die zwei Zahlen stammen aus dem
Modell und werden mit den Texten zwischengespeichert. Die Textvektoren liegen auf der
Platte, geschlüsselt nach Modell und Hash der Prompts (`~/.fotocull/prompts/`), das
Textmodell lädt also nur beim ersten Mal. Kein weiterer Bilddurchlauf.

- **Emotion 0..10**: Kontrast aus Prompts für Lachen, Weinen, Umarmung, Freude gegen
  neutrales Gesicht und keine Personen; Perzentilrang im Shooting auf 0..10. Ohne
  Gesicht (`faces = 0`) ist die Emotion niedrig gedeckelt: „kein Gesicht ist 0“.
- **Moment 0..10**: Hochzeitsmomente (Kuss, Ringtausch, Hochzeitstanz, Anschnitt der
  Torte, Rede, Anstoßen, Brautstrauß, Einzug, Umarmung) gegen gestelltes Portrait
  und ruhiges Detail, ebenso gerankt.
- **Rolle** `establisher | anchor | detail | bracket`: Zero-Shot (weite Aufnahme des
  Ortes oder Außenansicht; Nahaufnahme von Gegenständen) als Kontrast der Logits von „weit“
  und „Detail“ (`zeroshot.role_margin`; ein Abstand zweier Prompts am selben Bild ist
  stabiler als eine absolute Schwelle) mit den Messwerten
  verknüpft: ohne Gesicht und mit großem Motivanteil ist es ein Detail, ohne Gesicht
  mit kleinem Motiv und weit ein Establisher. **Bracket** ist dasselbe Motiv, das in
  einer Phase ohne Gesicht mehrfach wiederkehrt: mindestens drei nicht zur selben
  Serie gehörende Bilder mit Kosinus-Nähe, in der Phase ohne Gesicht.
- **Tags**: die 17 TAGS per Zero-Shot, je Tag eine Schwelle auf der Sigmoid-Wahrscheinlichkeit
  (`zeroshot.tag_threshold`, 0,0003; einzelne Tags in `prompts.TAG_THRESHOLD`), höchstens drei.
  Die Wahrscheinlichkeiten von SigLIP 2 sind wegen des Bias von etwa −16 winzig (der
  Kontrast zwischen Bildern ist gut, die absolute Höhe nicht); Schwellen wie 0,35 schlagen nie an.
  **Abstimmung** an 63 Wikimedia-Commons-Bildern von Hand beschriftet (frei lizenziert, nicht
  im Repository), Vorher (0,35) / Nachher: Tags micro Genauigkeit – / 0,58, Rückruf 0,02 / 0,61;
  Rolle 0,74 / 0,75; Minderjährige Rückruf 2/6 / 6/6 (bei der Schwelle 0,0002 vier Fehlalarme in 57). Die Gesichtsmessung (`min_age`) fand in dieser Stichprobe **keines** der sechs Kinder (jüngstes Gesicht 22 bis 37 Jahre); der Rückruf kommt allein vom Prompt „Kind“. Das schwächste richtig erkannte Kind lag bei 0,00075, die Schwelle 0,0002 hält rund 1,3 Logits Abstand (eine erste Schwelle 0,0006 lag nur knapp darunter und war an denselben 63 Bildern gewählt; sie ist bewusst weiter gesenkt, mit zwei Fehlalarmen mehr als Preis). Bei anderer Kamera und anderem Licht kann der Abstand schrumpfen. Grenzen: kleine
  Stichprobe, nicht unsere Kamera, Auswahl der Commons-Kategorien verzerrt (viele Orte, Ringe,
  Torten, Kinder), Beschriftung aus Titel und Kategorie, tears/laughter/speech kommen nicht
  vor. Tags sind Vorschläge zum Suchen; der Wert gilt als Größenordnung, nicht als Messung der
  Kamera des Nutzers.
- **Minderjährige**: ODER aus zwei Signalen. (1) Das jüngste erkannte Gesicht ist unter
  `zeroshot.min_age` (18), Alter aus dem Modell `genderage` (`measure.min_age`). (2) Der beste
  Prompt „Kind“ erreicht `zeroshot.child_threshold` (0,0002, bewusst niedrig, **eine** Schwelle, Rückruf vor Genauigkeit),
  auch wenn Gesichter erkannt wurden und alle erwachsen wirken: ein Kind mit zu kleinem Gesicht
  darf ein Erwachsenengesicht daneben nicht übertönen. Die Prompts „nur Erwachsene“ und „keine
  Menschen“ gehen nicht ein. Im Zweifel wahr: die alte Kostenasymmetrie.
  **Filter in Stufe 4** (`select.shows_minors`, die einzige Stelle): `score.minors` ODER
  `measure.min_age < 18`; weiß man von einem Bild weder das eine noch das andere (nicht
  bewertet und nicht auf Gesichter gemessen), gilt es als unbekannt und damit als Kind.
  Ist nichts bewertet oder gemessen, verweigert der Lauf: „Kinder ausschließen braucht die
  Modelle“.
- Ergebnis in die Spalten der Tabelle `score` (`emotion`, `moment`, `role`, `tags`,
  `minors`); `model` ist `siglip2-zeroshot@<Hash der Prompts>`. `composition` bleibt
  der Bildaufbau aus SAMP-Net.
- **Optional `vlm_tags`** (gebaut, `measure/vlm_tags.py`): ein kleines Sprachmodell (Qwen3.5-2B,
  Apache-2.0, rund 4,6 GB, transformers auf Metal, CUDA oder CPU) liest jedes Arbeitsbild und
  antwortet mit einem JSON-Objekt: bis zu drei der 17 TAGS, eine der vier Rollen
  (establisher, anchor, detail, bracket) und Ja/Nein für Minderjährige („im Zweifel ja“).
  Aufruf wie in Facets VLM-Tagger (Chat-Vorlage ohne Denkmodus, greedy, begrenzte Bildtoken).
  Eine Grammatik, die die Ausgabe erzwingt, gibt es in transformers nicht ohne Zusatzpaket;
  darum wird **streng gelesen**: was nicht im Vokabular steht, fällt weg (kein Editierabstand,
  keine Korrektur), ein Feld in falscher Form gilt als unbeantwortet, ein unlesbares Ganzes
  ist ein Messwert ohne Felder. Es ist ein Messdurchgang wie die anderen: eigener Eintrag in
  `measure.passes` (Kennung enthält den Hash des Prompts), idempotent, Spalten `vlm_tags`,
  `vlm_role`, `vlm_minors`. Er gehört zu keiner Arbeitsweise und ist aus
  (`measure.vlm_tags = false`); die Installationskarte bietet ihn als Zusatz mit Größe und
  Lizenz an, die Installation schaltet ihn ein, ein Schalter in der Karte wieder aus.
  Liegt eine Antwort vor, gehen seine Tags und seine Rolle vor (ein unbeantwortetes Feld lässt
  den Zero-Shot gelten), Minderjährige verknüpft ein ODER mit dem Zero-Shot und der
  Gesichtsmessung. Eine neue Antwort macht die Bewertung des Bildes veraltet
  (`score.bases`). Gemessen am Wikimedia-Beispiel (5 Bilder, CPU, 8 Kerne): rund 18 s je Bild
  nach 3 s Laden; das Modell füllt die Tag-Liste gern mit `detail` und `candid` auf, trifft
  Kind, Ring und Kuss aber. Für 3000 Bilder sind das auf der CPU rund 15 Stunden: sinnvoll
  nur auf Metal oder CUDA oder für die Vorauswahl.

### Stufe 4 — Auswahl

Jede Messgröße wird **im Shooting** auf 0..1 gerankt (Perzentilrang), fehlt eine, legt
sich ihr Gewicht auf die übrigen. Wertung der **Hochzeit**:
`0,35 emotion + 0,25 moment + 0,15 composition + 0,25 messung`, mit
`messung = 0,30 aesthetic + 0,25 eye_sharpness + 0,20 face_iqa + 0,15 subject_sharpness + 0,10 quality`.

**Highlights der Hochzeit**, ohne Sprachmodell:

1. **Szenen** nach Facet (`api/routers/scenes.py`): eine Lücke von mehr als
   `scenes.gap_minutes` (mindestens, bei `adaptive` das 6fache des Medians der
   Abstände) beginnt eine neue Szene; zu große Szenen werden an der größten Lücke
   geteilt (`scenes.max_scene_size`).
2. **Quote je Phase** im Verhältnis ihres Anteils an den Kandidaten, mindestens 1.
3. Jede Phase **beginnt mit einem Establisher**, wenn es einen gibt; die Rollenquote
   (`select.role_floor`) bleibt.
4. Innerhalb der Quote wählt **MMR** über die Vektoren (λ 0,7), **höchstens ein Bild
   je Szene**, außer die Quote erzwingt mehr.
5. Die Folge ist die **Aufnahmezeit** mit der Regel `SEQUENCE` (Establisher zuerst,
   Klammer zuletzt innerhalb einer Verortung).
6. **Entscheidungen von Hand** stehen fest und zählen zur Quote.

Die **Vollauswahl** behält die Phasenquote und die Rollenquote, mit der neuen Wertung.
Ein Bild mit „Motiv unscharf“ (Fokus daneben, siehe unten) kommt nie von selbst in Highlights
oder Vollauswahl, auch nicht als Einzelbild. Portrait und Landschaft nehmen für Highlights MMR über ihre Wertung. Beim Portrait ist
ein Bild mit geschlossenen Augen beim Hauptgesicht nie ein Highlight.

### Motiv unscharf (Fokus daneben)

Der Fall aus der Praxis: ein Paar, das nicht scharf ist, vor scharfem Kiesweg und Feld. Die
Ampel der Technik misst global und lässt das Bild durch; `eye_sharpness` und
`subject_sharpness` waren nur Perzentil-Eingaben der Wertung; ein Einzelbild kennt keine
Vorauswahl. Jetzt gibt es ein abgeleitetes Urteil `measure.focus_miss` (1/0, NULL = nicht
beurteilbar) mit der Kennzahl `focus_signal`, gerechnet in `wertung.apply_focus` bei jeder
Wertung (`wertung.refresh`), nie gemessen. Es gilt für Hochzeit und Portrait; die Landschaft
bleibt bei der Ampel der Technik.

**Regel** (Schwellen unter `[focus]` in `config.py`): Das Bild hat ein Gesicht mit
`face_ratio` ≥ 0,002, das Shooting hat mindestens 10 Bilder mit Wert, und

- `subject_sharpness` liegt unter **15 %** des Medians des Shootings, **oder**
- `eye_sharpness` liegt unter **5 %** des Medians des Shootings.

Das Oder fängt den Fall, dass BiRefNet bei einem unscharfen Paar das scharfe Umfeld als Motiv
nimmt: die Maske sieht dann Schärfe, die Augen nicht. `focus_signal` ist der Anteil der
Motivschärfe am Median (ohne Maske der Anteil der Augenschärfe); die Oberfläche zeigt ihn an.

**Folgen.** Vorauswahl: ein Bild mit unscharfem Motiv steht in der Serie hinter allen scharfen
(vor den geschlossenen Augen). Vertreter einer Serie wird es nur, wenn kein anderes da ist.
Auswahl: nie in Highlights oder Vollauswahl, auch als Einzelbild ohne Serie nicht; eine
Entscheidung von Hand geht vor und zählt gegen N. Bewertet wird es trotzdem (sichtbar, suchbar):
in der Legende steht es unter „bewertet, nicht gewählt“. Oberfläche: Filter „Motiv unscharf“
neben „unscharf“, Zeile im Seitenpanel, Abzeichen auf der Kachel. MCP: Filter `focus_miss` in
`list_images`, `focus_miss` und `focus_signal` in `get_image`.

**Bestehende Shootings** brauchen keine neue Messung: die Regel liest nur Spalten, die es
schon gibt. „Auswählen“ (oder „Neu bewerten“, Vorauswahl, Serien: alles ruft
`wertung.refresh`) setzt das Urteil, und ein erneuter Lauf der Auswahl wirft das Bild aus
der alten Auswahl. Serien, deren Vorauswahl schon gelaufen ist, behalten ihre Rangfolge, bis
die Vorauswahl neu läuft; die Auswahl nimmt das Bild so oder so nicht.

**Kalibrierung.** 63 scharfe Hochzeitsbilder (Wikimedia Commons, 1280 px lange Kante), davon
24 mit einem Gesicht von mindestens 0,2 % der Bildfläche. Echte Modelle (InsightFace,
TOPIQ-Face, BiRefNet 1024 px, CPU). Varianten je Bild, alle als JPEG (Qualität 95); die
Sigmas sind auf ein 1600-px-Arbeitsbild umgerechnet (bei 1280 px mal 0,8):

- Motiv unscharf: Gauß mit σ 1, 1,5, 2, 3, 5 px nur im BiRefNet-Motiv (Maske dilatiert, Kante
  mit σ 6 weich), Hintergrund scharf;
- global unscharf: σ 2 und 4 (Aufgabe der Technik, zum Vergleich);
- Bokeh: Hintergrund σ 3 und 6 unscharf, Motiv scharf (darf nicht auslösen).

Unterscheidet ein einzelner Wert? AUC „scharfes Original höher als Motiv unscharf (σ 2 bis 5)“
und die Trefferquote bei einer Schwelle, die 5 % der scharfen Originale überschreitet
(25 Bilder, Gesichtsbreite ≥ 3 % der Kante):

| Kennzahl | AUC | Treffer σ2 / σ3 / σ5 | Fehlalarm Bokeh |
|---|---|---|---|
| `face_iqa` absolut | 0,84 | 16 / 36 / 60 % | 8 – 12 % |
| `eye_sharpness` absolut | 0,98 | 96 / 95 / 90 % | 15 % |
| `subject_sharpness` absolut | 0,99 | 100 / 96 / 100 % | 8 % |
| Motiv ÷ Umfeld außerhalb der Maske (neue Spalte) | 0,96 | 80 / 84 / 92 % | 0 % |
| Gesicht ÷ Umfeld außerhalb eines Personenkastens (faces-Durchgang) | 0,79 | 32 / 42 / 50 % | 4 % |
| `subject_sharpness` ÷ Median des Shootings | 0,99 | 100 / 96 / 100 % | 8 % |

`face_iqa` taugt nicht: das Modell bewertet Gesichtsqualität allgemein (Licht, Pose), nicht die
Schärfe. Die Verhältnisse im Bild (Motiv gegen Umfeld) sind in der Idee am sauberesten und
lassen Bokeh und globale Unschärfe richtig liegen, brauchen aber eine neue Spalte aus dem
BiRefNet-Durchgang: für bestehende Shootings hieße das, BiRefNet neu zu rechnen (rund 15 s je Bild
auf der CPU). Die Schärfe im Motiv im Verhältnis zum Shooting trennt gleich gut, aus Spalten, die
da sind. Eine absolute Schwelle (hier um 300) trennt die Beispielbilder, trägt aber nicht
von einem Shooting zum nächsten: Laplacian-Varianz hängt an ISO, Auflösung und Objektiv.

Ergebnis der gewählten Regel, **Urteil „unscharf“ in Prozent der 24 Bilder** (Gesicht muss in der
Variante noch erkannt werden: genau wie in der App):

| Variante | Urteil unscharf | davon Gesicht erkannt |
|---|---|---|
| scharfes Original | **0 %** (0 von 24) | 24 / 24 |
| Bokeh, Hintergrund σ 3 | 4 % (1 von 24) | 23 / 24 |
| Bokeh, Hintergrund σ 6 | 4 % (1 von 24) | 23 / 24 |
| Motiv σ 1 | 62 % | 24 / 24 |
| Motiv σ 1,5 | 100 % | 24 / 24 |
| Motiv σ 2 | 100 % | 24 / 24 |
| Motiv σ 3 | 96 % (23 von 24) | 23 / 24 |
| Motiv σ 5 | 88 % (21 von 24) | 21 / 24 |
| global σ 2 / σ 4 | 96 % / 92 % | 23 / 22 von 24 |

Die Fehlalarme: 0 von 24 scharfen Originalen. Mit nur 24 Bildern liegt die obere Grenze des
95-%-Intervalls bei rund 12 %; die Schwellen sind an denselben Bildern gewählt (kein
Prüfsatz). Der kleinste scharfe Originalwert liegt bei 0,22 des Medians (Schwelle 0,15), der
kleinste Augenwert bei 0,05 (Schwelle 0,05), also knapp. Der eine Bokeh-Fehlalarm ist ein
Herstellungsfehler der Variante: die Maske lässt dort das Gesicht aus, der Hintergrundweichzeichner
verwischt die Augen (Augenwert 0,41 im Original, 0,005 in der Variante); die Augen sind
tatsächlich unscharf. Fehlt das Gesicht in der Variante (starke
Unschärfe, SCRFD erkennt unter 0,7 nichts mehr), gibt es kein Urteil: 1 von 24 bei σ 3,
3 von 24 bei σ 5.

**Grenzen.**

- *Rauschen.* Bei Rauschen mit σ ≥ 4 Graustufen (hohe ISO, wenig verkleinert) hebt der
  Rauschboden die Laplacian-Varianz des unscharfen Motivs über die Schwelle: dort findet die
  Regel nichts (0 % bei σ 4 und 8; bei σ 2 noch 88 bis 100 %). Kein Fehlalarm, nur ein verpasster Treffer.
  Ein Maß ohne Rauschen (entrauschtes Grau) wäre eine neue Spalte.
- *Verkleinern.* Bei halber Kantenlänge sinkt die Trefferquote leichter Unschärfe (σ 1,5:
  54 %), starke bleibt über 79 %.
- *Mild.* σ 1 (knapp sichtbar) wird zu 62 % gefunden; das ist gewollt, die Schwelle bleibt
  dort, wo scharfe Bilder nie ausschlagen.
- *Synthetisch.* Eine Gaußunschärfe auf einer Maske ist kein echter Fokusfehler (Schärfeebene,
  Verlauf entlang der Tiefe, Bewegungsunschärfe). Die Schwellen müssen an einem echten
  Shooting nachgeprüft werden.
- *Das Shooting als Maßstab.* Ein Shooting, dessen Mehrheit unscharf ist (Nachtfeier mit
  hoher ISO), verschiebt den Median; unter 10 Bildern mit Wert gibt es kein Urteil.

## 6. Drei Arbeitsweisen

`shoot.genre`, pro Shooting in `<shoot>/fotocull.toml`, Vorgabe `hochzeit`; die
Oberfläche fragt beim ersten Öffnen.

- **Hochzeit**: Durchgänge Gesichter, Gesichtsqualität, Motiv, Ästhetik, Qualität,
  Vektor. Augen zu beim größten Gesicht oder bei mehr als einem Drittel einer Gruppe
  setzt `verdict = 'eyes'`. Stufe 3 und 4 wie oben.
- **Portrait**: Gesichter, Gesichtsqualität, Ästhetik, Qualität, Bildaufbau, Vektor;
  Wertung `0,35 aesthetic + 0,18 eye_sharpness + 0,16 face_iqa + 0,14 composition +
  0,09 quality + 0,04 contrast + 0,04 exposure_ok`; harte Regel für geschlossene Augen.
- **Landschaft**: Motiv, Ästhetik, Qualität, Bildaufbau, Vektor; Wertung
  `0,55 aesthetic + 0,14 dynamic_range + 0,12 composition + 0,10 quality +
  0,06 subject_sharpness + 0,03 contrast`; kein `noface`; Belichtungsreihen über die
  Vektor-Regel.

Alle Gewichte stehen in `config.DEFAULTS["genre"]` und sind pro Shooting
überschreibbar.

## 7. Suche und Ähnliche

`GET /api/search?q=` rechnet den Text mit SigLIP 2 und sortiert nach Kosinus;
`GET /api/images/{id}/similar` nimmt die nächsten Bilder im ganzen Shooting. Das
Textmodell bleibt nach dem ersten Aufruf geladen. Dieselben Funktionen bedient der
MCP-Server (`fotocull mcp`, siehe README), ohne je etwas zu laden oder zu installieren.

## 8. Installation

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[desktop,lokal]'
fotocull models --download
fotocull ui "<shoot>" --desktop
```

Das Extra `lokal` zieht torch, torchvision, transformers, pyiqa, onnxruntime,
opencv-python-headless, timm, einops, kornia. Das Paket `insightface` ist **nicht** mehr dabei. Das DMG bleibt schlank und ohne torch
(PyInstaller schließt es mit Absicht aus). Die Modelle kommen aus der App selbst:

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
   `runtime/bin/uv` entpacken (Windows: ein `.zip` mit `uv.exe`). Unterstützt: macOS
   arm64, Linux x86_64 und aarch64, Windows x64; für jede steht die
   Prüfsumme im Code. Andere Plattformen
   bekommen eine Fehlermeldung, kein ungeprüftes Binary.
2. `uv venv runtime/venv --python 3.12`: uv holt sich bei Bedarf selbst ein
   Python.
3. `uv pip install -r requirements-lokal.txt` aus dem Paket: festgelegte
   Versionen für pillow, numpy und das Extra `lokal`. OpenCV in der
   `headless`-Fassung (die Abhängigkeit von pyiqa und insightface auf
   `opencv-python` wird überschrieben). Plattformen: auf Windows und Linux wählt uv
   die torch-Fassung (`--torch-backend auto`, aufgelöst mit `uv pip compile
   --no-deps`); angenommen wird nur `cpu` oder `cu<NNN>`, alles andere ist `cpu`. Das
   Ergebnis geht als `--torch-backend` an jeden Installationsaufruf und steht in
   `ready.json` (`torch_backend`, `torch`). Auf macOS gibt es das PyPI-Rad. Intel-Macs
   werden nicht unterstützt (PyTorch gibt es dort nur bis 2.2); die Installation
   lehnt vorab ab (`runtime.install_block()`). Windows: `venv\Scripts\python.exe`, Prozessbaum per
   `taskkill /T /F`, Unterprozesse in UTF-8.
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

## 9. Prüfung

Die Tests laufen ohne torch und ohne Gewichte: jeder Durchgang bekommt eine
Attrappe mit festen Werten, der Zero-Shot bekommt feste Textvektoren. Geprüft wird,
was still falsch sein kann:

- ein Durchgang ohne Paket fällt aus, ohne die anderen mitzunehmen; zweiter Lauf misst
  nur, was fehlt; `faces = 0` gilt als gemessen
- Perzentilrang unabhängig von der Skala; fehlendes Maß legt sein Gewicht um
- Embedding-Regel nur innerhalb von `scene_seconds`; Burst-Regel behält nur sich
  unterscheidende Bilder
- Arbeitsbilder: Converter in Stapeln und kollisionsfrei benannt, idempotent, abbrechbar;
  ohne Converter der eingebettete Preview mit Anmerkung; ein später installierter Converter
  wertet auf und verwirft die Messung; nichts im Shooting-Ordner; Entscheidungen am Raw bleiben
- Zero-Shot: Kalibrierung mit Sigmoid, Cache nach Prompt-Hash, „kein Gesicht ist 0“,
  Minderjährige im Zweifel wahr
- Highlights: eines je Szene, Quote je Phase, Establisher zuerst, Folge nach Zeit
- Augen zu verhindert ein Portrait-Highlight, aber keine menschliche Entscheidung;
  eine menschliche Entscheidung überlebt einen Lauf von 1b bis 4
- SCRFD-Dekodierung und Altersmodell gleichen dem Paket `insightface`

Dazu ein Rauchtest gegen die echten Modelle, nur wenn `FOTOCULL_REAL_MODELS=1`
gesetzt ist.
