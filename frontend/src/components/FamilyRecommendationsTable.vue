<template>
  <div v-if="invalidResultCode && (!familyGroups || familyGroups.length === 0)">
    <div v-if="!compact" class="validation-banner">
      <div>
        <strong>输入校验提示（状态代号：{{ invalidResultCode }}）</strong>
      </div>
      <div style="margin-top: 4px">
        请提供包含所在地区、帮扶身份（如脱贫户/低保户/监测对象）、成员情况或具体需求的家庭信息。如果您想自由查询全库政策、办理流程或连续追问，请使用左侧「智能对话」。
      </div>
      <div style="margin-top: 8px">
        <button type="button" class="light-btn" @click="$emit('goAgent')">
          切换至「智能对话」自由咨询
        </button>
      </div>
    </div>

    <div class="family-group">
      <div class="answer-title-row">
        <h2>
          {{ familyTitle ? `${familyTitle} · 智能帮扶计划推荐表（空表）` : '智能帮扶计划推荐表（空表）' }}
        </h2>
        <span>状态代号：{{ invalidResultCode }} · INVALID_HOUSEHOLD_INPUT · 推荐 0 项</span>
      </div>
      <table class="recommend-table">
        <thead>
          <tr>
            <th>帮扶类型</th>
            <th>推荐帮扶措施</th>
            <th>政策属性</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td colspan="3" class="policy-desc" style="margin: 0; padding: 16px 14px">
              {{ invalidMessage || '未识别到有效的家庭用户信息，已反馈空推荐表（状态代号：' + invalidResultCode + '）。' }}
            </td>
          </tr>
        </tbody>
      </table>
      <div v-if="coverageGaps?.length" class="coverage-gap-box">
        <div v-for="(gap, gi) in coverageGaps" :key="gi">
          {{ gap.message || `该户「${gap.cause || '相关困难'}」对应政策暂无可匹配` }}
        </div>
      </div>
    </div>
  </div>

  <template v-else-if="familyGroups && familyGroups.length > 0">
    <div
      v-for="(fg, fgIdx) in familyGroups"
      :key="fg.family_ref_id"
      class="family-group"
    >
      <div v-if="fgIdx > 0" class="family-separator"></div>
      <div class="answer-title-row">
        <h2>
          {{
            familyTitle
              ? `${familyTitle} · 智能帮扶计划推荐表`
              : familyGroups.length > 1
              ? `${fg.family_display_name} · 智能帮扶计划推荐表`
              : '智能帮扶计划推荐表'
          }}
        </h2>
        <span>
          <template v-if="compact">状态代号：0 · </template>共 {{ recommendationItems(fg).length }} 项<template v-if="verifiedItems(fg).length"> · 符合条件 {{ verifiedItems(fg).length }} 项</template><template v-if="willingnessItems(fg).length"> · 未来意愿辅助 {{ willingnessItems(fg).length }} 项</template><template v-if="pendingLeads(fg).length"> · 待核验 {{ pendingLeads(fg).length }} 项</template><template v-if="policyLeads(fg).length > pendingLeads(fg).length"> · 参考 {{ policyLeads(fg).length - pendingLeads(fg).length }} 项</template>
        </span>
      </div>

      <table class="recommend-table">
        <thead>
          <tr>
            <th>帮扶类型</th>
            <th>推荐帮扶措施</th>
            <th>政策属性</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="!recommendationItems(fg).length">
            <td colspan="3" class="policy-desc" style="margin: 0; padding: 16px 14px">
              当前资料中暂无有明确匹配依据的政策。
            </td>
          </tr>
          <template
            v-for="(group, gIdx) in groupItemsByCategory(recommendationItems(fg))"
            :key="group.cat"
          >
            <tr
              v-for="(item, idx) in group.items"
              :key="item.measure_id + idx"
              :class="[
                gIdx % 2 === 0 ? 'cat-group-a' : 'cat-group-b',
                {
                  'survey-row-demote': isSurveyDemoted(item),
                  'cat-first': idx === 0,
                },
              ]"
              tabindex="0"
              role="button"
              @click="$emit('openPolicy', item.measure_id, matchTaskId, fg.family_ref_id, item.policy_version_id, item)"
            >
              <td
                v-if="idx === 0"
                class="help-type"
                :rowspan="group.items.length"
              >
                {{ group.cat }}
              </td>
              <td>
                <div class="policy-name">
                  <span class="policy-number">{{ item._seq }}</span>
                  <span>{{ item.measure_title }}</span>
                  <span
                    v-if="subcategoryLabel(item, group.cat)"
                    class="pill compact-tag gray"
                  >
                    {{ subcategoryLabel(item, group.cat) }}
                  </span>
                  <span
                    class="pill compact-tag"
                    :class="
                      item.eligibility_status === 'MATCHED_CONDITIONS'
                        ? ''
                        : item.eligibility_status === 'PENDING_FACTS'
                        ? 'gold'
                        : 'gray'
                    "
                  >
                    {{ item.eligibility_status === 'PENDING_FACTS'
                      ? '待核验'
                      : ((item.fit_verdict || item._fit) === 'MISFIT' ? '参考' : item.eligibility_label) }}
                  </span>
                  <span v-if="isSurveyBoosted(item)" class="pill compact-tag survey-boost">
                    {{ item.willingness_tag || '未来发展意愿辅助' }}
                  </span>
                  <span v-else-if="isSurveyDemoted(item)" class="pill compact-tag survey-demote">
                    意愿后置参考
                  </span>
                  <span class="arrow-col">
                    <svg class="ic ic-sm"><use href="#i-chevron" /></svg>
                  </span>
                </div>
                <div v-if="policyMetaLine(item)" class="policy-desc" style="color: #365242; font-size: 12px">
                  {{ policyMetaLine(item) }}
                </div>
                <div v-if="compactSummarySegments(item).length" class="policy-desc">
                  <template v-for="(seg, sIdx) in compactSummarySegments(item)" :key="sIdx">
                    <span v-if="seg.kind === 'boost'" class="survey-tag-inline boost">{{ seg.text }}</span>
                    <span v-else-if="seg.kind === 'demote'" class="survey-tag-inline demote">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </div>
                <div
                  v-if="item.semantic_reason"
                  class="policy-desc"
                  style="color: #2c6855; font-size: 12px"
                >
                  对症说明：{{ item.semantic_reason }}<template v-if="item.fit_note">（{{ item.fit_note }}）</template>
                </div>
                <div
                  v-if="item.eligibility_status === 'PENDING_FACTS' && item.missing_fields?.length"
                  class="policy-desc"
                  style="color: #9f3a3f; font-size: 12px"
                >
                  待核验：{{ formatPendingSentence(item.missing_fields, item.beneficiaries) }}
                </div>
                <div v-if="item.regional_versions?.length" class="policy-desc" style="color: #2c6855; font-size: 12px; font-weight: 500">
                  另有 {{ item.regional_versions.length }} 个上级政策版本（省/市），点击查看与切换
                </div>
              </td>
              <td>
                <span
                  class="pill compact-tag"
                  :class="(item.policy_attribute || '').includes('普惠') ? 'blue' : ''"
                >
                  {{ item.policy_attribute }}
                </span>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      <div v-if="(fg.coverage_gaps?.length || coverageGaps?.length)" class="coverage-gap-box">
        <div v-for="(gap, gi) in (fg.coverage_gaps?.length ? fg.coverage_gaps : coverageGaps)" :key="gi">
          {{ gap.message || `该户「${gap.cause || '相关困难'}」对应政策暂无可匹配` }}
        </div>
      </div>
    </div>

    <div v-if="!compact" class="answer-end">
      <svg class="ic ic-sm"><use href="#i-info" /></svg>
      <span>
        政策属性（普惠/倾斜）不等于当前家庭最终审批资格；具体资格由确定性规则核验并以有效政策原件及主管部门认定为准。
      </span>
    </div>
  </template>
