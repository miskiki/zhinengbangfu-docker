<template>
  <Transition name="settings-modal">
    <div v-if="open && file" class="fprev-mask" role="dialog" aria-modal="true" aria-label="原件内容预览" @click.self="emit('close')">
      <div class="fprev-modal">
        <!-- 顶栏：文件元信息 + 下载 + 关闭 -->
        <header class="fprev-head">
          <div class="fprev-head-main">
            <span class="fprev-ext-badge">{{ extLabel }}</span>
            <div class="fprev-head-copy">
              <strong :title="file.name">{{ file.name }}</strong>
              <small>
                大小 {{ formatSize(file.size) }}
                <template v-if="preview?.preview_kind === 'table'">
                  · 共 {{ (preview.sheets || []).length }} 个工作表 · 当前筛选 {{ (preview.total_rows || 0).toLocaleString() }} 行 × {{ (preview.headers || []).length }} 列
                </template>
                <template v-else-if="preview?.preview_kind === 'text'">
                  · 共 {{ (preview.total_blocks || 0).toLocaleString() }} 段文本
                </template>
              </small>
            </div>
          </div>
          <div class="fprev-head-actions">
            <a class="light-btn" :href="`/api/v1/policy-files/${file.file_id}/download`" target="_blank">
              下载原件
            </a>
            <button type="button" class="settings-close fprev-close" aria-label="关闭预览" @click="emit('close')">
              <svg class="ic"><use href="#i-close" /></svg>
            </button>
          </div>
        </header>

        <!-- 工具栏：工作表切换 + 搜索 + 每页条数 -->
        <div v-if="preview && preview.preview_kind !== 'pdf'" class="fprev-toolbar">
          <div v-if="preview.preview_kind === 'table' && (preview.sheets || []).length" class="fprev-sheets">
            <button
              v-for="s in preview.sheets"
              :key="s.name"
              type="button"
              class="fprev-sheet-tab"
              :class="{ active: s.name === activeSheet }"
              @click="selectSheet(s.name)"
            >
              <span>{{ s.name }}</span>
              <em>{{ s.row_count.toLocaleString() }}</em>
            </button>
          </div>

          <div class="fprev-tools-right">
            <label class="fprev-search">
              <svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true">
                <circle cx="11" cy="11" r="7" />
                <path d="m20 20-3.5-3.5" />
              </svg>
              <input
                v-model.trim="searchQuery"
                type="text"
                placeholder="在当前原件中搜索关键词…"
                @input="onSearchInput"
              />
              <button v-if="searchQuery" type="button" class="fprev-clear" @click="clearSearch">×</button>
            </label>
            <select v-model.number="pageSize" class="fprev-select" @change="loadPreview(1)">
              <option :value="50">50 行/页</option>
              <option :value="100">100 行/页</option>
            </select>
          </div>
        </div>

        <!-- 主内容区 -->
        <div class="fprev-body">
          <div v-if="loading && !preview" class="fprev-state">
            <span class="auth-spinner dark"></span>
            <span>正在解析原件内容…</span>
          </div>
          <div v-else-if="errorMsg" class="fprev-state error">
            <span>{{ errorMsg }}</span>
            <button type="button" class="light-btn" @click="loadPreview(page)">重试</button>
          </div>

          <!-- 1. Excel / CSV 表格预览 -->
          <template v-else-if="preview?.preview_kind === 'table'">
            <div class="fprev-table-wrap" :class="{ refreshing: loading }">
              <table class="fprev-table">
                <thead>
                  <tr>
                    <th class="fprev-rownum-col">行号</th>
                    <th v-for="(h, idx) in preview.headers" :key="idx" :title="h">{{ h }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="r in preview.rows"
                    :key="r.row_num"
                    :class="{ selected: selectedRow?.row_num === r.row_num }"
                    @click="selectedRow = selectedRow?.row_num === r.row_num ? null : r"
                  >
                    <td class="fprev-rownum-col">{{ r.row_num }}</td>
                    <td v-for="(cell, cIdx) in r.cells" :key="cIdx" :title="cell">
                      <div class="fprev-cell-text">{{ cell || '—' }}</div>
                    </td>
                  </tr>
                  <tr v-if="!preview.rows?.length">
                    <td :colspan="(preview.headers?.length || 1) + 1" class="fprev-empty-row">
                      未检索到匹配的数据行
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <!-- 点击任意行展开完整字段详情，方便阅读超长条款正文 -->
            <div v-if="selectedRow" class="fprev-row-detail">
              <div class="fprev-row-detail-head">
                <strong>第 {{ selectedRow.row_num }} 行完整内容（点击行可切换/收起）</strong>
                <button type="button" class="stg-link-muted" @click="selectedRow = null">收起</button>
              </div>
              <div class="fprev-row-detail-grid">
                <div
                  v-for="(h, idx) in preview.headers"
                  :key="idx"
                  v-show="selectedRow.cells[Number(idx)]"
                  class="fprev-kv"
                >
                  <span>{{ h }}</span>
                  <p>{{ selectedRow.cells[Number(idx)] }}</p>
                </div>
              </div>
            </div>
          </template>

          <!-- 2. DOCX / TXT 文本预览 -->
          <div v-else-if="preview?.preview_kind === 'text'" class="fprev-doc-wrap">
            <div v-for="b in preview.blocks" :key="b.index" class="fprev-doc-line">
              <span class="fprev-doc-idx">{{ b.index }}</span>
              <p>{{ b.text }}</p>
            </div>
            <div v-if="!preview.blocks?.length" class="fprev-state">未检索到匹配的段落内容</div>
          </div>

          <!-- 3. PDF 内嵌预览 -->
          <div v-else-if="preview?.preview_kind === 'pdf'" class="fprev-pdf-wrap">
            <iframe :src="preview.inline_url" title="PDF 原件预览" class="fprev-pdf-frame"></iframe>
          </div>
        </div>

        <!-- 底部分页栏 -->
        <footer v-if="preview && preview.preview_kind !== 'pdf'" class="fprev-foot">
          <span class="fprev-foot-info">
            <template v-if="preview.preview_kind === 'table'">
              点击任意数据行可在底部展开查看该行全部完整字段 · 第 {{ preview.page }} / {{ preview.total_pages }} 页（共 {{ preview.total_rows.toLocaleString() }} 行）
            </template>
            <template v-else>
              第 {{ preview.page }} / {{ preview.total_pages }} 页（共 {{ preview.total_blocks.toLocaleString() }} 段）
            </template>
          </span>
          <div class="fprev-pager">
            <button type="button" class="mini-btn" :disabled="loading || page <= 1" @click="loadPreview(1)">首页</button>
            <button type="button" class="mini-btn" :disabled="loading || page <= 1" @click="loadPreview(page - 1)">上一页</button>
            <span class="fprev-page-num">{{ page }} / {{ preview.total_pages }}</span>
            <button type="button" class="mini-btn" :disabled="loading || page >= preview.total_pages" @click="loadPreview(page + 1)">下一页</button>
            <button type="button" class="mini-btn" :disabled="loading || page >= preview.total_pages" @click="loadPreview(preview.total_pages)">末页</button>
          </div>
        </footer>
      </div>
    </div>
  </Transition>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../api/client'

const props = defineProps<{
  open: boolean
  file: { file_id: string; name: string; size: number } | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const loading = ref(false)
const errorMsg = ref('')
const preview = ref<any | null>(null)
const activeSheet = ref('')
const searchQuery = ref('')
const page = ref(1)
const pageSize = ref(50)
const selectedRow = ref<{ row_num: number; cells: string[] } | null>(null)
let searchTimer: ReturnType<typeof setTimeout> | undefined
let requestSeq = 0

const extLabel = computed(() => {
  const name = props.file?.name || ''
  const idx = name.lastIndexOf('.')
  return (idx >= 0 ? name.slice(idx + 1) : 'FILE').toUpperCase()
})

function formatSize(bytes: number) {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

async function loadPreview(targetPage = 1) {
  if (!props.file) return
  const seq = ++requestSeq
  page.value = targetPage
  loading.value = true
  errorMsg.value = ''
  selectedRow.value = null
  try {
    const res = await api.previewPolicyFile(props.file.file_id, {
      sheet: activeSheet.value,
      q: searchQuery.value,
      page: targetPage,
      page_size: pageSize.value,
    })
    if (seq !== requestSeq) return
    preview.value = res
    if (res.active_sheet) activeSheet.value = res.active_sheet
    page.value = res.page || targetPage
  } catch (err: any) {
    if (seq !== requestSeq) return
    errorMsg.value = err?.message || '原件内容加载失败，请重试。'
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function selectSheet(sheetName: string) {
  if (activeSheet.value === sheetName) return
  activeSheet.value = sheetName
  void loadPreview(1)
}

function onSearchInput() {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    void loadPreview(1)
  }, 220)
}

function clearSearch() {
  searchQuery.value = ''
  void loadPreview(1)
}

watch(
  () => [props.open, props.file?.file_id],
  ([isOpen, fid]) => {
    clearTimeout(searchTimer)
    if (isOpen && fid) {
      preview.value = null
      activeSheet.value = ''
      searchQuery.value = ''
      page.value = 1
      selectedRow.value = null
      void loadPreview(1)
    }
  },
)
</script>
