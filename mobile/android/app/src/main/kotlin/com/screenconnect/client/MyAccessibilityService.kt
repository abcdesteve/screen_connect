package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.view.accessibility.AccessibilityEvent

/** Accessibility service bound by ScreenConnectInjector for gesture dispatch. */
class MyAccessibilityService : AccessibilityService() {

    override fun onServiceConnected() {
        super.onServiceConnected()
        AccessibilityServiceHelper.bind(this)
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {}

    override fun onInterrupt() {}

    override fun onUnbind(intent: Intent?): Boolean {
        AccessibilityServiceHelper.unbind()
        return super.onUnbind(intent)
    }
}

/**
 * Minimal IME that commits text forwarded from the PC (share mode).
 * User must switch to this IME in share mode (Settings -> System -> Keyboard).
 */
class ScreenConnectImeService : android.inputmethodservice.InputMethodService() {

    companion object {
        @Volatile private var pendingText: String? = null
        @Volatile private var pendingAction: Int? = null

        @Synchronized
        fun commitPending(text: String) { pendingText = text }

        @Synchronized
        fun performAction(action: Int) { pendingAction = action }

        fun takePending(): Pair<String?, Int?> {
            val t = pendingText
            val a = pendingAction
            pendingText = null
            pendingAction = null
            return t to a
        }
    }

    override fun onStartInputView(info: android.view.inputmethod.EditorInfo?, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        val (text, action) = takePending()
        if (text != null) {
            currentInputConnection?.commitText(text, 1)
        }
        if (action != null) {
            currentInputConnection?.performEditorAction(action)
        }
    }
}