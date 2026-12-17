<template>
  <div>
    <!-- SVG 图标定义 -->
    <svg class="symbol-defs" xmlns="http://www.w3.org/2000/svg">
      <symbol id="i-brand" viewBox="0 0 24 24">
        <path d="M5 4h13v16H5zM8 8h7M8 12h7M8 16h4" />
        <path d="M18 7h2v12a2 2 0 0 1-2 2H7" />
      </symbol>
      <symbol id="i-chat" viewBox="0 0 24 24">
        <path d="M20 11.5a8.5 8.5 0 0 1-8.5 8.5 9 9 0 0 1-3.5-.7L3 21l1.8-5A8.5 8.5 0 1 1 20 11.5Z" />
      </symbol>
      <symbol id="i-book" viewBox="0 0 24 24">
        <path d="M3 5.5A2.5 2.5 0 0 1 5.5 3H20v16H5.5A2.5 2.5 0 0 0 3 21V5.5Z" />
        <path d="M3 19.5A2.5 2.5 0 0 1 5.5 17H20M8 7h8M8 11h5" />
      </symbol>
      <symbol id="i-upload" viewBox="0 0 24 24">
        <path d="M12 16V4m0 0-4 4m4-4 4 4M4 16v4h16v-4" />
      </symbol>
      <symbol id="i-check" viewBox="0 0 24 24">
        <path d="M5 12l4 4L19 6" />
        <path d="M12 3l8 3v6c0 5-3.3 8-8 9-4.7-1-8-4-8-9V6l8-3Z" />
      </symbol>
      <symbol id="i-history" viewBox="0 0 24 24">
        <path d="M3 12a9 9 0 1 0 2-5.7L3 9M3 4v5h5" />
        <path d="M12 7v5l3 2" />
      </symbol>
      <symbol id="i-settings" viewBox="0 0 24 24">
        <path d="M4 7h16M4 17h16M8 4v6M16 14v6" />
        <circle cx="8" cy="7" r="2" />
        <circle cx="16" cy="17" r="2" />
      </symbol>
      <symbol id="i-plus" viewBox="0 0 24 24">
        <path d="M12 5v14M5 12h14" />
      </symbol>
      <symbol id="i-search" viewBox="0 0 24 24">
        <circle cx="10.7" cy="10.7" r="7" />
        <path d="m16 16 5 5" />
      </symbol>
      <symbol id="i-chevron" viewBox="0 0 24 24">
        <path d="m9 6 6 6-6 6" />
      </symbol>
      <symbol id="i-close" viewBox="0 0 24 24">
        <path d="M6 6l12 12M18 6 6 18" />
      </symbol>
      <symbol id="i-arrow" viewBox="0 0 24 24">
        <path d="M12 19V5m0 0L6 11m6-6 6 6" />
      </symbol>
      <symbol id="i-paperclip" viewBox="0 0 24 24">
        <path d="m20 11-8.7 8.7a5 5 0 0 1-7-7L14 3a3.5 3.5 0 0 1 5 5l-9.7 9.7a1.8 1.8 0 0 1-2.5-2.5l8.5-8.5" />
      </symbol>
      <symbol id="i-info" viewBox="0 0 24 24">
        <circle cx="12" cy="12" r="9" />
        <path d="M12 11v5M12 8h.01" />
      </symbol>
      <symbol id="i-file" viewBox="0 0 24 24">
        <path d="M5 3h9l5 5v13H5V3Z" />
        <path d="M14 3v6h5M8 13h8M8 17h6" />
      </symbol>
      <symbol id="i-cloud" viewBox="0 0 24 24">
        <path d="M7 18H6a4 4 0 0 1-.5-8A7 7 0 0 1 19 11a3.5 3.5 0 0 1-1 7H7Z" />
        <path d="M12 19V10m0 0-3 3m3-3 3 3" />
      </symbol>
      <symbol id="i-recommend" viewBox="0 0 24 24">
        <rect x="4" y="4" width="16" height="16" rx="2" />
        <path d="M8 9h8M8 13h8M8 17h5" />
      </symbol>
      <symbol id="i-thumb" viewBox="0 0 24 24">
        <path d="M7 10.5V20H4.6A1.6 1.6 0 0 1 3 18.4v-6.3a1.6 1.6 0 0 1 1.6-1.6H7Z" />
        <path d="M7 19.5h9.8a2 2 0 0 0 2-1.6l1.1-5.7a2 2 0 0 0-2-2.4H13.9V5a2 2 0 0 0-2-2L7 10.5" />
      </symbol>
      <symbol id="i-db" viewBox="0 0 24 24">
        <ellipse cx="12" cy="5.6" rx="7.4" ry="2.7" />
        <path d="M4.6 5.6v5.9c0 1.5 3.3 2.7 7.4 2.7s7.4-1.2 7.4-2.7V5.6" />
        <path d="M4.6 11.5v5.9c0 1.5 3.3 2.7 7.4 2.7s7.4-1.2 7.4-2.7v-5.9" />
      </symbol>
    </svg>

    <!-- 认证初始化态 / 登录注册网关 -->
    <div v-if="!authChecked" class="auth-boot-screen">
      <div class="auth-boot-card">
        <span class="auth-spinner dark"></span>
        <span>正在核验登录状态…</span>
      </div>
    </div>

    <AuthView v-else-if="!currentUser" @authenticated="handleAuthenticated" />

    <div v-else class="app">
      <!-- 左侧导航栏 -->
      <aside class="rail" aria-label="主导航">
        <div class="identity">
          <span class="identity-mark">
            <svg class="brand-glyph" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 6.4c-1.9-1.4-4.2-2-7-1.7v12.6c2.8-.3 5.1.3 7 1.7 1.9-1.4 4.2-2 7-1.7V4.7c-2.8-.3-5.1.3-7 1.7Z" />
              <path d="M12 6.4v12.6" />
              <path class="brand-glyph-lines" d="M8.3 8.9h2.2M8.3 11.7h2.2M13.5 8.9h2.2M13.5 11.7h2.2" />
            </svg>
          </span>
          <div class="identity-text">
            <strong>知策</strong>
            <small>江西省智能帮扶系统</small>
          </div>
        </div>

        <button class="rail-new" @click="startNewConversation(currentPage === 'agent' ? 'agent' : 'recommend')">
          <svg class="ic ic-sm"><use href="#i-plus" /></svg>
          <span>{{ currentPage === 'agent' ? '开启新对话' : '开启新推荐' }}</span>
        </button>

        <div class="nav-label">工作空间</div>
        <nav class="nav">
          <button class="nav-btn" :class="{ active: currentPage === 'agent' }" @click="switchPage('agent')">
            <svg class="ic"><use href="#i-chat" /></svg>
            <span>智能对话</span>
          </button>
          <button class="nav-btn" :class="{ active: currentPage === 'recommend' }" @click="switchPage('recommend')">
            <svg class="ic"><use href="#i-thumb" /></svg>
            <span>帮扶推荐</span>
          </button>
          <button class="nav-btn" :class="{ active: currentPage === 'library' }" @click="switchPage('library')">
            <svg class="ic"><use href="#i-db" /></svg>
            <span>政策资料库</span>
            <span v-if="catalogMetrics.total_measures" class="count-mini">{{ catalogMetrics.total_measures }}</span>
          </button>
          <button v-if="isAdmin" class="nav-btn" :class="{ active: currentPage === 'imports' }" @click="switchPage('imports')">
            <svg class="ic"><use href="#i-upload" /></svg>
            <span>文件导入</span>
          </button>
          <button v-if="isAdmin" class="nav-btn" :class="{ active: currentPage === 'review' }" @click="switchPage('review')">
            <svg class="ic"><use href="#i-check" /></svg>
            <span>政策校核</span>
            <span v-if="reviewQueue.length" class="count-mini">{{ reviewQueue.length }}</span>
          </button>
          <button class="nav-btn" :class="{ active: currentPage === 'history' }" @click="switchPage('history')">
            <svg class="ic"><use href="#i-history" /></svg>
            <span>会话历史</span>
          </button>
        </nav>

        <div class="rail-sep"></div>
        <div class="recent-label"><span>最近会话</span></div>
        <div class="recent-list">
          <button
            v-for="conv in conversations"
            :key="conv.session_id"
            type="button"
            class="recent-item"
            :class="{
              active:
                (currentPage === 'agent' && conv.session_id === activeAgentSessionId) ||
                (currentPage === 'recommend' && conv.session_id === activeSessionId),
            }"
            @click="loadConversation(conv.session_id)"
          >
            <span class="mode-chip" :class="conv.mode === 'agent' ? 'agent' : ''">
              {{ conv.mode === 'agent' ? '对话' : '推荐' }}
            </span>
            <span class="recent-title">{{ conv.title }}</span>
          </button>
        </div>

        <div class="rail-bottom">
          <button
            type="button"
            class="rail-user-trigger"
            title="点击打开系统设置"
            @click="openSettings()"
          >
            <span class="rail-user-avatar" :class="{ admin: isAdmin }">
              {{ (currentUser.display_name || currentUser.username || '用').slice(0, 1) }}
            </span>
            <span class="rail-user-meta">
              <strong>{{ currentUser.display_name }}</strong>
              <small>{{ isAdmin ? '管理员 · 系统设置' : '普通账号 · 账号设置' }}</small>
            </span>
            <svg class="ic ic-sm rail-user-gear" aria-hidden="true"><use href="#i-settings" /></svg>
          </button>
        </div>
      </aside>

      <!-- 主工作区 -->
      <main class="workspace">
        <header class="topbar">
          <div class="breadcrumb">
            <span>工作空间</span>
            <span class="crumb-sep">/</span>
            <strong>{{ pageNames[currentPage] }}</strong>
          </div>
        </header>

        <!-- 1. 智能对话页面（左侧导航第 1 项：知策政策顾问智能体，全库检索 + 连续追问 + 办理指南） -->
        <!-- 2. 帮扶推荐页面（左侧导航第 2 项：直接进入对话匹配 + 右上角低干扰外部接口测试入口） -->
        <section v-if="currentPage === 'recommend'" class="screen chat-screen">
          <div ref="threadScrollRef" class="thread-scroll">
            <div class="thread">
              <div class="thread-intro">
                <h1>帮扶推荐</h1>
                <p>入户匹配 · 输入校验 · 内存淘汰</p>
              </div>

              <div v-if="chatMessages.length === 0" class="chat-empty">
                <h2>输入家庭用户信息，生成智能帮扶计划推荐表</h2>
                <div class="quick-row">
                  <button class="quick-chip" @click="fillRecommendPrompt(REAL_LIANHUA_SAMPLE_TEXT)">
                    填入样本：莲花县刘某户
                  </button>
                  <button
                    class="quick-chip"
                    @click="fillRecommendPrompt('家庭一：莲花县脱贫户，家里有人患大病住院医疗费用负担重，还有一个孩子在读高中；\n家庭二：江西省防止返贫监测对象劳动力，今年准备去省外务工打工，同时家里想种稻谷和发展养殖。')"
                  >
                    填入两户示例 · 自动拆分
                  </button>
                  <button
                    v-if="isAdmin && catalogMetrics.total_measures === 0"
                    class="quick-chip"
                    @click="switchPage('imports')"
                  >
                    政策库为空 · 前往导入
                  </button>
                </div>
              </div>

              <!-- 帮扶推荐消息流 -->
              <div class="thread-flow" style="display: flex; flex-direction: column; gap: 26px">
                <div
                  v-for="msg in chatMessages"
                  :key="msg.message_id"
                  class="turn"
                  :class="msg.role === 'user' ? 'user' : 'assistant'"
                >
                  <template v-if="msg.role === 'user'">
                    <div class="user-msg">{{ msg.text }}</div>
                  </template>
                  <template v-else>
                    <div class="assistant-symbol">
                      <svg class="ic"><use href="#i-recommend" /></svg>
                    </div>
                    <div class="assistant-message">
                      <div class="assistant-name">
                        <span>帮扶推荐引擎</span>
                        <span
                          v-if="msg.message_type === 'REQUEST_MISSING_FACTS' || msg.structured_payload?.result_code === 4001"
                          class="pill gold"
                        >
                          状态代号：{{ msg.structured_payload?.result_code || 4001 }}
                        </span>
                      </div>

                      <div v-if="msg.streaming" class="response-streaming" role="status">
                        <span class="stream-dot" aria-hidden="true"></span>
                        {{ msg.progress[msg.progress.length - 1] }}
                      </div>
                      <details v-else-if="msg.progress?.length" class="policy-desc response-progress">
                        <summary>{{ msg.progress[msg.progress.length - 1] }}</summary>
                        <ol><li v-for="(stage, index) in msg.progress" :key="index">{{ stage }}</li></ol>
                      </details>
                      <p v-if="msg.text" class="answer-lead">{{ msg.text }}</p>

                      <FamilyRecommendationsTable
                        :family-groups="msg.structured_payload?.family_groups"
                        :match-task-id="msg.structured_payload?.match_task_id"
                        :invalid-result-code="msg.message_type === 'REQUEST_MISSING_FACTS' ? (msg.structured_payload?.result_code || 4001) : undefined"
                        :invalid-message="msg.message_type === 'REQUEST_MISSING_FACTS' ? msg.text : undefined"
                        @open-policy="openPolicyDrawer"
                        @go-agent="switchPage('agent')"
                      />

                      <div v-if="msg.structured_payload?.focus_measure_id" style="margin-top: 12px">
                        <button
                          class="light-btn"
                          @click="openPolicyDrawer(msg.structured_payload.focus_measure_id)"
                        >
                          查看「{{ msg.structured_payload.measure_title }}」完整原件与条款详情
                          <svg class="ic ic-sm"><use href="#i-chevron" /></svg>
                        </button>
                      </div>
                    </div>
                  </template>
                </div>
              </div>
            </div>
          </div>

          <!-- 帮扶推荐底部输入框与上下文控制 -->
          <div class="composer-wrap">
            <div class="composer-inner">
              <div class="composer">
                <textarea
                  v-model="chatInput"
                  placeholder="输入单户或多户家庭信息，生成帮扶计划推荐表……"
                  aria-label="帮扶推荐输入框"
                  :disabled="sendingChat"
                  @keydown.enter.exact.prevent="handleSendChat"
                ></textarea>
                <div class="composer-bottom">
                  <div class="composer-left">
                    <button type="button" class="composer-link" @click="openApiTestModal">
                      <svg class="ic ic-sm"><use href="#i-paperclip" /></svg>
                      <span>切换至 <span class="bracket">[外部批量接口]</span> 测试</span>
                    </button>
                    <span class="foot-sep"></span>
                    <span class="composer-hint">Enter 提交 · 非家庭文本返回 4001 空表</span>
                  </div>
                  <div class="composer-right">
                    <button
                      class="token-meter"
                      type="button"
                      :title="`上下文剩余 ${formatNum(projectedFreeTokens)} Tokens`"
                      @click.stop="contextPopoverOpen = !contextPopoverOpen"
                    >
                      <span class="token-ring" :class="{ warn: tokenPercent >= activeContextUsage.compression_threshold }" :style="{ '--pct': tokenPercent + '%' }"></span>
                      <span>{{ compactTokens(projectedFreeTokens) }}</span>
                    </button>
                    <button
                      class="send-btn"
                      type="button"
                      :disabled="sendingChat || !chatInput.trim()"
                      aria-label="生成推荐"
                      @click="handleSendChat"
                    >
                      <svg class="ic"><use href="#i-arrow" /></svg>
                    </button>
                  </div>
                </div>
              </div>

              <div v-if="contextPopoverOpen" class="context-pop" @click.stop>
                <div class="pop-heading">上下文占用 {{ tokenPercent }}%</div>
                <div class="pop-line"><span>可用窗口</span><strong>{{ formatNum(activeContextUsage.limit) }} Tokens</strong></div>
                <div class="pop-line"><span>已占用</span><strong>{{ formatNum(projectedUsedTokens) }} Tokens</strong></div>
                <div class="pop-line"><span>仍可输入</span><strong>{{ formatNum(projectedFreeTokens) }} Tokens</strong></div>
                <div class="pop-foot">达 {{ activeContextUsage.compression_threshold }}% 自动淘汰旧记忆</div>
                <button class="context-action" @click="triggerManualCompress">清理旧记忆</button>
              </div>

              <p v-if="focusedMeasureTitle" class="composer-disclaimer">
                <span class="focus-inline">当前追问政策：{{ focusedMeasureTitle }}</span>
              </p>
            </div>
          </div>
        </section>

        <!-- 2. 智能对话页面（全库检索 + 上下文连续追问 + 办理指南 + 家庭推荐联动） -->
        <section v-if="currentPage === 'agent'" class="screen chat-screen">
          <div ref="agentScrollRef" class="thread-scroll">
            <div class="thread">
              <div class="thread-intro">
                <h1>智能对话</h1>
                <p>全库政策问答 · 连续追问 · 申报指导</p>
              </div>

              <div v-if="agentMessages.length === 0" class="chat-empty">
                <h2>有什么帮扶政策问题，或想结合家庭情况咨询建议？</h2>
                <div class="quick-row">
                  <button
                    class="quick-chip"
                    @click="fillAgentPrompt('系统目前数据库中一共有多少条帮扶政策？主要覆盖哪些类别和地区？')"
                  >
                    全库政策统计
                  </button>
                  <button
                    class="quick-chip"
                    @click="fillAgentPrompt('帮我查一下江西省关于雨露计划、高等教育资助或义务教育保障的政策及资助标准？')"
                  >
                    教育助学政策
                  </button>
                  <button
                    class="quick-chip"
                    @click="fillAgentPrompt('低保和特困人员救助供养怎么申请，需要什么材料、找哪个部门办理？')"
                  >
                    申请方式与经办部门
                  </button>
                  <button
                    class="quick-chip"
                    @click="fillAgentPrompt('我家是莲花县脱贫户，家里老人72岁常年吃药看病，孩子在读高职，这种情况有哪些政策适合申请？先办哪几项？')"
                  >
                    结合家庭情况问建议
                  </button>
                </div>
              </div>

              <div class="thread-flow" style="display: flex; flex-direction: column; gap: 25px">
                <div
                  v-for="msg in agentMessages"
                  :key="msg.message_id"
                  class="turn"
                  :class="msg.role === 'user' ? 'user' : 'assistant'"
                >
                  <template v-if="msg.role === 'user'">
                    <div class="user-msg">{{ msg.text }}</div>
                  </template>
                  <template v-else>
                    <div class="assistant-symbol">
                      <svg class="ic"><use href="#i-brand" /></svg>
                    </div>
                    <div class="assistant-message">
                      <div class="assistant-name">
                        <span>智能助手</span>
                      </div>

                      <div v-if="msg.streaming" class="response-streaming" role="status">
                        <span class="stream-dot" aria-hidden="true"></span>
                        {{ msg.progress[msg.progress.length - 1] }}
                      </div>
                      <details v-else-if="msg.progress?.length" class="policy-desc response-progress">
                        <summary>{{ msg.progress[msg.progress.length - 1] }}</summary>
                        <ol><li v-for="(stage, index) in msg.progress" :key="index">{{ stage }}</li></ol>
                      </details>

                      <div
                        v-if="msg.text"
                        class="agent-answer-text md-body"
                        v-html="renderMarkdown(msg.text)"
                      ></div>

                      <FamilyRecommendationsTable
                        v-if="(msg.message_type === 'POLICY_RECOMMENDATIONS' || msg.message_type === 'MULTI_FAMILY_RECOMMENDATIONS') && msg.structured_payload?.family_groups?.length"
                        :family-groups="msg.structured_payload?.family_groups"
                        :match-task-id="msg.structured_payload?.match_task_id"
                        @open-policy="openPolicyDrawer"
                        @go-agent="switchPage('agent')"
                      />
                    </div>
                  </template>
                </div>
              </div>
            </div>
          </div>

          <div class="composer-wrap">
            <div class="composer-inner">
              <div class="composer">
                <textarea
                  v-model="agentInput"
                  placeholder="询问帮扶政策、申领方式，或描述家庭情况获取建议……"
                  aria-label="智能对话输入框"
                  :disabled="sendingAgent"
                  @keydown.enter.exact.prevent="handleSendAgent"
                ></textarea>
                <div class="composer-bottom">
                  <div class="composer-left">
                    <button type="button" class="composer-link" @click="switchPage('recommend')">
                      <svg class="ic ic-sm"><use href="#i-paperclip" /></svg>
                      <span>前往 <span class="bracket">[帮扶推荐]</span> 接口工作台</span>
                    </button>
                    <span class="foot-sep"></span>
                    <span class="composer-hint">Enter 发送 · Shift + Enter 换行</span>
                  </div>
                  <div class="composer-right">
                    <button
                      class="token-meter"
                      type="button"
                      :title="`上下文剩余 ${formatNum(projectedFreeTokens)} Tokens`"
                      @click.stop="contextPopoverOpen = !contextPopoverOpen"
                    >
                      <span class="token-ring" :class="{ warn: tokenPercent >= activeContextUsage.compression_threshold }" :style="{ '--pct': tokenPercent + '%' }"></span>
                      <span>{{ compactTokens(projectedFreeTokens) }}</span>
                    </button>
                    <button
                      class="send-btn"
                      type="button"
                      :disabled="sendingAgent || !agentInput.trim()"
                      aria-label="发送给智能体"
                      @click="handleSendAgent"
                    >
                      <svg class="ic"><use href="#i-arrow" /></svg>
                    </button>
                  </div>
                </div>
              </div>

              <div v-if="contextPopoverOpen" class="context-pop" @click.stop>
                <div class="pop-heading">上下文占用 {{ tokenPercent }}%</div>
                <div class="pop-line"><span>可用窗口</span><strong>{{ formatNum(activeContextUsage.limit) }} Tokens</strong></div>
                <div class="pop-line"><span>已占用</span><strong>{{ formatNum(projectedUsedTokens) }} Tokens</strong></div>
                <div class="pop-line"><span>仍可输入</span><strong>{{ formatNum(projectedFreeTokens) }} Tokens</strong></div>
                <div class="pop-foot">达 {{ activeContextUsage.compression_threshold }}% 自动淘汰旧记忆</div>
                <button class="context-action" @click="triggerManualCompress">清理旧记忆</button>
              </div>

              <p v-if="agentFocusedMeasureTitle" class="composer-disclaimer">
                <span class="focus-inline">当前聚焦政策：{{ agentFocusedMeasureTitle }}</span>
              </p>
            </div>
          </div>
        </section>

        <!-- 2. 政策资料库页面 -->
        <section v-if="currentPage === 'library'" class="screen">
          <div class="page-scroll">
            <div class="page-wrap">
              <div class="section-line">
                <div>
                  <h1 class="page-h1">政策资料库</h1>
                  <p class="page-sub">
                    按「政策措施」与「原始文件」双视角管理，分类、适用范围、自动识别业务字段与来源行级定位独立可追溯。
                  </p>
                </div>
                <div style="display: flex; gap: 8px; flex-wrap: wrap">
                  <a class="primary-btn" href="/api/v1/policy-measures/export">
                    导出重点政策工作簿
                  </a>
                  <button v-if="isAdmin" class="primary-btn" @click="switchPage('imports')">
                    <svg class="ic ic-sm"><use href="#i-plus" /></svg>
                    导入政策文件
                  </button>
                </div>
              </div>

              <div class="quiet-metrics">
                <div class="metric">
                  <b>{{ String(catalogMetrics.total_measures).padStart(2, '0') }}</b>
                  <span>已入库帮扶措施</span>
                </div>
                <div class="metric">
                  <b>{{ String(catalogMetrics.human_approved_rules).padStart(2, '0') }}</b>
                  <span>已激活可执行资格规则</span>
                </div>
                <div class="metric">
                  <b>{{ String(catalogMetrics.total_files).padStart(2, '0') }}</b>
                  <span>已归档原始政策文件</span>
                </div>
              </div>

              <div class="catalog-toolbar">
                <label class="search-field">
                  <svg class="ic"><use href="#i-search" /></svg>
                  <input
                    v-model="catalogFilter.q"
                    placeholder="搜索政策名称、适用区域（如莲花县）、关键词..."
                    @input="scheduleCatalogSearch"
                  />
                </label>
                <select v-model="catalogFilter.category" class="select" @change="loadCatalogMeasures(1)">
                  <option value="">全部帮扶类别</option>
                  <option v-for="c in availableCategories" :key="c" :value="c">{{ c }}</option>
                </select>
                <select v-model="catalogFilter.status" class="select" @change="loadCatalogMeasures(1)">
                  <option value="">全部规则状态</option>
                  <option value="PENDING_REVIEW">规则待校核</option>
                  <option value="APPROVED">人工已审阅签发</option>
                </select>
              </div>

              <div class="view-switch">
                <button
                  :class="{ active: libraryView === 'measures' }"
                  @click="libraryView = 'measures'"
                >
                  政策措施 ({{ catalogTotal }})
                </button>
                <button
                  :class="{ active: libraryView === 'files' }"
                  @click="libraryView = 'files'; loadPolicyFiles()"
                >
                  原始文件 ({{ policyFiles.length }})
                </button>
              </div>

              <!-- 视角1：政策措施列表 -->
              <template v-if="libraryView === 'measures'">
                <table class="catalog-table">
                  <thead>
                    <tr>
                      <th style="width: 34%">政策措施与补贴标准</th>
                      <th style="width: 15%">帮扶分类</th>
                      <th style="width: 17%">适用范围</th>
                      <th style="width: 18%">规则状态</th>
                      <th style="width: 16%">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="m in catalogMeasures" :key="m.measure_id">
                      <td>
                        <strong>{{ m.canonical_name }}</strong>
                        <small>标准：{{ m.amount_display }} ｜ 对象：{{ m.target_groups_text || '详见条款' }}</small>
                      </td>
                      <td>
                        <div>{{ m.category_1 }}</div>
                        <small v-if="m.category_2">{{ m.category_2 }}</small>
                      </td>
                      <td>{{ m.region_text }}</td>
                      <td>
                        <span
                          class="pill"
                          :class="m.rule_approval_state === 'APPROVED' ? '' : 'blue'"
                        >
                          {{
                            m.rule_approval_state === 'APPROVED'
                              ? '人工已审阅签发'
                              : '规则待校核'
                          }}
                        </span>
                      </td>
                      <td>
                        <button class="link-action" @click="openPolicyDrawer(m.measure_id)">
                          查看详情与原件定位
                        </button>
                      </td>
                    </tr>
                    <tr v-if="catalogMeasures.length === 0">
                      <td colspan="5" style="text-align: center; color: #9faa9f; padding: 48px">
                        当前没有符合条件的政策记录。您可以前往「文件导入」上传政策文件。
                      </td>
                    </tr>
                  </tbody>
                </table>
                <div class="catalog-foot">
                  <span>
                    显示第 {{ catalogPage }} 页 · 共 {{ catalogTotal }} 条已入库措施
                  </span>
                  <div style="display: flex; gap: 8px">
                    <button
                      class="light-btn"
                      :disabled="catalogPage <= 1"
                      @click="loadCatalogMeasures(catalogPage - 1)"
                    >
                      上一页
                    </button>
                    <button
                      class="light-btn"
                      :disabled="catalogPage * 30 >= catalogTotal"
                      @click="loadCatalogMeasures(catalogPage + 1)"
                    >
                      下一页
                    </button>
                  </div>
                </div>
              </template>

              <!-- 视角2：原始文件列表（含自动识别业务字段报告） -->
              <template v-else>
                <table class="catalog-table">
                  <thead>
                    <tr>
                      <th style="width: 30%">原始文件名与SHA-256指纹</th>
                      <th style="width: 34%">智能业务字段识别结果</th>
                      <th style="width: 12%">解析措施数</th>
                      <th style="width: 12%">上传时间</th>
                      <th style="width: 12%">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="f in policyFiles" :key="f.file_id">
                      <td>
                        <strong>{{ f.name }}</strong>
                        <small>大小：{{ formatNum(f.size) }} 字节 ｜ SHA256: {{ f.sha256 }}</small>
                      </td>
                      <td>
                        <div v-if="f.schema_analysis">
                          <span class="pill">
                            总 {{ f.schema_analysis.total_columns }} 列 → 有效业务字段
                            {{ f.schema_analysis.recognized_business_count }} 列
                          </span>
                          <span
                            v-if="f.schema_analysis.ignored_non_business_count > 0"
                            class="pill gray"
                            style="margin-left: 5px"
                          >
                            已排除无用/补充列 {{ f.schema_analysis.ignored_non_business_count }} 列
                          </span>
                          <small>{{ f.schema_analysis.template_type }}</small>
                        </div>
                        <span v-else class="subtle-note">已完成结构解析</span>
                      </td>
                      <td><strong>{{ f.measure_count }} 条</strong></td>
                      <td>{{ f.uploaded_at }}</td>
                      <td>
                        <button
                          type="button"
                          class="link-action"
                          style="margin-right: 10px"
                          @click="openFilePreview(f)"
                        >
                          预览内容
                        </button>
                        <a
                          class="link-action"
                          style="margin-right: 10px"
                          :href="`/api/v1/policy-files/${f.file_id}/download`"
                          target="_blank"
                        >
                          下载原件
                        </a>
                        <button
                          v-if="isAdmin"
                          class="link-action"
                          style="color: #a6524b"
                          :disabled="isDeletingFile(f.file_id)"
                          @click="handleDeleteFile(f.file_id, f.name)"
                        >
                          {{ isDeletingFile(f.file_id) ? '删除中…' : '删除' }}
                        </button>
                      </td>
                    </tr>
                    <tr v-if="policyFiles.length === 0">
                      <td colspan="5" style="text-align: center; color: #9faa9f; padding: 48px">
                        尚未上传任何政策原文件。请点击右上角「导入政策文件」。
                      </td>
                    </tr>
                  </tbody>
                </table>
              </template>
            </div>
          </div>
        </section>

        <!-- 3. 文件导入页面 -->
        <section v-if="currentPage === 'imports'" class="screen">
          <div class="page-scroll">
            <div class="page-wrap">
              <div class="section-line">
                <div>
                  <h1 class="page-h1">政策文件导入</h1>
                  <p class="page-sub">
                    自动识别表格中的业务字段，根据适用对象、条件、劳动能力、健康、年龄和致贫类型生成规则草案，供政策校核工作台签发。
                  </p>
                </div>
              </div>

              <div class="import-layout">
                <div>
                  <div
                    class="dropzone"
                    :class="{ drag: isDragging }"
                    @dragover.prevent="isDragging = true"
                    @dragleave.prevent="isDragging = false"
                    @drop.prevent="handleFileDrop"
                  >
                    <div class="drop-ico">
                      <svg class="ic ic-lg"><use href="#i-cloud" /></svg>
                    </div>
                    <h3>将政策文件拖到这里，或选择本地文件上传</h3>
                    <p>支持 .xlsx、.xls、.csv、.docx、.pdf、.txt 等异构政策文件</p>
                    <div style="display: flex; gap: 10px; margin-top: 8px">
                      <button class="primary-btn" :disabled="uploading" @click="triggerFilePicker">
                        {{ uploading ? '正在解析与构建规则索引...' : '选择本地政策文件上传' }}
                      </button>
                    </div>
                    <input
                      ref="fileInputRef"
                      type="file"
                      multiple
                      accept=".doc,.docx,.pdf,.xls,.xlsx,.csv,.txt,.md"
                      hidden
                      @change="handleFileSelect"
                    />
                  </div>

                  <div class="hint-band">
                    <svg class="ic ic-sm"><use href="#i-info" /></svg>
                    <span>
                      <strong>异构字段自动识别机制：</strong>无论上传的是 39 列省市县汇总表还是其他县区自定义列数的表格，系统会自动识别有效业务字段（如适用对象、适用条件、补贴标准、劳动能力、健康、年龄、致贫类型），自动剔除序号、去重键、【补充】等非业务列，同时在底层保留完整原始行供自然语言总结展示。
                    </span>
                  </div>
                </div>

                <div class="import-points">
                  <h3>文件入库与规则生成</h3>
                  <div class="pipeline">
                    <div class="pipeline-item">
                      <div class="pipeline-number">1</div>
                      <div class="pipeline-text">
                        <b>接收原件与 SHA-256 去重</b>
                        <small>保存不可变源文件，记录文件指纹与版本</small>
                      </div>
                    </div>
                    <div class="pipeline-item">
                      <div class="pipeline-number">2</div>
                      <div class="pipeline-text">
                        <b>表头定位与有效业务字段识别</b>
                        <small>按表头和样本内容识别业务字段，过滤序号和溯源等辅助列</small>
                      </div>
                    </div>
                    <div class="pipeline-item">
                      <div class="pipeline-number">3</div>
                      <div class="pipeline-text">
                        <b>根据识别出的业务字段生成规则草案</b>
                        <small>自动生成受控 Rule DSL 并构建关键词+向量双索引</small>
                      </div>
                    </div>
                    <div class="pipeline-item">
                      <div class="pipeline-number">4</div>
                      <div class="pipeline-text">
                        <b>自然语言行级总结与校核工作台</b>
                        <small>保留 Sheet+行号+全列总结，支持随时在政策校核页微调</small>
                      </div>
                    </div>
                  </div>
                  <button class="text-btn" @click="switchPage('review')">前往政策校核工作台 →</button>
                </div>
              </div>

              <!-- 导入任务与字段识别详情列表 -->
              <h3 class="section-small">
                已执行导入任务记录
                <span class="subtle-note">{{ importJobs.length }} 项</span>
              </h3>
              <div class="upload-list">
                <div v-if="importJobs.length === 0" class="empty-note">
                  当前暂无导入记录。请拖入本地政策文件，或点击上方按钮一键导入《江西省范围内政策.xlsx》/《市县政策.xlsx》。
                </div>
                <div v-for="job in importJobs" :key="job.job_id" class="upload-item" style="flex-direction: column; align-items: stretch">
                  <div style="display: flex; align-items: center; gap: 13px">
                    <svg class="ic"><use href="#i-file" /></svg>
                    <div class="upload-name">
                      <b>{{ job.file_name }}</b>
                      <small>
                        任务ID: {{ job.job_id }} ｜ 提取政策措施：{{ job.counts?.extracted_measures || 0 }} 条 ｜
                        导入时生成规则草案：{{ job.counts?.pending_review_rules ?? job.counts?.auto_activated_rules ?? 0 }} 条 ｜ 时间：{{ job.created_at }}
                      </small>
                    </div>
                    <span class="pill">已解析</span>
                    <button class="link-action" @click="switchPage('library')">查看政策库</button>
                  </div>

                  <!-- 展示该文件的智能业务字段识别报告 -->
                  <div
                    v-if="job.field_mapping_report"
                    style="
                      margin-top: 10px;
                      padding: 11px 14px;
                      background: #f8faf8;
                      border: 1px solid #e5ece4;
                      border-radius: 7px;
                      font-size: 11px;
                    "
                  >
                    <div style="font-weight: 650; color: #2f5241; margin-bottom: 5px">
                      字段自动识别分析：{{ job.field_mapping_report.template_type }}
                    </div>
                    <div style="color: #5b6e61">
                      <strong>已采用有效业务字段 ({{ job.field_mapping_report.recognized_business_count }}项)：</strong>
                      {{
                        (job.field_mapping_report.business_columns || [])
                          .map((c: any) => c.label && c.label !== c.raw_header ? `${c.raw_header} → ${c.label}` : c.raw_header)
                          .join('、')
                      }}
                    </div>
                    <div
                      v-if="job.field_mapping_report.ignored_columns?.length"
                      style="color: #8b998e; margin-top: 4px"
                    >
                      <strong>已自动排除非业务/辅助列 ({{ job.field_mapping_report.ignored_non_business_count }}项)：</strong>
                      {{
                        job.field_mapping_report.ignored_columns
                          .map((c: any) => `${c.raw_header}`)
                          .join('、')
                      }}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>

        <!-- 4. 政策校核页面 -->
        <section v-if="currentPage === 'review'" class="screen">
          <div class="page-scroll">
            <div class="page-wrap">
              <div class="section-line">
                <div>
                  <h1 class="page-h1">政策校核</h1>
                  <p class="page-sub">
                    左侧对照原表定位（Sheet + 行号 + 自然语言总结），右侧核验或修改自动转换的结构化资格条件与补贴标准。
                  </p>
                </div>
                <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
                  <span class="pill" :class="reviewCounts.pending > 0 ? 'blue' : ''">
                    {{
                      reviewFilterStatus === 'PENDING_REVIEW'
                        ? reviewCounts.pending > 0
                          ? `待校核 ${reviewCounts.pending} 项（当前展示 ${reviewQueue.length} 项）`
                          : '待校核 0 项 · 已全部签发'
                        : `已签发 ${reviewCounts.approved} 项（当前展示 ${reviewQueue.length} 项）`
                    }}
                  </span>
                  <button
                    class="primary-btn"
                    :disabled="reviewCounts.pending === 0 || approvingAll"
                    @click="approveAllReview"
                  >
                    {{
                      approvingAll
                        ? '正在全部签发...'
                        : `一键默认全部审批（${reviewCounts.pending}）`
                    }}
                  </button>
                </div>
              </div>

              <div class="view-switch">
                <button
                  :class="{ active: reviewFilterStatus === 'PENDING_REVIEW' }"
                  @click="loadReviewQueue('PENDING_REVIEW')"
                >
                  待校核 ({{ reviewCounts.pending }})
                </button>
                <button
                  :class="{ active: reviewFilterStatus === 'APPROVED' }"
                  @click="loadReviewQueue('APPROVED')"
                >
                  已签发 ({{ reviewCounts.approved }})
                </button>
              </div>

              <div v-if="reviewQueue.length === 0" class="empty-note" style="margin-top: 28px">
                <template v-if="reviewCounts.total === 0">
                  当前暂无待校核政策条目。请先在「文件导入」页面上传政策文件。
                </template>
                <template v-else-if="reviewFilterStatus === 'PENDING_REVIEW'">
                  当前所有政策规则均已校核签发完成（共 {{ reviewCounts.approved }} 项），可切换至「已签发」查看或微调。
                </template>
                <template v-else>
                  当前暂无已签发的政策规则。
                </template>
              </div>

              <div v-else class="review-layout">
                <div class="review-list">
                  <div class="review-list-title">
                    政策规则列表 <span>点击切换校核</span>
                  </div>
                  <button
                    v-for="(item, idx) in reviewQueue"
                    :key="item.version_id"
                    class="review-item"
                    :class="{ active: idx === activeReviewIndex }"
                    @click="selectReviewItem(idx)"
                  >
                    <b>{{ item.title }}</b>
                    <small>
                      {{ item.region_text }} · {{ item.category_1 }} ·
                      {{ item.status === 'APPROVED' ? '已人工审阅' : '待校核' }}
                    </small>
                  </button>
                </div>

                <div v-if="currentReviewItem" class="review-editor">
                  <div class="review-editor-top">
                    <div>
                      <h3>{{ currentReviewItem.title }}</h3>
                      <p>
                        规则版本：{{ currentReviewItem.rule_version_id }} · 原表定位：{{
                          currentReviewItem.locator?.file_name || '政策文件'
                        }}
                        [{{ currentReviewItem.locator?.sheet }} · 第 {{ currentReviewItem.locator?.row_number }} 行]
                      </p>
                    </div>
                    <span
                      class="pill"
                      :class="currentReviewItem.status === 'APPROVED' ? '' : 'blue'"
                    >
                      {{ currentReviewItem.status === 'APPROVED' ? '已审阅签发' : '待校核' }}
                    </span>
                  </div>

                  <div class="review-editor-body">
                    <ul v-if="currentReviewItem.source_issues?.length">
                      <li v-for="issue in currentReviewItem.source_issues" :key="issue">{{ issue }}</li>
                    </ul>
                    <p v-if="currentReviewItem.rule_json?.source_review_evidence">
                      {{ currentReviewItem.rule_json.source_review_evidence }}
                    </p>
                    <div class="review-two">
                      <div>
                        <div class="field-label">
                          原件定位与自然语言总结（Sheet + 行号 + 全字段总结）
                        </div>
                        <div class="source-box">{{ currentReviewItem.original_natural_summary }}</div>
                      </div>
                      <div>
                        <div class="field-label">
                          政策适用条件（可编辑修正，签发后将同步重编译规则）
                        </div>
                        <textarea
                          v-model="reviewDraftText"
                          class="review-textarea"
                          aria-label="政策适用条件"
                        ></textarea>
                      </div>
                    </div>

                    <div class="review-checks">
                      <div class="review-check">
                        <span>政策措施名称（若与正文不符可直接校正）</span>
                        <input
                          v-model="reviewTitleText"
                          class="form-control"
                          style="height: 30px; width: 260px; font-size: 11.5px"
                        />
                      </div>
                      <div class="review-check">
                        <span>补贴标准与计量单位</span>
                        <input
                          v-model="reviewAmountText"
                          class="form-control"
                          style="height: 30px; width: 260px; font-size: 11.5px"
                        />
                      </div>
                      <div class="review-check">
                        <span>政策适用区域</span>
                        <input
                          v-model="reviewRegionText"
                          class="form-control"
                          style="height: 30px; width: 260px; font-size: 11.5px"
                        />
                      </div>
                    </div>
                  </div>

                  <div class="review-editor-footer">
                    <button class="light-btn" @click="openPolicyDrawer(currentReviewItem.measure_id, undefined, undefined, currentReviewItem.version_id)">
                      打开右侧抽屉查看原表各列详情
                    </button>
                    <button class="light-btn" :disabled="reviewSaving" @click="saveReview('SAVE_DRAFT')">
                      保存修改
                    </button>
                    <button class="primary-btn" :disabled="reviewSaving" @click="saveReview('APPROVE_PUBLISH')">
                      {{ reviewSaving ? '正在签发…' : '标记已审阅并签发' }}
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>

        <!-- 5. 会话历史页面 -->
        <section v-if="currentPage === 'history'" class="screen">
          <div class="page-scroll">
            <div class="page-wrap">
              <div class="section-line">
                <div>
                  <h1 class="page-h1">会话历史</h1>
                  <p class="page-sub">
                    查看此前的咨询任务与临时家庭事实快照。系统严格遵循数据最小化原则，不建立独立的长期农户档案库。
                  </p>
                </div>
                <div style="display: flex; gap: 8px; flex-wrap: wrap">
                  <button class="light-btn" @click="startNewConversation('recommend')">
                    <svg class="ic ic-sm"><use href="#i-plus" /></svg>
                    新建帮扶推荐
                  </button>
                  <button class="light-btn" @click="startNewConversation('agent')">
                    <svg class="ic ic-sm"><use href="#i-plus" /></svg>
                    新建智能对话
                  </button>
                </div>
              </div>

              <div class="history-wrap" :class="{ 'with-detail': selectedHistoryConv }">
                <div>
                  <div class="search-field" style="margin-bottom: 19px; max-width: 520px">
                    <svg class="ic"><use href="#i-search" /></svg>
                    <input
                      v-model="historySearch"
                      placeholder="搜索会话主题或识别摘要..."
                    />
                  </div>
                  <div class="history-table">
                    <div v-if="historyConversations.length === 0" class="empty-note">
                      没有找到相关会话记录
                    </div>
                    <button
                      v-for="conv in historyConversations"
                      :key="conv.session_id"
                      class="history-row"
                      :class="{ active: conv.session_id === selectedHistoryConv?.session_id }"
                      @click="selectedHistoryId = conv.session_id"
                    >
                      <span class="history-icon">
                        <svg class="ic"><use :href="conv.mode === 'agent' ? '#i-chat' : '#i-recommend'" /></svg>
                      </span>
                      <span class="history-title">
                        <b>
                          <span class="mode-chip" :class="conv.mode === 'agent' ? 'agent' : ''" style="margin-right: 6px">
                            {{ conv.mode === 'agent' ? '智能对话' : '帮扶推荐' }}
                          </span>
                          {{ conv.title }}
                        </b>
                        <small>{{ conv.summary_text }}</small>
                      </span>
                      <span class="when">{{ conv.updated_at }}</span>
                      <svg class="ic ic-sm"><use href="#i-chevron" /></svg>
                    </button>
                  </div>
                </div>

                <aside v-if="selectedHistoryConv" class="history-detail">
                  <div class="page-eyebrow">
                    {{ selectedHistoryConv.mode === 'agent' ? '智能对话详情' : '帮扶推荐详情' }}
                  </div>
                  <h3>{{ selectedHistoryConv.title }}</h3>
                  <dl>
                    <dt>功能模式</dt>
                    <dd>{{ selectedHistoryConv.mode === 'agent' ? '智能对话（知策政策顾问智能体）' : '帮扶推荐（家庭事实匹配）' }}</dd>
                    <dt>最近活动</dt>
                    <dd>{{ selectedHistoryConv.updated_at }}</dd>
                    <dt>消息记录</dt>
                    <dd>已保存 {{ selectedHistoryConv.message_count ?? 0 }} 条对话消息</dd>
                    <dt>识别摘要</dt>
                    <dd>{{ selectedHistoryConv.summary_text }}</dd>
                    <dt>上下文占用</dt>
                    <dd>{{ formatNum(selectedHistoryConv.token_used) }} Tokens（已淘汰整理 {{ selectedHistoryConv.compress_count }} 次）</dd>
                    <dt>家庭资料</dt>
                    <dd>仅限本会话临时结构化事实快照，支持随时清除</dd>
                  </dl>
                  <button
                    class="primary-btn"
                    style="margin-bottom: 10px"
                    @click="loadConversation(selectedHistoryConv.session_id)"
                  >
                    返回该对话继续咨询
                  </button>
                  <button
                    class="light-btn"
                    style="width: 100%; color: #a6524b"
                    @click="handleDeleteConversation(selectedHistoryConv.session_id)"
                  >
                    清除该会话及临时家庭事实
                  </button>
                </aside>
              </div>
            </div>
          </div>
        </section>

        <!-- 统一系统设置弹窗：由左下角用户头像打开，普通账号仅见个人账号设置，管理员可见全部系统管理 -->
        <Transition name="settings-modal">
          <div v-if="settingsModalOpen" class="settings-modal-mask" @click.self="closeSettings">
            <div class="settings-center" role="dialog" aria-modal="true" aria-label="系统设置">
              <button class="settings-close" aria-label="关闭设置" @click="closeSettings">
                <svg class="ic"><use href="#i-close" /></svg>
              </button>

              <div class="settings-center-body">
                <!-- 左侧设置分类导航 -->
                <nav class="settings-catalog" aria-label="设置分类">
                  <div class="settings-catalog-head">
                    <div class="settings-catalog-title">系统设置</div>
                    <div v-if="currentUser" class="settings-catalog-user">
                      <span class="settings-mini-avatar" :class="{ admin: isAdmin }">
                        {{ (currentUser.display_name || currentUser.username || '用').slice(0, 1) }}
                      </span>
                      <div>
                        <strong>{{ currentUser.display_name }}</strong>
                        <small>{{ isAdmin ? '管理员' : '普通账号' }}</small>
                      </div>
                    </div>
                  </div>

                  <div class="settings-catalog-group">
                    <div class="settings-catalog-group-label">个人</div>
                    <button
                      class="settings-catalog-item"
                      :class="{ active: settingsSection === 'account' }"
                      type="button"
                      @click="switchSettingsSection('account')"
                    >
                      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                        <circle cx="12" cy="8" r="4" />
                        <path d="M4 20c1.6-4 4.8-6 8-6s6.4 2 8 6" />
                      </svg>
                      <span>账号与安全</span>
                    </button>
                  </div>

                  <div v-if="isAdmin" class="settings-catalog-group">
                    <div class="settings-catalog-group-label">系统管理</div>
                    <button
                      class="settings-catalog-item"
                      :class="{ active: settingsSection === 'users' }"
                      type="button"
                      @click="switchSettingsSection('users')"
                    >
                      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                        <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" />
                        <circle cx="9" cy="7" r="4" />
                        <path d="M22 21v-2a4 4 0 0 0-3-3.87" />
                        <path d="M16 3.13a4 4 0 0 1 0 7.75" />
                      </svg>
                      <span>账号与权限</span>
                    </button>
                    <button
                      class="settings-catalog-item"
                      :class="{ active: settingsSection === 'models' }"
                      type="button"
                      @click="switchSettingsSection('models')"
                    >
                      <svg class="ic"><use href="#i-settings" /></svg>
                      <span>模型与向量库</span>
                    </button>
                    <button
                      class="settings-catalog-item"
                      :class="{ active: settingsSection === 'api-clients' }"
                      type="button"
                      @click="switchSettingsSection('api-clients')"
                    >
                      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                        <path d="m15.5 7.5 2.3 2.3a1 1 0 0 0 1.4 0l2.1-2.1a1 1 0 0 0 0-1.4L19 4" />
                        <path d="m21 2-9.6 9.6" />
                        <circle cx="7.5" cy="15.5" r="5.5" />
                      </svg>
                      <span>外部接口凭证</span>
                    </button>
                  </div>

                  <div class="settings-catalog-foot">
                    <button type="button" class="settings-logout-btn" @click="handleLogout">
                      <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                        <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
                        <polyline points="16 17 21 12 16 7" />
                        <line x1="21" y1="12" x2="9" y2="12" />
                      </svg>
                      <span>退出登录</span>
                    </button>
                  </div>
                </nav>

                <!-- 右侧内容区 -->
                <div class="settings-content">
                  <div class="settings-content-inner">
                    <AdminManagementPanels
                      v-if="settingsSection !== 'models'"
                      :section="settingsSection"
                      :current-user="currentUser"
                      @toast="showToast"
                      @logout="handleLogout"
                    />
                    <template v-else-if="isAdmin">
                    <div class="settings-content-head">
                      <h2 class="settings-center-title">模型与向量库</h2>
                      <p>管理政策咨询与帮扶匹配使用的对话、嵌入、重排模型及上下文窗口预算。</p>
                    </div>
                    <div class="settings-layout">
                      <nav class="settings-menu" aria-label="模型设置子项">
                  <button
                    class="settings-tab"
                    :class="{ active: settingsTab === 'chat' }"
                    @click="settingsTab = 'chat'"
                  >
                    对话模型
                  </button>
                  <button
                    class="settings-tab"
                    :class="{ active: settingsTab === 'embedding' }"
                    @click="settingsTab = 'embedding'"
                  >
                    嵌入模型
                  </button>
                  <button
                    class="settings-tab"
                    :class="{ active: settingsTab === 'reranker' }"
                    @click="settingsTab = 'reranker'"
                  >
                    重排模型
                  </button>
                  <button
                    class="settings-tab"
                    :class="{ active: settingsTab === 'memory' }"
                    @click="settingsTab = 'memory'"
                  >
                    上下文
                  </button>
                </nav>

                <div class="settings-panel">
                  <template v-if="settingsTab !== 'memory'">
                    <div class="settings-group">
                      <div class="model-section-header">
                        <div>
                          <h2>{{ modelSectionNames[settingsTab] }}</h2>
                          <p>{{ modelSectionDescriptions[settingsTab] }}</p>
                        </div>
                        <button class="primary-btn" :disabled="modelBusy || rebuild.state === 'running'" @click="addModel">＋ 添加模型</button>
                      </div>
                      <div v-if="settingsTab === 'embedding'" class="index-status">
                        <div><span>当前向量维度</span><strong>{{ currentEmbeddingDimension?.toLocaleString() || '—' }}<small> 维</small></strong></div>
                        <div><span>已索引政策</span><strong>{{ embeddingIndex.indexed.toLocaleString() }} <small>/ {{ embeddingIndex.total.toLocaleString() }} 条</small></strong></div>
                        <div>
                          <span>索引状态</span>
                          <strong class="index-mode">
                            {{
                              rebuild.state === 'running'
                                ? `重建中 (${rebuild.completed.toLocaleString()} / ${(rebuild.total || embeddingIndex.total).toLocaleString()})`
                                : (embeddingIndex.total > 0 && embeddingIndex.indexed >= embeddingIndex.total
                                  ? '完整向量索引已就绪'
                                  : '索引未就绪（点击右侧重建）')
                            }}
                          </strong>
                        </div>
                        <div class="index-actions">
                          <button
                            type="button"
                            class="light-btn"
                            :disabled="modelBusy || rebuild.state === 'running' || !modelProfiles.embedding?.profile_id || embeddingIndex.total === 0"
                            @click="requestActiveEmbeddingRebuild"
                          >
                            {{ rebuild.state === 'running' ? '正在重建向量库...' : '重建向量库' }}
                          </button>
                        </div>
                        <p v-if="rebuild.state === 'failed'" class="index-error">{{ rebuild.message }}</p>
                      </div>
                      <h3 class="model-list-title">已保存的模型</h3>
                      <div v-for="model in modelOptions.filter(option => option.role === settingsTab)"
                        :key="model.profile_id || model.draftId" class="model-option" :class="{ 'is-active': model.active }">
                        <details :open="!model.profile_id || undefined">
                          <summary>
                            <span>{{ model.nickname || '新模型' }}</span>
                            <span v-if="model.active" class="model-active">使用中</span>
                            <span
                              v-if="model.profile_id"
                              class="pill compact-tag"
                              :class="model.status === 'READY' ? '' : (model.status === 'OFFLINE_FALLBACK' ? 'gold' : 'gray')"
                            >
                              {{ model.status === 'READY' ? '在线就绪' : (model.status === 'OFFLINE_FALLBACK' ? '离线兜底' : '待检测') }}
                            </span>
                            <span v-if="model.profile_id && !model.active && model.role === 'embedding'" class="model-meta">{{ model.capability_json.dimensions }} 维</span>
                            <span class="model-edit">参数 <svg class="ic model-chevron"><use href="#i-chevron" /></svg></span>
                          </summary>
                          <div class="model-option-body" :inert="modelBusy || rebuild.state === 'running'">
                          <div class="setting-grid">
                            <label>昵称<input v-model="model.nickname" class="form-control" maxlength="100" /></label>
                            <label>模型名称<input v-model="model.model_name" class="form-control" placeholder="auto" /></label>
                            <label>服务地址<input v-model="model.endpoint_url" class="form-control" type="url" placeholder="基础地址或完整接口地址" /></label>
                            <template v-if="model.role === 'chat'">
                              <label>接口协议
                                <select v-model="model.capability_json.protocol" class="form-control">
                                  <option value="auto">自动识别</option>
                                  <option value="openai">OpenAI Chat Completions</option>
                                  <option value="anthropic">Anthropic Messages</option>
                                </select>
                              </label>
                              <label><input v-model="model.capability_json.disable_thinking" type="checkbox" />关闭深度思考（模型支持时生效）</label>
                              <label>响应超时（秒）
                                <input v-model.number="model.capability_json.timeout_sec" class="form-control" type="number" min="1" max="180" />
                              </label>
                            </template>
                            <small v-if="model.capability_json.last_error" class="model-meta">{{ model.capability_json.last_error }}</small>
                            <label>API 密钥<input v-model="model.api_key" class="form-control" type="password"
                              autocomplete="new-password" :placeholder="model.api_key_masked || '可留空'" /></label>
                            <label v-if="model.role === 'embedding'">向量维数
                              <input v-model.number="model.capability_json.dimensions" class="form-control"
                                type="number" min="1" max="8192" />
                            </label>
                            <template v-if="model.role === 'reranker'">
                              <label>每批重排候选数
                                <input v-model.number="model.capability_json.max_batch" class="form-control"
                                  type="number" min="1" max="32" />
                              </label>
                              <label>读取超时（秒）
                                <input v-model.number="model.capability_json.timeout_sec" class="form-control"
                                  type="number" min="1" max="12" />
                              </label>
                            </template>
                          </div>
                          <div class="settings-actions">
                            <button class="primary-btn" :disabled="modelBusy" @click="saveModel(model)">保存</button>
                            <button class="light-btn" :disabled="modelBusy || !model.profile_id"
                              @click="handleTestModel(model.role, model.profile_id)">检测连接</button>
                            <button
                              v-if="model.role === 'embedding'"
                              class="light-btn"
                              :disabled="modelBusy || !model.profile_id || !model.endpoint_url || rebuild.state === 'running' || embeddingIndex.total === 0"
                              @click="openRebuildDialogForModel(model, 'rebuild')"
                            >
                              重建向量库
                            </button>
                            <button class="light-btn" :disabled="modelBusy || model.active"
                              @click="removeModel(model)">删除</button>
                          </div>
                          </div>
                        </details>
                        <button v-if="model.profile_id && !model.active" class="light-btn model-select"
                          :disabled="modelBusy || rebuild.state === 'running'" @click="activateModel(model)">切换</button>
                      </div>
                    </div>
                  </template>

                  <!-- 上下文与记忆配置 -->
                  <template v-else>
                    <div class="settings-group">
                      <h3>单次总 Token 预算控制</h3>
                      <p>
                        统一控制单次请求的输入和输出上限（actual_prompt + reserved_output + safety_margin &le; limit），不为各子项设死板配额。
                      </p>
                      <div class="setting-grid">
                        <div class="setting-field">
                          <label>模型有效上下文窗口 (Tokens)</label>
                          <input
                            v-model.number="formMemory.context_limit"
                            type="number"
                            class="form-control"
                          />
                        </div>
                        <div class="setting-field">
                          <label>单次最大输出预留 (Tokens)</label>
                          <input
                            v-model.number="formMemory.max_output_tokens"
                            type="number"
                            class="form-control"
                          />
                        </div>
                      </div>
                    </div>
                    <div class="settings-group">
                      <h3>滚动历史智能压缩阈值</h3>
                      <p>
                        当会话预计 Token 达到该百分比时自动生成增量摘要；家庭临时结构化事实独立保存在 session_family_state 表中，绝不被摘要覆盖。
                      </p>
                      <div class="range-line">
                        <input
                          v-model.number="formMemory.compression_threshold"
                          type="range"
                          min="50"
                          max="90"
                          step="5"
                        />
                        <output>{{ formMemory.compression_threshold }}%</output>
                      </div>
                    </div>
                    <div class="save-row">
                      <span class="subtle-note">修改后实时同步至对话页底部的 Token 指示器</span>
                      <button class="primary-btn" @click="handleSaveModel('memory')">保存上下文配置</button>
                    </div>
                    </template>
                  </div>
                    </div>
                    </template>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </Transition>
      </main>
    </div>

    <!-- 右侧政策详情与原件行级溯源抽屉 (PolicyDetailDrawer) -->
    <div
      class="overlay"
      :class="{ visible: drawerOpen }"
      :aria-hidden="!drawerOpen"
      @click.self="closePolicyDrawer"
    >
      <aside class="drawer" role="dialog" aria-modal="true" aria-label="政策详细信息">
        <div class="drawer-top">
          <strong>政策详情与原件溯源</strong>
          <button class="drawer-close" aria-label="关闭详情" @click="closePolicyDrawer">
            <svg class="ic"><use href="#i-close" /></svg>
          </button>
        </div>

        <div v-if="activePolicyDetail" class="drawer-scroll">
          <div class="drawer-eyebrow">
            政策条目详情 · 编码 {{ activePolicyDetail.measure_id }}
          </div>
          <h2 class="drawer-h1">{{ activePolicyDetail.canonical_name }}</h2>

          <div class="drawer-chips">
            <template
              v-if="
                (activePolicyDetail.category_path || activePolicyDetail.match_context?.category_path || activePolicyDetail.dimension_tags?.category_path || []).length
              "
            >
              <span
                v-for="(lvl, lIdx) in (activePolicyDetail.category_path || activePolicyDetail.match_context?.category_path || activePolicyDetail.dimension_tags?.category_path)"
                :key="lIdx"
                class="pill"
                :class="lIdx === 0 ? '' : 'gray'"
              >
                {{ lvl }}
              </span>
            </template>
            <template v-else>
              <span class="pill">{{ activePolicyDetail.category_1 }}</span>
              <span v-if="activePolicyDetail.category_2" class="pill gray">
                {{ activePolicyDetail.category_2 }}
              </span>
              <span
                v-if="
                  activePolicyDetail.category_3 &&
                  activePolicyDetail.category_3 !== activePolicyDetail.category_2
                "
                class="pill gray"
              >
                {{ activePolicyDetail.category_3 }}
              </span>
            </template>
            <span
              class="pill"
              :class="activePolicyDetail.policy_attribute.includes('普惠') ? 'blue' : ''"
            >
              {{ activePolicyDetail.policy_attribute }}
            </span>
            <span
              class="pill"
              :class="
                activePolicyDetail.match_context?.eligibility_status === 'MATCHED_CONDITIONS'
                  ? ''
                  : 'gold'
              "
            >
              {{
                activePolicyDetail.match_context?.eligibility_label ||
                (activePolicyDetail.rule_approval_state === 'APPROVED'
                  ? '规则已审阅'
                  : '规则待校核')
              }}
            </span>
            <span
              v-if="
                activePolicyDetail.match_context?.willingness_assisted ||
                (activePolicyDetail.match_context?.matched_reasons || []).some((r: string) =>
                  r.includes('[发展意愿增补]') || r.includes('[未来发展意愿辅助]'),
                )
              "
              class="pill survey-boost"
            >
              {{
                activePolicyDetail.match_context?.willingness_tag &&
                !String(activePolicyDetail.match_context.willingness_tag).includes('未来发展意愿辅助')
                  ? activePolicyDetail.match_context.willingness_tag
                  : '意向辅助'
              }}
            </span>
          </div>

          <!-- 1. 本次家庭匹配依据（从推荐表点击进入时置顶展示） -->
          <section v-if="activePolicyDetail.match_context" class="drawer-section" style="margin-top: 0; padding-top: 14px">
            <h3>本次匹配依据（{{ activePolicyDetail.match_context.family_display_name }}）</h3>
            <div
              style="
                background: #f4f9f5;
                border: 1px solid #dce8de;
                border-radius: 8px;
                padding: 11px 14px;
                font-size: 12.5px;
                line-height: 1.7;
              "
            >
              <div v-if="activePolicyDetail.match_context" style="color: #1d3b2f; margin-bottom: 4px">
                <strong>受益对象：</strong>
                {{
                  (activePolicyDetail.match_context.beneficiaries || [])
                    .map((b: any) => String(b?.role_name || '').trim())
                    .filter(Boolean)
                    .join('、') || '整户'
                }}
              </div>
              <div v-if="activePolicyDetail.match_context.matched_reasons?.length" style="color: #214e3f">
                <div
                  v-for="(reason, rIdx) in activePolicyDetail.match_context.matched_reasons"
                  :key="rIdx"
                  style="margin-bottom: 3px"
                >
                  <span v-if="reason.includes('[发展意愿增补]')" class="survey-tag-inline boost">
                    [发展意愿增补]
                  </span>
                  <span v-else-if="reason.includes('[发展意愿弱化]')" class="survey-tag-inline demote">
                    [发展意愿弱化]
                  </span>
                  <span>
                    {{ reason.replace('[发展意愿增补]', '').replace('[发展意愿弱化]', '').trim() }}
                  </span>
                </div>
              </div>
              <div
                v-if="activePolicyDetail.match_context.missing_fields?.length"
                style="color: #8f6838; margin-top: 6px"
              >
                <strong>{{ activePolicyDetail.match_context.eligibility_status === 'POLICY_UNVERIFIED' ? '政策校核事项' : '待核验事项' }}：</strong>
                {{ formatPendingVerifyText(activePolicyDetail.match_context.missing_fields, activePolicyDetail.match_context.beneficiaries) }}
              </div>
            </div>
          </section>

          <!-- 2. 核心政策要素（精简去重，明确落地多级政策分类及落实层级与政策属性） -->
          <dl class="drawer-data" style="margin-top: 16px">
            <dt>政策分类</dt>
            <dd>
              <span>{{ formatPolicyCategoryPath(activePolicyDetail) }}</span>
              <span
                v-if="formatPolicyCategoryLevelBadge(activePolicyDetail)"
                class="pill compact-tag gray"
                style="margin-left: 6px"
              >
                {{ formatPolicyCategoryLevelBadge(activePolicyDetail) }}
              </span>
            </dd>
            <dt>政策属性</dt>
            <dd>{{ activePolicyDetail.policy_attribute || '未标注' }}</dd>
            <dt>适用范围</dt>
            <dd>{{ activePolicyDetail.region_text }}（{{ activePolicyDetail.year || '2026' }}年）</dd>
            <dt>补贴标准</dt>
            <dd>
              <strong>{{ activePolicyDetail.amount_spec?.display_text || '按政策规定核定' }}</strong>
            </dd>
            <dt>文件依据</dt>
            <dd>{{ activePolicyDetail.document_info?.title || '详见原表记录' }}</dd>
            <dt>画像约束</dt>
            <dd>{{ formatDimensionConstraints(activePolicyDetail.dimension_tags) }}</dd>
          </dl>

          <!-- 2.5 本级/上级政策版本展示与一键切换（政策按省→市→县逐级向下，不对比其他县区） -->
          <section v-if="activeCompareVersions.length > 1" class="drawer-section">
            <h3>本级及上级政策版本（共 {{ activeCompareVersions.length }} 项）</h3>
            <p
              v-if="drawerRowContext?.combination_notice || activePolicyDetail.match_context?.combination_notice"
              style="margin: 0 0 8px; font-size: 12px; color: #4d6759"
            >
              {{ drawerRowContext?.combination_notice || activePolicyDetail.match_context?.combination_notice }}
            </p>
            <div style="display: flex; flex-direction: column; gap: 8px">
              <div
                v-for="(ver, vIdx) in activeCompareVersions"
                :key="(ver.policy_version_id || ver.measure_id) + '_' + vIdx"
                style="padding: 9px 12px; border-radius: 8px; border: 1px solid #d5e2d8; display: flex; justify-content: space-between; align-items: center; gap: 10px"
                :style="isCurrentActiveVersion(ver) ? 'background: #eef6f1; border-color: #2f6f58' : 'background: #fafcfb'"
              >
                <div style="min-width: 0; flex: 1">
                  <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                    <strong style="font-size: 13px; color: #1d3b2f">{{ ver.region_text || '江西省' }}</strong>
                    <span v-if="ver.isPrimary" class="pill compact-tag">主推荐版本</span>
                    <span v-if="ver.policy_attribute" class="pill compact-tag gray">{{ ver.policy_attribute }}</span>
                  </div>
                  <div style="font-size: 12px; color: #365242; margin-top: 3px">
                    标准：<strong>{{ ver.amount_display || '按政策规定核定' }}</strong>
                    <template v-if="ver.measure_title && ver.measure_title !== activePolicyDetail.canonical_name">
                      ｜ 条目：{{ ver.measure_title }}
                    </template>
                  </div>
                  <div v-if="ver.difference_summary" style="font-size: 11.5px; color: #6a7c71; margin-top: 2px">
                    {{ ver.difference_summary }}
                  </div>
                </div>
                <span v-if="isCurrentActiveVersion(ver)" class="pill compact-tag blue" style="flex-shrink: 0">当前查看</span>
                <button
                  v-else
                  type="button"
                  class="light-btn"
                  style="flex-shrink: 0; padding: 4px 10px; font-size: 12px"
                  @click="switchActivePolicyVersion(ver)"
                >
                  查看此版本
                </button>
              </div>
            </div>
          </section>

          <!-- 3. 适用对象、条件与政策内容（自动去重，避免同一段文字反复显示） -->
          <section class="drawer-section">
            <h3>适用条件与政策内容</h3>
            <dl v-if="activePolicyDetail.policy_quality" class="drawer-data">
              <template v-for="fragment in activePolicyDetail.policy_quality.fragments" :key="fragment.text">
                <dt>{{ fragment.sources.join('、') }}</dt>
                <dd style="white-space: pre-line">{{ fragment.text }}</dd>
              </template>
            </dl>
            <dl v-else class="drawer-data">
              <template v-if="activePolicyDetail.target_groups_text">
                <dt>适用对象</dt>
                <dd>{{ activePolicyDetail.target_groups_text }}</dd>
              </template>
              <template v-if="activePolicyDetail.conditions_text">
                <dt>资格条件</dt>
                <dd>{{ activePolicyDetail.conditions_text }}</dd>
              </template>
              <template
                v-if="
                  activePolicyDetail.content_text &&
                  activePolicyDetail.content_text.trim() !== (activePolicyDetail.conditions_text || '').trim()
                "
              >
                <dt>具体内容</dt>
                <dd style="white-space: pre-line">{{ activePolicyDetail.content_text }}</dd>
              </template>
            </dl>
          </section>

          <!-- 4. 申领流程与经办部门 -->
          <section v-if="activePolicyDetail.policy_quality" class="drawer-section">
            <h3>执行条件与来源校核</h3>
            <ul v-if="activePolicyDetail.policy_quality.issues.length">
              <li v-for="issue in activePolicyDetail.policy_quality.issues" :key="issue">{{ issue }}</li>
            </ul>
            <p v-if="activePolicyDetail.policy_quality.review_evidence">
              {{ activePolicyDetail.policy_quality.review_evidence }}
            </p>
            <details>
              <summary>查看执行条件及原文线索</summary>
              <dl class="drawer-data">
                <template v-for="term in activePolicyDetail.policy_quality.conditions" :key="term.path">
                  <dt>{{ term.path }} · {{ term.label }}</dt>
                  <dd>
                    <div v-for="fragment in term.source_candidates" :key="fragment.text">
                      {{ fragment.sources.join('、') }}：{{ fragment.text }}
                    </div>
                    <span v-if="!term.source_candidates.length">尚未自动定位原句</span>
                  </dd>
                </template>
              </dl>
            </details>
          </section>
          <section class="drawer-section">
            <h3>办理与经办信息</h3>
            <dl class="drawer-data">
              <template v-if="activePolicyDetail.workflow_spec?.implement_department">
                <dt>实施部门</dt>
                <dd>{{ activePolicyDetail.workflow_spec.implement_department }}</dd>
              </template>
              <template v-if="activePolicyDetail.workflow_spec?.application_workflow">
                <dt>申领流程</dt>
                <dd>{{ activePolicyDetail.workflow_spec.application_workflow }}</dd>
              </template>
              <template
                v-if="
                  activePolicyDetail.workflow_spec?.contact_org_person ||
                  activePolicyDetail.workflow_spec?.contact_phone
                "
              >
                <dt>咨询方式</dt>
                <dd>
                  {{ activePolicyDetail.workflow_spec?.contact_org_person || '' }}
                  <template v-if="activePolicyDetail.workflow_spec?.contact_phone">
                    （{{ activePolicyDetail.workflow_spec.contact_phone }}）
                  </template>
                </dd>
              </template>
            </dl>
          </section>

          <!-- 5. 精简原件定位与按需展开原始字段（去除与上方重复的长篇自然语言复述） -->
          <section class="drawer-section">
            <h3>原件定位与溯源</h3>
            <div
              v-if="activePolicyDetail.source_preview?.locator"
              style="margin-bottom: 10px; display: flex; gap: 6px; flex-wrap: wrap"
            >
              <span class="pill">
                原件：{{ activePolicyDetail.source_preview.locator.file_name || '上传政策表' }}
              </span>
              <span class="pill blue">
                工作表：{{ activePolicyDetail.source_preview.locator.sheet || '政策汇总' }}
              </span>
              <span class="pill gold">
                第 {{ activePolicyDetail.source_preview.locator.row_number || 1 }} 行
              </span>
            </div>

            <div style="display: flex; gap: 8px; margin-bottom: 8px; flex-wrap: wrap">
              <button
                class="light-btn"
                style="padding: 5px 10px; font-size: 11.5px"
                @click="rawFieldsMode = rawFieldsMode === 'all39' ? 'none' : 'all39'"
              >
                {{
                  rawFieldsMode === 'all39'
                    ? '收起原表非空字段'
                    : `查看原表非空字段（共 ${
                        nonEmptyRawFields(activePolicyDetail.source_preview?.raw_all_fields).length
                      } 项）`
                }}
              </button>
            </div>

            <dl
              v-if="rawFieldsMode === 'all39' && activePolicyDetail.source_preview?.raw_all_fields"
              class="raw-kv-grid"
            >
              <template
                v-for="[key, val] in nonEmptyRawFields(activePolicyDetail.source_preview.raw_all_fields)"
                :key="key"
              >
                <dt>{{ key }}</dt>
                <dd>{{ val }}</dd>
              </template>
            </dl>

            <!-- 外部公文原件附件挂接区 -->
            <div
              style="
                margin-top: 12px;
                padding: 10px 12px;
                border: 1px dashed #cdd9cf;
                border-radius: 8px;
                background: #fbfdfb;
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 10px;
              "
            >
              <div>
                <strong style="font-size: 11.5px; color: #365242; display: block">
                  公文原件附件（Word / PDF）
                </strong>
                <span style="font-size: 10.5px; color: #87968a">
                  <template v-if="activePolicyDetail.document_info?.official_attachment">
                    已挂接：《{{ activePolicyDetail.document_info.official_attachment.name }}》
                  </template>
                  <template v-else>
                    {{
                      activePolicyDetail.source_preview?.locator?.external_attachment_ref ||
                      '暂未挂接独立公文原件'
                    }}
                  </template>
                </span>
              </div>
              <div style="display: flex; gap: 8px">
                <a
                  v-if="activePolicyDetail.document_info?.official_attachment"
                  class="light-btn"
                  style="padding: 5px 10px; font-size: 11px"
                  :href="activePolicyDetail.document_info.official_attachment.download_url"
                  target="_blank"
                >
                  下载原件
                </a>
                <label v-if="isAdmin" class="light-btn" style="padding: 5px 10px; font-size: 11px; cursor: pointer">
                  <span>挂接原件</span>
                  <input
                    type="file"
                    accept=".pdf,.doc,.docx"
                    hidden
                    @change="handleUploadOfficialAttachment"
                  />
                </label>
              </div>
            </div>
          </section>
        </div>

        <div class="drawer-foot">
          <span class="drawer-source-note">具体政策资格以有效原文及实施部门核验为准</span>
          <button class="primary-btn" @click="askAboutActivePolicy">
            <svg class="ic ic-sm"><use href="#i-chat" /></svg>
            继续询问这项政策
          </button>
        </div>
      </aside>
    </div>

    <!-- 外部系统推荐接口测试模态框（POST /api/v1/recommendations/batch） -->
    <div
      v-if="apiTestModalOpen"
      class="api-modal-mask"
      role="dialog"
      aria-modal="true"
      @click.self="closeApiTestModal"
    >
      <div class="api-modal-panel" @keydown.esc="closeApiTestModal">
        <div class="api-modal-head">
          <div>
            <h2>外部系统推荐接口测试</h2>
            <p class="api-harness-desc">
              <code>POST /api/v1/recommendations/batch</code> · 直接粘贴一户或多户家庭信息，随文本附带“家庭编号：XXX”将按该编号匹配，未填编号将自动生成自定义编号，并按「智能帮扶计划推荐表」大类样式输出。
            </p>
          </div>
          <button
            type="button"
            class="drawer-close"
            aria-label="关闭外部接口测试窗口"
            @click="closeApiTestModal"
          >
            ✕
          </button>
        </div>

        <div class="api-modal-body">
          <div class="api-harness-head">
            <label class="api-textarea-label" for="apiBatchTextarea">
              家庭信息输入（支持单户或多户一起输入）
            </label>
            <div class="api-quick-actions">
              <button type="button" class="light-btn" @click="fillApiSingleSample">
                填入莲花县真实样本
              </button>
              <button type="button" class="light-btn" @click="fillApiMultiSample">
                填入多户混合示例
              </button>
              <button type="button" class="light-btn" @click="apiTestBatchText = ''">
                清空
              </button>
            </div>
          </div>

          <textarea
            id="apiBatchTextarea"
            v-model="apiTestBatchText"
            class="api-family-textarea"
            rows="10"
            placeholder="支持直接粘贴一户或多户家庭信息。可选在每户前附带“家庭编号：FAM_001”，不写编号则自动生成 FAM_AUTO_001、FAM_AUTO_002 等。多户可用“家庭编号：…”、“一、家庭基本情况”或 --- 分隔。"
          ></textarea>

          <div class="api-run-bar">
            <button
              type="button"
              class="primary-btn"
              :disabled="apiTestRunning"
              @click="runApiHarnessTest"
            >
              {{ apiTestRunning ? '正在调用推荐接口...' : '调用接口生成推荐表' }}
            </button>
            <label class="api-checkbox-label">
              <input v-model="apiTestIncludeLeads" type="checkbox" />
              <span>附带待核验政策线索（不勾选则输出已满足及已纳入规则评估的措施）</span>
            </label>
            <span v-if="apiTestDurationMs !== null" class="pill blue" style="margin-left: auto">
              接口耗时 {{ apiTestDurationMs }} ms
            </span>
          </div>

          <details class="dev-json-box">
            <summary>查看 / 复制标准接口请求报文与原始返回 JSON</summary>
            <div class="dev-json-content">
              <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px">
                <strong>请求 JSON（POST /api/v1/recommendations/batch）</strong>
                <button type="button" class="light-btn" @click="copyApiRequestJson">复制请求 JSON</button>
              </div>
              <pre class="dev-json-pre">{{ formattedApiRequestPayload }}</pre>
              <template v-if="apiTestResult">
                <strong style="display: block; margin: 12px 0 6px">接口原始返回 JSON（精简预览）</strong>
                <pre class="dev-json-pre">{{ formattedApiResponsePreview }}</pre>
              </template>
            </div>
          </details>

          <div v-if="apiTestResult" class="api-result-wrap">
            <div class="api-result-summary">
              <span class="pill" :class="apiTestResult.code === 0 ? '' : 'gold'">
                接口状态 code={{ apiTestResult.code }}（{{ apiTestResult.status_label }}）
              </span>
              <span class="pill blue">共识别 {{ apiTestResult.total_families }} 户</span>
              <span class="pill">有效生成推荐表 {{ apiTestResult.matched_families }} 户</span>
              <span v-if="apiTestResult.invalid_families" class="pill gold">
                非家庭信息空表驳回 {{ apiTestResult.invalid_families }} 户 (4001)
              </span>
              <span class="pill gray">
                内存快照已释放：{{ apiTestResult.memory_released ? '是' : '否' }}
              </span>
            </div>

            <div
              v-for="res in apiTestResult.results"
              :key="res.family_id"
              class="api-family-result-card"
            >
              <p v-if="res.attribution" class="answer-lead">{{ res.attribution }}</p>
              <FamilyRecommendationsTable
                :compact="true"
                :family-title="res.family_id"
                :family-groups="res.status_code === 0 ? [mapBatchResultToGroup(res)] : []"
                :coverage-gaps="res.coverage_gaps || []"
                :invalid-result-code="res.status_code !== 0 ? res.status_code : undefined"
                :invalid-message="res.status_code !== 0 ? res.message : undefined"
                @open-policy="openPolicyDrawer"
              />
            </div>
          </div>
        </div>
      </div>
    </div>

    <dialog ref="rebuildDialog" class="rebuild-dialog" @close="rebuildTarget = null">
      <form v-if="rebuildTarget" @submit.prevent="confirmRebuild">
        <h2>{{ rebuildTarget.mode === 'switch' ? '切换嵌入模型？' : '重建政策向量库？' }}</h2>
        <p v-if="rebuildTarget.mode === 'switch'">
          从 <strong>{{ rebuildTarget.currentDimension }} 维</strong> 切换到「{{ rebuildTarget.nickname }}」的 <strong>{{ rebuildTarget.dimension }} 维</strong>，需要为 {{ embeddingIndex.total.toLocaleString() }} 条政策重建向量库。
        </p>
        <p v-else>
          将为「{{ rebuildTarget.nickname }}」（<strong>{{ rebuildTarget.dimension }} 维</strong>）重新计算全部 <strong>{{ embeddingIndex.total.toLocaleString() }}</strong> 条政策的向量索引并执行自检校验，完成后自动启用该索引。
        </p>
        <p>{{ rebuildTarget.mode === 'switch' ? '确认后自动重建，完成后启用新模型。期间可以继续使用工作台。' : '重建过程中可继续正常使用工作台，校验通过后生效。' }}</p>
        <div class="settings-actions">
          <button type="button" class="light-btn" @click="rebuildDialog?.close()" autofocus>取消</button>
          <button type="submit" class="primary-btn" :disabled="modelBusy">
            {{ rebuildTarget.mode === 'switch' ? '确认切换并重建' : '确认重建向量库' }}
          </button>
        </div>
      </form>
    </dialog>

    <aside v-if="rebuild.state === 'running' || (rebuild.state === 'failed' && !rebuildDismissed)" class="rebuild-monitor">
      <div>
        <strong>{{ rebuild.state === 'failed' ? '政策向量重建失败' : '正在重建政策向量' }}</strong>
        <span>{{ rebuild.nickname }}</span>
      </div>
      <template v-if="rebuild.state === 'running'">
        <progress :value="rebuild.total ? rebuild.completed : undefined" :max="rebuild.total || 1" aria-label="向量重建进度"></progress>
        <span class="rebuild-count" aria-live="polite">{{ rebuild.total ? `${rebuild.completed.toLocaleString()} / ${rebuild.total.toLocaleString()} 条` : '正在准备政策数据' }}</span>
      </template>
      <p v-else>{{ rebuild.message }}</p>
      <div class="settings-actions">
        <button class="light-btn" @click="openEmbeddingSettings">查看向量库</button>
        <button v-if="rebuild.state === 'failed'" class="light-btn" @click="rebuildDismissed = true">关闭</button>
      </div>
    </aside>

    <!-- 政策原始文件在线预览弹窗 -->
    <PolicyFilePreviewModal
      :open="filePreviewOpen"
      :file="filePreviewTarget"
      @close="filePreviewOpen = false"
    />

    <!-- 全局轻提示 Toast -->
    <div class="toast" :class="{ show: toastVisible }" role="status">
      {{ toastMessage }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, nextTick } from 'vue'
