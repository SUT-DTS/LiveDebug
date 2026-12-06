"""Tests for #18 Time Machine: bidirectional timeline sync between Wave, 3D Pose, XY Plot, and HUD."""

from __future__ import annotations

import math
import os
import struct
import sys
import tempfile
import time
import unittest

import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from live_debug.backend import Var
from live_debug.core import MODE_M4, MODE_Q1, WatchItem, trail_points_at, values_at, watch_time_bounds
from live_debug.qt_app import LiveDebugMainWindow


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class TestCoreTimeMachineHelpers(unittest.TestCase):
    def test_values_at_and_bounds(self) -> None:
        vq = Var("imu_quat", 0x2000_0000, 16, "f32", 4)
        vs = Var("counter", 0x2000_0010, 4, "u32", 1)
        iq = WatchItem(var=vq)
        is_ = WatchItem(var=vs)

        for k in range(11):
            t = k * 0.1
            a = 0.5 * t
            q = [math.cos(a), 0.0, 0.0, math.sin(a)]
            iq.append_sample(t, q, struct.pack("<4f", *q))
            is_.append_sample(t, [k * 10], struct.pack("<I", k * 10))

        self.assertEqual(watch_time_bounds([iq, is_]), (0.0, 1.0))
        self.assertIsNone(watch_time_bounds([]))

        got_step = values_at(iq, 0.24, interpolate=False)
        self.assertIsNotNone(got_step)
        self.assertAlmostEqual(got_step[0], math.cos(0.1), places=5)

        got_lin = values_at(iq, 0.25, interpolate=True)
        mid_w = 0.5 * (math.cos(0.1) + math.cos(0.15))
        self.assertAlmostEqual(got_lin[0], mid_w, places=5)
        self.assertEqual(values_at(is_, 0.39), [30])
        self.assertEqual(values_at(is_, 5.0), [100])

    def test_trail_points_at_pxyz_and_m4(self) -> None:
        vx = Var("px", 0x2000_0000, 4, "f32", 1)
        vy = Var("py", 0x2000_0004, 4, "f32", 1)
        vm4 = Var("FixedJoint[0].m", 0x2000_0100, 64, "f32", 16)
        ix = WatchItem(var=vx)
        iy = WatchItem(var=vy)
        im4 = WatchItem(var=vm4)

        for k in range(21):
            t = k * 0.1  # 0.0 .. 2.0
            ix.append_sample(t, [t], struct.pack("<f", t))
            iy.append_sample(t, [2.0 * t], struct.pack("<f", 2.0 * t))
            mat = [1, 0, 0, t * 0.5, 0, 1, 0, -t, 0, 0, 1, 0.25, 0, 0, 0, 1]
            im4.append_sample(t, mat, struct.pack("<16f", *mat))

        by_name = {"px": ix, "py": iy, "FixedJoint[0].m": im4}
        pts = trail_points_at(by_name.get, {"mode": MODE_Q1, "px": "px", "py": "py", "pz": ""}, 1.5, 0.5)
        self.assertGreaterEqual(len(pts), 5)
        self.assertAlmostEqual(pts[0][0], 1.0, places=5)
        self.assertAlmostEqual(pts[-1][0], 1.5, places=5)
        np.testing.assert_allclose(pts[-1][1], [1.5, 3.0, 0.0], atol=1e-5)

        pts_m4 = trail_points_at(by_name.get, {"mode": MODE_M4, "m4": "FixedJoint[0].m", "px": "", "py": "", "pz": ""}, 1.0, 0.4)
        self.assertAlmostEqual(pts_m4[0][0], 0.6, places=5)
        np.testing.assert_allclose(pts_m4[-1][1], [0.5, -1.0, 0.25], atol=1e-5)


