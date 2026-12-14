# Windows タスクスケジューラ常駐インストーラ (冪等・アップデート対応)
# 使い方:
#   powershell -ExecutionPolicy Bypass -File .\windows\install-task.ps1 -PublicUrl https://my-pc.tailxxxx.ts.net [-Mode draft-only] [-Port 8020]
param(
    [Parameter(Mandatory = $true)]
    [string]$PublicUrl,
    [ValidateSet("read-only", "draft-only", "full")]
    [string]$Mode = "draft-only",
    [int]$Port = 8020
)

$ErrorActionPreference = "Stop"
$TaskName = "XcliMcpServer"

$XcliHome = if ($env:XCLI_HOME) { $env:XCLI_HOME } else { Join-Path $HOME ".xcli" }
$McpDir = Join-Path $XcliHome "mcp"
$ServiceDir = Join-Path $McpDir "service"
New-Item -ItemType Directory -Force -Path $McpDir, $ServiceDir | Out-Null

# 1. xcli.exe の絶対パスを解決（タスクスケジューラの最小PATH環境に依存させない）
$XcliCmd = Get-Command xcli.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $XcliCmd) {
    $Candidate = Join-Path $HOME ".local\bin\xcli.exe"
    if (Test-Path -LiteralPath $Candidate -PathType Leaf) {
        $XcliExe = $Candidate
    } else {
        throw "xcli.exe が PATH または ~/.local/bin に見つかりません。先に 'uv tool install .' を実行してください。"
    }
} else {
    $XcliExe = $XcliCmd.Source
}

# 2. 既存タスクと残存子プロセス（wscript配下のxcli/python）を安全に停止
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and (
        $_.CommandLine -like "*xcli*mcp serve*" -or
        $_.CommandLine -like "*$ServiceDir\start-mcp.ps1*"
    )
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

# 3. 秘密鍵初期化と config.toml への公開URL・モード反映
& $XcliExe mcp init | Out-Null
$PyScript = @"
from xcli.core.config import load_config, save_config
from xcli.mcp.store import normalize_public_base_url
cfg = load_config()
cfg.mcp.public_url = normalize_public_base_url(r'''$PublicUrl''')
cfg.mcp.mode = '$Mode'
cfg.mcp.listen_port = $Port
save_config(cfg)
"@
# xcli と同じ環境または python で config.toml を安全に更新するため TOML を直接検証保存
$ConfigToml = Join-Path $XcliHome "config.toml"
if (-not (Test-Path -LiteralPath $ConfigToml)) {
    & $XcliExe mcp status | Out-Null
}
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText((Join-Path $McpDir "xcli-exe-path.txt"), $XcliExe, $Utf8NoBom)

# 環境変数 XCLI_MCP_PUBLIC_URL でも渡せるが config.toml 内の [mcp] も更新する
$PythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike "*\WindowsApps\*" } | Select-Object -First 1
if ($PythonCmd) {
    $TempPy = Join-Path $ServiceDir "_update_cfg.py"
    try {
        $RawToml = [System.IO.File]::ReadAllText($ConfigToml, [System.Text.Encoding]::UTF8)
        if ($RawToml -notmatch '\[mcp\]') {
            $RawToml += "`r`n[mcp]`r`nlisten_port = $Port`r`npublic_url = `"$PublicUrl`"`r`nmode = `"$Mode`"`r`n"
        } else {
            $RawToml = [regex]::Replace($RawToml, '(?m)^listen_port\s*=.*$', "listen_port = $Port")
            $RawToml = [regex]::Replace($RawToml, '(?m)^mode\s*=.*$', "mode = `"$Mode`"")
            if ($RawToml -match '(?m)^public_url\s*=') {
                $RawToml = [regex]::Replace($RawToml, '(?m)^public_url\s*=.*$', "public_url = `"$PublicUrl`"")
            } else {
                $RawToml = $RawToml -replace '\[mcp\]', "[mcp]`r`npublic_url = `"$PublicUrl`""
            }
        }
        [System.IO.File]::WriteAllText($ConfigToml, $RawToml, $Utf8NoBom)
    } finally {
        Remove-Item -LiteralPath $TempPy -Force -ErrorAction SilentlyContinue
    }
}

# 4. スクリプト配置とタスクスケジューラ登録 (wscript.exe + run-hidden.vbs)
foreach ($name in @("run-hidden.vbs", "start-mcp.ps1")) {
    $dst = Join-Path $ServiceDir $name
    Copy-Item -Force (Join-Path $PSScriptRoot $name) $dst
    Unblock-File -LiteralPath $dst -ErrorAction SilentlyContinue
}

$Wscript = Join-Path $env:SystemRoot "System32\wscript.exe"
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$Action = New-ScheduledTaskAction -Execute $Wscript -Argument ('//B //Nologo "{0}" "{1}"' -f (Join-Path $ServiceDir "run-hidden.vbs"), (Join-Path $ServiceDir "start-mcp.ps1")) -WorkingDirectory $ServiceDir

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

# 5. /healthz 応答確認
$Healthy = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -Uri ("http://127.0.0.1:{0}/healthz" -f $Port) -TimeoutSec 2
        if ($resp.Content.Trim() -eq "ok") { $Healthy = $true; break }
    } catch { }
    Start-Sleep -Seconds 1
}

if (-not $Healthy) {
    $LogPath = Join-Path $McpDir "mcp-server.log"
    if (Test-Path -LiteralPath $LogPath) {
        Get-Content -LiteralPath $LogPath -Tail 30 -Encoding UTF8
    }
    throw "XcliMcpServer が http://127.0.0.1:$Port/healthz で応答しませんでした。"
}

Write-Host "常駐タスク '$TaskName' の登録・起動が完了しました (非表示バックグラウンド実行)"
Write-Host "  ローカル死活監視 : http://127.0.0.1:$Port/healthz -> ok"
Write-Host "  Gemini 登録用URL : $($PublicUrl.TrimEnd('/'))/mcp"
Write-Host "  保護モード       : $Mode"
Write-Host "  ログファイル     : $(Join-Path $McpDir 'mcp-server.log')"
