# Cloudphone Gamepad Bridge

A **universal, non-root Bluetooth gamepad bridge** for Android devices and cloud phones. Forward any Bluetooth controller from a mobile browser (HTML5 Gamepad API) to landscape Android games—including **Action RPGs, Open-World games, MMOs, and action titles**—using Hybrid **Native Joystick + Multi-Touch + Virtual Mouse Overlay** with zero root and zero UHID setup.

> [!NOTE]
> **Status: Experimental / Work in Progress**
> This project is under active development and may not behave identically across every Android device, cloud-phone vendor, or game yet. Expect ongoing refinements and updates—feedback, bug reports, issues, and pull requests (especially new game profiles!) are very welcome.

## Architecture

```text
Bluetooth Gamepad
  └─> Chrome HP (index.html, HTML5 Gamepad API @ 60Hz + Haptics)
        └─> WSS via Cloudflare Quick Tunnel (6-char alphanumeric PIN)
              └─> server.py (aiohttp, profiles/, auto-scale, Mouse Mode, X/Y curve, settings.json)
                    └─> adb shell app_process64 GamepadDaemon (gp_daemon.dex v=7)
                          ├─> Left Stick: native MotionEvent (SOURCE_JOYSTICK)
                          ├─> Right Stick Camera + Buttons + Combos + Macros:
                          │     pre-allocated 10-pointer Multi-Touch (SOURCE_TOUCHSCREEN)
                          └─> Virtual Mouse Cursor:
                                ACTION_HOVER_MOVE (SOURCE_MOUSE) + UDP 127.0.0.1:18766
                                  └─> CursorOverlay APK (WindowManager arrow overlay)
```

## Built-in Game Profiles

| Profile | Game / Genre | Status | Details |
|---|---|---|---|
| `silver-palace` *(default)* | <img src="profiles/silver-palace/icon.png" width="32" height="32" alt="Silver Palace" /> **Silver Palace** — Action RPG / Open-World | Ready | [profiles/silver-palace/README.md](profiles/silver-palace/README.md) |
| `pocketnt` | 🖥️ **PocketNT (Windows 11 ARM64)** — Desktop Passthrough (`SOURCE_KEYBOARD` + `SOURCE_MOUSE`) | Ready | [profiles/pocketnt/kbm.json](profiles/pocketnt/kbm.json) |
| `template` | 🧩 **Generic Action RPG / Open-World** | Starter Template | [profiles/template/mapping.json](profiles/template/mapping.json) |

All profile coordinates are defined against a baseline landscape resolution (`1280x720`) and automatically scaled to the connected device's `wm size` (720p, 1080p, 2K, etc.).

## Selecting a Profile

```bash
# Default (silver-palace)
./start.sh

# Pick a built-in profile
GP_PROFILE=silver-palace ./start.sh
GP_PROFILE=template ./start.sh

# Or override with any custom mapping JSON file (highest priority)
GP_MAPPING=/path/to/custom-mapping.json ./start.sh
```

If an invalid profile name is supplied, `start.sh` / `server.py` exits with a clear error listing all available profiles under `profiles/`.

## Fullscreen Theater Mode (Single-Phone Setup)

Play **100% fullscreen in one Chrome tab** without split-screen while keeping gamepad focus locked and the screen awake. Two video sources are supported:

