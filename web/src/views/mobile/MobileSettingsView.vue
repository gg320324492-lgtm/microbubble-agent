<template>
  <div class="mobile-settings-view">
    <PageHeader title="个人设置" />

    <main
      class="settings-main"
      :style="{ paddingBottom: 'calc(var(--tabbar-height, 56px) + var(--sab, 0px))' }"
    >
      <!-- 账号卡 -->
      <section class="identity-card">
        <div class="avatar-wrap">
          <MemberAvatar
            :member-id="userInfo?.id"
            :member-name="userInfo?.name"
            :size="72"
          />
          <button
            type="button"
            class="avatar-upload-btn"
            aria-label="更换头像"
            title="更换头像"
            @click="showAvatarSheet = true"
          >更换头像</button>
        </div>
        <div class="user-info">
          <div class="user-name">{{ userInfo?.name || '未登录' }}</div>
          <div class="user-role">
            <span class="role-tag" :class="`role-${roleTagClass}`">
              {{ roleLabel }}
            </span>
            <span v-if="userInfo?.email" class="user-email">{{ userInfo.email }}</span>
          </div>
        </div>
      </section>

      <!-- 设置项列表 -->
      <section class="settings-section">
        <button
          type="button"
          class="settings-item"
          @click="showProfileSheet = true"
        >
          <div class="item-info">
            <div class="item-title">编辑个人资料</div>
            <div class="item-desc">姓名、邮箱、电话、简介</div>
          </div>
          <span class="item-arrow">›</span>
        </button>

        <button
          type="button"
          class="settings-item"
          @click="showPasswordSheet = true"
        >
          <div class="item-info">
            <div class="item-title">修改密码</div>
            <div class="item-desc">定期更换密码更安全</div>
          </div>
          <span class="item-arrow">›</span>
        </button>

        <!-- 2026-08-31: 通知偏好 / 推送通知 两项按需求移除 (每日 digest 走后端固定 11:00 窗口) -->

        <button
          type="button"
          class="settings-item"
          @click="toggleTheme"
        >
          <div class="item-info">
            <div class="item-title">外观主题</div>
            <div class="item-desc">当前：{{ isDark ? '深色' : '浅色' }}</div>
          </div>
          <span class="item-arrow">›</span>
        </button>

        <!-- 2026-08-31: 思考模式选择器迁至对话页输入区 (MobileInputBar), 此处不再重复 -->
      </section>

      <!-- 只读信息 -->
      <section class="readonly-section">
        <header class="section-head">
          <h3>账号信息</h3>
        </header>
        <div class="readonly-list">
          <div class="readonly-item">
            <span class="readonly-label">研究方向</span>
            <span class="readonly-value">{{ userInfo?.research_area || '未填写' }}</span>
          </div>
          <div class="readonly-item">
            <span class="readonly-label">年级</span>
            <span class="readonly-value">{{ userInfo?.grade || '未填写' }}</span>
          </div>
          <div class="readonly-item">
            <span class="readonly-label">手机号</span>
            <span class="readonly-value">{{ userInfo?.phone || '未填写' }}</span>
          </div>
        </div>
      </section>

      <!-- 退出登录 -->
      <button
        type="button"
        class="logout-btn"
        @click="handleLogout"
      >退出登录</button>
    </main>

    <!-- 个人资料编辑 Sheet -->
    <MobileFormSheet
      v-model="showProfileSheet"
      title="编辑个人资料"
      :fields="profileFields"
      v-model:form="profileForm"
      submit-text="保存"
      :submitting="savingProfile"
      @submit="onSaveProfile"
    />

    <!-- 修改密码 Sheet -->
    <MobileFormSheet
      v-model="showPasswordSheet"
      title="修改密码"
      :fields="passwordFields"
      v-model:form="passwordForm"
      submit-text="修改密码"
      :submitting="savingPassword"
      @submit="onChangePassword"
    />

    <!-- 头像操作 Sheet -->
    <MobileActionSheet
      v-model="showAvatarSheet"
      title="更换头像"
      :actions="avatarActions"
      @select="onAvatarAction"
    />

    <input
      ref="avatarInputRef"
      type="file"
      accept="image/*"
      hidden
      aria-label="选择头像"
      title="选择头像"
      @change="handleAvatarChange"
    />
  </div>
</template>

<script setup>
/**
 * MobileSettingsView.vue — 移动端个人设置
 *
 * PR #8a: 用 PageHeader + 卡片列表 + MobileFormSheet/ActionSheet 组合
 * - 头像卡片（点击触发 ActionSheet 选择）
 * - 设置项列表（编辑资料 / 改密码 / 主题）
 * - 只读信息卡片
 * - 退出登录
 */

