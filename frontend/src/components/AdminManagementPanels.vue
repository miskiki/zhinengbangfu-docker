<template>
  <!-- ==================== 1. 个人账号与安全（所有登录账号可见） ==================== -->
  <div v-if="section === 'account' && currentUser" class="stg-panel">
    <div class="stg-head">
      <div>
        <h2 class="stg-title">账号与安全</h2>
        <p class="stg-desc">查看当前登录身份、修改登录密码或管理本机登录状态。</p>
      </div>
    </div>

    <!-- 个人身份概览卡 -->
    <div class="stg-profile-hero">
      <div class="stg-profile-avatar" :class="{ admin: currentUser.role === 'admin' }">
        {{ (currentUser.display_name || currentUser.username || '用').slice(0, 1) }}
      </div>
      <div class="stg-profile-info">
        <div class="stg-profile-name-row">
          <h3>{{ currentUser.display_name }}</h3>
          <span class="role-badge" :class="currentUser.role === 'admin' ? 'is-admin' : 'is-user'">
            {{ currentUser.role === 'admin' ? '管理员' : '普通账号' }}
          </span>
          <span class="state-dot-pill ok">正常启用</span>
        </div>
        <div class="stg-profile-meta">
          <span>
            <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
              <rect x="3" y="5" width="18" height="14" rx="2" />
              <path d="m4 7 8 6 8-6" />
            </svg>
            {{ currentUser.username }}
          </span>
          <span v-if="currentUser.department">
            <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M3 21h18M5 21V7l8-4v18M19 21V11l-6-4" />
            </svg>
            {{ currentUser.department }}
          </span>
        </div>
      </div>
    </div>

    <!-- 修改登录密码卡 -->
    <section class="stg-card">
      <div class="stg-card-head">
        <div>
          <h3>修改登录密码</h3>
          <p>修改成功后，其他终端的旧登录会话将自动失效。</p>
        </div>
      </div>

      <form class="stg-pwd-form" @submit.prevent="submitPasswordChange">
        <div class="stg-field-row">
          <label class="stg-field">
            <span>当前密码</span>
            <input
              v-model="pwdForm.oldPassword"
              type="password"
              autocomplete="current-password"
              placeholder="请输入当前登录密码"
              required
            />
          </label>
        </div>

        <div class="stg-field-grid-2">
          <label class="stg-field">
            <span>新密码</span>
            <input
              v-model="pwdForm.newPassword"
              type="password"
              autocomplete="new-password"
              placeholder="至少 6 位字符"
              required
            />
          </label>
          <label class="stg-field">
            <span>确认新密码</span>
            <input
              v-model="pwdForm.confirmPassword"
              type="password"
              autocomplete="new-password"
              placeholder="请再次输入新密码"
              required
            />
          </label>
        </div>

        <div v-if="pwdForm.newPassword" class="stg-pwd-strength">
          <div class="stg-strength-bars">
            <span :class="{ on: pwdStrength >= 1, weak: pwdStrength === 1, mid: pwdStrength === 2, strong: pwdStrength >= 3 }"></span>
            <span :class="{ on: pwdStrength >= 2, mid: pwdStrength === 2, strong: pwdStrength >= 3 }"></span>
            <span :class="{ on: pwdStrength >= 3, strong: pwdStrength >= 3 }"></span>
          </div>
          <small>{{ pwdStrength <= 1 ? '密码强度：弱' : pwdStrength === 2 ? '密码强度：中' : '密码强度：强' }}</small>
        </div>

        <div v-if="pwdError" class="stg-inline-alert">{{ pwdError }}</div>

        <div class="stg-card-foot">
          <span class="stg-foot-hint">建议使用字母、数字及符号组合</span>
          <button type="submit" class="primary-btn" :disabled="pwdSaving">
            {{ pwdSaving ? '正在保存…' : '更新登录密码' }}
          </button>
        </div>
      </form>
    </section>

    <!-- 退出登录卡 -->
    <section class="stg-card stg-card-row">
      <div>
        <h3>当前登录会话</h3>
        <p>您的历史对话与家庭匹配档案仅归属当前账号独立可见，退出后本地令牌将立即清除。</p>
      </div>
      <button type="button" class="stg-danger-outline-btn" @click="emit('logout')">
        退出登录
      </button>
    </section>
  </div>

  <!-- ==================== 2. 账号与权限管理（仅管理员可见） ==================== -->
  <div v-else-if="section === 'users'" class="stg-panel">
    <div class="stg-head">
      <div>
        <h2 class="stg-title">账号与权限</h2>
        <p class="stg-desc">统一管理平台账号、角色分级与启用状态，各账号对话数据严格隔离。</p>
      </div>
      <button type="button" class="primary-btn" @click="showCreateUser = !showCreateUser">
        {{ showCreateUser ? '收起表单' : '＋ 新建账号' }}
      </button>
    </div>

    <!-- 指标概览条 -->
    <div class="stg-kpi-grid">
      <div class="stg-kpi-card">
        <span>全部账号</span>
        <strong>{{ users.length }}</strong>
      </div>
      <div class="stg-kpi-card accent-green">
        <span>管理员</span>
        <strong>{{ users.filter(u => u.role === 'admin').length }}</strong>
      </div>
      <div class="stg-kpi-card">
        <span>普通账号</span>
        <strong>{{ users.filter(u => u.role === 'user').length }}</strong>
      </div>
      <div class="stg-kpi-card accent-warn">
        <span>已停用</span>
        <strong>{{ users.filter(u => !u.is_active).length }}</strong>
      </div>
    </div>

    <!-- 新建账号卡片 -->
    <form v-if="showCreateUser" class="stg-subcard" @submit.prevent="handleCreateUser">
      <div class="stg-subcard-head">
        <strong>新建系统账号</strong>
        <button type="button" class="stg-link-muted" @click="showCreateUser = false">取消</button>
      </div>
      <div class="stg-form-grid-3">
        <label class="stg-field">
          <span>账号（邮箱） *</span>
          <input v-model.trim="newUser.username" type="email" placeholder="name@example.com" required />
        </label>
        <label class="stg-field">
          <span>姓名 *</span>
          <input v-model.trim="newUser.display_name" type="text" placeholder="例如：李科长" required />
        </label>
        <label class="stg-field">
          <span>所属部门</span>
          <input v-model.trim="newUser.department" type="text" placeholder="选填" />
        </label>
        <label class="stg-field">
          <span>角色权限</span>
          <select v-model="newUser.role">
            <option value="user">普通账号（仅业务使用）</option>
            <option value="admin">管理员（全部管理权限）</option>
          </select>
        </label>
        <label class="stg-field">
          <span>初始密码 *</span>
          <input v-model="newUser.password" type="password" placeholder="至少 6 位" required />
        </label>
      </div>
      <div class="stg-subcard-foot">
        <button type="button" class="ghost-btn" @click="showCreateUser = false">取消</button>
        <button type="submit" class="primary-btn" :disabled="busy">确认创建</button>
      </div>
    </form>

    <!-- 重置密码卡片 -->
    <div v-if="resetTarget" class="stg-subcard stg-subcard-highlight">
      <div class="stg-subcard-head">
        <strong>重置密码 · {{ resetTarget.display_name }}（{{ resetTarget.username }}）</strong>
        <button type="button" class="stg-link-muted" @click="resetTarget = null; resetPasswordVal = ''">取消</button>
      </div>
      <div class="stg-inline-form">
        <input
          v-model="resetPasswordVal"
          type="password"
          placeholder="输入新密码（至少 6 位），重置后该账号已登录会话将自动下线"
        />
        <button
          type="button"
          class="primary-btn"
          :disabled="busy || resetPasswordVal.length < 6"
          @click="confirmResetPassword"
        >
          确认重置
        </button>
      </div>
    </div>

    <!-- 搜索与角色筛选栏 -->
    <div class="stg-toolbar">
      <label class="stg-search-box">
        <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="11" cy="11" r="7" />
          <path d="m20 20-3.5-3.5" />
        </svg>
        <input v-model.trim="userQuery" type="text" placeholder="搜索姓名、邮箱或部门…" />
      </label>
      <div class="stg-seg-filter">
        <button type="button" :class="{ active: userRoleFilter === 'all' }" @click="userRoleFilter = 'all'">全部</button>
        <button type="button" :class="{ active: userRoleFilter === 'admin' }" @click="userRoleFilter = 'admin'">管理员</button>
        <button type="button" :class="{ active: userRoleFilter === 'user' }" @click="userRoleFilter = 'user'">普通账号</button>
      </div>
    </div>

    <!-- 账号卡片列表 -->
    <div class="stg-user-list">
      <div v-for="u in filteredUsers" :key="u.user_id" class="stg-user-row" :class="{ inactive: !u.is_active }">
        <div class="stg-user-main">
          <span class="stg-row-avatar" :class="{ admin: u.role === 'admin' }">
            {{ (u.display_name || u.username || '用').slice(0, 1) }}
          </span>
          <div class="stg-user-copy">
            <div class="stg-user-title-line">
              <strong>{{ u.display_name }}</strong>
              <span class="role-badge" :class="u.role === 'admin' ? 'is-admin' : 'is-user'">
                {{ u.role === 'admin' ? '管理员' : '普通账号' }}
              </span>
              <span class="state-dot-pill" :class="u.is_active ? 'ok' : 'off'">
                {{ u.is_active ? '启用中' : '已停用' }}
              </span>
              <span v-if="u.user_id === currentUserId" class="stg-self-tag">当前登录</span>
            </div>
            <div class="stg-user-sub-line">
              <span>{{ u.username }}</span>
              <span v-if="u.department">· {{ u.department }}</span>
              <span>· 私有会话 {{ u.conversation_count }} 条</span>
              <span>· 最近登录 {{ formatTime(u.last_login_at) }}</span>
            </div>
          </div>
        </div>

        <div class="stg-row-actions">
          <button
            type="button"
            class="mini-btn"
            :disabled="busy || u.user_id === currentUserId"
            @click="toggleRole(u)"
          >
            {{ u.role === 'admin' ? '设为普通' : '设为管理员' }}
          </button>
          <button
            type="button"
            class="mini-btn"
            :disabled="busy || u.user_id === currentUserId"
            @click="toggleActive(u)"
          >
            {{ u.is_active ? '停用' : '启用' }}
          </button>
          <button
            type="button"
            class="mini-btn"
            :disabled="busy"
            @click="resetTarget = u; resetPasswordVal = ''"
          >
            重置密码
          </button>
          <button
            type="button"
            class="mini-btn danger"
            :disabled="busy || u.user_id === currentUserId"
            @click="deleteUser(u)"
          >
            删除
          </button>
        </div>
      </div>

      <div v-if="filteredUsers.length === 0" class="stg-empty">
        未找到符合条件的账号记录
      </div>
    </div>
  </div>

  <!-- ==================== 3. 外部接口凭证管理（仅管理员可见） ==================== -->
  <div v-else-if="section === 'api-clients'" class="stg-panel">
    <div class="stg-head">
      <div>
        <h2 class="stg-title">外部接口凭证</h2>
        <p class="stg-desc">管理局域网内部子系统调用批量匹配接口所需的 API Key 与 HMAC-SHA256 签名密钥。</p>
      </div>
      <button type="button" class="primary-btn" @click="showCreateClient = !showCreateClient">
        {{ showCreateClient ? '收起表单' : '＋ 新建凭证' }}
      </button>
    </div>

    <!-- 新建或轮换后一次性展示完整密钥 -->
    <div v-if="revealedSecret" class="secret-reveal-box">
      <div class="secret-reveal-head">
        <strong>请立即保存新生成的接口密钥（关闭后不再显示明文 Secret）</strong>
        <button type="button" class="mini-btn" @click="revealedSecret = null">我已保存</button>
      </div>
      <div class="secret-reveal-grid">
        <div>
          <span>API Key</span>
          <code>{{ revealedSecret.api_key }}</code>
          <button type="button" class="mini-btn" @click="copyText(revealedSecret.api_key, 'API Key')">复制</button>
        </div>
        <div>
          <span>API Secret</span>
          <code>{{ revealedSecret.api_secret }}</code>
          <button type="button" class="mini-btn" @click="copyText(revealedSecret.api_secret, 'API Secret')">复制</button>
        </div>
      </div>
    </div>

    <!-- 新建凭证表单 -->
    <form v-if="showCreateClient" class="stg-subcard" @submit.prevent="handleCreateClient">
      <div class="stg-subcard-head">
        <strong>新建外部子系统凭证</strong>
        <button type="button" class="stg-link-muted" @click="showCreateClient = false">取消</button>
      </div>
      <div class="stg-inline-form">
        <input v-model.trim="newClientName" type="text" placeholder="接入系统名称，例如：市县帮扶业务系统" required />
        <button type="submit" class="primary-btn" :disabled="busy || !newClientName">生成凭证</button>
      </div>
    </form>

    <!-- 凭证卡片列表 -->
    <div class="client-card-list">
      <div v-for="c in apiClients" :key="c.client_id" class="client-card" :class="{ inactive: !c.is_active }">
        <div class="client-card-top">
          <div class="client-title-wrap">
            <strong>{{ c.name }}</strong>
            <span class="state-dot-pill" :class="c.is_active ? 'ok' : 'off'">{{ c.is_active ? '已启用' : '已停用' }}</span>
          </div>
          <div class="stg-row-actions">
            <button type="button" class="mini-btn" :disabled="busy" @click="rotateClient(c)">轮换密钥</button>
            <button type="button" class="mini-btn" :disabled="busy" @click="toggleClientActive(c)">
              {{ c.is_active ? '停用' : '启用' }}
            </button>
            <button type="button" class="mini-btn danger" :disabled="busy" @click="deleteClient(c)">删除</button>
          </div>
        </div>

        <div class="client-cred-grid">
          <div class="client-cred-cell">
            <span class="client-cred-label">API Key</span>
            <div class="client-cred-val">
              <code>{{ c.api_key }}</code>
              <button type="button" class="stg-copy-btn" @click="copyText(c.api_key, 'API Key')">复制</button>
            </div>
          </div>
          <div class="client-cred-cell">
            <span class="client-cred-label">API Secret</span>
            <div class="client-cred-val">
              <code>{{ c.api_secret_masked }}</code>
            </div>
          </div>
        </div>

        <div class="client-card-foot">
          <div class="client-scopes">
            <span v-for="sc in (c.scopes || [])" :key="sc" class="stg-scope-chip">
              {{ scopeLabel(sc) }}
            </span>
          </div>
          <span class="client-last-used">最近调用：{{ formatTime(c.last_used_at) }}</span>
        </div>
      </div>
    </div>

    <details class="hmac-spec-details">
      <summary>查看局域网 HMAC-SHA256 签名接入规范</summary>
      <div class="hmac-spec-body">
        <p>请求头携带：<code>X-API-Key</code>、<code>X-Timestamp</code>（秒级时间戳，±300s 有效）、<code>X-Nonce</code>（一次性随机串）、<code>X-Signature</code>。</p>
        <p>签名原文：<code>METHOD + "\n" + PATH_WITH_QUERY + "\n" + TIMESTAMP + "\n" + NONCE + "\n" + SHA256_HEX(BODY)</code>，以 <code>HMAC-SHA256(api_secret, 原文)</code> 计算小写十六进制摘要。</p>
      </div>
    </details>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { api, type AuthUserProfile } from '../api/client'

