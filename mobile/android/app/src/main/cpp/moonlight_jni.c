#include <jni.h>
#include <stdlib.h>
#include <string.h>
#include <android/log.h>
#include "Limelight.h"

#define LOG_TAG "SC.MoonlightJNI"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

static JavaVM *g_jvm = NULL;
static jobject g_callback_global = NULL;
static jmethodID g_mid_setup = NULL;
static jmethodID g_mid_frame = NULL;
static jmethodID g_mid_stage_start = NULL;
static jmethodID g_mid_stage_fail = NULL;
static jmethodID g_mid_conn_started = NULL;
static jmethodID g_mid_conn_terminated = NULL;

static JNIEnv *attach_env(int *did_attach) {
    *did_attach = 0;
    if (!g_jvm) return NULL;
    JNIEnv *env = NULL;
    jint res = (*g_jvm)->GetEnv(g_jvm, (void **)&env, JNI_VERSION_1_6);
    if (res == JNI_EDETACHED) {
        if ((*g_jvm)->AttachCurrentThread(g_jvm, &env, NULL) == 0) {
            *did_attach = 1;
            return env;
        }
        return NULL;
    }
    return (res == JNI_OK) ? env : NULL;
}

static void detach_env(int did_attach) {
    if (did_attach && g_jvm) {
        (*g_jvm)->DetachCurrentThread(g_jvm);
    }
}

static void moonlight_log(const char *format, ...) {
    va_list args;
    va_start(args, format);
    __android_log_vprint(ANDROID_LOG_INFO, LOG_TAG, format, args);
    va_end(args);
}

// ---- Decoder Renderer Callbacks ----
static int dr_setup(int videoFormat, int width, int height, int redrawRate, void *context, int drFlags) {
    (void)context;
    (void)drFlags;
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_setup) return -1;
    int rc = (*env)->CallIntMethod(env, g_callback_global, g_mid_setup,
                                   videoFormat, width, height, redrawRate);
    if ((*env)->ExceptionCheck(env)) {
        (*env)->ExceptionClear(env);
        rc = -1;
    }
    detach_env(did);
    return rc;
}

static void dr_start(void) {}
static void dr_stop(void) {}
static void dr_cleanup(void) {}

static int dr_submit_decode_unit(PDECODE_UNIT du) {
    if (!du || du->fullLength <= 0) return DR_OK;
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_frame) {
        detach_env(did);
        return DR_OK;
    }

    jbyteArray arr = (*env)->NewByteArray(env, du->fullLength);
    if (!arr) {
        detach_env(did);
        return DR_NEED_IDR;
    }

    int offset = 0;
    for (PLENTRY entry = du->bufferList; entry != NULL; entry = entry->next) {
        if (entry->data && entry->length > 0 && offset + entry->length <= du->fullLength) {
            (*env)->SetByteArrayRegion(env, arr, offset, entry->length, (const jbyte *)entry->data);
            offset += entry->length;
        }
    }

    int rc = (*env)->CallIntMethod(env, g_callback_global, g_mid_frame,
                                   arr, du->frameType, (jlong)du->presentationTimeUs);
    (*env)->DeleteLocalRef(env, arr);
    if ((*env)->ExceptionCheck(env)) {
        (*env)->ExceptionClear(env);
        rc = DR_NEED_IDR;
    }
    detach_env(did);
    return rc;
}

// ---- Connection Listener Callbacks ----
static void cl_stage_starting(int stage) {
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_stage_start) {
        detach_env(did);
        return;
    }
    const char *name = LiGetStageName(stage);
    jstring jname = (*env)->NewStringUTF(env, name ? name : "unknown");
    (*env)->CallVoidMethod(env, g_callback_global, g_mid_stage_start, jname);
    (*env)->DeleteLocalRef(env, jname);
    if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
    detach_env(did);
}