import { api, setAuthToken, setUnauthorizedHandler, type AuthUserProfile } from './api/client'
import AuthView from './components/AuthView.vue'
import AdminManagementPanels from './components/AdminManagementPanels.vue'
import FamilyRecommendationsTable from './components/FamilyRecommendationsTable.vue'
import PolicyFilePreviewModal from './components/PolicyFilePreviewModal.vue'
import { renderMarkdown } from './utils/markdown'

function isHouseholdPendingField(s: string): boolean {
  return /^(?:困难\/帮扶身份认定|是否具备「|家庭所|房屋危险等级|现有住房套数|正式危房鉴定|住房是否因灾|是否已核实属于该措施规定的农村低收入住房保障对象|具体医疗费用支出|具体种植\/养殖品种|整户)/u.test(
    s,
  )
}

function formatPendingVerifyText(fields?: string[], beneficiaries?: Array<{ role_name?: string }>): string {
  const cleaned = Array.from(
    new Set(
      (fields || [])
        .map((f) =>
          String(f || '')
            .replace(/^[^：:]{2,16}[（(][^）)]+[）)]\s*[：:]\s*/u, '')
            .replace(/^满足任一条件[：:]\s*/u, '是否符合以下任一条件（')
            .replace(/^待核实/u, '')
            .trim(),
        )
        .map((s) => (s.startsWith('是否符合以下任一条件（') && !s.endsWith('）') ? `${s}）` : s))
        .filter(Boolean),
    ),
  )
  if (!cleaned.length) return ''
  const names = Array.from(
    new Set((beneficiaries || []).map((b) => String(b?.role_name || '').trim()).filter(Boolean)),
  )
    .filter((n) => n !== '整户')
    .join('、')
  const hhFields = cleaned.filter((s) => isHouseholdPendingField(s))
  const memFields = cleaned.filter((s) => !isHouseholdPendingField(s))
  if (names) {
    if (memFields.length && hhFields.length) {
      return `${names}需核验${memFields.join('、')}，且本户需核验${hhFields.join('、')}。`
    }
    if (memFields.length) {
      return `${names}需核验${memFields.join('、')}。`
    }
    return `${names}申领需核验本户${hhFields.join('、')}。`
  }
  return `本户需核验${cleaned.join('、')}。`
}

