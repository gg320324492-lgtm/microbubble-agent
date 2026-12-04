# guard-ssh-tunnel.ps1 — SSH 反向隧道守护 (幂等, 计划任务每 5 分钟调一次)
#
# 隧道职责 (云端 nginx 依赖):
#   -R 0.0.0.0:8000 -> 本机 127.0.0.1:8000  (app-1, 主站 API)
#   -R 0.0.0.0:9000 -> 本机 127.0.0.1:9000  (minio-1, /minio 头像)
#   -R 0.0.0.0:2222 -> 本机 22              (紧急反向 SSH)
# 判活: 存在命令行含 agent.mnb-lab.cn 且带 -R 的 ssh.exe（任何一条即可）
#
# 2026-09-15 P0 修复（隧道抖动事故）:
#   原判活要求命令行出现 `-R 0.0.0.0:9000`。但 `tunnel/start-ssh-tunnel.ps1`
#   自带 30s 看门狗也会拉隧道，两个监管者判活口径不一致时会"互不认账"：
#   本脚本判定没有隧道 → 再拉一条 → 远端 8000/9000/2222 已被占用 →
#   因 `-o ExitOnForwardFailure=yes`，新连接立刻退出 255 → 5 分钟后再来一次。
#   实测 2026-09-15 白天 `ssh-tunnel.log` 出现 115 次
#   `SSH exited immediately (code: 255)`，断续约 70 分钟；隧道断 == 全站不可用，
#   移动端就是 "Network Error"。
#   修法：判活口径放宽为"任何连到本服务器的 ssh -R 隧道"，让两个监管者收敛到
#   同一条隧道；同时把 ssh 的 stderr 落盘（原来 Start-Process 不重定向，
#   失败原因完全看不到）。
#
# 2026-10-29 新增: 数据通路探活 + 定点自愈（原守卫只判「进程在」⇒ 隧道 alive 但数据不通）
#   事故: 14:23 起 Docker 的宿主端口转发器 (com.docker.backend) 卡死 ——
#         容器内 MinIO 正常（容器网络直连 /minio/health/live = 200）、app 走容器
#         网络也正常，但宿主 127.0.0.1:9000 连接被接受后直接关闭 ⇒ 云端 nginx 报
#         "upstream prematurely closed connection while reading response header"
#         ⇒ 全站头像 502。隧道守卫全程日志 "alive - no action"（它只看 ssh 进程
#         在不在）⇒ 断了 6.5 小时才被发现。
#         类 20.220: 状态字段(进程在) ≠ 副作用(数据真能过去)。
#   修法: 两级探针 + 定点自愈
#     L1 本机   http://127.0.0.1:9000/minio/health/live
#         不通 ⇒ Docker 端口转发器卡死 ⇒ 重启 minio 容器重建转发（实测有效；
#         数据在 volume 里，重启不丢）。
#     L2 端到端 https://agent.mnb-lab.cn/minio/minio/health/live
#         （云端 nginx → SSH 反向隧道 → 本机 9000 → 容器）
#         L1 通而 L2 不通 ⇒ 隧道/云端侧 ⇒ 只记日志，**不自动重启隧道**
#         （2026-09-15 教训：两个监管者判活口径不一致会互相不认账）。
#   ⚠ 探针必须带 --noproxy '*': 本机 HTTP_PROXY=127.0.0.1:7897 (Clash) 会劫持
#     对外请求；NO_PROXY 只含 localhost,127.0.0.1 ⇒ 端到端那条探针会被代理。
$ErrorActionPreference = 'Stop'
$LogFile = if ($env:MNB_GUARD_LOG_FILE) { $env:MNB_GUARD_LOG_FILE } else { 'E:\microbubble-agent\logs\tunnel-guard.log' }
$SshErrLog = 'E:\microbubble-agent\logs\tunnel-guard-ssh.err.log'
$SshExe  = 'C:\Windows\System32\OpenSSH\ssh.exe'
$KeyFile = 'C:\Users\pc\.ssh\id_ed25519'
$HostName = 'agent.mnb-lab.cn'