const props = defineProps<{
  section: 'account' | 'users' | 'api-clients'
  currentUser: AuthUserProfile | null
}>()

const emit = defineEmits<{
  (e: 'toast', message: string): void
  (e: 'logout'): void
}>()

const currentUserId = computed(() => props.currentUser?.user_id || '')

// 个人改密状态
const pwdSaving = ref(false)
const pwdError = ref('')
const pwdForm = reactive({
  oldPassword: '',
  newPassword: '',
  confirmPassword: '',
})
const pwdStrength = computed(() => {
  const p = pwdForm.newPassword
  if (!p) return 0
  let s = 0
  if (p.length >= 6) s += 1
  if (/[a-zA-Z]/.test(p) && /\d/.test(p)) s += 1
  if (p.length >= 10 || /[^a-zA-Z0-9]/.test(p)) s += 1
  return s
})

async function submitPasswordChange() {
  pwdError.value = ''
  if (pwdForm.newPassword.length < 6) {
    pwdError.value = '新密码长度至少 6 位。'
    return
  }
  if (pwdForm.newPassword !== pwdForm.confirmPassword) {
    pwdError.value = '两次输入的新密码不一致。'
    return
  }
  pwdSaving.value = true
  try {
    const res = await api.authChangePassword(pwdForm.oldPassword, pwdForm.newPassword)
    pwdForm.oldPassword = ''
    pwdForm.newPassword = ''
    pwdForm.confirmPassword = ''
    emit('toast', res.message || '登录密码已更新')
  } catch (err: any) {
    pwdError.value = err?.message || '修改密码失败，请核对当前密码。'
  } finally {
    pwdSaving.value = false
  }
}

