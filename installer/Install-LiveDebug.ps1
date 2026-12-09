param(
    [string]$SourceDir = ""
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

if (-not ("LiveDebugProcCapture" -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Collections.Concurrent;
using System.Diagnostics;

public class LiveDebugProcCapture {
    public readonly ConcurrentQueue<string> Lines = new ConcurrentQueue<string>();
    public void Attach(Process p) {
        p.OutputDataReceived += (s, e) => { if (e.Data != null) Lines.Enqueue(e.Data); };
        p.ErrorDataReceived  += (s, e) => { if (e.Data != null) Lines.Enqueue(e.Data); };
    }
}
"@
}

$ZipUrl = "https://codeload.github.com/SUT-DTS/LiveDebug/zip/refs/heads/main"
$JLinkUrl = "https://www.segger.com/downloads/jlink/"
$TsinghuaMirror = "https://pypi.tuna.tsinghua.edu.cn/simple"
$TsinghuaHost = "pypi.tuna.tsinghua.edu.cn"

$script:ActiveProc = $null
$script:ActiveWebClient = $null
$script:IsInstalling = $false
$script:CancelRequested = $false
$script:Skipped32BitPy = $false

function Get-DefaultInstallDir {
    if (Test-Path "D:\") {
        return "D:\LiveDebug"
    }
    return Join-Path $env:LOCALAPPDATA "Programs\LiveDebug"
}

function Format-WinArg([string]$Arg) {
    if ($Arg -eq "") { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $escaped = $Arg -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function Find-PythonExe {
    $script:Skipped32BitPy = $false
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($cmdName in @("python", "python3")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { $candidates.Add($cmd.Source) }
    }
    $pyCmd = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyCmd) {
        try {
            $out = & py -3 -c "import sys; print(sys.executable)" 2>$null
            if ($out) { $candidates.Add($out.Trim()) }
        } catch {}
    }
    $localPyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $localPyRoot) {
        Get-ChildItem $localPyRoot -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object { $candidates.Add((Join-Path $_.FullName "python.exe")) }
    }
    $progFilesPy = Join-Path $env:ProgramFiles "Python3*"
    Get-ChildItem $progFilesPy -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending |
        ForEach-Object { $candidates.Add((Join-Path $_.FullName "python.exe")) }
    foreach ($base in @($env:USERPROFILE, $env:LOCALAPPDATA)) {
        foreach ($sub in @("anaconda3\python.exe", "miniconda3\python.exe", "miniforge3\python.exe")) {
            $candidates.Add((Join-Path $base $sub))
        }
    }
    $seen = New-Object System.Collections.Generic.HashSet[string]([StringComparer]::OrdinalIgnoreCase)
    foreach ($c in $candidates) {
        if (-not $c -or -not (Test-Path $c)) { continue }
        if ($c -like "*WindowsApps\python.exe") { continue }
        if (-not $seen.Add($c)) { continue }
        try {
            & $c -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { return $c }
            & $c -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize <= 2**32 else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { $script:Skipped32BitPy = $true }
        } catch {}
    }
    return $null
}

function Find-JLinkDriver {
    foreach ($regPath in @(
        "HKLM:\SOFTWARE\SEGGER\J-Link",
        "HKLM:\SOFTWARE\WOW6432Node\SEGGER\J-Link",
        "HKCU:\SOFTWARE\SEGGER\J-Link"
    )) {
        try {
            $p = (Get-ItemProperty -Path $regPath -Name "InstallPath" -ErrorAction SilentlyContinue).InstallPath
            if ($p -and (Test-Path (Join-Path $p "JLink_x64.dll"))) {
                return (Join-Path $p "JLink_x64.dll")
            }
        } catch {}
    }
    foreach ($root in @("C:\Program Files\SEGGER", "C:\Program Files (x86)\SEGGER", "D:\SEGGER", "E:\SEGGER")) {
        if (Test-Path $root) {
            $dll = Get-ChildItem $root -Filter "JLink_x64.dll" -Recurse -Depth 2 -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($dll) { return $dll.FullName }
        }
    }
    return $null
}

function Select-InstallFolder([string]$CurrentPath) {
    if ([System.Threading.Thread]::CurrentThread.ApartmentState -eq "STA") {
        $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
        $dlg.Description = "选择 Live Debug 安装目录"
        $dlg.ShowNewFolderButton = $true
        if ($CurrentPath -and (Test-Path (Split-Path -Parent $CurrentPath))) {
            $dlg.SelectedPath = if (Test-Path $CurrentPath) { $CurrentPath } else { Split-Path -Parent $CurrentPath }
        }
        if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            $chosen = $dlg.SelectedPath
            if ((Split-Path -Leaf $chosen).ToLower() -ne "livedebug") {
                $chosen = Join-Path $chosen "LiveDebug"
            }
            return $chosen
        }
        return $null
    } else {
        $shell = New-Object -ComObject Shell.Application
        $folder = $shell.BrowseForFolder(0, "选择 Live Debug 安装目录", 0)
        if ($folder) {
            $chosen = $folder.Self.Path
            if ((Split-Path -Leaf $chosen).ToLower() -ne "livedebug") {
                $chosen = Join-Path $chosen "LiveDebug"
            }
            return $chosen
        }
        return $null
    }
}

# Resolve optional local source directory
$ResolvedSource = ""
if ($SourceDir -and (Test-Path (Join-Path $SourceDir "main.py")) -and (Test-Path (Join-Path $SourceDir "live_debug"))) {
    $ResolvedSource = (Resolve-Path $SourceDir).Path
} elseif ($PSScriptRoot) {
    $parent = Split-Path -Parent $PSScriptRoot
    if ((Test-Path (Join-Path $parent "main.py")) -and (Test-Path (Join-Path $parent "live_debug"))) {
        $ResolvedSource = $parent
    }
}

# Build GUI Wizard Form
$form = New-Object System.Windows.Forms.Form
$form.Text = "Live Debug Windows 安装向导"
$form.Size = New-Object System.Drawing.Size(620, 548)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9.5)
if ($ResolvedSource -and (Test-Path (Join-Path $ResolvedSource "assets\icon.ico"))) {
    $form.Icon = New-Object System.Drawing.Icon((Join-Path $ResolvedSource "assets\icon.ico"))
}

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = "Live Debug 安装向导"
$lblTitle.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 14, [System.Drawing.FontStyle]::Bold)
$lblTitle.Location = New-Object System.Drawing.Point(20, 16)
$lblTitle.AutoSize = $true
$form.Controls.Add($lblTitle)

