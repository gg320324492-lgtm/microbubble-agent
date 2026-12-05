<!--
  DriveDetailRail.vue — 三栏工作台右栏常驻详情 (批次③ B 版式, 2026-09-05)

  点中栏行即换档: 封面预览 + 元数据 + 全动作按钮 + 评论/版本 tab。
  动作全部 emit 给父视图 (DesktopDriveView 统一接既有 handler/dialog),
  本组件只做展示与 评论(CommentThread 复用)/版本(listVersions + 恢复 + 开 VersionHistoryDialog 对比)。
  配色全 token, 不依赖 drive-view.css 新规则。
-->
<template>
  <aside class="rail" :aria-label="'文件详情'">
    <!-- 批次⑩.14 (用户选型 RAIL A 清单式): 文件夹预览态 — 点文件夹行显示下一级内容 -->
    <template v-if="!file && folder">
      <div class="rf-head">
        <span class="rf-ic">
          <svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>
        </span>
        <div class="rf-title">
          <h3 class="rf-name" :title="folder.name">{{ folder.name }}</h3>
          <div class="rf-stats mono">
            {{ fmtSize(folder.size_bytes) }} · {{ rfTotal + (folderChildren?.length || 0) }} 项 · 最新 {{ fmtMonth(folder.latest_file_at) }}
          </div>
        </div>
      </div>
      <div class="rf-acts">
        <button type="button" @click="$emit('open-folder', folder)">打开</button>
        <button type="button" @click="$emit('share-folder', folder)">分享</button>
        <button
          type="button"
          :class="{ 'is-starred': folder.is_starred }"
          @click="$emit('toggle-star-folder', folder)"
        >{{ folder.is_starred ? '已收藏' : '收藏' }}</button>
      </div>

      <template v-if="folderChildren?.length">
        <div class="rf-grp"><span>子文件夹</span><span class="rf-n mono">{{ folderChildren.length }}</span></div>
        <div
          v-for="c in folderChildren" :key="'rfc-' + c.id"
          class="rf-item" role="button" tabindex="0"
          @click="$emit('open-folder', c)" @keydown.enter="$emit('open-folder', c)"
        >
          <svg class="rf-fic" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>
          <span class="rf-nm">{{ c.name }}</span>
          <span v-if="c.children?.length" class="rf-n mono">{{ c.children.length }}</span>
        </div>
      </template>

      <div class="rf-grp"><span>文件</span><span class="rf-n mono">{{ rfLoading ? '…' : rfTotal }}</span></div>
      <div v-if="rfLoading" class="rf-note">正在加载下一级文件…</div>
      <!-- 批次⑩.39/40 (K1+折叠): 全量直出 + 按类型分组, 组头类型色淡底可点击折叠 (默认展开, 换夹重置) -->
      <template v-else>
        <template v-for="g in rfGroups" :key="'rfg-' + g.key">
          <div
            class="rf-k1" :style="{ background: `color-mix(in srgb, ${g.color} 9%, transparent)`, color: g.color }"
            role="button" tabindex="0" :aria-expanded="!rfFolded.has(g.key)"
            :title="rfFolded.has(g.key) ? '展开' : '折叠'"
            @click="toggleRfGroup(g.key)" @keydown.enter="toggleRfGroup(g.key)"
          >
            <span class="rf-k1-chev" :class="{ fold: rfFolded.has(g.key) }"><svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6" /></svg></span>
            <span>{{ g.label }}</span>
            <span class="rf-k1-n mono">{{ g.items.length }}</span>
            <span class="rf-k1-sub mono">{{ rfSubtotal(g.items) }}</span>
          </div>
          <template v-if="!rfFolded.has(g.key)">
            <div
              v-for="f in g.items" :key="'rff-' + f.id"
              class="rf-item" role="button" tabindex="0"
              :title="f.file_name"
              @click="$emit('preview', f)" @keydown.enter="$emit('preview', f)"
            >
              <span class="rf-dot" :style="{ background: dotColor(f.file_name) }"></span>
              <span class="rf-nm">{{ f.file_name }}</span>
              <span class="rf-n mono">{{ fmtSize(f.file_size) }}</span>
            </div>
          </template>
        </template>
        <div v-if="!rfFiles.length" class="rf-note">该文件夹还没有文件</div>
      </template>
    </template>

    <div v-else-if="!file" class="rail-empty">
      <template v-if="recent.length">
        <p class="rail-recent-cap">最近上传</p>
        <button
          v-for="f in recent.slice(0, 6)" :key="'rc-' + f.id"
          type="button" class="rail-recent-item"
          @click="$emit('pick-file', f)"
        >
          <span
            class="rail-recent-glyph"
            :style="{ color: TYPE_COLOR[extOfName(f)] || 'var(--color-text-placeholder)', background: `color-mix(in srgb, ${TYPE_COLOR[extOfName(f)] || 'var(--color-text-placeholder)'} 12%, transparent)` }"
          >{{ (extOfName(f) || 'FILE').toUpperCase().slice(0, 4) }}</span>
          <span class="rail-recent-name" :title="f.file_name || f.title">{{ f.file_name || f.title }}</span>
          <span class="rail-recent-day">{{ String(f.created_at || '').slice(5, 10) }}</span>
        </button>
        <p class="rail-empty-sub">点中栏行或上方条目，这里显示预览、评论与版本</p>
      </template>
      <template v-else>
        <p class="rail-empty-ico">▤</p>
        <p>选中一个文件，这里显示预览、信息、评论与版本。</p>
        <p class="rail-empty-sub">空格预览 · Enter 打开详情页 · Del 进回收站</p>
      </template>
    </div>
    <template v-else>
      <!-- 封面预览块 → 批次⑩.16 (用户选型 FIT 1 自适应舞台): 舞台高度随类型动画 -->
      <div class="rail-hero">
        <div ref="rfStageRef" class="rf-stage" :class="'rf-k-' + previewKind" :style="{ height: stageHeight + 'px' }">
          <!-- 加载中 (媒体/PDF blob) -->
          <div v-if="stageLoading" class="rf-load"><span class="rf-spin"></span></div>
          <!-- 缩略图/图片真图 (缩略图管线就位后 office 自动升级) -->
          <template v-else-if="coverUrl">
            <img :src="coverUrl" :alt="name" class="rf-img" @dblclick="onStageDblClick" />
            <span v-if="previewKind === 'office'" class="rf-auto">首页缩略图 · 自动</span>
          </template>
          <!-- 图片真图 -->
          <img v-else-if="previewKind === 'image'" :src="stageUrl" :alt="name" class="rf-img" @dblclick="onStageDblClick" />
          <!-- 视频播放器 (blob 流) -->
          <!-- 批次⑩.69 (选型 B): 视频自绘播放器 — 满铺画面 + 悬浮控件 (播放/进度/倍速/静音/全屏), 播放中自动隐匿 -->
          <div v-else-if="previewKind === 'video' && stageUrl" class="rf-vid" :class="{ hide: !vidHover && !(vidPlaying && !vidCtrlHide) }"
               @dblclick="onStageDblClick" @mouseenter="vidEnter" @mousemove="vidPoke" @mouseleave="vidLeave">
            <video ref="videoElRef" :src="stageUrl" playsinline class="rf-vid-el"
                   @click="vidToggle" @play="vidPlaying = true; vidPoke()" @pause="vidPlaying = false; vidPoke()"
                   @ended="vidPlaying = false; vidPoke()" @timeupdate="onVidTime" @loadedmetadata="onVidMeta"></video>
            <button v-if="!vidPlaying && !vidHover" class="rf-vid-big" title="播放" @click.stop="vidToggle">
              <svg viewBox="0 0 24 24"><path d="M7 4l14 8-14 8z"/></svg>
            </button>
            <div class="rf-vid-ctrl" @dblclick.stop>
              <button class="vc-btn" :title="vidPlaying ? '暂停' : '播放'" @click.stop="vidToggle">
                <svg v-if="!vidPlaying" viewBox="0 0 24 24"><path d="M7 4l14 8-14 8z"/></svg>
                <svg v-else viewBox="0 0 24 24"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>
              </button>
              <span class="vc-t">{{ fmtAudioTime(vidCur) }}</span>
              <div class="vc-seek" @pointerdown="vidSeekStart">
                <div class="vc-track">
                  <div class="vc-fill" :style="{ width: vidPct + '%' }"></div>
                  <div class="vc-thumb" :style="{ left: vidPct + '%' }"></div>
                </div>
              </div>
              <span class="vc-t">{{ fmtAudioTime(vidDur) }}</span>
              <button class="vc-btn vc-quality" :title="videoQuality === '720p' ? '当前 720p 流畅播放，点击切 4K 原片' : '当前 4K 原片，点击切 720p 流畅播放'" @click.stop="toggleVideoQuality">{{ videoQuality === '720p' ? '720p' : '4K' }}</button>
              <button class="vc-btn vc-spd" title="播放倍速" @click.stop="vidCycleSpeed">{{ vidSpeed }}x</button>
              <span class="rf-vid-volbox" :class="{ open: vidVolShow }" @dblclick.stop>
                <span class="rf-vid-volpop">
                  <span class="rf-vid-volpct">{{ Math.round(vidVol) }}%</span>
                  <input type="range" class="rf-vid-volslider" min="0" max="100" :value="vidVol"
                         @input="onVidVolInput" @dblclick.stop>
                </span>
                <button class="vc-btn" :title="vidVol === 0 ? '取消静音' : '音量'" @click.stop="vidVolShow = !vidVolShow">
                  <svg v-if="vidVol > 0" viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3a4.5 4.5 0 00-2.5-4v8a4.5 4.5 0 002.5-4z"/></svg>
                  <svg v-else viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.6 1.4l-1.4 1.4 2.1 2.1-2.1 2.1 1.4 1.4 2.1-2.1 2.1 2.1 1.4-1.4-2.1-2.1 2.1-2.1-1.4-1.4-2.1 2.1z"/></svg>
                </button>
              </span>
              <button class="vc-btn" :title="pptFull ? '退出全屏' : '全屏'" @click.stop="togglePptFull">
                <svg v-if="!pptFull" viewBox="0 0 24 24" class="vc-st"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>
                <svg v-else viewBox="0 0 24 24" class="vc-st"><path d="M4 14h6v6M20 10h-6V4M14 10l7 7M3 3l7 7"/></svg>
              </button>
            </div>
          </div>
          <!-- 批次⑩.64 (用户选型 C1): 深青横幅自绘播放器 — 原生控件音量键无法隐藏, 全自绘 -->
          <div v-else-if="previewKind === 'audio'" class="rf-audio">
            <div class="rf-audio-head">
              <span class="rf-audio-ico"><svg viewBox="0 0 24 24"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></span>
              <div class="rf-audio-tt">
                <div class="rf-audio-nm" :title="name">{{ name }}</div>
                <div class="rf-audio-meta">音频 · {{ fmtSize(file.file_size) }}</div>
              </div>
              <div class="rf-audio-tools">
                <div class="rf-audio-volbox">
                  <button type="button" class="rf-audio-vol" :class="{ muted: audioMuted }" title="静音" @click="toggleAudioMute">
                    <svg class="v-on" viewBox="0 0 24 24"><path d="M11 5L6 9H2v6h4l5 4V5z"/><path d="M15.5 8.5a5 5 0 010 7M18.5 5.5a9 9 0 010 13"/></svg>
                    <svg class="v-off" viewBox="0 0 24 24"><path d="M11 5L6 9H2v6h4l5 4V5z"/><path d="M16 9l5 6M21 9l-5 6"/></svg>
                  </button>
                  <input :value="audioVolume" @input="onAudioVolInput" type="range" class="rf-audio-vslider" min="0" max="100" title="音量" :style="audioVolStyle">
                </div>
                <button type="button" class="rf-audio-spd" title="播放倍速" @click="cycleAudioSpeed">{{ audioSpeed }}x</button>
              </div>
            </div>
            <div class="rf-audio-prow">
              <button type="button" class="rf-audio-play" :disabled="!stageUrl" :title="audioPlaying ? '暂停' : '播放'" @click="toggleAudioPlay">
                <svg v-if="!audioPlaying" viewBox="0 0 24 24"><path d="M7 4l14 8-14 8z"/></svg>
                <svg v-else viewBox="0 0 24 24"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>
              </button>
              <span class="rf-audio-t mono">{{ fmtAudioTime(audioCur) }}</span>
              <div class="rf-audio-seek" @pointerdown="audioSeekStart">
                <div class="rf-audio-seek-track">
                  <div class="rf-audio-seek-fill" :style="{ width: audioPct + '%' }"></div>
                  <div class="rf-audio-seek-thumb" :style="{ left: audioPct + '%' }"></div>
                </div>
              </div>
              <span class="rf-audio-t mono">{{ fmtAudioTime(audioDur) }}</span>
            </div>
            <audio v-if="stageUrl" ref="audioElRef" :src="stageUrl" preload="metadata" class="rf-audio-el"
                   @play="audioPlaying = true" @pause="audioPlaying = false" @ended="audioPlaying = false"
                   @timeupdate="onAudioTime" @loadedmetadata="onAudioMeta"></audio>
          </div>
          <!-- 批次⑩.17: 自研 PPT 结构化渲染 (python-pptx JSON → HTML) -->
          <!-- 批次⑩.25 (用户拍板): PPT 逐页 PNG 图片浏览 (LibreOffice 管线), 弃自研 HTML 渲染 -->
          <div v-else-if="previewKind === 'ppt'" class="rf-ppt" ref="pptStageRef" @dblclick="onStageDblClick">
            <div v-if="pptImgStatus === 'loading' || pptImgStatus === 'converting'" class="rf-skel">
              <div class="rf-conv-t">正在把 PPT 转换为图片…</div>
              <div class="rf-conv-s">首次约 10-30 秒 · 之后打开秒出</div>
              <div class="rf-skel-ttl" style="margin-top:18px"></div>
              <div class="rf-skel-ln" style="width:78%"></div>
              <div class="rf-skel-ln" style="width:62%"></div>
            </div>
            <div v-else-if="pptImgStatus === 'error'" class="rf-conv-t" style="color:var(--color-danger)">转换失败：{{ pptImgError }}</div>
            <template v-else-if="pptImgStatus === 'ready'">
              <div class="rf-slide-wrap">
                <Transition name="rfpg" mode="out-in">
                  <img
                    :key="pptPageClamped"
                    :src="pptBlobCurrent || undefined"
                    class="rf-ppt-img"
                    @load="onImgLoad"
                  />
                </Transition>
              </div>
              <div class="rf-pill">
                <button type="button" class="rf-pill-btn" :disabled="pptPageClamped <= 1" @click="prevPptPage">‹</button>
                <span class="rf-pill-pg mono">{{ pptPageClamped }} / {{ pptImgTotalSafe }}</span>
                <button type="button" class="rf-pill-btn" :disabled="pptPageClamped >= pptImgTotalSafe" @click="nextPptPage">›</button>
                <span class="rf-pill-sep"></span>
                <button type="button" class="rf-fs-btn" :title="pptFull ? '退出放映' : '全屏放映'" @click="togglePptFull">
                  <svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" /></svg>
                  {{ pptFull ? '退出放映' : '全屏' }}
                </button>
              </div>
            </template>
          </div>
          <!-- 批次⑩.53 (选型 C 改): DOCX 预览 — 常态首页竖版自适应, 全屏才出缩略图侧栏 -->
          <div v-else-if="previewKind === 'docx' || previewKind === 'pdf'" class="rf-ppt" ref="docxStageRef" @dblclick="onStageDblClick">
            <div v-if="docxImgStatus === 'loading' || docxImgStatus === 'converting'" class="rf-skel">
              <div class="rf-conv-t">正在把 {{ previewKind === 'pdf' ? 'PDF' : 'DOCX' }} 转换为可预览格式…</div>
              <div class="rf-conv-s">首次约 10-30 秒 · 之后打开秒出</div>
              <div class="rf-skel-ttl" style="margin-top:18px"></div>
              <div class="rf-skel-ln" style="width:78%"></div>
              <div class="rf-skel-ln" style="width:62%"></div>
            </div>
            <div v-else-if="docxImgStatus === 'error'" class="rf-conv-t" style="color:var(--color-danger)">转换失败：{{ docxImgError }}</div>
            <template v-else-if="docxImgStatus === 'ready'">
              <div class="docx-fs-wrap" :class="{ fs: pptFull }">
                <div v-if="pptFull" class="docx-thumbs">
                  <img
                    v-for="t in docxThumbItems" :key="'dt' + t.i"
                    :src="t.url"
                    class="docx-thumb"
                    :class="{ on: t.i === docxPageClamped }"
                    @click="docxPage = t.i"
                  />
                </div>
                <div class="docx-main">
                  <div class="rf-slide-wrap">
                    <Transition name="rfpg" mode="out-in">
                      <img
                        :key="docxPageClamped"
                        :src="docxBlobCurrent || undefined"
                        class="rf-ppt-img"
                        @load="onDocxImgLoad"
                      />
                    </Transition>
                  </div>
                  <div class="rf-pill rf-pill-docx">
                    <button type="button" class="rf-pill-btn" :disabled="docxPageClamped <= 1" @click="prevDocxPage">‹</button>
                    <span class="rf-pill-pg mono">{{ docxPageClamped }} / {{ docxImgTotalSafe }}</span>
                    <button type="button" class="rf-pill-btn" :disabled="docxPageClamped >= docxImgTotalSafe" @click="nextDocxPage">›</button>
                    <span class="rf-pill-sep"></span>
                    <button type="button" class="rf-fs-btn" :title="pptFull ? '退出放映' : '全屏阅读'" @click="toggleDocxFull">
                      <svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" /></svg>
                      {{ pptFull ? '退出放映' : '全屏阅读' }}
                    </button>
                  </div>
                </div>
              </div>
            </template>
          </div>
          <!-- 批次⑩.65 (2026-09-07 选型 D): XLSX 预览 — 深青横幅头 + 工作表标签 + 前 8 行速览 -->
          <div v-else-if="previewKind === 'excel'" class="rf-xlsx" @dblclick="onStageDblClick">
            <div v-if="xlsxStatus === 'idle' || xlsxStatus === 'loading'" class="rf-skel">
              <div class="rf-conv-t">正在解析 Excel 工作表…</div>
              <div class="rf-conv-s">首次约 1-3 秒 · 之后打开秒出</div>
              <div class="rf-skel-ttl" style="margin-top:18px"></div>
              <div class="rf-skel-ln" style="width:78%"></div>
            </div>
            <div v-else-if="xlsxStatus === 'error' || !xlsxActiveSheet" class="rail-cover-ph" :style="{ borderColor: typeColor }">
              <span class="rail-cover-abbr">{{ typeAbbr }}</span>
              <span class="rail-cover-hint">无预览图</span>
            </div>
            <template v-else>
              <div class="rf-xlsx-head">
                <span class="rf-xlsx-ico"><svg viewBox="0 0 24 24"><path d="M4 3h16a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zm1 4v3h5V7H5zm7 0v3h7V7h-7zM5 12v3h5v-3H5zm7 0v3h7v-3h-7zM5 17v2h5v-2H5zm7 0v2h7v-2h-7z"/></svg></span>
                <div class="rf-xlsx-tt">
                  <div class="rf-xlsx-nm" :title="name">{{ name }}</div>
                  <div class="rf-xlsx-meta">{{ xlsxSheets.length }} 个工作表<template v-if="xlsxActiveSheet.total_rows"> · {{ xlsxActiveSheet.total_rows }} 行</template> · {{ fmtSize(file.file_size) }}</div>
                </div>
              </div>
              <div v-if="xlsxSheets.length > 1" class="rf-xlsx-tabs">
                <button
                  v-for="(s, i) in xlsxSheets" :key="'xTab' + i"
                  type="button" class="rf-xlsx-tab" :class="{ on: i === xlsxActive }"
                  :title="s.name" @click="xlsxActive = i"
                >{{ s.name }}</button>
              </div>
              <div ref="xlsxGridRef" class="rf-xlsx-gridwrap" tabindex="-1">
                <div v-if="!xlsxActiveSheet.rows.length" class="rf-xlsx-empty">空工作表</div>
                <table v-else class="rf-xlsx-grid" :style="{ zoom: xlsxZoom / 100 }">
                  <thead><tr><th v-for="(h, ci) in xlsxView.header" :key="'xh' + ci">{{ h }}</th></tr></thead>
                  <tbody>
                    <tr v-for="(r, ri) in xlsxView.body" :key="'xr' + ri">
                      <td v-for="(c, ci) in r" :key="'xc' + ci">{{ c }}</td>
                    </tr>
                  </tbody>
                </table>
                <div v-if="!pptFull" class="rf-xlsx-fade"></div>
              </div>
              <div class="rf-xlsx-foot">
                <template v-if="pptFull">
                  <span>全屏 · 已加载 {{ Math.max(0, xlsxActiveSheet.rows.length - 1) }} 行 · 滚轮/Ctrl+滚轮缩放</span>
                  <span class="rf-xlsx-zoom">
                    <button type="button" class="rf-xlsx-zbtn" :disabled="xlsxZoom <= 50" @click="adjustXlsxZoom(-10)">−</button>
                    <span class="rf-xlsx-zpct">{{ xlsxZoom }}%</span>
                    <button type="button" class="rf-xlsx-zbtn" :disabled="xlsxZoom >= 200" @click="adjustXlsxZoom(10)">＋</button>
                    <button type="button" class="rf-xlsx-zbtn rf-xlsx-zreset" title="重置缩放" @click="xlsxZoom = 100">1:1</button>
                  </span>
                </template>
                <template v-else>仅预览前 {{ Math.min(8, Math.max(0, xlsxActiveSheet.rows.length - 1)) }} 行<template v-if="xlsxActiveSheet.truncated"> · 全屏查看更多</template></template>
              </div>
            </template>
          </div>
          <!-- 批次⑩.66 (2026-09-07 选型 A): ZIP 预览 — 石墨横幅 + 面包屑下钻清单 -->
          <div v-else-if="previewKind === 'zip'" class="rf-zip" @dblclick="onZipDblClick">
            <div v-if="zipStatus === 'idle' || zipStatus === 'loading'" class="rf-skel">
              <div class="rf-conv-t">正在读取压缩包目录…</div>
              <div class="rf-conv-s">首次约 1-3 秒 · 之后打开秒出</div>
              <div class="rf-skel-ttl" style="margin-top:18px"></div>
              <div class="rf-skel-ln" style="width:78%"></div>
            </div>
            <div v-else-if="zipStatus === 'error' || !zipMeta" class="rail-cover-ph" :style="{ borderColor: typeColor }">
              <span class="rail-cover-abbr">{{ typeAbbr }}</span>
              <span class="rail-cover-hint">无预览图</span>
            </div>
            <template v-else>
              <div class="rf-zip-head">
                <span class="rf-zip-ico"><svg viewBox="0 0 24 24"><path d="M4 3h16a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zm5 0v7l2-1.5L13 10V3H9zm2.5 9.5L10 14l1.5 1.5L13 14l-1.5-1.5z"/></svg></span>
                <div class="rf-zip-tt">
                  <div class="rf-zip-nm" :title="name">{{ name }}</div>
                  <div class="rf-zip-meta">{{ zipMeta.total_dirs }} 个文件夹 · {{ zipMeta.total_files }} 个文件 · {{ fmtSize(file.file_size) }}<template v-if="zipMeta.total_size"> → 解压 {{ fmtSize(zipMeta.total_size) }}</template></div>
                </div>
              </div>
              <div class="rf-zip-crumb">
                <button type="button" class="zc-seg" :class="{ cur: !zipPath.length }" @click="zipPath = []">{{ name }}</button>
                <template v-for="(seg, i) in zipPath" :key="'zc' + i">
                  <span class="zc-sep">/</span>
                  <button type="button" class="zc-seg" :class="{ cur: i === zipPath.length - 1 }" @click="zipPath = zipPath.slice(0, i + 1)">{{ seg }}</button>
                </template>
              </div>
              <div ref="zipListRef" class="rf-zip-list" tabindex="-1">
                <div v-for="d in zipChildren.dirs" :key="'zd' + d.name" class="rf-zip-item" @click="zipPath = [...zipPath, d.name]">
                  <span class="glyph">📁</span>
                  <span class="nm">{{ d.name }}</span>
                  <span class="cnt">{{ d.cnt }} 项</span>
                  <span class="chev"><svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg></span>
                </div>
                <div v-for="f in zipChildren.files" :key="'zf' + f.name" class="rf-zip-item">
                  <span class="glyph">📄</span>
                  <span class="nm">{{ f.name }}</span>
                  <span class="sz">{{ fmtSize(f.size) }}</span>
                </div>
                <div v-if="!zipChildren.dirs.length && !zipChildren.files.length" class="rf-zip-empty">空文件夹</div>
                <div v-if="!pptFull" class="rf-zip-fade"></div>
              </div>
              <div class="rf-zip-foot">
                <template v-if="pptFull">全屏 · 共 {{ zipEntries.length }} 项 · 滚动查看</template>
                <template v-else>本级 {{ zipChildren.dirs.length + zipChildren.files.length }} 项 · 点文件夹名进入下一级</template>
              </div>
            </template>
          </div>
          <!-- 批次⑩.67 (2026-09-07 选型 A): CSV 预览 — 深青横幅 + 数据网格 (与 xlsx 同交互) -->
          <div v-else-if="previewKind === 'csv'" class="rf-csv" @dblclick="onStageDblClick">
            <div v-if="csvStatus === 'idle' || csvStatus === 'loading'" class="rf-skel">
              <div class="rf-conv-t">正在解析 CSV 数据…</div>
              <div class="rf-conv-s">首次约 1-3 秒 · 之后打开秒出</div>
              <div class="rf-skel-ttl" style="margin-top:18px"></div>
              <div class="rf-skel-ln" style="width:78%"></div>
            </div>
            <div v-else-if="csvStatus === 'error' || !csvView.header.length" class="rail-cover-ph" :style="{ borderColor: typeColor }">
              <span class="rail-cover-abbr">{{ typeAbbr }}</span>
              <span class="rail-cover-hint">无预览图</span>
            </div>
            <template v-else>
              <div class="rf-csv-head">
                <span class="rf-csv-ico"><svg viewBox="0 0 24 24"><path d="M4 3h16a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zm1 4v3h5V7H5zm7 0v3h7V7h-7zM5 12v3h5v-3H5zm7 0v3h7v-3h-7zM5 17v2h5v-2H5zm7 0v2h7v-2h-7z"/></svg></span>
                <div class="rf-csv-tt">
                  <div class="rf-csv-nm" :title="name">{{ name }}</div>
                  <div class="rf-csv-meta">{{ csvMeta.total_rows }} 行 × {{ csvMeta.cols }} 列 · {{ (csvMeta.encoding || '').toUpperCase() }} · {{ fmtSize(file.file_size) }}</div>
                </div>
              </div>
              <div ref="csvGridRef" class="rf-csv-gridwrap" tabindex="-1">
                <table class="rf-csv-grid" :style="{ zoom: xlsxZoom / 100 }">
                  <thead><tr><th v-for="(h, ci) in csvView.header" :key="'ch' + ci">{{ h }}</th></tr></thead>
                  <tbody>
                    <tr v-for="(r, ri) in csvView.body" :key="'cr' + ri">
                      <td v-for="(c, ci) in r" :key="'cc' + ci">{{ c }}</td>
                    </tr>
                  </tbody>
                </table>
                <div v-if="!pptFull" class="rf-csv-fade"></div>
              </div>
              <div class="rf-csv-foot">
                <template v-if="pptFull">
                  <span>全屏 · 已加载 {{ Math.max(0, csvRows.length - 1) }} 行 · 滚轮/Ctrl+滚轮缩放</span>
                  <span class="rf-xlsx-zoom">
                    <button type="button" class="rf-xlsx-zbtn" :disabled="xlsxZoom <= 50" @click="adjustXlsxZoom(-10)">−</button>
                    <span class="rf-xlsx-zpct">{{ xlsxZoom }}%</span>
                    <button type="button" class="rf-xlsx-zbtn" :disabled="xlsxZoom >= 200" @click="adjustXlsxZoom(10)">＋</button>
                    <button type="button" class="rf-xlsx-zbtn rf-xlsx-zreset" title="重置缩放" @click="xlsxZoom = 100">1:1</button>
                  </span>
                </template>
                <template v-else>仅预览前 {{ Math.min(8, Math.max(0, csvRows.length - 1)) }} 行<template v-if="csvMeta.truncated"> · 全屏查看全部 {{ csvMeta.total_rows }} 行</template></template>
              </div>
            </template>
          </div>
          <!-- 批次⑩.68 (2026-09-07 选型 D): 文本类预览 — 按扩展名智能渲染 (md 排版/json 高亮/原文) -->
          <div v-else-if="previewKind === 'text'" class="rf-txt" @dblclick="onStageDblClick">
            <div v-if="textLoading" class="rf-skel">
              <div class="rf-conv-t">正在读取文本…</div>
              <div class="rf-skel-ttl" style="margin-top:14px"></div>
              <div class="rf-skel-ln" style="width:82%"></div>
              <div class="rf-skel-ln" style="width:64%"></div>
            </div>
            <div v-else-if="!textPreview" class="rail-cover-ph" :style="{ borderColor: typeColor }">
              <span class="rail-cover-abbr">{{ typeAbbr }}</span>
              <span class="rail-cover-hint">空文件或无法预览</span>
            </div>
            <template v-else>
              <div class="rf-txt-head">
                <span class="rf-txt-ico"><svg viewBox="0 0 24 24"><path d="M6 2h9l5 5v15a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1zm8 1.5V8h4.5L14 3.5zM8 12h8v1.6H8V12zm0 4h8v1.6H8V16zm0-8h5v1.6H8V8z"/></svg></span>
                <div class="rf-txt-tt">
                  <div class="rf-txt-nm" :title="name">{{ name }}</div>
                  <div class="rf-txt-meta">{{ textStats }}</div>
                </div>
              </div>
              <div ref="txtBodyRef" class="rf-txt-body" tabindex="-1">
                <div v-if="textMode === 'md'" class="rf-txt-md" v-html="renderedMd"></div>
                <pre v-else-if="textMode === 'json'" class="rf-txt-pre" v-html="renderedJson"></pre>
                <pre v-else class="rf-txt-pre">{{ textPreview }}</pre>
                <div v-if="!pptFull" class="rf-txt-fade"></div>
              </div>
              <div class="rf-txt-foot">
                <template v-if="pptFull">全屏 · 滚动查看</template>
                <template v-else>{{ textMode === 'md' ? 'Markdown 渲染' : textMode === 'json' ? 'JSON 格式化' : '原文' }}<template v-if="(file.file_size || 0) > 32768"> · 前 32 KB · 全屏继续看</template><template v-else> · 双击全屏</template></template>
              </div>
            </template>
          </div>
          <!-- 兜底占位 -->
          <div v-else class="rail-cover-ph" :style="{ borderColor: typeColor }">
            <span class="rail-cover-abbr">{{ typeAbbr }}</span>
            <span class="rail-cover-hint">{{ thumbnailHint }}</span>
          </div>
        </div>
        <h3 class="rail-name" :title="name">{{ name }}<span v-if="(previewKind === 'ppt' || previewKind === 'docx' || previewKind === 'pdf') && (pptImgStatus === 'ready' || docxImgStatus === 'ready')" class="rf-page-cnt">{{ (previewKind === 'ppt' ? pptPageClamped : docxPageClamped) }} / {{ (previewKind === 'ppt' ? pptImgTotalSafe : docxImgTotalSafe) }} 页</span></h3>
        <!-- 批次⑩.37 (用户选型 B): ppt 时首排三键 上一页·全屏放映·下一页, 悬浮胶囊退役 (仅全屏态保留) -->
        <div class="rail-actions" :class="{ 'rail-actions--pager': previewKind === 'ppt' || previewKind === 'docx' || previewKind === 'pdf' }">
          <template v-if="previewKind === 'ppt' || previewKind === 'docx' || previewKind === 'pdf'">
            <button type="button" class="rail-act pg pv" :disabled="prevDisabled" title="上一页 (←)" @click="prevAnyPage">
              <span class="pg-arr"><svg viewBox="0 0 24 24"><path d="M15 18l-6-6 6-6" /></svg></span><span class="pg-lbl">上一页</span>
            </button>
            <button type="button" class="rail-act pri" :title="pptFull ? '退出放映' : '全屏放映'" @click="togglePptFull">
              <span class="rf-act-fs-ico"><svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" /></svg></span>{{ pptFull ? '退出放映' : '全屏放映' }}
            </button>
            <button type="button" class="rail-act pg nx" :disabled="nextDisabled" title="下一页 (→)" @click="nextAnyPage">
              <span class="pg-lbl">下一页</span><span class="pg-arr"><svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6" /></svg></span>
            </button>
          </template>
          <template v-else>
            <button type="button" class="rail-act pri" :title="pptFull ? '退出放映' : '全屏放映'" @click="togglePptFull">
              <span class="rf-act-fs-ico"><svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" /></svg></span>{{ pptFull ? '退出放映' : '全屏放映' }}
            </button>
            <button type="button" class="rail-act" @click="$emit('download', file)">
              <span>⬇</span>下载
            </button>
            <button type="button" class="rail-act" @click="$emit('share', file)">
              <span>◈</span>分享
            </button>
            <button
              type="button"
              class="rail-act"
              :class="{ starred: file.is_starred }"
              :aria-pressed="!!file.is_starred"
              @click="$emit('toggle-star', file)"
            >
              <span>★</span>{{ file.is_starred ? '已收藏' : '收藏' }}
            </button>
          </template>
        </div>
        <!-- 批次⑩.38 (选型 A): ppt 二排 3 列, 空位消失 -->
        <div v-if="previewKind === 'ppt' || previewKind === 'docx' || previewKind === 'pdf'" class="rail-actions rail-actions--second rail-actions--pager">
          <button type="button" class="rail-act" @click="$emit('download', file)">
            <span>⬇</span>下载
          </button>
          <button type="button" class="rail-act" @click="$emit('share', file)">
            <span>◈</span>分享
          </button>
          <button
            type="button"
            class="rail-act"
            :class="{ starred: file.is_starred }"
            :aria-pressed="!!file.is_starred"
            @click="$emit('toggle-star', file)"
          >
            <span>★</span>{{ file.is_starred ? '已收藏' : '收藏' }}
          </button>
        </div>
        <div class="rail-actions rail-actions--second rail-actions--pager">
          <!-- 2026-09-05: "加入知识库"按钮移除 — 网盘文件上传后已默认自动入库 RAG -->
          <button type="button" class="rail-act wide" @click="$emit('rename', file)">✎ 重命名</button>
          <button type="button" class="rail-act wide" @click="$emit('move', file)">📂 移动</button>
          <button type="button" class="rail-act wide danger" @click="$emit('delete', file)">🗑 删除</button>
        </div>
      </div>

      <!-- 元数据 -->
      <dl class="rail-meta">
        <dt>位置</dt>
        <dd>
          <button v-if="file.folder_id" type="button" class="rail-link" @click="$emit('goto-folder', file.folder_id)">
            📂 {{ file.folder_name || ('文件夹 #' + file.folder_id) }}
          </button>
          <span v-else>团队共享盘 · 根目录</span>
        </dd>
        <dt>大小</dt><dd class="mono">{{ fmtSize(file.file_size) }}</dd>
        <dt>类型</dt><dd>{{ (file.file_type || typeAbbr) }}<template v-if="versionNumber > 1"> · v{{ versionNumber }}</template></dd>
        <dt>上传者</dt><dd>{{ file.owner_name || file.owner_username || '—' }}</dd>
        <dt>上传于</dt><dd class="mono">{{ fmtDT(file.created_at) }}</dd>
        <dt>修改于</dt><dd class="mono">{{ fmtDT(file.updated_at) }}</dd>
        <dt>下载数</dt><dd class="mono">{{ file.download_count || 0 }}</dd>
        <dt>分享</dt>
        <dd>
          <span v-if="!file.share_token">未开启</span>
          <span v-else>已开启<template v-if="file.share_expires_at"> · 至 {{ fmtDT(file.share_expires_at) }}</template></span>
        </dd>

      </dl>

      <!-- tabs: 评论 / 版本 -->
      <div class="rail-tabs" role="tablist">
        <button
          type="button" role="tab" class="rail-tab" :class="{ on: tab === 'comments' }"
          :aria-selected="tab === 'comments'" @click="tab = 'comments'"
        >评论</button>
        <button
          type="button" role="tab" class="rail-tab" :class="{ on: tab === 'versions' }"
          :aria-selected="tab === 'versions'" @click="switchVersions"
        >版本<span v-if="versions.length" class="rail-tab-n mono">{{ versions.length }}</span></button>
      </div>

      <div class="rail-pane">
        <template v-if="tab === 'comments'">
          <CommentThread
            :key="'cmt-' + file.id"
            :file-id="file.id"
            :current-user-id="currentUserId"
            :is-file-owner="isFileOwner"
          />
        </template>
        <template v-else>
          <div v-if="versionsLoading" class="rail-note">加载版本…</div>
          <div v-else-if="!versions.length" class="rail-note">
            暂无历史版本 — 重新上传同名文件会自动生成 v2。
          </div>
          <template v-else>
            <button type="button" class="rail-diff-btn" @click="$emit('open-versions-dialog', file)">
              版本管理 · 对比任意两版…
            </button>
            <ul class="rail-vers">
              <li v-for="v in versions" :key="v.id" class="rail-ver">
                <span class="rail-ver-no mono" :class="{ cur: v.version_number === (file.version_number || 1) }">v{{ v.version_number }}</span>
                <span class="rail-ver-body">
                  {{ fmtDT(v.created_at) }} · {{ v.uploaded_by_name || '—' }}
                  <small v-if="v.change_note">{{ v.change_note }}</small>
                </span>
                <button
                  v-if="v.version_number !== (file.version_number || 1)"
                  type="button" class="rail-ver-act restore"
                  @click="restoreVersion(v)"
                >恢复此版</button>
              </li>
            </ul>
          </template>
        </template>
      </div>
    </template>
  </aside>
