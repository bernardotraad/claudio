/**
 * Cláudio v2 UXP Panel — Premiere Pro 25.6+ / 2027 native Spectrum Dark panel.
 * Connects over two persistent WebSockets (/ws/premiere + /ws/panel) to the local daemon (127.0.0.1:7788).
 * Supports multi-provider AI chat (Claude Code / Gemini CLI / Codex CLI / Ollama RTX 3060) with typed artifacts.
 */
import { PremiereBridge } from "./premiere/bridge";

const DAEMON_HTTP = "http://127.0.0.1:7788";
const DAEMON_WS = "ws://127.0.0.1:7788";
let daemonToken = "";

async function loadDaemonToken(): Promise<void> {
  try {
    const uxp = (globalThis as any).require?.("uxp");
    const fs = uxp?.storage?.localFileSystem;
    if (fs?.getPluginFolder) {
      const folder = await fs.getPluginFolder();
      const entry = await folder.getEntry("token.json");
      const raw = await entry.read();
      const parsed = JSON.parse(String(raw || "{}"));
      if (parsed?.token) {
        daemonToken = String(parsed.token).trim();
        return;
      }
    }
  } catch { /* fallback to fetch */ }
  try {
    const r = await fetch("./token.json");
    if (r.ok) {
      const parsed = await r.json();
      if (parsed?.token) daemonToken = String(parsed.token).trim();
    }
  } catch { /* token optional in dev */ }
}

function daemonFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers: Record<string, string> = { ...(init.headers as Record<string, string> | undefined) };
  if (daemonToken) headers["X-Claudio-Token"] = daemonToken;
  return fetch(`${DAEMON_HTTP}${path}`, { ...init, headers });
}

function daemonWsUrl(path: string): string {
  return daemonToken ? `${DAEMON_WS}${path}?token=${encodeURIComponent(daemonToken)}` : `${DAEMON_WS}${path}`;
}

const $ = <T extends HTMLElement = HTMLElement>(sel: string) => document.querySelector<T>(sel)!;
const bridge = new PremiereBridge();

interface ProviderInfo {
  id: string;
  label: string;
  ready: boolean;
  alive?: boolean;
  auth?: string;
  mode: string;
  install_hint?: string;
  models: { id: string; label: string }[];
}

