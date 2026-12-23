<template>
  <div class="settings-workbench">
    <div class="sheet">
      <div class="cols">
        <!-- 左：账号卡 -->
        <aside class="identity">
          <div class="identity-card">
            <div class="avatar-wrap">
              <div class="avatar">
                <img v-if="previewAvatarUrl" :src="previewAvatarUrl" alt="头像" class="avatar-img">
                <span v-else>{{ (form.name || '未').charAt(0) }}</span>
              </div>
            </div>
            <div class="identity-name">{{ form.name || '未设置姓名' }}</div>
            <div class="identity-tags">
              <span class="tag tag-role">{{ roleLabel }}</span>
              <span v-if="form.grade" class="tag">{{ form.grade }}</span>
            </div>
            <dl class="meta-list">
              <div><dt>研究方向</dt><dd>{{ form.research_area || '未填写' }}</dd></div>
              <div><dt>邮箱</dt><dd>{{ form.email || '未填写' }}</dd></div>
              <div><dt>电话</dt><dd>{{ form.phone || '未填写' }}</dd></div>
            </dl>
            <label class="btn btn-subtle avatar-btn" for="settings-avatar-upload">更换头像</label>
            <input
              id="settings-avatar-upload"
              name="settings-avatar-upload"
              type="file"
              accept="image/*"
              aria-label="更换头像"
              title="更换头像"
              hidden
              @change="handleAvatarUpload"
            >
            <p class="avatar-hint">JPG / PNG，不超过 50MB</p>
          </div>
        </aside>

        <!-- 右：设置区 -->
        <main class="panels">
          <section class="panel">
            <header class="panel-head">
              <h2>个人资料</h2>
            </header>
            <div class="field-grid">
              <div class="field"><label>姓名</label><el-input v-model="form.name" name="form-name" placeholder="请输入姓名"></el-input></div>
              <div class="field"><label>邮箱</label><el-input v-model="form.email" name="form-email" placeholder="请输入邮箱"></el-input></div>
              <div class="field"><label>电话</label><el-input v-model="form.phone" name="form-phone" placeholder="请输入手机号"></el-input></div>
              <div class="field"><label>研究方向</label>
                <el-select v-model="form.research_area" name="form-research-area"
                           aria-label="研究方向"
                           placeholder="选择项目或输入自定义方向"
                           filterable allow-create default-first-option clearable>
                  <el-option v-for="p in projectOptions" :key="p" :label="p" :value="p"></el-option>
                </el-select>
              </div>
              <div class="field full"><label>个人简介</label><el-input v-model="form.bio" name="form-bio" type="textarea" :rows="3" placeholder="介绍一下自己"></el-input></div>
            </div>
            <div class="btn-row">
              <button type="button" class="btn btn-primary" :disabled="savingProfile" @click="saveProfile">
                {{ savingProfile ? '保存中…' : '保存资料' }}
              </button>
              <button type="button" class="btn btn-subtle" @click="resetProfile">重置</button>
            </div>
          </section>

          <section class="panel">
            <header class="panel-head">
              <h2>账号安全</h2>
            </header>
            <el-form
              ref="passwordFormRef"
              :model="passwordForm"
              :rules="passwordRules"
              label-position="top"
              class="settings-form"
              @keyup.enter="changePassword"
            >
              <div class="field-grid">
                <el-form-item prop="old_password">
                  <template #label><span class="f-label">旧密码</span></template>
                  <el-input v-model="passwordForm.old_password" name="passwordForm-old_password" type="password" show-password placeholder="请输入旧密码"></el-input>
                </el-form-item>
                <el-form-item prop="new_password">
                  <template #label><span class="f-label">新密码</span></template>
                  <el-input v-model="passwordForm.new_password" name="passwordForm-new_password" type="password" show-password placeholder="至少 6 位"></el-input>
                </el-form-item>
                <el-form-item prop="confirm_password">
                  <template #label><span class="f-label">确认新密码</span></template>
                  <el-input v-model="passwordForm.confirm_password" name="passwordForm-confirm_password" type="password" show-password placeholder="再次输入新密码"></el-input>
                </el-form-item>
              </div>
            </el-form>
            <div class="btn-row">
              <button type="button" class="btn btn-primary" :disabled="savingPassword" @click="changePassword">
                {{ savingPassword ? '修改中…' : '修改密码' }}
              </button>
            </div>

            <div class="recover">
              <div class="recover-info">
                <h3>
                  密码恢复码
                  <span class="st" :class="{ 'is-ok': recoveryHasCode }">
                    {{ recoveryHasCode ? '已生成' : '未生成' }}
                  </span>
                </h3>
                <p>
                  忘记密码时，在登录页输入「用户名 + 恢复码 + 新密码」即可自助重置，全程无需人工介入。
                  恢复码只在生成时显示一次，请立即保存；重置成功后即失效，需重新生成。
                </p>
              </div>
              <button type="button" class="btn btn-subtle" :disabled="generatingCode" @click="onGenerateRecoveryCode">
                {{ generatingCode ? '生成中…' : (recoveryHasCode ? '重新生成' : '生成恢复码') }}
              </button>
            </div>
          </section>
        </main>
      </div>
    </div>

    <!-- 密码恢复码对话框 — 明文仅显示一次 -->
    <el-dialog
      v-model="recoveryDialogVisible"
      title="这是你的密码恢复码"
      width="440px"
      :close-on-click-modal="false"
      class="recovery-dialog"
    >
      <div class="recovery-dialog-body">
        <p class="recovery-warn">
          恢复码只显示这一次。请立即复制或截图，保存到个人微信收藏等安全位置；
          关闭本窗口后将无法再次查看。
        </p>
        <div class="recovery-code-row">
          <code class="recovery-code">{{ recoveryCode }}</code>
          <el-button size="small" type="primary" plain @click="copyRecoveryCode">复制</el-button>
        </div>
        <p class="recovery-hint">
          使用方法：登录页点击「忘记密码？」→ 输入用户名 + 本恢复码 + 新密码，即可自助重置。
        </p>
      </div>
      <template #footer>
        <el-button type="primary" @click="recoveryDialogVisible = false">我已保存好</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'
