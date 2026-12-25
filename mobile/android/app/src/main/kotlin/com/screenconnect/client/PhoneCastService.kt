package com.screenconnect.client

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.max
import kotlin.math.min

/**
 * Foreground Service powering Android Native Phone Mirror (`MediaProjection`).
 *
 * On Android 14+ (API 34+), `MediaProjectionManager.createScreenCaptureIntent`
 * with `MediaProjectionConfig.createConfigForUserChoice()` presents the native
 * system chooser supporting BOTH:
 *   - "共享单个应用" (Share a single app — captures only that app's window!)
 *   - "共享整个屏幕" (Share entire screen — wireless, zero ADB required!)
 *
 * Dynamically adapts to single-app window resizes & rotations via
 * `MediaProjection.Callback.onCapturedContentResize(w, h)` and streams hardware
 * H.264 Annex-B frames framed with 20-byte `SSP1` (0x53535031) headers.
 */
class PhoneCastService : Service() {

    companion object {
        private const val TAG = "SC.PhoneCast"
        private const val CHANNEL_ID = "screenconnect_phone_cast"
        private const val NOTIF_ID = 1002
        private const val MAGIC_SSP1 = 0x53535031 // "SSP1" little-endian
        private const val EXTRA_RESULT_CODE = "result_code"
        private const val EXTRA_RESULT_DATA = "result_data"
        private const val EXTRA_BITRATE_MBPS = "bitrate_mbps"
        private const val EXTRA_MAX_FPS = "max_fps"
        private const val EXTRA_MAX_SIZE = "max_size"

        @Volatile var isRunning: Boolean = false
            private set

        @Volatile var frameListener: ((ByteArray) -> Unit)? = null
        @Volatile var stateListener: ((Map<String, Any>) -> Unit)? = null

        fun start(
            context: Context,
            resultCode: Int,
            data: Intent,
            bitrateMbps: Int = 8,
            maxFps: Int = 60,
            maxSize: Int = 1920,
        ) {
            val intent = Intent(context, PhoneCastService::class.java).apply {
                putExtra(EXTRA_RESULT_CODE, resultCode)
                putExtra(EXTRA_RESULT_DATA, data)
                putExtra(EXTRA_BITRATE_MBPS, bitrateMbps)
                putExtra(EXTRA_MAX_FPS, maxFps)
                putExtra(EXTRA_MAX_SIZE, maxSize)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stop(context: Context) {
            runCatching { context.stopService(Intent(context, PhoneCastService::class.java)) }
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var codec: MediaCodec? = null
    private var inputSurface: Surface? = null
    private var drainThread: Thread? = null
    private val encoding = AtomicBoolean(false)

    private var bitrateMbps: Int = 8
    private var maxFps: Int = 60
    private var maxSize: Int = 1920
    private var curWidth: Int = 0
    private var curHeight: Int = 0
    private var configSpsPps: ByteArray? = null

    private val projectionCallback = object : MediaProjection.Callback() {
        override fun onStop() {
            Log.i(TAG, "MediaProjection stopped by system/user")
            emitState(mapOf("state" to "stopped", "reason" to "projection_stopped"))
            stopSelf()
        }

        override fun onCapturedContentResize(width: Int, height: Int) {
            if (width <= 0 || height <= 0) return
            val (tw, th) = fitDimensions(width, height, maxSize)
            if (tw != curWidth || th != curHeight) {
                Log.i(TAG, "Captured content resized: ${width}x$height -> encode ${tw}x$th")
                mainHandler.post { reconfigureEncoder(tw, th) }
            }
        }

        override fun onCapturedContentVisibilityChanged(isVisible: Boolean) {
            Log.d(TAG, "Captured content visibility changed: $isVisible")
            emitState(mapOf("state" to "visibility", "visible" to isVisible))
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundNotification()
        if (intent == null) {
            stopSelf()
            return START_NOT_STICKY
        }

        val resultCode = intent.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED)
        @Suppress("DEPRECATION")
        val data: Intent? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            intent.getParcelableExtra(EXTRA_RESULT_DATA)
        }
        bitrateMbps = intent.getIntExtra(EXTRA_BITRATE_MBPS, 8).coerceIn(1, 30)
        maxFps = intent.getIntExtra(EXTRA_MAX_FPS, 60).coerceIn(15, 120)
        maxSize = intent.getIntExtra(EXTRA_MAX_SIZE, 1920).coerceIn(480, 2560)

        if (resultCode != Activity.RESULT_OK || data == null) {
            Log.w(TAG, "Invalid MediaProjection resultCode=$resultCode")
            emitState(mapOf("state" to "error", "msg" to "未获得屏幕共享授权"))
            stopSelf()
            return START_NOT_STICKY
        }

        teardownProjection()

        try {
            val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            val mp = mpm.getMediaProjection(resultCode, data)
            if (mp == null) {
                emitState(mapOf("state" to "error", "msg" to "无法创建 MediaProjection"))
                stopSelf()
                return START_NOT_STICKY
            }
            projection = mp
            mp.registerCallback(projectionCallback, mainHandler)

            val geo = OrientationMonitor.currentGeometry()
            val (tw, th) = fitDimensions(geo.width, geo.height, maxSize)
            startEncoderAndDisplay(mp, tw, th)
            isRunning = true
            emitState(mapOf("state" to "started", "w" to tw, "h" to th))
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start PhoneCastService", e)
            emitState(mapOf("state" to "error", "msg" to (e.message ?: "投屏启动失败")))
            stopSelf()
        }

        return START_NOT_STICKY
    }

    private fun startForegroundNotification() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(
                CHANNEL_ID,
                "ScreenConnect 手机投屏",
                NotificationManager.IMPORTANCE_LOW,
            )
            nm.createNotificationChannel(ch)
        }
        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }
        val notif = builder
            .setContentTitle("ScreenConnect · 原生投屏运行中")
            .setContentText("正在共享选定应用或屏幕画面到电脑")
            .setSmallIcon(android.R.drawable.ic_menu_share)
            .setOngoing(true)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun fitDimensions(rawW: Int, rawH: Int, maxDim: Int): Pair<Int, Int> {
        val w = max(240, rawW)
        val h = max(240, rawH)
        val longest = max(w, h)
        val scale = if (longest > maxDim) maxDim.toFloat() / longest.toFloat() else 1f
        val sw = ((w * scale).toInt() and 1.inv()).coerceAtLeast(240)
        val sh = ((h * scale).toInt() and 1.inv()).coerceAtLeast(240)
        return sw to sh
    }

    private fun startEncoderAndDisplay(mp: MediaProjection, width: Int, height: Int) {
        stopEncoderOnly()
        curWidth = width
        curHeight = height
        configSpsPps = null

        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, bitrateMbps * 1_000_000)
            setInteger(MediaFormat.KEY_FRAME_RATE, maxFps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                setInteger(MediaFormat.KEY_PRIORITY, 0)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                setInteger(MediaFormat.KEY_LATENCY, 1)
            }
        }

