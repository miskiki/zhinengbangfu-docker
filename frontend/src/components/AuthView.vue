<template>
  <div class="auth-shell">
    <!-- 左侧：精简图形化品牌视觉区 -->
    <section class="auth-hero" aria-label="知策品牌视觉">
      <div class="auth-hero-pattern" aria-hidden="true"></div>
      <div class="auth-hero-inner auth-hero-centered">
        <div class="auth-brand-row">
          <span class="auth-brand-seal">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 6.4c-1.9-1.4-4.2-2-7-1.7v12.6c2.8-.3 5.1.3 7 1.7 1.9-1.4 4.2-2 7-1.7V4.7c-2.8-.3-5.1.3-7 1.7Z" />
              <path d="M12 6.4v12.6" />
              <path d="M8.3 8.9h2.2M8.3 11.7h2.2M13.5 8.9h2.2M13.5 11.7h2.2" />
            </svg>
          </span>
          <div class="auth-brand-copy">
            <strong>知策</strong>
            <span>江西省智能帮扶系统</span>
          </div>
        </div>

        <!-- 定制矢量主题插画：一户一策 · 精准连接 · 安全守护 -->
        <div class="auth-artwork" aria-hidden="true">
          <svg viewBox="0 0 360 270" fill="none" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <radialGradient id="authGlow" cx="50%" cy="50%" r="50%">
                <stop offset="0%" stop-color="#88c4a6" stop-opacity="0.26" />
                <stop offset="65%" stop-color="#4e8c70" stop-opacity="0.12" />
                <stop offset="100%" stop-color="#173a2b" stop-opacity="0" />
              </radialGradient>
              <linearGradient id="shieldFill" x1="180" y1="74" x2="180" y2="196" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#ffffff" stop-opacity="0.20" />
                <stop offset="100%" stop-color="#eaf3ee" stop-opacity="0.06" />
              </linearGradient>
            </defs>

            <!-- 柔光与同心轨道 -->
            <circle cx="180" cy="135" r="122" fill="url(#authGlow)" />
            <circle cx="180" cy="135" r="106" stroke="rgba(234,243,238,0.16)" stroke-dasharray="4 6" />
            <circle cx="180" cy="135" r="76" stroke="rgba(234,243,238,0.24)" />

            <!-- 连接弧线 -->
            <path d="M74 96 C116 96 126 122 146 128" stroke="rgba(234,243,238,0.34)" stroke-width="1.3" />
            <path d="M286 96 C244 96 234 122 214 128" stroke="rgba(234,243,238,0.34)" stroke-width="1.3" />
            <path d="M90 190 C124 186 138 166 154 156" stroke="rgba(234,243,238,0.34)" stroke-width="1.3" />
            <path d="M270 190 C236 186 222 166 206 156" stroke="rgba(234,243,238,0.34)" stroke-width="1.3" />

            <!-- 中心盾徽（政策匹配 + 隐私守护） -->
            <path
              d="M180 74 L224 91 V134 C224 164 205 186 180 196 C155 186 136 164 136 134 V91 L180 74 Z"
              fill="url(#shieldFill)"
              stroke="rgba(234,243,238,0.58)"
              stroke-width="1.6"
            />
            <!-- 盾内翻开的策卷与核验勾 -->
            <path
              d="M180 112 C173 107 164 105 154 106 V149 C164 148 173 150 180 155 C187 150 196 148 206 149 V106 C196 105 187 107 180 112 Z"
              stroke="#ffffff"
              stroke-width="1.8"
              stroke-linejoin="round"
            />
            <path d="M180 112 V155" stroke="#ffffff" stroke-width="1.5" />
            <path d="M161 122 H173 M161 132 H173 M187 122 H199 M187 132 H199" stroke="#a7dec1" stroke-width="1.5" stroke-linecap="round" />

            <!-- 四角悬浮功能节点 -->
            <g>
              <rect x="34" y="76" width="44" height="40" rx="11" fill="rgba(255,255,255,0.1)" stroke="rgba(255,255,255,0.24)" />
              <path d="M49 97 L56 90 L63 97 M51 96 V103 H61 V96" stroke="#eaf3ee" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
            </g>
            <g>
              <rect x="282" y="76" width="44" height="40" rx="11" fill="rgba(255,255,255,0.1)" stroke="rgba(255,255,255,0.24)" />
              <path d="M297 96 L302 101 L312 91" stroke="#a7dec1" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
            </g>
            <g>
              <rect x="52" y="170" width="44" height="40" rx="11" fill="rgba(255,255,255,0.1)" stroke="rgba(255,255,255,0.24)" />
              <circle cx="74" cy="186" r="4" stroke="#eaf3ee" stroke-width="1.5" />
              <path d="M66 198 C68 193 80 193 82 198" stroke="#eaf3ee" stroke-width="1.5" stroke-linecap="round" />
            </g>
            <g>
              <rect x="264" y="170" width="44" height="40" rx="11" fill="rgba(255,255,255,0.1)" stroke="rgba(255,255,255,0.24)" />
              <rect x="279" y="189" width="14" height="10" rx="2.5" stroke="#a7dec1" stroke-width="1.5" />
              <path d="M282 189 V186 A4 4 0 0 1 290 186 V189" stroke="#a7dec1" stroke-width="1.5" />
            </g>

            <!-- 装饰星点 -->
            <circle cx="118" cy="60" r="3" fill="#a7dec1" opacity="0.7" />
            <circle cx="246" cy="56" r="2.5" fill="#eaf3ee" opacity="0.55" />
            <circle cx="180" cy="228" r="2.8" fill="#a7dec1" opacity="0.65" />
          </svg>
        </div>

        <div class="auth-hero-tagline">
          <h1>一户一策 · 智能精准帮扶</h1>
          <div class="auth-pill-row">
            <span>15大类政策</span>
            <span>会话隔离</span>
            <span>安全可控</span>
          </div>
        </div>
      </div>
    </section>

    <!-- 右侧：极简账号登录 / 注册卡片 -->
    <section class="auth-stage">
      <div class="auth-card">
        <div class="auth-card-head">
          <h2>{{ mode === 'login' ? '账号登录' : '账号注册' }}</h2>
        </div>

        <div class="auth-mode-switch" role="tablist" aria-label="登录或注册切换">
          <button
            type="button"
            role="tab"
            :aria-selected="mode === 'login'"
            class="auth-mode-btn"
            :class="{ active: mode === 'login' }"
            @click="switchMode('login')"
          >
            登录
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="mode === 'register'"
            class="auth-mode-btn"
            :class="{ active: mode === 'register' }"
            @click="switchMode('register')"
          >
            注册
          </button>
        </div>

        <div v-if="needsInitialAdmin && mode === 'register'" class="auth-bootstrap-note" role="status">
          <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 3l8 3v6c0 5-3.3 8-8 9-4.7-1-8-4-8-9V6l8-3Z" />
            <path d="m9 12 2 2 4-4" />
          </svg>
          <span>新部署初始化：首个注册账号将自动设为默认本地管理员</span>
        </div>

        <div v-if="errorMsg" class="auth-alert" role="alert">
          <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 8v5M12 16h.01" />
          </svg>
          <span>{{ errorMsg }}</span>
        </div>

        <!-- 登录表单：邮箱账号 + 密码 + 图形验证码 -->
        <form v-if="mode === 'login'" class="auth-form" @submit.prevent="submitLogin">
          <label class="auth-field">
            <span>账号</span>
            <div class="auth-input-wrap">
              <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                <rect x="3" y="5" width="18" height="14" rx="2" />
                <path d="m4 7 8 6 8-6" />
              </svg>
              <input
                v-model.trim="loginForm.account"
                type="email"
                autocomplete="username"
                placeholder="请输入邮箱账号"
                required
              />
            </div>
          </label>

          <label class="auth-field">
            <span>密码</span>
            <div class="auth-input-wrap">
              <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                <rect x="4" y="11" width="16" height="9" rx="2" />
                <path d="M8 11V8a4 4 0 0 1 8 0v3" />
              </svg>
              <input
                v-model="loginForm.password"
                :type="showPassword ? 'text' : 'password'"
                autocomplete="current-password"
                placeholder="请输入密码"
                required
              />
              <button
                type="button"
                class="auth-eye-btn"
                :title="showPassword ? '隐藏密码' : '显示密码'"
                @click="showPassword = !showPassword"
              >
                {{ showPassword ? '隐藏' : '显示' }}
              </button>
            </div>
          </label>

          <label class="auth-field">
            <span>验证码</span>
            <div class="auth-captcha-row">
              <div class="auth-input-wrap auth-captcha-input">
                <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M12 3l8 3v6c0 5-3.3 8-8 9-4.7-1-8-4-8-9V6l8-3Z" />
                </svg>
                <input
                  v-model.trim="loginForm.captchaCode"
                  type="text"
                  maxlength="4"
                  autocomplete="off"
                  placeholder="输入右侧字符（不区分大小写）"
                  required
                />
              </div>
              <button
                type="button"
                class="auth-captcha-box"
                title="点击刷新验证码"
                :disabled="captchaLoading"
                @click="refreshCaptcha"
              >
                <img v-if="captchaImage" :src="captchaImage" alt="图形验证码" />
                <span v-else class="auth-captcha-placeholder">加载中</span>
              </button>
            </div>
          </label>

          <button type="submit" class="auth-submit-btn" :disabled="submitting">
            <span v-if="submitting" class="auth-spinner" aria-hidden="true"></span>
            <span>{{ submitting ? '登录中…' : '登录' }}</span>
          </button>
        </form>

        <!-- 注册表单：邮箱账号 + 姓名 + 密码 + 图形验证码 -->
        <form v-else class="auth-form" @submit.prevent="submitRegister">
          <label class="auth-field">
            <span>账号</span>
            <div class="auth-input-wrap">
              <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                <rect x="3" y="5" width="18" height="14" rx="2" />
                <path d="m4 7 8 6 8-6" />
              </svg>
              <input
                v-model.trim="regForm.account"
                type="email"
                autocomplete="username"
                placeholder="请输入邮箱账号"
                required
              />
            </div>
          </label>

          <label class="auth-field">
            <span>姓名</span>
            <div class="auth-input-wrap">
              <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                <circle cx="12" cy="8" r="4" />
                <path d="M4 20c1.5-4 5-6 8-6s6.5 2 8 6" />
              </svg>
              <input
                v-model.trim="regForm.displayName"
                type="text"
                placeholder="请输入姓名（选填）"
              />
            </div>
          </label>

          <div class="auth-field-grid">
            <label class="auth-field">
              <span>密码</span>
              <div class="auth-input-wrap">
                <input
                  v-model="regForm.password"
                  :type="showPassword ? 'text' : 'password'"
                  autocomplete="new-password"
                  placeholder="至少 6 位"
                  required
                />
              </div>
            </label>
            <label class="auth-field">
              <span>确认密码</span>
              <div class="auth-input-wrap">
                <input
                  v-model="regForm.confirmPassword"
                  :type="showPassword ? 'text' : 'password'"
                  autocomplete="new-password"
                  placeholder="再次输入密码"
                  required
                />
              </div>
            </label>
          </div>

          <label class="auth-field">
            <span>验证码</span>
            <div class="auth-captcha-row">
              <div class="auth-input-wrap auth-captcha-input">
                <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M12 3l8 3v6c0 5-3.3 8-8 9-4.7-1-8-4-8-9V6l8-3Z" />
                </svg>
                <input
                  v-model.trim="regForm.captchaCode"
                  type="text"
                  maxlength="4"
                  autocomplete="off"
                  placeholder="输入右侧字符（不区分大小写）"
                  required
                />
              </div>
              <button
                type="button"
                class="auth-captcha-box"
                title="点击刷新验证码"
                :disabled="captchaLoading"
                @click="refreshCaptcha"
              >
                <img v-if="captchaImage" :src="captchaImage" alt="图形验证码" />
                <span v-else class="auth-captcha-placeholder">加载中</span>
              </button>
            </div>
          </label>

          <button type="submit" class="auth-submit-btn" :disabled="submitting">
            <span v-if="submitting" class="auth-spinner" aria-hidden="true"></span>
            <span>{{ submitting ? '注册中…' : (needsInitialAdmin ? '注册为本地管理员' : '注册并登录') }}</span>
          </button>
        </form>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { api, setAuthToken, type AuthUserProfile } from '../api/client'

