param(
    [switch]$SkipFrontendBuild,
    [switch]$RequireInstaller
)

$ErrorActionPreference = "Stop"

$Root = (Get-Location).Path
$FrontendDir = Join-Path $Root "frontend"
$FrontendIndex = Join-Path $FrontendDir "dist\index.html"
$DistDir = Join-Path $Root "dist\BidGuard"
$ReleaseDir = Join-Path $Root "release"

# Read APP_VERSION from backend/config.py so all artifacts stay in sync
$ConfigPy = Get-Content (Join-Path $Root "backend\config.py") -Raw -Encoding UTF8
$VersionMatch = [regex]::Match($ConfigPy, 'APP_VERSION\s*:\s*str\s*=\s*"([^"]+)"')
$AppVersion = if ($VersionMatch.Success) { $VersionMatch.Groups[1].Value } else { "0.9.0" }
$ZipName = "BidGuard-v$AppVersion-Windows-x64.zip"
$InstallerName = "BidGuard-v$AppVersion-Setup-x64.exe"
$ZipPath = Join-Path $ReleaseDir $ZipName
$InstallerPath = Join-Path $ReleaseDir $InstallerName
Write-Host "==> Packaging BidGuard v$AppVersion for Windows x64..."

if (-not $SkipFrontendBuild) {
    Write-Host "==> Building Frontend SPA..."
    Push-Location $FrontendDir
    try {
        npm ci
        if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
        npm run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build failed" }
    }
    finally {
        Pop-Location
    }
}

if (-not (Test-Path $FrontendIndex)) {
    throw "Frontend production bundle missing at $FrontendIndex"
}

Write-Host "==> Generating Windows Icon..."
python (Join-Path $Root "packaging\generate_icon.py") (Join-Path $Root "build\bidguard.ico")
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed" }

Write-Host "==> Cleaning Previous Build & Release Outputs..."
if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
if (Test-Path $ReleaseDir) {
    Get-ChildItem -Path (Join-Path $ReleaseDir "*") -Include "BidGuard-*.zip*", "BidGuard-*.exe*" -File -ErrorAction SilentlyContinue | Remove-Item -Force
}
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

Write-Host "==> Packaging BidGuard.exe with PyInstaller (--onedir)..."
python -m PyInstaller --noconfirm --clean (Join-Path $Root "packaging\bidguard.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$ExePath = Join-Path $DistDir "BidGuard.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected executable not found at $ExePath"
}

Write-Host "==> Smoke-testing Standalone BidGuard.exe (--self-test)..."
$TempData = Join-Path $Root "build\selftest_data"
$SelfTestJson = Join-Path $Root "build\selftest.json"
if (Test-Path $TempData) { Remove-Item -Recurse -Force $TempData }
if (Test-Path $SelfTestJson) { Remove-Item -Force $SelfTestJson }
New-Item -ItemType Directory -Force -Path $TempData | Out-Null

$env:BIDGUARD_DATA_DIR = $TempData
try {
    $proc = Start-Process -FilePath $ExePath -ArgumentList @("--self-test", "--self-test-out", $SelfTestJson) -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "BidGuard.exe --self-test exited with code $($proc.ExitCode)"
    }
}
finally {
    Remove-Item Env:BIDGUARD_DATA_DIR -ErrorAction SilentlyContinue
}

if (-not (Test-Path $SelfTestJson)) {
    throw "Self-test JSON report missing at $SelfTestJson"
}
$SelfTestResult = Get-Content $SelfTestJson -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $SelfTestResult.ok -or -not $SelfTestResult.setup_gate_verified) {
    throw "BidGuard.exe self-test reported failure: $($SelfTestResult | ConvertTo-Json -Compress)"
}

$BundledData = Join-Path $DistDir "data"
if (Test-Path $BundledData) {
    Remove-Item -Recurse -Force $BundledData
}