import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import axios from 'axios'
import { useUserStore } from '@/stores/user'
import { useThemeStore } from '@/stores/useThemeStore'
import PageHeader from '@/components/mobile/PageHeader.vue'
import MobileFormSheet from '@/components/mobile/MobileFormSheet.vue'
import MobileActionSheet from '@/components/mobile/MobileActionSheet.vue'
import MemberAvatar from '@/components/mobile/MemberAvatar.vue'

const router = useRouter()
const userStore = useUserStore()
const themeStore = useThemeStore()

const userInfo = computed(() => userStore.userInfo)

const showProfileSheet = ref(false)
const showPasswordSheet = ref(false)
const showAvatarSheet = ref(false)
const avatarInputRef = ref(null)

const savingProfile = ref(false)
const savingPassword = ref(false)

// 2026-09-05 角色扁平化: 展示年级身份称谓 (导师/博士/硕士/本科生...)
const roleLabel = computed(() => userStore.userRole)
const roleTagClass = computed(() => ({
  导师: 'advisor', 博士后: 'postdoc', 博士: 'phd', 硕士: 'master',
  本科生: 'undergrad', 校友: 'alumni',
}[roleLabel.value] || 'member'))
const isDark = computed(() => themeStore.isDark)

// 个人资料表单
const profileForm = reactive({
  name: userInfo.value?.name || '',
  email: userInfo.value?.email || '',
  phone: userInfo.value?.phone || '',
  bio: userInfo.value?.bio || '',
})

const profileFields = computed(() => [
  { key: 'name', label: '姓名', type: 'input', required: true, maxlength: 50 },
  { key: 'email', label: '邮箱', type: 'input', placeholder: 'example@lab.cn' },
  { key: 'phone', label: '电话', type: 'input', placeholder: '11 位手机号' },
  { key: 'bio', label: '个人简介', type: 'textarea', rows: 3, maxlength: 200 },
])

// 密码表单
const passwordForm = reactive({
  old_password: '',
  new_password: '',
  confirm_password: '',
})

const passwordFields = computed(() => [
  { key: 'old_password', label: '旧密码', type: 'input', required: true },
  {
    key: 'new_password',
    label: '新密码',
    type: 'input',
    required: true,
    rules: [(v) => (v && v.length >= 6) || '密码至少6位'],
  },
  {
    key: 'confirm_password',
    label: '确认密码',
    type: 'input',
    required: true,
    rules: [(v) => v === passwordForm.new_password || '两次密码不一致'],
  },
])

// 头像操作
const avatarActions = [
  { name: '拍照', icon: '📷', color: 'var(--color-primary)' },
  { name: '从相册选择', icon: '🖼️', color: '#67C23A' },
  { name: '恢复默认头像', icon: '🔄', color: '#909399' },
]

function onAvatarAction(action) {
  if (action.name === '拍照' || action.name === '从相册选择') {
    avatarInputRef.value?.click()
  } else if (action.name === '恢复默认头像') {
    updateAvatar(null)
  }
}

async function handleAvatarChange(e) {
  const f = e.target.files?.[0]
  if (!f) return
  if (f.size > 5 * 1024 * 1024) {
    ElMessage.warning('图片不能超过5MB')
    return
  }
  // 简化：直接上传不压缩（mobile/compressImage 桌面端已有）
  try {
    const fd = new FormData()
    fd.append('file', f, 'avatar.jpg')
    const uploadRes = await axios.post('/api/v1/upload', fd, {
      params: { prefix: 'avatars' },
    })
    await updateAvatar(uploadRes.data?.url)
  } catch (err) {
    ElMessage.error('上传失败：' + (err.response?.data?.detail || err.message))
  }
  e.target.value = ''
}

async function updateAvatar(url) {
  try {
    const payload = { avatar: url || '' }
    await axios.put('/api/v1/auth/profile', payload)
    const stored = JSON.parse(localStorage.getItem('user_info') || '{}')
    stored.avatar = url || ''
    localStorage.setItem('user_info', JSON.stringify(stored))
    userStore.loadFromStorage()
    ElMessage.success(url ? '头像已更新' : '已恢复默认头像')
  } catch (e) {
    ElMessage.error('更新失败')
  }
}

// 主题
function toggleTheme() {
  themeStore.toggle()
}

