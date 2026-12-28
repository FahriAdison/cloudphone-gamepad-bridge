package com.cloudphone.kbmclient

import android.view.KeyEvent
import android.view.MotionEvent

/**
 * Modular input controller interface so GamepadInputController (v1.1)
 * can plug cleanly alongside KbmInputController.
 */
interface InputController {
    val modeName: String
    fun start() {}
    fun stop() {}
    fun handleKeyEvent(event: KeyEvent): Boolean
    fun handleCapturedPointerEvent(event: MotionEvent): Boolean
    fun handleTouchOrHoverEvent(event: MotionEvent): Boolean
    fun setMouseSensitivity(sensitivity: Float)
    fun setDesktopPassthrough(enabled: Boolean) {}
    fun syncRemoteMode(mode: String)
    fun toggleMode()
    fun releaseAll()
}