</template>

<script setup>
import { ref, computed, reactive, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'
import { marked } from 'marked'
import CommentThread from '@/components/drive/CommentThread.vue'
import { useDriveFiles } from '@/composables/useDriveFiles'
import { useUserStore } from '@/stores/user'
import { parseDbDate } from '@/utils/format'

const props = defineProps({
  file: { type: Object, default: null },
  /** 未选中文件时右栏兜底展示的本目录最近条目 (父层传当前列表前几名) */
  recent: { type: Array, default: () => [] },
  // 批次⑩.14 (RAIL A): 文件夹预览态 — 点中栏文件夹行时显示下一级内容
  folder: { type: Object, default: null },
  /** 该文件夹的子文件夹 (父层从 folderTree 取, 已含 children 计数) */
  folderChildren: { type: Array, default: () => [] },
})
const emit = defineEmits([
  'preview', 'download', 'share', 'toggle-star', 'rename', 'move', 'delete',
  'goto-folder', 'open-versions-dialog', 'refresh',
  'pick-file',
  'open-folder', 'share-folder', 'toggle-star-folder',
])

const { listVersions, restoreVersion: restoreApi } = useDriveFiles()
const userStore = useUserStore()
const currentUserId = computed(() => userStore.userInfo?.id ?? null)
const isFileOwner = computed(() => !!(props.file && currentUserId.value && props.file.created_by === currentUserId.value))

const name = computed(() => props.file?.file_name || props.file?.title || `文件 ${props.file?.id}`)
const versionNumber = computed(() => props.file?.version_number || 1)

const tab = ref('comments')
watch(() => props.file?.id, () => { tab.value = 'comments' })



/* ---- 批次⑩.14 (RAIL A): 文件夹下一级文件预览 (懒拉 8 条, 换夹即刷新) ---- */
const rfFiles = ref([])
const rfTotal = ref(0)
const rfLoading = ref(false)
let rfSeq = 0
/* 批次⑩.40: 组折叠态 — 声明必须在下方 watch 之前 (刷新恢复场景 watch 同步执行, 后置声明会 TDZ) */
const rfFolded = ref(new Set())
function toggleRfGroup(key) {
  const s = new Set(rfFolded.value)
  if (s.has(key)) s.delete(key)
  else s.add(key)
  rfFolded.value = s
}
watch(() => props.folder?.id, async (fid) => {
  rfFiles.value = []
  rfTotal.value = 0
  rfFolded.value = new Set()
  if (fid == null) return
  const seq = ++rfSeq
  rfLoading.value = true
  try {
    const resp = await axios.get('/api/v1/drive/files', {
      params: { folder_id: fid, view: 'team', page: 1, page_size: 100, sort_by: 'created_at', sort_order: 'desc' },
    })
    if (seq !== rfSeq) return  // 已切到别的文件夹, 丢弃过期响应
    rfFiles.value = resp.data.items || []
    rfTotal.value = resp.data.total || 0
  } catch { /* 预览拉取失败静默, 空态兜底 */ }
  finally { if (seq === rfSeq) rfLoading.value = false }
}, { immediate: true })

const RF_DOT = { pdf: 'var(--color-file-pdf)', doc: 'var(--color-file-doc)', docx: 'var(--color-file-doc)', ppt: 'var(--color-warning)', pptx: 'var(--color-warning)', xls: 'var(--color-file-excel)', xlsx: 'var(--color-file-excel)', csv: 'var(--color-file-excel)', png: 'var(--color-file-image)', jpg: 'var(--color-file-image)', jpeg: 'var(--color-file-image)', mp4: 'var(--color-file-video)', mov: 'var(--color-file-video)', m4a: 'var(--color-warning)', mp3: 'var(--color-warning)' }

/* 批次⑩.39 (K1): 文件夹文件按类型分组 (组序固定, 组内保持服务端时间倒序) */
const RF_TYPE_GROUPS = [
  { key: 'ppt', label: 'PPT 演示文稿', color: 'var(--color-warning)', exts: ['ppt', 'pptx', 'pps', 'ppsx'] },
  { key: 'doc', label: 'Word 文档', color: 'var(--color-file-doc)', exts: ['doc', 'docx'] },
  { key: 'xls', label: 'Excel 表格', color: 'var(--color-file-excel)', exts: ['xls', 'xlsx', 'csv'] },
  { key: 'pdf', label: 'PDF 文档', color: 'var(--color-file-pdf)', exts: ['pdf'] },
  { key: 'img', label: '图片', color: 'var(--color-file-image)', exts: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'heic'] },
  { key: 'video', label: '视频', color: 'var(--color-file-video)', exts: ['mp4', 'mov', 'avi', 'mkv', 'webm'] },
  { key: 'audio', label: '音频', color: 'var(--color-warning)', exts: ['mp3', 'm4a', 'wav', 'flac', 'aac', 'ogg'] },
]
const rfGroups = computed(() => {
  const buckets = new Map()
  const other = []
  for (const f of rfFiles.value) {
    const ext = (f.file_name || '').split('.').pop().toLowerCase()
    const g = RF_TYPE_GROUPS.find(t => t.exts.includes(ext))
    if (g) {
      if (!buckets.has(g.key)) buckets.set(g.key, { ...g, items: [] })
      buckets.get(g.key).items.push(f)
    } else {
      other.push(f)
    }
  }
  const list = RF_TYPE_GROUPS.filter(t => buckets.has(t.key)).map(t => buckets.get(t.key))
  if (other.length) list.push({ key: 'other', label: '其他文件', color: 'var(--color-text-placeholder)', items: other })
  return list
})
function rfSubtotal(items) {
  return fmtSize(items.reduce((s, f) => s + (f.file_size || 0), 0))
}
function dotColor(name) {
  const ext = (name || '').split('.').pop().toLowerCase()
  return RF_DOT[ext] || 'var(--color-text-placeholder)'
}
function fmtMonth(iso) {
  if (!iso) return '—'
  const d = parseDbDate(iso)
  if (!d) return '—'
  return d.getFullYear() === new Date().getFullYear()
    ? `${d.getMonth() + 1} 月`
    : `${d.getFullYear()} 年 ${d.getMonth() + 1} 月`
}

