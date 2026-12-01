/* ============================================================
   移动端 UI 重设计 · 共享交互 (app.js)  v2
   修复：TabBar 用 .on 类切页（不再依赖 hidden 属性）
   ============================================================ */
(() => {
  const $ = (s, root) => (root || document).querySelector(s)
  const $$ = (s, root) => Array.from((root || document).querySelectorAll(s))

  const MODES = {
    fast: { ico: '⚡', name: '快速', desc: '跳过计划与工具循环 · 响应最快' },
    balanced: { ico: '🖥', name: '平衡', desc: '完整 Agent 流程 + 自评 · 默认档' },
    deep: { ico: '✨', name: '深度', desc: '深度推理 + 完整质量控制 · 每小时限 30 次' },
  }
  const MODEL_TAG = 'MiniMax M3.1'

  const state = {
    tab: 'chat',
    mode: 'balanced',
    sending: false,
    voiceOpen: false,
  }

  const toast = $('#toast')
  const msgList = $('#messages')
  const inputText = $('#input-text')
  const sendBtn = $('#send-btn')
  let toastTimer = null

  function showToast(msg) {
    if (!toast) return
    toast.textContent = msg
    toast.classList.add('show')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200)
  }

  /* ---------- TabBar 切页（.on 类） ---------- */
  function renderTab() {
    $$('.page').forEach((p) => {
      p.classList.toggle('on', p.dataset.page === state.tab)
    })
    $$('.tab').forEach((t) => {
      const on = t.dataset.tab === state.tab
      t.classList.toggle('active', on)
      t.setAttribute('aria-current', on ? 'page' : 'false')
    })
    // 消息区滚到底
    if (state.tab === 'chat' && msgList) {
      requestAnimationFrame(() => (msgList.scrollTop = msgList.scrollHeight))
    }
  }

  // 事件委托：骨架可能晚于本脚本注入，不能绑在还不存在的 .tab 上
  document.addEventListener('click', (e) => {
    const tab = e.target.closest('.tab')
    if (tab && tab.dataset.tab) {
      state.tab = tab.dataset.tab
      renderTab()
      return
    }
    const toastEl = e.target.closest('[data-toast]')
    if (toastEl) showToast(toastEl.dataset.toast)
  })

  /* ---------- 聊天 ---------- */
  function nowTime() {
    const d = new Date()
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  }

  function addMsg(role, text, time) {
    if (!msgList) return
    const d = document.createElement('div')
    d.className = 'bubble ' + role
    const t = document.createElement('div')
    t.className = 'b-text'
    t.textContent = text
    const m = document.createElement('div')
    m.className = 'b-meta'
    m.textContent = (role === 'ai' ? '小气 · ' : '') + (time || nowTime())
    d.append(t, m)
    msgList.appendChild(d)
    msgList.scrollTop = msgList.scrollHeight
  }

  function setBusy(on) {
    const st = $('#hdr-status-text')
    if (st) st.textContent = on ? '生成中…' : '在线'
    if (sendBtn) sendBtn.classList.toggle('is-off', !on && !(inputText && inputText.value.trim()))
  }

  function send() {
    const text = inputText && inputText.value.trim()
    if (!text || state.sending) return
    addMsg('user', text)
    inputText.value = ''
    autosize()
    state.sending = true
    setBusy(true)
    setTimeout(() => {
      addMsg('ai', '收到。这是方案演示的回复：正式版会走线上模型 + 实时 RAG。')
      state.sending = false
      setBusy(false)
    }, 650)
  }

  function autosize() {
    if (!inputText) return
    inputText.style.height = 'auto'
    inputText.style.height = Math.min(inputText.scrollHeight, 72) + 'px'
  }

  if (sendBtn) sendBtn.addEventListener('click', send)
  if (inputText) {
    inputText.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        send()
      }
    })
    inputText.addEventListener('input', () => {
      autosize()
      if (sendBtn) sendBtn.classList.toggle('is-off', !inputText.value.trim() && !state.sending)
    })
  }

  /* ---------- 底部弹层 ---------- */
  const mask = $('#sheet-mask')
  function openSheet(name) {
    $$('.sheet').forEach((s) => s.classList.toggle('open', s.dataset.sheet === name))
    if (mask) mask.classList.toggle('open', !!name)
  }
  function closeSheet() {
    $$('.sheet').forEach((s) => s.classList.remove('open'))
    if (mask) mask.classList.remove('open')
  }
  if (mask) mask.addEventListener('click', closeSheet)

  /* ---------- 思考模式 ---------- */
  const modeChip = $('#mode-chip')
  if (modeChip) {
    modeChip.addEventListener('click', () =>
      state.sheet === 'mode' ? closeSheet() : openSheet('mode'),
    )
    $$('.mode-opt').forEach((o) =>
      o.addEventListener('click', () => {
        state.mode = o.dataset.key
        $$('.mode-opt').forEach((x) => {
          const on = x === o
          x.classList.toggle('selected', on)
          const ck = x.querySelector('.m-check')
          if (ck) ck.textContent = on ? '✓' : ''
        })
        const nameEl = modeChip.querySelector('.chip-name')
        if (nameEl) nameEl.textContent = MODES[state.mode].name
        closeSheet()
        showToast(`已切换到「${MODES[state.mode].name}」· ${MODEL_TAG}`)
      }),
    )
  }

  /* ---------- 附件 ---------- */
  const attachBtn = $('#attach-btn')
  if (attachBtn)
    attachBtn.addEventListener('click', () =>
      (mask && mask.classList.contains('open') ? closeSheet() : openSheet('attach')),
    )
  $$('.attach-item').forEach((a) =>
    a.addEventListener('click', () => {
      closeSheet()
      showToast(`已添加：${a.dataset.label || '内容'}`)
    }),
  )

  /* ---------- 实时语音抽屉 ---------- */
  let vTimer = null
  const VOICE_LINES = [
    ['小气', '在的，请说。'],
    ['你', '记一下周五前交方案。'],
    ['小气', '好的，已创建任务「周五前交方案」。'],
  ]
  const voiceOrb = $('#v-orb')

  function openVoice() {
    openSheet('voice')
  }
  function vStop() {
    clearTimeout(vTimer)
    if (voiceOrb) voiceOrb.classList.add('stopped')
  }
  const vStart = $('#v-start')
  if (vStart)
    vStart.addEventListener('click', () => {
      if (voiceOrb) voiceOrb.classList.remove('stopped')
      const box = $('#v-transcript')
      if (!box) return
      box.innerHTML = ''
      let i = 0
      const push = () => {
        if (i >= VOICE_LINES.length) {
          vStop()
          return
        }
        const p = document.createElement('p')
        p.className = 'v-line'
        const sp = document.createElement('span')
        sp.className = 'v-spk'
        sp.textContent = VOICE_LINES[i][0]
        const tx = document.createElement('span')
        tx.textContent = VOICE_LINES[i][1]
        p.append(sp, tx)
        box.appendChild(p)
        box.scrollTop = box.scrollHeight
        i += 1
        if (i < VOICE_LINES.length) vTimer = setTimeout(push, 1100)
        else vStop()
      }
      push()
    })
  const vStopBtn = $('#v-stop')
  if (vStopBtn)
    vStopBtn.addEventListener('click', () => {
      vStop()
      closeSheet()
      addMsg('user', '（语音）记一下周五前交方案')
      showToast('语音已转写并发送')
    })
  const vEnd = $('#v-end')
  if (vEnd) vEnd.addEventListener('click', () => { vStop(); closeSheet() })

  /* ---------- 方案专属入口 ---------- */
  const dock = $('#voice-dock')
  if (dock) dock.addEventListener('click', openVoice)

  const chipDictate = $('#chip-dictate')
  if (chipDictate)
    chipDictate.addEventListener('click', () => {
      showToast('🎙 听写中… 松开后转成文字')
      setTimeout(() => {
        if (!inputText) return
        inputText.value += '（听写）帮我把这段整理成要点 '
        autosize()
        if (sendBtn) sendBtn.classList.remove('is-off')
      }, 850)
    })
  const chipLive = $('#chip-live')
  if (chipLive) chipLive.addEventListener('click', openVoice)
  const hdrLive = $('#hdr-live')
  if (hdrLive) hdrLive.addEventListener('click', openVoice)

  // 长按输入栏麦克风 = 实时对话；短按 = 听写
  const quickMic = $('#quick-mic')
  if (quickMic) {
    let pressTimer = null
    quickMic.addEventListener('pointerdown', () => {
      pressTimer = setTimeout(() => {
        pressTimer = null
        showToast('长按：进入实时语音对话')
        openVoice()
      }, 480)
    })
    const cancel = () => { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null } }
    quickMic.addEventListener('pointerup', () => {
      if (pressTimer) {
        clearTimeout(pressTimer)
        pressTimer = null
        showToast('🎙 快速听写中…')
        setTimeout(() => {
          if (!inputText) return
          inputText.value += '（听写）帮我记一下周五前交方案 '
          autosize()
          if (sendBtn) sendBtn.classList.remove('is-off')
        }, 850)
      }
    })
    ;['pointerleave', 'pointercancel'].forEach((ev) => quickMic.addEventListener(ev, cancel))
  }

  // 通用 toast 按钮
  $$('[data-toast]').forEach((el) =>
    el.addEventListener('click', () => showToast(el.dataset.toast)),
  )

  // 初始
  renderTab()
  setBusy(false)
})()
