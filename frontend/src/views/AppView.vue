<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import { apiUrl } from '../api/client'
import NewProjectModal from '../components/NewProjectModal.vue'
import DocumentChunksModal from '../components/DocumentChunksModal.vue'
import CustomResolutionModal from '../components/CustomResolutionModal.vue'
import FileExplorer from '../components/FileExplorer.vue'

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const router = useRouter()

// UI state
const activeTab = ref('documents') // 'documents' | 'reconcile' | 'review' | 'deliverable'
const showNewProjectModal = ref(false)
const showChunksModal = ref(false)
const inspectedDocId = ref(null)
const inspectedDocName = ref('')
const showCustomModal = ref(false)
const selectedReviewItem = ref(null)
const reportCopied = ref(false)
const rulebookFileInput = ref(null)

const isPipelineBusy = computed(() =>
  workspace.livePipelineActive || workspace.isReconciling || workspace.isPreviewing
)

const pipelineProgress = computed(() => {
  if (workspace.isPreviewing) {
    return { percent: 45, label: 'Extracting atomic claims & aligning topic clusters…', step: 'PREVIEW' }
  }
  const st = (workspace.liveStatusStage || '').toUpperCase()
  if (st.includes('INGEST') || st.includes('UPLOAD')) {
    return { percent: 18, label: workspace.liveStatusMessage || 'Ingesting & parsing documents…', step: '01 INGEST' }
  }
  if (st.includes('EXTRACT')) {
    return { percent: 42, label: workspace.liveStatusMessage || 'Extracting atomic claims & governance rules…', step: '02 EXTRACT' }
  }
  if (st.includes('CLUSTER') || st.includes('ALIGN') || st.includes('DABBA')) {
    return { percent: 65, label: workspace.liveStatusMessage || 'Building cross-document topic clusters…', step: '03 CLUSTER' }
  }
  if (st.includes('JUDGE') || st.includes('VERDICT') || st.includes('EVAL')) {
    return { percent: 86, label: workspace.liveStatusMessage || 'Evaluating conflicts & verifying citations…', step: '04 JUDGE' }
  }
  if (st.includes('PERSIST') || st.includes('COMPLETE') || st.includes('READY')) {
    return { percent: 98, label: workspace.liveStatusMessage || 'Finalizing reconciliation report…', step: '05 FINALIZE' }
  }
  return { percent: 24, label: workspace.liveStatusMessage || 'Starting reconciliation pipeline…', step: 'RUNNING' }
})

// Auto polling interval for in-flight documents
let pollTimer = null

onMounted(async () => {
  await workspace.fetchProjects()
  startPolling()
})

onUnmounted(() => {
  stopPolling()
})

watch(activeTab, async (newTab) => {
  if (newTab === 'review' && workspace.activeThreadId) {
    await workspace.fetchReviewItems(workspace.activeThreadId)
  } else if (newTab === 'deliverable' && workspace.activeThreadId) {
    await ensureFinalDeliverableReady()
  }
})

async function ensureFinalDeliverableReady() {
  if (!workspace.activeThreadId) return
  await workspace.fetchReviewItems(workspace.activeThreadId)
  await workspace.fetchComplianceAudit(workspace.activeThreadId)
  await workspace.fetchDeliverables(workspace.activeThreadId)
}

async function handleGenerateFinalDeliverable() {
  try {
    await workspace.buildFinalDeliverable(true)
  } catch {
    // surfaced via workspace.actionError
  }
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = setInterval(async () => {
    const hasInFlight = workspace.currentDocs.some(d => d.status === 'QUEUED' || d.status === 'PROCESSING')
    if (hasInFlight) {
      await workspace.refreshCurrentProject()
    }
  }, 3000)
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer)
}

async function handleLogout() {
  stopPolling()
  workspace.resetState()
  await auth.logout()
  router.push('/login')
}

// 1. Projects
async function onProjectSelect(e) {
  const pid = Number(e.target.value)
  if (pid) {
    await workspace.selectProject(pid)
  }
}

async function handleCreateProject(name) {
  await workspace.createProject(name, auth.user?.org_id)
}

function inspectDocById(docId) {
  const doc = workspace.currentDocs.find(d => d.id === docId)
  inspectedDocId.value = docId
  inspectedDocName.value = doc?.filename || `Document #${docId}`
  showChunksModal.value = true
}

// 3. Reconcile selection helpers
function selectAllParsed() {
  workspace.selectedDocIds = workspace.parsedDocs.map(d => d.id)
}

function deselectAll() {
  workspace.selectedDocIds = []
}

async function onPreviewClusters() {
  try {
    await workspace.previewClusters()
  } catch {
    // handled
  }
}

async function onRunLiveReconciliation() {
  try {
    await workspace.startLiveReconciliation((nextTab) => {
      activeTab.value = nextTab
    })
  } catch {
    // handled in store
  }
}

async function onRunReconciliation() {
  try {
    const res = await workspace.runReconciliation()
    if (res.conflicts_count > 0) {
      activeTab.value = 'review'
    } else {
      activeTab.value = 'deliverable'
    }
  } catch {
    // handled
  }
}

// 4. Conflict Resolution
function formatOptionDocs(opt) {
  const cits = opt?.citations || []
  const labels = [...new Set(cits.map(c => c.filename || `Doc ${c.doc_id}`))]
  return labels.join(', ')
}

async function resolveAdoptOption(item, opt) {
  try {
    const primaryDocId = opt?.citations?.[0]?.doc_id ?? null
    await workspace.resolveConflict(item.id, 'APPROVE_DOC', primaryDocId, null, opt.option_id)
    returnToDeliverableWhenReviewsComplete()
  } catch {
    // handled
  }
}

async function resolveAdoptDoc(item, docId) {
  try {
    await workspace.resolveConflict(item.id, 'APPROVE_DOC', docId)
    returnToDeliverableWhenReviewsComplete()
  } catch {
    // handled
  }
}

async function resolveReject(item) {
  try {
    await workspace.resolveConflict(item.id, 'REJECT')
    returnToDeliverableWhenReviewsComplete()
  } catch {
    // handled
  }
}

async function resolveCompliance(item, action) {
  try {
    await workspace.resolveConflict(item.id, action)
    returnToDeliverableWhenReviewsComplete()
  } catch {
    // handled in store
  }
}

async function resolveAdoptRulebook(item) {
  const adoptOpt = (item.options || []).find(o => o.option_id === 'opt_adopt_rulebook') || item.options?.[0]
  if (!adoptOpt) return
  await resolveAdoptOption(item, adoptOpt)
}

function triggerRulebookUpload() {
  rulebookFileInput.value?.click()
}

async function onRulebookFileSelected(event) {
  const file = event.target.files?.[0]
  if (event.target) event.target.value = ''
  if (!file) return
  try {
    const res = await workspace.uploadRulebookAndCheck(file)
    if (res && res.pending_compliance_reviews > 0) {
      activeTab.value = 'review'
    }
  } catch {
    // error surfaced via workspace.actionError
  }
}

function returnToDeliverableWhenReviewsComplete() {
  if (workspace.pendingReviewCount === 0) {
    activeTab.value = 'deliverable'
    ensureFinalDeliverableReady()
  }
}

