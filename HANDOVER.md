# 交接文档 — LiveDebug（嵌入式实时变量调试与 3D 姿态可视化）

> 本文档面向接手开发或测试的工程师与 AI Agent，记录项目截至最新迭代（`main` 分支，已完成 **`#24` SEGGER RTT 全探针双向日志与二进制帧流**、**`#26` 多探针扩展**、**三探针标准化真机基准测试** 及 **Windows 安装向导异步流式日志与国内镜像加速修复**）的**当前进度、项目专属规则、完整模块地图、关键技术决策与已知坑位、验证现状，以及下一阶段的剩余待办清单**。

---

## 1. 项目概况与当前位置

- **仓库目录**：`/home/oxide/live_debug_app`（远端：`https://github.com/SUT-DTS/LiveDebug.git`）
- **版本与架构**：`v0.2.2`（已从早期的 Tkinter 单窗口原型全面演进为 **PySide6 + NumPy/SciPy + OpenGL** 多窗口桌面级调试工作区，已完整适配 **Linux** 与 **Windows 10/11 64-bit**）
- **当前代码基线**：`main` 分支（完整覆盖路线图 `#1`–`#7`、`#10`–`#13`、`#15`–`#18`、`#24`、`#26`，并已通过 `Horco CMSIS-DAP`、`ST-Link V2` 与 `SEGGER J-Link V9.70` 实体 `STM32F407IG` 高刷采集真机联调及 130 项自动化测试）
- **默认运行与测试环境**：
  - 核心依赖（见 [pyproject.toml](pyproject.toml)）：`PySide6>=6.5`、`numpy>=1.24`、`scipy>=1.10`、`pyelftools>=0.30`；可选依赖 `[jlink]` 与 `[app]`（PyInstaller 打包）
  - 启动入口：`live_debug.app:main`（`python -m live_debug` 或安装后的 CLI 脚本，详见 [app.py](live_debug/app.py) 与 [pyproject.toml](pyproject.toml)）
  - 常用构建命令（见 [Makefile](Makefile)）：`make install`、`make install-jlink`、`make app`（`pyinstaller packaging/live_debug.spec`）、`make desktop`、`make uninstall-desktop`
  - 本机验证环境：`/home/oxide/anaconda3/bin/python3`（无头测试需加 `QT_QPA_PLATFORM=offscreen`）
  - 持久化配置版本：`build_initial_config()` 使用 `cfg_version=7`（含主题、采样与 `bg_*` 桌面背景及窗口画布透明度设置）

---

## 2. 项目专属开发、UI 与硬件规则（接手必守）

> 以下规则汇总自项目所有者在多轮开发迭代中确立的工程规范、UI/交互审美标准与嵌入式硬件底线，后续任何改动均需遵守：

### 2.1 文档联动与版本管理规则
1. **简体中文提交与及时推送**：所有 Git commit message 必须统一使用**简体中文**精准描述修改内容；每次功能开发或修复并在本地测试验证通过后，及时提交并推送至 `origin/main`。
2. **推送前联动更新双文档**：
   - 改动涉及安装方式、系统适配、启动命令或面向用户的说明时，推送前必须同步更新 [README.md](README.md) 与 [README_zh.md](README_zh.md)（保持中英双语同步完整，暂未适配的系统明确写「暂无」）；
   - 改动涉及功能实现、模块架构、技术坑位、性能优化或测试基准时，推送前必须同步更新本文档（[HANDOVER.md](HANDOVER.md)）。
3. **保护本地调试工程目录**：[project/](project) 等本地个人调试工程（如 `UserCtl.livedebug`）切勿误暂存或提交到公共仓库。
4. **优先跨领域参考成熟开源项目并先征询意见**：面对新功能、交互/架构重设计、图标视觉或对外展示（README/GitHub 简介与标签等）改版时，优先调研不同领域高星开源项目的成熟范式并附可查证仓库网址，整理多套方案供用户挑选确认后再实施。

### 2.2 UI 视觉、文案与交互铁律
1. **Material Design 成套主题与低刺激观感**：
   - 配色严格遵循 Material Design 体系（参考项目主题预设，删除零散单独配色项、统一走成套主题）；
   - 主背景必须柔和低变化，桌面与浅色模式亮度克制，整体略暗于内容子窗口，绝不抢走波形和 3D 模型的视觉注意力。
2. **大圆角控件、同主题渐变毛玻璃与二次防重影模糊**：
   - 按钮及交互组件优先采用大圆角风格，减少生硬直角；
   - 侧栏、悬浮 HUD 胶囊、设置弹窗、右键面板统一采用**与当前主题色匹配的渐变染色透明毛玻璃**（禁止渐变到纯灰或纯黑）；
   - 下拉弹窗与二级悬浮菜单需叠加二次背景模糊遮罩，确保不透出底层文字导致重影。
3. **平滑动效与窗口/变量生命周期隔离**：
   - 窗口展开、贴靠、折叠、抽屉及弹窗均保持平滑缓动（禁止瞬移或僵硬跳变），同时保障动画与高刷采样不掉帧；
   - **全新启动与空白新建原则**：默认桌面仅保留核心波形窗，不从上次退出状态继承遗留窗口和旧变量；非预设打开新组件窗口时必须保持纯空白（如纯空白 3D 坐标网格），绝不自动塞入旧内容；
   - **窗口编号复用与设置确认隔离**：关闭窗口后新开窗口复用最小空闲序号 `1..N`（不无限递增）；设置选项修改须在点击「应用/确定」后再统一持久化与刷新界面；切换 ELF 时自动清理旧工程变量，同 ELF 重载时保留变量与历史。
4. **界面文案极简、专业化**：
   - 统一采用精准嵌入式/仪器术语（例如统一称「变量」而非「监视」），删除多余计数数字与冗余提示文案。

### 2.3 嵌入式调试语义与实机测试底线
1. **真实硬件语义与严格状态机（拒绝“假实现”）**：
   - **暂停（Pause）**：必须是真正的 MCU 内核级停机（如 `halt` / `restart` 配合时间基准无缝重锚定，或 Mock 时钟冻结），而非仅在上位机停读；
   - **启停状态机**：**停止**后仅冻结画面与统计、不断开探针连接；**运行**前先清零旧曲线/缓存与时钟基准再重启采集；**断开**时先恢复运行处于停核状态的 MCU，再释放探针并清空画布。
2. **真机高刷实测与探针释放原则**：
   - 涉及采样率、掉帧、跳拍、Waveform/3D 并发渲染卡顿或探针通讯的问题，必须结合真实目标板与探针在真实桌面（如 `DISPLAY=:1`）做 Profiling 和实物验证，不可仅以 Mock 通过代替；
   - 任何自动化/脚本真机验证结束后必须在 `finally` 中调用断开清理并确认无残留 `openocd` / `JLink` 占位进程。

---

## 3. 功能与优化路线图总进度（对照 30 项规划表）

> 对照此前整理的 30 项规划表，目前已彻底完成 **P0 全部 5 项（`#1`–`#5`）**、**P1 中的 `#6`、`#7`（含扩展拟合与频谱分析）、`#10`、`#11`、`#12`、`#13`、`#15`、`#16`、`#17`**、**P2 独占特性 `#18`** 以及 **P3 多探针后端 `#26`**；并在路线图之外额外完成了**多窗口桌面工作区、3D 姿态渲染加速与异步加载、整体帧率深度优化、自定义桌面背景与毛玻璃实时透视同步、完整采集生命周期与全新启动/切换 ELF 隔离、启动自动检查更新、Windows 10/11 全链路适配与图形安装向导**。

