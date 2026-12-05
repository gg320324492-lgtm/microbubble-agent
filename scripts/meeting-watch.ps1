<#
.SYNOPSIS
实时盯下一场会议: 在 app 容器内后台运行 Python 轮询, 状态变化写 logs\meeting-watch.log。
只跟踪 id > BASELINE_ID 的第一场新会议; 单实例, 由计划任务每 5 分钟补活。
#>
# 以系统服务身份运行时(计划任务默认)不加载用户 profile, 避免交互式会话里闪现控制台窗口
if (-not $env:USERPROFILE) { $env:USERPROFILE = $env:PUBLIC }
$ErrorActionPreference = 'Stop'
$repo = 'E:\microbubble-agent'
$log = Join-Path $repo 'logs\meeting-watch.log'
$container = 'microbubble-agent-app-1'
$remoteScript = '/tmp/mnb_meeting_watch.py'
$localScript = Join-Path $repo 'scripts\meeting-watch.py'
$baseline = 280

function Write-Log($msg) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $log -Value $line -Encoding UTF8
}

# 确保容器内脚本是最新版
& docker cp $localScript "${container}:${remoteScript}" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'docker cp watch script failed' }

# 检查容器内是否已有监听进程 (排除探测命令自身)
$probe = @'
import os
found=[]
for pid in os.listdir('/proc'):
    if not pid.isdigit(): continue
    try:
        cmd=open('/proc/%s/cmdline'%pid,'rb').read().replace(b'\x00',b' ').decode(errors='replace')
    except Exception: continue
    if cmd.strip().startswith('python /tmp/mnb_meeting_watch.py'):
        found.append(pid)
print(len(found))
'@
$probeOut = & docker exec $container python -c $probe 2>$null
$countLine = ''
foreach ($line in $probeOut) { $countLine = [string]$line }
if ($countLine -match '^\d+$' -and [int]$countLine -gt 0) {
    Write-Log "already running in container (count=$countLine)"
    exit 0
}

Write-Log 'starting meeting-watch in container'
& docker exec -e MEETING_WATCH_POLL_SEC=20 -e "MEETING_WATCH_IDS=278" -e "MEETING_WATCH_BASELINE_ID=280" -d $container sh -c "python $remoteScript >> /tmp/mnb_meeting_watch.log 2>&1"
if ($LASTEXITCODE -ne 0) { throw 'docker exec -d failed' }
Write-Log 'started'
