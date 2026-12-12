//! In-engine physical input observer for local ownership reclaim.
//!
//! Reads physical `/dev/input/event*` devices via `libc` (zero extra crates),
//! filters out virtual/synthetic devices (wlroots virtual pointers/keyboards,
//! uinput, ydotool), ignores key repeats, and notifies `Service` on real mouse
//! motion or key press so incoming remote control is revoked immediately.

use tokio::sync::mpsc;

pub struct PhysicalReclaim {
    rx: mpsc::Receiver<()>,
}

impl PhysicalReclaim {
    pub fn start() -> Self {
        let (tx, rx) = mpsc::channel(8);
        #[cfg(target_os = "linux")]
        {
            let _ = std::thread::Builder::new()
                .name("glide-physical-reclaim".into())
                .spawn(move || linux::run(tx));
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = tx;
        }
        Self { rx }
    }

    pub async fn next(&mut self) -> Option<()> {
        self.rx.recv().await
    }
}

/// Returns true if a Linux `input_event` represents real physical pointer motion
/// or a physical key-down (never key release or auto-repeat).
pub fn is_physical_reclaim_event(ev_type: u16, ev_code: u16, ev_value: i32) -> bool {
    const EV_KEY: u16 = 0x01;
    const EV_REL: u16 = 0x02;
    const EV_ABS: u16 = 0x03;
    const REL_X: u16 = 0x00;
    const REL_Y: u16 = 0x01;
    const REL_HWHEEL: u16 = 0x06;
    const REL_WHEEL: u16 = 0x08;
    const ABS_X: u16 = 0x00;
    const ABS_Y: u16 = 0x01;
    const ABS_MT_POSITION_X: u16 = 0x35;
    const ABS_MT_POSITION_Y: u16 = 0x36;

    match ev_type {
        // value == 1 is key press; 0 is release, 2 is repeat.
        EV_KEY => ev_value == 1,
        EV_REL => {
            ev_value != 0 && matches!(ev_code, REL_X | REL_Y | REL_WHEEL | REL_HWHEEL)
        }
        EV_ABS => matches!(
            ev_code,
            ABS_X | ABS_Y | ABS_MT_POSITION_X | ABS_MT_POSITION_Y
        ),
        _ => false,
    }
}

/// Returns true if a device looks synthetic/virtual and must be ignored so
/// emulated remote input never feeds back into physical takeover.
pub fn is_virtual_device(sysfs_canonical: Option<&str>, bustype: u16, name: &str) -> bool {
    const BUS_VIRTUAL: u16 = 0x06;
    if bustype == BUS_VIRTUAL {
        return true;
    }
    if let Some(path) = sysfs_canonical {
        if path.starts_with("/sys/devices/virtual/") {
            return true;
        }
    }
    let lower = name.to_ascii_lowercase();
    lower.contains("virtual")
        || lower.contains("uinput")
        || lower.contains("ydotool")
        || lower.contains("lan-mouse")
        || lower.contains("wlr_")
        || lower.contains("wlroots")
}

#[cfg(target_os = "linux")]
mod linux {
    use super::{is_physical_reclaim_event, is_virtual_device};
    use std::{
        collections::HashMap,
        ffi::CString,
        fs,
        os::fd::RawFd,
        path::Path,
        time::{Duration, Instant},
    };
    use tokio::sync::mpsc;

    #[repr(C)]
    struct InputId {
        bustype: u16,
        vendor: u16,
        product: u16,
        version: u16,
    }

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct InputEvent {
        tv_sec: libc::time_t,
        tv_usec: libc::suseconds_t,
        ev_type: u16,
        ev_code: u16,
        ev_value: i32,
    }

    // Linux ioctl constants: _IOR('E', 0x02, struct input_id) and _IOC(_IOC_READ, 'E', 0x06, len)
    const EVIOCGID: libc::c_ulong = 0x8008_4502;
    const EVIOCGNAME_128: libc::c_ulong = 0x8080_4506;

    fn open_physical_device(event_name: &str) -> Option<RawFd> {
        let sysfs_link = format!("/sys/class/input/{event_name}/device");
        let canonical = fs::canonicalize(&sysfs_link)
            .ok()
            .and_then(|p| p.to_str().map(str::to_owned));

        let dev_path = format!("/dev/input/{event_name}");
        let c_path = CString::new(dev_path).ok()?;
        let fd = unsafe { libc::open(c_path.as_ptr(), libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC) };
        if fd < 0 {
            return None;
        }

        let mut id = InputId {
            bustype: 0,
            vendor: 0,
            product: 0,
            version: 0,
        };
        let mut name_buf = [0u8; 128];
        let id_ok = unsafe { libc::ioctl(fd, EVIOCGID as _, &mut id as *mut InputId) } >= 0;
        let name_len = unsafe { libc::ioctl(fd, EVIOCGNAME_128 as _, name_buf.as_mut_ptr()) };
        let name = if name_len > 0 {
            let end = name_buf
                .iter()
                .position(|&b| b == 0)
                .unwrap_or((name_len as usize).min(name_buf.len()));
            String::from_utf8_lossy(&name_buf[..end]).into_owned()
        } else {
            String::new()
        };

        let bustype = if id_ok { id.bustype } else { 0 };
        if is_virtual_device(canonical.as_deref(), bustype, &name) {
            unsafe { libc::close(fd) };
            return None;
        }
        Some(fd)
    }