### Option A: Built-in `scrcpy` H.264 Stream via WebCodecs *(Recommended)*
- Streams directly over the same Cloudflare HTTPS/WSS tunnel via `/video?token=<PIN>` — **no WebRTC NAT issues** and **no `iframe` focus leaks**.
- Uses Android's **hardware H.264 encoder** (e.g., `c2.rk.avc.encoder` on Redfinger) with `scrcpy-server` running **on-demand** only while a viewer is connected (0% CPU when idle).
- `server.py` parses Annex-B NAL units, caches SPS/PPS, prepends SPS+PPS on every keyframe, and drops stale delta frames under backpressure to keep latency real-time.
- `index.html` decodes frames using **HTML5 WebCodecs (`VideoDecoder`, `optimizeForLatency: true`, `prefer-hardware`)** onto a fullscreen `<canvas>` and calls `frame.close()` immediately after draw.
- Presets:
  - **`720p 30fps Tajam (4.5 Mbps — Default / Redfinger 4G)`** *(default)* — `max_size=1280, fps=30, bitrate=4500000`
  - **`720p 30fps Hemat Kuota (2.5 Mbps)`** — `max_size=1280, fps=30, bitrate=2500000`
  - **`720p 60fps (6 Mbps — Layar 60Hz / Wi-Fi)`** — `max_size=1280, fps=60, bitrate=6000000`
  - **`540p 60fps (3.5 Mbps — Layar 60Hz)`** — `max_size=960, fps=60, bitrate=3500000`
- Uses framed `scrcpy-server 5.2` streaming (`i-frame-interval=2,profile=8,repeat-previous-frame-after=100000` — H.264 High Profile `avc1.640020` on HW encoder `c2.rk.avc.encoder`, auto-fallback without `profile=8` if rejected, `video_queue maxsize=18`) with strict GOP integrity (after any backlog drop, all P-frames are skipped until the next IDR keyframe).
- Streams internal Android 12 game audio (`audio_source=output`, `audio_codec=opus`, 48kHz stereo, `c2.android.opus.encoder`) multiplexed on the same `/video` WebSocket and plays low-latency via WebCodecs `AudioDecoder` + Web Audio API (~50ms jitter buffer).
- The floating HUD pill shows live decoded video **`FPS`**, audio status badge (`🔊`/`🔇`) + **Suara ON/OFF** toggle, `WS`/`DMN` status, `GAME`/`MOUSE` badge (+ **`Salin`** coordinates), **Reset**, and **Keluar**.

### Option B: VDO.Ninja Embed *(Optional)*

