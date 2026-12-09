"""SEGGER RTT bidirectional terminal transport, ANSI color parser, and binary telemetry stream decoder."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import struct
from typing import Callable, Iterable, Protocol

_RTT_MAGIC = b"SEGGER RTT"
_JUSTFLOAT_TAIL = b"\x00\x00\x80\x7f"

_FIXED_DTYPE_FORMATS: dict[str, tuple[str, int]] = {
    "f32": ("f", 4),
    "i32": ("i", 4),
    "u32": ("I", 4),
    "i16": ("h", 2),
    "u16": ("H", 2),
    "i8": ("b", 1),
    "u8": ("B", 1),
}

# Default Cortex-M SRAM probe scan windows (address, byte_length)
DEFAULT_RTT_SCAN_RANGES: tuple[tuple[int, int], ...] = (
    (0x2000_0000, 128 * 1024),
    (0x2400_0000, 64 * 1024),
    (0x1000_0000, 64 * 1024),
)

_CSI_RE = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")
_NON_SGR_ESC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

# Classic ANSI 16-color foreground / background palettes tuned for dark & light terminals
_ANSI_16_FG_DARK = {
    30: "#4A5268", 31: "#F28B82", 32: "#81C995", 33: "#FDD663",
    34: "#8AB4F8", 35: "#C58AF9", 36: "#78D9EC", 37: "#E2E6F2",
    90: "#7F88A0", 91: "#FF9E96", 92: "#9EE5B0", 93: "#FFE380",
    94: "#AECBFA", 95: "#D9B3FF", 96: "#9AE8F7", 97: "#FFFFFF",
}
_ANSI_16_FG_LIGHT = {
    30: "#1F2430", 31: "#C5221F", 32: "#137333", 33: "#B06000",
    34: "#1A73E8", 35: "#8430CE", 36: "#007B83", 37: "#5F667A",
    90: "#6C7488", 91: "#D93025", 92: "#188038", 93: "#C26401",
    94: "#1967D2", 95: "#9334E6", 96: "#0E8A94", 97: "#151922",
}
_ANSI_16_BG = {
    40: "#202430", 41: "#5C2224", 42: "#1E462A", 43: "#534014",
    44: "#1E3A63", 45: "#442861", 46: "#174A54", 47: "#D0D7E5",
    100: "#353B4D", 101: "#7B2D30", 102: "#285D37", 103: "#6F5519",
    104: "#274D84", 105: "#5A3581", 106: "#1E6270", 107: "#FFFFFF",
}


@dataclass
class RttBufferDesc:
    """Descriptor for one SEGGER RTT Up (direction=0) or Down (direction=1) ring buffer."""

    index: int
    direction: int
    name: str
    desc_addr: int
    buf_addr: int
    size: int
    wr_off: int = 0
    rd_off: int = 0
    flags: int = 0


@dataclass
class RttControlBlock:
    """Parsed SEGGER RTT Control Block metadata."""

    cb_addr: int
    max_up: int
    max_down: int
    up_buffers: list[RttBufferDesc] = field(default_factory=list)
    down_buffers: list[RttBufferDesc] = field(default_factory=list)


class RttTransport(Protocol):
    """Protocol implemented by native J-Link RTT and universal SWD ring-buffer RTT."""

    @property
    def active(self) -> bool: ...

    @property
    def mode_label(self) -> str: ...

    @property
    def control_block(self) -> RttControlBlock | None: ...

    def start(self, block_addr: int | None = None) -> RttControlBlock: ...

    def stop(self) -> None: ...

    def list_buffers(self) -> tuple[list[RttBufferDesc], list[RttBufferDesc]]: ...

    def read_up(self, buf_idx: int = 0, max_bytes: int = 16384) -> bytes: ...

    def write_down(self, buf_idx: int, data: bytes) -> int: ...


def parse_hex_addr(text: str) -> int | None:
    """Parse hex or decimal RTT address text; return None for empty/'auto'."""
    s = (text or "").strip()
    if not s or s.lower() == "auto":
        return None
    if s.lower().startswith("0x"):
        return int(s, 16)
    if any(ch in "abcdefABCDEF" for ch in s):
        return int(s, 16)
    return int(s, 0)


def resolve_rtt_symbol_addr(symbols=None, elf_path: str | Path | None = None) -> int | None:
    """Resolve ``_SEGGER_RTT`` control-block address from loaded symbols or an ELF file."""
    target_names = ("_SEGGER_RTT", "__SEGGER_RTT")
    if isinstance(symbols, dict):
        for name in target_names:
            sym = symbols.get(name)
            if sym is not None and getattr(sym, "addr", 0):
                return int(sym.addr)
    elif symbols is not None:
        for sym in symbols:
            if getattr(sym, "name", "") in target_names and getattr(sym, "addr", 0):
                return int(sym.addr)
    if elf_path:
        try:
            from .elfsyms import resolve_symbol

            for name in target_names:
                sym = resolve_symbol(elf_path, name)
                if sym is not None and sym.addr:
                    return int(sym.addr)
        except Exception:  # noqa: BLE001
            pass
    return None


def _read_cstr(read_fn: Callable[[int, int], bytes], addr: int, max_len: int = 32) -> str:
    if not addr or addr < 0x1000:
        return ""
    try:
        raw = read_fn(int(addr), max_len)
    except Exception:  # noqa: BLE001
        return ""
    if not raw:
        return ""
    nul = raw.find(b"\x00")
    if nul >= 0:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace").strip()


def _plausible_ring_desc(
    buf_addr: int,
    size: int,
    wr_off: int,
    rd_off: int,
    strict: bool,
) -> bool:
    if buf_addr == 0 or size == 0:
        return True  # Unused/unconfigured channel slot
    if size < 4 or size > 4 * 1024 * 1024:
        return False
    if wr_off >= size or rd_off >= size:
        return False
    if strict and buf_addr < 0x1000_0000:
        return False
    return True


def parse_rtt_cb(
    cb_addr: int,
    read_fn: Callable[[int, int], bytes],
    *,
    strict: bool = False,
    resolve_names: bool = True,
) -> RttControlBlock:
    """Read and validate a 32-bit SEGGER_RTT_CB control block at ``cb_addr``."""
    hdr = read_fn(int(cb_addr), 24)
    if len(hdr) < 24:
        raise RuntimeError(f"无法读取 0x{cb_addr:08X} 处的 RTT 控制块头")
    ac_id, max_up, max_down = struct.unpack("<16sII", hdr)
    if not ac_id.startswith(_RTT_MAGIC):
        raise RuntimeError(f"0x{cb_addr:08X} 处未检测到 SEGGER RTT 标识")
    if max_up > 16 or max_down > 16 or (max_up == 0 and max_down == 0):
        raise RuntimeError(f"RTT 通道数异常 (up={max_up}, down={max_down})")

    total_descs = max_up + max_down
    desc_blob = read_fn(int(cb_addr) + 24, total_descs * 24)
    if len(desc_blob) < total_descs * 24:
        raise RuntimeError("RTT 通道描述符读取不完整")

    up_buffers: list[RttBufferDesc] = []
    down_buffers: list[RttBufferDesc] = []
    valid_count = 0

    for slot in range(total_descs):
        is_up = slot < max_up
        idx = slot if is_up else (slot - max_up)
        d_addr = int(cb_addr) + 24 + slot * 24
        s_name, p_buf, sz, wr_off, rd_off, flags = struct.unpack_from("<6I", desc_blob, slot * 24)
        if not _plausible_ring_desc(p_buf, sz, wr_off, rd_off, strict=strict):
            raise RuntimeError(
                f"RTT 描述符越界 ({'Up' if is_up else 'Down'}#{idx}: p=0x{p_buf:08X}, size={sz})"
            )
        if p_buf == 0 or sz == 0:
            continue
        valid_count += 1
        default_name = ("Terminal" if idx == 0 else f"Up#{idx}") if is_up else (
            "Terminal" if idx == 0 else f"Down#{idx}"
        )
        name = _read_cstr(read_fn, s_name) if resolve_names else ""
        desc = RttBufferDesc(
            index=idx,
            direction=0 if is_up else 1,
            name=name or default_name,
            desc_addr=d_addr,
            buf_addr=p_buf,
            size=sz,
            wr_off=wr_off,
            rd_off=rd_off,
            flags=flags,
        )
        if is_up:
            up_buffers.append(desc)
        else:
            down_buffers.append(desc)

    if valid_count == 0:
        raise RuntimeError(f"0x{cb_addr:08X} 处 RTT 控制块尚未初始化有效环形缓冲区")

    return RttControlBlock(
        cb_addr=int(cb_addr),
        max_up=int(max_up),
        max_down=int(max_down),
        up_buffers=up_buffers,
        down_buffers=down_buffers,
    )


def scan_rtt_cb(
    read_fn: Callable[[int, int], bytes],
    ranges: Iterable[tuple[int, int]] | None = None,
    chunk_size: int = 4096,
) -> int | None:
    """Scan SRAM windows for a valid ``SEGGER RTT`` control block and return its address."""
    scan_ranges = list(ranges) if ranges is not None else list(DEFAULT_RTT_SCAN_RANGES)
    step_chunk = max(256, int(chunk_size))
    needle = _RTT_MAGIC

    for base, total_len in scan_ranges:
        off = 0
        overlap = 16
        while off < total_len:
            cur_addr = int(base) + off
            want = min(step_chunk + overlap, int(total_len) - off)
            try:
                blob = read_fn(cur_addr, want)
            except Exception:  # noqa: BLE001
                break  # Reached end of implemented SRAM bank
            if not blob:
                break
            search_from = 0
            while True:
                hit = blob.find(needle, search_from)
                if hit < 0 or hit >= min(len(blob), step_chunk):
                    break
                cand = cur_addr + hit
                try:
                    parse_rtt_cb(cand, read_fn, strict=True, resolve_names=False)
                    return cand
                except Exception:  # noqa: BLE001
                    pass
                search_from = hit + 1
            if len(blob) < want:
                break
            off += step_chunk
    return None


class SwdRttTransport:
    """Universal RTT transport built atop any probe's SWD memory read/write primitives."""

    def __init__(
        self,
        read_fn: Callable[[int, int], bytes],
        write_fn: Callable[[int, bytes], None],
        *,
        probe_hint: str = "SWD",
        scan_ranges: Iterable[tuple[int, int]] | None = None,
    ) -> None:
        self._read = read_fn
        self._write = write_fn
        self._probe_hint = probe_hint or "SWD"
        self._scan_ranges = list(scan_ranges) if scan_ranges is not None else None
        self._active = False
        self._cb: RttControlBlock | None = None
        self._up_map: dict[int, RttBufferDesc] = {}
        self._down_map: dict[int, RttBufferDesc] = {}

    @property
    def active(self) -> bool:
        return self._active

    @property
    def mode_label(self) -> str:
        return f"SWD 通用环形缓冲 ({self._probe_hint})"

    @property
    def control_block(self) -> RttControlBlock | None:
        return self._cb

    def start(self, block_addr: int | None = None) -> RttControlBlock:
        addr = int(block_addr) if block_addr is not None else scan_rtt_cb(self._read, self._scan_ranges)
        if addr is None:
            raise RuntimeError(
                "未自动扫描到 SEGGER RTT 控制块：请加载包含 _SEGGER_RTT 符号的 .elf，或手动输入控制块地址"
            )
        cb = parse_rtt_cb(addr, self._read, strict=False, resolve_names=True)
        self._cb = cb
        self._up_map = {b.index: b for b in cb.up_buffers}
        self._down_map = {b.index: b for b in cb.down_buffers}
        self._active = True
        return cb

    def stop(self) -> None:
        self._active = False

    def list_buffers(self) -> tuple[list[RttBufferDesc], list[RttBufferDesc]]:
        if self._cb is None:
            return [], []
        return list(self._cb.up_buffers), list(self._cb.down_buffers)

    def read_up(self, buf_idx: int = 0, max_bytes: int = 16384) -> bytes:
        if not self._active:
            return b""
        desc = self._up_map.get(int(buf_idx))
        if desc is None or desc.size < 2:
            return b""

        ptrs = self._read(desc.desc_addr + 12, 8)
        if len(ptrs) < 8:
            return b""
        wr_off, rd_off = struct.unpack("<II", ptrs)
        sz = desc.size
        if wr_off >= sz or rd_off >= sz or wr_off == rd_off:
            return b""

        avail = (wr_off - rd_off) if wr_off > rd_off else (sz - rd_off + wr_off)
        n = min(avail, max(1, int(max_bytes)))
        if rd_off + n <= sz:
            data = self._read(desc.buf_addr + rd_off, n)
        else:
            first_n = sz - rd_off
            part1 = self._read(desc.buf_addr + rd_off, first_n)
            part2 = self._read(desc.buf_addr, n - first_n) if len(part1) == first_n else b""
            data = part1 + part2
        if not data:
            return b""

        actual = min(n, len(data))
        new_rd = (rd_off + actual) % sz
        # Commit RdOff only after reading ring data so target never overwrites unread bytes
        self._write(desc.desc_addr + 16, struct.pack("<I", new_rd))
        desc.wr_off = wr_off
        desc.rd_off = new_rd
        return data[:actual]

    def write_down(self, buf_idx: int, data: bytes) -> int:
        if not self._active:
            raise RuntimeError("RTT 尚未启动")
        if not data:
            return 0
        desc = self._down_map.get(int(buf_idx))
        if desc is None or desc.size < 2:
            raise RuntimeError(f"Down 通道 #{buf_idx} 不存在")

        ptrs = self._read(desc.desc_addr + 12, 8)
        if len(ptrs) < 8:
            raise RuntimeError("无法读取 Down 通道指针")
        wr_off, rd_off = struct.unpack("<II", ptrs)
        sz = desc.size
        if wr_off >= sz or rd_off >= sz:
            raise RuntimeError(f"Down#{buf_idx} 环形指针异常 (wr={wr_off}, rd={rd_off}, size={sz})")

        free = (sz - wr_off + rd_off - 1) if wr_off >= rd_off else (rd_off - wr_off - 1)
        if free <= 0:
            return 0
        n = min(len(data), free)
        payload = data[:n]
        if wr_off + n <= sz:
            self._write(desc.buf_addr + wr_off, payload)
        else:
            first_n = sz - wr_off
            self._write(desc.buf_addr + wr_off, payload[:first_n])
            self._write(desc.buf_addr, payload[first_n:])

        new_wr = (wr_off + n) % sz
        # Publish WrOff after writing ring bytes so firmware sees valid data immediately
        self._write(desc.desc_addr + 12, struct.pack("<I", new_wr))
        desc.wr_off = new_wr
        desc.rd_off = rd_off
        return n


