package com.screenconnect.client

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.security.MessageDigest

/**
 * Bidirectional clipboard helper with listener-based push + SHA-256 dedup
 * and echo suppression (prevents PC <-> Android ping-pong loops).
 */
object ClipboardHelper {
    private const val TAG = "SC.Clipboard"
    private val mainHandler = Handler(Looper.getMainLooper())
    @Volatile private var lastRemoteHash: String = ""
    @Volatile private var lastRemoteTimeMs: Long = 0L
    @Volatile private var lastSentHash: String = ""
    @Volatile private var listenerRegistered = false
    @Volatile private var onChanged: ((String, String) -> Unit)? = null

    private val clipListener = ClipboardManager.OnPrimaryClipChangedListener {
        val text = getText(MyApp.appContext)
        if (text.isEmpty()) return@OnPrimaryClipChangedListener
        val hash = sha256Short(text)
        val now = System.currentTimeMillis()
        if (hash == lastRemoteHash && (now - lastRemoteTimeMs) < 1800L) {
            return@OnPrimaryClipChangedListener
        }
        if (hash == lastSentHash) return@OnPrimaryClipChangedListener
        lastSentHash = hash
        mainHandler.post { onChanged?.invoke(text, hash) }
    }

    fun startListening(cb: ((String, String) -> Unit)?) {
        onChanged = cb
        if (listenerRegistered) return
        val cm = MyApp.appContext.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
            ?: return
        runCatching {
            cm.addPrimaryClipChangedListener(clipListener)
            listenerRegistered = true
        }.onFailure {
            Log.w(TAG, "addPrimaryClipChangedListener failed: ${it.message}")
        }
    }

    fun getText(context: Context): String {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
            ?: return ""
        return runCatching {
            cm.primaryClip?.getItemAt(0)?.coerceToText(context)?.toString() ?: ""
        }.getOrDefault("")
    }

    fun setText(context: Context, text: String, remoteHash: String = "") {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
            ?: return
        val h = remoteHash.ifEmpty { sha256Short(text) }
        lastRemoteHash = h
        lastRemoteTimeMs = System.currentTimeMillis()
        lastSentHash = h
        cm.setPrimaryClip(ClipData.newPlainText("screenconnect", text))
    }

    fun sha256Short(text: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(text.toByteArray(Charsets.UTF_8))
        return digest.take(8).joinToString("") { "%02x".format(it) }
    }

    fun handle(call: MethodCall, result: MethodChannel.Result) {
        val context = MyApp.appContext
        when (call.method) {
            "get" -> {
                val text = getText(context)
                result.success(mapOf("text" to text, "hash" to if (text.isEmpty()) "" else sha256Short(text)))
            }
            "set" -> {
                val text = call.argument<String>("text") ?: ""
                val hash = call.argument<String>("hash") ?: ""
                setText(context, text, hash)
                result.success(true)
            }
            else -> result.notImplemented()
        }
    }
}
