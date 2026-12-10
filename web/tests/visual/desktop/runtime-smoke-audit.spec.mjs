/**
 * runtime-smoke-audit.spec.mjs — 底层审计后的运行时冒烟（临时）
 *
 * 1) ECharts 按需化后，KB 监控页仍能真实渲染 canvas（不再拉全量包）
 * 2) useUiZoom 挂到 App 壳后，Alt +/= 全站生效且能复位
 */

import { test, expect } from '@playwright/test'

const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1'
const USERNAME = 'xiaoqi_testbot'
const PASSWORD = 'testbot_pass_2026'

async function login(page) {
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' })
  await page.waitForURL(/\/(login|dashboard|chat)/, { timeout: 15_000 }).catch(() => null)
  if (page.url().includes('/login')) {
    await page.locator('input[name="username"], input[placeholder*="账号"], input[placeholder*="用户名"], input[type="text"]:not([readonly])').first().fill(USERNAME)
    await page.locator('input[type="password"]').first().fill(PASSWORD)
    await page.locator('button:has-text("进入工作台"), button[type="submit"], button:has-text("登录")').first().click()
    await page.waitForURL(/\/(dashboard|chat|tasks)/, { timeout: 20_000 })
  }
}

test('KB 监控图表在浏览器中真实渲染（echarts/core 按需）', async ({ page }) => {
  const errors = []
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message.slice(0, 200)}`))
  await login(page)
  await page.goto(BASE_URL + '/admin/kb-monitor', { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.kb-monitor-view', { timeout: 20_000 })
  await page.waitForTimeout(3500)
  const canvasCount = await page.locator('.kb-monitor-view .chart-canvas canvas').count()
  console.log('CANVAS_COUNT', canvasCount)
  await page.screenshot({ path: 'tests/visual/desktop/screenshots/audit-kb-monitor.png', fullPage: false })
  expect(canvasCount).toBeGreaterThan(0)
  expect(errors.filter((e) => !/favicon|ResizeObserver/.test(e))).toEqual([])
})

test('全局缩放快捷键在任意页面生效并可复位', async ({ page }) => {
  await login(page)
  await page.goto(BASE_URL + '/dashboard', { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.dashboard, .dash-page, .mobile-dashboard-root', { timeout: 20_000 }).catch(() => null)
  await page.waitForTimeout(800)
  const read = () => page.evaluate(() => document.documentElement.style.getPropertyValue('--ui-zoom'))
  const z0 = await read()
  await page.keyboard.press('Alt+Equal')
  await page.waitForTimeout(500)
  const z1 = await read()
  await page.keyboard.press('Alt+0')
  await page.waitForTimeout(600)
  const z2 = await read()
  console.log('ZOOM', z0, z1, z2)
  expect(Number(z1)).toBeGreaterThan(1)
  expect(Number(z2)).toBe(1)
})

test('听会页「返回」回会议列表（不再回首页）', async ({ page }) => {
  await login(page)
  await page.goto(BASE_URL + '/meetings/room', { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.desktop-meeting-room', { timeout: 20_000 })
  await page.waitForTimeout(800)
  await page.locator('.room-header .el-page-header__back').click()
  await page.waitForURL(/\/meetings(\?|$)/, { timeout: 10_000 })
  expect(new URL(page.url()).pathname).toBe('/meetings')
})
