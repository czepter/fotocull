# fotocull — UI-Flow

Stand: 2026-08-30

Ergänzt [fotocull — Design](2026-08-30-fotocull-design.md), Stufe 5. Dort
steht, was die UI können muss; hier steht, in welcher Reihenfolge der
Mensch dem begegnet — vom Öffnen des Browsers bis zu den geschriebenen
Sidecars.

## 1. Ausgangslage

Die UI wird einmal pro Hochzeit benutzt, an einem Stück, meist am Tag
danach unter Zeitdruck. Sie ist kein Werkzeug, das man täglich bedient und
dessen Eigenheiten man auswendig lernt. Daraus folgen zwei Regeln, die
jeden Entwurf im Folgenden entscheiden:

1. **Der nächste Schritt ist immer sichtbar.** Es gibt zu jedem Zeitpunkt
   genau eine Sache, die zu tun ist, und die steht auf dem Bildschirm.
   Kein Menü, in dem man die richtige Stufe suchen muss.
2. **Das Durchsehen läuft ohne Maus.** 1000 Kacheln bei drei Sekunden pro
   Bild sind 50 Minuten. Jeder Griff zur Maus verlängert das spürbar.
   Maus ist erlaubt, Tastatur ist der Normalfall.

## 2. Nicht-Ziele der UI

- **Kein Mehrbenutzerbetrieb.** Ein Server, ein Browsertab, ein Mensch.
  Zwei offene Tabs auf demselben Shooting sind kein unterstützter Fall.
- **Keine Bearbeitung.** Siehe Design, Abschnitt 2. Die UI zeigt Previews,
  sie verändert keine Pixel.
- **Kein Ersatz für die CLI.** Alles, was die UI anstößt, ist derselbe
  Code, den `fotocull scan|score|select|export` aufruft. Die UI ist eine
  Oberfläche darauf, keine zweite Implementierung.
- **Keine Offline-Fähigkeit, kein Service Worker.** Der Server läuft auf
  demselben Rechner.
- **Kein Browser-Tab als Zuhause.** fotocull ist eine Desktop-Anwendung
  (Abschnitt 4). Die Seite ist trotzdem eine gewöhnliche Web-Oberfläche
  und läuft im Browser weiter, wenn man den Server einzeln startet — nur
  ohne nativen Ordnerdialog.

## 3. Der Flow im Überblick

```
  fotocull.app starten
        │
   ┌────▼──────────────┐
   │ 1 Shooting öffnen │  zuletzt benutzt · nativer Ordnerdialog
   └────┬──────────────┘
        │  Shoot gewählt
   ┌────▼─────────┐
   │ 2 Übersicht  │◄──────────────┐  Was ist gelaufen, was fehlt, was kostet es
   └────┬─────────┘               │
        │  Stufe starten          │
   ┌────▼─────────┐               │
   │ 3 Lauf       │───────────────┘  Fortschritt, Abbruch, Fehlerliste
   └────┬─────────┘
        │  scan+score+select fertig
   ┌────▼─────────┐     ┌──────────────┐
   │ 4 Durchsicht │◄───►│ 5 Highlights │  Raster/Großansicht ◄─► geordnete Folge
   └────┬─────────┘     └──────┬───────┘
        │                      │
   ┌────▼──────────────────────▼───┐
   │ 6 Export                      │  Vorschau (dry-run) → schreiben → Bericht
   └───────────────────────────────┘
```

Der Rücksprung von 4/5 nach 2 ist der Normalfall, nicht der Ausnahmefall:
wer beim Durchsehen merkt, dass die Vollauswahl zu klein ist, ändert die
Zielgröße und lässt `select` erneut laufen — die menschlichen
Entscheidungen bleiben dabei stehen (Design, Abschnitt 5).

## 4. Desktop-Anwendung statt Browser-Tab

fotocull wird als Anwendung gestartet, nicht als Server, den man im
Browser aufsucht: ein Fenster, ein Icon im Dock, kein Terminal.

