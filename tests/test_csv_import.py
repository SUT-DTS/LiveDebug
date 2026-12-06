"""Tests for CSV/TSV import and offline Time Machine replay."""

from __future__ import annotations

import math
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMenu, QPushButton

from live_debug.backend import Var
from live_debug.core import WatchItem, export_watch_csv, import_watch_csv
from live_debug.qt_app import LiveDebugMainWindow


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class TestImportWatchCsvCore(unittest.TestCase):
    def test_roundtrip_export_import_with_vectors_and_ints(self) -> None:
        vq = Var("imu_quat", 0x2000_0000, 16, "f32", 4)
        vx = Var("rpy_x", 0x2000_0010, 4, "f32", 1)
        vc = Var("tick_cnt", 0x2000_0020, 4, "u32", 1)
        iq = WatchItem(var=vq)
        ix = WatchItem(var=vx)
        ic = WatchItem(var=vc)
        for k in range(25):
            t = k * 0.02
            a = 0.5 * t
            q = [math.cos(a), 0.0, 0.0, math.sin(a)]
            iq.append_sample(t, q, struct.pack("<4f", *q))
            if k >= 3:  # Leave leading empty cells on ix to test sparse skipping
                ix.append_sample(t, [math.sin(t)], struct.pack("<f", math.sin(t)))
            ic.append_sample(t, [k * 100], struct.pack("<I", k * 100))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "capture.csv"
            n, _mode = export_watch_csv(p, [iq, ix, ic], mode="raw", precision=9)
            self.assertEqual(n, 25)

            items, meta = import_watch_csv(p)
            self.assertEqual(meta["rows"], 25)
            self.assertEqual(meta["vars"], 3)
            self.assertEqual([w.var.name for w in items], ["imu_quat", "rpy_x", "tick_cnt"])

            r_q, r_x, r_c = items
            self.assertTrue(r_q._offline)
            self.assertEqual(r_q.var.count, 4)
            self.assertEqual(r_q.sample_count, 25)
            self.assertAlmostEqual(r_q.values_view()[-1][3], math.sin(0.5 * 24 * 0.02), places=5)

            self.assertEqual(r_x.sample_count, 22)
            self.assertAlmostEqual(float(r_x.times_view()[0]), 0.06, places=5)

            self.assertEqual(r_c.var.dtype, "u32")
            self.assertEqual(int(r_c.row_values(24)[0]), 2400)
            self.assertEqual(len(r_c.last_raw), 4)

    def test_variants_tsv_semicolon_units_epoch_hex_enum_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Semicolon + BOM + comments + ms time + hex + enum + text note column
            p1 = Path(tmp) / "semi_ms.csv"
            p1.write_text(
                "\ufeff# exported by custom logger\n"
                "Time(ms);mode;flags;note\n"
                "100;STATE_IDLE (0);0x0F;ok\n"
                "250;STATE_RUN (2);0xFF;run\n"
                "400;STATE_FAULT (3);0b1010;err\n",
                encoding="utf-8",
            )
            items, meta = import_watch_csv(p1)
            self.assertEqual([w.var.name for w in items], ["mode", "flags"])
            self.assertAlmostEqual(meta["t_min"], 0.1, places=6)
            self.assertAlmostEqual(meta["t_max"], 0.4, places=6)
            self.assertEqual([int(x[0]) for x in items[0].values_view()], [0, 2, 3])
            self.assertEqual([int(x[0]) for x in items[1].values_view()], [15, 255, 10])

            # Tab separated without time column + Unix epoch time test
            p2 = Path(tmp) / "no_time.tsv"
            p2.write_text("a\tb\n1.5\t-2.5\n3.5\t-4.5\n", encoding="utf-8")
            items2, meta2 = import_watch_csv(p2)
            self.assertIn("合成时基", meta2["time_source"])
            self.assertAlmostEqual(float(items2[0].times_view()[-1]), 0.01, places=6)

            p3 = Path(tmp) / "epoch.csv"
            p3.write_text("Timestamp,sig\n1765000000.0,1.0\n1765000000.5,2.0\n", encoding="utf-8")
            items3, meta3 = import_watch_csv(p3)
            self.assertAlmostEqual(meta3["t_min"], 0.0, places=6)
            self.assertAlmostEqual(meta3["t_max"], 0.5, places=6)

            # Empty/non-numeric CSV errors cleanly
            bad = Path(tmp) / "bad.csv"
            bad.write_text("Time,msg\n0.1,hello\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                import_watch_csv(bad)


class TestCsvImportMainWindowIntegration(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_app()
        self.tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        self.win = LiveDebugMainWindow()
        self.win.show()
        _ensure_app().processEvents()
        self.csv_path = Path(self.tmp.name) / "flight_log.csv"
        rows = ["Index,Time,imu_quat[0],imu_quat[1],imu_quat[2],imu_quat[3],pitch_deg,status_code"]
        for k in range(30):
            t = k * 0.05
            ang = 0.4 * t
            rows.append(
                f"{k},{t:.6f},{math.cos(ang):.6f},0.0,0.0,{math.sin(ang):.6f},{ang * 57.2958:.4f},{k * 2}"
            )
        self.csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.win.close()
        if self._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        self.tmp.cleanup()

    def test_offline_csv_import_replay_subwatch_and_guardrails(self) -> None:
        # HUD footer contains '导入' button alongside '导出'
        foot_btns = [b.text() for b in self.win.hud.foot_bar.findChildren(QPushButton)]
        self.assertIn("导入", foot_btns)
        self.assertIn("导出", foot_btns)

        # Trigger HUD import button with mocked file dialog while completely disconnected
        with patch("live_debug.qt_app.ask_open_file", return_value=str(self.csv_path)):
            self.win.hud.import_csv_requested.emit()
        self.assertEqual([w.var.name for w in self.win.watch], ["imu_quat", "pitch_deg", "status_code"])
        self.assertTrue(self.win.tm_bar.isVisible())
        self.assertIsNotNone(self.win.wave_view)
        self.assertEqual(
            self.win.wave_view.canvas.selected_vars,
            ["imu_quat", "pitch_deg", "status_code"],
        )

        # Seek Time Machine offline on imported CSV & bind 3D Pose
        sw_pose = self.win._spawn_component("pose")
        sw_pose.content.bind_variable("q_single", "imu_quat")
        self.win._seek_replay_time(0.5)
        self.assertTrue(self.win._replay_active)
        self.assertIn("REPLAY", self.win.tm_badge.text())
        self.assertIn("pitch_deg", self.win.hud._root_rows)
        solved = sw_pose.content.solve_all_objects()
        self.assertEqual(len(solved), 1)
        _idx, _d, _pos, R_mid, wait = solved[0]
        self.assertEqual(wait, "")
        self.assertIsNotNone(R_mid)
        self.assertLess(float(R_mid[0, 0]), 0.99)
        self.win._seek_replay_time(0.0)
        _idx0, _d0, _pos0, R_zero, _w0 = sw_pose.content.solve_all_objects()[0]
        self.assertIsNotNone(R_zero)
        self.assertGreater(float(R_zero[0, 0]), 0.999)
        self.win._seek_replay_time(0.5)

        # Expand vector row 'imu_quat' in HUD and toggle sub-observation on imu_quat[3] -> backfills offline samples!
        q_item = self.win._get_watch_item("imu_quat")
        assert q_item is not None
        q_row = self.win.hud._root_rows["imu_quat"]
        self.win.hud._toggle_expand(q_item.var, q_row)
        sub_var = self.win.hud._child_vars["imu_quat[3]"]
        self.win._toggle_sub_watch(sub_var)
        sub_item = self.win._get_watch_item("imu_quat[3]")
        assert sub_item is not None
        self.assertTrue(sub_item._offline)
        self.assertEqual(sub_item.sample_count, 30)

        # Snapshot read plan excludes _offline CSV vars so address 0x0 is never SWD-read
        _k, all_vars, _s, _d, _rn, _cn, _reg = self.win._snapshot_read_plan()
        self.assertEqual(all_vars, [])

        # Extra HUD menu hides memory inspect on offline CSV item & write blocks safely
        m = QMenu()
        self.win._populate_hud_extra_menu(m, q_item.var)
        self.assertFalse(any("在内存监视中查看" in a.text() for a in m.actions() if a.text()))
        with patch("live_debug.qt_app.show_message_box") as msg_mock:
            self.win._write_var_value(q_item.var, "1.0")
            self.assertEqual(msg_mock.call_count, 1)

        # HistoryDialog exposes '导入 CSV' button & displays imported variables
        self.win._open_history()
        assert self.win._hist_dlg is not None
        hist_btns = [b.text() for b in self.win._hist_dlg.findChildren(QPushButton)]
        self.assertIn("导入 CSV", hist_btns)
        self.assertEqual(self.win._hist_dlg.var_cb.count(), 4)
        self.win._hist_dlg.close()


if __name__ == "__main__":
    unittest.main()
