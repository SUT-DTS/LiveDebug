"""Cross-platform startup update checker and self-updater for LiveDebug."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from . import __version__

GITHUB_OWNER = "SUT-DTS"
GITHUB_REPO = "LiveDebug"
OFFICIAL_REPO_WEB_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
OFFICIAL_GIT_URL = f"{OFFICIAL_REPO_WEB_URL}.git"
OFFICIAL_RELEASES_URL = f"{OFFICIAL_REPO_WEB_URL}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
GITHUB_MAIN_COMMIT_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/commits/main"
RAW_INIT_URL = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/main/live_debug/__init__.py"
MAIN_ZIP_URL = f"https://codeload.github.com/{GITHUB_OWNER}/{GITHUB_REPO}/zip/refs/heads/main"

_LEGACY_REPO_FRAGMENTS = (
    "github.com/oxideeee/livedebug",
    "github.com:oxideeee/livedebug",
    "github.com/robomaster-dts/livedebug",
    "github.com:robomaster-dts/livedebug",
)
_HTTP_HEADERS = {
    "User-Agent": f"LiveDebug/{__version__}",
    "Accept": "application/vnd.github+json",
}


@dataclass
class UpdateInfo:
    """Result of checking upstream for a newer release or commit."""

    has_update: bool
    install_mode: str  # "git" | "source_zip" | "frozen"
    current_version: str
    latest_version: str = ""
    current_commit: str = ""
    latest_commit: str = ""
    target_id: str = ""
    release_notes: str = ""
    download_url: str = OFFICIAL_RELEASES_URL
    zip_url: str = MAIN_ZIP_URL
    commits_behind: int = 0
    error: str = ""
    changes: list[str] = field(default_factory=list)


@dataclass
class UpdateApplyResult:
    """Outcome of executing an in-place update or browser handoff."""

    success: bool
    needs_restart: bool = False
    opened_browser: bool = False
    message: str = ""
    error: str = ""


def parse_version(ver: str) -> tuple[int, ...]:
    """Parse version string like 'v0.2.1' or '0.2.1' into comparable integers."""
    cleaned = (ver or "").strip().lstrip("vV")
    nums = [int(m) for m in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_version_newer(candidate: str, current: str) -> bool:
    """Return True iff ``candidate`` represents a strictly higher semantic version."""
    c_parts = list(parse_version(candidate))
    cur_parts = list(parse_version(current))
    width = max(len(c_parts), len(cur_parts))
    c_parts.extend([0] * (width - len(c_parts)))
    cur_parts.extend([0] * (width - len(cur_parts)))
    return tuple(c_parts) > tuple(cur_parts)


def parse_version_from_init_py(text: str) -> str:
    """Extract ``__version__ = '...'`` from live_debug/__init__.py source text."""
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text or "")
    return m.group(1).strip() if m else ""


def get_app_root(app_root: Path | str | None = None) -> Path:
    """Resolve installation root directory cleanly for source and frozen builds."""
    if app_root is not None:
        return Path(app_root).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def detect_install_mode(app_root: Path | str | None = None, frozen: bool | None = None) -> str:
    """Return 'frozen', 'git', or 'source_zip'."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if is_frozen:
        return "frozen"
    root = get_app_root(app_root)
    if (root / ".git").exists():
        return "git"
    return "source_zip"


def _subprocess_kwargs() -> dict:
    kw: dict = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kw


