import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import glide_network as g


def node(name, digit, x, y, ip):
    fp = ':'.join([digit * 2] * 32)
    return {
        'id': fp.replace(':', '')[:32],
        'name': name,
        'user': 'alice',
        'ip': ip,
        'fingerprint': fp,
        'x': x,
        'y': y,
        'active': True,
    }


ALPHA = node('alpha', 'a', 0, 0, '10.0.0.10')
BETA = node('beta', 'b', -1, 0, '10.0.0.11')
THIRD = node('third', 'c', -2, 0, '10.0.0.12')
LINKS = [{'name': 'eth0', 'ip': '10.0.0.10', 'network': '10.0.0.0/24'}]
ROUTED = node('routed', 'd', 1, 0, '10.1.0.20')
LINKS_TWO = [
    {'name': 'eth0', 'ip': '10.0.0.10', 'network': '10.0.0.0/24'},
    {'name': 'wlan0', 'ip': '10.0.0.11', 'network': '10.0.0.0/24'},
]
LINKS_DUAL_SUBNET = [
    {'name': 'eth0', 'ip': '10.0.0.10', 'network': '10.0.0.0/24'},
    {'name': 'wlan0', 'ip': '192.168.1.10', 'network': '192.168.1.0/24'},
]


def routed(ip, dev='eth0'):
    """Pretend the kernel routes the probe out of `dev`."""
    return patch.object(g, 'routed_via', return_value=dev)


