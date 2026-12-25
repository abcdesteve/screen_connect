use std::ffi::CString;

#[cfg(target_os = "android")]
const ANDROID_LOG_DEBUG: i32 = 3;
#[cfg(target_os = "android")]
const ANDROID_LOG_INFO: i32 = 4;
#[cfg(target_os = "android")]
const ANDROID_LOG_WARN: i32 = 5;
#[cfg(target_os = "android")]
const ANDROID_LOG_ERROR: i32 = 6;

#[cfg(target_os = "android")]
#[link(name = "log")]
unsafe extern "C" {
    fn __android_log_write(
        prio: i32,
        tag: *const std::ffi::c_char,
        text: *const std::ffi::c_char,
    ) -> i32;
}

#[cfg(target_os = "android")]
fn write_log(prio: i32, msg: &str) {
    let tag = c"SC.RdpNative";
    let clean = msg.replace('\0', " ");
    if let Ok(c_msg) = CString::new(clean) {
        unsafe {
            __android_log_write(prio, tag.as_ptr(), c_msg.as_ptr());
        }
    }
}

#[cfg(not(target_os = "android"))]
fn write_log(prio: i32, msg: &str) {
    let _ = CString::new(msg);
    eprintln!("[SC.RdpNative/{prio}] {msg}");
}

#[allow(dead_code)]
pub fn debug(msg: impl AsRef<str>) {
    #[cfg(target_os = "android")]
    write_log(ANDROID_LOG_DEBUG, msg.as_ref());
    #[cfg(not(target_os = "android"))]
    write_log(3, msg.as_ref());
}

pub fn info(msg: impl AsRef<str>) {
    #[cfg(target_os = "android")]
    write_log(ANDROID_LOG_INFO, msg.as_ref());
    #[cfg(not(target_os = "android"))]
    write_log(4, msg.as_ref());
}

pub fn warn(msg: impl AsRef<str>) {
    #[cfg(target_os = "android")]
    write_log(ANDROID_LOG_WARN, msg.as_ref());
    #[cfg(not(target_os = "android"))]
    write_log(5, msg.as_ref());
}

pub fn error(msg: impl AsRef<str>) {
    #[cfg(target_os = "android")]
    write_log(ANDROID_LOG_ERROR, msg.as_ref());
    #[cfg(not(target_os = "android"))]
    write_log(6, msg.as_ref());
}
