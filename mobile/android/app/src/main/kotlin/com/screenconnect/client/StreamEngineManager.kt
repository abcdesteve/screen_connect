package com.screenconnect.client

import android.os.Handler
import android.os.Looper
import android.util.Log
import io.flutter.embedding.engine.plugins.FlutterPlugin
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import io.flutter.view.TextureRegistry

/**
 * Unified Dual-Protocol Streaming Plugin (RDP + Moonlight) for Flutter.
 *
 * Exposes:
 *   - MethodChannel `screenconnect/stream`: start / stop / resize / status
 *   - EventChannel  `screenconnect/stream_events`: connected / stats / error / moonlight_pin
 */
object StreamEngineManager : FlutterPlugin, MethodChannel.MethodCallHandler {
    private const val TAG = "SC.StreamMgr"
    const val METHOD_CHANNEL = "screenconnect/stream"
    const val EVENT_CHANNEL = "screenconnect/stream_events"

    private val mainHandler = Handler(Looper.getMainLooper())
    private var textureRegistry: TextureRegistry? = null
    private var eventSink: EventChannel.EventSink? = null
    private var rdpEngine: RdpStreamEngine? = null
    private var moonlightEngine: MoonlightStreamEngine? = null
    private var activeProtocol: String = ""

    override fun onAttachedToEngine(binding: FlutterPlugin.FlutterPluginBinding) {
        textureRegistry = binding.textureRegistry
    }

    override fun onDetachedFromEngine(binding: FlutterPlugin.FlutterPluginBinding) {
        stopAll()
        textureRegistry = null
    }

    fun registerWith(messenger: BinaryMessenger) {
        MethodChannel(messenger, METHOD_CHANNEL).setMethodCallHandler(this)
        EventChannel(messenger, EVENT_CHANNEL).setStreamHandler(object : EventChannel.StreamHandler {
            override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                eventSink = events
            }
            override fun onCancel(arguments: Any?) {
                eventSink = null
            }
        })
    }

    private fun emitEvent(ev: Map<String, Any>) {
        mainHandler.post {
            runCatching { eventSink?.success(ev) }
        }
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "status" -> {
                result.success(
                    mapOf(
                        "rdpLoaded" to RdpNativeBridge.loaded,
                        "moonlightLoaded" to MoonlightNativeBridge.loaded,
                        "activeProtocol" to activeProtocol,
                    )
                )
            }
            "start" -> {
                val reg = textureRegistry
                if (reg == null) {
                    result.error("no_engine", "TextureRegistry unavailable", null)
                    return
                }
                stopAll()
                val protocol = call.argument<String>("protocol") ?: "rdp"
                val host = call.argument<String>("host") ?: "127.0.0.1"
                val w = call.argument<Int>("w") ?: 1920
                val h = call.argument<Int>("h") ?: 1080
                val fps = call.argument<Int>("fps") ?: 60
                val bitrateKbps = call.argument<Int>("bitrateKbps") ?: 12000
                val codec = call.argument<String>("codec") ?: "hevc"

                activeProtocol = protocol
                PenStylusPlugin.setStreamSize(w, h)
                val texId = if (protocol == "moonlight") {
                    val httpPort = call.argument<Int>("httpPort") ?: 47989
                    val httpsPort = call.argument<Int>("httpsPort") ?: 47984
                    val appName = call.argument<String>("appName") ?: "Desktop"
                    val eng = MoonlightStreamEngine(reg, ::emitEvent)
                    moonlightEngine = eng
                    eng.start(host, httpPort, httpsPort, w, h, fps, bitrateKbps, codec, appName)
                } else {
                    val port = call.argument<Int>("port") ?: 3390
                    val user = call.argument<String>("username") ?: "screenconnect"
                    val pass = call.argument<String>("password") ?: "screenconnect"
                    val eng = RdpStreamEngine(reg, ::emitEvent)
                    rdpEngine = eng
                    eng.start(host, port, user, pass, w, h)
                }
                Log.i(TAG, "stream started: protocol=$protocol host=$host texId=$texId")
                result.success(texId)
            }
            "resize" -> {
                val w = call.argument<Int>("w") ?: 1920
                val h = call.argument<Int>("h") ?: 1080
                PenStylusPlugin.setStreamSize(w, h)
                rdpEngine?.resize(w, h)
                result.success(true)
            }
            "stop" -> {
                stopAll()
                result.success(true)
            }
            else -> result.notImplemented()
        }
    }

    fun stopAll() {
        activeProtocol = ""
        PenStylusPlugin.setStreamSize(0, 0)
        rdpEngine?.stop()
        rdpEngine = null
        moonlightEngine?.stop()
        moonlightEngine = null
    }
}