const DEFAULT_MODELS: Record<string, { id: string; label: string }[]> = {
  claude: [
    { id: "sonnet", label: "Sonnet (padrão)" },
    { id: "opus", label: "Opus (máximo)" },
    { id: "haiku", label: "Haiku (rápido)" },
  ],
  gemini: [
    { id: "gemini-4-neon-medium", label: "Gemini 4 Neon (padrão)" },
    { id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" },
    { id: "gemini-4-carbon-medium", label: "Gemini 4 Carbon" },
    { id: "gemini-4-hydrogen-medium", label: "Gemini 4 Hydrogen (rápido)" },
  ],
  openai: [
    { id: "gpt-4.1", label: "GPT-4.1" },
    { id: "gpt-4o", label: "GPT-4o" },
    { id: "o4-mini", label: "o4-mini" },
  ],
  ollama: [
    { id: "gemma4:12b", label: "gemma4:12b (3060)" },
    { id: "qwen3.5:9b", label: "qwen3.5:9b (3060)" },
    { id: "qwen3-vl:8b-instruct", label: "qwen3-vl:8b (leve)" },
  ],
};

let lastStateJson = "";
let currentProject: string | null = null;
let currentSequence: string | null = null;
let currentSearchKind = "all";
let providersCache: ProviderInfo[] = [];
let selectedProvider = "claude";
let selectedModel = "sonnet";
let syncedSavedProvider = false;
let loadedChatProject: string | null = "__unloaded__";
let premiereWs: WebSocket | null = null;
let panelWs: WebSocket | null = null;
let activityStartMs: number | null = null;
let activityTimer: any = null;
let activeToolRow: HTMLElement | null = null;
let activeToolStartMs = 0;

function formatElapsed(ms: number): string {
  const tot = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(tot / 60);
  const s = tot % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

const LOCAL_ACTION_META: Record<string, { title: string; start: string }> = {
  index: { title: "Analisando brutos", start: "Varrendo vídeos, áudio e fala para o índice local…" },
  describe: { title: "Decupando na RTX 3060", start: "Conectando ao Ollama / Wake-on-LAN…" },
  stereo: { title: "Corrigindo estéreo", start: "Lendo a sequência aberta…" },
  clean_speech: { title: "Limpando falas e pausas", start: "Lendo a sequência aberta…" },
  sfx: { title: "Aplicando SFX nos cortes", start: "Lendo a sequência aberta…" },
  flatten: { title: "Desaninhando sequência", start: "Lendo a sequência aberta…" },
  captions_srt: { title: "Gerando legendas SRT", start: "Lendo a sequência aberta…" },
  qc: { title: "QC antes de exportar", start: "Lendo a sequência aberta…" },
  multicam_sync: { title: "Sincronizando multicam", start: "Lendo áudio das câmeras…" },
  autocut: { title: "Corte automático multicam", start: "Analisando microfone ativo…" },
};

function setActivity(active: boolean, title = "", fraction: number | null = null, detail = "") {
  const bar = $("#progress-wrap");
  const fill = $("#progress-fill");
  const titleEl = $("#progress-title");
  const detailEl = $("#progress-detail");
  const pctEl = $("#progress-pct");
  const sendBtn = $("#btn-send");
  const stopBtn = $("#btn-stop");

  if (!active) {
    bar.style.display = "none";
    bar.classList.remove("indeterminate");
    fill.style.width = "0%";
    titleEl.textContent = "";
    detailEl.textContent = "";
    pctEl.textContent = "";
    activityStartMs = null;
    if (activityTimer) { clearInterval(activityTimer); activityTimer = null; }
    sendBtn.classList.remove("disabled");
    sendBtn.textContent = "Enviar";
    stopBtn.classList.remove("danger");
    return;
  }

  bar.style.display = "block";
  if (title) titleEl.textContent = title;
  if (detail) {
    detailEl.textContent = detail;
    detailEl.style.display = "block";
  } else if (!detailEl.textContent) {
    detailEl.style.display = "none";
  }

  if (fraction != null && fraction >= 0) {
    const pct = Math.max(0, Math.min(100, Math.round(fraction * 100)));
    bar.classList.remove("indeterminate");
    fill.style.width = `${Math.max(3, pct)}%`;
    pctEl.textContent = `${pct}%`;
  } else {
    bar.classList.add("indeterminate");
    pctEl.textContent = "";
    const step = ((Date.now() / 40) % 70) + 15;
    fill.style.width = `${Math.round(step)}%`;
  }
  sendBtn.classList.add("disabled");
  sendBtn.textContent = "Rodando…";
  stopBtn.classList.add("danger");

  if (activityStartMs === null) {
    activityStartMs = Date.now();
    $("#progress-elapsed").textContent = "0:00";
    if (activityTimer) clearInterval(activityTimer);
    activityTimer = setInterval(() => {
      if (activityStartMs !== null) {
        $("#progress-elapsed").textContent = formatElapsed(Date.now() - activityStartMs);
        if (bar.classList.contains("indeterminate")) {
          const pct = 18 + Math.round(((Date.now() - activityStartMs) / 220) % 68);
          fill.style.width = `${pct}%`;
        }
      }
    }, 500);
  }
}

function appendToolRow(label: string, subDetail = "") {
  clearEmptyState();
  finishActiveToolRow();
  const log = $("#chat-log");
  const div = document.createElement("div");
  div.className = "msg tool";
  const subHtml = subDetail ? `<div class="tool-sub">${escapeHtml(subDetail)}</div>` : `<div class="tool-sub" style="display:none"></div>`;
  div.innerHTML = `<div class="tool-top"><span class="tool-lbl">• ${escapeHtml(label)}…</span><span class="msg-tool-t"></span></div>${subHtml}`;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  activeToolRow = div;
  activeToolStartMs = Date.now();
}

function updateActiveToolRow(detail: string) {
  if (!activeToolRow || !detail) return;
  const sub = activeToolRow.querySelector<HTMLElement>(".tool-sub");
  if (sub) {
    sub.textContent = detail;
    sub.style.display = "block";
  }
  const log = $("#chat-log");
  log.scrollTop = log.scrollHeight;
}

function finishActiveToolRow(durationS?: number, finalDetail?: string) {
  if (!activeToolRow) return;
  const elapsed = durationS != null ? durationS : Math.round((Date.now() - activeToolStartMs) / 100) / 10;
  activeToolRow.classList.add("done");
  const lbl = activeToolRow.querySelector(".tool-lbl");
  if (lbl && lbl.textContent) {
    lbl.textContent = lbl.textContent.replace(/^•\s*/, "✓ ").replace(/…$/, "");
  }
  if (finalDetail) {
    const sub = activeToolRow.querySelector<HTMLElement>(".tool-sub");
    if (sub) {
      sub.textContent = finalDetail;
      sub.style.display = "block";
    }
  }
  const tm = activeToolRow.querySelector(".msg-tool-t");
  if (tm) tm.textContent = elapsed >= 60 ? formatElapsed(elapsed * 1000) : `${elapsed.toFixed(1)}s`;
  activeToolRow = null;
}

function jobRootFromProject(proj: string | null): string | null {
  if (!proj) return null;
  const parts = proj.replace(/\\/g, "/").split("/");
  parts.pop();
  const last = (parts[parts.length - 1] || "").toLowerCase();
  if (last.startsWith("#") || last === "projeto") parts.pop();
  return parts.join("/");
}

function formatTimecode(sec: number): string {
  const s = Math.max(0, Number(sec) || 0);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = Math.floor(s % 60);
  const cs = Math.floor((s - Math.floor(s)) * 10);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(h)}:${pad(m)}:${pad(rem)}.${cs}`;
}

function escapeHtml(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function renderSimpleMarkdown(md: string): string {
  const safe = escapeHtml(md);
  const lines = safe.split(/\r?\n/);
  const out: string[] = [];
  const fmt = (ln: string) =>
    ln
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  for (const raw of lines) {
    const t = raw.trim();
    if (!t) continue;
    const olMatch = t.match(/^(\d+)\.\s+(.*)$/);
    if (/^#{1,3}\s+/.test(t)) {
      out.push(`<div class="md-h">${fmt(t.replace(/^#{1,3}\s+/, ""))}</div>`);
    } else if (/^[-*•]\s+/.test(t)) {
      out.push(`<div class="md-li"><span class="md-bullet">•</span>${fmt(t.replace(/^[-*•]\s+/, ""))}</div>`);
    } else if (olMatch) {
      out.push(`<div class="md-ol"><span class="md-num">${olMatch[1]}.</span>${fmt(olMatch[2])}</div>`);
    } else {
      out.push(`<div class="md-p">${fmt(t)}</div>`);
    }
  }
  return out.join("") || `<div class="md-p">${safe}</div>`;
}

function switchTab(tabId: string) {
  document.querySelectorAll<HTMLElement>(".tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.tab === tabId);
  });
  document.querySelectorAll<HTMLElement>(".view").forEach((el) => {
    el.classList.toggle("active", el.id === `view-${tabId}`);
  });
  if (tabId === "providers") refreshProviders();
}

function clearEmptyState() {
  const em = document.getElementById("chat-empty");
  if (em) em.style.display = "none";
}

function appendMessage(role: "user" | "assistant" | "meta" | "tool", text: string) {
  clearEmptyState();
  const log = $("#chat-log");
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  if (role === "assistant") {
    div.innerHTML = renderSimpleMarkdown(text);
  } else {
    div.textContent = text;
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

function appendImage(mediaType: string, base64Data: string) {
  clearEmptyState();
  const log = $("#chat-log");
  const img = document.createElement("img");
  img.className = "chat-img";
  img.src = `data:${mediaType};base64,${base64Data}`;
  log.appendChild(img);
  log.scrollTop = log.scrollHeight;
}

function appendArtifactCard(artifact: { id?: string; kind: string; label: string; path: string }) {
  clearEmptyState();
  const log = $("#chat-log");
  const card = document.createElement("div");
  card.className = "artifact-card";

  const info = document.createElement("div");
  info.className = "artifact-info";
  info.innerHTML =
    `<div class="artifact-top"><span class="artifact-kind">${escapeHtml(artifact.kind)}</span>` +
    `<span class="artifact-label">${escapeHtml(artifact.label)}</span></div>` +
    `<div class="artifact-path">${escapeHtml(artifact.path)}</div>`;

  const btn = document.createElement("div");
  btn.className = "btn-apply";
  btn.setAttribute("role", "button");
  btn.textContent = artifact.kind === "sequence_xml" ? "Importar" : "Aplicar";
  btn.onclick = async () => {
    if (btn.classList.contains("done")) return;
    btn.textContent = "Aplicando…";
    try {
      const r = await daemonFetch("/api/actions/apply_artifact", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(artifact),
      });
      const data = await r.json();
      if (r.ok && data.ok !== false) {
        btn.textContent = "Aplicado";
        btn.classList.add("done");
      } else {
        btn.textContent = `Erro: ${data.detail || data.note || data.error || "falhou"}`;
      }
    } catch {
      btn.textContent = "Sem daemon";
    }
  };

  card.append(info, btn);
  log.appendChild(card);
  log.scrollTop = log.scrollHeight;
}

function selectOptionSafely(sel: HTMLSelectElement, wantValue: string) {
  let idx = 0;
  for (let i = 0; i < sel.options.length; i++) {
    const match = sel.options[i].value === wantValue;
    sel.options[i].selected = match;
    if (match) idx = i;
  }
  if (sel.options.length > 0) {
    sel.options[idx].selected = true;
    sel.selectedIndex = idx;
    sel.value = sel.options[idx].value;
  }
}

function persistSelection(prov: string, mdl: string, pushToDaemon = true) {
  selectedProvider = prov;
  selectedModel = mdl;
  try {
    localStorage.setItem("claudio_provider", prov);
    localStorage.setItem("claudio_model", mdl);
  } catch { /* ignore storage restrictions */ }
  if (pushToDaemon) {
    daemonFetch("/api/providers/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: prov, model: mdl }),
    }).catch(() => {});
  }
}

function populateModelsForProvider(provId: string, preferredModel?: string) {
  const found = providersCache.find((p) => p.id === provId);
  const models = found?.models || DEFAULT_MODELS[provId] || DEFAULT_MODELS.claude;
  const sel = $("#model-select") as HTMLSelectElement;
  const want = (preferredModel && models.some((m) => m.id === preferredModel))
    ? preferredModel
    : (models.some((m) => m.id === selectedModel) ? selectedModel : models[0].id);

  // Avoid clearing <select> in Adobe UXP if options already match (prevents blank label flash)
  const curIds = Array.from(sel.options).map((o) => o.value).join("|");
  const nextIds = models.map((m) => m.id).join("|");
  if (curIds !== nextIds) {
    sel.innerHTML = "";
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label;
      if (m.id === want) opt.selected = true;
      sel.appendChild(opt);
    }
  }
  selectOptionSafely(sel, want);
  selectedModel = sel.value || want;
}

