# 重新编译启动器：powershell -ExecutionPolicy Bypass -File scripts\launcher\build.ps1
# 只用 Windows 自带的 .NET Framework 4 编译器，不需要安装 Visual Studio。
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc)) { $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe' }
$output = Join-Path $root ([string]::Concat([char]0x5B66, [char]0x4E60, [char]0x901A, [char]0x4F5C, [char]0x4E1A, [char]0x52A9, [char]0x624B, '.exe'))
& $csc /nologo /target:winexe /optimize+ /codepage:65001 `
    "/win32icon:$(Join-Path $root 'ui\icons\app.ico')" "/out:$output" `
    /reference:System.Windows.Forms.dll /reference:System.Drawing.dll `
    (Join-Path $PSScriptRoot 'Launcher.cs')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host "Built $output"
