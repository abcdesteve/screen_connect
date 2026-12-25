use std::sync::Once;

use anyhow::{Context, Result, bail};
use rayon::prelude::*;
use tracing::{debug, info, warn};
use windows::Win32::Media::MediaFoundation::{
    CODECAPI_AVEncCommonMeanBitRate, CODECAPI_AVEncCommonRateControlMode,
    CODECAPI_AVEncMPVDefaultBPictureCount, CODECAPI_AVEncMPVGOPSize,
    CODECAPI_AVEncVideoForceKeyFrame, CODECAPI_AVLowLatencyMode, IMFActivate,
    IMFMediaEventGenerator, IMFSample, IMFTransform, METransformHaveOutput,
    METransformNeedInput, MF_E_TRANSFORM_NEED_MORE_INPUT, MF_E_TRANSFORM_STREAM_CHANGE,
    MF_MT_AVG_BITRATE, MF_MT_FRAME_RATE, MF_MT_FRAME_SIZE, MF_MT_INTERLACE_MODE,
    MF_MT_MAJOR_TYPE, MF_MT_MPEG2_PROFILE, MF_MT_SUBTYPE, MF_TRANSFORM_ASYNC,
    MF_TRANSFORM_ASYNC_UNLOCK, MF_VERSION, MFCreateMemoryBuffer, MFCreateMediaType,
    MFCreateSample, MFMediaType_Video, MFSTARTUP_LITE, MFStartup, MFT_CATEGORY_VIDEO_ENCODER,
    MFT_ENUM_FLAG_ASYNCMFT, MFT_ENUM_FLAG_HARDWARE, MFT_ENUM_FLAG_SORTANDFILTER,
    MFT_ENUM_FLAG_SYNCMFT, MFT_MESSAGE_COMMAND_FLUSH, MFT_MESSAGE_NOTIFY_BEGIN_STREAMING,
    MFT_MESSAGE_NOTIFY_START_OF_STREAM, MFT_OUTPUT_DATA_BUFFER, MFT_REGISTER_TYPE_INFO,
    MFTEnumEx, MFVideoFormat_H264, MFVideoFormat_NV12, MFVideoInterlace_Progressive,
    eAVEncCommonRateControlMode_CBR, eAVEncH264VProfile_Main,
};
use windows::Win32::System::Com::{
    COINIT_MULTITHREADED, CoInitializeEx, CoTaskMemFree,
};
use windows::Win32::System::Variant::VARIANT;
use windows::core::{GUID, Interface, PWSTR};

// ICodecAPI is defined in Win32::Media::MediaFoundation or Win32::Media::DirectShow.
// Windows 0.62 exposes it in Win32::Media::MediaFoundation::ICodecAPI.
use windows::Win32::Media::MediaFoundation::ICodecAPI;

static MF_INIT: Once = Once::new();

fn ensure_mf_started() {
    MF_INIT.call_once(|| unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        if let Err(e) = MFStartup(MF_VERSION, MFSTARTUP_LITE) {
            warn!(error = %e, "MFStartup returned error");
        }
    });
}

#[inline]
fn pack_u64(hi: u32, lo: u32) -> u64 {
    (u64::from(hi) << 32) | u64::from(lo)
}

/// Windows Media Foundation low-latency H.264 encoder (NV12 -> Annex-B H.264).
///
/// Automatically prefers hardware MFTs (NVIDIA NVENC / Intel QSV / AMD AMF)
/// and falls back cleanly to Microsoft's built-in synchronous H.264 MFT.
pub struct MfH264Encoder {
    mft: IMFTransform,
    event_gen: Option<IMFMediaEventGenerator>,
    codec_api: Option<ICodecAPI>,
    is_async: bool,
    width: u16,
    height: u16,
    fps: u32,
    bitrate_kbps: u32,
    frame_index: u64,
    nv12_buf: Vec<u8>,
    out_sample_size: u32,
    backend_name: String,
    need_input_ready: bool,
}

// Safety: Owned exclusively by the single capture+encode worker thread.
unsafe impl Send for MfH264Encoder {}

