<h1 align="center">
  <a href="https://github.com/SUT-DTS/LiveDebug/releases">
    <img src="assets/icon.png" width="144" height="144" alt="LiveDebug Logo" /><br>
  </a>
</h1>

<p align="center">
  <b>English</b> |
  <a href="README_zh.md">简体中文</a> |
  <a href="#-installation">Installation</a> |
  <a href="#-screenshots">Screenshots</a> |
  <a href="#-key-features">Features</a> |
  <a href="https://github.com/SUT-DTS/LiveDebug/issues">Feedback</a>
</p>

<div align="center">

[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![PySide6](https://img.shields.io/badge/UI-PySide6%20M3%20Glass-41CD52?style=flat-square&logo=qt&logoColor=white)](pyproject.toml)
[![OpenGL](https://img.shields.io/badge/3D-OpenGL%203.3%20MSAA-5586A4?style=flat-square&logo=opengl&logoColor=white)](live_debug/qt_pose.py)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20Windows%20x64-2563EB?style=flat-square)](#-installation)

</div>
<div align="center">

[![Version](https://img.shields.io/badge/Version-v0.2.2-0EA5E9?style=flat-square)](https://github.com/SUT-DTS/LiveDebug/releases)
[![Probes](https://img.shields.io/badge/Probes-J--Link%20%C2%B7%20CMSIS--DAP%20%C2%B7%20ST--Link%20%C2%B7%20probe--rs%20%C2%B7%20OpenOCD-14B8A6?style=flat-square)](#-multi-probe-support--workspace)
[![GitHub Stars](https://img.shields.io/github/stars/SUT-DTS/LiveDebug?style=flat-square&logo=github&color=F59E0B)](https://github.com/SUT-DTS/LiveDebug/stargazers)
[![License](https://img.shields.io/badge/License-MIT-6366F1?style=flat-square)](LICENSE)

</div>

# LiveDebug

**LiveDebug** (`live-debug`) is a non-intrusive embedded live variable debugger, high-speed oscilloscope, and GPU-accelerated 3D attitude visualizer for **Linux** and **Windows**. It parses `.elf` / `.axf` DWARF symbols directly and samples target RAM over SWD (`J-Link`, `CMSIS-DAP`, `ST-Link`, `probe-rs`, `OpenOCD`, `pyOCD`, `GDB Server`) with **zero firmware changes** — plus a built-in `MockBackend` for offline exploration.

**[Quick Install](#-installation)** · **[Controls & Shortcuts](#%EF%B8%8F-controls--shortcuts)** · **[Tests & Structure](#-project-structure--tests)**

Like LiveDebug? Give it a star to follow upcoming updates!

---

# 🌠 Screenshots

**Real-Time Oscilloscope & Frosted HUD — multi-level struct/pointer expansion, inline RAM write, and pinned time cursors.**

![Waveform and HUD Showcase](media/showcase_wave.png)

**GPU 3D Attitude & Model Visualization — OpenGL 3.3 Core + 4x MSAA rendering for `.3mf` / `.stl` models, motion trails, and freeze inspection.**

![3D Pose Showcase](media/showcase_pose.png)

**Material Design 3 Glass Workspace — 12 curated light/dark themes, custom backdrops, and synchronized live frosted glass.**

![Settings and Theme Showcase](media/showcase_settings.png)

---

# 🌟 Key Features

## Zero-Instrumentation ELF / DWARF Inspection

- 🔍 **Fuzzy Symbol Search & Expansion**: Press `Ctrl+K` to search `.symtab` / DWARF symbols and expand structs, unions, arrays, and **multi-level pointers** (`p->member`, `*p`, `**pp`, `p[i]`) with cycle & null/MMIO guard protection.
- 🧩 **Bitfields, Enums & Number Formats**: Automatic DWARF2–5 bitfield & enum decoding; switch per-variable display across `Auto / Dec / Hex / Bin / ASCII / Q15 / Q24 / Q31` with lossless waveform scaling.
- ✏️ **Safe Inline RAM Write**: Double-click values in the floating HUD capsule to write scalars, vectors, hex/binary, enums, or bitfields (via Read-Modify-Write without disturbing adjacent bits).
- 🔄 **ELF Hot-Reload**: Watches firmware rebuilds automatically and migrates active variable addresses and struct/pointer offsets while preserving sample history.

## High-Speed Oscilloscope & Analysis

- ⚡ **2000+ Hz Hardware Polling**: Supports `0.10–5000 ms` sampling (up to `10 kHz` pacing) with `J-Link HSS` auto-selection, contiguous block coalescing, 32-bit aligned SWD reads, and real-time actual-Hz telemetry.
- 📈 **Million-Point Smooth Rendering**: NumPy ring buffers + L1 Min/Max pyramid (`O(log N)` slicing) with `Step / Line / Scatter` modes, `1–4` linked subplots, and per-channel `0–1` normalization.
- 📐 **A/B Cursors, Curve Fitting & FFT**: Measure `Δt`, `1/Δt`, `B - A`, `RMS / Mean / Vpp`, fit 8 mathematical time-domain models, or inspect live `FFT` spectrum and `XY` phase plots.
- 📁 **Lossless Export & Offline Replay**: Export raw-timestamp CSVs or import external `.csv` / `.tsv` logs for full-view offline time-machine playback.

## 3D Attitude & Time-Machine Replay

- 🧊 **Multi-Object 3D Twin**: Drive up to **10 independent 3D objects** (`Cube`, `Sphere`, `.3mf`, `.stl` with `basematerials`/multi-extruder colors) via quaternions, Euler angles, or `3×3` / `4×4` matrices.
- ⏱️ **Bidirectional Time Machine**: Pausing (`Space`) halts the MCU core cleanly and pops the replay bar — scrub waveforms to drive 3D/XY/HUD history, or click / `Alt+Drag` 3D trail points to jump waveforms back to that exact microsecond.

## CMSIS-SVD, Memory Hex & HardFault Diagnostics

- 📟 **CMSIS-SVD Peripheral Inspector**: Auto-discovers local STM32CubeIDE / Ozone `.svd` files, skips write-only & `readAction` side-effect registers by default, highlights deltas, and writes bitfields safely via RMW.
- 🧱 **Memory Hex Dump**: Inspect `8 / 16 / 32-bit` LE memory with symbol/`*ptr` jump, ASCII view, live delta highlights, inline editing, and `.bin` / `.txt` export.
- 🩺 **One-Click Cortex-M HardFault Diagnosis**: Reads `CFSR` / `HFSR` / `MMFAR` / `BFAR` and `MSP`/`PSP` stacked frames (FPU & `STKALIGN` aware) and resolves `Stacked PC`/`LR` directly to DWARF source lines.

## Multi-Probe Support, SEGGER RTT & Workspace

- 🔌 **Multi-Probe Routing**: Switch seamlessly between `SEGGER J-Link`, `CMSIS-DAP / DAPLink`, `ST-Link`, `probe-rs`, `OpenOCD`, `pyOCD`, and remote `GDB Server`, with one-click probe discovery and `.livedebug` portable project files.
- 📡 **Cross-Probe SEGGER RTT**: Full bidirectional ANSI terminal + command history across **J-Link Native RTT** and **universal SWD `_SEGGER_RTT` ring buffers** (`ST-Link` / `CMSIS-DAP` / `OpenOCD` / `pyOCD`), plus **JustFloat** / **Fixed** binary stream decoding into `rtt.ch*` virtual channels for live waveforms, FFT, and Time Machine.
- 🪟 **Multi-Window M3 Stage**: Detachable snap-to-edge subwindows, 12 curated themes, custom blurred backgrounds, and silent startup update checks from `SUT-DTS/LiveDebug`.

---

# 📊 Hardware Benchmarks

Measured on real **`STM32F407IG`** (`Linux x86_64`, USB 12 Mbps FS, `PollPacer` + contiguous 32-bit block coalescing, zero read errors across all runs):

| Metric | `Horco CMSIS-DAP` (`OpenOCD`)<br>4 MHz / **8 MHz** | `ST-Link V2` (`ST-LINK_gdbserver`)<br>**4 MHz** *(OpenOCD 4 MHz)* | `SEGGER J-Link V9.70` (`JLinkBackend`)<br>4 MHz / **12 MHz** |
| :--- | :--- | :--- | :--- |
| **Connect Time** | `0.05 s` | **`0.11 s`** *(0.56 s)* | `0.10 s` / **`0.09 s`** |
| **1ch 4B Max Rate** | `3,359 Hz` / **`4,718 Hz`** | **`3,554 Hz`** *(2,498 Hz)* | `4,281 Hz` / **`5,369 Hz`** |
| **1ch RTT (`p50` / `p99`)** | `0.28 / 0.45` / **`0.20 / 0.35 ms`** | **`0.26 / 0.47 ms`** | `0.22 / 0.34` / **`0.17 / 0.29 ms`** |
| **4ch 16B Coalesced** | `2,138 Hz` / **`3,556 Hz`** (`55.6 KiB/s`) | **`2,819 Hz`** (`44.0 KiB/s`) | `3,568 Hz` / **`4,486 Hz`** (`70.1 KiB/s`) |
| **16ch 64B Coalesced** | `983 Hz` / **`1,467 Hz`** (`91.7 KiB/s`) | **`1,506 Hz`** (`94.2 KiB/s`) | `1,823 Hz` / **`2,549 Hz`** (`159.3 KiB/s`) |
| **64ch 256B Coalesced** | `309 Hz` / **`511 Hz`** (`127.8 KiB/s`) | **`554 Hz`** (`138.4 KiB/s`) | `677 Hz` / **`1,017 Hz`** (`254.2 KiB/s`) |
| **4ch / 16ch Scattered** *(4 / 16 blocks)* | **`1,260`** / **`333 Hz`** *(8 MHz)* | **`898`** / **`223 Hz`** | **`1,369`** / **`343 Hz`** *(12 MHz)* |
| **Paced 1000 / 2000 Hz** *(4ch Coalesced)* | **`1000 / 2000 Hz`** (`skips=0`, 8 MHz) | **`1000 / 2000 Hz`** (`skips=0`) | **`1000 / 2000 Hz`** (`skips=0`) |
| **Hardware HSS** | — | — | `996 Hz` (`glitch=0`, V9.70 HW cap `1 kHz`) |

> **Coalesced vs. Scattered**: Merging nearby struct/array variables into a single SWD block boosts 4-channel and 16-channel throughput by **2.8×–4.4×** across all probes. On J-Link V9.70 (`HSS max 1 kHz`), LiveDebug automatically switches to coalesced SWD polling when target Hz exceeds `1050 Hz`.

---

# 📦 Installation

## Platform Support

| OS | Status | Supported Methods |
| :--- | :---: | :--- |
| **Linux (x86_64 / ARM64)** | Supported | GUI/CLI Installer Wizard, `pip`, `.desktop` Menu Entry, PyInstaller Binary |
| **Windows 10 / 11 (64-bit)** | Supported | Zero-Dependency WinForms Wizard, Python Wizard, `pip`, PyInstaller / Inno Setup |
| **macOS (Apple Silicon / Intel)** | Not yet supported | — |
| **Other OS (FreeBSD, etc.)** | Not yet supported | — |

<details>
<summary><b>Prerequisites & Native Probe Drivers</b></summary>

- **Python**: `>= 3.9` (64-bit recommended); core deps: `PySide6>=6.5`, `numpy>=1.24`, `scipy>=1.10`, `pyelftools>=0.30`.
- **SEGGER J-Link**: Install the official [J-Link Software Pack](https://www.segger.com/downloads/jlink/) (`JLink_x64.dll` / `libjlinkarm.so`) and `pylink-square>=1.2.0` (`pip install -e ".[jlink]"`). LiveDebug automatically searches registry, `PATH`, custom drives, and STM32CubeIDE directories (or set `JLINK_LIB_PATH`).
- **CMSIS-DAP / ST-Link / OpenOCD / probe-rs**: Optionally install `pyocd>=0.36` (`pip install -e ".[probes]"`), or use system/STM32CubeIDE `openocd`, `ST-LINK_gdbserver`, or `probe-rs` CLI.

</details>

## Windows (10 / 11 64-bit)

**Option A: Graphical Installer Wizard (Recommended — no pre-installed Git/Python required)**

Run in PowerShell to launch the GUI installer (auto-installs 64-bit Python 3.12 via `winget` if missing, defaults to Tsinghua PyPI mirror with automatic official PyPI fallback, and streams live logs):

```powershell
irm https://raw.githubusercontent.com/SUT-DTS/LiveDebug/main/installer/Install-LiveDebug.ps1 | iex
```

Or if you already downloaded the archive, extract and double-click **`Install-LiveDebug.bat`**.

**Option B: Python Installer / CLI / PyInstaller**

```powershell
# Interactive GUI installer (supports --no-mirror or --index-url for custom PyPI mirrors)
python install_wizard.py

# Silent install to D:\LiveDebug
python install_wizard.py --prefix D:\LiveDebug --yes

# Manual editable install
git clone https://github.com/SUT-DTS/LiveDebug.git
cd LiveDebug
pip install -e ".[jlink]"
python main.py
```

<details>
<summary><b>Build Standalone .exe or Inno Setup Installer (Windows)</b></summary>

```powershell
pip install -e ".[jlink,app]"

# Single-file executable -> dist\live-debug.exe
pyinstaller packaging/live_debug.spec

# Directory bundle + Inno Setup 6 installer -> dist\installer\
$env:LIVE_DEBUG_ONEDIR = "1"
pyinstaller --noconfirm packaging/live_debug.spec
iscc packaging/windows_installer.iss
```

</details>

## Linux (x86_64 / ARM64)

```bash
git clone https://github.com/SUT-DTS/LiveDebug.git
cd LiveDebug

# Option A: Interactive GUI / CLI wizard (installs isolated .venv & app menu shortcut)
python3 install_wizard.py
# Or non-interactive: python3 install_wizard.py --prefix ~/Apps/LiveDebug --yes

# Option B: Direct pip install
pip install -e ".[all]"    # Full J-Link + pyOCD multi-probe support (or ".[jlink]" / ".")
live-debug                 # Or: python3 main.py

# Option C: Desktop menu shortcut & standalone binary
make desktop               # Uninstall with: make uninstall-desktop
make app                   # Builds dist/live-debug via PyInstaller
```

## Software Updates

- **Built-in Auto-Updater**: Checks `SUT-DTS/LiveDebug` silently on startup (no popup if up to date); triggers interactive one-click upgrade when a newer release/commit is available.
- **Manual Git Update**: `git pull --ff-only origin main`

---

# ⌨️ Controls & Shortcuts

| Area | Action | Behavior |
| :--- | :--- | :--- |
| **Global** | `Ctrl+K` / `Ctrl+L` / `Space` | Open Symbol Palette / Toggle Log Drawer / Kernel Halt-Resume |
| **Top Bar** | Target Pill / `+` / `Reset ▾` / `Fault` | Switch probe, `.livedebug` project, Reset Run/Halt, or HardFault diagnosis |
| **Watch HUD** | Drag `⋮⋮` / Double-click Header | Reposition capsule / Reset to top-left |
| **Watch HUD** | Drag Rows / Double-click Value / Right-click | Reorder / Inline RAM write / Format (`Hex`/`Bin`/`Q15`...), SVD/Hex jump, 3D bind |
| **Waveform** | Left-drag / Wheel / Middle-click / `Alt+Drag` | Pan / Zoom / Pin time cursor / Scrub Time-Machine across views |
| **3D View** | Left-drag / Right-drag / Wheel / Click Trail | Orbit / Pan / Zoom / Reverse-seek waveforms to trail timestamp |

---

# 📁 Project Structure & Tests

```text
LiveDebug/
├── main.py                  # Direct launcher (auto-detects PySide6 interpreter)
├── install_wizard.py        # Cross-platform GUI/CLI installer wizard
├── Install-LiveDebug.bat    # Windows one-click launcher for PowerShell wizard
├── installer/               # Zero-dependency Windows WinForms installer
├── live_debug/              # Core application package (PySide6, DWARF, Probes, OpenGL, SVD, Fault)
├── packaging/               # PyInstaller .spec, Inno Setup .iss & release workflow
├── assets/                  # App icons (svg / png / ico) & UI vector assets
└── tests/                   # Unit & headless PySide6 integration test suite
```

Run the full automated test suite (runs headless via `MockBackend` without hardware):

```bash
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -v
```

---

# 📄 License

Released under the [MIT License](LICENSE). Bundled pure-Python fallback libraries in `live_debug/vendor/` retain their original licenses: [LICENSE.pyelftools](live_debug/vendor/LICENSE.pyelftools) (Public Domain / Unlicense) and [LICENSE.pylink.md](live_debug/vendor/LICENSE.pylink.md) (Apache License 2.0).
