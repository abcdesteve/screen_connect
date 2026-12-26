use std::ffi::c_void;
use std::num::{NonZeroU16, NonZeroUsize};
use std::ptr;

use anyhow::{Context, Result, bail};
use bytes::Bytes;
use ironrdp_server::{BitmapUpdate, PixelFormat};
use tracing::{debug, info, warn};
use windows::Win32::Foundation::RECT;
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_UNKNOWN, D3D_FEATURE_LEVEL_11_0};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ,
    D3D11_MAPPED_SUBRESOURCE, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::{
    DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_MODE_ROTATION_IDENTITY, DXGI_SAMPLE_DESC,
};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory1, DXGI_ERROR_ACCESS_LOST, DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO,
    IDXGIFactory1, IDXGIOutput1, IDXGIOutputDuplication, IDXGIResource,
};
use windows::core::Interface;
use windows_sys::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BitBlt, CreateCompatibleDC, CreateDIBSection,
    DIB_RGB_COLORS, DeleteDC, DeleteObject, GetDC, HBITMAP, HDC, HGDIOBJ, RGBQUAD, ReleaseDC,
    SRCCOPY, SelectObject,
};
use windows_sys::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CURSOR_SHOWING, CURSORINFO, DI_NORMAL, DrawIconEx, GetCursorInfo, GetIconInfo,
    GetSystemMetrics, ICONINFO, SM_CXSCREEN, SM_CYSCREEN,
};

pub const MIN_RDP_DIMENSION: u16 = 200;
pub const MAX_RDP_DIMENSION: u16 = 8192;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CaptureRect {
    /// Physical capture region origin in virtual desktop pixels.
    pub x: i32,
    pub y: i32,
    /// Physical capture region size in virtual desktop pixels.
    pub src_width: u16,
    pub src_height: u16,
    /// Encoded / RDP output size (even-aligned, reflects `--scale`).
    pub width: u16,
    pub height: u16,
    pub generation: u64,
}

impl CaptureRect {
    pub fn with_scale(
        x: i32,
        y: i32,
        src_width: u32,
        src_height: u32,
        scale: f32,
        generation: u64,
    ) -> Self {
        let sw = src_width.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION)) as u16;
        let sh =
            src_height.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION)) as u16;
        let clamped_scale = scale.clamp(0.25, 1.0);
        let mut ow = ((f32::from(sw) * clamped_scale).round() as u32)
            .clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION));
        let mut oh = ((f32::from(sh) * clamped_scale).round() as u32)
            .clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION));
        // Even dimensions are required by H.264 YUV420 encoders.
        ow &= !1;
        oh &= !1;
        Self {
            x,
            y,
            src_width: sw,
            src_height: sh,
            width: ow.max(u32::from(MIN_RDP_DIMENSION)) as u16,
            height: oh.max(u32::from(MIN_RDP_DIMENSION)) as u16,
            generation,
        }
    }
}

/// Enable Per-Monitor DPI Awareness V2 so all Win32 screen coordinates, DXGI,
/// GDI BitBlt, and SendInput calls operate in true physical pixels.
pub fn enable_per_monitor_dpi_awareness() {
    let ok = unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
    if ok == 0 {
        warn!("SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2) returned 0 (may already be set)");
    }
}

/// Returns the primary monitor's physical pixel dimensions `(width, height)`.
pub fn primary_screen_size() -> (u16, u16) {
    let w = unsafe { GetSystemMetrics(SM_CXSCREEN) }.max(i32::from(MIN_RDP_DIMENSION)) as u32;
    let h = unsafe { GetSystemMetrics(SM_CYSCREEN) }.max(i32::from(MIN_RDP_DIMENSION)) as u32;
    (
        w.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION)) as u16,
        h.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION)) as u16,
    )
}

/// Outcome of a single capture attempt.
pub enum CaptureStatus<'a> {
    /// New frame captured as tightly packed `rect.width x rect.height` BGRA8888.
    Frame(&'a [u8]),
    /// Screen pixels have not changed since the last frame.
    Unchanged,
}

// ============================================================================
// DXGI Desktop Duplication Capturer (<2 ms/frame, works on physical + Parsec VDD)
// ============================================================================

struct DxgiState {
    _device: ID3D11Device,
    context: ID3D11DeviceContext,
    duplication: IDXGIOutputDuplication,
    staging: ID3D11Texture2D,
    output_rect: RECT,
    output_w: u32,
    output_h: u32,
}

