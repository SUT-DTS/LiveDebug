"""CMSIS-SVD peripheral register viewer and raw Memory Hex Dump component views (#16)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .backend import Var
from .svd import (
    SvdDevice,
    SvdField,
    SvdPeripheral,
    SvdRegister,
    apply_field_write,
    build_mock_svd_device,
    discover_svd_files,
    extract_field,
    format_field_value,
    load_svd_file,
    parse_hex_or_int,
)
from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
    ask_open_file,
    ask_save_file,
    hex_to_rgba,
    make_themed_menu,
    mono_font,
    paint_canvas_backdrop,
    show_message_box,
)


def _view_paint_backdrop(widget: QWidget, cfg: dict) -> None:
    """Paint unified M3 canvas backdrop honoring bg_win_opacity translucency."""
    p = QPainter(widget)
    paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(widget.width()), float(widget.height())), cfg)


def _panel_table_css(cfg: dict, selector: str) -> str:
    """Return consistent translucent panel/tree/table QSS matching active theme."""
    is_dark = cfg.get("theme", "dark") == "dark"
    bg = hex_to_rgba(cfg.get("plot_bg", "#131722" if is_dark else "#D8DFEC"), 200 if is_dark else 210)
    alt = hex_to_rgba(cfg.get("entry_bg", "#23293A" if is_dark else "#CBD3E3"), 135)
    head = hex_to_rgba(cfg.get("head_bg", "#191E2B" if is_dark else "#CED5E5"), 220)
    bd = hex_to_rgba(cfg.get("border", "#3E4761"), 130)
    sel = hex_to_rgba(cfg.get("sel_bg", "#264170"), 180)
    fg = cfg.get("fg", "#E6EAF4" if is_dark else "#181C26")
    return (
        f"{selector} {{ background-color: {bg}; alternate-background-color: {alt}; color: {fg}; "
        f"border: 1px solid {bd}; border-radius: 10px; gridline-color: {hex_to_rgba(bd, 85)}; outline: none; }}"
        f"{selector}::item:selected {{ background-color: {sel}; color: {fg}; }}"
        f"QHeaderView::section {{ background-color: {head}; color: {fg}; border: none; "
        f"border-bottom: 1px solid {bd}; padding: 4px 8px; font-weight: 600; }}"
    )


class SvdPeripheralView(QWidget):
    """Interactive CMSIS-SVD peripheral/register/bitfield inspector with RMW writes & MMIO safety."""

    def __init__(
        self,
        get_cfg: Callable[[], dict],
        is_connected: Callable[[], bool],
        read_mem: Callable[[int, int], bytes],
        write_mem: Callable[[int, bytes], None],
        last_dir: Callable[[str], str],
        remember_dir: Callable[[str, str], None],
        log_fn: Callable[[str, str], None],
        on_jump_mem: Callable[[int, str], None] | None = None,
        state: dict | None = None,
        get_device_hint: Callable[[], str] | None = None,
        get_extra_dirs: Callable[[], list[str]] | None = None,
        on_cfg_save: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._get_cfg = get_cfg
        self._is_connected = is_connected
        self._read_mem = read_mem
        self._write_mem = write_mem
        self._last_dir = last_dir
        self._remember_dir = remember_dir
        self._log = log_fn
        self._on_jump_mem = on_jump_mem
        self._get_device_hint = get_device_hint
        self._get_extra_dirs = get_extra_dirs
        self._on_cfg_save = on_cfg_save

        self.device: SvdDevice | None = None
        self.svd_path: str = ""
        self.use_mock_svd: bool = False
        self._reg_values: dict[int, int] = {}
        self._prev_values: dict[int, int] = {}
        self._reg_errors: dict[int, str] = {}

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(250)
        self._poll_timer.timeout.connect(self.refresh_registers)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(8)

        # Toolbar (2 compact rows so narrow half-screen windows never clip controls)
        top1 = QHBoxLayout()
        top1.setSpacing(6)
        top1.addWidget(QLabel("SVD"))

        self.svd_cb = QComboBox()
        self.svd_cb.setMinimumWidth(210)
        self.svd_cb.setSizeAdjustPolicy(QComboBox.AdjustToContentsOnFirstShow)
        self.svd_cb.setMaxVisibleItems(16)
        self.svd_cb.setToolTip("选择内置示例或本机自动发现的 .svd，或在末尾直接导入外部文件")
        self.svd_cb.activated.connect(self._on_svd_picked)
        top1.addWidget(self.svd_cb, 1)

        self.load_btn = QPushButton("导入…")
        self.load_btn.setCursor(Qt.PointingHandCursor)
        self.load_btn.setToolTip("浏览并导入本地 .svd / .xml 描述文件")
        self.load_btn.clicked.connect(self.prompt_load_svd)
        top1.addWidget(self.load_btn)

        self.dev_lbl = QLabel("—")
        self.dev_lbl.setObjectName("muted")
        self.dev_lbl.setFont(mono_font(9))
        top1.addWidget(self.dev_lbl)
        lay.addLayout(top1)

        top2 = QHBoxLayout()
        top2.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("筛选外设 / 寄存器 / 位域…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(140)
        self.search_edit.textChanged.connect(self._on_search_changed)
        top2.addWidget(self.search_edit, 1)

        self.side_chk = QCheckBox("含读副作用")
        self.side_chk.setToolTip("谨慎开启：包含带有 SVD readAction（如清标志/FIFO 出队）的寄存器")
        top2.addWidget(self.side_chk)

        self.auto_chk = QCheckBox("自动刷新")
        self.auto_chk.toggled.connect(self._on_auto_toggled)
        top2.addWidget(self.auto_chk)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self.refresh_registers)
        top2.addWidget(self.refresh_btn)
        lay.addLayout(top2)

        # Split pane: peripheral selector | register/bitfield tree
        self.splitter = QSplitter(Qt.Horizontal)
        self.periph_list = QListWidget()
        self.periph_list.setMinimumWidth(145)
        self.periph_list.setMaximumWidth(260)
        self.periph_list.currentItemChanged.connect(self._on_periph_changed)

        self.reg_tree = QTreeWidget()
        self.reg_tree.setColumnCount(6)
        self.reg_tree.setHeaderLabels(["寄存器 / 位域", "地址 / 位段", "数值", "枚举 / 含义", "权限", "复位值"])
        self.reg_tree.setAlternatingRowColors(True)
        self.reg_tree.setUniformRowHeights(True)
        self.reg_tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.reg_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.reg_tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self.reg_tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        hdr = self.reg_tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.reg_tree.setColumnWidth(0, 170)
        self.reg_tree.setColumnWidth(2, 165)

        self.splitter.addWidget(self.periph_list)
        self.splitter.addWidget(self.reg_tree)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        lay.addWidget(self.splitter, 1)

        self.status_lbl = QLabel("提示：可下拉切换本机芯片 .svd 或导入文件；读清零/FIFO 寄存器默认跳过自动轮询。")
        self.status_lbl.setObjectName("muted")
        lay.addWidget(self.status_lbl)

        self.apply_theme()
        self.refresh_svd_choices()
        if isinstance(state, dict) and state:
            self.load_state(state)
        else:
            self.load_mock_svd()

    def paintEvent(self, _event) -> None:  # noqa: N802
        _view_paint_backdrop(self, self._get_cfg())

    def apply_theme(self) -> None:
        cfg = self._get_cfg()
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(cfg.get("bg_win_opacity", 100)) >= 100)
        self.periph_list.setStyleSheet(_panel_table_css(cfg, "QListWidget"))
        self.reg_tree.setStyleSheet(_panel_table_css(cfg, "QTreeWidget"))
        self.reg_tree.setFont(mono_font(9))
        self._repaint_tree_values()
        self.update()

    def cleanup(self) -> None:
        self._poll_timer.stop()

    def refresh_svd_choices(self, _scan_dirs=None) -> None:
        """Populate SVD selector with built-in sample, recent/discovered local SVDs, and import entry."""
        cfg = self._get_cfg()
        recents = [str(x) for x in (cfg.get("recent_svds") or []) if isinstance(x, str)]
        extras: list[str] = []
        svd_dir = str(self._last_dir("svd") or "").strip()
        if svd_dir and Path(svd_dir).is_dir():
            extras.append(svd_dir)
        if self._get_extra_dirs is not None:
            for d in self._get_extra_dirs() or ():
                if d:
                    extras.append(str(d))
        hint = str(self._get_device_hint() or "") if self._get_device_hint is not None else ""
        found = discover_svd_files(
            extra_dirs=extras,
            device_hint=hint,
            recent_paths=recents,
            _scan_dirs=_scan_dirs,
        )
        known_norm = {os.path.normcase(p) for _, p in found}

        self.svd_cb.blockSignals(True)
        try:
            self.svd_cb.clear()
            self.svd_cb.addItem("内置示例 · STM32F407_Demo", ("mock", ""))
            self.svd_cb.setItemData(0, "内置 STM32F4 示范外设表（配合 Mock 模式）", Qt.ToolTipRole)
            if self.svd_path and Path(self.svd_path).is_file():
                rp = str(Path(self.svd_path).resolve())
                if os.path.normcase(rp) not in known_norm:
                    idx = self.svd_cb.count()
                    self.svd_cb.addItem(f"当前 · {Path(rp).name}", ("file", rp))
                    self.svd_cb.setItemData(idx, rp, Qt.ToolTipRole)
            for lbl, path_str in found:
                idx = self.svd_cb.count()
                self.svd_cb.addItem(lbl, ("file", path_str))
                self.svd_cb.setItemData(idx, path_str, Qt.ToolTipRole)
            b_idx = self.svd_cb.count()
            self.svd_cb.addItem("📂 导入本地 .svd / .xml…", ("browse", ""))
            self.svd_cb.setItemData(b_idx, "打开文件选择器浏览外部 CMSIS-SVD 文件", Qt.ToolTipRole)
        finally:
            self.svd_cb.blockSignals(False)
        self._sync_svd_combo_selection()

    def _sync_svd_combo_selection(self) -> None:
        self.svd_cb.blockSignals(True)
        try:
            target_idx = 0
            if not self.use_mock_svd and self.svd_path:
                cur_norm = os.path.normcase(str(Path(self.svd_path).resolve()))
                for i in range(self.svd_cb.count()):
                    data = self.svd_cb.itemData(i)
                    if isinstance(data, tuple) and data[0] == "file" and os.path.normcase(data[1]) == cur_norm:
                        target_idx = i
                        break
            self.svd_cb.setCurrentIndex(target_idx)
        finally:
            self.svd_cb.blockSignals(False)

    def _on_svd_picked(self, index: int) -> None:
        data = self.svd_cb.itemData(index)
        if not isinstance(data, tuple) or len(data) < 2:
            return
        kind, val = data[0], str(data[1])
        if kind == "mock":
            self.load_mock_svd()
        elif kind == "file" and val:
            self.load_svd_path(val)
        elif kind == "browse":
            if not self.prompt_load_svd():
                self._sync_svd_combo_selection()

    def _record_recent_svd(self, path: str) -> None:
        try:
            rp = str(Path(path).resolve())
        except OSError:
            rp = str(path)
        cfg = self._get_cfg()
        old = [str(x) for x in (cfg.get("recent_svds") or []) if isinstance(x, str)]
        rp_norm = os.path.normcase(rp)
        new_list = [rp] + [x for x in old if os.path.normcase(x) != rp_norm]
        cfg["recent_svds"] = new_list[:12]
        if self._on_cfg_save is not None:
            self._on_cfg_save()

    def prompt_load_svd(self) -> bool:
        path = ask_open_file(
            self,
            "选择 CMSIS-SVD 外设描述文件",
            self._last_dir("svd"),
            "SVD / XML (*.svd *.xml);;All (*)",
        )
        if not path:
            return False
        self._remember_dir(path, "svd")
        self.load_svd_path(path)
        return True

    def load_svd_path(self, path: str) -> None:
        try:
            dev = load_svd_file(path)
        except Exception as exc:  # noqa: BLE001
            self._log(f"加载 SVD 失败: {exc}", "error")
            show_message_box(self, "warning", "加载 SVD 失败", str(exc))
            self._sync_svd_combo_selection()
            return
        self.svd_path = str(Path(path).resolve()) if Path(path).exists() else str(path)
        self.use_mock_svd = False
        self._record_recent_svd(self.svd_path)
        reg_cnt = sum(len(p.registers) for p in dev.peripherals)
        self.set_device(dev, label=f"{dev.name} · {len(dev.peripherals)} 外设 / {reg_cnt} 寄存器")
        self.dev_lbl.setToolTip(self.svd_path)
        self.refresh_svd_choices()
        self._log(f"已加载 SVD {dev.name}: {len(dev.peripherals)} 个外设", "ok")

    def load_mock_svd(self) -> None:
        dev = build_mock_svd_device()
        self.svd_path = ""
        self.use_mock_svd = True
        self.set_device(dev, label=f"{dev.name} [示例] · {len(dev.peripherals)} 外设")
        self.dev_lbl.setToolTip("内置 Mock 示范外设表（RCC / GPIOA / TIM1 / USART1）")
        self._sync_svd_combo_selection()

    def set_device(self, dev: SvdDevice, label: str | None = None) -> None:
        self.device = dev
        self._reg_values.clear()
        self._prev_values.clear()
        self._reg_errors.clear()
        self.dev_lbl.setText(label or f"{dev.name} · {len(dev.peripherals)} 外设")
        self._populate_periph_list()
        if self._is_connected():
            self.refresh_registers()

    def current_peripheral(self) -> SvdPeripheral | None:
        it = self.periph_list.currentItem()
        if it is None:
            return None
        p = it.data(Qt.UserRole)
        return p if isinstance(p, SvdPeripheral) else None

    def _matches_query(self, p: SvdPeripheral, q: str) -> bool:
        if not q:
            return True
        if q in p.name.lower() or q in p.description.lower():
            return True
        for r in p.registers:
            if q in r.name.lower() or q in r.description.lower():
                return True
            for f in r.fields:
                if q in f.name.lower() or q in f.description.lower():
                    return True
        return False

    def _populate_periph_list(self, keep_name: str = "") -> None:
        cur_p = self.current_peripheral()
        target_name = keep_name or (cur_p.name if cur_p is not None else "")
        q = self.search_edit.text().strip().lower()
        self.periph_list.blockSignals(True)
        self.periph_list.clear()
        sel_row = 0
        if self.device is not None:
            for periph in self.device.peripherals:
                if not self._matches_query(periph, q):
                    continue
                item = QListWidgetItem(f"{periph.name}  0x{periph.base_address:08X}")
                item.setData(Qt.UserRole, periph)
                item.setToolTip(f"{periph.name} (0x{periph.base_address:08X})\n{periph.description}")
                self.periph_list.addItem(item)
                if periph.name == target_name:
                    sel_row = self.periph_list.count() - 1
        self.periph_list.blockSignals(False)
        if self.periph_list.count() > 0:
            self.periph_list.setCurrentRow(sel_row)
        self._rebuild_reg_tree()

    def _on_search_changed(self) -> None:
        self._populate_periph_list()

    def _on_periph_changed(self, _cur, _prev) -> None:
        self._rebuild_reg_tree()
        if self._is_connected():
            self.refresh_registers()

    def _on_auto_toggled(self, checked: bool) -> None:
        if checked:
            self._poll_timer.start()
            if self._is_connected():
                self.refresh_registers()
        else:
            self._poll_timer.stop()

    def _rebuild_reg_tree(self) -> None:
        self.reg_tree.clear()
        periph = self.current_peripheral()
        if periph is None:
            return
        q = self.search_edit.text().strip().lower()
        p_match = not q or (q in periph.name.lower())
        f_mono = mono_font(9)
        f_bold = mono_font(9, QFont.Bold)
        for reg in periph.registers:
            matched_fields = [
                f for f in reg.fields
                if (not q or p_match or q in reg.name.lower() or q in f.name.lower() or q in f.description.lower())
            ]
            if q and not p_match and q not in reg.name.lower() and q not in reg.description.lower() and not matched_fields:
                continue
            rst_str = f"0x{reg.reset_value:0{reg.size_bytes * 2}X}" if reg.reset_value is not None else "—"
            perm = reg.access + (f" · ⚠{reg.read_action}" if reg.has_read_side_effect else "")
            rit = QTreeWidgetItem([
                reg.name,
                f"0x{reg.addr:08X} (+0x{reg.address_offset:02X})",
                "—",
                reg.description[:72],
                perm,
                rst_str,
            ])
            rit.setData(0, Qt.UserRole, ("reg", reg))
            rit.setFont(0, f_bold)
            rit.setFont(1, f_mono)
            rit.setFont(2, f_bold)
            rit.setFont(5, f_mono)
            rit.setToolTip(0, f"{periph.name}.{reg.name} @ 0x{reg.addr:08X}\n{reg.description}")
            for fld in (reg.fields if (p_match or not q or q in reg.name.lower()) else matched_fields):
                fit = QTreeWidgetItem([
                    f"  {fld.name}",
                    fld.bit_range_label,
                    "—",
                    fld.description[:72],
                    fld.access,
                    "",
                ])
                fit.setData(0, Qt.UserRole, ("field", reg, fld))
                fit.setFont(0, f_mono)
                fit.setFont(1, f_mono)
                fit.setFont(2, f_mono)
                fit.setToolTip(0, f"{reg.name}.{fld.name} {fld.bit_range_label}\n{fld.description}")
                rit.addChild(fit)
            self.reg_tree.addTopLevelItem(rit)
            if q and matched_fields and q not in reg.name.lower():
                rit.setExpanded(True)
        self._repaint_tree_values()

    def _repaint_tree_values(self) -> None:
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        fg_col = QColor(cfg.get("fg", "#E6EAF4" if is_dark else "#181C26"))
        muted_col = QColor(cfg.get("muted", "#A4AEC4"))
        accent_col = QColor(cfg.get("accent", "#8AB4F8"))
        warn_col = QColor(cfg.get("warn", "#FBBF24"))
        delta_bg = QColor(accent_col)
        delta_bg.setAlpha(36)

        n = self.reg_tree.topLevelItemCount()
        for i in range(n):
            rit = self.reg_tree.topLevelItem(i)
            payload = rit.data(0, Qt.UserRole)
            if not payload or payload[0] != "reg":
                continue
            reg: SvdRegister = payload[1]
            val = self._reg_values.get(reg.addr)
            err = self._reg_errors.get(reg.addr)
            prev = self._prev_values.get(reg.addr)
            changed = (val is not None and prev is not None and val != prev)
            diff_reset = (val is not None and reg.reset_value is not None and val != reg.reset_value)

            if err:
                rit.setText(2, f"错误: {err}")
                rit.setForeground(2, warn_col)
            elif not reg.readable:
                rit.setText(2, "仅写 (WO)")
                rit.setForeground(2, muted_col)
            elif reg.has_read_side_effect and val is None:
                rit.setText(2, "⚠ 读副作用 (右键单读)")
                rit.setForeground(2, warn_col)
            elif val is None:
                rit.setText(2, "—")
                rit.setForeground(2, muted_col)
            else:
                hex_w = reg.size_bytes * 2
                rit.setText(2, f"0x{val:0{hex_w}X} ({val})")
                rit.setForeground(2, warn_col if changed else (accent_col if diff_reset else fg_col))
            rit.setBackground(2, QBrush(delta_bg) if changed else QBrush(Qt.NoBrush))

            for j in range(rit.childCount()):
                fit = rit.child(j)
                fpay = fit.data(0, Qt.UserRole)
                if not fpay or fpay[0] != "field":
                    continue
                fld: SvdField = fpay[2]
                if val is None or not reg.readable:
                    fit.setText(2, "—")
                    fit.setText(3, fld.description[:72])
                    fit.setForeground(2, muted_col)
                    continue
                fval = extract_field(val, fld)
                f_prev = extract_field(prev, fld) if prev is not None else None
                f_changed = (f_prev is not None and f_prev != fval)
                fit.setText(2, format_field_value(fval, fld))
                fit.setForeground(2, warn_col if f_changed else fg_col)
                fit.setBackground(2, QBrush(delta_bg) if f_changed else QBrush(Qt.NoBrush))
                if fld.enums and fval in fld.enums:
                    desc_s = f"{fld.enums[fval]}" + (f" · {fld.description}" if fld.description else "")
                    fit.setText(3, desc_s[:80])
                else:
                    fit.setText(3, fld.description[:72])

    def read_single_register(self, reg: SvdRegister) -> int | None:
        """Explicitly read one SVD register at its exact address & width."""
        if not self._is_connected():
            self.status_lbl.setText("未连接设备，请先点击顶栏「连接」")
            return None
        if not reg.readable:
            self.status_lbl.setText(f"{reg.name} 为只写寄存器 (WO)")
            return None
        try:
            raw = self._read_mem(reg.addr, reg.size_bytes)
            val = int.from_bytes(raw[: reg.size_bytes], "little", signed=False)
            if reg.addr in self._reg_values:
                self._prev_values[reg.addr] = self._reg_values[reg.addr]
            self._reg_values[reg.addr] = val
            self._reg_errors.pop(reg.addr, None)
            return val
        except Exception as exc:  # noqa: BLE001
            self._reg_errors[reg.addr] = str(exc)[:32]
            return None

    def refresh_registers(self, include_side_effects: bool | None = None) -> None:
        """Read all safe readable registers of the selected peripheral individually."""
        periph = self.current_peripheral()
        if periph is None:
            return
        if not self._is_connected():
            if self.auto_chk.isChecked():
                self.auto_chk.setChecked(False)
            self.status_lbl.setText("未连接目标设备，无法读取外设寄存器")
            return
        allow_se = self.side_chk.isChecked() if include_side_effects is None else bool(include_side_effects)
        ok_cnt = 0
        skip_cnt = 0
        for reg in periph.registers:
            if not reg.readable:
                continue
            if reg.has_read_side_effect and not allow_se:
                skip_cnt += 1
                continue
            if self.read_single_register(reg) is not None:
                ok_cnt += 1
        self._repaint_tree_values()
        msg = f"{periph.name}: 已读取 {ok_cnt} 个寄存器"
        if skip_cnt:
            msg += f"（安全跳过 {skip_cnt} 个读副作用寄存器）"
        self.status_lbl.setText(msg)

    def write_register_value(self, reg: SvdRegister, value: int) -> bool:
        """Write full register integer ``value`` using little-endian MMIO access."""
        if not self._is_connected():
            show_message_box(self, "information", "提示", "请先连接设备")
            return False
        if not reg.writable:
            show_message_box(self, "warning", "只读寄存器", f"{reg.name} 为只读 (RO)，禁止写入")
            return False
        mask = (1 << reg.size_bits) - 1
        uval = int(value) & mask
        try:
            self._write_mem(reg.addr, uval.to_bytes(reg.size_bytes, "little", signed=False))
            if reg.addr in self._reg_values:
                self._prev_values[reg.addr] = self._reg_values[reg.addr]
            if reg.readable:
                self.read_single_register(reg)
            else:
                self._reg_values[reg.addr] = uval
            self._repaint_tree_values()
            self._log(f"写入外设寄存器 {reg.name} (0x{reg.addr:08X}) = 0x{uval:0{reg.size_bytes * 2}X}", "ok")
            return True
        except Exception as exc:  # noqa: BLE001
            self._log(f"写入外设寄存器失败 {reg.name}: {exc}", "error")
            show_message_box(self, "warning", "写入失败", str(exc))
            return False

    def write_field_value(self, reg: SvdRegister, field: SvdField, new_field_val: int) -> bool:
        """Perform Read-Modify-Write update for ``field`` inside ``reg``."""
        if not self._is_connected():
            show_message_box(self, "information", "提示", "请先连接设备")
            return False
        if not reg.writable or field.access == "RO":
            show_message_box(self, "warning", "只读保护", f"{reg.name}.{field.name} 为只读字段，不可写入")
            return False
        cur_val = self.read_single_register(reg) if reg.readable else self._reg_values.get(reg.addr, reg.reset_value or 0)
        if cur_val is None:
            cur_val = self._reg_values.get(reg.addr, reg.reset_value or 0)
        updated = apply_field_write(cur_val, field, new_field_val, reg.size_bits)
        ok = self.write_register_value(reg, updated)
        if ok:
            self._log(
                f"位域 RMW {reg.name}.{field.name} {field.bit_range_label} -> {format_field_value(new_field_val, field)}",
                "ok",
            )
        return ok

    def _prompt_edit_register(self, reg: SvdRegister) -> None:
        if not reg.writable:
            return
        cur = self._reg_values.get(reg.addr)
        init_txt = f"0x{cur:0{reg.size_bytes * 2}X}" if cur is not None else "0x0"
        txt, ok = QInputDialog.getText(
            self, f"修改 {reg.name}", f"输入 {reg.name} (0x{reg.addr:08X}) 新值（支持 0x / 0b / 十进制）：", text=init_txt
        )
        if not ok or not txt.strip():
            return
        try:
            val = parse_hex_or_int(txt)
        except ValueError as exc:
            show_message_box(self, "warning", "输入无效", str(exc))
            return
        self.write_register_value(reg, val)

    def _prompt_edit_field(self, reg: SvdRegister, field: SvdField, allow_toggle_1bit: bool = True) -> None:
        if not reg.writable or field.access == "RO":
            return
        cur_reg = self._reg_values.get(reg.addr)
        cur_f = extract_field(cur_reg, field) if cur_reg is not None else 0
        if field.enums:
            choices = [f"{ename} ({ev})" for ev, ename in sorted(field.enums.items())]
            cur_lbl = format_field_value(cur_f, field)
            idx = choices.index(cur_lbl) if cur_lbl in choices else 0
            picked, ok = QInputDialog.getItem(
                self, f"修改 {reg.name}.{field.name}", f"选择 {field.name} {field.bit_range_label} 枚举值：", choices, idx, True
            )
            if not ok or not picked.strip():
                return
            try:
                val = parse_hex_or_int(picked, field.enums)
            except ValueError as exc:
                show_message_box(self, "warning", "输入无效", str(exc))
                return
            self.write_field_value(reg, field, val)
            return

        if allow_toggle_1bit and field.bit_width == 1 and cur_reg is not None:
            self.write_field_value(reg, field, 0 if cur_f else 1)
            return

        max_v = (1 << field.bit_width) - 1
        txt, ok = QInputDialog.getText(
            self,
            f"修改位域 {reg.name}.{field.name}",
            f"{field.name} {field.bit_range_label} 范围 0..{max_v} (0x{max_v:X})：",
            text=str(cur_f),
        )
        if not ok or not txt.strip():
            return
        try:
            val = parse_hex_or_int(txt)
        except ValueError as exc:
            show_message_box(self, "warning", "输入无效", str(exc))
            return
        self.write_field_value(reg, field, val)

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return
        if payload[0] == "reg":
            self._prompt_edit_register(payload[1])
        elif payload[0] == "field":
            self._prompt_edit_field(payload[1], payload[2], allow_toggle_1bit=True)

    def _on_tree_context_menu(self, pos) -> None:
        item = self.reg_tree.itemAt(pos)
        if item is None:
            return
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return
        cfg = self._get_cfg()
        menu = make_themed_menu(self, cfg)
        reg: SvdRegister = payload[1]
        if reg.readable:
            act_r = menu.addAction(f"单次读取 {reg.name}" + (" (含副作用)" if reg.has_read_side_effect else ""))
            act_r.triggered.connect(lambda: (self.read_single_register(reg), self._repaint_tree_values()))
        if payload[0] == "reg":
            if reg.writable:
                menu.addAction("写入寄存器值…", lambda: self._prompt_edit_register(reg))
        elif payload[0] == "field":
            fld: SvdField = payload[2]
            if reg.writable and fld.access != "RO":
                if fld.bit_width == 1:
                    menu.addAction("置位 (1)", lambda: self.write_field_value(reg, fld, 1))
                    menu.addAction("清零 (0)", lambda: self.write_field_value(reg, fld, 0))
                else:
                    menu.addAction(f"编辑位域 {fld.name}…", lambda: self._prompt_edit_field(reg, fld, False))
        if self._on_jump_mem is not None:
            menu.addSeparator()
            menu.addAction(
                f"🧱 在内存监视中查看 (0x{reg.addr:08X})",
                lambda: self._on_jump_mem(reg.addr, reg.name),
            )
        menu.exec(self.reg_tree.viewport().mapToGlobal(pos))

    def dump_state(self) -> dict:
        per = self.current_peripheral()
        return {
            "svd_path": self.svd_path,
            "use_mock_svd": bool(self.use_mock_svd),
            "periph_name": per.name if per is not None else "",
            "search": self.search_edit.text(),
            "auto": bool(self.auto_chk.isChecked()),
            "include_side_effects": bool(self.side_chk.isChecked()),
        }

    def load_state(self, st: dict) -> None:
        self.search_edit.blockSignals(True)
        self.search_edit.setText(str(st.get("search", "") or ""))
        self.search_edit.blockSignals(False)
        self.side_chk.setChecked(bool(st.get("include_side_effects", False)))
        path = str(st.get("svd_path", "") or "").strip()
        if path and Path(path).is_file():
            self.load_svd_path(path)
        else:
            self.load_mock_svd()
        pname = str(st.get("periph_name", "") or "").strip()
        if pname:
            self._populate_periph_list(keep_name=pname)
        self.auto_chk.setChecked(bool(st.get("auto", False)))


class MemoryHexView(QWidget):
    """Raw target RAM / Flash Memory Hex Dump browser with diff highlight, write & export."""

    BYTES_PER_ROW = 16

    def __init__(
        self,
        get_cfg: Callable[[], dict],
        is_connected: Callable[[], bool],
        read_mem: Callable[[int, int], bytes],
        write_mem: Callable[[int, bytes], None],
        get_symbols: Callable[[], dict[str, Var]],
        resolve_ptr_addr: Callable[[Var], int | None] | None,
        last_dir: Callable[[str], str],
        remember_dir: Callable[[str, str], None],
        log_fn: Callable[[str, str], None],
        state: dict | None = None,
    ) -> None:
        super().__init__()
        self._get_cfg = get_cfg
        self._is_connected = is_connected
        self._read_mem = read_mem
        self._write_mem = write_mem
        self._get_symbols = get_symbols
        self._resolve_ptr_addr = resolve_ptr_addr
        self._last_dir = last_dir
        self._remember_dir = remember_dir
        self._log = log_fn

        self.base_addr: int = 0x2000_0000
        self.page_size: int = 256
        self.unit_bytes: int = 1
        self._cur_bytes: bytes = b""
        self._prev_bytes: bytes = b""
        self._prev_base: int = -1
        self._updating_table: bool = False

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(200)
        self._poll_timer.timeout.connect(self.refresh_memory)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(8)

        # Navigation & format bar (2 compact rows so half-screen windows never squish inputs)
        top1 = QHBoxLayout()
        top1.setSpacing(6)
        top1.addWidget(QLabel("地址"))
        self.addr_edit = QLineEdit(f"0x{self.base_addr:08X}")
        self.addr_edit.setFont(mono_font(9, QFont.Bold))
        self.addr_edit.setMinimumWidth(112)
        self.addr_edit.setMaximumWidth(128)
        self.addr_edit.setToolTip("输入十六进制或十进制起始地址（按 Enter 跳转并读取）")
        self.addr_edit.returnPressed.connect(self._on_addr_entered)
        top1.addWidget(self.addr_edit)

        self.sym_cb = QComboBox()
        self.sym_cb.setMinimumWidth(160)
        self.sym_cb.setToolTip("从当前符号表选择变量或指针目标地址快速跳转")
        self.sym_cb.activated.connect(self._on_symbol_picked)
        top1.addWidget(self.sym_cb, 1)

        self.width_cb = QComboBox()
        self.width_cb.addItem("8-bit", 1)
        self.width_cb.addItem("16-bit", 2)
        self.width_cb.addItem("32-bit", 4)
        self.width_cb.currentIndexChanged.connect(self._on_format_changed)
        top1.addWidget(self.width_cb)

        self.size_cb = QComboBox()
        for bcnt, lbl in ((128, "128 B"), (256, "256 B"), (512, "512 B"), (1024, "1 KB"), (4096, "4 KB")):
            self.size_cb.addItem(lbl, bcnt)
        self.size_cb.setCurrentIndex(1)
        self.size_cb.currentIndexChanged.connect(self._on_format_changed)
        top1.addWidget(self.size_cb)
        lay.addLayout(top1)

        top2 = QHBoxLayout()
        top2.setSpacing(6)
        self.prev_btn = QPushButton("◀ 上页")
        self.prev_btn.setCursor(Qt.PointingHandCursor)
        self.prev_btn.clicked.connect(lambda: self._step_page(-1))
        top2.addWidget(self.prev_btn)

        self.next_btn = QPushButton("下页 ▶")
        self.next_btn.setCursor(Qt.PointingHandCursor)
        self.next_btn.clicked.connect(lambda: self._step_page(1))
        top2.addWidget(self.next_btn)

        top2.addStretch(1)

        self.auto_chk = QCheckBox("自动刷新")
        self.auto_chk.toggled.connect(self._on_auto_toggled)
        top2.addWidget(self.auto_chk)

        self.read_btn = QPushButton("读取")
        self.read_btn.setObjectName("primary")
        self.read_btn.setCursor(Qt.PointingHandCursor)
        self.read_btn.clicked.connect(self.refresh_memory)
        top2.addWidget(self.read_btn)

        self.export_btn = QPushButton("导出…")
        self.export_btn.setCursor(Qt.PointingHandCursor)
        self.export_btn.clicked.connect(self.export_snapshot)
        top2.addWidget(self.export_btn)
        lay.addLayout(top2)

        self.hex_table = QTableWidget()
        self.hex_table.setAlternatingRowColors(True)
        self.hex_table.verticalHeader().setVisible(False)
        self.hex_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.hex_table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.hex_table.itemChanged.connect(self._on_cell_edited)
        lay.addWidget(self.hex_table, 1)

        self.info_lbl = QLabel("双击任意十六进制单元可直接写入目标 RAM；变化字节自动高亮。")
        self.info_lbl.setObjectName("muted")
        self.info_lbl.setFont(mono_font(8))
        lay.addWidget(self.info_lbl)

        self.refresh_symbol_choices()
        self.apply_theme()
        if isinstance(state, dict) and state:
            self.load_state(state)
        self._render_table()

    def paintEvent(self, _event) -> None:  # noqa: N802
        _view_paint_backdrop(self, self._get_cfg())

    def apply_theme(self) -> None:
        cfg = self._get_cfg()
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(cfg.get("bg_win_opacity", 100)) >= 100)
        self.hex_table.setStyleSheet(_panel_table_css(cfg, "QTableWidget"))
        self.hex_table.setFont(mono_font(9))
        self._render_table()
        self.update()

    def cleanup(self) -> None:
        self._poll_timer.stop()

    def refresh_symbol_choices(self) -> None:
        syms = self._get_symbols() or {}
        self.sym_cb.blockSignals(True)
        self.sym_cb.clear()
        self.sym_cb.addItem("符号定位…", None)
        for nm in sorted(syms):
            v = syms[nm]
            self.sym_cb.addItem(f"{nm} (0x{v.addr:08X})", (v.addr, nm))
            if v.is_ptr and self._resolve_ptr_addr is not None and self._is_connected():
                try:
                    taddr = self._resolve_ptr_addr(v)
                    if taddr is not None:
                        self.sym_cb.addItem(f"*{nm} -> 0x{taddr:08X}", (taddr, f"*{nm}"))
                except Exception:  # noqa: BLE001
                    pass
        self.sym_cb.blockSignals(False)

    def _on_symbol_picked(self, index: int) -> None:
        data = self.sym_cb.itemData(index)
        if not isinstance(data, tuple) or len(data) < 2:
            return
        addr, label = int(data[0]), str(data[1])
        self.jump_to(addr, label)

    def _on_addr_entered(self) -> None:
        try:
            addr = parse_hex_or_int(self.addr_edit.text())
        except ValueError as exc:
            show_message_box(self, "warning", "地址无效", str(exc))
            return
        self.jump_to(max(0, addr))

    def _on_format_changed(self) -> None:
        u = int(self.width_cb.currentData() or 1)
        sz = int(self.size_cb.currentData() or 256)
        self.unit_bytes = u
        if sz != self.page_size:
            self.page_size = sz
            self._prev_bytes = b""
            self._cur_bytes = b""
            if self._is_connected():
                self.refresh_memory()
                return
        self._render_table()

    def _step_page(self, direction: int) -> None:
        nxt = max(0, self.base_addr + direction * self.page_size)
        self.jump_to(nxt)

    def _on_auto_toggled(self, checked: bool) -> None:
        if checked:
            self._poll_timer.start()
            if self._is_connected():
                self.refresh_memory()
        else:
            self._poll_timer.stop()

    def jump_to(self, addr: int, label: str = "") -> None:
        target = max(0, int(addr))
        if target != self.base_addr:
            self.base_addr = target
            self._prev_bytes = b""
            self._prev_base = -1
        self.addr_edit.setText(f"0x{self.base_addr:08X}")
        if self._is_connected():
            self.refresh_memory()
            if label:
                self.info_lbl.setText(
                    f"已定位 {label} @ 0x{self.base_addr:08X}..0x{self.base_addr + self.page_size - 1:08X}"
                )
        else:
            self._render_table()

    def refresh_memory(self) -> None:
        if not self._is_connected():
            if self.auto_chk.isChecked():
                self.auto_chk.setChecked(False)
            self.info_lbl.setText("未连接目标设备，请先点击顶栏「连接」")
            return
        try:
            raw = self._read_mem(self.base_addr, self.page_size)
        except Exception as exc:  # noqa: BLE001
            self.info_lbl.setText(f"读取失败: {exc}")
            return
        if len(raw) < self.page_size:
            raw = raw + bytes(self.page_size - len(raw))
        if self._prev_base == self.base_addr and len(self._cur_bytes) == len(raw):
            self._prev_bytes = self._cur_bytes
        else:
            self._prev_bytes = b""
            self._prev_base = self.base_addr
        self._cur_bytes = bytes(raw)
        diff_cnt = (
            sum(1 for a, b in zip(self._cur_bytes, self._prev_bytes) if a != b)
            if self._prev_bytes
            else 0
        )
        self._render_table()
        end_addr = self.base_addr + self.page_size - 1
        self.info_lbl.setText(
            f"0x{self.base_addr:08X}..0x{end_addr:08X} ({self.page_size} B) · 变动 {diff_cnt} 字节"
        )

    def _render_table(self) -> None:
        u = max(1, min(4, int(self.unit_bytes)))
        units_per_row = self.BYTES_PER_ROW // u
        rows = max(1, (self.page_size + self.BYTES_PER_ROW - 1) // self.BYTES_PER_ROW)
        cols = 1 + units_per_row + 1

        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        fg_col = QColor(cfg.get("fg", "#E6EAF4" if is_dark else "#181C26"))
        muted_col = QColor(cfg.get("muted", "#A4AEC4"))
        accent_col = QColor(cfg.get("accent", "#8AB4F8"))
        warn_col = QColor(cfg.get("warn", "#FBBF24"))
        diff_bg = QColor(warn_col)
        diff_bg.setAlpha(55)
        f_mono = mono_font(9)
        f_bold = mono_font(9, QFont.Bold)

        self._updating_table = True
        try:
            self.hex_table.setRowCount(rows)
            self.hex_table.setColumnCount(cols)
            headers = ["地址"] + [f"+{k * u:02X}" for k in range(units_per_row)] + ["ASCII"]
            self.hex_table.setHorizontalHeaderLabels(headers)
            hdr = self.hex_table.horizontalHeader()
            hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
            for c in range(1, cols - 1):
                hdr.setSectionResizeMode(c, QHeaderView.ResizeToContents)
            hdr.setSectionResizeMode(cols - 1, QHeaderView.Stretch)

            has_data = len(self._cur_bytes) >= self.page_size
            has_prev = len(self._prev_bytes) == len(self._cur_bytes) and has_data
            for r in range(rows):
                off0 = r * self.BYTES_PER_ROW
                ait = QTableWidgetItem(f"0x{self.base_addr + off0:08X}")
                ait.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                ait.setForeground(accent_col)
                ait.setFont(f_bold)
                self.hex_table.setItem(r, 0, ait)

                ascii_chars: list[str] = []
                for k in range(units_per_row):
                    boff = off0 + k * u
                    chunk = self._cur_bytes[boff : boff + u] if has_data else b""
                    if len(chunk) == u:
                        uval = int.from_bytes(chunk, "little", signed=False)
                        txt = f"{uval:0{u * 2}X}"
                        changed = has_prev and (chunk != self._prev_bytes[boff : boff + u])
                        for b in chunk:
                            ascii_chars.append(chr(b) if 32 <= b <= 126 else ".")
                    else:
                        txt = "--" * u
                        changed = False
                        ascii_chars.extend(["."] * u)
                    cit = QTableWidgetItem(txt)
                    cit.setData(Qt.UserRole, (self.base_addr + boff, u, txt))
                    cit.setTextAlignment(Qt.AlignCenter)
                    cit.setFont(f_bold if changed else f_mono)
                    cit.setForeground(warn_col if changed else (fg_col if has_data else muted_col))
                    if changed:
                        cit.setBackground(QBrush(diff_bg))
                    if not has_data:
                        cit.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self.hex_table.setItem(r, 1 + k, cit)

                sit = QTableWidgetItem("".join(ascii_chars))
                sit.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                sit.setFont(f_mono)
                sit.setForeground(muted_col)
                self.hex_table.setItem(r, cols - 1, sit)
        finally:
            self._updating_table = False

    def _on_cell_edited(self, item: QTableWidgetItem) -> None:
        if self._updating_table:
            return
        meta = item.data(Qt.UserRole)
        if not isinstance(meta, tuple) or len(meta) != 3:
            return
        cell_addr, u, old_txt = int(meta[0]), int(meta[1]), str(meta[2])
        if not self._is_connected():
            self._updating_table = True
            item.setText(old_txt)
            self._updating_table = False
            return
        raw_txt = item.text().strip()
        if raw_txt.lower().startswith("0x"):
            raw_txt = raw_txt[2:]
        try:
            val = int(raw_txt, 16)
            if val < 0 or val >= (1 << (8 * u)):
                raise ValueError(f"超出 {u * 8}-bit 范围")
            data = val.to_bytes(u, "little", signed=False)
            self._write_mem(cell_addr, data)
            self._log(f"写入内存 0x{cell_addr:08X} ({u}B) = 0x{val:0{u * 2}X}", "ok")
            self.refresh_memory()
        except Exception as exc:  # noqa: BLE001
            self._log(f"内存写入失败 0x{cell_addr:08X}: {exc}", "error")
            self._updating_table = True
            item.setText(old_txt)
            self._updating_table = False

    def export_snapshot(self) -> None:
        if not self._cur_bytes:
            if self._is_connected():
                self.refresh_memory()
            if not self._cur_bytes:
                show_message_box(self, "information", "提示", "暂无可导出的内存数据，请先读取")
                return
        default_name = f"mem_0x{self.base_addr:08X}_{len(self._cur_bytes)}B.bin"
        out_path = ask_save_file(
            self,
            "导出内存快照",
            str(Path(self._last_dir("csv")) / default_name),
            "Binary (*.bin);;Hex Text (*.txt);;All (*)",
        )
        if not out_path:
            return
        self._remember_dir(out_path, "csv")
        p = Path(out_path)
        if p.suffix.lower() == ".txt":
            lines: list[str] = []
            u = max(1, min(4, int(self.unit_bytes)))
            for off in range(0, len(self._cur_bytes), self.BYTES_PER_ROW):
                row_b = self._cur_bytes[off : off + self.BYTES_PER_ROW]
                hex_parts = [
                    f"{int.from_bytes(row_b[k : k + u], 'little', signed=False):0{u * 2}X}"
                    for k in range(0, len(row_b), u)
                ]
                asc = "".join(chr(b) if 32 <= b <= 126 else "." for b in row_b)
                lines.append(f"0x{self.base_addr + off:08X}  {' '.join(hex_parts)}  |{asc}|")
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            p.write_bytes(self._cur_bytes)
        self._log(f"已导出内存快照 {p.name} ({len(self._cur_bytes)} B)", "ok")

    def dump_state(self) -> dict:
        return {
            "base_addr": int(self.base_addr),
            "page_size": int(self.page_size),
            "unit_bytes": int(self.unit_bytes),
            "auto": bool(self.auto_chk.isChecked()),
        }

    def load_state(self, st: dict) -> None:
        self.base_addr = max(0, int(st.get("base_addr", 0x2000_0000)))
        self.page_size = max(128, int(st.get("page_size", 256)))
        self.unit_bytes = max(1, min(4, int(st.get("unit_bytes", 1))))
        self.addr_edit.setText(f"0x{self.base_addr:08X}")
        idx_w = self.width_cb.findData(self.unit_bytes)
        if idx_w >= 0:
            self.width_cb.setCurrentIndex(idx_w)
        idx_s = self.size_cb.findData(self.page_size)
        if idx_s >= 0:
            self.size_cb.setCurrentIndex(idx_s)
        self.auto_chk.setChecked(bool(st.get("auto", False)))
        if self._is_connected():
            self.refresh_memory()
