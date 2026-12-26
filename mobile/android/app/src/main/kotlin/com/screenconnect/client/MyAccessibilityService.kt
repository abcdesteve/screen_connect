package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.inputmethodservice.InputMethodService
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.KeyEvent
import android.view.accessibility.AccessibilityEvent
import java.lang.ref.WeakReference

/**
 * Accessibility service bound by ScreenConnectInjector for:
 *  1. Share-mode gesture dispatch (tap / drag / scroll)
 *  2. Input focus detection: tracks when an editable text field on Android
 *     gains/loses focus and notifies PC so Windows keyboard input routes to
 *     Android seamlessly!
 */
class MyAccessibilityService : AccessibilityService() {

    companion object {
        @Volatile var focusListener: ((Boolean) -> Unit)? = null
        @Volatile private var lastEditable: Boolean = false
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        AccessibilityServiceHelper.bind(this)
        ScreenConnectInjector.get(this).onAccessibilityConnected()
        Log.i("SC.A11y", "AccessibilityService connected (canPerformGestures)")
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event == null) return
        when (event.eventType) {
            AccessibilityEvent.TYPE_VIEW_FOCUSED,
            AccessibilityEvent.TYPE_VIEW_CLICKED,
            AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED -> {
                val src = event.source
                val editable = src?.isEditable == true
                if (editable != lastEditable) {
                    lastEditable = editable
                    focusListener?.invoke(editable)
                }
                @Suppress("DEPRECATION")
                src?.recycle()
            }
        }
    }

    override fun onInterrupt() {}

    override fun onUnbind(intent: Intent?): Boolean {
        ScreenConnectInjector.get(this).onAccessibilityDisconnected()
        AccessibilityServiceHelper.unbind()
        lastEditable = false
        Log.w("SC.A11y", "AccessibilityService unbound")
        return super.onUnbind(intent)
    }
}

/**
 * Live IME service for Share Mode keyboard & Chinese text injection.
 * Keeps a weak reference to the active instance so text/keys commit
 * IMMEDIATELY via currentInputConnection (instead of waiting for onStartInputView).
 */
class ScreenConnectImeService : InputMethodService() {

    companion object {
        private val mainHandler = Handler(Looper.getMainLooper())
        @Volatile private var activeRef: WeakReference<ScreenConnectImeService>? = null
        @Volatile private var pendingText: String? = null
        @Volatile private var pendingAction: Int? = null

        fun commitPending(text: String) {
            if (text.isEmpty()) return
            mainHandler.post {
                val svc = activeRef?.get()
                val ic = svc?.currentInputConnection
                if (ic != null) {
                    ic.commitText(text, 1)
                } else {
                    pendingText = (pendingText ?: "") + text
                }
            }
        }

        fun sendSpecialKey(name: String) {
            mainHandler.post {
                val svc = activeRef?.get()
                val ic = svc?.currentInputConnection ?: return@post
                when (name) {
                    "Backspace" -> ic.deleteSurroundingText(1, 0)
                    "Enter" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_ENTER))
                    "Space" -> ic.commitText(" ", 1)
                    "Tab" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_TAB))
                    "Escape" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_ESCAPE))
                    "ArrowUp" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_UP))
                    "ArrowDown" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_DOWN))
                    "ArrowLeft" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_LEFT))
                    "ArrowRight" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_RIGHT))
                }
            }
        }

        fun performAction(action: Int) {
            mainHandler.post {
                val svc = activeRef?.get()
                val ic = svc?.currentInputConnection
                if (ic != null) {
                    ic.performEditorAction(action)
                } else {
                    pendingAction = action
                }
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        activeRef = WeakReference(this)
    }

    override fun onDestroy() {
        if (activeRef?.get() === this) {
            activeRef = null
        }
        super.onDestroy()
    }

    override fun onStartInput(attribute: android.view.inputmethod.EditorInfo?, restarting: Boolean) {
        super.onStartInput(attribute, restarting)
        activeRef = WeakReference(this)
        flushPending()
    }

    override fun onStartInputView(info: android.view.inputmethod.EditorInfo?, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        activeRef = WeakReference(this)
        flushPending()
    }

    private fun flushPending() {
        val ic = currentInputConnection ?: return
        val t = pendingText
        val a = pendingAction
        pendingText = null
        pendingAction = null
        if (!t.isNullOrEmpty()) {
            ic.commitText(t, 1)
        }
        if (a != null) {
            ic.performEditorAction(a)
        }
    }
}
