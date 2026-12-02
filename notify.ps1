# ETF 监控的 Windows 通知。daily_fetch.bat 抓取失败时调用。
# 故意不依赖 Python：8 月那次就是 Python 包没装好、程序根本起不来，
# 靠 Python 自己发通知等于没有。
# 注意：本文件必须存成 UTF-8 带 BOM，否则 Windows PowerShell 5.1 会把中文读成乱码。
param(
    [string]$Kind = 'fetch_failed',
    [string]$Log = ''
)

$messages = @{
    fetch_failed = @(
        'ETF 每日抓取失败',
        "今天的数据没抓全。分钟数据源只保留约 5 个交易日，请尽快处理（打开监控网页点「抓最新数据」重试）。`n日志：$Log"
    )
    test = @(
        'ETF 监控 · 测试通知',
        '每日抓取失败提醒已经配置好了。以后抓取出错会弹出这样的通知。'
    )
}
$title, $text = $messages[$Kind]
if (-not $title) { $title = 'ETF 监控'; $text = $Kind }

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Warning
$icon.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Warning
$icon.BalloonTipTitle = $title
$icon.BalloonTipText = $text
$icon.Visible = $true
$icon.ShowBalloonTip(15000)
Start-Sleep -Seconds 15
$icon.Dispose()
