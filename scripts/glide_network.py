"""Glide's LAN inventory, authenticated layout deployment and saved state."""
from contextlib import contextmanager
import fcntl
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shlex
import socket
import subprocess
import tarfile
import tempfile
import time
import tomllib

CONFIG = Path.home() / '.config/omarchy-glide'
LAN_CONFIG = Path.home() / '.config/lan-mouse/config.toml'
STATE = Path.home() / '.local/state/omarchy/glide'
SERVICE = 'omarchy-glide.service'
PRIVATE = [ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
REMOTE = 'python3 .config/omarchy/plugins/nixfred.glide/scripts/network.py'
REMOTE_FIREWALL = 'python3 .config/omarchy/plugins/nixfred.glide/scripts/firewall.py'
PLUGIN = Path.home() / '.config/omarchy/plugins/nixfred.glide'
MAX_MANUAL = 8
PACKED_SCRIPTS = (
    'disable-screensaver-hotcorner.py',
    'discovery.py',
    'firewall.py',
    'glide-control.py',
    'glide_network.py',
    'network.py',
    'setup.py',
)
_USER_RE = re.compile(r'[a-z_][a-z0-9_-]{0,31}')
_HOST_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9.-]{0,62}')
_ID_RE = re.compile(r'[0-9a-f]{32}')
_FP_RE = re.compile(r'(?:[0-9a-f]{2}:){31}[0-9a-f]{2}')
_MONITOR_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')
_SNAP_RE = re.compile(r'before-layout-\d+\.json')
MAX_SNAPSHOTS = 20


def _runtime_env(base=None):
    env = dict(os.environ if base is None else base)
    runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    env['XDG_RUNTIME_DIR'] = runtime_dir
    bus = Path(runtime_dir) / 'bus'
    if 'DBUS_SESSION_BUS_ADDRESS' not in env and bus.exists():
        env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={bus}'
    return env


def ensure_private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


@contextmanager
def layout_lock():
    ensure_private_dir(CONFIG)
    with (CONFIG / 'layout.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another Glide layout change is already in progress; try again')
        yield lock


def run(argv, **kw):
    env = kw.pop('env', None)
    return subprocess.run(
        argv,
        text=kw.pop('text', True),
        capture_output=True,
        timeout=kw.pop('timeout', 12),
        env=_runtime_env(env),
        **kw,
    )


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent in (CONFIG, STATE, LAN_CONFIG.parent):
        ensure_private_dir(path.parent)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def interfaces():
    result = []
    rows = json.loads(run(['ip', '-j', '-4', 'address', 'show', 'up']).stdout)
    routes = json.loads(run(['ip', '-j', '-4', 'route', 'show', 'default']).stdout)
    preferred = [r.get('dev') for r in sorted(routes, key=lambda r: r.get('metric', 0))]
    for row in rows:
        name = row['ifname']
        # Require actual hardware. Excludes VPN, bridges, containers, loopback.
        if not (Path('/sys/class/net') / name / 'device').exists():
            continue
        for addr in row.get('addr_info', []):
            if addr['scope'] != 'global':
                continue
            ip = ipaddress.ip_address(addr['local'])
            if not any(ip in net for net in PRIVATE):
                continue
            network = ipaddress.ip_network(f"{ip}/{addr['prefixlen']}", strict=False)
            result.append({'name': name, 'index': row['ifindex'], 'ip': str(ip), 'network': str(network)})
    return sorted(result, key=lambda i: preferred.index(i['name']) if i['name'] in preferred else 100)


def on_lan(ip, links=None):
    if not isinstance(ip, str):
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if address.version != 4 or not any(address in net for net in PRIVATE):
        return False
    links = links if links is not None else interfaces()
    if not links:
        return False
    if str(address) in {i['ip'] for i in links}:
        return False
    net = ipaddress.ip_network(links[0]['network'])
    if address not in net:
        return False
    if net.prefixlen < 31 and address in (net.network_address, net.broadcast_address):
        return False
    return True


def parse_private_ip(value, own=()):
    """Return a private (RFC 1918) IPv4 address, or raise ValueError.

    CGNAT (100.64.0.0/10, where Tailscale lives), loopback, link-local,
    unspecified, multicast, public and IPv6 addresses are all refused.
    """
    if not isinstance(value, (str, ipaddress.IPv4Address)):
        raise ValueError('Enter a valid IPv4 address')
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError:
        raise ValueError('Enter a valid IPv4 address')
    if address.version != 4 or not any(address in net for net in PRIVATE):
        raise ValueError('Only private IPv4 addresses (10/8, 172.16/12, 192.168/16) are supported')
    if str(address) in own:
        raise ValueError("That is this machine's own address")
    return address


def routed_via(ip, source):
    """Name the interface the kernel sends from `source` to `ip` through, or ''."""
    try:
        probe = run(['ip', '-j', '-4', 'route', 'get', str(ip), 'from', str(source)])
        rows = json.loads(probe.stdout) if probe.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    # `local`, `broadcast`, `unreachable` and the like are not a path to a peer.
    return str(row.get('dev', '')) if row.get('type', 'unicast') == 'unicast' else ''


def routed_ok(ip, links=None):
    """True when a private `ip` is reached over the physical NIC Glide binds to.

    Glide's engine binds to the first link's address, so a routed peer must
    leave through that same link. A route that exits a VPN or any other
    virtual interface fails here.
    """
    links = links if links is not None else interfaces()
    if not links:
        return False
    try:
        address = parse_private_ip(ip, own={i['ip'] for i in links})
    except ValueError:
        return False
    primary = links[0]
    return routed_via(address, primary['ip']) == primary['name']


