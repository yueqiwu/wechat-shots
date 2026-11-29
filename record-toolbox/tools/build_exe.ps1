# 打包「笔录工具箱」为 Windows 可分发目录（PyInstaller onedir）。
# 用法： powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_exe.ps1
# 产物： dist\笔录工具箱\笔录工具箱.exe （目录整体可分发）
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[1/3] 生成图标 ..."
python tools\make_icon.py | Out-Null

Write-Host "[2/3] PyInstaller 打包 ..."
if (Test-Path build) { Remove-Item build -Recurse -Force }
if (Test-Path dist) { Remove-Item dist -Recurse -Force }

$args = @(
  "-m", "PyInstaller",
  "--noconfirm", "--clean",
  "--windowed", "--onedir",
  "--name", "笔录工具箱",
  "--version-file", "assets\version_info.txt",
  "--noupx",
  "--icon", "assets\icon.ico",
  "--add-data", "web;web",
  "--add-data", "assets;assets",
  "--add-data", "adb;adb",
  "--collect-all", "webview",
  "--hidden-import", "clr",
  "--hidden-import", "webview.platforms.winforms",
  "--hidden-import", "webview.platforms.edgechromium",
  # pypdf 的可选依赖（PIL 用于图像提取、cryptography/pycryptodome 用于加密 PDF）
  # 本项目只解析未加密的交易明细 PDF，排除以减小安装包体积。
  "--exclude-module", "PIL",
  "--exclude-module", "cryptography",
  "--exclude-module", "Crypto",
  "--exclude-module", "bcrypt",
  "run.py"
)
& python @args
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败，退出码 $LASTEXITCODE" }

$exe = Join-Path $root "dist\笔录工具箱\笔录工具箱.exe"
if (!(Test-Path $exe)) { throw "未找到产物：$exe" }

Write-Host "[3/3] 校验产物 ..."
$size = (Get-ChildItem (Join-Path $root "dist\笔录工具箱") -Recurse -File | Measure-Object Length -Sum).Sum
Write-Host ("完成：{0}（目录共 {1:N1} MB）" -f $exe, ($size / 1MB))
Get-ChildItem (Join-Path $root "dist\笔录工具箱") | Select-Object Name | Format-Table -AutoSize
exit 0
