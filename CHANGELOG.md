# Changelog

## Unreleased

- Machines on a routed private subnet (another VLAN) can be added by address (issue #1, requested and specified by brhellman). **Add by address** in the panel runs `network.py add-peer` in a terminal: it verifies the SSH host key, installs Glide, reads the peer's name and certificate fingerprint over SSH, opens a UFW rule for that single address, and saves it to `manual-peers.json`. **Forget** removes the entry and the rule. Only RFC 1918 addresses are accepted, the route must leave through the physical interface Glide binds to, and discovery stays limited to directly attached networks.
- `firewall.py` gained `add-peer`, `remove-peer`, and `remove-all`, validates all stored rules against a strict schema before passing them to `sudo ufw`, forces `LC_ALL=C`, locks its state file, persists partial updates cleanly, removes peer rules even while UFW is inactive, and tracks pre-existing Glide rules on retry.
- **Add by address** also opens the far machine's single-address UDP 4242 rule for this machine (over the same SSH session, so its `sudo` prompt works), rolls back the far rule if the local firewall update fails, checks `MAX_MANUAL` before SSH, and **Forget** removes both the original and current local IP rules on the far host (best effort).
- Layouts sent to the other machines now mark every machine as `manual` whenever one was added by address, while `apply_local` strips sticky `manual` flags from self and directly attached LAN peers.
- Fixed `remote()` error propagation (parsing JSON stdout before checking `returncode`), DHCP IP-change deadlocks (rescanning now refreshes self and discovered peer IPs and flags stale layouts for re-apply), offline peer removal deadlocks (removed peers are cleaned up best-effort after local and active peers succeed), `on_lan()` multi-NIC own-IP/non-bind-NIC/broadcast checks, integer-IP type validation in `check_node()`, unique IP validation in `validate_layout()`, and `deploy()` rollback restart reliability.
- Hardened SSH across `glide_network.py` and `glide-control.py` (`ForwardAgent=no`, `ForwardX11=no`, `Tunnel=no`, `RemoteCommand=none`, `BindAddress`, quoted `ControlPath`, `--`, `ControlMaster` teardown on error, concurrent pause/resume fanout, standalone pause/resume exit 0, self-matching by device `id`).
- Hardened `discovery.py` against transient Avahi errors, Avahi restarts (`NameOwnerChanged`), mDNS self-resolution/collisions, and unbounded floods; tightened `session_active()` timeout handling; hardened `install.sh`, `remote-install.sh`, `uninstall.sh`, and systemd units (removed retired `python-evdev` and raw keyboard udev rule, added isolated `mktemp -d` remote staging with cleanup trap and arch/binary verification, `Upholds`/`BindsTo` idle recovery, `KillSignal=SIGINT`, and discovery restart backoff).
- Fixed `Layout.qml` overlay/terminal focus blocking, drag-and-drop timer preemption and canceled-drag binding recovery, keyboard focus preservation, `Forget`/`Install & authorize` gating, `scan`/`apply` race coordination, `ShellIpc` multi-monitor registration, bounded in-place device list scrolling, paired peer/error/discovery diagnostics, and top-row circuitry Bezier clipping.
- Fixed Rust engine crashes, deadlocks, and stuck-input bugs: bidirectional edge return no longer traps the receiver in `State::Sending`, `InputCapture::destroy`/`release` purge stale `pending` events, `layer_shell.rs` removes `focused.unwrap()` panics/leaked grabs/duplicate `WlKeyboard`s/0-size output panics/EOF busy-loops, DTLS server replaces `assert!(certs.len() == 1)` DoS panic with verification error and validates packet length on decode, `SIGTERM` triggers graceful teardown with key-ups/`Leave`, config hot-reload updates `allowed_peer_ips`/`peer_fingerprints` and fails closed on invalid TOML, IPC broadcast times out stalled clients with `write_all`, `ClientState.alive` resets on disconnect, and `WlrootsEmulation` removes wire-event panics, drains incoming Wayland events, and fixes CapsLock release un-toggling.
- Follow-up Grok Build audit fixes: `remote-install.sh` now runs `firewall.py` so remotely installed LAN peers open UDP 4242/5353; `discovery.py` clamps Avahi service names to 63 UTF-8 bytes, sanitizes hostnames with underscores, enforces `MAX_DISCOVERED` and per-name cooldowns before blocking `ResolveService`, and tolerates transient session-probe errors (requiring two consecutive inactive probes before withdrawing); `glide_network.py` never lets unauthenticated mDNS overwrite a saved peer's SSH user and recovers multi-machine layouts after certificate regeneration; `glide-control.py` and `Layout.qml` surface offline-peer pause/resume warnings without failing local toggles, prefer alive peers in multi-machine bar status, and avoid claiming the saved layout is unchanged on unreadable Apply output; `disable-screensaver-hotcorner.py` preserves un-restored records if `shell.json` indices shift; `network.py` exits non-zero when interactive `authorize`/`add-peer`/`remove-peer` fails; Rust engine `layer_shell.rs` emits `CaptureEvent::Released` on output reload/`Closed` ungrabs and `emulation.rs` keys the 500 ms post-takeover quiet window by peer IP so ephemeral UDP port reconnects stay blocked.
- Grok Build recommended feature suite & remaining fixes: added in-engine Linux physical-device reclaim (`engine/src/physical_reclaim.rs`, filtering virtual/uinput/wlroots devices and key repeats so real mouse/keyboard input on a receiving host revokes incoming remote control immediately without a separate evdev service); added bounded 20-event Handoff Log over IPC (`FrontendEvent::HandoffLog`) and in-place scrolling Log tab in `Layout.qml`; added one-shot `hyprctl notify` release-chord toast on `RemoteControlActive`; added SSH address-change verification (`network.py confirm-addresses`, `ip_unverified` flag, `Confirm IPs` panel button); added saved layout snapshot listing & 1-click restore (`network.py snapshots` / `restore-snapshot`, capped at 20, Snapshots tab in `Layout.qml`); added multi-monitor `exit_monitor` targeting (`render_config` + `layer_shell.rs` + panel cycle button); added best-effort routed-peer firewall reconciliation/warnings on `deploy()`; added per-peer live status summary in the panel header; hardened `omarchy-glide.service` with `GLIDE_STRICT_BIND=1` fail-closed bind/allow-list checks; fixed `omarchy-glide-idle.service` to snapshot `omarchy-shell idle status` so stopping Glide never re-enables idle when the user had it disabled.

## 0.2.4

- The engine no longer aborts when a monitor appears and disappears within one compositor turn, as a Hyprland config reload can do in clamshell mode. Lan Mouse looked up every `xdg_output` event with `.expect("output")` and never destroyed the `xdg_output` object of a removed monitor; it now destroys that object with the monitor and ignores events for monitors it has already dropped.

## 0.2.3

- Discovery no longer stops refreshing when Hyprland reports `solitaryBlockedBy` as null; the session check treats an absent value as "nothing blocking" instead of raising.
- The installers no longer enable `omarchy-glide-owner.service`. Lan Mouse stays the sole capture and emulation owner, as the README already described; the second evdev watcher had been re-enabled by a later change.
- `install.sh` probes the input group with `grep` instead of an undeclared `ripgrep` dependency.
- `uninstall.sh` also disables `omarchy-glide-idle.service`, which install enables.
- UFW now opens UDP 4242 to each interface's own address instead of pinning every rule to the first interface.
- Pause and resume mirror to every paired machine, not only the first one in the layout.
- The bar shows the paired machine's name again, resolved from the verified layout when the managed engine config carries no hostname.
- The machine certificate is hashed once per revision instead of on every discovery poll, cutting each identity check from 43 ms to 27 ms.
- Removed code nothing ran: `Glide.qml` (a stale duplicate of `Layout.qml`), `scripts/bootstrap.sh`, `scripts/pair.py`, and the retired `scripts/mouse-owner.py` with `omarchy-glide-owner.service`. Installing or updating clears the old unit from machines that still carry it.

## 0.2.2

- Omarchy-only wording throughout the project documentation.
- Physical input on the sending Omarchy host now returns control from the remote host, releases the handoff, and centers the pointer on the local display.
- SSH pairing now transfers the built Glide bundle and installs it on the verified remote Omarchy desktop automatically.
- Sender-side local takeover is armed only after the remote handoff is acknowledged, so crossing an edge no longer bounces back before the handoff completes.

## 0.2.1

- Physical keyboard presses can reclaim a receiving desktop, alongside mouse and touchpad input. Synthetic devices and key repeats do not trigger takeover.
- Repeated Enter messages acknowledge the current handoff without repeatedly releasing capture.
- Late replies from inactive outgoing handoffs are ignored.
- Completed incoming handoffs remove their return-edge capture barriers.
- Entry retries are briefly suppressed after physical takeover; immediate compositor recapture is suppressed after unlocking.
- Added ownership and recapture regression tests.
- Added the Glide hero artwork, emblem, and installation guide.

## 0.2.0

- Visual layout for up to nine machines, LAN discovery, SSH pairing, distributed layout application, bar status and pause controls, and physical mouse takeover.
