<script setup lang="ts">
// 时间线视图（2.1 §7.4 / WP6）：记忆侧 + wiki 侧事件按 occurred_at 归并，时间不明恒排末尾
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { listTimeline, type TimelineEvent } from '../../api/timeline'
import { ApiError } from '../../api/client'

const router = useRouter()

const loading = ref(false)
const error = ref('')
const events = ref<TimelineEvent[]>([])
const total = ref(0)
const limit = 50
const offset = ref(0)
const scopeFilter = ref('user')
const dateFrom = ref('')
const dateTo = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await listTimeline({
      scope: scopeFilter.value,
      from: dateFrom.value || undefined,
      to: dateTo.value || undefined,
      limit,
      offset: offset.value,
    })
    events.value = data.events
    total.value = data.total
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

function isWiki(ev: TimelineEvent): boolean {
  return ev.source === 'wiki' || (!!ev.page_id && !ev.memory_id)
}

function evTime(ev: TimelineEvent): string {
  if (ev.time_unknown) return '时间不明'
  if (ev.occurred_display) return ev.occurred_display
  return ev.occurred_at ? ev.occurred_at.replace('T', ' ').slice(0, 16) : '时间不明'
}

function evText(ev: TimelineEvent): string {
  if (isWiki(ev)) return ev.title || ev.page_id || ''
  return (ev.content || '').trim()
}

function evKindLabel(ev: TimelineEvent): string {
  if (isWiki(ev)) return `wiki${ev.time_kind ? ` · ${ev.time_kind}` : ''}`
  return ev.type_axis || 'memory'
}

function openDetail(ev: TimelineEvent) {
  if (isWiki(ev)) {
    // wiki 条目 → Wiki 页面带 page_id 直达详情（T-34 既有闭环）
    router.push({ path: '/wiki', query: { page_id: ev.page_id || '' } })
  } else if (ev.memory_id) {
    router.push(`/memories/${encodeURIComponent(ev.memory_id)}`)
  }
}

onMounted(load)
</script>

<template>
  <div class="timeline-page">
    <div class="head">
      <h2>时间线</h2>
      <span class="sub">记忆 + Wiki 事件按发生时间归并（2.1 §7.4），共 {{ total }} 条</span>
    </div>

    <div class="filters">
      <label>视角
        <select v-model="scopeFilter" @change="offset = 0; load()">
          <option value="user">user（用户）</option>
          <option value="project">project（项目）</option>
        </select>
      </label>
      <label>从
        <input v-model="dateFrom" type="date" @change="offset = 0; load()" />
      </label>
      <label>至
        <input v-model="dateTo" type="date" @change="offset = 0; load()" />
      </label>
      <button class="btn btn-sm" @click="load">刷新</button>
    </div>

    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="loading" class="empty">加载中…</p>
    <p v-else-if="!events.length" class="empty">该区间暂无带时间的事件。</p>

    <div v-else class="tl">
      <div v-for="(ev, i) in events" :key="i" class="tl-item" :class="{ unknown: ev.time_unknown }" @click="openDetail(ev)">
        <div class="tl-time">{{ evTime(ev) }}</div>
        <div class="tl-dot" :class="isWiki(ev) ? 'wiki' : 'memory'" />
        <div class="tl-body">
          <span class="tl-kind" :class="isWiki(ev) ? 'k-wiki' : 'k-memory'">{{ evKindLabel(ev) }}</span>
          <span class="tl-text">{{ evText(ev) }}</span>
        </div>
      </div>

      <div class="pager">
        <button :disabled="offset <= 0" @click="offset -= limit; load()">上一页</button>
        <span>{{ offset + 1 }}–{{ offset + events.length }} / 共 {{ total }} 条</span>
        <button :disabled="offset + limit >= total" @click="offset += limit; load()">下一页</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.head { display: flex; align-items: baseline; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
.head h2 { margin: 0; }
.sub { color: var(--text-muted); font-size: 13px; }
.filters { display: flex; gap: 12px; align-items: center; margin-bottom: 16px; flex-wrap: wrap; }
.filters label { font-size: 13px; color: var(--text-muted); display: flex; align-items: center; gap: 6px; }
.tl { position: relative; padding-left: 8px; }
.tl-item { display: flex; gap: 12px; align-items: baseline; padding: 8px 0; cursor: pointer; border-bottom: 1px solid var(--divider); }
.tl-item:hover { background: var(--surface-muted); }
.tl-item.unknown { opacity: .65; }
.tl-time { width: 150px; flex-shrink: 0; font-family: var(--font-mono); font-size: 12px; color: var(--text-muted); }
.tl-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; align-self: center; }
.tl-dot.memory { background: #3B82F6; }
.tl-dot.wiki { background: #10B981; }
.tl-body { display: flex; gap: 8px; align-items: baseline; min-width: 0; }
.tl-kind { flex-shrink: 0; font-size: 11px; padding: 1px 8px; border-radius: 999px; }
.k-memory { background: rgba(59,130,246,.1); color: #3B82F6; }
.k-wiki { background: rgba(16,185,129,.1); color: #10B981; }
.tl-text { font-size: 13px; line-height: 1.6; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
