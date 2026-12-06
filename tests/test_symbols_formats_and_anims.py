"""Tests for #11 pointer chasing, #12 bitfields/enums, #13 display formats/Q-scaling, and dialog animations."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from live_debug.backend import (
    MockBackend,
    Var,
    apply_bitfield_write,
    format_var_values,
    pack_value,
    parse_formatted_value,
    resolve_pointer_var_addr,
    unpack_value,
)
from live_debug.core import WatchItem, children_of, expandable, resolve_var, type_label
from live_debug.elfsyms import TypeNode, load_dwarf_types
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import HistoryDialog, SettingsDialog, SymbolPaletteDialog, TargetPopover, UpdateDialog
from live_debug.updater import UpdateInfo


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class TestRealDwarfPointersBitfieldsEnums(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "gcc not available")
    def test_compiled_dwarf4_and_dwarf2_types(self) -> None:
        c_src = r"""
        #include <stdint.h>
        enum MotorState {
            STATE_FAULT = -1,
            STATE_IDLE = 0,
            STATE_ARMED = 1,
            STATE_RUN = 2
        };
        struct Flags {
            unsigned en : 1;
            enum MotorState mode : 3;
            signed trim : 4;
            unsigned rest : 24;
        };
        struct Node {
            int32_t val;
            struct Node *next;
        };
        volatile enum MotorState g_state = STATE_RUN;
        volatile struct Flags g_flags = { 1, STATE_RUN, -3, 0 };
        volatile struct Node g_node_b = { 99, 0 };
        volatile struct Node g_node_a = { 42, (struct Node *)&g_node_b };
        volatile struct Node * volatile g_head = (struct Node *)&g_node_a;
        volatile struct Node * volatile * volatile g_pp_head = &g_head;
        volatile float g_scalar = 1.5f;
        volatile float * volatile g_pf = &g_scalar;
        int main(void) { return (int)g_state + (int)g_flags.en + g_head->val + (int)*g_pf + (*g_pp_head)->val; }
        """
        for dwarf_flag in ("-gdwarf-4", "-gdwarf-2"):
            with self.subTest(dwarf=dwarf_flag), tempfile.TemporaryDirectory() as td:
                c_path = os.path.join(td, "sample.c")
                elf_path = os.path.join(td, "sample.elf")
                with open(c_path, "w", encoding="utf-8") as fp:
                    fp.write(c_src)
                subprocess.run(
                    ["gcc", dwarf_flag, "-O0", c_path, "-o", elf_path],
                    check=True,
                    capture_output=True,
                )
                types = load_dwarf_types(elf_path)

                st_node = types.get("g_state")
                self.assertIsNotNone(st_node)
                self.assertEqual(st_node.kind, "enum")
                self.assertEqual(st_node.enum_map.get(2), "STATE_RUN")
                self.assertEqual(st_node.enum_map.get(-1), "STATE_FAULT")

                fl_node = types.get("g_flags")
                self.assertIsNotNone(fl_node)
                self.assertEqual(fl_node.kind, "struct")
                m_map = {m[0]: (m[1], m[2]) for m in fl_node.members}
                self.assertEqual(m_map["en"][1].bit_size, 1)
                self.assertEqual(m_map["mode"][1].bit_size, 3)
                self.assertEqual(m_map["mode"][1].enum_map.get(2), "STATE_RUN")
                self.assertEqual(m_map["trim"][1].bit_size, 4)
                self.assertTrue(m_map["trim"][1].dtype.startswith("i"))

                head_node = types.get("g_head")
                self.assertIsNotNone(head_node)
                self.assertEqual(head_node.kind, "ptr")
                self.assertIsNotNone(head_node.elem)
                self.assertEqual(head_node.elem.kind, "struct")

                pp_node = types.get("g_pp_head")
                self.assertIsNotNone(pp_node)
                self.assertEqual(pp_node.kind, "ptr")
                self.assertIsNotNone(pp_node.elem)
                self.assertEqual(pp_node.elem.kind, "ptr")

                # Expansion and resolve_var on real DWARF types
                psize = head_node.size or 4
                pdtype = "u64" if psize == 8 else "u32"
                head_var = Var("g_head", 0x2000_1000, psize, pdtype, 1, is_ptr=True, layout=head_node)
                pp_var = Var("g_pp_head", 0x2000_2000, psize, pdtype, 1, is_ptr=True, layout=pp_node)
                pf_node = types.get("g_pf")
                pf_var = Var("g_pf", 0x2000_3000, psize, pdtype, 1, is_ptr=True, layout=pf_node)

                self.assertTrue(expandable(head_var))
                self.assertTrue(type_label(head_var).endswith("*"))
                kids = children_of(head_var)
                self.assertEqual([k.name for k in kids], ["g_head->val", "g_head->next"])
                self.assertTrue(kids[1].is_dynamic_ptr)
                self.assertTrue(expandable(kids[1]))

                nxt = resolve_var("g_head->next->val", [head_var, pp_var, pf_var])
                self.assertIsNotNone(nxt)
                self.assertEqual(len(nxt.deref_offsets), 2)

                dbl = resolve_var("(*g_pp_head)->val", [head_var, pp_var, pf_var])
                self.assertIsNotNone(dbl)
                self.assertEqual(dbl.deref_offsets, (0, 0))

                arr_idx = resolve_var("g_pf[12]", [head_var, pp_var, pf_var])
                self.assertIsNotNone(arr_idx)
                self.assertEqual(arr_idx.deref_offsets, (48,))


class TestPointerChasingAndBitfields(unittest.TestCase):
    def test_pointer_chasing_and_null_guard(self) -> None:
        mem = {
            0x2000_0100: struct.pack("<I", 0x2000_0400),
            0x2000_0408: struct.pack("<I", 0x2000_0800),
            0x2000_0804: struct.pack("<f", 9.25),
        }

        def read_fn(a: int, sz: int) -> bytes:
            for k, v in mem.items():
                if k == a and len(v) >= sz:
                    return v[:sz]
            return b"\x00" * sz

        v = Var("head->next->val", 0, 4, "f32", 1, ptr_root=0x2000_0100, deref_offsets=(8, 4))
        cache: dict[int, int] = {}
        self.assertEqual(resolve_pointer_var_addr(v, read_fn, ptr_cache=cache), 0x2000_0804)
        self.assertEqual(cache[0x2000_0100], 0x2000_0400)

        # NULL intermediate pointer returns None cleanly
        mem[0x2000_0408] = struct.pack("<I", 0x0000_0000)
        self.assertIsNone(resolve_pointer_var_addr(v, read_fn))

        # Peripheral address (0x4000_0000+) is blocked for safety
        mem[0x2000_0408] = struct.pack("<I", 0x4002_0010)
        self.assertIsNone(resolve_pointer_var_addr(v, read_fn))

    def test_bitfield_unpack_and_rmw_write(self) -> None:
        mb = MockBackend()
        mb.connect()
        fvar = mb.symbols["demo_flags"]
        kids = {k.name: k for k in children_of(fvar)}
        en = kids["demo_flags.enable"]
        mode = kids["demo_flags.mode"]
        trim = kids["demo_flags.trim"]

        raw = mb.read(fvar.addr, 4)  # 0xD5 -> en=1, mode=2, trim=-3
        self.assertEqual(unpack_value(en, raw), [1])
        self.assertEqual(unpack_value(mode, raw), [2])
        self.assertEqual(unpack_value(trim, raw), [-3])

        # Write mode = 3 leaving enable=1 and trim=-3 untouched
        apply_bitfield_write(mb, mode.addr, mode, 3)
        raw_after = mb.read(fvar.addr, 4)
        self.assertEqual(unpack_value(en, raw_after), [1])
        self.assertEqual(unpack_value(mode, raw_after), [3])
        self.assertEqual(unpack_value(trim, raw_after), [-3])


class TestDisplayFormatsAndQScaling(unittest.TestCase):
    def test_format_and_parse_variants(self) -> None:
        enum_map = {0: "IDLE", 2: "RUN"}
        ev = Var("st", 0x2000_0000, 1, "u8", 1, enum_map=enum_map)
        self.assertEqual(format_var_values(ev, [2]), "RUN (2)")
        self.assertEqual(format_var_values(ev, [2], fmt_override="hex"), "0x02")
        self.assertEqual(parse_formatted_value(ev, "RUN"), [2])
        self.assertEqual(parse_formatted_value(ev, "RUN (2)"), [2])

        pv = Var("ptr", 0x2000_0004, 4, "u32", 1, is_ptr=True)
        self.assertEqual(format_var_values(pv, [0]), "NULL")
        self.assertEqual(format_var_values(pv, [0x2000_1000]), "0x20001000")

        uv = Var("reg", 0x2000_0008, 2, "u16", 1)
        self.assertEqual(format_var_values(uv, [0x00A5], fmt_override="bin"), "0b0000_0000_1010_0101")
        self.assertEqual(parse_formatted_value(uv, "0b1010_0101"), [0xA5])
        self.assertEqual(format_var_values(uv, [0x4241], raw=b"AB", fmt_override="ascii"), '"AB"')
        self.assertEqual(parse_formatted_value(uv, "'AB'", fmt_override="ascii"), [0x4241])

        qv = Var("qval", 0x2000_000C, 2, "i16", 1, fmt="q15")
        self.assertEqual(format_var_values(qv, [16384]), "0.5")
        self.assertEqual(parse_formatted_value(qv, "-0.5"), [-16384])

    def test_watch_item_q_format_rescaling(self) -> None:
        v = Var("qsig", 0x2000_0000, 2, "i16", 1, fmt="dec")
        it = WatchItem(var=v, maxlen=5)
        seq = [0, 8192, 16384, -16384, 32767, -8192, 4096, -4096, 12288, -12288, 24576, 16384]
        for k, raw_int in enumerate(seq):
            it.append_sample(0.1 * k, [raw_int], struct.pack("<h", raw_int))

        self.assertAlmostEqual(float(it.disp_view()[-1]), 16384.0)
        it.set_display_format("q15")
        self.assertAlmostEqual(float(it.disp_view()[-1]), 0.5, places=6)
        self.assertEqual(it.row_values(-1), [16384])
        # Toggle through hex (scale 1.0) and back to q15 cleanly
        it.set_display_format("hex")
        self.assertAlmostEqual(float(it.disp_view()[-1]), 16384.0)
        it.set_display_format("q15")
        self.assertAlmostEqual(float(it.disp_view()[-1]), 0.5, places=6)
        # Ensure archived min/max stayed scaled too
        self.assertTrue(it._arch)
        self.assertLessEqual(max(abs(b[2]) for b in it._arch), 1.01)


class TestDialogAnimationsAndLiveWindowIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_cfg = tempfile.TemporaryDirectory()
        cls._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = cls._tmp_cfg.name
        cls.qapp = _ensure_app()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = cls._old_xdg
        cls._tmp_cfg.cleanup()

    def test_dialog_open_animator_respects_config(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = True
            info = UpdateInfo(
                has_update=True,
                install_mode="git",
                current_version="0.2.0",
                latest_version="0.2.1",
                current_commit="aaa1111",
                latest_commit="bbb2222",
                release_notes="Test",
            )
            dlgs = [
                SettingsDialog(win, win.cfg, lambda: None, lambda _m, _l="info": None),
                UpdateDialog(win, win.cfg, info),
                SymbolPaletteDialog(win, lambda: [], lambda _v: None, lambda _k, _v: None, lambda: win.cfg),
                HistoryDialog(win, lambda: [], lambda: 200.0, lambda: None),
                TargetPopover(win, lambda: {"elf": "", "device": "STM32F407IG", "speed": 4000, "poll_ms": 5.0, "mock": True}, lambda _s: None, lambda _k: "", lambda _p, _k="elf": None),
            ]
            for dlg in dlgs:
                dlg.show()
                self.qapp.processEvents()
                self.assertTrue(dlg._dlg_anim.last_animated)
                dlg.close()

            win.cfg["animations"] = False
            sd_off = SettingsDialog(win, win.cfg, lambda: None, lambda _m, _l="info": None)
            sd_off.show()
            self.qapp.processEvents()
            self.assertFalse(sd_off._dlg_anim.last_animated)
            self.assertEqual(sd_off.windowOpacity(), 1.0)
            sd_off.close()
        finally:
            win.close()

    def test_main_window_ptr_bitfield_enum_and_format_pipeline(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        win.cfg["animations"] = False
        try:
            win.mock_mode = True
            win._toggle_connect()
            mb = win.backend
            self.assertIsInstance(mb, MockBackend)

            pvar = resolve_var("demo_ptr", win.symbols)
            fvar = resolve_var("demo_flags", win.symbols)
            svar = resolve_var("demo_state", win.symbols)
            qvar = resolve_var("demo_q15", win.symbols)
            self.assertIsNotNone(pvar)
            self.assertIsNotNone(fvar)
            self.assertIsNotNone(svar)
            self.assertIsNotNone(qvar)

            win._add_watch(pvar)
            win._add_watch(svar)
            win._add_watch(qvar)

            # Expand demo_ptr in HUD -> demo_ptr->Kp appears
            prow = win.hud._root_rows["demo_ptr"]
            win.hud._toggle_expand(pvar, prow)
            kp_var = win.hud._child_vars["demo_ptr->Kp"]
            win._add_watch(kp_var)

            # Expand demo_flags & verify RMW bitfield write via _write_var_value
            win._add_watch(fvar)
            frow = win.hud._root_rows["demo_flags"]
            win.hud._toggle_expand(fvar, frow)
            mode_var = win.hud._child_vars["demo_flags.mode"]
            trim_var = win.hud._child_vars["demo_flags.trim"]
            win._write_var_value(mode_var, "STATE_FAULT")
            self.assertEqual(unpack_value(mode_var, mb.read(fvar.addr, 4)), [3])
            self.assertEqual(unpack_value(trim_var, mb.read(fvar.addr, 4)), [-3])

            # Test dynamic pointer retargeting + polling plan
            (_k, _all, static_v, dyn_v, r_names, c_names, s_regs) = win._snapshot_read_plan()
            self.assertIn("demo_ptr->Kp", [d.name for d in dyn_v])
            s_blobs = win._read_regions_raw(s_regs)
            snaps, c_snaps = win._unpack_regions(s_regs, s_blobs, r_names, c_names)
            d_snaps, d_csnaps, _ = win._poll_dynamic_vars(dyn_v, static_v, snaps, c_snaps, r_names, c_names)
            got_kp = dict((n, v) for n, v, _ in d_snaps).get("demo_ptr->Kp")
            self.assertAlmostEqual(got_kp[0], 1.2, places=5)

            # Null out demo_ptr -> dynamic read yields empty ([], b"") and HUD shows "NULL"
            mb.write(pvar.addr, struct.pack("<I", 0))
            s_blobs = win._read_regions_raw(s_regs)
            snaps, c_snaps = win._unpack_regions(s_regs, s_blobs, r_names, c_names)
            d_snaps, d_csnaps, _ = win._poll_dynamic_vars(dyn_v, static_v, snaps, c_snaps, r_names, c_names)
            win.hud.update_values(dict((n, (v, r)) for n, v, r in snaps + d_snaps), c_snaps + d_csnaps)
            self.assertEqual(win.hud._root_rows["demo_ptr->Kp"]._last_raw_val, "NULL")
            self.assertEqual(win.hud._root_rows["demo_ptr"]._last_raw_val, "NULL")

            # Format toggle: demo_state -> hex (HUD + HistoryDialog) and demo_q15 -> q15
            qitem = next(w for w in win.watch if w.var.name == "demo_q15")
            qitem.append_sample(0.0, [16384], struct.pack("<h", 16384))
            self.assertAlmostEqual(float(qitem.disp_view()[-1]), 0.5, places=6)
            sitem = next(w for w in win.watch if w.var.name == "demo_state")
            sitem.append_sample(0.0, [2], b"\x02")
            win._set_watch_format("demo_state", "hex")
            self.assertIsNone(win._child_last_vals.get("demo_state"))
            win.hud.update_values({"demo_state": ([2], b"\x02")}, [])
            self.assertEqual(win.hud._root_rows["demo_state"]._last_raw_val, "0x02")
            hdlg = HistoryDialog(win, lambda: win.watch, lambda: 200.0, lambda: None)
            hdlg.var_cb.setCurrentText("demo_state")
            hdlg.refresh_table()
            self.assertEqual(hdlg.model.data(hdlg.model.index(0, 1)), "0x02")
            hdlg.close()
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