class TestWavePoseXYTimeMachineIntegration(unittest.TestCase):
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

    def test_bidirectional_wave_pose_xy_hud_sync_and_speed_playback(self) -> None:
        win = LiveDebugMainWindow(theme_override="dark")
        win.cfg["animations"] = False
        try:
            win.resize(1200, 740)
            win.show()
            win.mock_mode = True
            win._toggle_connect()
            self.qapp.processEvents()

            wv = win.wave_view
            self.assertIsNotNone(wv)
            sw_pose = win._spawn_component("pose", animate=False)
            pv = sw_pose.content
            sw_xy = win._spawn_component("xy", animate=False)
            xv = sw_xy.content
            win._tile_windows("h")
            self.qapp.processEvents()

            pv.bind_variable("pos_x", "pos_x")
            pv.bind_variable("pos_y", "pos_y")
            pv.bind_variable("pos_z", "pos_z")
            pv.bind_variable("q_single", "imu_quat")
            xv.set_x_var("pos_x")
            xv.set_y_var("pos_y")
            wv.add_var("pos_x")
            self.qapp.processEvents()

            ix = win._get_watch_item("pos_x")
            iy = win._get_watch_item("pos_y")
            iz = win._get_watch_item("pos_z")
            iq = win._get_watch_item("imu_quat")
            for w in (ix, iy, iz, iq):
                self.assertIsNotNone(w)

            # Seed deterministic timeline t = 0.00 .. 2.00s
            for k in range(101):
                t = k * 0.02
                px_v = t
                py_v = math.sin(t)
                pz_v = 0.1 * t
                ang = 0.4 * t
                qv = [math.cos(ang), 0.0, 0.0, math.sin(ang)]
                ix.append_sample(t, [px_v], struct.pack("<f", px_v))
                iy.append_sample(t, [py_v], struct.pack("<f", py_v))
                iz.append_sample(t, [pz_v], struct.pack("<f", pz_v))
                iq.append_sample(t, qv, struct.pack("<4f", *qv))
            # Simulate active trace capture after recording t = 0.00 .. 2.00s
            win._running = True
            win._paused = False
            self.assertFalse(hasattr(win, "tm_btn"))
            self.assertFalse(hasattr(win, "tm_live_btn"))
            self.assertFalse(hasattr(win, "tm_close_btn"))
            self.assertEqual(win.tm_collapse_btn.text(), "收起")
            for btn in (win.tm_prev_btn, win.tm_play_btn, win.tm_next_btn):
                self.assertEqual(btn.text(), "")
                self.assertFalse(btn.icon().isNull())

            # Pause automatically reveals Time Machine bar; Resume hides it & keeps LIVE
            win._toggle_pause()
            self.qapp.processEvents()
            self.assertTrue(win._paused)
            self.assertTrue(win.tm_bar.isVisible())
            win._seek_replay_time(0.50, ensure_wave_visible=True)
            win._toggle_pause()
            self.qapp.processEvents()
            self.assertFalse(win._paused)
            self.assertFalse(win._replay_active)
            self.assertFalse(win.tm_bar.isVisible())

            # Stop automatically reveals Time Machine bar when recorded samples exist
            win._stop_polling()
            self.qapp.processEvents()
            self.assertTrue(win.tm_bar.isVisible())

            # Forward sync: Seek to t = 0.50s
            win._paused = True
            win._seek_replay_time(0.50, ensure_wave_visible=True)
            pv.canvas.repaint()
            wv.canvas.repaint()
            xv.canvas.repaint()
            self.qapp.processEvents()

            self.assertTrue(win._replay_active)
            self.assertAlmostEqual(win._replay_t, 0.50, places=5)
            self.assertIsNotNone(pv.pose_pos)
            self.assertAlmostEqual(float(pv.pose_pos[0]), 0.50, places=3)
            self.assertEqual(win.hud._root_rows["pos_x"]._last_raw_val, "0.5")
            self.assertTrue(wv.canvas._replay_active)
            self.assertTrue(xv.canvas._replay_active)

            # Mouse Alt+Click directly on WaveCanvasWidget scrubs Time Machine & updates Pose
            lo, hi, xw, left, _right, _top, _bot = wv.canvas._view
            target_wx = int(round(left + (0.80 - lo) / max(1e-9, hi - lo) * xw))
            QTest.mouseClick(wv.canvas, Qt.LeftButton, Qt.AltModifier, QPoint(target_wx, wv.canvas.height() // 2))
            pv.canvas.repaint()
            self.assertAlmostEqual(win._replay_t, 0.80, delta=0.05)
            self.assertAlmostEqual(float(pv.pose_pos[0]), win._replay_t, delta=0.03)
            win._seek_replay_time(0.50, ensure_wave_visible=True)

            # Stepping forward moves 1 discrete sample (+0.02s -> 0.52s)
            win._step_replay_sample(1)
            self.assertAlmostEqual(win._replay_t, 0.52, places=5)
            win._step_replay_sample(-1)
            self.assertAlmostEqual(win._replay_t, 0.50, places=5)

            # Reverse sync: 3D trail click at an off-screen wave timestamp (t ~ 0.30s) scrolls WaveView!
            wv.canvas.win_secs = 0.5
            wv.canvas._pan_off = 0.0  # currently showing tail [1.5 .. 2.0]
            wv.canvas.repaint()
            win._seek_replay_time(1.90, ensure_wave_visible=False)
            pv.canvas.repaint()
            self.assertTrue(pv.canvas._trail_pick_pts, "3D trail points should be pickable during replay")

            # Find projected 3D trail point near t = 1.10s (outside [1.5 .. 2.0] window!)
            target_pt = min(pv.canvas._trail_pick_pts, key=lambda pt: abs(pt[1] - 1.10))
            _idx, pick_t, sx, sy, _col = target_pt
            self.assertLess(abs(pick_t - 1.10), 0.15)
            QTest.mouseClick(pv.canvas, Qt.LeftButton, pos=QPoint(int(round(sx)), int(round(sy))))
            wv.canvas.repaint()
            self.qapp.processEvents()

            self.assertAlmostEqual(win._replay_t, pick_t, places=5)
            lo, hi, *_ = wv.canvas._view
            self.assertTrue(lo <= win._replay_t <= hi, f"Wave viewport [{lo}, {hi}] should scroll to {win._replay_t}")

            # Multi-speed playback advances replay timestamp
            idx_5x = win.tm_speed_cb.findData(5.0)
            self.assertGreaterEqual(idx_5x, 0)
            win.tm_speed_cb.setCurrentIndex(idx_5x)
            t_before = win._replay_t
            win._set_replay_playing(True)
            time.sleep(0.06)
            win._on_replay_timer()
            self.assertGreater(win._replay_t, t_before)
            win._set_replay_playing(False)

            # Collapse button exits replay, collapses bar & restores latest pose/HUD (t = 2.00 -> pos_x = 2.0)
            win.tm_collapse_btn.click()
            pv.canvas.repaint()
            self.qapp.processEvents()
            self.assertFalse(win._replay_active)
            self.assertFalse(win.tm_bar.isVisible())
            self.assertAlmostEqual(float(pv.pose_pos[0]), 2.0, places=3)
            self.assertEqual(win.hud._root_rows["pos_x"]._last_raw_val, "2")
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
