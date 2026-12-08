"""Integration tests for PySide6 Material Design 3 HUD main window and core logic."""

from __future__ import annotations

import math
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QFrame

from live_debug.backend import Var
from live_debug.core import DARK_THEME, LIGHT_THEME, MODE_Q1, THEME_PRESETS, WatchItem, resolve_var, sample_at
from live_debug.elfsyms import TypeNode
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import SettingsDialog, TargetPopover
from live_debug.qt_plots import (
    FFTView,
    XYPlotView,
    align_xy_series,
    compute_fft_auto_range,
    compute_fft_spectrum,
    extract_significant_peaks,
)
from live_debug.qt_theme import FrostedMenu, frosted_gradient_css, make_themed_menu
from live_debug.qt_wave import WaveView
from live_debug.qt_workspace import snap_zone_rect


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class TestQtAppIntegration(unittest.TestCase):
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

    def test_mock_connect_watch_hud_wave_and_pose(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        win.cfg["animations"] = False  # deterministic synchronous transitions in unit test
        win.show()
        self.qapp.processEvents()

        # Connect in Mock mode
        win.mock_mode = True
        win._toggle_connect("attach")
        self.assertIsNotNone(win.backend)
        self.assertTrue(win.backend.connected)

        # Add watches (vector, scalar, struct, plus a 3-level nested struct)
        for name in ("imu_quat", "euler_xyz", "counter", "demo_pid"):
            var = resolve_var(name, win.symbols)
            self.assertIsNotNone(var)
            win._add_watch(var)

        f32 = TypeNode("base", "float", 4, dtype="f32")
        inner = TypeNode("struct", "inner", 8, members=[("kp", 0, f32), ("ki", 4, f32)])
        outer = TypeNode("struct", "outer", 8, members=[("sub", 0, inner)])
        nested_var = Var("nested_ctrl", 0x2000_0400, 8, "u8", 8, is_struct=True, layout=outer)
        win._add_watch(nested_var)

        # Expand level 1: demo_pid -> demo_pid.out (array), then level 2: demo_pid.out[0]
        pid_var = resolve_var("demo_pid", win.symbols)
        pid_row = win.hud._root_rows["demo_pid"]
        win.hud._toggle_expand(pid_var, pid_row)
        self.assertTrue(pid_row._expanded)
        self.assertIn("demo_pid.out", win.hud._all_child_by_name)
        out_row = win.hud._all_child_by_name["demo_pid.out"]
        win.hud._toggle_expand(out_row.var, out_row)
        self.assertTrue(out_row._expanded)
        self.assertIn("demo_pid.out[0]", win.hud._all_child_by_name)

        # Expand 3-level nested struct: nested_ctrl -> nested_ctrl.sub -> nested_ctrl.sub.kp
        n_row = win.hud._root_rows["nested_ctrl"]
        win.hud._toggle_expand(nested_var, n_row)
        sub_row = win.hud._all_child_by_name["nested_ctrl.sub"]
        win.hud._toggle_expand(sub_row.var, sub_row)
        self.assertIn("nested_ctrl.sub.kp", win.hud._all_child_by_name)

        # Collapse root should recursively clean up all descendants
        win.hud._toggle_expand(nested_var, n_row)
        self.assertNotIn("nested_ctrl.sub", win.hud._all_child_by_name)
        self.assertNotIn("nested_ctrl.sub.kp", win.hud._all_child_by_name)

        # HUD title must strictly stay "变量" without numeric suffix
        self.assertEqual(win.hud.title_lbl.text(), "变量")

        # Sub-unit observation inside struct/array creates an is_sub WatchItem without top-level card
        sub_out0 = win.hud._all_child_by_name["demo_pid.out[0]"]
        sub_out0.obs_btn.click()
        sub_item = next((w for w in win.watch if w.var.name == "demo_pid.out[0]"), None)
        self.assertIsNotNone(sub_item)
        self.assertTrue(sub_item.is_sub)
        self.assertNotIn("demo_pid.out[0]", win.hud._root_rows)

        # Start polling briefly and verify samples flow to both root and observed sub-units
        win._start_polling()
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.25:
            self.qapp.processEvents()
            time.sleep(0.01)
        win._stop_polling()
        self.qapp.processEvents()
        self.assertGreater(len(sub_item.history), 1)
        self.assertIsNotNone(sample_at(sub_item, sub_item.history[-1][0], "阶跃"))
        self.assertNotEqual(sub_out0.val_lbl.text(), "-")

        # Hover cursor intersection & middle-click pinned time marker (add / toggle-off / reset)
        win.wave_view.fit_chk.setChecked(True)
        win.wave_view.canvas._hover_x = win.wave_view.canvas.width() * 0.65
        win.wave_view.canvas.repaint()
        cw = win.wave_view.canvas
        m_pos = QPoint(int(cw.width() * 0.55), int(cw.height() * 0.5))
        QTest.mouseClick(cw, Qt.MiddleButton, Qt.NoModifier, m_pos)
        self.assertEqual(len(cw._markers), 1)
        cw.repaint()
        QTest.mouseClick(cw, Qt.MiddleButton, Qt.NoModifier, m_pos)
        self.assertEqual(len(cw._markers), 0)
        QTest.mouseClick(cw, Qt.MiddleButton, Qt.NoModifier, m_pos)
        self.assertEqual(len(cw._markers), 1)
        cw.reset_view()
        self.assertEqual(len(cw._markers), 0)
        win.wave_view.fit_chk.setChecked(False)

        # HUD variable capsule drag reposition (and double-click reset) + root row reorder
        g0 = win.hud.mapToGlobal(QPoint(18, 12))
        win.hud._begin_capsule_drag(g0)
        win.hud._step_capsule_drag(g0 + QPoint(180, 120))
        win.hud._end_capsule_drag()
        self.assertGreater(win.hud.x(), 100)
        self.assertGreater(win.hud.y(), 80)
        self.assertEqual(win.cfg["hud_x"], win.hud.x())
        self.assertEqual(win.cfg["hud_y"], win.hud.y())
        win.hud._custom_pos = None
        win.cfg["hud_x"] = -1
        win.cfg["hud_y"] = -1
        win.hud.reposition()
        self.assertEqual((win.hud.x(), win.hud.y()), (12, 42))

        roots_before = [r.var.name for r in win.hud._ordered_root_rows()]
        if len(roots_before) >= 2:
            last_row = win.hud._root_rows[roots_before[-1]]
            first_row = win.hud._root_rows[roots_before[0]]
            start_g = last_row.mapToGlobal(QPoint(20, 12))
            dest_g = first_row.mapToGlobal(QPoint(20, 2))
            win.hud._handle_row_drag("start", last_row.var.name, dest_g, start_g)
            win.hud._handle_row_drag("move", last_row.var.name, dest_g, start_g)
            win.hud._handle_row_drag("end", last_row.var.name, dest_g, start_g)
            roots_after = [r.var.name for r in win.hud._ordered_root_rows()]
            self.assertEqual(roots_after[0], roots_before[-1])

        # Toggling obs_btn off removes is_sub item cleanly
        sub_out0.obs_btn.click()
        self.assertIsNone(next((w for w in win.watch if w.var.name == "demo_pid.out[0]"), None))

        # Re-observe sub-unit then remove parent root struct -> cascades sub-unit removal
        sub_out0.obs_btn.click()
        self.assertIsNotNone(next((w for w in win.watch if w.var.name == "demo_pid.out[0]"), None))
        win._remove_watch("demo_pid")
        self.assertIsNone(next((w for w in win.watch if w.var.name == "demo_pid.out[0]"), None))

        counter_item = next(w for w in win.watch if w.var.name == "counter")
        self.assertGreater(len(counter_item.history), 2)

        # Inline write
        win._write_var_value(counter_item.var, "42")
        self.assertIsNotNone(win._latest_var("counter"))

        # Test all 3 waveform styles (阶跃 / 折线 / 散点)
        for style in ("阶跃", "折线", "散点"):
            win.wave_view.style_combo.setCurrentText(style)
            win.wave_view.canvas.repaint()

        # Bind 3D pose variable (auto-spawns 3D window) & test top taskbar switching
        self.assertIsNone(win.stage.graphicsEffect())
        quat_var = resolve_var("imu_quat", win.symbols)
        win._bind_pose_var("q_single", quat_var)
        self.assertEqual(win.pose_view.mode_cb.currentText(), MODE_Q1)
        wave_chip = win._taskbar_btns["wave-1"]
        QTest.mouseClick(wave_chip, Qt.LeftButton)
        self.qapp.processEvents()
        self.assertEqual(win.stage.active_window().win_id, "wave-1")
        pose_sw = next(sw for sw in win.stage.windows if sw.kind == "pose")
        pose_chip = win._taskbar_btns[pose_sw.win_id]
        QTest.mouseClick(pose_chip, Qt.LeftButton)
        self.qapp.processEvents()
        self.assertIs(win.stage.active_window(), pose_sw)
        win.pose_view.canvas.repaint()
        self.assertIsNotNone(win.pose_view.pose_R)

        # Camera follow selector + orientation follow checkbox across multiple objects
        self.assertEqual(win.pose_view.follow_cb.count(), 2)
        self.assertFalse(win.pose_view.follow_rot_chk.isEnabled())
        win.pose_view._obj_add()
        self.assertEqual(win.pose_view.follow_cb.count(), 3)
        win.pose_view.follow_cb.setCurrentIndex(2)  # Follow 物体 2
        self.assertEqual(win.pose_view.follow_idx, 1)
        self.assertTrue(win.pose_view.follow_rot_chk.isEnabled())
        win.pose_view.follow_rot_chk.setChecked(True)
        self.assertTrue(win.pose_view.follow_rot)
        win.pose_view.canvas.repaint()
        win.pose_view.follow_rot_chk.setChecked(False)
        win.pose_view._obj_del()  # Deleting 物体 2 resets follow_idx to -1
        self.assertEqual(win.pose_view.follow_idx, -1)
        self.assertFalse(win.pose_view.follow_rot_chk.isEnabled())

        # Clicking QComboBox inside Wave & Pose drawers opens blurred frosted popup without stuck grab
        win._focus_kind("wave")
        win.wave_view._toggle_drawer()
        self.qapp.processEvents()
        wave_cb = win.wave_view.style_combo
        cont = wave_cb.view().parentWidget()
        QTest.mouseClick(wave_cb, Qt.LeftButton)
        self.qapp.processEvents()
        self.assertEqual(cont.objectName(), "comboPopupFrame")
        self.assertTrue(cont.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(cont.property("_glass_filter_installed"))
        self.assertEqual(wave_cb.view().frameShape(), QFrame.NoFrame)
        self.assertTrue(cont.isVisible())
        pix_c = cont.grab().toImage()
        self.assertEqual(pix_c.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(pix_c.pixelColor(cont.width() // 2, cont.height() - 8).alpha(), 130)
        wave_cb.hidePopup()
        self.qapp.processEvents()
        self.assertFalse(cont.isVisible())
        win.wave_view._toggle_drawer()

        win._focus_kind("pose")
        win.pose_view._toggle_drawer()
        self.qapp.processEvents()
        pose_cb = win.pose_view.follow_cb
        cont_p = pose_cb.view().parentWidget()
        QTest.mouseClick(pose_cb, Qt.LeftButton)
        self.qapp.processEvents()
        self.assertTrue(cont_p.isVisible())
        pose_cb.hidePopup()
        self.qapp.processEvents()
        self.assertFalse(cont_p.isVisible())
        self.assertIsNone(self.qapp.activePopupWidget())

        # 3D sphere solid + wireframe + docked pose drawer handle (zero overlap)
        if win.pose_view.drawer.width() > 0:
            self.assertLessEqual(
                win.pose_view.toggle_btn.x() + win.pose_view.toggle_btn.width(),
                win.pose_view.drawer.x() + 2,
            )
        # Pause button uses crisp two-bars vector icon instead of emoji
        self.assertEqual(win.pause_btn.text(), "暂停")
        self.assertFalse(win.pause_btn.icon().isNull())

        for fill_mode in ("实心", "边框"):
            win.pose_view.model_cb.setCurrentText("球")
            win.pose_view.fill_cb.setCurrentText(fill_mode)
            for az, el in ((-90.0, 0.0), (90.0, 0.0), (180.0, 0.0), (0.0, 0.0), (0.0, 89.0), (0.0, -89.0)):
                win.pose_view.canvas.az = az
                win.pose_view.canvas.el = el
                win.pose_view.canvas.repaint()

        # STL imported model rendering (solid + wireframe, GPU FBO / software fallback)
        stl_fd, stl_path = tempfile.mkstemp(suffix=".stl")
        os.close(stl_fd)
        try:
            with open(stl_path, "wb") as fp:
                fp.write(b"\0" * 80 + struct.pack("<I", 2))
                for pts in (
                    (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
                    (0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0),
                ):
                    fp.write(struct.pack("<12fH", 0.0, 0.0, 1.0, *pts, 0))
            win.pose_view.file_path = stl_path
            win.pose_view.model_cb.setCurrentText("文件")
            for fill_mode in ("实心", "边框"):
                win.pose_view.fill_cb.setCurrentText(fill_mode)
                win.pose_view.canvas.repaint()
                self.assertIsNotNone(win.pose_view.canvas._frame_pix)
        finally:
            if os.path.exists(stl_path):
                os.remove(stl_path)

        win.pose_view._toggle_drawer()
        self.qapp.processEvents()

        # Pausing in 3D Pose freezes non-watched backend reads, trails & supports Space shortcut
        win.pose_view.bind_variable("pos_x", "pos_x")
        win._focus_kind("pose")
        self.qapp.processEvents()
        win._start_polling()
        for _ in range(12):
            self.qapp.processEvents()
            time.sleep(0.01)
        pos_before = win.pose_view.pose_pos.copy()
        trails_before = len(win.pose_view.obj_trails.get(0, ()))
        self.assertEqual(win.pose_view.px_cb.currentText(), "pos_x")
        # Pressing Space on focus widget (without extra canvas click) must pause cleanly
        QTest.keyClick(win.focusWidget() or win.pose_view.canvas, Qt.Key_Space)
        self.qapp.processEvents()
        self.assertTrue(win._paused)
        self.assertTrue(win.pose_view._paused)
        # Mutate backend memory while paused (simulating live MCU firmware running)
        px_sym = resolve_var("pos_x", win.symbols)
        from live_debug.backend import pack_value
        win.backend.write(px_sym.addr, pack_value(px_sym, [9.876]))
        win.pose_view.canvas.az += 15.0
        win.pose_view.canvas.repaint()
        self.assertAlmostEqual(float(win.pose_view.pose_pos[0]), float(pos_before[0]), places=5)
        self.assertEqual(len(win.pose_view.obj_trails.get(0, ())), trails_before)
        QTest.mouseClick(win.pause_btn, Qt.LeftButton)
        self.qapp.processEvents()
        self.assertFalse(win._paused)
        self.assertFalse(win.pose_view._paused)
        win._stop_polling()
        # With polling stopped (and _paused=False), writing backend is immediately read live
        win.backend.write(px_sym.addr, pack_value(px_sym, [9.876]))
        win.pose_view.canvas.repaint()
        self.assertAlmostEqual(float(win.pose_view.pose_pos[0]), 9.876, places=2)

        # Frosted gradient uses theme tint -> clear transparency (not opaque gray #2B303A/#CBD0DA)
        self.assertNotIn("43, 48, 58", frosted_gradient_css(DARK_THEME))
        self.assertNotIn("203, 208, 218", frosted_gradient_css(LIGHT_THEME))

        # Context menu uses FrostedMenu with rounded ARGB frosted blur (not opaque black box)
        dmenu = make_themed_menu(win, DARK_THEME)
        self.assertIsInstance(dmenu, FrostedMenu)
        self.assertEqual(dmenu.objectName(), "frostedMenu")
        self.assertTrue(dmenu.testAttribute(Qt.WA_TranslucentBackground))
        self.assertGreater(dmenu.palette().color(QPalette.Window).lightness(), 15)
        lmenu = make_themed_menu(win, LIGHT_THEME)
        self.assertGreater(lmenu.palette().color(QPalette.Window).lightness(), 180)
        self.assertLess(QColor(LIGHT_THEME["win_bg"]).lightness(), 240)

        # Toggle HUD collapse, log drawer, symbol palette, history, settings
        win.hud.toggle_collapse()
        self.assertTrue(win.hud._collapsed)
        win.hud.toggle_collapse()
        self.assertFalse(win.hud._collapsed)

        win._toggle_log_drawer()
        self.assertTrue(win._log_visible)
        win._toggle_log_drawer()
        self.assertFalse(win._log_visible)

        win._open_symbol_palette()
        self.assertIsNotNone(win._palette_dlg)
        win._palette_dlg.search_edit.setText("demo_pid")
        self.qapp.processEvents()
        self.assertEqual(win._palette_dlg.tree.topLevelItemCount(), 1)
        win._palette_dlg.close()

        win._open_history()
        self.assertIsNotNone(win._hist_dlg)
        win._hist_dlg.close()

        sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)
        self.assertTrue(bool(sdlg.windowFlags() & Qt.FramelessWindowHint))
        self.assertTrue(sdlg.testAttribute(Qt.WA_TranslucentBackground))
        self.assertFalse(hasattr(sdlg, "_color_btns"))
        self.assertGreaterEqual(len(THEME_PRESETS), 12)
        self.assertEqual(len(sdlg._theme_cards), len(THEME_PRESETS))
        orig_tid = win.cfg.get("theme_id", "dark")
        sdlg.select_theme("cyber", live=False)
        self.assertEqual(win.cfg.get("theme_id", "dark"), orig_tid)  # staged until 应用
        sdlg._apply()
        self.assertEqual(win.cfg["theme_id"], "cyber")
        self.assertEqual(win.cfg["accent"], "#66FCF1")
        sdlg.select_theme("paper", live=False)
        self.assertEqual(win.cfg["theme_id"], "cyber")
        sdlg.line_w_spin.setValue(2.4)
        sdlg._apply()
        self.assertEqual(win.cfg["theme_id"], "paper")
        self.assertEqual(win.cfg["theme"], "light")
        self.assertAlmostEqual(win.cfg["wave_line_width"], 2.4)
        sdlg.repaint()
        sdlg._reset()
        self.assertEqual(win.cfg["theme_id"], "paper")
        sdlg._apply()
        self.assertEqual(win.cfg["theme_id"], "dark")
        sdlg.close()

        # Dark mode palette check for non-native QFileDialog (must NOT be white #ffffff)
        win.cfg.update(DARK_THEME)
        win._apply_cfg()
        fd = QFileDialog(win)
        fd.setOption(QFileDialog.DontUseNativeDialog, True)
        base_col = fd.palette().color(QPalette.Base)
        self.assertLess(base_col.lightness(), 80)
        fd.close()

        win.cfg.update(LIGHT_THEME)
        win._apply_cfg()
        win.cfg.update(DARK_THEME)
        win._apply_cfg()

        # #6 Multi-subplot routing & single-channel normalization integration + HUD multi-window badge
        win._focus_kind("wave")
        win._set_watch_subplot("counter", 2)
        c_item = next(w for w in win.watch if w.var.name == "counter")
        self.assertEqual(win.wave_view.canvas.channel_subplot.get("counter"), 2)
        self.assertEqual(win.wave_view.canvas.subplot_count, 3)
        self.assertEqual(win.wave_view.subplot_combo.currentIndex(), 2)
        c_row = win.hud._root_rows["counter"]
        self.assertTrue(c_row.tag_lbl.isVisible())
        self.assertIn("波1", c_row.tag_lbl.text())

        win._toggle_watch_norm("counter")
        self.assertTrue(c_item.normalized)
        self.assertTrue(win.wave_view.canvas.channel_norm.get("counter"))

        win.wave_view.norm_chk.setChecked(True)
        self.assertTrue(win.wave_view.canvas.force_normalize)
        self.assertTrue(win.cfg["wave_normalize"])
        win.wave_view.subplot_combo.setCurrentIndex(3)
        self.assertEqual(win.wave_view.canvas.subplot_count, 4)
        self.assertEqual(win.cfg["wave_subplots"], 4)
        win.wave_view.rem_subplot_btn.click()
        self.assertEqual(win.wave_view.canvas.subplot_count, 3)
        win.wave_view.add_subplot_btn.click()
        self.assertEqual(win.wave_view.canvas.subplot_count, 4)

        # Empty-sample canvas must immediately split into 2 grid panes when adding a subplot
        win._clear_plots()
        win.wave_view.set_subplot_count(1)
        win.wave_view.add_subplot_btn.click()
        win.wave_view.canvas.grab()
        self.assertEqual(len(win.wave_view.canvas._panes), 2)

        # Switching TargetPopover ELF/Mock mode updates target state and clears old watches cleanly
        dlg = TargetPopover(
            win,
            get_state=lambda: {
                "elf": win.elf_path, "device": win.device_name,
                "speed": win.speed_khz, "poll_ms": win.poll_ms, "mock": win.mock_mode,
            },
            on_apply=win._apply_target_state,
            last_dir=win._last_dir,
            remember_dir=win._remember_dir,
        )
        self.assertEqual(dlg.windowType(), Qt.Dialog)
        dlg.elf_edit.setText("/tmp/demo_fw.elf")
        dlg.mock_chk.setChecked(False)
        dlg._finish()
        self.assertEqual(win.elf_path, "/tmp/demo_fw.elf")
        self.assertIn("demo_fw.elf", win.target_btn.text())
        self.assertEqual(win.watch, [])

        win.close()

    def test_pose_batched_mesh_occlusion_and_cleanup(self) -> None:
        from pathlib import Path
        from live_debug.qt_pose import PoseView, default_pose_obj

        def _write_unit_cube_stl(path: Path) -> None:
            pts = [
                (-0.5, -0.5, -0.5), (0.5, -0.5, -0.5), (0.5, 0.5, -0.5), (-0.5, 0.5, -0.5),
                (-0.5, -0.5, 0.5), (0.5, -0.5, 0.5), (0.5, 0.5, 0.5), (-0.5, 0.5, 0.5),
            ]
            faces = [
                (0, 2, 1), (0, 3, 2),  # -Z
                (4, 5, 6), (4, 6, 7),  # +Z
                (0, 1, 5), (0, 5, 4),  # -Y
                (2, 3, 7), (2, 7, 6),  # +Y
                (0, 4, 7), (0, 7, 3),  # -X
                (1, 2, 6), (1, 6, 5),  # +X
            ]
            buf = bytearray(80 + 4 + len(faces) * 50)
            struct.pack_into("<I", buf, 80, len(faces))
            off = 84
            for i0, i1, i2 in faces:
                v0, v1, v2 = pts[i0], pts[i1], pts[i2]
                struct.pack_into("<12fH", buf, off, 0.0, 0.0, 0.0, *v0, *v1, *v2, 0)
                off += 50
            path.write_bytes(buf)

        with tempfile.TemporaryDirectory() as td:
            stl_path = Path(td) / "cube.stl"
            _write_unit_cube_stl(stl_path)
            cfg = dict(DARK_THEME)
            o_back = default_pose_obj()
            o_back.update({"model": "文件", "file": str(stl_path), "max_tris": "8000", "color": "#ff2020", "size": "0.8"})
            o_front = default_pose_obj()
            o_front.update({"model": "文件", "file": str(stl_path), "max_tris": "8000", "color": "#2060ff", "size": "0.8"})

            pos_map = {
                "bx": [0.0], "by": [0.5], "bz": [0.0],
                "fx": [0.0], "fy": [-0.5], "fz": [0.0],
                "idq": [1.0, 0.0, 0.0, 0.0],
            }
            o_back.update({"q": "idq", "px": "bx", "py": "by", "pz": "bz"})
            o_front.update({"q": "idq", "px": "fx", "py": "fy", "pz": "fz"})

            pv = PoseView(
                get_symbol_names=lambda: list(pos_map),
                get_latest_var=pos_map.get,
                get_cfg=lambda: cfg,
                remember_dir=lambda _p, _k="model": None,
                last_dir=lambda _k="model": "",
                log_fn=lambda _m, _l="info": None,
            )
            try:
                pv.resize(480, 360)
                pv.pose_objs = [o_back, o_front]
                pv.pose_sel = 0
                pv._refresh_obj_cb()
                pv._obj_load(0)
                pv.canvas.az = 0.0
                pv.canvas.el = 0.0
                img = pv.canvas.grab().toImage()
                dpr = float(img.devicePixelRatioF()) or 1.0
                cx_px, cy_px = img.width() // 2, img.height() // 2
                # Slightly offset from center axis origin so body-axis lines do not dominate sample
                off = int(round(18 * dpr))
                sample_c = img.pixelColor(cx_px - off, cy_px - off)
                self.assertGreater(
                    sample_c.blue(),
                    sample_c.red() + 40,
                    f"closer blue mesh should occlude farther red mesh, got {sample_c.name()}",
                )
            finally:
                pv.cleanup()
                pv.close()

    def test_pose_large_mesh_async_load_and_disk_cache(self) -> None:
        from pathlib import Path
        from PySide6.QtTest import QTest
        from live_debug.qt_pose import PoseView

        # Write a binary STL > 512 KB (>10,500 tris) to trigger non-blocking spawned worker + .npz cache
        n_tris = 10_500
        buf = bytearray(80 + 4 + n_tris * 50)
        struct.pack_into("<I", buf, 80, n_tris)
        off = 84
        for i in range(n_tris):
            dx = (i % 100) * 0.01
            dy = (i // 100) * 0.01
            struct.pack_into(
                "<12fH", buf, off,
                0.0, 0.0, 1.0,
                dx, dy, 0.0,
                dx + 0.008, dy, 0.0,
                dx, dy + 0.008, 0.0,
                0,
            )
            off += 50

        with tempfile.TemporaryDirectory() as td:
            stl_path = Path(td) / "big_grid.stl"
            stl_path.write_bytes(buf)
            self.assertGreater(stl_path.stat().st_size, 512_000)

            cfg = dict(DARK_THEME)
            pv1 = PoseView(
                get_symbol_names=lambda: [],
                get_latest_var=lambda _n: None,
                get_cfg=lambda: cfg,
                remember_dir=lambda _p, _k="model": None,
                last_dir=lambda _k="model": "",
                log_fn=lambda _m, _l="info": None,
            )
            try:
                t0 = time.perf_counter()
                res0 = pv1.mesh_for(str(stl_path), max_tris=2000)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                self.assertIsNone(res0)
                self.assertLess(dt_ms, 200.0)
                self.assertEqual(len(pv1._mesh_pending), 1)

                t_wait = time.perf_counter()
                while pv1._mesh_pending and (time.perf_counter() - t_wait) < 15.0:
                    QTest.qWait(30)
                self.assertEqual(len(pv1._mesh_pending), 0)
                loaded = pv1.mesh_for(str(stl_path), max_tris=2000)
                self.assertIsNotNone(loaded)
                self.assertLessEqual(len(loaded[1]), 2000 * 1.3)
            finally:
                pv1.cleanup()
                pv1.close()

            # Fresh PoseView must hit persisted .npz disk cache synchronously
            pv2 = PoseView(
                get_symbol_names=lambda: [],
                get_latest_var=lambda _n: None,
                get_cfg=lambda: cfg,
                remember_dir=lambda _p, _k="model": None,
                last_dir=lambda _k="model": "",
                log_fn=lambda _m, _l="info": None,
            )
            try:
                cached = pv2.mesh_for(str(stl_path), max_tris=2000)
                self.assertIsNotNone(cached)
                self.assertEqual(len(pv2._mesh_pending), 0)
            finally:
                pv2.cleanup()
                pv2.close()

    def test_xy_and_fft_signal_math(self) -> None:
        import math
        import numpy as np
        from live_debug.core import WatchItem

        ts = np.linspace(0.0, 2.0, 400, endpoint=False)
        ys = np.sin(2.0 * math.pi * 25.0 * ts)
        freqs, mags, pk_f, _pk_val = compute_fft_spectrum(ts, ys, "Hann", remove_dc=True, db_scale=False)
        self.assertGreater(len(freqs), 10)
        self.assertAlmostEqual(pk_f, 25.0, delta=1.0)
        freqs_db, mags_db, _, _ = compute_fft_spectrum(ts, ys, "Hamming", remove_dc=True, db_scale=True)
        self.assertEqual(len(freqs_db), len(mags_db))

        ix = WatchItem(var=Var("vx", 0x2000_0000, 4, "f32", 1), color="#8AB4F8")
        iy = WatchItem(var=Var("vy", 0x2000_0004, 4, "f32", 1), color="#F28B82")
        for t, x in ((0.0, 0.0), (0.25, 1.0), (0.5, 2.0), (0.75, 3.0), (1.0, 4.0)):
            ix.append_sample(t, [x], struct.pack("<f", x))
        for t, y in ((0.0, 0.0), (1.0, 40.0)):
            iy.append_sample(t, [y], struct.pack("<f", y))
        ts_a, xs_a, ys_a = align_xy_series(ix, iy, win_secs=2.0)
        self.assertGreaterEqual(len(xs_a), 3)
        self.assertAlmostEqual(float(xs_a[1]), 1.0, places=3)
        self.assertAlmostEqual(float(ys_a[1]), 10.0, places=3)
        self.assertEqual(len(ts_a), len(xs_a))

    def test_workspace_multi_window_snap_resize_taskbar_and_hud_badges(self) -> None:
        import math
        import numpy as np

        with tempfile.TemporaryDirectory() as isolated_xdg:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = isolated_xdg
            win = None
            win2 = None
            try:
                win = LiveDebugMainWindow(theme_override="dark")
                win.resize(1360, 820)
                win.cfg["animations"] = False
                win.show()
                self.qapp.processEvents()

                # Non-preset default startup places only 波1 full-screen and '+' spawner button
                self.assertEqual([sw.win_id for sw in win.stage.windows], ["wave-1"])
                self.assertIn("wave-1", win._taskbar_btns)
                self.assertNotIn("pose-1", win._taskbar_btns)
                self.assertTrue(win.add_win_btn.isVisible())

                # Connect Mock backend & populate symbols
                win.mock_mode = True
                win._toggle_connect("attach")
                self.qapp.processEvents()

                # WaveView right drawer toggle & width clamping
                wv1 = win.wave_view
                self.assertIsInstance(wv1, WaveView)
                self.assertFalse(wv1.drawer.isVisible())
                wv1._toggle_drawer()
                self.qapp.processEvents()
                self.assertTrue(wv1.drawer.isVisible())
                self.assertLessEqual(
                    wv1.toggle_btn.x() + wv1.toggle_btn.width(),
                    wv1.drawer.x() + 2,
                )
                wv1._toggle_drawer()

                # Spawn extra components: Wave2, XY1, FFT1
                sw_w2 = win._spawn_component("wave")
                sw_xy = win._spawn_component("xy")
                sw_fft = win._spawn_component("fft")
                self.qapp.processEvents()
                self.assertIn(sw_w2.win_id, win._taskbar_btns)
                self.assertIn(sw_xy.win_id, win._taskbar_btns)
                self.assertIn(sw_fft.win_id, win._taskbar_btns)

                # Test restoring XY1 to float & 8-way bottom-right border resize
                win.stage.restore_window(sw_xy.win_id, QRect(80, 70, 520, 360))
                self.qapp.processEvents()
                w0, h0 = sw_xy.width(), sw_xy.height()
                self.assertEqual(sw_xy._hit_edges(QPoint(w0 - 2, h0 - 2)), "se")
                lp0 = QPointF(float(w0 - 2), float(h0 - 2))
                gp0 = QPointF(sw_xy.mapToGlobal(QPoint(w0 - 2, h0 - 2)))
                sw_xy.mousePressEvent(
                    QMouseEvent(QEvent.MouseButtonPress, lp0, gp0, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
                )
                gp1 = gp0 + QPointF(70.0, 50.0)
                lp1 = QPointF(float(w0 + 68), float(h0 + 48))
                sw_xy.mouseMoveEvent(
                    QMouseEvent(QEvent.MouseMove, lp1, gp1, Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
                )
                sw_xy.mouseReleaseEvent(
                    QMouseEvent(QEvent.MouseButtonRelease, lp1, gp1, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
                )
                self.qapp.processEvents()
                self.assertGreaterEqual(sw_xy.width(), w0 + 40)
                self.assertGreaterEqual(sw_xy.height(), h0 + 30)

                # Test Win11 top snap bar reveal & snapping to top-right quarter ('tr')
                top_mid = QPoint(win.stage.width() // 2, 10)
                win.stage._on_window_drag_move(sw_xy, top_mid)
                self.assertTrue(win.stage._top_snap_bar.isVisible())
                bar = win.stage._top_snap_bar
                tr_rect = next(r for z, r in bar._slot_rects if z == "tr")
                tr_pt = bar.pos() + QPoint(int(tr_rect.center().x()), int(tr_rect.center().y()))
                win.stage._on_window_drag_move(sw_xy, tr_pt)
                self.assertEqual(win.stage._active_snap_target, "tr")
                win.stage._on_window_drag_end(sw_xy, tr_pt)
                self.assertEqual(sw_xy.snap_zone, "tr")
                self.assertEqual(sw_xy.geometry(), snap_zone_rect("tr", win.stage.rect()))

                # Left / right / corner snap presets + taskbar minimize & focus toggle
                win.stage.snap_window("wave-1", "left")
                win.stage.snap_window(sw_fft.win_id, "br")
                self.assertEqual(win.stage.find_window("wave-1").geometry(), snap_zone_rect("left", win.stage.rect()))
                self.assertEqual(sw_fft.geometry(), snap_zone_rect("br", win.stage.rect()))
                win.stage.focus_window("wave-1")
                self.assertEqual(win.stage.active_window().win_id, "wave-1")
                win.stage.toggle_taskbar_window("wave-1")  # active click -> minimizes when others visible
                self.assertTrue(win.stage.find_window("wave-1").minimized)
                win.stage.toggle_taskbar_window("wave-1")  # minimized click -> restores & focuses
                self.assertFalse(win.stage.find_window("wave-1").minimized)
                self.assertEqual(win.stage.active_window().win_id, "wave-1")

                # Independent window variable binding + auto sync into HUD + multi-window tags
                sin_var = resolve_var("rpy_x", win.symbols)
                cos_var = resolve_var("rpy_y", win.symbols)
                tri_var = resolve_var("counter", win.symbols)
                self.assertIsNotNone(sin_var)
                self.assertIsNotNone(cos_var)
                self.assertIsNotNone(tri_var)

                wv1.add_var(sin_var.name)
                xv: XYPlotView = sw_xy.content
                # Pick XY X-axis variable directly via SymbolPaletteDialog ('变量索引')
                xv.x_pick_btn.click()
                self.qapp.processEvents()
                self.assertIsNotNone(win._picker_dlg)
                self.assertTrue(win._picker_dlg.isVisible())
                win._picker_dlg._on_add_watch(cos_var)
                self.qapp.processEvents()
                self.assertFalse(win._picker_dlg.isVisible())
                self.assertEqual(xv.canvas.x_var, cos_var.name)
                self.assertEqual(xv.x_edit.text(), cos_var.name)
                xv.set_y_var(sin_var.name)
                self.assertEqual(xv.y_edit.text(), sin_var.name)

                # Dimmed eye-friendly Light theme luminance bounds
                self.assertGreaterEqual(QColor(LIGHT_THEME["plot_bg"]).lightness(), 180)
                self.assertLessEqual(QColor(LIGHT_THEME["plot_bg"]).lightness(), 212)
                self.assertLessEqual(QColor(LIGHT_THEME["win_bg"]).lightness(), 205)

                fv: FFTView = sw_fft.content
                fv.add_var(sin_var.name)
                fv.add_var(tri_var.name)
                self.qapp.processEvents()

                # All 3 vars auto-joined global watch & HUD
                watched_map = {w.var.name: w for w in win.watch}
                self.assertIn(sin_var.name, watched_map)
                self.assertIn(cos_var.name, watched_map)
                self.assertIn(tri_var.name, watched_map)
                self.assertIn(sin_var.name, win.hud._root_rows)
                self.assertIn(cos_var.name, win.hud._root_rows)

                # Multi-window tags on shared variable & per-wave isolation
                sin_row = win.hud._root_rows[sin_var.name]
                tag_txt = sin_row.tag_lbl.text()
                self.assertIn("波1", tag_txt)
                self.assertIn("XY1", tag_txt)
                self.assertIn("FFT1", tag_txt)
                self.assertEqual([it.var.name for it in wv1.canvas._filtered_items(False, False)], [sin_var.name])
                wv2: WaveView = sw_w2.content
                self.assertEqual(wv2.canvas._filtered_items(False, False), [])

                # Zero horizontal jitter in WatchRowWidget across huge numeric changes
                x0 = sin_row.val_lbl.x()
                w_val = sin_row.val_lbl.width()
                tag_r0 = sin_row.tag_lbl.geometry().right()
                self.assertEqual(w_val, 84)
                for sample_txt in ("0", "-123456.789", "0.5", "[1.23, -4.56]"):
                    sin_row.set_value_text(sample_txt)
                    self.qapp.processEvents()
                    self.assertEqual(sin_row.val_lbl.x(), x0)
                    self.assertEqual(sin_row.val_lbl.width(), 84)
                    self.assertEqual(sin_row.tag_lbl.geometry().right(), tag_r0)

                # Removing from FFT1 only drops FFT1 badge while keeping global capsule & Wave1/XY1
                fv.remove_var(sin_var.name)
                self.qapp.processEvents()
                self.assertIn(sin_var.name, win.hud._root_rows)
                self.assertNotIn("FFT1", sin_row.tag_lbl.text())
                self.assertIn("波1", sin_row.tag_lbl.text())
                self.assertIn("XY1", sin_row.tag_lbl.text())

                # Feed 25 Hz waveforms and repaint XY1 & FFT1 offscreen canvases cleanly
                t_arr = np.linspace(0.0, 2.0, 300, endpoint=False)
                for t_val in t_arr:
                    v_cos = math.cos(2.0 * math.pi * 25.0 * t_val)
                    v_sin = math.sin(2.0 * math.pi * 25.0 * t_val)
                    watched_map[cos_var.name].append_sample(float(t_val), [v_cos], struct.pack("<f", v_cos))
                    watched_map[sin_var.name].append_sample(float(t_val), [v_sin], struct.pack("<f", v_sin))
                fv.add_var(sin_var.name)
                xv.canvas.repaint()
                fv.canvas.repaint()
                self.assertIsNotNone(xv.canvas._frame_pix)
                self.assertIsNotNone(fv.canvas._frame_pix)

                # Light theme repaint check across all workspace windows & drawers
                win.cfg["theme"] = "light"
                win.cfg.update(LIGHT_THEME)
                win._apply_cfg()
                self.qapp.processEvents()

                # Close + relaunch starts completely fresh (single clean Wave 1, zero old windows/vars)
                win.close()
                win = None
                win2 = LiveDebugMainWindow(theme_override="dark")
                self.qapp.processEvents()
                self.assertEqual([sw.kind for sw in win2.stage.windows], ["wave"])
                self.assertEqual(win2.stage.windows[0].title, "波形 1")
                self.assertEqual(win2.watch, [])
            finally:
                if win is not None:
                    win.close()
                if win2 is not None:
                    win2.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_fft_multi_peak_auto_center_and_mock_waves(self) -> None:
        import math
        import numpy as np
        from live_debug.backend import MockBackend

        mb = MockBackend()
        mb.connect()
        expected = (
            "sin_5hz", "sin_15hz", "cos_15hz", "sin_40hz",
            "mix_dual", "mix_triple", "am_mod",
            "square_wave", "triangle_wave", "sawtooth_wave",
            "pwm_pulse", "step_damped", "white_noise",
        )
        for nm in expected:
            self.assertIn(nm, mb.symbols)
        mb.tick()
        for nm in expected:
            v = mb.symbols[nm]
            raw = mb.read(v.addr, v.total_bytes)
            val = struct.unpack("<f", raw)[0]
            self.assertTrue(math.isfinite(val))

        # Single peak at 25 Hz on 125 Hz Nyquist -> auto-center keeps 25 Hz at the center
        ts = np.linspace(0.0, 2.0, 500, endpoint=False)  # fs=250 -> Nyq=125 Hz
        ys_single = np.sin(2.0 * math.pi * 25.0 * ts)
        freqs1, mags1, _, _ = compute_fft_spectrum(ts, ys_single, "Hann", True, False)
        pks1 = extract_significant_peaks(freqs1, mags1, db_scale=False, remove_dc=True)
        lo1, hi1 = compute_fft_auto_range([pks1], float(freqs1[-1]), db_scale=False)
        self.assertAlmostEqual(0.5 * (lo1 + hi1), 25.0, delta=1.5)
        self.assertLess(hi1, 60.0)

        # Dual-frequency mix (8 Hz + 32 Hz) -> detects BOTH peaks and centers both inside zoomed span
        ys_dual = np.sin(2.0 * math.pi * 8.0 * ts) + 0.65 * np.sin(2.0 * math.pi * 32.0 * ts)
        freqs2, mags2, _, _ = compute_fft_spectrum(ts, ys_dual, "Hann", True, False)
        pks2 = extract_significant_peaks(freqs2, mags2, db_scale=False, remove_dc=True)
        pk_fs = [round(f, 1) for f, _ in pks2]
        self.assertTrue(any(abs(f - 8.0) < 1.2 for f in pk_fs))
        self.assertTrue(any(abs(f - 32.0) < 1.2 for f in pk_fs))
        lo2, hi2 = compute_fft_auto_range([pks2], float(freqs2[-1]), db_scale=False)
        self.assertLessEqual(lo2, 8.0)
        self.assertGreaterEqual(hi2, 32.0)
        self.assertLess(hi2, 70.0)

        # FFTView manual frequency range + reset + dump/load persistence
        fv = FFTView(get_watch=lambda: [], get_cfg=lambda: dict(DARK_THEME))
        fv.load_state({"freq_mode": "手动范围", "fmin": 6.0, "fmax": 42.0})
        self.assertEqual(fv.canvas.freq_mode, "手动范围")
        self.assertAlmostEqual(fv.canvas.fmin_custom, 6.0)
        self.assertAlmostEqual(fv.canvas.fmax_custom, 42.0)
        fv.canvas.reset_freq_range()
        self.assertEqual(fv.canvas.freq_mode, "全频段")
        st = fv.dump_state()
        self.assertEqual(st["freq_mode"], "全频段")
        fv.close()

    def test_target_presets_empty_3d_gemini_backdrop_and_animations(self) -> None:
        with tempfile.TemporaryDirectory() as isolated_xdg:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = isolated_xdg
            win = None
            try:
                win = LiveDebugMainWindow(theme_override="dark")
                win.resize(1280, 800)
                win.show()
                self.qapp.processEvents()

                # Verify desktop backdrop edges are darker than component plot background
                bg_pix = win.stage.grab().toImage()
                edge_rgb = bg_pix.pixelColor(8, 8)
                edge_luma = 0.299 * edge_rgb.red() + 0.587 * edge_rgb.green() + 0.114 * edge_rgb.blue()
                plot_rgb = QColor(DARK_THEME["plot_bg"])
                plot_luma = 0.299 * plot_rgb.red() + 0.587 * plot_rgb.green() + 0.114 * plot_rgb.blue()
                self.assertLess(edge_luma, plot_luma + 14.0)

                # Spawn first 3D Pose window -> starts completely BLANK (0 objects, pure coord grid)
                win.cfg["animations"] = True
                sw_p1 = win._spawn_component("pose")
                for _ in range(12):
                    self.qapp.processEvents()
                    time.sleep(0.02)
                pv1 = sw_p1.content
                self.assertEqual(pv1.pose_objs, [])
                self.assertIsNone(pv1.pose_R)
                pv1.canvas.repaint()

                # Add 1 object with STL path and imu_quat binding in 3D1
                win.mock_mode = True
                win._toggle_connect("attach")
                pv1._obj_add()
                pv1.file_path = "/tmp/demo_drone.stl"
                pv1.model_cb.setCurrentText("文件")
                pv1.bind_variable("q_single", "imu_quat")
                self.assertEqual(len(pv1.pose_objs), 1)

                # Spawn second 3D Pose window -> MUST still start blank (never inherits 3D1's STL/object)
                sw_p2 = win._spawn_component("pose")
                self.qapp.processEvents()
                pv2 = sw_p2.content
                self.assertEqual(pv2.pose_objs, [])
                self.assertEqual(pv2.file_path, "")

                # Test close animation removes 3D2 cleanly
                win.stage.close_window(sw_p2.win_id)
                for _ in range(12):
                    self.qapp.processEvents()
                    time.sleep(0.02)
                self.assertIsNone(win.stage.find_window(sw_p2.win_id))

                # Configure Wave1, FFT1, XY1 and save complete workspace preset inside TargetPopover
                wv1 = win.stage.find_window("wave-1").content
                wv1.add_var("mix_dual")
                sw_fft = win._spawn_component("fft")
                fv = sw_fft.content
                fv.add_var("mix_dual")
                fv.freq_mode_cb.setCurrentText("自动居中")
                win._tile_windows("h")
                for _ in range(12):
                    self.qapp.processEvents()
                    time.sleep(0.02)

                pop = TargetPopover(
                    win,
                    get_state=lambda: {
                        "elf": "/tmp/drone_fc.elf",
                        "device": "STM32H743VIT6",
                        "speed": 12000,
                        "poll_ms": 2.0,
                        "mock": True,
                    },
                    on_apply=win._apply_target_state,
                    last_dir=win._last_dir,
                    remember_dir=win._remember_dir,
                    get_presets=lambda: dict(win.cfg.get("presets") or {}),
                    active_preset=str(win.cfg.get("active_preset", "") or ""),
                    on_save_preset=win._save_workspace_preset,
                    on_apply_preset=win._apply_workspace_preset,
                    on_delete_preset=win._delete_workspace_preset,
                )
                self.assertTrue(hasattr(pop, "save_preset_btn"))
                self.assertTrue(hasattr(pop, "apply_preset_btn"))
                pop.elf_edit.setText("/tmp/drone_fc.elf")
                pop.dev_cb.setCurrentText("STM32H743VIT6")
                pop.speed_spin.setValue(12000)
                pop.poll_spin.setValue(2.0)
                pop.mock_chk.setChecked(True)
                win._save_workspace_preset("飞控联调", pop._current_target_dict())
                pop.close()

                # Clear workspace & mutate target away from preset
                win._stop_session()
                win.stage.clear_all_windows()
                with win._state_lock:
                    win.watch = []
                win._apply_target_state({"elf": "", "device": "Cortex-M4", "speed": 1000, "poll_ms": 10.0, "mock": False})
                self.assertEqual(len(win.stage.windows), 0)

                # Apply preset via TargetPopover -> restores target + 3D STL + waves + FFT settings
                pop2 = TargetPopover(
                    win,
                    get_state=lambda: {
                        "elf": win.elf_path, "device": win.device_name,
                        "speed": win.speed_khz, "poll_ms": win.poll_ms, "mock": win.mock_mode,
                    },
                    on_apply=win._apply_target_state,
                    last_dir=win._last_dir,
                    remember_dir=win._remember_dir,
                    get_presets=lambda: dict(win.cfg.get("presets") or {}),
                    active_preset="",
                    on_save_preset=win._save_workspace_preset,
                    on_apply_preset=win._apply_workspace_preset,
                    on_delete_preset=win._delete_workspace_preset,
                )
                idx = pop2.preset_cb.findData("飞控联调")
                self.assertGreater(idx, 0)
                pop2.preset_cb.setCurrentIndex(idx)
                pop2._apply_selected_preset()
                self.qapp.processEvents()

                self.assertEqual(win.elf_path, "/tmp/drone_fc.elf")
                self.assertEqual(win.device_name, "STM32H743VIT6")
                self.assertEqual(win.speed_khz, 12000)
                self.assertAlmostEqual(win.poll_ms, 2.0, places=2)
                self.assertTrue(win.mock_mode)
                self.assertEqual({sw.kind for sw in win.stage.windows}, {"wave", "pose", "fft"})
                restored_p = next(sw.content for sw in win.stage.windows if sw.kind == "pose")
                self.assertEqual(len(restored_p.pose_objs), 1)
                self.assertEqual(restored_p.pose_objs[0]["file"], "/tmp/demo_drone.stl")
                self.assertEqual(restored_p.pose_objs[0]["q"], "imu_quat")
                self.assertIn("mix_dual", {w.var.name for w in win.watch})
                self.assertIn("imu_quat", {w.var.name for w in win.watch})
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_render_perf_optimizations_and_isolation(self) -> None:
        import numpy as np
        from live_debug.core import WatchItem
        from live_debug.qt_plots import _decimate_xy_pixels, _downsample_fft_bins, FFTView

        # 1. _decimate_xy_pixels collapses dense stationary/looping curves while keeping endpoints & tail
        t = np.linspace(0.0, 4.0, 4000)
        px = 200.0 + 150.0 * np.sin(2.0 * np.pi * 15.0 * t)
        py = 150.0 + 120.0 * np.cos(2.0 * np.pi * 15.0 * t)
        dpx, dpy = _decimate_xy_pixels(px, py, min_step=1.35, max_pts=650)
        self.assertLessEqual(len(dpx), 650)
        self.assertAlmostEqual(float(dpx[0]), float(px[0]), places=4)
        self.assertAlmostEqual(float(dpx[-1]), float(px[-1]), places=4)
        self.assertAlmostEqual(float(dpy[-1]), float(py[-1]), places=4)

        # Stationary input collapses cleanly to endpoints
        spx, spy = _decimate_xy_pixels(np.full(500, 100.0), np.full(500, 80.0))
        self.assertEqual(len(spx), 2)
        self.assertEqual(len(spy), 2)

        # 2. _downsample_fft_bins preserves exact maximum peak amplitude
        freqs = np.linspace(0.0, 500.0, 8193)
        mags = np.full_like(freqs, 0.01)
        mags[3211] = 4.25
        sf, sm = _downsample_fft_bins(freqs, mags, 0.0, 500.0, target_bins=400)
        self.assertLessEqual(len(sf), 401)
        self.assertAlmostEqual(float(sm.max()), 4.25, places=6)

        # 3. FFTCanvasWidget populates _fft_cache & reuses cached spectrum when data unchanged
        var = Var(name="sig_a", addr=0x20000100, size=4, dtype="f32")
        it = WatchItem(var=var, maxlen=1024, color="#8AB4F8", visible=True)
        for k in range(256):
            tk = 1.0 + k * 0.004
            it.append_sample(tk, [float(np.sin(2.0 * np.pi * 20.0 * tk))], b"")
        fv = FFTView(get_watch=lambda: [it], get_cfg=lambda: dict(DARK_THEME))
        fv.resize(480, 320)
        fv.add_var("sig_a")
        fv.show()
        QTest.qWaitForWindowExposed(fv, 1000)
        self.qapp.processEvents()
        fv.canvas.repaint()
        self.assertGreaterEqual(fv.canvas._paint_gen, 1)
        self.assertIn("sig_a", fv.canvas._fft_cache)
        cached_entry = fv.canvas._fft_cache["sig_a"]
        fv.canvas.repaint()
        self.assertIs(fv.canvas._fft_cache["sig_a"], cached_entry)
        fv.close()

        # 4. Multi-window stage avoids offscreen QGraphicsEffect blur & sibling cascade repaints
        with tempfile.TemporaryDirectory() as isolated_xdg:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = isolated_xdg
            win = None
            try:
                win = LiveDebugMainWindow(theme_override="dark")
                win.resize(1200, 800)
                win.cfg["animations"] = False
                win.show()
                self.qapp.processEvents()
                self.assertIsNone(win.hud.graphicsEffect())
                sw_w = win.stage.windows[0]
                win.stage.snap_window(sw_w.win_id, "tl")
                sw_x = win._spawn_component("xy", snap_zone="bl", animate=False)
                self.qapp.processEvents()
                for sw in win.stage.windows:
                    self.assertIsNone(sw.graphicsEffect())
                gen_x_before = sw_x.content.canvas._paint_gen
                sw_w.content.canvas.repaint()
                self.qapp.processEvents()
                self.assertEqual(sw_x.content.canvas._paint_gen, gen_x_before)
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_ab_dual_cursors_stats_and_drag(self) -> None:
        import math
        import numpy as np
        from PySide6.QtCore import Qt
        from live_debug.core import WatchItem, compute_interval_stats, fmt_dt_interval
        from live_debug.qt_wave import WaveView

        # 1. Exact analytical checks on compute_interval_stats & fmt_dt_interval
        var = Var(name="sine10", addr=0x20001000, size=4, dtype="f32")
        it = WatchItem(var=var, maxlen=4000, color="#8AB4F8", visible=True)
        for k in range(1001):
            tk = k * 0.001  # 1000 Hz over [0.0, 1.0]
            it.append_sample(tk, [math.sin(2.0 * math.pi * 10.0 * tk)], b"")

        # Full 10 Hz period [0.1, 0.2] -> val_a=0, val_b=0, mean~0, rms~1/sqrt(2), p2p~2.0
        st = compute_interval_stats(it, 0.100, 0.200, render_style="折线")
        self.assertIsNotNone(st)
        self.assertAlmostEqual(float(st["val_a"]), 0.0, places=3)
        self.assertAlmostEqual(float(st["val_b"]), 0.0, places=3)
        self.assertAlmostEqual(float(st["delta"]), 0.0, places=3)
        self.assertAlmostEqual(float(st["mean"]), 0.0, delta=0.01)
        self.assertAlmostEqual(float(st["rms"]), math.sqrt(0.5), delta=0.01)
        self.assertAlmostEqual(float(st["p2p"]), 2.0, delta=0.02)

        # Quarter period [0.000, 0.025] -> A=0, B=1 -> B - A = +1.0; swapped [0.025, 0.000] -> -1.0
        st_q = compute_interval_stats(it, 0.000, 0.025, render_style="折线")
        self.assertAlmostEqual(float(st_q["delta"]), 1.0, places=3)
        st_rev = compute_interval_stats(it, 0.025, 0.000, render_style="折线")
        self.assertAlmostEqual(float(st_rev["delta"]), -1.0, places=3)

        dt_s, fq_s = fmt_dt_interval(0.100)
        self.assertIn("100.00 ms", dt_s)
        self.assertIn("10.00 Hz", fq_s)

        # 2. WaveView dual A/B cursor interaction, stats bar & horizontal badge drag
        cfg = dict(DARK_THEME)
        cfg["animations"] = False
        wv = WaveView(get_watch=lambda: [it], get_cfg=lambda: cfg)
        wv.resize(780, 480)
        wv.show()
        QTest.qWaitForWindowExposed(wv, 1000)
        self.qapp.processEvents()
        wv.canvas.win_secs = 1.0
        wv.canvas.render_style = "折线"
        wv.canvas.repaint()
        self.qapp.processEvents()
        self.assertFalse(wv.cursor_bar.isVisible())

        # Middle-click two positions on canvas -> creates A & B cursors and displays stats bar
        x_a = int(wv.canvas.width() * 0.35)
        x_b = int(wv.canvas.width() * 0.70)
        y_mid = int(wv.canvas.height() * 0.5)
        QTest.mouseClick(wv.canvas, Qt.MiddleButton, Qt.NoModifier, QPoint(x_a, y_mid))
        self.qapp.processEvents()
        self.assertEqual(len(wv.canvas._markers), 1)
        self.assertFalse(wv.cursor_bar.isVisible())

        QTest.mouseClick(wv.canvas, Qt.MiddleButton, Qt.NoModifier, QPoint(x_b, y_mid))
        self.qapp.processEvents()
        wv.canvas.repaint()
        self.qapp.processEvents()
        self.assertEqual(len(wv.canvas._markers), 2)
        self.assertTrue(wv.cursor_bar.isVisible())
        self.assertIn("sine10", wv._stat_rows)
        self.assertIn("Hz", wv._ab_freq_lbl.text())

        # Swap A / B reverses delta sign
        dt_before = float(wv._last_cursor_snap["dt"])
        self.assertGreater(dt_before, 0.0)
        wv._ab_swap_btn.click()
        self.qapp.processEvents()
        self.assertAlmostEqual(float(wv._last_cursor_snap["dt"]), -dt_before, places=6)

        # Drag cursor A's top badge horizontally -> updates A timestamp cleanly
        badge_a = next((rect, tm) for _idx, rect, tm, role in wv.canvas._marker_badges if role == "A")
        b_center = badge_a[0].center().toPoint()
        t_a_old = float(wv.canvas._cursor_a)
        QTest.mousePress(wv.canvas, Qt.LeftButton, Qt.NoModifier, b_center)
        QTest.mouseMove(wv.canvas, QPoint(b_center.x() - 40, b_center.y()))
        QTest.mouseRelease(wv.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(b_center.x() - 40, b_center.y()))
        self.qapp.processEvents()
        self.assertLess(float(wv.canvas._cursor_a), t_a_old)

        # Clear removes all markers & hides stats bar
        wv._ab_clear_btn.click()
        self.qapp.processEvents()
        self.assertEqual(len(wv.canvas._markers), 0)
        self.assertFalse(wv.cursor_bar.isVisible())
        wv.close()

    def test_ab_interval_curve_fitting_methods_and_dialog(self) -> None:
        import math
        import numpy as np
        from PySide6.QtTest import QTest
        from live_debug.core import WatchItem, extract_interval_xy, fit_interval_curve
        from live_debug.qt_wave import WaveView

        t0 = 1.0
        ts = np.linspace(t0, t0 + 1.0, 201)
        tau = ts - t0

        def _eval_code(res: dict, t_pt: float) -> float:
            return float(eval(res["code_expr"], {"__builtins__": {}, "math": math, "t": float(t_pt)}))

        # 1. Linear & Polynomial (both relative t0 and absolute t)
        y_lin = 2.5 * ts - 1.2
        r_lin = fit_interval_curve(ts, y_lin, "linear", {"time_base": "absolute"})
        self.assertTrue(r_lin["ok"])
        self.assertGreater(r_lin["r2"], 0.999999)
        self.assertAlmostEqual(_eval_code(r_lin, 1.37), 2.5 * 1.37 - 1.2, places=4)

        y_poly = 1.5 * (tau ** 3) - 2.0 * (tau ** 2) + 0.5 * tau + 4.0
        r_poly = fit_interval_curve(ts, y_poly, "poly", {"degree": 3, "time_base": "relative", "t0": t0})
        self.assertTrue(r_poly["ok"])
        self.assertGreater(r_poly["r2"], 0.999999)
        self.assertIn("(t - 1.0000)", r_poly["formula_t"])
        self.assertAlmostEqual(_eval_code(r_poly, 1.45), 1.5 * (0.45 ** 3) - 2.0 * (0.45 ** 2) + 0.5 * 0.45 + 4.0, places=4)

        # 2. Sine wave (FFT auto frequency + fixed frequency)
        y_sin = 3.2 * np.sin(2.0 * math.pi * 8.0 * tau + 0.7) - 0.5
        r_sin = fit_interval_curve(ts, y_sin, "sine", {"freq_hz": 0.0, "fix_freq": False, "time_base": "relative", "t0": t0})
        self.assertTrue(r_sin["ok"])
        self.assertGreater(r_sin["r2"], 0.9999)
        self.assertAlmostEqual(r_sin["params"]["f (Hz)"], 8.0, delta=0.05)
        self.assertAlmostEqual(r_sin["params"]["A"], 3.2, delta=0.05)
        self.assertAlmostEqual(_eval_code(r_sin, 1.31), float(3.2 * math.sin(2.0 * math.pi * 8.0 * 0.31 + 0.7) - 0.5), places=2)

        r_sin_fix = fit_interval_curve(ts, y_sin, "sine", {"freq_hz": 8.0, "fix_freq": True, "time_base": "relative", "t0": t0})
        self.assertTrue(r_sin_fix["ok"])
        self.assertAlmostEqual(r_sin_fix["params"]["f (Hz)"], 8.0, places=6)
        self.assertGreater(r_sin_fix["r2"], 0.999999)

        # 3. Exponential decay with offset + time constant note
        y_exp = 4.0 * np.exp(-2.5 * tau) + 1.2
        r_exp = fit_interval_curve(ts, y_exp, "exp", {"with_offset": True, "time_base": "relative", "t0": t0})
        self.assertTrue(r_exp["ok"])
        self.assertGreater(r_exp["r2"], 0.9999)
        self.assertAlmostEqual(r_exp["params"]["b"], -2.5, delta=0.02)
        self.assertIn("τ_rc", r_exp["note"])
        self.assertAlmostEqual(_eval_code(r_exp, 1.4), float(4.0 * math.exp(-2.5 * 0.4) + 1.2), places=3)

        # 4. Logarithmic fit
        y_log = 2.0 * np.log(tau + 1.0) + 0.5
        r_log = fit_interval_curve(ts, y_log, "log", {"x_shift": 1.0, "time_base": "relative", "t0": t0})
        self.assertTrue(r_log["ok"])
        self.assertGreater(r_log["r2"], 0.999999)
        self.assertAlmostEqual(_eval_code(r_log, 1.6), 2.0 * math.log(1.6) + 0.5, places=4)

        # 5. Power-law fit
        y_pow = 3.0 * np.power(tau + 0.5, 1.5)
        r_pow = fit_interval_curve(ts, y_pow, "power", {"with_offset": False, "x_shift": 0.5, "time_base": "relative", "t0": t0})
        self.assertTrue(r_pow["ok"])
        self.assertGreater(r_pow["r2"], 0.99999)
        self.assertAlmostEqual(_eval_code(r_pow, 1.4), 3.0 * (0.9 ** 1.5), places=3)

        # 6. Gaussian pulse fit
        y_gau = 5.0 * np.exp(-0.5 * ((tau - 0.45) / 0.1) ** 2) + 0.8
        r_gau = fit_interval_curve(ts, y_gau, "gaussian", {"with_offset": True, "time_base": "relative", "t0": t0})
        self.assertTrue(r_gau["ok"])
        self.assertGreater(r_gau["r2"], 0.9999)
        self.assertAlmostEqual(r_gau["params"]["μ"], 0.45, delta=0.01)
        self.assertAlmostEqual(r_gau["params"]["σ"], 0.1, delta=0.01)
        self.assertAlmostEqual(_eval_code(r_gau, 1.45), 5.8, places=2)

        # 7. WaveView cursor bar fit button -> CurveFitDialog -> parameter switch -> overlay curve
        var = Var(name="fit_sig", addr=0x20002000, size=4, dtype="f32")
        it = WatchItem(var=var, maxlen=2000, color="#8AB4F8", visible=True)
        for tk, yk in zip(ts, y_poly):
            it.append_sample(float(tk), [float(yk)], b"")
        xt, xy = extract_interval_xy(it, t0 + 0.1, t0 + 0.9)
        self.assertGreater(len(xt), 100)

        cfg = dict(DARK_THEME)
        cfg["animations"] = False
        wv = WaveView(get_watch=lambda: [it], get_cfg=lambda: cfg)
        wv.resize(840, 520)
        wv.show()
        QTest.qWaitForWindowExposed(wv, 1000)
        wv.canvas.place_default_ab()
        self.qapp.processEvents()
        self.assertTrue(wv.cursor_bar.isVisible())
        self.assertTrue(wv._ab_fit_btn.isVisible())

        dlg = wv.open_fit_dialog("poly")
        self.qapp.processEvents()
        self.assertEqual(dlg.param_stack.currentIndex(), 1)
        dlg.poly_deg_spin.setValue(3)
        res_dlg = dlg.run_fit()
        self.qapp.processEvents()
        self.assertTrue(res_dlg["ok"])
        self.assertGreater(res_dlg["r2"], 0.9999)
        self.assertIn("y(t) =", dlg.formula_t_edit.text())
        self.assertIn("fit_sig", wv.canvas._fit_overlays)
        wv.canvas.repaint()

        # Switch method dynamically to "sine" -> switches param stack & updates parameters
        dlg.set_method("sine")
        self.qapp.processEvents()
        self.assertEqual(dlg.param_stack.currentIndex(), 2)
        dlg.clear_ov_btn.click()
        self.qapp.processEvents()
        self.assertEqual(len(wv.canvas._fit_overlays), 0)
        dlg.close()
        wv.cleanup()
        wv.close()

    def _make_wave_item(self, name: str, color: str, ts, ys) -> WatchItem:
        it = WatchItem(Var(name=name, addr=0x20000000, size=4, dtype="f32"), color=color)
        for t, y in zip(ts, ys):
            it.append_sample(float(t), [float(y)], b"")
        return it

    def test_ab_fit_menu_qaction_gaussian_and_damped_sine_live_update(self) -> None:
        cfg = dict(DARK_THEME)
        ts = np.linspace(10.0, 12.0, 220)
        tau = ts - 10.0
        y_gw = 1.0 + 3.5 * np.exp(-0.5 * ((ts - 11.0) / 0.55) ** 2)
        y_ds = 2.0 + 4.5 * np.exp(-1.4 * tau) * np.sin(2.0 * math.pi * 2.5 * tau + 0.4)
        tp = np.linspace(10.5, 14.5, 220)
        y_pw = 10.0 - 1.8 * np.power(tp - 10.0 + 0.1, 0.45)

        items = [
            self._make_wave_item("gauss_wide", "#6EA8FE", ts, y_gw),
            self._make_wave_item("step_damped", "#4ADE80", ts, y_ds),
            self._make_wave_item("power_neg", "#F5B841", tp, y_pw),
        ]
        wv = WaveView(get_watch=lambda: items, get_cfg=lambda: cfg)
        wv.resize(900, 520)
        wv.show()
        self.qapp.processEvents()
        wv.canvas.add_marker(10.0)
        wv.canvas.add_marker(12.0)
        self.qapp.processEvents()

        def _trigger_gauss_menu(menu_self, _pos, *args, **kwargs):
            for act in menu_self.actions():
                if "高斯脉冲拟合" in act.text():
                    act.trigger()
                    return act
            return None

        with patch.object(FrostedMenu, "exec", _trigger_gauss_menu):
            wv._ab_fit_btn.click()
        self.qapp.processEvents()

        dlg = wv._fit_dlg
        self.assertIsNotNone(dlg)
        self.assertEqual(dlg.method_cb.currentData(), "gaussian")
        self.assertEqual(dlg.param_stack.currentIndex(), 7)
        self.assertIsNotNone(dlg._last_result)
        self.assertTrue(dlg._last_result["ok"])
        self.assertGreater(dlg._last_result["r2"], 0.999)
        self.assertEqual(len(wv.canvas._fit_overlays), 1)

        # Live auto-recompute when switching variable & method via debounced timer
        idx_ds_var = dlg.var_cb.findData("step_damped")
        idx_ds_m = dlg.method_cb.findData("damped_sine")
        self.assertGreaterEqual(idx_ds_var, 0)
        self.assertGreaterEqual(idx_ds_m, 0)
        dlg.var_cb.setCurrentIndex(idx_ds_var)
        dlg.method_cb.setCurrentIndex(idx_ds_m)
        QTest.qWait(90)
        self.qapp.processEvents()

        self.assertEqual(dlg.param_stack.currentIndex(), 3)
        self.assertTrue(dlg._last_result["ok"])
        self.assertGreater(dlg._last_result["r2"], 0.999)
        self.assertIn("exp(", dlg.formula_t_edit.text())

        # Power fit with concave negative shift (t0=10.0 -> interval on [10.5, 14.5])
        wv.canvas.clear_markers()
        wv.canvas.add_marker(10.5)
        wv.canvas.add_marker(14.5)
        self.qapp.processEvents()
        dlg.var_cb.setCurrentIndex(dlg.var_cb.findData("power_neg"))
        dlg.method_cb.setCurrentIndex(dlg.method_cb.findData("power"))
        dlg.t0_spin.setValue(10.0)
        QTest.qWait(90)
        self.qapp.processEvents()
        self.assertTrue(dlg.pow_off_chk.isChecked())
        self.assertTrue(dlg._last_result["ok"])
        self.assertGreater(dlg._last_result["r2"], 0.999)

        dlg.close()
        wv.cleanup()
        wv.close()

    def test_ab_interval_spectrum_analysis_peaks_and_live_drag(self) -> None:
        cfg = dict(DARK_THEME)
        ts = np.linspace(0.0, 3.0, 601)  # 200 Hz sample rate
        ys = 3.0 + 2.0 * np.sin(2.0 * math.pi * 5.0 * ts) + 1.2 * np.sin(2.0 * math.pi * 15.0 * ts)
        # Inject strong 42 Hz burst strictly OUTSIDE the [A, B] interval
        outside = (ts < 0.45) | (ts > 2.55)
        ys = np.where(outside, ys + 5.0 * np.sin(2.0 * math.pi * 42.0 * ts), ys)

        items = [self._make_wave_item("mix_dual", "#F5B841", ts, ys)]
        wv = WaveView(get_watch=lambda: items, get_cfg=lambda: cfg)
        wv.resize(900, 520)
        wv.show()
        self.qapp.processEvents()

        self.assertTrue(hasattr(wv, "_ab_fft_btn"))
        wv.canvas.add_marker(0.55)
        wv.canvas.add_marker(2.45)
        self.qapp.processEvents()
        self.assertTrue(wv.cursor_bar.isVisible())

        wv._ab_fft_btn.click()
        self.qapp.processEvents()

        sdlg = wv._spec_dlg
        self.assertIsNotNone(sdlg)
        self.assertTrue(sdlg.isVisible())
        self.assertEqual(len(sdlg._last_spectra), 1)
        pks = sdlg._last_spectra[0]["peaks"]
        peak_freqs = [f for f, _ in pks]
        self.assertTrue(any(abs(f - 5.0) <= 0.25 for f in peak_freqs), f"Missing 5Hz peak in {peak_freqs}")
        self.assertTrue(any(abs(f - 15.0) <= 0.25 for f in peak_freqs), f"Missing 15Hz peak in {peak_freqs}")
        self.assertFalse(any(abs(f - 42.0) <= 1.5 for f in peak_freqs), f"Outside 42Hz leaked into A/B: {peak_freqs}")
        self.assertGreaterEqual(sdlg._peaks_model.rowCount(), 2)

        # Toggle dB scale, Blackman window, and manual range cleanly
        sdlg.db_chk.setChecked(True)
        sdlg.win_cb.setCurrentText("Blackman")
        sdlg.fmode_cb.setCurrentIndex(sdlg.fmode_cb.findData("manual"))
        sdlg.fmin_spin.setValue(2.0)
        sdlg.fmax_spin.setValue(22.0)
        self.qapp.processEvents()
        self.assertGreaterEqual(sdlg._peaks_model.rowCount(), 2)

        # Swapping A/B keeps IntervalSpectrumDialog live-synced without crashing
        old_lbl = sdlg._interval_lbl.text()
        wv.canvas.clear_markers()
        wv.canvas.add_marker(0.65)
        wv.canvas.add_marker(2.15)
        self.qapp.processEvents()
        self.assertNotEqual(sdlg._interval_lbl.text(), old_lbl)

        sdlg.close()
        wv.cleanup()
        wv.close()

    def test_multi_subplot_channel_selection_under_live_repaints(self) -> None:
        cfg = dict(DARK_THEME)
        ts = np.linspace(0.0, 2.0, 160)
        it1 = self._make_wave_item("ch_sub1", "#6EA8FE", ts, 1.5 + 2.0 * np.sin(2.0 * math.pi * 2.0 * ts))
        it2 = self._make_wave_item("ch_sub2", "#4ADE80", ts, -1.0 + 3.0 * ts)
        it1.subplot_idx = 0
        it2.subplot_idx = 1
        items = [it1, it2]

        wv = WaveView(get_watch=lambda: items, get_cfg=lambda: cfg)
        wv.set_subplot_count(2)
        wv.resize(900, 540)
        wv.show()
        self.qapp.processEvents()

        wv.canvas.add_marker(0.2)
        wv.canvas.add_marker(1.8)
        self.qapp.processEvents()

        dlg = wv.open_fit_dialog("sine")
        self.qapp.processEvents()
        self.assertEqual(dlg.var_cb.currentData(), "ch_sub1")
        self.assertIn("ch_sub1", wv.canvas._fit_overlays)

        # Opening var_cb popup while live samples arrive and canvas repaints must NOT reset or close popup
        dlg.var_cb.showPopup()
        dlg.var_cb.view().setCurrentIndex(dlg.var_cb.model().index(1, 0))
        self.qapp.processEvents()
        QTest.qWait(80)
        it1.append_sample(2.02, [1.5], b"")
        it2.append_sample(2.02, [5.06], b"")
        wv.canvas.repaint()
        wv.canvas._emit_cursor_stats(force=True)
        self.qapp.processEvents()
        self.assertTrue(dlg.var_cb.view().isVisible())
        self.assertEqual(dlg.var_cb.view().currentIndex().row(), 1)
        dlg.var_cb.hidePopup()

        # Select second subplot channel -> switch to linear and verify overlay & R²
        dlg.var_cb.setCurrentIndex(dlg.var_cb.findData("ch_sub2"))
        dlg.method_cb.setCurrentIndex(dlg.method_cb.findData("linear"))
        QTest.qWait(90)
        self.qapp.processEvents()
        self.assertEqual(dlg.var_cb.currentData(), "ch_sub2")
        self.assertTrue(dlg._last_result["ok"])
        self.assertGreater(dlg._last_result["r2"], 0.999)
        self.assertIn("ch_sub2", wv.canvas._fit_overlays)

        # Dynamically added 3rd subplot variable appears cleanly when popup opens
        it3 = self._make_wave_item("ch_sub3", "#F5B841", ts, 2.0 * np.exp(-1.5 * ts))
        it3.subplot_idx = 2
        items.append(it3)
        wv.set_subplot_count(3)
        dlg.var_cb.showPopup()
        self.qapp.processEvents()
        self.assertEqual([dlg.var_cb.itemData(i) for i in range(dlg.var_cb.count())], ["ch_sub1", "ch_sub2", "ch_sub3"])
        dlg.var_cb.hidePopup()

        # Same popup protection holds for IntervalSpectrumDialog
        sdlg = wv.open_interval_spectrum_dialog()
        self.qapp.processEvents()
        sdlg.var_cb.showPopup()
        sdlg.var_cb.view().setCurrentIndex(sdlg.var_cb.model().index(2, 0))
        self.qapp.processEvents()
        QTest.qWait(80)
        wv.canvas.repaint()
        self.qapp.processEvents()
        self.assertTrue(sdlg.var_cb.view().isVisible())
        self.assertEqual(sdlg.var_cb.view().currentIndex().row(), 2)
        sdlg.var_cb.hidePopup()

        sdlg.close()
        dlg.close()
        wv.cleanup()
        wv.close()

    def test_backdrop_dithered_custom_image_blur_and_translucency(self) -> None:
        from PySide6.QtGui import QImage

        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.resize(1100, 700)
            win.show()
            self.qapp.processEvents()

            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                img_path = tf.name
            try:
                img = QImage(320, 180, QImage.Format_RGB32)
                img.fill(QColor("#3B5998"))
                self.assertTrue(img.save(img_path))

                sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)
                tab_titles = [sdlg.tabs.tabText(i) for i in range(sdlg.tabs.count())]
                self.assertIn("桌面背景", tab_titles)

                sdlg._bg_image_path = img_path
                sdlg.bg_path_edit.setText(img_path)
                sdlg.bg_fit_cb.setCurrentIndex(sdlg.bg_fit_cb.findData("contain"))
                sdlg.bg_blur_spin.setValue(16)
                sdlg.bg_opacity_spin.setValue(88)
                sdlg.bg_dim_spin.setValue(30)
                sdlg.bg_win_op_spin.setValue(76)
                sdlg._apply()
                self.qapp.processEvents()

                self.assertEqual(win.cfg["bg_image_path"], img_path)
                self.assertEqual(win.cfg["bg_fit"], "contain")
                self.assertEqual(win.cfg["bg_blur"], 16)
                self.assertEqual(win.cfg["bg_opacity"], 88)
                self.assertEqual(win.cfg["bg_dim"], 30)
                self.assertEqual(win.cfg["bg_win_opacity"], 76)

                wv = win.wave_view
                self.assertIsNotNone(wv)
                wv.canvas.repaint()
                self.qapp.processEvents()
                self.assertFalse(wv.canvas.testAttribute(Qt.WA_OpaquePaintEvent))
                self.assertIsNotNone(wv.canvas._frame_pix)
                self.assertTrue(wv.canvas._frame_pix.hasAlphaChannel())

                win.stage.repaint()
                self.qapp.processEvents()
                dpix = win.stage.desktop_backdrop_pixmap()
                self.assertIsNotNone(dpix)
                self.assertFalse(dpix.isNull())

                sdlg._reset()
                self.assertEqual(win.cfg["bg_image_path"], img_path)  # reset only stages until 应用
                sdlg._apply()
                self.qapp.processEvents()
                self.assertEqual(win.cfg["bg_image_path"], "")
                self.assertEqual(win.cfg["bg_win_opacity"], 100)
                wv.canvas.repaint()
                self.assertTrue(wv.canvas.testAttribute(Qt.WA_OpaquePaintEvent))
                sdlg.close()
            finally:
                if os.path.exists(img_path):
                    os.unlink(img_path)
        finally:
            win.close()

    def test_subwindow_drag_resize_and_fractional_dpr_backdrop_leave_no_trails(self) -> None:
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QImage, QPainter, QPixmap
        from live_debug.qt_theme import invalidate_backdrop_caches, paint_canvas_backdrop, paint_desktop_backdrop

        def _img_rgba(img: QImage) -> np.ndarray:
            rgba = img.convertToFormat(QImage.Format_RGBA8888)
            raw = np.frombuffer(rgba.constBits(), dtype=np.uint8, count=rgba.height() * rgba.bytesPerLine())
            return raw.reshape(rgba.height(), rgba.bytesPerLine())[:, : rgba.width() * 4].reshape(
                rgba.height(), rgba.width(), 4
            ).copy()

        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            win.resize(1001, 703)
            win.show()
            QTest.qWait(60)

            # 1. Fractional DPR (1.25x) cache-miss vs cache-hit must render bit-for-bit identical pixels
            for fn, extra in (
                (paint_desktop_backdrop, {}),
                (paint_canvas_backdrop, {"bg_win_opacity": 100}),
                (paint_canvas_backdrop, {"bg_win_opacity": 60}),
            ):
                invalidate_backdrop_caches()
                cfg_test = {**win.cfg, **extra}
                p1 = QPixmap(1252, 779)
                p1.setDevicePixelRatio(1.25)
                p1.fill(Qt.transparent)
                qp1 = QPainter(p1)
                fn(qp1, QRectF(0.0, 0.0, 1001.0, 623.0), cfg_test)
                qp1.end()

                p2 = QPixmap(1252, 779)
                p2.setDevicePixelRatio(1.25)
                p2.fill(Qt.transparent)
                qp2 = QPainter(p2)
                fn(qp2, QRectF(0.0, 0.0, 1001.0, 623.0), cfg_test)
                qp2.end()

                self.assertEqual(int(np.abs(_img_rgba(p1.toImage()).astype(int) - _img_rgba(p2.toImage()).astype(int)).max()), 0)

            # 2. Dragging, resizing, and minimizing subwindow must leave zero shadow trails on backingStore
            sw = win.stage.windows[0]
            for win_opacity in (100, 60):
                win.cfg["bg_win_opacity"] = win_opacity
                win._apply_cfg()
                win.stage.restore_window(sw.win_id, QRect(140, 160, 380, 260))
                win.stage.update()
                QTest.qWait(60)

                tb = sw.title_bar
                pt = tb.rect().center()
                QTest.mousePress(tb, Qt.LeftButton, pos=pt)
                QTest.qWait(15)
                for _ in range(5):
                    QTest.mouseMove(tb, pt + QPoint(24, 16))
                    QTest.qWait(15)
                for _ in range(3):
                    QTest.mouseMove(tb, pt + QPoint(-22, -14))
                    QTest.qWait(15)
                QTest.mouseRelease(tb, Qt.LeftButton, pos=pt)

                # Exercise edge resize as well
                r_pt = QPoint(sw.width() - 2, sw.height() - 2)
                QTest.mousePress(sw, Qt.LeftButton, pos=r_pt)
                QTest.qWait(15)
                QTest.mouseMove(sw, QPoint(sw.width() + 24, sw.height() + 18))
                QTest.qWait(15)
                QTest.mouseMove(sw, QPoint(sw.width() - 18, sw.height() - 12))
                QTest.qWait(15)
                QTest.mouseRelease(sw, Qt.LeftButton, pos=QPoint(sw.width() - 2, sw.height() - 2))
                QTest.qWait(50)

                bs = win.backingStore()
                self.assertIsNotNone(bs)
                pd_drag = bs.paintDevice()
                self.assertIsInstance(pd_drag, QImage)
                a_drag = _img_rgba(pd_drag)

                win.stage.update()
                QTest.qWait(60)
                a_clean = _img_rgba(bs.paintDevice())

                diff = np.abs(a_drag.astype(int) - a_clean.astype(int)).max(axis=2)
                ys, xs = np.where(diff > 0)
                st_tl = win.stage.mapTo(win, QPoint(0, 0))
                hg = win.hud.geometry().translated(st_tl)
                dpr = float(win.devicePixelRatioF()) or 1.0
                hx0 = int(hg.x() * dpr) - 1
                hy0 = int(hg.y() * dpr) - 1
                hx1 = int((hg.x() + hg.width()) * dpr) + 1
                hy1 = int((hg.y() + hg.height()) * dpr) + 1
                in_hud = (xs >= hx0) & (xs <= hx1) & (ys >= hy0) & (ys <= hy1)
                self.assertEqual(int((~in_hud).sum()), 0)
        finally:
            win.close()

    def test_stop_keeps_connection_rerun_clears_and_disconnect_clears(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.resize(1100, 700)
            win.mock_mode = True
            win.poll_ms = 2.0
            win.show()
            win._toggle_connect("attach")
            sym = resolve_var("sin_5hz", win.symbols)
            self.assertIsNotNone(sym)
            win._add_watch(sym)
            self.qapp.processEvents()

            win._start_polling()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.35 and win.watch[0].sample_count < 8:
                self.qapp.processEvents()
                time.sleep(0.01)
            n_first = win.watch[0].sample_count
            self.assertGreaterEqual(n_first, 8)

            # Stop via stop_btn: MUST keep backend connected and keep waveform data visible!
            QTest.mouseClick(win.stop_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertFalse(win._running)
            self.assertIsNotNone(win.backend)
            self.assertTrue(win.backend.connected)
            self.assertEqual(win.conn_btn.text(), "断开")
            self.assertTrue(win.start_btn.isEnabled())
            self.assertEqual(win.watch[0].sample_count, n_first)

            # Re-run: MUST zero/clear old samples first before collecting fresh t ≈ 0 samples
            win._start_polling()
            self.assertEqual(win.watch[0].sample_count, 0)
            t1 = time.monotonic()
            while time.monotonic() - t1 < 0.35 and win.watch[0].sample_count < 6:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.assertGreaterEqual(win.watch[0].sample_count, 6)
            self.assertLess(float(win.watch[0].times_view()[0]), 0.15)

            # Disconnect: MUST clear plots & watch values cleanly
            QTest.mouseClick(win.conn_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertFalse(win._running)
            self.assertIsNone(win.backend)
            self.assertEqual(win.conn_btn.text(), "连接 ▾")
            self.assertEqual(win.watch[0].sample_count, 0)
            self.assertEqual(win.watch[0].last_vals, [])
        finally:
            win.close()

    def test_real_mcu_halt_and_resume_pause_mode(self) -> None:
        from types import SimpleNamespace
        from live_debug.backend import JLinkBackend, pack_value

        # 1. MockBackend freeze & seamless resume clock
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.resize(1100, 700)
            win.mock_mode = True
            win.poll_ms = 2.0
            win.show()
            win._toggle_connect("attach")
            cnt_sym = resolve_var("counter", win.symbols)
            self.assertIsNotNone(cnt_sym)
            win._add_watch(cnt_sym)
            win._start_polling()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.35 and win.watch[0].sample_count < 6:
                self.qapp.processEvents()
                time.sleep(0.01)

            QTest.mouseClick(win.pause_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertTrue(win._paused)
            self.assertTrue(win.backend.is_halted())
            self.assertEqual(win.pause_btn.text(), "▶ 恢复")

            raw_frozen = win.backend.read(cnt_sym.addr, cnt_sym.total_bytes)
            time.sleep(0.06)
            win.backend.tick()
            self.assertEqual(win.backend.read(cnt_sym.addr, cnt_sym.total_bytes), raw_frozen)
            t_last_paused = float(win.watch[0].times_view()[-1])

            QTest.qWait(90)
            QTest.mouseClick(win.pause_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertFalse(win._paused)
            self.assertFalse(win.backend.is_halted())
            self.assertEqual(win.pause_btn.text(), "暂停")

            n_before_resumed = win.watch[0].sample_count
            t1 = time.monotonic()
            while time.monotonic() - t1 < 0.35 and win.watch[0].sample_count <= n_before_resumed + 2:
                self.qapp.processEvents()
                time.sleep(0.01)
            t_after_resumed = float(win.watch[0].times_view()[n_before_resumed])
            self.assertLess(t_after_resumed - t_last_paused, 0.06)

            # 2. JLinkBackend hardware Halt / Restart verification + clean resume on disconnect
            win._stop_session()
            events: list[str] = []
            halted_state = {"val": False}

            def _halt():
                halted_state["val"] = True
                events.append("halt")

            def _restart():
                halted_state["val"] = False
                events.append("restart")

            jb = JLinkBackend(device="STM32F407IG")
            jb._jlink = SimpleNamespace(
                halt=_halt,
                halted=lambda: halted_state["val"],
                restart=_restart,
                register_read=lambda reg: 0x08001234 if reg == 15 else 0,
                memory_read=lambda addr, sz: pack_value(cnt_sym, [42]),
                memory_write=lambda addr, data: None,
                close=lambda: events.append("close"),
            )
            jb._connected = True
            win.backend = jb
            win.start_btn.setEnabled(True)
            win.pause_btn.setEnabled(True)

            QTest.mouseClick(win.pause_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertEqual(events, ["halt"])
            self.assertTrue(win._paused)
            self.assertIn("0x08001234", win._status_text)

            QTest.mouseClick(win.pause_btn, Qt.LeftButton)
            self.qapp.processEvents()
            self.assertEqual(events, ["halt", "restart"])
            self.assertFalse(win._paused)

            # Pausing again and disconnecting must resume MCU cleanly before close
            QTest.mouseClick(win.pause_btn, Qt.LeftButton)
            win._stop_session()
            self.assertEqual(events, ["halt", "restart", "halt", "restart", "close"])
        finally:
            win.close()

    def test_stm32_hss_jitter_stall_and_all_views_pause_resume(self) -> None:
        import ctypes
        from types import SimpleNamespace
        from live_debug.backend import JLinkBackend
        from live_debug.qt_plots import FFTView, XYPlotView, align_xy_series, compute_fft_spectrum
        from live_debug.qt_pose import PoseView

        # 1. Verify JLinkBackend.hss_read guards backward jitter (no +4294.967s wrap) and frozen ts_u32 stall
        jl_unit = JLinkBackend(device="STM32F407IG")
        pkts: list[bytes] = []

        class _UnitDll:
            _hss_fake_dll = True

            def JLINK_HSS_GetCaps(self, caps_ptr):
                arr = ctypes.cast(caps_ptr, ctypes.POINTER(ctypes.c_uint32))
                arr[0], arr[1], arr[2] = 16, 2000, 0x3
                return 0

            def JLINK_HSS_Start(self, descs, n, period_us, flags):
                return 0

            def JLINK_HSS_Stop(self):
                return 0

            def JLINK_HSS_Read(self, buf, sz):
                if not pkts:
                    return 0
                raw = pkts.pop(0)[:sz]
                ctypes.memmove(buf, raw, len(raw))
                return len(raw)

        jl_unit._jlink = SimpleNamespace(_dll=_UnitDll(), _hss_fake_dll=True, close=lambda: None)
        jl_unit._connected = True
        ok, err = jl_unit.hss_start([(0x2000_0000, 4)], period_us=500, t_anchor=1.0)
        self.assertTrue(ok, err)
        # Normal start (1_000_000), backward jitter (999_500 -> would wrap +4294.967s), recovery (1_000_500)
        pkts.append(
            struct.pack("<IfIfIf", 1_000_000, 1.0, 999_500, 2.0, 1_000_500, 3.0)
        )
        out = jl_unit.hss_read()
        self.assertEqual(len(out), 3)
        self.assertAlmostEqual(out[0][0], 1.0, places=6)
        self.assertAlmostEqual(out[1][0], 1.0005, places=6)
        self.assertAlmostEqual(out[2][0], 1.0015, places=6)
        # Simulated probe timestamp freeze after >= 50ms: must advance monotonically
        jl_unit._hss_last_progress_mono = time.monotonic() - 0.1
        pkts.append(struct.pack("<IfIf", 1_000_500, 4.0, 1_000_500, 5.0))
        out_stalled = jl_unit.hss_read()
        self.assertGreater(out_stalled[0][0], out[2][0])
        self.assertGreater(out_stalled[1][0], out_stalled[0][0])
        jl_unit.hss_stop()

        # 2. Full 4-view integration across Halt/Resume (jitter + silent HSS stop -> SWD fallback) & Stop->Run
        class _FakeProbe:
            def __init__(self, silent_after_resume: bool = False):
                self.silent_after_resume = silent_after_resume
                self._halted = False
                self._hss_running = False
                self._blocks: list[tuple[int, int]] = []
                self._period_us = 1000
                self._start_count = 0
                self._read_calls = 0
                self._t_start = time.monotonic()
                self._last_emit = time.monotonic()
                self._hss_fake_dll = True
                self._dll = self._make_dll()

            def _sample(self, addr: int, sz: int, t_val: float) -> bytes:
                buf = bytearray(sz)
                for off in range(0, sz, 4):
                    a = addr + off
                    v = 0.0
                    if a == 0x2000_0000:
                        v = math.sin(2.0 * math.pi * 5.0 * t_val)
                    elif a == 0x2000_0004:
                        v = math.cos(2.0 * math.pi * 5.0 * t_val)
                    elif a == 0x2000_0010:
                        v = math.cos(0.5 * t_val)
                    elif a == 0x2000_0014:
                        v = math.sin(0.5 * t_val)
                    struct.pack_into("<f", buf, off, v)
                return bytes(buf)

            def _make_dll(self):
                probe = self

                class _Dll:
                    _hss_fake_dll = True

                    def JLINK_HSS_GetCaps(self, caps_ptr):
                        arr = ctypes.cast(caps_ptr, ctypes.POINTER(ctypes.c_uint32))
                        arr[0], arr[1], arr[2] = 16, 2000, 0x3
                        return 0

                    def JLINK_HSS_Start(self, descs, n, period_us, flags):
                        probe._start_count += 1
                        probe._blocks = [(int(descs[i].Addr), int(descs[i].NumBytes)) for i in range(n)]
                        probe._period_us = max(500, int(period_us))
                        probe._read_calls = 0
                        probe._last_emit = time.monotonic()
                        probe._hss_running = not (probe.silent_after_resume and probe._start_count >= 2)
                        return 0

                    def JLINK_HSS_Stop(self):
                        probe._hss_running = False
                        return 0

                    def JLINK_HSS_Read(self, buf, sz):
                        if not probe._hss_running:
                            return 0
                        now = time.monotonic()
                        step = probe._period_us * 1e-6
                        cnt = min(32, int((now - probe._last_emit) / step))
                        if cnt <= 0:
                            return 0
                        probe._read_calls += 1
                        chunks = []
                        for k in range(cnt):
                            ts_t = probe._last_emit + (k + 1) * step
                            ts_us = int((ts_t - probe._t_start) * 1_000_000) & 0xFFFFFFFF
                            if not probe.silent_after_resume and probe._start_count >= 2 and probe._read_calls == 2 and k == 0:
                                ts_us = (ts_us - 2500) & 0xFFFFFFFF
                            t_val = 0.0 if probe._halted else (ts_t - probe._t_start)
                            chunks.append(
                                struct.pack("<I", ts_us)
                                + b"".join(probe._sample(a, bsz, t_val) for a, bsz in probe._blocks)
                            )
                        probe._last_emit += cnt * step
                        raw = b"".join(chunks)[:sz]
                        ctypes.memmove(buf, raw, len(raw))
                        return len(raw)

                return _Dll()

            def halted(self):
                return self._halted

            def halt(self):
                self._halted = True
                return True

            def restart(self):
                self._halted = False
                return True

            def register_read(self, reg):
                return 0x08001234

            def memory_read(self, addr, sz):
                t_val = 0.0 if self._halted else (time.monotonic() - self._t_start)
                return list(self._sample(addr, sz, t_val))

            def close(self):
                pass

        for silent_mode in (False, True):
            with tempfile.TemporaryDirectory() as isolated_xdg:
                old_xdg = os.environ.get("XDG_CONFIG_HOME")
                os.environ["XDG_CONFIG_HOME"] = isolated_xdg
                win = None
                try:
                    win = LiveDebugMainWindow(theme_override="dark")
                    win.cfg["animations"] = False
                    win.cfg["jlink_hss"] = True
                    win.poll_ms = 1.0
                    win.resize(1100, 700)
                    win.show()

                    jb = JLinkBackend(device="STM32F407IG")
                    jb._jlink = _FakeProbe(silent_after_resume=silent_mode)
                    jb._connected = True
                    win.backend = jb

                    f32 = TypeNode("base", "float", 4, dtype="f32")
                    q_arr = TypeNode("array", "float[4]", 16, count=4, elem=f32)
                    win.symbols = [
                        Var("sin_a", 0x2000_0000, 4, "f32", 1),
                        Var("cos_b", 0x2000_0004, 4, "f32", 1),
                        Var("imu_quat", 0x2000_0010, 16, "f32", 4, layout=q_arr),
                    ]
                    for sym in win.symbols:
                        win._add_watch(sym)

                    wv_sw = win._spawn_component("wave", "Wave", state={"vars": ["sin_a", "cos_b"], "win_secs": 2.0})
                    xy_sw = win._spawn_component("xy", "XY", state={"x_var": "sin_a", "y_var": "cos_b", "win_secs": 4.0})
                    ff_sw = win._spawn_component("fft", "FFT", state={"vars": ["sin_a"], "win_secs": 2.0})
                    po_sw = win._spawn_component(
                        "pose",
                        "3D",
                        state={
                            "pose_objects": [
                                {"mode": "四元数 (wxyz)", "q": "imu_quat", "model": "正方体", "fill": "实心", "size": "0.5"}
                            ]
                        },
                    )
                    wv, xy, ff, po = wv_sw.content, xy_sw.content, ff_sw.content, po_sw.content
                    self.qapp.processEvents()

                    def _spin(secs: float) -> None:
                        deadline = time.monotonic() + secs
                        while time.monotonic() < deadline:
                            self.qapp.processEvents()
                            time.sleep(0.01)

                    win._start_polling()
                    _spin(0.22)
                    sin_it, cos_it, quat_it = win.watch[0], win.watch[1], win.watch[2]
                    self.assertGreaterEqual(sin_it.sample_count, 30)

                    QTest.mouseClick(win.pause_btn, Qt.LeftButton)
                    self.qapp.processEvents()
                    self.assertTrue(win._paused)
                    n_paused = sin_it.sample_count
                    t_paused = float(sin_it.times_view()[-1])

                    _spin(0.08)
                    QTest.mouseClick(win.pause_btn, Qt.LeftButton)
                    self.qapp.processEvents()
                    self.assertFalse(win._paused)

                    _spin(0.38 if silent_mode else 0.25)
                    n_resumed = sin_it.sample_count
                    self.assertGreater(n_resumed, n_paused + 15)
                    ts_all = sin_it.times_view()
                    self.assertLess(float(ts_all[-1]), 10.0)
                    self.assertGreater(float(ts_all[-1]), t_paused + 0.05)

                    wv.canvas.repaint()
                    xy.canvas.repaint()
                    ff.canvas.repaint()
                    po.canvas.repaint()
                    self.assertIsNotNone(wv.canvas._view)
                    _tx, ax, ay = align_xy_series(sin_it, cos_it, xy.canvas.win_secs)
                    self.assertGreater(len(ax), 20)
                    freqs, _mags, _pkf, _pkv = compute_fft_spectrum(
                        sin_it.times_view(), sin_it.disp_view(), "Hann", True, False
                    )
                    self.assertGreater(len(freqs), 8)
                    _pos, rot_m, _wait = po._solve_obj(po.pose_objs[0])
                    self.assertIsNotNone(rot_m)

                    # Stop -> Run must clear FFT cache cleanly and start fresh at t ~ 0
                    QTest.mouseClick(win.stop_btn, Qt.LeftButton)
                    self.qapp.processEvents()
                    self.assertTrue(bool(ff.canvas._fft_cache))
                    win._start_polling()
                    self.assertEqual(len(ff.canvas._fft_cache), 0)
                    _spin(0.42 if silent_mode else 0.25)
                    self.assertGreater(sin_it.sample_count, 20)
                    self.assertLess(float(sin_it.times_view()[0]), 0.45 if silent_mode else 0.15)
                    if silent_mode:
                        self.assertTrue(win._acq_mode.startswith("SWD"))
                    win._stop_polling()
                finally:
                    if win is not None:
                        win.close()
                    if old_xdg is None:
                        os.environ.pop("XDG_CONFIG_HOME", None)
                    else:
                        os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_low_freq_multivar_hss_fallback_probe_mem_and_crisp_wide_wave(self) -> None:
        import ctypes
        from types import SimpleNamespace
        from live_debug.backend import JLinkBackend
        from live_debug.qt_wave import _GLWaveRenderer

        # 1. hss_read suppresses bogus >50ms probe timer skips ahead of wall clock & increments hss_glitch_count
        jb = JLinkBackend(device="STM32F407IG")
        pkts: list[bytes] = []
        mem_free = {"val": 32768}

        class _V9Dll:
            _hss_fake_dll = True

            def JLINKARM_EMU_GetMaxMemBlock(self):
                return mem_free["val"]

            def JLINK_HSS_GetCaps(self, caps_ptr):
                arr = ctypes.cast(caps_ptr, ctypes.POINTER(ctypes.c_uint32))
                arr[0], arr[1], arr[2] = 10, 1000, 0x2
                return 0

            def JLINK_HSS_Start(self, descs, n, period_us, flags):
                return 0

            def JLINK_HSS_Stop(self):
                return 0

            def JLINK_HSS_Read(self, buf, sz):
                if not pkts:
                    return 0
                raw = pkts.pop(0)[:sz]
                ctypes.memmove(buf, raw, len(raw))
                return len(raw)

        jb._jlink = SimpleNamespace(_dll=_V9Dll(), _hss_fake_dll=True, close=lambda: None)
        jb._connected = True
        ok, err = jb.hss_start([(0x2000_0000, 4)], period_us=1000, t_anchor=0.0)
        self.assertTrue(ok, err)
        # Bogus +469ms and +391ms probe skips inside 1ms real wall time must not stretch t_sec to 0.86s
        pkts.append(struct.pack("<IfIfIf", 1000, 1.0, 470_000, 2.0, 861_000, 3.0))
        out = jb.hss_read()
        self.assertEqual(len(out), 3)
        self.assertLess(out[-1][0], 0.01)
        self.assertEqual(jb.hss_glitch_count, 2)
        jb.hss_stop()

        # Low probe free memory (<4096 B) must abort hss_start safely instead of exhausting probe heap
        mem_free["val"] = 368
        ok_low, err_low = jb.hss_start([(0x2000_0000, 4)], period_us=1000, t_anchor=0.0)
        self.assertFalse(ok_low)
        self.assertIn("368", err_low)
        mem_free["val"] = 32768

        # 2. On max_freq <= 1000 probe, adding a 2nd non-adjacent var switches cleanly from HSS to SWD
        with tempfile.TemporaryDirectory() as isolated_xdg:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = isolated_xdg
            win = None
            try:
                started_periods: list[int] = []

                class _V9Probe:
                    def __init__(self):
                        self._halted = False
                        self._hss_running = False
                        self._blocks: list[tuple[int, int]] = []
                        self._t0 = time.monotonic()
                        self._last_emit = time.monotonic()
                        self._hss_fake_dll = True
                        self._dll = self._make_dll()

                    def _make_dll(self):
                        p = self

                        class _D:
                            _hss_fake_dll = True

                            def JLINKARM_EMU_GetMaxMemBlock(self):
                                return 32768

                            def JLINK_HSS_GetCaps(self, caps_ptr):
                                arr = ctypes.cast(caps_ptr, ctypes.POINTER(ctypes.c_uint32))
                                arr[0], arr[1], arr[2] = 10, 1000, 0x2
                                return 0

                            def JLINK_HSS_Start(self, descs, n, period_us, flags):
                                started_periods.append(int(period_us))
                                p._blocks = [(int(descs[i].Addr), int(descs[i].NumBytes)) for i in range(n)]
                                p._hss_running = True
                                p._last_emit = time.monotonic()
                                return 0

                            def JLINK_HSS_Stop(self):
                                p._hss_running = False
                                return 0

                            def JLINK_HSS_Read(self, buf, sz):
                                if not p._hss_running:
                                    return 0
                                now = time.monotonic()
                                cnt = min(16, int((now - p._last_emit) / 0.001))
                                if cnt <= 0:
                                    return 0
                                chunks = []
                                for k in range(cnt):
                                    t_s = p._last_emit + (k + 1) * 0.001
                                    ts_us = int((t_s - p._t0) * 1_000_000) & 0xFFFFFFFF
                                    v = math.sin(2.0 * math.pi * 5.0 * (t_s - p._t0))
                                    chunks.append(
                                        struct.pack("<I", ts_us)
                                        + b"".join(struct.pack("<f", v) * (bsz // 4) for _a, bsz in p._blocks)
                                    )
                                p._last_emit += cnt * 0.001
                                raw = b"".join(chunks)[:sz]
                                ctypes.memmove(buf, raw, len(raw))
                                return len(raw)

                        return _D()

                    def halted(self):
                        return self._halted

                    def halt(self):
                        self._halted = True
                        return True

                    def restart(self):
                        self._halted = False
                        return True

                    def memory_read(self, addr, sz):
                        v = math.sin(2.0 * math.pi * 5.0 * (time.monotonic() - self._t0))
                        return list(struct.pack("<f", v) * max(1, sz // 4))[:sz]

                    def close(self):
                        pass

                win = LiveDebugMainWindow(theme_override="dark")
                win.cfg["animations"] = False
                win.cfg["jlink_hss"] = True
                win.poll_ms = 1.0  # 1000 Hz within 1000 Hz probe HSS cap (multivar still falls back to SWD)
                win.show()

                be = JLinkBackend(device="STM32F407IG")
                be._jlink = _V9Probe()
                be._connected = True
                win.backend = be

                v1 = Var("v1", 0x2000_0000, 4, "f32", 1)
                v2 = Var("v2", 0x2000_2000, 4, "f32", 1)
                win.symbols = [v1, v2]
                win._add_watch(v1)
                win._start_polling()

                t0 = time.monotonic()
                while time.monotonic() - t0 < 0.25 and win.watch[0].sample_count < 20:
                    self.qapp.processEvents()
                    time.sleep(0.01)
                self.assertEqual(started_periods[0], 1000)
                self.assertEqual(win._acq_mode, "HSS")

                # Add a 2nd scattered variable (>128 B apart): switches cleanly to SWD without hanging
                win._add_watch(v2)
                t1 = time.monotonic()
                while time.monotonic() - t1 < 0.35 and (win.watch[1].sample_count < 20 or not win._acq_mode.startswith("SWD")):
                    self.qapp.processEvents()
                    time.sleep(0.01)
                self.assertTrue(win._acq_mode.startswith("SWD"))
                self.assertGreaterEqual(win.watch[1].sample_count, 20)
                self.assertEqual(len(started_periods), 1)
                win._stop_polling()

                # 3. Verify dense widened-window vertical envelope strokes stay narrow (hw <= 0.5)
                glr = _GLWaveRenderer()
                t_dense = np.linspace(0.0, 20.0, 700, dtype=np.float64)
                y_mn = np.zeros_like(t_dense)
                y_mx = np.ones_like(t_dense)
                y_ls = 0.5 + 0.4 * np.sin(t_dense * 3.0)
                inst = glr.build_instances(
                    [("k", "k", "#8AB4F8", t_dense, y_mn, y_mx, y_ls)],
                    "阶跃",
                    0.0,
                    700.0 / 20.0,
                    1.0,
                    300.0,
                    700.0,
                    1.8,
                )
                self.assertIsNotNone(inst)
                self.assertAlmostEqual(float(inst[:, 7].min()), 0.5, places=4)
                self.assertAlmostEqual(float(inst[:, 7].max()), 0.9, places=4)
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_pose_dwarf_deferred_sync_occlusion_and_swd_word_alignment(self) -> None:
        """Pose DWARF child bindings auto-sync & animate without wheel events; full windows suppress occluded paints; RAM reads stay 4B-aligned."""
        import ctypes
        from types import SimpleNamespace
        from live_debug.backend import JLinkBackend, coalesce_read_regions
        from live_debug.qt_pose import PoseView

        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        with tempfile.TemporaryDirectory() as tmp_cfg:
            os.environ["XDG_CONFIG_HOME"] = tmp_cfg
            win = None
            try:
                win = LiveDebugMainWindow()
                win.resize(1100, 720)
                win.show()

                # 1. Bind a DWARF struct child (QEKF_INS.q) BEFORE symbols/DWARF arrive (mimics restored config / early edit)
                sw_p = win._spawn_component("pose", snap_zone="full", focus=True, animate=False)
                pv: PoseView = sw_p.content
                if not pv.pose_objs:
                    pv._obj_add()
                pv.pose_objs[0]["model"] = "球"
                pv._obj_load(0)
                pv.q_cb.setCurrentText("QEKF_INS.q")
                self.assertEqual(win.watch, [])

                # Connect a fake JLink backend supplying rotating quaternion over SWD (without calling wheelEvent)
                q_addr = 0x2000_6F28 + 336
                phase = [0.0]

                def _mem_read(addr, sz):
                    phase[0] += 0.25
                    ang = phase[0]
                    blob = struct.pack("<4f", math.cos(ang), 0.0, 0.0, math.sin(ang))
                    if addr == q_addr and sz == 16:
                        return blob
                    return b"\x00" * sz

                be = JLinkBackend(device="STM32F407IG")
                be._jlink = SimpleNamespace(memory_read=_mem_read, halted=lambda: False, close=lambda: None, _dll=None)
                be._connected = True
                win.backend = be

                # Simulate symbol table load before DWARF, then asynchronous DWARF resolution
                qekf_sym = Var("QEKF_INS", 0x2000_6F28, 480, "u8", 480)
                win.symbols = [qekf_sym]
                win._sync_view_watches(sync_ui=True)
                self.assertEqual(win.watch, [])

                q_node = TypeNode(
                    kind="array",
                    name="float[4]",
                    size=16,
                    count=4,
                    elem=TypeNode(kind="base", name="float", size=4, dtype="f32"),
                )
                qekf_node = TypeNode(kind="struct", name="struct", size=480, members=[("q", 336, q_node)])
                win._apply_dwarf_types({"QEKF_INS": qekf_node})
                self.assertIn("QEKF_INS.q", [w.var.name for w in win.watch])

                # Start polling and verify PoseView updates R continuously via drain loop without wheel interaction
                win._start_polling()
                self.qapp.processEvents()
                t0 = time.monotonic()
                while time.monotonic() - t0 < 0.35 and (win.watch[0].sample_count < 6 or pv.pose_R is None):
                    self.qapp.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(pv.pose_R)
                R_first = pv.pose_R.copy()

                t1 = time.monotonic()
                while time.monotonic() - t1 < 0.35 and np.allclose(pv.pose_R, R_first, atol=1e-4):
                    self.qapp.processEvents()
                    time.sleep(0.01)
                self.assertFalse(np.allclose(pv.pose_R, R_first, atol=1e-4))
                win._stop_polling()

                # 2. Occluded Pose window behind an opaque full-stage Wave window must disable updates & leave visible_windows()
                sw_w = win._spawn_component("wave", snap_zone="full", focus=True, animate=False)
                self.qapp.processEvents()
                vis_ids = {sw.win_id for sw in win.stage.visible_windows()}
                self.assertIn(sw_w.win_id, vis_ids)
                self.assertNotIn(sw_p.win_id, vis_ids)
                self.assertFalse(sw_p.updatesEnabled())

                win.stage.focus_window(sw_p.win_id)
                self.qapp.processEvents()
                self.assertTrue(sw_p.updatesEnabled())

                # 3. Coalescing with max_gap=256 merges 142B struct stride gap & _read_unlocked aligns 2-byte RAM reads to access=4
                dm0 = Var("dm_mottor[0].basic_data.ele", 0x2000_5CBC, 2, "i16", 1)
                dm3_p = Var("dm_mottor[3].pos", 0x2000_5D4C, 4, "f32", 1)
                dm3_e = Var("dm_mottor[3].basic_data.ele", 0x2000_5D64, 2, "i16", 1)
                ele = Var("eleeeee", 0x2000_6C00, 4, "f32", 1)
                regs = coalesce_read_regions([dm0, dm3_p, dm3_e, ele], max_gap=256, max_block_bytes=1024)
                self.assertEqual(len(regs), 2)

                read_calls = []

                class _AlignedCDLL(ctypes.CDLL):
                    def __init__(self) -> None:
                        pass

                    def JLINKARM_ReadMemEx(self, addr, sz, buf, access):
                        read_calls.append((addr, sz, access))
                        raw_word = b"\xAA\xBB\x39\x05"  # offset +2..+4 is 0x0539 = 1337
                        for i in range(sz):
                            buf[i] = raw_word[i % 4]
                        return sz

                be_align = JLinkBackend(device="STM32F407IG")
                be_align._jlink = SimpleNamespace(_dll=_AlignedCDLL())
                got_2b = be_align.read(0x2000_5CBC + 2, 2)
                self.assertEqual(got_2b, b"\x39\x05")
                self.assertEqual(read_calls, [(0x2000_5CBC, 4, 4)])
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg


if __name__ == "__main__":
    unittest.main()