def _run_git(
    args: Sequence[str],
    app_root: Path,
    timeout: float = 12.0,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", *args],
        cwd=str(app_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        **_subprocess_kwargs(),
    )


def _is_legacy_repo_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return any(frag in low for frag in _LEGACY_REPO_FRAGMENTS)


def _resolve_git_remote(app_root: Path) -> tuple[str, str]:
    """Return (remote_name_to_use, effective_url), upgrading legacy Oxideeee remote."""
    if not shutil.which("git"):
        return "origin", OFFICIAL_GIT_URL
    res = _run_git(["remote", "get-url", "origin"], app_root, timeout=5.0)
    if res.returncode != 0:
        return "origin", OFFICIAL_GIT_URL
    cur = (res.stdout or "").strip()
    if not cur or _is_legacy_repo_url(cur):
        return "origin", OFFICIAL_GIT_URL
    if "livedebug" in cur.lower() and GITHUB_OWNER.lower() in cur.lower():
        return "origin", cur
    return "origin", cur


def _fetch_text(url: str, timeout: float = 5.0) -> str:
    req = urllib.request.Request(url, headers=_HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _fetch_json(url: str, timeout: float = 5.0) -> dict:
    return json.loads(_fetch_text(url, timeout=timeout))


def _check_git_update(
    app_root: Path,
    current_version: str,
    timeout: float = 8.0,
) -> UpdateInfo:
    if not shutil.which("git"):
        return _check_github_api_update(
            install_mode="git",
            current_version=current_version,
            timeout=timeout,
        )

    head_res = _run_git(["rev-parse", "HEAD"], app_root, timeout=4.0)
    if head_res.returncode != 0:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            error=(head_res.stderr or head_res.stdout or "无法读取本地 Git HEAD").strip(),
        )
    local_sha = head_res.stdout.strip()
    local_short = local_sha[:7]

    _remote_name, remote_url = _resolve_git_remote(app_root)
    ls_res = _run_git(["ls-remote", "--heads", remote_url, "main"], app_root, timeout=timeout)
    if ls_res.returncode != 0 or not ls_res.stdout.strip():
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            current_commit=local_short,
            error=(ls_res.stderr or "无法连接远程仓库检查更新").strip(),
        )
    remote_sha = ls_res.stdout.strip().split()[0]
    remote_short = remote_sha[:7]
    if remote_sha == local_sha:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            latest_version=current_version,
            current_commit=local_short,
            latest_commit=remote_short,
            target_id=remote_short,
        )

    # Check if remote commit is already an ancestor of HEAD (local dev ahead of remote).
    anc = _run_git(["merge-base", "--is-ancestor", remote_sha, "HEAD"], app_root, timeout=4.0)
    if anc.returncode == 0:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            latest_version=current_version,
            current_commit=local_short,
            latest_commit=remote_short,
            target_id=remote_short,
        )

    # Fetch remote main object graph safely into FETCH_HEAD (does not modify local branches).
    fetch_res = _run_git(["fetch", "--quiet", remote_url, "main"], app_root, timeout=max(timeout, 12.0))
    if fetch_res.returncode != 0:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            current_commit=local_short,
            error=(fetch_res.stderr or "获取远程分支失败").strip(),
        )

    # Re-check whether remote is ancestor of local (local ahead).
    anc2 = _run_git(["merge-base", "--is-ancestor", remote_sha, "HEAD"], app_root, timeout=4.0)
    if anc2.returncode == 0:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            latest_version=current_version,
            current_commit=local_short,
            latest_commit=remote_short,
            target_id=remote_short,
        )

    cnt_res = _run_git(["rev-list", "--count", f"HEAD..{remote_sha}"], app_root, timeout=4.0)
    try:
        behind = int((cnt_res.stdout or "0").strip()) if cnt_res.returncode == 0 else 1
    except ValueError:
        behind = 1
    if behind <= 0:
        return UpdateInfo(
            has_update=False,
            install_mode="git",
            current_version=current_version,
            latest_version=current_version,
            current_commit=local_short,
            latest_commit=remote_short,
            target_id=remote_short,
        )

    remote_ver = ""
    show_init = _run_git(["show", f"{remote_sha}:live_debug/__init__.py"], app_root, timeout=4.0)
    if show_init.returncode == 0:
        remote_ver = parse_version_from_init_py(show_init.stdout)
    if not remote_ver:
        remote_ver = current_version

    log_res = _run_git(["log", "--pretty=format:%h %s", "-n", "8", f"HEAD..{remote_sha}"], app_root, timeout=4.0)
    changes = [ln.strip() for ln in (log_res.stdout or "").splitlines() if ln.strip()] if log_res.returncode == 0 else []
    target_id = f"{remote_ver}@{remote_short}" if remote_ver else remote_short
    summary = "\n".join(f"• {c}" for c in changes) if changes else f"检测到远程有 {behind} 个新提交 ({remote_short})"
    return UpdateInfo(
        has_update=True,
        install_mode="git",
        current_version=current_version,
        latest_version=remote_ver,
        current_commit=local_short,
        latest_commit=remote_short,
        target_id=target_id,
        release_notes=summary,
        download_url=OFFICIAL_REPO_WEB_URL,
        commits_behind=behind,
        changes=changes,
    )