// Safety: DxgiState is exclusively owned and accessed from the single capture thread.
unsafe impl Send for DxgiState {}

impl DxgiState {
    fn try_create(rect: CaptureRect) -> Result<Self> {
        let factory: IDXGIFactory1 =
            unsafe { CreateDXGIFactory1() }.context("CreateDXGIFactory1 failed")?;

        let target_cx = rect.x + i32::from(rect.src_width) / 2;
        let target_cy = rect.y + i32::from(rect.src_height) / 2;

        let mut adapter_idx = 0u32;
        while let Ok(adapter) = unsafe { factory.EnumAdapters1(adapter_idx) } {
            adapter_idx += 1;
            let mut output_idx = 0u32;
            while let Ok(output) = unsafe { adapter.EnumOutputs(output_idx) } {
                output_idx += 1;
                let Ok(desc) = (unsafe { output.GetDesc() }) else {
                    continue;
                };
                let r = desc.DesktopCoordinates;
                let contains_center = target_cx >= r.left
                    && target_cx < r.right
                    && target_cy >= r.top
                    && target_cy < r.bottom;
                if !contains_center {
                    continue;
                }

                let output_w = (r.right - r.left).max(1) as u32;
                let output_h = (r.bottom - r.top).max(1) as u32;

                // When an output (such as Parsec VDD in Portrait DMDO_90) is rotated,
                // IDXGIOutputDuplication often delivers textures in unrotated panel
                // orientation (e.g. 1920x1080) while DesktopCoordinates is 1080x1920,
                // causing CopyResource into a 1080x1920 staging texture to silently
                // fail and produce solid black frames! Fall back to GDI BitBlt on
                // rotated outputs, which always captures upright desktop pixels cleanly.
                if desc.Rotation != DXGI_MODE_ROTATION_IDENTITY {
                    bail!(
                        "DXGI output is rotated ({:?}, {}x{}); using GDI BitBlt for upright capture",
                        desc.Rotation,
                        output_w,
                        output_h
                    );
                }

                let feature_levels = [D3D_FEATURE_LEVEL_11_0];
                let mut device = None;
                let mut context = None;
                unsafe {
                    D3D11CreateDevice(
                        &adapter,
                        D3D_DRIVER_TYPE_UNKNOWN,
                        windows::Win32::Foundation::HMODULE::default(),
                        D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                        Some(&feature_levels),
                        D3D11_SDK_VERSION,
                        Some(&mut device),
                        None,
                        Some(&mut context),
                    )
                }
                .context("D3D11CreateDevice failed")?;

                let device = device.context("D3D11CreateDevice returned null device")?;
                let context = context.context("D3D11CreateDevice returned null context")?;

                let output1: IDXGIOutput1 = output.cast().context("IDXGIOutput1 cast failed")?;
                let duplication = unsafe { output1.DuplicateOutput(&device) }
                    .context("IDXGIOutput1::DuplicateOutput failed")?;

                let staging_desc = D3D11_TEXTURE2D_DESC {
                    Width: output_w,
                    Height: output_h,
                    MipLevels: 1,
                    ArraySize: 1,
                    Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    SampleDesc: DXGI_SAMPLE_DESC {
                        Count: 1,
                        Quality: 0,
                    },
                    Usage: D3D11_USAGE_STAGING,
                    BindFlags: 0,
                    CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                    MiscFlags: 0,
                };
                let mut staging = None;
                unsafe { device.CreateTexture2D(&staging_desc, None, Some(&mut staging)) }
                    .context("CreateTexture2D(staging) failed")?;
                let staging = staging.context("staging texture null")?;

                info!(
                    out_left = r.left,
                    out_top = r.top,
                    out_w = output_w,
                    out_h = output_h,
                    "Initialized DXGI Desktop Duplication capturer"
                );
                return Ok(Self {
                    _device: device,
                    context,
                    duplication,
                    staging,
                    output_rect: r,
                    output_w,
                    output_h,
                });
            }
        }

        bail!(
            "No DXGI output contains capture center ({target_cx}, {target_cy}) for ({}, {}) {}x{}",
            rect.x,
            rect.y,
            rect.src_width,
            rect.src_height
        )
    }

