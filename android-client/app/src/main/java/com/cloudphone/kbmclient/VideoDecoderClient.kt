package com.cloudphone.kbmclient

import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import java.nio.ByteBuffer
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Hardware H.264 Annex-B decoder streaming from server.py `/video` WebSocket directly to Surface.
 *
 * Wire format (matches server.py ScrcpyVideoStreamer):
 *   0x00 + payload : H.264 delta (P-frame)
 *   0x01 + payload : H.264 keyframe (SPS+PPS+[SEI]+IDR)
 *   0x02 + payload : Opus audio packet (48kHz stereo, 20ms)
 *   0x03 + payload : OpusHead config (19 bytes)
 */
class VideoDecoderClient(
    private val wsUrl: String,
    private val httpClient: OkHttpClient,
    private val surface: Surface,
    private val audioPlayer: OpusAudioPlayer,
    private val listener: Listener,
) {
    interface Listener {
        fun onVideoSizeChanged(width: Int, height: Int)
        fun onFpsUpdated(fps: Int)
        fun onStreamStatus(status: String)
    }

    private data class VideoPacket(val isKey: Boolean, val data: ByteArray)

    private val running = AtomicBoolean(false)
    private val waitingForKey = AtomicBoolean(true)
    private val videoQueue = LinkedBlockingQueue<VideoPacket>(18)
    private val scheduler = Executors.newSingleThreadScheduledExecutor()

    @Volatile private var ws: WebSocket? = null
    @Volatile private var codec: MediaCodec? = null
    @Volatile private var decoderThread: Thread? = null
    private var reconnectTask: ScheduledFuture<*>? = null

    fun start() {
        if (!running.compareAndSet(false, true)) return
        decoderThread = Thread(::decoderLoop, "VideoDecoderClient").apply {
            isDaemon = true
            start()
        }
        openSocket()
    }

    private fun openSocket() {
        if (!running.get()) return
        listener.onStreamStatus("Connecting video...")
        val req = Request.Builder().url(wsUrl).build()
        ws = httpClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                waitingForKey.set(true)
                listener.onStreamStatus("Video connected")
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                if (bytes.size <= 1) return
                val type = bytes[0].toInt() and 0xFF
                val payload = bytes.substring(1).toByteArray()
                when (type) {
                    3 -> audioPlayer.configure(payload)
                    2 -> audioPlayer.enqueuePacket(payload)
                    1 -> {
                        // Drain stale frames so decoder snaps straight to fresh IDR
                        videoQueue.clear()
                        waitingForKey.set(false)
                        videoQueue.offer(VideoPacket(true, payload))
                    }
                    0 -> {
                        if (waitingForKey.get()) return
                        if (!videoQueue.offer(VideoPacket(false, payload))) {
                            // Strict GOP integrity: never decode deltas after any backlog drop
                            videoQueue.clear()
                            waitingForKey.set(true)
                        }
                    }
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                waitingForKey.set(true)
                listener.onStreamStatus("Video closed ($code)")
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                waitingForKey.set(true)
                listener.onStreamStatus("Video reconnecting...")
                scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        if (!running.get()) return
        reconnectTask?.cancel(false)
        reconnectTask = scheduler.schedule({
            if (running.get()) openSocket()
        }, 1200L, TimeUnit.MILLISECONDS)
    }

    private fun extractSpsPps(annexB: ByteArray): Pair<ByteArray?, ByteArray?> {
        val starts = mutableListOf<Pair<Int, Int>>() // (nalStart, nalLenStart)
        var i = 0
        while (i + 3 < annexB.size) {
            if (annexB[i].toInt() == 0 && annexB[i + 1].toInt() == 0) {
                if (annexB[i + 2].toInt() == 1) {
                    starts.add(i to (i + 3))
                    i += 3
                    continue
                }
                if (i + 4 < annexB.size && annexB[i + 2].toInt() == 0 && annexB[i + 3].toInt() == 1) {
                    starts.add(i to (i + 4))
                    i += 4
                    continue
                }
            }
            i++
        }
        var sps: ByteArray? = null
        var pps: ByteArray? = null
        for (idx in starts.indices) {
            val (startCodePos, bodyPos) = starts[idx]
            val endPos = if (idx + 1 < starts.size) starts[idx + 1].first else annexB.size
            if (bodyPos >= endPos) continue
            val nalType = annexB[bodyPos].toInt() and 0x1F
            if (nalType == 7) {
                sps = annexB.copyOfRange(startCodePos, endPos)
            } else if (nalType == 8) {
                pps = annexB.copyOfRange(startCodePos, endPos)
            }
        }
        return sps to pps
    }

    private fun configureDecoder(sps: ByteArray?, pps: ByteArray?): MediaCodec {
        releaseCodec()
        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, 1280, 720)
        if (sps != null) format.setByteBuffer("csd-0", ByteBuffer.wrap(sps))
        if (pps != null) format.setByteBuffer("csd-1", ByteBuffer.wrap(pps))
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
        }
        format.setInteger(MediaFormat.KEY_PRIORITY, 0) // realtime priority hint
        val mc = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        mc.configure(format, surface, null, 0)
        mc.start()
        codec = mc
        return mc
    }

    private fun decoderLoop() {
        val info = MediaCodec.BufferInfo()
        var fpsFrames = 0
        var fpsWindowMs = SystemClock.elapsedRealtime()

        while (running.get()) {
            try {
                val pkt = videoQueue.poll(25L, TimeUnit.MILLISECONDS)
                var mc = codec
                if (pkt != null) {
                    if (pkt.isKey && mc == null) {
                        val (sps, pps) = extractSpsPps(pkt.data)
                        mc = configureDecoder(sps, pps)
                    } else if (mc == null) {
                        continue
                    }

                    val inIdx = mc.dequeueInputBuffer(8_000L)
                    if (inIdx >= 0) {
                        val inBuf = mc.getInputBuffer(inIdx)
                        if (inBuf != null) {
                            inBuf.clear()
                            if (pkt.data.size > inBuf.capacity()) {
                                waitingForKey.set(true)
                                mc.queueInputBuffer(inIdx, 0, 0, 0L, 0)
                            } else {
                                inBuf.put(pkt.data)
                                val flags = if (pkt.isKey) MediaCodec.BUFFER_FLAG_KEY_FRAME else 0
                                mc.queueInputBuffer(
                                    inIdx,
                                    0,
                                    pkt.data.size,
                                    SystemClock.elapsedRealtimeNanos() / 1000L,
                                    flags
                                )
                            }
                        }
                    } else if (!pkt.isKey) {
                        // Input stalled -> drop deltas until next IDR
                        waitingForKey.set(true)
                    }
                }

                mc = codec ?: continue
                while (running.get()) {
                    val outIdx = mc.dequeueOutputBuffer(info, 0L)
                    when {
                        outIdx >= 0 -> {
                            mc.releaseOutputBuffer(outIdx, true)
                            fpsFrames++
                            val now = SystemClock.elapsedRealtime()
                            val elapsed = now - fpsWindowMs
                            if (elapsed >= 1000L) {
                                val fps = ((fpsFrames * 1000L) / elapsed).toInt()
                                fpsFrames = 0
                                fpsWindowMs = now
                                listener.onFpsUpdated(fps)
                            }
                        }
                        outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                            val outFmt = mc.outputFormat
                            val hasCrop = outFmt.containsKey("crop-right") && outFmt.containsKey("crop-left") &&
                                outFmt.containsKey("crop-bottom") && outFmt.containsKey("crop-top")
                            val w = if (hasCrop) {
                                outFmt.getInteger("crop-right") - outFmt.getInteger("crop-left") + 1
                            } else {
                                outFmt.getInteger(MediaFormat.KEY_WIDTH)
                            }
                            val h = if (hasCrop) {
                                outFmt.getInteger("crop-bottom") - outFmt.getInteger("crop-top") + 1
                            } else {
                                outFmt.getInteger(MediaFormat.KEY_HEIGHT)
                            }
                            if (w > 0 && h > 0) listener.onVideoSizeChanged(w, h)
                        }
                        else -> break
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (t: Throwable) {
                Log.w("VideoDecoderClient", "Decoder reset after error: ${t.message}")
                waitingForKey.set(true)
                releaseCodec()
            }
        }
        releaseCodec()
    }

    private fun releaseCodec() {
        val mc = codec ?: return
        codec = null
        try {
            mc.stop()
        } catch (_: Throwable) {
        }
        try {
            mc.release()
        } catch (_: Throwable) {
        }
    }

    fun release() {
        running.set(false)
        reconnectTask?.cancel(false)
        ws?.close(1000, "video exit")
        ws = null
        decoderThread?.interrupt()
        decoderThread = null
        videoQueue.clear()
        releaseCodec()
        scheduler.shutdownNow()
    }
}
