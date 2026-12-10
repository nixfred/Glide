use crate::client::ClientManager;
use lan_mouse_ipc::{ClientHandle, DEFAULT_PORT};
use lan_mouse_proto::{MAX_EVENT_SIZE, ProtoEvent};
use local_channel::mpsc::{Receiver, Sender, channel};
use std::{
    cell::{Cell, RefCell},
    collections::{HashMap, HashSet},
    io,
    net::{IpAddr, SocketAddr},
    rc::Rc,
    sync::Arc,
    time::Duration,
};
use thiserror::Error;
use tokio::{
    net::UdpSocket,
    sync::Mutex,
    task::{JoinSet, spawn_local},
};
use webrtc_dtls::{
    config::{Config, ExtendedMasterSecretType},
    conn::DTLSConn,
    crypto::Certificate,
};
use webrtc_util::Conn;

#[derive(Debug, Error)]
pub(crate) enum LanMouseConnectionError {
    #[error(transparent)]
    Bind(#[from] io::Error),
    #[error(transparent)]
    Dtls(#[from] webrtc_dtls::Error),
    #[error(transparent)]
    Webrtc(#[from] webrtc_util::Error),
    #[error("not connected")]
    NotConnected,
    #[error("emulation is disabled on the target device")]
    TargetEmulationDisabled,
    #[error("Connection timed out")]
    Timeout,
}

const DEFAULT_CONNECTION_TIMEOUT: Duration = Duration::from_secs(5);

async fn connect(
    addr: SocketAddr,
    cert: Certificate,
    expected_fingerprint: String,
    bind_address: IpAddr,
) -> Result<(Arc<dyn Conn + Sync + Send>, SocketAddr), (SocketAddr, LanMouseConnectionError)> {
    log::info!("connecting to {addr} ...");
    let conn = Arc::new(
        UdpSocket::bind(SocketAddr::new(bind_address, 0))
            .await
            .map_err(|e| (addr, e.into()))?,
    );
    conn.connect(addr).await.map_err(|e| (addr, e.into()))?;
    let config = Config {
        certificates: vec![cert],
        server_name: "ignored".to_owned(),
        // Self-signed device certificates are verified by their SSH-paired pins.
        insecure_skip_verify: true,
        verify_peer_certificate: Some(Arc::new(move |certs, _| {
            if certs.len() == 1
                && crate::crypto::generate_fingerprint(&certs[0]) == expected_fingerprint
            {
                Ok(())
            } else {
                Err(webrtc_dtls::Error::ErrVerifyDataMismatch)
            }
        })),
        extended_master_secret: ExtendedMasterSecretType::Require,
        ..Default::default()
    };
    let timeout = tokio::time::sleep(DEFAULT_CONNECTION_TIMEOUT);
    tokio::select! {
        _ = timeout => Err((addr, LanMouseConnectionError::Timeout)),
        result = DTLSConn::new(conn, config, true, None) => match result {
            Ok(dtls_conn) => Ok((Arc::new(dtls_conn), addr)),
            Err(e) => Err((addr, e.into())),
        }
    }
}

#[derive(Clone)]
struct ConnectionIdentity {
    cert: Certificate,
    peers: Rc<RefCell<HashMap<IpAddr, String>>>,
    bind_address: IpAddr,
}

async fn connect_any(
    addrs: &[SocketAddr],
    identity: ConnectionIdentity,
) -> Result<(Arc<dyn Conn + Send + Sync>, SocketAddr), LanMouseConnectionError> {
    let mut joinset = JoinSet::new();
    let peers = identity.peers.borrow().clone();
    for &addr in addrs {
        if let Some(expected) = peers.get(&addr.ip()) {
            joinset.spawn_local(connect(
                addr,
                identity.cert.clone(),
                expected.clone(),
                identity.bind_address,
            ));
        } else {
            log::warn!("Glide: no SSH-paired certificate for {addr}; refusing to send input");
        }
    }
    loop {
        match joinset.join_next().await {
            None => return Err(LanMouseConnectionError::NotConnected),
            Some(r) => match r.expect("join error") {
                Ok(conn) => return Ok(conn),
                Err((a, e)) => {
                    log::warn!("failed to connect to {a}: `{e}`")
                }
            },
        };
    }
}

pub(crate) struct LanMouseConnection {
    identity: ConnectionIdentity,
    client_manager: ClientManager,
    conns: Rc<Mutex<HashMap<SocketAddr, Arc<dyn Conn + Send + Sync>>>>,
    connecting: Rc<Mutex<HashSet<ClientHandle>>>,
    generations: Rc<RefCell<HashMap<ClientHandle, u64>>>,
    recv_rx: Receiver<(ClientHandle, ProtoEvent)>,
    recv_tx: Sender<(ClientHandle, ProtoEvent)>,
}

impl LanMouseConnection {
    pub(crate) fn new(
        cert: Certificate,
        client_manager: ClientManager,
        peers: HashMap<IpAddr, String>,
        bind_address: IpAddr,
    ) -> Self {
        let (recv_tx, recv_rx) = channel();
        Self {
            identity: ConnectionIdentity {
                cert,
                peers: Rc::new(RefCell::new(peers)),
                bind_address,
            },
            client_manager,
            conns: Default::default(),
            connecting: Default::default(),
            generations: Default::default(),
            recv_rx,
            recv_tx,
        }
    }

    pub(crate) fn update_peer_fingerprints(&self, peers: HashMap<IpAddr, String>) {
        self.identity.peers.borrow_mut().clone_from(&peers);
    }

    pub(crate) async fn disconnect_handle(&self, handle: ClientHandle) {
        {
            let mut gens = self.generations.borrow_mut();
            let next = gens.get(&handle).copied().unwrap_or(0).wrapping_add(1);
            gens.insert(handle, next);
        }
        self.connecting.lock().await.remove(&handle);
        if let Some(addr) = self.client_manager.active_addr(handle) {
            let conn = self.conns.lock().await.get(&addr).cloned();
            if let Some(conn) = conn {
                disconnect(&self.client_manager, handle, addr, &conn, &self.conns).await;
            }
        }
        self.client_manager.set_active_addr(handle, None);
        self.client_manager.set_alive(handle, false);
    }

    pub(crate) async fn recv(&mut self) -> (ClientHandle, ProtoEvent) {
        self.recv_rx.recv().await.expect("channel closed")
    }

    pub(crate) async fn send(
        &self,
        event: ProtoEvent,
        handle: ClientHandle,
    ) -> Result<(), LanMouseConnectionError> {
        let (buf, len): ([u8; MAX_EVENT_SIZE], usize) = event.into();
        let buf = &buf[..len];
        if let Some(addr) = self.client_manager.active_addr(handle) {
            let conn = {
                let conns = self.conns.lock().await;
                conns.get(&addr).cloned()
            };
            if let Some(conn) = conn {
                if !self.client_manager.alive(handle) {
                    return Err(LanMouseConnectionError::TargetEmulationDisabled);
                }
                match conn.send(buf).await {
                    Ok(_) => {
                        log::trace!("{event} >->->->->- {addr}");
                        return Ok(());
                    }
                    Err(e) => {
                        log::warn!("client {handle} failed to send: {e}");
                        disconnect(&self.client_manager, handle, addr, &conn, &self.conns).await;
                        return Err(e.into());
                    }
                }
            }
        }

        // check if we are already trying to connect
        let mut connecting = self.connecting.lock().await;
        if !connecting.contains(&handle) {
            connecting.insert(handle);
            let gen = self.generations.borrow().get(&handle).copied().unwrap_or(0);
            // connect in the background
            spawn_local(connect_to_handle(
                self.client_manager.clone(),
                self.identity.clone(),
                handle,
                gen,
                self.generations.clone(),
                self.conns.clone(),
                self.connecting.clone(),
                self.recv_tx.clone(),
            ));
        }
        Err(LanMouseConnectionError::NotConnected)
    }
}

#[allow(clippy::too_many_arguments)]
async fn connect_to_handle(
    client_manager: ClientManager,
    identity: ConnectionIdentity,
    handle: ClientHandle,
    gen: u64,
    generations: Rc<RefCell<HashMap<ClientHandle, u64>>>,
    conns: Rc<Mutex<HashMap<SocketAddr, Arc<dyn Conn + Send + Sync>>>>,
    connecting: Rc<Mutex<HashSet<ClientHandle>>>,
    tx: Sender<(ClientHandle, ProtoEvent)>,
) -> Result<(), LanMouseConnectionError> {
    log::info!("client {handle} connecting ...");
    // sending did not work, figure out active conn.
    if let Some(addrs) = client_manager.get_ips(handle) {
        let port = client_manager.get_port(handle).unwrap_or(DEFAULT_PORT);
        let addrs = addrs
            .into_iter()
            .map(|a| SocketAddr::new(a, port))
            .collect::<Vec<_>>();
        log::info!("client ({handle}) connecting ... (ips: {addrs:?})");
        let res = connect_any(&addrs, identity).await;
        let (conn, addr) = match res {
            Ok(c) => c,
            Err(e) => {
                connecting.lock().await.remove(&handle);
                return Err(e);
            }
        };
        if generations.borrow().get(&handle).copied().unwrap_or(0) != gen {
            let _ = conn.close().await;
            connecting.lock().await.remove(&handle);
            return Err(LanMouseConnectionError::NotConnected);
        }
        log::info!("client ({handle}) connected @ {addr}");
        client_manager.set_active_addr(handle, Some(addr));
        let prev = conns.lock().await.insert(addr, conn.clone());
        if let Some(old) = prev {
            let _ = old.close().await;
        }
        connecting.lock().await.remove(&handle);

        let pong_seen = Rc::new(Cell::new(false));
        // poll connection for active
        spawn_local(ping_pong(addr, conn.clone(), pong_seen.clone()));

        // receiver
        spawn_local(receive_loop(
            client_manager,
            handle,
            gen,
            generations,
            addr,
            conn,
            conns,
            tx,
            pong_seen,
        ));
        return Ok(());
    }
    connecting.lock().await.remove(&handle);
    Err(LanMouseConnectionError::NotConnected)
}

async fn ping_pong(addr: SocketAddr, conn: Arc<dyn Conn + Send + Sync>, pong_seen: Rc<Cell<bool>>) {
    loop {
        let (buf, len) = ProtoEvent::Ping.into();

        // send 4 pings, at least one must be answered
        for _ in 0..4 {
            if let Err(e) = conn.send(&buf[..len]).await {
                log::warn!("{addr}: send error `{e}`, closing connection");
                let _ = conn.close().await;
                return;
            }
            log::trace!("PING >->->->->- {addr}");

            tokio::time::sleep(Duration::from_millis(500)).await;
        }

        if !pong_seen.replace(false) {
            log::warn!("{addr} did not respond, closing connection");
            let _ = conn.close().await;
            return;
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn receive_loop(
    client_manager: ClientManager,
    handle: ClientHandle,
    gen: u64,
    generations: Rc<RefCell<HashMap<ClientHandle, u64>>>,
    addr: SocketAddr,
    conn: Arc<dyn Conn + Send + Sync>,
    conns: Rc<Mutex<HashMap<SocketAddr, Arc<dyn Conn + Send + Sync>>>>,
    tx: Sender<(ClientHandle, ProtoEvent)>,
    pong_seen: Rc<Cell<bool>>,
) {
    let mut buf = [0u8; MAX_EVENT_SIZE];
    while let Ok(n) = conn.recv(&mut buf).await {
        if generations.borrow().get(&handle).copied().unwrap_or(0) != gen {
            let _ = conn.close().await;
            break;
        }
        if let Ok(event) = ProtoEvent::try_from(&buf[..n]) {
            log::trace!("{addr} <==<==<== {event}");
            match event {
                ProtoEvent::Pong(b) => {
                    client_manager.set_active_addr(handle, Some(addr));
                    client_manager.set_alive(handle, b);
                    pong_seen.set(true);
                }
                event => {
                    if tx.send((handle, event)).is_err() {
                        break;
                    }
                }
            }
        }
    }
    log::warn!("recv error");
    if generations.borrow().get(&handle).copied().unwrap_or(0) == gen {
        disconnect(&client_manager, handle, addr, &conn, &conns).await;
    } else {
        let _ = conn.close().await;
    }
}

async fn disconnect(
    client_manager: &ClientManager,
    handle: ClientHandle,
    addr: SocketAddr,
    conn: &Arc<dyn Conn + Send + Sync>,
    conns: &Mutex<HashMap<SocketAddr, Arc<dyn Conn + Send + Sync>>>,
) {
    let _ = conn.close().await;
    let removed = {
        let mut map = conns.lock().await;
        if map.get(&addr).is_some_and(|c| Arc::ptr_eq(c, conn)) {
            map.remove(&addr);
            true
        } else {
            false
        }
    };
    if removed {
        log::warn!("client ({handle}) @ {addr} connection closed");
        if client_manager.active_addr(handle) == Some(addr) {
            client_manager.set_active_addr(handle, None);
            client_manager.set_alive(handle, false);
        }
        let active: Vec<SocketAddr> = conns.lock().await.keys().copied().collect();
        log::info!("active connections: {active:?}");
    }
}