    fn matches_rect(&self, rect: CaptureRect) -> bool {
        let cx = rect.x + i32::from(rect.src_width) / 2;
        let cy = rect.y + i32::from(rect.src_height) / 2;
        cx >= self.output_rect.left
            && cx < self.output_rect.right
            && cy >= self.output_rect.top
            && cy < self.output_rect.bottom
            && self.output_w >= u32::from(rect.src_width)
            && self.output_h >= u32::from(rect.src_height)
    }

    /// Acquires the next desktop frame via DXGI Desktop Duplication.
    /// Returns `Ok(true)` if `out_bgra` was updated, `Ok(false)` on wait timeout.
    fn acquire_into(
        &mut self,
        rect: CaptureRect,
        timeout_ms: u32,
        out_bgra: &mut Vec<u8>,
    ) -> Result<bool> {
        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource: Option<IDXGIResource> = None;
        let res = unsafe {
            self.duplication
                .AcquireNextFrame(timeout_ms, &mut frame_info, &mut resource)
        };
        if let Err(e) = res {
            if e.code() == DXGI_ERROR_WAIT_TIMEOUT {
                return Ok(false);
            }
            if e.code() == DXGI_ERROR_ACCESS_LOST {
                bail!("DXGI_ERROR_ACCESS_LOST");
            }
            return Err(e.into());
        }

        let copy_result = (|| -> Result<()> {
            let resource = resource.context("AcquireNextFrame returned null resource")?;
            let tex: ID3D11Texture2D = resource.cast()?;
            let mut tex_desc = D3D11_TEXTURE2D_DESC::default();
            unsafe {
                tex.GetDesc(&mut tex_desc);
            }
            if tex_desc.Width != self.output_w || tex_desc.Height != self.output_h {
                bail!(
                    "DXGI frame texture {}x{} != staging {}x{} (likely rotated); falling back to GDI",
                    tex_desc.Width,
                    tex_desc.Height,
                    self.output_w,
                    self.output_h
                );
            }
            unsafe {
                self.context.CopyResource(&self.staging, &tex);
            }

            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            unsafe {
                self.context
                    .Map(&self.staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
            }
            .context("Map(staging) failed")?;

            let copy_res = (|| {
                let src_pitch = mapped.RowPitch as usize;
                let src_ptr = mapped.pData.cast::<u8>();
                let crop_x = (rect.x - self.output_rect.left).max(0) as usize;
                let crop_y = (rect.y - self.output_rect.top).max(0) as usize;
                let avail_w = (self.output_w as usize).saturating_sub(crop_x);
                let avail_h = (self.output_h as usize).saturating_sub(crop_y);
                let copy_src_w = usize::from(rect.src_width).min(avail_w).max(1);
                let copy_src_h = usize::from(rect.src_height).min(avail_h).max(1);

                let dst_w = usize::from(rect.width);
                let dst_h = usize::from(rect.height);
                out_bgra.resize(dst_w * dst_h * 4, 0);

                if dst_w == copy_src_w && dst_h == copy_src_h {
                    let row_bytes = dst_w * 4;
                    for y in 0..dst_h {
                        unsafe {
                            let sp = src_ptr.add((crop_y + y) * src_pitch + crop_x * 4);
                            let dp = out_bgra.as_mut_ptr().add(y * row_bytes);
                            ptr::copy_nonoverlapping(sp, dp, row_bytes);
                        }
                    }
                } else {
                    // Fast nearest-neighbor scaling when `--scale < 1.0`.
                    let row_bytes = dst_w * 4;
                    for dy in 0..dst_h {
                        let sy = crop_y + (dy * copy_src_h) / dst_h;
                        let src_row = unsafe {
                            std::slice::from_raw_parts(src_ptr.add(sy * src_pitch), src_pitch)
                        };
                        let dst_row = &mut out_bgra[dy * row_bytes..(dy + 1) * row_bytes];
                        for dx in 0..dst_w {
                            let sx = crop_x + (dx * copy_src_w) / dst_w;
                            let sp = sx * 4;
                            let dp = dx * 4;
                            dst_row[dp..dp + 4].copy_from_slice(&src_row[sp..sp + 4]);
                        }
                    }
                }
            })();

            unsafe {
                self.context.Unmap(&self.staging, 0);
            }
            let () = copy_res;
            Ok(())
        })();

        let _ = unsafe { self.duplication.ReleaseFrame() };
        copy_result?;
        Ok(true)
    }
}

// ============================================================================
// GDI Fallback Capturer (SRCCOPY without slow CAPTUREBLT)
// ============================================================================

struct GdiFallback {
    screen_dc: HDC,
    mem_dc: HDC,
    bitmap: HBITMAP,
    old_obj: HGDIOBJ,
    bits_ptr: *mut u8,
    width: u16,
    height: u16,
    draw_cursor: bool,
}

unsafe impl Send for GdiFallback {}

impl GdiFallback {
    fn new(draw_cursor: bool) -> Result<Self> {
        let screen_dc = unsafe { GetDC(ptr::null_mut()) };
        if screen_dc.is_null() {
            bail!("GetDC(NULL) failed");
        }
        let mem_dc = unsafe { CreateCompatibleDC(screen_dc) };
        if mem_dc.is_null() {
            unsafe {
                ReleaseDC(ptr::null_mut(), screen_dc);
            }
            bail!("CreateCompatibleDC failed");
        }
        Ok(Self {
            screen_dc,
            mem_dc,
            bitmap: ptr::null_mut(),
            old_obj: ptr::null_mut(),
            bits_ptr: ptr::null_mut(),
            width: 0,
            height: 0,
            draw_cursor,
        })
    }

