"""Tests for SEGGER RTT transport (#24), ANSI/binary stream decoders, and UI integration."""

from __future__ import annotations

import codecs
import os
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from live_debug.backend import JLinkBackend, MockBackend, Var
from live_debug.core import DARK_THEME, LIGHT_THEME
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_rtt import RttTerminalView
from live_debug.rtt import (
    AnsiStyleState,
    JLinkRttTransport,
    RttStreamDecoder,
    SwdRttTransport,
    create_rtt_transport,
    parse_ansi_segments,
    parse_rtt_cb,
    resolve_rtt_symbol_addr,
    scan_rtt_cb,
)


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _ContigRam:
    """Minimal byte-addressable RAM/Flash map for unit-testing SWD RTT transport."""

    def __init__(self, regions: list[tuple[int, int]]) -> None:
        self.blocks: dict[int, bytearray] = {base: bytearray(size) for base, size in regions}

    def read(self, addr: int, size: int) -> bytes:
        for base, buf in self.blocks.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off : off + size])
        raise OSError(f"unmapped read 0x{addr:08X}+{size}")

    def write(self, addr: int, data: bytes) -> None:
        for base, buf in self.blocks.items():
            if base <= addr and addr + len(data) <= base + len(buf):
                off = addr - base
                buf[off : off + len(data)] = data
                return
        raise OSError(f"unmapped write 0x{addr:08X}+{len(data)}")


class _FakeJLinkRttDriver:
    """Minimal pylink.JLink mock implementing JLINK_RTTERMINAL_* semantics."""

    def __init__(self) -> None:
        self.started_with = None
        self.stopped = 0
        self.closed = 0
        self.up_queues: dict[int, bytearray] = {0: bytearray(b"\x1b[32mOK\r\n"), 1: bytearray()}
        self.down_written: dict[int, bytearray] = {0: bytearray()}
        self._descs = {
            (0, True): SimpleNamespace(BufferIndex=0, Direction=0, acName=b"Terminal\x00", SizeOfBuffer=1024, Flags=0),
            (1, True): SimpleNamespace(BufferIndex=1, Direction=0, acName=b"Wave\x00", SizeOfBuffer=2048, Flags=0),
            (0, False): SimpleNamespace(BufferIndex=0, Direction=1, acName=b"Terminal\x00", SizeOfBuffer=256, Flags=0),
        }

    def rtt_start(self, block_address=None):
        self.started_with = block_address

    def rtt_stop(self):
        self.stopped += 1

    def rtt_get_num_up_buffers(self):
        return 2

    def rtt_get_num_down_buffers(self):
        return 1

    def rtt_get_buf_descriptor(self, buffer_index: int, up: bool):
        return self._descs[(buffer_index, up)]

    def rtt_read(self, buffer_index: int, num_bytes: int):
        q = self.up_queues.setdefault(buffer_index, bytearray())
        out = list(q[:num_bytes])
        del q[: len(out)]
        return out

    def rtt_write(self, buffer_index: int, data):
        b = bytes(data)
        self.down_written.setdefault(buffer_index, bytearray()).extend(b)
        return len(b)

    def close(self):
        self.closed += 1


class TestRttControlBlockAndSwdTransport(unittest.TestCase):
    def _build_cb_ram(self, cb_addr: int = 0x2000_0FD4) -> _ContigRam:
        ram = _ContigRam([
            (0x0800_1000, 64),       # Flash literal string table
            (0x2000_0000, 8192),     # 8 KB SRAM (cb intentionally near 4 KB boundary)
        ])
        ram.write(0x0800_1000, b"Terminal\x00")
        ram.write(0x0800_1010, b"Telemetry\x00")

        up0_buf = 0x2000_1400
        down0_buf = 0x2000_1500
        cb = bytearray(24 + 2 * 24)
        struct.pack_into("<16sII", cb, 0, b"SEGGER RTT", 1, 1)
        struct.pack_into("<6I", cb, 24, 0x0800_1000, up0_buf, 16, 0, 0, 0)
        struct.pack_into("<6I", cb, 48, 0x0800_1000, down0_buf, 16, 0, 0, 0)
        ram.write(cb_addr, cb)
        return ram

    def test_scan_parse_and_wrap_around_ring_rw(self) -> None:
        cb_addr = 0x2000_0FF8  # Crosses 4096-byte chunk boundary!
        ram = self._build_cb_ram(cb_addr)

        found = scan_rtt_cb(ram.read, ranges=[(0x2000_0000, 8192)], chunk_size=4096)
        self.assertEqual(found, cb_addr)

        cb = parse_rtt_cb(cb_addr, ram.read)
        self.assertEqual(cb.up_buffers[0].name, "Terminal")
        self.assertEqual(cb.up_buffers[0].size, 16)
        self.assertEqual(cb.down_buffers[0].size, 16)

        tr = SwdRttTransport(ram.read, ram.write, probe_hint="ST-Link")
        tr.start(cb_addr)

        # Simulate target Up0 wrap-around: RdOff=12, WrOff=4 => [12..16) + [0..4)
        up0_buf = 0x2000_1400
        ram.write(up0_buf + 12, b"ABCD")
        ram.write(up0_buf + 0, b"EFGH")
        ram.write(cb_addr + 24 + 12, struct.pack("<II", 4, 12))
        self.assertEqual(tr.read_up(0, 64), b"ABCDEFGH")
        new_wr, new_rd = struct.unpack("<II", ram.read(cb_addr + 24 + 12, 8))
        self.assertEqual((new_wr, new_rd), (4, 4))

        # Simulate Down0 wrap-around write + backpressure: RdOff=12, WrOff=12 -> free = 15 bytes
        down0_buf = 0x2000_1500
        ram.write(cb_addr + 48 + 12, struct.pack("<II", 12, 12))
        wrote = tr.write_down(0, b"0123456789abcdefgh")  # 18B requested, max 15B fits
        self.assertEqual(wrote, 15)
        d_wr, d_rd = struct.unpack("<II", ram.read(cb_addr + 48 + 12, 8))
        self.assertEqual((d_wr, d_rd), (11, 12))
        ring_reconstructed = ram.read(down0_buf + 12, 4) + ram.read(down0_buf, 11)
        self.assertEqual(ring_reconstructed, b"0123456789abcde")

    def test_resolve_rtt_symbol_from_dict(self) -> None:
        addr = resolve_rtt_symbol_addr({"_SEGGER_RTT": Var("_SEGGER_RTT", 0x2000_5000, 96, "u8", 96)})
        self.assertEqual(addr, 0x2000_5000)


