"""SEGGER RTT bidirectional terminal and high-speed binary stream subwindow (#24)."""

from __future__ import annotations

import codecs
from collections import deque
from pathlib import Path
import queue
import threading
import time
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
    ask_save_file,
    hex_to_rgba,
    mono_font,
    paint_canvas_backdrop,
    show_message_box,
)
from .rtt import (
    AnsiStyleState,
    RttBufferDesc,
    RttControlBlock,
    RttStreamDecoder,
    RttTransport,
    create_rtt_transport,
    parse_ansi_segments,
    parse_hex_addr,
    resolve_rtt_symbol_addr,
)


def _parse_hex_bytes(text: str) -> bytes:
    cleaned = "".join(ch for ch in (text or "").replace("0x", " ").replace("0X", " ") if ch.isalnum() or ch.isspace())
    tokens = cleaned.split()
    if len(tokens) == 1 and len(tokens[0]) > 2 and len(tokens[0]) % 2 == 0:
        return bytes.fromhex(tokens[0])
    out = bytearray()
    for tok in tokens:
        if len(tok) % 2 == 1:
            tok = "0" + tok
        out.extend(bytes.fromhex(tok))
    return bytes(out)


class _CmdHistoryFilter(QObject):
    """Handle Up/Down shell command history inside command QLineEdit."""

    def __init__(self, edit: QLineEdit, on_step: Callable[[int], None]) -> None:
        super().__init__(edit)
        self._on_step = on_step

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.KeyPress:
            k = event.key()
            if k == Qt.Key_Up:
                self._on_step(-1)
                return True
            if k == Qt.Key_Down:
                self._on_step(1)
                return True
        return super().eventFilter(obj, event)


