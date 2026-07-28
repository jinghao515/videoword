[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$Project,
    [ValidateSet('Once', 'Watch')]
    [string]$Mode = 'Once',
    [ValidateRange(1, 300)]
    [int]$PollSeconds = 3,
    [ValidateRange(0, 600)]
    [int]$StableSeconds = 5,
    [switch]$ApproveNativePdf,
    [switch]$ApproveQuality,
    [switch]$ApproveMineruLowMemory
)

$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $workspace 'run_videoword.ps1'
$python = Join-Path $workspace '.runtime\rag-env\Scripts\python.exe'
$envFile = Join-Path $PSScriptRoot '.env'

if (-not (Test-Path -LiteralPath $runner)) { throw "videoword runner is missing: $runner" }
if (-not (Test-Path -LiteralPath $python)) { throw "Shared RAG environment is missing: $python" }

$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
$env:MKL_NUM_THREADS = '1'
$env:NUMEXPR_NUM_THREADS = '1'

$tokenConfigured = $false
if (Test-Path -LiteralPath $envFile) {
    $tokenLine = Get-Content -LiteralPath $envFile | Where-Object { $_ -match '^\s*MINERU_API_TOKEN\s*=\s*\S+' } | Select-Object -First 1
    $tokenConfigured = $null -ne $tokenLine
}
if (-not $tokenConfigured -and [string]::IsNullOrWhiteSpace($env:MINERU_API_TOKEN)) {
    Write-Warning "MinerU API Token is not configured. Scanned files will use the configured local fallback. Fill mineru\.env to use the API."
}

$arguments = [System.Collections.Generic.List[string]]::new()
if ($Mode -eq 'Watch') {
    $arguments.Add('watch'); $arguments.Add($Project)
    $arguments.Add('--poll-seconds'); $arguments.Add([string]$PollSeconds)
    $arguments.Add('--stable-seconds'); $arguments.Add([string]$StableSeconds)
} else {
    $arguments.Add('prepare'); $arguments.Add($Project)
    $arguments.Add('--scope'); $arguments.Add('all'); $arguments.Add('--progress')
}
if ($ApproveNativePdf) { $arguments.Add('--approve-native-pdf') }
if ($ApproveQuality) { $arguments.Add('--approve-quality') }
if ($ApproveMineruLowMemory) { $arguments.Add('--approve-mineru-low-memory') }

Write-Host "videoword project : $Project"
Write-Host "preparation mode   : $Mode"
Write-Host "MinerU API token   : $(if ($tokenConfigured -or -not [string]::IsNullOrWhiteSpace($env:MINERU_API_TOKEN)) { 'configured' } else { 'not configured' })"
Write-Host "Press Ctrl+C to stop Watch mode."

& powershell -NoProfile -ExecutionPolicy Bypass -File $runner @arguments
exit $LASTEXITCODE