impl MfH264Encoder {
    pub fn new(width: u16, height: u16, fps: u32, bitrate_kbps: u32) -> Result<Self> {
        ensure_mf_started();
        let w = (width & !1).max(200);
        let h = (height & !1).max(200);
        let fps = fps.clamp(10, 120);
        let bitrate_kbps = bitrate_kbps.clamp(1000, 80000);

        // 1. Try Hardware Async MFT first (NVENC / QSV / AMF), then fallback to Sync MFT.
        let attempts = [
            (
                "Hardware MFT",
                MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_ASYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER,
            ),
            (
                "Software Sync MFT",
                MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER,
            ),
        ];

        let mut last_err = anyhow::anyhow!("No Media Foundation H.264 encoder available");
        for (label, flags) in attempts {
            match Self::try_create_with_flags(w, h, fps, bitrate_kbps, flags) {
                Ok(enc) => {
                    info!(
                        backend = %enc.backend_name,
                        kind = label,
                        width = w,
                        height = h,
                        fps,
                        bitrate_kbps,
                        async_mft = enc.is_async,
                        "Initialized Windows Media Foundation H.264 encoder"
                    );
                    return Ok(enc);
                }
                Err(e) => {
                    debug!(kind = label, error = %e, "H.264 MFT init attempt failed; trying next");
                    last_err = e;
                }
            }
        }
        Err(last_err)
    }

    pub fn dimensions(&self) -> (u16, u16) {
        (self.width, self.height)
    }

    pub fn fps(&self) -> u32 {
        self.fps
    }

    pub fn bitrate_kbps(&self) -> u32 {
        self.bitrate_kbps
    }

