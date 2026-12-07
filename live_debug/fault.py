"""ARM Cortex-M HardFault / BusFault / MemManage / UsageFault decoder and ELF reporter."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .backend import Var
from .elfsyms import CodeLocation, CodeResolver, load_code_resolver

MOCK_FAULT_SCENARIOS: tuple[tuple[str, str], ...] = (
    ("bfsr_preciserr", "BusFault · 精确数据总线访问错误 (PRECISERR + BFAR)"),
    ("ufsr_divzero", "UsageFault · 整数除零异常 (DIVBYZERO)"),
    ("mmfsr_daccviol", "MemManage · MPU/只读区数据违例 (DACCVIOL + MMAR)"),
    ("ufsr_undefinstr", "UsageFault · 未定义指令 / 跳飞 (UNDEFINSTR)"),
    ("impreciserr", "BusFault · 异步写缓冲不精确错误 (IMPRECISERR)"),
    ("healthy", "正常运行状态 (无活跃 Fault)"),
)

_HFSR_BITS: tuple[tuple[int, str, str, str], ...] = (
    (
        1 << 31,
        "DEBUGEVT",
        "调试事件引发 HardFault",
        "由调试断点、观察点或向量捕获触发。",
    ),
    (
        1 << 30,
        "FORCED",
        "异常强制升级为 HardFault",
        "原属 MemManage / BusFault / UsageFault，由于对应异常未使能或优先级受阻而升级为 HardFault，请重点查看下方 CFSR 细节。",
    ),
    (
        1 << 1,
        "VECTTBL",
        "中断向量表取址总线错误",
        "读取中断向量表时总线错误；常见于 SCB->VTOR 偏移未按要求对齐、或 Bootloader 跳转 App 后未重置 VTOR。",
    ),
)

_MMFSR_BITS: tuple[tuple[int, str, str, str], ...] = (
    (
        1 << 0,
        "IACCVIOL",
        "指令访问违例",
        "试图从禁止执行的内存区域取指（常见：空函数指针回调、函数表未初始化或栈被踩坏跳入 SRAM/NULL）。",
    ),
    (
        1 << 1,
        "DACCVIOL",
        "数据访问违例",
        "试图写入只读区域或违反 MPU 访问权限（需结合 MMFAR 检查目标地址）。",
    ),
    (
        1 << 3,
        "MUNSTKERR",
        "异常返回出栈 MemManage 错误",
        "退出中断/异常时访问栈区触发 MPU 违例，常见于栈溢出或手动改坏了 PSP/MSP。",
    ),
    (
        1 << 4,
        "MSTKERR",
        "异常入栈 MemManage 错误",
        "进入异常硬件压栈时发生 MPU 违例，高度怀疑 SP 栈指针已溢出到保护区外，此时栈帧数据可能不完整。",
    ),
    (
        1 << 5,
        "MLSPERR",
        "FPU 惰性压栈 MemManage 错误",
        "保存浮点上下文（S0–S15）时触发内存保护违例。",
    ),
)

_BFSR_BITS: tuple[tuple[int, str, str, str], ...] = (
    (
        1 << 0,
        "IBUSERR",
        "指令预取总线错误",
        "从非法总线地址取指；常见于函数指针指向未映射区或程序计数器 PC 被栈越界破坏。",
    ),
    (
        1 << 1,
        "PRECISERR",
        "精确数据总线访问错误",
        "发生同步精确总线错误，异常栈帧 Stacked PC 即为直接出错指令；常见原因：访问外设寄存器前未开 RCC 时钟、或空/野指针解引用。",
    ),
    (
        1 << 2,
        "IMPRECISERR",
        "不精确写缓冲总线错误",
        "因写缓冲异步延迟提交报错，实际出错指令通常位于 Stacked PC 之前的几条写指令且 BFAR 无效；可将 SCnSCB->ACTLR bit1 (DISDEFWBUF) 置 1 复现精确定位。",
    ),
    (
        1 << 3,
        "UNSTKERR",
        "异常返回出栈总线错误",
        "异常返回恢复寄存器时访问无效 SRAM 地址。",
    ),
    (
        1 << 4,
        "STKERR",
        "异常入栈总线错误",
        "进入异常压栈时访问非法 SRAM，强烈提示 MSP/PSP 栈指针已溢出越出物理 RAM 边界，堆/栈空间可能不足。",
    ),
    (
        1 << 5,
        "LSPERR",
        "FPU 惰性压栈总线错误",
        "硬件惰性保存浮点上下文时发生总线访问错误。",
    ),
)

_UFSR_BITS: tuple[tuple[int, str, str, str], ...] = (
    (
        1 << 0,
        "UNDEFINSTR",
        "未定义指令",
        "CPU 执行到非法指令编码；常见于 PC 跳入数据区、或编译器使用了内核未启用的指令集扩展。",
    ),
    (
        1 << 1,
        "INVSTATE",
        "非法 Thumb 状态 (EPSR.T=0)",
        "Cortex-M 仅支持 Thumb 状态（地址 bit0 必须为 1）；常见于函数指针最低位被清 0、或链接/手工构建跳转表未带 Thumb 位。",
    ),
    (
        1 << 2,
        "INVPC",
        "非法 PC / EXC_RETURN 值",
        "异常返回时加载了无效的 EXC_RETURN 或损坏的栈内返回地址（常见局部数组越界踩栈）。",
    ),
    (
        1 << 3,
        "NOCP",
        "协处理器未使能 (FPU 等)",
        "执行了浮点等协处理器指令但未开启权限；请检查启动代码中 SCB->CPACR 是否已设置 CP10/CP11 为全访问 (0xF << 20)。",
    ),
    (
        1 << 8,
        "UNALIGNED",
        "非对齐内存访问",
        "启用了 CCR.UNALIGN_TRP 且发生未对齐读取，或对未 4 字节对齐地址执行了 LDM/STM/LDRD/STRD（常见强转 uint8_t* 为结构体/uint32_t*）。",
    ),
    (
        1 << 9,
        "DIVBYZERO",
        "整数除以零",
        "启用了 CCR.DIV_0_TRP 且执行了除数为 0 的 SDIV/UDIV 运算。",
    ),
)


@dataclass
class FaultFinding:
    """Single decoded hardware fault status bit."""

    register: str
    bit_name: str
    bit_mask: int
    title: str
    detail: str
    severity: str = "critical"


@dataclass
class FaultReport:
    """Complete Cortex-M HardFault diagnosis report correlated with ELF symbols."""

    timestamp_str: str
    device: str
    target_mode: str
    in_fault: bool
    halted: bool
    auto_resumed: bool
    summary: str
    core_regs: dict[str, int] = field(default_factory=dict)
    scb_regs: dict[str, int] = field(default_factory=dict)
    findings: list[FaultFinding] = field(default_factory=list)
    vect_name: str = ""
    fault_addr_label: str = ""
    fault_addr: int | None = None
    fault_addr_valid: bool = False
    fault_addr_hint: str = ""
    stack_source: str = "N/A"
    stack_addr: int | None = None
    fpu_extended_frame: bool = False
    stack_align_padded: bool = False
    stacked_frame: dict[str, int] = field(default_factory=dict)
    pc_loc: CodeLocation | None = None
    lr_loc: CodeLocation | None = None
    stacked_pc_loc: CodeLocation | None = None
    stacked_lr_loc: CodeLocation | None = None
    backtrace_locs: list[CodeLocation] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    read_errors: list[str] = field(default_factory=list)
    raw_dump: str = ""


def _vector_name(ipsr: int) -> str:
    n = int(ipsr) & 0x1FF
    fixed = {
        0: "Thread 模式 (正常线程)",
        1: "Reset",
        2: "NMI",
        3: "HardFault",
        4: "MemManage",
        5: "BusFault",
        6: "UsageFault",
        11: "SVCall",
        12: "DebugMonitor",
        14: "PendSV",
        15: "SysTick",
    }
    if n in fixed:
        return fixed[n]
    if n >= 16:
        return f"外部中断 IRQ#{n - 16} (异常号 {n})"
    return f"系统异常 #{n}"


def _nearest_data_symbol(symbols: Sequence[Var], addr: int) -> str:
    target = int(addr) & 0xFFFFFFFF
    if not symbols or target == 0:
        return ""
    best: tuple[int, Var] | None = None
    for v in symbols:
        va = int(v.addr) & 0xFFFFFFFF
        if va <= 0:
            continue
        span = max(4, int(v.total_bytes or v.size or 4))
        if va <= target < va + span:
            return f"{v.name} + 0x{target - va:X}" if target > va else v.name
        dist = abs(target - va)
        if dist <= 64 and (best is None or dist < best[0]):
            best = (dist, v)
    if best is not None:
        v = best[1]
        va = int(v.addr) & 0xFFFFFFFF
        diff = target - va
        sign = "+" if diff >= 0 else "-"
        return f"邻近 {v.name} {sign} 0x{abs(diff):X}"
    if 0x4000_0000 <= target < 0x6000_0000:
        return "片上外设地址区 (0x40000000–0x5FFFFFFF，常见未开 RCC 时钟或无效外设偏移)"
    if target < 0x0000_1000:
        return "空指针附近低地址 (NULL 指针或结构体成员解引用失败)"
    return ""


def _decode_reg_bits(
    reg_name: str,
    reg_val: int,
    table: tuple[tuple[int, str, str, str], ...],
    findings: list[FaultFinding],
    severity: str = "critical",
) -> None:
    for mask, bit_name, title, detail in table:
        if reg_val & mask:
            findings.append(FaultFinding(
                register=reg_name,
                bit_name=bit_name,
                bit_mask=mask,
                title=title,
                detail=detail,
                severity=severity,
            ))


def format_fault_report(report: FaultReport) -> str:
    """Format a FaultReport into a structured plain-text diagnostic report."""
    lines: list[str] = [
        f"=== LiveDebug Cortex-M 故障诊断报告 ({report.timestamp_str}) ===",
        f"目标芯片: {report.device}   |   通道: {report.target_mode}   |   状态: {report.vect_name}",
        f"综合结论: {report.summary}",
        "",
    ]

    if report.findings:
        lines.append("[Fault 状态位译码]")
        for f in report.findings:
            lines.append(f"  - {f.register}.{f.bit_name}: {f.title}")
            lines.append(f"    {f.detail}")
        lines.append("")

    if report.fault_addr_label:
        val_txt = f"0x{report.fault_addr:08X}" if report.fault_addr is not None else "未知"
        valid_txt = "有效" if report.fault_addr_valid else "当前无效 (BFARVALID/MMARVALID=0)"
        extra = f" -> {report.fault_addr_hint}" if report.fault_addr_hint else ""
        lines.append(f"[故障访问地址 ({report.fault_addr_label})]: {val_txt} ({valid_txt}){extra}")
        lines.append("")

    lines.append("[ELF 源码与调用点定位]")
    if report.stacked_pc_loc is not None:
        lines.append(f"  崩溃时刻 Stacked PC : {report.stacked_pc_loc.format()}")
    elif "PC" in report.stacked_frame:
        lines.append(f"  崩溃时刻 Stacked PC : 0x{report.stacked_frame['PC']:08X}")
    if report.stacked_lr_loc is not None:
        lines.append(f"  上级返回 Stacked LR : {report.stacked_lr_loc.format()}")
    elif "LR" in report.stacked_frame:
        lines.append(f"  上级返回 Stacked LR : 0x{report.stacked_frame['LR']:08X}")
    if report.pc_loc is not None:
        lines.append(f"  当前停机内核 PC     : {report.pc_loc.format()}")
    elif "PC" in report.core_regs:
        lines.append(f"  当前停机内核 PC     : 0x{report.core_regs['PC']:08X}")
    if report.backtrace_locs:
        lines.append("  栈窗口回溯候选代码地址:")
        for bt in report.backtrace_locs:
            lines.append(f"    * {bt.format()}")
    lines.append("")

    if report.stacked_frame:
        sf = report.stacked_frame
        flags: list[str] = []
        if report.fpu_extended_frame:
            flags.append("含 FPU 扩展压栈")
        if report.stack_align_padded:
            flags.append("8B 对齐填充")
        flag_s = f" ({', '.join(flags)})" if flags else ""
        sp_s = f"0x{report.stack_addr:08X}" if report.stack_addr is not None else "未知"
        lines.append(f"[异常前硬件压栈现场 · {report.stack_source} = {sp_s}{flag_s}]")
        lines.append(
            f"  R0 =0x{sf.get('R0', 0):08X}  R1 =0x{sf.get('R1', 0):08X}  "
            f"R2 =0x{sf.get('R2', 0):08X}  R3 =0x{sf.get('R3', 0):08X}"
        )
        lines.append(
            f"  R12=0x{sf.get('R12', 0):08X}  LR =0x{sf.get('LR', 0):08X}  "
            f"PC =0x{sf.get('PC', 0):08X}  xPSR=0x{sf.get('xPSR', 0):08X}"
        )
        lines.append("")

    if report.scb_regs:
        scb = report.scb_regs
        cfsr = scb.get("CFSR", 0)
        lines.append("[SCB 系统故障控制寄存器]")
        lines.append(
            f"  CFSR =0x{cfsr:08X} (UFSR=0x{(cfsr >> 16) & 0xFFFF:04X}, "
            f"BFSR=0x{(cfsr >> 8) & 0xFF:02X}, MMFSR=0x{cfsr & 0xFF:02X})"
        )
        lines.append(
            f"  HFSR =0x{scb.get('HFSR', 0):08X}  SHCSR=0x{scb.get('SHCSR', 0):08X}  "
            f"ICSR =0x{scb.get('ICSR', 0):08X}  DFSR =0x{scb.get('DFSR', 0):08X}"
        )
        lines.append(
            f"  MMFAR=0x{scb.get('MMFAR', 0):08X}  BFAR =0x{scb.get('BFAR', 0):08X}  "
            f"VTOR =0x{scb.get('VTOR', 0):08X}  CPUID=0x{scb.get('CPUID', 0):08X}"
        )
        lines.append("")

    if report.core_regs:
        cr = report.core_regs
        lines.append("[当前内核寄存器]")
        core_parts = [
            f"{k}=0x{cr[k]:08X}"
            for k in ("PC", "LR", "SP", "MSP", "PSP", "xPSR", "CONTROL", "PRIMASK")
            if k in cr
        ]
        if core_parts:
            lines.append("  " + "  ".join(core_parts))
        lines.append("")

    if report.hints:
        lines.append("[排查建议]")
        for i, h in enumerate(report.hints, 1):
            lines.append(f"  {i}. {h}")

    if report.read_errors:
        lines.append("")
        lines.append("[读取告警]")
        for e in report.read_errors:
            lines.append(f"  ! {e}")

    return "\n".join(lines).rstrip() + "\n"


def analyze_fault_snapshot(
    snapshot: dict,
    *,
    elf_path: str = "",
    device: str = "STM32F407IG",
    symbols: Sequence[Var] = (),
    resolver: CodeResolver | None = None,
) -> FaultReport:
    """Decode raw SCB/CPU registers and stack frame from ``read_fault_context()``."""
    core_regs = {str(k): int(v) & 0xFFFFFFFF for k, v in (snapshot.get("core_regs") or {}).items()}
    scb_regs = {str(k): int(v) & 0xFFFFFFFF for k, v in (snapshot.get("scb_regs") or {}).items()}
    cfsr = scb_regs.get("CFSR", 0)
    hfsr = scb_regs.get("HFSR", 0)
    mmfsr = cfsr & 0xFF
    bfsr = (cfsr >> 8) & 0xFF
    ufsr = (cfsr >> 16) & 0xFFFF
    ipsr = (scb_regs.get("ICSR", 0) or core_regs.get("xPSR", 0)) & 0x1FF
    vect_name = _vector_name(ipsr)

    findings: list[FaultFinding] = []
    # Check specific configurable faults first so root-cause leads over HFSR.FORCED
    _decode_reg_bits("BFSR", bfsr, _BFSR_BITS, findings, severity="critical")
    _decode_reg_bits("UFSR", ufsr, _UFSR_BITS, findings, severity="critical")
    _decode_reg_bits("MMFSR", mmfsr, _MMFSR_BITS, findings, severity="critical")
    _decode_reg_bits("HFSR", hfsr, _HFSR_BITS, findings, severity="warn" if findings else "critical")

    fault_addr_label = ""
    fault_addr: int | None = None
    fault_addr_valid = False
    fault_addr_hint = ""
    if bfsr & (1 << 7):  # BFARVALID
        fault_addr_label = "BFAR"
        fault_addr = scb_regs.get("BFAR", 0)
        fault_addr_valid = True
    elif mmfsr & (1 << 7):  # MMARVALID
        fault_addr_label = "MMFAR"
        fault_addr = scb_regs.get("MMFAR", 0)
        fault_addr_valid = True
    elif bfsr & (1 << 2):  # IMPRECISERR -> BFAR invalid
        fault_addr_label = "BFAR"
        fault_addr = scb_regs.get("BFAR", 0)
        fault_addr_valid = False

    if fault_addr is not None and fault_addr_valid:
        fault_addr_hint = _nearest_data_symbol(symbols, fault_addr)

    stacked_words = list(snapshot.get("stacked_words") or [])
    stacked_frame: dict[str, int] = {}
    if len(stacked_words) >= 8:
        for nm, w in zip(("R0", "R1", "R2", "R3", "R12", "LR", "PC", "xPSR"), stacked_words[:8]):
            stacked_frame[nm] = int(w) & 0xFFFFFFFF

    if resolver is None and elf_path and Path(elf_path).is_file():
        resolver = load_code_resolver(elf_path)

    def _loc(val: int | None) -> CodeLocation | None:
        if val is None:
            return None
        if resolver is not None and resolver.has_symbols:
            return resolver.resolve(val)
        return CodeLocation(addr=int(val) & 0xFFFFFFFF)

    pc_loc = _loc(core_regs.get("PC")) if "PC" in core_regs else None
    lr_loc = _loc(core_regs.get("LR")) if "LR" in core_regs and (core_regs["LR"] & 0xFFFFFF00) != 0xFFFFFF00 else None
    stacked_pc_loc = _loc(stacked_frame.get("PC")) if "PC" in stacked_frame else None
    stacked_lr_loc = _loc(stacked_frame.get("LR")) if "LR" in stacked_frame else None

    backtrace_locs: list[CodeLocation] = []
    if resolver is not None and resolver.has_symbols:
        seen_q: set[int] = set()
        for w in snapshot.get("stack_tail_words") or ():
            val = int(w) & 0xFFFFFFFF
            # On ARM Thumb-2, saved return addresses on stack almost always have LSB bit 0 set
            if (val & 1) == 0 or val < 0x1000:
                continue
            q = val & ~1
            if q in seen_q:
                continue
            if resolver.looks_like_code(val):
                seen_q.add(q)
                backtrace_locs.append(resolver.resolve(val))
                if len(backtrace_locs) >= 6:
                    break

    in_fault = bool(findings or ipsr in (3, 4, 5, 6))
    hints: list[str] = []
    if not in_fault:
        summary = "未检测到活跃 HardFault / BusFault / UsageFault / MemManage 异常（内核运行状态正常）。"
        hints.append("若系统仅表现卡死但 CFSR=0、HFSR=0：请检查是否陷入外设轮询死循环、高优先级中断饿死、关闭全局中断或 WFI/低功耗睡眠。")
    else:
        primary = next((f for f in findings if f.register != "HFSR" or f.bit_name != "FORCED"), findings[0] if findings else None)
        if primary is not None:
            summary = f"{primary.register}.{primary.bit_name} — {primary.title}"
        else:
            summary = f"处于 {vect_name} 异常上下文（CFSR=0x{cfsr:08X}, HFSR=0x{hfsr:08X}）"
        if fault_addr_valid and fault_addr is not None:
            summary += f" (访问地址 0x{fault_addr:08X})"
        if stacked_pc_loc is not None and stacked_pc_loc.func:
            loc_tail = f" · {Path(stacked_pc_loc.file).name}:{stacked_pc_loc.line}" if stacked_pc_loc.file else ""
            summary += f" @ {stacked_pc_loc.func}(){loc_tail}"

        if bfsr & (1 << 1) and fault_addr is not None and 0x4000_0000 <= fault_addr < 0x6000_0000:
            hints.append(f"出错地址 0x{fault_addr:08X} 位于外设区：请核对 __HAL_RCC_*_CLK_ENABLE() 是否已在访问前开启。")
        if bfsr & (1 << 1) and fault_addr is not None and fault_addr < 0x0000_1000:
            hints.append(f"出错地址 0x{fault_addr:08X} 接近 0 地址：重点排查 Stacked PC 对应语句中的空指针或未初始化结构体指针解引用。")
        if (bfsr & (1 << 4)) or (mmfsr & (1 << 4)) or (ufsr & (1 << 2)):
            hints.append("存在入栈/返回 PC 损坏迹象：请重点增大启动文件 Heap/Stack 或 RTOS 任务栈大小，并检查局部数组/memcpy 越界。")
        if bfsr & (1 << 2):
            hints.append("IMPRECISERR 受 Cortex-M 写缓冲影响导致 Stacked PC 略滞后，建议临时设置 ACTLR.DISDEFWBUF=1 后复现。")
        if not elf_path:
            hints.append("当前未选择固件 ELF：在顶部目标配置加载对应 .elf 后再点诊断，即可将 PC/LR 自动映射到 C 函数与源码行号。")
        elif resolver is not None and not resolver.has_symbols:
            hints.append("当前 ELF 缺少调试行号或函数符号：建议编译选项保留 `-g` 以定位到源码文件与行号。")

    report = FaultReport(
        timestamp_str=time.strftime("%Y-%m-%d %H:%M:%S"),
        device=device,
        target_mode=str(snapshot.get("target_mode") or "J-Link"),
        in_fault=in_fault,
        halted=bool(snapshot.get("now_halted", False)),
        auto_resumed=bool(snapshot.get("auto_resumed", False)),
        summary=summary,
        core_regs=core_regs,
        scb_regs=scb_regs,
        findings=findings,
        vect_name=vect_name,
        fault_addr_label=fault_addr_label,
        fault_addr=fault_addr,
        fault_addr_valid=fault_addr_valid,
        fault_addr_hint=fault_addr_hint,
        stack_source=str(snapshot.get("stack_source") or "N/A"),
        stack_addr=snapshot.get("stack_addr"),
        fpu_extended_frame=bool(snapshot.get("fpu_extended_frame", False)),
        stack_align_padded=bool(snapshot.get("stack_align_padded", False)),
        stacked_frame=stacked_frame,
        pc_loc=pc_loc,
        lr_loc=lr_loc,
        stacked_pc_loc=stacked_pc_loc,
        stacked_lr_loc=stacked_lr_loc,
        backtrace_locs=backtrace_locs,
        hints=hints,
        read_errors=list(snapshot.get("read_errors") or []),
    )
    report.raw_dump = format_fault_report(report)
    return report