$lblDesc = New-Object System.Windows.Forms.Label
$lblDesc.Text = "免改固件的多探针实时变量波形与 3D 姿态调试工具 · 安装后支持软件内自动更新"
$lblDesc.ForeColor = [System.Drawing.Color]::FromArgb(90, 95, 110)
$lblDesc.Location = New-Object System.Drawing.Point(22, 48)
$lblDesc.Size = New-Object System.Drawing.Size(560, 22)
$form.Controls.Add($lblDesc)

$lblPath = New-Object System.Windows.Forms.Label
$lblPath.Text = "选择安装位置："
$lblPath.Location = New-Object System.Drawing.Point(22, 82)
$lblPath.AutoSize = $true
$form.Controls.Add($lblPath)

$txtPath = New-Object System.Windows.Forms.TextBox
$txtPath.Text = Get-DefaultInstallDir
$txtPath.Location = New-Object System.Drawing.Point(22, 108)
$txtPath.Size = New-Object System.Drawing.Size(470, 28)
$form.Controls.Add($txtPath)

$btnBrowse = New-Object System.Windows.Forms.Button
$btnBrowse.Text = "浏览..."
$btnBrowse.Location = New-Object System.Drawing.Point(500, 106)
$btnBrowse.Size = New-Object System.Drawing.Size(84, 30)
$btnBrowse.Add_Click({
    $picked = Select-InstallFolder $txtPath.Text
    if ($picked) { $txtPath.Text = $picked }
})
$form.Controls.Add($btnBrowse)

