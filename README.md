# Gamepad Bridge — Hybrid v5 (Console-Grade)

Low-latency bridge to forward Bluetooth gamepad input from any mobile browser (HTML5 Gamepad API) to Android games running on a cloud phone / emulator **without root or UHID**.

Built and tuned for **Silver Palace** (`1280x720` baseline, auto-scaled to 720p / 1080p / 2K).

## Architecture

```text
Bluetooth Gamepad
  └─> Chrome HP (index.html, HTML5 Gamepad API @ 60Hz + Haptics)
        └─> WSS via Cloudflare Quick Tunnel (6-char alphanumeric PIN)
              └─> server.py (aiohttp, auto-scale, Mouse Mode, X/Y curve, settings.json)
                    └─> adb shell app_process64 GamepadDaemon (gp_daemon.dex v=7)
                          ├─> Left Stick: native MotionEvent (SOURCE_JOYSTICK)
                          ├─> Right Stick Camera + Buttons + Combos + Macros:
                          │     pre-allocated 10-pointer Multi-Touch (SOURCE_TOUCHSCREEN)
                          └─> Virtual Mouse Cursor:
                                ACTION_HOVER_MOVE (SOURCE_MOUSE) + UDP 127.0.0.1:18766
                                  └─> CursorOverlay APK (WindowManager arrow overlay)
```

## Key Features (v5 / Daemon v7)

- **Virtual Mouse Mode (`L2 + R3`)**:
  - Toggle anytime with `L2 + R3`; sends `MODE mouse` / `MODE game` to the browser UI.
  - Moves a visible classic white/black arrow overlay (`cursor-overlay/`, `TYPE_APPLICATION_OVERLAY` via `WindowManager`) that never steals focus or intercepts touches (`FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`).
  - `GamepadDaemon` injects `ACTION_HOVER_MOVE` (`SOURCE_MOUSE`, `TOOL_TYPE_MOUSE`, auto-detected `Mouse` `InputDevice`) via `MH <x> <y>` and simultaneously forwards UDP `M <x> <y>` to `127.0.0.1:18766`. On exit (`L2 + R3`, `reset_all`, or shutdown), `MOFF` sends UDP `H` to hide the arrow cleanly.
  - Left or Right Stick moves the cursor at 60Hz within `0..res_w × 0..res_h`.
  - `A` clicks / holds / drags via touchscreen events at the cursor position (ideal for menus, rewards, dialogs, and map panning).
  - `B` taps the Close/`X` button (`START` coordinate in `mapping.json`).
  - `server.py` best-effort auto-starts `com.gpbridge.cursor/.CursorService` on startup (non-fatal if the APK is not installed).
- **Console Camera Response Curve + Split X/Y Sensitivity**:
  - Non-linear formula: `copysign(abs(v) ** cam_curve, v)` (default `cam_curve = 1.6`).
  - Separate defaults: `cam_sens_x = 22.0`, `cam_sens_y = 13.0` (~60% vertical stability), `mouse_speed = 14.0`.
- **Smooth Eye Hold-to-Drag (`X`)**:
  - Left stick stays pure native movement even while holding `X`; only right stick moves the eye pointer incrementally (configurable radius & speed).
- **Local Haptic Feedback (`index.html`)**:
  - Uses `gp.vibrationActuator.playEffect("dual-rumble", ...)` with a toggle button (default ON) for Parry (`L1`: 35ms), Execute (`B`: 75ms), and Ultimate (`R1`: 90ms).
- **Auto-Detection & Auto-Scaling**:
  - `GamepadDaemon` scans `InputDevice.getDeviceIds()` for the first `SOURCE_GAMEPAD`/`SOURCE_JOYSTICK` device (fallback `3`, override via `GP_DEVICE_ID`).
  - `server.py` reads `adb shell wm size` and scales all `mapping.json` coordinates from baseline `resolution` to landscape `720p` / `1080p` / `2K`.
- **Persistent Settings**:
  - Slider values (`deadzone`, `cam_sens_x`, `cam_sens_y`, `cam_curve`, `eye_drag_sensitivity`, `mouse_speed`) persist debounced in `settings.json` and sync via `/mapping.json["settings"]` across Cloudflare URL changes.

## Setup & Compile `GamepadDaemon.java`

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt

ECJ_JAR=/usr/share/java/eclipse-jdt-core-compiler-batch.jar
ANDROID_JAR=/usr/share/java/com.android.android-23.jar
mkdir -p out
java -cp "$ECJ_JAR" org.eclipse.jdt.internal.compiler.batch.Main \
  -1.7 -bootclasspath "$ANDROID_JAR" -d out GamepadDaemon.java
dalvik-exchange --dex --output=gp_daemon.dex out
rm -rf out

./start.sh
```

### Optional: Build & Install `cursor-overlay/` (Visible Arrow Cursor)

Required for the visible mouse arrow overlay during Virtual Mouse Mode (`L2 + R3`). Needs `aapt`, `zipalign`, `libapksig-java`, `keytool`, `ecj`, and `dalvik-exchange`.

```bash
./cursor-overlay/build.sh
adb install -r cursor-overlay/CursorOverlay.apk
adb shell appops set com.gpbridge.cursor SYSTEM_ALERT_WINDOW allow
adb shell am start-foreground-service -n com.gpbridge.cursor/.CursorService
```

`server.py` automatically runs `am start-foreground-service` (with `am startservice` fallback) on startup if the APK is installed.

### Optional Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `GP_PIN` | random 6-char `[A-Z0-9]` | Custom WebSocket auth token |
| `GP_PORT` | `8765` | Local HTTP/WS port |
| `ADB_SERIAL` | first `device` in `adb devices` | Select specific ADB target |
| `GP_DEVICE_ID` | auto-detect (`fallback=3`) | Override Android `InputDevice` ID |
| `GP_DEBUG` | `1` | Set `0` to silence button/touch debug logs |

## WebSocket Protocol (`/ws?token=<PIN>`)

- Client → Server:
  - `A <lx> <ly> <rx> <ry> <lt> <rt> <hx> <hy>` — stick & trigger axes
  - `B <btn_idx> <0|1>` — button press/release (`mapping.json`)
  - `D <val>` — deadzone (`0.0–0.30`)
  - `SX <val>` / `SY <val>` / `SC <val>` — camera sens X / Y / response curve (`1.0–2.5`)
  - `E <val>` — eye hold-drag sensitivity (`1.0–25.0`)
  - `MS <val>` — virtual mouse cursor speed (`2.0–40.0`)
  - `R` — reset sticks and release all active touch pointers
- Server → Client:
  - `MODE mouse` / `MODE game` — active input mode indicator
- Daemon Commands (`stdin`): `A`, `K`, `TD`, `TM`, `TU`, `TR`, `MH <x> <y>`, `MOFF`, `R`, `Q`
- Cursor Overlay UDP (`127.0.0.1:18766`): `M <x> <y>` (show/move arrow), `H` (hide arrow)
