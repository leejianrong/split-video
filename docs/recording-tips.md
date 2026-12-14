# Recording tips (OBS and similar tools)

A better recording makes every later step work better. Each tip below says which feature it unlocks, and what is not built yet.
The settings are named as OBS Studio has them; other recorders have the same options under other names.

## Put each sound source on its own audio track

In OBS: Settings, Output, Recording, tick several "Audio Track" boxes, and in Edit, Advanced Audio Properties choose which tracks
each source (microphone, game, music, browser) goes to.

**Unlocks:** per-clip `audio_tracks`. The library lists every audio stream of a file (`list_assets`, `split-video library list
--json`: `audio_tracks` with `index`, `codec`, `channels`, `language`, `title`), and a clip can play only the tracks you pick, for
example the microphone without the game sound, instead of all of them mixed. Noise reduction (`denoise`), ducking and the loudness
target then work on what you chose. See [Noise reduction and audio tracks](compose.md#noise-reduction-and-audio-tracks). With a
single mixed track there is nothing to choose.

## Record the camera separately: not built yet

A webcam recorded as its own file does not unlock anything yet. There is no feature that takes a second camera file and lays
it over a screen recording in sync. What exists today is for a webcam that is **already in the picture** of the screen recording
(an OBS scene with the camera in a corner): `split-video overlay-region` finds its box and the 9:16 `stack_layout` puts the screen
above the camera for a vertical short (see [Webcam in a screen recording](compose.md)). If you want vertical shorts, keep the
camera in the scene.

## Record at 1080p or higher

**Unlocks:** sharper vertical shorts and readable on-screen text.

- A 9:16 short cut from a 16:9 recording is a crop of the middle: a 1920x1080 source gives a 608x1080 region, which the
  `vertical-1080` preset (1080x1920) scales up. A 720p source gives 405x720, scaled up much further and visibly soft.
- On-screen text search (`ocr`) and `get_frame` with `source: "original"` read the original file (OCR at 1280 px wide), so the
  text on screen has to be legible at that size. Use a large terminal and editor font; a 720p recording of a small font cannot be
  read by OCR.

Nothing else needs a high resolution: the editor works on proxies (at most 640 px wide), and a 4K source costs only disk space and
export time.

## MKV is fine; remux to MP4 for the editor's draft preview

OBS records to MKV by default because a crash does not lose the file. The tools read MKV: it scans, transcribes, analyses and
exports like any other file, and it keeps its audio tracks and chapters.

The one place it does not work is the editor's **draft preview**: while a preview chunk renders, the editor plays the original
file in the browser, and a browser cannot play MKV (or HEVC), so it shows a still with "Preparing preview" instead. There is no
remux in the app. When you are done recording, remux to MP4 without re-encoding: in OBS, File, Remux Recordings, or

```bash
ffmpeg -i recording.mkv -map 0 -c copy recording.mp4
```

Keep `-map 0`: without it ffmpeg copies only the first audio track and the others are gone. A remux is lossless and takes seconds.
Keep the MKV until you have checked the MP4.

## Drop markers while you record

If your recorder can write a chapter mark into the file at the press of a hotkey, use it at the moments you want to find again
("good take", "fix this", "start of the demo"). OBS has an insert-chapter-marker hotkey for the formats that can hold chapters (see
Settings, Hotkeys in your version).

**Unlocks:** markers. When a video first enters the library (`library scan`, `scan_library`, the editor's scan, or an upload), its
container chapters are read and added as named markers on the video's own timeline, at their time in the recording (a chapter without a
title is `Chapter N`). They appear as `markers` in `show_timeline` and the timeline view, with their place in the finished video, follow their
content through cuts, and never reach the export. A file with no chapters is left as it was, a file
already in the library is not read again (a marker you remove stays removed), and at most 500 chapters are imported.
To publish chapters instead, use [chapters](edit-ops.md) (`add_chapter`), which are different from markers.
