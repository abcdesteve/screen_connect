use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant};

use ironrdp_core::{Decode as _, Encode, EncodeResult, ReadCursor, WriteCursor, impl_as_any};
use ironrdp_dvc::{DvcClientProcessor, DvcEncode, DvcMessage, DvcProcessor};
use ironrdp_egfx::CHANNEL_NAME;
use ironrdp_egfx::pdu::{
    Avc420BitmapStream, CapabilitiesAdvertisePdu, CapabilitiesV8Flags, CapabilitiesV10Flags,
    CapabilitiesV81Flags, CapabilitiesV104Flags, CapabilitiesV107Flags, CapabilitySet, Codec1Type,
    FrameAcknowledgePdu, GfxPdu, QueueDepth,
};
use ironrdp_graphics::zgfx;
use ironrdp_pdu::{PduResult, decode_cursor, decode_err};

use crate::jni_callback::JniCallback;
use crate::log;
use crate::media_codec::AndroidHwH264Decoder;
use crate::native_window::NativeWindow;

/// Shared surface state coordinating exclusive ownership of `ANativeWindow`
/// between zero-copy EGFX `AMediaCodec` hardware decoding and software FastPath `blit_rgba`.
pub struct SharedSurface {
    inner: StdMutex<SurfaceInner>,
    egfx_active: AtomicBool,
}

struct SurfaceInner {
    window: NativeWindow,
    hw_decoder: Option<AndroidHwH264Decoder>,
    width: u16,
    height: u16,
}

impl SharedSurface {
    pub fn new(window: NativeWindow, width: u16, height: u16) -> Arc<Self> {
        Arc::new(Self {
            inner: StdMutex::new(SurfaceInner {
                window,
                hw_decoder: None,
                width,
                height,
            }),
            egfx_active: AtomicBool::new(false),
        })
    }

    pub fn is_egfx_active(&self) -> bool {
        self.egfx_active.load(Ordering::Acquire)
    }

    pub fn set_buffers_geometry(&self, width: i32, height: i32) -> Result<(), i32> {
        if self.is_egfx_active() {
            return Ok(());
        }
        let Ok(mut guard) = self.inner.lock() else {
            return Ok(());
        };
        guard.width = width.clamp(1, i32::from(u16::MAX)) as u16;
        guard.height = height.clamp(1, i32::from(u16::MAX)) as u16;
        guard.window.set_buffers_geometry(width, height)
    }

    pub fn blit_rgba_if_software(&self, src: &[u8], width: u16, height: u16) -> Result<bool, i32> {
        if self.is_egfx_active() {
            return Ok(false);
        }
        let Ok(mut guard) = self.inner.lock() else {
            return Ok(false);
        };
        if guard.hw_decoder.is_some() {
            return Ok(false);
        }
        guard.window.blit_rgba(src, width, height)?;
        Ok(true)
    }

    /// Reconfigures the hardware `AMediaCodec` attached directly to `ANativeWindow`.
    pub fn configure_egfx_h264(&self, width: u16, height: u16) -> Result<(), String> {
        self.egfx_active.store(true, Ordering::Release);
        let Ok(mut guard) = self.inner.lock() else {
            return Err("SharedSurface mutex poisoned".to_owned());
        };
        // Drop old decoder BEFORE creating a new one on the same ANativeWindow!
        guard.hw_decoder = None;
        guard.width = width;
        guard.height = height;
        let ptr = guard.window.as_ptr();
        let dec = AndroidHwH264Decoder::new(ptr, width, height)?;
        guard.hw_decoder = Some(dec);
        Ok(())
    }

    /// Decodes one H.264 Annex-B AVC420 frame directly onto the Android Surface.
    pub fn decode_egfx_h264(&self, h264_data: &[u8]) -> Result<(u16, u16, u32), String> {
        let Ok(mut guard) = self.inner.lock() else {
            return Err("SharedSurface mutex poisoned".to_owned());
        };
        let w = guard.width;
        let h = guard.height;
        if guard.hw_decoder.is_none() {
            let ptr = guard.window.as_ptr();
            guard.hw_decoder = Some(AndroidHwH264Decoder::new(ptr, w, h)?);
        }
        let dec = guard.hw_decoder.as_mut().unwrap();
        let rendered = dec.decode_to_surface(h264_data)?;
        let (dw, dh) = dec.dimensions();
        Ok((dw, dh, rendered))
    }

