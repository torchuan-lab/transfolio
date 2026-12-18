/**
 * TransFolio Local Companion Web UI (Zero-build native ES module)
 * Connects strictly to loopback /api/* + SSE /api/jobs/<id>/stream.
 */

import { escapeHtml, renderMarkdown } from "./markdown.js";

const AUTH_TOKEN =
  document.querySelector('meta[name="transfolio-token"]')?.getAttribute("content") || "";

const state = {
  view: "briefing",
  bootstrap: null,
  briefing: { period: "daily", key: "", data: null, loading: false },
  wiki: { topics: [], pending: [], recent: [], lint: null, activeId: null, activeTopic: null },
  dream: { scan: null, lastRun: null, aiRouter: false, backend: "auto", maxTopics: null },
  sources: {
    subtab: "library",
    items: [],
    feeds: [],
    query: "",
    kind: "all",
    artifactFilter: "all",
    selectedIds: new Set(),
    activeId: null,
    activeArtifactKind: "digest",
    activeArtifact: null,
  },
  ask: {
    mode: "qa",
    backend: "auto",
    question: "",
    loading: false,
    result: null,
  },
  drawer: {
    sourceId: null,
    version: null,
    startLine: 1,
    totalLines: 0,
    highlightStart: null,
    highlightEnd: null,
    quote: "",
    title: "",
    hasDigest: false,
  },
  activeCitations: new Map(), // cid -> citation metadata for current rendered view
};

// ---------------------------------------------------------------------------
// API & SSE Helpers
// ---------------------------------------------------------------------------

async function apiGet(path) {
  const res = await fetch(path, { credentials: "same-origin" });
  const json = await res.json().catch(() => ({ ok: false, message: `HTTP ${res.status}` }));
  if (!res.ok || json.ok === false) {
    throw new Error(json.message || `请求失败 (${res.status})`);
  }
  return json.data;
}

async function apiPost(path, body = {}) {
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-TransFolio-Token": AUTH_TOKEN,
    },
    body: JSON.stringify(body),
  });
  const json = await res.json().catch(() => ({ ok: false, message: `HTTP ${res.status}` }));
  if (!res.ok || json.ok === false) {
    throw new Error(json.message || `操作失败 (${res.status})`);
  }
  return json.data;
}

function showToast(title, message = "", variant = "ok", autoHideMs = 4500) {
  const stack = document.getElementById("toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${variant}`;
  el.innerHTML = `
    <div class="toast-head">
      <span>${escapeHtml(title)}</span>
      <button type="button" class="btn-xs btn-subtle toast-x" aria-label="关闭">✕</button>
    </div>
    ${message ? `<div class="toast-log">${escapeHtml(message)}</div>` : ""}
  `;
  el.querySelector(".toast-x").addEventListener("click", () => el.remove());
  stack.appendChild(el);
  if (autoHideMs > 0) {
    setTimeout(() => el.remove(), autoHideMs);
  }
  return el;
}

function runJobWithSSE(label, startPromise) {
  const toast = showToast(`${label}…`, "正在启动后台任务…", "running", 0);
  const logEl = toast.querySelector(".toast-log");
  const headSpan = toast.querySelector(".toast-head span");

  return new Promise((resolve, reject) => {
    startPromise
      .then((job) => {
        const es = new EventSource(`/api/jobs/${encodeURIComponent(job.job_id)}/stream`);
        const lines = [];
        const pushLine = (msg) => {
          if (!msg) return;
          lines.push(msg);
          logEl.textContent = lines.slice(-6).join("\n");
          logEl.scrollTop = logEl.scrollHeight;
        };

        es.addEventListener("progress", (ev) => {
          try {
            const payload = JSON.parse(ev.data);
            pushLine(payload.message);
          } catch (_) {}
        });

        es.addEventListener("done", (ev) => {
          es.close();
          toast.className = "toast ok";
          headSpan.textContent = `✓ ${label}完成`;
          setTimeout(() => toast.remove(), 5500);
          try {
            const payload = JSON.parse(ev.data);
            resolve(payload.result);
          } catch (_) {
            resolve(null);
          }
        });

        es.addEventListener("error", (ev) => {
          es.close();
          toast.className = "toast err";
          headSpan.textContent = `✕ ${label}失败`;
          let errMsg = "任务执行出错";
          if (ev.data) {
            try {
              const payload = JSON.parse(ev.data);
              errMsg = payload?.error?.message || payload?.message || errMsg;
            } catch (_) {}
          }
          pushLine(errMsg);
          reject(new Error(errMsg));
        });
      })
      .catch((err) => {
        toast.className = "toast err";
        headSpan.textContent = `✕ ${label}失败`;
        logEl.textContent = err.message;
        reject(err);
      });
  });
}

// ---------------------------------------------------------------------------
// Theme, Rail & Bootstrap
// ---------------------------------------------------------------------------

function syncThemeIcon() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  const icon = document.getElementById("theme-icon");
  if (icon) icon.textContent = cur === "dark" ? "☀" : "☾";
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try {
    localStorage.setItem("transfolio-theme", next);
  } catch (_) {}
  syncThemeIcon();
}

function renderRailStatus(boot) {
  if (!boot) return;
  const st = boot.status || {};
  const cfg = boot.config || {};
  const pi = boot.pi_runtime || {};
  const slots = (boot.models && boot.models.slots) || {};
  const asr = boot.asr || {};

  document.getElementById("brand-version").textContent = `v${boot.version || ""} · Local Desk`;
  document.getElementById("nav-badge-wiki").textContent = String(st.topics_count ?? 0);
  document.getElementById("nav-badge-sources").textContent = String(st.sources_count ?? 0);
  document.getElementById("rail-autonomy-chip").textContent = cfg.autonomy_mode || "supervised";

  const vpath = document.getElementById("rail-vault-path");
  vpath.textContent = st.vault_path || "";
  vpath.title = st.vault_path || "";

  const localSlot = slots.llm_local;
  const strongSlot = slots.llm_strong;

  const rows = [
    {
      name: "pi Runtime",
      cls: pi.installed ? "online" : "warn",
      val: pi.installed ? `v${pi.version || "ok"}` : "未安装",
    },
    {
      name: "本地 oMLX",
      cls: localSlot?.reachable === true ? "online" : localSlot ? "offline" : "warn",
      val: localSlot?.reachable === true ? shortModel(localSlot.model) : localSlot ? "离线" : "未配置",
    },
    {
      name: "语音 ASR",
      cls: asr.status === "online" ? "online" : asr.status === "configured_remote" ? "online" : "warn",
      val: asr.status === "online" ? "在线" : asr.status === "configured_remote" ? "云端" : "待命",
    },
    {
      name: "云端 Strong",
      cls: strongSlot?.model ? (strongSlot.api_key_env_set ? "online" : "warn") : "warn",
      val: strongSlot?.model ? shortModel(strongSlot.model) : "未配置",
    },
  ];

  const list = document.getElementById("rail-status-list");
  list.innerHTML = rows
    .map(
      (r) =>
        `<li><span class="dot ${r.cls}"></span><span class="st-name">${escapeHtml(r.name)}</span><span class="st-val" title="${escapeHtml(r.val)}">${escapeHtml(r.val)}</span></li>`
    )
    .join("");
}

function applyRuntimeBackend(backend) {
  state.dream.backend = backend;
  state.ask.backend = backend;
  for (const id of ["dream-backend", "ask-backend"]) {
    const select = document.getElementById(id);
    if (select) select.value = backend;
  }
}

function shortModel(name) {
  if (!name) return "-";
  const s = String(name).split("/").pop();
  return s.length > 14 ? s.slice(0, 13) + "…" : s;
}

async function refreshBootstrap() {
  state.bootstrap = await apiGet("/api/bootstrap");
  renderRailStatus(state.bootstrap);
  return state.bootstrap;
}

// ---------------------------------------------------------------------------
// Slide-Over Right Verbatim Evidence Drawer
// ---------------------------------------------------------------------------

let drawerRequest = 0;

async function openEvidenceDrawer({
  sourceId,
  version = null,
  aroundLine = 1,
  highlightStart = null,
  highlightEnd = null,
  quote = "",
  citationId = "",
}) {
  const drawer = document.getElementById("evidence-drawer");
  const backdrop = document.getElementById("evidence-backdrop");
  drawer.hidden = false;
  backdrop.hidden = false;

  document.getElementById("drawer-kicker").textContent = citationId
    ? `VERBATIM EVIDENCE · [${citationId}]`
    : "VERBATIM EVIDENCE";
  document.getElementById("drawer-title").textContent = "正在载入逐字原文…";
  document.getElementById("drawer-meta").innerHTML = "";
  document.getElementById("drawer-range").textContent = "";
  document.getElementById("btn-drawer-prev").disabled = true;
  document.getElementById("btn-drawer-next").disabled = true;
  document.getElementById("btn-drawer-open-digest").hidden = true;
  document.getElementById("drawer-body").innerHTML =
    '<div class="loading-sheet"><div class="spinner"></div></div>';

  const banner = document.getElementById("drawer-quote-banner");
  if (quote) {
    banner.hidden = false;
    banner.innerHTML = `<strong>引用摘录：</strong>“${escapeHtml(quote)}”`;
  } else {
    banner.hidden = true;
  }

  state.drawer = {
    sourceId,
    version,
    startLine: Math.max(1, aroundLine - 25),
    totalLines: 0,
    highlightStart: highlightStart || (aroundLine > 1 ? aroundLine : null),
    highlightEnd: highlightEnd || highlightStart || (aroundLine > 1 ? aroundLine : null),
    quote,
    title: sourceId,
    hasDigest: false,
  };

  await loadDrawerWindow(aroundLine > 1 ? { around_line: aroundLine } : { start_line: 1 });
}