    pub fn set_bitrate_kbps(&mut self, bitrate_kbps: u32) {
        let clamped = bitrate_kbps.clamp(1000, 80000);
        self.bitrate_kbps = clamped;
        if let Some(ref api) = self.codec_api {
            let val = VARIANT::from(clamped.saturating_mul(1000));
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncCommonMeanBitRate, &val) };
        }
    }

    fn try_create_with_flags(
        width: u16,
        height: u16,
        fps: u32,
        bitrate_kbps: u32,
        flags: windows::Win32::Media::MediaFoundation::MFT_ENUM_FLAG,
    ) -> Result<Self> {
        let out_info = MFT_REGISTER_TYPE_INFO {
            guidMajorType: MFMediaType_Video,
            guidSubtype: MFVideoFormat_H264,
        };
        let mut activates_ptr: *mut Option<IMFActivate> = std::ptr::null_mut();
        let mut count: u32 = 0;

        unsafe {
            MFTEnumEx(
                MFT_CATEGORY_VIDEO_ENCODER,
                flags,
                None,
                Some(&out_info),
                &mut activates_ptr,
                &mut count,
            )
        }
        .context("MFTEnumEx(H.264) failed")?;

        if count == 0 || activates_ptr.is_null() {
            bail!("No H.264 MFTs matched flags {flags:?}");
        }

        let activates = unsafe { std::slice::from_raw_parts(activates_ptr, count as usize) };
        let mut last_err = anyhow::anyhow!("All candidate H.264 MFTs failed to configure");

        for act_opt in activates {
            let Some(act) = act_opt else { continue };
            let name = Self::read_friendly_name(act).unwrap_or_else(|| "H264 MFT".to_owned());
            match Self::configure_activate(act, &name, width, height, fps, bitrate_kbps) {
                Ok(enc) => {
                    unsafe {
                        for item in activates {
                            let _ = item; // COM Drop handled when slice elements drop? No, manually drop via ptr::drop_in_place
                        }
                        for i in 0..count as usize {
                            std::ptr::drop_in_place(activates_ptr.add(i));
                        }
                        CoTaskMemFree(Some(activates_ptr.cast()));
                    }
                    return Ok(enc);
                }
                Err(e) => {
                    debug!(mft = %name, error = %e, "Candidate H.264 MFT failed");
                    last_err = e;
                }
            }
        }

        unsafe {
            for i in 0..count as usize {
                std::ptr::drop_in_place(activates_ptr.add(i));
            }
            CoTaskMemFree(Some(activates_ptr.cast()));
        }
        Err(last_err)
    }

    fn read_friendly_name(act: &IMFActivate) -> Option<String> {
        let mut raw = PWSTR::null();
        let mut len = 0u32;
        unsafe {
            if act
                .GetAllocatedString(
                    &windows::Win32::Media::MediaFoundation::MFT_FRIENDLY_NAME_Attribute,
                    &mut raw,
                    &mut len,
                )
                .is_ok()
                && !raw.is_null()
            {
                let s = raw.to_string().ok();
                CoTaskMemFree(Some(raw.as_ptr().cast()));
                return s;
            }
        }
        None
    }

    fn configure_activate(
        act: &IMFActivate,
        name: &str,
        width: u16,
        height: u16,
        fps: u32,
        bitrate_kbps: u32,
    ) -> Result<Self> {
        let mft: IMFTransform = unsafe { act.ActivateObject() }
            .with_context(|| format!("ActivateObject({name}) failed"))?;

        // Check if this MFT is async and unlock it if so.
        let mut is_async = false;
        if let Ok(attrs) = unsafe { mft.GetAttributes() } {
            if let Ok(v) = unsafe { attrs.GetUINT32(&MF_TRANSFORM_ASYNC) } {
                if v != 0 {
                    is_async = true;
                    unsafe { attrs.SetUINT32(&MF_TRANSFORM_ASYNC_UNLOCK, 1) }
                        .context("MF_TRANSFORM_ASYNC_UNLOCK failed")?;
                }
            }
        }

        let event_gen = if is_async {
            Some(
                mft.cast::<IMFMediaEventGenerator>()
                    .context("Async MFT missing IMFMediaEventGenerator")?,
            )
        } else {
            None
        };

        // Configure CodecAPI properties BEFORE setting media types (required by many MFTs).
        let codec_api = mft.cast::<ICodecAPI>().ok();
        if let Some(ref api) = codec_api {
            let low_lat = VARIANT::from(true);
            let _ = unsafe { api.SetValue(&CODECAPI_AVLowLatencyMode, &low_lat) };

            let rc_mode = VARIANT::from(eAVEncCommonRateControlMode_CBR.0 as u32);
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncCommonRateControlMode, &rc_mode) };

            let br = VARIANT::from(bitrate_kbps.saturating_mul(1000));
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncCommonMeanBitRate, &br) };

            let bframes = VARIANT::from(0u32);
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncMPVDefaultBPictureCount, &bframes) };

            let gop = VARIANT::from(fps.saturating_mul(2));
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncMPVGOPSize, &gop) };
        }

        // 1. Set Output Type (H.264 Main Profile, Annex-B)
        let out_type = unsafe { MFCreateMediaType() }.context("MFCreateMediaType(out)")?;
        unsafe {
            out_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            out_type.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)?;
            out_type.SetUINT32(&MF_MT_AVG_BITRATE, bitrate_kbps.saturating_mul(1000))?;
            out_type.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            out_type.SetUINT64(&MF_MT_FRAME_SIZE, pack_u64(u32::from(width), u32::from(height)))?;
            out_type.SetUINT64(&MF_MT_FRAME_RATE, pack_u64(fps, 1))?;
            out_type.SetUINT32(&MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_Main.0 as u32)?;
            mft.SetOutputType(0, &out_type, 0)
                .with_context(|| format!("{name}: SetOutputType(H264) failed"))?;
        }

        // 2. Set Input Type (NV12)
        let in_type = unsafe { MFCreateMediaType() }.context("MFCreateMediaType(in)")?;
        unsafe {
            in_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            in_type.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)?;
            in_type.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            in_type.SetUINT64(&MF_MT_FRAME_SIZE, pack_u64(u32::from(width), u32::from(height)))?;
            in_type.SetUINT64(&MF_MT_FRAME_RATE, pack_u64(fps, 1))?;
            mft.SetInputType(0, &in_type, 0)
                .with_context(|| format!("{name}: SetInputType(NV12) failed"))?;
        }

        // Re-apply CodecAPI after media types for drivers that reset defaults on SetInputType.
        if let Some(ref api) = codec_api {
            let low_lat = VARIANT::from(true);
            let _ = unsafe { api.SetValue(&CODECAPI_AVLowLatencyMode, &low_lat) };
            let br = VARIANT::from(bitrate_kbps.saturating_mul(1000));
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncCommonMeanBitRate, &br) };
            let bframes = VARIANT::from(0u32);
            let _ = unsafe { api.SetValue(&CODECAPI_AVEncMPVDefaultBPictureCount, &bframes) };
        }

        let out_info = unsafe { mft.GetOutputStreamInfo(0) }.unwrap_or_default();
        let out_sample_size = out_info
            .cbSize
            .max(u32::from(width) * u32::from(height))
            .max(256 * 1024);

        unsafe {
            let _ = mft.ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0);
            mft.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
                .with_context(|| format!("{name}: BEGIN_STREAMING failed"))?;
            mft.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)
                .with_context(|| format!("{name}: START_OF_STREAM failed"))?;
        }

        let nv12_len = usize::from(width) * usize::from(height) * 3 / 2;
        Ok(Self {
            mft,
            event_gen,
            codec_api,
            is_async,
            width,
            height,
            fps,
            bitrate_kbps,
            frame_index: 0,
            nv12_buf: vec![0u8; nv12_len],
            out_sample_size,
            backend_name: name.to_owned(),
            need_input_ready: false,
        })
    }

    /// Encodes one tightly packed `width x height` BGRA8888 frame into Annex-B H.264 bytes.
    pub fn encode_bgra(&mut self, bgra: &[u8], force_keyframe: bool) -> Result<Option<Vec<u8>>> {
        let w = usize::from(self.width);
        let h = usize::from(self.height);
        if bgra.len() < w * h * 4 {
            bail!("BGRA input shorter than {}x{}x4", w, h);
        }

        bgra_to_nv12_bt709_full(bgra, w, h, &mut self.nv12_buf);

        if force_keyframe {
            if let Some(ref api) = self.codec_api {
                let val = VARIANT::from(1u32);
                let _ = unsafe { api.SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &val) };
            }
        }

        // Build Media Foundation input sample
        let sample = unsafe { MFCreateSample() }.context("MFCreateSample failed")?;
        let buf = unsafe { MFCreateMemoryBuffer(self.nv12_buf.len() as u32) }
            .context("MFCreateMemoryBuffer failed")?;
        unsafe {
            let mut dst_ptr = std::ptr::null_mut();
            buf.Lock(&mut dst_ptr, None, None)?;
            std::ptr::copy_nonoverlapping(self.nv12_buf.as_ptr(), dst_ptr, self.nv12_buf.len());
            buf.Unlock()?;
            buf.SetCurrentLength(self.nv12_buf.len() as u32)?;
            sample.AddBuffer(&buf)?;
            let dur = 10_000_000i64 / i64::from(self.fps.max(1));
            let pts = (self.frame_index as i64) * dur;
            sample.SetSampleTime(pts)?;
            sample.SetSampleDuration(dur)?;
        }
        self.frame_index = self.frame_index.wrapping_add(1);

        if self.is_async {
            self.encode_async(&sample)
        } else {
            self.encode_sync(&sample)
        }
    }

    fn encode_sync(&mut self, sample: &IMFSample) -> Result<Option<Vec<u8>>> {
        unsafe { self.mft.ProcessInput(0, sample, 0) }.context("Sync MFT ProcessInput failed")?;
        self.pull_sync_output()
    }

    fn pull_sync_output(&mut self) -> Result<Option<Vec<u8>>> {
        let mut combined = Vec::new();
        loop {
            let out_sample = self.make_output_sample()?;
            let mut out_buf = [MFT_OUTPUT_DATA_BUFFER {
                dwStreamID: 0,
                pSample: std::mem::ManuallyDrop::new(out_sample),
                dwStatus: 0,
                pEvents: std::mem::ManuallyDrop::new(None),
            }];
            let mut status = 0u32;
            let res = unsafe { self.mft.ProcessOutput(0, &mut out_buf, &mut status) };

            let sample_opt = unsafe { std::mem::ManuallyDrop::take(&mut out_buf[0].pSample) };
            let _events_opt = unsafe { std::mem::ManuallyDrop::take(&mut out_buf[0].pEvents) };

            match res {
                Ok(()) => {
                    if let Some(s) = sample_opt {
                        Self::extract_sample_bytes(&s, &mut combined)?;
                    }
                }
                Err(e) if e.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => {
                    break;
                }
                Err(e) if e.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                    self.accept_stream_change()?;
                    continue;
                }
                Err(e) => {
                    return Err(e).context("Sync MFT ProcessOutput failed");
                }
            }
        }
        if combined.is_empty() {
            Ok(None)
        } else {
            Ok(Some(combined))
        }
    }

    fn encode_async(&mut self, sample: &IMFSample) -> Result<Option<Vec<u8>>> {
        let eg = self.event_gen.as_ref().context("missing IMFMediaEventGenerator")?.clone();
        let mut combined = Vec::new();

        // Wait until MFT asks for input (draining any prior pending output first).
        while !self.need_input_ready {
            let ev = unsafe { eg.GetEvent(windows::Win32::Media::MediaFoundation::MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0)) }
                .context("Async MFT GetEvent(wait input) failed")?;
            let et = unsafe { ev.GetType()? };
            if et == METransformNeedInput.0 as u32 {
                self.need_input_ready = true;
            } else if et == METransformHaveOutput.0 as u32 {
                self.pull_one_async_output(&mut combined)?;
            }
        }

        self.need_input_ready = false;
        unsafe { self.mft.ProcessInput(0, sample, 0) }.context("Async MFT ProcessInput failed")?;

        // Wait for output event (or next NeedInput if encoder buffers 1 initial frame).
        for _ in 0..8 {
            let ev = unsafe { eg.GetEvent(windows::Win32::Media::MediaFoundation::MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0)) }
                .context("Async MFT GetEvent(wait output) failed")?;
            let et = unsafe { ev.GetType()? };
            if et == METransformHaveOutput.0 as u32 {
                self.pull_one_async_output(&mut combined)?;
                if !combined.is_empty() {
                    break;
                }
            } else if et == METransformNeedInput.0 as u32 {
                self.need_input_ready = true;
                break;
            }
        }

        if combined.is_empty() {
            Ok(None)
        } else {
            Ok(Some(combined))
        }
    }

    fn pull_one_async_output(&mut self, combined: &mut Vec<u8>) -> Result<()> {
        let out_sample = self.make_output_sample()?;
        let mut out_buf = [MFT_OUTPUT_DATA_BUFFER {
            dwStreamID: 0,
            pSample: std::mem::ManuallyDrop::new(out_sample),
            dwStatus: 0,
            pEvents: std::mem::ManuallyDrop::new(None),
        }];
        let mut status = 0u32;
        let res = unsafe { self.mft.ProcessOutput(0, &mut out_buf, &mut status) };

        let sample_opt = unsafe { std::mem::ManuallyDrop::take(&mut out_buf[0].pSample) };
        let _events_opt = unsafe { std::mem::ManuallyDrop::take(&mut out_buf[0].pEvents) };

        match res {
            Ok(()) => {
                if let Some(s) = sample_opt {
                    Self::extract_sample_bytes(&s, combined)?;
                }
                Ok(())
            }
            Err(e) if e.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                self.accept_stream_change()?;
                Ok(())
            }
            Err(e) if e.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => Ok(()),
            Err(e) => Err(e).context("Async MFT ProcessOutput failed"),
        }
    }

    fn make_output_sample(&self) -> Result<Option<IMFSample>> {
        let info = unsafe { self.mft.GetOutputStreamInfo(0) }.unwrap_or_default();
        // MFT_OUTPUT_STREAM_PROVIDES_SAMPLES (0x100) | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES (0x200)
        if (info.dwFlags & 0x300) != 0 {
            return Ok(None);
        }
        let sample = unsafe { MFCreateSample() }?;
        let buf = unsafe { MFCreateMemoryBuffer(self.out_sample_size) }?;
        unsafe {
            sample.AddBuffer(&buf)?;
        }
        Ok(Some(sample))
    }

    fn accept_stream_change(&mut self) -> Result<()> {
        let new_type = unsafe { self.mft.GetOutputAvailableType(0, 0) }
            .context("GetOutputAvailableType after STREAM_CHANGE")?;
        unsafe { self.mft.SetOutputType(0, &new_type, 0) }
            .context("SetOutputType after STREAM_CHANGE")?;
        if let Ok(info) = unsafe { self.mft.GetOutputStreamInfo(0) } {
            if info.cbSize > self.out_sample_size {
                self.out_sample_size = info.cbSize;
            }
        }
        Ok(())
    }

    fn extract_sample_bytes(sample: &IMFSample, out: &mut Vec<u8>) -> Result<()> {
        let buf = unsafe { sample.ConvertToContiguousBuffer() }
            .context("ConvertToContiguousBuffer failed")?;
        unsafe {
            let mut ptr = std::ptr::null_mut();
            let mut cur_len = 0u32;
            buf.Lock(&mut ptr, None, Some(&mut cur_len))?;
            if !ptr.is_null() && cur_len > 0 {
                let slice = std::slice::from_raw_parts(ptr, cur_len as usize);
                out.extend_from_slice(slice);
            }
            buf.Unlock()?;
        }
        Ok(())
    }
}

