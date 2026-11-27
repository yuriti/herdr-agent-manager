#!/usr/bin/env bash
# Fails (exit 1) if the working tree contains secrets or personal words.
# Usage: scripts/check-private.sh [dir]   (default: the repo root)
# Uses gitleaks when installed, else a grep fallback for common secret shapes.
# Personal words are case-insensitive ("yuriti", the public account, is allowed); edit WORDS below, or set PRIVATE_WORDS="a|b|c".
set -u
ROOT="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
SELF="scripts/check-private.sh"
WORDS='yuri([^t]|$)|smtv|limex|streammoment|changesandbox|/Users/|hannyfeo'
[ -n "${PRIVATE_WORDS:-}" ] && WORDS="$WORDS|$PRIVATE_WORDS"
fail=0

cd "$ROOT" || exit 2

echo "== secrets"
if command -v gitleaks >/dev/null 2>&1; then
  gitleaks detect --no-git --source . --redact --no-banner || fail=1
else
  echo "(gitleaks not installed, using grep fallback)"
  SECRET_RE='AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|(api[_-]?key|secret|token|password)["'"'"' ]*[:=]["'"'"' ]*[A-Za-z0-9/+_-]{16,}'
  if grep -rInE --exclude-dir=.git --exclude-dir=node_modules --exclude="$(basename $SELF)" -e "$SECRET_RE" . ; then fail=1; fi
fi

echo "== personal words ($WORDS)"
# The script itself lists the words, so it is excluded; .git and dependencies are skipped.
if grep -rIniE --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=__pycache__ \
     --exclude=check-private.sh --exclude=config.json --exclude=.DS_Store -e "$WORDS" . ; then fail=1; fi

echo "== ignored local files that must not be tracked"
for f in config.json .env gpui-kit.d.ts herdr.d.ts jsconfig.json; do
  if git ls-files --error-unmatch "$f" >/dev/null 2>&1; then echo "tracked: $f"; fail=1; fi
done

if [ "$fail" -ne 0 ]; then echo "FAIL: private data found"; exit 1; fi
echo "OK: clean"
