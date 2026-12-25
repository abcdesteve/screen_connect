package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Context
import android.graphics.Path
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.WindowManager

/**
 * Accessibility-backed input injector for share mode:
 *  - virtual cursor overlay (system alert window)
 *  - click/scroll injection via dispatchGesture
 *  - pending-text commit flushes through the IME (ScreenConnectImeService)
 *
 * Bound from MainActivity via the 'screenconnect/inject' MethodChannel.
 */
class ScreenConnectInjector(context: Context) {

    private val appContext = context.applicationContext
    private val handler = Handler(Looper.getMainLooper())
    private var overlay: View? = null
    private var cursorX = -1f
    private var cursorY = -1f

    // ---- virtual cursor overlay -------------------------------------------
    private fun ensureOverlay() {
        if (overlay != null) return
        val wm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val v = object : View(appContext) {
            override fun onDraw(canvas: android.graphics.Canvas) {
                super.onDraw(canvas)
                val cx = cursorX * width
                val cy = cursorY * height
                // white pen cursor with black outline
                canvas.drawCircle(cx, cy, 18f, android.graphics.Paint().apply {
                    color = 0xFFFFFFFF.toInt(); style = android.graphics.Paint.Style.FILL
                })
                canvas.drawCircle(cx, cy, 18f, android.graphics.Paint().apply {
                    color = 0xFF000000.toInt(); style = android.graphics.Paint.Style.STROKE
                    strokeWidth = 3f
                })
            }
        }
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.MATCH_PARENT,
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
            else
                WindowManager.LayoutParams.TYPE_SYSTEM_ALERT,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE,
            PixelFormat.TRANSLUCENT
        )
        params.gravity = Gravity.START or Gravity.TOP
        @Suppress("DEPRECATION")
        wm.addView(v, params)
        overlay = v
    }

    private fun removeOverlay() {
        overlay?.let {
            val wm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
            wm.removeView(it)
        }
        overlay = null
    }

    fun showCursor(x: Double, y: Double) {
        handler.post {
            ensureOverlay()
            cursorX = x.toFloat()
            cursorY = y.toFloat()
            overlay?.invalidate()
        }
    }

    fun hideCursor() = handler.post { removeOverlay() }

    // ---- gesture injection --------------------------------------------------
    private fun svc() = AccessibilityServiceHelper.service

    fun tap(x: Double, y: Double) {
        val service = svc() ?: return
        val path = Path().apply { moveTo(x.toFloat(), y.toFloat()) }
        val stroke = GestureDescription.StrokeDescription(path, 0, 50)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    fun drag(x0: Double, y0: Double, x1: Double, y1: Double) {
        val service = svc() ?: return
        val path = Path().apply {
            moveTo(x0.toFloat(), y0.toFloat())
            lineTo(x1.toFloat(), y1.toFloat())
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 120)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    fun scroll(dy: Int) {
        // emulate a vertical drag: swipe up scrolls content down
        val service = svc() ?: return
        val path = Path().apply {
            moveTo(0.5f, if (dy > 0) 0.8f else 0.2f)
            lineTo(0.5f, if (dy > 0) 0.2f else 0.8f)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, 150)
        service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, handler)
    }

    // ---- keyboard text (via IME) ---------------------------------------------
    fun commitText(text: String) {
        ScreenConnectImeService.commitPending(text)
    }

    fun imeAction(action: Int) {
        ScreenConnectImeService.performAction(action)
    }

    companion object {
        @Volatile
        private var instance: ScreenConnectInjector? = null

        fun get(context: Context): ScreenConnectInjector =
            instance ?: ScreenConnectInjector(context.applicationContext)
                .also { instance = it }
    }
}

object AccessibilityServiceHelper {
    @Volatile var service: AccessibilityService? = null
        private set
    fun bind(svc: AccessibilityService) { service = svc }
    fun unbind() { service = null }

    fun isEnabled(context: Context): Boolean =
        android.provider.Settings.Secure.getInt(
            context.contentResolver,
            android.provider.Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES, 0
        ).toString().contains("com.screenconnect.client/.MyAccessibilityService")
}