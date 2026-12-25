use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex as StdMutex};

use ironrdp_dvc::encode_dvc_messages;
use ironrdp_egfx::pdu::{CapabilitiesAdvertisePdu, CapabilitySet};
use ironrdp_egfx::server::{GraphicsPipelineHandler, GraphicsPipelineServer};
use ironrdp_server::{
    EgfxServerMessage, GfxContext, GfxDvcBridge, GfxServerFactory, GfxServerHandle, ServerEvent,
    ServerEventSender,
};
use ironrdp_svc::ChannelFlags;
use tokio::sync::{Notify, mpsc};
use tracing::{debug, info, warn};

/// Shared synchronization state between `ScreenGfxFactory` (ironrdp-server DVC callbacks)
/// and `ScreenDisplayUpdates` (capture + H.264 encode pump).
pub struct ScreenGfxShared {
    event_tx: StdMutex<Option<mpsc::UnboundedSender<ServerEvent>>>,
    ready: AtomicBool,
    ready_notify: Notify,
}

impl ScreenGfxShared {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            event_tx: StdMutex::new(None),
            ready: AtomicBool::new(false),
            ready_notify: Notify::new(),
        })
    }

    pub fn set_event_sender(&self, tx: mpsc::UnboundedSender<ServerEvent>) {
        if let Ok(mut guard) = self.event_tx.lock() {
            *guard = Some(tx);
        }
    }

    pub fn reset_connection(&self) {
        self.ready.store(false, Ordering::Release);
    }

    pub fn is_ready(&self) -> bool {
        self.ready.load(Ordering::Acquire)
    }

    pub fn mark_ready(&self) {
        self.ready.store(true, Ordering::Release);
        self.ready_notify.notify_waiters();
    }

    pub fn mark_closed(&self) {
        self.ready.store(false, Ordering::Release);
        self.ready_notify.notify_waiters();
    }

    pub async fn wait_ready(&self) {
        while !self.ready.load(Ordering::Acquire) {
            self.ready_notify.notified().await;
        }
    }

    /// Drains queued PDUs from `GraphicsPipelineServer` and sends them through `ServerEvent::Egfx`.
    pub fn flush(&self, gfx: &GfxServerHandle) -> bool {
        let tx = match self.event_tx.lock() {
            Ok(g) => g.clone(),
            Err(_) => return false,
        };
        let Some(tx) = tx else {
            return false;
        };

        let (channel_id, dvc_msgs) = {
            let Ok(mut server) = gfx.lock() else {
                return false;
            };
            let Some(cid) = server.channel_id() else {
                return false;
            };
            let msgs = server.drain_output();
            if msgs.is_empty() {
                return true;
            }
            (cid, msgs)
        };

        match encode_dvc_messages(channel_id, dvc_msgs, ChannelFlags::empty()) {
            Ok(messages) if !messages.is_empty() => {
                tx.send(ServerEvent::Egfx(EgfxServerMessage::SendMessages { messages }))
                    .is_ok()
            }
            Ok(_) => true,
            Err(e) => {
                warn!(error = %e, "Failed to encode EGFX DVC messages");
                false
            }
        }
    }
}

struct ScreenGfxHandler {
    shared: Arc<ScreenGfxShared>,
}

impl GraphicsPipelineHandler for ScreenGfxHandler {
    fn capabilities_advertise(&mut self, pdu: &CapabilitiesAdvertisePdu) {
        debug!(count = pdu.0.len(), "EGFX client advertised capabilities");
    }

    fn on_ready(&mut self, negotiated: &CapabilitySet) {
        info!(?negotiated, "EGFX channel ready (AVC420 H.264 pipeline active)");
        self.shared.mark_ready();
    }

    fn on_close(&mut self) {
        debug!("EGFX channel closed");
        self.shared.mark_closed();
    }
}

pub struct ScreenGfxFactory {
    shared: Arc<ScreenGfxShared>,
}

impl ScreenGfxFactory {
    pub fn new(shared: Arc<ScreenGfxShared>) -> Self {
        Self { shared }
    }
}

impl ServerEventSender for ScreenGfxFactory {
    fn set_sender(&mut self, sender: mpsc::UnboundedSender<ServerEvent>) {
        self.shared.set_event_sender(sender);
    }
}

impl GfxServerFactory for ScreenGfxFactory {
    fn build_gfx_handler(&self, _ctx: GfxContext) -> Box<dyn GraphicsPipelineHandler> {
        self.shared.reset_connection();
        Box::new(ScreenGfxHandler {
            shared: Arc::clone(&self.shared),
        })
    }

    fn build_server_with_handle(&self, ctx: GfxContext) -> Option<(GfxDvcBridge, GfxServerHandle)> {
        let handler = self.build_gfx_handler(ctx);
        let mut server = GraphicsPipelineServer::new(handler);
        // Allow up to 4 frames in flight so 60-120 FPS never stalls on network RTT.
        server.set_max_frames_in_flight(4);
        let handle = Arc::new(StdMutex::new(server));
        Some((GfxDvcBridge::new(Arc::clone(&handle)), handle))
    }
}