</template>

<script setup lang="ts">
defineProps<{
  familyGroups?: any[]
  coverageGaps?: any[]
  matchTaskId?: string
  invalidResultCode?: number
  invalidMessage?: string
  compact?: boolean
  familyTitle?: string
}>()

defineEmits<{
  (e: 'openPolicy', measureId: string, matchTaskId?: string, familyRefId?: string, policyVersionId?: string, item?: any): void
  (e: 'goAgent'): void
}>()

function verifiedItems(group: any) {
  return (group.items || []).filter((item: any) => item.eligibility_status === 'MATCHED_CONDITIONS')
}

function policyLeads(group: any) {
  const fromLeads = Array.isArray(group.policy_leads) ? group.policy_leads : []
  const nonMatchedInItems = (group.items || []).filter(
    (item: any) => item.eligibility_status !== 'MATCHED_CONDITIONS',
  )
  if (!fromLeads.length) return nonMatchedInItems
  const seen = new Set(fromLeads.map((x: any) => `${x.measure_id}|${x.policy_version_id || ''}`))
  const extra = nonMatchedInItems.filter(
    (x: any) => !seen.has(`${x.measure_id}|${x.policy_version_id || ''}`),
  )
  return [...fromLeads, ...extra]
}

// 语义判定“不对症”的条目只是参考，政策侧口径未落地的条目属于政策库待校核，
// 二者都不属于“家庭缺信息待核验”，不计入待核验数量。
function pendingLeads(group: any) {
  return policyLeads(group).filter(
    (lead: any) =>
      (lead.fit_verdict || lead._fit) !== 'MISFIT'
      && !['SEMANTIC_MISFIT', 'POLICY_UNVERIFIED'].includes(lead.eligibility_status),
  )
}

