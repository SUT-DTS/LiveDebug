"""Comprehensive unit and UI integration tests for #26 multi-probe support."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import socketserver
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from live_debug.backend import ReadRegion
from live_debug.core import load_project_file, save_project_file
from live_debug.probes import (
    GdbRspClient,
    GdbServerBackend,
    MultiProbeRouterBackend,
    OpenOCDBackend,
    ProbeDeviceInfo,
    ProbeRsBackend,
    PyOCDBackend,
    STLinkGdbServerBackend,
    create_probe_backend,
    discover_connected_probes,
    normalize_probe_id,
    probe_display_name,
    resolve_openocd_target_script,
    resolve_probe_rs_chip,
)
from live_debug.qt_app import LiveDebugMainWindow
from live_debug.qt_dialogs import TargetPopover
from live_debug.qt_theme import FrostedMenu


def _build_minimal_arm_elf(path: Path, symbols: list[tuple[str, int, int]]) -> Path:
    """Create a minimal valid 32-bit little-endian ARM ELF containing ``.symtab`` objects."""
    shstr_parts = [b"\x00"]
    str_parts = [b"\x00"]

    def _add_str(buf: list[bytes], s: str) -> int:
        off = sum(len(x) for x in buf)
        buf.append(s.encode("ascii") + b"\x00")
        return off

    sh_null_name = 0
    sh_strtab_name = _add_str(shstr_parts, ".strtab")
    sh_symtab_name = _add_str(shstr_parts, ".symtab")
    sh_shstrtab_name = _add_str(shstr_parts, ".shstrtab")
    sh_data_name = _add_str(shstr_parts, ".data")

    sym_entries = [struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0)]
    for name, addr, sz in symbols:
        nm_off = _add_str(str_parts, name)
        # st_info = (STB_GLOBAL << 4) | STT_OBJECT (0x11), st_shndx = 4 (.data)
        sym_entries.append(struct.pack("<IIIBBH", nm_off, addr & 0xFFFFFFFF, sz, 0x11, 0, 4))

    strtab_data = b"".join(str_parts)
    symtab_data = b"".join(sym_entries)
    shstrtab_data = b"".join(shstr_parts)

    ehdr_size = 52
    off_str = ehdr_size
    off_sym = off_str + len(strtab_data)
    off_sym_pad = (off_sym + 3) & ~3
    pad_sym = b"\x00" * (off_sym_pad - off_sym)
    off_shstr = off_sym_pad + len(symtab_data)
    off_shdrs = (off_shstr + len(shstrtab_data) + 3) & ~3
    pad_shdrs = b"\x00" * (off_shdrs - (off_shstr + len(shstrtab_data)))

    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
        2,      # ET_EXEC
        40,     # EM_ARM
        1,      # EV_CURRENT
        0x08000101,
        0,      # e_phoff
        off_shdrs,
        0,
        ehdr_size,
        0, 0,
        40,     # e_shentsize
        5,      # e_shnum: null, .strtab, .symtab, .shstrtab, .data
        3,      # e_shstrndx
    )

    sh_null = struct.pack("<10I", sh_null_name, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_str = struct.pack("<10I", sh_strtab_name, 3, 0, 0, off_str, len(strtab_data), 0, 0, 1, 0)
    sh_sym = struct.pack("<10I", sh_symtab_name, 2, 0, 0, off_sym_pad, len(symtab_data), 1, 1, 4, 16)
    sh_shstr = struct.pack("<10I", sh_shstrtab_name, 3, 0, 0, off_shstr, len(shstrtab_data), 0, 0, 1, 0)
    sh_data = struct.pack("<10I", sh_data_name, 8, 3, 0x20000000, 0, 0x1000, 0, 0, 4, 0)

    blob = ehdr + strtab_data + pad_sym + symtab_data + shstrtab_data + pad_shdrs + sh_null + sh_str + sh_sym + sh_shstr + sh_data
    path.write_bytes(blob)
    return path


class _MockTargetMemory:
    """In-memory Cortex-M RAM + SCB + CoreDebug state backing both OpenOCD & GDB mock servers."""

    def __init__(self) -> None:
        self.mem: bytearray = bytearray(0x20000)
        self.base_sram = 0x2000_0000
        self.scb = bytearray(64)
        self.core_regs: dict[str, int] = {
            **{f"R{i}": i for i in range(13)},
            "SP": 0x2000_2000,
            "LR": 0xFFFFFFFD,
            "PC": 0x0800_1234,
            "xPSR": 0x6100_0003,
            "MSP": 0x2000_4000,
            "PSP": 0x2000_2000,
            "CONTROL": 0x02,
            "PRIMASK": 0x00,
            "FAULTMASK": 0x00,
            "BASEPRI": 0x00,
        }
        self.halted = False
        self.dcrsr = 0
        self.dcrdr = 0
        self.demcr = 0
        self.resets: list[bool] = []
        # Populate PSP stacked frame (R0..R3, R12, LR, PC, xPSR) + SCB BFSR PRECISERR fault
        struct.pack_into("<I", self.scb, 0x28, 0x0000_8200)  # CFSR: BFARVALID | PRECISERR
        struct.pack_into("<I", self.scb, 0x2C, 0x4000_0000)  # HFSR: FORCED
        struct.pack_into("<I", self.scb, 0x38, 0x4002_3800)  # BFAR
        psp_off = self.core_regs["PSP"] - self.base_sram
        struct.pack_into(
            "<8I",
            self.mem,
            psp_off,
            0x11, 0x22, 0x33, 0x44, 0x55, 0x0800_1050, 0x0800_1234, 0x6100_0200,
        )

    def read(self, addr: int, size: int) -> bytes:
        if 0x2000_0000 <= addr < 0x2000_0000 + len(self.mem):
            off = addr - 0x2000_0000
            return bytes(self.mem[off : off + size]).ljust(size, b"\x00")
        if 0xE000_ED00 <= addr < 0xE000_ED40:
            off = addr - 0xE000_ED00
            return bytes(self.scb[off : off + size]).ljust(size, b"\x00")
        if addr == 0xE000_EDF0 and size == 4:
            val = (1 << 16) | ((1 << 17) if self.halted else 0) | 1
            return struct.pack("<I", val)
        if addr == 0xE000_EDF8 and size == 4:
            return struct.pack("<I", self.dcrdr & 0xFFFFFFFF)
        if addr == 0xE000_EDFC and size == 4:
            return struct.pack("<I", self.demcr & 0xFFFFFFFF)
        return b"\x00" * size

    def write(self, addr: int, data: bytes) -> None:
        if 0x2000_0000 <= addr < 0x2000_0000 + len(self.mem):
            off = addr - 0x2000_0000
            self.mem[off : off + len(data)] = data
            return
        if addr == 0xE000_EDF0 and len(data) == 4:
            val = struct.unpack("<I", data)[0]
            if (val >> 16) == 0xA05F:
                self.halted = bool(val & 0x2)
            return
        if addr == 0xE000_EDF4 and len(data) == 4:
            sel = struct.unpack("<I", data)[0] & 0x1F
            self.dcrsr = sel
            if sel <= 12:
                self.dcrdr = self.core_regs[f"R{sel}"]
            elif sel == 13:
                self.dcrdr = self.core_regs["SP"]
            elif sel == 14:
                self.dcrdr = self.core_regs["LR"]
            elif sel == 15:
                self.dcrdr = self.core_regs["PC"]
            elif sel == 16:
                self.dcrdr = self.core_regs["xPSR"]
            elif sel == 17:
                self.dcrdr = self.core_regs["MSP"]
            elif sel == 18:
                self.dcrdr = self.core_regs["PSP"]
            elif sel == 20:
                self.dcrdr = (
                    (self.core_regs["CONTROL"] << 24)
                    | (self.core_regs["FAULTMASK"] << 16)
                    | (self.core_regs["BASEPRI"] << 8)
                    | (self.core_regs["PRIMASK"])
                )
            return
        if addr == 0xE000_EDFC and len(data) == 4:
            self.demcr = struct.unpack("<I", data)[0]
            return
        if addr == 0xE000_ED0C and len(data) == 4:
            val = struct.unpack("<I", data)[0]
            if (val >> 16) == 0x05FA and (val & 0x4):
                halt_req = bool(self.demcr & 0x1)
                self.resets.append(halt_req)
                self.halted = halt_req


class _OpenOCDTclHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: _OpenOCDTclServer = self.server  # type: ignore[assignment]
        buf = bytearray()
        while True:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            while b"\x1a" in buf:
                idx = buf.find(b"\x1a")
                script = bytes(buf[:idx]).decode("utf-8", errors="replace")
                del buf[: idx + 1]
                reply = state.eval_script(script)
                self.request.sendall(reply.encode("utf-8") + b"\x1a")


class _OpenOCDTclServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, target: _MockTargetMemory, legacy_011: bool = False) -> None:
        self.target = target
        self.legacy_011 = legacy_011
        self.commands_seen: list[str] = []
        self._ld_p_expr = ""
        super().__init__(("127.0.0.1", 0), _OpenOCDTclHandler)

    def _eval_batched_reads(self, expr: str) -> str:
        import re

        calls = re.findall(r"read_memory\s+(0x[0-9a-fA-F]+|\d+)\s+(\d+)\s+(\d+)", expr)
        chunks: list[str] = []
        for a_s, w_s, c_s in calls:
            addr, width, cnt = int(a_s, 0), int(w_s), int(c_s)
            raw = self.target.read(addr, cnt * (width // 8))
            fmt = {32: "<I", 16: "<H", 8: "<B"}[width]
            step = width // 8
            vals = [f"0x{struct.unpack_from(fmt, raw, i * step)[0]:X}" for i in range(cnt)]
            chunks.append(",".join(vals))
        return "OK:" + "|".join(chunks)

    def eval_script(self, script: str) -> str:
        self.commands_seen.append(script)
        s = script.strip()
        if s == "shutdown":
            return ""
        # Handle batched read_memory script used by OpenOCDBackend.read_regions
        if s.startswith("if {[catch { set _out [list];"):
            return self._eval_batched_reads(s)

        # Unwrap our `if {[catch { ... } _ld_r]}` wrapper
        import re

        m_cap = re.search(r"capture \{\s*(.*?)\s*\} \} _ld_r", s)
        m_chk = re.search(r"catch \{\s*(.*?)\s*\} _ld_r", s)
        inner = m_cap.group(1) if m_cap else (m_chk.group(1) if m_chk else s)
        is_cap = bool(m_cap)

        if inner.startswith("proc _ld_p "):
            if self.legacy_011:
                return 'ERR:invalid command name "read_memory"'
            self._ld_p_expr = inner
            return "OK:"
        if inner == "_ld_p":
            if not self._ld_p_expr:
                return 'ERR:invalid command name "_ld_p"'
            return self._eval_batched_reads(self._ld_p_expr)

        if inner == "target current":
            return "OK:stm32h7x.cpu"
        if inner.startswith('expr {[llength [info commands "'):
            return "OK:1"
        if "curstate" in inner:
            return "OK:" + ("halted" if self.target.halted else "running")
        if inner == "halt":
            self.target.halted = True
            return "OK:"
        if inner == "resume":
            self.target.halted = False
            return "OK:"
        if inner == "reset halt":
            self.target.resets.append(True)
            self.target.halted = True
            return "OK:"
        if inner == "reset run":
            self.target.resets.append(False)
            self.target.halted = False
            return "OK:"

        if "read_memory" in inner:
            if self.legacy_011:
                return 'ERR:invalid command name "read_memory"'
            m_rm = re.search(r"read_memory\s+(0x[0-9a-fA-F]+|\d+)\s+(\d+)\s+(\d+)", inner)
            assert m_rm is not None
            addr, width, cnt = int(m_rm.group(1), 0), int(m_rm.group(2)), int(m_rm.group(3))
            raw = self.target.read(addr, cnt * (width // 8))
            fmt = {32: "<I", 16: "<H", 8: "<B"}[width]
            step = width // 8
            vals = [f"0x{struct.unpack_from(fmt, raw, i * step)[0]:X}" for i in range(cnt)]
            return "OK:" + " ".join(vals)

        if "write_memory" in inner:
            if self.legacy_011:
                return 'ERR:invalid command name "write_memory"'
            m_wm = re.search(r"write_memory\s+(0x[0-9a-fA-F]+|\d+)\s+(\d+)\s+\{([^}]*)\}", inner)
            assert m_wm is not None
            addr, width = int(m_wm.group(1), 0), int(m_wm.group(2))
            vals = [int(t, 0) for t in m_wm.group(3).split() if t]
            fmt = {32: "<I", 16: "<H", 8: "<B"}[width]
            blob = b"".join(struct.pack(fmt, v) for v in vals)
            self.target.write(addr, blob)
            return "OK:"

        if "get_reg" in inner:
            if self.legacy_011:
                return 'ERR:invalid command name "get_reg"'
            m_gr = re.search(r"get_reg\s+\{([^}]*)\}", inner)
            assert m_gr is not None
            parts = []
            for nm in m_gr.group(1).split():
                canon = nm.upper() if nm != "xpsr" else "xPSR"
                if canon in self.target.core_regs:
                    parts.append(f"{nm} 0x{self.target.core_regs[canon]:08x}")
            return "OK:" + " ".join(parts)

        if inner == "reg" and is_cap:
            lines = [
                f"(0) r0 (/32): 0x{self.target.core_regs['R0']:08x}",
                f"(15) pc (/32): 0x{self.target.core_regs['PC']:08x}",
                f"(16) xpsr (/32): 0x{self.target.core_regs['xPSR']:08x}",
            ]
            return "OK:" + "\n".join(lines) + "\n"

        # Legacy 0.11 mdw/mdh/mdb & mww/mwh/mwb commands
        m_md = re.search(r"(mdw|mdh|mdb)\s+(0x[0-9a-fA-F]+|\d+)\s+(\d+)", inner)
        if m_md:
            cmd, addr_s, cnt_s = m_md.group(1), m_md.group(2), m_md.group(3)
            width = {"mdw": 32, "mdh": 16, "mdb": 8}[cmd]
            addr, cnt = int(addr_s, 0), int(cnt_s)
            step = width // 8
            raw = self.target.read(addr, cnt * step)
            fmt = {32: "<I", 16: "<H", 8: "<B"}[width]
            hexf = {32: "08x", 16: "04x", 8: "02x"}[width]
            toks = [f"{struct.unpack_from(fmt, raw, i * step)[0]:{hexf}}" for i in range(cnt)]
            return f"OK:0x{addr:08x}: " + " ".join(toks) + "\n"

        m_mw = re.search(r"(mww|mwh|mwb)\s+(0x[0-9a-fA-F]+|\d+)\s+(0x[0-9a-fA-F]+|\d+)", inner)
        if m_mw:
            cmd, addr_s, val_s = m_mw.group(1), m_mw.group(2), m_mw.group(3)
            addr, val = int(addr_s, 0), int(val_s, 0)
            fmt = {"mww": "<I", "mwh": "<H", "mwb": "<B"}[cmd]
            self.target.write(addr, struct.pack(fmt, val))
            return "OK:"

        return "OK:"


class _GdbMockHandler(socketserver.BaseRequestHandler):
    @staticmethod
    def _send_pkt(sock: socket.socket, body: bytes) -> None:
        cksum = f"{sum(body) & 0xFF:02x}".encode("ascii")
        sock.sendall(b"$" + body + b"#" + cksum)

    def handle(self) -> None:
        srv: _GdbMockServer = self.server  # type: ignore[assignment]
        buf = bytearray()
        no_ack = False
        while True:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            while buf:
                if buf[0] in (0x2B, 0x2D, 0x0A, 0x0D):
                    del buf[0]
                    continue
                if buf[0] == 0x03:
                    del buf[0]
                    srv.target.halted = True
                    continue
                s_idx = buf.find(b"$")
                if s_idx < 0:
                    buf.clear()
                    break
                h_idx = buf.find(b"#", s_idx + 1)
                if h_idx < 0 or len(buf) < h_idx + 3:
                    break
                raw_body = bytes(buf[s_idx + 1 : h_idx])
                del buf[: h_idx + 3]
                if not no_ack:
                    self.request.sendall(b"+")
                replies, enable_no_ack = srv.handle_packet(raw_body)
                for r in replies:
                    self._send_pkt(self.request, r)
                if enable_no_ack:
                    no_ack = True


class _GdbMockServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, target: _MockTargetMemory, *, provide_xml: bool = True, reject_X: bool = False) -> None:
        self.target = target
        self.provide_xml = provide_xml
        self.reject_X = reject_X
        self.saw_no_ack = False
        super().__init__(("127.0.0.1", 0), _GdbMockHandler)

    @staticmethod
    def _unescape_bin(data: bytes) -> bytes:
        out = bytearray()
        i = 0
        while i < len(data):
            if data[i] == 0x7D and i + 1 < len(data):
                out.append(data[i + 1] ^ 0x20)
                i += 2
            else:
                out.append(data[i])
                i += 1
        return bytes(out)

    def handle_packet(self, raw_body: bytes) -> tuple[list[bytes], bool]:
        if raw_body == b"D":
            return ([], False)
        text = raw_body.decode("latin-1")
        if text.startswith("qSupported"):
            feats = "PacketSize=400;QStartNoAckMode+"
            if self.provide_xml:
                feats += ";qXfer:features:read+"
            return ([feats.encode("ascii")], False)
        if text == "QStartNoAckMode":
            self.saw_no_ack = True
            return ([b"OK"], True)
        if text.startswith("qXfer:features:read:target.xml"):
            # Intentionally omit xmlns:xi to verify our parser sanitizes unbound prefix!
            xml = (
                '<target version="1.0">'
                '<feature name="org.gnu.gdb.arm.m-profile">'
                '<reg name="r0" bitsize="32" regnum="0"/>'
                '<reg name="pc" bitsize="32" regnum="15"/>'
                '<reg name="xpsr" bitsize="32" regnum="16"/>'
                '</feature>'
                '<xi:include href="arm-m-sys.xml"/>'
                '</target>'
            )
            return ([("l" + xml).encode("utf-8")], False)
        if text.startswith("qXfer:features:read:arm-m-sys.xml"):
            xml = (
                '<feature name="org.gnu.gdb.arm.m-system">'
                '<reg name="msp" bitsize="32" regnum="17"/>'
                '</feature>'
            )
            return ([("l" + xml).encode("utf-8")], False)
        if text.startswith("m"):
            addr_s, sz_s = text[1:].split(",", 1)
            addr, sz = int(addr_s, 16), int(sz_s, 16)
            data = self.target.read(addr, sz)
            # Compress long trailing zero runs with RLE when >=8 zeros to exercise RLE decoder
            hex_s = data.hex()
            if len(hex_s) >= 16 and hex_s.endswith("0" * 16):
                lead = hex_s[:-15]
                rep_char = chr(29 + 15)
                hex_s = f"{lead}*{rep_char}"
            return ([hex_s.encode("ascii")], False)
        if raw_body.startswith(b"X"):
            if self.reject_X:
                return ([b""], False)
            colon = raw_body.find(b":")
            hdr = raw_body[1:colon].decode("ascii")
            addr_s, _sz_s = hdr.split(",", 1)
            self.target.write(int(addr_s, 16), self._unescape_bin(raw_body[colon + 1 :]))
            return ([b"OK"], False)
        if text.startswith("M"):
            hdr, _, hex_d = text[1:].partition(":")
            addr_s, _sz_s = hdr.split(",", 1)
            self.target.write(int(addr_s, 16), bytes.fromhex(hex_d))
            return ([b"OK"], False)
        if text.startswith("p"):
            idx = int(text[1:], 16)
            by_idx = {
                0: self.target.core_regs["R0"],
                15: self.target.core_regs["PC"],
                16: self.target.core_regs["xPSR"],
                17: self.target.core_regs["MSP"],
            }
            if idx not in by_idx:
                return ([b"E01"], False)
            return ([struct.pack("<I", by_idx[idx]).hex().encode("ascii")], False)
        if text == "g":
            words = [self.target.core_regs[f"R{i}"] for i in range(13)] + [
                self.target.core_regs["SP"],
                self.target.core_regs["LR"],
                self.target.core_regs["PC"],
                self.target.core_regs["xPSR"],
            ]
            return ([struct.pack(f"<{len(words)}I", *words).hex().encode("ascii")], False)
        if text.startswith("qRcmd,"):
            cmd = bytes.fromhex(text[6:]).decode("utf-8").strip()
            if cmd == "halt":
                self.target.halted = True
                return ([b"O" + b"halted\n".hex().encode("ascii"), b"OK"], False)
            if cmd == "reset halt":
                self.target.resets.append(True)
                self.target.halted = True
                return ([b"O" + b"reset halted\n".hex().encode("ascii"), b"OK"], False)
            if cmd in ("reset", "reset run"):
                self.target.resets.append(False)
                self.target.halted = False
                return ([b"OK"], False)
            return ([b"OK"], False)
        return ([b""], False)


class TestMultiProbeDiscoveryAndRegistry(unittest.TestCase):
    def test_normalization_and_script_mapping(self) -> None:
        self.assertEqual(normalize_probe_id("ST-Link"), "stlink")
        self.assertEqual(normalize_probe_id("CMSIS-DAP"), "cmsis_dap")
        self.assertEqual(normalize_probe_id("probe-rs"), "probe_rs")
        self.assertEqual(normalize_probe_id("OpenOCD"), "openocd")
        self.assertEqual(normalize_probe_id("gdb"), "gdb_server")
        self.assertEqual(normalize_probe_id("", mock=True), "mock")
        self.assertEqual(probe_display_name("cmsis_dap", short=True), "CMSIS-DAP")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "target"
            tdir.mkdir()
            (tdir / "stm32l0.cfg").write_text("# upstream", encoding="utf-8")
            (tdir / "stm32h7x.cfg").write_text("# h7", encoding="utf-8")
            (tdir / "rp2040.cfg").write_text("# rp", encoding="utf-8")
            self.assertEqual(resolve_openocd_target_script("STM32H723VG", tmp), "target/stm32h7x.cfg")
            self.assertEqual(resolve_openocd_target_script("STM32L053R8", tmp), "target/stm32l0.cfg")
            self.assertEqual(resolve_openocd_target_script("RP2040", tmp), "target/rp2040.cfg")

        cands = resolve_probe_rs_chip("STM32H723VG")
        self.assertEqual(cands[0], "STM32H723VG")
        self.assertIn("STM32H723VGTx", cands)

    def test_discovery_merges_sysfs_pyocd_probers_and_stlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usb_root = Path(tmp)
            for name, vid, pid, prod, ser in [
                ("1-1", "1366", "0105", "J-Link", "000601012345"),
                ("1-2", "0483", "374e", "STM32 STLink", "002B00112233"),
                ("1-3", "0d28", "0204", "DAPLink CMSIS-DAP", "DAP1234"),
            ]:
                d = usb_root / name
                d.mkdir()
                (d / "idVendor").write_text(vid, encoding="utf-8")
                (d / "idProduct").write_text(pid, encoding="utf-8")
                (d / "product").write_text(prod, encoding="utf-8")
                (d / "serial").write_text(ser, encoding="utf-8")

            from live_debug import probes as probes_mod

            fake_prs_out = SimpleNamespace(
                stdout="[0]: STLink V3 -- 0483:374e:002B00112233 (ST-LINK)\n[1]: CMSIS-DAP -- 2e8a:000c:PICO99\n"
            )
            with patch.object(probes_mod, "find_probe_rs_path", return_value="/fake/probe-rs"), \
                 patch.object(probes_mod, "find_stlink_gdbserver_paths", return_value=[]), \
                 patch("live_debug.probes.subprocess.run", return_value=fake_prs_out), \
                 patch("pathlib.Path.iterdir", return_value=[usb_root / "1-1", usb_root / "1-2", usb_root / "1-3"]), \
                 patch.object(probes_mod, "_scan_linux_sysfs_usb_probes", return_value=[
                     ProbeDeviceInfo("jlink", "SEGGER J-Link", "000601012345", "J-Link", "USB"),
                     ProbeDeviceInfo("cmsis_dap", "ARM DAPLink", "DAP1234", "DAPLink CMSIS-DAP", "USB"),
                 ]):
                found = discover_connected_probes()
            pts = {(item.probe_type, item.serial) for item in found}
            self.assertIn(("stlink", "002B00112233"), pts)
            self.assertIn(("cmsis_dap", "PICO99"), pts)
            self.assertIn(("jlink", "000601012345"), pts)

            # Long all-digit USB serials must not be mistaken for TCP ports
            self.assertIsNone(probes_mod._parse_host_port("770096002231363534313541"))
            self.assertIsNone(probes_mod._parse_host_port("332107148630"))
            self.assertEqual(probes_mod._parse_host_port("61234"), ("127.0.0.1", 61234))

            # ST-LINK_gdbserver -q -cp output (`ST-LINK:<serial>`) is parsed and takes priority over 1-char sysfs
            fake_st_out = SimpleNamespace(stdout="ST-LINK:770096002231363534313541\n")
            st_calls = []

            def _fake_st_run(cmd, **_kw):
                st_calls.append(list(cmd))
                return fake_st_out

            with patch.object(probes_mod, "find_probe_rs_path", return_value=None), \
                 patch.object(probes_mod, "find_stlink_gdbserver_paths", return_value=[("/fake/ST-LINK_gdbserver", "/fake/cp")]), \
                 patch("live_debug.probes.subprocess.run", side_effect=_fake_st_run), \
                 patch.object(probes_mod, "_scan_linux_sysfs_usb_probes", return_value=[]):
                st_found = discover_connected_probes()
            self.assertEqual(st_calls[0], ["/fake/ST-LINK_gdbserver", "-q", "-cp", "/fake/cp"])
            self.assertEqual([(p.probe_type, p.serial) for p in st_found], [("stlink", "770096002231363534313541")])

            # STLinkGdbServerBackend is prioritized first in MultiProbeRouterBackend when serial is given
            router = create_probe_backend("stlink", device="STM32F407IG", probe_target="770096002231363534313541")
            self.assertIsInstance(router, MultiProbeRouterBackend)
            self.assertIsInstance(router._candidates[0], STLinkGdbServerBackend)


class TestOpenOCDAndGdbBackends(unittest.TestCase):
    def test_openocd_012_batch_reads_writes_reset_and_fault(self) -> None:
        tgt = _MockTargetMemory()
        struct.pack_into("<f", tgt.mem, 0x100, 3.25)
        struct.pack_into("<I", tgt.mem, 0x104, 0xCAFEBABE)
        srv = _OpenOCDTclServer(tgt, legacy_011=False)
        t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        be = OpenOCDBackend(device="STM32H723VG", probe_target=f"127.0.0.1:{port}", probe_label="OpenOCD")
        try:
            self.assertTrue(be.connect(mode="attach"))
            self.assertFalse(tgt.resets)
            # Single reads + batched region reads (including unaligned RAM slice)
            r1 = ReadRegion(addr=0x2000_0100, size=4)
            r2 = ReadRegion(addr=0x2000_0105, size=3)
            blobs = be.read_regions([r1, r2])
            self.assertAlmostEqual(struct.unpack("<f", blobs[id(r1)])[0], 3.25, places=5)
            self.assertEqual(blobs[id(r2)], b"\xba\xfe\xca")

            # Write & read back
            be.write(0x2000_0120, struct.pack("<I", 0x1234_5678))
            self.assertEqual(be.read(0x2000_0120, 4), struct.pack("<I", 0x1234_5678))

            # Halt / resume / reset
            ok, pc_info = be.halt_core()
            self.assertTrue(ok)
            self.assertEqual(pc_info, "PC=0x08001234")
            self.assertTrue(be.is_halted())
            self.assertTrue(be.resume_core())
            self.assertFalse(be.is_halted())
            be.reset_core(halt=True)
            self.assertTrue(tgt.resets[-1])
            self.assertTrue(be.is_halted())

            # Fault diagnosis keeps halted when BFSR PRECISERR is active
            snap = be.read_fault_context()
            self.assertEqual(snap["scb_regs"]["BFAR"], 0x4002_3800)
            self.assertEqual(snap["stacked_words"][6], 0x0800_1234)
            self.assertEqual(snap["stack_source"], "PSP")
        finally:
            be.disconnect()
            srv.shutdown()
            srv.server_close()

    def test_openocd_cached_proc_reuse_and_invalidation(self) -> None:
        tgt = _MockTargetMemory()
        struct.pack_into("<I", tgt.mem, 0x100, 0x12345678)
        struct.pack_into("<f", tgt.mem, 0x180, -2.5)
        struct.pack_into("<I", tgt.mem, 0x1C0, 0xA5A55A5A)
        srv = _OpenOCDTclServer(tgt, legacy_011=False)
        t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        be = OpenOCDBackend(device="STM32H723VG", probe_target=f"127.0.0.1:{port}", probe_label="OpenOCD")
        try:
            self.assertTrue(be.connect(mode="attach"))
            srv.commands_seen.clear()
            r1 = ReadRegion(addr=0x2000_0100, size=4)
            r2 = ReadRegion(addr=0x2000_0180, size=4)
            for _ in range(4):
                blobs = be.read_regions([r1, r2])
                self.assertEqual(blobs[id(r1)], struct.pack("<I", 0x12345678))
                self.assertAlmostEqual(struct.unpack("<f", blobs[id(r2)])[0], -2.5, places=5)
            # Compiled proc `_ld_p` registered only ONCE and called directly as raw `_ld_p`
            proc_defs = [c for c in srv.commands_seen if "proc _ld_p " in c]
            self.assertEqual(len(proc_defs), 1)
            raw_calls = [c for c in srv.commands_seen if c.strip() == "_ld_p"]
            self.assertEqual(len(raw_calls), 4)

            # Changing region layout redefines `_ld_p`; TCP reconnect invalidates cache cleanly
            r3 = ReadRegion(addr=0x2000_01C0, size=4)
            blobs2 = be.read_regions([r1, r2, r3])
            self.assertEqual(blobs2[id(r3)], struct.pack("<I", 0xA5A55A5A))
            proc_defs = [c for c in srv.commands_seen if "proc _ld_p " in c]
            self.assertEqual(len(proc_defs), 2)

            be._tcl.close()
            srv._ld_p_expr = ""
            blobs3 = be.read_regions([r1, r2, r3])
            self.assertEqual(blobs3[id(r1)], struct.pack("<I", 0x12345678))
            proc_defs = [c for c in srv.commands_seen if "proc _ld_p " in c]
            self.assertEqual(len(proc_defs), 3)
        finally:
            be.disconnect()
            srv.shutdown()
            srv.server_close()

    def test_openocd_011_fallback_mdw_mdb_and_coredebug_regs(self) -> None:
        tgt = _MockTargetMemory()
        # Healthy chip (no SCB fault bits)
        struct.pack_into("<I", tgt.scb, 0x28, 0)
        struct.pack_into("<I", tgt.scb, 0x2C, 0)
        tgt.core_regs["xPSR"] = 0x2100_0000
        tgt.mem[0x200 : 0x206] = b"\x11\x22\x33\x44\x55\x66"

        srv = _OpenOCDTclServer(tgt, legacy_011=True)
        t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        be = OpenOCDBackend(device="STM32F407IG", probe_target=f"127.0.0.1:{port}", probe_label="ST-Link")
        try:
            self.assertTrue(be.connect(mode="download"))
            self.assertEqual(tgt.resets, [False])
            self.assertEqual(be.read(0x2000_0201, 4), b"\x22\x33\x44\x55")
            be.write(0x2000_0210, b"\xaa\xbb\xcc\xdd")
            self.assertEqual(be.read(0x2000_0210, 4), b"\xaa\xbb\xcc\xdd")

            # Healthy running MCU: read_fault_context halts temporarily, reads via CoreDebug, and auto-resumes!
            snap = be.read_fault_context()
            self.assertFalse(snap["was_halted"])
            self.assertTrue(snap["auto_resumed"])
            self.assertFalse(be.is_halted())
            self.assertEqual(snap["core_regs"]["PSP"], 0x2000_2000)
        finally:
            be.disconnect()
            srv.shutdown()
            srv.server_close()

    def test_gdb_rsp_rle_xml_noack_writes_and_coredebug(self) -> None:
        tgt = _MockTargetMemory()
        struct.pack_into("<f", tgt.mem, 0x300, -7.5)
        tgt.mem[0x308 : 0x320] = b"\x00" * 24  # Triggers RLE in mock server
        srv = _GdbMockServer(tgt, provide_xml=True, reject_X=True)  # Force 'X' -> 'M' fallback too
        t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        be = GdbServerBackend(probe_target=f"127.0.0.1:{port}", probe_label="GDB Server")
        try:
            self.assertTrue(be.connect(mode="attach"))
            self.assertTrue(srv.saw_no_ack)
            self.assertEqual(be._gdb.register_map.get("MSP"), (17, 4))

            # RLE packet decoding + aligned RAM read
            self.assertEqual(be.read(0x2000_0308, 16), b"\x00" * 16)
            self.assertAlmostEqual(struct.unpack("<f", be.read(0x2000_0300, 4))[0], -7.5, places=5)

            # Write bytes containing escaped chars '#', '$', '}' via M fallback
            payload = b"#$}test!"
            be.write(0x2000_0330, payload)
            self.assertEqual(bytes(tgt.mem[0x330 : 0x338]), payload)

            ok, pc_info = be.halt_core()
            self.assertTrue(ok)
            self.assertEqual(pc_info, "PC=0x08001234")
            snap = be.read_fault_context()
            self.assertEqual(snap["core_regs"]["PSP"], 0x2000_2000)
            self.assertEqual(snap["scb_regs"]["BFAR"], 0x4002_3800)
        finally:
            be.disconnect()
            srv.shutdown()
            srv.server_close()

    def test_pyocd_router_probers_and_process_cleanup(self) -> None:
        mem_map = {0x2000_0000: 0x01020304}
        halted = {"val": False}
        resets: list[bool] = []
        closed = {"val": False}

        class _FakeTarget:
            def read_memory_block32(self, addr, nw):
                return [mem_map.get(addr + i * 4, 0) for i in range(nw)]

            def read_memory_block8(self, addr, sz):
                return [0] * sz

            def read32(self, addr):
                return mem_map.get(addr, 0)

            def read16(self, addr):
                return 0x1234

            def read8(self, addr):
                return 0x56

            def write32(self, addr, val):
                mem_map[addr] = val

            def write16(self, addr, val):
                mem_map[addr] = val

            def write8(self, addr, val):
                mem_map[addr] = val

            def write_memory_block32(self, addr, words):
                for i, w in enumerate(words):
                    mem_map[addr + i * 4] = w

            def write_memory_block8(self, addr, data):
                pass

            def halt(self):
                halted["val"] = True

            def resume(self):
                halted["val"] = False

            def reset(self):
                resets.append(False)
                halted["val"] = False

            def reset_and_halt(self):
                resets.append(True)
                halted["val"] = True

            def get_state(self):
                return "State.HALTED" if halted["val"] else "State.RUNNING"

            def read_core_register(self, nm):
                return {"pc": 0x0800_2222, "msp": 0x2000_7000, "psp": 0x2000_6000, "xpsr": 0x0100_0003}.get(nm, 0)

        class _FakeSession:
            def __init__(self, tgt_name: str) -> None:
                self.tgt_name = tgt_name
                self.board = SimpleNamespace(target=_FakeTarget())
                self.probe = SimpleNamespace(description="CMSIS-DAP Demo", unique_id="DAP-001")

            def open(self) -> None:
                if self.tgt_name != "cortex_m":
                    raise RuntimeError("pack missing for exact part")

            def close(self) -> None:
                closed["val"] = True

        class _FakeConnectHelper:
            @staticmethod
            def get_all_connected_probes(blocking=False):
                return [SimpleNamespace(description="CMSIS-DAP Demo", vendor_name="ARM", product_name="DAPLink", unique_id="DAP-001")]

            @staticmethod
            def session_with_chosen_probe(unique_id=None, target_override=None, **_kw):
                return _FakeSession(target_override or "")

        fake_helpers = SimpleNamespace(ConnectHelper=_FakeConnectHelper)
        fake_pyocd = SimpleNamespace(core=SimpleNamespace(helpers=fake_helpers))
        with patch.dict(sys.modules, {"pyocd": fake_pyocd, "pyocd.core": fake_pyocd.core, "pyocd.core.helpers": fake_helpers}):
            be = PyOCDBackend(device="STM32H723VG", probe_family="cmsis_dap", probe_label="CMSIS-DAP")
            self.assertTrue(be.connect(mode="download"))
            self.assertIn("CMSIS-DAP Demo", be.probe_info)
            self.assertEqual(resets, [False])
            self.assertEqual(be.read(0x2000_0000, 4), struct.pack("<I", 0x01020304))
            ok, pc_s = be.halt_core()
            self.assertTrue(ok)
            self.assertEqual(pc_s, "PC=0x08002222")
            be.disconnect()
            self.assertTrue(closed["val"])

        # ProbeRsBackend immediate subprocess failure cleans up instead of timing out 6s
        with tempfile.TemporaryDirectory() as tmp:
            bad_prs = Path(tmp) / "probe-rs-exit"
            bad_prs.write_text(f"#!{sys.executable}\nimport sys\nprint('error: no probe', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
            bad_prs.chmod(0o755)
            with patch("live_debug.probes.find_probe_rs_path", return_value=str(bad_prs)):
                prs = ProbeRsBackend(device="STM32H723VG")
                with self.assertRaises(RuntimeError) as ctx:
                    prs.connect(mode="attach")
                self.assertIn("no probe", str(ctx.exception))
                self.assertIsNone(prs._proc)

        # Router failover tries next driver seamlessly
        class _FailBe:
            probe_tag = "First"
            def connect(self, mode="attach"):
                raise RuntimeError("missing tool")
            def disconnect(self):
                pass

        class _OkBe:
            probe_tag = "Fallback"
            probe_info = "OK Probe"
            connected = True
            def connect(self, mode="attach"):
                return True
            def disconnect(self):
                self.connected = False

        router = MultiProbeRouterBackend([_FailBe(), _OkBe()], probe_label="ST-Link")
        self.assertTrue(router.connect(mode="attach"))
        self.assertEqual(router.probe_tag, "Fallback")
        router.disconnect()
        self.assertFalse(router.connected)

        # Real OpenOCD process failure (if installed) cleans up subprocess cleanly without hanging or touching attached hardware
        from live_debug.probes import find_openocd_installations

        if find_openocd_installations():
            ocd_real = OpenOCDBackend(
                device="STM32H723VG",
                interface_kind="cmsis_dap",
                probe_target="__NONEXISTENT_TEST_SERIAL_0000__",
            )
            try:
                with self.assertRaises(RuntimeError) as ctx_real:
                    ocd_real.connect(mode="attach")
                self.assertIn("OpenOCD", str(ctx_real.exception))
                self.assertIsNone(ocd_real._proc)
            finally:
                ocd_real.disconnect()


class TestMultiProbeMainWindowIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_target_popover_sync_scan_project_and_live_polling_with_openocd(self) -> None:
        tgt = _MockTargetMemory()
        struct.pack_into("<f", tgt.mem, 0x0100, 12.5)
        struct.pack_into("<I", tgt.mem, 0x0110, 42)
        srv = _OpenOCDTclServer(tgt, legacy_011=False)
        th = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        th.start()
        ocd_port = srv.server_address[1]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            elf = _build_minimal_arm_elf(tmp / "fw.elf", [("motor_pos", 0x2000_0100, 4), ("tick_cnt", 0x2000_0110, 4)])
            proj_file = tmp / "stlink_bench.livedebug"

            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(tmp / "cfg")
            win = None
            try:
                win = LiveDebugMainWindow(theme_override="dark")
                # 1. TargetPopover probe <-> mock sync + scan menu
                captured: list[dict] = []
                pop = TargetPopover(
                    win,
                    lambda: {
                        "elf": str(elf),
                        "device": "STM32H723VG",
                        "speed": 4000,
                        "poll_ms": 5.0,
                        "mock": False,
                        "probe": "openocd",
                        "probe_target": f"127.0.0.1:{ocd_port}",
                    },
                    captured.append,
                    lambda _k: str(tmp),
                    lambda _p, _k="elf": None,
                )
                try:
                    self.assertEqual(pop.probe_cb.currentData(), "openocd")
                    self.assertFalse(pop.mock_chk.isChecked())
                    pop.mock_chk.setChecked(True)
                    self.assertEqual(pop.probe_cb.currentData(), "mock")
                    pop.mock_chk.setChecked(False)
                    self.assertEqual(pop.probe_cb.currentData(), "openocd")

                    # Simulate probe scan selecting one of two ST-Links (fills SN)
                    with patch(
                        "live_debug.qt_dialogs.discover_connected_probes",
                        return_value=[
                            ProbeDeviceInfo("stlink", "ST-Link V3", "SN_A", "ST-Link V3", "USB"),
                            ProbeDeviceInfo("stlink", "ST-Link V2-1", "SN_B", "ST-Link V2-1", "USB"),
                        ],
                    ), patch.object(FrostedMenu, "exec", lambda menu, *_a: menu.actions()[1].trigger()):
                        pop.scan_probes_btn.click()
                    self.assertEqual(pop.probe_cb.currentData(), "stlink")
                    self.assertEqual(pop.probe_target_edit.text(), "SN_B")

                    # Restore OpenOCD endpoint and accept
                    pop.probe_cb.setCurrentIndex(pop.probe_cb.findData("openocd"))
                    pop.probe_target_edit.setText(f"127.0.0.1:{ocd_port}")
                    pop._finish()
                finally:
                    pop.close()

                win._apply_target_state(captured[-1])
                self.assertEqual(win.probe_type, "openocd")
                self.assertIn("OpenOCD", win.target_btn.text())

                # 2. Save portable .livedebug project with probe settings and reload into a fresh window
                snap = win._capture_profile_snapshot("bench")
                save_project_file(proj_file, snap)
                loaded = load_project_file(proj_file)
                self.assertEqual(loaded["target"]["probe"], "openocd")
                self.assertEqual(loaded["target"]["probe_target"], f"127.0.0.1:{ocd_port}")

                win2 = LiveDebugMainWindow(theme_override="dark", project_path=str(proj_file))
                try:
                    self.assertEqual(win2.probe_type, "openocd")
                    self.assertEqual(win2.probe_target, f"127.0.0.1:{ocd_port}")
                finally:
                    win2.close()

                # 3. Connect in Attach mode via OpenOCDBackend -> zero resets, real live read + HardFault check
                win._toggle_connect(mode="attach")
                self.assertIsNotNone(win.backend)
                self.assertTrue(win.backend.connected)
                self.assertFalse(tgt.resets)
                self.assertIn("OpenOCD", win._status_text)

                sym_map = win._symbol_map()
                self.assertIn("motor_pos", sym_map)
                win._add_watch(sym_map["motor_pos"])
                win._add_watch(sym_map["tick_cnt"])
                win._start_polling()
                deadline = __import__("time").monotonic() + 2.0
                while __import__("time").monotonic() < deadline:
                    QApplication.processEvents()
                    if win.watch[0].sample_count >= 2:
                        break
                    __import__("time").sleep(0.02)
                self.assertGreaterEqual(win.watch[0].sample_count, 2)
                self.assertIn("OpenOCD", win._acq_mode)

                # Live RAM mutation reflected immediately
                struct.pack_into("<f", tgt.mem, 0x0100, -4.5)
                val_raw = win.backend.read(0x2000_0100, 4)
                self.assertAlmostEqual(struct.unpack("<f", val_raw)[0], -4.5, places=5)

                # HardFault diagnosis works seamlessly over OpenOCDBackend
                rep = win.diagnose_fault()
                self.assertTrue(rep.in_fault)
                self.assertEqual(rep.scb_regs["BFAR"], 0x4002_3800)

                win._stop_session()
                self.assertIsNone(win.backend)
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg
                srv.shutdown()
                srv.server_close()

    def test_subprocess_pipe_drain_and_socket_timeout_recovery(self) -> None:
        # 1. Real child OpenOCD-like script writing >256KB (>4x kernel 64KB pipe) continuously
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fake_ocd = tmp / "fake_openocd_noisy.py"
            fake_ocd.write_text(
                f"#!{sys.executable}\n"
                "import socket, sys, time\n"
                "port = 0\n"
                "for a in sys.argv[1:]:\n"
                "    if 'tcl_port ' in a:\n"
                "        for tok in a.split(';'):\n"
                "            if 'tcl_port ' in tok:\n"
                "                port = int(tok.strip().split()[-1])\n"
                "srv = socket.socket()\n"
                "srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                "srv.bind(('127.0.0.1', port))\n"
                "srv.listen(4)\n"
                "line = 'Warn : keep_alive polling SWD AP noisy log line ' + ('x' * 80) + '\\n'\n"
                "for _ in range(3000):\n"
                "    sys.stdout.write(line)\n"
                "sys.stdout.flush()\n"
                "while True:\n"
                "    c, _ = srv.accept()\n"
                "    buf = bytearray()\n"
                "    closed = False\n"
                "    while not closed:\n"
                "        d = c.recv(4096)\n"
                "        if not d:\n"
                "            break\n"
                "        buf.extend(d)\n"
                "        while b'\\x1a' in buf:\n"
                "            i = buf.find(b'\\x1a')\n"
                "            cmd = bytes(buf[:i]).decode()\n"
                "            del buf[:i+1]\n"
                "            if cmd == 'shutdown':\n"
                "                c.close()\n"
                "                sys.exit(0)\n"
                "            elif 'target current' in cmd:\n"
                "                c.sendall(b'OK:stm32h7x.cpu\\x1a')\n"
                "            elif 'llength' in cmd:\n"
                "                c.sendall(b'OK:1\\x1a')\n"
                "            elif 'get_reg' in cmd:\n"
                "                c.sendall(b'OK:pc 0x08001234\\x1a')\n"
                "            elif 'read_memory' in cmd:\n"
                "                c.sendall(b'OK:0x11223344\\x1a')\n"
                "            else:\n"
                "                c.sendall(b'OK:\\x1a')\n"
                "    c.close()\n",
                encoding="utf-8",
            )
            fake_ocd.chmod(0o755)
            scr = tmp / "scripts"
            (scr / "interface").mkdir(parents=True)
            (scr / "target").mkdir(parents=True)
            (scr / "interface" / "cmsis-dap.cfg").write_text("#\n", encoding="utf-8")
            (scr / "target" / "stm32f4x.cfg").write_text("#\n", encoding="utf-8")

            with patch("live_debug.probes.find_openocd_installations", return_value=[(str(fake_ocd), str(scr))]):
                be = OpenOCDBackend(device="STM32F407IG", interface_kind="cmsis_dap")
                self.assertTrue(be.connect(mode="attach"))
                try:
                    # Exceeded >380 KB of stdout without blocking in pipe_write; live reads work
                    self.assertEqual(be.read(0x2000_0000, 4), struct.pack("<I", 0x11223344))
                    # Simulate a transient socket timeout -> closes dirty socket & reconnects cleanly
                    be._tcl._sock.close()
                    be._tcl.close()
                    self.assertFalse(be._tcl.connected)
                    self.assertEqual(be.read(0x2000_0000, 4), struct.pack("<I", 0x11223344))
                finally:
                    be.disconnect()

    def test_main_window_bounded_drain_log_and_no_cascade_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(Path(tmpdir) / "cfg")
            win = None
            try:
                win = LiveDebugMainWindow(theme_override="dark")
                self.assertEqual(win.log_edit.maximumBlockCount(), 1500)
                for i in range(1600):
                    win._log(f"line-{i}", "info")
                self.assertLessEqual(win.log_edit.blockCount(), 1500)

                # Transport TimeoutError in read_regions does NOT trigger N per-region fallback read()s
                single_reads: list[int] = []

                class _TimeoutBe:
                    connected = True
                    def read_regions(self, regions):
                        raise TimeoutError("slow usb")
                    def read(self, addr, sz):
                        single_reads.append(addr)
                        return b""
                    def disconnect(self):
                        pass

                win.backend = _TimeoutBe()
                blobs = win._read_regions_raw([ReadRegion(0x2000_0000, 4), ReadRegion(0x2000_0100, 4)])
                self.assertEqual(blobs, [b"", b""])
                self.assertEqual(single_reads, [])
                win.backend = None

                # _drain_queue slices bursts <= 300 messages per tick instead of freezing GUI
                win._running = True
                win._smp_n = 0
                win._smp_t0 = __import__("time").monotonic()
                for i in range(450):
                    win._queue.put(("batch", win._run_id, [(i * 0.001, [], [])], "Mock", 0))
                win._drain_queue()
                self.assertEqual(win._queue.qsize(), 150)
                self.assertAlmostEqual(win._last_sample_t, 0.299, places=6)
                win._running = False
            finally:
                if win is not None:
                    win.close()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg


if __name__ == "__main__":
    unittest.main()
