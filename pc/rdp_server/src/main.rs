mod capture;
mod input;
mod tls;

use std::net::{IpAddr, SocketAddr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use clap::{Parser, ValueEnum};
use ironrdp_displaycontrol::pdu::DisplayControlMonitorLayout;
use ironrdp_pdu::geometry::InclusiveRectangle;
use ironrdp_pdu::rdp::capability_sets::server_codecs_capabilities;
use ironrdp_server::{
    ConnectionPolicy, CredentialDecision, CredentialValidationError, CredentialValidator,
    Credentials, DesktopSize, DisplayContext, DisplayUpdate, RdpServer, RdpServerDisplay,
    RdpServerDisplayUpdates, ServerError, ServerErrorExt as _, ServerResult,
};
use serde::Deserialize;
use tokio::io::{AsyncBufReadExt as _, BufReader};
use tokio::sync::watch;
use tokio::time::{Interval, MissedTickBehavior};
use tracing::{debug, error, info, warn};

use crate::capture::{
    CaptureRect, GdiCapturer, enable_per_monitor_dpi_awareness, primary_screen_size,
};
use crate::input::Win32InputHandler;

/// Debounce period for honoring `DisplayContext::display_suppressed` (per ironrdp-server docs).
const SUPPRESS_DEBOUNCE: Duration = Duration::from_secs(1);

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
/// Captures any monitor rectangle without locking the local Windows desktop session.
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

    /// Target capture frame rate (1..=120).
    #[arg(long, default_value_t = 30)]
    fps: u32,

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
    /// By default an in-memory self-signed TLS certificate is generated automatically.
    #[arg(long, default_value_t = false)]
    no_tls: bool,

    /// Do not composite the Windows hardware mouse cursor onto captured frames.
    #[arg(long, default_value_t = false)]
    no_cursor: bool,

    /// How to handle a second incoming connection while a session is active.
    #[arg(long, value_enum, default_value_t = CliConnectionPolicy::Preempt)]
    connection_policy: CliConnectionPolicy,

    /// Log level filter (error, warn, info, debug, trace).
    #[arg(long, default_value = "info")]
    log_level: String,
}

/// Validates client username & password while ignoring domain differences across mobile/desktop RDP clients.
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

struct ScreenDisplay {
    rect_rx: watch::Receiver<CaptureRect>,
    fps_rx: watch::Receiver<u32>,
    redraw_flag: Arc<AtomicBool>,
    draw_cursor: bool,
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
        let mut rect_rx = self.rect_rx.clone();
        let rect = *rect_rx.borrow_and_update();

        let mut fps_rx = self.fps_rx.clone();
        let fps = *fps_rx.borrow_and_update();

        let capturer = GdiCapturer::new(self.draw_cursor).map_err(|e| {
            ServerError::custom(
                "initializing GDI screen capturer",
                std::io::Error::other(e.to_string()),
            )
        })?;

        let mut tick = make_interval(fps);
        tick.set_missed_tick_behavior(MissedTickBehavior::Skip);

        info!(
            x = rect.x,
            y = rect.y,
            width = rect.width,
            height = rect.height,
            fps,
            "Started RDP display update stream"
        );