import { useUserStore } from '@/stores/user'

const userStore = useUserStore()
const userInfo = computed(() => userStore.userInfo)

const roleLabel = computed(() => userStore.userRole)  // 2026-09-05 角色扁平化: 年级身份称谓

const savingProfile = ref(false)
const savingPassword = ref(false)
const passwordFormRef = ref(null)
const avatarChanged = ref(false)
const avatarObjectName = ref('')
const previewAvatarUrl = ref(userInfo.value?.avatar || '')

// 当 MainLayout.onMounted 的 GET /auth/me 异步返回时，同步所有表单字段
watch(() => userStore.userInfo, (newInfo) => {
  if (!newInfo) return
  if (newInfo.avatar) {
    previewAvatarUrl.value = newInfo.avatar
    form.avatar = newInfo.avatar
  }
  form.name = newInfo.name || ''
  form.email = newInfo.email || ''
  form.phone = newInfo.phone || ''
  form.bio = newInfo.bio || ''
  form.grade = newInfo.grade || ''
  form.research_area = newInfo.research_area || ''
})

const initForm = () => ({
  name: userInfo.value?.name || '',
  email: userInfo.value?.email || '',
  phone: userInfo.value?.phone || '',
  bio: userInfo.value?.bio || '',
  avatar: userInfo.value?.avatar || '',
  grade: userInfo.value?.grade || '',
  research_area: userInfo.value?.research_area || ''
})

const form = reactive(initForm())

// 2026-09-12: 研究方向下拉候选 = 课题组四大项目 (allow-create 保留自定义方向兼容旧自由文本)
const projectOptions = ref([])
async function fetchProjectOptions() {
  try {
    const res = await axios.get('/api/v1/projects')
    const items = res.data?.items || (Array.isArray(res.data) ? res.data : [])
    projectOptions.value = [...new Set(items.map((p) => p.name).filter(Boolean))]
  } catch (e) {
    console.warn('研究方向候选拉取失败:', e)  // 拉取失败降级为纯手输
  }
}