// 保存个人资料
async function onSaveProfile(form) {
  savingProfile.value = true
  try {
    await axios.put('/api/v1/auth/profile', form)
    // 同步 localStorage
    const stored = JSON.parse(localStorage.getItem('user_info') || '{}')
    Object.assign(stored, form)
    localStorage.setItem('user_info', JSON.stringify(stored))
    userStore.loadFromStorage()
    ElMessage.success('已保存')
    showProfileSheet.value = false
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '保存失败')
  } finally {
    savingProfile.value = false
  }
}

// 修改密码
async function onChangePassword(form) {
  savingPassword.value = true
  try {
    await axios.post('/api/v1/auth/change-password', {
      old_password: form.old_password,
      new_password: form.new_password,
    })
    ElMessage.success('密码已修改')
    passwordForm.old_password = ''
    passwordForm.new_password = ''
    passwordForm.confirm_password = ''
    showPasswordSheet.value = false
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '修改失败')
  } finally {
    savingPassword.value = false
  }
}

// 退出登录
function handleLogout() {
  userStore.logout()
  ElMessage.success('已退出')
  router.push('/login')
}

onMounted(() => {
  // 同步最新用户信息
  profileForm.name = userInfo.value?.name || ''
  profileForm.email = userInfo.value?.email || ''
  profileForm.phone = userInfo.value?.phone || ''
  profileForm.bio = userInfo.value?.bio || ''
})
</script>

<style scoped>
/* ==========================================================================
 * 移动端个人设置 v2（2026-12-23）—— 原生对齐「课题组网盘」工作台语言
 *
 * 旧皮肤是「液态毛玻璃」：紫色 --mg-* 令牌 + backdrop-filter + 渐变描边头像圈
 * + 药丸按钮 + 圆形图标块。本版全部移除，改为网盘结构：
 *   底 #f4f2ea / 卡 #fbf9f3 / 1px 描边 #e5e1d8 / 3px 圆角 / 无阴影 / 无模糊
 * 顶栏仍用 PageHeader（它是全站移动端唯一权威实现），此处只覆盖其玻璃配方。
 * ========================================================================== */

.mobile-settings-view {
  --set-paper: #f4f2ea;
  --set-card: #fbf9f3;
  --set-line: #e5e1d8;
  --set-line-soft: #ece9e0;
  --set-ink: #151e28;
  --set-ink-regular: #333d49;
  --set-ink-secondary: #4a5563;
  --set-primary: #0e766e;
  --set-primary-dark: #0b5d56;
  --set-primary-bg: rgba(14, 118, 110, 0.09);
  --set-primary-border: rgba(14, 118, 110, 0.35);
  /* 危险色用于 11–14px 正文文本（role-advisor / 退出登录），
     #c0562f 在纸面底上实测对比度 3.85 < 4.5（axe color-contrast 失败），
     故此处用更深的 #a8461f（实测 5.0+），不影响桌面端 --set-danger 的用法。 */
  --set-danger: #a8461f;
  --set-radius: 3px;

  /* ---- 作用域重映射：让 PageHeader 与内嵌组件同肤 ---- */
  --color-primary: var(--set-primary);
  --color-primary-dark: var(--set-primary-dark);
  --color-primary-bg: var(--set-primary-bg);
  --color-primary-border: var(--set-primary-border);
  --color-bg-page: var(--set-paper);
  --color-bg-card: var(--set-card);
  --color-border: var(--set-line);
  --color-border-light: var(--set-line-soft);
  --color-text-primary: var(--set-ink);
  --color-text-regular: var(--set-ink-regular);
  --color-text-secondary: var(--set-ink-secondary);
  --radius-sm: var(--set-radius);
  --radius-md: var(--set-radius);
  --radius-lg: var(--set-radius);

  min-height: 100vh;
  background: var(--set-paper);
  color: var(--set-ink);
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC',
    'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
}

[data-theme="dark"] .mobile-settings-view {
  --set-paper: #12191d;
  --set-card: #172126;
  --set-line: #263740;
  --set-line-soft: #1f2c33;
  --set-ink: #e2ecea;
  --set-ink-regular: #c3d1cf;
  --set-ink-secondary: #93a5a3;
  --set-primary: #35c2a4;
  --set-primary-dark: #4ad0b4;
  --set-primary-bg: rgba(53, 194, 164, 0.12);
  --set-primary-border: rgba(53, 194, 164, 0.4);
  --set-danger: #ff8a6b;
}