type PageKey = 'agent' | 'recommend' | 'library' | 'imports' | 'review' | 'history'

const pageNames: Record<PageKey, string> = {
  agent: '智能对话',
  recommend: '帮扶推荐',
  library: '政策资料库',
  imports: '文件导入',
  review: '政策校核',
  history: '会话历史',
}

const authChecked = ref(false)
const currentUser = ref<AuthUserProfile | null>(null)
const isAdmin = computed(() => currentUser.value?.role === 'admin')

const filePreviewOpen = ref(false)
const filePreviewTarget = ref<{ file_id: string; name: string; size: number } | null>(null)
function openFilePreview(file: { file_id: string; name: string; size: number }) {
  filePreviewTarget.value = file
  filePreviewOpen.value = true
}

// 前端轻量缓存：避免点击左侧菜单和切换历史会话时重复阻塞等待网络
const conversationDetailCache = new Map<string, any>()
const tabLoadedAt: Record<string, number> = {}
const TAB_FRESH_MS = 20_000
let catalogSearchTimer: ReturnType<typeof setTimeout> | undefined
let catalogRequestSeq = 0

function markTabFresh(key: string) {
  tabLoadedAt[key] = Date.now()
}
function isTabFresh(key: string): boolean {
  return Date.now() - (tabLoadedAt[key] || 0) < TAB_FRESH_MS
}
function invalidateTabCache(...keys: string[]) {
  for (const k of keys) delete tabLoadedAt[k]
}