| 编号 | 类别 | 功能 / 优化项 | 状态 | 说明与对应 Commit / 模块 |
| :-: | :--- | :--- | :---: | :--- |
| **#1** | 采样引擎 | 连续地址块合并读 + 32 位对齐 | **已完成** | `ReadRegion` + `coalesce_read_regions` + `JLinkBackend` `ReadMemEx`（`89e2647`） |
| **#2** | 采样引擎 | 接入 `JLINK_HSS_*` 硬件高速采样 | **已完成** | 探针支持时启用硬件缓冲批量回传，不支持自动回退 `#1`（`89e2647`） |
| **#3** | 采样引擎 | 突破 1 ms 周期限制 + 真实采样率/丢帧监控 | **已完成** | 支持目标 Hz / 亚毫秒周期 pacing，记录精确采样时间戳与真实速率监控（`89e2647`） |
| **#4** | 波形渲染 | 连续 NumPy 存储 + `O(log N)` 二分切窗 + 向量化极值抽稀 | **已完成** | `WatchItem` 环形缓冲+归档+多级 Min/Max 金字塔，`decimate_watch_item`（`2ea6572`、`b6aefbf`、`016e58e`） |
| **#5** | 历史精度 | 无损原始采样导出与历史缓存策略修复 | **已完成** | CSV/历史保留完整原始时间戳与全精度浮点；标尺高精度自适应 `fmt_dt_interval`（`2ea6572`） |
| **#6** | 波形分析 | 多子图分栏（1–4 图联动）+ 单通道归一化（0–1） | **已完成** | 支持 1–4 联动子图、加减快捷按钮、空画布多子图网格预览与右键子图管理（`512670b`、`8ed4c4e`） |
| **#7** | 波形分析 | A/B 双标尺区间测量 & 统计栏 | **已完成 + 扩展** | 支持 `Δt`、`1/Δt Hz`、`B - A`、`RMS/均值/峰峰值`（`dd4625c`）；并扩展了 **8 模型时间函数拟合** `CurveFitDialog`（`89dac4f`、`3510dcc`）与 **A/B 区间频谱分析** `IntervalSpectrumDialog`（`dff3474`） |
| **#8** | 波形分析 | 示波器 Trigger 触发与 Pre-Trigger 预触发冻结 | **未开始** | 计划支持上升沿/下降沿/阈值/条件表达式触发与触发前后窗口锁存 |
| **#9** | 波形分析 | 虚拟数学通道（Math Channels） | **未开始** | 计划支持上位机公式派生曲线（如 `a - b`、`atan2(y, x)`、`sqrt(id^2+iq^2)` 等） |
| **#10** | 波形分析 | 实时 FFT 频谱图 + XY 相平面图 | **已完成** | `FFTView`（多高点自动居中、手动频段）与 `XYPlotView`（支持变量索引直接选通道）（`928e71e`、`def447f`、`54d06a1`） |
| **#11** | 符号内存 | 多级指针解引用（Pointer Chasing） | **已完成** | [elfsyms.py](live_debug/elfsyms.py) 环保护解析 `DW_TAG_pointer_type`；[core.py](live_debug/core.py) 展开 `p->m`/`*p`/`**pp`/`p[i]`；[qt_app.py](live_debug/qt_app.py) 每周期 `resolve_pointer_var_addr` 安全防野指针 + 合并读动态地址，自动退/复 HSS |
| **#12** | 符号内存 | 位域（Bitfield）& 枚举名（Enum）解码 | **已完成** | [elfsyms.py](live_debug/elfsyms.py) 解析 `DW_TAG_enumeration_type` 与 DWARF2–5 位域偏移；[backend.py](live_debug/backend.py) 符号扩展解包与 `apply_bitfield_write` RMW 安全写回；[qt_hud.py](live_debug/qt_hud.py) 右键快选枚举 |
| **#13** | 符号内存 | 多进制与特殊格式显示（Hex / Bin / ASCII / Q-format） | **已完成** | [backend.py](live_debug/backend.py) `format_var_values` / `parse_formatted_value`；[core.py](live_debug/core.py) `WatchItem.set_display_format` 无损保留原始值并缩放曲线；HUD / 历史表 / 写回全链路联动 |
| **#14** | 调参交互 | 安全调参面板（滑块 / `+/-` 步进 / Toggle / 硬限幅） | **未开始** | 替代双击文本改写，支持上下限保护与参数回滚 |
| **#15** | 底层调试 | 内核控制（Halt / Run / Reset）+ HardFault 诊断 | **已完成** | **1) Halt / Resume**：`jlink.halt()`/`restart()` 与 Mock 仿真时钟冻结无缝续采（`0e5b941`）；**2) Reset (Run / Halt)**：[backend.py](live_debug/backend.py) `JLinkBackend.reset_core` / `MockBackend.reset_core` 与 [qt_app.py](live_debug/qt_app.py) 顶栏 `复位 ▾`；**3) HardFault 一键诊断**：[backend.py](live_debug/backend.py) `read_fault_context` 瞬停读取 Cortex-M 别名寄存器 + SCB `0xE000ED00..0xE000ED3F` + `EXC_RETURN`/`MSP`/`PSP`/FPU/`STKALIGN` 自动展开栈帧（健康则自动恢复）、[elfsyms.py](live_debug/elfsyms.py) `CodeResolver` 函数符号与 DWARF2–5 `.debug_line` 行表反解、[fault.py](live_debug/fault.py) 异常解码与建议生成、[qt_dialogs.py](live_debug/qt_dialogs.py) `FaultDiagnosisDialog` 三标签页诊断弹窗与 Mock 故障模拟场景 |
| **#16** | 底层调试 | CMSIS-SVD 外设寄存器视图 & 原始 Memory Hex Dump | **已完成** | [svd.py](live_debug/svd.py) 完整 XML 解析（`derivedFrom`、`<dim>` 数组与簇、3 种位域语法、`readAction` 标识与 `build_mock_svd_device()`）；[qt_mem_svd.py](live_debug/qt_mem_svd.py) `SvdPeripheralView`（逐寄存器安全读、跳过 `WO`/`readAction` 副作用寄存器、RMW 写回、跳转到内存）与 `MemoryHexView`（`8/16/32-bit` LE、`128B–4KB` 分页、符号/`*ptr` 定位、变动字节高亮、原地写入、`.bin`/`.txt` 导出）；[backend.py](live_debug/backend.py) Mock 外设模型（`RCC`/`GPIOA`/`TIM1`/`USART1`）与重叠写入修复；[qt_hud.py](live_debug/qt_hud.py)/[qt_app.py](live_debug/qt_app.py) HUD 右键直达内存视图 |
| **#17** | 工程效率 | ELF 自动监听热重载 + 多工程 Profile + 离线回放 | **已完成** | **1) ELF 自动热重载**：[core.py](live_debug/core.py) `refine_vars_with_dwarf` 与 [qt_app.py](live_debug/qt_app.py) 防抖监听 `_poll_elf_watch`/`reload_elf_symbols`，重编译后按变量名无缝迁移动态观测地址及结构体/指针偏移并保留样本历史与显示格式，符号移除时设 `_missing_sym` 自动避开脏地址读取；**2) 便携多工程 `.livedebug`**：`save_project_file`/`load_project_file` 相对路径序列化 `.elf`/`.svd`/`.3mf`，[qt_dialogs.py](live_debug/qt_dialogs.py) `TargetPopover`、`SettingsDialog` 与 `+` 菜单提供打开/保存/最近工程/`--project` 启动及 HUD 展开树恢复；**3) CSV 离线回放**：`import_watch_csv` + 三端入口 + `_offline` 全视图时光机回放（`07d7632`） |
| **#18** | 独家壁垒 | 波形 ↔ 3D 姿态「时间轴双向同步回放（时光机）」 | **已完成** | [core.py](live_debug/core.py) 精确历史取值与轨迹切片 `values_at`/`watch_time_bounds`/`trail_points_at`；[qt_app.py](live_debug/qt_app.py) 暂停/停止自动弹出全局回放栏、恢复/运行自动收起（顶栏 `make_play_icon`/`make_pause_icon`/`make_step_icon` 矢量胶囊控制与单「收起」键）；[qt_wave.py](live_debug/qt_wave.py) `⏱` 游标与 `Alt+左键`/中键菜单同步拖放；[qt_pose.py](live_debug/qt_pose.py) 历史轨迹点悬停时间戳徽章与点击/`Alt+左键`反向定位波形；[qt_plots.py](live_debug/qt_plots.py) XY 相图回放游标点与 HUD 同步读数 |
| **#19** | 独家壁垒 | 免 ROS「URDF 多连杆关节树」DWARF 直驱数字孪生 | **未开始** | 扩展 [qt_pose.py](live_debug/qt_pose.py) 多关节运动学链 |
| **#20** | 独家壁垒 | 3D 目标幽灵对照体 + 物理矢量动态箭头 | **未开始** | 扩展 [qt_pose.py](live_debug/qt_pose.py) 半透明幽灵体与力/推力箭头渲染 |
| **#21** | 独家壁垒 | 控制回路阶跃自动评测 + 幽灵对比曲线（Tuning Studio） | **未开始** | 结合写入与 [qt_wave.py](live_debug/qt_wave.py) 自动计算上升时间/超调量/稳态误差及历史幽灵对比 |
| **#22** | 独家壁垒 | 异常黑匣子 + Fault 自动写保护停机 + 一键诊断报告 | **未开始** | 依赖 `#8` 触发器 + `#10` FFT + `#15` Fault 捕获 |
| **#23** | 协同生态 | DWARF 源码行直达 + 本地只读 AI / MCP 调试桥接 | **未开始** | 提取 `DW_AT_decl_file`/`line` 并提供只读本地摘要接口 |
| **#24** | 探针/协议 | 接入 SEGGER RTT 双向日志 & 高速二进制帧流 | **已完成** | 双栈全探针方案落地（`rtt.py` + `qt_rtt.py`）：1) **`JLinkRttTransport`**：复用 `JLinkBackend` 硬件原生 `JLINK_RTTERMINAL_*`；2) **`SwdRttTransport`**：通过任意探针 `read/write` 直接扫描/解析 `_SEGGER_RTT` 控制块与环形 `WrOff`/`RdOff` 指针（兼容 `ST-Link` / `CMSIS-DAP` / `OpenOCD` / `pyOCD` / `probe-rs` / `MockBackend`）；3) 工作区 `RTT 终端` 子窗提供 ANSI 16/256/RGB 彩色渲染、关键字过滤、上下行命令行历史与 HEX 发送，以及 **JustFloat** / **Fixed** 二进制帧流自动解码成 `rtt.ch*` 虚拟通道直入波形/FFT/XY/时光机 |
| **#25** | 探针/协议 | 接入 SWO / ITM 硬件追踪（Trace Viewer） | **未开始** | 启用 `pylink` `swo_*` 接口 |
| **#26** | 探针/协议 | 多探针扩展（`probe-rs` / CMSIS-DAP / ST-Link / OpenOCD） | **已完成** | [probes.py](live_debug/probes.py)：支持 `SEGGER J-Link`、`CMSIS-DAP`、`ST-Link`、`probe-rs`、`OpenOCD`（Tcl RPC 批量 `read_memory` 与 0.11 `mdw`/`mdb` 回退）、`pyOCD` 与远程 `GDB Server`（RLE / `NoAck` / `target.xml`），内建 Cortex-M CoreDebug 兜底支持 `Attach`/`Reset`/HardFault 诊断，并在 [qt_dialogs.py](live_debug/qt_dialogs.py) `TargetPopover` 提供一键「扫描」与驱动智能路由 |
| **#27** | 探针/协议 | 接入 `XRDAP` 后端（`xrdap-ffi`）支持高采与真无线 | **未开始** | 绑定 `xrdap-ffi` 与硬件探针 |
| **#28** | 探针/协议 | 串口 / CAN / TCP / UDP 流式协议后端 | **未开始** | 新增流式协议后端 |
| **#29** | 固件配合 | 可选固件侧环形录制器（Recorder `c/h` 模块） | **未开始** | 面向无 SWO 芯片或电流环的超高速本地录制读出 |
| **#30** | 底层重构 | 采集与计算内核下沉 Rust（`PyO3` + `gimli` + `probe-rs`） | **未开始** | 长期底层高性能重构目标 |

