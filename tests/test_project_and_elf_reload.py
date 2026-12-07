"""Tests for #17 ELF auto-watch hot-reload and portable .livedebug project profiles."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from live_debug.backend import Var
from live_debug.core import (
    build_initial_config,
    load_project_file,
    refine_vars_with_dwarf,
    resolve_var,
    save_config,
    save_project_file,
)
from live_debug.elfsyms import infer_dtype, list_symbols, load_dwarf_types
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import SettingsDialog, TargetPopover
from live_debug.qt_mem_svd import SvdPeripheralView

_MINIMAL_SVD_XML = """<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.3">
  <name>ProjTestMCU</name>
  <peripherals>
    <peripheral>
      <name>GPIOX</name>
      <baseAddress>0x40020000</baseAddress>
      <registers>
        <register>
          <name>ODR</name>
          <addressOffset>0x14</addressOffset>
          <resetValue>0x00000000</resetValue>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _spin_until(cond, timeout_s: float = 4.0) -> bool:
    app = _ensure_app()
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


def _compile_elf(src_code: str, out_elf: Path) -> None:
    c_file = out_elf.with_suffix(".c")
    c_file.write_text(src_code, encoding="utf-8")
    subprocess.run(
        ["gcc", "-gdwarf-4", "-O0", "-no-pie", str(c_file), "-o", str(out_elf)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


_ELF_SRC_V1 = """
#include <stdint.h>
typedef struct {
    float speed;
    float iq;
    int32_t flags;
} MotorState;

volatile float g_pad_before[4] = {1.0f, 2.0f, 3.0f, 4.0f};
volatile MotorState g_motor = {12.5f, 3.25f, 0x5A};
volatile int32_t g_counter = 100;
volatile int32_t g_ephemeral = 77;

int main(void) {
    return (int)g_motor.iq + g_counter + g_ephemeral + (int)g_pad_before[0];
}
"""

_ELF_SRC_V2 = """
#include <stdint.h>
typedef struct {
    float speed;
    float offset_extra;
    float iq;
    int32_t flags;
} MotorState;

volatile float g_pad_before[64] = {1.0f};
volatile MotorState g_motor = {12.5f, 0.5f, 3.25f, 0x5A};
volatile int32_t g_counter = 200;

int main(void) {
    return (int)g_motor.iq + g_counter + (int)g_pad_before[0];
}
"""

_ELF_SRC_V3 = """
#include <stdint.h>
typedef struct {
    float speed;
    float offset_extra;
    float iq;
    int32_t flags;
} MotorState;

volatile float g_pad_before[64] = {1.0f};
volatile MotorState g_motor = {12.5f, 0.5f, 3.25f, 0x5A};
volatile int32_t g_counter = 300;
volatile int32_t g_ephemeral = 99;

int main(void) {
    return (int)g_motor.iq + g_counter + g_ephemeral + (int)g_pad_before[0];
}
"""


class TestProjectProfileSerialization(unittest.TestCase):
    def test_portable_relative_paths_across_directory_move(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = root / "workspace_a"
            (ws_a / "build").mkdir(parents=True)
            (ws_a / "svd").mkdir(parents=True)
            (ws_a / "cad").mkdir(parents=True)
            (ws_a / "projects").mkdir(parents=True)
            elf_a = ws_a / "build" / "fw.elf"
            svd_a = ws_a / "svd" / "chip.svd"
            stl_a = ws_a / "cad" / "drone.stl"
            elf_a.write_bytes(b"\x7fELF")
            svd_a.write_text("<device/>", encoding="utf-8")
            stl_a.write_bytes(b"solid test")

            snap = {
                "name": "foc_test",
                "target": {"elf": str(elf_a), "device": "STM32F407IG", "speed": 4000, "poll_ms": 2.0, "mock": False},
                "watch": [{"name": "g_motor", "addr": 0x2000_0000, "size": 12, "dtype": "u8", "count": 12, "fmt": "hex"}],
                "windows": [
                    {"win_id": "svd-1", "kind": "svd", "state": {"svd_path": str(svd_a)}},
                    {"win_id": "pose-1", "kind": "pose", "state": {"pose_objects": [{"file": str(stl_a)}]}},
                ],
            }
            proj_a = ws_a / "projects" / "foc.livedebug"
            saved = save_project_file(proj_a, snap)
            raw_txt = saved.read_text(encoding="utf-8")
            self.assertIn("../build/fw.elf", raw_txt)
            self.assertIn("../svd/chip.svd", raw_txt)
            self.assertIn("../cad/drone.stl", raw_txt)

            # Move entire project tree to workspace_b -> relative links resolve automatically
            ws_b = root / "workspace_b"
            shutil.move(str(ws_a), str(ws_b))
            loaded = load_project_file(ws_b / "projects" / "foc.livedebug")
            self.assertEqual(loaded["target"]["elf"], str((ws_b / "build" / "fw.elf").resolve()))
            self.assertEqual(loaded["windows"][0]["state"]["svd_path"], str((ws_b / "svd" / "chip.svd").resolve()))
            self.assertEqual(
                loaded["windows"][1]["state"]["pose_objects"][0]["file"],
                str((ws_b / "cad" / "drone.stl").resolve()),
            )

            bad = root / "bad.livedebug"
            bad.write_text('{"foo": 1}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_project_file(bad)


class TestElfHotReloadAndProjectIntegration(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        self.proj_dir = Path(self.tmp.name) / "fw_repo"
        (self.proj_dir / "build").mkdir(parents=True)
        (self.proj_dir / "svd").mkdir(parents=True)
        self.elf_path = self.proj_dir / "build" / "app.elf"
        self.svd_path = self.proj_dir / "svd" / "mock_chip.svd"
        self.svd_path.write_text(_MINIMAL_SVD_XML, encoding="utf-8")
        _compile_elf(_ELF_SRC_V1, self.elf_path)
        self.win: LiveDebugMainWindow | None = None

    def tearDown(self) -> None:
        if self.win is not None:
            self.win.close()
        if self._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        self.tmp.cleanup()

    def test_auto_elf_hot_reload_relocates_vars_children_and_blocks_missing(self) -> None:
        self.win = LiveDebugMainWindow(elf_path=str(self.elf_path), theme_override="dark")
        self.win._elf_debounce_ms = 40
        self.win.show()
        _ensure_app().processEvents()

        # Wait until initial offline DWARF finish populates struct layout on g_motor
        ok_dwarf = _spin_until(
            lambda: (v := next((s for s in self.win.symbols if s.name == "g_motor"), None)) is not None and v.is_struct
        )
        self.assertTrue(ok_dwarf)

        v_motor = resolve_var("g_motor", self.win.symbols)
        v_iq = resolve_var("g_motor.iq", self.win.symbols)
        v_cnt = resolve_var("g_counter", self.win.symbols)
        v_eph = resolve_var("g_ephemeral", self.win.symbols)
        assert v_motor is not None and v_iq is not None and v_cnt is not None and v_eph is not None
        addr_cnt_v1 = v_cnt.addr
        addr_iq_v1 = v_iq.addr

        self.win._add_watch(v_motor)
        self.win._toggle_sub_watch(v_iq)
        it_cnt = self.win._ensure_watch_var(v_cnt)
        it_cnt.set_display_format("hex")
        it_cnt.append_sample(0.1, [100], b"\x64\x00\x00\x00")
        self.win._ensure_watch_var(v_eph)
        v_manual = Var("@20001000", 0x2000_1000, 4, "u32", 1)
        self.win._ensure_watch_var(v_manual)
        self.win._sync_hud_and_views()

        # Expand g_motor in HUD so g_motor.iq enters _child_vars
        self.win.hud.expand_names(["g_motor"])
        self.assertIn("g_motor.iq", self.win._child_vars)
        self.assertEqual(self.win._child_vars["g_motor.iq"].addr, addr_iq_v1)

        # Compile ELF v2 with shifted padding, altered struct field offset, & removed g_ephemeral
        time.sleep(0.03)
        tmp_v2 = self.elf_path.with_suffix(".v2.elf")
        _compile_elf(_ELF_SRC_V2, tmp_v2)
        os.replace(tmp_v2, self.elf_path)

        # Poll file watcher automatically & wait for background debounced hot-reload
        self.win._poll_elf_watch()
        reloaded = _spin_until(
            lambda: (it := self.win._get_watch_item("g_counter")) is not None and it.var.addr != addr_cnt_v1,
            timeout_s=5.0,
        )
        self.assertTrue(reloaded)

        # Inspect reference symbols directly from v2 ELF
        syms2 = [Var(s.name, s.addr, s.size, *infer_dtype(s.name, s.size)) for s in list_symbols(str(self.elf_path))]
        refine_vars_with_dwarf(syms2, load_dwarf_types(str(self.elf_path)))
        exp_cnt2 = resolve_var("g_counter", syms2)
        exp_iq2 = resolve_var("g_motor.iq", syms2)
        assert exp_cnt2 is not None and exp_iq2 is not None
        self.assertNotEqual(exp_iq2.addr, addr_iq_v1)

        it_cnt_after = self.win._get_watch_item("g_counter")
        it_iq_after = self.win._get_watch_item("g_motor.iq")
        it_eph_after = self.win._get_watch_item("g_ephemeral")
        assert it_cnt_after is not None and it_iq_after is not None and it_eph_after is not None
        self.assertEqual(it_cnt_after.var.addr, exp_cnt2.addr)
        self.assertEqual(it_cnt_after.fmt, "hex")
        self.assertEqual(it_cnt_after.sample_count, 1)
        self.assertEqual(it_iq_after.var.addr, exp_iq2.addr)
        self.assertEqual(self.win._child_vars["g_motor.iq"].addr, exp_iq2.addr)
        self.assertTrue(it_eph_after._missing_sym)

        # Missing symbol must not be included in SWD read plan, while manual @20001000 stays active
        _k, all_vars, *_rest = self.win._snapshot_read_plan()
        read_names = {v.name for v in all_vars}
        self.assertNotIn("g_ephemeral", read_names)
        self.assertIn("g_counter", read_names)
        self.assertIn("@20001000", read_names)

        # Rebuild v3 restoring g_ephemeral -> clears _missing_sym cleanly on reload
        _compile_elf(_ELF_SRC_V3, tmp_v2)
        os.replace(tmp_v2, self.elf_path)
        self.assertTrue(self.win.reload_elf_symbols(reason="manual", blocking=True))
        it_eph_v3 = self.win._get_watch_item("g_ephemeral")
        assert it_eph_v3 is not None
        self.assertFalse(it_eph_v3._missing_sym)
        _k3, all_vars3, *_rest3 = self.win._snapshot_read_plan()
        self.assertIn("g_ephemeral", {v.name for v in all_vars3})

    def test_project_file_save_open_and_switch_profiles(self) -> None:
        self.win = LiveDebugMainWindow(elf_path=str(self.elf_path), theme_override="dark")
        self.win.show()
        _ensure_app().processEvents()

        self.assertTrue(
            _spin_until(
                lambda: (v := next((s for s in self.win.symbols if s.name == "g_motor"), None)) is not None and v.is_struct
            )
        )
        v_motor = resolve_var("g_motor", self.win.symbols)
        v_cnt = resolve_var("g_counter", self.win.symbols)
        assert v_motor is not None and v_cnt is not None
        self.win._add_watch(v_motor)
        it_cnt = self.win._ensure_watch_var(v_cnt)
        it_cnt.set_display_format("hex")
        self.win._sync_hud_and_views()
        self.win.hud.expand_names(["g_motor"])

        sw_svd = self.win._spawn_component("svd", state={"svd_path": str(self.svd_path)})
        assert isinstance(sw_svd.content, SvdPeripheralView)
        self.win.cfg["hist_seconds"] = 120.0
        self.win.cfg["archive"] = True
        self.win.cfg["jlink_hss"] = False
        self.win.cfg["auto_reload_elf"] = False

        proj_a = self.proj_dir / "motor_a.livedebug"
        saved_a = self.win.save_project_path(proj_a)
        self.assertEqual(saved_a, proj_a.resolve())
        self.assertEqual(self.win.project_name, "motor_a")
        self.assertIn("[motor_a]", self.win.target_btn.text())

        # Create & save Profile B in Mock mode with different device & XY window
        self.win._apply_target_state({"elf": "", "device": "STM32H743VIT6", "speed": 8000, "poll_ms": 1.0, "mock": True})
        self.win._spawn_component("xy")
        proj_b = self.proj_dir / "mock_b.livedebug"
        self.win.save_project_path(proj_b)
        self.assertEqual(self.win._recent_projects()[0], str(proj_b.resolve()))
        self.win.close()
        self.win = None

        # Cold launch straight from project_path A (matching --project CLI)
        win2 = LiveDebugMainWindow(theme_override="dark", project_path=str(proj_a))
        try:
            win2.show()
            _ensure_app().processEvents()
            self.assertEqual(win2.project_name, "motor_a")
            self.assertFalse(win2.mock_mode)
            self.assertEqual(win2.elf_path, str(self.elf_path.resolve()))
            self.assertEqual(win2.cfg["hist_seconds"], 120.0)
            self.assertTrue(win2.cfg["archive"])
            self.assertFalse(win2.cfg["jlink_hss"])
            self.assertFalse(win2.cfg["auto_reload_elf"])
            it_cnt2 = win2._get_watch_item("g_counter")
            assert it_cnt2 is not None
            self.assertEqual(it_cnt2.fmt, "hex")
            self.assertIn("g_motor", win2.hud.expanded_names())
            svds = win2._all_views(SvdPeripheralView)
            self.assertEqual(len(svds), 1)
            self.assertEqual(Path(svds[0].svd_path).resolve(), self.svd_path.resolve())

            # Switch live to Profile B -> MockBackend mode & device H743 restored
            self.assertTrue(win2.open_project_path(proj_b))
            self.assertTrue(win2.mock_mode)
            self.assertEqual(win2.device_name, "STM32H743VIT6")
            self.assertEqual(win2.project_name, "mock_b")
        finally:
            win2.close()

    def test_target_popover_and_settings_project_elf_controls(self) -> None:
        self.win = LiveDebugMainWindow(elf_path=str(self.elf_path), theme_override="dark")
        reloaded_calls: list[dict] = []
        opened_calls: list[str | None] = []
        pop = TargetPopover(
            self.win,
            get_state=lambda: {
                "elf": self.win.elf_path,
                "device": self.win.device_name,
                "speed": self.win.speed_khz,
                "poll_ms": self.win.poll_ms,
                "mock": False,
                "auto_reload_elf": True,
            },
            on_apply=self.win._apply_target_state,
            last_dir=self.win._last_dir,
            remember_dir=self.win._remember_dir,
            active_project=str(self.proj_dir / "demo.livedebug"),
            recent_projects=[str(self.proj_dir / "demo.livedebug")],
            on_open_project=lambda p: opened_calls.append(p) or False,
            on_reload_elf=lambda st: reloaded_calls.append(st),
        )
        try:
            self.assertEqual(pop.proj_lbl.text(), "demo.livedebug")
            self.assertTrue(pop.auto_reload_chk.isChecked())
            self.assertTrue(pop.reload_elf_btn.isEnabled())
            pop.auto_reload_chk.setChecked(False)
            pop.reload_elf_btn.click()
            self.assertEqual(len(reloaded_calls), 1)
            self.assertFalse(reloaded_calls[0]["auto_reload_elf"])
            pop._finish()
            self.assertFalse(self.win.cfg["auto_reload_elf"])
        finally:
            pop.close()

        dlg = SettingsDialog(self.win, self.win.cfg, self.win._apply_cfg, self.win._log)
        try:
            self.assertFalse(dlg.auto_reload_elf_chk.isChecked())
            dlg.auto_reload_elf_chk.setChecked(True)
            dlg._apply()
            self.assertTrue(self.win.cfg["auto_reload_elf"])
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
