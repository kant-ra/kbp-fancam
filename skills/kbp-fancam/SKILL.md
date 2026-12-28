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

Kant shoots one song per file (decided 2026-12-14). When a file holds more than one song he says so. For every song after the first in a file, get its rough start time in that file (for example "Because It's You starts at 0:13"). If he lists two or more songs for a file without times, ask for them before detecting. Never guess a boundary inside a file.

### 3. Detect the cuts
If `<folder>/_fancam/cuts.json` already exists and its song count per file matches the answers, reuse it (it may hold hand corrections) and say so. Otherwise:

```
$PY $S/fancam.py detect "<folder>" --songs-per-file 2,1,1,1
```

Takes about 6 s per clip. It writes `cuts.json`, `plots/<file>.png` and 10-second `preview/<file>_start.mp4` / `_end.mp4` clips with a red border flash at the cut.

Show the table (file, music start, music end, confidence). Name any `low` confidence file and its preview clips so he can check those after. The detector reads bass energy; it has never been checked on anything but the 2026-12-05 test clips, start marks are weaker than end marks, and it cannot tell a quiet passage from a gap between songs.

**One song per file:** carry straight on, fully automatic.

**A file with two or more songs:** the detector's split inside that file is not trusted. On 2026-12-13 (Mewyu, Perhaps Someday I'll) it cut Because It's You at a soft 11 s passage (16-17 dB down) and missed the real 3.5 s gap at 0:13, because the soft passages inside the song were longer and deeper than the real gap. So:
1. Set each split in `cuts.json` from Kant's start time T: the next song's `start` = T, the previous song's `end` = T - head_pad_seconds - tail_pad_seconds, so the two pieces meet with nothing repeated or lost.
2. Never cut a quiet stretch inside a song. Only the boundaries Kant names split a file. `internal_gaps` stay as part of the music.
3. Run `render --dry-run`, show each song's start time in the output video, and wait for Kant's OK before the real render.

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
When the render finishes: check with `ffprobe` that the duration matches `render.json`, then give Kant the paths of the video, `thumbnail.jpg` and `timestamps.txt`, and paste the timestamps. Then upload (step 7) if the setting `youtube_auto_upload` is true or Kant asked for it in that conversation; otherwise do not upload.

### 7. Upload - when `youtube_auto_upload` is true, or when Kant asks
Added 2026-12-27. Uploads go through the YouTube Data API to one channel only: the one in `~/.config/kbp-fancam/channel.json` (Kant's fancam channel). A sign-in to any other channel is discarded by the script. Never use another project's YouTube credentials.

```
$PY $S/youtube.py whoami                          # which channel the saved sign-in uploads to
$PY $S/youtube.py upload "<folder>" --dry-run     # show title, description, privacy
$PY $S/youtube.py upload "<folder>"               # run in the background; private by default
```

Check the setting with `$PY $S/fancam.py settings show` (`youtube_auto_upload`, `youtube_privacy`; changed with `/kbp-fancam-setting`). With auto upload on, upload without asking, but only after all of these: the render finished and its duration matches `render.json`, `thumbnail.jpg` has been built from Kant's pick, and nothing is waiting on Kant (a hand-changed cut he has not confirmed, a dry-run OK for a multi-song file, a `low` confidence file with `youtube_privacy` public). If one of those is open, hold the upload and say why.

It uploads the newest render with the timestamps file as the description (first line = title), sets `thumbnail.jpg`, category Music, not made for kids, and writes `_fancam/upload.json`. Privacy comes from the `youtube_privacy` setting; pass `--privacy` only when Kant asks for something different for that one video. It refuses to upload the same render twice without `--again`. Give Kant the Studio link from the output.

Sign-in: `~/.config/kbp-fancam/` holds `client_secret.json`, `token.json` and `channel.json` (never in the repo). The Google app is in Testing mode, so the sign-in expires every 7 days. When upload says the sign-in expired, run `$PY $S/youtube.py auth` in the background and ask Kant to approve in the browser; the `note` in `channel.json` says which entry to pick in Google's account list. Publishing the app (no weekly expiry) needs a home page and privacy policy URL, not set up.

## Notes
- Trim padding, transition length, format and bitrate come from settings (`/kbp-fancam-setting`), applied at render time, so changing them needs a re-render but not a re-detect.
- Timestamps are each song's first frame in the output. YouTube shows chapters only when the first is 00:00, there are at least three, and each is 10 s or longer.
- Run end to end on real footage: mp4 + hevc + hardware at source resolution only. Other codecs, mov, software encoders, mixed frame rates, phone (variable frame rate) clips and clips without audio were checked on small synthetic clips, not on real footage.
- The wider upper-body thumbnail look of the PSD is not built (needs paid outpainting).
