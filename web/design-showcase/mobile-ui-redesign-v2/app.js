/* ============================================================
   移动端 UI 重设计 · 共享交互 (app.js)
   四个方案页共用：所有按钮真实可点、可进入下一层。
   行为差异读 <body data-variant="A|B|C|D">。
   ============================================================ */
(() => {
  const body = document.body
  const variant = body.dataset.variant || 'A'

  /* ---------- 数据 ---------- */

  // 2026-12-01 文案订正：三档思考模式统一为线上模型（不再写 Qwen3-8B / DeepSeek-R1 旧文案）
  const MODES = [
    { key: 'fast', ico: '⚡', name: '快速', desc: '跳过计划与工具循环 · 响应最快' },
    { key: 'balanced', ico: '🖥', name: '平衡', desc: '完整 Agent 流程 + 自评 · 默认档' },
    { key: 'deep', ico: '✨', name: '深度', desc: '深度推理 + 完整质量控制 · 每小时限 30 次' },
  ]
  const MODEL_TAG = 'MiniMax M3.1 线上模型' // header/模式面板统一展示

  const state = {
    tab: 'chat',
    mode: 'balanced',
    sending: false,
    messages: [
      { role: 'ai', text: '你好，我是小气。可以直接提问，也可以点输入栏旁的语音和我对话。', time: '09:58' },
      { role: 'user', text: '帮我看下今天的任务', time: '09:58' },
      { role: 'ai', text: '今天有 3 个任务进行中：臭氧实验平台搭建（高优先级，9/15 截止）、膜法中试参数记录、周会纪要整理。需要我把哪一条展开？', time: '09:58' },
    ],
    voiceOpen: false,
    voiceListening: false,
    sheet: null, // 'mode' | 'attach' | null
  }

  /* ---------- DOM 取值 ---------- */
  const $ = (s) => document.querySelector(s)
  const $$ = (s) => Array.from(document.querySelectorAll(s))
  const toast = $('#toast')
  const msgList = $('#messages')
  const inputText = $('#input-text')
  const sendBtn = $('#send-btn')
  const voiceOrb = $('#v-orb')

  let toastTimer = null
  function showToast(msg) {
    toast.textContent = msg
    toast.classList.add('show')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200)
  }

  /* ---------- 页面（TabBar 五页） ---------- */

  function renderTab() {
    $$('.page').forEach((p) => (p.hidden = p.dataset.page !== state.tab))
    $$('.tab').forEach((t) => {
      t.classList.toggle('active', t.dataset.tab === state.tab)
      t.setAttribute('aria-current', t.dataset.tab === state.tab ? 'page' : 'false')
    })
  }
  $$('.tab').forEach((t) =>
    t.addEventListener('click', () => {
      state.tab = t.dataset.tab
      renderTab()
    }),
  )

  // 各页内按钮 → toast（真实可点，不空转）
  $$('[data-toast]').forEach((el) =>
    el.addEventListener('click', (e) => {
      if (el.dataset.toastGo) {
        state.tab = el.dataset.toastGo
        renderTab()
        return
      }
      showToast(el.dataset.toast)
    }),
  )

  /* ---------- 聊天 ---------- */

  function addMsg(role, text, time) {
    const d = document.createElement('div')
    d.className = 'bubble ' + role
    d.innerHTML =
      `<div class="b-text"></div><div class="b-meta">${role === 'ai' ? '小气 · ' : ''}${time}</div>`
    d.querySelector('.b-text').textContent = text
    msgList.appendChild(d)
    msgList.scrollTop = msgList.scrollHeight
    return d
  }
  state.messages.forEach((m) => addMsg(m.role, m.text, m.time))

  function nowTime() {
    const d = new Date()
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  }

  function send() {
    const text = inputText.value.trim()
    if (!text || state.sending) return
    addMsg('user', text, nowTime())
    inputText.value = ''
    autosize()
    state.sending = true
    setBusy(true)
    setTimeout(() => {
      addMsg('ai', '收到。这是方案演示里的一条回复：真实版本会走「线上模型 + 实时 RAG」，这里只模拟交互。', nowTime())
      state.sending = false
      setBusy(false)
    }, 700)
  }
  sendBtn.addEventListener('click', send)
  inputText.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      send()
    }
  })

  function setBusy(on) {
    const st = $('#hdr-status-text')
    if (st) {
      st.textContent = on ? '生成中…' : '在线'
      st.classList.toggle('is-on', !on)
    }
    sendBtn.classList.toggle('is-off', !inputText.value.trim() && !on)
  }
  inputText.addEventListener('input', () => {
    autosize()
    sendBtn.classList.toggle('is-off', !inputText.value.trim() && !state.sending)
  })
  function autosize() {
    inputText.style.height = 'auto'
    inputText.style.height = Math.min(inputText.scrollHeight, 5 * 16) + 'px'
  }

  // 长按识别（方案 A：输入栏唯一麦克风 = 点按速记 / 长按实时对话）
  let pressTimer = null
  const quickMic = $('#quick-mic')
  if (quickMic) {
    quickMic.addEventListener('pointerdown', () => {
      pressTimer = setTimeout(() => {
        pressTimer = null
        showToast('长按：进入实时语音对话')
        openVoice()
      }, 500)
    })
    const cancel = () => {
      if (pressTimer) clearTimeout(pressTimer)
    }
    quickMic.addEventListener('pointerup', () => {
      if (pressTimer) {
        clearTimeout(pressTimer)
        pressTimer = null
        // 短按 = 快速听写（模拟）
        showToast('🎙 快速听写：说话中… 松开后转成文字')
        setTimeout(() => {
          inputText.value += '（听写结果）帮我记一下周五前交方案 '
          autosize()
        }, 900)
      }
    })
    ;['pointerleave', 'pointercancel'].forEach((ev) => quickMic.addEventListener(ev, cancel))
  }

  /* ---------- 底部弹层（模式 / 附件 / 语音） ---------- */

  const mask = $('#sheet-mask')
  function openSheet(name) {
    state.sheet = name
    $$('.sheet').forEach((s) => s.classList.toggle('open', s.dataset.sheet === name))
    mask.classList.toggle('open', !!name)
  }
  function closeSheet() {
    state.sheet = null
    $$('.sheet').forEach((s) => s.classList.remove('open'))
    mask.classList.remove('open')
  }
  mask.addEventListener('click', closeSheet)

  // 模式选择
  const modeChip = $('#mode-chip')
  if (modeChip) {
    modeChip.addEventListener('click', () => (state.sheet === 'mode' ? closeSheet() : openSheet('mode')))
    $$('.mode-opt').forEach((o) =>
      o.addEventListener('click', () => {
        state.mode = o.dataset.key
        $$('.mode-opt').forEach((x) => {
          x.classList.toggle('selected', x === o)
          x.querySelector('.m-check').textContent = x === o ? '✓' : ''
        })
        modeChip.querySelector('.chip-name').textContent = MODES.find((m) => m.key === state.mode).name
        modeChip.querySelector('.chip-model').textContent = MODEL_TAG
        closeSheet()
        showToast(`已切换到「${MODES.find((m) => m.key === state.mode).name}」模式 · ${MODEL_TAG}`)
      }),
    )
    // 初始化选中态
    $$('.mode-opt').forEach((o) => {
      const on = o.dataset.key === state.mode
      o.classList.toggle('selected', on)
      o.querySelector('.m-check').textContent = on ? '✓' : ''
    })
  }
  const chipModel = $('#mode-chip .chip-model')
  if (chipModel) chipModel.textContent = MODEL_TAG

  // 附件面板（+ 按钮）
  const attachBtn = $('#attach-btn')
  if (attachBtn)
    attachBtn.addEventListener('click', () =>
      state.sheet === 'attach' ? closeSheet() : openSheet('attach'),
    )
  $$('.attach-item').forEach((a) =>
    a.addEventListener('click', () => {
      closeSheet()
      showToast(`已添加：${a.dataset.label}`)
    }),
  )

  /* ---------- 实时语音抽屉 ---------- */

  let vLineTimer = null
  const VOICE_LINES = [
    '小气：在的，请说。',
    '你说：记一下周五前交方案。',
    '小气：好的，已创建任务「周五前交方案」，要我顺带查一下你其他未完成任务吗？',
  ]
  function openVoice() {
    openSheet('voice')
  }
  const vStart = $('#v-start')
  if (vStart)
    vStart.addEventListener('click', () => {
      state.voiceListening = true
      voiceOrb && voiceOrb.classList.remove('stopped')
      const box = $('#v-transcript')
      box.innerHTML = ''
      let i = 0
      const push = () => {
        if (i >= VOICE_LINES.length) return
        const p = document.createElement('p')
        p.className = 'v-line'
        const sp = VOICE_LINES[i].split('：')[0]
        p.innerHTML = `<span class="v-spk"></span><span class="v-text"></span>`
        p.querySelector('.v-spk').textContent = sp
        p.querySelector('.v-text').textContent = VOICE_LINES[i].split('：')[1]
        box.appendChild(p)
        box.scrollTop = box.scrollHeight
        i += 1
        if (i < VOICE_LINES.length) vLineTimer = setTimeout(push, 1100)
        else vStop()
      }
      push()
    })
  function vStop() {
    clearTimeout(vLineTimer)
    state.voiceListening = false
    voiceOrb && voiceOrb.classList.add('stopped')
  }
  const vStopBtn = $('#v-stop')
  if (vStopBtn)
    vStopBtn.addEventListener('click', () => {
      vStop()
      closeSheet()
      addMsg('user', '（语音）记一下周五前交方案', nowTime())
      showToast('语音消息已转写并发送')
    })
  const vEnd = $('#v-end')
  if (vEnd) vEnd.addEventListener('click', () => {
    vStop()
    closeSheet()
  })

  /* ---------- 各方案的专属入口 ---------- */

  const dock = $('#voice-dock') // B：TabBar 中央悬浮语音
  if (dock) dock.addEventListener('click', openVoice)

  const chipDictate = $('#chip-dictate') // C：文字形态的听写入口
  if (chipDictate)
    chipDictate.addEventListener('click', () => {
      showToast('🎙 快速听写：说话中… 松开后转成文字')
      setTimeout(() => {
        inputText.value += '（听写结果）帮我把这段整理成要点 '
        autosize()
      }, 900)
    })
  const chipLive = $('#chip-live') // C：文字形态的实时对话入口
  if (chipLive) chipLive.addEventListener('click', openVoice)

  const hdrLive = $('#hdr-live') // D：header 胶囊按钮
  if (hdrLive) hdrLive.addEventListener('click', openVoice)

  const voiceBtn = $('#hdr-voice') // 旧位置：若某方案保留 header 语音按钮
  if (voiceBtn) voiceBtn.addEventListener('click', openVoice)

  // 初始
  renderTab()
  setBusy(false)
})()