def _check_github_api_update(
    install_mode: str,
    current_version: str,
    timeout: float = 5.0,
    fetch_json: Callable[[str, float], dict] = _fetch_json,
    fetch_text: Callable[[str, float], str] = _fetch_text,
) -> UpdateInfo:
    """Check raw __init__.py and GitHub Releases for non-git (ZIP / frozen exe) installs."""
    latest_ver = ""
    notes = ""
    dl_url = OFFICIAL_RELEASES_URL
    zip_url = MAIN_ZIP_URL
    errors: list[str] = []

    try:
        raw_text = fetch_text(RAW_INIT_URL, timeout)
        raw_ver = parse_version_from_init_py(raw_text)
        if raw_ver:
            latest_ver = raw_ver
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        errors.append(str(exc))

    try:
        rel = fetch_json(GITHUB_LATEST_RELEASE_API, timeout)
        tag = str(rel.get("tag_name") or rel.get("name") or "").strip().lstrip("vV")
        if tag and (not latest_ver or is_version_newer(tag, latest_ver)):
            latest_ver = tag
            notes = str(rel.get("body") or "").strip()
        elif tag and tag == latest_ver and not notes:
            notes = str(rel.get("body") or "").strip()
        if rel.get("html_url"):
            dl_url = str(rel["html_url"])
        if rel.get("zipball_url"):
            zip_url = str(rel["zipball_url"])
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        if not latest_ver:
            errors.append(str(exc))

    if not latest_ver:
        return UpdateInfo(
            has_update=False,
            install_mode=install_mode,
            current_version=current_version,
            error="; ".join(errors) or "无法获取最新版本信息",
        )

    newer = is_version_newer(latest_ver, current_version)
    if newer and not notes:
        try:
            c_info = fetch_json(GITHUB_MAIN_COMMIT_API, timeout)
            msg = str(((c_info.get("commit") or {}).get("message")) or "").strip()
            sha = str(c_info.get("sha") or "")[:7]
            if msg:
                notes = f"• {sha} {msg.splitlines()[0]}".strip()
        except Exception:  # noqa: BLE001
            pass

    return UpdateInfo(
        has_update=newer,
        install_mode=install_mode,
        current_version=current_version,
        latest_version=latest_ver,
        target_id=latest_ver,
        release_notes=notes or f"发现新版本 v{latest_ver}",
        download_url=dl_url,
        zip_url=zip_url,
        commits_behind=1 if newer else 0,
    )


def check_for_updates(
    app_root: Path | str | None = None,
    current_version: str = __version__,
    timeout: float = 8.0,
    frozen: bool | None = None,
) -> UpdateInfo:
    """Check upstream repository/release for updates safely without raising."""
    root = get_app_root(app_root)
    mode = detect_install_mode(root, frozen=frozen)
    try:
        if mode == "git":
            return _check_git_update(root, current_version=current_version, timeout=timeout)
        return _check_github_api_update(
            install_mode=mode,
            current_version=current_version,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        return UpdateInfo(
            has_update=False,
            install_mode=mode,
            current_version=current_version,
            error=str(exc),
        )


def _safe_extract_github_zip(raw_bytes: bytes, app_root: Path) -> int:
    """Extract a GitHub source archive over ``app_root`` safely, returning files written."""
    app_root_resolved = app_root.resolve()
    written = 0
    with tempfile.TemporaryDirectory(prefix="livedebug_upd_") as tmpdir:
        tmp_path = Path(tmpdir)
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = [m.filename for m in zf.infolist() if not m.is_dir()]
            if not names:
                raise RuntimeError("下载的更新包为空")
            # Strip GitHub's single top-level directory (e.g. LiveDebug-main/)
            first_seg = {n.split("/", 1)[0] for n in names if "/" in n}
            strip_prefix = (next(iter(first_seg)) + "/") if len(first_seg) == 1 else ""
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel_name = info.filename
                if strip_prefix and rel_name.startswith(strip_prefix):
                    rel_name = rel_name[len(strip_prefix):]
                rel_name = rel_name.lstrip("/\\")
                if not rel_name or rel_name.startswith(".git/"):
                    continue
                dest = (app_root_resolved / rel_name).resolve()
                if dest != app_root_resolved and app_root_resolved not in dest.parents:
                    raise RuntimeError(f"更新包包含非法路径: {info.filename}")
                stage_file = tmp_path / rel_name
                stage_file.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(stage_file, "wb") as dst:
                    shutil.copyfileobj(src, dst)

        for src_file in tmp_path.rglob("*"):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(tmp_path)
            dst_file = app_root_resolved / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            written += 1
    return written


def sync_installed_icons(app_root: Path) -> None:
    """Refresh installed OS desktop/icon caches when updating an existing installation."""
    root = Path(app_root).resolve()
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
        except Exception:  # noqa: BLE001
            pass
        ie4u = shutil.which("ie4uinit.exe")
        if ie4u:
            try:
                subprocess.run([ie4u, "-show"], timeout=5, **_subprocess_kwargs())
            except Exception:  # noqa: BLE001
                pass
        return

    data_dir = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    desktop_file = data_dir / "applications" / "live-debug.desktop"
    dst_png = data_dir / "icons" / "hicolor" / "256x256" / "apps" / "live-debug.png"
    dst_svg = data_dir / "icons" / "hicolor" / "scalable" / "apps" / "live-debug.svg"
    if not (desktop_file.exists() or dst_png.exists() or dst_svg.exists()):
        return

    src_png = root / "assets" / "icon.png"
    src_svg = root / "assets" / "icon.svg"
    updated = False
    if src_png.is_file() and (desktop_file.exists() or dst_png.exists()):
        dst_png.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_png, dst_png)
        os.chmod(dst_png, 0o644)
        updated = True
    if src_svg.is_file() and (desktop_file.exists() or dst_svg.exists()):
        dst_svg.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_svg, dst_svg)
        os.chmod(dst_svg, 0o644)
        updated = True

    if updated:
        gtk_cache = shutil.which("gtk-update-icon-cache")
        if gtk_cache:
            try:
                subprocess.run(
                    [gtk_cache, "-f", "-t", str(data_dir / "icons" / "hicolor")],
                    timeout=5,
                    **_subprocess_kwargs(),
                )
            except Exception:  # noqa: BLE001
                pass
        upd_db = shutil.which("update-desktop-database")
        if upd_db and (data_dir / "applications").is_dir():
            try:
                subprocess.run(
                    [upd_db, str(data_dir / "applications")],
                    timeout=5,
                    **_subprocess_kwargs(),
                )
            except Exception:  # noqa: BLE001
                pass


