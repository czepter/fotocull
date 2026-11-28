# Fremde Bestandteile

Die lokale Messung (Stufe 1b, `fotocull/measure/`) baut auf Code und Modellen
anderer auf. Lizenzen der Gewichte gelten fuer jede Nutzung der Modelle, nicht
nur fuer Kopien des Codes. `fotocull models` zeigt dieselbe Liste an.

## Code

| Quelle | Lizenz | Was daraus kommt |
|---|---|---|
| Facet, https://github.com/ncoevoet/facet (Copyright (c) 2026 Nicolas Coevoet; Fork: https://github.com/czepter/facet) | MIT | Landmark-Indizes, EAR-Schwelle und Augenschaerfe (`faces.py`); pyiqa-Kennungen, Wertebereiche und Stapelregeln (`_pyiqa.py`); BiRefNet-Aufruf und Maskenschwelle (`saliency.py`); Netzarchitektur von SAMP-Net und U2-Net-P (`_sampnet.py`); SigLIP-2-Aufruf und Textlaenge 64 (`embedding.py`); Geraeteauswahl und Download mit Pruefsumme (`device.py`, `weights.py`) |
| InsightFace, https://github.com/deepinsight/insightface (Copyright (c) Jia Guo und Beteiligte) | MIT (Code) | SCRFD-Dekodierung, Non-Maximum-Suppression, Vorverarbeitung von Landmarks und Alter (`measure/_insightface.py`); das Paket selbst wird nicht benutzt |
| SAMP-Net, https://github.com/bcmi/Image-Composition-Assessment-Dataset-CADB | Lizenz nicht geklaert | Architektur, ueber Facet |
| U2-Net, https://github.com/xuebinqin/U-2-Net | Apache-2.0 | Architektur von U2-Net-P, ueber Facet |

Lizenztext von Facet (Datei `LICENSE` im Repository):

> MIT License
>
> Facet — original project: https://github.com/ncoevoet/facet
>
> Copyright (c) 2026 Nicolas Coevoet
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

## Modelle und Gewichte

| Durchgang | Modell | Quelle | Lizenz der Gewichte |
|---|---|---|---|
| `faces` | InsightFace buffalo_l (SCRFD, 106 Landmarks, Alter; `buffalo_l.zip` mit fester SHA-256) | https://github.com/deepinsight/insightface | nur nicht-kommerziell |
| `face_iqa` | TOPIQ-NR-Face | pyiqa, https://github.com/chaofengc/IQA-PyTorch | nur nicht-kommerziell |
| `saliency` | BiRefNet_dynamic | https://huggingface.co/ZhengPeng7/BiRefNet_dynamic | MIT |
| `aesthetic` | TOPIQ-IAA | pyiqa | nur nicht-kommerziell |
| `quality` | LIQE | pyiqa | nur nicht-kommerziell |
| `composition` | SAMP-Net und U2-Net-P | Facet-Release `model-weights-v1` | unklar, nur fuer den eigenen Gebrauch |
| `embedding` | SigLIP 2 so400m NaFlex | https://huggingface.co/google/siglip2-so400m-patch16-naflex | Apache-2.0 |

fotocull ist fuer den eigenen Gebrauch. Vier der Modelle (`faces`, `face_iqa`,
`aesthetic`, `quality`) duerfen nicht in ein verkauftes Produkt, `composition`
ist ungeklaert. Wer verkaufen will, ersetzt sie: Facets `licensing.py` nennt
kommerziell freie Ersatzmodelle (YuNet und SFace fuer Gesichter, CLIP-MLP fuer
Aesthetik).

Die Gewichte liegen nicht im Repository. Sie werden beim ersten Lauf oder mit
`fotocull models --download` nach `~/.fotocull/models/` geladen.
`samp_net.pth` und `u2netp.pth` werden gegen eine feste SHA-256 geprueft; die
Modelle von Hugging Face, pyiqa und InsightFace laden ueber deren eigene Wege
ohne Pruefsumme von fotocull.

## Programme, die fotocull aufruft, aber nicht mitbringt

| Programm | Rolle | Lizenz |
|---|---|---|
| Adobe DNG Converter | wandelt Raws in verkleinerte DNG-Sidecars (Arbeitsbilder); der Benutzer installiert ihn selbst von Adobes Seite | Adobes Lizenzbedingungen |
| uv (astral-sh/uv) | baut die Laufzeit der App (fest eingetragene Fassung mit SHA-256) | MIT oder Apache-2.0 |
| rawpy / LibRaw | Rückfall: ein DNG ohne Preview rechnen | MIT (rawpy), LGPL-2.1 oder CDDL-1.0 (LibRaw) |
