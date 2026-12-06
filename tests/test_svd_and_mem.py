"""Tests for #16 CMSIS-SVD peripheral registers view & raw Memory Hex Dump view."""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMenu

from live_debug.backend import MockBackend, Var
from live_debug.core import DARK_THEME, LIGHT_THEME
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_mem_svd import MemoryHexView, SvdPeripheralView
from live_debug.svd import (
    apply_field_write,
    build_mock_svd_device,
    discover_svd_files,
    extract_field,
    format_field_value,
    load_svd_file,
    parse_hex_or_int,
    parse_svd_xml,
)


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


_CUSTOM_SVD_XML = """<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.3">
  <name>TestMCU_SVD</name>
  <version>2.0</version>
  <description>Custom SVD parser feature test</description>
  <cpu><name>CM4</name></cpu>
  <size>32</size>
  <peripherals>
    <peripheral>
      <name>TIMA</name>
      <groupName>TIM</groupName>
      <description>Base timer A</description>
      <baseAddress>0x40000000</baseAddress>
      <registers>
        <register>
          <name>CTRL</name>
          <description>Timer control</description>
          <addressOffset>0x00</addressOffset>
          <resetValue>0x00000010</resetValue>
          <fields>
            <field>
              <name>EN</name>
              <description>Enable bit (offset+width)</description>
              <bitOffset>0</bitOffset>
              <bitWidth>1</bitWidth>
            </field>
            <field>
              <name>MODE</name>
              <description>Mode selector (lsb+msb)</description>
              <lsb>1</lsb>
              <msb>2</msb>
              <enumeratedValues>
                <enumeratedValue><name>STOP</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>ONE_SHOT</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>CONT</name><value>2</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field>
              <name>PSC</name>
              <description>Prescaler (bitRange)</description>
              <bitRange>[7:4]</bitRange>
            </field>
            <field>
              <name>RO_TAG</name>
              <description>Read-only field</description>
              <bitOffset>8</bitOffset>
              <bitWidth>4</bitWidth>
              <access>read-only</access>
            </field>
          </fields>
        </register>
        <register derivedFrom="CTRL">
          <name>CTRL_SHADOW</name>
          <addressOffset>0x04</addressOffset>
        </register>
        <register>
          <name>CMD_WO</name>
          <description>Write-only strobe</description>
          <addressOffset>0x08</addressOffset>
          <access>write-only</access>
        </register>
        <register>
          <name>RX_DATA</name>
          <description>Read clears RX flag</description>
          <addressOffset>0x0C</addressOffset>
          <readAction>clear</readAction>
          <fields>
            <field><name>DATA</name><bitOffset>0</bitOffset><bitWidth>8</bitWidth></field>
          </fields>
        </register>
        <register>
          <dim>2</dim>
          <dimIncrement>4</dimIncrement>
          <dimIndex>A,B</dimIndex>
          <name>VAL_%s</name>
          <addressOffset>0x10</addressOffset>
        </register>
        <cluster>
          <dim>2</dim>
          <dimIncrement>0x10</dimIncrement>
          <dimIndex>0,1</dimIndex>
          <name>CH%s</name>
          <addressOffset>0x40</addressOffset>
          <register>
            <name>CFG</name>
            <addressOffset>0x00</addressOffset>
          </register>
        </cluster>
      </registers>
    </peripheral>
    <peripheral derivedFrom="TIMA">
      <name>TIMB</name>
      <description>Derived timer B</description>
      <baseAddress>0x40001000</baseAddress>
    </peripheral>
  </peripherals>
</device>
"""


