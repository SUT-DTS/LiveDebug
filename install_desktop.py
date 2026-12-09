#!/usr/bin/env python3
"""Install live-debug into the Linux application menu.

Creates ~/.local/share/applications/live-debug.desktop and installs icons into
the hicolor icon theme, so it appears in the app launcher / application grid.
Run again anytime to reinstall/update paths.

The launcher prefers a Python whose Tk supports fontconfig/Xft (full modern
fonts, CubeIDE-style Ubuntu Mono / Noto CJK). If none is found it falls back
to the current interpreter (anaconda Tk = X11 core fonts only).
"""

import os
import shutil
import subprocess
import sys

PROJ = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
DATA = os.path.join(HOME, ".local", "share")

APPS = os.path.join(DATA, "applications")
ICON_256 = os.path.join(DATA, "icons", "hicolor", "256x256", "apps")
ICON_SCALABLE = os.path.join(DATA, "icons", "hicolor", "scalable", "apps")

# 检测脚本：该 Python 是否已安装 PySide6 与 pyelftools
_PROBE = "import PySide6, elftools; import sys; sys.exit(0)"


def _pick_python():
    """优先选择已安装 PySide6 的 Python 解释器。"""
    candidates = [sys.executable]
    for name in ("python3", "python"):
        p = shutil.which(name)
        if p:
            candidates.append(p)
    candidates.extend(["/usr/bin/python3", "/usr/bin/python3.11", "/usr/bin/python3.10"])
    seen = set()
    for p in candidates:
        if not p or p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        try:
            if subprocess.run([p, "-c", _PROBE],
                              capture_output=True, timeout=20).returncode == 0:
                return p
        except Exception:  # noqa: BLE001
            continue
    return sys.executable


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)


def main():
    python = _pick_python()

    ensure_dir(APPS)
    ensure_dir(ICON_256)
    ensure_dir(ICON_SCALABLE)

    # icons (ensure world-readable 0644 so desktop shell / icon cache can read them)
    png_dst = os.path.join(ICON_256, "live-debug.png")
    svg_dst = os.path.join(ICON_SCALABLE, "live-debug.svg")
    shutil.copyfile(os.path.join(PROJ, "assets", "icon.png"), png_dst)
    shutil.copyfile(os.path.join(PROJ, "assets", "icon.svg"), svg_dst)
    os.chmod(png_dst, 0o644)
    os.chmod(svg_dst, 0o644)

    def _q(arg: str) -> str:
        return f'"{arg}"' if " " in arg else arg

    exec_cmd = f"{_q(python)} {_q(os.path.join(PROJ, 'main.py'))}"
    # desktop entry (remove first so GNOME/GIO reloads changed Exec & Icon immediately)
    entry = f"""[Desktop Entry]
Type=Application
Version=1.0
Name=Live Debug
GenericName=Embedded Live Debugger
Comment=免改固件多探针实时变量调试 / 波形 / 3D 姿态（PySide6）
Exec={exec_cmd}
Path={PROJ}
Icon=live-debug
StartupWMClass=live-debug
Terminal=false
Categories=Development;Debugger;Electronics;
Keywords=J-Link;CMSIS-DAP;ST-Link;probe-rs;OpenOCD;debug;oscilloscope;IMU;arm;
StartupNotify=true
"""
    desktop_path = os.path.join(APPS, "live-debug.desktop")
    if os.path.exists(desktop_path):
        os.unlink(desktop_path)
    with open(desktop_path, "w", encoding="utf-8") as fh:
        fh.write(entry)
    os.chmod(desktop_path, 0o755)

    # refresh caches (best-effort)
    for cmd in ("update-desktop-database",):
        if shutil.which(cmd):
            subprocess.run([cmd, APPS], check=False)
    for cmd in ("gtk-update-icon-cache",):
        if shutil.which(cmd):
            subprocess.run([cmd, "-f", "-t",
                            os.path.join(DATA, "icons", "hicolor")], check=False)

    print("已安装到应用菜单：")
    print("  " + desktop_path)
    print("图标：", os.path.join(ICON_256, "live-debug.png"))
    print("启动命令：", f'{python} {os.path.join(PROJ, "main.py")}')
    print("现在可在应用启动器里搜索 “Live Debug”。")


if __name__ == "__main__":
    main()
