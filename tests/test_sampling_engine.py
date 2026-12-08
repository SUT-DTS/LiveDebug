"""Unit & integration tests for #1 (block coalescing), #2 (J-Link HSS), and #3 (sub-ms Hz)."""

from __future__ import annotations

import ctypes
import os
import struct
import sys
import tempfile
import time
import types
import unittest

from PySide6.QtWidgets import QApplication

from live_debug.backend import (
    JLINK_HSS_FLAG_TIMESTAMP_US,
    JLinkBackend,
    Var,
    _HssCaps,
    _HssMemBlockDesc,
    coalesce_read_regions,
    pack_value,
)
from live_debug.core import PollPacer, WatchItem, advance_poll_pacing
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import SettingsDialog, TargetPopover


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _FakeHssDll:
    """Mock DLL simulating SEGGER JLINK_HSS_* C ABI and 32-bit us rollover."""

    def __init__(self, fail_start_rc: int = 0, max_freq: int = 10000) -> None:
        self.fail_start_rc = fail_start_rc
        self.max_freq = int(max_freq)
        self.started_blocks: list[tuple[int, int, int, int]] = []
        self.start_period_us: int | None = None
        self.start_flags: int | None = None
        self.stopped = 0
        self.chunks: list[bytes] = []

    def JLINK_HSS_GetCaps(self, p_caps) -> int:
        caps = ctypes.cast(p_caps, ctypes.POINTER(_HssCaps)).contents
        caps.MaxBlocks = 10
        caps.MaxFreq = self.max_freq
        caps.Caps = 2
        return 0

    def JLINK_HSS_Start(self, pa_desc, num_blocks: int, period_us: int, flags: int) -> int:
        if self.fail_start_rc < 0:
            return self.fail_start_rc
        arr = ctypes.cast(pa_desc, ctypes.POINTER(_HssMemBlockDesc * num_blocks)).contents
        self.started_blocks = [(b.Addr, b.NumBytes, b.Flags, b.Dummy) for b in arr]
        self.start_period_us = int(period_us)
        self.start_flags = int(flags)
        return 0

    def JLINK_HSS_Stop(self) -> int:
        self.stopped += 1
        return 0

    def JLINK_HSS_Read(self, p_buf, buf_size: int) -> int:
        if not self.chunks:
            return 0
        data = self.chunks.pop(0)
        n = min(len(data), int(buf_size))
        ctypes.memmove(p_buf, data, n)
        return n