def apply_update(
    info: UpdateInfo,
    app_root: Path | str | None = None,
    timeout: float = 45.0,
) -> UpdateApplyResult:
    """Apply an available update via git fast-forward pull, ZIP overlay, or browser release."""
    root = get_app_root(app_root)
    mode = info.install_mode or detect_install_mode(root)

    if mode == "frozen":
        import webbrowser

        ok = webbrowser.open(info.download_url or OFFICIAL_RELEASES_URL)
        return UpdateApplyResult(
            success=ok,
            needs_restart=False,
            opened_browser=True,
            message=f"已在浏览器打开下载页面：{info.download_url or OFFICIAL_RELEASES_URL}",
            error="" if ok else "未能打开浏览器，请手动前往 GitHub Releases 下载最新版本。",
        )

    if mode == "git":
        if not shutil.which("git"):
            return UpdateApplyResult(success=False, error="系统未检测到 git 命令，请手动更新或使用浏览器下载。")
        remote_url_res = _run_git(["remote", "get-url", "origin"], root, timeout=5.0)
        if remote_url_res.returncode == 0 and _is_legacy_repo_url(remote_url_res.stdout):
            _run_git(["remote", "set-url", "origin", OFFICIAL_GIT_URL], root, timeout=5.0)
        pull_url = OFFICIAL_GIT_URL if (remote_url_res.returncode != 0 or _is_legacy_repo_url(remote_url_res.stdout)) else "origin"
        st_res = _run_git(["status", "--porcelain", "--untracked-files=no"], root, timeout=5.0)
        if st_res.returncode == 0 and st_res.stdout.strip():
            return UpdateApplyResult(
                success=False,
                error="当前工作区存在未提交的本地修改，为防止覆盖请先处理修改后再更新。",
            )
        pull_res = _run_git(["pull", "--ff-only", pull_url, "main"], root, timeout=timeout)
        if pull_res.returncode != 0:
            err = (pull_res.stderr or pull_res.stdout or "git pull 失败").strip()
            return UpdateApplyResult(success=False, error=f"Git 自动更新失败：\n{err}")
        sync_installed_icons(root)
        return UpdateApplyResult(
            success=True,
            needs_restart=True,
            message="已拉取最新代码（git pull --ff-only），重启后生效。",
        )

    # source_zip mode
    zip_url = info.zip_url or MAIN_ZIP_URL
    try:
        req = urllib.request.Request(zip_url, headers=_HTTP_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
        count = _safe_extract_github_zip(raw_bytes, root)
        sync_installed_icons(root)
        return UpdateApplyResult(
            success=True,
            needs_restart=True,
            message=f"已覆盖更新 {count} 个程序文件，重启后生效。",
        )
    except Exception as exc:  # noqa: BLE001
        return UpdateApplyResult(
            success=False,
            error=f"下载或写入更新文件失败：{exc}\n可前往 {info.download_url or OFFICIAL_REPO_WEB_URL} 手动下载新版压缩包。",
        )


def restart_application(argv: Sequence[str] | None = None, app_root: Path | str | None = None) -> None:
    """Spawn a clean restarted LiveDebug instance detached from the exiting process."""
    args = list(sys.argv[1:] if argv is None else argv)
    root = get_app_root(app_root)
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, *args]
    else:
        entry = root / "main.py"
        cmd = [sys.executable, str(entry), *args] if entry.is_file() else [sys.executable, "-m", "live_debug.app", *args]
    env = dict(os.environ)
    env.pop("LIVE_DEBUG_REEXEC", None)
    subprocess.Popen(cmd, cwd=str(root), env=env, **_subprocess_kwargs())