    fn release_bitmap(&mut self) {
        if !self.bitmap.is_null() {
            unsafe {
                if !self.old_obj.is_null() {
                    SelectObject(self.mem_dc, self.old_obj);
                    self.old_obj = ptr::null_mut();
                }
                DeleteObject(self.bitmap as HGDIOBJ);
            }
            self.bitmap = ptr::null_mut();
            self.bits_ptr = ptr::null_mut();
            self.width = 0;
            self.height = 0;
        }
    }

    fn ensure_dib(&mut self, width: u16, height: u16) -> Result<()> {
        if self.width == width && self.height == height && !self.bitmap.is_null() {
            return Ok(());
        }
        self.release_bitmap();

        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: i32::from(width),
                biHeight: -i32::from(height),
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                biSizeImage: 0,
                biXPelsPerMeter: 0,
                biYPelsPerMeter: 0,
                biClrUsed: 0,
                biClrImportant: 0,
            },
            bmiColors: [RGBQUAD {
                rgbBlue: 0,
                rgbGreen: 0,
                rgbRed: 0,
                rgbReserved: 0,
            }],
        };

        let mut bits: *mut c_void = ptr::null_mut();
        let bitmap = unsafe {
            CreateDIBSection(
                self.mem_dc,
                &bmi,
                DIB_RGB_COLORS,
                &mut bits,
                ptr::null_mut(),
                0,
            )
        };
        if bitmap.is_null() || bits.is_null() {
            bail!("CreateDIBSection({width}x{height}) failed");
        }
        let old_obj = unsafe { SelectObject(self.mem_dc, bitmap as HGDIOBJ) };
        self.bitmap = bitmap;
        self.old_obj = old_obj;
        self.bits_ptr = bits.cast::<u8>();
        self.width = width;
        self.height = height;
        Ok(())
    }

    fn composite_cursor(&self, rect: CaptureRect) {
        let mut ci = CURSORINFO {
            cbSize: std::mem::size_of::<CURSORINFO>() as u32,
            ..Default::default()
        };
        if unsafe { GetCursorInfo(&mut ci) } == 0
            || (ci.flags & CURSOR_SHOWING) == 0
            || ci.hCursor.is_null()
        {
            return;
        }
        let mut hot_x = 0i32;
        let mut hot_y = 0i32;
        let mut ii = ICONINFO::default();
        if unsafe { GetIconInfo(ci.hCursor, &mut ii) } != 0 {
            hot_x = ii.xHotspot as i32;
            hot_y = ii.yHotspot as i32;
            unsafe {
                if !ii.hbmMask.is_null() {
                    DeleteObject(ii.hbmMask as HGDIOBJ);
                }
                if !ii.hbmColor.is_null() {
                    DeleteObject(ii.hbmColor as HGDIOBJ);
                }
            }
        }
        let draw_x = ci.ptScreenPos.x - hot_x - rect.x;
        let draw_y = ci.ptScreenPos.y - hot_y - rect.y;
        let w = i32::from(rect.src_width);
        let h = i32::from(rect.src_height);
        if draw_x < -128 || draw_y < -128 || draw_x >= w + 128 || draw_y >= h + 128 {
            return;
        }
        unsafe {
            DrawIconEx(
                self.mem_dc,
                draw_x,
                draw_y,
                ci.hCursor,
                0,
                0,
                0,
                ptr::null_mut(),
                DI_NORMAL,
            );
        }
    }

    fn capture_into(&mut self, rect: CaptureRect, out_bgra: &mut Vec<u8>) -> Result<()> {
        self.ensure_dib(rect.src_width, rect.src_height)?;
        let ok = unsafe {
            BitBlt(
                self.mem_dc,
                0,
                0,
                i32::from(rect.src_width),
                i32::from(rect.src_height),
                self.screen_dc,
                rect.x,
                rect.y,
                SRCCOPY,
            )
        };
        if ok == 0 {
            bail!(
                "BitBlt({}, {}, {}x{}) failed",
                rect.x,
                rect.y,
                rect.src_width,
                rect.src_height
            );
        }
        if self.draw_cursor {
            self.composite_cursor(rect);
        }
        let sw = usize::from(rect.src_width);
        let sh = usize::from(rect.src_height);
        let src = unsafe { std::slice::from_raw_parts(self.bits_ptr, sw * sh * 4) };
        let dw = usize::from(rect.width);
        let dh = usize::from(rect.height);
        out_bgra.resize(dw * dh * 4, 0);
        if dw == sw && dh == sh {
            out_bgra.copy_from_slice(src);
        } else {
            let src_stride = sw * 4;
            let dst_stride = dw * 4;
            for dy in 0..dh {
                let sy = (dy * sh) / dh;
                let srow = &src[sy * src_stride..(sy + 1) * src_stride];
                let drow = &mut out_bgra[dy * dst_stride..(dy + 1) * dst_stride];
                for dx in 0..dw {
                    let sx = (dx * sw) / dw;
                    let sp = sx * 4;
                    let dp = dx * 4;
                    drow[dp..dp + 4].copy_from_slice(&srow[sp..sp + 4]);
                }
            }
        }
        Ok(())
    }
}