        val enc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        enc.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        val surf = enc.createInputSurface()
        enc.start()

        codec = enc
        inputSurface = surf
        encoding.set(true)

        val dpi = resources.displayMetrics.densityDpi.coerceAtLeast(160)
        val vd = virtualDisplay
        if (vd == null) {
            virtualDisplay = mp.createVirtualDisplay(
                "ScreenConnectCast",
                width,
                height,
                dpi,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                surf,
                null,
                mainHandler,
            )
        } else {
            vd.resize(width, height, dpi)
            vd.surface = surf
        }

        val wCapture = width
        val hCapture = height
        drainThread = Thread({ drainLoop(enc, wCapture, hCapture) }, "sc-phone-cast-enc").apply {
            isDaemon = true
            start()
        }
        Log.i(TAG, "PhoneCast encoder started: ${width}x$height @ ${maxFps}fps ${bitrateMbps}Mbps")
    }

    private fun reconfigureEncoder(width: Int, height: Int) {
        val mp = projection ?: return
        try {
            startEncoderAndDisplay(mp, width, height)
            emitState(mapOf("state" to "resized", "w" to width, "h" to height))
        } catch (e: Exception) {
            Log.e(TAG, "Reconfigure encoder (${width}x$height) failed", e)
        }
    }

    private fun drainLoop(enc: MediaCodec, width: Int, height: Int) {
        val info = MediaCodec.BufferInfo()
        while (encoding.get()) {
            val idx = try {
                enc.dequeueOutputBuffer(info, 20_000)
            } catch (_: Exception) {
                break
            }
            if (idx < 0) continue
            try {
                if (info.size > 0) {
                    val outBuf = enc.getOutputBuffer(idx)
                    if (outBuf != null) {
                        outBuf.position(info.offset)
                        outBuf.limit(info.offset + info.size)
                        val chunk = ByteArray(info.size)
                        outBuf.get(chunk)

                        val isConfig = (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                        val isKey = (info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0
                        if (isConfig) {
                            configSpsPps = chunk
                            emitFramedPacket(1, width, height, chunk)
                        } else if (isKey) {
                            val cfg = configSpsPps
                            val payload = if (cfg != null) {
                                ByteArray(cfg.size + chunk.size).also {
                                    System.arraycopy(cfg, 0, it, 0, cfg.size)
                                    System.arraycopy(chunk, 0, it, cfg.size, chunk.size)
                                }
                            } else {
                                chunk
                            }
                            emitFramedPacket(1, width, height, payload)
                        } else {
                            emitFramedPacket(0, width, height, chunk)
                        }
                    }
                }
                enc.releaseOutputBuffer(idx, false)
            } catch (_: Exception) {
                break
            }
        }
    }

    private fun emitFramedPacket(flags: Int, width: Int, height: Int, payload: ByteArray) {
        val listener = frameListener ?: return
        val pkt = ByteArray(20 + payload.size)
        val bb = ByteBuffer.wrap(pkt).order(ByteOrder.LITTLE_ENDIAN)
        bb.putInt(MAGIC_SSP1)
        bb.putInt(flags)
        bb.putInt(width)
        bb.putInt(height)
        bb.putInt(payload.size)
        System.arraycopy(payload, 0, pkt, 20, payload.size)
        listener.invoke(pkt)
    }

    private fun emitState(ev: Map<String, Any>) {
        mainHandler.post { runCatching { stateListener?.invoke(ev) } }
    }

    private fun stopEncoderOnly() {
        encoding.set(false)
        runCatching { drainThread?.join(500) }
        drainThread = null
        runCatching { codec?.stop() }
        runCatching { codec?.release() }
        codec = null
        runCatching { inputSurface?.release() }
        inputSurface = null
    }

    private fun teardownProjection() {
        isRunning = false
        stopEncoderOnly()
        runCatching { virtualDisplay?.release() }
        virtualDisplay = null
        projection?.let {
            runCatching { it.unregisterCallback(projectionCallback) }
            runCatching { it.stop() }
        }
        projection = null
    }

    override fun onDestroy() {
        teardownProjection()
        emitState(mapOf("state" to "stopped"))
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