// 管理员数据状态
const busy = ref(false)
const users = ref<any[]>([])
const userQuery = ref('')
const userRoleFilter = ref<'all' | 'admin' | 'user'>('all')
const apiClients = ref<any[]>([])

const filteredUsers = computed(() => {
  const q = userQuery.value.toLowerCase()
  return users.value.filter((u) => {
    if (userRoleFilter.value !== 'all' && u.role !== userRoleFilter.value) return false
    if (!q) return true
    return [u.display_name, u.username, u.department].some((v) => String(v || '').toLowerCase().includes(q))
  })
})

const showCreateUser = ref(false)
const newUser = reactive({
  username: '',
  display_name: '',
  department: '',
  role: 'user' as 'user' | 'admin',
  password: '',
})
const resetTarget = ref<any | null>(null)
const resetPasswordVal = ref('')

const showCreateClient = ref(false)
const newClientName = ref('')
const revealedSecret = ref<{ api_key: string; api_secret: string } | null>(null)

function scopeLabel(scope: string) {
  if (scope === 'batch:recommend') return '批量匹配接口'
  if (scope === 'policy:read') return '政策详情只读'
  return scope
}

function formatTime(iso?: string | null) {
  if (!iso) return '从未'
  try {
    const d = new Date(iso)
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  } catch {
    return iso
  }
}