# 数据通路探针 (2026-10-29)
$CurlExe          = 'C:\Windows\System32\curl.exe'
$MinioContainer   = 'microbubble-agent-minio-1'
$AppContainer     = 'microbubble-agent-app-1'
# 每条通路两探针:
#   Local = 宿主 -> 容器发布端口 (Docker 端口转发器这一段)
#   E2E   = 云端 nginx -> SSH 反向隧道 -> 宿主 -> 容器 (整条真实链路)
# app 的影响面比 minio 大 (全站 API), 同样纳入守护。
$DataPathTargets = @(
    @{ Name = 'minio'; Container = $MinioContainer;
       Local = 'http://127.0.0.1:9000/minio/health/live';
       E2E   = 'https://agent.mnb-lab.cn/minio/minio/health/live' },
    @{ Name = 'app';   Container = $AppContainer;
       Local = 'http://127.0.0.1:8000/health';
       E2E   = 'https://agent.mnb-lab.cn/health' }
)
# 容器启动不足这个秒数时不重启 (它可能只是还在启动中) —— 防重启风暴
$MinAgeBeforeRestartSec = 120

# 端到端失败告警 (2026-12-04)
#   事故: 云端 nginx 06:12 起没起来 ⇒ 两个站点下线 2 小时 10 分; 本守卫 08:11 起
#   每 5 分钟写 "end-to-end probe failed … 需人工判断", 但**没有人看见**
#   (类 20.263 ④)。⇒ 连续 $E2EAlertAfterRounds 轮失败就播报一次语音告警 + Windows 通知,
#   同一次故障只播一次; 探测恢复后状态清零。
$E2EAlertAfterRounds = 3
$E2EStateFile = if ($env:MNB_GUARD_STATE_FILE) { $env:MNB_GUARD_STATE_FILE } else { 'E:\microbubble-agent\logs\tunnel-guard-e2e-state.json' }
$VoiceAlert    = 'E:\microbubble-agent\scripts\voice-alert.ps1'
# 本轮是否判定「生产端到端不通」+ 失败明细（Test-DataPath / 隧道缺失分支置位）
$script:RoundE2EFailed = $false
$script:RoundE2EFailures = @()

# 测试钩子 (生产环境永不设置; 只为能验证状态机而不真断网/不出声/不污染生产日志):
#   MNB_GUARD_SIMULATE_E2E_FAIL=1  所有 https:// 探针直接判失败
#   MNB_GUARD_ALERT_DRYRUN=1       告警只写日志, 不调用 voice-alert
#   MNB_GUARD_LOG_FILE / MNB_GUARD_STATE_FILE  把日志与状态文件指到别处

function Log($msg) {
    New-Item -ItemType Directory -Force -Path (Split-Path $LogFile) | Out-Null
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" | Add-Content -Path $LogFile -Encoding utf8
}

function Read-E2EState {
    try {
        if (-not (Test-Path -LiteralPath $E2EStateFile)) { return $null }
        return Get-Content -LiteralPath $E2EStateFile -Raw -Encoding utf8 | ConvertFrom-Json
    } catch {
        return $null
    }
}

# 原子写: 先写临时文件再 Replace/Move —— 绝不截断目标文件 (类 20.234)。
# 写失败就保留旧状态 (旧状态只会让告警晚一点, 坏文件才会让状态错乱)。
function Write-E2EState($state) {
    $tmp = "$E2EStateFile.tmp"
    $bak = "$E2EStateFile.bak"
    try {
        ($state | ConvertTo-Json -Compress) | Set-Content -LiteralPath $tmp -Encoding utf8 -NoNewline
        if (Test-Path -LiteralPath $E2EStateFile) {
            # ⚠️ File.Replace 的第三个参数**不能传 $null** —— PowerShell 会把它绑成空串,
            # .NET 抛「路径的形式不合法」(2026-12-04 模拟测试实测)。给一个真实备份文件名。
            [System.IO.File]::Replace($tmp, $E2EStateFile, $bak)
            try { Remove-Item -LiteralPath $bak -Force -ErrorAction SilentlyContinue } catch {}
        } else {
            [System.IO.File]::Move($tmp, $E2EStateFile)
        }
        return $true
    } catch {
        Log "WARNING - e2e alert state write failed: $_ (保留旧状态)"
        try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } } catch {}
        return $false
    }
}

