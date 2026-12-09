#!/usr/bin/env python3
"""Interactive installer wizard for LiveDebug (choose install path, create venv & shortcuts).

Supports PySide6 GUI (when installed), Tkinter GUI (Python stdlib fallback),
and headless/CLI mode (``--prefix /path/to/LiveDebug --yes``).
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SOURCE_ROOT = Path(__file__).resolve().parent
JLINK_URL = "https://www.segger.com/downloads/jlink/"
TSINGHUA_PYPI_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
TSINGHUA_PYPI_HOST = "pypi.tuna.tsinghua.edu.cn"

_COPY_ITEMS = (
    "live_debug",
    "assets",
    "packaging",
    "installer",
    "main.py",
    "pyproject.toml",
    "README.md",
    "README_zh.md",
    "LICENSE",
    "install_desktop.py",
    "install_wizard.py",
    "Install-LiveDebug.bat",
)

_IGNORE_PATTERNS = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".git",
    ".venv",
    "venv",
    "build",
    "dist",
    ".pytest_cache",
    "*.egg-info",
)


@dataclass
class InstallResult:
    """Result returned after installing LiveDebug into a chosen folder."""

    success: bool
    install_dir: Path
    launcher_path: Path | None = None
    uninstall_path: Path | None = None
    desktop_entry: Path | None = None
    error: str = ""


def default_install_dir(os_name: str | None = None) -> Path:
    """Return sensible default install folder for the current platform."""
    cur_os = os.name if os_name is None else os_name
    if cur_os == "nt":
        if os.path.isdir("D:\\"):
            return Path("D:\\LiveDebug")
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "Programs" / "LiveDebug"
    return Path.home() / ".local" / "opt" / "LiveDebug"


def check_jlink_driver() -> tuple[bool, str]:
    """Check whether a native SEGGER J-Link shared library is currently findable."""
    try:
        sys.path.insert(0, str(SOURCE_ROOT))
        from live_debug.backend import find_jlink_library_paths

        matches, mismatches = find_jlink_library_paths()
        if matches:
            return True, f"已检测到 J-Link 驱动：{matches[0]}"
        if mismatches:
            return False, f"检测到架构不匹配的 J-Link 库：{mismatches[0]}"
    except Exception:  # noqa: BLE001
        pass
    if os.name == "nt":
        return False, "未检测到 J-Link 原生驱动（连接真机前需安装 SEGGER J-Link Software Pack）"
    return False, "未在 /opt/SEGGER 检测到 libjlinkarm.so（连接真机前请安装 SEGGER Linux Pack）"


def _copy_project_tree(source_dir: Path, target_dir: Path, log_cb: Callable[[str], None]) -> None:
    src = source_dir.resolve()
    dst = target_dir.resolve()
    dst.mkdir(parents=True, exist_ok=True)
    if src == dst:
        log_cb(f"安装目标即当前源码目录，保留文件：{dst}")
        return

    for rel in _COPY_ITEMS:
        s_item = src / rel
        d_item = dst / rel
        if not s_item.exists():
            continue
        if s_item.is_dir():
            if d_item.exists():
                shutil.rmtree(d_item)
            shutil.copytree(s_item, d_item, ignore=_IGNORE_PATTERNS)
        else:
            d_item.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s_item, d_item)
    log_cb(f"已复制程序文件到：{dst}")


def _venv_python(venv_dir: Path, is_win: bool) -> Path:
    return venv_dir / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python3")


def _run_step(
    cmd: list[str],
    cwd: Path,
    log_cb: Callable[[str], None],
    *,
    env: dict[str, str] | None = None,
) -> None:
    """Run a command with live line-by-line output streaming to ``log_cb``."""
    kw: dict = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc_env = dict(os.environ)
    proc_env["PYTHONUNBUFFERED"] = "1"
    proc_env["PYTHONIOENCODING"] = "utf-8"
    proc_env["PIP_NO_INPUT"] = "1"
    if env:
        proc_env.update(env)

    tail: deque[str] = deque(maxlen=25)
    with subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=proc_env,
        **kw,
    ) as proc:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if line.strip():
                    tail.append(line.strip())
                    log_cb(f"  {line.strip()}")
        rc = proc.wait()
    if rc != 0:
        detail = "\n".join(tail).strip() or f"exit {rc}"
        raise RuntimeError(f"命令失败 ({' '.join(cmd)}):\n{detail}")


def _pip_needs_upgrade(py_exe: Path) -> bool:
    """Return True if the environment's pip is older than 22.0 (PEP 660 editable support)."""
    kw: dict = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        res = subprocess.run(
            [
                str(py_exe),
                "-c",
                "import pip; p=tuple(int(x) for x in pip.__version__.split('.')[:2]); raise SystemExit(0 if p >= (22, 0) else 1)",
            ],
            capture_output=True,
            timeout=15,
            **kw,
        )
        return res.returncode != 0
    except Exception:  # noqa: BLE001
        return False


