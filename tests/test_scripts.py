import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).parents[1]
SCRIPTS = REPO / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import glide_network as g
import network as net


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hotcorner = _load('hotcorner_mod', 'disable-screensaver-hotcorner.py')
setup_mod = _load('setup_mod', 'setup.py')


class HotcornerTests(unittest.TestCase):
    def test_clear_and_restore_only_empty_keys_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell = Path(tmp) / 'shell.json'
            record = Path(tmp) / 'cleared.json'
            shell.write_text(json.dumps({
                'plugins': [{'id': 'pi.hotcorners', 'bottomLeftCommand': hotcorner.SAVER_COMMAND, 'bottomRightCommand': 'custom'}]
            }))
            os.chmod(shell, 0o640)
            with patch('sys.stdout', new=io.StringIO()):
                count = hotcorner.clear_hotcorners(shell, record)
            self.assertEqual(count, 1)
            self.assertEqual(shell.stat().st_mode & 0o777, 0o640)
            data = json.loads(shell.read_text())
            self.assertEqual(data['plugins'][0]['bottomLeftCommand'], '')
            self.assertEqual(data['plugins'][0]['bottomRightCommand'], 'custom')
            with patch('sys.stdout', new=io.StringIO()):
                restored = hotcorner.restore_hotcorners(shell, record)
            self.assertEqual(restored, 1)
            self.assertEqual(json.loads(shell.read_text())['plugins'][0]['bottomLeftCommand'], hotcorner.SAVER_COMMAND)
            self.assertFalse(record.exists())

    def test_malformed_shell_json_warns_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell = Path(tmp) / 'shell.json'
            record = Path(tmp) / 'cleared.json'
            shell.write_text('{not valid json')
            with patch('sys.stderr', new=io.StringIO()) as err:
                count = hotcorner.clear_hotcorners(shell, record)
            self.assertEqual(count, 0)
            self.assertIn('skipped', err.getvalue())