const passwordForm = reactive({
  old_password: '',
  new_password: '',
  confirm_password: ''
})

const validateConfirmPassword = (_rule, value, callback) => {
  if (value !== passwordForm.new_password) {
    callback(new Error('两次输入的新密码不一致'))
  } else {
    callback()
  }
}

const passwordRules = {
  old_password: [{ required: true, message: '请输入旧密码', trigger: 'blur' }],
  new_password: [
    { required: true, message: '请输入新密码', trigger: 'blur' },
    { min: 6, message: '密码至少6位', trigger: 'blur' }
  ],
  confirm_password: [
    { required: true, message: '请再次输入新密码', trigger: 'blur' },
    { validator: validateConfirmPassword, trigger: 'blur' }
  ]
}

// 上传前压缩大图片（手机端网络不稳定，小文件成功率更高）
const compressImage = (file, maxWidth = 1024, quality = 0.8) => {
  return new Promise((resolve, reject) => {
    const img = new Image()
    const url = URL.createObjectURL(file)
    img.onload = () => {
      URL.revokeObjectURL(url)
      let { width, height } = img
      if (width > maxWidth) {
        height = Math.round((maxWidth / width) * height)
        width = maxWidth
      }
      const canvas = document.createElement('canvas')
      canvas.width = width
      canvas.height = height
      const ctx = canvas.getContext('2d')
      ctx.drawImage(img, 0, 0, width, height)
      canvas.toBlob((blob) => {
        if (!blob) return reject(new Error('图片压缩失败'))
        const name = file.name.replace(/\.[^.]+$/, '') || 'avatar'
        resolve(new File([blob], `${name}.jpg`, { type: 'image/jpeg' }))
      }, 'image/jpeg', quality)
    }
    img.onerror = () => {
      URL.revokeObjectURL(url)
      reject(new Error('图片加载失败'))
    }
    img.src = url
  })
}

const handleAvatarUpload = async (e) => {
  const file = e.target.files[0]
  if (!file) return

  if (file.size > 50 * 1024 * 1024) {
    ElMessage.warning('图片大小不能超过 50MB')
    return
  }

  // 文件 >= 1MB 时先压缩再上传；HEIC 等不受支持的格式跳过压缩
  let uploadFile = file
  if (file.size >= 1024 * 1024) {
    try {
      uploadFile = await compressImage(file)
    } catch {
      // HEIC/WebP 等 Canvas 不支持的格式直接用原文件
    }
  }

  let objectName
  try {
    // 1. 上传文件到 MinIO
    const formData = new FormData()
    formData.append('file', uploadFile)
    formData.append('prefix', 'avatars')

    const res = await axios.post('/api/v1/upload', formData, {
      timeout: 60000
    })
    if (!res.data?.object_name) {
      ElMessage.error('上传返回数据异常')
      return
    }
    objectName = res.data.object_name

    // 2. 立即保存到后端（自动持久化）
    await axios.put('/api/v1/auth/profile', { avatar: objectName })
  } catch (err) {
    const detail = err.response?.data?.detail || err.message
    console.error('[头像上传失败]', { detail })
    ElMessage.error(`头像上传失败: ${detail}`)
    return
  }

  // 3. 获取完整 URL（容错：失败时用本地构建的兜底）
  let resolvedUrl
  try {
    const meRes = await axios.get('/api/v1/auth/me')
    resolvedUrl = meRes.data?.avatar
  } catch {
    // GET 失败不影响保存结果
  }
  resolvedUrl = resolvedUrl || `${window.location.origin}/minio/microbubble/${objectName}`

  // 4. 无论如何都更新 localStorage（防止刷新后回退）
  const stored = JSON.parse(localStorage.getItem('user_info') || '{}')
  stored.avatar = resolvedUrl
  localStorage.setItem('user_info', JSON.stringify(stored))

  // 5. 刷新 store
  userStore.loadFromStorage()

  // 6. 更新预览
  form.avatar = resolvedUrl
  previewAvatarUrl.value = resolvedUrl
  avatarObjectName.value = objectName
  avatarChanged.value = false

  ElMessage.success('头像已更新')
}

