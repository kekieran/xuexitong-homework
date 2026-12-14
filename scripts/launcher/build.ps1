# 重新编译启动器和卸载器：powershell -ExecutionPolicy Bypass -File scripts\launcher\build.ps1
# 只用 Windows 自带的 .NET Framework 4 编译器，不需要安装 Visual Studio。
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc)) { $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe' }
# 文件名用字符编码拼出来，脚本本身只含 ASCII 也能在任何代码页下正确运行。
$appName = [string]::Concat([char]0x5B66, [char]0x4E60, [char]0x901A, [char]0x4F5C, [char]0x4E1A, [char]0x52A9, [char]0x624B)
$builds = @(
    @{ Output = Join-Path $root ($appName + '.exe'); Source = 'Launcher.cs' },
    @{ Output = Join-Path $root ([string]::Concat([char]0x5378, [char]0x8F7D) + $appName + '.exe'); Source = 'Uninstaller.cs' }
)
foreach ($build in $builds) {
    & $csc /nologo /target:winexe /optimize+ /codepage:65001 `
        "/win32icon:$(Join-Path $root 'ui\icons\app.ico')" "/out:$($build.Output)" `
        /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Management.dll `
        (Join-Path $PSScriptRoot $build.Source) (Join-Path $PSScriptRoot 'Cleanup.cs')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Host "Built $($build.Output)"
}
