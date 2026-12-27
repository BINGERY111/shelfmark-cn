<#
.SYNOPSIS
    一键更新版本号、提交推送到 GitHub 并触发自动编译发布 OTA 新版 Shelfmark.exe。
.EXAMPLE
    .\scripts\publish_release.ps1 1.0.1 "修复若干问题，优化中文检索与下载速度"
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Version,

    [Parameter(Mandatory = $false, Position = 1)]
    [string]$Notes = "日常优化与问题修复"
)

$ErrorActionPreference = "Stop"
$CleanVer = $Version.Trim().TrimStart("v", "V")
if ($CleanVer -notmatch '^\d+\.\d+\.\d+([-.][A-Za-z0-9.]+)?$') {
    Write-Error "版本号格式无效：$Version（示例：1.0.1 或 1.1.0）"
    exit 1
}

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

$OtaFile = Join-Path $RepoRoot "shelfmark\core\ota.py"
$Content = Get-Content -Path $OtaFile -Raw -Encoding UTF8
$Updated = [regex]::Replace($Content, 'APP_VERSION\s*=\s*"[^"]+"', "APP_VERSION = `"$CleanVer`"", 1)
Set-Content -Path $OtaFile -Value $Updated -Encoding UTF8 -NoNewline

Write-Host "已将 APP_VERSION 更新为 v$CleanVer" -ForegroundColor Green

git add shelfmark/core/ota.py
$Status = git status --porcelain
if ($Status) {
    git commit -m "chore(release): bump version to v$CleanVer"
}

$Tag = "v$CleanVer"
git tag -a $Tag -m "Shelfmark $Tag`n`n$Notes"
git push origin main
git push origin $Tag

Write-Host ""
Write-Host "已推送 $Tag 到 GitHub！GitHub Actions 将自动编译 Shelfmark.exe 并发布 Release。" -ForegroundColor Cyan
Write-Host "所有用户重启或点击「检查更新」后即可收到 v$CleanVer 的 OTA 升级提示。" -ForegroundColor Cyan