class JLinkRttTransport:
    """Native J-Link DLL RTT terminal transport using ``JLINK_RTTERMINAL_*``."""

    def __init__(self, backend) -> None:
        self._backend = backend
        self._active = False
        self._cb: RttControlBlock | None = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def mode_label(self) -> str:
        return "J-Link 硬件原生 RTT"

    @property
    def control_block(self) -> RttControlBlock | None:
        return self._cb

    def start(self, block_addr: int | None = None) -> RttControlBlock:
        self._backend.rtt_start(block_addr)
        up_raw, down_raw = self._backend.rtt_list_buffers()
        up_buffers = [
            RttBufferDesc(
                index=int(item["index"]),
                direction=0,
                name=str(item.get("name") or f"Up#{item['index']}"),
                desc_addr=0,
                buf_addr=0,
                size=int(item.get("size", 0)),
                flags=int(item.get("flags", 0)),
            )
            for item in up_raw
        ]
        down_buffers = [
            RttBufferDesc(
                index=int(item["index"]),
                direction=1,
                name=str(item.get("name") or f"Down#{item['index']}"),
                desc_addr=0,
                buf_addr=0,
                size=int(item.get("size", 0)),
                flags=int(item.get("flags", 0)),
            )
            for item in down_raw
        ]
        self._cb = RttControlBlock(
            cb_addr=int(block_addr or 0),
            max_up=len(up_buffers),
            max_down=len(down_buffers),
            up_buffers=up_buffers,
            down_buffers=down_buffers,
        )
        self._active = True
        return self._cb

    def stop(self) -> None:
        self._active = False
        try:
            self._backend.rtt_stop()
        except Exception:  # noqa: BLE001
            pass

    def list_buffers(self) -> tuple[list[RttBufferDesc], list[RttBufferDesc]]:
        if not self._active:
            return [], []
        up_raw, down_raw = self._backend.rtt_list_buffers()
        up_list = [
            RttBufferDesc(
                index=int(d["index"]),
                direction=0,
                name=str(d.get("name") or f"Up#{d['index']}"),
                desc_addr=0,
                buf_addr=0,
                size=int(d.get("size", 0)),
                flags=int(d.get("flags", 0)),
            )
            for d in up_raw
        ]
        down_list = [
            RttBufferDesc(
                index=int(d["index"]),
                direction=1,
                name=str(d.get("name") or f"Down#{d['index']}"),
                desc_addr=0,
                buf_addr=0,
                size=int(d.get("size", 0)),
                flags=int(d.get("flags", 0)),
            )
            for d in down_raw
        ]
        if self._cb is not None:
            self._cb.up_buffers = up_list
            self._cb.down_buffers = down_list
        return up_list, down_list

    def read_up(self, buf_idx: int = 0, max_bytes: int = 16384) -> bytes:
        if not self._active:
            return b""
        return self._backend.rtt_read(int(buf_idx), int(max_bytes))

    def write_down(self, buf_idx: int, data: bytes) -> int:
        if not self._active:
            raise RuntimeError("RTT 尚未启动")
        return self._backend.rtt_write(int(buf_idx), data)