    fn scan_devices(open_fds: &mut HashMap<String, RawFd>) {
        let Ok(entries) = fs::read_dir(Path::new("/dev/input")) else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !name.starts_with("event") || open_fds.contains_key(&name) {
                continue;
            }
            if let Some(fd) = open_physical_device(&name) {
                open_fds.insert(name, fd);
            }
        }
    }

    pub fn run(tx: mpsc::Sender<()>) {
        let mut open_fds: HashMap<String, RawFd> = HashMap::new();
        scan_devices(&mut open_fds);
        if open_fds.is_empty() {
            log::debug!("physical reclaim: no readable physical /dev/input/event* devices yet");
        } else {
            log::info!(
                "physical reclaim: monitoring {} physical input device(s)",
                open_fds.len()
            );
        }

        let mut last_scan = Instant::now();
        let mut last_emit = Instant::now() - Duration::from_secs(1);

        loop {
            if tx.is_closed() {
                break;
            }
            if last_scan.elapsed() >= Duration::from_secs(5) {
                scan_devices(&mut open_fds);
                last_scan = Instant::now();
            }
            if open_fds.is_empty() {
                std::thread::sleep(Duration::from_millis(500));
                continue;
            }

            let names: Vec<String> = open_fds.keys().cloned().collect();
            let mut pollfds: Vec<libc::pollfd> = names
                .iter()
                .map(|n| libc::pollfd {
                    fd: open_fds[n],
                    events: libc::POLLIN,
                    revents: 0,
                })
                .collect();

            let ret = unsafe { libc::poll(pollfds.as_mut_ptr(), pollfds.len() as libc::nfds_t, 500) };
            if ret <= 0 {
                continue;
            }

            let mut dead = Vec::new();
            let mut triggered = false;
            for (idx, pfd) in pollfds.iter().enumerate() {
                if (pfd.revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL)) != 0 {
                    dead.push(names[idx].clone());
                    continue;
                }
                if (pfd.revents & libc::POLLIN) == 0 {
                    continue;
                }
                let mut buf = [InputEvent {
                    tv_sec: 0,
                    tv_usec: 0,
                    ev_type: 0,
                    ev_code: 0,
                    ev_value: 0,
                }; 32];
                loop {
                    let bytes = unsafe {
                        libc::read(
                            pfd.fd,
                            buf.as_mut_ptr() as *mut libc::c_void,
                            std::mem::size_of_val(&buf),
                        )
                    };
                    if bytes <= 0 {
                        let err = std::io::Error::last_os_error().raw_os_error().unwrap_or(0);
                        if err != libc::EAGAIN && err != libc::EWOULDBLOCK && bytes < 0 {
                            dead.push(names[idx].clone());
                        }
                        break;
                    }
                    let count = (bytes as usize) / std::mem::size_of::<InputEvent>();
                    for ev in &buf[..count] {
                        if is_physical_reclaim_event(ev.ev_type, ev.ev_code, ev.ev_value) {
                            triggered = true;
                        }
                    }
                }
            }

            for name in dead {
                if let Some(fd) = open_fds.remove(&name) {
                    unsafe { libc::close(fd) };
                }
            }

            if triggered && last_emit.elapsed() >= Duration::from_millis(150) {
                last_emit = Instant::now();
                let _ = tx.try_send(());
            }
        }

        for (_, fd) in open_fds {
            unsafe { libc::close(fd) };
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn physical_events_ignore_key_release_and_repeat() {
        assert!(is_physical_reclaim_event(0x01, 30, 1)); // EV_KEY press
        assert!(!is_physical_reclaim_event(0x01, 30, 0)); // EV_KEY release
        assert!(!is_physical_reclaim_event(0x01, 30, 2)); // EV_KEY repeat
        assert!(is_physical_reclaim_event(0x02, 0x00, 4)); // EV_REL REL_X
        assert!(!is_physical_reclaim_event(0x02, 0x00, 0)); // zero motion
        assert!(is_physical_reclaim_event(0x03, 0x35, 100)); // ABS_MT_POSITION_X
        assert!(!is_physical_reclaim_event(0x00, 0x00, 0)); // EV_SYN
    }

    #[test]
    fn virtual_devices_are_filtered_out() {
        assert!(is_virtual_device(Some("/sys/devices/virtual/input/input12"), 0x03, "Mouse"));
        assert!(is_virtual_device(Some("/sys/devices/pci0000:00/usb1"), 0x06, "Mouse"));
        assert!(is_virtual_device(None, 0x03, "ydotool virtual device"));
        assert!(is_virtual_device(None, 0x03, "wlroots virtual pointer"));
        assert!(!is_virtual_device(
            Some("/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2"),
            0x03,
            "Logitech MX Master 3S"
        ));
    }
}
