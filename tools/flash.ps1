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

# 注意这里**不能**加 -ExitOnError 1。
#
# connect 会把 CPU 停住（halt）。加了 -ExitOnError 之后，只要中间任何一步报错
# （最常见的是"内容和 flash 里已有的一样，跳过写入"也被算成 error），J-Link 就
# 立刻 exit，后面的 r/g 根本不执行 —— 板子被留在 halt 状态，看上去就是"整块板
# 死了、一个包都不发"。为这个假象白查过一轮，别再加回去。
& $jlink -CommanderScript $script -NoGui 1
$code = $LASTEXITCODE

if (-not $Probe) {
    # 无论上面结果如何，都单独再跑一次 reset+go，确保 CPU 一定是在跑的。
    $resume = Join-Path $env:TEMP "ra8p1_resume.jlink"
    @"
device R7KA8P1KF_CPU0
si SWD
speed $SpeedKHz
connect
r
g
exit
"@ | Set-Content -Encoding ASCII $resume
    & $jlink -CommanderScript $resume -NoGui 1 | Out-Null
}

if ($code -ne 0) {
    Write-Host "J-Link 退出码 $code（已额外发过 reset+go，板子应该在跑）" -ForegroundColor Yellow
    Write-Host "常见原因：板子没插 JDBG 口 / 被 e2 studio 的调试会话占着 / 芯片被 DLM 锁了" -ForegroundColor Yellow
} else {
    Write-Host "完成" -ForegroundColor Green
}
exit $code
