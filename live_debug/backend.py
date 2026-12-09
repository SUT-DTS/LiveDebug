"""Memory backends: Mock (offline), J-Link SWD block-coalescing, and J-Link HSS."""

from __future__ import annotations

import ctypes
import math
import os
import random
import re
import string
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence

JLINK_DOWNLOAD_URL = "https://www.segger.com/downloads/jlink/"


def _windows_registry_jlink_dirs(winreg_mod=None) -> list[Path]:
    """Read SEGGER J-Link InstallPath locations from Windows Registry if present."""
    if winreg_mod is None:
        winreg_mod = sys.modules.get("winreg")
        if winreg_mod is None and (sys.platform.startswith("win") or os.name == "nt"):
            try:
                import winreg as winreg_mod  # type: ignore[import-not-found]
            except ImportError:
                return []
    if winreg_mod is None:
        return []

    dirs: list[Path] = []
    seen: set[str] = set()
    hives = [getattr(winreg_mod, "HKEY_LOCAL_MACHINE", None), getattr(winreg_mod, "HKEY_CURRENT_USER", None)]
    subkeys = (r"SOFTWARE\SEGGER\J-Link", r"SOFTWARE\WOW6432Node\SEGGER\J-Link")
    views = [0]
    for flag_name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        flag = getattr(winreg_mod, flag_name, 0)
        if flag:
            views.append(flag)
    key_read = getattr(winreg_mod, "KEY_READ", 0x20019)

    for hive in hives:
        if hive is None:
            continue
        for subkey in subkeys:
            for view in views:
                try:
                    with winreg_mod.OpenKey(hive, subkey, 0, key_read | view) as key:
                        val, _ = winreg_mod.QueryValueEx(key, "InstallPath")
                except OSError:
                    continue
                if isinstance(val, str) and val.strip():
                    norm = os.path.normcase(os.path.normpath(val.strip()))
                    if norm not in seen:
                        seen.add(norm)
                        dirs.append(Path(val.strip()))
    return dirs


def find_jlink_library_paths(
    platform_win: bool | None = None,
    ptr_bits: int | None = None,
    env: dict[str, str] | None = None,
    extra_dirs: Sequence[str | Path] | None = None,
    winreg_mod=None,
) -> tuple[list[str], list[str]]:
    """Discover native J-Link shared library paths sorted by priority.

    Returns ``(matching_paths, mismatched_arch_paths)``.
    """
    is_win = (sys.platform.startswith("win") or os.name == "nt") if platform_win is None else platform_win
    bits = (64 if sys.maxsize > 2**32 else 32) if ptr_bits is None else int(ptr_bits)
    env_map = os.environ if env is None else env

    matching: list[str] = []
    mismatched: list[str] = []
    seen_match: set[str] = set()
    seen_mismatch: set[str] = set()

    def _add_file(path: Path, is_mismatch: bool = False) -> None:
        if not path.is_file():
            return
        s = str(path)
        key = os.path.normcase(os.path.abspath(s))
        if is_mismatch:
            if key not in seen_mismatch:
                seen_mismatch.add(key)
                mismatched.append(s)
        elif key not in seen_match:
            seen_match.add(key)
            matching.append(s)

    if is_win:
        target_name = "JLink_x64.dll" if bits == 64 else "JLinkARM.dll"
        other_name = "JLinkARM.dll" if bits == 64 else "JLink_x64.dll"

        def _scan_dir(d: Path) -> None:
            _add_file(d / target_name, is_mismatch=False)
            _add_file(d / other_name, is_mismatch=True)

        env_lib = (env_map.get("JLINK_LIB_PATH") or "").strip()
        if env_lib:
            p = Path(env_lib)
            if p.is_file():
                low = p.name.lower()
                _add_file(p, is_mismatch=(low == other_name.lower()))
            elif p.is_dir():
                _scan_dir(p)

        cand_dirs: list[Path] = []
        if extra_dirs:
            cand_dirs.extend(Path(d) for d in extra_dirs)
        exe_dir = Path(sys.executable).resolve().parent if sys.executable else None
        if exe_dir is not None:
            cand_dirs.append(exe_dir)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand_dirs.append(Path(meipass))
        cand_dirs.append(Path(__file__).resolve().parent.parent)
        cand_dirs.extend(_windows_registry_jlink_dirs(winreg_mod=winreg_mod))

        for entry in (env_map.get("PATH") or "").split(os.pathsep):
            if entry.strip():
                cand_dirs.append(Path(entry.strip().strip('"')))

        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "LOCALAPPDATA"):
            base = (env_map.get(env_key) or "").strip()
            if base:
                bp = Path(base)
                cand_dirs.extend((bp / "SEGGER", bp / "Programs" / "SEGGER"))

        # Probe drive roots directly when running on Windows without overriding roots.
        if extra_dirs is None and sys.platform.startswith("win"):
            for drv in string.ascii_uppercase[2:]:
                root = Path(f"{drv}:\\")
                try:
                    if not root.is_dir():
                        continue
                except OSError:
                    continue
                for rel in ("SEGGER", r"Program Files\SEGGER", r"Program Files (x86)\SEGGER",
                            r"Tools\SEGGER", r"Tool\SEGGER"):
                    cand_dirs.append(root / rel)
                st_root = root / "ST"
                try:
                    if st_root.is_dir():
                        for ide_dir in st_root.glob("STM32CubeIDE*"):
                            plug_root = ide_dir / "STM32CubeIDE" / "plugins"
                            if plug_root.is_dir():
                                for tool in plug_root.glob(
                                    "com.st.stm32cube.ide.mcu.externaltools.jlink*/tools/bin"
                                ):
                                    cand_dirs.append(tool)
                except OSError:
                    pass

        for d in cand_dirs:
            try:
                if not d.is_dir():
                    continue
            except OSError:
                continue
            _scan_dir(d)
            try:
                subdirs = sorted(
                    (sub for sub in d.iterdir() if sub.is_dir() and sub.name.lower().startswith("jlink")),
                    key=lambda p: p.name.lower(),
                    reverse=True,
                )
                for sub in subdirs:
                    _scan_dir(sub)
            except OSError:
                continue
        return matching, mismatched

    # Linux / POSIX lookup
    env_lib = (env_map.get("JLINK_LIB_PATH") or "").strip()
    if env_lib:
        p = Path(env_lib)
        if p.is_file():
            _add_file(p)
        elif p.is_dir():
            for name in ("libjlinkarm.so", "libjlinkarm_x86.so", "libjlinkarm.dylib"):
                _add_file(p / name)
    for d in [*(Path(x) for x in (env_map.get("LD_LIBRARY_PATH") or "").split(os.pathsep) if x.strip()),
              Path("/opt/SEGGER"), Path("/usr/local/lib"), Path("/usr/lib")]:
        if not d.is_dir():
            continue
        if d.name == "SEGGER":
            for sub in sorted(d.glob("JLink*"), reverse=True):
                if sub.is_dir():
                    for cand in sorted(sub.glob("libjlinkarm*.so*")):
                        if bits == 64 and "_x86" in cand.name:
                            _add_file(cand, is_mismatch=True)
                        else:
                            _add_file(cand)
        else:
            for cand in sorted(d.glob("libjlinkarm*")):
                if cand.is_file():
                    _add_file(cand)
    return matching, mismatched


def _format_missing_jlink_error(
    exc: BaseException | None,
    mismatched_paths: Sequence[str],
    ptr_bits: int,
    platform_win: bool,
) -> str:
    """Format an actionable Chinese setup diagnostic when J-Link DLL/SO cannot be loaded."""
    if platform_win:
        want_dll = "JLink_x64.dll" if ptr_bits == 64 else "JLinkARM.dll"
        other_arch = "32 位" if ptr_bits == 64 else "64 位"
        lines = [
            f"未找到可用的 SEGGER J-Link 驱动库（当前为 {ptr_bits} 位 Python，需要 {want_dll}）。",
        ]
        if mismatched_paths:
            lines.append(
                f"检测到 {other_arch} J-Link 库 ({mismatched_paths[0]})，"
                f"与当前 {ptr_bits} 位运行环境架构不匹配。"
            )
        lines.extend([
            "解决方法：",
            f"1. 前往 {JLINK_DOWNLOAD_URL} 安装 Windows 版 SEGGER J-Link 软件包（请勾选 {ptr_bits} 位组件）；",
            f"2. 若已安装但安装在自定义目录，请将 {want_dll} 所在目录加入系统环境变量 PATH 或设置 JLINK_LIB_PATH。",
        ])
    else:
        lines = [
            "未找到可用的 SEGGER J-Link 驱动库（libjlinkarm.so）。",
            "解决方法：",
            f"1. 前往 {JLINK_DOWNLOAD_URL} 安装 Linux 版 SEGGER J-Link 软件包（默认安装至 /opt/SEGGER/JLink）；",
            "2. 或设置环境变量 JLINK_LIB_PATH 指向 libjlinkarm.so 文件路径。",
        ]
    if exc is not None:
        lines.append(f"原始错误: {exc}")
    return "\n".join(lines)


def _open_pylink_instance(pylink_mod):
    """Instantiate pylink.JLink, falling back across custom/registry library paths."""
    try:
        return pylink_mod.JLink()
    except (TypeError, OSError) as first_exc:
        last_exc: BaseException = first_exc

    is_win = sys.platform.startswith("win") or os.name == "nt"
    bits = 64 if sys.maxsize > 2**32 else 32
    matching, mismatched = find_jlink_library_paths(platform_win=is_win, ptr_bits=bits)
    if not matching:
        try:
            lib_cls = getattr(pylink_mod, "Library", None)
            if lib_cls is not None:
                if is_win:
                    matching.extend(lib_cls.find_library_windows())
                elif sys.platform.startswith("linux"):
                    matching.extend(lib_cls.find_library_linux())
        except Exception:  # noqa: BLE001
            pass

    for path in matching:
        try:
            if is_win and hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(str(Path(path).parent))
                except OSError:
                    pass
            lib = pylink_mod.Library(dllpath=path)
            return pylink_mod.JLink(lib=lib)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc

    raise RuntimeError(_format_missing_jlink_error(last_exc, mismatched, bits, is_win)) from last_exc

_FMT = {
    "u8": "B",
    "i8": "b",
    "u16": "H",
    "i16": "h",
    "u32": "I",
    "i32": "i",
    "u64": "Q",
    "i64": "q",
    "f32": "f",
    "f64": "d",
}
_SIZES = {
    "u8": 1,
    "i8": 1,
    "u16": 2,
    "i16": 2,
    "u32": 4,
    "i32": 4,
    "u64": 8,
    "i64": 8,
    "f32": 4,
    "f64": 8,
}


_UNSIGNED_DTYPE = {
    "u8": "u8", "i8": "u8",
    "u16": "u16", "i16": "u16",
    "u32": "u32", "i32": "u32",
    "u64": "u64", "i64": "u64",
}
_DTYPE_BITS = {"u8": 8, "i8": 8, "u16": 16, "i16": 16, "u32": 32, "i32": 32, "u64": 64, "i64": 64}
_DTYPE_RANGE = {
    "u8": (0, 0xFF),
    "i8": (-0x80, 0x7F),
    "u16": (0, 0xFFFF),
    "i16": (-0x8000, 0x7FFF),
    "u32": (0, 0xFFFF_FFFF),
    "i32": (-0x8000_0000, 0x7FFF_FFFF),
    "u64": (0, 0xFFFF_FFFF_FFFF_FFFF),
    "i64": (-0x8000_0000_0000_0000, 0x7FFF_FFFF_FFFF_FFFF),
}