function openCustomResolution(item) {
  selectedReviewItem.value = item
  showCustomModal.value = true
}

async function handleCustomResolution({ reviewItemId, action, customText }) {
  await workspace.resolveConflict(reviewItemId, action, null, customText)
  returnToDeliverableWhenReviewsComplete()
}

// 5. Step 6 Deliverables & Full Report Export (Markdown + Copy + Print/PDF)
const isDeliverableFinalized = computed(() =>
  workspace.deliverables.length > 0
  && workspace.deliverables.every(s => s.category === 'ORGANIZED_SECTION')
)

const canExportDeliverable = computed(() =>
  isDeliverableFinalized.value
  && workspace.pendingReviewCount === 0
  && !workspace.isBuildingDeliverable
)

const deliverableTitle = computed(() =>
  workspace.deliverableReport?.document_title || 'Final Reconciled Deliverable'
)

const deliverableSummary = computed(() =>
  workspace.deliverableReport?.executive_summary || ''
)

function parseDeliverableLines(md) {
  return (md || '')
    .split('\n')
    .map(l => l.trim())
    .filter(Boolean)
    .map(l => l.replace(/^[-*]\s+/, ''))
}

function sectionDisplayLines(section) {
  const md = section && 'display_markdown' in section
    ? section.display_markdown
    : section?.committed_markdown
  return parseDeliverableLines(md)
}

function sectionTextCitations(section) {
  const cits = section?.citations || []
  const hasExactMedia = Boolean(
    (section?.exact_tables && section.exact_tables.length)
    || (section?.exact_images && section.exact_images.length)
  )
  if (!hasExactMedia) return cits
  return cits.filter(c => !['TABLE', 'IMAGE'].includes(c.source_type))
}

const compiledReportMarkdown = computed(() => {
  if (!workspace.deliverables.length) return ''
  if (workspace.deliverableReport?.report_markdown) {
    return workspace.deliverableReport.report_markdown
  }
  const lines = []
  lines.push(`# ${deliverableTitle.value}`)
  lines.push(`**Project:** ${workspace.currentProject?.name || 'Untitled'}`)
  lines.push(`**Generated:** ${new Date().toLocaleString()}`)
  lines.push(`---\n`)

  for (const s of workspace.deliverables) {
    lines.push(`## ${s.title || s.category}\n`)
    lines.push(s.committed_markdown)
    lines.push(`\n`)
  }
  return lines.join('\n')
})

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function formatLineWithCitationBadges(line) {
  const escaped = escapeHtml(line)
  return escaped.replace(
    /\[([^\]]+?,\s*Page\s*\d+[^\]]*)\]/g,
    '<span class="cit-inline-pill">[$1]</span>'
  )
}

function copyReport() {
  if (!compiledReportMarkdown.value) return
  navigator.clipboard.writeText(compiledReportMarkdown.value)
  reportCopied.value = true
  setTimeout(() => { reportCopied.value = false }, 3000)
}

