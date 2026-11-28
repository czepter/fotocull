"""Wer bewertet - und womit bezahlt wird.

Vier Wege, dieselbe Schnittstelle:

``api-batch``   Anthropic Message Batches. Halber Preis, Ergebnis innerhalb von
                24 h (praktisch Minuten). Der Weg aus dem Design-Dokument.
``api``         Dieselben Aufrufe einzeln und sofort, zum doppelten Preis.
``fastvlm``     Apples FastVLM lokal ueber MLX. Kein Netz, keine Rechnung, keine
                Bilder verlassen den Rechner. Nur Stufe 3, und deutlich
                schwaecher als die Cloud-Modelle: die Werte streuen brauchbar,
                die Tags raten mit. Eine Vorsortierung, kein Ersatz.
``claude-cli``  Die installierte Claude-Umgebung ueber ``claude -p``. Nutzt die
                Anmeldung, die auf dem Rechner schon liegt - also das Abo statt
                eines API-Schluessels. Kein Rechnungsposten, dafuer gegen die
                Grenzen des Abos und deutlich langsamer.

Gemessen am 2026-08-30 mit Claude Code 2.1.251, Modell haiku: ein Bild pro
Aufruf 10,5 s, vier Bilder pro Aufruf 27 s (6,75 s je Bild). Der Aufruf traegt
rund 23k Cache-Token Grundlast, unabhaengig von der Zahl der Bilder - deshalb
bekommt ``claude-cli`` mehrere Bilder pro Aufruf.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

TAGS = [
    "kiss", "tears", "laughter", "hug", "dance", "ring", "cake", "speech",
    "group", "portrait", "couple", "detail", "venue", "guest", "child",
    "candid", "posed",
]

# Die Rolle sagt, wozu ein Bild in der Reportage da ist. Sie wird gebraucht,
# weil die drei Achsen sie systematisch bestrafen: ein Establisher hat kein
# Gesicht (emotion 0), ein Detail keine Handlung (moment 2) - zusammen 70
# Prozent der Rechnung in Stufe 4. Ohne eigene Achse bleibt von der Reportage
# eine Bestenliste der Gesichter uebrig.
ROLES = ["establisher", "anchor", "detail", "bracket"]

SCORE_INSTRUCTIONS = """Du bist Bildredakteur fuer Hochzeitsfotografie und bewertest Rohmaterial fuer eine Vorauswahl.

Bewerte jedes Bild in drei Achsen, jeweils 0 bis 10:
- emotion: echtes Gefuehl im Bild. Lachen, Traenen, Zaertlichkeit. Ein neutrales Gesicht ist 2, kein Gesicht ist 0.
- moment: passiert etwas Erzaehlbares? Ringtausch, Kuss, Anschnitt. Ein schoenes Portrait ohne Handlung ist 4, ein Detail ohne Menschen 2.
- composition: Bildaufbau, Licht, Hintergrund, Ablenkungen.

Dazu die Rolle in der Reportage, genau eine aus: {roles}
- establisher: verortet. Totale, Aussenansicht, Raum, Ankunft. Zeigt wo wir sind, nicht wer.
- anchor: der Moment selbst. Kuss, Ringtausch, Umarmung, Traenen, Anschnitt.
- detail: Ausschnitt ohne Handlung. Deko, Ringe auf dem Kissen, Schuhe, Menuekarte, Haende.
- bracket: wiederkehrendes Motiv, das eine Szene zusammenhaelt. Dieselbe Blume, dasselbe Fenster, dasselbe Auto in mehreren Bildern.

Im Zweifel anchor - die Rolle beschreibt, was das Bild erzaehlt, nicht wie gut es ist.

tags: nur aus dieser Liste, keine anderen: {tags}

minors: true oder false. true, sobald ein Kind oder eine jugendliche Person im Bild erkennbar ist - auch im Hintergrund, auch angeschnitten, auch von hinten. Das ist eine Beobachtung, keine Bewertung. Im Zweifel true: ein Fotograf kann damit Bilder aus der Auswahl halten, und ein falsches true kostet ihn ein Bild, ein falsches false zeigt ein Kind in einer Auswahl, die keins zeigen soll.

Du entscheidest nicht ueber Aufnahme oder Ausschluss und bekommst keine technischen Messwerte. Bewerte nur, was du siehst.
"""

SHORTLIST_INSTRUCTIONS = """Du bist Bildredakteur fuer Hochzeitsfotografie und siehst eine Serie: mehrere Aufnahmen desselben Moments, Sekunden auseinander.

Waehle die besten Bilder dieser Serie, hoechstens {n}. Weniger ist oft richtig: nimm
ein zweites oder drittes nur, wenn es etwas zeigt, was das erste nicht zeigt -
anderer Gesichtsausdruck, andere Geste, anderer Ausschnitt. Zwei fast gleiche
Bilder sind ein Bild.

Worauf es ankommt: offene Augen, Blick, Schaerfe im Gesicht, Ausdruck, Bildaufbau,
stoerende Elemente am Rand.