def peer_allowed(peer, links=None):
    """Directly attached peers always pass; routed ones only if added by address."""
    if not isinstance(peer, dict):
        return False
    links = links if links is not None else interfaces()
    ip = peer.get('ip', '')
    if on_lan(ip, links):
        return True
    return peer.get('manual') is True and routed_ok(ip, links)


def as_seen_by_peers(layout):
    """The layout as the other machines must judge it.

    A machine added by address is routed from the initiator, and so is the
    initiator from that machine (and anything on the initiator's LAN). Only the
    initiator knows which machines were added by address, so when any were, every
    machine goes out flagged `manual`. A receiver still tries `on_lan` first and
    still checks its own route out of its own physical NIC (`peer_allowed`), so
    the flag widens nothing it does not verify itself. A layout with no
    address-added machine is sent exactly as it is.
    """
    nodes = layout.get('machines', [])
    if not any(isinstance(n, dict) and n.get('manual') is True for n in nodes):
        return layout
    return dict(layout, machines=[dict(n, manual=True) for n in nodes])


def normalize_local_layout(layout, me, links):
    """Strip sticky `manual` flags from self and directly attached LAN peers."""
    cleaned = []
    for node in layout.get('machines', []):
        copy = dict(node)
        if copy.get('id') == me['id'] or on_lan(copy.get('ip', ''), links):
            copy.pop('manual', None)
        cleaned.append(copy)
    return dict(layout, machines=cleaned)


def monitors():
    """Return available Hyprland monitor names, or [] if unavailable."""
    try:
        res = run(['hyprctl', '-i', '0', '-j', 'monitors'], timeout=3)
        if res.returncode:
            return []
        data = json.loads(res.stdout)
        if not isinstance(data, list):
            return []
        return [
            m['name'] for m in data
            if isinstance(m, dict) and isinstance(m.get('name'), str) and _MONITOR_RE.fullmatch(m['name'])
        ]
    except (ValueError, OSError, TypeError, subprocess.SubprocessError):
        return []


def session_active_probe():
    """Return True if unlocked local desktop is active, False if locked/inactive, or None on probe error."""
    try:
        if run(['systemctl', '--user', 'is-active', '--quiet', 'graphical-session.target'], timeout=4).returncode:
            return False
        monitors = json.loads(run(['hyprctl', '-i', '0', '-j', 'monitors'], timeout=4).stdout)
        # Hyprland reports solitaryBlockedBy as null when nothing blocks direct
        # scanout, so default it rather than trusting the key to hold a list.
        if not monitors or any('LOCK' in (m.get('solitaryBlockedBy') or []) for m in monitors):
            return False
        sessions = run(['loginctl', 'list-sessions', '--no-legend'], timeout=4).stdout.splitlines()
        for line in sessions:
            cols = line.split()
            if len(cols) < 3 or cols[1] != str(os.getuid()):
                continue
            props = run(
                ['loginctl', 'show-session', cols[0], '-p', 'Remote', '-p', 'Active', '-p', 'LockedHint'],
                timeout=4,
            ).stdout
            values = dict(x.split('=', 1) for x in props.splitlines() if '=' in x)
            if values.get('Active') == 'yes' and values.get('Remote') == 'no' and values.get('LockedHint') == 'no':
                return True
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return None
    return False


def session_active():
    return bool(session_active_probe())


_DIGEST_CACHE = {}


def certificate_digest(pem):
    """Hash the machine certificate once per revision.

    Discovery calls identity() every few seconds; the certificate is written
    once at setup and read-only afterwards, so key the cache on its identity
    and mtime and re-run openssl only when the file actually changes.
    """
    try:
        stamp = pem.stat()
    except OSError:
        raise ValueError("Start Glide once to create this machine's identity.")
    key = (stamp.st_ino, stamp.st_mtime_ns, stamp.st_size)
    if key not in _DIGEST_CACHE:
        cert = run(['openssl', 'x509', '-in', str(pem), '-outform', 'DER'], text=False)
        if cert.returncode:
            raise ValueError("Start Glide once to create this machine's identity.")
        _DIGEST_CACHE.clear()
        _DIGEST_CACHE[key] = hashlib.sha256(cert.stdout).hexdigest()
    return _DIGEST_CACHE[key]


def identity(links=None):
    pem = Path.home() / '.config/lan-mouse/lan-mouse.pem'
    digest = certificate_digest(pem)
    fingerprint = ':'.join(digest[n:n + 2] for n in range(0, 64, 2))
    links = links if links is not None else interfaces()
    return {
        'id': digest[:32],
        'name': socket.gethostname(),
        'user': getpass.getuser(),
        'fingerprint': fingerprint,
        'ip': links[0]['ip'] if links else '',
        'interface': links[0]['name'] if links else '',
        'active': session_active(),
        'version': 1,
    }