/* ---- 类型色块 ---- */
const TYPE_COLOR = {
  pdf: 'var(--color-file-pdf)', doc: 'var(--color-file-doc)', docx: 'var(--color-file-doc)',
  ppt: 'var(--color-warning)', pptx: 'var(--color-warning)',
  xls: 'var(--color-file-excel)', xlsx: 'var(--color-file-excel)', csv: 'var(--color-file-excel)',
  png: 'var(--color-file-image)', jpg: 'var(--color-file-image)', jpeg: 'var(--color-file-image)',
  gif: 'var(--color-file-image)', tiff: 'var(--color-file-image)',
  mp4: 'var(--color-danger)', mov: 'var(--color-danger)',
  m4a: 'var(--color-accent)', mp3: 'var(--color-accent)', wav: 'var(--color-accent)',
  zip: 'var(--color-file-archive)', rar: 'var(--color-file-archive)',
}
/** 最近条目按扩展名着色 (与 typeColor 同源映射, 纯函数供模板使用) */
function extOfName(f) {
  const n = (f.file_name || f.title || '').toLowerCase()
  const i = n.lastIndexOf('.')
  return i > 0 ? n.slice(i + 1) : ''
}
const extOf = computed(() => {
  const n = name.value.toLowerCase()
  return n.slice(n.lastIndexOf('.') + 1)
})
const typeAbbr = computed(() => (extOf.value || 'FILE').toUpperCase().slice(0, 4))
const typeColor = computed(() => TYPE_COLOR[extOf.value] || 'var(--color-text-placeholder)')
// 2026-12-05: 后端从来没有写过 'processing'（类 20.220：状态字段在说谎），所以这句
// 提示此前**永远显示「无预览图」**。现契约：pending = 还没有缩略图（待派发 / 生成中）。
const thumbnailHint = computed(() =>
  props.file?.thumbnail_status === 'pending' ? '缩略图生成中…' : '无预览图')

