"""Tests for #15 MCU Reset (Run/Halt), ELF PC/LR symbolication, and HardFault one-click diagnosis."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from live_debug.backend import JLinkBackend, MockBackend, Var
from live_debug.elfsyms import list_symbols, load_code_resolver
from live_debug.fault import analyze_fault_snapshot
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_mem_svd import MemoryHexView


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _compile_test_elf(out_elf: Path, dwarf_flag: str = "-gdwarf-4") -> tuple[Path, Path]:
    c_file = out_elf.with_suffix(".c")
    c_file.write_text(
        """
#include <stdint.h>
volatile uint32_t g_fault_target = 0x12345678;

__attribute__((noinline)) int leaf_bad_access(int step) {
    volatile int x = step * 3;
    return x + (int)g_fault_target;
}

__attribute__((noinline)) int caller_control_loop(int n) {
    return leaf_bad_access(n + 1);
}

int main(void) {
    return caller_control_loop(4);
}
""".lstrip(),
        encoding="utf-8",
    )
    subprocess.run(
        ["gcc", dwarf_flag, "-O0", "-no-pie", str(c_file), "-o", str(out_elf)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return c_file, out_elf


class TestElfCodeSymbolication(unittest.TestCase):
    def test_code_resolver_dwarf4_and_dwarf5_with_thumb_bit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for flag in ("-gdwarf-4", "-gdwarf-5"):
                with self.subTest(dwarf=flag):
                    elf_p = Path(tmp) / f"app_{flag[1:]}.elf"
                    c_p, _ = _compile_test_elf(elf_p, dwarf_flag=flag)
                    res = load_code_resolver(elf_p)
                    self.assertTrue(res.has_symbols)
                    # Find leaf_bad_access and caller_control_loop entries cleanly
                    leaf = next((f for f in res._funcs if f[2] == "leaf_bad_access"), None)
                    caller = next((f for f in res._funcs if f[2] == "caller_control_loop"), None)
                    assert leaf is not None and caller is not None
                    # Query mid-function address WITH Thumb LSB bit 0 set (as stored in Cortex-M LR)
                    q_leaf = (leaf[0] + min(8, max(2, leaf[1] // 2))) | 1
                    loc = res.resolve(q_leaf)
                    self.assertEqual(loc.func, "leaf_bad_access")
                    self.assertGreater(loc.offset, 0)
                    self.assertEqual(Path(loc.file).name, c_p.name)
                    self.assertGreaterEqual(loc.line, 4)
                    self.assertIn("leaf_bad_access()", loc.format())
                    self.assertIn(f"{c_p.name}:", loc.format())


class TestJLinkResetAndFaultRead(unittest.TestCase):
    @staticmethod
    def _build_fake_pylink(
        *,
        regs_by_name: dict[str, int],
        mem_map: dict[int, bytes],
        initial_halted: bool = False,
    ):
        import types

        reg_names = list(regs_by_name.keys())
        fake_jlink = MagicMock()
        fake_jlink.serial_number = 987654
        fake_jlink.hardware_version = "11.00"
        state = {"halted": initial_halted}

        def halted_fn():
            return state["halted"]

        def halt_fn():
            state["halted"] = True

        def restart_fn():
            state["halted"] = False

        def reset_fn(halt=True):
            state["halted"] = bool(halt)

        def mem_read_fn(addr, size):
            out = bytearray(size)
            for base, blob in mem_map.items():
                ov_lo = max(addr, base)
                ov_hi = min(addr + size, base + len(blob))
                if ov_hi > ov_lo:
                    out[ov_lo - addr : ov_hi - addr] = blob[ov_lo - base : ov_hi - base]
            return bytes(out)

        fake_jlink.halted.side_effect = halted_fn
        fake_jlink.halt.side_effect = halt_fn
        fake_jlink.restart.side_effect = restart_fn
        fake_jlink.reset.side_effect = reset_fn
        fake_jlink.register_list.side_effect = lambda: list(range(len(reg_names)))
        fake_jlink.register_name.side_effect = lambda i: reg_names[int(i)]
        fake_jlink.register_read.side_effect = lambda i: regs_by_name[reg_names[int(i)]]
        fake_jlink.register_read_multiple.side_effect = lambda idxs: [regs_by_name[reg_names[int(i)]] for i in idxs]
        fake_jlink.memory_read.side_effect = mem_read_fn

        mod = types.ModuleType("pylink")
        mod.JLink = MagicMock(return_value=fake_jlink)
        mod.enums = types.SimpleNamespace(JLinkInterfaces=types.SimpleNamespace(SWD="SWD", JTAG="JTAG"))
        return mod, fake_jlink, state

    def test_jlink_reset_run_halt_and_fault_context(self) -> None:
        psp_addr = 0x2000_3F00
        scb = bytearray(64)
        struct.pack_into("<I", scb, 0x04, 3)  # ICSR VECTACTIVE=3 (HardFault)
        struct.pack_into("<I", scb, 0x28, (1 << 9) | (1 << 15))  # BFSR PRECISERR | BFARVALID
        struct.pack_into("<I", scb, 0x2C, 1 << 30)  # HFSR FORCED
        struct.pack_into("<I", scb, 0x38, 0x4002_3800)  # BFAR
        stack_frame = struct.pack(
            "<8I",
            0x11, 0x22, 0x33, 0x44, 0x1234_5678,
            0x0800_1101,  # Stacked LR
            0x0800_1208,  # Stacked PC
            0x6100_0200,  # Stacked xPSR (STKALIGN bit 9)
        )
        mem = {0xE000_ED00: bytes(scb), psp_addr: stack_frame + b"\x00" * 64}
        regs = {
            "R0": 1, "R1": 2, "R2": 3, "R3": 4, "R12": 5,
            "R13 (SP)": psp_addr,
            "R14 (LR)": 0xFFFFFFED,  # Thread PSP + FPU extended frame (bit2=1, bit4=0)
            "R15 (PC)": 0x0800_0280,
            "xPSR": 0x0100_0003,
            "MSP": 0x2000_7F00,
            "PSP": psp_addr,
            "CONTROL": 0x02,
        }
        mod, fake_jl, state = self._build_fake_pylink(regs_by_name=regs, mem_map=mem, initial_halted=False)
        old = sys.modules.get("pylink")
        sys.modules["pylink"] = mod
        try:
            be = JLinkBackend(device="STM32F407IG", speed_khz=4000)
            self.assertTrue(be.connect(mode="attach"))

            ok_h, pc_txt = be.reset_core(halt=True)
            self.assertTrue(ok_h)
            self.assertEqual(pc_txt, "PC=0x08000280")
            self.assertTrue(state["halted"])

            ok_r, _ = be.reset_core(halt=False)
            self.assertTrue(ok_r)
            self.assertFalse(state["halted"])

            # Fault present: halt -> read context -> stays halted
            ctx = be.read_fault_context()
            self.assertFalse(ctx["was_halted"])
            self.assertTrue(ctx["now_halted"])
            self.assertFalse(ctx["auto_resumed"])
            self.assertEqual(ctx["stack_source"], "PSP")
            self.assertTrue(ctx["fpu_extended_frame"])
            self.assertTrue(ctx["stack_align_padded"])
            self.assertEqual(ctx["stacked_words"][6], 0x0800_1208)

            # Healthy MCU when running: temporarily halts, reads SCB, and auto-resumes cleanly
            state["halted"] = False
            scb_ok = bytearray(64)
            mem[0xE000_ED00] = bytes(scb_ok)
            regs["R14 (LR)"] = 0x0800_0501
            regs["xPSR"] = 0x6100_0000
            ctx_ok = be.read_fault_context()
            self.assertTrue(ctx_ok["auto_resumed"])
            self.assertFalse(ctx_ok["now_halted"])
            self.assertEqual(ctx_ok["scb_regs"]["CFSR"], 0)
        finally:
            if old is None:
                sys.modules.pop("pylink", None)
            else:
                sys.modules["pylink"] = old

    def test_jlink_device_suffix_normalization_and_cleanup_on_failure(self) -> None:
        from live_debug.qt_dialogs import TargetPopover

        mod, fake_jl, _state = self._build_fake_pylink(regs_by_name={}, mem_map={})
        # Simulate SEGGER rejecting full ST ordering code STM32H723VGT6 while accepting STM32H723VG
        def _get_idx(name: str) -> int:
            if name in ("STM32H723VG", "STM32H743VI", "STM32F407IG"):
                return 11594
            raise RuntimeError("Unsupported device selected.")

        fake_jl.get_device_index.side_effect = _get_idx
        old = sys.modules.get("pylink")
        sys.modules["pylink"] = mod
        try:
            be = JLinkBackend(device="STM32H723VGT6", speed_khz=4000)
            self.assertTrue(be.connect(mode="attach"))
            self.assertEqual(be.device, "STM32H723VG")
            fake_jl.connect.assert_called_with("STM32H723VG")
            be.disconnect()

            # Failed connect() must close opened USB probe instead of leaking handles
            fake_jl.close.reset_mock()
            fake_jl.connect.side_effect = RuntimeError("Cannot connect to target")
            be2 = JLinkBackend(device="STM32H723VG", speed_khz=4000)
            with self.assertRaises(RuntimeError) as ctx:
                be2.connect(mode="attach")
            self.assertIn("STM32H723VG", str(ctx.exception))
            self.assertEqual(fake_jl.close.call_count, 1)
            self.assertFalse(be2.connected)

            # TargetPopover presets should use SEGGER-recognized device names
            from PySide6.QtWidgets import QWidget

            app = _ensure_app()
            host = QWidget()
            pop = TargetPopover(
                host,
                lambda: {"elf": "", "device": "STM32H723VG", "speed": 4000, "poll_ms": 1.0, "mock": False},
                lambda _s: None,
                lambda _k: "",
                lambda _p, _k="elf": None,
            )
            items = [pop.dev_cb.itemText(i) for i in range(pop.dev_cb.count())]
            self.assertIn("STM32H723VG", items)
            self.assertIn("STM32H743VI", items)
            self.assertNotIn("STM32H723VGT6", items)
            pop.close()
            host.close()
            app.processEvents()
        finally:
            if old is None:
                sys.modules.pop("pylink", None)
            else:
                sys.modules["pylink"] = old


class TestHardFaultDecoderAndMainWindow(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        self.elf_path = Path(self.tmp.name) / "fw.elf"
        self.c_path, _ = _compile_test_elf(self.elf_path, dwarf_flag="-gdwarf-4")
        self.win = LiveDebugMainWindow(theme_override="dark")

    def tearDown(self) -> None:
        self.win.close()
        if self._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        self.tmp.cleanup()

    def test_decode_all_fault_types_and_correlate_elf(self) -> None:
        res = load_code_resolver(self.elf_path)
        leaf = next(f for f in res._funcs if f[2] == "leaf_bad_access")
        caller = next(f for f in res._funcs if f[2] == "caller_control_loop")
        syms = [Var(s.name, s.addr, s.size, "u32", 1) for s in list_symbols(self.elf_path)]

        mock = MockBackend()
        mock.connect(mode="attach")
        mock.trigger_mock_fault(
            "bfsr_preciserr",
            stacked_pc=leaf[0] + 4,
            stacked_lr=caller[0] + 6,
            fault_addr=syms[0].addr if syms else 0x4002_3800,
        )
        rep = analyze_fault_snapshot(
            mock.read_fault_context(),
            elf_path=str(self.elf_path),
            device="STM32F407IG",
            symbols=syms,
        )
        self.assertTrue(rep.in_fault)
        self.assertEqual(rep.stack_source, "PSP")
        self.assertTrue(rep.fault_addr_valid)
        self.assertTrue(any(f.bit_name == "PRECISERR" for f in rep.findings))
        self.assertIsNotNone(rep.stacked_pc_loc)
        assert rep.stacked_pc_loc is not None
        self.assertEqual(rep.stacked_pc_loc.func, "leaf_bad_access")
        self.assertIn("leaf_bad_access()", rep.raw_dump)
        self.assertIn("caller_control_loop()", rep.raw_dump)

        for scen, expected_bit in (
            ("ufsr_divzero", "DIVBYZERO"),
            ("mmfsr_daccviol", "DACCVIOL"),
            ("ufsr_undefinstr", "UNDEFINSTR"),
            ("impreciserr", "IMPRECISERR"),
        ):
            r2 = analyze_fault_snapshot(mock.read_fault_context(scenario=scen), device="STM32F407IG")
            self.assertTrue(r2.in_fault)
            self.assertTrue(any(f.bit_name == expected_bit for f in r2.findings))

        r_ok = analyze_fault_snapshot(mock.read_fault_context(scenario="healthy"), device="STM32F407IG")
        self.assertFalse(r_ok.in_fault)

    def test_mainwindow_reset_buttons_and_fault_dialog_workflow(self) -> None:
        self.win.show()
        _ensure_app().processEvents()

        # Disabled before connect
        self.assertFalse(self.win.reset_btn.isEnabled())
        self.assertFalse(self.win.diag_btn.isEnabled())

        # Connect MockBackend & attach ELF path for symbol correlation
        self.win.mock_mode = True
        self.win.elf_path = str(self.elf_path)
        self.win._toggle_connect(mode="attach")
        self.assertTrue(self.win.reset_btn.isEnabled())
        self.assertTrue(self.win.diag_btn.isEnabled())

        # Single-shot Reset & Halt pauses MCU cleanly; Reset & Run unpauses cleanly
        self.assertTrue(self.win.reset_mcu(halt=True))
        self.assertTrue(self.win._paused)
        self.assertIn("恢复", self.win.pause_btn.text())
        self.assertTrue(self.win.reset_mcu(halt=False))
        self.assertFalse(self.win._paused)

        # Open FaultDiagnosisDialog (initially healthy in Mock) -> switch to PRECISERR -> jump memory to BFAR
        self.win._open_fault_diagnosis()
        dlg = self.win._fault_dlg
        assert dlg is not None
        self.assertTrue(dlg.isVisible())
        self.assertEqual(dlg.status_badge.text(), "状态正常")
        assert dlg.mock_cb is not None

        idx = dlg.mock_cb.findData("bfsr_preciserr")
        self.assertGreaterEqual(idx, 0)
        dlg.mock_cb.setCurrentIndex(idx)
        dlg.rediag_btn.click()
        self.assertEqual(dlg.status_badge.text(), "异常捕获")
        self.assertTrue(self.win._paused)
        self.assertIn("PRECISERR", dlg.summary_title.text())
        self.assertTrue(dlg.jump_mem_btn.isEnabled())

        dlg._copy_report()
        cb = QApplication.clipboard()
        assert cb is not None
        self.assertIn("CFSR", cb.text())

        dlg.jump_mem_btn.click()
        mem_views = self.win._all_views(MemoryHexView)
        self.assertEqual(len(mem_views), 1)
        self.assertEqual(mem_views[0].base_addr, 0x4002_3800)

        # Disconnect closes dialog & disables reset/diag buttons
        self.win._toggle_connect()
        self.assertFalse(self.win.reset_btn.isEnabled())
        self.assertFalse(self.win.diag_btn.isEnabled())
        self.assertFalse(dlg.isVisible())


if __name__ == "__main__":
    unittest.main()