function downloadReport() {
  if (!compiledReportMarkdown.value) return
  const blob = new Blob([compiledReportMarkdown.value], { type: 'text/markdown;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.setAttribute('href', url)
  link.setAttribute('download', `Final_Deliverable_${workspace.activeThreadId || 'report'}.md`)
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
}

function exportPdfReport() {
  if (!workspace.deliverables.length) return
  if (workspace.activeThreadId) {
    window.open(apiUrl(`/reconciliation/${workspace.activeThreadId}/report-pdf?inline=false`), '_blank')
    return
  }
  const win = window.open('', '_blank', 'width=920,height=980')
  if (!win) return

  const sectionsHtml = workspace.deliverables.map((s) => {
    const itemsHtml = parseDeliverableLines(s.committed_markdown)
      .map(line => `<li>${formatLineWithCitationBadges(line)}</li>`)
      .join('')
    return `<section class="pdf-sec">
      <h2>${escapeHtml(s.title || s.category)}</h2>
      <ul>${itemsHtml}</ul>
    </section>`
  }).join('')

  const summaryHtml = deliverableSummary.value
    ? `<p class="exec-summary">${escapeHtml(deliverableSummary.value)}</p>`
    : ''

  win.document.write(`<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>${escapeHtml(deliverableTitle.value)}</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
      color: #09090B;
      max-width: 780px;
      margin: 40px auto;
      padding: 0 28px;
      line-height: 1.6;
    }
    h1 { font-size: 24px; margin: 0 0 6px; letter-spacing: -0.02em; }
    .meta { font-size: 12px; color: #52525B; margin-bottom: 18px; }
    .exec-summary {
      background: #FAFAFA;
      border-left: 3px solid #09090B;
      padding: 12px 16px;
      font-size: 13.5px;
      margin: 16px 0 24px;
    }
    hr { border: none; border-top: 1px solid #E4E4E7; margin: 20px 0 28px; }
    .pdf-sec { margin-bottom: 24px; page-break-inside: avoid; }
    h2 { font-size: 16px; margin: 0 0 10px; border-bottom: 1px solid #F4F4F5; padding-bottom: 6px; }
    ul { margin: 0; padding-left: 20px; }
    li { font-size: 13.5px; margin-bottom: 8px; }
    .cit-inline-pill {
      display: inline-block;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      background: #F4F4F5;
      border: 1px solid #E4E4E7;
      border-radius: 4px;
      padding: 1px 6px;
      margin-left: 4px;
      color: #18181B;
    }
    @media print {
      body { margin: 16px auto; }
    }
  </style>
</head>
<body>
  <h1>${escapeHtml(deliverableTitle.value)}</h1>
  <div class="meta">
    Project: <strong>${escapeHtml(workspace.currentProject?.name || 'SuperDocs')}</strong> ·
    Generated: ${escapeHtml(new Date().toLocaleString())}
  </div>
  ${summaryHtml}
  <hr />
  ${sectionsHtml}
</body>
</html>`)
  win.document.close()
  win.focus()
  setTimeout(() => { win.print() }, 250)
}
</script>

<template>
  <div class="studio-shell">
    <!-- Left Sidebar (Reducto Studio Style) -->
    <aside class="studio-sidebar">
      <div class="sidebar-top">
        <div class="sidebar-brand-row">
          <RouterLink to="/" class="brand" aria-label="SuperDocs home">
            <svg width="20" height="20" viewBox="0 0 26 26" fill="none" aria-hidden="true">
              <rect x="3" y="2" width="14" height="18" rx="2" stroke="#09090B" stroke-width="1.8"/>
              <rect x="9" y="6" width="14" height="18" rx="2" fill="#FAFAFA" stroke="#09090B" stroke-width="1.8"/>
              <path d="M12.5 12h7M12.5 15.5h7M12.5 19h4" stroke="#09090B" stroke-width="1.5" stroke-linecap="round"/>
            </svg>
            <span class="brand-title">SuperDocs</span>
          </RouterLink>
          <button class="sidebar-icon-btn" @click="showNewProjectModal = true" title="Create New Project">
            +
          </button>
        </div>

        <nav class="sidebar-nav" aria-label="Workspace Navigation">
          <button
            class="snav-item"
            :class="{ active: activeTab === 'documents' }"
            @click="activeTab = 'documents'"
          >
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M2.5 6.8L8 2.5l5.5 4.3V13.5H10V9.5H6v4H2.5V6.8z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>
            </svg>
            <span>Home</span>
            <span class="snav-count" v-if="workspace.currentDocs.length">{{ workspace.currentDocs.length }}</span>
          </button>

          <button
            class="snav-item"
            :class="{ active: activeTab === 'reconcile' }"
            @click="activeTab = 'reconcile'"
          >
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <circle cx="4.5" cy="4.5" r="2" stroke="currentColor" stroke-width="1.35"/>
              <circle cx="11.5" cy="4.5" r="2" stroke="currentColor" stroke-width="1.35"/>
              <circle cx="8" cy="11.5" r="2" stroke="currentColor" stroke-width="1.35"/>
              <path d="M6.2 5.5l1.2 4.2M9.8 5.5L8.6 9.7" stroke="currentColor" stroke-width="1.2"/>
            </svg>
            <span>Reconcile</span>
            <span class="snav-dot" v-if="isPipelineBusy"></span>
          </button>

          <button
            class="snav-item"
            :class="{ active: activeTab === 'review' }"
            @click="activeTab = 'review'"
          >
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M3 4h10M3 8h7M3 12h5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>
              <circle cx="12" cy="11" r="2.2" stroke="currentColor" stroke-width="1.35"/>
            </svg>
            <span>Review Gate</span>
            <span class="snav-badge alert" v-if="workspace.pendingReviewCount > 0">
              {{ workspace.pendingReviewCount }}
            </span>
          </button>

          <button
            class="snav-item"
            :class="{ active: activeTab === 'deliverable' }"
            @click="activeTab = 'deliverable'"
          >
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <rect x="3" y="2" width="10" height="12" rx="1.5" stroke="currentColor" stroke-width="1.35"/>
              <path d="M5.5 6h5M5.5 9h5M5.5 11.5h3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>
            </svg>
            <span>Deliverables</span>
            <span class="snav-count" v-if="workspace.deliverables.length">{{ workspace.deliverables.length }}</span>
          </button>
        </nav>

        <!-- Sidebar Projects Quick-Switcher -->
        <div v-if="workspace.projects.length" class="sidebar-projects">
          <div class="sidebar-sec-head">
            <span>Projects</span>
            <button class="sidebar-add-link" @click="showNewProjectModal = true">+ New</button>
          </div>
          <ul class="sidebar-proj-list">
            <li
              v-for="p in workspace.projects"
              :key="p.id"
              class="sidebar-proj-item"
              :class="{ active: workspace.currentProjectId === p.id }"
              @click="workspace.selectProject(p.id)"
            >
              <span class="proj-name">{{ p.name }}</span>
              <span class="proj-cnt">{{ p.documents?.length || 0 }}</span>
            </li>
          </ul>
        </div>
      </div>

      <!-- Bottom User Profile & Logout -->
      <div class="sidebar-footer">
        <div class="sidebar-user">
          <span class="avatar-sq">{{ auth.user?.first_name?.charAt(0) || 'U' }}</span>
          <div class="user-meta">
            <span class="uname">{{ auth.user?.first_name }} {{ auth.user?.last_name }}</span>
            <span class="uemail">{{ auth.user?.email }}</span>
          </div>
        </div>
        <button class="sidebar-logout" @click="handleLogout" id="app-nav-logout" title="Log out">
          Log out
        </button>
      </div>
    </aside>

    <!-- Main Workspace Area -->
    <main class="app-main">
      <!-- Animated Reconciliation Loading Bar (visible whenever reconciliation / preview runs) -->
      <div v-if="isPipelineBusy" class="reconcile-loader-card" role="status" aria-live="polite">
        <div class="loader-top">
          <div class="loader-left">
            <span class="loader-pulse"></span>
            <span class="loader-step-pill">{{ pipelineProgress.step }}</span>
            <span class="loader-msg">{{ pipelineProgress.label }}</span>
          </div>
          <span class="loader-pct">{{ pipelineProgress.percent }}%</span>
        </div>
        <div class="loader-track">
          <div class="loader-fill" :style="{ width: pipelineProgress.percent + '%' }">
            <div class="loader-shimmer"></div>
          </div>
        </div>
      </div>

      <!-- Global Error Banner -->
      <div v-if="workspace.actionError" class="error-banner">
        <span>⚠ {{ workspace.actionError }}</span>
        <button @click="workspace.actionError = ''">✕</button>
      </div>

      <!-- ========================================================================= -->
      <!-- TAB 1: Home Dashboard (Reducto Studio Style) -->
      <!-- ========================================================================= -->
      <section v-if="activeTab === 'documents'" class="tab-content">
        <FileExplorer
          :on-open-chunks="inspectDocById"
          :on-proceed-to-reconcile="(tab) => { activeTab = (tab || 'reconcile') }"
          @open-new-project-modal="showNewProjectModal = true"
        />
      </section>

      <!-- ========================================================================= -->
      <!-- TAB 2: Topic Clusters & Reconcile (Threshold Removed) -->
      <!-- ========================================================================= -->
      <section v-if="activeTab === 'reconcile'" class="tab-content">
        <div class="content-header">
          <div>
            <span class="label faint">Stage 02 · Reconciliation</span>
            <h2>Topic Clusters & Judge</h2>
            <p class="soft">
              Extracts atomic claims, aligns cross-document topic clusters, and evaluates every contradiction with grounded page citations.
            </p>
          </div>
        </div>

        <!-- Clean Setup & Action Bar (Threshold removed) -->
        <div class="reconcile-controls frame">
          <div class="reconcile-top-bar">
            <div class="doc-selection-summary">
              <span class="label">Selected Documents ({{ workspace.selectedDocIds.length }})</span>
              <p v-if="workspace.selectedDocIds.length < 2" class="warning-text">
                Select at least 2 parsed documents to run reconciliation.
              </p>
              <p v-else class="success-text">
                ✓ Ready across Document IDs: {{ workspace.selectedDocIds.join(', ') }}
              </p>
              <div class="selection-actions">
                <button class="btn-link" @click="selectAllParsed">Select all parsed</button>
                <button class="btn-link" @click="deselectAll">Deselect all</button>
              </div>
            </div>

            <div class="reconcile-actions">
              <button
                class="btn btn-outline"
                :disabled="workspace.selectedDocIds.length < 2 || workspace.isPreviewing || workspace.livePipelineActive"
                @click="onPreviewClusters"
              >
                {{ workspace.isPreviewing ? 'Aligning Clusters…' : 'Preview Clusters' }}
              </button>

              <button
                class="btn btn-ink"
                :disabled="workspace.selectedDocIds.length < 2 || workspace.livePipelineActive || workspace.isReconciling"
                @click="onRunLiveReconciliation"
              >
                {{ workspace.livePipelineActive ? 'Reconciling…' : 'Run Reconciliation →' }}
              </button>
            </div>
          </div>
        </div>

        <!-- Clusters Preview Display (Dabbe) -->
        <div v-if="workspace.clustersPreview" class="clusters-section">
          <div class="section-title">
            <span class="label gold">Semantic Topic Topology</span>
            <h3>Discovered Topic Clusters ({{ workspace.clustersPreview.total_clusters }} Dabbe)</h3>
          </div>

          <div class="dabbe-grid">
            <div
              v-for="cluster in workspace.clustersPreview.clusters"
              :key="cluster.dabba_id"
              class="dabba-card frame"
            >
              <div class="dabba-head">
                <span class="dabba-badge">{{ cluster.topic_hint || ('Dabba #' + cluster.dabba_id) }}</span>
                <span class="docs-tag">Docs: {{ cluster.document_ids.join(', ') }}</span>
                <span class="chunks-tag">{{ cluster.total_chunks }} Chunks (±1 Context)</span>
              </div>

              <div class="passages-stack">
                <div v-for="(p, pidx) in cluster.passages" :key="pidx" class="passage-box">
                  <span class="passage-doc">Doc {{ p.doc_id }} · Page {{ p.page_number }}</span>
                  <p class="passage-snippet">{{ p.text }}</p>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Reconciliation Results Banner -->
        <div v-if="workspace.reconciliationResult" class="result-summary frame">
          <div class="summary-left">
            <span class="label gold">Reconciliation Run Complete</span>
            <h3>Run Thread: <code>{{ workspace.reconciliationResult.thread_id }}</code></h3>
            <div class="stats-row">
              <span class="stat-pill danger">
                <b>{{ workspace.reconciliationResult.conflicts_count }}</b> Conflicts Detected
              </span>
              <span class="stat-pill success">
                <b>{{ workspace.reconciliationResult.agreements_count }}</b> Direct Agreements
              </span>
            </div>
          </div>
          <div class="summary-right">
            <button class="btn btn-ink" @click="activeTab = 'review'">
              Review Conflicts Queue →
            </button>
            <button class="btn btn-outline" @click="activeTab = 'deliverable'">
              View Deliverable Register →
            </button>
          </div>
        </div>
      </section>

      <!-- ========================================================================= -->
      <!-- TAB 3: Conflict Review Gate -->
      <!-- ========================================================================= -->
      <section v-if="activeTab === 'review'" class="tab-content">
        <div class="content-header">
          <div>
            <span class="label faint">Pipeline Stage 03</span>
            <h2>Human-in-the-Loop Review Gate</h2>
            <p class="soft">
              Review source conflicts and compliance findings. Approve a cited source, accept a section as-is, rewrite it, or reject it.
            </p>
          </div>
        </div>

        <div v-if="!workspace.reviewItems.length" class="empty-state frame">
          <p class="h3">No Pending Conflicts Found</p>
          <small>Either the corpus is in full agreement, or no reconciliation run has been executed yet.</small>
          <button class="btn btn-ink sm" style="margin-top: 14px" @click="activeTab = 'reconcile'">
            Go to Reconcile Stage
          </button>
        </div>

        <div v-else class="review-items-stack">
          <article
            v-for="item in workspace.reviewItems"
            :key="item.id"
            class="conflict-card frame"
            :class="{ resolved: item.status === 'RESOLVED' }"
          >
            <!-- Card Header -->
            <div class="card-top">
              <div class="topic-info">
                <div class="badges">
                  <span class="tag tag-danger">
                    {{ item.item_type === 'COMPLIANCE' ? 'RULEBOOK CONFLICT' : item.item_type }}
                  </span>
                  <span class="tag tag-sev" :class="item.severity.toLowerCase()">
                    {{ item.severity }} SEVERITY
                  </span>
                  <span class="tag tag-status" :class="item.status.toLowerCase()">
                    {{ item.status }}
                  </span>
                </div>
                <h3>{{ item.category }}</h3>
              </div>
              <span class="thread-info">Thread: {{ item.run_thread_id }}</span>
            </div>

            <!-- Explanation -->
            <p class="conflict-summary">{{ item.summary }}</p>

            <!-- Competing Options (Step 4 Merged Options) or Fallback Evidence Grid -->
            <div class="citations-container" v-if="item.options && item.options.length">
              <span class="label faint">Competing Options ({{ item.options.length }} Choices)</span>
              <div class="citations-grid">
                <div v-for="(opt, oidx) in item.options" :key="opt.option_id || oidx" class="cit-box">
                  <div class="cit-head">
                    <span class="cit-doc">Option {{ oidx + 1 }} · {{ formatOptionDocs(opt) }}</span>
                  </div>
                  <p style="font-size: 13px; font-weight: 600; margin: 6px 0;">{{ opt.option_label }}</p>
                  <blockquote
                    v-for="(cit, cidx) in opt.citations"
                    :key="cidx"
                    class="cit-quote"
                    style="margin-top: 6px;"
                  >
                    <small style="display: block; opacity: 0.7;">{{ cit.filename || ('Doc ' + cit.doc_id) }} · Page {{ cit.page_number }}</small>
                    “{{ cit.exact_quote }}”
                  </blockquote>
                </div>
              </div>
            </div>
            <div class="citations-container" v-else-if="item.citations && item.citations.length">
              <span class="label faint">Grounded Evidence per Document</span>
              <div class="citations-grid">
                <div v-for="(cit, cidx) in item.citations" :key="cidx" class="cit-box">
                  <div class="cit-head">
                    <span class="cit-doc">{{ cit.filename || ('Doc ' + cit.doc_id) }}</span>
                    <span class="cit-page">Page {{ cit.page_number }}</span>
                  </div>
                  <blockquote class="cit-quote">“{{ cit.exact_quote }}”</blockquote>
                </div>
              </div>
            </div>

            <!-- Resolution Action Buttons -->
            <div class="card-bottom">
              <div v-if="item.status === 'PENDING'" class="actions-group">
                <span class="label faint">Analyst Decision:</span>
                <div class="buttons-row">
                  <template v-if="item.item_type === 'COMPLIANCE'">
                    <button
                      v-if="item.options && item.options.some(o => o.option_id === 'opt_adopt_rulebook')"
                      class="btn btn-ink sm"
                      :disabled="workspace.isResolving"
                      @click="resolveAdoptRulebook(item)"
                    >
                      Adopt Rulebook Rule
                    </button>
                    <button
                      class="btn btn-outline sm"
                      :disabled="workspace.isResolving"
                      @click="resolveCompliance(item, 'APPROVE_AS_IS')"
                    >
                      Keep Deliverable As-Is (Waiver)
                    </button>
                    <button
                      class="btn btn-outline sm"
                      :disabled="workspace.isResolving"
                      @click="openCustomResolution(item)"
                    >
                      Write Custom Clause…
                    </button>
                    <button
                      class="btn btn-outline sm alert"
                      :disabled="workspace.isResolving"
                      @click="resolveReject(item)"
                    >
                      Remove Violating Clause
                    </button>
                  </template>
                  <template v-else-if="item.options && item.options.length">
                    <button
                      v-for="(opt, oidx) in item.options"
                      :key="opt.option_id || ('opt-' + oidx)"
                      class="btn btn-outline sm"
                      :disabled="workspace.isResolving"
                      @click="resolveAdoptOption(item, opt)"
                    >
                      Adopt Option {{ oidx + 1 }} ({{ formatOptionDocs(opt) }})
                    </button>
                    <button
                      class="btn btn-outline sm alert"
                      :disabled="workspace.isResolving"
                      @click="resolveReject(item)"
                    >
                      Skip / Reject All
                    </button>
                  </template>
                  <template v-else>
                    <button
                      v-for="docId in [...new Set((item.citations || []).map(c => c.doc_id))]"
                      :key="'adopt-' + docId"
                      class="btn btn-outline sm"
                      :disabled="workspace.isResolving"
                      @click="resolveAdoptDoc(item, docId)"
                    >
                      Adopt Doc {{ docId }} Terms
                    </button>
                    <button
                      class="btn btn-outline sm alert"
                      :disabled="workspace.isResolving"
                      @click="resolveReject(item)"
                    >
                      Skip / Reject All
                    </button>
                  </template>
                </div>
              </div>

              <div v-else class="resolution-badge">
                <span>✓ {{ item.resolution_notes || 'Resolved & Committed to Deliverable' }}</span>
              </div>
            </div>
          </article>
        </div>
      </section>

      <!-- ========================================================================= -->
      <!-- TAB 4: Step 5B Pre-Build Rulebook Gate & Step 6 Final Deliverable -->
      <!-- ========================================================================= -->
      <section v-if="activeTab === 'deliverable'" class="tab-content">
        <div class="content-header deliverable-header">
          <div>
            <span class="label faint">
              {{
                isDeliverableFinalized
                  ? 'Stage 06 · Final Reconciled Deliverable'
                  : 'Stage 05B · Pre-Deliverable Rulebook Gate'
              }}
            </span>
            <h2>
              {{
                isDeliverableFinalized
                  ? deliverableTitle
                  : 'Review Approved Facts & Build Final Deliverable'
              }}
            </h2>
            <p class="soft">
              {{
                isDeliverableFinalized
                  ? (deliverableSummary || 'Built strictly from Approved facts with [Document Name, Page X] citations.')
                  : 'Optionally upload a Source-of-Truth Rulebook PDF to catch compliance contradictions first, or generate the Final Deliverable & PDF directly.'
              }}
            </p>
          </div>
          <div v-if="isDeliverableFinalized" class="deliverable-actions">
            <button
              class="btn btn-outline sm"
              :disabled="!canExportDeliverable"
              @click="copyReport"
            >
              {{ reportCopied ? '✓ Copied Markdown' : 'Copy Markdown' }}
            </button>
            <button
              class="btn btn-outline sm"
              :disabled="!canExportDeliverable"
              @click="downloadReport"
            >
              Download (.md)
            </button>
            <button
              class="btn btn-ink sm"
              :disabled="!canExportDeliverable"
              @click="exportPdfReport"
            >
              Export PDF
            </button>
          </div>
        </div>

        <div v-if="workspace.pendingConflictCount > 0" class="empty-state frame">
          <p class="h3">{{ workspace.pendingConflictCount }} Document Conflict(s) Still Pending</p>
          <small>Resolve all cross-document conflicts in the Review Gate before Rulebook verification or Final Deliverable generation.</small>
          <button class="btn btn-ink sm" style="margin-top: 14px" @click="activeTab = 'review'">
            Open Review Gate →
          </button>
        </div>

        <div v-else-if="workspace.isBuildingDeliverable" class="empty-state frame">
          <p class="h3">Generating Final Deliverable &amp; PDF…</p>
          <small>Organizing approved facts, rendering PDF report, and uploading to Supabase S3.</small>
        </div>

        <div v-else-if="!workspace.deliverables.length" class="empty-state frame">
          <p class="h3">No Approved Facts Yet</p>
          <small>Upload and reconcile documents to collect approved &amp; unique facts.</small>
        </div>

        <div v-else class="deliverables-stack">
          <!-- Pre-Build Gate Card (Shown BEFORE Final Organized Deliverable is Built) -->
          <div v-if="!isDeliverableFinalized" class="rulebook-check-card frame">
            <div class="rulebook-card-main">
              <div>
                <span class="label faint">Pre-Build Gate · {{ workspace.deliverables.length }} Approved &amp; Unique Facts Ready</span>
                <h3>Verify Against a Rulebook PDF or Generate Final Deliverable</h3>
                <p class="soft">
                  Compare your approved &amp; unique facts against any compliance policy or rulebook PDF with <code>gpt-6-sol</code> first, then generate the final organized deliverable &amp; S3 PDF once.
                </p>
              </div>
              <div class="rulebook-card-actions">
                <input
                  ref="rulebookFileInput"
                  type="file"
                  accept=".pdf"
                  style="display: none"
                  @change="onRulebookFileSelected"
                />
                <button
                  class="btn btn-outline sm"
                  :disabled="workspace.isCheckingCompliance || workspace.isBuildingDeliverable"
                  @click="triggerRulebookUpload"
                >
                  {{
                    workspace.isCheckingCompliance
                      ? 'Checking Rulebook…'
                      : (workspace.complianceAudit?.source_truth_doc_id ? 'Upload Different Rulebook PDF' : 'Upload Rulebook PDF (Compliance Check)')
                  }}
                </button>
                <button
                  class="btn btn-ink sm"
                  :disabled="workspace.pendingReviewCount > 0 || workspace.isCheckingCompliance || workspace.isBuildingDeliverable"
                  @click="handleGenerateFinalDeliverable"
                >
                  Generate Final Deliverable &amp; PDF →
                </button>
              </div>
            </div>

            <div v-if="workspace.isCheckingCompliance" class="rulebook-banner info">
              <span>Extracting Rulebook rules, matching approved facts in SQL, and running <code>gpt-6-sol</code> inversion check…</span>
            </div>

            <div
              v-else-if="workspace.pendingComplianceCount > 0"
              class="rulebook-banner danger"
            >
              <div>
                <strong>{{ workspace.pendingComplianceCount }} Rulebook Contradiction(s) Detected</strong>
                <span v-if="workspace.complianceAudit?.source_of_truth">
                  against <code>{{ workspace.complianceAudit.source_of_truth }}</code> — resolve before generating the Final Deliverable.
                </span>
              </div>
              <button class="btn btn-ink sm" @click="activeTab = 'review'">
                Resolve Rulebook Conflicts →
              </button>
            </div>

            <div
              v-else-if="
                workspace.complianceAudit
                && workspace.complianceAudit.source_truth_doc_id
                && ['COMPLIANT', 'HUMAN_APPROVED'].includes(workspace.complianceAudit.status)
              "
              class="rulebook-banner success"
            >
              <span>
                ✓ Approved against <strong>{{ workspace.complianceAudit.source_of_truth }}</strong> —
                click <strong>Generate Final Deliverable &amp; PDF →</strong> to build the final report.
              </span>
            </div>
          </div>

          <!-- Post-Build Verification Banner (Shown AFTER Final Deliverable is Generated) -->
          <div
            v-else-if="
              workspace.complianceAudit
              && workspace.complianceAudit.source_truth_doc_id
              && ['COMPLIANT', 'HUMAN_APPROVED'].includes(workspace.complianceAudit.status)
            "
            class="rulebook-banner success"
          >
            <span>
              ✓ Verified compliant against Source-of-Truth Rulebook: <strong>{{ workspace.complianceAudit.source_of_truth }}</strong>
            </span>
          </div>

          <article
            v-for="s in workspace.deliverables"
            :key="s.id"
            class="deliverable-card frame"
          >
            <div class="deliv-head">
              <div>
                <span class="label gold">{{ isDeliverableFinalized ? 'Approved Section' : 'Approved Fact (Pre-Build)' }}</span>
                <h3>{{ s.title || s.category }}</h3>
              </div>
              <span class="deliv-date" v-if="s.created_at">{{ new Date(s.created_at).toLocaleDateString() }}</span>
            </div>

            <div v-if="sectionDisplayLines(s).length" class="deliv-text">
              <ul style="margin: 0; padding-left: 18px; display: grid; gap: 8px;">
                <li
                  v-for="(line, lidx) in sectionDisplayLines(s)"
                  :key="lidx"
                  v-html="formatLineWithCitationBadges(line)"
                ></li>
              </ul>
            </div>

            <!-- Exact Table View (Header + Approved Rows Only, No Prose Summary) -->
            <div v-if="s.exact_tables && s.exact_tables.length" class="deliv-media-stack">
              <div
                v-for="(tbl, tidx) in s.exact_tables"
                :key="'tbl-' + tidx"
                class="deliv-table-wrap"
              >
                <div class="deliv-table-scroll">
                  <table class="deliv-exact-table">
                    <thead v-if="tbl.headers && tbl.headers.length">
                      <tr>
                        <th v-for="(h, hidx) in tbl.headers" :key="'h-' + hidx">{{ h }}</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(row, ridx) in tbl.rows" :key="'r-' + ridx">
                        <td v-for="(cell, cidx) in row" :key="'c-' + cidx">{{ cell }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div class="deliv-media-source">
                  <code>{{ tbl.badge || ('[' + (tbl.filename || ('Doc ' + tbl.doc_id)) + ', Page ' + tbl.page_number + ']') }}</code>
                </div>
              </div>
            </div>

            <!-- Exact Cropped Visual / Chart Image View (No Vision Summary Prose) -->
            <div v-if="s.exact_images && s.exact_images.length" class="deliv-media-stack">
              <figure
                v-for="(img, iidx) in s.exact_images"
                :key="'img-' + iidx"
                class="deliv-figure-card"
              >
                <img
                  :src="apiUrl(img.image_url)"
                  :alt="img.badge || 'Extracted document figure'"
                  class="deliv-exact-img"
                  loading="lazy"
                />
                <figcaption class="deliv-media-source">
                  <code>{{ img.badge || ('[' + (img.filename || ('Doc ' + img.doc_id)) + ', Page ' + img.page_number + ']') }}</code>
                </figcaption>
              </figure>
            </div>

            <div class="deliv-citations" v-if="sectionTextCitations(s).length">
              <span class="label faint">Verified Source Quotes:</span>
              <div class="citations-row">
                <div v-for="(c, cidx) in sectionTextCitations(s)" :key="cidx" class="deliv-cit-chip">
                  <code>[{{ c.filename || ('Doc ' + c.doc_id) }}, Page {{ c.page_number }}]</code>
                  <span>“{{ c.exact_quote }}”</span>
                </div>
              </div>
            </div>
          </article>
        </div>
      </section>
    </main>

    <!-- Modals -->
    <NewProjectModal
      :show="showNewProjectModal"
      :user-org-id="auth.user?.org_id"
      @close="showNewProjectModal = false"
      @create="handleCreateProject"
    />

    <DocumentChunksModal
      :show="showChunksModal"
      :doc-id="inspectedDocId"
      :doc-filename="inspectedDocName"
      @close="showChunksModal = false"
    />

    <CustomResolutionModal
      :show="showCustomModal"
      :item="selectedReviewItem"
      @close="showCustomModal = false"
      @resolve="handleCustomResolution"
    />
  </div>
</template>

<style scoped>

.studio-shell {
  min-height: 100vh;
  display: grid;
  grid-template-columns: 236px minmax(0, 1fr);
  background: var(--surface);
  color: var(--ink);
}

.studio-sidebar {
  background: var(--paper);
  border-right: 1px solid var(--hairline);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 16px 12px;
  position: sticky;
  top: 0;
  height: 100vh;
  overflow-y: auto;
}

.sidebar-top {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.sidebar-brand-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 8px;
}

.brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--ink);
}

.sidebar-icon-btn {
  width: 26px;
  height: 26px;
  border-radius: 6px;
  border: 1px solid var(--hairline);
  background: var(--surface);
  color: var(--ink-soft);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  display: grid;
  place-items: center;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
}
.sidebar-icon-btn:hover {
  background: var(--dark);
  color: #FFFFFF;
  border-color: var(--dark);
}

.sidebar-nav {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.snav-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--ink-soft);
  font-size: 13.5px;
  font-weight: 500;
  cursor: pointer;
  text-align: left;
  transition: background 0.14s, color 0.14s;
}