class TestSvdParserAndCodec(unittest.TestCase):
    def test_parse_svd_features_and_rmw_codec(self) -> None:
        dev = parse_svd_xml(_CUSTOM_SVD_XML)
        self.assertEqual(dev.name, "TestMCU_SVD")
        self.assertEqual(dev.cpu_name, "CM4")
        self.assertEqual([p.name for p in dev.peripherals], ["TIMA", "TIMB"])

        tima, timb = dev.peripherals
        self.assertEqual(tima.base_address, 0x4000_0000)
        self.assertEqual(timb.base_address, 0x4000_1000)
        self.assertEqual(len(timb.registers), len(tima.registers))

        regs = {r.name: r for r in tima.registers}
        self.assertIn("CTRL", regs)
        self.assertIn("CTRL_SHADOW", regs)
        self.assertEqual(regs["CTRL_SHADOW"].addr, 0x4000_0004)
        self.assertEqual(regs["CTRL_SHADOW"].reset_value, 0x10)
        self.assertEqual(len(regs["CTRL_SHADOW"].fields), 4)

        self.assertFalse(regs["CMD_WO"].readable)
        self.assertTrue(regs["CMD_WO"].writable)
        self.assertTrue(regs["RX_DATA"].has_read_side_effect)
        self.assertEqual(regs["RX_DATA"].read_action, "clear")

        self.assertEqual(regs["VAL_A"].addr, 0x4000_0010)
        self.assertEqual(regs["VAL_B"].addr, 0x4000_0014)
        self.assertEqual(regs["CH0_CFG"].addr, 0x4000_0040)
        self.assertEqual(regs["CH1_CFG"].addr, 0x4000_0050)
        self.assertEqual(
            [r.addr for r in timb.registers if r.name == "CH1_CFG"],
            [0x4000_1050],
        )

        flds = {f.name: f for f in regs["CTRL"].fields}
        self.assertEqual((flds["EN"].bit_offset, flds["EN"].bit_width), (0, 1))
        self.assertEqual((flds["MODE"].bit_offset, flds["MODE"].bit_width), (1, 2))
        self.assertEqual((flds["PSC"].bit_offset, flds["PSC"].bit_width), (4, 4))
        self.assertEqual(flds["RO_TAG"].access, "RO")
        self.assertEqual(flds["MODE"].enums[2], "CONT")

        # Bitfield extract + RMW write preserves untouched bits
        val = 0x1234_00A5  # EN=1, MODE=2 (bits 2:1 = 10 -> 0b101 = 5), PSC=0xA
        self.assertEqual(extract_field(val, flds["EN"]), 1)
        self.assertEqual(extract_field(val, flds["MODE"]), 2)
        self.assertEqual(extract_field(val, flds["PSC"]), 0xA)

        updated = apply_field_write(val, flds["PSC"], 0x3, 32)
        self.assertEqual(updated, 0x1234_0035)
        self.assertEqual(format_field_value(2, flds["MODE"]), "CONT (2)")
        self.assertEqual(parse_hex_or_int("CONT (2)", flds["MODE"].enums), 2)
        self.assertEqual(parse_hex_or_int("0x3F"), 0x3F)
        self.assertEqual(parse_hex_or_int("0b1010"), 10)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.svd"
            p.write_text(_CUSTOM_SVD_XML, encoding="utf-8")
            loaded = load_svd_file(p)
            self.assertEqual(loaded.name, "TestMCU_SVD")

    def test_mock_svd_device_matches_backend(self) -> None:
        dev = build_mock_svd_device()
        self.assertEqual([p.name for p in dev.peripherals], ["GPIOA", "RCC", "TIM1", "USART1"])
        tim1 = next(p for p in dev.peripherals if p.name == "TIM1")
        t_regs = {r.name: r for r in tim1.registers}
        self.assertEqual(t_regs["CR1"].addr, 0x4001_0000)
        self.assertEqual(t_regs["CNT"].addr, 0x4001_0024)
        self.assertEqual(t_regs["CCR1"].addr, 0x4001_0034)
        self.assertEqual(t_regs["CCR2"].addr, 0x4001_0038)
        usart1 = next(p for p in dev.peripherals if p.name == "USART1")
        dr = next(r for r in usart1.registers if r.name == "DR")
        self.assertTrue(dr.has_read_side_effect)

    def test_discover_svd_files_prioritizes_recent_and_device_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "ARMv6M.svd"
            stub.write_text("x\n", encoding="utf-8")  # <256B Ozone stub must be filtered
            f407 = root / "STM32F407.svd"
            f401 = root / "STM32F401.svd"
            rec_dir = root / "rec"
            rec_dir.mkdir()
            custom = rec_dir / "CustomMCU.svd"
            for f in (f407, f401, custom):
                f.write_text(_CUSTOM_SVD_XML, encoding="utf-8")

            res = discover_svd_files(
                device_hint="STM32F407IG",
                recent_paths=[str(custom)],
                _scan_dirs=[root],
            )
            labels = [lbl for lbl, _ in res]
            paths = [p for _, p in res]
            self.assertNotIn(str(stub.resolve()), paths)
            self.assertTrue(labels[0].startswith("最近 · CustomMCU.svd"))
            self.assertTrue(labels[1].startswith("匹配 · STM32F407.svd"))
            self.assertEqual(Path(paths[2]).name, "STM32F401.svd")
            self.assertFalse(labels[2].startswith("匹配"))