async function refreshProviders() {
  try {
    const r = await daemonFetch("/api/providers");
    if (!r.ok) return;
    const data = await r.json();
    providersCache = data.providers || [];

    // Update RTX 3060 status tag in header
    const gDot = $("#gpu-dot");
    const ol = providersCache.find((p) => p.id === "ollama");
    if (data.ollama_alive) {
      gDot.className = "dot on";
      $("#gpu-label").textContent = "3060 on";
    } else if (ol?.ready) {
      gDot.className = "dot idle";
      $("#gpu-label").textContent = "3060 WoL";
    } else {
      gDot.className = "dot off";
      $("#gpu-label").textContent = "3060 off";
    }

    const provSel = $("#provider-select") as HTMLSelectElement;
    if (!syncedSavedProvider && data.active_provider) {
      syncedSavedProvider = true;
      selectedProvider = String(data.active_provider);
      selectedModel = String(data.active_model || selectedModel);
      selectOptionSafely(provSel, selectedProvider);
      populateModelsForProvider(selectedProvider, selectedModel);
      persistSelection(selectedProvider, selectedModel, false);
    } else {
      selectOptionSafely(provSel, selectedProvider);
      populateModelsForProvider(selectedProvider, selectedModel);
    }

    // Render Provedores tab
    const box = $("#provider-list");
    box.innerHTML = "";
    for (const p of providersCache) {
      const card = document.createElement("div");
      card.className = "prov-card";
      const dotCls = p.id === "ollama" ? (p.alive ? "on" : p.ready ? "warn" : "off") : (p.ready ? "on" : "off");
      let html =
        `<div class="prov-top"><span class="prov-name">${escapeHtml(p.label)}</span>` +
        `<span style="display:flex;align-items:center;gap:5px"><span class="dot ${dotCls}"></span>` +
        `<span class="prov-mode">${escapeHtml(p.mode)}</span></span></div>`;
      if (!p.ready && p.install_hint) {
        html += `<div class="prov-cmd">${escapeHtml(p.install_hint)}</div>`;
      }
      card.innerHTML = html;
      box.appendChild(card);
    }
  } catch { /* daemon starting */ }
}

