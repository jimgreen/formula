param(
    [string]$BindHost = "",
    [Nullable[int]]$Port = $null,
    [Alias("WorkspaceRoot")]
    [string]$Workspace = "",
    [string]$Runtime = "",
    [string]$Scene = "",
    [string]$FormulaDb = "",
    [switch]$NoScheduler,
    [switch]$NoMcp,
    [switch]$McpReadOnly,
    [string]$SslCert = "",
    [string]$SslKey = "",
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

$argsList = @("-m", "formula")
# 仅在显式指定时透传参数，未指定则完全使用 config.py 中的默认配置
if ($BindHost) {
    $argsList += @("--host", $BindHost)
}
if ($null -ne $Port) {
    $argsList += @("--port", "$Port")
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
if ($NoScheduler) {
    $argsList += "--no-scheduler"
}
if ($NoMcp) {
    $argsList += "--no-mcp"
}
if ($McpReadOnly) {
    $argsList += "--mcp-read-only"
}
if ($SslCert) {
    $argsList += @("--ssl-cert", $SslCert)
}
if ($SslKey) {
    $argsList += @("--ssl-key", $SslKey)
}

$scheme = if ($SslCert -or $env:SCADA_SSL_CERT) { "https" } else { "http" }
$addrHint = if ($BindHost -or ($null -ne $Port)) {
    "${scheme}://$(if ($BindHost) { $BindHost } else { '<config.HOST>' }):$(if ($null -ne $Port) { $Port } else { '<config.PORT>' })/"
} else {
    "config.py 默认监听地址与端口"
}
if ($Foreground) {
    $argsList += "--foreground"
    Write-Host "Starting Formula Studio [前台调试] ($pyCmd $($pyPrefix -join ' ')) at $addrHint" -ForegroundColor Cyan
} else {
    $argsList += "--daemon"
    Write-Host "Starting Formula Studio [后台脱离] ($pyCmd $($pyPrefix -join ' ')) at $addrHint" -ForegroundColor Cyan
}
& $pyCmd @pyPrefix @argsList
exit $LASTEXITCODE
