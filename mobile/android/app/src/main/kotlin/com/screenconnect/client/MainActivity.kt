package com.screenconnect.client

import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.util.Log
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodChannel

/**
 * Thin Android shell (all product logic lives in Dart):
 * - routes MotionEvents (incl. MPencil2 stylus) into a Dart EventChannel
 * - MediaCodecService (FlutterPlugin) owns the video method channel
 * - ScreenConnectInjector binds MethodChannels for share-mode injection
 */
class MainActivity : FlutterActivity() {

    private val penChannel = "screenconnect/pen"
    private var penSink: EventChannel.EventSink? = null
    private val injectChannel = "screenconnect/inject"
    private val imeChannel = "screenconnect/ime"
    private val netChannel = "screenconnect/net"
    // Kotlin -> Dart: screen rotation reports {'w':..,'h':..} via 'changed'.
    private val orientationChannelName = "screenconnect/orientation"
    // Dart -> Kotlin: clipboard get/set for share-mode sync.
    private val clipboardChannelName = "screenconnect/clipboard"
    // Set in configureFlutterEngine; onConfigurationChanged runs after the
    // engine exists, but keep the null-skip for safety (engine may be null).
    private var orientationChannel: MethodChannel? = null

    override fun configureFlutterEngine(engine: FlutterEngine) {
        super.configureFlutterEngine(engine)
        PenStylusPlugin.attach(this)
        // Register through the engine's plugin registry so onAttachedToEngine
        // runs and textureRegistry gets captured (media init requires it).
        engine.plugins.add(MediaCodecService)
        MediaCodecService.registerWith(engine.dartExecutor.binaryMessenger)
        Log.i("SC", "[media] screenconnect/media channel registered (init/feed/release)")

        EventChannel(engine.dartExecutor.binaryMessenger, penChannel)
            .setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    penSink = events
                    Log.i("SC", "[pen] onListen")
                }
                override fun onCancel(arguments: Any?) {
                    penSink = null
                    Log.i("SC", "[pen] onCancel")
                }
            })
        Log.i("SC", "configureFlutterEngine: channels registered (pen/inject/net/ime/clipboard/orientation)")

        // Screen rotation -> Dart -> PC: Dart registers setMethodCallHandler
        // on its side; the native side only ever invokes 'changed' with the
        // new displayMetrics w/h (w/h are already swapped by the platform).
        orientationChannel = MethodChannel(engine.dartExecutor.binaryMessenger, orientationChannelName)

        // Share-mode clipboard bridge (Dart -> Kotlin): get/set the Android
        // clipboard via ClipboardHelper (handles Application-context reads).
        MethodChannel(engine.dartExecutor.binaryMessenger, clipboardChannelName)
            .setMethodCallHandler { call, result ->
                Log.i("SC", "[clipboard] call ${call.method} handling")
                try {
                    ClipboardHelper.handle(call, result)
                } catch (e: Exception) {
                    Log.e("SC", "[clipboard] ${call.method} failed: ${e.javaClass.simpleName}: ${e.message}", e)
                    result.error("clipboard", e.message, null)
                }
            }

        // share-mode injection
        MethodChannel(engine.dartExecutor.binaryMessenger, injectChannel)
            .setMethodCallHandler { call, result ->
                Log.i("SC", "[inject] call ${call.method} handling")
                try {
                    when (call.method) {
                        "showCursor" -> {
                            ScreenConnectInjector.get(this).showCursor(
                                call.argument<Double>("x") ?: 0.0,
                                call.argument<Double>("y") ?: 0.0)
                            result.success(true)
                        }
                        "hideCursor" -> {
                            ScreenConnectInjector.get(this).hideCursor()
                            result.success(true)
                        }
                        "showOverlay" -> {
                            ScreenConnectInjector.get(this).showCursor(0.5, 0.5)
                            result.success(true)
                        }
                        "tap" -> {
                            ScreenConnectInjector.get(this).tap(
                                call.argument<Double>("x") ?: 0.0,
                                call.argument<Double>("y") ?: 0.0)
                            result.success(true)
                        }
                        "drag" -> {
                            ScreenConnectInjector.get(this).drag(
                                call.argument<Double>("x0") ?: 0.0,
                                call.argument<Double>("y0") ?: 0.0,
                                call.argument<Double>("x1") ?: 0.0,
                                call.argument<Double>("y1") ?: 0.0)
                            result.success(true)
                        }
                        "scroll" -> {
                            ScreenConnectInjector.get(this).scroll(call.argument<Int>("dy") ?: 0)
                            result.success(true)
                        }
                        "checkPermissions" -> result.success(checkSharePermissions())
                        "openAccessibility" -> {
                            startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
                            result.success(true)
                        }
                        "openOverlay" -> {
                            startActivity(Intent(
                                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                                Uri.parse("package:$packageName")))
                            result.success(true)
                        }
                        "openIme" -> {
                            startActivity(Intent(Settings.ACTION_INPUT_METHOD_SETTINGS))
                            result.success(true)
                        }
                        else -> result.notImplemented()
                    }
                } catch (e: Exception) {
                    Log.e("SC", "[inject] ${call.method} failed: ${e.javaClass.simpleName}: ${e.message}", e)
                    result.error("inject", e.message, null)
                }
            }

        // network candidates for auto-discovery of the PC
        MethodChannel(engine.dartExecutor.binaryMessenger, netChannel)
            .setMethodCallHandler { call, result ->
                if (call.method == "candidates") {
                    try {
                        val cands = pcCandidates()
                        Log.i("SC", "[net] candidates ok: ${cands.size} -> ${cands.joinToString()}")
                        result.success(cands)
                    } catch (e: Exception) {
                        Log.e("SC", "[net] candidates failed: ${e.javaClass.simpleName}: ${e.message}", e)
                        result.error("net", e.message, null)
                    }
                } else {
                    result.notImplemented()
                }
            }

        // keyboard text via IME
        MethodChannel(engine.dartExecutor.binaryMessenger, imeChannel)
            .setMethodCallHandler { call, result ->
                Log.i("SC", "[ime] call ${call.method} handling")
                try {
                    when (call.method) {
                        "commit" -> {
                            ScreenConnectInjector.get(this).commitText(call.argument<String>("text") ?: "")
                            result.success(true)
                        }
                        "action" -> {
                            ScreenConnectInjector.get(this).imeAction(call.argument<Int>("action") ?: 0)
                            result.success(true)
                        }
                        else -> result.notImplemented()
                    }
                } catch (e: Exception) {
                    Log.e("SC", "[ime] ${call.method} failed: ${e.javaClass.simpleName}: ${e.message}", e)
                    result.error("ime", e.message, null)
                }
            }
    }

    /** Whether share-mode injection can work (overlay + accessibility + IME). */
    private fun checkSharePermissions(): Map<String, Boolean> = mapOf(
        "accessibility" to AccessibilityServiceHelper.isEnabled(this),
        "overlay" to Settings.canDrawOverlays(this),
        "imeEnabled" to (Settings.Secure.getString(
            contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD
        )?.contains("com.screenconnect.client") == true)
    )

    /** The only place that sees real MotionEvents. */
    override fun dispatchTouchEvent(ev: android.view.MotionEvent): Boolean {
        PenStylusPlugin.onMotionEvent(ev, penSink)
        return super.dispatchTouchEvent(ev)
    }

    /** Screen rotated (manifest declares configChanges so we get this
     *  callback instead of a restart): report the new displayMetrics
     *  size to Dart, which forwards it to the PC as {'t':'rotate'}.
     *  Guarded: invoked from the main looper, and safe to skip when the
     *  Flutter engine is not yet configured (e.g. first config change
     *  race before configureFlutterEngine) or already destroyed. */
    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        super.onConfigurationChanged(newConfig)
        val channel = orientationChannel ?: return
        val metrics = resources.displayMetrics
        val w = metrics.widthPixels
        val h = metrics.heightPixels
        if (w <= 0 || h <= 0) return
        runCatching {
            channel.invokeMethod(
                "changed",
                mapOf("w" to w, "h" to h)
            )
            Log.i("SC", "[orientation] changed -> $w x $h")
        }.onFailure {
            Log.e("SC", "[orientation] invoke failed: ${it.javaClass.simpleName}: ${it.message}")
        }
    }

    /** Ordered PC address candidates for auto-discovery: loopback first
     *  (works with adb reverse), then interface gateways (USB tethering /
     *  WiFi), then common static fallbacks. */
    private fun pcCandidates(): List<String> {
        val out = LinkedHashSet<String>()
        out.add("127.0.0.1")
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE)
            as? ConnectivityManager
        cm?.allNetworks?.forEach { net: Network ->
            val lp: LinkProperties? = cm.getLinkProperties(net)
            lp?.routes?.forEach { route ->
                if (route.hasGateway()) {
                    route.gateway?.hostAddress?.let { out.add(it) }
                }
            }
        }
        out.addAll(listOf("192.168.42.129", "192.168.137.1",
            "192.168.1.1", "192.168.0.1"))
        return out.toList()
    }
}