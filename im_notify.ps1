# IM 放量隔夜策略的 Windows 通知。monitor_fangliang.py 在 alert 事件时调用。
# 不依赖 Python：策略脚本自己起不来时，至少这条路还能报出来。
# 注意：本文件必须存成 UTF-8 带 BOM，否则 Windows PowerShell 5.1 会把中文读成乱码。
param(
    [string]$Text = ''
)

$title = 'IM 放量隔夜策略'
if (-not $Text) { $Text = '有信号，去看 signals.log' }

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Information
$icon.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
$icon.BalloonTipTitle = $title
$icon.BalloonTipText = $Text
$icon.Visible = $true
$icon.ShowBalloonTip(20000)
Start-Sleep -Seconds 20
$icon.Dispose()