/* 顶栏：去掉玻璃与紫色，改纸张实底 + 发丝线 */
.mobile-settings-view :deep(.mobile-page-header) {
  background: var(--set-card);
  border-bottom: 1px solid var(--set-line);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}

.mobile-settings-view :deep(.header-title) {
  color: var(--set-ink);
  font-weight: 600;
}

.settings-main {
  padding: 12px 16px;
}

/* ── 账号卡 ────────────────────────────────── */
.identity-card {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 18px 16px;
  margin-bottom: 12px;
  background: var(--set-card);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
}

.avatar-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  flex: 0 0 auto;
}

.avatar-wrap :deep(.el-avatar) {
  padding: 0;
  border-radius: var(--set-radius);
  background: var(--set-primary-bg);
  color: var(--set-primary);
  box-shadow: none;
  font-weight: 600;
}

.avatar-wrap :deep(.el-avatar > img) {
  border-radius: var(--set-radius);
}

.avatar-upload-btn {
  min-height: 32px;
  padding: 0 10px;
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  background: transparent;
  color: var(--set-ink-regular);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.avatar-upload-btn:active {
  border-color: var(--set-primary-border);
  background: var(--set-primary-bg);
  color: var(--set-primary);
}

.user-info {
  flex: 1 1 auto;
  min-width: 0;
}

.user-name {
  font-size: 17px;
  font-weight: 600;
  color: var(--set-ink);
  line-height: 1.4;
  margin-bottom: 6px;
  word-break: break-all;
}

.user-role {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.role-tag {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border: 1px solid var(--set-primary-border);
  border-radius: var(--set-radius);
  background: var(--set-primary-bg);
  color: var(--set-primary);
  font-size: 11px;
}

/* 身份称谓配色（2026-09-05 角色扁平化）：导师=危险 / 博字辈=警示 / 本科=主色 */
.role-advisor {
  border-color: rgba(192, 86, 47, 0.4);
  background: rgba(192, 86, 47, 0.09);
  color: var(--set-danger);
}

.role-postdoc,
.role-phd {
  border-color: var(--set-line);
  background: transparent;
  color: var(--set-ink-secondary);
}

.role-undergrad {
  border-color: var(--set-primary-border);
  background: var(--set-primary-bg);
  color: var(--set-primary);
}

.user-email {
  font-size: 12px;
  color: var(--set-ink-secondary);
  word-break: break-all;
}

/* ── 设置项分组 ────────────────────────────── */
.settings-section {
  margin-bottom: 12px;
  background: var(--set-card);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  overflow: hidden;
}

.settings-item {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  min-height: 52px;
  padding: 12px 14px;
  background: transparent;
  border: none;
  border-bottom: 1px solid var(--set-line-soft);
  text-align: left;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 150ms ease;
}

.settings-item:last-child {
  border-bottom: none;
}

.settings-item:active {
  background: var(--set-primary-bg);
}

.item-info {
  flex: 1 1 auto;
  min-width: 0;
}

.item-title {
  font-size: 14px;
  font-weight: 500;
  color: var(--set-ink);
  line-height: 1.5;
}

.item-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--set-ink-secondary);
  line-height: 1.5;
}

.item-arrow {
  flex: 0 0 auto;
  font-size: 18px;
  line-height: 1;
  color: var(--set-ink-secondary);
}

/* ── 只读信息 ──────────────────────────────── */
.readonly-section {
  margin-bottom: 12px;
  background: var(--set-card);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  padding: 14px 16px 6px;
}

.section-head {
  padding-bottom: 10px;
  margin-bottom: 4px;
  border-bottom: 1px solid var(--set-line-soft);
}

.section-head h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--set-ink);
}

.readonly-list {
  display: flex;
  flex-direction: column;
}

.readonly-item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 0;
  border-bottom: 1px solid var(--set-line-soft);
  font-size: 13px;
}

.readonly-item:last-child {
  border-bottom: none;
}

.readonly-label {
  flex: 0 0 auto;
  color: var(--set-ink-secondary);
}

.readonly-value {
  flex: 1 1 auto;
  min-width: 0;
  text-align: right;
  color: var(--set-ink-regular);
  word-break: break-all;
}

/* ── 退出登录 ──────────────────────────────── */
.logout-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  min-height: 44px;
  margin-top: 4px;
  padding: 0 16px;
  background: transparent;
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  color: var(--set-danger);
  font-family: inherit;
  font-size: 14px;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 150ms ease, border-color 150ms ease;
}

.logout-btn:active {
  border-color: var(--set-danger);
  background: rgba(192, 86, 47, 0.08);
}
</style>
