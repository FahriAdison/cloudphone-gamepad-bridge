#!/usr/bin/env python3
import asyncio
import contextlib
import copy
import hmac
import json
import math
import os
import re
import secrets
import socket
import string
import struct
import subprocess
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

BASE_DIR = Path(__file__).resolve().parent
PROFILES_DIR = BASE_DIR / "profiles"
DEX_LOCAL = BASE_DIR / "gp_daemon.dex"
DEX_REMOTE = "/data/local/tmp/gp_daemon.dex"
INDEX_HTML = BASE_DIR / "index.html"
SETTINGS_FILE = BASE_DIR / "settings.json"
DEFAULT_PROFILE = "silver-palace"

SCRCPY_LOCAL = Path(os.environ.get("GP_SCRCPY_SERVER", "/root/.local/share/scrcpy/scrcpy-server"))
SCRCPY_REMOTE = "/data/local/tmp/scrcpy-server.jar"
SCRCPY_VERSION = os.environ.get("GP_SCRCPY_VERSION", "5.2")

APP_VERSION = "hybrid-v5"
PIN_ALPHABET = string.ascii_uppercase + string.digits
HOST = os.environ.get("GP_HOST", "127.0.0.1")
PORT = int(os.environ.get("GP_PORT", "8765"))
TOKEN = os.environ.get("GP_PIN") or "".join(secrets.choice(PIN_ALPHABET) for _ in range(6))
DEBUG_KEYS = os.environ.get("GP_DEBUG", "1") != "0"
DEVICE_ID_OVERRIDE = os.environ.get("GP_DEVICE_ID", "").strip()
PROFILE_ENV = os.environ.get("GP_PROFILE", DEFAULT_PROFILE).strip() or DEFAULT_PROFILE
MAPPING_OVERRIDE = os.environ.get("GP_MAPPING", "").strip()

ZERO_AXES_CMD = "A 0 0 0 0 0 0 0 0\n"
CAM_POINTER_ID = 0
TICK_HZ = 60.0
BUTTON_POINTER_POOL = tuple(range(1, 10))  # pointerId 1..9
SETTINGS_DEBOUNCE_S = 0.35
WS_HEARTBEAT_S = 8.0
MOUSE_TOGGLE_BTN = 11  # R3 (paired with L2 modifier)

DEFAULT_CAM_SENS_X = 22.0
DEFAULT_CAM_SENS_Y = 13.0
DEFAULT_CAM_CURVE = 1.6
DEFAULT_MOUSE_SPEED = 14.0

# Single source of truth for persisted tuning settings:
# key -> (ws_op, lo, hi, decimals, default)
SETTINGS_SPEC: dict[str, tuple[str, float, float, int, float]] = {
    "deadzone": ("D", 0.0, 0.30, 2, 0.10),
    "cam_sens_x": ("SX", 2.0, 60.0, 1, DEFAULT_CAM_SENS_X),
    "cam_sens_y": ("SY", 2.0, 60.0, 1, DEFAULT_CAM_SENS_Y),
    "cam_curve": ("SC", 1.0, 2.5, 2, DEFAULT_CAM_CURVE),
    "eye_drag_sensitivity": ("E", 1.0, 25.0, 1, 6.5),
    "mouse_speed": ("MS", 2.0, 40.0, 1, DEFAULT_MOUSE_SPEED),
}
WS_SETTING_OPS: dict[str, str] = {spec[0]: key for key, spec in SETTINGS_SPEC.items()}

KEYCODE_TO_BTN = {
    96: 0, 97: 1, 99: 2, 100: 3,
    102: 4, 103: 5, 104: 6, 105: 7,
    109: 8, 108: 9, 106: 10, 107: 11,
    19: 12, 20: 13, 22: 15,
}


def log(msg: str) -> None:
    print(f"[gp-bridge] {msg}", flush=True)


def clamp(val: float, lo: float, hi: float) -> float:
    if not math.isfinite(val):
        return lo
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def apply_curve(val: float, curve: float) -> float:
    v = clamp(val, -1.0, 1.0)
    if v == 0.0:
        return 0.0
    return math.copysign(abs(v) ** curve, v)


def list_available_profiles() -> list[str]:
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(
        p.name for p in PROFILES_DIR.iterdir()
        if p.is_dir() and (p / "mapping.json").is_file()
    )


def resolve_mapping_path(
    profile: str | None = None,
    mapping_override: str | None = None,
) -> tuple[str, Path]:
    override = MAPPING_OVERRIDE if mapping_override is None else mapping_override.strip()
    if override:
        custom = Path(override).expanduser()
        if not custom.is_file():
            raise FileNotFoundError(f"GP_MAPPING file tidak ditemukan: {custom}")
        return custom.parent.name or "custom", custom

    chosen = PROFILE_ENV if profile is None else (profile.strip() or DEFAULT_PROFILE)
    if "/" in chosen or "\\" in chosen or chosen in (".", ".."):
        avail = ", ".join(list_available_profiles()) or "(tidak ada)"
        raise ValueError(f"Nama GP_PROFILE tidak valid: {chosen!r}. Profil tersedia: {avail}")

    candidate = PROFILES_DIR / chosen / "mapping.json"
    if not candidate.is_file():
        avail = ", ".join(list_available_profiles()) or "(tidak ada)"
        raise FileNotFoundError(
            f"Profil '{chosen}' tidak ditemukan ({candidate}). Profil tersedia: {avail}"
        )
    return chosen, candidate


def load_mapping_raw(
    profile: str | None = None,
    mapping_override: str | None = None,
) -> tuple[str, Path, dict]:
    prof_name, path = resolve_mapping_path(profile=profile, mapping_override=mapping_override)
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("profile"), str) and data["profile"].strip():
        prof_name = data["profile"].strip()
    return prof_name, path, data


def default_camera_cfg(width: float, height: float) -> dict:
    return {
        "anchor_x": round(width * 0.66, 1),
        "anchor_y": round(height * 0.31, 1),
        "min_x": round(width * 0.44, 1),
        "max_x": round(width * 0.83, 1),
        "min_y": round(height * 0.14, 1),
        "max_y": round(height * 0.46, 1),
    }


