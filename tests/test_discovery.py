import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))


def _install_fake_dbus():
    class FakeDBusException(Exception):
        pass

    dbus_mod = types.ModuleType('dbus')
    dbus_mod.DBusException = FakeDBusException
    dbus_mod.UInt32 = int
    dbus_mod.UInt16 = int
    dbus_mod.ByteArray = bytes
    dbus_mod.Array = lambda items, signature=None: list(items)
    dbus_mod.Interface = lambda obj, iface: obj

    ml_pkg = types.ModuleType('dbus.mainloop')
    ml_glib = types.ModuleType('dbus.mainloop.glib')
    ml_glib.DBusGMainLoop = lambda set_as_default=True: None

    gi_mod = types.ModuleType('gi')
    gi_repo = types.ModuleType('gi.repository')
    gi_repo.GLib = types.SimpleNamespace(MainLoop=object, timeout_add_seconds=lambda *a: None)

    return {
        'dbus': dbus_mod,
        'dbus.mainloop': ml_pkg,
        'dbus.mainloop.glib': ml_glib,
        'gi': gi_mod,
        'gi.repository': gi_repo,
    }


import glide_network as g

LINKS = [
    {'name': 'eth0', 'index': 2, 'ip': '10.0.0.10', 'network': '10.0.0.0/24'},
    {'name': 'wlan0', 'index': 3, 'ip': '192.168.1.10', 'network': '192.168.1.0/24'},
]
OWN = {
    'id': 'a' * 32,
    'name': 'alpha',
    'user': 'alice',
    'fingerprint': ':'.join(['aa'] * 32),
    'ip': '10.0.0.10',
    'interface': 'eth0',
    'active': True,
    'version': 1,
}


class FakeGroup:
    def __init__(self, fail_add=False):
        self.fail_add = fail_add
        self.freed = False
        self.committed = False
        self.service_name = None

    def connect_to_signal(self, name, cb):
        pass

    def AddService(self, index, proto, flags, name, kind, domain, host, port, txt):
        self.service_name = name
        if self.fail_add:
            raise sys.modules['dbus'].DBusException('transient error')

    def Commit(self):
        self.committed = True

    def Reset(self):
        pass

    def Free(self):
        self.freed = True


class FakeBrowser:
    def __init__(self):
        self.freed = False

    def connect_to_signal(self, name, cb):
        pass

    def Free(self):
        self.freed = True


class FakeServer:
    def __init__(self, groups):
        self.groups = list(groups)
        self.browsers_created = []
        self.resolved_calls = 0

    def EntryGroupNew(self):
        return self.groups.pop(0)

    def ServiceBrowserNew(self, iface, proto, kind, domain, flags):
        self.browsers_created.append(iface)
        return FakeBrowser()

    def ResolveService(self, *args, **kwargs):
        self.resolved_calls += 1
        raise RuntimeError('should not resolve OUR_OWN')


