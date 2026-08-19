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

# 本机 J-Link 只认 MRAM 的前 160 KB，越界的部分会静静地写不进去。
#
# 芯片本身是 1 MB（ra_cfg.txt: rom_size_bytes = 1048576），但 Keil 自带的这份
# SEGGER J-Link（Commander V7.92m / DLL V7.96h，2024-05，比 RA8P1 上市还早）
# 对 R7KA8P1KF 只能访问 0x02000000..0x02028000：往上面写会报
#   Verification failed @ address 0x02030000
#   Timeout while calculating CRC, RAMCode did not respond in time!
# 读回则是 "Could not read memory"。
#
# 最坑的是它**只把前 160 KB 写进去然后当没事发生** —— 板子一上电就在
# SystemRuntimeInit 里读到没烧上的地址，精确总线错误 HardFault(CFSR=0x8200)，
# 现象是"烧录显示成功但一行日志都没有"。为这个查过一轮，所以这里先拦一道。
#
# 真要突破这个上限：装新版 SEGGER J-Link 软件，或者用 Renesas Flash Programmer。
$mramLimit = 0x02028000
if (-not $Probe -and ($File -like "*.srec")) {
    $top = 0
    foreach ($line in [System.IO.File]::ReadLines($File)) {
        if ($line.StartsWith("S3")) {
            $count = [Convert]::ToInt32($line.Substring(2, 2), 16)
            $addr  = [Convert]::ToUInt32($line.Substring(4, 8), 16)
            if ($addr -ge 0x02000000 -and $addr -lt 0x02100000) {
                $end = $addr + $count - 5
                if ($end -gt $top) { $top = $end }
            }
        }
    }
    if ($top -gt $mramLimit) {
        Write-Host ("镜像顶到 0x{0:X8}，超过本机 J-Link 能写的 0x{1:X8}（160 KB）" -f $top, $mramLimit) -ForegroundColor Red
        Write-Host "再烧下去只会写进去前 160 KB，板子起不来。先把镜像瘦下来，或者换新版 J-Link。" -ForegroundColor Red
        exit 2
    }
    Write-Host ("镜像 0x02000000..0x{0:X8}，离 160 KB 上限还有 {1:N0} 字节" -f $top, ($mramLimit - $top)) -ForegroundColor DarkGray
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
$log = & $jlink -CommanderScript $script -NoGui 1
$log | Write-Host
$code = $LASTEXITCODE

# J-Link 写失败的时候退出码照样是 0，只在输出里留一行 —— 上面那次
# "Verification failed @ address 0x02028000" 就是这么被漏掉的。
$flashFailed = $log | Select-String -Pattern "Verification failed|Error while programming|Could not read memory|RAMCode did not respond"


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

if ($flashFailed) {
    Write-Host ""
    Write-Host "烧录没有真正写成功：" -ForegroundColor Red
    $flashFailed | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    Write-Host "板子上现在是个半截固件，多半一上电就 HardFault。" -ForegroundColor Red
    exit 3
}

if ($code -ne 0) {
    Write-Host "J-Link 退出码 $code（已额外发过 reset+go，板子应该在跑）" -ForegroundColor Yellow
    Write-Host "常见原因：板子没插 JDBG 口 / 被 e2 studio 的调试会话占着 / 芯片被 DLM 锁了" -ForegroundColor Yellow
} else {
    Write-Host "完成" -ForegroundColor Green
}
exit $code