class NetworkTests(unittest.TestCase):
    def test_nearest_neighbors_support_three_machine_chain(self):
        nodes = [ALPHA, BETA, THIRD]
        self.assertEqual(g.neighbors(ALPHA, nodes)['left']['name'], 'beta')
        self.assertEqual({k: v['name'] for k, v in g.neighbors(BETA, nodes).items()}, {'right': 'alpha', 'left': 'third'})
        self.assertEqual(g.neighbors(THIRD, nodes)['right']['name'], 'beta')
        g.validate_layout({'version': 1, 'machines': nodes})

    def test_three_dimensions_of_layout_validation(self):
        bads = [dict(BETA, x=0, y=0), dict(BETA, x=-1, y=-1), dict(BETA, x=-3, y=0)]
        for bad in bads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                g.validate_layout({'version': 1, 'machines': [ALPHA, bad]})

    def test_network_and_identity_attacks_rejected(self):
        for extra in [
            {'ip': '100.64.0.42'},
            {'ip': '8.8.8.8'},
            {'ip': 167772170},
            {'name': 123},
            {'user': 123},
            {'user': '-oProxyCommand=bad'},
            {'name': 'beta;bad'},
            {'fingerprint': ALPHA['fingerprint']},
            {'x': True},
        ]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                g.validate_layout({'version': 1, 'machines': [ALPHA, dict(BETA, **extra)]})
        with self.assertRaises(ValueError):
            g.validate_layout({'version': True, 'machines': [ALPHA]})
        with self.assertRaises(ValueError):
            g.validate_layout({'version': 1, 'machines': [ALPHA, None]})

    def test_duplicate_peer_ips_rejected(self):
        dup = dict(THIRD, ip=BETA['ip'])
        with self.assertRaisesRegex(ValueError, 'unique IP'):
            g.validate_layout({'version': 1, 'machines': [ALPHA, BETA, dup]})

    def test_lan_addresses_must_be_directly_attached(self):
        self.assertTrue(g.on_lan('10.0.0.11', LINKS))
        for ip in ['10.0.1.11', '100.64.0.1', '127.0.0.1', '8.8.8.8', '10.0.0.10', '10.0.0.0', '10.0.0.255', 'invalid', 167772171]:
            with self.subTest(ip=ip):
                self.assertFalse(g.on_lan(ip, LINKS))
        # Own IPs on secondary NICs and peers on non-bind subnets are refused.
        self.assertFalse(g.on_lan('10.0.0.10', LINKS_TWO))
        self.assertFalse(g.on_lan('10.0.0.11', LINKS_TWO))
        self.assertFalse(g.on_lan('192.168.1.20', LINKS_DUAL_SUBNET))

    def test_config_has_no_dns_or_vpn_and_only_adjacent_certificates(self):
        with patch.object(g, 'interfaces', return_value=LINKS):
            rendered = g.render_config({'version': 1, 'machines': [ALPHA, BETA, THIRD]}, ALPHA)
        config = g.tomllib.loads(rendered)
        self.assertEqual(config['bind_address'], ALPHA['ip'])
        self.assertEqual(config['allowed_peer_ips'], [BETA['ip']])
        self.assertEqual(config['peer_fingerprints'], {BETA['ip']: BETA['fingerprint']})
        self.assertNotIn('hostname', config['clients'][0])
        self.assertEqual(config['authorized_fingerprints'], {BETA['fingerprint']: 'beta'})
        self.assertEqual(config['clients'][0]['position'], 'left')

    def test_remote_parses_json_error_before_checking_returncode(self):
        done = subprocess.CompletedProcess([], 1, json.dumps({'ok': False, 'error': 'Unlock the desktop first'}), '')
        with patch.object(g, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
             patch.object(g, 'run', return_value=done):
            with self.assertRaisesRegex(ValueError, 'Unlock the desktop first'):
                g.remote(BETA, 'validate', {})

        ssh_fail = subprocess.CompletedProcess([], 255, '', 'Permission denied (publickey)')
        with patch.object(g, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
             patch.object(g, 'run', return_value=ssh_fail):
            with self.assertRaisesRegex(ValueError, 'Permission denied'):
                g.remote(BETA, 'identity')

        with patch.object(g, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
             patch.object(g, 'run', side_effect=subprocess.TimeoutExpired(['ssh'], 20)):
            with self.assertRaisesRegex(ValueError, 'timed out'):
                g.remote(BETA, 'identity')

    def test_remote_identity_mismatch_never_applies_any_config(self):
        with patch.object(g, 'identity', return_value=ALPHA), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'model', return_value={'machines': [ALPHA]}), \
             patch.object(g, 'remote', return_value=dict(BETA, fingerprint=ALPHA['fingerprint'])) as remote, \
             patch.object(g, 'apply_local') as apply:
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                g.deploy({'version': 1, 'machines': [ALPHA, BETA]})
            apply.assert_not_called()
            self.assertEqual(remote.call_count, 1)

    def test_partial_remote_failure_rolls_back_changed_peers_without_touching_local(self):
        calls = []

        def remote(peer, action, payload=None):
            calls.append((peer['name'], action))
            if action == 'identity':
                return peer
            if action == 'validate':
                return True
            if action == 'snapshot':
                return {'config': '# Managed by Omarchy Glide\n', 'config_sha256': 'abc', 'layout': None, 'active': True}
            if action == 'apply' and peer['name'] == 'third':
                raise ValueError('simulated connection loss')
            return True

        with patch.object(g, 'identity', return_value=ALPHA), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'model', return_value={'machines': [ALPHA]}), \
             patch.object(g, 'snapshot', return_value={'config': '# Managed by Omarchy Glide\n', 'active': True}), \
             patch.object(g, 'restore_local') as restore, \
             patch.object(g, 'remote', side_effect=remote):
            with self.assertRaisesRegex(ValueError, 'prior layout restored'):
                g.deploy({'version': 1, 'machines': [ALPHA, BETA, THIRD]})
            self.assertIn(('beta', 'restore'), calls)
            self.assertIn(('third', 'restore'), calls)
            restore.assert_not_called()

    def test_local_apply_failure_restores_local_and_remote_peers(self):
        calls = []

        def remote(peer, action, payload=None):
            calls.append((peer['name'], action))
            if action == 'identity':
                return peer
            if action == 'snapshot':
                return {'config': '# Managed by Omarchy Glide\n', 'layout': None, 'active': True}
            return True

        with patch.object(g, 'identity', return_value=ALPHA), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'model', return_value={'machines': [ALPHA]}), \
             patch.object(g, 'snapshot', return_value={'config': '# Managed by Omarchy Glide\n', 'active': True}), \
             patch.object(g, 'apply_local', side_effect=ValueError('restart failed')), \
             patch.object(g, 'restore_local') as restore, \
             patch.object(g, 'remote', side_effect=remote):
            with self.assertRaisesRegex(ValueError, 'prior layout restored'):
                g.deploy({'version': 1, 'machines': [ALPHA, BETA]})
            self.assertIn(('beta', 'restore'), calls)
            restore.assert_called_once()

    def test_deploy_can_remove_offline_peer_and_strips_manual_from_removed_standalone(self):
        # Offline removed peer warns without deadlocking local revocation.
        with patch.object(g, 'identity', return_value=ALPHA), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'model', return_value={'machines': [ALPHA, dict(ROUTED, manual=True)]}), \
             patch.object(g, 'snapshot', return_value={'config': '# Managed by Omarchy Glide\n', 'active': True}), \
             patch.object(g, 'apply_local') as apply_local, \
             patch.object(g, 'remote', side_effect=ValueError('routed: unreachable')):
            result = g.deploy({'version': 1, 'machines': [ALPHA]})
        apply_local.assert_called_once()
        self.assertIn('warnings', result)
        self.assertTrue(any('routed' in w for w in result['warnings']))

        # Reachable removed routed peer receives a standalone layout with manual stripped.
        sent = []

        def fake_remote(peer, action, payload=None):
            sent.append((action, payload))
            if action == 'identity':
                return dict(ROUTED, active=True)
            return True

        with patch.object(g, 'identity', return_value=ALPHA), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'model', return_value={'machines': [ALPHA, dict(ROUTED, manual=True)]}), \
             patch.object(g, 'snapshot', return_value={'config': '# Managed by Omarchy Glide\n', 'active': True}), \
             patch.object(g, 'apply_local'), \
             patch.object(g, 'remote', side_effect=fake_remote):
            g.deploy({'version': 1, 'machines': [ALPHA]})
        applied = [p for a, p in sent if a == 'apply'][0]
        self.assertNotIn('manual', applied['machines'][0])

    def test_model_and_inventory_refresh_self_ip_and_prioritize_manual_peers(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / 'cfg'
            cfg.mkdir(mode=0o700)
            old_alpha = dict(ALPHA, ip='10.0.0.10')
            new_alpha = dict(ALPHA, ip='10.0.0.50')
            new_links = [{'name': 'eth0', 'ip': '10.0.0.50', 'network': '10.0.0.0/24'}]
            (cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [old_alpha, BETA]}))
            # Spoofed mDNS record carrying ROUTED's id at a different LAN IP must NOT shadow manual peer.
            spoofed_mdns = dict(ROUTED, ip='10.0.0.99')
            (cfg / 'discovery.json').write_text(json.dumps({
                'updated': g.time.time(),
                'devices': [spoofed_mdns, {'bad': 'entry'}, dict(BETA, ip='10.0.0.88')],
            }))
            with patch.object(g, 'CONFIG', cfg), \
                 patch.object(g, 'interfaces', return_value=new_links), \
                 patch.object(g, 'identity', return_value=new_alpha), \
                 routed(ROUTED['ip']), \
                 patch.object(g, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
                g.save_manual_peer(ROUTED)
                inv = g.inventory()
            self.assertTrue(inv['layout_stale'])
            self.assertEqual(inv['layout']['machines'][0]['ip'], '10.0.0.50')
            # Unauthenticated mDNS must NOT silently overwrite peer IP; it flags ip_unverified for SSH confirmation.
            self.assertEqual(inv['layout']['machines'][1]['ip'], BETA['ip'])
            self.assertEqual(inv['layout']['machines'][1]['ip_unverified'], '10.0.0.88')
            self.assertEqual(len(inv['unverified_changes']), 1)
            self.assertEqual(inv['unverified_changes'][0]['new_ip'], '10.0.0.88')
            routed_entries = [d for d in inv['devices'] if d['id'] == ROUTED['id']]
            self.assertEqual(len(routed_entries), 1)
            self.assertEqual(routed_entries[0]['ip'], ROUTED['ip'])
            self.assertTrue(routed_entries[0]['manual'])

    def test_restore_local_validates_snapshot_and_restarts_active_service(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / 'cfg'
            lan = Path(directory) / 'lan/config.toml'
            commands = []

            def fake_run(argv, **kw):
                commands.append(argv)
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(g, 'CONFIG', cfg), patch.object(g, 'LAN_CONFIG', lan), \
                 patch.object(g, 'session_active', return_value=True), \
                 patch.object(g, 'run', side_effect=fake_run):
                for bad in [None, {}, {'config': 'port = 4242\n'}, {'config': '# Managed by Omarchy Glide\n', 'layout': {'version': 9}}]:
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        g.restore_local(bad)
                g.restore_local({
                    'config': '# Managed by Omarchy Glide\nport = 4242\n',
                    'layout': {'version': 1, 'machines': [ALPHA]},
                    'active': True,
                })
            self.assertIn(['systemctl', '--user', 'restart', g.SERVICE], commands)

            with patch.object(g, 'session_active', return_value=False):
                with self.assertRaisesRegex(ValueError, 'Unlock'):
                    g.restore_local({'config': '# Managed by Omarchy Glide\nport = 4242\n', 'layout': None})

    def test_atomic_writes_are_private(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'config'
            g.atomic(p, 'first')
            g.atomic(p, 'second')
            self.assertEqual(p.read_text(), 'second')
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)


class SessionActiveTests(unittest.TestCase):
    """Hyprland reports solitaryBlockedBy as null when nothing blocks scanout."""

    def _hypr(self, monitors):
        class Result:
            def __init__(self, stdout='', returncode=0):
                self.stdout, self.returncode = stdout, returncode

        def fake(argv, **kw):
            if argv[0] == 'systemctl':
                return Result(returncode=0)
            if argv[0] == 'hyprctl':
                return Result(stdout=json.dumps(monitors))
            if argv[:2] == ['loginctl', 'list-sessions']:
                return Result(stdout='3 1000 alice seat0 tty2\n')
            return Result(stdout='Active=yes\nRemote=no\nLockedHint=no\n')

        return fake

    def test_null_solitary_block_does_not_raise(self):
        with patch.object(g, 'run', self._hypr([{'name': 'DVI-I-1', 'solitaryBlockedBy': None}])), \
             patch.object(g.os, 'getuid', return_value=1000):
            self.assertTrue(g.session_active())

    def test_lock_block_still_reports_inactive(self):
        with patch.object(g, 'run', self._hypr([{'name': 'DVI-I-1', 'solitaryBlockedBy': ['LOCK']}])), \
             patch.object(g.os, 'getuid', return_value=1000):
            self.assertFalse(g.session_active())

    def test_missing_key_is_treated_as_unblocked(self):
        with patch.object(g, 'run', self._hypr([{'name': 'DVI-I-1'}])), \
             patch.object(g.os, 'getuid', return_value=1000):
            self.assertTrue(g.session_active())

    def test_timeout_or_missing_binary_reports_inactive(self):
        for exc in [subprocess.TimeoutExpired(['hyprctl'], 4), FileNotFoundError('loginctl')]:
            with self.subTest(exc=type(exc).__name__), patch.object(g, 'run', side_effect=exc):
                self.assertFalse(g.session_active())


class RoutedPeerTests(unittest.TestCase):
    def test_private_ip_parser_refuses_everything_that_is_not_rfc1918(self):
        for ip in ['100.64.0.1', '100.100.100.100', '8.8.8.8', '127.0.0.1', '169.254.1.1', '0.0.0.0', '224.0.0.1', '::1', 'fd00::1', '10.0.0', 'nonsense', '', '10.0.0.1/24', 167772170]:
            with self.subTest(ip=ip), self.assertRaises(ValueError):
                g.parse_private_ip(ip)
        for ip in ['10.1.0.20', '172.16.5.5', '192.168.50.2', ' 10.1.0.20 ']:
            with self.subTest(ip=ip):
                g.parse_private_ip(ip)
        with self.assertRaisesRegex(ValueError, 'own address'):
            g.parse_private_ip('10.0.0.10', own={'10.0.0.10'})

    def test_routed_peer_needs_a_route_out_of_the_physical_bind_interface(self):
        with routed(ROUTED['ip']):
            self.assertTrue(g.routed_ok(ROUTED['ip'], LINKS))
        for dev in ['tailscale0', 'wg0', 'docker0', '']:
            with self.subTest(dev=dev), routed(ROUTED['ip'], dev):
                self.assertFalse(g.routed_ok(ROUTED['ip'], LINKS))
        with routed(ROUTED['ip'], 'wlan0'):
            self.assertFalse(g.routed_ok(ROUTED['ip'], LINKS_TWO))

    def test_routed_peer_still_refuses_non_private_loopback_own_and_no_links(self):
        with routed('x') as probe:
            for ip in ['100.64.0.1', '8.8.8.8', '127.0.0.1', '10.0.0.10', '10.0.0.11', 'invalid']:
                with self.subTest(ip=ip):
                    self.assertFalse(g.routed_ok(ip, LINKS_TWO))
            self.assertFalse(g.routed_ok(ROUTED['ip'], []))
            probe.assert_not_called()

    def test_route_probe_uses_the_bound_source_and_rejects_non_unicast_routes(self):
        class Done:
            def __init__(self, out, code=0):
                self.stdout, self.returncode = out, code

        seen = []

        def fake(out, code=0):
            def run(argv, **kw):
                seen.append(argv)
                return Done(out, code)

            return run

        with patch.object(g, 'run', fake('[{"dst":"10.1.0.20","gateway":"10.0.0.1","dev":"eth0"}]')):
            self.assertEqual(g.routed_via('10.1.0.20', '10.0.0.10'), 'eth0')
        self.assertEqual(seen[0], ['ip', '-j', '-4', 'route', 'get', '10.1.0.20', 'from', '10.0.0.10'])
        for out, code in [
            ('[{"dev":"lo","type":"local"}]', 0),
            ('[{"dev":"eth0","type":"unreachable"}]', 0),
            ('', 2),
            ('not json', 0),
            ('[]', 0),
            ('{}', 0),
        ]:
            with self.subTest(out=out), patch.object(g, 'run', fake(out, code)):
                self.assertEqual(g.routed_via('10.1.0.20', '10.0.0.10'), '')

    def test_routed_acceptance_requires_the_manual_flag(self):
        manual = dict(ROUTED, manual=True)
        with routed(ROUTED['ip']):
            self.assertFalse(g.peer_allowed(ROUTED, LINKS))
            self.assertFalse(g.peer_allowed(dict(ROUTED, manual='yes'), LINKS))
            self.assertFalse(g.peer_allowed(dict(ROUTED, manual=1), LINKS))
            self.assertTrue(g.peer_allowed(manual, LINKS))
            self.assertTrue(g.peer_allowed(BETA, LINKS))
        with routed(ROUTED['ip'], 'tun0'):
            self.assertFalse(g.peer_allowed(manual, LINKS))
        with routed('x'):
            self.assertFalse(g.peer_allowed(dict(ROUTED, ip='100.64.0.9', manual=True), LINKS))

    def test_layout_rejects_a_non_boolean_manual_flag(self):
        for bad in ['true', 1, None, []]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                g.validate_layout({'version': 1, 'machines': [ALPHA, dict(BETA, manual=bad)]})
        g.validate_layout({'version': 1, 'machines': [ALPHA, dict(BETA, manual=True)]})

    def test_config_for_a_routed_peer_stays_bound_to_the_lan_address(self):
        layout = {'version': 1, 'machines': [ALPHA, dict(ROUTED, x=-1, manual=True)]}
        with patch.object(g, 'interfaces', return_value=LINKS), routed(ROUTED['ip']):
            config = g.tomllib.loads(g.render_config(layout, ALPHA))
        self.assertEqual(config['bind_address'], ALPHA['ip'])
        self.assertNotIn(config['bind_address'], ('0.0.0.0', '::'))
        self.assertEqual(config['allowed_peer_ips'], [ROUTED['ip']])
        self.assertEqual(config['peer_fingerprints'], {ROUTED['ip']: ROUTED['fingerprint']})
        self.assertEqual(config['clients'][0]['ips'], [ROUTED['ip']])

    def test_config_refuses_unflagged_or_unroutable_peers(self):
        layout = lambda **kw: {'version': 1, 'machines': [ALPHA, dict(ROUTED, x=-1, **kw)]}
        with patch.object(g, 'interfaces', return_value=LINKS), routed(ROUTED['ip']):
            with self.assertRaisesRegex(ValueError, 'directly attached'):
                g.render_config(layout(), ALPHA)
        with patch.object(g, 'interfaces', return_value=LINKS), routed(ROUTED['ip'], 'wg0'):
            with self.assertRaisesRegex(ValueError, 'physical LAN interface'):
                g.render_config(layout(manual=True), ALPHA)

    def test_ssh_to_a_routed_peer_is_pinned_and_hardened(self):
        manual = dict(ROUTED, manual=True)
        with tempfile.TemporaryDirectory() as tmp:
            spaced_cfg = Path(tmp) / 'with space' / 'cfg'
            with patch.object(g, 'CONFIG', spaced_cfg), patch.object(g, 'interfaces', return_value=LINKS), routed(ROUTED['ip']):
                with self.assertRaisesRegex(ValueError, 'physical LAN'):
                    g.ssh_args(ROUTED)
                with self.assertRaisesRegex(ValueError, 'Invalid account'):
                    g.ssh_args(dict(manual, user='-oProxyCommand=id'))
                args = g.ssh_args(manual)
                interactive = g.ssh_args(manual, interactive=True)
        for opt in (
            'ProxyJump=none',
            'ProxyCommand=none',
            'ForwardAgent=no',
            'ForwardX11=no',
            'Tunnel=no',
            'RemoteCommand=none',
            'RequestTTY=no',
            'BindAddress=10.0.0.10',
            'StrictHostKeyChecking=yes',
        ):
            self.assertIn(opt, args)
        self.assertTrue(any(a.startswith('ControlPath="') and a.endswith('"') for a in args))
        self.assertEqual(args[-2:], ['--', 'alice@' + ROUTED['ip']])
        self.assertIn('StrictHostKeyChecking=ask', interactive)


class ManualPeerStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(g, 'CONFIG', Path(self.tmp.name) / 'cfg')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = g.CONFIG / 'manual-peers.json'

    def test_save_load_and_replace_by_id_or_address(self):
        g.save_manual_peer(ROUTED)
        self.assertEqual(g.manual_peers(), [{k: ROUTED[k] for k in ('id', 'name', 'user', 'fingerprint', 'ip')} | {'manual': True}])
        g.save_manual_peer(dict(ROUTED, name='renamed'))
        self.assertEqual([p['name'] for p in g.manual_peers()], ['renamed'])
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)

    def test_hand_edited_or_hostile_entries_are_dropped(self):
        good = {k: ROUTED[k] for k in ('id', 'name', 'user', 'fingerprint', 'ip')}
        rows = [good, dict(good, ip='100.64.0.1'), dict(good, user='-oProxyCommand=x'), dict(good, name='a;b'), dict(good, id='0' * 32), 'text', None, {}]
        self.store.parent.mkdir(parents=True)
        self.store.write_text(json.dumps(rows))
        self.assertEqual(len(g.manual_peers()), 1)
        self.store.write_text('not json')
        self.assertEqual(g.manual_peers(), [])
        self.store.write_text('{"a":1}')
        self.assertEqual(g.manual_peers(), [])

    def test_count_is_capped(self):
        for n in range(g.MAX_MANUAL):
            fp = ':'.join(['%02x' % (n + 1)] * 32)
            g.save_manual_peer(dict(node('p%d' % n, 'e', 0, 0, '10.1.0.%d' % (n + 30)), fingerprint=fp, id=fp.replace(':', '')[:32]))
        with self.assertRaisesRegex(ValueError, 'At most'):
            g.save_manual_peer(ROUTED)

    def test_forget_removes_rule_before_record_and_keeps_layout_members(self):
        g.save_manual_peer(ROUTED)
        order = []
        for target, new in [('identity', lambda: ALPHA), ('remote_firewall', lambda peer, a, ip: order.append(('far-' + a, peer['ip'], ip)))]:
            patcher = patch.object(g, target, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        with patch.object(g, 'model', return_value={'machines': [ALPHA, ROUTED]}), patch.object(g, 'firewall') as fw:
            with self.assertRaisesRegex(ValueError, 'still in the layout'):
                g.forget_manual_peer('routed')
            fw.assert_not_called()
            self.assertEqual(len(g.manual_peers()), 1)
        with patch.object(g, 'model', return_value={'machines': [ALPHA]}), patch.object(g, 'firewall', side_effect=ValueError('ufw failed')):
            with self.assertRaisesRegex(ValueError, 'ufw failed'):
                g.forget_manual_peer(ROUTED['ip'])
            self.assertEqual(len(g.manual_peers()), 1)
        with patch.object(g, 'model', return_value={'machines': [ALPHA]}), patch.object(g, 'firewall', side_effect=lambda a, ip: order.append((a, ip))):
            self.assertEqual(g.forget_manual_peer(ROUTED['id'])['name'], 'routed')
        self.assertEqual(order, [('remove-peer', ROUTED['ip']), ('far-remove-peer', ROUTED['ip'], ALPHA['ip'])])
        self.assertEqual(g.manual_peers(), [])
        with self.assertRaisesRegex(ValueError, 'No saved address'):
            g.forget_manual_peer('nobody')

    def test_forget_removes_original_local_ip_after_dhcp_change_and_handles_offline_local(self):
        g.save_manual_peer(dict(ROUTED, added_from='10.0.0.10'))
        removed_far = []
        with patch.object(g, 'model', return_value={'machines': [ALPHA]}), patch.object(g, 'firewall'), \
             patch.object(g, 'identity', return_value=dict(ALPHA, ip='10.0.0.55')), \
             patch.object(g, 'remote_firewall', side_effect=lambda peer, a, ip: removed_far.append(ip)):
            g.forget_manual_peer('routed')
        self.assertEqual(removed_far, ['10.0.0.10', '10.0.0.55'])

        # Offline local host with no added_from prints a clear placeholder rather than a truncated command.
        g.save_manual_peer(ROUTED)
        said = []
        with patch.object(g, 'model', return_value={'machines': [ALPHA]}), patch.object(g, 'firewall'), \
             patch.object(g, 'identity', return_value=dict(ALPHA, ip='')), \
             patch.object(g, 'remote_firewall') as rf:
            g.forget_manual_peer('routed', say=said.append)
        rf.assert_not_called()
        self.assertIn('<this machine\'s previous LAN IP>', said[0])

    def test_forget_still_forgets_when_the_far_machine_is_unreachable(self):
        g.save_manual_peer(ROUTED)
        said = []

        def unreachable(peer, action, ip):
            raise ValueError('routed: could not update its firewall rule for this machine')

        with patch.object(g, 'model', return_value={'machines': [ALPHA]}), patch.object(g, 'firewall'), \
             patch.object(g, 'identity', lambda: ALPHA), patch.object(g, 'remote_firewall', unreachable):
            g.forget_manual_peer('routed', say=said.append)
        self.assertEqual(g.manual_peers(), [])
        self.assertIn('firewall.py remove-peer ' + ALPHA['ip'], said[0])

    def test_remote_firewall_sends_only_validated_action_and_address_over_tty(self):
        seen = []

        class Done:
            returncode = 0

        with routed(ROUTED['ip']), patch.object(g, 'interfaces', lambda: LINKS), \
             patch.object(g.subprocess, 'run', lambda argv, **k: (seen.append(argv), Done)[1]):
            g.remote_firewall(dict(ROUTED, manual=True), 'add-peer', ' 10.0.0.10 ')
            for bad in ('8.8.8.8', '10.0.0.10; reboot', '100.64.0.1'):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    g.remote_firewall(dict(ROUTED, manual=True), 'add-peer', bad)
            with self.assertRaisesRegex(ValueError, 'Invalid firewall action'):
                g.remote_firewall(dict(ROUTED, manual=True), 'add-peer; id', '10.0.0.10')
        self.assertEqual(len(seen), 1)
        self.assertIn('-tt', seen[0])
        self.assertNotIn('BatchMode=yes', seen[0])
        self.assertEqual(seen[0][-1], g.REMOTE_FIREWALL + ' add-peer 10.0.0.10')

    def test_manual_devices_flag_reachability(self):
        g.save_manual_peer(ROUTED)
        with routed(ROUTED['ip']):
            devices = g.manual_devices(ALPHA, LINKS)
        self.assertTrue(devices[0]['reachable'])
        self.assertTrue(devices[0]['manual'])
        with routed(ROUTED['ip'], 'wg0'):
            self.assertFalse(g.manual_devices(ALPHA, LINKS)[0]['reachable'])
        self.assertEqual(g.manual_devices(ROUTED, LINKS), [])


class ReceiverViewTests(unittest.TestCase):
    FAR_LINKS = [{'name': 'eth0', 'ip': ROUTED['ip'], 'network': '10.1.0.0/24'}]
    LAYOUT = {'version': 1, 'machines': [ALPHA, dict(ROUTED, x=-1, manual=True)]}

    def test_far_machine_rejects_the_layout_as_the_panel_wrote_it(self):
        with patch.object(g, 'interfaces', return_value=self.FAR_LINKS), routed(ALPHA['ip']):
            with self.assertRaisesRegex(ValueError, 'alpha is outside this machine.s directly attached LAN'):
                g.render_config(self.LAYOUT, ROUTED)

    def test_far_machine_accepts_the_layout_as_sent(self):
        sent = g.as_seen_by_peers(self.LAYOUT)
        with patch.object(g, 'interfaces', return_value=self.FAR_LINKS), routed(ALPHA['ip']):
            config = g.tomllib.loads(g.render_config(sent, ROUTED))
        self.assertEqual(config['bind_address'], ROUTED['ip'])
        self.assertEqual(config['allowed_peer_ips'], [ALPHA['ip']])
        self.assertEqual(config['peer_fingerprints'], {ALPHA['ip']: ALPHA['fingerprint']})

    def test_normalize_local_layout_strips_sticky_manual_from_self_and_lan_peers(self):
        sent = g.as_seen_by_peers({'version': 1, 'machines': [ALPHA, BETA, dict(ROUTED, x=1, manual=True)]})
        normalized = g.normalize_local_layout(sent, ALPHA, LINKS)
        by_id = {m['id']: m for m in normalized['machines']}
        self.assertNotIn('manual', by_id[ALPHA['id']])
        self.assertNotIn('manual', by_id[BETA['id']])
        self.assertTrue(by_id[ROUTED['id']]['manual'])

    def test_far_machine_still_checks_its_own_route(self):
        sent = g.as_seen_by_peers(self.LAYOUT)
        with patch.object(g, 'interfaces', return_value=self.FAR_LINKS):
            for dev in ['tun0', 'wg0', '']:
                with self.subTest(dev=dev), routed(ALPHA['ip'], dev), self.assertRaisesRegex(ValueError, 'physical LAN interface'):
                    g.render_config(sent, ROUTED)

    def test_flag_is_added_to_every_machine_and_the_input_is_untouched(self):
        sent = g.as_seen_by_peers(self.LAYOUT)
        self.assertTrue(all(n['manual'] is True for n in sent['machines']))
        self.assertEqual(sent['version'], 1)
        self.assertNotIn('manual', self.LAYOUT['machines'][0])
        g.validate_layout(sent)

    def test_layout_without_an_address_added_machine_is_sent_unchanged(self):
        plain = {'version': 1, 'machines': [ALPHA, BETA]}
        self.assertIs(g.as_seen_by_peers(plain), plain)
        loose = {'version': 1, 'machines': [ALPHA, dict(BETA, manual=False)]}
        self.assertIs(g.as_seen_by_peers(loose), loose)

    def test_deploy_validates_and_applies_the_flagged_layout_on_the_far_machine(self):
        seen = []

        def remote(peer, action, payload=None):
            seen.append((action, payload))
            return {'identity': dict(ROUTED, active=True), 'snapshot': {}}.get(action, True)

        with patch.object(g, 'identity', return_value=dict(ALPHA, active=True)), \
             patch.object(g, 'interfaces', return_value=LINKS), routed(ROUTED['ip']), \
             patch.object(g, 'model', return_value={'machines': [ALPHA]}), \
             patch.object(g, 'remote', remote), \
             patch.object(g, 'snapshot', return_value={}), \
             patch.object(g, 'apply_local') as apply:
            g.deploy(self.LAYOUT)
        sent = [p for a, p in seen if a in ('validate', 'apply')]
        self.assertEqual([a for a, _ in seen if a in ('validate', 'apply')], ['validate', 'apply'])
        for payload in sent:
            self.assertTrue(all(n['manual'] is True for n in payload['machines']))
        apply.assert_called_once_with(self.LAYOUT)
        self.assertNotIn('manual', apply.call_args[0][0]['machines'][0])


class AddManualPeerTests(unittest.TestCase):
    """The add flow with SSH, install, firewall and the peer's identity all faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = patch.object(g, 'CONFIG', Path(self.tmp.name) / 'cfg')
        config.start()
        self.addCleanup(config.stop)
        self.calls = []
        self.identity = dict(ROUTED, active=True)

        def started(name, result=None):
            def f(*a, **k):
                self.calls.append(name)
                return result

            return f

        class Done:
            returncode = 0

        self.ssh = Done()
        for target, new in [
            ('identity', lambda: ALPHA),
            ('interfaces', lambda: LINKS),
            ('routed_via', lambda ip, src: 'eth0'),
            ('install_remote', started('install')),
            ('remote', lambda peer, action, payload=None: (self.calls.append(action), self.identity)[1]),
            ('firewall', lambda a, ip: self.calls.append('fw-' + a)),
            ('remote_firewall', lambda peer, a, ip: self.calls.append(('far-' + a, peer['ip'], ip))),
            ('close_ssh_control', lambda peer: self.calls.append('close-ssh')),
        ]:
            patcher = patch.object(g, target, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        run = patch.object(g.subprocess, 'run', lambda argv, **k: (self.calls.append('ssh'), self.ssh)[1])
        run.start()
        self.addCleanup(run.stop)
        say = lambda *a, **k: None
        self.add = lambda ip=ROUTED['ip'], user='alice': g.add_manual_peer(ip, user, say=say)

    def test_success_verifies_ssh_installs_reads_identity_then_opens_firewall_then_saves(self):
        found = self.add()
        self.assertEqual(self.calls, ['ssh', 'install', 'identity', ('far-add-peer', ROUTED['ip'], ALPHA['ip']), 'fw-add-peer'])
        self.assertEqual((found['id'], found['ip'], found['manual']), (ROUTED['id'], ROUTED['ip'], True))
        self.assertEqual(found['added_from'], ALPHA['ip'])
        self.assertEqual([p['id'] for p in g.manual_peers()], [ROUTED['id']])

    def test_bad_input_never_reaches_ssh(self):
        for ip, user in [
            ('100.64.0.4', 'alice'),
            ('8.8.8.8', 'alice'),
            ('127.0.0.1', 'alice'),
            (ALPHA['ip'], 'alice'),
            ('nonsense', 'alice'),
            (ROUTED['ip'], '-oProxyCommand=x'),
            (ROUTED['ip'], 'Bad User'),
            (ROUTED['ip'], ''),
        ]:
            with self.subTest(ip=ip, user=user), self.assertRaises(ValueError):
                self.add(ip, user)
        self.assertEqual(self.calls, [])

    def test_max_manual_checked_before_ssh(self):
        for n in range(g.MAX_MANUAL):
            fp = ':'.join(['%02x' % (n + 1)] * 32)
            g.save_manual_peer(dict(node('p%d' % n, 'e', 0, 0, '10.1.0.%d' % (n + 30)), fingerprint=fp, id=fp.replace(':', '')[:32]))
        with self.assertRaisesRegex(ValueError, 'At most'):
            self.add()
        self.assertEqual(self.calls, [])

    def test_vpn_routed_address_is_refused_before_ssh(self):
        with patch.object(g, 'routed_via', lambda ip, src: 'tailscale0'):
            with self.assertRaisesRegex(ValueError, 'VPN and virtual'):
                self.add()
        self.assertEqual(self.calls, [])

    def test_declined_ssh_host_verification_saves_nothing(self):
        self.ssh.returncode = 255
        with self.assertRaisesRegex(ValueError, 'not completed'):
            self.add()
        self.assertEqual(self.calls, ['ssh'])
        self.assertEqual(g.manual_peers(), [])

    def test_identity_that_disagrees_with_the_request_closes_ssh_and_refuses(self):
        for change, message in [
            ({'ip': '10.1.0.99'}, 'does not use the address'),
            ({'user': 'other'}, 'account differs'),
            ({'id': ALPHA['id'], 'fingerprint': ALPHA['fingerprint']}, 'this machine'),
            ({'fingerprint': 'zz'}, 'Invalid certificate'),
            ({'name': 'bad;name'}, 'Invalid host name'),
        ]:
            with self.subTest(change=change):
                self.identity = dict(ROUTED, active=True, **change)
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, message):
                    self.add()
                self.assertIn('close-ssh', self.calls)
                self.assertNotIn('fw-add-peer', self.calls)
                self.assertEqual(g.manual_peers(), [])

    def test_far_firewall_failure_opens_nothing_here_and_saves_nothing(self):
        def boom(peer, action, ip):
            raise ValueError('routed: could not update its firewall rule for this machine')

        with patch.object(g, 'remote_firewall', boom), self.assertRaisesRegex(ValueError, 'its firewall'):
            self.add()
        self.assertNotIn('fw-add-peer', self.calls)
        self.assertEqual(g.manual_peers(), [])

    def test_local_firewall_failure_rolls_back_far_firewall_and_saves_nothing(self):
        def boom(action, ip):
            raise ValueError('Could not update the firewall rule for that address')

        with patch.object(g, 'firewall', boom), self.assertRaisesRegex(ValueError, 'firewall'):
            self.add()
        self.assertIn(('far-remove-peer', ROUTED['ip'], ALPHA['ip']), self.calls)
        self.assertEqual(g.manual_peers(), [])


class InstallRemoteTests(unittest.TestCase):
    def test_arch_mismatch_aborts_before_staging(self):
        with patch.object(g, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
             patch.object(g.platform, 'machine', return_value='x86_64'), \
             patch.object(g, 'run', return_value=subprocess.CompletedProcess([], 0, 'aarch64\n', '')):
            with self.assertRaisesRegex(ValueError, 'architecture mismatch'):
                g.install_remote(BETA)

    def test_bundle_excludes_pycache_and_retired_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'home'
            plugin = home / '.config/omarchy/plugins/nixfred.glide'
            (home / '.local/bin').mkdir(parents=True)
            (home / '.local/bin/omarchy-glide-engine').write_text('bin')
            (plugin / 'scripts/__pycache__').mkdir(parents=True)
            (plugin / 'assets').mkdir(parents=True)
            (plugin / 'Layout.qml').write_text('')
            (plugin / 'manifest.json').write_text('{}')
            (plugin / 'assets/glide-icon.png').write_bytes(b'png')
            (plugin / 'remote-install.sh').write_text('#!/bin/bash\n')
            for unit in ('omarchy-glide.service', 'omarchy-glide-discovery.service', 'omarchy-glide-idle.service'):
                (plugin / unit).write_text('[Unit]\n')
            for script in g.PACKED_SCRIPTS:
                (plugin / 'scripts' / script).write_text('# ok\n')
            (plugin / 'scripts/mouse-owner.py').write_text('# retired\n')
            (plugin / 'scripts/__pycache__/glide_network.cpython-313.pyc').write_bytes(b'pyc')

            captured = bytearray()

            class CaptureStdin(io.BytesIO):
                def close(self):
                    captured[:] = self.getvalue()
                    super().close()

            tar_buf = CaptureStdin()

            class FakePipe:
                def __init__(self):
                    self.stdin = tar_buf
                    self.stderr = io.BytesIO(b'')
                    self._rc = 0

                def wait(self, timeout=None):
                    return self._rc

                def poll(self):
                    return self._rc

                def kill(self):
                    pass

            def fake_run(argv, **kw):
                cmd = argv[-1]
                if cmd == 'uname -m':
                    return subprocess.CompletedProcess(argv, 0, 'x86_64\n', '')
                if 'mktemp -d' in cmd:
                    return subprocess.CompletedProcess(argv, 0, '/home/alice/.local/share/omarchy-glide-install.abc123\n', '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(g, 'PLUGIN', plugin), \
                 patch.object(g.Path, 'home', return_value=home), \
                 patch.object(g.platform, 'machine', return_value='x86_64'), \
                 patch.object(g, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
                 patch.object(g, 'run', side_effect=fake_run), \
                 patch.object(g.subprocess, 'Popen', return_value=FakePipe()), \
                 patch.object(g.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
                 patch('sys.stdout', new=io.StringIO()):
                g.install_remote(BETA)

            with tarfile.open(fileobj=io.BytesIO(bytes(captured)), mode='r:gz') as archive:
                names = archive.getnames()
            self.assertNotIn('scripts/mouse-owner.py', names)
            self.assertFalse(any('__pycache__' in n for n in names))
            self.assertIn('scripts/glide_network.py', names)

    def test_snapshots_confirm_addresses_and_exit_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / 'cfg'
            state = Path(directory) / 'state'
            lan = Path(directory) / 'lan/config.toml'
            cfg.mkdir(mode=0o700)
            state.mkdir(mode=0o700)
            lan.parent.mkdir(mode=0o700)
            lan.write_text('# Managed by Omarchy Glide\nport = 4242\n')
            snap_payload = {
                'config': '# Managed by Omarchy Glide\nport = 4242\n',
                'config_sha256': 'abc123def456',
                'layout': {'version': 1, 'machines': [ALPHA]},
                'active': False,
            }
            (state / 'before-layout-1700000000000000000.json').write_text(json.dumps(snap_payload))
            (cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [ALPHA, BETA]}))
            (cfg / 'discovery.json').write_text(json.dumps({
                'updated': g.time.time(),
                'devices': [dict(BETA, ip='10.0.0.88')],
            }))
            with patch.object(g, 'CONFIG', cfg), \
                 patch.object(g, 'STATE', state), \
                 patch.object(g, 'LAN_CONFIG', lan), \
                 patch.object(g, 'interfaces', return_value=LINKS), \
                 patch.object(g, 'identity', return_value=ALPHA), \
                 patch.object(g, 'session_active', return_value=True), \
                 patch.object(g, 'run', return_value=subprocess.CompletedProcess([], 0, '[]', '')), \
                 patch.object(g, 'remote', return_value=dict(BETA, ip='10.0.0.88')):
                snaps = g.list_snapshots()
                self.assertEqual(len(snaps), 1)
                self.assertEqual(snaps[0]['machines'], 1)
                res = g.confirm_addresses()
                self.assertEqual(len(res['confirmed']), 1)
                self.assertEqual(res['failed'], [])
                saved = json.loads((cfg / 'layout.json').read_text())
                self.assertEqual(saved['machines'][1]['ip'], '10.0.0.88')
                g.restore_snapshot('before-layout-1700000000000000000.json')
                restored = json.loads((cfg / 'layout.json').read_text())
                self.assertEqual(len(restored['machines']), 1)
                cfg_with_mon = g.render_config(
                    {'version': 1, 'machines': [dict(ALPHA, exit_monitor='DP-1'), dict(BETA, x=1)]},
                    ALPHA,
                )
                self.assertIn('exit_monitor = "DP-1"', cfg_with_mon)


if __name__ == '__main__':
    unittest.main()