def sanitize_stream_id(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("stream_id harus berupa string")
    value = raw.strip()
    if not value:
        return ""
    if len(value) > 256:
        raise ValueError("stream_id maksimal 256 karakter")
    if any(ch in value for ch in ('<', '>', '"', "'", '`', '\r', '\n', '\t', ' ')):
        raise ValueError("stream_id mengandung karakter tidak aman")
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in ("vdo.ninja", "www.vdo.ninja"):
            raise ValueError("URL kustom hanya boleh https://vdo.ninja/...")
        return value
    if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
        raise ValueError("Stream ID hanya boleh berisi huruf, angka, '_', '-', atau '.'")
    return value


def load_settings(mapping: dict) -> dict:
    defaults: dict = {key: spec[4] for key, spec in SETTINGS_SPEC.items()}
    defaults["stream_id"] = ""
    hold_def = mapping.get("hold_drag", {}).get("default_sensitivity")
    if isinstance(hold_def, (int, float)):
        _, lo, hi, decimals, _ = SETTINGS_SPEC["eye_drag_sensitivity"]
        defaults["eye_drag_sensitivity"] = round(clamp(float(hold_def), lo, hi), decimals)
    if not SETTINGS_FILE.is_file():
        return defaults
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, (_, lo, hi, decimals, _) in SETTINGS_SPEC.items():
                if key in data:
                    defaults[key] = round(clamp(float(data[key]), lo, hi), decimals)
                elif key == "cam_sens_x" and "cam_sensitivity" in data:
                    defaults[key] = round(clamp(float(data["cam_sensitivity"]), lo, hi), decimals)
            if "stream_id" in data:
                try:
                    defaults["stream_id"] = sanitize_stream_id(data["stream_id"])
                except ValueError:
                    defaults["stream_id"] = ""
    except Exception as exc:
        log(f"WARN: gagal baca settings.json ({exc}), pakai default")
    return defaults


def is_desktop_passthrough_profile(mapping: dict, kbm: dict | None = None) -> bool:
    if isinstance(mapping, dict) and str(mapping.get("mode", "")).strip().lower() == "desktop_passthrough":
        return True
    if isinstance(kbm, dict) and str(kbm.get("mode", "")).strip().lower() == "desktop_passthrough":
        return True
    return False


def load_kbm_raw(profile_name: str, mapping_path: Path | None = None) -> dict:
    """Load profiles/<profile>/kbm.json (or sibling kbm.json for custom GP_MAPPING)."""
    candidates: list[Path] = []
    if mapping_path is not None:
        candidates.append(mapping_path.parent / "kbm.json")
    if "/" not in profile_name and "\\" not in profile_name and profile_name not in ("", ".", ".."):
        candidates.append(PROFILES_DIR / profile_name / "kbm.json")
    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                log(f"WARN: gagal baca {cand} ({exc})")
    return {}


def scale_kbm(kbm: dict, mapping: dict, target_size: tuple[int, int] | None) -> dict:
    """Scale KBM key/camera/cursor coordinates proportionally from baseline to target_size."""
    if not kbm:
        return {}
    scaled = copy.deepcopy(kbm)
    base_res = scaled.get("resolution") or mapping.get("base_resolution") or mapping.get("resolution") or [1280, 720]
    if not isinstance(base_res, (list, tuple)) or len(base_res) != 2:
        base_res = [1280, 720]
    base_w, base_h = float(base_res[0]), float(base_res[1])
    if not (math.isfinite(base_w) and math.isfinite(base_h) and base_w > 0 and base_h > 0):
        base_w, base_h = 1280.0, 720.0

    cam_def = default_camera_cfg(base_w, base_h)
    cam = scaled.get("camera")
    if not isinstance(cam, dict):
        cam = dict(cam_def)
        scaled["camera"] = cam
    else:
        for k, v in cam_def.items():
            cam.setdefault(k, v)
    cam.setdefault("sensitivity", 1.0)
    cam.setdefault("idle_release_ms", 300)

    cursor = scaled.get("cursor")
    if not isinstance(cursor, dict):
        start_btn = mapping.get("buttons", {}).get("9", {})
        cursor = {
            "close_x": float(start_btn.get("x", 1190.0)),
            "close_y": float(start_btn.get("y", 44.0)),
            "sensitivity": 1.0,
        }
        scaled["cursor"] = cursor
    else:
        cursor.setdefault("close_x", round(base_w * 0.93, 1))
        cursor.setdefault("close_y", round(base_h * 0.06, 1))
        cursor.setdefault("sensitivity", 1.0)

    if target_size is None:
        return scaled

    tgt_w, tgt_h = float(target_size[0]), float(target_size[1])
    sx = tgt_w / base_w
    sy = tgt_h / base_h
    if abs(sx - 1.0) < 1e-4 and abs(sy - 1.0) < 1e-4:
        return scaled

    scaled["resolution"] = [int(target_size[0]), int(target_size[1])]
    scaled["base_resolution"] = [int(base_w), int(base_h)]

    for key in ("anchor_x", "min_x", "max_x"):
        cam[key] = round(float(cam[key]) * sx, 1)
    for key in ("anchor_y", "min_y", "max_y"):
        cam[key] = round(float(cam[key]) * sy, 1)

    cursor["close_x"] = round(float(cursor["close_x"]) * sx, 1)
    cursor["close_y"] = round(float(cursor["close_y"]) * sy, 1)

    bindings = scaled.get("bindings", {})
    if isinstance(bindings, dict):
        for info in bindings.values():
            if not isinstance(info, dict):
                continue
            action = info.get("action", "tap")
            if action == "macro":
                for k in ("from_x", "to_x"):
                    if k in info:
                        info[k] = round(float(info[k]) * sx, 1)
                for k in ("from_y", "to_y"):
                    if k in info:
                        info[k] = round(float(info[k]) * sy, 1)
            else:
                if "x" in info:
                    info["x"] = round(float(info["x"]) * sx, 1)
                if "y" in info:
                    info["y"] = round(float(info["y"]) * sy, 1)

    return scaled


def wasd_to_axes(w: bool, a: bool, s: bool, d: bool) -> tuple[float, float]:
    """Convert W/A/S/D booleans into a normalized 8-direction joystick vector (lx, ly)."""
    dx = (1.0 if d else 0.0) - (1.0 if a else 0.0)
    dy = (1.0 if s else 0.0) - (1.0 if w else 0.0)
    if dx == 0.0 and dy == 0.0:
        return 0.0, 0.0
    mag = math.hypot(dx, dy)
    return dx / mag, dy / mag


def step_camera_drag(
    cam_x: float,
    cam_y: float,
    dx: float,
    dy: float,
    cam_cfg: dict,
    active: bool,
) -> tuple[float, float, bool, list[str]]:
    """Compute next continuous camera drag point with seamless auto-recenter.

    Returns (new_x, new_y, new_active, daemon_cmds).
    """
    anchor_x = float(cam_cfg["anchor_x"])
    anchor_y = float(cam_cfg["anchor_y"])
    min_x = float(cam_cfg["min_x"])
    max_x = float(cam_cfg["max_x"])
    min_y = float(cam_cfg["min_y"])
    max_y = float(cam_cfg["max_y"])

    if dx == 0.0 and dy == 0.0:
        return cam_x, cam_y, active, []

    # Clamp single-event spike so one huge mouse jump never overshoots bounds excessively
    half_w = max(20.0, (max_x - min_x) * 0.45)
    half_h = max(20.0, (max_y - min_y) * 0.45)
    step_x = clamp(dx, -half_w, half_w)
    step_y = clamp(dy, -half_h, half_h)

    cmds: list[str] = []
    if not active:
        cx, cy = anchor_x, anchor_y
        cmds.append(f"TD {CAM_POINTER_ID} {cx:.1f} {cy:.1f}\n")
        nx = clamp(cx + step_x, min_x, max_x)
        ny = clamp(cy + step_y, min_y, max_y)
        cmds.append(f"TM {CAM_POINTER_ID} {nx:.1f} {ny:.1f}\n")
        return nx, ny, True, cmds

    next_x = cam_x + step_x
    next_y = cam_y + step_y
    if next_x < min_x or next_x > max_x or next_y < min_y or next_y > max_y:
        cx, cy = anchor_x, anchor_y
        cmds.append(f"TU {CAM_POINTER_ID}\n")
        cmds.append(f"TD {CAM_POINTER_ID} {cx:.1f} {cy:.1f}\n")
        nx = clamp(cx + step_x, min_x, max_x)
        ny = clamp(cy + step_y, min_y, max_y)
        cmds.append(f"TM {CAM_POINTER_ID} {nx:.1f} {ny:.1f}\n")
        return nx, ny, True, cmds

    cmds.append(f"TM {CAM_POINTER_ID} {next_x:.1f} {next_y:.1f}\n")
    return next_x, next_y, True, cmds


def build_pinch_frames(
    cx: float,
    cy: float,
    delta: float,
    res_w: float,
    res_h: float,
    scale: float = 1.0,
    steps: int = 6,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Compute symmetric 2-finger pinch-to-zoom trajectory frames.

    delta > 0 (scroll up)  -> zoom in  (pinch out: narrow -> wide)
    delta < 0 (scroll down) -> zoom out (pinch in:  wide -> narrow)
    """
    if not math.isfinite(delta) or delta == 0.0:
        return []
    s = max(0.5, scale)
    steps = max(2, steps)
    r_min = 42.0 * s
    span = clamp(abs(delta) * 95.0, 75.0, 170.0) * s
    r_max = r_min + span
    margin = max(r_min + 10.0 * s, min(res_w, res_h) * 0.14)
    scx = clamp(cx, margin, max(margin, res_w - margin))
    scy = clamp(cy, margin, max(margin, res_h - margin))

    # Diagonal 45-degree axis stays well clear of top/bottom system bars
    max_r_avail = min(scx - 10.0 * s, res_w - scx - 10.0 * s, scy - 10.0 * s, res_h - scy - 10.0 * s) / 0.70710678
    if max_r_avail > r_min + 10.0 * s:
        r_max = min(r_max, max_r_avail)
    else:
        r_max = r_min + 30.0 * s

    r_start, r_end = (r_min, r_max) if delta > 0 else (r_max, r_min)
    diag = 0.70710678
    frames: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for i in range(steps + 1):
        t = i / steps
        r = r_start + (r_end - r_start) * t
        ox = r * diag
        oy = r * diag
        p1 = (clamp(scx - ox, 4.0, res_w - 4.0), clamp(scy - oy, 4.0, res_h - 4.0))
        p2 = (clamp(scx + ox, 4.0, res_w - 4.0), clamp(scy + oy, 4.0, res_h - 4.0))
        frames.append((p1, p2))
    return frames


def parse_wm_size(output: str) -> tuple[int, int] | None:
    override_match = re.search(r"Override size:\s*(\d+)x(\d+)", output)
    physical_match = re.search(r"Physical size:\s*(\d+)x(\d+)", output)
    m = override_match or physical_match
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return max(w, h), min(w, h)


def detect_landscape_size(serial: str) -> tuple[int, int] | None:
    try:
        res = subprocess.run(
            ["adb", "-s", serial, "shell", "wm", "size"],
            capture_output=True,
            text=True,
            check=True,
        )
        return parse_wm_size(res.stdout)
    except Exception as exc:
        log(f"WARN: gagal deteksi wm size ({exc})")
        return None


def scale_mapping(mapping: dict, target_size: tuple[int, int] | None) -> tuple[dict, float, float]:
    scaled = copy.deepcopy(mapping)
    base_res = scaled.get("resolution", [1280, 720])
    if not isinstance(base_res, (list, tuple)) or len(base_res) != 2:
        raise ValueError(f"Format resolution tidak valid: {base_res!r}")
    base_w, base_h = float(base_res[0]), float(base_res[1])
    if not (math.isfinite(base_w) and math.isfinite(base_h) and base_w > 0 and base_h > 0):
        raise ValueError(f"Nilai resolution harus positif: {base_res!r}")

    if not isinstance(scaled.get("camera"), dict):
        scaled["camera"] = default_camera_cfg(base_w, base_h)
    else:
        cam_def = default_camera_cfg(base_w, base_h)
        for k, v in cam_def.items():
            scaled["camera"].setdefault(k, v)

    if target_size is None:
        return scaled, 1.0, 1.0

    tgt_w, tgt_h = float(target_size[0]), float(target_size[1])
    sx = tgt_w / base_w
    sy = tgt_h / base_h
    if abs(sx - 1.0) < 1e-4 and abs(sy - 1.0) < 1e-4:
        return scaled, 1.0, 1.0

    scaled["resolution"] = [int(target_size[0]), int(target_size[1])]
    scaled["base_resolution"] = [int(base_w), int(base_h)]

    cam = scaled["camera"]
    for key in ("anchor_x", "min_x", "max_x"):
        cam[key] = round(float(cam[key]) * sx, 1)
    for key in ("anchor_y", "min_y", "max_y"):
        cam[key] = round(float(cam[key]) * sy, 1)

    if "hold_drag" in scaled and "radius" in scaled["hold_drag"]:
        scaled["hold_drag"]["radius"] = round(float(scaled["hold_drag"]["radius"]) * min(sx, sy), 1)

    for info in scaled.get("buttons", {}).values():
        info["x"] = round(float(info["x"]) * sx, 1)
        info["y"] = round(float(info["y"]) * sy, 1)

    combos = scaled.get("combos", {})
    for info in combos.get("taps", {}).values():
        info["x"] = round(float(info["x"]) * sx, 1)
        info["y"] = round(float(info["y"]) * sy, 1)
    for info in combos.get("macros", {}).values():
        info["from_x"] = round(float(info["from_x"]) * sx, 1)
        info["from_y"] = round(float(info["from_y"]) * sy, 1)
        info["to_x"] = round(float(info["to_x"]) * sx, 1)
        info["to_y"] = round(float(info["to_y"]) * sy, 1)

    return scaled, sx, sy


def detect_adb_serial() -> str:
    override = os.environ.get("ADB_SERIAL", "").strip()
    if override:
        return override
    res = subprocess.run(
        ["adb", "devices"],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in res.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    raise RuntimeError("Tidak ada device ADB berstatus 'device'. Cek `adb devices`.")


def push_dex(serial: str) -> None:
    if not DEX_LOCAL.is_file():
        raise FileNotFoundError(f"File DEX tidak ditemukan: {DEX_LOCAL}")
    res = subprocess.run(
        ["adb", "-s", serial, "push", str(DEX_LOCAL), DEX_REMOTE],
        capture_output=True,
        text=True,
        check=True,
    )
    log(f"DEX pushed ke {serial}:{DEX_REMOTE} ({res.stdout.strip()})")


def ensure_cursor_service(serial: str) -> None:
    component = "com.gpbridge.cursor/.CursorService"
    for cmd_name in ("start-foreground-service", "startservice"):
        try:
            res = subprocess.run(
                ["adb", "-s", serial, "shell", "am", cmd_name, "-n", component],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception as exc:
            log(f"WARN: gagal menjalankan CursorService ({exc})")
            return
        combined = f"{res.stdout}\n{res.stderr}".strip()
        if res.returncode == 0 and "Error:" not in combined and "does not exist" not in combined:
            log(f"CursorService aktif ({cmd_name})")
            return
        if "does not exist" in combined or "not found" in combined:
            log("CursorOverlay APK belum terpasang di device (lewati auto-start overlay)")
            return
    log(f"WARN: CursorService tidak bisa dimulai ({combined})")


class DaemonManager:
    def __init__(
        self,
        serial: str,
        mapping: dict,
        profile_name: str = DEFAULT_PROFILE,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        settings: dict | None = None,
        kbm: dict | None = None,
    ) -> None:
        self.serial = serial
        self.mapping = mapping
        self.kbm: dict = kbm or {}
        self.profile_name = profile_name
        self.target_size: tuple[int, int] | None = None
        self.scale_x = scale_x
        self.scale_y = scale_y
        self.res_w, self.res_h = mapping.get("resolution", [1280, 720])
        self.cam_cfg = mapping.get("camera") or default_camera_cfg(float(self.res_w), float(self.res_h))
        self.hold_cfg = mapping.get("hold_drag", {"button": 2, "radius": 220.0, "threshold": 0.25})
        self.btn_map: dict[int, dict] = {
            int(k): v for k, v in mapping.get("buttons", {}).items()
        }
        combo_cfg = mapping.get("combos", {})
        self.mod_btn = int(combo_cfg.get("modifier_button", 6))
        self.mod_threshold = float(combo_cfg.get("modifier_threshold", 0.35))
        self.combo_taps: dict[int, dict] = {
            int(k): v for k, v in combo_cfg.get("taps", {}).items()
        }
        self.combo_macros: dict[int, dict] = {
            int(k): v for k, v in combo_cfg.get("macros", {}).items()
        }

        loaded = settings if settings is not None else load_settings(mapping)
        self.deadzone = float(loaded["deadzone"])
        self.cam_sens_x = float(loaded["cam_sens_x"])
        self.cam_sens_y = float(loaded["cam_sens_y"])
        self.cam_curve = float(loaded["cam_curve"])
        self.eye_drag_sensitivity = float(loaded["eye_drag_sensitivity"])
        self.mouse_speed = float(loaded["mouse_speed"])
        self.stream_id = str(loaded.get("stream_id", ""))
        self.kbm_mouse_sens = 1.0
        self._save_task: asyncio.Task | None = None

        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.reader_tasks: list[asyncio.Task] = []
        self.last_restart = 0.0
        self.stopping = False

        # Pointer tracking
        self.btn_pointers: dict[int, int] = {}
        self.combo_pointers: dict[int, int] = {}
        self.combo_consumed: set[int] = set()
        self.active_pids: set[int] = set()
        self.l2_btn_down = False
        self.l2_axis_down = False

        # Virtual Mouse Mode state (toggle with L2 + R3 or KBM Alt/~)
        self.mouse_mode = False
        self.mx = float(self.res_w) * 0.5
        self.my = float(self.res_h) * 0.5
        self.mouse_left_pid: int | None = None
        self.mouse_close_pid: int | None = None
        self.on_mode_change: Callable[[str], None] | None = None
        self.on_kbm_mode_change: Callable[[str], None] | None = None
        self.on_daemon_status: Callable[[bool], None] | None = None
        self.on_profile_change: Callable[[str], None] | None = None
        self.on_mouse_pos: Callable[[int, int, int, int], None] | None = None
        self._last_daemon_ok: bool | None = None
        self._last_pos_sent: tuple[int, int] | None = None
        self._last_pos_emit = 0.0

        # KBM OTG state
        self.desktop_passthrough = is_desktop_passthrough_profile(self.mapping, self.kbm)
        self.profile_mode = "desktop_passthrough" if self.desktop_passthrough else "game"
        default_kbm_mode = str(self.kbm.get("default_kbm_mode", "")).strip().lower() if isinstance(self.kbm, dict) else ""
        if self.desktop_passthrough or default_kbm_mode == "free_cursor":
            self.kbm_mode = "free_cursor"
            self.mouse_mode = True
        else:
            self.kbm_mode = "camera_lock"
        self.kbm_hide_remote_cursor = False
        self.kbm_bindings: dict[str, dict] = {}
        self.kbm_cam_cfg: dict = dict(self.cam_cfg)
        self.kbm_cursor_cfg: dict = {}
        self.kbm_key_pointers: dict[str, int] = {}
        self.raw_keys_down: set[int] = set()
        self.desktop_mouse_buttons: set[int] = set()
        self.kbm_wasd = {"w": False, "a": False, "s": False, "d": False}
        self.kbm_cam_active = False
        self.kbm_cam_x = float(self.cam_cfg["anchor_x"])
        self.kbm_cam_y = float(self.cam_cfg["anchor_y"])
        self.kbm_cam_last_ts = 0.0
        self.pinch_task: asyncio.Task | None = None
        self.on_profile_mode_change: Callable[[str], None] | None = None
        self._load_kbm_attrs()

        # Stick state
        self.lx = 0.0
        self.ly = 0.0
        self.rx = 0.0
        self.ry = 0.0
        self.lt = 0.0
        self.rt = 0.0

        # Hold-to-drag state (button X — RIGHT stick ONLY, incremental smooth velocity)
        self.hold_btn = int(self.hold_cfg.get("button", 2))
        self.hold_radius = float(self.hold_cfg.get("radius", 220.0))
        self.hold_threshold = float(self.hold_cfg.get("threshold", 0.25))
        self.x_drag_x = 0.0
        self.x_drag_y = 0.0
        self.x_hold_last_x = 0.0
        self.x_hold_last_y = 0.0
        self.macro_task: asyncio.Task | None = None

        # Camera drag state (pointerId = 0)
        self.cam_active = False
        self.cam_x = float(self.cam_cfg["anchor_x"])
        self.cam_y = float(self.cam_cfg["anchor_y"])
        self.tick_task: asyncio.Task | None = None

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    @property
    def modifier_down(self) -> bool:
        return self.l2_btn_down or self.l2_axis_down

    def current_settings(self) -> dict:
        return {
            "deadzone": round(self.deadzone, 2),
            "cam_sens_x": round(self.cam_sens_x, 1),
            "cam_sens_y": round(self.cam_sens_y, 1),
            "cam_curve": round(self.cam_curve, 2),
            "eye_drag_sensitivity": round(self.eye_drag_sensitivity, 1),
            "mouse_speed": round(self.mouse_speed, 1),
            "stream_id": self.stream_id,
        }

    def _load_kbm_attrs(self) -> None:
        raw_bindings = self.kbm.get("bindings", {}) if isinstance(self.kbm, dict) else {}
        self.kbm_bindings = {
            str(code): info for code, info in raw_bindings.items() if isinstance(info, dict)
        }
        cam = self.kbm.get("camera") if isinstance(self.kbm, dict) else None
        self.kbm_cam_cfg = dict(cam) if isinstance(cam, dict) else dict(self.cam_cfg)
        self.kbm_cam_cfg.setdefault("sensitivity", 1.0)
        self.kbm_cam_cfg.setdefault("idle_release_ms", 300)
        cur = self.kbm.get("cursor") if isinstance(self.kbm, dict) else None
        if isinstance(cur, dict):
            self.kbm_cursor_cfg = dict(cur)
        else:
            start_info = self.btn_map.get(9)
            self.kbm_cursor_cfg = {
                "close_x": float(start_info["x"]) if start_info else 1190.0 * self.scale_x,
                "close_y": float(start_info["y"]) if start_info else 44.0 * self.scale_y,
                "sensitivity": 1.0,
            }
        self.kbm_cam_x = float(self.kbm_cam_cfg["anchor_x"])
        self.kbm_cam_y = float(self.kbm_cam_cfg["anchor_y"])

    def _notify_mode(self) -> None:
        if self.on_mode_change is not None:
            self.on_mode_change("mouse" if self.mouse_mode else "game")

    def _notify_kbm_mode(self) -> None:
        if self.on_kbm_mode_change is not None:
            self.on_kbm_mode_change(self.kbm_mode)

    def _notify_profile_mode(self) -> None:
        if self.on_profile_mode_change is not None:
            self.on_profile_mode_change(self.profile_mode)

    def _notify_daemon(self, ok: bool) -> None:
        if self._last_daemon_ok == ok:
            return
        self._last_daemon_ok = ok
        if self.on_daemon_status is not None:
            self.on_daemon_status(ok)

    def _mouse_base_coords(self) -> tuple[int, int]:
        bx = round(self.mx / self.scale_x) if self.scale_x > 0 else round(self.mx)
        by = round(self.my / self.scale_y) if self.scale_y > 0 else round(self.my)
        return int(bx), int(by)

    def _emit_mouse_pos(self, force: bool = False) -> None:
        if self.on_mouse_pos is None:
            return
        sx, sy = int(round(self.mx)), int(round(self.my))
        now = time.monotonic()
        if not force:
            if (sx, sy) == self._last_pos_sent:
                return
            if now - self._last_pos_emit < 0.08:
                return
        self._last_pos_sent = (sx, sy)
        self._last_pos_emit = now
        bx, by = self._mouse_base_coords()
        self.on_mouse_pos(sx, sy, bx, by)

    async def apply_profile(
        self,
        profile_name: str,
        mapping: dict,
        scale_x: float,
        scale_y: float,
        kbm: dict | None = None,
    ) -> None:
        await self.reset_all()
        self.profile_name = profile_name
        self.mapping = mapping
        self.kbm = kbm if kbm is not None else {}
        self.scale_x = scale_x
        self.scale_y = scale_y
        self.res_w, self.res_h = mapping.get("resolution", [1280, 720])
        self.cam_cfg = mapping.get("camera") or default_camera_cfg(float(self.res_w), float(self.res_h))
        self.hold_cfg = mapping.get("hold_drag", {"button": 2, "radius": 220.0, "threshold": 0.25})
        self.btn_map = {int(k): v for k, v in mapping.get("buttons", {}).items()}
        combo_cfg = mapping.get("combos", {})
        self.mod_btn = int(combo_cfg.get("modifier_button", 6))
        self.mod_threshold = float(combo_cfg.get("modifier_threshold", 0.35))
        self.combo_taps = {int(k): v for k, v in combo_cfg.get("taps", {}).items()}
        self.combo_macros = {int(k): v for k, v in combo_cfg.get("macros", {}).items()}
        self.hold_btn = int(self.hold_cfg.get("button", 2))
        self.hold_radius = float(self.hold_cfg.get("radius", 220.0))
        self.hold_threshold = float(self.hold_cfg.get("threshold", 0.25))
        self.cam_x = float(self.cam_cfg["anchor_x"])
        self.cam_y = float(self.cam_cfg["anchor_y"])
        self.mx = clamp(self.mx, 0.0, float(self.res_w))
        self.my = clamp(self.my, 0.0, float(self.res_h))
        self._load_kbm_attrs()
        self.desktop_passthrough = is_desktop_passthrough_profile(self.mapping, self.kbm)
        self.profile_mode = "desktop_passthrough" if self.desktop_passthrough else "game"
        default_kbm_mode = str(self.kbm.get("default_kbm_mode", "")).strip().lower() if isinstance(self.kbm, dict) else ""
        if self.desktop_passthrough or default_kbm_mode == "free_cursor":
            self.kbm_mode = "free_cursor"
            self.mouse_mode = True
        else:
            self.kbm_mode = "camera_lock"
            self.mouse_mode = False
        self._last_pos_sent = None
        log(
            f"PROFILE switched -> {profile_name} "
            f"[mode={self.profile_mode}, kbm_mode={self.kbm_mode}] "
            f"({len(self.btn_map)} gamepad, {len(self.kbm_bindings)} kbm)"
        )
        if self.on_profile_change is not None:
            self.on_profile_change(profile_name)
        self._notify_profile_mode()
        self._notify_kbm_mode()
        self._notify_mode()

    def _schedule_save_settings(self) -> None:
        if self._save_task is not None and not self._save_task.done():
            self._save_task.cancel()
        self._save_task = asyncio.create_task(self._debounced_save_settings())

    async def _debounced_save_settings(self) -> None:
        try:
            await asyncio.sleep(SETTINGS_DEBOUNCE_S)
            self.write_settings_now()
        except asyncio.CancelledError:
            raise

    def write_settings_now(self) -> None:
        try:
            payload = json.dumps(self.current_settings(), indent=2) + "\n"
            tmp = SETTINGS_FILE.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(SETTINGS_FILE)
        except OSError as exc:
            log(f"WARN: gagal simpan settings.json ({exc})")

    async def start(self) -> None:
        async with self.lock:
            await self._start_locked()
        if self.tick_task is None or self.tick_task.done():
            self.tick_task = asyncio.create_task(self._tick_loop())

    async def _start_locked(self) -> None:
        if self.alive:
            return
        for task in self.reader_tasks:
            task.cancel()
        self.reader_tasks = []
        remote_cmd = f"CLASSPATH={DEX_REMOTE} /system/bin/app_process64 /system/bin GamepadDaemon"
        if DEVICE_ID_OVERRIDE:
            remote_cmd += f" {DEVICE_ID_OVERRIDE}"
        cmd = ["adb", "-s", self.serial, "shell", remote_cmd]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.btn_pointers.clear()
        self.combo_pointers.clear()
        self.combo_consumed.clear()
        self.kbm_key_pointers.clear()
        self.raw_keys_down.clear()
        self.desktop_mouse_buttons.clear()
        self.active_pids.clear()
        self.mouse_left_pid = None
        self.mouse_close_pid = None
        self.cam_active = False
        self.kbm_cam_active = False
        proc_ref = self.proc
        self.reader_tasks = [
            asyncio.create_task(self._pump_stream(proc_ref.stdout, "daemon:out", proc_ref)),
            asyncio.create_task(self._pump_stream(proc_ref.stderr, "daemon:err", proc_ref)),
        ]
        self._notify_daemon(True)
        log(f"GamepadDaemon dimulai (pid={self.proc.pid})")

    async def _pump_stream(
        self,
        stream: asyncio.StreamReader | None,
        label: str,
        proc_ref: asyncio.subprocess.Process | None = None,
    ) -> None:
        if stream is None:
            return
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    log(f"{label}: {text}")
        finally:
            if label == "daemon:out" and proc_ref is self.proc and not self.stopping:
                self._notify_daemon(False)

    async def send_line(self, line: str) -> None:
        async with self.lock:
            if not self.alive:
                if self.stopping:
                    return
                self._notify_daemon(False)
                now = time.monotonic()
                if now - self.last_restart < 1.0:
                    return
                self.last_restart = now
                log("Daemon tidak aktif, mencoba restart...")
                try:
                    await self._start_locked()
                except Exception as exc:
                    log(f"Gagal restart daemon: {exc}")
                    self._notify_daemon(False)
                    return
            assert self.proc is not None and self.proc.stdin is not None
            try:
                self.proc.stdin.write(line.encode("ascii"))
                await asyncio.wait_for(self.proc.stdin.drain(), timeout=0.5)
            except (BrokenPipeError, ConnectionResetError, OSError, asyncio.TimeoutError) as exc:
                log(f"Pipe daemon error: {exc}")
                self._notify_daemon(False)

    def _alloc_pointer_id(self) -> int | None:
        for pid in BUTTON_POINTER_POOL:
            if pid not in self.active_pids:
                self.active_pids.add(pid)
                return pid
        return None

    def _free_pointer_id(self, pid: int) -> None:
        self.active_pids.discard(pid)

    async def _cancel_macro(self) -> None:
        task = self.macro_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.macro_task is task:
            self.macro_task = None

    async def _cancel_pinch(self) -> None:
        task = self.pinch_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.pinch_task is task:
            self.pinch_task = None

    async def toggle_mouse_mode(self) -> None:
        await self._cancel_macro()
        self.btn_pointers.clear()
        self.combo_pointers.clear()
        self.active_pids.clear()
        self.mouse_left_pid = None
        self.mouse_close_pid = None
        self.cam_active = False

        self.mouse_mode = not self.mouse_mode
        self.kbm_mode = "free_cursor" if self.mouse_mode else "camera_lock"
        self.kbm_key_pointers.clear()
        self.kbm_cam_active = False
        self.kbm_wasd = {"w": False, "a": False, "s": False, "d": False}
        if self.mouse_mode:
            self.mx = clamp(self.mx, 0.0, float(self.res_w))
            self.my = clamp(self.my, 0.0, float(self.res_h))
            await self.send_line(f"{ZERO_AXES_CMD}TR\nMH {self.mx:.1f} {self.my:.1f}\n")
            log(f"MODE -> MOUSE ({self.mx:.0f},{self.my:.0f})")
            self._notify_mode()
            self._notify_kbm_mode()
            self._emit_mouse_pos(force=True)
        else:
            self._last_pos_sent = None
            await self.send_line(f"{ZERO_AXES_CMD}TR\nMOFF\n")
            log("MODE -> GAME [cursor hidden]")
            self._notify_mode()
            self._notify_kbm_mode()

    async def set_kbm_mode(self, mode: str, hide_remote_cursor: bool | None = None) -> None:
        if hide_remote_cursor is not None:
            self.kbm_hide_remote_cursor = bool(hide_remote_cursor)
        if self.desktop_passthrough:
            # Desktop passthrough always stays in native free_cursor mouse/keyboard mode
            self.kbm_mode = "free_cursor"
            self.mouse_mode = True
            cursor_cmd = "MOFF\n" if self.kbm_hide_remote_cursor else f"MM {self.mx:.1f} {self.my:.1f} 1\n"
            await self.send_line(cursor_cmd)
            self._notify_mode()
            self._notify_kbm_mode()
            return
        if mode == "toggle":
            target = "free_cursor" if self.kbm_mode == "camera_lock" else "camera_lock"
        elif mode in ("camera_lock", "free_cursor"):
            target = mode
        else:
            return
        if target == self.kbm_mode and ((target == "free_cursor") == self.mouse_mode):
            if target == "free_cursor" and self.kbm_hide_remote_cursor:
                await self.send_line("MOFF\n")
            return
        await self._cancel_macro()
        await self._cancel_pinch()
        self.btn_pointers.clear()
        self.combo_pointers.clear()
        self.kbm_key_pointers.clear()
        self.active_pids.clear()
        self.mouse_left_pid = None
        self.mouse_close_pid = None
        self.cam_active = False
        self.kbm_cam_active = False
        self.kbm_wasd = {"w": False, "a": False, "s": False, "d": False}
        self.lx = 0.0
        self.ly = 0.0

        self.kbm_mode = target
        self.mouse_mode = (target == "free_cursor")
        if self.mouse_mode:
            self.mx = clamp(self.mx, 0.0, float(self.res_w))
            self.my = clamp(self.my, 0.0, float(self.res_h))
            cursor_cmd = "MOFF\n" if self.kbm_hide_remote_cursor else f"MH {self.mx:.1f} {self.my:.1f}\n"
            await self.send_line(f"{ZERO_AXES_CMD}TR\n{cursor_cmd}")
            log(
                f"KBM MODE -> FREE_CURSOR ({self.mx:.0f},{self.my:.0f}) "
                f"[remote_cursor={'hidden' if self.kbm_hide_remote_cursor else 'visible'}]"
            )
            self._notify_mode()
            self._notify_kbm_mode()
            self._emit_mouse_pos(force=True)
        else:
            self._last_pos_sent = None
            await self.send_line(f"{ZERO_AXES_CMD}TR\nMOFF\n")
            log("KBM MODE -> CAMERA_LOCK [cursor hidden]")
            self._notify_mode()
            self._notify_kbm_mode()

    async def handle_kbm_wasd(self, msg: dict) -> None:
        if self.desktop_passthrough:
            return
        for k in ("w", "a", "s", "d"):
            if k in msg:
                self.kbm_wasd[k] = bool(msg[k])
        if self.mouse_mode:
            self.lx, self.ly = 0.0, 0.0
            return
        self.lx, self.ly = wasd_to_axes(
            self.kbm_wasd["w"],
            self.kbm_wasd["a"],
            self.kbm_wasd["s"],
            self.kbm_wasd["d"],
        )
        await self.send_line(
            f"A {self.lx:.3f} {self.ly:.3f} 0 0 {self.lt:.3f} {self.rt:.3f} 0 0\n"
        )

    async def handle_kbm_mouse_delta(self, msg: dict) -> None:
        if self.desktop_passthrough or self.mouse_mode:
            return
        try:
            raw_dx = float(msg.get("dx", 0.0))
            raw_dy = float(msg.get("dy", 0.0))
        except (TypeError, ValueError):
            return
        if not (math.isfinite(raw_dx) and math.isfinite(raw_dy)):
            return
        if raw_dx == 0.0 and raw_dy == 0.0:
            return
        if self.cam_active:
            self.cam_active = False
        cfg_sens = float(self.kbm_cam_cfg.get("sensitivity", 1.0))
        client_sens = float(msg.get("sens", self.kbm_mouse_sens)) if "sens" in msg else self.kbm_mouse_sens
        if not math.isfinite(client_sens):
            client_sens = 1.0
        eff_sens = clamp(cfg_sens * client_sens, 0.1, 8.0)
        dx = raw_dx * eff_sens * self.scale_x
        dy = raw_dy * eff_sens * self.scale_y
        nx, ny, active, cmds = step_camera_drag(
            self.kbm_cam_x,
            self.kbm_cam_y,
            dx,
            dy,
            self.kbm_cam_cfg,
            self.kbm_cam_active,
        )
        self.kbm_cam_x = nx
        self.kbm_cam_y = ny
        self.kbm_cam_active = active
        self.kbm_cam_last_ts = time.monotonic()
        if cmds:
            await self.send_line("".join(cmds))

    def _apply_cursor_coords(self, msg: dict) -> bool:
        """Update (mx, my) from x/y (normalized 0..1 or screen px). Returns True if changed."""
        if "x" not in msg or "y" not in msg:
            return False
        try:
            tx = float(msg["x"])
            ty = float(msg["y"])
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(tx) and math.isfinite(ty)):
            return False
        if msg.get("normalized", False):
            tx = clamp(tx, 0.0, 1.0) * float(self.res_w)
            ty = clamp(ty, 0.0, 1.0) * float(self.res_h)
        nx = clamp(tx, 0.0, float(self.res_w))
        ny = clamp(ty, 0.0, float(self.res_h))
        moved = (nx != self.mx or ny != self.my)
        self.mx, self.my = nx, ny
        return moved

    async def handle_kbm_cursor(self, msg: dict) -> None:
        if "hide_remote_cursor" in msg:
            self.kbm_hide_remote_cursor = bool(msg["hide_remote_cursor"])
        if not self.mouse_mode:
            await self.set_kbm_mode("free_cursor", hide_remote_cursor=self.kbm_hide_remote_cursor)
        action = str(msg.get("action", "move")).lower()
        if self.desktop_passthrough:
            if action == "move":
                if "x" in msg and "y" in msg:
                    moved = self._apply_cursor_coords(msg)
                else:
                    try:
                        rdx = float(msg.get("dx", 0.0))
                        rdy = float(msg.get("dy", 0.0))
                    except (TypeError, ValueError):
                        return
                    if not (math.isfinite(rdx) and math.isfinite(rdy)):
                        return
                    cur_sens = float(self.kbm_cursor_cfg.get("sensitivity", 1.0)) * self.kbm_mouse_sens
                    cur_sens = clamp(cur_sens, 0.1, 8.0)
                    nx = clamp(self.mx + rdx * cur_sens * self.scale_x, 0.0, float(self.res_w))
                    ny = clamp(self.my + rdy * cur_sens * self.scale_y, 0.0, float(self.res_h))
                    moved = (nx != self.mx or ny != self.my)
                    self.mx, self.my = nx, ny
                if moved:
                    show_udp = 0 if self.kbm_hide_remote_cursor else 1
                    await self.send_line(f"MM {self.mx:.1f} {self.my:.1f} {show_udp}\n")
                    self._emit_mouse_pos()
            elif action in ("down", "up"):
                state = 1 if action == "down" else 0
                btn = str(msg.get("button", "left")).lower()
                btn_bit_map = {"left": 1, "right": 2, "middle": 4}
                btn_bit = btn_bit_map.get(btn)
                if btn_bit is None:
                    return
                self._apply_cursor_coords(msg)
                if state == 1:
                    self.desktop_mouse_buttons.add(btn_bit)
                else:
                    self.desktop_mouse_buttons.discard(btn_bit)
                if DEBUG_KEYS:
                    log(f"DESKTOP MOUSE {btn.upper()} {'DOWN' if state else 'UP'} @ ({self.mx:.0f},{self.my:.0f})")
                await self.send_line(f"MB {btn_bit} {state} {self.mx:.1f} {self.my:.1f}\n")
            return
        if action == "move":
            if "x" in msg and "y" in msg:
                moved = self._apply_cursor_coords(msg)
            else:
                try:
                    rdx = float(msg.get("dx", 0.0))
                    rdy = float(msg.get("dy", 0.0))
                except (TypeError, ValueError):
                    return
                if not (math.isfinite(rdx) and math.isfinite(rdy)):
                    return
                cur_sens = float(self.kbm_cursor_cfg.get("sensitivity", 1.0)) * self.kbm_mouse_sens
                cur_sens = clamp(cur_sens, 0.1, 8.0)
                nx = clamp(self.mx + rdx * cur_sens * self.scale_x, 0.0, float(self.res_w))
                ny = clamp(self.my + rdy * cur_sens * self.scale_y, 0.0, float(self.res_h))
                moved = (nx != self.mx or ny != self.my)
                self.mx, self.my = nx, ny
            if moved:
                cmd = "" if self.kbm_hide_remote_cursor else f"MH {self.mx:.1f} {self.my:.1f}\n"
                if self.mouse_left_pid is not None:
                    cmd += f"TM {self.mouse_left_pid} {self.mx:.1f} {self.my:.1f}\n"
                if cmd:
                    await self.send_line(cmd)
                self._emit_mouse_pos()
        elif action in ("down", "up"):
            state = 1 if action == "down" else 0
            btn = str(msg.get("button", "left")).lower()
            moved = self._apply_cursor_coords(msg)
            if btn == "left":
                if state == 0 and moved and self.mouse_left_pid is not None:
                    await self.send_line(f"TM {self.mouse_left_pid} {self.mx:.1f} {self.my:.1f}\n")
                await self._toggle_mouse_pointer("mouse_left_pid", state, self.mx, self.my, "CLICK")
            elif btn == "right":
                cx = float(self.kbm_cursor_cfg.get("close_x", 1190.0 * self.scale_x))
                cy = float(self.kbm_cursor_cfg.get("close_y", 44.0 * self.scale_y))
                await self._toggle_mouse_pointer("mouse_close_pid", state, cx, cy, "CLOSE(X)")
            elif btn == "middle" and state == 1:
                self.mx = float(self.res_w) * 0.5
                self.my = float(self.res_h) * 0.5
                if not self.kbm_hide_remote_cursor:
                    await self.send_line(f"MH {self.mx:.1f} {self.my:.1f}\n")
                self._emit_mouse_pos(force=True)

    async def _run_pinch_zoom(self, cx: float, cy: float, delta: float) -> None:
        p1 = self._alloc_pointer_id()
        p2 = self._alloc_pointer_id() if p1 is not None else None
        if p1 is None or p2 is None:
            if p1 is not None:
                self._free_pointer_id(p1)
            log("WARN: pool pointer tidak cukup untuk 2-finger pinch")
            return
        frames = build_pinch_frames(
            cx,
            cy,
            delta,
            float(self.res_w),
            float(self.res_h),
            scale=min(self.scale_x, self.scale_y),
            steps=6,
        )
        if not frames:
            self._free_pointer_id(p1)
            self._free_pointer_id(p2)
            return
        if DEBUG_KEYS:
            direction = "ZOOM_IN" if delta > 0 else "ZOOM_OUT"
            log(f"PINCH {direction} p{p1}/p{p2} @ ({cx:.0f},{cy:.0f}) delta={delta:.2f}")
        try:
            (x1, y1), (x2, y2) = frames[0]
            await self.send_line(f"TD {p1} {x1:.1f} {y1:.1f}\nTD {p2} {x2:.1f} {y2:.1f}\n")
            for (x1, y1), (x2, y2) in frames[1:]:
                await asyncio.sleep(0.016)
                await self.send_line(f"TM {p1} {x1:.1f} {y1:.1f}\nTM {p2} {x2:.1f} {y2:.1f}\n")
            await asyncio.sleep(0.012)
        except asyncio.CancelledError:
            raise
        finally:
            await self.send_line(f"TU {p1}\nTU {p2}\n")
            self._free_pointer_id(p1)
            self._free_pointer_id(p2)

    async def handle_kbm_scroll(self, msg: dict) -> None:
        try:
            delta = float(msg.get("delta", 0.0))
        except (TypeError, ValueError):
            return
        if not math.isfinite(delta):
            return
        try:
            hdelta = float(msg.get("hdelta", 0.0))
        except (TypeError, ValueError):
            hdelta = 0.0
        if not math.isfinite(hdelta):
            hdelta = 0.0
        if delta == 0.0 and hdelta == 0.0:
            return
        if "x" in msg and "y" in msg:
            try:
                tx = float(msg["x"])
                ty = float(msg["y"])
                if not (math.isfinite(tx) and math.isfinite(ty)):
                    raise ValueError("non-finite")
                if msg.get("normalized", False):
                    cx = clamp(tx, 0.0, 1.0) * float(self.res_w)
                    cy = clamp(ty, 0.0, 1.0) * float(self.res_h)
                else:
                    cx = clamp(tx, 0.0, float(self.res_w))
                    cy = clamp(ty, 0.0, float(self.res_h))
            except (TypeError, ValueError):
                cx = self.mx if self.mouse_mode else float(self.res_w) * 0.5
                cy = self.my if self.mouse_mode else float(self.res_h) * 0.5
        elif self.mouse_mode:
            cx, cy = self.mx, self.my
        else:
            cx, cy = float(self.res_w) * 0.5, float(self.res_h) * 0.5

        if self.desktop_passthrough:
            self.mx, self.my = cx, cy
            if DEBUG_KEYS:
                log(f"DESKTOP SCROLL v={delta:.2f} h={hdelta:.2f} @ ({cx:.0f},{cy:.0f})")
            await self.send_line(f"MS {delta:.3f} {hdelta:.3f} {cx:.1f} {cy:.1f}\n")
            return
        if delta == 0.0:
            return
        await self._cancel_pinch()
        self.pinch_task = asyncio.create_task(self._run_pinch_zoom(cx, cy, delta))

    async def handle_kbm_raw_key(self, msg: dict) -> None:
        try:
            key_code = int(msg.get("keyCode", msg.get("keycode", -1)))
        except (TypeError, ValueError):
            return
        if key_code <= 0 or key_code > 500:
            return
        raw_action = msg.get("action")
        if raw_action is not None:
            is_down = str(raw_action).lower() in ("down", "1", "true", "press")
        elif "state" in msg:
            is_down = int(msg["state"]) == 1
        else:
            return
        try:
            meta_state = int(msg.get("metaState", msg.get("meta", 0))) & 0x7FFFFFFF
        except (TypeError, ValueError):
            meta_state = 0
        try:
            repeat = max(0, min(int(msg.get("repeat", 0)), 100))
        except (TypeError, ValueError):
            repeat = 0

        if is_down:
            self.raw_keys_down.add(key_code)
        else:
            self.raw_keys_down.discard(key_code)
        if DEBUG_KEYS:
            log(f"DESKTOP KEY code={key_code} {'DOWN' if is_down else 'UP'} meta=0x{meta_state:x} rep={repeat}")
        await self.send_line(f"RK {key_code} {1 if is_down else 0} {meta_state} {repeat}\n")

    async def handle_kbm_key(self, msg: dict) -> None:
        if self.desktop_passthrough:
            return
        code = str(msg.get("code", "")).strip()
        if not code:
            return
        raw_action = msg.get("action")
        if raw_action is not None:
            is_down = str(raw_action).lower() in ("down", "1", "true", "press")
        elif "state" in msg:
            is_down = int(msg["state"]) == 1
        elif "pressed" in msg:
            is_down = bool(msg["pressed"])
        else:
            return

        # In Free Cursor mode, map mouse clicks to cursor actions and Esc to Close X
        if self.mouse_mode:
            if code == "MouseLeft":
                await self.handle_kbm_cursor({"action": "down" if is_down else "up", "button": "left"})
                return
            if code == "MouseRight":
                await self.handle_kbm_cursor({"action": "down" if is_down else "up", "button": "right"})
                return
            if code == "MouseMiddle" and is_down:
                await self.handle_kbm_cursor({"action": "down", "button": "middle"})
                return
            if code == "Escape":
                await self.handle_kbm_cursor({"action": "down" if is_down else "up", "button": "right"})
                return
            return

        info = self.kbm_bindings.get(code)
        if info is None:
            return
        action = str(info.get("action", "tap")).lower()
        if action == "mouse_mode_toggle":
            if is_down:
                await self.set_kbm_mode("toggle")
            return
        if action == "macro":
            if is_down:
                await self._cancel_macro()
                macro_cfg = {**info, "name": code}
                self.macro_task = asyncio.create_task(self._run_werewolf_macro(macro_cfg))
            return

        if is_down:
            if code in self.kbm_key_pointers:
                return
            pid = self._alloc_pointer_id()
            if pid is None:
                log(f"WARN: pool pointer penuh (kbm {code} diabaikan)")
                return
            self.kbm_key_pointers[code] = pid
            x = float(info["x"])
            y = float(info["y"])
            if DEBUG_KEYS:
                log(f"KBM {code}({info.get('label', '')}) DOWN p{pid} @ ({x:.0f},{y:.0f})")
            await self.send_line(f"TD {pid} {x:.1f} {y:.1f}\n")
        else:
            pid = self.kbm_key_pointers.pop(code, None)
            if pid is None:
                return
            if DEBUG_KEYS:
                log(f"KBM {code}({info.get('label', '')}) UP p{pid}")
            await self.send_line(f"TU {pid}\n")
            self._free_pointer_id(pid)

    async def handle_json_message(self, raw: str) -> bool:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return False
        if not isinstance(msg, dict):
            return False
        mtype = str(msg.get("type", "")).strip()
        if mtype == "kbm_wasd":
            await self.handle_kbm_wasd(msg)
        elif mtype == "kbm_mouse_delta":
            await self.handle_kbm_mouse_delta(msg)
        elif mtype == "kbm_cursor":
            await self.handle_kbm_cursor(msg)
        elif mtype == "kbm_scroll":
            await self.handle_kbm_scroll(msg)
        elif mtype == "kbm_key":
            await self.handle_kbm_key(msg)
        elif mtype == "kbm_raw_key":
            await self.handle_kbm_raw_key(msg)
        elif mtype == "kbm_mode":
            hide_remote = msg.get("hide_remote_cursor")
            await self.set_kbm_mode(
                str(msg.get("mode", "toggle")).lower(),
                hide_remote_cursor=hide_remote if isinstance(hide_remote, bool) else None,
            )
        elif mtype == "kbm_sens":
            try:
                val = float(msg.get("sens", 1.0))
                self.kbm_mouse_sens = round(clamp(val, 0.1, 8.0), 2)
                if DEBUG_KEYS:
                    log(f"KBM mouse_sens={self.kbm_mouse_sens:.2f}")
            except (TypeError, ValueError):
                pass
        elif mtype == "reset":
            await self.reset_all()
        else:
            return False
        return True

    async def _tick_loop(self) -> None:
        anchor_x = float(self.cam_cfg["anchor_x"])
        anchor_y = float(self.cam_cfg["anchor_y"])
        min_x = float(self.cam_cfg["min_x"])
        max_x = float(self.cam_cfg["max_x"])
        min_y = float(self.cam_cfg["min_y"])
        max_y = float(self.cam_cfg["max_y"])
        margin_x = 20.0 * self.scale_x
        margin_y = 20.0 * self.scale_y
        interval = 1.0 / TICK_HZ

        while not self.stopping:
            # 0) Virtual Mouse Mode: either stick moves cursor, hover-move at 60Hz
            if self.mouse_mode:
                lmag = math.hypot(self.lx, self.ly)
                rmag = math.hypot(self.rx, self.ry)
                if lmag >= rmag and lmag > 0.0:
                    dx, dy = self.lx, self.ly
                elif rmag > 0.0:
                    dx, dy = self.rx, self.ry
                else:
                    dx, dy = 0.0, 0.0

                if dx != 0.0 or dy != 0.0:
                    cdx = apply_curve(dx, min(self.cam_curve, 1.4))
                    cdy = apply_curve(dy, min(self.cam_curve, 1.4))
                    nx = clamp(self.mx + cdx * self.mouse_speed * self.scale_x, 0.0, float(self.res_w))
                    ny = clamp(self.my + cdy * self.mouse_speed * self.scale_y, 0.0, float(self.res_h))
                    if nx != self.mx or ny != self.my:
                        self.mx = nx
                        self.my = ny
                        cmd = f"MH {nx:.1f} {ny:.1f}\n"
                        if self.mouse_left_pid is not None:
                            cmd += f"TM {self.mouse_left_pid} {nx:.1f} {ny:.1f}\n"
                        await self.send_line(cmd)
                        self._emit_mouse_pos()
                await asyncio.sleep(interval)
                continue

            # 0b) Release idle KBM camera drag cleanly after short pause (no stuck touch pointer)
            if self.kbm_cam_active:
                idle_s = max(0.08, float(self.kbm_cam_cfg.get("idle_release_ms", 300)) / 1000.0)
                if time.monotonic() - self.kbm_cam_last_ts >= idle_s:
                    self.kbm_cam_active = False
                    self.kbm_cam_x = float(self.kbm_cam_cfg["anchor_x"])
                    self.kbm_cam_y = float(self.kbm_cam_cfg["anchor_y"])
                    await self.send_line(f"TU {CAM_POINTER_ID}\n")
                await asyncio.sleep(interval)
                continue

            # 1) Hold-to-drag on X (Werewolf Inspect): RIGHT STICK ONLY, smooth incremental velocity
            x_pid = self.btn_pointers.get(self.hold_btn)
            if x_pid is not None:
                if self.cam_active:
                    self.cam_active = False
                    await self.send_line(f"TU {CAM_POINTER_ID}\n")

                rmag = math.hypot(self.rx, self.ry)
                base = self.btn_map.get(self.hold_btn)
                if rmag > self.hold_threshold and base is not None:
                    bx = float(base["x"])
                    by = float(base["y"])

                    nx = self.x_drag_x + self.rx * self.eye_drag_sensitivity * self.scale_x
                    ny = self.x_drag_y + self.ry * self.eye_drag_sensitivity * self.scale_y

                    off_x = nx - bx
                    off_y = ny - by
                    dist = math.hypot(off_x, off_y)
                    if dist > self.hold_radius and dist > 0.0:
                        scale = self.hold_radius / dist
                        nx = bx + off_x * scale
                        ny = by + off_y * scale

                    nx = clamp(nx, margin_x, self.res_w - margin_x)
                    ny = clamp(ny, margin_y, self.res_h - margin_y)
                    self.x_drag_x = nx
                    self.x_drag_y = ny

                    if math.hypot(nx - self.x_hold_last_x, ny - self.x_hold_last_y) >= 0.5:
                        self.x_hold_last_x = nx
                        self.x_hold_last_y = ny
                        await self.send_line(f"TM {x_pid} {nx:.1f} {ny:.1f}\n")

                await asyncio.sleep(interval)
                continue

            # 2) Camera drag (pointerId = 0) with non-linear curve & split X/Y sensitivity
            anchor_x = float(self.cam_cfg["anchor_x"])
            anchor_y = float(self.cam_cfg["anchor_y"])
            min_x = float(self.cam_cfg["min_x"])
            max_x = float(self.cam_cfg["max_x"])
            min_y = float(self.cam_cfg["min_y"])
            max_y = float(self.cam_cfg["max_y"])
            rx = self.rx
            ry = self.ry
            if rx == 0.0 and ry == 0.0:
                if self.cam_active:
                    self.cam_active = False
                    await self.send_line(f"TU {CAM_POINTER_ID}\n")
                await asyncio.sleep(0.016)
                continue

            step_x = apply_curve(rx, self.cam_curve) * self.cam_sens_x * self.scale_x
            step_y = apply_curve(ry, self.cam_curve) * self.cam_sens_y * self.scale_y

            if not self.cam_active:
                self.cam_active = True
                self.cam_x = anchor_x
                self.cam_y = anchor_y
                await self.send_line(f"TD {CAM_POINTER_ID} {self.cam_x:.1f} {self.cam_y:.1f}\n")
                self.cam_x += step_x
                self.cam_y += step_y
                await self.send_line(f"TM {CAM_POINTER_ID} {self.cam_x:.1f} {self.cam_y:.1f}\n")
            else:
                next_x = self.cam_x + step_x
                next_y = self.cam_y + step_y
                if next_x < min_x or next_x > max_x or next_y < min_y or next_y > max_y:
                    self.cam_x = anchor_x
                    self.cam_y = anchor_y
                    await self.send_line(
                        f"TU {CAM_POINTER_ID}\n"
                        f"TD {CAM_POINTER_ID} {self.cam_x:.1f} {self.cam_y:.1f}\n"
                    )
                    self.cam_x += step_x
                    self.cam_y += step_y
                    await self.send_line(f"TM {CAM_POINTER_ID} {self.cam_x:.1f} {self.cam_y:.1f}\n")
                else:
                    self.cam_x = next_x
                    self.cam_y = next_y
                    await self.send_line(f"TM {CAM_POINTER_ID} {self.cam_x:.1f} {self.cam_y:.1f}\n")

            await asyncio.sleep(interval)

    async def _run_werewolf_macro(self, cfg: dict) -> None:
        pid = self._alloc_pointer_id()
        if pid is None:
            log("WARN: pool pointer penuh (macro dibatalkan)")
            return
        fx = float(cfg["from_x"])
        fy = float(cfg["from_y"])
        tx = float(cfg["to_x"])
        ty = float(cfg["to_y"])
        drag_s = float(cfg.get("drag_ms", 250)) / 1000.0
        hold_s = float(cfg.get("hold_ms", 150)) / 1000.0
        steps = max(2, int(round(drag_s * 60.0)))
        step_dt = drag_s / steps

        if DEBUG_KEYS:
            log(f"MACRO {cfg['name']}({cfg['label']}) START p{pid} ({fx:.0f},{fy:.0f})->({tx:.0f},{ty:.0f})")
        try:
            await self.send_line(f"TD {pid} {fx:.1f} {fy:.1f}\n")
            for i in range(1, steps + 1):
                t = i / steps
                cx = fx + (tx - fx) * t
                cy = fy + (ty - fy) * t
                await asyncio.sleep(step_dt)
                await self.send_line(f"TM {pid} {cx:.1f} {cy:.1f}\n")
            if hold_s > 0:
                await asyncio.sleep(hold_s)
        except asyncio.CancelledError:
            raise
        finally:
            await self.send_line(f"TU {pid}\n")
            self._free_pointer_id(pid)
            if DEBUG_KEYS:
                log(f"MACRO {cfg['name']} DONE p{pid}")

    async def _toggle_mouse_pointer(
        self,
        attr: str,
        state: int,
        x: float,
        y: float,
        label: str,
    ) -> None:
        current = getattr(self, attr)
        if state == 1:
            if current is not None:
                return
            pid = self._alloc_pointer_id()
            if pid is None:
                return
            setattr(self, attr, pid)
            if DEBUG_KEYS:
                log(f"MOUSE {label} DOWN p{pid} @ ({x:.0f},{y:.0f})")
            await self.send_line(f"TD {pid} {x:.1f} {y:.1f}\n")
        else:
            if current is None:
                return
            setattr(self, attr, None)
            if DEBUG_KEYS:
                log(f"MOUSE {label} UP p{current}")
            await self.send_line(f"TU {current}\n")
            self._free_pointer_id(current)

    async def _handle_mouse_button(self, btn_idx: int, state: int) -> None:
        if btn_idx == 0:
            await self._toggle_mouse_pointer("mouse_left_pid", state, self.mx, self.my, "CLICK")
        elif btn_idx == 1:
            start_info = self.btn_map.get(9)
            cx = float(start_info["x"]) if start_info else 1190.0 * self.scale_x
            cy = float(start_info["y"]) if start_info else 44.0 * self.scale_y
            await self._toggle_mouse_pointer("mouse_close_pid", state, cx, cy, "CLOSE(X)")

    async def handle_button_touch(self, btn_idx: int, state: int) -> None:
        if btn_idx == self.mod_btn:
            self.l2_btn_down = (state == 1)
            return

        # L2 + R3 toggles Virtual Mouse Mode from either mode
        if state == 1 and btn_idx == MOUSE_TOGGLE_BTN and self.modifier_down:
            if btn_idx not in self.combo_consumed:
                self.combo_consumed.add(btn_idx)
                await self.toggle_mouse_mode()
            return
        if state == 0 and btn_idx in self.combo_consumed and btn_idx == MOUSE_TOGGLE_BTN:
            self.combo_consumed.discard(btn_idx)
            return

        if self.mouse_mode:
            await self._handle_mouse_button(btn_idx, state)
            return

        if state == 1:
            if btn_idx in self.btn_pointers or btn_idx in self.combo_consumed:
                return

            if self.modifier_down:
                if btn_idx in self.combo_macros:
                    self.combo_consumed.add(btn_idx)
                    await self._cancel_macro()
                    self.macro_task = asyncio.create_task(
                        self._run_werewolf_macro(self.combo_macros[btn_idx])
                    )
                    return
                if btn_idx in self.combo_taps:
                    info = self.combo_taps[btn_idx]
                    pid = self._alloc_pointer_id()
                    if pid is None:
                        log(f"WARN: pool pointer penuh (combo {info['name']})")
                        return
                    self.combo_consumed.add(btn_idx)
                    self.combo_pointers[btn_idx] = pid
                    x = float(info["x"])
                    y = float(info["y"])
                    if DEBUG_KEYS:
                        log(f"COMBO {info['name']}({info['label']}) DOWN p{pid} @ ({x:.0f},{y:.0f})")
                    await self.send_line(f"TD {pid} {x:.1f} {y:.1f}\n")
                    return

            info = self.btn_map.get(btn_idx)
            if info is None:
                return
            pid = self._alloc_pointer_id()
            if pid is None:
                log(f"WARN: pool pointer penuh (btn {btn_idx} diabaikan)")
                return
            self.btn_pointers[btn_idx] = pid
            x = float(info["x"])
            y = float(info["y"])
            if btn_idx == self.hold_btn:
                self.x_drag_x = x
                self.x_drag_y = y
                self.x_hold_last_x = x
                self.x_hold_last_y = y
            if DEBUG_KEYS:
                log(f"TOUCH {info['name']}({info['label']}) DOWN p{pid} @ ({x:.0f},{y:.0f})")
            await self.send_line(f"TD {pid} {x:.1f} {y:.1f}\n")
        else:
            if btn_idx in self.combo_consumed:
                self.combo_consumed.discard(btn_idx)
                cpid = self.combo_pointers.pop(btn_idx, None)
                if cpid is not None:
                    info = self.combo_taps.get(btn_idx)
                    if DEBUG_KEYS and info:
                        log(f"COMBO {info['name']}({info['label']}) UP p{cpid}")
                    await self.send_line(f"TU {cpid}\n")
                    self._free_pointer_id(cpid)
                return

            pid = self.btn_pointers.pop(btn_idx, None)
            if pid is None:
                return
            info = self.btn_map.get(btn_idx)
            if DEBUG_KEYS and info:
                log(f"TOUCH {info['name']}({info['label']}) UP p{pid}")
            await self.send_line(f"TU {pid}\n")
            self._free_pointer_id(pid)

    async def handle_command(self, raw: str) -> None:
        parts = raw.strip().split()
        if not parts:
            return
        op = parts[0]
        if op == "A" and len(parts) == 9:
            try:
                vals = [float(x) for x in parts[1:]]
            except ValueError:
                return
            self.lx = clamp(vals[0], -1.0, 1.0)
            self.ly = clamp(vals[1], -1.0, 1.0)
            self.rx = clamp(vals[2], -1.0, 1.0)
            self.ry = clamp(vals[3], -1.0, 1.0)
            self.lt = clamp(vals[4], 0.0, 1.0)
            self.rt = clamp(vals[5], 0.0, 1.0)
            self.l2_axis_down = (self.lt > self.mod_threshold)

            if not self.mouse_mode:
                await self.send_line(
                    f"A {self.lx:.3f} {self.ly:.3f} 0 0 {self.lt:.3f} {self.rt:.3f} 0 0\n"
                )
        elif op == "B" and len(parts) == 3:
            try:
                btn_idx = int(parts[1])
                state = int(parts[2])
            except ValueError:
                return
            if state in (0, 1):
                await self.handle_button_touch(btn_idx, state)
        elif op == "K" and len(parts) == 3:
            try:
                code = int(parts[1])
                state = int(parts[2])
            except ValueError:
                return
            if state in (0, 1) and code in KEYCODE_TO_BTN:
                await self.handle_button_touch(KEYCODE_TO_BTN[code], state)
        elif op in WS_SETTING_OPS and len(parts) == 2:
            try:
                raw_val = float(parts[1])
            except ValueError:
                return
            key = WS_SETTING_OPS[op]
            _, lo, hi, decimals, _ = SETTINGS_SPEC[key]
            val = round(clamp(raw_val, lo, hi), decimals)
            setattr(self, key, val)
            self._schedule_save_settings()
            if DEBUG_KEYS:
                log(f"SETTING {key}={val:.{decimals}f}")
        elif op == "S" and len(parts) == 2:
            # Backward compat alias
            try:
                raw_val = float(parts[1])
            except ValueError:
                return
            self.cam_sens_x = round(clamp(raw_val, 2.0, 60.0), 1)
            self.cam_sens_y = round(clamp(raw_val * 0.6, 2.0, 60.0), 1)
            self._schedule_save_settings()
            if DEBUG_KEYS:
                log(f"CAM sens_x={self.cam_sens_x:.1f} sens_y={self.cam_sens_y:.1f}")
        elif op == "R":
            await self.reset_all()

    async def reset_all(self) -> None:
        await self._cancel_macro()
        await self._cancel_pinch()
        was_mouse = self.mouse_mode
        was_kbm_cursor = (self.kbm_mode != "camera_lock")
        if self.desktop_passthrough:
            self.mouse_mode = True
            self.kbm_mode = "free_cursor"
        else:
            self.mouse_mode = False
            self.kbm_mode = "camera_lock"
        self.kbm_hide_remote_cursor = False
        self.mouse_left_pid = None
        self.mouse_close_pid = None
        self.lx = 0.0
        self.ly = 0.0
        self.rx = 0.0
        self.ry = 0.0
        self.lt = 0.0
        self.rt = 0.0
        self.l2_btn_down = False
        self.l2_axis_down = False
        self.cam_active = False
        self.kbm_cam_active = False
        self.kbm_wasd = {"w": False, "a": False, "s": False, "d": False}
        had = (
            list(self.btn_pointers.keys())
            + list(self.combo_pointers.keys())
            + list(self.kbm_key_pointers.keys())
            + [f"raw:{k}" for k in self.raw_keys_down]
            + [f"mb:{b}" for b in self.desktop_mouse_buttons]
        )
        self.btn_pointers.clear()
        self.combo_pointers.clear()
        self.combo_consumed.clear()
        self.kbm_key_pointers.clear()
        self.raw_keys_down.clear()
        self.desktop_mouse_buttons.clear()
        self.active_pids.clear()
        await self.send_line(ZERO_AXES_CMD + "TR\nR\nMOFF\n")
        if was_mouse and not self.desktop_passthrough:
            self._notify_mode()
        if was_kbm_cursor and not self.desktop_passthrough:
            self._notify_kbm_mode()
        if had or (was_mouse and not self.desktop_passthrough) or (was_kbm_cursor and not self.desktop_passthrough):
            log(f"Reset dikirim (L-stick=0, TR/R lepas={had}, MOFF)")

    async def stop(self) -> None:
        self.stopping = True
        if self._save_task is not None and not self._save_task.done():
            self._save_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._save_task
            self.write_settings_now()
        if self.tick_task is not None:
            self.tick_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.tick_task
        if self.alive:
            try:
                await self.reset_all()
                assert self.proc is not None and self.proc.stdin is not None
                self.proc.stdin.write(b"MOFF\nQ\n")
                await self.proc.stdin.drain()
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except Exception:
                if self.proc is not None and self.proc.returncode is None:
                    self.proc.terminate()
                    try:
                        await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                    except Exception:
                        self.proc.kill()
        for task in self.reader_tasks:
            task.cancel()


def ensure_scrcpy_server(serial: str) -> bool:
    try:
        chk = subprocess.run(
            ["adb", "-s", serial, "shell", "test", "-f", SCRCPY_REMOTE],
            capture_output=True,
            timeout=5,
        )
        if chk.returncode == 0:
            return True
    except Exception:
        pass
    if not SCRCPY_LOCAL.is_file():
        log(f"WARN: scrcpy-server lokal tidak ditemukan di {SCRCPY_LOCAL}")
        return False
    try:
        res = subprocess.run(
            ["adb", "-s", serial, "push", str(SCRCPY_LOCAL), SCRCPY_REMOTE],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        log(f"scrcpy-server pushed ke {serial}:{SCRCPY_REMOTE} ({res.stdout.strip()})")
        return True
    except Exception as exc:
        log(f"WARN: gagal push scrcpy-server ({exc})")
        return False


async def _read_exact(reader: asyncio.StreamReader, n: int) -> bytes:
    """Read exactly n bytes from an asyncio StreamReader."""
    return await reader.readexactly(n)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ScrcpyVideoStreamer:
    """On-demand framed scrcpy-server H.264 (HW) + Opus audio streamer over WebSocket.

    Wire format (server -> browser binary messages):
      0x00 + payload : H.264 delta frame (P-frame, Annex-B)
      0x01 + payload : H.264 keyframe (SPS+PPS+[SEI]+IDR, Annex-B)
      0x02 + payload : Opus audio packet (48kHz stereo, 20ms)
      0x03 + payload : OpusHead configuration header (19 bytes)
    """

    PKT_VIDEO_DELTA = 0
    PKT_VIDEO_KEY = 1
    PKT_AUDIO_DATA = 2
    PKT_AUDIO_CONFIG = 3

    FLAG_CONFIG = 1 << 62
    FLAG_KEY_FRAME = 1 << 61

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.active = False

    async def _stop_remote_scrcpy(self, proc: asyncio.subprocess.Process | None, port: int | None) -> None:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
        # Ensure remote app_process exits cleanly immediately
        with contextlib.suppress(Exception):
            kill_p = await asyncio.create_subprocess_exec(
                "adb", "-s", self.serial, "shell", "pkill -f '[c]om.genymobile.scrcpy.Server'",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(kill_p.wait(), timeout=2.0)
        if port is not None:
            with contextlib.suppress(Exception):
                fwd_rm = await asyncio.create_subprocess_exec(
                    "adb", "-s", self.serial, "forward", "--remove", f"tcp:{port}",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(fwd_rm.wait(), timeout=2.0)

    async def stream_to_ws(
        self,
        ws: web.WebSocketResponse,
        max_size: int = 1280,
        fps: int = 30,
        bitrate: int = 4_500_000,
        enable_audio: bool = True,
    ) -> None:
        if not await asyncio.to_thread(ensure_scrcpy_server, self.serial):
            await ws.close(code=1011, message=b"scrcpy-server unavailable")
            return

        self.active = True
        video_queue: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=18)
        audio_queue: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=30)
        data_ready = asyncio.Event()
        stop_evt = asyncio.Event()
        awaiting_keyframe = True
        audio_enabled = enable_audio
        use_high_profile = True
        drop_count = 0
        last_drop_log = 0.0

        def _record_gop_drop(reason: str) -> None:
            nonlocal awaiting_keyframe, drop_count, last_drop_log
            dropped = 0
            while not video_queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    video_queue.get_nowait()
                    dropped += 1
            awaiting_keyframe = True
            drop_count += 1
            now = time.monotonic()
            if now - last_drop_log >= 1.5:
                last_drop_log = now
                log(
                    f"VIDEO DROP ({reason}): buang {dropped} frame backlog, "
                    f"tunggu IDR berikutnya (total drop={drop_count})"
                )

        def enqueue_video(is_key: int, payload: bytes) -> None:
            nonlocal awaiting_keyframe
            if not payload:
                return
            if is_key:
                # Drain stale queued frames so decoder snaps straight to fresh IDR
                while not video_queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        video_queue.get_nowait()
                awaiting_keyframe = False
                with contextlib.suppress(asyncio.QueueFull):
                    video_queue.put_nowait((self.PKT_VIDEO_KEY, payload))
                data_ready.set()
                return
            if awaiting_keyframe:
                return
            if video_queue.full():
                # Strict GOP integrity: drop backlog and skip ALL deltas until next IDR
                _record_gop_drop("queue_full")
                return
            try:
                video_queue.put_nowait((self.PKT_VIDEO_DELTA, payload))
                data_ready.set()
            except asyncio.QueueFull:
                _record_gop_drop("queue_full")

        def enqueue_audio(pkt_type: int, payload: bytes) -> None:
            if not payload:
                return
            if pkt_type == self.PKT_AUDIO_CONFIG:
                while not audio_queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        audio_queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    audio_queue.put_nowait((pkt_type, payload))
                data_ready.set()
                return
            if audio_queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    audio_queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                audio_queue.put_nowait((pkt_type, payload))
            data_ready.set()

        async def sender_loop() -> None:
            nonlocal awaiting_keyframe
            while not stop_evt.is_set() and not ws.closed:
                if audio_queue.empty() and video_queue.empty():
                    data_ready.clear()
                    if audio_queue.empty() and video_queue.empty():
                        try:
                            await asyncio.wait_for(data_ready.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue

                # Prioritize tiny 20ms audio packets so audio never stalls behind keyframes
                sent_any = False
                while not audio_queue.empty() and not stop_evt.is_set() and not ws.closed:
                    try:
                        pkt_type, payload = audio_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    sent_any = True
                    packet = bytes((pkt_type,)) + payload
                    try:
                        await asyncio.wait_for(ws.send_bytes(packet), timeout=1.5)
                    except Exception:
                        stop_evt.set()
                        return

                if not video_queue.empty() and not stop_evt.is_set() and not ws.closed:
                    try:
                        pkt_type, payload = video_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        continue
                    sent_any = True
                    packet = bytes((pkt_type,)) + payload
                    try:
                        await asyncio.wait_for(ws.send_bytes(packet), timeout=1.5)
                    except Exception:
                        awaiting_keyframe = True
                        stop_evt.set()
                        return

                if not sent_any:
                    await asyncio.sleep(0)

        async def _close_writer(w: asyncio.StreamWriter | None) -> None:
            if w is not None:
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()

        async def read_video_stream(reader: asyncio.StreamReader) -> None:
            nonlocal awaiting_keyframe
            meta_head = await asyncio.wait_for(_read_exact(reader, 12), timeout=4.0)
            codec_id, word1, word2 = struct.unpack(">4sII", meta_head)
            if codec_id != b"h264":
                raise RuntimeError(f"Unexpected video codec header: {codec_id!r}")
            # scrcpy-server 5.2 (Redfinger) inserts a 4-byte flags word (0x80000000) before WxH
            if word1 & 0x80000000:
                extra = await asyncio.wait_for(_read_exact(reader, 4), timeout=2.0)
                vw = word2
                vh = struct.unpack(">I", extra)[0]
            else:
                vw, vh = word1, word2
            log(f"VIDEO stream ready: h264 {vw}x{vh}")

            cached_config: bytes | None = None
            awaiting_keyframe = True
            while not stop_evt.is_set() and not ws.closed:
                hdr = await asyncio.wait_for(_read_exact(reader, 12), timeout=6.0)
                pts_flags, size = struct.unpack(">QI", hdr)
                if size == 0:
                    continue
                if size > 8 * 1024 * 1024:
                    raise RuntimeError(f"Invalid video packet size: {size}")
                payload = await asyncio.wait_for(_read_exact(reader, size), timeout=5.0)
                if pts_flags & self.FLAG_CONFIG:
                    cached_config = payload
                    continue
                is_key = bool(pts_flags & self.FLAG_KEY_FRAME)
                if not is_key and len(payload) >= 5:
                    # Fallback check for Annex-B IDR/SPS start NAL if flag differs
                    nt = payload[4] & 0x1F if payload[:4] == b"\x00\x00\x00\x01" else -1
                    if nt in (5, 7):
                        is_key = True
                if is_key:
                    has_sps = payload.startswith(b"\x00\x00\x00\x01\x67") or payload.startswith(b"\x00\x00\x01\x67")
                    if cached_config and not has_sps:
                        enqueue_video(1, cached_config + payload)
                    else:
                        enqueue_video(1, payload)
                else:
                    enqueue_video(0, payload)

        async def read_audio_stream(reader: asyncio.StreamReader) -> None:
            codec_id = await asyncio.wait_for(_read_exact(reader, 4), timeout=4.0)
            if codec_id != b"opus":
                raise RuntimeError(f"Unexpected audio codec header: {codec_id!r}")
            log("AUDIO stream ready: opus 48kHz stereo")
            while not stop_evt.is_set() and not ws.closed:
                hdr = await asyncio.wait_for(_read_exact(reader, 12), timeout=5.0)
                pts_flags, size = struct.unpack(">QI", hdr)
                if size == 0:
                    continue
                if size > 65536:
                    raise RuntimeError(f"Invalid audio packet size: {size}")
                payload = await asyncio.wait_for(_read_exact(reader, size), timeout=4.0)
                if (pts_flags & self.FLAG_CONFIG) or payload.startswith(b"OpusHead"):
                    enqueue_audio(self.PKT_AUDIO_CONFIG, payload)
                else:
                    enqueue_audio(self.PKT_AUDIO_DATA, payload)

        async def producer_loop() -> None:
            nonlocal awaiting_keyframe, audio_enabled, use_high_profile
            while not stop_evt.is_set() and not ws.closed:
                scid = f"{secrets.randbelow(0x7fffffff):08x}"
                port = _pick_free_port()
                proc: asyncio.subprocess.Process | None = None
                v_writer: asyncio.StreamWriter | None = None
                a_writer: asyncio.StreamWriter | None = None
                stderr_task: asyncio.Task | None = None
                stdout_task: asyncio.Task | None = None
                audio_task: asyncio.Task | None = None
                awaiting_keyframe = True

                try:
                    fwd = await asyncio.create_subprocess_exec(
                        "adb", "-s", self.serial, "forward",
                        f"tcp:{port}", f"localabstract:scrcpy_{scid}",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(fwd.wait(), timeout=3.0)

                    # Use default HW encoder (c2.rk.avc.encoder on Redfinger); High Profile (8)
                    # delivers sharper motion compression with automatic safe fallback if rejected.
                    codec_opts = (
                        "i-frame-interval=2,profile=8,repeat-previous-frame-after=100000"
                        if use_high_profile
                        else "i-frame-interval=2,repeat-previous-frame-after=100000"
                    )
                    scrcpy_cmd = (
                        f"CLASSPATH={SCRCPY_REMOTE} app_process / com.genymobile.scrcpy.Server {SCRCPY_VERSION} "
                        f"scid={scid} tunnel_forward=true cleanup=false "
                        f"video=true video_codec=h264 control=false raw_stream=false "
                        f"send_device_meta=false send_frame_meta=true send_dummy_byte=true "
                        f"audio={'true' if audio_enabled else 'false'} "
                        f"{'audio_source=output audio_codec=opus ' if audio_enabled else ''}"
                        f"max_size={max_size} max_fps={fps} video_bit_rate={bitrate} "
                        f"video_codec_options={codec_opts} log_level=debug"
                    )
                    proc = await asyncio.create_subprocess_exec(
                        "adb", "-s", self.serial, "shell", scrcpy_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                    async def drain_log(stream: asyncio.StreamReader | None, tag: str) -> None:
                        if stream is None:
                            return
                        while True:
                            line = await stream.readline()
                            if not line:
                                break
                            txt = line.decode("utf-8", errors="replace").rstrip()
                            if txt and (
                                "ERROR" in txt
                                or "Device:" in txt
                                or "encoder" in txt.lower()
                                or "codec option" in txt.lower()
                                or "i-frame-interval" in txt
                                or "profile" in txt.lower()
                                or "audio" in txt.lower()
                            ):
                                log(f"{tag}: {txt}")

                    stdout_task = asyncio.create_task(drain_log(proc.stdout, "scrcpy:out"))
                    stderr_task = asyncio.create_task(drain_log(proc.stderr, "scrcpy:err"))
                    log(
                        f"VIDEO start: {max_size}px {fps}fps {bitrate//1000}kbps "
                        f"opts={codec_opts} audio={'opus' if audio_enabled else 'off'} (scid={scid})"
                    )

                    # Connect video socket and wait for dummy byte (0x00)
                    deadline = time.monotonic() + 5.0
                    v_reader: asyncio.StreamReader | None = None
                    while time.monotonic() < deadline and not stop_evt.is_set() and not ws.closed:
                        if proc.returncode is not None:
                            break
                        try:
                            r, w = await asyncio.wait_for(
                                asyncio.open_connection("127.0.0.1", port),
                                timeout=0.6,
                            )
                            dummy = await asyncio.wait_for(_read_exact(r, 1), timeout=1.5)
                            if dummy == b"\x00":
                                v_reader, v_writer = r, w
                                break
                            await _close_writer(w)
                        except Exception:
                            pass
                        await asyncio.sleep(0.12)

                    if v_reader is None:
                        if use_high_profile:
                            use_high_profile = False
                            log("VIDEO WARN: gagal terima stream dengan High Profile (profile=8), fallback default...")
                        else:
                            log("VIDEO WARN: gagal terima stream dari scrcpy-server, retry...")
                        await asyncio.sleep(0.6)
                        continue

                    # Connect optional audio socket immediately after video socket
                    a_reader: asyncio.StreamReader | None = None
                    if audio_enabled:
                        try:
                            ar, aw = await asyncio.wait_for(
                                asyncio.open_connection("127.0.0.1", port),
                                timeout=2.0,
                            )
                            a_reader, a_writer = ar, aw
                        except Exception as exc:
                            log(f"AUDIO WARN: gagal konek socket audio ({exc}), fallback video-only")
                            audio_enabled = False

                    async def audio_runner() -> None:
                        nonlocal audio_enabled
                        if a_reader is None:
                            return
                        try:
                            await read_audio_stream(a_reader)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            if not stop_evt.is_set():
                                log(f"AUDIO WARN: stream audio berhenti ({exc})")

                    if a_reader is not None:
                        audio_task = asyncio.create_task(audio_runner())

                    await read_video_stream(v_reader)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not stop_evt.is_set():
                        log(f"VIDEO stream reset ({exc})")
                finally:
                    if audio_task is not None:
                        audio_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await audio_task
                    await _close_writer(a_writer)
                    await _close_writer(v_writer)
                    for t in (stdout_task, stderr_task):
                        if t is not None:
                            t.cancel()
                    await self._stop_remote_scrcpy(proc, port)

                if not stop_evt.is_set() and not ws.closed:
                    await asyncio.sleep(0.4)

        sender_task = asyncio.create_task(sender_loop())
        producer_task = asyncio.create_task(producer_loop())
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            stop_evt.set()
            data_ready.set()
            producer_task.cancel()
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await producer_task
            with contextlib.suppress(asyncio.CancelledError):
                await sender_task
            self.active = False
            log("VIDEO stopped (client disconnected)")


class BridgeState:
    def __init__(self, daemon: DaemonManager, video: ScrcpyVideoStreamer | None = None) -> None:
        self.daemon = daemon
        self.video = video
        self.active_ws: web.WebSocketResponse | None = None
        self.active_video_ws: web.WebSocketResponse | None = None


async def handle_index(_request: web.Request) -> web.Response:
    html = INDEX_HTML.read_text(encoding="utf-8")
    return web.Response(
        text=html,
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def handle_mapping(request: web.Request) -> web.Response:
    state: BridgeState = request.app["state"]
    payload = dict(state.daemon.mapping)
    payload["profile"] = state.daemon.profile_name
    payload["mode"] = state.daemon.profile_mode
    payload["settings"] = state.daemon.current_settings()
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def handle_kbm_mapping(request: web.Request) -> web.Response:
    state: BridgeState = request.app["state"]
    payload = dict(state.daemon.kbm)
    payload["profile"] = state.daemon.profile_name
    payload["mode"] = state.daemon.profile_mode
    payload["resolution"] = state.daemon.mapping.get("resolution", [1280, 720])
    payload["kbm_mode"] = state.daemon.kbm_mode
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def _safe_ws_send(ws: web.WebSocketResponse, text: str) -> None:
    if ws.closed:
        return
    with contextlib.suppress(ConnectionResetError, RuntimeError):
        await ws.send_str(text)


async def handle_healthz(request: web.Request) -> web.Response:
    state: BridgeState = request.app["state"]
    numeric_settings = {
        k: v for k, v in state.daemon.current_settings().items() if k != "stream_id"
    }
    return web.json_response({
        "ok": True,
        "mode": APP_VERSION,
        "profile": state.daemon.profile_name,
        "profile_mode": state.daemon.profile_mode,
        "mouse_mode": state.daemon.mouse_mode,
        "daemon": state.daemon.alive,
        "video_streaming": bool(state.video and state.video.active),
        "ws_connected": state.active_ws is not None and not state.active_ws.closed,
        "resolution": state.daemon.mapping.get("resolution", [1280, 720]),
        **numeric_settings,
    })


def is_authorized(request: web.Request) -> bool:
    provided = request.query.get("token", "")
    return bool(provided) and hmac.compare_digest(provided, TOKEN)


def list_profiles_metadata(active_name: str) -> list[dict]:
    items = []
    for name in list_available_profiles():
        path = PROFILES_DIR / name / "mapping.json"
        game = name
        genre = ""
        mode = "game"
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                game = str(meta.get("game") or name)
                genre = str(meta.get("genre") or "")
                mode = "desktop_passthrough" if str(meta.get("mode", "")).strip().lower() == "desktop_passthrough" else "game"
        except Exception:
            continue
        items.append({
            "name": name,
            "game": game,
            "genre": genre,
            "mode": mode,
            "active": name == active_name,
        })
    return items


async def handle_profiles(request: web.Request) -> web.Response:
    if not is_authorized(request):
        return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
    state: BridgeState = request.app["state"]
    return web.json_response({
        "ok": True,
        "active": state.daemon.profile_name,
        "profiles": list_profiles_metadata(state.daemon.profile_name),
    }, headers={"Cache-Control": "no-store"})


async def handle_switch_profile(request: web.Request) -> web.Response:
    if not is_authorized(request):
        return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Body JSON tidak valid"}, status=400)
    target = body.get("profile", "") if isinstance(body, dict) else ""
    if not isinstance(target, str) or not target.strip():
        return web.json_response({"ok": False, "error": "Field 'profile' wajib diisi"}, status=400)

    try:
        prof_name, mapping_path, raw_mapping = load_mapping_raw(profile=target.strip(), mapping_override="")
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except FileNotFoundError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=404)

    state: BridgeState = request.app["state"]
    try:
        scaled, sx, sy = scale_mapping(raw_mapping, state.daemon.target_size)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    raw_kbm = load_kbm_raw(prof_name, mapping_path)
    scaled_kbm = scale_kbm(raw_kbm, scaled, state.daemon.target_size)
    await state.daemon.apply_profile(prof_name, scaled, sx, sy, kbm=scaled_kbm)
    return web.json_response({
        "ok": True,
        "profile": prof_name,
        "mode": state.daemon.profile_mode,
        "kbm_mode": state.daemon.kbm_mode,
        "game": scaled.get("game", prof_name),
        "resolution": scaled.get("resolution", [1280, 720]),
    }, headers={"Cache-Control": "no-store"})


async def handle_save_stream(request: web.Request) -> web.Response:
    if not is_authorized(request):
        return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Body JSON tidak valid"}, status=400)
    if not isinstance(body, dict) or "stream_id" not in body:
        return web.json_response({"ok": False, "error": "Field 'stream_id' wajib diisi"}, status=400)
    try:
        clean = sanitize_stream_id(body["stream_id"])
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    state: BridgeState = request.app["state"]
    state.daemon.stream_id = clean
    state.daemon._schedule_save_settings()
    if DEBUG_KEYS:
        log(f"SETTING stream_id={'(set)' if clean else '(empty)'}")
    return web.json_response({"ok": True, "stream_id": clean}, headers={"Cache-Control": "no-store"})


async def handle_ws(request: web.Request) -> web.StreamResponse:
    if not is_authorized(request):
        log(f"WebSocket ditolak (token invalid) dari {request.remote}")
        return web.Response(status=403, text="Forbidden: token salah atau tidak ada")

    state: BridgeState = request.app["state"]
    if state.active_ws is not None and not state.active_ws.closed:
        log("Koneksi WebSocket lama digantikan oleh koneksi baru")
        await state.active_ws.close(code=4000, message=b"Replaced by new client")

    ws = web.WebSocketResponse(heartbeat=WS_HEARTBEAT_S, max_msg_size=4096)
    await ws.prepare(request)
    state.active_ws = ws

    def send_mode(mode_name: str) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, f"MODE {mode_name}"))

    def send_kbm_mode(kbm_mode: str) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, f"KBM_MODE {kbm_mode}"))

    def send_daemon(ok: bool) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, "DAEMON ok" if ok else "DAEMON dead"))

    def send_profile(prof_name: str) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, f"PROFILE {prof_name}"))

    def send_profile_mode(prof_mode: str) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, f"PROFILE_MODE {prof_mode}"))

    def send_mouse_pos(sx: int, sy: int, bx: int, by: int) -> None:
        if state.active_ws is ws and not ws.closed:
            asyncio.create_task(_safe_ws_send(ws, f"POS {sx} {sy} {bx} {by}"))

    state.daemon.on_mode_change = send_mode
    state.daemon.on_kbm_mode_change = send_kbm_mode
    state.daemon.on_daemon_status = send_daemon
    state.daemon.on_profile_change = send_profile
    state.daemon.on_profile_mode_change = send_profile_mode
    state.daemon.on_mouse_pos = send_mouse_pos
    await _safe_ws_send(ws, "MODE mouse" if state.daemon.mouse_mode else "MODE game")
    await _safe_ws_send(ws, f"KBM_MODE {state.daemon.kbm_mode}")
    await _safe_ws_send(ws, "DAEMON ok" if state.daemon.alive else "DAEMON dead")
    await _safe_ws_send(ws, f"PROFILE {state.daemon.profile_name}")
    await _safe_ws_send(ws, f"PROFILE_MODE {state.daemon.profile_mode}")
    log(f"WebSocket terhubung dari {request.remote}")

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                for line in msg.data.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    if stripped.startswith("{"):
                        await state.daemon.handle_json_message(stripped)
                    elif stripped.startswith("PING"):
                        await _safe_ws_send(ws, "PONG" + stripped[4:])
                    else:
                        await state.daemon.handle_command(stripped)
            elif msg.type == WSMsgType.ERROR:
                log(f"WebSocket error: {ws.exception()}")
    finally:
        if state.active_ws is ws:
            state.active_ws = None
            state.daemon.on_mode_change = None
            state.daemon.on_kbm_mode_change = None
            state.daemon.on_daemon_status = None
            state.daemon.on_profile_change = None
            state.daemon.on_profile_mode_change = None
            state.daemon.on_mouse_pos = None
            await state.daemon.reset_all()
            log("WebSocket terputus -> L-stick=0 & semua sentuhan dilepas (TR)")
    return ws


async def handle_video_ws(request: web.Request) -> web.StreamResponse:
    if not is_authorized(request):
        log(f"VIDEO WebSocket ditolak (token invalid) dari {request.remote}")
        return web.Response(status=403, text="Forbidden: token salah atau tidak ada")

    state: BridgeState = request.app["state"]
    if state.video is None:
        return web.Response(status=503, text="Video streamer unavailable")

    def q_int(name: str, default: int, lo: int, hi: int) -> int:
        raw = request.query.get(name, "")
        try:
            val = int(raw) if raw else default
        except ValueError:
            val = default
        return max(lo, min(hi, val))

    max_size = q_int("max_size", 1280, 640, 1920)
    fps = q_int("fps", 30, 15, 60)
    bitrate = q_int("bitrate", 4_500_000, 500_000, 12_000_000)
    enable_audio = request.query.get("audio", "1") not in ("0", "false", "no")

    if state.active_video_ws is not None and not state.active_video_ws.closed:
        log("VIDEO WebSocket lama digantikan oleh koneksi baru")
        await state.active_video_ws.close(code=4000, message=b"Replaced by new video client")

    ws = web.WebSocketResponse(heartbeat=8.0, max_msg_size=65536)
    await ws.prepare(request)
    state.active_video_ws = ws
    log(
        f"VIDEO WebSocket terhubung ({max_size}px {fps}fps {bitrate//1000}kbps "
        f"audio={'on' if enable_audio else 'off'})"
    )
    try:
        await state.video.stream_to_ws(
            ws,
            max_size=max_size,
            fps=fps,
            bitrate=bitrate,
            enable_audio=enable_audio,
        )
    finally:
        if state.active_video_ws is ws:
            state.active_video_ws = None
    return ws


async def on_startup(app: web.Application) -> None:
    state: BridgeState = app["state"]
    await state.daemon.start()


async def on_cleanup(app: web.Application) -> None:
    state: BridgeState = app["state"]
    if state.active_video_ws is not None and not state.active_video_ws.closed:
        await state.active_video_ws.close()
    if state.active_ws is not None and not state.active_ws.closed:
        await state.active_ws.close()
    await state.daemon.stop()


def main() -> int:
    profile_name, mapping_path, raw_mapping = load_mapping_raw()
    serial = detect_adb_serial()
    target_size = detect_landscape_size(serial)
    mapping, sx, sy = scale_mapping(raw_mapping, target_size)
    raw_kbm = load_kbm_raw(profile_name, mapping_path)
    kbm = scale_kbm(raw_kbm, mapping, target_size)
    settings = load_settings(mapping)
    push_dex(serial)
    ensure_cursor_service(serial)

    daemon = DaemonManager(
        serial,
        mapping,
        profile_name=profile_name,
        scale_x=sx,
        scale_y=sy,
        settings=settings,
        kbm=kbm,
    )
    daemon.target_size = target_size
    video_streamer = ScrcpyVideoStreamer(serial)
    state = BridgeState(daemon, video=video_streamer)

    app = web.Application()
    app["state"] = state
    app.router.add_get("/", handle_index)
    app.router.add_get("/mapping.json", handle_mapping)
    app.router.add_get("/kbm.json", handle_kbm_mapping)
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/profiles", handle_profiles)
    app.router.add_post("/switch-profile", handle_switch_profile)
    app.router.add_post("/settings/stream", handle_save_stream)
    app.router.add_get("/video", handle_video_ws)
    app.router.add_get("/ws", handle_ws)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    res = mapping.get("resolution", [1280, 720])
    log("Mode       : Hybrid v5 (Console-Grade: Mouse Mode, X/Y Curve, Haptics)")
    log(f"Profil     : {profile_name} ({mapping_path})")
    log(f"Resolusi   : {res[0]}x{res[1]} (scale x={sx:.3f}, y={sy:.3f})")
    log(
        f"Mapping    : {len(daemon.btn_map)} tombol gamepad + "
        f"{len(daemon.combo_taps)} tap combo + {len(daemon.combo_macros)} macro + "
        f"{len(daemon.kbm_bindings)} KBM"
    )
    log(
        f"Settings   : dz={daemon.deadzone:.2f} camX={daemon.cam_sens_x:.1f} "
        f"camY={daemon.cam_sens_y:.1f} curve={daemon.cam_curve:.2f} "
        f"eye={daemon.eye_drag_sensitivity:.1f} mouse={daemon.mouse_speed:.1f}"
    )
    log(f"Camera Box : anchor=({daemon.cam_cfg['anchor_x']},{daemon.cam_cfg['anchor_y']}) x=[{daemon.cam_cfg['min_x']},{daemon.cam_cfg['max_x']}] y=[{daemon.cam_cfg['min_y']},{daemon.cam_cfg['max_y']}]")
    log(f"PIN        : {TOKEN}")
    log(f"Local URL  : http://{HOST}:{PORT}/?token={TOKEN}")

    web.run_app(app, host=HOST, port=PORT, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