const saveProfile = async () => {
  savingProfile.value = true
  try {
    const payload = {
      name: form.name,
      email: form.email || undefined,
      phone: form.phone || undefined,
      bio: form.bio || undefined,
      research_area: form.research_area || ''  // 2026-09-12: 研究方向下拉 (空串=清空)
    }
    // 只在用户新上传头像时发送 object_name，避免覆盖已存储的 object_name
    if (avatarChanged.value) {
      payload.avatar = avatarObjectName.value || undefined
    }

    const res = await axios.put('/api/v1/auth/profile', payload)
    const updated = res.data

    // 更新 localStorage
    const stored = JSON.parse(localStorage.getItem('user_info') || '{}')
    Object.assign(stored, {
      name: updated.name,
      email: updated.email,
      phone: updated.phone,
      bio: updated.bio,
      avatar: updated.avatar,
      research_area: updated.research_area
    })
    localStorage.setItem('user_info', JSON.stringify(stored))

    // 刷新 userStore
    userStore.loadFromStorage()

    // 更新预览中的头像为后端解析后的完整 URL
    form.avatar = updated.avatar || form.avatar
    previewAvatarUrl.value = updated.avatar || previewAvatarUrl.value
    avatarChanged.value = false

    ElMessage.success('个人资料已保存')
  } catch (err) {
    const msg = err.response?.data?.detail || '保存失败'
    ElMessage.error(msg)
  } finally {
    savingProfile.value = false
  }
}

const resetProfile = () => {
  Object.assign(form, initForm())
  previewAvatarUrl.value = userInfo.value?.avatar || ''
}

const changePassword = async () => {
  if (!passwordFormRef.value) return
  try {
    await passwordFormRef.value.validate()
  } catch {
    return
  }

  savingPassword.value = true
  try {
    await axios.post('/api/v1/auth/change-password', {
      old_password: passwordForm.old_password,
      new_password: passwordForm.new_password
    })

    ElMessage.success('密码修改成功')
    passwordForm.old_password = ''
    passwordForm.new_password = ''
    passwordForm.confirm_password = ''
  } catch (err) {
    const msg = err.response?.data?.detail || '密码修改失败'
    ElMessage.error(msg)
  } finally {
    savingPassword.value = false
  }
}

// === 密码恢复码 (2026-09-02): 生成/轮换 + 一次性展示 ===
const recoveryHasCode = ref(false)
const recoveryGeneratedAt = ref('')
const generatingCode = ref(false)
const recoveryDialogVisible = ref(false)
const recoveryCode = ref('')

const fetchRecoveryStatus = async () => {
  try {
    const resp = await axios.get('/api/v1/auth/recovery-code/status')
    recoveryHasCode.value = resp.data.has_code
    recoveryGeneratedAt.value = resp.data.generated_at || ''
  } catch (err) {
    console.warn('[recovery] status fetch failed:', err)
  }
}

const copyRecoveryCode = async () => {
  try {
    await navigator.clipboard.writeText(recoveryCode.value)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('复制失败，请手动选中复制')
  }
}

const onGenerateRecoveryCode = async () => {
  if (recoveryHasCode.value) {
    try {
      await ElMessageBox.confirm(
        '重新生成会使旧恢复码立即失效。如果你的其他设备/记录里存的是旧码，将无法再用于重置。确定重新生成？',
        '重新生成恢复码',
        { confirmButtonText: '重新生成', cancelButtonText: '取消', type: 'warning', customClass: 'dossier-messagebox' }
      )
    } catch {
      return
    }
  }

  generatingCode.value = true
  try {
    const resp = await axios.post('/api/v1/auth/recovery-code')
    recoveryCode.value = resp.data.code
    recoveryDialogVisible.value = true
    recoveryHasCode.value = true
    recoveryGeneratedAt.value = new Date().toISOString()
  } catch (err) {
    const msg = err.response?.data?.error?.message || err.response?.data?.detail || '生成失败，请重试'
    ElMessage.error(msg)
  } finally {
    generatingCode.value = false
  }
}

