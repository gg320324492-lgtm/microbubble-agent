#!/usr/bin/env node
/**
 * Playwright CI 失败自动分诊（只读）
 *
 * 用法：
 *   node scripts/ci/triage-playwright-failure.mjs [runId]
 *   node scripts/ci/triage-playwright-failure.mjs 46918648211
 *   node scripts/ci/triage-playwright-failure.mjs --json > triage.json
 *
 * runId 缺省 = main 分支最近一次失败的 Playwright Tests run。
 *
 * 数据源（全部只读，不引第三方依赖）：
 *   1. `gh run view <id> --log-failed`
 *      - Playwright list reporter 的 `✘` 行：拿到 project / spec / 用例名 / 耗时 / 是否 retry
 *      - 失败详情块（`N) [project] › spec › 用例名`）：拿到像素 diff、30s 超时、
 *        bodyText 守卫、a11y render-evidence 漂移 / violations、基线缺失
 *   2. `gh api repos/{owner}/{repo}/actions/runs/<id>/artifacts` + `gh run download`
 *      - playwright-visual-diff → 各用例目录的 error-context.md 的 `N pixels (ratio 0.00X)` 与 Test info
 *      - playwright-a11y-report → test-results/*-actual.txt / *-expected.txt
 *        （render-evidence: A:B 两侧值、violations 行）
 *      - a11y-snapshots → 仓库基线副本（只下载留档，不参与判定）
 *      缓存目录默认 `<系统临时目录>/playwright-triage/<runId>/`，可用 --cache-dir 覆盖。
 *
 * 本脚本绝不执行任何写操作：不改基线、不重录、不重跑、不评论 PR。
 *
 * 输出：稳定排序的 Markdown 表 + 按类汇总 + 去重后的 unique 失败数（原始与 retry 合并）。
 */

'use strict'

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'

const DEFAULT_WORKFLOW = 'playwright.yml'
const CACHE_ROOT = path.join(os.tmpdir(), 'playwright-triage')
const VISUAL_ARTIFACT = 'playwright-visual-diff'
const A11Y_ARTIFACT = 'playwright-a11y-report'
const A11Y_SNAPSHOT_ARTIFACT = 'a11y-snapshots'

// 分类常量（内部 key 与展示名分开，汇总按 key 稳定排序）
const CATEGORY = {
  PIXEL: 'pixel',
  TIMEOUT: 'timeout',
  BODY_TEXT: 'body_text',
  A11Y_VIOLATION: 'a11y_violation',
  A11Y_RENDER_EVIDENCE: 'a11y_render_evidence',
  BASELINE_MISSING: 'baseline_missing',
  UNKNOWN: 'unknown',
}

const CATEGORY_LABEL = {
  [CATEGORY.PIXEL]: '像素 diff',
  [CATEGORY.TIMEOUT]: '30 秒超时',
  [CATEGORY.BODY_TEXT]: 'bodyText 文本守卫',
  [CATEGORY.A11Y_VIOLATION]: 'a11y violations',
  [CATEGORY.A11Y_RENDER_EVIDENCE]: 'a11y render-evidence 漂移',
  [CATEGORY.BASELINE_MISSING]: '基线缺失',
  [CATEGORY.UNKNOWN]: 'unknown（需人工）',
}

const CATEGORY_SUGGESTION = {
  [CATEGORY.PIXEL]: '像素级变更 → 人工 review 差异图后重录基线（不要自动重录）',
  [CATEGORY.TIMEOUT]: '超时 → 查 dev server / 环境负载 / 预热轮数后复跑（先确认是否 30s 测试预算）',
  [CATEGORY.BODY_TEXT]: '文本守卫 → 先确认页面是否真的空态，再按冒烟值重标定阈值',
  [CATEGORY.A11Y_VIOLATION]: 'a11y 违规 → 按 actual.txt 的 selector 修复后重跑（不要改基线掩盖）',
  [CATEGORY.A11Y_RENDER_EVIDENCE]: 'render-evidence 漂移 → 人工核对页面内容 / 字体 / 安全区后重录基线',
  [CATEGORY.BASELINE_MISSING]: '基线缺失 → 人工确认是否新用例，生成基线并 review 后提交',
  [CATEGORY.UNKNOWN]: '需人工查看 error-context.md / trace.zip 判定，脚本不猜',
}

const JOB_ORDER = { 'visual regression': 0, 'axe-core a11y': 1 }

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

function parseArgs(argv) {
  const opts = {
    runId: null,
    workflow: DEFAULT_WORKFLOW,
    cacheDir: null,
    json: false,
    artifacts: true,
    refreshArtifacts: false,
  }
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i]
    if (a === '--json') opts.json = true
    else if (a === '--no-artifacts') opts.artifacts = false
    else if (a === '--refresh-artifacts') opts.refreshArtifacts = true
    else if (a === '--workflow') { opts.workflow = argv[++i] || opts.workflow }
    else if (a === '--cache-dir') { opts.cacheDir = argv[++i] || null }
    else if (a === '--help' || a === '-h') { printHelp(); process.exit(0) }
    else if (/^\d+$/.test(a)) opts.runId = a
    else if (!a.startsWith('-')) opts.workflow = a
    else { fail(`未知参数: ${a}（用 --help 看用法）`) }
  }
  return opts
}

function printHelp() {
  console.log(`Playwright CI 失败自动分诊（只读）

用法:
  node scripts/ci/triage-playwright-failure.mjs [runId] [选项]

选项:
  --json                 输出机器可读 JSON（含 rows / summary）
  --no-artifacts         只用 gh run view --log-failed，不下载 artifact
  --refresh-artifacts    忽略本地缓存，重新下载 artifact
  --cache-dir <dir>      artifact 缓存目录（默认 ${CACHE_ROOT}）
  --workflow <file>      缺省 runId 时使用的 workflow（默认 ${DEFAULT_WORKFLOW}）
  -h, --help             显示帮助

分类: 像素 diff / 30 秒超时 / bodyText 文本守卫 / a11y violations /
      a11y render-evidence 漂移 / 基线缺失 / unknown（需人工）
`)
}