function resetWorkspaceStateForAccountSwitch() {
  clearTimeout(rebuildTimer)
  clearTimeout(catalogSearchTimer)
  settingsModalOpen.value = false
  drawerOpen.value = false
  filePreviewOpen.value = false
  filePreviewTarget.value = null
  conversationDetailCache.clear()
  for (const k of Object.keys(tabLoadedAt)) delete tabLoadedAt[k]
  conversations.value = []
  activeSessionId.value = ''
  activeAgentSessionId.value = ''
  chatMessages.value = []
  agentMessages.value = []
  selectedHistoryId.value = ''
  reviewQueue.value = []
  importJobs.value = []
  writeStorage(STORAGE_KEY_REC_SESSION, '')
  writeStorage(STORAGE_KEY_AGT_SESSION, '')
}

async function initWorkspaceForCurrentUser() {
  if (!currentUser.value) return
  if (isAdmin.value) {
    await loadModelProfiles()
    void refreshRebuild()
  }
  await loadCatalogMeasures(1)
  await loadConversationsList()
  const savedPage = readStorage(STORAGE_KEY_PAGE) as PageKey | ''
  const forbiddenForUser = !isAdmin.value && (savedPage === 'imports' || savedPage === 'review')
  const initialMode: 'agent' | 'recommend' = !forbiddenForUser && savedPage === 'recommend' ? 'recommend' : 'agent'
  currentPage.value = initialMode
  const targetConv = pickPreferredConversation(initialMode)
  if (targetConv) {
    await loadConversation(targetConv.session_id)
  } else {
    await startNewConversation(initialMode)
  }
}