DISPLAY_FORMATS: tuple[tuple[str, str], ...] = (
    ("auto", "自动 (默认)"),
    ("dec", "十进制 (Dec)"),
    ("hex", "十六进制 (Hex)"),
    ("bin", "二进制 (Bin)"),
    ("ascii", "ASCII 字符"),
    ("q15", "定点数 Q15 (÷2¹⁵)"),
    ("q24", "定点数 Q24 (÷2²⁴)"),
    ("q31", "定点数 Q31 (÷2³¹)"),
)


@dataclass
class Var:
    name: str
    addr: int
    size: int
    dtype: str = "f32"
    count: int = 1
    is_struct: bool = False
    layout: object | None = None  # TypeNode for expandable array/struct/ptr/enum
    is_ptr: bool = False
    ptr_root: int = 0
    deref_offsets: tuple[int, ...] = ()
    bit_offset: int | None = None
    bit_size: int = 0
    enum_map: dict[int, str] | None = None
    fmt: str = "auto"

    @property
    def is_dynamic_ptr(self) -> bool:
        return bool(self.deref_offsets)

    @property
    def elem_size(self) -> int:
        return _SIZES.get(self.dtype, 1)

    @property
    def total_bytes(self) -> int:
        if self.is_struct or self.dtype not in _SIZES:
            return self.size
        if self.bit_size > 0:
            return self.elem_size
        return self.elem_size * self.count


def q_format_bits(fmt: str | None) -> int | None:
    """Parse 'q15', 'Q24', 'q31' etc. into integer fractional bit count, else None."""
    s = (fmt or "").strip().lower()
    m = re.fullmatch(r"q(\d{1,2})", s)
    if not m:
        return None
    bits = int(m.group(1))
    return bits if 1 <= bits <= 62 else None


def var_display_scale(var: Var, fmt_override: str | None = None) -> float:
    """Return Y-axis scaling multiplier (1.0 normally, 2^-N for Q-format integer Vars)."""
    qb = q_format_bits(fmt_override if fmt_override is not None else var.fmt)
    if qb is not None and var.dtype in _DTYPE_BITS:
        return float(2.0 ** (-qb))
    return 1.0


def is_valid_pointer_addr(addr: int) -> bool:
    """Return True when pointer address targets valid non-null Flash/RAM (never peripherals)."""
    return (0x0000_0100 <= addr < 0x4000_0000) or (0x6000_0000 <= addr < 0xA000_0000)


def resolve_pointer_var_addr(
    var: Var,
    read_ptr_fn,
    ptr_cache: dict[int, int] | None = None,
    ptr_size: int = 4,
) -> int | None:
    """Chase pointer chain ``ptr_root -> deref_offsets`` safely, returning live target address or None."""
    if not var.deref_offsets:
        return var.addr
    cur = int(var.ptr_root)
    fmt = "<Q" if ptr_size == 8 else "<I"
    for off in var.deref_offsets:
        if not is_valid_pointer_addr(cur):
            return None
        target = ptr_cache.get(cur) if ptr_cache is not None else None
        if target is None:
            raw = read_ptr_fn(cur, ptr_size)
            if not raw or len(raw) < ptr_size:
                return None
            target = struct.unpack(fmt, raw[:ptr_size])[0]
            if ptr_cache is not None:
                ptr_cache[cur] = target
        if not is_valid_pointer_addr(target):
            return None
        cur = target + int(off)
    return cur if is_valid_pointer_addr(cur) else None


def pack_value(var: Var, values) -> bytes:
    """Pack a scalar or sequence of numbers into bytes."""
    if not isinstance(values, (list, tuple)):
        values = [values]
    fmt = "<" + _FMT[var.dtype] * len(values)
    return struct.pack(fmt, *values)


