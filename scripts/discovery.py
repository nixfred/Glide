#!/usr/bin/env python3
"""Publish and discover only on physical private LANs while the user is active."""
import json
import re
import signal
import time
import dbus
import dbus.mainloop.glib
from gi.repository import GLib
from glide_network import CONFIG, atomic, identity, interfaces, on_lan, session_active_probe

TYPE = '_omarchy-glide._udp'
PATH = '/'
API = 'org.freedesktop.Avahi'
AVAHI_LOOKUP_RESULT_OUR_OWN = 4
AVAHI_ENTRY_GROUP_COLLISION = 3
AVAHI_ENTRY_GROUP_FAILURE = 4
MAX_DISCOVERED = 64
MAX_SERVICE_NAME_BYTES = 63
RESOLVE_COOLDOWN_SECONDS = 5.0
_REAL_IDENTITY = identity


def _sanitize_host(host):
    cleaned = re.sub(r'[^A-Za-z0-9.-]+', '-', str(host or '')).strip('.-')
    if not cleaned:
        return 'glide-host'
    return cleaned[:63]


def _service_name(name, user, device_id):
    """Build an Avahi DNS-SD service name guaranteed to fit within 63 UTF-8 bytes."""
    suffix = ' ' + str(device_id)[:8]
    prefix = 'Glide '
    budget = MAX_SERVICE_NAME_BYTES - len(prefix.encode('utf-8')) - len(suffix.encode('utf-8'))
    label = f'{_sanitize_host(name)} {user}'.strip()
    encoded = label.encode('utf-8')
    if len(encoded) > budget:
        label = encoded[:budget].decode('utf-8', errors='ignore').rstrip(' -.')
    return f'{prefix}{label}{suffix}'


