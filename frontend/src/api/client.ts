export interface ApiClientOptions {
  baseUrl?: string
}

const BASE = '/api/v1'

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, init)
  if (!res.ok) {
    let msg = `请求失败 (${res.status})`
    try {
      const errJson = await res.json()
      msg = errJson?.error?.message || errJson?.detail || msg
    } catch {
      // ignore
    }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export async function readEvents(path: string, init: RequestInit, receive: (event: any) => void | Promise<void>) {
  const response = await fetch(`${BASE}${path}`, init)
  if (!response.ok || !response.body) throw new Error(`请求失败 (${response.status})`)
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
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

export const api = {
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
  streamMessage(sessionId: string, text: string, focusMeasureId: string | undefined,
                signal: AbortSignal, receive: (event: any) => void | Promise<void>) {
    return readEvents(`/conversations/${sessionId}/messages/stream`, {
      method: 'POST', signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, focus_measure_id: focusMeasureId || null }),
    }, receive)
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
  streamAgentMessage(sessionId: string, text: string, focusMeasureId: string | undefined,
                     signal: AbortSignal, receive: (event: any) => void | Promise<void>) {
    return readEvents(`/agent/conversations/${sessionId}/messages/stream`, {
      method: 'POST', signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, focus_measure_id: focusMeasureId || null }),
    }, receive)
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

  // 模型与上下文设置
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
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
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

