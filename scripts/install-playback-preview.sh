#!/usr/bin/env bash
# Deploy only the playback-preview changes to a dirty e16de64 installation.
# Run from the installed Nomad checkout after git fetch.
set -Eeuo pipefail
cd "$(git rev-parse --show-toplevel)"
root="$PWD"
base=e16de643b3cdfaf2faed90980e81b5ea5fc4f5f1
ref="${1:-FETCH_HEAD}"
commit="$(git rev-parse "$ref^{commit}")"
test "$(git rev-parse HEAD)" = "$base" || { echo "Unexpected installed commit; no files changed"; exit 1; }
git merge-base --is-ancestor "$base" "$commit"
test -x "$root/venv/bin/python"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
git archive "$commit" | tar -xf - -C "$stage"
mapfile -t files < <(git diff --name-only "$base" "$commit" -- app tests scripts/playback-selftest.py)
test "${#files[@]}" -gt 0
printf 'Preview %s\nChanged files:\n' "$commit"
printf '%s\n' "${files[@]}"
(
    cd "$stage"
    export ALLOW_INSECURE_DEFAULT=true
    "$root/venv/bin/python" -m compileall -q app tests scripts/playback-selftest.py
    if command -v node >/dev/null; then
        node --check app/static/js/playback-core.js
        node --check app/static/js/replacement-control.js
        node --check app/static/js/plex-preview.js
        node --check app/static/js/plex-library.js
    else
        echo "Node unavailable; JavaScript syntax check skipped"
    fi
    if "$root/venv/bin/python" -c 'import pytest' 2>/dev/null; then
        "$root/venv/bin/python" -m pytest -q tests/test_playback_hardware.py tests/test_playback_runtime.py tests/test_offline_sync.py tests/test_lite_audio_hls.py
    else
        echo "pytest is not installed; focused unit tests skipped"
    fi
    "$root/venv/bin/python" scripts/playback-selftest.py --smoke-hls
)
backup="$HOME/nomad-cedar/preview-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup"
for p in "${files[@]}" app/static/index.html app/static/sw.js; do
    if test -f "$p"; then
        mkdir -p "$backup/$(dirname "$p")"
        cp -p "$p" "$backup/$p"
    fi
done
printf '%s\n' "${files[@]}" app/static/index.html app/static/sw.js > "$backup/files.txt"
sudo -v
sudo systemctl stop nomad-pi
rollback() {
    echo "Preview installation failed; restoring $backup"
    while IFS= read -r p; do
        if test -f "$backup/$p"; then cp -p "$backup/$p" "$root/$p"; else rm -f "$root/$p"; fi
    done < "$backup/files.txt"
    sudo systemctl start nomad-pi || true
}
trap rollback ERR
for p in "${files[@]}"; do
    mkdir -p "$(dirname "$root/$p")"
    cp -p "$stage/$p" "$root/$p"
done
"$root/venv/bin/python" - "$commit" <<'PY'
from pathlib import Path
import re
import sys
v = sys.argv[1][:7]
p = Path("app/static/index.html")
s = p.read_text()
s, n = re.subn(r'(\?v=)[a-zA-Z0-9.-]+(?=")', lambda m: m.group(1)+v, s)
assert n >= 6, "Unexpected asset version stamps"
p.write_text(s)
p = Path("app/static/sw.js")
s, n = re.subn(r"const CACHE_NAME = '[^']+';", f"const CACHE_NAME = 'nomad-pi-{v}';", p.read_text(), count=1)
assert n == 1
p.write_text(s)
PY
sudo systemctl start nomad-pi
sleep 2
systemctl is-active --quiet nomad-pi
trap - ERR
echo "Preview installed. Backup: $backup"
echo "Open a fresh Safari tab; test playback, the custom slider and Full timeline."
