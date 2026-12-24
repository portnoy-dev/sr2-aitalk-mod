# Builds AITalk.dll (x86, cdecl) with the portable MinGW-w64 toolchain.
# ASCII only: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.
param(
    [string]$Gcc = "C:\Users\asus\AppData\Local\Temp\opencode\mingw32\mingw32\bin\gcc.exe",
    [string]$OutDir = (Join-Path $PSScriptRoot "..\..\mod\DATA")
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Gcc -PathType Leaf)) {
    throw "gcc not found: $Gcc"
}

$out = [IO.Path]::GetFullPath($OutDir)
New-Item -ItemType Directory -Path $out -Force | Out-Null
$dll = Join-Path $out "AITalk.dll"

$args = @(
    "-shared", "-m32", "-O2", "-s",
    "-o", $dll,
    (Join-Path $PSScriptRoot "AITalk.c"),
    (Join-Path $PSScriptRoot "AITalk.def"),
    "-lws2_32",
    "-luser32",
    "-lgdi32",
    "-static-libgcc",
    "-Wl,--no-insert-timestamp"
)

& $Gcc @args
if ($LASTEXITCODE -ne 0) { throw "gcc failed with exit code $LASTEXITCODE" }

Write-Host ("built: " + $dll)
Write-Host ("size : " + (Get-Item -LiteralPath $dll).Length)
