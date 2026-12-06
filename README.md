<div align="center">

<img src="assets/icon.png" alt="LiveDebug Logo" width="88" />

# LiveDebug

**免改固件的 J-Link 实时变量调试、示波器波形与 GPU 加速 3D 姿态可视化桌面工具**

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
- **符号与多级类型展开**：通过 `pyelftools` 读取 `.elf` / `.axf` 的 `.symtab` 与 DWARF 调试信息，`Ctrl+K` 模糊检索符号并支持无限级展开结构体、联合体与数组（如 `demo_pid.out[0]`）；支持直接输入 `0x20000000` 十六进制地址 + 类型 + 数量手动观测。
- **子单元独立观测与绑定**：展开结构体后，点击成员右侧观测按钮即可将该子单元单独绘制到波形窗口；右键任意成员可直接绑定至 3D 物体位置或姿态通道。
- **在线改写 RAM**：在变量胶囊中双击数值列即可原地输入新值（向量以空格或逗号分隔），`Enter` 写回目标内存、`Esc` 取消。
- **拖拽换位与整理**：按住变量胶囊顶部抓手可在画布内任意拖动换位（自动记住位置，双击标题栏恢复左上角）；多个根变量支持按住行上下拖动调整顺序。

### 2. 高帧率实时波形示波器
- **渲染样式与百万点不卡顿**：支持 `阶跃 / 折线 / 散点` 三种绘制模式；采用连续 NumPy 时序存储 + 64 样本 L1 金字塔与 `O(log N)` 二分切窗 + 向量化像素极值包络，大窗口或长时海量历史点下拖动/缩放依然满帧流畅且不丢毛刺尖峰。
- **高频硬件直采与块合并加速**：采样周期支持 `0.10–5000 ms`（最高 `10 kHz` 调度，周期/Hz 双向联动），默认优先自动开启 **SEGGER J-Link HSS 硬件高速采样**（探针定时采集+硬件微秒时间戳），不支持时无缝回退为 **连续地址块合并 + 32 位对齐 SWD 轮询**，并在状态栏实时反馈实测采样率与跳拍提示；波形刷新上限支持 `1–1000 Hz`（默认 `200 Hz`）。
- **中键时间标记点**：鼠标**中键**点击波形任意位置即可落下一条固定时间竖线（跟随数据滚动锁定在同一时刻 `t`），顶部居中显示时间标签，竖线与各可见曲线交点旁显示自适应高精度数值标签；再次中键点击标记线附近或右键菜单可删除/清空标记。
- **无损历史表与灵活导出**：历史数据表支持查看**原始真实采样时刻**或**按真实采集率等间隔重采样**，并保留 64 位整数及微秒级时间戳；CSV 默认无损导出全部真实样本，也可在设置中切换 Ozone 等间隔格式。
- **可选长时归档压缩**：默认连续内存全样本无损保存；超长时采集可在设置中开启「归档压缩」，近期样本保持原始精度、更早样本自动合并为 min/max/末值桶以控制内存上限。

### 3. GPU 加速 3D 姿态与模型联动
- **3D 几何与模型导入**：支持 `正方体`、`球`、`无` 与本地 `文件`（`.3mf` / `.stl`），自动解析 3MF `basematerials` 材质色及 Bambu/Orca 切片器挤出头分色，并支持顶点抽稀（500–30000 面）与归一化缩放。
- **OpenGL 离屏加速**：模型通过 OpenGL 3.3 Core + 4× MSAA 离屏 FBO 光栅化并配合画面帧缓冲复用，实心与边框模式下均可保持高帧率（当运行环境不支持 OpenGL 时自动平滑回退至优化 CPU 路径）。
- **6 种姿态源 & 多物体**：最多同时配置 **10 个 3D 物体**，每个物体独立设置位置 X/Y/Z、尺寸、着色、轨迹时长（`0.1–60 s`）与轨迹颜色；支持 `四元数 (wxyz)`、`四元数 (W·X·Y·Z)`、`欧拉角 (RYP)`、`欧拉角 (R·Y·P)`、`旋转矩阵 (3×3)`、`齐次矩阵 (4×4)`。
- **视角跟随与暂停检查**：可选将相机视角中心跟随任意物体并勾选 `跟随朝向`（世界主坐标轴保持静止参考）；点击 `暂停` 或按 `Space` 即可冻结 3D 姿态读数与轨迹，仍可自由旋转/平移/缩放视角观察冻结瞬间。