onMounted(() => {
  fetchRecoveryStatus()
  fetchProjectOptions()
})
</script>

<style scoped>
/* ==========================================================================
 * 个人设置 v2（2026-12-23）—— 原生对齐「课题组网盘」工作台语言
 *
 * 旧皮肤是「研究档案 DOSSIER」：纸面底 + 硬投影 + 衬线标题 + § 编号 +
 * 全大写英文副标签 + 虚线标本圈 + 药丸按钮。本版全部删除，改为网盘结构：
 *   白卡 + 1px 描边 + 3px 圆角 + 无阴影；一个页面只有一层标题（由全局页眉承担，
 *   页内只留「个人资料 / 账号安全」两张面板）；字体统一无衬线；数字等宽。
 * 令牌取值直接对齐 DesktopDriveView 的 .drive-workbench：
 *   底 #f4f2ea / 卡 #fbf9f3 / 线 #e5e1d8 / 墨 #151e28 / 主色 #0e766e
 * ========================================================================== */

.settings-workbench {
  /* ---- 工作台令牌（原生定义，不依赖任何外部覆盖层） ---- */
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
  --set-danger: #c0562f;
  --set-radius: 3px;
  --set-mono: ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace;

  /* ---- 作用域重映射：让 Element Plus 与本页一次同肤 ---- */
  --color-primary: var(--set-primary);
  --color-primary-dark: var(--set-primary-dark);
  --color-primary-bg: var(--set-primary-bg);
  --color-primary-border: var(--set-primary-border);
  --el-color-primary: var(--set-primary);
  --color-bg-page: var(--set-paper);
  --color-bg-card: var(--set-card);
  --color-border: var(--set-line);
  --color-border-light: var(--set-line-soft);
  --color-border-base: var(--set-line);
  --color-text-primary: var(--set-ink);
  --color-text-regular: var(--set-ink-regular);
  --color-text-secondary: var(--set-ink-secondary);
  --color-primary-alpha-30: rgba(14, 118, 110, 0.3);
  --radius-sm: var(--set-radius);
  --radius-md: var(--set-radius);
  --radius-lg: var(--set-radius);

  min-height: 100%;
  background: var(--set-paper);
  color: var(--set-ink);
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC',
    'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
  font-size: 14px;
  line-height: 1.6;
}

/* 深色：同一套结构换墨盘 */
[data-theme="dark"] .settings-workbench {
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
  --color-primary-alpha-30: rgba(53, 194, 164, 0.35);
}

.sheet {
  max-width: 1080px;
  margin: 0 auto;
  padding: 28px clamp(16px, 3.2vw, 40px) 72px;
}

.cols {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}

/* ── 左：账号卡 ────────────────────────────── */
.identity {
  position: sticky;
  top: 20px;
}

.identity-card {
  background: var(--set-card);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  padding: 24px 20px 18px;
  text-align: center;
}

.avatar-wrap {
  display: flex;
  justify-content: center;
  margin-bottom: 14px;
}

.avatar {
  width: 84px;
  height: 84px;
  border-radius: var(--set-radius);
  background: var(--set-primary-bg);
  border: 1px solid var(--set-primary-border);
  color: var(--set-primary);
  font-size: 30px;
  font-weight: 600;
  display: grid;
  place-items: center;
  overflow: hidden;
}

.avatar-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.identity-name {
  font-size: 18px;
  font-weight: 600;
  color: var(--set-ink);
  line-height: 1.4;
  word-break: break-all;
}

.identity-tags {
  display: flex;
  justify-content: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.tag {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  font-size: 12px;
  color: var(--set-ink-secondary);
  background: transparent;
}

.tag-role {
  border-color: var(--set-primary-border);
  background: var(--set-primary-bg);
  color: var(--set-primary);
}

.meta-list {
  margin: 18px 0 0;
  padding-top: 12px;
  border-top: 1px solid var(--set-line-soft);
  text-align: left;
  font-size: 13px;
}

.meta-list > div {
  display: flex;
  gap: 10px;
  padding: 5px 0;
}

.meta-list dt {
  flex: 0 0 56px;
  color: var(--set-ink-secondary);
}

.meta-list dd {
  margin: 0;
  flex: 1 1 auto;
  min-width: 0;
  color: var(--set-ink-regular);
  word-break: break-all;
}

.avatar-btn {
  margin-top: 16px;
  width: 100%;
  justify-content: center;
}

.avatar-hint {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--set-ink-secondary);
}

