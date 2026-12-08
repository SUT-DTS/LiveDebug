<div align="center">

<img src="assets/icon.png" alt="LiveDebug Logo" width="88" />

# LiveDebug

**免改固件的多探针（J-Link / ST-Link / CMSIS-DAP / probe-rs / OpenOCD）实时变量调试、示波器波形与 GPU 加速 3D 姿态可视化桌面工具**

[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![PySide6](https://img.shields.io/badge/UI-PySide6%20M3%20Glass-41CD52?logo=qt&logoColor=white)](pyproject.toml)
[![OpenGL](https://img.shields.io/badge/3D-OpenGL%203.3%20MSAA-5586A4)](live_debug/qt_pose.py)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

</div>

---

**LiveDebug**（包名 `live-debug`）是一款仿 Ozone 工作流的独立桌面调试工具：无需在嵌入式固件里写串口打印或额外插桩代码，直接解析编译产物 `.elf` / `.axf` 的符号与 DWARF 调试信息，通过 SEGGER J-Link（SWD）实时读写芯片 RAM，将控制参数、传感器波形与三维姿态/模型同屏呈现。无真机硬件时，内置 `MockBackend` 可直接离线体验全部波形与 3D 功能。

---

## 界面预览

### 1. 实时波形示波器 & 悬浮毛玻璃变量胶囊
> 支持多级结构体展开、子单元独立开启波形观测、悬停十字取数与**中键固定时间标尺**（顶部显示时间戳，交点旁显示对应曲线颜色的防重叠数值），悬浮变量胶囊可自由拖拽换位。

![Waveform and HUD Showcase](media/showcase_wave.png)

### 2. GPU 加速 3D 姿态 & 导入模型可视化
> 支持正方体、球体与 `.3mf` / `.stl` 三维模型（OpenGL 3.3 Core + 4× MSAA 离屏 FBO 渲染），最多 10 个独立物体与运动轨迹、视角/朝向跟随，以及暂停瞬间多角度冻结查看。

![3D Pose Showcase](media/showcase_pose.png)

### 3. Material Design 3 渐变毛玻璃 & 12 套精选主题
> 内置 12 套深/浅色调主题（含深邃暮蓝、赛博霓虹、水鸭青润、暖纸阅读等），侧栏抽屉、悬浮胶囊、弹出下拉框与设置面板均为动态二次模糊毛玻璃。

![Settings and Theme Showcase](media/showcase_settings.png)

---

## 核心特性

### 1. 无侵入 ELF / DWARF 变量调试与悬浮胶囊
- **符号与多级类型展开**：通过 `pyelftools` 读取 `.elf` / `.axf` 的 `.symtab` 与 DWARF 调试信息，`Ctrl+K` 模糊检索符号并支持无限级展开结构体、联合体、数组，以及 **多级指针动态追踪**（`p->member`、`*p`、`**pp`、`pBuf[i]` 等，自动防循环引用与 `NULL`/外设野指针安全保护，每周期动态合并 SWD 读块）、**位域（Bitfield）按位解码**（兼容 DWARF2–5 位偏移）与 **枚举名（Enum）自动解码**（如 `STATE_RUN (2)`）；也支持手动输入 `0x20000000` 十六进制地址 + 类型 + 数量直接观测。
- **多进制与 Q-format 显示缩放**：右键变量即可切换 `自动 / 十进制 / 十六进制 / 二进制 / ASCII 文本 / Q15 / Q24 / Q31` 显示格式，悬停胶囊、历史数据表与 `Q-format` 波形纵轴实时联动缩放到位（内置 `demo_ptr`、`demo_state`、`demo_flags`、`demo_q15` 离线示例可供无硬件直接体验）。
- **子单元独立观测与绑定**：展开结构体或指针后，点击成员右侧观测按钮即可将该子单元单独绘制到波形窗口；右键任意成员可直接绑定至 3D 物体位置或姿态通道。
- **在线安全改写 RAM**：在变量胶囊中双击数值列即可原地输入新值（支持十进制、`0x` 十六进制、`0b` 二进制、`ASCII`、枚举名、定点数小数及空格/逗号分隔向量），位域字段自动执行 Read-Modify-Write 安全写回不误伤相邻控制位，动态指针字段自动按运行时实际地址写回。
- **拖拽换位与整理**：按住变量胶囊顶部抓手可在画布内任意拖动换位（自动记住位置，双击标题栏恢复左上角）；多个根变量支持按住行上下拖动调整顺序。

### 2. 高帧率实时波形示波器
- **渲染样式与百万点不卡顿**：支持 `阶跃 / 折线 / 散点` 三种绘制模式；采用连续 NumPy 时序存储 + 64 样本 L1 金字塔与 `O(log N)` 二分切窗 + 向量化像素极值包络，大窗口或长时海量历史点下拖动/缩放依然满帧流畅且不丢毛刺尖峰。
- **高频硬件直采与块合并加速**：采样周期支持 `0.10–5000 ms`（最高 `10 kHz` 调度，周期/Hz 双向联动），默认优先自动开启 **SEGGER J-Link HSS 硬件高速采样**（探针定时采集+硬件微秒时间戳），不支持时无缝回退为 **连续地址块合并 + 32 位对齐 SWD 轮询**，并在状态栏实时反馈实测采样率与跳拍提示；波形刷新上限支持 `1–1000 Hz`（默认 `200 Hz`）。
- **中键时间标记点**：鼠标**中键**点击波形任意位置即可落下一条固定时间竖线（跟随数据滚动锁定在同一时刻 `t`），顶部居中显示时间标签，竖线与各可见曲线交点旁显示自适应高精度数值标签；再次中键点击标记线附近或右键菜单可删除/清空标记。
- **无损历史表与灵活导入导出**：历史数据表支持查看**原始真实采样时刻**或**按真实采集率等间隔重采样**，保留 64 位整数及微秒级时间戳；CSV 默认无损导出全部真实样本，也可在设置中切换 Ozone 等间隔格式。支持无需硬件连接即可通过悬浮胶囊底栏 `导入`、历史弹窗 `导入 CSV` 或顶栏 `+ -> 导入 CSV 数据回放…` 导入外部 `.csv` / `.tsv` 日志（兼容 `,`/`;`/`\t` 分隔符、UTF-8/`gb18030` 编码、`s`/`ms`/`us`/Unix 时间戳归一或 `100 Hz` 时基合成、十六进制/二进制/枚举与 `name[0..N-1]` 向量自动重组），导入后自动进入离线时光机联动回放波形、3D 姿态、XY 相图、FFT 与 HUD 数值。
- **可选长时归档压缩**：默认连续内存全样本无损保存；超长时采集可在设置中开启「归档压缩」，近期样本保持原始精度、更早样本自动合并为 min/max/末值桶以控制内存上限。

### 3. GPU 加速 3D 姿态与模型联动
- **3D 几何与模型导入**：支持 `正方体`、`球`、`无` 与本地 `文件`（`.3mf` / `.stl`），自动解析 3MF `basematerials` 材质色及 Bambu/Orca 切片器挤出头分色，并支持顶点抽稀（500–30000 面）与归一化缩放。
- **OpenGL 离屏加速**：模型通过 OpenGL 3.3 Core + 4× MSAA 离屏 FBO 光栅化并配合画面帧缓冲复用，实心与边框模式下均可保持高帧率（当运行环境不支持 OpenGL 时自动平滑回退至优化 CPU 路径）。
- **6 种姿态源 & 多物体**：最多同时配置 **10 个 3D 物体**，每个物体独立设置位置 X/Y/Z、尺寸、着色、轨迹时长（`0.1–60 s`）与轨迹颜色；支持 `四元数 (wxyz)`、`四元数 (W·X·Y·Z)`、`欧拉角 (RYP)`、`欧拉角 (R·Y·P)`、`旋转矩阵 (3×3)`、`齐次矩阵 (4×4)`。
- **视角跟随与暂停检查**：可选将相机视角中心跟随任意物体并勾选 `跟随朝向`（世界主坐标轴保持静止参考）；点击 `暂停` 或按 `Space` 即可冻结 3D 姿态读数与轨迹，仍可自由旋转/平移/缩放视角观察冻结瞬间。
- **波形 ↔ 3D 时光机双向同步回放**：点击 `暂停` 或 `■ 停止` 采集时，若已有历史样本将**自动弹出**底部时间轴回放栏（也可在波形右键菜单或 `Alt+左键` 拖放触发），支持 `0.25×`–`5×` 倍速播放、顶栏矢量风格步进/播放控制与进度滑块定位，并同步驱动 3D 物体姿态、XY 相图游标与 HUD 变量历史值；点击或按 `Alt+左键` 拖拽 3D 空间历史轨迹上的任意点即可**反向自动滚屏定位波形与所有视图至该精准时刻**；点击 `▶ 恢复` / `▶ 运行` 或回放栏右侧 `收起` 键即恢复实时视图并自动收起回放栏。

### 4. CMSIS-SVD 外设寄存器、内存监视与 MCU 复位 / HardFault 诊断
- **CMSIS-SVD 外设寄存器检查与安全写回**：顶部工作栏点击 `+ -> 外设寄存器 (SVD)` 即可通过**下拉框**一键切换内置「示例 SVD」、**自动发现的本机芯片 `.svd`**（自动扫描已安装的 STM32CubeIDE 与 SEGGER Ozone 外设目录并按目标芯片型号置顶匹配 + 记忆最近导入文件），也可直接从下拉末尾或点击「导入…」浏览外部 `.svd` / `.xml`（支持 `derivedFrom`、`<dim>` 寄存器与 `<cluster>` 数组、3 种位域语法及枚举解码）。自动轮询逐寄存器独立读取，默认**安全跳过只写 (`WO`) 与带有 `readAction` 读副作用的寄存器**（如 `USART1->DR` 弹出硬件 FIFO，需明确开启或右键「单次读取」才读）；支持外设/寄存器/位域模糊筛选、相对复位值差异标识、刷新变动 delta 高亮、双击 1-bit 位域快速翻转、枚举下拉及严格 Read-Modify-Write 安全写回，并支持一键跳转至「内存监视」对应 MMIO 地址。
- **原始 Memory Hex Dump 监视**：点击 `+ -> 内存监视 (Hex)` 或直接在悬浮变量胶囊右键任意标量/结构体/指针（`在内存监视中查看`，自动追踪解引用 `*demo_ptr` 指向的内存目标）打开内存监视窗；支持地址输入与符号/指针下拉快速定位、`8-bit / 16-bit / 32-bit` 小端位宽切换、`128 B–4 KB` 翻页、ASCII 对照列、轮询变动字节 delta 高亮、双击单元原地十六进制写回目标 RAM 以及 `.bin` / `.txt` 内存快照导出。
- **MCU 复位与 ARM Cortex-M HardFault 一键诊断**：连接目标后，顶栏可直接执行 `复位 ▾`（`Reset & Run` 复位全速运行 / `Reset & Halt` 复位即暂停于启动点）与 `故障诊断`（亦可通过 `+ -> HardFault 一键诊断…` 打开）。诊断引擎自动读取 Cortex-M `CFSR`（`MMFSR`/`BFSR`/`UFSR`）、`HFSR`、`MMFAR`、`BFAR`、`ICSR`、`SHCSR`、内核及 banked 寄存器与当前 `MSP`/`PSP` 异常压栈帧（自动识别 `EXC_RETURN` FPU 扩展栈帧与 `STKALIGN` 8 字节对齐填充；若芯片健康未停机则在瞬时读完现场后自动恢复运行），结合已加载 `.elf` 的函数符号与 DWARF `.debug_line` 精确反解 `Stacked PC`/`LR`、栈回溯候选点及出错地址邻近符号提示，在三标签页毛玻璃报告框中展示诊断结论、寄存器明细表与原始报告，支持导出/复制及一键跳转「内存监视」查看 `BFAR`/`MMFAR`/栈帧内容；Mock 模式内置多组模拟 Fault 场景可供离线体验。

### 5. 外观与工程配置
- **ELF 自动监听热重载**：固件重编译后自动防抖（默认开启，可在目标弹窗或 `⚙ 设置 -> 采集与存储` 切换，也支持一键手动「重载」）在后台重新解析 `.symtab` 与 DWARF 布局，按变量名**无缝迁移动态观测地址与结构体/指针成员偏移**并保留历史波形与进制格式；已移除的符号自动标注「缺失」并停止读取脏地址，再次恢复时自动重新挂接。
- **多探针硬件支持（J-Link / ST-Link / CMSIS-DAP / probe-rs / OpenOCD / GDB Server）**：在顶栏目标弹窗一键切换 `SEGGER J-Link`、`CMSIS-DAP / DAPLink`、`ST-Link`、`probe-rs`、`OpenOCD`、`pyOCD` 或远程 `GDB Server (host:port)`，支持点击 **「扫描」** 自动识别已接入探针并填入序列号；其中 `ST-Link` 与 `CMSIS-DAP` 自动调度本机已装驱动（如 `pyocd`、系统或 STM32CubeIDE 内置 OpenOCD / `ST-LINK_gdbserver`、`probe-rs gdb`），支持无停机 `Attach` 实时采集、`Reset & Run / Halt` 与 Cortex-M HardFault 诊断。
- **多工程 `.livedebug` 独立配置与连接模式**：点击顶栏目标胶囊或 `+` 菜单即可打开/保存便携式 `.livedebug` 工程文件及切换最近工程（以相对路径可移植保存 `.elf` / `.svd` / `.3mf`、探针驱动配置、观测列表与进制格式、HUD 展开树、多窗口布局与采集参数，支持 `live-debug --project foo.livedebug` 或直接传入 `.livedebug` 文件启动）；连接模式支持 `Download & Reset`（连接并复位运行）与 `Attach`（不打断当前运行直接挂载读取）。
- **12 套精选主题与统一平滑动效**：深邃暮蓝、赛博霓虹、深灰青脉、代码极客、电光暗紫、暗林护眼、柔雾晴空、靛蓝仪表、水鸭青润、海空澄蓝、暖纸阅读、薰衣淡紫；主窗体、抽屉、变量胶囊与设置/索引/更新弹窗统一遵循平滑动效开关，毛玻璃背景随动态波形实时同步透视；设置面板修改主题或透明度后点击 **「应用 / 确定」** 统一生效，完全全新启动且切换 ELF 时自动清理旧工程观测状态。
- **自动检查更新**：进入软件后在后台自动检查 `SUT-DTS/LiveDebug` 最新版本；已是最新版本时静默不弹窗，检测到更新时弹出交互窗口可选择「立即更新 / 暂不更新 / 跳过此版本」，也可在 `⚙ 设置 -> 采集与存储 -> 版本更新` 中随时手动检查。

---

## 快速开始

### 环境依赖
- Python `>= 3.9`（推荐 64 位）
- 核心依赖：`PySide6>=6.5`、`numpy>=1.24`、`scipy>=1.10`、`pyelftools>=0.30`
- 真机连接依赖：
  - **J-Link**：`pylink-square>=1.2.0` 及 SEGGER 官方 [J-Link Software Pack](https://www.segger.com/downloads/jlink/) 原生驱动
  - **CMSIS-DAP / ST-Link / OpenOCD / probe-rs**：可选 `pyocd>=0.36`（`pip install ".[probes]"`）、本机或 STM32CubeIDE 内置的 `openocd` / `ST-LINK_gdbserver`、`probe-rs` CLI 或任意 `GDB Server`（支持 `host:port`）
- *(仓库内 [live_debug/vendor/](live_debug/vendor) 已内置纯 Python 版 `pyelftools` 与 `pylink` 作为回退依赖，保留各自原始开源许可；但真机通信仍需系统安装 SEGGER 官方驱动提供 `.so` / `.dll`)*

### 各系统安装与运行方式

| 操作系统 | 适配状态 | 支持的安装方式 |
| :--- | :--- | :--- |
| **Linux (x86_64 / ARM64)** | 已适配 | 图形/终端安装向导（可选安装路径）、Git 源码 `pip` 安装、应用菜单与单文件打包 |
| **Windows 10 / 11 (64 位)** | 已适配 | 零依赖图形安装向导（可选安装路径）、通用安装向导、免 Git ZIP / Git 安装及 Inno Setup 打包脚本 |
| **macOS (Apple Silicon / Intel)** | 暂无 | **暂无**（暂未做适配） |
| **其他系统（FreeBSD 等）** | 暂无 | **暂无**（暂未做适配） |

---

#### 1. Windows（Windows 10 / 11）安装方式

> **真机连接必备驱动**：连接 J-Link 硬件前，请先安装 Windows (64-bit / x64) 版 [SEGGER J-Link Software Pack](https://www.segger.com/downloads/jlink/)。仅安装 Python 包不包含 SEGGER 原生 `JLink_x64.dll`；若安装到自定义盘符（如 `D:\SEGGER`）或仅装有 STM32CubeIDE，程序会自动搜索注册表、`PATH`、各盘符 `SEGGER` 与 STM32CubeIDE 插件目录，也支持通过环境变量 `JLINK_LIB_PATH` 手动指定 `JLink_x64.dll`。

##### 方式 A：Windows 图形安装向导（推荐，免预装 Git / Python，可选安装位置）
像传统安装包一样**通过图形窗口浏览选择安装目录（默认 `D:\LiveDebug` 或 `%LOCALAPPDATA%\Programs\LiveDebug`）**，勾选桌面/开始菜单快捷方式，自动检测 64 位 Python 3.9+（缺少时可通过 `winget` 安装 Python 3.12）、**默认启用国内 PyPI 镜像加速（清华源，失败自动回退官方源）并实时流式展示下载/安装日志**，创建独立 `.venv` 虚拟环境与桌面快捷方式，附带一键卸载程序 `Uninstall-LiveDebug.bat`：

- **方法 1（免下载源码，PowerShell 一行直接启动安装器）**：在普通 PowerShell 中执行：

```powershell
irm https://raw.githubusercontent.com/SUT-DTS/LiveDebug/main/installer/Install-LiveDebug.ps1 | iex
```

- **方法 2（已下载压缩包/源码）**：解压仓库后，直接双击根目录的 **`Install-LiveDebug.bat`** 即可启动图形安装向导。

##### 方式 B：Python 通用图形/命令行安装向导（已装 Python 时适用）
若本机已安装 64 位 Python 3.9+，也可直接运行内置向导选择安装路径（图形向导默认勾选国内 PyPI 镜像加速并支持失败自动回退官方源）：

```powershell
# 图形窗口选择安装位置并部署：
python install_wizard.py

# 或通过参数直接静默安装到指定路径（可选 --no-mirror 直连官方 PyPI，或 --index-url 指定镜像）：
python install_wizard.py --prefix D:\LiveDebug --yes
```

##### 方式 C：手动命令行安装（免 Git / 有 Git 均可）
- **未安装 Git（PowerShell 自带下载解压，注意先切出 `system32` 目录）**：

```powershell
cd "$HOME\Desktop"
Invoke-WebRequest -Uri "https://codeload.github.com/SUT-DTS/LiveDebug/zip/refs/heads/main" -OutFile "LiveDebug.zip"
Expand-Archive -Path "LiveDebug.zip" -DestinationPath "." -Force
cd "LiveDebug-main"
pip install -e ".[jlink]"
python main.py
```

- **已安装 Git（`git --version` 可用，需 64 位 Python 3.9+）**：

```powershell
git clone https://github.com/SUT-DTS/LiveDebug.git
cd LiveDebug
pip install -e ".[jlink]"
python main.py          # 或直接运行 live-debug
```

##### 方式 D：生成免 Python 单文件或 Inno Setup 标准 `Setup.exe` 安装包（Windows）
若需分发给完全离线/无网络机器，可构建单文件 `.exe` 或使用仓库内 [packaging/windows_installer.iss](packaging/windows_installer.iss) 编译 `LiveDebug-Setup-v*-win64.exe`（支持浏览目录安装与「控制面板」卸载；GitHub Actions 自动构建模板见 [packaging/release-windows.yml.example](packaging/release-windows.yml.example)）：

```powershell
pip install -e ".[jlink,app]"

# 打包便携单文件版（输出在 dist\live-debug.exe）：
pyinstaller packaging/live_debug.spec

# 或打包目录版 + Inno Setup 安装包（需安装 Inno Setup 6，输出在 dist\installer\）：
$env:LIVE_DEBUG_ONEDIR = "1"
pyinstaller --noconfirm packaging/live_debug.spec
iscc packaging/windows_installer.iss
```

---

#### 2. Linux 安装方式

> **真机连接驱动**：前往 SEGGER 官网下载并安装 [J-Link Software Pack (Linux)](https://www.segger.com/downloads/jlink/)（`.deb` / `.rpm` / `.tgz`，会自动安装 `/opt/SEGGER/JLink` 与 USB udev 规则）。

##### 方式 A：图形 / 终端安装向导（可自由选择安装位置）

```bash
git clone https://github.com/SUT-DTS/LiveDebug.git
cd LiveDebug

# 打开图形安装向导（选择安装位置、创建独立 .venv 与应用菜单快捷方式）：
python3 install_wizard.py

# 或通过 CLI 参数非交互安装到自定义目录（如 ~/Apps/LiveDebug）：
python3 install_wizard.py --prefix ~/Apps/LiveDebug --yes
```

##### 方式 B：直接 `pip` 安装开发/运行环境

```bash
git clone https://github.com/SUT-DTS/LiveDebug.git
cd LiveDebug

# 仅离线 Mock 体验：
pip install -e .

# 真机 J-Link + 多探针完整推荐：
pip install -e ".[all]"

# 仅加装 pyOCD 多探针支持 (CMSIS-DAP / ST-Link)：
pip install -e ".[probes]"

# 运行：
live-debug
# 或指定参数 / 探针 / 打开 .livedebug 工程：
live-debug --elf build/your_firmware.elf --device STM32F407IG --probe stlink --theme dark
live-debug --project projects/motor.livedebug
python3 main.py
```

##### 方式 C：加入 Linux 桌面应用菜单 & 打包独立可执行文件

```bash
# 写入 ~/.local/share/applications/live-debug.desktop 与图标（支持从源码原目录直接启动）
python3 install_desktop.py      # 或 make desktop

# 从桌面应用菜单卸载
make uninstall-desktop

# 使用 PyInstaller 打包独立单文件（输出在 dist/live-debug）
pip install -e ".[app]"
pyinstaller packaging/live_debug.spec   # 或 make app
```

---

#### 3. macOS 安装方式

> **暂无**（暂未做系统适配与实测）。

---

#### 4. 其他操作系统安装方式

> **暂无**（暂未做系统适配与实测）。

---

### 软件更新方式

- **软件内置自动更新（推荐）**：
  - 每次打开 LiveDebug 会自动在后台检查 `SUT-DTS/LiveDebug` 最新版本；已是最新版本时不会弹出任何提示窗口，仅当检测到新版本时弹出更新窗，支持「立即更新 / 暂不更新 / 跳过此版本」。
  - 也可打开右上角 `⚙ 设置 -> 采集与存储 -> 立即检查更新` 手动触发检测（内置自动兼容旧个人/旧组织仓库地址迁移）。
- **手动命令行更新**（适用于 Git 克隆用户，含旧仓库迁移至 `SUT-DTS` 组织仓库）：

```bash
cd LiveDebug
git remote set-url origin https://github.com/SUT-DTS/LiveDebug.git
git pull --ff-only origin main
```

- **ZIP 解压用户手动更新**：从 [SUT-DTS/LiveDebug Releases](https://github.com/SUT-DTS/LiveDebug/releases) 或仓库主分支重新下载并覆盖解压目录，用户设置保存在系统配置目录中，覆盖更新不会丢失主题与工程偏好。

---

## 操作速查

| 区域 | 操作 | 作用 |
| :--- | :--- | :--- |
| **全局快捷键** | `Ctrl+K` / `Ctrl+L` / `Space` | 打开变量索引 / 展开收起日志抽屉 / 暂停或恢复采集 |
| **顶栏工程 / 控制** | 点击目标胶囊 / `+` 菜单 | 切换工程预设、打开/保存 `.livedebug` 工程、切换最近工程或手动「重载」当前 ELF |
| **顶栏控制区** | `复位 ▾` / `故障诊断` | 单发 `Reset & Run` / `Reset & Halt`；一键捕获 Cortex-M HardFault 现场、栈帧与源码定位报告 |
| **变量胶囊** | 拖动顶部抓手 `⋮⋮` / 双击标题栏 | 移动胶囊位置 / 恢复默认左上位置 |
| **变量胶囊** | 底栏 `导入` / `导出` / `历史` | 离线导入 CSV 日志进入时光机回放 / 导出无损 CSV / 查看历史表（含 `导入 CSV`） |
| **变量胶囊** | 上下拖动根变量行 / 双击数值 | 调整变量顺序 / 就地写入（支持 `0x`/`0b`/Enum/Q-format/位域 RMW） |
| **变量胶囊** | 右键变量行 | 切换显示格式（Dec/Hex/Bin/ASCII/Q15..Q31）、枚举快选、子图/归一化、3D 绑定与**在内存监视中查看**（自动追踪 `*ptr` 目标） |
| **外设 / 内存窗口** | 双击位域 / 右键寄存器 / 双击 Hex | 1 位翻转与 RMW 改写 / 单次读取副作用寄存器 / 内存原地写回与跳转定位 |
| **波形画布** | 左键拖动 / 滚轮 | 左右拖回看历史 / 缩放时间窗口 |
| **波形画布** | 悬停 / **鼠标中键** / 右键 / `Alt+左键` | 实时十字取数 / 固定或取消时间标记线 / 标记管理菜单（可从此启动时光机）/ **拖动时光机游标同步 3D 与相图** |
| **3D 姿态画布** | 左键拖动 / 右键拖动 / 滚轮 / 点击轨迹 | 旋转视角 / 平移视野 / 缩放世界坐标系 / **回放或 `Alt+左键` 点击 3D 轨迹反向定位波形时刻** |

---

## 原理与使用提示（不修改固件）

1. 通过 `pyelftools` 从 `.elf` / `.axf` 符号表与 DWARF 段解析全局变量 VMA 地址与内存布局；
2. 轮询线程通过 `pylink.JLink.memory_read(addr, size)` 直接以 SWD 读取目标芯片 SRAM 并按解析类型解包/写回；
3. **固件编译注意事项**：
   - 需要观测的变量不能被编译器优化或仅放寄存器：建议定义为全局/静态变量，使用 `volatile` 或保留 `-Og` 等友好调试优化级别；
   - 实际采集频率取决于 J-Link SWD 时钟与变量数量（通常 50–250+ Hz）；
   - 32 位及以上或跨多字节结构体变量若在读取瞬间恰好被固件改写，理论上存在跨字撕裂可能；若需微秒级严格同步高频采样，建议在固件侧使用 SEGGER RTT 或 UART/USB 上报。

---

## 目录结构与测试

```text
LiveDebug/
├── main.py                  # 免安装直接启动入口（自动检测 PySide6 环境）
├── install_wizard.py        # 跨平台安装向导（自选安装目录、独立 .venv 与快捷方式）
├── Install-LiveDebug.bat    # Windows 一键双击安装向导入口
├── install_desktop.py       # Linux .desktop 应用菜单与图标安装脚本
├── installer/               # Windows 零依赖 PowerShell WinForms 图形安装器
├── live_debug/
│   ├── core.py              # 主题预设、配置读写、DWARF 展开、历史缓冲、姿态矩阵 math
│   ├── backend.py           # MockBackend 与 JLinkBackend 内存读写后端
│   ├── probes.py            # 多探针抽象层：CMSIS-DAP / ST-Link / probe-rs / OpenOCD / pyOCD / GDB Server
│   ├── elfsyms.py           # ELF 符号表、DWARF 类型布局与代码地址/源码行解析
│   ├── fault.py             # Cortex-M HardFault 寄存器解码、栈帧分析与模拟故障场景
│   ├── svd.py               # CMSIS-SVD XML 解析器、位域 RMW 编解码与 Mock 外设模型
│   ├── mesh3mf.py           # .3mf / .stl 网格解析、材质色提取、抽稀与归一化
│   ├── qt_app.py            # 主窗口、采集/排水线程调度、界面动效与时光机路由
│   ├── qt_workspace.py      # 桌面多窗口舞台与贴靠分屏/预览管理
│   ├── qt_hud.py            # 悬浮毛玻璃变量胶囊、多级展开、拖拽换位
│   ├── qt_wave.py           # 实时波形画布、中键时间标尺、工具栏与时光机游标
│   ├── qt_plots.py          # XY 相图与 FFT 频谱分析子窗口
│   ├── qt_pose.py           # GPU OpenGL FBO + QPainter 3D 姿态画布与轨迹时光机
│   ├── qt_mem_svd.py        # CMSIS-SVD 外设寄存器树与原始 Memory Hex Dump 子窗口
│   ├── qt_dialogs.py        # 目标配置、变量索引、历史表、拟合/频谱、HardFault 诊断、设置与更新弹窗
│   ├── qt_theme.py          # M3 QSS 样式表、毛玻璃模糊渲染与弹窗管理
│   ├── updater.py           # 启动自动检查更新、Git / 源码包升级与仓库迁移
│   └── vendor/              # 内置 pyelftools 与 pylink 回退库及原始许可
├── packaging/               # PyInstaller 打包配置 live_debug.spec 与 Inno Setup (.iss)
├── assets/                  # 应用图标 (png/svg/ico) 与矢量控件资源
└── tests/                   # 单元测试与 PySide6 集成测试
```

运行完整测试套件（无需连接硬件，集成测试会自动启用临时配置目录与 Mock 模式）：

```bash
python -m unittest discover -s tests -v
```

---

## 开源许可

本项目采用 [MIT License](LICENSE) 开源。`live_debug/vendor/` 中内置的第三方回退库保留其各自原始许可证：[LICENSE.pyelftools](live_debug/vendor/LICENSE.pyelftools)（Public Domain / Unlicense）与 [LICENSE.pylink.md](live_debug/vendor/LICENSE.pylink.md)（Apache License 2.0）。