Ist keins gut, nimm trotzdem das beste. Die Serie faellt hier nicht heraus, sie
wird nur enger - was du nicht waehlst, wird spaeter nicht mehr bewertet.

Antworte NUR mit JSON, in der Reihenfolge deiner Praeferenz:
{{"picks": ["{beispiel}"], "grund": "ein Satz"}}
"""

SELECT_INSTRUCTIONS = """Du stellst aus bewerteten Hochzeitsbildern die Highlight-Folge zusammen.

Waehle genau {n} Bilder, die den Tag chronologisch erzaehlen. Die vierte Spalte
der Kandidaten ist die Rolle: establisher verortet, anchor ist der Moment,
detail der Ausschnitt, bracket das wiederkehrende Motiv. Bedingungen:
- jede Phase kommt vor, gewichtet nach ihrer Bedeutung
- jeder Ortswechsel wird verortet: die Phase oeffnet mit einem establisher
- Details und Klammern gehoeren dazu, nicht nur die Anker - eine Folge aus lauter
  Hoehepunkten erzaehlt den Tag nicht, sie zaehlt ihn auf
- keine Szene doppelt: derselbe Moment aus zwei Kameras oder zwei Minuten spaeter ist dieselbe Szene
- die Reihenfolge ist Teil des Ergebnisses und folgt der Uhrzeit
{fixed}
Antworte NUR mit JSON: {{"picks": [{{"id": "<custom_id>"}}]}} in der gewaehlten Reihenfolge.
"""


def score_system() -> str:
    return SCORE_INSTRUCTIONS.format(tags=", ".join(TAGS), roles=" | ".join(ROLES))


@dataclass
class ScoreItem:
    custom_id: str
    image_path: Path
    phase: str | None = None
    filename: str = ""


@dataclass
class Reply:
    custom_id: str
    data: dict | None = None
    error: str | None = None


@dataclass
class RunStats:
    backend: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    external_id: str | None = None
    note: str = ""
    # Bei claude-cli ist cost_usd der Listenpreis-Gegenwert, kein Rechnungsbetrag.
    billed: bool = True


class BackendError(RuntimeError):
    pass


# Ein Prozess, den der Finder startet, erbt nicht den PATH der Login-Shell:
# er bekommt /usr/bin:/bin:/usr/sbin:/sbin. Im Terminal liegt `claude` also da,
# im App-Bundle nicht. Deshalb wird nachgesehen, wo es ueblicherweise liegt,
# und zur Not die Login-Shell gefragt.
CLAUDE_ORTE = (
    "~/.local/bin/claude",
    "~/.claude/local/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    "~/.bun/bin/claude",
    "~/.volta/bin/claude",
    "~/.npm-global/bin/claude",
)
_claude_cache: list[str | None] = []


def find_claude(explicit: str | None = None) -> str | None:
    """Pfad zu `claude`, oder None."""
    if explicit:
        return explicit if os.access(os.path.expanduser(explicit), os.X_OK) else None
    if _claude_cache:
        return _claude_cache[0]

    found = shutil.which("claude")
    if not found:
        for ort in CLAUDE_ORTE:
            pfad = os.path.expanduser(ort)
            if os.access(pfad, os.X_OK):
                found = pfad
                break
    if not found:
        # nvm, fnm und asdf legen es unter einen Versionspfad, den niemand raten
        # kann. Die Login-Shell weiss ihn.
        shell = os.environ.get("SHELL", "/bin/zsh")
        try:
            proc = subprocess.run([shell, "-lic", "command -v claude"],
                                  capture_output=True, text=True, timeout=8)
            zeile = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
            if zeile and os.access(zeile, os.X_OK):
                found = zeile
        except (OSError, subprocess.SubprocessError, IndexError):
            found = None
    _claude_cache.append(found)
    return found


def extract_json(text: str) -> object | None:
    """Das erste vollstaendige JSON-Objekt oder -Array aus einer Antwort ziehen.

    Die CLI liefert das Ergebnis oft in einem ```json-Block, manchmal mit einem
    Satz davor. Ein Regex auf geschweifte Klammern reicht dafuer nicht, ein
    Decoder ab der ersten Klammer schon.
    """
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    candidates = [fence.group(1)] if fence else []
    candidates.append(text)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        for start in range(len(candidate)):
            if candidate[start] in "{[":
                try:
                    value, _end = decoder.raw_decode(candidate[start:])
                except ValueError:
                    continue
                return value
    return None


def _picks(text: str, gueltig) -> list[str]:
    """``{"picks": [...]}`` auslesen. Alles, was nicht in ``gueltig`` steht, faellt
    weg - ein Modell, das sich einen Dateinamen ausdenkt, waehlt sonst ein Bild
    aus einer anderen Serie."""
    parsed = extract_json(text)
    roh = parsed.get("picks") if isinstance(parsed, dict) else parsed
    if not isinstance(roh, list):
        raise BackendError('Vorauswahl kam nicht als {"picks": [...]} zurueck')
    out: list[str] = []
    for eintrag in roh:
        key = str(eintrag.get("file") or eintrag.get("id") or "") if isinstance(eintrag, dict) \
            else str(eintrag)
        key = key.strip()
        if key in gueltig and key not in out:
            out.append(key)
    if not out:
        raise BackendError("Vorauswahl nannte kein Bild aus dieser Serie")
    return out


def normalise(raw: object, tags: Sequence[str] = TAGS) -> dict | None:
    """Auf das Schema aus dem Design zurechtstutzen. Was nicht passt, fliegt raus."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for key in ("emotion", "moment", "composition"):
        try:
            out[key] = max(0, min(10, int(round(float(raw.get(key, 0))))))
        except (TypeError, ValueError):
            return None
    role = raw.get("role")
    # Eine erfundene Rolle faellt auf anchor zurueck, statt die Bewertung zu
    # verwerfen: die drei Achsen sind auch ohne sie brauchbar.
    out["role"] = role if role in ROLES else "anchor"
    given = raw.get("tags") or []
    # Doppelte fliegen raus: ein kleines Modell wiederholt gern denselben Tag,
    # bis die Liste voll ist.
    seen: list[str] = []
    for tag in given:
        if isinstance(tag, str) and tag in tags and tag not in seen:
            seen.append(tag)
    out["tags"] = seen[:6]
    out["minors"] = _bool_or_none(raw.get("minors"))
    return out


def _bool_or_none(wert: object) -> bool | None:
    """``None``, wenn das Modell nichts gesagt hat.

    Der Unterschied traegt: eine Bewertung von vor dieser Achse - oder von einem
    Modell, das das Feld verschluckt - darf nicht als "keine Kinder im Bild"
    gelesen werden. Die Auswahl faellt dann auf den Tag zurueck, statt stumm
    durchzulassen."""
    if isinstance(wert, bool):
        return wert
    if isinstance(wert, (int, float)):
        return bool(wert)
    if isinstance(wert, str):
        return wert.strip().lower() in ("true", "ja", "yes", "1")
    return None


# --------------------------------------------------------------------- CLI

class ClaudeCliBackend:
    """Nutzt die installierte Claude-Umgebung und damit deren Anmeldung.

    Es wird bewusst kein ``--bare`` gesetzt: das erzwingt laut CLI-Hilfe einen
    ANTHROPIC_API_KEY und liest die vorhandene Anmeldung nicht - genau das
    Gegenteil dessen, wofuer dieses Backend da ist.
    """

    name = "claude-cli"

    def __init__(self, cfg: dict, stage: str = "score") -> None:
        self.cfg = cfg
        self.binary = find_claude(cfg["score"].get("claude_binary"))
        if not self.binary:
            raise BackendError(
                "`claude` ist nicht im PATH. Claude Code installieren, oder "
                "ANTHROPIC_API_KEY setzen und --backend api-batch nehmen."
            )
        section = cfg.get(stage) or cfg["score"]
        self.model = section.get("cli_model", "haiku")
        self.timeout = cfg["score"].get("cli_timeout", 180)
        self.workers = max(1, int(cfg["score"].get("cli_workers", 3)))
        self.batch = max(1, int(cfg["score"].get("cli_batch", 6)))
        self.max_px = int(section.get("preview_px") or cfg["score"].get("preview_px", 800))

    # -- ein Aufruf ----------------------------------------------------
    def _call(self, prompt: str, cwd: Path, system: str,
              allowed: str = "Read") -> tuple[str, dict]:
        cmd = [
            self.binary, "-p", prompt,
            "--output-format", "json",
            "--model", self.model,
            "--allowed-tools", allowed,
            "--restricted",            # kein Bash, kein Code-Ausfuehren
            "--strict-mcp-config",     # die MCP-Server des Nutzers bleiben aussen vor
            "--system-prompt", system,
        ]
        env = dict(os.environ)
        env.pop("ANTHROPIC_API_KEY", None)   # sonst zahlt der Schluessel statt des Abos
        try:
            proc = subprocess.run(
                cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=self.timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise BackendError(f"claude antwortete nicht in {self.timeout}s") from exc
        if proc.returncode != 0:
            raise BackendError(f"claude endete mit {proc.returncode}: {proc.stderr.strip()[:400]}")
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise BackendError(f"claude lieferte kein JSON: {proc.stdout[:200]}") from exc
        if envelope.get("is_error"):
            raise BackendError(f"claude meldet Fehler: {str(envelope.get('result'))[:300]}")
        return envelope.get("result", ""), envelope

    def _usage(self, envelope: dict, stats: RunStats) -> None:
        usage = envelope.get("usage") or {}
        stats.input_tokens += int(usage.get("input_tokens", 0)) + int(
            usage.get("cache_creation_input_tokens", 0)
        )
        stats.output_tokens += int(usage.get("output_tokens", 0))
        stats.cost_usd += float(envelope.get("total_cost_usd") or 0.0)

    # -- Stufe 3 -------------------------------------------------------
    def score(self, items: Sequence[ScoreItem],
              on_reply: Callable[[Reply], None],
              on_progress: Callable[[int, int, str], None] | None = None) -> RunStats:
        stats = RunStats(backend=self.name, model=self.model, billed=False,
                         note="Anmeldung auf diesem Rechner")
        chunks = [list(items[i:i + self.batch]) for i in range(0, len(items), self.batch)]
        done = 0

        def work(chunk: list[ScoreItem]) -> tuple[list[Reply], dict]:
            # Kurze, nummerierte Namen in einem eigenen Verzeichnis: das Modell
            # muss keine 40 Hex-Zeichen fehlerfrei abschreiben, und `Read` bleibt
            # ohne --add-dir innerhalb des Arbeitsverzeichnisses.
            #
            # Kopie, kein Symlink: `Read` verweigert einen Symlink, der aus dem
            # Arbeitsverzeichnis herauszeigt (gemessen an Claude Code 2.1.251 -
            # der Aufruf lief durch, meldete aber permission_denials und "Datei
            # nicht gefunden"). Die Kopie wird gleich verkleinert, das spart
            # Bild-Token und Zeit.
            with tempfile.TemporaryDirectory(prefix="fotocull-") as tmp:
                tmpdir = Path(tmp)
                names: dict[str, ScoreItem] = {}
                lines = []
                for n, item in enumerate(chunk, start=1):
                    local = f"{n:02d}.jpg"
                    _copy_scaled(item.image_path, tmpdir / local, self.max_px)
                    names[local] = item
                    phase = f", Phase: {item.phase}" if item.phase else ", ohne Phase"
                    lines.append(f"- {local}{phase}")
                prompt = (
                    "Lies diese Bilddateien und bewerte jede einzeln:\n"
                    + "\n".join(lines)
                    + '\n\nAntworte NUR mit einem JSON-Array, ein Objekt je Bild:\n'
                      '[{"file": "01.jpg", "emotion": 0, "moment": 0, "composition": 0, '
                      '"role": "anchor", "tags": [], "minors": false}]'
                )
                text, envelope = self._call(prompt, tmpdir, score_system())

            replies: list[Reply] = []
            parsed = extract_json(text)
            rows = parsed if isinstance(parsed, list) else [parsed] if parsed else []
            # Zuordnung ueber den Dateinamen, nie ueber die Position.
            seen: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("file", "")).strip()
                item = names.get(key)
                if item is None or key in seen:
                    continue
                seen.add(key)
                data = normalise(row)
                replies.append(Reply(item.custom_id, data=data,
                                     error=None if data else "Schema-Verstoss"))
            for local, item in names.items():
                if local not in seen:
                    replies.append(Reply(item.custom_id, error="keine Antwort im Ergebnis"))
            return replies, envelope

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for replies, envelope in pool.map(work, chunks):
                self._usage(envelope, stats)
                for reply in replies:
                    on_reply(reply)
                    done += 1
                    if on_progress:
                        on_progress(done, len(items), reply.custom_id)
        return stats

    # -- Stufe 2.5 -----------------------------------------------------
    def pick(self, items: Sequence[ScoreItem], n: int) -> tuple[list[str], RunStats]:
        """Eine Serie, ein Aufruf. Zurueck kommen die custom_ids der Bilder,
        die bleiben - in der Reihenfolge, die das Modell gesetzt hat."""
        stats = RunStats(backend=self.name, model=self.model, billed=False,
                         note="Anmeldung auf diesem Rechner")
        with tempfile.TemporaryDirectory(prefix="fotocull-") as tmp:
            tmpdir = Path(tmp)
            names: dict[str, ScoreItem] = {}
            for i, item in enumerate(items, start=1):
                local = f"{i:02d}.jpg"
                _copy_scaled(item.image_path, tmpdir / local, self.max_px)
                names[local] = item
            phase = items[0].phase or "ohne Phase"
            prompt = (
                f"Lies diese {len(names)} Bilder einer Serie (Phase: {phase}) und "
                "vergleiche sie:\n"
                + "\n".join(f"- {k}" for k in names)
            )
            system = SHORTLIST_INSTRUCTIONS.format(n=n, beispiel=next(iter(names)))
            text, envelope = self._call(prompt, tmpdir, system)
        self._usage(envelope, stats)
        return [names[k].custom_id for k in _picks(text, names) ], stats

    # -- Stufe 4 -------------------------------------------------------
    def select(self, table: str, n: int, fixed: str, images: Sequence[ScoreItem]) -> tuple[list[dict], RunStats]:
        """Ein Aufruf. Ohne Bilder: die Bewertung aus Stufe 3 liegt als Text vor,
        und 150 Bilder in einer CLI-Sitzung zu lesen sprengt das Fenster."""
        stats = RunStats(backend=self.name, model=self.model, billed=False,
                         note="Anmeldung auf diesem Rechner, ohne Bilder")
        prompt = SELECT_INSTRUCTIONS.format(n=n, fixed=fixed) + "\n\nKandidaten:\n" + table
        with tempfile.TemporaryDirectory(prefix="fotocull-") as tmp:
            text, envelope = self._call(prompt, Path(tmp), score_system(), allowed="")
        self._usage(envelope, stats)
        parsed = extract_json(text)
        picks = parsed.get("picks") if isinstance(parsed, dict) else None
        if not isinstance(picks, list):
            raise BackendError("Auswahl kam nicht als {\"picks\": [...]} zurueck")
        return [p for p in picks if isinstance(p, dict) and p.get("id")], stats


# --------------------------------------------------------------------- API

def _copy_scaled(src: Path, dst: Path, max_px: int) -> None:
    """Verkleinerte Kopie fuer einen CLI-Aufruf. Der Preview liegt mit 1616 px
    im Cache, das Modell braucht 800."""
    from PIL import Image

    with Image.open(src) as im:
        im = im.convert("RGB")
        im.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        im.save(dst, format="JPEG", quality=82)


def _image_block(path: Path, max_px: int) -> dict:
    from PIL import Image
    import io

    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg",
                   "data": base64.b64encode(buf.getvalue()).decode("ascii")},
    }


class AnthropicBackend:
    """Der Weg aus dem Design-Dokument: Structured Outputs, Batch optional."""

    def __init__(self, cfg: dict, stage: str = "score", batch: bool = True) -> None:
        try:
            import anthropic
        except ImportError as exc:
            raise BackendError("Paket `anthropic` fehlt - `pip install fotocull[api]`") from exc
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise BackendError(
                "ANTHROPIC_API_KEY ist nicht gesetzt. --backend claude-cli nimmt "
                "stattdessen die Anmeldung auf diesem Rechner."
            )
        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.cfg = cfg
        self.batch = batch
        section = cfg.get(stage) or cfg["score"]
        self.model = section["model"]
        self.max_px = int(section.get("preview_px") or cfg["score"]["preview_px"])
        self.name = "api-batch" if batch else "api"

    def _content(self, item: ScoreItem) -> list[dict]:
        phase = f"Phase: {item.phase}" if item.phase else "ohne Phase"
        return [
            _image_block(item.image_path, self.max_px),
            {"type": "text", "text": f"{phase}\nAntworte NUR mit dem JSON-Objekt."},
        ]

    def _params(self, item: ScoreItem) -> dict:
        return {
            "model": self.model,
            "max_tokens": 400,
            "system": score_system(),
            "messages": [{"role": "user", "content": self._content(item)}],
        }

    def _collect(self, text: str, custom_id: str) -> Reply:
        data = normalise(extract_json(text))
        return Reply(custom_id, data=data, error=None if data else "Schema-Verstoss")

    def score(self, items: Sequence[ScoreItem],
              on_reply: Callable[[Reply], None],
              on_progress: Callable[[int, int, str], None] | None = None) -> RunStats:
        stats = RunStats(backend=self.name, model=self.model)
        if not self.batch:
            for done, item in enumerate(items, start=1):
                msg = self.client.messages.create(**self._params(item))
                stats.input_tokens += msg.usage.input_tokens
                stats.output_tokens += msg.usage.output_tokens
                on_reply(self._collect(msg.content[0].text, item.custom_id))
                if on_progress:
                    on_progress(done, len(items), item.filename)
            return stats

        requests = [{"custom_id": i.custom_id, "params": self._params(i)} for i in items]
        batch = self.client.messages.batches.create(requests=requests)
        stats.external_id = batch.id
        stats.note = "Batch eingereicht"
        return stats

    def poll(self, batch_id: str, on_reply: Callable[[Reply], None]) -> tuple[str, RunStats]:
        """Ergebnisse kommen in beliebiger Reihenfolge und werden ueber custom_id
        zugeordnet, nie ueber die Position."""
        stats = RunStats(backend=self.name, model=self.model, external_id=batch_id)
        batch = self.client.messages.batches.retrieve(batch_id)
        if batch.processing_status != "ended":
            return batch.processing_status, stats
        for entry in self.client.messages.batches.results(batch_id):
            if entry.result.type != "succeeded":
                on_reply(Reply(entry.custom_id, error=str(entry.result.type)))
                continue
            msg = entry.result.message
            stats.input_tokens += msg.usage.input_tokens
            stats.output_tokens += msg.usage.output_tokens
            on_reply(self._collect(msg.content[0].text, entry.custom_id))
        return "ended", stats

    def pick(self, items: Sequence[ScoreItem], n: int) -> tuple[list[str], RunStats]:
        """Eine Serie in einem Aufruf, nie im Batch: die naechste Stufe haengt
        am Ergebnis, und ein Batch waere hier Wartezeit ohne Gegenwert."""
        stats = RunStats(backend="api", model=self.model)
        content: list[dict] = []
        for item in items:
            content.append({"type": "text", "text": item.custom_id})
            content.append(_image_block(item.image_path, self.max_px))
        phase = items[0].phase or "ohne Phase"
        content.append({"type": "text", "text": f"Phase: {phase}\nAntworte NUR mit dem JSON."})
        msg = self.client.messages.create(
            model=self.model, max_tokens=300,
            system=SHORTLIST_INSTRUCTIONS.format(n=n, beispiel=items[0].custom_id),
            messages=[{"role": "user", "content": content}],
        )
        stats.input_tokens += msg.usage.input_tokens
        stats.output_tokens += msg.usage.output_tokens
        gueltig = {i.custom_id for i in items}
        return _picks(msg.content[0].text, gueltig), stats

    def select(self, table: str, n: int, fixed: str,
               images: Sequence[ScoreItem]) -> tuple[list[dict], RunStats]:
        stats = RunStats(backend="api", model=self.model)
        content: list[dict] = []
        for item in images:
            content.append({"type": "text", "text": f"custom_id: {item.custom_id}"})
            content.append(_image_block(item.image_path, self.max_px))
        content.append({"type": "text",
                        "text": SELECT_INSTRUCTIONS.format(n=n, fixed=fixed)
                        + "\n\nKandidaten:\n" + table})
        msg = self.client.messages.create(
            model=self.model, max_tokens=4000,
            messages=[{"role": "user", "content": content}],
        )
        stats.input_tokens += msg.usage.input_tokens
        stats.output_tokens += msg.usage.output_tokens
        parsed = extract_json(msg.content[0].text)
        picks = parsed.get("picks") if isinstance(parsed, dict) else None
        if not isinstance(picks, list):
            raise BackendError("Auswahl kam nicht als {\"picks\": [...]} zurueck")
        return [p for p in picks if isinstance(p, dict) and p.get("id")], stats


# ------------------------------------------------------------------- lokal

LOCAL_MODELS = Path.home() / "Library" / "Caches" / "fotocull" / "models"

# Ein Modell dieser Groesse schreibt ohne Zwang Fliesstext statt JSON - gemessen
# an FastVLM-1.5B: vier von fuenf Antworten waren Prosa. Deshalb wird die
# Ausgabe waehrend des Erzeugens auf dieses Schema gezwungen. Die Tags kommen
# als enum, damit das Modell keine erfindet.
LOCAL_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["emotion", "moment", "composition", "role", "tags", "minors"],
    "properties": {
        "emotion": {"type": "integer", "minimum": 0, "maximum": 10},
        "moment": {"type": "integer", "minimum": 0, "maximum": 10},
        "composition": {"type": "integer", "minimum": 0, "maximum": 10},
        "role": {"type": "string", "enum": ROLES},
        "tags": {"type": "array", "maxItems": 3, "items": {"enum": TAGS}},
        "minors": {"type": "boolean"},
    },
}

# Englisch, anders als bei den Cloud-Modellen: FastVLM ist auf englischen
# Anweisungen trainiert und beantwortet die deutsche Fassung, indem es sie
# nacherzaehlt. Zu jeder Achse gehoeren Ankerwerte ueber die ganze Skala - ohne
# sie legt das Modell `composition` auf jedes Bild als 5.
LOCAL_INSTRUCTIONS = """You cull raw wedding photos for a first selection.

emotion 0-10: visible feeling. No face 0, neutral face 2, slight smile 4, broad smile 6, open laughter or tears 9.
moment 0-10: is a story beat happening? Detail shot 2, posed portrait 4, people interacting 6, kiss or ring or cake or first dance 9.
composition 0-10: framing, light, background. Cluttered background or cut-off subject 3, ordinary snapshot 5, clean background and good light 7, striking 9. Use the whole range.
role: what this photo does in the story. establisher = wide shot of a place, building, room, arrival. anchor = the moment itself, kiss, rings, hug, tears, cake. detail = close-up without action, decoration, shoes, flowers, hands. bracket = a recurring motif that ties a scene together. When unsure, anchor.
tags: only what is clearly visible in this photo, one to three. Do not guess.
minors: true if a child or a teenager is visible anywhere in the photo, including in the background or only partly in frame. When unsure, true."""

_local_cache: dict[str, tuple] = {}


def resolve_local_model(name: str) -> str:
    """Ein Ordner unter ``~/Library/Caches/fotocull/models``, ein Pfad, oder eine
    Kennung auf Hugging Face. In dieser Reihenfolge."""
    if (LOCAL_MODELS / name).is_dir():
        return str(LOCAL_MODELS / name)
    pfad = Path(name).expanduser()
    if pfad.is_dir():
        return str(pfad)
    return name


def local_models() -> list[str]:
    return sorted(p.name for p in LOCAL_MODELS.glob("*") if (p / "config.json").is_file())


class LocalVlmBackend:
    """Apples FastVLM auf dem eigenen Rechner, ueber MLX.

    Kein Netz, keine Rechnung, und die Bilder bleiben hier. Der Preis steht in
    den Zahlen: 7 Mrd. Parameter auf 4 Bit urteilen graeber als Haiku, und die
    Tags raten mit. Deshalb nur Stufe 3 - die Highlight-Folge aus Stufe 4
    braucht ein Modell, das den ganzen Tag als Erzaehlung sieht.
    """

    name = "fastvlm"

    def __init__(self, cfg: dict, stage: str = "score") -> None:
        if stage != "score":
            raise BackendError(
                "fastvlm bewertet nur Stufe 3. Fuer die Auswahl `--backend api` "
                "oder `--backend claude-cli` nehmen."
            )
        try:
            from mlx_vlm import load, generate                      # noqa: F401
            from mlx_vlm.prompt_utils import apply_chat_template     # noqa: F401
            from mlx_vlm.structured import build_json_schema_logits_processor  # noqa: F401
            from mlx_vlm.utils import load_config                    # noqa: F401
        except ImportError as exc:
            raise BackendError(
                "Pakete fuer das lokale Modell fehlen - `pip install fotocull[local]`"
            ) from exc

        self.cfg = cfg
        self.model_path = resolve_local_model(cfg["score"].get("local_model", ""))
        if not Path(self.model_path).is_dir() and "/" not in self.model_path:
            vorhanden = ", ".join(local_models()) or "keins"
            raise BackendError(
                f"Modell '{self.model_path}' liegt nicht in {LOCAL_MODELS} (dort: "
                f"{vorhanden}). Einmalig umwandeln:\n"
                f"  python -m mlx_vlm convert --hf-path apple/FastVLM-7B "
                f"-q --q-bits 4 --mlx-path '{LOCAL_MODELS}/FastVLM-7B-4bit'"
            )
        self.model = self.model_path.rsplit("/", 1)[-1]
        self.max_tokens = int(cfg["score"].get("local_max_tokens", 140))

    def _laden(self):
        """Einmal je Prozess: das Laden kostet rund eine Sekunde, das Bauen des
        llguidance-Tokenizers laeuft einmal ueber den ganzen Wortschatz."""
        if self.model_path not in _local_cache:
            from mlx_vlm import load
            from mlx_vlm.structured import build_json_schema_logits_processor
            from mlx_vlm.utils import load_config

            model, processor = load(self.model_path)
            cfg = load_config(self.model_path)
            tokenizer = getattr(processor, "tokenizer", processor)
            guard = build_json_schema_logits_processor(tokenizer, LOCAL_SCHEMA)
            _local_cache[self.model_path] = (model, processor, cfg, guard)
        return _local_cache[self.model_path]

    def score(self, items: Sequence[ScoreItem],
              on_reply: Callable[[Reply], None],
              on_progress: Callable[[int, int, str], None] | None = None) -> RunStats:
        from mlx_vlm import generate
        from mlx_vlm.prompt_utils import apply_chat_template

        model, processor, model_cfg, guard = self._laden()
        stats = RunStats(backend=self.name, model=self.model, billed=False,
                         note="lokal gerechnet, kein Netz")
        prompt = apply_chat_template(processor, model_cfg, LOCAL_INSTRUCTIONS, num_images=1)

        for done, item in enumerate(items, start=1):
            guard.reset()          # sonst zaehlt der Zwang die vorige Antwort weiter
            try:
                result = generate(model, processor, prompt, [str(item.image_path)],
                                  max_tokens=self.max_tokens, temperature=0.0,
                                  verbose=False, logits_processors=[guard])
            except Exception as exc:                      # ein Bild, nicht der Lauf
                on_reply(Reply(item.custom_id, error=f"{type(exc).__name__}: {exc}"[:200]))
            else:
                stats.output_tokens += int(getattr(result, "generation_tokens", 0) or 0)
                stats.input_tokens += int(getattr(result, "prompt_tokens", 0) or 0)
                data = normalise(extract_json(result.text))
                on_reply(Reply(item.custom_id, data=data,
                               error=None if data else "Schema-Verstoss"))
            if on_progress:
                on_progress(done, len(items), item.filename)
        return stats


class LokalBackend:
    """Stufe 3 ohne Modellaufruf: liest die Messung der Stufe 1b und schreibt eine
    Bewertung in dieselbe Tabelle wie die anderen. Kein Netz, deshalb auch unter
    ``--offline`` erlaubt.

    Emotion und Moment kann kein Messmodell liefern; sie bleiben leer (NULL).
    ``composition`` ist der Perzentilrang des SAMP-Net-Werts im Shooting, auf
    0..10 gestreckt. Die Wertung der Arbeitsweise selbst steht in
    ``measure.score`` und wird in Stufe 4 gelesen.
    """

    name = "lokal"
    model = "measure"

    def __init__(self, cfg: dict, stage: str = "score") -> None:
        self.cfg = cfg
        self.con = None

    def attach(self, con) -> None:
        self.con = con

    def score(self, items: Sequence[ScoreItem],
              on_reply: Callable[[Reply], None],
              on_progress: Callable[[int, int, str], None] | None = None) -> RunStats:
        from . import wertung

        if self.con is None:
            raise BackendError("lokal braucht die Datenbank des Shootings")
        wertung.refresh(self.con, self.cfg)
        rows = wertung.load_rows(self.con)
        parts = wertung.parts_of(rows, self.cfg)
        stats = RunStats(backend=self.name, model=self.model, billed=False,
                         note="aus der Messung, ohne Modellaufruf")
        for done, item in enumerate(items, start=1):
            image_id = int(item.custom_id.removeprefix("img-"))
            part = parts.get(image_id)
            if part is None:
                on_reply(Reply(item.custom_id, error="keine Messung"))
            else:
                comp = part.get("composition")
                on_reply(Reply(item.custom_id, data={
                    "emotion": None, "moment": None,
                    "composition": None if comp is None else int(round(10 * comp)),
                    "role": None, "tags": [], "minors": None}))
            if on_progress:
                on_progress(done, len(items), item.filename)
        return stats


# --------------------------------------------------------------------- Wahl

# Welches Backend welche Stufe kann. `lokal` und `fastvlm` bewerten nur: sie
# haben weder pick (Vorauswahl) noch select (Highlights). Portrait und Landschaft
# brauchen fuer beides ohnehin keines (Wertung, MMR).
STAGE_BACKENDS: dict[str, tuple[str, ...]] = {
    "score": ("auto", "api-batch", "api", "claude-cli", "fastvlm", "lokal"),
    "shortlist": ("auto", "api-batch", "api", "claude-cli"),
    "select": ("auto", "api-batch", "api", "claude-cli"),
}

# Der Schluessel steht in der Konfiguration, der Name in der Oberflaeche.
NAMEN = {"api-batch": "Cloud, gesammelt", "api": "Cloud, sofort",
         "claude-cli": "Claude-Abo auf diesem Rechner", "fastvlm": "Auf diesem Mac",
         "lokal": "Lokale Messung"}


def available(measured: bool = False) -> dict[str, dict[str, str]]:
    """Was auf diesem Rechner geht, in Klartext fuer die Oberflaeche. ``measured``:
    die Messung (Stufe 1b) ist fuer dieses Shooting gelaufen."""
    out = {}
    if measured:
        out["lokal"] = ("ohne Netz und ohne Rechnung, aus der Messung. Für Portrait und "
                        "Landschaft; Emotion und Moment kann sie nicht beurteilen.")
    if os.environ.get("ANTHROPIC_API_KEY"):
        out["api-batch"] = "halber Preis, Ergebnis in Minuten bis Stunden"
        out["api"] = "doppelter Preis, Ergebnis in Sekunden"
    if find_claude():
        out["claude-cli"] = "keine Rechnung, rund 7 s je Bild"
    if local_models():
        try:
            import mlx_vlm                                    # noqa: F401
            import llguidance                                 # noqa: F401
        except ImportError:
            pass
        else:
            # Diese Saetze stehen in der Oberflaeche, darum mit Umlauten.
            out["fastvlm"] = ("ohne Netz, rund 3 s je Bild, gröber als die Cloud. "
                              "Kann nur bewerten, nicht auswählen.")
    return {k: {"name": NAMEN[k], "note": v} for k, v in out.items()}


def make(cfg: dict, stage: str = "score", override: str | None = None,
         measured: bool = False):
    """``auto`` nimmt den API-Schluessel, wenn einer da ist, sonst die
    installierte Claude-Umgebung. Bei Portrait und Landschaft nimmt es, wenn die
    Messung gelaufen ist, die Messung (``lokal``); bei der Hochzeit nie, dort
    fehlen ohne Sprachmodell Emotion, Moment, Rolle und Minderjaehrige."""
    name = override or cfg[stage if stage in cfg else "score"].get("backend", "auto")
    if name not in STAGE_BACKENDS.get(stage, STAGE_BACKENDS["score"]):
        raise BackendError(
            f"{NAMEN.get(name, name)} kann diese Stufe ({stage}) nicht: es bewertet nur, "
            f"wählen und vergleichen können {', '.join(STAGE_BACKENDS[stage][1:])}")
    if (name == "auto" and stage == "score" and measured
            and (cfg.get("shoot") or {}).get("genre") in ("portrait", "landschaft")):
        name = "lokal"
    if name == "lokal":
        return LokalBackend(cfg, stage)
    # fastvlm rechnet hier, --offline geht es nichts an. Alles andere schon -
    # und `auto` waehlt es nie von selbst, sonst bewertet ein 1,5-Mrd.-Modell
    # eine Hochzeit, weil gerade kein Schluessel gesetzt war.
    if cfg.get("offline") and name != "fastvlm":
        raise BackendError("--offline ist gesetzt: keine Netzaufrufe")
    if name == "auto":
        if os.environ.get("ANTHROPIC_API_KEY"):
            name = "api-batch" if stage == "score" else "api"
        elif find_claude():
            name = "claude-cli"
        else:
            raise BackendError(
                "Kein Backend da. Weder ANTHROPIC_API_KEY gesetzt noch `claude` im PATH."
            )
    if name == "fastvlm":
        return LocalVlmBackend(cfg, stage)
    if name == "claude-cli":
        return ClaudeCliBackend(cfg, stage)
    if name in ("api", "api-batch"):
        return AnthropicBackend(cfg, stage, batch=(name == "api-batch" and stage == "score"))
    raise BackendError(f"Unbekanntes Backend: {name}")