async function handleAuthenticated(user: AuthUserProfile) {
  resetWorkspaceStateForAccountSwitch()
  currentUser.value = user
  authChecked.value = true
  await initWorkspaceForCurrentUser()
  showToast(`欢迎回来，${user.display_name}（${user.role === 'admin' ? '管理员' : '普通账号'}）`)
}

async function handleLogout() {
  try {
    await api.authLogout()
  } catch {
    // 忽略退出时网络错误，本地立即清空状态
  }
  setAuthToken('')
  resetWorkspaceStateForAccountSwitch()
  currentUser.value = null
  showToast('已安全退出登录')
}

const currentPage = ref<PageKey>('agent')
const libraryView = ref<'measures' | 'files'>('measures')
const settingsSection = ref<'account' | 'models' | 'users' | 'api-clients'>('account')
const settingsTab = ref<'chat' | 'embedding' | 'reranker' | 'memory'>('chat')
const settingsModalOpen = ref(false)
function switchSettingsSection(section: 'account' | 'models' | 'users' | 'api-clients') {
  if (!isAdmin.value && section !== 'account') {
    settingsSection.value = 'account'
    return
  }
  settingsSection.value = section
  if (section === 'models') {
    void loadModelProfiles()
  }
}
function openSettings(section?: 'account' | 'models' | 'users' | 'api-clients') {
  const target = section || 'account'
  switchSettingsSection(target)
  settingsModalOpen.value = true
}
function closeSettings() {
  settingsModalOpen.value = false
}