impl Drop for GdiFallback {
    fn drop(&mut self) {
        self.release_bitmap();
        unsafe {
            if !self.mem_dc.is_null() {
                DeleteDC(self.mem_dc);
                self.mem_dc = ptr::null_mut();
            }
            if !self.screen_dc.is_null() {
                ReleaseDC(ptr::null_mut(), self.screen_dc);
                self.screen_dc = ptr::null_mut();
            }
        }
    }
}

// ============================================================================
// Unified ScreenCapturer (DXGI Primary + GDI Fallback)
// ============================================================================

pub struct ScreenCapturer {
    dxgi: Option<DxgiState>,
    dxgi_backoff_frames: u32,
    gdi: GdiFallback,
    cur_frame: Vec<u8>,
    prev_frame: Vec<u8>,
    has_cur: bool,
    has_prev: bool,
    draw_cursor: bool,
}

impl ScreenCapturer {
    pub fn new(draw_cursor: bool) -> Result<Self> {
        let gdi = GdiFallback::new(draw_cursor)?;
        Ok(Self {
            dxgi: None,
            dxgi_backoff_frames: 0,
            gdi,
            cur_frame: Vec::new(),
            prev_frame: Vec::new(),
            has_cur: false,
            has_prev: false,
            draw_cursor,
        })
    }

    pub fn invalidate_prev(&mut self) {
        self.has_prev = false;
        self.has_cur = false;
    }

    /// Force recreation of the DXGI Desktop Duplication session & staging texture
    /// (required after display rotation / resolution change such as landscape <-> portrait).
    pub fn reset_dxgi(&mut self) {
        self.dxgi = None;
        self.dxgi_backoff_frames = 0;
        self.invalidate_prev();
    }