function fail(msg) {
  console.error(`[triage] 错误: ${msg}`)
  process.exit(1)
}

function warn(msg) {
  console.error(`[triage] 警告: ${msg}`)
}

function log(msg) {
  console.error(`[triage] ${msg}`)
}

// ---------------------------------------------------------------------------
// gh CLI
// ---------------------------------------------------------------------------

const GH = process.env.GH_CLI || (process.platform === 'win32' ? 'gh.exe' : 'gh')

function gh(args, { allowFailure = false } = {}) {
  let res = spawnSync(GH, args, {
    encoding: 'utf8',
    maxBuffer: 1024 * 1024 * 512,
    windowsHide: true,
    env: process.env,
  })
  // Windows 下某些 shell 不直接解析 gh.exe，回退到 shell 解析一次
  if (res.error && res.error.code === 'ENOENT' && process.platform === 'win32') {
    res = spawnSync(`gh ${args.map(shellQuote).join(' ')}`, {
      encoding: 'utf8',
      maxBuffer: 1024 * 1024 * 512,
      windowsHide: true,
      shell: true,
      env: process.env,
    })
  }
  if (res.error) {
    if (allowFailure) return { ok: false, stdout: '', stderr: String(res.error) }
    fail(`无法执行 gh: ${res.error.message}`)
  }
  if (res.status !== 0) {
    if (allowFailure) return { ok: false, stdout: res.stdout || '', stderr: res.stderr || '' }
    fail(`gh ${args.join(' ')} 失败（exit ${res.status}）:\n${(res.stderr || '').trim()}`)
  }
  return { ok: true, stdout: res.stdout || '', stderr: res.stderr || '' }
}

function shellQuote(s) {
  return `"${String(s).replace(/"/g, '\\"')}"`
}

function ghJson(args, opts) {
  const res = gh(args, opts)
  if (!res.ok) return null
  try {
    return JSON.parse(res.stdout)
  } catch (e) {
    if (opts && opts.allowFailure) return null
    fail(`gh ${args.join(' ')} 返回的不是 JSON: ${e.message}`)
  }
}

function resolveRepo() {
  const info = ghJson(['repo', 'view', '--json', 'nameWithOwner'], { allowFailure: true })
  if (info && info.nameWithOwner) return info.nameWithOwner
  warn('无法通过 gh repo view 获取仓库名，尝试从 git remote 推断')
  const res = gh(['remote', 'get-url', 'origin'], { allowFailure: true })
  if (res.ok) {
    const m = res.stdout.trim().match(/github\.com[:/]([^/]+\/[^/]+?)(?:\.git)?$/)
    if (m) return m[1]
  }
  fail('无法确定 GitHub 仓库（owner/repo）')
}

function resolveRunId(opts) {
  if (opts.runId) return opts.runId
  log(`未指定 runId，查找 main 分支最近一次失败的 ${opts.workflow} run`)
  const runs = ghJson([
    'run', 'list',
    '--workflow', opts.workflow,
    '--branch', 'main',
    '--limit', '30',
    '--json', 'databaseId,conclusion,createdAt,displayTitle',
  ])
  if (!Array.isArray(runs) || runs.length === 0) fail(`找不到 ${opts.workflow} 的 run`)
  const failed = runs.find((r) => r.conclusion === 'failure')
  if (!failed) fail(`main 最近 30 个 ${opts.workflow} run 里没有 conclusion=failure 的记录`)
  log(`选用 run ${failed.databaseId}（${failed.createdAt}，${failed.displayTitle || ''}）`)
  return String(failed.databaseId)
}

// ---------------------------------------------------------------------------
// 日志解析
// ---------------------------------------------------------------------------

function stripAnsi(s) {
  return s
    .replace(/\u001b\[[0-9;]*[A-Za-z]/g, '')
    .replace(/\u001b\][^\u0007]*\u0007/g, '')
    .replace(/﻿/g, '')
}

function splitLogLines(raw) {
  const out = []
  for (const rawLine of String(raw).split(/\r?\n/)) {
    let line = stripAnsi(rawLine)
    let job = ''
    let step = ''
    let text = line
    const parts = line.split('\t')
    if (parts.length >= 3) {
      job = parts[0].trim()
      step = parts[1].trim()
      text = parts.slice(2).join('\t')
    } else if (parts.length === 2) {
      job = parts[0].trim()
      text = parts[1]
    }
    text = text.replace(/^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s?/, '')
    out.push({ job, step, text })
  }
  return out
}

function splitSpecAndTitle(rest) {
  const idx = rest.indexOf(' › ')
  if (idx < 0) return { spec: '', location: '', title: rest.trim() }
  const location = rest.slice(0, idx).trim()
  const title = rest.slice(idx + 3).trim()
  const spec = location.replace(/:\d+:\d+$/, '')
  return { spec, location, title }
}

const RE_FAIL = /^\s*[✘×]\s+(\d+)\s+\[([^\]]+)\]\s+›\s+(.+)$/u
const RE_PASS = /^\s*[✓✔]\s+(\d+)\s+\[([^\]]+)\]\s+›\s+(.+)$/u
const RE_BLOCK = /^\s*(\d+)\)\s+\[([^\]]+)\]\s+›\s+(.+?)\s*$/u
const RE_RETRY = /^\s*Retry #(\d+)\s*─+/u
const RE_SUMMARY = /^\s*(\d+)\s+(failed|passed|skipped|flaky|interrupted)\b/
const RE_RUNNING = /^\s*Running \d+ tests?\b/

