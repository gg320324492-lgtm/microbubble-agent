/**
 * theme-dark-shell.spec.mjs — 暗色主题外壳一致性回归（2026-12-10）
 *
 * 回归：paper-theme 曾把外壳 --dg-* 亮色令牌写成无条件 !important，
 * 导致暗色主题下「内容区变暗、侧栏/顶栏仍是亮纸」。
 */
import { test, expect } from '@playwright/test'

const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1'
const TEST_TOKEN = process.env.TEST_TOKEN || ''
const USERNAME = process.env.TEST_USERNAME || 'xiaoqi_testbot'
const PASSWORD = process.env.TEST_PASSWORD || 'testbot_pass_2026'

// 登录态：优先用 TEST_TOKEN 注入（测试账号停用后不能再走账号密码）。
async function login(page) {
  if (TEST_TOKEN) {
    await page.addInitScript((data) => {
      localStorage.setItem('access_token', data.token)
    }, { token: TEST_TOKEN })
    return
  }
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' })
  await page.waitForURL(/\/(login|dashboard|chat)/, { timeout: 15_000 }).catch(() => null)
  if (page.url().includes('/login')) {
    await page.locator('input[name="username"], input[placeholder*="账号"], input[placeholder*="用户名"], input[type="text"]:not([readonly])').first().fill(USERNAME)
    await page.locator('input[type="password"]').first().fill(PASSWORD)
    await page.locator('button:has-text("进入工作台"), button[type="submit"], button:has-text("登录")').first().click()
    await page.waitForURL(/\/(dashboard|chat|tasks)/, { timeout: 20_000 })
  }
}

const rgb = (s) => s.replace(/\s+/g, '')
const isDark = (s) => {
  const m = s.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/)
  return m ? (Number(m[1]) + Number(m[2]) + Number(m[3])) / 3 < 90 : false
}

const ROUTES = [
  ['/dashboard', '.dashboard, .dash-page, .mobile-dashboard-root'],
  ['/knowledge', '.knowledge-view, .mobile-knowledge-root'],
  ['/meetings/room', '.desktop-meeting-room'],
  ['/settings', '.settings-workbench, .mobile-settings-view'],
]

test('暗色主题：外壳与内容一起变暗（不再亮壳暗内容）', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('theme', 'dark'))
  await login(page)

  for (const [route, sel] of ROUTES) {
    await page.goto(BASE_URL + route, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector(sel, { timeout: 20_000 }).catch(() => null)
    await page.waitForTimeout(700)
    const styles = await page.evaluate(() => {
      const get = (el) => el ? getComputedStyle(el).backgroundColor : null
      return {
        theme: document.documentElement.getAttribute('data-theme'),
        aside: get(document.querySelector('.aside')),
        header: get(document.querySelector('.header')),
        content: get(document.querySelector('.desktop-meeting-room, .dashboard, .dash-page, .knowledge-view, .settings-workbench')),
      }
    })
    console.log('THEME_STYLES', route, JSON.stringify(styles))
    expect(styles.theme, `${route} 应为 dark`).toBe('dark')
    if (styles.aside) expect(isDark(styles.aside), `${route} aside 应暗色: ${styles.aside}`).toBe(true)
    if (styles.header) expect(isDark(styles.header), `${route} header 应暗色: ${styles.header}`).toBe(true)
    if (styles.content) expect(isDark(styles.content), `${route} content 应暗色: ${styles.content}`).toBe(true)
  }
  await page.screenshot({ path: 'tests/visual/desktop/screenshots/theme-dark-shell.png', fullPage: false })
})

test('亮色主题仍为纸面（回归）', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('theme', 'light'))
  await login(page)
  await page.goto(BASE_URL + '/dashboard', { waitUntil: 'domcontentloaded' })
  await page.waitForTimeout(800)
  const styles = await page.evaluate(() => {
    const get = (el) => el ? getComputedStyle(el).backgroundColor : null
    return { theme: document.documentElement.getAttribute('data-theme'), aside: get(document.querySelector('.aside')), header: get(document.querySelector('.header')) }
  })
  console.log('LIGHT_STYLES', JSON.stringify(styles))
  expect(styles.theme).toBe('light')
  if (styles.aside) expect(rgb(styles.aside)).not.toBe('rgba(0,0,0,0)')
  if (styles.aside) expect(isDark(styles.aside)).toBe(false)
  if (styles.header) expect(isDark(styles.header)).toBe(false)
})
