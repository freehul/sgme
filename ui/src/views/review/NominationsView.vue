<script setup lang="ts">
// 2.1 提名队列管理页（WP3/WP6）：路由提名（可人工 resolve）+ 技能提名指针（只读）
import { onMounted, ref } from 'vue'
import {
  listPendingRoute, resolvePendingRoute,
  listSkillNominations,
  type PendingRouteEntry, type SkillNomination,
} from '../../api/admin'
import { ApiError } from '../../api/client'

const loading = ref(false)
const error = ref('')
const notice = ref('')

// ---- 路由提名（PENDING_ROUTE）----
const routeItems = ref<PendingRouteEntry[]>([])
const routeTotal = ref(0)
const routeLimit = 20
const routeOffset = ref(0)
// resolve 弹层状态
const resolving = ref<PendingRouteEntry | null>(null)
const resolveTarget = ref('memory')
const resolveReviewer = ref('')
const busy = ref(false)

const ROUTE_TARGETS = ['memory', 'wiki', 'skill', 'project', 'constraint', 'discard']

async function loadRoutes() {
  try {
    const data = await listPendingRoute(routeLimit, routeOffset.value)
    routeItems.value = data.items
    routeTotal.value = data.total
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  }
}

function openResolve(item: PendingRouteEntry) {
  resolving.value = item
  resolveTarget.value = item.route_guess || 'memory'
  resolveReviewer.value = ''
}

async function doResolve() {
  if (!resolving.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await resolvePendingRoute(resolving.value.inbox_id, resolveTarget.value, resolveReviewer.value.trim() || undefined)
    notice.value = `已收尾 #${res.entry_id} → ${res.resolved_to}`
    resolving.value = null
    await loadRoutes()
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

// ---- 技能提名（skill_nominations）----
const nomItems = ref<SkillNomination[]>([])
const nomByStatus = ref<Record<string, number>>({})
const nomRetention = ref(30)

async function loadNominations() {
  try {
    const data = await listSkillNominations(50)
    nomItems.value = data.items
    nomByStatus.value = data.by_status || {}
    nomRetention.value = data.retention_days
  } catch (e) {
    // 技能模块关闭等场景不阻塞路由提名区
    nomItems.value = []
  }
}

async function load() {
  loading.value = true
  error.value = ''
  await Promise.all([loadRoutes(), loadNominations()])
  loading.value = false
}

function confPct(c: number): string {
  return `${Math.round((c || 0) * 100)}%`
}

onMounted(load)
</script>

<template>
  <div class="nominations">
    <div class="head">
      <h2>提名队列</h2>
      <span class="sub">路由提名 {{ routeTotal }} 条待处理 · 技能提名 {{ nomItems.length }} 条 pending</span>
      <button class="btn btn-sm" @click="load">刷新</button>
    </div>

    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="notice">{{ notice }}</p>
    <p v-if="loading" class="empty">加载中…</p>

    <!-- 路由提名：人工分类队列（2.1 F-4 / WP3） -->
    <section class="section">
      <h3>PENDING_ROUTE · 人工分类（先来先处理）</h3>
      <p v-if="!routeItems.length && !loading" class="empty">队列为空。低置信分流条目会停在这里等待人工判定。</p>
      <div v-else class="list">
        <div v-for="it in routeItems" :key="it.inbox_id" class="card">
          <div class="card-head">
            <span class="entry-id">#{{ it.inbox_id }}</span>
            <span v-if="it.route_guess" class="tag">建议: {{ it.route_guess }} {{ confPct(it.confidence) }}</span>
            <span v-if="it.source_type" class="dim-tag">{{ it.source_type }}</span>
            <span class="meta-ts">{{ it.created_at?.replace('T', ' ') }}</span>
          </div>
          <p class="content">{{ it.content }}</p>
          <div class="meta">
            <span v-if="it.reason" class="reason">{{ it.reason }}</span>
            <button class="btn btn-primary btn-sm" @click="openResolve(it)">人工分类</button>
          </div>
        </div>
        <div class="pager">
          <button :disabled="routeOffset <= 0" @click="routeOffset -= routeLimit; loadRoutes()">上一页</button>
          <span>{{ routeOffset + 1 }}–{{ routeOffset + routeItems.length }} / 共 {{ routeTotal }} 条</span>
          <button :disabled="routeOffset + routeLimit >= routeTotal" @click="routeOffset += routeLimit; loadRoutes()">下一页</button>
        </div>
      </div>
    </section>

    <!-- 技能提名：只读列表（D-36，30 天未采纳自动过期） -->
    <section class="section">
      <h3>技能提名 · {{ nomRetention }} 天未采纳自动过期</h3>
      <div class="nom-stats">
        <span v-for="(n, s) in nomByStatus" :key="s" class="dim-tag">{{ s }}: {{ n }}</span>
      </div>
      <p v-if="!nomItems.length && !loading" class="empty">暂无 pending 提名。</p>
      <div v-else class="list">
        <div v-for="it in nomItems" :key="it.nomination_id" class="card">
          <div class="card-head">
            <span class="entry-id">{{ it.nomination_id }}</span>
            <span v-if="it.age_days !== null" class="tag" :class="{ 'stale': it.age_days >= nomRetention - 7 }">已等 {{ it.age_days }} 天</span>
            <span class="meta-ts">{{ it.created_at?.replace('T', ' ') }}</span>
          </div>
          <p class="content excerpt">{{ it.content_excerpt }}</p>
          <div class="meta"><span class="reason">{{ it.source_ref }}</span></div>
        </div>
      </div>
    </section>

    <!-- resolve 弹层 -->
    <div v-if="resolving" class="overlay" @click.self="resolving = null">
      <div class="modal-box">
        <h3>人工分类 #{{ resolving.inbox_id }}</h3>
        <p class="excerpt">{{ resolving.content }}</p>
        <label>判定去向
          <select v-model="resolveTarget">
            <option v-for="t in ROUTE_TARGETS" :key="t" :value="t">{{ t }}</option>
          </select>
        </label>
        <label>处理人（可选留痕）
          <input v-model="resolveReviewer" placeholder="resolved_by（可留空）" />
        </label>
        <div class="modal-actions">
          <button class="btn" @click="resolving = null">取消</button>
          <button class="btn btn-primary" :disabled="busy" @click="doResolve">{{ busy ? '提交中…' : '确认收尾' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.head { display: flex; align-items: baseline; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
.head h2 { margin: 0; }
.sub { color: var(--text-muted); font-size: 13px; }
.section { margin-bottom: 28px; }
.section h3 { font-size: 15px; margin: 0 0 10px; color: var(--text); }
.entry-id { font-family: var(--font-mono); font-size: 12px; color: var(--text-muted); }
.meta-ts { margin-left: auto; font-size: 12px; color: var(--text-muted); }
.content { font-size: 13px; line-height: 1.6; margin: 6px 0; }
.excerpt { color: var(--text-muted); white-space: pre-wrap; word-break: break-word; }
.reason { font-size: 12px; color: var(--text-muted); margin-right: auto; }
.tag.stale { background: rgba(245,158,11,.12); color: #B45309; }
.nom-stats { display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
.notice { color: var(--ok, #10B981); font-size: 13px; }
</style>
