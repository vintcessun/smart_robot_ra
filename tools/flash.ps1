<#
.SYNOPSIS
    通过板载 J-Link 把固件烧进 RA8P1。

.DESCRIPTION
    参考工程用的是 Renesas Flash Programmer 3.24 的 rfp-cli，本机没装。
    这里退一步用 SEGGER J-Link Commander —— Keil 自带的那份 JLinkARM.dll
    里已经有 R7KA8P1 这颗器件（已核实），够用。

    板子只需要一根 USB 线接到核心板的 USB DEBUG / JDBG 口：板载 J-Link 同时
    供电、调试、烧录。

    烧完之后想看日志，用 tools\rtt.ps1。

.EXAMPLE
    powershell -File tools\flash.ps1
    powershell -File tools\flash.ps1 -Probe      # 只连一下看看认不认得出芯片
#>
param(
    [string]$File,
    [switch]$Probe,
    [int]$SpeedKHz = 1000
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$debugDir = Join-Path $repo "firmware\Debug"

$jlink = @(
    "D:\Software\Keil_v5\ARM\Segger\JLink.exe",
    "C:\Program Files\SEGGER\JLink\JLink.exe",
    "C:\Program Files (x86)\SEGGER\JLink\JLink.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $jlink) { throw "找不到 JLink.exe" }

if (-not $File) {
    $srec = Get-ChildItem $debugDir -Filter *.srec -EA SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $srec) { throw "$debugDir 下没有 .srec，先跑 tools\build.ps1" }
    $File = $srec.FullName
}

$script = Join-Path $env:TEMP "ra8p1_flash.jlink"
if ($Probe) {
    @"
device R7KA8P1KF_CPU0
si SWD
speed $SpeedKHz
connect
mem32 0x02000000 4
exit
"@ | Set-Content -Encoding ASCII $script
} else {
    Write-Host "烧录：$File" -ForegroundColor Cyan
    @"
device R7KA8P1KF_CPU0
si SWD
speed $SpeedKHz
connect
loadfile "$($File -replace '\\','/')"
r
g
exit
"@ | Set-Content -Encoding ASCII $script
}

& $jlink -CommanderScript $script -ExitOnError 1 -NoGui 1
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host "J-Link 退出码 $code" -ForegroundColor Red
    Write-Host "常见原因：板子没插 JDBG 口 / 被 e2 studio 的调试会话占着 / 芯片被 DLM 锁了" -ForegroundColor Yellow
} else {
    Write-Host "完成" -ForegroundColor Green
}
exit $code
