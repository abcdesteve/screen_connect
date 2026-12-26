package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.View
import android.view.WindowManager

/**
 * Accessibility-backed input injector for Share Mode & native Phone Cast:
 *  - Virtual mouse pointer overlay: prefers `TYPE_ACCESSIBILITY_OVERLAY` (needs ONLY
 *    Accessibility enabled — zero extra overlay permission required, immune to Android 12-17
 *    untrusted-overlay occlusion) and falls back to `TYPE_APPLICATION_OVERLAY` if needed.
 *  - Click / long-press / curved multi-point drag / scroll / global nav via `dispatchGesture`
 *    with strict physical-pixel bounds clamping (`0 .. w-1`, `0 .. h-1`).
 *  - Keyboard & IME forwarding via `ScreenConnectImeService`.
 */
class ScreenConnectInjector(context: Context) {

    companion object {
        private const val TAG = "SC.Inject"
        @Volatile private var instance: ScreenConnectInjector? = null

        fun get(context: Context): ScreenConnectInjector =
            instance ?: ScreenConnectInjector(context.applicationContext).also { instance = it }
    }

    private val appContext = context.applicationContext
    private val handler = Handler(Looper.getMainLooper())

    private var overlayView: View? = null
    private var overlayWm: WindowManager? = null
    private var overlayParams: WindowManager.LayoutParams? = null
    private var overlayUsesA11y: Boolean = false
    private var cursorVisible: Boolean = false
    private var cursorX: Float = 0.5f
    private var cursorY: Float = 0.5f
    private var lastWarnMs: Long = 0L

    private fun screenSize(): Pair<Float, Float> {
        val geo = OrientationMonitor.currentGeometry()
        return geo.width.toFloat().coerceAtLeast(1f) to geo.height.toFloat().coerceAtLeast(1f)
    }

    private fun warnThrottled(msg: String) {
        val now = System.currentTimeMillis()
        if (now - lastWarnMs >= 2000L) {
            lastWarnMs = now
            Log.w(TAG, msg)
        }
    }