async function copyText(val: string, label: string) {
  try {
    await navigator.clipboard.writeText(val)
    emit('toast', `已复制 ${label}`)
  } catch {
    emit('toast', `复制失败，请手动选中复制 ${label}`)
  }
}

async function loadSection() {
  if (props.section === 'account') return
  try {
    if (props.section === 'users') {
      const res = await api.adminListUsers()
      users.value = res.items || []
    } else if (props.section === 'api-clients') {
      const res = await api.adminListApiClients()
      apiClients.value = res.items || []
    }
  } catch (err: any) {
    emit('toast', err?.message || '加载管理数据失败')
  }
}

async function handleCreateUser() {
  busy.value = true
  try {
    await api.adminCreateUser({ ...newUser })
    emit('toast', `账号「${newUser.username}」创建成功`)
    newUser.username = ''
    newUser.display_name = ''
    newUser.department = ''
    newUser.role = 'user'
    newUser.password = ''
    showCreateUser.value = false
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '创建账号失败')
  } finally {
    busy.value = false
  }
}

async function toggleRole(u: any) {
  const nextRole = u.role === 'admin' ? 'user' : 'admin'
  busy.value = true
  try {
    await api.adminUpdateUser(u.user_id, { role: nextRole })
    emit('toast', `已将「${u.display_name}」调整为${nextRole === 'admin' ? '管理员' : '普通账号'}`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '调整角色失败')
  } finally {
    busy.value = false
  }
}