$chkDesktop = New-Object System.Windows.Forms.CheckBox
$chkDesktop.Text = "创建桌面快捷方式"
$chkDesktop.Checked = $true
$chkDesktop.Location = New-Object System.Drawing.Point(24, 148)
$chkDesktop.AutoSize = $true
$form.Controls.Add($chkDesktop)

$chkMenu = New-Object System.Windows.Forms.CheckBox
$chkMenu.Text = "添加到开始菜单"
$chkMenu.Checked = $true
$chkMenu.Location = New-Object System.Drawing.Point(200, 148)
$chkMenu.AutoSize = $true
$form.Controls.Add($chkMenu)

$chkAutoPy = New-Object System.Windows.Forms.CheckBox
$chkAutoPy.Text = "缺少 64 位 Python 3.9+ 时自动通过 winget 安装"
$chkAutoPy.Checked = $true
$chkAutoPy.Location = New-Object System.Drawing.Point(24, 176)
$chkAutoPy.AutoSize = $true
$form.Controls.Add($chkAutoPy)

$chkJlinkPkg = New-Object System.Windows.Forms.CheckBox
$chkJlinkPkg.Text = "安装真机依赖包 (pylink-square)"
$chkJlinkPkg.Checked = $true
$chkJlinkPkg.Location = New-Object System.Drawing.Point(340, 176)
$chkJlinkPkg.AutoSize = $true
$form.Controls.Add($chkJlinkPkg)

$chkMirror = New-Object System.Windows.Forms.CheckBox
$chkMirror.Text = "使用国内 PyPI 镜像加速 (清华源，失败自动回退官方源)"
$chkMirror.Checked = $true
$chkMirror.Location = New-Object System.Drawing.Point(24, 204)
$chkMirror.AutoSize = $true
$form.Controls.Add($chkMirror)

$jlFound = Find-JLinkDriver
$lblJlink = New-Object System.Windows.Forms.Label
$lblJlink.Location = New-Object System.Drawing.Point(22, 236)
$lblJlink.Size = New-Object System.Drawing.Size(435, 36)
if ($jlFound) {
    $lblJlink.Text = "SEGGER J-Link 驱动：已检测到 ($jlFound)"
    $lblJlink.ForeColor = [System.Drawing.Color]::FromArgb(20, 120, 50)
} else {
    $lblJlink.Text = "SEGGER J-Link 驱动：暂未检测到（使用 J-Link 真机前请点击右侧下载）"
    $lblJlink.ForeColor = [System.Drawing.Color]::FromArgb(180, 90, 20)
}
$form.Controls.Add($lblJlink)

$btnDlJlink = New-Object System.Windows.Forms.Button
$btnDlJlink.Text = "下载 J-Link 驱动"
$btnDlJlink.Location = New-Object System.Drawing.Point(464, 236)
$btnDlJlink.Size = New-Object System.Drawing.Size(120, 30)
$btnDlJlink.Add_Click({ Start-Process $JLinkUrl })
$form.Controls.Add($btnDlJlink)

$progress = New-Object System.Windows.Forms.ProgressBar
$progress.Location = New-Object System.Drawing.Point(22, 280)
$progress.Size = New-Object System.Drawing.Size(562, 18)
$progress.Minimum = 0
$progress.Maximum = 100
$form.Controls.Add($progress)

$txtLog = New-Object System.Windows.Forms.TextBox
$txtLog.Multiline = $true
$txtLog.ReadOnly = $true
$txtLog.ScrollBars = "Vertical"
$txtLog.Location = New-Object System.Drawing.Point(22, 308)
$txtLog.Size = New-Object System.Drawing.Size(562, 134)
$txtLog.Font = New-Object System.Drawing.Font("Consolas", 9)
$form.Controls.Add($txtLog)

$chkLaunch = New-Object System.Windows.Forms.CheckBox
$chkLaunch.Text = "安装完成后立即启动 Live Debug"
$chkLaunch.Checked = $true
$chkLaunch.Location = New-Object System.Drawing.Point(22, 456)
$chkLaunch.AutoSize = $true
$form.Controls.Add($chkLaunch)