const emit = defineEmits<{
  (e: 'authenticated', user: AuthUserProfile): void
}>()

const EMAIL_RE = /^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/

const mode = ref<'login' | 'register'>('login')
const needsInitialAdmin = ref(false)
const showPassword = ref(false)
const submitting = ref(false)
const errorMsg = ref('')

const captchaId = ref('')
const captchaImage = ref('')
const captchaLoading = ref(false)

const loginForm = reactive({
  account: '',
  password: '',
  captchaCode: '',
})

const regForm = reactive({
  account: '',
  displayName: '',
  password: '',
  confirmPassword: '',
  captchaCode: '',
})

async function refreshCaptcha() {
  captchaLoading.value = true
  try {
    const res = await api.authCaptcha()
    captchaId.value = res.captcha_id
    captchaImage.value = res.image_data_url
    loginForm.captchaCode = ''
    regForm.captchaCode = ''
  } catch {
    errorMsg.value = '验证码加载失败，请点击重试。'
  } finally {
    captchaLoading.value = false
  }
}

function switchMode(next: 'login' | 'register') {
  mode.value = next
  errorMsg.value = ''
  void refreshCaptcha()
}

async function submitLogin() {
  errorMsg.value = ''
  if (!EMAIL_RE.test(loginForm.account)) {
    errorMsg.value = '请输入有效的邮箱账号。'
    return
  }
  if (!loginForm.captchaCode) {
    errorMsg.value = '请输入图形验证码。'
    return
  }
  submitting.value = true
  try {
    const res = await api.authLogin(
      loginForm.account,
      loginForm.password,
      captchaId.value,
      loginForm.captchaCode,
    )
    setAuthToken(res.access_token)
    emit('authenticated', res.user)
  } catch (err: any) {
    errorMsg.value = err?.message || '登录失败，请检查账号、密码或验证码。'
    void refreshCaptcha()
  } finally {
    submitting.value = false
  }
}