.snav-item:hover {
  background: #EFEFF1;
  color: var(--ink);
}

.snav-item.active {
  background: #EAEAEF;
  color: var(--ink);
  font-weight: 600;
}

.snav-count {
  margin-left: auto;
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--ink-faint);
}

.snav-badge.alert {
  margin-left: auto;
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  background: var(--dark);
  color: #FFFFFF;
  padding: 2px 7px;
  border-radius: 999px;
}

.snav-dot {
  margin-left: auto;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--dark);
  animation: pulse 1.2s infinite;
}

/* Sidebar Projects */
.sidebar-projects {
  border-top: 1px solid var(--hairline);
  padding-top: 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sidebar-sec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 8px;
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--ink-faint);
}

.sidebar-add-link {
  border: none;
  background: none;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--ink-soft);
  cursor: pointer;
}
.sidebar-add-link:hover { color: var(--ink); }

.sidebar-proj-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sidebar-proj-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border-radius: 6px;
  font-size: 13px;
  color: var(--ink-soft);
  cursor: pointer;
  transition: background 0.14s, color 0.14s;
}
.sidebar-proj-item:hover {
  background: #EFEFF1;
  color: var(--ink);
}
.sidebar-proj-item.active {
  background: var(--dark);
  color: #FFFFFF;
  font-weight: 500;
}
.proj-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.proj-cnt {
  font-family: var(--font-mono);
  font-size: 10.5px;
  opacity: 0.65;
}

