$ErrorActionPreference = 'Stop'

$receiverDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$receiverScript = Join-Path $receiverDirectory 'receive_mjpeg_udp.py'
$latestImage = Join-Path $receiverDirectory 'latest.jpg'
$bundledPython = 'C:\Users\LENOVO\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'

if (Test-Path -LiteralPath $bundledPython)
{
    $python = $bundledPython
}
else
{
    $python = (Get-Command python -ErrorAction Stop).Source
}

$arguments = @(
    $receiverScript,
    '--bind', '192.168.1.123',
    '--port', '50000',
    '--save', $latestImage
)

Start-Process -FilePath $python -ArgumentList $arguments