function stripDurationAndRetry(rawTitle) {
  let title = rawTitle.trim()
  let duration = ''
  let retry = 0
  const dm = title.match(/\s*\((\d+(?:\.\d+)?)\s*(m|s)\)\s*$/)
  if (dm) {
    duration = `${dm[1]}${dm[2]}`
    title = title.slice(0, dm.index).trim()
  }
  const rm = title.match(/\s*\(retry #(\d+)\)\s*$/)
  if (rm) {
    retry = Number(rm[1])
    title = title.slice(0, rm.index).trim()
  }
  // 少数 reporter 把 retry 放在时长后面或前面，再扫一次
  if (!retry) {
    const rm2 = title.match(/\(retry #(\d+)\)/)
    if (rm2) {
      retry = Number(rm2[1])
      title = title.replace(/\s*\(retry #\d+\)\s*/g, ' ').trim()
    }
  }
  const dm2 = title.match(/\s*\((\d+(?:\.\d+)?)\s*(m|s)\)\s*$/)
  if (dm2 && !duration) {
    duration = `${dm2[1]}${dm2[2]}`
    title = title.slice(0, dm2.index).trim()
  }
  return { title, duration, retry }
}

function normalizeJob(job, spec) {
  const j = (job || '').toLowerCase()
  if (j.includes('a11y') || j.includes('axe')) return 'axe-core a11y'
  if (j.includes('visual')) return 'visual regression'
  if (spec.includes('/a11y/')) return 'axe-core a11y'
  return job || 'unknown'
}

function makeKey(job, project, spec, title) {
  return [job, project, spec, title].join('|')
}

function collectFromLog(raw) {
  const records = splitLogLines(raw)
  const tests = new Map() // key -> {job, project, spec, location, title, failAttempts:[], passAttempts:[], blocks:[]}
  let currentBlock = null

  const ensureTest = (job, project, spec, location, title) => {
    const key = makeKey(job, project, spec, title)
    if (!tests.has(key)) {
      tests.set(key, {
        key, job, project, spec, location, title,
        failAttempts: [], passAttempts: [], blocks: [], source: 'log',
      })
    }
    return tests.get(key)
  }

  for (const rec of records) {
    const text = rec.text
    if (RE_SUMMARY.test(text) || RE_RUNNING.test(text)) {
      currentBlock = null
      continue
    }

    const fm = text.match(RE_FAIL)
    if (fm) {
      const { spec, location, title: rawTitle } = splitSpecAndTitle(fm[3])
      const { title, duration, retry } = stripDurationAndRetry(rawTitle)
      const job = normalizeJob(rec.job, spec)
      const t = ensureTest(job, fm[2].trim(), spec, location, title)
      t.failAttempts.push({ retry, duration, jobFromLog: rec.job })
      currentBlock = null
      continue
    }

    const pm = text.match(RE_PASS)
    if (pm) {
      const { spec, location, title: rawTitle } = splitSpecAndTitle(pm[3])
      const { title, duration, retry } = stripDurationAndRetry(rawTitle)
      const job = normalizeJob(rec.job, spec)
      // 只为"曾经失败过"的用例记录通过（用于识别 retry / job 重跑后转绿），
      // 不能因为 ✓ 行创建新行 —— 否则所有通过用例都会被当成 recovered。
      const key = makeKey(job, pm[2].trim(), spec, title)
      const t = tests.get(key)
      if (t) t.passAttempts.push({ retry, duration })
      currentBlock = null
      continue
    }

    const bm = text.match(RE_BLOCK)
    if (bm) {
      const { spec, location, title } = splitSpecAndTitle(bm[3])
      const job = normalizeJob(rec.job, spec)
      const t = ensureTest(job, bm[2].trim(), spec, location, title)
      currentBlock = { test: t, job, segments: [{ retry: 0, lines: [] }] }
      t.blocks.push(currentBlock)
      continue
    }

    if (!currentBlock) continue
    if (rec.job && currentBlock.job && normalizeJob(rec.job, '') !== currentBlock.job &&
        !normalizeJob(rec.job, '').startsWith('unknown')) {
      currentBlock = null
      continue
    }
    const rm = text.match(RE_RETRY)
    if (rm) {
      currentBlock.segments.push({ retry: Number(rm[1]), lines: [] })
      continue
    }
    currentBlock.segments[currentBlock.segments.length - 1].lines.push(text)
  }

  return tests
}

// ---------------------------------------------------------------------------
// 单次尝试的分类
// ---------------------------------------------------------------------------

function firstMatch(text, re) {
  const m = text.match(re)
  return m ? m : null
}

function classifySegment(lines) {
  const text = lines.join('\n')
  const result = {
    category: CATEGORY.UNKNOWN,
    detail: {},
    evidence: null,
  }

  // 失败栈帧（只认 `> 123 |` 形式，避免被测试源码里的普通行误导）
  const frames = []
  for (const line of lines) {
    const m = line.match(/^\s*>\s*\d+\s*\|\s*(.*)$/)
    if (m) frames.push(m[1])
  }
  const frameText = frames.join('\n')

  // --- a11y: violations / render-evidence 漂移 ---
  const negViol = firstMatch(text, /^\s*-\s*violations:\s*(\d+)\s*$/m)
  const posViol = firstMatch(text, /^\s*\+\s*violations:\s*(\d+)\s*$/m)
  const colorContrast = firstMatch(text, /^\s*\+\s+.*color-contrast\b.*$/m)
  if ((posViol && Number(posViol[1]) > 0) || colorContrast) {
    const expected = negViol ? Number(negViol[1]) : null
    const actual = posViol ? Number(posViol[1]) : null
    const ccCount = firstMatch(text, /color-contrast\s*\[[^\]]*\]\s*×(\d+)/)
    const selectors = [...text.matchAll(/^\s*\+\s+color-contrast\s*→\s*(\[[^\n]*\])/gm)].map((m) => m[1])
    result.category = CATEGORY.A11Y_VIOLATION
    result.detail = { expected, actual, colorContrastCount: ccCount ? Number(ccCount[1]) : null, selectors }
    return result
  }

  const negEvidence = firstMatch(text, /^\s*-\s*render-evidence:\s*(\d+):(\d+)\s*$/m)
  const posEvidence = firstMatch(text, /^\s*\+\s*render-evidence:\s*(\d+):(\d+)\s*$/m)
  if (negEvidence && posEvidence) {
    result.category = CATEGORY.A11Y_RENDER_EVIDENCE
    result.detail = {
      expected: `${negEvidence[1]}:${negEvidence[2]}`,
      actual: `${posEvidence[1]}:${posEvidence[2]}`,
    }
    return result
  }

  // --- 基线缺失 ---
  const missing = firstMatch(text, /(?:A\s+)?snapshot doesn't exist(?:\s+at\s+([^\n]+))?/i) ||
    firstMatch(text, /snapshot doesn't exist(?:\s+at\s+([^\n]+))?/i)
  if (missing) {
    result.category = CATEGORY.BASELINE_MISSING
    result.detail = { snapshot: (missing[1] || '').trim() || null }
    return result
  }

  // --- 像素 diff ---
  const pixels = firstMatch(text, /(\d[\d,]*)\s+pixels?\s+\(ratio\s+([\d.]+)\s+of all image pixels\)/)
  if (pixels) {
    const snapshot = firstMatch(text, /Snapshot:\s*([^\n]+)/)
    result.category = CATEGORY.PIXEL
    result.detail = {
      pixels: Number(pixels[1].replace(/,/g, '')),
      ratio: pixels[2],
      snapshot: snapshot ? snapshot[1].trim() : null,
    }
    return result
  }

  // --- bodyText 文本守卫 ---
  const bodyErr = firstMatch(text, /Error:\s*([^\n]*页面应渲染内容[^\n]*)/)
  const expectedThreshold = firstMatch(text, /Expected:\s*>=\s*(\d+)/)
  const received = firstMatch(text, /Received:\s*(\d+)/)
  if (bodyErr || (expectedThreshold && received && /页面应渲染内容/.test(text) && /toBeGreaterThanOrEqual/.test(text))) {
    const route = bodyErr ? (bodyErr[1].match(/^\s*([^\s]+)\s+页面应渲染内容/) || [])[1] : null
    result.category = CATEGORY.BODY_TEXT
    result.detail = {
      route: route || null,
      expected: expectedThreshold ? Number(expectedThreshold[1]) : null,
      received: received ? Number(received[1]) : null,
    }
    return result
  }

  // --- 30 秒超时 ---
  const testTimeout = firstMatch(text, /Test timeout of (\d+)ms exceeded/)
  if (testTimeout) {
    const gotoTimeout = /page\.goto:\s*Test timeout of \d+ms exceeded/.test(text) ||
      /^-\s*navigating to\b/m.test(text) || /\bpage\.goto\s*\(/.test(frameText)
    const shotTimeout = /\btoHaveScreenshot\s*\(/.test(frameText) ||
      /Expect "toHaveScreenshot/.test(text)
    let where = 'other'
    if (gotoTimeout) where = 'page.goto'
    else if (shotTimeout) where = 'toHaveScreenshot'
    result.category = CATEGORY.TIMEOUT
    result.detail = {
      timeoutMs: Number(testTimeout[1]),
      where,
      frame: frameText ? frameText.split('\n')[0].trim().slice(0, 160) : null,
    }
    return result
  }

  // --- 其他断言（含元素不可见 / 文本不匹配等）---
  const generic = firstMatch(text, /Error:\s*([^\n]+)/)
  if (generic) {
    const exp = firstMatch(text, /Expected:\s*([^\n]+)/)
    const recv = firstMatch(text, /Received:\s*([^\n]+)/)
    const locator = firstMatch(text, /Locator:\s*([^\n]+)/)
    result.category = CATEGORY.UNKNOWN
    result.detail = {
      error: generic[1].trim().slice(0, 200),
      expected: exp ? exp[1].trim() : null,
      received: recv ? recv[1].trim() : null,
      locator: locator ? locator[1].trim() : null,
    }
    return result
  }

  result.detail = { error: '无法从错误块识别分类' }
  return result
}

function classifyTestBlocks(test) {
  const segments = []
  for (const block of test.blocks) {
    for (const seg of block.segments) {
      const hasContent = seg.lines.some((l) => l.trim() !== '')
      if (!hasContent) continue
      const cls = classifySegment(seg.lines)
      segments.push({ retry: seg.retry, ...cls })
    }
  }
  return segments
}

// 分类优先级：越靠前越"决定性"
const CATEGORY_PRIORITY = [
  CATEGORY.A11Y_VIOLATION,
  CATEGORY.A11Y_RENDER_EVIDENCE,
  CATEGORY.BASELINE_MISSING,
  CATEGORY.PIXEL,
  CATEGORY.BODY_TEXT,
  CATEGORY.TIMEOUT,
  CATEGORY.UNKNOWN,
]

function pickPrimaryCategory(segments) {
  if (segments.length === 0) return { category: CATEGORY.UNKNOWN, segment: null }
  // 决定性类别优先于超时；同类按错误块里的出现顺序
  const decisive = segments.filter((s) => s.category !== CATEGORY.TIMEOUT && s.category !== CATEGORY.UNKNOWN)
  if (decisive.length > 0) {
    const sorted = [...decisive].sort(
      (a, b) => CATEGORY_PRIORITY.indexOf(a.category) - CATEGORY_PRIORITY.indexOf(b.category)
    )
    return { category: sorted[0].category, segment: sorted[0] }
  }
  const timeouts = segments.filter((s) => s.category === CATEGORY.TIMEOUT)
  if (timeouts.length > 0) {
    // 原始 attempt 常只有裸 "Test timeout"（无栈帧），retry 才带 page.goto /
    // toHaveScreenshot 的定位。优先选信息量最大的那条，而不是出现顺序第一条。
    const score = (s) => (s.detail && s.detail.where === 'page.goto' ? 3
      : s.detail && s.detail.where === 'toHaveScreenshot' ? 2 : 1)
    const sorted = [...timeouts].sort((a, b) => score(b) - score(a))
    return { category: CATEGORY.TIMEOUT, segment: sorted[0] }
  }
  return { category: CATEGORY.UNKNOWN, segment: segments[0] }
}

// ---------------------------------------------------------------------------
// artifact：下载与索引
// ---------------------------------------------------------------------------

function listArtifacts(repo, runId) {
  const data = ghJson(['api', `repos/${repo}/actions/runs/${runId}/artifacts`], { allowFailure: true })
  if (!data || !Array.isArray(data.artifacts)) return []
  return data.artifacts.map((a) => ({ name: a.name, id: a.id, size: a.size_in_bytes, expired: a.expired }))
}

function downloadArtifact(runId, artifact, cacheDir, { refresh }) {
  const target = path.join(cacheDir, artifact.name)
  const marker = path.join(target, '.triage-complete')
  if (!refresh && fs.existsSync(marker)) {
    log(`缓存命中: ${artifact.name} → ${target}`)
    return target
  }
  fs.rmSync(target, { recursive: true, force: true })
  fs.mkdirSync(target, { recursive: true })
  log(`下载 artifact: ${artifact.name}（${(artifact.size / 1024 / 1024).toFixed(1)} MB）→ ${target}`)
  const res = gh(['run', 'download', String(runId), '-n', artifact.name, '-D', target], { allowFailure: true })
  if (!res.ok) {
    warn(`artifact ${artifact.name} 下载失败（可能已过期）: ${(res.stderr || '').trim().slice(0, 300)}`)
    return null
  }
  fs.writeFileSync(marker, `artifact=${artifact.name}\nid=${artifact.id}\n`, 'utf8')
  return target
}

function findFilesRecursive(dir, predicate, maxDepth = 4) {
  const out = []
  if (!fs.existsSync(dir)) return out
  const walk = (d, depth) => {
    if (depth > maxDepth) return
    let entries
    try {
      entries = fs.readdirSync(d, { withFileTypes: true })
    } catch {
      return
    }
    for (const e of entries) {
      const p = path.join(d, e.name)
      if (e.isDirectory()) walk(p, depth + 1)
      else if (predicate(p)) out.push(p)
    }
  }
  walk(dir, 0)
  return out
}

function readTextSafe(p) {
  try { return fs.readFileSync(p, 'utf8') } catch { return '' }
}

function parseErrorContextTestInfo(text) {
  const name = firstMatch(text, /^- Name:\s*(.+)$/m)
  const location = firstMatch(text, /^- Location:\s*(.+)$/m)
  if (!name) return null
  const parts = name[1].split(' >> ').map((s) => s.trim())
  const title = parts.length > 1 ? parts.slice(1).join(' › ') : parts[0]
  const loc = location ? location[1].trim() : ''
  const spec = loc.replace(/:\d+:\d+$/, '')
  return { spec, location: loc, title }
}

function errorDetailsSection(text) {
  const start = text.indexOf('# Error details')
  if (start < 0) return ''
  const rest = text.slice(start + '# Error details'.length)
  const next = rest.search(/^# /m)
  return next >= 0 ? rest.slice(0, next) : rest
}

function classifyErrorContext(text) {
  const section = errorDetailsSection(text)
  const lines = section.split(/\r?\n/)
  return classifySegment(lines)
}

function projectFromDirname(dirname, knownProjects) {
  let d = dirname.replace(/-retry\d+$/, '')
  const ordered = [...knownProjects].sort((a, b) => b.length - a.length)
  for (const p of ordered) {
    if (d === p || d.endsWith(`-${p}`)) return p
  }
  return ''
}

function buildVisualArtifactIndex(dir, knownProjects) {
  const index = new Map()
  if (!dir || !fs.existsSync(dir)) return index
  const contexts = findFilesRecursive(dir, (p) => path.basename(p) === 'error-context.md', 2)
  for (const file of contexts) {
    const text = readTextSafe(file)
    const info = parseErrorContextTestInfo(text)
    if (!info) continue
    const dirname = path.basename(path.dirname(file))
    const project = projectFromDirname(dirname, knownProjects)
    const retry = /-retry(\d+)$/.test(dirname) ? Number(dirname.match(/-retry(\d+)$/)[1]) : 0
    if (!specIsVisual(info.spec)) continue
    const cls = classifyErrorContext(text)
    const key = makeKey('visual regression', project, info.spec, info.title)
    if (!index.has(key)) index.set(key, [])
    index.get(key).push({ retry, project, ...info, ...cls, file })
  }
  return index
}

function specIsVisual(spec) {
  return /tests\/visual\//.test(spec) && !/\/a11y\//.test(spec)
}

function buildA11yArtifactIndex(dir, knownProjects) {
  const index = new Map()
  if (!dir || !fs.existsSync(dir)) return index
  const actuals = findFilesRecursive(dir, (p) => /-actual\.txt$/.test(p), 3)
  for (const actualPath of actuals) {
    const actualText = readTextSafe(actualPath)
    const expectedPath = actualPath.replace(/-actual\.txt$/, '-expected.txt')
    const expectedText = readTextSafe(expectedPath)
    const actual = parseA11ySnapshot(actualText)
    const expected = parseA11ySnapshot(expectedText)
    if (!actual) continue
    const project = actual.project || projectFromDirname(path.basename(path.dirname(actualPath)), knownProjects)
    if (!project) continue
    const infoFile = path.join(path.dirname(actualPath), 'error-context.md')
    const info = fs.existsSync(infoFile) ? parseErrorContextTestInfo(readTextSafe(infoFile)) : null
    const spec = info ? info.spec : 'tests/visual/a11y/a11y-baseline.spec.mjs'
    const title = info ? info.title : `${actual.page} baseline`
    const cls = classifyA11ySnapshotDiff(expected, actual)
    const key = makeKey('axe-core a11y', project, spec, title)
    if (!index.has(key)) index.set(key, [])
    index.get(key).push({ retry: 0, project, spec, location: info ? info.location : '', title, ...cls, file: actualPath })
  }
  return index
}

function parseA11ySnapshot(text) {
  if (!text) return null
  const pageM = firstMatch(text, /^page:\s*([^\s]+)/m)
  const projectM = firstMatch(text, /^project:\s*([^\s]+)/m)
  const evidenceM = firstMatch(text, /^render-evidence:\s*(\d+):(\d+)\s*$/m)
  const violM = firstMatch(text, /^violations:\s*(\d+)\s*$/m)
  return {
    page: pageM ? pageM[1] : '',
    project: projectM ? projectM[1] : '',
    renderEvidence: evidenceM ? `${evidenceM[1]}:${evidenceM[2]}` : null,
    violations: violM ? Number(violM[1]) : null,
    raw: text,
  }
}

function classifyA11ySnapshotDiff(expected, actual) {
  const cc = [...actual.raw.matchAll(/color-contrast/g)].length
  if (expected && actual && actual.violations !== null && expected.violations !== null &&
      actual.violations > expected.violations) {
    return {
      category: CATEGORY.A11Y_VIOLATION,
      detail: {
        expected: expected.violations,
        actual: actual.violations,
        colorContrastCount: cc || null,
        selectors: [],
      },
    }
  }
  if (cc > 0 && actual.violations !== null && expected && actual.violations > (expected.violations || 0)) {
    return {
      category: CATEGORY.A11Y_VIOLATION,
      detail: { expected: expected.violations, actual: actual.violations, colorContrastCount: cc, selectors: [] },
    }
  }
  if (expected && actual && expected.renderEvidence && actual.renderEvidence &&
      expected.renderEvidence !== actual.renderEvidence) {
    return {
      category: CATEGORY.A11Y_RENDER_EVIDENCE,
      detail: { expected: expected.renderEvidence, actual: actual.renderEvidence },
    }
  }
  return { category: CATEGORY.UNKNOWN, detail: { error: 'actual.txt 与 expected.txt 差异不在已知类别' } }
}

// ---------------------------------------------------------------------------
// 合并日志与 artifact
// ---------------------------------------------------------------------------

function buildRows(tests, visualIndex, a11yIndex) {
  const rows = []

  for (const test of tests.values()) {
    const segments = classifyTestBlocks(test)
    const { category, segment } = pickPrimaryCategory(segments)

    // artifact 补强：视觉像素值以 error-context.md 为准
    const artifactKey = makeKey(test.job, test.project, test.spec, test.title)
    const visualArtifacts = visualIndex.get(artifactKey) || []
    const a11yArtifacts = a11yIndex.get(artifactKey) || []

    let detail = segment ? { ...segment.detail } : {}
    let categoryOut = category

    if (visualArtifacts.length > 0) {
      const primaryArtifact =
        visualArtifacts.find((a) => a.retry === 0) || visualArtifacts[0]
      if (primaryArtifact.category === CATEGORY.PIXEL) {
        categoryOut = CATEGORY.PIXEL
        detail = { ...detail, ...primaryArtifact.detail, artifactFile: primaryArtifact.file }
      } else if (categoryOut === CATEGORY.UNKNOWN && primaryArtifact.category !== CATEGORY.UNKNOWN) {
        categoryOut = primaryArtifact.category
        detail = { ...detail, ...primaryArtifact.detail, artifactFile: primaryArtifact.file }
      } else if (!detail.artifactFile) {
        detail = { ...detail, artifactFile: primaryArtifact.file }
      }
    }

    if (a11yArtifacts.length > 0) {
      const a = a11yArtifacts[0]
      if (categoryOut === CATEGORY.A11Y_RENDER_EVIDENCE || categoryOut === CATEGORY.A11Y_VIOLATION) {
        detail = { ...detail, ...a.detail, artifactFile: a.file }
      } else {
        detail = { ...detail, artifactFile: a.file }
      }
      if (categoryOut === CATEGORY.UNKNOWN && a.category !== CATEGORY.UNKNOWN) {
        categoryOut = a.category
        detail = { ...a.detail, artifactFile: a.file }
      }
    }

    // 重试情况
    const attempts = test.failAttempts.length
    const retries = test.failAttempts.filter((a) => a.retry > 0).length
    const passRetry = test.passAttempts.some((p) => p.retry > 0)
    // job 级重跑时同一用例可能在另一次 job attempt 里通过（无 retry 标记）
    const recovered = passRetry || (test.passAttempts.length > 0 && test.failAttempts.length <= test.passAttempts.length)
    const finalFailed = !recovered

    const otherCategories = segments
      .filter((s) => s.category !== categoryOut && s.category !== CATEGORY.UNKNOWN)
      .map((s) => CATEGORY_LABEL[s.category])
    const uniqueOther = [...new Set(otherCategories)]

    rows.push({
      job: test.job,
      project: test.project,
      spec: test.spec,
      location: test.location,
      title: test.title,
      category: categoryOut,
      categoryLabel: CATEGORY_LABEL[categoryOut],
      detail,
      attempts,
      retries,
      durations: test.failAttempts.map((a) => a.duration).filter(Boolean),
      finalFailed,
      recovered,
      otherCategories: uniqueOther,
      source: 'log',
    })
  }

  // artifact-only（日志被截断 / 过期时兜底）
  const seen = new Set(rows.map((r) => makeKey(r.job, r.project, r.spec, r.title)))
  for (const [key, list] of visualIndex) {
    if (seen.has(key)) continue
    const [job, project, spec, title] = key.split('|')
    const a = list.find((x) => x.retry === 0) || list[0]
    rows.push({
      job, project, spec, title, location: a.location || '',
      category: a.category,
      categoryLabel: CATEGORY_LABEL[a.category],
      detail: { ...a.detail, artifactFile: a.file },
      attempts: list.length,
      retries: list.filter((x) => x.retry > 0).length,
      durations: [],
      finalFailed: true,
      recovered: false,
      otherCategories: [],
      source: 'artifact',
    })
  }
  for (const [key, list] of a11yIndex) {
    if (seen.has(key)) continue
    const [job, project, spec, title] = key.split('|')
    const a = list[0]
    rows.push({
      job, project, spec, title, location: a.location || '',
      category: a.category,
      categoryLabel: CATEGORY_LABEL[a.category],
      detail: { ...a.detail, artifactFile: a.file },
      attempts: list.length,
      retries: 0,
      durations: [],
      finalFailed: true,
      recovered: false,
      otherCategories: [],
      source: 'artifact',
    })
  }

  rows.sort((a, b) => {
    const ja = JOB_ORDER[a.job] ?? 9
    const jb = JOB_ORDER[b.job] ?? 9
    if (ja !== jb) return ja - jb
    if (a.spec !== b.spec) return a.spec.localeCompare(b.spec)
    if (a.project !== b.project) return a.project.localeCompare(b.project)
    return a.title.localeCompare(b.title)
  })
  return rows
}

// ---------------------------------------------------------------------------
// 关键数值 / 展示
// ---------------------------------------------------------------------------

function formatKeyNumbers(row) {
  const d = row.detail || {}
  switch (row.category) {
    case CATEGORY.PIXEL:
      return [
        d.pixels != null ? `${d.pixels} px` : null,
        d.ratio != null ? `ratio ${d.ratio}` : null,
        d.snapshot ? `snapshot ${d.snapshot}` : null,
      ].filter(Boolean).join(' / ')
    case CATEGORY.BODY_TEXT:
      return [
        d.route ? `${d.route}` : null,
        d.expected != null ? `阈值 ${d.expected}` : null,
        d.received != null ? `Received ${d.received}` : null,
      ].filter(Boolean).join(' / ')
    case CATEGORY.TIMEOUT:
      return [
        d.where || '超时',
        d.timeoutMs ? `${d.timeoutMs}ms` : null,
        row.durations.length ? `耗时 ${row.durations.join(' / ')}` : null,
        row.retries > 0 ? `retry ×${row.retries}` : null,
      ].filter(Boolean).join(' / ')
    case CATEGORY.A11Y_VIOLATION:
      return [
        d.expected != null && d.actual != null ? `violations ${d.expected}→${d.actual}` : null,
        d.colorContrastCount ? `color-contrast ×${d.colorContrastCount}` : null,
        d.selectors && d.selectors.length ? d.selectors.join(' ') : null,
      ].filter(Boolean).join(' / ')
    case CATEGORY.A11Y_RENDER_EVIDENCE:
      return d.expected && d.actual ? `expected ${d.expected} → actual ${d.actual}` : ''
    case CATEGORY.BASELINE_MISSING:
      return d.snapshot ? `snapshot ${d.snapshot}` : ''
    default:
      return [
        d.error || null,
        d.expected ? `Expected ${d.expected}` : null,
        d.received ? `Received ${d.received}` : null,
        d.locator ? `Locator ${d.locator}` : null,
        row.durations.length ? `耗时 ${row.durations.join(' / ')}` : null,
      ].filter(Boolean).join(' / ')
  }
}

function formatCategory(row) {
  let label = row.categoryLabel
  if (row.otherCategories && row.otherCategories.length > 0) {
    label += `（另: ${row.otherCategories.join('、')}）`
  } else if (row.attempts > 1 && row.retries > 0) {
    label += `（原始 + retry ×${row.attempts - 1}）`
  } else if (row.attempts > 1) {
    // a11y 配置 retries: 0；同一用例出现两次失败 = job 被重跑过一次
    label += `（job 重跑 ×${row.attempts}）`
  }
  if (row.recovered) label += '（重跑后转绿）'
  return label
}

function escapeCell(s) {
  return String(s == null ? '' : s).replace(/\|/g, '\\|').replace(/\r?\n/g, ' ')
}

function renderMarkdown(meta, rows, summary, cacheDir) {
  const out = []
  out.push(`# Playwright 失败分诊 — run ${meta.databaseId}`)
  out.push('')
  out.push(`- workflow: ${meta.workflowName || ''}`)
  out.push(`- branch: ${meta.headBranch || ''}   conclusion: ${meta.conclusion || ''}`)
  out.push(`- run: ${meta.url || ''}`)
  out.push(`- 数据源: gh run view --log-failed${cacheDir ? ` + artifact 缓存 ${cacheDir}` : ''}`)
  out.push('')
  out.push('> 只读分诊：未修改基线、未重录、未重跑、未执行任何写操作。')
  out.push('')
  out.push('| job | project | spec | 用例名 | 分类 | 关键数值 | 建议动作 |')
  out.push('|---|---|---|---|---|---|---|')
  for (const row of rows) {
    out.push([
      `| ${escapeCell(row.job)}`,
      escapeCell(row.project),
      escapeCell(row.spec),
      escapeCell(row.title),
      escapeCell(formatCategory(row)),
      escapeCell(formatKeyNumbers(row)),
      `${escapeCell(CATEGORY_SUGGESTION[row.category])} |`,
    ].join(' | '))
  }
  out.push('')
  out.push('## 汇总')
  out.push('')
  out.push(`- job: ${summary.jobLine}`)
  out.push(`- 原始失败 attempt 行: ${summary.rawFailLines}（含 retry）`)
  out.push(`- 去重后 unique 用例: ${summary.uniqueTests}（最终失败 ${summary.finalFailed} / 重试或 job 重跑后转绿 ${summary.recovered}）`)
  out.push(`- retry 行: ${summary.retryLines}`)
  out.push(`- 分类（按主分类）: ${summary.categoryLine}`)
  out.push(`- 未识别（unknown）: ${summary.unknownCount} 条 → 需人工查看 error-context.md / trace.zip`)
  out.push(`- 耗时: ${summary.elapsedMs} ms`)
  if (cacheDir) out.push(`- artifact 缓存目录: ${cacheDir}`)
  out.push('')
  return out.join('\n')
}

function summarize(meta, tests, rows, elapsedMs) {
  const rawFailLines = [...tests.values()].reduce((n, t) => n + t.failAttempts.length, 0)
  const retryLines = [...tests.values()].reduce(
    (n, t) => n + t.failAttempts.filter((a) => a.retry > 0).length, 0
  )
  const uniqueTests = rows.length
  const finalFailed = rows.filter((r) => r.finalFailed).length
  const recovered = rows.filter((r) => r.recovered).length
  const unknownCount = rows.filter((r) => r.category === CATEGORY.UNKNOWN).length

  const counts = new Map()
  for (const row of rows) counts.set(row.category, (counts.get(row.category) || 0) + 1)
  const orderedCategories = CATEGORY_PRIORITY
    .filter((c) => counts.has(c))
    .map((c) => `${CATEGORY_LABEL[c]} ${counts.get(c)}`)
  const categoryLine = orderedCategories.length ? orderedCategories.join(' / ') : '无'

  const perJob = new Map()
  for (const row of rows) perJob.set(row.job, (perJob.get(row.job) || 0) + 1)
  const jobLine = [...perJob.entries()].map(([j, n]) => `${j} ${n}`).join(' / ') || '无'

  const failedJobs = (meta.jobs || [])
    .filter((j) => j.conclusion && j.conclusion !== 'success' && j.conclusion !== 'skipped')
    .map((j) => `${j.name}=${j.conclusion}`)

  return {
    rawFailLines,
    retryLines,
    uniqueTests,
    finalFailed,
    recovered,
    unknownCount,
    categoryLine,
    jobLine,
    failedJobs,
    elapsedMs,
    counts: Object.fromEntries(counts),
  }
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

function main() {
  const started = Date.now()
  const opts = parseArgs(process.argv.slice(2))
  const runId = resolveRunId(opts)
  const repo = resolveRepo()

  const meta = ghJson([
    'run', 'view', runId,
    '--json', 'databaseId,workflowName,headBranch,conclusion,status,url,createdAt,jobs,displayTitle',
  ])
  if (!meta) fail(`找不到 run ${runId}`)

  log(`run ${runId}: ${meta.workflowName} / ${meta.headBranch} / ${meta.conclusion}`)

  // 1) 失败日志
  let logRaw = ''
  const logRes = gh(['run', 'view', runId, '--log-failed'], { allowFailure: true })
  if (!logRes.ok) {
    warn(`gh run view --log-failed 失败: ${(logRes.stderr || '').trim().slice(0, 400)}`)
  } else {
    logRaw = logRes.stdout
  }

  const tests = collectFromLog(logRaw)
  log(`日志解析: ${tests.size} 个 unique 失败用例，${[...tests.values()].reduce((n, t) => n + t.failAttempts.length, 0)} 条失败 attempt 行`)

  // 2) artifact
  // cache 按 runId 再分一层：同一个 --cache-dir 复用于多个 run 时不会互相覆盖
  const cacheDir = path.join(opts.cacheDir || CACHE_ROOT, runId)
  let visualDir = null
  let a11yDir = null
  if (opts.artifacts) {
    const artifacts = listArtifacts(repo, runId)
    const byName = new Map(artifacts.map((a) => [a.name, a]))
    const failedJobNames = new Set(
      (meta.jobs || [])
        .filter((j) => j.conclusion && j.conclusion !== 'success' && j.conclusion !== 'skipped')
        .map((j) => j.name)
    )
    const needVisual = failedJobNames.has('visual regression') || [...tests.values()].some((t) => t.job === 'visual regression')
    const needA11y = failedJobNames.has('axe-core a11y') || [...tests.values()].some((t) => t.job === 'axe-core a11y')

    if (needVisual && byName.has(VISUAL_ARTIFACT)) {
      visualDir = downloadArtifact(runId, byName.get(VISUAL_ARTIFACT), cacheDir, opts)
    } else if (needVisual) {
      warn(`没有找到 ${VISUAL_ARTIFACT} artifact（可能已过期或 job 未上传）`)
    }
    if (needA11y && byName.has(A11Y_ARTIFACT)) {
      a11yDir = downloadArtifact(runId, byName.get(A11Y_ARTIFACT), cacheDir, opts)
    } else if (needA11y) {
      warn(`没有找到 ${A11Y_ARTIFACT} artifact（可能已过期或 job 未上传）`)
    }
    if (needA11y && byName.has(A11Y_SNAPSHOT_ARTIFACT)) {
      downloadArtifact(runId, byName.get(A11Y_SNAPSHOT_ARTIFACT), cacheDir, opts)
    }
    if (visualDir || a11yDir) log(`artifact 缓存目录: ${cacheDir}`)
  } else {
    log('按 --no-artifacts 跳过 artifact 下载')
  }

  const knownProjects = new Set(['mobile-iphone14', 'desktop-chrome', 'harmonyos-arkweb', 'mobile-comments', 'desktop-comments'])
  for (const t of tests.values()) if (t.project) knownProjects.add(t.project)

  const visualIndex = visualDir ? buildVisualArtifactIndex(visualDir, knownProjects) : new Map()
  const a11yIndex = a11yDir ? buildA11yArtifactIndex(a11yDir, knownProjects) : new Map()

  const rows = buildRows(tests, visualIndex, a11yIndex)
  const elapsedMs = Date.now() - started
  const summary = summarize(meta, tests, rows, elapsedMs)

  if (opts.json) {
    const payload = {
      run: {
        id: Number(runId),
        workflow: meta.workflowName,
        branch: meta.headBranch,
        conclusion: meta.conclusion,
        url: meta.url,
        createdAt: meta.createdAt,
      },
      cacheDir: opts.artifacts ? cacheDir : null,
      summary,
      rows: rows.map((r) => ({
        job: r.job,
        project: r.project,
        spec: r.spec,
        location: r.location,
        title: r.title,
        category: r.category,
        categoryLabel: r.categoryLabel,
        keyNumbers: formatKeyNumbers(r),
        detail: r.detail,
        attempts: r.attempts,
        retries: r.retries,
        finalFailed: r.finalFailed,
        recovered: r.recovered,
        otherCategories: r.otherCategories,
        suggestion: CATEGORY_SUGGESTION[r.category],
        source: r.source,
      })),
    }
    console.log(JSON.stringify(payload, null, 2))
  } else {
    console.log(renderMarkdown(meta, rows, summary, opts.artifacts ? cacheDir : null))
  }

  if (summary.failedJobs && summary.failedJobs.length > 0) {
    log(`失败 job: ${summary.failedJobs.join(' / ')}`)
  }
  log(`完成，耗时 ${elapsedMs} ms`)
}

main()