async function toggleActive(u: any) {
  const next = !u.is_active
  busy.value = true
  try {
    await api.adminUpdateUser(u.user_id, { is_active: next })
    emit('toast', next ? `已启用账号「${u.username}」` : `已停用账号「${u.username}」并强制下线`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '切换账号状态失败')
  } finally {
    busy.value = false
  }
}

async function confirmResetPassword() {
  if (!resetTarget.value || resetPasswordVal.value.length < 6) return
  busy.value = true
  try {
    await api.adminUpdateUser(resetTarget.value.user_id, { new_password: resetPasswordVal.value })
    emit('toast', `已重置「${resetTarget.value.username}」的登录密码`)
    resetTarget.value = null
    resetPasswordVal.value = ''
  } catch (err: any) {
    emit('toast', err?.message || '重置密码失败')
  } finally {
    busy.value = false
  }
}

async function deleteUser(u: any) {
  if (!window.confirm(`确认删除账号「${u.display_name}（${u.username}）」？该账号名下的私有会话也将一并清理。`)) {
    return
  }
  busy.value = true
  try {
    await api.adminDeleteUser(u.user_id)
    emit('toast', `已删除账号「${u.username}」`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '删除账号失败')
  } finally {
    busy.value = false
  }
}

async function handleCreateClient() {
  busy.value = true
  try {
    const res = await api.adminCreateApiClient({ name: newClientName.value })
    revealedSecret.value = { api_key: res.client.api_key, api_secret: res.client.api_secret }
    newClientName.value = ''
    showCreateClient.value = false
    emit('toast', '外部接入凭证已生成，请及时保存 API Secret')
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '创建凭证失败')
  } finally {
    busy.value = false
  }
}

