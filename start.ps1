param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8879,
    [string]$WorkspaceRoot = "D:\codex\workspace",
    [string]$FormulaDb = "D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db",
    [switch]$NoScheduler,
    [switch]$NoMcp,
    [switch]$McpReadOnly,
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"

# 优先使用 Python 3.11，避免不同大版本环境混用
$pyCmd = $null
$pyPrefix = @()
if ($PythonExe) {
    $pyCmd = $PythonExe
} elseif (Test-Path "D:\Python\Python311\python.exe") {
    $pyCmd = "D:\Python\Python311\python.exe"
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $pyCmd = "py"
    $pyPrefix = @("-3.11")
} else {
    $pyCmd = "python"
}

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
if ($NoMcp) {
    $argsList += "--no-mcp"
}
if ($McpReadOnly) {
    $argsList += "--mcp-read-only"
}

Write-Host "Starting Formula Studio ($pyCmd $($pyPrefix -join ' ')) at http://$BindHost`:$Port/definitions" -ForegroundColor Cyan
& $pyCmd @pyPrefix @argsList
