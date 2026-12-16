/**
 * Cláudio v2 UXP Panel — connects to the local Python daemon (127.0.0.1:7788) over two
 * persistent WebSockets:
 *   - /ws/premiere : answers atomic Premiere UXP RPC commands and pushes live state
 *   - /ws/panel    : receives progress updates, chat stream, and typed Artifact Cards (zero regex!)
 */
import { PremiereBridge } from "./premiere/bridge";

const DAEMON_HTTP = "http://127.0.0.1:7788";
const DAEMON_WS = "ws://127.0.0.1:7788";

const $ = <T extends HTMLElement = HTMLElement>(sel: string) => document.querySelector<T>(sel)!;
const bridge = new PremiereBridge();

let lastStateJson = "";
let currentProject: string | null = null;
let currentSequence: string | null = null;
let premiereWs: WebSocket | null = null;
let panelWs: WebSocket | null = null;

function jobRootFromProject(proj: string | null): string | null {
  if (!proj) return null;
  const parts = proj.replace(/\\/g, "/").split("/");
  parts.pop();
  const last = (parts[parts.length - 1] || "").toLowerCase();
  if (last.startsWith("#") || last === "projeto") parts.pop();
  return parts.join("/");
}

function backupXmlPath(proj: string | null, seq: string | null): string | null {
  if (!proj || !seq) return null;
  const dir = proj.replace(/\\/g, "/").replace(/\/[^/]+$/, "");
  const safe = seq.replace(/[\\/:*?"<>|]/g, "_").slice(0, 60);
  const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
  return `${dir}/claudio_backups/${safe}_${stamp}.xml`;
}

function appendMessage(role: "user" | "assistant" | "meta" | "tool", text: string) {
  const log = $("#chat-log");
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.textContent = text;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

function appendImage(mediaType: string, base64Data: string) {
  const log = $("#chat-log");
  const img = document.createElement("img");
  img.className = "chat-img";
  img.src = `data:${mediaType};base64,${base64Data}`;
  log.appendChild(img);
  log.scrollTop = log.scrollHeight;
}

function appendArtifactCard(artifact: { id?: string; kind: string; label: string; path: string }) {
  const log = $("#chat-log");
  const card = document.createElement("div");
  card.className = "artifact-card";

  const info = document.createElement("div");
  info.className = "artifact-info";
  info.innerHTML = `<span class="badge">${artifact.kind}</span> <strong>${artifact.label}</strong><div class="artifact-path">${artifact.path}</div>`;

  const btn = document.createElement("button");
  btn.className = "btn-apply";
  btn.textContent = artifact.kind === "sequence_xml" ? "Importar no Premiere" : "Aplicar na timeline";
  btn.onclick = async () => {
    btn.disabled = true;
    btn.textContent = "Aplicando…";
    try {
      const r = await fetch(`${DAEMON_HTTP}/api/actions/apply_artifact`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(artifact),
      });
      const data = await r.json();
      btn.textContent = r.ok ? "Aplicado ✓" : `Erro: ${data.detail || "falhou"}`;
      if (!r.ok) btn.disabled = false;
    } catch {
      btn.textContent = "Erro de conexão";
      btn.disabled = false;
    }
  };

  card.append(info, btn);
  log.appendChild(card);
  log.scrollTop = log.scrollHeight;
}

function connectPremiereBridge() {
  premiereWs = new WebSocket(`${DAEMON_WS}/ws/premiere`);
  premiereWs.onopen = async () => {
    $("#conn-dot").className = "dot on";
    await pushState(true);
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

function connectPanelFeed() {
  panelWs = new WebSocket(`${DAEMON_WS}/ws/panel`);
  panelWs.onmessage = (ev) => {
    let msg: any;
    try { msg = JSON.parse(String(ev.data)); } catch { return; }
    switch (msg.type) {
      case "premiere_state": {
        const s = msg.state || {};
        currentProject = s.project || null;
        currentSequence = s.sequence || null;
        $("#slate-proj").textContent = s.project ? s.project.split(/[\\/]/).pop() : "sem projeto";
        $("#slate-seq").textContent = s.sequence || "—";
        $("#slate-tc").textContent = `${Number(s.playhead_s || 0).toFixed(1)}s`;
        break;
      }
      case "progress": {
        const bar = $("#progress-wrap");
        bar.style.display = msg.state === "done" ? "none" : "block";
        $("#progress-fill").style.width = `${Math.round((msg.fraction || 0) * 100)}%`;
        $("#progress-text").textContent = `${msg.kind}: ${msg.label || ""}`;
        break;
      }
      case "artifact":
        appendArtifactCard(msg.artifact);
        break;
      case "chat_user":
        appendMessage("user", msg.text);
        break;
      case "chat_assistant":
        appendMessage("assistant", msg.text);
        break;
      case "chat_tool_start":
        appendMessage("tool", `⚙ ${msg.tool}`);
        break;
      case "chat_image":
        appendImage(msg.media_type, msg.data);
        break;
      case "chat_done": {
        const cost = msg.cost_usd != null ? ` · US$ ${Number(msg.cost_usd).toFixed(2)}` : "";
        appendMessage("meta", `${msg.is_error ? "erro" : "pronto"}${cost}`);
        break;
      }
      case "chat_reset":
        $("#chat-log").innerHTML = "";
        break;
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
  const root = jobRootFromProject(currentProject);
  if (!root) return appendMessage("meta", "Salve ou abra um projeto no Premiere primeiro.");

  const needsXml = ["stereo", "clean_speech", "sfx", "flatten", "captions_srt", "qc"].includes(action);
  let xml_path: string | null = null;
  if (needsXml) {
    xml_path = backupXmlPath(currentProject, currentSequence);
    if (!xml_path) return appendMessage("meta", "Abra uma sequência ativa na timeline primeiro.");
    try {
      await bridge.exportActiveXml(xml_path);
    } catch (err: any) {
      return appendMessage("meta", `Não exportei a sequência: ${err?.message || err}`);
    }
  }

  appendMessage("tool", `● ${action} (local, sem IA)…`);
  const r = await fetch(`${DAEMON_HTTP}/api/actions/${action}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_root: root, xml_path }),
  });
  const data = await r.json();
  if (!r.ok) return appendMessage("meta", `Erro em ${action}: ${data.detail || JSON.stringify(data)}`);
  if (action === "describe") {
    const warn = data.gpu_warning ? ` · ⚠ ${data.gpu_warning}` : "";
    const wake = data.wake_note ? ` (${data.wake_note})` : "";
    return appendMessage("assistant", `Decupagem ${data.engine || "VLM"}${wake}: ${data.clips_curated ?? 0} clipes · ${data.total_heroes ?? 0} hero shots · ${data.total_rejected ?? 0} descartados${warn}`);
  }
  appendMessage("assistant", `${action} concluído: ${JSON.stringify(data.summary || data.sequence || data.indexed || "ok")}`);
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
  if (!q || !root) return;
  const r = await fetch(`${DAEMON_HTTP}/api/search`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_root: root, query: q, limit: 15 }),
  });
  const data = await r.json();
  const hits = [...(data.speech || []), ...(data.logs || []), ...(data.visual || [])];
  const box = $("#search-results");
  box.innerHTML = "";
  if (!hits.length) {
    box.textContent = "Nada encontrado.";
    return;
  }
  for (const h of hits) {
    const item = document.createElement("button");
    item.className = "hit-row";
    item.textContent = `${h.clip} (${h.s}s) — ${h.text || h.kind || ""}`;
    item.onclick = () => bridge.openInSource(h.nle_path || h.path, h.s, h.e);
    box.appendChild(item);
  }
}

async function sendChat(overrideText?: string) {
  const input = $("#chat-input") as HTMLTextAreaElement;
  const text = (overrideText ?? input.value).trim();
  if (!text) return;
  if (!overrideText) input.value = "";
  const model = ($("#model-select") as HTMLSelectElement).value;
  await fetch(`${DAEMON_HTTP}/api/chat/send`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, model, job_root: jobRootFromProject(currentProject) }),
  });
}

function bindUI() {
  $("#btn-send").onclick = () => sendChat();
  $("#btn-stop").onclick = () => fetch(`${DAEMON_HTTP}/api/chat/stop`, { method: "POST" });
  $("#btn-reset").onclick = () => fetch(`${DAEMON_HTTP}/api/chat/reset`, { method: "POST" });
  $("#btn-search").onclick = runSearch;
  $("#bin-toggle").onclick = (e) => {
    if ((e.target as HTMLElement).closest(".bin-controls")) return;
    $("#action-bin").classList.toggle("shut");
  };
  document.querySelectorAll<HTMLButtonElement>("#action-bin button").forEach((b) => {
    b.onclick = () => {
      if (b.dataset.local) runLocalAction(b.dataset.local);
      else if (b.dataset.prompt && PROMPTS[b.dataset.prompt]) sendChat(PROMPTS[b.dataset.prompt]());
    };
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
  connectPremiereBridge();
  connectPanelFeed();
  setInterval(() => pushState(false), 2500);
}
