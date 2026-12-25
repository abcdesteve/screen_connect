use std::sync::Arc;
use std::time::{Duration, Instant};

use ironrdp_connector::connection_activation::ConnectionActivationState;
use ironrdp_connector::sspi::generator::NetworkRequest;
use ironrdp_connector::{
    AudioPlaybackMode, BitmapConfig, ClientConnector, Config, ConnectorError,
    ConnectorErrorExt as _, ConnectorResult, Credentials, DesktopSize, ServerName,
};
use ironrdp_core::WriteBuf;
use ironrdp_displaycontrol::client::DisplayControlClient;
use ironrdp_displaycontrol::pdu::MonitorLayoutEntry;
use ironrdp_dvc::DrdynvcClient;
use ironrdp_graphics::image_processing::PixelFormat;
use ironrdp_pdu::gcc;
use ironrdp_pdu::input::fast_path::{FastPathInputEvent, KeyboardFlags};
use ironrdp_pdu::input::MousePdu;
use ironrdp_pdu::input::mouse::PointerFlags;
use ironrdp_pdu::rdp::capability_sets::{
    MajorPlatformType, RailSupportLevel, client_codecs_capabilities,
};
use ironrdp_pdu::rdp::client_info::{PerformanceFlags, TimezoneInfo};
use ironrdp_session::image::DecodedImage;
use ironrdp_session::{ActiveStageBuilder, ActiveStageOutput};
use ironrdp_tokio::{FramedWrite as _, NetworkClient, TokioFramed};
use tokio::net::TcpStream;
use tokio::sync::{mpsc, oneshot};

use crate::egfx_client::{AndroidEgfxClient, SharedSurface};
use crate::jni_callback::JniCallback;
use crate::log;
use crate::native_window::NativeWindow;
use crate::tls;

pub struct SessionParams {
    pub host: String,
    pub port: u16,
    pub username: String,
    pub password: String,
    pub width: u16,
    pub height: u16,
}

#[derive(Debug)]
pub enum SessionCommand {
    Resize { width: u16, height: u16 },
    Mouse { x: i32, y: i32, flags: i32 },
    Key { scancode: i32, down: bool },
}

/// Minimal `NetworkClient` for CredSSP. NTLM does not require external KDC
/// network requests; if a Kerberos request is ever issued on Android we fail cleanly.
struct NoopNetworkClient;

impl NetworkClient for NoopNetworkClient {
    async fn send(&mut self, network_request: &NetworkRequest) -> ConnectorResult<Vec<u8>> {
        Err(ConnectorError::reason(
            "NetworkClient",
            format!(
                "unsupported external SSPI network request to {}",
                network_request.url
            ),
        ))
    }
}

fn build_connector_config(params: &SessionParams) -> Config {
    // Enable all compiled-in fast fallback codecs (QOI + RemoteFX, Zstd QOIZ excluded);
    // primary video path is MS-RDPEGFX AVC420 hardware H.264.
    let codecs = client_codecs_capabilities(&[]).unwrap_or_default();

    #[allow(deprecated)]
    Config {
        desktop_size: DesktopSize {
            width: params.width,
            height: params.height,
        },
        monitor_layout: None,
        desktop_scale_factor: 100,
        desktop_physical_size: None,
        desktop_orientation: None,
        device_scale_factor: None,
        monitor_extended_layout: None,
        relative_mouse_input: false,
        enable_tls: true,
        enable_credssp: true,
        enable_standard_rdp_security: false,
        credentials: Credentials::UsernamePassword {
            username: params.username.clone(),
            password: params.password.clone(),
        },
        domain: None,
        client_build: 0,
        client_name: "ScreenConnect".to_owned(),
        keyboard_type: gcc::KeyboardType::IBM_ENHANCED,
        keyboard_subtype: 0,
        keyboard_functional_keys_count: 12,
        keyboard_layout: 0x0409,
        connection_type: gcc::ConnectionType::Lan,
        ime_file_name: String::new(),
        bitmap: Some(BitmapConfig {
            lossy_compression: true,
            color_depth: 32,
            codecs,
            drawing_orders: false,
        }),
        dig_product_id: String::new(),
        client_dir: "C:\\Windows\\System32\\mstscax.dll".to_owned(),
        alternate_shell: String::new(),
        work_dir: String::new(),
        remote_application_mode: false,
        rail_support_level: RailSupportLevel::empty(),
        platform: MajorPlatformType::ANDROID,
        hardware_id: None,
        request_data: None,
        autologon: !params.username.is_empty() || !params.password.is_empty(),
        enable_audio_playback: false,
        enable_audio_capture: false,
        redirect_multiple_audio_devices: false,
        audio_playback_mode: Some(AudioPlaybackMode::Disabled),
        performance_flags: PerformanceFlags::default(),
        license_cache: None,
        timezone_info: TimezoneInfo::default(),
        dynamic_time_zone: None,
        compression_type: None,
        enable_server_pointer: true,
        pointer_software_rendering: true,
        multitransport_flags: None,
        support_dyn_vc_gfx_protocol: true,
        rdp_version: gcc::RdpVersion::V5_PLUS,
    }
}

