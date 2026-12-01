/* ============================================================
   app.js v3 — 共享交互
   去掉思考模式；两个语音按钮（转写 / 实时对话）；
   Tab 切换 + data-toast-go 跳页；事件在骨架注入后绑定。
   ============================================================ */
(() => {
  const $ = (s, root) => (root || document).querySelector(s)
  const $$ = (s, root) => Array.from((root || document).querySelectorAll(s))

  const state = { tab: 'chat', sending: false }

  let toast, msgList, inputText, sendBtn, toastTimer

  function showToast(msg) {
    if (!toast) return
    toast.textContent = msg
    toast.classList.add('show')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200)
  }

  function renderTab() {
    $$('.page').forEach((p) => p.classList.toggle('on', p.dataset.page === state.tab))
    $$('.tab').forEach((t) => {
      const on = t.dataset.tab === state.tab
      t.classList.toggle('active', on)
      t.setAttribute('aria-current', on ? 'page' : 'false')
    })
    if (state.tab === 'chat' && msgList) {
      requestAnimationFrame(() => (msgList.scrollTop = msgList.scrollHeight))
    }
  }

  function nowTime() {
    const d = new Date()
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  }

  function addMsg(role, text) {
    if (!msgList) return
    const d = document.createElement('div')
    d.className = 'bubble ' + role
    const t = document.createElement('div')
    t.className = 'b-text'
    t.textContent = text
    const m = document.createElement('div')
    m.className = 'b-meta'
    m.textContent = (role === 'ai' ? '小气 · ' : '') + nowTime()
    d.append(t, m)
    msgList.appendChild(d)
    msgList.scrollTop = msgList.scrollHeight
  }

  function setBusy(on) {
    const st = $('#hdr-status-text')
    if (st) st.textContent = on ? '生成中…' : '在线'
    if (sendBtn) sendBtn.classList.toggle('is-off', !on && !(inputText && inputText.value.trim()))
  }

  function autosize() {
    if (!inputText) return
    inputText.style.height = 'auto'
    inputText.style.height = Math.min(inputText.scrollHeight, 72) + 'px'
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

  function openSheet(name) {
    $$('.sheet').forEach((s) => s.classList.toggle('open', s.dataset.sheet === name))
    const mask = $('#sheet-mask')
    if (mask) mask.classList.toggle('open', !!name)
  }
  function closeSheet() {
    $$('.sheet').forEach((s) => s.classList.remove('open'))
    const mask = $('#sheet-mask')
    if (mask) mask.classList.remove('open')
  }

  let vTimer = null
  const VOICE_LINES = [
    ['小气', '在的，请说。'],
    ['你', '记一下周五前交方案。'],
    ['小气', '好的，已创建任务「周五前交方案」。'],
  ]
  function vStop() {
    clearTimeout(vTimer)
    const orb = $('#v-orb')
    if (orb) orb.classList.add('stopped')
  }

  function bind() {
    toast = $('#toast')
    msgList = $('#messages')
    inputText = $('#input-text')
    sendBtn = $('#send-btn')

    // Tab 切换 + data-toast-go 跳页 + data-toast
    document.addEventListener('click', (e) => {
      const tab = e.target.closest('.tab')
      if (tab && tab.dataset.tab) {
        state.tab = tab.dataset.tab
        renderTab()
        return
      }
      const go = e.target.closest('[data-toast-go]')
      if (go) {
        state.tab = go.dataset.toastGo
        renderTab()
        return
      }
      const t = e.target.closest('[data-toast]')
      if (t) showToast(t.dataset.toast)
    })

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

    const mask = $('#sheet-mask')
    if (mask) mask.addEventListener('click', closeSheet)

    const attachBtn = $('#attach-btn')
    if (attachBtn)
      attachBtn.addEventListener('click', () => {
        const maskOpen = $('#sheet-mask')?.classList.contains('open')
        maskOpen ? closeSheet() : openSheet('attach')
      })
    $$('.attach-item').forEach((a) =>
      a.addEventListener('click', () => {
        closeSheet()
        showToast(`已添加：${a.dataset.label || '内容'}`)
      }),
    )

    // 实时对话抽屉
    let vTimerLocal = null
    const orb = $('#v-orb')
    function vStopLocal() {
      clearTimeout(vTimerLocal)
      if (orb) orb.classList.add('stopped')
    }
    const vStart = $('#v-start')
    if (vStart)
      vStart.addEventListener('click', () => {
        if (orb) orb.classList.remove('stopped')
        const box = $('#v-transcript')
        if (!box) return
        box.innerHTML = ''
        let i = 0
        const push = () => {
          if (i >= VOICE_LINES.length) {
            vStopLocal()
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
          if (i < VOICE_LINES.length) vTimerLocal = setTimeout(push, 1100)
          else vStopLocal()
        }
        push()
      })
    const vStopBtn = $('#v-stop')
    if (vStopBtn)
      vStopBtn.addEventListener('click', () => {
        vStopLocal()
        closeSheet()
        addMsg('user', '（语音）记一下周五前交方案')
        showToast('语音已转写并发送')
      })
    const vEnd = $('#v-end')
    if (vEnd) vEnd.addEventListener('click', () => { vStopLocal(); closeSheet() })

    // 方案专属入口（由各 HTML 在调用 bind() 前挂 window.__voiceA / __voiceB）
    if (typeof window.__bindVoice === 'function') window.__bindVoice()
  }

  function openVoice() {
    openSheet('voice')
  }
  function dictate() {
    showToast('🎙 语音转文字中…')
    setTimeout(() => {
      if (!inputText) return
      inputText.value += '（语音转写）帮我把这段整理成要点 '
      autosize()
      if (sendBtn) sendBtn.classList.remove('is-off')
    }, 850)
  }

  window.MUI = { bind, openVoice, dictate, addMsg, showToast, closeSheet, openSheet }
  // HTML 先注入骨架、挂 __bindVoice，再加载本文件 ⇒ 此处可直接 bind
  bind()
})()