async function submitRegister() {
  errorMsg.value = ''
  if (!EMAIL_RE.test(regForm.account)) {
    errorMsg.value = '账号需使用有效邮箱格式。'
    return
  }
  if (regForm.password.length < 6) {
    errorMsg.value = '密码长度至少 6 位。'
    return
  }
  if (regForm.password !== regForm.confirmPassword) {
    errorMsg.value = '两次输入的密码不一致。'
    return
  }
  if (!regForm.captchaCode) {
    errorMsg.value = '请输入图形验证码。'
    return
  }
  submitting.value = true
  try {
    const res = await api.authRegister({
      account: regForm.account,
      display_name: regForm.displayName,
      password: regForm.password,
      captcha_id: captchaId.value,
      captcha_code: regForm.captchaCode,
    })
    setAuthToken(res.access_token)
    emit('authenticated', res.user)
  } catch (err: any) {
    errorMsg.value = err?.message || '注册失败，请检查填写信息。'
    void refreshCaptcha()
  } finally {
    submitting.value = false
  }
}

async function loadBootstrapStatus() {
  try {
    const res = await api.authBootstrapStatus()
    needsInitialAdmin.value = Boolean(res?.needs_initial_admin)
    if (needsInitialAdmin.value) {
      mode.value = 'register'
    }
  } catch {
    // 接口暂不可用时保持默认登录页，不影响正常操作
  }
}

onMounted(() => {
  void loadBootstrapStatus()
  void refreshCaptcha()
})
</script>