def model(me=None):
    me = me if me is not None else identity()
    saved = read_json(CONFIG / 'layout.json', {'version': 1, 'revision': '', 'machines': []})
    if not isinstance(saved, dict) or not isinstance(saved.get('machines'), list):
        saved = {'version': 1, 'revision': '', 'machines': []}
    machines = [dict(m) for m in saved['machines'] if isinstance(m, dict)]
    if not machines:
        saved['machines'] = [dict(me, x=0, y=0)]
        return saved
    refreshed = []
    found_self = False
    for node in machines:
        if node.get('id') == me['id']:
            found_self = True
            updated = dict(node)
            updated['name'] = me['name']
            updated['user'] = me['user']
            updated['fingerprint'] = me['fingerprint']
            if me.get('ip'):
                updated['ip'] = me['ip']
            updated['active'] = me.get('active', True)
            updated.pop('manual', None)
            refreshed.append(updated)
        else:
            refreshed.append(node)
    if not found_self:
        if len(refreshed) == 1:
            refreshed = [dict(me, x=0, y=0)]
        else:
            # Certificate regeneration changes id; recover the previous self slot if uniquely matched,
            # otherwise place this machine in the first free grid cell so Apply is never stranded.
            same_host = [
                idx for idx, n in enumerate(refreshed)
                if n.get('name') == me['name'] and n.get('user') == me['user']
            ]
            if len(same_host) == 1:
                idx = same_host[0]
                slot = refreshed[idx]
                updated = dict(slot)
                updated.update(
                    id=me['id'],
                    name=me['name'],
                    user=me['user'],
                    fingerprint=me['fingerprint'],
                    active=me.get('active', True),
                )
                if me.get('ip'):
                    updated['ip'] = me['ip']
                updated.pop('manual', None)
                refreshed[idx] = updated
            else:
                occupied = {(n.get('x'), n.get('y')) for n in refreshed}
                free = next(
                    ((x, y) for y in range(3) for x in range(5) if (x, y) not in occupied),
                    (0, 0),
                )
                refreshed.insert(0, dict(me, x=free[0], y=free[1]))
    saved = dict(saved, machines=refreshed)
    return saved


def check_node(node):
    """Reject a machine record whose identity, name, account or address is malformed."""
    if not isinstance(node, dict):
        raise ValueError('Invalid machine record')
    for key in ('id', 'fingerprint', 'name', 'user', 'ip'):
        if not isinstance(node.get(key), str):
            raise ValueError(f'Invalid machine {key}')
    if not _ID_RE.fullmatch(node['id']):
        raise ValueError('Invalid device identity')
    if not _FP_RE.fullmatch(node['fingerprint']):
        raise ValueError('Invalid certificate fingerprint')
    if node['id'] != node['fingerprint'].replace(':', '')[:32]:
        raise ValueError('Device identity does not match certificate')
    if not _HOST_RE.fullmatch(node['name']):
        raise ValueError('Invalid host name')
    if not _USER_RE.fullmatch(node['user']):
        raise ValueError('Invalid account name')
    try:
        addr = ipaddress.ip_address(node['ip'])
    except ValueError:
        raise ValueError('Only private physical LAN IPv4 addresses are supported')
    if addr.version != 4 or not any(addr in n for n in PRIVATE):
        raise ValueError('Only private physical LAN IPv4 addresses are supported')
    # A routed (non-attached) peer is only ever one the user added by address.
    if 'manual' in node and type(node['manual']) is not bool:
        raise ValueError('Invalid manual-peer flag')


def validate_layout(layout):
    if not isinstance(layout, dict) or type(layout.get('version')) is not int or layout['version'] != 1:
        raise ValueError('Unsupported layout format')
    nodes = layout.get('machines', [])
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 9:
        raise ValueError('Use between one and nine machines')
    ids, cells, ips = set(), set(), set()
    for node in nodes:
        check_node(node)
        x, y = node.get('x'), node.get('y')
        if type(x) is not int or type(y) is not int or not -2 <= x <= 2 or not -1 <= y <= 1:
            raise ValueError('Place machines inside the visible grid')
        if node['id'] in ids or (x, y) in cells:
            raise ValueError('Each machine needs its own grid position')
        if node['ip'] in ips:
            raise ValueError('Each machine must have a unique IP address')
        ids.add(node['id'])
        cells.add((x, y))
        ips.add(node['ip'])
    # Every machine must be reachable via row/column neighbors.
    reached = {nodes[0]['id']}
    while True:
        previous = len(reached)
        for node in nodes:
            if node['id'] in reached:
                reached.update(n['id'] for n in neighbors(node, nodes).values())
        if len(reached) == previous:
            break
    if len(reached) != len(nodes):
        raise ValueError('Align each machine with another in a row or column')
    return nodes


def neighbors(node, nodes):
    result = {}
    for other in nodes:
        dx, dy = other['x'] - node['x'], other['y'] - node['y']
        if dx == dy == 0 or (dx and dy):
            continue
        side = ('right' if dx > 0 else 'left') if dx else ('bottom' if dy > 0 else 'top')
        distance = abs(dx) + abs(dy)
        if side not in result or distance < abs(result[side]['x'] - node['x']) + abs(result[side]['y'] - node['y']):
            result[side] = other
    return result


def render_config(layout, me):
    nodes = validate_layout(layout)
    local = next((n for n in nodes if n['id'] == me['id']), None)
    if not local:
        raise ValueError('This machine must be in the layout')
    if local['fingerprint'] != me['fingerprint'] or local['ip'] != me['ip']:
        raise ValueError("This machine's LAN address changed; scan again")
    links = interfaces()
    for node in nodes:
        if node['id'] != me['id'] and not peer_allowed(node, links):
            if node.get('manual') is True:
                raise ValueError(f"{node['name']} is not reachable through this machine's physical LAN interface")
            raise ValueError(f"{node['name']} is outside this machine's directly attached LAN")
    peers = neighbors(local, nodes)
    lines = [
        '# Managed by Omarchy Glide; use the Glide layout editor.',
        'port = 4242',
        'capture_backend = "layer-shell"',
        'emulation_backend = "wlroots"',
        'release_bind = ["KeyLeftCtrl", "KeyLeftShift", "KeyEsc"]',
        'bind_address = ' + json.dumps(me['ip']),
        'allowed_peer_ips = ' + json.dumps([n['ip'] for n in peers.values()]),
    ]
    exit_monitor = local.get('exit_monitor')
    if isinstance(exit_monitor, str) and exit_monitor.strip():
        if not _MONITOR_RE.fullmatch(exit_monitor.strip()):
            raise ValueError('Invalid exit monitor name')
        lines.append('exit_monitor = ' + json.dumps(exit_monitor.strip()))
    lines.extend([
        '',
        '[authorized_fingerprints]',
    ])
    for peer in peers.values():
        lines.append(json.dumps(peer['fingerprint']) + ' = ' + json.dumps(peer['name']))
    lines.extend(['', '[peer_fingerprints]'])
    for peer in peers.values():
        lines.append(json.dumps(peer['ip']) + ' = ' + json.dumps(peer['fingerprint']))
    for side, peer in peers.items():
        # No hostname in the engine config: DNS must not introduce a VPN/public address.
        lines.extend([
            '',
            '[[clients]]',
            'position = ' + json.dumps(side),
            'ips = ' + json.dumps([peer['ip']]),
            'port = 4242',
            'activate_on_startup = true',
        ])
    content = '\n'.join(lines) + '\n'
    tomllib.loads(content)
    return content


