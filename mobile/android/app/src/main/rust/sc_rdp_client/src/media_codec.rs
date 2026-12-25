use std::ffi::{CStr, CString, c_char, c_void};
use std::ptr::{self, NonNull};

use crate::log;
use crate::native_window::ANativeWindow;

#[repr(C)]
struct AMediaCodec {
    _private: [u8; 0],
}

#[repr(C)]
struct AMediaFormat {
    _private: [u8; 0],
}

#[repr(C)]
struct AMediaCrypto {
    _private: [u8; 0],
}

#[repr(C)]
#[derive(Default)]
struct AMediaCodecBufferInfo {
    offset: i32,
    size: i32,
    presentation_time_us: i64,
    flags: u32,
}

const AMEDIACODEC_INFO_OUTPUT_BUFFERS_CHANGED: isize = -3;
const AMEDIACODEC_INFO_OUTPUT_FORMAT_CHANGED: isize = -2;
const AMEDIACODEC_INFO_TRY_AGAIN_LATER: isize = -1;

#[cfg(target_os = "android")]
#[link(name = "mediandk")]
unsafe extern "C" {
    fn AMediaCodec_createDecoderByType(mime_type: *const c_char) -> *mut AMediaCodec;
    fn AMediaCodec_delete(codec: *mut AMediaCodec) -> i32;
    fn AMediaCodec_configure(
        codec: *mut AMediaCodec,
        format: *const AMediaFormat,
        surface: *mut ANativeWindow,
        crypto: *mut AMediaCrypto,
        flags: u32,
    ) -> i32;
    fn AMediaCodec_start(codec: *mut AMediaCodec) -> i32;
    fn AMediaCodec_stop(codec: *mut AMediaCodec) -> i32;
    fn AMediaCodec_dequeueInputBuffer(codec: *mut AMediaCodec, timeout_us: i64) -> isize;
    fn AMediaCodec_getInputBuffer(
        codec: *mut AMediaCodec,
        idx: usize,
        out_size: *mut usize,
    ) -> *mut u8;
    fn AMediaCodec_queueInputBuffer(
        codec: *mut AMediaCodec,
        idx: usize,
        offset: isize,
        size: usize,
        time: u64,
        flags: u32,
    ) -> i32;
    fn AMediaCodec_dequeueOutputBuffer(
        codec: *mut AMediaCodec,
        info: *mut AMediaCodecBufferInfo,
        timeout_us: i64,
    ) -> isize;
    fn AMediaCodec_releaseOutputBuffer(
        codec: *mut AMediaCodec,
        idx: usize,
        render: bool,
    ) -> i32;

    fn AMediaFormat_new() -> *mut AMediaFormat;
    fn AMediaFormat_delete(format: *mut AMediaFormat) -> i32;
    fn AMediaFormat_setString(
        format: *mut AMediaFormat,
        name: *const c_char,
        value: *const c_char,
    );
    fn AMediaFormat_setInt32(format: *mut AMediaFormat, name: *const c_char, value: i32);
}

/// Zero-copy Android hardware H.264 decoder (`libmediandk.so` `AMediaCodec`)
/// decoding MS-RDPEGFX AVC420 Annex-B frames directly onto an `ANativeWindow`
/// (Flutter `SurfaceTexture`).
pub struct AndroidHwH264Decoder {
    #[cfg(target_os = "android")]
    codec: NonNull<AMediaCodec>,
    width: u16,
    height: u16,
    pts_us: u64,
    annex_b_scratch: Vec<u8>,
}

// Safety: Exclusively held inside a Mutex and only accessed by the single RDP session thread.
unsafe impl Send for AndroidHwH264Decoder {}

impl AndroidHwH264Decoder {
    pub fn new(surface: *mut ANativeWindow, width: u16, height: u16) -> Result<Self, String> {
        #[cfg(target_os = "android")]
        {
            if surface.is_null() {
                return Err("ANativeWindow pointer is null".to_owned());
            }
            let w = i32::from(width.max(64));
            let h = i32::from(height.max(64));
            let mime = CString::new("video/avc").unwrap();
            let raw_codec = unsafe { AMediaCodec_createDecoderByType(mime.as_ptr()) };
            let Some(codec) = NonNull::new(raw_codec) else {
                return Err("AMediaCodec_createDecoderByType(video/avc) returned null".to_owned());
            };

            let fmt = unsafe { AMediaFormat_new() };
            if fmt.is_null() {
                unsafe { AMediaCodec_delete(codec.as_ptr()) };
                return Err("AMediaFormat_new returned null".to_owned());
            }

            let set_str = |k: &str, v: &str| {
                let ck = CString::new(k).unwrap();
                let cv = CString::new(v).unwrap();
                unsafe { AMediaFormat_setString(fmt, ck.as_ptr(), cv.as_ptr()) };
            };
            let set_i32 = |k: &str, v: i32| {
                let ck = CString::new(k).unwrap();
                unsafe { AMediaFormat_setInt32(fmt, ck.as_ptr(), v) };
            };

            set_str("mime", "video/avc");
            set_i32("width", w);
            set_i32("height", h);
            // Request hardware low-latency decode (Android 11+ MediaFormat.KEY_LOW_LATENCY)
            set_i32("low-latency", 1);
            set_i32("priority", 0);
            set_i32("operating-rate", 120);

            let cfg_rc = unsafe {
                AMediaCodec_configure(codec.as_ptr(), fmt, surface, ptr::null_mut(), 0)
            };
            unsafe { AMediaFormat_delete(fmt) };
            if cfg_rc != 0 {
                unsafe { AMediaCodec_delete(codec.as_ptr()) };
                return Err(format!("AMediaCodec_configure({w}x{h}) failed: {cfg_rc}"));
            }

            let start_rc = unsafe { AMediaCodec_start(codec.as_ptr()) };
            if start_rc != 0 {
                unsafe { AMediaCodec_delete(codec.as_ptr()) };
                return Err(format!("AMediaCodec_start failed: {start_rc}"));
            }

            log::info(format!(
                "Android AMediaCodec H.264 hardware decoder started ({w}x{h}, zero-copy Surface)"
            ));
            Ok(Self {
                codec,
                width,
                height,
                pts_us: 0,
                annex_b_scratch: Vec::new(),
            })
        }
        #[cfg(not(target_os = "android"))]
        {
            let _ = (surface, width, height);
            Err("AndroidHwH264Decoder only available on Android".to_owned())
        }
    }