/* ---- 封面 (复用 /thumbnail 签名 URL, 与 FileCard 同源; 图片类直接 inline download) ---- */
const coverUrl = ref(null)
watch(() => [props.file?.id, props.file?.thumbnail_status], async () => {
  coverUrl.value = null
  const f = props.file
  if (!f) return
  if (['doc', 'docx', 'pdf', 'xlsx', 'zip', 'rar', 'csv'].includes(extOf.value)) return  // 批次⑩.62 分页/⑩.65 excel/⑩.66 压缩包/⑩.67 csv 预览分支接管
  if (f.thumbnail_status === 'ready') {
    try {
      const resp = await axios.get(`/api/v1/drive/files/${f.id}/thumbnail`)
      if (resp.data?.thumbnail_url) coverUrl.value = resp.data.thumbnail_url
    } catch { /* 无缩略图走类型块 */ }
  }
}, { immediate: true })

/* ---- 批次⑩.16 (用户选型 FIT 1 自适应舞台): 类型分层真预览 ---- */
const previewKind = computed(() => {
  const e = extOf.value
  if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(e)) return 'image'
  if (['mp4', 'mov', 'webm'].includes(e)) return 'video'
  if (['mp3', 'm4a', 'wav'].includes(e)) return 'audio'
  if (e === 'pdf') return 'pdf'
  if (e === 'pptx') return 'ppt'   // 批次⑩.17: 自研结构化渲染 (python-pptx JSON)
  if (e === 'csv') return 'csv'      // 批次⑩.67 (选型 A): csv-preview 数据网格 (编码自动探测)
  if (['md', 'txt', 'json', 'log'].includes(e)) return 'text'
  if (['doc', 'docx'].includes(e)) return 'docx'   // 批次⑩.53: LibreOffice 管线预览
  if (e === 'xlsx') return 'excel'   // 批次⑩.65 (选型 D): openpyxl JSON 速览 (xls 留 office 占位)
  if (['zip', 'rar'].includes(e)) return 'zip' // 批次⑩.66: 压缩包清单下钻 (2026-11-13 补 RAR)
  if (['ppt', 'xls'].includes(e)) return 'office'
  return 'none'
})
// 舞台高度: 文档 470 (A4) / 视频 189 (16:9) / 音频 130 / 图片 220 / 文本 300 / Office 220
const stageHeight = computed(() => {
  // 批次⑩.27: PPT 舞台高度跟随页图比例 (304 宽 × 16:9 ≈ 171px) — 横向长方形正好贴合
  if (previewKind.value === 'ppt') {
    const nat = pptImgNat.value
    return nat ? Math.round(304 * nat.h / nat.w) : Math.round(304 * 9 / 16)
  }
  if (previewKind.value === 'docx' || previewKind.value === 'pdf') {
    const nat = docxImgNat.value
    // 批次⑩.53: 竖版 A4 贴合 — 首页图自然比例未知前用 A4 竖比 (210:297)
    return nat ? Math.round(304 * nat.h / nat.w) : Math.round(304 * 297 / 210)
  }
  return { image: 220, video: 189, audio: 130, pdf: 470, text: 300, office: 220, excel: 268, zip: 272, csv: 268 }[previewKind.value] || 168
})

