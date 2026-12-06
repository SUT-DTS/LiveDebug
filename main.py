#!/usr/bin/env python3
"""Convenience entry: `python main.py` from the repo root (no install needed)."""

import multiprocessing as mp
import os
import shutil
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def _pyside6_candidates() -> list[str]:
    """Return ordered Python / live-debug executable candidates that may have PySide6."""
    home = Path_home = os.path.expanduser("~")
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        cands = [
            os.path.join(home, "anaconda3", "python.exe"),
            os.path.join(home, "miniconda3", "python.exe"),
            os.path.join(home, "miniforge3", "python.exe"),
            os.path.join(home, "mambaforge", "python.exe"),
            os.path.join(home, ".venv", "Scripts", "python.exe"),
            os.path.join(_HERE, ".venv", "Scripts", "python.exe"),
        ]
        for ver in ("Python313", "Python312", "Python311", "Python310", "Python39"):
            cands.append(os.path.join(local_app, "Programs", "Python", ver, "python.exe"))
        for cmd in ("python", "live-debug"):
            found = shutil.which(cmd)
            if found:
                cands.append(found)
        return cands

    return [
        os.path.join(Path_home, "anaconda3", "bin", "python3"),
        os.path.join(Path_home, "miniconda3", "bin", "python3"),
        os.path.join(Path_home, "miniforge3", "bin", "python3"),
        os.path.join(Path_home, ".local", "bin", "python3"),
        os.path.join(_HERE, ".venv", "bin", "python3"),
        shutil.which("live-debug"),
    ]


def _ensure_pyside6() -> None:
    """If launched via a Python without PySide6, relaunch with the PySide6 interpreter."""
    if getattr(sys, "frozen", False):
        return
    try:
        import PySide6  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get("LIVE_DEBUG_REEXEC"):
        return
    extra_kw = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        extra_kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    for cand in _pyside6_candidates():
        if not cand or not os.path.exists(cand):
            continue
        if os.path.realpath(cand) == os.path.realpath(sys.executable):
            continue
        env = dict(os.environ, LIVE_DEBUG_REEXEC="1")
        stem = os.path.splitext(os.path.basename(cand))[0].lower()
        if stem == "live-debug":
            cmd = [cand, *sys.argv[1:]]
        else:
            try:
                ok = subprocess.run(
                    [cand, "-c", "import PySide6"],
                    capture_output=True,
                    timeout=10,
                    **extra_kw,
                ).returncode == 0
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                continue
            cmd = [cand, os.path.abspath(__file__), *sys.argv[1:]]
        if os.name == "nt":
            sys.exit(subprocess.call(cmd, env=env))
        os.execve(cand, cmd, env)


_ensure_pyside6()

from live_debug.app import main  # noqa: E402

if __name__ == "__main__":
    mp.freeze_support()
    main()
