#!/bin/bash
# Nomad Pi in-place updater for Debian-family Linux hosts.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
# Asked by this script itself, below: "may I be started like this?"
[ "${1:-}" = "--can-run" ] && exit 0
NOMAD_ROOT="$SCRIPT_DIR"
REAL_USER="${SUDO_USER:-${USER:-$(id -un)}}"
STATUS_FILE="/tmp/nomad-pi-update.json"
STATUS_DIR="/tmp"

update_status() {
    local progress="$1" message="$2" tmp_file
    tmp_file="$(mktemp "$STATUS_DIR/nomad-pi-update.tmp.XXXXXX" 2>/dev/null || echo "$STATUS_DIR/nomad-pi-update.tmp.$$")"
    if command -v jq >/dev/null 2>&1; then
        jq -n --arg progress "$progress" --arg message "$message" --arg ts "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" \
            '{progress: ($progress|tonumber), message: $message, timestamp: $ts}' > "$tmp_file"
    else
        PROGRESS="$progress" MESSAGE="$message" python3 - <<'PY' > "$tmp_file"
import json, os
from datetime import datetime, timezone
print(json.dumps({
    "progress": int(os.environ.get("PROGRESS", "0")),
    "message": os.environ.get("MESSAGE", ""),
    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}))
PY
    fi
    chmod 644 "$tmp_file" 2>/dev/null || true
    # The web server removes the previous status, so it has to own it.
    [ "$(id -u)" -ne 0 ] || chown "$REAL_USER" "$tmp_file" 2>/dev/null || true
    mv -f "$tmp_file" "$STATUS_FILE" 2>/dev/null || sudo mv -f "$tmp_file" "$STATUS_FILE" 2>/dev/null || true
}

# The Update button has nobody to ask for a password, and many steps below change
# system files. The sudoers policy allows this script as a whole, so start again
# through it. Without that, stop here: halfway, the new code would be in place
# without its database migration and restart.
if [ "$(id -u)" -ne 0 ]; then
    chmod +x "$SCRIPT_DIR/update.sh" 2>/dev/null || true
    if sudo -n "$SCRIPT_DIR/update.sh" --can-run >/dev/null 2>&1; then
        exec sudo -n "$SCRIPT_DIR/update.sh"
    elif ! { : < /dev/tty; } 2>/dev/null; then
        update_status 1 "Update needs your password once: run 'bash update.sh' in the Nomad folder over SSH"
        echo "ERROR: not allowed to update without a password, and there is no terminal to ask on." >&2
        exit 1
    fi
fi

if [ ! -f scripts/install-common.sh ]; then
    update_status 1 "Update helper missing"
    echo "ERROR: scripts/install-common.sh is missing. Run setup.sh from a complete current checkout." >&2
    exit 1
fi
# shellcheck disable=SC1091
. scripts/install-common.sh
if [ -f scripts/network-appliance.sh ]; then
    # shellcheck disable=SC1091
    . scripts/network-appliance.sh
fi
nomad_require_host

update_status 5 "Checking platform and system health..."
echo "============================================================" | tee -a update.log
echo "Nomad Pi update" | tee -a update.log
nomad_print_install_profile | tee -a update.log
echo "============================================================" | tee -a update.log
nomad_check_board_health
nomad_ensure_swap

update_status 12 "Preparing repository..."
# Repair ownership only for the application checkout. Do not recursively chown
# attached media under data/external during an update.
nomad_sudo chown "$REAL_USER:$REAL_USER" "$SCRIPT_DIR" 2>/dev/null || true
nomad_sudo chown -R "$REAL_USER:$REAL_USER" .git 2>/dev/null || true
nomad_configure_git "$REAL_USER" "$SCRIPT_DIR"

if ! nomad_as_user "$REAL_USER" git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    update_status 12 "ERROR: Nomad checkout is not a Git repository"
    exit 1
fi
nomad_as_user "$REAL_USER" git remote set-url origin https://github.com/beastboost/nomad-pi.git
nomad_as_user "$REAL_USER" git config credential.helper 'cache --timeout=2592000' 2>/dev/null || true