/* 媒体/PDF 预览取流。
   2026-11-16: 视频/音频/图片改为「短 token + 原生 Range 流式 URL」，
   否则 axios blob 会把 4GB 视频整个读进内存，在线播放必卡死。
   PDF 仍走 blob（后续由分页渲染管线消费）。 */
const stageUrl = ref(null)
const stageLoading = ref(false)
let stageSeq = 0
let stageIsBlob = false
// 视频画质：默认 720p 代理（流畅）；可切 4K 原片（需要 HEVC 解码支持）
const videoQuality = ref('720p') // 720p | 4k
const pendingVideoSeek = ref(null)
function clearStageUrl() {
  if (stageUrl.value && stageIsBlob) {
    try { URL.revokeObjectURL(stageUrl.value) } catch { /* 忽略 */ }
  }
  stageUrl.value = null
  stageIsBlob = false
}
async function loadStageBlob() {
  const seq = ++stageSeq
  clearStageUrl()
  const kind = previewKind.value
  if (!props.file || !['video', 'audio', 'pdf', 'image'].includes(kind)) { stageLoading.value = false; return }
  stageLoading.value = true
  try {
    if (['video', 'audio', 'image'].includes(kind)) {
      // 视频/音频播放期间会持续发 Range 请求，token 给 6h；图片给 10 分钟。
      const ttl = kind === 'image' ? 600 : 21600
      const tokenResp = await axios.get(
        `/api/v1/drive/files/${props.file.id}/download-token`,
        { params: { expires_seconds: ttl, ...(kind === 'video' && videoQuality.value === '720p' ? { proxy: 1 } : {}) } },
      )
      if (seq !== stageSeq) return
      const token = tokenResp.data?.token
      if (!token) return
      stageUrl.value =
        `/api/v1/drive/files/${props.file.id}/download?disposition=inline&dt=${encodeURIComponent(token)}`
      stageIsBlob = false
      return
    }
    const resp = await axios.get(`/api/v1/drive/files/${props.file.id}/download?disposition=inline`, { responseType: 'blob' })
    if (seq !== stageSeq) return
    stageUrl.value = URL.createObjectURL(resp.data)
    stageIsBlob = true
  } catch { /* 加载失败回落占位 */ }
  finally { if (seq === stageSeq) stageLoading.value = false }
}

/* 批次⑩.64 (选型 C1): 深青横幅自绘音频播放器状态 */
const audioElRef = ref(null)
const audioPlaying = ref(false)
const audioMuted = ref(false)
const audioVolume = ref(80)
const audioCur = ref(0)
const audioDur = ref(0)
const audioSpeedIdx = ref(0)
const AUDIO_SPEEDS = [1, 1.25, 1.5, 2, 0.75]
const audioSpeed = computed(() => {
  const v = AUDIO_SPEEDS[audioSpeedIdx.value]
  return Number.isInteger(v) ? v.toFixed(1) : String(v)
})
const audioPct = computed(() => (audioDur.value ? Math.min(100, audioCur.value / audioDur.value * 100) : 0))
const audioVolStyle = computed(() => ({
  background: `linear-gradient(to right, #fff ${audioVolume.value}%, rgba(255,255,255,.28) ${audioVolume.value}%)`,
}))

function fmtAudioTime(s) {
  if (!isFinite(s) || s < 0) s = 0
  return Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0')
}
function toggleAudioPlay() {
  const el = audioElRef.value
  if (!el) return
  if (el.paused) el.play().catch(() => {})
  else el.pause()
}
function onAudioVolInput(e) {
  const el = audioElRef.value
  audioVolume.value = Math.max(0, Math.min(100, Number(e.target.value) || 0))
  if (el) {
    el.volume = audioVolume.value / 100
    el.muted = audioVolume.value === 0
  }
  audioMuted.value = audioVolume.value === 0
}
function toggleAudioMute() {
  const el = audioElRef.value
  if (!el) return
  if (audioVolume.value === 0) {
    audioVolume.value = 40
    el.volume = 0.4
    el.muted = false
    audioMuted.value = false
  } else {
    el.muted = !el.muted
    audioMuted.value = el.muted
  }
}
function cycleAudioSpeed() {
  const el = audioElRef.value
  audioSpeedIdx.value = (audioSpeedIdx.value + 1) % AUDIO_SPEEDS.length
  if (el) el.playbackRate = AUDIO_SPEEDS[audioSpeedIdx.value]
}
function onAudioTime() {
  const el = audioElRef.value
  if (el && !audioSeeking) audioCur.value = el.currentTime
}
function onAudioMeta() {
  const el = audioElRef.value
  if (el) {
    audioDur.value = el.duration || 0
    el.volume = audioVolume.value / 100
  }
}
let audioSeeking = false
function audioSeekStart(e) {
  const el = audioElRef.value
  const trackEl = e.currentTarget
  if (!el || !audioDur.value || audioSeeking) return
  audioSeeking = true
  const apply = (ev) => {
    const r = trackEl.getBoundingClientRect()
    const p = Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width))
    el.currentTime = p * audioDur.value
    audioCur.value = el.currentTime
  }
  apply(e)
  trackEl.setPointerCapture?.(e.pointerId)
  const move = (ev) => { if (audioSeeking) apply(ev) }
  const up = () => {
    audioSeeking = false
    trackEl.removeEventListener('pointermove', move)
    trackEl.removeEventListener('pointerup', up)
    trackEl.removeEventListener('pointercancel', up)
  }
  trackEl.addEventListener('pointermove', move)
  trackEl.addEventListener('pointerup', up)
  trackEl.addEventListener('pointercancel', up)
}
/* 换文件即重置播放器状态 (audio 元素随 stageUrl 置空自动销毁停止) */
/* 批次⑩.76: 预览重置键 = id + updated_at — 同名重传 id 不变仅时间戳变, 只盯 id 会让预览挂在旧版本 */
const fileStamp = computed(() => (props.file ? `${props.file.id}:${props.file.updated_at || ''}` : null))
watch(fileStamp, () => {
  audioPlaying.value = false
  audioCur.value = 0
  audioDur.value = 0
  audioSpeedIdx.value = 0
  audioSeeking = false
  /* 批次⑩.69: 视频自绘播放器状态同步重置 */
  vidPlaying.value = false
  vidCur.value = 0
  vidDur.value = 0
  vidSpeedIdx.value = 0
  vidCtrlHide.value = false
  vidHover.value = false
  vidVolShow.value = false
})