class TestSamplingEngine(unittest.TestCase):
    def test_coalesce_read_regions_ram_and_peripheral_safety(self) -> None:
        v1 = Var("a", 0x2000_0000, 4, "f32", 1)
        v2 = Var("b", 0x2000_0010, 4, "f32", 1)  # gap 12 bytes inside SRAM page -> merge
        v3 = Var("c", 0x2000_0300, 4, "u32", 1)  # gap > 32 -> separate
        # Overlapping parent + child inside same region
        v_parent = Var("pid", 0x2000_0000, 24, "u8", 24, is_struct=True)
        # Peripheral registers must NEVER bridge nonzero gap
        p1 = Var("adc_sr", 0x4001_2000, 4, "u32", 1)
        p2 = Var("adc_cr1", 0x4001_2004, 4, "u32", 1)  # exact 0 gap -> safe merge
        p3 = Var("adc_dr", 0x4001_2010, 4, "u32", 1)   # gap 8 bytes in MMIO -> keep separate!

        regs = coalesce_read_regions([v1, v2, v3, v_parent, p1, p2, p3], max_gap=32, max_block_bytes=1024)
        self.assertEqual(len(regs), 4)
        self.assertEqual((regs[0].addr, regs[0].size), (0x2000_0000, 24))
        self.assertEqual(len(regs[0].slices), 3)  # v_parent, v1, v2
        self.assertEqual((regs[1].addr, regs[1].size), (0x2000_0300, 4))
        self.assertEqual((regs[2].addr, regs[2].size), (0x4001_2000, 8))  # p1 + p2 (0 gap)
        self.assertEqual((regs[3].addr, regs[3].size), (0x4001_2010, 4))  # p3 kept separate

    def test_hss_abi_descriptors_remainder_and_rollover(self) -> None:
        self.assertEqual(ctypes.sizeof(_HssMemBlockDesc), 16)
        self.assertEqual(ctypes.sizeof(_HssCaps), 32)

        dll = _FakeHssDll()
        backend = JLinkBackend()
        fake_j = types.SimpleNamespace(
            _dll=dll,
            _hss_fake_dll=True,
            memory_read=lambda addr, sz: b"\x00" * sz,
            memory_write=lambda addr, data: None,
            close=lambda: None,
        )
        backend._jlink = fake_j
        backend._connected = True

        caps = backend.hss_get_caps()
        self.assertIsNotNone(caps)
        self.assertEqual(caps["max_blocks"], 10)

        ok, err = backend.hss_start([(0x2000_0000, 4), (0x2000_0100, 4)], period_us=500, t_anchor=1.0)
        self.assertTrue(ok, err)
        self.assertEqual(dll.start_period_us, 500)
        self.assertEqual(dll.start_flags, JLINK_HSS_FLAG_TIMESTAMP_US)
        self.assertEqual(dll.started_blocks, [(0x2000_0000, 4, 0, 0), (0x2000_0100, 4, 0, 0)])

        # Frame 1 at 0xFFFF_FF00 us, Frame 2 wraps across 2^32 to 0x0000_00F4 us (delta = 500 us!)
        f1 = struct.pack("<Iff", 0xFFFFFF00, 1.25, -2.5)
        f2 = struct.pack("<Iff", 0x000000F4, 3.5, 4.75)
        # Split f2 mid-packet across two JLINK_HSS_Read responses to verify remainder reassembly
        dll.chunks.append(f1 + f2[:5])
        dll.chunks.append(f2[5:])

        out1 = backend.hss_read()
        self.assertEqual(len(out1), 1)
        self.assertAlmostEqual(out1[0][0], 1.0, places=6)
        self.assertAlmostEqual(struct.unpack("<f", out1[0][1][0])[0], 1.25, places=6)
        self.assertAlmostEqual(struct.unpack("<f", out1[0][1][1])[0], -2.5, places=6)

        out2 = backend.hss_read()
        self.assertEqual(len(out2), 1)
        self.assertAlmostEqual(out2[0][0], 1.0005, places=6)  # +500 us rollover handled accurately!
        self.assertAlmostEqual(struct.unpack("<f", out2[0][1][0])[0], 3.5, places=6)
        self.assertAlmostEqual(struct.unpack("<f", out2[0][1][1])[0], 4.75, places=6)

        backend.hss_stop()
        self.assertFalse(backend.hss_active)
        self.assertEqual(dll.stopped, 1)

    def test_hss_error_mapping_and_dialogs_subms_hz_sync(self) -> None:
        dll = _FakeHssDll(fail_start_rc=-4)
        backend = JLinkBackend()
        backend._jlink = types.SimpleNamespace(_dll=dll, _hss_fake_dll=True, close=lambda: None)
        backend._connected = True
        ok, err = backend.hss_start([(0x2000_0000, 4)], period_us=250)
        self.assertFalse(ok)
        self.assertIn("不支持 HSS", err)

        _ensure_app()
        applied = {}
        pop = TargetPopover(
            parent=None,  # type: ignore[arg-type]
            get_state=lambda: {"elf": "", "device": "STM32F407IG", "speed": 4000, "poll_ms": 0.5, "mock": True},
            on_apply=lambda st: applied.update(st),
            last_dir=lambda _k: ".",
            remember_dir=lambda _p, _k: None,
        )
        try:
            self.assertAlmostEqual(pop.freq_spin.value(), 2000.0, places=1)
            pop.freq_spin.setValue(4000.0)
            self.assertAlmostEqual(pop.poll_spin.value(), 0.25, places=2)
            pop._finish()
            self.assertAlmostEqual(applied["poll_ms"], 0.25, places=2)
        finally:
            pop.close()

    def test_mainwindow_hss_streaming_and_swd_fallback(self) -> None:
        tmp_cfg = tempfile.TemporaryDirectory()
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = tmp_cfg.name
        qapp = _ensure_app()
        try:
            win = LiveDebugMainWindow(theme_override="dark")
            win.cfg["animations"] = False
            win.cfg["jlink_hss"] = True
            win.poll_ms = 0.5  # 2000 Hz target
            v_a = Var("spd", 0x2000_0000, 4, "f32", 1)
            win.symbols = [v_a]
            win._add_watch(v_a)

            # 1) Live HSS path streams hardware-timestamped batches cleanly
            dll = _FakeHssDll()
            frames_bytes = b"".join(struct.pack("<If", i * 500, float(i) * 0.5) for i in range(10))
            dll.chunks.append(frames_bytes)
            jb = JLinkBackend()
            jb._jlink = types.SimpleNamespace(
                _dll=dll,
                _hss_fake_dll=True,
                memory_read=lambda addr, sz: pack_value(v_a, [99.0]),
                memory_write=lambda addr, data: None,
                close=lambda: None,
            )
            jb._connected = True
            win.backend = jb
            win._start_polling()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.25 and win.watch[0].sample_count < 10:
                qapp.processEvents()
                time.sleep(0.01)
            win._stop_polling()
            qapp.processEvents()
            self.assertEqual(win.watch[0].sample_count, 10)
            self.assertAlmostEqual(float(win.watch[0].times_view()[-1] - win.watch[0].times_view()[0]), 0.0045, places=5)

            # 2) Unsupported target (-4) auto-falls back to coalesced SWD polling cleanly
            win._clear_plots()
            dll_fail = _FakeHssDll(fail_start_rc=-4)
            jb._jlink._dll = dll_fail
            win._start_polling()
            t1 = time.monotonic()
            while time.monotonic() - t1 < 0.20:
                qapp.processEvents()
                time.sleep(0.01)
            win._stop_polling()
            qapp.processEvents()
            self.assertGreater(win.watch[0].sample_count, 5)
            self.assertAlmostEqual(win.watch[0].row_values(-1)[0], 99.0, places=4)

            sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)
            try:
                sdlg.freq_spin.setValue(2000.0)
                self.assertAlmostEqual(sdlg.poll_spin.value(), 0.5, places=2)
                sdlg.hss_chk.setChecked(False)
                sdlg._apply()
                self.assertFalse(win.cfg["jlink_hss"])
                sdlg._reset()
                self.assertFalse(win.cfg["jlink_hss"])  # reset staged until 应用
                sdlg._apply()
                self.assertTrue(win.cfg["jlink_hss"])
                self.assertAlmostEqual(win.cfg["default_poll_ms"], 4.0, places=2)
            finally:
                sdlg.close()
            win.close()
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg
            tmp_cfg.cleanup()

    def test_poll_pacing_non_cascading_and_adaptive_mode(self) -> None:
        # 1) Normal probe RTT < period + minor OS jitter -> 0 false skips
        period = 0.001  # 1000 Hz
        deadline = 0.0
        ready = False
        skips_jitter = 0
        t = 0.0
        for i in range(10):
            rtt = 0.00035 if i != 4 else 0.00085
            skip, sleep_until, deadline, ready = advance_poll_pacing(
                t, t + rtt, period, deadline, ready, is_mock=False, adaptive=False
            )
            skips_jitter += skip
            t = max(t + rtt, sleep_until)
        self.assertEqual(skips_jitter, 0)

        # 2) Persistent RTT > period (1.5 ms on 1.0 ms target -> ~666 Hz vs 1000 Hz):
        # must count ~9-10 skips over 20 frames (NOT 1+2+3+... runaway inflation!)
        deadline = 0.0
        ready = False
        skips_slow = 0
        t = 0.0
        for _ in range(21):
            skip, sleep_until, deadline, ready = advance_poll_pacing(
                t, t + 0.0015, period, deadline, ready, is_mock=False, adaptive=False
            )
            skips_slow += skip
            t = max(t + 0.0015, sleep_until)
        self.assertLessEqual(skips_slow, 12)
        self.assertGreaterEqual(skips_slow, 8)

        # 3) adaptive=True suppresses skips when RTT > period, yet paces when RTT < period
        deadline = 0.0
        ready = False
        t = 0.0
        for idx in range(10):
            skip, sleep_until, deadline, ready = advance_poll_pacing(
                t, t + 0.0025, period, deadline, ready, is_mock=False, adaptive=True
            )
            self.assertEqual(skip, 0)
            self.assertLessEqual(sleep_until, t + 0.0025 + 1e-12)
            if idx >= 1:
                self.assertAlmostEqual(sleep_until, t + 0.0025, places=9)
            t = max(t + 0.0025, sleep_until)

        deadline = 0.0
        ready = False
        skip, sleep_until, deadline, ready = advance_poll_pacing(
            0.0, 0.0002, 0.005, deadline, ready, is_mock=False, adaptive=True
        )
        self.assertEqual(skip, 0)
        self.assertGreater(sleep_until, 0.004)

        # Transient 1.4 ms OS/GUI wakeup stall on 1000 Hz adaptive stream recovers phase cleanly
        deadline = 0.0
        ready = False
        t = 0.0
        for idx in range(20):
            rtt = 0.00045
            if idx == 3:
                t += 0.0014  # simulate GUI/OS wake delay before read #3
            skip, sleep_until, deadline, ready = advance_poll_pacing(
                t, t + rtt, period, deadline, ready, is_mock=False, adaptive=True
            )
            self.assertEqual(skip, 0)
            t = max(t + rtt, sleep_until)
        self.assertLessEqual(t, 0.022)  # ~1000 Hz average preserved (did not drop to ~650 Hz!)

        # PollPacer sustains exact 2000 Hz & 1000 Hz despite sleep stalls / USB 1 ms SOF waits
        import random

        for model in ("stall", "usb"):
            for target_hz, exp_min_hz in ((10000, 2100), (2000, 1950), (1000, 990)):
                p_tgt = 1.0 / target_hz
                pacer = PollPacer()
                t_sim = 0.0
                slept_prev = False
                rng = random.Random(1)
                for _ in range(1200):
                    tb = t_sim
                    rtt = 0.00105 if (model == "usb" and slept_prev) else 0.00045
                    ta = tb + rtt
                    _sk, su = pacer.step(tb, ta, p_tgt, is_mock=False, adaptive=False)
                    req_slp = pacer.compute_sleep_s(su, ta, p_tgt)
                    if req_slp > 0.0:
                        slept_prev = True
                        overshoot = (
                            rng.uniform(0.0018, 0.0032)
                            if model == "stall"
                            else rng.uniform(0.00015, 0.00040)
                        )
                        actual_slp = req_slp + overshoot
                        t_sim = ta + actual_slp
                        pacer.record_sleep(req_slp, actual_slp, p_tgt)
                    else:
                        slept_prev = False
                        t_sim = ta
                self.assertGreaterEqual(1200.0 / t_sim, exp_min_hz)

        # 4) UI integration: TargetPopover & SettingsDialog persist adaptive_poll_pace & clear skip badge
        _ensure_app()
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        tmp_cfg = tempfile.TemporaryDirectory()
        os.environ["XDG_CONFIG_HOME"] = tmp_cfg.name
        try:
            win = LiveDebugMainWindow(theme_override="dark")
            win._fps_last = 60
            win._smp_last = 350
            win._acq_mode = "CMSIS-DAP · SWD×2"
            win._skip_count = 42
            win._update_status_bar()
            self.assertIn("跳拍 42", win.sb_metrics.text())

            pop = TargetPopover(
                win,
                lambda: {
                    "elf": "",
                    "device": "STM32F407IG",
                    "speed": 4000,
                    "poll_ms": 1.0,
                    "mock": False,
                    "probe": "cmsis_dap",
                    "probe_target": "",
                    "adaptive_poll_pace": win.cfg.get("adaptive_poll_pace", False),
                },
                win._apply_target_state,
                win._last_dir,
                win._remember_dir,
            )
            pop.adaptive_chk.setChecked(True)
            pop._finish()
            self.assertTrue(win.cfg["adaptive_poll_pace"])
            self.assertEqual(win._skip_count, 0)
            self.assertNotIn("跳拍", win.sb_metrics.text())
            self.assertIn("超限自动按探针极速采样", win.sb_metrics.toolTip())

            snap = win._capture_profile_snapshot("p1")
            self.assertTrue(snap["collection"]["adaptive_poll_pace"])
            win.cfg["adaptive_poll_pace"] = False
            win._apply_profile_snapshot(snap, apply_collection=True)
            self.assertTrue(win.cfg["adaptive_poll_pace"])

            sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)
            try:
                self.assertTrue(sdlg.adaptive_pace_chk.isChecked())
                sdlg.adaptive_pace_chk.setChecked(False)
                sdlg._apply()
                self.assertFalse(win.cfg["adaptive_poll_pace"])
            finally:
                sdlg.close()
            win.close()
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg
            tmp_cfg.cleanup()

    def test_poll_pacer_recovers_after_periodic_gui_stalls(self) -> None:
        p_tgt = 1.0 / 2000.0
        pacer = PollPacer()
        t_sim = 0.0
        for i in range(1200):
            tb = t_sim
            # Every 32nd poll simulates a 6.5 ms X11/OpenGL stall (> old 5 ms max_debt, within new 20 ms)
            rtt = 0.0065 if (i > 0 and i % 32 == 0) else 0.000266
            ta = tb + rtt
            _sk, su = pacer.step(tb, ta, p_tgt, is_mock=False, adaptive=False)
            req_slp = pacer.compute_sleep_s(su, ta, p_tgt)
            if req_slp > 0.0:
                overshoot = 0.005 if (i % 64 == 0) else 0.00018
                actual_slp = req_slp + overshoot
                t_sim = ta + actual_slp
                pacer.record_sleep(req_slp, actual_slp, p_tgt)
            else:
                t_sim = ta
        self.assertGreaterEqual(1200.0 / t_sim, 1950.0)
        self.assertLessEqual(pacer.sleep_bias, min(0.0020, p_tgt * 0.80) + 1e-12)

    def test_wave_canvas_sibling_expose_blits_cache_without_gl_render(self) -> None:
        from PySide6.QtCore import QRect
        from live_debug.core import DARK_THEME
        from live_debug.qt_wave import WaveCanvasWidget

        _ensure_app()
        cfg = {**DARK_THEME, "wave_line_width": 2.0}
        it = WatchItem(Var("sig", 0x2000_0000, 4, "f32", 1), color="#20c0ff")
        for t, y in ((0.0, 0.0), (0.5, 1.0), (1.0, 0.5)):
            it.append_sample(t, [y], b"")

        canvas = WaveCanvasWidget(get_watch=lambda: [it], get_cfg=lambda: cfg)
        try:
            canvas.resize(420, 260)
            canvas.show()
            _ensure_app().processEvents()
            canvas.fit_width = True
            canvas.render_style = "折线"
            canvas.grab()
            self.assertIsNotNone(canvas._frame_pix)
            self.assertFalse(canvas._frame_pix.isNull())
            self.assertFalse(canvas._explicit_dirty)

            paint_calls = 0
            gl_calls = 0
            orig_paint = canvas.paintEvent
            orig_render = canvas._gl.render_subplot_batches

            def spy_paint(ev):
                nonlocal paint_calls
                paint_calls += 1
                return orig_paint(ev)

            def spy_render(*args, **kwargs):
                nonlocal gl_calls
                gl_calls += 1
                return orig_render(*args, **kwargs)

            canvas.paintEvent = spy_paint
            canvas._gl.render_subplot_batches = spy_render
            # Sibling HUD/overlay composite expose touches a sub-rect with _explicit_dirty=False -> cached blit
            canvas.repaint(QRect(8, 8, 180, 60))
            self.assertEqual(paint_calls, 1)
            self.assertEqual(gl_calls, 0)

            # Full grab() (e.g. offscreen snapshot tests after property edits) still runs full GL render
            canvas.render_style = "散点"
            canvas.grab()
            self.assertEqual(gl_calls, 1)
            self.assertFalse(canvas._explicit_dirty)

            # Explicit canvas.update() marks dirty so even a partial paint invokes full GL render
            canvas.update()
            self.assertTrue(canvas._explicit_dirty)
            canvas.repaint(QRect(8, 8, 180, 60))
            self.assertGreaterEqual(paint_calls, 3)
            self.assertEqual(gl_calls, 2)
            self.assertFalse(canvas._explicit_dirty)
        finally:
            canvas.cleanup()
            canvas.close()

    def test_jlink_connect_and_reset_reapply_swd_speed(self) -> None:
        import live_debug.backend as backend_mod

        class _FakeJLink:
            MAX_JTAG_SPEED = 50000
            MIN_JTAG_SPEED = 5

            def __init__(self) -> None:
                self.serial_number = 29734569
                self.hardware_version = 97000
                self.speed = 2000
                self.speed_history: list[int] = []
                self.closed = False

            def open(self, **_kw) -> None:
                pass

            def set_tif(self, _tif) -> None:
                pass

            def set_speed(self, spd: int) -> None:
                self.speed = int(spd)
                self.speed_history.append(int(spd))

            def connect(self, _dev: str) -> None:
                # Reproduce pylink.JLink.connect(speed='auto') resetting speed to 2000 kHz
                self.speed = 2000

            def reset(self, halt: bool = False) -> None:
                _ = halt
                self.speed = 2000

            def halted(self) -> bool:
                return False

            def close(self) -> None:
                self.closed = True

        orig_open = backend_mod._open_pylink_instance
        fake = _FakeJLink()
        backend_mod._open_pylink_instance = lambda _mod: fake
        try:
            jb = JLinkBackend(device="STM32F407IG", speed_khz=12000)
            self.assertTrue(jb.connect(mode="attach"))
            self.assertEqual(fake.speed, 12000)
            jb.reset_core(halt=False)
            self.assertEqual(fake.speed, 12000)
            jb.set_speed(8000)
            self.assertEqual(fake.speed, 8000)
            jb.disconnect()
            self.assertTrue(fake.closed)

            fake2 = _FakeJLink()
            backend_mod._open_pylink_instance = lambda _mod: fake2
            jb2 = JLinkBackend(device="STM32F407IG", speed_khz=12000)
            self.assertTrue(jb2.connect(mode="download"))
            self.assertEqual(fake2.speed, 12000)
            jb2.disconnect()
        finally:
            backend_mod._open_pylink_instance = orig_open

    def test_mainwindow_hss_bypasses_when_target_hz_exceeds_max_freq(self) -> None:
        tmp_cfg = tempfile.TemporaryDirectory()
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = tmp_cfg.name
        qapp = _ensure_app()
        try:
            win = LiveDebugMainWindow(theme_override="dark")
            win.cfg["animations"] = False
            win.cfg["jlink_hss"] = True
            win.poll_ms = 0.5  # 2000 Hz target > 1000 Hz probe HSS cap
            v_a = Var("sig", 0x2000_0000, 4, "f32", 1)
            win.symbols = [v_a]
            win._add_watch(v_a)

            dll = _FakeHssDll(max_freq=1000)
            dll.chunks.append(struct.pack("<IfIf", 0, 11.0, 2000, 12.0))
            swd_reads = 0

            def fake_mem_read(_addr: int, _sz: int):
                nonlocal swd_reads
                swd_reads += 1
                return pack_value(v_a, [25.0])

            jb = JLinkBackend()
            jb._jlink = types.SimpleNamespace(
                _dll=dll,
                _hss_fake_dll=True,
                memory_read=fake_mem_read,
                memory_write=lambda addr, data: None,
                close=lambda: None,
            )
            jb._connected = True
            win.backend = jb
            win._start_polling()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.25 and swd_reads < 10:
                qapp.processEvents()
                time.sleep(0.01)
            self.assertGreaterEqual(swd_reads, 10)
            self.assertEqual(dll.started_blocks, [])
            self.assertIn("SWD×1", win._acq_mode)

            # Dropping below max_freq (500 Hz <= 1000 Hz) seamlessly engages HSS without restart
            win._poll_val = 2.0
            t1 = time.monotonic()
            while time.monotonic() - t1 < 0.25 and not jb.hss_active:
                qapp.processEvents()
                time.sleep(0.01)
            win._stop_polling()
            qapp.processEvents()
            self.assertEqual(len(dll.started_blocks), 1)
            self.assertEqual(dll.start_period_us, 2000)
            win.close()
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg
            tmp_cfg.cleanup()


if __name__ == "__main__":
    unittest.main()
