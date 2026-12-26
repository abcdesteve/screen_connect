mod capture;
mod egfx;
mod h264_encoder;
mod input;
mod tls;

use std::net::{IpAddr, SocketAddr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use clap::{Parser, ValueEnum};
use ironrdp_displaycontrol::pdu::DisplayControlMonitorLayout;
use ironrdp_egfx::pdu::Avc420Region;
use ironrdp_pdu::geometry::InclusiveRectangle;
use ironrdp_pdu::rdp::capability_sets::server_codecs_capabilities;
use ironrdp_server::{
    BitmapUpdate, ConnectionPolicy, CredentialDecision, CredentialValidationError,
    CredentialValidator, Credentials, DesktopSize, DisplayContext, DisplayUpdate, GfxServerHandle,
    RdpServer, RdpServerDisplay, RdpServerDisplayUpdates, ServerResult,
};
use serde::Deserialize;
use tokio::io::{AsyncBufReadExt as _, BufReader};
use tokio::sync::{mpsc, watch};
use tracing::{debug, error, info, warn};

use crate::capture::{
    CaptureRect, CaptureStatus, ScreenCapturer, enable_per_monitor_dpi_awareness,
    primary_screen_size,
};
use crate::egfx::{ScreenGfxFactory, ScreenGfxShared};
use crate::h264_encoder::MfH264Encoder;
use crate::input::Win32InputHandler;

/// Debounce period for honoring `DisplayContext::display_suppressed` (per ironrdp-server docs).
const SUPPRESS_DEBOUNCE: Duration = Duration::from_secs(1);

/// How long to wait at session start for an EGFX-capable client to finish DVC negotiation
/// before falling back to FastPath QOI bitmap updates.
const EGFX_HANDSHAKE_WAIT: Duration = Duration::from_millis(700);

#[derive(Debug, Clone, Copy, ValueEnum)]
enum CliConnectionPolicy {
    Preempt,
    Queue,
    Reject,
}

impl From<CliConnectionPolicy> for ConnectionPolicy {
    fn from(p: CliConnectionPolicy) -> Self {
        match p {
            CliConnectionPolicy::Preempt => ConnectionPolicy::Preempt,
            CliConnectionPolicy::Queue => ConnectionPolicy::Queue,
            CliConnectionPolicy::Reject => ConnectionPolicy::Reject,
        }
    }
}

/// Lightweight, self-contained Windows RDP server for ScreenConnect built on `ironrdp-server`.
/// Captures any monitor rectangle (physical or Parsec VDD) via DXGI Desktop Duplication
/// and streams hardware H.264 over MS-RDPEGFX AVC420 (with fast QOI bitmap fallback).
#[derive(Parser, Debug)]
#[command(name = "screenconnect-rdp-server", version, about)]
struct Cli {
    /// IP address to bind TCP listener on.
    #[arg(long, default_value = "0.0.0.0")]
    bind: IpAddr,

    /// TCP port to listen on for RDP connections.
    #[arg(long, default_value_t = 3390)]
    port: u16,

    /// Capture rectangle top-left X coordinate in virtual desktop pixels (may be negative).
    #[arg(long, default_value_t = 0, allow_hyphen_values = true)]
    x: i32,

    /// Capture rectangle top-left Y coordinate in virtual desktop pixels (may be negative).
    #[arg(long, default_value_t = 0, allow_hyphen_values = true)]
    y: i32,

    /// Capture rectangle width in physical pixels (0 = auto-detect primary monitor width).
    #[arg(long, default_value_t = 0)]
    width: u32,

    /// Capture rectangle height in physical pixels (0 = auto-detect primary monitor height).
    #[arg(long, default_value_t = 0)]
    height: u32,

    /// Target capture frame rate (10..=120).
    #[arg(long, default_value_t = 60)]
    fps: u32,

    /// Target H.264 EGFX bitrate in kbps (1000..=80000).
    #[arg(long, default_value_t = 12000)]
    bitrate_kbps: u32,

    /// Output resolution scale factor (0.25..=1.0).
    #[arg(long, default_value_t = 1.0)]
    scale: f32,

    /// Preferred codec hint (EGFX uses H.264 AVC420 per MS-RDPEGFX spec).
    #[arg(long, default_value = "h264")]
    codec: String,

    /// Required RDP username (ignored when --no-auth is set).
    #[arg(long, default_value = "screenconnect")]
    username: String,

    /// Required RDP password (ignored when --no-auth is set).
    #[arg(long, default_value = "screenconnect")]
    password: String,

    /// Disable credential validation (accept any or blank username/password).
    #[arg(long, default_value_t = false)]
    no_auth: bool,

    /// Disable TLS and use Standard RDP Security (no TLS handshake).
    #[arg(long, default_value_t = false)]
    no_tls: bool,

    /// Do not composite the Windows mouse cursor onto captured frames.
    #[arg(long, default_value_t = false)]
    no_cursor: bool,

    /// Disable MS-RDPEGFX AVC420 H.264 pipeline and force FastPath QOI bitmaps.
    #[arg(long, default_value_t = false)]
    no_egfx: bool,

    /// How to handle a second incoming connection while a session is active.
    #[arg(long, value_enum, default_value_t = CliConnectionPolicy::Preempt)]
    connection_policy: CliConnectionPolicy,

    /// Log level filter (error, warn, info, debug, trace).
    #[arg(long, default_value = "info")]
    log_level: String,
}

#[derive(Debug, Clone, Copy)]
struct StreamConfig {
    fps: u32,
    bitrate_kbps: u32,
    scale: f32,
}

/// Validates client username & password while ignoring domain differences.
struct ScreenConnectCredentialValidator {
    username: String,
    password: String,
}

#[async_trait::async_trait]
impl CredentialValidator for ScreenConnectCredentialValidator {
    async fn validate(
        &self,
        credentials: &Credentials,
    ) -> Result<CredentialDecision, CredentialValidationError> {
        let user_ok = credentials.username.eq_ignore_ascii_case(&self.username);
        let pass_ok = credentials.password == self.password;
        if user_ok && pass_ok {
            info!(username = %credentials.username, "Accepted RDP credentials");
            Ok(CredentialDecision::Accept)
        } else {
            warn!(username = %credentials.username, "Rejected invalid RDP credentials");
            Ok(CredentialDecision::Reject)
        }
    }
}

enum WorkerEvent {
    Bitmap(BitmapUpdate),
    Resize(DesktopSize),
}

struct ScreenDisplay {
    rect_rx: watch::Receiver<CaptureRect>,
    cfg_rx: watch::Receiver<StreamConfig>,
    redraw_flag: Arc<AtomicBool>,
    gfx_shared: Arc<ScreenGfxShared>,
    draw_cursor: bool,
    enable_egfx: bool,
}

#[async_trait::async_trait]
impl RdpServerDisplay for ScreenDisplay {
    async fn size(&mut self) -> DesktopSize {
        let r = *self.rect_rx.borrow();
        DesktopSize {
            width: r.width,
            height: r.height,
        }
    }

    async fn updates(&mut self, ctx: DisplayContext) -> ServerResult<Box<dyn RdpServerDisplayUpdates>> {
        let rect_rx = self.rect_rx.clone();
        let cfg_rx = self.cfg_rx.clone();
        let rect = *rect_rx.borrow();
        let cfg = *cfg_rx.borrow();

        let gfx_handle = if self.enable_egfx {
            ctx.gfx_handle.clone()
        } else {
            None
        };

        info!(
            x = rect.x,
            y = rect.y,
            src_w = rect.src_width,
            src_h = rect.src_height,
            out_w = rect.width,
            out_h = rect.height,
            fps = cfg.fps,
            bitrate_kbps = cfg.bitrate_kbps,
            egfx_offered = gfx_handle.is_some(),
            "Started RDP display update stream (dedicated DXGI + EGFX H.264 worker)"
        );

        let (event_tx, event_rx) = mpsc::channel::<WorkerEvent>(2);
        let stop_flag = Arc::new(AtomicBool::new(false));

        let worker_stop = Arc::clone(&stop_flag);
        let worker_redraw = Arc::clone(&self.redraw_flag);
        let worker_suppressed = Arc::clone(&ctx.display_suppressed);
        let worker_gfx_shared = Arc::clone(&self.gfx_shared);
        let draw_cursor = self.draw_cursor;

        let worker = std::thread::Builder::new()
            .name("rdp-capture-enc".to_owned())
            .spawn(move || {
                run_capture_worker(
                    rect_rx,
                    cfg_rx,
                    event_tx,
                    worker_stop,
                    worker_redraw,
                    worker_suppressed,
                    gfx_handle,
                    worker_gfx_shared,
                    draw_cursor,
                );
            })
            .ok();

        Ok(Box::new(ScreenDisplayUpdates {
            event_rx,
            stop_flag,
            worker,
        }))
    }

    fn request_layout(&mut self, layout: DisplayControlMonitorLayout) {
        info!(?layout, "Client requested display layout (controlled via host stdin set_rect)");
    }

    fn request_redraw(&mut self, area: InclusiveRectangle) {
        debug!(?area, "Client requested redraw");
        self.redraw_flag.store(true, Ordering::Release);
    }

    async fn offers_display_control(&mut self) -> bool {
        false
    }
}

/// 100% cancel-safe `RdpServerDisplayUpdates`: simply awaits events from the dedicated
/// COM/D3D11/MF-affine capture+encode worker thread.
struct ScreenDisplayUpdates {
    event_rx: mpsc::Receiver<WorkerEvent>,
    stop_flag: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

#[async_trait::async_trait]
impl RdpServerDisplayUpdates for ScreenDisplayUpdates {
    async fn next_update(&mut self) -> ServerResult<Option<DisplayUpdate>> {
        match self.event_rx.recv().await {
            Some(WorkerEvent::Bitmap(b)) => Ok(Some(DisplayUpdate::Bitmap(b))),
            Some(WorkerEvent::Resize(sz)) => Ok(Some(DisplayUpdate::Resize(sz))),
            None => Ok(None),
        }
    }
}

impl Drop for ScreenDisplayUpdates {
    fn drop(&mut self) {
        self.stop_flag.store(true, Ordering::Release);
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn run_capture_worker(
    mut rect_rx: watch::Receiver<CaptureRect>,
    mut cfg_rx: watch::Receiver<StreamConfig>,
    event_tx: mpsc::Sender<WorkerEvent>,
    stop_flag: Arc<AtomicBool>,
    redraw_flag: Arc<AtomicBool>,
    display_suppressed: Arc<AtomicBool>,
    gfx_handle: Option<GfxServerHandle>,
    gfx_shared: Arc<ScreenGfxShared>,
    draw_cursor: bool,
) {
    let mut capturer = match ScreenCapturer::new(draw_cursor) {
        Ok(c) => c,
        Err(e) => {
            error!(error = %e, "Failed to initialize ScreenCapturer in worker thread");
            return;
        }
    };

    let mut current_rect = *rect_rx.borrow_and_update();
    let mut session_dims = (current_rect.width, current_rect.height);
    let mut current_cfg = *cfg_rx.borrow_and_update();
    let mut encoder: Option<MfH264Encoder> = None;
    let mut encoder_failed = false;
    let mut egfx_surface_id: Option<u16> = None;
    let mut sent_first_frame = false;
    let mut force_full = true;
    let mut force_frames_remaining: u8 = 3;
    let mut suppressed_since: Option<Instant> = None;
    let session_start = Instant::now();
    let mut frames_sent: u64 = 0;
    let mut last_stats_log = Instant::now();

    // Wait briefly at session start for an EGFX-capable client to complete DVC handshake
    // so we don't send a FastPath bitmap before EGFX claims the output surface.
    if gfx_handle.is_some() {
        let deadline = Instant::now() + EGFX_HANDSHAKE_WAIT;
        while !stop_flag.load(Ordering::Acquire)
            && !gfx_shared.is_ready()
            && Instant::now() < deadline
        {
            std::thread::sleep(Duration::from_millis(10));
        }
        if !gfx_shared.is_ready() {
            info!("EGFX did not become ready within 700ms; using FastPath QOI bitmap mode");
        }
    }

    let mut next_frame_at = Instant::now();

    while !stop_flag.load(Ordering::Acquire) {
        // 1. Apply any dynamic config changes (fps / bitrate / scale)
        if cfg_rx.has_changed().unwrap_or(false) {
            let new_cfg = *cfg_rx.borrow_and_update();
            current_cfg = new_cfg;
            if let Some(ref mut enc) = encoder {
                if enc.fps() != new_cfg.fps {
                    encoder = None; // recreate for new frame rate
                } else if enc.bitrate_kbps() != new_cfg.bitrate_kbps {
                    enc.set_bitrate_kbps(new_cfg.bitrate_kbps);
                }
            }
            info!(
                fps = new_cfg.fps,
                bitrate_kbps = new_cfg.bitrate_kbps,
                scale = new_cfg.scale,
                "Applied live RDP stream config in worker"
            );
        }

        // 2. Apply any dynamic capture rect changes (rotation / monitor switch / scale)
        if rect_rx.has_changed().unwrap_or(false) {
            let new_rect = *rect_rx.borrow_and_update();
            let prev = current_rect;
            current_rect = new_rect;

            if (new_rect.width, new_rect.height) != session_dims {
                session_dims = (new_rect.width, new_rect.height);
                // Display rotated or resized: recreate DXGI duplication + staging texture
                // so portrait/landscape dimensions never mismatch old staging buffers!
                capturer.reset_dxgi();

                let egfx_active =
                    gfx_handle.is_some() && gfx_shared.is_ready() && !encoder_failed;
                if egfx_active {
                    encoder = None;
                    if let Some(ref gfx) = gfx_handle {
                        let sid = {
                            let Ok(mut server) = gfx.lock() else {
                                break;
                            };
                            server.resize(new_rect.width, new_rect.height);
                            let s = server.create_surface(new_rect.width, new_rect.height);
                            if let Some(id) = s {
                                server.map_surface_to_output(id, 0, 0);
                            }
                            s
                        };
                        if let Some(id) = sid {
                            egfx_surface_id = Some(id);
                            gfx_shared.flush(gfx);
                            force_full = true;
                            force_frames_remaining = 4;
                            // Do NOT send WorkerEvent::GraphicsResize here!
                            // ironrdp-server 0.15 downgrades GraphicsResize to DisplayUpdate::Resize
                            // (sending DeactivateAll and killing EGFX) when its internal
                            // pipeline_output tracker doesn't match custom ScreenGfxFactory flushes.
                            // Our server.resize() + create_surface() + map_surface_to_output() + flush()
                            // already delivers EGFX ResetGraphics + CreateSurface + MapSurfaceToOutput
                            // in-place without tearing down the session!
                            info!(
                                new_w = new_rect.width,
                                new_h = new_rect.height,
                                "Applied in-place EGFX resize (ResetGraphics + CreateSurface)"
                            );
                            continue;
                        }
                    }
                }

                info!(
                    new_w = new_rect.width,
                    new_h = new_rect.height,
                    "Triggering RDP DisplayUpdate::Resize"
                );
                let _ = event_tx.blocking_send(WorkerEvent::Resize(DesktopSize {
                    width: new_rect.width,
                    height: new_rect.height,
                }));
                return;
            } else if new_rect.x != prev.x || new_rect.y != prev.y {
                capturer.invalidate_prev();
                force_full = true;
            }
        }

        // 3. Honor debounced SuppressOutput
        if sent_first_frame && display_suppressed.load(Ordering::Acquire) {
            let since = *suppressed_since.get_or_insert_with(Instant::now);
            if since.elapsed() >= SUPPRESS_DEBOUNCE {
                std::thread::sleep(Duration::from_millis(25));
                continue;
            }
        } else if suppressed_since.take().is_some() {
            force_full = true;
        }

        if redraw_flag.swap(false, Ordering::AcqRel) {
            force_full = true;
        }
        if force_frames_remaining > 0 {
            force_full = true;
            force_frames_remaining -= 1;
        }

        // 4. Frame pacing
        let frame_period = Duration::from_micros(1_000_000 / u64::from(current_cfg.fps.clamp(10, 120)));
        let now = Instant::now();
        if now < next_frame_at {
            let sleep_for = (next_frame_at - now).min(Duration::from_millis(20));
            std::thread::sleep(sleep_for);
            continue;
        }
        next_frame_at = now + frame_period;

        let timeout_ms = (frame_period.as_millis() as u32).clamp(2, 16);
        let egfx_active = gfx_handle.is_some() && gfx_shared.is_ready() && !encoder_failed;

        if egfx_active {
            let Some(ref gfx) = gfx_handle else {
                continue;
            };

            // Initialize H.264 encoder if needed
            if encoder.is_none() {
                match MfH264Encoder::new(
                    current_rect.width,
                    current_rect.height,
                    current_cfg.fps,
                    current_cfg.bitrate_kbps,
                ) {
                    Ok(enc) => {
                        encoder = Some(enc);
                    }
                    Err(e) => {
                        warn!(error = %e, "Media Foundation H.264 init failed; falling back to QOI");
                        encoder_failed = true;
                        continue;
                    }
                }
            }

            // Initialize EGFX surface if needed
            if egfx_surface_id.is_none() {
                let sid = {
                    let Ok(mut server) = gfx.lock() else {
                        break;
                    };
                    server.resize(current_rect.width, current_rect.height);
                    let s = server.create_surface(current_rect.width, current_rect.height);
                    if let Some(id) = s {
                        server.map_surface_to_output(id, 0, 0);
                    }
                    s
                };
                if let Some(id) = sid {
                    egfx_surface_id = Some(id);
                    gfx_shared.flush(gfx);
                    force_full = true;
                    info!(
                        surface_id = id,
                        width = current_rect.width,
                        height = current_rect.height,
                        "EGFX surface created & mapped"
                    );
                } else {
                    std::thread::sleep(Duration::from_millis(10));
                    continue;
                }
            }

            let Some(surface_id) = egfx_surface_id else {
                continue;
            };

            // Respect EGFX in-flight frame ACK backpressure
            let can_send = {
                let Ok(server) = gfx.lock() else {
                    break;
                };
                server.avc420_submission_state(surface_id).is_ok()
            };
            if !can_send {
                std::thread::sleep(Duration::from_millis(2));
                continue;
            }

            let force_idr = force_full || !sent_first_frame;
            match capturer.capture_bgra(current_rect, timeout_ms, force_idr) {
                Ok(CaptureStatus::Frame(bgra)) => {
                    let Some(ref mut enc) = encoder else {
                        continue;
                    };
                    match enc.encode_bgra(bgra, force_idr) {
                        Ok(Some(h264_bytes)) if !h264_bytes.is_empty() => {
                            let region = Avc420Region {
                                left: 0,
                                top: 0,
                                right: current_rect.width,
                                bottom: current_rect.height,
                                quantization_parameter: 22,
                                quality: 85,
                            };
                            let ts_ms = session_start.elapsed().as_millis() as u32;
                            let sent = {
                                let Ok(mut server) = gfx.lock() else {
                                    break;
                                };
                                server
                                    .send_avc420_frame(surface_id, &h264_bytes, &[region], ts_ms)
                                    .is_some()
                            };
                            if sent {
                                if !gfx_shared.flush(gfx) {
                                    break;
                                }
                                sent_first_frame = true;
                                force_full = false;
                                frames_sent += 1;
                                if last_stats_log.elapsed() >= Duration::from_secs(5) {
                                    let secs = last_stats_log.elapsed().as_secs_f64().max(0.001);
                                    let fps = (frames_sent as f64) / secs;
                                    info!(
                                        fps = format_args!("{fps:.1}"),
                                        bitrate_kbps = current_cfg.bitrate_kbps,
                                        frame_bytes = h264_bytes.len(),
                                        "EGFX H.264 stream active"
                                    );
                                    frames_sent = 0;
                                    last_stats_log = Instant::now();
                                }
                            }
                        }
                        Ok(_) => {}
                        Err(e) => {
                            warn!(error = %e, "H.264 encode error; recreating encoder");
                            encoder = None;
                        }
                    }
                }
                Ok(CaptureStatus::Unchanged) => {}
                Err(e) => {
                    warn!(error = %e, "Screen capture error in EGFX loop");
                    std::thread::sleep(Duration::from_millis(10));
                }
            }
        } else {
            // Legacy FastPath QOI bitmap fallback
            let force = force_full || !sent_first_frame;
            match capturer.capture_update(current_rect, timeout_ms, force) {
                Ok(Some(bitmap)) => {
                    sent_first_frame = true;
                    force_full = false;
                    if event_tx.blocking_send(WorkerEvent::Bitmap(bitmap)).is_err() {
                        break;
                    }
                }
                Ok(None) => {}
                Err(e) => {
                    warn!(error = %e, "Screen capture error in bitmap fallback");
                    std::thread::sleep(Duration::from_millis(10));
                }
            }
        }
    }

    debug!("RDP capture worker exited cleanly");
}

/// JSON control command accepted line-by-line on stdin.
/// Supports:
///   `{"cmd":"set_rect","x":0,"y":0,"w":1920,"h":1080}`
///   `{"cmd":"set_fps","fps":60}`
///   `{"cmd":"set_bitrate","bitrate_kbps":12000}`
///   `{"cmd":"set_scale","scale":0.75}`
///   `{"cmd":"force_redraw"}`
#[derive(Debug, Deserialize)]
struct StdinCommand {
    #[serde(default)]
    cmd: Option<String>,
    x: Option<i32>,
    y: Option<i32>,
    #[serde(alias = "width")]
    w: Option<u32>,
    #[serde(alias = "height")]
    h: Option<u32>,
    fps: Option<u32>,
    #[serde(alias = "bitrateKbps")]
    bitrate_kbps: Option<u32>,
    scale: Option<f32>,
}

fn spawn_stdin_control_loop(
    shared_rect: Arc<RwLock<CaptureRect>>,
    rect_tx: watch::Sender<CaptureRect>,
    cfg_tx: watch::Sender<StreamConfig>,
    redraw_flag: Arc<AtomicBool>,
) {
    tokio::spawn(async move {
        let stdin = tokio::io::stdin();
        let mut lines = BufReader::new(stdin).lines();

        while let Ok(Some(line)) = lines.next_line().await {
            let trimmed = line.trim().trim_start_matches('\u{feff}').trim();
            if trimmed.is_empty() {
                continue;
            }

            let parsed: StdinCommand = match serde_json::from_str(trimmed) {
                Ok(cmd) => cmd,
                Err(e) => {
                    warn!(line = %trimmed, error = %e, "Ignoring invalid stdin JSON command");
                    continue;
                }
            };

            let cmd_name = parsed.cmd.as_deref().unwrap_or("set_rect");
            match cmd_name {
                "set_rect" => {
                    let cur = *shared_rect.read().expect("capture rect lock poisoned");
                    let cur_cfg = *cfg_tx.borrow();
                    let new_x = parsed.x.unwrap_or(cur.x);
                    let new_y = parsed.y.unwrap_or(cur.y);
                    let new_w = parsed.w.unwrap_or(u32::from(cur.src_width));
                    let new_h = parsed.h.unwrap_or(u32::from(cur.src_height));
                    let next = CaptureRect::with_scale(
                        new_x,
                        new_y,
                        new_w,
                        new_h,
                        cur_cfg.scale,
                        cur.generation.wrapping_add(1),
                    );
                    *shared_rect.write().expect("capture rect lock poisoned") = next;
                    let _ = rect_tx.send(next);
                    info!(
                        x = next.x,
                        y = next.y,
                        src_w = next.src_width,
                        src_h = next.src_height,
                        out_w = next.width,
                        out_h = next.height,
                        "Applied stdin set_rect"
                    );
                }
                "set_fps" => {
                    if let Some(fps) = parsed.fps {
                        let mut cfg = *cfg_tx.borrow();
                        cfg.fps = fps.clamp(10, 120);
                        let _ = cfg_tx.send(cfg);
                    }
                }
                "set_bitrate" => {
                    if let Some(br) = parsed.bitrate_kbps {
                        let mut cfg = *cfg_tx.borrow();
                        cfg.bitrate_kbps = br.clamp(1000, 80000);
                        let _ = cfg_tx.send(cfg);
                    }
                }
                "set_scale" => {
                    if let Some(sc) = parsed.scale {
                        let mut cfg = *cfg_tx.borrow();
                        cfg.scale = sc.clamp(0.25, 1.0);
                        let _ = cfg_tx.send(cfg);
                        let cur = *shared_rect.read().expect("capture rect lock poisoned");
                        let next = CaptureRect::with_scale(
                            cur.x,
                            cur.y,
                            u32::from(cur.src_width),
                            u32::from(cur.src_height),
                            cfg.scale,
                            cur.generation.wrapping_add(1),
                        );
                        *shared_rect.write().expect("capture rect lock poisoned") = next;
                        let _ = rect_tx.send(next);
                    }
                }
                "force_redraw" => {
                    redraw_flag.store(true, Ordering::Release);
                    debug!("Applied stdin force_redraw");
                }
                other => {
                    warn!(cmd = %other, "Unknown stdin control command");
                }
            }
        }

        debug!("Stdin control channel reached EOF; server continues running");
    });
}

#[tokio::main]
async fn main() -> Result<()> {
    enable_per_monitor_dpi_awareness();

    let cli = Cli::parse();

    let env_filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new(&cli.log_level));
    tracing_subscriber::fmt()
        .with_env_filter(env_filter)
        .with_writer(std::io::stderr)
        .with_target(false)
        .init();

    let (auto_w, auto_h) = primary_screen_size();
    let init_w = if cli.width == 0 {
        u32::from(auto_w)
    } else {
        cli.width
    };
    let init_h = if cli.height == 0 {
        u32::from(auto_h)
    } else {
        cli.height
    };
    let init_cfg = StreamConfig {
        fps: cli.fps.clamp(10, 120),
        bitrate_kbps: cli.bitrate_kbps.clamp(1000, 80000),
        scale: cli.scale.clamp(0.25, 1.0),
    };
    let init_rect = CaptureRect::with_scale(cli.x, cli.y, init_w, init_h, init_cfg.scale, 0);

    let shared_rect = Arc::new(RwLock::new(init_rect));
    let (rect_tx, rect_rx) = watch::channel(init_rect);
    let (cfg_tx, cfg_rx) = watch::channel(init_cfg);
    let redraw_flag = Arc::new(AtomicBool::new(false));
    let gfx_shared = ScreenGfxShared::new();

    spawn_stdin_control_loop(
        Arc::clone(&shared_rect),
        rect_tx,
        cfg_tx,
        Arc::clone(&redraw_flag),
    );

    let addr = SocketAddr::new(cli.bind, cli.port);
    let input_handler = Win32InputHandler::new(Arc::clone(&shared_rect));
    let display_handler = ScreenDisplay {
        rect_rx,
        cfg_rx,
        redraw_flag,
        gfx_shared: Arc::clone(&gfx_shared),
        draw_cursor: !cli.no_cursor,
        enable_egfx: !cli.no_egfx,
    };

    // Fast QOI + RemoteFX bitmap fallback (Zstd QOIZ feature disabled for low latency).
    let codecs = server_codecs_capabilities(&[])
        .map_err(|e| anyhow::anyhow!("building server codec capabilities: {e}"))?;

    let builder = RdpServer::builder().with_addr(addr);
    let builder = if cli.no_tls {
        info!("Security mode: Standard RDP Security (no TLS)");
        builder.with_no_security()
    } else {
        info!("Security mode: TLS (ephemeral self-signed X.509 certificate)");
        let acceptor = tls::build_self_signed_tls_acceptor()
            .context("building self-signed TLS acceptor")?;
        builder.with_tls(acceptor)
    };

    let mut builder = builder
        .with_input_handler(input_handler)
        .with_display_handler(display_handler)
        .with_bitmap_codecs(codecs)
        .with_connection_policy(cli.connection_policy.into());

    if !cli.no_egfx {
        let gfx_factory = ScreenGfxFactory::new(Arc::clone(&gfx_shared));
        builder = builder.with_gfx_factory(Some(Box::new(gfx_factory)));
    }

    if cli.no_auth {
        info!("Authentication: disabled (--no-auth)");
        builder = builder.with_credential_validator(None);
    } else {
        info!(username = %cli.username, "Authentication: username/password enabled");
        let validator = Arc::new(ScreenConnectCredentialValidator {
            username: cli.username.clone(),
            password: cli.password.clone(),
        });
        builder = builder.with_credential_validator(Some(validator));
    }

    let mut server = builder.build();

    info!(
        %addr,
        x = init_rect.x,
        y = init_rect.y,
        src_w = init_rect.src_width,
        src_h = init_rect.src_height,
        out_w = init_rect.width,
        out_h = init_rect.height,
        fps = init_cfg.fps,
        bitrate_kbps = init_cfg.bitrate_kbps,
        scale = init_cfg.scale,
        codec_hint = %cli.codec,
        egfx = !cli.no_egfx,
        cursor = !cli.no_cursor,
        policy = ?cli.connection_policy,
        "ScreenConnect RDP server listening"
    );

    tokio::select! {
        res = server.run() => {
            if let Err(e) = res {
                error!(error = %e, "RDP server terminated with error");
                return Err(e.into());
            }
        }
        _ = tokio::signal::ctrl_c() => {
            info!("Received Ctrl+C; shutting down ScreenConnect RDP server");
        }
    }

    Ok(())
}