**Was das löst — und was nicht.** Das Zurückschreiben der XMP-Sidecars
neben die ARWs war nie das Problem: das tut der Python-Prozess, der schon
heute die Datenbank unter `~/.fotocull/<shoot-id>/` anlegt, und kein
Browser-Sandbox steht dazwischen. Was der Browser tatsächlich nicht kann,
ist der Weg *hinein*: ein `<input webkitdirectory>` liefert Datei-Handles,
aber keinen absoluten Pfad — und genau den braucht die Pipeline, um
die `<shoot-id>` zu bilden und die Bilder zu lesen. Die Desktop-Hülle
liefert drei Dinge:

1. **Nativer Ordnerdialog** (`NSOpenPanel`) mit echtem Pfad, inklusive
   der Volumes-Navigation, die macOS ohnehin schon kann.
2. **TCC-Berechtigungen an der richtigen Stelle.** Der Zugriff auf ein
   Netzlaufwerk fragt macOS beim Prozess ab, der ihn braucht. Eine
   signierte Anwendung bekommt diese Zusage einmal; ein aus dem Terminal
   gestarteter Prozess erbt die des Terminals.
3. **Ein Start, ein Fenster.** Kein „Server läuft noch, Tab ist zu".
   Fenster zu heißt Prozess beendet — mit der Einschränkung aus
   Abschnitt 7 für laufende Batch-Aufträge.

**Umsetzung: `pywebview`.** Ein natives Fenster mit WKWebView darin, das
den bereits vorhandenen `uvicorn`-Server auf `127.0.0.1` anzeigt, plus
`webview.create_file_dialog(FOLDER_DIALOG)` für die Ordnerwahl. Eine
Abhängigkeit, kein zweiter Techniksatz, dieselbe Oberfläche wie im
Browser. Electron wäre ein Node-Toolchain und ~100 MB für dasselbe
Fenster; ein natives Swift-Frontend wäre eine zweite Implementierung der
Durchsicht.

`fotocull ui <shoot>` bleibt daneben bestehen und startet nur den Server,
für Fehlersuche und für den Fall, dass jemand die Oberfläche in seinem
eigenen Browser will.

Verpackung: `py2app`, signiert und notarisiert. Unsigniert lässt macOS
den Ordnerdialog zwar zu, aber der erste Start ist eine
Gatekeeper-Warnung — bei einem Werkzeug, das auf Kundendateien schreibt,
der falsche erste Eindruck.

## 5. Bildschirm 1 — Shooting öffnen

Der Startbildschirm der Anwendung. Zwei Wege, sonst nichts:

- **Zuletzt benutzt**, als Liste mit Name, Pfad, Anzahl Bilder, Stand der
  Stufen und Datum des letzten Zugriffs. Beim zweiten und jedem weiteren
  Öffnen desselben Shootings ist das der einzige Klick, der nötig ist.
  Gespeichert in `~/Library/Application Support/fotocull/recent.json`,
  maximal 20 Einträge. Ein Eintrag, dessen Pfad nicht mehr existiert (NAS
  nicht gemountet), wird ausgegraut und mit dem Grund angezeigt, nicht
  entfernt.
- **Ordner wählen…** öffnet den nativen Dialog. Kommt ein Pfad zurück,
  wird er geprüft (unten) und bei Erfolg sofort geöffnet — keine
  Zwischenseite, keine zweite Bestätigung.

Ein in das Fenster gezogener Ordner ist derselbe Weg. Beides landet auf
`POST /api/shoot/open`.

**Prüfung beim Öffnen.** Der gewählte Ordner wird sofort geprüft; das
Ergebnis entscheidet, ob geöffnet wird oder eine Meldung erscheint:

| Befund | Anzeige | Öffnet |
|---|---|---|
| `~/.fotocull/<shoot-id>/index.sqlite` vorhanden | „2923 Bilder indiziert, bewertet, Auswahl steht" | ja |
| ARWs, aber keine Datenbank | „2923 ARW gefunden, noch nichts gelaufen" | ja |
| ARWs nur in Unterordnern | zusätzlich die erkannten Phasen: `01 Trauung`, `02 Mittag`, … | ja |
| keine ARW | „Keine ARW in diesem Ordner oder darunter" | nein, Dialog bleibt offen |
| nicht lesbar | Fehlermeldung des Betriebssystems im Klartext | nein |

Der Zähler kommt aus einem flachen `find`-Lauf, nicht aus Stufe 0 — er
kostet Sekundenbruchteile und beantwortet die einzige Frage, die hier
offen ist: *habe ich den richtigen Ordner erwischt?* Ordner nach den
Regeln aus Design/Stufe 0 (`Neuer Ordner…`, leer) werden bereits hier
nicht mitgezählt, damit die Zahl dieselbe ist wie später im Index.