$btnCancel = New-Object System.Windows.Forms.Button
$btnCancel.Text = "取消"
$btnCancel.Location = New-Object System.Drawing.Point(398, 454)
$btnCancel.Size = New-Object System.Drawing.Size(88, 32)
$btnCancel.Add_Click({
    if ($script:IsInstalling) {
        $script:CancelRequested = $true
        $btnCancel.Enabled = $false
        $btnCancel.Text = "取消中..."
        Write-Log "正在请求取消安装，请稍候..."
    } else {
        $form.Close()
    }
})
$form.Controls.Add($btnCancel)

$btnInstall = New-Object System.Windows.Forms.Button
$btnInstall.Text = "开始安装"
$btnInstall.Location = New-Object System.Drawing.Point(496, 454)
$btnInstall.Size = New-Object System.Drawing.Size(88, 32)
$btnInstall.BackColor = [System.Drawing.Color]::FromArgb(37, 99, 235)
$btnInstall.ForeColor = [System.Drawing.Color]::White
$btnInstall.FlatStyle = "Flat"
$form.Controls.Add($btnInstall)

$form.Add_FormClosing({
    param($sender, $e)
    if ($script:IsInstalling) {
        $script:CancelRequested = $true
        if ($script:ActiveProc -and -not $script:ActiveProc.HasExited) {
            try { $script:ActiveProc.Kill() } catch {}
        }
        if ($script:ActiveWebClient) {
            try { $script:ActiveWebClient.CancelAsync() } catch {}
        }
    }
})

function Write-Log([string]$msg, [int]$pct = -1) {
    if ($msg -ne "") {
        $txtLog.AppendText("$msg`r`n")
    }
    if ($pct -ge 0) {
        $progress.Value = [Math]::Min(100, [Math]::Max(0, $pct))
    }
    [System.Windows.Forms.Application]::DoEvents()
}

function Set-ControlsEnabled([bool]$enabled) {
    $btnInstall.Enabled = $enabled
    $btnBrowse.Enabled = $enabled
    $txtPath.Enabled = $enabled
    $chkDesktop.Enabled = $enabled
    $chkMenu.Enabled = $enabled
    $chkAutoPy.Enabled = $enabled
    $chkJlinkPkg.Enabled = $enabled
    $chkMirror.Enabled = $enabled
}

