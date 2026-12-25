mod egfx_client;
mod jni_callback;
mod log;
mod media_codec;
mod native_window;
mod session;
mod tls;

use std::thread::JoinHandle;

use jni::JNIEnv;
use jni::objects::{JClass, JObject, JString};
use jni::sys::{jboolean, jint, jlong};
use tokio::sync::{mpsc, oneshot};

use crate::jni_callback::JniCallback;
use crate::native_window::NativeWindow;
use crate::session::{SessionCommand, SessionParams};

struct RdpSessionHandle {
    cmd_tx: mpsc::UnboundedSender<SessionCommand>,
    shutdown_tx: Option<oneshot::Sender<()>>,
    worker_thread: Option<JoinHandle<()>>,
}

fn jstring_to_rust(env: &mut JNIEnv<'_>, s: JString<'_>) -> String {
    if s.is_null() {
        return String::new();
    }
    env.get_string(&s)
        .map(|js| js.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// `com.screenconnect.client.RdpNativeBridge.nativeStart`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_screenconnect_client_RdpNativeBridge_nativeStart(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    host: JString<'_>,
    port: jint,
    username: JString<'_>,
    password: JString<'_>,
    width: jint,
    height: jint,
    surface: JObject<'_>,
    callback: JObject<'_>,
) -> jlong {
    let host_str = jstring_to_rust(&mut env, host);
    let user_str = jstring_to_rust(&mut env, username);
    let pass_str = jstring_to_rust(&mut env, password);

    if host_str.is_empty() || port <= 0 || port > 65535 {
        log::error(format!("nativeStart: invalid host/port ({host_str}:{port})"));
        return 0;
    }
    if surface.is_null() || callback.is_null() {
        log::error("nativeStart: surface or callback is null");
        return 0;
    }

    let vm = match env.get_java_vm() {
        Ok(vm) => vm,
        Err(e) => {
            log::error(format!("nativeStart: get_java_vm failed: {e}"));
            return 0;
        }
    };

    let callback_ref = match env.new_global_ref(callback) {
        Ok(r) => r,
        Err(e) => {
            log::error(format!("nativeStart: new_global_ref(callback) failed: {e}"));
            return 0;
        }
    };

    let window = match unsafe { NativeWindow::from_surface(env.get_raw(), surface.as_raw()) } {
        Some(w) => w,
        None => {
            log::error("nativeStart: ANativeWindow_fromSurface returned null");
            return 0;
        }
    };

    let clamped_w = width.clamp(320, 8192) as u16;
    let clamped_h = height.clamp(240, 8192) as u16;

    let params = SessionParams {
        host: host_str,
        port: port as u16,
        username: user_str,
        password: pass_str,
        width: clamped_w,
        height: clamped_h,
    };

    let jni_cb = JniCallback::new(vm, callback_ref);
    let (cmd_tx, cmd_rx) = mpsc::unbounded_channel();
    let (shutdown_tx, shutdown_rx) = oneshot::channel();

    let worker = std::thread::Builder::new()
        .name("sc-rdp-session".to_owned())
        .spawn(move || {
            let rt = match tokio::runtime::Builder::new_multi_thread()
                .worker_threads(2)
                .enable_all()
                .build()
            {
                Ok(rt) => rt,
                Err(e) => {
                    let msg = format!("Failed to create Tokio runtime: {e}");
                    log::error(&msg);
                    jni_cb.on_error(&msg);
                    jni_cb.on_disconnected(&msg);
                    return;
                }
            };

            rt.block_on(session::run_session(params, window, jni_cb, cmd_rx, shutdown_rx));
        });

    let worker_thread = match worker {
        Ok(t) => t,
        Err(e) => {
            log::error(format!("nativeStart: failed to spawn session thread: {e}"));
            return 0;
        }
    };

    let handle = Box::new(RdpSessionHandle {
        cmd_tx,
        shutdown_tx: Some(shutdown_tx),
        worker_thread: Some(worker_thread),
    });

    let raw = Box::into_raw(handle) as jlong;
    log::info(format!("nativeStart: created session handle 0x{raw:x}"));
    raw
}

/// `com.screenconnect.client.RdpNativeBridge.nativeResize`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_screenconnect_client_RdpNativeBridge_nativeResize(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
    handle: jlong,
    width: jint,
    height: jint,
) {
    if handle == 0 {
        return;
    }
    let session = unsafe { &*(handle as *const RdpSessionHandle) };
    let w = width.clamp(200, 8192) as u16;
    let h = height.clamp(200, 8192) as u16;
    let _ = session.cmd_tx.send(SessionCommand::Resize { width: w, height: h });
}

/// `com.screenconnect.client.RdpNativeBridge.nativeSendMouse`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_screenconnect_client_RdpNativeBridge_nativeSendMouse(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
    handle: jlong,
    x: jint,
    y: jint,
    flags: jint,
) {
    if handle == 0 {
        return;
    }
    let session = unsafe { &*(handle as *const RdpSessionHandle) };
    let _ = session.cmd_tx.send(SessionCommand::Mouse { x, y, flags });
}

/// `com.screenconnect.client.RdpNativeBridge.nativeSendKey`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_screenconnect_client_RdpNativeBridge_nativeSendKey(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
    handle: jlong,
    scancode: jint,
    down: jboolean,
) {
    if handle == 0 {
        return;
    }
    let session = unsafe { &*(handle as *const RdpSessionHandle) };
    let _ = session.cmd_tx.send(SessionCommand::Key {
        scancode,
        down: down != 0,
    });
}

/// `com.screenconnect.client.RdpNativeBridge.nativeStop`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_screenconnect_client_RdpNativeBridge_nativeStop(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
    handle: jlong,
) {
    if handle == 0 {
        return;
    }
    log::info(format!("nativeStop: stopping session handle 0x{handle:x}"));
    let mut session = unsafe { Box::from_raw(handle as *mut RdpSessionHandle) };
    if let Some(tx) = session.shutdown_tx.take() {
        let _ = tx.send(());
    }
    if let Some(worker) = session.worker_thread.take() {
        let _ = worker.join();
    }
    // `session` (and all resources owned by the worker, including `NativeWindow`
    // and the JNI `GlobalRef`) are now completely dropped and released.
    log::info(format!("nativeStop: session handle 0x{handle:x} released"));
}