function recommendationItems(group: any) {
  const merged = [...verifiedItems(group), ...policyLeads(group)]
  const seen = new Set<string>()
  return merged.filter((item: any) => {
    const key = `${item.measure_id}|${item.policy_version_id || ''}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

function willingnessItems(group: any) {
  return recommendationItems(group).filter((item: any) => isSurveyBoosted(item))
}

function subcategoryLabel(item: any, primaryCat: string): string {
  const parts = [item?.category_secondary, item?.category_tertiary]
    .map((s) => String(s || '').trim())
    .filter((s) => s && s !== primaryCat)
  const uniq = Array.from(new Set(parts))
  return uniq.join(' · ')
}

function policyMetaLine(item: any): string {
  const parts: string[] = []
  const amt = fullAmountDisplay(item?.amount_display)
  if (amt) parts.push(amt)
  const bens = Array.from(
    new Set(
      (item?.beneficiaries || [])
        .map((b: any) => String(b?.role_name || '').trim())
        .filter(Boolean),
    ),
  )
  if (bens.length) parts.push(`对象：${bens.join('、')}`)
  if (item?.region_text) parts.push(`适用：${item.region_text}`)
  if (item?.implement_department) parts.push(`实施部门：${item.implement_department}`)
  return parts.join(' ｜ ')
}

function isHouseholdPendingField(s: string): boolean {
  return /^(?:困难\/帮扶身份认定|是否具备「|家庭所|房屋危险等级|现有住房套数|正式危房鉴定|住房是否因灾|是否已核实属于该措施规定的农村低收入住房保障对象|具体医疗费用支出|具体种植\/养殖品种|整户)/u.test(
    s,
  )
}

function formatPendingSentence(fields?: string[], beneficiaries?: Array<{ role_name?: string }>): string {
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
  ).join('、')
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

function isSurveyBoosted(item: any): boolean {
  if (item?.willingness_assisted === true) return true
  if (String(item?.willingness_tag || '').includes('意愿辅助')) return true
  const reasons = (item?.matched_reasons || []) as string[]
  return (
    reasons.some((r) => typeof r === 'string' && (r.includes('[发展意愿增补]') || r.includes('[未来发展意愿辅助]'))) ||
    String(item?.short_summary || '').includes('[发展意愿增补]') ||
    String(item?.short_summary || '').includes('[未来发展意愿辅助]')
  )
}

function isSurveyDemoted(item: any): boolean {
  if (String(item?.willingness_tag || '').includes('后置')) return true
  const reasons = (item?.matched_reasons || []) as string[]
  return (
    reasons.some((r) => typeof r === 'string' && r.includes('[发展意愿弱化]')) ||
    String(item?.short_summary || '').includes('已降权后置')
  )
}

function splitSummarySegments(summary: string): Array<{ kind: 'text' | 'boost' | 'demote'; text: string }> {
  const raw = String(summary || '')
  if (!raw) return []
  const parts = raw.split(/(\[发展意愿增补\]|\[未来发展意愿辅助\]|\[发展意愿弱化\])/g)
  return parts
    .filter((p) => p.length > 0)
    .map((p) => {
      if (p === '[发展意愿增补]' || p === '[未来发展意愿辅助]') return { kind: 'boost', text: p }
      if (p === '[发展意愿弱化]') return { kind: 'demote', text: p }
      return { kind: 'text', text: p }
    })
}

function fullAmountDisplay(rawAmt: unknown): string {
  const cleaned = String(rawAmt || '')
    .replace(/^(?:原表|补助|补贴|资助|发放|保障)?标准[：:]\s*/u, '')
    .replace(/\s+/gu, ' ')
    .replace(/\/无$/u, '')
    .trim()
  if (!cleaned || cleaned === '查看原文标准' || cleaned === '查阅政策原文') return ''
  return cleaned
}

function compactSummarySegments(item: any): Array<{ kind: 'text' | 'boost' | 'demote'; text: string }> {
  const reasons = ((item?.matched_reasons || []) as string[])
    .map((r) => String(r || '').trim())
    .filter(Boolean)
  const nonRegionReasons = reasons.filter((r) => !r.includes('属地符合'))
  const displayReasons = nonRegionReasons.length ? nonRegionReasons : reasons
  if (displayReasons.length) {
    return splitSummarySegments(`依据：${displayReasons.join('；')}`)
  }
  const raw = String(item?.short_summary || '')
    .replace(/^适用：[^｜]+｜\s*/u, '')
    .replace(/原表标准：[^｜]+｜\s*/u, '')
    .replace(/依据：/u, '')
    .trim()
  return raw ? splitSummarySegments(raw) : []
}

// 与后端 POLICY_CATEGORIES 保持完全一致的 15 类固定展示顺序
const POLICY_CATEGORY_ORDER: readonly string[] = [
  '综合保障', '产业帮扶', '健康帮扶', '就业帮扶', '其他教育帮扶',
  '因灾救助', '义务教育保障', '公益岗位帮扶', '住房安全保障', '金融帮扶',
  '生产生活条件改善', '饮水安全保障', '社会帮扶', '基础设施建设', '搬迁',
]

function categoryOrderIndex(cat: string): number {
  const idx = POLICY_CATEGORY_ORDER.indexOf(cat)
  return idx >= 0 ? idx : POLICY_CATEGORY_ORDER.length
}

function groupItemsByCategory(items: any[]) {
  const groups = new Map<string, any[]>()
  for (const item of items) {
    const category = item.category_primary?.trim() || '待补分类'
    const group = groups.get(category)
    if (group) group.push(item)
    else groups.set(category, [item])
  }
  const orderedEntries = Array.from(groups.entries()).sort(
    ([a], [b]) => categoryOrderIndex(a) - categoryOrderIndex(b),
  )
  let seq = 1
  return orderedEntries.map(([cat, group]) => ({
    cat,
    items: group.map(item => ({ ...item, _seq: seq++ })),
  }))
}
</script>

