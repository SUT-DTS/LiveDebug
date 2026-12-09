"""Unit and Qt integration tests for auto-updater and Windows compatibility."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

import main as launcher_main
from live_debug.backend import (
    JLinkBackend,
    _open_pylink_instance,
    find_jlink_library_paths,
)
from live_debug.core import _config_path, build_initial_config, default_ui_font_family
from live_debug.qt_app import LiveDebugMainWindow, _resolve_app_icon
from live_debug.qt_dialogs import SettingsDialog, UpdateDialog
from live_debug.qt_theme import show_message_box
from live_debug.updater import (
    UpdateApplyResult,
    UpdateInfo,
    _check_github_api_update,
    _safe_extract_github_zip,
    apply_update,
    check_for_updates,
    detect_install_mode,
    is_version_newer,
    parse_version,
    sync_installed_icons,
)


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _git(cwd: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Tester",
        GIT_AUTHOR_EMAIL="tester@example.com",
        GIT_COMMITTER_NAME="Tester",
        GIT_COMMITTER_EMAIL="tester@example.com",
        GIT_TERMINAL_PROMPT="0",
    )
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return (res.stdout or "").strip()


class TestUpdaterCore(unittest.TestCase):
    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(parse_version("v0.2.1"), (0, 2, 1))
        self.assertTrue(is_version_newer("0.2.2", "0.2.1"))
        self.assertTrue(is_version_newer("v0.10.0", "0.2.9"))
        self.assertFalse(is_version_newer("0.2.1", "0.2.1"))
        self.assertFalse(is_version_newer("0.2.0", "0.2.1"))

    def test_detect_install_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(detect_install_mode(root, frozen=False), "source_zip")
            (root / ".git").mkdir()
            self.assertEqual(detect_install_mode(root, frozen=False), "git")
            self.assertEqual(detect_install_mode(root, frozen=True), "frozen")

    def test_git_update_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote = base / "remote.git"
            _git(base, "init", "--bare", str(remote))

            author = base / "author"
            _git(base, "clone", str(remote), str(author))
            _git(author, "checkout", "-b", "main")
            (author / "live_debug").mkdir()
            (author / "live_debug" / "__init__.py").write_text('__version__ = "0.2.1"\n', encoding="utf-8")
            _git(author, "add", ".")
            _git(author, "commit", "-m", "初始版本")
            _git(author, "push", "-u", "origin", "main")
            _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")

            client = base / "client"
            _git(base, "clone", str(remote), str(client))

            # 1. Exact match -> up to date (no popup)
            info_same = check_for_updates(client, current_version="0.2.1")
            self.assertEqual(info_same.install_mode, "git")
            self.assertFalse(info_same.has_update)

            # 2. Local commit ahead of origin/main -> must NOT prompt as outdated
            (client / "local_note.txt").write_text("wip", encoding="utf-8")
            _git(client, "add", "local_note.txt")
            _git(client, "commit", "-m", "本地开发提交")
            info_ahead = check_for_updates(client, current_version="0.2.1")
            self.assertFalse(info_ahead.has_update)

            # Reset client cleanly back to origin/main
            _git(client, "reset", "--hard", "origin/main")

            # 3. Remote gets a new commit -> check_for_updates detects it & apply_update fast-forwards
            (author / "live_debug" / "__init__.py").write_text('__version__ = "0.3.0"\n', encoding="utf-8")
            _git(author, "add", ".")
            _git(author, "commit", "-m", "发布 0.3.0 优化 Windows")
            _git(author, "push", "origin", "main")

            info_new = check_for_updates(client, current_version="0.2.1")
            self.assertTrue(info_new.has_update)
            self.assertEqual(info_new.latest_version, "0.3.0")
            self.assertEqual(info_new.commits_behind, 1)
            self.assertIn("发布 0.3.0 优化 Windows", info_new.release_notes)

            # Dirty tree guard refuses update safely
            (client / "live_debug" / "__init__.py").write_text('__version__ = "dirty"\n', encoding="utf-8")
            dirty_res = apply_update(info_new, client)
            self.assertFalse(dirty_res.success)
            _git(client, "checkout", "--", "live_debug/__init__.py")

            ok_res = apply_update(info_new, client)
            self.assertTrue(ok_res.success, msg=ok_res.error)
            self.assertTrue(ok_res.needs_restart)
            self.assertIn("0.3.0", (client / "live_debug" / "__init__.py").read_text(encoding="utf-8"))

    def test_github_api_check_and_zip_extract_safety(self) -> None:
        # Up-to-date non-git install -> has_update=False even if GitHub REST API is rate-limited (403)
        import urllib.error

        def _rate_limited(_u, _t):
            raise urllib.error.HTTPError(_u, 403, "rate limit exceeded", None, None)

        same_info = _check_github_api_update(
            install_mode="source_zip",
            current_version="0.2.1",
            fetch_json=_rate_limited,
            fetch_text=lambda _u, _t: '__version__ = "0.2.1"',
        )
        self.assertFalse(same_info.has_update)
        self.assertEqual(same_info.error, "")

        # Newer version from API -> has_update=True
        new_info = _check_github_api_update(
            install_mode="source_zip",
            current_version="0.2.1",
            fetch_json=lambda _u, _t: {"tag_name": "v0.2.5", "body": "Windows fix"},
            fetch_text=lambda _u, _t: '__version__ = "0.2.5"',
        )
        self.assertTrue(new_info.has_update)
        self.assertEqual(new_info.latest_version, "0.2.5")

        # Valid zip overlay extraction strips GitHub top folder
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("LiveDebug-main/live_debug/__init__.py", '__version__ = "0.2.5"\n')
            zf.writestr("LiveDebug-main/README.md", "updated\n")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            written = _safe_extract_github_zip(buf.getvalue(), root)
            self.assertEqual(written, 2)
            self.assertIn("0.2.5", (root / "live_debug" / "__init__.py").read_text(encoding="utf-8"))

        # Reject path traversal zip entry
        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w") as zf:
            zf.writestr("LiveDebug-main/../../outside.txt", "oops")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(RuntimeError):
                _safe_extract_github_zip(bad_buf.getvalue(), Path(td))


class TestWindowsAdaptationAndUI(unittest.TestCase):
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

    def test_windows_dll_discovery_and_friendly_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg_dir = root / "D_SEGGER" / "JLink_V810"
            reg_dir.mkdir(parents=True)
            x64_dll = reg_dir / "JLink_x64.dll"
            x64_dll.write_bytes(b"MZ")

            alt_dir = root / "x86_segger"
            alt_dir.mkdir()
            x86_dll = alt_dir / "JLinkARM.dll"
            x86_dll.write_bytes(b"MZ")

            class _FakeKey:
                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            fake_winreg = types.SimpleNamespace(
                HKEY_LOCAL_MACHINE=1,
                HKEY_CURRENT_USER=2,
                KEY_READ=0x20019,
                KEY_WOW64_64KEY=0x0100,
                KEY_WOW64_32KEY=0x0200,
                OpenKey=lambda *_a: _FakeKey(),
                QueryValueEx=lambda *_a: (str(reg_dir), 1),
            )

            matches, mismatches = find_jlink_library_paths(
                platform_win=True,
                ptr_bits=64,
                env={},
                extra_dirs=[alt_dir],
                winreg_mod=fake_winreg,
            )
            self.assertIn(str(x64_dll), matches)
            self.assertIn(str(x86_dll), mismatches)

            # Fallback loader uses discovered dll path when pylink.JLink() raises Expected DLL error
            fake_jlink_obj = object()
            calls = []

            def _fake_jlink(lib=None):
                calls.append(lib)
                if lib is None:
                    raise TypeError("Expected to be given a valid DLL.")
                return fake_jlink_obj

            fake_mod = types.SimpleNamespace(
                JLink=_fake_jlink,
                Library=lambda dllpath=None: {"dllpath": dllpath},
            )
            with patch("live_debug.backend.find_jlink_library_paths", return_value=([str(x64_dll)], [])):
                got = _open_pylink_instance(fake_mod)
            self.assertIs(got, fake_jlink_obj)
            self.assertEqual(calls[-1], {"dllpath": str(x64_dll)})

            # When nothing works at all, raises clear Chinese RuntimeError (not raw cryptic TypeError)
            bad_mod = types.SimpleNamespace(
                JLink=lambda lib=None: (_ for _ in ()).throw(TypeError("Expected to be given a valid DLL.")),
                Library=lambda dllpath=None: None,
            )
            with patch("live_debug.backend.find_jlink_library_paths", return_value=([], [str(x86_dll)])), patch(
                "sys.platform", "win32"
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    _open_pylink_instance(bad_mod)
            err_msg = str(ctx.exception)
            self.assertIn("SEGGER J-Link", err_msg)
            self.assertIn("32 位", err_msg)
            self.assertIn("Expected to be given a valid DLL.", err_msg)

    def test_windows_config_path_and_font_defaults(self) -> None:
        self.assertEqual(
            default_ui_font_family({"Microsoft YaHei UI", "Segoe UI"}, os_name="nt"),
            "Microsoft YaHei UI",
        )
        with tempfile.TemporaryDirectory() as td:
            appdata = Path(td) / "AppData" / "Roaming"
            fake_home = Path(td) / "FakeHome"
            old_xdg = os.environ.pop("XDG_CONFIG_HOME", None)
            try:
                with patch.dict(os.environ, {"APPDATA": str(appdata)}), patch(
                    "pathlib.Path.home", return_value=fake_home
                ):
                    self.assertEqual(_config_path(platform_nt=True), appdata / "live_debug" / "config.json")
            finally:
                if old_xdg is not None:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

        with patch.object(launcher_main.os, "name", "nt"):
            cands = launcher_main._pyside6_candidates()
            self.assertTrue(any(c.lower().endswith("python.exe") for c in cands))

    def test_startup_update_popup_behavior_and_dialog(self) -> None:
        win = LiveDebugMainWindow()
        try:
            self.assertTrue(win.cfg.get("auto_check_update", True))

            # 1. Latest version -> silent (NO popup on startup)
            with patch("live_debug.qt_app.show_message_box") as mock_msg:
                win._handle_update_result(
                    UpdateInfo(has_update=False, install_mode="git", current_version="0.2.1"),
                    interactive=False,
                )
            self.assertIsNone(win._update_dlg)
            mock_msg.assert_not_called()

            # 2. Network error on startup -> silent (NO popup)
            with patch("live_debug.qt_app.show_message_box") as mock_msg:
                win._handle_update_result(
                    UpdateInfo(has_update=False, install_mode="git", current_version="0.2.1", error="timeout"),
                    interactive=False,
                )
            self.assertIsNone(win._update_dlg)
            mock_msg.assert_not_called()

            # 3. Manual check when up to date -> shows info message box
            with patch("live_debug.qt_app.show_message_box") as mock_msg:
                win._handle_update_result(
                    UpdateInfo(has_update=False, install_mode="git", current_version="0.2.1"),
                    interactive=True,
                )
            mock_msg.assert_called_once()

            # 4. Newer version available -> pops UpdateDialog; user can skip or update
            new_info = UpdateInfo(
                has_update=True,
                install_mode="git",
                current_version="0.2.1",
                latest_version="0.2.9",
                target_id="0.2.9@abcdef1",
                release_notes="• abcdef1 修复连接与更新",
                commits_behind=1,
            )
            restarted = []
            win._update_applier = lambda _i: UpdateApplyResult(success=True, needs_restart=True, message="done")
            win._update_restarter = lambda: restarted.append(True)
            win._handle_update_result(new_info, interactive=False)
            self.assertIsNotNone(win._update_dlg)
            self.assertTrue(win._update_dlg.isVisible())

            # Test skip saves skipped_update_version and suppresses repeat startup prompt
            win._update_dlg.on_skip()
            self.assertEqual(win.cfg.get("skipped_update_version"), "0.2.9@abcdef1")
            win._update_dlg = None
            win._handle_update_result(new_info, interactive=False)
            self.assertIsNone(win._update_dlg)

            # Reset skip & test interactive update + restart trigger
            win.cfg["skipped_update_version"] = ""
            dlg = UpdateDialog(
                win,
                win.cfg,
                new_info,
                on_apply_fn=lambda _i: UpdateApplyResult(success=True, needs_restart=True, message="done"),
                on_restart_fn=lambda: restarted.append("restarted"),
            )
            dlg.on_update()
            for _ in range(80):
                QTest.qWait(20)
                if dlg.action == "updated":
                    break
            self.assertEqual(dlg.action, "updated")
            self.assertEqual(restarted, ["restarted"])
            dlg.close()

            # SettingsDialog preserves auto_check_update toggle
            sdlg = SettingsDialog(win, win.cfg, win._apply_cfg, win._log, on_check_update=lambda: None)
            sdlg.auto_upd_chk.setChecked(False)
            sdlg._apply()
            self.assertFalse(win.cfg["auto_check_update"])
            sdlg.close()
        finally:
            win.close()

    def test_message_box_helper_prevents_text_clipping(self) -> None:
        seen = {}

        def _inspect_exec(box_self):
            lbl = box_self.findChild(QLabel, "qt_msgbox_label")
            seen["min_w"] = box_self.minimumWidth()
            seen["lbl_wrap"] = lbl.wordWrap() if lbl else False
            seen["lbl_min_w"] = lbl.minimumWidth() if lbl else 0
            return QMessageBox.Ok

        with patch.object(QMessageBox, "exec", _inspect_exec):
            show_message_box(None, "critical", "连接失败", "Expected to be given a valid DLL.")
        self.assertGreaterEqual(seen["min_w"], 420)
        self.assertTrue(seen["lbl_wrap"])
        self.assertGreaterEqual(seen["lbl_min_w"], 360)


class TestInstallWizard(unittest.TestCase):
    def test_custom_directory_install_and_artifacts(self) -> None:
        import install_wizard

        self.assertIn("LiveDebug", str(install_wizard.default_install_dir("posix")))
        with patch("install_wizard.os.path.isdir", return_value=True):
            self.assertEqual(str(install_wizard.default_install_dir("nt")), "D:\\LiveDebug")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "CustomPath" / "MyLiveDebug"
            xdg_data = root / "xdg_data"
            with patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg_data)}):
                res = install_wizard.install_to_directory(
                    target,
                    use_venv=False,
                    install_jlink=False,
                    create_desktop=True,
                    log_cb=lambda _m: None,
                )
            self.assertTrue(res.success, msg=res.error)
            self.assertTrue((target / "main.py").is_file())
            self.assertTrue((target / "live_debug" / "updater.py").is_file())
            self.assertTrue((target / "assets" / "icon.ico").is_file())
            self.assertIsNotNone(res.launcher_path)
            self.assertTrue(res.launcher_path.is_file())
            self.assertIsNotNone(res.uninstall_path)
            self.assertTrue(res.uninstall_path.is_file())
            self.assertIsNotNone(res.desktop_entry)
            self.assertTrue(res.desktop_entry.is_file())
            desktop_txt = res.desktop_entry.read_text(encoding="utf-8")
            self.assertIn(str(target), desktop_txt)

    def test_windows_installer_assets_encoding(self) -> None:
        root = Path(__file__).resolve().parent.parent
        ps1_bytes = (root / "installer" / "Install-LiveDebug.ps1").read_bytes()
        iss = (root / "packaging" / "windows_installer.iss").read_bytes()
        self.assertTrue(ps1_bytes.startswith(b"\xef\xbb\xbf"), "Install-LiveDebug.ps1 requires UTF-8 BOM for PS 5.1")
        self.assertTrue(iss.startswith(b"\xef\xbb\xbf"), "windows_installer.iss requires UTF-8 BOM")
        self.assertTrue((root / "Install-LiveDebug.bat").is_file())
        self.assertTrue((root / "packaging" / "release-windows.yml.example").is_file())

        ps1_text = ps1_bytes.decode("utf-8-sig")
        self.assertIn("Invoke-LoggedProcess", ps1_text)
        self.assertIn("LiveDebugProcCapture", ps1_text)
        self.assertIn("pypi.tuna.tsinghua.edu.cn/simple", ps1_text)
        self.assertIn("$chkMirror.Checked = $true", ps1_text)
        self.assertIn("sys.maxsize > 2**32", ps1_text)

    def test_pyproject_uses_pep639_license_metadata(self) -> None:
        import tomllib

        root = Path(__file__).resolve().parent.parent
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["license"], "MIT")
        self.assertEqual(data["project"]["license-files"], ["LICENSE"])
        reqs = data["build-system"]["requires"]
        self.assertTrue(any(r.startswith("setuptools>=77") for r in reqs))
        self.assertTrue(any(r.startswith("packaging>=24.2") for r in reqs))

    def test_install_wizard_mirror_fallback_and_streaming(self) -> None:
        import install_wizard

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "App"
            calls: list[list[str]] = []
            logs: list[str] = []

            def _fake_run_step(cmd, cwd, log_cb, **_kw):
                calls.append(list(cmd))
                if "-i" in cmd and "tsinghua" in " ".join(cmd):
                    raise RuntimeError("mirror timeout")

            fake_venv_py = target / ".venv" / ("Scripts" if os.name == "nt" else "bin") / (
                "python.exe" if os.name == "nt" else "python3"
            )
            with patch("install_wizard._run_step", side_effect=_fake_run_step), patch(
                "install_wizard._pip_needs_upgrade", return_value=False
            ), patch("install_wizard._venv_python", return_value=fake_venv_py):
                res = install_wizard.install_to_directory(
                    target,
                    use_venv=True,
                    install_jlink=True,
                    create_desktop=False,
                    create_start_menu=False,
                    use_mirror=True,
                    log_cb=logs.append,
                )
            self.assertTrue(res.success, msg=res.error)
            pip_calls = [c for c in calls if "pip" in c]
            self.assertEqual(len(pip_calls), 2)
            self.assertIn(install_wizard.TSINGHUA_PYPI_URL, pip_calls[0])
            self.assertNotIn(install_wizard.TSINGHUA_PYPI_URL, pip_calls[1])
            self.assertTrue(any("回退官方 PyPI 源" in ln for ln in logs))

        with tempfile.TemporaryDirectory() as td:
            streamed: list[str] = []
            install_wizard._run_step(
                [sys.executable, "-c", "print('line-one'); print('line-two')"],
                Path(td),
                streamed.append,
            )
            self.assertTrue(any("line-one" in ln for ln in streamed))
            self.assertTrue(any("line-two" in ln for ln in streamed))

    def test_sync_installed_icons_refreshes_linux_hicolor_and_resolves_app_icon(self) -> None:
        root = Path(__file__).resolve().parent.parent
        _ensure_app()
        app_icon = _resolve_app_icon()
        self.assertIsNotNone(app_icon)
        self.assertFalse(app_icon.isNull())

        with tempfile.TemporaryDirectory() as td:
            xdg_data = Path(td) / "xdg_data"
            apps = xdg_data / "applications"
            icon256 = xdg_data / "icons" / "hicolor" / "256x256" / "apps"
            icon_svg = xdg_data / "icons" / "hicolor" / "scalable" / "apps"
            apps.mkdir(parents=True)
            icon256.mkdir(parents=True)
            icon_svg.mkdir(parents=True)
            (apps / "live-debug.desktop").write_text("[Desktop Entry]\nName=Live Debug\n", encoding="utf-8")
            (icon256 / "live-debug.png").write_bytes(b"old-png")
            (icon_svg / "live-debug.svg").write_text("old-svg", encoding="utf-8")

            with patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg_data)}):
                sync_installed_icons(root)

            self.assertEqual((icon256 / "live-debug.png").read_bytes(), (root / "assets" / "icon.png").read_bytes())
            self.assertEqual((icon_svg / "live-debug.svg").read_bytes(), (root / "assets" / "icon.svg").read_bytes())


if __name__ == "__main__":
    unittest.main()
