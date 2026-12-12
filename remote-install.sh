#!/usr/bin/env bash
set -euo pipefail
base="${1:-$HOME/.local/share/omarchy-glide-install}"
trap 'rm -rf -- "$base"' EXIT
# SSH does not load the graphical session environment. Use Omarchy's stable
# system path and user session bus when absent from the noninteractive shell.
export OMARCHY_PATH="${OMARCHY_PATH:-/usr/share/omarchy}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" && -S "$XDG_RUNTIME_DIR/bus" ]]; then
  export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
fi
command -v omarchy >/dev/null || { echo 'Remote install requires Omarchy.' >&2; exit 1; }
# Validate the transferred binary and check existing Lan Mouse config BEFORE mutating the host.
if [[ ! -x "$base/omarchy-glide-engine" ]] || ! "$base/omarchy-glide-engine" --version >/dev/null 2>&1; then
  echo 'Glide remote setup stopped: transferred engine binary cannot run on this machine.' >&2
  exit 1
fi
lan_config="$HOME/.config/lan-mouse/config.toml"
if [[ -f "$lan_config" ]] && ! grep -q 'Managed by Omarchy Glide' "$lan_config"; then
  echo 'Existing Lan Mouse configuration is not managed by Glide. Back it up and move it before installing.' >&2
  exit 1
fi
printf '%s\n' "Glide needs this Omarchy user's sudo access to install its dependencies and Avahi."
sudo -v || { echo 'Glide remote setup stopped: this account cannot use sudo. Ask an Omarchy administrator to install Glide locally on this machine, then pair again.' >&2; exit 1; }
omarchy pkg add python-dbus python-gobject avahi
if [[ -e /etc/udev/rules.d/70-omarchy-glide-pointers.rules ]]; then
  sudo rm -f /etc/udev/rules.d/70-omarchy-glide-pointers.rules
  sudo udevadm control --reload-rules
  sudo udevadm trigger --subsystem-match=input --action=change
fi
sudo systemctl enable --now avahi-daemon.service
plugin_dir="$HOME/.config/omarchy/plugins/nixfred.glide"
if [[ -L "$plugin_dir" ]]; then
  unlink "$plugin_dir"
fi
mkdir -p "$HOME/.local/bin" "$plugin_dir/scripts" "$plugin_dir/assets" "$HOME/.config/systemd/user"
rm -f "$plugin_dir"/glide_network.py "$plugin_dir"/network.py "$plugin_dir/scripts/mouse-owner.py"
install -m755 "$base/omarchy-glide-engine" "$HOME/.local/bin/omarchy-glide-engine.new"
mv "$HOME/.local/bin/omarchy-glide-engine.new" "$HOME/.local/bin/omarchy-glide-engine"
cp "$base/Layout.qml" "$base/manifest.json" "$plugin_dir/"
cp "$base/assets/glide-icon.png" "$plugin_dir/assets/"
cp "$base"/scripts/*.py "$plugin_dir/scripts/"
cp "$base/remote-install.sh" "$plugin_dir/"
cp "$base"/omarchy-glide*.service "$plugin_dir/"
cp "$base"/omarchy-glide*.service "$HOME/.config/systemd/user/"
python3 "$plugin_dir/scripts/setup.py"
python3 "$plugin_dir/scripts/disable-screensaver-hotcorner.py"
python3 "$plugin_dir/scripts/firewall.py"
python3 - <<'PY'
import json, os
from pathlib import Path
p = Path.home() / '.local/state/omarchy/glide/install.json'
p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
os.chmod(p.parent, 0o700)
p.write_text(json.dumps({'bundle': True, 'admin': True, 'units': False}))
PY
systemctl --user daemon-reload
systemctl --user disable --now omarchy-glide-owner.service >/dev/null 2>&1 || true
rm -f "$HOME/.config/systemd/user/omarchy-glide-owner.service"
systemctl --user disable omarchy-glide-idle.service >/dev/null 2>&1 || true
systemctl --user enable omarchy-glide.service omarchy-glide-discovery.service omarchy-glide-idle.service
systemctl --user restart omarchy-glide.service omarchy-glide-discovery.service
python3 - <<'PY'
import json
from pathlib import Path
p = Path.home() / '.local/state/omarchy/glide/install.json'
data = json.loads(p.read_text())
data['units'] = True
p.write_text(json.dumps(data))
PY
omarchy plugin validate "$plugin_dir" >/dev/null
omarchy-shell shell rescanPlugins >/dev/null 2>&1 || true
omarchy bar put nixfred.glide --section right >/dev/null 2>&1 || true
printf '%s\n' 'Glide installed on Omarchy and ready for pairing.'
