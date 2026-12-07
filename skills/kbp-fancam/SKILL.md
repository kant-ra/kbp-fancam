---
name: kbp-fancam
description: Cut a folder of concert clips into one fancam video for YouTube - trims each clip to its music, joins them A-Z with a fade through black, builds the thumbnail in the Mewyu cover template, and writes the song timestamps txt. Use when Kant types /kbp-fancam <folder>, or asks to cut, join or edit a fancam. Output settings are changed with /kbp-fancam-setting.
---

# /kbp-fancam <folder> - clips to one fancam, thumbnail and timestamps

Built 2026-12-05. PRD: `/Users/kantra/Documents/Claude/Projects/kbp/PRD.md`.

```
PY=/Users/kantra/.claude/skills/kbp-fancam/.venv/bin/python
S=/Users/kantra/.claude/skills/kbp-fancam/scripts
```

Everything is written to `<folder>/_fancam/`. Source clips are never modified, moved or deleted.

## Steps

### 1. List the clips
The argument is the folder. No argument: ask for it. Clips are the video files directly in the folder (mp4/mov/m4v/mts/mkv, not subfolders, not names starting with `.` or `_`), sorted A-Z. Show the numbered list with durations (`ffprobe`). If the folder holds files that look unrelated to the set, say so before going on.

### 2. Ask - always, before any editing
1. Who is this? (becomes the thumbnail title and the file name)
2. What event is this? (becomes the thumbnail subtitle and the file name)
3. The songs in each file, in order, against the numbered list from step 1.

Text is English only (the template font has no Thai glyphs). Do not guess song names.

Hashtags for the description: for Mewyu use `#MewyuNikkoNikko #Mewyu #NikkoNikko` without asking. For anyone else ask as a fourth question.

Each title in a file becomes its own piece of video. Anything between two pieces in the same file (talking, quiet) is cut out. So an intro Kant wants kept is listed as its own entry, for example `Overture` then the song. A quiet passage inside one song needs nothing: one title, one piece.

### 3. Detect the cuts
If `<folder>/_fancam/cuts.json` already exists and its song count per file matches the answers, reuse it (it may hold hand corrections) and say so. Otherwise:

```
$PY $S/fancam.py detect "<folder>" --songs-per-file 2,1,1,1
```

Takes about 6 s per clip. It writes `cuts.json`, `plots/<file>.png` and 10-second `preview/<file>_start.mp4` / `_end.mp4` clips with a red border flash at the cut.

Show the table (file, music start, music end, confidence) and carry straight on: Kant chose fully automatic. Name any `low` confidence file and its preview clips so he can check those after. The detector reads bass energy; it has never been checked on anything but the 2026-12-05 test clips, start marks are weaker than end marks, and it cannot tell a quiet passage from a gap between songs - that comes only from the song counts in step 2.

To correct a cut: edit the `songs` start/end (seconds from the start of that file) in `cuts.json`, then render again. Detection is not repeated. If detect is run again anyway, the old file is kept as `cuts.backup-<date>-<time>.json`.

A clip that is music from its first to its last second, or has no audio, is used whole and marked `low`. HDR clips (iPhone HLG / Dolby Vision) stop the render with a message; they are not supported.

### 4. Write job.json and render
`<folder>/_fancam/job.json`:

```
{"who": "...", "event": "...", "hashtags": "#MewyuNikkoNikko #Mewyu #NikkoNikko", "files": [{"file": "A.MP4", "songs": ["Overture", "Song 1"]}, {"file": "B.MP4", "songs": ["Song 2"]}]}
```

Files in the same order as `cuts.json`, one title per song entry. `hashtags` is optional (default `#<who without spaces>`).

`timestamps.txt` is the YouTube description, in Kant's layout (set 2026-12-05):

```
[Fancam] <who> - Full Stage @ <event>

0:00    Overture
0:20    Kampai
12:02    Someone

#MewyuNikkoNikko #Mewyu #NikkoNikko
```

```
$PY $S/fancam.py render "<folder>" --dry-run     # check the plan first
$PY $S/fancam.py render "<folder>"                # run in the background
```

Stabilization is on by default (`stabilize_percent` 15; 0 = off). It analyses each segment first (about 50 fps, cached in `_fancam/stab/`, roughly 65 MB per 3 minutes of video), then smooths camera shake and zooms in a few percent to hide the moving edges (3.5-5% at 15% on the test clips; 10-17% at 40%). Cuts, fades, sound and timestamps are not changed by it. It needs `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`; without it the render stops with a message.

Speed: without stabilization, 4K 50 fps HEVC on the M4 runs a little slower than real time (19 min of video took 17 min). With stabilization the transform is single-threaded: measured 2026-12-07 on the Test folder: 19 min of 4K 50 fps took 47 min with the analysis already cached (about 2.4x the video's length, while another ffmpeg job was running). The analysis of a new folder is extra and has not been timed on a full run (about 50 fps expected, so roughly 1x the video's length more). Tell Kant the expected time before starting. Run it in the background and do step 5 while it encodes. Progress is on stderr as `render NN%`.

Outputs: `<who> - <event>.mp4`, `timestamps.txt`, `render.json`. Nothing is overwritten: a second render writes `... (2).mp4` with its own `timestamps (2).txt` and `render (2).json`. Report the files of the render just made, not the first ones.

### 5. Thumbnail
```
$PY $S/thumbnail.py candidates "<folder>"         # about 45 s for four clips
```

Open `<folder>/_fancam/thumb_candidates.jpg` (`open`) - 12 numbered frames already cropped 16:9 - and ask Kant to pick a number. Look at the sheet first and point out closed eyes, profiles and frames with a second person; the scoring does not catch them.

```
$PY $S/thumbnail.py build "<folder>" --pick 3 --title "<who>" --subtitle "<event>"
```

Writes `thumbnail.jpg` (1920x1080, under 2 MB). Open it. Adjustments: `--shift-y px` (positive moves the picture down), `--zoom 1.2` (tighter; also allows `--shift-x`), `--grade off`, `--image path` to use any still instead of a candidate. Long titles shrink to fit the frame.

### 6. Report
When the render finishes: check with `ffprobe` that the duration matches `render.json`, then give Kant the paths of the video, `thumbnail.jpg` and `timestamps.txt`, and paste the timestamps. Do not upload anything.

## Notes
- Trim padding, transition length, format and bitrate come from settings (`/kbp-fancam-setting`), applied at render time, so changing them needs a re-render but not a re-detect.
- Timestamps are each song's first frame in the output. YouTube shows chapters only when the first is 00:00, there are at least three, and each is 10 s or longer.
- Run end to end on real footage: mp4 + hevc + hardware at source resolution only. Other codecs, mov, software encoders, mixed frame rates, phone (variable frame rate) clips and clips without audio were checked on small synthetic clips, not on real footage.
- The wider upper-body thumbnail look of the PSD is not built (needs paid outpainting).
