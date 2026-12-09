"""Multi-probe debug backends (#26): CMSIS-DAP, ST-Link, probe-rs, OpenOCD, pyOCD & GDB Server."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import glob
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Sequence
import xml.etree.ElementTree as ET

from .backend import (
    _CORTEX_M_REG_ALIASES,
    JLinkBackend,
    MockBackend,
    ReadRegion,
    _assemble_fault_context,
    _is_side_effect_free_mem,
)


# ---------------------------------------------------------------------------
# Probe Registry & Normalization
# ---------------------------------------------------------------------------

PROBE_ORDER: tuple[str, ...] = (
    "jlink",
    "cmsis_dap",
    "stlink",
    "probe_rs",
    "openocd",
    "pyocd",
    "gdb_server",
    "mock",
)

PROBE_DEFS: dict[str, dict[str, str]] = {
    "jlink": {
        "label": "SEGGER J-Link",
        "short": "J-Link",
        "hint": "SEGGER J-Link（可选留空自动选择，或填序列号；支持高速 HSS 与 SWD 合并读）",
        "target_ph": "可选：探针序列号（留空自动）",
    },
    "cmsis_dap": {
        "label": "CMSIS-DAP / DAPLink",
        "short": "CMSIS-DAP",
        "hint": "标准 CMSIS-DAP / DAPLink / Picoprobe（自动调度 pyOCD -> OpenOCD -> probe-rs）",
        "target_ph": "可选：探针序列号 / UID（留空自动）",
    },
    "stlink": {
        "label": "ST-Link (V2 / V2-1 / V3)",
        "short": "ST-Link",
        "hint": "STMicroelectronics ST-Link（优先 ST-LINK_gdbserver 高速驱动，回退 OpenOCD -> pyOCD -> probe-rs）",
        "target_ph": "可选：ST-Link 序列号（留空自动）",
    },
    "probe_rs": {
        "label": "probe-rs",
        "short": "probe-rs",
        "hint": "probe-rs GDB/SWD 后端（自动拉起 probe-rs gdb；支持 CMSIS-DAP/ST-Link/J-Link）",
        "target_ph": "可选：--probe 参数 VID:PID[:SERIAL] 或 host:port",
    },
    "openocd": {
        "label": "OpenOCD",
        "short": "OpenOCD",
        "hint": "OpenOCD（自动拉起本地 OpenOCD 或直连已有 Tcl RPC 端口 host:6666）",
        "target_ph": "可选：host:6666 或 interface/xx.cfg+target/yy.cfg",
    },
    "pyocd": {
        "label": "pyOCD",
        "short": "pyOCD",
        "hint": "Python pyOCD API（支持 CMSIS-DAP / ST-Link / J-Link / Picoprobe）",
        "target_ph": "可选：pyOCD Unique ID / 目标名覆盖",
    },
    "gdb_server": {
        "label": "GDB Server (TCP)",
        "short": "GDB",
        "hint": "直连已运行的远程 GDB Server（默认 127.0.0.1:3333，兼容 OpenOCD/probe-rs/JLinkGDBServer/QEMU）",
        "target_ph": "host:port（默认 127.0.0.1:3333）",
    },
    "mock": {
        "label": "离线模拟 (Mock)",
        "short": "Mock",
        "hint": "离线内置仿真目标（无需任何硬件探针）",
        "target_ph": "离线模式无需填写",
    },
}

_PROBE_ALIASES: dict[str, str] = {
    "jlink": "jlink",
    "j-link": "jlink",
    "segger": "jlink",
    "cmsis_dap": "cmsis_dap",
    "cmsis-dap": "cmsis_dap",
    "cmsisdap": "cmsis_dap",
    "daplink": "cmsis_dap",
    "picoprobe": "cmsis_dap",
    "stlink": "stlink",
    "st-link": "stlink",
    "st_link": "stlink",
    "probe_rs": "probe_rs",
    "probe-rs": "probe_rs",
    "probers": "probe_rs",
    "openocd": "openocd",
    "pyocd": "pyocd",
    "gdb_server": "gdb_server",
    "gdb-server": "gdb_server",
    "gdbserver": "gdb_server",
    "gdb": "gdb_server",
    "mock": "mock",
}


def normalize_probe_id(probe: str | None = None, *, mock: bool = False) -> str:
    """Normalize arbitrary probe names and legacy ``mock`` booleans into canonical probe IDs."""
    if mock and not str(probe or "").strip():
        return "mock"
    raw = str(probe or "").strip().lower()
    if not raw:
        return "mock" if mock else "jlink"
    canon = _PROBE_ALIASES.get(raw)
    if canon:
        if mock and canon != "mock":
            return "mock"
        return canon
    return "mock" if mock else "jlink"


def probe_display_name(probe_id: str, short: bool = False) -> str:
    """Return user-facing label (or compact pill tag) for a canonical probe ID."""
    pid = normalize_probe_id(probe_id)
    meta = PROBE_DEFS.get(pid, PROBE_DEFS["jlink"])
    return meta["short"] if short else meta["label"]


def _parse_host_port(spec: str, default_host: str = "127.0.0.1", default_port: int = 3333) -> tuple[str, int] | None:
    """Parse ``host:port`` or ``:port`` strings; return None when not a TCP endpoint."""
    txt = str(spec or "").strip()
    if not txt:
        return None
    m = re.match(r"^\[([^\]]+)\]:(\d+)$", txt)
    if m:
        return m.group(1), max(1, min(65535, int(m.group(2))))
    if ":" in txt:
        host, _, port_s = txt.rpartition(":")
        if port_s.isdigit():
            return (host.strip() or default_host), max(1, min(65535, int(port_s)))
    if txt.isdigit() and len(txt) <= 5:
        port_n = int(txt)
        if 1 <= port_n <= 65535:
            return default_host, port_n
    return None


def _alloc_free_tcp_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _subprocess_creationflags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


# ---------------------------------------------------------------------------
# Toolchain & Connected Probe Discovery
# ---------------------------------------------------------------------------

def _stm32cubeide_search_roots() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        drives = [f"{chr(c)}:\\" for c in range(ord("C"), ord("Z") + 1) if Path(f"{chr(c)}:\\").exists()]
        for d in drives:
            roots.extend([Path(d) / "ST", Path(d) / "Program Files" / "STMicroelectronics"])
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            roots.append(Path(local_app) / "Programs" / "ST")
    else:
        home = Path.home()
        roots.extend([Path("/opt/st"), Path("/opt"), home / "st", Path("/usr/local")])
    out: list[Path] = []
    seen: set[str] = set()
    for base in roots:
        if not base.is_dir():
            continue
        try:
            for p in sorted(base.glob("STM32CubeIDE*"), reverse=True):
                k = os.path.normcase(str(p))
                if p.is_dir() and k not in seen:
                    seen.add(k)
                    out.append(p)
            for p in sorted(base.glob("stm32cubeide*"), reverse=True):
                k = os.path.normcase(str(p))
                if p.is_dir() and k not in seen:
                    seen.add(k)
                    out.append(p)
        except OSError:
            continue
    return out


def find_openocd_installations() -> list[tuple[str, str]]:
    """Return candidate ``(openocd_binary, scripts_dir)`` tuples across PATH & CubeIDE."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    exe_names = ("openocd.exe", "openocd") if os.name == "nt" else ("openocd",)

    def _add(bin_path: str | Path, scripts_path: str | Path = "") -> None:
        bp = str(bin_path or "").strip()
        if not bp or not Path(bp).is_file():
            return
        sp = str(scripts_path or "").strip()
        if not sp or not Path(sp).is_dir():
            # Infer adjacent scripts directory for portable / xPack / CubeIDE layouts
            bpath = Path(bp).resolve()
            for rel in (
                bpath.parent.parent / "openocd" / "scripts",
                bpath.parent.parent / "share" / "openocd" / "scripts",
                bpath.parent.parent / "scripts",
                Path("/usr/share/openocd/scripts"),
                Path("/usr/local/share/openocd/scripts"),
            ):
                if rel.is_dir():
                    sp = str(rel)
                    break
        key = f"{os.path.normcase(bp)}|{os.path.normcase(sp)}"
        if key not in seen:
            seen.add(key)
            found.append((bp, sp))

    env_ocd = os.environ.get("OPENOCD_PATH", "").strip()
    if env_ocd:
        p_env = Path(env_ocd)
        if p_env.is_dir():
            for nm in exe_names:
                cand = p_env / nm
                if cand.is_file():
                    _add(cand, os.environ.get("OPENOCD_SCRIPTS", ""))
        elif p_env.is_file():
            _add(p_env, os.environ.get("OPENOCD_SCRIPTS", ""))

    which_ocd = shutil.which("openocd")

    # Prefer STM32CubeIDE bundled OpenOCD + official ST scripts (has modern stlink-dap, H7/H5/G4/U5)
    for ide_root in _stm32cubeide_search_roots():
        plug_dir = ide_root / "plugins"
        if not plug_dir.is_dir():
            continue
        bins: list[str] = []
        scripts: list[str] = []
        for nm in exe_names:
            bins.extend(glob.glob(str(plug_dir / "com.st.stm32cube.ide.mcu.externaltools.openocd.*" / "tools" / "bin" / nm)))
        scripts.extend(glob.glob(str(plug_dir / "com.st.stm32cube.ide.mcu.debug.openocd_*" / "resources" / "openocd" / "st_scripts")))
        for b in sorted(bins, reverse=True):
            _add(b, sorted(scripts, reverse=True)[0] if scripts else "")

    if which_ocd:
        _add(which_ocd, os.environ.get("OPENOCD_SCRIPTS", ""))

    for cand in (
        Path("/usr/bin/openocd"),
        Path("/usr/local/bin/openocd"),
        Path.home() / ".local" / "bin" / "openocd",
    ):
        if cand.is_file():
            _add(cand, "")
    return found