def create_rtt_transport(backend) -> RttTransport:
    """Create the best available RTT transport for ``backend`` (native J-Link vs universal SWD)."""
    target = getattr(backend, "_active", None) or backend
    if callable(getattr(target, "rtt_start", None)) and callable(getattr(target, "rtt_read", None)):
        return JLinkRttTransport(target)
    tag = str(getattr(target, "probe_tag", "") or getattr(target, "probe_info", "") or "SWD")
    return SwdRttTransport(target.read, target.write, probe_hint=tag)


# ---------------------------------------------------------------------------
# ANSI SGR parser for rich terminal log rendering
# ---------------------------------------------------------------------------

@dataclass
class AnsiStyleState:
    """Persistent ANSI SGR text attributes across streamed RTT chunks."""

    fg: str | None = None
    bg: str | None = None
    bold: bool = False
    dim: bool = False
    pending_esc: str = ""


def _xterm_256_color(idx: int) -> str:
    idx = max(0, min(255, int(idx)))
    if idx < 16:
        if idx < 8:
            return _ANSI_16_FG_DARK[30 + idx]
        return _ANSI_16_FG_DARK[90 + (idx - 8)]
    if idx >= 232:
        v = 8 + (idx - 232) * 10
        return f"#{v:02x}{v:02x}{v:02x}"
    idx -= 16
    r = (idx // 36) % 6
    g = (idx // 6) % 6
    b = idx % 6
    lut = (0, 95, 135, 175, 215, 255)
    return f"#{lut[r]:02x}{lut[g]:02x}{lut[b]:02x}"


def _apply_sgr_params(state: AnsiStyleState, params_str: str, is_dark: bool) -> None:
    palette = _ANSI_16_FG_DARK if is_dark else _ANSI_16_FG_LIGHT
    if not params_str:
        codes = [0]
    else:
        codes = [int(p) if p.isdigit() else 0 for p in params_str.split(";")]
    i = 0
    while i < len(codes):
        c = codes[i]
        if c == 0:
            state.fg = None
            state.bg = None
            state.bold = False
            state.dim = False
        elif c == 1:
            state.bold = True
        elif c == 2:
            state.dim = True
        elif c == 22:
            state.bold = False
            state.dim = False
        elif c == 39:
            state.fg = None
        elif c == 49:
            state.bg = None
        elif c in palette:
            state.fg = palette[c]
        elif c in _ANSI_16_BG:
            state.bg = _ANSI_16_BG[c]
        elif c in (38, 48) and i + 1 < len(codes):
            is_fg = c == 38
            mode = codes[i + 1]
            if mode == 5 and i + 2 < len(codes):
                col = _xterm_256_color(codes[i + 2])
                if is_fg:
                    state.fg = col
                else:
                    state.bg = col
                i += 2
            elif mode == 2 and i + 4 < len(codes):
                r, g, b = (max(0, min(255, codes[i + k])) for k in (2, 3, 4))
                col = f"#{r:02x}{g:02x}{b:02x}"
                if is_fg:
                    state.fg = col
                else:
                    state.bg = col
                i += 4
        i += 1


def parse_ansi_segments(
    text: str,
    state: AnsiStyleState | None = None,
    *,
    is_dark: bool = True,
) -> list[tuple[str, str | None, str | None, bool, bool]]:
    """Split ``text`` into styled segments ``[(slice, fg, bg, bold, dim), ...]`` preserving ESC state."""
    st = state if state is not None else AnsiStyleState()
    s = (st.pending_esc + (text or "")).replace("\r\n", "\n").replace("\r", "")
    st.pending_esc = ""

    # Hold incomplete trailing ESC / CSI sequence until next chunk arrives
    esc_pos = s.rfind("\x1b")
    if esc_pos >= 0 and len(s) - esc_pos <= 32:
        tail = s[esc_pos:]
        if len(tail) == 1 or (tail.startswith("\x1b[") and not _CSI_RE.match(tail)):
            st.pending_esc = tail
            s = s[:esc_pos]

    s = _NON_SGR_ESC_RE.sub("", s)
    out: list[tuple[str, str | None, str | None, bool, bool]] = []
    pos = 0
    for m in _CSI_RE.finditer(s):
        if m.start() > pos:
            out.append((s[pos : m.start()], st.fg, st.bg, st.bold, st.dim))
        if m.group(2) == "m":
            _apply_sgr_params(st, m.group(1), is_dark=is_dark)
        pos = m.end()
    if pos < len(s):
        out.append((s[pos:], st.fg, st.bg, st.bold, st.dim))
    return out


# ---------------------------------------------------------------------------
# High-speed binary telemetry decoder (JustFloat / Fixed struct frames)
# ---------------------------------------------------------------------------

class RttStreamDecoder:
    """Streaming binary frame decoder for RTT waveform/telemetry Up channels.

    Supports:
      - ``"justfloat"``: VOFA+ JustFloat frames (``N * float32`` LE + ``00 00 80 7F`` tail).
      - ``"fixed"``: Fixed-width binary frames (``[sync_header] + N * scalar_dtype`` LE).
    """

    MAX_BUFFER_BYTES = 256 * 1024

    def __init__(
        self,
        protocol: str = "justfloat",
        *,
        channels: int = 0,
        dtype: str = "f32",
        sync_header: bytes = b"",
    ) -> None:
        self.protocol = (protocol or "justfloat").strip().lower()
        self.channels = max(0, int(channels))
        self.dtype = (dtype or "f32").strip().lower()
        if self.dtype not in _FIXED_DTYPE_FORMATS:
            self.dtype = "f32"
        self.sync_header = bytes(sync_header or b"")
        self._buf = bytearray()
        self._detected_channels = self.channels if self.channels > 0 else 0
        self._locked_channels = self.channels > 0
        self.total_frames = 0
        self.total_bytes = 0
        self.dropped_bytes = 0

    @property
    def active_channels(self) -> int:
        if self.protocol == "fixed":
            return max(1, self.channels or 1)
        return self.channels if self.channels > 0 else self._detected_channels

    def configure(
        self,
        *,
        protocol: str | None = None,
        channels: int | None = None,
        dtype: str | None = None,
        sync_header: bytes | None = None,
    ) -> None:
        if protocol is not None:
            self.protocol = (protocol or "justfloat").strip().lower()
        if channels is not None:
            self.channels = max(0, int(channels))
            self._detected_channels = self.channels
        if dtype is not None and dtype.strip().lower() in _FIXED_DTYPE_FORMATS:
            self.dtype = dtype.strip().lower()
        if sync_header is not None:
            self.sync_header = bytes(sync_header)
        self.reset()

    def reset(self) -> None:
        self._buf.clear()
        self._detected_channels = self.channels if self.channels > 0 else 0
        self._locked_channels = self.channels > 0

    def feed(self, chunk: bytes) -> list[tuple[list[float], bytes]]:
        """Feed raw RTT bytes and return decoded ``[(values, raw_payload), ...]`` frames."""
        if not chunk:
            return []
        self.total_bytes += len(chunk)
        self._buf.extend(chunk)
        if self.protocol == "fixed":
            frames = self._drain_fixed()
        else:
            frames = self._drain_justfloat()
        self.total_frames += len(frames)
        if len(self._buf) > self.MAX_BUFFER_BYTES:
            drop = len(self._buf) - 16384
            del self._buf[:drop]
            self.dropped_bytes += drop
        return frames

    def _drain_justfloat(self) -> list[tuple[list[float], bytes]]:
        frames: list[tuple[list[float], bytes]] = []
        buf = self._buf
        pos = 0

        while True:
            tail = buf.find(_JUSTFLOAT_TAIL, pos)
            if tail < 0:
                break

            if self.channels > 0:
                payload_len = self.channels * 4
                nch = self.channels
                if tail - pos < payload_len:
                    # Mid-stream fragment before first aligned JustFloat tail
                    self.dropped_bytes += (tail + 4) - pos
                    pos = tail + 4
                    continue
                if tail - pos > payload_len:
                    self.dropped_bytes += (tail - payload_len) - pos
                start = tail - payload_len
            else:
                # Auto-detect channel count N; verify against subsequent frame to reject head fragments
                span = tail - pos
                if self._detected_channels == 0:
                    next_tail = buf.find(_JUSTFLOAT_TAIL, tail + 4)
                    if next_tail >= 0:
                        span2 = next_tail - (tail + 4)
                        if span != span2 and 4 <= span2 <= 256 and span2 % 4 == 0:
                            # Skip initial truncated fragment up to first tail
                            self.dropped_bytes += (tail + 4) - pos
                            pos = tail + 4
                            continue
                if self._detected_channels > 0:
                    exp_len = self._detected_channels * 4
                    if span == exp_len:
                        self._locked_channels = True
                        start = pos
                        payload_len = exp_len
                        nch = self._detected_channels
                    elif not self._locked_channels and 4 <= span <= 256 and span % 4 == 0:
                        start = pos
                        payload_len = span
                        nch = span // 4
                        self._detected_channels = nch
                    elif self._locked_channels and span > exp_len:
                        self.dropped_bytes += (tail - exp_len) - pos
                        start = tail - exp_len
                        payload_len = exp_len
                        nch = self._detected_channels
                    elif 4 <= span <= 256 and span % 4 == 0:
                        # Target firmware reconfigured channel count; resync cleanly
                        start = pos
                        payload_len = span
                        nch = span // 4
                        self._detected_channels = nch
                        self._locked_channels = False
                    else:
                        self.dropped_bytes += (tail + 4) - pos
                        pos = tail + 4
                        continue
                else:
                    if span <= 0 or span % 4 != 0 or span > 256:
                        self.dropped_bytes += (tail + 4) - pos
                        pos = tail + 4
                        continue
                    start = pos
                    payload_len = span
                    nch = span // 4
                    self._detected_channels = nch
                    self._locked_channels = False

            raw = bytes(buf[start : start + payload_len])
            vals = list(struct.unpack(f"<{nch}f", raw))
            frames.append((vals, raw))
            pos = tail + 4

        if pos > 0:
            del buf[:pos]
        return frames

    def _drain_fixed(self) -> list[tuple[list[float], bytes]]:
        fmt_ch, elem_sz = _FIXED_DTYPE_FORMATS[self.dtype]
        nch = max(1, self.channels or 1)
        payload_len = nch * elem_sz
        hdr = self.sync_header
        hdr_len = len(hdr)
        stride = hdr_len + payload_len
        unpack_fmt = f"<{nch}{fmt_ch}"

        frames: list[tuple[list[float], bytes]] = []
        buf = self._buf
        pos = 0
        total = len(buf)

        if hdr_len > 0:
            while total - pos >= stride:
                hit = buf.find(hdr, pos)
                if hit < 0:
                    keep = max(0, hdr_len - 1)
                    if total - keep > pos:
                        self.dropped_bytes += (total - keep) - pos
                        pos = total - keep
                    break
                if hit > pos:
                    self.dropped_bytes += hit - pos
                    pos = hit
                if total - pos < stride:
                    break
                raw = bytes(buf[pos + hdr_len : pos + stride])
                vals = [float(v) for v in struct.unpack(unpack_fmt, raw)]
                frames.append((vals, raw))
                pos += stride
        else:
            while total - pos >= payload_len:
                raw = bytes(buf[pos : pos + payload_len])
                vals = [float(v) for v in struct.unpack(unpack_fmt, raw)]
                frames.append((vals, raw))
                pos += payload_len

        if pos > 0:
            del buf[:pos]
        return frames