Write-Host "==> Writing Quick-Start Guide (使用说明.txt)..."
$GuideLines = @(
    "标书智检 (BidGuard v$AppVersion) Windows 独立桌面版 使用说明",
    "========================================================",
    "1. 安装版（推荐）：双击 $InstallerName 按向导安装（无需管理员权限），安装完成后通过桌面快捷方式即可直接打开。",
    "2. 绿色免安装版：将 $ZipName 完整解压至任意本地目录，再双击 BidGuard.exe 启动（请勿在压缩包预览窗口直接双击）。",
    "3. 单一应用窗口：程序打开后仅呈现唯一的主应用窗口（无独立控制台或后台状态小窗），关闭主窗口即自动安全退出服务。",
    "4. 首次启动（必填配置）：软件打开后将自动进入初始化配置页面，请依次完成：",
    "   - 第一步「配置 API」：选择您的模型供应商（或自定义兼容网关），填写 Base URL 与 API Key，可一键拉取模型并测试连接；",
    "   - 第二步「选择模型」：为主控规划、文本核查、视觉验图（可选）与报告总装绑定模型后，点击「完成配置并进入工作台」。",
    "5. 数据存储：绿色版数据存于同级 data\ 目录；安装版数据存于 %LOCALAPPDATA%\BidGuard\data，升级重装均保留历史项目与配置。",
    "6. 零环境依赖：软件已内置全部运行环境，无需额外安装 Python、Node.js 或运行库。"
)
$GuideText = ($GuideLines -join "`r`n") + "`r`n"
[System.IO.File]::WriteAllText((Join-Path $DistDir "使用说明.txt"), $GuideText, [System.Text.UTF8Encoding]::new($true))

Write-Host "==> Creating Portable Release Zip Archive: $ZipPath"
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $DistDir,
    $ZipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $true
)

$ZipHashHex = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$ZipPath.sha256", "$ZipHashHex  $ZipName`n", [System.Text.UTF8Encoding]::new($false))

# Build single-file Windows graphical installer (BidGuard-vX.Y.Z-Setup-x64.exe) via Inno Setup 6
$IsccExe = $null
$IsccCmd = Get-Command iscc -ErrorAction SilentlyContinue
if ($IsccCmd) {
    $IsccExe = $IsccCmd.Source
}
else {
    foreach ($cand in @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
        "${env:LocalAppData}\Programs\Inno Setup 6\ISCC.exe"
    )) {
        if ($cand -and (Test-Path $cand)) {
            $IsccExe = $cand
            break
        }
    }
}

if ($IsccExe) {
    Write-Host "==> Building Single-File Windows Installer via Inno Setup: $IsccExe"
    $MarkerDir = Join-Path $Root "build\installer_marker"
    New-Item -ItemType Directory -Force -Path $MarkerDir | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $MarkerDir ".installed"), "installed=$AppVersion`n", [System.Text.UTF8Encoding]::new($false))

    # Ensure UTF-8 BOM on .iss so Inno Setup renders Chinese messages cleanly on any Windows locale
    $IssSource = Join-Path $Root "packaging\bidguard.iss"
    $IssBuilt = Join-Path $Root "build\bidguard.utf8bom.iss"
    $IssText = Get-Content $IssSource -Raw -Encoding UTF8
    [System.IO.File]::WriteAllText($IssBuilt, $IssText, [System.Text.UTF8Encoding]::new($true))

    & $IsccExe "/DAppVersion=$AppVersion" $IssBuilt
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed with exit code $LASTEXITCODE" }
    if (-not (Test-Path $InstallerPath)) {
        throw "Expected installer executable not found at $InstallerPath"
    }

    $SetupHashHex = (Get-FileHash -Path $InstallerPath -Algorithm SHA256).Hash.ToLowerInvariant()
    [System.IO.File]::WriteAllText("$InstallerPath.sha256", "$SetupHashHex  $InstallerName`n", [System.Text.UTF8Encoding]::new($false))
    Write-Host "==> Windows installer built successfully: $InstallerPath"
}
elseif ($RequireInstaller) {
    throw "Inno Setup (ISCC.exe) not found, but -RequireInstaller was specified."
}
else {
    Write-Warning "Inno Setup (ISCC.exe) not found; skipped $InstallerName generation."
}

Write-Host "==> Windows standalone packages ready in $ReleaseDir"