def unpack_value(var: Var, data: bytes) -> list:
    if var.bit_size > 0:
        if len(data) < var.elem_size:
            return []
        u_dtype = _UNSIGNED_DTYPE.get(var.dtype, "u32")
        raw_u = struct.unpack("<" + _FMT[u_dtype], data[: var.elem_size])[0]
        shift = int(var.bit_offset or 0)
        mask = (1 << var.bit_size) - 1
        val = (raw_u >> shift) & mask
        if var.dtype.startswith("i") and (val & (1 << (var.bit_size - 1))):
            val -= 1 << var.bit_size
        return [val]
    n = min(len(data) // var.elem_size, var.count)
    if n == 0:
        return []
    fmt = "<" + _FMT[var.dtype] * n
    return list(struct.unpack(fmt, data[: n * var.elem_size]))


def apply_bitfield_write(backend, target_addr: int, var: Var, value: int) -> bytes:
    """Read-modify-write a bitfield inside its container word without clobbering adjacent bits."""
    c_size = var.elem_size
    u_dtype = _UNSIGNED_DTYPE.get(var.dtype, "u32")
    u_fmt = "<" + _FMT[u_dtype]
    cur_raw = backend.read(target_addr, c_size)
    if len(cur_raw) < c_size:
        raise ValueError("读取位域所在存储单元失败")
    cur_u = struct.unpack(u_fmt, cur_raw[:c_size])[0]
    shift = int(var.bit_offset or 0)
    val_mask = (1 << var.bit_size) - 1
    new_u = (cur_u & ~(val_mask << shift)) | ((int(value) & val_mask) << shift)
    out_bytes = struct.pack(u_fmt, new_u)
    backend.write(target_addr, out_bytes)
    return out_bytes


def format_values(values, compact: bool = False, float_sig: int = 7) -> str:
    if not values:
        return ""
    sig = max(4, min(15, int(float_sig)))
    fmt = lambda v: f"{v:.{sig}g}" if isinstance(v, float) else str(v)  # noqa: E731
    if len(values) == 1:
        return fmt(values[0])
    if compact and len(values) > 3:
        # 监视表紧凑预览：前 3 个分量 + …（历史数据窗口/CSV 仍为全量）
        return "[" + ", ".join(fmt(v) for v in values[:3]) + ", …]"
    return "[" + ", ".join(fmt(v) for v in values) + "]"


def format_var_values(
    var: Var,
    values,
    raw: bytes = b"",
    fmt_override: str | None = None,
    compact: bool = False,
    float_sig: int = 7,
) -> str:
    """Format values according to Var metadata (pointer/enum/bitfield) and user display format."""
    if not values and not raw:
        return ""
    mode = (fmt_override or var.fmt or "auto").strip().lower()
    if mode == "auto":
        if var.is_ptr:
            mode = "hex"
        elif var.enum_map and values:
            def _fe(v) -> str:
                iv = int(v)
                ename = var.enum_map.get(iv) if var.enum_map else None
                return f"{ename} ({iv})" if ename else str(iv)
            if len(values) == 1:
                return _fe(values[0])
            shown = values[:3] if compact and len(values) > 3 else values
            suf = ", …]" if compact and len(values) > 3 else "]"
            return "[" + ", ".join(_fe(v) for v in shown) + suf

    if mode == "ascii":
        blob = raw
        if not blob and values and var.dtype in _FMT:
            try:
                blob = pack_value(var, values)
            except Exception:  # noqa: BLE001
                blob = b""
        chars = []
        for b in blob:
            if b == 0:
                break
            chars.append(chr(b) if 0x20 <= b <= 0x7E else ".")
        txt = "".join(chars)
        return f'"{txt}"'

    qb = q_format_bits(mode)
    if qb is not None and values and var.dtype in _DTYPE_BITS:
        scale = 2.0 ** (-qb)
        scaled = [float(v) * scale for v in values]
        return format_values(scaled, compact=compact, float_sig=max(float_sig, 7))

    if mode == "hex" and values:
        if var.is_ptr and len(values) == 1 and int(values[0]) == 0:
            return "NULL"
        bits = var.bit_size if var.bit_size > 0 else _DTYPE_BITS.get(var.dtype, var.elem_size * 8)
        hex_w = max(2, (bits + 3) // 4)
        mask = (1 << bits) - 1
        out_items = []
        for idx, v in enumerate(values[:3] if compact and len(values) > 3 else values):
            if isinstance(v, float) and var.dtype in ("f32", "f64"):
                chunk = raw[idx * var.elem_size : (idx + 1) * var.elem_size]
                if len(chunk) == var.elem_size:
                    u = struct.unpack("<" + _FMT["u32" if var.elem_size == 4 else "u64"], chunk)[0]
                    out_items.append(f"0x{u:0{var.elem_size * 2}X}")
                else:
                    out_items.append(str(v))
            else:
                out_items.append(f"0x{(int(v) & mask):0{hex_w}X}")
        if len(out_items) == 1 and len(values) == 1:
            return out_items[0]
        suf = ", …]" if compact and len(values) > 3 else "]"
        return "[" + ", ".join(out_items) + suf

    if mode == "bin" and values:
        bits = var.bit_size if var.bit_size > 0 else _DTYPE_BITS.get(var.dtype, var.elem_size * 8)
        mask = (1 << bits) - 1
        out_items = []
        for idx, v in enumerate(values[:3] if compact and len(values) > 3 else values):
            if isinstance(v, float) and var.dtype in ("f32", "f64"):
                chunk = raw[idx * var.elem_size : (idx + 1) * var.elem_size]
                if len(chunk) == var.elem_size:
                    u = struct.unpack("<" + _FMT["u32" if var.elem_size == 4 else "u64"], chunk)[0]
                    out_items.append(f"0b{u:0{var.elem_size * 8}b}")
                else:
                    out_items.append(str(v))
            else:
                bstr = f"{(int(v) & mask):0{bits}b}"
                if bits >= 8 and not compact:
                    bstr = "_".join(bstr[i : i + 4] for i in range(0, len(bstr), 4))
                out_items.append(f"0b{bstr}")
        if len(out_items) == 1 and len(values) == 1:
            return out_items[0]
        suf = ", …]" if compact and len(values) > 3 else "]"
        return "[" + ", ".join(out_items) + suf

    return format_values(values, compact=compact, float_sig=float_sig)


def _to_signed_dtype_int(val: int, dtype: str, bit_size: int = 0) -> int:
    bits = bit_size if bit_size > 0 else _DTYPE_BITS.get(dtype, 32)
    mask = (1 << bits) - 1
    u = val & mask
    if dtype.startswith("i") and (u & (1 << (bits - 1))):
        return u - (1 << bits)
    return u


def parse_formatted_value(var: Var, text: str, fmt_override: str | None = None) -> list:
    """Parse user-entered scalar/vector text (supports Dec, 0xHex, 0bBin, Enum names, ASCII, Q-format)."""
    raw_txt = (text or "").strip()
    if not raw_txt:
        raise ValueError("请输入有效数值")
    mode = (fmt_override or var.fmt or "auto").strip().lower()

    if mode == "ascii" or (
        (raw_txt.startswith('"') and raw_txt.endswith('"'))
        or (raw_txt.startswith("'") and raw_txt.endswith("'"))
    ):
        inner = raw_txt[1:-1] if len(raw_txt) >= 2 and raw_txt[0] == raw_txt[-1] and raw_txt[0] in ("'", '"') else raw_txt
        b = inner.encode("utf-8", errors="replace")
        if var.dtype == "u8" and var.count > 1:
            out = list(b[: var.count])
            out.extend([0] * (var.count - len(out)))
            return out
        sz = var.elem_size
        b_pad = b[:sz].ljust(sz, b"\x00")
        return [struct.unpack("<" + _FMT[var.dtype], b_pad)[0]]

    # Support enum display strings like "STATE_RUN (2)" or bare "STATE_RUN"
    if var.enum_map:
        rev = {name: val for val, name in var.enum_map.items()}
        m_ep = re.fullmatch(r"([A-Za-z_]\w*)\s*\(\s*([-+]?\d+)\s*\)", raw_txt)
        if m_ep and m_ep.group(1) in rev:
            return [rev[m_ep.group(1)]]
        if raw_txt in rev:
            return [rev[raw_txt]]

    parts = [p.strip() for p in raw_txt.strip("[]").replace(",", " ").split() if p.strip()]
    if var.count > 1 and len(parts) != var.count:
        raise ValueError(f"需 {var.count} 个值")
    if var.count == 1 and len(parts) != 1:
        raise ValueError("需 1 个值")

    qb = q_format_bits(mode)
    is_int = var.dtype in _DTYPE_BITS
    out: list = []
    for tok in parts:
        clean = tok.replace("_", "")
        low = clean.lower()
        if low == "null" and var.is_ptr:
            out.append(0)
            continue
        if low.startswith(("0x", "-0x", "+0x")):
            iv = int(clean, 16)
            if is_int:
                iv = _to_signed_dtype_int(iv, var.dtype, var.bit_size)
            elif var.dtype in ("f32", "f64"):
                sz = 4 if var.dtype == "f32" else 8
                packed = struct.pack("<" + ("I" if sz == 4 else "Q"), iv & ((1 << (sz * 8)) - 1))
                out.append(struct.unpack("<" + _FMT[var.dtype], packed)[0])
                continue
            out.append(iv)
            continue
        if low.startswith(("0b", "-0b", "+0b")):
            iv = int(clean, 2)
            if is_int:
                iv = _to_signed_dtype_int(iv, var.dtype, var.bit_size)
            out.append(iv)
            continue
        if qb is not None and is_int:
            iv = int(round(float(clean) * (1 << qb)))
            if var.bit_size > 0:
                if var.dtype.startswith("i"):
                    lo = -(1 << (var.bit_size - 1))
                    hi = (1 << (var.bit_size - 1)) - 1
                else:
                    lo, hi = 0, (1 << var.bit_size) - 1
            else:
                lo, hi = _DTYPE_RANGE[var.dtype]
            out.append(max(lo, min(hi, iv)))
            continue
        if is_int:
            if var.enum_map and tok in {name: val for val, name in var.enum_map.items()}:
                out.append({name: val for val, name in var.enum_map.items()}[tok])
            else:
                iv = int(round(float(clean)))
                out.append(iv)
        else:
            out.append(float(clean))
    return out


@dataclass
class ReadRegion:
    """Coalesced contiguous memory block read covering one or more variables."""

    addr: int
    size: int
    slices: list[tuple[Var, int]] = field(default_factory=list)


def _is_side_effect_free_mem(addr: int, size: int) -> bool:
    """Return True when bridging small gaps inside [addr, addr + size) cannot trigger MMIO side effects."""
    end = addr + max(0, size)
    # ARM Cortex-M Flash/ITCM/DTCM/CCM (0x0000_0000..0x1FFF_FFFF) & SRAM (0x2000_0000..0x3FFF_FFFF)
    # and external RAM (0x6000_0000..0x9FFF_FFFF) have side-effect-free reads.
    # Peripheral (0x4000_0000..0x5FFF_FFFF) & System/PPB (0xE000_0000..0xFFFF_FFFF) must NEVER bridge gaps.
    return (0 <= addr and end <= 0x4000_0000) or (0x6000_0000 <= addr and end <= 0xA000_0000)


def coalesce_read_regions(
    vars_list: Sequence[Var],
    max_gap: int = 32,
    max_block_bytes: int = 1024,
) -> list[ReadRegion]:
    """Merge nearby/overlapping Var reads into contiguous ReadRegions.

    Zero-gap (overlapping or strictly adjacent) ranges merge everywhere; small nonzero gaps
    only merge inside side-effect-free RAM/Flash within the same 4 KiB page.
    """
    valid = [v for v in vars_list if v.total_bytes > 0]
    if not valid:
        return []
    ordered = sorted(valid, key=lambda v: (v.addr, -v.total_bytes))
    regions: list[ReadRegion] = []
    cur = ReadRegion(addr=ordered[0].addr, size=ordered[0].total_bytes, slices=[(ordered[0], 0)])

    for var in ordered[1:]:
        cur_end = cur.addr + cur.size
        v_end = var.addr + var.total_bytes
        gap = var.addr - cur_end
        new_end = max(cur_end, v_end)
        new_size = new_end - cur.addr

        can_merge = False
        if new_size <= max_block_bytes:
            if gap <= 0:
                can_merge = True
            elif (
                gap <= max_gap
                and _is_side_effect_free_mem(cur.addr, new_size)
                and ((cur_end - 1) >> 12) == ((v_end - 1) >> 12)
            ):
                can_merge = True

        if can_merge:
            cur.size = new_size
            cur.slices.append((var, var.addr - cur.addr))
        else:
            regions.append(cur)
            cur = ReadRegion(addr=var.addr, size=var.total_bytes, slices=[(var, 0)])

    regions.append(cur)
    return regions


JLINK_HSS_FLAG_TIMESTAMP_US = 1


class _HssMemBlockDesc(ctypes.Structure):
    """Official SEGGER 16-byte JLINK_HSS_MEM_BLOCK_DESC layout."""

    _fields_ = [
        ("Addr", ctypes.c_uint32),
        ("NumBytes", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("Dummy", ctypes.c_uint32),
    ]


class _HssCaps(ctypes.Structure):
    """Official SEGGER 32-byte JLINK_HSS_CAPS layout."""

    _fields_ = [
        ("MaxBlocks", ctypes.c_uint32),
        ("MaxFreq", ctypes.c_uint32),
        ("Caps", ctypes.c_uint32),
        ("aDummy", ctypes.c_uint32 * 5),
    ]


def _hss_error_text(rc: int) -> str:
    return {
        -1: "J-Link HSS 未知错误",
        -2: "J-Link 探针侧缓冲分配失败",
        -3: "观测内存块数量超过探针 HSS 上限",
        -4: "当前探针或目标不支持 HSS 模式",
    }.get(int(rc), f"JLINK_HSS 返回错误码 {rc}")


class Backend(Protocol):
    def connect(self, mode: str = "attach") -> bool: ...
    def disconnect(self) -> None: ...
    def read(self, addr: int, size: int) -> bytes: ...
    def write(self, addr: int, data: bytes) -> None: ...
    def tick(self) -> None: ...
    def halt_core(self) -> tuple[bool, str]: ...
    def resume_core(self) -> bool: ...
    def reset_core(self, halt: bool = False) -> tuple[bool, str]: ...
    def is_halted(self) -> bool: ...
    def read_fault_context(self, scenario: str = "") -> dict: ...
    @property
    def connected(self) -> bool: ...


_SCB_BASE = 0xE000_ED00
_SCB_REG_OFFSETS: tuple[tuple[str, int], ...] = (
    ("CPUID", 0x00),
    ("ICSR", 0x04),
    ("VTOR", 0x08),
    ("SHCSR", 0x24),
    ("CFSR", 0x28),
    ("HFSR", 0x2C),
    ("DFSR", 0x30),
    ("MMFAR", 0x34),
    ("BFAR", 0x38),
    ("AFSR", 0x3C),
)

_CORTEX_M_REG_ALIASES: dict[str, str] = {
    **{f"r{i}": f"R{i}" for i in range(13)},
    "r13": "SP",
    "sp": "SP",
    "r13sp": "SP",
    "r14": "LR",
    "lr": "LR",
    "r14lr": "LR",
    "r15": "PC",
    "pc": "PC",
    "r15pc": "PC",
    "xpsr": "xPSR",
    "psr": "xPSR",
    "cpsr": "xPSR",
    "msp": "MSP",
    "r13msp": "MSP",
    "mspns": "MSP",
    "psp": "PSP",
    "r13psp": "PSP",
    "pspns": "PSP",
    "control": "CONTROL",
    "primask": "PRIMASK",
    "faultmask": "FAULTMASK",
    "basepri": "BASEPRI",
}


def _select_exception_stack(core_regs: dict[str, int], scb_regs: dict[str, int]) -> tuple[str, int | None, bool]:
    """Determine which Cortex-M stack holds the pre-exception frame and FPU frame flag."""
    lr = int(core_regs.get("LR", 0)) & 0xFFFFFFFF
    ipsr = (int(scb_regs.get("ICSR", 0)) or int(core_regs.get("xPSR", 0))) & 0x1FF
    is_exc_return = (lr & 0xFFFF_FF00) == 0xFFFF_FF00
    if ipsr != 0 or is_exc_return:
        src = "PSP" if (lr & 0x4) else "MSP"
        fpu_ext = is_exc_return and ((lr & 0x10) == 0)
        sp_val = core_regs.get(src)
        if sp_val is None:
            sp_val = core_regs.get("SP")
        return src, (int(sp_val) & 0xFFFFFFFF if sp_val is not None else None), fpu_ext
    ctrl = int(core_regs.get("CONTROL", 0))
    src = "PSP" if (ctrl & 0x2) else "MSP"
    sp_val = core_regs.get(src)
    if sp_val is None:
        sp_val = core_regs.get("SP")
    return src, (int(sp_val) & 0xFFFFFFFF if sp_val is not None else None), False


def _assemble_fault_context(
    *,
    target_mode: str,
    was_halted: bool,
    now_halted: bool,
    auto_resumed: bool,
    core_regs: dict[str, int],
    read_mem_fn,
) -> dict:
    """Read Cortex-M SCB fault registers and stacked exception frame via ``read_mem_fn``."""
    read_errors: list[str] = []
    scb_regs: dict[str, int] = {}
    try:
        scb_raw = read_mem_fn(_SCB_BASE, 64)
        if len(scb_raw) >= 64:
            words = struct.unpack("<16I", scb_raw[:64])
            for name, off in _SCB_REG_OFFSETS:
                scb_regs[name] = int(words[off // 4])
    except Exception as exc:  # noqa: BLE001
        read_errors.append(f"SCB 读取失败: {exc}")

    if not scb_regs:
        for name, off in _SCB_REG_OFFSETS:
            try:
                raw_w = read_mem_fn(_SCB_BASE + off, 4)
                if len(raw_w) >= 4:
                    scb_regs[name] = int(struct.unpack("<I", raw_w[:4])[0])
            except Exception:  # noqa: BLE001
                pass

    stack_src, stack_addr, fpu_ext = _select_exception_stack(core_regs, scb_regs)
    stacked_words: list[int] = []
    stack_tail_words: list[int] = []
    stack_align_padded = False

    if stack_addr is not None and stack_addr >= 0x1000:
        # Read 8-word hardware exception frame plus up to 128 bytes of stack tail for backtrace hints
        frame_bytes = b""
        for want_sz in (160, 32):
            try:
                got = read_mem_fn(stack_addr, want_sz)
                if len(got) >= 32:
                    frame_bytes = got
                    break
            except Exception as exc:  # noqa: BLE001
                if want_sz == 32:
                    read_errors.append(f"异常栈读取失败 (0x{stack_addr:08X}): {exc}")
        if len(frame_bytes) >= 32:
            stacked_words = list(struct.unpack("<8I", frame_bytes[:32]))
            stack_align_padded = bool((stacked_words[7] >> 9) & 1)
            extra = frame_bytes[32:]
            n_tail = len(extra) // 4
            if n_tail > 0:
                stack_tail_words = list(struct.unpack(f"<{n_tail}I", extra[: n_tail * 4]))

    return {
        "target_mode": target_mode,
        "was_halted": bool(was_halted),
        "now_halted": bool(now_halted),
        "auto_resumed": bool(auto_resumed),
        "core_regs": {k: int(v) & 0xFFFFFFFF for k, v in core_regs.items()},
        "scb_regs": {k: int(v) & 0xFFFFFFFF for k, v in scb_regs.items()},
        "stack_source": stack_src,
        "stack_addr": stack_addr,
        "fpu_extended_frame": bool(fpu_ext),
        "stack_align_padded": bool(stack_align_padded),
        "stacked_words": stacked_words,
        "stack_tail_words": stack_tail_words,
        "read_errors": read_errors,
    }


class MockBackend:
    """Offline backend with a rotating quaternion and moving joints.

    Useful for developing the GUI without hardware.  Symbol addresses are
    fabricated small integers; symbols are registered via ``add_symbol``.
    """

    _RTT_CB_ADDR = 0x2000_5000
    _RTT_NAME_TERM_ADDR = 0x2000_5080
    _RTT_NAME_WAVE_ADDR = 0x2000_5090
    _RTT_UP0_BUF_ADDR = 0x2000_5200
    _RTT_UP0_SIZE = 2048
    _RTT_UP1_BUF_ADDR = 0x2000_5A00
    _RTT_UP1_SIZE = 2048
    _RTT_DOWN0_BUF_ADDR = 0x2000_6200
    _RTT_DOWN0_SIZE = 512

    def __init__(self) -> None:
        self._mem: dict[int, bytearray] = {}
        self._vars: dict[str, Var] = {}
        self._t0 = time.monotonic()
        self._connected = False
        self._halted = False
        self._halt_t: float | None = None
        self._fault_kind: str = "healthy"
        self._mock_core_regs: dict[str, int] = {}
        self._rtt_t0 = self._t0
        self._rtt_log_seq = 0
        self._rtt_next_log_t = 0.0
        self._rtt_next_wave_t = 0.0
        self._rtt_rx_frag = ""
        self._pumping_rtt = False
        self._seed_symbols()

    def _seed_symbols(self) -> None:
        specs = [
            ("imu_quat", "f32", 4),
            ("joint_q", "f32", 6),
            ("joint_dq", "f32", 6),
            ("target_pos", "f32", 3),
            ("counter", "u32", 1),
            ("kp_pos", "f32", 1),
            ("euler_xyz", "f32", 3),
            ("rpy_x", "f32", 1),
            ("rpy_y", "f32", 1),
            ("rpy_z", "f32", 1),
            ("pos_x", "f32", 1),
            ("pos_y", "f32", 1),
            ("pos_z", "f32", 1),
        ]
        for i, (name, dtype, count) in enumerate(specs):
            self.add_symbol(name, 0x2000_0000 + i * 64, dtype, count)
        extra_wave_specs = [
            "sin_5hz",
            "sin_15hz",
            "cos_15hz",
            "sin_40hz",
            "mix_dual",
            "mix_triple",
            "am_mod",
            "square_wave",
            "triangle_wave",
            "sawtooth_wave",
            "pwm_pulse",
            "step_damped",
            "white_noise",
        ]
        for k, nm in enumerate(extra_wave_specs):
            self.add_symbol(nm, 0x2000_0440 + k * 64, "f32", 1)
        # a mock struct + nested array so tree expansion can be demoed offline
        self._seed_demo_struct()

    def _seed_demo_struct(self) -> None:
        from .elfsyms import TypeNode

        f32 = TypeNode("base", "float", 4, dtype="f32")
        u8 = TypeNode("base", "unsigned char", 1, dtype="u8")
        vec3 = TypeNode("array", "float[3]", 12, elem=f32, count=3)
        pid = TypeNode(
            "struct", "demo_pid", 32,
            members=[("Kp", 0, f32), ("Ki", 4, f32), ("Kd", 8, f32),
                     ("err", 12, f32), ("mode", 16, u8), ("out", 20, vec3)],
        )
        var = Var("demo_pid", 0x2000_03C0, 32, "struct", 1, is_struct=True, layout=pid)
        self._vars[var.name] = var
        self._mem[var.addr] = bytearray(var.size)
        self.write(var.addr, pack_value(Var("_", var.addr, 4, "f32", 1), [1.2]))
        self.write(var.addr + 4, pack_value(Var("_", var.addr + 4, 4, "f32", 1), [0.5]))
        self.write(var.addr + 8, pack_value(Var("_", var.addr + 8, 4, "f32", 1), [0.1]))
        self.write(var.addr + 12, pack_value(Var("_", var.addr + 12, 4, "f32", 1), [0.7]))
        self.write(var.addr + 16, pack_value(Var("_", var.addr + 16, 1, "u8", 1), [2]))
        self.write(var.addr + 20, pack_value(Var("_", var.addr + 20, 4, "f32", 3), [0.3, -0.2, 0.4]))

        # Pointer chasing / Enum / Bitfield / Q15 offline demo symbols
        ptr_node = TypeNode("ptr", "demo_pid*", 4, dtype="u32", elem=pid)
        pvar = Var("demo_ptr", 0x2000_0800, 4, "u32", 1, is_ptr=True, layout=ptr_node)
        self._vars[pvar.name] = pvar
        self._mem[pvar.addr] = bytearray(pack_value(pvar, [var.addr]))

        enum_map = {0: "STATE_IDLE", 1: "STATE_ARMED", 2: "STATE_RUN", 3: "STATE_FAULT"}
        enode = TypeNode("enum", "MotorState_e", 1, dtype="u8", enum_map=enum_map)
        svar = Var("demo_state", 0x2000_0840, 1, "u8", 1, layout=enode, enum_map=enum_map)
        self._vars[svar.name] = svar
        self._mem[svar.addr] = bytearray(pack_value(svar, [2]))

        bf_en = TypeNode("base", "u32:1", 4, dtype="u32", bit_offset=0, bit_size=1)
        bf_mode = TypeNode("enum", "MotorState_e:3", 4, dtype="u32", enum_map=enum_map, bit_offset=1, bit_size=3)
        bf_trim = TypeNode("base", "i32:4", 4, dtype="i32", bit_offset=4, bit_size=4)
        fnode = TypeNode("struct", "DemoFlags", 4, members=[("enable", 0, bf_en), ("mode", 0, bf_mode), ("trim", 0, bf_trim)])
        fvar = Var("demo_flags", 0x2000_0880, 4, "u8", 4, is_struct=True, layout=fnode)
        self._vars[fvar.name] = fvar
        # enable=1, mode=2 (STATE_RUN << 1 = 4), trim=-3 ((0xD) << 4 = 0xD0) -> 0xD5
        self._mem[fvar.addr] = bytearray(struct.pack("<I", 0xD5))

        qvar = Var("demo_q15", 0x2000_08C0, 2, "i16", 1, fmt="q15")
        self._vars[qvar.name] = qvar
        self._mem[qvar.addr] = bytearray(pack_value(qvar, [16384]))
        self._seed_demo_peripherals()

    def _seed_demo_peripherals(self) -> None:
        """Seed STM32F4-style MMIO registers matching ``svd.build_mock_svd_device()``."""
        regs = {
            # RCC
            0x4002_3800: 0x0303_7583,
            0x4002_3808: 0x0000_940A,
            0x4002_3830: 0x0020_0001,
            # GPIOA
            0x4002_0000: 0xA800_0005,
            0x4002_0010: 0x0000_0001,
            0x4002_0014: 0x0000_0001,
            # TIM1
            0x4001_0000: 0x0001,
            0x4001_0024: 0x0000,
            0x4001_0028: 0x00A7,
            0x4001_002C: 0x03E7,
            0x4001_0034: 0x01F4,
            0x4001_0038: 0x00FA,
            # USART1
            0x4001_1000: 0x00C0,
            0x4001_1004: 0x0041,
            0x4001_1008: 0x02D9,
        }
        for addr, val in regs.items():
            self._mem[addr] = bytearray(struct.pack("<I", val))
        self._seed_mock_rtt()

    def _seed_mock_rtt(self) -> None:
        """Seed a realistic 32-bit _SEGGER_RTT control block + Up0/Up1/Down0 ring buffers."""
        cb_buf = bytearray(96)
        struct.pack_into("<16sII", cb_buf, 0, b"SEGGER RTT", 2, 1)
        # Up#0: Terminal (2048 B)
        struct.pack_into(
            "<6I",
            cb_buf,
            24,
            self._RTT_NAME_TERM_ADDR,
            self._RTT_UP0_BUF_ADDR,
            self._RTT_UP0_SIZE,
            0,
            0,
            0,
        )
        # Up#1: WaveStream (2048 B)
        struct.pack_into(
            "<6I",
            cb_buf,
            48,
            self._RTT_NAME_WAVE_ADDR,
            self._RTT_UP1_BUF_ADDR,
            self._RTT_UP1_SIZE,
            0,
            0,
            0,
        )
        # Down#0: Terminal (512 B)
        struct.pack_into(
            "<6I",
            cb_buf,
            72,
            self._RTT_NAME_TERM_ADDR,
            self._RTT_DOWN0_BUF_ADDR,
            self._RTT_DOWN0_SIZE,
            0,
            0,
            0,
        )
        self._mem[self._RTT_CB_ADDR] = cb_buf
        self._mem[self._RTT_NAME_TERM_ADDR] = bytearray(b"Terminal\x00")
        self._mem[self._RTT_NAME_WAVE_ADDR] = bytearray(b"WaveStream\x00")
        self._mem[self._RTT_UP0_BUF_ADDR] = bytearray(self._RTT_UP0_SIZE)
        self._mem[self._RTT_UP1_BUF_ADDR] = bytearray(self._RTT_UP1_SIZE)
        self._mem[self._RTT_DOWN0_BUF_ADDR] = bytearray(self._RTT_DOWN0_SIZE)
        self._vars["_SEGGER_RTT"] = Var("_SEGGER_RTT", self._RTT_CB_ADDR, 96, "u8", 96)
        self._rtt_t0 = time.monotonic()
        self._rtt_log_seq = 0
        self._rtt_next_log_t = 0.0
        self._rtt_next_wave_t = 0.0
        self._rtt_rx_frag = ""

    def _rtt_push_up(self, up_idx: int, data: bytes) -> int:
        """Write target -> host bytes into simulated SEGGER RTT Up ring buffer ``up_idx``."""
        if not data or up_idx not in (0, 1):
            return 0
        cb = self._mem.get(self._RTT_CB_ADDR)
        if cb is None or len(cb) < 72:
            return 0
        desc_off = 24 + up_idx * 24
        _, p_buf, sz, wr_off, rd_off, _ = struct.unpack_from("<6I", cb, desc_off)
        ring = self._mem.get(p_buf)
        if ring is None or sz < 2 or wr_off >= sz or rd_off >= sz:
            return 0
        free = (sz - wr_off + rd_off - 1) if wr_off >= rd_off else (rd_off - wr_off - 1)
        if free < len(data):
            return 0
        n = len(data)
        if wr_off + n <= sz:
            ring[wr_off : wr_off + n] = data
        else:
            first_n = sz - wr_off
            ring[wr_off:sz] = data[:first_n]
            ring[0 : n - first_n] = data[first_n:]
        struct.pack_into("<I", cb, desc_off + 12, (wr_off + n) % sz)
        return n

    def _consume_mock_rtt_down(self) -> None:
        """Read complete newline-terminated host -> target commands from Down#0 ring."""
        cb = self._mem.get(self._RTT_CB_ADDR)
        if cb is None or len(cb) < 96:
            return
        desc_off = 72
        _, p_buf, sz, wr_off, rd_off, _ = struct.unpack_from("<6I", cb, desc_off)
        ring = self._mem.get(p_buf)
        if ring is None or sz < 2 or wr_off >= sz or rd_off >= sz or wr_off == rd_off:
            return
        if wr_off > rd_off:
            raw = bytes(ring[rd_off:wr_off])
        else:
            raw = bytes(ring[rd_off:sz] + ring[0:wr_off])
        last_cr = raw.rfind(b"\r")
        last_lf = raw.rfind(b"\n")
        cut = max(last_cr, last_lf)
        if cut < 0:
            return
        consumed = cut + 1
        new_rd = (rd_off + consumed) % sz
        struct.pack_into("<I", cb, desc_off + 16, new_rd)
        text = self._rtt_rx_frag + raw[:consumed].decode("utf-8", errors="replace")
        self._rtt_rx_frag = ""
        norm = text.replace("\r\n", "\n").replace("\r", "\n")
        for line in norm.split("\n"):
            cmd = line.strip()
            if not cmd:
                continue
            low = cmd.lower()
            if low == "help":
                reply = "\x1b[36m[CMD]\x1b[0m 可用命令: help, ping, status, ver\r\n"
            elif low == "ping":
                reply = "\x1b[32m[CMD]\x1b[0m PONG\r\n"
            elif low == "status":
                dt = max(0.0, time.monotonic() - self._t0)
                reply = (
                    f"\x1b[34m[STAT]\x1b[0m t={dt:.2f}s fault={self._fault_kind} "
                    f"halted={int(self._halted)}\r\n"
                )
            elif low == "ver":
                reply = "\x1b[36m[SYS]\x1b[0m MockMCU STM32F407 + SEGGER RTT v7.94\r\n"
            else:
                reply = f"\x1b[94m> {cmd}\x1b[0m OK\r\n"
            self._rtt_push_up(0, reply.encode("utf-8"))

    def _pump_mock_rtt(self) -> None:
        if self._pumping_rtt or not self._connected or self._halted:
            return
        self._pumping_rtt = True
        try:
            now = time.monotonic()
            dt = max(0.0, now - self._rtt_t0)
            if dt >= self._rtt_next_log_t:
                seq = self._rtt_log_seq
                self._rtt_log_seq += 1
                if seq == 0:
                    msg = (
                        "\x1b[36;1m[RTT]\x1b[0m SEGGER RTT ControlBlock @ 0x20005000 "
                        "(Up0=Terminal, Up1=JustFloat 3ch)\r\n"
                    )
                else:
                    mode = seq % 4
                    if mode == 0:
                        msg = (
                            f"\x1b[32m[INFO]\x1b[0m #{seq:04d} t={dt:7.2f}s "
                            f"loop=10.0kHz vbus=24.1V\r\n"
                        )
                    elif mode == 1:
                        id_val = 0.12 * math.sin(2.0 * math.pi * 1.2 * dt)
                        iq_val = 2.40 + 0.35 * math.cos(2.0 * math.pi * 2.5 * dt)
                        msg = f"\x1b[36m[FOC]\x1b[0m Id={id_val:+.3f}A Iq={iq_val:+.3f}A spd=1500rpm\r\n"
                    elif mode == 2:
                        msg = f"\x1b[90m[DBG]\x1b[0m DMA rx=2048B cpu={18 + (seq % 7)}% temp={41.2 + 0.1 * (seq % 5):.1f}C\r\n"
                    else:
                        msg = f"\x1b[33m[WARN]\x1b[0m jitter={(seq % 5) * 3 + 2}us (within budget)\r\n"
                self._rtt_push_up(0, msg.encode("utf-8"))
                self._rtt_next_log_t = dt + 0.38

            # Generate 100 Hz 3-channel JustFloat binary telemetry frames on Up#1
            if dt - self._rtt_next_wave_t > 0.12:
                self._rtt_next_wave_t = dt - 0.12
            sent = 0
            tau = 2.0 * math.pi
            while dt >= self._rtt_next_wave_t and sent < 16:
                ts = self._rtt_next_wave_t
                v0 = math.sin(tau * 4.0 * ts)
                v1 = 0.75 * math.cos(tau * 8.0 * ts)
                v2 = 1.0 if ((ts * 2.0) % 1.0) < 0.5 else -1.0
                pkt = struct.pack("<3f4s", v0, v1, v2, b"\x00\x00\x80\x7f")
                if self._rtt_push_up(1, pkt) == 0:
                    self._rtt_next_wave_t = dt + 0.01
                    break
                self._rtt_next_wave_t += 0.01
                sent += 1
        finally:
            self._pumping_rtt = False

    def add_symbol(self, name: str, addr: int, dtype: str, count: int) -> None:
        var = Var(name, addr, count * _SIZES[dtype], dtype, count)
        self._vars[name] = var
        self._mem[addr] = bytearray(var.total_bytes)

    @property
    def symbols(self) -> dict[str, Var]:
        return self._vars

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def probe_info(self) -> str:
        return "内置仿真"

    @property
    def probe_tag(self) -> str:
        return "Mock"

    def connect(self, mode: str = "attach") -> bool:
        self._connected = True
        self._halted = False
        self._halt_t = None
        self._t0 = time.monotonic()
        self._seed_mock_rtt()
        self.trigger_mock_fault("healthy")
        return True

    def disconnect(self) -> None:
        self._connected = False
        self._halted = False
        self._halt_t = None

    def reset_clock(self) -> None:
        self._t0 = time.monotonic()
        self._halted = False
        self._halt_t = None

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        if not self._connected:
            raise RuntimeError("Mock 未连接")
        self.reset_clock()
        self.trigger_mock_fault("healthy")
        if halt:
            self._halt_t = 0.0
            self._halted = True
            pc = int(self._mock_core_regs.get("PC", 0x0800_0180))
            return True, f"PC=0x{pc:08X}"
        return True, ""

    def trigger_mock_fault(
        self,
        kind: str = "bfsr_preciserr",
        *,
        stacked_pc: int | None = None,
        stacked_lr: int | None = None,
        fault_addr: int | None = None,
    ) -> None:
        """Populate Cortex-M SCB/core registers & SRAM stack frame for offline Fault diagnosis."""
        k = (kind or "healthy").strip().lower()
        self._fault_kind = k
        psp_addr = 0x2000_3F00
        msp_addr = 0x2000_7F20
        base_core = {
            "R0": 0x0000_0000,
            "R1": 0x2000_0040,
            "R2": 0x0000_0064,
            "R3": 0x0000_0001,
            "R12": 0x1234_5678,
            "SP": msp_addr,
            "MSP": msp_addr,
            "PSP": psp_addr,
            "LR": 0x0800_0511,
            "PC": 0x0800_0624,
            "xPSR": 0x6100_0000,
            "CONTROL": 0x0000_0002,
            "PRIMASK": 0x0000_0000,
        }
        cfsr = 0
        hfsr = 0
        shcsr = 0x0007_0000
        mmfar = 0
        bfar = 0
        stack_target = psp_addr
        exc_lr = 0xFFFFFFFD  # Thread PSP, basic frame
        ipsr = 3  # HardFault
        def_pc = 0x0800_1244 if stacked_pc is None else (int(stacked_pc) & 0xFFFFFFFF)
        def_lr = 0x0800_0E89 if stacked_lr is None else ((int(stacked_lr) & 0xFFFFFFFF) | 1)

        if k == "healthy":
            ipsr = 0
            exc_lr = 0x0800_0511
            base_core["PC"] = 0x0800_0624
            base_core["LR"] = exc_lr
            base_core["xPSR"] = 0x6100_0000
            scb_vals = {
                0x00: 0x410F_C241,  # Cortex-M4 r0p1
                0x04: 0x0000_0000,
                0x08: 0x0800_0000,
                0x24: shcsr,
                0x28: 0,
                0x2C: 0,
                0x30: 0,
                0x34: 0,
                0x38: 0,
                0x3C: 0,
            }
            for off, val in scb_vals.items():
                self._mem[_SCB_BASE + off] = bytearray(struct.pack("<I", val))
            self._mem[msp_addr] = bytearray(struct.pack("<8I", 0, 1, 2, 3, 4, 0x0800_0401, 0x0800_0624, 0x6100_0000))
            self._mem[psp_addr] = bytearray(struct.pack("<8I", 0, 1, 2, 3, 4, 0x0800_0401, 0x0800_0624, 0x6100_0000))
            self._mock_core_regs = base_core
            return

        if k == "bfsr_preciserr":
            # Precise BusFault forced to HardFault (e.g. unclocked USART/RCC or bad pointer)
            hfsr = 1 << 30
            cfsr = (1 << 9) | (1 << 15)  # PRECISERR | BFARVALID
            bfar = 0x4002_3800 if fault_addr is None else (int(fault_addr) & 0xFFFFFFFF)
            base_core["R1"] = bfar
        elif k == "ufsr_divzero":
            hfsr = 1 << 30
            cfsr = 1 << 25  # DIVBYZERO (UFSR bit 9)
            stack_target = msp_addr
            exc_lr = 0xFFFFFFF9  # Thread MSP
            base_core["R1"] = 0
        elif k == "mmfsr_daccviol":
            hfsr = 1 << 30
            cfsr = (1 << 1) | (1 << 7)  # DACCVIOL | MMARVALID
            mmfar = 0x2002_0004 if fault_addr is None else (int(fault_addr) & 0xFFFFFFFF)
            base_core["R0"] = mmfar
        elif k == "ufsr_undefinstr":
            hfsr = 1 << 30
            cfsr = 1 << 16  # UNDEFINSTR
        else:
            hfsr = 1 << 30
            cfsr = 1 << 10  # IMPRECISERR (BFSR bit 2)

        base_core["SP"] = stack_target
        base_core["LR"] = exc_lr
        base_core["PC"] = 0x0800_0280  # HardFault_Handler loop
        base_core["xPSR"] = 0x0100_0000 | ipsr
        self._mock_core_regs = base_core
        scb_vals = {
            0x00: 0x410F_C241,
            0x04: ipsr,
            0x08: 0x0800_0000,
            0x24: shcsr | (1 << 18) | (1 << 17) | (1 << 16),
            0x28: cfsr,
            0x2C: hfsr,
            0x30: 0x0000_0001,
            0x34: mmfar,
            0x38: bfar,
            0x3C: 0x0000_0000,
        }
        for off, val in scb_vals.items():
            self._mem[_SCB_BASE + off] = bytearray(struct.pack("<I", val))
        frame_xpsr = 0x6100_0200  # STKALIGN bit 9 set
        frame = struct.pack(
            "<8I",
            base_core["R0"],
            base_core["R1"],
            base_core["R2"],
            base_core["R3"],
            base_core["R12"],
            def_lr,
            def_pc,
            frame_xpsr,
        )
        tail = struct.pack("<4I", 0xDEAD_BEEF, def_lr, 0x0800_0405, 0x2000_0100)
        self._mem[stack_target] = bytearray(frame + tail)
        if not self._halted:
            self._halt_t = max(0.0, time.monotonic() - self._t0)
            self._halted = True

    def read_fault_context(self, scenario: str = "") -> dict:
        if not self._connected:
            raise RuntimeError("Mock 未连接")
        if scenario:
            self.trigger_mock_fault(scenario)
        elif not self._mock_core_regs:
            self.trigger_mock_fault(self._fault_kind or "healthy")
        was_halted = bool(self._halted)
        return _assemble_fault_context(
            target_mode="Mock",
            was_halted=was_halted,
            now_halted=was_halted,
            auto_resumed=False,
            core_regs=dict(self._mock_core_regs),
            read_mem_fn=self.read,
        )

    def halt_core(self) -> tuple[bool, str]:
        if not self._connected:
            raise RuntimeError("Mock 未连接")
        if not self._halted:
            self._halt_t = max(0.0, time.monotonic() - self._t0)
            self._halted = True
        return True, f"t={self._halt_t or 0.0:.3f}s"

    def resume_core(self) -> bool:
        if not self._connected:
            return False
        if self._halted:
            if self._halt_t is not None:
                old_t0 = self._t0
                self._t0 = time.monotonic() - self._halt_t
                self._rtt_t0 += self._t0 - old_t0
            self._halted = False
            self._halt_t = None
        return True

    def is_halted(self) -> bool:
        return bool(self._halted)

    def tick(self) -> None:
        if self._halted:
            return
        self._pump_mock_rtt()
        t = time.monotonic() - self._t0
        quat = self._vars.get("imu_quat")
        if quat is not None:
            a = 0.5 * t
            qw = math.cos(a)
            qx = 0.3 * math.sin(0.7 * t)
            qy = 0.2 * math.cos(0.9 * t)
            qz = math.sin(a)
            norm = math.sqrt(qw * qw + qx * qx + qy * qy + qz * qz)
            struct.pack_into("<4f", self._mem[quat.addr], 0, qw / norm, qx / norm, qy / norm, qz / norm)

        joint = self._vars.get("joint_q")
        if joint is not None:
            base = (0.0, 0.7854, 1.0472, 0.0, 1.3090, 0.0)
            struct.pack_into("<6f", self._mem[joint.addr], 0, *(base[i] + 0.15 * math.sin(0.8 * t + i) for i in range(6)))

        jdq = self._vars.get("joint_dq")
        if jdq is not None:
            struct.pack_into("<6f", self._mem[jdq.addr], 0, *(0.12 * math.cos(0.8 * t + i) for i in range(6)))

        tp = self._vars.get("target_pos")
        if tp is not None:
            struct.pack_into("<3f", self._mem[tp.addr], 0, 0.55, 0.1 * math.sin(t), 0.60)

        eu = self._vars.get("euler_xyz")
        if eu is not None:
            struct.pack_into("<3f", self._mem[eu.addr], 0, 20.0 * math.sin(0.6 * t), 15.0 * math.cos(0.8 * t), 25.0 * math.sin(0.4 * t))
        for nm, val in (("rpy_x", 20.0 * math.sin(0.6 * t)),
                        ("rpy_y", 15.0 * math.cos(0.8 * t)),
                        ("rpy_z", 25.0 * math.sin(0.4 * t)),
                        ("pos_x", 0.4 * math.sin(0.5 * t)),
                        ("pos_y", 0.3 * math.cos(0.7 * t)),
                        ("pos_z", 0.2 * math.sin(0.9 * t))):
            rv = self._vars.get(nm)
            if rv is not None:
                struct.pack_into("<f", self._mem[rv.addr], 0, val)

        counter = self._vars.get("counter")
        if counter is not None:
            struct.pack_into("<I", self._mem[counter.addr], 0, int(t * 100) % (2**32 - 1))

        qv = self._vars.get("demo_q15")
        if qv is not None:
            struct.pack_into("<h", self._mem[qv.addr], 0, int(round(16384.0 * math.sin(2.0 * math.pi * 1.5 * t))))
        tim1_cr1 = self._mem.get(0x4001_0000)
        tim1_cnt = self._mem.get(0x4001_0024)
        tim1_arr = self._mem.get(0x4001_002C)
        if tim1_cr1 is not None and tim1_cnt is not None and (struct.unpack_from("<I", tim1_cr1, 0)[0] & 1):
            arr_val = max(1, (struct.unpack_from("<I", tim1_arr, 0)[0] & 0xFFFF) if tim1_arr else 999)
            struct.pack_into("<I", tim1_cnt, 0, int(t * 250) % (arr_val + 1))

        # Multi-frequency sines, multi-tone superpositions & classic test waveforms
        tau = 2.0 * math.pi
        ph10 = (t * 10.0) % 1.0
        ph12 = (t * 12.0) % 1.0
        duty = 0.5 + 0.30 * math.sin(tau * 0.4 * t)
        t_step = t % 2.0
        step_resp = 1.0 - math.exp(-3.2 * t_step) * math.cos(tau * 6.0 * t_step)
        wave_vals = {
            "sin_5hz": math.sin(tau * 5.0 * t),
            "sin_15hz": math.sin(tau * 15.0 * t),
            "cos_15hz": math.cos(tau * 15.0 * t),
            "sin_40hz": math.sin(tau * 40.0 * t),
            "mix_dual": math.sin(tau * 8.0 * t) + 0.65 * math.sin(tau * 32.0 * t),
            "mix_triple": (
                math.sin(tau * 5.0 * t)
                + 0.72 * math.sin(tau * 20.0 * t)
                + 0.48 * math.sin(tau * 55.0 * t)
            ),
            "am_mod": 0.5 * (1.0 + 0.7 * math.cos(tau * 3.0 * t)) * math.sin(tau * 30.0 * t),
            "square_wave": 1.0 if ph10 < 0.5 else -1.0,
            "triangle_wave": (4.0 * ph10 - 1.0) if ph10 < 0.5 else (3.0 - 4.0 * ph10),
            "sawtooth_wave": 2.0 * ph10 - 1.0,
            "pwm_pulse": 1.0 if ph12 < duty else 0.0,
            "step_damped": step_resp,
            "white_noise": random.gauss(0.0, 0.35),
        }
        for nm, val in wave_vals.items():
            rv = self._vars.get(nm)
            if rv is not None:
                struct.pack_into("<f", self._mem[rv.addr], 0, val)

    def read(self, addr: int, size: int) -> bytes:
        if (
            self._connected
            and not self._halted
            and not self._pumping_rtt
            and (addr <= self._RTT_CB_ADDR + 96 and addr + size > self._RTT_CB_ADDR)
        ):
            self._pump_mock_rtt()
        buf = self._mem.get(addr)
        if buf is not None and len(buf) >= size:
            return bytes(buf[:size])
        for a, b in self._mem.items():
            if a <= addr and addr + size <= a + len(b):
                off = addr - a
                return bytes(b[off : off + size])
        # Coalesced ReadRegion may span multiple nearby seeded symbols
        out = bytearray(size)
        for a, b in self._mem.items():
            ov_lo = max(addr, a)
            ov_hi = min(addr + size, a + len(b))
            if ov_hi > ov_lo:
                out[ov_lo - addr : ov_hi - addr] = b[ov_lo - a : ov_hi - a]
        return bytes(out)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        return {id(r): self.read(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        buf = self._mem.get(addr)
        wrote_done = False
        if buf is not None and len(buf) >= len(data):
            buf[: len(data)] = data
            wrote_done = True
        else:
            wrote_any = False
            end = addr + len(data)
            for a, b in self._mem.items():
                ov_lo = max(addr, a)
                ov_hi = min(end, a + len(b))
                if ov_hi > ov_lo:
                    b[ov_lo - a : ov_hi - a] = data[ov_lo - addr : ov_hi - addr]
                    wrote_any = True
            if wrote_any:
                # If the write extended beyond existing sparse chunks, store trailing remainder cleanly
                covered_end = max(
                    a + len(b) for a, b in self._mem.items() if max(addr, a) < min(end, a + len(b))
                )
                if covered_end >= end:
                    wrote_done = True
            if not wrote_done:
                self._mem[addr] = bytearray(data)
        if self._connected and not self._halted and addr == self._RTT_CB_ADDR + 84:
            self._consume_mock_rtt_down()


class JLinkBackend:
    """J-Link backend supporting coalesced SWD block reads and native JLINK_HSS."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        tif: str = "SWD",
        probe_target: str = "",
    ) -> None:
        self.device = device
        self.speed_khz = speed_khz
        self.tif = tif
        self.probe_target = str(probe_target or "").strip()
        self._jlink = None
        self._connected = False
        self._probe = ""
        self._io_lock = threading.RLock()
        self._hss_active = False
        self._hss_blocks: list[tuple[int, int]] = []
        self._hss_stride = 0
        self._hss_remainder = b""
        self._hss_prev_ts_us: int | None = None
        self._hss_ts_accum_us = 0
        self._hss_t_anchor = 0.0
        self._hss_period_us = 500
        self._hss_last_progress_mono = 0.0
        self._hss_glitch_count = 0
        self._hss_read_buf = None
        self._hss_read_buf_size = 0
        self._hss_proto_dll_id: int | None = None
        self._read_proto_dll_id: int | None = None
        self._read_buf = None
        self._read_buf_size: int = 0
        self._rtt_active: bool = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def probe_info(self) -> str:
        return self._probe

    @property
    def probe_tag(self) -> str:
        return "J-Link"

    @property
    def hss_active(self) -> bool:
        return self._hss_active

    @property
    def hss_glitch_count(self) -> int:
        return self._hss_glitch_count

    def _apply_speed_unlocked(self, speed_khz: int) -> None:
        if self._jlink is None:
            return
        set_fn = getattr(self._jlink, "set_speed", None)
        if not callable(set_fn):
            return
        max_spd = int(getattr(self._jlink, "MAX_JTAG_SPEED", 50000) or 50000)
        min_spd = int(getattr(self._jlink, "MIN_JTAG_SPEED", 5) or 5)
        set_fn(max(min_spd, min(max_spd, int(speed_khz))))

    def set_speed(self, speed_khz: int) -> None:
        """Update SWD/JTAG clock frequency in kHz and apply immediately if connected."""
        self.speed_khz = int(speed_khz)
        with self._io_lock:
            if self._connected:
                self._apply_speed_unlocked(self.speed_khz)

    def _ensure_read_protos_and_buf(self, dll, size: int):
        if isinstance(dll, ctypes.CDLL) and self._read_proto_dll_id != id(dll):
            fn = getattr(dll, "JLINKARM_ReadMemEx", None)
            if callable(fn):
                try:
                    fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
                    fn.restype = ctypes.c_int
                except (AttributeError, TypeError):
                    pass
            self._read_proto_dll_id = id(dll)
        if self._read_buf is None or self._read_buf_size < size:
            cap = max(256, int(size))
            self._read_buf = (ctypes.c_ubyte * cap)()
            self._read_buf_size = cap
        return self._read_buf

    def _emu_max_mem_block_unlocked(self) -> int | None:
        dll = self._raw_dll()
        fn = getattr(dll, "JLINKARM_EMU_GetMaxMemBlock", None) if dll is not None else None
        if callable(fn):
            try:
                if isinstance(dll, ctypes.CDLL):
                    fn.argtypes = []
                    fn.restype = ctypes.c_int
                val = int(fn())
                return val if val >= 0 else None
            except Exception:  # noqa: BLE001
                return None
        return None

    @staticmethod
    def _device_candidates(device: str) -> list[str]:
        raw = str(device or "").strip()
        if not raw:
            return []
        out = [raw]
        base = re.sub(r"TR$", "", raw.upper())
        # STM32 ordering codes often carry trailing package/temp suffixes (e.g. T6/U6/Hx)
        # while SEGGER J-Link's device table indexes the base family+flash name (e.g. STM32H723VG).
        m_upper = re.match(r"^(STM32[A-Z0-9]{4,}[A-Z][0-9A-Z])(?:[A-Z][0-9A-Z])$", base)
        if m_upper and m_upper.group(1) not in out:
            out.append(m_upper.group(1))
        m_mixed = re.match(r"^(STM32[A-Z0-9]{4,}[A-Z][0-9A-Z])[A-Z][0-9xX][A-Z0-9]?$", raw)
        if m_mixed and m_mixed.group(1) not in out:
            out.append(m_mixed.group(1))
        return out

    @classmethod
    def _resolve_device_name(cls, jlink, device: str) -> str:
        cands = cls._device_candidates(device)
        if not cands:
            return device
        get_idx = getattr(jlink, "get_device_index", None)
        if not callable(get_idx):
            return cands[0]
        saw_int = False
        for cand in cands:
            try:
                idx = get_idx(cand)
            except Exception:  # noqa: BLE001
                saw_int = True
                continue
            if isinstance(idx, int) and not isinstance(idx, bool):
                saw_int = True
                if idx > 0:
                    return cand
        return cands[0] if not saw_int else cands[-1]

    def connect(self, mode: str = "attach") -> bool:
        """mode: download = 连接后复位运行；attach = 只连接，不复位目标。"""
        import pylink

        with self._io_lock:
            self._jlink = _open_pylink_instance(pylink)
            try:
                pt = self.probe_target.strip()
                if pt and pt.isdigit():
                    self._jlink.open(serial_no=int(pt))
                elif pt and ":" in pt:
                    self._jlink.open(ip_addr=pt)
                else:
                    self._jlink.open()
            except Exception as exc:
                self._jlink = None
                raise RuntimeError(
                    "找不到 J-Link 探针：请确认 J-Link 已用 USB 线插入电脑，且已安装 "
                    "SEGGER J-Link 软件包（终端里 JLinkExe 能运行）。\n"
                    f"原始错误: {exc}"
                ) from exc

            try:
                self._probe = f"SN {self._jlink.serial_number}, HW V{self._jlink.hardware_version}"
            except Exception:
                self._probe = "已识别"

            target_device = self._resolve_device_name(self._jlink, self.device)
            try:
                tif = getattr(pylink.enums.JLinkInterfaces, self.tif.upper(), pylink.enums.JLinkInterfaces.SWD)
                self._jlink.set_tif(tif)
                self._apply_speed_unlocked(self.speed_khz)
                self._jlink.connect(target_device)
                # pylink.JLink.connect defaults to speed='auto' (resetting to 2000 kHz); re-apply requested clock
                self._apply_speed_unlocked(self.speed_khz)
                self.device = target_device
            except Exception as exc:
                try:
                    vt = float(self._jlink.hardware_status.VTarget)
                    vt_txt = f"目标板电压 VTref = {vt / 1000:.2f} V（说明 VTref 线已接、板子已上电）"
                except Exception:
                    vt_txt = "未读到目标板电压 VTref（VTref 线未接或板子没上电）"
                mem_hint = ""
                low_mem = False
                max_blk = self._emu_max_mem_block_unlocked()
                if (max_blk is not None and max_blk < 1024) or ("low on memory" in str(exc).lower()):
                    low_mem = True
                    mem_hint = (
                        f"⚠ J-Link 探针固件剩余堆内存过低 (GetMaxMemBlock={max_blk if max_blk is not None else '?'})，"
                        "请拔插 J-Link USB 线重启探针后再连接！\n"
                    )
                _ = low_mem
                try:
                    self.disconnect()
                except Exception:  # noqa: BLE001
                    self._connected = False
                    self._jlink = None
                raise RuntimeError(
                    f"J-Link 探针正常（{self._probe}），但连不上目标芯片。\n"
                    f"填写的器件名: {target_device}\n{vt_txt}\n{mem_hint}"
                    "请按顺序检查：\n"
                    "1) SWDIO 接 PA13、SWCLK 接 PA14、GND 共地，杜邦线接触良好；\n"
                    "2) 目标板已上电（且若正在用 CubeIDE/OpenOCD 调试请先停止占用）；\n"
                    "3) 器件名需与 SEGGER J-Link 数据库一致（STM32 请去掉尾部封装/温区后缀，例如填 STM32H723VG 或 STM32F407IG）；\n"
                    "4) 固件若禁用了 SWD 引脚或芯片被复位卡死，按住板子复位键再点连接；\n"
                    "5) 用 JLinkExe 输入 connect 看完整报错（KB: https://kb.segger.com/J-Link_Troubleshooting）。\n"
                    f"原始错误: {exc}"
                ) from exc

            if mode == "download":
                try:
                    self._jlink.reset(halt=False)
                    if self._jlink.halted():
                        self._jlink.restart()
                    self._apply_speed_unlocked(self.speed_khz)
                except Exception as exc:
                    self.disconnect()
                    raise RuntimeError(f"J-Link 复位并运行目标芯片失败: {exc}") from exc

            self._connected = True
            return True

    def disconnect(self) -> None:
        with self._io_lock:
            self.hss_stop()
            self.rtt_stop()
            if self._jlink is not None:
                try:
                    self._jlink.close()
                finally:
                    self._connected = False
                    self._jlink = None
                    self._hss_proto_dll_id = None
                    self._read_proto_dll_id = None

    def tick(self) -> None:
        pass

    def _read_cortex_m_registers_unlocked(self) -> dict[str, int]:
        """Read Cortex-M core/banked registers cleanly across J-Link DLL versions."""
        if self._jlink is None:
            return {}
        out: dict[str, int] = {}
        idx_map: dict[str, int] = {}
        list_fn = getattr(self._jlink, "register_list", None)
        name_fn = getattr(self._jlink, "register_name", None)
        if callable(list_fn) and callable(name_fn):
            try:
                for raw_idx in list_fn():
                    idx = int(raw_idx)
                    rname = str(name_fn(idx) or "")
                    norm = "".join(ch for ch in rname.lower() if ch.isalnum())
                    canon = _CORTEX_M_REG_ALIASES.get(norm)
                    if canon and canon not in idx_map:
                        idx_map[canon] = idx
            except Exception:  # noqa: BLE001
                idx_map.clear()

        if idx_map:
            wanted = list(idx_map.items())
            multi_fn = getattr(self._jlink, "register_read_multiple", None)
            if callable(multi_fn):
                try:
                    vals = multi_fn([idx for _c, idx in wanted])
                    if isinstance(vals, (list, tuple)) and len(vals) == len(wanted):
                        for (canon, _idx), val in zip(wanted, vals):
                            if isinstance(val, int):
                                out[canon] = int(val) & 0xFFFFFFFF
                except Exception:  # noqa: BLE001
                    out.clear()

        reg_fn = getattr(self._jlink, "register_read", None)
        if callable(reg_fn):
            if idx_map and len(out) < len(idx_map):
                for canon, idx in idx_map.items():
                    if canon in out:
                        continue
                    try:
                        val = reg_fn(idx)
                        if isinstance(val, int):
                            out[canon] = int(val) & 0xFFFFFFFF
                    except Exception:  # noqa: BLE001
                        pass
            elif not idx_map:
                fallback = [
                    *((i, f"R{i}") for i in range(13)),
                    (13, "SP"), (14, "LR"), (15, "PC"), (16, "xPSR"),
                    (17, "MSP"), (18, "PSP"), (20, "CONTROL"),
                ]
                for idx, canon in fallback:
                    try:
                        val = reg_fn(idx)
                        if isinstance(val, int):
                            out[canon] = int(val) & 0xFFFFFFFF
                    except Exception:  # noqa: BLE001
                        pass
        return out

    def _read_pc_info_unlocked(self) -> str:
        regs = self._read_cortex_m_registers_unlocked()
        if "PC" in regs:
            return f"PC=0x{regs['PC']:08X}"
        reg_fn = getattr(self._jlink, "register_read", None)
        if callable(reg_fn):
            try:
                val = reg_fn(15)
                if isinstance(val, int):
                    return f"PC=0x{val & 0xFFFFFFFF:08X}"
            except Exception:  # noqa: BLE001
                pass
        return ""

    def halt_core(self) -> tuple[bool, str]:
        """Halt the MCU core directly via J-Link (equivalent to STM32CubeIDE Suspend)."""
        with self._io_lock:
            if not self._connected or self._jlink is None:
                raise RuntimeError("J-Link 未连接")
            self.hss_stop()
            halt_fn = getattr(self._jlink, "halt", None)
            if callable(halt_fn):
                halt_fn()
            return True, self._read_pc_info_unlocked()

    def resume_core(self) -> bool:
        """Resume halted MCU core execution via J-Link Go/Restart."""
        with self._io_lock:
            if not self._connected or self._jlink is None:
                return False
            restart_fn = getattr(self._jlink, "restart", None)
            if callable(restart_fn):
                halted_fn = getattr(self._jlink, "halted", None)
                if not callable(halted_fn) or halted_fn():
                    restart_fn()
            return True

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        """Reset MCU via J-Link (``halt=False`` Reset & Run, ``halt=True`` Reset & Halt)."""
        with self._io_lock:
            if not self._connected or self._jlink is None:
                raise RuntimeError("J-Link 未连接")
            self.hss_stop()
            self._jlink.reset(halt=bool(halt))
            self._apply_speed_unlocked(self.speed_khz)
            if halt:
                return True, self._read_pc_info_unlocked()
            halted_fn = getattr(self._jlink, "halted", None)
            restart_fn = getattr(self._jlink, "restart", None)
            if callable(halted_fn) and callable(restart_fn) and halted_fn():
                restart_fn()
            return True, ""

    def is_halted(self) -> bool:
        with self._io_lock:
            if not self._connected or self._jlink is None:
                return False
            halted_fn = getattr(self._jlink, "halted", None)
            if callable(halted_fn):
                try:
                    return bool(halted_fn())
                except Exception:  # noqa: BLE001
                    return False
            return False

    def read_fault_context(self, scenario: str = "") -> dict:
        """Read Cortex-M CPU/SCB Fault registers & stacked frame safely via SWD."""
        _ = scenario
        with self._io_lock:
            if not self._connected or self._jlink is None:
                raise RuntimeError("J-Link 未连接")
            was_halted = self.is_halted()
            if not was_halted:
                self.hss_stop()
                halt_fn = getattr(self._jlink, "halt", None)
                if callable(halt_fn):
                    halt_fn()
            core_regs = self._read_cortex_m_registers_unlocked()
            ctx = _assemble_fault_context(
                target_mode="J-Link",
                was_halted=was_halted,
                now_halted=True,
                auto_resumed=False,
                core_regs=core_regs,
                read_mem_fn=lambda a, sz: self._read_unlocked(a, sz),
            )
            scb = ctx["scb_regs"]
            ipsr = (scb.get("ICSR", 0) or core_regs.get("xPSR", 0)) & 0x1FF
            has_fault = bool(
                scb.get("CFSR", 0)
                or (scb.get("HFSR", 0) & 0xC000_0002)
                or ipsr in (3, 4, 5, 6)
            )
            if not was_halted and not has_fault:
                if self.resume_core():
                    ctx["now_halted"] = False
                    ctx["auto_resumed"] = True
            return ctx

    def _raw_dll(self):
        if self._jlink is None:
            return None
        dll = getattr(self._jlink, "_dll", None)
        if dll is None:
            return None
        if isinstance(dll, ctypes.CDLL) or getattr(self._jlink, "_hss_fake_dll", False):
            return dll
        return None

    def _ensure_hss_protos(self, dll) -> bool:
        for fn in ("JLINK_HSS_GetCaps", "JLINK_HSS_Start", "JLINK_HSS_Stop", "JLINK_HSS_Read"):
            if not callable(getattr(dll, fn, None)):
                return False
        if isinstance(dll, ctypes.CDLL) and self._hss_proto_dll_id != id(dll):
            dll.JLINK_HSS_GetCaps.argtypes = [ctypes.POINTER(_HssCaps)]
            dll.JLINK_HSS_GetCaps.restype = ctypes.c_int
            dll.JLINK_HSS_Start.argtypes = [
                ctypes.POINTER(_HssMemBlockDesc),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            dll.JLINK_HSS_Start.restype = ctypes.c_int
            dll.JLINK_HSS_Stop.argtypes = []
            dll.JLINK_HSS_Stop.restype = ctypes.c_int
            dll.JLINK_HSS_Read.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            dll.JLINK_HSS_Read.restype = ctypes.c_int
            self._hss_proto_dll_id = id(dll)
        return True

    def hss_get_caps(self) -> dict | None:
        """Query J-Link probe HSS capabilities; return None if unavailable."""
        with self._io_lock:
            dll = self._raw_dll()
            if dll is None or not self._ensure_hss_protos(dll):
                return None
            caps = _HssCaps()
            try:
                rc = int(dll.JLINK_HSS_GetCaps(ctypes.byref(caps)))
            except Exception:  # noqa: BLE001
                return None
            if rc < 0:
                return None
            max_blocks = int(caps.MaxBlocks)
            # Some older DLLs return 0 here; defer actual limit check to JLINK_HSS_Start
            return {
                "max_blocks": max_blocks if 1 <= max_blocks <= 128 else 16,
                "max_freq": int(caps.MaxFreq),
                "caps": int(caps.Caps),
            }

    def hss_start(self, blocks: Sequence[tuple[int, int]], period_us: int, t_anchor: float = 0.0) -> tuple[bool, str]:
        """Start J-Link hardware high-speed sampling with 16-byte descriptors."""
        if not blocks:
            return False, "无采样地址块"
        with self._io_lock:
            if not self._connected or self._jlink is None:
                return False, "J-Link 未连接"
            dll = self._raw_dll()
            if dll is None or not self._ensure_hss_protos(dll):
                return False, "当前驱动未暴露 JLINK_HSS 接口"
            self.hss_stop()
            max_mem = self._emu_max_mem_block_unlocked()
            if max_mem is not None and max_mem < 4096:
                return False, f"J-Link 探针可用内存不足 ({max_mem} B)，已改用 SWD 块合并轮询"
            n = len(blocks)
            descs = (_HssMemBlockDesc * n)()
            total_payload = 0
            norm_blocks: list[tuple[int, int]] = []
            for i, (addr, sz) in enumerate(blocks):
                descs[i].Addr = int(addr) & 0xFFFFFFFF
                descs[i].NumBytes = int(sz) & 0xFFFFFFFF
                descs[i].Flags = 0
                descs[i].Dummy = 0
                total_payload += int(sz)
                norm_blocks.append((int(addr), int(sz)))
            period = max(10, int(period_us))
            try:
                rc = int(dll.JLINK_HSS_Start(descs, n, period, JLINK_HSS_FLAG_TIMESTAMP_US))
            except Exception as exc:  # noqa: BLE001
                return False, f"JLINK_HSS_Start 异常: {exc}"
            if rc < 0:
                return False, _hss_error_text(rc)
            self._hss_blocks = norm_blocks
            self._hss_stride = 4 + total_payload
            self._hss_remainder = b""
            self._hss_prev_ts_us = None
            self._hss_ts_accum_us = 0
            self._hss_t_anchor = float(t_anchor)
            self._hss_period_us = period
            self._hss_last_progress_mono = time.monotonic()
            self._hss_glitch_count = 0
            need_buf = max(8192, self._hss_stride * 512)
            if self._hss_read_buf is None or self._hss_read_buf_size < need_buf:
                self._hss_read_buf = (ctypes.c_ubyte * need_buf)()
                self._hss_read_buf_size = need_buf
            self._hss_active = True
            return True, ""

    def hss_read(self) -> list[tuple[float, list[bytes]]]:
        """Drain buffered HSS samples into [(timestamp_sec, [block_bytes, ...]), ...]."""
        with self._io_lock:
            if not self._hss_active:
                return []
            dll = self._raw_dll()
            if dll is None:
                raise RuntimeError("J-Link HSS DLL unavailable")
            stride = self._hss_stride
            if stride <= 4:
                return []
            buf = self._hss_read_buf
            nbytes = int(dll.JLINK_HSS_Read(buf, self._hss_read_buf_size))
            if nbytes < 0:
                raise RuntimeError(_hss_error_text(nbytes))
            if nbytes == 0 and not self._hss_remainder:
                return []
            raw = self._hss_remainder + (bytes(buf[:nbytes]) if nbytes > 0 else b"")
            full_len = (len(raw) // stride) * stride
            self._hss_remainder = raw[full_len:]
            if full_len == 0:
                return []

            out: list[tuple[float, list[bytes]]] = []
            blocks = self._hss_blocks
            now_mono = time.monotonic()
            wall_step_us = int(max(0.0, now_mono - self._hss_last_progress_mono) * 1_000_000)
            wall_budget_us = max(60_000_000, wall_step_us + 5_000_000)
            step_fallback_us = max(1, int(self._hss_period_us))
            # Allow offline/burst unit batches up to 50ms, while catching probe firmware 53ms-498ms timer skips
            max_plausible_skip_us = max(50_000, step_fallback_us * 8, wall_step_us + 40_000)
            for off in range(0, full_len, stride):
                ts_u32 = struct.unpack_from("<I", raw, off)[0]
                if self._hss_prev_ts_us is None:
                    self._hss_prev_ts_us = ts_u32
                    self._hss_ts_accum_us = 0
                    self._hss_last_progress_mono = now_mono
                else:
                    raw_delta = (ts_u32 - self._hss_prev_ts_us) & 0xFFFFFFFF
                    if raw_delta >= 0x80000000 or raw_delta > wall_budget_us or raw_delta > max_plausible_skip_us:
                        # Backward jitter, counter reset, or probe timer skip ahead of wall clock: step smoothly
                        if raw_delta > max_plausible_skip_us and raw_delta < 0x80000000:
                            self._hss_glitch_count += 1
                        self._hss_ts_accum_us += step_fallback_us
                        self._hss_prev_ts_us = ts_u32
                        self._hss_last_progress_mono = now_mono
                    elif raw_delta == 0:
                        # Same-ms SW-HSS bursts resolve within a few ms; synthesize cadence only after prolonged stall
                        if (now_mono - self._hss_last_progress_mono) >= 0.05:
                            self._hss_ts_accum_us += step_fallback_us
                    else:
                        self._hss_ts_accum_us += raw_delta
                        self._hss_prev_ts_us = ts_u32
                        self._hss_last_progress_mono = now_mono
                t_sec = self._hss_t_anchor + self._hss_ts_accum_us * 1e-6
                pos = off + 4
                parts: list[bytes] = []
                for _addr, bsz in blocks:
                    parts.append(raw[pos : pos + bsz])
                    pos += bsz
                out.append((t_sec, parts))
            return out

    def hss_stop(self) -> None:
        with self._io_lock:
            was = self._hss_active
            self._hss_active = False
            self._hss_blocks = []
            self._hss_remainder = b""
            if was:
                dll = self._raw_dll()
                if dll is not None and callable(getattr(dll, "JLINK_HSS_Stop", None)):
                    try:
                        dll.JLINK_HSS_Stop()
                    except Exception:  # noqa: BLE001
                        pass

    def _read_unlocked(self, addr: int, size: int) -> bytes:
        if self._jlink is None:
            raise RuntimeError("J-Link not connected")
        if size <= 0:
            return b""
        dll = self._raw_dll()
        if isinstance(dll, ctypes.CDLL) and callable(getattr(dll, "JLINKARM_ReadMemEx", None)):
            if _is_side_effect_free_mem(addr, size):
                a0 = int(addr) & ~3
                end0 = (int(addr) + int(size) + 3) & ~3
                sz0 = end0 - a0
                if sz0 > 0 and _is_side_effect_free_mem(a0, sz0):
                    buf = self._ensure_read_protos_and_buf(dll, sz0)
                    rc = int(dll.JLINKARM_ReadMemEx(a0, sz0, buf, 4))
                    if rc >= sz0:
                        off = int(addr) - a0
                        return ctypes.string_at(ctypes.addressof(buf) + off, int(size))
            buf = self._ensure_read_protos_and_buf(dll, size)
            rc = int(dll.JLINKARM_ReadMemEx(int(addr), int(size), buf, 0))
            if rc >= size:
                return ctypes.string_at(ctypes.addressof(buf), int(size))
            if rc > 0:
                return ctypes.string_at(ctypes.addressof(buf), int(rc))
        data = self._jlink.memory_read(addr, size)
        return bytes(data)

    def read(self, addr: int, size: int) -> bytes:
        with self._io_lock:
            return self._read_unlocked(addr, size)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        """Read a batch of coalesced ReadRegions under a single lock acquisition."""
        with self._io_lock:
            return {id(r): self._read_unlocked(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        with self._io_lock:
            if self._jlink is None:
                raise RuntimeError("J-Link not connected")
            self._jlink.memory_write(addr, list(data))

    def rtt_start(self, block_address: int | None = None) -> None:
        """Start J-Link native RTT processing at optional control block address."""
        with self._io_lock:
            if self._jlink is None:
                raise RuntimeError("J-Link not connected")
            if self._rtt_active:
                try:
                    self._jlink.rtt_stop()
                except Exception:  # noqa: BLE001
                    pass
                self._rtt_active = False
            addr_arg = int(block_address) if block_address is not None else None
            self._jlink.rtt_start(addr_arg)
            self._rtt_active = True

    def rtt_stop(self) -> None:
        """Stop J-Link native RTT processing if active."""
        with self._io_lock:
            was = self._rtt_active
            self._rtt_active = False
            if was and self._jlink is not None and callable(getattr(self._jlink, "rtt_stop", None)):
                try:
                    self._jlink.rtt_stop()
                except Exception:  # noqa: BLE001
                    pass

    def rtt_list_buffers(self) -> tuple[list[dict], list[dict]]:
        """Query configured J-Link RTT Up and Down buffer descriptors."""
        def _collect(count: int, is_up: bool) -> list[dict]:
            items: list[dict] = []
            direction = 0 if is_up else 1
            fallback_prefix = "Up#" if is_up else "Down#"
            for idx in range(max(0, count)):
                desc = self._jlink.rtt_get_buf_descriptor(idx, is_up)
                sz = int(getattr(desc, "SizeOfBuffer", 0))
                if sz <= 0:
                    continue
                raw_nm = getattr(desc, "acName", b"")
                if isinstance(raw_nm, (bytes, bytearray)):
                    nm = bytes(raw_nm).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                else:
                    nm = str(raw_nm or "").strip()
                items.append({
                    "index": idx,
                    "direction": direction,
                    "name": nm or ("Terminal" if idx == 0 else f"{fallback_prefix}{idx}"),
                    "size": sz,
                    "flags": int(getattr(desc, "Flags", 0)),
                })
            return items

        last_exc: Exception | None = None
        for attempt in range(12):
            with self._io_lock:
                if self._jlink is None:
                    raise RuntimeError("J-Link not connected")
                try:
                    n_up = int(self._jlink.rtt_get_num_up_buffers())
                    n_down = int(self._jlink.rtt_get_num_down_buffers())
                    return _collect(n_up, True), _collect(n_down, False)
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if attempt < 11:
                time.sleep(0.015)
        raise RuntimeError(f"J-Link 未找到有效的 RTT 控制块或描述读取失败: {last_exc}")

    def rtt_read(self, buffer_index: int = 0, num_bytes: int = 16384) -> bytes:
        """Read up to ``num_bytes`` from target -> host J-Link RTT Up buffer."""
        with self._io_lock:
            if not self._rtt_active or self._jlink is None:
                return b""
            raw = self._jlink.rtt_read(int(buffer_index), max(1, int(num_bytes)))
            return bytes(raw or ())

    def rtt_write(self, buffer_index: int, data: bytes) -> int:
        """Write bytes into host -> target J-Link RTT Down buffer."""
        with self._io_lock:
            if not self._rtt_active or self._jlink is None:
                raise RuntimeError("RTT 尚未启动")
            return int(self._jlink.rtt_write(int(buffer_index), list(bytes(data))))
