#!/usr/bin/env bash
set -euo pipefail
base=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
omarchy plugin disable nixfred.glide >/dev/null 2>&1 || true
for unit in omarchy-glide-idle.service omarchy-glide.service omarchy-glide-discovery.service omarchy-glide-owner.service; do
  systemctl --user disable --now "$unit" >/dev/null 2>&1 || true
done
systemctl --user daemon-reload >/dev/null 2>&1 || true
# Close any cached Glide SSH ControlMaster sockets immediately.
for sock in "$HOME/.config/omarchy-glide"/ssh-*; do
  [[ -S "$sock" ]] || continue
  ssh -O exit -o "ControlPath=\"$sock\"" -- 127.0.0.1 >/dev/null 2>&1 || true
  rm -f "$sock"
done
if [[ -e /etc/udev/rules.d/70-omarchy-glide-pointers.rules ]]; then
  sudo rm -f /etc/udev/rules.d/70-omarchy-glide-pointers.rules
  sudo udevadm control --reload-rules
  sudo udevadm trigger --subsystem-match=input --action=change
fi
python3 "$base/scripts/disable-screensaver-hotcorner.py" --restore || true
python3 "$base/scripts/firewall.py" remove-all
python3 - <<'PY'
import json
from pathlib import Path
p = Path.home() / '.config/omarchy-glide/manual-peers.json'
try:
    peers = json.loads(p.read_text()) if p.exists() else []
except (OSError, ValueError):
    peers = []
if isinstance(peers, list) and peers:
    names = ', '.join(str(x.get('name') or x.get('ip')) for x in peers if isinstance(x, dict))
    print(f'Note: saved routed peer(s) ({names}) may still have a UFW rule for this machine; run firewall.py remove-peer there if no longer needed.')
PY
printf '%s\n' 'Glide is disabled. Pairing identities, source and recovery files are retained.'
