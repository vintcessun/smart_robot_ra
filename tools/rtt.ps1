<#
.SYNOPSIS
    读板子的 SEGGER RTT 日志（固件里的 APP_PRINT 走这条路）。

.DESCRIPTION
    JLink.exe 连上目标之后会在本机 19021 端口开一个 RTT telnet 服务，
    这个脚本起它、再用一个 TCP 客户端把内容打到控制台。比 P/Invoke JLinkARM.dll
    简单，而且不用知道 J-Link 的序列号。

    原工程的 firmware\tools\read_rtt.ps1 写死了另一台机器的 DLL 路径和序列号，
    在本机跑不了，用这个。

    2026-08-21 加固过三处，都是当天被咬出来的：

    1. **先清残留的 JLink 进程。** 探针一次只能被一个进程占。上一次跑剩下的
       JLink（脚本被 Ctrl+C、或者宿主进程被杀）会让后面每一次都报
       "Cannot connect to J-Link" —— 而那句话看起来像是板子没插，会把人带偏。
    2. **等的时间从 8 秒放到 -ConnectTimeout（默认 40 秒）。** 板子带电跑着的
       时候 J-Link 连上目标要久一些，8 秒经常不够，表现就是"明明能烧录，
       看日志却连不上"。
    3. **J-Link 自己的输出留下来。** 以前 -WindowStyle Hidden 直接把它扔了，
       失败时只剩一句"连不上 RTT 端口"，零线索。现在重定向到临时文件，
       失败时把尾巴打出来 —— 是探针没枚举、还是 SWD 连不上目标、还是
       RTT 控制块没找到，一眼能分开。

.EXAMPLE
    powershell -File tools\rtt.ps1
    powershell -File tools\rtt.ps1 -Seconds 30 -Out rtt.log
    powershell -File tools\rtt.ps1 -Reset            # 想看开机日志必须加它
#>
param(
    [int]$Seconds = 0,
    [string]$Out,
    [int]$SpeedKHz = 1000,
    # 附上之后先复位再放行。不加这个开关只会 attach + go，板子还在原来的位置
    # 继续跑，**开机那几行早就冲出 RTT 缓冲了**，想看初始化日志必须加 -Reset。
    [switch]$Reset,
    # 等 RTT telnet 端口最多多久（秒）。板子带电跑着时连接会慢，别调太小。
    [int]$ConnectTimeout = 40
)

$ErrorActionPreference = "Stop"

$jlink = @(
    "D:\Software\Keil_v5\ARM\Segger\JLink.exe",
    "C:\Program Files\SEGGER\JLink\JLink.exe",
    "C:\Program Files (x86)\SEGGER\JLink\JLink.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $jlink) { throw "找不到 JLink.exe" }

# 残留的 JLink 会把探针占死，后面每一次都报 "Cannot connect to J-Link"。
$stale = Get-Process JLink -ErrorAction SilentlyContinue
if ($stale) {
    Write-Host ("先清掉 " + $stale.Count + " 个残留的 JLink 进程") -ForegroundColor DarkYellow
    $stale | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

$script = Join-Path $env:TEMP "ra8p1_rtt.jlink"
$resetLine = if ($Reset) { "r`n" } else { "" }
@"
device R7KA8P1KF_CPU0
si SWD
speed $SpeedKHz
connect
$resetLine
g
"@ | Set-Content -Encoding ASCII $script

# 诊断走 J-Link 自带的 -Log，**不要**去重定向它的 stdout/stderr。
#
# 踩过：`-RedirectStandardOutput` 一加上，JLink 在 `J-Link>` 提示符上读 stdin
# 立刻拿到 EOF 就自己退了，RTT telnet 服务跟着消失 —— 现象是"连上了目标、复位也
# 做了，然后 J-Link 自己退出"，比原来还难查。CommanderScript 跑完之后它本来是
# 停在提示符上等输入的，那个"等"正是 RTT 服务活着的前提。
$jlinkLog = Join-Path $env:TEMP "ra8p1_rtt.jlink.log"
if (Test-Path $jlinkLog) { Remove-Item $jlinkLog -Force }

Write-Host "启动 J-Link（RTT telnet 在 127.0.0.1:19021）…" -ForegroundColor Cyan
$proc = Start-Process -FilePath $jlink `
    -ArgumentList @("-CommanderScript", "`"$script`"", "-NoGui", "1",
                    "-RTTTelnetPort", "19021", "-Log", "`"$jlinkLog`"") `
    -PassThru -WindowStyle Hidden

function Show-JLinkOutput {
    if ((Test-Path $jlinkLog) -and (Get-Item $jlinkLog).Length -gt 0) {
        Write-Host "---- J-Link 自己的日志（尾部）----" -ForegroundColor DarkGray
        Get-Content $jlinkLog -Tail 20 | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkGray }
    }
    Write-Host "对症下药：" -ForegroundColor DarkGray
    Write-Host "  · Cannot connect to J-Link        -> 探针没枚举/被别的进程占，拔插 USB DEBUG 线" -ForegroundColor DarkGray
    Write-Host "  · Cannot connect to target        -> 探针在但 SWD 到不了芯片，查板子供电和排针" -ForegroundColor DarkGray
    Write-Host "  · 连上了但一个字都不出            -> RTT 控制块还没建，加 -Reset 从头看" -ForegroundColor DarkGray
}

try {
    $client = $null
    $deadlineConnect = (Get-Date).AddSeconds($ConnectTimeout)
    while ((Get-Date) -lt $deadlineConnect) {
        if ($proc.HasExited) {
            Write-Host "J-Link 自己退了（退出码 $($proc.ExitCode)）" -ForegroundColor Red
            Show-JLinkOutput
            throw "J-Link 没起来"
        }
        try {
            $client = New-Object System.Net.Sockets.TcpClient("127.0.0.1", 19021)
            break
        } catch { }
        Start-Sleep -Milliseconds 400
    }
    if (-not $client) {
        Write-Host "$ConnectTimeout 秒内没等到 RTT 端口" -ForegroundColor Red
        Show-JLinkOutput
        throw "连不上 RTT 端口"
    }

    Write-Host "已连接，Ctrl+C 退出" -ForegroundColor Green
    $stream = $client.GetStream()
    $buffer = New-Object byte[] 4096
    $writer = if ($Out) { [System.IO.StreamWriter]::new($Out, $false) } else { $null }
    $deadline = if ($Seconds -gt 0) { (Get-Date).AddSeconds($Seconds) } else { [DateTime]::MaxValue }
    $got = 0

    while ((Get-Date) -lt $deadline) {
        if ($stream.DataAvailable) {
            $n = $stream.Read($buffer, 0, $buffer.Length)
            if ($n -gt 0) {
                $got += $n
                $text = [System.Text.Encoding]::UTF8.GetString($buffer, 0, $n)
                Write-Host -NoNewline $text
                if ($writer) { $writer.Write($text) }
            }
        } else {
            Start-Sleep -Milliseconds 50
        }
    }
    if ($writer) { $writer.Close(); Write-Host "`n日志已存到 $Out" -ForegroundColor Green }
    if ($got -eq 0) {
        Write-Host "RTT 端口开了但一个字节都没收到 —— 多半是 RTT 控制块还没建起来，加 -Reset 再来一次" -ForegroundColor Yellow
        Show-JLinkOutput
    }
}
finally {
    if ($client) { $client.Close() }
    if ($proc -and -not $proc.HasExited) { $proc.Kill() }
}