// Toast 状态
const toastMessage = ref('')
const toastVisible = ref(false)
let toastTimer: any = null
function showToast(msg: string) {
  toastMessage.value = msg
  toastVisible.value = true
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toastVisible.value = false
  }, 3200)
}

const formatNum = (n: number) => Math.max(0, Math.round(n || 0)).toLocaleString('en-US')

// 政策资料库状态
const catalogMeasures = ref<any[]>([])
const catalogTotal = ref(0)
const catalogPage = ref(1)
const availableCategories = ref<string[]>([])
const catalogMetrics = ref({
  total_measures: 0,
  total_files: 0,
  auto_activated_rules: 0,
  human_approved_rules: 0,
})
const catalogFilter = ref({
  q: '',
  category: '',
  status: '',
})
const policyFiles = ref<any[]>([])

// 导入页面状态
const isDragging = ref(false)
const uploading = ref(false)
const fileInputRef = ref<HTMLInputElement | null>(null)
// 单次导入固定按最大行数解析，无需用户手动调节
const importMaxRows = 10000
const importJobs = ref<any[]>([])

// 政策校核状态
const reviewFilterStatus = ref<'PENDING_REVIEW' | 'APPROVED'>('PENDING_REVIEW')
const reviewQueue = ref<any[]>([])
const reviewCounts = ref({ pending: 0, approved: 0, total: 0 })
const approvingAll = ref(false)
const activeReviewIndex = ref(0)
const reviewTitleText = ref('')
const reviewDraftText = ref('')
const reviewAmountText = ref('')
const reviewRegionText = ref('')
const reviewSaving = ref(false)
const currentReviewItem = computed(() => reviewQueue.value[activeReviewIndex.value] || null)

// 会话与聊天状态（帮扶推荐 + 智能对话独立隔离）
const activeSessionId = ref('')
const chatMessages = ref<any[]>([])
const chatInput = ref('')
const sendingChat = ref(false)
let chatRequest: AbortController | undefined
let conversationChange = 0
const focusedMeasureId = ref<string | undefined>(undefined)
const focusedMeasureTitle = ref('')
const threadScrollRef = ref<HTMLElement | null>(null)

const activeAgentSessionId = ref('')
const agentMessages = ref<any[]>([])
const agentInput = ref('')
const sendingAgent = ref(false)
let agentRequest: AbortController | undefined
const agentFocusedMeasureId = ref<string | undefined>(undefined)
const agentFocusedMeasureTitle = ref('')
const agentScrollRef = ref<HTMLElement | null>(null)

const contextPopoverOpen = ref(false)
const defaultContextUsage = {
  limit: 32768,
  used: 540,
  output_reserved: 3072,
  input_available: 29156,
  compression_threshold: 75,
  compress_count: 0,
}
const contextUsage = ref({ ...defaultContextUsage })
const agentContextUsage = ref({ ...defaultContextUsage })

const REAL_LIANHUA_SAMPLE_TEXT = `一、家庭基本情况：
萍乡市莲花县荷塘乡双岭村村民，1 人。
刘某，户主，60 岁，患慢性肾衰竭，每周要往返医院透析 2-3 次，身体极度虚弱，完全无法劳作，行动不便，身边无直系亲属照料，日常起居、就医都依靠邻里临时帮扶，年度后续医疗费用 7100 元 / 年，无劳动力，未就业。
二、“三保障” 和饮水安全：
1. 义务教育：不存在义务教育阶段失学或辍学学生。
2. 住房保障：住房类型为自建房，房屋狭小简陋，采光差，屋内设施破旧。
3. 基本医疗：整户共 1 人，其中 1 人已参加城乡居民医疗保险（含职工医保），0 人未参加城乡居民医疗保险（含职工医保）。
4. 安全饮水：饮水取水方式为：山泉水，水质达标，不存在饮水安全问题。
三、家庭收入和刚性支出：
家庭年收入 14853.62 元，家庭人均收入 14853.62 元。具体组成：
1. 工资性收入：总收入 0.00 元。
2. 生产经营性收入：总收入 3600 元，总支出 2000 元，净收入 1600 元。
3. 转移性收入：总收入 13253.62 元，其中：养老金或离退休金 4843.62 元；其他转移性收入 210 元；其他转移性收入 290 元；其他转移性收入 330 元；低保金 7580 元。
4. 财产性收入：总收入 0 元。
5. 刚性支出：总金额 7100.00 元，其中：医疗 7100 元。
四、突出困难和自主应对能力：
家庭突出困难为因病，孤身一人无亲人照看，收入来源单一微薄，透析治疗费用高，病情随时可能加重，一旦突发状况无人照料，没有兜底依靠；有自主应对能力，家庭成员中无公职人员，无商品房或门面，未持有汽车，存款金额范围为 0-5（含）万元，非共同生活法定赡养义务人有赡养能力，其他自主应对能力相关情况为无。`

const REAL_MULTI_BATCH_SAMPLE_TEXT = `家庭编号：FAM_LH_LIU_001
${REAL_LIANHUA_SAMPLE_TEXT}

---
家在萍乡市莲花县，是脱贫户，家庭3人，老人患有慢性病需长期看病，家中一名孩子在读高中。

---
家庭编号：FAM_NOISE_TEST
今天天气真好，给我讲个笑话吧。`

// 外部系统推荐接口测试弹窗状态（单文本框支持多户同时输入，自动提取/生成 family_id）
const apiTestModalOpen = ref(false)
const apiTestBatchText = ref(REAL_LIANHUA_SAMPLE_TEXT)
const apiTestIncludeLeads = ref(false)
const apiTestRunning = ref(false)
const apiTestResult = ref<any | null>(null)
const apiTestDurationMs = ref<number | null>(null)

const apiRequestPayloadObj = computed(() => ({
  request_id: 'EXT_BATCH_TEST_001',
  include_unverified_leads: apiTestIncludeLeads.value,
  household_info: apiTestBatchText.value,
}))
const formattedApiRequestPayload = computed(() =>
  JSON.stringify(apiRequestPayloadObj.value, null, 2),
)
const formattedApiResponsePreview = computed(() => {
  if (!apiTestResult.value) return ''
  const preview = {
    code: apiTestResult.value.code,
    status_label: apiTestResult.value.status_label,
    total_families: apiTestResult.value.total_families,
    matched_families: apiTestResult.value.matched_families,
    invalid_families: apiTestResult.value.invalid_families,
    memory_released: apiTestResult.value.memory_released,
    results: (apiTestResult.value.results || []).map((r: any) => ({
      family_id: r.family_id,
      status_code: r.status_code,
      status_label: r.status_label,
      policy_count: r.policy_count,
      recommendation_table: (r.recommendation_table || []).map((row: any) => ({
        seq: row.seq,
        category: row.category,
        measure_title: row.measure_title,
        region_text: row.region_text,
        amount_display: row.amount_display,
        eligibility_label: row.eligibility_label,
      })),
    })),
  }
  return JSON.stringify(preview, null, 2)
})

const conversations = ref<any[]>([])
const historySearch = ref('')
const selectedHistoryId = ref('')
const historyConversations = computed(() => {
  const query = historySearch.value.trim().toLowerCase()
  return conversations.value.filter(conv =>
    !query || [conv.title, conv.summary_text].some(value => value?.toLowerCase().includes(query))
  )
})
const selectedHistoryConv = computed(() =>
  historyConversations.value.find(conv => conv.session_id === selectedHistoryId.value)
  ?? historyConversations.value[0]
)
let conversationListRequest = 0

// 右侧详情抽屉状态
const drawerOpen = ref(false)
const activePolicyDetail = ref<any | null>(null)
const rawFieldsMode = ref<'none' | 'business' | 'all39'>('business')

// 模型配置状态
const modelProfiles = ref<Record<string, any>>({})
const modelOptions = ref<any[]>([])
const modelBusy = ref(false)
const embeddingIndex = ref({ indexed: 0, total: 0 })
const modelSectionNames = { chat: '对话模型', embedding: '嵌入模型', reranker: '重排模型' }
const modelSectionDescriptions = {
  chat: '识别咨询主题，驱动「知策政策顾问智能体」问答与分析。',
  embedding: '生成政策向量，查找语义相关的政策。',
  reranker: '按相关性重新排列候选政策。',
}
const rebuild = ref({ state: 'idle', completed: 0, total: 0, nickname: '', message: '' })
const rebuildDismissed = ref(false)
const rebuildDialog = ref<HTMLDialogElement>()
const rebuildTarget = ref<{ id: string; nickname: string; dimension: number; currentDimension: number; mode: 'switch' | 'rebuild' } | null>(null)
const currentEmbeddingDimension = computed(() => modelProfiles.value.embedding?.capability_json?.dimensions)
let rebuildTimer: ReturnType<typeof setTimeout> | undefined
const formMemory = ref({ context_limit: 32768, max_output_tokens: 2048, compression_threshold: 75 })

// 实时计算当前激活视图（帮扶推荐 / 智能对话）的 Token 预算
const activeContextUsage = computed(() =>
  currentPage.value === 'agent' ? agentContextUsage.value : contextUsage.value,
)
const estimatedDraftTokens = computed(() => {
  const t = (currentPage.value === 'agent' ? agentInput.value : chatInput.value).trim()
  return t ? Math.round(t.length * 1.15 + 16) : 0
})
const projectedUsedTokens = computed(() => activeContextUsage.value.used + estimatedDraftTokens.value)
const projectedFreeTokens = computed(() =>
  Math.max(
    0,
    activeContextUsage.value.limit - projectedUsedTokens.value - activeContextUsage.value.output_reserved
  )
)
const tokenPercent = computed(() =>
  Math.min(100, Math.round((projectedUsedTokens.value / Math.max(1, activeContextUsage.value.limit)) * 100))
)
// 输入框底部 Token 指示器：以紧凑单位展示剩余可用上下文
const compactTokens = (n: number) => {
  const value = Math.max(0, Math.round(n || 0))
  if (value >= 1000000) return `${(value / 1000000).toFixed(1).replace(/\.0$/, '')}m`
  if (value >= 1000) return `${Math.round(value / 1000)}k`
  return String(value)
}

const STORAGE_KEY_PAGE = 'zhice:last_page'
const STORAGE_KEY_REC_SESSION = 'zhice:last_recommend_session_id'
const STORAGE_KEY_AGT_SESSION = 'zhice:last_agent_session_id'

function readStorage(key: string): string {
  try {
    return window.localStorage.getItem(key) || ''
  } catch {
    return ''
  }
}

function writeStorage(key: string, val: string) {
  try {
    if (val) window.localStorage.setItem(key, val)
    else window.localStorage.removeItem(key)
  } catch {
    // 忽略隐私模式下 localStorage 不可用的异常
  }
}

function pickPreferredConversation(mode: 'agent' | 'recommend') {
  const isTarget = (c: any) =>
    mode === 'agent'
      ? c.mode === 'agent' || c.session_id?.startsWith('AGT_')
      : c.mode !== 'agent' && !c.session_id?.startsWith('AGT_')
  const savedId = readStorage(mode === 'agent' ? STORAGE_KEY_AGT_SESSION : STORAGE_KEY_REC_SESSION)
  if (savedId) {
    const saved = conversations.value.find(c => c.session_id === savedId && isTarget(c))
    if (saved) return saved
  }
  const withMsgs = conversations.value.find(c => isTarget(c) && (c.message_count ?? 0) > 0)
  return withMsgs || conversations.value.find(isTarget)
}

// 页面切换（立即切页渲染，按需后台刷新，避免点击左侧功能卡顿）
async function switchPage(page: PageKey) {
  if (!isAdmin.value && (page === 'imports' || page === 'review')) {
    showToast('当前账号为普通账号，无权访问系统导入或校核管理功能。')
    return
  }
  currentPage.value = page
  writeStorage(STORAGE_KEY_PAGE, page)
  contextPopoverOpen.value = false
  if (page === 'agent' && !activeAgentSessionId.value) {
    const existingAgent = pickPreferredConversation('agent')
    if (existingAgent) {
      void loadConversation(existingAgent.session_id)
    } else {
      void startNewConversation('agent')
    }
  } else if (page === 'recommend' && !activeSessionId.value) {
    const existingRec = pickPreferredConversation('recommend')
    if (existingRec) {
      void loadConversation(existingRec.session_id)
    } else {
      void startNewConversation('recommend')
    }
  } else if (page === 'library') {
    if (!catalogMeasures.value.length || !isTabFresh('library')) {
      void loadCatalogMeasures(catalogPage.value || 1)
    }
    if (!policyFiles.value.length || !isTabFresh('files')) {
      void loadPolicyFiles()
    }
  } else if (page === 'imports') {
    if (!importJobs.value.length || !isTabFresh('imports')) {
      void loadImportJobs()
    }
  } else if (page === 'review') {
    if (!isTabFresh('review')) {
      void loadReviewQueue()
    }
  } else if (page === 'history') {
    if (!conversations.value.length || !isTabFresh('history')) {
      void loadConversationsList()
    }
  }
}

