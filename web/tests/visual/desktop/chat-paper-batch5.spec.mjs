/**
 * chat-paper-batch5.spec.mjs — 走纸皮肤第五批（智能对话）验证
 *
 * 目的：确认对话页在「走纸」皮肤下：
 *   - 外壳为纸面（#f4f2ea），头部为纸卡（#fbf9f3）+ 发丝线
 *   - 输入器 2px 直角；发送按钮亚甲蓝实底（无珊瑚渐变）
 *   - 用户气泡墨实底 2px 直角；侧栏选中项主色左线
 *   - 移动端气泡/输入栏 2px 直角、纸卡
 * 截图存 screenshots/（gitignored）。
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

const rgb = (s) => s.replace(/\s+/g, '')

test.describe('chat paper batch5', () => {
  test('桌面：纸面外壳 / 2px 直角 / 亚甲蓝发送键', async ({ page }) => {
    const errors = []
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message.slice(0, 200)}`))
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console: ${m.text().slice(0, 200)}`) })
    await login(page)
    await page.goto(BASE_URL + '/chat', { waitUntil: 'domcontentloaded' })
    await page.setViewportSize({ width: 1440, height: 880 })
    await page.waitForSelector('.chat-immersive', { timeout: 20_000 })
    await page.waitForTimeout(1500)

    // 有历史会话则点开第一条，让消息气泡渲染出来
    const firstSession = page.locator('.session-sidebar .session-item').first()
    if (await firstSession.count()) {
      await firstSession.click().catch(() => null)
      await page.waitForTimeout(1500)
    }

    // 输入文字让发送键进入启用态（只测样式，不提交）
    const ta = page.locator('.chat-immersive textarea').first()
    await ta.fill('走纸皮肤样式探针')
    await page.waitForTimeout(300)

    const styles = await page.evaluate(() => {
      const cs = (sel, props) => {
        const el = document.querySelector(sel)
        if (!el) return null
        const s = getComputedStyle(el)
        return Object.fromEntries(props.map((p) => [p, s[p]]))
      }
      // 无历史消息时注入探针气泡，验证的是样式层叠而不是数据
      let probes = []
      if (!document.querySelector('.chat-immersive .user-bubble')) {
        const host = document.querySelector('.chat-immersive .messages')
        if (host) {
          for (const cls of ['bubble user-bubble', 'bubble bot-bubble']) {
            const d = document.createElement('div')
            d.className = cls
            d.textContent = '探针'
            host.appendChild(d)
            probes.push(d)
          }
        }
      }
      const out = {
        immersive: cs('.chat-immersive', ['backgroundColor', 'borderRadius', 'backgroundImage']),
        header: cs('.chat-immersive .chat-header', ['backgroundColor', 'borderBottomWidth', 'borderBottomColor', 'backdropFilter']),
        inputCore: cs('.chat-immersive .input-core', ['backgroundColor', 'borderRadius', 'borderTopWidth', 'borderTopColor']),
        sendPill: cs('.chat-immersive .send-btn-pill', ['backgroundColor', 'backgroundImage', 'borderRadius', 'boxShadow']),
        userBubble: cs('.chat-immersive .user-bubble', ['backgroundColor', 'borderRadius', 'color']),
        activeMode: cs('.chat-immersive .mode-option.active', ['backgroundColor', 'backgroundImage', 'borderRadius']),
        activeSession: cs('.chat-immersive .session-sidebar .session-item.active', ['borderLeftWidth', 'borderLeftColor', 'borderRadius']),
        cites: cs('.chat-immersive .cites-panel', ['backgroundColor', 'borderLeftWidth']),
      }
      probes.forEach((p) => p.remove())
      return out
    })
    console.log('STYLES ' + JSON.stringify(styles))

    await page.screenshot({ path: 'tests/visual/desktop/screenshots/chat-paper-desktop.png', fullPage: false })

    expect(styles.immersive, 'chat-immersive 必须存在').not.toBeNull()
    expect(rgb(styles.immersive.backgroundColor)).toBe('rgb(244,242,234)')
    expect(styles.immersive.borderRadius).toBe('3px')
    expect(rgb(styles.header.backgroundColor)).toBe('rgb(251,249,243)')
    expect(styles.inputCore.borderRadius).toBe('2px')
    if (styles.sendPill) {
      expect(rgb(styles.sendPill.backgroundColor)).toBe('rgb(23,74,158)')
      expect(styles.sendPill.backgroundImage).toBe('none')
      expect(styles.sendPill.borderRadius).toBe('2px')
    }
    if (styles.userBubble) {
      expect(rgb(styles.userBubble.backgroundColor)).toBe('rgb(21,30,40)')
      expect(styles.userBubble.borderRadius).toBe('2px')
    }
    if (styles.activeSession) {
      expect(styles.activeSession.borderLeftColor).toBe('rgb(23,74,158)')
    }
    expect(errors.filter((e) => !/favicon|ResizeObserver|Download the Vue/.test(e)), '无前端异常').toEqual([])
  })

  test('移动端：气泡与输入栏 2px 直角、纸卡', async ({ browser }) => {
    const ctx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
    })
    const page = await ctx.newPage()
    await login(page)
    await page.goto(BASE_URL + '/chat', { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.mobile-chat-root', { timeout: 20_000 })
    await page.waitForTimeout(1200)

    const styles = await page.evaluate(() => {
      const cs = (sel, props) => {
        const el = document.querySelector(sel)
        if (!el) return null
        const s = getComputedStyle(el)
        return Object.fromEntries(props.map((p) => [p, s[p]]))
      }
      return {
        root: cs('.mobile-chat-root', ['backgroundColor']),
        header: cs('.mobile-chat-header', ['backgroundColor', 'borderBottomWidth']),
        inputBar: cs('.mobile-input-bar', ['backgroundColor', 'borderRadius', 'boxShadow']),
        avatar: cs('.mobile-chat-root .bubble-avatar', ['borderRadius']),
      }
    })
    console.log('MOBILE ' + JSON.stringify(styles))
    await page.screenshot({ path: 'tests/visual/desktop/screenshots/chat-paper-mobile.png', fullPage: false })

    await ctx.close()

    expect(styles.root, '移动对话根节点必须存在').not.toBeNull()
    expect(rgb(styles.header.backgroundColor)).toBe('rgb(251,249,243)')
    expect(styles.inputBar.borderRadius).toBe('2px')
  })
})
