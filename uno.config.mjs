// UnoCSS erzeugt daraus fotocull/static/app.css. Die Datei ist eingecheckt,
// damit die App ohne Node laeuft; neu erzeugt wird sie mit `packaging/css.sh`.
import { defineConfig, presetWind3 } from 'unocss'

export default defineConfig({
  presets: [presetWind3()],
  theme: {
    colors: {
      bg:    '#191714',   // Fenster
      surf:  '#211f1c',   // Leisten und Karten
      surf2: '#2a2724',   // Fuellung innerhalb einer Karte
      line:  '#35312d',
      line2: '#443f39',
      ink:   '#ece7e0',
      dim:   '#9c948a',
      faint: '#6f675e',
      hl:    '#e2685c',   // Highlight, entspricht Lightroom-Rot
      full:  '#d9a441',   // Vollauswahl, entspricht Lightroom-Gelb
      ink0:  '#1b1310',   // Schrift auf hl
      stage: '#131110',   // Buehne der Grossansicht
    },
    fontFamily: {
      sans: "'IBM Plex Sans','Helvetica Neue',Helvetica,sans-serif",
      mono: "'IBM Plex Mono',ui-monospace,Menlo,monospace",
    },
  },
  shortcuts: {
    // Kein festes height mehr: umbrechender Text sprengt sonst die Hoehe und
    // das Padding sitzt daneben.
    'chip': 'inline-flex items-center gap-1.5 min-h-6 px-2.5 py-1 rounded-sm '
          + 'border border-line2 text-xs leading-tight text-dim',
    'chip-on': 'chip bg-full border-full text-bg',
    'chip-btn': 'chip cursor-pointer hover:border-dim select-none',
    'btn': 'inline-flex items-center justify-center gap-2 h-9 px-3.5 rounded '
         + 'border border-line2 bg-transparent text-ink text-[13px] font-sans '
         + 'cursor-pointer hover:bg-surf2 disabled:(text-faint border-line cursor-not-allowed hover:bg-transparent)',
    'btn-primary': 'btn bg-hl border-transparent text-ink0 font-medium hover:bg-hl',
    'card': 'border border-line rounded-md bg-surf overflow-hidden',
    'kbd': 'inline-flex items-center justify-center min-w-5 h-5 px-1.5 rounded-sm '
         + 'border border-line2 bg-surf2 font-mono text-[11px] text-ink',
    'meter': 'h-1 rounded-sm bg-surf2 overflow-hidden',
    'field': 'h-9 px-2.5 rounded border border-line2 bg-surf2 text-ink font-mono text-[13px]',
    'muted': 'text-xs text-dim leading-relaxed',
    'path': 'font-mono text-[11px] text-faint',
    'row': 'flex items-center gap-3',
    'tile': 'relative aspect-[3/2] rounded-sm overflow-hidden bg-surf2 cursor-pointer',
    'tile-highlight': 'ring-2 ring-inset ring-hl',
    'tile-full': 'ring-2 ring-inset ring-full',
    'tile-out': 'ring-2 ring-inset ring-line2 opacity-60',
    'tile-sel': 'outline outline-2 outline-ink outline-offset-1',
    'tile-bar': 'absolute inset-x-0 bottom-0 flex items-center justify-between gap-2 '
              + 'px-1.5 py-0.5 font-mono text-[10px] text-dim '
              + 'bg-gradient-to-t from-[rgba(10,9,8,0.86)] to-transparent',
    'badge': 'px-1.5 rounded-sm bg-[rgba(12,10,9,0.75)] font-mono text-[10px] text-ink',
    'kv': 'flex justify-between gap-3 text-xs text-dim',
    'stage-row': 'card flex items-center gap-4 px-4.5 py-3.5',
    'listrow': 'flex items-center gap-3.5 px-4.5 py-3.5 border-b border-line last:border-b-0',
  
  },
  preflights: [{
    getCSS: () => `
      /* presetWind3 bringt den Tailwind-Reset nicht mit. Ohne ihn bleibt
         border-style auf none, und jede Rahmenbreite bleibt wirkungslos. */
      *, *::before, *::after {
        box-sizing: border-box;
        border-width: 0;
        border-style: solid;
        border-color: #35312d;
      }
      body { margin: 0; }
      a { color: #d9a441; text-decoration: none; }
      a:hover { color: #e2685c; }
    `,
  }],
})
