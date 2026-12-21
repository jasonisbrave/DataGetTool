# 构建 DataGetTool 便携版（仅生成便携 zip，不生成安装包）
# 产物：dist\DataGetTool-<version>-portable.zip
param([switch]$SkipBuild)

$ErrorActionPreference = 'Stop'
$desktop = $PSScriptRoot
$root = Split-Path $desktop -Parent
$config = Get-Content (Join-Path $desktop 'src-tauri\tauri.conf.json') -Raw | ConvertFrom-Json
$version = $config.version
$cargo = Join-Path $env:USERPROFILE '.cargo\bin\cargo.exe'
if (-not (Test-Path $cargo)) { $cargo = 'cargo' }

if (-not $SkipBuild) {
  Push-Location (Join-Path $root 'rust')
  try {
    & $cargo build --release
    if ($LASTEXITCODE -ne 0) { throw 'Rust sidecar 构建失败' }
  } finally { Pop-Location }
  Push-Location (Join-Path $desktop 'src-tauri')
  try {
    & $cargo build --release
    if ($LASTEXITCODE -ne 0) { throw 'Tauri 桌面版构建失败' }
  } finally { Pop-Location }
}

$mainExe = Join-Path $desktop 'src-tauri\target\release\datagettool-desktop.exe'
$sidecar = Join-Path $root 'rust\target\release\datagettool.exe'
foreach ($file in @($mainExe, $sidecar)) {
  if (-not (Test-Path $file)) { throw "缺少构建产物：$file" }
}

$dist = Join-Path $root 'dist'
$stageName = "DataGetTool-$version-portable"
$stage = Join-Path $dist $stageName
$zip = Join-Path $dist "$stageName.zip"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force -Path (Join-Path $stage 'rust') | Out-Null
Copy-Item $mainExe (Join-Path $stage 'DataGetTool.exe')
Copy-Item $sidecar (Join-Path $stage 'rust\datagettool.exe')
$readme = @"
DataGetTool $version 便携版

运行：解压后双击 DataGetTool.exe。
要求：系统需安装 WebView2 运行时。
数据库功能依赖：SQL Server ODBC Driver 17/18（读取备份头）、sqlcmd.exe（SQL Server 还原）、psql.exe / pg_restore.exe（PostgreSQL 还原，自动在 PostgreSQL 安装目录和 PATH 中查找）。
覆盖同名库：SQL Server 仅在备份文件与旧库文件一一对应时原地覆盖，其余情况先还原成临时库、成功后再替换旧库；PostgreSQL 覆盖一律先还原成临时库。替换完成后原有数据无法恢复。
设置与还原记录保存在解压后的 rust 文件夹（DataGetTool-settings.json、DataGetTool-restored.json），密码默认不保存，勾选「记住密码」后用当前 Windows 账号加密保存；删除整个解压文件夹即可清理残留。
"@
Set-Content -Path (Join-Path $stage '使用说明.txt') -Value $readme -Encoding UTF8
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zip -Force
Write-Host "便携版已生成：$zip"