class SetupAndAuthorizeTests(unittest.TestCase):
    def test_setup_tightens_dirs_and_regenerates_missing_lan_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'cfg'
            state = root / 'state'
            lan_dir = root / 'lan'
            cfg.mkdir(mode=0o755)
            state.mkdir(mode=0o755)
            lan_dir.mkdir(mode=0o755)
            pem = lan_dir / 'lan-mouse.pem'
            pem.write_text('dummy')
            lan_cfg = lan_dir / 'config.toml'
            fp = ':'.join(['aa'] * 32)
            me = {
                'id': fp.replace(':', '')[:32],
                'name': 'alpha',
                'user': 'alice',
                'fingerprint': fp,
                'ip': '10.0.0.10',
                'active': True,
                'version': 1,
            }
            (cfg / 'layout.json').write_text(json.dumps({'version': 1, 'machines': [dict(me, x=0, y=0)]}))
            with patch.object(setup_mod, 'CONFIG', cfg), \
                 patch.object(setup_mod, 'STATE', state), \
                 patch.object(setup_mod, 'LAN_CONFIG', lan_cfg), \
                 patch.object(g, 'CONFIG', cfg), \
                 patch.object(g, 'STATE', state), \
                 patch.object(g, 'LAN_CONFIG', lan_cfg), \
                 patch.object(setup_mod.Path, 'home', return_value=root), \
                 patch.object(setup_mod, 'identity', return_value=me), \
                 patch.object(g, 'interfaces', return_value=[{'name': 'eth0', 'ip': '10.0.0.10', 'network': '10.0.0.0/24'}]), \
                 patch('sys.stdout', new=io.StringIO()):
                # Point pem lookup at root/.config/lan-mouse/lan-mouse.pem
                (root / '.config/lan-mouse').mkdir(parents=True, mode=0o755)
                (root / '.config/lan-mouse/lan-mouse.pem').write_text('dummy')
                setup_mod.main()
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o700)
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)
            self.assertTrue(lan_cfg.exists())
            self.assertIn('Managed by Omarchy Glide', lan_cfg.read_text())

    def test_authorize_prechecks_fingerprint_before_install_remote_and_closes_ssh(self):
        fp_a = ':'.join(['aa'] * 32)
        fp_b = ':'.join(['bb'] * 32)
        fp_evil = ':'.join(['cc'] * 32)
        me = {'id': fp_a.replace(':', '')[:32], 'name': 'alpha', 'user': 'alice', 'fingerprint': fp_a, 'ip': '10.0.0.10'}
        peer = {'id': fp_b.replace(':', '')[:32], 'name': 'beta', 'user': 'alice', 'fingerprint': fp_b, 'ip': '10.0.0.11'}
        inv = {'self': me, 'devices': [], 'layout': {'version': 1, 'machines': [me, peer]}}
        closed = []
        with patch.object(sys, 'argv', ['network.py', 'authorize', peer['id']]), \
             patch.object(net, 'inventory', return_value=inv), \
             patch.object(net, 'ssh_args', return_value=['ssh', '--', 'alice@10.0.0.11']), \
             patch.object(net.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
             patch.object(net, 'remote', return_value=dict(peer, fingerprint=fp_evil)), \
             patch.object(net, 'install_remote') as install_remote, \
             patch.object(net, 'close_ssh_control', side_effect=closed.append), \
             patch.object(net, '_pause_terminal'), \
             patch('sys.stdout', new=io.StringIO()) as out:
            with self.assertRaises(SystemExit) as cm:
                net.main()
        self.assertEqual(cm.exception.code, 1)
        install_remote.assert_not_called()
        self.assertEqual(len(closed), 1)
        self.assertIn('Advertised certificate differs', out.getvalue())

    def test_hotcorner_restore_keeps_record_when_indices_shifted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shell_cfg = root / 'shell.json'
            record = root / 'cleared.json'
            shell_cfg.write_text(json.dumps({
                'plugins': [{'id': 'pi.hotcorners', 'bottomLeftCommand': 'omarchy launch screensaver force'}]
            }))
            with patch('sys.stdout', new=io.StringIO()):
                self.assertEqual(hotcorner.clear_hotcorners(shell_cfg, record), 1)
            # Simulate Omarchy moving the hotcorners entry to a different index.
            shell_cfg.write_text(json.dumps({
                'plugins': [{'id': 'other'}, {'id': 'pi.hotcorners', 'bottomLeftCommand': ''}]
            }))
            with patch('sys.stderr', new=io.StringIO()) as err:
                self.assertEqual(hotcorner.restore_hotcorners(shell_cfg, record), 0)
            self.assertTrue(record.exists())
            self.assertIn('un-restored', err.getvalue())


class PackagingAndHygieneTests(unittest.TestCase):
    def test_shellcheck_passes_for_all_shell_scripts(self):
        if not shutil.which('shellcheck'):
            self.skipTest('shellcheck not installed')
        scripts = [str(REPO / p) for p in ('install.sh', 'remote-install.sh', 'uninstall.sh', 'build-engine.sh', 'scripts/install-plugin.sh')]
        res = subprocess.run(['shellcheck', '-x', *scripts], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_retired_evdev_and_raw_keyboard_udev_rule_not_installed(self):
        for name in ('install.sh', 'remote-install.sh'):
            text = (REPO / name).read_text()
            self.assertNotIn('python-evdev', text)
            self.assertNotIn('ID_INPUT_KEYBOARD', text)
            self.assertIn('70-omarchy-glide-pointers.rules', text)
            self.assertIn('firewall.py', text)
        self.assertIn('firewall.py" remove-all', (REPO / 'uninstall.sh').read_text())

    def test_systemd_units_hardening_and_lifecycle_directives(self):
        glide_unit = (REPO / 'omarchy-glide.service').read_text()
        self.assertIn('Upholds=omarchy-glide-idle.service', glide_unit)
        self.assertIn('KillSignal=SIGINT', glide_unit)
        disc_unit = (REPO / 'omarchy-glide-discovery.service').read_text()
        self.assertIn('RestartSteps=6', disc_unit)
        self.assertIn('RestartMaxDelaySec=60', disc_unit)
        idle_unit = (REPO / 'omarchy-glide-idle.service').read_text()
        self.assertIn('BindsTo=omarchy-glide.service', idle_unit)
        self.assertNotIn('WantedBy=graphical-session.target', idle_unit)

    def test_qml_panel_uses_shell_ipc_no_state_shadow_and_bounded_list(self):
        qml = (REPO / 'Layout.qml').read_text()
        self.assertIn('ShellIpc {', qml)
        self.assertNotIn('IpcHandler {', qml)
        self.assertNotIn('property var state:', qml)
        self.assertIn('property var daemonState:', qml)
        self.assertIn('Flickable {', qml)
        self.assertIn('decodeURIComponent(', qml)

    def test_no_non_documentation_tailscale_ips_in_scripts_or_tests(self):
        ip_re = re.compile(r'\b100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\.\d+\.\d+\b')
        allowed = {'100.64.0.0', '100.64.0.1', '100.64.0.4', '100.64.0.9', '100.64.0.42', '100.100.100.100'}
        for folder in ('scripts', 'tests'):
            for path in (REPO / folder).glob('*.py'):
                found = set(m.group(0) for m in ip_re.finditer(path.read_text()))
                unexpected = found - allowed
                self.assertEqual(unexpected, set(), f'Unexpected CGNAT IP in {path}: {unexpected}')


if __name__ == '__main__':
    unittest.main()
