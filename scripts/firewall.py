#!/usr/bin/env python3
"""Install UFW rules restricted to physical LANs; keep removal commands.

    firewall.py                 LAN rules, plus a rule for each saved routed peer
    firewall.py add-peer IP     allow UDP 4242 from one routed peer's address only
    firewall.py remove-peer IP  delete that peer's rule
    firewall.py remove-all      delete every recorded Glide UFW rule
"""
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from glide_network import PRIVATE, STATE, atomic, ensure_private_dir, interfaces, manual_peers, parse_private_ip, read_json

PEER_COMMENT = 'Omarchy Glide peer'
LAN_COMMENT = 'Omarchy Glide LAN'
_IFACE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}')


def _valid_iface(name):
    return isinstance(name, str) and bool(_IFACE_RE.fullmatch(name))


def _is_private_ip_or_cidr(value, allow_cidr=False):
    if not isinstance(value, str):
        return False
    try:
        if allow_cidr and '/' in value:
            net = ipaddress.ip_network(value, strict=True)
            return net.version == 4 and any(net.subnet_of(p) for p in PRIVATE)
        addr = ipaddress.ip_address(value)
        return addr.version == 4 and any(addr in p for p in PRIVATE)
    except ValueError:
        return False


def valid_owned_rule(rule):
    """Accept ONLY the exact UFW rule token layout Glide emits."""
    if not isinstance(rule, list) or len(rule) != 14 or not all(isinstance(t, str) for t in rule):
        return False
    if (
        rule[0] != 'allow'
        or rule[1] != 'in'
        or rule[2] != 'on'
        or not _valid_iface(rule[3])
        or rule[4] != 'from'
        or rule[6] != 'to'
        or rule[8] != 'port'
        or rule[10] != 'proto'
        or rule[11] != 'udp'
        or rule[12] != 'comment'
    ):
        return False
    src, dst, port, comment = rule[5], rule[7], rule[9], rule[13]
    if comment == PEER_COMMENT:
        return port == '4242' and _is_private_ip_or_cidr(src, allow_cidr=False) and _is_private_ip_or_cidr(dst, allow_cidr=False)
    if comment == LAN_COMMENT:
        if not _is_private_ip_or_cidr(src, allow_cidr=True):
            return False
        if port == '4242':
            return _is_private_ip_or_cidr(dst, allow_cidr=False)
        if port == '5353':
            return dst == 'any'
    return False


def load_owned():
    raw = read_json(STATE / 'firewall-rules.json', [])
    if not isinstance(raw, list):
        return []
    return [rule for rule in raw if valid_owned_rule(rule)]


@contextmanager
def _state_lock():
    ensure_private_dir(STATE)
    with (STATE / 'firewall-rules.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def peer_rule(link, ip):
    """One routed peer, one address, UDP 4242 to the address Glide binds, on its NIC."""
    if not _valid_iface(link.get('name')):
        raise ValueError('Invalid physical network interface name')
    return ['allow', 'in', 'on', link['name'], 'from', str(ip), 'to', link['ip'], 'port', '4242', 'proto', 'udp', 'comment', PEER_COMMENT]


def ufw(*args):
    env = dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C')
    try:
        return subprocess.run(['sudo', 'ufw', *args], check=True, capture_output=True, text=True, env=env).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        print(detail, file=sys.stderr)
        raise SystemExit(exc.returncode or 1)


def active():
    if not shutil.which('ufw'):
        print('No UFW detected. If another firewall is active, allow UDP 4242 from the routed peer only.')
        return False
    if 'Status: active' not in ufw('status'):
        print('UFW is inactive; Glide still binds only its physical LAN address and authenticates peers.')
        return False
    return True


def record(owned, rule, output):
    if ('Rule added' in output or 'Rules updated' in output or 'Skipping adding existing rule' in output) and rule not in owned:
        owned.append(rule)


def add_peer(ip, owned):
    links = interfaces()
    if not links:
        raise SystemExit('No physical LAN connected')
    rule = peer_rule(links[0], parse_private_ip(ip, own={i['ip'] for i in links}))
    output = ufw(*rule)
    print(output.strip())
    record(owned, rule, output)


def remove_peer(ip, owned):
    address = str(parse_private_ip(ip))
    for rule in [r for r in list(owned) if valid_owned_rule(r) and r[13] == PEER_COMMENT and r[5] == address]:
        print(ufw('delete', *rule).strip())
        owned.remove(rule)


def remove_all(owned):
    for rule in list(owned):
        if not valid_owned_rule(rule):
            owned.remove(rule)
            continue
        output = ufw('delete', *rule)
        print(output.strip())
        owned.remove(rule)


def main(argv):
    if len(argv) == 1 and argv[0] == 'remove-all':
        if not shutil.which('ufw'):
            return
        with _state_lock():
            owned = load_owned()
            if not owned:
                (STATE / 'firewall-rules.json').unlink(missing_ok=True)
                return
            try:
                remove_all(owned)
            finally:
                if owned:
                    atomic(STATE / 'firewall-rules.json', json.dumps(owned, indent=2))
                else:
                    (STATE / 'firewall-rules.json').unlink(missing_ok=True)
        return
    if len(argv) not in (0, 2) or (argv and argv[0] not in ('add-peer', 'remove-peer')):
        raise SystemExit(__doc__)
    if argv and argv[0] == 'remove-peer':
        # Deleting persisted rules works even when UFW is temporarily inactive;
        # leaving a rule behind would re-open UDP 4242 when UFW is re-enabled.
        if not shutil.which('ufw'):
            return
        with _state_lock():
            owned = load_owned()
            try:
                remove_peer(argv[1], owned)
            finally:
                atomic(STATE / 'firewall-rules.json', json.dumps(owned, indent=2))
        return
    if not active():
        return
    with _state_lock():
        owned = load_owned()
        try:
            if argv:
                add_peer(argv[1], owned)
            else:
                links = interfaces()
                if not links:
                    raise SystemExit('No physical LAN connected')
                for link in links:
                    if not _valid_iface(link.get('name')):
                        continue
                    for destination, port in [(link['ip'], '4242'), ('any', '5353')]:
                        rule = ['allow', 'in', 'on', link['name'], 'from', link['network'], 'to', destination, 'port', port, 'proto', 'udp', 'comment', LAN_COMMENT]
                        output = ufw(*rule)
                        print(output.strip())
                        record(owned, rule, output)
                for peer in manual_peers():
                    add_peer(peer['ip'], owned)
        finally:
            atomic(STATE / 'firewall-rules.json', json.dumps(owned, indent=2))


if __name__ == '__main__':
    main(sys.argv[1:])