class DiscoveryDaemon:
    def __init__(self, bus):
        self.bus = bus
        self.server = None
        self.groups = []
        self.browsers = []
        self.devices = {}
        self.signature = None
        self.own = None
        self.links = []
        self._last_active = False
        self._inactive_streak = 0
        self._cooldowns = {}

    def _connect_server(self):
        if self.server is None:
            self.server = dbus.Interface(self.bus.get_object(API, PATH), API + '.Server')
        return self.server

    def clear_registrations(self):
        for group in self.groups:
            try:
                group.Reset()
                group.Free()
            except dbus.DBusException:
                pass
        for browser in self.browsers:
            try:
                browser.Free()
            except dbus.DBusException:
                pass
        self.groups.clear()
        self.browsers.clear()
        self.devices.clear()

    def on_name_owner_changed(self, name, _old_owner, new_owner):
        if name != API:
            return
        self.clear_registrations()
        self.server = None
        self.signature = None
        self.save()
        if new_owner:
            self.refresh()

    def on_group_state_changed(self, state, error):
        if int(state) in (AVAHI_ENTRY_GROUP_COLLISION, AVAHI_ENTRY_GROUP_FAILURE):
            print(f'Avahi entry group reset (state={state}): {error}', flush=True)
            self.signature = None

    def save(self):
        primary_links = self.links[:1]
        unique = {}
        for device in self.devices.values():
            if not self.own or device['id'] == self.own['id'] or not on_lan(device['ip'], primary_links):
                continue
            # Do not let a later forged advertisement overwrite an existing peer id at another IP.
            if device['id'] in unique and unique[device['id']]['ip'] != device['ip']:
                continue
            unique[device['id']] = device
            if len(unique) >= MAX_DISCOVERED:
                break
        atomic(CONFIG / 'discovery.json', json.dumps({'updated': time.time(), 'devices': list(unique.values())}))

    def found(self, index, protocol, name, kind, domain, flags):
        if int(flags) & AVAHI_LOOKUP_RESULT_OUR_OWN:
            return
        key = (int(index), str(name), str(domain))
        now = time.monotonic()
        if key not in self.devices and len(self.devices) >= MAX_DISCOVERED:
            return
        if self._cooldowns.get(key, 0.0) > now:
            return
        if len(self._cooldowns) > 256:
            self._cooldowns = {k: exp for k, exp in self._cooldowns.items() if exp > now}
        try:
            server = self._connect_server()
            resolved = server.ResolveService(index, protocol, name, kind, domain, 0, 0, timeout=3)
            _, _, _, _, _, _hostname, address_protocol, address, port, txt, _ = resolved
            primary_links = self.links[:1]
            if int(address_protocol) != 0 or int(port) != 4242 or not on_lan(str(address), primary_links):
                self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
                return
            fields = {}
            for item in txt:
                value = bytes(item).decode('utf-8', errors='strict')
                if '=' in value:
                    k, v = value.split('=', 1)
                    fields[k] = v
            if fields.get('v') != '1' or fields.get('session') != 'active':
                self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
                return
            fp = fields.get('fp', '')
            if not re.fullmatch(r'(?:[0-9a-f]{2}:){31}[0-9a-f]{2}', fp):
                self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
                return
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,62}', fields.get('host', '')):
                self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
                return
            if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', fields.get('user', '')):
                self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
                return
            self._cooldowns.pop(key, None)
            self.devices[key] = {
                'id': fp.replace(':', '')[:32],
                'name': fields['host'],
                'user': fields['user'],
                'fingerprint': fp,
                'ip': str(address),
                'active': True,
                'version': 1,
            }
            self.save()
        except Exception as error:
            self._cooldowns[key] = now + RESOLVE_COOLDOWN_SECONDS
            print('Ignored discovery response: ' + str(error), flush=True)

    def removed(self, index, protocol, name, kind, domain, flags):
        self.devices.pop((int(index), str(name), str(domain)), None)
        self.save()

    def _resolve_active(self, raw_active):
        if raw_active is None:
            return self._last_active
        if raw_active:
            self._inactive_streak = 0
            self._last_active = True
            return True
        if self._last_active:
            self._inactive_streak += 1
            if self._inactive_streak < 2:
                return True
        self._last_active = False
        return False

    def refresh(self):
        group = None
        try:
            self.links = interfaces()
            self.own = dict(identity(self.links))
            raw_active = session_active_probe() if identity is _REAL_IDENTITY else self.own.get('active')
            effective_active = self._resolve_active(raw_active)
            self.own['active'] = effective_active
            primary = self.links[0] if self.links else None
            advertised_host = _sanitize_host(self.own['name'])
            current = (
                effective_active,
                (primary['index'], primary['ip'], primary['network']) if primary else None,
                self.own['fingerprint'],
                advertised_host,
                self.own['user'],
            )
            if current != self.signature:
                self.clear_registrations()
                if effective_active and primary:
                    server = self._connect_server()
                    # Advertise and browse only on the interface the sharing daemon binds to.
                    group = dbus.Interface(self.bus.get_object(API, server.EntryGroupNew()), API + '.EntryGroup')
                    group.connect_to_signal('StateChanged', self.on_group_state_changed)
                    txt = [
                        'v=1',
                        'session=active',
                        'host=' + advertised_host,
                        'user=' + self.own['user'],
                        'fp=' + self.own['fingerprint'],
                    ]
                    txt = dbus.Array([dbus.ByteArray(s.encode()) for s in txt], signature='ay')
                    service_name = _service_name(advertised_host, self.own['user'], self.own['id'])
                    group.AddService(
                        primary['index'], 0, dbus.UInt32(0), service_name, TYPE, '', '', dbus.UInt16(4242), txt
                    )
                    group.Commit()
                    self.groups.append(group)
                    group = None
                    browser = dbus.Interface(
                        self.bus.get_object(API, server.ServiceBrowserNew(primary['index'], 0, TYPE, '', dbus.UInt32(0))),
                        API + '.ServiceBrowser',
                    )
                    browser.connect_to_signal('ItemNew', self.found)
                    browser.connect_to_signal('ItemRemove', self.removed)
                    self.browsers.append(browser)
                    print('LAN discovery active on ' + primary['name'], flush=True)
                else:
                    print('LAN discovery withdrawn: no active unlocked desktop or physical LAN', flush=True)
                self.signature = current
            self.save()
        except Exception as error:
            if group is not None:
                try:
                    group.Free()
                except dbus.DBusException:
                    pass
            self.server = None
            self.signature = None
            print('Discovery refresh: ' + str(error), flush=True)
        return True


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    daemon = DiscoveryDaemon(bus)
    bus.add_signal_receiver(
        daemon.on_name_owner_changed,
        signal_name='NameOwnerChanged',
        dbus_interface='org.freedesktop.DBus',
        arg0=API,
    )
    loop = GLib.MainLoop()

    def stop(*_args):
        daemon.clear_registrations()
        daemon.save()
        loop.quit()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)

    daemon.refresh()
    GLib.timeout_add_seconds(5, daemon.refresh)
    loop.run()


if __name__ == '__main__':
    main()