async function rotateClient(c: any) {
  if (!window.confirm(`确认轮换「${c.name}」的 API Secret？轮换后旧密钥将立即失效。`)) {
    return
  }
  busy.value = true
  try {
    const res = await api.adminRotateApiClient(c.client_id)
    revealedSecret.value = { api_key: res.client.api_key, api_secret: res.client.api_secret }
    emit('toast', `已轮换「${c.name}」的 API Secret`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '轮换密钥失败')
  } finally {
    busy.value = false
  }
}

async function toggleClientActive(c: any) {
  busy.value = true
  try {
    await api.adminUpdateApiClient(c.client_id, { is_active: !c.is_active })
    emit('toast', !c.is_active ? `已启用「${c.name}」凭证` : `已停用「${c.name}」凭证`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '操作失败')
  } finally {
    busy.value = false
  }
}

async function deleteClient(c: any) {
  if (!window.confirm(`确认删除外部接口凭证「${c.name}」？`)) return
  busy.value = true
  try {
    await api.adminDeleteApiClient(c.client_id)
    emit('toast', `已删除凭证「${c.name}」`)
    await loadSection()
  } catch (err: any) {
    emit('toast', err?.message || '删除凭证失败')
  } finally {
    busy.value = false
  }
}

watch(() => props.section, () => {
  pwdError.value = ''
  void loadSection()
})

onMounted(() => {
  void loadSection()
})
</script>