fn build_mouse_event(x: i32, y: i32, flags: i32) -> FastPathInputEvent {
    let raw = flags as u16;
    let is_wheel =
        (raw & (PointerFlags::VERTICAL_WHEEL.bits() | PointerFlags::HORIZONTAL_WHEEL.bits())) != 0;

    let wheel_units: i16 = if is_wheel {
        let low = (raw & 0x00FF) as u8;
        if (raw & PointerFlags::WHEEL_NEGATIVE.bits()) != 0 {
            i16::from(low) - 0x100
        } else {
            i16::from(low)
        }
    } else {
        0
    };

    let ptr_flags = if raw == 0 {
        PointerFlags::MOVE
    } else {
        // Clear the 9-bit wheel rotation field (0x01FF) because MousePdu::encode
        // re-encodes `number_of_wheel_rotation_units` into those bits.
        PointerFlags::from_bits_retain(raw & !0x01FF)
    };

    FastPathInputEvent::MouseEvent(MousePdu {
        flags: ptr_flags,
        number_of_wheel_rotation_units: wheel_units,
        x_position: x.clamp(0, i32::from(u16::MAX)) as u16,
        y_position: y.clamp(0, i32::from(u16::MAX)) as u16,
    })
}

fn build_key_event(scancode: i32, down: bool) -> FastPathInputEvent {
    let mut flags = KeyboardFlags::empty();
    if !down {
        flags.insert(KeyboardFlags::RELEASE);
    }
    if (scancode & 0xFF00) == 0xE000 || scancode > 0xFF {
        flags.insert(KeyboardFlags::EXTENDED);
    }
    let code = (scancode & 0xFF) as u8;
    FastPathInputEvent::KeyboardEvent(flags, code)
}

/// Entrypoint run inside the dedicated Tokio runtime for one RDP session.
pub async fn run_session(
    params: SessionParams,
    window: NativeWindow,
    callback: JniCallback,
    mut cmd_rx: mpsc::UnboundedReceiver<SessionCommand>,
    mut shutdown_rx: oneshot::Receiver<()>,
) {
    let callback = Arc::new(callback);
    let surface = SharedSurface::new(window, params.width, params.height);
    let result =
        run_session_inner(&params, &surface, &callback, &mut cmd_rx, &mut shutdown_rx).await;
    surface.shutdown_hw_decoder();

    match result {
        Ok(reason) => {
            log::info(format!("RDP session ended cleanly: {reason}"));
            callback.on_disconnected(&reason);
        }
        Err(err) => {
            log::error(format!("RDP session error: {err}"));
            callback.on_error(&err);
            callback.on_disconnected(&err);
        }
    }
}