    /// Overlay a crisp software cursor onto `self.cur_frame` when DXGI captured the raw desktop.
    fn overlay_simple_cursor(&mut self, rect: CaptureRect) {
        if !self.draw_cursor {
            return;
        }
        let mut ci = CURSORINFO {
            cbSize: std::mem::size_of::<CURSORINFO>() as u32,
            ..Default::default()
        };
        if unsafe { GetCursorInfo(&mut ci) } == 0 || (ci.flags & CURSOR_SHOWING) == 0 {
            return;
        }
        let rx = ci.ptScreenPos.x - rect.x;
        let ry = ci.ptScreenPos.y - rect.y;
        if rx < 0 || ry < 0 || rx >= i32::from(rect.src_width) || ry >= i32::from(rect.src_height) {
            return;
        }
        let w = usize::from(rect.width);
        let h = usize::from(rect.height);
        let cx = ((rx as usize) * w) / usize::from(rect.src_width).max(1);
        let cy = ((ry as usize) * h) / usize::from(rect.src_height).max(1);

        // Draw a clean 14px arrow pointer with black outline + white fill.
        const ARROW: &[(i32, i32, bool)] = &[
            (0, 0, false),
            (0, 1, false), (1, 1, false),
            (0, 2, false), (1, 2, true), (2, 2, false),
            (0, 3, false), (1, 3, true), (2, 3, true), (3, 3, false),
            (0, 4, false), (1, 4, true), (2, 4, true), (3, 4, true), (4, 4, false),
            (0, 5, false), (1, 5, true), (2, 5, true), (3, 5, true), (4, 5, true), (5, 5, false),
            (0, 6, false), (1, 6, true), (2, 6, true), (3, 6, true), (4, 6, true), (5, 6, true), (6, 6, false),
            (0, 7, false), (1, 7, true), (2, 7, true), (3, 7, true), (4, 7, true), (5, 7, true), (6, 7, true), (7, 7, false),
            (0, 8, false), (1, 8, true), (2, 8, true), (3, 8, true), (4, 8, true), (5, 8, false), (6, 8, false), (7, 8, false), (8, 8, false),
            (0, 9, false), (1, 9, true), (2, 9, true), (3, 9, false), (4, 9, true), (5, 9, false),
            (0, 10, false), (1, 10, true), (2, 10, false), (4, 10, false), (5, 10, true), (6, 10, false),
            (0, 11, false), (1, 11, false), (5, 11, false), (6, 11, true), (7, 11, false),
            (5, 12, false), (6, 12, false), (7, 12, false),
        ];

        for &(dx, dy, white) in ARROW {
            let px = cx as i32 + dx;
            let py = cy as i32 + dy;
            if px >= 0 && py >= 0 && (px as usize) < w && (py as usize) < h {
                let off = (py as usize * w + px as usize) * 4;
                if off + 4 <= self.cur_frame.len() {
                    let v = if white { 255u8 } else { 0u8 };
                    self.cur_frame[off] = v;
                    self.cur_frame[off + 1] = v;
                    self.cur_frame[off + 2] = v;
                    self.cur_frame[off + 3] = 255;
                }
            }
        }
    }

    fn ensure_dxgi(&mut self, rect: CaptureRect) {
        if let Some(ref dx) = self.dxgi {
            if dx.matches_rect(rect) {
                return;
            }
            self.dxgi = None;
        }
        if self.dxgi_backoff_frames > 0 {
            self.dxgi_backoff_frames -= 1;
            return;
        }
        match DxgiState::try_create(rect) {
            Ok(state) => {
                self.dxgi = Some(state);
                self.dxgi_backoff_frames = 0;
            }
            Err(e) => {
                debug!(error = %e, "DXGI Desktop Duplication unavailable; using fast GDI fallback");
                self.dxgi_backoff_frames = 120; // Retry DXGI every ~2 seconds
            }
        }
    }

    /// Captures a full `rect.width x rect.height` BGRA frame for EGFX H.264 encoding.
    /// Uses DXGI Desktop Duplication (`<2 ms`) with automatic GDI fallback.
    pub fn capture_bgra(
        &mut self,
        rect: CaptureRect,
        timeout_ms: u32,
        force_full: bool,
    ) -> Result<CaptureStatus<'_>> {
        self.ensure_dxgi(rect);

        if let Some(mut dx) = self.dxgi.take() {
            match dx.acquire_into(rect, timeout_ms, &mut self.cur_frame) {
                Ok(true) => {
                    self.dxgi = Some(dx);
                    self.has_cur = true;
                    self.overlay_simple_cursor(rect);
                    return Ok(CaptureStatus::Frame(&self.cur_frame));
                }
                Ok(false) => {
                    self.dxgi = Some(dx);
                    if force_full {
                        // First frame or forced redraw when DXGI hasn't seen a new DWM flip yet:
                        // grab one immediate frame via GDI so the client never sees black.
                        if !self.has_cur
                            || self.cur_frame.len()
                                != usize::from(rect.width) * usize::from(rect.height) * 4
                        {
                            self.gdi.capture_into(rect, &mut self.cur_frame)?;
                            self.has_cur = true;
                        }
                        return Ok(CaptureStatus::Frame(&self.cur_frame));
                    }
                    return Ok(CaptureStatus::Unchanged);
                }
                Err(e) => {
                    warn!(error = %e, "DXGI capture error; reinitializing / falling back to GDI");
                    self.dxgi_backoff_frames = 30;
                }
            }
        }

