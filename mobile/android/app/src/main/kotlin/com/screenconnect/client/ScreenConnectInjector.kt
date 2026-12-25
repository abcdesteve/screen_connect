package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Context
import android.graphics.Path
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.view.WindowManager

/**
 * Accessibility-backed input injector for share mode:
 *  - virtual cursor overlay (`TYPE_APPLICATION_OVERLAY`)
 *  - click / drag / scroll injection via dispatchGesture (using real physical px!)
 *  - keyboard & IME forwarding via ScreenConnectImeService
 */
class ScreenConnectInjector(context: Context) {

    private val appContext = context.applicationContext
    private val handler = Handler(Looper.getMainLooper())
    private var overlay: View? = null
    private var cursorX = -1f
    private var cursorY = -1f

    private fun screenSize(): Pair<Float, Float> {
        val geo = OrientationMonitor.currentGeometry()
        return geo.width.toFloat().coerceAtLeast(1f) to geo.height.toFloat().coerceAtLeast(1f)
    }

    private fun ensureOverlay() {
        if (overlay != null) return
        if (!Settings.canDrawOverlays(appContext)) return
        val wm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val v = object : View(appContext) {
            override fun onDraw(canvas: android.graphics.Canvas) {
                super.onDraw(canvas)
                val cx = cursorX * width
                val cy = cursorY * height
                canvas.drawCircle(cx, cy, 16f, android.graphics.Paint().apply {
                    color = 0xFFFFFFFF.toInt()
                    style = android.graphics.Paint.Style.FILL
                    isAntiAlias = true
                })
                canvas.drawCircle(cx, cy, 16f, android.graphics.Paint().apply {
                    color = 0xFF000000.toInt()
                    style = android.graphics.Paint.Style.STROKE
                    strokeWidth = 3f
                    isAntiAlias = true
                })
            }
        }
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.MATCH_PARENT,
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
            else
                @Suppress("DEPRECATION") WindowManager.LayoutParams.TYPE_SYSTEM_ALERT,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        )
        params.gravity = Gravity.START or Gravity.TOP
        runCatching {
            wm.addView(v, params)
            overlay = v
        }
    }

    private fun removeOverlay() {
        overlay?.let {
            val wm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
            runCatching { wm.removeView(it) }
        }
        overlay = null
    }

    fun showCursor(x: Double, y: Double) {
        handler.post {
            ensureOverlay()
            cursorX = x.toFloat().coerceIn(0f, 1f)
            cursorY = y.toFloat().coerceIn(0f, 1f)
            overlay?.invalidate()
        }
    }

    fun hideCursor() = handler.post { removeOverlay() }

    private fun svc() = AccessibilityServiceHelper.service

    fun tap(nx: Double, ny: Double) {
        val service = svc() ?: return
        val (w, h) = screenSize()
        val px = (nx.toFloat().coerceIn(0f, 1f) * w)
        val py = (ny.toFloat().coerceIn(0f, 1f) * h)
        val path = Path().apply { moveTo(px, py) }
        val stroke = GestureDescription.StrokeDescription(path, 0, 50)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    fun drag(nx0: Double, ny0: Double, nx1: Double, ny1: Double) {
        val service = svc() ?: return
        val (w, h) = screenSize()
        val path = Path().apply {
            moveTo(nx0.toFloat().coerceIn(0f, 1f) * w, ny0.toFloat().coerceIn(0f, 1f) * h)
            lineTo(nx1.toFloat().coerceIn(0f, 1f) * w, ny1.toFloat().coerceIn(0f, 1f) * h)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 120)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    fun scroll(dy: Int) {
        val service = svc() ?: return
        val (w, h) = screenSize()
        val cx = if (cursorX >= 0f) cursorX * w else w * 0.5f
        val cy = if (cursorY >= 0f) cursorY * h else h * 0.5f
        val delta = (h * 0.22f) * (if (dy > 0) 1f else -1f)
        val y0 = (cy + delta * 0.5f).coerceIn(20f, h - 20f)
        val y1 = (cy - delta * 0.5f).coerceIn(20f, h - 20f)
        val path = Path().apply {
            moveTo(cx, y0)
            lineTo(cx, y1)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 140)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    fun scrollAt(nx: Double, ny: Double, dx: Double, dy: Double) {
        val service = svc() ?: return
        val (w, h) = screenSize()
        val cx = (nx.toFloat().coerceIn(0f, 1f) * w)
        val cy = (ny.toFloat().coerceIn(0f, 1f) * h)
        val distY = (h * 0.16f) * dy.toFloat().coerceIn(-3f, 3f)
        val distX = (w * 0.16f) * dx.toFloat().coerceIn(-3f, 3f)
        val x0 = (cx - distX * 0.5f).coerceIn(20f, w - 20f)
        val y0 = (cy - distY * 0.5f).coerceIn(20f, h - 20f)
        val x1 = (cx + distX * 0.5f).coerceIn(20f, w - 20f)
        val y1 = (cy + distY * 0.5f).coerceIn(20f, h - 20f)
        val path = Path().apply {
            moveTo(x0, y0)
            lineTo(x1, y1)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 120)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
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

    fun commitText(text: String) = ScreenConnectImeService.commitPending(text)
    fun sendSpecialKey(name: String) = ScreenConnectImeService.sendSpecialKey(name)
    fun imeAction(action: Int) = ScreenConnectImeService.performAction(action)

    companion object {
        @Volatile private var instance: ScreenConnectInjector? = null

        fun get(context: Context): ScreenConnectInjector =
            instance ?: ScreenConnectInjector(context.applicationContext).also { instance = it }
    }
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
