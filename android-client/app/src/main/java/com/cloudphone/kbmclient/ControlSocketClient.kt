package com.cloudphone.kbmclient

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class ControlSocketClient(
    private val wsUrl: String,
    private val httpClient: OkHttpClient,
    private val listener: Listener,
) {
    interface Listener {
        fun onConnected()
        fun onDisconnected(reason: String)
        fun onKbmModeChanged(mode: String)
        fun onProfileChanged(profile: String)
        fun onProfileModeChanged(profileMode: String) {}
        fun onDaemonStatus(ok: Boolean)
        fun onPingMs(rttMs: Long)
    }

    private val scheduler = Executors.newSingleThreadScheduledExecutor()
    private val closedByUser = AtomicBoolean(false)
    @Volatile private var ws: WebSocket? = null
    private var pingTask: ScheduledFuture<*>? = null
    private var reconnectTask: ScheduledFuture<*>? = null

    fun connect() {
        closedByUser.set(false)
        openSocket()
    }

    private fun openSocket() {
        if (closedByUser.get()) return
        val req = Request.Builder().url(wsUrl).build()
        ws = httpClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                listener.onConnected()
                startPingLoop()
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                for (rawLine in text.lineSequence()) {
                    val line = rawLine.trim()
                    when {
                        line.startsWith("KBM_MODE ") ->
                            listener.onKbmModeChanged(line.removePrefix("KBM_MODE ").trim())
                        line.startsWith("MODE ") -> {
                            val mode = line.removePrefix("MODE ").trim()
                            listener.onKbmModeChanged(
                                if (mode == "mouse") "free_cursor" else "camera_lock"
                            )
                        }
                        line.startsWith("PROFILE_MODE ") ->
                            listener.onProfileModeChanged(line.removePrefix("PROFILE_MODE ").trim())
                        line.startsWith("PROFILE ") ->
                            listener.onProfileChanged(line.removePrefix("PROFILE ").trim())
                        line == "DAEMON ok" -> listener.onDaemonStatus(true)
                        line == "DAEMON dead" -> listener.onDaemonStatus(false)
                        line.startsWith("PONG ") -> {
                            val sent = line.removePrefix("PONG ").trim().toLongOrNull()
                            if (sent != null) {
                                val rtt = (System.currentTimeMillis() - sent).coerceAtLeast(0L)
                                listener.onPingMs(rtt)
                            }
                        }
                    }
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(code, reason)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                stopPingLoop()
                listener.onDisconnected(reason.ifBlank { "Closed ($code)" })
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                stopPingLoop()
                listener.onDisconnected(t.message ?: "Connection failed")
                scheduleReconnect()
            }
        })
    }

    fun send(message: String): Boolean {
        return ws?.send(message) ?: false
    }

    private fun startPingLoop() {
        stopPingLoop()
        pingTask = scheduler.scheduleAtFixedRate({
            ws?.send("PING ${System.currentTimeMillis()}")
        }, 500L, 2000L, TimeUnit.MILLISECONDS)
    }

    private fun stopPingLoop() {
        pingTask?.cancel(false)
        pingTask = null
    }

    private fun scheduleReconnect() {
        if (closedByUser.get()) return
        reconnectTask?.cancel(false)
        reconnectTask = scheduler.schedule({
            if (!closedByUser.get()) openSocket()
        }, 1200L, TimeUnit.MILLISECONDS)
    }

    fun close() {
        closedByUser.set(true)
        stopPingLoop()
        reconnectTask?.cancel(false)
        try {
            ws?.send("{\"type\":\"reset\"}")
        } catch (_: Throwable) {
        }
        ws?.close(1000, "client exit")
        ws = null
        scheduler.shutdownNow()
    }
}