/* Sidebar Footer */
.sidebar-footer {
  border-top: 1px solid var(--hairline);
  padding-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.sidebar-user {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 0 4px;
}

.avatar-sq {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  background: var(--dark);
  color: #FFFFFF;
  display: grid;
  place-items: center;
  font-size: 12px;
  font-weight: 600;
  flex-shrink: 0;
}

.user-meta {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.uname {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.uemail {
  font-size: 11px;
  color: var(--ink-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sidebar-logout {
  width: 100%;
  padding: 7px 10px;
  border-radius: 7px;
  border: 1px solid var(--hairline);
  background: var(--surface);
  color: var(--ink-soft);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
}
.sidebar-logout:hover {
  background: var(--dark);
  color: #FFFFFF;
  border-color: var(--dark);
}

/* =========================================================
   MAIN WORKSPACE AREA
   ========================================================= */
.app-main {
  flex: 1;
  width: 100%;
  max-width: 1120px;
  margin: 0 auto;
  padding: 32px clamp(20px, 4vw, 48px) 72px;
  display: flex;
  flex-direction: column;
  gap: 24px;
}

.tab-content {
  display: flex;
  flex-direction: column;
  gap: 22px;
  animation: fadeSlideUp 0.25s cubic-bezier(.22, 1, .36, 1);
}

.content-header h2 {
  font-family: var(--font-body);
  font-size: clamp(1.5rem, 2.2vw, 1.85rem);
  font-weight: 600;
  letter-spacing: -0.025em;
  margin: 4px 0 6px;
  color: var(--ink);
}

.soft {
  color: var(--ink-soft);
  max-width: 720px;
  font-size: 14px;
}

.gold { color: var(--ink); }
.faint { color: var(--ink-faint); }

/* =========================================================
   ANIMATED RECONCILIATION LOADING BAR
   ========================================================= */
.reconcile-loader-card {
  background: var(--surface);
  border: 1px solid var(--hairline-strong);
  border-radius: var(--radius-md);
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  box-shadow: var(--shadow-md);
  animation: fadeSlideUp 0.2s ease;
}

.loader-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.loader-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.loader-pulse {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--dark);
  animation: pulse 1.2s infinite;
}

.loader-step-pill {
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  background: var(--dark);
  color: #FFFFFF;
  padding: 3px 9px;
  border-radius: 999px;
}

.loader-msg {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--ink);
}

.loader-pct {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--ink);
}

.loader-track {
  width: 100%;
  height: 7px;
  border-radius: 999px;
  background: var(--paper-deep);
  overflow: hidden;
  position: relative;
}

.loader-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--dark);
  position: relative;
  overflow: hidden;
  transition: width 0.55s cubic-bezier(.22, 1, .36, 1);
}