### 路线图之外已完成的重要工作
1. **桌面多窗口工作区重构**（`928e71e`、`def447f`、`54d06a1`）：从固定分栏升级为 `WorkspaceStage` + `WorkspaceSubWindow` 桌面系统，支持顶部窗口总栏、8 向拖放缩放、屏幕边缘贴靠分屏、几何动效、空白 3D 窗口、`TargetPopover` 目标工作区预设，以及 `HudWatchOverlay` 浮动观察胶囊（拖拽排序、行内写入、姿态绑定）。
2. **整体渲染帧率深度优化**（`b6aefbf`、`2339a86`、`016e58e`、`b3589c2`、`c204d8d`）：
   - 波形从 `QPainterPath` 切换至 `QLineF` 批量绘制，并新增 OpenGL GLSL 4x MSAA 实例化渲染 `_GLWaveRenderer`；
   - 修复采样线程 GIL 自旋饥饿、消除冗余双重毛玻璃截图与 `O(N)` 表格重建；
   - 3D 模型改为多进程异步解析与 `.npz` 磁盘缓存、`O(N)` 顶点聚类抽稀、单次合批渲染，并修复暂停时历史轨迹迁移异常；
   - 整体降低浅色模式与桌面毛玻璃过度亮度，统一 Material 3 视觉体系。
3. **主背景无条纹渲染与自定义背景设置 + 采集生命周期重塑**（`0e5b941`）：
   - 解决深色放射渐变 8-bit 色阶条纹问题，引入向量化 `float32` + 交错梯度噪声（IGN）抖动算法；
   - 在设置中新增 **「桌面背景」第 3 标签页**（图片导入、cover/contain/stretch/center 适应模式、模糊半径 `0–40 px`、背景透明与暗角蒙版、`bg_win_opacity` 子窗画布透明）；
   - 彻底理顺采集按钮状态机与 MCU 内核级暂停语义。
4. **启动自动检查更新、Windows 10/11 适配与图形安装向导**（`6129138`、`3899003`、`c30b9e9`）：
   - 新增 [updater.py](live_debug/updater.py) 与 `UpdateDialog`，启动静默检查 `SUT-DTS/LiveDebug` 更新，最新版不弹窗、发现新版支持一键升级/跳过，并兼容旧个人/旧组织地址迁移及 GitHub API 限流降级；
   - Windows 适配注册表/多盘符/PATH/STM32CubeIDE J-Link DLL 搜索、64/32 位位数误配提示、`%APPDATA%` 配置路径、高分屏/`OpenGL` 安全回退与不截断 `show_message_box`；
   - 提供零依赖 PowerShell WinForms 安装器 [installer/Install-LiveDebug.ps1](installer/Install-LiveDebug.ps1)、[Install-LiveDebug.bat](Install-LiveDebug.bat)、跨平台 [install_wizard.py](install_wizard.py) 与 Inno Setup 脚本 [packaging/windows_installer.iss](packaging/windows_installer.iss)。
5. **全新启动隔离、交互修复、毛玻璃实时透视同步与全链路流畅动效**（`4bff7c5`、`c37d651`）：
   - 启动/退出不继承上次遗留窗口与旧变量，切换 ELF 自动清理旧观测并在同工程保留变量；
   - 窗口编号 `1..N` 复用已关闭最小空闲序号；设置修改统一点击「应用/确定」才写入持久化并刷新；
   - `BackdropRefreshWatcher` + `backdrop_sig()` 在移动波浪下动态同步毛玻璃背景，`DialogOpenAnimator` 为全部弹窗增加 `OutCubic` 渐显动效；
   - 修复 HUD 内联改值框左移覆盖变量名/窗口标签及底字透出（[qt_hud.py](live_debug/qt_hud.py) `_inline_edit_rect` + `retainSizeWhenHidden`）；
   - 优化动画期间每帧缓存/FBO/NumPy 渐变重建（[qt_theme.py](live_debug/qt_theme.py) LRU 缓存淘汰、`paint_cached_canvas_frame`、抽屉单次毛玻璃切片复用、单驱动 `QVariantAnimation` 与轻量过渡底图），显著降低掉帧。
6. **高刷采集节拍稳定性与 DAPLink / J-Link 全链路调优**（`e9bf55e`–`1ca5c5f`）：
   - OpenOCD 子进程防 `stdout` 管道写满卡死、零拷贝 `eval_raw`、`_ld_p` 6 字节裸过程缓存与 `PollPacer` 闭环追赶/自适应休眠补偿；
   - 波形局部叠层曝光复用 `_frame_pix` 避免 30 Hz HUD 触发 80+ FPS 冗余 OpenGL 读回；
   - 修复 `JLinkBackend.connect()` 后 `pylink` 重置时钟至 `2000 kHz` 的隐患，支持超限 HSS 动态旁路切换 SWD 并降低主/采线程 GIL 抢占，实物 `CMSIS-DAP` 与 `J-Link V9` 均达 `2000 Hz` 满频稳采。

---

## 4. 代码库全貌与近期已修改文件清单

目前 `live_debug/` 与 `tests/` 合计 **41,637 行 Python 代码**（核心包 **33,184** 行 + 测试 **8,453** 行）。

### 4.1 核心包模块地图（`live_debug/`）

