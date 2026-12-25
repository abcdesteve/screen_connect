package com.screenconnect.client

import android.content.Context
import android.view.MotionEvent
import io.flutter.plugin.common.EventChannel
import org.json.JSONArray
import org.json.JSONObject

/**
 * Converts MotionEvents (multi-touch finger + stylus incl. MPencil2) to wire JSON.
 *
 * CRITICAL for Windows InjectSyntheticPointerInput / InjectTouchInput:
 * On ACTION_POINTER_DOWN / ACTION_POINTER_UP, ONLY the pointer at `ev.actionIndex`
 * transitions to "down" / "up"; all other active pointers in the same MotionEvent
 * MUST be reported as "move" (otherwise Windows rejects the batch with error 87).
 */
object PenStylusPlugin {

    private const val MAX_POINTERS = 10

    private var appContext: Context? = null
    @Volatile private var streamW: Int = 0
    @Volatile private var streamH: Int = 0

    fun attach(context: Context) {
        appContext = context.applicationContext
    }

    /** Set active stream aspect ratio so touches map 1:1 to BoxFit.contain video rect. */
    fun setStreamSize(w: Int, h: Int) {
        streamW = w.coerceAtLeast(0)
        streamH = h.coerceAtLeast(0)
    }

    private fun bounds(): Pair<Double, Double> {
        val geo = OrientationMonitor.currentGeometry()
        return geo.width.toDouble().coerceAtLeast(1.0) to
            geo.height.toDouble().coerceAtLeast(1.0)
    }

    /** Compute the rendered BoxFit.contain rectangle (ox, oy, rw, rh) inside screen (sw, sh). */
    private fun contentRect(sw: Double, sh: Double): DoubleArray {
        val vw = streamW.toDouble()
        val vh = streamH.toDouble()
        if (vw <= 0.0 || vh <= 0.0) {
            return doubleArrayOf(0.0, 0.0, sw, sh)
        }
        val scale = minOf(sw / vw, sh / vh)
        val rw = (vw * scale).coerceAtLeast(1.0)
        val rh = (vh * scale).coerceAtLeast(1.0)
        val ox = (sw - rw) * 0.5
        val oy = (sh - rh) * 0.5
        return doubleArrayOf(ox, oy, rw, rh)
    }

    private fun tilt(o: JSONObject, ev: MotionEvent, i: Int) {
        val theta = ev.getAxisValue(MotionEvent.AXIS_TILT, i).toDouble()
        val phi = ev.getAxisValue(MotionEvent.AXIS_ORIENTATION, i).toDouble()
        o.put("tiltX", (Math.toDegrees(theta * Math.cos(phi))).coerceIn(-90.0, 90.0))
        o.put("tiltY", (Math.toDegrees(theta * Math.sin(phi))).coerceIn(-90.0, 90.0))
    }

    fun onMotionEvent(ev: MotionEvent, sink: EventChannel.EventSink?) {
        if (sink == null) return
        val action = ev.actionMasked
        val actionIdx = ev.actionIndex
        when (action) {
            MotionEvent.ACTION_DOWN,
            MotionEvent.ACTION_POINTER_DOWN,
            MotionEvent.ACTION_UP,
            MotionEvent.ACTION_POINTER_UP,
            MotionEvent.ACTION_CANCEL,
            MotionEvent.ACTION_MOVE,
            MotionEvent.ACTION_HOVER_ENTER,
            MotionEvent.ACTION_HOVER_MOVE,
            MotionEvent.ACTION_HOVER_EXIT -> Unit
            else -> return
        }
        val (sw, sh) = bounds()
        val rect = contentRect(sw, sh)
        val ox = rect[0]
        val oy = rect[1]
        val rw = rect[2]
        val rh = rect[3]

        val arr = JSONArray()
        val count = minOf(ev.pointerCount, MAX_POINTERS)
        for (i in 0 until count) {
            val perPointerType = when (action) {
                MotionEvent.ACTION_DOWN -> "down"
                MotionEvent.ACTION_POINTER_DOWN -> if (i == actionIdx) "down" else "move"
                MotionEvent.ACTION_UP -> "up"
                MotionEvent.ACTION_POINTER_UP -> if (i == actionIdx) "up" else "move"
                MotionEvent.ACTION_CANCEL -> "cancel"
                MotionEvent.ACTION_MOVE -> "move"
                MotionEvent.ACTION_HOVER_ENTER,
                MotionEvent.ACTION_HOVER_MOVE,
                MotionEvent.ACTION_HOVER_EXIT -> "hover"
                else -> "move"
            }

            val tool = when (ev.getToolType(i)) {
                MotionEvent.TOOL_TYPE_STYLUS -> "pen"
                MotionEvent.TOOL_TYPE_ERASER -> "eraser"
                MotionEvent.TOOL_TYPE_MOUSE -> "mouse"
                else -> "finger"
            }
            val o = JSONObject()
            o.put("id", ev.getPointerId(i))
            o.put("type", perPointerType)
            o.put("tool", tool)
            o.put("x", ((ev.getX(i) - ox) / rw).coerceIn(0.0, 1.0))
            o.put("y", ((ev.getY(i) - oy) / rh).coerceIn(0.0, 1.0))
            o.put("pressure", ev.getPressure(i).toDouble().coerceIn(0.0, 1.0))
            tilt(o, ev, i)
            o.put("orientation", Math.toDegrees(ev.getOrientation(i).toDouble()))
            o.put("buttons", ev.buttonState and 0x7)
            if (tool == "finger" && ev.getToolType(i) == MotionEvent.TOOL_TYPE_FINGER) {
                val ew = ev.getAxisValue(MotionEvent.AXIS_TOUCH_MAJOR, i).toDouble()
                val eh = ev.getAxisValue(MotionEvent.AXIS_TOUCH_MINOR, i).toDouble()
                if (ew > 0 && eh > 0) {
                    o.put("size", JSONArray().put(ew / rw).put(eh / rh))
                }
            }
            arr.put(o)
        }
        val payload = JSONObject()
        payload.put("events", arr)
        runCatching { sink.success(payload.toString()) }
    }
}