    /** Custom crisp mouse pointer arrow whose tip hotspot is at `(0, 0)`. */
    private class PointerCursorView(context: Context) : View(context) {
        private val density = context.resources.displayMetrics.density
        private val arrowPath = Path()
        private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = 0xFF1A1A1A.toInt()
            style = Paint.Style.FILL
        }
        private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = 0xFFFFFFFF.toInt()
            style = Paint.Style.STROKE
            strokeWidth = 2.2f * density
            strokeJoin = Paint.Join.ROUND
            strokeCap = Paint.Cap.ROUND
        }

        init {
            val s = density
            arrowPath.moveTo(2f * s, 2f * s)
            arrowPath.lineTo(2f * s, 24f * s)
            arrowPath.lineTo(8.5f * s, 18.5f * s)
            arrowPath.lineTo(13.5f * s, 27.5f * s)
            arrowPath.lineTo(17f * s, 25.5f * s)
            arrowPath.lineTo(12f * s, 16.5f * s)
            arrowPath.lineTo(19.5f * s, 16.5f * s)
            arrowPath.close()
        }

        override fun onDraw(canvas: Canvas) {
            super.onDraw(canvas)
            canvas.drawPath(arrowPath, fillPaint)
            canvas.drawPath(arrowPath, strokePaint)
        }
    }

    private fun ensureOverlay(px: Int, py: Int): Boolean {
        val a11ySvc = AccessibilityServiceHelper.service
        // If we previously fell back to TYPE_APPLICATION_OVERLAY and Accessibility is now bound,
        // upgrade to TYPE_ACCESSIBILITY_OVERLAY so it renders above system bars on Android 12-17.
        if (overlayView != null && !overlayUsesA11y && a11ySvc != null) {
            removeOverlayLocked()
        }
        if (overlayView != null) return true

        val (ctx, wm, winType, usesA11y) = when {
            a11ySvc != null -> Quad(
                a11ySvc,
                a11ySvc.getSystemService(Context.WINDOW_SERVICE) as WindowManager,
                WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
                true,
            )
            Settings.canDrawOverlays(appContext) -> Quad(
                appContext,
                appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager,
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                else
                    @Suppress("DEPRECATION") WindowManager.LayoutParams.TYPE_SYSTEM_ALERT,
                false,
            )
            else -> {
                warnThrottled("Cannot show cursor: AccessibilityService not bound and overlay permission denied")
                return false
            }
        }

        val sizePx = (32f * ctx.resources.displayMetrics.density).toInt().coerceAtLeast(48)
        val view = PointerCursorView(ctx)
        val params = WindowManager.LayoutParams(
            sizePx,
            sizePx,
            winType,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = px
            y = py
        }

        return try {
            wm.addView(view, params)
            overlayView = view
            overlayWm = wm
            overlayParams = params
            overlayUsesA11y = usesA11y
            Log.i(TAG, "Cursor overlay attached (type=${if (usesA11y) "ACCESSIBILITY" else "APP_OVERLAY"}) at ($px,$py)")
            true
        } catch (e: Exception) {
            Log.e(TAG, "Failed to attach cursor overlay (a11y=$usesA11y): ${e.message}", e)
            // If TYPE_ACCESSIBILITY_OVERLAY threw for any reason, retry with TYPE_APPLICATION_OVERLAY
            if (usesA11y && Settings.canDrawOverlays(appContext)) {
                val appWm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
                val fallbackView = PointerCursorView(appContext)
                params.type = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                else
                    @Suppress("DEPRECATION") WindowManager.LayoutParams.TYPE_SYSTEM_ALERT
                try {
                    appWm.addView(fallbackView, params)
                    overlayView = fallbackView
                    overlayWm = appWm
                    overlayParams = params
                    overlayUsesA11y = false
                    Log.i(TAG, "Cursor overlay attached via APP_OVERLAY fallback")
                    return true
                } catch (e2: Exception) {
                    Log.e(TAG, "APP_OVERLAY fallback also failed: ${e2.message}", e2)
                }
            }
            false
        }
    }

    private fun removeOverlayLocked() {
        val v = overlayView
        val wm = overlayWm
        overlayView = null
        overlayWm = null
        overlayParams = null
        overlayUsesA11y = false
        if (v != null && wm != null) {
            runCatching { wm.removeViewImmediate(v) }
                .onFailure { runCatching { wm.removeView(v) } }
        }
    }

    fun onAccessibilityConnected() {
        handler.post {
            if (cursorVisible) {
                val (w, h) = screenSize()
                val px = (cursorX * (w - 1f)).toInt().coerceIn(0, (w - 1f).toInt())
                val py = (cursorY * (h - 1f)).toInt().coerceIn(0, (h - 1f).toInt())
                ensureOverlay(px, py)
            }
        }
    }

    fun onAccessibilityDisconnected() {
        handler.post {
            if (overlayUsesA11y) {
                removeOverlayLocked()
            }
        }
    }

    fun showCursor(x: Double, y: Double): Boolean {
        val nx = x.toFloat().coerceIn(0f, 1f)
        val ny = y.toFloat().coerceIn(0f, 1f)
        val hasTarget = AccessibilityServiceHelper.service != null || Settings.canDrawOverlays(appContext)
        handler.post {
            cursorVisible = true
            cursorX = nx
            cursorY = ny
            val (w, h) = screenSize()
            val px = (nx * (w - 1f)).toInt().coerceIn(0, (w - 1f).toInt())
            val py = (ny * (h - 1f)).toInt().coerceIn(0, (h - 1f).toInt())
            if (!ensureOverlay(px, py)) return@post
            val v = overlayView ?: return@post
            val p = overlayParams ?: return@post
            val wm = overlayWm ?: return@post
            if (p.x != px || p.y != py) {
                p.x = px
                p.y = py
                runCatching { wm.updateViewLayout(v, p) }
                    .onFailure {
                        Log.w(TAG, "updateViewLayout failed (${it.message}); recreating cursor")
                        removeOverlayLocked()
                        ensureOverlay(px, py)
                    }
            }
        }
        return hasTarget
    }

    fun hideCursor() {
        handler.post {
            cursorVisible = false
            removeOverlayLocked()
        }
    }

    /** Ensure the pointer overlay stays above newly added Share-mode floating PC windows. */
    fun bringCursorToFront() {
        handler.post {
            if (!cursorVisible) return@post
            val (w, h) = screenSize()
            val px = (cursorX * (w - 1f)).toInt().coerceIn(0, (w - 1f).toInt())
            val py = (cursorY * (h - 1f)).toInt().coerceIn(0, (h - 1f).toInt())
            removeOverlayLocked()
            ensureOverlay(px, py)
        }
    }

    private fun svc(): AccessibilityService? {
        val s = AccessibilityServiceHelper.service
        if (s == null) {
            warnThrottled("AccessibilityService NOT bound — toggle ScreenConnect Accessibility OFF/ON in Android Settings")
        }
        return s
    }

    private fun dispatch(service: AccessibilityService, desc: GestureDescription, label: String) {
        handler.post {
            val accepted = service.dispatchGesture(
                desc,
                object : AccessibilityService.GestureResultCallback() {
                    override fun onCancelled(gestureDescription: GestureDescription?) {
                        Log.w(TAG, "dispatchGesture($label) cancelled by system")
                    }
                },
                handler,
            )
            if (!accepted) {
                Log.w(TAG, "dispatchGesture($label) rejected (returned false)")
            }
        }
    }

    fun tap(nx: Double, ny: Double): Boolean {
        val service = svc() ?: return false
        val (w, h) = screenSize()
        val px = (nx.toFloat().coerceIn(0f, 1f) * (w - 1f)).coerceIn(0f, w - 1f)
        val py = (ny.toFloat().coerceIn(0f, 1f) * (h - 1f)).coerceIn(0f, h - 1f)
        val path = Path().apply {
            moveTo(px, py)
            lineTo((px + 0.5f).coerceAtMost(w - 1f), (py + 0.5f).coerceAtMost(h - 1f))
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 40)
        dispatch(service, GestureDescription.Builder().addStroke(stroke).build(), "tap($px,$py)")
        return true
    }

    fun longPress(nx: Double, ny: Double, durationMs: Long = 600L): Boolean {
        val service = svc() ?: return false
        val (w, h) = screenSize()
        val px = (nx.toFloat().coerceIn(0f, 1f) * (w - 1f)).coerceIn(0f, w - 1f)
        val py = (ny.toFloat().coerceIn(0f, 1f) * (h - 1f)).coerceIn(0f, h - 1f)
        val dur = durationMs.coerceIn(450L, 2500L)
        val path = Path().apply {
            moveTo(px, py)
            lineTo((px + 0.5f).coerceAtMost(w - 1f), (py + 0.5f).coerceAtMost(h - 1f))
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, dur)
        dispatch(service, GestureDescription.Builder().addStroke(stroke).build(), "longPress(${dur}ms)")
        return true
    }

    fun drag(nx0: Double, ny0: Double, nx1: Double, ny1: Double, durationMs: Long = 160L): Boolean {
        return dragPath(listOf(nx0 to ny0, nx1 to ny1), durationMs)
    }

    fun dragPath(points: List<Pair<Double, Double>>, durationMs: Long = 180L): Boolean {
        val service = svc() ?: return false
        if (points.size < 2) return false
        val (w, h) = screenSize()
        val path = Path()
        points.forEachIndexed { idx, (nx, ny) ->
            val px = (nx.toFloat().coerceIn(0f, 1f) * (w - 1f)).coerceIn(0f, w - 1f)
            val py = (ny.toFloat().coerceIn(0f, 1f) * (h - 1f)).coerceIn(0f, h - 1f)
            if (idx == 0) path.moveTo(px, py) else path.lineTo(px, py)
        }
        val dur = durationMs.coerceIn(80L, 1200L)
        val stroke = GestureDescription.StrokeDescription(path, 0, dur)
        dispatch(service, GestureDescription.Builder().addStroke(stroke).build(), "drag(${points.size}pts,${dur}ms)")
        return true
    }

    fun scroll(dy: Int): Boolean {
        val service = svc() ?: return false
        val (w, h) = screenSize()
        val cx = (if (cursorX >= 0f) cursorX * (w - 1f) else w * 0.5f).coerceIn(10f, (w - 10f).coerceAtLeast(10f))
        val cy = (if (cursorY >= 0f) cursorY * (h - 1f) else h * 0.5f).coerceIn(10f, (h - 10f).coerceAtLeast(10f))
        val delta = (h * 0.22f) * (if (dy > 0) 1f else -1f)
        val y0 = (cy - delta * 0.5f).coerceIn(20f, (h - 20f).coerceAtLeast(20f))
        val y1 = (cy + delta * 0.5f).coerceIn(20f, (h - 20f).coerceAtLeast(20f))
        val path = Path().apply {
            moveTo(cx, y0)
            lineTo(cx, y1)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 140)
        dispatch(service, GestureDescription.Builder().addStroke(stroke).build(), "scroll($dy)")
        return true
    }

    fun scrollAt(nx: Double, ny: Double, dx: Double, dy: Double): Boolean {
        val service = svc() ?: return false
        val (w, h) = screenSize()
        val cx = (nx.toFloat().coerceIn(0f, 1f) * (w - 1f)).coerceIn(10f, (w - 10f).coerceAtLeast(10f))
        val cy = (ny.toFloat().coerceIn(0f, 1f) * (h - 1f)).coerceIn(10f, (h - 10f).coerceAtLeast(10f))
        val distY = (h * 0.16f) * dy.toFloat().coerceIn(-3f, 3f)
        val distX = (w * 0.16f) * dx.toFloat().coerceIn(-3f, 3f)
        val x0 = (cx - distX * 0.5f).coerceIn(20f, (w - 20f).coerceAtLeast(20f))
        val y0 = (cy - distY * 0.5f).coerceIn(20f, (h - 20f).coerceAtLeast(20f))
        val x1 = (cx + distX * 0.5f).coerceIn(20f, (w - 20f).coerceAtLeast(20f))
        val y1 = (cy + distY * 0.5f).coerceIn(20f, (h - 20f).coerceAtLeast(20f))
        val path = Path().apply {
            moveTo(x0, y0)
            lineTo(x1, y1)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 120)
        dispatch(service, GestureDescription.Builder().addStroke(stroke).build(), "scrollAt")
        return true
    }

    fun navAction(action: String): Boolean {
        val service = svc() ?: return false
        val code = when (action) {
            "back" -> AccessibilityService.GLOBAL_ACTION_BACK
            "home" -> AccessibilityService.GLOBAL_ACTION_HOME
            "recents" -> AccessibilityService.GLOBAL_ACTION_RECENTS
            else -> return false
        }
        return service.performGlobalAction(code)
    }

    fun commitText(text: String): Boolean {
        if (ScreenConnectImeService.commitIfActive(text)) return true
        return MyAccessibilityService.injectTextViaAccessibility(text)
    }

    fun sendSpecialKey(name: String): Boolean {
        if (ScreenConnectImeService.sendSpecialKeyIfActive(name)) return true
        return MyAccessibilityService.sendSpecialKeyViaAccessibility(name)
    }

    fun imeAction(action: Int): Boolean = ScreenConnectImeService.performActionIfActive(action)

    private data class Quad<A, B, C, D>(val first: A, val second: B, val third: C, val fourth: D)
}

object AccessibilityServiceHelper {
    @Volatile var service: AccessibilityService? = null
        private set

    fun bind(svc: AccessibilityService) { service = svc }
    fun unbind() { service = null }

    fun isEnabled(context: Context): Boolean {
        if (service != null) return true
        val enabled = Settings.Secure.getString(
            context.contentResolver,
            Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES,
        ) ?: return false
        return enabled.contains("com.screenconnect.client") &&
            enabled.contains("MyAccessibilityService")
    }
}