| 文件 | 行数 | 核心职责与主要类/符号 |
| :--- | :---: | :--- |
| [core.py](live_debug/core.py) | 3149 | 主题预设与配置持久化（`cfg_version=7`、`AppData`/`XDG` 兼容、含 `default_probe`/`default_probe_target`/`recent_svds`/`recent_projects`/`auto_reload_elf`/`adaptive_poll_pace`）；双环闭环节拍与自适应 `sleep` 过冲校准 `PollPacer`（`0.85 ms` 最小休眠门限，解耦跳拍遥测与 `max(15 ms, min(50 ms, 40 周期))` 追赶窗口）；DWARF 展开 `children_of`/`resolve_var` 与共用精炼 `refine_vars_with_dwarf`；`WatchItem`（含 `_offline`/`_missing_sym` 标记、环形+归档+金字塔+`set_display_format`）；`decimate_watch_item`；时光机历史查找 `values_at`/`watch_time_bounds`/`trail_points_at`；A/B 统计与 8 模型拟合；CSV 导出/导入与 `.livedebug` 便携工程读写 `save_project_file`/`load_project_file` |
| [backend.py](live_debug/backend.py) | 2284 | `Var`、`resolve_pointer_var_addr`（动态防野指针）、`apply_bitfield_write`（RMW 安全写入）、`format_var_values`/`parse_formatted_value`（Dec/Hex/Bin/ASCII/Enum/Q15..Q31）；`ReadRegion`/`coalesce_read_regions`；`MockBackend`（含真实 32 位 `_SEGGER_RTT` 控制块与 Up0 ANSI 日志/Up1 JustFloat 3 通道流/Down0 命令回显、`demo_ptr`/`demo_state`/`demo_flags`/`demo_q15`、`trigger_mock_fault`/`reset_core` 与 `_seed_demo_peripherals()`）与 Windows/Linux `JLinkBackend`（HSS + `ReadMemEx` 缓存 + 线程安全 `rtt_start`/`rtt_stop`/`rtt_list_buffers`/`rtt_read`/`rtt_write` + 断连自动 `rtt_stop` + 重设 SWD 时钟/MMIO 保护/`halt_core`/`resume_core`/`reset_core`/`read_fault_context`） |
| [probes.py](live_debug/probes.py) | 2706 | `#26` 多探针抽象与扩展层：`PROBE_DEFS` / `normalize_probe_id` / `create_probe_backend` / `discover_connected_probes`（融合 `pyocd`、`probe-rs list`、`ST-LINK_gdbserver -q`（带 `-cp` 与 `ST-LINK:<SN>`）与 Linux USB sysfs）；`_PipeTailDrainer` 持续管道排水；`OpenOCDTclClient`（零拷贝接收）+ `OpenOCDBackend`（`_ld_p` 6 字节裸调用、0.11 回退）；`GdbRspClient`（`NoAck`、RLE、`target.xml`）+ `GdbServerBackend` / `ProbeRsBackend` / `STLinkGdbServerBackend`（路由器首位兼健康自动恢复运行）/ `PyOCDBackend` / `MultiProbeRouterBackend` 与 `_CoreDebugMixin` |
| [elfsyms.py](live_debug/elfsyms.py) | 657 | `Symbol`、`TypeNode`、`CodeLocation`、`CodeResolver`、`list_symbols`、`load_dwarf_types`（含 `(cu, die)` 环保护指针、DWARF2–5 Bitfield 与 Enum 提取）、`load_code_resolver`/`resolve_code_addresses`（`SHF_EXECINSTR` + Thumb 位掩码 + DWARF2–5 行号）、`infer_dtype` |
| [fault.py](live_debug/fault.py) | 520 | `#15` Cortex-M HardFault 一键诊断核心：`MOCK_FAULT_SCENARIOS`、`FaultFinding`、`FaultReport`、`analyze_fault_snapshot()`、`format_fault_report()`，解码 `HFSR`/`MMFSR`/`BFSR`/`UFSR`、`MMFAR`/`BFAR` 地址区段与邻近变量匹配、堆叠 `PC`/`LR` 及栈回溯候选地址源码定位 |
| [rtt.py](live_debug/rtt.py) | 845 | `#24` SEGGER RTT 跨探针传输与协议层：`RttBufferDesc`/`RttControlBlock`/`parse_rtt_cb`/`scan_rtt_cb`/`resolve_rtt_symbol_addr`、`JLinkRttTransport`（原生 `JLINK_RTTERMINAL_*`）与 `SwdRttTransport`（跨探针环形队列绕回安全读写 + 写屏屏障顺序提交指针）、`create_rtt_transport`、`AnsiStyleState`/`parse_ansi_segments`（流式 16/256/RGB ANSI SGR 解码）、`RttStreamDecoder`（JustFloat 自动检测通道与半包重同步 + Fixed 定长多类型可选帧头解码） |
| [svd.py](live_debug/svd.py) | 881 | 标准 CMSIS-SVD XML 解析器（`SvdDevice`/`SvdPeripheral`/`SvdRegister`/`SvdField`/`parse_svd_xml`/`load_svd_file`，支持 `derivedFrom`、`<dim>` 数组与簇、3 种位域语法、`readAction` 与枚举解码）、`discover_svd_files` 本机 STM32CubeIDE/Ozone 自动发现（跳过 `<256B` 内核占位符、按最近使用与芯片型号排序）、位域 RMW 编解码及内置 `build_mock_svd_device()` |
| [mesh3mf.py](live_debug/mesh3mf.py) | 423 | 3MF/STL 解析、`O(N)` 顶点聚类抽稀、`.npz` 磁盘缓存 |
| [qt_app.py](live_debug/qt_app.py) | 4405 | `LiveDebugMainWindow` 主控台：动态指针合并读 `_poll_dynamic_vars`、`PollPacer` 闭环追赶/GIL 优化/`>= 1000 Hz` 4 帧批入队、`#15` `复位▾`/`故障诊断`、`#16` SVD/Memory、`#17` CSV 导入/热重载/`.livedebug`、`#18` 时光机、`#24` 工作区 `RTT 终端` 子窗调度及 `_ingest_rtt_stream_frames` 虚拟 `rtt.ch*` 流通道直入波形/FFT/XY/3D/HUD 与 SWD 轮询隔离、`#26` 多探针 `create_probe_backend` 与共用 `_render_dirty_views` 帧率门控 |
| [qt_workspace.py](live_debug/qt_workspace.py) | 1195 | `WorkspaceStage`（`WA_OpaquePaintEvent=True`、主题签名全同步 `backdrop_sig`、无残影 `_SnapPreviewOverlay`/`_TopSnapBar`、`_geom_anim_active`/`_bulk_anim_active` 快照过渡调度）与 `WorkspaceSubWindow`（壳体保持非不透明及分离时即时 `_restack_overlays()` 防止标题栏/边距残影） |
| [qt_wave.py](live_debug/qt_wave.py) | 2733 | `WaveView`、`WaveCanvasWidget`、OpenGL `_GLWaveRenderer`；1–4 联动子图、归一化、A/B 双标尺、时光机紫色 `⏱` 游标/`Alt+左键`拖放与中键菜单启动回放、动画过渡复用与同级 HUD/叠层局部重绘快速复用缓存帧 `_frame_pix`（`_explicit_dirty` + 局部脏区判断避免冗余 OpenGL 读回）、拟合/频谱叠加 |
| [qt_plots.py](live_debug/qt_plots.py) | 1418 | `XYPlotView`（含时光机回放游标高亮与时间戳读数）、`FFTView`、`compute_fft_spectrum`、`extract_significant_peaks`、`compute_fft_auto_range` |
| [qt_pose.py](live_debug/qt_pose.py) | 2173 | `PoseView`、`PoseCanvasWidget`；多进程模型加载、GPU OpenGL/CPU 回退 3D 渲染、轨迹跟踪、时光机历史轨迹切片渲染与鼠标悬停/点击反向定位波形，及平滑透视缓存 |
| [qt_mem_svd.py](live_debug/qt_mem_svd.py) | 1160 | `#16` 工作区组件：`SvdPeripheralView`（SVD 下拉自动发现/最近记录/导入、双行自适应工具栏、外设筛选、MMIO 逐寄存器安全读与 `WO`/`readAction` 跳过、1-bit 翻转/枚举/RMW 写入与差异高亮、跳转内存）与 `MemoryHexView`（双行工具栏、`8/16/32-bit` LE、`128B–4KB` 分页、符号/`*ptr` 跳转、ASCII 列、delta 高亮、双击写回与 `.bin`/`.txt` 导出） |
| [qt_rtt.py](live_debug/qt_rtt.py) | 906 | `#24` 工作区组件：`RttTerminalView`（M3 半透明画布 backdrop、控制块地址自动定位/SRAM 扫描、独立后台轮询线程与 UTF-8 增量解码防中文拆字节乱码、ANSI SGR 彩色日志视窗、关键字实时过滤、上下行历史命令/HEX/CRLF 发送、以及二进制帧流开关及实时 `Hz / KB/s` 速率展示） |
| [qt_hud.py](live_debug/qt_hud.py) | 1197 | `HudWatchOverlay` 悬浮观察胶囊（多级指针/结构体展开、`expanded_names`/`refresh_expanded_children`、缺失符号提示、`retainSizeWhenHidden` 防遮挡行内写入、底栏「导入/导出」入口、右键格式/枚举/3D 绑定/内存跳转、单驱动折叠动画） |
| [qt_dialogs.py](live_debug/qt_dialogs.py) | 3314 | `TargetPopover`（含 `#26` 多探针下拉选择/序列号地址、`扫描` 自动识别探针、`mock_chk` 双向同步、`adaptive_chk` 超限极速自适应开关，以及 `.livedebug` 工程档案、最近工程与 ELF 热重载）、`SymbolPaletteDialog`、`HistoryDialog`、`SettingsDialog`、`CurveFitDialog`、`IntervalSpectrumDialog`、`FaultDiagnosisDialog`、`UpdateDialog` |
| [qt_theme.py](live_debug/qt_theme.py) | 2255 | `build_qss`、M3 `QPalette`、`FrostedMenu`、`RightDrawerController`、`BackdropRefreshWatcher`、全链路 `_FROST_EPOCH`/同窗零递归安全 `_fast_copy_canvas_backdrop`（直接合成非画布子窗及侧栏而不触发 `grab()`）、自动换行防裁切 `show_message_box`、`make_pause_icon`/`make_play_icon`/`make_step_icon`、LRU 底图缓存与 `paint_cached_canvas_frame`、`weakref` 生命周期安全事件过滤 |
| [updater.py](live_debug/updater.py) | 573 | GitHub Release/Commit 更新检测、Git/源码包自动升级、`git` 旧组织地址自动迁移、图标缓存覆盖刷新 `sync_installed_icons()` 与限流降级 |
| [app.py](live_debug/app.py) | 76 | `LiveDebugApp` 兼容导出与 `main()` 入口封装 |
| [filedialog_theme.py](live_debug/filedialog_theme.py) | 289 | 历史 Tk 风格化文件对话框（保留兼容；Qt 端统一使用 `ask_open_file` / `ask_save_file`） |
| [\_\_init\_\_.py](live_debug/__init__.py) / [\_\_main\_\_.py](live_debug/__main__.py) | 19 / 6 | 版本号 `__version__ = "0.2.2"`、内置 `vendor/` 回退路径配置、`python -m live_debug` 入口 |

### 4.2 自动化测试模块（`tests/`）

| 文件 | 行数 | 覆盖范围 |
| :--- | :---: | :--- |
| [test_backend.py](tests/test_backend.py) | 78 | `pack`/`unpack`、Mock 后台读取与变量写入基础校验 |
| [test_csv_import.py](tests/test_csv_import.py) | 204 | 离线 CSV/TSV 导入（`import_watch_csv` 往返向量重组、BOM/`gb18030`、单位与 Unix 时间戳、100 Hz 无时间列、Hex/Enum）及主窗时光机联动与 `_offline` 硬件防护 |
| [test_dwarf.py](tests/test_dwarf.py) | 100 | DWARF 类型解析与结构体成员推导 |
| [test_filedialog.py](tests/test_filedialog.py) | 22 | 历史文件对话框基础校验 |
| [test_mesh3mf.py](tests/test_mesh3mf.py) | 129 | 3MF 解析与顶点聚类抽稀、缓存逻辑 |
| [test_multiprobes.py](tests/test_multiprobes.py) | 1153 | `#26` 多探针识别归一化/脚本映射、OpenOCD Tcl 0.12 批量与 `_ld_p` 6 字节裸过程缓存复用/失效及 0.11 `mdw`/`mdb` 回退、`GdbRspClient`（`NoAck`/RLE/`target.xml`+`xi:include`/`M` 写入/CoreDebug）、`PyOCDBackend`、`ProbeRsBackend`、路由失效转移、子进程管道排水/超时恢复、有界日志/队列防卡死及主窗实时采集与工程恢复 |
| [test_pose.py](tests/test_pose.py) | 84 | 欧拉角/四元数矩阵转换与姿态绑定 |
| [test_project_and_elf_reload.py](tests/test_project_and_elf_reload.py) | 409 | `#17` 真实 GCC DWARF-4 ELF 防抖自动热重载（地址搬迁、结构体成员偏移变化、缺失符号停止读取、恢复重新挂接）与 `.livedebug` 相对路径移植/Profile 切换集成测试 |
| [test_reset_and_hardfault.py](tests/test_reset_and_hardfault.py) | 378 | `#15` 真实 GCC DWARF-4/DWARF-5 ELF 代码行号解析（含 Thumb 位掩码）、J-Link `Reset & Run`/`Reset & Halt`、`read_fault_context` 栈帧展开与健康自动恢复、全异常位解码、STM32 型号后缀归一化及失败释放 USB 句柄回归验证 |
| [test_rtt.py](tests/test_rtt.py) | 350 | `#24` SEGGER RTT 控制块扫描与描述符解析、环形队列跨界绕回读写与满缓冲背压、ANSI SGR 增量解析、JustFloat 自动通道检测/半包重同步与 Fixed 帧头对齐解码、`JLinkRttTransport` 启停与断连清理、`MockBackend` RTT 指令回路及 `RttTerminalView` ↔ 主窗 `rtt.ch*` 虚拟流波形入图与 SWD 轮询隔离集成测试 |
| [test_sampling_engine.py](tests/test_sampling_engine.py) | 612 | 连续地址块合并读 `coalesce_read_regions`、HSS 描述符与 Mock 时钟暂停/恢复语义、`PollPacer` 休眠抖动/USB 1ms 帧惩罚与周期性 GUI 卡顿 (`6.5 ms`) 追赶恢复、Waveform 同级叠层局部曝光零 GL 重绘缓存校验、`JLinkBackend` 连线/复位重设 SWD 时钟、HSS 超限动态旁路切换 SWD 及 `adaptive_poll_pace` 全链路测试 |
| [test_svd_and_mem.py](tests/test_svd_and_mem.py) | 554 | `#16` SVD 解析（`derivedFrom`/`<dim>`/`cluster`/3 种位域/`readAction`）、`discover_svd_files` 发现与匹配优先级、下拉切换与取消回滚、`SvdPeripheralView` MMIO 安全读与 RMW 写回、`MemoryHexView` 多位宽/delta 高亮/单元写回/`.bin`&`.txt` 导出，及主窗集成测试 |
| [test_wave_history_perf.py](tests/test_wave_history_perf.py) | 318 | `WatchItem` 存储/归档/Min-Max 金字塔抽稀、CSV 无损导出与性能基准 |
| [test_symbols_formats_and_anims.py](tests/test_symbols_formats_and_anims.py) | 362 | GCC DWARF-4/2 真实 ELF 指针环/位域/枚举解析、动态指针追踪与防野指针、RMW 位域写入、多进制/Q15 曲线缩放及 `DialogOpenAnimator` |
| [test_time_machine.py](tests/test_time_machine.py) | 250 | `#18` 时光机：向量历史查找、`px/py/pz` 与 `m4` 历史轨迹切片、Wave↔3D 姿态↔XY↔HUD 双向同步、暂停/停止自动弹出与恢复/收起及矢量图标校验 |
| [test_updater_and_windows.py](tests/test_updater_and_windows.py) | 534 | 更新检测、Git/ZIP 升级路径安全、Windows 注册表/盘符 J-Link 查找、`APPDATA`/字体适配、PEP 639 构建配置、图标缓存同步与安装向导 |
| [test_ux_fixes.py](tests/test_ux_fixes.py) | 477 | 全新启动、切换 ELF 清理、窗口序号复用、设置点击「应用」隔离与 12 主题切换实时同步、顶边分屏选框零残影、非画布子窗零递归 `grab()` 与最大化窗口壳体无残影、内联改值不重叠及动效快速通道 |
| [test_qt_app.py](tests/test_qt_app.py) | 2439 | 主窗口全流程 UI 测试：多子图/归一化、桌面工作区、XY/FFT 视图、A/B 标尺、8 模型拟合、区间频谱、自定义桌面背景与停核暂停 |

