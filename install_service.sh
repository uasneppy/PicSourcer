#!/bin/bash
set -euo pipefail

if [[ "$EUID" -ne 0 ]]; then
    echo "Run this installer with sudo." >&2
    exit 1
fi

service=telegram_bot.service
account=picsourcer
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
install_dir=/opt/picsourcer
config_dir=/etc/picsourcer
state_dir=/var/lib/picsourcer
env_file="$source_dir/.env"

if [[ ! -f "$env_file" ]]; then
    echo "Create $env_file with TELEGRAM_BOT_TOKEN and ADMIN_ID first." >&2
    exit 1
fi

# Validate a root-owned snapshot. The application receives this as a systemd
# EnvironmentFile, never as shell input.
install -d -m 0750 -o root -g root "$config_dir"
pending_env="$(mktemp "$config_dir/.env.XXXXXXXX")"
trap 'rm -f -- "$pending_env"' EXIT
install -m 0600 -o root -g root "$env_file" "$pending_env"
if ! id "$account" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$state_dir" --shell /usr/sbin/nologin "$account"
fi

if [[ "$(id -u "$account")" -eq 0 ]]; then
    echo "The service account must be unprivileged." >&2
    exit 1
fi

# Check the values using the same parser as the service, in an unprivileged
# transient process. This does not start or change the installed bot.
systemd-run --wait --pipe --quiet --collect \
    --property="User=$account" --property="EnvironmentFile=$pending_env" \
    --property=NoNewPrivileges=yes --property=ProtectHome=yes \
    --property=ProtectSystem=strict --property=PrivateTmp=yes \
    /usr/bin/python3 -I - <<'PY_VALIDATE'
import os
import re
import sys

token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
    sys.exit("Set TELEGRAM_BOT_TOKEN to the bot token in .env before installing.")

try:
    admin = int(os.environ.get("ADMIN_ID", ""), 10)
except ValueError:
    admin = 0
if not 0 < admin < 2**52:
    sys.exit("Set ADMIN_ID to your numeric Telegram user ID in .env before installing.")
if sys.version_info < (3, 11):
    sys.exit("The system Python must be at least 3.11 and provide the venv module.")
PY_VALIDATE

install -d -m 0755 -o root -g root "$install_dir" "$install_dir/releases"
install -d -m 0700 -o "$account" -g "$(id -gn "$account")" "$state_dir"
release="$(mktemp -d "$install_dir/releases/release.XXXXXXXX")"
chmod 0755 "$release"
for file in attribution.py bot.py config.py image_search.py logger.py providers.py requirements.txt utils.py; do
    install -m 0644 -o root -g root "$source_dir/$file" "$release/$file"
done

# Only dependency setup needs to write to this version's virtual environment.
install -d -m 0755 -o "$account" -g "$(id -gn "$account")" "$release/venv"
runuser -u "$account" -- /usr/bin/python3 -I -m venv "$release/venv"
runuser -u "$account" -- "$release/venv/bin/python" -I -m pip install \
    --no-input --no-cache-dir -r "$release/requirements.txt"
runuser -u "$account" -- "$release/venv/bin/python" -I -m pip check

# Switch the service after validation and dependency installation succeed.
# Keep the prior release available for rollback.
ln -s "$release" "$release/current"
mv -Tf "$release/current" "$install_dir/current"
mv -Tf "$pending_env" "$config_dir/picsourcer.env"
install -m 0644 -o root -g root "$source_dir/$service" "/etc/systemd/system/$service"
systemctl daemon-reload
systemctl enable "$service"
systemctl restart "$service"
systemctl status --no-pager "$service"
