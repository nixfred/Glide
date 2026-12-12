import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import glide_network as g

_spec = importlib.util.spec_from_file_location('glide_control', SCRIPTS / 'glide-control.py')
gc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gc)


def node(name, digit, ip, **extra):
    fp = ':'.join([digit * 2] * 32)
    return {'id': fp.replace(':', '')[:32], 'name': name, 'user': 'alice', 'ip': ip, 'fingerprint': fp, 'x': 0, 'y': 0} | extra


ME = node('omarchy', 'a', '10.0.0.10')
PEER = node('omarchy', 'b', '10.0.0.11')
LINKS = [{'name': 'eth0', 'ip': '10.0.0.10', 'network': '10.0.0.0/24'}]


class GlideControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / 'cfg'
        self.cfg.mkdir(mode=0o700)
        self.lan_cfg = Path(self.tmp.name) / 'lan/config.toml'
        for mod in (g, gc):
            p = patch.object(mod, 'CONFIG', self.cfg)
            p.start()
            self.addCleanup(p.stop)
        p2 = patch.object(gc, 'LAN_CONFIG', self.lan_cfg)
        p2.start()
        self.addCleanup(p2.stop)

    def test_standalone_pause_resume_succeeds_without_ssh(self):
        (self.cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [ME]}))
        with patch.object(gc, '_self_id', return_value=ME['id']):
            ok, err = gc.remote_action('pause')
        self.assertTrue(ok)
        self.assertEqual(err, '')

    def test_peer_targets_matches_by_id_not_hostname_and_drops_hostile_entries(self):
        bad = dict(PEER, user='-oProxyCommand=id')
        (self.cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [ME, PEER, bad]}))
        with patch.object(gc, '_self_id', return_value=ME['id']), patch.object(gc.socket, 'gethostname', return_value='omarchy'):
            targets = gc.peer_targets()
        self.assertEqual([t['id'] for t in targets], [PEER['id']])

    def test_remote_action_uses_hardened_ssh_args_and_sh_c(self):
        (self.cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [ME, PEER]}))
        seen = []

        def fake_run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')

        with patch.object(gc, '_self_id', return_value=ME['id']), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(gc.subprocess, 'run', side_effect=fake_run):
            ok, err = gc.remote_action('pause')
        self.assertTrue(ok, err)
        self.assertEqual(len(seen), 1)
        cmd = seen[0]
        for opt in ('StrictHostKeyChecking=yes', 'ForwardAgent=no', 'ProxyJump=none', 'ProxyCommand=none', 'BindAddress=10.0.0.10'):
            self.assertIn(opt, cmd)
        self.assertIn('--', cmd)
        self.assertTrue(cmd[-1].startswith('sh -c '))

    def test_remote_action_blocks_vpn_or_off_lan_peers(self):
        routed_peer = node('remote', 'c', '10.1.0.20', manual=True)
        (self.cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [ME, routed_peer]}))
        with patch.object(gc, '_self_id', return_value=ME['id']), \
             patch.object(g, 'interfaces', return_value=LINKS), \
             patch.object(g, 'routed_via', return_value='wg0'), \
             patch.object(gc.subprocess, 'run') as sub:
            ok, err = gc.remote_action('pause')
        self.assertFalse(ok)
        self.assertIn('physical LAN', err)
        sub.assert_not_called()

    def test_toggle_treats_activating_service_as_pausable(self):
        with patch.object(gc.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'activating\n', '')):
            self.assertTrue(gc._service_should_pause())
        with patch.object(gc.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'inactive\n', '')):
            self.assertFalse(gc._service_should_pause())

    def test_status_queries_socket_with_missing_config_and_multi_peer_active_and_non_dict_layout(self):
        (self.cfg / 'layout.json').write_text('["not-a-dict"]')
        sock_path = Path(self.tmp.name) / 'lan-mouse-socket.sock'
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)

        def serve():
            conn, _ = srv.accept()
            events = [
                {'Enumerate': [
                    [0, {'fix_ips': ['10.0.0.11'], 'pos': 'left'}, {'ips': ['10.0.0.11'], 'active': False, 'alive': False}],
                    [1, {'fix_ips': ['10.0.0.12'], 'pos': 'right'}, {'ips': ['10.0.0.12'], 'active': True, 'alive': True}],
                ]},
                {'CaptureStatus': 'Enabled'},
                {'EmulationStatus': 'Enabled'},
                {'HandoffLog': [{'ts': 1700000000, 'event': 'enter', 'peer': '10.0.0.12', 'edge': 'right'}]},
                {'AuthorizedUpdated': {}},
            ]
            for ev in events:
                conn.sendall((json.dumps(ev) + '\n').encode())
            conn.close()
            srv.close()

        t = threading.Thread(target=serve)
        t.start()
        try:
            with patch.dict(os.environ, {'XDG_RUNTIME_DIR': self.tmp.name}):
                st = gc.status()
        finally:
            t.join(timeout=2)

        self.assertTrue(st['running'])
        self.assertTrue(st['ready'])
        self.assertTrue(st['connected'])
        self.assertEqual(st['position'], 'right')
        self.assertEqual(len(st['peers']), 2)
        self.assertEqual(st['error'], '')


if __name__ == '__main__':
    unittest.main()
