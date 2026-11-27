#!/usr/bin/env bash
# Links the Herdr mods from this checkout into ~/.config/herdr-app/mods/.
# Usage: ./install.sh
#
# Links only: nothing is copied. A real folder (not a symlink) already at the
# target is never overwritten; the script says what to do and skips it.
# If herdr-app is on PATH, it runs `herdr-app check` on each linked mod.
# Note: the Python core reads and writes agent configs only when you use the
# Agent Manager inside Herdr; this script does not change any agent config.

ROOT="$(cd "$(dirname "$0")" && pwd)"
MODS_DIR="$HOME/.config/herdr-app/mods"
MODS="agent-manager agent-active agent-sessions"
status=0
linked=""

if ! mkdir -p "$MODS_DIR"; then
  echo "error: cannot create $MODS_DIR" >&2
  exit 1
fi

for mod in $MODS; do
  src="$ROOT/mods/$mod"
  dst="$MODS_DIR/$mod"

  if [ ! -d "$src" ]; then
    echo "error: missing source folder $src" >&2
    status=1
    continue
  fi

  if [ -L "$dst" ]; then
    old="$(readlink "$dst")"
    if ln -sfn "$src" "$dst"; then
      echo "updated link: $dst -> $src (was -> $old)"
      linked="$linked $dst"
    else
      echo "error: could not update link $dst" >&2
      status=1
    fi
  elif [ -e "$dst" ]; then
    echo "SKIPPED $mod: $dst already exists and is not a symlink (an installed copy?)." >&2
    echo "  To use this checkout, move the existing folder away and run this script again:" >&2
    echo "    mv \"$dst\" \"$dst.bak\" && \"$ROOT/install.sh\"" >&2
    status=1
  else
    if ln -s "$src" "$dst"; then
      echo "linked: $dst -> $src"
      linked="$linked $dst"
    else
      echo "error: could not create link $dst" >&2
      status=1
    fi
  fi
done

if command -v herdr-app >/dev/null 2>&1; then
  for dst in $linked; do
    echo "== herdr-app check $dst"
    herdr-app check "$dst" || status=1
  done
else
  echo "herdr-app is not on PATH, so the checks were skipped."
  echo "Install Herdr, then run for each mod:  herdr-app check $MODS_DIR/<mod>"
fi

if [ "$status" -eq 0 ]; then
  echo "Done. Open Herdr and run \"Agent Manager\" from the command palette (cmd+shift+P)."
else
  echo "Finished with problems (see messages above)." >&2
fi
exit "$status"
