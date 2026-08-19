<#
.SYNOPSIS
    读板子的 SEGGER RTT 日志（固件里的 APP_PRINT 走这条路）。

.DESCRIPTION
    JLink.exe 连上目标之后会在本机 19021 端口开一个 RTT telnet 服务，
    这个脚本起它、再用一个 TCP 客户端把内容打到控制台。比 P/Invoke JLinkARM.dll
    简单，而且不用知道 J-Link 的序列号。

    原工程的 firmware\tools\read_rtt.ps1 写死了另一台机器的 DLL 路径和序列号，
    在本机跑不了，用这个。

.EXAMPLE
    powershell -File tools\rtt.ps1
    powershell -File tools\rtt.ps1 -Seconds 30 -Out rtt.log
#>
param(
    [int]$Seconds = 0,
    [string]$Out,
    [int]$SpeedKHz = 1000,
    # 附上之后先复位再放行。不加这个开关只会 attach + go，板子还在原来的位置
    # 继续跑，**开机那几行早就冲出 RTT 缓冲了**，想看初始化日志必须加 -Reset。
    [switch]$Reset
)

$ErrorActionPreference = "Stop"

$jlink = @(
    "D:\Software\Keil_v5\ARM\Segger\JLink.exe",
    "C:\Program Files\SEGGER\JLink\JLink.exe",
    "C:\Program Files (x86)\SEGGER\JLink\JLink.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $jlink) { throw "找不到 JLink.exe" }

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

Write-Host "启动 J-Link（RTT telnet 在 127.0.0.1:19021）…" -ForegroundColor Cyan
$proc = Start-Process -FilePath $jlink `
    -ArgumentList @("-CommanderScript", "`"$script`"", "-NoGui", "1", "-RTTTelnetPort", "19021") `
    -PassThru -WindowStyle Hidden

try {
    $client = $null
    foreach ($attempt in 1..20) {
        Start-Sleep -Milliseconds 400
        try {
            $client = New-Object System.Net.Sockets.TcpClient("127.0.0.1", 19021)
            break
        } catch { }
    }
    if (-not $client) { throw "连不上 RTT 端口 —— 板子可能没插，或者 J-Link 没连上目标" }

    Write-Host "已连接，Ctrl+C 退出" -ForegroundColor Green
    $stream = $client.GetStream()
    $buffer = New-Object byte[] 4096
    $writer = if ($Out) { [System.IO.StreamWriter]::new($Out, $false) } else { $null }
    $deadline = if ($Seconds -gt 0) { (Get-Date).AddSeconds($Seconds) } else { [DateTime]::MaxValue }

    while ((Get-Date) -lt $deadline) {
        if ($stream.DataAvailable) {
            $n = $stream.Read($buffer, 0, $buffer.Length)
            if ($n -gt 0) {
                $text = [System.Text.Encoding]::UTF8.GetString($buffer, 0, $n)
                Write-Host -NoNewline $text
                if ($writer) { $writer.Write($text) }
            }
        } else {
            Start-Sleep -Milliseconds 50
        }
    }
    if ($writer) { $writer.Close(); Write-Host "`n日志已存到 $Out" -ForegroundColor Green }
}
finally {
    if ($client) { $client.Close() }
    if ($proc -and -not $proc.HasExited) { $proc.Kill() }
}