class TestSvdPeripheralViewWithMockBackend(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {**DARK_THEME, "theme": "dark", "last_dir_svd": self.tmp.name, "last_dir_csv": self.tmp.name}
        self.be = MockBackend()
        self.be.connect("attach")
        self.logs: list[tuple[str, str]] = []
        self.jumps: list[tuple[int, str]] = []
        self.view = SvdPeripheralView(
            get_cfg=lambda: self.cfg,
            is_connected=lambda: self.be.connected,
            read_mem=self.be.read,
            write_mem=self.be.write,
            last_dir=lambda _k: self.tmp.name,
            remember_dir=lambda _p, _k: None,
            log_fn=lambda m, lvl: self.logs.append((m, lvl)),
            on_jump_mem=lambda addr, lbl: self.jumps.append((addr, lbl)),
        )

    def tearDown(self) -> None:
        self.view.cleanup()
        self.view.close()
        self.be.disconnect()
        self.tmp.cleanup()

    def _select_periph(self, name: str) -> None:
        for i in range(self.view.periph_list.count()):
            it = self.view.periph_list.item(i)
            per = it.data(Qt.UserRole)
            if per is not None and per.name == name:
                self.view.periph_list.setCurrentRow(i)
                return
        raise AssertionError(f"Peripheral {name} not found")

    def test_side_effect_guard_and_rmw_writes(self) -> None:
        # Select USART1 -> DR has readAction="clear" and must be skipped on default refresh
        self._select_periph("USART1")
        usart1 = self.view.current_peripheral()
        assert usart1 is not None
        dr = next(r for r in usart1.registers if r.name == "DR")
        sr = next(r for r in usart1.registers if r.name == "SR")

        self.view._reg_values.clear()
        self.view.refresh_registers()
        self.assertIn(sr.addr, self.view._reg_values)
        self.assertNotIn(dr.addr, self.view._reg_values)
        self.assertIn("安全跳过 1 个读副作用寄存器", self.view.status_lbl.text())

        # Explicit single register read must read DR cleanly
        dr_val = self.view.read_single_register(dr)
        self.view._repaint_tree_values()
        self.assertEqual(dr_val, 0x41)
        self.assertEqual(self.view._reg_values[dr.addr], 0x41)

        # Bitfield RMW on TIM1.CR1 (toggle CEN without clobbering DIR)
        self._select_periph("TIM1")
        tim1 = self.view.current_peripheral()
        assert tim1 is not None
        cr1 = next(r for r in tim1.registers if r.name == "CR1")
        cen = next(f for f in cr1.fields if f.name == "CEN")
        dir_f = next(f for f in cr1.fields if f.name == "DIR")
        self.assertTrue(self.view.write_field_value(cr1, dir_f, 1))
        self.assertTrue(self.view.write_field_value(cr1, cen, 0))
        raw_cr1 = struct.unpack("<I", self.be.read(cr1.addr, 4))[0]
        self.assertEqual(raw_cr1 & 0x11, 0x10)
        # Re-enable CEN and confirm delta value + highlight recorded
        self.assertTrue(self.view.write_field_value(cr1, cen, 1))
        raw_cr1 = struct.unpack("<I", self.be.read(cr1.addr, 4))[0]
        self.assertEqual(raw_cr1 & 0x11, 0x11)
        self.assertEqual(self.view._prev_values[cr1.addr] & 0x11, 0x10)

        # Enum bitfield RMW on GPIOA.MODER.MODER0 preserves MODER1 (0x04) & upper reset bits (0xA8000000)
        self._select_periph("GPIOA")
        gpioa = self.view.current_peripheral()
        assert gpioa is not None
        moder = next(r for r in gpioa.registers if r.name == "MODER")
        moder0 = next(f for f in moder.fields if f.name == "MODER0")
        self.assertTrue(self.view.write_field_value(moder, moder0, 2))
        raw_moder = struct.unpack("<I", self.be.read(moder.addr, 4))[0]
        self.assertEqual(raw_moder, 0xA800_0006)

        # Search narrows list cleanly
        self.view.search_edit.setText("AHB1ENR")
        self.assertEqual(self.view.periph_list.count(), 1)
        self.assertEqual(self.view.periph_list.item(0).data(Qt.UserRole).name, "RCC")

        # Jump-to-memory callback
        self.view._on_jump_mem(moder.addr, moder.name)
        self.assertEqual(self.jumps, [(moder.addr, "MODER")])

    def test_wo_register_is_never_auto_read(self) -> None:
        dev = parse_svd_xml(_CUSTOM_SVD_XML)
        self.view.set_device(dev, label="Custom")
        tima = self.view.current_peripheral()
        assert tima is not None
        wo_reg = next(r for r in tima.registers if r.name == "CMD_WO")
        self.assertFalse(wo_reg.readable)
        self.assertIsNone(self.view.read_single_register(wo_reg))
        self.assertNotIn(wo_reg.addr, self.view._reg_values)

    def test_svd_dropdown_pick_import_cancel_and_opaque_attr(self) -> None:
        # Opaque flag set outside paintEvent based on bg_win_opacity
        self.assertTrue(self.view.testAttribute(Qt.WA_OpaquePaintEvent))
        self.cfg["bg_win_opacity"] = 80
        self.view.apply_theme()
        self.assertFalse(self.view.testAttribute(Qt.WA_OpaquePaintEvent))
        self.cfg["bg_win_opacity"] = 100
        self.view.apply_theme()
        self.assertTrue(self.view.testAttribute(Qt.WA_OpaquePaintEvent))

        ext_svd = Path(self.tmp.name) / "TestBoard.svd"
        ext_svd.write_text(_CUSTOM_SVD_XML, encoding="utf-8")
        self.view.refresh_svd_choices(_scan_dirs=[self.tmp.name])

        self.assertEqual(self.view.svd_cb.itemData(0), ("mock", ""))
        last_idx = self.view.svd_cb.count() - 1
        self.assertEqual(self.view.svd_cb.itemData(last_idx), ("browse", ""))

        # Selecting discovered file entry switches SVD & records recent_svds
        file_idx = next(
            i for i in range(self.view.svd_cb.count())
            if isinstance(self.view.svd_cb.itemData(i), tuple)
            and self.view.svd_cb.itemData(i)[0] == "file"
            and Path(self.view.svd_cb.itemData(i)[1]).name == "TestBoard.svd"
        )
        self.view._on_svd_picked(file_idx)
        self.assertFalse(self.view.use_mock_svd)
        self.assertEqual(self.view.device.name, "TestMCU_SVD")
        self.assertEqual(self.cfg.get("recent_svds", [])[0], str(ext_svd.resolve()))

        # Canceling browse dialog reverts selection back to the loaded file
        browse_idx = self.view.svd_cb.count() - 1
        with patch("live_debug.qt_mem_svd.ask_open_file", return_value=""):
            self.view._on_svd_picked(browse_idx)
        cur_data = self.view.svd_cb.currentData()
        self.assertEqual(cur_data[0], "file")

        # Switching back to built-in Mock entry restores Demo SVD
        self.view._on_svd_picked(0)
        self.assertTrue(self.view.use_mock_svd)
        self.assertEqual(self.view.device.name, "STM32F407_Demo")


class TestMemoryHexView(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {**DARK_THEME, "theme": "dark", "last_dir_csv": self.tmp.name}
        self.be = MockBackend()
        self.be.connect("attach")
        self.logs: list[tuple[str, str]] = []
        self.view = MemoryHexView(
            get_cfg=lambda: self.cfg,
            is_connected=lambda: self.be.connected,
            read_mem=self.be.read,
            write_mem=self.be.write,
            get_symbols=lambda: dict(self.be.symbols),
            resolve_ptr_addr=lambda v: (
                struct.unpack("<I", self.be.read(v.addr, 4))[0] if v.is_ptr else None
            ),
            last_dir=lambda _k: self.tmp.name,
            remember_dir=lambda _p, _k: None,
            log_fn=lambda m, lvl: self.logs.append((m, lvl)),
        )

    def tearDown(self) -> None:
        self.view.cleanup()
        self.view.close()
        self.be.disconnect()
        self.tmp.cleanup()

    def test_jump_widths_delta_edit_and_export(self) -> None:
        # Symbol dropdown contains both demo_ptr and dereferenced *demo_ptr
        combo_items = [self.view.sym_cb.itemText(i) for i in range(self.view.sym_cb.count())]
        self.assertTrue(any(t.startswith("demo_ptr (0x20000800)") for t in combo_items))
        self.assertTrue(any(t.startswith("*demo_ptr -> 0x200003C0") for t in combo_items))

        # Jump to demo_pid (Kp = 1.2f -> 0x3F99999A LE: 9A 99 99 3F)
        self.view.jump_to(0x2000_03C0, "demo_pid")
        self.assertEqual(self.view.hex_table.columnCount(), 18)
        self.assertEqual(self.view.hex_table.item(0, 1).text(), "9A")
        self.assertEqual(self.view.hex_table.item(0, 4).text(), "3F")

        # Switch width to 32-bit -> first cell reads 3F99999A
        idx_32 = self.view.width_cb.findData(4)
        self.view.width_cb.setCurrentIndex(idx_32)
        self.assertEqual(self.view.hex_table.columnCount(), 6)
        self.assertEqual(self.view.hex_table.item(0, 1).text(), "3F99999A")

        # Inline cell edit writes back to MockBackend and flags diff
        self.view.hex_table.item(0, 1).setText("40000000")
        raw = self.be.read(0x2000_03C0, 4)
        self.assertEqual(struct.unpack("<f", raw)[0], 2.0)
        self.assertIn("变动 4 字节", self.view.info_lbl.text())

        # Delta highlight on direct backend change
        self.be.write(0x2000_03C4, b"\xAA\xBB\xCC\xDD")
        self.view.refresh_memory()
        self.assertEqual(self.view.hex_table.item(0, 2).text(), "DDCCBBAA")
        self.assertGreater(self.view.hex_table.item(0, 2).background().color().alpha(), 0)

        # Export .bin and .txt snapshots
        bin_out = str(Path(self.tmp.name) / "snap.bin")
        with patch("live_debug.qt_mem_svd.ask_save_file", return_value=bin_out):
            self.view.export_snapshot()
        self.assertEqual(len(Path(bin_out).read_bytes()), 256)

        txt_out = str(Path(self.tmp.name) / "snap.txt")
        with patch("live_debug.qt_mem_svd.ask_save_file", return_value=txt_out):
            self.view.export_snapshot()
        txt_content = Path(txt_out).read_text(encoding="utf-8")
        self.assertIn("0x200003C0", txt_content)
        self.assertIn("40000000", txt_content)


class TestMainWindowSvdMemIntegration(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        self.win = LiveDebugMainWindow()
        self.win.mock_mode = True

    def tearDown(self) -> None:
        self.win.close()
        if self._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        self.tmp.cleanup()

    def test_spawn_connect_hud_jump_theme_preset_and_cleanup(self) -> None:
        # Spawn svd & mem components cleanly
        sw_svd = self.win._spawn_component("svd")
        sw_mem = self.win._spawn_component("mem")
        self.assertEqual(sw_svd.short_tag, "SVD1")
        self.assertEqual(sw_mem.short_tag, "内存1")
        svd_view: SvdPeripheralView = sw_svd.content
        mem_view: MemoryHexView = sw_mem.content

        # Connect Mock -> open SVD/Mem views auto-refresh & populate symbol dropdown
        self.win._toggle_connect()
        self.assertTrue(self.win._backend_connected())
        self.assertGreater(len(svd_view._reg_values), 0)
        self.assertGreater(len(mem_view._cur_bytes), 0)
        self.assertTrue(
            any(
                "*demo_ptr -> 0x200003C0" in mem_view.sym_cb.itemText(i)
                for i in range(mem_view.sym_cb.count())
            )
        )

        # HUD extra context menu supports scalar, struct, and pointer inspect in memory
        menu_struct = QMenu()
        v_struct = Var("demo_pid", 0x2000_03C0, 32, "struct", 1, is_struct=True)
        self.win._populate_hud_extra_menu(menu_struct, v_struct)
        struct_texts = [a.text() for a in menu_struct.actions() if a.text()]
        self.assertIn("🧱 在内存监视中查看", struct_texts)
        self.assertFalse(any("波形" in t for t in struct_texts))

        menu_ptr = QMenu()
        v_ptr = self.win.backend.symbols["demo_ptr"]
        self.win._populate_hud_extra_menu(menu_ptr, v_ptr)
        ptr_texts = [a.text() for a in menu_ptr.actions() if a.text()]
        self.assertIn("🧱 在内存监视中查看", ptr_texts)
        self.assertIn("📍 查看指针自身地址", ptr_texts)

        # Inspect pointer target resolves to demo_pid (0x2000_03C0), not ptr address (0x2000_0800)
        self.win._inspect_var_memory(v_ptr)
        self.assertEqual(mem_view.base_addr, 0x2000_03C0)

        # Jump from SVD register context hook focuses mem view at MMIO address
        tim1 = next(p for p in svd_view.device.peripherals if p.name == "TIM1")
        cnt_reg = next(r for r in tim1.registers if r.name == "CNT")
        self.win._jump_to_memory(cnt_reg.addr, cnt_reg.name)
        self.assertEqual(mem_view.base_addr, cnt_reg.addr)

        # Theme switch works across svd and mem subwindows without error
        self.win.cfg.update({**LIGHT_THEME, "theme": "light", "theme_id": "catppuccin_latte"})
        self.win._apply_cfg()
        self.win.cfg.update({**DARK_THEME, "theme": "dark", "theme_id": "midnight_aurora"})
        self.win._apply_cfg()

        # Preset save + restore preserves svd & mem windows
        svd_view.auto_chk.setChecked(True)
        mem_view.auto_chk.setChecked(True)
        self.win._save_workspace_preset(
            "svd_mem_preset",
            {
                "elf": "",
                "device": "STM32F407IG",
                "speed": 4000,
                "poll_ms": 4.0,
                "mock": True,
            },
        )
        self.assertIn("svd_mem_preset", self.win.cfg["presets"])

        # Disconnect stops auto-poll timers cleanly
        self.win._toggle_connect()
        self.assertFalse(self.win._backend_connected())
        self.assertFalse(svd_view.auto_chk.isChecked())
        self.assertFalse(mem_view.auto_chk.isChecked())
        self.assertFalse(svd_view._poll_timer.isActive())
        self.assertFalse(mem_view._poll_timer.isActive())

        # Restoring preset spawns restored svd & mem windows
        self.win._apply_workspace_preset("svd_mem_preset")
        kinds = [sw.kind for sw in self.win.stage.windows]
        self.assertIn("svd", kinds)
        self.assertIn("mem", kinds)


if __name__ == "__main__":
    unittest.main()