.loader-shimmer {
  position: absolute;
  inset: 0;
  width: 45%;
  background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.35), transparent);
  animation: shimmerSlide 1.4s ease-in-out infinite;
}

.error-banner {
  background: var(--danger-soft);
  border-left: 3px solid var(--danger);
  border-radius: var(--radius-sm);
  padding: 12px 16px;
  color: var(--danger);
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13.5px;
  font-weight: 500;
}
.error-banner button {
  background: none;
  border: none;
  cursor: pointer;
  font-size: 15px;
  color: inherit;
}

.empty-state {
  text-align: center;
  padding: 52px 24px;
  color: var(--ink-soft);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}

/* =========================================================
   TAB 2: RECONCILE & CLUSTERS (CLEAN, NO THRESHOLD)
   ========================================================= */
.reconcile-controls {
  background: var(--surface);
  padding: 22px 24px;
  border: 1px solid var(--hairline);
}

.reconcile-top-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}

.doc-selection-summary {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.warning-text {
  color: var(--danger);
  font-size: 13px;
  font-weight: 500;
  margin: 4px 0;
}

.success-text {
  color: var(--success);
  font-size: 13px;
  font-weight: 500;
  margin: 4px 0;
}

.selection-actions {
  display: flex;
  gap: 14px;
  margin-top: 4px;
}

.btn-link {
  background: none;
  border: none;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--ink-soft);
  border-bottom: 1px solid var(--hairline-strong);
  cursor: pointer;
  padding-bottom: 1px;
}
.btn-link:hover {
  color: var(--ink);
  border-color: var(--ink);
}

