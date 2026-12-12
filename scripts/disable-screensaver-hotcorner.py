#!/usr/bin/env python3
"""Remove only the Omarchy hot-corner command that force-launches the saver."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from glide_network import STATE, atomic, read_json

SHELL_CONFIG = Path.home() / '.config/omarchy/shell.json'
RECORD_FILE = STATE / 'cleared-hotcorners.json'
SAVER_COMMAND = 'omarchy launch screensaver force'
HOTCORNER_KEYS = ('bottomLeftCommand', 'bottomRightCommand')


def _atomic_preserve_mode(path, content):
    mode = path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(content)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def clear_hotcorners(path=SHELL_CONFIG, record_file=RECORD_FILE):
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f'Glide skipped hot-corner update (could not read {path}): {exc}', file=sys.stderr)
        return 0

    cleared = []

    def visit(value, trail):
        if isinstance(value, dict):
            if value.get('id') == 'pi.hotcorners':
                for key in HOTCORNER_KEYS:
                    if value.get(key) == SAVER_COMMAND:
                        value[key] = ''
                        cleared.append({'trail': list(trail), 'key': key, 'command': SAVER_COMMAND})
            for k, child in value.items():
                visit(child, trail + [k])
        elif isinstance(value, list):
            for idx, child in enumerate(value):
                visit(child, trail + [idx])

    visit(data, [])
    if cleared:
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        shutil.copy2(path, path.with_name(path.name + '.bak-glide-hotcorner-' + stamp))
        _atomic_preserve_mode(path, json.dumps(data, indent=2) + '\n')
        existing = read_json(record_file, [])
        if not isinstance(existing, list):
            existing = []
        for item in cleared:
            if item not in existing:
                existing.append(item)
        atomic(record_file, json.dumps(existing, indent=2))
        print(f'Glide cleared {len(cleared)} screen-saver hot-corner command(s).')
    return len(cleared)


def restore_hotcorners(path=SHELL_CONFIG, record_file=RECORD_FILE):
    saved = read_json(record_file, [])
    if not path.exists() or not isinstance(saved, list) or not saved:
        return 0
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f'Glide skipped hot-corner restore (could not read {path}): {exc}', file=sys.stderr)
        return 0

    restored = 0
    remaining = []
    for item in saved:
        if not isinstance(item, dict):
            continue
        trail = item.get('trail')
        key = item.get('key')
        command = item.get('command')
        if not isinstance(trail, list) or key not in HOTCORNER_KEYS or not isinstance(command, str):
            continue
        node = data
        try:
            for step in trail:
                node = node[step]
        except (KeyError, IndexError, TypeError):
            remaining.append(item)
            continue
        if isinstance(node, dict) and node.get('id') == 'pi.hotcorners' and node.get(key) == '':
            node[key] = command
            restored += 1
        elif not (isinstance(node, dict) and node.get('id') == 'pi.hotcorners' and node.get(key) == command):
            remaining.append(item)

    if restored:
        _atomic_preserve_mode(path, json.dumps(data, indent=2) + '\n')
        print(f'Glide restored {restored} screen-saver hot-corner command(s).')
    if remaining:
        atomic(record_file, json.dumps(remaining, indent=2))
        print(
            f'Glide kept {len(remaining)} un-restored hot-corner entry(ies) in {record_file}; '
            f'see {path.name}.bak-glide-hotcorner-* backups in {path.parent}.',
            file=sys.stderr,
        )
    else:
        record_file.unlink(missing_ok=True)
    return restored


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restore', action='store_true', help='Restore previously cleared hot-corner commands')
    args = parser.parse_args(argv)
    if args.restore:
        restore_hotcorners()
    else:
        clear_hotcorners()


if __name__ == '__main__':
    main()
