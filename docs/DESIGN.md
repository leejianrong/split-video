# Design

The visual design of the editor (SPL-E25). Behaviour and layout are in [ux-spec.md](ux-spec.md), the components in
[frontend.md](frontend.md); this page is the look: why it looks the way it does, and the values to reuse.
The values live in `frontend/src/lib/styles/tokens.css` (the only place with a hex value); this page names them.

## Subject and brief

An editor for long recordings (streams, gigs, lectures) where a creator, or an agent, cuts highlights and shorts.
The timeline is the hero; everything else is a quiet instrument around it. Dark only (ux-spec decision 10).
The feel is a cutting room lit by a desk lamp: warm graphite surfaces, one tungsten accent for what you act on, and the
recording's own signal (waveform, audio bands) kept in cool teal so it never competes with the controls.

## Audit of the editor before this change

- One cool blue-black plane everywhere: the top bar, panels, inspector and timeline all read as the same grey-blue, so
  nothing says "this is the main thing".
- System font, one weight scale, no numeric type: times, lengths and percentages are set in the same face as labels.
- Explanations on the surface: the canvas-fit paragraph in the inspector, "Selected: ..." sentences, "Server connected
  as Local user", a "Preview" heading above the preview. A returning user reads none of them.
- Flat controls: 6 px radius, transparent borders, a teal that is also the focus ring, the selection and the primary
  button, so "teal" meant five things.
- Text is at least 12 px and contrast is AA, which is good and stays.

## Palette

Named by role in code (`--color-*`); the names below are for talking about them.

| Name | Role | Value |
|---|---|---|
| Darkroom | page background, behind panels | `#131211` |
| Graphite | panels, top bar, rail (`surface`) | `#1b1a18` |
| Slate | raised: panel headers, inputs, menus | `#242220` |
| Slate hover / active | `surface-hover`, `surface-active` | `#2e2c29`, `#3a3733` |
| Paper | text | `#efebe4` |
| Paper muted | secondary text | `#aaa398` |
| Tungsten | accent: primary action, selection, focus, the timecode | `#f2a93b` (hover `#f7bd63`, active `#d98f1f`) |
| Tungsten ink | text on tungsten | `#1c1303` |
| Signal | the recording's waveform (unchanged) | `#3dc0aa` |
| Playhead | the playhead and danger text (unchanged) | `#ff5a5f`, `#ff7b72` |
| Readout | recessed display behind the timecode | `#0c0b0a`, dim digits `#9a8458` |

Status colours stay: ok `#4ade80`, warn `#e8cf5a` (a straw yellow, kept apart from tungsten), danger `#ff7b72`.
Every text pair is at least 4.5:1 and every control or outline pair at least 3:1, listed in
`src/lib/styles/contrast.test.ts` (new pairs: tungsten, the readout, the warm surfaces).

## Type

| Role | Face | Use |
|---|---|---|
| Interface | Hanken Grotesk Variable | everything that is words; weights 400, 500, 600 |
| Data | JetBrains Mono Variable | timecodes, lengths, numeric fields, paths, shortcuts |

Both are bundled (`@fontsource-variable/*`, imported in `main.ts`, emitted into the build as woff2, latin subset only
is fetched by the browser): no CDN, works offline and in Docker. Scale: 12 / 13 / 14 / 16 / 18 / 22 px, nothing
smaller. Headings are 600, tracked -0.01em. All numbers that change (time, percent, counts) use tabular figures so
columns and readouts do not jitter. No uppercase kickers, no eyebrows.

## Space, shape, depth

- Spacing: 2, 4, 8, 12, 16, 24, 32, 48 px (`--space-0` to `--space-7`).
- Radius: 3 / 5 / 8 px and full. Squarer than before, closer to hardware than to a web card.
- Depth is by lightness first (Darkroom < Graphite < Slate), shadow second: `--shadow-edge` (a 1 px inner top
  highlight on raised things), `--shadow-popover`, `--shadow-dialog`. No glows, no gradients except the readout bezel.
- Motion: 120 ms for state changes, 200 ms for panels. Nothing else moves; reduced motion is honoured in `base.css`
  (every animation and transition is cut to 0.01 ms; `e2e/narrow.spec.ts` emulates it and checks a control).
- Focus: one 2 px ring in `--color-focus` on everything (`base.css`). Where an outline would be clipped or too thin it is
  replaced by something at least as visible: a ring with a dark inner gap on a timeline clip, a thicker lit line on
  the resize handles, an outlined row in the clip menu.