/// Fast multi-threaded BGRA8888 -> NV12 conversion using full-range BT.709 coefficients
/// (matching MS-RDPEGFX 3.3.8.3.1).
fn bgra_to_nv12_bt709_full(bgra: &[u8], w: usize, h: usize, nv12: &mut [u8]) {
    let y_size = w * h;
    let (y_plane, uv_plane) = nv12.split_at_mut(y_size);
    let bgra_stride = w * 4;

    // Parallel over pairs of rows so Y (2 rows) and UV (1 row) have zero shared writes.
    y_plane
        .par_chunks_mut(w * 2)
        .zip(uv_plane.par_chunks_mut(w))
        .enumerate()
        .for_each(|(pair_idx, (y_rows, uv_row))| {
            let y0 = pair_idx * 2;
            let row0 = &bgra[y0 * bgra_stride..(y0 + 1) * bgra_stride];
            let row1 = &bgra[(y0 + 1) * bgra_stride..(y0 + 2) * bgra_stride];
            let (y_top, y_bot) = y_rows.split_at_mut(w);

            let mut x = 0usize;
            while x < w {
                let p0 = x * 4;
                let p1 = p0 + 4;

                let b00 = i32::from(row0[p0]);
                let g00 = i32::from(row0[p0 + 1]);
                let r00 = i32::from(row0[p0 + 2]);

                let b01 = i32::from(row0[p1]);
                let g01 = i32::from(row0[p1 + 1]);
                let r01 = i32::from(row0[p1 + 2]);

                let b10 = i32::from(row1[p0]);
                let g10 = i32::from(row1[p0 + 1]);
                let r10 = i32::from(row1[p0 + 2]);

                let b11 = i32::from(row1[p1]);
                let g11 = i32::from(row1[p1 + 1]);
                let r11 = i32::from(row1[p1 + 2]);

                // Full-range BT.709 (scaled by 256):
                // Y =  0.2126*R + 0.7152*G + 0.0722*B  -> (54*R + 183*G + 19*B + 128) >> 8
                y_top[x] = ((54 * r00 + 183 * g00 + 19 * b00 + 128) >> 8).clamp(0, 255) as u8;
                y_top[x + 1] = ((54 * r01 + 183 * g01 + 19 * b01 + 128) >> 8).clamp(0, 255) as u8;
                y_bot[x] = ((54 * r10 + 183 * g10 + 19 * b10 + 128) >> 8).clamp(0, 255) as u8;
                y_bot[x + 1] = ((54 * r11 + 183 * g11 + 19 * b11 + 128) >> 8).clamp(0, 255) as u8;

                // Average 2x2 block for chroma
                let r = (r00 + r01 + r10 + r11 + 2) >> 2;
                let g = (g00 + g01 + g10 + g11 + 2) >> 2;
                let b = (b00 + b01 + b10 + b11 + 2) >> 2;

                // U = -0.1146*R - 0.3854*G + 0.5000*B + 128 -> (-29*R - 99*G + 128*B + 128) >> 8 + 128
                // V =  0.5000*R - 0.4542*G - 0.0458*B + 128 -> (128*R - 116*G - 12*B + 128) >> 8 + 128
                uv_row[x] = (((-29 * r - 99 * g + 128 * b + 128) >> 8) + 128).clamp(0, 255) as u8;
                uv_row[x + 1] =
                    (((128 * r - 116 * g - 12 * b + 128) >> 8) + 128).clamp(0, 255) as u8;

                x += 2;
            }
        });
}

