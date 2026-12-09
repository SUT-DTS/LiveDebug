"""PySide6 full-screen Material Design 3 Canvas-First main window for live-debug."""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import struct
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
)
import numpy as np
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QKeySequence,
    QShortcut,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from dataclasses import replace
from .backend import (
    Backend,
    JLinkBackend,
    MockBackend,
    ReadRegion,
    Var,
    apply_bitfield_write,
    coalesce_read_regions,
    format_values,
    format_var_values,
    is_valid_pointer_addr,
    pack_value,
    parse_formatted_value,
    resolve_pointer_var_addr,
    unpack_value,
)
from .core import (
    DARK_THEME,
    HIST_LIMIT_MAX,
    HIST_LIMIT_MIN,
    LIGHT_THEME,
    PALETTE,
    PollPacer,
    WatchItem,
    build_initial_config,
    export_watch_csv,
    import_watch_csv,
    load_project_file,
    refine_vars_with_dwarf,
    resolve_var,
    save_config,
    save_project_file,
    values_at,
    watch_time_bounds,
)
from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
    add_themed_submenu,
    apply_qt_palette,
    ask_open_file,
    ask_save_file,
    build_qss,
    ensure_popup_filter,
    hex_to_rgba,
    invalidate_backdrop_caches,
    make_pause_icon,
    make_play_icon,
    make_step_icon,
    make_themed_menu,
    mono_font,
    repolish_widget_tree,
    show_message_box,
    style_menu,
)
from .elfsyms import infer_dtype, list_symbols, load_dwarf_types
from .fault import FaultReport, analyze_fault_snapshot
from .probes import (
    PROBE_ORDER,
    create_probe_backend,
    normalize_probe_id,
    probe_display_name,
)
from .qt_dialogs import (
    FaultDiagnosisDialog,
    HistoryDialog,
    SettingsDialog,
    SymbolPaletteDialog,
    TargetPopover,
    UpdateDialog,
)
from .qt_hud import HudWatchOverlay
from .qt_mem_svd import MemoryHexView, SvdPeripheralView
from .qt_plots import FFTView, XYPlotView
from .qt_pose import PoseView
from .qt_rtt import RttTerminalView
from .qt_wave import WaveView
from .qt_workspace import SNAP_ZONES, WorkspaceStage, WorkspaceSubWindow
from .updater import UpdateInfo, apply_update, check_for_updates, restart_application


