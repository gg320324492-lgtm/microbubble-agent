/* ============================================================
   shell.js — 四方案共用页面骨架
   把 5 个 tab 页、弹层、toast 一次注入 .phone，
   方案只负责「皮肤 token + 语音入口形态」。
   ============================================================ */
(() => {
  // 页面内容：每页完整、可滚、无叠层
  const PAGES = {
    dashboard: `
      <div class="page-head">
        <h1>首页</h1>
        <p class="page-sub">12月01日 · 星期一 · 早安</p>
      </div>
      <div class="page-body">
        <div class="stat-grid">
          <div class="stat"><div class="s-num">3</div><div class="s-lab">进行中</div></div>
          <div class="stat"><div class="s-num">12</div><div class="s-lab">已完成</div></div>
          <div class="stat"><div class="s-num">1</div><div class="s-lab">逾期</div></div>
        </div>
        <div class="card">
          <h2>今日待办</h2>
          <p>臭氧中试平台联调 · 周会纪要整理 · 膜法参数记录。共 3 项进行中，1 项今天截止。</p>
        </div>
        <button class="row-item" data-toast="打开任务详情（演示）">
          <span class="r-ico">🧪</span>
          <span class="r-body">
            <span class="r-title">搭建膜法、电化学、超声实验平台</span>
            <span class="r-sub">高优先级 · 9/15 截止 · 进行中</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开知识库（演示）">
          <span class="r-ico">📚</span>
          <span class="r-body">
            <span class="r-title">最近知识：微纳米气泡稳定性综述</span>
            <span class="r-sub">2 小时前更新 · 文献笔记</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开最近会议（演示）">
          <span class="r-ico">🕘</span>
          <span class="r-body">
            <span class="r-title">例行组会 · 12月01日</span>
            <span class="r-sub">已完成 · 摘要 321 字 / 决议 6 条</span>
          </span>
          <span class="r-go">›</span>
        </button>
      </div>
    `,
    meetings: `
      <div class="page-head">
        <h1>会议管理</h1>
        <p class="page-sub">录音结束即终态 · 不再提供补传与续录</p>
      </div>
      <button class="rec-pill" data-toast="正在听会（ID 298），点击回到录音页">
        <span class="rec-dot"></span>
        <span class="rec-text">正在听会 · 12:34</span>
      </button>
      <div class="page-body">
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico">🕘</span>
          <span class="r-body">
            <span class="r-title">例行组会</span>
            <span class="r-sub">12月01日 09:58 · 已完成 · 14 分钟</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico">🕘</span>
          <span class="r-body">
            <span class="r-title">实验系统建设、无人船识别与阶段评审准备</span>
            <span class="r-sub">11月23日 20:54 · 已完成 · 线上会议</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico">🕘</span>
          <span class="r-body">
            <span class="r-title">臭氧纳米气泡损伤细菌膜机制模拟</span>
            <span class="r-sub">11月23日 16:46 · 已完成</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <div class="card">
          <h2>开始新听会</h2>
          <p>点右下角「开始听会」创建新会议。已结束的会议不会再出现续录按钮。</p>
        </div>
      </div>
    `,
    chat: `
      <header class="hdr">
        <button class="icon-btn" aria-label="打开会话列表" data-toast="打开会话列表（演示）">☰</button>
        <div class="hdr-titleblock">
          <div class="hdr-title">小气</div>
          <div class="hdr-status">
            <span class="dot"></span>
            <span id="hdr-status-text">在线</span>
          </div>
        </div>
        <!-- 各方案在这里插语音入口 -->
        <div id="hdr-extra"></div>
      </header>
      <main class="chat" id="messages" aria-label="消息列表">
        <div class="chat-date">今天</div>
      </main>
      <footer class="inputbar">
        <div class="chip-row">
          <button class="mode-chip" id="mode-chip" aria-label="切换思考模式">
            <span>🖥</span>
            <span class="chip-name">平衡</span>
            <span class="chip-model">MiniMax M3.1</span>
            <span class="chip-caret">▾</span>
          </button>
          <!-- 各方案在这里插语音入口 -->
          <div id="input-extra"></div>
        </div>
        <div class="input-row">
          <button class="attach-btn" id="attach-btn" aria-label="添加附件">＋</button>
          <textarea id="input-text" rows="1" placeholder="问问小气…" aria-label="消息输入"></textarea>
          <div id="row-extra"></div>
          <button class="send-btn is-off" id="send-btn" aria-label="发送">➤</button>
        </div>
      </footer>
    `,
    tasks: `
      <div class="page-head">
        <h1>任务</h1>
        <p class="page-sub">全部成员可见 · 可认领</p>
      </div>
      <div class="page-body">
        <div class="stat-grid">
          <div class="stat"><div class="s-num">3</div><div class="s-lab">进行中</div></div>
          <div class="stat"><div class="s-num">12</div><div class="s-lab">已完成</div></div>
          <div class="stat"><div class="s-num">0</div><div class="s-lab">回收站</div></div>
        </div>
        <button class="row-item" data-toast="打开任务详情（演示）">
          <span class="r-ico">🧪</span>
          <span class="r-body">
            <span class="r-title">搭建膜法、电化学、超声实验平台</span>
            <span class="r-sub">进行中 · 高 · 王天志</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开任务详情（演示）">
          <span class="r-ico">📊</span>
          <span class="r-body">
            <span class="r-title">臭氧杀菌率统计与作图</span>
            <span class="r-sub">进行中 · 中 · 胡小琪</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开任务详情（演示）">
          <span class="r-ico">📝</span>
          <span class="r-body">
            <span class="r-title">周会纪要整理</span>
            <span class="r-sub">进行中 · 今天截止</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="新建任务（演示）">
          <span class="r-ico">＋</span>
          <span class="r-body">
            <span class="r-title">新建任务</span>
            <span class="r-sub">标题 / 负责人 / 截止时间</span>
          </span>
          <span class="r-go">›</span>
        </button>
      </div>
    `,
    settings: `
      <div class="page-head">
        <h1>我的</h1>
        <p class="page-sub">wangtianzhi · 导师</p>
      </div>
      <div class="page-body">
        <button class="row-item" data-toast="打开 AI 记忆面板（演示）">
          <span class="r-ico">🧠</span>
          <span class="r-body">
            <span class="r-title">AI 记住了什么</span>
            <span class="r-sub">上下文与长期记忆 · 从聊天顶部撤下的功能</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="切换主题（演示）">
          <span class="r-ico">🎨</span>
          <span class="r-body">
            <span class="r-title">外观</span>
            <span class="r-sub">跟随系统 · 从聊天顶部撤下的功能</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开声纹录入（演示）">
          <span class="r-ico">🔊</span>
          <span class="r-body">
            <span class="r-title">声纹录入</span>
            <span class="r-sub">已录入 · 用于会议发言人识别</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开个人设置（演示）">
          <span class="r-ico">⚙️</span>
          <span class="r-body">
            <span class="r-title">个人设置</span>
            <span class="r-sub">通知 / 隐私 / 退出登录</span>
          </span>
          <span class="r-go">›</span>
        </button>
      </div>
    `,
  }

  const TABS = [
    ['dashboard', '⌂', '首页'],
    ['meetings', '🎙', '听会'],
    ['chat', '💬', '对话'],
    ['tasks', '☰', '任务'],
    ['settings', '👤', '我的'],
  ]

  function injectSkeleton(phone) {
    // 状态栏
    const sb = document.createElement('div')
    sb.className = 'statusbar'
    sb.innerHTML = '<span>09:58</span><span>5G · ▮▮▮▮</span>'
    phone.prepend(sb)

    // 5 页
    for (const [key, html] of Object.entries(PAGES)) {
      const sec = document.createElement('section')
      sec.className = 'page' + (key === 'chat' ? ' on' : '')
      sec.dataset.page = key
      sec.innerHTML = html
      phone.appendChild(sec)
    }

    // TabBar
    const nav = document.createElement('nav')
    nav.className = 'tabbar'
    nav.setAttribute('aria-label', '主导航')
    nav.innerHTML = TABS.map(
      ([key, ico, lab]) =>
        `<button class="tab${key === 'chat' ? ' active' : ''}" data-tab="${key}" aria-label="${lab}">
           <span class="t-ico">${ico}</span><span class="t-lab">${lab}</span>
         </button>`,
    ).join('')
    phone.appendChild(nav)

    // 弹层
    const mask = document.createElement('div')
    mask.className = 'sheet-mask'
    mask.id = 'sheet-mask'
    phone.appendChild(mask)

    phone.insertAdjacentHTML(
      'beforeend',
      `
      <div class="sheet" data-sheet="mode">
        <div class="sheet-grab"></div>
        <h3>思考模式</h3>
        <button class="mode-opt" data-key="fast">
          <span class="m-ico">⚡</span>
          <span class="m-body"><span class="m-name">快速</span><span class="m-desc">跳过计划与工具循环 · 响应最快</span></span>
          <span class="m-check"></span>
        </button>
        <button class="mode-opt selected" data-key="balanced">
          <span class="m-ico">🖥</span>
          <span class="m-body"><span class="m-name">平衡</span><span class="m-desc">完整 Agent 流程 + 自评 · 默认档</span></span>
          <span class="m-check">✓</span>
        </button>
        <button class="mode-opt" data-key="deep">
          <span class="m-ico">✨</span>
          <span class="m-body"><span class="m-name">深度</span><span class="m-desc">深度推理 + 质量控制 · 每小时限 30 次</span></span>
          <span class="m-check"></span>
        </button>
        <p style="font-size:0.75rem;color:var(--t-text-soft);text-align:center;margin:0.6rem 0 0">
          三档均为线上模型 · MiniMax M3.1 Flash
        </p>
      </div>

      <div class="sheet" data-sheet="attach">
        <div class="sheet-grab"></div>
        <h3>添加内容</h3>
        <button class="attach-item row-item" data-label="图片"><span class="r-ico">🖼</span><span class="r-title">上传图片</span><span class="r-go">›</span></button>
        <button class="attach-item row-item" data-label="文件"><span class="r-ico">📎</span><span class="r-title">上传文件</span><span class="r-go">›</span></button>
        <button class="attach-item row-item" data-label="知识库"><span class="r-ico">📚</span><span class="r-title">从知识库引用</span><span class="r-go">›</span></button>
      </div>

      <div class="sheet voice-drawer" data-sheet="voice">
        <div class="sheet-grab"></div>
        <div class="v-head">
          <div class="v-orb stopped" id="v-orb">🎙</div>
          <div style="min-width:0;flex:1">
            <div class="v-title">实时语音对话</div>
            <div class="v-sub">Qwen 线上实时模型 · 可打断</div>
          </div>
          <button class="icon-btn v-close" id="v-end" aria-label="关闭">✕</button>
        </div>
        <div class="v-transcript" id="v-transcript">
          <p class="v-line">点下方「开始说话」，我会实时听到你并回答。</p>
        </div>
        <div class="v-actions">
          <button class="v-act" id="v-stop"><span class="v-act-ico">⏹</span>结束并转写</button>
          <button class="v-act primary" id="v-start"><span class="v-act-ico">🎙</span>开始说话</button>
        </div>
      </div>

      <div class="toast" id="toast" role="status"></div>
    `,
    )
  }

  // 挂到 window 供各方案页调用
  window.MUIS = { injectSkeleton, PAGES }
})()
