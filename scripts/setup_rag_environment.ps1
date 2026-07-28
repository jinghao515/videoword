[CmdletBinding()]
param(
    [string]$Revision,
    [switch]$ReplaceModels,
    [switch]$RefreshDependencies
)

$workspace = Split-Path -Parent $PSScriptRoot
$bootstrapPython = Join-Path $workspace '.runtime\mineru-env\Scripts\python.exe'
$ragPython = Join-Path $workspace '.runtime\rag-env\Scripts\python.exe'
$requirements = Join-Path $workspace '.runtime\rag-requirements.txt'
$installer = Join-Path $workspace 'scripts\setup_rag_models.py'

if (-not (Test-Path -LiteralPath $bootstrapPython)) {
    throw "MinerU bootstrap Python is missing: $bootstrapPython"
}

if (-not (Test-Path -LiteralPath $ragPython)) {
    & $bootstrapPython -m venv (Join-Path $workspace '.runtime\rag-env')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$dependenciesReady = $false
if (-not $RefreshDependencies) {
    & $ragPython -c 'import sentence_transformers, modelscope, torch, numpy'
    $dependenciesReady = ($LASTEXITCODE -eq 0)
}
if (-not $dependenciesReady) {
    & $ragPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $ragPython -m pip install -r $requirements
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$setupArguments = @($installer, '--root', $workspace)
if ($Revision) { $setupArguments += @('--revision', $Revision) }
if ($ReplaceModels) { $setupArguments += '--replace' }
& $ragPython @setupArguments
exit $LASTEXITCODE