### 4.3 近期核心 Commit 脉络（从 PySide6 落地至当前）

1. `9f6512d` / `255a9e1`：PySide6 HUD + 3D 姿态初始版本及 README 文档更新
2. `2ea6572` / `89e2647`：P0 组合落地（`#1` 合并读、`#2` HSS、`#3` 亚毫秒 Hz、`#4` NumPy 金字塔、`#5` 无损历史导出）
3. `b6aefbf` / `2339a86` / `016e58e` / `b3589c2`：波形 `QLineF`/GLSL 实例化渲染、消除 GIL 自旋与双重截图、多进程 3D 加载与 `.npz` 缓存
4. `512670b` / `8ed4c4e`：`#6` 1–4 联动多子图分栏 + 单通道 0–1 归一化 + 空画布网格管理
5. `928e71e` / `def447f` / `54d06a1` / `c204d8d`：桌面多窗口工作区、`#10` XY 相图 + FFT 频谱、暗夜微光背景与整体帧率大幅优化
6. `dd4625c`：`#7` 波形 A/B 双标尺区间测量与底部统计栏
7. `89dac4f` / `dff3474` / `3510dcc`：A/B 区间 8 模型拟合、区间 FFT 频谱、多子图下拉防抖与拟合叠加过滤
8. `0e5b941` / `9c8c4a3`：主背景无条纹抖动与缩放接缝修复、桌面背景页、`#15` Halt/Resume 内核暂停
9. `6129138` / `3899003` / `c30b9e9`：自动检查更新、Windows 10/11 适配、图形安装器与 Inno Setup 脚本
10. `4bff7c5` / `c37d651` / `e959890`：全新启动与切换 ELF 隔离、窗口序号复用、设置点击「应用」生效、毛玻璃动态透视同步、弹窗平滑动效、`#11`–`#13` 符号/格式增强、HUD 内联改值不遮挡与动效帧率全链路优化
11. `3387587` / `239a0d4`：完成 **`#18` 波形 ↔ 3D 姿态「时间轴双向同步回放（时光机）」**，随后重塑为暂停/停止自动弹收矢量回放栏、修复顶边选框拖影残留与 12 套主题切换下 HUD 胶囊/设置窗毛玻璃同步问题
12. `c009385` / `549c496`：完成 **`#16` CMSIS-SVD 外设寄存器视图 & 原始 Memory Hex Dump**；随后将 SVD 升级为自动扫描本机 STM32CubeIDE/Ozone `.svd` + 最近记录 + 型号匹配的下拉/导入选择与双行工具栏，并根治非画布子窗引发的同窗 `stage.grab()` 递归重绘及 `WorkspaceSubWindow` `snap_zone="full"` 设置 `WA_OpaquePaintEvent=True` 导致的标题栏/边距残影花屏问题
13. `07d7632` / `2fb598e`：完整交付 **`#17`（CSV 离线导入与全视图时光机回放 + ELF 自动防抖热重载 + 便携 `.livedebug` 多工程配置）**，支持重编译后自动迁移动态观测地址/DWARF 子成员、跨目录相对路径工程分享与 `--project` 启动恢复
14. `0bde58d`：完成 **`#15`（MCU Reset Run/Halt + ARM Cortex-M HardFault 一键诊断与 ELF/DWARF 源码定位）**，并根治关闭主窗缺少 `WA_DeleteOnClose` 时后台采集线程触发 Python GC 跨线程析构 C++ `QWidget` 导致的 `SIGSEGV` 竞态问题
15. `6d02d14`：修复 `TargetPopover` 预置型号与 SEGGER 芯片库命名不匹配问题（`STM32H723VG`/`STM32H743VI`），并在 `JLinkBackend` 增加 STM32 封装后缀自动归一化及连接失败时自动释放 USB 句柄，避免反复报错锁定探针
16. `62a3c98`：完成 **`#26` 多探针扩展（`CMSIS-DAP` / `ST-Link` / `probe-rs` / `OpenOCD` / `pyOCD` / `GDB Server`）**，新增 [probes.py](live_debug/probes.py) 与 `TargetPopover` 探针切换/自动扫描界面，并通过本地真实 TCP OpenOCD/GDB 服务集成验证全链路 Attach 采样、Reset 与 HardFault 诊断
17. `e9bf55e`：修复长期运行 OpenOCD / GDB 子进程因 `stdout` 管道 64 KB 写满触发内核 `pipe_write` 阻塞卡死与 Tcl/GDB 超时脏流级联阻塞问题；同步限制日志块上限 (`1500`)、`250 Hz` 定时器与时间片排空防高刷 UI 假死，并修复错误弹窗换行裁切
18. `9b83458`：优化高频 SWD 轮询与修复跨探针持续「跳拍」——修正 `_poll_loop` 未按 `skip_inc` 推进 `next_t` 引发的 `1+2+3+4` 级联虚增计数，改用 `advance_poll_pacing` 重锚定与 OS 唤醒抖动容错；新增 OpenOCD Jim Tcl 编译过程缓存 `proc _ld_p` 降包耗时；新增「超限自动按探针极速采样」配置 (`adaptive_poll_pace`) 与状态栏实测/目标频率悬停诊断提示
19. `3c99cc6`：修复 `adaptive` 模式在 GUI/OS 瞬间抖动后丢弃相位导致 1000 Hz 实测掉至 ~677 Hz 的问题，改为保留 1 周期追赶窗口；采集期间降低 Python GIL 切换间隔至 `0.5 ms`、`_drain_timer` 调整为 `8 ms` (`125 Hz`) 并跳过 `< 120 us` 易触发 USB/OS 抖动的微睡眠；同步隔离 `test_multiprobes.py` OpenOCD 失败测试避免接触本机在连硬件探针
20. `2f94e27`：将波形 `gate_w` 屏幕重绘上限封顶至 `125 FPS` (`>= 8 ms`)，防止用户误设 `wave_hz = 1000` 触发 333 次/秒 OpenGL FBO 读回占用 ~77% CPU 抢占 SWD 轮询，并在设置及波形参数框补充显示帧率与真实采样率分离说明
21. `d28e83a`：解决设置 `2000 Hz`/`1000 Hz` 反掉速为 `1000 Hz`/`600 Hz` 的问题——新增 `PollPacer` 将跳拍计数时钟与节拍追赶时钟彻底分离（保留 10 周期追赶信用，不再因 `skip_inc` 丢弃相位陷入反复睡眠-失帧循环）并加入 EWMA `sleep_bias` 唤醒过冲自适应抵消；将 `_ld_p` 升级为自包 `catch` 的 6 字节裸调用；`>= 500 Hz` 采集中将波形/3D 界面刷新动态降载至 `~66/31 FPS`，实测 CPU 由 ~80% 降至 ~46%
22. `c813bf6`：进一步优化 2000 Hz 链路瓶颈——将 `PollPacer.compute_sleep_s` 最小休眠门限提高至 `0.85 ms` 以避免在 2000 Hz (`0.5 ms`) USB 突发中误入微休眠打断 `1 ms` USB 流水线；新增 `OpenOCDTclClient.eval_raw` 零拷贝接收快路径与 `_PACK_U32`/`struct.pack` 单次编解码；在 `>= 1000 Hz` 非 Mock 采集中启用 4 帧/`2 ms` 批入队，降 4 倍线程锁唤醒开销
23. `acbd643`：基于实物 `Horco CMSIS-DAP` + `STM32F407IG`（`UserCtl.livedebug`，`SWD×2 @ 4000 kHz`）在真实 `DISPLAY=:1` X11 环境下的 Profiling 验证与根治——(1) 将 `PollPacer` 追赶欠债窗口由 `10 * p`（5 ms）放宽至 `max(15 ms, min(50 ms, 40 * p))` 并限定 `sleep_bias` 上限 `min(2.0 ms, 0.8 * p)`；(2) `WaveCanvasWidget` 新增 `_explicit_dirty` 并在非显式脏置且局部叠层曝光时直接复用缓存 `_frame_pix`，消除 30 Hz `HUD` 触发的 81–85 FPS 冗余 OpenGL 读回；真机 X11 实测稳跑 `2000/1000 Hz`
24. `1ca5c5f`：基于实物 `SEGGER J-Link V9.70`（`SN 29734569`、`USB 12 Mbps` + `STM32F407IG`）定位并根治 J-Link 最高被锁死在 `1000 Hz` 的两大原因与界面 GIL 抢占——(1) 修复 `JLinkBackend.connect()` 调用 `pylink.JLink.connect()` 默认 `speed='auto'` 把用户 `4000/8000/12000 kHz` 覆盖重置为 `2000 kHz`（实测 `863–1007 Hz`）的隐藏 Bug，`connect()` / `reset()` 后立即重设并支持连接态 `set_speed()` 热更新，同时缓存 `JLINKARM_ReadMemEx` 原型与复用 ctypes 读缓冲 (`ctypes.string_at`)；(2) `_poll_loop` 在目标频率高于探针 `hss_caps["max_freq"] * 1.05`（V9.70 为 `1000 Hz`）时自动动态旁路 HSS 切换 SWD 块合并轮询（降频回 `<= max_freq` 自动恢复 HSS）；(3) 非 Mock 轮询期将 Python GIL 切换间隔降至 `0.1 ms`，并在 `>= 1000 Hz` 实机采集中将界面限帧收紧至 `31 FPS` 波 / `22 FPS` 3D 释放 GIL；`12000 kHz` 下真机 `DISPLAY=:1` 实测单变量最高达 `4109–4361 Hz`（`2000 Hz` 稳定）、`UserCtl` 双变量全屏/分屏稳达 `1996–2052 Hz`（`skip=1`）
25. `704fe8f`：修复 Windows 安装卡死与 `BuildBackendWarning`——(1) [pyproject.toml](pyproject.toml) 迁移至 PEP 639 `license = "MIT"` / `license-files = ["LICENSE"]` 并声明 `requires = ["setuptools>=77.0.0", "packaging>=24.2"]`，消除 `setuptools>=77` 隔离构建弃用警告及 `packaging<24.2` 缺依赖报错；(2) [Install-LiveDebug.ps1](installer/Install-LiveDebug.ps1)（保持 UTF-8 BOM）与 [install_wizard.py](install_wizard.py) 改为子进程异步流式日志（避免 WinForms 主线程冻结、控制台 QuickEdit 误触挂起及全量缓冲无输出），新增默认勾选的清华 PyPI 镜像加速与失败自动回退官方源机制、`pip < 22.0` 按需升级与 64 位 Python 校验
26. `294f500`：门面与图标全面升级——(1) 新增 `7C` 极简几何矢量图标（`L` 字样过渡示波脉冲曲线，更新 [assets/icon.svg](assets/icon.svg)、[assets/icon.png](assets/icon.png)、[assets/icon.ico](assets/icon.ico)）；(2) 参考 Cherry Studio 排版重写中英双语 [README.md](README.md) 与 [README_zh.md](README_zh.md)，同步更新 [pyproject.toml](pyproject.toml) 包描述，并将「优先跨领域参考成熟开源项目并先征询意见」沉淀入第 2.1 节协作规则
27. `71f4476`：升级版本号至 `0.2.2` 并完善图标缓存刷新与进程图标绑定——(1) [qt_app.py](live_debug/qt_app.py) 启动设置 Windows `SetCurrentProcessExplicitAppUserModelID("SUT-DTS.LiveDebug")` 与 `QApplication.setWindowIcon`；(2) [updater.py](live_debug/updater.py) 新增 `sync_installed_icons()`，更新后自动覆盖 `~/.local/share/icons/hicolor/` 并刷新 `gtk-update-icon-cache`（Windows 下调用 `SHChangeNotify`/`ie4uinit.exe`）；(3) [install_wizard.py](install_wizard.py) 兼容 OneDrive 重定向桌面路径与自动刷新图标缓存；同步完成 GitHub About 简介与 14 个 Topics 设置
28. `47f048c`：ST-Link 全链路优化与三探针标准化真机基准测试——(1) 修复 [probes.py](live_debug/probes.py) `_parse_host_port` 将 6 位以上纯数字 USB 序列号误判为 `127.0.0.1:65535` 端口的 Bug；(2) 修复 `ST-LINK_gdbserver -q` 漏传 `-cp` 与未匹配 `ST-LINK:<SN>` 导致 ST-Link 克隆版序列号在 sysfs 退化成 `'w'` 的问题；(3) 将 `STLinkGdbServerBackend` 调至 `stlink` 路由首位（1ch `2498 -> 3554 Hz` +42%、连接 `0.56s -> 0.11s`、4ch `2000 Hz` 零跳拍），并修复 `ST-LINK_gdbserver` `Attach`/`monitor reset` 默认停核问题（健康目标自动 `resume_core()`、Fault 现场保留停机）；(4) 完成 `Horco CMSIS-DAP`、`ST-Link V2`、`SEGGER J-Link V9.70` 三探针标准化实测并将基准表写入双语 README 与交接文档
29. 本次迭代：完成 **`#24` SEGGER RTT 全探针双向日志与高速二进制帧流**——(1) 新增 [rtt.py](live_debug/rtt.py) 实现双栈 RTT 传输：`JLinkRttTransport`（原生 `JLINK_RTTERMINAL_*`）与通用 `SwdRttTransport`（通过任意探针 `read/write` 直接扫描/解析 `_SEGGER_RTT` 控制块与绕回环形指针，兼顾 `ST-Link` / `CMSIS-DAP` / `OpenOCD` / `pyOCD` / `probe-rs` / `MockBackend`）；(2) 内置增量 ANSI SGR 16/256/RGB 解析与 **JustFloat**（含动态通道检测与半包重同步）/ **Fixed** 定长二进制解码；(3) [backend.py](live_debug/backend.py) 扩充 `JLinkBackend` 线程安全 `rtt_*` 生命周期方法与断连自动停止，以及 `MockBackend` 完整模拟 `_SEGGER_RTT` 上下行/波形流；(4) 新增 [qt_rtt.py](live_debug/qt_rtt.py) `RttTerminalView` 并在 [qt_app.py](live_debug/qt_app.py) 接入工作区 `+ -> RTT 终端` 与 `rtt.ch*` 虚拟流通道（直入波形/FFT/XY/3D/HUD 且豁免 SWD RAM 轮询）；(5) 新增 [test_rtt.py](tests/test_rtt.py)（8 项全通过，全库 130 项回归通过）