- Narrow windows: the editor holds down to 800 px (compact limits in `state/layout.ts`); the start and library pages
  stack under 900 px and work at phone width. Under 800 px the editor shows a notice.

## Layout concept

```
+--------------------------------------------------------------------------------+
| [mark] split-video / Library / gig.mp4   [ 0:00:12 / 1:48 ]       16:9  (i)  Export |  Graphite bar, 48 px
+------+---------------+---------------------------------+-----------------------+
| rail |  left panel   |            preview              |   inspector           |  panels on Graphite,
|      |  (Graphite)   |   (Darkroom, picture is lit)    |   (Graphite)          |  preview on Darkroom
+------+---------------+---------------------------------+-----------------------+
|  timeline: full width, Darkroom well, lane headers on Graphite, tungsten playhead cap |
+--------------------------------------------------------------------------------+
```

The picture sits in Darkroom so it is the brightest thing in the middle; the side panels are Graphite and quieter;
the timeline keeps the lowest, darkest ground so waveform and clips carry the colour. The rail marks the open tab
with a tungsten bar on its edge and nothing else. Panel headers are a noun and optional actions; no subtitles.

## Signature: the timecode readout

Times in a recording are the one number that matters, so the playhead time is set in a recessed display: Readout
background with an inner bezel, JetBrains Mono digits in tungsten, the zero-padded hours and minutes that carry no
information dimmed (`0:00:12` shows `0:00:` quiet and `12` lit), and the length after a slash in muted paper. It
is the preview header's readout and the one place the accent is used as a light, not as a button. Every other time
(ruler, fields, lengths) uses the Data face with tabular figures, so the readout and the timeline speak the same
type. Component: `ui/Timecode.svelte`.

## Data on the surface, explanation behind (i)

Surfaces carry names, numbers and states with the shortest label. Definitions and how-to text sit behind an `(i)`
button (`ui/InfoTip.svelte`: a real button with an aria-label, a popover that opens on hover, focus and click, closed
with Escape). Moved behind (i): the canvas-fit paragraph, the plan review intro, the export dialog's vertical-crop, captions and
"nothing leaves this machine" notes, the first-run goal hint, the Captions tab intro, and the inspector's fades,
detach, speed and crop explanations. Kept on the surface because they change what you do next: errors and their fix,
the locked-lane and mixed-selection notices, the "sound is a clip of its own" note, empty states with their action.
The library no longer prints "All recordings" at the root.

## Screens this touches

Tokens: everything. Restyled by SPL-204: the top bar, the library and start frame (`PageFrame`), the tab rail and
panels (`Panel`, `Tabs`), the preview header and transport, the inspector header, and the shared controls (`Button`,
`IconButton`, `Select`, `TextField`, `Slider`, `Checkbox`, `Tooltip`). The timeline is [below](#timeline) (SPL-205).

## Timeline

The timeline is the hero, so it gets the most careful colour. Rules:

- One hue per clip kind, all with paper labels (4.5:1): main segment (steel `#394452`), song (pine `#2c5148`), overlay
  (indigo `#4a4d8f`), music (plum `#6a3f7a`), linked audio (rose `#7b3f55`), text (clay `#8a4a2f`). Each lane header
  carries a 3 px strip in its kind's colour, so a header and its clips pair up. The main audio lane's strip is the
  waveform teal.
- Tungsten is never a clip colour. A selected clip gets a tungsten outline and a tungsten label chip; snap guides, drop
  markers and the range overlay are tungsten; the drag hint is a small readout (mono, tungsten on Readout).
- Teal is the recording's signal only (waveform). The playhead stays red with a dark keyline so it shows on any clip.
- Keyboard focus on a clip is the focus ring plus a dark inner gap, so it shows on a selected clip too.
- Linked audio: the lane header and the clips carry a chain mark; a locked lane is hatched, not only dimmed.
- Ruler: Graphite strip, JetBrains Mono labels, minor ticks half-strength. Lanes sit on Darkroom, headers on Graphite.

## Plan review

First draft: cool blue-black, teal accent, Inter, a glow on the selected tab, a gradient hero on the library. Against
the checklist that is the "near-black with one bright accent" default and Inter is the face used on any project.
Revised: warm graphite and a tungsten accent so the UI has a lamp-lit identity; teal is demoted to the recording's
signal, which makes the accent mean "you can act here" and nothing else; a characterful grotesk plus a mono for data;
the glow and the library hero are gone (the library is a plain list of recordings, the data); the one memorable
thing is the timecode readout. Also dropped: numbered markers and kicker labels, which encode nothing here.
