package com.screenconnect.client

import android.util.Log
import android.view.Surface
import io.flutter.view.TextureRegistry
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Native JNI bridge to the Rust IronRDP client (`libsc_rdp_client.so`),
 * implementing genuine Microsoft RDP protocol (X.224 / MCS / TLS / FastPath
 * graphics + input) rendering directly onto an Android SurfaceTexture owned
 * by Flutter's TextureRegistry.
 */
object RdpNativeBridge {
    private const val TAG = "SC.RdpNative"
    @Volatile var loaded: Boolean = false
        private set

    init {
        try {
            System.loadLibrary("sc_rdp_client")
            loaded = true
            Log.i(TAG, "libsc_rdp_client.so loaded successfully")
        } catch (e: UnsatisfiedLinkError) {
            loaded = false
            Log.e(TAG, "libsc_rdp_client.so load failed: ${e.message}")
        }
    }

    @JvmStatic external fun nativeStart(
        host: String,
        port: Int,
        username: String,
        password: String,
        width: Int,
        height: Int,
        surface: Surface,
        callback: RdpCallback,
    ): Long

    @JvmStatic external fun nativeResize(handle: Long, width: Int, height: Int)
    @JvmStatic external fun nativeSendMouse(handle: Long, x: Int, y: Int, flags: Int)
    @JvmStatic external fun nativeSendKey(handle: Long, scancode: Int, down: Boolean)
    @JvmStatic external fun nativeStop(handle: Long)
}

interface RdpCallback {
    fun onConnected(width: Int, height: Int)
    fun onFrameRendered(width: Int, height: Int, fps: Int)
    fun onError(message: String)
    fun onDisconnected(reason: String)
}

class RdpStreamEngine(
    private val textureRegistry: TextureRegistry,
    private val onEvent: (Map<String, Any>) -> Unit,
) {
    companion object {
        private const val TAG = "SC.RdpEngine"
    }
    private var textureEntry: TextureRegistry.SurfaceTextureEntry? = null
    private var surface: Surface? = null
    @Volatile private var handle: Long = 0L
    private val running = AtomicBoolean(false)
    @Volatile var width: Int = 1920
        private set
    @Volatile var height: Int = 1080
        private set

    val textureId: Long
        get() = textureEntry?.id() ?: -1L

    fun start(
        host: String,
        port: Int,
        username: String,
        password: String,
        w: Int,
        h: Int,
    ): Long {
        stop()
        if (!RdpNativeBridge.loaded) {
            onEvent(mapOf("type" to "error", "protocol" to "rdp", "msg" to "libsc_rdp_client.so 未加载"))
            return -1L
        }
        width = w.coerceAtLeast(320)
        height = h.coerceAtLeast(240)
        val entry = textureRegistry.createSurfaceTexture()
        entry.surfaceTexture().setDefaultBufferSize(width, height)
        val surf = Surface(entry.surfaceTexture())
        textureEntry = entry
        surface = surf
        running.set(true)

        Log.i(TAG, "Starting RDP stream -> $host:$port (${width}x$height)")
        handle = RdpNativeBridge.nativeStart(
            host,
            port,
            username,
            password,
            width,
            height,
            surf,
            object : RdpCallback {
                override fun onConnected(width: Int, height: Int) {
                    this@RdpStreamEngine.width = width
                    this@RdpStreamEngine.height = height
                    // Do NOT call surfaceTexture.setDefaultBufferSize() while AMediaCodec
                    // actively owns the Surface — MediaCodec manages buffer geometry via
                    // SPS/PPS reconfiguration; mutating default buffer size mid-stream on
                    // Android 15-17 can stall/blackout the SurfaceTexture consumer!
                    NativeLogBridge.info("RDP", "EGFX 画布尺寸更新", "${width}x$height")
                    onEvent(mapOf("type" to "connected", "protocol" to "rdp", "w" to width, "h" to height))
                }

                override fun onFrameRendered(width: Int, height: Int, fps: Int) {
                    if (width != this@RdpStreamEngine.width || height != this@RdpStreamEngine.height) {
                        this@RdpStreamEngine.width = width
                        this@RdpStreamEngine.height = height
                        NativeLogBridge.info("RDP", "解码帧尺寸变化", "${width}x$height fps=$fps")
                    }
                    onEvent(mapOf("type" to "stats", "protocol" to "rdp", "fps" to fps, "w" to width, "h" to height))
                }

                override fun onError(message: String) {
                    Log.e(TAG, "RDP error: $message")
                    NativeLogBridge.error("RDP", "RDP 串流错误", message)
                    onEvent(mapOf("type" to "error", "protocol" to "rdp", "msg" to message))
                }

                override fun onDisconnected(reason: String) {
                    Log.i(TAG, "RDP disconnected: $reason")
                    NativeLogBridge.warn("RDP", "RDP 断开", reason)
                    onEvent(mapOf("type" to "disconnected", "protocol" to "rdp", "reason" to reason))
                }
            },
        )
        if (handle == 0L) {
            stop()
            return -1L
        }
        return entry.id()
    }

    fun resize(w: Int, h: Int) {
        if (!running.get() || handle == 0L) return
        width = w.coerceAtLeast(320)
        height = h.coerceAtLeast(240)
        textureEntry?.surfaceTexture()?.setDefaultBufferSize(width, height)
        RdpNativeBridge.nativeResize(handle, width, height)
    }

    fun sendMouse(x: Int, y: Int, flags: Int) {
        val h = handle
        if (running.get() && h != 0L) {
            RdpNativeBridge.nativeSendMouse(h, x, y, flags)
        }
    }

    fun sendKey(scancode: Int, down: Boolean) {
        val h = handle
        if (running.get() && h != 0L) {
            RdpNativeBridge.nativeSendKey(h, scancode, down)
        }
    }

    fun stop() {
        running.set(false)
        val h = handle
        handle = 0L
        if (h != 0L && RdpNativeBridge.loaded) {
            runCatching { RdpNativeBridge.nativeStop(h) }
        }
        runCatching { surface?.release() }
        surface = null
        runCatching { textureEntry?.release() }
        textureEntry = null
    }
}
