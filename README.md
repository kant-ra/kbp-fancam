# kbp-fancam

Two [Claude Code](https://claude.com/claude-code) skills that turn a folder of concert clips into one fancam ready for YouTube.

- `/kbp-fancam <folder>` trims each clip to its music, joins the clips A-Z with a fade through black (picture and sound), stabilizes the picture, builds the thumbnail, and writes the description with song timestamps.
- `/kbp-fancam-setting` shows or changes the output format, bitrate, padding, transition length and stabilizer strength.

Source clips are never changed, moved or deleted. Everything is written to `<folder>/_fancam/`.

## What you need

- macOS on Apple Silicon (the hardware encoder and the face detection are Apple's)
- Claude Code
- `ffmpeg` and, for the stabilizer, Homebrew `ffmpeg-full` at `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`
- Python 3

```
brew install ffmpeg ffmpeg-full
```

`ffmpeg-full` is keg-only, so it sits next to the normal `ffmpeg` without replacing it. Installing it can upgrade shared libraries such as x265; if your normal `ffmpeg` stops starting afterwards, run `brew upgrade ffmpeg`.

## Install

```
git clone https://github.com/kant-ra/kbp-fancam.git
cd kbp-fancam
./sync.sh install
```

This copies the two skills to `~/.claude/skills/` and builds a private Python environment in `~/.claude/skills/kbp-fancam/.venv`.

Two things to know:

- The `SKILL.md` files use absolute paths under `/Users/kantra/`. On another Mac, replace that with your own home folder in both files after installing.
- `./sync.sh install` has not been tested on a second machine.

Restart Claude Code so it picks up the skills.

## Use

### 1. Put the clips in one folder

One folder, video files directly in it (mp4, mov, m4v, mts, mkv). They are joined in A-Z order of file name, so camera numbering (`4T8A0040.MP4`, `4T8A0041.MP4`, ...) works as it is. Subfolders and files starting with `.` or `_` are ignored.

### 2. Run the skill

In Claude Code:

```
/kbp-fancam /path/to/folder
```

Claude lists the clips with their lengths, then asks three things before it edits anything:

1. Who is this? Used for the thumbnail title, the video file name and the description.
2. What event is this? Used for the thumbnail subtitle, the file name and the description.
3. The songs in each file, in order.

For anyone other than Mewyu it also asks for the hashtags.

Answer in English; the thumbnail font has no Thai letters.

**How to list songs.** Every title you give becomes its own piece of video, and whatever lies between two pieces of the same file (talking, silence) is cut out.

- One song in a file: give one title.
- Two songs in a file: give two titles; the gap between them is removed.
- An intro you want to keep: list it as its own title, for example `Overture` then the song.
- A quiet passage inside one song: nothing to do, one title keeps it whole.

Example answer:

```
1. Mewyu Nikko Nikko
2. IC45 Birthday Stage 2026
3. file 1: Overture, Kampai / file 2: Because it's you / file 3: Safezone
```

### 3. Cuts are found automatically

The skill listens for the bass of the music to find where each song starts and ends, then shows a table with a confidence mark per clip. For each cut it also writes a 10-second preview clip (`_fancam/preview/`) with a red flash at the cut, and a plot (`_fancam/plots/`).

If a cut is wrong, open `_fancam/cuts.json`, change that song's `start` or `end` (seconds from the start of its file), and run `/kbp-fancam` on the folder again. The corrected file is reused; detection is not repeated.

### 4. Render

The video is rendered in the background. Before it starts Claude shows the plan: every piece with its in and out point, the total length and the timestamps.

Measured on an M4 with 19 minutes of 4K 50 fps footage:

| | Time |
|---|---|
| Stabilizer off | 17 min |
| Stabilizer at 15%, motion analysis already done | 47 min |
| Motion analysis of a new folder | extra, about the length of the video (not timed on a full run) |

### 5. Pick the thumbnail

While the video renders, Claude opens a sheet of 12 numbered frames, already cropped 16:9. Give the number you want. The thumbnail is then built with the frame, title and subtitle, 1920x1080 and under YouTube's 2 MB limit.

You can ask for adjustments in plain words: move the picture up or down, zoom in, turn the colour grade off, or use your own still image instead.

### 6. What you get

In `<folder>/_fancam/`:

| File | What it is |
|---|---|
| `<who> - <event>.mp4` | the finished video |
| `thumbnail.jpg` | the YouTube thumbnail |
| `timestamps.txt` | the YouTube description, ready to paste |
| `cuts.json` | the cut points, editable |
| `render.json` | exactly what was rendered and with which settings |

`timestamps.txt` looks like this:

```
[Fancam] Mewyu Nikko Nikko - Full Stage @ IC45 Birthday Stage 2026

0:00    Overture
0:20    Kampai
4:19    Because it's you
8:04    Safezone

#MewyuNikkoNikko #Mewyu #NikkoNikko
```

Nothing is overwritten. Rendering the same folder again writes `... (2).mp4`, `timestamps (2).txt` and `render (2).json`. Nothing is uploaded unless you ask for it.

### 7. Upload to YouTube (optional)

Ask Claude to upload the video, or turn on the `youtube_auto_upload` setting to have every finished video uploaded. It goes to your channel as private (or whatever `youtube_privacy` says), with the timestamps as the description and `thumbnail.jpg` as the thumbnail. You set it public yourself in YouTube Studio.

One-time setup, on the Google account that owns the channel:

1. In Google Cloud, create a project and enable **YouTube Data API v3**.
2. Under Google Auth Platform, fill in the app name and emails, choose **External**, and add your own account as a test user.
3. Create an OAuth client of type **Desktop app**, download its JSON, and save it as `~/.config/kbp-fancam/client_secret.json`.
4. Run the sign-in and approve it in the browser. If the account has several channels, pick the one to upload to:

```
~/.claude/skills/kbp-fancam/.venv/bin/python ~/.claude/skills/kbp-fancam/scripts/youtube.py auth
```

The first sign-in locks uploads to that channel. A later sign-in to a different channel is thrown away and nothing is uploaded. While the Google app is in Testing mode the sign-in expires every 7 days, so you approve again in any week you upload.

The client file, the sign-in token and the channel lock live in `~/.config/kbp-fancam/`, outside this repo. Never commit them.

## Settings

```
/kbp-fancam-setting                  show the current settings
/kbp-fancam-setting bitrate 30
/kbp-fancam-setting tail 5 seconds
/kbp-fancam-setting transition 0.5
/kbp-fancam-setting stabilizer 0
/kbp-fancam-setting auto upload on
/kbp-fancam-setting upload as unlisted
```

| Setting | Default | Meaning |
|---|---|---|
| container | mp4 | mp4 or mov |
| video_codec | hevc | h264, hevc or prores (prores needs mov) |
| video_bitrate_mbps | 20 | ignored for prores |
| audio_bitrate_kbps | 320 | AAC, up to 576 |
| resolution | source | source, 1080p, 1440p or 2160p; never upscales |
| fps | source | source or a number |
| encoder | hardware | hardware (VideoToolbox) or software |
| head_pad_seconds | 1.0 | seconds kept before each song starts |
| tail_pad_seconds | 3.0 | seconds kept after each song ends |
| transition_seconds | 1.0 | whole fade through black, half out and half in; 0 is a hard cut |
| stabilize_percent | 15 | 0 to 100; 0 is off and fastest |
| fade_in_at_start | true | fade in at the very start |
| fade_out_at_end | true | fade out at the very end |
| youtube_auto_upload | false | true uploads the finished video to YouTube without being asked (needs the setup in step 7) |
| youtube_privacy | private | private, unlisted or public: how an upload is published |

Settings apply to the next render. A folder that was already rendered needs `/kbp-fancam` run again; its cuts are reused.

**About the stabilizer.** It smooths shake and zooms in slightly to hide the moving edges. At 15% the zoom was 3.5 to 5% on the test clips and pans are kept. At 40% the zoom was 10 to 17%, which crops a lot.

## Limits

- The cut detection has only been checked on one set of clips (one venue, one camera). Start marks are less reliable than end marks. It cannot tell a quiet passage from a gap between songs; that comes from how many titles you give per file.
- Only mp4 + HEVC + hardware encoder at source resolution has been run on real footage. Other codecs, mov, the software encoder, mixed frame rates and phone clips were checked on short synthetic clips only.
- HDR clips (iPhone HLG, Dolby Vision) are refused.
- The thumbnail layout, colours and font are redrawn from one specific cover template (lavender frame, Chalkboard font). For a different look, change the constants at the top of `scripts/thumbnail.py`.

## Repo layout

- `skills/kbp-fancam/` - `SKILL.md`, `scripts/fancam.py` (detect, settings, render), `scripts/thumbnail.py`
- `skills/kbp-fancam-setting/` - `SKILL.md`
- `PRD.md` - requirements and decisions
- `requirements.txt` - Python packages of the skill's environment
- `sync.sh` - `./sync.sh` copies the live skills from `~/.claude/skills/` into this repo; `./sync.sh install` does the reverse and builds the environment

## License

MIT, see `LICENSE`.
