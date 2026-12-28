---
name: kbp-fancam-setting
description: Show or change the settings used by /kbp-fancam - output container, codec, bitrate, resolution, frame rate, how many seconds are kept before and after each song, and the fade-through-black transition length. Use when Kant types /kbp-fancam-setting, or asks to change the fancam bitrate, format, padding or transition.
---

# /kbp-fancam-setting - settings for /kbp-fancam

```
PY=/Users/kantra/.claude/skills/kbp-fancam/.venv/bin/python
F=/Users/kantra/.claude/skills/kbp-fancam/scripts/fancam.py
$PY $F settings show
$PY $F settings set key=value [key=value ...]
$PY $F settings reset
```

Stored in `/Users/kantra/.claude/skills/kbp-fancam/settings.json` (absent = all defaults).

| Key | Default | Values |
|---|---|---|
| container | mp4 | mp4, mov |
| video_codec | hevc | h264, hevc, prores (prores needs mov: set `video_codec=prores container=mov` in one call) |
| video_bitrate_mbps | 20 | number; ignored for prores |
| audio_bitrate_kbps | 320 | number up to 576 (AAC) |
| resolution | source | source, 1080p, 1440p, 2160p (short side; never upscales) |
| fps | source | source or a number |
| encoder | hardware | hardware (VideoToolbox), software |
| head_pad_seconds | 1.0 | seconds kept before each song starts |
| tail_pad_seconds | 3.0 | seconds kept after each song ends, before the cut to the next |
| transition_seconds | 1.0 | whole fade through black: half out, half in; 0 = hard cut |
| stabilize_percent | 15 | 0-100 smoothness; 0 = off (fastest). 15 keeps pans and removes shake; 40+ zooms in heavily (10-17%) |
| fade_in_at_start | true | true, false |
| fade_out_at_end | true | true, false |
| youtube_auto_upload | false | true = `/kbp-fancam` uploads the finished video to YouTube without being asked; false = only when Kant asks |
| youtube_privacy | private | private, unlisted, public: how an upload is published |

## Steps
1. No arguments: run `settings show`, print the table of current values, and ask what to change.
2. With arguments (for example "bitrate 30", "tail 5 seconds", "transition 0.5"): map them to keys, run `settings set`, then show the result. If a request does not map to one key unambiguously, ask.
3. `reset` only when Kant asks for defaults.
4. YouTube settings: "auto upload on/off" maps to `youtube_auto_upload`; "upload as public / unlisted / private" maps to `youtube_privacy`. When Kant sets `youtube_privacy=public`, say once that a video then goes live to subscribers with no check in between (a wrong cut or wrong song title included), and that private or unlisted keeps a look in Studio first. Then set it as asked. The sign-in itself (Google account, channel) is not a setting: it lives in `~/.config/kbp-fancam/` and is changed with `youtube.py auth` (see `/kbp-fancam` step 7).

Settings apply to the next render. A folder already rendered needs `/kbp-fancam` run again to pick them up; its `cuts.json` is reused, so no re-detect.

Only mp4 + hevc + hardware at source resolution has been run end to end. Say so when Kant switches to another combination, and check the first output with `ffprobe`.
