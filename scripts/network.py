#!/usr/bin/env python3
import argparse
import json
import subprocess
import sys
import time
from glide_network import *


def _pause_terminal():
    try:
        input('Press Enter to close. ')
    except EOFError:
        pass


def main():
    parser = argparse.ArgumentParser(description='Glide LAN discovery and authenticated machine layout')
    parser.add_argument('action', choices=[
        'inventory', 'identity', 'snapshot', 'snapshots', 'restore-snapshot',
        'confirm-addresses', 'validate', 'apply', 'restore', 'deploy',
        'authorize', 'add-peer', 'remove-peer',
    ])
    parser.add_argument('device', nargs='?')
    parser.add_argument('user', nargs='?')
    args = parser.parse_args()
    if args.action == 'authorize':
        failed = False
        try:
            inv = inventory()
            found = next((d for d in inv['devices'] if d['id'] == args.device), None)
            if not found:
                found = next(
                    (m for m in inv['layout']['machines'] if m.get('id') == args.device and m.get('id') != inv['self']['id']),
                    None,
                )
            if not found:
                raise ValueError('Machine is no longer advertised on this LAN. Scan again.')
            check_node(found)
            print(
                f"Authorize Glide on {found['name']} ({found['ip']}) as {found['user']}.\n"
                "SSH will ask you to verify its host identity and authenticate.\n",
                flush=True,
            )
            outcome = subprocess.run(ssh_args(found, interactive=True) + ['true'])
            if outcome.returncode:
                raise ValueError('SSH authorization was not completed')
            # If Glide is already installed there, verify its identity BEFORE mutating it with sudo.
            try:
                precheck = remote(found, 'identity')
            except ValueError:
                precheck = None
            if isinstance(precheck, dict) and precheck.get('fingerprint') and precheck['fingerprint'] != found['fingerprint']:
                close_ssh_control(found)
                raise ValueError('Advertised certificate differs from the authenticated machine')
            print('SSH verified. Installing Glide on the remote Omarchy desktop...', flush=True)
            install_remote(found)
            # Reuse the authenticated SSH connection for subsequent layout updates.
            actual = remote(found, 'identity')
            if actual['fingerprint'] != found['fingerprint']:
                close_ssh_control(found)
                raise ValueError('Advertised certificate differs from the authenticated machine')
            print('Authorized. Return to Glide and add this machine.', flush=True)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            failed = True
            print('Not completed: ' + str(error), flush=True)
        _pause_terminal()
        if failed:
            sys.exit(1)
        return
    if args.action in ('add-peer', 'remove-peer'):
        # Interactive, in a terminal: SSH host-key and sudo prompts need one.
        failed = False
        try:
            if args.action == 'add-peer':
                print('Add a Glide machine on a routed private subnet (for example another VLAN).\n', flush=True)
                ip = args.device or input('Its private IPv4 address: ').strip()
                user = args.user or input(f'Its SSH account [{getpass.getuser()}]: ').strip() or getpass.getuser()
                found = add_manual_peer(ip, user)
                print(f"Added {found['name']}. Return to Glide, select it and choose Add selected.", flush=True)
            else:
                gone = forget_manual_peer(args.device or input('Machine to forget (name, address or id): ').strip())
                print(f"Forgot {gone['name']}.", flush=True)
        except (ValueError, OSError, subprocess.SubprocessError, EOFError) as error:
            failed = True
            print('Not completed: ' + str(error), flush=True)
        _pause_terminal()
        if failed:
            sys.exit(1)
        return
    if args.action in ('inventory', 'identity', 'snapshots'):
        result = {'inventory': inventory, 'identity': identity, 'snapshots': list_snapshots}[args.action]()
    elif args.action == 'confirm-addresses':
        with layout_lock():
            result = confirm_addresses()
    elif args.action == 'restore-snapshot':
        with layout_lock():
            result = restore_snapshot(args.device)
    elif args.action == 'snapshot':
        with layout_lock():
            result = snapshot()
    else:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError('Layout payload is too large')
        data = json.loads(raw)
        with layout_lock():
            if args.action == 'validate':
                if not session_active():
                    raise ValueError('Unlock the desktop first')
                render_config(data, identity())
                result = True
            elif args.action == 'apply':
                result = apply_local(data)
            elif args.action == 'restore':
                restore_local(data)
                result = True
            else:
                if not isinstance(data, dict):
                    raise ValueError('Unsupported layout format')
                data['revision'] = str(time.time_ns())
                result = deploy(data)
    print(json.dumps({'ok': True, 'result': result}))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)}))
        sys.exit(1)
