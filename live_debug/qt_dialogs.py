"""Material Design 3 overlays & dialogs: Target, Symbol Palette, History, Settings."""

from __future__ import annotations

from typing import Callable

import threading
import time

import numpy as np

from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QLineF, QModelIndex, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .backend import _SIZES, Var, format_values, format_var_values
from .fault import MOCK_FAULT_SCENARIOS, FaultReport
from .probes import (
    PROBE_DEFS,
    PROBE_ORDER,
    discover_connected_probes,
    normalize_probe_id,
)
from .core import (
    DARK_THEME,
    FIT_METHODS,
    LIGHT_THEME,
    THEME_PRESETS,
    WatchItem,
    _fmt_y,
    children_of,
    default_ui_font_family,
    expandable,
    extract_interval_xy,
    fit_interval_curve,
    fmt_dt_interval,
    hist_rate,
    save_config,
    type_label,
)
from .qt_hud import populate_pose_submenu
from .qt_plots import compute_fft_auto_range, compute_fft_spectrum, extract_significant_peaks
from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
    BackdropRefreshWatcher,
    DialogOpenAnimator,
    ask_open_file,
    ask_save_file,
    clear_frosted_cache,
    hex_to_rgba,
    invalidate_backdrop_caches,
    make_themed_menu,
    mono_font,
    paint_canvas_backdrop,
    paint_desktop_backdrop,
    paint_frosted_glass,
    repolish_widget_tree,
    show_message_box,
)
from .updater import UpdateApplyResult, UpdateInfo, apply_update


def _make_rate_spins(init_ms: float, min_w: int | None = None) -> tuple[QDoubleSpinBox, QDoubleSpinBox, QHBoxLayout]:
    """Create linked millisecond-period and Hz-frequency QDoubleSpinBoxes."""
    v_ms = max(0.10, min(5000.0, float(init_ms)))
    poll_spin = QDoubleSpinBox()
    poll_spin.setRange(0.10, 5000.0)
    poll_spin.setDecimals(2)
    poll_spin.setSingleStep(0.5)
    poll_spin.setSuffix(" ms")
    if min_w is not None:
        poll_spin.setMinimumWidth(min_w)
    poll_spin.setValue(v_ms)

    freq_spin = QDoubleSpinBox()
    freq_spin.setRange(0.2, 10000.0)
    freq_spin.setDecimals(1)
    freq_spin.setSingleStep(50.0)
    freq_spin.setSuffix(" Hz")
    if min_w is not None:
        freq_spin.setMinimumWidth(min_w)
    freq_spin.setValue(1000.0 / v_ms)

    def on_ms(val: float) -> None:
        freq_spin.blockSignals(True)
        freq_spin.setValue(1000.0 / max(0.10, float(val)))
        freq_spin.blockSignals(False)

    def on_hz(val: float) -> None:
        poll_spin.blockSignals(True)
        poll_spin.setValue(max(0.10, min(5000.0, 1000.0 / max(0.2, float(val)))))
        poll_spin.blockSignals(False)

    poll_spin.valueChanged.connect(on_ms)
    freq_spin.valueChanged.connect(on_hz)

    row = QHBoxLayout()
    row.addWidget(poll_spin, 1 if min_w is None else 0)
    row.addWidget(QLabel("≈"))
    row.addWidget(freq_spin, 1 if min_w is None else 0)
    if min_w is not None:
        row.addStretch(1)
    return poll_spin, freq_spin, row