    pub fn shutdown_hw_decoder(&self) {
        if let Ok(mut guard) = self.inner.lock() {
            guard.hw_decoder = None;
        }
    }
}

/// Thin wrapper implementing `DvcEncode` for outgoing client `GfxPdu` messages
/// (CapabilitiesAdvertise and FrameAcknowledge).
struct ClientGfxPdu(GfxPdu);

impl Encode for ClientGfxPdu {
    fn encode(&self, dst: &mut WriteCursor<'_>) -> EncodeResult<()> {
        self.0.encode(dst)
    }

    fn name(&self) -> &'static str {
        self.0.name()
    }

    fn size(&self) -> usize {
        self.0.size()
    }
}

impl DvcEncode for ClientGfxPdu {}

/// Zero-copy MS-RDPEGFX DVC client for Android.
///
/// Negotiates AVC420 H.264 over `Microsoft::Windows::RDS::Graphics`, decompresses
/// ZGFX envelopes, and feeds H.264 frames directly into `AMediaCodec` -> Flutter Surface.
pub struct AndroidEgfxClient {
    surface: Arc<SharedSurface>,
    callback: Arc<JniCallback>,
    decompressor: zgfx::Decompressor,
    decompressed_buf: Vec<u8>,
    total_frames_decoded: u32,
    frames_in_window: u32,
    window_start: Instant,
    last_fps: i32,
    sent_first_stats: bool,
    cur_width: u16,
    cur_height: u16,
}

impl AndroidEgfxClient {
    pub fn new(
        surface: Arc<SharedSurface>,
        callback: Arc<JniCallback>,
        width: u16,
        height: u16,
    ) -> Self {
        Self {
            surface,
            callback,
            decompressor: zgfx::Decompressor::new(),
            decompressed_buf: Vec::with_capacity(64 * 1024),
            total_frames_decoded: 0,
            frames_in_window: 0,
            window_start: Instant::now(),
            last_fps: 0,
            sent_first_stats: false,
            cur_width: width,
            cur_height: height,
        }
    }

    fn advertised_caps() -> Vec<CapabilitySet> {
        vec![
            CapabilitySet::V10_7 {
                flags: CapabilitiesV107Flags::SMALL_CACHE,
            },
            CapabilitySet::V10_4 {
                flags: CapabilitiesV104Flags::SMALL_CACHE,
            },
            CapabilitySet::V10 {
                flags: CapabilitiesV10Flags::SMALL_CACHE,
            },
            CapabilitySet::V8_1 {
                flags: CapabilitiesV81Flags::AVC420_ENABLED | CapabilitiesV81Flags::SMALL_CACHE,
            },
            CapabilitySet::V8 {
                flags: CapabilitiesV8Flags::SMALL_CACHE,
            },
        ]
    }

