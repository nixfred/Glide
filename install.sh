#!/usr/bin/env bash
set -euo pipefail
base=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
: "${OMARCHY_PATH:?Run the installer from your Omarchy desktop terminal}"
omarchy pkg add lan-mouse python-dbus python-gobject avahi
if ! command -v cargo >/dev/null; then omarchy pkg add rust; fi
"$base/build-engine.sh"
python3 "$base/scripts/setup.py"
mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user"
install -m755 "$base/engine/target/release/lan-mouse" "$HOME/.local/bin/omarchy-glide-engine.new"
mv "$HOME/.local/bin/omarchy-glide-engine.new" "$HOME/.local/bin/omarchy-glide-engine"
"$base/scripts/install-plugin.sh"
python3 "$base/scripts/disable-screensaver-hotcorner.py"
cp "$base"/omarchy-glide*.service "$HOME/.config/systemd/user/"
# Remove retired evdev udev rule from pre-0.2.3 installs; Wayland layer-shell
# and wlroots backends never open /dev/input/event*.
if [[ -e /etc/udev/rules.d/70-omarchy-glide-pointers.rules ]]; then
  sudo rm -f /etc/udev/rules.d/70-omarchy-glide-pointers.rules
  sudo udevadm control --reload-rules
  sudo udevadm trigger --subsystem-match=input --action=change
fi
sudo systemctl enable --now avahi-daemon.service
python3 "$base/scripts/firewall.py"
systemctl --user daemon-reload
# Lan Mouse is the sole capture/emulation owner. A second evdev watcher feeds
# injected remote pointer events back into takeover; never enable it.
systemctl --user disable --now omarchy-glide-owner.service >/dev/null 2>&1 || true
rm -f "$HOME/.config/systemd/user/omarchy-glide-owner.service"
# Re-link idle unit cleanly under omarchy-glide.service (not graphical-session.target).
systemctl --user disable omarchy-glide-idle.service >/dev/null 2>&1 || true
systemctl --user enable omarchy-glide.service omarchy-glide-discovery.service omarchy-glide-idle.service
systemctl --user restart omarchy-glide.service omarchy-glide-discovery.service
# Let Omarchy finish its asynchronous plugin inventory refresh.
found=0
for _ in {1..12}; do
  if omarchy plugin list --json | python3 -c 'import json,sys; sys.exit(0 if any(isinstance(p,dict) and p.get("id")=="nixfred.glide" for p in json.load(sys.stdin)) else 1)' 2>/dev/null; then
    found=1
    break
  fi
  sleep 0.25
done
if [[ "$found" -ne 1 ]]; then
  printf '%s\n' 'Glide plugin did not appear in Omarchy plugin inventory after refresh.' >&2
  exit 1
fi
omarchy bar put nixfred.glide --section right
printf '%s\n' 'Glide installed. Open the mouse icon, select a nearby machine, authorize SSH, position it, and apply.'