    pub fn dimensions(&self) -> (u16, u16) {
        (self.width, self.height)
    }

    /// Feeds one H.264 access unit (Annex-B or AVCC) into `AMediaCodec` and renders all
    /// ready decoded frames directly to the bound `ANativeWindow`.
    /// Returns the number of rendered frames (typically 1).
    pub fn decode_to_surface(&mut self, data: &[u8]) -> Result<u32, String> {
        if data.is_empty() {
            return Ok(0);
        }

        // Convert AVCC (4-byte length prefix) to Annex-B if needed.
        let use_scratch = if ironrdp_egfx::pdu::is_avc_format(data) {
            ironrdp_egfx::pdu::avc_to_annex_b_into(data, &mut self.annex_b_scratch);
            true
        } else {
            false
        };

        #[cfg(target_os = "android")]
        {
            // 1. Drain any already-decoded output buffers before queueing input so we never deadlock.
            let mut rendered = self.drain_outputs(0);

            // 2. Dequeue an input buffer (up to 15ms wait, draining outputs if busy).
            let mut in_idx = unsafe { AMediaCodec_dequeueInputBuffer(self.codec.as_ptr(), 15_000) };
            if in_idx < 0 {
                rendered += self.drain_outputs(5_000);
                in_idx = unsafe { AMediaCodec_dequeueInputBuffer(self.codec.as_ptr(), 15_000) };
            }
            if in_idx < 0 {
                return Err(format!("AMediaCodec_dequeueInputBuffer timed out ({in_idx})"));
            }

            let payload: &[u8] = if use_scratch {
                &self.annex_b_scratch
            } else {
                data
            };

            let mut buf_size: usize = 0;
            let buf_ptr = unsafe {
                AMediaCodec_getInputBuffer(self.codec.as_ptr(), in_idx as usize, &mut buf_size)
            };
            if buf_ptr.is_null() || buf_size < payload.len() {
                return Err(format!(
                    "AMediaCodec input buffer too small ({buf_size} < {})",
                    payload.len()
                ));
            }

            unsafe {
                ptr::copy_nonoverlapping(payload.as_ptr(), buf_ptr, payload.len());
            }

            self.pts_us = self.pts_us.wrapping_add(16_667);
            let q_rc = unsafe {
                AMediaCodec_queueInputBuffer(
                    self.codec.as_ptr(),
                    in_idx as usize,
                    0,
                    payload.len(),
                    self.pts_us,
                    0,
                )
            };
            if q_rc != 0 {
                return Err(format!("AMediaCodec_queueInputBuffer failed: {q_rc}"));
            }

            // 3. Immediately drain newly decoded frames (wait up to 2ms for first-frame low latency).
            rendered += self.drain_outputs(2_000);
            Ok(rendered)
        }
        #[cfg(not(target_os = "android"))]
        {
            let _ = payload;
            Ok(0)
        }
    }

    #[cfg(target_os = "android")]
    fn drain_outputs(&mut self, first_timeout_us: i64) -> u32 {
        let mut rendered = 0u32;
        let mut timeout = first_timeout_us;
        for _ in 0..8 {
            let mut info = AMediaCodecBufferInfo::default();
            let out_idx =
                unsafe { AMediaCodec_dequeueOutputBuffer(self.codec.as_ptr(), &mut info, timeout) };
            timeout = 0;
            if out_idx >= 0 {
                let rc =
                    unsafe { AMediaCodec_releaseOutputBuffer(self.codec.as_ptr(), out_idx as usize, true) };
                if rc == 0 {
                    rendered += 1;
                }
            } else if out_idx == AMEDIACODEC_INFO_OUTPUT_FORMAT_CHANGED
                || out_idx == AMEDIACODEC_INFO_OUTPUT_BUFFERS_CHANGED
            {
                continue;
            } else if out_idx == AMEDIACODEC_INFO_TRY_AGAIN_LATER {
                break;
            } else {
                break;
            }
        }
        rendered
    }
}

impl Drop for AndroidHwH264Decoder {
    fn drop(&mut self) {
        #[cfg(target_os = "android")]
        unsafe {
            let _ = AMediaCodec_stop(self.codec.as_ptr());
            let _ = AMediaCodec_delete(self.codec.as_ptr());
        }
    }
}

#[allow(dead_code)]
fn _keep_unused(_: &CStr, _: *mut c_void) {}
