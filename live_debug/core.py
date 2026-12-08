"""Core non-GUI domain logic: config, themes, DWARF expansion, history, and 3D math."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .backend import _SIZES, Var, pack_value, var_display_scale

PALETTE = [
    "#A8C7FA", "#FFB787", "#81C995", "#D0BCFF", "#7BDFF2",
    "#FDD663", "#F2B8B5", "#80CBC4", "#C5E1A5", "#F48FB1",
]

MODE_Q1 = "四元数 (wxyz)"
MODE_Q4 = "四元数 (W·X·Y·Z)"
MODE_E1 = "欧拉角 (RYP)"
MODE_E3 = "欧拉角 (R·Y·P)"
MODE_R9 = "旋转矩阵 (3×3)"
MODE_M4 = "齐次矩阵 (4×4)"

_MODE_ALIASES = {
    "四元数 (单变量 wxyz)": MODE_Q1,
    "四元数 (WXYZ 分量)": MODE_Q4,
    "欧拉角 (单变量 RYP)": MODE_E1,
    "欧拉角 (ROLL·YAW·PITCH)": MODE_E3,
    "旋转矩阵 (9 个 f32)": MODE_R9,
    "4×4 齐次矩阵 HTM (16 个 f32)": MODE_M4,
}

# Material Design 3 (M3) Tonal Color System — Rich Slate-Indigo & Soft Eye-Care Light
LIGHT_THEME = {
    "theme": "light",
    "theme_id": "light",
    "win_bg": "#BAC2D0",          # Dimmed soft M3 slate-ash surface (easy on eyes)
    "fg": "#181D27",              # M3 onSurface
    "entry_bg": "#B0B9C9",        # M3 surfaceContainerHigh
    "plot_bg": "#C5CCD9",         # Low-glare soft canvas background
    "plot_fg": "#181D27",
    "grid": "#B1BACB",
    "btn_bg": "#A6B1C4",          # M3 surfaceContainerHighest
    "btn_active": "#98A4BA",
    "accent": "#2855AC",          # M3 primary
    "primary": "#2855AC",         # M3 primary (filled button bg)
    "primary_active": "#1E448F",
    "on_primary": "#FFFFFF",      # M3 onPrimary
    "primary_container": "#A2B7E4",
    "on_primary_container": "#082254",
    "head_bg": "#B4BDCD",         # M3 surfaceContainer
    "side_bg": "#B4BDCD",
    "tab_bg": "#AAB4C6",
    "sel_bg": "#A2B7E4",
    "status_bg": "#ADB7C8",
    "hover": "#9EAAC0",
    "muted": "#3F485A",
    "border": "#8894AA",
    "ok": "#136D32",
    "warn": "#8A5000",
    "danger": "#AE231B",
    "axis": "#535C6E",
    "trail_color": "#b6bcc5",
}

DARK_THEME = {
    "theme": "dark",
    "theme_id": "dark",
    "win_bg": "#10131A",          # Rich M3 deep space blue-slate
    "fg": "#E6EAF4",              # M3 onSurface
    "entry_bg": "#23293A",        # M3 surfaceContainerHigh
    "plot_bg": "#131722",         # M3 surfaceContainerLow
    "plot_fg": "#E6EAF4",
    "grid": "#212737",
    "btn_bg": "#2B3348",          # M3 surfaceContainerHighest
    "btn_active": "#36405A",
    "accent": "#8AB4F8",          # M3 primary (tone 80)
    "primary": "#8AB4F8",         # M3 primary
    "primary_active": "#A6C6FA",
    "on_primary": "#062B66",      # M3 onPrimary
    "primary_container": "#264170",
    "on_primary_container": "#DCE8FF",
    "head_bg": "#191E2B",         # M3 surfaceContainer
    "side_bg": "#191E2B",
    "tab_bg": "#23293A",
    "sel_bg": "#264170",
    "status_bg": "#161B26",
    "hover": "#2E364B",
    "muted": "#A4AEC4",
    "border": "#3E4761",
    "ok": "#7AD49B",
    "warn": "#FAD46B",
    "danger": "#F29D9A",
    "axis": "#8792AA",
    "trail_color": "#b6bcc5",
}


def _mix_hex(a: str, b: str, t: float) -> str:
    ha, hb = a.lstrip("#"), b.lstrip("#")
    ra, ga, ba = int(ha[0:2], 16), int(ha[2:4], 16), int(ha[4:6], 16)
    rb, gb, bb = int(hb[0:2], 16), int(hb[2:4], 16), int(hb[4:6], 16)
    r = int(round(ra * (1.0 - t) + rb * t))
    g = int(round(ga * (1.0 - t) + gb * t))
    bl = int(round(ba * (1.0 - t) + bb * t))
    return f"#{r:02X}{g:02X}{bl:02X}"


def _build_ui_theme(
    theme_id: str,
    polarity: str,
    win_bg: str,
    plot_bg: str,
    surface: str,
    fg: str,
    primary: str,
    container: str,
) -> dict:
    """Construct complete M3-compatible theme dictionary from a ysdaima.com/palettes/ui/ palette."""
    is_dark = polarity == "dark"
    return {
        "theme": polarity,
        "theme_id": theme_id,
        "win_bg": win_bg,
        "fg": fg,
        "entry_bg": _mix_hex(surface, fg if is_dark else win_bg, 0.08 if is_dark else 0.18),
        "plot_bg": plot_bg,
        "plot_fg": fg,
        "grid": _mix_hex(plot_bg, fg, 0.11 if is_dark else 0.13),
        "btn_bg": _mix_hex(surface, fg if is_dark else "#8E9AAF", 0.13 if is_dark else 0.18),
        "btn_active": _mix_hex(surface, primary, 0.28),
        "accent": primary,
        "primary": primary,
        "primary_active": _mix_hex(primary, "#FFFFFF" if is_dark else "#000000", 0.18),
        "on_primary": "#0A101C" if is_dark else "#FFFFFF",
        "primary_container": container,
        "on_primary_container": _mix_hex(fg, "#FFFFFF", 0.35) if is_dark else _mix_hex(fg, "#000000", 0.25),
        "head_bg": surface,
        "side_bg": surface,
        "tab_bg": _mix_hex(surface, win_bg, 0.25),
        "sel_bg": container,
        "status_bg": _mix_hex(win_bg, surface, 0.65),
        "hover": _mix_hex(surface, primary, 0.18),
        "muted": _mix_hex(fg, plot_bg, 0.35 if is_dark else 0.32),
        "border": _mix_hex(surface, fg, 0.24 if is_dark else 0.22),
        "ok": "#4ADE80" if is_dark else "#15803D",
        "warn": "#FBBF24" if is_dark else "#B45309",
        "danger": "#F87171" if is_dark else "#DC2626",
        "axis": _mix_hex(fg, plot_bg, 0.42),
        "trail_color": "#b6bcc5",
    }


# Curated themes (defaults + palettes sourced from https://www.ysdaima.com/palettes/ui/)
THEME_PRESETS: dict[str, tuple[str, dict]] = {
    "dark": ("深邃暮蓝 · Dark", DARK_THEME),
    "neon": (
        "赛博霓虹 · Neon",
        _build_ui_theme("neon", "dark", "#0F172A", "#131C31", "#1E293B", "#E2E8F0", "#38BDF8", "#1E4268"),
    ),
    "cyber": (
        "深灰青脉 · Cyber",
        _build_ui_theme("cyber", "dark", "#0B0C10", "#10161E", "#1F2833", "#E8F0F2", "#66FCF1", "#1F4F52"),
    ),
    "ide": (
        "代码极客 · VS Dark",
        _build_ui_theme("ide", "dark", "#18191B", "#1E1E1E", "#252526", "#E2E4E9", "#3794FF", "#1E466E"),
    ),
    "crypto": (
        "电光暗紫 · Violet",
        _build_ui_theme("crypto", "dark", "#09090B", "#111116", "#18181B", "#F4F4F5", "#A78BFA", "#4C1D95"),
    ),
    "forest": (
        "暗林护眼 · Forest",
        _build_ui_theme("forest", "dark", "#062013", "#0A2B1B", "#123D26", "#DCFCE7", "#4ADE80", "#166534"),
    ),
    "light": ("柔雾晴空 · Light", LIGHT_THEME),
    "indigo": (
        "靛蓝仪表 · Indigo",
        _build_ui_theme("indigo", "light", "#B6BECE", "#C2C9D8", "#AEBACF", "#1A2334", "#4338CA", "#A3B0DE"),
    ),
    "teal": (
        "水鸭青润 · Teal",
        _build_ui_theme("teal", "light", "#B0C7C4", "#BCD0CD", "#A6C0BD", "#112C29", "#0F766E", "#96C7BF"),
    ),
    "ocean": (
        "海空澄蓝 · Ocean",
        _build_ui_theme("ocean", "light", "#B1C4D3", "#BCCEDB", "#A7BCCC", "#0C3F5E", "#0284C7", "#9CC2DE"),
    ),
    "paper": (
        "暖纸阅读 · Paper",
        _build_ui_theme("paper", "light", "#C3B9A5", "#CCC3AF", "#B8AE9A", "#38302C", "#7C6A58", "#B2A087"),
    ),
    "lavender": (
        "薰衣淡紫 · Lavender",
        _build_ui_theme("lavender", "light", "#BEB7CF", "#C7C0D8", "#B4ACCB", "#26163B", "#6D28D9", "#B2A4D8"),
    ),
}

_CFG_KEYS = (
    "theme", "theme_id", "font_family", "font_size", "log_size",
    "cfg_version", "hist_seconds", "archive", "last_dir",
    "last_dir_elf", "last_dir_model", "last_dir_csv", "last_dir_svd", "last_dir_project",
    "recent_svds", "recent_projects", "auto_reload_elf",
    "win_bg", "fg", "entry_bg", "plot_bg", "plot_fg", "grid",
    "btn_bg", "btn_active", "accent", "primary", "primary_active",
    "on_primary", "primary_container", "on_primary_container",
    "head_bg", "side_bg", "tab_bg", "sel_bg", "status_bg", "hover",
    "muted", "border", "ok", "warn", "danger",
    "axis", "trail_color", "trail_seconds", "pose_objects", "pose_follow_idx", "pose_follow_rot",
    "hud_x", "hud_y",
    "animations", "wave_line_width", "wave_style", "wave_subplots", "wave_normalize",
    "workspace_windows", "presets", "active_preset",
    "default_poll_ms", "default_speed_khz", "default_wave_hz", "csv_precision",
    "csv_mode", "jlink_hss", "adaptive_poll_pace", "auto_check_update", "skipped_update_version",
)

HIST_LIMIT = 20000
HIST_LIMIT_MIN = 2000
HIST_LIMIT_MAX = 2000000
ARCH_BUCKET = 4
ARCH_MAX = 16000
_MIP_BLOCK = 64

_VAL_NP_DTYPE = {
    "u8": np.uint8,
    "i8": np.int8,
    "u16": np.uint16,
    "i16": np.int16,
    "u32": np.uint32,
    "i32": np.int32,
    "u64": np.uint64,
    "i64": np.int64,
    "f32": np.float32,
    "f64": np.float64,
}


def default_ui_font_family(available_families: set[str] | None = None,
                           os_name: str | None = None) -> str:
    """Return the preferred UI font family for the host platform."""
    cur_os = os.name if os_name is None else os_name
    if cur_os == "nt":
        candidates = (
            "Microsoft YaHei UI",
            "Microsoft YaHei",
            "Segoe UI",
            "Noto Sans CJK SC",
            "SimHei",
            "Arial",
        )
    else:
        candidates = (
            "Noto Sans CJK SC",
            "PingFang SC",
            "WenQuanYi Micro Hei",
            "Inter",
            "Ubuntu",
            "DejaVu Sans",
        )
    if available_families:
        for cand in candidates:
            if cand in available_families:
                return cand
    return candidates[0]


def _config_path(platform_nt: bool | None = None) -> Path:
    is_nt = (os.name == "nt") if platform_nt is None else platform_nt
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "live_debug" / "config.json"
    legacy = Path.home() / ".config" / "live_debug" / "config.json"
    if is_nt and not legacy.is_file():
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "live_debug" / "config.json"
    return legacy


def load_config() -> dict:
    """Load persisted user configuration; return {} when missing or invalid."""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for k in _CFG_KEYS:
        if k in data and (isinstance(data[k], (str, int, float, bool))
                          or (k in ("pose_objects", "workspace_windows", "recent_svds", "recent_projects")
                              and isinstance(data[k], list))
                          or (k == "presets" and isinstance(data[k], dict))):
            out[k] = data[k]
    return out


def save_config(cfg: dict) -> None:
    """Persist user configuration to ~/.config/live_debug/config.json."""
    try:
        p = _config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({k: cfg.get(k) for k in _CFG_KEYS}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


def build_initial_config(available_families: set[str] | None = None,
                         default_family: str = "") -> dict:
    """Build merged runtime configuration with cfg_version migration."""
    if not default_family:
        default_family = default_ui_font_family(available_families)
    elif available_families and default_family not in available_families:
        default_family = default_ui_font_family(available_families)
    cfg = dict(DARK_THEME)
    cfg.update({
        "font_family": default_family,
        "font_size": 10,
        "log_size": 9,
        "cfg_version": 7,
        "hist_seconds": 80.0,
        "archive": False,
        "animations": True,
        "wave_line_width": 1.8,
        "wave_style": "阶跃",
        "wave_subplots": 1,
        "wave_normalize": False,
        "workspace_windows": [],
        "presets": {},
        "active_preset": "",
        "default_poll_ms": 4.0,
        "default_speed_khz": 4000,
        "default_probe": "jlink",
        "default_probe_target": "",
        "default_wave_hz": 200,
        "csv_precision": 9,
        "csv_mode": "raw",
        "jlink_hss": True,
        "adaptive_poll_pace": False,
        "auto_check_update": True,
        "skipped_update_version": "",
        "pose_follow_idx": -1,
        "pose_follow_rot": False,
        "hud_x": -1,
        "hud_y": -1,
        "bg_image_path": "",
        "bg_fit": "cover",
        "bg_blur": 0,
        "bg_opacity": 85,
        "bg_dim": 25,
        "bg_win_opacity": 100,
        "recent_svds": [],
        "recent_projects": [],
        "auto_reload_elf": True,
    })
    saved = load_config()
    if int(saved.get("cfg_version", 1)) < 7:
        keep = ("theme", "theme_id", "font_family", "font_size", "log_size", "hist_seconds",
                "archive", "last_dir", "last_dir_elf", "last_dir_model",
                "last_dir_csv", "last_dir_bg", "last_dir_svd", "last_dir_project",
                "recent_svds", "recent_projects", "auto_reload_elf",
                "pose_objects", "workspace_windows", "presets", "active_preset",
                "trail_seconds",
                "animations", "wave_line_width", "wave_style",
                "default_poll_ms", "default_speed_khz", "default_probe", "default_probe_target",
                "default_wave_hz", "csv_precision",
                "csv_mode", "jlink_hss", "adaptive_poll_pace", "auto_check_update", "skipped_update_version",
                "bg_image_path", "bg_fit", "bg_blur", "bg_opacity",
                "bg_dim", "bg_win_opacity")
        for k in list(saved):
            if k not in keep:
                del saved[k]
        if saved.get("theme") not in ("dark", "light"):
            saved["theme"] = "dark"
        saved["cfg_version"] = 7
    tid = saved.get("theme_id")
    if tid in THEME_PRESETS:
        cfg.update(THEME_PRESETS[tid][1])
    elif saved.get("theme") == "light":
        cfg.update(LIGHT_THEME)
    fams = available_families or set()
    for k, v in saved.items():
        if k == "font_family" and fams and v not in fams:
            continue
        if k == "font_size":
            v = max(8, min(24, int(v)))
        elif k == "log_size":
            v = max(8, min(20, int(v)))
        elif k == "hist_seconds":
            try:
                v = max(10.0, min(600.0, float(v)))
            except (TypeError, ValueError):
                continue
        elif k in ("archive", "animations", "pose_follow_rot", "jlink_hss",
                   "adaptive_poll_pace", "wave_normalize", "auto_check_update"):
            v = bool(v)
        elif k == "skipped_update_version":
            v = str(v or "")
        elif k == "wave_subplots":
            try:
                v = max(1, min(4, int(v)))
            except (TypeError, ValueError):
                continue
        elif k == "csv_mode":
            v = str(v) if v in ("raw", "resample") else "raw"
        elif k == "default_poll_ms":
            try:
                v = max(0.1, min(5000.0, float(v)))
            except (TypeError, ValueError):
                continue
        elif k == "wave_line_width":
            try:
                v = max(1.0, min(4.0, float(v)))
            except (TypeError, ValueError):
                continue
        elif k in ("default_speed_khz", "default_wave_hz",
                   "csv_precision", "pose_follow_idx", "hud_x", "hud_y"):
            try:
                v = int(v)
                if k == "csv_precision":
                    v = max(1, min(15, v))
            except (TypeError, ValueError):
                continue
        cfg[k] = v
    return cfg


class PollPacer:
    """Closed-loop SWD polling pacer with separate skip-telemetry & learned sleep-bias compensation.

    Keeping ``_pace_dl`` decoupled from telemetry skip resets lets a probe that hits transient
    GUI/GIL stalls or USB 1 ms SOF waits catch right back up to target Hz instead of discarding
    credit and permanently dropping e.g. 2000 -> 1000 Hz or 1000 -> 600 Hz.
    """

    def __init__(self) -> None:
        self.ready = False
        self._pace_dl = 0.0
        self._stat_dl = 0.0
        self.sleep_bias = 0.0

    def reset(self) -> None:
        self.ready = False
        self._pace_dl = 0.0
        self._stat_dl = 0.0
        self.sleep_bias = 0.0

    def step(
        self,
        t_before: float,
        t_after: float,
        period: float,
        *,
        is_mock: bool = False,
        adaptive: bool = False,
    ) -> tuple[int, float]:
        p = max(1e-4, float(period))
        if not self.ready:
            self.ready = True
            next_start = t_before + p
            dl = max(t_after, next_start) + p
            self._pace_dl = dl
            self._stat_dl = dl
            return (0, next_start)

        tol = max(0.0005, min(0.0015, p * 0.20))
        over_stat = t_after - self._stat_dl
        skip_inc = 0
        s_step = 1
        if not adaptive and not is_mock and over_stat > (p + tol):
            skip_inc = max(1, int((over_stat - tol) // p))
            s_step = 1 + skip_inc
        self._stat_dl += s_step * p
        if is_mock and (t_after - self._stat_dl) > p:
            self._stat_dl = t_after + p

        over_pace = t_after - self._pace_dl
        max_debt = max(0.015, min(0.050, 40.0 * p))
        if over_pace > max_debt:
            self._pace_dl = t_after
            return (skip_inc, t_after)
        sleep_until = self._pace_dl
        self._pace_dl += p
        return (skip_inc, sleep_until)

    def compute_sleep_s(self, sleep_until: float, now: float, period: float) -> float:
        raw_delay = sleep_until - now
        adj_delay = raw_delay - self.sleep_bias
        # Avoid < 0.85 ms kernel sleeps so desktop OS slack & 1 ms USB SOF frames do not stall fast polls
        return adj_delay if adj_delay >= 0.00085 else 0.0

    def record_sleep(self, requested_s: float, actual_s: float, period: float) -> None:
        p = max(1e-4, float(period))
        overshoot = max(0.0, float(actual_s) - float(requested_s))
        capped = min(overshoot, min(0.0020, p * 0.80))
        self.sleep_bias = 0.8 * self.sleep_bias + 0.2 * capped


def advance_poll_pacing(
    t_before: float,
    t_after: float,
    period: float,
    next_deadline: float,
    pacing_ready: bool,
    *,
    is_mock: bool = False,
    adaptive: bool = False,
) -> tuple[int, float, float, bool]:
    """Compute skip-beat increment and next loop deadline without runaway double-counting."""
    p = max(1e-4, float(period))
    if not pacing_ready:
        next_start = t_before + p
        new_deadline = max(t_after, next_start) + p
        return (0, next_start, new_deadline, True)

    over = t_after - next_deadline
    if adaptive:
        if over > p:
            return (0, t_after, t_after, True)
        return (0, next_deadline, next_deadline + p, True)

    tol = max(0.0005, min(0.0015, p * 0.20))
    skip_inc = 0
    step = 1
    if not is_mock and over > (p + tol):
        skip_inc = max(1, int((over - tol) // p))
        step = 1 + skip_inc
    new_deadline = next_deadline + step * p
    sleep_until = next_deadline if step == 1 else (new_deadline - p)
    if (t_after - new_deadline) > p:
        # Guard against OS suspend / GUI freeze causing stale negative deadlines later
        new_deadline = t_after + p
        sleep_until = t_after
    return (skip_inc, sleep_until, new_deadline, True)


def _parse_range(s: str, default: float = 1.4) -> tuple[float, float]:
    """Parse axis range text like '-2 2' or '3' into (lo, hi)."""
    try:
        parts = [float(x) for x in s.replace(",", " ").split()]
    except ValueError:
        return (-default, default)
    if len(parts) == 1:
        a = abs(parts[0])
        return (-a, a)
    if len(parts) >= 2:
        lo, hi = parts[0], parts[1]
        if hi <= lo:
            return (-default, default)
        return (lo, hi)
    return (-default, default)


def _fnum(s: str, default: float) -> float:
    """Parse a float string safely with fallback."""
    try:
        return float(str(s).strip())
    except (TypeError, ValueError):
        return default


def quat_to_matrix(q) -> np.ndarray:
    """Convert wxyz quaternion (scalar-first) into a 3x3 rotation matrix."""
    w, x, y, z = (float(v) for v in q[:4])
    n = math.sqrt(w * w + x * x + y * y + z * z)
    if n < 1e-12:
        return np.eye(3)
    w, x, y, z = w / n, x / n, y / n, z / n
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def euler_ryp_to_matrix(roll_yaw_pitch) -> np.ndarray:
    """Convert [roll, yaw, pitch] (deg) to R = Rz(yaw) * Ry(pitch) * Rx(roll)."""
    roll, yaw, pitch = (float(v) for v in roll_yaw_pitch[:3])
    cr, sr = math.cos(math.radians(roll)), math.sin(math.radians(roll))
    cp, sp = math.cos(math.radians(pitch)), math.sin(math.radians(pitch))
    cy, sy = math.cos(math.radians(yaw)), math.sin(math.radians(yaw))
    rx = np.array([[1, 0, 0], [0, cr, -sr], [0, sr, cr]])
    ry = np.array([[cp, 0, sp], [0, 1, 0], [-sp, 0, cp]])
    rz = np.array([[cy, -sy, 0], [sy, cy, 0], [0, 0, 1]])
    return rz @ ry @ rx


def _node_type_label(node, depth: int = 0) -> str:
    if node is None:
        return "void"
    kind = getattr(node, "kind", "")
    if kind == "ptr":
        if depth >= 4:
            return "ptr"
        elem = getattr(node, "elem", None)
        return (_node_type_label(elem, depth + 1) + "*") if elem is not None else "void*"
    if kind == "enum":
        bs = int(getattr(node, "bit_size", 0) or 0)
        return f"enum:{bs}" if bs > 0 else "enum"
    if kind in ("struct", "union"):
        return getattr(node, "name", "") or kind
    if kind == "array":
        es = _node_type_label(getattr(node, "elem", None), depth + 1)
        return f"{es}[{getattr(node, 'count', 1)}]"
    bs = int(getattr(node, "bit_size", 0) or 0)
    dt = getattr(node, "dtype", "") or "u8"
    if bs > 0:
        return f"{dt}:{bs}"
    cnt = int(getattr(node, "count", 1) or 1)
    return f"{dt}[{cnt}]" if cnt > 1 else dt


def type_label(var: Var) -> str:
    """Short human-readable type string for a Var."""
    if var.is_ptr:
        return _node_type_label(var.layout) if var.layout is not None else "ptr"
    if var.bit_size > 0:
        return f"enum:{var.bit_size}" if var.enum_map else f"{var.dtype}:{var.bit_size}"
    if var.enum_map:
        return "enum"
    if var.is_struct:
        node = var.layout
        kind = node.kind if node is not None else "struct"
        return "union" if kind == "union" else "struct"
    if var.count > 1:
        return f"{var.dtype}[{var.count}]"
    return var.dtype


def expandable(var: Var) -> bool:
    """Return True if var has struct/union members, array elements, or a typed pointer target."""
    node = var.layout
    if node is not None:
        if node.kind in ("struct", "union"):
            return bool(node.members)
        if node.kind == "array":
            return node.count > 0 and node.elem is not None
        if node.kind == "ptr":
            elem = node.elem
            if elem is None:
                return False
            if elem.kind in ("struct", "union"):
                return bool(elem.members)
            if elem.kind == "array":
                return elem.count > 0 and elem.elem is not None
            return elem.kind in ("base", "enum", "ptr")
    return (not var.is_struct) and var.count > 1 and var.dtype in _SIZES


def _arrow_prefix(name: str) -> str:
    return f"({name})" if name.startswith("*") else name


def _child_loc(parent: Var, delta_off: int) -> tuple[int, int, tuple[int, ...]]:
    """Compute ``(addr, ptr_root, deref_offsets)`` for a child offset from ``parent``."""
    off = int(delta_off)
    if parent.is_ptr:
        root = parent.ptr_root if parent.is_dynamic_ptr else parent.addr
        return 0, root, parent.deref_offsets + (off,)
    if parent.is_dynamic_ptr:
        return 0, parent.ptr_root, parent.deref_offsets[:-1] + (parent.deref_offsets[-1] + off,)
    return parent.addr + off, 0, ()


def _make_child_var(name: str, parent: Var, delta_off: int, mt) -> Var:
    """Construct a child Var carrying pointer-chase, enum, and bitfield metadata."""
    addr, ptr_root, deref_offsets = _child_loc(parent, delta_off)
    kind = getattr(mt, "kind", "")
    is_s = kind in ("struct", "union")
    is_p = kind == "ptr"
    enum_map = dict(mt.enum_map) if getattr(mt, "enum_map", None) else None
    bit_offset = getattr(mt, "bit_offset", None)
    bit_size = int(getattr(mt, "bit_size", 0) or 0)
    if kind in ("base", "enum", "ptr"):
        dtype = getattr(mt, "dtype", "") or ("u32" if is_p else "i32")
        count = max(1, int(getattr(mt, "count", 1) or 1))
    elif kind == "array":
        elem = getattr(mt, "elem", None)
        if elem is not None and getattr(elem, "kind", "") in ("base", "enum", "ptr"):
            dtype = getattr(elem, "dtype", "") or "u32"
        else:
            dtype = "u8"
        count = max(1, int(getattr(mt, "count", 1) or 1))
    else:
        dtype = "u8"
        count = max(1, int(getattr(mt, "size", 1) or 1))

    layout = mt if kind in ("array", "struct", "union", "ptr") else None
    return Var(
        name=name,
        addr=addr,
        size=int(getattr(mt, "size", 0) or 0),
        dtype=dtype,
        count=count,
        is_struct=is_s,
        layout=layout,
        is_ptr=is_p,
        ptr_root=ptr_root,
        deref_offsets=deref_offsets,
        bit_offset=bit_offset,
        bit_size=bit_size,
        enum_map=enum_map,
    )


def children_of(var: Var, limit: int = 512) -> list[Var]:
    """Expand a Var into child Vars (struct members / array elements / pointer targets)."""
    node = var.layout
    if node is not None:
        if node.kind in ("struct", "union") and node.members:
            return [_make_child_var(f"{var.name}.{mname}", var, off, mt)
                    for mname, off, mt in node.members[:limit]]
        if node.kind == "array" and node.elem is not None:
            e = node.elem
            es = e.size or 4
            return [_make_child_var(f"{var.name}[{i}]", var, i * es, e)
                    for i in range(min(node.count, limit))]
        if node.kind == "ptr" and node.elem is not None:
            e = node.elem
            if e.kind in ("struct", "union"):
                base = _arrow_prefix(var.name)
                return [_make_child_var(f"{base}->{mname}", var, off, mt)
                        for mname, off, mt in e.members[:limit]]
            if e.kind == "ptr":
                return [_make_child_var(f"*{var.name}", var, 0, e)]
            if e.kind == "array" and e.elem is not None:
                ae = e.elem
                es = ae.size or 4
                base = f"(*{var.name})"
                return [_make_child_var(f"{base}[{i}]", var, i * es, ae)
                        for i in range(min(e.count, limit))]
            if e.kind in ("base", "enum"):
                out = [_make_child_var(f"*{var.name}", var, 0, e)]
                es = e.size or _SIZES.get(e.dtype, 4) or 4
                base = _arrow_prefix(var.name)
                preview_n = min(8, max(0, limit - 1))
                out.extend(_make_child_var(f"{base}[{i}]", var, i * es, e) for i in range(preview_n))
                return out
        return []
    if not var.is_struct and var.count > 1 and var.dtype in _SIZES:
        es = _SIZES[var.dtype]
        out: list[Var] = []
        for i in range(min(var.count, limit)):
            addr, ptr_root, deref_offsets = _child_loc(var, i * es)
            out.append(Var(
                f"{var.name}[{i}]", addr, es, var.dtype, 1,
                ptr_root=ptr_root, deref_offsets=deref_offsets,
                bit_offset=var.bit_offset, bit_size=var.bit_size,
                enum_map=dict(var.enum_map) if var.enum_map else None,
            ))
        return out
    return []


def _step_child_var(cur: Var, op: str, arg: str) -> Var | None:
    """Advance one member/index/deref step from ``cur`` without pre-expanding siblings."""
    node = cur.layout
    if op == "->":
        if not cur.is_ptr or node is None:
            return None
        elem = getattr(node, "elem", None)
        if elem is None or getattr(elem, "kind", "") not in ("struct", "union"):
            return None
        for mname, off, mt in elem.members:
            if mname == arg:
                return _make_child_var(f"{_arrow_prefix(cur.name)}->{mname}", cur, off, mt)
        return None
    if op == ".":
        if node is None or node.kind not in ("struct", "union"):
            return None
        for mname, off, mt in node.members:
            if mname == arg:
                return _make_child_var(f"{cur.name}.{mname}", cur, off, mt)
        return None
    if op == "[]":
        idx = int(arg)
        if idx < 0:
            return None
        if node is not None:
            if node.kind == "ptr" and node.elem is not None:
                e = node.elem
                es = e.size or _SIZES.get(e.dtype, 4) or 4
                return _make_child_var(f"{_arrow_prefix(cur.name)}[{idx}]", cur, idx * es, e)
            if node.kind == "array" and node.elem is not None:
                if idx >= node.count:
                    return None
                e = node.elem
                es = e.size or 4
                return _make_child_var(f"{cur.name}[{idx}]", cur, idx * es, e)
        if not cur.is_struct and cur.count > 1 and cur.dtype in _SIZES and idx < cur.count:
            es = _SIZES[cur.dtype]
            addr, ptr_root, deref_offsets = _child_loc(cur, idx * es)
            return Var(
                f"{cur.name}[{idx}]", addr, es, cur.dtype, 1,
                ptr_root=ptr_root, deref_offsets=deref_offsets,
                bit_offset=cur.bit_offset, bit_size=cur.bit_size,
                enum_map=dict(cur.enum_map) if cur.enum_map else None,
            )
    return None


def resolve_var(name: str, symbols: list[Var], *node_maps: dict[str, Var]) -> Var | None:
    """Resolve C paths including ``a.b[0]``, ``p->field``, ``*p``, ``**pp``, ``(*pp)->f``."""
    name = (name or "").strip()
    if not name:
        return None
    for mapping in node_maps:
        for v in mapping.values():
            if v.name == name:
                return v
    for v in symbols:
        if v.name == name:
            return v

    # Parenthesized deref base like "(*pp)->speed" or "(*pArr)[0]"
    if name.startswith("("):
        depth = 0
        close_idx = -1
        for i, ch in enumerate(name):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = i
                    break
        if close_idx <= 1:
            return None
        cur = resolve_var(name[1:close_idx], symbols, *node_maps)
        rest = name[close_idx + 1 :]
    else:
        stars = 0
        while stars < len(name) and name[stars] == "*":
            stars += 1
        inner = name[stars:].strip()
        m = re.match(r"([^.\[\->\s]+)", inner)
        if not m:
            return None
        root_name = m.group(1)
        cur = next((v for v in symbols if v.name == root_name), None)
        if cur is None:
            for mapping in node_maps:
                cur = next((v for v in mapping.values() if v.name == root_name), None)
                if cur is not None:
                    break
        if cur is None:
            return None
        rest = inner[m.end():]
        if rest:
            pos = 0
            for tok in re.finditer(r"->([^.\[\->]+)|\.([^.\[\->]+)|\[(\d+)\]", rest):
                if tok.start() != pos:
                    return None
                pos = tok.end()
                if tok.group(1):
                    cur = _step_child_var(cur, "->", tok.group(1))
                elif tok.group(2):
                    cur = _step_child_var(cur, ".", tok.group(2))
                else:
                    cur = _step_child_var(cur, "[]", tok.group(3))
                if cur is None:
                    return None
            if pos != len(rest):
                return None
        for _ in range(stars):
            if cur is None or not cur.is_ptr or cur.layout is None or cur.layout.elem is None:
                return None
            cur = _make_child_var(f"*{cur.name}", cur, 0, cur.layout.elem)
        return cur

    if cur is None:
        return None
    if rest:
        pos = 0
        for tok in re.finditer(r"->([^.\[\->]+)|\.([^.\[\->]+)|\[(\d+)\]", rest):
            if tok.start() != pos:
                return None
            pos = tok.end()
            if tok.group(1):
                cur = _step_child_var(cur, "->", tok.group(1))
            elif tok.group(2):
                cur = _step_child_var(cur, ".", tok.group(2))
            else:
                cur = _step_child_var(cur, "[]", tok.group(3))
            if cur is None:
                return None
        if pos != len(rest):
            return None
    return cur


def _display_y(vals, count: int) -> float:
    if not vals:
        return 0.0
    if count == 1:
        return float(vals[0])
    s = 0.0
    for v in vals:
        f = float(v)
        s += f * f
    return math.sqrt(s)


def _fmt_y(v: float, span: float) -> str:
    """Format Y-axis tick label keeping enough decimals for small spans over large offsets."""
    if abs(v) < 1e-12:
        return "0"
    sp = abs(float(span))
    if abs(v) >= 1e7:
        return f"{v:.6g}"
    if sp >= 100.0:
        return f"{v:.0f}"
    if sp >= 10.0:
        return f"{v:.1f}"
    if sp >= 1.0:
        return f"{v:.2f}"
    if sp >= 0.1:
        return f"{v:.3f}"
    if sp >= 0.01:
        return f"{v:.4f}"
    dec = min(9, max(4, int(math.ceil(-math.log10(max(sp, 1e-12)))) + 1))
    if dec >= 9 and abs(v) < 1e-4:
        return f"{v:.6g}"
    s = f"{v:.{dec}f}"
    return s


def _fmt_probe_val(v: float, span: float) -> str:
    """Format crosshair / pinned marker value preserving fine changes on large offsets."""
    if not math.isfinite(v):
        return str(v)
    if abs(v) < 1e-15:
        return "0"
    sp = abs(float(span))
    if sp > 0.0 and abs(v) < 1e9 and sp < abs(v) * 1e-3:
        dec = min(9, max(4, int(math.ceil(-math.log10(max(sp, 1e-12)))) + 2))
        s = f"{v:.{dec}f}".rstrip("0").rstrip(".")
        return "0" if s in ("", "-", "-0") else s
    return f"{v:.8g}"


def _csv_num(v, precision: int = 9) -> str:
    """Format scalar for CSV without precision loss on 64-bit ints or small floats."""
    if isinstance(v, (int, np.integer)) and not isinstance(v, bool):
        return str(int(v))
    fv = float(v)
    if not math.isfinite(fv):
        return str(fv)
    p = max(1, min(15, int(precision)))
    if fv != 0.0 and abs(fv) < 10.0 ** (-min(p, 9)):
        return f"{fv:.{p}g}"
    s = f"{fv:.{p}f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-", "-0") else s


def _csv_columns(item) -> list[str]:
    """CSV column names for a scalar or vector/array WatchItem."""
    if item.var.count > 1:
        return [f"{item.var.name}[{j}]" for j in range(item.var.count)]
    return [item.var.name]


def _merge_arch(item) -> None:
    """Merge archive buckets pairwise when exceeding ARCH_MAX."""
    a = item._arch
    n = len(a)
    merged = []
    for i in range(0, n - 1, 2):
        b0, b1 = a[i], a[i + 1]
        merged.append((b1[0], min(b0[1], b1[1]), max(b0[2], b1[2]), b1[3]))
    if n % 2:
        merged.append(a[-1])
    item._arch = merged


class _FloatArrayView(Sequence):
    """Lightweight read-only Sequence view over active float slice in WatchItem."""

    def __init__(self, item: "WatchItem", attr: str) -> None:
        self._item = item
        self._attr = attr

    def __len__(self) -> int:
        return self._item._len

    def __bool__(self) -> bool:
        return self._item._len > 0

    def __getitem__(self, idx):
        it = self._item
        arr = getattr(it, self._attr)
        s = arr[it._start : it._start + it._len]
        if isinstance(idx, slice):
            return [float(x) for x in s[idx]]
        return float(s[idx])


class _HistoryView(Sequence):
    """Lightweight lazy Sequence view yielding (timestamp, values_list) tuples."""

    def __init__(self, item: "WatchItem") -> None:
        self._item = item

    def __len__(self) -> int:
        return self._item._len

    def __bool__(self) -> bool:
        return self._item._len > 0

    def __getitem__(self, idx):
        it = self._item
        n = it._len
        if isinstance(idx, slice):
            return [(float(it._t_buf[it._start + i]), it.row_values(i))
                    for i in range(*idx.indices(n))]
        if idx < 0:
            idx += n
        if idx < 0 or idx >= n:
            raise IndexError("history index out of range")
        return (float(it._t_buf[it._start + idx]), it.row_values(idx))


@dataclass
class WatchItem:
    """Watched variable backed by contiguous NumPy storage + L1 min/max pyramid."""

    var: Var
    maxlen: int | None = None
    last_raw: bytes = b""
    color: str = "#8AB4F8"
    visible: bool = True
    is_sub: bool = False
    subplot_idx: int = 0
    normalized: bool = False
    child_iids: set = field(default_factory=set)
    _pend: list | None = None
    _arch: list = field(default_factory=list)
    _ylo: float = 0.0
    _yhi: float = 0.0
    _yinit: bool = False
    last_vals: list = field(default_factory=list)
    fmt: str = "auto"
    _offline: bool = False
    _missing_sym: bool = False

    def __post_init__(self) -> None:
        cap = max(64, int(self.maxlen) * 2) if self.maxlen is not None else 1024
        self._cap = cap
        self._start = 0
        self._len = 0
        self.fmt = (getattr(self.var, "fmt", "auto") or self.fmt or "auto").strip().lower()
        self.var.fmt = self.fmt
        self._scale: float = var_display_scale(self.var, self.fmt)
        self._t_buf = np.empty(cap, dtype=np.float64)
        self._y_buf = np.empty(cap, dtype=np.float64)
        self._v_buf: np.ndarray | None = None
        self._v_ncols = 0
        self._v_is_int = self.var.dtype in ("u8", "i8", "u16", "i16", "u32", "i32", "u64", "i64")
        self._v_dtype = _VAL_NP_DTYPE.get(self.var.dtype, np.float64)
        # Incremental 64-sample L1 pyramid for fast million-point rendering
        self._mip_cap = 64
        self._mip_n = 0
        self._mip_covered = 0
        self._mip_valid = True
        self._mip_t0 = np.empty(self._mip_cap, dtype=np.float64)
        self._mip_t1 = np.empty(self._mip_cap, dtype=np.float64)
        self._mip_min = np.empty(self._mip_cap, dtype=np.float64)
        self._mip_max = np.empty(self._mip_cap, dtype=np.float64)
        self._mip_last = np.empty(self._mip_cap, dtype=np.float64)
        self._history_proxy = _HistoryView(self)
        self._times_proxy = _FloatArrayView(self, "_t_buf")
        self._disp_proxy = _FloatArrayView(self, "_y_buf")

    @property
    def history(self) -> _HistoryView:
        return self._history_proxy

    @property
    def _times(self) -> _FloatArrayView:
        return self._times_proxy

    @property
    def _disp(self) -> _FloatArrayView:
        return self._disp_proxy

    @property
    def sample_count(self) -> int:
        return self._len

    def times_view(self) -> np.ndarray:
        return self._t_buf[self._start : self._start + self._len]

    def disp_view(self) -> np.ndarray:
        return self._y_buf[self._start : self._start + self._len]

    def values_view(self) -> np.ndarray | None:
        if self._v_buf is None:
            return None
        return self._v_buf[self._start : self._start + self._len]

    def row_values(self, idx: int) -> list:
        if idx < 0:
            idx += self._len
        if idx < 0 or idx >= self._len:
            raise IndexError("sample index out of range")
        if self._v_buf is None:
            return [float(self._y_buf[self._start + idx])] if self.var.count == 1 else []
        row = self._v_buf[self._start + idx]
        if self._v_is_int:
            return [int(x) for x in row]
        return [float(x) for x in row]

    def _ensure_val_buf(self, ncols: int, first_vals: list) -> None:
        if ncols <= 0:
            return
        if self._v_buf is None:
            # Fallback to float64 if incoming mock/test values are floats for an int Var
            if self._v_is_int and any(isinstance(v, float) for v in first_vals):
                self._v_is_int = False
                self._v_dtype = np.float64
            self._v_ncols = ncols
            self._v_buf = np.empty((self._cap, ncols), dtype=self._v_dtype)
        elif ncols != self._v_ncols:
            # Dimension changed dynamically; upgrade to wider float64 buffer
            new_c = max(self._v_ncols, ncols)
            nb = np.zeros((self._cap, new_c), dtype=np.float64)
            nb[: self._start + self._len, : self._v_ncols] = self._v_buf[: self._start + self._len]
            self._v_buf = nb
            self._v_ncols = new_c
            self._v_is_int = False
            self._v_dtype = np.float64

    def _grow(self) -> None:
        new_cap = self._cap * 2
        nt = np.empty(new_cap, dtype=np.float64)
        ny = np.empty(new_cap, dtype=np.float64)
        nt[: self._len] = self._t_buf[self._start : self._start + self._len]
        ny[: self._len] = self._y_buf[self._start : self._start + self._len]
        if self._v_buf is not None:
            nv = np.empty((new_cap, self._v_ncols), dtype=self._v_dtype)
            nv[: self._len] = self._v_buf[self._start : self._start + self._len]
            self._v_buf = nv
        self._t_buf = nt
        self._y_buf = ny
        self._start = 0
        self._cap = new_cap

    def _compact_front(self) -> None:
        if self._start == 0:
            self._grow()
            return
        n = self._len
        s = self._start
        self._t_buf[:n] = self._t_buf[s : s + n]
        self._y_buf[:n] = self._y_buf[s : s + n]
        if self._v_buf is not None:
            self._v_buf[:n] = self._v_buf[s : s + n]
        self._start = 0
        self._mip_valid = False

    def _append_mip_block(self, t0: float, t1: float, ymn: float, ymx: float, yl: float) -> None:
        if self._mip_n >= self._mip_cap:
            nc = self._mip_cap * 2
            for attr in ("_mip_t0", "_mip_t1", "_mip_min", "_mip_max", "_mip_last"):
                old = getattr(self, attr)
                arr = np.empty(nc, dtype=np.float64)
                arr[: self._mip_n] = old[: self._mip_n]
                setattr(self, attr, arr)
            self._mip_cap = nc
        idx = self._mip_n
        self._mip_t0[idx] = t0
        self._mip_t1[idx] = t1
        self._mip_min[idx] = ymn
        self._mip_max[idx] = ymx
        self._mip_last[idx] = yl
        self._mip_n = idx + 1

    def ensure_mipmap(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
        """Return (t0, t1, min, max, last, block_count) for 64-sample L1 pyramid."""
        n_full = self._len // _MIP_BLOCK
        if not self._mip_valid or self._mip_n > n_full:
            self._mip_n = 0
            self._mip_covered = 0
            self._mip_valid = True
        if n_full > self._mip_n:
            need = n_full
            if need > self._mip_cap:
                nc = max(64, 1 << (need - 1).bit_length())
                for attr in ("_mip_t0", "_mip_t1", "_mip_min", "_mip_max", "_mip_last"):
                    old = getattr(self, attr)
                    arr = np.empty(nc, dtype=np.float64)
                    if self._mip_n > 0:
                        arr[: self._mip_n] = old[: self._mip_n]
                    setattr(self, attr, arr)
                self._mip_cap = nc
            k_start = self._mip_n
            k_cnt = n_full - k_start
            s0 = self._start + k_start * _MIP_BLOCK
            s1 = self._start + n_full * _MIP_BLOCK
            tb = self._t_buf[s0:s1].reshape(k_cnt, _MIP_BLOCK)
            yb = self._y_buf[s0:s1].reshape(k_cnt, _MIP_BLOCK)
            self._mip_t0[k_start:n_full] = tb[:, 0]
            self._mip_t1[k_start:n_full] = tb[:, -1]
            self._mip_min[k_start:n_full] = yb.min(axis=1)
            self._mip_max[k_start:n_full] = yb.max(axis=1)
            self._mip_last[k_start:n_full] = yb[:, -1]
            self._mip_n = n_full
            self._mip_covered = n_full * _MIP_BLOCK
        k = self._mip_n
        return (
            self._mip_t0[:k],
            self._mip_t1[:k],
            self._mip_min[:k],
            self._mip_max[:k],
            self._mip_last[:k],
            k,
        )

    def append_sample(self, t: float, vals: list, raw: bytes) -> None:
        """Append one sample and archive overflow buckets if bounded."""
        t = float(t)
        if self._len > 0:
            last_t = float(self._t_buf[self._start + self._len - 1])
            if t < last_t:
                t = last_t
        yv = _display_y(vals, self.var.count) * self._scale
        if self.maxlen is not None and self._len >= self.maxlen:
            old_t = float(self._t_buf[self._start])
            old_y = float(self._y_buf[self._start])
            self._start += 1
            self._len -= 1
            self._mip_valid = False
            p = self._pend
            if p is None:
                self._pend = [old_t, old_y, old_y, old_y, 1]
            else:
                p[0] = old_t
                if old_y < p[1]:
                    p[1] = old_y
                if old_y > p[2]:
                    p[2] = old_y
                p[3] = old_y
                p[4] += 1
                if p[4] >= ARCH_BUCKET:
                    self._arch.append((p[0], p[1], p[2], p[3]))
                    if len(self._arch) > ARCH_MAX:
                        _merge_arch(item=self)
                    self._pend = None

        if self._start + self._len >= self._cap:
            if self.maxlen is None:
                self._grow()
            else:
                self._compact_front()

        w_idx = self._start + self._len
        self._t_buf[w_idx] = t
        self._y_buf[w_idx] = yv
        if vals:
            self._ensure_val_buf(len(vals), vals)
            if self._v_buf is not None:
                try:
                    self._v_buf[w_idx, : len(vals)] = vals
                except (OverflowError, TypeError, ValueError):
                    self._v_is_int = False
                    self._v_dtype = np.float64
                    nb = np.empty((self._cap, self._v_ncols), dtype=np.float64)
                    nb[: w_idx] = self._v_buf[: w_idx]
                    self._v_buf = nb
                    self._v_buf[w_idx, : len(vals)] = vals
            self.last_vals = list(vals)
        elif self._v_buf is not None:
            self._v_buf[w_idx, :] = 0

        self._len += 1
        if self._mip_valid and self._start == 0 and (self._len - self._mip_covered) >= _MIP_BLOCK:
            b0 = self._mip_covered
            b1 = b0 + _MIP_BLOCK
            tb = self._t_buf[b0:b1]
            yb = self._y_buf[b0:b1]
            self._append_mip_block(
                float(tb[0]),
                float(tb[-1]),
                float(yb.min()),
                float(yb.max()),
                float(yb[-1]),
            )
            self._mip_covered = b1

        if math.isfinite(yv):
            if not self._yinit:
                self._ylo = self._yhi = yv
                self._yinit = True
            else:
                if yv < self._ylo:
                    self._ylo = yv
                if yv > self._yhi:
                    self._yhi = yv
        self.last_raw = raw

    def set_display_format(self, fmt: str) -> bool:
        """Update display format ('auto', 'dec', 'hex', 'bin', 'ascii', 'q15'..) and rescale curve."""
        nf = (fmt or "auto").strip().lower()
        old_scale = float(getattr(self, "_scale", 1.0))
        self.fmt = nf
        self.var.fmt = nf
        new_scale = var_display_scale(self.var, nf)
        self._scale = new_scale
        if new_scale == old_scale:
            return False
        ratio = (new_scale / old_scale) if old_scale != 0.0 else new_scale
        if self._len > 0:
            if self._v_buf is not None and self.var.count == 1 and self._v_is_int:
                self._y_buf[self._start : self._start + self._len] = (
                    self._v_buf[self._start : self._start + self._len, 0].astype(np.float64) * new_scale
                )
            else:
                self._y_buf[self._start : self._start + self._len] *= ratio
        if self._arch:
            self._arch = [
                (b[0], float(b[1]) * ratio, float(b[2]) * ratio, float(b[3]) * ratio)
                for b in self._arch
            ]
        if self._pend is not None:
            for idx in (1, 2, 3):
                self._pend[idx] = float(self._pend[idx]) * ratio
        if self._yinit:
            ys = self.disp_view()
            if len(ys) > 0:
                self._ylo = float(np.min(ys))
                self._yhi = float(np.max(ys))
            else:
                self._ylo *= ratio
                self._yhi *= ratio
                if self._ylo > self._yhi:
                    self._ylo, self._yhi = self._yhi, self._ylo
            if self._arch:
                self._ylo = min(self._ylo, *(float(b[1]) for b in self._arch))
                self._yhi = max(self._yhi, *(float(b[2]) for b in self._arch))
        if self._mip_n > 0:
            self._mip_min[: self._mip_n] *= ratio
            self._mip_max[: self._mip_n] *= ratio
            self._mip_last[: self._mip_n] *= ratio
        self._mip_valid = False
        return True

    def clear_samples(self) -> None:
        self._start = 0
        self._len = 0
        self._v_buf = None
        self._v_ncols = 0
        self.last_vals = []
        self._pend = None
        self._arch.clear()
        self._mip_n = 0
        self._mip_covered = 0
        self._mip_valid = True
        self._yinit = False
        self._ylo = self._yhi = 0.0


def decimate_watch_item(
    item: WatchItem,
    lo: float,
    hi: float,
    width_px: int,
    render_style: str = "阶跃",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float, float]:
    """O(log N) binary window slice + vectorized NumPy / L1-pyramid min-max decimation.

    Returns ``(t_pts, ymin_pts, ymax_pts, ylast_pts, win_ylo, win_yhi)``.
    """
    max_buckets = max(200, int(width_px))
    ts = item.times_view()
    ys = item.disp_view()
    n = len(ts)

    # Include archived prefix buckets only when viewport reaches before exact tail
    arch_t = arch_min = arch_max = arch_last = None
    if item._arch and (n == 0 or lo <= float(ts[0])):
        a = np.asarray(item._arch, dtype=np.float64)
        a0 = max(0, int(np.searchsorted(a[:, 0], lo, side="left")) - 1)
        a1 = min(len(a), int(np.searchsorted(a[:, 0], hi, side="right")) + 1)
        if a1 > a0:
            sl = a[a0:a1]
            arch_t = sl[:, 0]
            arch_min = sl[:, 1]
            arch_max = sl[:, 2]
            arch_last = sl[:, 3]

    win_ylo = None
    win_yhi = None

    if n > 0:
        s0 = max(0, int(np.searchsorted(ts, lo, side="left")) - 1)
        s1 = min(n, int(np.searchsorted(ts, hi, side="right")) + 1)
        if s1 <= s0:
            s0 = max(0, min(n - 1, s0))
            s1 = s0 + 1
        m = s1 - s0
        if m > max_buckets * 128 and n >= _MIP_BLOCK * 2:
            # Million-point path: query 64-sample L1 pyramid for middle aligned region
            mt0, mt1, mmin, mmax, mlast, k = item.ensure_mipmap()
            b0 = (s0 + _MIP_BLOCK - 1) // _MIP_BLOCK
            b1 = min(k, s1 // _MIP_BLOCK)
            if b1 > b0 + 4:
                head_end = b0 * _MIP_BLOCK
                tail_start = b1 * _MIP_BLOCK
                t_parts = [ts[s0:head_end], mt1[b0:b1], ts[tail_start:s1]]
                mn_parts = [ys[s0:head_end], mmin[b0:b1], ys[tail_start:s1]]
                mx_parts = [ys[s0:head_end], mmax[b0:b1], ys[tail_start:s1]]
                ls_parts = [ys[s0:head_end], mlast[b0:b1], ys[tail_start:s1]]
                t_sub = np.concatenate(t_parts)
                mn_sub = np.concatenate(mn_parts)
                mx_sub = np.concatenate(mx_parts)
                ls_sub = np.concatenate(ls_parts)
            else:
                t_sub = ts[s0:s1]
                mn_sub = mx_sub = ls_sub = ys[s0:s1]
        else:
            t_sub = ts[s0:s1]
            mn_sub = mx_sub = ls_sub = ys[s0:s1]

        win_ylo = float(np.min(mn_sub))
        win_yhi = float(np.max(mx_sub))
    else:
        t_sub = np.empty(0, dtype=np.float64)
        mn_sub = mx_sub = ls_sub = t_sub

    if arch_t is not None and len(arch_t) > 0:
        a_lo, a_hi = float(np.min(arch_min)), float(np.max(arch_max))
        win_ylo = a_lo if win_ylo is None else min(win_ylo, a_lo)
        win_yhi = a_hi if win_yhi is None else max(win_yhi, a_hi)
        t_sub = np.concatenate((arch_t, t_sub)) if len(t_sub) else arch_t
        mn_sub = np.concatenate((arch_min, mn_sub)) if len(mn_sub) else arch_min
        mx_sub = np.concatenate((arch_max, mx_sub)) if len(mx_sub) else arch_max
        ls_sub = np.concatenate((arch_last, ls_sub)) if len(ls_sub) else arch_last

    if len(t_sub) == 0:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty, empty, 0.0, 0.0

    if win_ylo is None or not math.isfinite(win_ylo):
        win_ylo = 0.0
    if win_yhi is None or not math.isfinite(win_yhi):
        win_yhi = 0.0

    if len(t_sub) <= max_buckets * 2:
        return t_sub, mn_sub, mx_sub, ls_sub, win_ylo, win_yhi

    span = max(1e-12, hi - lo)
    px = np.clip(np.floor((t_sub - lo) / span * max_buckets).astype(np.int64), 0, max_buckets - 1)
    breaks = np.flatnonzero(px[1:] != px[:-1]) + 1
    starts = np.concatenate(([0], breaks))
    ends = np.concatenate((breaks, [len(px)]))

    out_min = np.minimum.reduceat(mn_sub, starts)
    out_max = np.maximum.reduceat(mx_sub, starts)
    out_last = ls_sub[ends - 1]
    out_t = t_sub[ends - 1]

    if render_style == "折线":
        # Expand min/max envelope points per bucket in chronological order so dense peaks stay visible
        has_span = (ends - starts) > 1
        n_b = len(starts)
        t_list = np.empty(n_b * 2, dtype=np.float64)
        y_list = np.empty(n_b * 2, dtype=np.float64)
        idx_min = np.empty(n_b, dtype=np.int64)
        idx_max = np.empty(n_b, dtype=np.int64)
        # Fast vectorized min/max intra-bucket index approximation via min/max values for multi-sample buckets
        out_i = 0
        for b in range(n_b):
            a, e = int(starts[b]), int(ends[b])
            if not has_span[b]:
                t_list[out_i] = float(t_sub[a])
                y_list[out_i] = float(ls_sub[a])
                out_i += 1
            else:
                k_mn = a + int(np.argmin(mn_sub[a:e]))
                k_mx = a + int(np.argmax(mx_sub[a:e]))
                if k_mn == k_mx:
                    t_list[out_i] = float(t_sub[e - 1])
                    y_list[out_i] = float(ls_sub[e - 1])
                    out_i += 1
                elif k_mn < k_mx:
                    t_list[out_i] = float(t_sub[k_mn])
                    y_list[out_i] = float(mn_sub[k_mn])
                    t_list[out_i + 1] = float(t_sub[k_mx])
                    y_list[out_i + 1] = float(mx_sub[k_mx])
                    out_i += 2
                else:
                    t_list[out_i] = float(t_sub[k_mx])
                    y_list[out_i] = float(mx_sub[k_mx])
                    t_list[out_i + 1] = float(t_sub[k_mn])
                    y_list[out_i + 1] = float(mn_sub[k_mn])
                    out_i += 2
        del idx_min, idx_max
        t_res = t_list[:out_i]
        y_res = y_list[:out_i]
        return t_res, y_res, y_res, y_res, win_ylo, win_yhi

    return out_t, out_min, out_max, out_last, win_ylo, win_yhi


def sample_near(item: WatchItem, t: float) -> float | None:
    """Return display value nearest to timestamp t."""
    ts = item.times_view()
    disp = item.disp_view()
    n = len(ts)
    if n > 0:
        i = int(np.searchsorted(ts, t, side="left"))
        if i >= n:
            return float(disp[-1])
        if i == 0:
            return float(disp[0])
        if (t - float(ts[i - 1])) <= (float(ts[i]) - t):
            return float(disp[i - 1])
        return float(disp[i])
    if item._arch:
        for b in item._arch:
            if b[0] >= t:
                return float(b[3])
        return float(item._arch[-1][3])
    return None


def sample_at(item: WatchItem, t: float, render_style: str = "阶跃") -> float | None:
    """Return display value at timestamp t for cursor intersection."""
    ts = item.times_view()
    disp = item.disp_view()
    n = len(ts)
    if n > 0:
        i = int(np.searchsorted(ts, t, side="left"))
        if render_style == "阶跃":
            if i == 0:
                return float(disp[0])
            return float(disp[i - 1])
        if render_style == "折线":
            if i == 0:
                return float(disp[0])
            if i >= n:
                return float(disp[-1])
            dt = float(ts[i] - ts[i - 1])
            if dt <= 1e-12:
                return float(disp[i])
            alpha = (t - float(ts[i - 1])) / dt
            return float(disp[i - 1] + (disp[i] - disp[i - 1]) * alpha)
        return sample_near(item, t)
    return sample_near(item, t)


def values_at(item: WatchItem, t: float, interpolate: bool = False) -> list | None:
    """Return full scalar/vector values recorded in ``item`` at timestamp ``t``."""
    ts = item.times_view()
    n = len(ts)
    if n > 0:
        i = int(np.searchsorted(ts, t, side="right"))
        idx = 0 if i <= 0 else (n - 1 if i >= n else i - 1)
        if interpolate and not item._v_is_int and 0 < i < n:
            dt = float(ts[i] - ts[i - 1])
            if dt > 1e-12:
                alpha = max(0.0, min(1.0, (float(t) - float(ts[i - 1])) / dt))
                v0 = item.row_values(i - 1)
                v1 = item.row_values(i)
                if len(v0) == len(v1):
                    return [float(a) + (float(b) - float(a)) * alpha for a, b in zip(v0, v1)]
        return item.row_values(idx)
    if item._arch and item.var.count == 1:
        for b in item._arch:
            if b[0] >= t:
                return [float(b[3])]
        return [float(item._arch[-1][3])]
    return None


def watch_time_bounds(items: Sequence[WatchItem]) -> tuple[float, float] | None:
    """Return global ``(t_min, t_max)`` across watched items with recorded samples."""
    t_lo: float | None = None
    t_hi: float | None = None
    for it in items:
        if it.var.is_struct:
            continue
        ts = it.times_view()
        if len(ts) > 0:
            a, b = float(ts[0]), float(ts[-1])
            t_lo = a if t_lo is None else min(t_lo, a)
            t_hi = b if t_hi is None else max(t_hi, b)
        elif it._arch:
            a, b = float(it._arch[0][0]), float(it._arch[-1][0])
            t_lo = a if t_lo is None else min(t_lo, a)
            t_hi = b if t_hi is None else max(t_hi, b)
    if t_lo is None or t_hi is None:
        return None
    if t_hi < t_lo:
        t_hi = t_lo
    return t_lo, t_hi


def _sample_scalar_series_on_grid(item: WatchItem | None, grid_t: np.ndarray) -> np.ndarray:
    """Vectorized lookup of first scalar element of ``item`` evaluated on ``grid_t``."""
    out = np.zeros(len(grid_t), dtype=np.float64)
    if item is None or len(grid_t) == 0:
        return out
    ts = item.times_view()
    if len(ts) == 0:
        return out
    vs = item.values_view()
    ys = vs[:, 0].astype(np.float64) if vs is not None and vs.shape[1] >= 1 else item.disp_view()
    idx = np.clip(np.searchsorted(ts, grid_t, side="right") - 1, 0, len(ts) - 1)
    return ys[idx]


def trail_points_at(
    get_watch_item,
    obj_dict: dict,
    t_end: float,
    trail_sec: float,
    max_pts: int = 240,
) -> list[tuple[float, np.ndarray]]:
    """Build chronological ``(t, xyz)`` trail points over ``[t_end - trail_sec, t_end]``."""
    span = min(60.0, max(0.05, float(trail_sec)))
    t_lo = float(t_end) - span
    t_hi = float(t_end)

    p_names = [str(obj_dict.get(k, "")).strip() for k in ("px", "py", "pz")]
    m4_name = str(obj_dict.get("m4", "")).strip() if obj_dict.get("mode") == MODE_M4 else ""

    if any(p_names):
        axis_items = [get_watch_item(nm) if nm else None for nm in p_names]
        # Prefer densest bound position axis as time grid for crisp 3D trajectories
        best_ts = None
        for ait in axis_items:
            if ait is None or ait.sample_count <= 0:
                continue
            ts = ait.times_view()
            i0 = int(np.searchsorted(ts, t_lo, side="left"))
            i1 = int(np.searchsorted(ts, t_hi, side="right"))
            if i1 > i0 and (best_ts is None or (i1 - i0) > len(best_ts)):
                best_ts = ts[i0:i1]
        if best_ts is None or len(best_ts) == 0:
            return []
        if len(best_ts) > max_pts:
            sel = np.linspace(0, len(best_ts) - 1, max_pts, dtype=np.int64)
            grid_t = best_ts[sel]
        else:
            grid_t = np.asarray(best_ts, dtype=np.float64)
        xs = _sample_scalar_series_on_grid(axis_items[0], grid_t)
        ys = _sample_scalar_series_on_grid(axis_items[1], grid_t)
        zs = _sample_scalar_series_on_grid(axis_items[2], grid_t)
        pts = np.column_stack((xs, ys, zs))
        return [(float(grid_t[k]), pts[k]) for k in range(len(grid_t))]

    if m4_name:
        mit = get_watch_item(m4_name)
        if mit is None or mit.sample_count <= 0:
            return []
        vs = mit.values_view()
        if vs is None or vs.shape[1] < 12:
            return []
        ts = mit.times_view()
        i0 = int(np.searchsorted(ts, t_lo, side="left"))
        i1 = int(np.searchsorted(ts, t_hi, side="right"))
        if i1 <= i0:
            return []
        if (i1 - i0) > max_pts:
            sel = np.linspace(i0, i1 - 1, max_pts, dtype=np.int64)
        else:
            sel = np.arange(i0, i1, dtype=np.int64)
        grid_t = ts[sel]
        pts = vs[sel][:, [3, 7, 11]].astype(np.float64)
        return [(float(grid_t[k]), pts[k]) for k in range(len(grid_t))]

    return []


def fmt_dt_interval(dt_sec: float) -> tuple[str, str]:
    """Format cursor time delta (signed) and equivalent frequency 1/|dt|."""
    abs_dt = abs(float(dt_sec))
    sign = "-" if dt_sec < -1e-12 else ("+" if dt_sec > 1e-12 else "")
    if abs_dt < 1e-6:
        dt_str = f"{sign}{abs_dt * 1e9:.1f} ns" if abs_dt >= 1e-9 else "0.00 ms"
    elif abs_dt < 1e-3:
        dt_str = f"{sign}{abs_dt * 1e6:.1f} µs"
    elif abs_dt < 1.0:
        dt_str = f"{sign}{abs_dt * 1e3:.2f} ms"
    else:
        dt_str = f"{sign}{abs_dt:.4f} s"
    if abs_dt <= 1e-9:
        freq_str = "∞ Hz"
    else:
        f_hz = 1.0 / abs_dt
        if f_hz >= 1000.0:
            freq_str = f"{f_hz / 1000.0:.2f} kHz"
        elif f_hz >= 10.0:
            freq_str = f"{f_hz:.2f} Hz"
        else:
            freq_str = f"{f_hz:.3f} Hz"
    return dt_str, freq_str


def compute_interval_stats(
    item: WatchItem,
    t_a: float,
    t_b: float,
    render_style: str = "阶跃",
) -> dict[str, float | int | None] | None:
    """Compute cursor values at t_a/t_b, B - A difference, and interval Mean/RMS/Min/Max/Pk-Pk."""
    val_a = sample_at(item, t_a, render_style)
    val_b = sample_at(item, t_b, render_style)
    delta = (
        float(val_b - val_a)
        if (val_a is not None and val_b is not None and np.isfinite(val_a) and np.isfinite(val_b))
        else None
    )

    t0, t1 = (float(t_a), float(t_b)) if t_a <= t_b else (float(t_b), float(t_a))
    ts = item.times_view()
    disp = item.disp_view()
    vals = np.empty(0, dtype=np.float64)
    if len(ts) > 0:
        i0 = int(np.searchsorted(ts, t0, side="left"))
        i1 = int(np.searchsorted(ts, t1, side="right"))
        if i1 > i0:
            sub = disp[i0:i1]
            ok = np.isfinite(sub)
            if ok.any():
                vals = sub[ok]

    filled = False
    if len(vals) > 0:
        vmin = float(vals.min())
        vmax = float(vals.max())
        mean_v = float(vals.mean())
        rms_v = float(np.sqrt(np.mean(vals * vals)))
        n_pts = int(len(vals))
        filled = True
    elif item._arch:
        buckets = [b for b in item._arch if t0 <= b[0] <= t1]
        if buckets:
            vmin = float(min(b[1] for b in buckets))
            vmax = float(max(b[2] for b in buckets))
            l_arr = np.array([b[3] for b in buckets], dtype=np.float64)
            mean_v = float(l_arr.mean())
            rms_v = float(np.sqrt(np.mean(l_arr * l_arr)))
            n_pts = len(buckets)
            filled = True
    if not filled:
        pts = [v for v in (val_a, val_b) if v is not None and np.isfinite(v)]
        if not pts:
            return None
        p_arr = np.array(pts, dtype=np.float64)
        vmin = float(p_arr.min())
        vmax = float(p_arr.max())
        mean_v = float(p_arr.mean())
        rms_v = float(np.sqrt(np.mean(p_arr * p_arr)))
        n_pts = len(pts)

    return {
        "n": n_pts,
        "val_a": val_a,
        "val_b": val_b,
        "delta": delta,
        "mean": mean_v,
        "rms": rms_v,
        "min": vmin,
        "max": vmax,
        "p2p": float(vmax - vmin),
    }


FIT_METHODS: tuple[tuple[str, str, str], ...] = (
    ("linear", "线性拟合", "y(t) = a·τ + b"),
    ("poly", "多项式拟合", "y(t) = Σ cₖ·τᵏ"),
    ("sine", "正弦波拟合", "y(t) = A·sin(2πf·τ + φ) + C"),
    ("damped_sine", "阻尼正弦拟合", "y(t) = A·e^(b·τ)·sin(2πf·τ + φ) + C"),
    ("exp", "指数拟合", "y(t) = a·e^(b·τ) + c"),
    ("log", "对数拟合", "y(t) = a·ln(τ + s) + b"),
    ("power", "幂函数拟合", "y(t) = a·(τ + s)^b + c"),
    ("gaussian", "高斯脉冲拟合", "y(t) = A·e^(-(τ−μ)²/(2σ²)) + C"),
)


def extract_interval_xy(
    item: WatchItem,
    t_a: float,
    t_b: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract finite sorted (timestamps, values) inside interval [min(t_a, t_b), max(t_a, t_b)]."""
    t0, t1 = (float(t_a), float(t_b)) if t_a <= t_b else (float(t_b), float(t_a))
    ts = item.times_view()
    disp = item.disp_view()
    if len(ts) > 0:
        i0 = int(np.searchsorted(ts, t0, side="left"))
        i1 = int(np.searchsorted(ts, t1, side="right"))
        if i1 > i0:
            sub_t = np.asarray(ts[i0:i1], dtype=np.float64)
            sub_y = np.asarray(disp[i0:i1], dtype=np.float64)
            ok = np.isfinite(sub_t) & np.isfinite(sub_y)
            if ok.any():
                return sub_t[ok], sub_y[ok]
    if item._arch:
        buckets = [b for b in item._arch if t0 <= b[0] <= t1]
        if buckets:
            at = np.array([b[0] for b in buckets], dtype=np.float64)
            ay = np.array([b[3] for b in buckets], dtype=np.float64)
            ok = np.isfinite(at) & np.isfinite(ay)
            if ok.any():
                return at[ok], ay[ok]
    empty = np.empty(0, dtype=np.float64)
    return empty, empty