---

## 5. 关键技术决策与已解决的重要坑位

### 5.1 渲染、图像与合成体系
1. **无条纹背景合成（Band-Free Backdrop）**：
   - 原 `QRadialGradient` 8-bit 渲染在深色暗夜背景上会出现明显同心圆色阶条纹。
   - 改为在 `paint_desktop_backdrop` / `paint_canvas_backdrop` 中采用 **向量化 `float32` 光晕计算 + 交错梯度噪声（Interleaved Gradient Noise, IGN）抖动** 后量化，彻底消除色阶环；
   - 背景图与透明度/暗角蒙版分离缓存（`invalidate_backdrop_caches` / `_BG_IMG_CACHE`），拖动滑块时无需重复执行耗时的图片高斯模糊与重采样。
2. **子窗画布半透明合成（`bg_win_opacity < 100`）**：
   - 子窗画布半透明时，必须关闭 `WA_OpaquePaintEvent`，将离屏帧缓存 `_frame_pix` 以 `Qt.transparent` 填充，并在 `paint_canvas_backdrop` 中使用 `QPainter.CompositionMode_Source` 清透底色，否则残影会逐帧叠加；
   - `WorkspaceStage` 对非矩形圆角子窗使用 **区域差集环形投影**（仅在窗口外围绘制阴影而不渗入半透明画布内部）；
   - `HudWatchOverlay` 作为工作区悬浮胶囊，参考背景已修正为指向父级 `WorkspaceStage`，避免与底层子窗透明冲突。
3. **高帧率保障要点**：
   - 波形绘制在 CPU 端采用 `QLineF` 批量提交，GPU 端通过 `_GLWaveRenderer` 使用 4x MSAA 与 GLSL 实例化渲染；
   - `WatchItem` 存储分层为 **高精度最近环形缓冲 + 历史归档段 + 多级 Min/Max 金字塔**，绘图与 A/B 截取均为 `O(log N)`；
   - 3D 网格通过多进程预处理与 `.npz` 缓存落盘，彻底避免大 3MF/STL 解析阻塞主 UI 线程。

### 5.2 Qt / PySide6 / Shiboken 坑位记录（后续修改务必注意）
1. **`QMenu.addAction` Lambda 默认参数陷阱（`dff3474`）**：
   - Qt 的 `QAction.triggered(bool checked = False)` 会向 Python lambda 传入第 1 个位置参数 `bool`。
   - **规范**：所有菜单动作 lambda 若需绑定循环变量或默认参数，必须显式保留首位布尔占位（如 `lambda _chk=False, key=k: ...`），否则 `checked` 会覆盖第一个默认参数导致点击毫无反应（此前高斯拟合菜单无响应即由此引发）。