class LiveDebugMainWindow(QWidget):
    """Full-screen Material Design 3 HUD debugger window."""

    def __init__(self, elf_path: str = "", device: str = "STM32F407IG",
                 theme_override: str = "", project_path: str = "",
                 probe: str = "", probe_target: str = "") -> None:
        super().__init__()
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self._closing = False
        fams = set(QFontDatabase.families())
        self.cfg = build_initial_config(fams)
        if theme_override in ("dark", "light"):
            self.cfg["theme"] = theme_override
            self.cfg.update(DARK_THEME if theme_override == "dark" else LIGHT_THEME)

        self.elf_path = elf_path
        self.device_name = device
        self.speed_khz = int(self.cfg.get("default_speed_khz", 4000))
        self.poll_ms = float(self.cfg.get("default_poll_ms", 4.0))
        self.probe_type = normalize_probe_id(
            probe or self.cfg.get("default_probe", "jlink"),
            mock=False,
        )
        self.probe_target = str(
            probe_target or self.cfg.get("default_probe_target", "") or ""
        ).strip()
        self.mock_mode = (self.probe_type == "mock")
        self.project_path: str = ""
        self.project_name: str = ""

        self.backend: Backend | None = None
        self.symbols: list[Var] = []
        self.watch: list[WatchItem] = []
        self._child_vars: dict[str, Var] = {}
        self._state_lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._running = False
        self._paused = False
        self._pause_t0: float | None = None
        self._pause_epoch = 0
        self._pose_var_cache: dict[str, list] = {}
        self._child_last_vals: dict[str, list] = {}
        self._thread: threading.Thread | None = None
        self._run_id = 0
        self._stop_event: threading.Event | None = None
        self._t0 = 0.0
        self._poll_val = max(0.1, float(self.poll_ms))
        self._acq_mode = ""
        self._skip_count = 0
        self._skip_warned = False
        self._last_sample_t = 0.0
        self._rtt_stream_t_offset: float | None = None
        self._color_idx = 0
        self._status_text = "就绪"
        self._fps_last = 0
        self._smp_last = 0
        self._smp_t0 = time.monotonic()
        self._smp_n = 0
        self._last_hud_upd = 0.0
        self._last_wave_draw = 0.0
        self._last_pose_draw = 0.0
        self._last_aux_draw = 0.0
        self._wave_dirty = False
        self._pose_dirty = False
        self._aux_dirty = False
        self._log_visible = False
        self._log_unread_warn = False
        self._win_seq = {"wave": 0, "pose": 0, "xy": 0, "fft": 0, "svd": 0, "mem": 0, "rtt": 0}
        self._taskbar_btns: dict[str, QPushButton] = {}

        self._log_anim: QVariantAnimation | None = None

        self._replay_active = False
        self._replay_t: float | None = None
        self._replay_playing = False
        self._replay_speed = 1.0
        self._replay_last_wall = 0.0
        self._replay_timer = QTimer(self)
        self._replay_timer.setInterval(16)
        self._replay_timer.timeout.connect(self._on_replay_timer)

        self._dwarf_result: dict = {}
        self._dwarf_done = threading.Event()
        self._dwarf_applied = False
        self._dwarf_target_elf: str = ""
        self._dwarf_timer = QTimer(self)
        self._dwarf_timer.timeout.connect(self._check_dwarf)

        # ELF file auto-watch & debounced background hot-reload
        self._elf_stat: tuple[int, int] | None = None
        self._elf_pending_stat: tuple[int, int] | None = None
        self._elf_loading_stat: tuple[int, int] | None = None
        self._elf_watch_absent: bool = False
        self._elf_debounce_ms: int = 240
        self._elf_reload_seq: int = 0
        self._elf_reload_result: tuple | None = None
        self._elf_reload_retries: int = 0
        self._elf_watch_timer = QTimer(self)
        self._elf_watch_timer.setInterval(600)
        self._elf_watch_timer.timeout.connect(self._poll_elf_watch)
        self._elf_debounce_timer = QTimer(self)
        self._elf_debounce_timer.setSingleShot(True)
        self._elf_debounce_timer.timeout.connect(self._on_elf_debounce)
        self._elf_reload_timer = QTimer(self)
        self._elf_reload_timer.setInterval(60)
        self._elf_reload_timer.timeout.connect(self._poll_elf_reload)

        self._drain_timer = QTimer(self)
        self._drain_timer.setTimerType(Qt.PreciseTimer)
        self._drain_timer.timeout.connect(self._drain_queue)

        self._palette_dlg: SymbolPaletteDialog | None = None
        self._picker_dlg: SymbolPaletteDialog | None = None
        self._hist_dlg: HistoryDialog | None = None
        self._settings_dlg: SettingsDialog | None = None
        self._update_dlg: UpdateDialog | None = None
        self._fault_dlg: FaultDiagnosisDialog | None = None

        self._update_checker = check_for_updates
        self._update_applier = apply_update
        self._update_restarter = self._restart_after_update
        self._upd_checking = False
        self._upd_result: tuple[UpdateInfo, bool] | None = None
        self._upd_timer = QTimer(self)
        self._upd_timer.setInterval(60)
        self._upd_timer.timeout.connect(self._poll_update_check)

        self.setObjectName("root")
        self.setWindowTitle(f"LIVE DEBUG v{__version__}")
        app_icon = _resolve_app_icon()
        if app_icon is not None:
            self.setWindowIcon(app_icon)
        self.resize(1380, 840)
        self.setMinimumSize(960, 600)

        ensure_popup_filter(QApplication.instance(), self.cfg)
        self._build_ui()
        self._apply_cfg()
        self._bind_shortcuts()

        if project_path:
            self.open_project_path(project_path)
        elif self.elf_path:
            self._record_elf_stat()
            if Path(self.elf_path).is_file():
                self._refresh_offline_symbols_for_target(start_dwarf=True)
        self._elf_watch_timer.start()

        self._startup_upd_timer = QTimer(self)
        self._startup_upd_timer.setSingleShot(True)
        self._startup_upd_timer.setInterval(850)
        self._startup_upd_timer.timeout.connect(self._auto_start_update_check)
        if (
            bool(self.cfg.get("auto_check_update", True))
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
            and not os.environ.get("LIVE_DEBUG_DISABLE_AUTO_UPDATE")
        ):
            self._startup_upd_timer.start()

    # ------------------------------------------------------------------ UI setup
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 1. M3 Top App Bar (54px)
        topbar = QFrame()
        topbar.setObjectName("topbar")
        topbar.setFixedHeight(54)
        tl = QHBoxLayout(topbar)
        tl.setContentsMargins(18, 0, 16, 0)
        tl.setSpacing(10)

        brand = QLabel("LIVE DEBUG")
        brand.setObjectName("brand")
        tl.addWidget(brand)

        self.target_btn = QPushButton()
        self.target_btn.setObjectName("pill")
        self.target_btn.setCursor(Qt.PointingHandCursor)
        self.target_btn.clicked.connect(self._open_target_popover)
        tl.addWidget(self.target_btn)

        self.taskbar_wrap = QFrame()
        self.taskbar_wrap.setObjectName("segWrap")
        self.taskbar_wrap.setFixedHeight(34)
        self.taskbar_lay = QHBoxLayout(self.taskbar_wrap)
        self.taskbar_lay.setContentsMargins(3, 3, 3, 3)
        self.taskbar_lay.setSpacing(2)

        self.add_win_btn = QPushButton("+")
        self.add_win_btn.setObjectName("tonalFab")
        self.add_win_btn.setFocusPolicy(Qt.NoFocus)
        self.add_win_btn.setFixedSize(30, 30)
        self.add_win_btn.setStyleSheet("padding: 0px; font-size: 13pt; font-weight: 700; border-radius: 15px;")
        self.add_win_btn.setCursor(Qt.PointingHandCursor)
        self.add_win_btn.setToolTip("新建组件窗口 (波形 / 3D 姿态 / XY 相图 / FFT 频谱)")
        self.add_win_btn.clicked.connect(self._open_add_component_menu)

        tl.addSpacing(8)
        tl.addWidget(self.taskbar_wrap)
        tl.addWidget(self.add_win_btn)
        tl.addStretch(1)

        self.conn_btn = QPushButton("连接 ▾")
        self.conn_btn.setObjectName("primary")
        self.conn_btn.setFocusPolicy(Qt.NoFocus)
        self.conn_btn.setCursor(Qt.PointingHandCursor)
        self.conn_menu = make_themed_menu(self, self.cfg)
        self.conn_menu.addAction("Download & Reset", lambda: self._toggle_connect("download"))
        self.conn_menu.addAction("Attach", lambda: self._toggle_connect("attach"))
        self.conn_btn.clicked.connect(self._on_conn_click)
        tl.addWidget(self.conn_btn)

        self.start_btn = QPushButton("▶ 运行")
        self.start_btn.setObjectName("primary")
        self.start_btn.setFocusPolicy(Qt.NoFocus)
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._start_polling)
        tl.addWidget(self.start_btn)

        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setFocusPolicy(Qt.NoFocus)
        self.pause_btn.setToolTip("暂停/恢复 MCU 内核运行 (Space，如同 STM32CubeIDE Suspend)")
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self._toggle_pause)
        self._sync_pause_btn()
        tl.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("■ 停止")
        self.stop_btn.setFocusPolicy(Qt.NoFocus)
        self.stop_btn.setToolTip("停止采集（保持探针连接，重新运行将清零窗口；有采样数据时自动弹出回放栏）")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_polling)
        tl.addWidget(self.stop_btn)

        self.reset_btn = QPushButton("复位 ▾")
        self.reset_btn.setFocusPolicy(Qt.NoFocus)
        self.reset_btn.setToolTip("单发 MCU 复位（支持 Reset & Run / Reset & Halt）")
        self.reset_btn.setEnabled(False)
        self.reset_menu = make_themed_menu(self, self.cfg)
        self.reset_menu.addAction("Reset & Run（复位并运行）", lambda: self.reset_mcu(halt=False))
        self.reset_menu.addAction("Reset & Halt（复位并停在入口）", lambda: self.reset_mcu(halt=True))
        self.reset_btn.clicked.connect(self._on_reset_click)
        tl.addWidget(self.reset_btn)

        self.diag_btn = QPushButton("故障诊断")
        self.diag_btn.setFocusPolicy(Qt.NoFocus)
        self.diag_btn.setToolTip("HardFault 一键诊断（读取 CFSR/HFSR/MMFAR/BFAR 与异常栈帧并定位 ELF 源码）")
        self.diag_btn.setEnabled(False)
        self.diag_btn.clicked.connect(self._open_fault_diagnosis)
        tl.addWidget(self.diag_btn)

        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setObjectName("ghost")
        self.settings_btn.setFixedWidth(34)
        self.settings_btn.setToolTip("设置")
        self.settings_btn.clicked.connect(self._open_settings)
        tl.addWidget(self.settings_btn)
        outer.addWidget(topbar)

        # 2. Desktop multi-window stage + always-on-top floating HUD variable capsule
        self.stage = WorkspaceStage(lambda: self.cfg)
        self.stage.windows_changed.connect(self._on_workspace_changed)
        self.hud = HudWatchOverlay(
            parent=self.stage,
            get_cfg=lambda: self.cfg,
            on_write=self._write_var_value,
            on_color=self._set_watch_color,
            on_remove=self._remove_watch,
            on_toggle_vis=self._toggle_watch_vis,
            on_bind_pose=self._bind_pose_var,
            on_children_changed=self._on_hud_children,
            on_toggle_sub_obs=self._toggle_sub_watch,
            on_reorder=self._reorder_watch,
            on_set_subplot=self._set_watch_subplot,
            on_toggle_norm=self._toggle_watch_norm,
            on_extra_menu=self._populate_hud_extra_menu,
            on_set_format=self._set_watch_format,
        )
        self.stage.hud = self.hud
        self.hud.open_palette_requested.connect(self._open_symbol_palette)
        self.hud.clear_plots_requested.connect(self._clear_plots)
        self.hud.open_history_requested.connect(self._open_history)
        self.hud.import_csv_requested.connect(self._import_csv)
        self.hud.export_csv_requested.connect(self._export_csv)
        outer.addWidget(self.stage, 1)

        # 2.5 Time Machine (#18 Wave <-> 3D bidirectional timeline replay bar)
        self.tm_bar = self._build_time_machine_bar()
        self.tm_bar.setVisible(False)
        outer.addWidget(self.tm_bar)

        # 3. Animated collapsible bottom log drawer
        self.log_drawer = QFrame()
        self.log_drawer.setObjectName("drawer")
        self.log_drawer.setMinimumHeight(0)
        self.log_drawer.setMaximumHeight(0)
        self.log_drawer.setVisible(False)
        dl = QVBoxLayout(self.log_drawer)
        dl.setContentsMargins(12, 6, 12, 6)
        dl.setSpacing(4)
        dh = QHBoxLayout()
        dlbl = QLabel("日志")
        dlbl.setObjectName("muted")
        dh.addWidget(dlbl)
        dh.addStretch(1)
        clr_log = QPushButton("清空")
        clr_log.setObjectName("ghost")
        clr_log.clicked.connect(lambda: self.log_edit.clear())
        cls_log = QPushButton("收起")
        cls_log.setObjectName("ghost")
        cls_log.clicked.connect(self._toggle_log_drawer)
        dh.addWidget(clr_log)
        dh.addWidget(cls_log)
        dl.addLayout(dh)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setObjectName("logBox")
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(1500)
        dl.addWidget(self.log_edit, 1)
        outer.addWidget(self.log_drawer)

        # 4. Minimal bottom status bar
        sb = QFrame()
        sb.setObjectName("statusbar")
        sb.setFixedHeight(26)
        sbl = QHBoxLayout(sb)
        sbl.setContentsMargins(14, 0, 12, 0)
        sbl.setSpacing(8)
        self.sb_dot = QLabel("●")
        self.sb_status = QLabel("就绪")
        self.sb_metrics = QLabel("")
        self.sb_metrics.setObjectName("muted")
        self.sb_metrics.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.sb_metrics.setMinimumWidth(260)
        self.sb_log_btn = QPushButton("日志 ▴")
        self.sb_log_btn.setObjectName("ghost")
        self.sb_log_btn.clicked.connect(self._toggle_log_drawer)
        sbl.addWidget(self.sb_dot)
        sbl.addWidget(self.sb_status)
        sbl.addStretch(1)
        sbl.addWidget(self.sb_metrics)
        sbl.addWidget(self.sb_log_btn)
        outer.addWidget(sb)

        self._init_workspace_windows()
        self._refresh_target_pill()
        self._update_status_bar()

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self._open_symbol_palette)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._toggle_log_drawer)
        QShortcut(QKeySequence("Space"), self, activated=self._shortcut_pause)

    def _shortcut_pause(self) -> None:
        if self._running or (self.backend is not None and self.backend.connected):
            self._toggle_pause()

    @property
    def wave_view(self) -> WaveView | None:
        aw = self.stage.active_window()
        if aw is not None and isinstance(aw.content, WaveView):
            return aw.content
        for sw in self.stage.windows:
            if isinstance(sw.content, WaveView):
                return sw.content
        return None

    @property
    def pose_view(self) -> PoseView | None:
        aw = self.stage.active_window()
        if aw is not None and isinstance(aw.content, PoseView):
            return aw.content
        for sw in self.stage.windows:
            if isinstance(sw.content, PoseView):
                return sw.content
        return None

    def _all_views(self, cls):
        return [sw.content for sw in self.stage.windows if isinstance(sw.content, cls)]

    def _all_subwindows(self, cls) -> list[WorkspaceSubWindow]:
        return [sw for sw in self.stage.windows if isinstance(sw.content, cls)]

    def _all_symbol_names(self) -> list[str]:
        names = {v.name for v in self.symbols}
        names.update(w.var.name for w in self.watch)
        names.update(self._child_vars.keys())
        return sorted(names)

    def _picker_symbols(self) -> list[Var]:
        by_name = {v.name: v for v in self.symbols}
        for w in self.watch:
            if w.var.name not in by_name:
                by_name[w.var.name] = w.var
        return list(by_name.values())

    def _restore_window_list(self, records: list[dict], animate: bool = False) -> None:
        active_id = None
        for rec in records[:16]:
            if not isinstance(rec, dict):
                continue
            kind = str(rec.get("kind", ""))
            if kind not in ("wave", "pose", "xy", "fft", "svd", "mem", "rtt"):
                continue
            fr = rec.get("float_rect")
            rect = QRectF(*fr).toRect() if isinstance(fr, list) and len(fr) == 4 else None
            sw = self._spawn_component(
                kind,
                snap_zone=rec.get("snap_zone"),
                float_rect=rect,
                minimized=bool(rec.get("minimized", False)),
                win_id=rec.get("win_id"),
                short_tag=rec.get("short_tag"),
                title=rec.get("title"),
                state=rec.get("state") if isinstance(rec.get("state"), dict) else {},
                focus=False,
                animate=animate,
            )
            if rec.get("active"):
                active_id = sw.win_id
        if active_id:
            self.stage.focus_window(active_id)
        elif self.stage.windows:
            self.stage.focus_window(self.stage.windows[-1].win_id)
        else:
            self._spawn_component("wave", snap_zone="full", focus=True, animate=False)

    def _init_workspace_windows(self) -> None:
        # Always launch with a clean default workspace & empty watch state (no cross-run leftovers).
        self.cfg["workspace_windows"] = []
        self.cfg["active_preset"] = ""
        self._win_seq = {"wave": 0, "pose": 0, "xy": 0, "fft": 0, "svd": 0, "mem": 0, "rtt": 0}
        self._spawn_component("wave", snap_zone="full", focus=True, animate=False)
        self._rebuild_taskbar()
        self._sync_hud_and_views()

    def _next_win_tag_title(self, kind: str) -> tuple[str, str, str]:
        prefix_map = {"wave": "波", "pose": "3D", "xy": "XY", "fft": "FFT", "svd": "SVD", "mem": "内存", "rtt": "RTT"}
        name_map = {
            "wave": "波形",
            "pose": "3D 姿态",
            "xy": "XY 相图",
            "fft": "FFT 频谱",
            "svd": "外设寄存器",
            "mem": "内存监视",
            "rtt": "RTT 终端",
        }
        used_tags = {sw.short_tag for sw in self.stage.windows}
        used_ids = {sw.win_id for sw in self.stage.windows}
        used_titles = {sw.title for sw in self.stage.windows}
        seq = 1
        while True:
            tag = f"{prefix_map[kind]}{seq}"
            wid = f"{kind}-{seq}"
            title = f"{name_map[kind]} {seq}"
            if tag not in used_tags and wid not in used_ids and title not in used_titles:
                self._win_seq[kind] = seq
                return wid, tag, title
            seq += 1

    def _default_cascade_rect(self) -> tuple[str | None, object | None]:
        vis = [w for w in self.stage.windows if not w.minimized]
        if not vis:
            return "full", None
        sw = max(760, self.stage.width() or 1200)
        sh = max(480, self.stage.height() or 720)
        w = max(440, min(860, int(sw * 0.58)))
        h = max(320, min(600, int(sh * 0.66)))
        idx = len(self.stage.windows) % 6
        x = max(18, min(sw - w - 18, (sw - w) // 2 + (idx - 2) * 28))
        y = max(18, min(sh - h - 18, (sh - h) // 2 + (idx - 2) * 24))
        return None, QRectF(x, y, w, h).toRect()

    def _spawn_component(
        self,
        kind: str,
        snap_zone: str | None = None,
        float_rect=None,
        minimized: bool = False,
        win_id: str | None = None,
        short_tag: str | None = None,
        title: str | None = None,
        state: dict | None = None,
        focus: bool = True,
        animate: bool = True,
    ) -> WorkspaceSubWindow:
        auto_id, auto_tag, auto_title = self._next_win_tag_title(kind)
        wid = str(win_id) if win_id and self.stage.find_window(str(win_id)) is None else auto_id
        stag = str(short_tag or auto_tag)
        wtitle = str(title or auto_title)
        if snap_zone is None and float_rect is None:
            snap_zone, float_rect = self._default_cascade_rect()

        if kind == "wave":
            widget: QWidget = WaveView(
                get_watch=lambda: self.watch,
                get_cfg=lambda: self.cfg,
                on_fps=self._on_wave_fps,
                on_clear=self._clear_plots,
                on_watch_meta=self._sync_hud_and_views,
                on_pick_add=lambda cb, t=f"添加变量到 {stag}": self._open_picker_for(cb, t),
                on_ensure_watch=self._ensure_watch_name,
                on_set_color=self._set_watch_color,
                state=state if isinstance(state, dict) else {"vars": []},
                per_window_vars=True,
            )
            widget.canvas.on_replay_seek = lambda tm, c=widget.canvas: self._seek_replay_time(
                tm, ensure_wave_visible=False, from_view=c
            )
            if self._replay_active and self._replay_t is not None:
                widget.set_replay_state(True, self._replay_t, ensure_visible=True)
        elif kind == "pose":
            pose_state = state if isinstance(state, dict) else {"pose_objects": []}
            widget = PoseView(
                get_cfg=lambda: self.cfg,
                get_latest_var=self._latest_var,
                get_symbol_names=self._all_symbol_names,
                remember_dir=self._remember_dir,
                last_dir=self._last_dir,
                log_fn=self._log,
                on_fps=self._on_pose_fps,
                on_ensure_watch=self._ensure_watch_name,
                on_watch_meta=self._sync_hud_and_views,
                get_watch_item=self._get_watch_item,
                get_replay_state=self._replay_state_tuple,
                on_replay_seek=lambda tm: self._seek_replay_time(tm, ensure_wave_visible=True),
                state=pose_state,
            )
            widget.set_paused(self._paused)
        elif kind == "xy":
            widget = XYPlotView(
                get_watch=lambda: self.watch,
                get_cfg=lambda: self.cfg,
                get_symbol_names=self._all_symbol_names,
                on_fps=self._on_xy_fps,
                on_ensure_watch=self._ensure_watch_name,
                on_watch_meta=self._sync_hud_and_views,
                on_pick_var=lambda axis, cb, t=stag: self._open_picker_for(
                    cb, f"选择 {t} {axis} 轴变量", close_on_pick=True
                ),
                state=state if isinstance(state, dict) else {},
            )
            if self._replay_active and self._replay_t is not None:
                widget.set_replay_state(True, self._replay_t)
        elif kind == "fft":
            widget = FFTView(
                get_watch=lambda: self.watch,
                get_cfg=lambda: self.cfg,
                on_fps=self._on_fft_fps,
                on_pick_add=lambda cb, t=f"添加变量到 {stag}": self._open_picker_for(cb, t),
                on_watch_meta=self._sync_hud_and_views,
                on_ensure_watch=self._ensure_watch_name,
                state=state if isinstance(state, dict) else {"vars": []},
            )
        elif kind == "svd":
            svd_state = state if isinstance(state, dict) else {}
            widget = SvdPeripheralView(
                get_cfg=lambda: self.cfg,
                is_connected=self._backend_connected,
                read_mem=self._backend_read,
                write_mem=self._backend_write,
                last_dir=self._last_dir,
                remember_dir=self._remember_dir,
                log_fn=self._log,
                on_jump_mem=self._jump_to_memory,
                state=svd_state,
                get_device_hint=lambda: self.device_name,
                get_extra_dirs=lambda: [str(Path(self.elf_path).parent)] if self.elf_path else [],
                on_cfg_save=lambda: save_config(self.cfg),
            )
        elif kind == "mem":
            mem_state = state if isinstance(state, dict) else {}
            widget = MemoryHexView(
                get_cfg=lambda: self.cfg,
                is_connected=self._backend_connected,
                read_mem=self._backend_read,
                write_mem=self._backend_write,
                get_symbols=self._symbol_map,
                resolve_ptr_addr=self._resolve_ptr_safe,
                last_dir=self._last_dir,
                remember_dir=self._remember_dir,
                log_fn=self._log,
                state=mem_state,
            )
            if not mem_state and self._backend_connected():
                widget.refresh_memory()
        elif kind == "rtt":
            rtt_state = state if isinstance(state, dict) else {}
            widget = RttTerminalView(
                get_cfg=lambda: self.cfg,
                is_connected=self._backend_connected,
                get_backend=lambda: self.backend,
                get_symbols=self._symbol_map,
                get_elf_path=lambda: self.elf_path,
                on_stream_frames=self._ingest_rtt_stream_frames,
                last_dir=self._last_dir,
                remember_dir=self._remember_dir,
                log_fn=self._log,
                state=rtt_state,
            )
        else:
            raise ValueError(f"Unknown component kind: {kind}")

        sw = self.stage.add_subwindow(
            wid, kind, stag, wtitle, widget,
            snap_zone=snap_zone, float_rect=float_rect, minimized=minimized, animate=animate,
        )
        if focus:
            self.stage.focus_window(wid)
        return sw

    def _close_component_window(self, win_id: str) -> None:
        sw = self.stage.find_window(win_id)
        if sw is None:
            return
        if hasattr(sw.content, "cleanup"):
            try:
                sw.content.cleanup()
            except Exception:  # noqa: BLE001
                pass
        self.stage.close_window(win_id)
        self._sync_hud_and_views()

    def _focus_kind(self, kind: str) -> WorkspaceSubWindow | None:
        for sw in self.stage.windows:
            if sw.kind == kind:
                self.stage.focus_window(sw.win_id)
                return sw
        return self._spawn_component(kind)

    def _tile_windows(self, mode: str) -> None:
        wins = list(self.stage.windows)
        if not wins:
            return
        for sw in wins:
            if sw.minimized:
                sw.minimized = False
                sw.show()
        if mode == "h":
            if len(wins) == 1:
                self.stage.snap_window(wins[0].win_id, "full")
            elif len(wins) == 2:
                self.stage.snap_window(wins[0].win_id, "left")
                self.stage.snap_window(wins[1].win_id, "right")
            else:
                sr = self.stage.rect()
                n = len(wins)
                col_w = max(240, sr.width() // n)
                for i, sw in enumerate(wins):
                    sw.snap_zone = None
                    x = i * col_w
                    w = (sr.width() - x) if i == n - 1 else col_w
                    sw.setGeometry(x, 0, w, sr.height())
        elif mode == "grid":
            zones = {
                1: ["full"],
                2: ["left", "right"],
                3: ["tl", "bl", "right"],
            }.get(len(wins), ["tl", "tr", "bl", "br"])
            for i, sw in enumerate(wins):
                self.stage.snap_window(sw.win_id, zones[i % len(zones)])
        elif mode == "cascade":
            sr = self.stage.rect()
            w = max(460, int(sr.width() * 0.64))
            h = max(340, int(sr.height() * 0.68))
            for i, sw in enumerate(wins):
                off = (i % 6) * 28
                self.stage.restore_window(sw.win_id, QRectF(36 + off, 32 + off, w, h).toRect())
        self.stage._restack_overlays()
        self._rebuild_taskbar()

    def _open_add_component_menu(self) -> None:
        menu = make_themed_menu(self, self.cfg)
        menu.addAction("📈 波形图", lambda: self._spawn_component("wave"))
        menu.addAction("🧊 3D 姿态", lambda: self._spawn_component("pose"))
        menu.addAction("🎯 XY 相图", lambda: self._spawn_component("xy"))
        menu.addAction("📊 FFT 频谱", lambda: self._spawn_component("fft"))
        menu.addSeparator()
        menu.addAction("🔧 外设寄存器 (SVD)", lambda: self._spawn_component("svd"))
        menu.addAction("🧱 内存监视 (Hex)", lambda: self._spawn_component("mem"))
        menu.addAction("📡 RTT 终端", lambda: self._spawn_component("rtt"))
        diag_act = menu.addAction("🩺 HardFault 一键诊断…", self._open_fault_diagnosis)
        diag_act.setEnabled(self._backend_connected())
        menu.addSeparator()
        menu.addAction("📂 导入 CSV 数据回放…", self._import_csv)
        menu.addSeparator()
        menu.addAction("📁 打开工程 (.livedebug)…", self._open_project_dialog)
        menu.addAction("💾 保存工程 (.livedebug)…", self._save_project_dialog)
        rmenu = add_themed_submenu(menu, "🗂 最近工程", self.cfg)
        rec_projs = self._recent_projects()
        if rec_projs:
            for rp in rec_projs[:10]:
                pp = Path(rp)
                act = rmenu.addAction(
                    f"{pp.stem}  ({pp.parent.name or str(pp.parent)})",
                    lambda _chk=False, x=rp: self.open_project_path(x, interactive=True),
                )
                act.setToolTip(rp)
            rmenu.addSeparator()
            rmenu.addAction("清空最近记录", self._clear_recent_projects)
        else:
            empty_act = rmenu.addAction("(暂无最近工程)")
            empty_act.setEnabled(False)
        rel_act = menu.addAction("🔄 立即热重载 ELF", lambda: self.reload_elf_symbols(reason="manual", blocking=False))
        rel_act.setEnabled(not self.mock_mode and bool(self.elf_path) and Path(self.elf_path).is_file())
        if len(self.stage.windows) >= 1:
            menu.addSeparator()
            tmenu = add_themed_submenu(menu, "📐 窗口分屏整理", self.cfg)
            tmenu.addAction("左右并排", lambda: self._tile_windows("h"))
            tmenu.addAction("四分网格", lambda: self._tile_windows("grid"))
            tmenu.addAction("层叠浮动", lambda: self._tile_windows("cascade"))
        pos = self.add_win_btn.mapToGlobal(self.add_win_btn.rect().bottomLeft())
        menu.exec(pos)

    def _on_taskbar_chip_menu(self, win_id: str, gpos) -> None:
        sw = self.stage.find_window(win_id)
        if sw is None:
            return
        menu = make_themed_menu(self, self.cfg)
        menu.addAction("置于顶层", lambda: self.stage.focus_window(win_id))
        menu.addAction(
            "还原窗口" if sw.snap_zone == "full" else "最大化",
            lambda: self.stage.restore_window(win_id) if sw.snap_zone == "full" else self.stage.snap_window(win_id, "full"),
        )
        menu.addAction("最小化", lambda: self.stage.minimize_window(win_id))
        smenu = add_themed_submenu(menu, "贴靠分屏", self.cfg)
        zone_labels = [
            ("全屏", "full"), ("左半屏", "left"), ("右半屏", "right"),
            ("上半屏", "top"), ("下半屏", "bottom"),
            ("左上 1/4", "tl"), ("右上 1/4", "tr"),
            ("左下 1/4", "bl"), ("右下 1/4", "br"),
        ]
        for lbl, z in zone_labels:
            act = smenu.addAction(lbl, lambda _chk=False, zz=z: self.stage.snap_window(win_id, zz))
            act.setCheckable(True)
            act.setChecked(sw.snap_zone == z)
        menu.addSeparator()
        menu.addAction("关闭窗口", lambda: self._close_component_window(win_id))
        menu.exec(gpos)

    def _rebuild_taskbar(self) -> None:
        if not hasattr(self, "taskbar_lay"):
            return
        while self.taskbar_lay.count() > 0:
            it = self.taskbar_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self._taskbar_btns.clear()
        aw = self.stage.active_window()
        for sw in self.stage.windows:
            is_act = aw is not None and aw.win_id == sw.win_id and not sw.minimized
            if is_act:
                txt = f"● {sw.short_tag}"
            elif sw.minimized:
                txt = f"▁ {sw.short_tag}"
            else:
                txt = sw.short_tag
            b = QPushButton(txt)
            b.setObjectName("segBtn")
            b.setFocusPolicy(Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet("padding: 2px 12px;")
            b.setToolTip(f"{sw.title}（左键置顶/最小化，右键分屏/关闭）")
            b.setProperty("active", "true" if is_act else "false")
            b.setContextMenuPolicy(Qt.CustomContextMenu)
            b.clicked.connect(lambda _=False, wid=sw.win_id: self.stage.toggle_taskbar_window(wid))
            b.customContextMenuRequested.connect(
                lambda pos, btn=b, wid=sw.win_id: self._on_taskbar_chip_menu(wid, btn.mapToGlobal(pos))
            )
            self.taskbar_lay.addWidget(b)
            self._taskbar_btns[sw.win_id] = b
        self.taskbar_wrap.setVisible(bool(self.stage.windows))

    def _on_workspace_changed(self) -> None:
        self._rebuild_taskbar()
        self._sync_hud_and_views()
        for pv in self._all_views(PoseView):
            pv.canvas.update()
        self._wave_dirty = True
        self._pose_dirty = True
        self._aux_dirty = True

    def _apply_cfg(self) -> None:
        invalidate_backdrop_caches()
        app = QApplication.instance()
        if app is not None:
            apply_qt_palette(app, self.cfg)
            app.setStyleSheet(build_qss(self.cfg))
        repolish_widget_tree(self)
        self.stage.apply_theme()
        self.hud.apply_theme()
        style_menu(self.conn_menu, self.cfg)
        style_menu(self.reset_menu, self.cfg)
        self._sync_pause_btn()
        for wv in self._all_views(WaveView):
            wv.apply_theme()
        for pv in self._all_views(PoseView):
            pv.apply_theme()
        for xv in self._all_views(XYPlotView):
            xv.apply_theme()
        for fv in self._all_views(FFTView):
            fv.apply_theme()
        for sv in self._all_views(SvdPeripheralView):
            sv.apply_theme()
        for mv in self._all_views(MemoryHexView):
            mv.apply_theme()
        for rv in self._all_views(RttTerminalView):
            rv.apply_theme()
        self._rebuild_taskbar()
        self.update()
        if self._settings_dlg is not None and self._settings_dlg.isVisible():
            self._settings_dlg.sync_theme()
        if self._fault_dlg is not None and self._fault_dlg.isVisible():
            self._fault_dlg.sync_theme()
        if self.cfg.get("adaptive_poll_pace", False):
            self._skip_count = 0
            self._skip_warned = False
        self._update_status_bar()
        self._refresh_log_btn()
        self._sync_tm_theme()

    # ------------------------------------------------------------------ Target & Logs
    def _refresh_window_title(self) -> None:
        base = f"LIVE DEBUG v{__version__}"
        if self.project_name:
            self.setWindowTitle(f"{base} — {self.project_name}")
        else:
            self.setWindowTitle(base)

    def _recent_projects(self) -> list[str]:
        raw = self.cfg.get("recent_projects") or []
        out: list[str] = []
        for item in raw:
            s = str(item or "").strip()
            if s and s not in out:
                out.append(s)
        return out[:10]

    def _remember_project(self, path: str | Path) -> None:
        resolved = str(Path(path).resolve())
        rec = [p for p in self._recent_projects() if self._norm_elf_key(p) != self._norm_elf_key(resolved)]
        rec.insert(0, resolved)
        self.cfg["recent_projects"] = rec[:10]
        self._remember_dir(resolved, "project")
        save_config(self.cfg)

    def _clear_recent_projects(self) -> None:
        self.cfg["recent_projects"] = []
        save_config(self.cfg)
        self._log("已清空最近工程记录", "info")

    def _refresh_target_pill(self) -> None:
        ms_val = max(0.1, float(self.poll_ms))
        ms_str = f"{ms_val:.2f}".rstrip("0").rstrip(".")
        hz_val = 1000.0 / ms_val
        hz_str = f"{hz_val:.0f}Hz" if hz_val >= 10.0 else f"{hz_val:.1f}Hz"
        if self.mock_mode or self.probe_type == "mock":
            txt = f"Mock · {ms_str}ms ({hz_str}) ▾"
        else:
            elf = Path(self.elf_path).name if self.elf_path else "未选 ELF"
            if len(elf) > 20:
                elf = elf[:17] + "…"
            if self.probe_type == "jlink":
                txt = f"{elf} · {self.device_name} · {hz_str} ▾"
            else:
                ptag = probe_display_name(self.probe_type, short=True)
                txt = f"{elf} · {ptag} · {self.device_name} · {hz_str} ▾"
        if self.project_name:
            pn = self.project_name if len(self.project_name) <= 14 else (self.project_name[:12] + "…")
            txt = f"[{pn}] {txt}"
        self.target_btn.setText(txt)

    def _open_target_popover(self) -> None:
        pop = TargetPopover(
            self,
            get_state=lambda: {
                "elf": self.elf_path,
                "device": self.device_name,
                "speed": self.speed_khz,
                "poll_ms": self.poll_ms,
                "mock": self.mock_mode,
                "probe": self.probe_type,
                "probe_target": self.probe_target,
                "auto_reload_elf": bool(self.cfg.get("auto_reload_elf", True)),
                "adaptive_poll_pace": bool(self.cfg.get("adaptive_poll_pace", False)),
            },
            on_apply=self._apply_target_state,
            last_dir=self._last_dir,
            remember_dir=self._remember_dir,
            get_presets=lambda: dict(self.cfg.get("presets") or {}),
            active_preset=str(self.cfg.get("active_preset", "") or ""),
            on_save_preset=self._save_workspace_preset,
            on_apply_preset=self._apply_workspace_preset,
            on_delete_preset=self._delete_workspace_preset,
            active_project=self.project_path,
            recent_projects=self._recent_projects(),
            on_open_project=self._handle_open_project_action,
            on_save_project=self._handle_save_project_from_popover,
            on_clear_recent_projects=self._clear_recent_projects,
            on_reload_elf=self._handle_reload_elf_from_popover,
        )
        self._target_dlg = pop
        pos = self.target_btn.mapToGlobal(self.target_btn.rect().bottomLeft())
        pop.move(pos.x(), pos.y() + 8)
        pop.exec()

    @staticmethod
    def _norm_elf_key(path: str) -> str:
        raw = (path or "").strip()
        if not raw:
            return ""
        try:
            p = Path(raw)
            if p.exists():
                return os.path.normcase(str(p.resolve()))
        except OSError:
            pass
        return os.path.normcase(os.path.normpath(raw))

    def _clear_all_watches_and_views(self) -> None:
        """Clear watch list, sample history, DWARF child cache, and all component variable bindings."""
        self._stop_polling()
        self._exit_replay(hide_bar=True)
        self._dwarf_timer.stop()
        self._dwarf_result = {}
        self._dwarf_applied = False
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        self._last_sample_t = 0.0
        self._smp_n = 0
        self._smp_last = 0
        self._color_idx = 0
        with self._state_lock:
            self.watch = []
            self._child_vars.clear()
        self.symbols = []

        pose_var_fields = (
            "px", "py", "pz", "q", "qw", "qx", "qy", "qz",
            "e", "roll", "yaw", "pitch", "r9", "m4",
        )
        for sw in self.stage.windows:
            c = sw.content
            if isinstance(c, WaveView):
                if c.canvas.selected_vars is not None:
                    c.canvas.selected_vars.clear()
                c.canvas.channel_subplot.clear()
                c.canvas.channel_norm.clear()
                c.canvas.clear_markers()
                c.canvas.clear_fit_overlays()
                c.refresh_var_list()
                c.canvas.update()
            elif isinstance(c, PoseView):
                st = c.dump_state()
                for obj in st.get("pose_objects") or []:
                    for k in pose_var_fields:
                        obj[k] = ""
                c.load_state(st)
                c.pose_R = None
                c.pose_pos = None
                c.obj_trails.clear()
                c.refresh_symbol_choices()
                c.canvas.update()
            elif isinstance(c, XYPlotView):
                c.load_state({"x_var": "", "y_var": ""})
            elif isinstance(c, FFTView):
                c.load_state({"vars": []})

        self.cfg["active_preset"] = ""
        self.project_path = ""
        self.project_name = ""
        self._refresh_window_title()
        self._refresh_target_pill()
        self._sync_hud_and_views()
        if self._palette_dlg is not None and self._palette_dlg.isVisible():
            self._palette_dlg.refresh()
        if self._hist_dlg is not None and self._hist_dlg.isVisible():
            self._hist_dlg.refresh_vars()
            self._hist_dlg.refresh_table()

    def _apply_target_state(self, st: dict, reset_watches: bool = True) -> None:
        old_elf = self._norm_elf_key(self.elf_path)
        new_elf = self._norm_elf_key(str(st["elf"]))
        old_mock = bool(self.mock_mode)
        old_probe = str(self.probe_type)
        old_pt = str(self.probe_target)
        new_probe = normalize_probe_id(st.get("probe", ""), mock=bool(st.get("mock", False)))
        new_mock = (new_probe == "mock")
        new_pt = str(st.get("probe_target", "") or "").strip() if "probe_target" in st else old_pt
        elf_changed = new_elf != old_elf
        mock_changed = new_mock != old_mock
        probe_changed = new_probe != old_probe or new_pt != old_pt

        self.elf_path = str(st["elf"]).strip()
        self.device_name = str(st["device"])
        self.speed_khz = int(st["speed"])
        self.poll_ms = max(0.1, float(st["poll_ms"]))
        self.probe_type = new_probe
        self.probe_target = new_pt
        self.mock_mode = new_mock
        self._poll_val = self.poll_ms
        cfg_dirty = False
        if "auto_reload_elf" in st:
            self.cfg["auto_reload_elf"] = bool(st["auto_reload_elf"])
            cfg_dirty = True
        if "adaptive_poll_pace" in st:
            ap = bool(st["adaptive_poll_pace"])
            if ap != bool(self.cfg.get("adaptive_poll_pace", False)):
                self.cfg["adaptive_poll_pace"] = ap
                cfg_dirty = True
                if ap:
                    self._skip_count = 0
                    self._skip_warned = False
                    self._update_status_bar()
        if cfg_dirty:
            save_config(self.cfg)
        self._record_elf_stat()
        self._refresh_target_pill()
        for sv in self._all_views(SvdPeripheralView):
            sv.refresh_svd_choices()

        if not reset_watches:
            return
        if mock_changed:
            self._stop_session()
            self._clear_all_watches_and_views()
            self._refresh_offline_symbols_for_target()
            self._log("已切换数据源模式，已清空旧工程变量", "info")
        else:
            if probe_changed and self.backend is not None and self.backend.connected:
                self._stop_session()
                self._log(f"已切换调试探针为 {probe_display_name(new_probe)}，请重新点击连接", "info")
            elif self.backend is not None and self.backend.connected and hasattr(self.backend, "set_speed"):
                try:
                    self.backend.set_speed(self.speed_khz)
                except Exception:  # noqa: BLE001
                    pass
            if elf_changed:
                self._clear_all_watches_and_views()
                if self.backend is not None and self.backend.connected:
                    self._load_symbols_from_backend()
                    if self.elf_path and Path(self.elf_path).is_file():
                        self._start_dwarf_loader(self.elf_path)
                else:
                    self._refresh_offline_symbols_for_target(start_dwarf=True)
                self._record_elf_stat()
                nm = Path(self.elf_path).name if self.elf_path else "未选择"
                self._log(f"已切换目标 ELF ({nm})，已清空旧工程变量", "info")

    def backdrop_sig(self, t_bucket: int = 0) -> tuple:
        """Return throttled backdrop state signature so top-level frosted dialogs track live changes."""
        inner = self.stage.backdrop_sig(t_bucket)
        if isinstance(inner, tuple) and len(inner) == 2 and inner[0] == "__split__":
            stage_layout, stage_anim = inner[1]
            layout = (
                stage_layout,
                self._status_text,
                int(self.width()),
                int(self.height()),
                str(self.cfg.get("theme_id", "")),
            )
            return ("__split__", (layout, stage_anim))
        return (
            inner,
            self._status_text,
            int(self.width()),
            int(self.height()),
            str(self.cfg.get("theme_id", "")),
        )

    def _dump_workspace_windows(self) -> list[dict]:
        aw = self.stage.active_window()
        win_records: list[dict] = []
        for sw in self.stage.windows:
            c = sw.content
            st = c.dump_state() if hasattr(c, "dump_state") else {}
            r = sw._float_rect
            win_records.append({
                "win_id": sw.win_id,
                "kind": sw.kind,
                "short_tag": sw.short_tag,
                "title": sw.title,
                "snap_zone": sw.snap_zone,
                "float_rect": [r.x(), r.y(), r.width(), r.height()],
                "minimized": bool(sw.minimized),
                "active": bool(aw is not None and aw.win_id == sw.win_id),
                "state": st,
            })
        return win_records

    def _capture_profile_snapshot(self, name: str, target_st: dict | None = None) -> dict:
        if target_st is not None:
            tgt = dict(target_st)
        else:
            tgt = {
                "elf": self.elf_path,
                "device": self.device_name,
                "speed": self.speed_khz,
                "poll_ms": self.poll_ms,
                "mock": self.mock_mode,
                "probe": self.probe_type,
                "probe_target": self.probe_target,
                "auto_reload_elf": bool(self.cfg.get("auto_reload_elf", True)),
                "adaptive_poll_pace": bool(self.cfg.get("adaptive_poll_pace", False)),
            }
        tgt.setdefault("auto_reload_elf", bool(self.cfg.get("auto_reload_elf", True)))
        tgt.setdefault("adaptive_poll_pace", bool(self.cfg.get("adaptive_poll_pace", False)))
        tgt["probe"] = normalize_probe_id(tgt.get("probe", ""), mock=bool(tgt.get("mock", False)))
        tgt["mock"] = (tgt["probe"] == "mock")
        tgt.setdefault("probe_target", self.probe_target)
        watch_snap = []
        for it in self.watch:
            if getattr(it, "_offline", False):
                continue
            watch_snap.append({
                "name": it.var.name,
                "addr": int(it.var.addr),
                "size": int(it.var.size),
                "dtype": str(it.var.dtype),
                "count": int(it.var.count),
                "is_struct": bool(it.var.is_struct),
                "color": str(it.color),
                "visible": bool(it.visible),
                "is_sub": bool(it.is_sub),
                "subplot_idx": int(it.subplot_idx),
                "normalized": bool(it.normalized),
                "fmt": str(it.fmt or "auto"),
                "manual": bool(it.var.name.startswith("@")),
            })
        win_records = self._dump_workspace_windows()
        return {
            "name": name,
            "target": tgt,
            "watch": watch_snap,
            "windows": win_records,
            "hud_x": int(self.cfg.get("hud_x", -1)),
            "hud_y": int(self.cfg.get("hud_y", -1)),
            "hud_collapsed": bool(self.hud._collapsed),
            "hud_expanded": self.hud.expanded_names(),
            "collection": {
                "hist_seconds": float(self.cfg.get("hist_seconds", 80.0)),
                "archive": bool(self.cfg.get("archive", False)),
                "wave_hz": int(self.cfg.get("default_wave_hz", 200)),
                "jlink_hss": bool(self.cfg.get("jlink_hss", True)),
                "adaptive_poll_pace": bool(self.cfg.get("adaptive_poll_pace", False)),
            },
        }

    def _save_workspace_preset(self, name: str, target_st: dict) -> None:
        self._apply_target_state(target_st, reset_watches=False)
        preset = self._capture_profile_snapshot(name, target_st)
        presets = dict(self.cfg.get("presets") or {})
        presets[name] = preset
        self.cfg["presets"] = presets
        self.cfg["active_preset"] = name
        self.cfg["workspace_windows"] = preset["windows"]
        save_config(self.cfg)
        self._log(
            f"已保存工作区预设「{name}」({len(preset['windows'])} 窗口 · {len(preset['watch'])} 变量)",
            "ok",
        )

    def _refresh_offline_symbols_for_target(
        self, start_dwarf: bool = False, sync_dwarf: bool = False
    ) -> None:
        if self.backend is not None and self.backend.connected:
            self._load_symbols_from_backend()
            if not self.mock_mode and self.elf_path and Path(self.elf_path).is_file():
                if sync_dwarf:
                    try:
                        d = load_dwarf_types(self.elf_path)
                        self._apply_dwarf_types(d)
                    except Exception as exc:  # noqa: BLE001
                        self._log(f"DWARF 失败: {exc}", "warn")
                elif start_dwarf:
                    self._start_dwarf_loader(self.elf_path)
            return
        self.symbols = []
        if self.mock_mode:
            mock = MockBackend()
            self.symbols = [
                replace(
                    v,
                    enum_map=dict(v.enum_map) if v.enum_map else None,
                )
                for v in mock.symbols.values()
            ]
        elif self.elf_path and Path(self.elf_path).is_file():
            try:
                self.symbols = [
                    Var(s.name, s.addr, s.size, *infer_dtype(s.name, s.size))
                    for s in list_symbols(self.elf_path)
                ]
                if sync_dwarf:
                    d = load_dwarf_types(self.elf_path)
                    if d:
                        refine_vars_with_dwarf(self.symbols, d)
                elif start_dwarf:
                    self._start_dwarf_loader(self.elf_path)
            except Exception as exc:  # noqa: BLE001
                self._log(f"预设加载 ELF 符号失败: {exc}", "warn")
        for mv in self._all_views(MemoryHexView):
            mv.refresh_symbol_choices()

    def _apply_profile_snapshot(
        self,
        snapshot: dict,
        *,
        apply_collection: bool = False,
        active_preset: str = "",
        project_path: str = "",
        project_name: str = "",
        log_msg: str = "",
    ) -> None:
        self._stop_polling()
        self._exit_replay(hide_bar=True)
        tgt = dict(snapshot.get("target") or {})
        snap_probe = normalize_probe_id(tgt.get("probe", ""), mock=bool(tgt.get("mock", False)))
        snap_pt = str(tgt.get("probe_target", "") or "").strip()
        need_reconn = (
            self.backend is not None
            and (
                (snap_probe == "mock") != isinstance(self.backend, MockBackend)
                or snap_probe != self.probe_type
                or snap_pt != self.probe_target
                or self._norm_elf_key(str(tgt.get("elf", ""))) != self._norm_elf_key(self.elf_path)
                or str(tgt.get("device", "")) != self.device_name
            )
        )
        if need_reconn:
            self._stop_session()

        if apply_collection and isinstance(snapshot.get("collection"), dict):
            col = snapshot["collection"]
            if "hist_seconds" in col:
                self.cfg["hist_seconds"] = max(10.0, min(600.0, float(col["hist_seconds"])))
            if "archive" in col:
                self.cfg["archive"] = bool(col["archive"])
            if "wave_hz" in col:
                self.cfg["default_wave_hz"] = max(1, min(1000, int(col["wave_hz"])))
            if "jlink_hss" in col:
                self.cfg["jlink_hss"] = bool(col["jlink_hss"])
            if "adaptive_poll_pace" in col:
                self.cfg["adaptive_poll_pace"] = bool(col["adaptive_poll_pace"])

        target_st = {
            "elf": str(tgt.get("elf", "")),
            "device": str(tgt.get("device", "STM32F407IG")),
            "speed": int(tgt.get("speed", 4000)),
            "poll_ms": float(tgt.get("poll_ms", 4.0)),
            "mock": (snap_probe == "mock"),
            "probe": snap_probe,
            "probe_target": snap_pt,
        }
        if "auto_reload_elf" in tgt:
            target_st["auto_reload_elf"] = bool(tgt["auto_reload_elf"])
        if "adaptive_poll_pace" in tgt:
            target_st["adaptive_poll_pace"] = bool(tgt["adaptive_poll_pace"])
        self._apply_target_state(target_st, reset_watches=False)
        self._refresh_offline_symbols_for_target(sync_dwarf=True)
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        self._child_vars.clear()

        elf_exists = bool(self.elf_path and Path(self.elf_path).is_file())
        new_watch: list[WatchItem] = []
        seen_names: set[str] = set()
        missing_names: list[str] = []
        for w_rec in snapshot.get("watch") or []:
            if not isinstance(w_rec, dict):
                continue
            vn = str(w_rec.get("name", "")).strip()
            if not vn or vn in seen_names:
                continue
            fmt = str(w_rec.get("fmt") or "auto").strip().lower()
            is_manual = bool(w_rec.get("manual", False)) or vn.startswith("@")
            resolved = None if is_manual else resolve_var(vn, self.symbols, self._child_vars)
            missing = False
            if resolved is not None:
                var = replace(
                    resolved,
                    enum_map=dict(resolved.enum_map) if resolved.enum_map else None,
                    fmt=fmt,
                )
            elif "addr" in w_rec and "dtype" in w_rec:
                var = Var(
                    name=vn,
                    addr=int(w_rec.get("addr", 0)),
                    size=max(1, int(w_rec.get("size", 4))),
                    dtype=str(w_rec.get("dtype", "f32")),
                    count=max(1, int(w_rec.get("count", 1))),
                    is_struct=bool(w_rec.get("is_struct", False)),
                    fmt=fmt,
                )
                if not is_manual and (self.mock_mode or elf_exists) and self.symbols:
                    missing = True
                    missing_names.append(vn)
            else:
                continue
            seen_names.add(vn)
            it = WatchItem(
                var=var,
                color=str(w_rec.get("color") or PALETTE[len(new_watch) % len(PALETTE)]),
                maxlen=None if not self._use_archive() else self._hist_limit(),
                visible=bool(w_rec.get("visible", True)),
                subplot_idx=int(w_rec.get("subplot_idx", 0)),
                normalized=bool(w_rec.get("normalized", False)),
                is_sub=bool(w_rec.get("is_sub", False)),
                fmt=fmt,
                _missing_sym=missing,
            )
            new_watch.append(it)
        with self._state_lock:
            self.watch = new_watch
        self._color_idx = max(self._color_idx, len(new_watch))

        for sw in list(self.stage.windows):
            if hasattr(sw.content, "cleanup"):
                try:
                    sw.content.cleanup()
                except Exception:  # noqa: BLE001
                    pass
        self.stage.clear_all_windows()
        self._win_seq = {"wave": 0, "pose": 0, "xy": 0, "fft": 0, "svd": 0, "mem": 0, "rtt": 0}
        win_recs = snapshot.get("windows") or []
        if isinstance(win_recs, list) and win_recs:
            self._restore_window_list(win_recs, animate=False)
        else:
            self._spawn_component("wave", snap_zone="full", focus=True, animate=False)

        hx = int(snapshot.get("hud_x", -1))
        hy = int(snapshot.get("hud_y", -1))
        self.cfg["hud_x"], self.cfg["hud_y"] = hx, hy
        self.hud._custom_pos = (hx, hy) if (hx >= 0 and hy >= 0) else None
        if bool(snapshot.get("hud_collapsed", False)) != self.hud._collapsed:
            self.hud.toggle_collapse()
        self.hud.reposition()

        self.cfg["active_preset"] = active_preset
        self.project_path = project_path
        self.project_name = project_name
        self.cfg["workspace_windows"] = self._dump_workspace_windows()
        self._sync_view_watches(sync_ui=False)
        self._rebuild_taskbar()
        self._sync_hud_and_views()
        self.hud.expand_names(list(snapshot.get("hud_expanded") or []))
        self._record_elf_stat()
        self._refresh_target_pill()
        self._refresh_window_title()
        self._update_status_bar()
        save_config(self.cfg)
        if missing_names:
            self._log(f"工程内部分变量在当前 ELF 未找到: {', '.join(missing_names)}", "warn")
        if log_msg:
            self._log(log_msg, "ok")

    def _apply_workspace_preset(self, name: str) -> None:
        presets = self.cfg.get("presets") or {}
        preset = presets.get(name)
        if not isinstance(preset, dict):
            return
        self._apply_profile_snapshot(
            preset,
            apply_collection=False,
            active_preset=name,
            project_path="",
            project_name="",
            log_msg=f"已应用工作区预设「{name}」",
        )

    def save_project_path(self, path: str | Path, target_st: dict | None = None) -> Path:
        """Save current target, watch list, HUD state, and windows to a portable ``.livedebug`` file."""
        if target_st is not None:
            self._apply_target_state(target_st, reset_watches=False)
        name = Path(path).stem or "LiveDebugProject"
        snap = self._capture_profile_snapshot(name, target_st)
        out_path = save_project_file(path, snap)
        self.project_path = str(out_path.resolve())
        self.project_name = str(snap.get("name") or out_path.stem)
        self._remember_project(self.project_path)
        self._refresh_target_pill()
        self._refresh_window_title()
        self._log(
            f"已保存工程文件「{out_path.name}」({len(snap['windows'])} 窗口 · {len(snap['watch'])} 变量)",
            "ok",
        )
        return out_path

    def open_project_path(self, path: str | Path, interactive: bool = False) -> bool:
        """Load a ``.livedebug`` project file and restore target, watches, HUD, and windows."""
        try:
            proj = load_project_file(path)
            resolved = str(Path(path).resolve())
            pname = str(proj.get("name") or Path(resolved).stem)
            self._apply_profile_snapshot(
                proj,
                apply_collection=True,
                active_preset="",
                project_path=resolved,
                project_name=pname,
                log_msg=f"已打开工程「{Path(resolved).name}」({len(proj.get('windows') or [])} 窗口 · {len(proj.get('watch') or [])} 变量)",
            )
            self._remember_project(resolved)
            return True
        except Exception as exc:  # noqa: BLE001
            self._log(f"打开工程失败: {exc}", "error")
            if interactive:
                show_message_box(self, "warning", "打开工程失败", str(exc))
            return False

    def _open_project_dialog(self) -> bool:
        p = ask_open_file(
            self,
            "打开 LiveDebug 工程",
            self._last_dir("project"),
            "LiveDebug 工程 (*.livedebug);;JSON (*.json);;所有文件 (*)",
        )
        if not p:
            return False
        return self.open_project_path(p, interactive=True)

    def _save_project_dialog(self, target_st: dict | None = None) -> str | None:
        base_dir = self.project_path or str(
            Path(self._last_dir("project"))
            / f"{(Path(self.elf_path).stem if self.elf_path else 'live_debug_project')}.livedebug"
        )
        p = ask_save_file(
            self,
            "保存 LiveDebug 工程",
            base_dir,
            "LiveDebug 工程 (*.livedebug);;所有文件 (*)",
        )
        if not p:
            return None
        out = self.save_project_path(p, target_st=target_st)
        return str(out)

    def _handle_open_project_action(self, proj_path: str | None) -> bool:
        if proj_path:
            return self.open_project_path(proj_path, interactive=True)
        return self._open_project_dialog()

    def _handle_save_project_from_popover(self, target_st: dict) -> str | None:
        return self._save_project_dialog(target_st=target_st)

    def _handle_reload_elf_from_popover(self, target_st: dict) -> None:
        new_elf = self._norm_elf_key(str(target_st.get("elf", "")))
        cur_elf = self._norm_elf_key(self.elf_path)
        if new_elf and new_elf != cur_elf:
            self._apply_target_state(target_st, reset_watches=True)
            return
        if "auto_reload_elf" in target_st:
            self.cfg["auto_reload_elf"] = bool(target_st["auto_reload_elf"])
            save_config(self.cfg)
        self.reload_elf_symbols(reason="manual", blocking=True)

    def _delete_workspace_preset(self, name: str) -> None:
        presets = dict(self.cfg.get("presets") or {})
        if name in presets:
            presets.pop(name, None)
            self.cfg["presets"] = presets
            if self.cfg.get("active_preset") == name:
                self.cfg["active_preset"] = ""
            save_config(self.cfg)
            self._log(f"已删除预设「{name}」", "info")

    def _log(self, msg: str, level: str = "info") -> None:
        color_key = {"info": "fg", "ok": "ok", "warn": "warn", "error": "danger"}.get(level, "fg")
        ts = time.strftime("%H:%M:%S")
        cursor = self.log_edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        fmt_ts = QTextCharFormat()
        fmt_ts.setForeground(QColor(self.cfg["muted"]))
        cursor.insertText(f"[{ts}] ", fmt_ts)
        fmt_msg = QTextCharFormat()
        fmt_msg.setForeground(QColor(self.cfg[color_key]))
        cursor.insertText(f"{msg}\n", fmt_msg)
        self.log_edit.setTextCursor(cursor)
        self.log_edit.ensureCursorVisible()
        if level in ("warn", "error") and not self._log_visible:
            self._log_unread_warn = True
            self._refresh_log_btn()

    def _toggle_log_drawer(self) -> None:
        self._log_visible = not self._log_visible
        target_h = 148 if self._log_visible else 0
        if self._log_visible:
            self._log_unread_warn = False
            self.log_drawer.setVisible(True)
        self._refresh_log_btn()

        if not self.cfg.get("animations", True):
            self.stage._bulk_anim_active = False
            self.log_drawer.setFixedHeight(target_h)
            self.log_drawer.setVisible(self._log_visible)
            QTimer.singleShot(0, self.hud, self.hud.reposition)
            return

        if self._log_anim is not None:
            self._log_anim.stop()
        cur_h = self.log_drawer.height() if self.log_drawer.isVisible() else 0
        self.stage._bulk_anim_active = True
        anim = QVariantAnimation(self)
        anim.setDuration(180)
        anim.setStartValue(cur_h)
        anim.setEndValue(target_h)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def on_step(val) -> None:
            self.log_drawer.setFixedHeight(max(0, int(val)))
            self.hud.reposition()

        def on_done() -> None:
            self.stage._bulk_anim_active = False
            if not self._log_visible:
                self.log_drawer.setVisible(False)
            self.hud.reposition()
            for w in self.stage.windows:
                c = getattr(w.content, "canvas", None)
                if c is not None:
                    c.update()

        anim.valueChanged.connect(on_step)
        anim.finished.connect(on_done)
        self._log_anim = anim
        anim.start()

    def _refresh_log_btn(self) -> None:
        if self._log_visible:
            self.sb_log_btn.setText("日志 ▾")
            self.sb_log_btn.setStyleSheet("")
        elif self._log_unread_warn:
            self.sb_log_btn.setText("● 日志 ▴")
            self.sb_log_btn.setStyleSheet(f"color: {self.cfg['warn']}; font-weight: 600;")
        else:
            self.sb_log_btn.setText("日志 ▴")
            self.sb_log_btn.setStyleSheet("")

    def _update_status_bar(self) -> None:
        s = self._status_text
        if "失败" in s or "错误" in s:
            dot = self.cfg["danger"]
        elif s == "已暂停":
            dot = self.cfg["warn"]
        elif s.startswith("已连接") or s == "采集中":
            dot = self.cfg["ok"]
        else:
            dot = self.cfg["muted"]
        self.sb_dot.setStyleSheet(f"color: {dot};")
        self.sb_status.setText(s)
        if self._fps_last > 0 or self._smp_last > 0 or self._acq_mode:
            parts = [f"FPS {self._fps_last}", f"{self._smp_last} Hz"]
            if self._acq_mode:
                parts.append(self._acq_mode)
            adaptive = bool(self.cfg.get("adaptive_poll_pace", False))
            if self._skip_count > 0 and not adaptive:
                parts.append(f"跳拍 {self._skip_count}")
            self.sb_metrics.setText(" · ".join(parts))
            target_hz = 1000.0 / max(0.1, float(self._poll_val))
            tip_lines = [
                f"目标采样: {target_hz:.0f} Hz · 实测: {self._smp_last} Hz",
                f"采集模式: {self._acq_mode or 'SWD'}",
            ]
            if adaptive:
                tip_lines.append("已开启「超限自动按探针极速采样」（按硬件上限连续采样，不报跳拍）")
            elif self._skip_count > 0:
                tip_lines.append(
                    f"累计跳拍 {self._skip_count}：实际 SWD 单次耗时高于 {1000.0 / target_hz:.2f} ms。"
                    "\n改善建议：调高 SWD 时钟 / 将观测变量相邻打包 (SWD×1 可启用 J-Link HSS) / 适当降频 / 或开启极速自适应采样"
                )
            self.sb_metrics.setToolTip("\n".join(tip_lines))
        else:
            self.sb_metrics.setText("")
            self.sb_metrics.setToolTip("")

    def _on_view_fps(self, kind: str, fps: int) -> None:
        aw = self.stage.active_window()
        if aw is None or aw.kind == kind:
            self._fps_last = fps
            self._update_status_bar()

    def _on_wave_fps(self, fps: int) -> None:
        self._on_view_fps("wave", fps)

    def _on_pose_fps(self, fps: int) -> None:
        self._on_view_fps("pose", fps)

    def _on_xy_fps(self, fps: int) -> None:
        self._on_view_fps("xy", fps)

    def _on_fft_fps(self, fps: int) -> None:
        self._on_view_fps("fft", fps)

    # ------------------------------------------------------------------ Directories
    def _last_dir(self, kind: str = "elf") -> str:
        key = f"last_dir_{kind}"
        d = str(self.cfg.get(key, "") or "")
        if not d and kind == "elf":
            d = str(self.cfg.get("last_dir", "") or "")
        if d and Path(d).is_dir():
            return d
        return str(Path.home())

    def _remember_dir(self, path: str, kind: str = "elf") -> None:
        parent = str(Path(path).parent)
        key = f"last_dir_{kind}"
        if Path(parent).is_dir() and self.cfg.get(key) != parent:
            self.cfg[key] = parent
            save_config(self.cfg)

    # ------------------------------------------------------------------ Connection & Symbols
    def _on_conn_click(self) -> None:
        if self.backend is not None and self.backend.connected:
            self._toggle_connect()
            return
        pos = self.conn_btn.mapToGlobal(self.conn_btn.rect().bottomLeft())
        self.conn_menu.exec(pos)

    def _toggle_connect(self, mode: str = "download") -> None:
        if self.backend is not None and self.backend.connected:
            self._stop_session()
            self._log("已断开", "info")
            return
        try:
            if self.mock_mode:
                backend = MockBackend()
                backend.connect(mode=mode)
                self.backend = backend
                self._status_text = "已连接 · Mock"
                self.conn_btn.setObjectName("connected")
                self.conn_btn.setText("断开")
                self.conn_btn.style().unpolish(self.conn_btn)
                self.conn_btn.style().polish(self.conn_btn)
                self.start_btn.setEnabled(True)
                self.pause_btn.setEnabled(True)
                self.reset_btn.setEnabled(True)
                self.diag_btn.setEnabled(True)
                self._paused = False
                self._sync_pause_btn()
                self._update_status_bar()
                self._log("已连接 (Mock)", "ok")
                self._load_symbols_from_backend()
                return

            if not self.elf_path:
                raise ValueError("请先在目标配置中选择 ELF 文件或开启 Mock")
            backend = create_probe_backend(
                probe_type=self.probe_type,
                device=self.device_name,
                speed_khz=self.speed_khz,
                probe_target=self.probe_target,
            )
            ptag = getattr(backend, "probe_tag", probe_display_name(self.probe_type, short=True))
            self._log(f"通过 {ptag} 连接 {self.device_name} ({self.speed_khz} kHz)…", "info")
            if not backend.connect(mode=mode):
                raise RuntimeError("连接失败")
            ptag = getattr(backend, "probe_tag", ptag)
            self.backend = backend
            kind = "Reset" if mode == "download" else "Attach"
            self._paused = bool(backend.is_halted()) if hasattr(backend, "is_halted") else False
            self._status_text = (
                "MCU 已暂停 (Halt)"
                if self._paused
                else (f"已连接 · {kind}" if self.probe_type == "jlink" else f"已连接 · {ptag} · {kind}")
            )
            self.conn_btn.setObjectName("connected")
            self.conn_btn.setText("断开")
            self.conn_btn.style().unpolish(self.conn_btn)
            self.conn_btn.style().polish(self.conn_btn)
            self.start_btn.setEnabled(True)
            self.pause_btn.setEnabled(True)
            self.reset_btn.setEnabled(True)
            self.diag_btn.setEnabled(True)
            self._sync_pause_btn()
            self._update_status_bar()
            self._log(f"{ptag} 已连接 ({backend.probe_info}, {kind})", "ok")
            self._load_symbols_from_backend()
            self._start_dwarf_loader(self.elf_path)
        except Exception as exc:  # noqa: BLE001
            self._status_text = "连接失败"
            self._update_status_bar()
            self._log(f"连接失败: {exc}", "error")
            show_message_box(self, "critical", "连接失败", str(exc))

    def _backend_connected(self) -> bool:
        be = self.backend
        return be is not None and bool(be.connected)

    def _backend_read(self, addr: int, size: int) -> bytes:
        be = self.backend
        if be is None or not be.connected:
            raise RuntimeError("设备未连接")
        return be.read(addr, size)

    def _backend_write(self, addr: int, data: bytes) -> None:
        be = self.backend
        if be is None or not be.connected:
            raise RuntimeError("设备未连接")
        be.write(addr, data)

    def _symbol_map(self) -> dict[str, Var]:
        return {v.name: v for v in self.symbols}

    def _resolve_ptr_safe(self, var: Var) -> int | None:
        be = self.backend
        if be is None or not be.connected:
            return None
        try:
            if var.is_dynamic_ptr:
                return resolve_pointer_var_addr(var, be.read)
            if var.is_ptr:
                raw = be.read(var.addr, 4)
                if len(raw) < 4:
                    return None
                ptr_val = struct.unpack("<I", raw[:4])[0]
                return ptr_val if is_valid_pointer_addr(ptr_val) else None
        except Exception:  # noqa: BLE001
            return None
        return None

    def _jump_to_memory(self, addr: int, label: str = "") -> None:
        sw = None
        aw = self.stage.active_window()
        if aw is not None and isinstance(aw.content, MemoryHexView):
            sw = aw
        else:
            wins = self._all_subwindows(MemoryHexView)
            if wins:
                sw = wins[0]
        if sw is None:
            sw = self._spawn_component("mem")
        self.stage.focus_window(sw.win_id)
        if isinstance(sw.content, MemoryHexView):
            sw.content.jump_to(addr, label)

    def _inspect_var_memory(self, var: Var) -> None:
        target_addr = var.addr
        label = var.name
        if (var.is_dynamic_ptr or var.is_ptr) and self._backend_connected():
            resolved = self._resolve_ptr_safe(var)
            if resolved is not None:
                target_addr = resolved
                label = var.name if var.is_dynamic_ptr else f"*{var.name}"
        self._jump_to_memory(target_addr, label)

    def _load_symbols_from_backend(self) -> None:
        self.symbols = []
        if isinstance(self.backend, MockBackend):
            for var in self.backend.symbols.values():
                self.symbols.append(replace(
                    var,
                    enum_map=dict(var.enum_map) if var.enum_map else None,
                ))
        elif self.elf_path:
            for s in list_symbols(self.elf_path):
                dtype, count = infer_dtype(s.name, s.size)
                self.symbols.append(Var(s.name, s.addr, s.size, dtype, count))
        self._sync_view_watches(sync_ui=True)
        self._log(f"已加载 {len(self.symbols)} 符号", "info")
        if self._palette_dlg is not None and self._palette_dlg.isVisible():
            self._palette_dlg.refresh()
        for pv in self._all_views(PoseView):
            pv.refresh_symbol_choices()
        for xv in self._all_views(XYPlotView):
            xv.refresh_symbol_choices()
        for mv in self._all_views(MemoryHexView):
            mv.refresh_symbol_choices()
            if self._backend_connected():
                mv.refresh_memory()
        for rv in self._all_views(RttTerminalView):
            rv.on_symbols_updated()
        if self._backend_connected():
            for sv in self._all_views(SvdPeripheralView):
                sv.refresh_registers()

    def _start_dwarf_loader(self, elf_path: str) -> None:
        self._dwarf_result = {}
        self._dwarf_done = threading.Event()
        self._dwarf_applied = False
        self._dwarf_target_elf = self._norm_elf_key(elf_path)
        self._log("解析 DWARF 调试信息…", "info")

        def worker() -> None:
            try:
                d = load_dwarf_types(elf_path)
            except Exception as exc:  # noqa: BLE001
                self._dwarf_result = {"__err__": str(exc)}
                self._dwarf_done.set()
                return
            self._dwarf_result = d
            self._dwarf_done.set()

        threading.Thread(target=worker, daemon=True).start()
        self._dwarf_timer.start(250)

    def _check_dwarf(self) -> None:
        if self.mock_mode or not self.elf_path or self._norm_elf_key(self.elf_path) != self._dwarf_target_elf:
            self._dwarf_timer.stop()
            return
        if self._dwarf_done.is_set() and not self._dwarf_applied:
            self._dwarf_applied = True
            self._dwarf_timer.stop()
            err = self._dwarf_result.pop("__err__", None) if isinstance(self._dwarf_result, dict) else None
            if err:
                self._log(f"DWARF 失败: {err}", "warn")
            self._apply_dwarf_types(self._dwarf_result)

    def _rebind_watches_to_symbols(self, *, update_missing: bool) -> tuple[int, int, list[str]]:
        relocated = 0
        kept = 0
        missing: list[str] = []
        with self._state_lock:
            for it in self.watch:
                if getattr(it, "_offline", False) or getattr(it, "_rtt_stream", False) or it.var.name.startswith("@"):
                    continue
                nv = resolve_var(it.var.name, self.symbols)
                if nv is not None:
                    changed = (
                        it.var.addr != nv.addr
                        or it.var.size != nv.size
                        or it.var.dtype != nv.dtype
                        or it.var.count != nv.count
                        or it.var.deref_offsets != nv.deref_offsets
                        or it.var.ptr_root != nv.ptr_root
                        or it.var.bit_offset != nv.bit_offset
                        or it.var.bit_size != nv.bit_size
                    )
                    it.var = replace(
                        nv,
                        enum_map=dict(nv.enum_map) if nv.enum_map else None,
                        fmt=it.fmt,
                    )
                    it.set_display_format(it.fmt)
                    it._missing_sym = False
                    if changed:
                        relocated += 1
                    else:
                        kept += 1
                elif update_missing:
                    it._missing_sym = True
                    missing.append(it.var.name)
        return relocated, kept, missing

    def _refresh_after_symbol_reload(self) -> None:
        self._sync_hud_and_views()
        self.hud.refresh_expanded_children()
        self._sync_view_watches(sync_ui=False)
        self._sync_hud_and_views()
        if self._palette_dlg is not None and self._palette_dlg.isVisible():
            self._palette_dlg.refresh()
        if self._hist_dlg is not None and self._hist_dlg.isVisible():
            self._hist_dlg.refresh_vars()
            self._hist_dlg.refresh_table()
        for pv in self._all_views(PoseView):
            pv.refresh_symbol_choices()
        for xv in self._all_views(XYPlotView):
            xv.refresh_symbol_choices()
        for mv in self._all_views(MemoryHexView):
            mv.refresh_symbol_choices()
            if self._backend_connected():
                mv.refresh_memory()
        for rv in self._all_views(RttTerminalView):
            rv.on_symbols_updated()

    def _apply_dwarf_types(self, d: dict) -> None:
        if not d:
            self._log("DWARF: 无类型信息", "info")
            return
        n_struct, n_arr, n_ptr, n_enum, n_refine = refine_vars_with_dwarf(self.symbols, d)
        self._log(
            f"DWARF: {n_struct} 结构体 / {n_arr} 数组 / {n_ptr} 指针 / {n_enum} 枚举 / {n_refine} 修正",
            "info",
        )
        self._rebind_watches_to_symbols(update_missing=False)
        self._refresh_after_symbol_reload()

    @staticmethod
    def _get_elf_stat(path: str) -> tuple[int, int] | None:
        raw = str(path or "").strip()
        if not raw:
            return None
        try:
            st = Path(raw).stat()
            return int(st.st_mtime_ns), int(st.st_size)
        except OSError:
            return None

    @staticmethod
    def _is_valid_elf_header(path: str) -> bool:
        try:
            with open(path, "rb") as f:
                return f.read(4) == b"\x7fELF"
        except OSError:
            return False

    def _record_elf_stat(self) -> None:
        self._elf_pending_stat = None
        self._elf_loading_stat = None
        self._elf_reload_retries = 0
        if self.mock_mode or not self.elf_path:
            self._elf_stat = None
            self._elf_watch_absent = False
            return
        st = self._get_elf_stat(self.elf_path)
        self._elf_stat = st
        self._elf_watch_absent = (st is None)

    def _poll_elf_watch(self) -> None:
        if self.mock_mode or not self.cfg.get("auto_reload_elf", True) or not self.elf_path:
            return
        st = self._get_elf_stat(self.elf_path)
        if st is None:
            return
        if self._elf_stat is None and not self._elf_watch_absent:
            self._elf_stat = st
            return
        if st != self._elf_stat and st != self._elf_loading_stat:
            if st != self._elf_pending_stat:
                self._elf_pending_stat = st
                self._elf_reload_retries = 0
                self._elf_debounce_timer.start(max(40, int(self._elf_debounce_ms)))

    def _on_elf_debounce(self) -> None:
        if self.mock_mode or not self.cfg.get("auto_reload_elf", True) or not self.elf_path:
            return
        st = self._get_elf_stat(self.elf_path)
        if st is None:
            return
        if st != self._elf_pending_stat:
            self._elf_pending_stat = st
            self._elf_debounce_timer.start(max(40, int(self._elf_debounce_ms)))
            return
        if not self._is_valid_elf_header(self.elf_path):
            if self._elf_reload_retries < 4:
                self._elf_reload_retries += 1
                self._elf_debounce_timer.start(max(60, int(self._elf_debounce_ms)))
            return
        self.reload_elf_symbols(reason="auto", blocking=False)

    @staticmethod
    def _parse_elf_full(elf_path: str) -> tuple[list[Var], dict]:
        syms = [
            Var(s.name, s.addr, s.size, *infer_dtype(s.name, s.size))
            for s in list_symbols(elf_path)
        ]
        dwarf = load_dwarf_types(elf_path)
        if dwarf:
            refine_vars_with_dwarf(syms, dwarf)
        return syms, dwarf

    def _apply_hot_reloaded_elf(
        self,
        syms: list[Var],
        new_stat: tuple[int, int] | None,
        reason: str,
    ) -> None:
        self._dwarf_timer.stop()
        self._dwarf_applied = True
        self._elf_stat = new_stat
        self._elf_pending_stat = None
        self._elf_loading_stat = None
        self._elf_watch_absent = False
        self._elf_reload_retries = 0

        self.symbols = syms
        relocated, kept, missing = self._rebind_watches_to_symbols(update_missing=True)
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        self._refresh_after_symbol_reload()

        nm = Path(self.elf_path).name if self.elf_path else "ELF"
        tag = "ELF 热重载" if reason == "auto" else "ELF 重载"
        msg = f"{tag}完成 ({nm}): {len(syms)} 符号 · 重定位 {relocated} · 保持 {kept}"
        if missing:
            msg += f" · 缺失 {len(missing)} ({', '.join(missing[:5])})"
            self._log(msg, "warn")
        else:
            self._log(msg, "ok")

    def reload_elf_symbols(self, reason: str = "manual", blocking: bool = False) -> bool:
        """Re-parse the active ELF symbol/DWARF tables and seamlessly relocate watches."""
        if self.mock_mode or not self.elf_path:
            return False
        p = Path(self.elf_path)
        if not p.is_file() or not self._is_valid_elf_header(self.elf_path):
            self._log("ELF 重载跳过: 文件不可读或尚不完整", "warn")
            return False
        elf_key = self._norm_elf_key(self.elf_path)
        st = self._get_elf_stat(self.elf_path)
        if blocking:
            try:
                syms, _d = self._parse_elf_full(self.elf_path)
            except Exception as exc:  # noqa: BLE001
                self._log(f"ELF 重载失败: {exc}", "warn")
                return False
            self._apply_hot_reloaded_elf(syms, st, reason)
            return True

        self._elf_reload_seq += 1
        seq = self._elf_reload_seq
        self._elf_loading_stat = st
        self._elf_reload_result = None

        def worker() -> None:
            try:
                syms, _d = self._parse_elf_full(self.elf_path)
                self._elf_reload_result = (seq, elf_key, st, syms, None, reason)
            except Exception as exc:  # noqa: BLE001
                self._elf_reload_result = (seq, elf_key, st, None, exc, reason)

        threading.Thread(target=worker, daemon=True).start()
        self._elf_reload_timer.start()
        return True

    def _poll_elf_reload(self) -> None:
        res = self._elf_reload_result
        if res is None:
            return
        self._elf_reload_timer.stop()
        self._elf_reload_result = None
        seq, elf_key, st, syms, err, reason = res
        if seq != self._elf_reload_seq or elf_key != self._norm_elf_key(self.elf_path):
            return
        self._elf_loading_stat = None
        if err is not None:
            if isinstance(err, (EOFError, OSError)) and self._elf_reload_retries < 2:
                self._elf_reload_retries += 1
                self._elf_pending_stat = self._get_elf_stat(self.elf_path)
                self._elf_debounce_timer.start(max(120, int(self._elf_debounce_ms)))
                return
            self._elf_stat = st
            self._log(f"ELF 热重载失败: {err}", "warn")
            return
        if syms is not None:
            self._apply_hot_reloaded_elf(syms, st, reason)

    # ------------------------------------------------------------------ Watch management
    def _use_archive(self) -> bool:
        return bool(self.cfg.get("archive", False))

    def _hist_limit(self) -> int:
        try:
            secs = float(self.cfg.get("hist_seconds", 80.0))
        except (TypeError, ValueError):
            secs = 80.0
        secs = min(600.0, max(10.0, secs))
        target_hz = max(250.0, 1000.0 / max(0.05, float(self._poll_val)))
        return int(min(HIST_LIMIT_MAX, max(HIST_LIMIT_MIN, secs * target_hz)))

    def _compute_hud_win_tags(self) -> dict[str, list[str]]:
        tags: dict[str, list[str]] = {}
        for sw in self.stage.windows:
            c = sw.content
            if isinstance(c, WaveView):
                if c.canvas.selected_vars is not None:
                    names = c.watched_names()
                else:
                    names = [it.var.name for it in self.watch if not it.var.is_struct]
            elif isinstance(c, (XYPlotView, FFTView, PoseView)):
                names = c.watched_names()
            else:
                names = []
            for vn in names:
                lst = tags.setdefault(vn, [])
                if sw.short_tag not in lst:
                    lst.append(sw.short_tag)
        return tags

    def _sync_hud_and_views(self) -> None:
        self.hud.sync_watch_list(self.watch, win_tags_map=self._compute_hud_win_tags())
        for wv in self._all_views(WaveView):
            wv.refresh_var_list()
            wv.canvas.update()
        for fv in self._all_views(FFTView):
            fv.refresh_var_list()
            fv.canvas.update()
        for xv in self._all_views(XYPlotView):
            xv.refresh_symbol_choices()
            xv.canvas.update()
        for pv in self._all_views(PoseView):
            pv.refresh_symbol_choices()

    def _ensure_watch_var(self, var: Var) -> WatchItem:
        existing = next((w for w in self.watch if w.var.name == var.name), None)
        if existing is not None:
            if existing.is_sub:
                existing.is_sub = False
            return existing
        color = PALETTE[self._color_idx % len(PALETTE)]
        self._color_idx += 1
        item = WatchItem(
            var=var,
            color=color,
            maxlen=None if not self._use_archive() else self._hist_limit(),
        )
        with self._state_lock:
            self.watch.append(item)
        if self._hist_dlg is not None and self._hist_dlg.isVisible():
            self._hist_dlg.refresh_vars()
        self._log(f"+ {var.name}", "info")
        return item

    def _ensure_watch_name(self, name: str) -> bool:
        nm = str(name or "").strip()
        if not nm:
            return True
        existing = next((w for w in self.watch if w.var.name == nm), None)
        if existing is None:
            var = resolve_var(nm, self.symbols, self._child_vars)
            if var is None:
                return False
            self._ensure_watch_var(var)
        self._sync_hud_and_views()
        return True

    def _sync_view_watches(self, sync_ui: bool = True) -> bool:
        """Ensure variables bound by open Pose/XY/Wave/FFT views exist in self.watch once symbols resolve."""
        if not self.symbols and not self._child_vars:
            return False
        with self._state_lock:
            existing = {w.var.name for w in self.watch}
        added = False
        for sw in self.stage.windows:
            c = sw.content
            if not hasattr(c, "watched_names"):
                continue
            for raw_nm in c.watched_names():
                nm = str(raw_nm or "").strip()
                if not nm or nm in existing:
                    continue
                var = resolve_var(nm, self.symbols, self._child_vars)
                if var is None:
                    continue
                self._ensure_watch_var(var)
                existing.add(var.name)
                added = True
        if added and sync_ui:
            self._sync_hud_and_views()
        return added

    def _add_watch(self, var: Var, target_wave: WaveView | None = None) -> None:
        self._ensure_watch_var(var)
        if not var.is_struct:
            wv = target_wave
            if wv is None:
                aw = self.stage.active_window()
                if aw is not None and isinstance(aw.content, WaveView):
                    wv = aw.content
                elif aw is not None and isinstance(aw.content, FFTView):
                    aw.content.add_var(var.name)
                    wv = None
                else:
                    wv = self.wave_view
            if wv is not None and wv.canvas.selected_vars is not None and var.name not in wv.canvas.selected_vars:
                wv.canvas.selected_vars.append(var.name)
                wv.canvas.channel_subplot.setdefault(var.name, 0)
        self._sync_hud_and_views()

    def _toggle_sub_watch(self, var: Var) -> None:
        """Toggle individual observation of a struct/array child item."""
        action: str | None = None
        added = False
        with self._state_lock:
            existing = next((w for w in self.watch if w.var.name == var.name), None)
            if existing is not None:
                if existing.is_sub:
                    self.watch = [w for w in self.watch if w.var.name != var.name]
                    action = f"- {var.name}"
                else:
                    existing.visible = not existing.visible
            else:
                color = PALETTE[self._color_idx % len(PALETTE)]
                self._color_idx += 1
                sub_item = WatchItem(
                    var=var,
                    color=color,
                    maxlen=None if not self._use_archive() else self._hist_limit(),
                    is_sub=True,
                )
                if "[" in var.name and var.name.endswith("]"):
                    p_base, p_idx_s = var.name.rsplit("[", 1)
                    try:
                        comp_i = int(p_idx_s[:-1])
                    except ValueError:
                        comp_i = -1
                    parent_w = next((w for w in self.watch if w.var.name == p_base), None)
                    if parent_w is not None and getattr(parent_w, "_offline", False) and 0 <= comp_i < parent_w.var.count:
                        sub_item._offline = True
                        pts_t = parent_w.times_view()
                        pvs = parent_w.values_view()
                        if pvs is not None and comp_i < pvs.shape[1]:
                            for ti, pv_row in zip(pts_t, pvs):
                                sub_item.append_sample(float(ti), [float(pv_row[comp_i])], b"")
                self.watch.append(sub_item)
                added = True
                action = f"+ {var.name}"
        if added and not var.is_struct:
            wv = self.wave_view
            if wv is not None and wv.canvas.selected_vars is not None and var.name not in wv.canvas.selected_vars:
                wv.canvas.selected_vars.append(var.name)
        elif action and action.startswith("- "):
            for wv in self._all_views(WaveView):
                if wv.canvas.selected_vars is not None and var.name in wv.canvas.selected_vars:
                    wv.canvas.selected_vars.remove(var.name)
        self._sync_hud_and_views()
        if self._hist_dlg is not None and self._hist_dlg.isVisible():
            self._hist_dlg.refresh_vars()
        if action:
            self._log(action, "info")

    def _remove_watch(self, name: str) -> None:
        dot_prefix = f"{name}."
        idx_prefix = f"{name}["
        with self._state_lock:
            self.watch = [
                w
                for w in self.watch
                if w.var.name != name
                and not (
                    w.is_sub
                    and (w.var.name.startswith(dot_prefix) or w.var.name.startswith(idx_prefix))
                )
            ]
        for wv in self._all_views(WaveView):
            if wv.canvas.selected_vars is not None:
                wv.canvas.selected_vars = [
                    vn for vn in wv.canvas.selected_vars
                    if vn != name and not vn.startswith(dot_prefix) and not vn.startswith(idx_prefix)
                ]
        for fv in self._all_views(FFTView):
            fv.canvas.selected_vars = [
                vn for vn in fv.canvas.selected_vars
                if vn != name and not vn.startswith(dot_prefix) and not vn.startswith(idx_prefix)
            ]
        for xv in self._all_views(XYPlotView):
            if xv.canvas.x_var == name:
                xv.set_x_var("")
            if xv.canvas.y_var == name:
                xv.set_y_var("")
        self._sync_hud_and_views()

    def _set_watch_color(self, name: str, color: str) -> None:
        it = next((w for w in self.watch if w.var.name == name), None)
        if it is not None:
            it.color = color
            self._sync_hud_and_views()

    def _toggle_watch_vis(self, name: str) -> None:
        it = next((w for w in self.watch if w.var.name == name), None)
        if it is not None:
            it.visible = not it.visible
            self._sync_hud_and_views()

    def _set_watch_subplot(self, name: str, subplot_idx: int) -> None:
        it = next((w for w in self.watch if w.var.name == name), None)
        if it is None:
            return
        sp = max(0, min(3, int(subplot_idx)))
        it.subplot_idx = sp
        wv = self.wave_view
        if wv is not None:
            if wv.canvas.selected_vars is not None:
                if name not in wv.canvas.selected_vars:
                    wv.canvas.selected_vars.append(name)
                wv.canvas.channel_subplot[name] = sp
            if wv.canvas.subplot_count < sp + 1:
                wv.set_subplot_count(sp + 1)
        self._sync_hud_and_views()

    def _toggle_watch_norm(self, name: str) -> None:
        it = next((w for w in self.watch if w.var.name == name), None)
        if it is None:
            return
        it.normalized = not it.normalized
        wv = self.wave_view
        if wv is not None and wv.canvas.selected_vars is not None:
            wv.canvas.channel_norm[name] = it.normalized
        self._sync_hud_and_views()

    def _set_watch_format(self, name: str, fmt: str) -> None:
        nf = (fmt or "auto").strip().lower()
        it = next((w for w in self.watch if w.var.name == name), None)
        with self._state_lock:
            if it is not None:
                it.set_display_format(nf)
            cvar = self._child_vars.get(name)
            if cvar is not None:
                cvar.fmt = nf
        row = self.hud._root_rows.get(name) or self.hud._all_child_by_name.get(name)
        if row is not None:
            row.var.fmt = nf
        if it is not None and (it.last_vals or it.last_raw):
            snap = {name: (it.last_vals, it.last_raw)}
            self.hud.update_values(snap, [(name, it.last_vals, it.last_raw)])
        elif name in self._child_last_vals:
            vals = self._child_last_vals[name]
            self.hud.update_values({}, [(name, vals, b"")])
        if self._hist_dlg is not None and self._hist_dlg.isVisible():
            self._hist_dlg.refresh_table()
        self._sync_hud_and_views()

    def _on_hud_children(self, child_map: dict[str, Var]) -> None:
        with self._state_lock:
            self._child_vars = child_map
        if child_map:
            self._sync_view_watches(sync_ui=True)

    def _reorder_watch(self, root_names: list[str]) -> None:
        rank = {name: i for i, name in enumerate(root_names)}
        with self._state_lock:
            roots = [w for w in self.watch if not w.is_sub]
            subs = [w for w in self.watch if w.is_sub]
            roots.sort(key=lambda w: rank.get(w.var.name, len(rank)))
            self.watch = roots + subs
        for wv in self._all_views(WaveView):
            wv.canvas.update()

    def _populate_hud_extra_menu(self, menu: QMenu, var: Var) -> None:
        added_plot_sub = False
        if not var.is_struct:
            w_wins = self._all_subwindows(WaveView)
            if w_wins:
                added_plot_sub = True
                wmenu = add_themed_submenu(menu, "在波形窗口显示", self.cfg)
                for sw in w_wins:
                    wv: WaveView = sw.content
                    in_win = (wv.canvas.selected_vars is None) or (var.name in wv.canvas.selected_vars)

                    def _toggle_w(checked=in_win, view=wv, vn=var.name):
                        if checked:
                            view.remove_var(vn)
                        else:
                            view.add_var(vn)

                    act = wmenu.addAction(sw.short_tag, _toggle_w)
                    act.setCheckable(True)
                    act.setChecked(in_win)
            f_wins = self._all_subwindows(FFTView)
            if f_wins:
                added_plot_sub = True
                fmenu = add_themed_submenu(menu, "在 FFT 频谱显示", self.cfg)
                for sw in f_wins:
                    fv: FFTView = sw.content
                    in_f = var.name in fv.canvas.selected_vars
                    act = fmenu.addAction(
                        sw.short_tag,
                        lambda checked=False, view=fv, vn=var.name: view.add_var(vn) if checked else view.remove_var(vn),
                    )
                    act.setCheckable(True)
                    act.setChecked(in_f)
            x_wins = self._all_subwindows(XYPlotView)
            if x_wins:
                added_plot_sub = True
                xmenu = add_themed_submenu(menu, "分配到 XY 相图", self.cfg)
                for sw in x_wins:
                    xv: XYPlotView = sw.content
                    xmenu.addAction(
                        f"{sw.short_tag} · 设为 X 轴",
                        lambda _chk=False, view=xv, vn=var.name: view.set_x_var(vn),
                    )
                    xmenu.addAction(
                        f"{sw.short_tag} · 设为 Y 轴",
                        lambda _chk=False, view=xv, vn=var.name: view.set_y_var(vn),
                    )
        can_mem = bool(var.addr > 0 or var.is_ptr or var.is_dynamic_ptr)
        if added_plot_sub and can_mem:
            menu.addSeparator()
        if can_mem:
            menu.addAction("🧱 在内存监视中查看", lambda _chk=False, v=var: self._inspect_var_memory(v))
        if var.is_ptr and not var.is_dynamic_ptr:
            menu.addAction("📍 查看指针自身地址", lambda _chk=False, v=var: self._jump_to_memory(v.addr, v.name))

    def _write_var_value(self, var: Var, text: str) -> None:
        item_hit = self._get_watch_item(var.name)
        if item_hit is not None and getattr(item_hit, "_offline", False):
            show_message_box(self, "information", "提示", "离线导入的 CSV 变量仅供回放分析，不支持写入目标内存")
            return
        if item_hit is not None and getattr(item_hit, "_rtt_stream", False):
            show_message_box(self, "information", "提示", "RTT 虚拟流通道仅用于波形与频谱观测，不支持写入目标内存")
            return
        if self.backend is None or not self.backend.connected:
            show_message_box(self, "information", "提示", "请先连接设备")
            return
        try:
            values = parse_formatted_value(var, text)
            if var.is_dynamic_ptr:
                target_addr = resolve_pointer_var_addr(
                    var, lambda a, s: self.backend.read(a, s)
                )
                if target_addr is None:
                    raise ValueError(f"{var.name} 当前指针为 NULL 或越界，无法写入")
            else:
                target_addr = var.addr
            if var.bit_size > 0:
                data = apply_bitfield_write(self.backend, target_addr, var, int(values[0]))
            else:
                data = pack_value(var, values)
                self.backend.write(target_addr, data)
            self._pose_var_cache.pop(var.name, None)
            self._child_last_vals.pop(var.name, None)
            if self._paused:
                for it in self.watch:
                    if it.var.name == var.name:
                        it.last_vals = list(values)
                        it.last_raw = data
                self._sync_hud_and_views()
                self.hud.update_values(
                    {var.name: (list(values), data)},
                    [(var.name, list(values), data)],
                )
            self._log(f"写入 {var.name} = {format_var_values(var, values, data)}", "ok")
        except Exception as exc:  # noqa: BLE001
            show_message_box(self, "warning", "写入失败", str(exc))

    def _bind_pose_var(self, kind: str, var: Var) -> None:
        pv = self.pose_view
        if pv is None:
            sw = self._spawn_component("pose")
            pv = sw.content
        pv.bind_variable(kind, var.name)

    def _latest_var(self, name: str):
        name = (name or "").strip()
        if not name:
            return None
        if self._replay_active and self._replay_t is not None:
            return self._values_at_time(name, self._replay_t)
        if self._paused:
            if name in self._pose_var_cache:
                return self._pose_var_cache[name]
            for it in self.watch:
                if it.var.name == name and it.last_vals:
                    self._pose_var_cache[name] = it.last_vals
                    return it.last_vals
            cvals = self._child_last_vals.get(name)
            if cvals:
                self._pose_var_cache[name] = cvals
                return cvals
            return None
        if self._running:
            for it in self.watch:
                if it.var.name == name and it.last_vals:
                    vals = it.last_vals
                    self._pose_var_cache[name] = vals
                    return vals
            cvals = self._child_last_vals.get(name)
            if cvals:
                self._pose_var_cache[name] = cvals
                return cvals
        watch_it = next((w for w in self.watch if w.var.name == name), None)
        if watch_it is not None and getattr(watch_it, "_rtt_stream", False) and watch_it.last_vals:
            self._pose_var_cache[name] = watch_it.last_vals
            return watch_it.last_vals
        var = (watch_it.var if watch_it is not None else None) or resolve_var(
            name, self.symbols, self._child_vars
        )
        if var is not None and self.backend is not None and self.backend.connected:
            try:
                with self._state_lock:
                    target_addr = (
                        resolve_pointer_var_addr(var, lambda a, s: self.backend.read(a, s))
                        if var.is_dynamic_ptr
                        else var.addr
                    )
                    if target_addr is None:
                        return None
                    raw = self.backend.read(target_addr, var.total_bytes)
                vals = unpack_value(var, raw)
                self._pose_var_cache[name] = vals
                return vals
            except Exception:  # noqa: BLE001
                pass
        for it in self.watch:
            if it.var.name == name and it.last_vals:
                self._pose_var_cache[name] = it.last_vals
                return it.last_vals
        return self._pose_var_cache.get(name)

    # ------------------------------------------------------------------ Time Machine (#18)
    def _build_time_machine_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("tmBar")
        bar.setFixedHeight(44)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(14, 6, 14, 6)
        lay.setSpacing(8)

        self.tm_badge = QLabel("LIVE")
        self.tm_badge.setAlignment(Qt.AlignCenter)
        self.tm_badge.setMinimumWidth(62)
        lay.addWidget(self.tm_badge)

        self.tm_prev_btn = QPushButton("")
        self.tm_prev_btn.setFocusPolicy(Qt.NoFocus)
        self.tm_prev_btn.setCursor(Qt.PointingHandCursor)
        self.tm_prev_btn.setFixedHeight(28)
        self.tm_prev_btn.setMinimumWidth(38)
        self.tm_prev_btn.setIconSize(QSize(13, 13))
        self.tm_prev_btn.setStyleSheet("padding: 4px 10px;")
        self.tm_prev_btn.setToolTip("上一采样点")
        self.tm_prev_btn.clicked.connect(lambda: self._step_replay_sample(-1))
        lay.addWidget(self.tm_prev_btn)

        self.tm_play_btn = QPushButton("")
        self.tm_play_btn.setObjectName("primary")
        self.tm_play_btn.setFocusPolicy(Qt.NoFocus)
        self.tm_play_btn.setCursor(Qt.PointingHandCursor)
        self.tm_play_btn.setFixedHeight(28)
        self.tm_play_btn.setMinimumWidth(46)
        self.tm_play_btn.setIconSize(QSize(13, 13))
        self.tm_play_btn.setStyleSheet("padding: 4px 12px;")
        self.tm_play_btn.setToolTip("播放 / 暂停同步回放")
        self.tm_play_btn.clicked.connect(self._toggle_replay_play)
        lay.addWidget(self.tm_play_btn)

        self.tm_next_btn = QPushButton("")
        self.tm_next_btn.setFocusPolicy(Qt.NoFocus)
        self.tm_next_btn.setCursor(Qt.PointingHandCursor)
        self.tm_next_btn.setFixedHeight(28)
        self.tm_next_btn.setMinimumWidth(38)
        self.tm_next_btn.setIconSize(QSize(13, 13))
        self.tm_next_btn.setStyleSheet("padding: 4px 10px;")
        self.tm_next_btn.setToolTip("下一采样点")
        self.tm_next_btn.clicked.connect(lambda: self._step_replay_sample(1))
        lay.addWidget(self.tm_next_btn)

        self.tm_slider = QSlider(Qt.Horizontal)
        self.tm_slider.setRange(0, 10000)
        self.tm_slider.setFocusPolicy(Qt.NoFocus)
        self.tm_slider.setToolTip("拖动定位波形与 3D 姿态全局回放时刻（也可在波形或 3D 轨迹上直接点选拖拽）")
        self.tm_slider.valueChanged.connect(self._on_tm_slider_changed)
        lay.addWidget(self.tm_slider, 1)

        self.tm_time_lbl = QLabel("0.000s / 0.000s")
        self.tm_time_lbl.setFont(mono_font(9, QFont.Bold))
        self.tm_time_lbl.setMinimumWidth(148)
        self.tm_time_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.tm_time_lbl)

        self.tm_speed_cb = QComboBox()
        self.tm_speed_cb.setFocusPolicy(Qt.NoFocus)
        for lbl, spd in (("0.25×", 0.25), ("0.5×", 0.5), ("1×", 1.0), ("2×", 2.0), ("5×", 5.0)):
            self.tm_speed_cb.addItem(lbl, spd)
        self.tm_speed_cb.setCurrentIndex(2)
        self.tm_speed_cb.setFixedWidth(72)
        self.tm_speed_cb.currentIndexChanged.connect(self._on_tm_speed_changed)
        lay.addWidget(self.tm_speed_cb)

        self.tm_collapse_btn = QPushButton("收起")
        self.tm_collapse_btn.setFocusPolicy(Qt.NoFocus)
        self.tm_collapse_btn.setCursor(Qt.PointingHandCursor)
        self.tm_collapse_btn.setFixedHeight(28)
        self.tm_collapse_btn.setStyleSheet("padding: 4px 12px;")
        self.tm_collapse_btn.setToolTip("退出历史回放并收起回放栏")
        self.tm_collapse_btn.clicked.connect(lambda: self._exit_replay(hide_bar=True))
        lay.addWidget(self.tm_collapse_btn)

        self._sync_tm_theme()
        return bar

    def _sync_tm_theme(self) -> None:
        if not hasattr(self, "tm_bar"):
            return
        cfg = self.cfg
        is_dark = cfg.get("theme", "dark") == "dark"
        bg = cfg.get("head_bg", "#191E2B" if is_dark else "#D5DBE8")
        border = cfg.get("border", "#3E4761" if is_dark else "#9EA8BE")
        fg = cfg.get("fg", "#E6EAF4" if is_dark else "#181C26")
        on_primary = cfg.get("on_primary", "#062B66" if is_dark else "#FFFFFF")
        self.tm_bar.setStyleSheet(
            f"QFrame#tmBar {{ background-color: {bg}; border-top: 1px solid {border}; }}"
        )
        self.tm_prev_btn.setIcon(make_step_icon(fg, forward=False))
        self.tm_next_btn.setIcon(make_step_icon(fg, forward=True))
        self.tm_play_btn.setIcon(
            make_pause_icon(on_primary) if self._replay_playing else make_play_icon(on_primary)
        )
        tm_col = "#C084FC" if is_dark else "#7C3AED"
        if self._replay_active:
            self.tm_badge.setText("REPLAY")
            self.tm_badge.setStyleSheet(
                f"font-size: 8pt; font-weight: 700; padding: 2px 7px; border-radius: 6px; "
                f"color: {tm_col}; background-color: {hex_to_rgba(tm_col, 42)};"
            )
        else:
            ok_col = cfg.get("ok", "#7AD49B")
            self.tm_badge.setText("LIVE")
            self.tm_badge.setStyleSheet(
                f"font-size: 8pt; font-weight: 700; padding: 2px 7px; border-radius: 6px; "
                f"color: {ok_col}; background-color: {hex_to_rgba(ok_col, 32)};"
            )

    def _get_watch_item(self, name: str) -> WatchItem | None:
        nm = (name or "").strip()
        if not nm:
            return None
        return next((w for w in self.watch if w.var.name == nm), None)

    def _replay_state_tuple(self) -> tuple[bool, float | None]:
        return (bool(self._replay_active and self._replay_t is not None), self._replay_t)

    def _values_at_time(self, name: str, t: float):
        it = self._get_watch_item(name)
        if it is not None:
            vals = values_at(it, t, interpolate=False)
            if vals is not None:
                return vals
        return self._child_last_vals.get(name)

    def _refresh_tm_controls(self) -> None:
        bounds = watch_time_bounds(self.watch)
        if bounds is None:
            self.tm_time_lbl.setText("0.000s / 0.000s")
            self.tm_slider.blockSignals(True)
            self.tm_slider.setValue(0)
            self.tm_slider.blockSignals(False)
            self._sync_tm_theme()
            return
        t0, t1 = bounds
        cur_t = self._replay_t if (self._replay_active and self._replay_t is not None) else t1
        cur_t = max(t0, min(t1, cur_t))
        span = t1 - t0
        sval = 10000 if span <= 1e-12 else int(round((cur_t - t0) / span * 10000.0))
        self.tm_slider.blockSignals(True)
        self.tm_slider.setValue(max(0, min(10000, sval)))
        self.tm_slider.blockSignals(False)
        self.tm_time_lbl.setText(f"{cur_t:.3f}s / {t1:.3f}s")
        self._sync_tm_theme()

    def _show_replay_bar(self) -> None:
        """Auto-reveal the Time Machine bar on pause or stop when recorded samples exist."""
        if watch_time_bounds(self.watch) is None:
            return
        self.tm_bar.setVisible(True)
        self._refresh_tm_controls()

    def _on_tm_slider_changed(self, value: int) -> None:
        bounds = watch_time_bounds(self.watch)
        if bounds is None:
            return
        t0, t1 = bounds
        t = t0 + (t1 - t0) * (max(0, min(10000, int(value))) / 10000.0)
        self._seek_replay_time(t, ensure_wave_visible=True)

    def _on_tm_speed_changed(self) -> None:
        spd = self.tm_speed_cb.currentData()
        if spd is not None:
            self._replay_speed = max(0.1, float(spd))

    def _set_replay_playing(self, playing: bool) -> None:
        want = bool(playing)
        if want:
            bounds = watch_time_bounds(self.watch)
            if bounds is None:
                self._log("暂无可回放的历史采样数据，请先点击「运行」采集", "info")
                self._replay_playing = False
                self._replay_timer.stop()
                self._refresh_tm_controls()
                return
            if not self._replay_active or self._replay_t is None or self._replay_t >= bounds[1] - 1e-6:
                self._seek_replay_time(bounds[0], ensure_wave_visible=True)
            self._replay_playing = True
            self._replay_last_wall = time.monotonic()
            self._replay_timer.start()
        else:
            self._replay_playing = False
            self._replay_timer.stop()
        self._refresh_tm_controls()

    def _toggle_replay_play(self) -> None:
        self._set_replay_playing(not self._replay_playing)

    def _step_replay_sample(self, direction: int) -> None:
        self._set_replay_playing(False)
        ref = max((w for w in self.watch if w.sample_count > 0), key=lambda w: w.sample_count, default=None)
        if ref is None:
            self._log("暂无可步进的历史采样点", "info")
            return
        ts = ref.times_view()
        n = len(ts)
        if n == 0:
            return
        cur_t = self._replay_t if (self._replay_active and self._replay_t is not None) else float(ts[-1])
        if direction < 0:
            idx = int(np.searchsorted(ts, cur_t, side="left")) - 1
        else:
            idx = int(np.searchsorted(ts, cur_t, side="right"))
        idx = max(0, min(n - 1, idx))
        self._seek_replay_time(float(ts[idx]), ensure_wave_visible=True)

    def _seek_replay_time(
        self,
        t: float,
        ensure_wave_visible: bool = True,
        from_view: object | None = None,
    ) -> None:
        bounds = watch_time_bounds(self.watch)
        if bounds is None:
            self._log("暂无可回放的历史采样数据，请先点击「运行」采集一段波形", "info")
            return
        rt = max(bounds[0], min(bounds[1], float(t)))
        self._replay_active = True
        self._replay_t = rt
        self.tm_bar.setVisible(True)
        self._refresh_tm_controls()

        for wv in self._all_views(WaveView):
            wv.set_replay_state(
                True, rt,
                ensure_visible=(ensure_wave_visible and wv is not from_view and wv.canvas is not from_view),
            )
        for pv in self._all_views(PoseView):
            pv.canvas.update()
        for xv in self._all_views(XYPlotView):
            xv.set_replay_state(True, rt)

        by_name: dict = {}
        c_snaps: list = []
        for w in self.watch:
            vals = values_at(w, rt, interpolate=False)
            if vals is not None:
                by_name[w.var.name] = (vals, b"")
                if w.is_sub:
                    c_snaps.append((w.var.name, vals, b""))
        if by_name:
            self.hud.update_values(by_name, c_snaps)

    def _on_replay_timer(self) -> None:
        if not self._replay_playing:
            return
        bounds = watch_time_bounds(self.watch)
        if bounds is None:
            self._set_replay_playing(False)
            return
        now = time.monotonic()
        dt = max(0.001, min(0.1, now - self._replay_last_wall))
        self._replay_last_wall = now
        cur = bounds[0] if self._replay_t is None else self._replay_t
        nxt = cur + dt * self._replay_speed
        if nxt >= bounds[1]:
            self._seek_replay_time(bounds[1], ensure_wave_visible=True)
            self._set_replay_playing(False)
            return
        self._seek_replay_time(nxt, ensure_wave_visible=True)

    def _exit_replay(self, hide_bar: bool = False) -> None:
        self._replay_timer.stop()
        self._replay_playing = False
        was_active = self._replay_active
        self._replay_active = False
        self._replay_t = None
        self._pose_var_cache.clear()
        if hide_bar:
            self.tm_bar.setVisible(False)
        self._refresh_tm_controls()
        if was_active:
            for wv in self._all_views(WaveView):
                wv.set_replay_state(False, None)
            for xv in self._all_views(XYPlotView):
                xv.set_replay_state(False, None)
            for pv in self._all_views(PoseView):
                pv.canvas.update()
            by_name = {w.var.name: (w.last_vals, w.last_raw) for w in self.watch if w.last_vals or w.last_raw}
            c_snaps = [(cid, vals, b"") for cid, vals in self._child_last_vals.items()]
            self.hud.update_values(by_name, c_snaps)

    # ------------------------------------------------------------------ Polling
    def _flush_queued_batches(self) -> None:
        """Discard stale queued sample batches on pause/resume or restart while keeping logs."""
        kept_logs: list[tuple] = []
        while True:
            try:
                msg = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(msg, tuple) and msg and msg[0] == "log":
                kept_logs.append(msg)
        for msg in kept_logs:
            self._queue.put(msg)

    def _start_polling(self) -> None:
        if self._running:
            return
        if self.backend is None or not self.backend.connected:
            show_message_box(self, "information", "提示", "请先连接设备")
            return
        if self._stop_event is not None:
            self._stop_event.set()
        prev_t = self._thread
        if prev_t is not None and prev_t.is_alive():
            prev_t.join(timeout=0.5)
        self._thread = None
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        if hasattr(self.backend, "is_halted") and self.backend.is_halted():
            try:
                self.backend.resume_core()
            except Exception as exc:  # noqa: BLE001
                self._log(f"恢复 MCU 运行失败: {exc}", "warn")
        if hasattr(self.backend, "reset_clock"):
            self.backend.reset_clock()
        self._sync_view_watches(sync_ui=False)
        self._exit_replay(hide_bar=True)
        self._clear_plots()
        self._sync_hud_and_views()
        self._running = True
        self._paused = False
        self._pause_t0 = None
        self._pause_epoch += 1
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        for pv in self._all_views(PoseView):
            pv.set_paused(False)
        self._t0 = time.monotonic()
        self._poll_val = max(0.1, float(self.poll_ms))
        self._smp_t0 = time.monotonic()
        self._smp_n = 0
        self._smp_last = 0
        self._acq_mode = ""
        self._skip_count = 0
        self._skip_warned = False
        self._last_sample_t = 0.0
        self._rtt_stream_t_offset = None
        self._last_hud_upd = 0.0
        self._last_wave_draw = 0.0
        self._last_pose_draw = 0.0
        self._last_aux_draw = 0.0
        self._wave_dirty = False
        self._pose_dirty = False
        self._aux_dirty = False
        self._run_id += 1
        stop_event = threading.Event()
        self._stop_event = stop_event
        self._thread = threading.Thread(
            target=self._poll_loop, args=(self._run_id, stop_event), daemon=True
        )
        self._thread.start()
        # 8 ms (125 Hz) coalesces more frames per drain pass and halves GUI GIL wakeups vs 250 Hz
        self._drain_timer.start(8)
        self.start_btn.setEnabled(False)
        self.pause_btn.setEnabled(True)
        self._sync_pause_btn()
        self.stop_btn.setEnabled(True)
        self._status_text = "采集中"
        self._update_status_bar()

    def _sync_pause_btn(self) -> None:
        if self._paused:
            self.pause_btn.setIcon(QIcon())
            self.pause_btn.setText("▶ 恢复")
        else:
            self.pause_btn.setIcon(make_pause_icon(self.cfg.get("fg", "#E2E6F2")))
            self.pause_btn.setIconSize(QSize(13, 13))
            self.pause_btn.setText("暂停")

    def _toggle_pause(self) -> None:
        if self.backend is None or not self.backend.connected:
            return
        target_pause = not self._paused
        if target_pause:
            self._pause_epoch += 1
            self._paused = True
            self._pause_t0 = time.monotonic()
            for pv in self._all_views(PoseView):
                pv.set_paused(True)
            detail = ""
            if hasattr(self.backend, "halt_core"):
                try:
                    _ok, detail = self.backend.halt_core()
                except Exception as exc:  # noqa: BLE001
                    self._paused = False
                    self._pause_t0 = None
                    self._pause_epoch += 1
                    for pv in self._all_views(PoseView):
                        pv.set_paused(False)
                    self._log(f"暂停 MCU 内核失败: {exc}", "error")
                    show_message_box(self, "warning", "暂停失败", str(exc))
                    return
            self._flush_queued_batches()
            self._status_text = f"MCU 已暂停 ({detail})" if detail else "MCU 已暂停 (Halt)"
            self._log(f"MCU 内核已暂停{f' ({detail})' if detail else ''}", "warn")
            self._show_replay_bar()
        else:
            if hasattr(self.backend, "resume_core"):
                try:
                    self.backend.resume_core()
                except Exception as exc:  # noqa: BLE001
                    self._log(f"恢复 MCU 运行失败: {exc}", "error")
                    show_message_box(self, "warning", "恢复失败", str(exc))
                    return
            # Discard any pre-halt queued batches before re-anchoring timeline to last plotted sample
            self._flush_queued_batches()
            if self._running:
                self._t0 = time.monotonic() - max(0.0, float(self._last_sample_t))
            if self._pause_t0 is not None:
                dt = max(0.0, time.monotonic() - self._pause_t0)
                for pv in self._all_views(PoseView):
                    pv.shift_trails(dt)
                self._pause_t0 = None
            self._pause_epoch += 1
            self._paused = False
            self._pose_var_cache.clear()
            self._child_last_vals.clear()
            self._exit_replay(hide_bar=True)
            for pv in self._all_views(PoseView):
                pv.set_paused(False)
            self._smp_t0 = time.monotonic()
            self._smp_n = 0
            self._status_text = "采集中" if self._running else "已连接 · 就绪"
            self._log("MCU 内核已恢复运行", "ok")
        self._sync_pause_btn()
        self._update_status_bar()

    def _on_reset_click(self) -> None:
        if not self._backend_connected():
            return
        pos = self.reset_btn.mapToGlobal(self.reset_btn.rect().bottomLeft())
        self.reset_menu.exec(pos)

    def reset_mcu(self, halt: bool = False) -> bool:
        """Issue a single-shot MCU reset via active backend (``halt=False`` Run, ``halt=True`` Halt)."""
        if self.backend is None or not self.backend.connected:
            return False
        self._exit_replay(hide_bar=True)
        if halt:
            self._pause_epoch += 1
            was_paused = self._paused
            self._paused = True
            self._pause_t0 = time.monotonic()
            for pv in self._all_views(PoseView):
                pv.set_paused(True)
            try:
                _ok, detail = self.backend.reset_core(halt=True)
            except Exception as exc:  # noqa: BLE001
                self._paused = was_paused
                self._pause_t0 = None if not was_paused else self._pause_t0
                self._pause_epoch += 1
                for pv in self._all_views(PoseView):
                    pv.set_paused(was_paused)
                self._log(f"MCU Reset & Halt 失败: {exc}", "error")
                show_message_box(self, "warning", "复位失败", str(exc))
                return False
            self._flush_queued_batches()
            self._pose_var_cache.clear()
            self._child_last_vals.clear()
            self._sync_pause_btn()
            self._status_text = f"MCU 复位暂停 ({detail})" if detail else "MCU 复位暂停 (Halt)"
            self._update_status_bar()
            self._log(f"MCU 复位并停在入口{f' ({detail})' if detail else ''}", "warn")
            return True

        try:
            _ok, detail = self.backend.reset_core(halt=False)
        except Exception as exc:  # noqa: BLE001
            self._log(f"MCU Reset & Run 失败: {exc}", "error")
            show_message_box(self, "warning", "复位失败", str(exc))
            return False
        self._flush_queued_batches()
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        if self._paused:
            if self._running:
                self._t0 = time.monotonic() - max(0.0, float(self._last_sample_t))
            if self._pause_t0 is not None:
                dt = max(0.0, time.monotonic() - self._pause_t0)
                for pv in self._all_views(PoseView):
                    pv.shift_trails(dt)
                self._pause_t0 = None
            self._pause_epoch += 1
            self._paused = False
            for pv in self._all_views(PoseView):
                pv.set_paused(False)
            self._smp_t0 = time.monotonic()
            self._smp_n = 0
        self._sync_pause_btn()
        self._status_text = "采集中" if self._running else "已复位运行"
        self._update_status_bar()
        self._log(f"MCU 已复位并运行{f' ({detail})' if detail else ''}", "ok")
        return True

    def diagnose_fault(self, scenario: str = "") -> FaultReport:
        """Read Cortex-M SCB/CPU registers and stacked frame, and correlate with ELF."""
        if self.backend is None or not self.backend.connected:
            raise RuntimeError("请先连接探针或 Mock 后台后再执行 Fault 诊断")
        snap = self.backend.read_fault_context(scenario=scenario)
        report = analyze_fault_snapshot(
            snap,
            elf_path=self.elf_path,
            device=self.device_name,
            symbols=self.symbols,
        )
        # Keep UI pause state synchronized if target stayed halted due to captured fault (or Mock scenario)
        if report.halted != self._paused:
            if report.halted:
                self._pause_epoch += 1
                self._paused = True
                self._pause_t0 = time.monotonic()
                for pv in self._all_views(PoseView):
                    pv.set_paused(True)
                self._status_text = "MCU 已暂停 (Fault)"
            else:
                if self._running:
                    self._t0 = time.monotonic() - max(0.0, float(self._last_sample_t))
                if self._pause_t0 is not None:
                    dt = max(0.0, time.monotonic() - self._pause_t0)
                    for pv in self._all_views(PoseView):
                        pv.shift_trails(dt)
                    self._pause_t0 = None
                self._pause_epoch += 1
                self._paused = False
                for pv in self._all_views(PoseView):
                    pv.set_paused(False)
                self._status_text = "采集中" if self._running else "已连接 · 就绪"
            self._sync_pause_btn()
            self._update_status_bar()
        level = "warn" if report.in_fault else "ok"
        self._log(f"Fault 诊断: {report.summary}", level)
        return report

    def _open_fault_diagnosis(self) -> None:
        if not self._backend_connected():
            show_message_box(self, "information", "提示", "请先连接调试探针或 Mock 后台再执行故障诊断。")
            return
        try:
            report = self.diagnose_fault()
        except Exception as exc:  # noqa: BLE001
            self._log(f"Fault 诊断失败: {exc}", "error")
            show_message_box(self, "warning", "诊断失败", str(exc))
            return
        is_mock = isinstance(self.backend, MockBackend)
        if self._fault_dlg is None:
            self._fault_dlg = FaultDiagnosisDialog(
                self,
                self.cfg,
                report,
                is_mock=is_mock,
                on_rediagnose=self.diagnose_fault,
                on_jump_memory=self._jump_to_memory,
            )
        else:
            if is_mock != bool(self._fault_dlg.mock_cb is not None):
                self._fault_dlg.close()
                self._fault_dlg = FaultDiagnosisDialog(
                    self,
                    self.cfg,
                    report,
                    is_mock=is_mock,
                    on_rediagnose=self.diagnose_fault,
                    on_jump_memory=self._jump_to_memory,
                )
            else:
                self._fault_dlg.set_report(report)
        if self._fault_dlg.mock_cb is not None and isinstance(self.backend, MockBackend):
            idx = self._fault_dlg.mock_cb.findData(getattr(self.backend, "_fault_kind", "healthy"))
            if idx >= 0:
                self._fault_dlg.mock_cb.setCurrentIndex(idx)
        g = self.frameGeometry()
        self._fault_dlg.move(
            g.x() + max(20, (g.width() - self._fault_dlg.width()) // 2),
            g.y() + max(20, (g.height() - self._fault_dlg.height()) // 2),
        )
        self._fault_dlg.show()
        self._fault_dlg.raise_()

    def _stop_polling(self) -> None:
        was_running = self._running
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        self._drain_timer.stop()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=0.8)
        self._thread = None
        if self._paused and self.backend is not None and self.backend.connected:
            if hasattr(self.backend, "resume_core"):
                try:
                    self.backend.resume_core()
                except Exception:  # noqa: BLE001
                    pass
        self._pause_epoch += 1
        self._paused = False
        self._pause_t0 = None
        self._flush_queued_batches()
        for pv in self._all_views(PoseView):
            pv.set_paused(False)
        self._acq_mode = ""
        connected = self.backend is not None and self.backend.connected
        self.start_btn.setEnabled(connected)
        self.pause_btn.setEnabled(connected)
        self._sync_pause_btn()
        self.stop_btn.setEnabled(False)
        if connected:
            self._status_text = "已停止 · 已连接"
            if was_running:
                self._log("已停止采集（保持探针连接）", "info")
        else:
            self._status_text = "就绪"
        if was_running:
            self._show_replay_bar()
        self._update_status_bar()

    def _stop_session(self) -> None:
        self._stop_polling()
        for sv in self._all_views(SvdPeripheralView):
            sv.cleanup()
            sv.auto_chk.setChecked(False)
        for mv in self._all_views(MemoryHexView):
            mv.cleanup()
            mv.auto_chk.setChecked(False)
        for rv in self._all_views(RttTerminalView):
            rv.cleanup()
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        if self.backend is not None:
            try:
                if self.backend.connected and hasattr(self.backend, "is_halted") and self.backend.is_halted():
                    self.backend.resume_core()
            except Exception:  # noqa: BLE001
                pass
            self.backend.disconnect()
            self.backend = None
        self._clear_plots()
        self._last_sample_t = 0.0
        self._smp_n = 0
        self._smp_last = 0
        self._sync_hud_and_views()
        if self._fault_dlg is not None and self._fault_dlg.isVisible():
            self._fault_dlg.close()
        self.start_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.reset_btn.setEnabled(False)
        self.diag_btn.setEnabled(False)
        self._sync_pause_btn()
        self._status_text = "就绪"
        self.conn_btn.setObjectName("primary")
        self.conn_btn.setText("连接 ▾")
        self.conn_btn.style().unpolish(self.conn_btn)
        self.conn_btn.style().polish(self.conn_btn)
        self._update_status_bar()

    @staticmethod
    def _belongs_to_var_names(cid: str, root_names: set[str]) -> bool:
        if not root_names:
            return False
        if cid in root_names:
            return True
        bare = cid.lstrip("*")
        if bare in root_names:
            return True
        return any(
            cid.startswith((off + "[", off + ".", off + "->"))
            or bare.startswith((off + "[", off + ".", off + "->"))
            or cid.startswith(f"(*{off})")
            for off in root_names
        )

    def _live_watch_vars_locked(self) -> tuple[list[Var], list[tuple[str, Var]]]:
        """Return live (non-offline, non-missing, non-virtual-stream) watch roots and expanded HUD children."""
        skip_names = {
            w.var.name
            for w in self.watch
            if getattr(w, "_offline", False)
            or getattr(w, "_missing_sym", False)
            or getattr(w, "_rtt_stream", False)
        }
        roots = [
            w.var for w in self.watch
            if w.var.total_bytes > 0 and w.var.name not in skip_names
        ]
        root_names = {v.name for v in roots}
        child_pairs = [
            (cid, v) for cid, v in self._child_vars.items()
            if cid not in root_names and v.total_bytes > 0
            and not self._belongs_to_var_names(cid, skip_names)
        ]
        return roots, child_pairs

    def _snapshot_read_plan(
        self,
    ) -> tuple[tuple, list[Var], list[Var], list[Var], set[str], set[str], list[ReadRegion]]:
        with self._state_lock:
            roots, child_pairs = self._live_watch_vars_locked()
        root_names = {v.name for v in roots}
        child_names = {cid for cid, _ in child_pairs}
        all_vars = roots + [v for _, v in child_pairs]
        static_vars = [v for v in all_vars if not v.is_dynamic_ptr]
        dynamic_vars = [v for v in all_vars if v.is_dynamic_ptr]
        key = tuple(
            (v.name, v.addr, v.total_bytes, v.deref_offsets, v.ptr_root, v.bit_offset, v.bit_size)
            for v in all_vars
        )
        static_regions = coalesce_read_regions(static_vars, max_gap=256, max_block_bytes=1024)
        return key, all_vars, static_vars, dynamic_vars, root_names, child_names, static_regions

    def _read_regions_raw(self, regions: list[ReadRegion]) -> list[bytes]:
        if not regions:
            return []
        try:
            raw_map = self.backend.read_regions(regions)
            return [raw_map[id(r)] for r in regions]
        except (TimeoutError, ConnectionError, OSError):
            return [b""] * len(regions)
        except Exception:  # noqa: BLE001
            blobs: list[bytes] = []
            for r in regions:
                try:
                    blobs.append(self.backend.read(r.addr, r.size))
                except (TimeoutError, ConnectionError, OSError):
                    return [b""] * len(regions)
                except Exception:  # noqa: BLE001
                    blobs.append(b"")
            return blobs

    def _poll_dynamic_vars(
        self,
        dynamic_vars: list[Var],
        static_vars: list[Var],
        static_snaps: list,
        static_csnaps: list,
        root_names: set[str],
        child_names: set[str],
    ) -> tuple[list, list, int]:
        """Resolve runtime pointer chains safely and coalesce target SWD reads."""
        if not dynamic_vars:
            return [], [], 0
        static_by_name = {v.name: v for v in static_vars}
        ptr_cache: dict[int, int] = {}
        for nm, _vals, raw in static_snaps + static_csnaps:
            sv = static_by_name.get(nm)
            if sv is not None and sv.is_ptr and len(raw) >= 4:
                ptr_cache[sv.addr] = int.from_bytes(raw[:4], "little")

        def _safe_read_ptr(addr: int, sz: int) -> bytes:
            try:
                return self.backend.read(addr, sz)
            except Exception:  # noqa: BLE001
                return b""

        proxies: list[Var] = []
        for dv in dynamic_vars:
            taddr = resolve_pointer_var_addr(dv, _safe_read_ptr, ptr_cache=ptr_cache)
            if taddr is not None:
                proxies.append(replace(dv, addr=taddr))

        dyn_regions = coalesce_read_regions(proxies, max_gap=256, max_block_bytes=1024) if proxies else []
        dyn_blobs = self._read_regions_raw(dyn_regions)
        dyn_snaps, dyn_csnaps = self._unpack_regions(dyn_regions, dyn_blobs, root_names, child_names)
        got_names = {n for n, _, _ in dyn_snaps} | {n for n, _, _ in dyn_csnaps}
        for dv in dynamic_vars:
            if dv.name not in got_names:
                if dv.name in root_names:
                    dyn_snaps.append((dv.name, [], b""))
                elif dv.name in child_names:
                    dyn_csnaps.append((dv.name, [], b""))
        return dyn_snaps, dyn_csnaps, len(dyn_regions)

    @staticmethod
    def _unpack_regions(
        regions: list[ReadRegion],
        raw_blobs: list[bytes],
        root_names: set[str],
        child_names: set[str],
    ) -> tuple[list, list]:
        snapshots = []
        child_snaps = []
        seen_root: set[str] = set()
        seen_child: set[str] = set()
        for region, blob in zip(regions, raw_blobs):
            for var, off in region.slices:
                end = off + var.total_bytes
                if end > len(blob):
                    continue
                raw = blob[off:end]
                try:
                    vals = unpack_value(var, raw)
                except Exception:  # noqa: BLE001
                    continue
                nm = var.name
                if nm in root_names and nm not in seen_root:
                    seen_root.add(nm)
                    snapshots.append((nm, vals, raw))
                elif nm in child_names and nm not in seen_child:
                    seen_child.add(nm)
                    child_snaps.append((nm, vals, raw))
        return snapshots, child_snaps

    def _poll_loop(self, run_id: int | None = None, stop_event: threading.Event | None = None) -> None:
        if run_id is None:
            run_id = self._run_id
        cached_key: tuple | None = None
        all_vars: list[Var] = []
        static_vars: list[Var] = []
        dynamic_vars: list[Var] = []
        root_names: set[str] = set()
        child_names: set[str] = set()
        regions: list[ReadRegion] = []
        hss_disabled = False
        hss_caps: dict | None = None
        hss_caps_queried = False
        hss_key: tuple | None = None
        hss_regions: list[ReadRegion] = []
        hss_logged = False
        hss_rate_bypass_logged = False
        hss_restarted_on_stall = False
        last_hss_data_mono = time.monotonic()
        hss_rate_win_t0 = time.monotonic()
        hss_rate_samples = 0
        swd_err_streak = 0
        swd_err_warned = False
        last_t = 0.0
        seen_pause_epoch = self._pause_epoch
        is_mock = isinstance(self.backend, MockBackend)
        is_jlink = isinstance(self.backend, JLinkBackend)
        pacer = PollPacer()
        last_period = max(0.0001, float(self._poll_val) / 1000.0)
        prev_switch_interval: float | None = None
        try:
            prev_switch_interval = sys.getswitchinterval()
            target_sw_int = 0.0001 if not is_mock else 0.0005
            if prev_switch_interval > target_sw_int:
                sys.setswitchinterval(target_sw_int)
        except Exception:  # noqa: BLE001
            prev_switch_interval = None

        def _should_stop() -> bool:
            return (stop_event is not None and stop_event.is_set()) or not self._running

        def _paused_or_epoch_changed() -> bool:
            return self._paused or seen_pause_epoch != self._pause_epoch

        pending_frames: list[tuple] = []
        pending_skips = 0
        pending_mode = ""
        pending_t0 = 0.0

        def _flush_pending() -> None:
            nonlocal pending_frames, pending_skips, pending_mode, pending_t0
            if not pending_frames:
                return
            while self._queue.qsize() > 4000 and not _should_stop() and not _paused_or_epoch_changed():
                time.sleep(0.005)
            if not _should_stop():
                self._queue.put(("batch", run_id, pending_frames, pending_mode, pending_skips))
            pending_frames = []
            pending_skips = 0
            pending_t0 = 0.0

        try:
            while not _should_stop():
                period = max(0.0001, float(self._poll_val) / 1000.0)
                if abs(period - last_period) > 1e-9:
                    _flush_pending()
                    last_period = period
                    pacer.reset()
                if _paused_or_epoch_changed():
                    _flush_pending()
                    if is_jlink and self.backend.hss_active:
                        self.backend.hss_stop()
                    hss_key = None
                    hss_restarted_on_stall = False
                    last_hss_data_mono = time.monotonic()
                    seen_pause_epoch = self._pause_epoch
                    last_t = max(0.0, float(self._last_sample_t))
                    pacer.reset()
                    if self._paused:
                        time.sleep(0.02)
                        continue

                with self._state_lock:
                    roots, child_pairs = self._live_watch_vars_locked()
                    cur_key = tuple(
                        (v.name, v.addr, v.total_bytes, v.deref_offsets,
                         v.ptr_root, v.bit_offset, v.bit_size)
                        for v in roots
                    ) + tuple(
                        (cid, v.addr, v.total_bytes, v.deref_offsets,
                         v.ptr_root, v.bit_offset, v.bit_size)
                        for cid, v in child_pairs
                    )
                if cur_key != cached_key:
                    (
                        cached_key, all_vars, static_vars, dynamic_vars,
                        root_names, child_names, regions,
                    ) = self._snapshot_read_plan()
                    if len(cur_key) != len(cached_key):
                        cached_key = cur_key

                if not regions and not dynamic_vars:
                    _flush_pending()
                    if is_jlink and self.backend.hss_active:
                        self.backend.hss_stop()
                        hss_key = None
                    pacer.reset()
                    time.sleep(0.02)
                    continue

                if dynamic_vars and is_jlink and self.backend.hss_active:
                    self.backend.hss_stop()
                    hss_key = None

                # Prefer SEGGER J-Link HSS hardware sampling when enabled, supported, & static
                if is_jlink and self.cfg.get("jlink_hss", True) and not hss_disabled and not dynamic_vars:
                    if not hss_caps_queried:
                        hss_caps_queried = True
                        hss_caps = self.backend.hss_get_caps()
                        if hss_caps is None:
                            hss_disabled = True
                            self._queue.put(
                                ("log", run_id, "当前 J-Link 不支持 HSS 接口，自动使用 SWD 块合并高速轮询", "info")
                            )
                    if not hss_disabled and hss_caps is not None:
                        max_freq = int(hss_caps.get("max_freq", 0) or 0)
                        target_hz = 1.0 / period
                        min_period_us = max(10, (1_000_000 + max_freq - 1) // max_freq) if max_freq > 0 else 10
                        period_us = max(min_period_us, int(round(period * 1_000_000.0)))
                        want_hss_key = (cached_key, period_us)
                        if max_freq > 0 and target_hz > max_freq * 1.05:
                            if self.backend.hss_active:
                                self.backend.hss_stop()
                            hss_key = None
                            if not hss_rate_bypass_logged:
                                hss_rate_bypass_logged = True
                                self._queue.put((
                                    "log",
                                    run_id,
                                    f"目标采样 {target_hz:.0f} Hz 高于探针 HSS 上限 ({max_freq} Hz)，已自动切换 SWD 块合并高速轮询",
                                    "info",
                                ))
                        elif not self.backend.hss_active or hss_key != want_hss_key:
                            cand_regions = regions
                            if len(cand_regions) > hss_caps["max_blocks"]:
                                cand_regions = coalesce_read_regions(all_vars, max_gap=256, max_block_bytes=1024)
                            if max_freq > 0 and max_freq <= 1000 and len(cand_regions) > 1:
                                if self.backend.hss_active:
                                    self.backend.hss_stop()
                                hss_key = None
                                hss_disabled = True
                                self._queue.put((
                                    "log",
                                    run_id,
                                    f"多变量 ({len(cand_regions)} 块) 超出低速探针 HSS 带宽上限 ({max_freq} Hz)，已自动切换 SWD 块合并轮询",
                                    "info",
                                ))
                            elif len(cand_regions) > hss_caps["max_blocks"]:
                                hss_disabled = True
                                self._queue.put((
                                    "log",
                                    run_id,
                                    f"观测连续块数 ({len(cand_regions)}) 超出 HSS 上限 ({hss_caps['max_blocks']})，已切换 SWD 块合并轮询",
                                    "info",
                                ))
                            elif _should_stop() or _paused_or_epoch_changed():
                                continue
                            else:
                                anchor = max(time.monotonic() - self._t0, last_t + 1e-6)
                                ok, err = self.backend.hss_start(
                                    [(r.addr, r.size) for r in cand_regions], period_us, t_anchor=anchor
                                )
                                if _should_stop() or _paused_or_epoch_changed():
                                    if ok and self.backend.hss_active:
                                        self.backend.hss_stop()
                                    hss_key = None
                                    continue
                                if not ok:
                                    hss_disabled = True
                                    self._queue.put(("log", run_id, f"{err}，自动切换为 SWD 块合并轮询", "warn"))
                                else:
                                    hss_regions = cand_regions
                                    hss_key = want_hss_key
                                    now_hss = time.monotonic()
                                    last_hss_data_mono = now_hss
                                    hss_rate_win_t0 = now_hss
                                    hss_rate_samples = 0
                                    if not hss_logged:
                                        hss_logged = True
                                        self._queue.put((
                                            "log",
                                            run_id,
                                            f"已启用 J-Link HSS 硬件定时采样 ({len(hss_regions)} 块 · {period_us} µs)",
                                            "ok",
                                        ))

                    if not hss_disabled and self.backend.hss_active:
                        if _should_stop() or _paused_or_epoch_changed():
                            continue
                        try:
                            batch = self.backend.hss_read()
                        except Exception as exc:  # noqa: BLE001
                            self.backend.hss_stop()
                            hss_disabled = True
                            self._queue.put(("log", run_id, f"HSS 读取中断 ({exc})，已切回 SWD 块合并轮询", "warn"))
                        else:
                            if _should_stop() or _paused_or_epoch_changed():
                                continue
                            if batch:
                                now_hss = time.monotonic()
                                last_hss_data_mono = now_hss
                                hss_restarted_on_stall = False
                                hss_rate_samples += len(batch)
                                frames = []
                                for t_s, block_parts in batch:
                                    if t_s < last_t:
                                        t_s = last_t
                                    last_t = t_s
                                    snaps, c_snaps = self._unpack_regions(
                                        hss_regions, block_parts, root_names, child_names
                                    )
                                    frames.append((t_s, snaps, c_snaps))
                                self._queue.put(("batch", run_id, frames, "HSS", 0))
                                if getattr(self.backend, "hss_glitch_count", 0) >= 5:
                                    self.backend.hss_stop()
                                    hss_key = None
                                    hss_disabled = True
                                    self._queue.put((
                                        "log",
                                        run_id,
                                        "检测到 HSS 时间戳异常跳变，已自动切换 SWD 块合并轮询",
                                        "warn",
                                    ))
                                    continue
                                rate_elapsed = now_hss - hss_rate_win_t0
                                if rate_elapsed >= 0.6:
                                    actual_hz = hss_rate_samples / rate_elapsed
                                    target_hss_hz = 1_000_000.0 / max(10, period_us)
                                    hss_rate_win_t0 = now_hss
                                    hss_rate_samples = 0
                                    if target_hss_hz >= 400.0 and actual_hz < max(150.0, target_hss_hz * 0.35):
                                        self.backend.hss_stop()
                                        hss_key = None
                                        hss_disabled = True
                                        self._queue.put((
                                            "log",
                                            run_id,
                                            f"HSS 实际速率过低 ({actual_hz:.0f} Hz < {target_hss_hz:.0f} Hz)，已自动切换 SWD 块合并轮询",
                                            "warn",
                                        ))
                                        continue
                                continue
                            stall_limit = max(0.12, min(8.0, period * 4.0))
                            if (time.monotonic() - last_hss_data_mono) >= stall_limit:
                                if not hss_restarted_on_stall:
                                    hss_restarted_on_stall = True
                                    self.backend.hss_stop()
                                    hss_key = None
                                    last_hss_data_mono = time.monotonic()
                                else:
                                    self.backend.hss_stop()
                                    hss_key = None
                                    hss_disabled = True
                                    self._queue.put((
                                        "log",
                                        run_id,
                                        "HSS 无样本返回（可能被暂停/恢复中断），已自动切回 SWD 块合并轮询",
                                        "warn",
                                    ))
                            else:
                                time.sleep(min(0.004, max(0.001, period * 0.5)))
                                continue
                            if not hss_disabled:
                                continue

                if _should_stop() or _paused_or_epoch_changed():
                    continue

                # Coalesced SWD block polling / Mock backend
                try:
                    self.backend.tick()
                except Exception:  # noqa: BLE001
                    pass

                t_before = time.monotonic()
                blobs = self._read_regions_raw(regions)
                if _should_stop() or _paused_or_epoch_changed():
                    continue
                if regions and all(not b for b in blobs):
                    _flush_pending()
                    t_after = time.monotonic()
                    swd_err_streak += 1
                    pacer.reset()
                    if swd_err_streak >= 10 and not swd_err_warned:
                        swd_err_warned = True
                        hint = (
                            "SWD 连续读取失败（若 J-Link 提示内存不足，请拔插 USB 重启探针）"
                            if is_jlink
                            else f"{getattr(self.backend, 'probe_tag', 'SWD')} 连续读取失败，请检查连线或重新连接探针"
                        )
                        self._queue.put(("log", run_id, hint, "error"))
                    time.sleep(max(0.01, min(0.05, period)))
                    continue
                snaps, c_snaps = self._unpack_regions(regions, blobs, root_names, child_names)
                dyn_rc = 0
                if dynamic_vars:
                    d_snaps, d_csnaps, dyn_rc = self._poll_dynamic_vars(
                        dynamic_vars, static_vars, snaps, c_snaps, root_names, child_names
                    )
                    snaps.extend(d_snaps)
                    c_snaps.extend(d_csnaps)
                t_after = time.monotonic()
                if _should_stop() or _paused_or_epoch_changed():
                    continue
                swd_err_streak = 0
                swd_err_warned = False
                t_s = max(last_t, ((t_before + t_after) * 0.5) - self._t0)
                last_t = t_s

                skip_inc, sleep_until = pacer.step(
                    t_before,
                    t_after,
                    period,
                    is_mock=is_mock,
                    adaptive=bool(self.cfg.get("adaptive_poll_pace", False)),
                )
                n_blocks = len(regions) + dyn_rc
                if is_mock:
                    mode_tag = "Mock"
                elif is_jlink:
                    mode_tag = f"SWD×{n_blocks}" + ("*" if dynamic_vars else "")
                else:
                    ptag = getattr(self.backend, "probe_tag", "SWD")
                    mode_tag = f"{ptag} · SWD×{n_blocks}" + ("*" if dynamic_vars else "")

                req_sleep = pacer.compute_sleep_s(sleep_until, time.monotonic(), period)
                if not pending_frames:
                    pending_t0 = t_after
                pending_frames.append((t_s, snaps, c_snaps))
                pending_skips += skip_inc
                pending_mode = mode_tag
                batch_cap = 4 if (not is_mock and period <= 0.001) else 1
                if (
                    len(pending_frames) >= batch_cap
                    or (t_after - pending_t0) >= 0.002
                    or req_sleep > 0.0
                ):
                    _flush_pending()

                if req_sleep > 0.0:
                    t_slp0 = time.monotonic()
                    time.sleep(req_sleep)
                    pacer.record_sleep(req_sleep, time.monotonic() - t_slp0, period)
        finally:
            _flush_pending()
            if prev_switch_interval is not None:
                try:
                    sys.setswitchinterval(prev_switch_interval)
                except Exception:  # noqa: BLE001
                    pass
            if is_jlink and self._run_id == run_id:
                self.backend.hss_stop()

    def _drain_queue(self) -> None:
        if not self._running:
            return
        if self._paused:
            self._flush_queued_batches()
            return
        last_by_name = None
        last_children = []
        mode_changed = False
        drain_t0 = time.monotonic()
        drained_msgs = 0
        try:
            while drained_msgs < 300:
                if drained_msgs > 0 and (time.monotonic() - drain_t0) >= 0.012:
                    break
                item_msg = self._queue.get_nowait()
                drained_msgs += 1
                kind = item_msg[0]
                if kind == "log":
                    if len(item_msg) >= 4:
                        if item_msg[1] != self._run_id:
                            continue
                        self._log(item_msg[2], item_msg[3])
                    else:
                        self._log(item_msg[1], item_msg[2])
                    continue
                if len(item_msg) >= 5:
                    _tag, rid, frames, acq_mode, skip_inc = item_msg
                    if rid != self._run_id:
                        continue
                else:
                    _tag, frames, acq_mode, skip_inc = item_msg
                if acq_mode != self._acq_mode:
                    self._acq_mode = acq_mode
                    mode_changed = True
                if skip_inc:
                    self._skip_count += skip_inc
                    mode_changed = True
                for t, snapshots, child_snaps in frames:
                    self._smp_n += 1
                    self._last_sample_t = t
                    by_name = {name: (vals, raw) for name, vals, raw in snapshots}
                    for w in self.watch:
                        got = by_name.get(w.var.name)
                        if got is not None:
                            if got[0] or not w.var.is_dynamic_ptr:
                                w.append_sample(t, got[0], got[1])
                            else:
                                w.last_vals = []
                                w.last_raw = b""
                    last_by_name = by_name
                    last_children = child_snaps
        except queue.Empty:
            pass

        now = time.monotonic()
        if now - self._smp_t0 >= 0.5:
            self._smp_last = int(round(self._smp_n / (now - self._smp_t0)))
            self._smp_n = 0
            self._smp_t0 = now
            self._update_status_bar()
        elif mode_changed:
            self._update_status_bar()

        if (
            self._skip_count >= 10
            and not self._skip_warned
            and not self.cfg.get("adaptive_poll_pace", False)
            and (self._smp_last > 0 or self._skip_count >= 30)
        ):
            self._skip_warned = True
            target_hz = 1000.0 / max(0.1, float(self._poll_val))
            meas = f"，当前实测 {self._smp_last} Hz" if self._smp_last > 0 else ""
            mode = self._acq_mode or "SWD"
            self._log(
                f"采样跟不上设定频率 (目标 {target_hz:.0f} Hz{meas}，累计跳拍 {self._skip_count}；{mode})："
                "可调高 SWD 时钟、适当降频、将观测变量相邻打包 (SWD×1)，或在目标配置启用「超限自动按探针极速采样」",
                "warn",
            )

        if last_by_name is not None:
            for cid, vals, _raw in last_children:
                if vals:
                    self._child_last_vals[cid] = vals
                else:
                    self._child_last_vals.pop(cid, None)
            self._wave_dirty = True
            if not self._replay_active:
                self._pose_dirty = True
            self._aux_dirty = True
            if now - self._last_hud_upd >= 1.0 / 30.0:
                self._last_hud_upd = now
                if self._replay_active:
                    self._refresh_tm_controls()
                else:
                    self.hud.update_values(last_by_name, last_children)

        self._render_dirty_views(now)

    def _render_dirty_views(self, now: float) -> None:
        """Render visible Wave/Pose/XY/FFT views respecting adaptive frame-rate gating."""
        vis_wins = (
            self.stage.visible_windows()
            if hasattr(self.stage, "visible_windows")
            else [sw for sw in self.stage.windows if not sw.minimized]
        )
        high_rate = bool(self._running and not self._paused and float(self._poll_val) <= 2.0)
        ultra_rate = bool(high_rate and float(self._poll_val) <= 1.0 and not isinstance(self.backend, MockBackend))
        vis_waves = [sw.content for sw in vis_wins if isinstance(sw.content, WaveView)]
        if vis_waves and self._wave_dirty:
            hz = max(1.0, min(1000.0, max(w.canvas.display_hz for w in vis_waves)))
            # Keep smooth <= 31/66 FPS (wave) / <= 22/31 FPS (3D) during >= 1000/500 Hz SWD acquisition to cut OpenGL GIL load
            min_w = 0.032 if ultra_rate else (0.015 if high_rate else 0.008)
            gate_w = max(min_w, (1.0 / hz) * (0.85 if hz > 100.0 else 0.90))
            if now - self._last_wave_draw >= gate_w:
                self._last_wave_draw = now
                self._wave_dirty = False
                for wv in vis_waves:
                    wv.canvas.update()

        vis_poses = [sw.content for sw in vis_wins if isinstance(sw.content, PoseView)]
        if vis_poses and self._pose_dirty:
            cost = max(p.canvas.pose_cost for p in vis_poses)
            if vis_waves and ultra_rate:
                min_p = 0.045
            elif vis_waves and high_rate:
                min_p = 0.032
            else:
                min_p = 0.016 if vis_waves else 0.008
            gate_p = max(min_p, min(0.25, cost * 1.10))
            if now - self._last_pose_draw >= gate_p:
                self._last_pose_draw = now
                self._pose_dirty = False
                for pv in vis_poses:
                    pv.canvas.update()

        vis_aux = [
            sw.content
            for sw in vis_wins
            if isinstance(sw.content, (XYPlotView, FFTView))
        ]
        if vis_aux and self._aux_dirty and now - self._last_aux_draw >= 0.013:
            self._last_aux_draw = now
            self._aux_dirty = False
            for av in vis_aux:
                av.canvas.update()

    def _ingest_rtt_stream_frames(
        self,
        timed_frames: list[tuple[float, list[float], bytes]],
        _decoder=None,
    ) -> None:
        """Ingest decoded binary RTT telemetry frames into virtual ``rtt.ch*`` watch channels."""
        if not timed_frames or self._paused or self._closing:
            return
        max_ch = max(len(vals) for _, vals, _ in timed_frames)
        if max_ch <= 0:
            return

        now = time.monotonic()
        existing_map = {w.var.name: w for w in self.watch}
        added_any = False
        ch_items: list[WatchItem] = []
        for idx in range(max_ch):
            ch_name = f"rtt.ch{idx}"
            it = existing_map.get(ch_name)
            if it is None:
                it = self._ensure_watch_var(Var(ch_name, 0, 4, "f32", 1))
                it._rtt_stream = True
                existing_map[ch_name] = it
                added_any = True
            elif not getattr(it, "_rtt_stream", False):
                it._rtt_stream = True
            ch_items.append(it)

        with self._state_lock:
            if self._rtt_stream_t_offset is None:
                if self._running and self._t0 > 0.0:
                    self._rtt_stream_t_offset = max(0.0, now - self._t0) - float(timed_frames[-1][0])
                elif self._last_sample_t > 0.0:
                    self._rtt_stream_t_offset = float(self._last_sample_t) + 1e-4 - float(timed_frames[0][0])
                else:
                    self._rtt_stream_t_offset = -float(timed_frames[0][0])

            offset = self._rtt_stream_t_offset
            last_by_name: dict[str, tuple[list, bytes]] = {}
            for t_raw, vals, _raw_pay in timed_frames:
                cand_t = float(t_raw) + offset
                t = max(self._last_sample_t + 1e-6 if self._last_sample_t > 0.0 else 0.0, cand_t)
                self._last_sample_t = t
                if not self._running:
                    self._smp_n += 1
                for idx, val in enumerate(vals):
                    fv = float(val)
                    raw_f = struct.pack("<f", fv)
                    it = ch_items[idx]
                    it.append_sample(t, [fv], raw_f)
                    last_by_name[it.var.name] = ([fv], raw_f)

        if added_any:
            self._sync_hud_and_views()

        self._wave_dirty = True
        if not self._replay_active:
            self._pose_dirty = True
        self._aux_dirty = True
        if now - self._last_hud_upd >= 1.0 / 30.0:
            self._last_hud_upd = now
            if self._replay_active:
                self._refresh_tm_controls()
            elif last_by_name:
                self.hud.update_values(last_by_name, [])
        self._render_dirty_views(now)

    # ------------------------------------------------------------------ Actions & Dialogs
    def _clear_plots(self) -> None:
        self._exit_replay(hide_bar=True)
        for item in self.watch:
            item.clear_samples()
        self._rtt_stream_t_offset = None
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        for pv in self._all_views(PoseView):
            pv.obj_trails.clear()
            pv.canvas.update()
        for wv in self._all_views(WaveView):
            wv.canvas.reset_view()
        for xv in self._all_views(XYPlotView):
            xv.canvas.update()
        for fv in self._all_views(FFTView):
            fv.canvas.reset_view()

    def _open_picker_for(
        self,
        on_pick_name,
        title: str = "选择观测变量",
        close_on_pick: bool = False,
    ) -> None:
        if self._picker_dlg is not None:
            try:
                self._picker_dlg.close()
            except Exception:  # noqa: BLE001
                pass
            self._picker_dlg = None

        dlg_holder: list[SymbolPaletteDialog] = []

        def _picked(var: Var) -> None:
            self._ensure_watch_var(var)
            on_pick_name(var.name)
            if close_on_pick and dlg_holder:
                dlg_holder[0].accept()

        dlg = SymbolPaletteDialog(
            self,
            get_symbols=self._picker_symbols,
            on_add_watch=_picked,
            on_bind_pose=self._bind_pose_var,
            get_cfg=lambda: self.cfg,
        )
        dlg_holder.append(dlg)
        dlg.setWindowTitle(title)
        self._picker_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        dlg.search_edit.setFocus()

    def _open_symbol_palette(self) -> None:
        if self._palette_dlg is None:
            self._palette_dlg = SymbolPaletteDialog(
                self,
                get_symbols=self._picker_symbols,
                on_add_watch=self._add_watch,
                on_bind_pose=self._bind_pose_var,
                get_cfg=lambda: self.cfg,
            )
        else:
            self._palette_dlg.refresh()
        self._palette_dlg.show()
        self._palette_dlg.raise_()
        self._palette_dlg.activateWindow()
        self._palette_dlg.search_edit.setFocus()

    def _open_history(self) -> None:
        if self._hist_dlg is None:
            self._hist_dlg = HistoryDialog(
                self,
                get_watch=lambda: self.watch,
                get_disp_hz=lambda: (
                    self.wave_view.canvas.display_hz if self.wave_view is not None else float(self.cfg.get("default_wave_hz", 200))
                ),
                on_export_csv=self._export_csv,
                on_import_csv=self._import_csv,
            )
        else:
            self._hist_dlg.refresh_vars()
            self._hist_dlg.refresh_table()
        self._hist_dlg.show()
        self._hist_dlg.raise_()

    def import_csv_path(self, path: str | Path) -> list[WatchItem]:
        """Load offline CSV/TSV samples into watch channels and open the Time Machine bar."""
        items, meta = import_watch_csv(
            path,
            palette=PALETTE,
            maxlen=None if not self._use_archive() else self._hist_limit(),
        )
        if self._running:
            self._stop_polling()
        self._exit_replay(hide_bar=True)
        self._pose_var_cache.clear()
        self._child_last_vals.clear()
        self._child_vars.clear()
        with self._state_lock:
            self.watch = list(items)
        self._color_idx = len(items)

        wave_views = self._all_views(WaveView)
        if not wave_views:
            sw_wave = self._spawn_component("wave")
            if isinstance(sw_wave.content, WaveView):
                wave_views = [sw_wave.content]
        imported_names = [it.var.name for it in items]
        dur = max(0.0, float(meta.get("duration", 0.0)))
        for wv in wave_views:
            wv.canvas.selected_vars = list(imported_names)
            wv.canvas.channel_subplot.clear()
            wv.canvas.channel_norm.clear()
            wv.canvas.clear_markers()
            wv.canvas.clear_fit_overlays()
            wv.canvas.reset_view()
            if dur > 600.0:
                wv.fit_chk.setChecked(True)
            else:
                wv.fit_chk.setChecked(False)
                span = max(0.2, min(600.0, dur * 1.04))
                wv.canvas.win_secs = span
                wv._sync_win_spin(span)

        for fv in self._all_views(FFTView):
            fv.canvas.selected_vars = imported_names[:4]
            fv.refresh_var_list()
            fv.canvas.reset_view()

        for pv in self._all_views(PoseView):
            pv.obj_trails.clear()

        self._sync_hud_and_views()
        by_name = {w.var.name: (w.last_vals, w.last_raw) for w in self.watch if w.last_vals or w.last_raw}
        if by_name:
            self.hud.update_values(by_name, [])
        if self._hist_dlg is not None:
            self._hist_dlg.refresh_vars()
            self._hist_dlg.refresh_table()

        self._show_replay_bar()
        if not self._backend_connected():
            self._status_text = f"已导入 CSV · {Path(path).name}"
        self._update_status_bar()
        self._log(
            f"导入 CSV: {Path(path).name} ({meta['vars']} 变量 · {meta['rows']} 行 · {meta['time_source']})",
            "ok",
        )
        return items

    def _import_csv(self) -> None:
        path = ask_open_file(
            self,
            "导入 CSV 采样数据",
            self._last_dir("csv"),
            "CSV / TSV (*.csv *.tsv *.txt);;所有文件 (*)",
        )
        if not path:
            return
        self._remember_dir(path, "csv")
        try:
            self.import_csv_path(path)
        except Exception as exc:  # noqa: BLE001
            self._log(f"导入 CSV 失败: {exc}", "error")
            show_message_box(self, "warning", "导入 CSV 失败", str(exc))

    def _export_csv(self) -> None:
        items = [w for w in self.watch if not w.var.is_struct]
        if not items or all(w.sample_count < 1 and not w._arch for w in items):
            show_message_box(self, "information", "提示", "暂无可导出样本")
            return
        default_path = str(Path(self._last_dir("csv")) / "Ozone_DataSampling.csv")
        path = ask_save_file(self, "导出 CSV", default_path, "CSV (*.csv);;所有文件 (*)")
        if not path:
            return
        self._remember_dir(path, "csv")
        mode = str(self.cfg.get("csv_mode", "raw"))
        prec = int(self.cfg.get("csv_precision", 9))
        n, mode_txt = export_watch_csv(path, items, mode=mode, precision=prec)
        self._log(f"导出 CSV: {Path(path).name} ({n} 行 · {mode_txt})", "ok")

    def start_update_check(
        self,
        interactive: bool = False,
        checker=None,
    ) -> None:
        """Start an asynchronous update check (silent when up-to-date unless interactive=True)."""
        if self._upd_checking:
            return
        self._upd_checking = True
        self._upd_result = None
        fn = checker or self._update_checker
        if interactive:
            self._log("正在检查软件更新…", "info")

        def _worker() -> None:
            info = fn()
            self._upd_result = (info, interactive)

        threading.Thread(target=_worker, daemon=True).start()
        self._upd_timer.start()

    def _poll_update_check(self) -> None:
        if self._upd_result is None:
            return
        self._upd_timer.stop()
        self._upd_checking = False
        info, interactive = self._upd_result
        self._upd_result = None
        self._handle_update_result(info, interactive=interactive)

    def _handle_update_result(self, info: UpdateInfo, interactive: bool = False) -> None:
        """Show UpdateDialog iff a newer version exists; stay silent on startup when up-to-date."""
        if info.error and not info.has_update:
            if interactive:
                self._log(f"检查更新失败: {info.error}", "warn")
                show_message_box(self, "warning", "检查更新失败", info.error)
            return

        if not info.has_update:
            if interactive:
                self._log(f"当前已是最新版本 v{info.current_version}", "ok")
                show_message_box(
                    self,
                    "information",
                    "检查更新",
                    f"当前已是最新版本 (v{info.current_version})。",
                )
            return

        skipped = str(self.cfg.get("skipped_update_version") or "")
        if not interactive and info.target_id and info.target_id == skipped:
            return

        new_ver = info.latest_version or info.latest_commit or "新版"
        self._log(f"发现新版本: v{new_ver}", "warn")
        if self._update_dlg is not None and self._update_dlg.isVisible():
            self._update_dlg.raise_()
            return
        dlg = UpdateDialog(
            self,
            self.cfg,
            info,
            on_apply_fn=self._update_applier,
            on_restart_fn=self._update_restarter,
            on_skip_fn=self._on_skip_update,
        )
        g = self.frameGeometry()
        cx = g.x() + max(20, (g.width() - dlg.width()) // 2)
        cy = g.y() + max(20, (g.height() - dlg.height()) // 2)
        dlg.move(cx, cy)
        self._update_dlg = dlg
        dlg.open()

    def _on_skip_update(self, info: UpdateInfo) -> None:
        if info.target_id:
            self.cfg["skipped_update_version"] = info.target_id
            save_config(self.cfg)
            self._log(f"已跳过版本 {info.target_id} 的更新提醒", "info")

    def _restart_after_update(self) -> None:
        self._log("正在重启应用以应用更新…", "ok")
        self.close()
        restart_application()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _open_settings(self) -> None:
        first = self._settings_dlg is None
        if self._settings_dlg is None:
            self._settings_dlg = SettingsDialog(
                self,
                self.cfg,
                self._apply_cfg,
                self._log,
                on_check_update=lambda: self.start_update_check(interactive=True),
            )
        if first or not self._settings_dlg.isVisible():
            self._settings_dlg.reload_from_cfg()
            g = self.frameGeometry()
            cx = g.x() + max(20, (g.width() - self._settings_dlg.width()) // 2)
            cy = g.y() + max(20, (g.height() - self._settings_dlg.height()) // 2)
            self._settings_dlg.move(cx, cy)
        self._settings_dlg.sync_theme()
        self._settings_dlg.show()
        self._settings_dlg.raise_()

    def _auto_start_update_check(self) -> None:
        if not self._closing:
            self.start_update_check(interactive=False)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        self._startup_upd_timer.stop()
        self._replay_timer.stop()
        for dlg in (
            self._palette_dlg,
            self._picker_dlg,
            self._hist_dlg,
            self._settings_dlg,
            self._update_dlg,
            self._fault_dlg,
        ):
            if dlg is not None:
                try:
                    dlg.close()
                except Exception:  # noqa: BLE001
                    pass
        for menu in (self.conn_menu, self.reset_menu):
            try:
                menu.close()
            except Exception:  # noqa: BLE001
                pass
        self._stop_polling()
        self._dwarf_timer.stop()
        self._elf_watch_timer.stop()
        self._elf_debounce_timer.stop()
        self._elf_reload_timer.stop()
        self._upd_timer.stop()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=0.3)
        if self.backend is not None:
            try:
                self.backend.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.backend = None
        for sw in self.stage.windows:
            c = sw.content
            if hasattr(c, "cleanup"):
                try:
                    c.cleanup()
                except Exception:  # noqa: BLE001
                    pass
        # Always launch with a clean fresh workspace next time (explicit presets remain saved).
        self.cfg["workspace_windows"] = []
        self.cfg["active_preset"] = ""
        self.cfg["pose_objects"] = []
        save_config(self.cfg)
        super().closeEvent(event)


def _resolve_app_icon() -> QIcon | None:
    """Load the application icon (preferring multi-size .ico on Windows and .png elsewhere)."""
    assets = Path(__file__).resolve().parent.parent / "assets"
    candidates = (
        (assets / "icon.ico", assets / "icon.png", assets / "icon.svg")
        if os.name == "nt"
        else (assets / "icon.png", assets / "icon.svg", assets / "icon.ico")
    )
    for cand in candidates:
        if cand.is_file():
            icon = QIcon(str(cand))
            if not icon.isNull():
                return icon
    return None


def main() -> None:
    """CLI / GUI entry point for live-debug (PySide6)."""
    import argparse

    mp.freeze_support()

    parser = argparse.ArgumentParser(description="live_debug GUI")
    parser.add_argument("project_pos", nargs="?", default="", help="Optional .livedebug project file")
    parser.add_argument("--project", default="", help=".livedebug project file path")
    parser.add_argument("--elf", default="", help="ELF/AXF path")
    parser.add_argument("--device", default="STM32F407IG", help="Target MCU device name")
    parser.add_argument("--probe", default="", choices=["", *PROBE_ORDER], help="Debug probe backend")
    parser.add_argument("--probe-target", default="", help="Probe serial, OpenOCD cfg override, or host:port")
    parser.add_argument("--theme", default="", choices=["", "light", "dark"],
                        help="startup theme override")
    args = parser.parse_args()
    proj_path = str(args.project or "").strip()
    if not proj_path and str(args.project_pos or "").strip().lower().endswith(".livedebug"):
        proj_path = str(args.project_pos).strip()

    import sys

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SUT-DTS.LiveDebug")
        except Exception:  # noqa: BLE001
            pass

    app = QApplication(sys.argv)
    app.setApplicationName("live-debug")
    app.setApplicationDisplayName("Live Debug")
    app.setDesktopFileName("live-debug")
    app_icon = _resolve_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)
    win = LiveDebugMainWindow(
        elf_path=args.elf,
        device=args.device,
        theme_override=args.theme,
        project_path=proj_path,
        probe=args.probe,
        probe_target=args.probe_target,
    )
    win.show()
    sys.exit(app.exec())