/* ── 右：设置面板 ──────────────────────────── */
.panels {
  display: flex;
  flex-direction: column;
  gap: 20px;
  min-width: 0;
}

.panel {
  background: var(--set-card);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  padding: 22px 24px 24px;
}

.panel-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 14px;
  margin-bottom: 18px;
  border-bottom: 1px solid var(--set-line-soft);
}

.panel-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--set-ink);
  letter-spacing: 0.01em;
}

/* ── 表单 ──────────────────────────────────── */
.field-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
}

.field {
  min-width: 0;
}

.field.full {
  grid-column: 1 / -1;
}

.field > label {
  display: block;
  margin-bottom: 6px;
  font-size: 13px;
  color: var(--set-ink-secondary);
}

/* el-form-item 的标签：必填星号与文字同一行，避免星号独占一行 */
.f-label {
  display: inline;
  font-size: 13px;
  color: var(--set-ink-secondary);
}

.settings-form :deep(.el-form-item) {
  margin-bottom: 14px;
}

.settings-form :deep(.el-form-item__label) {
  padding: 0 0 6px;
  line-height: 1.4;
}

.settings-form :deep(.el-form-item__error) {
  padding-top: 3px;
  font-size: 12px;
  color: var(--set-danger);
}

.settings-form :deep(.el-input__wrapper),
.settings-form :deep(.el-select__wrapper) {
  border-radius: var(--set-radius);
  box-shadow: 0 0 0 1px var(--set-line) inset;
  background: var(--set-card);
}

.settings-form :deep(.el-input__wrapper.is-focus),
.settings-form :deep(.el-select__wrapper.is-focused) {
  box-shadow: 0 0 0 1px var(--set-primary) inset;
}

/* 非 el-form 包裹的输入（个人资料区） */
.field :deep(.el-input__wrapper),
.field :deep(.el-select__wrapper) {
  border-radius: var(--set-radius);
  box-shadow: 0 0 0 1px var(--set-line) inset;
  background: var(--set-card);
}

.field :deep(.el-input__wrapper.is-focus),
.field :deep(.el-select__wrapper.is-focused) {
  box-shadow: 0 0 0 1px var(--set-primary) inset;
}

.field :deep(.el-textarea__inner) {
  border-radius: var(--set-radius);
  box-shadow: 0 0 0 1px var(--set-line) inset;
  background: var(--set-card);
  font-family: inherit;
}

.field :deep(.el-textarea__inner:focus) {
  box-shadow: 0 0 0 1px var(--set-primary) inset;
}

/* ── 按钮 ──────────────────────────────────── */
.btn-row {
  display: flex;
  gap: 10px;
  margin-top: 18px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 34px;
  padding: 0 16px;
  border-radius: var(--set-radius);
  border: 1px solid transparent;
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  line-height: 1;
  cursor: pointer;
  transition: background-color 150ms ease, border-color 150ms ease, color 150ms ease;
}

.btn:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.btn-primary {
  background: var(--set-primary);
  border-color: var(--set-primary);
  color: var(--set-card);
}

.btn-primary:hover:not(:disabled) {
  background: var(--set-primary-dark);
  border-color: var(--set-primary-dark);
}

.btn-subtle {
  background: transparent;
  border-color: var(--set-line);
  color: var(--set-ink-regular);
}

.btn-subtle:hover:not(:disabled) {
  border-color: var(--set-primary-border);
  background: var(--set-primary-bg);
  color: var(--set-primary);
}

/* ── 恢复码区 ──────────────────────────────── */
.recover {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  margin-top: 22px;
  padding: 16px 18px;
  background: var(--set-paper);
  border: 1px solid var(--set-line-soft);
  border-radius: var(--set-radius);
}