/* ---- 批次⑩.69 (选型 B): 视频自绘播放器 — 悬浮控件/倍速/静音/双击全屏 ---- */
const videoElRef = ref(null)
const vidPlaying = ref(false)
const vidCur = ref(0)
const vidDur = ref(0)
const vidSpeedIdx = ref(0)
const vidCtrlHide = ref(false)
const vidHover = ref(false)
let vidHideTimer = null
const vidSpeed = computed(() => String(AUDIO_SPEEDS[vidSpeedIdx.value]))
const vidPct = computed(() => (vidDur.value ? Math.min(100, vidCur.value / vidDur.value * 100) : 0))
function vidToggle() {
  const el = videoElRef.value
  if (!el) return
  if (el.paused) el.play().catch(() => {})
  else el.pause()
}
function vidEnter() {
  vidHover.value = true
  vidPoke()
}
function vidPoke() {
  vidCtrlHide.value = false
  if (vidHideTimer) clearTimeout(vidHideTimer)
  if (vidPlaying.value) vidHideTimer = setTimeout(() => { vidCtrlHide.value = true }, 2500)
}
function vidLeave() { vidHover.value = false }
function onVidTime() {
  const el = videoElRef.value
  if (el && !vidSeeking) vidCur.value = el.currentTime
}
function onVidMeta() {
  const el = videoElRef.value
  if (el) {
    vidDur.value = el.duration || 0
    if (pendingVideoSeek.value != null) {
      const t = pendingVideoSeek.value
      pendingVideoSeek.value = null
      if (isFinite(t) && t > 0) {
        try { el.currentTime = t } catch { /* 忽略 */ }
      }
    }
  }
}

function toggleVideoQuality() {
  if (!props.file || previewKind.value !== 'video') return
  const t = videoElRef.value?.currentTime || 0
  pendingVideoSeek.value = t
  videoQuality.value = videoQuality.value === '720p' ? '4k' : '720p'
  loadStageBlob()
}
let vidSeeking = false
function vidSeekStart(e) {
  const el = videoElRef.value
  const trackEl = e.currentTarget
  if (!el || !vidDur.value || vidSeeking) return
  vidSeeking = true
  const apply = (ev) => {
    const r = trackEl.getBoundingClientRect()
    const p = Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width))
    el.currentTime = p * vidDur.value
    vidCur.value = el.currentTime
  }
  apply(e)
  trackEl.setPointerCapture?.(e.pointerId)
  const move = (ev) => { if (vidSeeking) apply(ev) }
  const up = () => {
    vidSeeking = false
    trackEl.removeEventListener('pointermove', move)
    trackEl.removeEventListener('pointerup', up)
    trackEl.removeEventListener('pointercancel', up)
  }
  trackEl.addEventListener('pointermove', move)
  trackEl.addEventListener('pointerup', up)
  trackEl.addEventListener('pointercancel', up)
}
function vidCycleSpeed() {
  const el = videoElRef.value
  vidSpeedIdx.value = (vidSpeedIdx.value + 1) % AUDIO_SPEEDS.length
  if (el) el.playbackRate = AUDIO_SPEEDS[vidSpeedIdx.value]
}
/* 批次⑩.70 (选型 C): 音量纵向浮层 — 点喇叭弹出竖杆+百分比, 拖动实时调音量, 点外部收起 */
const vidVol = ref(100)
const vidVolShow = ref(false)
function onVidVolInput(e) {
  const v = Math.max(0, Math.min(100, Number(e.target.value) || 0))
  vidVol.value = v
  e.target.style.setProperty('--v', v + '%')
  const el = videoElRef.value
  if (el) {
    el.volume = v / 100
    el.muted = v === 0
  }
}
function onDocClickCloseVol(e) {
  if (vidVolShow.value && !e.target.closest('.rf-vid-volbox')) vidVolShow.value = false
}

/* 文本类预览 (批次⑩.68 选型 D): /preview 现成通路 + 按扩展名智能渲染 */
const textPreview = ref('')
const textLoading = ref(false)
const txtBodyRef = ref(null)
let textLoadSeq = 0
async function loadTextPreview() {
  const seq = ++textLoadSeq
  textPreview.value = ''
  if (previewKind.value !== 'text' || !props.file) { textLoading.value = false; return }
  textLoading.value = true
  try {
    const resp = await axios.get(`/api/v1/drive/files/${props.file.id}/preview`)
    if (seq !== textLoadSeq) return
    textPreview.value = resp.data?.text_preview || ''
  } catch {
    if (seq === textLoadSeq) textPreview.value = ''
  } finally {
    if (seq === textLoadSeq) textLoading.value = false
  }
}
const textMode = computed(() => {
  const e = extOf.value
  if (e === 'md') return 'md'
  if (e === 'json') return 'json'
  return 'raw'
})
const textStats = computed(() => {
  const t = textPreview.value || ''
  const lines = t ? t.split('\n').length : 0
  return `${lines} 行 · ${t.length} 字 · ${fmtSize(props.file?.file_size || 0)}`
})
function escapeHtml(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}
const renderedMd = computed(() => {
  // 先整体转义再交给 marked — 文件内的原生 HTML 变纯文本, 杜绝 md 载体 XSS
  try {
    return marked.parse(escapeHtml(textPreview.value || ''), { breaks: true, gfm: true })
  } catch {
    return '<pre>' + escapeHtml(textPreview.value || '') + '</pre>'
  }
})
const renderedJson = computed(() => {
  try {
    const formatted = JSON.stringify(JSON.parse(textPreview.value), null, 2)
    const esc = escapeHtml(formatted)
    return esc.replace(/(&quot;[^&]*?&quot;)(\s*:)/g, '<span class="j-k">$1</span>$2')
              .replace(/: (&quot;[^&]*?&quot;)/g, ': <span class="j-s">$1</span>')
              .replace(/: (-?\d+(?:\.\d+)?)/g, ': <span class="j-n">$1</span>')
  } catch {
    return escapeHtml(textPreview.value || '')   // 非法 json → 原文展示
  }
})

/* ---- 批次⑩.25 (用户拍板): PPT 逐页 PNG 图片浏览 (后端 LibreOffice 管线) ---- */
const pptImgStatus = ref('idle')   // idle | loading | converting | ready | error
const pptImgError = ref('')
const pptImgUrls = ref([])
const pptImgTotal = ref(0)
const pptPage = ref(1)
const pptImgNat = ref(null)        // 首页图片原始尺寸 {w,h}
let pptPollTimer = null
let pptPollSeq = 0
const pptImgTotalSafe = computed(() => Math.max(1, pptImgTotal.value))
const pptPageClamped = computed(() => Math.min(Math.max(pptPage.value, 1), Math.max(1, pptImgTotal.value)))
function nextPptPage() { if (pptPage.value < pptImgTotal.value) pptPage.value++ }
function prevPptPage() { if (pptPage.value > 1) pptPage.value-- }
function onImgLoad(ev) {
  const img = ev.target
  if (img?.naturalWidth) pptImgNat.value = { w: img.naturalWidth, h: img.naturalHeight }
}

/* 页图带 Bearer 头经 axios 取 blob → objectURL; 预取当前±1 页 */
const pptBlobMap = reactive({})
const pptBlobCurrent = ref(null)
let blobSeq = 0
let pptActiveFid = null   // 批次⑩.78: 换文件后在途请求/重试按此失效, 防旧页图落进新文件缓存
async function ensurePageBlob(fid, pageIdx, attempt = 0) {
  if (fid == null || fid !== pptActiveFid || pptBlobMap[pageIdx]) return
  try {
    const resp = await axios.get(`/api/v1/drive/files/${fid}/pptx-pages/img-${pageIdx}`, { responseType: 'blob' })
    if (fid !== pptActiveFid) return   // 响应抵达前已换文件 → 整包丢弃 (blob 缓存按页号键, 不可跨文件复用)
    pptBlobMap[pageIdx] = URL.createObjectURL(resp.data)
    if (pageIdx === pptPageClamped.value) pptBlobCurrent.value = pptBlobMap[pageIdx]
  } catch {
    if (attempt < 4 && fid === pptActiveFid) setTimeout(() => ensurePageBlob(fid, pageIdx, attempt + 1), 1200 * (attempt + 1))
  }
}
async function refreshPptBlobs() {
  const fid = props.file?.id
  // 批次⑩.56 守卫: 非 ppt 或转换未就绪时绝不预取页图 (避免 404 刷屏)
  if (fid == null || previewKind.value !== 'ppt' || pptImgStatus.value !== 'ready') { pptBlobCurrent.value = null; return }
  pptActiveFid = fid
  const seq = ++blobSeq
  const p = pptPageClamped.value
  await ensurePageBlob(fid, p)
  if (p < pptImgTotalSafe.value) await ensurePageBlob(fid, p + 1)  // 预取下一页 (有边界)
  if (seq !== blobSeq) return
  pptBlobCurrent.value = pptBlobMap[p] || null
}
function stopPptPoll() { pptPollSeq++; if (pptPollTimer) { clearTimeout(pptPollTimer); pptPollTimer = null } }
function startPptPoll(fid) {
  stopPptPoll()
  const seq = ++pptPollSeq
  const tick = async () => {
    if (seq !== pptPollSeq) return
    try {
      const resp = await axios.get(`/api/v1/drive/files/${fid}/pptx-pages`)
      if (seq !== pptPollSeq) return   // 批次⑩.78: 在途响应抵达前已换文件 → 旧 status/total 不得落状态
      const st = resp.data?.status
      window.__pptPoll = { status: st, total: resp.data?.total, n: (resp.data?.pages || []).length, t: Date.now() }
      if (st === 'ready') {
        pptImgStatus.value = 'ready'
        pptImgUrls.value = resp.data.pages || []
        pptImgTotal.value = resp.data.total || (resp.data.pages || []).length
        return
      }
      if (st === 'error') {
        pptImgStatus.value = 'error'
        pptImgError.value = resp.data?.message || '转换失败'
        return
      }
      pptPollTimer = setTimeout(tick, 2000)
    } catch {
      pptPollTimer = setTimeout(tick, 2500)
    }
  }
  tick()
}
function revokePptBlobs() {
  for (const k of Object.keys(pptBlobMap)) { try { URL.revokeObjectURL(pptBlobMap[k]) } catch {} delete pptBlobMap[k] }
  pptBlobCurrent.value = null
}
/* 批次⑩.78 根治: 换文件的状态重置 watcher 必须先于 refreshPptBlobs 注册 —
   Vue pre-flush watcher 按创建顺序执行, 旧顺序里预取 watcher 先跑时 pptImgStatus
   还是上一个文件的 'ready'/total, 就绪守卫被穿透, 新文件页图在 LibreOffice 转换
   期间被抢跑预取 → 404 刷屏 (换文件瞬间 img 请求比首次轮询先到后端) */
watch([fileStamp, previewKind], ([stamp, kind]) => {
  const fid = stamp == null ? null : Number(String(stamp).split(':')[0])
  stopPptPoll()
  pptActiveFid = null
  pptPage.value = 1
  pptImgUrls.value = []
  pptImgTotal.value = 0
  pptImgNat.value = null
  pptImgError.value = ''
  revokePptBlobs()
  if (kind === 'ppt' && fid != null) {
    pptImgStatus.value = 'loading'
    startPptPoll(fid)
  } else {
    pptImgStatus.value = 'idle'
  }
}, { immediate: true })
watch([fileStamp, previewKind, pptPageClamped, pptImgStatus], refreshPptBlobs, { immediate: true })
onBeforeUnmount(() => { stopPptPoll(); revokePptBlobs() })

