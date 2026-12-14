# Windows Task Scheduler 常駐起動用ラッパー (run-hidden.vbs 経由で呼び出される)
# 10MB超のログローテーションと cmd.exe UTF-8 追記リダイレクトで xcli mcp serve を起動する
$ErrorActionPreference = "Stop"

$XcliHome = if ($env:XCLI_HOME) { $env:XCLI_HOME } else { Join-Path $HOME ".xcli" }
$McpDir = Join-Path $XcliHome "mcp"
New-Item -ItemType Directory -Force -Path $McpDir | Out-Null

$LogFile = Join-Path $McpDir "mcp-server.log"
$BinFile = Join-Path $McpDir "xcli-exe-path.txt"
$MaxLogBytes = 10MB

if (Test-Path -LiteralPath $LogFile -PathType Leaf) {
    try {
        if ((Get-Item -LiteralPath $LogFile).Length -gt $MaxLogBytes) {
            Move-Item -LiteralPath $LogFile -Destination "$LogFile.old" -Force
        }
    } catch { }
}

$XcliExe = $null
if (Test-Path -LiteralPath $BinFile -PathType Leaf) {
    $XcliExe = ([System.IO.File]::ReadAllText($BinFile, [System.Text.Encoding]::UTF8)).Trim()
}
if (-not $XcliExe -or -not (Test-Path -LiteralPath $XcliExe -PathType Leaf)) {
    $Found = Get-Command xcli.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Found) { $XcliExe = $Found.Source }
}
if (-not $XcliExe) {
    throw "xcli.exe が見つかりません。先に 'uv tool install .' を実行してください。"
}

$env:PYTHONUNBUFFERED = "1"
$env:PYTHONUTF8 = "1"

# PowerShell 5.1 の '>>' は UTF-16LE になるため cmd.exe 経由で生UTF-8ストリームを追記する
$cmdLine = '"' + $XcliExe + '" mcp serve >> "' + $LogFile + '" 2>&1'
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = Join-Path $env:SystemRoot "System32\cmd.exe"
$psi.Arguments = '/d /s /c "' + $cmdLine + '"'
$psi.WorkingDirectory = $McpDir
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $true
$psi.CreateNoWindow = $true

$proc = [System.Diagnostics.Process]::Start($psi)
$proc.WaitForExit()
exit $proc.ExitCode