.recover-info {
  min-width: 0;
}

.recover-info h3 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 6px;
  font-size: 14px;
  font-weight: 600;
  color: var(--set-ink);
}

.recover-info p {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.75;
  color: var(--set-ink-secondary);
}

.st {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  font-size: 11px;
  font-weight: 400;
  color: var(--set-ink-secondary);
}

.st.is-ok {
  border-color: var(--set-primary-border);
  background: var(--set-primary-bg);
  color: var(--set-primary);
}

/* ── 恢复码弹窗内容（弹窗根节点由 Element Plus 创建，样式见全局块） ── */
.recovery-dialog-body {
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--set-ink-regular);
}

.recovery-warn {
  margin: 0 0 14px;
  padding: 10px 12px;
  background: var(--set-primary-bg);
  border-left: 2px solid var(--set-primary);
  border-radius: var(--set-radius);
  color: var(--set-ink-regular);
}

.recovery-code-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

.recovery-code {
  flex: 1 1 auto;
  min-width: 0;
  padding: 10px 12px;
  background: var(--set-paper);
  border: 1px solid var(--set-line);
  border-radius: var(--set-radius);
  font-family: var(--set-mono);
  font-size: 15px;
  letter-spacing: 0.08em;
  color: var(--set-ink);
  word-break: break-all;
  user-select: all;
}

.recovery-hint {
  margin: 12px 0 0;
  font-size: 12.5px;
  color: var(--set-ink-secondary);
}

/* ── 响应式 ────────────────────────────────── */
@media (max-width: 900px) {
  .cols {
    grid-template-columns: minmax(0, 1fr);
  }

  .identity {
    position: static;
  }
}

@media (max-width: 620px) {
  .field-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .recover {
    flex-direction: column;
    align-items: stretch;
  }

  .panel {
    padding: 18px 16px 20px;
  }
}
</style>

<!-- 恢复码弹窗与确认框（teleport 到 body，scoped 够不到）—— 网盘工作台语言 -->
<style>
/* 工作台令牌：弹窗挂在 body 下，无法继承页面根节点，故在此原生重定义 */
.el-dialog.recovery-dialog,
.el-message-box.dossier-messagebox {
  --rw-paper: #f4f2ea;
  --rw-card: #fbf9f3;
  --rw-line: #e5e1d8;
  --rw-line-soft: #ece9e0;
  --rw-ink: #151e28;
  --rw-ink-regular: #333d49;
  --rw-ink-secondary: #4a5563;
  --rw-primary: #0e766e;
  --rw-primary-dark: #0b5d56;
  --rw-primary-bg: rgba(14, 118, 110, 0.09);
  --rw-primary-border: rgba(14, 118, 110, 0.35);
  --rw-danger: #c0562f;
  --rw-radius: 3px;
  --rw-mono: ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace;
  --el-color-primary: var(--rw-primary);
  --radius-sm: var(--rw-radius);
  --radius-md: var(--rw-radius);
  --radius-lg: var(--rw-radius);

  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC',
    'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
}

[data-theme="dark"] .el-dialog.recovery-dialog,
[data-theme="dark"] .el-message-box.dossier-messagebox {
  --rw-paper: #12191d;
  --rw-card: #172126;
  --rw-line: #263740;
  --rw-line-soft: #1f2c33;
  --rw-ink: #e2ecea;
  --rw-ink-regular: #c3d1cf;
  --rw-ink-secondary: #93a5a3;
  --rw-primary: #35c2a4;
  --rw-primary-dark: #4ad0b4;
  --rw-primary-bg: rgba(53, 194, 164, 0.12);
  --rw-primary-border: rgba(53, 194, 164, 0.4);
  --rw-danger: #ff8a6b;
}

/* ── 恢复码弹窗 ─────────────────────────────── */
.el-dialog.recovery-dialog {
  background: var(--rw-card);
  border: 1px solid var(--rw-line);
  border-radius: var(--rw-radius) !important;
  box-shadow: none;
  padding: 0;
}

