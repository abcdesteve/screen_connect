package com.screenconnect.client

import android.accessibilityservice.AccessibilityServiceInfo
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.hardware.display.DisplayManager
import android.media.projection.MediaProjectionConfig
import android.media.projection.MediaProjectionManager
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.DisplayMetrics
import android.util.Log
import android.view.Display
import android.view.accessibility.AccessibilityManager
import android.view.inputmethod.InputMethodManager
import java.io.File
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodChannel

/**
 * Thin Android shell binding Dart <-> Kotlin native engines:
 *  - StreamEngineManager (`screenconnect/stream`): RDP + Moonlight dual-protocol streaming
 *  - ShareOverlayManager (`screenconnect/share_overlay`): Share-mode floating PC windows
 *  - OrientationMonitor (`screenconnect/orientation`): background-safe auto-rotation sync
 *  - PenStylusPlugin (`screenconnect/pen`): Stylus pressure/tilt/orientation/barrel -> Windows Ink
 *  - ScreenConnectInjector (`screenconnect/inject`, `screenconnect/ime`): Share-mode cursor/IME/focus
 *  - ClipboardHelper (`screenconnect/clipboard`): deduplicated bidirectional clipboard
 *  - ScreenConnectService (`screenconnect/service`): foreground service for background Share Mode
 */
class MainActivity : FlutterActivity() {

    private var penSink: EventChannel.EventSink? = null
    private var phoneCastFrameSink: EventChannel.EventSink? = null
    private var phoneCastChannel: MethodChannel? = null
    private var orientationChannel: MethodChannel? = null
    private var shareOverlayChannel: MethodChannel? = null
    private var clipboardChannel: MethodChannel? = null
    private var focusChannel: MethodChannel? = null
    private var nativeLogChannel: MethodChannel? = null
    private var vdDisplayListener: DisplayManager.DisplayListener? = null

    private var pendingCastBitrateMbps: Int = 8
    private var pendingCastMaxFps: Int = 60
    private var pendingCastMaxSize: Int = 1920

    companion object {
        private const val REQ_MEDIA_PROJECTION = 4091
    }