function Invoke-LoggedProcess {
    param(
        [string]$FilePath,
        [string[]]$Arguments,
        [string]$WorkingDirectory = "",
        [int]$HeartbeatBasePct = -1,
        [int]$HeartbeatMaxPct = -1
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = (($Arguments | ForEach-Object { Format-WinArg $_ }) -join " ")
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1"
    $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
    $psi.EnvironmentVariables["PIP_NO_INPUT"] = "1"

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $cap = New-Object LiveDebugProcCapture
    $cap.Attach($proc)
    if (-not $proc.Start()) {
        throw "无法启动进程: $FilePath"
    }
    $script:ActiveProc = $proc
    $proc.BeginOutputReadLine()
    $proc.BeginErrorReadLine()

    $curPct = if ($HeartbeatBasePct -ge 0) { $HeartbeatBasePct } else { $progress.Value }
    $lastBeat = [DateTime]::UtcNow

    try {
        while (-not $proc.HasExited) {
            if ($script:CancelRequested) {
                try { $proc.Kill() } catch {}
                throw "安装已取消。"
            }
            $line = $null
            $n = 0
            while ($n -lt 80 -and $cap.Lines.TryDequeue([ref]$line)) {
                $n++
                $trimmed = $line.TrimEnd()
                if ($trimmed -ne "") {
                    $txtLog.AppendText("  $trimmed`r`n")
                    if ($HeartbeatMaxPct -gt $curPct -and ($trimmed -match "^(Collecting|Downloading|Using cached|Installing|Building|Successfully)")) {
                        $curPct = [Math]::Min($HeartbeatMaxPct, $curPct + 1)
                        $progress.Value = $curPct
                    }
                }
            }
            if ($HeartbeatMaxPct -gt $curPct -and (([DateTime]::UtcNow - $lastBeat).TotalMilliseconds -ge 2500)) {
                $curPct = [Math]::Min($HeartbeatMaxPct, $curPct + 1)
                $progress.Value = $curPct
                $lastBeat = [DateTime]::UtcNow
            }
            [System.Windows.Forms.Application]::DoEvents()
            Start-Sleep -Milliseconds 45
        }
        $proc.WaitForExit()
        $line = $null
        while ($cap.Lines.TryDequeue([ref]$line)) {
            $trimmed = $line.TrimEnd()
            if ($trimmed -ne "") {
                $txtLog.AppendText("  $trimmed`r`n")
            }
        }
        [System.Windows.Forms.Application]::DoEvents()
        if ($script:CancelRequested) {
            throw "安装已取消。"
        }
        return $proc.ExitCode
    } finally {
        $script:ActiveProc = $null
        try { $proc.Dispose() } catch {}
    }
}

function Invoke-WebDownloadAsync([string]$Url, [string]$OutFile, [int]$BasePct, [int]$MaxPct) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $wc = New-Object System.Net.WebClient
    $wc.Headers.Add("User-Agent", "LiveDebug-Installer/1.0")
    $script:ActiveWebClient = $wc
    $curPct = $BasePct
    $lastTick = [DateTime]::UtcNow
    try {
        $task = $wc.DownloadFileTaskAsync($Url, $OutFile)
        while (-not $task.IsCompleted) {
            if ($script:CancelRequested) {
                $wc.CancelAsync()
                throw "安装已取消。"
            }
            if ($MaxPct -gt $curPct -and (([DateTime]::UtcNow - $lastTick).TotalMilliseconds -ge 400)) {
                $curPct = [Math]::Min($MaxPct, $curPct + 1)
                $progress.Value = $curPct
                $lastTick = [DateTime]::UtcNow
            }
            [System.Windows.Forms.Application]::DoEvents()
            Start-Sleep -Milliseconds 50
        }
        if ($task.IsFaulted) {
            if ($task.Exception -and $task.Exception.InnerException) {
                throw $task.Exception.InnerException
            }
            throw "下载源码包失败。"
        }
        if ($task.IsCanceled -or $script:CancelRequested) {
            throw "安装已取消。"
        }
    } finally {
        $script:ActiveWebClient = $null
        try { $wc.Dispose() } catch {}
    }
}

