<script setup lang="ts">
/**
 * 项目卡面板（D-100 / T-516 C3，2026-12-10）
 *
 * 只做三件事：看当前卡、按槽编辑保存、看历史。
 * - 不提供「建卡」按钮：卡随项目注册建立；exists=false 时只提示（C3 审查 Q5）。
 * - 单槽保存：每次 PATCH 一个槽，**非原子**（多槽编辑=多次保存，按槽独立 loading）。
 * - 字数上限从 schema.limits 取，不硬编码（服务端是唯一真源）。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import {
  getProjectCard,
  getProjectCardHistory,
  updateProjectCard,
  type ProjectCardHistoryItem,
  type ProjectCardPayload,
  type ProjectCardSlotSpec,
} from '../../api/projects'
import { ApiError } from '../../api/client'

const props = defineProps<{ projectId: string }>()

const loading = ref(false)
const error = ref('')
const note = ref('')
const card = ref<ProjectCardPayload | null>(null)
const exists = ref(false)
const schema = ref<ProjectCardSlotSpec | null>(null)
const history = ref<ProjectCardHistoryItem[]>([])
const showHistory = ref(false)
const saving = reactive<Record<string, boolean>>({})
const drafts = reactive<Record<string, string>>({})

const slots = computed(() => schema.value?.slots ?? [])
const labels = computed(() => schema.value?.labels ?? {})
const multiSlots = computed(() => new Set(schema.value?.multi ?? []))

function isMulti(slot: string): boolean {
  return multiSlots.value.has(slot)
}

function slotLimit(slot: string): number {
  const s = schema.value
  if (!s) return 120
  return s.limits.slot_max[slot] ?? s.limits.slot_max_chars
}

function valuesOf(slot: string): string[] {
  const raw = card.value?.slots?.[slot]
  if (!raw) return []
  return Array.isArray(raw) ? raw : [raw]
}

/** 多值槽按行编辑（一行一条）；单值槽就是整段文本。 */
function draftOf(slot: string): string {
  if (drafts[slot] !== undefined) return drafts[slot]
  return valuesOf(slot).join('\n')
}

function setDraft(slot: string, value: string) {
  drafts[slot] = value
}

function dirty(slot: string): boolean {
  if (drafts[slot] === undefined) return false
  return drafts[slot].trim() !== valuesOf(slot).join('\n').trim()
}

function payloadFor(slot: string): string | string[] | null {
  const text = (drafts[slot] ?? '').trim()
  if (!text) return null // 显式 null = 清空该槽（history 记旧值）
  if (!isMulti(slot)) return text
  return text.split('\n').map((x) => x.trim()).filter(Boolean)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await getProjectCard(props.projectId)
    card.value = data.card
    exists.value = data.exists
    schema.value = data.schema
    Object.keys(drafts).forEach((k) => delete drafts[k])
    if (!data.exists) note.value = '该项目还没有卡：卡随项目注册建立（发版后重跑补登记脚本可补建）'
    else if (!data.card || Object.keys(data.card.slots || {}).length === 0)
      note.value = '卡是空的：可以按槽填写，或等提炼自动写入'
    else note.value = ''
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

async function saveSlot(slot: string) {
  saving[slot] = true
  error.value = ''
  try {
    await updateProjectCard(props.projectId, { slot_key: slot, value: payloadFor(slot) })
    delete drafts[slot]
    await load()
    if (showHistory.value) await loadHistory()
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  } finally {
    saving[slot] = false
  }
}

async function loadHistory() {
  try {
    const data = await getProjectCardHistory(props.projectId, 20)
    history.value = data.items
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  }
}

async function toggleHistory() {
  showHistory.value = !showHistory.value
  if (showHistory.value) await loadHistory()
}

function fmtTime(ts: string | null | undefined): string {
  if (!ts) return ''
  try {
    return new Date(ts).toLocaleString()
  } catch {
    return ts
  }
}

onMounted(load)
</script>

<template>
  <div class="pcard">
    <p v-if="error" class="err">{{ error }}</p>
    <p v-if="loading" class="muted">加载中…</p>
    <template v-else>
      <p v-if="note" class="muted">{{ note }}</p>
      <p v-if="card" class="meta">
        版本 {{ card.version }} · 更新于 {{ fmtTime(card.updated_at) }}
        <span v-if="card.updated_by">· {{ card.updated_by }}</span>
      </p>

      <table v-if="slots.length" class="slots">
        <tbody>
          <tr v-for="slot in slots" :key="slot">
            <th>
              {{ labels[slot] || slot }}
              <span class="cap">{{ slotLimit(slot) }} 字{{ isMulti(slot) ? '／条' : '' }}</span>
            </th>
            <td>
              <textarea
                :value="draftOf(slot)"
                :rows="isMulti(slot) ? 3 : 1"
                :maxlength="isMulti(slot) ? undefined : slotLimit(slot)"
                :placeholder="isMulti(slot) ? '一行一条（保存时整槽替换）' : '留空并保存 = 清空该槽'"
                @input="setDraft(slot, ($event.target as HTMLTextAreaElement).value)"
              />
              <div class="row-actions">
                <button :disabled="!dirty(slot) || saving[slot]" @click="saveSlot(slot)">
                  {{ saving[slot] ? '保存中…' : '保存' }}
                </button>
                <button v-if="dirty(slot)" class="ghost" @click="setDraft(slot, valuesOf(slot).join('\n'))">
                  撤销
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>

      <div class="foot">
        <button class="ghost" @click="toggleHistory">
          {{ showHistory ? '收起历史' : '修改历史' }}
        </button>
      </div>

      <ul v-if="showHistory" class="history">
        <li v-if="!history.length" class="muted">暂无修改记录</li>
        <li v-for="h in history" :key="h.id">
          <b>{{ labels[h.slot_key] || h.slot_key }}</b>
          <span class="muted"> · {{ fmtTime(h.changed_at) }}<span v-if="h.changed_by"> · {{ h.changed_by }}</span></span>
          <div class="delta">
            <span class="old">{{ h.old_value ?? '（空）' }}</span>
            →
            <span class="new">{{ h.new_value ?? '（清空）' }}</span>
            <span v-if="h.reason" class="muted">（{{ h.reason }}）</span>
          </div>
        </li>
      </ul>
    </template>
  </div>
</template>

<style scoped>
.pcard { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--border, #ddd); }
.err { color: #c0392b; margin: 4px 0; }
.muted { color: #888; font-size: 12px; margin: 4px 0; }
.meta { font-size: 12px; color: #666; margin: 4px 0 8px; }
.slots { width: 100%; border-collapse: collapse; }
.slots th { width: 140px; text-align: left; font-weight: 600; font-size: 13px; vertical-align: top; padding: 6px 8px 6px 0; }
.slots td { padding: 4px 0; }
.cap { display: block; font-weight: 400; font-size: 11px; color: #999; }
.slots textarea { width: 100%; box-sizing: border-box; font: inherit; font-size: 13px; padding: 6px; resize: vertical; }
.row-actions { display: flex; gap: 6px; margin-top: 4px; }
.foot { margin-top: 8px; }
button { cursor: pointer; }
button:disabled { cursor: not-allowed; opacity: .5; }
button.ghost { background: transparent; border: 1px solid var(--border, #ddd); }
.history { margin: 8px 0 0; padding-left: 16px; font-size: 12px; }
.history li { margin-bottom: 6px; }
.delta { color: #444; }
.old { color: #999; text-decoration: line-through; }
.new { color: #1a7f37; }
</style>