Ein eigener Ordnerbrowser in der Oberfläche entfällt ersatzlos. Er wäre
eine schlechtere Nachbildung des Finder-Dialogs gewesen und hätte den
lokalen Server um zwei Endpunkte erweitert, die beliebige Pfade lesen.

## 6. Bildschirm 2 — Übersicht

Der Zustandsbildschirm des Shootings und die Schaltzentrale für alles,
was Rechenzeit oder Geld kostet. Erreichbar aus jedem Bildschirm.

Oben Name des Shootings, Pfad, Gesamtzahl Bilder, Phasen mit ihren
Anteilen.

Darunter die Stufen als Liste, jede mit Zustand und genau einer Aktion:

| Stufe | Zustand fertig | Zustand offen | Aktion |
|---|---|---|---|
| Index + Technik + Serien | „2923 indiziert · 1080 Repräsentanten · vor 2 h" | „noch nicht gelaufen" | **Scannen** |
| Bewertung | „1080 bewertet · 0,52 $ · Haiku 4.5" | „1080 wartend, geschätzt 0,55 $" | **Bewerten** |
| Auswahl | „30 Highlights · 550 Vollauswahl" | Zielgrößen als zwei Zahlenfelder | **Auswählen** |
| Durchsicht | „412 von 1080 gesichtet · 87 von Hand" | — | **Durchsehen** |
| Export | „zuletzt am … · 580 Sidecars" | — | **Exportieren** |

