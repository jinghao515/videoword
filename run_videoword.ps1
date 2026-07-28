param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArguments
)

$workspace = $PSScriptRoot
$python = Join-Path $workspace '.runtime\rag-env\Scripts\python.exe'
$entry = Join-Path $workspace 'videoword_cli.py'

if (-not (Test-Path -LiteralPath $python)) {
    Write-Error "Shared RAG environment is missing: $python. Run the one-time RAG setup first."
    exit 3
}

& $python $entry @CliArguments
exit $LASTEXITCODE