async fn run_session_inner(
    params: &SessionParams,
    surface: &Arc<SharedSurface>,
    callback: &Arc<JniCallback>,
    cmd_rx: &mut mpsc::UnboundedReceiver<SessionCommand>,
    shutdown_rx: &mut oneshot::Receiver<()>,
) -> Result<String, String> {
    log::info(format!(
        "Connecting to RDP {}:{} ({}x{}, user={})",
        params.host, params.port, params.width, params.height, params.username
    ));

    // 1. TCP connect (cancellable by nativeStop)
    let tcp_stream = tokio::select! {
        biased;
        _ = &mut *shutdown_rx => return Ok("stopped".to_owned()),
        res = tokio::time::timeout(
            Duration::from_secs(10),
            TcpStream::connect((params.host.as_str(), params.port)),
        ) => {
            match res {
                Ok(Ok(stream)) => stream,
                Ok(Err(e)) => return Err(format!("TCP connect failed: {e}")),
                Err(_) => return Err(format!("TCP connect timed out ({}:{})", params.host, params.port)),
            }
        }
    };

    let _ = tcp_stream.set_nodelay(true);
    let local_addr = tcp_stream
        .local_addr()
        .map_err(|e| format!("local_addr failed: {e}"))?;

    // 2. X.224 Connection Initiation (`connect_begin`)
    let config = build_connector_config(params);
    let egfx_client = AndroidEgfxClient::new(
        Arc::clone(surface),
        Arc::clone(callback),
        params.width,
        params.height,
    );
    let drdynvc = DrdynvcClient::new()
        .with_dynamic_channel(DisplayControlClient::new(|_caps| Ok(Vec::new())))
        .with_dynamic_channel(egfx_client);
    let mut connector = ClientConnector::new(config, local_addr).with_static_channel(drdynvc);
    let mut framed = TokioFramed::new(tcp_stream);

    let should_upgrade = tokio::select! {
        biased;
        _ = &mut *shutdown_rx => return Ok("stopped".to_owned()),
        res = ironrdp_tokio::connect_begin(&mut framed, &mut connector) => {
            res.map_err(|e| format!("RDP connect_begin failed: {e}"))?
        }
    };

    // 3. TLS Upgrade (accepting self-signed PC server certificate)
    let (tcp_stream, leftover) = framed.into_inner();
    let (tls_stream, server_public_key) = tokio::select! {
        biased;
        _ = &mut *shutdown_rx => return Ok("stopped".to_owned()),
        res = tokio::time::timeout(
            Duration::from_secs(10),
            tls::upgrade_accept_self_signed(tcp_stream, &params.host),
        ) => {
            match res {
                Ok(Ok(upgraded)) => upgraded,
                Ok(Err(e)) => return Err(format!("TLS handshake failed: {e}")),
                Err(_) => return Err("TLS handshake timed out".to_owned()),
            }
        }
    };

    let mut framed = TokioFramed::new_with_leftover(tls_stream, leftover);
    let upgraded = ironrdp_tokio::mark_as_upgraded(should_upgrade, &mut connector);

    // 4. Complete MCS / CredSSP / Capability Exchange / Finalization (`connect_finalize`)
    let mut network_client = NoopNetworkClient;
    let outcome = tokio::select! {
        biased;
        _ = &mut *shutdown_rx => return Ok("stopped".to_owned()),
        res = ironrdp_tokio::connect_finalize(
            upgraded,
            connector,
            &mut framed,
            &mut network_client,
            ServerName::new(&params.host),
            server_public_key,
            None,
        ) => {
            res.map_err(|e| format!("RDP connect_finalize failed: {e}"))?
        }
    };

    let conn_result = outcome
        .into_connected()
        .map_err(|e| format!("RDP connection outcome error: {e}"))?;

    let mut cur_width = conn_result.desktop_size.width;
    let mut cur_height = conn_result.desktop_size.height;
    let activation_factory = conn_result.activation_factory;

    let mut image = DecodedImage::new(PixelFormat::RgbA32, cur_width, cur_height);
    let mut active_stage = ActiveStageBuilder {
        static_channels: conn_result.static_channels,
        user_channel_id: conn_result.user_channel_id,
        io_channel_id: conn_result.io_channel_id,
        message_channel_id: conn_result.message_channel_id,
        share_id: conn_result.share_id,
        compression_type: conn_result.compression_type,
        enable_server_pointer: conn_result.enable_server_pointer,
        pointer_software_rendering: conn_result.pointer_software_rendering,
    }
    .build();
    active_stage.set_window_support_level(conn_result.window_support_level);

    if let Err(rc) = surface.set_buffers_geometry(i32::from(cur_width), i32::from(cur_height)) {
        log::warn(format!("Initial set_buffers_geometry failed: {rc}"));
    }

    log::info(format!(
        "RDP session active: {}x{} (protocol={:?})",
        cur_width, cur_height, conn_result.selected_protocol
    ));
    callback.on_connected(i32::from(cur_width), i32::from(cur_height));

    // FPS tracking state
    let mut frames_in_window: u32 = 0;
    let mut window_start = Instant::now();
    let mut last_fps: i32 = 0;
    let mut sent_first_stats = false;
    let mut last_reported_dims = (cur_width, cur_height);

    // 5. Main ActiveStage loop
    loop {
        tokio::select! {
            biased;

            _ = &mut *shutdown_rx => {
                if let Ok(outputs) = active_stage.graceful_shutdown() {
                    for out in outputs {
                        if let ActiveStageOutput::ResponseFrame(frame) = out && !frame.is_empty() {
                            let _ = framed.write_all(&frame).await;
                        }
                    }
                }
                return Ok("stopped".to_owned());
            }

            Some(cmd) = cmd_rx.recv() => {
                match cmd {
                    SessionCommand::Mouse { x, y, flags } => {
                        let ev = build_mouse_event(x, y, flags);
                        match active_stage.process_fastpath_input(&mut image, &[ev]) {
                            Ok(outputs) => {
                                let mut needs_blit = false;
                                for out in outputs {
                                    match out {
                                        ActiveStageOutput::ResponseFrame(frame) if !frame.is_empty() => {
                                            framed
                                                .write_all(&frame)
                                                .await
                                                .map_err(|e| format!("write mouse input failed: {e}"))?;
                                        }
                                        ActiveStageOutput::GraphicsUpdate(_) => {
                                            needs_blit = true;
                                        }
                                        _ => {}
                                    }
                                }
                                if needs_blit {
                                    let _ = surface.blit_rgba_if_software(image.data(), image.width(), image.height());
                                }
                            }
                            Err(e) => {
                                log::warn(format!("process_fastpath_input (mouse) failed: {e}"));
                            }
                        }
                    }
                    SessionCommand::Key { scancode, down } => {
                        let ev = build_key_event(scancode, down);
                        match active_stage.process_fastpath_input(&mut image, &[ev]) {
                            Ok(outputs) => {
                                for out in outputs {
                                    if let ActiveStageOutput::ResponseFrame(frame) = out && !frame.is_empty() {
                                        framed
                                            .write_all(&frame)
                                            .await
                                            .map_err(|e| format!("write key input failed: {e}"))?;
                                    }
                                }
                            }
                            Err(e) => {
                                log::warn(format!("process_fastpath_input (key) failed: {e}"));
                            }
                        }
                    }
                    SessionCommand::Resize { width, height } => {
                        let (adj_w, adj_h) = MonitorLayoutEntry::adjust_display_size(
                            u32::from(width),
                            u32::from(height),
                        );
                        if let Some(res) = active_stage.encode_resize(adj_w, adj_h, None, None) {
                            match res {
                                Ok(frame) if !frame.is_empty() => {
                                    framed
                                        .write_all(&frame)
                                        .await
                                        .map_err(|e| format!("write displaycontrol resize failed: {e}"))?;
                                    log::info(format!("Sent DisplayControl resize request: {adj_w}x{adj_h}"));
                                }
                                Ok(_) => {}
                                Err(e) => {
                                    log::warn(format!("encode_resize failed: {e}"));
                                }
                            }
                        }
                    }
                }
            }

            pdu_res = framed.read_pdu() => {
                let (action, payload) = pdu_res.map_err(|e| format!("RDP read_pdu failed: {e}"))?;
                let outputs = active_stage
                    .process(&mut image, action, &payload, framed.last_read_at())
                    .map_err(|e| format!("RDP ActiveStage::process failed: {e}"))?;

                let mut needs_blit = false;

                for out in outputs {
                    match out {
                        ActiveStageOutput::ResponseFrame(frame) => {
                            if !frame.is_empty() {
                                framed
                                    .write_all(&frame)
                                    .await
                                    .map_err(|e| format!("RDP write response frame failed: {e}"))?;
                            }
                        }
                        ActiveStageOutput::GraphicsUpdate(_rect) => {
                            needs_blit = true;
                        }
                        ActiveStageOutput::DeactivateAll => {
                            log::info("Received RDP DeactivateAll; starting Deactivation-Reactivation sequence");
                            let mut seq = activation_factory.create();
                            let mut write_buf = WriteBuf::new();

                            loop {
                                tokio::select! {
                                    biased;
                                    _ = &mut *shutdown_rx => return Ok("stopped".to_owned()),
                                    step_res = ironrdp_tokio::single_sequence_step(&mut framed, &mut seq, &mut write_buf) => {
                                        step_res.map_err(|e| format!("RDP reactivation step failed: {e}"))?;
                                    }
                                }

                                match seq.connection_activation_state() {
                                    ConnectionActivationState::Finalized {
                                        desktop_size,
                                        share_id,
                                        static_channel_chunk_size,
                                        enable_server_pointer,
                                        pointer_software_rendering,
                                        window_support_level,
                                        ..
                                    } => {
                                        let ok = active_stage.reactivate(
                                            activation_factory.io_channel_id(),
                                            activation_factory.user_channel_id(),
                                            share_id,
                                            enable_server_pointer,
                                            pointer_software_rendering,
                                            static_channel_chunk_size,
                                        );
                                        if !ok {
                                            return Err("ActiveStage::reactivate rejected negotiated chunk size".to_owned());
                                        }
                                        active_stage.set_window_support_level(window_support_level);

                                        cur_width = desktop_size.width;
                                        cur_height = desktop_size.height;
                                        image = DecodedImage::new(
                                            PixelFormat::RgbA32,
                                            cur_width,
                                            cur_height,
                                        );
                                        if let Err(rc) = surface.set_buffers_geometry(
                                            i32::from(cur_width),
                                            i32::from(cur_height),
                                        ) {
                                            log::warn(format!("Post-reactivation set_buffers_geometry failed: {rc}"));
                                        }
                                        last_reported_dims = (cur_width, cur_height);
                                        log::info(format!(
                                            "RDP reactivation complete: new desktop {}x{}",
                                            cur_width, cur_height
                                        ));
                                        callback.on_connected(
                                            i32::from(cur_width),
                                            i32::from(cur_height),
                                        );
                                        needs_blit = false;
                                        break;
                                    }
                                    ConnectionActivationState::Redirected { redirection } => {
                                        return Err(format!(
                                            "Server requested unsupported redirection during reactivation (session_id={})",
                                            redirection.session_id
                                        ));
                                    }
                                    _ => {}
                                }
                            }
                        }
                        ActiveStageOutput::Terminate(reason) => {
                            return Ok(format!("server terminated session: {reason:?}"));
                        }
                        ActiveStageOutput::PointerDefault
                        | ActiveStageOutput::PointerHidden
                        | ActiveStageOutput::PointerPosition { .. }
                        | ActiveStageOutput::PointerBitmap(_)
                        | ActiveStageOutput::MonitorLayout(_)
                        | ActiveStageOutput::WindowingOrders(_)
                        | ActiveStageOutput::WindowSurfaceUpdates(_)
                        | ActiveStageOutput::SaveSessionInfo { .. }
                        | ActiveStageOutput::SessionId(_) => {}
                        _ => {}
                    }
                }

                if let Some((reset_w, reset_h)) = active_stage.take_graphics_output_reset() {
                    cur_width = reset_w;
                    cur_height = reset_h;
                    let _ = surface.set_buffers_geometry(i32::from(cur_width), i32::from(cur_height));
                    last_reported_dims = (cur_width, cur_height);
                    callback.on_connected(i32::from(cur_width), i32::from(cur_height));
                }

                if needs_blit && !surface.is_egfx_active() {
                    let img_w = image.width();
                    let img_h = image.height();
                    match surface.blit_rgba_if_software(image.data(), img_w, img_h) {
                        Err(rc) => {
                            log::warn(format!("ANativeWindow blit failed: {rc}"));
                        }
                        Ok(true) => {
                            frames_in_window = frames_in_window.saturating_add(1);
                            let elapsed = window_start.elapsed();
                            let dims_changed = (img_w, img_h) != last_reported_dims;
                            if !sent_first_stats || dims_changed || elapsed >= Duration::from_millis(500) {
                                if elapsed >= Duration::from_millis(500) {
                                    let secs = elapsed.as_secs_f64().max(0.001);
                                    last_fps = ((f64::from(frames_in_window) / secs).round() as i32).max(1);
                                    frames_in_window = 0;
                                    window_start = Instant::now();
                                }
                                sent_first_stats = true;
                                last_reported_dims = (img_w, img_h);
                                callback.on_frame_rendered(i32::from(img_w), i32::from(img_h), last_fps);
                            }
                        }
                        Ok(false) => {}
                    }
                }
            }
        }
    }
}