def find_probe_rs_path() -> str:
    """Locate ``probe-rs`` CLI binary across env, PATH, and Cargo install dir."""
    env_p = os.environ.get("PROBE_RS_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return env_p
    w = shutil.which("probe-rs")
    if w:
        return w
    exe = "probe-rs.exe" if os.name == "nt" else "probe-rs"
    for cand in (
        Path.home() / ".cargo" / "bin" / exe,
        Path("/usr/local/bin") / exe,
        Path("/usr/bin") / exe,
    ):
        if cand.is_file():
            return str(cand)
    return ""


def find_stlink_gdbserver_paths() -> list[tuple[str, str]]:
    """Locate ``(ST-LINK_gdbserver, cubeprogrammer_bin_dir)`` across env, PATH, CubeIDE."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    exe_names = ("ST-LINK_gdbserver.exe", "ST-LINK_gdbserver") if os.name == "nt" else ("ST-LINK_gdbserver",)

    def _add(bin_p: str | Path, cp_p: str | Path = "") -> None:
        bp = str(bin_p or "").strip()
        if not bp or not Path(bp).is_file():
            return
        cp = str(cp_p or "").strip()
        k = f"{os.path.normcase(bp)}|{os.path.normcase(cp)}"
        if k not in seen:
            seen.add(k)
            found.append((bp, cp))

    env_st = os.environ.get("STLINK_GDBSERVER_PATH", "").strip()
    if env_st and Path(env_st).is_file():
        _add(env_st, os.environ.get("STM32_CUBEPROG_BIN", ""))

    w = shutil.which("ST-LINK_gdbserver")
    if w:
        _add(w, os.environ.get("STM32_CUBEPROG_BIN", ""))

    for ide_root in _stm32cubeide_search_roots():
        plug_dir = ide_root / "plugins"
        if not plug_dir.is_dir():
            continue
        cp_dirs = sorted(
            glob.glob(str(plug_dir / "com.st.stm32cube.ide.mcu.externaltools.cubeprogrammer.*" / "tools" / "bin")),
            reverse=True,
        )
        cp_dir = cp_dirs[0] if cp_dirs else ""
        for nm in exe_names:
            for b in sorted(
                glob.glob(str(plug_dir / "com.st.stm32cube.ide.mcu.externaltools.stlink-gdb-server.*" / "tools" / "bin" / nm)),
                reverse=True,
            ):
                _add(b, cp_dir)
    return found


def find_stutil_path() -> str:
    """Locate open-source ``st-util`` (stlink-org) GDB server binary if installed."""
    w = shutil.which("st-util")
    if w:
        return w
    exe = "st-util.exe" if os.name == "nt" else "st-util"
    for cand in (Path("/usr/bin") / exe, Path("/usr/local/bin") / exe):
        if cand.is_file():
            return str(cand)
    return ""


def resolve_openocd_target_script(device: str, scripts_dir: str | Path = "") -> str:
    """Map MCU part name (e.g. ``STM32H723VG``) to an OpenOCD ``target/*.cfg`` script path."""
    raw = str(device or "").strip()
    if not raw:
        return "target/stm32f4x.cfg"
    if raw.endswith(".cfg"):
        return raw
    u = raw.upper()

    # Known family prefix table (most-specific prefixes first)
    rules: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("STM32L4R", ("target/stm32l4plusx.cfg", "target/stm32l4x.cfg")),
        ("STM32L4S", ("target/stm32l4plusx.cfg", "target/stm32l4x.cfg")),
        ("STM32L4P", ("target/stm32l4plusx.cfg", "target/stm32l4x.cfg")),
        ("STM32L4Q", ("target/stm32l4plusx.cfg", "target/stm32l4x.cfg")),
        ("STM32C0", ("target/stm32c0x.cfg",)),
        ("STM32F0", ("target/stm32f0x.cfg",)),
        ("STM32F1", ("target/stm32f1x.cfg",)),
        ("STM32F2", ("target/stm32f2x.cfg",)),
        ("STM32F3", ("target/stm32f3x.cfg",)),
        ("STM32F4", ("target/stm32f4x.cfg",)),
        ("STM32F7", ("target/stm32f7x.cfg",)),
        ("STM32G0", ("target/stm32g0x.cfg",)),
        ("STM32G4", ("target/stm32g4x.cfg",)),
        ("STM32H5", ("target/stm32h5x.cfg",)),
        ("STM32H7", ("target/stm32h7x.cfg",)),
        ("STM32L0", ("target/stm32l0x.cfg", "target/stm32l0.cfg")),
        ("STM32L1", ("target/stm32l1x.cfg", "target/stm32l1.cfg")),
        ("STM32L4", ("target/stm32l4x.cfg",)),
        ("STM32L5", ("target/stm32l5x.cfg",)),
        ("STM32U0", ("target/stm32u0x.cfg",)),
        ("STM32U5", ("target/stm32u5x.cfg",)),
        ("STM32WBA", ("target/stm32wbax.cfg",)),
        ("STM32WB", ("target/stm32wbx.cfg",)),
        ("STM32WL", ("target/stm32wlx.cfg",)),
        ("NRF52", ("target/nrf52.cfg",)),
        ("NRF51", ("target/nrf51.cfg",)),
        ("RP2040", ("target/rp2040.cfg",)),
        ("RP2350", ("target/rp2350.cfg",)),
        ("AT32F4", ("target/stm32f4x.cfg",)),
        ("GD32F1", ("target/gd32f1x.cfg", "target/stm32f1x.cfg")),
        ("GD32F3", ("target/gd32f3x.cfg", "target/stm32f3x.cfg")),
        ("GD32F4", ("target/gd32f4x.cfg", "target/stm32f4x.cfg")),
        ("GD32E23", ("target/gd32e23x.cfg",)),
        ("LPC55", ("target/lpc55xx.cfg",)),
    )
    candidates: tuple[str, ...] = ()
    for pfx, cands in rules:
        if u.startswith(pfx):
            candidates = cands
            break
    if not candidates:
        candidates = ("target/stm32f4x.cfg",)

    sd = Path(scripts_dir) if scripts_dir else None
    if sd is not None and sd.is_dir():
        for rel in candidates:
            if (sd / rel).is_file():
                return rel
    return candidates[0]


def resolve_probe_rs_chip(device: str) -> list[str]:
    """Return ordered ``probe-rs --chip`` candidates (expanding Cube/SEGGER naming)."""
    raw = str(device or "").strip()
    if not raw:
        return ["STM32F407IGTx"]
    cands = [raw]
    base = re.sub(r"TR$", "", raw.upper())
    # If user gave Cube/SEGGER 11-char short form (e.g. STM32H723VG), add wildcard/package hint after raw
    m = re.match(r"^(STM32[A-Z0-9]{4,}[A-Z][0-9A-Z])$", base)
    if m:
        stem = m.group(1)
        for suf in ("Tx", "T6", "Hx"):
            if stem + suf not in cands:
                cands.append(stem + suf)
    return cands


@dataclass
class ProbeDeviceInfo:
    """Metadata describing a connected hardware debug probe discovered locally."""

    probe_type: str
    label: str
    serial: str = ""
    description: str = ""
    backend_hint: str = ""

    def menu_label(self) -> str:
        sn = f" · SN:{self.serial}" if self.serial else ""
        desc = f" ({self.description})" if self.description and self.description != self.label else ""
        via = f" [{self.backend_hint}]" if self.backend_hint else ""
        return f"{self.label}{sn}{desc}{via}"


_USB_PROBE_VID_PIDS: dict[tuple[str, str], tuple[str, str]] = {
    ("1366", "0101"): ("jlink", "SEGGER J-Link"),
    ("1366", "0105"): ("jlink", "SEGGER J-Link"),
    ("1366", "1015"): ("jlink", "SEGGER J-Link OB"),
    ("1366", "1020"): ("jlink", "SEGGER J-Link Pro/Plus"),
    ("1366", "1051"): ("jlink", "SEGGER J-Link EDU Mini"),
    ("0483", "3748"): ("stlink", "ST-Link V2"),
    ("0483", "374b"): ("stlink", "ST-Link V2-1"),
    ("0483", "374d"): ("stlink", "ST-Link V3 Loader"),
    ("0483", "374e"): ("stlink", "ST-Link V3"),
    ("0483", "374f"): ("stlink", "ST-Link V3"),
    ("0483", "3752"): ("stlink", "ST-Link V2-1 (No MSD)"),
    ("0483", "3753"): ("stlink", "ST-Link V3"),
    ("0483", "3754"): ("stlink", "ST-Link V3-MINIE"),
    ("0483", "3755"): ("stlink", "ST-Link V3PWR"),
    ("0483", "3757"): ("stlink", "ST-Link V3SET"),
    ("0d28", "0204"): ("cmsis_dap", "ARM DAPLink (CMSIS-DAP)"),
    ("2e8a", "000c"): ("cmsis_dap", "Raspberry Pi Debug Probe (CMSIS-DAP)"),
    ("c251", "f001"): ("cmsis_dap", "Keil ULINK/CMSIS-DAP"),
    ("1fc9", "0143"): ("cmsis_dap", "NXP MCU-Link (CMSIS-DAP)"),
    ("1a86", "8010"): ("probe_rs", "WCH-Link"),
    ("303a", "1001"): ("probe_rs", "Espressif USB JTAG"),
}


def _scan_linux_sysfs_usb_probes() -> list[ProbeDeviceInfo]:
    """Read-only Linux ``/sys/bus/usb/devices`` scan matching known probe VID:PID pairs."""
    if os.name != "posix":
        return []
    sys_usb = Path("/sys/bus/usb/devices")
    if not sys_usb.is_dir():
        return []
    out: list[ProbeDeviceInfo] = []
    try:
        for dev in sorted(sys_usb.iterdir()):
            vid_f = dev / "idVendor"
            pid_f = dev / "idProduct"
            if not (vid_f.is_file() and pid_f.is_file()):
                continue
            vid = vid_f.read_text(encoding="utf-8", errors="ignore").strip().lower()
            pid = pid_f.read_text(encoding="utf-8", errors="ignore").strip().lower()
            prod = ""
            ser = ""
            try:
                if (dev / "product").is_file():
                    prod = (dev / "product").read_text(encoding="utf-8", errors="ignore").strip()
                if (dev / "serial").is_file():
                    ser = (dev / "serial").read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                pass
            match = _USB_PROBE_VID_PIDS.get((vid, pid))
            if match is not None:
                ptype, lbl = match
            elif vid == "1366":
                ptype, lbl = ("jlink", "SEGGER J-Link")
            elif vid == "0483" and pid.startswith("37"):
                ptype, lbl = ("stlink", "STMicroelectronics ST-Link")
            elif "cmsis-dap" in prod.lower() or "daplink" in prod.lower():
                ptype, lbl = ("cmsis_dap", prod or "CMSIS-DAP")
            else:
                continue
            if ptype == "stlink" and len(ser) < 4:
                # Some ST-Link V2 clones expose a 1-byte/NUL-truncated raw iSerial (e.g. 'w') via sysfs
                ser = ""
            out.append(ProbeDeviceInfo(
                probe_type=ptype,
                label=lbl,
                serial=ser,
                description=prod,
                backend_hint="USB",
            ))
    except OSError:
        return []
    return out


def discover_connected_probes() -> list[ProbeDeviceInfo]:
    """Discover connected probes across pyOCD, probe-rs CLI, ST-LINK_gdbserver, and Linux USB sysfs."""
    results: list[ProbeDeviceInfo] = []
    seen_keys: set[tuple[str, str]] = set()

    def _append(item: ProbeDeviceInfo) -> None:
        key = (item.probe_type, item.serial.strip().lower())
        # Prefer richer metadata with non-empty serial
        if key in seen_keys:
            return
        if not item.serial:
            for pt, sr in seen_keys:
                if pt == item.probe_type and sr:
                    return
        seen_keys.add(key)
        results.append(item)

    # 1. pyOCD enumeration (if installed)
    try:
        from pyocd.core.helpers import ConnectHelper

        probes = ConnectHelper.get_all_connected_probes(blocking=False) or []
        for p in probes:
            desc = str(getattr(p, "description", "") or getattr(p, "product_name", "") or "pyOCD Probe")
            uid = str(getattr(p, "unique_id", "") or "")
            dl = desc.lower()
            if "stlink" in dl or "st-link" in dl:
                ptype = "stlink"
            elif "j-link" in dl or "jlink" in dl:
                ptype = "jlink"
            elif "dap" in dl or "cmsis" in dl or "pico" in dl:
                ptype = "cmsis_dap"
            else:
                ptype = "pyocd"
            _append(ProbeDeviceInfo(probe_type=ptype, label=desc, serial=uid, description=desc, backend_hint="pyOCD"))
    except Exception:  # noqa: BLE001
        pass

    # 2. probe-rs CLI enumeration (if installed)
    prs_bin = find_probe_rs_path()
    if prs_bin:
        try:
            cp = subprocess.run(
                [prs_bin, "list"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                creationflags=_subprocess_creationflags(),
            )
            for line in (cp.stdout or "").splitlines():
                # Common probe-rs list format: "[0]: STLink V3 -- 0483:374e:002B... (ST-LINK)"
                m = re.match(
                    r"^\[\d+\]:\s*(.+?)\s*--\s*([0-9a-fA-F]{4}:[0-9a-fA-F]{4}(?::[^\s(]+)?)",
                    line.strip(),
                )
                if not m:
                    continue
                desc = m.group(1).strip()
                ident = m.group(2).strip()
                parts = ident.split(":", 2)
                ser = parts[2] if len(parts) > 2 else ""
                dl = desc.lower()
                if "stlink" in dl or "st-link" in dl:
                    ptype = "stlink"
                elif "j-link" in dl or "jlink" in dl:
                    ptype = "jlink"
                elif "cmsis" in dl or "dap" in dl or "pico" in dl:
                    ptype = "cmsis_dap"
                else:
                    ptype = "probe_rs"
                _append(ProbeDeviceInfo(probe_type=ptype, label=desc, serial=ser, description=desc, backend_hint="probe-rs"))
        except Exception:  # noqa: BLE001
            pass

    # 3. ST-LINK_gdbserver -q (if available)
    st_paths = find_stlink_gdbserver_paths()
    if st_paths:
        st_bin, st_cp = st_paths[0]
        try:
            cmd_q = [st_bin, "-q"]
            if st_cp:
                cmd_q.extend(["-cp", st_cp])
            cp = subprocess.run(
                cmd_q,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                creationflags=_subprocess_creationflags(),
            )
            for line in (cp.stdout or "").splitlines():
                m = re.search(
                    r"(?:serial\s*number|st-link)\s*:\s*([0-9A-Za-z_-]{4,})",
                    line,
                    flags=re.IGNORECASE,
                )
                if m:
                    _append(ProbeDeviceInfo(
                        probe_type="stlink",
                        label="STMicroelectronics ST-Link",
                        serial=m.group(1).strip(),
                        backend_hint="ST-LINK_gdbserver",
                    ))
        except Exception:  # noqa: BLE001
            pass

    # 4. Linux sysfs USB fallback (captures J-Link, ST-Link, CMSIS-DAP even without pyOCD/probe-rs)
    for usb_item in _scan_linux_sysfs_usb_probes():
        _append(usb_item)

    return results


# ---------------------------------------------------------------------------
# ARM Cortex-M CoreDebug SWD Fallback Mixin
# ---------------------------------------------------------------------------

_DHCSR_ADDR = 0xE000_EDF0
_DCRSR_ADDR = 0xE000_EDF4
_DCRDR_ADDR = 0xE000_EDF8
_DEMCR_ADDR = 0xE000_EDFC
_AIRCR_ADDR = 0xE000_ED0C

_DHCSR_DBGKEY = 0xA05F_0000
_DHCSR_C_DEBUGEN = 1 << 0
_DHCSR_C_HALT = 1 << 1
_DHCSR_S_REGRDY = 1 << 16
_DHCSR_S_HALT = 1 << 17


class _CoreDebugMixin:
    """Shared Cortex-M CoreDebug register/halt/reset helpers built on ``read``/``write``."""

    def _read_u32(self, addr: int) -> int:
        raw = self.read(addr, 4)  # type: ignore[attr-defined]
        if len(raw) < 4:
            raise RuntimeError(f"读取寄存器 0x{addr:08X} 失败 (仅返回 {len(raw)} 字节)")
        return int(struct.unpack("<I", raw[:4])[0])

    def _write_u32(self, addr: int, val: int) -> None:
        self.write(addr, struct.pack("<I", int(val) & 0xFFFFFFFF))  # type: ignore[attr-defined]

    def _coredebug_is_halted(self) -> bool:
        return bool(self._read_u32(_DHCSR_ADDR) & _DHCSR_S_HALT)

    def _coredebug_halt(self, timeout_s: float = 0.25) -> None:
        self._write_u32(_DHCSR_ADDR, _DHCSR_DBGKEY | _DHCSR_C_DEBUGEN | _DHCSR_C_HALT)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._coredebug_is_halted():
                return
            time.sleep(0.005)

    def _coredebug_resume(self) -> None:
        self._write_u32(_DHCSR_ADDR, _DHCSR_DBGKEY | _DHCSR_C_DEBUGEN)

    def _coredebug_reset(self, halt: bool = False) -> None:
        demcr_orig = 0
        try:
            demcr_orig = self._read_u32(_DEMCR_ADDR)
        except Exception:  # noqa: BLE001
            demcr_orig = 0
        if halt:
            self._write_u32(_DHCSR_ADDR, _DHCSR_DBGKEY | _DHCSR_C_DEBUGEN)
            self._write_u32(_DEMCR_ADDR, demcr_orig | 0x1)  # VC_CORERESET
        elif demcr_orig & 0x1:
            self._write_u32(_DEMCR_ADDR, demcr_orig & ~0x1)
        try:
            # SYSRESETREQ may briefly drop SWD response during reset pulse
            self._write_u32(_AIRCR_ADDR, 0x05FA_0004)
        except Exception:  # noqa: BLE001
            pass
        if halt:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                time.sleep(0.015)
                try:
                    if self._coredebug_is_halted():
                        break
                except Exception:  # noqa: BLE001
                    continue
            try:
                self._write_u32(_DEMCR_ADDR, demcr_orig & ~0x1)
            except Exception:  # noqa: BLE001
                pass
        else:
            time.sleep(0.06)

    def _coredebug_read_regs(self, missing_only: set[str] | None = None) -> dict[str, int]:
        """Read Cortex-M core and banked special registers via DCRSR/DCRDR while halted."""
        out: dict[str, int] = {}
        try:
            if not self._coredebug_is_halted():
                return out
        except Exception:  # noqa: BLE001
            return out

        def _read_sel(sel: int) -> int | None:
            try:
                self._write_u32(_DCRSR_ADDR, sel & 0x1F)
                for _ in range(20):
                    if self._read_u32(_DHCSR_ADDR) & _DHCSR_S_REGRDY:
                        return self._read_u32(_DCRDR_ADDR)
                return None
            except Exception:  # noqa: BLE001
                return None

        single_map = [
            *((f"R{i}", i) for i in range(13)),
            ("SP", 13), ("LR", 14), ("PC", 15), ("xPSR", 16),
            ("MSP", 17), ("PSP", 18),
        ]
        for nm, sel in single_map:
            if missing_only is not None and nm not in missing_only:
                continue
            val = _read_sel(sel)
            if val is not None:
                out[nm] = val

        special_names = ("CONTROL", "PRIMASK", "FAULTMASK", "BASEPRI")
        if missing_only is None or any(n in missing_only for n in special_names):
            packed = _read_sel(20)
            if packed is not None:
                out["PRIMASK"] = packed & 0xFF
                out["BASEPRI"] = (packed >> 8) & 0xFF
                out["FAULTMASK"] = (packed >> 16) & 0xFF
                out["CONTROL"] = (packed >> 24) & 0xFF
        return out


# ---------------------------------------------------------------------------
# OpenOCD Tcl RPC Client & Backend
# ---------------------------------------------------------------------------

class _PipeTailDrainer:
    """Continuously drain child stdout/stderr pipe into a bounded ring so child never blocks on pipe_write."""

    def __init__(self, stream, maxlen: int = 80) -> None:
        self._stream = stream
        self._lines: deque[str] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._done = threading.Event()
        if stream is not None:
            threading.Thread(target=self._run, daemon=True).start()
        else:
            self._done.set()

    def _run(self) -> None:
        stream = self._stream
        try:
            for line in iter(stream.readline, ""):
                s = line.rstrip("\r\n")
                if s:
                    with self._lock:
                        self._lines.append(s)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._done.set()

    def tail_text(self, limit: int = 24, wait_s: float = 0.0) -> str:
        if wait_s > 0.0:
            self._done.wait(timeout=wait_s)
        with self._lock:
            items = list(self._lines)[-max(1, limit) :]
        return "\n".join(items)


class OpenOCDTclClient:
    """Thread-safe persistent client for OpenOCD ``tcl_port`` (``0x1a`` framed)."""

    _SUB = b"\x1a"

    def __init__(self, host: str = "127.0.0.1", port: int = 6666, timeout: float = 3.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._rx_buf = bytearray()
        self._lock = threading.RLock()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        with self._lock:
            self.close()
            s = socket.create_connection((self.host, self.port), timeout=self.timeout)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            s.settimeout(self.timeout)
            self._sock = s
            self._rx_buf.clear()

    def close(self) -> None:
        with self._lock:
            s = self._sock
            self._sock = None
            self._rx_buf.clear()
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

    def eval_raw(self, script: str) -> str:
        """Send a raw Tcl script and read up to ``\\x1a`` terminator."""
        with self._lock:
            s = self._sock
            if s is None:
                raise ConnectionError("OpenOCD Tcl RPC 未连接")
            sub = self._SUB
            rx = self._rx_buf
            payload = script.encode("utf-8") + sub
            try:
                s.sendall(payload)
                if not rx:
                    chunk = s.recv(65536)
                    if not chunk:
                        raise ConnectionError("OpenOCD 关闭了 Tcl 连接")
                    idx = chunk.find(sub)
                    if idx == len(chunk) - 1:
                        return chunk[:-1].decode("utf-8", errors="replace")
                    rx.extend(chunk)
                while True:
                    idx = rx.find(sub)
                    if idx >= 0:
                        raw = bytes(rx[:idx])
                        del rx[: idx + 1]
                        return raw.decode("utf-8", errors="replace")
                    chunk = s.recv(65536)
                    if not chunk:
                        raise ConnectionError("OpenOCD 关闭了 Tcl 连接")
                    rx.extend(chunk)
            except Exception:
                # Close dirty TCP stream immediately on timeout/error so future commands never desync
                self.close()
                raise

    def eval_checked(self, tcl_cmd: str) -> str:
        """Execute a Tcl command wrapped in ``catch`` to distinguish errors cleanly."""
        wrapped = (
            f'if {{[catch {{ {tcl_cmd} }} _ld_r]}} '
            f'{{ format "ERR:%s" $_ld_r }} else {{ format "OK:%s" $_ld_r }}'
        )
        res = self.eval_raw(wrapped).rstrip("\r\n")
        if res.startswith("ERR:"):
            raise RuntimeError(f"OpenOCD 错误 ({tcl_cmd}): {res[4:].strip()}")
        if res.startswith("OK:"):
            return res[3:]
        return res

    def eval_capture(self, ocd_cmd: str) -> str:
        """Execute ``capture {<ocd_cmd>}`` wrapped in ``catch`` and return console text."""
        wrapped = (
            f'if {{[catch {{ capture {{ {ocd_cmd} }} }} _ld_r]}} '
            f'{{ format "ERR:%s" $_ld_r }} else {{ format "OK:%s" $_ld_r }}'
        )
        res = self.eval_raw(wrapped)
        if res.startswith("ERR:"):
            raise RuntimeError(f"OpenOCD 错误 ({ocd_cmd}): {res[4:].strip()}")
        if res.startswith("OK:"):
            return res[3:]
        return res


def _parse_openocd_md_output(text: str, width_bits: int) -> bytes:
    """Parse ``0xADDRESS: val0 val1 ...`` lines produced by OpenOCD ``mdw``/``mdh``/``mdb``."""
    vals: list[int] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if ":" in s:
            _, _, right = s.partition(":")
            tokens = right.strip().split()
        else:
            tokens = s.split()
        for tok in tokens:
            try:
                vals.append(int(tok, 16))
            except ValueError:
                continue
    if width_bits == 32:
        return b"".join(struct.pack("<I", v & 0xFFFFFFFF) for v in vals)
    if width_bits == 16:
        return b"".join(struct.pack("<H", v & 0xFFFF) for v in vals)
    return bytes(v & 0xFF for v in vals)


_PACK_U32 = struct.Struct("<I").pack
_PACK_U16 = struct.Struct("<H").pack


def _parse_openocd_read_memory_list(text: str, width_bits: int) -> bytes:
    """Parse Tcl token list returned by OpenOCD ``read_memory <addr> <width> <count>``."""
    tokens = text.split()
    if not tokens:
        return b""
    if width_bits == 32:
        if len(tokens) == 1:
            return _PACK_U32(int(tokens[0], 0) & 0xFFFFFFFF)
        return struct.pack(f"<{len(tokens)}I", *(int(t, 0) & 0xFFFFFFFF for t in tokens))
    if width_bits == 16:
        if len(tokens) == 1:
            return _PACK_U16(int(tokens[0], 0) & 0xFFFF)
        return struct.pack(f"<{len(tokens)}H", *(int(t, 0) & 0xFFFF for t in tokens))
    return bytes(int(t, 0) & 0xFF for t in tokens)


def _parse_batched_read_chunks(
    spans: list[tuple[ReadRegion, int, int, int]], res_str: str
) -> dict[int, bytes] | None:
    """Slice ``|``-separated OpenOCD ``read_memory`` outputs back into exact region bytes."""
    chunks = res_str.split("|")
    if len(chunks) != len(spans):
        return None
    out: dict[int, bytes] = {}
    for (r, _a0, _nw, off), ch in zip(spans, chunks):
        if "," in ch:
            ch = ch.replace(",", " ")
        raw = _parse_openocd_read_memory_list(ch, 32)
        out[id(r)] = raw[off : off + int(r.size)]
    return out


class OpenOCDBackend(_CoreDebugMixin):
    """OpenOCD backend supporting managed local startup or attaching to an existing ``tcl_port``."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        interface_kind: str = "auto",
        probe_target: str = "",
        probe_label: str = "OpenOCD",
    ) -> None:
        self.device = str(device or "STM32F407IG").strip()
        self.speed_khz = max(10, int(speed_khz))
        self.interface_kind = str(interface_kind or "auto").strip()
        self.probe_target = str(probe_target or "").strip()
        self._probe_tag = probe_label
        self._connected = False
        self._probe = ""
        self._io_lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._drainer: _PipeTailDrainer | None = None
        self._tcl: OpenOCDTclClient | None = None
        self._tcl_endpoint: tuple[str, int] | None = None
        self._target_obj = ""
        self._has_read_memory_obj = False
        self._has_read_memory_top = False
        self._has_write_memory_obj = False
        self._has_get_reg = False
        self._cached_region_proc_key: tuple | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def probe_info(self) -> str:
        return self._probe

    @property
    def probe_tag(self) -> str:
        return self._probe_tag

    def _choose_interface_cfgs(self, scripts_dir: str) -> list[tuple[str, str]]:
        """Return ordered ``[(interface_cfg, transport_cmd), ...]`` attempts."""
        # Support explicit override like "interface/cmsis-dap.cfg+target/stm32h7x.cfg"
        pt = self.probe_target
        if "interface/" in pt or pt.endswith(".cfg"):
            first = pt.split("+", 1)[0].strip()
            if "interface/" in first:
                return [(first, "")]
        if self.interface_kind == "stlink":
            sd = Path(scripts_dir) if scripts_dir else None
            cands: list[tuple[str, str]] = []
            # stlink-dap uses native ST-Link DAP (required by CubeIDE stm32h7x.cfg; preferred on V2J24+/V3)
            if sd is None or (sd / "interface/stlink-dap.cfg").is_file():
                cands.append(("interface/stlink-dap.cfg", "transport select dapdirect_swd"))
            if sd is None or (sd / "interface/stlink.cfg").is_file():
                cands.append(("interface/stlink.cfg", "transport select hla_swd"))
            return cands or [("interface/stlink-dap.cfg", "")]
        if self.interface_kind == "cmsis_dap":
            return [("interface/cmsis-dap.cfg", "transport select swd")]
        # auto: try cmsis-dap then stlink-dap then stlink
        return [
            ("interface/cmsis-dap.cfg", "transport select swd"),
            ("interface/stlink-dap.cfg", "transport select dapdirect_swd"),
            ("interface/stlink.cfg", "transport select hla_swd"),
        ]

    def _choose_target_cfg(self, scripts_dir: str) -> str:
        pt = self.probe_target
        for part in pt.split("+"):
            p = part.strip()
            if p.endswith(".cfg") and "interface/" not in p:
                return p
        return resolve_openocd_target_script(self.device, scripts_dir)

    def _serial_override(self) -> str:
        pt = self.probe_target
        if not pt or _parse_host_port(pt) is not None or pt.endswith(".cfg") or "interface/" in pt:
            return ""
        return pt

    def _detect_tcl_capabilities(self) -> None:
        assert self._tcl is not None
        try:
            tname = self._tcl.eval_checked("target current").strip()
            self._target_obj = tname
        except Exception:  # noqa: BLE001
            self._target_obj = ""
        # Probe DHCSR (0xE000EDF0) once to confirm DAP access & fastest memory/register primitives
        if self._target_obj:
            try:
                self._tcl.eval_checked(f"{self._target_obj} read_memory 0xE000EDF0 32 1")
                self._has_read_memory_obj = True
            except Exception:  # noqa: BLE001
                self._has_read_memory_obj = False
        if not self._has_read_memory_obj:
            try:
                self._tcl.eval_checked("read_memory 0xE000EDF0 32 1")
                self._has_read_memory_top = True
            except Exception:  # noqa: BLE001
                self._has_read_memory_top = False
        if self._target_obj:
            try:
                has_w = self._tcl.eval_checked(
                    f'expr {{[llength [info commands "{self._target_obj}"]] > 0}}'
                ).strip()
                if has_w == "1" and self._has_read_memory_obj:
                    self._has_write_memory_obj = True
            except Exception:  # noqa: BLE001
                pass
            try:
                # OpenOCD 0.12+ registers `get_reg` subcommand
                res = self._tcl.eval_checked(f"{self._target_obj} get_reg {{pc}}").strip()
                if "pc" in res.lower():
                    self._has_get_reg = True
            except Exception:  # noqa: BLE001
                self._has_get_reg = False

    def _connect_endpoint(self, host: str, port: int, mode: str) -> bool:
        cli = OpenOCDTclClient(host, port, timeout=2.5)
        cli.connect()
        self._tcl = cli
        self._tcl_endpoint = (host, int(port))
        self._detect_tcl_capabilities()
        if mode == "download":
            cli.eval_capture("reset run")
        self._connected = True
        return True

    def _ensure_tcl(self) -> OpenOCDTclClient:
        if self._proc is not None and self._proc.poll() is not None:
            tail = self._drainer.tail_text(limit=8, wait_s=0.1) if self._drainer is not None else ""
            raise ConnectionError(
                f"OpenOCD 进程已退出 (code={self._proc.returncode})"
                + (f": {tail}" if tail else "")
            )
        if self._tcl is not None and self._tcl.connected:
            return self._tcl
        if self._tcl_endpoint is not None and self._connected:
            cli = OpenOCDTclClient(self._tcl_endpoint[0], self._tcl_endpoint[1], timeout=2.5)
            cli.connect()
            self._tcl = cli
            self._cached_region_proc_key = None
            return cli
        raise RuntimeError("OpenOCD 未连接")

    def connect(self, mode: str = "attach") -> bool:
        with self._io_lock:
            ep = _parse_host_port(self.probe_target, default_host="127.0.0.1", default_port=6666)
            if ep is not None:
                host, port = ep
                try:
                    self._connect_endpoint(host, port, mode)
                except Exception as exc:
                    self.disconnect()
                    raise RuntimeError(
                        f"无法连接 OpenOCD Tcl 端口 {host}:{port}。\n"
                        "请确认 OpenOCD 正在运行且开启了 `tcl_port`（默认 6666）。\n"
                        f"原始错误: {exc}"
                    ) from exc
                self._probe = f"OpenOCD {host}:{port}"
                return True

            installs = find_openocd_installations()
            if not installs:
                raise RuntimeError(
                    "未找到 OpenOCD 可执行文件。\n"
                    "请安装 openocd（Linux: `sudo apt install openocd` 或安装 STM32CubeIDE；"
                    "Windows: 安装 STM32CubeIDE 或将 xPack OpenOCD 加入 PATH / OPENOCD_PATH），"
                    "或在「探针目标/地址」填入运行中 OpenOCD 的 host:6666。"
                )

            # Pick first OpenOCD install whose scripts dir actually holds the target script when available
            bin_path, scripts_dir = installs[0]
            target_cfg = self._choose_target_cfg(scripts_dir)
            if scripts_dir and not (Path(scripts_dir) / target_cfg).is_file():
                for cand_bin, cand_scr in installs[1:]:
                    cand_tgt = self._choose_target_cfg(cand_scr)
                    if cand_scr and (Path(cand_scr) / cand_tgt).is_file():
                        bin_path, scripts_dir = cand_bin, cand_scr
                        target_cfg = cand_tgt
                        break
            iface_cands = self._choose_interface_cfgs(scripts_dir)
            serial = self._serial_override()
            last_err = ""

            for iface_cfg, transport_cmd in iface_cands:
                tcl_port = _alloc_free_tcp_port()
                cmd: list[str] = [bin_path]
                if scripts_dir:
                    cmd.extend(["-s", Path(scripts_dir).as_posix()])
                # Define CubeIDE st_scripts optional vars so STM32H7 scripts never fail
                cmd.extend(["-c", f"set AP_NUM 0; set CLOCK_FREQ {self.speed_khz}"])
                cmd.extend(["-c", f"tcl_port {tcl_port}; gdb_port disabled; telnet_port disabled"])
                cmd.extend(["-f", Path(iface_cfg).as_posix()])
                if transport_cmd:
                    cmd.extend(["-c", transport_cmd])
                if serial:
                    cmd.extend(["-c", f'if {{[catch {{adapter serial "{serial}"}}]}} {{ catch {{hla_serial "{serial}"}} }}'])
                cmd.extend(["-f", Path(target_cfg).as_posix()])
                cmd.extend(["-c", f"adapter speed {self.speed_khz}; init"])

                proc: subprocess.Popen | None = None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        creationflags=_subprocess_creationflags(),
                    )
                    self._proc = proc
                    # Continuously drain stdout/stderr from startup through shutdown to prevent 64KB pipe deadlock
                    self._drainer = _PipeTailDrainer(proc.stdout, maxlen=80)
                    deadline = time.monotonic() + 7.0
                    cli: OpenOCDTclClient | None = None
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            out_txt = self._drainer.tail_text(limit=24, wait_s=0.15)
                            raise RuntimeError(out_txt or f"OpenOCD 退出码 {proc.returncode}")
                        try:
                            c = OpenOCDTclClient("127.0.0.1", tcl_port, timeout=2.5)
                            c.connect()
                            cli = c
                            break
                        except OSError:
                            time.sleep(0.05)
                    if cli is None:
                        tail_txt = self._drainer.tail_text(limit=16, wait_s=0.05)
                        raise RuntimeError(
                            "等待 OpenOCD Tcl 端口响应超时"
                            + (f"\nOpenOCD 输出:\n{tail_txt}" if tail_txt else "")
                        )
                    self._tcl = cli
                    self._tcl_endpoint = ("127.0.0.1", tcl_port)
                    self._detect_tcl_capabilities()
                    if mode == "download":
                        cli.eval_capture("reset run")
                    ver_lbl = Path(bin_path).name
                    self._probe = f"{self._probe_tag} ({ver_lbl} · {Path(target_cfg).stem})"
                    self._connected = True
                    return True
                except Exception as exc:
                    last_err = str(exc)
                    self.disconnect()
                    # If hla/stlink-dap doesn't match target (e.g. H7 requires stlink-dap), try next candidate
                    continue

            raise RuntimeError(
                f"OpenOCD 启动或连接 {self.device} 失败。\n"
                "请检查 SWD 连线、目标板供电、USB 权限 (udev) 及目标芯片配置。\n"
                f"详情: {last_err}"
            )

    def disconnect(self) -> None:
        with self._io_lock:
            self._connected = False
            self._tcl_endpoint = None
            self._cached_region_proc_key = None
            cli = self._tcl
            self._tcl = None
            if cli is not None:
                try:
                    if cli.connected:
                        cli.eval_raw("shutdown")
                except Exception:  # noqa: BLE001
                    pass
                cli.close()
            proc = self._proc
            self._proc = None
            drainer = self._drainer
            self._drainer = None
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.wait(timeout=0.6)
                except Exception:  # noqa: BLE001
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.8)
                    except Exception:  # noqa: BLE001
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except Exception:  # noqa: BLE001
                            pass
                if drainer is None and proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:  # noqa: BLE001
                        pass

    def tick(self) -> None:
        pass

    def _read_exact(self, addr: int, size: int) -> bytes:
        assert self._tcl is not None
        if size <= 0:
            return b""
        tgt = f"{self._target_obj} " if self._target_obj else ""
        # Use aligned 32-bit bulk read for side-effect-free RAM blocks
        if _is_side_effect_free_mem(addr, size) or (size >= 4 and (addr & 3) == 0 and (size & 3) == 0):
            a0 = int(addr) & ~3
            end0 = (int(addr) + int(size) + 3) & ~3
            nwords = (end0 - a0) // 4
            if self._has_read_memory_obj and self._target_obj:
                raw_txt = self._tcl.eval_checked(f"{self._target_obj} read_memory 0x{a0:X} 32 {nwords}")
                raw = _parse_openocd_read_memory_list(raw_txt, 32)
            elif self._has_read_memory_top:
                raw_txt = self._tcl.eval_checked(f"read_memory 0x{a0:X} 32 {nwords}")
                raw = _parse_openocd_read_memory_list(raw_txt, 32)
            else:
                cap = self._tcl.eval_capture(f"{tgt}mdw 0x{a0:X} {nwords}")
                raw = _parse_openocd_md_output(cap, 32)
            off = int(addr) - a0
            return raw[off : off + int(size)]

        # Exact MMIO / unaligned width
        width = 16 if (size == 2 and (addr & 1) == 0) else 8
        count = size // 2 if width == 16 else size
        if self._has_read_memory_obj and self._target_obj:
            raw_txt = self._tcl.eval_checked(f"{self._target_obj} read_memory 0x{addr:X} {width} {count}")
            return _parse_openocd_read_memory_list(raw_txt, width)[:size]
        if self._has_read_memory_top:
            raw_txt = self._tcl.eval_checked(f"read_memory 0x{addr:X} {width} {count}")
            return _parse_openocd_read_memory_list(raw_txt, width)[:size]
        cmd_nm = "mdh" if width == 16 else "mdb"
        cap = self._tcl.eval_capture(f"{tgt}{cmd_nm} 0x{addr:X} {count}")
        return _parse_openocd_md_output(cap, width)[:size]

    def read(self, addr: int, size: int) -> bytes:
        with self._io_lock:
            if not self._connected:
                raise RuntimeError("OpenOCD 未连接")
            self._tcl = self._ensure_tcl()
            return self._read_exact(addr, size)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        """Batch OpenOCD RAM region reads cleanly in a single Tcl round-trip when possible."""
        with self._io_lock:
            if not self._connected:
                raise RuntimeError("OpenOCD 未连接")
            if not regions:
                return {}
            tcl = self._ensure_tcl()
            self._tcl = tcl
            # Fast compiled Jim Tcl proc batching (skips per-tick script parsing & fuses multi-block RTT)
            if (self._has_read_memory_obj and self._target_obj) or self._has_read_memory_top:
                prefix = f"{self._target_obj} read_memory" if (self._has_read_memory_obj and self._target_obj) else "read_memory"
                if len(regions) >= 1 and all(_is_side_effect_free_mem(r.addr, r.size) for r in regions):
                    spans: list[tuple[ReadRegion, int, int, int]] = []
                    parts_body: list[str] = []
                    for r in regions:
                        a0 = int(r.addr) & ~3
                        end0 = (int(r.addr) + int(r.size) + 3) & ~3
                        nw = (end0 - a0) // 4
                        spans.append((r, a0, nw, int(r.addr) - a0))
                        parts_body.append(f"[{prefix} 0x{a0:X} 32 {nw}]")
                    layout_key = (prefix, tuple((a0, nw) for _, a0, nw, _ in spans))
                    try:
                        if self._cached_region_proc_key != layout_key:
                            joined = "|".join(parts_body)
                            proc_def = (
                                f'proc _ld_p {{}} {{if {{[catch {{set _r "{joined}"}} _e]}} '
                                f'{{return "ERR:$_e"}}; return "OK:$_r"}}'
                            )
                            tcl.eval_checked(proc_def)
                            self._cached_region_proc_key = layout_key
                        raw_res = tcl.eval_raw("_ld_p").rstrip("\r\n")
                        if not raw_res.startswith("OK:"):
                            raise RuntimeError(raw_res or "OpenOCD _ld_p 失败")
                        parsed = _parse_batched_read_chunks(spans, raw_res[3:])
                        if parsed is not None:
                            return parsed
                    except (TimeoutError, ConnectionError, OSError):
                        self._cached_region_proc_key = None
                        raise
                    except Exception:  # noqa: BLE001
                        # Clear stale proc cache (e.g. external OpenOCD restarted) and fall back cleanly
                        self._cached_region_proc_key = None
                        if len(regions) > 1:
                            parts = [f'lappend _out [join {b} ","]' for b in parts_body]
                            script = 'set _out [list]; ' + "; ".join(parts) + '; join $_out "|"'
                            try:
                                res_str = tcl.eval_checked(script)
                                parsed = _parse_batched_read_chunks(spans, res_str)
                                if parsed is not None:
                                    return parsed
                            except (TimeoutError, ConnectionError, OSError):
                                # Never cascade a dead/stalled transport into N sequential per-region timeouts
                                raise
                            except Exception:  # noqa: BLE001
                                pass
            return {id(r): self._read_exact(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        with self._io_lock:
            if not self._connected:
                raise RuntimeError("OpenOCD 未连接")
            self._tcl = self._ensure_tcl()
            if not data:
                return
            tgt = f"{self._target_obj} " if self._target_obj else ""
            # Word-aligned multiple-of-4 write uses fast 32-bit write
            if (int(addr) & 3) == 0 and (len(data) & 3) == 0:
                words = struct.unpack(f"<{len(data) // 4}I", data)
                if self._has_write_memory_obj and self._target_obj:
                    w_list = " ".join(f"0x{w:08X}" for w in words)
                    self._tcl.eval_checked(f"{self._target_obj} write_memory 0x{addr:X} 32 {{{w_list}}}")
                    return
                for i, w in enumerate(words):
                    self._tcl.eval_capture(f"{tgt}mww 0x{int(addr) + i * 4:X} 0x{w:08X}")
                return
            if len(data) == 2 and (int(addr) & 1) == 0:
                val16 = struct.unpack("<H", data)[0]
                if self._has_write_memory_obj and self._target_obj:
                    self._tcl.eval_checked(f"{self._target_obj} write_memory 0x{addr:X} 16 {{0x{val16:04X}}}")
                    return
                self._tcl.eval_capture(f"{tgt}mwh 0x{addr:X} 0x{val16:04X}")
                return
            if self._has_write_memory_obj and self._target_obj:
                b_list = " ".join(f"0x{b:02X}" for b in data)
                self._tcl.eval_checked(f"{self._target_obj} write_memory 0x{addr:X} 8 {{{b_list}}}")
                return
            for i, b in enumerate(data):
                self._tcl.eval_capture(f"{tgt}mwb 0x{int(addr) + i:X} 0x{b:02X}")

    def is_halted(self) -> bool:
        with self._io_lock:
            if not self._connected or self._tcl is None:
                return False
            try:
                if self._target_obj:
                    st = self._tcl.eval_checked(f"{self._target_obj} curstate").strip().lower()
                else:
                    st = self._tcl.eval_capture("curstate").strip().lower()
                if "halt" in st:
                    return True
                if "run" in st:
                    return False
            except Exception:  # noqa: BLE001
                pass
            try:
                return self._coredebug_is_halted()
            except Exception:  # noqa: BLE001
                return False

    def _read_openocd_registers_unlocked(self) -> dict[str, int]:
        out: dict[str, int] = {}
        assert self._tcl is not None
        if self._has_get_reg and self._target_obj:
            names = [
                "r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7",
                "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc",
                "xpsr", "msp", "psp", "primask", "basepri", "faultmask", "control",
            ]
            try:
                raw = self._tcl.eval_checked(f"{self._target_obj} get_reg {{{' '.join(names)}}}")
                toks = raw.strip().split()
                for i in range(0, len(toks) - 1, 2):
                    canon = _CORTEX_M_REG_ALIASES.get(toks[i].lower())
                    if canon:
                        out[canon] = int(toks[i + 1], 0) & 0xFFFFFFFF
            except Exception:  # noqa: BLE001
                out.clear()
        if not out:
            try:
                txt = self._tcl.eval_capture("reg")
                for line in txt.splitlines():
                    m = re.match(r"^\(\d+\)\s*([A-Za-z0-9_]+)\s*\(/[^)]*\)\s*:\s*(0x[0-9a-fA-F]+|\d+)", line.strip())
                    if m:
                        canon = _CORTEX_M_REG_ALIASES.get(m.group(1).lower())
                        if canon:
                            out[canon] = int(m.group(2), 0) & 0xFFFFFFFF
            except Exception:  # noqa: BLE001
                pass
        wanted = {
            "R0", "R1", "R2", "R3", "R4", "R5", "R6", "R7",
            "R8", "R9", "R10", "R11", "R12", "SP", "LR", "PC",
            "xPSR", "MSP", "PSP", "CONTROL", "PRIMASK", "FAULTMASK", "BASEPRI",
        }
        missing = wanted - set(out.keys())
        if missing:
            out.update(self._coredebug_read_regs(missing))
        return out

    def halt_core(self) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._tcl is None:
                raise RuntimeError("OpenOCD 未连接")
            self._tcl.eval_capture("halt")
            regs = self._read_openocd_registers_unlocked()
            pc_txt = f"PC=0x{regs['PC']:08X}" if "PC" in regs else ""
            return True, pc_txt

    def resume_core(self) -> bool:
        with self._io_lock:
            if not self._connected or self._tcl is None:
                return False
            self._tcl.eval_capture("resume")
            return True

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._tcl is None:
                raise RuntimeError("OpenOCD 未连接")
            self._tcl.eval_capture("reset halt" if halt else "reset run")
            if halt:
                regs = self._read_openocd_registers_unlocked()
                return True, (f"PC=0x{regs['PC']:08X}" if "PC" in regs else "")
            return True, ""

    def read_fault_context(self, scenario: str = "") -> dict:
        _ = scenario
        with self._io_lock:
            if not self._connected or self._tcl is None:
                raise RuntimeError("OpenOCD 未连接")
            was_halted = self.is_halted()
            if not was_halted:
                self._tcl.eval_capture("halt")
            core_regs = self._read_openocd_registers_unlocked()
            ctx = _assemble_fault_context(
                target_mode=self._probe_tag,
                was_halted=was_halted,
                now_halted=True,
                auto_resumed=False,
                core_regs=core_regs,
                read_mem_fn=self._read_exact,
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


# ---------------------------------------------------------------------------
# GDB Remote Serial Protocol (RSP) Client & Backends
# ---------------------------------------------------------------------------

def _gdb_checksum(payload: bytes) -> bytes:
    return f"{sum(payload) & 0xFF:02x}".encode("ascii")


def _gdb_encode_packet(payload: str | bytes) -> bytes:
    raw = payload.encode("latin-1") if isinstance(payload, str) else payload
    return b"$" + raw + b"#" + _gdb_checksum(raw)


def _gdb_escape_binary(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b in (0x23, 0x24, 0x2A, 0x7D):  # '#', '$', '*', '}'
            out.append(0x7D)
            out.append(b ^ 0x20)
        else:
            out.append(b)
    return bytes(out)


def _gdb_decode_rle(payload: bytes) -> bytes:
    """Expand GDB RSP run-length encoding (``c*N`` repeats ``c`` ``N - 29`` extra times)."""
    if b"*" not in payload:
        return payload
    out = bytearray()
    i = 0
    n = len(payload)
    while i < n:
        b = payload[i]
        if b == 0x2A and out and i + 1 < n:
            rep_c = payload[i + 1]
            if 32 <= rep_c <= 126:
                out.extend(bytes([out[-1]]) * (rep_c - 29))
                i += 2
                continue
        out.append(b)
        i += 1
    return bytes(out)


class GdbRspClient:
    """Minimal, thread-safe GDB Remote Serial Protocol client over TCP."""

    def __init__(self, host: str = "127.0.0.1", port: int = 3333, timeout: float = 2.5) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._rx_buf = bytearray()
        self._no_ack = False
        self._packet_size = 1024
        self._reg_map: dict[str, tuple[int, int]] = {}  # canonical_name -> (regnum, size_bytes)
        self._lock = threading.RLock()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def packet_size(self) -> int:
        return self._packet_size

    @property
    def register_map(self) -> dict[str, tuple[int, int]]:
        return dict(self._reg_map)

    def connect(self) -> None:
        with self._lock:
            self.close()
            s = socket.create_connection((self.host, self.port), timeout=self.timeout)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            s.settimeout(self.timeout)
            self._sock = s
            self._rx_buf.clear()
            self._no_ack = False
            self._reg_map.clear()

            # Negotiate features and faster NoAck mode when supported
            sup = self.command("qSupported:swbreak+;hwbreak+;qRelocInsn-;xmlRegisters=arm")
            m_ps = re.search(r"PacketSize=([0-9a-fA-F]+)", sup)
            if m_ps:
                self._packet_size = max(128, min(16384, int(m_ps.group(1), 16)))
            if "QStartNoAckMode+" in sup:
                if self.command("QStartNoAckMode") == "OK":
                    self._no_ack = True
            if "qXfer:features:read+" in sup:
                self._load_target_xml()

    def close(self) -> None:
        with self._lock:
            s = self._sock
            self._sock = None
            self._rx_buf.clear()
            self._no_ack = False
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

    def _recv_packet(self) -> bytes:
        s = self._sock
        if s is None:
            raise ConnectionError("GDB RSP 未连接")
        while True:
            # Drop leading ack bytes '+', '-' before next '$'
            while self._rx_buf and self._rx_buf[0] in (0x2B, 0x2D, 0x0A, 0x0D):
                if self._rx_buf[0] == 0x2D and not self._no_ack:
                    del self._rx_buf[0]
                    raise _GdbNackError()
                del self._rx_buf[0]

            start = self._rx_buf.find(b"$")
            if start < 0:
                async_idx = self._rx_buf.find(b"%")
                if async_idx >= 0:
                    end_a = self._rx_buf.find(b"#", async_idx)
                    if end_a >= 0 and len(self._rx_buf) >= end_a + 3:
                        del self._rx_buf[: end_a + 3]
                        continue
                chunk = s.recv(65536)
                if not chunk:
                    raise ConnectionError("GDB Server 断开连接")
                self._rx_buf.extend(chunk)
                continue

            if start > 0:
                del self._rx_buf[:start]

            hash_idx = self._rx_buf.find(b"#", 1)
            if hash_idx < 0 or len(self._rx_buf) < hash_idx + 3:
                chunk = s.recv(65536)
                if not chunk:
                    raise ConnectionError("GDB Server 断开连接")
                self._rx_buf.extend(chunk)
                continue

            payload = bytes(self._rx_buf[1:hash_idx])
            csum_bytes = bytes(self._rx_buf[hash_idx + 1 : hash_idx + 3])
            del self._rx_buf[: hash_idx + 3]
            try:
                expected = int(csum_bytes.decode("ascii"), 16)
            except ValueError:
                expected = -1
            if (sum(payload) & 0xFF) != expected:
                if not self._no_ack:
                    s.sendall(b"-")
                raise _GdbNackError()
            if not self._no_ack:
                s.sendall(b"+")
            return _gdb_decode_rle(payload)

    def command_bytes(self, payload: str | bytes, expect_reply: bool = True) -> bytes:
        with self._lock:
            s = self._sock
            if s is None:
                raise ConnectionError("GDB RSP 未连接")
            pkt = _gdb_encode_packet(payload)
            try:
                for _attempt in range(3):
                    s.sendall(pkt)
                    if not expect_reply:
                        return b""
                    try:
                        return self._recv_packet()
                    except _GdbNackError:
                        continue
            except Exception:
                self.close()
                raise
            self.close()
            raise RuntimeError("GDB RSP 传输校验连续失败 (NACK)")

    def command(self, payload: str) -> str:
        return self.command_bytes(payload, expect_reply=True).decode("latin-1")

    def send_interrupt(self) -> None:
        with self._lock:
            if self._sock is not None:
                self._sock.sendall(b"\x03")

    def read_xfer(self, annex: str) -> str:
        buf: list[str] = []
        offset = 0
        chunk_sz = max(256, min(4095, self._packet_size - 16))
        while True:
            resp = self.command(f"qXfer:features:read:{annex}:{offset:x},{chunk_sz:x}")
            if not resp or resp.startswith("E"):
                break
            kind, body = resp[0], resp[1:]
            buf.append(body)
            offset += len(body.encode("latin-1"))
            if kind == "l" or not body:
                break
        return "".join(buf)

    def _load_target_xml(self, annex: str = "target.xml", next_regnum: int = 0) -> int:
        txt = self.read_xfer(annex)
        if not txt.strip():
            return next_regnum
        try:
            root = ET.fromstring(txt)
        except ET.ParseError:
            if "xi:" in txt and "xmlns:xi" not in txt:
                patched = re.sub(
                    r"<(target|feature)\b",
                    r'<\1 xmlns:xi="http://www.w3.org/2001/XInclude"',
                    txt,
                    count=1,
                )
                try:
                    root = ET.fromstring(patched)
                except ET.ParseError:
                    return next_regnum
            else:
                return next_regnum
        cur_num = next_regnum
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "include":
                href = elem.attrib.get("href", "").strip()
                if href:
                    cur_num = self._load_target_xml(href, cur_num)
            elif tag == "reg":
                if "regnum" in elem.attrib:
                    try:
                        cur_num = int(elem.attrib["regnum"], 0)
                    except ValueError:
                        pass
                name = str(elem.attrib.get("name", "")).strip()
                bits = int(elem.attrib.get("bitsize", "32") or "32")
                canon = _CORTEX_M_REG_ALIASES.get(re.sub(r"[^a-z0-9]", "", name.lower()))
                if canon and bits <= 64 and canon not in self._reg_map:
                    self._reg_map[canon] = (cur_num, max(4, (bits + 7) // 8))
                cur_num += 1
        return cur_num

    def read_memory(self, addr: int, size: int) -> bytes:
        if size <= 0:
            return b""
        with self._lock:
            max_chunk = max(32, min(2048, (self._packet_size - 16) // 2))
            out = bytearray()
            cur = int(addr)
            rem = int(size)
            while rem > 0:
                take = min(rem, max_chunk)
                resp = self.command(f"m{cur:x},{take:x}")
                if not resp or resp.startswith("E"):
                    raise RuntimeError(f"GDB 读取内存失败 @ 0x{cur:08X} ({take} B): {resp or '无响应'}")
                part = bytes.fromhex(resp)
                out.extend(part)
                cur += len(part)
                rem -= len(part)
                if not part:
                    break
            return bytes(out[:size])

    def write_memory(self, addr: int, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            max_chunk = max(16, min(512, (self._packet_size - 32) // 2))
            off = 0
            while off < len(data):
                chunk = data[off : off + max_chunk]
                cur = int(addr) + off
                # Prefer binary 'X' write when supported; transparently fall back to hex 'M'
                hdr = f"X{cur:x},{len(chunk):x}:".encode("ascii")
                resp = self.command_bytes(hdr + _gdb_escape_binary(chunk)).decode("latin-1")
                if resp == "":
                    resp = self.command(f"M{cur:x},{len(chunk):x}:{chunk.hex()}")
                if resp != "OK":
                    raise RuntimeError(f"GDB 写入内存失败 @ 0x{cur:08X}: {resp or '不支持'}")
                off += len(chunk)

    def monitor(self, cmd: str) -> str:
        """Run ``qRcmd,<hex>`` monitor command and collect ``O<hex>`` console output."""
        with self._lock:
            hex_cmd = cmd.encode("utf-8").hex()
            s = self._sock
            if s is None:
                raise ConnectionError("GDB RSP 未连接")
            pkt = _gdb_encode_packet(f"qRcmd,{hex_cmd}")
            try:
                s.sendall(pkt)
                lines: list[str] = []
                while True:
                    raw = self._recv_packet().decode("latin-1")
                    if raw in ("OK", ""):
                        return "".join(lines)
                    if raw.startswith("O") and len(raw) >= 3:
                        try:
                            lines.append(bytes.fromhex(raw[1:]).decode("utf-8", errors="replace"))
                        except ValueError:
                            lines.append(raw[1:])
                        continue
                    if raw.startswith("E"):
                        raise RuntimeError(f"monitor `{cmd}` 失败: {raw}")
                    return "".join(lines)
            except (TimeoutError, ConnectionError, OSError):
                self.close()
                raise

    def read_registers(self) -> dict[str, int]:
        """Read ARM Cortex-M registers via target XML ``p`` packets or standard ``g`` packet."""
        with self._lock:
            out: dict[str, int] = {}
            if self._reg_map:
                for canon, (idx, nbytes) in self._reg_map.items():
                    resp = self.command(f"p{idx:x}")
                    if resp and not resp.startswith("E") and "x" not in resp.lower():
                        try:
                            raw = bytes.fromhex(resp)
                            out[canon] = int.from_bytes(raw[:4], "little") & 0xFFFFFFFF
                        except ValueError:
                            pass
                if out:
                    return out
            # Fallback: ARM standard `g` register packet (R0..R12, SP, LR, PC, xPSR)
            g_resp = self.command("g")
            if g_resp and not g_resp.startswith("E"):
                try:
                    raw = bytes.fromhex(g_resp.replace("xx", "00"))
                    nwords = len(raw) // 4
                    words = struct.unpack(f"<{nwords}I", raw[: nwords * 4]) if nwords > 0 else ()
                    for i in range(min(13, len(words))):
                        out[f"R{i}"] = int(words[i])
                    if len(words) > 13:
                        out["SP"] = int(words[13])
                    if len(words) > 14:
                        out["LR"] = int(words[14])
                    if len(words) > 15:
                        out["PC"] = int(words[15])
                    # Some GDB stubs omit FPU regs and put xPSR at index 16 or 25
                    if len(words) > 25:
                        out["xPSR"] = int(words[25])
                    elif len(words) > 16:
                        out["xPSR"] = int(words[16])
                except ValueError:
                    pass
            return out


class _GdbNackError(Exception):
    pass


class GdbServerBackend(_CoreDebugMixin):
    """Generic GDB RSP Backend (remote ``host:port`` or subclass-managed GDB server subprocess)."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        probe_target: str = "",
        probe_label: str = "GDB Server",
        default_port: int = 3333,
    ) -> None:
        self.device = str(device or "STM32F407IG").strip()
        self.speed_khz = max(10, int(speed_khz))
        self.probe_target = str(probe_target or "").strip()
        self._probe_tag = probe_label
        self._default_port = int(default_port)
        self._connected = False
        self._probe = ""
        self._io_lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._drainer: _PipeTailDrainer | None = None
        self._gdb: GdbRspClient | None = None
        self._gdb_endpoint: tuple[str, int] | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def probe_info(self) -> str:
        return self._probe

    @property
    def probe_tag(self) -> str:
        return self._probe_tag

    def _build_launch_command(self, port: int) -> list[str] | None:
        """Subclasses override to spawn a managed local GDB server; base connects externally."""
        _ = port
        return None

    def _ensure_gdb(self) -> GdbRspClient:
        if self._proc is not None and self._proc.poll() is not None:
            tail = self._drainer.tail_text(limit=8, wait_s=0.1) if self._drainer is not None else ""
            raise ConnectionError(
                f"{self._probe_tag} 进程已退出 (code={self._proc.returncode})"
                + (f": {tail}" if tail else "")
            )
        if self._gdb is not None and self._gdb.connected:
            return self._gdb
        if self._gdb_endpoint is not None and self._connected:
            cli = GdbRspClient(self._gdb_endpoint[0], self._gdb_endpoint[1], timeout=2.5)
            cli.connect()
            self._gdb = cli
            return cli
        raise RuntimeError(f"{self._probe_tag} 未连接")

    def connect(self, mode: str = "attach") -> bool:
        with self._io_lock:
            ep = _parse_host_port(self.probe_target, default_host="127.0.0.1", default_port=self._default_port)
            if ep is not None:
                host, port = ep
                cli = GdbRspClient(host, port, timeout=2.5)
                try:
                    cli.connect()
                    self._gdb = cli
                    self._gdb_endpoint = (host, int(port))
                    self._connected = True
                    if mode == "download":
                        self.reset_core(halt=False)
                except Exception as exc:
                    self.disconnect()
                    raise RuntimeError(
                        f"无法连接 GDB Server ({host}:{port})。\n"
                        "请确认 OpenOCD / probe-rs / ST-LINK_gdbserver / JLinkGDBServer 正在监听该端口。\n"
                        f"原始错误: {exc}"
                    ) from exc
                self._probe = f"{self._probe_tag} {host}:{port}"
                return True

            port = _alloc_free_tcp_port()
            cmd = self._build_launch_command(port)
            if not cmd:
                cli = GdbRspClient("127.0.0.1", self._default_port, timeout=2.5)
                try:
                    cli.connect()
                    self._gdb = cli
                    self._gdb_endpoint = ("127.0.0.1", self._default_port)
                    self._connected = True
                    if mode == "download":
                        self.reset_core(halt=False)
                except Exception as exc:
                    self.disconnect()
                    raise RuntimeError(
                        f"无法连接默认 GDB Server 127.0.0.1:{self._default_port}。\n"
                        "请在「探针目标/地址」中填写实际 host:port，或选择对应托管驱动。\n"
                        f"原始错误: {exc}"
                    ) from exc
                self._probe = f"{self._probe_tag} 127.0.0.1:{self._default_port}"
                return True

            proc: subprocess.Popen | None = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_subprocess_creationflags(),
                )
                self._proc = proc
                self._drainer = _PipeTailDrainer(proc.stdout, maxlen=80)
                deadline = time.monotonic() + 7.0
                cli = None
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out_txt = self._drainer.tail_text(limit=24, wait_s=0.15)
                        raise RuntimeError(out_txt or f"{self._probe_tag} 退出码 {proc.returncode}")
                    try:
                        c = GdbRspClient("127.0.0.1", port, timeout=2.5)
                        c.connect()
                        cli = c
                        break
                    except OSError:
                        time.sleep(0.06)
                if cli is None:
                    tail_txt = self._drainer.tail_text(limit=16, wait_s=0.05)
                    raise RuntimeError(
                        f"等待 {self._probe_tag} GDB 端口超时"
                        + (f"\n输出:\n{tail_txt}" if tail_txt else "")
                    )
                self._gdb = cli
                self._gdb_endpoint = ("127.0.0.1", port)
                self._connected = True
                if mode == "download":
                    self.reset_core(halt=False)
                self._probe = f"{self._probe_tag} ({Path(cmd[0]).name})"
                return True
            except Exception as exc:
                self.disconnect()
                raise RuntimeError(f"{self._probe_tag} 启动/连接失败: {exc}") from exc

    def disconnect(self) -> None:
        with self._io_lock:
            self._connected = False
            self._gdb_endpoint = None
            cli = self._gdb
            self._gdb = None
            if cli is not None:
                try:
                    cli.command_bytes("D", expect_reply=False)
                except Exception:  # noqa: BLE001
                    pass
                cli.close()
            proc = self._proc
            self._proc = None
            drainer = self._drainer
            self._drainer = None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.8)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except Exception:  # noqa: BLE001
                        pass
                if drainer is None and proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:  # noqa: BLE001
                        pass

    def tick(self) -> None:
        pass

    def _read_exact(self, addr: int, size: int) -> bytes:
        assert self._gdb is not None
        if size <= 0:
            return b""
        if _is_side_effect_free_mem(addr, size):
            a0 = int(addr) & ~3
            end0 = (int(addr) + int(size) + 3) & ~3
            raw = self._gdb.read_memory(a0, end0 - a0)
            off = int(addr) - a0
            return raw[off : off + int(size)]
        return self._gdb.read_memory(addr, size)

    def read(self, addr: int, size: int) -> bytes:
        with self._io_lock:
            if not self._connected:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            self._gdb = self._ensure_gdb()
            return self._read_exact(addr, size)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        with self._io_lock:
            if not self._connected:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            self._gdb = self._ensure_gdb()
            return {id(r): self._read_exact(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        with self._io_lock:
            if not self._connected:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            self._gdb = self._ensure_gdb()
            self._gdb.write_memory(addr, data)

    def is_halted(self) -> bool:
        with self._io_lock:
            if not self._connected or self._gdb is None:
                return False
            try:
                return self._coredebug_is_halted()
            except Exception:  # noqa: BLE001
                return False

    def halt_core(self) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._gdb is None:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            try:
                self._coredebug_halt()
            except Exception:  # noqa: BLE001
                self._gdb.monitor("halt")
            regs = self._read_regs_with_fallback()
            pc_txt = f"PC=0x{regs['PC']:08X}" if "PC" in regs else ""
            return True, pc_txt

    def resume_core(self) -> bool:
        with self._io_lock:
            if not self._connected or self._gdb is None:
                return False
            try:
                self._coredebug_resume()
                return True
            except Exception:  # noqa: BLE001
                try:
                    self._gdb.monitor("resume")
                except Exception:  # noqa: BLE001
                    self._gdb.command_bytes("c", expect_reply=False)
                return True

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._gdb is None:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            done = False
            try:
                self._gdb.monitor("reset halt" if halt else "reset")
                done = True
            except Exception:  # noqa: BLE001
                pass
            if not done or (halt and not self.is_halted()):
                self._coredebug_reset(halt=halt)
            elif not halt and self.is_halted():
                # ST-LINK_gdbserver `monitor reset` leaves the target halted until resumed
                self.resume_core()
            if halt:
                regs = self._read_regs_with_fallback()
                return True, (f"PC=0x{regs['PC']:08X}" if "PC" in regs else "")
            return True, ""

    def _read_regs_with_fallback(self) -> dict[str, int]:
        assert self._gdb is not None
        out = self._gdb.read_registers()
        wanted = {
            "R0", "R1", "R2", "R3", "R4", "R5", "R6", "R7",
            "R8", "R9", "R10", "R11", "R12", "SP", "LR", "PC",
            "xPSR", "MSP", "PSP", "CONTROL", "PRIMASK", "FAULTMASK", "BASEPRI",
        }
        missing = wanted - set(out.keys())
        if missing:
            out.update(self._coredebug_read_regs(missing))
        return out

    def read_fault_context(self, scenario: str = "") -> dict:
        _ = scenario
        with self._io_lock:
            if not self._connected or self._gdb is None:
                raise RuntimeError(f"{self._probe_tag} 未连接")
            was_halted = self.is_halted()
            if not was_halted:
                self.halt_core()
            core_regs = self._read_regs_with_fallback()
            ctx = _assemble_fault_context(
                target_mode=self._probe_tag,
                was_halted=was_halted,
                now_halted=True,
                auto_resumed=False,
                core_regs=core_regs,
                read_mem_fn=self._read_exact,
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


class ProbeRsBackend(GdbServerBackend):
    """Managed ``probe-rs gdb`` backend (or remote probe-rs GDB endpoint)."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        probe_target: str = "",
        probe_label: str = "probe-rs",
    ) -> None:
        super().__init__(
            device=device,
            speed_khz=speed_khz,
            probe_target=probe_target,
            probe_label=probe_label,
            default_port=1337,
        )

    def _build_launch_command(self, port: int) -> list[str] | None:
        bin_p = find_probe_rs_path()
        if not bin_p:
            raise RuntimeError(
                "未找到 `probe-rs` 命令行工具。\n"
                "请通过 `cargo install probe-rs-tools` 或发布包安装 probe-rs 并加入 PATH / PROBE_RS_PATH，"
                "或在「探针目标/地址」填写已有 `probe-rs gdb` 的 host:port。"
            )
        help_txt = ""
        try:
            cp = subprocess.run(
                [bin_p, "gdb", "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.0,
                creationflags=_subprocess_creationflags(),
            )
            help_txt = (cp.stdout or "") + "\n" + (cp.stderr or "")
        except Exception:  # noqa: BLE001
            pass

        chip = resolve_probe_rs_chip(self.device)[0]
        cmd = [bin_p, "gdb", "--chip", chip]
        if "--gdb-connection-string" in help_txt:
            cmd.extend(["--gdb-connection-string", f"127.0.0.1:{port}"])
        else:
            cmd.extend(["--gdb", f"127.0.0.1:{port}"])
        if "--speed" in help_txt:
            cmd.extend(["--speed", str(self.speed_khz)])
        if self.probe_target and _parse_host_port(self.probe_target) is None and "--probe" in help_txt:
            cmd.extend(["--probe", self.probe_target])
        return cmd


class STLinkGdbServerBackend(GdbServerBackend):
    """Managed ``ST-LINK_gdbserver`` (STM32CubeIDE) or ``st-util`` backend for ST-Link probes."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        probe_target: str = "",
        probe_label: str = "ST-Link",
    ) -> None:
        super().__init__(
            device=device,
            speed_khz=speed_khz,
            probe_target=probe_target,
            probe_label=probe_label,
            default_port=61234,
        )

    def _build_launch_command(self, port: int) -> list[str] | None:
        st_paths = find_stlink_gdbserver_paths()
        if st_paths:
            bin_p, cp_dir = st_paths[0]
            cmd = [bin_p, "-g", "-d", "-e", "-p", str(port), "--frequency", str(self.speed_khz)]
            if cp_dir:
                cmd.extend(["-cp", cp_dir])
            if self.probe_target and _parse_host_port(self.probe_target) is None:
                cmd.extend(["-i", self.probe_target])
            return cmd
        st_util = find_stutil_path()
        if st_util:
            cmd = [st_util, "-p", str(port), "--no-reset"]
            if self.probe_target and _parse_host_port(self.probe_target) is None:
                cmd.extend(["--serial", self.probe_target])
            return cmd
        raise RuntimeError(
            "未找到 ST-LINK_gdbserver 或 st-util。\n"
            "请安装 STM32CubeIDE（内置 ST-LINK_gdbserver）或 stlink-tools (`st-util`)。"
        )

    def connect(self, mode: str = "attach") -> bool:
        ok = super().connect(mode=mode)
        # ST-LINK_gdbserver halts on initial GDB client attach even with `-g`;
        # resume healthy running targets automatically while preserving active HardFault halts.
        if ok and mode != "download" and self.is_halted():
            try:
                cfsr = self._read_u32(0xE000_ED28)
                hfsr = self._read_u32(0xE000_ED2C)
                if cfsr == 0 and (hfsr & 0xC000_0002) == 0:
                    self.resume_core()
            except Exception:  # noqa: BLE001
                pass
        return ok


# ---------------------------------------------------------------------------
# PyOCD Python API Backend
# ---------------------------------------------------------------------------

class PyOCDBackend(_CoreDebugMixin):
    """Direct ``pyocd`` Python API backend (CMSIS-DAP / ST-Link / J-Link / Picoprobe)."""

    def __init__(
        self,
        device: str = "STM32F407IG",
        speed_khz: int = 4000,
        probe_family: str = "",
        probe_target: str = "",
        probe_label: str = "pyOCD",
    ) -> None:
        self.device = str(device or "STM32F407IG").strip()
        self.speed_khz = max(10, int(speed_khz))
        self.probe_family = str(probe_family or "").strip().lower()
        self.probe_target = str(probe_target or "").strip()
        self._probe_tag = probe_label
        self._connected = False
        self._probe = ""
        self._io_lock = threading.RLock()
        self._session = None
        self._target = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def probe_info(self) -> str:
        return self._probe

    @property
    def probe_tag(self) -> str:
        return self._probe_tag

    @staticmethod
    def _pick_unique_id(probes: Sequence, family: str, explicit: str) -> str | None:
        if explicit:
            return explicit
        if not family:
            return getattr(probes[0], "unique_id", None) if probes else None
        for p in probes:
            txt = f"{getattr(p, 'description', '')} {getattr(p, 'vendor_name', '')} {getattr(p, 'product_name', '')}".lower()
            if family == "cmsis_dap" and any(k in txt for k in ("cmsis", "dap", "pico")):
                return getattr(p, "unique_id", None)
            if family == "stlink" and ("stlink" in txt or "st-link" in txt):
                return getattr(p, "unique_id", None)
        return None

    def connect(self, mode: str = "attach") -> bool:
        try:
            from pyocd.core.helpers import ConnectHelper
        except ImportError as exc:
            raise RuntimeError(
                "未安装 `pyocd` Python 包。\n"
                "可运行 `pip install pyocd`（或 `pip install \".[probes]\"`），"
                "或改用 OpenOCD / ST-LINK_gdbserver / probe-rs。"
            ) from exc

        with self._io_lock:
            probes = list(ConnectHelper.get_all_connected_probes(blocking=False) or [])
            if not probes:
                raise RuntimeError("pyOCD 未发现任何已连接的调试探针（请检查 USB 连接或 udev/WinUSB 驱动）。")

            uid = self._pick_unique_id(probes, self.probe_family, self.probe_target)
            if self.probe_family in ("cmsis_dap", "stlink") and uid is None and not self.probe_target:
                raise RuntimeError(f"pyOCD 未发现匹配的 {self._probe_tag} 探针。")

            # Try requested device target first, then generic Cortex-M fallback so missing packs don't block RAM access
            dev_slug = re.sub(r"[^a-z0-9_]", "", self.device.lower())
            target_cands: list[str] = []
            if dev_slug:
                target_cands.append(dev_slug)
            if "cortex_m" not in target_cands:
                target_cands.append("cortex_m")

            last_exc: Exception | None = None
            for tgt_name in target_cands:
                sess = None
                try:
                    sess = ConnectHelper.session_with_chosen_probe(
                        blocking=False,
                        unique_id=uid,
                        target_override=tgt_name,
                        connect_mode="attach",
                        frequency=self.speed_khz * 1000,
                    )
                    if sess is None:
                        continue
                    sess.open()
                    self._session = sess
                    self._target = sess.board.target
                    pr = getattr(sess, "probe", None)
                    desc = str(getattr(pr, "description", "") or getattr(pr, "product_name", "") or "pyOCD")
                    sn = str(getattr(pr, "unique_id", "") or uid or "")
                    self._probe = f"{desc} ({sn[:12]})" if sn else desc
                    if mode == "download":
                        self._target.reset()
                    self._connected = True
                    return True
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if sess is not None:
                        try:
                            sess.close()
                        except Exception:  # noqa: BLE001
                            pass
                    self._session = None
                    self._target = None
            raise RuntimeError(f"pyOCD 连接目标 {self.device} 失败: {last_exc}")

    def disconnect(self) -> None:
        with self._io_lock:
            self._connected = False
            self._target = None
            sess = self._session
            self._session = None
            if sess is not None:
                try:
                    sess.close()
                except Exception:  # noqa: BLE001
                    pass

    def tick(self) -> None:
        pass

    def _read_exact(self, addr: int, size: int) -> bytes:
        assert self._target is not None
        if size <= 0:
            return b""
        if _is_side_effect_free_mem(addr, size):
            a0 = int(addr) & ~3
            end0 = (int(addr) + int(size) + 3) & ~3
            words = self._target.read_memory_block32(a0, (end0 - a0) // 4)
            raw = struct.pack(f"<{len(words)}I", *(int(w) & 0xFFFFFFFF for w in words))
            off = int(addr) - a0
            return raw[off : off + int(size)]
        if size == 4 and (addr & 3) == 0:
            return struct.pack("<I", int(self._target.read32(addr)) & 0xFFFFFFFF)
        if size == 2 and (addr & 1) == 0:
            return struct.pack("<H", int(self._target.read16(addr)) & 0xFFFF)
        if size == 1:
            return bytes([int(self._target.read8(addr)) & 0xFF])
        return bytes(self._target.read_memory_block8(addr, size))

    def read(self, addr: int, size: int) -> bytes:
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            return self._read_exact(addr, size)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            return {id(r): self._read_exact(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            if not data:
                return
            if len(data) == 4 and (addr & 3) == 0:
                self._target.write32(addr, struct.unpack("<I", data)[0])
                return
            if len(data) == 2 and (addr & 1) == 0:
                self._target.write16(addr, struct.unpack("<H", data)[0])
                return
            if len(data) == 1:
                self._target.write8(addr, data[0])
                return
            if (addr & 3) == 0 and (len(data) & 3) == 0:
                words = list(struct.unpack(f"<{len(data) // 4}I", data))
                self._target.write_memory_block32(addr, words)
                return
            self._target.write_memory_block8(addr, list(data))

    def is_halted(self) -> bool:
        with self._io_lock:
            if not self._connected or self._target is None:
                return False
            try:
                st = self._target.get_state()
                return "HALT" in str(st).upper()
            except Exception:  # noqa: BLE001
                return False

    def _read_pc_str(self) -> str:
        try:
            pc = int(self._target.read_core_register("pc")) & 0xFFFFFFFF  # type: ignore[union-attr]
            return f"PC=0x{pc:08X}"
        except Exception:  # noqa: BLE001
            return ""

    def halt_core(self) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            self._target.halt()
            return True, self._read_pc_str()

    def resume_core(self) -> bool:
        with self._io_lock:
            if not self._connected or self._target is None:
                return False
            self._target.resume()
            return True

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            if halt:
                self._target.reset_and_halt()
                return True, self._read_pc_str()
            self._target.reset()
            return True, ""

    def read_fault_context(self, scenario: str = "") -> dict:
        _ = scenario
        with self._io_lock:
            if not self._connected or self._target is None:
                raise RuntimeError("pyOCD 未连接")
            was_halted = self.is_halted()
            if not was_halted:
                self._target.halt()
            reg_pairs = [
                *((f"R{i}", f"r{i}") for i in range(13)),
                ("SP", "sp"), ("LR", "lr"), ("PC", "pc"), ("xPSR", "xpsr"),
                ("MSP", "msp"), ("PSP", "psp"),
                ("CONTROL", "control"), ("PRIMASK", "primask"),
                ("FAULTMASK", "faultmask"), ("BASEPRI", "basepri"),
            ]
            core_regs: dict[str, int] = {}
            for canon, pyocd_nm in reg_pairs:
                try:
                    val = self._target.read_core_register(pyocd_nm)
                    if isinstance(val, int):
                        core_regs[canon] = int(val) & 0xFFFFFFFF
                except Exception:  # noqa: BLE001
                    pass
            missing = {c for c, _ in reg_pairs} - set(core_regs.keys())
            if missing:
                core_regs.update(self._coredebug_read_regs(missing))
            ctx = _assemble_fault_context(
                target_mode=self._probe_tag,
                was_halted=was_halted,
                now_halted=True,
                auto_resumed=False,
                core_regs=core_regs,
                read_mem_fn=self._read_exact,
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


# ---------------------------------------------------------------------------
# Smart Multi-Backend Router & Unified Factory
# ---------------------------------------------------------------------------

class MultiProbeRouterBackend:
    """Try multiple drivers seamlessly (e.g. ``pyocd`` -> ``OpenOCD`` -> ``ST-LINK_gdbserver`` -> ``probe-rs``)."""

    def __init__(self, candidates: Sequence, probe_label: str) -> None:
        self._candidates = list(candidates)
        self._active = None
        self._probe_tag = probe_label

    @property
    def connected(self) -> bool:
        return self._active is not None and bool(self._active.connected)

    @property
    def probe_info(self) -> str:
        return self._active.probe_info if self._active is not None else ""

    @property
    def probe_tag(self) -> str:
        return getattr(self._active, "probe_tag", self._probe_tag) if self._active is not None else self._probe_tag

    def connect(self, mode: str = "attach") -> bool:
        errors: list[str] = []
        for cand in self._candidates:
            try:
                if cand.connect(mode=mode):
                    self._active = cand
                    return True
            except Exception as exc:  # noqa: BLE001
                try:
                    cand.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                errors.append(f"[{getattr(cand, 'probe_tag', type(cand).__name__)}] {exc}")
        raise RuntimeError(f"{self._probe_tag} 所有可用驱动均连接失败：\n\n" + "\n\n".join(errors))

    def disconnect(self) -> None:
        if self._active is not None:
            try:
                self._active.disconnect()
            finally:
                self._active = None

    def _req(self):
        if self._active is None:
            raise RuntimeError(f"{self._probe_tag} 未连接")
        return self._active

    def tick(self) -> None:
        if self._active is not None:
            self._active.tick()

    def read(self, addr: int, size: int) -> bytes:
        return self._req().read(addr, size)

    def read_regions(self, regions: Sequence[ReadRegion]) -> dict[int, bytes]:
        be = self._req()
        if hasattr(be, "read_regions"):
            return be.read_regions(regions)
        return {id(r): be.read(r.addr, r.size) for r in regions}

    def write(self, addr: int, data: bytes) -> None:
        self._req().write(addr, data)

    def halt_core(self) -> tuple[bool, str]:
        return self._req().halt_core()

    def resume_core(self) -> bool:
        return self._req().resume_core()

    def reset_core(self, halt: bool = False) -> tuple[bool, str]:
        return self._req().reset_core(halt=halt)

    def is_halted(self) -> bool:
        return self._active.is_halted() if self._active is not None else False

    def read_fault_context(self, scenario: str = "") -> dict:
        return self._req().read_fault_context(scenario=scenario)


def create_probe_backend(
    probe_type: str = "jlink",
    device: str = "STM32F407IG",
    speed_khz: int = 4000,
    probe_target: str = "",
):
    """Instantiate the appropriate debug ``Backend`` for ``probe_type``."""
    pid = normalize_probe_id(probe_type)
    tgt = str(probe_target or "").strip()

    if pid == "mock":
        return MockBackend()
    if pid == "jlink":
        return JLinkBackend(device=device, speed_khz=speed_khz, tif="SWD", probe_target=tgt)
    if pid == "pyocd":
        return PyOCDBackend(device=device, speed_khz=speed_khz, probe_target=tgt, probe_label="pyOCD")
    if pid == "openocd":
        return OpenOCDBackend(device=device, speed_khz=speed_khz, interface_kind="auto", probe_target=tgt, probe_label="OpenOCD")
    if pid == "probe_rs":
        return ProbeRsBackend(device=device, speed_khz=speed_khz, probe_target=tgt, probe_label="probe-rs")
    if pid == "gdb_server":
        return GdbServerBackend(device=device, speed_khz=speed_khz, probe_target=tgt or "127.0.0.1:3333", probe_label="GDB Server")

    if pid == "cmsis_dap":
        if _parse_host_port(tgt) is not None:
            return OpenOCDBackend(device=device, speed_khz=speed_khz, interface_kind="cmsis_dap", probe_target=tgt, probe_label="CMSIS-DAP")
        return MultiProbeRouterBackend(
            [
                PyOCDBackend(device=device, speed_khz=speed_khz, probe_family="cmsis_dap", probe_target=tgt, probe_label="CMSIS-DAP"),
                OpenOCDBackend(device=device, speed_khz=speed_khz, interface_kind="cmsis_dap", probe_target=tgt, probe_label="CMSIS-DAP"),
                ProbeRsBackend(device=device, speed_khz=speed_khz, probe_target=tgt, probe_label="CMSIS-DAP"),
            ],
            probe_label="CMSIS-DAP",
        )

    if pid == "stlink":
        if _parse_host_port(tgt) is not None or "interface/" in tgt or tgt.endswith(".cfg"):
            return OpenOCDBackend(device=device, speed_khz=speed_khz, interface_kind="stlink", probe_target=tgt, probe_label="ST-Link")
        return MultiProbeRouterBackend(
            [
                STLinkGdbServerBackend(device=device, speed_khz=speed_khz, probe_target=tgt, probe_label="ST-Link"),
                OpenOCDBackend(device=device, speed_khz=speed_khz, interface_kind="stlink", probe_target=tgt, probe_label="ST-Link"),
                PyOCDBackend(device=device, speed_khz=speed_khz, probe_family="stlink", probe_target=tgt, probe_label="ST-Link"),
                ProbeRsBackend(device=device, speed_khz=speed_khz, probe_target=tgt, probe_label="ST-Link"),
            ],
            probe_label="ST-Link",
        )

    return JLinkBackend(device=device, speed_khz=speed_khz, tif="SWD")


__all__ = [
    "GdbRspClient",
    "GdbServerBackend",
    "MultiProbeRouterBackend",
    "OpenOCDBackend",
    "OpenOCDTclClient",
    "PROBE_DEFS",
    "PROBE_ORDER",
    "ProbeDeviceInfo",
    "ProbeRsBackend",
    "PyOCDBackend",
    "STLinkGdbServerBackend",
    "create_probe_backend",
    "discover_connected_probes",
    "find_openocd_installations",
    "find_probe_rs_path",
    "find_stlink_gdbserver_paths",
    "find_stutil_path",
    "normalize_probe_id",
    "probe_display_name",
    "resolve_openocd_target_script",
    "resolve_probe_rs_chip",
]
