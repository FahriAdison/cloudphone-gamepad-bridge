package com.cloudphone.kbmclient

import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import org.json.JSONObject

/**
 * OTG Keyboard & Mouse controller using View.requestPointerCapture() (API 26+)
 * for seamless 360-degree Camera Lock and Free Cursor mode.
 */
class KbmInputController(
    private val sendJson: (String) -> Unit,
    private val onModeUiUpdate: (String) -> Unit,
    initialMouseSens: Float = 1.0f,
) : InputController {

    companion object {
        const val MODE_CAMERA_LOCK = "camera_lock"
        const val MODE_FREE_CURSOR = "free_cursor"

        private val KEY_TO_CODE = mapOf(
            KeyEvent.KEYCODE_W to "KeyW",
            KeyEvent.KEYCODE_A to "KeyA",
            KeyEvent.KEYCODE_S to "KeyS",
            KeyEvent.KEYCODE_D to "KeyD",
            KeyEvent.KEYCODE_E to "KeyE",
            KeyEvent.KEYCODE_Q to "KeyQ",
            KeyEvent.KEYCODE_R to "KeyR",
            KeyEvent.KEYCODE_F to "KeyF",
            KeyEvent.KEYCODE_V to "KeyV",
            KeyEvent.KEYCODE_M to "KeyM",
            KeyEvent.KEYCODE_G to "KeyG",
            KeyEvent.KEYCODE_X to "KeyX",
            KeyEvent.KEYCODE_SPACE to "Space",
            KeyEvent.KEYCODE_SHIFT_LEFT to "ShiftLeft",
            KeyEvent.KEYCODE_SHIFT_RIGHT to "ShiftRight",
            KeyEvent.KEYCODE_1 to "Digit1",
            KeyEvent.KEYCODE_2 to "Digit2",
            KeyEvent.KEYCODE_3 to "Digit3",
            KeyEvent.KEYCODE_4 to "Digit4",
            KeyEvent.KEYCODE_TAB to "Tab",
            KeyEvent.KEYCODE_ESCAPE to "Escape",
            KeyEvent.KEYCODE_ENTER to "Enter",
            KeyEvent.KEYCODE_NUMPAD_ENTER to "Enter",
        )
    }

    @Volatile private var currentMode: String = MODE_CAMERA_LOCK
    @Volatile private var mouseSensitivity: Float = initialMouseSens.coerceIn(0.2f, 3.0f)

    private var wasdW = false
    private var wasdA = false
    private var wasdS = false
    private var wasdD = false

    private val pressedKeys = mutableSetOf<String>()
    private var lastButtonState = 0
    private var lastHoverX = Float.NaN
    private var lastHoverY = Float.NaN

    override val modeName: String
        get() = currentMode

    override fun setMouseSensitivity(sensitivity: Float) {
        mouseSensitivity = sensitivity.coerceIn(0.2f, 3.0f)
        sendJson(
            JSONObject()
                .put("type", "kbm_sens")
                .put("sens", mouseSensitivity.toDouble())
                .toString()
        )
    }

    override fun syncRemoteMode(mode: String) {
        if (mode == MODE_CAMERA_LOCK || mode == MODE_FREE_CURSOR) {
            currentMode = mode
            onModeUiUpdate(mode)
        }
    }

    override fun toggleMode() {
        releaseKeysOnly()
        currentMode = if (currentMode == MODE_CAMERA_LOCK) MODE_FREE_CURSOR else MODE_CAMERA_LOCK
        sendJson(
            JSONObject()
                .put("type", "kbm_mode")
                .put("mode", currentMode)
                .toString()
        )
        onModeUiUpdate(currentMode)
    }

    private fun isMouseSource(source: Int): Boolean {
        return (source and InputDevice.SOURCE_MOUSE) == InputDevice.SOURCE_MOUSE ||
            (source and InputDevice.SOURCE_MOUSE_RELATIVE) == InputDevice.SOURCE_MOUSE_RELATIVE
    }

    override fun handleKeyEvent(event: KeyEvent): Boolean {
        // Prevent Android mouse right-click / side button from hijacking Back navigation
        if (event.keyCode == KeyEvent.KEYCODE_BACK && isMouseSource(event.source)) {
            val action = if (event.action == KeyEvent.ACTION_DOWN) "down" else "up"
            if (event.repeatCount == 0 && (event.action == KeyEvent.ACTION_DOWN || event.action == KeyEvent.ACTION_UP)) {
                sendMouseButton("MouseRight", action)
            }
            return true
        }

        val isDown = event.action == KeyEvent.ACTION_DOWN
        val isUp = event.action == KeyEvent.ACTION_UP
        if (!isDown && !isUp) return false

        // Alt / ~ toggles Camera Lock <-> Free Cursor instantly
        if (event.keyCode == KeyEvent.KEYCODE_ALT_LEFT ||
            event.keyCode == KeyEvent.KEYCODE_ALT_RIGHT ||
            event.keyCode == KeyEvent.KEYCODE_GRAVE
        ) {
            if (isDown && event.repeatCount == 0) {
                toggleMode()
            }
            return true
        }

        val code = KEY_TO_CODE[event.keyCode] ?: return false
        if (isDown && event.repeatCount > 0) return true

        // Handle WASD movement vector
        if (code == "KeyW" || code == "KeyA" || code == "KeyS" || code == "KeyD") {
            val changed = when (code) {
                "KeyW" -> (wasdW != isDown).also { wasdW = isDown }
                "KeyA" -> (wasdA != isDown).also { wasdA = isDown }
                "KeyS" -> (wasdS != isDown).also { wasdS = isDown }
                else -> (wasdD != isDown).also { wasdD = isDown }
            }
            if (changed) {
                sendWasd()
            }
            return true
        }

        if (isDown) {
            if (pressedKeys.add(code)) {
                sendKey(code, "down")
            }
        } else {
            if (pressedKeys.remove(code)) {
                sendKey(code, "up")
            }
        }
        return true
    }

    override fun handleCapturedPointerEvent(event: MotionEvent): Boolean {
        when (event.actionMasked) {
            MotionEvent.ACTION_MOVE,
            MotionEvent.ACTION_HOVER_MOVE -> {
                val dx = readRelativeX(event)
                val dy = readRelativeY(event)
                if (dx != 0f || dy != 0f) {
                    emitPointerDelta(dx, dy)
                }
                syncButtonBitmask(event.buttonState)
                return true
            }
            MotionEvent.ACTION_BUTTON_PRESS -> {
                handleActionButton(event.actionButton, down = true)
                lastButtonState = event.buttonState
                return true
            }
            MotionEvent.ACTION_BUTTON_RELEASE -> {
                handleActionButton(event.actionButton, down = false)
                lastButtonState = event.buttonState
                return true
            }
            MotionEvent.ACTION_DOWN -> {
                // Some OTG mice send ACTION_DOWN / ACTION_UP when pointer is captured
                val btnState = event.buttonState
                if (btnState != 0) {
                    syncButtonBitmask(btnState)
                } else {
                    sendMouseButton("MouseLeft", "down")
                }
                return true
            }
            MotionEvent.ACTION_UP,
            MotionEvent.ACTION_CANCEL -> {
                if (lastButtonState != 0 || event.buttonState != 0) {
                    syncButtonBitmask(0)
                } else {
                    sendMouseButton("MouseLeft", "up")
                }
                return true
            }
            MotionEvent.ACTION_SCROLL -> {
                // Consume scroll wheel cleanly inside capture
                return true
            }
        }
        return false
    }

    override fun handleTouchOrHoverEvent(event: MotionEvent): Boolean {
        // Fallback when pointer capture is not active (e.g., Free Cursor hover or uncaptured mouse)
        if (!isMouseSource(event.source)) return false
        when (event.actionMasked) {
            MotionEvent.ACTION_HOVER_MOVE,
            MotionEvent.ACTION_MOVE -> {
                val relX = event.getAxisValue(MotionEvent.AXIS_RELATIVE_X)
                val relY = event.getAxisValue(MotionEvent.AXIS_RELATIVE_Y)
                val dx: Float
                val dy: Float
                if (relX != 0f || relY != 0f) {
                    dx = relX
                    dy = relY
                } else if (!lastHoverX.isNaN() && !lastHoverY.isNaN()) {
                    dx = event.x - lastHoverX
                    dy = event.y - lastHoverY
                } else {
                    dx = 0f
                    dy = 0f
                }
                lastHoverX = event.x
                lastHoverY = event.y
                if (dx != 0f || dy != 0f) {
                    emitPointerDelta(dx, dy)
                }
                syncButtonBitmask(event.buttonState)
                return true
            }
            MotionEvent.ACTION_BUTTON_PRESS -> {
                handleActionButton(event.actionButton, down = true)
                lastButtonState = event.buttonState
                return true
            }
            MotionEvent.ACTION_BUTTON_RELEASE -> {
                handleActionButton(event.actionButton, down = false)
                lastButtonState = event.buttonState
                return true
            }
        }
        return false
    }

    private fun readRelativeX(event: MotionEvent): Float {
        return if ((event.source and InputDevice.SOURCE_MOUSE_RELATIVE) == InputDevice.SOURCE_MOUSE_RELATIVE) {
            event.x
        } else {
            val rel = event.getAxisValue(MotionEvent.AXIS_RELATIVE_X)
            if (rel != 0f) rel else event.x
        }
    }

    private fun readRelativeY(event: MotionEvent): Float {
        return if ((event.source and InputDevice.SOURCE_MOUSE_RELATIVE) == InputDevice.SOURCE_MOUSE_RELATIVE) {
            event.y
        } else {
            val rel = event.getAxisValue(MotionEvent.AXIS_RELATIVE_Y)
            if (rel != 0f) rel else event.y
        }
    }

    private fun emitPointerDelta(rawDx: Float, rawDy: Float) {
        val dx = rawDx * mouseSensitivity
        val dy = rawDy * mouseSensitivity
        if (currentMode == MODE_FREE_CURSOR) {
            sendJson(
                JSONObject()
                    .put("type", "kbm_cursor")
                    .put("action", "move")
                    .put("dx", dx.toDouble())
                    .put("dy", dy.toDouble())
                    .toString()
            )
        } else {
            sendJson(
                JSONObject()
                    .put("type", "kbm_mouse_delta")
                    .put("dx", dx.toDouble())
                    .put("dy", dy.toDouble())
                    .toString()
            )
        }
    }

    private fun handleActionButton(button: Int, down: Boolean) {
        val action = if (down) "down" else "up"
        when (button) {
            MotionEvent.BUTTON_PRIMARY -> sendMouseButton("MouseLeft", action)
            MotionEvent.BUTTON_SECONDARY -> sendMouseButton("MouseRight", action)
            MotionEvent.BUTTON_TERTIARY -> sendMouseButton("MouseMiddle", action)
            MotionEvent.BUTTON_BACK -> sendMouseButton("MouseBack", action)
            MotionEvent.BUTTON_FORWARD -> sendMouseButton("MouseForward", action)
        }
    }

    private fun syncButtonBitmask(newState: Int) {
        val diff = newState xor lastButtonState
        if (diff == 0) return
        if ((diff and MotionEvent.BUTTON_PRIMARY) != 0) {
            sendMouseButton("MouseLeft", if ((newState and MotionEvent.BUTTON_PRIMARY) != 0) "down" else "up")
        }
        if ((diff and MotionEvent.BUTTON_SECONDARY) != 0) {
            sendMouseButton("MouseRight", if ((newState and MotionEvent.BUTTON_SECONDARY) != 0) "down" else "up")
        }
        if ((diff and MotionEvent.BUTTON_TERTIARY) != 0) {
            sendMouseButton("MouseMiddle", if ((newState and MotionEvent.BUTTON_TERTIARY) != 0) "down" else "up")
        }
        if ((diff and MotionEvent.BUTTON_BACK) != 0) {
            sendMouseButton("MouseBack", if ((newState and MotionEvent.BUTTON_BACK) != 0) "down" else "up")
        }
        if ((diff and MotionEvent.BUTTON_FORWARD) != 0) {
            sendMouseButton("MouseForward", if ((newState and MotionEvent.BUTTON_FORWARD) != 0) "down" else "up")
        }
        lastButtonState = newState
    }

    private fun sendMouseButton(code: String, action: String) {
        if (currentMode == MODE_FREE_CURSOR) {
            val btn = when (code) {
                "MouseLeft" -> "left"
                "MouseRight" -> "right"
                "MouseMiddle" -> "middle"
                else -> return
            }
            sendJson(
                JSONObject()
                    .put("type", "kbm_cursor")
                    .put("action", action)
                    .put("button", btn)
                    .toString()
            )
        } else {
            sendKey(code, action)
        }
    }

    private fun sendWasd() {
        sendJson(
            JSONObject()
                .put("type", "kbm_wasd")
                .put("w", wasdW)
                .put("a", wasdA)
                .put("s", wasdS)
                .put("d", wasdD)
                .toString()
        )
    }

    private fun sendKey(code: String, action: String) {
        sendJson(
            JSONObject()
                .put("type", "kbm_key")
                .put("code", code)
                .put("action", action)
                .toString()
        )
    }

    private fun releaseKeysOnly() {
        if (wasdW || wasdA || wasdS || wasdD) {
            wasdW = false
            wasdA = false
            wasdS = false
            wasdD = false
            sendWasd()
        }
        val toRelease = pressedKeys.toList()
        pressedKeys.clear()
        for (code in toRelease) {
            sendKey(code, "up")
        }
        if (lastButtonState != 0) {
            syncButtonBitmask(0)
        }
    }

    override fun releaseAll() {
        lastHoverX = Float.NaN
        lastHoverY = Float.NaN
        releaseKeysOnly()
        sendJson(JSONObject().put("type", "reset").toString())
    }
}
