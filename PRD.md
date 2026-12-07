# PRD - kbp-fancam skill

Status: v1.0, open questions answered by Kant 2026-12-05. Built and test-rendered 2026-12-05; independent code review pending.

## 1. Problem

Turning a folder of concert clips into one uploadable fancam is manual every time: trim the dead air before and after each song, join the clips with a transition, export, build the YouTube thumbnail from the Affinity template, and type out the song timestamps.

## 2. Success criteria

- `/kbp-fancam <folder>` produces, with no editing app opened: one joined video, one 1920x1080 thumbnail, one timestamps txt.
- Song start/end cuts land within about 1 second of where Kant would cut by hand on the four test clips (4T8A0040-0043). Kant judges this by listening; it cannot be verified by the agent.
- Timestamps in the txt match the rendered video to the second.
- Changing format, bitrate, padding or transition length is one `/kbp-fancam-setting` call, and it sticks.
- Source files are never modified, moved or deleted.

## 3. Scope

### In

**`/kbp-fancam <folder>`**

1. Lists the video files in the folder (not subfolders), sorted A-Z by name.
2. Asks before doing anything else:
   1. Who is this?
   2. What event is this?
   3. The songs, grouped per file (the skill shows the file list; Kant gives the songs in each file, in order).
3. Detects music start and end in each clip, fully automatically, and song changes inside a clip when a file holds more than one song (the song count per file from step 2 tells it how many boundaries to find).
4. Trims each clip to `music start - head_pad` .. `music end + tail_pad`.
5. Joins the clips with a fade through black (video and audio together) of `transition_seconds` between clips.
6. Renders with the saved output settings.
7. Extracts candidate thumbnail frames (sharp, face visible), shows them, Kant picks one, and the skill builds the thumbnail in the template layout.
8. Writes everything to `<folder>/_fancam/`:
   - `<who> - <event>.mp4` (or the configured container)
   - `thumbnail.jpg` (1920x1080, under YouTube's 2 MB limit)
   - `timestamps.txt` (who, event, then `MM:SS Song` lines, first line at 00:00)
   - `cuts.json` (the detected in/out point of every clip and song)

**`/kbp-fancam-setting`** shows current settings and changes them. Stored in `~/.claude/skills/kbp-fancam/settings.json`.

| Setting | Default | Notes |
|---|---|---|
| container | mp4 | mp4 / mov |
| video codec | hevc | h264 / hevc / prores |
| video bitrate | 20 Mb/s | Kant's choice 2026-12-05. Source is 116 Mb/s 4K50; YouTube suggests 53-68 for 4K high frame rate, so fast movement may look soft |
| audio | AAC 320 kb/s | |
| resolution | same as source | or 1080p |
| frame rate | same as source | |
| encoder | hardware (VideoToolbox) | software = slower, slightly better per bit |
| head_pad | 1.0 s | kept before the music starts |
| tail_pad | 3.0 s | kept after the song ends, before cutting to the next |
| transition_seconds | 1.0 s | total: half fade out, half fade in |
| fade in at start / out at end | on | same half duration |

### Out (v1)

- Uploading to YouTube. The skill stops at files on disk.
- Colour grading, stabilising, reframing, subtitles, audio loudness normalising.
- Removing MC talk between two songs inside one file (the clip is only trimmed at its head and tail).
- Editing the PSD itself. Affinity has no command-line scripting, so the thumbnail is redrawn from the template's measurements, not rendered through Affinity.
- Any transition other than fade through black.

## 4. Constraints and facts found

- Test clips: H.264 3840x2160 with 90 degree rotation (plays portrait 2160x3840), 50 fps, 8-bit SDR bt709 full range, 116 Mb/s, AAC stereo 48 kHz. All four identical in format. 16 min 53 s total, 14.9 GB.
- Machine: Apple M4; ffmpeg 8.1.1 with VideoToolbox, x264, x265, ProRes, and the fade / silencedetect filters.
- Template `Mewyu Fancam Cover.psd`: 1920x1080; photo fills the canvas; lavender rounded frame inset 46 px; title in Chalkboard 150 px light purple with white and dark-grey outline; subtitle Chalkboard 75 px; brightness/contrast and colour-balance adjustments on the photo. Chalkboard is installed. Chalkboard has no Thai glyphs.
- Tools: ffmpeg + Python (Pillow, numpy) in a private venv inside the skill folder. Nothing installed globally.

## 5. Decisions taken (and their cost)

- **Fully automatic trim (Kant's choice).** Concert audio has crowd noise and talking, so detection will sometimes be wrong, and a wrong cut means a re-render of several minutes. Mitigation: `cuts.json` is written before rendering and can be corrected by hand; `/kbp-fancam <folder>` with an existing `cuts.json` reuses it instead of detecting again.
- **Detection method.** Music through a PA has sustained bass and a steady beat; crowd and speech do not. The detector looks for sustained low-frequency energy, not plain loudness. To be proven on the four test clips before anything else is built.
- **Songs given per file.** Knowing how many songs are in each file makes in-file song boundaries far more reliable than guessing the count.
- **Thumbnail is redrawn, not PSD-driven.** The backdrop in the PSD (blue stage, generative fill) belongs to that one photo. The earlier finished cover (`Mewyu Fancam Cover.jpg`) is simply a 16:9 crop of a frame behind the same frame and text, so v1 does that: 16:9 crop around the face, template grade, frame, title, subtitle.
- **Thumbnail text.** Title = answer to "who", subtitle = answer to "event" (matches both existing covers).
- **Location.** Skills in `~/.claude/skills/kbp-fancam/` and `~/.claude/skills/kbp-fancam-setting/` so they work from any folder. This PRD stays in `Projects/kbp/`.

## 6. Plan

1. Detector prototype on the four test clips: energy plots with the detected marks plus 10-second preview clips around every cut. Kant listens and accepts or rejects. Gate: nothing else is built until this passes.
2. Render pipeline (trim, fade through black, encode, timestamps) and settings file.
3. Thumbnail generator, compared side by side with the existing cover.
4. The two SKILL.md files; full run on the test clips; independent review of the render and timestamp maths.

## 7. Answers (Kant, 2026-12-05)

- Thumbnail: tight 16:9 crop of the frame is the default. A wider upper-body look is also acceptable; not built in v1 because it needs paid outpainting.
- Text is English only. No Thai fallback font.
- Defaults: mp4, H.265 at 20 Mb/s, same resolution and frame rate as source; pads and transition as in the table.
- Test folder: `/Users/kantra/Movies/Videos/Fancam/Test/` holds 4T8A0040-0043.

## 8. Changes after sign-off (2026-12-05)

- Gaps inside a file are now cut. Each title Kant lists for a file is its own segment; the stretch between two segments of the same file is removed and replaced by the fade through black. Reason: clip 0040 opens with an overture, then 19 s of quiet, then the song; Kant wants the overture kept and the quiet cut. This replaces the "Out (v1)" line about MC talk between songs.
- A quiet passage inside one song is kept (one title, one segment). Confirmed by Kant on clips 0041 and 0042.
- The render and thumbnail were built in parallel with Kant's listening check instead of after it; both only consume cuts.json.
- Detector accepted by Kant by ear on the four test clips (start marks "okay").
- Test render: 5 segments, 980.82 s, HEVC 20 Mb/s 2160x3840 50 fps, 14 min wall time.
