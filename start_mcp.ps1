param(
    [string]$BindHost = "",
    [Nullable[int]]$Port = $null,
    [string]$Path = "",
    [Alias("WorkspaceRoot")]
    [string]$Workspace = "",
    [string]$Runtime = "",
    [string]$Scene = "",
    [string]$FormulaDb = "",
    [string]$ToolPrefix = "",
    [switch]$ReadOnly,
    [string]$PythonExe = "",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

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

$argsList = @("-m", "formula.mcp_server", "--transport", "streamable-http")
if ($BindHost) {
    $argsList += @("--host", $BindHost)
}
if ($null -ne $Port) {
    $argsList += @("--port", "$Port")
}
if ($Path) {
    $argsList += @("--path", $Path)
}
if ($Workspace) {
    $argsList += @("--workspace", $Workspace)
}
if ($Runtime) {
    $argsList += @("--runtime", $Runtime)
}
if ($Scene) {
    $argsList += @("--scene", $Scene)
}
if ($FormulaDb) {
    $argsList += @("--formula-db", $FormulaDb)
}
if ($ToolPrefix) {
    $argsList += @("--tool-prefix", $ToolPrefix)
}
if ($ReadOnly) {
    $argsList += "--read-only"
}

if ($Foreground) {
    $argsList += "--foreground"
    Write-Host "前台调试模式启动 Formula Studio Streamable HTTP MCP 服务 ($pyCmd $($pyPrefix -join ' '))..." -ForegroundColor Cyan
} else {
    $argsList += "--daemon"
    Write-Host "后台脱离模式启动 Formula Studio Streamable HTTP MCP 服务 ($pyCmd $($pyPrefix -join ' '))..." -ForegroundColor Cyan
}

& $pyCmd @pyPrefix @argsList
exit $LASTEXITCODE
