use futures::{Stream, StreamExt};
use lan_mouse_proto::{MAX_EVENT_SIZE, ProtoEvent};
use local_channel::mpsc::{Receiver, Sender, channel};
use rustls::pki_types::CertificateDer;
use std::{
    collections::{HashMap, VecDeque},
    net::{IpAddr, SocketAddr},
    rc::Rc,
    sync::{Arc, Mutex, RwLock},
    time::Duration,
};
use thiserror::Error;
use tokio::{
    sync::Mutex as AsyncMutex,
    task::{JoinHandle, spawn_local},
};
use webrtc_dtls::{
    config::{ClientAuthType::RequireAnyClientCert, Config, ExtendedMasterSecretType},
    conn::DTLSConn,
    crypto::Certificate,
    listener::listen,
};
use webrtc_util::{Conn, Error, conn::Listener};

use crate::crypto;

#[derive(Error, Debug)]
pub enum ListenerCreationError {
    #[error(transparent)]
    WebrtcUtil(#[from] webrtc_util::Error),
    #[error(transparent)]
    WebrtcDtls(#[from] webrtc_dtls::Error),
}

type ArcConn = Arc<dyn Conn + Send + Sync>;

pub(crate) enum ListenEvent {
    Msg {
        event: ProtoEvent,
        addr: SocketAddr,
    },
    Accept {
        addr: SocketAddr,
        fingerprint: String,
    },
    Rejected {
        fingerprint: String,
    },
    Disconnected {
        addr: SocketAddr,
    },
}

pub(crate) struct LanMouseListener {
    listen_rx: Receiver<ListenEvent>,
    listen_tx: Sender<ListenEvent>,
    listen_task: JoinHandle<()>,
    conns: Rc<AsyncMutex<Vec<(SocketAddr, ArcConn)>>>,
    authorized_keys: Arc<RwLock<HashMap<String, String>>>,
    allowed_peer_ips: Arc<RwLock<Option<Vec<IpAddr>>>>,
    request_port_change: Sender<u16>,
    port_changed: Receiver<Result<u16, ListenerCreationError>>,
}

const MAX_CONNECTION_ATTEMPTS: usize = 64;

fn verify_client_certificate(
    certs: &[Vec<u8>],
    authorized: &RwLock<HashMap<String, String>>,
    connection_attempts: &Mutex<VecDeque<String>>,
) -> Result<(), webrtc_dtls::Error> {
    if certs.len() != 1 {
        return Err(webrtc_dtls::Error::ErrVerifyDataMismatch);
    }
    let fingerprint = crypto::generate_fingerprint(&certs[0]);
    if authorized.read().expect("lock").contains_key(&fingerprint) {
        Ok(())
    } else {
        let mut attempts = connection_attempts.lock().expect("lock");
        if attempts.len() >= MAX_CONNECTION_ATTEMPTS {
            attempts.pop_front();
        }
        attempts.push_back(fingerprint);
        Err(webrtc_dtls::Error::ErrVerifyDataMismatch)
    }
}

type VerifyPeerCertificateFn = Arc<
    dyn (Fn(&[Vec<u8>], &[CertificateDer<'static>]) -> Result<(), webrtc_dtls::Error>)
        + Send
        + Sync,
>;

impl LanMouseListener {
    pub(crate) async fn new(
        port: u16,
        cert: Certificate,
        authorized_keys: Arc<RwLock<HashMap<String, String>>>,
        bind_address: IpAddr,
        allowed_peer_ips: Arc<RwLock<Option<Vec<IpAddr>>>>,
    ) -> Result<Self, ListenerCreationError> {
        let (listen_tx, listen_rx) = channel();
        let (request_port_change, mut request_port_change_rx) = channel();
        let (port_changed_tx, port_changed) = channel();
        let connection_attempts: Arc<Mutex<VecDeque<String>>> = Default::default();

        let authorized = authorized_keys.clone();
        let verify_peer_certificate: Option<VerifyPeerCertificateFn> = {
            let connection_attempts = connection_attempts.clone();
            Some(Arc::new(
                move |certs: &[Vec<u8>], _chains: &[CertificateDer<'static>]| {
                    verify_client_certificate(certs, &authorized, &connection_attempts)
                },
            ))
        };
        let cfg = Config {
            certificates: vec![cert.clone()],
            extended_master_secret: ExtendedMasterSecretType::Require,
            client_auth: RequireAnyClientCert,
            verify_peer_certificate,
            ..Default::default()
        };

        let listen_addr = SocketAddr::new(bind_address, port);
        let mut listener = listen(listen_addr, cfg.clone()).await?;

        let conns: Rc<AsyncMutex<Vec<(SocketAddr, ArcConn)>>> =
            Rc::new(AsyncMutex::new(Vec::new()));

        let conns_clone = conns.clone();
        let allowed_ips_clone = allowed_peer_ips.clone();
        let listen_task: JoinHandle<()> = {
            let listen_tx = listen_tx.clone();
            let connection_attempts = connection_attempts.clone();
            spawn_local(async move {
                loop {
                    let sleep = tokio::time::sleep(Duration::from_secs(2));
                    tokio::select! {
                        /* workaround for https://github.com/webrtc-rs/webrtc/issues/614 */
                        _ = sleep => continue,
                        c = listener.accept() => match c {
                            Ok((conn, addr)) => {
                                let strict = std::env::var("GLIDE_STRICT_BIND")
                                    .is_ok_and(|v| v == "1" || v.eq_ignore_ascii_case("true"));
                                let rejected = {
                                    let guard = allowed_ips_clone.read().expect("lock");
                                    match guard.as_ref() {
                                        Some(ips) => !ips.contains(&addr.ip()),
                                        None => strict,
                                    }
                                };
                                if rejected {
                                    log::warn!("Glide: rejected connection outside configured LAN peers: {addr}");
                                    let _ = conn.close().await;
                                    continue;
                                }
                                log::info!("dtls client connected, ip: {addr}");
                                let mut conns = conns_clone.lock().await;
                                conns.push((addr, conn.clone()));
                                let dtls_conn: &DTLSConn = conn.as_any().downcast_ref().expect("dtls conn");
                                let certs = dtls_conn.connection_state().await.peer_certificates;
                                let Some(cert) = certs.first() else {
                                    let _ = conn.close().await;
                                    continue;
                                };
                                let fingerprint = crypto::generate_fingerprint(cert);
                                if listen_tx.send(ListenEvent::Accept { addr, fingerprint }).is_err() {
                                    break;
                                }
                                spawn_local(read_loop(conns_clone.clone(), addr, conn, listen_tx.clone()));
                            },
                            Err(e) => {
                                if let Error::Std(ref e) = e {
                                    if let Some(e) = e.0.downcast_ref::<webrtc_dtls::Error>() {
                                        match e {
                                            webrtc_dtls::Error::ErrVerifyDataMismatch => {
                                                if let Some(fingerprint) = connection_attempts.lock().expect("lock").pop_front() {
                                                    listen_tx.send(ListenEvent::Rejected { fingerprint }).expect("channel closed");
                                                }
                                            }
                                            _ => log::warn!("accept: {e}"),
                                        }
                                    } else {
                                        log::warn!("accept: {e:?}");
                                    }
                                } else {
                                    log::warn!("accept: {e:?}");
                                }
                            }
                        },
                        port = request_port_change_rx.recv() => {
                            let port = port.expect("channel closed");
                            let listen_addr = SocketAddr::new(bind_address, port);
                            match listen(listen_addr, cfg.clone()).await {
                                Ok(new_listener) => {
                                    let _ = listener.close().await;
                                    listener = new_listener;
                                    port_changed_tx.send(Ok(port)).expect("channel closed");
                                }
                                Err(e) => {
                                    log::warn!("unable to change port: {e}");
                                    port_changed_tx.send(Err(e.into())).expect("channel closed");
                                }
                            };
                        },
                    };
                }
            })
        };

        Ok(Self {
            conns,
            authorized_keys,
            allowed_peer_ips,
            listen_rx,
            listen_tx,
            listen_task,
            port_changed,
            request_port_change,
        })
    }

    pub(crate) async fn prune_unauthorized(&self) {
        let current = self.conns.lock().await.clone();
        for (addr, conn) in current {
            let ip_allowed = self
                .allowed_peer_ips
                .read()
                .expect("lock")
                .as_ref()
                .is_none_or(|ips| ips.contains(&addr.ip()));
            let fp_allowed = if let Some(dtls_conn) = conn.as_any().downcast_ref::<DTLSConn>() {
                let certs = dtls_conn.connection_state().await.peer_certificates;
                certs.first().is_some_and(|c| {
                    let fp = crypto::generate_fingerprint(c);
                    self.authorized_keys.read().expect("lock").contains_key(&fp)
                })
            } else {
                false
            };
            if !ip_allowed || !fp_allowed {
                log::info!("Glide: closing newly deauthorized peer connection {addr}");
                let _ = conn.close().await;
            }
        }
    }

    pub(crate) fn request_port_change(&mut self, port: u16) {
        self.request_port_change.send(port).expect("channel closed");
    }

    pub(crate) async fn port_changed(&mut self) -> Result<u16, ListenerCreationError> {
        self.port_changed.recv().await.expect("channel closed")
    }

    pub(crate) async fn terminate(&mut self) {
        self.listen_task.abort();
        let conns = self.conns.lock().await;
        for (_, conn) in conns.iter() {
            let _ = conn.close().await;
        }
        self.listen_tx.close();
    }

    pub(crate) async fn reply(&self, addr: SocketAddr, event: ProtoEvent) {
        log::trace!("reply {event} >=>=>=>=>=> {addr}");
        let (buf, len): ([u8; MAX_EVENT_SIZE], usize) = event.into();
        let conns = self.conns.lock().await;
        for (a, conn) in conns.iter() {
            if *a == addr {
                let _ = conn.send(&buf[..len]).await;
            }
        }
    }

    pub(crate) async fn get_certificate_fingerprint(&self, addr: SocketAddr) -> Option<String> {
        if let Some(conn) = self
            .conns
            .lock()
            .await
            .iter()
            .find(|(a, _)| *a == addr)
            .map(|(_, c)| c.clone())
        {
            let conn: &DTLSConn = conn.as_any().downcast_ref().expect("dtls conn");
            let certs = conn.connection_state().await.peer_certificates;
            let cert = certs.first()?;
            let fingerprint = crypto::generate_fingerprint(cert);
            Some(fingerprint)
        } else {
            None
        }
    }
}

impl Stream for LanMouseListener {
    type Item = ListenEvent;

    fn poll_next(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Self::Item>> {
        self.listen_rx.poll_next_unpin(cx)
    }
}

async fn read_loop(
    conns: Rc<AsyncMutex<Vec<(SocketAddr, ArcConn)>>>,
    addr: SocketAddr,
    conn: ArcConn,
    dtls_tx: Sender<ListenEvent>,
) -> Result<(), Error> {
    let mut b = [0u8; MAX_EVENT_SIZE];

    while let Ok(n) = conn.recv(&mut b).await {
        match ProtoEvent::try_from(&b[..n]) {
            Ok(event) => {
                if dtls_tx.send(ListenEvent::Msg { event, addr }).is_err() {
                    break;
                }
            }
            Err(e) => {
                log::warn!("error receiving event: {e}");
                break;
            }
        }
    }
    log::info!("dtls client disconnected {addr:?}");
    let mut conns = conns.lock().await;
    if let Some(index) = conns.iter().position(|(_, c)| Arc::ptr_eq(c, &conn)) {
        conns.remove(index);
    }
    let _ = dtls_tx.send(ListenEvent::Disconnected { addr });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verify_client_certificate_rejects_empty_and_multi_cert_chains_without_panic() {
        let authorized = RwLock::new(HashMap::new());
        let attempts = Mutex::new(VecDeque::new());

        assert!(verify_client_certificate(&[], &authorized, &attempts).is_err());
        assert!(
            verify_client_certificate(&[vec![1u8], vec![2u8]], &authorized, &attempts).is_err()
        );
        assert!(attempts.lock().unwrap().is_empty());

        let cert = vec![42u8; 32];
        let fp = crypto::generate_fingerprint(&cert);
        assert!(verify_client_certificate(std::slice::from_ref(&cert), &authorized, &attempts).is_err());
        assert_eq!(attempts.lock().unwrap().front().map(String::as_str), Some(fp.as_str()));

        authorized.write().unwrap().insert(fp, "peer".into());
        assert!(verify_client_certificate(std::slice::from_ref(&cert), &authorized, &attempts).is_ok());
    }

    #[test]
    fn connection_attempts_queue_is_capped() {
        let authorized = RwLock::new(HashMap::new());
        let attempts = Mutex::new(VecDeque::new());
        for i in 0..(MAX_CONNECTION_ATTEMPTS + 16) {
            let cert = (i as u64).to_be_bytes().to_vec();
            let _ = verify_client_certificate(&[cert], &authorized, &attempts);
        }
        assert_eq!(attempts.lock().unwrap().len(), MAX_CONNECTION_ATTEMPTS);
    }
}
