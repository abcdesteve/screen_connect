use std::ffi::c_void;
use std::ptr::NonNull;

use jni::sys::{JNIEnv, jobject};

/// `AHARDWAREBUFFER_FORMAT_R8G8B8A8_UNORM` / `WINDOW_FORMAT_RGBA_8888`.
pub const WINDOW_FORMAT_RGBA_8888: i32 = 1;

#[repr(C)]
pub struct ANativeWindow {
    _private: [u8; 0],
}

#[repr(C)]
pub struct ARect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

#[repr(C)]
pub struct ANativeWindowBuffer {
    pub width: i32,
    pub height: i32,
    pub stride: i32,
    pub format: i32,
    pub bits: *mut c_void,
    pub reserved: [u32; 6],
}

#[cfg(target_os = "android")]
#[link(name = "android")]
unsafe extern "C" {
    fn ANativeWindow_fromSurface(env: *mut JNIEnv, surface: jobject) -> *mut ANativeWindow;
    fn ANativeWindow_release(window: *mut ANativeWindow);
    fn ANativeWindow_setBuffersGeometry(
        window: *mut ANativeWindow,
        width: i32,
        height: i32,
        format: i32,
    ) -> i32;
    fn ANativeWindow_lock(
        window: *mut ANativeWindow,
        out_buffer: *mut ANativeWindowBuffer,
        in_out_dirty_bounds: *mut ARect,
    ) -> i32;
    fn ANativeWindow_unlockAndPost(window: *mut ANativeWindow) -> i32;
}

/// Safe RAII wrapper around an Android `ANativeWindow*` acquired from a Java `Surface`.
pub struct NativeWindow {
    ptr: NonNull<ANativeWindow>,
    configured_width: i32,
    configured_height: i32,
}

// ANativeWindow is thread-safe for reference counting and single-producer rendering.
// We only ever move ownership of this wrapper to the dedicated session thread.
unsafe impl Send for NativeWindow {}

impl NativeWindow {
    /// Acquires an `ANativeWindow*` from a JNI `android.view.Surface` object.
    ///
    /// # Safety
    /// `env` and `surface` must be valid JNI pointers on the calling thread.
    pub unsafe fn from_surface(env: *mut JNIEnv, surface: jobject) -> Option<Self> {
        #[cfg(target_os = "android")]
        {
            let raw = unsafe { ANativeWindow_fromSurface(env, surface) };
            NonNull::new(raw).map(|ptr| Self {
                ptr,
                configured_width: 0,
                configured_height: 0,
            })
        }
        #[cfg(not(target_os = "android"))]
        {
            let _ = (env, surface);
            None
        }
    }

    pub fn as_ptr(&self) -> *mut ANativeWindow {
        self.ptr.as_ptr()
    }

    pub fn set_buffers_geometry(&mut self, width: i32, height: i32) -> Result<(), i32> {
        let w = width.max(1);
        let h = height.max(1);
        if self.configured_width == w && self.configured_height == h {
            return Ok(());
        }
        #[cfg(target_os = "android")]
        {
            let rc = unsafe {
                ANativeWindow_setBuffersGeometry(
                    self.ptr.as_ptr(),
                    w,
                    h,
                    WINDOW_FORMAT_RGBA_8888,
                )
            };
            if rc != 0 {
                return Err(rc);
            }
        }
        self.configured_width = w;
        self.configured_height = h;
        Ok(())
    }

    /// Blits a tightly packed RGBA8888 framebuffer (`width * height * 4` bytes) onto the Surface.
    pub fn blit_rgba(&mut self, src: &[u8], width: u16, height: u16) -> Result<(), i32> {
        let w = i32::from(width);
        let h = i32::from(height);
        if w <= 0 || h <= 0 {
            return Ok(());
        }
        let src_row_bytes = usize::from(width) * 4;
        let expected_len = src_row_bytes * usize::from(height);
        if src.len() < expected_len {
            return Err(-22); // EINVAL
        }

        if self.configured_width != w || self.configured_height != h {
            self.set_buffers_geometry(w, h)?;
        }

        #[cfg(target_os = "android")]
        {
            let mut buffer = ANativeWindowBuffer {
                width: 0,
                height: 0,
                stride: 0,
                format: 0,
                bits: std::ptr::null_mut(),
                reserved: [0; 6],
            };

            let lock_rc = unsafe {
                ANativeWindow_lock(self.ptr.as_ptr(), &mut buffer, std::ptr::null_mut())
            };
            if lock_rc != 0 {
                return Err(lock_rc);
            }

            if !buffer.bits.is_null() && buffer.width > 0 && buffer.height > 0 && buffer.stride > 0
            {
                let copy_w = (w.min(buffer.width) as usize).min(buffer.stride as usize);
                let copy_h = h.min(buffer.height) as usize;
                let copy_row_bytes = copy_w * 4;
                let dst_stride_bytes = (buffer.stride as usize) * 4;
                let dst_base = buffer.bits as *mut u8;

                unsafe {
                    if copy_row_bytes == src_row_bytes && copy_row_bytes == dst_stride_bytes {
                        std::ptr::copy_nonoverlapping(
                            src.as_ptr(),
                            dst_base,
                            copy_row_bytes * copy_h,
                        );
                    } else {
                        for y in 0..copy_h {
                            let src_ptr = src.as_ptr().add(y * src_row_bytes);
                            let dst_ptr = dst_base.add(y * dst_stride_bytes);
                            std::ptr::copy_nonoverlapping(src_ptr, dst_ptr, copy_row_bytes);
                        }
                    }
                }
            }

            let post_rc = unsafe { ANativeWindow_unlockAndPost(self.ptr.as_ptr()) };
            if post_rc != 0 {
                return Err(post_rc);
            }
        }

        Ok(())
    }
}

impl Drop for NativeWindow {
    fn drop(&mut self) {
        #[cfg(target_os = "android")]
        unsafe {
            ANativeWindow_release(self.ptr.as_ptr());
        }
    }
}