class TestRttDecoders(unittest.TestCase):
    def test_ansi_incremental_sgr_and_256_colors(self) -> None:
        st = AnsiStyleState()
        s1 = parse_ansi_segments("\x1b[32;1m[OK]\x1b[", st, is_dark=True)
        self.assertEqual([(seg[0], seg[3]) for seg in s1], [("[OK]", True)])
        self.assertIsNotNone(s1[0][1])

        s2 = parse_ansi_segments("0m normal \x1b[38;2;10;20;30mRGB\x1b[2J!", st, is_dark=True)
        self.assertEqual("".join(seg[0] for seg in s2), " normal RGB!")
        rgb_seg = [seg for seg in s2 if seg[0] == "RGB"][0]
        self.assertEqual(rgb_seg[1], "#0a141e")

    def test_justfloat_autodetect_partial_chunks_and_midstream_resync(self) -> None:
        dec = RttStreamDecoder("justfloat")
        # Prepend truncated mid-stream junk ending with tail before real 3-channel frames
        junk_head = struct.pack("<2f4s", 99.0, -99.0, b"\x00\x00\x80\x7f")
        f1 = struct.pack("<3f4s", 1.5, -2.25, 3.0, b"\x00\x00\x80\x7f")
        f2 = struct.pack("<3f4s", 4.5, 5.25, -6.0, b"\x00\x00\x80\x7f")
        blob = junk_head + f1 + f2

        out = []
        for idx in range(0, len(blob), 3):  # Arbitrary 3-byte slices crossing float/tail boundaries!
            out.extend(dec.feed(blob[idx : idx + 3]))

        self.assertEqual(dec.active_channels, 3)
        self.assertGreaterEqual(len(out), 2)
        self.assertAlmostEqual(out[-2][0][0], 1.5, places=5)
        self.assertAlmostEqual(out[-2][0][1], -2.25, places=5)
        self.assertAlmostEqual(out[-1][0][2], -6.0, places=5)

    def test_fixed_struct_with_sync_header(self) -> None:
        dec = RttStreamDecoder("fixed", channels=2, dtype="i16", sync_header=b"\xaa\x55")
        pkt1 = b"\xaa\x55" + struct.pack("<2h", -1234, 5678)
        pkt2 = b"\xaa\x55" + struct.pack("<2h", 42, -99)
        stream = b"\x00\xff\x11" + pkt1 + b"\xaa\x00" + pkt2
        frames = []
        for i in range(0, len(stream), 2):
            frames.extend(dec.feed(stream[i : i + 2]))
        self.assertEqual([f[0] for f in frames], [[-1234.0, 5678.0], [42.0, -99.0]])