function scheduleCatalogSearch() {
  clearTimeout(catalogSearchTimer)
  catalogSearchTimer = setTimeout(() => {
    void loadCatalogMeasures(1)
  }, 240)
}

// 加载政策资料库
async function loadCatalogMeasures(page = 1) {
  const seq = ++catalogRequestSeq
  catalogPage.value = page
  try {
    const res = await api.getPolicyMeasures({
      q: catalogFilter.value.q,
      category: catalogFilter.value.category,
      status: catalogFilter.value.status,
      page,
    })
    if (seq !== catalogRequestSeq) return
    catalogMeasures.value = res.items || []
    catalogTotal.value = res.total || 0
    if (res.metrics) catalogMetrics.value = res.metrics
    if (res.categories) availableCategories.value = res.categories
    markTabFresh('library')
  } catch (e: any) {
    if (seq === catalogRequestSeq) showToast(e.message)
  }
}

let policyFilesRequestSeq = 0

async function loadPolicyFiles() {
  const seq = ++policyFilesRequestSeq
  try {
    const res = await api.getPolicyFiles()
    if (seq !== policyFilesRequestSeq) return  // 丢弃过期响应，避免并发加载造成列表反复跳动。
    policyFiles.value = res.items || []
    markTabFresh('files')
  } catch (e: any) {
    if (seq === policyFilesRequestSeq) showToast(e.message)
  }
}

const deletingFileIds = ref<Set<string>>(new Set())

function isDeletingFile(fileId: string): boolean {
  return deletingFileIds.value.has(fileId)
}

async function handleDeleteFile(fileId: string, fileName = '') {
  // 防重复点击：删除请求进行中时忽略同一文件的再次点击，避免重复请求与界面反复跳动。
  if (deletingFileIds.value.has(fileId)) return
  const label = fileName ? `「${fileName}」` : '该文件'
  if (!window.confirm(`确认删除${label}及其关联的政策条目？此操作不可撤销。`)) return
  deletingFileIds.value = new Set(deletingFileIds.value).add(fileId)
  showToast('正在删除，请稍候…')
  try {
    await api.deletePolicyFile(fileId)
    drawerOpen.value = false
    invalidateTabCache('library', 'files', 'review', 'imports')
    // 先刷新列表再提示，避免用户看到“已删除”但列表未更新、误以为没反应。
    await loadPolicyFiles()
    showToast('已删除该文件及其关联的政策条目')
    await loadCatalogMeasures(1)
    void loadModelProfiles()
  } catch (e: any) {
    showToast(e.message || '删除失败，请重试')
  } finally {
    const next = new Set(deletingFileIds.value)
    next.delete(fileId)
    deletingFileIds.value = next
  }
}

// 文件导入操作
async function loadImportJobs() {
  try {
    const res = await api.getImportJobs()
    importJobs.value = res.items || []
    markTabFresh('imports')
  } catch (e: any) {
    showToast(e.message)
  }
}

function triggerFilePicker() {
  fileInputRef.value?.click()
}

async function handleFileSelect(e: Event) {
  const input = e.target as HTMLInputElement
  if (!input.files || input.files.length === 0) return
  await uploadFiles(Array.from(input.files))
  input.value = ''
}

async function handleFileDrop(e: DragEvent) {
  isDragging.value = false
  if (!e.dataTransfer?.files || e.dataTransfer.files.length === 0) return
  await uploadFiles(Array.from(e.dataTransfer.files))
}

async function uploadFiles(files: File[]) {
  uploading.value = true
  try {
    showToast(`正在上传并解析 ${files.length} 份政策文件，自动识别有效业务字段...`)
    const res = await api.uploadPolicyFiles(files, importMaxRows)
    const count = res.jobs?.reduce((acc, j) => acc + (j.counts?.extracted_measures || 0), 0) || 0
    showToast(`导入成功，文件累计入库 ${count} 条政策措施。`)
    await loadImportJobs()
    await loadCatalogMeasures(1)
    await loadReviewQueue()
  } catch (e: any) {
    showToast(e.message)
  } finally {
    uploading.value = false
  }
}


// 政策校核工作台
async function loadReviewQueue(status: 'PENDING_REVIEW' | 'APPROVED' = reviewFilterStatus.value) {
  reviewFilterStatus.value = status
  try {
    const res = await api.getReviewQueue(status)
    reviewQueue.value = res.items || []
    reviewCounts.value = res.counts || {
      pending: status === 'PENDING_REVIEW' ? reviewQueue.value.length : 0,
      approved: status === 'APPROVED' ? reviewQueue.value.length : 0,
      total: reviewQueue.value.length,
    }
    if (reviewQueue.value.length > 0) {
      selectReviewItem(0)
    } else {
      activeReviewIndex.value = 0
      reviewTitleText.value = ''
      reviewDraftText.value = ''
      reviewAmountText.value = ''
      reviewRegionText.value = ''
    }
    markTabFresh('review')
  } catch (e: any) {
    showToast(e.message)
  }
}

function selectReviewItem(idx: number) {
  activeReviewIndex.value = idx
  const item = reviewQueue.value[idx]
  if (item) {
    reviewTitleText.value = item.title || ''
    reviewDraftText.value = item.conditions_text || ''
    reviewAmountText.value = item.amount_display || ''
    reviewRegionText.value = item.region_text || ''
  }
}

async function saveReview(action: 'SAVE_DRAFT' | 'APPROVE_PUBLISH') {
  const item = currentReviewItem.value
  if (!item || reviewSaving.value) return
  reviewSaving.value = true
  try {
    const res = await api.submitReviewUpdate(item.version_id, {
      rule_version_id: item.rule_version_id,
      title: reviewTitleText.value,
      conditions_text: reviewDraftText.value,
      amount_display: reviewAmountText.value,
      region_text: reviewRegionText.value,
      action,
    })
    showToast(res.message)
    await loadReviewQueue(reviewFilterStatus.value)
    await loadCatalogMeasures(catalogPage.value)
  } catch (e: any) {
    showToast(e.message)
  } finally {
    reviewSaving.value = false
  }
}

async function approveAllReview() {
  if (reviewCounts.value.pending === 0 || approvingAll.value) return
  if (
    !window.confirm(
      `确定将全部 ${reviewCounts.value.pending} 条待校核政策规则按当前默认条件一键审批签发？`,
    )
  ) {
    return
  }
  approvingAll.value = true
  try {
    const res = await api.approveAllReviewItems()
    showToast(res.message)
    await loadReviewQueue(reviewFilterStatus.value)
    await loadCatalogMeasures(catalogPage.value)
  } catch (e: any) {
    showToast(e.message)
  } finally {
    approvingAll.value = false
  }
}

// 帮扶推荐 & 智能对话共享控制
async function startNewConversation(mode: 'recommend' | 'agent' | Event = 'recommend') {
  const resolvedMode: 'recommend' | 'agent' = mode === 'agent' ? 'agent' : 'recommend'
  const change = ++conversationChange
  contextPopoverOpen.value = false
  drawerOpen.value = false
  activePolicyDetail.value = null

  if (resolvedMode === 'agent') {
    agentRequest?.abort()
    agentRequest = undefined
    sendingAgent.value = false
    activeAgentSessionId.value = ''
    agentMessages.value = []
    agentInput.value = ''
    agentContextUsage.value = { ...defaultContextUsage }
    agentFocusedMeasureId.value = undefined
    agentFocusedMeasureTitle.value = ''
    currentPage.value = 'agent'
  } else {
    chatRequest?.abort()
    chatRequest = undefined
    sendingChat.value = false
    activeSessionId.value = ''
    chatMessages.value = []
    chatInput.value = ''
    contextUsage.value = { ...defaultContextUsage }
    focusedMeasureId.value = undefined
    focusedMeasureTitle.value = ''
    currentPage.value = 'recommend'
  }

  try {
    const res = await api.createConversation(resolvedMode)
    if (change !== conversationChange) return
    if (resolvedMode === 'agent') {
      activeAgentSessionId.value = res.session_id
      writeStorage(STORAGE_KEY_AGT_SESSION, res.session_id)
      writeStorage(STORAGE_KEY_PAGE, 'agent')
      agentMessages.value = []
      if (res.context_usage) agentContextUsage.value = res.context_usage
      agentFocusedMeasureId.value = undefined
      agentFocusedMeasureTitle.value = ''
    } else {
      activeSessionId.value = res.session_id
      writeStorage(STORAGE_KEY_REC_SESSION, res.session_id)
      writeStorage(STORAGE_KEY_PAGE, 'recommend')
      chatMessages.value = []
      if (res.context_usage) contextUsage.value = res.context_usage
      focusedMeasureId.value = undefined
      focusedMeasureTitle.value = ''
    }
    await loadConversationsList()
  } catch (e: any) {
    showToast(e.message)
  }
}

async function loadConversationsList() {
  const request = ++conversationListRequest
  try {
    const res = await api.getConversations()
    if (request === conversationListRequest) {
      conversations.value = res.items || []
      markTabFresh('history')
    }
  } catch (e: any) {
    showToast(e.message)
  }
}

function applyLoadedConversation(res: any, sessionId: string) {
  const isAgent = res.mode === 'agent' || sessionId.startsWith('AGT_')
  if (isAgent) {
    agentRequest?.abort()
    agentRequest = undefined
    sendingAgent.value = false
    agentInput.value = ''
    agentFocusedMeasureId.value = undefined
    agentFocusedMeasureTitle.value = ''
    activeAgentSessionId.value = res.session_id
    writeStorage(STORAGE_KEY_AGT_SESSION, res.session_id)
    writeStorage(STORAGE_KEY_PAGE, 'agent')
    agentMessages.value = res.messages || []
    if (res.context_usage) agentContextUsage.value = res.context_usage
    currentPage.value = 'agent'
  } else {
    chatRequest?.abort()
    chatRequest = undefined
    sendingChat.value = false
    chatInput.value = ''
    focusedMeasureId.value = undefined
    focusedMeasureTitle.value = ''
    activeSessionId.value = res.session_id
    writeStorage(STORAGE_KEY_REC_SESSION, res.session_id)
    writeStorage(STORAGE_KEY_PAGE, 'recommend')
    chatMessages.value = res.messages || []
    if (res.context_usage) contextUsage.value = res.context_usage
    currentPage.value = 'recommend'
  }
  return isAgent
}

async function loadConversation(sessionId: string) {
  // 已停留在当前会话且缓存已加载时直接切页，零延迟响应
  const cached = conversationDetailCache.get(sessionId)
  if (
    cached &&
    ((sessionId === activeAgentSessionId.value && agentMessages.value.length > 0) ||
      (sessionId === activeSessionId.value && chatMessages.value.length > 0))
  ) {
    const isAgent = cached.mode === 'agent' || sessionId.startsWith('AGT_')
    currentPage.value = isAgent ? 'agent' : 'recommend'
    writeStorage(STORAGE_KEY_PAGE, currentPage.value)
    return
  }

  const change = ++conversationChange
  // 命中缓存先瞬时渲染，后台静默同步最新消息，避免点击历史会话卡顿
  if (cached) {
    const isAgentCached = applyLoadedConversation(cached, sessionId)
    void scrollToBottom(isAgentCached ? 'agent' : 'recommend')
  } else {
    const likelyAgent = sessionId.startsWith('AGT_')
    currentPage.value = likelyAgent ? 'agent' : 'recommend'
    writeStorage(STORAGE_KEY_PAGE, currentPage.value)
  }

  try {
    const res = await api.getConversationDetail(sessionId)
    if (change !== conversationChange) return
    conversationDetailCache.set(sessionId, res)
    // 若缓存已展示且消息条数与最新一条消息 ID 完全一致，则跳过重复 DOM 重绘
    const prevMsgs = cached?.messages || []
    const nextMsgs = res.messages || []
    const sameSnapshot =
      Boolean(cached) &&
      prevMsgs.length === nextMsgs.length &&
      (prevMsgs.length === 0 ||
        prevMsgs[prevMsgs.length - 1]?.message_id === nextMsgs[nextMsgs.length - 1]?.message_id)
    if (!sameSnapshot) {
      const isAgent = applyLoadedConversation(res, sessionId)
      await scrollToBottom(isAgent ? 'agent' : 'recommend')
    }
  } catch (e: any) {
    if (!cached) showToast(e.message)
  }
}

async function handleDeleteConversation(sessionId: string) {
  try {
    await api.deleteConversation(sessionId)
    conversationDetailCache.delete(sessionId)
    invalidateTabCache('history')
    showToast('已清除该会话及其临时事实与上下文记忆')
    await loadConversationsList()
    if (activeSessionId.value === sessionId) {
      await startNewConversation('recommend')
    } else if (activeAgentSessionId.value === sessionId) {
      await startNewConversation('agent')
    }
  } catch (e: any) {
    showToast(e.message)
  }
}

function fillRecommendPrompt(text: string) {
  chatInput.value = text
}

function fillAgentPrompt(text: string) {
  agentInput.value = text
}

async function streamIntoThread(options: {
  mode: 'recommend' | 'agent'
  sessionId: string
  text: string
  focusMeasureId?: string
  messagesRef: typeof chatMessages
  usageRef: typeof contextUsage
  sendingRef: typeof sendingChat
  getAbortRef: () => AbortController | undefined
  setAbortRef: (ctrl: AbortController | undefined) => void
  onFinishSuccess: () => void
  onUnavailable?: (text: string) => void
}) {
  const {
    mode,
    sessionId,
    text,
    focusMeasureId,
    messagesRef,
    usageRef,
    sendingRef,
    getAbortRef,
    setAbortRef,
    onFinishSuccess,
  } = options

  const request = new AbortController()
  setAbortRef(request)
  const responseId = `TEMP_A_${Date.now()}`
  sendingRef.value = true

  messagesRef.value.push({
    message_id: `TEMP_U_${Date.now()}`,
    role: 'user',
    message_type: 'TEXT',
    text,
  })
  messagesRef.value.push({
    message_id: responseId,
    role: 'assistant',
    message_type: 'TEXT',
    text: '',
    streaming: true,
    progress: ['正在连接后端'],
    structured_payload: { family_groups: [] },
  })
  await scrollToBottom(mode)

  const streamFn = mode === 'agent' ? api.streamAgentMessage : api.streamMessage
  const activeSessionGetter = () =>
    mode === 'agent' ? activeAgentSessionId.value : activeSessionId.value

  try {
    await streamFn(sessionId, text, focusMeasureId, request.signal, async event => {
      if (getAbortRef() !== request || activeSessionGetter() !== sessionId) return
      const message = messagesRef.value.find(item => item.message_id === responseId)
      if (!message) return
      if (event.type === 'progress') message.progress.push(event.data)
      if (event.type === 'text') {
        // 真流式：后端已按模型增量逐块推送，这里收到即追加，不再人为延时，
        // 避免密集块被打字机排队延迟，造成"文字一下涌出"的错觉。
        message.text += String(event.data)
        void scrollToBottom(mode)
      }
      if (event.type === 'group') message.structured_payload.family_groups.push(event.data)
      if (event.type === 'done') {
        const res = event.data
        message.message_id = res.message_id
        message.message_type = res.message_type
        message.text = res.text
        message.structured_payload = {
          result_code: res.result_code,
          error_code: res.error_code,
          match_task_id: res.match_task_id,
          reranker_mode: res.reranker_mode,
          family_groups: res.family_groups || [],
          ...(res.structured_payload || {}),
        }
        message.progress.push('处理完成')
        message.streaming = false
        if (res.context_usage) usageRef.value = res.context_usage
        if (res.structured_payload?.llm_mode === 'CHAT_MODEL_UNAVAILABLE' && options.onUnavailable) {
          options.onUnavailable(text)
        }
      }
      if (event.type === 'error') {
        message.streaming = false
        message.progress.push(event.data || '请求处理失败')
        showToast(event.data || '请求处理失败')
      }
      void scrollToBottom(mode)
    })
    if (getAbortRef() !== request) return
    conversationDetailCache.delete(sessionId)
    invalidateTabCache('history')
    onFinishSuccess()
    await loadConversationsList()
    await scrollToBottom(mode)
  } catch (e: any) {
    if (getAbortRef() === request) {
      const message = messagesRef.value.find(item => item.message_id === responseId)
      if (message) {
        message.streaming = false
        message.progress.push('处理未完成')
      }
      showToast(e.message)
    }
  } finally {
    if (getAbortRef() === request) {
      setAbortRef(undefined)
      sendingRef.value = false
    }
  }
}

async function handleSendChat() {
  const text = chatInput.value.trim()
  if (!text || sendingChat.value) return
  if (!activeSessionId.value) {
    await startNewConversation('recommend')
  }
  if (!activeSessionId.value || sendingChat.value) return
  chatInput.value = ''
  await streamIntoThread({
    mode: 'recommend',
    sessionId: activeSessionId.value,
    text,
    focusMeasureId: focusedMeasureId.value,
    messagesRef: chatMessages,
    usageRef: contextUsage,
    sendingRef: sendingChat,
    getAbortRef: () => chatRequest,
    setAbortRef: ctrl => { chatRequest = ctrl },
    onFinishSuccess: () => {
      focusedMeasureId.value = undefined
      focusedMeasureTitle.value = ''
    },
  })
}

