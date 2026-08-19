<#
.SYNOPSIS
    编译 RA8P1 固件。

.DESCRIPTION
    e2 studio 装了 RA 插件但工具链没注册进它的 Toolchain Management，
    所以这里直接把 GCC 放进 PATH 再调 make —— makefile 里用的是不带路径的
    arm-none-eabi-gcc，从 PATH 找。

    Debug/ 里的 makefile 是 e2 studio 的 managed build 生成的。只改 .c/.h 时
    直接 make 就行；新增/删除源文件或改了 .cproject 的 include 路径，才需要
    -Regenerate 让 e2 studio 重新生成一遍。

    ⚠ 无论如何都不要在 e2 studio 里点 "Generate Project Content"。
    ra_cfg/ 和 ra_gen/ 里的以太网、音频配置和引脚、中断向量都是人工合并的，
    一点就没。为此 .project 里那两个 contentgen builder 已经被摘掉了。

.EXAMPLE
    powershell -File tools\build.ps1
    powershell -File tools\build.ps1 -Clean
    powershell -File tools\build.ps1 -Regenerate
#>
param(
    [switch]$Clean,
    [switch]$Regenerate
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$firmware = Join-Path $repo "firmware"
$debugDir = Join-Path $firmware "Debug"
$gccBin = "D:\Software\Arm GNU Toolchain arm-none-eabi\13.2 Rel1\bin"
$e2 = "D:\Software\e2_studio\eclipse\e2studio.exe"

if (-not (Test-Path (Join-Path $gccBin "arm-none-eabi-gcc.exe"))) {
    throw "找不到 GCC：$gccBin"
}
$env:PATH = "$gccBin;$env:PATH"

# make 必须显式定位，不能靠 PATH。
#
# 本机 PATH 里排在前面的 "make" 是 D:\Software\MASM\make.bat（MASM 6.11 那个），
# 调下去只会打印 "Microsoft (R) Macro Assembler" 然后什么都不做；再往后是
# GnuWin32 的 GNU Make 3.81，而 e2 studio 生成的 makefile 用了 $(file > ...)，
# 那是 GNU Make 4.0 才有的函数，3.81 直接报语法错。
# e2 studio 自带的这份是 4.3.1，才是对的那个。
$make = @(
    (Get-ChildItem "D:\Software\e2_studio\eclipse\plugins" -Filter "make.exe" -Recurse -EA SilentlyContinue |
        Where-Object { $_.FullName -match 'gnumake' } | Select-Object -First 1 -ExpandProperty FullName)
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $make) { throw "找不到 GNU Make 4.x（e2 studio 的 gnumake 插件里那份）" }

if ($Regenerate -or -not (Test-Path (Join-Path $debugDir "makefile"))) {
    Write-Host "== 用 e2 studio 重新生成 Debug/ 的 makefile ==" -ForegroundColor Cyan
    $ws = Join-Path $repo ".e2ws"
    New-Item -ItemType Directory -Force $ws | Out-Null
    & $e2 -nosplash --launcher.suppressErrors `
        -application org.eclipse.cdt.managedbuilder.core.headlessbuild `
        -data $ws -import $firmware -cleanBuild all 2>&1 |
        Where-Object { $_ -match 'error|Error|Build Finished|Build Failed' } |
        Select-Object -Last 20
}

Push-Location $debugDir
try {
    if ($Clean) {
        Write-Host "== make clean ==" -ForegroundColor Cyan
        & $make clean 2>&1 | Select-Object -Last 3
    }
    Write-Host "== make -j8 ==" -ForegroundColor Cyan
    $out = & $make -j8 all 2>&1
    $errors = $out | Where-Object { $_ -match ': error:|\*\*\*' }
    if ($errors) {
        $errors | Select-Object -First 20 | ForEach-Object { Write-Host $_ -ForegroundColor Red }
        throw "编译失败"
    }
    $out | Where-Object { $_ -match 'text\s+data\s+bss|^\s*\d+\s+\d+\s+\d+' } |
        ForEach-Object { Write-Host $_ -ForegroundColor Green }
    $srec = Get-ChildItem $debugDir -Filter *.srec | Select-Object -First 1
    Write-Host "产物：$($srec.FullName)  ($('{0:N0}' -f $srec.Length) 字节)" -ForegroundColor Green
}
finally {
    Pop-Location
}