async function loadDrawerWindow(params) {
  const request = ++drawerRequest;
  const { sourceId, version, highlightStart, highlightEnd } = state.drawer;
  const qs = new URLSearchParams();
  if (version) qs.set("version", version);
  if (params.around_line) qs.set("around_line", String(params.around_line));
  else qs.set("start_line", String(params.start_line || 1));
  qs.set("max_lines", "140");

  try {
    const data = await apiGet(`/api/sources/${encodeURIComponent(sourceId)}/evidence?${qs}`);
    if (request !== drawerRequest) return;
    state.drawer.startLine = data.start_line;
    state.drawer.endLine = data.end_line;
    state.drawer.totalLines = data.total_lines;
    state.drawer.version = data.version;
    state.drawer.title = data.title || data.source_id;

    document.getElementById("drawer-title").textContent = state.drawer.title;
    document.getElementById("drawer-meta").innerHTML = `
      <span class="badge badge-neutral">${escapeHtml(data.kind || "source")}</span>
      <span class="mono-dim">${escapeHtml(data.source_id)} · ${escapeHtml(data.version)}</span>
      <span class="mono-dim">共 ${data.total_lines} 行</span>
    `;
    document.getElementById("drawer-range").textContent = `L${data.start_line}–L${data.end_line} / ${data.total_lines}`;
    document.getElementById("btn-drawer-prev").disabled = data.start_line <= 1;
    document.getElementById("btn-drawer-next").disabled = !data.has_more;

    const srcBrief = state.sources.items.find((s) => s.source_id === sourceId);
    const digestBtn = document.getElementById("btn-drawer-open-digest");
    digestBtn.hidden = !(srcBrief && (srcBrief.has_digest || srcBrief.has_polished));

    const lines = String(data.content || "").split("\n");
    const body = document.getElementById("drawer-body");
    body.innerHTML = lines
      .map((text, idx) => {
        const ln = data.start_line + idx;
        const hl =
          highlightStart &&
          ln >= highlightStart &&
          ln <= (highlightEnd || highlightStart);
        return `<div class="ev-line${hl ? " highlight" : ""}" data-line="${ln}"><span class="ev-ln">${ln}</span><span class="ev-text">${escapeHtml(text)}</span></div>`;
      })
      .join("");

    if (highlightStart) {
      const target = body.querySelector(`.ev-line[data-line="${highlightStart}"]`);
      if (target) target.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  } catch (err) {
    if (request !== drawerRequest) return;
    document.getElementById("drawer-body").innerHTML =
      `<div class="empty-state">无法加载原文：${escapeHtml(err.message)}</div>`;
  }
}

function closeEvidenceDrawer() {
  drawerRequest++;
  document.getElementById("evidence-drawer").hidden = true;
  document.getElementById("evidence-backdrop").hidden = true;
}

// ---------------------------------------------------------------------------
// Generic Editorial Modal (Diff / Revert / Settings / Synthesis / Episodes)
// ---------------------------------------------------------------------------

let modalRequest = 0;

function openModal({ kicker = "", title = "", bodyHtml = "", footHtml = "" }) {
  document.getElementById("modal-kicker").textContent = kicker;
  document.getElementById("modal-title").textContent = title;
  document.getElementById("modal-body").innerHTML = bodyHtml;
  document.getElementById("modal-foot").innerHTML = footHtml;
  document.getElementById("modal-backdrop").hidden = false;
  return ++modalRequest;
}

function closeModal() {
  modalRequest++;
  document.getElementById("modal-backdrop").hidden = true;
}

async function openReviewFileModal(reviewPath, title) {
  const request = openModal({
    kicker: "AUTO-PUBLISH DIFF REVIEW",
    title: title || "变更差异审查",
    bodyHtml: '<div class="loading-sheet"><div class="spinner"></div><p>正在读取差异报告…</p></div>',
    footHtml: '<button class="btn-subtle" id="modal-dismiss">关闭</button>',
  });
  document.getElementById("modal-dismiss").onclick = closeModal;
  try {
    const data = await apiGet(`/api/review-file?path=${encodeURIComponent(reviewPath)}`);
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `<div class="prose">${renderMarkdown(data.review_markdown, { citations: false })}</div>`;
  } catch (err) {
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

async function openProposalReviewModal(proposalId, revision) {
  const request = openModal({
    kicker: `PROPOSAL REVIEW · ${proposalId} r${revision}`,
    title: "待批准的本地 Wiki 提案",
    bodyHtml: '<div class="loading-sheet"><div class="spinner"></div></div>',
    footHtml: '<button class="btn-subtle" id="modal-dismiss">关闭</button>',
  });
  document.getElementById("modal-dismiss").onclick = closeModal;
  try {
    const data = await apiGet(`/api/proposals/${encodeURIComponent(proposalId)}/${revision}/review`);
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `<div class="prose">${renderMarkdown(data.review_markdown, { citations: false })}</div>`;
    document.getElementById("modal-foot").innerHTML = `
      <button class="btn-danger" id="btn-prop-reject">拒绝</button>
      <button class="btn-subtle" id="modal-dismiss">取消</button>
      <button class="btn-primary" id="btn-prop-publish">批准并发布</button>
    `;
    document.getElementById("modal-dismiss").onclick = closeModal;
    const reject = document.getElementById("btn-prop-reject");
    const publish = document.getElementById("btn-prop-publish");
    const decide = async (action) => {
      if (request !== modalRequest || publish.disabled) return;
      reject.disabled = publish.disabled = true;
      try {
        await apiPost("/api/proposals/decision", { action, proposal_id: proposalId, revision });
        showToast(action === "publish" ? "已批准发布" : "已拒绝提案", proposalId, "ok");
        if (request !== modalRequest) return;
        closeModal();
        if (action === "publish") await refreshBootstrap();
        await loadWikiView();
      } catch (err) {
        showToast("提案操作失败", err.message, "err");
      } finally {
        if (request === modalRequest) reject.disabled = publish.disabled = false;
      }
    };
    reject.onclick = () => decide("reject");
    publish.onclick = () => decide("publish");
  } catch (err) {
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

async function startSafeRevertFlow(commit, label) {
  const request = openModal({
    kicker: "SAFE 2-STEP GIT REVERT",
    title: `预览撤回：${label || commit.slice(0, 10)}`,
    bodyHtml: '<div class="loading-sheet"><div class="spinner"></div><p>正在生成撤回提案（安全两步机制）…</p></div>',
    footHtml: "",
  });
  try {
    const prop = await apiPost("/api/revert", { commit, reason: "Reverted via TransFolio Companion UI" });
    if (request !== modalRequest) return;
    const revData = await apiGet(
      `/api/proposals/${encodeURIComponent(prop.proposal_id)}/${prop.revision}/review`
    );
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `
      <p style="margin-top:0;color:var(--ink-secondary)">
        ${prop.revert_action === "delete_page" ? "目标版本没有此专题，确认后将移除当前专题页。" : "确认后将恢复下方预览的专题版本。"}
        目标 Git 版本 <code>${escapeHtml(prop.parent_commit)}</code>。撤回会创建一条新的反向提交。
      </p>
      <div class="prose">${renderMarkdown(revData.review_markdown, { citations: false })}</div>
    `;
    document.getElementById("modal-foot").innerHTML = `
      <button class="btn-subtle" id="btn-revert-cancel">取消撤回</button>
      <button class="btn-danger" id="btn-revert-confirm">确认撤回此版本</button>
    `;
    const cancel = document.getElementById("btn-revert-cancel");
    const confirm = document.getElementById("btn-revert-confirm");
    const decide = async (approve) => {
      if (request !== modalRequest || confirm.disabled) return;
      cancel.disabled = confirm.disabled = true;
      try {
        const result = await apiPost("/api/revert", {
          confirm: approve,
          cancel: !approve,
          proposal_id: prop.proposal_id,
          revision: prop.revision,
          seal_sha256: prop.seal_sha256,
        });
        const current = request === modalRequest;
        if (current) closeModal();
        if (approve) {
          showToast("已撤回", `反向 Git 提交 ${result.published_commit}`, "ok");
          if (current) {
            await refreshBootstrap();
            await renderCurrentView();
          }
        } else {
          showToast("已取消撤回", "保留当前专题页与 Git 历史", "ok");
        }
      } catch (err) {
        showToast("撤回操作失败", err.message, "err");
      } finally {
        if (request === modalRequest) cancel.disabled = confirm.disabled = false;
      }
    };
    cancel.onclick = () => decide(false);
    confirm.onclick = () => decide(true);
  } catch (err) {
    if (request !== modalRequest) return;
    document.getElementById("modal-body").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    document.getElementById("modal-foot").innerHTML = `<button class="btn-subtle" id="modal-dismiss">关闭</button>`;
    document.getElementById("modal-dismiss").onclick = closeModal;
  }
}

// ---------------------------------------------------------------------------
// Global Citation & Internal Vault Link Delegation
// ---------------------------------------------------------------------------

function attachProseHandlers(container) {
  container.querySelectorAll(".cite-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cid = btn.getAttribute("data-cite");
      const cite = state.activeCitations.get(cid);
      if (cite) {
        openEvidenceDrawer({
          sourceId: cite.source_id,
          version: cite.version,
          aroundLine: cite.line_start || 1,
          highlightStart: cite.line_start,
          highlightEnd: cite.line_end,
          quote: cite.excerpt || cite.quote || "",
          citationId: cid,
        });
      } else {
        showToast("未找到该引文定位", `引文 [${cid}] 未绑定到当前原文索引`, "err");
      }
    });
  });

  container.querySelectorAll(".vault-link").forEach((link) => {
    link.addEventListener("click", async (e) => {
      e.preventDefault();
      const raw = (link.getAttribute("data-vault-link") || "").replace(/^\.\.\//g, "").replace(/^\.\//g, "");
      const mLib = raw.match(/(?:^|\/)library\/([^/]+)\/([^/]+)\/(digest|polished|skim|translation)\.md$/);
      if (mLib) {
        await openSourceArtifactView(mLib[1], mLib[3]);
        return;
      }
      const mEv = raw.match(/(?:^|\/)sources\/([^/]+)\/([^/]+)\/evidence(?:\.md)?$/);
      if (mEv) {
        openEvidenceDrawer({ sourceId: mEv[1], version: mEv[2], aroundLine: 1 });
        return;
      }
      const mWiki = raw.match(/(?:^|\/)wiki\/([a-z0-9-]+)\.md$/);
      if (mWiki) {
        state.wiki.activeId = mWiki[1];
        switchView("wiki");
        return;
      }
      const mRev = raw.match(/(?:^|\/)((?:reviews|proposals)\/.+\.md)$/);
      if (mRev) {
        openReviewFileModal(mRev[1], "自动发布变更差异");
        return;
      }
      showToast("站内链接", raw, "ok");
    });
  });
}

async function openSourceArtifactView(sourceId, artifactKind = "digest") {
  state.sources.subtab = "library";
  state.sources.activeId = sourceId;
  state.sources.activeArtifactKind = artifactKind;
  await switchView("sources");
}

// ---------------------------------------------------------------------------
// View 1: Today Briefing (Morning Paper Reading Room)
// ---------------------------------------------------------------------------

async function loadBriefingView() {
  const ws = document.getElementById("workspace");
  ws.innerHTML = '<div class="loading-sheet"><div class="spinner"></div><p>正在加载简报…</p></div>';
  const { period, key } = state.briefing;
  const isCurrent = () => state.view === "briefing" && state.briefing.period === period && state.briefing.key === key;
  const qs = new URLSearchParams({ period, show_skipped: "1" });
  if (key) {
    qs.set(period === "weekly" ? "week" : "date", key);
  }
  try {
    const data = await apiGet(`/api/briefing?${qs}`);
    if (!isCurrent()) return;
    state.briefing.data = data;
    const autoCount = (data.memory_health?.auto_published_updates || []).length;
    document.getElementById("nav-badge-briefing").textContent = autoCount > 0 ? `${autoCount} 新` : "";
    renderBriefingView();
    state.briefing.key = data.key || "";
  } catch (err) {
    if (!isCurrent()) return;
    ws.innerHTML = `<div class="view-wrap"><div class="empty-state">加载简报失败：${escapeHtml(err.message)}</div></div>`;
  }
}

function renderBriefingView() {
  const ws = document.getElementById("workspace");
  const d = state.briefing.data;
  if (!d) return;

  const archivedKeys = d.available_keys?.[d.period] || [];
  const keys = archivedKeys.length && !archivedKeys.includes(d.key) ? [d.key, ...archivedKeys] : archivedKeys;
  const stats = d.collection_summary || {};
  const mem = d.memory_health || {};
  const autoUpdates = mem.auto_published_updates || [];
  const highlights = d.highlights || [];
  const pendingCount = (mem.pending_proposals || []).length;
  const staleCount = (mem.stale_topics || []).length;

  const autoHtml = autoUpdates.length
    ? `
      <section class="autolog-banner" aria-label="AI 自动发布更新">
        <div class="autolog-head">
          <div class="autolog-title">
            <span>✦ AI 自主沉淀日志</span>
            <span class="badge badge-gold">${autoUpdates.length} 条自动更新</span>
          </div>
          <span class="mono-dim">每条更新均有逐字引文密封与独立 Git 提交，随时可撤回</span>
        </div>
        <div class="autolog-list">
          ${autoUpdates
            .map(
              (u) => `
            <div class="autolog-row">
              <div class="autolog-row-main">
                <button type="button" class="btn-xs btn-subtle btn-open-topic" data-topic="${escapeHtml(u.topic_id)}">
                  ${escapeHtml(u.title || u.topic_id)}
                </button>
                <span class="badge badge-neutral">${escapeHtml(u.operation || "update")}</span>
                ${
                  u.needs_review
                    ? '<span class="badge badge-crimson">待复核 · 发现观点冲突</span>'
                    : '<span class="badge badge-sage">✓ 引文已密封</span>'
                }
                ${u.commit ? `<span class="mono-dim">${escapeHtml(u.commit.slice(0, 8))}</span>` : ""}
              </div>
              <div class="autolog-row-actions">
                ${
                  u.review_path
                    ? `<button type="button" class="btn-xs btn-subtle btn-view-diff" data-review="${escapeHtml(u.review_path)}" data-title="${escapeHtml(u.title || u.topic_id)}">查看差异</button>`
                    : ""
                }
                ${
                  u.commit
                    ? `<button type="button" class="btn-xs btn-danger btn-revert-commit" data-commit="${escapeHtml(u.commit)}" data-label="${escapeHtml(u.title || u.topic_id)}">撤回</button>`
                    : ""
                }
              </div>
            </div>`
            )
            .join("")}
        </div>
      </section>
    `
    : "";

  const highlightsHtml = highlights.length
    ? `
      <div class="section-head">
        <h2>今日精选速读</h2>
        <span class="mono-dim">点击直接进入 6 段式深读稿或逐字原文</span>
      </div>
      <div class="highlights-grid">
        ${highlights
          .slice(0, 9)
          .map(
            (h) => `
          <article class="highlight-card">
            ${h.cover_url ? `<img class="highlight-cover" src="${escapeHtml(h.cover_url)}" alt="" loading="lazy" />` : ""}
            <div class="highlight-body">
              <div class="highlight-meta">
                <span>${escapeHtml(h.channel || h.category)}</span>
                ${h.overall_score ? `<span class="badge badge-gold">${Number(h.overall_score).toFixed(1)} / 5</span>` : ""}
              </div>
              <h3 class="highlight-title">${escapeHtml(h.title)}</h3>
              <p class="highlight-summary">${escapeHtml(h.one_liner || h.summary)}</p>
              ${
                h.featured_quote?.verbatim_text
                  ? `<blockquote class="highlight-quote">“${escapeHtml(h.featured_quote.verbatim_text)}”</blockquote>`
                  : ""
              }
              <div class="highlight-actions">
                ${
                  h.has_digest
                    ? `<button class="btn-xs btn-primary btn-open-art" data-sid="${escapeHtml(h.source_id)}" data-kind="digest">深读报告</button>`
                    : ""
                }
                ${
                  h.has_polished
                    ? `<button class="btn-xs btn-subtle btn-open-art" data-sid="${escapeHtml(h.source_id)}" data-kind="polished">精炼稿</button>`
                    : ""
                }
                ${
                  h.has_skim
                    ? `<button class="btn-xs btn-subtle btn-open-art" data-sid="${escapeHtml(h.source_id)}" data-kind="skim">速览</button>`
                    : ""
                }
                <button class="btn-xs btn-subtle btn-open-ev" data-sid="${escapeHtml(h.source_id)}" data-ver="${escapeHtml(h.version)}">看原文</button>
              </div>
            </div>
          </article>`
          )
          .join("")}
      </div>
    `
    : "";

  ws.innerHTML = `
    <div class="view-wrap">
      <header class="masthead">
        <div>
          <div class="kicker">TRANSFOLIO MORNING PAPER · ${escapeHtml(d.key || "")}</div>
          <h1>${state.briefing.period === "weekly" ? "本周研究周报" : "今日研究晨报"}</h1>
          <div class="masthead-sub">
            为你汇总最新采集、AI 自主知识沉淀与记忆健康状态
          </div>
        </div>
        <div class="masthead-actions">
          <div class="segmented" role="group" aria-label="晨报周期">
            <button type="button" data-period="daily" class="${state.briefing.period === "daily" ? "active" : ""}">日报</button>
            <button type="button" data-period="weekly" class="${state.briefing.period === "weekly" ? "active" : ""}">周报</button>
          </div>
          ${
            keys.length
              ? `<select class="field-select" id="briefing-key-select" aria-label="选择期号">
                  ${keys.map((k) => `<option value="${escapeHtml(k)}" ${k === d.key ? "selected" : ""}>${escapeHtml(k)}</option>`).join("")}
                 </select>`
              : ""
          }
          <button type="button" class="btn-subtle btn-sm" id="btn-rebuild-briefing">${d.exists ? "更新本期" : "构建本期"}</button>
          ${d.exists ? '<button type="button" class="btn-primary btn-sm" id="btn-go-dream">✦ 运行 Dreaming</button>' : ""}
        </div>
      </header>

      ${d.exists ? `
      <div class="stat-strip">
        <div class="stat-tile">
          <div class="stat-label">本期发现资料</div>
          <div class="stat-num">${stats.sources_discovered ?? 0}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">本期入选精选</div>
          <div class="stat-num">${stats.sources_curated ?? 0}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">AI 自动更新</div>
          <div class="stat-num">${autoUpdates.length}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">待复核 / 过期专题</div>
          <div class="stat-num">${pendingCount + staleCount}</div>
        </div>
      </div>

      ${autoHtml}
      ${highlightsHtml}

      <div class="section-head">
        <h2>完整晨报全文</h2>
        <span class="mono-dim">${escapeHtml(d.index_path || "")}</span>
      </div>
      <section class="sheet">
        ${
          d.markdown
            ? `<div class="prose" id="briefing-prose">${renderMarkdown(d.markdown, { citations: false })}</div>`
            : `<div class="empty-state">
                <p>本期暂无新采集内容。你可以在顶部栏粘贴 YouTube / 播客 / arXiv 链接，或前往「资料与订阅」一键同步。</p>
                <button class="btn-primary btn-sm" id="btn-empty-go-sources">前往资料与订阅</button>
              </div>`
        }
      </section>
      ` : '<div class="empty-state">本期简报尚未生成。</div>'}
    </div>
  `;

  ws.querySelectorAll(".segmented button").forEach((btn) => {
    btn.onclick = () => {
      state.briefing.period = btn.getAttribute("data-period");
      state.briefing.key = "";
      loadBriefingView();
    };
  });

  const sel = document.getElementById("briefing-key-select");
  if (sel) {
    sel.onchange = () => {
      state.briefing.key = sel.value;
      loadBriefingView();
    };
  }

  const buildButton = document.getElementById("btn-rebuild-briefing");
  buildButton.onclick = async () => {
    buildButton.disabled = true;
    try {
      const result = await apiPost("/api/briefing/build", {
        period: d.period,
        [d.period === "weekly" ? "week" : "date"]: d.key,
        include_captured: true,
      });
      showToast(result.reused ? "简报已是最新" : "简报已生成", d.key, "ok");
      if (state.view === "briefing" && state.briefing.period === d.period && state.briefing.key === d.key) {
        await loadBriefingView();
      }
    } catch (err) {
      showToast("构建失败", err.message, "err");
    } finally {
      buildButton.disabled = false;
    }
  };

  document.getElementById("btn-go-dream")?.addEventListener("click", () => switchView("dream"));
  const emptyBtn = document.getElementById("btn-empty-go-sources");
  if (emptyBtn) emptyBtn.onclick = () => switchView("sources");

  ws.querySelectorAll(".btn-open-topic").forEach((b) => {
    b.onclick = () => {
      state.wiki.activeId = b.getAttribute("data-topic");
      switchView("wiki");
    };
  });
  ws.querySelectorAll(".btn-view-diff").forEach((b) => {
    b.onclick = () => openReviewFileModal(b.getAttribute("data-review"), b.getAttribute("data-title"));
  });
  ws.querySelectorAll(".btn-revert-commit").forEach((b) => {
    b.onclick = () => startSafeRevertFlow(b.getAttribute("data-commit"), b.getAttribute("data-label"));
  });
  ws.querySelectorAll(".btn-open-art").forEach((b) => {
    b.onclick = () => openSourceArtifactView(b.getAttribute("data-sid"), b.getAttribute("data-kind"));
  });
  ws.querySelectorAll(".btn-open-ev").forEach((b) => {
    b.onclick = () => openEvidenceDrawer({ sourceId: b.getAttribute("data-sid"), version: b.getAttribute("data-ver") });
  });

  const prose = document.getElementById("briefing-prose");
  if (prose) attachProseHandlers(prose);
}

// ---------------------------------------------------------------------------
// View 2: Wiki & Evolution
// ---------------------------------------------------------------------------

async function loadWikiView() {
  const ws = document.getElementById("workspace");
  ws.innerHTML = '<div class="loading-sheet"><div class="spinner"></div><p>正在加载知识库专题…</p></div>';
  try {
    const data = await apiGet("/api/topics");
    state.wiki.topics = data.topics || [];
    state.wiki.pending = data.pending_proposals || [];
    state.wiki.recent = data.recent_published || [];
    state.wiki.lint = data.lint || null;

    if (!state.wiki.topics.some((t) => t.topic_id === state.wiki.activeId)) {
      state.wiki.activeId = state.wiki.topics[0]?.topic_id || null;
    }

    if (state.wiki.activeId) {
      state.wiki.activeTopic = await apiGet(`/api/topics/${encodeURIComponent(state.wiki.activeId)}`);
    } else {
      state.wiki.activeTopic = null;
    }
    renderWikiView();
  } catch (err) {
    ws.innerHTML = `<div class="view-wrap"><div class="empty-state">加载知识库失败：${escapeHtml(err.message)}</div></div>`;
  }
}

function renderWikiView() {
  const ws = document.getElementById("workspace");
  const { topics, pending, activeTopic, activeId } = state.wiki;

  // Group topics by OKF page type
  const groups = new Map();
  for (const t of topics) {
    const k = t.type || "synthesis";
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(t);
  }

  const pendingHtml = pending.length
    ? `
      <div class="list-group-title">待审批提案 (${pending.length})</div>
      ${pending
        .map(
          (p) => `
        <button type="button" class="list-row btn-open-proposal" data-pid="${escapeHtml(p.proposal_id)}" data-rev="${p.revision}">
          <div class="list-row-title">${escapeHtml(p.topic_id)}</div>
          <div class="list-row-meta">
            <span class="badge badge-gold">pending · r${p.revision}</span>
            <span>${escapeHtml(p.operation || "ingest")}</span>
          </div>
        </button>`
        )
        .join("")}
    `
    : "";

  const sidebarGroupsHtml = Array.from(groups.entries())
    .map(
      ([type, list]) => `
      <div class="list-group-title">${escapeHtml(type)} (${list.length})</div>
      ${list
        .map(
          (t) => `
        <button type="button" class="list-row btn-select-topic${t.topic_id === activeId ? " active" : ""}" data-topic="${escapeHtml(t.topic_id)}">
          <div class="list-row-title">${escapeHtml(t.title || t.topic_id)}</div>
          <div class="list-row-meta">
            <span>${t.source_count ?? 0} 份来源</span>
            ${
              t.status === "needs_review"
                ? '<span class="badge badge-crimson">待复核</span>'
                : t.is_stale
                ? '<span class="badge badge-gold">待更新</span>'
                : '<span class="badge badge-sage">已密封</span>'
            }
          </div>
        </button>`
        )
        .join("")}
    `
    )
    .join("");

  let detailHtml = `
    <div class="empty-state">
      <h2 style="margin-bottom:8px">知识库还是空白画布</h2>
      <p>你已经采集了 <strong>${state.bootstrap?.status?.sources_count ?? 0}</strong> 份资料，前往「Dreaming」一键自动聚类并生成第一批带逐字引文密封的知识专题吧。</p>
      <button type="button" class="btn-primary" id="btn-wiki-to-dream">✦ 启动自动 Dreaming</button>
    </div>
  `;

  state.activeCitations.clear();
  if (activeTopic) {
    const fm = activeTopic.frontmatter || {};
    const cites = activeTopic.verified_citations || [];
    for (const c of cites) {
      state.activeCitations.set(c.citation_id, c);
    }
    const history = activeTopic.history || [];

    detailHtml = `
      <article class="sheet">
        <div style="display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:14px">
          <div>
            <div class="kicker">${escapeHtml(fm.type || "synthesis")} · ${escapeHtml(activeTopic.topic_id)}</div>
            <h1 style="font-size:32px;line-height:1.15">${escapeHtml(fm.title || activeTopic.topic_id)}</h1>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px">
            ${
              fm.status === "needs_review"
                ? '<span class="badge badge-crimson">待复核</span>'
                : activeTopic.is_stale
                ? '<span class="badge badge-gold">stale</span>'
                : '<span class="badge badge-sage">✓ verified-published</span>'
            }
            <span class="badge badge-neutral">${cites.length} 条逐字引文</span>
          </div>
        </div>
        ${
          (fm.tags || []).length
            ? `<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:18px">
                ${fm.tags.map((tag) => `<span class="badge badge-indigo">#${escapeHtml(tag)}</span>`).join("")}
               </div>`
            : ""
        }
        <div class="prose" id="wiki-prose">${renderMarkdown(activeTopic.body || "")}</div>

        ${
          cites.length
            ? `
          <div class="section-head">
            <h2>可溯源逐字引文 (${cites.length})</h2>
            <span class="mono-dim">点击任意卡片打开右侧逐字原文抽屉</span>
          </div>
          <div class="citations-grid">
            ${cites
              .map(
                (c) => `
              <button type="button" class="citation-card" data-cite="${escapeHtml(c.citation_id)}">
                <div class="citation-card-head">
                  <span class="badge badge-gold">[${escapeHtml(c.citation_id)}]</span>
                  <span class="mono-dim">L${c.line_start}–L${c.line_end}${c.timestamp_start ? ` · ${escapeHtml(c.timestamp_start)}` : ""}</span>
                </div>
                <div class="mono-dim">${escapeHtml(c.source_id)}</div>
                <div class="citation-excerpt">“${escapeHtml(c.excerpt)}”</div>
              </button>`
              )
              .join("")}
          </div>`
            : ""
        }

        ${
          history.length
            ? `
          <div class="section-head">
            <h2>Git 演化历史</h2>
            <span class="mono-dim">每笔更新原子提交，支持安全两步撤回</span>
          </div>
          <div class="history-list">
            ${history
              .map(
                (h) => `
              <div class="history-row">
                <div>
                  <span class="mono" style="color:var(--accent)">${escapeHtml(h.short)}</span>
                  <span style="margin-left:8px">${escapeHtml(h.subject)}</span>
                  <span class="mono-dim" style="margin-left:8px">${escapeHtml((h.date || "").slice(0, 16).replace("T", " "))}</span>
                </div>
                <button type="button" class="btn-xs btn-danger btn-revert-topic" data-commit="${escapeHtml(h.commit)}" data-label="${escapeHtml(activeTopic.topic_id)}">撤回</button>
              </div>`
              )
              .join("")}
          </div>`
            : ""
        }
      </article>
    `;
  }

  ws.innerHTML = `
    <div class="view-wrap">
      <header class="masthead">
        <div>
          <div class="kicker">PUBLISHED KNOWLEDGE WIKI · GIT-AUDITED</div>
          <h1>知识库与演化</h1>
          <div class="masthead-sub">正文中的每个 [S1] 均经过逐字物理行号密封校验，点击即定位原文</div>
        </div>
        <div class="masthead-actions">
          <button type="button" class="btn-subtle btn-sm" id="btn-wiki-from-sources">+ 从资料合成新专题</button>
          <button type="button" class="btn-primary btn-sm" id="btn-wiki-dream">✦ 自动 Dreaming</button>
        </div>
      </header>

      <div class="split-layout">
        <aside class="list-panel">
          ${pendingHtml}
          ${sidebarGroupsHtml || '<div class="empty-state" style="padding:20px;font-size:13px">暂无已发布专题</div>'}
        </aside>
        <div>${detailHtml}</div>
      </div>
    </div>
  `;

  document.getElementById("btn-wiki-dream").onclick = () => switchView("dream");
  document.getElementById("btn-wiki-from-sources").onclick = () => {
    state.sources.subtab = "library";
    switchView("sources");
  };
  const emptyDream = document.getElementById("btn-wiki-to-dream");
  if (emptyDream) emptyDream.onclick = () => switchView("dream");

  ws.querySelectorAll(".btn-select-topic").forEach((btn) => {
    btn.onclick = async () => {
      state.wiki.activeId = btn.getAttribute("data-topic");
      state.wiki.activeTopic = await apiGet(`/api/topics/${encodeURIComponent(state.wiki.activeId)}`);
      renderWikiView();
    };
  });

  ws.querySelectorAll(".btn-open-proposal").forEach((btn) => {
    btn.onclick = () => openProposalReviewModal(btn.getAttribute("data-pid"), Number(btn.getAttribute("data-rev")));
  });

  ws.querySelectorAll(".citation-card").forEach((card) => {
    card.onclick = () => {
      const cid = card.getAttribute("data-cite");
      const c = state.activeCitations.get(cid);
      if (c) {
        openEvidenceDrawer({
          sourceId: c.source_id,
          version: c.version,
          aroundLine: c.line_start,
          highlightStart: c.line_start,
          highlightEnd: c.line_end,
          quote: c.excerpt,
          citationId: cid,
        });
      }
    };
  });

  ws.querySelectorAll(".btn-revert-topic").forEach((btn) => {
    btn.onclick = () => startSafeRevertFlow(btn.getAttribute("data-commit"), btn.getAttribute("data-label"));
  });

  const prose = document.getElementById("wiki-prose");
  if (prose) attachProseHandlers(prose);
}

// ---------------------------------------------------------------------------
// View 3: Dreaming Engine (Two-Stage Trigger Scanner + Autonomous Executor)
// ---------------------------------------------------------------------------

async function loadDreamView() {
  renderDreamView();
  if (!state.dream.scan) {
    try {
      state.dream.scan = await apiGet("/api/dream/scan");
      const cnt = state.dream.scan?.candidates_count ?? 0;
      document.getElementById("nav-badge-dream").textContent = cnt > 0 ? String(cnt) : "";
      renderDreamView();
    } catch (_) {}
  }
}

function renderDreamView() {
  const ws = document.getElementById("workspace");
  const scan = state.dream.scan;
  const lastRun = state.dream.lastRun;
  const cfg = state.bootstrap?.dream_config || {};
  const cands = scan?.candidates || [];
  const autonomous = state.bootstrap?.config?.autonomy_mode === "autonomous";
  const dreamSkipMessages = {
    dream_disabled: "已关闭自动 Dreaming。",
    budget_exhausted: "本次或今日专题额度已用完。",
    cooldown: "候选专题仍在冷却期。",
    dream_in_progress: "已有一次 Dreaming 正在运行。",
    no_candidates: "当前没有合格候选。",
    candidate_unavailable: "该专题已不在可执行的规则候选中。",
  };

  ws.innerHTML = `
    <div class="view-wrap">
      <header class="masthead">
        <div>
          <div class="kicker">TWO-STAGE AUTONOMOUS CONSOLIDATION</div>
          <h1>Dreaming 自动消化引擎</h1>
          <div class="masthead-sub">规则预览零模型调用。语义预览向所选后端发送最多 40 个专题和 30 份近期资料的标题、标签、摘要等元数据。预览只读。</div>
        </div>
        <div class="masthead-actions">
          <button type="button" class="btn-subtle" id="btn-dream-scan-rule">规则预览</button>
          <button type="button" class="btn-subtle" id="btn-dream-scan-ai">AI 语义预览</button>
          <button type="button" class="btn-primary" id="btn-dream-run">执行 Dreaming</button>
        </div>
      </header>

      <section class="card" style="margin-bottom:20px">
        <div class="form-grid">
          <div class="form-field">
            <label for="dream-backend">执行引擎 Backend</label>
            <select id="dream-backend" class="field-select">
              ${["auto", "pi", "api", "local"]
                .map((b) => `<option value="${b}" ${state.dream.backend === b ? "selected" : ""}>${b}</option>`)
                .join("")}
            </select>
            <div class="form-hint">local 使用本机模型。auto 按配置选择后端，pi 和 api 可使用外部模型。外部调用可能计费。</div>
          </div>
          <div class="form-field">
            <label for="dream-max">单次最多处理专题数</label>
            <input id="dream-max" type="number" min="0" max="${cfg.max_topics_per_run ?? 3}" class="field-input" value="${state.dream.maxTopics ?? cfg.max_topics_per_run ?? 3}" />
            <div class="form-hint">每日上限：${cfg.max_topics_per_day ?? 5}，冷却：${cfg.cooldown_hours ?? 12}h</div>
          </div>
          <div class="form-field">
            <label>高级选项</label>
            <label class="toggle-chip" style="padding-left:0">
              <input type="checkbox" id="dream-ai-toggle" ${state.dream.aiRouter ? "checked" : ""} />
              <span>执行时额外调用 AI 语义路由</span>
            </label>
            <label class="toggle-chip" style="padding-left:0">
              <input type="checkbox" id="dream-publish" autocomplete="off" ${autonomous ? "" : "disabled"} />
              <span>本次验证通过后写入本地 Wiki 和 Git</span>
            </label>
            <label class="toggle-chip" style="padding-left:0">
              <input type="checkbox" id="dream-brief-toggle" autocomplete="off" />
              <span>本次写入 Wiki 后刷新今日简报</span>
            </label>
          </div>
        </div>
        <p class="form-hint">执行会向所选后端发送待处理专题和引用资料的证据片段，模型可能多次调用。默认生成待批准提案，自主模式可授权本次写入本地 Wiki 和 Git。</p>
      </section>

      ${
        lastRun
          ? `
        <section class="autolog-banner" style="margin-bottom:20px">
          <div class="autolog-head">
            <div class="autolog-title">最近一次 Dreaming 执行结果</div>
            <span class="mono-dim">完成 ${lastRun.executed?.length || 0} · 失败 ${lastRun.failed?.length || 0} · 延后 ${lastRun.deferred?.length || 0}</span>
          </div>
          ${lastRun.skipped_reason ? `<p>${escapeHtml(dreamSkipMessages[lastRun.skipped_reason] || lastRun.skipped_reason)}</p>` : ""}
          <div class="autolog-list">
            ${(lastRun.executed || [])
              .map(
                (r) => `
              <div class="autolog-row">
                <div class="autolog-row-main">
                  <span class="badge badge-sage">✓ ${escapeHtml(r.operation)}</span>
                  <button type="button" class="btn-xs btn-subtle btn-dream-open-topic" data-topic="${escapeHtml(r.topic_id)}">${escapeHtml(r.topic_id)}</button>
                  <span class="mono-dim">${r.status === "pending" ? "待批准" : r.status === "published" ? "已写入本地 Wiki" : escapeHtml(r.status || "")}</span>
                  ${r.needs_review ? '<span class="badge badge-crimson">待复核 · needs_review</span>' : ""}
                  ${r.status === "pending" && r.has_conflict ? '<span class="badge badge-crimson">发现证据冲突</span>' : ""}
                </div>
                ${r.published_commit ? `
                  <span class="mono-dim" title="${escapeHtml(r.published_commit)}">${escapeHtml(r.published_commit.slice(0, 12))}</span>
                  <button type="button" class="btn-xs btn-danger btn-dream-revert" data-commit="${escapeHtml(r.published_commit)}" data-label="${escapeHtml(r.topic_id)}">撤回</button>
                ` : ""}
              </div>`
              )
              .join("")}
            ${(lastRun.failed || [])
              .map(
                (f) => `
              <div class="autolog-row">
                <div class="autolog-row-main">
                  <span class="badge badge-crimson">✕ ${escapeHtml(f.topic_id)}</span>
                  <span>${escapeHtml(f.message)}</span>
                </div>
              </div>`
              )
              .join("")}
          </div>
        </section>`
          : ""
      }

      <div class="section-head">
        <h2>待消化候选队列 (${cands.length})</h2>
        <span class="mono-dim">
          ${scan ? `近期资料 ${scan.recent_sources_count} 份 · AI 路由状态：${scan.ai_router?.status || "disabled"}` : "尚未扫描"}
        </span>
      </div>

      ${
        cands.length
          ? `<div class="dream-list">
              ${cands
                .map(
                  (c, idx) => `
                <article class="dream-card">
                  <div class="dream-card-head">
                    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">
                      <span class="badge ${c.operation === "synthesize" ? "badge-indigo" : "badge-gold"}">${escapeHtml(c.operation)}</span>
                      <strong style="font-size:16px">${escapeHtml(c.title || c.topic_id)}</strong>
                      <span class="mono-dim">${escapeHtml(c.topic_id)}</span>
                    </div>
                    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
                      ${(c.triggers || []).map((tr) => `<span class="badge badge-neutral">${escapeHtml(tr)}</span>`).join("")}
                      ${(c.triggers || []).some((trigger) => !trigger.startsWith("AI_")) ? `<button type="button" class="btn-xs btn-primary btn-run-single-cand" data-idx="${idx}">执行规则候选</button>` : ""}
                    </div>
                  </div>
                  <div style="font-size:13px;color:var(--ink-secondary)">
                    ${(c.reasons || []).map((r) => `<div>• ${escapeHtml(r)}</div>`).join("")}
                  </div>
                  <div style="display:flex;flex-wrap:wrap;gap:6px">
                    ${(c.add_source_ids || [])
                      .map((sid) => `<span class="badge badge-neutral">${escapeHtml(sid)}</span>`)
                      .join("")}
                  </div>
                </article>`
                )
                .join("")}
            </div>`
          : `<div class="empty-state">
              <p>当前没有候选。可选择 AI 语义预览来查找更多相关资料。</p>
            </div>`
      }
    </div>
  `;

  document.getElementById("dream-backend").onchange = (e) => (state.dream.backend = e.target.value);
  document.getElementById("dream-max").onchange = (e) => (state.dream.maxTopics = Math.trunc(Math.max(0, Number(e.target.value))));
  document.getElementById("dream-ai-toggle").onchange = (e) => (state.dream.aiRouter = e.target.checked);

  document.getElementById("btn-dream-scan-rule").onclick = async () => {
    try {
      state.dream.scan = await apiGet("/api/dream/scan");
      document.getElementById("nav-badge-dream").textContent = String(state.dream.scan.candidates_count || "");
      renderDreamView();
      showToast("规则扫描完成", `发现 ${state.dream.scan.candidates_count} 个候选`, "ok");
    } catch (err) {
      showToast("扫描失败", err.message, "err");
    }
  };

  document.getElementById("btn-dream-scan-ai").onclick = async () => {
    try {
      const res = await runJobWithSSE(
        "AI 语义路由扫描",
        apiPost("/api/dream/scan", { ai_router: true, backend: state.dream.backend })
      );
      state.dream.scan = res;
      document.getElementById("nav-badge-dream").textContent = String(res?.candidates_count || "");
      renderDreamView();
    } catch (_) {}
  };

  const publishToggle = document.getElementById("dream-publish");
  const briefingToggle = document.getElementById("dream-brief-toggle");
  const consumeWriteOptions = () => {
    const options = { publish: publishToggle.checked, build_briefing: briefingToggle.checked };
    publishToggle.checked = briefingToggle.checked = false;
    return options;
  };
  document.getElementById("btn-dream-run").onclick = async () => {
    try {
      const res = await runJobWithSSE(
        "自动 Dreaming 消化",
        apiPost("/api/dream/run", {
          max_topics: state.dream.maxTopics,
          ai_router: state.dream.aiRouter,
          backend: state.dream.backend,
          ...consumeWriteOptions(),
        })
      );
      state.dream.lastRun = res;
      await refreshBootstrap();
      state.dream.scan = await apiGet("/api/dream/scan");
      renderDreamView();
    } catch (_) {}
  };

  ws.querySelectorAll(".btn-run-single-cand").forEach((btn) => {
    btn.onclick = async () => {
      const c = cands[Number(btn.getAttribute("data-idx"))];
      if (!c) return;
      try {
        const res = await runJobWithSSE(
          `执行专题 ${c.topic_id}`,
          apiPost("/api/dream/run", {
            topic_id: c.topic_id,
            max_topics: state.dream.maxTopics,
            backend: state.dream.backend,
            ...consumeWriteOptions(),
          })
        );
        state.dream.lastRun = res;
        await refreshBootstrap();
        state.dream.scan = await apiGet("/api/dream/scan");
        renderDreamView();
      } catch (_) {}
    };
  });

  ws.querySelectorAll(".btn-dream-revert").forEach((btn) => {
    btn.onclick = () => startSafeRevertFlow(btn.getAttribute("data-commit"), btn.getAttribute("data-label"));
  });
  ws.querySelectorAll(".btn-dream-open-topic").forEach((b) => {
    b.onclick = () => {
      state.wiki.activeId = b.getAttribute("data-topic");
      switchView("wiki");
    };
  });
}

// ---------------------------------------------------------------------------
// View 4: Sources & Feeds (Library + Deep Digest Reader + Subscriptions)
// ---------------------------------------------------------------------------

async function loadSourcesView() {
  const ws = document.getElementById("workspace");
  ws.innerHTML = '<div class="loading-sheet"><div class="spinner"></div><p>正在加载资料库与订阅频道…</p></div>';
  try {
    const [srcData, feedData] = await Promise.all([apiGet("/api/sources"), apiGet("/api/feeds")]);
    state.sources.items = srcData.sources || [];
    state.sources.feeds = feedData.subscriptions || [];
    if (!state.sources.activeId && state.sources.items.length) {
      const first =
        state.sources.items.find((s) => s.has_digest) ||
        state.sources.items.find((s) => s.has_polished) ||
        state.sources.items[0];
      state.sources.activeId = first.source_id;
      state.sources.activeArtifactKind = first.has_digest
        ? "digest"
        : first.has_polished
        ? "polished"
        : first.has_skim
        ? "skim"
        : "digest";
    }
    if (state.sources.subtab === "library" && state.sources.activeId) {
      await loadActiveSourceArtifact();
    }
    renderSourcesView();
  } catch (err) {
    ws.innerHTML = `<div class="view-wrap"><div class="empty-state">加载资料失败：${escapeHtml(err.message)}</div></div>`;
  }
}

async function loadActiveSourceArtifact() {
  const sid = state.sources.activeId;
  if (!sid) return;
  try {
    state.sources.activeArtifact = await apiGet(
      `/api/sources/${encodeURIComponent(sid)}/artifact?kind=${encodeURIComponent(state.sources.activeArtifactKind)}`
    );
  } catch (_) {
    state.sources.activeArtifact = { exists: false, source_id: sid, kind: state.sources.activeArtifactKind };
  }
}

function filteredSources() {
  const q = state.sources.query.trim().toLowerCase();
  return state.sources.items.filter((s) => {
    if (state.sources.kind !== "all" && s.kind !== state.sources.kind) return false;
    if (state.sources.artifactFilter === "digest" && !s.has_digest) return false;
    if (state.sources.artifactFilter === "polished" && !s.has_polished) return false;
    if (!q) return true;
    const hay = `${s.title} ${s.source_id} ${(s.tags || []).join(" ")} ${s.one_liner || ""}`.toLowerCase();
    return hay.includes(q);
  });
}

function renderSourcesView() {
  const ws = document.getElementById("workspace");
  const subtab = state.sources.subtab;

  const headerHtml = `
    <header class="masthead">
      <div>
        <div class="kicker">SOURCES LIBRARY & SUBSCRIPTIONS</div>
        <h1>资料库与订阅源</h1>
        <div class="masthead-sub">共 ${state.sources.items.length} 份已入库资料 · ${state.sources.feeds.length} 个已订阅频道</div>
      </div>
      <div class="masthead-actions">
        <div class="segmented">
          <button type="button" data-subtab="library" class="${subtab === "library" ? "active" : ""}">资料库 (${state.sources.items.length})</button>
          <button type="button" data-subtab="feeds" class="${subtab === "feeds" ? "active" : ""}">订阅频道 (${state.sources.feeds.length})</button>
        </div>
        <button type="button" class="btn-primary btn-sm" id="btn-sync-feeds">↻ 同步订阅</button>
      </div>
    </header>
  `;

  if (subtab === "feeds") {
    ws.innerHTML = `
      <div class="view-wrap">
        ${headerHtml}
        <section class="card" style="margin-bottom:20px">
          <form id="feed-add-form" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
            <input type="text" id="feed-add-input" class="field-input" style="flex:1;min-width:260px" placeholder="粘贴 YouTube 频道、Apple Podcasts / RSS 链接，或输入 arXiv 主题关键词（如 JEPA）…" required />
            <label class="toggle-chip">
              <input type="checkbox" id="feed-include-shorts" />
              <span>包含 Shorts 短视频</span>
            </label>
            <button type="submit" class="btn-primary btn-sm">+ 添加订阅</button>
          </form>
        </section>

        <div class="dream-list">
          ${
            state.sources.feeds.length
              ? state.sources.feeds
                  .map((f) => {
                    const feedTarget = f.target || f.url || f.resolved_feed_url || "";
                    const curMode = f.mode || f.policy?.mode || "notify";
                    const modeLabels = [
                      ["notify", "仅通知 (notify)"],
                      ["capture", "自动采集 (capture)"],
                      ["skim", "采集+速览 (skim)"],
                      ["digest", "采集+深读 (digest)"],
                    ];
                    return `
              <article class="dream-card">
                <div class="dream-card-head">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">
                    <span class="badge badge-indigo">${escapeHtml(f.kind || "feed")}</span>
                    <strong>${escapeHtml(f.name || f.sub_id)}</strong>
                    <span class="mono-dim">${escapeHtml(f.sub_id)}</span>
                  </div>
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px">
                    <select class="field-select btn-xs feed-mode-select" data-sub="${escapeHtml(f.sub_id)}" data-prev="${escapeHtml(curMode)}">
                      ${modeLabels
                        .map(([m, lbl]) => `<option value="${m}" ${curMode === m ? "selected" : ""}>${lbl}</option>`)
                        .join("")}
                    </select>
                    ${
                      feedTarget && f.kind !== "research_topic"
                        ? `<button type="button" class="btn-xs btn-subtle btn-feed-episodes" data-url="${escapeHtml(feedTarget)}" data-name="${escapeHtml(f.name || f.sub_id)}">浏览最新节目</button>`
                        : ""
                    }
                    <button type="button" class="btn-xs btn-danger btn-feed-remove" data-sub="${escapeHtml(f.sub_id)}">移除</button>
                  </div>
                </div>
                <div class="mono-dim">${escapeHtml(feedTarget || f.query || "")}</div>
              </article>`;
                  })
                  .join("")
              : '<div class="empty-state">尚未添加任何频道订阅，在上方粘贴 YouTube / 播客链接即可订阅。</div>'
          }
        </div>
      </div>
    `;
    bindSourcesCommonHandlers(ws);
    bindFeedsHandlers(ws);
    return;
  }

  // Library subtab
  const list = filteredSources();
  const activeBrief = state.sources.items.find((s) => s.source_id === state.sources.activeId);
  const art = state.sources.activeArtifact;
  const selCount = state.sources.selectedIds.size;

  ws.innerHTML = `
    <div class="view-wrap">
      ${headerHtml}
      <div class="toolbar">
        <input type="search" id="src-search-input" class="field-input" style="flex:1;min-width:220px" placeholder="搜索标题、ID、标签或摘要…" value="${escapeHtml(state.sources.query)}" />
        <select id="src-kind-filter" class="field-select">
          <option value="all" ${state.sources.kind === "all" ? "selected" : ""}>全部类型</option>
          <option value="transcript" ${state.sources.kind === "transcript" ? "selected" : ""}>播客 / 视频</option>
          <option value="paper" ${state.sources.kind === "paper" ? "selected" : ""}>论文</option>
          <option value="article" ${state.sources.kind === "article" ? "selected" : ""}>文章 / 笔记</option>
        </select>
        <select id="src-art-filter" class="field-select">
          <option value="all" ${state.sources.artifactFilter === "all" ? "selected" : ""}>全部状态</option>
          <option value="digest" ${state.sources.artifactFilter === "digest" ? "selected" : ""}>已有 6 段深读稿</option>
          <option value="polished" ${state.sources.artifactFilter === "polished" ? "selected" : ""}>已有逐字精炼稿</option>
        </select>
      </div>

      ${
        selCount > 0
          ? `<div class="selection-bar">
              <span>已勾选 <strong>${selCount}</strong> 份资料</span>
              <div style="display:flex;gap:8px">
                <button type="button" class="btn-subtle btn-sm" id="btn-clear-sel">清空选择</button>
                <button type="button" class="btn-primary btn-sm" id="btn-synth-selected">✦ 合成新知识专题</button>
              </div>
            </div>`
          : ""
      }

      <div class="split-layout">
        <aside class="list-panel">
          ${
            list.length
              ? list
                  .map(
                    (s) => `
              <div class="source-check-row">
                <input type="checkbox" class="src-check" data-sid="${escapeHtml(s.source_id)}" ${state.sources.selectedIds.has(s.source_id) ? "checked" : ""} aria-label="选择 ${escapeHtml(s.title)}" />
                <button type="button" class="list-row btn-select-src${s.source_id === state.sources.activeId ? " active" : ""}" data-sid="${escapeHtml(s.source_id)}">
                  <div class="list-row-title">${escapeHtml(s.title)}</div>
                  <div class="list-row-meta">
                    <span>${escapeHtml(s.kind)}</span>
                    ${s.has_digest ? '<span class="badge badge-sage">深读</span>' : ""}
                    ${s.has_polished ? '<span class="badge badge-gold">精炼</span>' : ""}
                    ${s.privacy_scope === "local_only" ? '<span class="badge badge-crimson">仅本地</span>' : ""}
                  </div>
                </button>
              </div>`
                  )
                  .join("")
              : '<div class="empty-state" style="padding:20px;font-size:13px">没有匹配的资料</div>'
          }
        </aside>

        <section class="sheet">
          ${
            activeBrief
              ? `
            <div style="display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:14px">
              <div>
                <div class="kicker">${escapeHtml(activeBrief.kind)} · ${escapeHtml(activeBrief.source_id)} (${escapeHtml(activeBrief.version)})</div>
                <h2 style="font-size:26px;line-height:1.2">${escapeHtml(activeBrief.title)}</h2>
              </div>
              <button type="button" class="btn-subtle btn-sm" id="btn-src-open-evidence">查看逐字原文证据</button>
            </div>
            <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:18px;padding-bottom:14px;border-bottom:1px solid var(--border-subtle)">
              ${[
                ["digest", "6 段深读稿", activeBrief.has_digest],
                ["polished", "逐字精炼稿", activeBrief.has_polished],
                ["skim", "速览卡片", activeBrief.has_skim],
                ["translation", "双语译文", activeBrief.has_translation],
              ]
                .map(
                  ([k, lbl, exists]) => `
                <button type="button" class="mode-pill btn-art-tab${state.sources.activeArtifactKind === k ? " active" : ""}" data-kind="${k}">
                  ${lbl}${exists ? " ✓" : ""}
                </button>`
                )
                .join("")}
            </div>
            ${
              art && art.exists
                ? `<div class="prose" id="src-art-prose">${renderMarkdown(art.markdown, { citations: false })}</div>`
                : `<div class="empty-state">
                    <p>该资料尚未生成「${escapeHtml(state.sources.activeArtifactKind)}」，你可以先点击右上角「查看逐字原文证据」直接阅读原始转录/全文。</p>
                    <button type="button" class="btn-primary btn-sm" id="btn-empty-open-ev">打开原文证据抽屉</button>
                  </div>`
            }
          `
              : '<div class="empty-state">从左侧选择任意一份资料开始阅读。</div>'
          }
        </section>
      </div>
    </div>
  `;

  bindSourcesCommonHandlers(ws);

  const searchInput = document.getElementById("src-search-input");
  searchInput.oninput = (e) => {
    state.sources.query = e.target.value;
    renderSourcesView();
    const nextEl = document.getElementById("src-search-input");
    if (nextEl) {
      nextEl.focus();
      nextEl.setSelectionRange(nextEl.value.length, nextEl.value.length);
    }
  };
  document.getElementById("src-kind-filter").onchange = (e) => {
    state.sources.kind = e.target.value;
    renderSourcesView();
  };
  document.getElementById("src-art-filter").onchange = (e) => {
    state.sources.artifactFilter = e.target.value;
    renderSourcesView();
  };

  ws.querySelectorAll(".src-check").forEach((cb) => {
    cb.onchange = () => {
      const sid = cb.getAttribute("data-sid");
      if (cb.checked) state.sources.selectedIds.add(sid);
      else state.sources.selectedIds.delete(sid);
      renderSourcesView();
    };
  });

  ws.querySelectorAll(".btn-select-src").forEach((btn) => {
    btn.onclick = async () => {
      const sid = btn.getAttribute("data-sid");
      state.sources.activeId = sid;
      const brief = state.sources.items.find((s) => s.source_id === sid);
      if (brief) {
        state.sources.activeArtifactKind = brief.has_digest
          ? "digest"
          : brief.has_polished
          ? "polished"
          : brief.has_skim
          ? "skim"
          : "digest";
      }
      await loadActiveSourceArtifact();
      renderSourcesView();
    };
  });

  ws.querySelectorAll(".btn-art-tab").forEach((btn) => {
    btn.onclick = async () => {
      state.sources.activeArtifactKind = btn.getAttribute("data-kind");
      await loadActiveSourceArtifact();
      renderSourcesView();
    };
  });

  const openEv = () => {
    if (activeBrief) openEvidenceDrawer({ sourceId: activeBrief.source_id, version: activeBrief.version });
  };
  const evBtn = document.getElementById("btn-src-open-evidence");
  if (evBtn) evBtn.onclick = openEv;
  const emptyEvBtn = document.getElementById("btn-empty-open-ev");
  if (emptyEvBtn) emptyEvBtn.onclick = openEv;

  const clearBtn = document.getElementById("btn-clear-sel");
  if (clearBtn) {
    clearBtn.onclick = () => {
      state.sources.selectedIds.clear();
      renderSourcesView();
    };
  }
  const synthBtn = document.getElementById("btn-synth-selected");
  if (synthBtn) synthBtn.onclick = openSynthesizeModal;

  const prose = document.getElementById("src-art-prose");
  if (prose) attachProseHandlers(prose);
}

function bindSourcesCommonHandlers(ws) {
  ws.querySelectorAll(".segmented button[data-subtab]").forEach((btn) => {
    btn.onclick = async () => {
      state.sources.subtab = btn.getAttribute("data-subtab");
      if (state.sources.subtab === "library" && state.sources.activeId) {
        await loadActiveSourceArtifact();
      }
      renderSourcesView();
    };
  });
  document.getElementById("btn-sync-feeds").onclick = async () => {
    try {
      await runJobWithSSE(
        "同步订阅频道",
        apiPost("/api/feeds/sync", { build_briefing: true, dream: false })
      );
      await refreshBootstrap();
      await loadSourcesView();
    } catch (_) {}
  };
}

function bindFeedsHandlers(ws) {
  document.getElementById("feed-add-form").onsubmit = async (e) => {
    e.preventDefault();
    const val = document.getElementById("feed-add-input").value.trim();
    const includeShorts = document.getElementById("feed-include-shorts").checked;
    if (!val) return;
    const isUrl = /^https?:\/\//i.test(val);
    try {
      await apiPost("/api/feeds/add", {
        url: isUrl ? val : undefined,
        topic: isUrl ? undefined : val,
        include_shorts: includeShorts,
      });
      showToast("订阅成功", val, "ok");
      await refreshBootstrap();
      await loadSourcesView();
    } catch (err) {
      showToast("订阅失败", err.message, "err");
    }
  };

  ws.querySelectorAll(".feed-mode-select").forEach((sel) => {
    sel.onchange = async () => {
      const subId = sel.getAttribute("data-sub");
      const prevMode = sel.getAttribute("data-prev") || "notify";
      const nextMode = sel.value;
      try {
        const updated = await apiPost("/api/feeds/policy", { sub_id: subId, mode: nextMode });
        sel.setAttribute("data-prev", updated?.mode || nextMode);
        const item = state.sources.feeds.find((f) => f.sub_id === subId);
        if (item) item.mode = updated?.mode || nextMode;
        showToast("已更新同步策略", `${subId} → ${nextMode}`, "ok");
      } catch (err) {
        sel.value = prevMode;
        showToast("更新策略失败", err.message, "err");
      }
    };
  });

  ws.querySelectorAll(".btn-feed-remove").forEach((btn) => {
    btn.onclick = async () => {
      const subId = btn.getAttribute("data-sub");
      if (!confirm(`确定移除订阅 ${subId} ？（已采集的资料不会被删除）`)) return;
      try {
        await apiPost("/api/feeds/remove", { sub_id: subId });
        showToast("已移除订阅", subId, "ok");
        await loadSourcesView();
      } catch (err) {
        showToast("移除失败", err.message, "err");
      }
    };
  });

  ws.querySelectorAll(".btn-feed-episodes").forEach((btn) => {
    btn.onclick = async () => {
      const url = btn.getAttribute("data-url");
      const name = btn.getAttribute("data-name");
      openModal({
        kicker: "LATEST EPISODES (SHORTS FILTERED)",
        title: name || "最新节目",
        bodyHtml: '<div class="loading-sheet"><div class="spinner"></div><p>正在拉取频道最新节目…</p></div>',
        footHtml: '<button class="btn-subtle" id="modal-dismiss">关闭</button>',
      });
      document.getElementById("modal-dismiss").onclick = closeModal;
      try {
        const data = await apiPost("/api/feeds/episodes", { url, limit: 12, include_shorts: false });
        const eps = data.items || data.episodes || [];
        document.getElementById("modal-body").innerHTML = eps.length
          ? `<div class="dream-list">
              ${eps
                .map(
                  (ep) => `
                <div class="autolog-row">
                  <div style="flex:1;min-width:220px">
                    <div style="font-weight:600">${escapeHtml(ep.title || ep.url)}</div>
                    <div class="mono-dim">${escapeHtml((ep.published || "").slice(0, 10))}${ep.duration_display && ep.duration_display !== "-" ? ` · ${escapeHtml(ep.duration_display)}` : ""}${ep.already_captured ? " · ✓ 已采集" : ""}</div>
                  </div>
                  <button type="button" class="btn-xs ${ep.already_captured ? "btn-subtle" : "btn-primary"} btn-cap-ep" data-url="${escapeHtml(ep.url || url)}" data-episode="${escapeHtml(ep.episode_hint || "")}" data-title="${escapeHtml(ep.title || "")}">${ep.already_captured ? "重新采集" : "采集此期"}</button>
                </div>`
                )
                .join("")}
             </div>`
          : '<div class="empty-state">未发现最新长节目。</div>';
        document.querySelectorAll(".btn-cap-ep").forEach((b) => {
          b.onclick = async () => {
            const epUrl = b.getAttribute("data-url");
            const epHint = b.getAttribute("data-episode") || undefined;
            closeModal();
            try {
              await runJobWithSSE(
                `采集 ${b.getAttribute("data-title").slice(0, 24)}`,
                apiPost("/api/capture", { url: epUrl, episode: epHint })
              );
              await refreshBootstrap();
              await loadSourcesView();
            } catch (_) {}
          };
        });
      } catch (err) {
        document.getElementById("modal-body").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
      }
    };
  });
}

function openSynthesizeModal() {
  const sids = Array.from(state.sources.selectedIds);
  const autonomous = state.bootstrap?.config?.autonomy_mode === "autonomous";
  openModal({
    kicker: `SYNTHESIZE NEW TOPIC · ${sids.length} SOURCES`,
    title: "合成新的知识专题",
    bodyHtml: `
      <div class="form-grid">
        <div class="form-field">
          <label for="syn-id">专题 Slug (英文 kebab-case)</label>
          <input id="syn-id" class="field-input" placeholder="e.g. agentic-coding-patterns" required />
        </div>
        <div class="form-field">
          <label for="syn-title">专题中文/双语标题</label>
          <input id="syn-title" class="field-input" placeholder="例如：Agentic 编程工作流演化" required />
        </div>
        <div class="form-field">
          <label for="syn-type">页面类型</label>
          <select id="syn-type" class="field-select">
            <option value="synthesis">synthesis (综合专题)</option>
            <option value="comparison">comparison (对比评测)</option>
            <option value="concept">concept (核心概念)</option>
            <option value="entity">entity (人物/机构)</option>
            <option value="overview">overview (全景综述)</option>
          </select>
        </div>
        <div class="form-field">
          <label for="syn-backend">执行引擎</label>
          <select id="syn-backend" class="field-select">
            ${["auto", "pi", "api", "local"].map((b) => `<option value="${b}" ${state.dream.backend === b ? "selected" : ""}>${b}</option>`).join("")}
          </select>
        </div>
      </div>
      <div class="form-field" style="margin-top:12px">
        <label for="syn-focus">关注角度（可选）</label>
        <input id="syn-focus" class="field-input" placeholder="例如：重点提炼共识、分歧与可落地实践边界" />
      </div>
      <div class="mono-dim" style="margin-top:12px">已选来源：${escapeHtml(sids.join(", "))}</div>
      <p class="form-hint">合成会将所选来源的证据片段发送到所选后端，外部模型可能计费。默认生成待批准提案。</p>
      ${autonomous ? `
        <label class="toggle-chip">
          <input type="checkbox" id="syn-publish" autocomplete="off" />
          <span>本次验证通过后写入本地 Wiki 和 Git</span>
        </label>
      ` : ""}
    `,
    footHtml: `
      <button class="btn-subtle" id="modal-dismiss">取消</button>
      <button class="btn-primary" id="btn-confirm-synth">开始合成并验证引文</button>
    `,
  });
  document.getElementById("modal-dismiss").onclick = closeModal;
  document.getElementById("btn-confirm-synth").onclick = async () => {
    const topicId = document.getElementById("syn-id").value.trim().toLowerCase();
    const title = document.getElementById("syn-title").value.trim();
    const pageType = document.getElementById("syn-type").value;
    const backend = document.getElementById("syn-backend").value;
    const focus = document.getElementById("syn-focus").value.trim();
    if (!topicId || !title) {
      showToast("请填写专题 Slug 和标题", "", "err");
      return;
    }
    const publish = document.getElementById("syn-publish")?.checked === true;
    closeModal();
    try {
      const res = await runJobWithSSE(
        `合成专题 ${topicId}`,
        apiPost("/api/synthesize", { topic_id: topicId, title, page_type: pageType, source_ids: sids, focus, backend, publish })
      );
      state.sources.selectedIds.clear();
      await refreshBootstrap();
      if (res?.status === "published") {
        state.wiki.activeId = res.topic_id;
        showToast(res.needs_review ? "已写入本地 Wiki · 待复核（needs_review）" : "已写入本地 Wiki", `Git 提交 ${res.published_commit}`);
      }
      await switchView("wiki");
      if (res?.status === "pending") {
        await openProposalReviewModal(res.proposal_id, res.revision);
      }
    } catch (_) {}
  };
}

// ---------------------------------------------------------------------------
// View 5: Ask & Extract (Grounded Read-Only Q&A + Unslop Creator Studio)
// ---------------------------------------------------------------------------

const ASK_MODES = [
  ["qa", "研究问答"],
  ["x_thread", "X 长推"],
  ["wechat", "公众号大纲"],
  ["xiaohongshu", "小红书笔记"],
  ["memo", "研究备忘录"],
];

function renderAskView() {
  const ws = document.getElementById("workspace");
  const { mode, backend, question, loading, result } = state.ask;
  const citations = result?.citations || [];
  const verified = citations.filter((c) => c.verified);
  const unverified = citations.filter((c) => !c.verified);

  state.activeCitations.clear();
  for (const c of verified) {
    state.activeCitations.set(c.id, c);
  }

  ws.innerHTML = `
    <div class="view-wrap">
      <header class="masthead">
        <div>
          <div class="kicker">STRICTLY READ-ONLY GROUNDED Q&A & UNSLOP EXTRACTOR</div>
          <h1>研究问答与内容创作</h1>
          <div class="masthead-sub">基于 Vault 资料回答与提炼。逐字匹配确认引文出现在本次提供的原文片段中。</div>
        </div>
      </header>

      <section class="ask-composer">
        <textarea id="ask-input" class="ask-textarea" placeholder="例如：综合近期播客与论文，AI 编程 Agent 落地生产环境的最大瓶颈是什么？">${escapeHtml(question)}</textarea>
        <div class="ask-controls">
          <div class="mode-pills" role="group" aria-label="输出模式">
            ${ASK_MODES.map(
              ([id, lbl]) =>
                `<button type="button" class="mode-pill${mode === id ? " active" : ""}" data-mode="${id}">${lbl}</button>`
            ).join("")}
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <select id="ask-backend" class="field-select btn-sm" aria-label="引擎">
              ${["auto", "pi", "api", "local"].map((b) => `<option value="${b}" ${backend === b ? "selected" : ""}>引擎: ${b}</option>`).join("")}
            </select>
            <button type="button" class="btn-primary" id="btn-ask-submit" ${loading ? "disabled" : ""}>
              ${loading ? "检索推理中…" : "发送 (⌘↵)"}
            </button>
          </div>
        </div>
        <div>
          <label class="toggle-chip">
            <input type="checkbox" id="ask-include-sources" autocomplete="off" aria-describedby="ask-scope-hint" ${loading ? "disabled" : ""} />
            <span>本次纳入相关补充资料</span>
          </label>
          <p class="form-hint" id="ask-scope-hint">默认仅使用相关已发布专题及其绑定证据。外部后端可能处理本次提问、相关专题正文和证据摘录。私密内容仅允许本地模型处理。</p>
        </div>
      </section>

      ${
        result
          ? `
        <article class="sheet">
          <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px">
            <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
              <span class="badge badge-gold">${escapeHtml(ASK_MODES.find((m) => m[0] === result.mode)?.[1] || result.mode)}</span>
              ${result.runtime?.model ? `<span class="badge badge-neutral">${escapeHtml(result.runtime.provider || "")}/${escapeHtml(result.runtime.model)}</span>` : ""}
              ${result.privacy_scope === "local_only" ? '<span class="badge badge-crimson">仅本地隐私保护</span>' : ""}
            </div>
            <button type="button" class="btn-subtle btn-sm" id="btn-copy-answer">复制 Markdown</button>
          </div>
          <div class="prose" id="ask-prose">${renderMarkdown(result.answer_markdown || "", { citationIds: state.activeCitations })}</div>

          ${
            citations.length
              ? `
            <div class="section-head">
              <h2>逐字匹配 (${verified.length})</h2>
            </div>
            <div class="citations-grid">
              ${verified
                .map(
                  (c) => `
                <button type="button" class="citation-card" data-cite="${escapeHtml(c.id)}">
                  <div class="citation-card-head">
                    <span class="badge badge-sage">
                      [${escapeHtml(c.id)}] L${escapeHtml(c.line_start)}
                    </span>
                    <span class="mono-dim">${escapeHtml(c.source_id)}</span>
                  </div>
                  <div class="citation-excerpt">“${escapeHtml(c.quote)}”</div>
                </button>`
                )
                .join("")}
            </div>
            <div class="section-head">
              <h2>未核验 (${unverified.length})</h2>
            </div>
            ${unverified.length ? `<ul class="prose">${unverified.map((c) =>
              `<li>[${escapeHtml(c.id || "编号缺失")}] “${escapeHtml(c.quote)}”</li>`
            ).join("")}</ul>` : ""}`
              : ""
          }
        </article>`
          : `<div class="empty-state">
              <p>提出研究问题，或选择创作模式生成带引文的初稿。</p>
            </div>`
      }
    </div>
  `;

  const input = document.getElementById("ask-input");
  input.oninput = (e) => (state.ask.question = e.target.value);
  input.onkeydown = (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      submitAsk();
    }
  };
  ws.querySelectorAll(".mode-pill").forEach((p) => {
    p.onclick = () => {
      state.ask.mode = p.getAttribute("data-mode");
      renderAskView();
    };
  });
  document.getElementById("ask-backend").onchange = (e) => (state.ask.backend = e.target.value);
  document.getElementById("btn-ask-submit").onclick = submitAsk;

  const copyBtn = document.getElementById("btn-copy-answer");
  if (copyBtn) {
    copyBtn.onclick = async () => {
      await navigator.clipboard.writeText(result.answer_markdown || "");
      showToast("已复制到剪贴板", "", "ok");
    };
  }

  ws.querySelectorAll(".citation-card").forEach((card) => {
    card.onclick = () => {
      const cid = card.getAttribute("data-cite");
      const c = state.activeCitations.get(cid);
      if (c) {
        openEvidenceDrawer({
          sourceId: c.source_id,
          version: c.version,
          aroundLine: c.line_start,
          highlightStart: c.line_start,
          highlightEnd: c.line_end,
          quote: c.quote,
          citationId: cid,
        });
      }
    };
  });

  const prose = document.getElementById("ask-prose");
  if (prose) attachProseHandlers(prose);
}

async function submitAsk() {
  const q = state.ask.question.trim();
  if (!q || state.ask.loading) return;
  const includeSources = document.getElementById("ask-include-sources").checked;
  state.ask.loading = true;
  renderAskView();
  try {
    const res = await runJobWithSSE(
      "Grounded 研究推理",
      apiPost("/api/ask", {
        question: q,
        mode: state.ask.mode,
        backend: state.ask.backend,
        include_sources: includeSources,
      })
    );
    state.ask.result = res;
  } catch (_) {
  } finally {
    state.ask.loading = false;
    renderAskView();
  }
}

// ---------------------------------------------------------------------------
// Settings Modal
// ---------------------------------------------------------------------------

async function openSettingsModal() {
  const boot = state.bootstrap || (await refreshBootstrap());
  const cfg = boot.config || {};
  const dream = boot.dream_config || {};
  const strong = (boot.models && boot.models.slots && boot.models.slots.llm_strong) || {};

  openModal({
    kicker: "VAULT PREFERENCES & COGNITIVE RUNTIME",
    title: "偏好与引擎配置",
    bodyHtml: `
      <div class="form-grid">
        <div class="form-field">
          <label for="set-lang">输出语言</label>
          <select id="set-lang" class="field-select">
            <option value="zh-CN" ${cfg.preferred_language === "zh-CN" ? "selected" : ""}>简体中文 (zh-CN)</option>
            <option value="en" ${cfg.preferred_language === "en" ? "selected" : ""}>English (en)</option>
          </select>
        </div>
        <div class="form-field">
          <label for="set-autonomy">Personal Agent 自主模式</label>
          <select id="set-autonomy" class="field-select">
            <option value="supervised" ${cfg.autonomy_mode !== "autonomous" ? "selected" : ""}>supervised（写入前逐条批准）</option>
            <option value="autonomous" ${cfg.autonomy_mode === "autonomous" ? "selected" : ""}>autonomous（可单次授权直接写入）</option>
          </select>
          <div class="form-hint">此设置控制本地 Wiki 和 Git 写入，公开分享需单独授权。</div>
        </div>
        <div class="form-field">
          <label for="set-backend">默认 Runtime 引擎</label>
          <select id="set-backend" class="field-select">
            ${["auto", "pi", "api", "local"]
              .map((b) => `<option value="${b}" ${cfg.runtime_backend === b ? "selected" : ""}>${b}</option>`)
              .join("")}
          </select>
        </div>
        <div class="form-field">
          <label for="set-pimodel">pi 模型覆写（可选）</label>
          <input id="set-pimodel" class="field-input" value="${escapeHtml(cfg.pi_model || "")}" placeholder="如 anthropic/claude-sonnet-4-5" />
        </div>
        <div class="form-field">
          <label for="set-dream-max">Dreaming 单次上限</label>
          <input id="set-dream-max" type="number" min="1" max="10" class="field-input" value="${dream.max_topics_per_run ?? 3}" />
        </div>
        <div class="form-field">
          <label>Dreaming 开关</label>
          <label class="toggle-chip" style="padding-left:0">
            <input type="checkbox" id="set-dream-ai" ${dream.use_ai_router !== false ? "checked" : ""} />
            <span>启用 AI 语义路由</span>
          </label>
          <label class="toggle-chip" style="padding-left:0">
            <input type="checkbox" id="set-dream-new" ${dream.include_new_topics !== false ? "checked" : ""} />
            <span>允许自动聚类新专题</span>
          </label>
        </div>
      </div>

      <hr style="border:none;border-top:1px solid var(--border-subtle);margin:18px 0" />
      <div class="kicker" style="margin-bottom:10px">CLOUD STRONG MODEL SLOT (仅保存环境变量名，绝不存储明文密钥)</div>
      <div class="form-grid">
        <div class="form-field">
          <label for="set-strong-provider">协议 Provider</label>
          <select id="set-strong-provider" class="field-select">
            <option value="">（不修改）</option>
            ${["anthropic", "gemini", "openai_compatible"]
              .map((p) => `<option value="${p}" ${strong.provider === p ? "selected" : ""}>${p}</option>`)
              .join("")}
          </select>
        </div>
        <div class="form-field">
          <label for="set-strong-model">模型 ID</label>
          <input id="set-strong-model" class="field-input" value="${escapeHtml(strong.model || "")}" placeholder="如 claude-sonnet-4-5 / gemini-2.5-pro" />
        </div>
        <div class="form-field">
          <label for="set-strong-env">API Key 环境变量名</label>
          <input id="set-strong-env" class="field-input" value="${escapeHtml(strong.api_key_env || "")}" placeholder="如 ANTHROPIC_API_KEY" />
          <div class="form-hint">${strong.api_key_env ? (strong.api_key_env_set ? "✓ 当前环境已检测到该变量" : "⚠ 当前终端未设置该环境变量") : ""}</div>
        </div>
        <div class="form-field">
          <label for="set-strong-endpoint">自定义 Endpoint（可选）</label>
          <input id="set-strong-endpoint" class="field-input" value="${escapeHtml(strong.endpoint || "")}" placeholder="留空使用官方默认地址" />
        </div>
      </div>
    `,
    footHtml: `
      <button class="btn-subtle" id="modal-dismiss">取消</button>
      <button class="btn-primary" id="btn-save-settings">保存配置</button>
    `,
  });

  document.getElementById("modal-dismiss").onclick = closeModal;
  document.getElementById("btn-save-settings").onclick = async () => {
    const payload = {
      preferred_language: document.getElementById("set-lang").value,
      autonomy_mode: document.getElementById("set-autonomy").value,
      runtime_backend: document.getElementById("set-backend").value,
      pi_model: document.getElementById("set-pimodel").value.trim(),
      dream_max_per_run: Number(document.getElementById("set-dream-max").value) || 3,
      dream_use_ai_router: document.getElementById("set-dream-ai").checked,
      dream_include_new_topics: document.getElementById("set-dream-new").checked,
    };
    const provider = document.getElementById("set-strong-provider").value;
    const model = document.getElementById("set-strong-model").value.trim();
    const apiKeyEnv = document.getElementById("set-strong-env").value.trim();
    const endpoint = document.getElementById("set-strong-endpoint").value.trim();
    if (provider && model) {
      payload.model_slot = {
        slot: "llm_strong",
        provider,
        model,
        api_key_env: apiKeyEnv || undefined,
        endpoint: endpoint || undefined,
      };
    }
    try {
      await apiPost("/api/config", payload);
      if (payload.runtime_backend !== (cfg.runtime_backend || "auto")) {
        applyRuntimeBackend(payload.runtime_backend);
      }
      closeModal();
      showToast("配置已保存", "写入 .knowledge-wiki/config.json", "ok");
      await refreshBootstrap();
    } catch (err) {
      showToast("保存失败", err.message, "err");
    }
  };
}

// ---------------------------------------------------------------------------
// File Import (Drag-and-Drop or File Picker)
// ---------------------------------------------------------------------------

async function handleFileImport(file, publicSafe = false) {
  if (!file) return;
  if (file.size > 20 * 1024 * 1024) {
    showToast("文件过大", "单文件上限 20 MB", "err");
    return;
  }
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  const b64 = btoa(binary);
  try {
    const result = await runJobWithSSE(
      `导入 ${file.name}`,
      apiPost("/api/import", {
        filename: file.name,
        content_base64: b64,
        ...(publicSafe ? { public_safe: true } : {}),
      })
    );
    if (publicSafe && result?.privacy_scope === "local_only") {
      showToast("已仅本地导入", "现有资料或知识库的隐私设置优先。", "ok");
    }
    await refreshBootstrap();
    if (state.view === "sources") await loadSourcesView();
    if (state.view === "briefing") await loadBriefingView();
  } catch (_) {}
}

// ---------------------------------------------------------------------------
// Navigation & App Bootstrap
// ---------------------------------------------------------------------------

async function switchView(view) {
  state.view = view;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    const active = btn.getAttribute("data-view") === view;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  await renderCurrentView();
}

async function renderCurrentView() {
  if (state.view === "briefing") return loadBriefingView();
  if (state.view === "wiki") return loadWikiView();
  if (state.view === "dream") return loadDreamView();
  if (state.view === "sources") return loadSourcesView();
  if (state.view === "ask") return renderAskView();
}

function wireChrome() {
  syncThemeIcon();

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.onclick = () => switchView(btn.getAttribute("data-view"));
  });

  document.getElementById("btn-theme-toggle").onclick = toggleTheme;
  document.getElementById("btn-open-settings").onclick = openSettingsModal;
  document.getElementById("btn-refresh-all").onclick = async () => {
    await refreshBootstrap();
    await renderCurrentView();
    showToast("已刷新 Vault 状态", "", "ok", 2200);
  };

  document.getElementById("btn-open-obsidian").onclick = () =>
    apiPost("/api/open-vault", { target: "obsidian" }).catch((e) => showToast("打开失败", e.message, "err"));
  document.getElementById("btn-open-finder").onclick = () =>
    apiPost("/api/open-vault", { target: "finder" }).catch((e) => showToast("打开失败", e.message, "err"));

  // Quick-capture URL form
  document.getElementById("quick-capture-form").onsubmit = async (e) => {
    e.preventDefault();
    const input = document.getElementById("quick-capture-url");
    const url = input.value.trim();
    const localOnly = document.getElementById("quick-capture-local").checked;
    if (!url) return;
    input.value = "";
    try {
      await runJobWithSSE("采集到本地资料库", apiPost("/api/capture", { url, local_only: localOnly }));
      await refreshBootstrap();
      if (state.view === "sources") await loadSourcesView();
      if (state.view === "briefing") await loadBriefingView();
    } catch (_) {}
  };

  // Local file upload
  const fileInput = document.getElementById("hidden-file-input");
  document.getElementById("btn-upload-trigger").onclick = () => fileInput.click();
  fileInput.onchange = () => {
    if (fileInput.files?.[0]) handleFileImport(fileInput.files[0]);
    fileInput.value = "";
  };

  const fileOptions = document.getElementById("file-import-options");
  const externalInput = document.getElementById("external-file-input");
  const allowExternal = document.getElementById("btn-allow-external");
  const importError = document.getElementById("file-import-error");
  const updateImportPermission = () => {
    allowExternal.disabled = externalInput.files.length !== 1;
    importError.textContent = "";
  };
  document.getElementById("btn-import-options").onclick = () => {
    externalInput.value = "";
    updateImportPermission();
    fileOptions.showModal();
  };
  externalInput.onchange = updateImportPermission;
  allowExternal.onclick = () => {
    const file = externalInput.files[0];
    if (!file || externalInput.files.length !== 1) return;
    fileOptions.close();
    handleFileImport(file, true);
  };

  // Drag & drop PDF/MD onto window
  let dragDepth = 0;
  const veil = document.getElementById("drop-veil");
  window.addEventListener("dragenter", (e) => {
    if (!fileOptions.open && e.dataTransfer?.types?.includes("Files")) {
      dragDepth++;
      veil.hidden = false;
    }
  });
  window.addEventListener("dragover", (e) => {
    if (e.dataTransfer?.types?.includes("Files")) e.preventDefault();
  });
  window.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) veil.hidden = true;
  });
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    dragDepth = 0;
    veil.hidden = true;
    const files = e.dataTransfer?.files;
    if (!files?.length) return;
    if (files.length > 1) {
      if (fileOptions.open) {
        externalInput.value = "";
        updateImportPermission();
        importError.textContent = "请一次选择或拖入一个文件。";
      } else {
        showToast("请一次导入一个文件", "", "err");
      }
      return;
    }
    if (fileOptions.open) {
      externalInput.files = files;
      updateImportPermission();
    } else {
      handleFileImport(files[0]);
    }
  });

  // Evidence Drawer controls
  document.getElementById("btn-close-drawer").onclick = closeEvidenceDrawer;
  document.getElementById("evidence-backdrop").onclick = closeEvidenceDrawer;
  document.getElementById("btn-drawer-prev").onclick = () => {
    loadDrawerWindow({ start_line: Math.max(1, state.drawer.startLine - 120) });
  };
  document.getElementById("btn-drawer-next").onclick = () => {
    loadDrawerWindow({ start_line: (state.drawer.endLine || state.drawer.startLine) + 1 });
  };
  document.getElementById("btn-drawer-open-digest").onclick = () => {
    const sid = state.drawer.sourceId;
    closeEvidenceDrawer();
    if (sid) openSourceArtifactView(sid, "digest");
  };
  document.getElementById("btn-drawer-copy").onclick = async () => {
    const txt = state.drawer.quote || `${state.drawer.sourceId} L${state.drawer.startLine}`;
    await navigator.clipboard.writeText(txt);
    showToast("已复制原文摘录", "", "ok", 2000);
  };

  // Modal controls
  document.getElementById("btn-close-modal").onclick = closeModal;
  document.getElementById("modal-backdrop").onclick = (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  };
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeModal();
      closeEvidenceDrawer();
    }
  });
}

async function main() {
  wireChrome();
  try {
    const boot = await refreshBootstrap();
    applyRuntimeBackend(boot.config?.runtime_backend || "auto");
    // Pre-fetch sources list in background so Evidence Drawer knows digest availability
    apiGet("/api/sources")
      .then((d) => {
        state.sources.items = d.sources || [];
      })
      .catch(() => {});
    await loadBriefingView();
  } catch (err) {
    document.getElementById("workspace").innerHTML = `
      <div class="view-wrap">
        <div class="empty-state">无法连接本地 TransFolio 服务：${escapeHtml(err.message)}</div>
      </div>`;
  }
}

main();