$btnInstall.Add_Click({
    $targetDir = $txtPath.Text.Trim()
    if (-not $targetDir) {
        [System.Windows.Forms.MessageBox]::Show("请先选择安装目录。", "提示")
        return
    }

    $script:IsInstalling = $true
    $script:CancelRequested = $false
    Set-ControlsEnabled $false
    $btnCancel.Enabled = $true
    $btnCancel.Text = "取消"

    try {
        Write-Log "目标目录: $targetDir" 6

        # 1. Find or install 64-bit Python 3.9+
        $pyExe = Find-PythonExe
        if (-not $pyExe -and $chkAutoPy.Checked) {
            $winget = Get-Command "winget" -ErrorAction SilentlyContinue
            if ($winget) {
                Write-Log "未检测到 64 位 Python 3.9+，正在通过 winget 安装 Python 3.12..." 12
                $rcWinget = Invoke-LoggedProcess -FilePath "winget" -Arguments @(
                    "install", "--id", "Python.Python.3.12", "-e",
                    "--accept-package-agreements", "--accept-source-agreements"
                ) -HeartbeatBasePct 12 -HeartbeatMaxPct 20
                if ($rcWinget -ne 0) {
                    Write-Log "winget 返回退出码 $rcWinget，尝试继续检索 Python..."
                }
                $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
                $pyExe = Find-PythonExe
            }
        }
        if (-not $pyExe) {
            if ($script:Skipped32BitPy) {
                throw "仅检测到 32 位 Python，LiveDebug 依赖的 PySide6 仅支持 64 位 Windows。请安装 64 位 Python 3.9+ 后重试。"
            }
            throw "未找到 64 位 Python 3.9+。请先从 https://www.python.org/downloads/ 安装（勾选 Add python.exe to PATH）后重试。"
        }
        Write-Log "使用 Python: $pyExe" 22

        # 2. Populate files (copy local source or download latest archive from GitHub)
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
        if ($ResolvedSource) {
            if ($ResolvedSource -ne (Resolve-Path $targetDir).Path) {
                Write-Log "正在复制程序文件到安装目录..." 32
                foreach ($item in @("live_debug", "assets", "packaging", "installer", "main.py", "pyproject.toml", "README.md", "README_zh.md", "LICENSE", "install_desktop.py", "install_wizard.py", "Install-LiveDebug.bat")) {
                    if ($script:CancelRequested) { throw "安装已取消。" }
                    $sp = Join-Path $ResolvedSource $item
                    $dp = Join-Path $targetDir $item
                    if (Test-Path $sp) {
                        if (Test-Path $dp -PathType Container) { Remove-Item $dp -Recurse -Force }
                        Copy-Item -Path $sp -Destination $dp -Recurse -Force
                    }
                    [System.Windows.Forms.Application]::DoEvents()
                }
            }
        } else {
            $tmpZip = Join-Path $env:TEMP ("LiveDebug_" + [Guid]::NewGuid().ToString("N") + ".zip")
            $tmpExt = Join-Path $env:TEMP ("LiveDebugExt_" + [Guid]::NewGuid().ToString("N"))
            Write-Log "正在从 SUT-DTS/LiveDebug 下载最新源码包..." 26
            Invoke-WebDownloadAsync -Url $ZipUrl -OutFile $tmpZip -BasePct 26 -MaxPct 40
            Write-Log "正在解压安装文件..." 42
            Expand-Archive -Path $tmpZip -DestinationPath $tmpExt -Force
            $inner = Get-ChildItem $tmpExt -Directory | Select-Object -First 1
            if (-not $inner) { throw "源码包解压异常。" }
            Get-ChildItem $inner.FullName -Force | ForEach-Object {
                if ($script:CancelRequested) { throw "安装已取消。" }
                $dest = Join-Path $targetDir $_.Name
                if (Test-Path $dest -PathType Container) { Remove-Item $dest -Recurse -Force }
                Copy-Item -Path $_.FullName -Destination $dest -Recurse -Force
                [System.Windows.Forms.Application]::DoEvents()
            }
            Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue
            Remove-Item $tmpExt -Recurse -Force -ErrorAction SilentlyContinue
        }

        # 3. Create venv + install dependencies with live streaming output
        $venvDir = Join-Path $targetDir ".venv"
        $venvPy = Join-Path $venvDir "Scripts\python.exe"
        if (-not (Test-Path $venvPy)) {
            Write-Log "正在创建独立运行环境 (.venv)..." 48
            $rcVenv = Invoke-LoggedProcess -FilePath $pyExe -Arguments @("-m", "venv", $venvDir) -WorkingDirectory $targetDir -HeartbeatBasePct 48 -HeartbeatMaxPct 56
            if ($rcVenv -ne 0 -or -not (Test-Path $venvPy)) { throw "创建 .venv 失败。" }
        }

        & $venvPy -c "import pip; p=tuple(int(x) for x in pip.__version__.split('.')[:2]); raise SystemExit(0 if p >= (22, 0) else 1)" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Log "检测到旧版 pip，正在按需升级 pip..." 58
            $upArgs = @("-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade", "pip")
            if ($chkMirror.Checked) {
                $rcUp = Invoke-LoggedProcess -FilePath $venvPy -Arguments ($upArgs + @("-i", $TsinghuaMirror, "--trusted-host", $TsinghuaHost)) -WorkingDirectory $targetDir -HeartbeatBasePct 58 -HeartbeatMaxPct 62
                if ($rcUp -ne 0) {
                    Write-Log "镜像升级 pip 失败，回退官方 PyPI 源..."
                    [void](Invoke-LoggedProcess -FilePath $venvPy -Arguments $upArgs -WorkingDirectory $targetDir -HeartbeatBasePct 58 -HeartbeatMaxPct 62)
                }
            } else {
                [void](Invoke-LoggedProcess -FilePath $venvPy -Arguments $upArgs -WorkingDirectory $targetDir -HeartbeatBasePct 58 -HeartbeatMaxPct 62)
            }
        }

        $extraSpec = if ($chkJlinkPkg.Checked) { ".[jlink]" } else { "." }
        $basePipArgs = @("-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--timeout", "30", "--retries", "3", "-e", $extraSpec)
        $rcPip = 1
        if ($chkMirror.Checked) {
            Write-Log "正在安装依赖（PySide6 / numpy / scipy / pyelftools），使用清华 PyPI 镜像..." 64
            $rcPip = Invoke-LoggedProcess -FilePath $venvPy -Arguments ($basePipArgs + @("-i", $TsinghuaMirror, "--trusted-host", $TsinghuaHost)) -WorkingDirectory $targetDir -HeartbeatBasePct 64 -HeartbeatMaxPct 88
            if ($rcPip -ne 0 -and -not $script:CancelRequested) {
                Write-Log "国内镜像安装失败，正在自动回退官方 PyPI 源重试..." 66
                $rcPip = Invoke-LoggedProcess -FilePath $venvPy -Arguments $basePipArgs -WorkingDirectory $targetDir -HeartbeatBasePct 66 -HeartbeatMaxPct 88
            }
        } else {
            Write-Log "正在安装依赖（PySide6 / numpy / scipy / pyelftools）..." 64
            $rcPip = Invoke-LoggedProcess -FilePath $venvPy -Arguments $basePipArgs -WorkingDirectory $targetDir -HeartbeatBasePct 64 -HeartbeatMaxPct 88
        }
        if ($rcPip -ne 0) {
            throw "pip 安装依赖失败，请检查网络连接或上方日志详情。"
        }

        # 4. Generate Launchers, Shortcuts & Uninstaller via install_wizard.py helpers
        Write-Log "正在生成启动入口、快捷方式与卸载脚本..." 92
        $wizArgs = @(
            (Join-Path $targetDir "install_wizard.py"),
            "--prefix", $targetDir,
            "--no-venv",
            "--yes"
        )
        if (-not $chkDesktop.Checked) {
            $wizArgs += "--no-desktop"
        }
        if (-not $chkMenu.Checked) {
            $wizArgs += "--no-start-menu"
        }
        $rcWiz = Invoke-LoggedProcess -FilePath $venvPy -Arguments $wizArgs -WorkingDirectory $targetDir -HeartbeatBasePct 92 -HeartbeatMaxPct 98
        if ($rcWiz -ne 0) {
            throw "生成启动快捷方式失败。"
        }

        Write-Log "安装成功！位置：$targetDir" 100
        [System.Windows.Forms.MessageBox]::Show("Live Debug 已安装至：`n$targetDir`n`n可通过桌面快捷方式「Live Debug」直接启动。", "安装完成") | Out-Null
        if ($chkLaunch.Checked) {
            $vbs = Join-Path $targetDir "Launch-LiveDebug.vbs"
            if (Test-Path $vbs) { Start-Process "wscript.exe" -ArgumentList "`"$vbs`"" }
        }
        $script:IsInstalling = $false
        $form.Close()
    } catch {
        $msg = $_.Exception.Message
        Write-Log "提示：$msg"
        if ($script:CancelRequested -or $msg -eq "安装已取消。") {
            [System.Windows.Forms.MessageBox]::Show("安装已取消。", "已取消", "OK", "Information") | Out-Null
        } else {
            [System.Windows.Forms.MessageBox]::Show("安装失败：`n$msg", "安装错误", "OK", "Error") | Out-Null
        }
    } finally {
        $script:IsInstalling = $false
        $script:CancelRequested = $false
        $btnCancel.Text = "取消"
        $btnCancel.Enabled = $true
        Set-ControlsEnabled $true
    }
})

[void]$form.ShowDialog()