class TargetPopover(QDialog):
    """Target/ELF/SWD configuration dialog with workspace presets and M3 file picker."""

    def __init__(
        self,
        parent: QWidget,
        get_state: Callable[[], dict],
        on_apply: Callable[[dict], None],
        last_dir: Callable[[str], str],
        remember_dir: Callable[[str, str], None],
        get_presets: Callable[[], dict[str, dict]] | None = None,
        active_preset: str = "",
        on_save_preset: Callable[[str, dict], None] | None = None,
        on_apply_preset: Callable[[str], None] | None = None,
        on_delete_preset: Callable[[str], None] | None = None,
        active_project: str = "",
        recent_projects: list[str] | None = None,
        on_open_project: Callable[[str | None], bool | None] | None = None,
        on_save_project: Callable[[dict], str | None] | None = None,
        on_clear_recent_projects: Callable[[], None] | None = None,
        on_reload_elf: Callable[[dict], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("目标与工程配置")
        self.setModal(True)
        self.setFixedWidth(568)
        self._dlg_anim = DialogOpenAnimator(self)
        self._on_apply = on_apply
        self._last_dir = last_dir
        self._remember_dir = remember_dir
        self._get_presets = get_presets or (lambda: {})
        self._on_save_preset = on_save_preset
        self._on_apply_preset = on_apply_preset
        self._on_delete_preset = on_delete_preset
        self._recent_projects = [str(p) for p in (recent_projects or []) if str(p).strip()]
        self._on_open_project = on_open_project
        self._on_save_project = on_save_project
        self._on_clear_recent_projects = on_clear_recent_projects
        self._on_reload_elf = on_reload_elf
        self._loading_preset = False
        self._preset_pending_apply = False

        st = get_state()
        init_mock = bool(st.get("mock", False))
        init_probe = normalize_probe_id(st.get("probe", ""), mock=init_mock)
        init_probe_target = str(st.get("probe_target", "") or "")
        self._last_hw_probe = init_probe if init_probe != "mock" else "jlink"
        self._syncing_probe = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)

        hdr = QLabel("目标与工程配置")
        hdr.setObjectName("section")
        lay.addWidget(hdr)

        form = QFormLayout()
        form.setSpacing(10)

        proj_row = QHBoxLayout()
        proj_row.setSpacing(6)
        self.proj_lbl = QLabel(Path(active_project).name if active_project else "未打开独立工程")
        self.proj_lbl.setToolTip(active_project or "可保存为可移植 .livedebug 工程文件，与团队共享调试布局")
        if not active_project:
            self.proj_lbl.setObjectName("muted")
        self.open_proj_btn = QPushButton("打开…")
        self.open_proj_btn.setAutoDefault(False)
        self.open_proj_btn.setEnabled(self._on_open_project is not None)
        self.open_proj_btn.clicked.connect(lambda: self._trigger_open_project(None))
        self.recent_proj_btn = QPushButton("最近 ▾")
        self.recent_proj_btn.setObjectName("ghost")
        self.recent_proj_btn.setAutoDefault(False)
        self.recent_proj_btn.setEnabled(self._on_open_project is not None)
        self.recent_proj_btn.clicked.connect(self._open_recent_projects_menu)
        self.save_proj_btn = QPushButton("另存为…")
        self.save_proj_btn.setAutoDefault(False)
        self.save_proj_btn.setEnabled(self._on_save_project is not None)
        self.save_proj_btn.clicked.connect(self._trigger_save_project)
        proj_row.addWidget(self.proj_lbl, 1)
        proj_row.addWidget(self.open_proj_btn)
        proj_row.addWidget(self.recent_proj_btn)
        proj_row.addWidget(self.save_proj_btn)
        form.addRow("工程档案", proj_row)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        self.preset_cb = QComboBox()
        self.preset_cb.setToolTip("工作区预设：包含目标 ELF/芯片/SWD、3D 模型与窗口/波形设置")
        preset_row.addWidget(self.preset_cb, 1)

        self.apply_preset_btn = QPushButton("应用")
        self.apply_preset_btn.setAutoDefault(False)
        self.apply_preset_btn.setToolTip("加载选中预设的目标配置与全部桌面组件")
        self.apply_preset_btn.clicked.connect(self._apply_selected_preset)
        preset_row.addWidget(self.apply_preset_btn)

        self.save_preset_btn = QPushButton("保存预设")
        self.save_preset_btn.setObjectName("primary")
        self.save_preset_btn.setAutoDefault(False)
        self.save_preset_btn.setToolTip("将当前目标参数、3D 物体及全部桌面组件与观测波形存为预设")
        self.save_preset_btn.clicked.connect(self._save_current_as_preset)
        preset_row.addWidget(self.save_preset_btn)

        self.del_preset_btn = QPushButton("删除")
        self.del_preset_btn.setObjectName("ghost")
        self.del_preset_btn.setAutoDefault(False)
        self.del_preset_btn.clicked.connect(self._delete_selected_preset)
        preset_row.addWidget(self.del_preset_btn)
        form.addRow("工作区预设", preset_row)

        elf_row = QHBoxLayout()
        self.elf_edit = QLineEdit(st["elf"])
        self.elf_edit.setPlaceholderText("固件 .elf / .axf")
        browse_b = QPushButton("浏览…")
        browse_b.setAutoDefault(False)
        browse_b.clicked.connect(self._browse_elf)
        self.reload_elf_btn = QPushButton("重载")
        self.reload_elf_btn.setObjectName("ghost")
        self.reload_elf_btn.setAutoDefault(False)
        self.reload_elf_btn.setToolTip("立即重新解析当前 ELF 符号表与 DWARF 布局并热更新地址")
        self.reload_elf_btn.setEnabled(
            self._on_reload_elf is not None and bool(st["elf"]) and not init_mock
        )
        self.reload_elf_btn.clicked.connect(self._trigger_reload_elf)
        elf_row.addWidget(self.elf_edit, 1)
        elf_row.addWidget(browse_b)
        elf_row.addWidget(self.reload_elf_btn)
        form.addRow("固件 ELF", elf_row)

        self.auto_reload_chk = QCheckBox("监听 ELF 变更并自动热重载符号与地址")
        self.auto_reload_chk.setChecked(bool(st.get("auto_reload_elf", True)))
        form.addRow("", self.auto_reload_chk)

        probe_row = QHBoxLayout()
        probe_row.setSpacing(6)
        self.probe_cb = QComboBox()
        for pid in PROBE_ORDER:
            self.probe_cb.addItem(PROBE_DEFS[pid]["label"], pid)
        p_idx = self.probe_cb.findData(init_probe)
        self.probe_cb.setCurrentIndex(max(0, p_idx))
        probe_row.addWidget(self.probe_cb, 1)

        self.scan_probes_btn = QPushButton("扫描")
        self.scan_probes_btn.setObjectName("ghost")
        self.scan_probes_btn.setAutoDefault(False)
        self.scan_probes_btn.setToolTip("自动扫描本机已连接的 J-Link / ST-Link / CMSIS-DAP / probe-rs 探针")
        self.scan_probes_btn.clicked.connect(self._scan_and_pick_probe)
        probe_row.addWidget(self.scan_probes_btn)
        form.addRow("调试探针", probe_row)

        self.probe_target_edit = QLineEdit(init_probe_target)
        form.addRow("探针地址 / SN", self.probe_target_edit)

        self.dev_cb = QComboBox()
        self.dev_cb.setEditable(True)
        self.dev_cb.addItems([
            "STM32F407IG", "STM32F407VG", "STM32F427IG",
            "STM32F103C8", "STM32F103ZE", "STM32G474RE",
            "STM32H723VG", "STM32H743VI", "nRF52840_xxAA",
            "RP2040", "Cortex-M4", "Cortex-M7",
        ])
        self.dev_cb.setCurrentText(st["device"])
        form.addRow("目标芯片", self.dev_cb)

        sr_row = QHBoxLayout()
        self.speed_spin = QSpinBox()
        self.speed_spin.setRange(100, 50000)
        self.speed_spin.setSingleStep(500)
        self.speed_spin.setSuffix(" kHz")
        self.speed_spin.setToolTip("SWD 时钟频率（线短接稳时调至 8000~12000 kHz 可降低读取耗时、减少跳拍）")
        self.speed_spin.setValue(int(st["speed"]))
        sr_row.addWidget(self.speed_spin, 1)
        form.addRow("SWD 时钟", sr_row)

        self.poll_spin, self.freq_spin, rate_row = _make_rate_spins(float(st["poll_ms"]))
        form.addRow("采样周期 / 频率", rate_row)

        self.adaptive_chk = QCheckBox("超限自动按探针极速采样 (关闭硬件上限跳拍告警)")
        self.adaptive_chk.setToolTip(
            "启用后，当目标频率高于当前 SWD 硬件与多块读取极限时，将按探针最高速率连续采样而不累计跳拍"
        )
        self.adaptive_chk.setChecked(bool(st.get("adaptive_poll_pace", False)))
        form.addRow("", self.adaptive_chk)

        self.mock_chk = QCheckBox("离线模拟 (Mock)")
        self.mock_chk.setChecked(init_probe == "mock")
        form.addRow("", self.mock_chk)
        lay.addLayout(form)

        self._refresh_presets(active_preset)
        self.preset_cb.currentIndexChanged.connect(self._on_preset_changed)
        self.probe_cb.currentIndexChanged.connect(self._on_probe_changed)
        self.mock_chk.toggled.connect(self._on_mock_toggled)
        self._sync_probe_ui()

        for sig in (
            self.elf_edit.textEdited,
            self.probe_cb.currentIndexChanged,
            self.probe_target_edit.textEdited,
            self.dev_cb.currentTextChanged,
            self.speed_spin.valueChanged,
            self.poll_spin.valueChanged,
            self.adaptive_chk.toggled,
            self.mock_chk.toggled,
        ):
            sig.connect(self._mark_manual_edit)

        self.elf_edit.textChanged.connect(self._sync_elf_reload_btn)
        self.mock_chk.toggled.connect(self._sync_elf_reload_btn)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_b = QPushButton("取消")
        cancel_b.setObjectName("ghost")
        cancel_b.setAutoDefault(False)
        cancel_b.clicked.connect(self.reject)
        ok_b = QPushButton("确定")
        ok_b.setObjectName("primary")
        ok_b.setAutoDefault(False)
        ok_b.clicked.connect(self._finish)
        btns.addWidget(cancel_b)
        btns.addWidget(ok_b)
        lay.addLayout(btns)

    def _sync_elf_reload_btn(self, *_args) -> None:
        can = (
            self._on_reload_elf is not None
            and bool(self.elf_edit.text().strip())
            and not self.mock_chk.isChecked()
        )
        self.reload_elf_btn.setEnabled(can)

    def _sync_probe_ui(self) -> None:
        pid = str(self.probe_cb.currentData() or "jlink")
        meta = PROBE_DEFS.get(pid, PROBE_DEFS["jlink"])
        self.probe_cb.setToolTip(meta["hint"])
        self.probe_target_edit.setPlaceholderText(meta["target_ph"])
        self.probe_target_edit.setToolTip(meta["hint"])
        is_mock = (pid == "mock")
        self.probe_target_edit.setEnabled(not is_mock)
        self.speed_spin.setEnabled(not is_mock)
        self.adaptive_chk.setEnabled(not is_mock)
        self._sync_elf_reload_btn()

    def _on_probe_changed(self, _idx: int) -> None:
        if self._syncing_probe:
            return
        self._syncing_probe = True
        try:
            pid = str(self.probe_cb.currentData() or "jlink")
            if pid != "mock":
                self._last_hw_probe = pid
            self.mock_chk.setChecked(pid == "mock")
            self._sync_probe_ui()
        finally:
            self._syncing_probe = False

    def _on_mock_toggled(self, checked: bool) -> None:
        if self._syncing_probe:
            return
        self._syncing_probe = True
        try:
            target_pid = "mock" if checked else (self._last_hw_probe or "jlink")
            idx = self.probe_cb.findData(target_pid)
            if idx >= 0:
                self.probe_cb.setCurrentIndex(idx)
            self._sync_probe_ui()
        finally:
            self._syncing_probe = False

    def _scan_and_pick_probe(self) -> None:
        p = self.parentWidget()
        cfg = getattr(p, "cfg", None) if p is not None else None
        menu = make_themed_menu(self, cfg if isinstance(cfg, dict) else None)
        found = discover_connected_probes()
        if not found:
            a = menu.addAction("(未检测到已接入的硬件调试探针)")
            a.setEnabled(False)
        else:
            counts: dict[str, int] = {}
            for item in found:
                counts[item.probe_type] = counts.get(item.probe_type, 0) + 1
            for item in found:
                multi = counts.get(item.probe_type, 0) > 1
                act = menu.addAction(
                    item.menu_label(),
                    lambda _chk=False, it=item, fill_sn=multi: self._apply_scanned_probe(it, fill_sn),
                )
                act.setToolTip(item.description or item.label)
        menu.exec(self.scan_probes_btn.mapToGlobal(self.scan_probes_btn.rect().bottomLeft()))

    def _apply_scanned_probe(self, item, fill_serial: bool = False) -> None:
        idx = self.probe_cb.findData(item.probe_type)
        if idx >= 0:
            self.probe_cb.setCurrentIndex(idx)
        # Only pre-fill serial when disambiguating multiple probes of the same type
        if fill_serial and item.serial:
            self.probe_target_edit.setText(item.serial)
        elif not self.probe_target_edit.text().strip():
            self.probe_target_edit.setText("")
        self._mark_manual_edit()

    def _mark_manual_edit(self, *_args) -> None:
        if not self._loading_preset:
            self._preset_pending_apply = False

    def _current_target_dict(self) -> dict:
        pid = str(self.probe_cb.currentData() or ("mock" if self.mock_chk.isChecked() else "jlink"))
        if self.mock_chk.isChecked():
            pid = "mock"
        return {
            "elf": self.elf_edit.text().strip(),
            "device": self.dev_cb.currentText().strip() or "STM32F407IG",
            "speed": int(self.speed_spin.value()),
            "poll_ms": float(self.poll_spin.value()),
            "mock": (pid == "mock"),
            "probe": pid,
            "probe_target": self.probe_target_edit.text().strip(),
            "auto_reload_elf": bool(self.auto_reload_chk.isChecked()),
            "adaptive_poll_pace": bool(self.adaptive_chk.isChecked()),
        }

    def _trigger_open_project(self, proj_path: str | None) -> None:
        if self._on_open_project is None:
            return
        res = self._on_open_project(proj_path)
        if res is not False and proj_path is not None:
            self.accept()
        elif res is True:
            self.accept()

    def _open_recent_projects_menu(self) -> None:
        p = self.parentWidget()
        cfg = getattr(p, "cfg", None) if p is not None else None
        menu = make_themed_menu(self, cfg if isinstance(cfg, dict) else None)
        if not self._recent_projects:
            a = menu.addAction("(暂无最近工程)")
            a.setEnabled(False)
        else:
            for rp in self._recent_projects[:10]:
                pp = Path(rp)
                act = menu.addAction(f"{pp.stem}  ({pp.parent.name or str(pp.parent)})", lambda x=rp: self._trigger_open_project(x))
                act.setToolTip(rp)
            if self._on_clear_recent_projects is not None:
                menu.addSeparator()
                menu.addAction("清空最近工程记录", self._clear_recent_projects)
        menu.exec(self.recent_proj_btn.mapToGlobal(self.recent_proj_btn.rect().bottomLeft()))

    def _clear_recent_projects(self) -> None:
        if self._on_clear_recent_projects is not None:
            self._on_clear_recent_projects()
        self._recent_projects.clear()

    def _trigger_save_project(self) -> None:
        if self._on_save_project is None:
            return
        saved = self._on_save_project(self._current_target_dict())
        if saved:
            sp = Path(saved)
            self.proj_lbl.setObjectName("")
            self.proj_lbl.setText(sp.name)
            self.proj_lbl.setToolTip(str(sp))
            self.proj_lbl.style().unpolish(self.proj_lbl)
            self.proj_lbl.style().polish(self.proj_lbl)
            if str(sp) in self._recent_projects:
                self._recent_projects.remove(str(sp))
            self._recent_projects.insert(0, str(sp))

    def _trigger_reload_elf(self) -> None:
        if self._on_reload_elf is not None:
            self._on_reload_elf(self._current_target_dict())

    def _refresh_presets(self, select_name: str = "") -> None:
        presets = self._get_presets()
        self._loading_preset = True
        try:
            self.preset_cb.blockSignals(True)
            self.preset_cb.clear()
            self.preset_cb.addItem("(当前 / 自定义)", "")
            for name in sorted(presets.keys()):
                self.preset_cb.addItem(name, name)
            idx = self.preset_cb.findData(select_name) if select_name else 0
            self.preset_cb.setCurrentIndex(max(0, idx))
            self.preset_cb.blockSignals(False)
            self._sync_preset_buttons()
        finally:
            self._loading_preset = False

    def _sync_preset_buttons(self) -> None:
        has_sel = bool(self.preset_cb.currentData())
        self.apply_preset_btn.setEnabled(has_sel and self._on_apply_preset is not None)
        self.del_preset_btn.setEnabled(has_sel and self._on_delete_preset is not None)
        self.save_preset_btn.setEnabled(self._on_save_preset is not None)

    def _on_preset_changed(self, _idx: int) -> None:
        self._sync_preset_buttons()
        name = str(self.preset_cb.currentData() or "")
        if not name:
            self._preset_pending_apply = False
            return
        preset = self._get_presets().get(name)
        if not isinstance(preset, dict):
            return
        t = preset.get("target") or {}
        self._loading_preset = True
        try:
            self.elf_edit.setText(str(t.get("elf", "")))
            self.dev_cb.setCurrentText(str(t.get("device", "STM32F407IG")))
            self.speed_spin.setValue(max(100, min(50000, int(t.get("speed", 4000)))))
            self.poll_spin.setValue(max(0.10, min(5000.0, float(t.get("poll_ms", 4.0)))))
            pid = normalize_probe_id(t.get("probe", ""), mock=bool(t.get("mock", False)))
            if pid != "mock":
                self._last_hw_probe = pid
            self._syncing_probe = True
            try:
                p_idx = self.probe_cb.findData(pid)
                if p_idx >= 0:
                    self.probe_cb.setCurrentIndex(p_idx)
                self.probe_target_edit.setText(str(t.get("probe_target", "") or ""))
                self.mock_chk.setChecked(pid == "mock")
                self._sync_probe_ui()
            finally:
                self._syncing_probe = False
            if "auto_reload_elf" in t:
                self.auto_reload_chk.setChecked(bool(t.get("auto_reload_elf", True)))
            if "adaptive_poll_pace" in t:
                self.adaptive_chk.setChecked(bool(t.get("adaptive_poll_pace", False)))
        finally:
            self._loading_preset = False
        self._preset_pending_apply = True

    def _apply_selected_preset(self) -> None:
        name = str(self.preset_cb.currentData() or "")
        if not name or self._on_apply_preset is None:
            return
        self._on_apply_preset(name)
        self.accept()

    def _save_current_as_preset(self) -> None:
        if self._on_save_preset is None:
            return
        cur_name = str(self.preset_cb.currentData() or "")
        if not cur_name:
            elf = self.elf_edit.text().strip()
            cur_name = Path(elf).stem if elf else (f"Mock-{self.dev_cb.currentText().strip() or 'Demo'}")
        name, ok = QInputDialog.getText(
            self,
            "保存工作区预设",
            "输入预设名称（将保存目标 ELF/芯片/SWD、3D 模型与观测窗口）：",
            text=cur_name,
        )
        name = name.strip()
        if not ok or not name:
            return
        self._on_save_preset(name, self._current_target_dict())
        self._refresh_presets(name)
        self._preset_pending_apply = False

    def _delete_selected_preset(self) -> None:
        name = str(self.preset_cb.currentData() or "")
        if not name or self._on_delete_preset is None:
            return
        self._on_delete_preset(name)
        self._refresh_presets("")
        self._preset_pending_apply = False

    def _browse_elf(self) -> None:
        path = ask_open_file(
            self, "选择固件 ELF", self._last_dir("elf"),
            "ELF/AXF (*.elf *.axf *.out);;所有文件 (*)",
        )
        if path:
            self._remember_dir(path, "elf")
            self.elf_edit.setText(path)
            self.mock_chk.setChecked(False)
            self._preset_pending_apply = False

    def _finish(self) -> None:
        sel_name = str(self.preset_cb.currentData() or "")
        if self._preset_pending_apply and sel_name and self._on_apply_preset is not None:
            self._on_apply_preset(sel_name)
        else:
            self._on_apply(self._current_target_dict())
        self.accept()


class SymbolPaletteDialog(QDialog):
    """Ctrl+K command-palette style symbol index with DWARF tree & manual address add."""

    def __init__(
        self,
        parent: QWidget,
        get_symbols: Callable[[], list[Var]],
        on_add_watch: Callable[[Var], None],
        on_bind_pose: Callable[[str, Var], None],
        get_cfg: Callable[[], dict] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("变量索引")
        self.resize(620, 500)
        self._get_symbols = get_symbols
        self._on_add_watch = on_add_watch
        self._on_bind_pose = on_bind_pose
        self._get_cfg = get_cfg
        self._dlg_anim = DialogOpenAnimator(self, get_cfg)
        self._nodes: dict[int, Var] = {}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索符号 (Ctrl+K)…")
        self.search_edit.textChanged.connect(self.refresh)
        self.search_edit.returnPressed.connect(self._add_selected)
        lay.addWidget(self.search_edit)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["符号", "地址", "大小", "类型"])
        self.tree.setColumnWidth(0, 260)
        self.tree.setColumnWidth(1, 110)
        self.tree.setColumnWidth(2, 60)
        self.tree.setAlternatingRowColors(True)
        self.tree.itemExpanded.connect(self._on_expand)
        self.tree.itemDoubleClicked.connect(self._on_double)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_context)
        lay.addWidget(self.tree, 1)

        man = QHBoxLayout()
        self.man_edit = QLineEdit()
        self.man_edit.setPlaceholderText("地址 0x20000000 或符号")
        self.man_edit.returnPressed.connect(self._add_manual)
        self.man_dtype = QComboBox()
        self.man_dtype.addItems(["auto", "f32", "f64", "u8", "i8", "u16", "i16", "u32", "i32", "u64", "i64"])
        self.man_cnt = QSpinBox()
        self.man_cnt.setRange(1, 256)
        self.man_cnt.setValue(1)
        man_btn = QPushButton("添加")
        man_btn.setObjectName("primary")
        man_btn.setAutoDefault(False)
        man_btn.clicked.connect(self._add_manual)
        man.addWidget(self.man_edit, 1)
        man.addWidget(self.man_dtype)
        man.addWidget(QLabel("×"))
        man.addWidget(self.man_cnt)
        man.addWidget(man_btn)
        lay.addLayout(man)

        self.refresh()
        self.search_edit.setFocus()

    def refresh(self) -> None:
        filt = self.search_edit.text().strip().lower()
        self.tree.clear()
        self._nodes.clear()
        for v in self._get_symbols():
            if filt and filt not in v.name.lower():
                continue
            self._insert_item(None, v)
        if self.tree.topLevelItemCount() > 0:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _insert_item(self, parent: QTreeWidgetItem | None, var: Var) -> QTreeWidgetItem:
        if var.is_dynamic_ptr:
            offs = "→".join(f"+0x{o:X}" for o in var.deref_offsets[-2:])
            addr_txt = f"动态 ({offs})" if len(var.deref_offsets) <= 2 else f"动态 (*×{len(var.deref_offsets)})"
        else:
            addr_txt = f"0x{var.addr:08X}"
        if var.bit_size > 0 and var.bit_offset is not None:
            hi = var.bit_offset + var.bit_size - 1
            addr_txt += f" [{var.bit_offset}..{hi}]" if var.bit_size > 1 else f" [{var.bit_offset}]"
        sz_txt = f"{var.bit_size}b" if var.bit_size > 0 else str(var.size)
        cols = [var.name, addr_txt, sz_txt, type_label(var)]
        item = QTreeWidgetItem(self.tree, cols) if parent is None else QTreeWidgetItem(parent, cols)
        self._nodes[id(item)] = var
        if expandable(var):
            item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
            QTreeWidgetItem(item, ["…", "", "", ""])
        return item

    def _on_expand(self, item: QTreeWidgetItem) -> None:
        var = self._nodes.get(id(item))
        if var is None:
            return
        if item.childCount() == 1 and item.child(0).text(0) == "…":
            item.takeChildren()
            for child in children_of(var):
                self._insert_item(item, child)

    def _on_double(self, item: QTreeWidgetItem, _col: int) -> None:
        var = self._nodes.get(id(item))
        if var is not None:
            self._on_add_watch(var)

    def _add_selected(self) -> None:
        item = self.tree.currentItem()
        if item is not None:
            var = self._nodes.get(id(item))
            if var is not None:
                self._on_add_watch(var)

    def _on_context(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        var = self._nodes.get(id(item))
        if var is None:
            return
        cfg = self._get_cfg() if self._get_cfg is not None else DARK_THEME
        menu = make_themed_menu(self.tree, cfg)
        menu.addAction("加入监视", lambda: self._on_add_watch(var))
        menu.addSeparator()
        populate_pose_submenu(menu, lambda kind: self._on_bind_pose(kind, var), cfg=cfg)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _add_manual(self) -> None:
        text = self.man_edit.text().strip()
        if not text:
            return
        try:
            if text.lower().startswith("0x"):
                addr = int(text, 16)
            elif all(ch in "0123456789abcdefABCDEF" for ch in text) and len(text) >= 4:
                addr = int(text, 16)
            else:
                var = next((v for v in self._get_symbols() if v.name == text), None)
                if var is None:
                    raise ValueError(f"未找到符号 '{text}'")
                self._on_add_watch(var)
                self.man_edit.clear()
                return
            count = self.man_cnt.value()
            dtype = self.man_dtype.currentText()
            if dtype == "auto":
                dtype = "f32"
            if dtype not in _SIZES:
                raise ValueError(f"无效类型 {dtype}")
            var = Var(name=f"@{addr:08X}", addr=addr, size=count * _SIZES[dtype], dtype=dtype, count=count)
            self._on_add_watch(var)
            self.man_edit.clear()
        except Exception as exc:  # noqa: BLE001
            show_message_box(self, "warning", "添加失败", str(exc))


class _HistoryTableModel(QAbstractTableModel):
    """Virtual zero-allocation table model over WatchItem samples (handles 1M+ rows at O(1))."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._item: WatchItem | None = None
        self._mode: str = "原始样本"
        self._t_fmt: str = "{:.6f}"
        self._rows: int = 0
        self._k0: int = 0
        self._t0: float = 0.0
        self._rate: float = 200.0

    def set_snapshot(
        self,
        item: WatchItem | None,
        mode: str,
        t_fmt: str,
        rows: int,
        k0: int,
        t0: float,
        rate: float,
    ) -> None:
        changed_shape = (
            self._item is not item
            or self._mode != mode
            or self._k0 != k0
            or rows < self._rows
        )
        if changed_shape:
            self.beginResetModel()
            self._item = item
            self._mode = mode
            self._t_fmt = t_fmt
            self._rows = rows
            self._k0 = k0
            self._t0 = t0
            self._rate = rate
            self.endResetModel()
            return
        self._t_fmt = t_fmt
        self._t0 = t0
        self._rate = rate
        if rows > self._rows:
            self.beginInsertRows(QModelIndex(), self._rows, rows - 1)
            self._rows = rows
            self.endInsertRows()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else self._rows

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 2

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return "时间 (s)" if section == 0 else "数值"
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole or not index.isValid() or self._item is None:
            return None
        r = index.row()
        c = index.column()
        ts = self._item.times_view()
        n_total = len(ts)
        if n_total == 0 or r < 0 or r >= self._rows:
            return None
        if self._mode == "原始样本":
            src_idx = min(n_total - 1, self._k0 + r)
            if c == 0:
                return self._t_fmt.format(float(ts[src_idx]))
            return format_var_values(
                self._item.var, self._item.row_values(src_idx),
                fmt_override=self._item.fmt, float_sig=10,
            )
        k = self._k0 + r
        t = self._t0 + k / self._rate
        if c == 0:
            return self._t_fmt.format(t)
        src_idx = int(np.searchsorted(ts, t, side="right")) - 1
        src_idx = max(0, min(n_total - 1, src_idx))
        return format_var_values(
            self._item.var, self._item.row_values(src_idx),
            fmt_override=self._item.fmt, float_sig=10,
        )


class HistoryDialog(QDialog):
    """Virtual live history table viewer + CSV export (O(1) memory even for 1M+ samples)."""

    def __init__(
        self,
        parent: QWidget,
        get_watch: Callable[[], list[WatchItem]],
        get_disp_hz: Callable[[], float],
        on_export_csv: Callable[[], None],
        on_import_csv: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("历史数据")
        self.resize(740, 510)
        self._dlg_anim = DialogOpenAnimator(self)
        self._get_watch = get_watch
        self._get_disp_hz = get_disp_hz

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        top = QHBoxLayout()
        top.addWidget(QLabel("变量"))
        self.var_cb = QComboBox()
        self.var_cb.setMinimumWidth(160)
        self.var_cb.currentTextChanged.connect(lambda _: self.refresh_table())
        top.addWidget(self.var_cb)

        self.mode_cb = QComboBox()
        self.mode_cb.addItems(["原始样本", "等间隔重采样"])
        self.mode_cb.currentTextChanged.connect(lambda _: self.refresh_table())
        top.addWidget(self.mode_cb)

        ref_b = QPushButton("刷新")
        ref_b.setAutoDefault(False)
        ref_b.clicked.connect(self.refresh_table)
        top.addWidget(ref_b)
        if on_import_csv is not None:
            imp_b = QPushButton("导入 CSV")
            imp_b.setAutoDefault(False)
            imp_b.clicked.connect(on_import_csv)
            top.addWidget(imp_b)
        csv_b = QPushButton("导出 CSV")
        csv_b.setObjectName("primary")
        csv_b.setAutoDefault(False)
        csv_b.clicked.connect(on_export_csv)
        self.info_lbl = QLabel("")
        self.info_lbl.setObjectName("muted")
        top.addWidget(csv_b)
        top.addWidget(self.info_lbl, 1)
        lay.addLayout(top)

        self.model = _HistoryTableModel(self)
        self.table = QTableView(self)
        self.table.setModel(self.model)
        self.table.setColumnWidth(0, 145)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        lay.addWidget(self.table, 1)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh_table)
        self.refresh_vars()
        self.refresh_table()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.refresh_vars()
        self.refresh_table()
        if not self._timer.isActive():
            self._timer.start(400)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().closeEvent(event)

    def refresh_vars(self) -> None:
        names = [w.var.name for w in self._get_watch() if not w.var.is_struct]
        cur = self.var_cb.currentText()
        self.var_cb.blockSignals(True)
        self.var_cb.clear()
        self.var_cb.addItems(names)
        if cur in names:
            self.var_cb.setCurrentText(cur)
        self.var_cb.blockSignals(False)

    def refresh_table(self) -> None:
        name = self.var_cb.currentText()
        item = next((w for w in self._get_watch() if w.var.name == name), None)
        ts = item.times_view() if item is not None else None
        if item is None or ts is None or len(ts) == 0:
            self.model.set_snapshot(None, "原始样本", "{:.6f}", 0, 0, 0.0, 200.0)
            self.info_lbl.setText("")
            return
        mode = self.mode_cb.currentText()
        n_total = len(ts)
        t0, t1 = float(ts[0]), float(ts[-1])
        span = max(0.0, t1 - t0)
        eff_hz, actual_hz = hist_rate(item, self._get_disp_hz())
        rate = actual_hz if actual_hz > 0 else eff_hz
        t_fmt = "{:.7f}" if rate > 1500.0 else "{:.6f}"

        if mode == "原始样本":
            self.model.set_snapshot(item, mode, t_fmt, n_total, 0, t0, rate)
            self.info_lbl.setText(f"{rate:.1f} Hz · {n_total} 点 · {span:.1f}s")
            return

        f = max(1.0, rate)
        n_res = int(span * f) + 1
        self.model.set_snapshot(item, mode, t_fmt, n_res, 0, t0, f)
        self.info_lbl.setText(f"{f:.1f} Hz · {n_res} 点 · {span:.1f}s")


class ThemeSwatchCard(QPushButton):
    """Compact rounded theme preset card with multi-dot palette swatch preview."""

    def __init__(self, theme_id: str, title: str, preset: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.theme_id = theme_id
        self.title = title
        self.preset = preset
        self._selected = False
        self.setFixedHeight(48)
        self.setCursor(Qt.PointingHandCursor)
        self.setAutoDefault(False)
        self.setToolTip(title)

    def set_selected(self, sel: bool) -> None:
        if self._selected != sel:
            self._selected = sel
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        rect = QRectF(1.5, 1.5, w - 3.0, h - 3.0)

        bg = QColor(self.preset["plot_bg"])
        bg.setAlpha(232 if self._selected else 198)
        accent = QColor(self.preset["accent"])
        border = accent if self._selected else QColor(self.preset["border"])
        border_w = 2.0 if self._selected else 1.0

        p.setBrush(bg)
        p.setPen(QPen(border, border_w))
        p.drawRoundedRect(rect, 11.0, 11.0)

        # Palette swatch dots (container, accent, side_bg)
        dot_y = h * 0.5
        for idx, c_hex in enumerate((
            self.preset["primary_container"],
            self.preset["accent"],
            self.preset["side_bg"],
        )):
            cx = 15.0 + idx * 9.0
            dc = QColor(c_hex)
            p.setBrush(dc)
            p.setPen(QPen(bg, 1.4))
            p.drawEllipse(QPointF(cx, dot_y), 6.0, 6.0)

        # Label + active badge
        short_name = self.title.split(" · ")[0]
        sub_name = self.title.split(" · ")[-1] if " · " in self.title else ""
        fg = QColor(self.preset["fg"])
        muted = QColor(self.preset["muted"])

        p.setPen(fg)
        p.setFont(QFont(self.font().family(), 9, QFont.DemiBold))
        p.drawText(QRectF(42.0, 5.0, w - 62.0, h * 0.52), Qt.AlignLeft | Qt.AlignVCenter, short_name)
        if sub_name:
            p.setPen(accent if self._selected else muted)
            p.setFont(QFont(self.font().family(), 8))
            p.drawText(QRectF(42.0, h * 0.48, w - 62.0, h * 0.44), Qt.AlignLeft | Qt.AlignVCenter, sub_name)

        if self._selected:
            p.setBrush(accent)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(w - 13.0, dot_y), 4.0, 4.0)


class SettingsDialog(QDialog):
    """Frosted-glass M3 Settings dialog with curated UI themes & capture preferences."""

    def __init__(self, parent: QWidget, cfg: dict, on_apply: Callable[[], None],
                 log_fn: Callable[[str, str], None],
                 on_check_update: Callable[[], None] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("settingsCard")
        self.resize(620, 610)
        self.cfg = cfg
        self._dlg_anim = DialogOpenAnimator(self, lambda: self.cfg)
        self._on_apply = on_apply
        self._log = log_fn
        self._on_check_update = on_check_update
        self._drag_offset = None
        self._pending_bg_dir = ""

        cur_tid = str(cfg.get("theme_id") or cfg.get("theme") or "dark")
        if cur_tid not in THEME_PRESETS:
            cur_tid = "dark" if cfg.get("theme", "dark") == "dark" else "light"
        self._theme_id = cur_tid
        self._theme_cards: dict[str, ThemeSwatchCard] = {}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 16)
        lay.setSpacing(10)

        # Draggable frosted header bar
        self.hdr_bar = QWidget()
        self.hdr_bar.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(self.hdr_bar)
        hl.setContentsMargins(2, 0, 0, 2)
        hl.setSpacing(8)
        title_lbl = QLabel("设置")
        title_lbl.setObjectName("section")
        sub_lbl = QLabel("主题 · 外观 · 背景 · 采集")
        sub_lbl.setObjectName("muted")
        cls_top = QPushButton("✕")
        cls_top.setObjectName("ghost")
        cls_top.setFixedSize(26, 26)
        cls_top.setStyleSheet("padding: 0px; border-radius: 13px;")
        cls_top.setAutoDefault(False)
        cls_top.clicked.connect(self.close)
        hl.addWidget(title_lbl)
        hl.addWidget(sub_lbl)
        hl.addStretch(1)
        hl.addWidget(cls_top)
        lay.addWidget(self.hdr_bar)

        self.tabs = QTabWidget()

        # Tab 1: Themes, Appearance & Waveform (no manual color pickers)
        tab_ui = QWidget()
        tab_ui.setObjectName("settingsTab")
        tab_ui.setStyleSheet("QWidget#settingsTab { background: transparent; }")
        ui_lay = QVBoxLayout(tab_ui)
        ui_lay.setContentsMargins(14, 14, 14, 14)
        ui_lay.setSpacing(10)

        theme_hdr = QHBoxLayout()
        t_lbl = QLabel("配色主题")
        t_lbl.setStyleSheet("font-weight: 600;")
        t_hint = QLabel("UI 精选搭配")
        t_hint.setObjectName("muted")
        theme_hdr.addWidget(t_lbl)
        theme_hdr.addStretch(1)
        theme_hdr.addWidget(t_hint)
        ui_lay.addLayout(theme_hdr)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        for idx, (tid, (tname, preset)) in enumerate(THEME_PRESETS.items()):
            card = ThemeSwatchCard(tid, tname, preset, self)
            card.set_selected(tid == self._theme_id)
            card.clicked.connect(lambda _=False, k=tid: self.select_theme(k, live=False))
            self._theme_cards[tid] = card
            grid.addWidget(card, idx // 3, idx % 3)
        ui_lay.addLayout(grid)

        f1 = QFormLayout()
        f1.setContentsMargins(0, 6, 0, 0)
        f1.setSpacing(9)

        self.fam_cb = QComboBox()
        self.fam_cb.setEditable(True)
        self.fam_cb.addItems(sorted(QFontDatabase.families()))
        self.fam_cb.setCurrentText(cfg["font_family"])
        self.fam_cb.currentTextChanged.connect(self._update_preview)
        f1.addRow("字体", self.fam_cb)

        self.preview_lbl = QLabel("Aa 123 中文 0x20000000")
        f1.addRow("", self.preview_lbl)
        self._update_preview()

        sz_row = QHBoxLayout()
        self.size_spin = QSpinBox()
        self.size_spin.setRange(8, 24)
        self.size_spin.setFixedWidth(92)
        self.size_spin.setValue(int(cfg["font_size"]))
        self.log_spin = QSpinBox()
        self.log_spin.setRange(8, 20)
        self.log_spin.setFixedWidth(92)
        self.log_spin.setValue(int(cfg["log_size"]))
        sz_row.addWidget(QLabel("界面"))
        sz_row.addWidget(self.size_spin)
        sz_row.addSpacing(8)
        sz_row.addWidget(QLabel("日志"))
        sz_row.addWidget(self.log_spin)
        sz_row.addStretch(1)
        f1.addRow("字号 (pt)", sz_row)

        wave_row = QHBoxLayout()
        self.wave_style_cb = QComboBox()
        self.wave_style_cb.addItems(["阶跃", "折线", "散点"])
        self.wave_style_cb.setCurrentText(str(cfg.get("wave_style", "阶跃")))
        self.line_w_spin = QDoubleSpinBox()
        self.line_w_spin.setRange(1.0, 4.0)
        self.line_w_spin.setSingleStep(0.2)
        self.line_w_spin.setSuffix(" px")
        self.line_w_spin.setFixedWidth(118)
        self.line_w_spin.setValue(float(cfg.get("wave_line_width", 1.8)))
        wave_row.addWidget(self.wave_style_cb, 1)
        wave_row.addWidget(QLabel("线宽"))
        wave_row.addWidget(self.line_w_spin)
        f1.addRow("默认波形", wave_row)

        self.anim_chk = QCheckBox("启用界面平滑动效")
        self.anim_chk.setChecked(bool(cfg.get("animations", True)))
        f1.addRow("", self.anim_chk)
        ui_lay.addLayout(f1)
        ui_lay.addStretch(1)

        # Tab 2: Capture & Storage
        tab_cap = QWidget()
        tab_cap.setObjectName("settingsTab")
        tab_cap.setStyleSheet("QWidget#settingsTab { background: transparent; }")
        f2 = QFormLayout(tab_cap)
        f2.setContentsMargins(16, 16, 16, 16)
        f2.setSpacing(10)

        self.swd_spin = QSpinBox()
        self.swd_spin.setRange(100, 50000)
        self.swd_spin.setSingleStep(500)
        self.swd_spin.setSuffix(" kHz")
        self.swd_spin.setMinimumWidth(140)
        self.swd_spin.setValue(int(cfg.get("default_speed_khz", 4000)))
        f2.addRow("默认 SWD 时钟", self.swd_spin)

        self.poll_spin, self.freq_spin, def_rate_row = _make_rate_spins(
            float(cfg.get("default_poll_ms", 4.0)), min_w=115
        )
        f2.addRow("默认采样周期", def_rate_row)

        self.hss_chk = QCheckBox("优先使用 J-Link HSS 硬件高速采样 (支持探针自动开启)")
        self.hss_chk.setChecked(bool(cfg.get("jlink_hss", True)))
        f2.addRow("", self.hss_chk)

        self.adaptive_pace_chk = QCheckBox("SWD 超限时自动按探针极速采样 (不报跳拍)")
        self.adaptive_pace_chk.setToolTip(
            "当设定频率高于当前探针与多块变量的硬件通信上限时，自动按探针极限频率连续采样，避免持续累加跳拍告警"
        )
        self.adaptive_pace_chk.setChecked(bool(cfg.get("adaptive_poll_pace", False)))
        f2.addRow("", self.adaptive_pace_chk)

        self.auto_reload_elf_chk = QCheckBox("监听当前 ELF 变更并自动热重载符号与地址")
        self.auto_reload_elf_chk.setChecked(bool(cfg.get("auto_reload_elf", True)))
        f2.addRow("", self.auto_reload_elf_chk)

        self.whz_spin = QSpinBox()
        self.whz_spin.setRange(1, 1000)
        self.whz_spin.setSingleStep(10)
        self.whz_spin.setSuffix(" Hz")
        self.whz_spin.setMinimumWidth(140)
        self.whz_spin.setToolTip("仅控制屏幕波形重绘帧率（建议 60~120 Hz，内置 125 FPS 上限以免抢占采集）；不限制真实采样率")
        self.whz_spin.setValue(int(cfg.get("default_wave_hz", 200)))
        f2.addRow("波形刷新上限", self.whz_spin)

        self.hist_spin = QSpinBox()
        self.hist_spin.setRange(10, 600)
        self.hist_spin.setSuffix(" s")
        self.hist_spin.setMinimumWidth(140)
        self.hist_spin.setValue(int(cfg.get("hist_seconds", 80)))
        f2.addRow("精确缓存时长", self.hist_spin)

        self.archive_chk = QCheckBox("开启归档压缩 (长时采集降内存)")
        self.archive_chk.setChecked(bool(cfg.get("archive", False)))
        f2.addRow("", self.archive_chk)

        self.csv_mode_cb = QComboBox()
        self.csv_mode_cb.addItem("原始无损 (真实时间戳)", "raw")
        self.csv_mode_cb.addItem("等间隔重采样 (Ozone)", "resample")
        idx_cm = self.csv_mode_cb.findData(str(cfg.get("csv_mode", "raw")))
        self.csv_mode_cb.setCurrentIndex(max(0, idx_cm))
        self.csv_mode_cb.setMinimumWidth(180)
        f2.addRow("CSV 导出模式", self.csv_mode_cb)

        self.csv_prec_spin = QSpinBox()
        self.csv_prec_spin.setRange(1, 15)
        self.csv_prec_spin.setSuffix(" 位")
        self.csv_prec_spin.setMinimumWidth(140)
        self.csv_prec_spin.setValue(int(cfg.get("csv_precision", 9)))
        f2.addRow("CSV 小数精度", self.csv_prec_spin)

        upd_row = QHBoxLayout()
        upd_row.setSpacing(10)
        self.auto_upd_chk = QCheckBox("启动时自动检查最新版本")
        self.auto_upd_chk.setChecked(bool(cfg.get("auto_check_update", True)))
        upd_row.addWidget(self.auto_upd_chk)
        upd_row.addStretch(1)
        self.check_upd_btn = QPushButton("立即检查更新")
        self.check_upd_btn.setObjectName("ghost")
        self.check_upd_btn.setAutoDefault(False)
        if self._on_check_update is not None:
            self.check_upd_btn.clicked.connect(self._on_check_update)
        else:
            self.check_upd_btn.setEnabled(False)
        upd_row.addWidget(self.check_upd_btn)
        f2.addRow("版本更新", upd_row)

        # Tab 3: Custom Main Desktop Background (image, fit, blur, opacity, dim, window translucency)
        tab_bg = QWidget()
        tab_bg.setObjectName("settingsTab")
        tab_bg.setStyleSheet("QWidget#settingsTab { background: transparent; }")
        bg_lay = QVBoxLayout(tab_bg)
        bg_lay.setContentsMargins(16, 14, 16, 14)
        bg_lay.setSpacing(10)

        self._bg_live_timer = QTimer(self)
        self._bg_live_timer.setSingleShot(True)
        self._bg_live_timer.setInterval(35)
        self._bg_live_timer.timeout.connect(self._refresh_bg_preview)

        self.bg_preview_lbl = QLabel()
        self.bg_preview_lbl.setFixedHeight(104)
        self.bg_preview_lbl.setAlignment(Qt.AlignCenter)
        self.bg_preview_lbl.setStyleSheet("border-radius: 10px;")
        bg_lay.addWidget(self.bg_preview_lbl)

        f3 = QFormLayout()
        f3.setSpacing(9)
        img_row = QHBoxLayout()
        img_row.setSpacing(6)
        self.bg_path_edit = QLineEdit()
        self.bg_path_edit.setReadOnly(True)
        self.bg_path_edit.setPlaceholderText("默认内置背景 (Gemini 柔光渐变)")
        self._bg_image_path = str(cfg.get("bg_image_path", "") or "").strip()
        self.bg_path_edit.setText(self._bg_image_path)
        self.bg_pick_btn = QPushButton("导入图片…")
        self.bg_pick_btn.setObjectName("primary")
        self.bg_pick_btn.setAutoDefault(False)
        self.bg_pick_btn.clicked.connect(self._pick_bg_image)
        self.bg_clear_btn = QPushButton("清除图片")
        self.bg_clear_btn.setObjectName("ghost")
        self.bg_clear_btn.setAutoDefault(False)
        self.bg_clear_btn.clicked.connect(self._clear_bg_image)
        img_row.addWidget(self.bg_path_edit, 1)
        img_row.addWidget(self.bg_pick_btn)
        img_row.addWidget(self.bg_clear_btn)
        f3.addRow("背景图片", img_row)

        self.bg_fit_cb = QComboBox()
        self.bg_fit_cb.addItem("填充裁切 (Cover)", "cover")
        self.bg_fit_cb.addItem("完整适应 (Contain)", "contain")
        self.bg_fit_cb.addItem("拉伸铺满 (Stretch)", "stretch")
        self.bg_fit_cb.addItem("居中 (Center)", "center")
        idx_fit = self.bg_fit_cb.findData(str(cfg.get("bg_fit", "cover")))
        self.bg_fit_cb.setCurrentIndex(max(0, idx_fit))
        self.bg_fit_cb.currentIndexChanged.connect(self._schedule_bg_live)
        f3.addRow("铺放方式", self.bg_fit_cb)

        self.bg_blur_slider, self.bg_blur_spin, r_blur = self._make_bg_slider_row(
            0, 40, int(cfg.get("bg_blur", 0)), " px", "平滑高斯模糊半径 (0 为原图清晰)"
        )
        f3.addRow("背景模糊", r_blur)

        self.bg_opacity_slider, self.bg_opacity_spin, r_op = self._make_bg_slider_row(
            0, 100, int(cfg.get("bg_opacity", 85)), "%", "自定义图片与主题氛围底色的混合不透明度"
        )
        f3.addRow("图片透明度", r_op)

        self.bg_dim_slider, self.bg_dim_spin, r_dim = self._make_bg_slider_row(
            0, 85, int(cfg.get("bg_dim", 25)), "%", "叠加暗化/雾化遮罩以保证曲线与标签对比度"
        )
        f3.addRow("遮罩浓度", r_dim)

        self.bg_win_op_slider, self.bg_win_op_spin, r_wop = self._make_bg_slider_row(
            40, 100, int(cfg.get("bg_win_opacity", 100)), "%", "调低可透过波形 / 3D / XY / FFT 窗口看到主背景"
        )
        f3.addRow("窗口不透明度", r_wop)

        bg_lay.addLayout(f3)
        bg_lay.addStretch(1)

        self.tabs.addTab(tab_ui, "主题与外观")
        self.tabs.addTab(tab_bg, "桌面背景")
        self.tabs.addTab(tab_cap, "采集与存储")
        self.tabs.currentChanged.connect(lambda _: self.update())
        lay.addWidget(self.tabs, 1)
        self._refresh_bg_preview()

        btns = QHBoxLayout()
        rst_b = QPushButton("恢复默认")
        rst_b.setObjectName("ghost")
        rst_b.setAutoDefault(False)
        rst_b.clicked.connect(self._reset)
        cls_b = QPushButton("关闭")
        cls_b.setObjectName("ghost")
        cls_b.setAutoDefault(False)
        cls_b.clicked.connect(self.close)
        app_b = QPushButton("应用")
        app_b.setObjectName("primary")
        app_b.setAutoDefault(False)
        app_b.clicked.connect(self._apply)
        btns.addWidget(rst_b)
        btns.addStretch(1)
        btns.addWidget(cls_b)
        btns.addWidget(app_b)
        lay.addLayout(btns)
        self._backdrop_watcher = BackdropRefreshWatcher(self)
        self.sync_theme()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        paint_frosted_glass(
            self,
            p,
            backdrop=self.parentWidget(),
            cfg=self.cfg,
            radius=18.0,
            round_right=True,
            use_cache=True,
        )

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.sync_theme()
        QTimer.singleShot(25, self, self.update)

    def reload_from_cfg(self) -> None:
        """Reset all staged dialog inputs back to the currently applied configuration."""
        cfg = self.cfg
        is_dark = cfg.get("theme", "dark") == "dark"
        cur_tid = str(cfg.get("theme_id") or ("dark" if is_dark else "light"))
        if cur_tid not in THEME_PRESETS:
            cur_tid = "dark" if is_dark else "light"
        self.select_theme(cur_tid, live=False)
        self.fam_cb.setCurrentText(str(cfg.get("font_family") or default_ui_font_family()))
        self.size_spin.setValue(int(cfg.get("font_size", 10)))
        self.log_spin.setValue(int(cfg.get("log_size", 9)))
        self.wave_style_cb.setCurrentText(str(cfg.get("wave_style", "阶跃")))
        self.line_w_spin.setValue(float(cfg.get("wave_line_width", 1.8)))
        self.anim_chk.setChecked(bool(cfg.get("animations", True)))
        self.swd_spin.setValue(int(cfg.get("default_speed_khz", 4000)))
        self.poll_spin.setValue(float(cfg.get("default_poll_ms", 4.0)))
        self.hss_chk.setChecked(bool(cfg.get("jlink_hss", True)))
        self.adaptive_pace_chk.setChecked(bool(cfg.get("adaptive_poll_pace", False)))
        self.auto_reload_elf_chk.setChecked(bool(cfg.get("auto_reload_elf", True)))
        self.whz_spin.setValue(int(cfg.get("default_wave_hz", 200)))
        self.hist_spin.setValue(int(cfg.get("hist_seconds", 80)))
        self.archive_chk.setChecked(bool(cfg.get("archive", False)))
        idx_cm = self.csv_mode_cb.findData(str(cfg.get("csv_mode", "raw")))
        self.csv_mode_cb.setCurrentIndex(max(0, idx_cm))
        self.csv_prec_spin.setValue(int(cfg.get("csv_precision", 9)))
        self.auto_upd_chk.setChecked(bool(cfg.get("auto_check_update", True)))
        self._bg_image_path = str(cfg.get("bg_image_path", "") or "").strip()
        self.bg_path_edit.setText(self._bg_image_path)
        idx_fit = self.bg_fit_cb.findData(str(cfg.get("bg_fit", "cover")))
        self.bg_fit_cb.setCurrentIndex(max(0, idx_fit))
        self.bg_blur_spin.setValue(int(cfg.get("bg_blur", 0)))
        self.bg_opacity_spin.setValue(int(cfg.get("bg_opacity", 85)))
        self.bg_dim_spin.setValue(int(cfg.get("bg_dim", 25)))
        self.bg_win_op_spin.setValue(int(cfg.get("bg_win_opacity", 100)))
        self._refresh_bg_preview()

    def reject(self) -> None:
        self.reload_from_cfg()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._bg_live_timer.stop()
        self.reload_from_cfg()
        super().closeEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and event.position().y() <= 46:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def sync_theme(self) -> None:
        clear_frosted_cache(self)
        is_dark = self.cfg.get("theme", "dark") == "dark"
        pane_bg = hex_to_rgba(self.cfg.get("side_bg", "#191E2B" if is_dark else "#D5DBE8"), 72 if is_dark else 96)
        bd = hex_to_rgba(self.cfg.get("border", "#3E4761"), 110)
        self.tabs.setStyleSheet(
            f"QTabWidget::pane {{ background-color: {pane_bg}; border: 1px solid {bd}; "
            f"border-radius: 14px; top: -1px; }}"
        )
        cur_tid = str(self.cfg.get("theme_id") or ("dark" if is_dark else "light"))
        if cur_tid in self._theme_cards:
            self._theme_id = cur_tid
            for tid, card in self._theme_cards.items():
                card.set_selected(tid == cur_tid)
                card.update()
        self._refresh_bg_preview()
        repolish_widget_tree(self)
        self.update()
        if self.isVisible():
            QTimer.singleShot(35, self, self.update)

    def select_theme(self, theme_id: str, live: bool = False) -> None:
        """Select a preset theme card; apply immediately only when live=True."""
        if theme_id not in THEME_PRESETS:
            return
        self._theme_id = theme_id
        for tid, card in self._theme_cards.items():
            card.set_selected(tid == theme_id)
        if live:
            preset = THEME_PRESETS[theme_id][1]
            for k, v in preset.items():
                self.cfg[k] = v
            self._on_apply()
            save_config(self.cfg)
            self.sync_theme()

    def _update_preview(self) -> None:
        self.preview_lbl.setFont(QFont(self.fam_cb.currentText(), 10))

    def _apply(self) -> None:
        preset = THEME_PRESETS.get(self._theme_id, ("", DARK_THEME))[1]
        for k, v in preset.items():
            self.cfg[k] = v
        self.cfg["font_family"] = self.fam_cb.currentText()
        self.cfg["font_size"] = self.size_spin.value()
        self.cfg["log_size"] = self.log_spin.value()
        self.cfg["wave_style"] = self.wave_style_cb.currentText()
        self.cfg["wave_line_width"] = float(self.line_w_spin.value())
        self.cfg["animations"] = self.anim_chk.isChecked()
        self.cfg["default_speed_khz"] = self.swd_spin.value()
        self.cfg["default_poll_ms"] = float(self.poll_spin.value())
        self.cfg["jlink_hss"] = self.hss_chk.isChecked()
        self.cfg["adaptive_poll_pace"] = self.adaptive_pace_chk.isChecked()
        self.cfg["auto_reload_elf"] = self.auto_reload_elf_chk.isChecked()
        self.cfg["default_wave_hz"] = self.whz_spin.value()
        self.cfg["hist_seconds"] = float(self.hist_spin.value())
        self.cfg["archive"] = self.archive_chk.isChecked()
        self.cfg["csv_mode"] = str(self.csv_mode_cb.currentData() or "raw")
        self.cfg["csv_precision"] = self.csv_prec_spin.value()
        self.cfg["auto_check_update"] = self.auto_upd_chk.isChecked()
        if self._pending_bg_dir and Path(self._pending_bg_dir).is_dir():
            self.cfg["last_dir_bg"] = self._pending_bg_dir
            self._pending_bg_dir = ""
        self._write_bg_cfg()
        invalidate_backdrop_caches()
        self._on_apply()
        self.sync_theme()
        self._refresh_bg_preview()
        save_config(self.cfg)
        self._log("配置已应用", "ok")

    def _make_bg_slider_row(
        self, lo: int, hi: int, val: int, suffix: str, tip: str,
    ) -> tuple[QSlider, QSpinBox, QHBoxLayout]:
        row = QHBoxLayout()
        row.setSpacing(8)
        sld = QSlider(Qt.Horizontal)
        sld.setRange(lo, hi)
        sld.setValue(max(lo, min(hi, int(val))))
        sld.setToolTip(tip)
        spn = QSpinBox()
        spn.setRange(lo, hi)
        spn.setSuffix(suffix)
        spn.setFixedWidth(84)
        spn.setValue(sld.value())
        spn.setToolTip(tip)
        sld.valueChanged.connect(spn.setValue)
        spn.valueChanged.connect(sld.setValue)
        spn.valueChanged.connect(self._schedule_bg_live)
        row.addWidget(sld, 1)
        row.addWidget(spn)
        return sld, spn, row

    def _write_bg_cfg(self) -> None:
        self.cfg["bg_image_path"] = self._bg_image_path
        self.cfg["bg_fit"] = str(self.bg_fit_cb.currentData() or "cover")
        self.cfg["bg_blur"] = int(self.bg_blur_spin.value())
        self.cfg["bg_opacity"] = int(self.bg_opacity_spin.value())
        self.cfg["bg_dim"] = int(self.bg_dim_spin.value())
        self.cfg["bg_win_opacity"] = int(self.bg_win_op_spin.value())

    def _schedule_bg_live(self) -> None:
        if hasattr(self, "_bg_live_timer"):
            self._bg_live_timer.start()

    def _apply_bg_live(self) -> None:
        self._write_bg_cfg()
        invalidate_backdrop_caches()
        self._on_apply()
        self._refresh_bg_preview()
        save_config(self.cfg)

    def _refresh_bg_preview(self) -> None:
        if not hasattr(self, "bg_preview_lbl"):
            return
        w = max(240, self.bg_preview_lbl.width() if self.bg_preview_lbl.width() > 40 else 460)
        h = max(84, self.bg_preview_lbl.height())
        pix = QPixmap(w, h)
        pix.fill(Qt.black)
        tmp_cfg = dict(self.cfg)
        tmp_cfg["bg_image_path"] = self._bg_image_path
        tmp_cfg["bg_fit"] = str(self.bg_fit_cb.currentData() or "cover")
        tmp_cfg["bg_blur"] = int(self.bg_blur_spin.value())
        tmp_cfg["bg_opacity"] = int(self.bg_opacity_spin.value())
        tmp_cfg["bg_dim"] = int(self.bg_dim_spin.value())
        p = QPainter(pix)
        paint_desktop_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), tmp_cfg)
        p.end()
        self.bg_preview_lbl.setPixmap(pix)

    def _pick_bg_image(self) -> None:
        start_dir = str(self.cfg.get("last_dir_bg", "") or Path.home())
        if not Path(start_dir).is_dir():
            start_dir = str(Path.home())
        path = ask_open_file(
            self,
            "导入主背景图片",
            start_dir,
            "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp);;所有文件 (*)",
        )
        if not path:
            return
        parent = str(Path(path).parent)
        if Path(parent).is_dir():
            self._pending_bg_dir = parent
        self._bg_image_path = path
        self.bg_path_edit.setText(path)
        if self.bg_opacity_spin.value() <= 5:
            self.bg_opacity_spin.setValue(85)
        if self.bg_win_op_spin.value() >= 100:
            self.bg_win_op_spin.setValue(85)
        self._refresh_bg_preview()
        self._log(f"已选择背景图片（点击「应用」生效）: {Path(path).name}", "info")

    def _clear_bg_image(self) -> None:
        self._bg_image_path = ""
        self.bg_path_edit.clear()
        self._refresh_bg_preview()
        self._log("已清除背景图片（点击「应用」生效）", "info")

    def _reset(self) -> None:
        self.select_theme("dark", live=False)
        self.fam_cb.setCurrentText(default_ui_font_family(set(QFontDatabase.families())))
        self.size_spin.setValue(10)
        self.log_spin.setValue(9)
        self.wave_style_cb.setCurrentText("阶跃")
        self.line_w_spin.setValue(1.8)
        self.anim_chk.setChecked(True)
        self.swd_spin.setValue(4000)
        self.poll_spin.setValue(4.0)
        self.hss_chk.setChecked(True)
        self.whz_spin.setValue(200)
        self.hist_spin.setValue(80)
        self.archive_chk.setChecked(False)
        self.csv_mode_cb.setCurrentIndex(0)
        self.csv_prec_spin.setValue(9)
        self.auto_upd_chk.setChecked(True)
        self._bg_image_path = ""
        self._pending_bg_dir = ""
        self.bg_path_edit.clear()
        self.bg_fit_cb.setCurrentIndex(0)
        self.bg_blur_spin.setValue(0)
        self.bg_opacity_spin.setValue(85)
        self.bg_dim_spin.setValue(25)
        self.bg_win_op_spin.setValue(100)
        self._refresh_bg_preview()


def _sync_combo_items(
    cb: QComboBox,
    entries: list[tuple[str, str]],
    fallback_data: str | None = None,
) -> bool:
    """Update QComboBox items only when entries changed and its dropdown popup is closed."""
    view = cb.view()
    if view is not None and view.isVisible():
        return False
    cur_entries = [(str(cb.itemData(i) or ""), cb.itemText(i)) for i in range(cb.count())]
    if cur_entries == entries:
        return False
    cur_data = str(cb.currentData() or "")
    cb.blockSignals(True)
    cb.clear()
    for data_val, label in entries:
        cb.addItem(label, data_val)
    idx = cb.findData(cur_data) if cur_data else -1
    if idx < 0 and fallback_data is not None:
        idx = cb.findData(fallback_data)
    if idx >= 0:
        cb.setCurrentIndex(idx)
    elif cb.count() > 0:
        cb.setCurrentIndex(0)
    cb.blockSignals(False)
    return True


class _ChannelComboBox(QComboBox):
    """QComboBox that refreshes its channel list right before opening its dropdown."""

    def __init__(self, on_before_popup: Callable[[], None] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._on_before_popup = on_before_popup

    def showPopup(self) -> None:  # noqa: N802
        if self._on_before_popup is not None:
            self._on_before_popup()
        super().showPopup()


class CurveFitDialog(QDialog):
    """Interactive A/B interval curve-fitting dialog outputting time-domain mathematical functions."""

    def __init__(
        self,
        parent: QWidget,
        get_items: Callable[[], list[WatchItem]],
        get_ab_pair: Callable[[], tuple[float, float] | None],
        get_cfg: Callable[[], dict],
        init_method: str = "poly",
        on_apply_overlay: Callable[[str, dict], None] | None = None,
        on_clear_overlay: Callable[[str | None], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_items = get_items
        self._get_ab_pair = get_ab_pair
        self._get_cfg = get_cfg
        self._on_apply_overlay = on_apply_overlay
        self._on_clear_overlay = on_clear_overlay
        self._last_result: dict | None = None
        self._last_ab_bounds: tuple[float, float] | None = None
        self._auto_fit_timer = QTimer(self)
        self._auto_fit_timer.setSingleShot(True)
        self._auto_fit_timer.setInterval(40)
        self._auto_fit_timer.timeout.connect(self.run_fit)

        self.setWindowTitle("A/B 区间函数拟合")
        self.resize(650, 650)
        self.setModal(False)
        self._dlg_anim = DialogOpenAnimator(self, self._get_cfg)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self._interval_lbl = QLabel("")
        self._interval_lbl.setObjectName("muted")
        self._interval_lbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt;")
        lay.addWidget(self._interval_lbl)

        # Target variable + fitting method selection
        top_form = QFormLayout()
        top_form.setSpacing(8)
        self.var_cb = _ChannelComboBox(on_before_popup=lambda: self._sync_var_choices())
        self.var_cb.currentIndexChanged.connect(self._on_var_or_interval_changed)
        top_form.addRow("拟合通道", self.var_cb)

        self.method_cb = QComboBox()
        for key, lbl, tpl in FIT_METHODS:
            self.method_cb.addItem(f"{lbl}   ({tpl})", key)
        self.method_cb.currentIndexChanged.connect(self._on_method_changed)
        top_form.addRow("拟合方式", self.method_cb)

        tb_row = QHBoxLayout()
        tb_row.setSpacing(8)
        self.tbase_cb = QComboBox()
        self.tbase_cb.addItem("相对于区间起点 t₀ (τ = t − t₀，推荐)", "relative")
        self.tbase_cb.addItem("全局绝对时间 (直接输出关于 t)", "absolute")
        self.tbase_cb.currentIndexChanged.connect(self._on_time_base_changed)
        tb_row.addWidget(self.tbase_cb, 1)

        self.t0_spin = QDoubleSpinBox()
        self.t0_spin.setRange(-1e9, 1e9)
        self.t0_spin.setDecimals(4)
        self.t0_spin.setSingleStep(0.1)
        self.t0_spin.setSuffix(" s")
        self.t0_spin.setFixedWidth(135)
        self.t0_spin.setToolTip("时间参考零点 t₀（默认取 A/B 区间左端点）")
        self.t0_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        tb_row.addWidget(QLabel("t₀ ="))
        tb_row.addWidget(self.t0_spin)
        top_form.addRow("时间自变量", tb_row)
        lay.addLayout(top_form)

        # Method-specific parameters stack
        self.param_card = QFrame()
        self.param_card.setObjectName("fitParamCard")
        pc_lay = QVBoxLayout(self.param_card)
        pc_lay.setContentsMargins(12, 10, 12, 10)
        pc_lay.setSpacing(6)
        pc_title = QLabel("拟合参数")
        pc_title.setStyleSheet("font-weight: 700; font-size: 9.5pt;")
        pc_lay.addWidget(pc_title)

        self.param_stack = QStackedWidget()
        pc_lay.addWidget(self.param_stack)
        self._build_param_pages()
        lay.addWidget(self.param_card)

        # Action row
        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        self.overlay_chk = QCheckBox("叠加拟合曲线到波形画布")
        self.overlay_chk.setChecked(True)
        self.overlay_chk.toggled.connect(self._on_overlay_toggled)
        act_row.addWidget(self.overlay_chk)
        act_row.addStretch(1)
        self.clear_ov_btn = QPushButton("清除画布叠加")
        self.clear_ov_btn.setObjectName("ghost")
        self.clear_ov_btn.clicked.connect(self._clear_overlay_clicked)
        act_row.addWidget(self.clear_ov_btn)
        self.run_btn = QPushButton("计算并输出函数")
        self.run_btn.setObjectName("primary")
        self.run_btn.setDefault(True)
        self.run_btn.clicked.connect(self.run_fit)
        act_row.addWidget(self.run_btn)
        lay.addLayout(act_row)

        # Output function card
        self.res_card = QFrame()
        self.res_card.setObjectName("fitResultCard")
        rc_lay = QVBoxLayout(self.res_card)
        rc_lay.setContentsMargins(12, 10, 12, 10)
        rc_lay.setSpacing(6)

        self.metrics_lbl = QLabel("等待执行拟合…")
        self.metrics_lbl.setWordWrap(True)
        self.metrics_lbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt; font-weight: 600;")
        rc_lay.addWidget(self.metrics_lbl)

        self.formula_t_edit = QLineEdit()
        self.formula_t_edit.setReadOnly(True)
        self.formula_t_edit.setPlaceholderText("相对于时间 t 的函数 y(t) = ...")
        self.formula_t_edit.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9.5pt; font-weight: 700;")
        row_ft = QHBoxLayout()
        row_ft.setSpacing(6)
        row_ft.addWidget(QLabel("函数 y(t):"))
        row_ft.addWidget(self.formula_t_edit, 1)
        self.copy_t_btn = QPushButton("复制")
        self.copy_t_btn.setObjectName("ghost")
        self.copy_t_btn.clicked.connect(lambda: self._copy_text(self.formula_t_edit.text(), self.copy_t_btn))
        row_ft.addWidget(self.copy_t_btn)
        rc_lay.addLayout(row_ft)

        self.formula_tau_edit = QLineEdit()
        self.formula_tau_edit.setReadOnly(True)
        self.formula_tau_edit.setPlaceholderText("相对时间简写 y(τ) = ...")
        self.formula_tau_edit.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt;")
        self._tau_row_w = QWidget()
        row_tau = QHBoxLayout(self._tau_row_w)
        row_tau.setContentsMargins(0, 0, 0, 0)
        row_tau.setSpacing(6)
        row_tau.addWidget(QLabel("简写 y(τ):"))
        row_tau.addWidget(self.formula_tau_edit, 1)
        self.copy_tau_btn = QPushButton("复制")
        self.copy_tau_btn.setObjectName("ghost")
        self.copy_tau_btn.clicked.connect(lambda: self._copy_text(self.formula_tau_edit.text(), self.copy_tau_btn))
        row_tau.addWidget(self.copy_tau_btn)
        rc_lay.addWidget(self._tau_row_w)

        self.code_edit = QLineEdit()
        self.code_edit.setReadOnly(True)
        self.code_edit.setPlaceholderText("Python / C 数学表达式…")
        self.code_edit.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt;")
        row_code = QHBoxLayout()
        row_code.setSpacing(6)
        row_code.addWidget(QLabel("代码式:"))
        row_code.addWidget(self.code_edit, 1)
        self.copy_code_btn = QPushButton("复制")
        self.copy_code_btn.setObjectName("ghost")
        self.copy_code_btn.clicked.connect(lambda: self._copy_text(self.code_edit.text(), self.copy_code_btn))
        row_code.addWidget(self.copy_code_btn)
        rc_lay.addLayout(row_code)

        self.params_detail = QPlainTextEdit()
        self.params_detail.setReadOnly(True)
        self.params_detail.setMinimumHeight(96)
        self.params_detail.setMaximumHeight(118)
        self.params_detail.setPlaceholderText("拟合参数与误差详情…")
        self.params_detail.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt;")
        rc_lay.addWidget(self.params_detail)

        lay.addWidget(self.res_card, 1)

        self.sync_theme()
        self.refresh_context(init_method=init_method, auto_run=True)

    def _build_param_pages(self) -> None:
        # 0: linear
        p0 = QWidget()
        l0 = QVBoxLayout(p0)
        l0.setContentsMargins(0, 2, 0, 2)
        h0 = QLabel("最小二乘直线拟合 y = a·τ + b，直接输出斜率 a（变化率）与截距 b。")
        h0.setObjectName("muted")
        h0.setWordWrap(True)
        l0.addWidget(h0)
        self.param_stack.addWidget(p0)

        # 1: poly
        p1 = QWidget()
        f1 = QFormLayout(p1)
        f1.setContentsMargins(0, 2, 0, 2)
        self.poly_deg_spin = QSpinBox()
        self.poly_deg_spin.setRange(1, 10)
        self.poly_deg_spin.setValue(2)
        self.poly_deg_spin.setToolTip("多项式最高次幂（1–10 阶）")
        self.poly_deg_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f1.addRow("多项式阶数", self.poly_deg_spin)
        self.param_stack.addWidget(p1)

        # 2: sine
        p2 = QWidget()
        f2 = QFormLayout(p2)
        f2.setContentsMargins(0, 2, 0, 2)
        self.sine_freq_spin = QDoubleSpinBox()
        self.sine_freq_spin.setRange(0.0, 100000.0)
        self.sine_freq_spin.setDecimals(3)
        self.sine_freq_spin.setSingleStep(1.0)
        self.sine_freq_spin.setSpecialValueText("自动 (FFT 峰值估计)")
        self.sine_freq_spin.setSuffix(" Hz")
        self.sine_freq_spin.setValue(0.0)
        self.sine_freq_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f2.addRow("初始频率 f₀", self.sine_freq_spin)
        self.sine_fix_chk = QCheckBox("固定上述频率（仅求解幅值 A、相位 φ 与直流偏置 C）")
        self.sine_fix_chk.toggled.connect(lambda _chk: self._schedule_auto_fit())
        f2.addRow("", self.sine_fix_chk)
        self.param_stack.addWidget(p2)

        # 3: damped_sine
        p_ds = QWidget()
        f_ds = QFormLayout(p_ds)
        f_ds.setContentsMargins(0, 2, 0, 2)
        self.dsine_freq_spin = QDoubleSpinBox()
        self.dsine_freq_spin.setRange(0.0, 100000.0)
        self.dsine_freq_spin.setDecimals(3)
        self.dsine_freq_spin.setSingleStep(1.0)
        self.dsine_freq_spin.setSpecialValueText("自动 (FFT 峰值估计)")
        self.dsine_freq_spin.setSuffix(" Hz")
        self.dsine_freq_spin.setValue(0.0)
        self.dsine_freq_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f_ds.addRow("初始频率 f₀", self.dsine_freq_spin)
        self.dsine_fix_chk = QCheckBox("固定上述频率（仅求解衰减率 b、幅值 A、相位 φ 与偏置 C）")
        self.dsine_fix_chk.toggled.connect(lambda _chk: self._schedule_auto_fit())
        f_ds.addRow("", self.dsine_fix_chk)
        self.dsine_b_spin = QDoubleSpinBox()
        self.dsine_b_spin.setRange(-1000.0, 1000.0)
        self.dsine_b_spin.setDecimals(4)
        self.dsine_b_spin.setSingleStep(0.5)
        self.dsine_b_spin.setValue(0.0)
        self.dsine_b_spin.setToolTip("0 表示自动搜索初值；负数为阻尼衰减（如 -2.0）")
        self.dsine_b_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f_ds.addRow("衰减率初值 b₀", self.dsine_b_spin)
        self.param_stack.addWidget(p_ds)

        # 4: exp
        p3 = QWidget()
        f3 = QFormLayout(p3)
        f3.setContentsMargins(0, 2, 0, 2)
        self.exp_off_chk = QCheckBox("包含常数稳态偏置 c   (a·e^(b·τ) + c)")
        self.exp_off_chk.setChecked(True)
        self.exp_off_chk.toggled.connect(lambda _chk: self._schedule_auto_fit())
        f3.addRow("模型形式", self.exp_off_chk)
        self.exp_b_spin = QDoubleSpinBox()
        self.exp_b_spin.setRange(-1000.0, 1000.0)
        self.exp_b_spin.setDecimals(4)
        self.exp_b_spin.setSingleStep(0.5)
        self.exp_b_spin.setValue(0.0)
        self.exp_b_spin.setToolTip("0 表示自动估计初值；负数为衰减（如 -2.0），正数为增长")
        self.exp_b_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f3.addRow("衰减/增长率初值 b₀", self.exp_b_spin)
        self.param_stack.addWidget(p3)

        # 5: log
        p4 = QWidget()
        f4 = QFormLayout(p4)
        f4.setContentsMargins(0, 2, 0, 2)
        self.log_shift_spin = QDoubleSpinBox()
        self.log_shift_spin.setRange(-1000.0, 10000.0)
        self.log_shift_spin.setDecimals(4)
        self.log_shift_spin.setSingleStep(0.25)
        self.log_shift_spin.setValue(1.0)
        self.log_shift_spin.setSuffix(" s")
        self.log_shift_spin.setToolTip("保证对数自变量 τ + s > 0")
        self.log_shift_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f4.addRow("正向偏移量 s", self.log_shift_spin)
        self.param_stack.addWidget(p4)

        # 6: power
        p5 = QWidget()
        f5 = QFormLayout(p5)
        f5.setContentsMargins(0, 2, 0, 2)
        self.pow_off_chk = QCheckBox("包含常数偏置 c   (a·(τ + s)^b + c)")
        self.pow_off_chk.setChecked(True)
        self.pow_off_chk.toggled.connect(lambda _chk: self._schedule_auto_fit())
        f5.addRow("模型形式", self.pow_off_chk)
        self.pow_shift_spin = QDoubleSpinBox()
        self.pow_shift_spin.setRange(0.0001, 10000.0)
        self.pow_shift_spin.setDecimals(4)
        self.pow_shift_spin.setSingleStep(0.1)
        self.pow_shift_spin.setValue(0.1)
        self.pow_shift_spin.setSuffix(" s")
        self.pow_shift_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f5.addRow("正向偏移量 s", self.pow_shift_spin)
        self.param_stack.addWidget(p5)

        # 7: gaussian
        p6 = QWidget()
        f6 = QFormLayout(p6)
        f6.setContentsMargins(0, 2, 0, 2)
        self.gauss_off_chk = QCheckBox("包含基线偏置 C   (A·exp(-(τ−μ)²/(2σ²)) + C)")
        self.gauss_off_chk.setChecked(True)
        self.gauss_off_chk.toggled.connect(lambda _chk: self._schedule_auto_fit())
        f6.addRow("模型形式", self.gauss_off_chk)
        self.gauss_mu_spin = QDoubleSpinBox()
        self.gauss_mu_spin.setRange(-1.0, 10000.0)
        self.gauss_mu_spin.setDecimals(4)
        self.gauss_mu_spin.setSingleStep(0.05)
        self.gauss_mu_spin.setSpecialValueText("自动 (区间峰值时刻)")
        self.gauss_mu_spin.setSuffix(" s")
        self.gauss_mu_spin.setValue(-1.0)
        self.gauss_mu_spin.valueChanged.connect(lambda _v: self._schedule_auto_fit())
        f6.addRow("中心位置初值 μ₀", self.gauss_mu_spin)
        self.param_stack.addWidget(p6)

    def sync_theme(self) -> None:
        clear_frosted_cache(self)
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        bg = cfg.get("card_bg", "#1C212E" if is_dark else "#D6DCE9")
        border = cfg.get("border", "#3E4761" if is_dark else "#9EA8BE")
        fg = cfg.get("fg", "#E2E6F2" if is_dark else "#181C26")
        in_bg = cfg.get("plot_bg", "#101420" if is_dark else "#CBD2DF")
        css = f"QFrame#fitParamCard, QFrame#fitResultCard {{ background-color: {bg}; border: 1px solid {border}; border-radius: 10px; }}"
        self.param_card.setStyleSheet(css)
        self.res_card.setStyleSheet(css)
        self.params_detail.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {in_bg}; color: {fg}; border: 1px solid {border}; "
            f"border-radius: 8px; padding: 6px; font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt; }}"
        )

    def set_method(self, method: str) -> None:
        idx = self.method_cb.findData(method)
        if idx >= 0:
            self.method_cb.setCurrentIndex(idx)

    def _sync_var_choices(self) -> bool:
        items = self._get_items()
        entries = [(it.var.name, it.var.name) for it in items]
        return _sync_combo_items(self.var_cb, entries)

    def refresh_context(self, init_method: str | None = None, auto_run: bool = False) -> None:
        self._sync_var_choices()

        pair = self._get_ab_pair()
        if pair is not None:
            t0 = min(pair[0], pair[1])
            t1 = max(pair[0], pair[1])
            dt_s, fq_s = fmt_dt_interval(pair[1] - pair[0])
            lbl_txt = f"当前测量区间: [{t0:.4f}s, {t1:.4f}s]   Δt = {dt_s}   1/Δt = {fq_s}"
            if self._interval_lbl.text() != lbl_txt:
                self._interval_lbl.setText(lbl_txt)
            b_key = (round(t0, 6), round(t1, 6))
            if b_key != self._last_ab_bounds:
                self._last_ab_bounds = b_key
                if self.tbase_cb.currentData() == "relative":
                    self.t0_spin.blockSignals(True)
                    self.t0_spin.setValue(t0)
                    self.t0_spin.blockSignals(False)
        else:
            self._last_ab_bounds = None
            empty_txt = "当前未激活 A/B 双标尺（请先在波形画布放置两根标尺）"
            if self._interval_lbl.text() != empty_txt:
                self._interval_lbl.setText(empty_txt)

        if init_method is not None:
            self.method_cb.blockSignals(True)
            self.set_method(init_method)
            idx = max(0, min(self.param_stack.count() - 1, self.method_cb.currentIndex()))
            self.param_stack.setCurrentIndex(idx)
            self.method_cb.blockSignals(False)
        is_rel = (self.tbase_cb.currentData() == "relative")
        self.t0_spin.setEnabled(is_rel)
        if auto_run and pair is not None and self.var_cb.count() > 0:
            self._auto_fit_timer.stop()
            self.run_fit()

    def _schedule_auto_fit(self) -> None:
        if self._get_ab_pair() is not None and self.var_cb.count() > 0:
            self._auto_fit_timer.start()

    def _on_overlay_toggled(self, checked: bool) -> None:
        vname = str(self.var_cb.currentData() or "")
        if not checked:
            if self._on_clear_overlay is not None:
                self._on_clear_overlay(vname or None)
        else:
            self._schedule_auto_fit()

    def _on_var_or_interval_changed(self) -> None:
        self._schedule_auto_fit()

    def _on_method_changed(self) -> None:
        idx = max(0, min(self.param_stack.count() - 1, self.method_cb.currentIndex()))
        self.param_stack.setCurrentIndex(idx)
        self._schedule_auto_fit()

    def _on_time_base_changed(self) -> None:
        is_rel = (self.tbase_cb.currentData() == "relative")
        self.t0_spin.setEnabled(is_rel)
        self._schedule_auto_fit()

    def _collect_params(self) -> dict:
        m = str(self.method_cb.currentData() or "linear")
        p: dict = {
            "time_base": str(self.tbase_cb.currentData() or "relative"),
            "t0": float(self.t0_spin.value()),
        }
        if m == "poly":
            p["degree"] = int(self.poly_deg_spin.value())
        elif m == "sine":
            p["freq_hz"] = float(self.sine_freq_spin.value())
            p["fix_freq"] = bool(self.sine_fix_chk.isChecked())
        elif m == "damped_sine":
            p["freq_hz"] = float(self.dsine_freq_spin.value())
            p["fix_freq"] = bool(self.dsine_fix_chk.isChecked())
            p["b_init"] = float(self.dsine_b_spin.value())
        elif m == "exp":
            p["with_offset"] = bool(self.exp_off_chk.isChecked())
            p["b_init"] = float(self.exp_b_spin.value())
        elif m == "log":
            p["x_shift"] = float(self.log_shift_spin.value())
        elif m == "power":
            p["with_offset"] = bool(self.pow_off_chk.isChecked())
            p["x_shift"] = float(self.pow_shift_spin.value())
        elif m == "gaussian":
            p["with_offset"] = bool(self.gauss_off_chk.isChecked())
            p["mu_init"] = float(self.gauss_mu_spin.value())
        return p

    def run_fit(self) -> dict | None:
        self._auto_fit_timer.stop()
        pair = self._get_ab_pair()
        if pair is None:
            self.metrics_lbl.setText("未找到 A/B 双标尺，请先在画布中键点击两处设置区间。")
            return None
        vname = str(self.var_cb.currentData() or "")
        item = next((it for it in self._get_items() if it.var.name == vname), None)
        if item is None:
            self.metrics_lbl.setText("请先选择需要拟合的通道变量。")
            return None

        ts, ys = extract_interval_xy(item, pair[0], pair[1])
        method = str(self.method_cb.currentData() or "linear")
        res = fit_interval_curve(ts, ys, method, self._collect_params())
        self._last_result = res
        if not res.get("ok"):
            self.metrics_lbl.setText(f"拟合失败: {res.get('error', '未知错误')}")
            self.formula_t_edit.clear()
            self.formula_tau_edit.clear()
            self.code_edit.clear()
            self.params_detail.setPlainText("")
            if self._on_clear_overlay is not None:
                self._on_clear_overlay(vname)
            return res

        note_s = f"   |   {res['note']}" if res.get("note") else ""
        self.metrics_lbl.setText(
            f"{res['method_label']}   ·   N = {res['n']}   ·   R² = {res['r2']:.6f}   ·   RMSE = {res['rmse']:.6g}{note_s}"
        )
        self.formula_t_edit.setText(res["formula_t"])
        self.formula_t_edit.setCursorPosition(0)
        show_tau = abs(float(res["t_ref"])) > 1e-12
        self._tau_row_w.setVisible(show_tau)
        self.formula_tau_edit.setText(res["formula_tau"])
        self.formula_tau_edit.setCursorPosition(0)
        self.code_edit.setText(res["code_expr"])
        self.code_edit.setCursorPosition(0)

        detail_lines = [f"{k} = {v:.8g}" for k, v in res.get("params", {}).items()]
        detail_lines.append(f"MAE = {res['mae']:.6g}    最大残差 = {res['max_err']:.6g}")
        self.params_detail.setPlainText("\n".join(detail_lines))

        if self.overlay_chk.isChecked() and self._on_apply_overlay is not None:
            self._on_apply_overlay(vname, res)
        return res

    def _clear_overlay_clicked(self) -> None:
        if self._on_clear_overlay is not None:
            self._on_clear_overlay(None)

    def _copy_text(self, text: str, btn: QPushButton) -> None:
        if not text:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        btn.setText("✓ 已复制")
        QTimer.singleShot(1200, btn, lambda b=btn: b.setText("复制"))


def _fmt_spec_period(freq_hz: float) -> str:
    """Format reciprocal oscillation period 1/f cleanly."""
    if freq_hz <= 1e-9:
        return "--"
    T = 1.0 / freq_hz
    if T >= 1.0:
        return f"{T:.4g} s"
    if T >= 1e-3:
        return f"{T * 1e3:.4g} ms"
    return f"{T * 1e6:.4g} µs"


class _IntervalPeaksModel(QAbstractTableModel):
    """Read-only table model displaying dominant FFT spectral peaks in an A/B interval."""

    COLS = ("通道", "峰值频率 f (Hz)", "对应周期 T", "幅值 / dB", "相对主峰占比")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[tuple[str, str, str, str, str, str]] = []

    def set_rows(self, rows: list[tuple[str, str, str, str, str, str]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, _parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return len(self._rows)

    def columnCount(self, _parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return len(self.COLS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(self.COLS):
            return self.COLS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        if not (0 <= r < len(self._rows) and 0 <= c < len(self.COLS)):
            return None
        row = self._rows[r]
        if role == Qt.DisplayRole:
            return row[c]
        if role == Qt.ForegroundRole and c == 0:
            return QColor(row[5])
        if role == Qt.TextAlignmentRole and c >= 1:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None


class _IntervalSpectrumCanvas(QWidget):
    """Anti-aliased FFT magnitude spectrum canvas for fixed A/B interval slices."""

    def __init__(self, get_cfg: Callable[[], dict], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._get_cfg = get_cfg
        self._spectra: list[dict] = []
        self._f_lo = 0.0
        self._f_hi = 1.0
        self._db_scale = False
        self._show_peaks = True
        self._empty_hint = "等待分析 A/B 区间频谱…"
        self._hover_x: int | None = None
        self.setMinimumHeight(180)
        self.setMouseTracking(True)

    def set_data(
        self,
        spectra: list[dict],
        f_lo: float,
        f_hi: float,
        db_scale: bool,
        show_peaks: bool,
        empty_hint: str = "",
    ) -> None:
        self._spectra = spectra
        self._f_lo = float(f_lo)
        self._f_hi = max(float(f_lo) + 1e-4, float(f_hi))
        self._db_scale = bool(db_scale)
        self._show_peaks = bool(show_peaks)
        self._empty_hint = empty_hint
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._hover_x = int(round(event.position().x()))
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover_x = None
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        cfg = self._get_cfg()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), {**cfg, "bg_win_opacity": 100})
        if w < 100 or h < 90:
            p.end()
            return

        fg_col = QColor(cfg.get("plot_fg", "#E2E2E9"))
        muted_col = QColor(cfg.get("muted", "#C4C6D0"))
        grid_col = QColor(cfg.get("grid", "#23262F"))
        left, right, top, bot = 58, 18, 24, 30
        xw = max(10.0, float(w - left - right))
        yh = max(10.0, float(h - top - bot))

        if not self._spectra:
            p.setPen(QPen(grid_col, 1))
            p.drawRect(left, top, int(xw), int(yh))
            p.setPen(muted_col)
            p.drawText(left, top, int(xw), int(yh), Qt.AlignCenter, self._empty_hint or "区间样本不足 (需 ≥ 8 点)")
            p.end()
            return

        f_lo = self._f_lo
        f_hi = max(f_lo + 1e-4, self._f_hi)
        f_span = f_hi - f_lo

        ymin = ymax = None
        for sp in self._spectra:
            freqs = sp["freqs"]
            mags = sp["mags"]
            mask = (freqs >= f_lo) & (freqs <= f_hi)
            sub_m = mags[mask] if np.any(mask) else mags
            cmin, cmax = float(sub_m.min()), float(sub_m.max())
            ymin = cmin if ymin is None else min(ymin, cmin)
            ymax = cmax if ymax is None else max(ymax, cmax)
        if ymin is None or ymax is None:
            ymin, ymax = 0.0, 1.0
        if not self._db_scale:
            ymin = min(0.0, ymin)
        if ymax - ymin < 1e-9:
            ymax = ymin + 1.0
        ypad = (ymax - ymin) * 0.14
        ymax += ypad
        if self._db_scale:
            ymin -= ypad * 0.45
        yspan = ymax - ymin

        p.setPen(QPen(grid_col, 1))
        for i in range(5):
            yy = top + yh * i / 4
            p.drawLine(QPointF(left, yy), QPointF(w - right, yy))
        for i in range(6):
            xx = left + xw * i / 5
            p.drawLine(QPointF(xx, top), QPointF(xx, h - bot))
        p.drawRect(left, top, int(xw), int(yh))

        axis_font = mono_font(8)
        p.setFont(axis_font)
        p.setPen(muted_col)
        for i in range(5):
            yv = ymax - yspan * i / 4
            p.drawText(2, int(top + yh * i / 4) - 7, left - 6, 14, Qt.AlignRight | Qt.AlignVCenter, _fmt_y(yv, yspan))
        for i in range(6):
            fv = f_lo + f_span * i / 5
            ftxt = f"{fv:.2f}Hz" if f_span < 10.0 else (f"{fv:.1f}Hz" if f_span < 80.0 else f"{fv:.0f}Hz")
            p.drawText(int(left + xw * i / 5) - 32, h - bot + 4, 64, 18, Qt.AlignCenter, ftxt)

        p.save()
        p.setClipRect(left, top, int(xw), int(yh))
        lw = float(cfg.get("wave_line_width", 1.8))
        placed_labels: list[tuple[float, float]] = []
        for sp in self._spectra:
            freqs = sp["freqs"]
            mags = sp["mags"]
            pks = sp["peaks"]
            col = QColor(sp["color"])
            i0 = max(0, int(np.searchsorted(freqs, f_lo, side="left")) - 1)
            i1 = min(len(freqs), int(np.searchsorted(freqs, f_hi, side="right")) + 1)
            if i1 - i0 >= 2:
                sf = freqs[i0:i1]
                sm = mags[i0:i1]
                px_l = (left + (sf - f_lo) / f_span * xw).tolist()
                py_l = (top + (ymax - sm) / yspan * yh).tolist()
                segs = [QLineF(px_l[k], py_l[k], px_l[k + 1], py_l[k + 1]) for k in range(len(px_l) - 1)]
                if segs:
                    p.setPen(QPen(col, lw, Qt.SolidLine, Qt.FlatCap))
                    p.drawLines(segs)
            if self._show_peaks and pks:
                unit = "dB" if self._db_scale else ""
                for pk_f, pk_val in pks:
                    if not (f_lo <= pk_f <= f_hi):
                        continue
                    pkx = left + (pk_f - f_lo) / f_span * xw
                    pky = top + (ymax - pk_val) / yspan * yh
                    p.setBrush(col)
                    p.setPen(Qt.NoPen)
                    p.drawEllipse(QPointF(pkx, pky), 3.4, 3.4)
                    tx = min(w - right - 108, max(float(left + 4), pkx + 5))
                    ty = max(top + 14, pky - 4)
                    for ox, oy in placed_labels:
                        if abs(tx - ox) < 88 and abs(ty - oy) < 14:
                            ty = min(top + yh - 6, oy + 14)
                    placed_labels.append((tx, ty))
                    p.setPen(col)
                    p.drawText(QPointF(tx, ty), f"{pk_f:.2f}Hz ({pk_val:.3g}{unit})")
        p.restore()

        if self._hover_x is not None and left <= self._hover_x <= w - right:
            hx = float(self._hover_x)
            hf = f_lo + (hx - left) / max(1.0, xw) * f_span
            p.setPen(QPen(muted_col, 1.0, Qt.DashLine))
            p.drawLine(QPointF(hx, top), QPointF(hx, h - bot))
            p.setPen(fg_col)
            txt = f"f = {hf:.3g} Hz   T = {_fmt_spec_period(hf)}"
            p.drawText(QPointF(min(w - right - 165, max(float(left + 6), hx + 6)), top + 15), txt)
        p.end()


class IntervalSpectrumDialog(QDialog):
    """Interactive A/B interval FFT magnitude spectrum & peak analyzer dialog."""

    def __init__(
        self,
        parent: QWidget,
        get_items: Callable[[], list[WatchItem]],
        get_ab_pair: Callable[[], tuple[float, float] | None],
        get_cfg: Callable[[], dict],
    ) -> None:
        super().__init__(parent)
        self._get_items = get_items
        self._get_ab_pair = get_ab_pair
        self._get_cfg = get_cfg
        self._last_spectra: list[dict] = []

        self.setWindowTitle("A/B 区间频谱分析 (FFT)")
        self.resize(760, 670)
        self.setModal(False)
        self._dlg_anim = DialogOpenAnimator(self, self._get_cfg)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self._interval_lbl = QLabel("")
        self._interval_lbl.setObjectName("muted")
        self._interval_lbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt;")
        lay.addWidget(self._interval_lbl)

        self.ctrl_card = QFrame()
        self.ctrl_card.setObjectName("specCtrlCard")
        cc_lay = QVBoxLayout(self.ctrl_card)
        cc_lay.setContentsMargins(12, 10, 12, 10)
        cc_lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("分析通道:"))
        self.var_cb = _ChannelComboBox(on_before_popup=lambda: self._sync_var_choices())
        self.var_cb.currentIndexChanged.connect(lambda _i: self.run_analysis())
        row1.addWidget(self.var_cb, 2)

        row1.addWidget(QLabel("窗函数:"))
        self.win_cb = QComboBox()
        self.win_cb.addItems(["Hann", "Hamming", "Blackman", "矩形"])
        self.win_cb.currentIndexChanged.connect(lambda _i: self.run_analysis())
        row1.addWidget(self.win_cb)

        row1.addWidget(QLabel("频率范围:"))
        self.fmode_cb = QComboBox()
        self.fmode_cb.addItem("自动居中 (突出主峰)", "auto")
        self.fmode_cb.addItem("全频段 (0 ~ Nyquist)", "full")
        self.fmode_cb.addItem("手动范围", "manual")
        self.fmode_cb.currentIndexChanged.connect(self._on_fmode_changed)
        row1.addWidget(self.fmode_cb, 1)
        cc_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(10)
        self.dc_chk = QCheckBox("去直流分量")
        self.dc_chk.setChecked(True)
        self.dc_chk.toggled.connect(lambda _c: self.run_analysis())
        row2.addWidget(self.dc_chk)

        self.db_chk = QCheckBox("dB 刻度")
        self.db_chk.setChecked(False)
        self.db_chk.toggled.connect(lambda _c: self.run_analysis())
        row2.addWidget(self.db_chk)

        self.peaks_chk = QCheckBox("标注峰值")
        self.peaks_chk.setChecked(True)
        self.peaks_chk.toggled.connect(lambda _c: self.run_analysis())
        row2.addWidget(self.peaks_chk)

        self._manual_w = QWidget()
        mw_l = QHBoxLayout(self._manual_w)
        mw_l.setContentsMargins(4, 0, 0, 0)
        mw_l.setSpacing(4)
        self.fmin_spin = QDoubleSpinBox()
        self.fmin_spin.setRange(0.0, 100000.0)
        self.fmin_spin.setDecimals(2)
        self.fmin_spin.setValue(0.0)
        self.fmin_spin.setSuffix(" Hz")
        self.fmin_spin.setFixedWidth(96)
        self.fmin_spin.valueChanged.connect(lambda _v: self.run_analysis())
        self.fmax_spin = QDoubleSpinBox()
        self.fmax_spin.setRange(0.05, 100000.0)
        self.fmax_spin.setDecimals(2)
        self.fmax_spin.setValue(50.0)
        self.fmax_spin.setSuffix(" Hz")
        self.fmax_spin.setFixedWidth(96)
        self.fmax_spin.valueChanged.connect(lambda _v: self.run_analysis())
        mw_l.addWidget(QLabel("区间:"))
        mw_l.addWidget(self.fmin_spin)
        mw_l.addWidget(QLabel("~"))
        mw_l.addWidget(self.fmax_spin)
        self._manual_w.setVisible(False)
        row2.addWidget(self._manual_w)

        row2.addStretch(1)
        self.refresh_btn = QPushButton("重新计算")
        self.refresh_btn.setObjectName("ghost")
        self.refresh_btn.clicked.connect(self.run_analysis)
        row2.addWidget(self.refresh_btn)

        self.copy_btn = QPushButton("复制峰值结果")
        self.copy_btn.setObjectName("primary")
        self.copy_btn.clicked.connect(self._copy_summary)
        row2.addWidget(self.copy_btn)
        cc_lay.addLayout(row2)
        lay.addWidget(self.ctrl_card)

        self.canvas_card = QFrame()
        self.canvas_card.setObjectName("specCanvasCard")
        cv_lay = QVBoxLayout(self.canvas_card)
        cv_lay.setContentsMargins(8, 8, 8, 8)
        self.canvas = _IntervalSpectrumCanvas(self._get_cfg, self.canvas_card)
        cv_lay.addWidget(self.canvas)
        lay.addWidget(self.canvas_card, 3)

        self.table_card = QFrame()
        self.table_card.setObjectName("specTableCard")
        tb_lay = QVBoxLayout(self.table_card)
        tb_lay.setContentsMargins(12, 10, 12, 10)
        tb_lay.setSpacing(6)

        self.summary_lbl = QLabel("等待计算频谱…")
        self.summary_lbl.setWordWrap(True)
        self.summary_lbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.8pt; font-weight: 600;")
        tb_lay.addWidget(self.summary_lbl)

        self._peaks_model = _IntervalPeaksModel(self)
        self.peaks_table = QTableView()
        self.peaks_table.setModel(self._peaks_model)
        self.peaks_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.peaks_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.peaks_table.setAlternatingRowColors(True)
        self.peaks_table.verticalHeader().setVisible(False)
        self.peaks_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.peaks_table.setMinimumHeight(96)
        self.peaks_table.setMaximumHeight(165)
        tb_lay.addWidget(self.peaks_table)
        lay.addWidget(self.table_card, 1)

        self.sync_theme()
        self.refresh_context(auto_run=True)

    def sync_theme(self) -> None:
        clear_frosted_cache(self)
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        bg = cfg.get("card_bg", "#1C212E" if is_dark else "#D6DCE9")
        border = cfg.get("border", "#3E4761" if is_dark else "#9EA8BE")
        css = (
            f"QFrame#specCtrlCard, QFrame#specCanvasCard, QFrame#specTableCard "
            f"{{ background-color: {bg}; border: 1px solid {border}; border-radius: 10px; }}"
        )
        self.ctrl_card.setStyleSheet(css)
        self.canvas_card.setStyleSheet(css)
        self.table_card.setStyleSheet(css)
        self.canvas.update()

    def _on_fmode_changed(self) -> None:
        is_man = (self.fmode_cb.currentData() == "manual")
        self._manual_w.setVisible(is_man)
        self.run_analysis()

    def _sync_var_choices(self) -> bool:
        items = [it for it in self._get_items() if not it.var.is_struct]
        entries = [("__all__", "全部可见通道 (多通道叠加)")] + [(it.var.name, it.var.name) for it in items]
        return _sync_combo_items(self.var_cb, entries, fallback_data="__all__")

    def refresh_context(self, auto_run: bool = True) -> None:
        self._sync_var_choices()

        pair = self._get_ab_pair()
        if pair is not None:
            t0 = min(pair[0], pair[1])
            t1 = max(pair[0], pair[1])
            dt_s, fq_s = fmt_dt_interval(t1 - t0)
            lbl_txt = f"当前分析区间: [{t0:.4f}s, {t1:.4f}s]   Δt = {dt_s}   基频分辨率 1/Δt = {fq_s}"
            if self._interval_lbl.text() != lbl_txt:
                self._interval_lbl.setText(lbl_txt)
        else:
            empty_txt = "当前未激活 A/B 双标尺（请先在波形画布放置两根标尺）"
            if self._interval_lbl.text() != empty_txt:
                self._interval_lbl.setText(empty_txt)
        if auto_run:
            self.run_analysis()

    def run_analysis(self) -> list[dict]:
        pair = self._get_ab_pair()
        if pair is None:
            self._last_spectra = []
            self._peaks_model.set_rows([])
            self.summary_lbl.setText("未找到 A/B 双标尺，请先在画布中键点击两处设置区间。")
            self.canvas.set_data([], 0.0, 1.0, self.db_chk.isChecked(), self.peaks_chk.isChecked(), "请先在波形画布放置 A/B 双标尺")
            return []

        items = [it for it in self._get_items() if it.visible and not it.var.is_struct]
        if not items:
            items = [it for it in self._get_items() if not it.var.is_struct]
        sel = str(self.var_cb.currentData() or "__all__")
        if sel != "__all__":
            items = [it for it in items if it.var.name == sel]

        win_fn = self.win_cb.currentText()
        rm_dc = self.dc_chk.isChecked()
        db_scale = self.db_chk.isChecked()
        show_pks = self.peaks_chk.isChecked()

        spectra: list[dict] = []
        for it in items:
            ts, ys = extract_interval_xy(it, pair[0], pair[1])
            if len(ts) < 8:
                continue
            span = float(ts[-1] - ts[0])
            if span <= 1e-6:
                continue
            zero_pad = max(4, min(16, 2048 // max(32, len(ts))))
            freqs, mags, pk_f, pk_val = compute_fft_spectrum(
                ts, ys, window_fn=win_fn, remove_dc=rm_dc, db_scale=db_scale, zero_pad=zero_pad, min_points=8,
            )
            if len(freqs) < 2:
                continue
            pks = extract_significant_peaks(
                freqs, mags, db_scale=db_scale, remove_dc=rm_dc, min_bin_sep=max(2, zero_pad * 2),
            )
            if not pks and pk_f > 0.0:
                pks = [(pk_f, pk_val)]
            fs_est = (len(ts) - 1) / span
            spectra.append({
                "name": it.var.name,
                "color": it.color,
                "n": len(ts),
                "span": span,
                "fs": fs_est,
                "df": 1.0 / span,
                "freqs": freqs,
                "mags": mags,
                "peaks": pks,
                "pk_f": pk_f,
                "pk_val": pk_val,
            })

        self._last_spectra = spectra
        if not spectra:
            self._peaks_model.set_rows([])
            self.summary_lbl.setText("当前 [A, B] 区间有效样本不足 (需 ≥ 8 个连续采样点且 Δt > 0)，请拉宽标尺间距。")
            self.canvas.set_data([], 0.0, 1.0, db_scale, show_pks, "区间样本不足 (需 ≥ 8 点)")
            return []

        nyq_max = max(float(sp["freqs"][-1]) for sp in spectra)
        if nyq_max <= 1e-6:
            nyq_max = 1.0
        fmode = str(self.fmode_cb.currentData() or "auto")
        if fmode == "manual":
            f_lo = max(0.0, min(float(self.fmin_spin.value()), nyq_max - 0.05))
            f_hi = max(f_lo + 0.05, min(float(self.fmax_spin.value()), nyq_max))
        elif fmode == "auto":
            f_lo, f_hi = compute_fft_auto_range([sp["peaks"] for sp in spectra], nyq_max, db_scale)
        else:
            f_lo, f_hi = 0.0, nyq_max

        self.canvas.set_data(spectra, f_lo, f_hi, db_scale, show_pks)

        rows: list[tuple[str, str, str, str, str, str]] = []
        top_msg_parts: list[str] = []
        for sp in spectra:
            ref_val = sp["pk_val"]
            if sp["peaks"]:
                ref_val = max(v for _, v in sp["peaks"])
            for pk_f, pk_val in sp["peaks"]:
                if db_scale:
                    amp_s = f"{pk_val:.2f} dB"
                    pct = 100.0 * (10.0 ** ((pk_val - ref_val) / 20.0))
                else:
                    amp_s = f"{pk_val:.5g}"
                    pct = 100.0 * (pk_val / ref_val) if ref_val > 1e-12 else 0.0
                rows.append((
                    sp["name"],
                    f"{pk_f:.4f}",
                    _fmt_spec_period(pk_f),
                    amp_s,
                    f"{pct:.1f}%",
                    sp["color"],
                ))
            top_f = sp["peaks"][0][0] if sp["peaks"] else sp["pk_f"]
            top_msg_parts.append(f"{sp['name']}: 主峰 {top_f:.3f} Hz ({_fmt_spec_period(top_f)})")

        self._peaks_model.set_rows(rows)
        s0 = spectra[0]
        self.summary_lbl.setText(
            f"通道数 {len(spectra)} · fs ≈ {s0['fs']:.1f} Hz · N = {s0['n']} · Δf ≈ {s0['df']:.3f} Hz   |   "
            + "   ;   ".join(top_msg_parts[:3])
        )
        return spectra

    def _copy_summary(self) -> None:
        if not self._last_spectra:
            return
        lines = [self._interval_lbl.text(), self.summary_lbl.text(), "--- 峰值明细 ---"]
        for r in range(self._peaks_model.rowCount()):
            vals = [self._peaks_model.index(r, c).data() for c in range(self._peaks_model.columnCount())]
            lines.append(" | ".join(str(v) for v in vals))
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText("\n".join(lines))
        self.copy_btn.setText("✓ 已复制")
        QTimer.singleShot(1200, self.copy_btn, lambda b=self.copy_btn: b.setText("复制峰值结果"))


class UpdateDialog(QDialog):
    """Interactive M3 prompt shown only when a newer LiveDebug version is available."""

    def __init__(
        self,
        parent: QWidget,
        cfg: dict,
        info: UpdateInfo,
        on_apply_fn: Callable[[UpdateInfo], UpdateApplyResult] = apply_update,
        on_restart_fn: Callable[[], None] | None = None,
        on_skip_fn: Callable[[UpdateInfo], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("发现新版本")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("updateCard")
        self.setModal(True)
        self.resize(540, 390)
        self.setMinimumSize(460, 320)

        self.cfg = cfg
        self._dlg_anim = DialogOpenAnimator(self, lambda: self.cfg)
        self.info = info
        self.action = "later"
        self._on_apply_fn = on_apply_fn
        self._on_restart_fn = on_restart_fn
        self._on_skip_fn = on_skip_fn
        self._drag_offset = None
        self._apply_res: UpdateApplyResult | None = None
        self._apply_done = False

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(60)
        self._poll_timer.timeout.connect(self._poll_apply_worker)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 18)
        lay.setSpacing(12)

        # Header
        hdr = QWidget()
        hdr.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        title_lbl = QLabel("发现新版本 · Live Debug")
        title_lbl.setObjectName("section")
        cls_btn = QPushButton("✕")
        cls_btn.setObjectName("ghost")
        cls_btn.setFixedSize(26, 26)
        cls_btn.setStyleSheet("padding: 0px; border-radius: 13px;")
        cls_btn.setAutoDefault(False)
        cls_btn.clicked.connect(self.on_later)
        hl.addWidget(title_lbl)
        hl.addStretch(1)
        hl.addWidget(cls_btn)
        lay.addWidget(hdr)

        cur_txt = f"v{info.current_version}"
        if info.current_commit:
            cur_txt += f" ({info.current_commit})"
        new_txt = f"v{info.latest_version}" if info.latest_version else "最新版本"
        if info.latest_commit:
            new_txt += f" ({info.latest_commit})"
        mode_map = {"git": "Git 仓库", "source_zip": "源码包", "frozen": "安装包/可执行文件"}
        mode_txt = mode_map.get(info.install_mode, info.install_mode)

        ver_lbl = QLabel(f"当前版本：{cur_txt}   →   最新版本：{new_txt}")
        ver_lbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-weight: 700; font-size: 9.5pt;")
        ver_lbl.setWordWrap(True)
        lay.addWidget(ver_lbl)

        sub_hint = f"安装方式：{mode_txt}"
        if info.commits_behind > 0 and info.install_mode == "git":
            sub_hint += f" · 领先 {info.commits_behind} 个新提交"
        meta_lbl = QLabel(sub_hint)
        meta_lbl.setObjectName("muted")
        lay.addWidget(meta_lbl)

        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setReadOnly(True)
        self.notes_edit.setPlainText(info.release_notes or "包含功能改进与系统兼容性优化。")
        lay.addWidget(self.notes_edit, 1)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("muted")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setVisible(False)
        lay.addWidget(self.status_lbl)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.skip_btn = QPushButton("跳过此版本")
        self.skip_btn.setObjectName("ghost")
        self.skip_btn.setAutoDefault(False)
        self.skip_btn.clicked.connect(self.on_skip)

        self.later_btn = QPushButton("暂不更新")
        self.later_btn.setObjectName("ghost")
        self.later_btn.setAutoDefault(False)
        self.later_btn.clicked.connect(self.on_later)

        self.update_btn = QPushButton("前往下载" if info.install_mode == "frozen" else "立即更新")
        self.update_btn.setObjectName("primary")
        self.update_btn.setAutoDefault(False)
        self.update_btn.clicked.connect(self.on_update)

        btns.addWidget(self.skip_btn)
        btns.addStretch(1)
        btns.addWidget(self.later_btn)
        btns.addWidget(self.update_btn)
        lay.addLayout(btns)
        self._backdrop_watcher = BackdropRefreshWatcher(self)
        self.sync_theme()

    def sync_theme(self) -> None:
        clear_frosted_cache(self)
        is_dark = self.cfg.get("theme", "dark") == "dark"
        in_bg = self.cfg.get("plot_bg", "#101420" if is_dark else "#CBD2DF")
        fg = self.cfg.get("fg", "#E2E6F2" if is_dark else "#181C26")
        bd = hex_to_rgba(self.cfg.get("border", "#3E4761"), 120)
        self.notes_edit.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {in_bg}; color: {fg}; border: 1px solid {bd}; "
            f"border-radius: 10px; padding: 8px; font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt; }}"
        )
        self.update()

    def on_skip(self) -> None:
        self.action = "skip"
        if self._on_skip_fn is not None:
            self._on_skip_fn(self.info)
        self.reject()

    def on_later(self) -> None:
        self.action = "later"
        self.reject()

    def on_update(self) -> None:
        self.skip_btn.setEnabled(False)
        self.later_btn.setEnabled(False)
        self.update_btn.setEnabled(False)
        self.status_lbl.setVisible(True)
        self.status_lbl.setText("正在获取更新并应用，请稍候…")
        self._apply_done = False
        self._apply_res = None

        def _worker() -> None:
            res = self._on_apply_fn(self.info)
            self._apply_res = res
            self._apply_done = True

        threading.Thread(target=_worker, daemon=True).start()
        self._poll_timer.start()

    def _poll_apply_worker(self) -> None:
        if not self._apply_done or self._apply_res is None:
            return
        self._poll_timer.stop()
        res = self._apply_res
        if res.success:
            self.action = "updated"
            self.status_lbl.setText(res.message or "更新成功")
            if res.needs_restart:
                self.accept()
                if self._on_restart_fn is not None:
                    self._on_restart_fn()
            else:
                self.accept()
            return

        self.skip_btn.setEnabled(True)
        self.later_btn.setEnabled(True)
        self.update_btn.setEnabled(True)
        self.status_lbl.setText(res.error or "更新失败")

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        paint_frosted_glass(
            self,
            p,
            backdrop=self.parentWidget(),
            cfg=self.cfg,
            radius=18.0,
            round_right=True,
            use_cache=True,
        )

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and event.position().y() <= 46:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._poll_timer.stop()
        super().closeEvent(event)


class FaultDiagnosisDialog(QDialog):
    """M3 frosted one-click Cortex-M HardFault diagnosis & register report dialog."""

    def __init__(
        self,
        parent: QWidget,
        cfg: dict,
        report: FaultReport,
        *,
        is_mock: bool = False,
        on_rediagnose: Callable[[str], FaultReport] | None = None,
        on_jump_memory: Callable[[int, str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Cortex-M 故障诊断")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("updateCard")
        self.setModal(False)
        self.resize(840, 640)
        self.setMinimumSize(700, 520)

        self.cfg = cfg
        self._report = report
        self._is_mock = is_mock
        self._on_rediagnose = on_rediagnose
        self._on_jump_memory = on_jump_memory
        self._drag_offset = None
        self._dlg_anim = DialogOpenAnimator(self, lambda: self.cfg)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)

        # Header
        hdr = QWidget()
        hdr.setObjectName("faultHdr")
        hdr.setStyleSheet("QWidget#faultHdr { background: transparent; }")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        title_lbl = QLabel("HardFault 一键诊断")
        title_lbl.setObjectName("section")
        hl.addWidget(title_lbl)

        self.status_badge = QLabel("")
        self.status_badge.setStyleSheet("border-radius: 9px; padding: 2px 10px; font-weight: 700; font-size: 8.5pt;")
        hl.addWidget(self.status_badge)
        hl.addStretch(1)

        if self._is_mock:
            hl.addWidget(QLabel("模拟场景"))
            self.mock_cb = QComboBox()
            self.mock_cb.setMinimumWidth(315)
            for key, label in MOCK_FAULT_SCENARIOS:
                self.mock_cb.addItem(label, key)
            hl.addWidget(self.mock_cb)
        else:
            self.mock_cb = None

        self.rediag_btn = QPushButton("重新诊断")
        self.rediag_btn.setObjectName("primary")
        self.rediag_btn.setAutoDefault(False)
        self.rediag_btn.setEnabled(self._on_rediagnose is not None)
        self.rediag_btn.clicked.connect(self._run_rediagnose)
        hl.addWidget(self.rediag_btn)

        cls_btn = QPushButton("✕")
        cls_btn.setObjectName("ghost")
        cls_btn.setFixedSize(26, 26)
        cls_btn.setStyleSheet("padding: 0px; border-radius: 13px;")
        cls_btn.setAutoDefault(False)
        cls_btn.clicked.connect(self.close)
        hl.addWidget(cls_btn)
        lay.addWidget(hdr)

        # Summary Card
        self.summary_card = QFrame()
        self.summary_card.setObjectName("faultSummaryCard")
        sl = QVBoxLayout(self.summary_card)
        sl.setContentsMargins(14, 10, 14, 10)
        sl.setSpacing(4)
        self.summary_title = QLabel()
        self.summary_title.setWordWrap(True)
        self.summary_title.setStyleSheet("font-weight: 700; font-size: 10.5pt; background: transparent;")
        self.summary_meta = QLabel()
        self.summary_meta.setObjectName("muted")
        self.summary_meta.setWordWrap(True)
        sl.addWidget(self.summary_title)
        sl.addWidget(self.summary_meta)
        lay.addWidget(self.summary_card)

        # Body Tabs
        self.tabs = QTabWidget()

        # Tab 1: Cause & Source Locations
        t1 = QWidget()
        t1.setStyleSheet("background: transparent;")
        t1_lay = QVBoxLayout(t1)
        t1_lay.setContentsMargins(10, 10, 10, 10)
        t1_lay.setSpacing(8)
        self.diag_text = QPlainTextEdit()
        self.diag_text.setReadOnly(True)
        t1_lay.addWidget(self.diag_text, 1)

        self.loc_card = QFrame()
        self.loc_card.setObjectName("faultLocCard")
        loc_form = QFormLayout(self.loc_card)
        loc_form.setContentsMargins(12, 10, 12, 10)
        loc_form.setSpacing(6)
        self.lbl_stacked_pc = QLabel()
        self.lbl_stacked_lr = QLabel()
        self.lbl_core_pc = QLabel()
        self.lbl_fault_addr = QLabel()
        self.lbl_backtrace = QLabel()
        for w in (
            self.lbl_stacked_pc,
            self.lbl_stacked_lr,
            self.lbl_core_pc,
            self.lbl_fault_addr,
            self.lbl_backtrace,
        ):
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            w.setWordWrap(True)
        loc_form.addRow("崩溃时刻 Stacked PC", self.lbl_stacked_pc)
        loc_form.addRow("上级返回 Stacked LR", self.lbl_stacked_lr)
        loc_form.addRow("当前内核 PC", self.lbl_core_pc)
        loc_form.addRow("异常访问地址", self.lbl_fault_addr)
        loc_form.addRow("栈回溯候选", self.lbl_backtrace)
        t1_lay.addWidget(self.loc_card)
        self.tabs.addTab(t1, "诊断结论与源码定位")

        # Tab 2: SCB, Core, Stack Registers
        t2 = QWidget()
        t2.setStyleSheet("background: transparent;")
        t2_lay = QHBoxLayout(t2)
        t2_lay.setContentsMargins(10, 10, 10, 10)
        t2_lay.setSpacing(10)
        self.scb_tbl = self._make_reg_table("SCB / 状态寄存器", "数值 / 拆解")
        self.core_tbl = self._make_reg_table("内核与压栈现场", "数值")
        t2_lay.addWidget(self.scb_tbl, 1)
        t2_lay.addWidget(self.core_tbl, 1)
        self.tabs.addTab(t2, "寄存器与异常栈帧")

        # Tab 3: Raw Copyable Text Report
        t3 = QWidget()
        t3.setStyleSheet("background: transparent;")
        t3_lay = QVBoxLayout(t3)
        t3_lay.setContentsMargins(10, 10, 10, 10)
        self.raw_edit = QPlainTextEdit()
        self.raw_edit.setReadOnly(True)
        t3_lay.addWidget(self.raw_edit, 1)
        self.tabs.addTab(t3, "完整报告原文")
        lay.addWidget(self.tabs, 1)

        # Footer buttons
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.jump_mem_btn = QPushButton("在内存监视中查看异常地址")
        self.jump_mem_btn.setObjectName("ghost")
        self.jump_mem_btn.setAutoDefault(False)
        self.jump_mem_btn.clicked.connect(self._jump_fault_mem)
        btns.addWidget(self.jump_mem_btn)
        btns.addStretch(1)

        self.export_btn = QPushButton("导出报告…")
        self.export_btn.setObjectName("ghost")
        self.export_btn.setAutoDefault(False)
        self.export_btn.clicked.connect(self._export_report)

        self.copy_btn = QPushButton("复制报告")
        self.copy_btn.setObjectName("ghost")
        self.copy_btn.setAutoDefault(False)
        self.copy_btn.clicked.connect(self._copy_report)

        close_b = QPushButton("关闭")
        close_b.setObjectName("primary")
        close_b.setAutoDefault(False)
        close_b.clicked.connect(self.close)

        btns.addWidget(self.export_btn)
        btns.addWidget(self.copy_btn)
        btns.addWidget(close_b)
        lay.addLayout(btns)

        self._backdrop_watcher = BackdropRefreshWatcher(self)
        self.set_report(report)
        self.sync_theme()

    @staticmethod
    def _make_reg_table(col0: str, col1: str) -> QTableWidget:
        tbl = QTableWidget(0, 2)
        tbl.setHorizontalHeaderLabels([col0, col1])
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.setColumnWidth(0, 155)
        return tbl

    def _populate_tables(self, report: FaultReport) -> None:
        scb = report.scb_regs
        scb_rows: list[tuple[str, str]] = []
        cfsr = scb.get("CFSR", 0)
        scb_rows.append(("CFSR", f"0x{cfsr:08X}"))
        scb_rows.append((
            "CFSR 字段拆解",
            f"UFSR=0x{(cfsr >> 16) & 0xFFFF:04X} · BFSR=0x{(cfsr >> 8) & 0xFF:02X} · MMFSR=0x{cfsr & 0xFF:02X}",
        ))
        for k in ("HFSR", "SHCSR", "ICSR", "DFSR", "MMFAR", "BFAR", "VTOR", "CPUID", "AFSR"):
            if k in scb:
                scb_rows.append((k, f"0x{scb[k]:08X}"))
        self.scb_tbl.setRowCount(len(scb_rows))
        for r, (k, v) in enumerate(scb_rows):
            self.scb_tbl.setItem(r, 0, QTableWidgetItem(k))
            self.scb_tbl.setItem(r, 1, QTableWidgetItem(v))

        core_rows: list[tuple[str, str]] = []
        for k in ("PC", "LR", "SP", "MSP", "PSP", "xPSR", "CONTROL", "PRIMASK", "FAULTMASK", "BASEPRI",
                  "R0", "R1", "R2", "R3", "R12"):
            if k in report.core_regs:
                core_rows.append((f"Core.{k}", f"0x{report.core_regs[k]:08X}"))
        if report.stacked_frame:
            flags = []
            if report.fpu_extended_frame:
                flags.append("FPU")
            if report.stack_align_padded:
                flags.append("STKALIGN")
            tag = f"{report.stack_source}" + (f" ({'+'.join(flags)})" if flags else "")
            sp_txt = f"0x{report.stack_addr:08X}" if report.stack_addr is not None else "?"
            core_rows.append((f"--- {tag} 异常压栈 ---", sp_txt))
            for k in ("R0", "R1", "R2", "R3", "R12", "LR", "PC", "xPSR"):
                if k in report.stacked_frame:
                    core_rows.append((f"Stack.{k}", f"0x{report.stacked_frame[k]:08X}"))
        self.core_tbl.setRowCount(len(core_rows))
        for r, (k, v) in enumerate(core_rows):
            self.core_tbl.setItem(r, 0, QTableWidgetItem(k))
            self.core_tbl.setItem(r, 1, QTableWidgetItem(v))

    def set_report(self, report: FaultReport) -> None:
        self._report = report
        if report.in_fault:
            self.status_badge.setText("异常捕获")
        else:
            self.status_badge.setText("状态正常")
        self.summary_title.setText(report.summary)
        sp_s = f"{report.stack_source}=0x{report.stack_addr:08X}" if report.stack_addr is not None else "N/A"
        halt_s = "已暂停" if report.halted else ("已恢复运行" if report.auto_resumed else "运行中")
        self.summary_meta.setText(
            f"{report.device} · {report.target_mode} · {report.vect_name} · 栈 {sp_s} · 内核{halt_s} · {report.timestamp_str}"
        )

        # Findings + hints view
        sec_lines: list[str] = []
        if report.findings:
            for f in report.findings:
                sec_lines.append(f"[{f.register}.{f.bit_name}] {f.title}")
                sec_lines.append(f"  {f.detail}")
                sec_lines.append("")
        else:
            sec_lines.append("当前未检测到活跃 HardFault / BusFault / MemManage / UsageFault 标志位。")
            sec_lines.append("")
        if report.hints:
            sec_lines.append("排查建议：")
            for idx, h in enumerate(report.hints, 1):
                sec_lines.append(f"  {idx}. {h}")
        if report.read_errors:
            sec_lines.append("")
            sec_lines.append("读取告警：")
            for e in report.read_errors:
                sec_lines.append(f"  ! {e}")
        self.diag_text.setPlainText("\n".join(sec_lines).strip())

        self.lbl_stacked_pc.setText(report.stacked_pc_loc.format() if report.stacked_pc_loc else "-")
        self.lbl_stacked_lr.setText(report.stacked_lr_loc.format() if report.stacked_lr_loc else "-")
        self.lbl_core_pc.setText(report.pc_loc.format() if report.pc_loc else "-")
        if report.fault_addr_label and report.fault_addr is not None:
            v_tag = "有效" if report.fault_addr_valid else "无效 (异步写缓冲)"
            hint = f" · {report.fault_addr_hint}" if report.fault_addr_hint else ""
            self.lbl_fault_addr.setText(f"{report.fault_addr_label} = 0x{report.fault_addr:08X} ({v_tag}){hint}")
        else:
            self.lbl_fault_addr.setText("-")
        self.lbl_backtrace.setText(
            "\n".join(loc.format() for loc in report.backtrace_locs) if report.backtrace_locs else "-"
        )

        self._populate_tables(report)
        self.raw_edit.setPlainText(report.raw_dump)

        target_jump = self._jump_target_addr()
        self.jump_mem_btn.setEnabled(self._on_jump_memory is not None and target_jump is not None)
        self.sync_theme()

    def _jump_target_addr(self) -> tuple[int, str] | None:
        r = self._report
        if r.fault_addr_valid and r.fault_addr is not None and r.fault_addr > 0:
            return r.fault_addr, f"{r.fault_addr_label}"
        if r.stack_addr is not None and r.stack_addr > 0:
            return r.stack_addr, f"{r.stack_source}"
        return None

    def _jump_fault_mem(self) -> None:
        tgt = self._jump_target_addr()
        if tgt is not None and self._on_jump_memory is not None:
            self._on_jump_memory(tgt[0], tgt[1])

    def _run_rediagnose(self) -> None:
        if self._on_rediagnose is None:
            return
        scen = str(self.mock_cb.currentData() or "") if self.mock_cb is not None else ""
        try:
            rep = self._on_rediagnose(scen)
            self.set_report(rep)
        except Exception as exc:  # noqa: BLE001
            show_message_box(self, "warning", "诊断失败", str(exc))

    def _copy_report(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._report.raw_dump)
        self.copy_btn.setText("✓ 已复制")
        QTimer.singleShot(1200, self.copy_btn, lambda b=self.copy_btn: b.setText("复制报告"))

    def _export_report(self) -> None:
        out = ask_save_file(
            self,
            "导出故障诊断报告",
            f"hardfault_report_{time.strftime('%Y%m%d_%H%M%S')}.txt",
            "Text Report (*.txt);;Markdown (*.md);;All (*)",
        )
        if not out:
            return
        Path(out).write_text(self._report.raw_dump, encoding="utf-8")

    def sync_theme(self) -> None:
        clear_frosted_cache(self)
        cfg = self.cfg
        is_dark = cfg.get("theme", "dark") == "dark"
        card_bg = cfg.get("card_bg", "#1C212E" if is_dark else "#D6DCE9")
        in_bg = cfg.get("plot_bg", "#101420" if is_dark else "#CBD2DF")
        fg = cfg.get("fg", "#E2E6F2" if is_dark else "#181C26")
        border = hex_to_rgba(cfg.get("border", "#3E4761" if is_dark else "#9EA8BE"), 130)
        tone = cfg.get("danger" if self._report.in_fault else "ok", "#F28B82" if self._report.in_fault else "#81C995")
        badge_bg = hex_to_rgba(tone, 42)
        self.status_badge.setStyleSheet(
            f"background-color: {badge_bg}; color: {tone}; border: 1px solid {hex_to_rgba(tone, 150)}; "
            "border-radius: 9px; padding: 2px 10px; font-weight: 700; font-size: 8.5pt;"
        )
        card_css = (
            f"QFrame#faultSummaryCard, QFrame#faultLocCard "
            f"{{ background-color: {hex_to_rgba(card_bg, 210)}; border: 1px solid {border}; border-radius: 10px; }}"
        )
        self.summary_card.setStyleSheet(card_css)
        self.loc_card.setStyleSheet(card_css)
        mono_css = (
            f"QPlainTextEdit {{ background-color: {in_bg}; color: {fg}; border: 1px solid {border}; "
            f"border-radius: 8px; padding: 8px; font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt; }}"
        )
        self.diag_text.setStyleSheet(mono_css)
        self.raw_edit.setStyleSheet(mono_css)
        mono_lbl_css = f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt; background: transparent;"
        for w in (
            self.lbl_stacked_pc,
            self.lbl_stacked_lr,
            self.lbl_core_pc,
            self.lbl_fault_addr,
            self.lbl_backtrace,
        ):
            w.setStyleSheet(mono_lbl_css)
        self.scb_tbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt;")
        self.core_tbl.setStyleSheet(f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt;")
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        paint_frosted_glass(
            self,
            p,
            backdrop=self.parentWidget(),
            cfg=self.cfg,
            radius=18.0,
            round_right=True,
            use_cache=True,
        )

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and event.position().y() <= 48:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_offset = None
        super().mouseReleaseEvent(event)