async function handleSendAgent() {
  const text = agentInput.value.trim()
  if (!text || sendingAgent.value) return
  if (!activeAgentSessionId.value) {
    await startNewConversation('agent')
  }
  if (!activeAgentSessionId.value || sendingAgent.value) return
  agentInput.value = ''
  await streamIntoThread({
    mode: 'agent',
    sessionId: activeAgentSessionId.value,
    text,
    focusMeasureId: agentFocusedMeasureId.value,
    messagesRef: agentMessages,
    usageRef: agentContextUsage,
    sendingRef: sendingAgent,
    getAbortRef: () => agentRequest,
    setAbortRef: ctrl => { agentRequest = ctrl },
    onFinishSuccess: () => {
      agentFocusedMeasureId.value = undefined
      agentFocusedMeasureTitle.value = ''
    },
    onUnavailable: (raw: string) => {
      if (!agentInput.value) agentInput.value = raw
    },
  })
}

async function triggerManualCompress() {
  const isAgent = currentPage.value === 'agent'
  const targetSession = isAgent ? activeAgentSessionId.value : activeSessionId.value
  if (!targetSession) return
  try {
    const res = await api.manualCompress(targetSession)
    if (res.context_usage) {
      if (isAgent) agentContextUsage.value = res.context_usage
      else contextUsage.value = res.context_usage
    }
    contextPopoverOpen.value = false
    showToast(
      `已物理淘汰 ${res.evicted_messages || 0} 条早期消息与 ${res.evicted_snapshots || 0} 个失效快照，释放约 ${formatNum(res.saved_tokens)} Tokens 空间。`,
    )
  } catch (e: any) {
    showToast(e.message)
  }
}

function openApiTestModal() {
  apiTestModalOpen.value = true
}

function closeApiTestModal() {
  apiTestModalOpen.value = false
}

function fillApiSingleSample() {
  apiTestBatchText.value = REAL_LIANHUA_SAMPLE_TEXT
}

function fillApiMultiSample() {
  apiTestBatchText.value = REAL_MULTI_BATCH_SAMPLE_TEXT
}

function mapBatchResultToGroup(res: any) {
  return {
    family_ref_id: res.family_id,
    family_display_name: res.family_display_name || res.family_id,
    extracted_facts_summary: res.extracted_facts_summary || '',
    attribution: res.attribution || '',
    coverage_gaps: res.coverage_gaps || [],
    items: res.items || [],
    policy_leads: res.policy_leads || [],
    pending_questions: res.pending_questions || [],
    pipeline_trace: res.pipeline_trace || null,
  }
}

async function copyApiRequestJson() {
  try {
    await navigator.clipboard.writeText(formattedApiRequestPayload.value)
    showToast('已复制外部接口标准请求 JSON')
  } catch {
    showToast('当前浏览器不支持自动剪贴板，请展开报文框手动复制。')
  }
}

async function runApiHarnessTest() {
  if (apiTestRunning.value) return
  if (!apiTestBatchText.value.trim()) {
    showToast('请先输入一户或多户家庭信息')
    return
  }
  apiTestRunning.value = true
  const t0 = performance.now()
  try {
    apiTestResult.value = await api.runBatchRecommendations(apiRequestPayloadObj.value)
    apiTestDurationMs.value = Math.round(performance.now() - t0)
    showToast(apiTestResult.value.message || '接口返回推荐表成功')
  } catch (e: any) {
    showToast(e.message)
  } finally {
    apiTestRunning.value = false
  }
}

async function scrollToBottom(mode: 'recommend' | 'agent' = 'recommend') {
  await nextTick()
  const el = mode === 'agent' ? agentScrollRef.value : threadScrollRef.value
  if (el) {
    el.scrollTop = el.scrollHeight
  }
}

// 右侧政策详情抽屉
function extractPolicyCategoryLevels(detail: Record<string, any> | null | undefined): string[] {
  if (!detail) return []
  const rawLevels: unknown[] =
    (Array.isArray(detail.category_path) && detail.category_path.length
      ? detail.category_path
      : Array.isArray(detail.match_context?.category_path) && detail.match_context.category_path.length
      ? detail.match_context.category_path
      : Array.isArray(detail.dimension_tags?.category_path) && detail.dimension_tags.category_path.length
      ? detail.dimension_tags.category_path
      : [detail.category_1, detail.category_2, detail.category_3])
  const cleaned: string[] = []
  for (const lvl of rawLevels) {
    const s = String(lvl || '').trim()
    if (!s || ['无', 'None', 'null', '-'].includes(s)) continue
    if (!cleaned.includes(s)) cleaned.push(s)
  }
  return cleaned
}

function formatPolicyCategoryPath(detail: Record<string, any> | null | undefined): string {
  const levels = extractPolicyCategoryLevels(detail)
  if (!levels.length) return '待补分类'
  const cnLevels = ['一级', '二级', '三级', '四级', '五级', '六级']
  return levels
    .map((lvl, idx) => `${cnLevels[idx] || `${idx + 1}级`}：${lvl}`)
    .join(' > ')
}

function formatPolicyCategoryLevelBadge(detail: Record<string, any> | null | undefined): string {
  if (!detail) return ''
  if (typeof detail.category_level_label === 'string' && detail.category_level_label.trim()) {
    return `落实至${detail.category_level_label.trim()}`
  }
  const levels = extractPolicyCategoryLevels(detail)
  if (!levels.length) return ''
  const cnLevels = ['一级', '二级', '三级', '四级', '五级', '六级']
  const lbl = cnLevels[levels.length - 1] ? `${cnLevels[levels.length - 1]}分类` : `${levels.length}级分类`
  return `落实至${lbl}`
}

function formatDimensionConstraints(tags: Record<string, any> | undefined): string {
  if (!tags) return '无特殊限制'
  const items: string[] = []
  const isUnrestricted = (v: any) => !v || ['无限制', '不限', '全部', '无'].includes(String(v).trim())
  if (!isUnrestricted(tags.health_status)) items.push(`健康：${tags.health_status}`)
  if (!isUnrestricted(tags.labor_age_range)) items.push(`年龄：${tags.labor_age_range}`)
  if (!isUnrestricted(tags.labor_capacity_type)) items.push(`劳动力：${tags.labor_capacity_type}`)
  if (!isUnrestricted(tags.poverty_cause_type)) items.push(`致贫类型：${tags.poverty_cause_type}`)
  return items.length ? items.join(' ｜ ') : '无特殊限制'
}

function nonEmptyRawFields(raw: Record<string, any> | undefined): Array<[string, string]> {
  if (!raw) return []
  return Object.entries(raw)
    .filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== '')
    .map(([k, v]) => [k, String(v)])
}

const drawerRowContext = ref<any>(null)
const drawerTaskMeta = ref<{ matchTaskId?: string; familyRefId?: string }>({})

const activeCompareVersions = computed(() => {
  const ctx = drawerRowContext.value
  const d = activePolicyDetail.value
  const sibs =
    (ctx?.regional_versions?.length ? ctx.regional_versions : null) ||
    (d?.match_context?.regional_versions?.length ? d.match_context.regional_versions : null) ||
    d?.regional_versions ||
    []
  if (!sibs.length) return []
  const primary = ctx
    ? {
        measure_id: ctx.measure_id,
        policy_version_id: ctx.policy_version_id,
        measure_title: ctx.measure_title,
        region_text: ctx.region_text,
        policy_attribute: ctx.policy_attribute,
        amount_display: ctx.amount_display,
        isPrimary: true,
      }
    : d
    ? {
        measure_id: d.measure_id,
        policy_version_id: d.version_id,
        measure_title: d.canonical_name,
        region_text: d.region_text,
        policy_attribute: d.policy_attribute,
        amount_display: d.amount_spec?.display_text,
        isPrimary: true,
      }
    : null
  const list = primary ? [primary, ...sibs] : [...sibs]
  const seen = new Set<string>()
  return list.filter((v: any) => {
    const k = `${v.policy_version_id || ''}|${v.measure_id || ''}|${v.region_text || ''}`
    if (seen.has(k)) return false
    seen.add(k)
    return true
  })
})

function isCurrentActiveVersion(ver: any): boolean {
  if (!activePolicyDetail.value || !ver) return false
  if (ver.policy_version_id && activePolicyDetail.value.version_id) {
    return ver.policy_version_id === activePolicyDetail.value.version_id
  }
  return ver.measure_id === activePolicyDetail.value.measure_id && ver.region_text === activePolicyDetail.value.region_text
}

async function openPolicyDrawer(measureId: string, matchTaskId?: string, familyRefId?: string, policyVersionId?: string, rowItem?: any) {
  const change = conversationChange
  try {
    if (rowItem) {
      drawerRowContext.value = rowItem
      drawerTaskMeta.value = { matchTaskId, familyRefId }
    } else if (
      !drawerRowContext.value ||
      (drawerRowContext.value.measure_id !== measureId &&
        !(drawerRowContext.value.regional_versions || []).some((rv: any) => rv.measure_id === measureId))
    ) {
      drawerRowContext.value = null
      drawerTaskMeta.value = { matchTaskId, familyRefId }
    }
    const detail = await api.getPolicyDetail(measureId, matchTaskId, familyRefId, policyVersionId)
    if (change !== conversationChange) return
    activePolicyDetail.value = detail
    rawFieldsMode.value = 'none'
    drawerOpen.value = true
  } catch (e: any) {
    showToast(e.message)
  }
}

function switchActivePolicyVersion(ver: any) {
  if (!ver?.measure_id) return
  void openPolicyDrawer(
    ver.measure_id,
    drawerTaskMeta.value.matchTaskId,
    drawerTaskMeta.value.familyRefId,
    ver.policy_version_id,
  )
}

function closePolicyDrawer() {
  drawerOpen.value = false
}

async function handleUploadOfficialAttachment(e: Event) {
  const input = e.target as HTMLInputElement
  if (!input.files || !input.files[0] || !activePolicyDetail.value) return
  try {
    const res = await api.uploadOfficialAttachment(activePolicyDetail.value.measure_id, input.files[0])
    showToast(res.message)
    await openPolicyDrawer(activePolicyDetail.value.measure_id)
  } catch (err: any) {
    showToast(err.message)
  } finally {
    input.value = ''
  }
}

function askAboutActivePolicy() {
  if (!activePolicyDetail.value) return
  const p = activePolicyDetail.value
  agentFocusedMeasureId.value = p.measure_id
  agentFocusedMeasureTitle.value = p.canonical_name
  drawerOpen.value = false
  agentInput.value = `请详细说明“${p.canonical_name}”的申请条件、补贴标准、经办部门和办理流程。`
  void switchPage('agent')
}

// 模型与上下文配置
async function loadModelProfiles() {
  try {
    const res = await api.getModels()
    modelProfiles.value = res.profiles || {}
    modelOptions.value = (res.models || []).map(model => ({
      ...model,
      api_key: '',
      capability_json: {
        protocol: 'auto',
        timeout_sec: model.role === 'chat' ? 60 : 8,
        ...(model.role === 'reranker' ? { max_batch: 32 } : {}),
        ...(model.role === 'embedding' ? { dimensions: 2560 } : {}),
        ...model.capability_json,
      },
    }))
    embeddingIndex.value = res.embedding_index
    const mem = modelProfiles.value.memory
    if (mem) {
      formMemory.value.context_limit = mem.capability_json?.context_limit || 32768
      formMemory.value.max_output_tokens = mem.capability_json?.max_output_tokens || 2048
      formMemory.value.compression_threshold = mem.capability_json?.compression_threshold || 75
    }
  } catch (e: any) {
    showToast(e.message)
  }
}

function addModel() {
  modelOptions.value.push({
    draftId: crypto.randomUUID(), role: settingsTab.value, nickname: '', model_name: 'auto',
    endpoint_url: '', api_key: '', active: false,
    capability_json: { dimensions: 2560, max_batch: 20, protocol: 'auto', timeout_sec: settingsTab.value === 'chat' ? 60 : 4 },
  })
}

async function updateModelSettings(action: () => Promise<void>) {
  if (modelBusy.value) return
  modelBusy.value = true
  try {
    await action()
    await loadModelProfiles()
  } catch (e: any) {
    showToast(e.message)
  } finally {
    modelBusy.value = false
  }
}

function saveModel(model: any) {
  return updateModelSettings(async () => {
    model.capability_json ||= {}
    if (model.role === 'chat') {
      model.capability_json.protocol ||= 'auto'
      model.capability_json.timeout_sec = Number(model.capability_json.timeout_sec) || 60
    } else if (model.role === 'reranker') {
      model.capability_json.max_batch = Number(model.capability_json.max_batch) || 32
      model.capability_json.timeout_sec = Number(model.capability_json.timeout_sec) || 8
    } else if (model.role === 'embedding') {
      model.capability_json.dimensions = Number(model.capability_json.dimensions) || 2560
    }
    await api.saveModelProfile(model)
    showToast('已保存模型配置。')
  })
}

function activateModel(model: any) {
  return updateModelSettings(async () => {
    const result = await api.activateModelProfile(model.profile_id)
    if (result.requires_rebuild) {
      rebuildTarget.value = {
        id: model.profile_id, nickname: result.nickname,
        dimension: result.target_dimension, currentDimension: result.current_dimension,
        mode: 'switch',
      }
      await nextTick()
      rebuildDialog.value?.showModal()
      return
    }
    showToast('已切换使用的模型。')
  })
}

async function openRebuildDialogForModel(model: any, mode: 'switch' | 'rebuild' = 'rebuild') {
  if (!model?.profile_id || modelBusy.value || rebuild.value.state === 'running') return
  rebuildTarget.value = {
    id: model.profile_id,
    nickname: model.nickname || model.model_name || '当前嵌入模型',
    dimension: model.capability_json?.dimensions || currentEmbeddingDimension.value || 2560,
    currentDimension: currentEmbeddingDimension.value || 2560,
    mode,
  }
  await nextTick()
  rebuildDialog.value?.showModal()
}

function requestActiveEmbeddingRebuild() {
  const activeEmb = modelOptions.value.find(m => m.role === 'embedding' && m.active) || modelProfiles.value.embedding
  if (!activeEmb?.profile_id) {
    showToast('请先保存并启用一个嵌入模型配置。')
    return
  }
  void openRebuildDialogForModel(activeEmb, 'rebuild')
}

function removeModel(model: any) {
  if (!model.profile_id) {
    modelOptions.value = modelOptions.value.filter(item => item.draftId !== model.draftId)
    return
  }
  if (window.confirm('确定删除此模型配置？')) {
    return updateModelSettings(async () => { await api.deleteModelProfile(model.profile_id) })
  }
}

async function confirmRebuild() {
  const target = rebuildTarget.value
  if (!target || modelBusy.value || rebuild.value.state === 'running') return
  modelBusy.value = true
  try {
    rebuild.value = await api.rebuildEmbeddings(target.id, true)
    rebuildDismissed.value = false
    rebuildDialog.value?.close()
    showToast('已启动政策向量库重建，正在后台计算向量并自检。')
    void refreshRebuild()
  } catch (error: any) {
    showToast(error.message)
  } finally {
    modelBusy.value = false
  }
}

async function refreshRebuild() {
  clearTimeout(rebuildTimer)
  const wasRunning = rebuild.value.state === 'running'
  try {
    rebuild.value = await api.getEmbeddingRebuild()
    if (wasRunning && rebuild.value.state === 'completed') {
      await loadModelProfiles()
      showToast('政策向量库已就绪。')
    }
  } catch {
    // Keep the last known progress during a transient connection failure.
  }
  if (rebuild.value.state === 'running') {
    rebuildTimer = setTimeout(refreshRebuild, 1500)
  }
}

async function openEmbeddingSettings() {
  settingsTab.value = 'embedding'
  openSettings('models')
}

function handleSaveModel(role: 'memory') {
  return updateModelSettings(async () => {
    await api.updateModel({ role, model_name: '上下文管理', capability_json: formMemory.value })
    showToast('已保存上下文配置。')
  })
}

function handleTestModel(role: string, profileId?: string) {
  return updateModelSettings(async () => {
    const result = await api.testModelConnection(role, profileId)
    showToast(result.message)
  })
}

onMounted(async () => {
  document.addEventListener('click', () => {
    contextPopoverOpen.value = false
  })
  setUnauthorizedHandler(() => {
    if (currentUser.value) {
      resetWorkspaceStateForAccountSwitch()
      currentUser.value = null
      showToast('登录状态已过期，请重新登录。')
    }
  })
  try {
    const res = await api.authMe()
    currentUser.value = res.user
    authChecked.value = true
    await initWorkspaceForCurrentUser()
  } catch {
    setAuthToken('')
    currentUser.value = null
    authChecked.value = true
  }
})
onUnmounted(() => clearTimeout(rebuildTimer))
</script>

