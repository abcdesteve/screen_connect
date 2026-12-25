package com.screenconnect.client

import android.graphics.SurfaceTexture
import android.util.Log
import android.view.Surface
import io.flutter.embedding.engine.plugins.FlutterPlugin
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import io.flutter.view.TextureRegistry
import kotlin.math.max
import java.nio.ByteBuffer
import java.util.concurrent.ConcurrentLinkedQueue

/**
 * HEVC hardware decoder exposing decoded video as a Flutter Texture.
 *
 * Dart drives it with three calls:
 *   init(width, height) -> textureId
 *   feed(byte[])         -> enqueue one Annex-B access unit
 *   release()
 *
 * The decode loop runs on a dedicated thread; output is rendered to a
 * SurfaceTexture-backed Surface registered with the Flutter
 * TextureRegistry (Flutter attaches it to its GL context).
 */
object MediaCodecService : FlutterPlugin {

    private const val MIME = "video/hevc"
    private const val TIMEOUT_US = 10_000L
    const val MAIN_CHANNEL = "screenconnect/media"
    private const val TAG = "MediaCodecService"

    // ---- diagnostic counters (black-screen triage: PC no-data vs decode fail) ----
    private const val INPUT_LOG_INTERVAL_MS = 5_000L   // per-frame summary at most 1 line / 5 s
    private const val STAT_INTERVAL_MS = 1_000L        // fed/rendered summary 1 line / 1 s
    private const val NO_RENDER_WARN_MS = 5_000L       // "no frames rendered in 5s" warning
    @Volatile private var inputFrames = 0L
    @Volatile private var inputBytes = 0L
    @Volatile private var outputFrames = 0L
    @Volatile private var tryAgainLater = 0L
    @Volatile private var lastInputStatMs = 0L
    @Volatile private var lastOutputStatMs = 0L
    @Volatile private var lastRenderMs = 0L
    @Volatile private var startedMs = 0L
    @Volatile private var noRenderWarned = false
    @Volatile private var firstFrameLogged = false
    @Volatile private var lastLoggedTextureId = -1L
    private var configuredW = 0
    private var configuredH = 0
    @Volatile private var lastOutW = -1
    @Volatile private var lastOutH = -1

    private var surface: Surface? = null
    private var codec: android.media.MediaCodec? = null
    private var inputThread: Thread? = null
    private var outputThread: Thread? = null
    private val queue = ConcurrentLinkedQueue<ByteBuffer>()
    /// Monotonic feed counter used to synthesise increasing presentation
    /// times — MediaCodec drops frames whose pts go backwards, so an
    /// all-zero pts stream can stall in reorder buffers.
    @Volatile private var feedSeq = 0L
    private var frameUs = 16666L // default 60fps; refreshed on init

    @Volatile private var running = false
    private var textureId: Long = -1L
    private var textureRegistry: TextureRegistry? = null

    /// Id of the live decoder texture, or -1 when stopped. Dart uses it
    /// to recover a decoder whose SurfaceTexture died (screen off while
    /// mirroring) without tearing the socket down.
    val activeTextureId: Long
        get() = if (running) textureId else -1L

    // ---------------- plugin lifecycle ----------------
    override fun onAttachedToEngine(binding: FlutterPlugin.FlutterPluginBinding) {
        textureRegistry = binding.textureRegistry
    }

    override fun onDetachedFromEngine(binding: FlutterPlugin.FlutterPluginBinding) {
        stop()
        textureRegistry = null
    }

