use futures::{Stream, StreamExt, stream::SelectAll};
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
#[cfg(unix)]
use std::path::PathBuf;
use std::{
    io::ErrorKind,
    pin::Pin,
    task::{Context, Poll},
    time::Duration,
};

use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader, ReadHalf, WriteHalf};
use tokio_stream::wrappers::LinesStream;

#[cfg(unix)]
use tokio::net::UnixListener;
#[cfg(unix)]
use tokio::net::UnixStream;

#[cfg(windows)]
use tokio::net::TcpListener;
#[cfg(windows)]
use tokio::net::TcpStream;

use crate::{FrontendEvent, FrontendRequest, IpcError, IpcListenerCreationError};

pub struct AsyncFrontendListener {
    #[cfg(windows)]
    listener: TcpListener,
    #[cfg(unix)]
    listener: UnixListener,
    #[cfg(unix)]
    socket_path: PathBuf,
    #[cfg(unix)]
    line_streams: SelectAll<LinesStream<BufReader<ReadHalf<UnixStream>>>>,
    #[cfg(windows)]
    line_streams: SelectAll<LinesStream<BufReader<ReadHalf<TcpStream>>>>,
    #[cfg(unix)]
    tx_streams: Vec<WriteHalf<UnixStream>>,
    #[cfg(windows)]
    tx_streams: Vec<WriteHalf<TcpStream>>,
}

impl AsyncFrontendListener {
    pub async fn new() -> Result<Self, IpcListenerCreationError> {
        #[cfg(unix)]
        {
            let socket_path = crate::default_socket_path()?;
            Self::bind_path(socket_path).await
        }

        #[cfg(windows)]
        {
            let listener = match TcpListener::bind("127.0.0.1:5252").await {
                Ok(ls) => ls,
                // some other lan-mouse instance has bound the socket in the meantime
                Err(e) if e.kind() == ErrorKind::AddrInUse => {
                    return Err(IpcListenerCreationError::AlreadyRunning);
                }
                Err(e) => return Err(IpcListenerCreationError::Bind(e)),
            };
            Ok(Self {
                listener,
                line_streams: SelectAll::new(),
                tx_streams: vec![],
            })
        }
    }

    #[cfg(unix)]
    pub async fn bind_path(socket_path: PathBuf) -> Result<Self, IpcListenerCreationError> {
        log::debug!("remove socket: {socket_path:?}");
        if socket_path.exists() {
            // try to connect to see if some other instance
            // of lan-mouse is already running
            match UnixStream::connect(&socket_path).await {
                // connected -> lan-mouse is already running
                Ok(_) => return Err(IpcListenerCreationError::AlreadyRunning),
                // lan-mouse is not running but a socket was left behind
                Err(e) => {
                    log::debug!("{socket_path:?}: {e} - removing left behind socket");
                    let _ = std::fs::remove_file(&socket_path);
                }
            }
        }
        let listener = match UnixListener::bind(&socket_path) {
            Ok(ls) => ls,
            // some other lan-mouse instance has bound the socket in the meantime
            Err(e) if e.kind() == ErrorKind::AddrInUse => {
                return Err(IpcListenerCreationError::AlreadyRunning);
            }
            Err(e) => return Err(IpcListenerCreationError::Bind(e)),
        };
        let _ = std::fs::set_permissions(&socket_path, std::fs::Permissions::from_mode(0o600));
        Ok(Self {
            listener,
            socket_path,
            line_streams: SelectAll::new(),
            tx_streams: vec![],
        })
    }

    pub async fn broadcast(&mut self, notify: FrontendEvent) {
        // encode event
        let mut json = serde_json::to_string(&notify).unwrap();
        json.push('\n');

        let mut keep = vec![];
        for tx in self.tx_streams.iter_mut() {
            // Bound writes so one stalled IPC client cannot deadlock the daemon,
            // and use write_all so partial writes never corrupt JSON framing.
            match tokio::time::timeout(Duration::from_millis(50), tx.write_all(json.as_bytes()))
                .await
            {
                Ok(Ok(())) => keep.push(true),
                Ok(Err(_)) | Err(_) => {
                    log::debug!("dropping unresponsive or disconnected IPC client");
                    keep.push(false);
                }
            }
        }

        // could not find a better solution because async
        let mut keep = keep.into_iter();
        self.tx_streams.retain(|_| keep.next().unwrap());
    }
}

#[cfg(unix)]
impl Drop for AsyncFrontendListener {
    fn drop(&mut self) {
        log::debug!("remove socket: {:?}", self.socket_path);
        let _ = std::fs::remove_file(&self.socket_path);
    }
}

impl Stream for AsyncFrontendListener {
    type Item = Result<FrontendRequest, IpcError>;
    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        loop {
            match self.line_streams.poll_next_unpin(cx) {
                Poll::Ready(Some(Ok(l))) => {
                    let request = serde_json::from_str(l.as_str()).map_err(|e| e.into());
                    return Poll::Ready(Some(request));
                }
                Poll::Ready(Some(Err(e))) => {
                    log::debug!("ignoring IPC client read error: {e}");
                    continue;
                }
                Poll::Ready(None) | Poll::Pending => break,
            }
        }
        let mut sync = false;
        while let Poll::Ready(Ok((stream, _))) = self.listener.poll_accept(cx) {
            let (rx, tx) = tokio::io::split(stream);
            let buf_reader = BufReader::new(rx);
            let lines = buf_reader.lines();
            let lines = LinesStream::new(lines);
            self.line_streams.push(lines);
            self.tx_streams.push(tx);
            sync = true;
        }
        if sync {
            Poll::Ready(Some(Ok(FrontendRequest::Sync)))
        } else {
            Poll::Pending
        }
    }
}