def snapshot():
    cfg = LAN_CONFIG.read_text()
    active = run(['systemctl', '--user', 'is-active', '--quiet', SERVICE]).returncode == 0
    return {
        'config': cfg,
        'config_sha256': hashlib.sha256(cfg.encode()).hexdigest(),
        'layout': read_json(CONFIG / 'layout.json', None),
        'active': active,
    }


def apply_local(layout):
    expected_sha = None
    if isinstance(layout, dict) and '_expected_config_sha256' in layout:
        expected_sha = layout['_expected_config_sha256']
        layout = {k: v for k, v in layout.items() if k != '_expected_config_sha256'}
    links = interfaces()
    me = identity(links)
    if not me['active']:
        raise ValueError('Pairing requires an active, unlocked local desktop session')
    content = render_config(layout, me)
    old = snapshot()
    if expected_sha is not None and old.get('config_sha256') != expected_sha:
        raise ValueError('Another Glide layout change happened while applying; scan again')
    stored_layout = normalize_local_layout(layout, me, links)
    atomic(STATE / ('before-layout-' + str(time.time_ns()) + '.json'), json.dumps(old))
    _prune_snapshots()
    atomic(LAN_CONFIG, content)
    atomic(CONFIG / 'layout.json', json.dumps(stored_layout, indent=2))
    # Preserve a user's paused state across a layout edit.
    if old['active']:
        check = run(['systemctl', '--user', 'restart', SERVICE])
        if check.returncode:
            raise ValueError('Could not restart sharing: ' + check.stderr.strip())
    return old


def restore_local(old):
    if not isinstance(old, dict) or not isinstance(old.get('config'), str):
        raise ValueError('Invalid recovery snapshot')
    if not session_active():
        raise ValueError('Unlock the desktop before restoring a layout')
    if 'Managed by Omarchy Glide' not in old['config']:
        raise ValueError('Recovery snapshot is not a Glide configuration')
    tomllib.loads(old['config'])
    if old.get('layout') is not None:
        validate_layout(old['layout'])
    atomic(LAN_CONFIG, old['config'])
    if old.get('layout') is not None:
        atomic(CONFIG / 'layout.json', json.dumps(old['layout'], indent=2))
    else:
        (CONFIG / 'layout.json').unlink(missing_ok=True)
    if old.get('active') is True:
        check = run(['systemctl', '--user', 'restart', SERVICE])
        if check.returncode:
            raise ValueError('Could not restart sharing during recovery: ' + check.stderr.strip())
    elif old.get('active') is False:
        run(['systemctl', '--user', 'stop', SERVICE])
    else:
        run(['systemctl', '--user', 'try-restart', SERVICE])


def _control_path():
    ensure_private_dir(CONFIG)
    return str(CONFIG / 'ssh-%C')


def ssh_args(peer, interactive=False, tty=False):
    if not isinstance(peer, dict):
        raise ValueError('Invalid peer record')
    user = peer.get('user')
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise ValueError('Invalid account name')
    ip = str(parse_private_ip(peer.get('ip', '')))
    links = interfaces()
    if not links or not peer_allowed(peer, links):
        raise ValueError('Peer is not on a physical LAN')
    trust_all = read_json(CONFIG / 'trust.json', {})
    trust = trust_all.get(peer.get('id', ''), {}) if isinstance(trust_all, dict) else {}
    alias = trust.get('alias', ip) if isinstance(trust, dict) else ip
    if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]+', alias):
        raise ValueError('Invalid SSH host identity')
    control = _control_path()
    args = [
        'ssh',
        '-o', 'HostName=' + ip,
        '-o', 'Port=22',
        '-o', 'BindAddress=' + links[0]['ip'],
        '-o', 'ProxyJump=none',
        '-o', 'ProxyCommand=none',
        '-o', 'PermitLocalCommand=no',
        '-o', 'ForwardAgent=no',
        '-o', 'ForwardX11=no',
        '-o', 'Tunnel=no',
        '-o', 'RemoteCommand=none',
        '-o', 'ClearAllForwardings=yes',
        '-o', 'ControlMaster=auto',
        '-o', 'ControlPersist=600',
        '-o', f'ControlPath="{control}"',
        '-o', 'ConnectTimeout=5',
        '-o', 'ConnectionAttempts=1',
        '-o', 'StrictHostKeyChecking=' + ('ask' if interactive else 'yes'),
        '-o', 'HostKeyAlias=' + alias,
        '-o', 'UserKnownHostsFile=~/.ssh/known_hosts',
    ]
    if not interactive:
        args += ['-o', 'BatchMode=yes']
    if tty:
        args += ['-tt']
    else:
        args += ['-o', 'RequestTTY=no']
    return args + ['--', user + '@' + ip]


