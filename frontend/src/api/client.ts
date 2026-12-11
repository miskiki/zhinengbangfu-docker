export interface ApiClientOptions {
  baseUrl?: string
}

export interface AuthUserProfile {
  user_id: string
  username: string
  display_name: string
  role: 'admin' | 'user'
  department: string
  is_active: boolean
  permissions: {
    can_manage_models: boolean
    can_manage_users: boolean
    can_manage_api_clients: boolean
    can_import_policies: boolean
    can_review_policies: boolean
  }
}

const BASE = '/api/v1'
const AUTH_TOKEN_KEY = 'zhice_auth_token_v1'

let unauthorizedHandler: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null) {
  unauthorizedHandler = handler
}

export function getAuthToken(): string {
  try {
    return window.localStorage.getItem(AUTH_TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

export function setAuthToken(token: string) {
  try {
    if (token) {
      window.localStorage.setItem(AUTH_TOKEN_KEY, token)
    } else {
      window.localStorage.removeItem(AUTH_TOKEN_KEY)
    }
  } catch {
    // 忽略隐私模式存储限制
  }
}

function withAuthHeaders(init?: RequestInit): RequestInit {
  const headers = new Headers(init?.headers || {})
  const token = getAuthToken()
  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`)
  }
  return {
    ...init,
    credentials: 'same-origin',
    headers,
  }
}

async function request<T>(path: string, init?: RequestInit, options?: { skipAuthRedirect?: boolean }): Promise<T> {
  const res = await fetch(`${BASE}${path}`, withAuthHeaders(init))
  if (!res.ok) {
    let msg = `请求失败 (${res.status})`
    try {
      const errJson = await res.json()
      msg = errJson?.error?.message || errJson?.detail || msg
    } catch {
      // ignore
    }
    if (res.status === 401 && !options?.skipAuthRedirect) {
      setAuthToken('')
      unauthorizedHandler?.()
    }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export async function readEvents(path: string, init: RequestInit, receive: (event: any) => void | Promise<void>) {
  const response = await fetch(`${BASE}${path}`, withAuthHeaders(init))
  if (!response.ok || !response.body) {
    let msg = `请求失败 (${response.status})`
    try {
      const errJson = await response.json()
      msg = errJson?.error?.message || errJson?.detail || msg
    } catch {
      // ignore
    }
    if (response.status === 401) {
      setAuthToken('')
      unauthorizedHandler?.()
    }
    throw new Error(msg)
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let pending = ''
  let completed = false
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      pending += value
      const lines = pending.split('\n')
      pending = lines.pop() || ''
      for (const line of lines) {
        if (!line.trim()) continue
        const event = JSON.parse(line)
        if (event.type === 'error') throw new Error(event.data)
        if (event.type === 'done') completed = true
        await receive(event)
      }
    }
    if (!completed) throw new Error('连接已中断，请重试。')
  } finally {
    await reader.cancel().catch(() => { })
    reader.releaseLock()
  }
}

export const api = {
  // 账号认证与个人安全
  authBootstrapStatus() {
    return request<{ has_users: boolean; needs_initial_admin: boolean }>(
      '/auth/bootstrap-status',
      undefined,
      { skipAuthRedirect: true },
    )
  },
  authCaptcha() {
    return request<{ captcha_id: string; image_data_url: string; expires_in: string }>(
      '/auth/captcha',
      undefined,
      { skipAuthRedirect: true },
    )
  },
  authLogin(account: string, password: string, captcha_id: string, captcha_code: string) {
    return request<{ access_token: string; token_type: string; expires_at: string; user: AuthUserProfile }>(
      '/auth/login',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account, password, captcha_id, captcha_code }),
      },
      { skipAuthRedirect: true },
    )
  },
  authRegister(payload: {
    account: string
    password: string
    display_name?: string
    captcha_id: string
    captcha_code: string
  }) {
    return request<{
      access_token: string
      token_type: string
      expires_at: string
      is_initial_admin?: boolean
      user: AuthUserProfile
    }>(
      '/auth/register',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
      { skipAuthRedirect: true },
    )
  },
  authMe() {
    return request<{ user: AuthUserProfile }>('/auth/me', undefined, { skipAuthRedirect: true })
  },
  authLogout() {
    return request<{ ok: boolean }>('/auth/logout', { method: 'POST' }, { skipAuthRedirect: true })
  },
  authChangePassword(old_password: string, new_password: string) {
    return request<{ ok: boolean; message: string }>('/auth/password', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_password, new_password }),
    })
  },

  // 管理员：账号与权限管理
  adminListUsers() {
    return request<{ items: any[] }>('/admin/users')
  },
  adminCreateUser(payload: {
    username: string
    password: string
    display_name: string
    role: 'user' | 'admin'
    department?: string
    is_active?: boolean
  }) {
    return request<{ user: any }>('/admin/users', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  adminUpdateUser(
    userId: string,
    payload: {
      display_name?: string
      department?: string
      role?: 'user' | 'admin'
      is_active?: boolean
      new_password?: string
    },
  ) {
    return request<{ user: any }>(`/admin/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  adminDeleteUser(userId: string) {
    return request<{ ok: boolean }>(`/admin/users/${encodeURIComponent(userId)}`, {
      method: 'DELETE',
    })
  },

  // 管理员：外部接口接入凭证管理
  adminListApiClients() {
    return request<{ items: any[]; signature_spec: any }>('/admin/api-clients')
  },
  adminCreateApiClient(payload: { name: string; scopes?: string[] }) {
    return request<{ client: any }>('/admin/api-clients', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  adminRotateApiClient(clientId: string) {
    return request<{ client: any }>(`/admin/api-clients/${encodeURIComponent(clientId)}/rotate`, {
      method: 'POST',
    })
  },
  adminUpdateApiClient(clientId: string, payload: { name?: string; is_active?: boolean; scopes?: string[] }) {
    return request<{ client: any }>(`/admin/api-clients/${encodeURIComponent(clientId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  adminDeleteApiClient(clientId: string) {
    return request<{ ok: boolean }>(`/admin/api-clients/${encodeURIComponent(clientId)}`, {
      method: 'DELETE',
    })
  },

  // 政策资料库与原文件
  getPolicyMeasures(params: { q?: string; category?: string; region?: string; status?: string; page?: number }) {
    const sp = new URLSearchParams()
    if (params.q) sp.set('q', params.q)
    if (params.category) sp.set('category', params.category)
    if (params.region) sp.set('region', params.region)
    if (params.status) sp.set('status', params.status)
    if (params.page) sp.set('page', String(params.page))
    return request<any>(`/policy-measures?${sp.toString()}`)
  },
  getPolicyFiles() {
    return request<{ items: any[] }>('/policy-files')
  },
  previewPolicyFile(
    fileId: string,
    params: { sheet?: string; q?: string; page?: number; page_size?: number } = {},
  ) {
    const sp = new URLSearchParams()
    if (params.sheet) sp.set('sheet', params.sheet)
    if (params.q) sp.set('q', params.q)
    if (params.page) sp.set('page', String(params.page))
    if (params.page_size) sp.set('page_size', String(params.page_size))
    const qs = sp.toString()
    return request<any>(`/policy-files/${encodeURIComponent(fileId)}/preview${qs ? `?${qs}` : ''}`)
  },
  deletePolicyFile(fileId: string) {
    return request<{ ok: boolean }>(`/policy-files/${fileId}`, { method: 'DELETE' })
  },
  getPolicyDetail(measureId: string, matchTaskId?: string, familyRefId?: string, policyVersionId?: string) {
    const sp = new URLSearchParams()
    if (matchTaskId) sp.set('match_task_id', matchTaskId)
    if (familyRefId) sp.set('family_ref_id', familyRefId)
    if (policyVersionId) sp.set('policy_version_id', policyVersionId)
    return request<any>(`/policy-measures/${measureId}?${sp.toString()}`)
  },
  uploadOfficialAttachment(measureId: string, file: File) {
    const fd = new FormData()
    fd.append('file', file)
    return request<any>(`/policy-measures/${measureId}/attachment`, {
      method: 'POST',
      body: fd,
    })
  },

  // 文件导入与样本一键导入
  uploadPolicyFiles(files: File[], maxRowsLimit = 10000) {
    const fd = new FormData()
    files.forEach((f) => fd.append('files', f))
    fd.append('max_rows_limit', String(maxRowsLimit))
    return request<{ jobs: any[] }>('/policy-files', {
      method: 'POST',
      body: fd,
    })
  },
  getImportJobs() {
    return request<{ items: any[] }>('/import-jobs')
  },

  // 政策校核工作台
  getReviewQueue(status: 'PENDING_REVIEW' | 'APPROVED' | 'ALL' = 'PENDING_REVIEW') {
    const sp = new URLSearchParams()
    sp.set('status', status)
    return request<{
      items: any[]
      counts?: { pending: number; approved: number; total: number }
    }>(`/review-queue?${sp.toString()}`)
  },
  approveAllReviewItems() {
    return request<{ ok: boolean; approved_count: number; message: string }>(
      '/review-queue/approve-all',
      { method: 'POST' },
    )
  },
  submitReviewUpdate(versionId: string, payload: any) {
    return request<any>(`/review-queue/${versionId}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },

  // 会话、帮扶推荐与智能对话
  getConversations(q = '', mode = '') {
    const sp = new URLSearchParams()
    if (q) sp.set('q', q)
    if (mode) sp.set('mode', mode)
    return request<{ items: any[] }>(`/conversations?${sp.toString()}`)
  },
  createConversation(mode: 'recommend' | 'agent' = 'recommend') {
    return request<any>('/conversations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode }),
    })
  },
  getConversationDetail(sessionId: string) {
    return request<any>(`/conversations/${sessionId}`)
  },
  deleteConversation(sessionId: string) {
    return request<any>(`/conversations/${sessionId}`, { method: 'DELETE' })
  },
  sendMessage(sessionId: string, text: string, focusMeasureId?: string) {
    return request<any>(`/conversations/${sessionId}/messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        request_id: `REQ_${Date.now()}`,
        focus_measure_id: focusMeasureId || null,
      }),
    })
  },
  streamMessage(
    sessionId: string,
    text: string,
    focusMeasureId: string | undefined,
    signal: AbortSignal,
    receive: (event: any) => void | Promise<void>,
  ) {
    return readEvents(
      `/conversations/${sessionId}/messages/stream`,
      {
        method: 'POST',
        signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, focus_measure_id: focusMeasureId || null }),
      },
      receive,
    )
  },
  sendAgentMessage(sessionId: string, text: string, focusMeasureId?: string) {
    return request<any>(`/agent/conversations/${sessionId}/messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        request_id: `REQ_AGT_${Date.now()}`,
        focus_measure_id: focusMeasureId || null,
      }),
    })
  },
  streamAgentMessage(
    sessionId: string,
    text: string,
    focusMeasureId: string | undefined,
    signal: AbortSignal,
    receive: (event: any) => void | Promise<void>,
  ) {
    return readEvents(
      `/agent/conversations/${sessionId}/messages/stream`,
      {
        method: 'POST',
        signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, focus_measure_id: focusMeasureId || null }),
      },
      receive,
    )
  },
  runBatchRecommendations(payload: {
    request_id?: string
    include_unverified_leads?: boolean
    families?: any[]
    household_info?: string
    raw_text?: string
    text?: string
  }) {
    return request<any>('/recommendations/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  manualCompress(sessionId: string) {
    return request<any>(`/conversations/${sessionId}/compress`, { method: 'POST' })
  },

  // 模型与上下文设置（管理员）
  getModels() {
    return request<{ profiles: Record<string, any>; models: any[]; embedding_index: { indexed: number; total: number } }>('/models')
  },
  updateModel(payload: any) {
    return request<any>('/models', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  saveModelProfile(payload: any) {
    return request<any>('/models/profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
  activateModelProfile(id: string) {
    return request<any>(`/models/profiles/${id}/active`, { method: 'PUT' })
  },
  deleteModelProfile(id: string) {
    return request<any>(`/models/profiles/${id}`, { method: 'DELETE' })
  },
  getEmbeddingRebuild() {
    return request<any>('/models/embedding/reindex')
  },
  rebuildEmbeddings(profileId: string, force = true) {
    const data = new FormData()
    data.append('profile_id', profileId)
    data.append('confirmed', 'true')
    data.append('force', force ? 'true' : 'false')
    return request<any>('/models/embedding/reindex', { method: 'POST', body: data })
  },
  testModelConnection(role: string, profileId?: string) {
    const fd = new FormData()
    fd.append('role', role)
    if (profileId) fd.append('profile_id', profileId)
    return request<any>('/models/test', {
      method: 'POST',
      body: fd,
    })
  },
}
