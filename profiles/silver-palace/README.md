# <img src="icon.png" width="48" height="48" alt="Silver Palace" /> Silver Palace — Gamepad Profile

Verified hybrid controller profile for **Silver Palace** (Android, landscape).

> **Resolution baseline:** `1280x720`. Coordinates are automatically scaled by `server.py` using `adb shell wm size` (`max(w,h) × min(w,h)`), so this profile adapts to **720p, 1080p, and 2K** screens automatically.

## Usage

```bash
./start.sh
# or explicitly:
GP_PROFILE=silver-palace ./start.sh
```

## Sticks & Camera

| Input | Mode | Behavior |
|---|---|---|
| **Left Stick** | Native (`SOURCE_JOYSTICK`) | Character movement (always active even while holding `X`) |
| **Right Stick** | Multi-Touch (`pointerId=0`) | 360° camera drag with non-linear curve (`1.6`), anchor `(850, 220)`, safe box `x=[560, 1060]`, `y=[100, 330]`, default `sens X = 22.0`, `sens Y = 13.0` |

## Combat & Exploration Buttons

| Button | W3C Index | Action | Baseline `(x, y)` | Notes |
|---|---:|---|---|---|
| `X` | `2` | Basic Attack / Mata Inspect | `(1018, 540)` | Hold `X` + **Right Stick** smoothly drags the Eye/Werewolf reticle (radius `220 px`, left stick keeps moving) |
| `B` | `1` | Execute / Finisher | `(785, 415)` | Matches native PS5/PC layout (local haptic: 75 ms) |
| `A` | `0` | Dodge / Dash | `(1145, 610)` | Low-travel face button for tight dodge timing |
| `Y` | `3` | Skill / Ranged | `(895, 455)` | Active in combat |
| `L1` | `4` | Parry / Lompat | `(1145, 455)` | Deflect / jump slot (local haptic: 35 ms) |
| `R1` | `5` | Ultimate / Silver-Kinesis | `(895, 610)` | Grab/ultimate slot (local haptic: 90 ms) |
| `R2` | `7` | Interaksi / Pungut / Duduk | `(750, 380)` | Trigger or digital press (`rt > 0.35`); keeps thumb free on camera |
| `R3` | `11` | Lock-On / Mount | `(805, 645)` | Horse/lock-on icon |
| `SELECT` | `8` | Buka Minimap / Map | `(185, 115)` | Verified live |
| `START` | `9` | Menu Utama / Close `X` | `(1190, 44)` | Verified live (opens Menu, closes Menu & Map) |
| `L3` | `10` | TAP TO START | `(640, 550)` | Verified live on Title Screen |
| `DPAD_UP` | `12` | Party Slot 1 | `(1145, 155)` | Top reserve portrait |
| `DPAD_RIGHT` | `15` | Party Slot 2 | `(1145, 235)` | Middle reserve portrait |
| `DPAD_DOWN` | `13` | Party Slot 3 | `(1145, 315)` | Bottom reserve portrait |

## `L2` Modifier Combos

Holding **`L2`** (index `6`, or analog trigger `lt > 0.35`) suppresses the base button so no double-triggers occur:

| Combo | Action | Behavior / `(x, y)` |
|---|---|---|
| `L2 + X` | Werewolf Inspect Drag (Macro) | `TD(1018, 540)` → smooth `250 ms` drag to `(760, 540)` → hold `150 ms` → `TU` |
| `L2 + SELECT` | Exit / Keluar Combat | Tap `(90, 50)` |
| `L2 + START` | TAP TO START | Tap `(640, 550)` |
| **`L2 + R3`** | **Virtual Mouse Mode** | Toggles overlay arrow cursor (`CursorService` via UDP `127.0.0.1:18766`) |

## Virtual Mouse Mode (`L2 + R3`)

- **Left or Right Stick**: moves the visible white/black arrow cursor at 60Hz.
- **`A`**: click / hold / drag touchscreen at cursor tip `(mx, my)`.
- **`B`**: tap Close/`X` (`1190, 44` scaled).
- **`L2 + R3` again**: hides the cursor (`MOFF`) and returns cleanly to gameplay mode.