.el-dialog.recovery-dialog .el-dialog__header {
  padding: 18px 20px 12px;
  margin: 0;
  border-bottom: 1px solid var(--rw-line-soft);
}

.el-dialog.recovery-dialog .el-dialog__title {
  font-size: 15px;
  font-weight: 600;
  color: var(--rw-ink);
}

.el-dialog.recovery-dialog .el-dialog__headerbtn {
  top: 14px;
  right: 14px;
}

.el-dialog.recovery-dialog .el-dialog__headerbtn .el-dialog__close {
  color: var(--rw-ink-secondary);
}

.el-dialog.recovery-dialog .el-dialog__headerbtn:hover .el-dialog__close {
  color: var(--rw-ink);
}

.el-dialog.recovery-dialog .el-dialog__body {
  padding: 16px 20px;
  color: var(--rw-ink-regular);
}

.el-dialog.recovery-dialog .el-dialog__footer {
  padding: 0 20px 18px;
}

.el-dialog.recovery-dialog .el-button {
  border-radius: var(--rw-radius);
  font-weight: 500;
}

.el-dialog.recovery-dialog .el-button--primary {
  background: var(--rw-primary);
  border-color: var(--rw-primary);
}

.el-dialog.recovery-dialog .el-button--primary:hover,
.el-dialog.recovery-dialog .el-button--primary:focus {
  background: var(--rw-primary-dark);
  border-color: var(--rw-primary-dark);
}

/* ── 重新生成确认框（customClass 由脚本给出，名称保持不变） ── */
.el-message-box.dossier-messagebox {
  background: var(--rw-card);
  border: 1px solid var(--rw-line);
  border-radius: var(--rw-radius) !important;
  box-shadow: none;
  padding: 0;
  width: 440px;
  max-width: calc(100vw - 32px);
}

.el-message-box.dossier-messagebox .el-message-box__header {
  padding: 18px 20px 10px;
}

.el-message-box.dossier-messagebox .el-message-box__title {
  font-size: 15px;
  font-weight: 600;
  color: var(--rw-ink);
}

.el-message-box.dossier-messagebox .el-message-box__headerbtn {
  top: 14px;
  right: 14px;
}

.el-message-box.dossier-messagebox .el-message-box__headerbtn .el-message-box__close {
  color: var(--rw-ink-secondary);
}

.el-message-box.dossier-messagebox .el-message-box__headerbtn:hover .el-message-box__close {
  color: var(--rw-ink);
}

.el-message-box.dossier-messagebox .el-message-box__content {
  padding: 0 20px 12px;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--rw-ink-regular);
}

.el-message-box.dossier-messagebox .el-message-box__status svg {
  color: var(--rw-danger);
}

.el-message-box.dossier-messagebox .el-message-box__btns {
  padding: 4px 20px 18px;
}

.el-message-box.dossier-messagebox .el-message-box__btns .el-button {
  border-radius: var(--rw-radius);
  font-weight: 500;
}

.el-overlay .el-message-box.dossier-messagebox .el-message-box__btns .el-button--primary {
  background: var(--rw-primary);
  border-color: var(--rw-primary);
  color: var(--rw-card);
}

.el-overlay .el-message-box.dossier-messagebox .el-message-box__btns .el-button--primary:hover,
.el-overlay .el-message-box.dossier-messagebox .el-message-box__btns .el-button--primary:focus {
  background: var(--rw-primary-dark);
  border-color: var(--rw-primary-dark);
  color: var(--rw-card);
}

.el-overlay .el-message-box.dossier-messagebox .el-message-box__btns .el-button:not(.el-button--primary) {
  background: transparent;
  border: 1px solid var(--rw-line);
  color: var(--rw-ink-regular);
}

.el-overlay .el-message-box.dossier-messagebox .el-message-box__btns .el-button:not(.el-button--primary):hover {
  border-color: var(--rw-primary-border);
  background: var(--rw-primary-bg);
  color: var(--rw-primary);
}

@media (max-width: 480px) {
  .el-dialog.recovery-dialog {
    width: calc(100vw - 32px) !important;
  }
}
</style>
