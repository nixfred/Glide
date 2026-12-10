#!/usr/bin/env python3
"""Deploy a pre-built Glide verification archive atomically with rollback backups."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', help='Tarball containing Glide deployment artifacts')
    parser.add_argument(
        '--protect',
        action='append',
        default=[],
        help='Optional path to hash before and after deployment to assert it was not modified',
    )
    args = parser.parse_args()

    archive = Path(args.archive)
    home = Path.home()
    backup = home / '.local/state/omarchy/glide/deploy-backup'
    backup.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup, 0o700)

    protected = [Path(p).expanduser() for p in args.protect]
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in protected if p.exists()}
    (backup / 'protected-before.json').write_text(json.dumps(before, indent=2))

    payload = backup / 'payload'
    if payload.exists():
        shutil.rmtree(payload)
    with tarfile.open(archive) as tar:
        tar.extractall(payload, filter='data')

    files = {
        'omarchy-glide-engine': home / '.local/bin/omarchy-glide-engine',
        'Layout.qml': home / '.config/omarchy/plugins/nixfred.glide/Layout.qml',
        'manifest.json': home / '.config/omarchy/plugins/nixfred.glide/manifest.json',
        'omarchy-glide.service': home / '.config/systemd/user/omarchy-glide.service',
    }
    for name, target in files.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        saved = backup / ('before-' + name)
        if target.exists() and not saved.exists():
            shutil.copy2(target, saved)
        stage = target.with_name(target.name + '.new')
        try:
            shutil.copy2(payload / name, stage)
            if name == 'omarchy-glide-engine':
                stage.chmod(0o755)
            os.replace(stage, target)
        finally:
            if stage.exists():
                stage.unlink()

    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'disable', '--now', 'omarchy-glide-owner.service'], check=False)
    subprocess.run(['systemctl', '--user', 'restart', 'omarchy-glide.service'], check=True)
    subprocess.run(['systemctl', '--user', 'is-active', 'omarchy-glide.service'], check=True)

    after = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in before}
    if before != after:
        raise SystemExit('Protected configuration unexpectedly changed')
    (backup / 'deployment.json').write_text(
        json.dumps(
            {
                'protected_unchanged': True,
                'engine_sha256': hashlib.sha256(files['omarchy-glide-engine'].read_bytes()).hexdigest(),
            },
            indent=2,
        )
    )
    print('Deployment verified; backup: ' + str(backup))


if __name__ == '__main__':
    main()
