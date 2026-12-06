param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8879,
    [Alias("WorkspaceRoot")]
    [string]$Workspace = "",
    [string]$Scene = "",
    [string]$FormulaDb = "",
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
    "--port", "$Port"
)
# 仅在显式指定时透传参数，未指定则完全使用 formula/config.py 中的 WORKSPACE 与 SCENE
if ($Workspace) {
    $argsList += @("--workspace", $Workspace)
}
if ($Scene) {
    $argsList += @("--scene", $Scene)
}
if ($FormulaDb) {
    $argsList += @("--formula-db", $FormulaDb)
}
if ($NoScheduler) {
    $argsList += "--no-scheduler"
}
if ($NoMcp) {
    $argsList += "--no-mcp"
}
if ($McpReadOnly) {
    $argsList += "--mcp-read-only"
}

Write-Host "Starting Formula Studio ($pyCmd $($pyPrefix -join ' ')) at http://$BindHost`:$Port/" -ForegroundColor Cyan
& $pyCmd @pyPrefix @argsList
