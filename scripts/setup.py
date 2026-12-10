#!/usr/bin/env python3
"""Initialize a new Glide installation without replacing unrelated input settings."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
from glide_network import CONFIG, LAN_CONFIG, STATE, atomic, ensure_private_dir, identity, model, render_config


def main():
    ensure_private_dir(CONFIG)
    ensure_private_dir(STATE)
    pem = Path.home() / '.config/lan-mouse/lan-mouse.pem'
    ensure_private_dir(pem.parent)
    if LAN_CONFIG.exists() and 'Managed by Omarchy Glide' not in LAN_CONFIG.read_text():
        raise SystemExit(
            'Existing Lan Mouse configuration is not managed by Glide. Back it up and move it before installing.'
        )
    if not pem.exists():
        with tempfile.TemporaryDirectory() as directory:
            key, cert = Path(directory) / 'key', Path(directory) / 'cert'
            subprocess.run(
                [
                    'openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-subj', '/CN=Glide', '-days', '3650', '-keyout', str(key), '-out', str(cert),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # webrtc-dtls 0.12 uses PRIVATE_KEY as its PEM tag for PKCS#8 DER.
            atomic(pem, key.read_text().replace('PRIVATE KEY', 'PRIVATE_KEY') + cert.read_text())
            pem.chmod(0o400)
    me = identity()
    if not me['active'] or not me['ip']:
        raise SystemExit('Install from an unlocked Omarchy desktop connected to a private physical LAN.')
    layout_path = CONFIG / 'layout.json'
    if not layout_path.exists():
        layout = {'version': 1, 'revision': str(time.time_ns()), 'machines': [dict(me, x=0, y=0)]}
        atomic(LAN_CONFIG, render_config(layout, me))
        atomic(layout_path, json.dumps(layout, indent=2))
    elif not LAN_CONFIG.exists():
        layout = model(me)
        atomic(LAN_CONFIG, render_config(layout, me))
    print('Glide identity ready for ' + me['name'] + ' on ' + me['ip'])


if __name__ == '__main__':
    main()
