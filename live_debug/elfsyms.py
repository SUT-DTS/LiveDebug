"""ELF symbol resolution and DWARF type layout using pyelftools."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence


@dataclass
class Symbol:
    name: str
    addr: int
    size: int
    binding: str = ""


@dataclass
class TypeNode:
    """A parsed C type node (base / array / struct / union / ptr / enum)."""

    kind: str  # "base" | "array" | "struct" | "union" | "ptr" | "enum"
    name: str
    size: int = 0
    dtype: str = ""  # base dtype token for kind in ("base", "enum", "ptr")
    count: int = 1  # array element count
    elem: "TypeNode | None" = None  # element/pointee type for "array" or "ptr"
    members: list = field(default_factory=list)  # [(name, byte_offset, TypeNode)] for struct/union
    enum_map: dict[int, str] = field(default_factory=dict)  # {int_val: enumerator_name}
    bit_offset: int | None = None  # LSB offset inside storage unit when bit_size > 0
    bit_size: int = 0  # bitfield width in bits (0 when non-bitfield)


_SYM_TYPE_NAMES = {
    "STT_OBJECT": "object",
    "STT_FUNC": "function",
    "STT_NOTYPE": "notype",
    "STT_SECTION": "section",
    "STT_FILE": "file",
}

_BASE_MAP = {
    "char": ("i8", 1),
    "signed char": ("i8", 1),
    "unsigned char": ("u8", 1),
    "short": ("i16", 2),
    "short int": ("i16", 2),
    "signed short": ("i16", 2),
    "short unsigned int": ("u16", 2),
    "unsigned short": ("u16", 2),
    "int": ("i32", 4),
    "signed int": ("i32", 4),
    "unsigned int": ("u32", 4),
    "long": ("i32", 4),
    "long int": ("i32", 4),
    "signed long": ("i32", 4),
    "unsigned long": ("u32", 4),
    "long unsigned int": ("u32", 4),
    "long long": ("i64", 8),
    "long long int": ("i64", 8),
    "signed long long": ("i64", 8),
    "long long unsigned int": ("u64", 8),
    "unsigned long long": ("u64", 8),
    "float": ("f32", 4),
    "double": ("f64", 8),
    "long double": ("f64", 8),
    "_Bool": ("u8", 1),
    "bool": ("u8", 1),
    "wchar_t": ("u32", 4),
    "enum": ("i32", 4),
}


def _sym_type(type_str: str) -> str:
    return _SYM_TYPE_NAMES.get(type_str, type_str)


def list_symbols(elf_path: str | Path) -> list[Symbol]:
    """Return all global/weak object symbols with an address and size."""
    from elftools.elf.elffile import ELFFile

    elf_path = Path(elf_path)
    result: list[Symbol] = []
    seen: set[str] = set()

    with open(elf_path, "rb") as fh:
        elf = ELFFile(fh)
        symtab = elf.get_section_by_name(".symtab")
        if symtab is None:
            symtab = elf.get_section_by_name(".dynsym")

        if symtab is None:
            raise ValueError(f"{elf_path}: no .symtab or .dynsym section found")

        for sym in symtab.iter_symbols():
            if sym.name is None or sym.name == "":
                continue
            info = sym["st_info"]
            binding = info["bind"]
            type_str = _sym_type(info["type"])
            # STT_OBJECT only for variables; STT_NOTYPE sometimes holds statics.
            if type_str not in ("object", "notype"):
                continue
            if binding not in ("STB_GLOBAL", "STB_WEAK"):
                continue
            addr = sym["st_value"]
            size = sym["st_size"]
            if addr == 0 and size == 0:
                continue
            # Dedupe (dynsym + symtab may both appear).
            key = (sym.name, addr)
            if key in seen:
                continue
            seen.add(key)
            result.append(Symbol(sym.name, addr, size, binding))

    result.sort(key=lambda s: (s.name.lower(), s.addr))
    return result


def resolve_symbol(elf_path: str | Path, name: str) -> Symbol | None:
    for sym in list_symbols(elf_path):
        if sym.name == name:
            return sym
    return None


def infer_dtype(name: str, size: int) -> tuple[str, int]:
    """Heuristic dtype inference: returns (base_type, count).

    base_type is one of u8/i8/u16/i16/u32/i32/u64/i64/f32/f64.
    """
    n = name.lower()
    if size <= 0:
        return ("u8", 0)
    if "quat" in n or "quaternion" in n:
        if size % 4 == 0:
            return ("f32", size // 4)
    if n in ("q", "joint", "joints", "q_joint", "arm_q", "qpos") or "joint_q" in n:
        if size % 4 == 0:
            return ("f32", size // 4)
    if "dq" in n or "qvel" in n:
        if size % 4 == 0:
            return ("f32", size // 4)
    if size == 1:
        return ("u8", 1)
    if size == 2:
        return ("u16", 1)
    if size == 4:
        return ("f32", 1)
    if size == 8:
        return ("f64", 1)
    # fallback: guess from divisibility (most MCU arrays are 4-byte-aligned floats)
    if size % 4 == 0:
        return ("f32", size // 4)
    if size % 2 == 0:
        return ("u16", size // 2)
    return ("u8", size)


def format_bytes(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


# --------------------------------------------------------------------------
# DWARF type layout (for expanding structs / arrays in the GUI)
# --------------------------------------------------------------------------

def _read_uleb(data: bytes, i: int = 0) -> tuple[int, int]:
    r = 0
    s = 0
    while i < len(data):
        b = data[i]
        i += 1
        r |= (b & 0x7F) << s
        if not (b & 0x80):
            break
        s += 7
    return r, i


def _attr_name(die, attr="DW_AT_name") -> str:
    a = die.attributes.get(attr)
    if a is None:
        return ""
    v = a.value
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


def _get_ref(die, dwarf, cu, attr="DW_AT_type"):
    a = die.attributes.get(attr)
    if a is None:
        return None
    v = a.value
    try:
        return dwarf.get_DIE_from_refaddr(v + cu.cu_offset)
    except Exception:  # noqa: BLE001
        try:
            return dwarf.get_DIE_from_refaddr(v)
        except Exception:  # noqa: BLE001
            return None


def _member_location_bits(die) -> tuple[int, int | None, int, int]:
    """Return ``(byte_offset, lsb_bit_offset, bit_size, attr_byte_size)`` for DW_TAG_member."""
    bs_attr = die.attributes.get("DW_AT_byte_size")
    attr_byte_size = int(bs_attr.value) if bs_attr is not None else 0

    bsize_attr = die.attributes.get("DW_AT_bit_size")
    bit_size = int(bsize_attr.value) if bsize_attr is not None else 0

    dbit_attr = die.attributes.get("DW_AT_data_bit_offset")
    loc = die.attributes.get("DW_AT_data_member_location")
    byte_off = 0
    if loc is not None:
        v = loc.value
        if isinstance(v, int):
            byte_off = v
        elif isinstance(v, bytes) and len(v) >= 2 and v[0] == 0x23:  # DW_OP_plus_uconst
            try:
                byte_off = _read_uleb(v, 1)[0]
            except Exception:  # noqa: BLE001
                byte_off = 0

    if bit_size > 0:
        if dbit_attr is not None:
            abs_bit = int(dbit_attr.value)
            # Align bitfield read/write to natural container byte boundary when byte_size known
            csize = attr_byte_size if attr_byte_size in (1, 2, 4, 8) else 4
            c_bits = csize * 8
            byte_off = (abs_bit // c_bits) * csize
            lsb_bit = abs_bit % c_bits
            return byte_off, lsb_bit, bit_size, attr_byte_size
        boff_attr = die.attributes.get("DW_AT_bit_offset")
        if boff_attr is not None:
            # DWARF 2/3 bit_offset counts from MSB of container (on little-endian ARM)
            csize = attr_byte_size if attr_byte_size in (1, 2, 4, 8) else 4
            msb_off = int(boff_attr.value)
            lsb_bit = csize * 8 - msb_off - bit_size
            return byte_off, max(0, lsb_bit), bit_size, attr_byte_size
        return byte_off, 0, bit_size, attr_byte_size

    if dbit_attr is not None:
        try:
            byte_off = int(dbit_attr.value) // 8
        except Exception:  # noqa: BLE001
            byte_off = 0
    return byte_off, None, 0, attr_byte_size


def _enum_dtype_for(size: int, signed: bool) -> str:
    sz = size if size in (1, 2, 4, 8) else 4
    prefix = "i" if signed else "u"
    return f"{prefix}{sz * 8}"


def _parse_enum_type(die, dwarf, cu, name: str, size: int) -> TypeNode:
    """Parse DW_TAG_enumeration_type and its DW_TAG_enumerator children."""
    sz = size or 4
    base_ref = _get_ref(die, dwarf, cu)
    signed = False
    has_sign_hint = False
    if base_ref is not None and base_ref.tag == "DW_TAG_base_type":
        bname = _attr_name(base_ref).strip()
        bd, bsz = _BASE_MAP.get(bname, ("", 0))
        if bsz in (1, 2, 4, 8):
            sz = size or bsz
        if bd:
            signed = bd.startswith("i")
            has_sign_hint = True
        enc_attr = base_ref.attributes.get("DW_AT_encoding")
        if enc_attr is not None and int(enc_attr.value) in (5, 6):  # DW_ATE_signed / signed_char
            signed = True
            has_sign_hint = True

    raw_items: list[tuple[int, str]] = []
    for child in die.iter_children():
        if child.tag != "DW_TAG_enumerator":
            continue
        ename = _attr_name(child)
        cval = child.attributes.get("DW_AT_const_value")
        if not ename or cval is None:
            continue
        try:
            val = int(cval.value)
        except (TypeError, ValueError):
            continue
        if val < 0:
            signed = True
            has_sign_hint = True
        raw_items.append((val, ename))

    if not has_sign_hint:
        # GCC/C enums default to unsigned u32/u8 unless negative enumerators exist,
        # keep signed i32 only when explicit negative or signed base detected.
        signed = False

    bits = sz * 8
    enum_map: dict[int, str] = {}
    for val, ename in raw_items:
        if signed and val >= (1 << (bits - 1)):
            val -= 1 << bits
        enum_map.setdefault(val, ename)

    dtype = _enum_dtype_for(sz, signed)
    return TypeNode("enum", name or "enum", sz, dtype=dtype, enum_map=enum_map)


def _parse_type(die, dwarf, cu, depth: int = 0, memo: dict | None = None) -> TypeNode | None:
    if depth > 24 or die is None:
        return None
    if memo is None:
        memo = {}
    mkey = (getattr(cu, "cu_offset", 0), getattr(die, "offset", id(die)))
    if mkey in memo:
        return memo[mkey]

    tag = die.tag
    name = _attr_name(die)

    if tag in ("DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_typedef",
               "DW_TAG_restrict_type", "DW_TAG_atomic_type"):
        ref = _get_ref(die, dwarf, cu)
        if ref is not None and ref.offset != die.offset:
            node = _parse_type(ref, dwarf, cu, depth + 1, memo=memo)
            if node is not None:
                memo[mkey] = node
                return node
        return None

    size_attr = die.attributes.get("DW_AT_byte_size")
    size = int(size_attr.value) if size_attr is not None else 0

    if tag == "DW_TAG_pointer_type":
        psize = size or 4
        pdtype = "u64" if psize == 8 else "u32"
        pnode = TypeNode("ptr", name or "void*", psize, dtype=pdtype)
        memo[mkey] = pnode
        ref = _get_ref(die, dwarf, cu)
        if ref is not None and ref.offset != die.offset:
            elem = _parse_type(ref, dwarf, cu, depth + 1, memo=memo)
            if elem is not None:
                pnode.elem = elem
                if not name:
                    pnode.name = f"{elem.name}*"
        return pnode

    if tag == "DW_TAG_enumeration_type":
        enode = _parse_enum_type(die, dwarf, cu, name, size)
        memo[mkey] = enode
        return enode

    if tag == "DW_TAG_base_type":
        nm = name.strip()
        dtype, sz = _BASE_MAP.get(nm, ("u8", size or 1))
        if nm.startswith("enum"):
            dtype, sz = ("i32", size or 4)
        node = TypeNode("base", nm, size or sz, dtype=dtype)
        memo[mkey] = node
        return node

    if tag == "DW_TAG_array_type":
        elem_ref = _get_ref(die, dwarf, cu)
        elem = _parse_type(elem_ref, dwarf, cu, depth + 1, memo=memo) if elem_ref is not None else None
        count = 1
        for child in die.iter_children():
            if child.tag != "DW_TAG_subrange_type":
                continue
            ub = child.attributes.get("DW_AT_upper_bound")
            cnt = child.attributes.get("DW_AT_count")
            if ub is not None:
                try:
                    count = max(count, int(ub.value) + 1)
                except Exception:  # noqa: BLE001
                    pass
            elif cnt is not None:
                try:
                    count = max(count, int(cnt.value))
                except Exception:  # noqa: BLE001
                    pass
        esize = elem.size if elem is not None else 4
        total = size or esize * count
        if elem is not None and elem.size > 0 and total and total // elem.size > count:
            count = total // elem.size
        ename = (elem.name if elem is not None else "?") + f"[{count}]"
        node = TypeNode("array", ename, total, elem=elem, count=count)
        memo[mkey] = node
        return node

    if tag in ("DW_TAG_structure_type", "DW_TAG_class_type", "DW_TAG_union_type"):
        if die.attributes.get("DW_AT_declaration"):
            return None
        kind = "union" if tag == "DW_TAG_union_type" else "struct"
        snode = TypeNode(kind, name or f"{kind}", size)
        # Pre-register before parsing members so self-referential pointers (Node *next) terminate cleanly.
        memo[mkey] = snode
        members: list = []
        for child in die.iter_children():
            if child.tag != "DW_TAG_member":
                continue
            mname = _attr_name(child)
            if not mname:
                continue
            mtype_ref = _get_ref(child, dwarf, cu)
            mtype = _parse_type(mtype_ref, dwarf, cu, depth + 1, memo=memo) if mtype_ref is not None else None
            if mtype is None:
                continue
            off, lsb_bit, bit_size, attr_bs = _member_location_bits(child)
            if bit_size > 0:
                csize = attr_bs if attr_bs in (1, 2, 4, 8) else (mtype.size if mtype.size in (1, 2, 4, 8) else 4)
                signed = mtype.dtype.startswith("i")
                cdtype = _enum_dtype_for(csize, signed)
                mtype = TypeNode(
                    kind=mtype.kind if mtype.kind in ("base", "enum") else "base",
                    name=f"{mtype.name}:{bit_size}",
                    size=csize,
                    dtype=cdtype,
                    enum_map=dict(mtype.enum_map),
                    bit_offset=lsb_bit,
                    bit_size=bit_size,
                )
            members.append((mname, off, mtype))
        snode.members = members
        return snode

    return None


def load_dwarf_types(elf_path: str | Path) -> dict[str, TypeNode]:
    """Parse DWARF debug info: returns {variable_name: TypeNode} for global vars.

    Empty dict when the ELF has no debug info or parsing fails.
    """
    from elftools.elf.elffile import ELFFile

    elf_path = Path(elf_path)
    result: dict[str, TypeNode] = {}
    memo: dict = {}
    try:
        with open(elf_path, "rb") as fh:
            elf = ELFFile(fh)
            if not elf.has_dwarf_info():
                return result
            dwarf = elf.get_dwarf_info()
            for cu in dwarf.iter_CUs():
                for die in cu.iter_DIEs():
                    if die.tag != "DW_TAG_variable":
                        continue
                    vname = _attr_name(die)
                    if not vname:
                        continue
                    ref = _get_ref(die, dwarf, cu)
                    if ref is None:
                        continue
                    node = _parse_type(ref, dwarf, cu, memo=memo)
                    if node is not None and node.size > 0:
                        result[vname] = node
    except Exception:  # noqa: BLE001
        return {}
    return result


# --------------------------------------------------------------------------
# Code address symbolication (STT_FUNC + DWARF .debug_line) for HardFault
# --------------------------------------------------------------------------

@dataclass
class CodeLocation:
    """Resolved code location (function + offset + source file:line) for an address."""

    addr: int
    func: str = ""
    offset: int = 0
    file: str = ""
    line: int = 0

    def format(self) -> str:
        """Return compact human-readable location string."""
        addr_hex = f"0x{int(self.addr) & 0xFFFFFFFF:08X}"
        loc_parts: list[str] = []
        if self.func:
            if self.offset > 0:
                loc_parts.append(f"{self.func}() + 0x{self.offset:X}")
            else:
                loc_parts.append(f"{self.func}()")
        if self.file:
            fname = Path(self.file).name if ("/" in self.file or "\\" in self.file) else self.file
            if self.line > 0:
                loc_parts.append(f"{fname}:{self.line}")
            else:
                loc_parts.append(fname)
        if loc_parts:
            return f"{addr_hex} -> {'  ('.join(loc_parts[:2]) + (')' if len(loc_parts) >= 2 else '')}"
        return addr_hex


def _decode_dwarf_text(val) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace")
    return str(val or "")


def _line_entry_path(header, file_idx: int) -> str:
    ver = int(getattr(header, "version", 4) or 4)
    files = header.get("file_entry") or ()
    dirs = header.get("include_directory") or ()
    idx = file_idx if ver >= 5 else (file_idx - 1)
    if not (0 <= idx < len(files)):
        return ""
    fe = files[idx]
    name = _decode_dwarf_text(fe.get("name", ""))
    if not name:
        return ""
    dir_idx = int(fe.get("dir_index", 0) or 0)
    d_idx = dir_idx if ver >= 5 else (dir_idx - 1)
    d_name = _decode_dwarf_text(dirs[d_idx]) if (0 <= d_idx < len(dirs)) else ""
    if not d_name:
        return name
    if name.startswith(("/", "\\")):
        return name
    sep = "\\" if ("\\" in d_name and "/" not in d_name) else "/"
    return d_name.rstrip("/\\") + sep + name


class CodeResolver:
    """Fast lookup mapping Thumb/ARM PC or LR addresses to function symbols and source lines."""

    def __init__(
        self,
        funcs: list[tuple[int, int, str]] | None = None,
        lines: list[tuple[int, str, int]] | None = None,
    ) -> None:
        raw_funcs = sorted(funcs or [], key=lambda x: x[0])
        # Coalesce duplicate addresses preferring entries with non-zero size
        dedup_funcs: list[tuple[int, int, str]] = []
        for addr, sz, name in raw_funcs:
            if dedup_funcs and dedup_funcs[-1][0] == addr:
                prev_a, prev_sz, prev_n = dedup_funcs[-1]
                if sz > prev_sz or (sz == prev_sz and len(name) < len(prev_n)):
                    dedup_funcs[-1] = (addr, sz, name)
            else:
                dedup_funcs.append((addr, sz, name))
        self._funcs = dedup_funcs
        self._func_starts = [f[0] for f in self._funcs]

        self._lines = sorted(lines or [], key=lambda x: x[0])
        self._line_addrs = [ln[0] for ln in self._lines]

    @property
    def has_symbols(self) -> bool:
        return bool(self._funcs or self._lines)

    def looks_like_code(self, addr: int) -> bool:
        """Return True when ``addr`` lands inside a known function range or DWARF line table."""
        q = int(addr) & ~1
        if q == 0:
            return False
        loc = self.resolve(addr)
        return bool(loc.func or loc.file)

    def resolve(self, addr: int) -> CodeLocation:
        """Resolve a code address (clearing Thumb LSB bit 0) into CodeLocation."""
        raw = int(addr) & 0xFFFFFFFF
        q = raw & ~1
        func_name = ""
        func_off = 0
        if self._func_starts and q > 0:
            i = bisect_right(self._func_starts, q) - 1
            if i >= 0:
                f_addr, f_sz, f_nm = self._funcs[i]
                next_addr = self._func_starts[i + 1] if (i + 1 < len(self._func_starts)) else None
                end_bound = (f_addr + f_sz) if f_sz > 0 else min(
                    f_addr + 0x1000,
                    next_addr if next_addr is not None else (f_addr + 0x1000),
                )
                if f_addr <= q < end_bound:
                    func_name = f_nm
                    func_off = q - f_addr

        src_file = ""
        src_line = 0
        if self._line_addrs and q > 0:
            j = bisect_right(self._line_addrs, q) - 1
            if j >= 0:
                l_addr, fpath, lnum = self._lines[j]
                if fpath and lnum > 0 and (q - l_addr) < 0x1000:
                    src_file = fpath
                    src_line = lnum

        return CodeLocation(addr=raw, func=func_name, offset=func_off, file=src_file, line=src_line)


def load_code_resolver(elf_path: str | Path) -> CodeResolver:
    """Parse ELF STT_FUNC table and DWARF .debug_line program into a CodeResolver."""
    from elftools.elf.elffile import ELFFile

    p = Path(elf_path)
    if not p.is_file():
        return CodeResolver()

    funcs: list[tuple[int, int, str]] = []
    lines: list[tuple[int, str, int]] = []
    try:
        with open(p, "rb") as fh:
            elf = ELFFile(fh)
            exec_shndx: set[int] = set()
            for idx, sec in enumerate(elf.iter_sections()):
                if int(sec["sh_flags"]) & 0x4:  # SHF_EXECINSTR
                    exec_shndx.add(idx)
            for sec_name in (".symtab", ".dynsym"):
                symtab = elf.get_section_by_name(sec_name)
                if symtab is None:
                    continue
                for sym in symtab.iter_symbols():
                    nm = sym.name
                    if not nm or nm.startswith("$"):
                        continue
                    t = _sym_type(sym["st_info"]["type"])
                    if t not in ("function", "notype"):
                        continue
                    shndx = sym["st_shndx"]
                    if not isinstance(shndx, int) or shndx not in exec_shndx:
                        continue
                    val = int(sym["st_value"]) & ~1
                    sz = int(sym["st_size"])
                    if val == 0:
                        continue
                    funcs.append((val, sz, nm))

            if elf.has_dwarf_info():
                dwarf = elf.get_dwarf_info()
                for cu in dwarf.iter_CUs():
                    lp = dwarf.line_program_for_CU(cu)
                    if lp is None:
                        continue
                    for ent in lp.get_entries():
                        st = ent.state
                        if st is None:
                            continue
                        if st.end_sequence:
                            lines.append((int(st.address) & ~1, "", 0))
                            continue
                        fpath = _line_entry_path(lp.header, int(st.file))
                        if fpath and st.line > 0:
                            lines.append((int(st.address) & ~1, fpath, int(st.line)))
    except Exception:  # noqa: BLE001
        return CodeResolver()
    return CodeResolver(funcs=funcs, lines=lines)


def resolve_code_addresses(elf_path: str | Path, addrs: Sequence[int]) -> dict[int, CodeLocation]:
    """Batch-resolve a sequence of code addresses against ``elf_path``."""
    resolver = load_code_resolver(elf_path)
    return {int(a) & 0xFFFFFFFF: resolver.resolve(a) for a in addrs}
