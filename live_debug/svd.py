"""CMSIS-SVD XML parser, bitfield RMW codec, and built-in Mock STM32 peripheral model."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
from typing import Sequence
import xml.etree.ElementTree as ET


_ACCESS_SHORT = {
    "read-only": "RO",
    "write-only": "WO",
    "read-write": "RW",
    "writeonce": "WO1",
    "read-writeonce": "RW1",
}

_HEX_OR_BIN_RE = re.compile(r"^(?:0x[0-9a-fA-F_]+|0b[01_]+|-?\d+)$")


@dataclass(frozen=True)
class SvdField:
    """Single register bitfield parsed from CMSIS-SVD."""

    name: str
    description: str
    bit_offset: int
    bit_width: int
    access: str = "RW"
    enums: dict[int, str] | None = None

    @property
    def mask(self) -> int:
        return ((1 << self.bit_width) - 1) << self.bit_offset

    @property
    def bit_range_label(self) -> str:
        if self.bit_width <= 1:
            return f"[{self.bit_offset}]"
        return f"[{self.bit_offset + self.bit_width - 1}:{self.bit_offset}]"


@dataclass(frozen=True)
class SvdRegister:
    """Single MMIO register parsed from CMSIS-SVD."""

    name: str
    display_name: str
    description: str
    address_offset: int
    addr: int
    size_bits: int = 32
    reset_value: int | None = None
    access: str = "RW"
    read_action: str = ""
    fields: tuple[SvdField, ...] = ()

    @property
    def size_bytes(self) -> int:
        return max(1, min(8, (int(self.size_bits) + 7) // 8))

    @property
    def readable(self) -> bool:
        return self.access not in ("WO", "WO1")

    @property
    def writable(self) -> bool:
        return self.access != "RO"

    @property
    def has_read_side_effect(self) -> bool:
        return bool(self.read_action)


@dataclass(frozen=True)
class SvdPeripheral:
    """Single MCU peripheral grouping MMIO registers."""

    name: str
    description: str
    base_address: int
    group_name: str
    registers: tuple[SvdRegister, ...]


@dataclass(frozen=True)
class SvdDevice:
    """Top-level CMSIS-SVD device descriptor."""

    name: str
    version: str
    description: str
    cpu_name: str
    peripherals: tuple[SvdPeripheral, ...]


def _parse_int(text: str | None, default: int | None = None) -> int | None:
    if text is None:
        return default
    raw = text.strip().replace("_", "")
    if not raw:
        return default
    try:
        if raw.lower().startswith("0x"):
            return int(raw, 16)
        if raw.lower().startswith("0b"):
            return int(raw, 2)
        if raw.startswith("#"):
            # SVD sometimes uses #010x binary notation; replace x/X with 0
            return int(raw[1:].lower().replace("x", "0"), 2)
        return int(raw, 0)
    except ValueError:
        return default


def _child_text(elem: ET.Element, tag: str, default: str = "") -> str:
    node = elem.find(tag)
    if node is None or node.text is None:
        return default
    return " ".join(node.text.split())


def _norm_access(raw: str, default: str = "RW") -> str:
    txt = (raw or "").strip().lower()
    if not txt:
        return default
    return _ACCESS_SHORT.get(txt, txt.upper()[:4])


def _expand_dim_indices(dim: int, dim_index: str) -> list[str]:
    if dim <= 0:
        return [""]
    raw = (dim_index or "").strip()
    if not raw:
        return [str(i) for i in range(dim)]
    if "," in raw:
        items = [x.strip() for x in raw.split(",") if x.strip()]
        if len(items) == dim:
            return items
    m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", raw)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi >= lo and (hi - lo + 1) == dim:
            return [str(i) for i in range(lo, hi + 1)]
    m_ch = re.fullmatch(r"([A-Za-z])\s*-\s*([A-Za-z])", raw)
    if m_ch:
        lo_c, hi_c = ord(m_ch.group(1)), ord(m_ch.group(2))
        if hi_c >= lo_c and (hi_c - lo_c + 1) == dim:
            return [chr(c) for c in range(lo_c, hi_c + 1)]
    return [str(i) for i in range(dim)]


def _subst_dim(text: str, idx: str) -> str:
    if not text:
        return ""
    if "[%s]" in text:
        return text.replace("[%s]", idx)
    if "%s" in text:
        return text.replace("%s", idx)
    return f"{text}{idx}" if idx else text


def _parse_field(f_el: ET.Element, parent_access: str) -> SvdField | None:
    name = _child_text(f_el, "name")
    if not name:
        return None
    desc = _child_text(f_el, "description")
    access = _norm_access(_child_text(f_el, "access"), parent_access)

    bit_offset: int | None = None
    bit_width: int | None = None

    br = _child_text(f_el, "bitRange")
    if br:
        m = re.match(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", br)
        if m:
            msb, lsb = int(m.group(1)), int(m.group(2))
            if msb < lsb:
                msb, lsb = lsb, msb
            bit_offset = lsb
            bit_width = msb - lsb + 1

    if bit_offset is None:
        bo = _parse_int(_child_text(f_el, "bitOffset"))
        bw = _parse_int(_child_text(f_el, "bitWidth"))
        if bo is not None:
            bit_offset = bo
            bit_width = max(1, bw if bw is not None else 1)

    if bit_offset is None:
        lsb = _parse_int(_child_text(f_el, "lsb"))
        msb = _parse_int(_child_text(f_el, "msb"))
        if lsb is not None and msb is not None:
            if msb < lsb:
                msb, lsb = lsb, msb
            bit_offset = lsb
            bit_width = msb - lsb + 1

    if bit_offset is None or bit_width is None or bit_offset < 0 or bit_width <= 0:
        return None

    enums: dict[int, str] = {}
    for ev_el in f_el.findall("./enumeratedValues/enumeratedValue"):
        val_txt = _child_text(ev_el, "value")
        # Skip don't-care / default catchall entries lacking concrete integer code
        if not val_txt or not _HEX_OR_BIN_RE.match(val_txt.replace("_", "")):
            continue
        iv = _parse_int(val_txt)
        ename = _child_text(ev_el, "name") or _child_text(ev_el, "description")
        if iv is not None and ename:
            enums[int(iv)] = ename

    return SvdField(
        name=name,
        description=desc,
        bit_offset=int(bit_offset),
        bit_width=int(bit_width),
        access=access,
        enums=enums or None,
    )


def _parse_registers_container(
    container: ET.Element,
    base_address: int,
    prefix: str,
    offset_bias: int,
    default_size: int,
    default_reset: int | None,
    default_access: str,
) -> list[SvdRegister]:
    out: list[SvdRegister] = []

    def _parse_reg_list(el: ET.Element, reg_prefix: str, cur_bias: int) -> None:
        by_name: dict[str, SvdRegister] = {}
        for child in el:
            tag = child.tag.split("}", 1)[-1]
            if tag == "register":
                raw_name = _child_text(child, "name")
                off = _parse_int(_child_text(child, "addressOffset"))
                if not raw_name or off is None:
                    continue
                derived = (child.attrib.get("derivedFrom") or "").strip()
                tmpl = by_name.get(derived) if derived else None

                size_bits = _parse_int(_child_text(child, "size"), tmpl.size_bits if tmpl else default_size) or 32
                reset_v = _parse_int(_child_text(child, "resetValue"), tmpl.reset_value if tmpl else default_reset)
                access = _norm_access(
                    _child_text(child, "access"), tmpl.access if tmpl else default_access
                )
                read_act = _child_text(child, "readAction") or (tmpl.read_action if tmpl else "")
                desc = _child_text(child, "description") or (tmpl.description if tmpl else "")
                disp = _child_text(child, "displayName")

                fields_list: list[SvdField] = []
                fields_node = child.find("fields")
                if fields_node is not None:
                    for f_el in fields_node.findall("field"):
                        fld = _parse_field(f_el, access)
                        if fld is not None:
                            fields_list.append(fld)
                elif tmpl is not None:
                    fields_list = list(tmpl.fields)
                fields_list.sort(key=lambda f: f.bit_offset)
                fields_tup = tuple(fields_list)

                dim = _parse_int(_child_text(child, "dim"), 0) or 0
                dim_inc = _parse_int(_child_text(child, "dimIncrement"), max(1, (size_bits + 7) // 8)) or 4
                dim_idx = _child_text(child, "dimIndex")

                if dim > 0:
                    indices = _expand_dim_indices(dim, dim_idx)
                    for k, idx_lbl in enumerate(indices):
                        r_off = cur_bias + off + k * dim_inc
                        r_name = f"{reg_prefix}{_subst_dim(raw_name, idx_lbl)}"
                        r_disp = _subst_dim(disp, idx_lbl) if disp else r_name
                        reg = SvdRegister(
                            name=r_name,
                            display_name=r_disp,
                            description=desc,
                            address_offset=r_off,
                            addr=base_address + r_off,
                            size_bits=int(size_bits),
                            reset_value=reset_v,
                            access=access,
                            read_action=read_act,
                            fields=fields_tup,
                        )
                        by_name[r_name] = reg
                        out.append(reg)
                else:
                    r_off = cur_bias + off
                    r_name = f"{reg_prefix}{raw_name}"
                    reg = SvdRegister(
                        name=r_name,
                        display_name=disp or r_name,
                        description=desc,
                        address_offset=r_off,
                        addr=base_address + r_off,
                        size_bits=int(size_bits),
                        reset_value=reset_v,
                        access=access,
                        read_action=read_act,
                        fields=fields_tup,
                    )
                    by_name[raw_name] = reg
                    by_name[r_name] = reg
                    out.append(reg)

            elif tag == "cluster":
                cname = _child_text(child, "name")
                coff = _parse_int(_child_text(child, "addressOffset"))
                if not cname or coff is None:
                    continue
                dim = _parse_int(_child_text(child, "dim"), 0) or 0
                dim_inc = _parse_int(_child_text(child, "dimIncrement"), 0) or 0
                dim_idx = _child_text(child, "dimIndex")
                c_size = _parse_int(_child_text(child, "size"), default_size) or default_size
                c_reset = _parse_int(_child_text(child, "resetValue"), default_reset)
                c_access = _norm_access(_child_text(child, "access"), default_access)
                if dim > 0:
                    for k, idx_lbl in enumerate(_expand_dim_indices(dim, dim_idx)):
                        sub_p = f"{reg_prefix}{_subst_dim(cname, idx_lbl)}_"
                        out.extend(
                            _parse_registers_container(
                                child,
                                base_address,
                                sub_p,
                                cur_bias + coff + k * dim_inc,
                                c_size,
                                c_reset,
                                c_access,
                            )
                        )
                else:
                    sub_p = f"{reg_prefix}{cname}_"
                    out.extend(
                        _parse_registers_container(
                            child, base_address, sub_p, cur_bias + coff, c_size, c_reset, c_access
                        )
                    )

    _parse_reg_list(container, prefix, offset_bias)
    return out


def parse_svd_xml(xml_text: str) -> SvdDevice:
    """Parse CMSIS-SVD XML string into a structured ``SvdDevice``."""
    root = ET.fromstring(xml_text)
    dev_name = _child_text(root, "name", "UnknownMCU")
    dev_ver = _child_text(root, "version")
    dev_desc = _child_text(root, "description")
    cpu_name = _child_text(root, "./cpu/name")

    dev_size = _parse_int(_child_text(root, "size"), 32) or 32
    dev_reset = _parse_int(_child_text(root, "resetValue"))
    dev_access = _norm_access(_child_text(root, "access"), "RW")

    periph_elems: dict[str, ET.Element] = {}
    peripherals: list[SvdPeripheral] = []

    periphs_node = root.find("peripherals")
    if periphs_node is None:
        return SvdDevice(dev_name, dev_ver, dev_desc, cpu_name, ())

    for p_el in periphs_node.findall("peripheral"):
        pname = _child_text(p_el, "name")
        if pname:
            periph_elems[pname] = p_el

    for p_el in periphs_node.findall("peripheral"):
        pname = _child_text(p_el, "name")
        base_addr = _parse_int(_child_text(p_el, "baseAddress"))
        if not pname or base_addr is None:
            continue

        # Follow derivedFrom chain safely (bounded depth against self/cyclic inheritance)
        chain: list[ET.Element] = [p_el]
        seen = {pname}
        cur = p_el
        for _ in range(8):
            drv = (cur.attrib.get("derivedFrom") or "").strip()
            if not drv or drv in seen or drv not in periph_elems:
                break
            seen.add(drv)
            cur = periph_elems[drv]
            chain.append(cur)

        desc = ""
        grp = ""
        regs_node: ET.Element | None = None
        p_size = dev_size
        p_reset = dev_reset
        p_access = dev_access
        for node in reversed(chain):
            desc = _child_text(node, "description") or desc
            grp = _child_text(node, "groupName") or grp
            nsz = _parse_int(_child_text(node, "size"))
            if nsz is not None:
                p_size = nsz
            nrst = _parse_int(_child_text(node, "resetValue"))
            if nrst is not None:
                p_reset = nrst
            nacc = _child_text(node, "access")
            if nacc:
                p_access = _norm_access(nacc, p_access)
            rn = node.find("registers")
            if rn is not None:
                regs_node = rn

        regs: list[SvdRegister] = []
        if regs_node is not None:
            regs = _parse_registers_container(regs_node, base_addr, "", 0, p_size, p_reset, p_access)
            regs.sort(key=lambda r: (r.address_offset, r.name))
        else:
            # Allow peripherals without own <registers> to keep empty safely
            regs = []

        # Rebase derived registers cleanly onto this peripheral's base_address
        if p_el.find("registers") is None and regs:
            regs = [replace(r, addr=base_addr + r.address_offset) for r in regs]

        peripherals.append(
            SvdPeripheral(
                name=pname,
                description=desc,
                base_address=base_addr,
                group_name=grp,
                registers=tuple(regs),
            )
        )

    peripherals.sort(key=lambda p: p.name)
    return SvdDevice(dev_name, dev_ver, dev_desc, cpu_name, tuple(peripherals))


def load_svd_file(path: str | Path) -> SvdDevice:
    """Read and parse a `.svd` XML file from disk."""
    raw = Path(path).read_text(encoding="utf-8", errors="replace")
    return parse_svd_xml(raw)


_TOOLCHAIN_SVD_CACHE: list[tuple[str, str]] | None = None


def _svd_source_tag(dir_path: Path) -> str:
    low = str(dir_path).lower()
    if "stm32cubeide" in low or "stmicroelectronics_cmsis_svd" in low:
        return "CubeIDE"
    if "ozone" in low:
        return "Ozone"
    return dir_path.name or "本地"


def _iter_toolchain_svd_dirs() -> list[Path]:
    """Locate pre-installed STM32CubeIDE / SEGGER Ozone peripheral SVD directories."""
    patterns: list[tuple[Path, str]] = [
        (Path("/opt/st"), "stm32cubeide_*/plugins/com.st.stm32cube.ide.*.productdb.debug_*/resources/cmsis/STMicroelectronics_CMSIS_SVD"),
        (Path("/opt/SEGGER"), "Ozone*/Config/Peripherals"),
        (Path("/usr/share"), "cmsis-svd*"),
    ]
    if os.name == "nt":
        for drv in ("C:/", "D:/", "E:/"):
            patterns.append((Path(f"{drv}ST"), "STM32CubeIDE*/STM32CubeIDE/plugins/com.st.stm32cube.ide.*.productdb.debug_*/resources/cmsis/STMicroelectronics_CMSIS_SVD"))
        patterns.extend([
            (Path("C:/Program Files/SEGGER"), "Ozone*/Config/Peripherals"),
            (Path("C:/Program Files (x86)/SEGGER"), "Ozone*/Config/Peripherals"),
        ])
    dirs: list[Path] = []
    seen: set[str] = set()
    for root, pat in patterns:
        if not root.is_dir():
            continue
        try:
            for cand in sorted(root.glob(pat)):
                if cand.is_dir():
                    key = os.path.normcase(str(cand.resolve()))
                    if key not in seen:
                        seen.add(key)
                        dirs.append(cand)
        except OSError:
            continue
    return dirs


def _scan_toolchain_svd_files() -> list[tuple[str, str]]:
    global _TOOLCHAIN_SVD_CACHE
    if _TOOLCHAIN_SVD_CACHE is not None:
        return list(_TOOLCHAIN_SVD_CACHE)
    out: list[tuple[str, str]] = []
    for d in _iter_toolchain_svd_dirs():
        tag = _svd_source_tag(d)
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    if not entry.name.lower().endswith((".svd", ".xml")):
                        continue
                    try:
                        if entry.stat().st_size < 256:
                            continue
                    except OSError:
                        continue
                    out.append((tag, str(Path(entry.path).resolve())))
        except OSError:
            continue
    out.sort(key=lambda item: (Path(item[1]).stem.lower(), item[0].lower()))
    _TOOLCHAIN_SVD_CACHE = out
    return list(out)


def _match_device_score(stem_upper: str, hint_upper: str) -> int:
    if not hint_upper or not stem_upper:
        return 0
    if stem_upper == hint_upper:
        return 3
    if len(stem_upper) >= 7 and hint_upper.startswith(stem_upper):
        return 2
    pfx = hint_upper[:9] if len(hint_upper) >= 9 else hint_upper
    if len(pfx) >= 7 and stem_upper.startswith(pfx):
        return 1
    return 0


def discover_svd_files(
    extra_dirs: Sequence[str] = (),
    device_hint: str = "",
    recent_paths: Sequence[str] = (),
    _scan_dirs: Sequence[str | Path] | None = None,
) -> list[tuple[str, str]]:
    """Discover local `.svd` / `.xml` files ordered by recent use, MCU match, and name.

    Returns list of ``(display_label, resolved_path)`` pairs.
    """
    seen: set[str] = set()
    recent_entries: list[tuple[str, str]] = []
    matched_entries: list[tuple[int, str, str]] = []
    other_entries: list[tuple[str, str]] = []
    hint_up = (device_hint or "").strip().upper()

    def _valid_svd_file(p: Path) -> str | None:
        try:
            if not p.is_file() or p.stat().st_size < 256:
                return None
            return str(p.resolve())
        except OSError:
            return None

    for raw in recent_paths:
        s = str(raw or "").strip()
        if not s:
            continue
        rp = _valid_svd_file(Path(s))
        if rp is None:
            continue
        k = os.path.normcase(rp)
        if k in seen:
            continue
        seen.add(k)
        recent_entries.append((f"最近 · {Path(rp).name}", rp))

    candidates: list[tuple[str, str]] = []
    for d_raw in extra_dirs:
        ds = str(d_raw or "").strip()
        if not ds:
            continue
        d = Path(ds)
        if not d.is_dir():
            continue
        try:
            for entry in sorted(os.scandir(d), key=lambda e: e.name.lower()):
                if entry.is_file() and entry.name.lower().endswith((".svd", ".xml")):
                    rp = _valid_svd_file(Path(entry.path))
                    if rp is not None:
                        candidates.append((_svd_source_tag(d), rp))
        except OSError:
            continue

    if _scan_dirs is not None:
        for sd in _scan_dirs:
            d = Path(sd)
            if not d.is_dir():
                continue
            tag = _svd_source_tag(d)
            try:
                for entry in sorted(os.scandir(d), key=lambda e: e.name.lower()):
                    if entry.is_file() and entry.name.lower().endswith((".svd", ".xml")):
                        rp = _valid_svd_file(Path(entry.path))
                        if rp is not None:
                            candidates.append((tag, rp))
            except OSError:
                continue
    else:
        candidates.extend(_scan_toolchain_svd_files())

    for tag, rp in candidates:
        k = os.path.normcase(rp)
        if k in seen:
            continue
        seen.add(k)
        p = Path(rp)
        score = _match_device_score(p.stem.upper(), hint_up)
        if score > 0:
            matched_entries.append((score, f"匹配 · {p.name} ({tag})", rp))
        else:
            other_entries.append((f"{p.name} ({tag})", rp))

    matched_entries.sort(key=lambda item: (-item[0], Path(item[2]).stem.lower(), item[1]))
    other_entries.sort(key=lambda item: (Path(item[1]).stem.lower(), item[0]))
    return recent_entries + [(lbl, rp) for _, lbl, rp in matched_entries] + other_entries


def extract_field(reg_val: int, field: SvdField) -> int:
    """Extract unsigned bitfield slice from integer register contents."""
    return (int(reg_val) & field.mask) >> field.bit_offset


def apply_field_write(
    reg_val: int,
    field: SvdField,
    new_field_val: int,
    size_bits: int = 32,
) -> int:
    """Apply read-modify-write update to a single bitfield inside ``reg_val``."""
    reg_mask = (1 << max(1, int(size_bits))) - 1
    fmask = field.mask & reg_mask
    v_bits = (int(new_field_val) << field.bit_offset) & fmask
    return ((int(reg_val) & reg_mask) & ~fmask) | v_bits


def format_field_value(raw_field: int, field: SvdField) -> str:
    """Render field value using SVD enum name when available plus hex/decimal."""
    val = int(raw_field)
    if field.enums and val in field.enums:
        return f"{field.enums[val]} ({val})"
    if field.bit_width > 4:
        w = max(1, (field.bit_width + 3) // 4)
        return f"0x{val:0{w}X} ({val})"
    return str(val)


def parse_hex_or_int(text: str, enum_map: dict[int, str] | None = None) -> int:
    """Parse user input integer in hex, binary, decimal, or SVD enum label."""
    s = (text or "").strip()
    if not s:
        raise ValueError("数值不能为空")
    if enum_map:
        sl = s.lower()
        for k, v in enum_map.items():
            if v.lower() == sl or f"{v} ({k})".lower() == sl:
                return int(k)
    val = _parse_int(s)
    if val is None:
        raise ValueError(f"无法解析整数: {text}")
    return val


_MOCK_SVD_XML = """<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.1">
  <name>STM32F407_Demo</name>
  <version>1.0</version>
  <description>内置 Mock 示范 MCU 外设描述 (RCC / GPIOA / TIM1 / USART1)</description>
  <cpu><name>CM4</name></cpu>
  <size>32</size>
  <access>read-write</access>
  <resetValue>0x00000000</resetValue>
  <peripherals>
    <peripheral>
      <name>RCC</name>
      <groupName>RCC</groupName>
      <description>复位与时钟控制器</description>
      <baseAddress>0x40023800</baseAddress>
      <registers>
        <register>
          <name>CR</name>
          <description>时钟控制寄存器</description>
          <addressOffset>0x00</addressOffset>
          <resetValue>0x00000083</resetValue>
          <fields>
            <field><name>HSION</name><description>内部高速时钟使能</description><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>HSIRDY</name><description>内部高速时钟就绪</description><bitOffset>1</bitOffset><bitWidth>1</bitWidth><access>read-only</access></field>
            <field><name>HSEON</name><description>外部高速时钟使能</description><bitOffset>16</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>HSERDY</name><description>外部高速时钟就绪</description><bitOffset>17</bitOffset><bitWidth>1</bitWidth><access>read-only</access></field>
            <field><name>PLLON</name><description>主锁相环使能</description><bitOffset>24</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>PLLRDY</name><description>主锁相环锁定</description><bitOffset>25</bitOffset><bitWidth>1</bitWidth><access>read-only</access></field>
          </fields>
        </register>
        <register>
          <name>CFGR</name>
          <description>时钟配置寄存器</description>
          <addressOffset>0x08</addressOffset>
          <resetValue>0x00000000</resetValue>
          <fields>
            <field>
              <name>SW</name>
              <description>系统时钟源切换</description>
              <bitRange>[1:0]</bitRange>
              <enumeratedValues>
                <enumeratedValue><name>HSI</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>HSE</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>PLL</name><value>2</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field>
              <name>SWS</name>
              <description>系统时钟状态</description>
              <bitRange>[3:2]</bitRange>
              <access>read-only</access>
              <enumeratedValues>
                <enumeratedValue><name>HSI</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>HSE</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>PLL</name><value>2</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field><name>PPRE1</name><description>APB1 预分频</description><bitOffset>10</bitOffset><bitWidth>3</bitWidth></field>
            <field><name>PPRE2</name><description>APB2 预分频</description><bitOffset>13</bitOffset><bitWidth>3</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>AHB1ENR</name>
          <description>AHB1 外设时钟使能寄存器</description>
          <addressOffset>0x30</addressOffset>
          <resetValue>0x00100000</resetValue>
          <fields>
            <field><name>GPIOAEN</name><description>IO 端口 A 时钟使能</description><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>GPIOBEN</name><description>IO 端口 B 时钟使能</description><bitOffset>1</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>DMA1EN</name><description>DMA1 时钟使能</description><bitOffset>21</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>GPIOA</name>
      <groupName>GPIO</groupName>
      <description>通用输入输出端口 A</description>
      <baseAddress>0x40020000</baseAddress>
      <registers>
        <register>
          <name>MODER</name>
          <description>端口模式寄存器</description>
          <addressOffset>0x00</addressOffset>
          <resetValue>0xA8000000</resetValue>
          <fields>
            <field>
              <name>MODER0</name>
              <description>Pin 0 模式</description>
              <bitOffset>0</bitOffset>
              <bitWidth>2</bitWidth>
              <enumeratedValues>
                <enumeratedValue><name>Input</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>Output</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>Alternate</name><value>2</value></enumeratedValue>
                <enumeratedValue><name>Analog</name><value>3</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field><name>MODER1</name><description>Pin 1 模式</description><bitOffset>2</bitOffset><bitWidth>2</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>IDR</name>
          <description>端口输入数据寄存器</description>
          <addressOffset>0x10</addressOffset>
          <access>read-only</access>
          <fields>
            <field><name>IDR0</name><description>Pin 0 电平</description><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>IDR1</name><description>Pin 1 电平</description><bitOffset>1</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>ODR</name>
          <description>端口输出数据寄存器</description>
          <addressOffset>0x14</addressOffset>
          <fields>
            <field><name>ODR0</name><description>Pin 0 输出</description><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>ODR1</name><description>Pin 1 输出</description><bitOffset>1</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>TIM1</name>
      <groupName>TIM</groupName>
      <description>高级控制定时器 TIM1</description>
      <baseAddress>0x40010000</baseAddress>
      <registers>
        <register>
          <name>CR1</name>
          <description>控制寄存器 1</description>
          <addressOffset>0x00</addressOffset>
          <fields>
            <field><name>CEN</name><description>计数器使能</description><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>DIR</name><description>计数方向 (0=向上, 1=向下)</description><bitOffset>4</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>CNT</name>
          <description>实时计数器当前值</description>
          <addressOffset>0x24</addressOffset>
          <fields>
            <field><name>CNT</name><description>16位计数值</description><bitOffset>0</bitOffset><bitWidth>16</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>PSC</name>
          <description>预分频器</description>
          <addressOffset>0x28</addressOffset>
          <fields>
            <field><name>PSC</name><description>分频系数 (PSC+1)</description><bitOffset>0</bitOffset><bitWidth>16</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>ARR</name>
          <description>自动重装载寄存器</description>
          <addressOffset>0x2C</addressOffset>
          <resetValue>0xFFFFFFFF</resetValue>
          <fields>
            <field><name>ARR</name><description>周期值</description><bitOffset>0</bitOffset><bitWidth>16</bitWidth></field>
          </fields>
        </register>
        <register>
          <dim>2</dim>
          <dimIncrement>4</dimIncrement>
          <dimIndex>1,2</dimIndex>
          <name>CCR%s</name>
          <description>捕获/比较通道 %s 占空比寄存器</description>
          <addressOffset>0x34</addressOffset>
          <fields>
            <field><name>CCR</name><description>比较阈值</description><bitOffset>0</bitOffset><bitWidth>16</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>USART1</name>
      <groupName>USART</groupName>
      <description>同步/异步串口通信控制器 1</description>
      <baseAddress>0x40011000</baseAddress>
      <registers>
        <register>
          <name>SR</name>
          <description>状态寄存器</description>
          <addressOffset>0x00</addressOffset>
          <resetValue>0x00C00000</resetValue>
          <fields>
            <field><name>RXNE</name><description>接收数据非空</description><bitOffset>5</bitOffset><bitWidth>1</bitWidth><access>read-only</access></field>
            <field><name>TC</name><description>发送完成</description><bitOffset>6</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>TXE</name><description>发送寄存器空</description><bitOffset>7</bitOffset><bitWidth>1</bitWidth><access>read-only</access></field>
          </fields>
        </register>
        <register>
          <name>DR</name>
          <description>数据寄存器（读取会清除 RXNE / 弹出硬件 FIFO）</description>
          <addressOffset>0x04</addressOffset>
          <readAction>clear</readAction>
          <fields>
            <field><name>DR</name><description>收发字节</description><bitOffset>0</bitOffset><bitWidth>9</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>BRR</name>
          <description>波特率寄存器</description>
          <addressOffset>0x08</addressOffset>
          <fields>
            <field><name>DIV_Fraction</name><description>小数分频</description><bitOffset>0</bitOffset><bitWidth>4</bitWidth></field>
            <field><name>DIV_Mantissa</name><description>整数分频</description><bitOffset>4</bitOffset><bitWidth>12</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


def build_mock_svd_device() -> SvdDevice:
    """Return built-in STM32F4-style demo SvdDevice matching MockBackend MMIO addresses."""
    return parse_svd_xml(_MOCK_SVD_XML)
