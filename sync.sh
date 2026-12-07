#!/bin/sh
# Copy the live skills from ~/.claude/skills into this repo (run before committing),
# or with "install" copy them from this repo into ~/.claude/skills.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
LIVE="$HOME/.claude/skills"
EX="--exclude .venv --exclude settings.json --exclude __pycache__ --exclude .DS_Store"
if [ "$1" = "install" ]; then
  for s in kbp-fancam kbp-fancam-setting; do rsync -a $EX "$HERE/skills/$s/" "$LIVE/$s/"; done
  [ -d "$LIVE/kbp-fancam/.venv" ] || python3 -m venv "$LIVE/kbp-fancam/.venv"
  "$LIVE/kbp-fancam/.venv/bin/pip" install -q -r "$HERE/requirements.txt"
  echo "installed to $LIVE"
else
  for s in kbp-fancam kbp-fancam-setting; do rsync -a --delete $EX "$LIVE/$s/" "$HERE/skills/$s/"; done
  "$LIVE/kbp-fancam/.venv/bin/pip" freeze > "$HERE/requirements.txt"
  echo "copied live skills into $HERE/skills"
fi