    override fun configureFlutterEngine(engine: FlutterEngine) {
        super.configureFlutterEngine(engine)
        PenStylusPlugin.attach(this)

        val messenger = engine.dartExecutor.binaryMessenger

        // Register dual-protocol streaming engine (RDP + Moonlight)
        engine.plugins.add(StreamEngineManager)
        StreamEngineManager.registerWith(messenger)

        // Stylus / touch EventChannel
        EventChannel(messenger, "screenconnect/pen")
            .setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    penSink = events
                }
                override fun onCancel(arguments: Any?) {
                    penSink = null
                }
            })

        // Background-safe orientation monitor (fires in foreground AND background!)
        orientationChannel = MethodChannel(messenger, "screenconnect/orientation").apply {
            setMethodCallHandler { call, result ->
                if (call.method == "getMetrics") {
                    val g = OrientationMonitor.currentGeometry()
                    result.success(mapOf("w" to g.width, "h" to g.height, "rotation" to g.rotationDeg))
                } else {
                    result.notImplemented()
                }
            }
        }
        OrientationMonitor.setListener { geo ->
            runOnUiThread {
                runCatching {
                    orientationChannel?.invokeMethod(
                        "changed",
                        mapOf("w" to geo.width, "h" to geo.height, "rotation" to geo.rotationDeg),
                    )
                }
            }
        }

        // Share Mode floating PC windows (`TYPE_APPLICATION_OVERLAY`)
        shareOverlayChannel = MethodChannel(messenger, "screenconnect/share_overlay").apply {
            setMethodCallHandler { call, result ->
                when (call.method) {
                    "updateWindows" -> {
                        @Suppress("UNCHECKED_CAST")
                        val list = call.arguments as? List<Map<String, Any>> ?: emptyList()
                        ShareOverlayManager.updateWindows(this@MainActivity, list)
                        result.success(true)
                    }
                    "pushFrame" -> {
                        val id = (call.argument<Number>("id"))?.toLong() ?: 0L
                        val bytes = call.argument<ByteArray>("bytes") ?: ByteArray(0)
                        ShareOverlayManager.pushWindowFrame(id, bytes)
                        result.success(true)
                    }
                    "clearAll" -> {
                        ShareOverlayManager.clearAll(this@MainActivity)
                        result.success(true)
                    }
                    else -> result.notImplemented()
                }
            }
        }
        ShareOverlayManager.setInputCallback { ev ->
            runOnUiThread {
                runCatching { shareOverlayChannel?.invokeMethod("input", ev) }
            }
        }

        // Android editable focus & current text -> PC
        focusChannel = MethodChannel(messenger, "screenconnect/focus")
        MyAccessibilityService.focusListener = { editable, text ->
            runOnUiThread {
                runCatching {
                    focusChannel?.invokeMethod(
                        "changed",
                        mapOf("editable" to editable, "text" to text),
                    )
                }
            }
        }

        // Native Android MediaProjection phone cast (supports Android 14+ single-app screen sharing!)
        EventChannel(messenger, "screenconnect/phone_cast_frames")
            .setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    phoneCastFrameSink = events
                }
                override fun onCancel(arguments: Any?) {
                    phoneCastFrameSink = null
                }
            })
        PhoneCastService.frameListener = { pkt ->
            runOnUiThread {
                runCatching { phoneCastFrameSink?.success(pkt) }
            }
        }
        phoneCastChannel = MethodChannel(messenger, "screenconnect/phone_cast").apply {
            setMethodCallHandler { call, result ->
                when (call.method) {
                    "start" -> {
                        pendingCastBitrateMbps = call.argument<Int>("bitrateMbps") ?: 8
                        pendingCastMaxFps = call.argument<Int>("maxFps") ?: 60
                        pendingCastMaxSize = call.argument<Int>("maxSize") ?: 1920
                        val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
                        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                            // Android 14+: explicitly show user choice ("共享单个应用" vs "共享整个屏幕")
                            mpm.createScreenCaptureIntent(
                                MediaProjectionConfig.createConfigForUserChoice()
                            )
                        } else {
                            mpm.createScreenCaptureIntent()
                        }
                        @Suppress("DEPRECATION")
                        startActivityForResult(intent, REQ_MEDIA_PROJECTION)
                        result.success(true)
                    }
                    "stop" -> {
                        PhoneCastService.stop(this@MainActivity)
                        result.success(true)
                    }
                    "isRunning" -> {
                        result.success(PhoneCastService.isRunning)
                    }
                    else -> result.notImplemented()
                }
            }
        }
        PhoneCastService.stateListener = { ev ->
            runOnUiThread {
                runCatching { phoneCastChannel?.invokeMethod("state", ev) }
            }
        }

        // Foreground service control (only used in Share Mode)
        MethodChannel(messenger, "screenconnect/service").setMethodCallHandler { call, result ->
            when (call.method) {
                "start" -> {
                    ScreenConnectService.start(this)
                    result.success(true)
                }
                "stop" -> {
                    ScreenConnectService.stop(this)
                    result.success(true)
                }
                else -> result.notImplemented()
            }
        }

        // Bidirectional clipboard bridge (active in all modes except closed)
        clipboardChannel = MethodChannel(messenger, "screenconnect/clipboard").apply {
            setMethodCallHandler { call, result ->
                try {
                    ClipboardHelper.handle(call, result)
                } catch (e: Exception) {
                    result.error("clipboard", e.message, null)
                }
            }
        }
        ClipboardHelper.startListening { text, hash ->
            runOnUiThread {
                runCatching {
                    clipboardChannel?.invokeMethod("changed", mapOf("text" to text, "hash" to hash))
                }
            }
        }

        // Share-mode virtual cursor + accessibility gesture injection + permission checks
        MethodChannel(messenger, "screenconnect/inject").setMethodCallHandler { call, result ->
            try {
                when (call.method) {
                    "showCursor" -> {
                        val ok = ScreenConnectInjector.get(this).showCursor(
                            call.argument<Double>("x") ?: 0.0,
                            call.argument<Double>("y") ?: 0.0,
                        )
                        result.success(ok)
                    }
                    "hideCursor" -> {
                        ScreenConnectInjector.get(this).hideCursor()
                        result.success(true)
                    }
                    "showOverlay" -> {
                        val ok = ScreenConnectInjector.get(this).showCursor(0.5, 0.5)
                        result.success(ok)
                    }
                    "tap" -> {
                        val ok = ScreenConnectInjector.get(this).tap(
                            call.argument<Double>("x") ?: 0.0,
                            call.argument<Double>("y") ?: 0.0,
                        )
                        result.success(ok)
                    }
                    "longPress" -> {
                        val ok = ScreenConnectInjector.get(this).longPress(
                            call.argument<Double>("x") ?: 0.0,
                            call.argument<Double>("y") ?: 0.0,
                            (call.argument<Number>("durationMs"))?.toLong() ?: 600L,
                        )
                        result.success(ok)
                    }
                    "drag" -> {
                        val dur = (call.argument<Number>("durationMs"))?.toLong() ?: 160L
                        val rawPts = call.argument<List<*>>("points")
                        val pts = rawPts?.mapNotNull { item ->
                            val pair = item as? List<*> ?: return@mapNotNull null
                            if (pair.size < 2) return@mapNotNull null
                            val px = (pair[0] as? Number)?.toDouble() ?: return@mapNotNull null
                            val py = (pair[1] as? Number)?.toDouble() ?: return@mapNotNull null
                            px to py
                        }
                        val ok = if (pts != null && pts.size >= 2) {
                            ScreenConnectInjector.get(this).dragPath(pts, dur)
                        } else {
                            ScreenConnectInjector.get(this).drag(
                                call.argument<Double>("x0") ?: 0.0,
                                call.argument<Double>("y0") ?: 0.0,
                                call.argument<Double>("x1") ?: 0.0,
                                call.argument<Double>("y1") ?: 0.0,
                                dur,
                            )
                        }
                        result.success(ok)
                    }
                    "scroll" -> {
                        val ok = ScreenConnectInjector.get(this).scroll(call.argument<Int>("dy") ?: 0)
                        result.success(ok)
                    }
                    "scrollAt" -> {
                        val ok = ScreenConnectInjector.get(this).scrollAt(
                            call.argument<Double>("x") ?: 0.5,
                            call.argument<Double>("y") ?: 0.5,
                            call.argument<Double>("dx") ?: 0.0,
                            call.argument<Double>("dy") ?: 0.0,
                        )
                        result.success(ok)
                    }
                    "nav" -> {
                        val ok = ScreenConnectInjector.get(this).navAction(
                            call.argument<String>("action") ?: ""
                        )
                        result.success(ok)
                    }
                    "checkPermissions" -> result.success(checkSharePermissions())
                    "openAccessibility" -> {
                        startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
                        result.success(true)
                    }
                    "openOverlay" -> {
                        startActivity(Intent(
                            Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                            Uri.parse("package:$packageName"),
                        ))
                        result.success(true)
                    }
                    "openIme" -> {
                        startActivity(Intent(Settings.ACTION_INPUT_METHOD_SETTINGS))
                        result.success(true)
                    }
                    else -> result.notImplemented()
                }
            } catch (e: Exception) {
                result.error("inject", e.message, null)
            }
        }

        // Network candidates for auto-discovery
        MethodChannel(messenger, "screenconnect/net").setMethodCallHandler { call, result ->
            if (call.method == "candidates") {
                result.success(pcCandidates())
            } else {
                result.notImplemented()
            }
        }

        // Keyboard text & special keys via IME
        MethodChannel(messenger, "screenconnect/ime").setMethodCallHandler { call, result ->
            try {
                when (call.method) {
                    "commit" -> {
                        ScreenConnectInjector.get(this).commitText(call.argument<String>("text") ?: "")
                        result.success(true)
                    }
                    "specialKey" -> {
                        ScreenConnectInjector.get(this).sendSpecialKey(call.argument<String>("name") ?: "")
                        result.success(true)
                    }
                    "action" -> {
                        ScreenConnectInjector.get(this).imeAction(call.argument<Int>("action") ?: 0)
                        result.success(true)
                    }
                    else -> result.notImplemented()
                }
            } catch (e: Exception) {
                result.error("ime", e.message, null)
            }
        }

        // Native -> Dart in-app Log screen channel (so all Kotlin diagnostics appear in LogScreen!)
        nativeLogChannel = MethodChannel(messenger, "screenconnect/native_log")
        NativeLogBridge.sink = { level, tag, title, detail ->
            runOnUiThread {
                runCatching {
                    nativeLogChannel?.invokeMethod(
                        "log",
                        mapOf("level" to level, "tag" to tag, "title" to title, "detail" to detail),
                    )
                }
            }
        }
        registerDisplayDiagnostics()

        // Android Virtual Display monitor & offline force-close trigger (scrcpy watchdog)
        MethodChannel(messenger, "screenconnect/vd").setMethodCallHandler { call, result ->
            when (call.method) {
                "list" -> result.success(listExtraDisplays())
                "forceClose" -> {
                    triggerVirtualDisplayKill(result)
                }
                else -> result.notImplemented()
            }
        }

        NativeLogBridge.info("APP", "引擎初始化完成", "displays=${listExtraDisplays().size}")
        Log.i("SC", "configureFlutterEngine complete: all channels registered")
    }

    private fun registerDisplayDiagnostics() {
        if (vdDisplayListener != null) return
        val dm = getSystemService(Context.DISPLAY_SERVICE) as? DisplayManager ?: return
        val listener = object : DisplayManager.DisplayListener {
            override fun onDisplayAdded(displayId: Int) {
                val d = dm.getDisplay(displayId)
                NativeLogBridge.info(
                    "VD",
                    "虚拟屏已创建 #$displayId",
                    "name=${d?.name} flags=${d?.flags} focus=${MyAccessibilityService.dumpWindowFocusDiagnostics()}",
                )
            }
            override fun onDisplayRemoved(displayId: Int) {
                NativeLogBridge.info(
                    "VD",
                    "虚拟屏已移除 #$displayId",
                    "remaining=${listExtraDisplays().size} focus=${MyAccessibilityService.dumpWindowFocusDiagnostics()}",
                )
            }
            override fun onDisplayChanged(displayId: Int) {}
        }
        dm.registerDisplayListener(listener, Handler(Looper.getMainLooper()))
        vdDisplayListener = listener
    }

    override fun onDestroy() {
        vdDisplayListener?.let { l ->
            runCatching {
                (getSystemService(Context.DISPLAY_SERVICE) as? DisplayManager)?.unregisterDisplayListener(l)
            }
        }
        vdDisplayListener = null
        super.onDestroy()
    }

    private fun listExtraDisplays(): List<Map<String, Any>> {
        val dm = getSystemService(Context.DISPLAY_SERVICE) as? DisplayManager ?: return emptyList()
        val out = ArrayList<Map<String, Any>>()
        for (d in dm.displays) {
            if (d.displayId == Display.DEFAULT_DISPLAY) continue
            val mode = d.mode
            out.add(
                mapOf(
                    "id" to d.displayId,
                    "name" to (d.name ?: "VirtualDisplay #${d.displayId}"),
                    "w" to (mode?.physicalWidth ?: 0),
                    "h" to (mode?.physicalHeight ?: 0),
                )
            )
        }
        return out
    }

    private fun triggerVirtualDisplayKill(result: MethodChannel.Result) {
        val before = listExtraDisplays()
        NativeLogBridge.info(
            "VD",
            "手动触发关闭虚拟屏",
            "before=${before.size} wins=[${MyAccessibilityService.dumpWindowFocusDiagnostics()}]",
        )
        // 1. Write the on-device watchdog trigger file (works completely offline without USB/PC!)
        runCatching {
            val dir = getExternalFilesDir(null)
            if (dir != null) {
                dir.mkdirs()
                File(dir, ".kill_vd").writeText(System.currentTimeMillis().toString())
            }
        }.onFailure { NativeLogBridge.warn("VD", "写入 .kill_vd 失败", "${it.message}") }

        // 2. Also stop our own PhoneCastService virtual display if running
        runCatching { PhoneCastService.stop(this) }

        // 3. Pull window/input focus back onto Display 0
        runCatching { window?.decorView?.requestFocus() }

        // 4. Wait briefly for watchdog to kill scrcpy-server, then report remaining displays
        Handler(Looper.getMainLooper()).postDelayed({
            val remaining = listExtraDisplays()
            if (remaining.isEmpty()) {
                runCatching {
                    val dir = getExternalFilesDir(null)
                    if (dir != null) File(dir, ".kill_vd").delete()
                }
            }
            NativeLogBridge.info(
                "VD",
                "关闭虚拟屏结果",
                "after=${remaining.size} wins=[${MyAccessibilityService.dumpWindowFocusDiagnostics()}]",
            )
            result.success(remaining)
        }, 700L)
    }

    private fun checkSharePermissions(): Map<String, Boolean> {
        val a11yViaAm = runCatching {
            val am = getSystemService(Context.ACCESSIBILITY_SERVICE) as? AccessibilityManager
            am?.getEnabledAccessibilityServiceList(AccessibilityServiceInfo.FEEDBACK_ALL_MASK)
                ?.any { it.resolveInfo?.serviceInfo?.packageName == packageName } == true
        }.getOrDefault(false)
        val a11yBound = AccessibilityServiceHelper.service != null
        val a11yEnabled = a11yBound || a11yViaAm || runCatching {
            AccessibilityServiceHelper.isEnabled(this)
        }.getOrDefault(false)
        val overlay = runCatching { Settings.canDrawOverlays(this) }.getOrDefault(false)
        val imeEnabled = runCatching {
            val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
            imm?.enabledInputMethodList?.any { it.packageName == packageName } == true
        }.getOrDefault(false)
        Log.i(
            "SC.Perm",
            "checkSharePermissions: a11y=$a11yEnabled (bound=$a11yBound am=$a11yViaAm) overlay=$overlay ime=$imeEnabled",
        )
        return mapOf(
            "accessibility" to a11yEnabled,
            "accessibilityBound" to a11yBound,
            "overlay" to overlay,
            "imeEnabled" to imeEnabled,
        )
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == REQ_MEDIA_PROJECTION) {
            if (resultCode == Activity.RESULT_OK && data != null) {
                PhoneCastService.start(
                    this,
                    resultCode,
                    data,
                    pendingCastBitrateMbps,
                    pendingCastMaxFps,
                    pendingCastMaxSize,
                )
            } else {
                Log.i("SC", "User cancelled MediaProjection screen/app cast prompt")
                runOnUiThread {
                    runCatching {
                        phoneCastChannel?.invokeMethod(
                            "state",
                            mapOf("state" to "denied", "msg" to "用户取消了投屏授权"),
                        )
                    }
                }
            }
        }
    }

    override fun dispatchTouchEvent(ev: android.view.MotionEvent): Boolean {
        PenStylusPlugin.onMotionEvent(ev, penSink)
        return super.dispatchTouchEvent(ev)
    }

    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        super.onConfigurationChanged(newConfig)
        OrientationMonitor.dispatchIfChanged()
    }

    private fun pcCandidates(): List<String> {
        val out = LinkedHashSet<String>()
        out.add("127.0.0.1")
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        cm?.allNetworks?.forEach { net: Network ->
            val lp: LinkProperties? = cm.getLinkProperties(net)
            lp?.routes?.forEach { route ->
                if (route.hasGateway()) {
                    route.gateway?.hostAddress?.let { out.add(it) }
                }
            }
        }
        out.addAll(listOf("192.168.42.129", "192.168.137.1", "192.168.1.1", "192.168.0.1"))
        return out.toList()
    }
}