def _windows_desktop_dir() -> Path:
    """Return the active Windows Desktop folder (supports OneDrive Desktop redirection)."""
    if os.name == "nt":
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    "[Environment]::GetFolderPath('Desktop')",
                ],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            out = (res.stdout or "").strip()
            if out and Path(out).is_dir():
                return Path(out)
        except Exception:  # noqa: BLE001
            pass
    return Path.home() / "Desktop"


def _refresh_windows_icon_cache() -> None:
    """Notify Windows Explorer to refresh shortcut/icon caches after install."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:  # noqa: BLE001
        pass
    ie4u = shutil.which("ie4uinit.exe")
    if ie4u:
        try:
            kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
            subprocess.run([ie4u, "-show"], capture_output=True, timeout=5, check=False, **kw)
        except Exception:  # noqa: BLE001
            pass


def _setup_windows_launchers(
    target_dir: Path,
    py_exe: Path,
    create_desktop: bool,
    create_menu: bool,
    log_cb: Callable[[str], None],
) -> tuple[Path, Path]:
    pyw = py_exe.with_name("pythonw.exe")
    runner = pyw if pyw.is_file() else py_exe
    main_py = target_dir / "main.py"
    icon_ico = target_dir / "assets" / "icon.ico"

    vbs_path = target_dir / "Launch-LiveDebug.vbs"
    vbs_text = (
        'Set sh = CreateObject("WScript.Shell")\n'
        f'sh.CurrentDirectory = "{str(target_dir)}"\n'
        f'sh.Run """{str(runner)}"" ""{str(main_py)}""", 0, False\n'
    )
    vbs_path.write_text(vbs_text, encoding="utf-8")

    bat_path = target_dir / "LiveDebug.bat"
    bat_path.write_text(
        "@echo off\r\n"
        f'cd /d "{str(target_dir)}"\r\n'
        f'start "" "{str(runner)}" "{str(main_py)}" %*\r\n',
        encoding="utf-8",
    )

    desktop_dir = _windows_desktop_dir()
    desktop_lnk = desktop_dir / "Live Debug.lnk"
    menu_lnk = (
        Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Live Debug.lnk"
    )

    uninst_path = target_dir / "Uninstall-LiveDebug.bat"
    uninst_path.write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        f'del /f /q "{str(desktop_lnk)}" 2>nul\r\n'
        'del /f /q "%USERPROFILE%\\Desktop\\Live Debug.lnk" 2>nul\r\n'
        'del /f /q "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Live Debug.lnk" 2>nul\r\n'
        f'cd /d "%TEMP%"\r\n'
        f'rmdir /s /q "{str(target_dir)}"\r\n'
        "echo LiveDebug 卸载完成。\r\n"
        "pause\r\n",
        encoding="utf-8",
    )

    def _mk_lnk(lnk: Path) -> None:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        ps_cmd = (
            '$ws = New-Object -ComObject WScript.Shell; '
            f'$sc = $ws.CreateShortcut("{str(lnk)}"); '
            f'$sc.TargetPath = "{str(vbs_path)}"; '
            f'$sc.WorkingDirectory = "{str(target_dir)}"; '
            '$sc.Description = "Live Debug - 嵌入式实时波形与 3D 调试工具"; '
            + (f'$sc.IconLocation = "{str(icon_ico)}"; ' if icon_ico.is_file() else "")
            + "$sc.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            check=False,
        )

    if os.name == "nt":
        if create_desktop:
            _mk_lnk(desktop_lnk)
            log_cb(f"已创建桌面快捷方式：{desktop_lnk}")
        if create_menu:
            _mk_lnk(menu_lnk)
            log_cb(f"已创建开始菜单快捷方式：{menu_lnk}")
        if create_desktop or create_menu:
            _refresh_windows_icon_cache()

    return vbs_path, uninst_path


def _setup_linux_launchers(
    target_dir: Path,
    py_exe: Path,
    create_desktop: bool,
    log_cb: Callable[[str], None],
) -> tuple[Path, Path, Path | None]:
    main_py = target_dir / "main.py"
    launch_sh = target_dir / "live-debug-launch.sh"
    launch_sh.write_text(
        "#!/usr/bin/env bash\n"
        f'cd {shlex.quote(str(target_dir))}\n'
        f'exec {shlex.quote(str(py_exe))} {shlex.quote(str(main_py))} "$@"\n',
        encoding="utf-8",
    )
    os.chmod(launch_sh, 0o755)

    uninst_sh = target_dir / "uninstall.sh"
    uninst_sh.write_text(
        "#!/usr/bin/env bash\n"
        "set -e\n"
        'rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/live-debug.desktop"\n'
        f'rm -rf {shlex.quote(str(target_dir))}\n'
        'echo "LiveDebug 已从指定安装目录卸载。"\n',
        encoding="utf-8",
    )
    os.chmod(uninst_sh, 0o755)

    desktop_path: Path | None = None
    if create_desktop:
        data_dir = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        apps = data_dir / "applications"
        icon256 = data_dir / "icons" / "hicolor" / "256x256" / "apps"
        icon_svg = data_dir / "icons" / "hicolor" / "scalable" / "apps"
        apps.mkdir(parents=True, exist_ok=True)
        icon256.mkdir(parents=True, exist_ok=True)
        icon_svg.mkdir(parents=True, exist_ok=True)

        src_png = target_dir / "assets" / "icon.png"
        src_svg = target_dir / "assets" / "icon.svg"
        if src_png.is_file():
            dst_png = icon256 / "live-debug.png"
            shutil.copy2(src_png, dst_png)
            os.chmod(dst_png, 0o644)
        if src_svg.is_file():
            dst_svg = icon_svg / "live-debug.svg"
            shutil.copy2(src_svg, dst_svg)
            os.chmod(dst_svg, 0o644)

        exec_cmd = f"{shlex.quote(str(py_exe))} {shlex.quote(str(main_py))}"
        desktop_path = apps / "live-debug.desktop"
        if desktop_path.exists():
            desktop_path.unlink()
        desktop_path.write_text(
            f"""[Desktop Entry]
