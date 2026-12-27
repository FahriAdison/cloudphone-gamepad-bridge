package com.cloudphone.kbmclient

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.util.Log
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Low-latency hardware/platform Opus audio player fed by multiplexed /video packets:
 *   0x03 -> OpusHead (19 bytes)
 *   0x02 -> Opus frame (48kHz stereo, 20ms)
 */
class OpusAudioPlayer {
    private val sampleRate = 48_000
    private val channelCount = 2
    private val running = AtomicBoolean(false)
    private val muted = AtomicBoolean(false)
    private val inputQueue = LinkedBlockingQueue<ByteArray>(40)

    @Volatile private var codec: MediaCodec? = null
    @Volatile private var track: AudioTrack? = null
    @Volatile private var workerThread: Thread? = null
    private var lastConfig: ByteArray? = null

    fun setMuted(value: Boolean) {
        muted.set(value)
        try {
            track?.setVolume(if (value) 0f else 1f)
        } catch (_: Throwable) {
        }
    }

    fun isMuted(): Boolean = muted.get()

    fun configure(opusHead: ByteArray) {
        lastConfig = opusHead.copyOf()
        stopInternal()
        try {
            val minBuf = AudioTrack.getMinBufferSize(
                sampleRate,
                AudioFormat.CHANNEL_OUT_STEREO,
                AudioFormat.ENCODING_PCM_16BIT
            ).coerceAtLeast(sampleRate / 10)

            val audioTrackBuilder = AudioTrack.Builder()
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_GAME)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build()
                )
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(sampleRate)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                        .build()
                )
                .setBufferSizeInBytes(minBuf * 2)
                .setTransferMode(AudioTrack.MODE_STREAM)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                audioTrackBuilder.setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
            }
            val newTrack = audioTrackBuilder.build()
            newTrack.setVolume(if (muted.get()) 0f else 1f)
            newTrack.play()

            val fmt = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_OPUS, sampleRate, channelCount)
            fmt.setByteBuffer("csd-0", ByteBuffer.wrap(opusHead.copyOf()))
            // Required by Android Opus MediaCodec: pre-skip (ns) and seek pre-roll (ns) as 64-bit LE
            fmt.setByteBuffer(
                "csd-1",
                ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN).putLong(0L).also { it.flip() }
            )
            fmt.setByteBuffer(
                "csd-2",
                ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN).putLong(80_000_000L).also { it.flip() }
            )

            val newCodec = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS)
            newCodec.configure(fmt, null, null, 0)
            newCodec.start()

            track = newTrack
            codec = newCodec
            inputQueue.clear()
            running.set(true)

            workerThread = Thread({ decodeLoop(newCodec, newTrack) }, "OpusAudioPlayer").apply {
                isDaemon = true
                start()
            }
        } catch (t: Throwable) {
            Log.w("OpusAudioPlayer", "Failed to configure Opus audio decoder: ${t.message}")
            stopInternal()
        }
    }

    fun enqueuePacket(data: ByteArray) {
        if (!running.get()) {
            val cfg = lastConfig
            if (cfg != null) {
                configure(cfg)
            } else {
                return
            }
        }
        if (inputQueue.remainingCapacity() == 0) {
            inputQueue.poll() // drop oldest packet to keep latency tight
        }
        inputQueue.offer(data)
    }

    private fun decodeLoop(mc: MediaCodec, at: AudioTrack) {
        val info = MediaCodec.BufferInfo()
        var ptsUs = 0L
        while (running.get()) {
            try {
                val packet = inputQueue.poll(10L, java.util.concurrent.TimeUnit.MILLISECONDS)
                if (packet != null) {
                    val inIdx = mc.dequeueInputBuffer(5_000L)
                    if (inIdx >= 0) {
                        val inBuf = mc.getInputBuffer(inIdx)
                        if (inBuf != null) {
                            inBuf.clear()
                            inBuf.put(packet)
                            mc.queueInputBuffer(inIdx, 0, packet.size, ptsUs, 0)
                            ptsUs += 20_000L
                        }
                    }
                }

                while (running.get()) {
                    val outIdx = mc.dequeueOutputBuffer(info, 0L)
                    when {
                        outIdx >= 0 -> {
                            val outBuf = mc.getOutputBuffer(outIdx)
                            if (outBuf != null && info.size > 0 && !muted.get()) {
                                val pcm = ByteArray(info.size)
                                outBuf.position(info.offset)
                                outBuf.limit(info.offset + info.size)
                                outBuf.get(pcm)
                                at.write(pcm, 0, pcm.size, AudioTrack.WRITE_NON_BLOCKING)
                            }
                            mc.releaseOutputBuffer(outIdx, false)
                        }
                        outIdx == MediaCodec.INFO_TRY_AGAIN_LATER -> break
                        else -> break
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (t: Throwable) {
                Log.w("OpusAudioPlayer", "Audio decode error: ${t.message}")
                break
            }
        }
    }

    private fun stopInternal() {
        running.set(false)
        workerThread?.interrupt()
        workerThread = null
        inputQueue.clear()
        try {
            codec?.stop()
        } catch (_: Throwable) {
        }
        try {
            codec?.release()
        } catch (_: Throwable) {
        }
        codec = null
        try {
            track?.pause()
            track?.flush()
            track?.release()
        } catch (_: Throwable) {
        }
        track = null
    }

    fun release() {
        lastConfig = null
        stopInternal()
    }
}