class FakeBus:
    def __init__(self, server):
        self.server = server

    def get_object(self, api, obj):
        return self.server if obj == '/' else obj


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / 'cfg'
        self.cfg.mkdir(mode=0o700)
        self._modules = patch.dict(sys.modules, _install_fake_dbus())
        self._modules.start()
        self.addCleanup(self._modules.stop)
        sys.modules.pop('discovery', None)
        import discovery as d
        self.d = d
        for mod in (g, d):
            p = patch.object(mod, 'CONFIG', self.cfg)
            p.start()
            self.addCleanup(p.stop)

    def test_transient_avahi_error_retries_and_frees_group(self):
        g1 = FakeGroup(fail_add=True)
        g2 = FakeGroup(fail_add=False)
        server = FakeServer([g1, g2])
        daemon = self.d.DiscoveryDaemon(FakeBus(server))
        with patch.object(self.d, 'interfaces', return_value=LINKS), \
             patch.object(self.d, 'identity', return_value=OWN), \
             patch('sys.stdout', new=io.StringIO()):
            daemon.refresh()
            self.assertTrue(g1.freed)
            self.assertIsNone(daemon.signature)
            daemon.refresh()
            self.assertTrue(g2.committed)
            self.assertIsNotNone(daemon.signature)
            self.assertIn(OWN['id'][:8], g2.service_name)
            # Only the primary bind interface is browsed.
            self.assertEqual(server.browsers_created, [2])

    def test_name_owner_changed_clears_stale_devices_and_republishes(self):
        g1, g2 = FakeGroup(), FakeGroup()
        server = FakeServer([g1, g2])
        daemon = self.d.DiscoveryDaemon(FakeBus(server))
        with patch.object(self.d, 'interfaces', return_value=LINKS), \
             patch.object(self.d, 'identity', return_value=OWN), \
             patch('sys.stdout', new=io.StringIO()):
            daemon.refresh()
            daemon.devices[(2, 'peer', 'local')] = {
                'id': 'b' * 32, 'name': 'beta', 'user': 'alice',
                'fingerprint': ':'.join(['bb'] * 32), 'ip': '10.0.0.11',
            }
            daemon.save()
            daemon.on_name_owner_changed(self.d.API, ':1.10', ':1.11')
        saved = json.loads((self.cfg / 'discovery.json').read_text())
        self.assertEqual(saved['devices'], [])
        self.assertTrue(g1.freed)
        self.assertTrue(g2.committed)

    def test_found_ignores_our_own_flag(self):
        server = FakeServer([])
        daemon = self.d.DiscoveryDaemon(FakeBus(server))
        daemon.found(2, 0, 'self', self.d.TYPE, 'local', self.d.AVAHI_LOOKUP_RESULT_OUR_OWN)
        self.assertEqual(server.resolved_calls, 0)

    def test_spoofed_duplicate_id_does_not_overwrite_earlier_peer(self):
        daemon = self.d.DiscoveryDaemon(FakeBus(FakeServer([])))
        daemon.own = OWN
        daemon.links = LINKS
        fp = ':'.join(['bb'] * 32)
        daemon.devices[(2, 'legit', 'local')] = {'id': 'b' * 32, 'name': 'beta', 'user': 'alice', 'fingerprint': fp, 'ip': '10.0.0.11'}
        daemon.devices[(2, 'spoof', 'local')] = {'id': 'b' * 32, 'name': 'evil', 'user': 'alice', 'fingerprint': fp, 'ip': '10.0.0.99'}
        daemon.save()
        saved = json.loads((self.cfg / 'discovery.json').read_text())
        self.assertEqual(len(saved['devices']), 1)
        self.assertEqual(saved['devices'][0]['ip'], '10.0.0.11')

    def test_service_name_stays_within_63_bytes_and_sanitizes_underscores(self):
        long_name = 'fred_nix_' + ('x' * 70)
        svc = self.d._service_name(long_name, 'very_long_username_here', 'a' * 32)
        self.assertLessEqual(len(svc.encode('utf-8')), 63)
        self.assertTrue(svc.startswith('Glide '))
        self.assertTrue(svc.endswith(' ' + 'a' * 8))
        self.assertRegex(self.d._sanitize_host('fred_nix'), r'^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$')

    def test_flood_cap_blocks_before_resolve_service(self):
        server = FakeServer([])
        daemon = self.d.DiscoveryDaemon(FakeBus(server))
        for i in range(self.d.MAX_DISCOVERED):
            daemon.devices[(2, f'peer-{i}', 'local')] = {'id': f'{i:032x}', 'ip': '10.0.0.11'}
        daemon.found(2, 0, 'flood-peer', self.d.TYPE, 'local', 0)
        self.assertEqual(server.resolved_calls, 0)

    def test_transient_probe_error_does_not_withdraw_active_registration(self):
        g1 = FakeGroup()
        server = FakeServer([g1])
        daemon = self.d.DiscoveryDaemon(FakeBus(server))
        with patch.object(self.d, 'interfaces', return_value=LINKS), \
             patch.object(self.d, 'identity', return_value=OWN), \
             patch('sys.stdout', new=io.StringIO()):
            daemon.refresh()
            self.assertTrue(g1.committed)
            # A transient probe failure (None) or single False must not clear registrations.
            with patch.object(self.d, 'identity', return_value=dict(OWN, active=None)):
                daemon.refresh()
            self.assertFalse(g1.freed)
            with patch.object(self.d, 'identity', return_value=dict(OWN, active=False)):
                daemon.refresh()
            self.assertFalse(g1.freed)
            # Second consecutive False genuinely withdraws.
            with patch.object(self.d, 'identity', return_value=dict(OWN, active=False)):
                daemon.refresh()
            self.assertTrue(g1.freed)


if __name__ == '__main__':
    unittest.main()
