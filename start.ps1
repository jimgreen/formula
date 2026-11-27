param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8879,
    [string]$WorkspaceRoot = "D:\codex\workspace",
    [string]$FormulaDb = "D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db",
    [switch]$NoScheduler
)

$ErrorActionPreference = "Stop"
$argsList = @(
    "-m", "formula",
    "--host", $BindHost,
    "--port", "$Port",
    "--workspace-root", $WorkspaceRoot,
    "--formula-db", $FormulaDb
)
if ($NoScheduler) {
    $argsList += "--no-scheduler"
}

Write-Host "Starting Formula Studio at http://$BindHost`:$Port/definitions" -ForegroundColor Cyan
python @argsList
