package com.screenconnect.client

import android.content.Context
import android.util.DisplayMetrics
import android.view.MotionEvent
import io.flutter.plugin.common.EventChannel
import org.json.JSONArray
import org.json.JSONObject

/**
 * Converts MotionEvents (finger + stylus incl. MPencil2) to the wire JSON
 * used by the PC side (see docs/PROTOCOL.md). UI-thread only.
 */
object PenStylusPlugin {

    private const val MAX_POINTERS = 16

    private var appContext: Context? = null

    fun attach(context: Context) {
        appContext = context.applicationContext
    }

    private fun bounds(): Pair<Double, Double> {
        appContext?.resources?.displayMetrics?.let {
            return it.widthPixels.toDouble().coerceAtLeast(1.0) to
                it.heightPixels.toDouble().coerceAtLeast(1.0)
        }
        // Unlikely fallback: 1080p portrait
        return 1080.0 to 1920.0
    }

    /**
     * tiltX/tiltY in degrees from the pen geometry:
     *   theta = AXIS_TILT          (angle pen vs. screen normal, 0..PI/2 rad)
     *   phi   = AXIS_ORIENTATION   (pen rotation around the normal, rad)
     *   tiltX = RAD2DEG(theta * cos(phi))
     *   tiltY = RAD2DEG(theta * sin(phi))
     * Valid for contact and hover (AXIS_TILT/AXIS_ORIENTATION are reported
     * for hover too); 0 when the axis is absent (finger / plain mouse).
     */
    private fun tilt(o: JSONObject, ev: MotionEvent, i: Int) {
        val theta = ev.getAxisValue(MotionEvent.AXIS_TILT, i).toDouble()
        val phi = ev.getAxisValue(MotionEvent.AXIS_ORIENTATION, i).toDouble()
        o.put("tiltX", (Math.toDegrees(theta * Math.cos(phi))).coerceIn(-90.0, 90.0))
        o.put("tiltY", (Math.toDegrees(theta * Math.sin(phi))).coerceIn(-90.0, 90.0))
    }

    fun onMotionEvent(ev: MotionEvent, sink: EventChannel.EventSink?) {
        if (sink == null) return
        val type = when (ev.actionMasked) {
            MotionEvent.ACTION_DOWN, MotionEvent.ACTION_POINTER_DOWN -> "down"
            MotionEvent.ACTION_UP, MotionEvent.ACTION_POINTER_UP -> "up"
            MotionEvent.ACTION_CANCEL -> "cancel"
            MotionEvent.ACTION_MOVE -> "move"
            MotionEvent.ACTION_HOVER_ENTER, MotionEvent.ACTION_HOVER_MOVE,
            MotionEvent.ACTION_HOVER_EXIT -> "hover"
            else -> return
        }
        val (w, h) = bounds()

        val arr = JSONArray()
        val count = minOf(ev.pointerCount, MAX_POINTERS)
        for (i in 0 until count) {
            val tool = when (ev.getToolType(i)) {
                MotionEvent.TOOL_TYPE_STYLUS -> "pen"
                MotionEvent.TOOL_TYPE_ERASER -> "eraser"
                MotionEvent.TOOL_TYPE_MOUSE -> "mouse"
                else -> "finger"
            }
            val o = JSONObject()
            o.put("id", ev.getPointerId(i))
            o.put("type", type)
            o.put("tool", tool)
            o.put("x", (ev.getX(i) / w).coerceIn(0.0, 1.0))
            o.put("y", (ev.getY(i) / h).coerceIn(0.0, 1.0))
            o.put("pressure", ev.getPressure(i).toDouble().coerceIn(0.0, 1.0))
            tilt(o, ev, i)
            o.put("orientation", Math.toDegrees(ev.getOrientation(i).toDouble()))
            // ButtonState (not metaState): primary=1, secondary/barrel=2,
            // tertiary=4. Reported for every tool so the PC side can map
            // the pen barrel button to right-button semantics; absent
            // buttons are simply 0.
            o.put("buttons", ev.getButtonState() and 0x7)
            // Finger contact area (major/minor axes). Sent NORMALIZED like
            // the coordinates so the PC side can scale it to physical px;
            // pen/mouse report no size (null on the wire).
            if (tool == "finger" && ev.getToolType(i) == MotionEvent.TOOL_TYPE_FINGER) {
                val ew = ev.getAxisValue(MotionEvent.AXIS_TOUCH_MAJOR, i).toDouble()
                val eh = ev.getAxisValue(MotionEvent.AXIS_TOUCH_MINOR, i).toDouble()
                if (ew > 0 && eh > 0) {
                    o.put("size", JSONArray().put(ew / w).put(eh / h))
                }
            }
            arr.put(o)
        }
        val payload = JSONObject()
        payload.put("events", arr)
        runCatching { sink.success(payload.toString()) }
    }
}