[CmdletBinding()]
param(
    [string]$Target,
    [switch]$DryRun
)

$workspace = Split-Path -Parent $PSScriptRoot
$python = Join-Path $workspace '.runtime\rag-env\Scripts\python.exe'
$entry = Join-Path $PSScriptRoot 'cleanuppro.py'
if ([string]::IsNullOrWhiteSpace($Target)) {
    $Target = Read-Host 'Input forced project/article/level or project/level, for example zrsy7/zrsy7/B'
}
if (-not (Test-Path -LiteralPath $python)) {
    Write-Host "Blocked: Python runtime is missing: $python"
    Read-Host 'Press Enter to exit'
    exit 3
}
$arguments = @($entry, $Target, '--root', $workspace)
if ($DryRun) { $arguments += '--dry-run' }
& $python @arguments
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host ''
    Write-Host "Failed Pro target: $Target"
    Write-Host "Preview command: logscleanpro.bat $Target --dry-run"
    Read-Host 'Press Enter to exit'
}
exit $code