        Ok(Box::new(ScreenDisplayUpdates {
            session_size: DesktopSize {
                width: rect.width,
                height: rect.height,
            },
            current_rect: rect,
            rect_rx,
            fps_rx,
            tick,
            capturer,
            display_suppressed: ctx.display_suppressed,
            redraw_flag: Arc::clone(&self.redraw_flag),
            sent_first_frame: false,
            force_full: true,
            suppressed_since: None,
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
        // Layout/resize is driven from the host monitor & stdin JSON commands.
        false
    }
}

struct ScreenDisplayUpdates {
    session_size: DesktopSize,
    current_rect: CaptureRect,
    rect_rx: watch::Receiver<CaptureRect>,
    fps_rx: watch::Receiver<u32>,
    tick: Interval,
    capturer: GdiCapturer,
    display_suppressed: Arc<AtomicBool>,
    redraw_flag: Arc<AtomicBool>,
    sent_first_frame: bool,
    force_full: bool,
    suppressed_since: Option<Instant>,
}

fn make_interval(fps: u32) -> Interval {
    let clamped = fps.clamp(1, 120);
    let period_us = 1_000_000u64 / u64::from(clamped);
    tokio::time::interval(Duration::from_micros(period_us.max(1000)))
}

impl ScreenDisplayUpdates {
    fn apply_rect_change(&mut self, new_rect: CaptureRect) -> Option<DisplayUpdate> {
        let prev = self.current_rect;
        self.current_rect = new_rect;

        if new_rect.width != self.session_size.width || new_rect.height != self.session_size.height
        {
            info!(
                old_w = self.session_size.width,
                old_h = self.session_size.height,
                new_x = new_rect.x,
                new_y = new_rect.y,
                new_w = new_rect.width,
                new_h = new_rect.height,
                "Triggering RDP DisplayUpdate::Resize"
            );
            return Some(DisplayUpdate::Resize(DesktopSize {
                width: new_rect.width,
                height: new_rect.height,
            }));
        }

        if new_rect.x != prev.x || new_rect.y != prev.y {
            info!(
                x = new_rect.x,
                y = new_rect.y,
                w = new_rect.width,
                h = new_rect.height,
                "Capture origin updated without dimension change; forcing full frame"
            );
            self.capturer.invalidate_prev();
            self.force_full = true;
        }
        None
    }

    fn is_output_suppressed(&mut self) -> bool {
        if !self.sent_first_frame {
            return false;
        }
        if self.display_suppressed.load(Ordering::Acquire) {
            let since = *self.suppressed_since.get_or_insert_with(Instant::now);
            since.elapsed() >= SUPPRESS_DEBOUNCE
        } else {
            if self.suppressed_since.take().is_some() {
                self.force_full = true;
            }
            false
        }
    }
}

#[async_trait::async_trait]
impl RdpServerDisplayUpdates for ScreenDisplayUpdates {
    async fn next_update(&mut self) -> ServerResult<Option<DisplayUpdate>> {
        // Always check for a pending rect change first (cancel-safe).
        if self.rect_rx.has_changed().unwrap_or(false) {
            let new_rect = *self.rect_rx.borrow_and_update();
            if let Some(resize) = self.apply_rect_change(new_rect) {
                return Ok(Some(resize));
            }
        }

        // Send the very first frame immediately upon session start so clients never stall.
        if !self.sent_first_frame {
            match self.capturer.capture_update(self.current_rect, true) {
                Ok(Some(bitmap)) => {
                    self.sent_first_frame = true;
                    self.force_full = false;
                    return Ok(Some(DisplayUpdate::Bitmap(bitmap)));
                }
                Ok(None) => {}
                Err(e) => {
                    warn!(error = %e, "Initial GDI capture failed; retrying on next tick");
                }
            }
        }

        loop {
            tokio::select! {
                res = self.rect_rx.changed() => {
                    if res.is_ok() {
                        let new_rect = *self.rect_rx.borrow_and_update();
                        if let Some(resize) = self.apply_rect_change(new_rect) {
                            return Ok(Some(resize));
                        }
                    }
                }
                res = self.fps_rx.changed() => {
                    if res.is_ok() {
                        let new_fps = *self.fps_rx.borrow_and_update();
                        let mut interval = make_interval(new_fps);
                        interval.set_missed_tick_behavior(MissedTickBehavior::Skip);
                        self.tick = interval;
                        info!(fps = new_fps, "Updated capture FPS");
                    }
                }
                _ = self.tick.tick() => {
                    if self.is_output_suppressed() {
                        continue;
                    }

                    if self.redraw_flag.swap(false, Ordering::AcqRel) {
                        self.force_full = true;
                    }

                    match self.capturer.capture_update(self.current_rect, self.force_full) {
                        Ok(Some(bitmap)) => {
                            self.sent_first_frame = true;
                            self.force_full = false;
                            return Ok(Some(DisplayUpdate::Bitmap(bitmap)));
                        }
                        Ok(None) => {
                            // Screen unchanged; skip sending any update.
                        }
                        Err(e) => {
                            warn!(error = %e, "GDI screen capture failed; will retry");
                        }
                    }
                }
            }
        }
    }
}

/// JSON control command accepted line-by-line on stdin.
/// Supports both:
///   `{"cmd":"set_rect","x":0,"y":0,"w":1920,"h":1080}`
///   `{"x":0,"y":0,"w":1920,"h":1080}`
///   `{"cmd":"set_fps","fps":60}`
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
}

fn spawn_stdin_control_loop(
    shared_rect: Arc<RwLock<CaptureRect>>,
    rect_tx: watch::Sender<CaptureRect>,
    fps_tx: watch::Sender<u32>,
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
                    let new_x = parsed.x.unwrap_or(cur.x);
                    let new_y = parsed.y.unwrap_or(cur.y);
                    let new_w = parsed.w.unwrap_or(u32::from(cur.width));
                    let new_h = parsed.h.unwrap_or(u32::from(cur.height));
                    let next = CaptureRect::clamped(
                        new_x,
                        new_y,
                        new_w,
                        new_h,
                        cur.generation.wrapping_add(1),
                    );
                    *shared_rect.write().expect("capture rect lock poisoned") = next;
                    let _ = rect_tx.send(next);
                    info!(
                        x = next.x,
                        y = next.y,
                        w = next.width,
                        h = next.height,
                        "Applied stdin set_rect"
                    );
                }
                "set_fps" => {
                    if let Some(fps) = parsed.fps {
                        let clamped = fps.clamp(1, 120);
                        let _ = fps_tx.send(clamped);
                        info!(fps = clamped, "Applied stdin set_fps");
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
    let init_rect = CaptureRect::clamped(cli.x, cli.y, init_w, init_h, 0);
    let init_fps = cli.fps.clamp(1, 120);

    let shared_rect = Arc::new(RwLock::new(init_rect));
    let (rect_tx, rect_rx) = watch::channel(init_rect);
    let (fps_tx, fps_rx) = watch::channel(init_fps);
    let redraw_flag = Arc::new(AtomicBool::new(false));

    spawn_stdin_control_loop(
        Arc::clone(&shared_rect),
        rect_tx,
        fps_tx,
        Arc::clone(&redraw_flag),
    );

    let addr = SocketAddr::new(cli.bind, cli.port);
    let input_handler = Win32InputHandler::new(Arc::clone(&shared_rect));
    let display_handler = ScreenDisplay {
        rect_rx,
        fps_rx,
        redraw_flag,
        draw_cursor: !cli.no_cursor,
    };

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
        width = init_rect.width,
        height = init_rect.height,
        fps = init_fps,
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
