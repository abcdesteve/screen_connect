package com.screenconnect.client

import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.util.Log
import android.view.Surface
import io.flutter.view.TextureRegistry
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * Native JNI bridge to official `moonlight-common-c` (`libsc_moonlight.so`).
 * Receives hardware-ready H.264/HEVC DECODE_UNIT access units directly from
 * `moonlight-common-c`'s RTP/FEC video depacketizer and feeds Android's
 * low-latency MediaCodec decoder!
 */
object MoonlightNativeBridge {
    private const val TAG = "SC.MoonlightNative"
    @Volatile var loaded: Boolean = false
        private set

    init {
        try {
            System.loadLibrary("sc_moonlight")
            loaded = true
            Log.i(TAG, "libsc_moonlight.so (moonlight-common-c) loaded successfully")
        } catch (e: UnsatisfiedLinkError) {
            loaded = false
            Log.e(TAG, "libsc_moonlight.so load failed: ${e.message}")
        }
    }

    @JvmStatic external fun nativeStartConnection(
        address: String,
        appVersion: String,
        gfeVersion: String,
        rtspSessionUrl: String,
        width: Int,
        height: Int,
        fps: Int,
        bitrateKbps: Int,
        videoFormat: Int,
        riKey: ByteArray,
        riKeyId: Int,
        serverCodecModeSupport: Int,
        callback: MoonlightCallback,
    ): Int

    @JvmStatic external fun nativeStopConnection()
    @JvmStatic external fun nativeSendMousePosition(x: Short, y: Short, refW: Short, refH: Short): Int
    @JvmStatic external fun nativeSendMouseButton(action: Byte, button: Int): Int
    @JvmStatic external fun nativeSendKeyboardEvent(keyCode: Short, action: Byte, modifiers: Byte): Int
    @JvmStatic external fun nativeSendScroll(clicks: Byte): Int
}

interface MoonlightCallback {
    fun onDecoderSetup(videoFormat: Int, width: Int, height: Int, redrawRate: Int): Int
    fun onVideoFrame(data: ByteArray, frameType: Int, presentationTimeUs: Long): Int
    fun onStageStarting(stage: String)
    fun onStageFailed(stage: String, errorCode: Int)
    fun onConnectionStarted()
    fun onConnectionTerminated(errorCode: Int)
}

/**
 * Moonlight protocol streaming engine (Sunshine / Apollo host + moonlight-common-c JNI + MediaCodec).
 */
