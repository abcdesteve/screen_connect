package com.screenconnect.client

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.ImageView
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

/**
 * Share Mode Floating Windows Manager (`TYPE_APPLICATION_OVERLAY`).
 *
 * When Windows apps are dragged onto (or straddle the edge of) the Parsec VDD
 * virtual screen in Share Mode, the PC streams ONLY the protruding portion of
 * each window. This manager creates/moves/resizes/Z-orders/removes native
 * Android floating overlay windows at the exact matching screen positions and
 * forwards touches on those overlays back to the PC!
 *
 * ONLY used in Share Mode — PC Mirror and Extend modes never touch overlays.
 */
object ShareOverlayManager {
    private const val TAG = "SC.ShareOverlay"

    private data class FloatingWin(
        val id: Long,
        val wm: WindowManager,
        val container: FrameLayout,
        val imageView: ImageView,
        val params: WindowManager.LayoutParams,
        var z: Int,
        var lastBitmap: Bitmap? = null,
    )

    private val mainHandler = Handler(Looper.getMainLooper())
    private val decodeExec = Executors.newSingleThreadExecutor { r ->
        Thread(r, "sc-share-win-decode").apply { isDaemon = true }
    }
    private val windows = ConcurrentHashMap<Long, FloatingWin>()
    @Volatile private var inputCallback: ((Map<String, Any>) -> Unit)? = null

    fun setInputCallback(cb: ((Map<String, Any>) -> Unit)?) {
        inputCallback = cb
    }

    /** Reconcile floating Android overlay windows against PC's latest layout list. */
    fun updateWindows(context: Context, specs: List<Map<String, Any>>) {
        val a11ySvc = AccessibilityServiceHelper.service
        val canAppOverlay = Settings.canDrawOverlays(context)
        if (!canAppOverlay && a11ySvc == null) {
            if (specs.isNotEmpty()) {
                Log.w(TAG, "cannot draw share-mode floating windows: neither overlay permission nor accessibility bound")
            }
            return
        }
        val hostCtx: Context = if (canAppOverlay) context.applicationContext else a11ySvc!!
        val useA11yType = !canAppOverlay
        val wm = hostCtx.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val geo = OrientationMonitor.currentGeometry()
        val screenW = geo.width.coerceAtLeast(1)
        val screenH = geo.height.coerceAtLeast(1)

        mainHandler.post {
            val activeIds = HashSet<Long>()
            val sorted = specs.sortedBy { (it["z"] as? Number)?.toInt() ?: 0 }

            for (spec in sorted) {
                val id = (spec["id"] as? Number)?.toLong() ?: continue
                val nx = ((spec["x"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.0, 1.0)
                val ny = ((spec["y"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.0, 1.0)
                val nw = ((spec["w"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.01, 1.0)
                val nh = ((spec["h"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.01, 1.0)
                val z = (spec["z"] as? Number)?.toInt() ?: 0

                val px = (nx * screenW).toInt()
                val py = (ny * screenH).toInt()
                val pw = (nw * screenW).toInt().coerceAtLeast(32)
                val ph = (nh * screenH).toInt().coerceAtLeast(32)

                activeIds.add(id)
                val existing = windows[id]
                if (existing == null) {
                    val created = createOverlay(hostCtx, wm, useA11yType, id, px, py, pw, ph, z)
                    if (created != null) {
                        windows[id] = created
                        // Keep PC mouse pointer arrow drawn ON TOP of this floating PC window!
                        ScreenConnectInjector.get(context).bringCursorToFront()
                    }
                } else {
                    val p = existing.params
                    if (p.x != px || p.y != py || p.width != pw || p.height != ph) {
                        p.x = px
                        p.y = py
                        p.width = pw
                        p.height = ph
                        runCatching { existing.wm.updateViewLayout(existing.container, p) }
                    }
                    existing.z = z
                }
            }

            // Remove windows that left the virtual display or closed on PC
            val staleIds = windows.keys.filter { it !in activeIds }
            for (sid in staleIds) {
                val removed = windows.remove(sid) ?: continue
                runCatching { removed.wm.removeView(removed.container) }
                removed.lastBitmap?.recycle()
            }
        }
    }

    /** Decode a JPEG frame for `windowId` off-main-thread and render it onto its overlay. */
    fun pushWindowFrame(windowId: Long, jpegBytes: ByteArray) {
        if (!windows.containsKey(windowId) || jpegBytes.isEmpty()) return
        decodeExec.execute {
            val bmp = BitmapFactory.decodeByteArray(jpegBytes, 0, jpegBytes.size) ?: return@execute
            mainHandler.post {
                val win = windows[windowId]
                if (win == null) {
                    bmp.recycle()
                    return@post
                }
                val old = win.lastBitmap
                win.imageView.setImageBitmap(bmp)
                win.lastBitmap = bmp
                if (old != null && old != bmp && !old.isRecycled) {
                    old.recycle()
                }
            }
        }
    }

    /** Dismiss all floating PC window overlays (e.g. leaving Share Mode or disconnect). */
    fun clearAll(context: Context) {
        mainHandler.post {
            for ((_, win) in windows) {
                runCatching { win.wm.removeView(win.container) }
                win.lastBitmap?.recycle()
            }
            windows.clear()
        }
    }

    private fun createOverlay(
        ctx: Context,
        wm: WindowManager,
        useA11yType: Boolean,
        id: Long,
        x: Int,
        y: Int,
        w: Int,
        h: Int,
        z: Int,
    ): FloatingWin? {
        val container = FrameLayout(ctx).apply {
            setBackgroundColor(Color.argb(220, 20, 20, 20))
            elevation = 8f
        }
        val iv = ImageView(ctx).apply {
            scaleType = ImageView.ScaleType.FIT_XY
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
        }
        container.addView(iv)

        // Forward touches on the floating PC window directly back to PC!
        container.setOnTouchListener { v, ev ->
            val vw = v.width.coerceAtLeast(1).toDouble()
            val vh = v.height.coerceAtLeast(1).toDouble()
            val nx = (ev.x / vw).coerceIn(0.0, 1.0)
            val ny = (ev.y / vh).coerceIn(0.0, 1.0)
            val type = when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> "down"
                MotionEvent.ACTION_MOVE -> "move"
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> "up"
                else -> null
            }
            if (type != null) {
                inputCallback?.invoke(
                    mapOf(
                        "id" to id,
                        "type" to type,
                        "x" to nx,
                        "y" to ny,
                        "button" to 1,
                    )
                )
            }
            true
        }

        val type = if (useA11yType) {
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
        } else {
            @Suppress("DEPRECATION")
            WindowManager.LayoutParams.TYPE_SYSTEM_ALERT
        }
        val params = WindowManager.LayoutParams(
            w,
            h,
            type,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            this.x = x
            this.y = y
        }

        return try {
            wm.addView(container, params)
            FloatingWin(id, wm, container, iv, params, z)
        } catch (e: Exception) {
            Log.e(TAG, "addView failed for share window $id: ${e.message}")
            null
        }
    }
}
