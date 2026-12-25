use std::ffi::c_void;
use std::num::{NonZeroU16, NonZeroUsize};
use std::ptr;

use anyhow::{Result, bail};
use bytes::Bytes;
use ironrdp_server::{BitmapUpdate, PixelFormat};
use tracing::warn;
use windows_sys::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BitBlt, CAPTUREBLT, CreateCompatibleDC, CreateDIBSection,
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
    pub x: i32,
    pub y: i32,
    pub width: u16,
    pub height: u16,
    pub generation: u64,
}

impl CaptureRect {
    pub fn clamped(x: i32, y: i32, width: u32, height: u32, generation: u64) -> Self {
        let w = (width.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION))) as u16;
        let h = (height.clamp(u32::from(MIN_RDP_DIMENSION), u32::from(MAX_RDP_DIMENSION))) as u16;
        Self {
            x,
            y,
            width: w,
            height: h,
            generation,
        }
    }
}

/// Enable Per-Monitor DPI Awareness V2 so all Win32 screen coordinates, GDI BitBlt,
/// and SendInput calls operate in true physical pixels.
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

/// Reusable Win32 GDI BitBlt capturer with top-down 32bpp BGRA DIBSection and
/// fast dirty-rectangle diffing.
pub struct GdiCapturer {
    screen_dc: HDC,
    mem_dc: HDC,
    bitmap: HBITMAP,
    old_obj: HGDIOBJ,
    bits_ptr: *mut u8,
    width: u16,
    height: u16,
    prev_frame: Vec<u8>,
    has_prev: bool,
    draw_cursor: bool,
}

// Safety: GdiCapturer owns its Win32 GDI handles exclusively and is only mutated
// from one owner at a time (sequentially in `next_update`).
unsafe impl Send for GdiCapturer {}

impl GdiCapturer {
    pub fn new(draw_cursor: bool) -> Result<Self> {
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
            prev_frame: Vec::new(),
            has_prev: false,
            draw_cursor,
        })
    }

    pub fn invalidate_prev(&mut self) {
        self.has_prev = false;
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
            self.has_prev = false;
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
                // Negative height specifies a top-down DIB starting at row 0.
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
        self.prev_frame
            .resize(usize::from(width) * usize::from(height) * 4, 0);
        self.has_prev = false;

        Ok(())
    }

    fn composite_cursor(&self, rect: CaptureRect) {
        let mut ci = CURSORINFO {
            cbSize: std::mem::size_of::<CURSORINFO>() as u32,
            ..Default::default()
        };

        let ok = unsafe { GetCursorInfo(&mut ci) };
        if ok == 0 || (ci.flags & CURSOR_SHOWING) == 0 || ci.hCursor.is_null() {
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

        // Skip drawing if cursor is completely outside the capture rectangle (with generous margin).
        let w = i32::from(rect.width);
        let h = i32::from(rect.height);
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

    /// Captures `rect` and returns:
    /// - `Ok(None)` if the pixels are identical to the previous captured frame (and `!force_full`)
    /// - `Ok(Some(BitmapUpdate))` containing either the full frame (first frame / `force_full`)
    ///   or the tight changed sub-rectangle.
    pub fn capture_update(
        &mut self,
        rect: CaptureRect,
        force_full: bool,
    ) -> Result<Option<BitmapUpdate>> {
        self.ensure_dib(rect.width, rect.height)?;

        let w = usize::from(rect.width);
        let h = usize::from(rect.height);
        let row_bytes = w * 4;
        let total_bytes = row_bytes * h;

        let ok = unsafe {
            BitBlt(
                self.mem_dc,
                0,
                0,
                i32::from(rect.width),
                i32::from(rect.height),
                self.screen_dc,
                rect.x,
                rect.y,
                SRCCOPY | CAPTUREBLT,
            )
        };
        if ok == 0 {
            bail!("BitBlt({}, {}, {}x{}) failed", rect.x, rect.y, rect.width, rect.height);
        }

        if self.draw_cursor {
            self.composite_cursor(rect);
        }

        let cur = unsafe { std::slice::from_raw_parts(self.bits_ptr, total_bytes) };

        if !self.has_prev || force_full {
            self.prev_frame.copy_from_slice(cur);
            self.has_prev = true;

            let width = NonZeroU16::new(rect.width).expect("width >= 200");
            let height = NonZeroU16::new(rect.height).expect("height >= 200");
            let stride = NonZeroUsize::new(row_bytes).expect("stride > 0");

            return Ok(Some(BitmapUpdate {
                x: 0,
                y: 0,
                width,
                height,
                format: PixelFormat::BgrX32,
                data: Bytes::copy_from_slice(cur),
                stride,
            }));
        }

        // Fast row-level diff to find tight dirty bounding box.
        let mut min_y = h;
        let mut max_y = 0usize;
        let mut min_x = w;
        let mut max_x = 0usize;

        for y in 0..h {
            let off = y * row_bytes;
            let cur_row = &cur[off..off + row_bytes];
            let prev_row = &self.prev_frame[off..off + row_bytes];
            if cur_row == prev_row {
                continue;
            }

            if y < min_y {
                min_y = y;
            }
            max_y = y;

            // Find first differing pixel from the left (if it can shrink min_x).
            let mut x = 0usize;
            while x < min_x {
                let p = x * 4;
                if cur_row[p..p + 4] != prev_row[p..p + 4] {
                    min_x = x;
                    break;
                }
                x += 1;
            }

            // Find last differing pixel from the right (if it can grow max_x).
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

        // Align horizontal bounds to 4-pixel boundaries (preferred by RDP bitmap codecs).
        let aligned_min_x = min_x & !3;
        let aligned_max_x_excl = ((max_x + 1 + 3) & !3).min(w);
        let dirty_w = aligned_max_x_excl - aligned_min_x;
        let dirty_h = max_y - min_y + 1;
        let dirty_row_bytes = dirty_w * 4;

        let mut out = Vec::with_capacity(dirty_row_bytes * dirty_h);
        for y in min_y..=max_y {
            let src_start = y * row_bytes + aligned_min_x * 4;
            let src_end = src_start + dirty_row_bytes;
            self.prev_frame[src_start..src_end].copy_from_slice(&cur[src_start..src_end]);
            out.extend_from_slice(&cur[src_start..src_end]);
        }

        let width = NonZeroU16::new(dirty_w as u16).expect("dirty_w > 0");
        let height = NonZeroU16::new(dirty_h as u16).expect("dirty_h > 0");
        let stride = NonZeroUsize::new(dirty_row_bytes).expect("dirty_row_bytes > 0");

        Ok(Some(BitmapUpdate {
            x: aligned_min_x as u16,
            y: min_y as u16,
            width,
            height,
            format: PixelFormat::BgrX32,
            data: Bytes::from(out),
            stride,
        }))
    }
}

impl Drop for GdiCapturer {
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