class MoonlightStreamEngine(
    private val textureRegistry: TextureRegistry,
    private val onEvent: (Map<String, Any>) -> Unit,
) {
    companion object {
        private const val TAG = "SC.MoonlightEngine"
        const val VIDEO_FORMAT_H264 = 0x00000001
        const val VIDEO_FORMAT_H265 = 0x00000100
        const val VIDEO_FORMAT_AV1 = 0x00001000
    }

    private var textureEntry: TextureRegistry.SurfaceTextureEntry? = null
    private var surface: Surface? = null
    private var codec: MediaCodec? = null
    private var outputThread: Thread? = null
    private var workerThread: Thread? = null
    private val running = AtomicBoolean(false)
    @Volatile private var frameCount = 0L
    @Volatile private var lastStatMs = 0L

    val textureId: Long
        get() = textureEntry?.id() ?: -1L

    fun start(
        host: String,
        httpPort: Int,
        httpsPort: Int,
        width: Int,
        height: Int,
        fps: Int,
        bitrateKbps: Int,
        codecName: String,
        appName: String,
    ): Long {
        stop()
        if (!MoonlightNativeBridge.loaded) {
            onEvent(mapOf("type" to "error", "protocol" to "moonlight", "msg" to "libsc_moonlight.so 未加载"))
            return -1L
        }

        val entry = textureRegistry.createSurfaceTexture()
        entry.surfaceTexture().setDefaultBufferSize(width.coerceAtLeast(320), height.coerceAtLeast(240))
        val surf = Surface(entry.surfaceTexture())
        textureEntry = entry
        surface = surf
        running.set(true)

        val videoFormat = when (codecName.lowercase()) {
            "h264" -> VIDEO_FORMAT_H264
            "av1" -> VIDEO_FORMAT_AV1
            else -> VIDEO_FORMAT_H265
        }

        workerThread = Thread({
            try {
                // Step 1: Query Sunshine/Apollo /serverinfo over HTTP
                val uniqueId = "0123456789ABCDEF"
                val serverInfoXml = httpGet("http://$host:$httpPort/serverinfo?uniqueid=$uniqueId&uuid=${UUID.randomUUID()}")
                val appVersion = extractXmlTag(serverInfoXml, "appversion") ?: "7.1.431.-1"
                val gfeVersion = extractXmlTag(serverInfoXml, "GfeVersion") ?: "3.23.0.74"
                val codecSupport = extractXmlTag(serverInfoXml, "ServerCodecModeSupport")?.toIntOrNull() ?: 0x101
                val pairStatus = extractXmlTag(serverInfoXml, "PairStatus") ?: "0"

                if (pairStatus != "1") {
                    // Generate 4-digit PIN and notify Dart/PC to auto-approve via Sunshine API!
                    val pin = "%04d".format(SecureRandom().nextInt(10000))
                    Log.i(TAG, "Sunshine not paired yet; requesting PIN=$pin approval")
                    onEvent(mapOf("type" to "moonlight_pin", "pin" to pin))
                }

                // Step 2: Generate AES session key + request /launch
                val riKey = ByteArray(16).also { SecureRandom().nextBytes(it) }
                val riKeyHex = riKey.joinToString("") { "%02x".format(it) }
                val riKeyId = SecureRandom().nextInt() and 0x7FFFFFFF

                val launchUrl = "https://$host:$httpsPort/launch?uniqueid=$uniqueId&uuid=${UUID.randomUUID()}" +
                    "&appid=881448767&mode=${width}x${height}x${fps}&additionalStates=1&sops=0" +
                    "&rikey=$riKeyHex&rikeyid=$riKeyId&localAudioPlayMode=0&surroundAudioInfo=196610"
                val launchXml = runCatching { httpsGetTrustAll(launchUrl) }.getOrDefault("")
                val rtspUrl = extractXmlTag(launchXml, "sessionUrl0") ?: "rtsp://$host:48010"

                Log.i(TAG, "Starting moonlight-common-c -> $host (${width}x$height@${fps}fps, ${bitrateKbps}kbps)")
                val rc = MoonlightNativeBridge.nativeStartConnection(
                    host,
                    appVersion,
                    gfeVersion,
                    rtspUrl,
                    width,
                    height,
                    fps,
                    bitrateKbps,
                    videoFormat,
                    riKey,
                    riKeyId,
                    codecSupport,
                    object : MoonlightCallback {
                        override fun onDecoderSetup(videoFormat: Int, w: Int, h: Int, redrawRate: Int): Int {
                            return setupMediaCodec(videoFormat, w, h, redrawRate, surf, entry)
                        }

                        override fun onVideoFrame(data: ByteArray, frameType: Int, presentationTimeUs: Long): Int {
                            return feedMediaCodec(data, presentationTimeUs)
                        }

                        override fun onStageStarting(stage: String) {
                            Log.i(TAG, "Moonlight stage: $stage")
                            onEvent(mapOf("type" to "stage", "protocol" to "moonlight", "stage" to stage))
                        }

                        override fun onStageFailed(stage: String, errorCode: Int) {
                            Log.e(TAG, "Moonlight stage failed: $stage (err=$errorCode)")
                            onEvent(mapOf("type" to "error", "protocol" to "moonlight", "msg" to "Moonlight $stage 失败 (code=$errorCode)"))
                        }

                        override fun onConnectionStarted() {
                            onEvent(mapOf("type" to "connected", "protocol" to "moonlight", "w" to width, "h" to height))
                        }

                        override fun onConnectionTerminated(errorCode: Int) {
                            onEvent(mapOf("type" to "disconnected", "protocol" to "moonlight", "reason" to "code=$errorCode"))
                        }
                    },
                )
                if (rc != 0 && running.get()) {
                    onEvent(mapOf("type" to "error", "protocol" to "moonlight", "msg" to "LiStartConnection 返回 $rc"))
                }
            } catch (e: Exception) {
                if (running.get()) {
                    Log.e(TAG, "Moonlight start error: ${e.message}", e)
                    onEvent(mapOf("type" to "error", "protocol" to "moonlight", "msg" to (e.message ?: "Moonlight 连接失败")))
                }
            }
        }, "sc-moonlight-main").apply {
            isDaemon = true
            start()
        }

        return entry.id()
    }

    private fun setupMediaCodec(
        videoFormat: Int,
        w: Int,
        h: Int,
        fps: Int,
        surf: Surface,
        entry: TextureRegistry.SurfaceTextureEntry,
    ): Int {
        releaseCodec()
        return try {
            val mime = when {
                (videoFormat and VIDEO_FORMAT_AV1) != 0 -> "video/av01"
                (videoFormat and VIDEO_FORMAT_H265) != 0 -> "video/hevc"
                else -> "video/avc"
            }
            entry.surfaceTexture().setDefaultBufferSize(w, h)
            val fmt = MediaFormat.createVideoFormat(mime, w, h).apply {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
                }
                setInteger(MediaFormat.KEY_OPERATING_RATE, fps.coerceIn(30, 120))
            }
            val mc = MediaCodec.createDecoderByType(mime)
            mc.configure(fmt, surf, null, 0)
            mc.start()
            codec = mc
            lastStatMs = System.currentTimeMillis()
            frameCount = 0L

            outputThread = Thread({
                val bi = MediaCodec.BufferInfo()
                while (running.get()) {
                    val c = codec ?: break
                    try {
                        val outIdx = c.dequeueOutputBuffer(bi, 10_000L)
                        if (outIdx >= 0) {
                            c.releaseOutputBuffer(outIdx, true)
                            frameCount++
                            val now = System.currentTimeMillis()
                            if (now - lastStatMs >= 1000L) {
                                val fpsNow = (frameCount * 1000L / (now - lastStatMs)).toInt()
                                frameCount = 0L
                                lastStatMs = now
                                onEvent(mapOf("type" to "stats", "protocol" to "moonlight", "fps" to fpsNow, "w" to w, "h" to h))
                            }
                        }
                    } catch (_: Exception) {
                        if (!running.get()) break
                    }
                }
            }, "sc-moonlight-out").apply {
                isDaemon = true
                start()
            }
            Log.i(TAG, "MediaCodec ready for Moonlight: $mime ${w}x$h@${fps}fps")
            0
        } catch (e: Exception) {
            Log.e(TAG, "MediaCodec setup failed: ${e.message}", e)
            -1
        }
    }

    private fun feedMediaCodec(data: ByteArray, ptsUs: Long): Int {
        val c = codec ?: return 0
        if (!running.get() || data.isEmpty()) return 0
        return try {
            val idx = c.dequeueInputBuffer(8_000L)
            if (idx >= 0) {
                val buf = c.getInputBuffer(idx) ?: return 0
                buf.clear()
                buf.put(data)
                c.queueInputBuffer(idx, 0, data.size, ptsUs, 0)
            }
            0
        } catch (_: Exception) {
            -1
        }
    }

    private fun releaseCodec() {
        val t = outputThread
        outputThread = null
        t?.interrupt()
        val c = codec
        codec = null
        runCatching { c?.stop(); c?.release() }
    }

    fun stop() {
        running.set(false)
        if (MoonlightNativeBridge.loaded) {
            runCatching { MoonlightNativeBridge.nativeStopConnection() }
        }
        releaseCodec()
        workerThread?.interrupt()
        workerThread = null
        runCatching { surface?.release() }
        surface = null
        runCatching { textureEntry?.release() }
        textureEntry = null
    }

    private fun httpGet(urlStr: String): String {
        val conn = URL(urlStr).openConnection() as HttpURLConnection
        conn.connectTimeout = 4000
        conn.readTimeout = 4000
        return conn.inputStream.use { BufferedReader(InputStreamReader(it)).readText() }
    }

    private fun httpsGetTrustAll(urlStr: String): String {
        val trustAll = arrayOf<TrustManager>(object : X509TrustManager {
            override fun checkClientTrusted(c: Array<X509Certificate>, a: String) {}
            override fun checkServerTrusted(c: Array<X509Certificate>, a: String) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        })
        val sc = SSLContext.getInstance("TLS")
        sc.init(null, trustAll, SecureRandom())
        val conn = URL(urlStr).openConnection() as HttpsURLConnection
        conn.sslSocketFactory = sc.socketFactory
        conn.setHostnameVerifier { _, _ -> true }
        conn.connectTimeout = 5000
        conn.readTimeout = 5000
        return conn.inputStream.use { BufferedReader(InputStreamReader(it)).readText() }
    }

    private fun extractXmlTag(xml: String, tag: String): String? {
        val open = "<$tag>"
        val close = "</$tag>"
        val i = xml.indexOf(open)
        if (i < 0) return null
        val j = xml.indexOf(close, i + open.length)
        if (j < 0) return null
        return xml.substring(i + open.length, j).trim()
    }
}