1. **On Android / cloud phone:** Open the [VDO.Ninja](https://vdo.ninja/) app → select **SCREEN** → enable **Capture System Audio** (Android 10+) and set your stream quality/FPS (e.g., `720p 60fps`). Copy the Stream ID (e.g., `rfplay99`) or full viewer URL.
2. **In `index.html`:** Switch video source to **VDO.Ninja (Opsional)**, enter the Stream ID (or full `https://vdo.ninja/...` URL) once, and choose a preset (`Low Latency 5 Mbps, H.264` or `Balanced 2.5 Mbps`). It is persisted server-side in `settings.json` (git-ignored).
3. **Click `Fullscreen Theater`:** Enters fullscreen landscape with Screen Wake Lock and keeps the iframe `pointer-events: none` so gamepad polling stays locked at 60Hz. Use **Tap Video / Suara** ↔ **Kunci Fokus** in the floating HUD pill to unmute audio if needed.

## Native Android KBM Client (`android-client/`)

Play cloud-phone games using an **OTG USB/Bluetooth Keyboard & Mouse** with zero browser limitations (`minSdk 26`, `targetSdk 35`, Kotlin + Material 3 dark theme, no NDK required):

- **Hardware H.264 Decoder (`VideoDecoderClient.kt`):** Streams multiplexed frames directly from `/video` into Android `MediaCodec` (`video/avc`) rendering straight onto a `SurfaceView` with low-latency mode and strict GOP drop protection.
- **Native Opus Audio (`OpusAudioPlayer.kt`):** Decodes 48kHz stereo Opus packets via Android `MediaCodec` (`audio/opus`) into a low-latency `AudioTrack` (`USAGE_GAME`) with an inline mute toggle.
- **True 360° Pointer Capture (`KbmInputController.kt`):** Uses `View.requestPointerCapture()` + `onCapturedPointerEvent()` for infinite mouse look without hitting screen edges, intercepts mouse `KEYCODE_BACK` so right-click never triggers Android Back, and exposes a modular `InputController` interface ready for `GamepadInputController` in v1.1.
- **Instant Mode Toggle:** Press **`Alt`** or **`~` (Backquote)** anytime to toggle between **`CAMERA LOCK`** and **`FREE CURSOR`** (shows the cloud phone's `CursorOverlay` arrow; LMB clicks/drags, RMB taps Close `X`).

### Download APK from GitHub Actions

1. Open the repository's **Actions** tab: `https://github.com/FahriAdison/cloudphone-gamepad-bridge/actions/workflows/build-android-client.yml`
2. Click the latest green **Build Android KBM Client APK** run.
3. Download **`cloudphone-kbm-client-debug.apk`** under **Artifacts**, unzip if needed, and install on your Android phone (`minSdk 26+`).
4. Open **Cloudphone KBM**, paste your active server URL (`https://xxxx.trycloudflare.com/?token=XXXXXX`), adjust mouse sensitivity, pick a profile, and tap **Connect & Play**.

### Default KBM Keybinds — Silver Palace (`profiles/silver-palace/kbm.json`)

Aligned with official Silver Palace PC defaults and mapped to verified `1280x720` Android HUD coordinates (auto-scaled to your cloud phone resolution):

| Key / Mouse | Action | Baseline `(x, y)` |
|---|---|---|
| `W / A / S / D` | Move (8-direction normalized L-Stick) | Native `SOURCE_JOYSTICK` |
| **Mouse Move** | 360° Camera Look (`CAMERA LOCK`) / Move Cursor (`FREE CURSOR`) | Safe camera box / `CursorOverlay` |
| **`Alt` / `~`** | Toggle **`CAMERA LOCK` ↔ `FREE CURSOR`** | — |
| `Left Click (LMB)` | Basic Attack / Mata Inspect (`Click/Drag` in Free Cursor) | `(1018, 540)` |
| `Right Click (RMB)` | Parry / Deflect (`Close X` in Free Cursor) | `(1145, 455)` |
| `Middle Click (MMB)` | Lock-On Target (`Recenter cursor` in Free Cursor) | `(805, 645)` |
| `Shift` | Dodge / Dash | `(1145, 610)` |
| `Space` | Jump / Parry Slot | `(1145, 455)` |
| `E` | Skill / Ranged | `(895, 455)` |
| `Q` | Ultimate / Silver-Kinesis | `(895, 610)` |
| `F` | Execute / Finisher *(PC default combines Interact/Grapple on `F`)* | `(785, 415)` |
| `R` | Interact / Pickup / Sit | `(750, 380)` |
| `T` | Kait Panjat / Grapple Hook (ungu) | `(765, 425)` |
| `Scroll Wheel` | 2-Finger Pinch-to-Zoom (cursor or screen center) | Pinch gesture |
| `V` | Mount / Lock-On Slot | `(805, 645)` |
| `1 / 2 / 3` | Switch Party Slot 1 / 2 / 3 *(3 reserve icons on HUD)* | `(1145, 155 / 235 / 315)` |
| `M` / `Tab` | Open Map / Minimap | `(185, 115)` |
| `Esc` | Main Menu / Close `X` | `(1190, 44)` |
| `G` | Werewolf Inspect Drag Macro | `(1018, 540) → (760, 540)` |
| `X` | Exit Combat | `(90, 50)` |
| `Enter` | TAP TO START | `(640, 550)` |

## Key Features (v5 / Daemon v7)

- **Virtual Mouse Mode (`L2 + R3`)**:
  - Toggle anytime with `L2 + R3`; sends `MODE mouse` / `MODE game` to the browser UI.
  - Moves a visible classic white/black arrow overlay (`cursor-overlay/`, `TYPE_APPLICATION_OVERLAY` via `WindowManager`) that never steals focus or intercepts touches (`FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`).
  - `GamepadDaemon` injects `ACTION_HOVER_MOVE` (`SOURCE_MOUSE`, `TOOL_TYPE_MOUSE`, auto-detected `Mouse` `InputDevice`) via `MH <x> <y>` and simultaneously forwards UDP `M <x> <y>` to `127.0.0.1:18766`. On exit (`L2 + R3`, `reset_all`, or shutdown), `MOFF` sends UDP `H` to hide the arrow cleanly.
  - Left or Right Stick moves the cursor at 60Hz within `0..res_w × 0..res_h`.
  - `A` clicks / holds / drags via touchscreen events at the cursor position; `B` taps the Close/`X` button (`START` coordinate in the active profile).
  - `server.py` best-effort auto-starts `com.gpbridge.cursor/.CursorService` on startup (non-fatal if the APK is not installed).
- **Quick Coordinate Capture (Mouse Mode)**:
  - While in Mouse Mode, the server streams throttled `POS <screen_x> <screen_y> <base_x> <base_y>` coordinates to the browser banner.
  - Tap **`Salin [x, y]`** to copy the baseline-normalized `[base_x, base_y]` coordinates directly to your clipboard when authoring new `profiles/<game>/mapping.json` files.
- **Live Profile Switcher**:
  - Switch between installed game profiles directly from the **Pengaturan, Profil & Sensitivitas** drawer in `index.html` (or via `GET /profiles?token=<PIN>` and `POST /switch-profile?token=<PIN>`) without restarting `start.sh` or changing the Cloudflare URL.
- **Console Camera Response Curve + Split X/Y Sensitivity**:
  - Non-linear formula: `copysign(abs(v) ** cam_curve, v)` (default `cam_curve = 1.6`).
  - Separate defaults: `cam_sens_x = 22.0`, `cam_sens_y = 13.0` (~60% vertical stability), `mouse_speed = 14.0`.
- **Smooth Hold-to-Drag (Optional)**:
  - Left stick stays pure native movement while holding the configured button (e.g., `X` for Silver Palace's Eye/Werewolf reticle); only right stick drags incrementally within a configurable radius and speed.
- **Local Haptic Feedback (`index.html`)**:
  - Uses `gp.vibrationActuator.playEffect("dual-rumble", ...)` with a toggle button (default ON) for Parry (`L1`: 35ms), Execute (`B`: 75ms), and Ultimate (`R1`: 90ms).
- **Auto-Detection & Auto-Scaling**:
  - `GamepadDaemon` scans `InputDevice.getDeviceIds()` for the first `SOURCE_GAMEPAD`/`SOURCE_JOYSTICK` and `SOURCE_MOUSE` devices (override gamepad ID via `GP_DEVICE_ID`).
  - `server.py` reads `adb shell wm size` and scales all profile coordinates from baseline `resolution` to landscape `720p` / `1080p` / `2K`.
- **Persistent Settings**:
  - Slider values (`deadzone`, `cam_sens_x`, `cam_sens_y`, `cam_curve`, `eye_drag_sensitivity`, `mouse_speed`) persist debounced in `settings.json` and sync via `/mapping.json["settings"]` across Cloudflare URL changes.

## Setup & Compile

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

## Adding a New Game Profile

1. Copy the starter template:
   ```bash
   cp -r profiles/template profiles/my-game
   ```
2. Capture a landscape screenshot of your game's HUD (`adb exec-out screencap -p > hud.png`) and measure button center coordinates `(x, y)` relative to the screenshot dimensions.
3. Update `profiles/my-game/mapping.json`:
   - Set `"profile"`, `"game"`, `"genre"`, and `"resolution": [width, height]`.
   - Adjust `"camera"` (open space on the right half that does not overlap HUD buttons), `"buttons"`, optional `"hold_drag"`, and optional `"combos"`.
4. Test live:
   ```bash
   GP_PROFILE=my-game ./start.sh
   ```
5. Optionally add `profiles/my-game/README.md` documenting your layout and submit a Pull Request!

### Optional Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `GP_PROFILE` | `silver-palace` | Built-in profile folder under `profiles/` |
| `GP_MAPPING` | *(unset)* | Custom `mapping.json` path (overrides `GP_PROFILE`) |
| `GP_PIN` | random 6-char `[A-Z0-9]` | Custom WebSocket auth token |
| `GP_PORT` | `8765` | Local HTTP/WS port |
| `ADB_SERIAL` | first `device` in `adb devices` | Select specific ADB target |
| `GP_DEVICE_ID` | auto-detect (`fallback=3`) | Override Android `InputDevice` ID |
| `GP_DEBUG` | `1` | Set `0` to silence button/touch debug logs |

### HTTP Endpoints
- `GET /` — mobile controller UI (`index.html`)
- `GET /healthz` — runtime status (no device serial exposed)
- `GET /mapping.json` — active scaled profile + persisted `settings`
- `GET /kbm.json` — active scaled KBM keymap (`profiles/<profile>/kbm.json`) + current `kbm_mode`
- `GET /profiles?token=<PIN>` — list valid profiles under `profiles/`
- `POST /switch-profile?token=<PIN>` — body `{"profile": "<name>"}` to live-switch profile
- `POST /settings/stream?token=<PIN>` — body `{"stream_id": "..."}` to persist VDO.Ninja Stream ID or `https://vdo.ninja/...` URL in `settings.json`
- `WS /video?token=<PIN>&max_size=1280&fps=30&bitrate=4500000&audio=1` — on-demand framed `scrcpy` H.264 High Profile + Opus stream (`0x00` delta, `0x01` keyframe w/ SPS+PPS, `0x02` Opus audio frame, `0x03` `OpusHead` config)

## WebSocket Protocol (`/ws?token=<PIN>`)

- Client → Server:
  - `A <lx> <ly> <rx> <ry> <lt> <rt> <hx> <hy>` — stick & trigger axes
  - `B <btn_idx> <0|1>` — button press/release (mapped via active profile)
  - `D <val>` — deadzone (`0.0–0.30`)
  - `SX <val>` / `SY <val>` / `SC <val>` — camera sens X / Y / response curve (`1.0–2.5`)
  - `E <val>` — hold-drag sensitivity (`1.0–25.0`)
  - `MS <val>` — virtual mouse cursor speed (`2.0–40.0`)
  - `R` — reset sticks and release all active touch pointers
  - `PING <ts>` — replies `PONG <ts>` for RTT display
  - **KBM OTG JSON messages** (fully compatible alongside legacy gamepad commands):
    - `{"type":"kbm_wasd","w":bool,"a":bool,"s":bool,"d":bool}` — normalized 8-direction movement
    - `{"type":"kbm_mouse_delta","dx":float,"dy":float}` — relative camera look with seamless auto-recenter
    - `{"type":"kbm_cursor","action":"move|down|up","x":0..1,"y":0..1,"normalized":true,"button":"left|right|middle","hide_remote_cursor":true}` — Free Cursor control (supports click/hold/drag)
    - `{"type":"kbm_scroll","delta":float,"x":0..1,"y":0..1,"normalized":true}` — 2-finger pinch-to-zoom (`delta > 0` zoom in, `< 0` zoom out)
    - `{"type":"kbm_key","code":"KeyE","action":"down|up"}` — mapped via `profiles/<profile>/kbm.json`
    - `{"type":"kbm_mode","mode":"camera_lock|free_cursor|toggle"}` — instant mode switch
    - `{"type":"kbm_sens","sens":float}` — runtime mouse sensitivity multiplier
- Server → Client:
  - `MODE mouse` / `MODE game` — active input mode indicator
  - `KBM_MODE camera_lock` / `KBM_MODE free_cursor` — active KBM pointer mode
  - `DAEMON ok` / `DAEMON dead` — Android `GamepadDaemon` health status
  - `PROFILE <name>` — active profile changed
  - `POS <screen_x> <screen_y> <base_x> <base_y>` — live Mouse Mode cursor position (throttled)
  - `PONG <ts>` — RTT echo for `PING <ts>`
- Daemon Commands (`stdin`): `A`, `K`, `TD`, `TM`, `TU`, `TR`, `MH <x> <y>`, `MOFF`, `R`, `Q`
- Cursor Overlay UDP (`127.0.0.1:18766`): `M <x> <y>` (show/move arrow), `H` (hide arrow)