def close_ssh_control(peer):
    """Best-effort close of any cached ControlMaster socket for `peer`."""
    try:
        user = peer.get('user', '')
        ip = str(parse_private_ip(peer.get('ip', '')))
        if not isinstance(user, str) or not _USER_RE.fullmatch(user):
            return
        control = _control_path()
        run(
            ['ssh', '-O', 'exit', '-o', f'ControlPath="{control}"', '-o', 'HostName=' + ip, '-o', 'Port=22', '--', user + '@' + ip],
            timeout=5,
        )
    except (ValueError, OSError, subprocess.SubprocessError):
        pass


def remote(peer, action, payload=None):
    if action not in ('identity', 'snapshot', 'validate', 'apply', 'restore'):
        raise ValueError('Invalid remote action')
    try:
        response = run(
            ssh_args(peer) + [REMOTE + ' ' + action],
            input=json.dumps(payload) if payload is not None else '',
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{peer['name']}: SSH request timed out")
    try:
        data = json.loads(response.stdout)
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get('ok') is False:
        raise ValueError(f"{peer['name']}: " + str(data.get('error', 'request failed')))
    if response.returncode:
        raise ValueError(
            f"{peer['name']}: SSH authorization required or peer unavailable. " + response.stderr.strip()[-350:]
        )
    if not isinstance(data, dict) or not data.get('ok'):
        raise ValueError(f"{peer['name']}: install Glide on the remote machine first")
    return data['result']


def _bundle_files():
    files = [
        (Path.home() / '.local/bin/omarchy-glide-engine', 'omarchy-glide-engine'),
        (PLUGIN / 'Layout.qml', 'Layout.qml'),
        (PLUGIN / 'manifest.json', 'manifest.json'),
        (PLUGIN / 'assets/glide-icon.png', 'assets/glide-icon.png'),
        (PLUGIN / 'remote-install.sh', 'remote-install.sh'),
    ]
    for script in PACKED_SCRIPTS:
        files.append((PLUGIN / 'scripts' / script, 'scripts/' + script))
    for unit in ('omarchy-glide.service', 'omarchy-glide-discovery.service', 'omarchy-glide-idle.service'):
        unit_src = PLUGIN / unit
        if not unit_src.exists():
            unit_src = Path.home() / '.config/systemd/user' / unit
        files.append((unit_src, unit))
    return files


def install_remote(peer):
    """Install the already-built Omarchy bundle after SSH host verification."""
    local_arch = platform.machine()
    try:
        arch_probe = run(ssh_args(peer) + ['uname -m'], timeout=15)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{peer['name']}: timed out checking remote architecture")
    if arch_probe.returncode:
        raise ValueError(f"{peer['name']}: could not check remote architecture")
    remote_arch = arch_probe.stdout.strip()
    if remote_arch and local_arch and remote_arch != local_arch:
        raise ValueError(
            f"{peer['name']}: architecture mismatch ({remote_arch} != {local_arch}); build Glide locally on {peer['name']}"
        )

    try:
        made = run(
            ssh_args(peer) + ['umask 077 && mkdir -p "$HOME/.local/share" && mktemp -d "$HOME/.local/share/omarchy-glide-install.XXXXXX"'],
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{peer['name']}: timed out creating the remote Glide staging directory")
    staging = made.stdout.strip().splitlines()[-1] if made.stdout.strip() else ''
    if made.returncode or not staging or 'omarchy-glide-install.' not in staging:
        raise ValueError(f"{peer['name']}: could not create the remote Glide staging directory")

    def cleanup_staging():
        try:
            run(ssh_args(peer) + [f'rm -rf -- {shlex.quote(staging)}'], timeout=15)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass

    command = ssh_args(peer) + [f'tar -xzf - -C {shlex.quote(staging)}']
    pipe = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    transfer_ok = False
    try:
        with tarfile.open(fileobj=pipe.stdin, mode='w:gz') as archive:
            for source, name in _bundle_files():
                if not source.exists():
                    raise ValueError(f'Local Glide file is missing: {source}')
                archive.add(source, arcname=name)
        pipe.stdin.close()
        try:
            rc = pipe.wait(timeout=40)
        except subprocess.TimeoutExpired:
            pipe.kill()
            pipe.wait()
            raise ValueError(f"{peer['name']}: bundle transfer timed out")
        error = pipe.stderr.read().decode(errors='replace')[-300:] if pipe.stderr else ''
        if rc:
            raise ValueError(f"{peer['name']}: bundle transfer failed: {error}")
        transfer_ok = True
    except BrokenPipeError:
        pipe.kill()
        pipe.wait()
        error = pipe.stderr.read().decode(errors='replace')[-300:] if pipe.stderr else ''
        raise ValueError(f"{peer['name']}: bundle transfer failed: {error}")
    finally:
        if pipe.stdin and not pipe.stdin.closed:
            try:
                pipe.stdin.close()
            except OSError:
                pass
        if pipe.poll() is None:
            pipe.kill()
            pipe.wait()
        if pipe.stderr and not pipe.stderr.closed:
            pipe.stderr.close()
        if not transfer_ok:
            cleanup_staging()

    print('Installing Glide on the remote Omarchy desktop. SSH may ask for its sudo password...', flush=True)
    try:
        installed = subprocess.run(
            ssh_args(peer, interactive=True, tty=True) + [f'bash {shlex.quote(staging + "/remote-install.sh")} {shlex.quote(staging)}'],
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        cleanup_staging()
        raise ValueError(f"{peer['name']}: remote Glide installation timed out")
    if installed.returncode:
        cleanup_staging()
        raise ValueError(f"{peer['name']}: remote Glide installation failed")
    return 'Remote Glide installation completed.'


def deploy(layout):
    nodes = validate_layout(layout)
    me = identity()
    if not me['active']:
        raise ValueError('Unlock this desktop before changing its layout')
    render_config(layout, me)
    peers = [n for n in nodes if n['id'] != me['id']]
    previous = model()
    removed = [
        n for n in previous['machines']
        if isinstance(n, dict) and n.get('id') != me['id'] and n.get('id') not in {x['id'] for x in nodes}
    ]
    sent = as_seen_by_peers(layout)
    targets = [(n, sent) for n in peers]
    backups = []
    for peer, proposed in targets:
        actual = remote(peer, 'identity')
        if actual['id'] != peer['id'] or actual['fingerprint'] != peer['fingerprint']:
            raise ValueError(f"{peer['name']}: device identity changed; reauthorize it")
        if not actual['active']:
            raise ValueError(f"{peer['name']}: log in and unlock its desktop first")
        remote(peer, 'validate', proposed)
        backups.append((peer, remote(peer, 'snapshot')))
    done = []
    own_backup = snapshot()
    local_touched = False
    try:
        for (peer, proposed), (_, old_snap) in zip(targets, backups):
            done.append(peer)
            payload = dict(proposed)
            if isinstance(old_snap, dict) and isinstance(old_snap.get('config_sha256'), str):
                payload['_expected_config_sha256'] = old_snap['config_sha256']
            remote(peer, 'apply', payload)
        local_touched = True
        apply_local(layout)
    except Exception as exc:
        failures = []
        if local_touched:
            try:
                restore_local(own_backup)
            except Exception as recovery:
                failures.append(str(recovery))
        for peer, old in backups:
            if peer in done:
                try:
                    remote(peer, 'restore', old)
                except Exception as recovery:
                    failures.append(str(recovery))
        raise ValueError(
            str(exc) + ('; Recovery requires attention: ' + '; '.join(failures) if failures else '; prior layout restored')
        )
    # Removed machines become standalone, revoking their old trusted neighbors too.
    # Best-effort after local/active peers succeed so an offline or decommissioned
    # peer never blocks removing it and revoking its access locally.
    warnings = []
    warnings.extend(reconcile_firewall_warnings(layout, me, interfaces()))
    for peer in removed:
        try:
            check_node(peer)
            standalone_node = {k: v for k, v in peer.items() if k != 'manual'} | {'x': 0, 'y': 0}
            proposed = {'version': 1, 'machines': [standalone_node]}
            actual = remote(peer, 'identity')
            if actual['id'] != peer['id'] or actual['fingerprint'] != peer['fingerprint']:
                warnings.append(f"{peer['name']}: identity changed; removed locally only")
                continue
            if not actual['active']:
                warnings.append(f"{peer['name']}: desktop locked; removed locally only")
                continue
            remote(peer, 'validate', proposed)
            remote(peer, 'apply', proposed)
        except Exception as err:
            warnings.append(f"{peer.get('name', 'removed peer')}: could not clear its remote layout ({err}); removed locally")
    if warnings:
        return dict(layout, warnings=warnings)
    return layout


def _prune_snapshots():
    try:
        files = sorted(
            (p for p in STATE.glob('before-layout-*.json') if _SNAP_RE.fullmatch(p.name)),
            key=lambda p: p.name,
            reverse=True,
        )
        for stale in files[MAX_SNAPSHOTS:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def list_snapshots():
    """Return up to MAX_SNAPSHOTS saved pre-apply layout snapshots, newest first."""
    if not STATE.exists():
        return []
    out = []
    files = sorted(
        (p for p in STATE.glob('before-layout-*.json') if _SNAP_RE.fullmatch(p.name)),
        key=lambda p: p.name,
        reverse=True,
    )
    for path in files[:MAX_SNAPSHOTS]:
        try:
            snap = json.loads(path.read_text())
            if not isinstance(snap, dict):
                continue
            lay = snap.get('layout')
            machines = lay.get('machines', []) if isinstance(lay, dict) and isinstance(lay.get('machines'), list) else []
            ns_part = path.name.removeprefix('before-layout-').removesuffix('.json')
            ts = int(ns_part) // 1_000_000_000 if ns_part.isdigit() else int(path.stat().st_mtime)
            out.append({
                'name': path.name,
                'ts': ts,
                'machines': len(machines),
                'sha256': str(snap.get('config_sha256', ''))[:12],
            })
        except (OSError, ValueError, TypeError):
            continue
    return out


def restore_snapshot(name):
    """Restore a named snapshot from STATE into local config and layout."""
    if not isinstance(name, str) or not _SNAP_RE.fullmatch(name):
        raise ValueError('Invalid snapshot name')
    path = STATE / name
    if not path.is_file():
        raise ValueError('Snapshot not found')
    snap = json.loads(path.read_text())
    restore_local(snap)
    return {'restored': name}


def reconcile_firewall_warnings(layout, me, links):
    """Check whether routed peers in the layout have local UFW rules recorded; reconcile if sudo cached, else warn."""
    warnings = []
    owned = read_json(STATE / 'firewall-rules.json', [])
    if not isinstance(owned, list):
        owned = []
    recorded_ips = {
        r[5] for r in owned
        if isinstance(r, list) and len(r) == 14 and r[13] == 'Omarchy Glide peer'
    }
    needed_ips = {
        n['ip'] for n in layout.get('machines', [])
        if isinstance(n, dict) and n.get('id') != me['id'] and n.get('ip') and not on_lan(n['ip'], links)
    }
    missing = sorted(needed_ips - recorded_ips)
    if missing:
        sudo_ok = run(['sudo', '-n', 'true'], timeout=2).returncode == 0
        still_missing = []
        for ip in missing:
            if sudo_ok:
                try:
                    firewall('add-peer', ip)
                    continue
                except (ValueError, OSError):
                    pass
            still_missing.append(ip)
        if still_missing:
            warnings.append('Firewall rules missing for routed peer(s): ' + ', '.join(still_missing) + ' (run firewall.py)')
    return warnings


def confirm_addresses():
    """Verify unverified mDNS IP changes over SSH before writing them to layout.json."""
    inv = inventory()
    changes = inv.get('unverified_changes') or []
    if not changes:
        return {'confirmed': [], 'failed': []}
    saved = read_json(CONFIG / 'layout.json', None)
    if not isinstance(saved, dict) or not isinstance(saved.get('machines'), list):
        return {'confirmed': [], 'failed': []}
    machines = [dict(m) for m in saved['machines'] if isinstance(m, dict)]
    confirmed = []
    failed = []
    for ch in changes:
        node = next((m for m in machines if m.get('id') == ch['id']), None)
        if not node:
            continue
        candidate = dict(node, ip=ch['new_ip'])
        try:
            check_node(candidate)
            actual = remote(candidate, 'identity')
            if (
                actual.get('id') != node['id']
                or actual.get('fingerprint') != node['fingerprint']
                or actual.get('ip') != ch['new_ip']
            ):
                raise ValueError('SSH identity did not match advertised address')
            node['ip'] = ch['new_ip']
            if actual.get('name') and _HOST_RE.fullmatch(actual['name']):
                node['name'] = actual['name']
            confirmed.append(ch)
        except Exception as exc:
            failed.append({'name': ch['name'], 'new_ip': ch['new_ip'], 'error': str(exc)})
    if confirmed:
        atomic(CONFIG / 'layout.json', json.dumps(dict(saved, machines=machines), indent=2))
    return {'confirmed': confirmed, 'failed': failed}


def manual_peers():
    """Peers the user added by address; malformed saved entries are ignored."""
    rows = read_json(CONFIG / 'manual-peers.json', [])
    peers = []
    for row in rows if isinstance(rows, list) else []:
        try:
            if not isinstance(row, dict):
                continue
            check_node(row)
            entry = {k: row[k] for k in ('id', 'name', 'user', 'fingerprint', 'ip')} | {'manual': True}
            if 'added_from' in row:
                try:
                    entry['added_from'] = str(parse_private_ip(row['added_from']))
                except ValueError:
                    pass
            peers.append(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return peers[:MAX_MANUAL]


def save_manual_peer(peer):
    check_node(peer)
    existing = manual_peers()
    kept = [p for p in existing if p['id'] != peer['id'] and p['ip'] != peer['ip']]
    if len(kept) >= MAX_MANUAL:
        raise ValueError(f'At most {MAX_MANUAL} addresses can be saved; forget one first')
    entry = {k: peer[k] for k in ('id', 'name', 'user', 'fingerprint', 'ip')} | {'manual': True}
    if 'added_from' in peer and peer['added_from']:
        entry['added_from'] = str(parse_private_ip(peer['added_from']))
    atomic(CONFIG / 'manual-peers.json', json.dumps(kept + [entry], indent=2))


def firewall(action, ip):
    """Add or remove the single-address UFW rule for a manual peer (sudo, interactive)."""
    done = subprocess.run(['python3', str(Path(__file__).with_name('firewall.py')), action, str(ip)])
    if done.returncode:
        raise ValueError('Could not update the firewall rule for that address')


def remote_firewall(peer, action, ip):
    """Add or remove the far machine's single-address rule for `ip` (this machine).

    Omarchy's UFW denies incoming traffic by default, and the far machine's LAN
    rule only covers its own subnet, so without this it drops the routed
    initiator's UDP 4242. Runs over a TTY because `sudo` may prompt there.
    """
    if action not in ('add-peer', 'remove-peer'):
        raise ValueError('Invalid firewall action')
    command = f'{REMOTE_FIREWALL} {action} {parse_private_ip(ip)}'
    try:
        done = subprocess.run(ssh_args(peer, interactive=True, tty=True) + [command], timeout=120)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{peer['name']}: timed out updating its firewall")
    if done.returncode:
        raise ValueError(f"{peer['name']}: could not update its firewall rule for this machine")


def forget_manual_peer(which, say=print):
    """Drop a saved address by id, address or name; return the removed entry."""
    with layout_lock():
        peers = manual_peers()
        match = next((p for p in peers if which in (p['id'], p['ip'], p['name'])), None)
        if not match:
            raise ValueError('No saved address matches that machine')
        if any(n.get('id') == match['id'] for n in model()['machines']):
            raise ValueError(f"{match['name']} is still in the layout; remove it and apply the layout first")
        # Rule first: if it cannot be removed the entry stays, so the forget can be retried.
        firewall('remove-peer', match['ip'])
        # The far machine may be off or unreachable by now; its rule only admits this address.
        far_ips = []
        for candidate in (match.get('added_from'), identity()['ip']):
            if candidate and candidate not in far_ips:
                try:
                    far_ips.append(str(parse_private_ip(candidate)))
                except ValueError:
                    pass
        if not far_ips:
            say(
                f"Could not determine this machine's LAN address to remove {match['name']}'s firewall rule. "
                f"On {match['name']}, run: python3 ~/.config/omarchy/plugins/nixfred.glide/scripts/firewall.py "
                f"remove-peer <this machine's previous LAN IP>"
            )
        else:
            for own in far_ips:
                try:
                    remote_firewall(match, 'remove-peer', own)
                except (ValueError, OSError) as error:
                    say(
                        f"Could not remove {match['name']}'s rule for this machine ({error}). "
                        f"On {match['name']}, run: python3 ~/.config/omarchy/plugins/nixfred.glide/scripts/firewall.py "
                        f"remove-peer {own}"
                    )
        atomic(CONFIG / 'manual-peers.json', json.dumps([p for p in peers if p['id'] != match['id']], indent=2))
        return match


def add_manual_peer(ip, user, say=print):
    """Pair a peer on a routed private subnet without mDNS discovery.

    The identity comes from the peer itself over SSH after interactive host-key
    verification, never from the network. Nothing is saved unless every step passes.
    """
    links = interfaces()
    me = identity()
    address = parse_private_ip(ip, own={i['ip'] for i in links})
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise ValueError('Invalid account name')
    if not peer_allowed({'ip': str(address), 'manual': True}, links):
        raise ValueError(
            "That address is not reached through this machine's physical LAN interface (VPN and virtual routes are refused)"
        )
    existing = manual_peers()
    if len([p for p in existing if p['ip'] != str(address)]) >= MAX_MANUAL:
        raise ValueError(f'At most {MAX_MANUAL} addresses can be saved; forget one first')
    peer = {'id': '', 'name': 'new peer', 'user': user, 'ip': str(address), 'manual': True}
    say("SSH will ask you to verify that machine's host identity and log in.\n")
    if subprocess.run(ssh_args(peer, interactive=True) + ['true']).returncode:
        raise ValueError('SSH authorization was not completed')
    say('SSH verified. Installing Glide on the remote Omarchy desktop...')
    install_remote(peer)
    try:
        actual = remote(peer, 'identity')
        found = {k: actual.get(k) for k in ('id', 'name', 'user', 'fingerprint')} | {
            'ip': str(address),
            'manual': True,
            'added_from': me['ip'],
        }
        check_node(found)
        if actual.get('ip') != str(address):
            raise ValueError('That machine does not use the address you entered for Glide')
        if found['user'] != user:
            raise ValueError('The remote account differs from the one you entered')
        if found['id'] == me['id'] or found['fingerprint'] == me['fingerprint']:
            raise ValueError('That address is this machine')
        if len([p for p in existing if p['id'] != found['id'] and p['ip'] != found['ip']]) >= MAX_MANUAL:
            raise ValueError(f'At most {MAX_MANUAL} addresses can be saved; forget one first')
    except Exception:
        close_ssh_control(peer)
        raise

    say('Opening UDP 4242 for this machine on the other one. It may ask for its sudo password...')
    remote_firewall(found, 'add-peer', me['ip'])
    try:
        firewall('add-peer', address)
    except Exception:
        try:
            remote_firewall(found, 'remove-peer', me['ip'])
        except (ValueError, OSError) as rollback_err:
            say(
                f"Could not roll back {found['name']}'s firewall rule ({rollback_err}). "
                f"On {found['name']}, run: python3 ~/.config/omarchy/plugins/nixfred.glide/scripts/firewall.py "
                f"remove-peer {me['ip']}"
            )
        raise
    try:
        save_manual_peer(found)
    except Exception:
        try:
            firewall('remove-peer', address)
        except (ValueError, OSError):
            pass
        try:
            remote_firewall(found, 'remove-peer', me['ip'])
        except (ValueError, OSError):
            pass
        raise
    # If this peer replaced a previous entry with the same id at a different IP, clean up the old local rule.
    for old_peer in existing:
        if old_peer['id'] == found['id'] and old_peer['ip'] != found['ip']:
            try:
                firewall('remove-peer', old_peer['ip'])
            except (ValueError, OSError):
                pass
    return found


def manual_devices(me, links):
    """Saved addresses as panel devices, flagged with whether they are reachable now."""
    return [dict(p, active=True, reachable=peer_allowed(p, links)) for p in manual_peers() if p['id'] != me['id']]


def inventory():
    links = interfaces()
    me = identity(links)
    manual = manual_devices(me, links)
    manual_ids = {d['id'] for d in manual}
    cached = read_json(CONFIG / 'discovery.json', {})
    raw_discovered = (
        cached.get('devices', [])
        if isinstance(cached, dict) and time.time() - cached.get('updated', 0) < 20
        else []
    )
    discovered = []
    for d in raw_discovered if isinstance(raw_discovered, list) else []:
        try:
            check_node(d)
        except ValueError:
            continue
        if d['id'] == me['id'] or d['id'] in manual_ids or not on_lan(d['ip'], links):
            continue
        discovered.append(dict(d))
    # Verified manual peers always take precedence over unauthenticated mDNS entries.
    devices = manual + discovered

    raw_saved = read_json(CONFIG / 'layout.json', None)
    raw_machines = raw_saved.get('machines', []) if isinstance(raw_saved, dict) and isinstance(raw_saved.get('machines'), list) else []
    saved = model(me)
    by_id = {d['id']: d for d in discovered}
    updated_machines = []
    unverified_changes = []
    for node in saved['machines']:
        updated = dict(node)
        updated.pop('ip_unverified', None)
        live = by_id.get(updated.get('id'))
        if live and updated.get('manual') is not True and live.get('fingerprint') == updated.get('fingerprint'):
            # Never silently rewrite IP or SSH user from unauthenticated mDNS; flag IP changes for SSH confirmation.
            if live['ip'] != updated.get('ip'):
                updated['ip_unverified'] = live['ip']
                unverified_changes.append({
                    'id': updated['id'],
                    'name': updated['name'],
                    'old_ip': updated.get('ip', ''),
                    'new_ip': live['ip'],
                })
            updated['name'] = live['name']
        updated_machines.append(updated)
    saved = dict(saved, machines=updated_machines)
    layout_stale = bool(raw_machines) and (
        [(m.get('id'), m.get('ip'), m.get('fingerprint')) for m in raw_machines if isinstance(m, dict)]
        != [(m.get('id'), m.get('ip'), m.get('fingerprint')) for m in updated_machines]
    )
    return {
        'self': me,
        'layout': saved,
        'layout_stale': layout_stale,
        'unverified_changes': unverified_changes,
        'monitors': monitors(),
        'devices': devices,
        'lan': links,
        'discovery_running': run(['systemctl', '--user', 'is-active', '--quiet', 'omarchy-glide-discovery.service']).returncode == 0,
    }