static void cl_stage_failed(int stage, int errorCode) {
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_stage_fail) {
        detach_env(did);
        return;
    }
    const char *name = LiGetStageName(stage);
    jstring jname = (*env)->NewStringUTF(env, name ? name : "unknown");
    (*env)->CallVoidMethod(env, g_callback_global, g_mid_stage_fail, jname, errorCode);
    (*env)->DeleteLocalRef(env, jname);
    if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
    detach_env(did);
}

static void cl_connection_started(void) {
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_conn_started) {
        detach_env(did);
        return;
    }
    (*env)->CallVoidMethod(env, g_callback_global, g_mid_conn_started);
    if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
    detach_env(did);
}

static void cl_connection_terminated(int errorCode) {
    int did = 0;
    JNIEnv *env = attach_env(&did);
    if (!env || !g_callback_global || !g_mid_conn_terminated) {
        detach_env(did);
        return;
    }
    (*env)->CallVoidMethod(env, g_callback_global, g_mid_conn_terminated, errorCode);
    if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
    detach_env(did);
}

JNIEXPORT jint JNICALL JNI_OnLoad(JavaVM *vm, void *reserved) {
    (void)reserved;
    g_jvm = vm;
    LiSetLoggingCallback(moonlight_log);
    return JNI_VERSION_1_6;
}

JNIEXPORT jint JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeStartConnection(
    JNIEnv *env, jclass clazz,
    jstring jAddress, jstring jAppVersion, jstring jGfeVersion, jstring jRtspUrl,
    jint width, jint height, jint fps, jint bitrateKbps, jint videoFormat,
    jbyteArray jRiKey, jint riKeyId, jint serverCodecModeSupport,
    jobject callback
) {
    (void)clazz;
    if (g_callback_global) {
        (*env)->DeleteGlobalRef(env, g_callback_global);
        g_callback_global = NULL;
    }
    if (callback) {
        g_callback_global = (*env)->NewGlobalRef(env, callback);
        jclass cbCls = (*env)->GetObjectClass(env, callback);
        g_mid_setup = (*env)->GetMethodID(env, cbCls, "onDecoderSetup", "(IIII)I");
        g_mid_frame = (*env)->GetMethodID(env, cbCls, "onVideoFrame", "([BIJ)I");
        g_mid_stage_start = (*env)->GetMethodID(env, cbCls, "onStageStarting", "(Ljava/lang/String;)V");
        g_mid_stage_fail = (*env)->GetMethodID(env, cbCls, "onStageFailed", "(Ljava/lang/String;I)V");
        g_mid_conn_started = (*env)->GetMethodID(env, cbCls, "onConnectionStarted", "()V");
        g_mid_conn_terminated = (*env)->GetMethodID(env, cbCls, "onConnectionTerminated", "(I)V");
        (*env)->DeleteLocalRef(env, cbCls);
    }

    const char *address = (*env)->GetStringUTFChars(env, jAddress, NULL);
    const char *appVer = (*env)->GetStringUTFChars(env, jAppVersion, NULL);
    const char *gfeVer = (*env)->GetStringUTFChars(env, jGfeVersion, NULL);
    const char *rtspUrl = (*env)->GetStringUTFChars(env, jRtspUrl, NULL);

    SERVER_INFORMATION serverInfo;
    LiInitializeServerInformation(&serverInfo);
    serverInfo.address = address;
    serverInfo.serverInfoAppVersion = appVer;
    serverInfo.serverInfoGfeVersion = gfeVer;
    serverInfo.rtspSessionUrl = rtspUrl;
    serverInfo.serverCodecModeSupport = serverCodecModeSupport;

    STREAM_CONFIGURATION streamCfg;
    LiInitializeStreamConfiguration(&streamCfg);
    streamCfg.width = width;
    streamCfg.height = height;
    streamCfg.fps = fps;
    streamCfg.bitrate = bitrateKbps;
    streamCfg.packetSize = 1024;
    streamCfg.streamingRemotely = STREAM_CFG_LOCAL;
    streamCfg.audioConfiguration = AUDIO_CONFIGURATION_STEREO;
    streamCfg.supportedVideoFormats = videoFormat;
    streamCfg.clientRefreshRateX100 = fps * 100;
    streamCfg.colorSpace = COLORSPACE_REC_709;
    streamCfg.colorRange = COLOR_RANGE_LIMITED;
    streamCfg.encryptionFlags = ENCFLG_NONE;

    if (jRiKey && (*env)->GetArrayLength(env, jRiKey) >= 16) {
        (*env)->GetByteArrayRegion(env, jRiKey, 0, 16, (jbyte *)streamCfg.remoteInputAesKey);
    }
    memset(streamCfg.remoteInputAesIv, 0, sizeof(streamCfg.remoteInputAesIv));
    streamCfg.remoteInputAesIv[0] = (char)((riKeyId >> 24) & 0xFF);
    streamCfg.remoteInputAesIv[1] = (char)((riKeyId >> 16) & 0xFF);
    streamCfg.remoteInputAesIv[2] = (char)((riKeyId >> 8) & 0xFF);
    streamCfg.remoteInputAesIv[3] = (char)(riKeyId & 0xFF);

    CONNECTION_LISTENER_CALLBACKS clCallbacks;
    LiInitializeConnectionCallbacks(&clCallbacks);
    clCallbacks.stageStarting = cl_stage_starting;
    clCallbacks.stageFailed = cl_stage_failed;
    clCallbacks.connectionStarted = cl_connection_started;
    clCallbacks.connectionTerminated = cl_connection_terminated;

    DECODER_RENDERER_CALLBACKS drCallbacks;
    LiInitializeVideoCallbacks(&drCallbacks);
    drCallbacks.setup = dr_setup;
    drCallbacks.start = dr_start;
    drCallbacks.stop = dr_stop;
    drCallbacks.cleanup = dr_cleanup;
    drCallbacks.submitDecodeUnit = dr_submit_decode_unit;
    drCallbacks.capabilities = CAPABILITY_DIRECT_SUBMIT;

    LOGI("LiStartConnection -> %s %dx%d@%dfps %dkbps", address, width, height, fps, bitrateKbps);
    int rc = LiStartConnection(&serverInfo, &streamCfg, &clCallbacks, &drCallbacks,
                               NULL, NULL, 0, NULL, 0);

    (*env)->ReleaseStringUTFChars(env, jAddress, address);
    (*env)->ReleaseStringUTFChars(env, jAppVersion, appVer);
    (*env)->ReleaseStringUTFChars(env, jGfeVersion, gfeVer);
    (*env)->ReleaseStringUTFChars(env, jRtspUrl, rtspUrl);
    return rc;
}

