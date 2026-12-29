# The editor frontend

The editor is one Svelte 5 app (decisions: [ADR 0004](adr/0004-frontend-stack-and-structure.md),
layout contract: [ux-spec.md](ux-spec.md)). Today it has the shell (top bar, tab rail and panel, preview, inspector, timeline), a start page and a library, the
Media tab (see [below](#the-media-tab)), the Highlights tab (see [below](#the-highlights-tab)), the Transcript tab (see [below](#the-transcript-tab)), the Captions tab (see [below](#the-captions-tab)), the [export dialog and render queue](#export), the timeline (see [below](#the-timeline)), the Text and Audio clip lists and an empty panel for the Effects tab (colour, fades, speed and crop live in the inspector), served at **`/app/`**. `/`, `/index.html` and `/compose.html` redirect there; the old vanilla-JS editor is removed (SPL-132).

The look (palette, fonts, the timecode readout, the (i) pattern) is in [DESIGN.md](DESIGN.md); fonts are bundled with the build (`@fontsource-variable/*`, imported in `main.ts`), so the editor works offline.

## Views and the shell

One hash selects the view ([ADR 0004, Routing](adr/0004-frontend-stack-and-structure.md#routing)); there is no router
library. `lib/state/route.ts` parses and formats it, and is the only code that reads `location`:

| Hash | View |
|---|---|
| `#/` | Start: the [first-run flow](#first-run): add a recording, pick a goal, watch it prepare, open the editor |
| `#/library`, `#/library/<folder>` | Library: folders and videos from `GET /api/v1/browse`; loading, error and empty states |
| `#/p/<project id>` | The editor. The id is the video's path; `POST /api/v1/open` loads it (the timeline project, ADR 0003) |

A reload on `#/p/<id>` opens the same project again; an unknown id shows an error page with a way back to the library.
Leaving the editor closes the project in `lib/state/project.svelte.ts`, so the next open reads it fresh (it holds the
project and the server revision it was read at; load only until the edit cards land).

The editor shell is `lib/shell/EditorShell.svelte`, a CSS grid of the ux-spec regions (1440 x 900 sizes in brackets):

| Region | Element | Size |
|---|---|---|
| Top bar | `header` (`data-region="top-bar"`) | 48 px high, fixed |
| Tab rail | `nav` inside `Tabs variant="rail"` | 72 px wide, fixed; Media, Highlights, Transcript, Text, Captions, Audio, Effects |
| Left panel | the tab's `tabpanel` | 260 to 480 px (308) |
| Preview | `main` | the rest, never under 480 px (720) |
| Inspector | `aside` | 280 to 440 px (340) |
| Timeline | `section` | 200 px to 60% of the window height (292), full width at the bottom |

Below 800 px wide the editor shows a "window too small" notice instead of the grid. Between 800 and 1280 px the limits are compact (`state/layout.ts`: panel 200, inspector 220, preview 280 px) and the timeline toolbar hides its status words and the class legend. The start and library pages stack to one column under 900 px and drop the top bar note under 640 px, so they work on a phone-sized window. The regions hold no logic; panel
contents, preview, the inspector's controls are described [below](#the-inspector); lanes are in [the timeline](#the-timeline).

**Resizing.** A `ResizeHandle` sits on the panel's right edge, the inspector's left edge and the timeline's top edge
(an ARIA window splitter: `role="separator"`, `aria-valuenow/min/max`). Drag it, or focus it and use the arrow keys
(10 px, Shift 50 px), Home and End for the limits; double click or Enter resets that region. Limits live in
`lib/state/layout.ts` (a test keeps them equal to the `--size-*` tokens). When the window narrows, the panel shrinks
first, then the inspector, so the preview keeps 480 px. Sizes and the selected tab persist in `localStorage` under
`split-video.layout.v1` (try/catch; the layout works without it) and never go in the project.

## Preview

`shell/PreviewRegion.svelte` shows the composite of the timeline at the playhead: the server's own render with the
export's filter graph (overlays, titles, colour, crop; no captions or sound yet), so it matches the export. The still
comes from `GET /api/v1/project/preview-frame?path=&time=&width=` (the recording's own timeline; the named-project
route is `/compose/projects/{name}/preview-frame`), fetched through the generated client as a blob so the API token is
sent and the picture is kept as an object URL.

- **Scheduling** (`state/stills.ts`, `StillScheduler`): the request goes out 150 ms after the playhead stops moving (a
  drag moves it every frame, so it sends one request; a frame renders in well under 300 ms, which keeps a still inside the
  ux-spec's 500 ms). A newer request aborts the one in flight with an `AbortController`, and an answer that is not the
  newest is dropped. The same project, time, width and revision is not asked twice.
- **Width** is the frame's width on screen times the device pixel ratio (at most 2), rounded up to 64 px and capped at
  1280; the server never goes above the export's width.
- **Canvas**: the top bar's ratio picker (16:9, 9:16, 1:1; `state/canvas.ts`) is the project canvas. It is project
  data (SPL-82): `project.canvas` reads `timeline.canvas.ratio` (16:9 until one is chosen) and picking one sends
  the `set_canvas` op through `project.applyOps`, so it is saved in the sidecar, restored on reopen and a new revision.
  The Project panel of the inspector shows how many main-track clips are not the canvas's shape
  (`canvas.needs_reframe`). The Export dialog's preset follows the canvas (it can still be changed there). Each choice is an export preset (`youtube-1080p`, `vertical-1080`, `square-1080`) sent as `preset` with
  every still and every chunk request, so the engine renders the output's shape (the chunk cache key already includes the
  preset). The frame box takes its ratio from the canvas at once; the old still is dropped and the new one arrives
  within the usual still delay. A canvas change drops every chunk like an edit (see below). A clip's own fit
  (inspector) is part of the project, so it arrives with the revision.
- **Fit** (SPL-113): the select in the preview header is the Export dialog's "If the shape differs" (`exports.settings.fit`,
  one value for both). It is sent as `fit` with every still and every chunk request, so a picture of another shape is
  cropped or letterboxed in the preview exactly as the export will do it. In the Export dialog's *Each highlight as a
  short* mode, *Preview the vertical crop* sets the canvas to 9:16 (a stored `set_canvas` edit) and the fit to Crop to
  fill, so the preview shows the short's frame; the short itself is queued with the same dialog (vertical 1080x1920,
  captions with the Captions tab's style when the recording has a transcript).
- **While it renders** the previous still stays with a small spinner (`role="status"`). A failure leaves the still and
  shows the catalogue's message and fix under it, inline, with no toast; editing carries on.
- **Revision**: the project's revision is part of the request, so an edit (also one made by an agent, see live refresh)
  asks for a new still. The route's `ETag` hashes revision and request and its `Cache-Control` is `no-cache`, so the
  browser revalidates and an unchanged frame is a bodiless 304.
- The previous object URL is revoked when it is replaced and when the editor is left. An empty timeline shows "Your
  timeline shows here." and requests nothing. Safe zones and burned-in captions in the preview are later cards. While a video is on screen
  (playing, or paused on its last frame) no stills are requested; the still takes over once it has arrived for the paused
  playhead.

## Playback

Play shows the full composite, overlays and all audio, by chaining the server's preview chunks
([`compose.md`](compose.md#preview-a-range-as-a-video)) before a real-time compositor exists. The logic is
`state/playback.svelte.ts` (`PlaybackStore`), written like `StillScheduler` so it is tested without a browser
(`playback.test.ts`: fake slots, fake API, fake timers). `shell/PlaybackSurface.svelte` holds the three `<video>`
elements, `state/videoSlot.ts` wraps one, `state/playbackApi.ts` talks to `POST /api/v1/project/preview-range`,
`GET .../preview-range/{key}` (fetched as a blob through the client, so the token is sent) and the cancel by request key.

- **Grid and lookahead**: chunks are 8 s ranges at multiples of 8 s (`CHUNK_SECONDS`), the one under the playhead and
  `LOOKAHEAD` = 2 ahead. 8 s renders in about 1.5 s on a typical project (about 5x real time), so a cold start or a seek to
  an uncached place is ready in under 2 s, and the next chunk is ready long before it is needed; the server keys chunks by
  exact range, so the fixed grid is what makes replays and seeks cache hits. Three chunks in use leaves 5 of the server's
  8 cached chunks (`KEEP`, unchanged) for the ones just played. The last chunk is cut at the timeline's end.
- **One render at a time**: the server has one preview worker, so the store starts the current chunk first and the next
  only when no request is rendering. Chunks outside the window are dropped and their jobs cancelled (`DELETE
  /preview-range-requests/{key}` with the key each chunk's POST carried as `Idempotency-Key`, so it works even while the
  POST is still in flight; real: ffmpeg stops); a pause, a seek away and an edit all cancel what is in flight.
- **Lead-in** (SPL-126): every chunk but the first is requested from `LEAD_IN` = 1 s before its grid start (`[7, 16)` for
  the second one), so the server's key (the range) already covers the lead-in and a replay is still a cache hit. The file's
  first second is never shown; it lets the next element run before the join (a paused element needs about 0.1 s after
  `play()` to deliver frames, which used to drop 2 to 5 frames at every join).
- **Double buffer**: the chunk playing is in one `<video>`, the next is loaded in the other and parked 0.75 s into its
  lead-in. A 16 ms ticker watches the playing element; 0.5 s before its end the next one plays, muted and hidden, 0.25 s
  ahead of the playing one. When the playing one reaches the same timeline time (within half a frame) the next one is
  unmuted and shown and the old one is paused and cleared, its blob revoked, so one sound and one picture are on at any
  moment and no element or object URL is left per chunk. If the next never lines up, the swap happens 0.1 s before the end
  anyway. Underrun (the next chunk not ready) holds the still with "Preparing preview" and rebuffers.
- **The playhead**: while playing, the video's `currentTime` is the single source of truth (`playhead.advance`, which does
  not notify). A user seek (`playhead.seek`: ruler, Home/End) takes over: inside what is in memory it is a seek in the
  video; elsewhere the still shows at once (SPL-71) and the chunk of the new place is requested first. Play at the very end
  starts from 0; playback stops at the end.
- **Draft while a chunk renders**: when the chunk under the playhead is not ready, the main track's own file plays from
  `GET /api/v1/media/asset/{id}` in a third `<video>` (no overlays, only the main track's sound) under a small "Draft
  preview, overlays loading" label, and hands over to the composite at the playhead's time when the chunk is ready; the
  draft is paused before the composite plays, so sounds never double up. If the file cannot be played in the browser (mkv,
  HEVC, an API token, which a `<video src>` cannot send) the still stays with "Preparing preview" instead. In a **hosted**
  deployment the draft plays the asset's 640 px proxy straight from object storage: `state/playbackUrls.ts` asks
  `GET /api/v1/assets/{id}/proxy/url` for a presigned URL (cached, asked again with 5 minutes left) and the `<video>` reads
  it with `Range` requests, so seeking costs the API nothing ([preview path](hosted/preview-path.md)). Until the proxy exists
  it falls back to `/media/asset/{id}` through the API. Local mode never asks for the URL and is unchanged.
- **Edits during playback**: a new project revision or canvas change (an edit, or an agent's, via live refresh) drops every chunk, stops the
  old sound at once, and rebuffers from the same time; playback carries on as a draft or the still and resumes on the
  edited composite when its chunk is ready. A paused preview just drops the video and shows the new still.
- **Autoplay**: Play is always a user gesture; if the browser still rejects `play()` the store goes back to paused with
  "The browser blocked playback. Press play to start the preview." A failed chunk pauses with "The preview could not be
  prepared. Press play to try again."
- **Controls**: the transport's Play/Pause (icon and `aria-pressed` toggle), Space or K, a click on the picture, Home/End
  (playhead to start/end). Previous/next cut (buttons, Up/Down) jumps to the nearest clip edge on any track (0 and the end are the
  limits; a cut within one frame of the playhead is skipped); J/L step 5 s and Comma/Period one frame (1/30 s, the rate of every canvas
  preset). They are `playback.step` and `playback.cut`, which seek, so playing carries on from the new place. Left/Right stay free for
  nudging the selected cut; shuttle speeds (J/L held) are not built.

## First run

`lib/firstrun/StartView.svelte` (`#/`) is [ux-spec.md#first-run](ux-spec.md#first-run). State is in
`state/firstrun.svelte.ts` (`FirstRunStore`); it adds no engine behaviour and no new route.

1. **Add your recording.** Drop a video on the zone, **Choose file** (an upload into the recordings folder, the same
   `assets.enqueue` as the Media tab's Import, with a percent and Cancel or Retry), **From the recordings folder** (the
   Media tab's `PickDialog` with an `onpick` callback; nothing is copied) or, when the server was started on one video,
   **Use <that video>**. The page then shows "gig.mp4, 2 h 41 min".
2. **Pick a goal** (a toggle button each; it can be picked before the file arrives). The goal starts as soon as a
   recording and a goal are both set, as the Media tab's quick action: *Split into songs* is **Find songs**, *Find
   highlights* and *Make vertical shorts* are **Find highlights**, *Start with an empty timeline* runs nothing. Once
   started the goal is fixed on this page; run the other actions from the Media tab.
   Two goals are **templates**: they also pre-select settings (a `Template` in `firstrun.svelte.ts`; each stays
   changeable in its panel). *Stream highlights* runs **Find highlights** and transcription, picks the Stream
   highlight preset, the Shorts caption style, and the export mode "Each highlight as a short" with captions on.
   *Gig clips* runs **Find songs**, picks the Gig preset, and sets the export to one file per segment as vertical
   1080x1920 (crop, no captions). Differences: Gig clips exports the songs themselves, not shorts made by Make short.
3. **Steps** are read from the jobs store (the page opens the event stream itself, `connectLive`): the goal's job
   ("Listening for silences and music", with the result, "3 songs found"), "Building a fast preview" (the `proxy` job
   that import already queues) and "Transcribing speech (optional, runs in the background)", which runs for shorts or
   when "Also transcribe the speech" is ticked. Each line is waiting, working (percent), done or failed; a failed line
   shows the catalogue's message and fix hint with Retry, and a missing transcription add-on says you can carry on.
4. **Open the editor** is enabled once the preview is built (or failed: the original plays). **Skip, I'll choose
   later** is enabled as soon as there is a recording. Both go to `#/p/<recording>`; the editor opens on the
   Highlights tab for the highlight goals and on Media otherwise. Jobs still running carry on there (the Media and
   Highlights tabs show their progress), so the editor never waits for them.

Differences from the spec: *Make vertical shorts* only finds the highlights (turning them into 9:16 shorts with
captions is **Make short** in the Highlights tab); the goal cannot be changed on this page after it started. Coming
back to `#/` starts a new first run.

## Docker

The image builds the app in a Node stage and copies only the result in, so there is nothing to install:

```bash
make dev        # then open http://localhost:8765/app/
```

## From a checkout

Node 24 (see `frontend/.nvmrc`) is needed for the frontend only.

```bash
make frontend        # npm ci && npm run build, into src/split_video/editor/static_app/
uv run split-video edit videos/   # /app/ now serves the build
```

Without a build, `/app/` answers 404 with a hint to run it, and `/` redirects to that hint. `static_app/` is
gitignored; it is never committed.

## Dev loop

```bash
uv run split-video edit videos/       # API on 127.0.0.1:8765
make frontend-dev                     # Vite on http://localhost:5173/app/, HMR
```

Vite proxies `/api` and `/media` (including the `/api/v1/events` SSE stream) to port 8765, so the browser sees one
origin and FastAPI needs no CORS settings.

## Scripts (`frontend/`)

| Command | What it does |
|---|---|
| `npm run dev` | Vite dev server with the proxy |
| `npm run build` | Production build into `src/split_video/editor/static_app/` |
| `npm run check` | `svelte-check` with warnings as errors (includes a11y warnings) |
| `npm run lint` | ESLint and `prettier --check` |
| `npm run format` | `prettier --write` |
| `npm run test` | Vitest |
| `npm run e2e` | Playwright end-to-end tests against the build ([e2e.md](e2e.md)) |
| `npm run api:generate` | Regenerate the typed API client from `../openapi.json` (also `make api-client`) |

CI runs the same set in the `frontend` job (plus the API client drift check below), then builds the wheel and sdist and runs
`scripts/check_wheel_contents.py` on them. The browser tests run in a separate `e2e` job; see [e2e.md](e2e.md) for what they
cover, how to run them and the flaky-test policy.

## API client

`frontend/src/lib/api/generated/` is generated from the committed `openapi.json` by
[`@hey-api/openapi-ts`](https://heyapi.dev) (exact-pinned, config in `frontend/openapi-ts.config.ts`): types, one SDK
function per operation and the fetch client. It is committed, so a route change shows up as a type diff in the same PR,
and it needs no Python to regenerate. After `make openapi schemas errors` run **`make api-client`** (or
`npm run api:generate` in `frontend/`); CI and the pre-push hook fail on a stale or untracked generated file.
The generated directory is excluded from eslint and prettier but is type-checked by `npm run check`.

Things to know about the output:

- Every route is under `/api/v1`, so there is one function per
  operation. Names come from FastAPI's operation ids, so they are long (`whoamiApiV1WhoamiGet`,
  `listAssetsApiV1AssetsGet`); fixing that means setting `operation_id`s in the backend, not renaming in the frontend.
- The client throws on failure (`throwOnError: true`), and success returns `{ data, request, response }`.

`frontend/src/lib/api/client.ts` is the hand-written layer, and the only place components import the API from:

- `ApiError` (`code`, `message`, `fix`, `status`, `details`, `currentRevision`, `isRevisionConflict`): every failed call
  rejects with it, built from the error catalogue body ([errors.md](errors.md)). A body of another shape gives
  `code: "unknown"` and a message from the status; no response at all gives `code: "network"`, `status: 0`.
- `configureClient({ token, baseUrl })`: the optional bearer token (sent as `Authorization`) and base URL. The default
  is same origin, so it works behind FastAPI at `/app/` and behind Vite's proxy in dev.
- `ifMatch(revision)`: spread into a write's options to send `If-Match: "<revision>"` ([revisions.md](revisions.md)).
  A stale write rejects with `error.isRevisionConflict` and `error.currentRevision`.
- `connectEvents({ onEvent, onStatus, query })`: `GET /api/v1/events` with reconnect and exponential backoff (500 ms
  doubling to 15 s, reset when the stream opens). `onStatus` reports `connecting`, `open`, `reconnecting` and `closed`;
  an `open` with `reconnect: true` means refetch what you mirror. An `EventSource` can be injected for tests. Browsers
  cannot send the bearer token on an `EventSource` (see [api.md](api.md)).

- `setCsrfToken(token)` and `onUnauthorized(handler)`: for a hosted sign-in. With a token set, every request that is not a
  `GET`, `HEAD` or `OPTIONS` carries `X-CSRF-Token`; any 401 calls the handler.

The top bar's server status line (`lib/shell/ServerStatus.svelte`) calls `GET /api/v1/whoami` through this client.

### Local or hosted, and sign-in

`state/session.svelte.ts` (`SessionStore`) decides which app to show, once, with `GET /api/v1/whoami` (a request the app
makes anyway): the `local` principal means local mode, and then **nothing changes**: no sign-in screen, no extra request, no
CSRF header. Any other answer is a hosted deployment ([identity](hosted/identity.md)): a 401 shows `auth/SignInView`
(one button to `GET /api/v1/auth/login?return_to=...`, the OIDC redirect; when `GET /auth/config` says sign-up is `invite`-gated it also shows an **Invite code** field and the button posts a form to `POST /auth/login`, so the code is never in a URL; a suspended account sees a notice, [invites](hosted/invites.md)), otherwise `GET /api/v1/auth/session` gives the
account and the CSRF token, and `ServerStatus` shows **Sign out** (`POST /auth/logout`). A 401 later (the session ended)
goes back to the sign-in screen. A server that cannot be reached is treated as local, so the app shows its own error. A
local server started with `SPLIT_VIDEO_TOKEN` also answers 401 and so shows the sign-in screen; token mode was never usable
from the bundled UI (see [api.md](api.md)).

## Components, tokens and shortcuts

The look is a set of CSS custom properties in `frontend/src/lib/styles/tokens.css` (colour, spacing, radii, type,
z-index, focus ring, region sizes). Dark theme only ([ux-spec decision 10](ux-spec.md#decisions)), but every colour
is a token, so a second theme is a second set of values. Components use tokens and nothing else: a Vitest test fails
on a hard-coded colour under `src/lib`, and `contrast.test.ts` checks every text and control pair for WCAG AA. Add a
pair there when a component uses a new one.

The base components are in `frontend/src/lib/ui/`: `Button` (primary, secondary, ghost, danger; sm, md, lg),
`IconButton` (needs a `label`, shows it and its shortcut in a `Tooltip`), `Slider`, `Panel`, `Dialog` (native
`<dialog>`: focus trap, Escape, focus returns to the opener), `ToastHost` with the `toasts` store (polite live region;
errors stay until dismissed), `Tooltip`, `Tabs`, `TextField`, `Select`, `Checkbox`, `ShortcutHelp` (the `?` overlay)
and a small `Icon` set.

**Dev page:** open `/app/#/dev` (or `http://localhost:5173/app/#/dev` under `make frontend-dev`). It shows every
component, variant and state, toast and dialog triggers, the shortcut list and a table of the tokens. It is not linked
from the shell and is a separate chunk, so the normal page does not load it. Add a component there in the same PR.

**Shortcuts** are data in `frontend/src/lib/a11y/shortcuts.ts`, and are exactly the table in
[ux-spec.md#shortcuts](ux-spec.md#shortcuts); a test parses that table and fails if either side drifts. To add one:

1. add the row to the ux-spec table;
2. add the entry to `SHORTCUTS` (id, `keys` and `label` as in the table, group, `when`);
3. in the component that owns the behaviour, call `registerAction('your.id', handler)` from an `$effect` (it returns
   the function that unregisters). A second handler for the same id throws.

One `keydown` listener (`a11y/dispatcher.ts`) does the dispatch. It skips text fields except Escape and Ctrl/Cmd
combinations (undo, redo and select all stay with the field), maps Ctrl to Cmd on macOS, and an open `Dialog` switches
the editor shortcuts off. `announce(message)` in `a11y/announce.ts` speaks a message through a polite live region.

## The Media tab

`lib/tabs/media/` implements [ux-spec.md#left-tabs](ux-spec.md#left-tabs) (Media). What is where:

| Piece | File | Notes |
|---|---|---|
| Library | `state/assets.svelte.ts` (`AssetsStore`) | `GET /api/v1/assets` (the workspace's asset table). The open recording is registered into it (`ensure`) so it is always a card. |
| Jobs and the event stream | `state/jobs.svelte.ts` (`JobsStore`) | The one `EventSource` of the page (`connectEvents`: reconnect with backoff, and a refetch of `GET /jobs` after a reconnect). Started by `state/live.ts` from the editor shell; `project` events move the project store (`state/live.ts`: reload, prune the clip selection, one notice; the playhead is clamped by `timelineView.setSize`). |
| Quick actions | `state/quickActions.svelte.ts` | One run per asset and action; progress is read from the jobs store. |
| Selection | `state/selection.svelte.ts` | The selected library asset. |
| Add to the timeline | `ProjectStore.addAsset` in `state/project.svelte.ts` | `POST /project/clips` with `If-Match: <revision>`; edits are serialised; a 409 reloads the project, sets `project.editError` ("changed somewhere else") and `project.conflict.retry()`; `state/editErrors.ts` (`reportEditError`) turns that into the "Apply my change again" prompt. An agent edit while a clip drag is open cancels the drag if its clip is gone. |
| Drag payload | `state/dnd.ts` | See below. |

**Import.** Two ways, because a browser cannot hand the server a path:

- *Import* (the button) and a **drop of files from the computer** on the panel upload each file (`uploadFile` in
  `api/client.ts`, XHR for the progress): `POST /api/v1/assets/upload`, one file at a time. The card shows "Importing 42%"
  with a Cancel (the server removes the partial file), or "Import failed" with the catalogue's message, `Fix:` and Retry.
  The file is **copied into the workspace** (the recordings folder), so it survives `make dev`'s `--rm` container.
- The **folder icon** opens "Add from your recordings folder": files already in the workspace are added to the library
  where they are, with no copy (`POST /assets/register`). Use this for a very large recording.

A video that was imported gets its preview prepared (a `proxy` job); the card shows "Preparing preview 72%" and stays usable.

**Hosted upload** (SPL-228). When the session is hosted, the same Import button, drop and first-run page send the file
**straight to the object store** instead of through the API (`assets.svelte.ts` picks `hostedUpload` over `uploadFile`;
the cards and the start page are the same). No API request carries file bytes: the API only starts the upload, hands out
presigned URLs, joins the parts and registers the asset ([how it works and why](hosted/upload-path.md)). The code is in
`lib/upload/`:

| Piece | File | Notes |
|---|---|---|
| State machine | `resumableUpload.ts` (`ResumableUpload`) | Hash, start (or dedup), send parts, complete, register. The network is behind `UploadApi` and `PartTransport`, so `resumableUpload.test.ts` runs it against a fake server and a fake clock. |
| Hash | `sha256.ts`, `hash.worker.ts`, `hashFile.ts` | An incremental SHA-256 in a worker, 8 MiB read at a time: a 10 GB file never sits in memory and the page does not freeze. |
| Part PUT | `xhrTransport.ts` | XHR for upload progress, without credentials and with only the headers the server signed. |
| Resume | `resumeStore.ts`, `PendingUploads.svelte` | `localStorage` maps name, size and modified time to the upload id. After a reload the Media tab lists unfinished uploads; choosing the file again continues it. |
| Words | `uploadErrors.ts`, `format.ts`, `UploadStatus.svelte` | `upload.*` codes become messages with the number (10 GB, 6 hours, 4096 px, 60 fps). |

Behaviour: up to 3 parts in flight (64 MiB each); a failed part is retried up to 5 times with exponential backoff
(1 s doubling to 30 s, jittered), a 403 asks for a fresh URL first, any other 4xx fails at once and names the part. After
the last try the upload stops with "Part 4 could not be sent" and **Retry** continues it. **Pause** drops what is in
flight and keeps the stored parts; **Resume** asks the server which parts it holds and sends the rest. **Cancel** aborts the
upload on the server. A file the server already holds (same SHA-256 and size, per user) is accepted at once ("Already
uploaded") and sends nothing. The card shows the stage (Checking the file, Uploading, Finishing), the percent, and under the
bar `12.4 MB/s · 3 min left` in the data face. Joining and checking a big file takes the server a while, so a lost answer from
`complete` (a proxy timeout) is waited out by polling the upload instead of failing. Tests: `lib/upload/*.test.ts`,
`e2e/hosted-upload.spec.ts` ([e2e](e2e.md)).

**Cards.** A thumbnail (`GET /assets/{id}/frame`: one ffmpeg seek, 240 px wide, a frame 10% in and at most 30 s in, lazy
loaded, never a whole decode), the name and the length. States: importing, failed, preparing preview, missing source
("File not found" and **Locate**, which asks the server to find the file again by its content) and audio (an icon, no
picture). Click or Space selects. **Double click or Enter adds it to the timeline** (the keyboard equivalent of the double
click); every card also has an *Add to timeline* button (shown on hover, focus and selection). Arrow keys move between cards.
Audio-only assets cannot go on the main video track yet (the button says why).

**Quick actions** run on the selected card, or on the open recording when none is selected (the spec says "selected
timeline clip": there are no clips to select until the timeline card, so this is the closest honest version).

| Button | Calls | Job |
|---|---|---|
| Split by silence | `POST /assets/{id}/split` (labels "Part 1", "Part 2" ...) | `split` |
| Find songs | `POST /assets/{id}/split` with `label_prefix: "Song"` | `split` |
| Find highlights | `POST /assets/{id}/report/prepare`, then `GET /assets/{id}/highlights` for the count | `analysis` |
| Transcribe | `POST /assets/{id}/transcribe` | `transcription` |

"Find songs" and "Split by silence" are the same engine operation today (a song is what the silence gaps leave: pieces
shorter than 30 s are merged away), differing in the labels. Each shows a percent and Cancel (a real cancel: the job
stops ffmpeg), then "3 songs found", or the error with its `Fix:` and Retry (for Transcribe without the add-on: the
install hint). A split saves with the open project's revision and reloads the project, so the timeline shows the pieces.
Highlights results are counted here, with a **Review** button that opens the [Highlights tab](#the-highlights-tab). Completion and failures are spoken
through the polite live region (`announce`).

The timeline that shows the result is [below](#the-timeline).

### Dragging an asset onto the timeline

The payload is defined in `state/dnd.ts` (with `setAssetDrag`, `hasAssetDrag`, `readAssetDrag`):

- MIME type **`application/x-split-video-asset`**, JSON `{"v":1,"assetId":"a_...","name":"gig.mp4","duration":9668.2}`, plus
  `text/plain` with the file name. `effectAllowed` is `copy`.
- A target accepts in `dragover` after `hasAssetDrag(event.dataTransfer)` (only the types are readable until the drop) by
  calling `preventDefault()`, and in `drop` reads `readAssetDrag(event.dataTransfer)` and adds the asset at the drop position
  (the timeline does it with `dropOps` and one `project.applyOps`; `project.addAsset(assetId, index)` stays for the Add button). The keyboard alternative is the card's Enter key and its *Add to timeline* button.
- Files dragged from the computer carry `Files` instead (`hasFileDrag`); the Media panel imports those, the timeline
  ignores them.

## The Captions tab

`lib/tabs/captions/` (SPL-88) lets you choose how burned-in captions look. The styles are the engine's, read from `GET /caption-styles` (`Classic`, `Shorts`, `Minimal`; each is shown as a sample drawn from its colours, box or outline, weight and case), with an optional position (`caption_position`) and size (`caption_font_size`). The choice lives in `state/captions.svelte.ts` and is remembered per browser (`localStorage`, like the layout), not in the project; the export dialog sends it (`captions`, `caption_position`, `caption_font_size`, see `buildRequest`), so the render uses exactly what the tab shows. The default is `Shorts`, what exports used before there was a choice. The preview does not draw captions yet.

## The Transcript tab

`lib/tabs/transcript/` implements [ux-spec.md#transcript](ux-spec.md#transcript) as far as SPL-86: read, search and click to seek. Editing words is not built yet.

| Piece | File | Notes |
|---|---|---|
| Data | `state/transcript.svelte.ts` | `GET /assets/{id}/transcript` (words with start and end, in seconds of the recording). A 404 is the "Not transcribed yet." state with a Transcribe button (the quick action); the transcript reloads when that job finishes. |
| Current word | `timeline/rangeMap.ts` (`timelineToSource`), `timeline/transcriptWords.ts` | The playhead is mapped through the clips to a recording second; the last word started by then is highlighted (`aria-current`) and kept in view. |
| Seek | `sourceToTimeline` | A click on a word or a timestamp moves the playhead to where that second is on the timeline; a part that was cut out says so instead. |
| Search | `filterSegments` | A case-insensitive filter of the passages; the count is announced. |

## Empty states

Every panel says what is missing and offers the next step ([ux-spec, Empty states](ux-spec.md#empty-states) is the
table; the wording lives in `shell/tabs.ts` `EMPTY_COPY`). Media, Highlights and Transcript have theirs in the tab. The
Captions tab shows `tabs/TranscribeNotice.svelte` (the message, Transcribe, or its progress) when the recording has no
transcript, and still lets you pick a style. `tabs/ClipListTab.svelte` is the Text and Audio tabs: the titles or audio
clips on the timeline (click one to select it and move the playhead), or the empty state; *Add a title* sends one
`add_text_clip` op (`titleOps` in `timeline/edits.ts`; onto a title-only free track, else a new one) and selects it, and
*Open Media* switches tab. Effects points at the inspector and selects the first clip. The empty timeline has an Import
button (the Media tab's import) and the inspector with nothing selected a one-line hint under the project details. A
recording's own timeline is filled by the server whenever it is empty, so the empty timeline appears for a project with
no clips (the e2e spec answers the timeline request without clips to show it).

## The Highlights tab

`lib/tabs/highlights/` implements [ux-spec.md#left-tabs](ux-spec.md#left-tabs) (Highlights): the suggestions of *Find
highlights* as cards to review. The engine side (identity, review state, making clips) is in
[highlights.md](highlights.md#review-and-make-a-short-spl-64); this tab holds no rule.

| Piece | File | Notes |
|---|---|---|
| Data | `state/highlights.svelte.ts` (`HighlightsStore`) | `GET /assets/{id}/highlights` (stored signals only, 12 suggestions) merged with `GET /assets/{id}/highlight-reviews`. Reloads by itself when a Find highlights job for the shown asset finishes. Nothing is kept in the browser. |
| Cards | `tabs/highlights/HighlightCard.svelte` | Poster, score (0 to 100), title, time range, the engine's reasons, and the actions below. |
| Range on the timeline | `state/rangeSelection.svelte.ts`, `timeline/rangeMap.ts` | The hovered or picked card's range, mapped through the main track's clips (so cuts and reordering are respected), drawn as an overlay over the lanes (`data-testid="range-overlay"`). |

**The asset** is the selected library card, or the open recording, as for the quick actions.

**Cards.** The poster is `GET /assets/{id}/frame` at the card's start (160 px wide, through the shared thumbnail loader: four
requests at a time, only the cards that are listed), shown 72 x 96 and cropped to the centre, which is what a 9:16 short will
show. Picking a card (click or Space) moves the playhead to where the range is on the timeline and keeps the range
drawn; hovering only draws the range. Up and Down move between cards. The ux-spec defines no accept or reject keys, so
there are none. Actions:

- **Make short** and **Add to timeline** call `POST /project/highlights` (one engine batch, `If-Match` with the project
  revision): a labelled clip at the end of the main track, cropped to 9:16 for a short, and the card becomes accepted. The
  new clip is selected and the playhead goes to it. A stale revision reloads the project and says so; a refusal (a locked
  lane) shows the engine's message and fix.
- **Accept** only marks the card (no timeline change). **Dismiss** hides it with an Undo in the toast; "Show N dismissed"
  lists them with Restore. **Adjust** edits the start and end (times like `4:10`, or use the playhead); "Use suggested
  range" resets. All three write the sidecar (`PUT /assets/{id}/highlight-reviews/{key}`, `If-Match` with the reviews
  revision, one retry on another writer's revision).
- The footer **Make a short from every highlight (N)**: N counts the suggestions nobody has acted on yet (not accepted, not
  dismissed), made in one batch.
- Header: **Re-run** runs Find highlights again; chips Stream, Gig and Lecture pick the engine's preset (re-reads the
  suggestions, no new analysis), **Keyword** asks the engine for a word in speech or on-screen text.

**States** (ux-spec): no recording ("No highlights yet. Run Find highlights."), nothing stored yet (the same sentence and a
*Find highlights* button), running (percent, message, Cancel: the same job as the Media tab), the job failed or could not
start (message, `Fix:`, Retry), the suggestions could not be read (message, `Fix:`, Try again), none found ("No highlight
stood out in this recording" with a fix) and every card dismissed.

**Known limits.** The preview shows a still at the playhead, not a playing clip, so a card "previews" through the
playhead and the range on the timeline. A card's title is the engine's `title_hint` (the first on-screen text or spoken line), else "Highlight N".
Captions are not clips: the captions are burned in at [export](#export) in the style chosen in the [Captions tab](#the-captions-tab).

## Export

The top bar's **Export** button (and the inspector's, and the `project.export` shortcut) opens `lib/export/ExportDialog.svelte`,
[ux-spec.md#export](ux-spec.md#export): the settings on the left, the render queue (`RenderQueue.svelte`) on the right.
It adds no engine capability: it is `POST /compose/export` ([export modes](render-queue.md#export-modes-segments-timeline-highlights-clips)),
and the rows are the `render` jobs of the [job queue](render-queue.md). State is `state/exports.svelte.ts`
(`ExportStore`), the pure part (what N is, the request, the estimate) is `export/plan.ts`.

| Choice | What is sent |
|---|---|
| **Each segment as its own file** | `mode: segments`, `only` = the numbers of the included main-track clips that are not highlight clips (`included` comes from `GET /project/timeline`). Files are named by label (`Song 2.mp4`). |
| **The whole timeline as one video** | `mode: timeline`: `<recording>.mp4`; every clip plays, whatever `included` says. |
| **Each highlight as a short** | A short is a labelled 9:16-cropped clip on the main track ([Highlights tab](#the-highlights-tab)), so this is `mode: segments` with `only` = the clips labelled `Short: ...` or `Highlight N`, preset `vertical-1080`, fit `crop`. A highlight that was only accepted (no clip made) has nothing to export. |
| Format | YouTube 1080p, Vertical 1080x1920, Square 1080, Draft 720p; segments also offer **Original quality, fastest** (a stream copy, no re-encode, so no fit and no captions). |
| If the shape differs | `fit`: Crop to fill or Letterbox. |
| Burn in captions | `captions: shorts`, burned in when the recording has a transcript; without one the file has none. |
| Save to | `output_dir`, a folder in the library; empty means `<recording>_export` beside the recording. There is no folder chooser. |
| Replace files that already exist | `overwrite`. |

**Start export (N)** counts the files the choice writes (segments, one, or the highlight clips), not the Highlights tab's footer
count. "Estimated time" is a rough rule of thumb per format (a stream copy is near instant, a 1080p render about a third of the
output's length, two at a time), not a measurement.

**Render queue.** One row per output file, newest batch first: Waiting, Rendering (bar and percent), Done ("Saved in <folder>"),
Cancelled or Failed (the engine's message, then **Fix:** and **Retry**). **Cancel** on a waiting or running row is the job
cancel (`POST /jobs/{id}/cancel`: a queued render never starts, a running one has ffmpeg terminated and its partial file
removed); **Cancel all** cancels each batch (`POST /compose/render-queue/{batch}/cancel`). One failed file never stops the rest.
**Retry** sends that one file again with `overwrite` on, and is offered only for rows this page started (the server keeps
no request to replay, so after a reload a failed row shows its fix but no Retry: start the export again). The "file exists"
failure replaces the engine's API-flag hint with "Tick Replace files that already exist or pick another folder".

Renders run on the server, so closing the dialog (or the tab) changes nothing: the top bar's Export button shows a badge with
the number of active renders and reopens the dialog on the queue. The first frame of the event stream lists only running jobs,
so the store also reads `GET /jobs?kind=render` on load and after a reconnect; finished and failed rows are therefore back
after a reload (the server forgets them when it restarts).

Differences from the spec: no "Open folder" (a browser cannot open one; the row says where the file went) and no folder
chooser; the style of the burned-in captions is fixed to Shorts.

## The timeline

`lib/timeline/` implements [ux-spec.md#timeline](ux-spec.md#timeline): lanes with headers, a ruler, the playhead, zoom,
selection, a filmstrip and waveform on the main track, and drag, trim and keyboard editing. It draws `project.timeline`
(`GET /project/timeline`) and holds no editing rule: every gesture ends in **one** call, `project.applyOps(ops)`
(`POST /project/ops`, [edit ops](edit-ops.md) with `If-Match`), and the engine says yes or no. Undo and redo (Ctrl/Cmd+Z, Ctrl/Cmd+Shift+Z or Ctrl+Y, and the toolbar buttons) call
`project.step('undo' | 'redo')`: the engine's history, a new revision, so the timeline, selection, playhead, preview and
playback follow it like an agent's edit; the buttons follow `project.history` (`can_undo`, `can_redo`). A stale revision reloads the project and shows "This project changed somewhere else, so your change was not
applied" (the same path as every edit); a refused edit (a locked lane, an overlap) shows the engine's message and fix.

| Piece | File | Notes |
|---|---|---|
| Mapping | `timeline/scale.ts` | Pure: `x = time * pxPerSecond - scrollLeft`, zoom around an anchor, limits (the whole timeline to 400 px/s), the log zoom slider, adaptive ruler ticks (0.05 s to 4 h spacing), `visibleSlice` (two binary searches). |
| Lanes | `timeline/lanes.ts` | Tracks to rows: overlay and text tracks (latest on top), Main · Video, Main · Audio, then audio tracks ("Music", or "Linked audio" when every clip on it is linked to a picture); a lane exists only with content, except the two main ones. The main audio lane lists only the clips whose sound is still part of the clip; a detached sound is on its own lane (SPL-199). `Lane.linked` marks the "Linked audio" lane: its clips take the rose `clip-linked` tone and its header shows a chain. Colours per kind are in [DESIGN.md](DESIGN.md#timeline). |
| Edits | `timeline/edits.ts`, `drag.svelte.ts` | Pointer maths to ops: `trim_clip` (clamped to the source, the shortest clip and, on a free track, the neighbours), `move_clip` (main track: the index among the clips by their middles), `place_clip` (free tracks: time and lane of its kind), `add_clip` for a dropped card. One commit on release; Escape cancels. |
| View | `state/timelineView.svelte.ts` | Zoom and scroll; starts fitted; Ctrl+wheel zooms around the pointer, `+` `-` around the playhead, Shift+Z fits, Shift+wheel scrolls. |
| Playhead | `state/playhead.svelte.ts` | Click or drag the ruler or the red head; the preview readout and still follow. The preview does not play yet. |
| Selection | `state/clipSelection.svelte.ts` | Click, Shift- or Ctrl-click adds, Escape clears; the inspector header names it ("Selected: Song 2, 4 min 12 s"). A click also picks the clips linked to the clip (the picture and its detached sound) while the toolbar's linked selection toggle is on; Alt-click picks one clip alone, and on the main track's picture or sound lane of a whole clip, that half. With the toggle off, trim, move, place, split and remove are sent with `linked: false`. |
| Picture and sound | `timeline/links.ts`, `sides.ts`, `actions.ts`, `ClipMenu.svelte` | SPL-199, SPL-200. The right-click menu offers Detach audio, Link, Unlink and Delete; Delete and Shift+Delete work on the selection. Delete on the audio half of a whole clip detaches it and removes the new sound in one batch; a picture picked without its sound goes alone on a free track, but on the main track (which keeps its clips back to back) the whole clip goes. The Audio tab of an audio-track clip has fades; a video clip's offers Detach audio. All of it is ops of [edit ops](edit-ops.md#linked-clips); the UI holds no rule. |
| Filmstrip | `timeline/thumbs.ts`, `state/thumbs.svelte.ts` | Frames from `GET /assets/{id}/frame` for the visible part of each clip only, on a time grid shared across zoom levels, 4 requests at a time, never the same URL twice; a tile that has not arrived is not drawn. |
| Waveform | `timeline/waveform.ts`, `state/waveforms.svelte.ts` | From `GET /assets/{id}/waveform` (the server decodes once, as a `waveform` job; "Preparing the waveform..." until then, from a 202 `preparing` answer, so the console stays free of 4xx). The finer of the two stored curves is drawn as columns for the visible part. |
| Waveform on audio lanes | `timeline/LaneView.svelte` | Drawn on the main track's audio lane and, over the clips, on Music lanes (SPL-89). Only the on-screen columns are computed, from the stored curves, so a 3 h recording costs the same as a short one (`waveform.test.ts`). |
| Audio-class bands | `state/classification.svelte.ts`, `timeline/bands.ts`, `ClassBands.svelte`, `ClassControl.svelte` | SPL-143. *Analyze audio* in the timeline toolbar runs the existing `POST /analyze` job (progress, real cancel); bands come from `GET /classification` (seconds of the recording, mapped through the clips, so they follow cuts, zoom and scroll) and sit in a strip under the waveform on the main audio lane. The legend lists the classes; *Sensitivity* sets the thresholds with `POST /classification/thresholds`, which re-derives the bands without running the model again. Needs the YAMNet model (`make model`); without it the job fails with the catalogue's message. |

**Performance.** Only the clips that touch the screen (plus 240 px) are elements, found with binary searches; ticks, tiles
and waveform columns are the visible ones; wheel zoom is coalesced to one update per frame. A 3 h project with 108 segments
has about 500 DOM nodes at any zoom, and a zoom sweep from the fit to the closest level and back keeps every frame under 34 ms.

**Keyboard** (lanes are listboxes of options with a roving tabindex, no `application` role): Left and Right move to the
previous and next clip and select it, Home and End to the first and last; **Alt+Left/Right** moves the clip (main track:
one position; other tracks: 0.1 s, or 1 s when zoomed far out); **Shift+Alt+Left/Right** trims the clip's end by the same
step, and with Ctrl also held its start. The result is spoken ("Moved Song 3 to position 4 of 109", "Trimmed Song 3, now
1 min 28 s long, starts at 0:04:32"). The ruler is a slider (arrows 1 s, Shift 10 s). The lane header's lock, hide (video
lanes other than the main one) and mute (audio lanes) buttons are `aria-pressed` toggles and change the track's flags
through `set_track_flags`.

**Split at the playhead** (`S`, Ctrl/Cmd+B, or the scissors button): `shell/TimelineRegion.svelte` sends one `split_clip`
op per target through `project.applyOps`, so a split is one edit and one revision. The targets (`splitTargets` in
`timeline/edits.ts`) are the selected clips the playhead is strictly inside, or with nothing selected the topmost clip
under it (lanes top to bottom: later overlay and title tracks, the main track, music); locked lanes are skipped. The
right-hand halves become the selection and the playhead stays. A playhead off every clip shows a warning toast; one
within 0.1 s of an edge is refused by the engine (`ops.clip.split_point`) and shown as any edit error.

**Snapping** (SPL-78): while a clip is trimmed, or moved on a free lane, its dragged edge (either edge when moving) is
pulled onto the nearest other clip edge, the playhead, the start of the timeline or a marker within 8 px, and a thin
teal guide line (`data-testid="snap-guide"`) shows what it snapped to. `timeline/snap.ts` holds the pull, `ClipDrag`
applies it (`snapPoints` dep), `Timeline.svelte` collects the points. The toolbar toggle (magnet button, status
"Snapping on" or "Snapping off") and `N` flip `state/snapping.svelte.ts`; holding Alt skips snapping for that drag.
Reordering on the magnetic main track is by position, so it does not snap.

**Several clips at once** (SPL-80). Shift- or Ctrl-click adds or removes a clip, Ctrl+A selects every clip on unlocked
lanes. Pressing a clip that is already part of the selection keeps it so the group can be dragged; a click that does not
travel narrows it to that clip. Dragging one selected clip moves them all by the same time (`groupPlaceOps` in
`timeline/edits.ts`: one `place_clip` per clip in one batch, so one revision and one undo; the earliest clip stops at 0
so the distances never change; the clips stay on their lanes; snapping tests every moved edge). A group moves only when
every selected clip is on a free, unlocked lane; with a main-track clip in the selection the dragged clip moves alone.
Alt+arrows nudge the group the same way. Ctrl+C keeps the selected clips in `state/clipboard.svelte.ts` (memory only);
Ctrl+V pastes them with the earliest at the playhead and the others at the same distances, on the tracks they came from
(`pasteOps`: an `add_clip` or `add_text_clip` with a new id, plus `set_clip_properties` and `set_keyframes` for what
differs from a fresh clip). Main-track clips are inserted at the playhead by position; on a free track the engine's
overlap rule applies, so a paste onto another clip is refused with the usual edit error and nothing is written. The pasted
clips become the selection. A track that is gone or locked is left out, with a notice.

**Not yet** (later cards): ripple, delete, box selection, dragging a cut
between two segments, double click to rename, a Captions lane (the model has no caption clips), and playback.

## The inspector

`lib/inspector/` and `lib/shell/InspectorRegion.svelte` implement [ux-spec.md#inspector](ux-spec.md#inspector): the
settings follow the timeline selection (`state/clipSelection.svelte.ts`). It holds no rule. Every control is one
[edit op](edit-ops.md) (`set_clip_properties`, `set_text_properties`) sent through `project.applyOps` (`If-Match`, the
shared 409 path; a refusal shows the engine's message and fix as a toast), and every value shown is read back from
`project.timeline`, so a reload, or an agent's change, shows the same state. No new engine op was needed for what is
listed as working below.

| Selection | Shows |
|---|---|
| Nothing | Project details (name, source file, length, canvas) and Export |
| One video clip | Tabs **Video**, **Audio**, **Speed**, **Crop**, **Captions** |
| An audio-lane clip | **Audio** only |
| A title | Text, size (% of the frame height), colour, position |
| Several clips of one kind | Only what is valid for all of them: **Audio**, and **Video** (scale, position, opacity) when all are video clips on overlay lanes; one batch, one revision |
| Titles mixed with media | A note to select one kind |

| Tab | Controls | Op field |
|---|---|---|
| Video | Canvas fit (Export setting, Crop to fill, Letterbox), scale, position X/Y, opacity, fade in and out, brightness, contrast, saturation, **Reset clip** | `fit`, `scale`, `x`, `y`, `opacity`, `fade_in`, `fade_out`, `brightness`, `contrast`, `saturation` |
| Audio | Volume in dB (field and slider, -40 to +12; the bottom is silence) and Mute | `gain` (linear: `10^(dB/20)`), `muted` |
| Crop | 9:16, 1:1, 16:9 (the largest centred crop of the source picture; the buttons need the asset's size), Full frame, and Left/Top/Width/Height in percent | `crop` (`{x,y,w,h}` or null) |
| Speed | Speed in x (0.25 to 4, field and slider) and Normal speed | `speed` |
| Captions | disabled, with a note | none: captions are not clips yet (SPL-118, E14) |

Things to know:

- **Main-track clips** honour scale, position and opacity too (SPL-122): the fitted picture is scaled and placed on a
  black frame of its own, so a join or crossfade still sees full frames. 100% scale at the centre, the default, is the
  plain fitted picture. On an overlay lane scale is a fraction of the frame width; on the main track, of the fitted picture.
- **Canvas fit** is per clip (`fit`: `default` follows the Export dialog's option, `crop` or `letterbox` override it). A
  main-track clip with its own fit is no longer listed in `canvas.needs_reframe`. "Reframe" (a chosen region) is the Crop tab.
- **Pick region** (dragging a box on the preview) needs the preview (E12); the Left/Top/Width/Height fields are the
  honest version until then. A region outside the frame is refused locally with a `Fix:` hint and nothing is sent.
- **Commit rules.** A number is committed on Enter or when the field loses focus, never per keystroke; an invalid
  value stays in the box with a `Fix:` hint and nothing is sent (the engine still checks every range). A slider
  commits when the value has settled for 350 ms, so holding an arrow key writes one revision.
- **Locked lanes** disable the controls with a note.
- **Keyframes** (SPL-85): a Keyframes tab for one selected media clip (sound only on an audio track; titles have none).
  Pick a property (position X and Y, scale, opacity, volume), then *Add keyframe at the playhead* (the value is what the
  curve has there), edit a keyframe's time (seconds into the clip) and value, remove one or all. Each change sends one
  `set_keyframes` op with the whole list of that property (`inspector/keyframes.ts` builds it; the engine checks the
  rules and interpolates linearly, so there are no Bezier handles). On the timeline each moment with a keyframe is a
  diamond on the clip (`ClipView`), merged across properties; dragging one retimes every property it carries in one
  batch, clamped between the neighbouring keyframes. Times are source seconds in the project, so trimming a clip never
  moves a keyframe against its picture. The preview and export render them with the engine's filter graph. A drag is one
  edit, so one undo step.

## Caching

Vite content-hashes everything under `/app/assets/`, so those files are served `public, max-age=31536000,
immutable`. `/app/index.html` (which names the hashes) and the redirects at `/` stay `no-store`.

## Packaging

The wheel and sdist must contain `split_video/editor/static_app/`: pip users have no Node. `uv_build` packs
gitignored files under the module root, so running `npm ci && npm run build` in `frontend/` before `uv build` is all
that is needed. Check it with `uv build --out-dir dist && python3 scripts/check_wheel_contents.py dist`. The
repository has no job that publishes the wheel or sdist yet (a `v*.*.*` tag only publishes the Docker image); the
job that does must run the build first, as the `frontend` CI job does.