async function saveApiKeys() {
  const body: Record<string, string> = {};
  const g = ($("#key-gemini") as HTMLInputElement).value.trim();
  const o = ($("#key-openai") as HTMLInputElement).value.trim();
  const a = ($("#key-anthropic") as HTMLInputElement).value.trim();
  if (g) body.gemini_api_key = g;
  if (o) body.openai_api_key = o;
  if (a) body.anthropic_api_key = a;
  const st = $("#keys-status");
  if (!Object.keys(body).length) {
    st.textContent = "Preencha ao menos uma chave.";
    return;
  }
  const r = await daemonFetch("/api/providers/keys", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  st.textContent = r.ok ? "Salvo em ~/.config/claudio/keys.json" : "Erro ao salvar";
  if (r.ok) {
    ($("#key-gemini") as HTMLInputElement).value = "";
    ($("#key-openai") as HTMLInputElement).value = "";
    ($("#key-anthropic") as HTMLInputElement).value = "";
    refreshProviders();
  }
}

function connectPremiereBridge() {
  premiereWs = new WebSocket(daemonWsUrl("/ws/premiere"));
  premiereWs.onopen = async () => {
    $("#conn-dot").className = "dot on";
    await pushState(true);
    refreshProviders();
  };
  premiereWs.onmessage = async (ev) => {
    let msg: any;
    try { msg = JSON.parse(String(ev.data)); } catch { return; }
    if (msg.type === "rpc_request") {
      try {
        const result = await bridge.handleRpc(msg.method, msg.params || {});
        premiereWs?.send(JSON.stringify({ type: "rpc_response", id: msg.id, ok: true, result }));
      } catch (err: any) {
        premiereWs?.send(JSON.stringify({ type: "rpc_response", id: msg.id, ok: false, error: String(err?.message || err) }));
      }
    }
  };
  premiereWs.onclose = () => {
    $("#conn-dot").className = "dot off";
    setTimeout(connectPremiereBridge, 2500);
  };
}

async function loadChatHistory(project: string | null) {
  const key = project || "";
  if (loadedChatProject === key) return;
  loadedChatProject = key;
  try {
    const qs = project ? `?project=${encodeURIComponent(project)}` : "";
    const r = await daemonFetch(`/api/chat/history${qs}`);
    if (!r.ok) return;
    const data = await r.json();
    const events: any[] = data.events || [];
    const log = $("#chat-log");
    log.innerHTML = "";
    activeToolRow = null;
    if (!events.length) {
      log.innerHTML =
        `<div class="empty-state" id="chat-empty"><div class="empty-title">Cláudio v2 pronto</div>` +
        `<div class="empty-desc">Use a aba <strong>Fluxo</strong> para preparar/decupar sem crédito de IA ou peça uma escaleta, corte, legenda ou QC abaixo.</div></div>`;
      return;
    }
    for (const ev of events) {
      if (ev.kind === "user" && ev.text) {
        appendMessage("user", ev.text);
      } else if (ev.kind === "assistant" && ev.text) {
        appendMessage("assistant", ev.text);
      } else if (ev.kind === "tool" && ev.label) {
        appendToolRow(ev.label);
        finishActiveToolRow(ev.duration_s);
      } else if (ev.kind === "image" && ev.data) {
        appendImage(ev.media_type || "image/jpeg", ev.data);
      } else if (ev.kind === "artifact" && ev.artifact) {
        appendArtifactCard(ev.artifact);
      }
    }
    appendMessage("meta", "conversa anterior restaurada");
  } catch { /* daemon not ready yet */ }
}

function connectPanelFeed() {
  panelWs = new WebSocket(daemonWsUrl("/ws/panel"));
  panelWs.onopen = () => {
    setActivity(false);
    if (currentProject !== null || loadedChatProject === "__unloaded__") {
      loadChatHistory(currentProject);
    }
  };
  panelWs.onmessage = (ev) => {
    let msg: any;
    try { msg = JSON.parse(String(ev.data)); } catch { return; }
    switch (msg.type) {
      case "premiere_state": {
        const s = msg.state || {};
        const prevProj = currentProject;
        currentProject = s.project || null;
        currentSequence = s.sequence || null;
        $("#slate-proj").textContent = s.project ? s.project.split(/[\\/]/).pop() : "Sem projeto aberto";
        const sz = s.frame_size ? ` · ${s.frame_size}` : "";
        $("#slate-seq").textContent = s.sequence ? `${s.sequence}${sz}` : "Nenhuma sequência ativa";
        $("#slate-tc").textContent = formatTimecode(Number(s.playhead_s || 0));
        if (currentProject !== prevProj || loadedChatProject === "__unloaded__") {
          loadChatHistory(currentProject);
        }
        break;
      }
      case "progress": {
        const meta = LOCAL_ACTION_META[String(msg.kind || "")];
        const title = msg.title || meta?.title || String(msg.kind || "Processando");
        const detail = String(msg.label || "");
        if (msg.state === "done" || msg.state === "error") {
          finishActiveToolRow(undefined, detail || undefined);
          setActivity(false);
        } else {
          const frac = Number(msg.fraction ?? 0);
          const pct = Math.round(frac * 100);
          setActivity(true, title, frac, detail);
          if (!activeToolRow) appendToolRow(`${title} (local, sem crédito)`, detail);
          else updateActiveToolRow(detail ? `${pct}% · ${detail}` : `${pct}%`);
        }
        break;
      }
      case "activity": {
        if (msg.state === "done") {
          setActivity(false);
        } else {
          const lbl = String(msg.label || "Processando…");
          const parts = lbl.split(" · ");
          if (parts.length > 1) {
            setActivity(true, parts[0], null, parts.slice(1).join(" · "));
          } else {
            setActivity(true, lbl, null, "");
          }
          updateActiveToolRow(lbl);
        }
        break;
      }
      case "artifact":
        switchTab("chat");
        appendArtifactCard(msg.artifact);
        break;
      case "chat_user":
        switchTab("chat");
        appendMessage("user", msg.text);
        break;
      case "chat_assistant":
        finishActiveToolRow();
        appendMessage("assistant", msg.text);
        break;
      case "chat_tool_start":
        appendToolRow(msg.label || msg.tool);
        break;
      case "chat_tool_done":
        finishActiveToolRow(msg.duration_s);
        break;
      case "chat_image":
        appendImage(msg.media_type, msg.data);
        break;
      case "chat_done": {
        finishActiveToolRow();
        const elapsed = activityStartMs !== null ? ` em ${formatElapsed(Date.now() - activityStartMs)}` : "";
        setActivity(false);
        const cost = msg.cost_usd != null ? ` · US$ ${Number(msg.cost_usd).toFixed(2)}` : "";
        appendMessage("meta", `${msg.is_error ? "erro" : "concluído"}${elapsed}${cost}`);
        break;
      }
      case "chat_reset": {
        const log = $("#chat-log");
        log.innerHTML = "";
        break;
      }
    }
  };
  panelWs.onclose = () => setTimeout(connectPanelFeed, 2500);
}

async function pushState(force = false) {
  if (!premiereWs || premiereWs.readyState !== WebSocket.OPEN) return;
  try {
    const state = await bridge.getState();
    const raw = JSON.stringify(state);
    if (force || raw !== lastStateJson) {
      lastStateJson = raw;
      premiereWs.send(JSON.stringify({ type: "state", state }));
    }
  } catch { /* Premiere busy */ }
}

async function runLocalAction(action: string) {
  switchTab("chat");
  const root = jobRootFromProject(currentProject);
  if (!root) return appendMessage("meta", "Salve ou abra um projeto no Premiere primeiro.");

  const meta = LOCAL_ACTION_META[action] || { title: action, start: `Executando ${action}…` };
  const needsSequence = ["stereo", "clean_speech", "sfx", "flatten", "captions_srt", "qc"].includes(action);
  if (needsSequence && !currentSequence) {
    return appendMessage("meta", "Abra uma sequência ativa na timeline primeiro.");
  }
  setActivity(true, meta.title, 0.02, meta.start);
  appendToolRow(`${meta.title} (local, sem crédito)`, meta.start);
  try {
    const r = await daemonFetch(`/api/actions/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job_root: root }),
    });
    const data = await r.json();
    finishActiveToolRow();
    setActivity(false);
    if (!r.ok) return appendMessage("meta", `Erro em ${meta.title}: ${data.detail || JSON.stringify(data)}`);
    if (action === "index") {
      const errs = Array.isArray(data.errors) && data.errors.length ? `\n- Avisos/erros: ${data.errors.length}` : "";
      const cachedTxt = data.cached ? ` (${data.cached} já estavam no cache)` : "";
      const speechTxt = data.with_speech != null ? `\n- ${data.with_speech} com fala transcrita · ${data.broll_only ?? 0} b-rolls/sem fala` : "";
      return appendMessage(
        "assistant",
        `**Análise concluída**\n- ${data.indexed ?? 0}/${data.total ?? 0} clipes indexados${cachedTxt}${speechTxt}${errs}`,
      );
    }
    if (action === "describe") {
      const warn = data.gpu_warning ? `\n**Aviso VRAM:** ${data.gpu_warning}` : "";
      const wake = data.wake_note ? ` (${data.wake_note})` : "";
      refreshProviders();
      return appendMessage(
        "assistant",
        `**Decupagem ${data.engine || "VLM"}**${wake}\n- ${data.clips_curated ?? 0} clipes avaliados\n- ${data.total_heroes ?? 0} hero shots (★4–5)\n- ${data.total_rejected ?? 0} trechos descartados${warn}`,
      );
    }
    if (data.native) {
      const list = (title: string, rows: any) =>
        Array.isArray(rows) && rows.length
          ? `\n- **${title}:**${rows.slice(0, 12).map((x: any) => `\n  - ${x}`).join("")}${rows.length > 12 ? `\n  - e mais ${rows.length - 12}` : ""}`
          : "";
      const seqName = data.sequence_name || data.sequence || "";
      return appendMessage(
        "assistant",
        `**${meta.title}: ${data.ok ? "pronto" : "terminou com problemas"}**${seqName ? ` em \`${seqName}\`` : ""}` +
          (data.note ? `\n- ${data.note}` : "") +
          (data.format_mismatch ? `\n- ${data.format_mismatch}` : "") +
          list("Não aplicado", data.not_applied) +
          list("Ficou só na sequência original", data.not_carried) +
          list("Falhas", data.failures),
      );
    }
    if (action === "sfx") {
      return appendMessage(
        "assistant",
        `**SFX aplicados** na trilha \`${data.sfx_track || "nova"}\`\n- ${data.whooshes ?? 0} whoosh(es) + ${data.pops ?? 0} pop(s) alinhados pelo ataque real\n- Clique em **Importar** no card acima para abrir a nova sequência.`,
      );
    }
    if (action === "captions_srt") {
      return appendMessage(
        "assistant",
        `**Legenda SRT pronta** (${data.cues ?? 0} blocos)\n- Clique em **Aplicar** no card acima para importar na trilha de legenda.`,
      );
    }
    if (action !== "qc") {
      const seqName = data.sequence || data.xml?.sequence || "";
      appendMessage(
        "assistant",
        `**${meta.title} concluído**${seqName ? ` — \`${seqName}\`` : ""}\n- Clique em **Importar** no card acima para abrir no Premiere.`,
      );
    }
  } catch (err: any) {
    finishActiveToolRow();
    setActivity(false);
    appendMessage("meta", `Erro de conexão em ${meta.title}: ${err?.message || err}`);
  }
}

const PROMPTS: Record<string, () => string> = {
  multicam: () => "Sincronize as câmeras deste trabalho com premiere_sync_multicam. Proponha o mapeamento de pastas e cores antes de rodar.",
  recipe: () => "Liste as receitas disponíveis com recipe(action='list') e siga o fluxo em 3 etapas (1. Selects limpos + Hero Shots → 2. Escaleta/Paper Edit para eu aprovar → 3. Rough Cut com J/L-cuts e alternativas).",
  trilha: () => "Analise a sequência ativa e proponha opções de trilha sonora e ducking de volume.",
  captions_overlay: () => "Gere o preview dos estilos de legenda e o overlay com alpha da legenda revisada na sequência ativa.",
};

async function runSearch() {
  const q = ($("#search-input") as HTMLInputElement).value.trim();
  const root = jobRootFromProject(currentProject);
  const box = $("#search-results");
  if (!root) {
    box.innerHTML = `<div class="empty-desc">Abra um projeto salvo no Premiere para buscar.</div>`;
    return;
  }
  if (!q) return;
  box.innerHTML = `<div class="empty-desc">Buscando…</div>`;
  const r = await daemonFetch("/api/search", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_root: root, query: q, kind: currentSearchKind, limit: 25 }),
  });
  const data = await r.json();
  const hits = [
    ...(data.speech || []).map((h: any) => ({ ...h, _src: "fala" })),
    ...(data.logs || []).map((h: any) => ({ ...h, _src: "nota" })),
    ...(data.visual || []).map((h: any) => ({ ...h, s: h.start ?? h.peak, e: h.end ?? (h.peak + 2), text: `CLIP ${h.score}`, _src: "clip" })),
  ];
  box.innerHTML = "";
  if (!hits.length) {
    box.innerHTML = `<div class="empty-desc">Nada encontrado para "${escapeHtml(q)}".</div>`;
    return;
  }
  for (const h of hits) {
    const row = document.createElement("div");
    row.className = "hit-row";
    row.setAttribute("role", "button");
    row.innerHTML =
      `<div class="hit-top"><span class="hit-clip">${escapeHtml(h.clip || "")}</span>` +
      `<span class="hit-tc">${formatTimecode(Number(h.s || 0))}</span></div>` +
      `<div class="hit-text">${escapeHtml(h.text || h._src)}</div>`;
    row.onclick = async () => {
      try {
        await bridge.openInSource(h.nle_path || h.path, Number(h.s || 0), Number(h.e || (Number(h.s || 0) + 2)));
      } catch (err: any) {
        appendMessage("meta", `Não abri o clipe no Source: ${err?.message || err}`);
      }
    };
    box.appendChild(row);
  }
}

async function sendChat(overrideText?: string) {
  const input = $("#chat-input") as HTMLTextAreaElement;
  const text = (overrideText ?? input.value).trim();
  if (!text) return;
  if (!overrideText) input.value = "";
  switchTab("chat");
  const provider = ($("#provider-select") as HTMLSelectElement).value || selectedProvider;
  const model = ($("#model-select") as HTMLSelectElement).value || selectedModel;
  persistSelection(provider, model, true);
  setActivity(true, `${provider}/${model}`, null, "Enviando contexto e iniciando resposta…");
  try {
    const r = await daemonFetch("/api/chat/send", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text,
        provider,
        model,
        job_root: jobRootFromProject(currentProject),
        project: currentProject,
      }),
    });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      setActivity(false);
      appendMessage("meta", `Não enviei a mensagem: ${data.detail || `erro ${r.status}`}`);
    }
  } catch (err: any) {
    setActivity(false);
    appendMessage("meta", `Erro ao enviar: ${err?.message || err}`);
  }
}

function onActivate(el: HTMLElement, fn: () => void) {
  el.onclick = fn;
  el.addEventListener("keydown", (e: KeyboardEvent) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fn();
    }
  });
}

function bindUI() {
  const provSel = $("#provider-select") as HTMLSelectElement;
  const modelSel = $("#model-select") as HTMLSelectElement;
  try {
    selectedProvider = localStorage.getItem("claudio_provider") || "claude";
    selectedModel = localStorage.getItem("claudio_model") || "sonnet";
  } catch { /* ignore */ }
  selectOptionSafely(provSel, selectedProvider);
  populateModelsForProvider(selectedProvider, selectedModel);

  document.querySelectorAll<HTMLElement>(".tab").forEach((el) => {
    onActivate(el, () => switchTab(el.dataset.tab || "chat"));
  });

  document.querySelectorAll<HTMLElement>("#search-kinds .seg").forEach((el) => {
    onActivate(el, () => {
      currentSearchKind = el.dataset.kind || "all";
      document.querySelectorAll<HTMLElement>("#search-kinds .seg").forEach((s) => s.classList.toggle("active", s === el));
    });
  });

  document.querySelectorAll<HTMLElement>("#view-flow .tile").forEach((el) => {
    onActivate(el, () => {
      if (el.dataset.local) runLocalAction(el.dataset.local);
      else if (el.dataset.prompt && PROMPTS[el.dataset.prompt]) sendChat(PROMPTS[el.dataset.prompt]());
    });
  });

  provSel.onchange = () => {
    const p = provSel.value || "claude";
    populateModelsForProvider(p);
    persistSelection(p, modelSel.value || selectedModel, true);
  };
  modelSel.onchange = () => {
    persistSelection(provSel.value || selectedProvider, modelSel.value || selectedModel, true);
  };

  onActivate($("#btn-send"), () => sendChat());
  onActivate($("#btn-stop"), () => daemonFetch("/api/chat/stop", { method: "POST" }));
  onActivate($("#btn-reset"), () =>
    daemonFetch("/api/chat/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: currentProject }),
    })
  );
  onActivate($("#btn-search"), () => runSearch());
  onActivate($("#btn-refresh-prov"), () => refreshProviders());
  onActivate($("#btn-save-keys"), () => saveApiKeys());

  $("#search-input").addEventListener("keydown", (e: KeyboardEvent) => {
    if (e.key === "Enter") {
      e.preventDefault();
      runSearch();
    }
  });

  $("#chat-input").addEventListener("keydown", (e: KeyboardEvent) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      sendChat();
    }
  });
}

if (typeof document !== "undefined") {
  bindUI();
  loadDaemonToken().finally(() => {
    connectPremiereBridge();
    connectPanelFeed();
    setInterval(() => pushState(false), 2500);
    setInterval(() => refreshProviders(), 30000);
  });
}
