# kbp-fancam

Two Claude Code skills for cutting concert fancams.

- `/kbp-fancam <folder>` - trims each clip to its music, joins the clips A-Z with a fade through black (picture and sound), stabilizes, builds the YouTube thumbnail and writes the description with song timestamps. Everything goes to `<folder>/_fancam/`; source clips are never changed.
- `/kbp-fancam-setting` - output format, bitrate, padding seconds, transition length, stabilizer strength.

## Layout

- `skills/kbp-fancam/` - SKILL.md and `scripts/fancam.py`, `scripts/thumbnail.py`
- `skills/kbp-fancam-setting/` - SKILL.md
- `PRD.md` - requirements and decisions
- `requirements.txt` - Python packages of the skill's private venv
- `sync.sh` - the live copies are in `~/.claude/skills/`. `./sync.sh` copies them into this repo before a commit; `./sync.sh install` copies the repo into `~/.claude/skills/` and builds the venv.

## Needs

macOS on Apple Silicon, `ffmpeg`, and Homebrew `ffmpeg-full` (for the stabilizer, libvidstab) at `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`. The thumbnail uses the Chalkboard font and Apple Vision face detection. Paths in the SKILL.md files are absolute for Kant's Mac.