### 4. 外观与工程配置
- **连接模式可选**：支持 `Download & Reset`（连接并复位运行）与 `Attach`（不打断当前运行直接挂载读取）。
- **12 套精选主题**：深邃暮蓝、赛博霓虹、深灰青脉、代码极客、电光暗紫、暗林护眼、柔雾晴空、靛蓝仪表、水鸭青润、海空澄蓝、暖纸阅读、薰衣淡紫，配置退出自动保存（Linux 为 `~/.config/live_debug/config.json`，Windows 为 `%APPDATA%\live_debug\config.json`）。
- **自动检查更新**：进入软件后在后台自动检查 `RoboMaster-DTS/LiveDebug` 最新版本；已是最新版本时静默不弹窗，检测到更新时弹出交互窗口可选择「立即更新 / 暂不更新 / 跳过此版本」，也可在 `⚙ 设置 -> 采集与存储 -> 版本更新` 中随时手动检查。

---

## 快速开始

### 环境依赖
- Python `>= 3.9`（推荐 64 位）
- 核心依赖：`PySide6>=6.5`、`numpy>=1.24`、`scipy>=1.10`、`pyelftools>=0.30`
- 真机连接依赖：`pylink-square>=1.2.0` 及 SEGGER 官方 [J-Link Software Pack](https://www.segger.com/downloads/jlink/) 原生驱动
- *(仓库内 [live_debug/vendor/](live_debug/vendor) 已内置纯 Python 版 `pyelftools` 与 `pylink` 作为回退依赖，保留各自原始开源许可；但真机通信仍需系统安装 SEGGER 官方驱动提供 `.so` / `.dll`)*

### 各系统安装与运行方式

| 操作系统 | 适配状态 | 说明 |
| :--- | :--- | :--- |
| **Linux (x86_64 / ARM64)** | 已适配 | Python 3.9+，支持源码安装、桌面图标与 PyInstaller 打包 |
| **Windows 10 / 11 (64 位)** | 已适配 | 64 位 Python 3.9+ + Windows 版 SEGGER J-Link 驱动，支持源码运行与 `.exe` 打包 |
| **macOS (Apple Silicon / Intel)** | 暂无 | 暂未做适配 |
| **其他系统（FreeBSD 等）** | 暂无 | 暂未做适配 |

---

#### 1. Linux 安装方式

1. **安装系统驱动**：前往 SEGGER 官网下载并安装 [J-Link Software Pack (Linux)](https://www.segger.com/downloads/jlink/)（`.deb` / `.rpm` / `.tgz`，安装包会自动配置 `/opt/SEGGER/JLink` 与 USB udev 规则）。
2. **克隆并安装依赖**：

```bash
git clone https://github.com/RoboMaster-DTS/LiveDebug.git
cd LiveDebug

# 仅离线 Mock 体验：
pip install -e .

# 真机 J-Link + 完整功能推荐：
pip install -e ".[jlink]"
```

3. **启动程序**：

```bash
# 直接运行（可点顶栏目标配置选 ELF 或勾选“离线模拟 Mock”）
live-debug

# 或指定 ELF / 芯片型号 / 主题
live-debug --elf build/your_firmware.elf --device STM32F407IG --theme dark

# 不安装直接从仓库根目录运行：
python main.py
# 或
python -m live_debug
```

4. **加入桌面应用菜单 & 打包独立可执行文件（Linux）**：

```bash
# 写入 ~/.local/share/applications/live-debug.desktop 与图标
python install_desktop.py      # 或 make desktop

# 从桌面应用菜单卸载
make uninstall-desktop

# 打包单文件（输出在 dist/live-debug）
pip install -e ".[app]"
pyinstaller packaging/live_debug.spec   # 或 make app
```

---

#### 2. Windows（Windows 10 / 11）安装方式

1. **安装 Python 3.9+（推荐 64 位）**：
   - 从 Python 官网或 Anaconda / Miniconda 安装 **64 位** Python；若使用官网安装包，请勾选 **Add python.exe to PATH**。
2. **安装 SEGGER J-Link Windows 驱动（真机必需）**：
   - 前往 [SEGGER J-Link Downloads](https://www.segger.com/downloads/jlink/) 下载并安装 **Windows (64-bit / x64)** 版 J-Link Software Pack。
   - **重要提示**：仅安装 Python 包不会附带 SEGGER 原生库 `JLink_x64.dll` / `JLinkARM.dll`；若缺少该驱动，连接时会提示未找到可用 J-Link 驱动库（旧版本会显示 `Expected to be given a valid DLL.`）。
   - 若将 J-Link 安装在自定义盘符（如 `D:\SEGGER`）或仅安装了 STM32CubeIDE，程序会自动搜索 Windows 注册表、`PATH`、各盘符 `SEGGER` 与 STM32CubeIDE 插件目录；也可手动设置环境变量 `JLINK_LIB_PATH` 指向 `JLink_x64.dll` 文件路径。
   - 请保证 Python 与 J-Link DLL 位数一致（64 位 Python 使用 `JLink_x64.dll`，32 位 Python 使用 `JLinkARM.dll`）。
3. **克隆仓库并安装依赖**（在 PowerShell / CMD 中运行）：

```powershell
git clone https://github.com/RoboMaster-DTS/LiveDebug.git
cd LiveDebug
pip install -e ".[jlink]"
```

> 若电脑未安装 Git，也可在 GitHub 页面点击 **Code -> Download ZIP** 解压后进入目录执行 `pip install -e ".[jlink]"`。

4. **启动或打包为 Windows 可执行文件**：

```powershell
# 直接启动：
python main.py
# 或使用命令入口：
live-debug

# 打包为免安装独立 exe（输出在 dist\live-debug.exe）：
pip install -e ".[app]"
pyinstaller packaging/live_debug.spec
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
  - 每次打开 LiveDebug 会自动在后台检查 `RoboMaster-DTS/LiveDebug` 最新版本；已是最新版本时不会弹出任何提示窗口，仅当检测到新版本时弹出更新窗，支持「立即更新 / 暂不更新 / 跳过此版本」。
  - 也可打开右上角 `⚙ 设置 -> 采集与存储 -> 立即检查更新` 手动触发检测（内置自动兼容旧个人仓库地址升级）。
- **手动命令行更新**（适用于 Git 克隆用户，含旧仓库迁移至组织仓库）：

```bash
cd LiveDebug
git remote set-url origin https://github.com/RoboMaster-DTS/LiveDebug.git
git pull --ff-only origin main
```

- **ZIP 解压用户手动更新**：从 [RoboMaster-DTS/LiveDebug Releases](https://github.com/RoboMaster-DTS/LiveDebug/releases) 或仓库主分支重新下载并覆盖解压目录，用户设置保存在系统配置目录中，覆盖更新不会丢失主题与工程偏好。

---

## 操作速查

| 区域 | 操作 | 作用 |
| :--- | :--- | :--- |
| **全局快捷键** | `Ctrl+K` / `Ctrl+L` / `Space` | 打开变量索引 / 展开收起日志抽屉 / 暂停或恢复采集 |
| **变量胶囊** | 拖动顶部抓手 `⋮⋮` / 双击标题栏 | 移动胶囊位置 / 恢复默认左上位置 |
| **变量胶囊** | 上下拖动根变量行 / 双击数值 | 调整变量顺序 / 就地写入新值到 RAM |
| **波形画布** | 左键拖动 / 滚轮 | 左右拖回看历史 / 缩放时间窗口 |
| **波形画布** | 悬停 / **鼠标中键** / 右键 | 实时十字取数 / **固定或取消时间标记线与交点数值** / 标记管理菜单 |
| **3D 姿态画布** | 左键拖动 / 右键拖动 / 滚轮 | 旋转视角 / 平移视野 / 缩放世界坐标系 |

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
├── install_desktop.py       # Linux .desktop 应用菜单与图标安装脚本
├── live_debug/
│   ├── core.py              # 主题预设、配置读写、DWARF 展开、历史缓冲、姿态矩阵 math
│   ├── backend.py           # MockBackend 与 JLinkBackend 内存读写后端
│   ├── elfsyms.py           # ELF 符号表与 DWARF 类型布局解析
│   ├── mesh3mf.py           # .3mf / .stl 网格解析、材质色提取、抽稀与归一化
│   ├── qt_app.py            # 主窗口、采集/排水线程调度、界面动效
│   ├── qt_hud.py            # 悬浮毛玻璃变量胶囊、多级展开、拖拽换位
│   ├── qt_wave.py           # 实时波形画布、中键时间标尺、工具栏
│   ├── qt_pose.py           # GPU OpenGL FBO + QPainter 3D 姿态画布与配置抽屉
│   ├── qt_dialogs.py        # 目标配置、变量索引、历史表、设置与更新弹窗
│   ├── qt_theme.py          # M3 QSS 样式表、毛玻璃模糊渲染与弹窗管理
│   ├── updater.py           # 启动自动检查更新、Git / 源码包升级与仓库迁移
│   └── vendor/              # 内置 pyelftools 与 pylink 回退库及原始许可
├── packaging/               # PyInstaller 打包配置 live_debug.spec
├── assets/                  # 应用图标与矢量控件资源
└── tests/                   # 单元测试与 PySide6 集成测试
```

运行完整测试套件（无需连接硬件，集成测试会自动启用临时配置目录与 Mock 模式）：

```bash
python -m unittest discover -s tests -v
```

---

## 开源许可

本项目采用 [MIT License](LICENSE) 开源。`live_debug/vendor/` 中内置的第三方回退库保留其各自原始许可证：[LICENSE.pyelftools](live_debug/vendor/LICENSE.pyelftools)（Public Domain / Unlicense）与 [LICENSE.pylink.md](live_debug/vendor/LICENSE.pylink.md)（Apache License 2.0）。