JNIEXPORT void JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeStopConnection(JNIEnv *env, jclass clazz) {
    (void)clazz;
    LiStopConnection();
    if (g_callback_global) {
        (*env)->DeleteGlobalRef(env, g_callback_global);
        g_callback_global = NULL;
    }
}

JNIEXPORT jint JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeSendMousePosition(
    JNIEnv *env, jclass clazz, jshort x, jshort y, jshort refW, jshort refH) {
    (void)env; (void)clazz;
    return LiSendMousePositionEvent(x, y, refW, refH);
}

JNIEXPORT jint JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeSendMouseButton(
    JNIEnv *env, jclass clazz, jbyte action, jint button) {
    (void)env; (void)clazz;
    return LiSendMouseButtonEvent((char)action, button);
}

JNIEXPORT jint JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeSendKeyboardEvent(
    JNIEnv *env, jclass clazz, jshort keyCode, jbyte action, jbyte modifiers) {
    (void)env; (void)clazz;
    return LiSendKeyboardEvent(keyCode, (char)action, (char)modifiers);
}

JNIEXPORT jint JNICALL
Java_com_screenconnect_client_MoonlightNativeBridge_nativeSendScroll(
    JNIEnv *env, jclass clazz, jbyte clicks) {
    (void)env; (void)clazz;
    return LiSendScrollEvent((signed char)clicks);
}
