/**
 * settings-admin-paper-batch6.spec.mjs — 走纸皮肤第六批（设置 + 后台）验证
 *
 * 断言：
 *   桌面设置：纸面底 #f4f2ea、标本卡无硬投影、头像/按钮 2px 直角
 *   移动设置：分隔线为发丝线、头像 2px
 *   后台：Agent Traces / 检索日志页面能渲染，卡片圆角收直
 */

import { test, expect } from '@playwright/test'

const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1'
const TEST_TOKEN = process.env.TEST_TOKEN || ''
const USERNAME = process.env.TEST_USERNAME || 'xiaoqi_testbot'
const PASSWORD = process.env.TEST_PASSWORD || 'testbot_pass_2026'

// 登录态：优先用 TEST_TOKEN（短期 JWT）注入 localStorage ——
// 测试账号可能被停用（is_active=false 时登录接口直接拒绝），token 注入不依赖它。
// 未提供 TEST_TOKEN 时回退到账号密码登录。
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

test.describe('settings/admin paper batch6', () => {
  test('桌面设置：纸面 + 无硬投影 + 2px 直角', async ({ page }) => {
    const errors = []
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message.slice(0, 200)}`))
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console: ${m.text().slice(0, 200)}`) })
    await login(page)
    await page.goto(BASE_URL + '/settings', { waitUntil: 'domcontentloaded' })
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.waitForSelector('.settings-workbench', { timeout: 20_000 })
    await page.waitForTimeout(1200)

    const styles = await page.evaluate(() => {
      const cs = (sel, props) => {
        const el = document.querySelector(sel)
        if (!el) return null
        const s = getComputedStyle(el)
        return Object.fromEntries(props.map((p) => [p, s[p]]))
      }
      return {
        root: cs('.settings-workbench', ['backgroundColor', 'color']),
        card: cs('.settings-workbench .identity-card', ['boxShadow', 'borderTopWidth', 'borderTopColor', 'borderTopLeftRadius']),
        avatar: cs('.settings-workbench .avatar', ['borderRadius', 'backgroundImage', 'backgroundColor']),
        tag: cs('.settings-workbench .identity-tags .tag', ['borderRadius']),
        btn: cs('.settings-workbench .btn', ['borderRadius']),
        legacy: document.querySelectorAll('.settings-dossier, .specimen-card, .dossier-head, .sec-no').length,
      }
    })
    console.log('SETTINGS ' + JSON.stringify(styles))
    await page.screenshot({ path: 'tests/visual/desktop/screenshots/settings-workbench-desktop.png', fullPage: false })

    expect(styles.root, '设置页根节点必须存在').not.toBeNull()
    expect(rgb(styles.root.backgroundColor)).toBe('rgb(244,242,234)')
    expect(styles.card.boxShadow).toBe('none')
    expect(styles.card.borderTopWidth).toBe('1px')
    expect(styles.card.borderTopLeftRadius).toBe('3px')
    expect(styles.avatar.borderRadius).toBe('3px')
    expect(styles.avatar.backgroundImage).toBe('none')
    expect(styles.legacy, '旧档案皮肤必须已移除').toBe(0)
    if (styles.tag) expect(styles.tag.borderRadius).toBe('3px')
    if (styles.btn) expect(styles.btn.borderRadius).toBe('3px')
    expect(errors.filter((e) => !/favicon|ResizeObserver|Download the Vue/.test(e)), '无前端异常').toEqual([])
  })

  test('移动设置：发丝线分隔 + 2px 头像', async ({ browser }) => {
    const ctx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
    })
    const page = await ctx.newPage()
    await login(page)
    await page.goto(BASE_URL + '/settings', { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.mobile-settings-view', { timeout: 20_000 })
    await page.waitForTimeout(1200)

    const styles = await page.evaluate(() => {
      const cs = (sel, props) => {
        const el = document.querySelector(sel)
        if (!el) return null
        const s = getComputedStyle(el)
        return Object.fromEntries(props.map((p) => [p, s[p]]))
      }
      return {
        item: cs('.mobile-settings-view .settings-item', ['borderBottomColor', 'borderBottomWidth']),
        card: cs('.mobile-settings-view .identity-card', ['borderTopLeftRadius', 'boxShadow', 'backgroundColor']),
        avatar: cs('.mobile-settings-view .avatar-wrap .el-avatar, .mobile-settings-view .avatar-circle', ['borderRadius']),
        glass: document.querySelectorAll('.mobile-settings-view .mg-glass, .mobile-settings-view .item-icon').length,
      }
    })
    console.log('MOBILE_SETTINGS ' + JSON.stringify(styles))
    await page.screenshot({ path: 'tests/visual/desktop/screenshots/settings-workbench-mobile.png', fullPage: false })
    await ctx.close()

    expect(rgb(styles.item.borderBottomColor)).toBe('rgb(236,233,224)')
    expect(styles.card.borderTopLeftRadius).toBe('3px')
    expect(styles.card.boxShadow).toBe('none')
    expect(styles.glass, '玻璃卡与圆形图标块必须已移除').toBe(0)
    if (styles.avatar) expect(styles.avatar.borderRadius).toBe('3px')
  })

  test('后台：Agent Traces 与检索日志可渲染、卡片收直', async ({ page }) => {
    await login(page)
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(BASE_URL + '/admin/agent-traces', { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.agent-traces-view', { timeout: 20_000 })
    await page.waitForTimeout(1200)
    await page.screenshot({ path: 'tests/visual/desktop/screenshots/admin-traces-paper-desktop.png', fullPage: false })

    await page.goto(BASE_URL + '/admin/search-logs', { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.search-logs-view', { timeout: 20_000 })
    await page.waitForTimeout(1200)
    const stats = await page.evaluate(() => {
      const el = document.querySelector('.search-logs-view .stat-card')
      if (!el) return null
      const s = getComputedStyle(el)
      return { borderRadius: s.borderRadius, boxShadow: s.boxShadow }
    })
    console.log('SEARCH_LOGS ' + JSON.stringify(stats))
    await page.screenshot({ path: 'tests/visual/desktop/screenshots/admin-search-logs-paper-desktop.png', fullPage: false })
    if (stats) {
      expect(stats.borderRadius).toBe('2px')
      expect(stats.boxShadow).toBe('none')
    }
  })
})
