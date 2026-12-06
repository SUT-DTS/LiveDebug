param(
    [string]$SourceDir = ""
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$ZipUrl = "https://codeload.github.com/SUT-DTS/LiveDebug/zip/refs/heads/main"
$JLinkUrl = "https://www.segger.com/downloads/jlink/"

function Get-DefaultInstallDir {
    if (Test-Path "D:\") {
        return "D:\LiveDebug"
    }
    return Join-Path $env:LOCALAPPDATA "Programs\LiveDebug"
}

function Find-PythonExe {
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
    foreach ($base in @($env:USERPROFILE, $env:LOCALAPPDATA)) {
        foreach ($sub in @("anaconda3\python.exe", "miniconda3\python.exe", "miniforge3\python.exe")) {
            $candidates.Add((Join-Path $base $sub))
        }
    }
    foreach ($c in $candidates) {
        if (-not $c -or -not (Test-Path $c)) { continue }
        if ($c -like "*WindowsApps\python.exe") { continue }
        try {
            $verOk = & $c -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { return $c }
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
$form.Size = New-Object System.Drawing.Size(620, 520)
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
$lblDesc.Text = "免改固件的 J-Link 实时变量波形与 3D 姿态调试工具 · 安装后支持软件内自动更新"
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
$chkAutoPy.Text = "缺少 Python 3.9+ 时自动通过 winget 安装"
$chkAutoPy.Checked = $true
$chkAutoPy.Location = New-Object System.Drawing.Point(24, 176)
$chkAutoPy.AutoSize = $true
$form.Controls.Add($chkAutoPy)

$chkJlinkPkg = New-Object System.Windows.Forms.CheckBox
$chkJlinkPkg.Text = "安装真机依赖包 (pylink-square)"
$chkJlinkPkg.Checked = $true
$chkJlinkPkg.Location = New-Object System.Drawing.Point(330, 176)
$chkJlinkPkg.AutoSize = $true
$form.Controls.Add($chkJlinkPkg)

$jlFound = Find-JLinkDriver
$lblJlink = New-Object System.Windows.Forms.Label
$lblJlink.Location = New-Object System.Drawing.Point(22, 210)
$lblJlink.Size = New-Object System.Drawing.Size(435, 36)
if ($jlFound) {
    $lblJlink.Text = "SEGGER J-Link 驱动：已检测到 ($jlFound)"
    $lblJlink.ForeColor = [System.Drawing.Color]::FromArgb(20, 120, 50)
} else {
    $lblJlink.Text = "SEGGER J-Link 驱动：暂未检测到（连接真机前请点击右侧按钮下载安装）"
    $lblJlink.ForeColor = [System.Drawing.Color]::FromArgb(180, 90, 20)
}
$form.Controls.Add($lblJlink)

$btnDlJlink = New-Object System.Windows.Forms.Button
$btnDlJlink.Text = "下载 J-Link 驱动"
$btnDlJlink.Location = New-Object System.Drawing.Point(464, 210)
$btnDlJlink.Size = New-Object System.Drawing.Size(120, 30)
$btnDlJlink.Add_Click({ Start-Process $JLinkUrl })
$form.Controls.Add($btnDlJlink)

$progress = New-Object System.Windows.Forms.ProgressBar
$progress.Location = New-Object System.Drawing.Point(22, 254)
$progress.Size = New-Object System.Drawing.Size(562, 18)
$progress.Minimum = 0
$progress.Maximum = 100
$form.Controls.Add($progress)

$txtLog = New-Object System.Windows.Forms.TextBox
$txtLog.Multiline = $true
$txtLog.ReadOnly = $true
$txtLog.ScrollBars = "Vertical"
$txtLog.Location = New-Object System.Drawing.Point(22, 282)
$txtLog.Size = New-Object System.Drawing.Size(562, 132)
$txtLog.Font = New-Object System.Drawing.Font("Consolas", 9)
$form.Controls.Add($txtLog)

$chkLaunch = New-Object System.Windows.Forms.CheckBox
$chkLaunch.Text = "安装完成后立即启动 Live Debug"
$chkLaunch.Checked = $true
$chkLaunch.Location = New-Object System.Drawing.Point(22, 428)
$chkLaunch.AutoSize = $true
$form.Controls.Add($chkLaunch)

$btnCancel = New-Object System.Windows.Forms.Button
$btnCancel.Text = "取消"
$btnCancel.Location = New-Object System.Drawing.Point(398, 426)
$btnCancel.Size = New-Object System.Drawing.Size(88, 32)
$btnCancel.Add_Click({ $form.Close() })
$form.Controls.Add($btnCancel)

$btnInstall = New-Object System.Windows.Forms.Button
$btnInstall.Text = "开始安装"
$btnInstall.Location = New-Object System.Drawing.Point(496, 426)
$btnInstall.Size = New-Object System.Drawing.Size(88, 32)
$btnInstall.BackColor = [System.Drawing.Color]::FromArgb(37, 99, 235)
$btnInstall.ForeColor = [System.Drawing.Color]::White
$btnInstall.FlatStyle = "Flat"
$form.Controls.Add($btnInstall)

function Write-Log([string]$msg, [int]$pct = -1) {
    $txtLog.AppendText("$msg`r`n")
    if ($pct -ge 0) { $progress.Value = [Math]::Min(100, [Math]::Max(0, $pct)) }
    [System.Windows.Forms.Application]::DoEvents()
}

$btnInstall.Add_Click({
    $btnInstall.Enabled = $false
    $btnBrowse.Enabled = $false
    $txtPath.Enabled = $false
    $targetDir = $txtPath.Text.Trim()
    if (-not $targetDir) {
        [System.Windows.Forms.MessageBox]::Show("请先选择安装目录。", "提示")
        $btnInstall.Enabled = $true; $btnBrowse.Enabled = $true; $txtPath.Enabled = $true
        return
    }

    try {
        Write-Log "目标目录: $targetDir" 8

        # 1. Find or install Python 3.9+
        $pyExe = Find-PythonExe
        if (-not $pyExe -and $chkAutoPy.Checked) {
            $winget = Get-Command "winget" -ErrorAction SilentlyContinue
            if ($winget) {
                Write-Log "未检测到 Python 3.9+，正在通过 winget 安装 Python 3.12..." 14
                $p = Start-Process -FilePath "winget" -ArgumentList @("install", "--id", "Python.Python.3.12", "-e", "--accept-package-agreements", "--accept-source-agreements") -Wait -PassThru
                $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
                $pyExe = Find-PythonExe
            }
        }
        if (-not $pyExe) {
            throw "未找到 Python 3.9+。请先从 https://www.python.org/downloads/ 安装（勾选 Add python.exe to PATH）后重试。"
        }
        Write-Log "使用 Python: $pyExe" 22

        # 2. Populate files (copy local source or download latest archive from GitHub)
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
        if ($ResolvedSource) {
            if ($ResolvedSource -ne (Resolve-Path $targetDir).Path) {
                Write-Log "正在复制程序文件到安装目录..." 35
                foreach ($item in @("live_debug", "assets", "packaging", "installer", "main.py", "pyproject.toml", "README.md", "LICENSE", "install_desktop.py", "install_wizard.py")) {
                    $sp = Join-Path $ResolvedSource $item
                    $dp = Join-Path $targetDir $item
                    if (Test-Path $sp) {
                        if (Test-Path $dp -PathType Container) { Remove-Item $dp -Recurse -Force }
                        Copy-Item -Path $sp -Destination $dp -Recurse -Force
                    }
                }
            }
        } else {
            $tmpZip = Join-Path $env:TEMP ("LiveDebug_" + [Guid]::NewGuid().ToString("N") + ".zip")
            $tmpExt = Join-Path $env:TEMP ("LiveDebugExt_" + [Guid]::NewGuid().ToString("N"))
            Write-Log "正在从 SUT-DTS/LiveDebug 下载最新源码包..." 30
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri $ZipUrl -OutFile $tmpZip -UseBasicParsing
            Write-Log "正在解压安装文件..." 42
            Expand-Archive -Path $tmpZip -DestinationPath $tmpExt -Force
            $inner = Get-ChildItem $tmpExt -Directory | Select-Object -First 1
            if (-not $inner) { throw "源码包解压异常。" }
            Get-ChildItem $inner.FullName -Force | ForEach-Object {
                $dest = Join-Path $targetDir $_.Name
                if (Test-Path $dest -PathType Container) { Remove-Item $dest -Recurse -Force }
                Copy-Item -Path $_.FullName -Destination $dest -Recurse -Force
            }
            Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue
            Remove-Item $tmpExt -Recurse -Force -ErrorAction SilentlyContinue
        }

        # 3. Create venv + install dependencies via install_wizard.py --no-shortcut or directly
        $venvDir = Join-Path $targetDir ".venv"
        $venvPy = Join-Path $venvDir "Scripts\python.exe"
        if (-not (Test-Path $venvPy)) {
            Write-Log "正在创建独立运行环境 (.venv)..." 55
            & $pyExe -m venv $venvDir
            if ($LASTEXITCODE -ne 0) { throw "创建 .venv 失败。" }
        }
        Write-Log "正在安装依赖（PySide6 / numpy / scipy / pyelftools）..." 70
        & $venvPy -m pip install --upgrade pip --disable-pip-version-check | Out-Null
        $extraSpec = if ($chkJlinkPkg.Checked) { ".[jlink]" } else { "." }
        Push-Location $targetDir
        try {
            & $venvPy -m pip install --disable-pip-version-check -e $extraSpec
            if ($LASTEXITCODE -ne 0) { throw "pip 安装依赖失败，请检查网络连接。" }
        } finally {
            Pop-Location
        }

        # 4. Generate Launchers, Shortcuts & Uninstaller via install_wizard.py helpers
        Write-Log "正在生成启动入口、快捷方式与卸载脚本..." 90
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
        # Point generated launchers to .venv pythonw
        & $venvPy @wizArgs | Out-Null

        Write-Log "安装成功！位置：$targetDir" 100
        [System.Windows.Forms.MessageBox]::Show("Live Debug 已安装至：`n$targetDir`n`n可通过桌面快捷方式「Live Debug」直接启动。", "安装完成") | Out-Null
        if ($chkLaunch.Checked) {
            $vbs = Join-Path $targetDir "Launch-LiveDebug.vbs"
            if (Test-Path $vbs) { Start-Process "wscript.exe" -ArgumentList "`"$vbs`"" }
        }
        $form.Close()
    } catch {
        Write-Log "错误：$($_.Exception.Message)"
        [System.Windows.Forms.MessageBox]::Show("安装失败：`n$($_.Exception.Message)", "安装错误", "OK", "Error") | Out-Null
        $btnInstall.Enabled = $true
        $btnBrowse.Enabled = $true
        $txtPath.Enabled = $true
    }
})

[void]$form.ShowDialog()