2. **高频定时刷新冲毁下拉弹窗（`3510dcc`）**：
   - `_on_cursor_stats` 以约 15 Hz 周期性执行，若直接调用 `var_cb.clear()` 重建选项，会在用户展开下拉菜单或切换通道的瞬间强行关闭弹出列表并重置索引。
   - **规范**：使用 `_ChannelComboBox`、`view().isVisible()` 检测弹窗展开状态、`_sync_combo_items` 原地同步，并通过 `_last_ab_key` / `_last_ab_vars` 做变更差分门控；多子图叠加拟合线也按当前子图通道列表 `ov_name in sp_items` 过滤显示。
3. **QSS 无选择器通配覆盖子控件（`0e5b941`）**：
   - 在容器上写裸 `setStyleSheet("background: transparent;")` 会无差别继承并破坏内部的 `QPushButton#primary` 等控件样式；必须严格使用对象选择器限定作用域（例如 `QWidget#settingsTab { background: transparent; }`）。
4. **测试补丁虚函数分派（`FrostedMenu.exec`）**：
   - 由于 Shiboken 对 C++ 虚函数的分派机制，测试中不要去 monkeypatch 基类 `QMenu.exec`，而应直接 patch `FrostedMenu.exec`。
5. **PySide6 多线程与 C++ `QWidget` 关闭生命周期（必守）**：
   - 顶层 `LiveDebugMainWindow` 必须启用 `Qt.WA_DeleteOnClose` 并在 `closeEvent()` 中停表、关闭附属弹窗与菜单、终止后台线程；否则带有循环引用的未删主窗可能在后续窗口/测试开启 `_poll_loop` 后台线程触发 Python 周期性 GC 时，从非 GUI 线程调用 C++ `~QWidget()`，与主线程 Qt `PolishRequest`/事件分发竞态诱发 `SIGSEGV`。
   - 所有依赖 Qt 控件存活的延迟 `QTimer.singleShot`（例如状态/按钮恢复、异步 `update()`/`reposition()`）必须传入 `QObject` 接收者上下文或使用 `weakref` / 父子 `QTimer`，且事件过滤器（`_ComboGlassFilter`、`BackdropRefreshWatcher`、`DialogOpenAnimator`）统一使用 `weakref`，防止 `WA_DeleteOnClose` 提前析构后触发 `Internal C++ object already deleted` 或 `destroyed` lambda 循环引用。

### 5.3 数学拟合与频谱分析精度
1. **A/B 区间 8 模型时间函数拟合（`core.py` `fit_interval_curve`）**：
   - 统一以相对区间起点时间 `Δt = t - t_A` 建模，支持 `linear`、`poly`、`sine`、`damped_sine`、`exp`、`log`、`power`、`gaussian` 共 8 类模型；
   - 针对 `sine` / `damped_sine` / `gaussian` / `exp` / `power` 等对初值敏感的非线性模型，引入**基于线性最小二乘或 FFT 主频的多种子预条件初始化 + 有界 `scipy.optimize.curve_fit`**，并在 `CurveFitDialog` 中做了参数调节防抖自动拟合。
2. **A/B 区间频谱分析（`qt_dialogs.py` `IntervalSpectrumDialog`）**：
   - 严格切片 `[t_a, t_b]` 区间内真实采样时间与数值执行去直流、加窗与高零填充 FFT，仅针对当下选中窗口片段识别显著频率峰值，不混入区间外历史波形。

### 5.4 采集生命周期与 MCU 内核级暂停语义（`0e5b941`）
- **停止（`■ 停止`）**：停止采集循环并冻结当前画面与统计数据，**保持探针/Mock 连接不断开**，方便随时查看历史或准备下一次重测。
- **运行（`▶ 运行`）**：运行前先清零各视图旧曲线/历史缓存与时钟基准，再立即开始全新一轮采集。
- **断开（`断开`）**：若 MCU 当前处于 Halt 停核状态则先自动恢复运行（`resume_core()`），随后关闭探针连接并清空绘图界面。
- **暂停（`Space` / 暂停按钮）—— 真内核级停机**：
  - `JLinkBackend` 调用 `jlink.halt()` 真正挂起单片机内核，记录当前 `R15 PC`；恢复时调用 `jlink.restart()`；
  - `MockBackend` 冻结内部仿真时钟；
  - 恢复采集时，以 `_t0 = now - _last_sample_t` 重新锚定时间基准，使得时间轴在暂停期间**零断层、零跳变**无缝衔接。

### 5.5 指针追踪、位域 RMW、Q-format 缩放与动效坑位
1. **多级指针防环与动态地址安全**：
   - `elfsyms._parse_type` 采用 `(cu.cu_offset, die.offset)` 预注册环保护，使 `struct Node *next;` 自引用结构体零死循环；
   - 运行期 `_poll_dynamic_vars` 先从本帧静态变量读取结果预填充 `ptr_cache`，再通过 `is_valid_pointer_addr` 过滤 `NULL` 及外设 MMIO 地址（`>= 0x40000000`），仅合并有效目标 RAM 读块；指针为 `NULL` 时不向 `_y_buf` 写入假 `0.0` 或 `NaN`，避免污染极值与 FFT；存在动态指针监视时自动暂停 HSS 并回退 SWD，全部移除后自动恢复 HSS。
2. **Q-format 波形无损重缩放与位域安全写回**：
   - `WatchItem._v_buf` 始终保留原始解码整数，`WatchItem.set_display_format()` 按幂比重算 `_y_buf`/`_arch`/`_pend`/`_mip_*`，因此在 `Dec`/`Hex`/`Bin`/`Q15`/`Q24`/`Q31` 之间反复切换零浮点累计漂移；
   - `apply_bitfield_write()` 严格执行读-改-写，保证写入某位域时不破坏同字内其它控制位或相邻标志（且修复了 `MockBackend.write` 按包含段偏移写入结构体内部成员的问题）。
3. **动效流畅度与内联编辑坑位注意**：
   - `DialogOpenAnimator` 需跳过 Qt `offscreen` 平台的 `setWindowOpacity` 调用（避免无头插件告警刷屏），并在 `eventFilter` 与 `_stop_and_restore` 通过 `getattr(self, "_w", None)` 防护 C++/Python 析构竞态。
   - **动画不得重算全尺寸 NumPy 底图或每帧重建子画布 FBO**：`paint_cached_canvas_frame` 与 `_geom_anim_active`/`_bulk_anim_active` 让子窗口几何动画和日志抽屉滑动期间仅拉伸现有 `_frame_pix`，动画结束 `on_done` 再触发 `update()` 落回全分辨率；`RightDrawerController` 和 `HudWatchOverlay.toggle_collapse` 在折叠/展开期间复用预模糊玻璃贴图并抑制 QSS 样式表每帧重解析。
   - **行内编辑与 `QHBoxLayout` 占位**：`WatchRowWidget.val_lbl` 已启用 `setRetainSizeWhenHidden(True)`，否则隐藏 `val_lbl` 会使前置的 `波1` 标签右移撞进编辑框；输入框需配置主题不透明 `entry_bg` 底色并从变量名/标签右侧起始、悬停图标左侧结束。
   - **配置持久化注意点**：老窗口进程退出时会在 `closeEvent` 写回内存中的 `cfg`，修改源码或外部重置 `config.json`（如 `"animations": true`）前需确保旧 GUI 实例已关闭。
4. **时光机双向同步、顶边选框零残影与主题实时同步注意**：
   - 后台采集运行期间进入时光机后，`_drain_queue` 仅继续写入 `WatchItem` 与波形缓冲而不直接覆盖正在回放的 HUD/3D 状态；暂停/停止时如有记录即自动显示回放栏，恢复/运行或点击「收起」则退出回放并收起工具栏；多窗口联动回放建议并排平铺（若被上层大窗口完全遮挡导致 `visibleRegion()` 为空，Qt 会跳过被完全遮挡画布的 `paintEvent`）。
   - `_SnapPreviewOverlay` 与 `_TopSnapBar` 均限制在 `WorkspaceStage` 可见坐标内并主动失效旧矩形脏区，且预览层置于拖动子窗口下方（`stackUnder(sub)`），避免 X11 分数缩放下触发顶边选框产生拖影。
   - `repolish_widget_tree` 中必须显式调用 `QWidget.update(w)` 而非 `w.update()`（因为 `QComboBox` 下拉使用的 `QListView` / `QAbstractItemView` 将 `update()` 重载为接收 `QModelIndex`）。

5. **CMSIS-SVD 外设 MMIO 安全防护与 Memory Hex 联动注意**：
   - `SvdPeripheralView.refresh_registers()` 逐寄存器独立按 exact 宽度调用 `_read_mem(reg.addr, reg.size_bytes)`，绝不跨越外设地址空洞合并读块，并默认跳过 `WO`/`WO1` 只写及带有 SVD `readAction`（如 `USART1->DR` 读清零/出队 FIFO）的寄存器，避免自动轮询破坏硬件状态；开启「含读副作用」或右键「单次读取」方可执行明确单读。
   - `LiveDebugMainWindow._resolve_ptr_safe()` 同时区分已解引用动态成员（`var.is_dynamic_ptr`，走 `resolve_pointer_var_addr`）与顶层指针变量本身（`var.is_ptr`，读取 4B 指针槽位并经 `is_valid_pointer_addr` 校验），从而在 `MemoryHexView` 下拉与 HUD 右键「在内存监视中查看」中准确跳转至 `*demo_ptr` 指向的 RAM 结构体地址（`0x2000_03C0`），并提供「查看指针自身地址」直达 `0x2000_0800`。
   - `MockBackend.write()` 已支持跨现有稀疏块边界的区间写回；`LiveDebugMainWindow._stop_session()` 与 `_apply_workspace_preset()` 切换/断开时显式调用开放中 `SvdPeripheralView` / `MemoryHexView` 的 `cleanup()` 并关闭 `auto_chk`，杜绝残留轮询定时器。
   - **渲染稳定性坑位（必守）**：
     - `WorkspaceSubWindow` 外壳 (`QFrame#workspaceSubWin`) 包含透明标题栏与外圈握持边距，**绝不能在 `snap_zone="full"` 时设置 `Qt.WA_OpaquePaintEvent = True`**（保持 `False` 并将不透明优化限定在 `WorkspaceStage` 与实际全画满 `paintEvent` 的子画布控件内），否则覆盖其上的 `_TopSnapBar`、`_SnapPreviewOverlay` 或浮动子窗移走/隐藏时 Qt 不会擦除标题栏/边距像素，会直接在最大化子窗上残留鬼影或出现 `win.grab()` 随机花屏；同时 `detach_from_snap()` 须立即调用 `_restack_overlays()` 唤醒下方被遮挡窗口的 `updatesEnabled`。
     - 同一顶层窗体内部件的 `paint_frosted_glass()`（如 `HudWatchOverlay`）**严禁**调用 `backdrop.grab()`（否则会触发 `QWidget::repaint: Recursive repaint detected`）；`_fast_copy_canvas_backdrop()` 对无 `.canvas` 的子窗（`SvdPeripheralView`/`MemoryHexView`）及展开抽屉统一按主题底色块合成模糊底图，完全消除同窗 `grab()` 回退，且 `Qt.WA_OpaquePaintEvent` 必须在 `__init__`/`apply_theme()` 中设置而不得在 `paintEvent()` 内修改。

