' run-hidden.vbs - Windows Task Scheduler からターミナルウィンドウを一切表示せず PowerShell を起動するラッパー
' Adapted from kuraneko1/gemini-desktop-commander-mcp (MIT License).
Option Explicit
Dim sh, ps, rc
If WScript.Arguments.Count < 1 Then WScript.Quit 2
Set sh = CreateObject("WScript.Shell")
ps = sh.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe"
On Error Resume Next
rc = sh.Run("""" & ps & """ -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & WScript.Arguments(0) & """", 0, True)
If Err.Number <> 0 Then WScript.Quit 1
On Error GoTo 0
WScript.Quit rc
