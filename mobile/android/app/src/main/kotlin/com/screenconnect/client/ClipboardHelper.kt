package com.screenconnect.client

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * Share-mode clipboard bridge over the 'screenconnect/clipboard'
 * MethodChannel (Dart <-> Kotlin):
 *   'get' -> current clipboard text ("" when absent / non-text)
 *   'set' -> replace the clipboard with plain text
 * All operations use the application context (MyApp.appContext), so the
 * channel keeps working from any thread/activity state. Note: on
 * Android 10+ only the foreground app or the default IME may read the
 * clipboard — background reads return empty while the app is backgrounded.
 */
object ClipboardHelper {

    /** Current primary clip's text, or "" when absent / not coercible. */
    fun getText(context: Context): String {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE)
            as? ClipboardManager ?: return ""
        return cm.primaryClip?.getItemAt(0)?.coerceToText(context)?.toString() ?: ""
    }

    /** Replace the clipboard with [text] (plain-text clip). */
    fun setText(context: Context, text: String) {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE)
            as? ClipboardManager ?: return
        cm.setPrimaryClip(ClipData.newPlainText("screenconnect", text))
    }

    /// 'screenconnect/clipboard' MethodChannel handler ('get' | 'set').
    /// Pure dispatch — exceptions are caught by the caller (MainActivity).
    fun handle(call: MethodCall, result: MethodChannel.Result) {
        val context = MyApp.appContext
        when (call.method) {
            "get" -> result.success(getText(context))
            "set" -> {
                setText(context, call.argument<String>("text") ?: "")
                result.success(true)
            }
            else -> result.notImplemented()
        }
    }
}