### 5.6 高频采样节拍、多探针通讯与并发渲染坑位（`9b83458`–`1ca5c5f`）
1. **双时钟节拍与 USB 最小休眠门限（[core.py](live_debug/core.py) `PollPacer`）**：
   - 跳拍计数时钟 `_stat_dl` 与节拍追赶时钟 `_pace_dl` 必须保持分离；`max_debt = max(0.015, min(0.050, 40 * p))` 可跨过 X11/OpenGL 偶发 `> 5 ms` 卡顿而不清空追赶相位；
   - `compute_sleep_s` 保持 `0.85 ms` 最小休眠门限，避免在 `2000 Hz`（`0.5 ms`）轮询中触发操作系统短休眠并打断 `1 ms` USB 流水线；`record_sleep` 对超过 `min(2.0 ms, 0.8 * p)` 的极值做限幅避免污染 `sleep_bias`。
2. **`JLinkBackend` 时钟重置与 HSS 上限旁路（[backend.py](live_debug/backend.py) / [qt_app.py](live_debug/qt_app.py)）**：
   - `pylink.JLink.connect()` 缺省 `speed='auto'` 会把此前设定的 `speed_khz` 覆盖重置回 `2000 kHz`，因此**必须在 `connect()` 与 `reset()` 之后重新调用 `_apply_speed_unlocked()`**；
   - 对类似 J-Link V9.70（`hss_caps["max_freq"] == 1000`）的低频 HSS 探针，当 `target_hz > max_freq * 1.05` 时不可启用 HSS，须动态停用 HSS 切换直接 SWD 块合并轮询（调回低频可自动恢复 HSS）；
   - `_ensure_read_protos_and_buf` 设置 `argtypes`/`restype` 时需保留 `AttributeError`/`TypeError` 异常保护，兼容单元测试里的 `ctypes.CDLL` Python 子类桩对象。
3. **OpenGL 读回与 Python GIL 并发限流（[qt_wave.py](live_debug/qt_wave.py) / [qt_app.py](live_debug/qt_app.py)）**：
   - `WaveCanvasWidget.paintEvent` 通过 `_explicit_dirty` 与 `_event.rect() != self.rect()` 区分同级 HUD 局部曝光与完整 `grab()` / 显式 `update()`，既防止 `30 Hz` HUD 刷出 `80+ FPS` 冗余 OpenGL 读回，又不破坏离屏属性修改后的 `canvas.grab()` 单测；
   - 高频非 Mock 轮询期间 `_poll_loop` 将 `sys.setswitchinterval(0.0001)` 放行多线程并发并在退出时恢复原值；`_drain_queue` 在 `>= 1000 Hz` 实机采集中将波形/3D 上限收紧至约 `31 FPS` / `22 FPS` 释放主线程 GIL。

---

## 6. 当前验证状态

自动化全量测试命令：

```bash
QT_QPA_PLATFORM=offscreen /home/oxide/anaconda3/bin/python3 -m unittest discover -s tests -v
```
- 最近一次实测已确认全部 **130 项** 自动化测试通过（`Ran 130 tests in 99.124s`，0 失败，0 跳过；另在高强度 GC 阈值 `gc.set_threshold(150, 3, 3)` 下加跑过 26 项关键并发/生命周期集成测试）；另在 `DISPLAY=:1` 实窗桌面完成 Reset Run/Halt 与 HardFault 一键诊断弹窗验证，以及**三款真实硬件探针在 `STM32F407IG` 上的标准化基准测试**（`1 / 4 / 16 / 64` 通道连续/分散、`1000 / 2000 Hz` 闭环及 `HSS`，全程 `err=0`）：
  - **`Horco CMSIS-DAP`**（`OpenOCDBackend`，`4 MHz / 8 MHz`）：`1ch` 最高 **`3,358.7 / 4,717.8 Hz`**（RTT p50 `0.28 / 0.20 ms`）；`4ch 合并` **`2,137.7 / 3,555.9 Hz`**；`16ch 合并` **`982.5 / 1,466.8 Hz`**；`64ch 合并` **`309.2 / 511.3 Hz`**（`127.8 KiB/s`）；`4ch/16ch 分散`（8 MHz）`1,259.5 / 332.8 Hz`；8 MHz 下 `1000/2000 Hz`（1ch & 4ch）均 `skips=0`；
  - **`ST-Link V2`**（`4 MHz`）：优化后路由首选 `STLinkGdbServerBackend`（连接 `0.11 s`），`1ch` **`3,554.3 Hz`**（RTT p50 `0.26 ms`，对比 OpenOCD `2,498.4 Hz` 提升 +42%）、`4ch 合并` **`2,818.6 Hz`**、`16ch 合并` **`1,506.4 Hz`**、`64ch 合并` **`553.7 Hz`**（`138.4 KiB/s`）、`4ch/16ch 分散` `897.8 / 223.1 Hz`、`1000/2000 Hz`（1ch & 4ch）均 `skips=0`；实测验证 GDB 流水线发送 `m` 包会导致 `ST-LINK_gdbserver` 跌至 `24.2 Hz`，已确认必须保持顺序 `NoAck` 收发；
  - **`SEGGER J-Link V9.70`**（`SN 29734569`，`4 MHz / 12 MHz`）：`1ch` **`4,281.3 / 5,369.4 Hz`**（RTT p50 `0.22 / 0.17 ms`）、`4ch 合并` **`3,568.3 / 4,485.6 Hz`**、`16ch 合并` **`1,822.8 / 2,549.4 Hz`**、`64ch 合并` **`677.2 / 1,016.9 Hz`**（`254.2 KiB/s`）、`4ch/16ch 分散`（12 MHz）`1,369.4 / 342.7 Hz`、`1000/2000 Hz`（1ch & 4ch）均 `skips=0`、`HSS @ 1000 Hz` 实测 `995.1–996.4 Hz`（`glitch=0`）；此前在 `DISPLAY=:1` 实窗 `UserCtl`（波形+3D双窗）亦稳跑 `2000 Hz`（`1996 Hz`, `skip=1`）。

**尚未在真实硬件 / 打包环境执行的验证项**：
1. **其余真机链路与 RTT/在线写入联调**：挂载真实含 `SEGGER_RTT.c` 固件板卡的 `J-Link` / `ST-Link` / `CMSIS-DAP` 上下行 RTT 与高刷 `JustFloat` 实测、`probe-rs` / `pyOCD` 高刷采样、J-Link/OpenOCD 的 `#15` 真机 HardFault 现场读取、真机 `.svd` 外设寄存器读写以及多级指针/位域在线写回表现。
2. **跨平台打包验证**：`make app`（PyInstaller）与 `packaging/windows_installer.iss`（Inno Setup）成品在实体 Windows / Linux 桌面环境的安装、自更新与运行时验证。

---

## 7. 剩余待办事项（按推荐优先级排序）

### 近期最高优先级（紧接当前进度）
1. **真机 RTT 固件与其余探针/写入回归验证**：在烧录 `SEGGER_RTT.c` 的实体板卡上验证 J-Link 原生与 ST-Link/CMSIS-DAP 通用 SWD RTT 上下行与高刷帧流吞吐，并补齐 `probe-rs` / `pyOCD` 高刷采集、J-Link/OpenOCD/ST-Link 的 `#11`–`#13`、`#15` 与 `#16` SVD 外设寄存器真机稳定性回归。

### 中期高价值 P1 功能补齐（建议顺序）
2. **`#8` 示波器 Trigger 触发与 Pre-Trigger 预触发冻结**：利用现有 `WatchItem` 环形缓冲能力，在采集引擎后置触发判断状态机（上升沿/下降沿/阈值/简单表达式），触发后采集完后窗长度即自动冻结并定位到触发零点。
3. **`#9` 虚拟数学通道（Math Channels）**：基于安全 AST 表达式求值支持多变量运算、滤波与微积分，并直接参与波形绘制、XY 相图、FFT 与 A/B 统计拟合。
4. **`#14` 安全调参面板**：提供步进微调、硬限幅上下限防飞车与一键回滚。

### 长期壁垒 P2 & 架构扩展 P3
5. **P2 波形+3D 独家协同功能**：
   - `#19` URDF 多连杆关节树、`#20` 3D 目标幽灵对照体 + 物理矢量动态箭头
   - `#21` 阶跃响应自动评测与幽灵对比曲线
   - `#22` 异常黑匣子 + Fault 写保护停机 + 一键诊断报告
   - `#23` DWARF 源码行直达 + 本地只读 AI/MCP 调试桥接
6. **P3 多协议后端与内核重构**：
   - `#25` SWO/ITM Trace、`#27` XRDAP、`#28` 串口/CAN/TCP/UDP 流式协议、`#29` 固件录制器、`#30` Rust 核心下沉。（`#24` SEGGER RTT、`#26` 多探针扩展已完成）
