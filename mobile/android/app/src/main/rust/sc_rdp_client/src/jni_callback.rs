use std::sync::Arc;

use jni::objects::{GlobalRef, JValue};
use jni::JavaVM;

use crate::log;

/// Thread-safe bridge for invoking methods on `com.screenconnect.client.RdpCallback`.
#[derive(Clone)]
pub struct JniCallback {
    vm: Arc<JavaVM>,
    callback: Arc<GlobalRef>,
}

impl JniCallback {
    pub fn new(vm: JavaVM, callback: GlobalRef) -> Self {
        Self {
            vm: Arc::new(vm),
            callback: Arc::new(callback),
        }
    }

    pub fn on_connected(&self, width: i32, height: i32) {
        let Ok(mut env) = self.vm.attach_current_thread() else {
            log::error("on_connected: failed to attach thread to JVM");
            return;
        };
        let res = env.call_method(
            self.callback.as_obj(),
            "onConnected",
            "(II)V",
            &[JValue::Int(width), JValue::Int(height)],
        );
        if let Err(e) = res {
            log::warn(format!("onConnected JNI call failed: {e}"));
        }
        clear_exception(&mut env);
    }

    pub fn on_frame_rendered(&self, width: i32, height: i32, fps: i32) {
        let Ok(mut env) = self.vm.attach_current_thread() else {
            return;
        };
        let res = env.call_method(
            self.callback.as_obj(),
            "onFrameRendered",
            "(III)V",
            &[JValue::Int(width), JValue::Int(height), JValue::Int(fps)],
        );
        if let Err(e) = res {
            log::warn(format!("onFrameRendered JNI call failed: {e}"));
        }
        clear_exception(&mut env);
    }

    pub fn on_error(&self, message: &str) {
        let Ok(mut env) = self.vm.attach_current_thread() else {
            log::error(format!("on_error (unattached): {message}"));
            return;
        };
        if let Ok(jmsg) = env.new_string(message) {
            let res = env.call_method(
                self.callback.as_obj(),
                "onError",
                "(Ljava/lang/String;)V",
                &[JValue::Object(&jmsg)],
            );
            if let Err(e) = res {
                log::warn(format!("onError JNI call failed: {e}"));
            }
        }
        clear_exception(&mut env);
    }

    pub fn on_disconnected(&self, reason: &str) {
        let Ok(mut env) = self.vm.attach_current_thread() else {
            log::info(format!("on_disconnected (unattached): {reason}"));
            return;
        };
        if let Ok(jreason) = env.new_string(reason) {
            let res = env.call_method(
                self.callback.as_obj(),
                "onDisconnected",
                "(Ljava/lang/String;)V",
                &[JValue::Object(&jreason)],
            );
            if let Err(e) = res {
                log::warn(format!("onDisconnected JNI call failed: {e}"));
            }
        }
        clear_exception(&mut env);
    }
}

fn clear_exception(env: &mut jni::JNIEnv<'_>) {
    if env.exception_check().unwrap_or(false) {
        let _ = env.exception_clear();
    }
}
