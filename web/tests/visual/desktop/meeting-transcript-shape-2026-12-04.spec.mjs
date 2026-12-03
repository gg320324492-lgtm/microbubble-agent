/**
 * meeting-transcript-shape-2026-12-04.spec.mjs
 *
 * 2026-12-04 转录条目形状收拢（app/services/meeting_transcript.py）后的浏览器端验证。
 *
 * 事故：会议 85 的 transcript_polished 条目只有 `text_polished` 键 ⇒ 前端读 `seg.text`
 * 整屏转录正文为空。后端在 API 边界归一后，前端只应见到 speaker/text/start/end。
 *
 * 验证点：
 *   1. 相邻探针：GET /api/v1/meetings/{id} 的 transcript_polished[0] = 规范形状
 *      （有 text/start/end，无历史别名 text_polished / ts）
 *   2. 转录记录 tab 的正文**不再为空**（事故回归）
 *   3. 已渲染的 .transcript-text 没有空行
 *   4. 时间戳跳转按钮可见（start = 0.0 也必须显示 —— 旧代码 v-if="entry.ts" 会把它藏掉）
 *   5. 无 pageerror / console error
 *
 * 运行 (web 目录):
 *   MB_E2E_TOKEN=<jwt> BASE_URL=http://127.0.0.1 \
 *   npx playwright test tests/visual/desktop/meeting-transcript-shape-2026-12-04.spec.mjs \
 *     --project=desktop-chrome --reporter=list
 *
 * token 签发 (不落仓库、不打印):
 *   MB_E2E_TOKEN=$(docker exec microbubble-agent-app-1 python -c \
 *     "from app.core.security import create_access_token; print(create_access_token({'sub':'58'}))")
 */

import { test, expect } from '@playwright/test'

const MEETING_ID = Number(process.env.MB_E2E_MEETING_ID || 85)
const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1'

test('转录规范形状: API 边界归一 + 正文可见 + 时间戳可跳转', async ({ page, request }) => {
  const token = process.env.MB_E2E_TOKEN
  if (!token) throw new Error('缺少 MB_E2E_TOKEN 环境变量')
  const pageErrors = []
  const consoleErrors = []
  page.on('pageerror', (err) => pageErrors.push(String(err)))
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text())
  })

  // ---- 1. 相邻探针: API 边界 ----
  const resp = await request.get(`${BASE_URL}/api/v1/meetings/${MEETING_ID}`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  expect(resp.status()).toBe(200)
  const body = await resp.json()
  const pol0 = body.transcript_polished?.[0]
  expect(pol0).toBeTruthy()
  for (const key of ['speaker', 'text', 'start', 'end']) {
    expect(pol0).toHaveProperty(key)
  }
  expect(pol0).not.toHaveProperty('text_polished')
  expect(pol0).not.toHaveProperty('ts')
  expect(String(pol0.text).trim().length).toBeGreaterThan(0)

  // ---- 2. 页面: 正文可见 ----
  await page.addInitScript((t) => localStorage.setItem('access_token', t), token)
  await page.goto(`/meetings/${MEETING_ID}`, { waitUntil: 'domcontentloaded' })
  await page.locator('.tabstrip, .tab-strip').getByText('转录记录').click()

  const firstText = page.locator('.transcript-text').first()
  await expect(firstText).toBeVisible({ timeout: 15_000 })
  // 页面可能对「polished == raw」的段再调一次 LLM 润色（autoPolishIfNeeded），
  // 所以这里只断言「有正文」而不锁死具体文字；具体文字由上面的 API 探针负责。
  expect((await firstText.textContent()).trim().length).toBeGreaterThan(0)

  // ---- 3. 没有空正文行 ----
  const blank = await page.locator('.transcript-text').evaluateAll(
    (els) => els.filter((el) => !el.textContent.trim()).length,
  )
  expect(blank).toBe(0)

  // ---- 4. 时间戳跳转按钮 ----
  const ts = page.locator('.transcript-ts.ts-seek').first()
  await expect(ts).toBeVisible()
  await expect(ts).toContainText('00:00')

  await page.screenshot({
    path: 'tests/visual/desktop/screenshots/meeting-transcript-shape-2026-12-04.png',
    fullPage: false,
  })

  // ---- 5. 错误 ----
  const realErrors = consoleErrors.filter((t) => !/ERR_ABORTED|notifications\/ws/.test(t))
  expect(pageErrors).toEqual([])
  expect(realErrors).toEqual([])
})
