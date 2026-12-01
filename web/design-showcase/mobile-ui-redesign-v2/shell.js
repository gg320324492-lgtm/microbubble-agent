/* ============================================================
   shell.js — 四方案共用页面骨架 v3
   2026-12-01 主指挥调整：
   ① 移动端对话页不提供思考模式（快速/平衡/深度）
   ② 首页与任务内容彻底分开（不再同质）
   ③ 对话页两个独立语音按钮：语音转文字 / 实时对话
   ============================================================ */
(() => {
  const PAGES = {
    dashboard: `
      <div class="page-head">
        <h1>下午好，天志</h1>
        <p class="page-sub">12月01日 · 星期一 · 今天有 1 场会议</p>
      </div>
      <div class="page-body">
        <div class="focus-card">
          <div class="fc-label">今日焦点</div>
          <div class="fc-title">例行组会 · 09:58 已结束</div>
          <div class="fc-sub">摘要 321 字 · 决议 6 条 · 转录 355 段</div>
          <button class="fc-btn" data-toast="打开会议详情（演示）">查看纪要</button>
        </div>
        <div class="stat-grid">
          <div class="stat"><div class="s-num">3</div><div class="s-lab">任务进行中</div></div>
          <div class="stat"><div class="s-num">962</div><div class="s-lab">知识库条目</div></div>
          <div class="stat"><div class="s-num">28</div><div class="s-lab">历史会议</div></div>
        </div>
        <div class="sec-title">最近动态</div>
        <button class="row-item" data-toast="打开知识详情（演示）">
          <span class="r-ico r-ico-kb">📖</span>
          <span class="r-body">
            <span class="r-title">微纳米气泡稳定性影响因素综述</span>
            <span class="r-sub">知识库 · 2 小时前</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico r-ico-mt">🎙</span>
          <span class="r-body">
            <span class="r-title">例行组会录音已处理完成</span>
            <span class="r-sub">会议 · 09:58</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开任务详情（演示）">
          <span class="r-ico r-ico-tk">🧪</span>
          <span class="r-body">
            <span class="r-title">臭氧中试平台联调 已更新进度</span>
            <span class="r-sub">任务 · 昨晚 21:40</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <div class="sec-title">快捷入口</div>
        <div class="quick-grid">
          <button class="quick" data-toast-go="meetings"><span>🎙</span>开始听会</button>
          <button class="quick" data-toast-go="chat"><span>💬</span>问小气</button>
          <button class="quick" data-toast-go="tasks"><span>☰</span>看任务</button>
          <button class="quick" data-toast="打开知识库（演示）"><span>📚</span>知识库</button>
        </div>
      </div>
    `,
    meetings: `
      <div class="page-head">
        <h1>听会</h1>
        <p class="page-sub">录音结束即终态 · 不再提供补传与续录</p>
      </div>
      <button class="rec-pill" data-toast="正在听会（ID 298），点击回到录音页">
        <span class="rec-dot"></span>
        <span class="rec-text">正在听会 · 12:34</span>
      </button>
      <div class="page-body">
        <button class="start-meet" data-toast="创建新会议并开始录音（演示）">
          <span class="sm-ico">🎙</span>
          <span class="sm-body">
            <span class="sm-title">开始新的听会</span>
            <span class="sm-sub">实时分片上传 · 结束后自动转写</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <div class="sec-title">历史会议</div>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico r-ico-mt">🎙</span>
          <span class="r-body">
            <span class="r-title">例行组会</span>
            <span class="r-sub">12月01日 09:58 · 已完成 · 14 分钟</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico r-ico-mt">🎙</span>
          <span class="r-body">
            <span class="r-title">实验系统建设、无人船识别与阶段评审</span>
            <span class="r-sub">11月23日 · 已完成 · 线上会议</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico r-ico-mt">🎙</span>
          <span class="r-body">
            <span class="r-title">臭氧纳米气泡损伤细菌膜机制模拟</span>
            <span class="r-sub">11月23日 · 已完成</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="打开会议详情（演示）">
          <span class="r-ico r-ico-mt">🎙</span>
          <span class="r-body">
            <span class="r-title">水环境功能材料研讨与同理心教育</span>
            <span class="r-sub">11月16日 · 已完成</span>
          </span>
          <span class="r-go">›</span>
        </button>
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
        <div id="hdr-extra"></div>
      </header>
      <main class="chat" id="messages" aria-label="消息列表">
        <div class="chat-date">今天</div>
      </main>
      <footer class="inputbar">
        <!-- 两个独立语音按钮：语音转文字 / 实时对话（主指挥 2026-12-01） -->
        <div class="voice-row">
          <div id="voice-slot-a"></div>
          <div id="voice-slot-b"></div>
        </div>
        <div class="input-row">
          <button class="attach-btn" id="attach-btn" aria-label="添加附件">＋</button>
          <textarea id="input-text" rows="1" placeholder="问问小气…" aria-label="消息输入"></textarea>
          <button class="send-btn is-off" id="send-btn" aria-label="发送">➤</button>
        </div>
      </footer>
    `,
    tasks: `
      <div class="page-head">
        <h1>任务</h1>
        <p class="page-sub">全部成员可见 · 点条目看详情</p>
      </div>
      <div class="page-body">
        <div class="filter-row">
          <button class="f-chip on">进行中 3</button>
          <button class="f-chip" data-toast="筛选：已完成（演示）">已完成 12</button>
          <button class="f-chip" data-toast="筛选：逾期（演示）">逾期 1</button>
        </div>
        <button class="row-item tk" data-toast="打开任务详情（演示）">
          <span class="tk-bar high"></span>
          <span class="r-body">
            <span class="r-title">搭建膜法、电化学、超声实验平台</span>
            <span class="r-sub">高 · 王天志 · 9/15 截止</span>
          </span>
          <span class="tk-ava">王</span>
        </button>
        <button class="row-item tk" data-toast="打开任务详情（演示）">
          <span class="tk-bar mid"></span>
          <span class="r-body">
            <span class="r-title">臭氧杀菌率统计与作图</span>
            <span class="r-sub">中 · 胡小琪 · 本周</span>
          </span>
          <span class="tk-ava">胡</span>
        </button>
        <button class="row-item tk" data-toast="打开任务详情（演示）">
          <span class="tk-bar mid"></span>
          <span class="r-body">
            <span class="r-title">周会纪要整理</span>
            <span class="r-sub">中 · 今天截止</span>
          </span>
          <span class="tk-ava">王</span>
        </button>
        <button class="row-item tk done" data-toast="打开已完成任务（演示）">
          <span class="tk-bar ok"></span>
          <span class="r-body">
            <span class="r-title">组会纪要格式规范文档</span>
            <span class="r-sub">已完成 · 昨天</span>
          </span>
          <span class="tk-ava">蒋</span>
        </button>
        <button class="new-task" data-toast="新建任务（演示）">＋ 新建任务</button>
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
            <span class="r-sub">上下文与长期记忆</span>
          </span>
          <span class="r-go">›</span>
        </button>
        <button class="row-item" data-toast="切换主题（演示）">
          <span class="r-ico">🎨</span>
          <span class="r-body">
            <span class="r-title">外观</span>
            <span class="r-sub">跟随系统</span>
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
    const sb = document.createElement('div')
    sb.className = 'statusbar'
    sb.innerHTML = '<span>09:58</span><span>5G · ▮▮▮▮</span>'
    phone.prepend(sb)

    for (const [key, html] of Object.entries(PAGES)) {
      const sec = document.createElement('section')
      sec.className = 'page' + (key === 'chat' ? ' on' : '')
      sec.dataset.page = key
      sec.innerHTML = html
      phone.appendChild(sec)
    }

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

    const mask = document.createElement('div')
    mask.className = 'sheet-mask'
    mask.id = 'sheet-mask'
    phone.appendChild(mask)

    phone.insertAdjacentHTML(
      'beforeend',
      `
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
          <button class="v-act" id="v-stop"><span class="v-act-ico">⏹</span>结束</button>
          <button class="v-act primary" id="v-start"><span class="v-act-ico">🎙</span>开始说话</button>
        </div>
      </div>

      <div class="toast" id="toast" role="status"></div>
    `,
    )
  }

  window.MUIS = { injectSkeleton, PAGES }
})()