.reconcile-actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

/* Dabbe Grid */
.clusters-section {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.section-title h3 {
  font-size: 1.25rem;
  font-weight: 600;
  margin-top: 4px;
}

.dabbe-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 16px;
}

.dabba-card {
  background: var(--surface);
  padding: 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  transition: transform 0.2s ease, box-shadow 0.2s ease;
}

.dabba-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-md);
}

.dabba-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.dabba-badge {
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 500;
  background: var(--dark);
  color: #FFFFFF;
  padding: 3px 9px;
  border-radius: 6px;
}

.docs-tag, .chunks-tag {
  font-family: var(--font-mono);
  font-size: 10.5px;
  background: var(--paper-deep);
  color: var(--ink-soft);
  padding: 3px 8px;
  border-radius: 6px;
}

.passages-stack {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.passage-box {
  background: var(--paper);
  border-left: 2.5px solid var(--ink);
  border-radius: 0 6px 6px 0;
  padding: 10px 12px;
}

.passage-doc {
  display: block;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  color: var(--ink);
  margin-bottom: 4px;
}

.passage-snippet {
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--ink-soft);
  max-height: 90px;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Result Summary Banner */
.result-summary {
  background: var(--dark);
  color: #FFFFFF;
  padding: 24px 28px;
  border-color: var(--hairline-dark);
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 18px;
}

.result-summary .gold { color: #A1A1AA; }

.result-summary h3 {
  font-size: 1.25rem;
  font-weight: 600;
  margin: 6px 0 12px;
}

.result-summary code {
  font-family: var(--font-mono);
  font-size: 0.9em;
  background: rgba(255, 255, 255, 0.1);
  padding: 2px 8px;
  border-radius: 4px;
  color: #FFFFFF;
}

.stats-row { display: flex; gap: 10px; flex-wrap: wrap; }

.stat-pill {
  padding: 5px 12px;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: 11.5px;
}

.stat-pill.danger {
  background: rgba(185, 28, 28, 0.25);
  color: #FCA5A5;
}

.stat-pill.success {
  background: rgba(21, 128, 61, 0.25);
  color: #86EFAC;
}

.summary-right { display: flex; gap: 10px; flex-wrap: wrap; }

.result-summary .btn-ink {
  background: #FFFFFF;
  color: var(--dark);
}
.result-summary .btn-ink:hover { background: #E4E4E7; }
.result-summary .btn-outline {
  background: transparent;
  color: #FFFFFF;
  border-color: var(--hairline-dark);
}
.result-summary .btn-outline:hover {
  border-color: #71717A;
  background: rgba(255, 255, 255, 0.08);
}

/* =========================================================
   TAB 3: HUMAN REVIEW GATE
   ========================================================= */
.review-items-stack {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.conflict-card {
  background: var(--surface);
  padding: 24px 26px;
  display: flex;
  flex-direction: column;
  gap: 16px;
  border-left: 3.5px solid var(--dark);
  transition: box-shadow 0.2s ease, opacity 0.2s ease;
}

.conflict-card:hover { box-shadow: var(--shadow-md); }

.conflict-card.resolved {
  opacity: 0.8;
  border-left-color: var(--success);
  background: #FCFEFD;
}

.card-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
  flex-wrap: wrap;
}

.topic-info h3 {
  font-size: 1.2rem;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--ink);
}

.badges { display: flex; gap: 6px; margin-bottom: 8px; flex-wrap: wrap; }

.tag {
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  padding: 3px 8px;
  border-radius: 999px;
  letter-spacing: 0.06em;
  text-transform: uppercase;
}

.tag-danger { background: var(--danger-soft); color: var(--danger); }
.tag-sev.high { background: var(--paper-deep); color: var(--ink); }
.tag-sev.medium { background: var(--paper-deep); color: var(--ink-soft); }
.tag-status.pending { background: var(--dark); color: #FFFFFF; }
.tag-status.resolved { background: var(--success); color: #FFFFFF; }

.thread-info {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--ink-faint);
  background: var(--paper);
  padding: 3px 9px;
  border-radius: 6px;
}

.conflict-summary {
  font-size: 14px;
  line-height: 1.65;
  color: var(--ink);
}

.citations-container {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.citations-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 12px;
}

.cit-box {
  background: var(--paper);
  padding: 13px 15px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--hairline);
  border-left: 2.5px solid var(--ink);
}

.cit-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  color: var(--ink);
  margin-bottom: 6px;
}

.cit-page {
  background: var(--surface);
  color: var(--ink-soft);
  padding: 2px 7px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
}

.cit-quote {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--ink-soft);
  line-height: 1.55;
}