class TestJLinkAndMockRtt(unittest.TestCase):
    def test_jlink_backend_rtt_lifecycle_and_disconnect_cleanup(self) -> None:
        be = JLinkBackend()
        fake = _FakeJLinkRttDriver()
        be._jlink = fake
        be._connected = True

        tr = create_rtt_transport(be)
        self.assertIsInstance(tr, JLinkRttTransport)
        cb = tr.start(0x2000_4000)
        self.assertEqual(fake.started_with, 0x2000_4000)
        self.assertEqual(len(cb.up_buffers), 2)
        self.assertEqual(cb.up_buffers[1].name, "Wave")
        self.assertEqual(tr.read_up(0, 64), b"\x1b[32mOK\r\n")
        self.assertEqual(tr.write_down(0, b"ver\r\n"), 5)
        self.assertEqual(bytes(fake.down_written[0]), b"ver\r\n")

        be.disconnect()
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(fake.closed, 1)

    def test_mock_backend_rtt_commands_and_stream(self) -> None:
        mb = MockBackend()
        mb.connect()
        tr = create_rtt_transport(mb)
        self.assertIsInstance(tr, SwdRttTransport)
        cb = tr.start()  # Auto SRAM scan!
        self.assertEqual(cb.cb_addr, MockBackend._RTT_CB_ADDR)
        self.assertGreaterEqual(len(cb.up_buffers), 2)

        tr.write_down(0, b"ping\r\n")
        up0 = tr.read_up(0, 4096).decode("utf-8", errors="replace")
        self.assertIn("PONG", up0)

        mb.tick()
        dec = RttStreamDecoder("justfloat")
        frames = dec.feed(tr.read_up(1, 4096))
        self.assertGreaterEqual(len(frames), 1)
        self.assertEqual(len(frames[0][0]), 3)
        mb.disconnect()


class TestQtRttIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_cfg = tempfile.TemporaryDirectory()
        cls._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = cls._tmp_cfg.name
        cls.app = _get_app()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = cls._old_xdg
        cls._tmp_cfg.cleanup()

    def test_main_window_rtt_terminal_and_virtual_wave_stream(self) -> None:
        app = self.app
        win = LiveDebugMainWindow(theme_override="dark")
        win.cfg["animations"] = False
        try:
            # Clean default startup contains no stale RTT window
            self.assertEqual(len(win._all_views(RttTerminalView)), 0)

            win.mock_mode = True
            win._toggle_connect("attach")
            sw = win._spawn_component("rtt")
            self.assertEqual(sw.short_tag, "RTT1")
            rv: RttTerminalView = sw.content
            self.assertTrue(rv.start_rtt())
            rv.stream_chk.setChecked(True)

            # Send ping command over Down#0 and wait for Up#0 log + Up#1 wave stream
            rv.cmd_edit.setText("ping")
            rv.send_command()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                app.processEvents()
                win.backend.tick()
                has_pong = "PONG" in rv.term_edit.toPlainText()
                has_stream = any(w.var.name == "rtt.ch0" and w.sample_count > 1 for w in win.watch)
                if has_pong and has_stream:
                    break
                time.sleep(0.02)

            txt = rv.term_edit.toPlainText()
            self.assertIn("SEGGER RTT", txt)
            self.assertIn("PONG", txt)

            # Keyword filter narrows view cleanly without destroying buffered lines, and clears cleanly
            rv.filter_edit.setText("PONG")
            app.processEvents()
            self.assertIn("PONG", rv.term_edit.toPlainText())
            self.assertNotIn("WaveStream", rv.term_edit.toPlainText())
            rv.filter_edit.clear()
            app.processEvents()
            self.assertIn("SEGGER RTT", rv.term_edit.toPlainText())

            # Theme switch re-renders ANSI terminal safely
            win.cfg.update(LIGHT_THEME)
            win._apply_cfg()
            app.processEvents()
            win.cfg.update(DARK_THEME)
            win._apply_cfg()
            app.processEvents()

            # Up/Down arrow history navigation
            QTest.keyClick(rv.cmd_edit, Qt.Key_Up)
            self.assertEqual(rv.cmd_edit.text(), "ping")
            QTest.keyClick(rv.cmd_edit, Qt.Key_Down)
            self.assertEqual(rv.cmd_edit.text(), "")

            rtt_items = {w.var.name: w for w in win.watch if w.var.name.startswith("rtt.")}
            self.assertIn("rtt.ch0", rtt_items)
            self.assertIn("rtt.ch1", rtt_items)
            self.assertIn("rtt.ch2", rtt_items)
            self.assertTrue(getattr(rtt_items["rtt.ch0"], "_rtt_stream", False))
            self.assertGreater(rtt_items["rtt.ch0"].sample_count, 1)

            # Virtual RTT channels must never enter SWD RAM polling plan
            roots, _children = win._live_watch_vars_locked()
            self.assertFalse(any(v.name.startswith("rtt.") for v in roots))

            # Window number reuses cleanly after close & state dump roundtrips
            st = rv.dump_state()
            self.assertTrue(st["stream_enabled"])
            win._close_component_window(sw.win_id)
            self.assertEqual(len(win._all_views(RttTerminalView)), 0)
            self.assertFalse(rv._running)

            sw2 = win._spawn_component("rtt", state=st)
            self.assertEqual(sw2.short_tag, "RTT1")
            win._close_component_window(sw2.win_id)
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