def _fmt_c(v: float) -> str:
    fv = 0.0 if abs(float(v)) < 1e-14 else float(v)
    return f"{fv:.6g}"


def _signed_term(coef: float, body: str, first: bool = False) -> str:
    fv = 0.0 if abs(float(coef)) < 1e-14 else float(coef)
    if not first and fv == 0.0:
        return ""
    mag = _fmt_c(abs(fv))
    if first:
        return f"-{mag}{body}" if fv < 0 else f"{mag}{body}"
    return f" - {mag}{body}" if fv < 0 else f" + {mag}{body}"


def _format_poly_expr(coeffs_desc: np.ndarray, var_math: str, var_code: str) -> tuple[str, str]:
    """Build human-readable & Python/C expressions for polynomial coefficients (highest power first)."""
    deg = len(coeffs_desc) - 1
    sup_map = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹"}

    def _sup(k: int) -> str:
        return "".join(sup_map[ch] for ch in str(k))

    m_parts: list[str] = []
    c_parts: list[str] = []
    for idx, c in enumerate(coeffs_desc):
        p = deg - idx
        if len(m_parts) > 0 and abs(float(c)) < 1e-14:
            continue
        is_first = (len(m_parts) == 0)
        if p == 0:
            m_parts.append(_signed_term(c, "", first=is_first))
            c_parts.append(_signed_term(c, "", first=is_first))
        elif p == 1:
            m_parts.append(_signed_term(c, f"·{var_math}", first=is_first))
            c_parts.append(_signed_term(c, f"*{var_code}", first=is_first))
        else:
            m_parts.append(_signed_term(c, f"·{var_math}{_sup(p)}", first=is_first))
            c_parts.append(_signed_term(c, f"*({var_code}**{p})", first=is_first))
    m_str = "".join(m_parts) or "0"
    c_str = "".join(c_parts) or "0.0"
    return m_str, c_str