        // GDI fallback path
        self.gdi.capture_into(rect, &mut self.cur_frame)?;
        self.has_cur = true;
        if !force_full && self.has_prev && self.prev_frame == self.cur_frame {
            return Ok(CaptureStatus::Unchanged);
        }
        self.prev_frame.resize(self.cur_frame.len(), 0);
        self.prev_frame.copy_from_slice(&self.cur_frame);
        self.has_prev = true;
        Ok(CaptureStatus::Frame(&self.cur_frame))
    }

    /// Legacy FastPath BitmapUpdate capture path (for clients without EGFX).
    pub fn capture_update(
        &mut self,
        rect: CaptureRect,
        timeout_ms: u32,
        force_full: bool,
    ) -> Result<Option<BitmapUpdate>> {
        let status = self.capture_bgra(rect, timeout_ms, force_full)?;
        let CaptureStatus::Frame(_) = status else {
            return Ok(None);
        };

        let w = usize::from(rect.width);
        let h = usize::from(rect.height);
        let row_bytes = w * 4;
        let total_bytes = row_bytes * h;

        if self.prev_frame.len() != total_bytes {
            self.prev_frame.resize(total_bytes, 0);
            self.has_prev = false;
        }

        if !self.has_prev || force_full {
            self.prev_frame.copy_from_slice(&self.cur_frame);
            self.has_prev = true;
            return Ok(Some(BitmapUpdate {
                x: 0,
                y: 0,
                width: NonZeroU16::new(rect.width).expect("width >= 200"),
                height: NonZeroU16::new(rect.height).expect("height >= 200"),
                format: PixelFormat::BgrX32,
                data: Bytes::copy_from_slice(&self.cur_frame),
                stride: NonZeroUsize::new(row_bytes).expect("stride > 0"),
            }));
        }

        // Tight dirty-rect bounding box diff
        let mut min_y = h;
        let mut max_y = 0usize;
        let mut min_x = w;
        let mut max_x = 0usize;

        for y in 0..h {
            let off = y * row_bytes;
            let cur_row = &self.cur_frame[off..off + row_bytes];
            let prev_row = &self.prev_frame[off..off + row_bytes];
            if cur_row == prev_row {
                continue;
            }
            if y < min_y {
                min_y = y;
            }
            max_y = y;

            let mut x = 0usize;
            while x < min_x {
                let p = x * 4;
                if cur_row[p..p + 4] != prev_row[p..p + 4] {
                    min_x = x;
                    break;
                }
                x += 1;
            }
            let mut rx = w;
            while rx > max_x + 1 {
                rx -= 1;
                let p = rx * 4;
                if cur_row[p..p + 4] != prev_row[p..p + 4] {
                    max_x = rx;
                    break;
                }
            }
        }

        if min_y > max_y {
            return Ok(None);
        }

        let aligned_min_x = min_x & !3;
        let aligned_max_x_excl = ((max_x + 1 + 3) & !3).min(w);
        let dirty_w = aligned_max_x_excl - aligned_min_x;
        let dirty_h = max_y - min_y + 1;
        let dirty_row_bytes = dirty_w * 4;

        let mut out = Vec::with_capacity(dirty_row_bytes * dirty_h);
        for y in min_y..=max_y {
            let src_start = y * row_bytes + aligned_min_x * 4;
            let src_end = src_start + dirty_row_bytes;
            self.prev_frame[src_start..src_end].copy_from_slice(&self.cur_frame[src_start..src_end]);
            out.extend_from_slice(&self.cur_frame[src_start..src_end]);
        }

        Ok(Some(BitmapUpdate {
            x: aligned_min_x as u16,
            y: min_y as u16,
            width: NonZeroU16::new(dirty_w as u16).expect("dirty_w > 0"),
            height: NonZeroU16::new(dirty_h as u16).expect("dirty_h > 0"),
            format: PixelFormat::BgrX32,
            data: Bytes::from(out),
            stride: NonZeroUsize::new(dirty_row_bytes).expect("dirty_row_bytes > 0"),
        }))
    }
}