.card-bottom {
  border-top: 1px solid var(--hairline);
  padding-top: 14px;
}

.actions-group { display: flex; flex-direction: column; gap: 8px; }
.buttons-row { display: flex; gap: 8px; flex-wrap: wrap; }
.buttons-row .btn.sm { padding: 7px 14px; font-size: 12.5px; }

.buttons-row .btn-outline.alert {
  color: var(--danger);
  border-color: rgba(185, 28, 28, 0.3);
}
.buttons-row .btn-outline.alert:hover {
  background: var(--danger-soft);
  border-color: var(--danger);
}

.resolution-badge {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: var(--success-soft);
  color: var(--success);
  padding: 7px 13px;
  border-radius: 6px;
  font-weight: 500;
  font-size: 13px;
}

/* =========================================================
   TAB 4: DELIVERABLES & COMPLIANCE
   ========================================================= */
.deliverable-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  flex-wrap: wrap;
  gap: 16px;
}

.deliverable-actions { display: flex; gap: 8px; }
.deliverables-stack { display: flex; flex-direction: column; gap: 16px; }

.deliverable-card {
  background: var(--surface);
  padding: 24px 28px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  border-top: 2.5px solid var(--dark);
}

.deliv-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}

.deliv-head h3 {
  font-size: 1.25rem;
  font-weight: 600;
  margin-top: 4px;
}

.deliv-date {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--ink-faint);
}

.deliv-text {
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--ink);
  white-space: pre-wrap;
}

.deliv-media-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.deliv-table-wrap {
  border: 1px solid var(--hairline);
  border-radius: 6px;
  overflow: hidden;
  background: var(--surface);
}

.deliv-table-scroll {
  overflow-x: auto;
}

.deliv-exact-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13.5px;
}

.deliv-exact-table th {
  background: var(--paper-deep);
  color: var(--ink);
  font-weight: 600;
  text-align: left;
  padding: 10px 14px;
  border-bottom: 1px solid var(--hairline);
}

.deliv-exact-table td {
  padding: 10px 14px;
  color: var(--ink);
  border-bottom: 1px solid var(--hairline);
  vertical-align: top;
}

.deliv-exact-table tbody tr:last-child td {
  border-bottom: none;
}

.deliv-figure-card {
  margin: 0;
  border: 1px solid var(--hairline);
  border-radius: 6px;
  overflow: hidden;
  background: var(--paper);
}

.deliv-exact-img {
  display: block;
  max-width: 100%;
  max-height: 460px;
  width: auto;
  margin: 12px auto;
  border-radius: 4px;
}

.deliv-media-source {
  padding: 8px 12px;
  background: var(--paper);
  border-top: 1px solid var(--hairline);
  display: flex;
  justify-content: flex-end;
}

.deliv-media-source code {
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 600;
  color: var(--ink);
  background: var(--paper-deep);
  padding: 2px 8px;
  border-radius: 4px;
}

.deliv-citations {
  background: var(--paper);
  padding: 14px 16px;
  border-radius: 6px;
  border-left: 2.5px solid var(--dark);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.citations-row { display: flex; flex-direction: column; gap: 6px; }

.deliv-cit-chip {
  display: flex;
  gap: 10px;
  align-items: baseline;
  font-size: 12.5px;
  color: var(--ink-soft);
}

.deliv-cit-chip code {
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  color: var(--ink);
  background: var(--paper-deep);
  padding: 2px 7px;
  border-radius: 4px;
  white-space: nowrap;
}

.source-truth-selector {
  align-items: flex-end;
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  justify-content: space-between;
  padding: 22px 24px;
  background: var(--surface);
}
.source-truth-selector h3 { font-size: 1.15rem; font-weight: 600; margin: 4px 0; }
.source-truth-selector .field { flex: 1; min-width: 240px; }

.compliance-audit {
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 24px;
  background: var(--surface);
}

.compliance-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 24px;
  justify-content: space-between;
  padding: 16px 18px;
  background: var(--paper);
  border-radius: 6px;
  border: 1px solid var(--hairline);
}
.compliance-summary h3 { font-family: var(--font-mono); font-size: 1rem; color: var(--ink); margin-top: 4px; }
.compliance-summary p { margin-top: 4px; font-weight: 500; }

.compliance-rule { border-top: 1px solid var(--hairline); padding-top: 16px; }
.finalize-deliverable { border-top: 1px solid var(--hairline); display: flex; justify-content: flex-end; padding-top: 18px; }
.compliance-rule-header { display: flex; gap: 14px; justify-content: space-between; align-items: flex-start; }
.compliance-rule-header h3 { font-size: 0.98rem; font-weight: 600; }
.compliance-rule ul { margin-top: 10px; padding-left: 20px; }
.compliance-rule li { margin-top: 6px; font-size: 13.5px; color: var(--ink-soft); }

.compliance-result {
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  padding: 3px 9px;
}
.compliance-result.pass { background: var(--success-soft); color: var(--success); }
.compliance-result.fail { background: var(--danger-soft); color: var(--danger); }
.compliance-result.needs_review { background: var(--paper-deep); color: var(--ink); }
.compliance-result.not_applicable { background: var(--paper-deep); color: var(--ink-soft); }

.rulebook-check-card {
  padding: 20px 22px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  background: var(--surface);
}
.rulebook-card-main {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 18px;
  flex-wrap: wrap;
}
.rulebook-card-main h3 {
  font-size: 1.04rem;
  font-weight: 600;
  margin: 4px 0;
}
.rulebook-card-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}
.rulebook-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 15px;
  border-radius: var(--radius-sm, 6px);
  font-size: 13.5px;
  border: 1px solid var(--hairline);
}
.rulebook-banner.info {
  background: var(--paper-deep);
  color: var(--ink);
}
.rulebook-banner.danger {
  background: var(--danger-soft);
  color: var(--danger);
  border-color: rgba(185, 28, 28, 0.25);
}
.rulebook-banner.success {
  background: var(--success-soft);
  color: var(--success);
  border-color: rgba(21, 128, 61, 0.25);
}

:deep(.cit-inline-pill) {
  display: inline-block;
  font-family: var(--font-mono);
  font-size: 11px;
  background: var(--paper-deep);
  border: 1px solid var(--hairline);
  border-radius: 4px;
  padding: 1px 6px;
  margin-left: 5px;
  color: var(--ink);
}

@media (max-width: 860px) {
  .studio-shell { grid-template-columns: 1fr; }
  .studio-sidebar {
    position: static;
    height: auto;
    border-right: none;
    border-bottom: 1px solid var(--hairline);
  }
  .sidebar-nav { flex-direction: row; flex-wrap: wrap; }
  .snav-item { width: auto; }
  .sidebar-projects { display: none; }
}
</style>