function Invoke-E2EAlert($consecutive, $details) {
    $msg = "生产站点可能不可用，端到端探测已连续 $consecutive 轮失败"
    if ($env:MNB_GUARD_ALERT_DRYRUN -eq '1') {
        Log "E2E ALERT (dry-run) - would speak: $msg [$details]"
        return
    }
    if (-not (Test-Path -LiteralPath $VoiceAlert)) {
        Log "E2E ALERT - voice-alert script not found: $VoiceAlert"
        return
    }
    try {
        # voice-alert.ps1: -OnError 把消息拼成「错误：…」; -ShowToast 额外弹 Windows 通知
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $VoiceAlert -OnError $msg -ShowToast 2>&1 | Out-Null
        Log "E2E ALERT - voice alert delivered: $msg"
    } catch {
        Log "E2E ALERT - voice alert failed: $_"
    }
}

# 状态机: 记连续失败轮数; 到阈值且本次故障还没告警过 ⇒ 播报一次; 探测恢复 ⇒ 清零。
function Update-E2EAlert {
    $state = Read-E2EState
    $consecutive = 0; $alerted = $false; $lastAlert = ''
    if ($state) {
        try { $consecutive = [int]$state.consecutive_failures } catch { $consecutive = 0 }
        try { $alerted = [bool]$state.alerted } catch { $alerted = $false }
        try { $lastAlert = [string]$state.last_alert } catch { $lastAlert = '' }
    }
    $now = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

    if (-not $script:RoundE2EFailed) {
        if ($consecutive -gt 0) {
            Log "E2E RECOVERED - end-to-end probe OK after $consecutive consecutive failing round(s); alert state reset"
            Write-E2EState ([pscustomobject]@{
                consecutive_failures = 0; alerted = $false; last_failure = ''; last_alert = $lastAlert
            }) | Out-Null
        }
        return
    }

    $consecutive += 1
    $details = ($script:RoundE2EFailures -join ', ')
    $newAlerted = $alerted
    if ($consecutive -ge $E2EAlertAfterRounds -and -not $alerted) {
        $newAlerted = $true
        $lastAlert = $now
        Log "E2E ALERT - end-to-end failed $consecutive consecutive rounds ($details) => firing voice alert"
        Invoke-E2EAlert $consecutive $details
    }
    Write-E2EState ([pscustomobject]@{
        consecutive_failures = $consecutive
        alerted              = $newAlerted
        last_failure         = $now
        last_alert           = $lastAlert
    }) | Out-Null
}

function Get-LiveTunnel {
    Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*$HostName*" -and $_.CommandLine -like '*-R *' }
}

# HTTP 200 探针。--noproxy '*' 是必须的: 本机设了 HTTP_PROXY (Clash),
# 否则对 agent.mnb-lab.cn 的探针会被代理接管, 判据就变成"代理通不通"而不是
# "隧道通不通"。返回 $true/$false, 不抛异常。
function Test-Http200($url, $timeoutSec) {
    try {
        # 测试钩子: 模拟端到端失败 (只影响 https:// 探针, 本地探针照常真跑)
        if ($env:MNB_GUARD_SIMULATE_E2E_FAIL -eq '1' -and $url -like 'https://*') { return $false }
        if (-not (Test-Path -LiteralPath $CurlExe)) { return $false }
        $out = & $CurlExe -sS -o NUL -w '%{http_code}' --max-time $timeoutSec --noproxy '*' $url 2>$null
        $rc  = $LASTEXITCODE
        $code = ($out | Select-Object -Last 1)
        return ($rc -eq 0 -and $code -eq '200')
    } catch {
        return $false
    }
}

