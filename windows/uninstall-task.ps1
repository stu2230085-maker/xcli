# Windows タスクスケジューラ常駐アンインストーラ
$ErrorActionPreference = "Stop"
$TaskName = "XcliMcpServer"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "タスク '$TaskName' を削除しました。"
}

Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and (
        $_.CommandLine -like "*xcli*mcp serve*" -or
        $_.CommandLine -like "*\.xcli\mcp\service\start-mcp.ps1*"
    )
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

Write-Host "xcli MCP バックグラウンドプロセスを停止しました（~/.xcli/mcp/ の設定・秘密ファイルは保持されています）。"