/* ---- 批次⑩.53: DOCX 预览 (LibreOffice 管线复用, 常态首页竖版 / 全屏缩略图) ---- */
const docxImgStatus = ref('idle')
const docxImgError = ref('')
const docxImgUrls = ref([])
const docxImgTotal = ref(0)
const docxPage = ref(1)
const docxImgNat = ref(null)
let docxPollTimer = null
let docxPollSeq = 0
const docxImgTotalSafe = computed(() => Math.max(1, docxImgTotal.value))
// 批次⑩.62: docx 与 pdf 共用同一分页预览状态机, 端点按类型切换
const pagedKind = computed(() => (previewKind.value === 'docx' || previewKind.value === 'pdf') ? previewKind.value : null)
const pagedEndpoint = computed(() => pagedKind.value === 'pdf' ? 'pdf-pages' : 'docx-pages')
const docxPageClamped = computed(() => Math.min(Math.max(docxPage.value, 1), Math.max(1, docxImgTotal.value)))
function nextDocxPage() { if (docxPage.value < docxImgTotal.value) docxPage.value++ }
function prevDocxPage() { if (docxPage.value > 1) docxPage.value-- }
function onDocxImgLoad(ev) {
  const img = ev.target
  if (img?.naturalWidth) docxImgNat.value = { w: img.naturalWidth, h: img.naturalHeight }
}
const docxBlobMap = reactive({})
const docxBlobCurrent = ref(null)
let docxBlobSeq = 0
let docxActiveFid = null   // 批次⑩.78: 同 pptx — 换文件后在途请求/重试按此失效
function docxThumbUrl(i) {
  return docxBlobMap[i] || ''
}
async function ensureDocxBlob(fid, pageIdx, attempt = 0) {
  if (fid == null || fid !== docxActiveFid || docxBlobMap[pageIdx]) return
  try {
    const resp = await axios.get('/api/v1/drive/files/' + fid + '/' + pagedEndpoint.value + '/img-' + pageIdx, { responseType: 'blob' })
    if (fid !== docxActiveFid) return   // 响应抵达前已换文件 → 整包丢弃 (blob 缓存按页号键, 不可跨文件复用)
    docxBlobMap[pageIdx] = URL.createObjectURL(resp.data)
    // 批次⑩.71: 拉到即挂载当前页 — 否则一次瞬时失败静默吞掉 → 永久黑屏无重试
    if (pageIdx === docxPageClamped.value) docxBlobCurrent.value = docxBlobMap[pageIdx]
  } catch {
    // 批次⑩.77: 404 多为上传后 updated_at 未稳定 (缩略图/RAG touch 使 key 轮换) — 拉长重试窗口盖住不稳定期
    if (attempt < 4 && fid === docxActiveFid) setTimeout(() => ensureDocxBlob(fid, pageIdx, attempt + 1), 1200 * (attempt + 1))
  }
}
async function refreshDocxBlobs() {
  const fid = props.file?.id
  // 批次⑩.56 守卫: 非 docx 或转换未就绪时绝不预取页图
  if (fid == null || !pagedKind.value || docxImgStatus.value !== 'ready') { docxBlobCurrent.value = null; return }
  docxActiveFid = fid
  const seq = ++docxBlobSeq
  const pg = docxPageClamped.value
  await ensureDocxBlob(fid, pg)
  if (pg < docxImgTotalSafe.value) await ensureDocxBlob(fid, pg + 1)
  if (seq !== docxBlobSeq) return
  docxBlobCurrent.value = docxBlobMap[pg] || null
}

let docxAllSeq = 0
async function ensureAllDocxBlobs(fid) {
  if (fid == null) return
  docxActiveFid = fid   // 批次⑩.78: 轮询 ready 早于 blob watcher 运行, 须先立 active fid 否则全量预取被守卫拦截
  const seq = ++docxAllSeq
  for (let i = 1; i <= docxImgTotalSafe.value; i++) {
    if (seq !== docxAllSeq) return
    await ensureDocxBlob(fid, i)
    await new Promise(r => setTimeout(r, 0))
  }
}
function stopDocxPoll() { docxPollSeq++; if (docxPollTimer) { clearTimeout(docxPollTimer); docxPollTimer = null } }
function startDocxPoll(fid) {
  stopDocxPoll()
  const seq = ++docxPollSeq
  const tick = async () => {
    if (seq !== docxPollSeq) return
    try {
      const resp = await axios.get('/api/v1/drive/files/' + fid + '/' + pagedEndpoint.value)
      if (seq !== docxPollSeq) return   // 批次⑩.78: 在途响应抵达前已换文件 → 旧 status/total 不得落状态
      const st = resp.data?.status
      if (st === 'ready') {
        docxImgStatus.value = 'ready'
        docxImgUrls.value = resp.data.pages || []
        docxImgTotal.value = resp.data.total || (resp.data.pages || []).length
        ensureAllDocxBlobs(fid)
      }
      if (st === 'error') {
        docxImgStatus.value = 'error'
        docxImgError.value = resp.data?.message || '转换失败'
        return
      }
      docxPollTimer = setTimeout(tick, 2000)
    } catch {
      docxPollTimer = setTimeout(tick, 2500)
    }
  }
  tick()
}
function revokeDocxBlobs() {
  for (const k of Object.keys(docxBlobMap)) { try { URL.revokeObjectURL(docxBlobMap[k]) } catch {} delete docxBlobMap[k] }
  docxBlobCurrent.value = null
}
/* 批次⑩.78 根治 (与 pptx 同因): 换文件的状态重置 watcher 必须先于 refreshDocxBlobs 注册,
   否则从 ready 的 docx/pdf 切到另一个时, 预取 watcher 仍读到上一个文件的 'ready'/total,
   守卫被穿透, 新文件页图在转换期间被抢跑预取 → 404 刷屏 */
watch([fileStamp, previewKind], ([stamp, kind]) => {
  const fid = stamp == null ? null : Number(String(stamp).split(':')[0])
  stopDocxPoll()
  docxActiveFid = null
  docxPage.value = 1
  docxImgUrls.value = []
  docxImgTotal.value = 0
  docxImgNat.value = null
  docxImgError.value = ''
  revokeDocxBlobs()
  if ((kind === 'docx' || kind === 'pdf') && fid != null) {
    docxImgStatus.value = 'loading'
    startDocxPoll(fid)
  } else {
    docxImgStatus.value = 'idle'
  }
}, { immediate: true })
watch([fileStamp, previewKind, docxPageClamped, docxImgStatus], refreshDocxBlobs, { immediate: true })
onBeforeUnmount(() => { stopDocxPoll(); revokeDocxBlobs() })

/* ---- 批次⑩.65 (选型 D): XLSX 预览 — openpyxl JSON, 常态表头+前 8 行 / 全屏缓存全量 ---- */
const XLSX_RAIL_ROWS = 8
const xlsxStatus = ref('idle')   // idle | loading | ready | error
const xlsxSheets = ref([])
const xlsxActive = ref(0)
let xlsxPollTimer = null
let xlsxPollSeq = 0
const xlsxZoom = ref(100)
const xlsxGridRef = ref(null)
function adjustXlsxZoom(d) { xlsxZoom.value = Math.min(200, Math.max(50, xlsxZoom.value + d)) }
const xlsxActiveSheet = computed(() => xlsxSheets.value[xlsxActive.value] || null)
const xlsxView = computed(() => {
  const s = xlsxActiveSheet.value
  if (!s || !s.rows?.length) return { header: [], body: [] }
  return {
    header: s.rows[0],
    body: pptFull.value ? s.rows.slice(1) : s.rows.slice(1, 1 + XLSX_RAIL_ROWS),
  }
})
function stopXlsxPoll() { if (xlsxPollTimer) { clearTimeout(xlsxPollTimer); xlsxPollTimer = null } }
function startXlsxPoll(fid) {
  stopXlsxPoll()
  const seq = ++xlsxPollSeq
  xlsxStatus.value = 'loading'
  const tick = async () => {
    if (seq !== xlsxPollSeq) return
    try {
      const resp = await axios.get(`/api/v1/drive/files/${fid}/xlsx-preview`, { params: { max_rows: 200 } })
      const st = resp.data?.status
      if (st === 'ready') {
        xlsxStatus.value = 'ready'
        xlsxSheets.value = resp.data.sheets || []
        xlsxActive.value = 0
        return
      }
      if (st === 'error') { xlsxStatus.value = 'error'; return }
      xlsxPollTimer = setTimeout(tick, 2000)
    } catch {
      xlsxPollTimer = setTimeout(tick, 2500)   // 瞬时网络错误重试 (同 docx 模式)
    }
  }
  tick()
}
watch([fileStamp, previewKind], ([stamp, kind]) => {
  const fid = stamp == null ? null : Number(String(stamp).split(':')[0])
  stopXlsxPoll()
  xlsxSheets.value = []
  xlsxActive.value = 0
  if (kind === 'excel' && fid != null) startXlsxPoll(fid)
  else xlsxStatus.value = 'idle'
}, { immediate: true })
onBeforeUnmount(() => { stopXlsxPoll(); xlsxPollSeq++ })

/* ---- 批次⑩.66 (选型 A): ZIP 预览 — 全量条目 JSON + 面包屑下钻 ---- */
const zipStatus = ref('idle')
const zipEntries = ref([])     // [{path, dir, size}] 后端已排序
const zipMeta = ref(null)      // {total_files, total_dirs, total_size, truncated}
const zipPath = ref([])        // 当前层级路径段
const zipListRef = ref(null)
let zipPollTimer = null
let zipPollSeq = 0
const zipChildren = computed(() => {
  const prefix = zipPath.value.length ? zipPath.value.join('/') + '/' : ''
  const dirs = new Map()
  const files = []
  for (const e of zipEntries.value) {
    if (e.dir || !e.path.startsWith(prefix)) continue
    const rest = e.path.slice(prefix.length)
    if (!rest) continue
    const slash = rest.indexOf('/')
    if (slash === -1) files.push({ name: rest, size: e.size })
    else dirs.set(rest.slice(0, slash), (dirs.get(rest.slice(0, slash)) || 0) + 1)
  }
  return {
    dirs: [...dirs.entries()].map(([name, cnt]) => ({ name, cnt })).sort((a, b) => a.name.localeCompare(b.name, 'zh-CN')),
    files: files.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN')),
  }
})
function stopZipPoll() { if (zipPollTimer) { clearTimeout(zipPollTimer); zipPollTimer = null } }
// 批次⑩.66: 双击全屏 — 条目行/面包屑除外 (单击导航, 双击误触全屏)
function onZipDblClick(ev) {
  if (ev.target.closest('.rf-zip-item, .zc-seg')) return
  togglePptFull()
}
function startZipPoll(fid) {
  stopZipPoll()
  const seq = ++zipPollSeq
  zipStatus.value = 'loading'
  const tick = async () => {
    if (seq !== zipPollSeq) return
    try {
      const resp = await axios.get(`/api/v1/drive/files/${fid}/zip-list`)
      const st = resp.data?.status
      if (st === 'ready') {
        zipStatus.value = 'ready'
        zipEntries.value = resp.data.entries || []
        zipMeta.value = {
          total_files: resp.data.total_files || 0,
          total_dirs: resp.data.total_dirs || 0,
          total_size: resp.data.total_size || 0,
          truncated: !!resp.data.truncated,
        }
        zipPath.value = []
        return
      }
      if (st === 'error') { zipStatus.value = 'error'; return }
      zipPollTimer = setTimeout(tick, 2000)
    } catch {
      zipPollTimer = setTimeout(tick, 2500)   // 瞬时网络错误重试 (同 xlsx 模式)
    }
  }
  tick()
}
watch([fileStamp, previewKind], ([stamp, kind]) => {
  const fid = stamp == null ? null : Number(String(stamp).split(':')[0])
  stopZipPoll()
  zipEntries.value = []
  zipMeta.value = null
  zipPath.value = []
  if (kind === 'zip' && fid != null) startZipPoll(fid)
  else zipStatus.value = 'idle'
}, { immediate: true })
onBeforeUnmount(() => { stopZipPoll(); zipPollSeq++ })