// Keep unused GUID import clean if needed
#[allow(dead_code)]
const _KEEP_GUID: GUID = GUID::zeroed();

#[cfg(test)]
mod tests {
    use super::*;
    use crate::capture::{CaptureRect, CaptureStatus, ScreenCapturer, primary_screen_size};
    use std::time::Instant;

    #[test]
    fn bench_dxgi_and_mf_h264_encoder() {
        let (pw, ph) = primary_screen_size();
        let rect = CaptureRect::with_scale(0, 0, u32::from(pw), u32::from(ph), 1.0, 0);
        let mut cap = ScreenCapturer::new(true).expect("ScreenCapturer::new");

        let t_cap = Instant::now();
        let frame_slice = match cap.capture_bgra(rect, 50, true).expect("capture_bgra") {
            CaptureStatus::Frame(f) => f.to_vec(),
            CaptureStatus::Unchanged => panic!("force_full returned Unchanged"),
        };
        let cap_ms = t_cap.elapsed().as_secs_f64() * 1000.0;
        println!(
            "CAPTURE: {}x{} first frame took {:.2} ms (len={})",
            rect.width,
            rect.height,
            cap_ms,
            frame_slice.len()
        );

        let w = rect.width;
        let h = rect.height;
        let mut enc_hi = MfH264Encoder::new(w, h, 60, 12000).expect("MfH264Encoder 12Mbps");
        println!(
            "ENCODER: backend='{}' async={} {}x{} @60fps 12Mbps",
            enc_hi.backend_name, enc_hi.is_async, w, h
        );

        let mut frame = frame_slice.clone();
        let n_frames = 60u32;
        let mut hi_bytes = 0usize;
        let mut out_count = 0u32;
        let t0 = Instant::now();
        for i in 0..n_frames {
            // Mutate a moving horizontal bar so encoder has real motion to compress
            let row = ((i as usize * 16) % usize::from(h)) * usize::from(w) * 4;
            for p in 0..(usize::from(w) * 4).min(frame.len() - row) {
                frame[row + p] = frame[row + p].wrapping_add((i as u8).wrapping_mul(37));
            }
            if let Some(nal) = enc_hi.encode_bgra(&frame, i == 0).expect("encode_bgra hi") {
                if i == 0 {
                    assert!(
                        nal.windows(4).any(|w| w == [0, 0, 0, 1])
                            || nal.windows(3).any(|w| w == [0, 0, 1]),
                        "H.264 output missing Annex-B start code"
                    );
                }
                hi_bytes += nal.len();
                out_count += 1;
            }
        }
        let elapsed_s = t0.elapsed().as_secs_f64().max(0.001);
        let enc_fps = f64::from(out_count) / elapsed_s;
        println!(
            "BENCH 12Mbps: encoded {out_count}/{n_frames} frames in {:.2}s => {:.1} FPS ({} bytes)",
            elapsed_s, enc_fps, hi_bytes
        );
        assert!(out_count >= 50, "too few encoded frames: {out_count}");
        assert!(enc_fps >= 30.0, "encoder too slow: {enc_fps:.1} FPS");

        // Verify bitrate control works: 2Mbps must produce significantly fewer bytes than 12Mbps
        let mut enc_lo = MfH264Encoder::new(w, h, 60, 2000).expect("MfH264Encoder 2Mbps");
        let mut lo_bytes = 0usize;
        for i in 0..n_frames {
            let row = ((i as usize * 16) % usize::from(h)) * usize::from(w) * 4;
            for p in 0..(usize::from(w) * 4).min(frame.len() - row) {
                frame[row + p] = frame[row + p].wrapping_add((i as u8).wrapping_mul(37));
            }
            if let Some(nal) = enc_lo.encode_bgra(&frame, i == 0).expect("encode_bgra lo") {
                lo_bytes += nal.len();
            }
        }
        println!("BENCH 2Mbps: {lo_bytes} bytes vs 12Mbps: {hi_bytes} bytes");
        assert!(
            lo_bytes < hi_bytes,
            "bitrate control had no effect: 2Mbps={lo_bytes} >= 12Mbps={hi_bytes}"
        );
    }
}

