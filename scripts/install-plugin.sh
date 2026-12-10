#!/usr/bin/env bash
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
target="$HOME/.config/omarchy/plugins/nixfred.glide"
if [[ -L "$target" ]]; then
  unlink "$target"
fi
mkdir -p "$target/scripts" "$target/assets"
# An earlier layout kept helpers at the plugin root and ran a retired evdev watcher.
rm -f "$target"/glide_network.py "$target"/network.py "$target/scripts/mouse-owner.py"
cp "$source_dir/Layout.qml" "$target/Layout.qml"
cp "$source_dir"/scripts/*.py "$target/scripts/"
cp "$source_dir/remote-install.sh" "$target/remote-install.sh"
cp "$source_dir"/omarchy-glide*.service "$target/"
cp "$source_dir/manifest.json" "$target/manifest.json"
cp "$source_dir/assets/glide-icon.png" "$target/assets/glide-icon.png"
omarchy plugin validate "$target"
omarchy-shell shell rescanPlugins