def fit_interval_curve(
    ts: np.ndarray,
    ys: np.ndarray,
    method: str,
    params: dict | None = None,
) -> dict:
    """Fit curve y(t) on interval samples and return time-referenced formula, metrics & plot grid."""
    cfg_p = dict(params or {})
    t_arr = np.asarray(ts, dtype=np.float64)
    y_arr = np.asarray(ys, dtype=np.float64)
    ok = np.isfinite(t_arr) & np.isfinite(y_arr)
    t_arr = t_arr[ok]
    y_arr = y_arr[ok]
    if len(t_arr) < 2:
        return {"ok": False, "error": "区间内有效采样点不足（至少需要 2 个点）"}

    order = np.argsort(t_arr, kind="mergesort")
    t_arr = t_arr[order]
    y_arr = y_arr[order]
    n_pts = int(len(t_arr))
    t_min = float(t_arr[0])
    t_max = float(t_arr[-1])
    span = t_max - t_min
    if span <= 1e-12:
        return {"ok": False, "error": "区间时间跨度过窄（需 Δt > 0）"}

    time_base = str(cfg_p.get("time_base", "relative"))  # "relative" | "absolute"
    if time_base == "absolute":
        t_ref = 0.0
    else:
        t_ref = float(cfg_p.get("t0", t_min))
        if not math.isfinite(t_ref):
            t_ref = t_min

    label_map = {m: lbl for m, lbl, _ in FIT_METHODS}
    method_label = label_map.get(method, method)
    t_grid = np.linspace(t_min, t_max, max(160, min(600, n_pts * 2)))
    note_parts: list[str] = []
    fit_params: dict[str, float] = {}
    eff_ref = t_ref

    def _var_tokens(ref: float) -> tuple[str, str]:
        if abs(ref) <= 1e-12:
            return "t", "t"
        s_disp = f"(t {'-' if ref >= 0 else '+'} {abs(ref):.4f})"
        s_code = f"(t {'-' if ref >= 0 else '+'} {abs(ref):.6g})"
        return s_disp, s_code

    try:
        if method in ("linear", "poly"):
            deg = 1 if method == "linear" else max(1, min(10, int(cfg_p.get("degree", 2))))
            if n_pts <= deg:
                return {"ok": False, "error": f"{deg} 阶多项式拟合至少需要 {deg + 1} 个点（当前 {n_pts} 个）"}
            if time_base == "absolute" and (deg == 1 or (deg <= 4 and max(abs(t_min), abs(t_max)) <= 200.0)):
                eff_ref = 0.0
            elif time_base == "absolute":
                eff_ref = t_min
                note_parts.append(f"高阶/大时刻全局拟合以 t₀={eff_ref:.4f}s 中心化保证数值精度")
            else:
                eff_ref = t_ref
            x_fit = t_arr - eff_ref
            coeffs = np.polyfit(x_fit, y_arr, deg)
            y_pred = np.polyval(coeffs, x_fit)
            y_grid = np.polyval(coeffs, t_grid - eff_ref)
            vm, vc = _var_tokens(eff_ref)
            expr_math, code_expr = _format_poly_expr(coeffs, vm, vc)
            if abs(eff_ref) > 1e-12:
                expr_tau, _ = _format_poly_expr(coeffs, "τ", "tau")
            else:
                expr_tau = expr_math
            for i, cv in enumerate(coeffs):
                fit_params[f"c{deg - i}"] = float(cv)

        elif method == "sine":
            if n_pts < 4:
                return {"ok": False, "error": "正弦波拟合至少需要 4 个采样点"}
            u = t_arr - t_min
            y_mean = float(np.mean(y_arr))
            f_user = float(cfg_p.get("freq_hz", 0.0))
            fix_freq = bool(cfg_p.get("fix_freq", False))
            if f_user > 0.0:
                f0 = f_user
            else:
                m_grid = min(2048, max(64, n_pts * 2))
                tu = np.linspace(0.0, span, m_grid)
                yu = np.interp(tu, u, y_arr) - y_mean
                win = np.hanning(m_grid)
                n_fft = max(1024, m_grid * 4)
                spec = np.abs(np.fft.rfft(yu * win, n=n_fft))
                freqs = np.fft.rfftfreq(n_fft, d=span / max(1, m_grid - 1))
                if len(spec) > 2:
                    spec[0] = 0.0
                    k_pk = int(np.argmax(spec))
                    df = float(freqs[1] - freqs[0])
                    if 1 <= k_pk < len(spec) - 1:
                        s_l, s_c, s_r = float(spec[k_pk - 1]), float(spec[k_pk]), float(spec[k_pk + 1])
                        denom = s_l - 2.0 * s_c + s_r
                        delta_k = 0.5 * (s_l - s_r) / denom if abs(denom) > 1e-12 else 0.0
                        delta_k = max(-0.5, min(0.5, delta_k))
                    else:
                        delta_k = 0.0
                    f0 = max(0.05 / span, float(freqs[k_pk]) + delta_k * df)
                else:
                    f0 = 1.0 / span

            def _lin_sine_at_freq(freq_hz: float) -> tuple[float, float, float, np.ndarray]:
                w_rad = 2.0 * math.pi * freq_hz
                design = np.column_stack((np.sin(w_rad * u), np.cos(w_rad * u), np.ones_like(u)))
                beta, *_ = np.linalg.lstsq(design, y_arr, rcond=None)
                s_c, c_c, dc_c = float(beta[0]), float(beta[1]), float(beta[2])
                amp = math.hypot(s_c, c_c)
                phi = math.atan2(c_c, s_c)
                yhat = design @ beta
                return amp, phi, dc_c, yhat

            amp_v, phi_u, off_v, y_lin = _lin_sine_at_freq(f0)
            f_fit = f0
            if not fix_freq:
                from scipy.optimize import curve_fit

                dt_med = float(np.median(np.diff(u))) if n_pts >= 3 else span / n_pts
                f_nyq = 0.5 / max(dt_med, 1e-6)
                f_lo = max(1e-4, 0.05 / span)
                f_hi = max(f0 * 2.5 + 1.0, min(f_nyq * 1.15, max(f0 * 3.0, f0 + 25.0)))

                def _sine_fn(x: np.ndarray, amp: float, freq: float, phi: float, dc: float) -> np.ndarray:
                    return amp * np.sin(2.0 * math.pi * freq * x + phi) + dc

                best_sse = float(np.sum((y_arr - y_lin) ** 2))
                cands = [f0, max(f_lo, f0 * 0.5), max(f_lo, 0.65 / span), max(f_lo, 1.2 / span)]
                for f_seed in cands:
                    if not (f_lo <= f_seed <= f_hi):
                        continue
                    a_s, p_s, c_s, yh_s = _lin_sine_at_freq(f_seed)
                    sse_s = float(np.sum((y_arr - yh_s) ** 2))
                    if sse_s < best_sse:
                        best_sse = sse_s
                        amp_v, f_fit, phi_u, off_v = a_s, f_seed, p_s, c_s
                    try:
                        popt, _ = curve_fit(
                            _sine_fn,
                            u,
                            y_arr,
                            p0=[max(1e-9, a_s), f_seed, p_s, c_s],
                            bounds=(
                                [0.0, f_lo, -4.0 * math.pi, -np.inf],
                                [np.inf, f_hi, 4.0 * math.pi, np.inf],
                            ),
                            maxfev=6000,
                        )
                        yhat_cf = _sine_fn(u, *popt)
                        sse_cf = float(np.sum((y_arr - yhat_cf) ** 2))
                        if sse_cf < best_sse:
                            best_sse = sse_cf
                            amp_v, f_fit, phi_u, off_v = (
                                float(popt[0]), float(popt[1]), float(popt[2]), float(popt[3]),
                            )
                    except Exception:  # noqa: BLE001
                        pass

            # Convert phase cleanly to target time reference eff_ref
            eff_ref = t_ref
            phi_ref = phi_u + 2.0 * math.pi * f_fit * (eff_ref - t_min)
            phi_ref = ((phi_ref + math.pi) % (2.0 * math.pi)) - math.pi
            omega = 2.0 * math.pi * f_fit
            y_pred = amp_v * np.sin(omega * (t_arr - eff_ref) + phi_ref) + off_v
            y_grid = amp_v * np.sin(omega * (t_grid - eff_ref) + phi_ref) + off_v
            vm, vc = _var_tokens(eff_ref)
            p_sign = "+" if phi_ref >= 0 else "-"
            c_sign = "+" if off_v >= 0 else "-"
            expr_math = f"{_fmt_c(amp_v)}·sin(2π·{_fmt_c(f_fit)}·{vm} {p_sign} {_fmt_c(abs(phi_ref))}) {c_sign} {_fmt_c(abs(off_v))}"
            expr_tau = f"{_fmt_c(amp_v)}·sin(2π·{_fmt_c(f_fit)}·τ {p_sign} {_fmt_c(abs(phi_ref))}) {c_sign} {_fmt_c(abs(off_v))}"
            code_expr = f"{_fmt_c(amp_v)} * math.sin(2.0*math.pi*{_fmt_c(f_fit)}*{vc} {p_sign} {_fmt_c(abs(phi_ref))}) {c_sign} {_fmt_c(abs(off_v))}"
            fit_params = {"A": amp_v, "f (Hz)": f_fit, "φ (rad)": phi_ref, "C": off_v}
            if f_fit > 1e-9:
                note_parts.append(f"周期 T = {1.0 / f_fit:.4g} s")

        elif method == "damped_sine":
            if n_pts < 5:
                return {"ok": False, "error": "阻尼正弦拟合至少需要 5 个采样点"}
            from scipy.optimize import curve_fit

            u = t_arr - t_min
            c_tail0 = float(np.median(y_arr[-max(2, n_pts // 6) :]))
            f_user = float(cfg_p.get("freq_hz", 0.0))
            fix_freq = bool(cfg_p.get("fix_freq", False))
            b_user = float(cfg_p.get("b_init", 0.0))
            if f_user > 0.0:
                f0 = f_user
            else:
                m_grid = min(2048, max(64, n_pts * 2))
                tu = np.linspace(0.0, span, m_grid)
                yu = np.interp(tu, u, y_arr) - c_tail0
                win = np.hanning(m_grid)
                n_fft = max(1024, m_grid * 4)
                spec = np.abs(np.fft.rfft(yu * win, n=n_fft))
                freqs = np.fft.rfftfreq(n_fft, d=span / max(1, m_grid - 1))
                if len(spec) > 2:
                    spec[0] = 0.0
                    k_pk = int(np.argmax(spec))
                    f0 = max(0.1 / span, float(freqs[k_pk]))
                else:
                    f0 = 1.0 / span

            b_max = min(60.0, 30.0 / span)
            b_seeds = [b_user] if abs(b_user) > 1e-9 else [-2.5 / span, -0.8 / span, -6.0 / span, 0.0]

            def _lin_dsine(b_val: float, f_val: float) -> tuple[float, float, float, float, np.ndarray]:
                env = np.exp(np.clip(b_val * u, -40.0, 40.0))
                w_rad = 2.0 * math.pi * f_val
                des = np.column_stack((env * np.sin(w_rad * u), env * np.cos(w_rad * u), np.ones_like(u)))
                beta, *_ = np.linalg.lstsq(des, y_arr, rcond=None)
                amp = math.hypot(float(beta[0]), float(beta[1]))
                phi = math.atan2(float(beta[1]), float(beta[0]))
                return amp, phi, float(beta[2]), float(np.sum((y_arr - des @ beta) ** 2)), des @ beta

            best_tuple = (1.0, -2.0 / span, f0, 0.0, c_tail0)
            best_sse = np.inf
            seed_pool: list[tuple[float, float, float, float, float, float]] = []
            for bs in b_seeds:
                bs_c = max(-b_max, min(b_max, bs))
                for fs in (f0, max(0.05 / span, f0 * 0.7), f0 * 1.3):
                    a_s, p_s, c_s, sse_s, _ = _lin_dsine(bs_c, fs)
                    seed_pool.append((sse_s, a_s, bs_c, fs, p_s, c_s))
            seed_pool.sort(key=lambda x: x[0])
            _, amp_v, b_v, f_fit, phi_u, off_v = seed_pool[0]
            best_sse = seed_pool[0][0]
            best_tuple = (amp_v, b_v, f_fit, phi_u, off_v)

            dt_med = float(np.median(np.diff(u))) if n_pts >= 3 else span / n_pts
            f_nyq = 0.5 / max(dt_med, 1e-6)
            f_lo = max(1e-4, 0.05 / span)
            f_hi = max(f0 * 2.5 + 1.0, min(f_nyq * 1.15, max(f0 * 3.0, f0 + 25.0)))

            for _sse0, a_s, b_s, f_s, p_s, c_s in seed_pool[:3]:
                try:
                    if fix_freq:
                        def _ds_fix(x: np.ndarray, amp: float, b_c: float, phi: float, dc: float, ff=f0) -> np.ndarray:
                            return amp * np.exp(np.clip(b_c * x, -40.0, 40.0)) * np.sin(2.0 * math.pi * ff * x + phi) + dc

                        popt, _ = curve_fit(
                            _ds_fix, u, y_arr,
                            p0=[max(1e-9, a_s), b_s, p_s, c_s],
                            bounds=([0.0, -b_max, -4.0 * math.pi, -np.inf], [np.inf, b_max, 4.0 * math.pi, np.inf]),
                            maxfev=7000,
                        )
                        cand = (float(popt[0]), float(popt[1]), f0, float(popt[2]), float(popt[3]))
                    else:
                        def _ds_fn(x: np.ndarray, amp: float, b_c: float, freq: float, phi: float, dc: float) -> np.ndarray:
                            return amp * np.exp(np.clip(b_c * x, -40.0, 40.0)) * np.sin(2.0 * math.pi * freq * x + phi) + dc

                        popt, _ = curve_fit(
                            _ds_fn, u, y_arr,
                            p0=[max(1e-9, a_s), b_s, f_s, p_s, c_s],
                            bounds=([0.0, -b_max, f_lo, -4.0 * math.pi, -np.inf],
                                    [np.inf, b_max, f_hi, 4.0 * math.pi, np.inf]),
                            maxfev=7000,
                        )
                        cand = (float(popt[0]), float(popt[1]), float(popt[2]), float(popt[3]), float(popt[4]))
                    yhat_c = cand[0] * np.exp(np.clip(cand[1] * u, -40.0, 40.0)) * np.sin(2.0 * math.pi * cand[2] * u + cand[3]) + cand[4]
                    sse_c = float(np.sum((y_arr - yhat_c) ** 2))
                    if sse_c < best_sse:
                        best_sse = sse_c
                        best_tuple = cand
                except Exception:  # noqa: BLE001
                    pass

            a_u, b_v, f_fit, phi_u, off_v = best_tuple
            eff_ref = 0.0 if (time_base == "absolute" and abs(t_min) <= 20.0) else (t_min if time_base == "absolute" else t_ref)
            shift_arg = b_v * (eff_ref - t_min)
            if abs(shift_arg) > 35.0:
                eff_ref = t_min
                a_ref = a_u
                phi_ref = phi_u
            else:
                a_ref = a_u * math.exp(shift_arg)
                phi_ref = phi_u + 2.0 * math.pi * f_fit * (eff_ref - t_min)
            phi_ref = ((phi_ref + math.pi) % (2.0 * math.pi)) - math.pi
            omega = 2.0 * math.pi * f_fit
            y_pred = a_ref * np.exp(np.clip(b_v * (t_arr - eff_ref), -40.0, 40.0)) * np.sin(omega * (t_arr - eff_ref) + phi_ref) + off_v
            y_grid = a_ref * np.exp(np.clip(b_v * (t_grid - eff_ref), -40.0, 40.0)) * np.sin(omega * (t_grid - eff_ref) + phi_ref) + off_v
            vm, vc = _var_tokens(eff_ref)
            p_sign = "+" if phi_ref >= 0 else "-"
            c_tail = _signed_term(off_v, "")
            expr_math = f"{_fmt_c(a_ref)}·exp({_fmt_c(b_v)}·{vm})·sin(2π·{_fmt_c(f_fit)}·{vm} {p_sign} {_fmt_c(abs(phi_ref))}){c_tail}"
            expr_tau = f"{_fmt_c(a_ref)}·exp({_fmt_c(b_v)}·τ)·sin(2π·{_fmt_c(f_fit)}·τ {p_sign} {_fmt_c(abs(phi_ref))}){c_tail}"
            code_expr = f"{_fmt_c(a_ref)} * math.exp({_fmt_c(b_v)}*{vc}) * math.sin(2.0*math.pi*{_fmt_c(f_fit)}*{vc} {p_sign} {_fmt_c(abs(phi_ref))}){c_tail}"
            fit_params = {"A": a_ref, "b": b_v, "f (Hz)": f_fit, "φ (rad)": phi_ref, "C": off_v}
            if f_fit > 1e-9:
                note_parts.append(f"周期 T = {1.0 / f_fit:.4g} s")
            if b_v < -1e-9:
                note_parts.append(f"衰减时间常数 τ_rc = {-1.0 / b_v:.4g} s")

        elif method == "exp":
            if n_pts < 3:
                return {"ok": False, "error": "指数拟合至少需要 3 个采样点"}
            from scipy.optimize import curve_fit

            with_offset = bool(cfg_p.get("with_offset", True))
            b_user = float(cfg_p.get("b_init", 0.0))
            eff_ref = 0.0 if (time_base == "absolute" and abs(t_min) <= 20.0) else (t_min if time_base == "absolute" else t_ref)
            if time_base == "absolute" and eff_ref != 0.0:
                note_parts.append(f"指数项采用平移坐标 (t - {eff_ref:.4f}) 避免数值溢出")
            u = t_arr - t_min
            b_max = min(50.0, 35.0 / span)
            if abs(b_user) > 1e-9:
                b0 = max(-b_max, min(b_max, b_user))
            else:
                b0 = -1.0 / max(span * 0.5, 1e-4)
                if abs(float(y_arr[-1]) - float(y_arr[0])) > 1e-9:
                    y_end = float(np.median(y_arr[-max(1, n_pts // 10) :]))
                    y_beg = float(np.median(y_arr[: max(1, n_pts // 10)]))
                    if abs(y_arr[-1] - y_end) < abs(y_arr[0] - y_end):
                        b0 = -2.0 / span
                    elif abs(y_beg) > 1e-9 and abs(y_end / y_beg) > 1.05:
                        b0 = math.log(min(20.0, abs(y_end / y_beg))) / span
            b0 = max(-b_max, min(b_max, b0))

            if with_offset:
                def _exp_off(x: np.ndarray, a: float, b: float, c: float) -> np.ndarray:
                    return a * np.exp(np.clip(b * x, -50.0, 50.0)) + c

                c_cands = [float(y_arr[-1]), float(y_arr[0]), float(np.percentile(y_arr, 5)), float(np.percentile(y_arr, 95))]
                b_cands = [b0, -5.0 / span, -2.0 / span, -0.5 / span, 0.5 / span, 2.0 / span]
                exp_seeds: list[tuple[float, float, float, float]] = []
                for cs in c_cands:
                    a_s = float(y_arr[0]) - cs
                    if abs(a_s) < 1e-9:
                        a_s = float(np.ptp(y_arr)) or 1.0
                    for bs in b_cands:
                        b_cl = max(-b_max, min(b_max, bs))
                        # Solve exact linear (a, c) at fixed b_cl cleanly!
                        eb = np.exp(np.clip(b_cl * u, -50.0, 50.0))
                        des = np.column_stack((eb, np.ones_like(u)))
                        beta, *_ = np.linalg.lstsq(des, y_arr, rcond=None)
                        sse_l = float(np.sum((y_arr - des @ beta) ** 2))
                        exp_seeds.append((sse_l, float(beta[0]), b_cl, float(beta[1])))
                exp_seeds.sort(key=lambda x: x[0])
                best_sse, a_u, b_v, c_v = exp_seeds[0]
                best = (a_u, b_v, c_v)
                for _sse0, a_s, b_s, c_s in exp_seeds[:4]:
                    try:
                        popt, _ = curve_fit(
                            _exp_off, u, y_arr, p0=[a_s, b_s, c_s],
                            bounds=([-np.inf, -b_max, -np.inf], [np.inf, b_max, np.inf]),
                            maxfev=6000,
                        )
                        sse = float(np.sum((y_arr - _exp_off(u, *popt)) ** 2))
                        if sse < best_sse:
                            best_sse = sse
                            best = (float(popt[0]), float(popt[1]), float(popt[2]))
                    except Exception:  # noqa: BLE001
                        pass
                a_u, b_v, c_v = best
            else:
                a0 = float(y_arr[0]) if abs(float(y_arr[0])) > 1e-9 else (float(np.mean(y_arr)) or 1.0)

                def _exp_pure(x: np.ndarray, a: float, b: float) -> np.ndarray:
                    return a * np.exp(np.clip(b * x, -50.0, 50.0))

                best = (a0, b0)
                best_sse = float(np.sum((y_arr - _exp_pure(u, a0, b0)) ** 2))
                for b_seed in (b0, -5.0 / span, -2.0 / span, -0.5 / span, 0.5 / span, 2.0 / span):
                    b_s = max(-b_max, min(b_max, b_seed))
                    eb = np.exp(np.clip(b_s * u, -50.0, 50.0))
                    denom = float(np.dot(eb, eb))
                    a_s = float(np.dot(eb, y_arr) / denom) if denom > 1e-24 else a0
                    try:
                        popt, _ = curve_fit(
                            _exp_pure, u, y_arr, p0=[a_s, b_s],
                            bounds=([-np.inf, -b_max], [np.inf, b_max]),
                            maxfev=6000,
                        )
                        sse = float(np.sum((y_arr - _exp_pure(u, *popt)) ** 2))
                        if sse < best_sse:
                            best_sse = sse
                            best = (float(popt[0]), float(popt[1]))
                    except Exception:  # noqa: BLE001
                        pass
                a_u, b_v = best
                c_v = 0.0

            shift_arg = b_v * (eff_ref - t_min)
            if abs(shift_arg) > 35.0:
                eff_ref = t_min
                a_ref = a_u
            else:
                a_ref = a_u * math.exp(shift_arg)
            y_pred = a_ref * np.exp(np.clip(b_v * (t_arr - eff_ref), -50.0, 50.0)) + c_v
            y_grid = a_ref * np.exp(np.clip(b_v * (t_grid - eff_ref), -50.0, 50.0)) + c_v
            vm, vc = _var_tokens(eff_ref)
            off_math = _signed_term(c_v, "") if with_offset else ""
            off_code = _signed_term(c_v, "") if with_offset else ""
            expr_math = f"{_fmt_c(a_ref)}·exp({_fmt_c(b_v)}·{vm}){off_math}"
            expr_tau = f"{_fmt_c(a_ref)}·exp({_fmt_c(b_v)}·τ){off_math}"
            code_expr = f"{_fmt_c(a_ref)} * math.exp({_fmt_c(b_v)}*{vc}){off_code}"
            fit_params = {"a": a_ref, "b": b_v}
            if with_offset:
                fit_params["c"] = c_v
            if b_v < -1e-9:
                note_parts.append(f"衰减时间常数 τ_rc = {-1.0 / b_v:.4g} s")

        elif method == "log":
            if n_pts < 2:
                return {"ok": False, "error": "对数拟合至少需要 2 个点"}
            x_shift = float(cfg_p.get("x_shift", 1.0))
            eff_ref = t_ref
            x_raw = t_arr - eff_ref + x_shift
            valid = x_raw > 1e-12
            if int(np.sum(valid)) < 2:
                return {"ok": False, "error": "区间内 ln(τ + s) 自变量需大于 0，请增大正向偏移量 s"}
            lx = np.log(x_raw[valid])
            a_v, b_v = np.polyfit(lx, y_arr[valid], 1)
            a_v, b_v = float(a_v), float(b_v)
            xg_raw = t_grid - eff_ref + x_shift
            ok_g = xg_raw > 1e-12
            y_grid = np.full_like(t_grid, np.nan)
            y_grid[ok_g] = a_v * np.log(xg_raw[ok_g]) + b_v
            y_pred = np.full_like(t_arr, np.nan)
            y_pred[valid] = a_v * lx + b_v
            vm, vc = _var_tokens(eff_ref)
            s_disp = f"{vm} + {_fmt_c(x_shift)}" if x_shift >= 0 else f"{vm} - {_fmt_c(abs(x_shift))}"
            s_code = f"{vc} + {_fmt_c(x_shift)}" if x_shift >= 0 else f"{vc} - {_fmt_c(abs(x_shift))}"
            b_tail = _signed_term(b_v, "")
            expr_math = f"{_fmt_c(a_v)}·ln({s_disp}){b_tail}"
            expr_tau = f"{_fmt_c(a_v)}·ln(τ {'+' if x_shift >= 0 else '-'} {_fmt_c(abs(x_shift))}){b_tail}"
            code_expr = f"{_fmt_c(a_v)} * math.log({s_code}){b_tail}"
            fit_params = {"a": a_v, "b": b_v, "shift": x_shift}
            # Evaluate error on valid subset
            t_arr, y_arr, y_pred = t_arr[valid], y_arr[valid], y_pred[valid]
            n_pts = int(len(t_arr))

        elif method == "power":
            if n_pts < 3:
                return {"ok": False, "error": "幂函数拟合至少需要 3 个点"}
            from scipy.optimize import curve_fit

            with_offset = bool(cfg_p.get("with_offset", False))
            x_shift = max(1e-6, float(cfg_p.get("x_shift", 0.1)))
            eff_ref = t_ref
            x_raw = t_arr - eff_ref + x_shift
            valid = x_raw > 1e-12
            if int(np.sum(valid)) < 3:
                return {"ok": False, "error": "幂函数底数 (τ + s) 需大于 0，请增大正向偏移量 s"}
            xv, yv = x_raw[valid], y_arr[valid]
            ptp_y = float(np.ptp(yv)) or 1.0
            if with_offset:
                def _pow_off(x: np.ndarray, a: float, b: float, c: float) -> np.ndarray:
                    return a * np.power(x, b) + c

                pow_seeds: list[tuple[float, float, float, float]] = []
                for bs in (-1.5, -0.7, 0.5, 1.5, 2.5):
                    xp = np.power(xv, bs)
                    des = np.column_stack((xp, np.ones_like(xp)))
                    beta, *_ = np.linalg.lstsq(des, yv, rcond=None)
                    sse_l = float(np.sum((yv - des @ beta) ** 2))
                    pow_seeds.append((sse_l, float(beta[0]), bs, float(beta[1])))
                for c_try in (float(np.min(yv)) - 0.1 * ptp_y, float(np.max(yv)) + 0.1 * ptp_y):
                    pos_y = np.abs(yv - c_try) > 1e-12
                    if int(np.sum(pos_y)) >= 2:
                        b_ll, ln_a = np.polyfit(np.log(xv[pos_y]), np.log(np.abs(yv[pos_y] - c_try)), 1)
                        a_ll = math.exp(max(-25.0, min(25.0, float(ln_a))))
                        if float(np.median(yv - c_try)) < 0:
                            a_ll = -a_ll
                        b_ll = max(-10.0, min(10.0, float(b_ll)))
                        sse_ll = float(np.sum((yv - _pow_off(xv, a_ll, b_ll, c_try)) ** 2))
                        pow_seeds.append((sse_ll, a_ll, b_ll, c_try))
                pow_seeds.sort(key=lambda x: x[0])
                best_sse, a_v, b_v, c_v = pow_seeds[0]
                for _sse0, a_s, b_s, c_s in pow_seeds[:4]:
                    try:
                        popt, _ = curve_fit(
                            _pow_off, xv, yv, p0=[a_s, b_s, c_s],
                            bounds=([-np.inf, -15.0, -np.inf], [np.inf, 15.0, np.inf]),
                            maxfev=6000,
                        )
                        sse_c = float(np.sum((yv - _pow_off(xv, *popt)) ** 2))
                        if sse_c < best_sse:
                            best_sse = sse_c
                            a_v, b_v, c_v = float(popt[0]), float(popt[1]), float(popt[2])
                    except Exception:  # noqa: BLE001
                        pass
            else:
                def _pow_pure(x: np.ndarray, a: float, b: float) -> np.ndarray:
                    return a * np.power(x, b)

                pos_y = np.abs(yv) > 1e-12
                if int(np.sum(pos_y)) >= 2:
                    b0, ln_a = np.polyfit(np.log(xv[pos_y]), np.log(np.abs(yv[pos_y])), 1)
                    a0 = math.exp(max(-25.0, min(25.0, float(ln_a))))
                    if float(np.median(yv)) < 0:
                        a0 = -a0
                    b0 = max(-10.0, min(10.0, float(b0)))
                else:
                    a0, b0 = 1.0, 1.0
                best_sse = float(np.sum((yv - _pow_pure(xv, a0, b0)) ** 2))
                a_v, b_v = a0, b0
                for bs in (b0, -1.0, 0.5, 1.5, 2.0):
                    xp = np.power(xv, bs)
                    denom = float(np.dot(xp, xp))
                    a_s = float(np.dot(xp, yv) / denom) if denom > 1e-24 else a0
                    try:
                        popt, _ = curve_fit(
                            _pow_pure, xv, yv, p0=[a_s, bs],
                            bounds=([-np.inf, -15.0], [np.inf, 15.0]),
                            maxfev=6000,
                        )
                        sse_c = float(np.sum((yv - _pow_pure(xv, *popt)) ** 2))
                        if sse_c < best_sse:
                            best_sse = sse_c
                            a_v, b_v = float(popt[0]), float(popt[1])
                    except Exception:  # noqa: BLE001
                        pass
                c_v = 0.0

            xg_raw = t_grid - eff_ref + x_shift
            ok_g = xg_raw > 1e-12
            y_grid = np.full_like(t_grid, np.nan)
            y_grid[ok_g] = a_v * np.power(xg_raw[ok_g], b_v) + c_v
            y_pred = a_v * np.power(xv, b_v) + c_v
            t_arr, y_arr = t_arr[valid], yv
            n_pts = int(len(t_arr))
            vm, vc = _var_tokens(eff_ref)
            arg_m = f"({vm} + {_fmt_c(x_shift)})"
            arg_c = f"({vc} + {_fmt_c(x_shift)})"
            c_tail = _signed_term(c_v, "") if with_offset else ""
            expr_math = f"{_fmt_c(a_v)}·{arg_m}^({_fmt_c(b_v)}){c_tail}"
            expr_tau = f"{_fmt_c(a_v)}·(τ + {_fmt_c(x_shift)})^({_fmt_c(b_v)}){c_tail}"
            code_expr = f"{_fmt_c(a_v)} * ({arg_c} ** ({_fmt_c(b_v)})){c_tail}"
            fit_params = {"a": a_v, "b": b_v, "shift": x_shift}
            if with_offset:
                fit_params["c"] = c_v

        elif method == "gaussian":
            if n_pts < 4:
                return {"ok": False, "error": "高斯脉冲拟合至少需要 4 个点"}
            from scipy.optimize import curve_fit

            with_offset = bool(cfg_p.get("with_offset", True))
            mu_user = float(cfg_p.get("mu_init", -1.0))
            eff_ref = t_ref
            u = t_arr - eff_ref

            def _est_sigma(k_center: int, amp: float, base: float) -> float:
                half_lvl = base + 0.5 * amp
                above = (y_arr >= half_lvl) if amp >= 0 else (y_arr <= half_lvl)
                idx_a = np.where(above)[0]
                if len(idx_a) >= 2:
                    fwhm = float(u[idx_a[-1]] - u[idx_a[0]])
                    if fwhm > 1e-6:
                        return max(1e-4, fwhm / 2.35482)
                return max(span * 0.15, 1e-4)

            c_cands = [float(np.percentile(y_arr, 10)), float(np.percentile(y_arr, 90)), float(np.median(y_arr))] if with_offset else [0.0]
            k_cands = [int(np.argmax(y_arr)), int(np.argmin(y_arr))]
            g_seeds: list[tuple[float, float, float, float, float]] = []
            sig_min = max(1e-6, span * 1e-4)
            sig_max = max(1.0, span * 50.0)
            mu_lo = float(u[0]) - span * 0.5
            mu_hi = float(u[-1]) + span * 0.5

            for cs in c_cands:
                for k_pk in k_cands:
                    amp_s = float(y_arr[k_pk] - cs)
                    if abs(amp_s) < 1e-9:
                        amp_s = float(np.ptp(y_arr)) or 1.0
                    mu_s = float(u[k_pk]) if mu_user < 0.0 else max(mu_lo, min(mu_hi, mu_user))
                    sig_est = _est_sigma(k_pk, amp_s, cs)
                    for sig_s in (sig_est, span * 0.08, span * 0.28, span * 0.65):
                        s_cl = max(sig_min, min(sig_max, sig_s))
                        g_fn = np.exp(-0.5 * ((u - mu_s) / s_cl) ** 2)
                        if with_offset:
                            des = np.column_stack((g_fn, np.ones_like(u)))
                            beta, *_ = np.linalg.lstsq(des, y_arr, rcond=None)
                            sse_l = float(np.sum((y_arr - des @ beta) ** 2))
                            g_seeds.append((sse_l, float(beta[0]), mu_s, s_cl, float(beta[1])))
                        else:
                            denom = float(np.dot(g_fn, g_fn))
                            a_l = float(np.dot(g_fn, y_arr) / denom) if denom > 1e-24 else amp_s
                            sse_l = float(np.sum((y_arr - a_l * g_fn) ** 2))
                            g_seeds.append((sse_l, a_l, mu_s, s_cl, 0.0))

            g_seeds.sort(key=lambda x: x[0])
            best_sse, a_v, mu_v, sig_v, c_v = g_seeds[0]
            for _sse0, a_s, mu_s, sig_s, c_s in g_seeds[:4]:
                try:
                    if with_offset:
                        def _g_off(x: np.ndarray, a: float, mu: float, sig: float, c: float) -> np.ndarray:
                            return a * np.exp(-0.5 * ((x - mu) / sig) ** 2) + c

                        popt, _ = curve_fit(
                            _g_off, u, y_arr, p0=[a_s, mu_s, sig_s, c_s],
                            bounds=([-np.inf, mu_lo, sig_min, -np.inf], [np.inf, mu_hi, sig_max, np.inf]),
                            maxfev=8000,
                        )
                        sse_c = float(np.sum((y_arr - _g_off(u, *popt)) ** 2))
                        if sse_c < best_sse:
                            best_sse = sse_c
                            a_v, mu_v, sig_v, c_v = float(popt[0]), float(popt[1]), abs(float(popt[2])), float(popt[3])
                    else:
                        def _g_pure(x: np.ndarray, a: float, mu: float, sig: float) -> np.ndarray:
                            return a * np.exp(-0.5 * ((x - mu) / sig) ** 2)

                        popt, _ = curve_fit(
                            _g_pure, u, y_arr, p0=[a_s, mu_s, sig_s],
                            bounds=([-np.inf, mu_lo, sig_min], [np.inf, mu_hi, sig_max]),
                            maxfev=8000,
                        )
                        sse_c = float(np.sum((y_arr - _g_pure(u, *popt)) ** 2))
                        if sse_c < best_sse:
                            best_sse = sse_c
                            a_v, mu_v, sig_v = float(popt[0]), float(popt[1]), abs(float(popt[2]))
                            c_v = 0.0
                except Exception:  # noqa: BLE001
                    pass

            y_pred = a_v * np.exp(-0.5 * ((u - mu_v) / sig_v) ** 2) + c_v
            y_grid = a_v * np.exp(-0.5 * (((t_grid - eff_ref) - mu_v) / sig_v) ** 2) + c_v
            vm, vc = _var_tokens(eff_ref)
            mu_sign = "-" if mu_v >= 0 else "+"
            c_tail = _signed_term(c_v, "") if with_offset else ""
            expr_math = f"{_fmt_c(a_v)}·exp(-({vm} {mu_sign} {_fmt_c(abs(mu_v))})² / (2·{_fmt_c(sig_v)}²)){c_tail}"
            expr_tau = f"{_fmt_c(a_v)}·exp(-(τ {mu_sign} {_fmt_c(abs(mu_v))})² / (2·{_fmt_c(sig_v)}²)){c_tail}"
            code_expr = f"{_fmt_c(a_v)} * math.exp(-0.5*(({vc} {mu_sign} {_fmt_c(abs(mu_v))})/{_fmt_c(sig_v)})**2){c_tail}"
            fit_params = {"A": a_v, "μ": mu_v, "σ": sig_v}
            if with_offset:
                fit_params["C"] = c_v
            note_parts.append(f"半高全宽 FWHM = {2.35482 * sig_v:.4g} s")

        else:
            return {"ok": False, "error": f"不支持的拟合方式: {method}"}

    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"拟合未收敛或数值异常: {exc}"}

    res = y_arr - y_pred
    ss_res = float(np.sum(res * res))
    ss_tot = float(np.sum((y_arr - np.mean(y_arr)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-24 else (1.0 if ss_res <= 1e-18 else 0.0)
    rmse = float(math.sqrt(ss_res / max(1, n_pts)))
    mae = float(np.mean(np.abs(res)))
    max_err = float(np.max(np.abs(res)))
    if r2 < 0.65 and method in ("gaussian", "exp", "log", "power", "sine"):
        note_parts.append("⚠ R²偏低：当前波形特征可能更适合「阻尼正弦 / 高阶多项式 / 正弦」模型")

    return {
        "ok": True,
        "method": method,
        "method_label": method_label,
        "time_base": time_base,
        "t_ref": float(eff_ref),
        "t_min": t_min,
        "t_max": t_max,
        "n": n_pts,
        "r2": float(r2),
        "rmse": rmse,
        "mae": mae,
        "max_err": max_err,
        "params": fit_params,
        "formula_t": f"y(t) = {expr_math}",
        "formula_tau": f"y(τ) = {expr_tau}  (τ = t {'-' if eff_ref >= 0 else '+'} {abs(eff_ref):.4f})" if abs(eff_ref) > 1e-12 else f"y(t) = {expr_math}",
        "code_expr": code_expr,
        "t_grid": t_grid,
        "y_grid": y_grid,
        "note": " · ".join(note_parts),
    }


def hist_rate(item: WatchItem, display_hz: float | None = None) -> tuple[float, float]:
    """Compute actual capture rate (and fallback/display rate when requested)."""
    ts = item.times_view()
    if len(ts) >= 2 and float(ts[-1]) > float(ts[0]):
        actual = (len(ts) - 1) / float(ts[-1] - ts[0])
    else:
        actual = 0.0
    if display_hz is None:
        return (actual if actual > 0 else 200.0), actual
    disp = min(10000.0, max(1.0, float(display_hz)))
    return (actual if actual > 0 else disp), actual


def export_watch_csv(
    path: str | Path,
    items: list[WatchItem],
    mode: str = "raw",
    precision: int = 9,
    resample_hz: float | None = None,
) -> tuple[int, str]:
    """Export watched variables to CSV losslessly ('raw') or uniformly ('resample')."""
    items = [w for w in items if not w.var.is_struct]
    if not items:
        return 0, "无导出项"

    cols: list[str] = []
    for it in items:
        cols += _csv_columns(it)

    if mode == "resample":
        base = max(items, key=lambda w: w.sample_count)
        ts_base = base.times_view()
        if len(ts_base) < 2:
            mode = "raw"
        else:
            eff_hz, actual_hz = hist_rate(base, resample_hz)
            f = resample_hz if resample_hz is not None and resample_hz > 0 else max(1.0, actual_hz or eff_hz)
            ts0 = float(ts_base[0])
            ts1 = float(ts_base[-1])
            n = int((ts1 - ts0) * f) + 1
            grid_t = ts0 + np.arange(n, dtype=np.float64) / f
            idx_arrays = []
            vs_arrays = []
            for it in items:
                ts_i = it.times_view()
                if len(ts_i) == 0:
                    idx_arrays.append(None)
                    vs_arrays.append(None)
                else:
                    idxs = np.clip(np.searchsorted(ts_i, grid_t, side="right") - 1, 0, len(ts_i) - 1)
                    idx_arrays.append(idxs)
                    vs_arrays.append(it.values_view())
            prec = max(1, min(15, int(precision)))
            t_fmt = "{:.6f}" if f <= 2000.0 else "{:.7f}"
            with open(path, "w", newline="", encoding="utf-8") as fp:
                wr = csv.writer(fp)
                wr.writerow(["Index", "Time"] + cols)
                for k in range(n):
                    row = [k, t_fmt.format(float(grid_t[k]))]
                    for m_i, it in enumerate(items):
                        idxs = idx_arrays[m_i]
                        vs = vs_arrays[m_i]
                        if idxs is None:
                            row += [""] * it.var.count
                        elif vs is None:
                            vals = it.row_values(int(idxs[k]))
                            row += [_csv_num(v, prec) for v in vals]
                        else:
                            r = vs[int(idxs[k])]
                            if it._v_is_int:
                                row += [str(int(v)) for v in r]
                            else:
                                row += [_csv_num(float(v), prec) for v in r]
                    wr.writerow(row)
            return n, f"等间隔 {f:.1f} Hz"

    # Lossless 'raw' export: exact recorded timestamps & full values (plus archived prefix if present)
    prec = max(1, min(15, int(precision)))
    rows_written = 0

    with open(path, "w", newline="", encoding="utf-8") as fp:
        wr = csv.writer(fp)
        wr.writerow(["Index", "Time"] + cols)

        # Archived prefix rows (only when user enabled archive compression & buffer overflowed)
        arch_sources = [it._arch for it in items]
        if any(arch_sources):
            arch_cursors = [0] * len(items)
            arch_lens = [len(a) for a in arch_sources]
            last_arch: list[list[str]] = [[""] * it.var.count for it in items]
            while True:
                t_min = None
                for i, cur in enumerate(arch_cursors):
                    if cur < arch_lens[i]:
                        t_val = float(arch_sources[i][cur][0])
                        if t_min is None or t_val < t_min:
                            t_min = t_val
                if t_min is None:
                    break
                for i, cur in enumerate(arch_cursors):
                    while arch_cursors[i] < arch_lens[i] and float(arch_sources[i][arch_cursors[i]][0]) <= t_min + 1e-9:
                        yl = float(arch_sources[i][arch_cursors[i]][3])
                        if items[i].var.count == 1:
                            last_arch[i] = [_csv_num(yl, prec)]
                        else:
                            last_arch[i] = [_csv_num(yl, prec)] + [""] * (items[i].var.count - 1)
                        arch_cursors[i] += 1
                row = [rows_written, f"{t_min:.6f}"]
                for cell in last_arch:
                    row += cell
                wr.writerow(row)
                rows_written += 1

        # Exact unarchived samples
        ts_list = [it.times_view() for it in items]
        vs_list = [it.values_view() for it in items]
        ns = [len(ts) for ts in ts_list]
        if not any(ns):
            return rows_written, "原始无损"

        # Detect sub-millisecond capture so timestamp formatting keeps full resolution
        max_dt_prec = "{:.6f}"
        for ts in ts_list:
            if len(ts) >= 2:
                span = float(ts[-1] - ts[0])
                if span > 0 and (len(ts) - 1) / span > 1500.0:
                    max_dt_prec = "{:.7f}"
                    break

        if len(items) == 1:
            ts0 = ts_list[0]
            vs0 = vs_list[0]
            it0 = items[0]
            n0 = ns[0]
            is_int0 = it0._v_is_int
            for k in range(n0):
                t_val = float(ts0[k])
                if vs0 is not None:
                    r = vs0[k]
                    val_cells = [str(int(v)) for v in r] if is_int0 else [_csv_num(float(v), prec) for v in r]
                else:
                    val_cells = [_csv_num(v, prec) for v in it0.row_values(k)]
                wr.writerow([rows_written, max_dt_prec.format(t_val)] + val_cells)
                rows_written += 1
        else:
            cursors = [0] * len(items)
            last_cells: list[list[str]] = [[""] * it.var.count for it in items]
            while True:
                t_min = None
                for i in range(len(items)):
                    c = cursors[i]
                    if c < ns[i]:
                        tv = float(ts_list[i][c])
                        if t_min is None or tv < t_min:
                            t_min = tv
                if t_min is None:
                    break
                for i, it in enumerate(items):
                    c = cursors[i]
                    ts_i = ts_list[i]
                    while c < ns[i] and float(ts_i[c]) <= t_min + 1e-9:
                        vs_i = vs_list[i]
                        if vs_i is not None:
                            r = vs_i[c]
                            last_cells[i] = (
                                [str(int(v)) for v in r] if it._v_is_int else [_csv_num(float(v), prec) for v in r]
                            )
                        else:
                            last_cells[i] = [_csv_num(v, prec) for v in it.row_values(c)]
                        c += 1
                    cursors[i] = c
                row = [rows_written, max_dt_prec.format(t_min)]
                for cells in last_cells:
                    row += cells
                wr.writerow(row)
                rows_written += 1

    return rows_written, "原始无损"


_CSV_TIME_RE = re.compile(r"^(?:time|timestamp|t|时间)\s*[\(\[]?(ms|us|s)?[\)\]]?$")
_CSV_VEC_RE = re.compile(r"^(.+?)\[(\d+)\]$")
_CSV_INT_RE = re.compile(r"^-?\d+$")
_CSV_ENUM_RE = re.compile(r"^.+?\((-?(?:0x[0-9a-fA-F]+|0b[01]+|\d+))\)$")


def _read_csv_text_lines(path: Path) -> list[str]:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return path.read_text(encoding=enc).splitlines()
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def _detect_csv_delimiter(sample_line: str) -> str:
    for delim in ("\t", ";", ","):
        if delim in sample_line and (delim != "," or "," in sample_line):
            if delim == "\t" and sample_line.count("\t") >= sample_line.count(","):
                return "\t"
            if delim == ";" and "," not in sample_line:
                return ";"
    return ","


def _classify_csv_time_col(name: str) -> float | None:
    low = (name or "").strip().lower()
    if not low:
        return None
    if low in ("time_ms", "timestamp_ms", "ms"):
        return 1e-3
    if low in ("time_us", "timestamp_us", "us"):
        return 1e-6
    if low in ("time_s", "timestamp", "time", "t", "时间"):
        return 1.0
    m = _CSV_TIME_RE.fullmatch(low)
    if not m:
        return None
    unit = m.group(1) or "s"
    if unit == "ms":
        return 1e-3
    if unit == "us":
        return 1e-6
    return 1.0


def _is_csv_index_col(name: str) -> bool:
    return (name or "").strip().lower() in ("index", "idx", "#", "sample", "样本")


def _parse_csv_cell(text: str) -> tuple[float | int, bool] | None:
    s = (text or "").strip()
    if not s or s.lower() in ("nan", "na", "null", "none", "--", "inf", "-inf"):
        return None
    sl = s.lower()
    if sl.startswith(("0x", "-0x")):
        try:
            return int(s, 16), True
        except ValueError:
            return None
    if sl.startswith(("0b", "-0b")):
        try:
            return int(s, 2), True
        except ValueError:
            return None
    if _CSV_INT_RE.fullmatch(s):
        try:
            return int(s, 10), True
        except ValueError:
            return None
    em = _CSV_ENUM_RE.fullmatch(s)
    if em:
        inner = em.group(1)
        try:
            return int(inner, 0), True
        except ValueError:
            pass
    try:
        fv = float(s)
        if math.isfinite(fv):
            return fv, False
    except ValueError:
        pass
    return None


def _pick_scalar_int_dtype(vals: Sequence[int]) -> str:
    lo = min(vals)
    hi = max(vals)
    if 0 <= lo and hi <= 0xFFFF_FFFF:
        return "u32"
    if -0x8000_0000 <= lo and hi <= 0x7FFF_FFFF:
        return "i32"
    return "i64"


def import_watch_csv(
    path: str | Path,
    palette: Sequence[str] = PALETTE,
    maxlen: int | None = None,
) -> tuple[list[WatchItem], dict]:
    """Import recorded CSV/TSV samples into offline ``WatchItem`` channels for replay & analysis."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"未找到 CSV 文件: {p}")
    lines = _read_csv_text_lines(p)
    content_lines = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith(("#", "//"))]
    if not content_lines:
        raise ValueError("CSV 文件为空或缺少有效表头")

    delim = _detect_csv_delimiter(content_lines[0])
    rows = list(csv.reader(content_lines, delimiter=delim))
    headers = [h.strip() for h in rows[0]]
    if not any(headers):
        raise ValueError("CSV 表头为空")

    time_col: int | None = None
    time_scale = 1.0
    idx_col: int | None = None
    data_cols: list[tuple[int, str]] = []
    for ci, h in enumerate(headers):
        if not h:
            continue
        ts_scale = _classify_csv_time_col(h) if time_col is None else None
        if ts_scale is not None:
            time_col = ci
            time_scale = ts_scale
            continue
        if idx_col is None and _is_csv_index_col(h):
            idx_col = ci
            continue
        data_cols.append((ci, h))

    if not data_cols:
        raise ValueError("CSV 中未找到可导入的数据列")

    # Group contiguous name[0..k-1] columns back into vector WatchItems for 3D Pose & XY replay
    vec_candidates: dict[str, dict[int, int]] = {}
    for ci, name in data_cols:
        m = _CSV_VEC_RE.fullmatch(name)
        if m:
            vec_candidates.setdefault(m.group(1), {})[int(m.group(2))] = ci

    grouped_bases: set[str] = set()
    for base, idx_map in vec_candidates.items():
        if len(idx_map) >= 2 and all(k in idx_map for k in range(len(idx_map))):
            grouped_bases.add(base)

    logical_specs: list[tuple[str, list[int]]] = []
    emitted_bases: set[str] = set()
    for ci, name in data_cols:
        m = _CSV_VEC_RE.fullmatch(name)
        if m and m.group(1) in grouped_bases:
            base = m.group(1)
            if base not in emitted_bases:
                emitted_bases.add(base)
                idx_map = vec_candidates[base]
                logical_specs.append((base, [idx_map[k] for k in range(len(idx_map))]))
        else:
            logical_specs.append((name, [ci]))

    # Parse timestamps and numeric cells
    raw_times: list[float] = []
    parsed_rows: list[list[str]] = []
    last_t = 0.0
    t_epoch_bias: float | None = None
    time_source = (
        f"{headers[time_col]} 列"
        if time_col is not None
        else ("Index 合成时基 (100 Hz)" if idx_col is not None else "行序合成时基 (100 Hz)")
    )

    for row_num, raw_r in enumerate(rows[1:]):
        if not raw_r or not any(cell.strip() for cell in raw_r):
            continue
        if time_col is not None:
            t_cell = raw_r[time_col] if time_col < len(raw_r) else ""
            parsed_t = _parse_csv_cell(t_cell)
            if parsed_t is None:
                continue
            tv = float(parsed_t[0]) * time_scale
            if t_epoch_bias is None:
                t_epoch_bias = tv if abs(tv) >= 1_000_000.0 else 0.0
            tv -= t_epoch_bias
        elif idx_col is not None and idx_col < len(raw_r):
            parsed_idx = _parse_csv_cell(raw_r[idx_col])
            tv = (float(parsed_idx[0]) * 0.01) if parsed_idx is not None else (len(parsed_rows) * 0.01)
        else:
            tv = len(parsed_rows) * 0.01

        if raw_times and tv < last_t:
            tv = last_t
        last_t = tv
        raw_times.append(tv)
        parsed_rows.append(raw_r)

    if not parsed_rows:
        raise ValueError("CSV 文件中无有效数据行")

    col_palette = list(palette) or PALETTE
    items: list[WatchItem] = []
    for var_name, col_indices in logical_specs:
        count = len(col_indices)
        if count == 1:
            ci = col_indices[0]
            samples_t: list[float] = []
            samples_v: list[float | int] = []
            all_int = True
            for tv, raw_r in zip(raw_times, parsed_rows):
                if ci >= len(raw_r):
                    continue
                parsed = _parse_csv_cell(raw_r[ci])
                if parsed is None:
                    continue
                val, is_i = parsed
                samples_t.append(tv)
                samples_v.append(val)
                if not is_i:
                    all_int = False
            if not samples_v:
                continue
            dtype = _pick_scalar_int_dtype([int(x) for x in samples_v]) if all_int else "f64"
            esize = _SIZES[dtype]
            var = Var(var_name, 0, esize, dtype, 1)
            item = WatchItem(
                var=var,
                color=col_palette[len(items) % len(col_palette)],
                maxlen=maxlen,
                _offline=True,
            )
            for tv, val in zip(samples_t, samples_v):
                item.append_sample(tv, [int(val) if all_int else float(val)], b"")
        else:
            samples_t = []
            samples_vec: list[list[float]] = []
            last_comp: list[float | None] = [None] * count
            for tv, raw_r in zip(raw_times, parsed_rows):
                row_parsed: list[float | None] = []
                any_hit = False
                for j, ci in enumerate(col_indices):
                    cell = raw_r[ci] if ci < len(raw_r) else ""
                    parsed = _parse_csv_cell(cell)
                    if parsed is not None:
                        v = float(parsed[0])
                        last_comp[j] = v
                        row_parsed.append(v)
                        any_hit = True
                    else:
                        row_parsed.append(last_comp[j])
                if not any_hit or any(v is None for v in row_parsed):
                    continue
                samples_t.append(tv)
                samples_vec.append([float(v) for v in row_parsed])
            if not samples_vec:
                continue
            var = Var(var_name, 0, _SIZES["f64"] * count, "f64", count)
            item = WatchItem(
                var=var,
                color=col_palette[len(items) % len(col_palette)],
                maxlen=maxlen,
                _offline=True,
            )
            for tv, vec in zip(samples_t, samples_vec):
                item.append_sample(tv, vec, b"")

        if item.last_vals:
            try:
                item.last_raw = pack_value(item.var, item.last_vals)
            except Exception:  # noqa: BLE001
                item.last_raw = b""
        items.append(item)

    if not items:
        raise ValueError("CSV 文件中未解析出有效数值列")

    bounds = watch_time_bounds(items)
    t_min, t_max = bounds if bounds is not None else (0.0, 0.0)
    duration = max(0.0, t_max - t_min)
    est_hz = ((len(parsed_rows) - 1) / duration) if (len(parsed_rows) >= 2 and duration > 1e-9) else 0.0
    meta = {
        "rows": len(parsed_rows),
        "vars": len(items),
        "t_min": float(t_min),
        "t_max": float(t_max),
        "duration": float(duration),
        "est_hz": float(est_hz),
        "time_source": time_source,
    }
    return items, meta


# ------------------------------------------------------------------ DWARF refine & .livedebug profiles
PROJECT_FILE_EXT = ".livedebug"


def refine_vars_with_dwarf(symbols: list[Var], d: dict) -> tuple[int, int, int, int, int]:
    """Refine symbol Var layouts/dtypes/enums in-place using parsed DWARF type map."""
    if not d:
        return 0, 0, 0, 0, 0
    by_name = {v.name: v for v in symbols}
    n_struct = n_arr = n_ptr = n_enum = n_refine = 0
    for name, node in d.items():
        var = by_name.get(name)
        if var is None:
            continue
        if node.kind in ("struct", "union"):
            var.is_struct = True
            var.is_ptr = False
            var.enum_map = None
            var.layout = node
            var.dtype = "u8"
            var.count = max(1, node.size)
            n_struct += 1
        elif node.kind == "ptr":
            var.is_ptr = True
            var.is_struct = False
            var.enum_map = None
            var.layout = node
            var.dtype = node.dtype or "u32"
            var.count = 1
            n_ptr += 1
        elif node.kind == "enum":
            var.is_ptr = False
            var.is_struct = False
            var.enum_map = dict(node.enum_map) if node.enum_map else None
            var.layout = node
            var.dtype = node.dtype or "i32"
            var.count = max(1, var.size // max(1, node.size or 4))
            n_enum += 1
        elif node.kind == "array" and node.elem is not None:
            var.is_ptr = False
            var.layout = node
            if node.elem.kind in ("base", "enum", "ptr"):
                var.dtype = node.elem.dtype or "u32"
                var.count = node.count
                var.is_struct = False
                var.enum_map = dict(node.elem.enum_map) if node.elem.enum_map else None
            else:
                var.dtype = "u8"
                var.count = node.count
                var.enum_map = None
            n_arr += 1
        elif node.kind == "base" and var.dtype != node.dtype:
            var.is_ptr = False
            var.enum_map = None
            var.dtype = node.dtype
            var.count = max(1, var.size // max(1, node.size or 1))
            var.layout = None
            n_refine += 1
    return n_struct, n_arr, n_ptr, n_enum, n_refine


def encode_project_path(path: str, base_dir: Path) -> str:
    """Store paths inside or near ``base_dir`` portably as POSIX relative paths."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        target = Path(raw).expanduser().resolve()
        base = base_dir.expanduser().resolve()
        rel = os.path.relpath(str(target), str(base))
        posix_rel = Path(rel).as_posix()
        # Keep short relative paths (up to 3 levels up) for repo portability; far-away system files stay absolute.
        up_count = sum(1 for part in Path(posix_rel).parts if part == "..")
        return posix_rel if up_count <= 3 else str(target)
    except Exception:  # noqa: BLE001
        return raw


def resolve_project_path(raw: str, base_dir: Path) -> str:
    """Resolve a project-stored path (relative to ``base_dir`` or absolute)."""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    p = Path(txt).expanduser()
    if p.is_absolute():
        return str(p)
    try:
        return str((base_dir.expanduser().resolve() / p).resolve())
    except Exception:  # noqa: BLE001
        return str(base_dir / p)


def _transform_project_paths(snapshot: dict, base_dir: Path, *, encode: bool) -> dict:
    """Clone project snapshot converting ELF / SVD / 3D mesh paths relative or absolute."""
    fn = encode_project_path if encode else resolve_project_path
    out = json.loads(json.dumps(snapshot, ensure_ascii=False))
    tgt = out.get("target")
    if isinstance(tgt, dict) and tgt.get("elf"):
        tgt["elf"] = fn(str(tgt["elf"]), base_dir)
    wins = out.get("windows")
    if isinstance(wins, list):
        for w in wins:
            if not isinstance(w, dict):
                continue
            st = w.get("state")
            if not isinstance(st, dict):
                continue
            if w.get("kind") == "svd" and st.get("svd_path"):
                st["svd_path"] = fn(str(st["svd_path"]), base_dir)
            if w.get("kind") == "pose" and isinstance(st.get("pose_objects"), list):
                for obj in st["pose_objects"]:
                    if isinstance(obj, dict) and obj.get("file"):
                        obj["file"] = fn(str(obj["file"]), base_dir)
    return out


def save_project_file(path: str | Path, snapshot: dict) -> Path:
    """Serialize a multi-project profile snapshot into a portable ``.livedebug`` JSON file."""
    p = Path(path)
    if p.suffix.lower() != PROJECT_FILE_EXT:
        p = p.with_suffix(PROJECT_FILE_EXT)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = _transform_project_paths(snapshot, p.parent, encode=True)
    payload["format"] = "live-debug-project"
    payload["version"] = 1
    payload["name"] = str(payload.get("name") or p.stem)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def load_project_file(path: str | Path) -> dict:
    """Load and validate a ``.livedebug`` project file and resolve portable paths."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"工程文件不存在: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or (
        data.get("format") not in ("live-debug-project", None)
        and "target" not in data
    ):
        raise ValueError(f"无效的 .livedebug 工程文件格式: {p.name}")
    if "target" not in data and "windows" not in data and "watch" not in data:
        raise ValueError(f"工程文件缺少必要字段: {p.name}")
    resolved = _transform_project_paths(data, p.parent, encode=False)
    resolved.setdefault("name", p.stem)
    return resolved
