"""Regression tests for fresh startup, ELF switch reset, window numbering, apply-only settings, and live frosted sync."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from live_debug.backend import Var
from live_debug.core import build_initial_config, resolve_var, save_config
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import SettingsDialog
from live_debug.qt_theme import _backdrop_state_sig, invalidate_backdrop_caches


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class TestUxFixes(unittest.TestCase):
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

    def test_fresh_startup_ignores_previous_windows_and_vars(self) -> None:
        cfg = build_initial_config()
        cfg["workspace_windows"] = [
            {"win_id": "wave-1", "kind": "wave", "short_tag": "波1", "title": "波形 1", "state": {"vars": ["foo"]}},
            {"win_id": "pose-1", "kind": "pose", "short_tag": "3D1", "title": "3D 姿态 1", "state": {"pose_objects": [{"q": "q_old"}]}},
        ]
        cfg["pose_objects"] = [{"q": "q_old"}]
        save_config(cfg)

        win = LiveDebugMainWindow(theme_override="dark")
        try:
            self.assertEqual(len(win.stage.windows), 1)
            self.assertEqual(win.stage.windows[0].kind, "wave")
            self.assertEqual(win.stage.windows[0].title, "波形 1")
            self.assertEqual(win.stage.windows[0].content.watched_names(), [])
            self.assertEqual(win.watch, [])
        finally:
            win.close()

    def test_switch_elf_clears_old_project_watches_and_keeps_on_same_elf(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            elf_a = str(Path(__file__).resolve().parent.parent / "tests" / "dummy_a.elf")
            elf_b = str(Path(__file__).resolve().parent.parent / "tests" / "dummy_b.elf")
            win.elf_path = elf_a
            v1 = Var("motor_spd", 0x2000_0010, 4, "f32", 1)
            v2 = Var("imu_q", 0x2000_0020, 16, "f32", 4)
            win.symbols = [v1, v2]
            win._add_watch(v1)
            win._child_vars["imu_q[0]"] = Var("imu_q[0]", 0x2000_0020, 4, "f32", 1)

            sw_pose = win._spawn_component("pose", state={"pose_objects": [{"model": "正方体", "q": "imu_q"}]})
            sw_xy = win._spawn_component("xy", state={"x_var": "motor_spd", "y_var": "imu_q[0]"})
            sw_fft = win._spawn_component("fft", state={"vars": ["motor_spd"]})
            self.assertIn("motor_spd", win.wave_view.watched_names())

            # Updating poll rate on SAME elf keeps watches intact
            win._apply_target_state({
                "elf": elf_a,
                "device": "STM32F407IG",
                "speed": 8000,
                "poll_ms": 2.0,
                "mock": False,
            })
            self.assertEqual({w.var.name for w in win.watch}, {"motor_spd", "imu_q"})
            self.assertIn("motor_spd", win.wave_view.watched_names())

            # Switching to a DIFFERENT elf wipes old watches, _child_vars, and all view bindings
            win._apply_target_state({
                "elf": elf_b,
                "device": "STM32F407IG",
                "speed": 8000,
                "poll_ms": 2.0,
                "mock": False,
            })
            self.assertEqual(win.watch, [])
            self.assertEqual(win._child_vars, {})
            self.assertEqual(win.wave_view.watched_names(), [])
            self.assertEqual(sw_pose.content.watched_names(), [])
            self.assertEqual(sw_xy.content.watched_names(), [])
            self.assertEqual(sw_fft.content.watched_names(), [])
        finally:
            win.close()

    def test_window_numbering_reuses_smallest_closed_index(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            w1 = win.stage.windows[0]
            self.assertEqual((w1.win_id, w1.short_tag, w1.title), ("wave-1", "波1", "波形 1"))

            w2 = win._spawn_component("wave")
            self.assertEqual((w2.win_id, w2.short_tag, w2.title), ("wave-2", "波2", "波形 2"))

            # Close 波形 1 -> next opened waveform must be 波形 1 (NOT 波形 3)
            win.stage.close_window("wave-1")
            self.qapp.processEvents()
            w_reopened = win._spawn_component("wave")
            self.assertEqual((w_reopened.win_id, w_reopened.short_tag, w_reopened.title), ("wave-1", "波1", "波形 1"))

            # Open 波形 3, close 波形 2 -> next opened reuses 波形 2
            w3 = win._spawn_component("wave")
            self.assertEqual(w3.title, "波形 3")
            win.stage.close_window("wave-2")
            self.qapp.processEvents()
            w_gap = win._spawn_component("wave")
            self.assertEqual(w_gap.title, "波形 2")
        finally:
            win.close()

    def test_settings_dialog_applies_only_on_apply_click(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = True
            save_config(win.cfg)
            sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)

            # Clicking a theme card & editing bg sliders does NOT change live config until _apply()
            sdlg._theme_cards["cyber"].click()
            sdlg.bg_blur_spin.setValue(24)
            sdlg.bg_win_op_spin.setValue(72)
            sdlg.anim_chk.setChecked(False)
            self.qapp.processEvents()
            self.assertEqual(win.cfg["theme_id"], "dark")
            self.assertEqual(win.cfg["bg_blur"], 0)
            self.assertEqual(win.cfg["bg_win_opacity"], 100)
            self.assertTrue(win.cfg["animations"])

            # Closing without apply discards staged edits cleanly
            sdlg.close()
            self.assertEqual(sdlg._theme_id, "dark")
            self.assertEqual(sdlg.bg_blur_spin.value(), 0)
            self.assertTrue(sdlg.anim_chk.isChecked())

            # Re-editing and clicking _apply commits all choices
            sdlg.select_theme("cyber", live=False)
            sdlg.bg_blur_spin.setValue(18)
            sdlg._apply()
            self.assertEqual(win.cfg["theme_id"], "cyber")
            self.assertEqual(win.cfg["bg_blur"], 18)
        finally:
            win.close()

    def test_live_frosted_backdrop_updates_with_moving_wave_and_stops_when_idle(self) -> None:
        invalidate_backdrop_caches()
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.resize(1100, 700)
            win.show()
            self.qapp.processEvents()

            wv = win.wave_view
            self.assertIsNotNone(wv)
            wv.canvas.repaint()
            sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log)
            sdlg.move(140, 120)
            sdlg.show()
            sdlg.repaint()
            self.qapp.processEvents()

            # Dynamic signature must stay stable when canvas behind is idle
            sig_idle_1 = _backdrop_state_sig(win)
            time.sleep(0.11)
            sig_idle_2 = _backdrop_state_sig(win)
            self.assertEqual(sig_idle_1, sig_idle_2)

            # Advance wave data/paint generation behind open SettingsDialog -> signature & glass cache update cleanly
            v = Var("sig_x", 0x2000_0000, 4, "f32", 1)
            win.symbols = [v]
            it = win._ensure_watch_var(v)
            wv.add_var("sig_x")
            for k in range(25):
                it.append_sample(k * 0.01, [10.0 * k], b"\x00\x00\x00\x00")
            wv.canvas.repaint()
            time.sleep(0.10)
            sig_moved = _backdrop_state_sig(win)
            self.assertNotEqual(sig_idle_2, sig_moved)

            prev_cache = getattr(sdlg, "_frosted_panel_cache", None)
            sdlg.repaint()
            new_cache = getattr(sdlg, "_frosted_panel_cache", None)
            self.assertIsNotNone(new_cache)
            if prev_cache is not None:
                self.assertNotEqual(prev_cache[0], new_cache[0])
            sdlg.close()
        finally:
            win.close()

    def test_hud_inline_edit_never_overlaps_var_name_or_tags(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            win.resize(1100, 700)
            win.show()
            win.mock_mode = True
            win._toggle_connect()
            self.qapp.processEvents()

            rpy = resolve_var("rpy_x", win.symbols)
            pid = resolve_var("demo_pid", win.symbols)
            self.assertIsNotNone(rpy)
            self.assertIsNotNone(pid)
            win._add_watch(rpy)
            win._add_watch(pid)
            self.qapp.processEvents()

            row = win.hud._root_rows["rpy_x"]
            self.assertTrue(row.tag_lbl.isVisible())
            row.start_inline_edit()
            self.qapp.processEvents()

            ed = row._inline_editor
            self.assertIsNotNone(ed)
            self.assertTrue(ed.isVisible())
            self.assertFalse(row.val_lbl.isVisible())
            name_used_right = row.name_lbl.x() + min(
                row.name_lbl.width(), row.name_lbl.fontMetrics().horizontalAdvance(row.name_lbl.text())
            )
            self.assertGreater(ed.geometry().left(), row.tag_lbl.geometry().right())
            self.assertGreater(ed.geometry().left(), name_used_right)
            self.assertLessEqual(ed.geometry().right(), row.rect().right())

            # Even if row is hovered (vis_btn/del_btn visible), editor must stay clear of 波1 & buttons
            QTest.keyClick(ed, Qt.Key_Escape)
            self.qapp.processEvents()
            self.assertTrue(row.val_lbl.isVisible())
            row.vis_btn.setVisible(True)
            row.del_btn.setVisible(True)
            self.qapp.processEvents()
            row.start_inline_edit()
            self.qapp.processEvents()
            ed2 = row._inline_editor
            self.assertIsNotNone(ed2)
            self.assertGreater(ed2.geometry().left(), row.tag_lbl.geometry().right())
            self.assertLess(ed2.geometry().right(), row.vis_btn.geometry().left())
            QTest.keyClick(ed2, Qt.Key_Escape)
            self.qapp.processEvents()

            # Child row keeps obs_btn visible cleanly to the right of the editor
            prow = win.hud._root_rows["demo_pid"]
            win.hud._toggle_expand(pid, prow)
            self.qapp.processEvents()
            crow = win.hud._all_child_by_name["demo_pid.Kp"]
            crow.start_inline_edit()
            self.qapp.processEvents()
            ced = crow._inline_editor
            self.assertIsNotNone(ced)
            self.assertTrue(crow.obs_btn.isVisible())
            self.assertLess(ced.geometry().right(), crow.obs_btn.geometry().left())
            QTest.keyClick(ced, Qt.Key_Escape)
            self.qapp.processEvents()
        finally:
            win.close()

    def test_animations_fast_path_drawer_hud_and_workspace(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = True
            win.resize(1100, 700)
            win.show()
            self.qapp.processEvents()

            wv = win.wave_view
            self.assertIsNotNone(wv)
            wv.canvas.repaint()
            self.qapp.processEvents()

            # Right drawer animation caches frosted glass slice once & avoids QSS thrashing
            ctl = wv._drawer_ctl
            ctl.toggle()
            self.assertTrue(ctl.drawer._anim_glass_active)
            self.assertIsNotNone(ctl.drawer._anim_glass_pix)
            t_end = time.monotonic() + 0.5
            while ctl._anim is not None and ctl._anim.state() != 0 and time.monotonic() < t_end:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.qapp.processEvents()
            self.assertFalse(ctl.drawer._anim_glass_active)

            # HUD collapse animation uses cached frosted panel & completes cleanly
            win.hud.repaint()
            win.hud.toggle_collapse()
            self.assertIsNotNone(win.hud._collapse_glass_pix)
            t_end = time.monotonic() + 0.5
            while win.hud._anim is not None and win.hud._anim.state() != 0 and time.monotonic() < t_end:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.qapp.processEvents()
            self.assertFalse(win.hud._collapse_anim_active)
            self.assertFalse(win.hud.body.isVisible())
            win.hud.toggle_collapse()
            t_end = time.monotonic() + 0.5
            while win.hud._anim is not None and win.hud._anim.state() != 0 and time.monotonic() < t_end:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.qapp.processEvents()
            self.assertTrue(win.hud.body.isVisible())

            # Subwindow geometry animation uses cached canvas blit without rebuilding _frame_pix mid-flight
            sub = win.stage.windows[0]
            old_frame = wv.canvas._frame_pix
            win.stage.minimize_window(sub.win_id)
            self.assertTrue(sub._geom_anim_active)
            win.stage.repaint()
            t_end = time.monotonic() + 0.5
            while sub._geom_anim_active and time.monotonic() < t_end:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.qapp.processEvents()
            self.assertFalse(sub._geom_anim_active)
            self.assertTrue(sub.minimized)
            win.stage.restore_window(sub.win_id)
            t_end = time.monotonic() + 0.5
            while sub._geom_anim_active and time.monotonic() < t_end:
                self.qapp.processEvents()
                time.sleep(0.01)
            self.qapp.processEvents()
            self.assertFalse(sub.minimized)
            self.assertIsNotNone(old_frame)
        finally:
            win.close()

    def test_settings_theme_switch_updates_hud_and_dialog_frosted_surface(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            win.resize(1120, 700)
            win.show()
            self.qapp.processEvents()

            win._open_settings()
            self.qapp.processEvents()
            dlg = win._settings_dlg
            self.assertIsNotNone(dlg)

            samples = []
            for tid in ("ide", "paper", "neon", "indigo"):
                dlg.select_theme(tid, live=False)
                dlg._apply()
                self.qapp.processEvents()
                d_col = dlg.grab().toImage().pixelColor(18, 18)
                h_col = win.hud.grab().toImage().pixelColor(18, 18)
                t_col = win.hud.title_lbl.palette().windowText().color().name()
                samples.append((tid, d_col.lightness(), h_col.lightness(), t_col))

            # Dark vs light presets must visibly invert both SettingsDialog and HUD capsule frosted lightness & title color
            by_id = {tid: (dl, hl, tc) for tid, dl, hl, tc in samples}
            self.assertLess(by_id["ide"][0], by_id["paper"][0] - 40)
            self.assertLess(by_id["ide"][1], by_id["paper"][1] - 40)
            self.assertLess(by_id["neon"][0], by_id["indigo"][0] - 40)
            self.assertLess(by_id["neon"][1], by_id["indigo"][1] - 40)
            self.assertNotEqual(by_id["neon"][2], by_id["indigo"][2])
            dlg.close()
        finally:
            win.close()

    def test_top_snap_bar_and_preview_leave_zero_trails(self) -> None:
        from PySide6.QtCore import QPoint, QRect
        from PySide6.QtGui import QImage
        from live_debug.qt_workspace import snap_zone_rect

        def _img_rgba(img: QImage):
            import numpy as np
            rgba = img.convertToFormat(QImage.Format_RGBA8888)
            raw = np.frombuffer(rgba.constBits(), dtype=np.uint8, count=rgba.height() * rgba.bytesPerLine())
            return raw.reshape(rgba.height(), rgba.bytesPerLine())[:, : rgba.width() * 4].reshape(
                rgba.height(), rgba.width(), 4
            ).copy()

        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            win.resize(1100, 700)
            win.show()
            self.qapp.processEvents()
            sw = win.stage.windows[0]
            win.stage.restore_window(sw.win_id, QRect(180, 140, 420, 280))
            self.qapp.processEvents()

            bx = max(8, (win.stage.width() - win.stage._top_snap_bar.BAR_W) // 2)
            for pt in (QPoint(bx + 35, 16), QPoint(bx + 335, 20)):
                win.stage._on_window_drag_move(sw, pt)
                self.qapp.processEvents()
                self.assertTrue(win.stage._top_snap_bar.isVisible())
                self.assertGreaterEqual(win.stage._top_snap_bar.y(), 0)
                self.assertTrue(win.stage._snap_preview.isVisible())

            # Preview for non-full zone must stay scoped to that zone, never covering entire stage
            self.assertEqual(win.stage._snap_preview.geometry(), snap_zone_rect("tr", win.stage.rect()))

            win.stage._on_window_drag_move(sw, QPoint(400, 260))
            self.qapp.processEvents()
            self.assertFalse(win.stage._top_snap_bar.isVisible())
            self.assertFalse(win.stage._snap_preview.isVisible())

            bs = win.backingStore()
            self.assertIsNotNone(bs)
            a_after = _img_rgba(bs.paintDevice())
            win.stage.update()
            self.qapp.processEvents()
            a_clean = _img_rgba(bs.paintDevice())
            import numpy as np
            self.assertEqual(int((np.abs(a_after.astype(int) - a_clean.astype(int)).max(axis=2) > 2).sum()), 0)
        finally:
            win.close()

    def test_svd_hud_no_recursive_grab_and_detach_drag_clean(self) -> None:
        from unittest.mock import patch
        from PySide6.QtCore import QPoint, QRect, Qt

        win = LiveDebugMainWindow(theme_override="dark")
        try:
            win.cfg["animations"] = False
            win.resize(1120, 720)
            win.show()
            self.qapp.processEvents()

            self.assertTrue(win.stage.testAttribute(Qt.WA_OpaquePaintEvent))

            # Spawn SVD (no .canvas) behind HUD while Wave1 is maximized then detached
            sw_wave = win.stage.windows[0]
            self.assertFalse(sw_wave.testAttribute(Qt.WA_OpaquePaintEvent))
            sw_svd = win._spawn_component("svd", float_rect=QRect(6, 6, 480, 360))
            win.stage.snap_window(sw_wave.win_id, "full")
            self.qapp.processEvents()
            self.assertFalse(sw_wave.testAttribute(Qt.WA_OpaquePaintEvent))
            self.assertFalse(sw_svd.updatesEnabled())

            # Same-TLW HUD repaint over stage+SVD must never trigger recursive stage.grab()
            win.hud.raise_()
            with patch.object(win.stage, "grab", wraps=win.stage.grab) as grab_spy:
                sw_wave.detach_from_snap(win.stage.mapToGlobal(QPoint(320, 12)), 0.5)
                win.hud.repaint()
                self.qapp.processEvents()
                self.assertEqual(grab_spy.call_count, 0)
                self.assertTrue(sw_svd.updatesEnabled())

            # Trigger top snap preview + drag across stage and verify zero trails after clearing
            win.stage._on_window_drag_move(sw_wave, QPoint(320, 14))
            self.qapp.processEvents()
            win.stage._on_window_drag_move(sw_wave, QPoint(450, 280))
            self.qapp.processEvents()
            self.assertFalse(win.stage._snap_preview.isVisible())
            self.assertFalse(win.stage._top_snap_bar.isVisible())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
