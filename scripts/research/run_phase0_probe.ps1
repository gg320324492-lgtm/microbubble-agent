# -*- coding: utf-8 -*-
# Phase 0 一键探测：协议代次 + 回环 + 延迟 + 音频落盘
#
# 用法（PowerShell，在仓库根目录）：
#   $env:DASHSCOPE_API_KEY = "sk-xxx"          # 只在本会话有效，不落盘
#   $env:QWEN_WORKSPACE_ID  = "your-workspace" # 仅形态 A 需要；没有就跳过
#   powershell -ExecutionPolicy Bypass -File scripts\research\run_phase0_probe.ps1
#
# 产出：
#   data\tmp\qwen-live-probe\reply_a.wav / reply_b.wav   （助手回复音频）
#   data\tmp\qwen-live-probe\probe_report.json           （延迟与结果汇总）
#
# 安全：不打印 Key；不写任何生产库；只消耗免费额度（用尽即停默认开启）

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $RepoRoot

$OutDir = Join-Path $RepoRoot "data\tmp\qwen-live-probe"
if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }

if (-not $env:DASHSCOPE_API_KEY) {
    Write-Host "[FATAL] 未设置 DASHSCOPE_API_KEY" -ForegroundColor Red
    Write-Host "        在 PowerShell 里执行（不要写进文件/不要贴到聊天里）："
    Write-Host '        $env:DASHSCOPE_API_KEY = "sk-..."'
    exit 2
}

$Pcm = Join-Path $OutDir "seg60.pcm"
if (-not (Test-Path $Pcm)) {
    Write-Host "[FATAL] 缺少测试音频 $Pcm" -ForegroundColor Red
    Write-Host "        先跑：ffmpeg -i <会议音频> -ss 3 -t 60 -ar 16000 -ac 1 -f s16le seg60.pcm"
    exit 2
}

$Py = "python"
$Env:PYTHONUTF8 = "1"

Write-Host "=== 步骤 1/2：协议探测（只建连，不送音频）===" -ForegroundColor Cyan
& $Py "scripts/research/qwen_live_probe.py" --probe
$probeRc = $LASTEXITCODE

Write-Host ""
Write-Host "=== 步骤 2/2：回环（送 60s 真实会议语音）===" -ForegroundColor Cyan
& $Py "scripts/research/qwen_live_probe.py" `
    --roundtrip $Pcm `
    --out (Join-Path $OutDir "reply.wav")
$rtRc = $LASTEXITCODE

Write-Host ""
Write-Host "=== 完成 ===" -ForegroundColor Green
Write-Host "  协议探测 exit=$probeRc   回环 exit=$rtRc"
Write-Host "  产出目录: $OutDir"
Write-Host ""
Write-Host "请人工检查：" -ForegroundColor Yellow
Write-Host "  1. reply.wav 能否播放，内容是中文回答"
Write-Host "  2. 控制台打印的 首帧音频延迟 是否 < 1.5s"
Write-Host "  3. 控制台打印的 转写/回复文本 是否合理"
Write-Host "  4. 打开千问控制台看「剩余 36K 秒」掉了多少（对账计费口径）"