    // ---------------- method channel ----------------
    private val handler = object : MethodChannel.MethodCallHandler {
        override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
            android.util.Log.i("MediaCodecService", "onMethodCall: ${call.method}")
            when (call.method) {
                "ping" -> result.success(activeTextureId)
                "init" -> {
                    Log.i(TAG, "method init: ${call.arguments}")
                    val reg = textureRegistry
                    if (reg == null) {
                        result.error("no_engine", "texture registry missing", null)
                        return
                    }
                    val w = call.argument<Int>("width") ?: 1920
                    val h = call.argument<Int>("height") ?: 1080
                    val fps = call.argument<Int>("fps") ?: 60
                    result.success(start(reg, w, h, fps))
                }
                "feed" -> {
                    val bytes = call.argument<ByteArray>("bytes") ?: ByteArray(0)
                    if (bytes.isNotEmpty()) {
                        val buffer = ByteBuffer.allocateDirect(bytes.size)
                        buffer.put(bytes)
                        buffer.flip()
                        queue.add(buffer)
                    }
                    result.success(null)
                }
                "release" -> {
                    stop()
                    result.success(null)
                }
                else -> result.notImplemented()
            }
        }
    }

    fun registerWith(binaryMessenger: io.flutter.plugin.common.BinaryMessenger) {
        MethodChannel(binaryMessenger, MAIN_CHANNEL).setMethodCallHandler(handler)
    }

    // ---------------- core ----------------
    private fun start(reg: TextureRegistry, width: Int, height: Int, fps: Int): Long {
        if (running) return textureId
        try {
            frameUs = max(1000L, 1_000_000L / max(1, fps))
            val texture = reg.createSurfaceTexture()
            textureId = texture.id()
            val st = texture.surfaceTexture()
            st.setDefaultBufferSize(width, height)
            surface = Surface(st)
            configuredW = width
            configuredH = height
            startedMs = System.currentTimeMillis()
            Log.i(TAG, "init decoder: mime=$MIME w=$width h=$height fps=$fps " +
                "surfaceBuffer=${width}x${height} textureId=$textureId")

            // Low-latency decoder config: without these the decoder
            // buffers several frames internally (reorder + operating
            // rate), adding visible lag on a wired link.
            val fmt = android.media.MediaFormat.createVideoFormat(MIME, width, height)
            if (android.os.Build.VERSION.SDK_INT >= 30) {
                fmt.setInteger(android.media.MediaFormat.KEY_LOW_LATENCY, 1)
            }
            fmt.setInteger(android.media.MediaFormat.KEY_OPERATING_RATE,
                max(1, fps) * 10)
            codec = android.media.MediaCodec.createDecoderByType(MIME).apply {
                Log.i(TAG, "configure: mime=$MIME w=$width h=$height surface=$surface")
                configure(fmt, surface, null, 0)
                start()
                Log.i(TAG, "start ok: decoder created for ${width}x${height}")
            }
            running = true
            outputThread = Thread({ decodeLoop() }, "sc-decode").apply { isDaemon = true; start() }
        } catch (e: Exception) {
            Log.e(TAG, "init failed", e)
            stop()
            return -1L
        }
        return textureId
    }

    private fun decodeLoop() {
        val c = codec ?: return
        val bi = android.media.MediaCodec.BufferInfo()
        while (running) {
            try {
                val buf = queue.poll()
                if (buf != null) {
                    val idx = c.dequeueInputBuffer(TIMEOUT_US)
                    if (idx >= 0) {
                        val ib = c.getInputBuffer(idx)!!
                        ib.clear()
                        buf.rewind()
                        ib.put(buf)
                        val pts = feedSeq * frameUs
                        feedSeq += 1L
                        c.queueInputBuffer(idx, 0, buf.limit(), pts, 0)
                        inputFrames += 1L
                        inputBytes += buf.limit()
                        logInputFrame(buf.limit())
                    } else {
                        queue.add(buf) // no input slot yet; retry
                        continue
                    }
                } else {
                    // no queued data: just drain output
                }
                val ob = c.dequeueOutputBuffer(bi, TIMEOUT_US)
                when {
                    ob == android.media.MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                        val of = c.outputFormat
                        val w = of?.getInteger(android.media.MediaFormat.KEY_WIDTH) ?: -1
                        val h = of?.getInteger(android.media.MediaFormat.KEY_HEIGHT) ?: -1
                        lastOutW = w
                        lastOutH = h
                        if (w != configuredW || h != configuredH) {
                            Log.w(TAG, "SIZE MISMATCH: decoder produces ${w}x$h " +
                                "but was configured ${configuredW}x${configuredH} " +
                                "(textureId=$textureId) -- decoder must be re-created for the new size")
                        } else {
                            Log.i(TAG, "output format ok: ${w}x$h (matches config)")
                        }
                    }
                    ob == android.media.MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED ->
                        Log.d(TAG, "output buffers changed")
                    ob == android.media.MediaCodec.INFO_TRY_AGAIN_LATER -> {
                        tryAgainLater += 1L
                        Log.d(TAG, "dequeueOutputBuffer: INFO_TRY_AGAIN_LATER " +
                            "(count=$tryAgainLater fed=$inputFrames rendered=$outputFrames)")
                    }
                    ob >= 0 -> {
                        c.releaseOutputBuffer(ob, true) // render to SurfaceTexture
                        outputFrames += 1L
                        lastRenderMs = System.currentTimeMillis()
                        noRenderWarned = false
                        if (!firstFrameLogged) {
                            firstFrameLogged = true
                            Log.i(TAG, "FIRST FRAME RENDERED: outputBufferIdx=$ob " +
                                "pts=${bi.presentationTimeUs}us size=${bi.size}B " +
                                "outSize=${lastOutW}x${lastOutH} textureId=$textureId")
                        } else if (outputFrames % 60L == 0L || textureId != lastLoggedTextureId) {
                            if (textureId != lastLoggedTextureId) lastLoggedTextureId = textureId
                            Log.i(TAG, "render #$outputFrames: idx=$ob pts=${bi.presentationTimeUs}us " +
                                "size=${bi.size}B outSize=${lastOutW}x${lastOutH} textureId=$textureId")
                        }
                        logOutputStats()
                    }
                }
                if (buf == null) {
                    checkNoRender()
                    Thread.sleep(2)
                }
            } catch (e: Exception) {
                Log.e(TAG, "decode error: ${e.javaClass.simpleName}: ${e.message}", e)
                if (!running) return
            }
        }
    }

    /// Per-frame input summary: one compact line every 60 frames (debug)
    /// plus a stat line at most every 5 s with count/size/mime/expected vs
    /// last actual output size.
    private fun logInputFrame(size: Int) {
        if (inputFrames % 60L == 1L) {
            Log.d(TAG, "feed #$inputFrames size=${size}B mime=$MIME queue=${queue.size}")
        }
        val now = System.currentTimeMillis()
        if (now - lastInputStatMs >= INPUT_LOG_INTERVAL_MS) {
            lastInputStatMs = now
            val avgKb = if (inputFrames > 0) inputBytes / inputFrames / 1024 else 0
            Log.i(TAG, "input stat: fed=$inputFrames last=${size}B avg=${avgKb}KB mime=$MIME " +
                "expected=${configuredW}x${configuredH} lastOut=${lastOutW}x${lastOutH} queue=${queue.size}")
        }
    }

    /// One summary line per second: decoded vs rendered, avg input size.
    private fun logOutputStats() {
        val now = System.currentTimeMillis()
        if (now - lastOutputStatMs < STAT_INTERVAL_MS) return
        lastOutputStatMs = now
        val avgKb = if (inputFrames > 0) inputBytes / inputFrames / 1024 else 0
        Log.i(TAG, "decoded $inputFrames frames, $outputFrames rendered, avg input size ${avgKb}KB, " +
            "queue=${queue.size}, textureId=$textureId out=${lastOutW}x${lastOutH}")
    }

    /// Frames keep arriving but nothing rendered for 5 s -> warn once.
    /// This is the extend-mode black-screen symptom from the decoder side.
    private fun checkNoRender() {
        if (noRenderWarned) return
        val last = max(lastRenderMs, startedMs)
        if (inputFrames > 0L && System.currentTimeMillis() - last >= NO_RENDER_WARN_MS) {
            noRenderWarned = true
            Log.w(TAG, "BLACK SCREEN? no frames rendered in ${NO_RENDER_WARN_MS}ms " +
                "(fed=$inputFrames rendered=$outputFrames queue=${queue.size} " +
                "out=${lastOutW}x${lastOutH} textureId=$textureId)")
        }
    }

    private fun stop() {
        if (codec != null || textureId != -1L) {
            Log.i(TAG, "release: fed=$inputFrames rendered=$outputFrames " +
                "textureId=$textureId out=${lastOutW}x${lastOutH}")
        }
        running = false
        outputThread?.interrupt()
        outputThread = null
        runCatching { codec?.stop(); codec?.release() }
        codec = null
        runCatching { surface?.release() }
        surface = null
        queue.clear()
        textureId = -1L
        // reset diagnostic counters for the next decoder session
        inputFrames = 0L
        inputBytes = 0L
        outputFrames = 0L
        tryAgainLater = 0L
        firstFrameLogged = false
        noRenderWarned = false
        lastLoggedTextureId = -1L
        lastOutW = -1
        lastOutH = -1
        configuredW = 0
        configuredH = 0
    }
}