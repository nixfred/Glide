#!/usr/bin/env python3
"""Small bounded Lan Mouse 0.11 IPC client for the Omarchy bar."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tomllib
from glide_network import CONFIG, LAN_CONFIG, check_node, identity, peer_allowed, ssh_args

UNIT = 'omarchy-glide.service'
IDLE_UNIT = 'omarchy-glide-idle.service'
PLUGIN_SCRIPT = '.config/omarchy/plugins/nixfred.glide/scripts/glide-control.py'


def _self_id():
    try:
        return identity()['id']
    except (ValueError, OSError, subprocess.SubprocessError):
        return ''


def peer_targets():
    """Return every validated paired peer dict from Glide's verified layout."""
    layout = CONFIG / 'layout.json'
    try:
        data = json.loads(layout.read_text())
        if not isinstance(data, dict):
            return []
        machines = data.get('machines', [])
        if not isinstance(machines, list):
            return []
    except (OSError, ValueError, TypeError):
        return []
    me_id = _self_id()
    me_name = socket.gethostname()
    targets = []
    for machine in machines:
        if not isinstance(machine, dict):
            continue
        if me_id:
            if machine.get('id') == me_id:
                continue
        elif machine.get('name') == me_name:
            continue
        try:
            check_node(machine)
        except ValueError:
            continue
        targets.append(machine)
    return targets


def _run_remote_one(peer, command):
    name = peer['name']
    try:
        if not peer_allowed(peer):
            return f'{name}: not reachable through this machine\'s physical LAN interface'
        args = ssh_args(peer) + [command]
    except ValueError as exc:
        return f'{name}: {exc}'
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=12)
    except subprocess.TimeoutExpired:
        return f'{name}: timed out'
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return f'{name}: ' + (detail[-1] if detail else f'SSH exited {result.returncode}')
    return None


def remote_action(action):
    """Mirror a pause or resume onto every paired machine concurrently."""
    targets = peer_targets()
    if not targets:
        return True, ''
    inner = (
        'uid=$(id -u); '
        'export XDG_RUNTIME_DIR=/run/user/$uid; '
        'export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus; '
        f'python3 {shlex.quote(PLUGIN_SCRIPT)} --local-only {shlex.quote(action)}'
    )
    command = 'sh -c ' + shlex.quote(inner)
    failures = []
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        for error in pool.map(lambda p: _run_remote_one(p, command), targets):
            if error:
                failures.append(error)
    if failures:
        return False, '; '.join(failures)
    return True, ''


def status():
    result = {
        'running': False,
        'ready': False,
        'host': socket.gethostname(),
        'peer': '',
        'position': 'left',
        'connected': False,
        'peers': [],
        'handoff_log': [],
        'error': '',
    }
    names = {peer['ip']: peer['name'] for peer in peer_targets()}
    config_error = ''
    try:
        if LAN_CONFIG.exists():
            config = tomllib.loads(LAN_CONFIG.read_text())
            clients = config.get('clients', [])
            if isinstance(clients, list) and clients and isinstance(clients[0], dict):
                addresses = clients[0].get('ips') or []
                fallback = next((names[a] for a in addresses if a in names), '')
                result.update(
                    peer=clients[0].get('hostname') or fallback,
                    position=clients[0].get('position', 'left'),
                )
    except (OSError, ValueError, TypeError) as exc:
        config_error = f'Invalid configuration: {exc}'

    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(
                str(Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')) / 'lan-mouse-socket.sock')
            )
            result['running'] = True
            capture = emulation = False
            any_active = False
            # The daemon sends a full Sync on connection, ending with AuthorizedUpdated.
            with sock.makefile('r') as stream:
                for _ in range(32):
                    line = stream.readline(65536)
                    if not line:
                        raise ConnectionError('Sharing service disconnected')
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                    if 'Enumerate' in event and isinstance(event['Enumerate'], list):
                        entries = event['Enumerate']
                        result['clients'] = entries
                        peers = []
                        for e in entries:
                            if isinstance(e, list) and len(e) >= 3 and isinstance(e[1], dict) and isinstance(e[2], dict):
                                conf, state = e[1], e[2]
                                # The IPC client config names its static addresses
                                # fix_ips; only the runtime state calls them ips.
                                addresses = (conf.get('fix_ips') or []) + (state.get('ips') or [])
                                fallback = next((names[a] for a in addresses if a in names), '')
                                peers.append({
                                    'name': conf.get('hostname') or fallback,
                                    'position': conf.get('pos', result['position']),
                                    'alive': bool(state.get('alive')),
                                    'active': bool(state.get('active')),
                                })
                        result['peers'] = peers
                        alive_peers = [p for p in peers if p['alive']]
                        active_peers = [p for p in peers if p['active']]
                        result['connected'] = bool(alive_peers)
                        any_active = bool(active_peers)
                        if peers:
                            chosen = alive_peers[0] if alive_peers else (active_peers[0] if active_peers else peers[0])
                            label = f'{len(alive_peers)} connected' if len(alive_peers) > 1 else chosen['name']
                            result.update(
                                peer=label,
                                position=chosen['position'],
                                active=any_active,
                            )
                    if 'CaptureStatus' in event:
                        capture = event['CaptureStatus'] == 'Enabled'
                    if 'EmulationStatus' in event:
                        emulation = event['EmulationStatus'] == 'Enabled'
                    if 'HandoffLog' in event and isinstance(event['HandoffLog'], list):
                        result['handoff_log'] = event['HandoffLog']
                    if 'AuthorizedUpdated' in event:
                        result['ready'] = capture and emulation and any_active
                        break
    except (OSError, ValueError, TypeError, KeyError, IndexError, ConnectionError) as exc:
        if result['running']:
            result['error'] = str(exc)
    if config_error and not result['error']:
        result['error'] = config_error
    return result


def _service_should_pause():
    probe = subprocess.run(
        ['systemctl', '--user', 'show', '-p', 'ActiveState', '--value', UNIT],
        capture_output=True,
        text=True,
        timeout=5,
    )
    state = probe.stdout.strip()
    return state in ('active', 'activating', 'reloading')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'pause', 'resume', 'toggle', 'settings'], default='status', nargs='?')
    parser.add_argument('--local-only', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.action == 'status':
        print(json.dumps(status()))
        return
    if args.action == 'settings':
        gui = shutil.which('lan-mouse')
        if not gui:
            raise SystemExit('Open the Glide icon in the Omarchy bar to edit settings.')
        subprocess.run(['systemctl', '--user', 'start', UNIT], check=True, timeout=10)
        subprocess.Popen([gui], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    action = args.action
    if action == 'toggle':
        action = 'pause' if _service_should_pause() else 'resume'
    # Stopping releases captured input and pauses both sending and receiving.
    if action == 'pause':
        subprocess.run(['systemctl', '--user', 'stop', IDLE_UNIT, UNIT], check=True, timeout=10)
    else:
        subprocess.run(['systemctl', '--user', 'start', UNIT], check=True, timeout=10)
    if not args.local_only:
        ok, error = remote_action(action)
        if not ok:
            print(f'Local sharing changed, but some paired machines could not be reached: {error}', file=sys.stderr)


if __name__ == '__main__':
    main()
