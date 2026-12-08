#!/usr/bin/env bash
# Prepare OS isolation for the Browser harness (ai_manager/browser_driver.py). The owner runs it once, as root; the
# application never runs it. It creates the system user linko-browser, which can read and write only its own home (the
# browser profile) and the box folder, and lets the service user start exactly the browser driver as that user.
#
#   sudo bash scripts/setup_browser_user.sh [--dry-run] APP_USER [BOX_FOLDER]
#
# Run it again after updating the driver or Playwright, or after choosing another box folder in Settings. To undo:
# remove /etc/sudoers.d/linko-browser, /opt/linko-browser, the systemd drop-in and the user (userdel -r linko-browser).
# Like every Linux account the user can still read world-readable system files.
set -euo pipefail

USER_NAME=linko-browser
HOME_DIR=/var/lib/linko-browser
INSTALL=/opt/linko-browser
SUDOERS=/etc/sudoers.d/linko-browser
UNIT=linko-bot-manager
REPO="$(cd "$(dirname "$0")/.." && pwd)"

die() { echo "setup_browser_user: $*" >&2; exit 1; }
DRY=0
[ "${1:-}" != --dry-run ] || { DRY=1; shift; }
APP_USER="${1:-}"
[[ "$APP_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "usage: sudo bash $0 [--dry-run] APP_USER [BOX_FOLDER]"
[ "$APP_USER" != root ] || die "the service user must not be root"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)" || die "no such user: $APP_USER"
BOX="$(realpath -m "${2:-$APP_HOME/BrowserBox}")"
case "$BOX" in /|"$APP_HOME") die "choose a folder of its own for the box" ;; esac
[ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || die "needs root: sudo bash $0 $APP_USER"
PLAYWRIGHT="$(sed -n '/^name = "playwright"$/{n;s/^version = "\(.*\)"$/\1/p;}' "$REPO/uv.lock")"
[ -n "$PLAYWRIGHT" ] || die "cannot read the Playwright version from uv.lock"
SUDO_RULE="$APP_USER ALL=($USER_NAME) NOPASSWD: $INSTALL/venv/bin/python -I $INSTALL/browser_driver.py"

run() { if [ "$DRY" = 1 ]; then echo "would run: $*"; else "$@"; fi; }

command -v setfacl >/dev/null || die "setfacl is missing (apt install acl)"
getent passwd "$USER_NAME" >/dev/null ||
  run useradd --system --user-group --create-home --home-dir "$HOME_DIR" --shell /usr/sbin/nologin "$USER_NAME"
run chmod 700 "$HOME_DIR"
run install -d -o root -g root -m 755 "$INSTALL"
run python3 -m venv "$INSTALL/venv"
run "$INSTALL/venv/bin/pip" install --quiet "playwright==$PLAYWRIGHT"
run install -o root -g root -m 644 "$REPO/ai_manager/browser_driver.py" "$INSTALL/browser_driver.py"
run "$INSTALL/venv/bin/python" -m playwright install-deps chromium
run sudo -u "$USER_NAME" -H "$INSTALL/venv/bin/python" -m playwright install chromium

# The box: both users read and write it, including files either one creates later.
[ -d "$BOX" ] || run install -d -o "$APP_USER" -m 700 "$BOX"
run setfacl -R -m "u:$USER_NAME:rwX,u:$APP_USER:rwX" "$BOX"
run setfacl -R -d -m "u:$USER_NAME:rwX,u:$APP_USER:rwX" "$BOX"
# Pass through (never list or read) the folders above it.
parent="$(dirname "$BOX")"
while [ "$parent" != / ]; do
  [ "$DRY" = 0 ] && sudo -u "$USER_NAME" test -x "$parent" || run setfacl -m "u:$USER_NAME:--x" "$parent"
  parent="$(dirname "$parent")"
done

if [ "$DRY" = 1 ]; then
  echo "would write $SUDOERS: $SUDO_RULE"
  echo "would write $APP_HOME/.config/systemd/user/$UNIT.service.d/browser.conf: NoNewPrivileges=no"
  exit 0
fi
staged="$(mktemp)"
echo "$SUDO_RULE" >"$staged"
visudo -cf "$staged" >/dev/null || { rm -f "$staged"; die "visudo rejected the rule; nothing installed"; }
install -o root -g root -m 0440 "$staged" "$SUDOERS"
rm -f "$staged"
# The service runs with NoNewPrivileges=yes, under which sudo cannot switch to linko-browser.
dropin="$APP_HOME/.config/systemd/user/$UNIT.service.d"
sudo -u "$APP_USER" mkdir -p "$dropin"
printf '[Service]\nNoNewPrivileges=no\n' | sudo -u "$APP_USER" tee "$dropin/browser.conf" >/dev/null
echo "Done. Restart the service as $APP_USER: systemctl --user daemon-reload && systemctl --user restart $UNIT"