class RttTerminalView(QWidget):
    """Bidirectional ANSI SEGGER RTT terminal + binary telemetry stream decoder."""

    MAX_STORED_LINES = 4000
    MAX_DISPLAY_BLOCKS = 4000

    def __init__(
        self,
        get_cfg: Callable[[], dict],
        is_connected: Callable[[], bool],
        get_backend: Callable[[], object | None],
        get_symbols: Callable[[], dict | list],
        get_elf_path: Callable[[], str],
        on_stream_frames: Callable[[list[tuple[float, list[float], bytes]], RttStreamDecoder], None] | None = None,
        last_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str], None] | None = None,
        log_fn: Callable[[str, str], None] | None = None,
        state: dict | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_cfg = get_cfg
        self._is_connected = is_connected
        self._get_backend = get_backend
        self._get_symbols = get_symbols
        self._get_elf_path = get_elf_path
        self._on_stream_frames = on_stream_frames
        self._last_dir = last_dir or (lambda _k: str(Path.home()))
        self._remember_dir = remember_dir or (lambda _p, _k: None)
        self._log = log_fn or (lambda _m, _l="info": None)

        self._transport: RttTransport | None = None
        self._transport_lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._worker_stop = threading.Event()
        self._rx_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._running = False

        self._log_up_idx = 0
        self._down_idx = 0
        self._stream_up_idx = 1
        self._stream_enabled = False
        self._filter_lower = ""

        self._decoder = RttStreamDecoder("justfloat")
        self._utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._ansi_state = AnsiStyleState()
        self._lines: deque[tuple[str, str, str]] = deque(maxlen=self.MAX_STORED_LINES)
        self._cur_ts = ""
        self._cur_raw_line = ""

        self._cmd_hist: list[str] = []
        self._cmd_hist_idx = 0

        self._rate_t0 = time.monotonic()
        self._rate_frames = 0
        self._rate_bytes = 0
        self._last_hz = 0.0
        self._last_kbps = 0.0
        self._stream_wall_t0 = 0.0
        self._stream_last_rel_t = -1e-4

        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(16)
        self._drain_timer.timeout.connect(self._drain_rx_queue)

        self._build_ui()
        self.apply_theme()
        if isinstance(state, dict) and state:
            self.load_state(state)
        else:
            self._prefill_symbol_addr()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # Row 1: Control block address, transport button, active mode badge
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        cb_lbl = QLabel("控制块")
        cb_lbl.setObjectName("muted")
        row1.addWidget(cb_lbl)

        self.addr_edit = QLineEdit()
        self.addr_edit.setPlaceholderText("auto (_SEGGER_RTT / SRAM 扫描) 或 0x2000...")
        self.addr_edit.setMinimumWidth(145)
        self.addr_edit.setFont(mono_font(9))
        row1.addWidget(self.addr_edit, 1)

        self.auto_addr_btn = QPushButton("定位")
        self.auto_addr_btn.setCursor(Qt.PointingHandCursor)
        self.auto_addr_btn.setToolTip("优先从 ELF 符号 _SEGGER_RTT 解析地址，或置为 auto 自动扫描")
        self.auto_addr_btn.clicked.connect(self._on_locate_cb)
        row1.addWidget(self.auto_addr_btn)

        self.start_btn = QPushButton("▶ 启动 RTT")
        self.start_btn.setObjectName("primary")
        self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.clicked.connect(self.toggle_rtt)
        row1.addWidget(self.start_btn)

        self.mode_lbl = QLabel("未启动")
        self.mode_lbl.setObjectName("muted")
        self.mode_lbl.setFont(mono_font(9))
        row1.addWidget(self.mode_lbl)
        lay.addLayout(row1)

        # Row 2: Channel routing, keyword filter, terminal controls
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        up_lbl = QLabel("日志Up")
        up_lbl.setObjectName("muted")
        row2.addWidget(up_lbl)

        self.log_up_cb = QComboBox()
        self.log_up_cb.setMinimumWidth(105)
        self.log_up_cb.addItem("#0 Terminal", 0)
        self.log_up_cb.currentIndexChanged.connect(self._on_channel_selection_changed)
        row2.addWidget(self.log_up_cb)

        dn_lbl = QLabel("下行Down")
        dn_lbl.setObjectName("muted")
        row2.addWidget(dn_lbl)

        self.down_cb = QComboBox()
        self.down_cb.setMinimumWidth(98)
        self.down_cb.addItem("#0 Terminal", 0)
        self.down_cb.currentIndexChanged.connect(self._on_channel_selection_changed)
        row2.addWidget(self.down_cb)

        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("筛选日志…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.setMinimumWidth(95)
        self.filter_edit.textChanged.connect(self._on_filter_changed)
        row2.addWidget(self.filter_edit, 1)

        self.ts_chk = QCheckBox("时间戳")
        self.ts_chk.toggled.connect(lambda _chk: self._rebuild_terminal_view())
        row2.addWidget(self.ts_chk)

        self.autoscroll_chk = QCheckBox("滚屏")
        self.autoscroll_chk.setChecked(True)
        row2.addWidget(self.autoscroll_chk)

        self.clear_btn = QPushButton("清空")
        self.clear_btn.setCursor(Qt.PointingHandCursor)
        self.clear_btn.clicked.connect(self.clear_terminal)
        row2.addWidget(self.clear_btn)

        self.export_btn = QPushButton("导出")
        self.export_btn.setCursor(Qt.PointingHandCursor)
        self.export_btn.setToolTip("导出 RTT 日志为 .log 文本")
        self.export_btn.clicked.connect(self.export_log)
        row2.addWidget(self.export_btn)
        lay.addLayout(row2)

        # Row 3: High-speed binary stream to Waveform / FFT / Time Machine
        row3 = QHBoxLayout()
        row3.setSpacing(6)
        self.stream_chk = QCheckBox("数据流入图")
        self.stream_chk.setToolTip(
            "启用后将上行二进制帧 (JustFloat / Fixed) 实时解码为虚拟通道 rtt.ch0, rtt.ch1… 并同步送入波形/FFT"
        )
        self.stream_chk.toggled.connect(self._on_stream_toggled)
        row3.addWidget(self.stream_chk)

        self.stream_up_cb = QComboBox()
        self.stream_up_cb.setMinimumWidth(105)
        self.stream_up_cb.addItem("#1 WaveStream", 1)
        self.stream_up_cb.addItem("#0 Terminal", 0)
        self.stream_up_cb.currentIndexChanged.connect(self._on_channel_selection_changed)
        row3.addWidget(self.stream_up_cb)

        self.proto_cb = QComboBox()
        self.proto_cb.addItem("JustFloat (f32+尾标)", "justfloat")
        self.proto_cb.addItem("Fixed 定长帧", "fixed")
        self.proto_cb.currentIndexChanged.connect(self._on_decoder_config_changed)
        row3.addWidget(self.proto_cb)

        self.dtype_cb = QComboBox()
        for dt in ("f32", "i32", "u32", "i16", "u16", "i8", "u8"):
            self.dtype_cb.addItem(dt, dt)
        self.dtype_cb.currentIndexChanged.connect(self._on_decoder_config_changed)
        row3.addWidget(self.dtype_cb)

        self.ch_spin = QSpinBox()
        self.ch_spin.setRange(1, 32)
        self.ch_spin.setValue(3)
        self.ch_spin.setSuffix(" ch")
        self.ch_spin.valueChanged.connect(self._on_decoder_config_changed)
        row3.addWidget(self.ch_spin)

        self.hdr_edit = QLineEdit()
        self.hdr_edit.setPlaceholderText("帧头Hex(可选)")
        self.hdr_edit.setMaximumWidth(86)
        self.hdr_edit.setFont(mono_font(9))
        self.hdr_edit.editingFinished.connect(self._on_decoder_config_changed)
        row3.addWidget(self.hdr_edit)

        self.stream_stat_lbl = QLabel("待机")
        self.stream_stat_lbl.setObjectName("muted")
        self.stream_stat_lbl.setFont(mono_font(9))
        row3.addWidget(self.stream_stat_lbl, 1)
        lay.addLayout(row3)

        # Center: ANSI terminal viewer
        self.term_edit = QPlainTextEdit()
        self.term_edit.setObjectName("rttTermBox")
        self.term_edit.setReadOnly(True)
        self.term_edit.setMaximumBlockCount(self.MAX_DISPLAY_BLOCKS)
        self.term_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.term_edit.setFont(mono_font(10))
        lay.addWidget(self.term_edit, 1)

        # Bottom: Bidirectional command input bar
        bot = QHBoxLayout()
        bot.setSpacing(6)
        self.cmd_edit = QLineEdit()
        self.cmd_edit.setPlaceholderText("输入发送至目标 Down 通道的命令或数据（↑/↓ 历史记录）…")
        self.cmd_edit.setFont(mono_font(10))
        self.cmd_edit.returnPressed.connect(self.send_command)
        self._hist_filter = _CmdHistoryFilter(self.cmd_edit, self._step_history)
        self.cmd_edit.installEventFilter(self._hist_filter)
        bot.addWidget(self.cmd_edit, 1)

        self.hex_chk = QCheckBox("HEX")
        self.hex_chk.setToolTip("勾选后按十六进制字节发送，例如 AA 55 01 0D")
        bot.addWidget(self.hex_chk)

        self.eol_cb = QComboBox()
        self.eol_cb.addItem("CRLF (\\r\\n)", "\r\n")
        self.eol_cb.addItem("LF (\\n)", "\n")
        self.eol_cb.addItem("CR (\\r)", "\r")
        self.eol_cb.addItem("无", "")
        bot.addWidget(self.eol_cb)

        self.send_btn = QPushButton("发送")
        self.send_btn.setCursor(Qt.PointingHandCursor)
        self.send_btn.clicked.connect(self.send_command)
        bot.addWidget(self.send_btn)
        lay.addLayout(bot)

        self._sync_decoder_widget_visibility()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(self.width()), float(self.height())), self._get_cfg())

    def apply_theme(self) -> None:
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(cfg.get("bg_win_opacity", 100)) >= 100)
        bg = hex_to_rgba(cfg.get("plot_bg", "#131722" if is_dark else "#D8DFEC"), 210 if is_dark else 218)
        bd = hex_to_rgba(cfg.get("border", "#3E4761"), 135)
        fg = cfg.get("fg", "#E6EAF4" if is_dark else "#181C26")
        sel = hex_to_rgba(cfg.get("sel_bg", "#264170"), 190)
        self.term_edit.setStyleSheet(
            f"QPlainTextEdit#rttTermBox {{ background-color: {bg}; color: {fg}; "
            f"border: 1px solid {bd}; border-radius: 10px; padding: 6px 8px; "
            f"font-family: {MONO_FONT_FALLBACK_CSS}; selection-background-color: {sel}; }}"
        )
        self.term_edit.setFont(mono_font(10))
        if self._lines or self._cur_raw_line:
            self._rebuild_terminal_view()
        self.update()

    def _prefill_symbol_addr(self) -> None:
        if self.addr_edit.text().strip():
            return
        addr = resolve_rtt_symbol_addr(self._get_symbols(), self._get_elf_path() or None)
        if addr is not None:
            self.addr_edit.setText(f"0x{addr:08X}")
        else:
            self.addr_edit.setText("auto")

    def on_symbols_updated(self) -> None:
        cur = self.addr_edit.text().strip().lower()
        if not cur or cur == "auto":
            addr = resolve_rtt_symbol_addr(self._get_symbols(), self._get_elf_path() or None)
            if addr is not None:
                self.addr_edit.setText(f"0x{addr:08X}")

    def _on_locate_cb(self) -> None:
        addr = resolve_rtt_symbol_addr(self._get_symbols(), self._get_elf_path() or None)
        if addr is not None:
            self.addr_edit.setText(f"0x{addr:08X}")
            self._log(f"RTT 控制块已从 ELF 定位: 0x{addr:08X}", "ok")
        else:
            self.addr_edit.setText("auto")
            self._log("未在当前符号表找到 _SEGGER_RTT，启动时将自动扫描目标 SRAM", "info")

    def _sync_start_btn(self) -> None:
        if self._running:
            self.start_btn.setObjectName("connected")
            self.start_btn.setText("■ 停止 RTT")
        else:
            self.start_btn.setObjectName("primary")
            self.start_btn.setText("▶ 启动 RTT")
        self.start_btn.style().unpolish(self.start_btn)
        self.start_btn.style().polish(self.start_btn)

    def _sync_decoder_widget_visibility(self) -> None:
        is_fixed = self.proto_cb.currentData() == "fixed"
        self.dtype_cb.setVisible(is_fixed)
        self.ch_spin.setVisible(is_fixed)
        self.hdr_edit.setVisible(is_fixed)

    def _populate_channel_combos(self, cb: RttControlBlock) -> None:
        prev_log = self.log_up_cb.currentData()
        prev_dn = self.down_cb.currentData()
        prev_str = self.stream_up_cb.currentData()

        for combo in (self.log_up_cb, self.stream_up_cb, self.down_cb):
            combo.blockSignals(True)
            combo.clear()

        ups = cb.up_buffers or [RttBufferDesc(0, 0, "Terminal", 0, 0, 0)]
        downs = cb.down_buffers or [RttBufferDesc(0, 1, "Terminal", 0, 0, 0)]

        for b in ups:
            label = f"#{b.index} {b.name}" + (f" ({b.size}B)" if b.size > 0 else "")
            self.log_up_cb.addItem(label, b.index)
            self.stream_up_cb.addItem(label, b.index)
        for b in downs:
            label = f"#{b.index} {b.name}" + (f" ({b.size}B)" if b.size > 0 else "")
            self.down_cb.addItem(label, b.index)

        # Select log_up (prefer previous or #0)
        idx = self.log_up_cb.findData(prev_log if prev_log is not None else 0)
        self.log_up_cb.setCurrentIndex(idx if idx >= 0 else 0)

        # Select stream_up (prefer previous if present, else Up#1 when available for waveforms)
        idx_s = self.stream_up_cb.findData(prev_str) if prev_str is not None else -1
        if idx_s < 0:
            idx_s = self.stream_up_cb.findData(1)
        self.stream_up_cb.setCurrentIndex(idx_s if idx_s >= 0 else 0)

        idx_d = self.down_cb.findData(prev_dn if prev_dn is not None else 0)
        self.down_cb.setCurrentIndex(idx_d if idx_d >= 0 else 0)

        for combo in (self.log_up_cb, self.stream_up_cb, self.down_cb):
            combo.blockSignals(False)
        self._on_channel_selection_changed()

    def _on_channel_selection_changed(self) -> None:
        lu = self.log_up_cb.currentData()
        du = self.down_cb.currentData()
        su = self.stream_up_cb.currentData()
        if lu is not None:
            self._log_up_idx = int(lu)
        if du is not None:
            self._down_idx = int(du)
        if su is not None:
            self._stream_up_idx = int(su)

    def _on_stream_toggled(self, checked: bool) -> None:
        self._stream_enabled = bool(checked)
        self._decoder.reset()
        self._rate_t0 = time.monotonic()
        self._rate_frames = 0
        self._rate_bytes = 0
        if checked:
            self.stream_stat_lbl.setText("等待帧…")
        else:
            self.stream_stat_lbl.setText("待机")

    def _on_decoder_config_changed(self) -> None:
        self._sync_decoder_widget_visibility()
        proto = str(self.proto_cb.currentData() or "justfloat")
        dtype = str(self.dtype_cb.currentData() or "f32")
        ch = int(self.ch_spin.value()) if proto == "fixed" else 0
        hdr = b""
        if proto == "fixed":
            try:
                hdr = _parse_hex_bytes(self.hdr_edit.text())
            except ValueError:
                hdr = b""
        self._decoder.configure(protocol=proto, channels=ch, dtype=dtype, sync_header=hdr)

    def _on_filter_changed(self, text: str) -> None:
        self._filter_lower = (text or "").strip().lower()
        self._rebuild_terminal_view()

    def toggle_rtt(self) -> None:
        if self._running:
            self.stop_rtt()
        else:
            self.start_rtt()

    def start_rtt(self) -> bool:
        if self._running:
            return True
        if not self._is_connected():
            show_message_box(self, "information", "提示", "请先连接调试探针或内置仿真后台再启动 RTT。")
            return False
        be = self._get_backend()
        if be is None:
            show_message_box(self, "warning", "错误", "当前无可用调试后台")
            return False

        try:
            block_addr = parse_hex_addr(self.addr_edit.text())
        except ValueError:
            show_message_box(self, "warning", "地址无效", f"无法解析控制块地址: {self.addr_edit.text()!r}")
            return False
        if block_addr is None:
            block_addr = resolve_rtt_symbol_addr(self._get_symbols(), self._get_elf_path() or None)

        transport = create_rtt_transport(be)
        try:
            cb = transport.start(block_addr)
        except Exception as exc:  # noqa: BLE001
            self._log(f"RTT 启动失败: {exc}", "error")
            show_message_box(self, "warning", "RTT 启动失败", str(exc))
            return False

        with self._transport_lock:
            self._transport = transport
        if cb.cb_addr > 0 and (not self.addr_edit.text().strip() or self.addr_edit.text().strip().lower() == "auto"):
            self.addr_edit.setText(f"0x{cb.cb_addr:08X}")
        self._populate_channel_combos(cb)
        self._utf8_dec.reset()
        self._decoder.reset()
        self._stream_wall_t0 = time.monotonic()
        self._stream_last_rel_t = -1e-4
        self._rate_t0 = self._stream_wall_t0
        self._rate_frames = 0
        self._rate_bytes = 0
        self._last_hz = 0.0
        self._last_kbps = 0.0

        while True:
            try:
                self._rx_queue.get_nowait()
            except queue.Empty:
                break

        self._worker_stop.clear()
        self._running = True
        self._worker = threading.Thread(target=self._rtt_poll_loop, daemon=True)
        self._worker.start()
        self._drain_timer.start()
        self._sync_start_btn()

        addr_str = f"0x{cb.cb_addr:08X}" if cb.cb_addr > 0 else "自动定位"
        self.mode_lbl.setText(f"{transport.mode_label} · {addr_str}")
        self._log(
            f"RTT 已启动 ({transport.mode_label}, Up={len(cb.up_buffers)}, Down={len(cb.down_buffers)}, {addr_str})",
            "ok",
        )
        return True

    def stop_rtt(self) -> None:
        was_running = self._running
        self._running = False
        self._drain_timer.stop()
        self._worker_stop.set()
        t = self._worker
        if t is not None and t.is_alive():
            t.join(timeout=0.6)
        self._worker = None
        with self._transport_lock:
            tr = self._transport
            self._transport = None
            if tr is not None:
                try:
                    tr.stop()
                except Exception:  # noqa: BLE001
                    pass
        self._drain_rx_queue()
        self._sync_start_btn()
        self.mode_lbl.setText("未启动")
        if was_running:
            self._log("RTT 已停止", "info")

    def cleanup(self) -> None:
        self.stop_rtt()

    def _rtt_poll_loop(self) -> None:
        idle_streak = 0
        err_streak = 0
        while not self._worker_stop.is_set():
            with self._transport_lock:
                tr = self._transport
                if tr is None or not tr.active:
                    break
                log_idx = self._log_up_idx
                stream_on = self._stream_enabled
                stream_idx = self._stream_up_idx
                got_any = False
                try:
                    if stream_on and stream_idx == log_idx:
                        data = tr.read_up(stream_idx, 16384)
                        if data:
                            self._rx_queue.put(("stream", data, time.monotonic()))
                            got_any = True
                    else:
                        if stream_on:
                            sdata = tr.read_up(stream_idx, 16384)
                            if sdata:
                                self._rx_queue.put(("stream", sdata, time.monotonic()))
                                got_any = True
                        ldata = tr.read_up(log_idx, 16384)
                        if ldata:
                            self._rx_queue.put(("log", ldata, time.monotonic()))
                            got_any = True
                    err_streak = 0
                except Exception as exc:  # noqa: BLE001
                    err_streak += 1
                    if err_streak >= 8:
                        self._rx_queue.put(("error", str(exc), time.monotonic()))
                        break
            if got_any:
                idle_streak = 0
                time.sleep(0.002)
            else:
                idle_streak += 1
                self._worker_stop.wait(0.006 if idle_streak < 25 else 0.015)

    def _drain_rx_queue(self) -> None:
        log_chunks: list[bytes] = []
        stream_chunks: list[tuple[bytes, float]] = []
        err_msg: str | None = None

        for _ in range(128):
            try:
                kind, payload, ts = self._rx_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                log_chunks.append(payload)
            elif kind == "stream":
                stream_chunks.append((payload, float(ts)))
            elif kind == "error":
                err_msg = str(payload)

        if log_chunks:
            raw_bytes = b"".join(log_chunks)
            txt = self._utf8_dec.decode(raw_bytes, final=False)
            if txt:
                self._append_terminal_text(txt)

        if stream_chunks:
            self._handle_stream_chunks(stream_chunks)

        if err_msg is not None and self._running:
            self._log(f"RTT 轮询异常已自动停止: {err_msg}", "error")
            self.stop_rtt()

    def _append_terminal_text(self, text: str) -> None:
        is_dark = self._get_cfg().get("theme", "dark") == "dark"
        show_ts = self.ts_chk.isChecked()
        filt = self._filter_lower
        norm = text.replace("\r\n", "\n").replace("\r", "")

        cur = self.term_edit.textCursor()
        cur.movePosition(QTextCursor.End)
        cur.beginEditBlock()
        try:
            parts = norm.split("\n")
            for idx, piece in enumerate(parts):
                has_nl = idx < len(parts) - 1
                if not self._cur_ts:
                    self._cur_ts = time.strftime("[%H:%M:%S] ")
                old_len = len(self._cur_raw_line)
                self._cur_raw_line += piece
                if not has_nl:
                    if not filt and piece:
                        if show_ts and old_len == 0:
                            self._insert_styled_chunk(cur, self._cur_ts, None, None, False, True, is_dark)
                        segs = parse_ansi_segments(piece, self._ansi_state, is_dark=is_dark)
                        for s_txt, fg, bg, bold, dim in segs:
                            self._insert_styled_chunk(cur, s_txt, fg, bg, bold, dim, is_dark)
                else:
                    plain = self._strip_ansi(self._cur_raw_line)
                    self._lines.append((self._cur_ts, self._cur_raw_line, plain))
                    if not filt:
                        if show_ts and old_len == 0:
                            self._insert_styled_chunk(cur, self._cur_ts, None, None, False, True, is_dark)
                        if piece:
                            segs = parse_ansi_segments(piece, self._ansi_state, is_dark=is_dark)
                            for s_txt, fg, bg, bold, dim in segs:
                                self._insert_styled_chunk(cur, s_txt, fg, bg, bold, dim, is_dark)
                        cur.insertText("\n")
                    elif filt in plain.lower():
                        # Filtered line only renders cleanly once completed
                        self._render_full_line(cur, self._cur_ts, self._cur_raw_line, show_ts, AnsiStyleState(), is_dark)
                    self._cur_raw_line = ""
                    self._cur_ts = ""
        finally:
            cur.endEditBlock()

        if self.autoscroll_chk.isChecked():
            sb = self.term_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    @staticmethod
    def _strip_ansi(raw: str) -> str:
        return "".join(seg[0] for seg in parse_ansi_segments(raw, AnsiStyleState()))

    @staticmethod
    def _insert_styled_chunk(
        cur: QTextCursor,
        text: str,
        fg: str | None,
        bg: str | None,
        bold: bool,
        dim: bool,
        is_dark: bool,
    ) -> None:
        if not text:
            return
        fmt = QTextCharFormat()
        if fg:
            fmt.setForeground(QColor(fg))
        elif dim:
            fmt.setForeground(QColor("#8E96AB" if is_dark else "#667085"))
        if bg:
            fmt.setBackground(QColor(bg))
        if bold:
            fmt.setFontWeight(700)
        cur.insertText(text, fmt)

    def _render_full_line(
        self,
        cur: QTextCursor,
        ts: str,
        raw_line: str,
        show_ts: bool,
        ansi_state: AnsiStyleState,
        is_dark: bool,
        append_newline: bool = True,
    ) -> None:
        if show_ts:
            self._insert_styled_chunk(cur, ts, None, None, False, True, is_dark)
        for s_txt, fg, bg, bold, dim in parse_ansi_segments(raw_line, ansi_state, is_dark=is_dark):
            self._insert_styled_chunk(cur, s_txt, fg, bg, bold, dim, is_dark)
        if append_newline:
            cur.insertText("\n")

    def _rebuild_terminal_view(self) -> None:
        is_dark = self._get_cfg().get("theme", "dark") == "dark"
        show_ts = self.ts_chk.isChecked()
        filt = self._filter_lower
        state = AnsiStyleState()

        self.term_edit.setUpdatesEnabled(False)
        try:
            self.term_edit.clear()
            cur = self.term_edit.textCursor()
            cur.beginEditBlock()
            try:
                for ts, raw_line, plain in self._lines:
                    if filt and filt not in plain.lower():
                        # Keep ANSI state consistent across skipped filtered lines
                        parse_ansi_segments(raw_line, state, is_dark=is_dark)
                        continue
                    self._render_full_line(cur, ts, raw_line, show_ts, state, is_dark, append_newline=True)
                if self._cur_raw_line and (not filt or filt in self._strip_ansi(self._cur_raw_line).lower()):
                    self._render_full_line(
                        cur, self._cur_ts, self._cur_raw_line, show_ts, state, is_dark, append_newline=False
                    )
            finally:
                cur.endEditBlock()
        finally:
            self.term_edit.setUpdatesEnabled(True)
        if self.autoscroll_chk.isChecked():
            sb = self.term_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _handle_stream_chunks(self, chunks: list[tuple[bytes, float]]) -> None:
        timed_frames: list[tuple[float, list[float], bytes]] = []
        total_b = 0
        for raw_bytes, ts in chunks:
            total_b += len(raw_bytes)
            frames = self._decoder.feed(raw_bytes)
            if not frames:
                continue
            rel_t = max(0.0, ts - self._stream_wall_t0)
            n = len(frames)
            if n == 1:
                t_sample = max(self._stream_last_rel_t + 1e-5, rel_t)
                self._stream_last_rel_t = t_sample
                timed_frames.append((t_sample, frames[0][0], frames[0][1]))
            else:
                step = 1.0 / max(10.0, self._last_hz if self._last_hz > 1.0 else 100.0)
                t0_batch = max(self._stream_last_rel_t + 1e-5, rel_t - step * (n - 1))
                actual_step = max(1e-5, (rel_t - t0_batch) / max(1, n - 1)) if rel_t > t0_batch else step
                for i, (vals, pay) in enumerate(frames):
                    t_sample = max(self._stream_last_rel_t + 1e-5, t0_batch + i * actual_step)
                    self._stream_last_rel_t = t_sample
                    timed_frames.append((t_sample, vals, pay))

        self._rate_frames += len(timed_frames)
        self._rate_bytes += total_b
        now = time.monotonic()
        elapsed = now - self._rate_t0
        if elapsed >= 0.4:
            self._last_hz = self._rate_frames / elapsed
            self._last_kbps = (self._rate_bytes / 1024.0) / elapsed
            self._rate_frames = 0
            self._rate_bytes = 0
            self._rate_t0 = now
            nch = self._decoder.active_channels
            if self._last_hz >= 1000.0:
                hz_str = f"{self._last_hz / 1000.0:.2f} kHz"
            else:
                hz_str = f"{self._last_hz:.0f} Hz"
            self.stream_stat_lbl.setText(f"{nch} ch · {hz_str} · {self._last_kbps:.1f} KB/s")

        if timed_frames and self._on_stream_frames is not None:
            self._on_stream_frames(timed_frames, self._decoder)

    def send_command(self) -> None:
        raw_txt = self.cmd_edit.text()
        if self.hex_chk.isChecked():
            try:
                payload = _parse_hex_bytes(raw_txt)
            except ValueError as exc:
                show_message_box(self, "warning", "HEX 格式错误", f"请输入合法十六进制字节: {exc}")
                return
        else:
            eol = str(self.eol_cb.currentData() or "")
            payload = (raw_txt + eol).encode("utf-8")

        if not payload:
            return
        with self._transport_lock:
            tr = self._transport
            if tr is None or not tr.active:
                show_message_box(self, "information", "提示", "请先点击「启动 RTT」后再发送命令。")
                return
            try:
                written = tr.write_down(self._down_idx, payload)
            except Exception as exc:  # noqa: BLE001
                self._log(f"RTT Down 写入失败: {exc}", "error")
                show_message_box(self, "warning", "发送失败", str(exc))
                return

        if raw_txt.strip() and (not self._cmd_hist or self._cmd_hist[-1] != raw_txt):
            self._cmd_hist.append(raw_txt)
            if len(self._cmd_hist) > 100:
                self._cmd_hist.pop(0)
        self._cmd_hist_idx = len(self._cmd_hist)
        self.cmd_edit.clear()
        if written < len(payload):
            self._log(f"RTT Down#{self._down_idx} 缓冲区空间不足: 仅写入 {written}/{len(payload)} B", "warn")

    def _step_history(self, delta: int) -> None:
        if not self._cmd_hist:
            return
        nxt = max(0, min(len(self._cmd_hist), self._cmd_hist_idx + delta))
        self._cmd_hist_idx = nxt
        if nxt >= len(self._cmd_hist):
            self.cmd_edit.clear()
        else:
            self.cmd_edit.setText(self._cmd_hist[nxt])

    def clear_terminal(self) -> None:
        self._lines.clear()
        self._cur_raw_line = ""
        self._cur_ts = ""
        self._ansi_state = AnsiStyleState()
        self.term_edit.clear()

    def export_log(self) -> None:
        lines = [f"{ts if self.ts_chk.isChecked() else ''}{plain}" for ts, _raw, plain in self._lines]
        if self._cur_raw_line:
            lines.append(f"{self._cur_ts if self.ts_chk.isChecked() else ''}{self._strip_ansi(self._cur_raw_line)}")
        if not lines:
            show_message_box(self, "information", "提示", "暂无 RTT 日志可导出")
            return
        out_path = ask_save_file(
            self,
            "导出 RTT 日志",
            str(Path(self._last_dir("csv")) / "rtt_terminal.log"),
            "Log (*.log *.txt);;All (*)",
        )
        if not out_path:
            return
        self._remember_dir(out_path, "csv")
        Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._log(f"已导出 RTT 日志 {Path(out_path).name} ({len(lines)} 行)", "ok")

    def dump_state(self) -> dict:
        return {
            "cb_addr": self.addr_edit.text().strip(),
            "ts": bool(self.ts_chk.isChecked()),
            "autoscroll": bool(self.autoscroll_chk.isChecked()),
            "stream_enabled": bool(self.stream_chk.isChecked()),
            "stream_proto": str(self.proto_cb.currentData() or "justfloat"),
            "stream_dtype": str(self.dtype_cb.currentData() or "f32"),
            "stream_channels": int(self.ch_spin.value()),
            "stream_hdr": self.hdr_edit.text().strip(),
            "hex_send": bool(self.hex_chk.isChecked()),
            "eol": str(self.eol_cb.currentData() if self.eol_cb.currentData() is not None else "\r\n"),
        }

    def load_state(self, st: dict) -> None:
        addr_txt = str(st.get("cb_addr", "") or "").strip()
        if addr_txt:
            self.addr_edit.setText(addr_txt)
        else:
            self._prefill_symbol_addr()
        self.ts_chk.setChecked(bool(st.get("ts", False)))
        self.autoscroll_chk.setChecked(bool(st.get("autoscroll", True)))
        proto = str(st.get("stream_proto", "justfloat"))
        idx_p = self.proto_cb.findData(proto)
        if idx_p >= 0:
            self.proto_cb.setCurrentIndex(idx_p)
        dt = str(st.get("stream_dtype", "f32"))
        idx_dt = self.dtype_cb.findData(dt)
        if idx_dt >= 0:
            self.dtype_cb.setCurrentIndex(idx_dt)
        self.ch_spin.setValue(max(1, min(32, int(st.get("stream_channels", 3)))))
        self.hdr_edit.setText(str(st.get("stream_hdr", "")))
        self.hex_chk.setChecked(bool(st.get("hex_send", False)))
        eol = st.get("eol", "\r\n")
        idx_eol = self.eol_cb.findData(eol)
        if idx_eol >= 0:
            self.eol_cb.setCurrentIndex(idx_eol)
        self._on_decoder_config_changed()
        self.stream_chk.setChecked(bool(st.get("stream_enabled", False)))