# The updater replaces tracked files with origin/main. Only the two precise
# frontend build-stamp edits are expected in a deployed checkout; block any
# other tracked change so local work is never silently lost.
if ! nomad_as_user "$REAL_USER" python3 scripts/check_update_tree.py; then
    update_status 12 "Update blocked: local tracked changes need review"
    exit 1
fi
# Keep a recovery pointer to the pre-update code revision.
nomad_as_user "$REAL_USER" git rev-parse HEAD > data/.previous_update_commit

update_status 22 "Fetching latest Nomad version..."
nomad_as_user "$REAL_USER" git fetch origin
update_status 32 "Switching to latest main..."
nomad_as_user "$REAL_USER" git reset --hard origin/main
chmod +x ./*.sh scripts/*.sh 2>/dev/null || true

# Re-source after reset so this run immediately benefits from newer platform
# and network policy shipped in the commit it just installed.
# shellcheck disable=SC1091
. scripts/install-common.sh
if [ -f scripts/network-appliance.sh ]; then
    # shellcheck disable=SC1091
    . scripts/network-appliance.sh
fi
nomad_detect_platform 2>/dev/null || true

echo "Updated to: $(git log -1 --oneline --no-decorate)" | tee -a update.log

update_status 40 "Refreshing browser assets..."
STAMP="$(git rev-parse --short HEAD 2>/dev/null || date +%s)"
nomad_stamp_assets "$SCRIPT_DIR" "$STAMP"
if [ -x scripts/vendor-assets.sh ]; then
    # A setup run as root left these files unwritable for later updates.
    nomad_sudo chown -R "$REAL_USER:$REAL_USER" "$SCRIPT_DIR/app/static/vendor" 2>/dev/null || true
    nomad_as_user "$REAL_USER" bash scripts/vendor-assets.sh || true
fi
nomad_install_wifi_guard "$SCRIPT_DIR"

update_status 50 "Checking system dependencies..."
nomad_install_packages

update_status 54 "Refreshing local name and hotspot portal..."
ENV_FILE="/etc/nomadpi.env"
STORED_HOSTNAME="$(nomad_get_env_key "$ENV_FILE" NOMAD_HOSTNAME)"
NOMAD_HOSTNAME_VALUE="${NOMAD_HOSTNAME_OVERRIDE:-${STORED_HOSTNAME:-nomad}}"
if declare -F nomad_configure_hostname_mdns >/dev/null 2>&1; then
    nomad_configure_hostname_mdns "$NOMAD_HOSTNAME_VALUE"
fi
CURRENT_HOSTNAME="$(hostname 2>/dev/null || echo nomad)"
nomad_set_env_key "$ENV_FILE" NOMAD_HOSTNAME "$CURRENT_HOSTNAME"

if command -v nmcli >/dev/null 2>&1 && declare -F nomad_configure_hotspot_profile >/dev/null 2>&1; then
    WIFI_DEV="$(nmcli -t -f DEVICE,TYPE device status 2>/dev/null | awk -F: '$2=="wifi" {print $1; exit}' || true)"
    if [ -n "$WIFI_DEV" ]; then
        nomad_configure_hotspot_profile "$SCRIPT_DIR" "$WIFI_DEV"
    fi
fi

update_status 58 "Checking remote-access service..."
nomad_ensure_tailscale

update_status 64 "Updating Python environment..."
if [ -d venv ]; then
    nomad_sudo chown -R "$REAL_USER:$REAL_USER" venv 2>/dev/null || true
fi
if [ ! -d venv ]; then
    nomad_as_user "$REAL_USER" python3 -m venv venv
fi
nomad_as_user "$REAL_USER" ./venv/bin/python3 -m pip install --upgrade pip

REQUIREMENTS_HASH="$(md5sum requirements.txt | awk '{print $1}')"
PREV_HASH="$(cat .requirements_hash 2>/dev/null || true)"
if [ "$REQUIREMENTS_HASH" != "$PREV_HASH" ] || [ ! -x ./venv/bin/uvicorn ]; then
    echo "Requirements changed; installing with ${NOMAD_MEMORY_CLASS:-unknown}-memory profile." | tee -a update.log
    nomad_as_user "$REAL_USER" ./venv/bin/python3 -m pip install --no-cache-dir --prefer-binary fastapi uvicorn psutil
    nomad_as_user "$REAL_USER" ./venv/bin/python3 -m pip install --no-cache-dir --prefer-binary 'passlib[bcrypt]' bcrypt==4.0.1 python-multipart aiofiles jinja2 'python-jose[cryptography]' httpx
    nomad_as_user "$REAL_USER" ./venv/bin/python3 -m pip install --no-cache-dir --prefer-binary -r requirements.txt
    printf '%s\n' "$REQUIREMENTS_HASH" > .requirements_hash
fi
if ! nomad_as_user "$REAL_USER" ./venv/bin/python3 -c 'import uvicorn, fastapi, passlib' >/dev/null 2>&1; then
    update_status 68 "ERROR: Python environment validation failed"
    exit 1
fi

update_status 74 "Running database migrations..."
if [ -f migrate_db.py ]; then
    nomad_as_user "$REAL_USER" ./venv/bin/python migrate_db.py || echo "WARNING: database migration reported an error; inspect update.log." | tee -a update.log
fi

update_status 80 "Checking media directories..."
mkdir -p data/movies data/shows data/music data/books data/files data/external data/gallery data/uploads data/cache data/.nomad_cache
# Only repair the roots. Walking a mounted external library during every update
# can take minutes and generate huge unnecessary I/O.
for dir in data data/movies data/shows data/music data/books data/files data/external data/gallery data/uploads data/cache data/.nomad_cache; do
    nomad_sudo chown "$REAL_USER:$REAL_USER" "$dir" 2>/dev/null || true
    nomad_sudo chmod 755 "$dir" 2>/dev/null || true
done
if id minidlna >/dev/null 2>&1; then
    nomad_sudo usermod -a -G "$REAL_USER" minidlna 2>/dev/null || true
fi

update_status 85 "Refreshing media services..."
CURRENT_HOSTNAME="$(hostname 2>/dev/null || echo nomad)"
nomad_configure_minidlna "$SCRIPT_DIR" "$CURRENT_HOSTNAME"

# Reinstall the scoped web-admin policy, repairing it if an OS update removed
# it. Validated before install so a malformed file cannot lock out the device.
nomad_install_sudoers "$SCRIPT_DIR" "$REAL_USER"

# Ensure the service definition follows the current checkout path/user. This is
# important when an install was migrated from /root or boot media.
update_status 90 "Refreshing Nomad service..."
SERVICE_TMP="$(mktemp)"
cat > "$SERVICE_TMP" <<EOF
[Unit]
Description=Nomad Pi Media Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$REAL_USER
WorkingDirectory=$SCRIPT_DIR
EnvironmentFile=-/etc/nomadpi.env
ExecStart=$SCRIPT_DIR/venv/bin/python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 300
Restart=always
RestartSec=5
TimeoutStartSec=60
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
nomad_sudo install -m 644 "$SERVICE_TMP" /etc/systemd/system/nomad-pi.service
rm -f "$SERVICE_TMP"
nomad_sudo systemctl daemon-reload
nomad_sudo systemctl enable nomad-pi.service

# What this script wrote as root stays replaceable for the Nomad user.
nomad_sudo chown "$REAL_USER:$REAL_USER" update.log .requirements_hash data/.previous_update_commit 2>/dev/null || true

update_status 96 "Update complete; scheduling restart..."
echo "" >> update.log
echo "============================================================" >> update.log
echo "Update complete: $(git rev-parse --short HEAD 2>/dev/null || echo unknown)" >> update.log
echo "Platform: ${NOMAD_BOARD_DISPLAY:-unknown}" >> update.log
echo "Memory profile: ${NOMAD_MEMORY_CLASS:-unknown} (${NOMAD_RAM_MB:-?} MB)" >> update.log
echo "Local URL: http://${CURRENT_HOSTNAME}.local" >> update.log
echo "Hotspot portal: http://${NOMAD_HOTSPOT_IP:-10.42.0.1}/" >> update.log
echo "============================================================" >> update.log

# Defer the restart so the HTTP request that launched update.sh can return its
# final status instead of killing itself mid-response.
nohup bash -c 'sleep 2; sudo -n systemctl restart nomad-pi.service' >/dev/null 2>&1 &

update_status 100 "Update complete! Restarting Nomad..."
echo "Nomad Pi update complete."