/* ---- 批次⑩.67 (选型 A): CSV 预览 — 编码探测 JSON, 网格交互复用 xlsx 全屏/缩放 ---- */
const csvStatus = ref('idle')
const csvRows = ref([])        // 缓存全量 200 行 (含表头行)
const csvMeta = ref(null)      // {total_rows, truncated, encoding, delimiter, cols}
const csvGridRef = ref(null)
let csvPollTimer = null
let csvPollSeq = 0
const csvView = computed(() => {
  const rows = csvRows.value
  if (!rows.length) return { header: [], body: [] }
  return {
    header: rows[0],
    body: pptFull.value ? rows.slice(1) : rows.slice(1, 1 + XLSX_RAIL_ROWS),
  }
})
function stopCsvPoll() { if (csvPollTimer) { clearTimeout(csvPollTimer); csvPollTimer = null } }
function startCsvPoll(fid) {
  stopCsvPoll()
  const seq = ++csvPollSeq
  csvStatus.value = 'loading'
  const tick = async () => {
    if (seq !== csvPollSeq) return
    try {
      const resp = await axios.get(`/api/v1/drive/files/${fid}/csv-preview`, { params: { max_rows: 200 } })
      const st = resp.data?.status
      if (st === 'ready') {
        csvStatus.value = 'ready'
        csvRows.value = resp.data.rows || []
        csvMeta.value = {
          total_rows: resp.data.total_rows || 0,
          truncated: !!resp.data.truncated,
          encoding: resp.data.encoding || '',
          delimiter: resp.data.delimiter || ',',
          cols: resp.data.cols || 0,
        }
        return
      }
      if (st === 'error') { csvStatus.value = 'error'; return }
      csvPollTimer = setTimeout(tick, 2000)
    } catch {
      csvPollTimer = setTimeout(tick, 2500)   // 瞬时网络错误重试 (同 xlsx 模式)
    }
  }
  tick()
}
watch([fileStamp, previewKind], ([stamp, kind]) => {
  const fid = stamp == null ? null : Number(String(stamp).split(':')[0])
  stopCsvPoll()
  csvRows.value = []
  csvMeta.value = null
  if (kind === 'csv' && fid != null) startCsvPoll(fid)
  else csvStatus.value = 'idle'
}, { immediate: true })
onBeforeUnmount(() => { stopCsvPoll(); csvPollSeq++ })

const prevDisabled = computed(() => previewKind.value === 'ppt' ? pptPageClamped.value <= 1 : docxPageClamped.value <= 1)
const nextDisabled = computed(() => previewKind.value === 'ppt' ? pptPageClamped.value >= pptImgTotalSafe.value : docxPageClamped.value >= docxImgTotalSafe.value)
function prevAnyPage() { if (previewKind.value === 'ppt') prevPptPage(); else prevDocxPage() }
function nextAnyPage() { if (previewKind.value === 'ppt') nextPptPage(); else nextDocxPage() }

const docxThumbItems = computed(() => {
  const arr = []
  for (let i = 1; i <= docxImgTotalSafe.value; i++) {
    const url = docxBlobMap[i]
    if (url) arr.push({ i, url })
  }
  return arr
})

const docxStageRef = ref(null)
function toggleDocxFull() {
  const el = rfStageRef.value || docxStageRef.value
  if (!el) return
  if (document.fullscreenElement) document.exitFullscreen?.()
  else el.requestFullscreen?.()
}

// 批次⑩.19: 舞台宽随全屏自适应 (rail 态 304 / 全屏按视口等比适配, 比例取页图自然尺寸)
const pptStageRef = ref(null)
const rfStageRef = ref(null)
const pptFull = ref(false)
function onFsChange() {
  pptFull.value = !!document.fullscreenElement
  // 批次⑩.65/66: excel/zip 全屏 — 聚焦滚动容器让方向键可原生滚动; 退出全屏重置缩放
  if (previewKind.value === 'excel') {
    if (pptFull.value) nextTick(() => xlsxGridRef.value?.focus?.())
    else xlsxZoom.value = 100
  } else if (previewKind.value === 'zip' || previewKind.value === 'csv' || previewKind.value === 'text') {
    if (pptFull.value) nextTick(() => (zipListRef.value || csvGridRef.value || txtBodyRef.value)?.focus?.())
    else if (previewKind.value === 'csv') xlsxZoom.value = 100
  }
}
let wheelLock = 0
function onFsWheel(ev) {
  if (!pptFull.value || !document.fullscreenElement) return
  if (previewKind.value === 'excel' || previewKind.value === 'csv') {
    // 批次⑩.65/67: excel/csv 全屏 — 原生表格滚动 (横/纵); Ctrl+滚轮缩放
    if (ev.ctrlKey) { ev.preventDefault(); adjustXlsxZoom(ev.deltaY < 0 ? 10 : -10) }
    return
  }
  if (previewKind.value === 'zip' || previewKind.value === 'text') return   // 批次⑩.66/68: zip/文本 全屏走原生滚动
  ev.preventDefault()
  const now = Date.now()
  if (now - wheelLock < 450) return
  // 批次⑩.53: docx 分支 — 同一套滚轮翻页逻辑
  const isDocx = previewKind.value === 'docx' || previewKind.value === 'pdf'
  const page = isDocx ? docxPage : pptPage
  const total = isDocx ? docxImgTotalSafe.value : pptImgTotalSafe.value
  if (ev.deltaY > 0 && page.value < total) { wheelLock = now; page.value++ }
  else if (ev.deltaY < 0 && page.value > 1) { wheelLock = now; page.value-- }
}
function onFsKeydown(ev) {
  if (!pptFull.value) return
  if (previewKind.value === 'excel' || previewKind.value === 'csv') return   // 批次⑩.65/67: 方向键交给原生滚动
  if (previewKind.value === 'zip' || previewKind.value === 'text') return    // 批次⑩.66/68: 同上
  const isDocx = previewKind.value === 'docx' || previewKind.value === 'pdf'
  const page = isDocx ? docxPage : pptPage
  const total = isDocx ? docxImgTotalSafe.value : pptImgTotalSafe.value
  if (['ArrowRight', 'ArrowDown', 'PageDown', ' '].includes(ev.key)) { ev.preventDefault(); if (page.value < total) page.value++ }
  else if (['ArrowLeft', 'ArrowUp', 'PageUp'].includes(ev.key)) { ev.preventDefault(); if (page.value > 1) page.value-- }
}
onMounted(() => {
  document.addEventListener('fullscreenchange', onFsChange)
  document.addEventListener('keydown', onFsKeydown)
  document.addEventListener('wheel', onFsWheel, { passive: false })
  document.addEventListener('click', onDocClickCloseVol)
})
onBeforeUnmount(() => {
  document.removeEventListener('fullscreenchange', onFsChange)
  document.removeEventListener('keydown', onFsKeydown)
  document.removeEventListener('wheel', onFsWheel)
  document.removeEventListener('click', onDocClickCloseVol)
  if (document.fullscreenElement) document.exitFullscreen?.()
})
function togglePptFull() {
  const el = rfStageRef.value || pptStageRef.value
  if (!el) return
  if (document.fullscreenElement) {
    document.exitFullscreen?.().catch(() => {})
    return
  }
  // 手势资格丢失 (列表双击 nextTick 路径) 或全屏切换进行中再触发时会 reject — 静默, 用户再双击一次即可
  try {
    el.requestFullscreen?.()?.catch(() => {})
  } catch { /* 同上 */ }
}
// 批次⑩.68: 舞台双击全屏 — 除音频播放器外全类型; 翻页胶囊/缩放按钮等控件上不触发
function onStageDblClick(ev) {
  if (previewKind.value === 'audio') return
  if (ev.target.closest('.rf-pill, .rf-pill-docx, .rf-fs-btn, .rf-xlsx-zbtn, .rf-act')) return
  togglePptFull()
}
// 2026-09-13 移除死代码 pptSlideH (引用未定义的 stageW, 一旦被模板接线即抛 ReferenceError;
// 全屏页图尺寸现由纯 CSS contain 适配, 见 :fullscreen .rf-ppt-img 规则)

const inlineUrl = computed(() =>
  props.file ? `/api/v1/drive/files/${props.file.id}/download?disposition=inline` : '')

watch([fileStamp, previewKind], async () => {
  videoQuality.value = '720p'
  pendingVideoSeek.value = null
  loadStageBlob()
  loadTextPreview()
}, { immediate: true })
onBeforeUnmount(() => { clearStageUrl() })

/* ---- 版本 ---- */
const versions = ref([])
const versionsLoading = ref(false)
async function switchVersions() {
  tab.value = 'versions'
  if (!props.file || versions.value.length || versionsLoading.value) return
  versionsLoading.value = true
  try {
    versions.value = await listVersions(props.file.id)
  } catch (e) {
    ElMessage.error(e.message || '版本列表加载失败')
  } finally {
    versionsLoading.value = false
  }
}
async function restoreVersion(v) {
  try {
    await ElMessageBox.confirm(
      `将文件恢复到 v${v.version_number} (${fmtDT(v.created_at)})？当前 v${versionNumber.value} 会保留为历史版本。`,
      '恢复版本', { type: 'warning', confirmButtonText: '恢复', cancelButtonText: '取消' },
    )
    await restoreApi(props.file.id, v.id)
    ElMessage.success(`已恢复到 v${v.version_number}`)
    versions.value = []          // 强制重拉
    emit('refresh')
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '恢复失败')
  }
}
/* 旧版本无独立下载端点 (restore-only 设计), 版本行仅提供「恢复此版」+ 顶部对比 dialog */

/* ---- 格式化 ---- */
function fmtSize(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return n + ' B'
  const u = ['KB', 'MB', 'GB', 'TB']; let v = n / 1024, i = 0
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++ }
  return (v >= 100 ? Math.round(v) : v.toFixed(1)) + ' ' + u[i]
}
function fmtDT(x) {
  if (!x) return '—'
  const d = parseDbDate(x)
  if (!d) return String(x).slice(0, 16)
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

// 批次⑩.65/66: 供父视图 (DesktopDriveView) 在列表双击时触发全屏放映
defineExpose({ togglePptFull })
</script>

<style scoped src="./rail.css"></style>