# 容器已启动多少秒。取不到时返回 -1 (调用方按"不阻止重启"处理)。
function Get-ContainerUptimeSec($container) {
    try {
        $raw = docker inspect -f '{{.State.StartedAt}}' $container 2>$null | Select-Object -Last 1
        if (-not $raw) { return -1 }
        # StartedAt 形如 2026-10-29T21:12:34.123456789Z —— .NET 解析不了 9 位小数,
        # 截到毫秒再解析 (否则 Parse 直接抛, 每次探针都走异常分支)。
        $s = ($raw.Trim() -replace '\.(\d{3})\d*', '.$1')
        $started = [datetime]::Parse($s, [cultureinfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AdjustToUniversal -bor [System.Globalization.DateTimeStyles]::AssumeUniversal)
        return [int]((Get-Date).ToUniversalTime() - $started).TotalSeconds
    } catch {
        return -1
    }
}

# 单条数据通路的探活 + 定点自愈。返回 $true 表示这条通路本地侧健康。
function Test-DataPath($target) {
    $name = $target.Name
    if (Test-Http200 $target.Local 8) {
        # 本地侧正常; 再验端到端 (云端 nginx -> 隧道 -> 宿主 -> 容器)
        if (-not (Test-Http200 $target.E2E 15)) {
            Log "WARNING - [$name] local OK but end-to-end probe failed ($($target.E2E)) => 隧道/云端侧问题; 不自动重启隧道 (2026-09-15 教训), 需人工判断"
            $script:RoundE2EFailed = $true
            $script:RoundE2EFailures += "$name(e2e)"
        }
        return $true
    }
    # 本地侧不通 => Docker 宿主端口转发器卡死
    $up = Get-ContainerUptimeSec $target.Container
    if ($up -ge 0 -and $up -lt $MinAgeBeforeRestartSec) {
        Log "DATA PATH BROKEN - [$name] local probe failed but container started ${up}s ago (< ${MinAgeBeforeRestartSec}s) => 可能仍在启动中, 本轮不重启"
        $script:RoundE2EFailed = $true
        $script:RoundE2EFailures += "$name(local)"
        return $false
    }
    Log "DATA PATH BROKEN - [$name] local probe failed ($($target.Local)) => docker host port forward is wedged; restarting $($target.Container) to rebuild it"
    try {
        docker restart $target.Container 2>&1 | Out-Null
        Start-Sleep -Seconds 8
    } catch {
        Log "ERROR: [$name] container restart threw: $_"
    }
    if (Test-Http200 $target.Local 10) {
        Log "RECOVERED - [$name] $($target.Container) restarted, local probe OK"
        return $true
    }
    Log "STILL BROKEN - [$name] local probe still failing after container restart (需人工介入: 查 Docker backend / com.docker.backend)"
    $script:RoundE2EFailed = $true
    $script:RoundE2EFailures += "$name(local)"
    return $false
}

try {
    $alive = Get-LiveTunnel
    if ($alive) {
        $pids = (($alive | Select-Object -First 3).ProcessId) -join ','
        Log "alive (pid=$pids)"

        # --- 数据通路探活: 隧道"在"不等于数据"能过去" ---
        foreach ($t in $DataPathTargets) {
            Test-DataPath $t | Out-Null
        }
        Update-E2EAlert
        Log "alive (pid=$pids) - no action"
        exit 0
    }
    $argline = (
        '-N',
        "-i $KeyFile",
        '-o StrictHostKeyChecking=accept-new',
        '-o ServerAliveInterval=30',
        '-o ServerAliveCountMax=3',
        '-o ExitOnForwardFailure=yes',
        '-o ConnectTimeout=10',
        '-R 0.0.0.0:8000:127.0.0.1:8000',
        '-R 0.0.0.0:9000:127.0.0.1:9000',
        '-R 0.0.0.0:2222:127.0.0.1:22',
        "root@$HostName"
    ) -join ' '
    Start-Process -FilePath $SshExe -ArgumentList $argline -WindowStyle Hidden `
        -RedirectStandardError $SshErrLog
    Start-Sleep -Seconds 5
    # 启动后复核：立刻退出（端口被占/认证失败）必须留痕，而不是只记"started"
    $now = Get-LiveTunnel
    if ($now) {
        # 隧道刚拉起来: 本轮没跑端到端探针 ⇒ **不动告警状态**
        # (否则隧道抖动时会把「正在发生的故障」误判成已恢复, 永远等不到告警)
        Log "TUNNEL MISSING - started new ssh (hidden window, pid=$(($now | Select-Object -First 1).ProcessId))"
    } else {
        $tail = ''
        try { $tail = (Get-Content $SshErrLog -Tail 3 -ErrorAction SilentlyContinue) -join ' | ' } catch {}
        Log "TUNNEL MISSING - ssh exited immediately. stderr: $tail"
        # 隧道起不来 = 生产端到端必然不通
        $script:RoundE2EFailed = $true
        $script:RoundE2EFailures += 'tunnel-missing'
        Update-E2EAlert
    }
    exit 0
} catch {
    Log "ERROR: $_"
    exit 1
}