Type=Application
Version=1.0
Name=Live Debug
GenericName=Embedded Live Debugger
Comment=免改固件多探针实时变量调试 / 波形 / 3D 姿态（PySide6）
Exec={exec_cmd}
Path={str(target_dir)}
Icon=live-debug
StartupWMClass=live-debug
Terminal=false
Categories=Development;Debugger;Electronics;
Keywords=J-Link;CMSIS-DAP;ST-Link;probe-rs;OpenOCD;debug;oscilloscope;IMU;arm;
StartupNotify=true
""",
            encoding="utf-8",
        )
        os.chmod(desktop_path, 0o755)
        for cmd, arg in (
            ("update-desktop-database", str(apps)),
            ("gtk-update-icon-cache", str(data_dir / "icons" / "hicolor")),
        ):
            exe = shutil.which(cmd)
            if exe:
                flags = ["-f", "-t", arg] if cmd == "gtk-update-icon-cache" else [arg]
                subprocess.run([exe, *flags], capture_output=True, check=False)
        log_cb(f"已创建应用菜单快捷方式：{desktop_path}")

    return launch_sh, uninst_sh, desktop_path


def _pip_mirror_flags(index_url: str) -> list[str]:
    if not index_url:
        return []
    flags = ["-i", index_url]
    if "tsinghua.edu.cn" in index_url:
        flags += ["--trusted-host", TSINGHUA_PYPI_HOST]
    return flags


def install_to_directory(
    target_dir: str | Path,
    *,
    source_dir: str | Path = SOURCE_ROOT,
    use_venv: bool = True,
    install_jlink: bool = True,
    create_desktop: bool = True,
    create_start_menu: bool = True,
    use_mirror: bool = True,
    index_url: str = "",
    python_exe: str | None = None,
    log_cb: Callable[[str], None] = print,
    progress_cb: Callable[[int], None] | None = None,
) -> InstallResult:
    """Install LiveDebug into ``target_dir`` with optional isolated venv and shortcuts."""
    src = Path(source_dir).resolve()
    dst = Path(target_dir).expanduser().resolve()
    is_win = os.name == "nt"

    def _prog(pct: int) -> None:
        if progress_cb is not None:
            progress_cb(pct)

    try:
        _prog(10)
        log_cb(f"开始安装到：{dst}")
        if is_win and sys.maxsize <= 2**32 and use_venv and python_exe is None:
            log_cb("警告：当前 Python 为 32 位，PySide6 仅支持 64 位 Windows，建议改用 64 位 Python 3.9+。")
        _copy_project_tree(src, dst, log_cb)
        _prog(30)

        active_py = Path(python_exe or sys.executable)
        if use_venv:
            venv_dir = dst / ".venv"
            if not _venv_python(venv_dir, is_win).is_file():
                log_cb("正在创建独立 Python 运行环境 (.venv)…")
                _run_step([str(active_py), "-m", "venv", str(venv_dir)], dst, log_cb)
            active_py = _venv_python(venv_dir, is_win)
            _prog(55)
            extra = ".[jlink]" if install_jlink else "."
            resolved_index = index_url.strip() or (TSINGHUA_PYPI_URL if use_mirror else "")
            if _pip_needs_upgrade(active_py):
                log_cb("检测到旧版 pip，正在按需升级 pip…")
                up_cmd = [
                    str(active_py),
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--no-input",
                    "--upgrade",
                    "pip",
                    *_pip_mirror_flags(resolved_index),
                ]
                try:
                    _run_step(up_cmd, dst, log_cb)
                except RuntimeError:
                    if resolved_index and not index_url.strip():
                        log_cb("镜像升级 pip 失败，回退官方 PyPI 源…")
                        _run_step(
                            [str(active_py), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade", "pip"],
                            dst,
                            log_cb,
                        )
                    else:
                        raise
            _prog(68)
            base_cmd = [
                str(active_py),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--timeout",
                "30",
                "--retries",
                "3",
                "-e",
                extra,
            ]
            if resolved_index:
                log_cb(f"正在安装依赖包 ({extra})，使用镜像源：{resolved_index}")
                try:
                    _run_step([*base_cmd, *_pip_mirror_flags(resolved_index)], dst, log_cb)
                except RuntimeError:
                    if index_url.strip():
                        raise
                    log_cb("国内镜像安装失败，正在自动回退官方 PyPI 源重试…")
                    _run_step(base_cmd, dst, log_cb)
            else:
                log_cb(f"正在安装依赖包 ({extra})…")
                _run_step(base_cmd, dst, log_cb)
        _prog(88)

        if is_win:
            launcher, uninst = _setup_windows_launchers(
                dst, active_py, create_desktop, create_start_menu, log_cb
            )
            desktop_entry = None
        else:
            launcher, uninst, desktop_entry = _setup_linux_launchers(
                dst, active_py, create_desktop, log_cb
            )

        _prog(100)
        log_cb("安装完成！")
        return InstallResult(
            success=True,
            install_dir=dst,
            launcher_path=launcher,
            uninstall_path=uninst,
            desktop_entry=desktop_entry,
        )
    except Exception as exc:  # noqa: BLE001
        log_cb(f"安装失败：{exc}")
        return InstallResult(success=False, install_dir=dst, error=str(exc))


def _launch_installed(res: InstallResult) -> None:
    if res.launcher_path is None:
        return
    if os.name == "nt":
        os.startfile(str(res.launcher_path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen([str(res.launcher_path)], start_new_session=True)


def _run_qt_wizard() -> int:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QDialog,
        QFileDialog,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QVBoxLayout,
    )

    app = QApplication.instance() or QApplication(sys.argv[:1])
    dlg = QDialog()
    dlg.setWindowTitle("Live Debug 安装向导")
    dlg.resize(590, 460)
    icon_p = SOURCE_ROOT / "assets" / "icon.png"
    if icon_p.is_file():
        dlg.setWindowIcon(QIcon(str(icon_p)))

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(20, 18, 20, 18)
    lay.setSpacing(10)

    hdr = QLabel("Live Debug 安装向导")
    hdr.setStyleSheet("font-size: 14pt; font-weight: 700;")
    lay.addWidget(hdr)

    sub = QLabel("选择程序安装路径并配置快捷方式与运行环境，后续可在软件内自动检查更新。")
    sub.setWordWrap(True)
    lay.addWidget(sub)

    row = QHBoxLayout()
    path_edit = QLineEdit(str(default_install_dir()))
    browse_btn = QPushButton("浏览…")

    def _browse() -> None:
        picked = QFileDialog.getExistingDirectory(dlg, "选择安装位置", path_edit.text() or str(Path.home()))
        if picked:
            p = Path(picked)
            if p.name.lower() != "livedebug":
                p = p / "LiveDebug"
            path_edit.setText(str(p))

    browse_btn.clicked.connect(_browse)
    row.addWidget(QLabel("安装位置:"))
    row.addWidget(path_edit, 1)
    row.addWidget(browse_btn)
    lay.addLayout(row)

    venv_chk = QCheckBox("在安装目录创建独立运行环境 (.venv)（推荐）")
    venv_chk.setChecked(True)
    jlink_chk = QCheckBox("同时安装真机 J-Link Python 驱动包 (pylink-square)")
    jlink_chk.setChecked(True)
    desk_chk = QCheckBox("创建桌面 / 应用菜单快捷方式")
    desk_chk.setChecked(True)
    mirror_chk = QCheckBox("使用国内 PyPI 镜像加速（清华源，失败自动回退官方源）")
    mirror_chk.setChecked(True)
    lay.addWidget(venv_chk)
    lay.addWidget(jlink_chk)
    lay.addWidget(desk_chk)
    lay.addWidget(mirror_chk)

    jl_ok, jl_msg = check_jlink_driver()
    jl_row = QHBoxLayout()
    jl_lbl = QLabel(f"{'✓' if jl_ok else '!'} {jl_msg}")
    jl_lbl.setWordWrap(True)
    jl_row.addWidget(jl_lbl, 1)
    if not jl_ok:
        dl_jl = QPushButton("下载 SEGGER J-Link")
        dl_jl.clicked.connect(lambda: webbrowser.open(JLINK_URL))
        jl_row.addWidget(dl_jl)
    lay.addLayout(jl_row)

    pbar = QProgressBar()
    pbar.setRange(0, 100)
    pbar.setValue(0)
    lay.addWidget(pbar)

    log_box = QPlainTextEdit()
    log_box.setReadOnly(True)
    lay.addWidget(log_box, 1)

    launch_chk = QCheckBox("安装完成后立即启动 Live Debug")
    launch_chk.setChecked(True)
    lay.addWidget(launch_chk)

    btns = QHBoxLayout()
    close_btn = QPushButton("关闭")
    inst_btn = QPushButton("开始安装")
    inst_btn.setDefault(True)
    btns.addStretch(1)
    btns.addWidget(close_btn)
    btns.addWidget(inst_btn)
    lay.addLayout(btns)
    close_btn.clicked.connect(dlg.reject)

    state: dict = {"logs": deque(), "pct": 0, "res": None}
    poll = QTimer(dlg)
    poll.setInterval(80)

    def _flush() -> None:
        while state["logs"]:
            log_box.appendPlainText(state["logs"].popleft())
        pbar.setValue(state["pct"])
        res = state["res"]
        if res is not None:
            poll.stop()
            inst_btn.setEnabled(True)
            close_btn.setEnabled(True)
            path_edit.setEnabled(True)
            browse_btn.setEnabled(True)
            if res.success:
                inst_btn.setText("完成")
                inst_btn.clicked.disconnect()
                inst_btn.clicked.connect(dlg.accept)
                if launch_chk.isChecked():
                    _launch_installed(res)
                    dlg.accept()

    poll.timeout.connect(_flush)

    def _start() -> None:
        state["logs"].clear()
        state["pct"] = 0
        state["res"] = None
        inst_btn.setEnabled(False)
        close_btn.setEnabled(False)
        path_edit.setEnabled(False)
        browse_btn.setEnabled(False)
        target = path_edit.text().strip() or str(default_install_dir())
        use_v = venv_chk.isChecked()
        use_jl = jlink_chk.isChecked()
        use_desk = desk_chk.isChecked()
        use_mir = mirror_chk.isChecked()

        def _worker() -> None:
            res = install_to_directory(
                target,
                use_venv=use_v,
                install_jlink=use_jl,
                create_desktop=use_desk,
                create_start_menu=use_desk,
                use_mirror=use_mir,
                log_cb=lambda m: state["logs"].append(m),
                progress_cb=lambda p: state.__setitem__("pct", p),
            )
            state["res"] = res

        threading.Thread(target=_worker, daemon=True).start()
        poll.start()

    inst_btn.clicked.connect(_start)
    dlg.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
    dlg.exec()
    return 0


def _run_tk_wizard() -> int:
    import tkinter as tk
    from tkinter import filedialog, ttk

    root = tk.Tk()
    root.title("Live Debug 安装向导")
    root.geometry("580x430")
    root.resizable(False, False)

    frm = ttk.Frame(root, padding=16)
    frm.pack(fill="both", expand=True)

    ttk.Label(frm, text="Live Debug 安装向导", font=("", 14, "bold")).pack(anchor="w")
    ttk.Label(frm, text="请选择安装路径并点击「开始安装」。").pack(anchor="w", pady=(2, 10))

    path_var = tk.StringVar(value=str(default_install_dir()))
    prow = ttk.Frame(frm)
    prow.pack(fill="x", pady=4)
    ttk.Label(prow, text="安装位置：").pack(side="left")
    ttk.Entry(prow, textvariable=path_var).pack(side="left", fill="x", expand=True, padx=6)

    def _pick() -> None:
        d = filedialog.askdirectory(initialdir=path_var.get() or str(Path.home()), title="选择安装目录")
        if d:
            p = Path(d)
            if p.name.lower() != "livedebug":
                p = p / "LiveDebug"
            path_var.set(str(p))

    ttk.Button(prow, text="浏览…", command=_pick).pack(side="left")

    venv_var = tk.BooleanVar(value=True)
    jl_var = tk.BooleanVar(value=True)
    desk_var = tk.BooleanVar(value=True)
    mirror_var = tk.BooleanVar(value=True)
    launch_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(frm, text="创建独立运行环境 (.venv)（推荐）", variable=venv_var).pack(anchor="w")
    ttk.Checkbutton(frm, text="安装真机 J-Link 支持 (pylink-square)", variable=jl_var).pack(anchor="w")
    ttk.Checkbutton(frm, text="创建桌面 / 应用菜单快捷方式", variable=desk_var).pack(anchor="w")
    ttk.Checkbutton(frm, text="使用国内 PyPI 镜像加速（清华源，失败自动回退官方源）", variable=mirror_var).pack(anchor="w")

    _jl_ok, jl_msg = check_jlink_driver()
    ttk.Label(frm, text=jl_msg, wraplength=540).pack(anchor="w", pady=(6, 4))

    pvar = tk.IntVar(value=0)
    ttk.Progressbar(frm, variable=pvar, maximum=100).pack(fill="x", pady=4)

    txt = tk.Text(frm, height=8, state="disabled")
    txt.pack(fill="both", expand=True, pady=4)

    ttk.Checkbutton(frm, text="安装完成后立即启动 Live Debug", variable=launch_var).pack(anchor="w")

    brow = ttk.Frame(frm)
    brow.pack(fill="x", pady=(8, 0))
    btn_close = ttk.Button(brow, text="关闭", command=root.destroy)
    btn_close.pack(side="right", padx=(6, 0))
    btn_go = ttk.Button(brow, text="开始安装")
    btn_go.pack(side="right")

    logs: deque[str] = deque()
    state: dict = {"pct": 0, "res": None}

    def _poll() -> None:
        while logs:
            txt.configure(state="normal")
            txt.insert("end", logs.popleft() + "\n")
            txt.see("end")
            txt.configure(state="disabled")
        pvar.set(state["pct"])
        res = state["res"]
        if res is not None:
            btn_go.configure(state="normal")
            btn_close.configure(state="normal")
            if res.success:
                if launch_var.get():
                    _launch_installed(res)
                root.destroy()
            return
        root.after(80, _poll)

    def _start() -> None:
        btn_go.configure(state="disabled")
        btn_close.configure(state="disabled")
        state["res"] = None
        t_dir = path_var.get().strip() or str(default_install_dir())
        u_v, u_j, u_d, u_m = venv_var.get(), jl_var.get(), desk_var.get(), mirror_var.get()

        def _work() -> None:
            state["res"] = install_to_directory(
                t_dir,
                use_venv=u_v,
                install_jlink=u_j,
                create_desktop=u_d,
                create_start_menu=u_d,
                use_mirror=u_m,
                log_cb=logs.append,
                progress_cb=lambda p: state.__setitem__("pct", p),
            )

        threading.Thread(target=_work, daemon=True).start()
        root.after(80, _poll)

    btn_go.configure(command=_start)
    root.mainloop()
    return 0


def _run_cli_wizard(args: argparse.Namespace) -> int:
    target = args.prefix
    if not target and not args.yes:
        dft = default_install_dir()
        raw = input(f"请输入安装目录 [默认 {dft}]: ").strip()
        target = raw or str(dft)
    target = target or str(default_install_dir())
    res = install_to_directory(
        target,
        use_venv=not args.no_venv,
        install_jlink=not args.no_jlink,
        create_desktop=(not args.no_shortcut and not args.no_desktop),
        create_start_menu=(not args.no_shortcut and not args.no_start_menu),
        use_mirror=not args.no_mirror,
        index_url=args.index_url,
    )
    if res.success and args.launch:
        _launch_installed(res)
    return 0 if res.success else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LiveDebug 安装向导")
    parser.add_argument("--prefix", default="", help="指定安装目标目录")
    parser.add_argument("--yes", action="store_true", help="非交互使用默认参数安装")
    parser.add_argument("--cli", action="store_true", help="使用终端安装模式")
    parser.add_argument("--no-venv", action="store_true", help="不创建 .venv，直接复制代码与生成入口")
    parser.add_argument("--no-jlink", action="store_true", help="不安装 pylink-square")
    parser.add_argument("--no-shortcut", action="store_true", help="不生成桌面与菜单快捷方式")
    parser.add_argument("--no-desktop", action="store_true", help="不生成桌面快捷方式")
    parser.add_argument("--no-start-menu", action="store_true", help="不生成开始菜单快捷方式")
    parser.add_argument("--no-mirror", action="store_true", help="不使用国内 PyPI 镜像，直连官方 PyPI")
    parser.add_argument("--index-url", default="", help="指定自定义 pip PyPI 镜像源 URL")
    parser.add_argument("--launch", action="store_true", help="安装完成后立即启动")
    args = parser.parse_args(argv)

    if args.cli or args.prefix or args.yes:
        return _run_cli_wizard(args)

    if os.name != "nt" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return _run_cli_wizard(args)

    try:
        import PySide6  # noqa: F401
        return _run_qt_wizard()
    except Exception:  # noqa: BLE001
        pass
    try:
        return _run_tk_wizard()
    except Exception:  # noqa: BLE001
        return _run_cli_wizard(args)


if __name__ == "__main__":
    raise SystemExit(main())