Eine Stufe, deren Voraussetzung fehlt, ist sichtbar, aber nicht
anklickbar, mit dem Grund daneben („Bewerten braucht einen Scan"). Nicht
ausgeblendet: der Mensch soll den ganzen Weg sehen, auch wenn er noch am
Anfang steht.

**Vor den bezahlten Stufen steht immer eine Bestätigung.** Bewerten und
Auswählen öffnen einen Dialog mit der Zahl der Aufrufe, dem Modell, der
geschätzten Summe und dem Hinweis, dass Bilder das eigene Netz verlassen
(Design, Abschnitt 10). Erst dann wird gestartet. Das ist die einzige
Stelle mit einer Rückfrage — überall sonst gilt: sofort ausführen,
korrigierbar lassen.

**Der `--offline`-Schalter aus der CLI ist hier ein Schalter im Kopf der
Seite.** Ist er an, sind Bewerten und Auswählen deaktiviert und tragen
den Vermerk „offline". So sieht man den Zustand, statt ihn zu erraten.

**Wiederaufnahme statt Neustart.** Läuft bereits ein Auftrag, wenn die
Übersicht geöffnet wird, zeigt die Stufe direkt den Fortschritt. Das
schließt den häufigen Fall ein, dass ein Batch aus Stufe 3 seit Stunden
läuft und der Browser zwischendurch zu war.

## 7. Bildschirm 3 — Lauf

Kein eigener Bildschirm im Sinne einer eigenen Seite: die laufende Stufe
ersetzt ihre Zeile in der Übersicht durch einen Fortschrittsbereich. Wer
eine zweite Stufe starten will, sieht nebenbei, dass die erste noch läuft.

Gezeigt wird:

- Balken mit `erledigt / gesamt` und geschätzter Restzeit, sobald
  20 Dateien durch sind — vorher ist die Schätzung Rauschen und wird
  weggelassen.
- Der aktuelle Dateiname. Bei 8 Threads der zuletzt fertige, nicht acht
  gleichzeitig; das ist ein Lebenszeichen, keine Buchführung.
- **Fehler laufen mit, sie brechen nicht ab.** Eine Datei ohne
  Preview-Tag erscheint als Zeile in einer aufklappbaren Fehlerliste und
  der Lauf geht weiter (Design, Abschnitt 11). Am Ende steht dort
  „2921 fertig, 2 mit Anmerkung".
- **Abbrechen** ist immer möglich und verliert nichts: jede Stufe
  schreibt fortlaufend in die Datenbank, ein erneuter Start macht weiter.

**Stufe 3 ist der Sonderfall.** Die Batch-API sagt nur 24 h zu. Der
Fortschritt ist deshalb kein Balken, sondern ein Zustand: *eingereicht ·
in Arbeit (412 von 1080) · wird eingelesen · fertig*, mit dem Zeitpunkt
der Einreichung. Der Browser darf dabei geschlossen werden; der Server
fragt weiter ab. Wer nicht warten will, findet hier den Umschalter auf
`--no-batch` mit dem verdoppelten Preis daneben.

Technisch: `GET /api/jobs/{id}/events` als Server-Sent-Events-Strom.
Polling wäre die Alternative und bei einem Ein-Nutzer-Server auch
vertretbar; SSE ist hier weniger Code, weil der Server den Fortschritt
ohnehin schon als Ereignisstrom hat und kein Zustandsdiff bilden muss.

## 8. Bildschirm 4 — Durchsicht

Der Bildschirm, an dem die Zeit hängt. Zwei Ansichten auf denselben
Datenbestand, umschaltbar mit derselben Taste, in der die Auswahl
erhalten bleibt.

### 8.1 Raster

Kacheln, nach Phase gruppiert, innerhalb der Phase nach `captured_at` —
nicht nach Dateiname, aus dem in Design/Stufe 2 genannten Grund.

Eine Kachel zeigt Preview, Tier-Rand (Highlight rot, Vollauswahl gelb,
Aus grau), bei Serien ein Abzeichen „+7", bei einer menschlichen
Entscheidung einen Punkt. Alles davon stammt aus `GET /api/images`, ohne
Nachladen pro Kachel.

Kopfzeile, immer sichtbar:

- **Zähler gegen die Zielgröße:** „Highlights 27 / 30 · Vollauswahl
  486 / 550". Der Zähler ist der Grund, warum jemand weiterklickt.
- **Filter** auf Phase, Tier, Tag, `verdict`, dazu „nur ungesichtete"
  und „nur vom Modell entschieden". Filter verändern die Liste, nicht die
  Entscheidungen.
- **Sortierung**: Zeit (Standard) oder Punktzahl.

Der Fortschritt beim Durchsehen wird als „gesichtet" pro Bild geführt —
gesetzt, sobald ein Bild in der Großansicht war oder eine Entscheidung
bekam. Ohne diese Markierung gibt es keinen Weg zurück in eine
unterbrochene Durchsicht außer Erinnerung.

### 8.2 Großansicht

Ein Bild, formatfüllend, daneben schmal die Begründung. Aufgerufen mit
Eingabe oder Doppelklick, verlassen mit Escape — an derselben Kachel.

Rechts stehen `reason` als ganzer Satz, die drei Bewertungswerte, die
technischen Messwerte mit ihrem `verdict`, die Tags, Phase und Uhrzeit.
`reason` steht oben und in normaler Lesegröße: er ist der Grund, warum
das Bild vorgeschlagen wurde, und laut Design der Unterschied zwischen
Prüfen und Blindklicken.

Serien werden hier aufgeklappt: eine Streifenleiste der
Cluster-Geschwister unter dem Bild, mit dem Repräsentanten markiert. Ein
Klick tauscht — der bisherige Repräsentant behält seine Entscheidung
nicht automatisch, er wird `out`, das neue Bild bekommt dessen Tier.
Genau der Fall aus Design/Stufe 2, in dem der technisch beste nicht der
ist, bei dem alle gucken.

### 8.3 Tastatur

| Taste | Wirkung |
|---|---|
| `g` | Raster |
| `e` | Einzel — Großansicht des markierten Bildes |
| `v` | Vergleich — die markierten Bilder nebeneinander |
| ← → | vorheriges / nächstes Bild |
| ↑ ↓ | im Raster zeilenweise |
| `p` | akzeptiert — Vollauswahl |
| `⇧P` | Highlight |
| `x` | abgelehnt — Aus |
| `h` | Markierung löschen, zurück auf die Entscheidung des Modells |
| `c` | Serie auf/zu |
| `f` | Filterleiste fokussieren |
| `u` | letzte Entscheidung rückgängig |
| `?` | Tastenübersicht |

`p`, `⇧P` und `x` setzen `source='human'` und springen weiter zum nächsten
Bild. Das Weiterspringen ist der Unterschied zwischen 50 Minuten und 80:
die Hand bleibt auf `p` und `x` liegen, die beiden Tasten, die in 90 % der
Fälle fallen.

`p`/`x`/`h` folgen der Belegung, die Lightroom und Photo Mechanic für
Aufnehmen, Ablehnen und Zurücknehmen benutzen — wer aus einem der beiden
kommt, muss nichts umlernen. Highlight ist die dritte Stufe, die es dort
nicht gibt, und liegt deshalb auf `⇧P`: dieselbe Bedeutung, eine Ebene
darüber.

**Der Vergleich (`v`) ist die Antwort auf zwei Fälle aus dem Design**: die
Serie, in der der technisch beste nicht der ist, bei dem alle gucken
(Stufe 2), und derselbe Moment aus zwei Bodies (Abschnitt 13, Punkt 1).
Gezeigt werden zwei oder vier Bilder nebeneinander mit gekoppeltem Zoom,
Punktzahl und Uhrzeit unter jedem; die Tasten wirken auf das markierte
Bild. Aufgerufen wird er aus dem Raster über eine Mehrfachauswahl oder aus
der Großansicht heraus über die Serie.

**Jede Entscheidung ist sofort geschrieben** (`PUT
/api/images/{id}/decision`) und wird ohne Warten auf die Antwort in der
Oberfläche angezeigt. Schlägt der Aufruf fehl, springt die Kachel zurück
und die Meldung steht in der Kopfzeile. Ein Speichern-Knopf existiert
nicht; es gibt keinen Zustand, den zu verlieren wäre.

`u` nimmt die letzte Entscheidung zurück, mehrfach, bis zum Beginn der
Sitzung. Nach 300 schnellen Tastendrücken ist ein Fehlgriff sicher, und
ohne Rücknahme muss man ihn suchen.

## 9. Bildschirm 5 — Highlights

Eigene Ansicht, weil hier die Reihenfolge zählt und Sortieren nach
Punktzahl das Ergebnis wäre, das man gerade nicht will.

- Die Highlights in ihrer `rank`-Folge als große Kacheln, per Ziehen
  umsortierbar. Ein Ablegen schreibt die ganze Folge neu
  (`PUT /api/highlights/order`).
- Über jeder Kachel Uhrzeit und Phase, sodass der Erzählbogen als Bogen
  lesbar ist und ein Sprung von der Trauung zum Sektempfang und zurück
  auffällt.
- Am Rand ein Phasenband: welche Phase mit wie vielen Bildern vertreten
  ist. Eine Phase ohne Highlight wird benannt, nicht nur durch eine Lücke
  angedeutet.
- Die Begründung aus Stufe 4 steht unter jeder Kachel — hier die Zeile,
  warum das Bild in der *Folge* steht, nicht die aus Stufe 3.
- Ein Seitenbereich mit den nächsten Kandidaten nach Punktzahl, aus denen
  per Ziehen ersetzt werden kann, ohne die Ansicht zu verlassen.

Ein entferntes Highlight fällt auf `full` zurück, nicht auf `out`. Wer
ein Bild aus der Folge nimmt, will es meistens trotzdem in der Galerie.

## 10. Bildschirm 6 — Export

Zwei Schritte, immer in dieser Reihenfolge, weil Schritt 2 außerhalb des
eigenen Verzeichnisses schreibt.

**Schritt 1 — Vorschau.** Aufruf mit `dry_run: true`. Gezeigt wird, was
passieren wird, nach Fällen getrennt:

| Fall | Beispielanzeige |
|---|---|
| neue Sidecar | „550 neu" |
| bestehende Sidecar, wird ergänzt | „30 bestehende werden ergänzt (Rating, Label, Stichwörter)" |
| bestehende Sidecar, nicht lesbar | „2 werden übersprungen" + Dateinamen |
| kein Schreiben | „418 als `out`, keine Datei" |

Der zweite Fall ist der wichtige. Design, Abschnitt 6: die
Entwicklungseinstellungen eines Kunden zu zerstören ist der einzige
wirklich teure Fehler dieses Werkzeugs. Er wird deshalb benannt, bevor
geschrieben wird, mit der Zahl der betroffenen Dateien und der Zusicherung
im Klartext, dass nur drei Felder angefasst werden.

**Schritt 2 — Schreiben.** Fortschritt wie in Bildschirm 3, danach ein
Bericht: geschriebene Dateien, ergänzte Dateien, übersprungene mit Grund.

Daneben, gleichrangig, **die Lightroom-Liste** (`--list`): die
Dateinamen ohne Endung, komma-getrennt, in einem Feld mit
Kopieren-Knopf. Darunter, als Text auf der Seite und nicht als Fußnote,
die Bedienung in Lightroom: **Text → Dateiname → „Enthält eines"**, weil
„Enthält" mit UND verknüpft und nichts findet.

Der Bericht bleibt stehen und ist auf Bildschirm 2 als „zuletzt
exportiert" wieder erreichbar. Ein Export ist der Punkt, an dem jemand
die Sitzung beendet; er soll am nächsten Tag nachlesbar sein, was
geschrieben wurde.

## 11. Was die HTTP-API dafür zusätzlich braucht

Design, Abschnitt 7, deckt die Durchsicht vollständig ab. Für das Öffnen,
die Stufensteuerung und den Fortschritt fehlen fünf Endpunkte:

| Methode | Pfad | Zweck |
|---|---|---|
| `GET` | `/api/recent` | zuletzt benutzte Shootings mit Stand und Erreichbarkeit |
| `POST` | `/api/shoot/open` | `{path}` aus dem nativen Dialog → prüfen, aktivieren, in `recent` eintragen |
| `POST` | `/api/jobs` | `{stage, params}` → Stufe starten, gibt `job_id` |
| `GET` | `/api/jobs/{id}/events` | SSE: Fortschritt, Fehlerzeilen, Abschluss |
| `DELETE` | `/api/jobs/{id}` | Abbrechen |

Dazu zwei Erweiterungen an Bestehendem:

- `GET /api/shoot` liefert zusätzlich den laufenden Auftrag, falls einer
  läuft, damit ein neu geöffneter Tab sofort den Fortschritt zeigt.
- `GET /api/images` bekommt `seen` je Eintrag und `?seen=false` als
  Filter, für die unterbrochene Durchsicht.

`POST /api/shoot/open` ist der einzige Endpunkt, der einen beliebigen
Pfad entgegennimmt. Er stammt aus dem nativen Dialog, also aus einer
Auswahl, die der Mensch getroffen hat — der Server ist an `127.0.0.1`
gebunden und unauthentifiziert (Design, Abschnitt 7), und ein Endpunkt,
der Verzeichnisse *auflistet*, existiert nicht. Das war der Grund, den
eigenen Ordnerbrowser zu streichen, und nicht nur eine Vereinfachung der
Oberfläche.

## 12. Leere Zustände und Fehler

Ein leerer Bildschirm ohne Erklärung ist der Punkt, an dem jemand die
CLI aufmacht und die UI nicht wieder benutzt.

| Lage | Was steht da |
|---|---|
| Shooting geöffnet, nichts gelaufen | Übersicht mit **Scannen** als einziger Aktion, Dauerangabe „etwa 3 Minuten für 2923 Bilder" |
| gescannt, nicht bewertet | Raster zeigt alle Repräsentanten mit technischem Zustand, ohne Punktzahl. Nutzbar — das ist die rein lokale Vorauswahl aus Design, Abschnitt 10 |
| Filter ohne Treffer | „Kein Bild mit `verdict = soft` in `01 Trauung`" plus Knopf, den Filter zu leeren |
| Bild ohne Bewertung | Kachel mit Vermerk „nicht bewertet", nicht ausgeblendet (Design, Abschnitt 11) |
| Preview-Cache gelöscht | Kacheln mit Platzhalter, Kopfzeile „Previews fehlen — Scannen holt sie in einer Minute nach" |
| NAS im Lauf weg | Lauf endet, Fehlermeldung im Klartext, erledigte Arbeit steht, Aktion heißt **Fortsetzen** |
| Server nicht erreichbar | Balken über der ganzen Seite, Bedienung gesperrt, automatischer Wiederverbindungsversuch |

## 13. Umsetzung

Kein Framework-Gerüst. Die UI ist eine Seite, von `uvicorn` als statische
Datei ausgeliefert, plus die JSON-Endpunkte, angezeigt im
`pywebview`-Fenster aus Abschnitt 4.

Ein Bau-Schritt ist doch dazugekommen, und zwar für das Stylesheet:
UnoCSS erzeugt aus den Utility-Klassen im HTML die Datei
`fotocull/static/app.css`. Der Grund war handfest. Handgeschriebene
Klassen mit festen Höhen sind an der ersten umbrechenden Beschriftung
zerbrochen — ein Hinweis „nicht erreichbar" lief aus seinem 26 px hohen
Kästchen heraus. Utility-Klassen mit `min-height` und Innenabstand statt
fester Höhe machen diesen Fehler nicht.

Der Schritt läuft nur beim Ändern der Oberfläche, nie zur Laufzeit: das
erzeugte CSS ist eingecheckt, und die App braucht kein Node. Der Bau des
DMG bricht ab, wenn das CSS älter ist als das HTML. Was
sie tut — Kacheln zeichnen, Tastendrücke abfangen, `PUT` schicken — ist
in einfachem JavaScript weniger Code als die Konfiguration eines
Bau-Werkzeugs, und ein Bau-Schritt zwischen Änderung und Ansicht ist bei
einem Werkzeug für einen Nutzer nur Reibung.

Die Abhängigkeitsliste aus Design, Abschnitt 8, wächst dabei um genau
einen Eintrag — `pywebview` — und um `py2app` als Bau-Werkzeug, das nicht
mitausgeliefert wird.

Die einzige Stelle, die Aufmerksamkeit braucht, ist das Raster: 1000
Kacheln als DOM-Knoten mit Bildern bringt jeden Browser ins Stocken.
Gezeichnet wird deshalb nur der sichtbare Bereich plus ein Puffer, über
einen `IntersectionObserver`; Previews kommen als
`GET /api/preview/{id}?w=320` mit `loading="lazy"`.

## 14. Offene Punkte

1. ~~**„Gesichtet" muss in die Datenbank.**~~ Entschieden und gebaut:
   `image.seen_at`, gesetzt sobald ein Bild in der Großansicht war oder
   eine Entscheidung bekam. `GET /api/images?seen=false` filtert darauf.
2. **Repräsentantenwechsel im Cluster.** Ob der Wechsel `cluster.representative`
   umschreibt (und damit einen erneuten `select`-Lauf beeinflusst) oder
   nur die Entscheidungen tauscht, ist offen. Ersteres ist konsequenter,
   macht aber eine menschliche Handlung an einer Stelle wirksam, die
   sonst dem Modell gehört.
3. **Zwei-Kamera-Winkel in der Oberfläche.** Design, Abschnitt 13, Punkt 1
   lässt offen, ob Stufe 4 denselben Moment aus zwei Bodies zuverlässig
   trennt. Falls nicht, braucht die Highlight-Ansicht einen Hinweis
   „gleiche Sekunde, andere Kamera" an den betroffenen Kacheln. Erst nach
   dem ersten echten Lauf zu entscheiden.
4. **Zielgröße ändern nach begonnener Durchsicht.** Ein erneuter
   `select`-Lauf ändert die Modellentscheidungen unter einer laufenden
   Durchsicht. Ob die UI das kommentarlos übernimmt oder die Zahl der
   betroffenen Bilder vorher nennt, ist noch nicht entschieden; die
   zweite Variante ist wahrscheinlich richtig, kostet aber einen
   Vergleichslauf vor dem Schreiben.

5. ~~**Fenster zu, Batch läuft.**~~ Entschieden und gebaut: die zweite
   Variante. Eine Tabelle `run` hält Stufe, Backend, Modell, Batch-ID,
   Zustand, Token und Kosten; `fotocull collect <shoot> <run-id>` sammelt
   einen eingereichten Batch später ein. Das deckt auch den Absturz ab.
   Offen bleibt nur, ob die Oberfläche beim Start von selbst nachschaut
   oder es beim Knopf belässt.

6. **Der Abo-Weg hat keinen Batch.** Läuft die Bewertung über
   `--backend claude-cli` (Design, Stufe 3), dauert sie für 1000
   Repräsentanten rund 40 Minuten am Stück, und der Fortschritt ist ein
   echter Balken statt eines Batch-Zustands. Ob die Anwendung dabei offen
   bleiben muss oder der Lauf wie ein Batch überleben soll, ist noch nicht
   entschieden — bislang muss sie offen bleiben.
