package com.cloudphone.kbmclient

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.util.AttributeSet
import android.view.View

/**
 * Zero-latency local mouse arrow rendered directly over the 16:9 video SurfaceView bounds
 * so Free Cursor stays crisp and instant regardless of network RTT.
 */
class CursorOverlayView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {

    private var videoLeft = 0f
    private var videoTop = 0f
    private var videoWidth = 0f
    private var videoHeight = 0f

    private var normX = 0.5f
    private var normY = 0.5f
    private var cursorVisible = false

    private val scale = resources.displayMetrics.density.coerceAtLeast(1f)
    private val arrowPath = Path().apply {
        moveTo(0f, 0f)
        lineTo(0f, 18f * scale)
        lineTo(4.6f * scale, 14.0f * scale)
        lineTo(8.2f * scale, 21.0f * scale)
        lineTo(10.8f * scale, 19.7f * scale)
        lineTo(7.2f * scale, 12.7f * scale)
        lineTo(13.0f * scale, 12.7f * scale)
        close()
    }

    private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
        color = Color.WHITE
    }

    private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = 1.6f * scale
        strokeJoin = Paint.Join.ROUND
        color = Color.BLACK
    }

    init {
        isClickable = false
        isFocusable = false
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    fun setVideoBounds(left: Float, top: Float, width: Float, height: Float) {
        videoLeft = left
        videoTop = top
        videoWidth = width
        videoHeight = height
        if (cursorVisible) {
            postInvalidateOnAnimation()
        }
    }

    fun updateCursor(nx: Float, ny: Float, visible: Boolean) {
        normX = nx.coerceIn(0f, 1f)
        normY = ny.coerceIn(0f, 1f)
        cursorVisible = visible
        postInvalidateOnAnimation()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        if (!cursorVisible) return
        val w = if (videoWidth > 0f) videoWidth else width.toFloat()
        val h = if (videoHeight > 0f) videoHeight else height.toFloat()
        if (w <= 0f || h <= 0f) return
        val px = videoLeft + normX * w
        val py = videoTop + normY * h
        canvas.save()
        canvas.translate(px, py)
        canvas.drawPath(arrowPath, fillPaint)
        canvas.drawPath(arrowPath, strokePaint)
        canvas.restore()
    }
}