    fn handle_pdu(&mut self, pdu: GfxPdu) -> Vec<DvcMessage> {
        match pdu {
            GfxPdu::CapabilitiesConfirm(confirm) => {
                log::info(format!("EGFX capabilities confirmed: {:?}", confirm.0));
                Vec::new()
            }
            GfxPdu::ResetGraphics(reset) => {
                let w = reset.width.clamp(64, u32::from(u16::MAX)) as u16;
                let h = reset.height.clamp(64, u32::from(u16::MAX)) as u16;
                self.cur_width = w;
                self.cur_height = h;
                self.total_frames_decoded = 0;
                log::info(format!("EGFX ResetGraphics -> {w}x{h}"));
                if let Err(e) = self.surface.configure_egfx_h264(w, h) {
                    log::error(format!("EGFX configure_egfx_h264({w}x{h}) failed: {e}"));
                } else {
                    self.callback.on_connected(i32::from(w), i32::from(h));
                }
                Vec::new()
            }
            GfxPdu::CreateSurface(cs) => {
                if cs.width > 0 && cs.height > 0 && !self.surface.is_egfx_active() {
                    self.cur_width = cs.width;
                    self.cur_height = cs.height;
                    let _ = self.surface.configure_egfx_h264(cs.width, cs.height);
                }
                Vec::new()
            }
            GfxPdu::WireToSurface1(wire) => {
                if wire.codec_id == Codec1Type::Avc420 {
                    let mut cursor = ReadCursor::new(&wire.bitmap_data);
                    match Avc420BitmapStream::decode(&mut cursor) {
                        Ok(stream) => {
                            match self.surface.decode_egfx_h264(stream.data) {
                                Ok((w, h, rendered)) => {
                                    let inc = rendered.max(1);
                                    self.frames_in_window = self.frames_in_window.saturating_add(inc);
                                    let elapsed = self.window_start.elapsed();
                                    if !self.sent_first_stats
                                        || elapsed >= Duration::from_millis(500)
                                    {
                                        if elapsed >= Duration::from_millis(500) {
                                            let secs = elapsed.as_secs_f64().max(0.001);
                                            self.last_fps = ((f64::from(self.frames_in_window)
                                                / secs)
                                                .round()
                                                as i32)
                                                .max(1);
                                            self.frames_in_window = 0;
                                            self.window_start = Instant::now();
                                        }
                                        self.sent_first_stats = true;
                                        self.callback.on_frame_rendered(
                                            i32::from(w),
                                            i32::from(h),
                                            self.last_fps,
                                        );
                                    }
                                }
                                Err(e) => {
                                    log::warn(format!("EGFX H.264 decode error: {e}"));
                                }
                            }
                        }
                        Err(e) => {
                            log::warn(format!("Avc420BitmapStream decode error: {e}"));
                        }
                    }
                }
                Vec::new()
            }
            GfxPdu::EndFrame(end) => {
                self.total_frames_decoded = self.total_frames_decoded.wrapping_add(1);
                let ack = GfxPdu::FrameAcknowledge(FrameAcknowledgePdu {
                    queue_depth: QueueDepth::Unavailable,
                    frame_id: end.frame_id,
                    total_frames_decoded: self.total_frames_decoded,
                });
                vec![Box::new(ClientGfxPdu(ack))]
            }
            _ => Vec::new(),
        }
    }
}

impl_as_any!(AndroidEgfxClient);

impl DvcProcessor for AndroidEgfxClient {
    fn channel_name(&self) -> &str {
        CHANNEL_NAME
    }

    fn start(&mut self, _channel_id: u32) -> PduResult<Vec<DvcMessage>> {
        log::info("EGFX DVC channel opened; advertising AVC420 H.264 capabilities");
        let caps = Self::advertised_caps();
        let adv = GfxPdu::CapabilitiesAdvertise(CapabilitiesAdvertisePdu::from_typed(&caps));
        Ok(vec![Box::new(ClientGfxPdu(adv))])
    }

    fn process(&mut self, _channel_id: u32, payload: &[u8]) -> PduResult<Vec<DvcMessage>> {
        self.decompressed_buf.clear();
        self.decompressor
            .decompress(payload, &mut self.decompressed_buf)
            .map_err(|e| decode_err!(e))?;

        let mut pdus = Vec::new();
        {
            let mut cursor = ReadCursor::new(self.decompressed_buf.as_slice());
            while !cursor.is_empty() {
                let pdu: GfxPdu = decode_cursor(&mut cursor).map_err(|e| decode_err!(e))?;
                pdus.push(pdu);
            }
        }

        let mut out = Vec::new();
        for pdu in pdus {
            out.extend(self.handle_pdu(pdu));
        }
        Ok(out)
    }

    fn close(&mut self, _channel_id: u32) {
        log::info("EGFX DVC channel closed");
        self.surface.shutdown_hw_decoder();
    }
}

impl DvcClientProcessor for AndroidEgfxClient {}
