/**
 * Cláudio v2 — Premiere Pro 25.6+ UXP DOM Bridge.
 *
 * Every mutation executes inside `project.lockedAccess(() => project.executeTransaction(...))`
 * so edits are atomic, thread-safe, and registered as a single Undo step (Ctrl+Z / Cmd+Z).
 * Async DOM queries always resolve BEFORE entering lockedAccess/executeTransaction.
 */

export type TrackKind = "video" | "audio" | "caption";

export interface PremiereOperation {
  op:
    | "overwrite_clip"
    | "insert_clip"
    | "move_clip"
    | "trim_clip"
    | "remove_clip"
    | "add_marker"
    | "set_motion"
    | "set_clip_volume"
    | "set_volume_keyframes"
    | "fill_channel"
    | "set_track_state"
    | "set_clip_enabled"
    | "list_sequences"
    | "set_active_sequence"
    | "duplicate_sequence"
    | "set_playhead"
    | "save_project"
    | "import_media"
    | "open_in_source"
    | "import_xml"
    | "export_xml"
    | "add_caption_track"
    | "place_mogrts";
  [key: string]: any;
}

export interface SequenceSummary {
  name: string;
  guid: string;
  active: boolean;
}

export interface LivePremiereState {
  project: string | null;
  sequence: string | null;
  frame_size: string | null;
  fps: string | null;
  playhead_s: number;
  video_tracks: number;
  audio_tracks: number;
  caption_tracks: number;
  selection: Array<{ name: string; start_s: number; end_s: number }>;
  sequences?: SequenceSummary[];
}

const normPath = (p: string) => String(p || "").replace(/\\/g, "/").normalize("NFC").toLowerCase();
const baseNameOf = (p: string) => {
  const parts = normPath(p).split("/");
  return parts[parts.length - 1] || "";
};
const dbToPremiereLevel = (db: number) => Math.pow(10, (db - 15) / 20); // Premiere Level: 1.0 = +15 dB

const premiereLevelToDb = (level: number) => 20 * Math.log10(Math.max(level, 1e-6)) + 15;
const TICKS_PER_SECOND = 254016000000;

/** Effects every clip carries; anything else is the editor's work and can't be rebuilt from scratch. */
const FIXED_EFFECTS = /^(Motion|Movimento|Opacity|Opacidade|Time Remapping|Remapeamento de tempo|Volume|Channel Volume|Volume d[oe]s? cana(l|is)|Panner|Pan|Balance|Equil[íi]brio|Intrinsic.*)$/i;

/** Param values come wrapped once or twice ({value: {value: n}}) depending on the Premiere build. */
const unwrapValue = (kf: any): any => {
  let v = kf;
  for (let i = 0; i < 3 && v && typeof v === "object" && "value" in v; i++) v = v.value;
  return v;
};

const STRUCTURAL_OPS = new Set([
  "overwrite_clip", "insert_clip", "move_clip", "trim_clip", "remove_clip", "set_clip_enabled", "duplicate_sequence",
]);

export class PremiereBridge {
  private ppro: any;

  constructor(pproModule?: any) {
    if (pproModule) {
      this.ppro = pproModule;
    } else {
      try {
        this.ppro = (globalThis as any).require("premierepro");
      } catch {
        this.ppro = null;
      }
    }
  }

  private ensurePpro(): any {
    if (!this.ppro) throw new Error("API UXP 'premierepro' indisponível neste ambiente.");
    return this.ppro;
  }

  /**
   * Run one locked, undoable transaction and THROW when Premiere refuses it
   * (executeTransaction()/addAction() signal refusal by returning false, not by throwing).
   */
  private runTransaction(project: any, label: string, build: (compound: any) => void): void {
    let result: any;
    let added = 0;
    let rejected = 0;
    project.lockedAccess(() => {
      result = project.executeTransaction((compound: any) => {
        build({
          addAction: (action: any) => {
            added++;
            const accepted = compound.addAction(action);
            if (accepted === false) rejected++;
            return accepted;
          },
        });
      }, label);
    });
    if (added === 0) return;
    if (result === false) throw new Error(`O Premiere recusou a transação "${label}".`);
    if (rejected > 0) throw new Error(`O Premiere recusou ${rejected} de ${added} ações em "${label}".`);
  }

  async getState(includeSequences = false): Promise<LivePremiereState> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) {
      return {
        project: null, sequence: null, frame_size: null, fps: null,
        playhead_s: 0, video_tracks: 0, audio_tracks: 0, caption_tracks: 0, selection: [],
      };
    }
    const seq = await project.getActiveSequence();
    const sequences = includeSequences ? await this.listSequencesFromProject(project, seq) : undefined;
    if (!seq) {
      return {
        project: project.path || null, sequence: null, frame_size: null, fps: null,
        playhead_s: 0, video_tracks: 0, audio_tracks: 0, caption_tracks: 0, selection: [],
        ...(sequences ? { sequences } : {}),
      };
    }
    const pos = seq.getPlayerPosition ? await seq.getPlayerPosition() : null;
    const frameSize = seq.getFrameSize ? await seq.getFrameSize() : null;
    const vCount = seq.getVideoTrackCount ? await seq.getVideoTrackCount() : 0;
    const aCount = seq.getAudioTrackCount ? await seq.getAudioTrackCount() : 0;
    let cCount = 0;
    if (seq.getCaptionTrackCount) {
      try {
        cCount = Number(await seq.getCaptionTrackCount()) || 0;
      } catch {
        cCount = 0;
      }
    }
    const sel: Array<{ name: string; start_s: number; end_s: number }> = [];
    if (seq.getSelection) {
      try {
        const selObj = await seq.getSelection();
        // Premiere Pro 25.6+ UXP returns a TrackItemSelection (with getTrackItems()), not a plain array
        let items: any[] = [];
        if (selObj && typeof selObj.getTrackItems === "function") {
          items = Array.from((await selObj.getTrackItems()) || []);
        } else if (selObj && typeof selObj.getItems === "function") {
          items = Array.from((await selObj.getItems()) || []);
        } else if (Array.isArray(selObj)) {
          items = selObj;
        }
        for (const it of items.slice(0, 20)) {
          const nm = typeof it.getName === "function" ? await it.getName() : (it.name || "");
          const st = typeof it.getStartTime === "function" ? await it.getStartTime() : it.start;
          const en = typeof it.getEndTime === "function" ? await it.getEndTime() : it.end;
          sel.push({
            name: String(nm || ""),
            start_s: Number(st?.seconds ?? 0),
            end_s: Number(en?.seconds ?? 0),
          });
        }
      } catch {
        /* ignore selection read errors */
      }
    }
    const fpsInfo = await this.readSequenceFps(seq);
    return {
      project: project.path || null,
      sequence: seq.name || null,
      frame_size: frameSize ? `${frameSize.width}x${frameSize.height}` : null,
      fps: fpsInfo.fps != null ? String(fpsInfo.fps) : fpsInfo.timebase,
      playhead_s: Number(pos?.seconds ?? 0),
      video_tracks: Number(vCount),
      audio_tracks: Number(aCount),
      caption_tracks: cCount,
      selection: sel,
      ...(sequences ? { sequences } : {}),
    };
  }

  private parseFpsValue(raw: any): { fps: number | null; timebase: string | null } {
    if (raw == null) return { fps: null, timebase: null };
    if (typeof raw === "object") {
      if (Number.isFinite(Number(raw.value)) && Number(raw.value) > 0 && Number(raw.value) <= 240) {
        const v = Math.round(Number(raw.value) * 1000) / 1000;
        const tpf = raw.ticksPerFrame != null ? String(raw.ticksPerFrame) : null;
        return { fps: v, timebase: tpf };
      }
      if (raw.ticksPerFrame != null) {
        return this.parseFpsValue(raw.ticksPerFrame);
      }
      if (raw.ticks != null) {
        return this.parseFpsValue(raw.ticks);
      }
      if (raw.seconds != null && Number(raw.seconds) > 0) {
        const v = Math.round((1 / Number(raw.seconds)) * 1000) / 1000;
        if (v > 0 && v <= 240) return { fps: v, timebase: String(raw.seconds) };
      }
      return { fps: null, timebase: null };
    }
    const str = String(raw).trim();
    if (!str) return { fps: null, timebase: null };
    const tb = Number(str);
    if (Number.isFinite(tb) && tb > 1e8) {
      // Premiere ticks per frame (254,016,000,000 ticks/sec)
      return { fps: Math.round((254016000000 / tb) * 1000) / 1000, timebase: str };
    }
    if (str.includes("/")) {
      const [a, b] = str.split("/").map(Number);
      if (a > 0 && b > 0) return { fps: Math.round((a / b) * 1000) / 1000, timebase: str };
    }
    if (Number.isFinite(tb) && tb > 0 && tb <= 240) {
      return { fps: Math.round(tb * 1000) / 1000, timebase: str };
    }
    return { fps: null, timebase: str };
  }

  private async readSequenceFps(seq: any): Promise<{ fps: number | null; timebase: string | null; fps_source: string }> {
    // 1. Official Premiere Pro 25.6+ UXP async method: seq.getTimebase() -> Promise<string> (ticks/frame)
    if (typeof seq?.getTimebase === "function") {
      try {
        const parsed = this.parseFpsValue(await seq.getTimebase());
        if (parsed.fps != null) return { ...parsed, fps_source: "seq.getTimebase" };
      } catch { /* try next */ }
    }
    // 2. Official Premiere Pro 25.6+ UXP SequenceSettings: seq.getSettings().getVideoFrameRate()
    if (typeof seq?.getSettings === "function") {
      try {
        const settings = await seq.getSettings();
        const fr = typeof settings?.getVideoFrameRate === "function"
          ? await settings.getVideoFrameRate()
          : (settings?.videoFrameRate ?? settings?.videoFrameRateTicks ?? settings?.timebase);
        const parsed = this.parseFpsValue(fr);
        if (parsed.fps != null) return { ...parsed, fps_source: "seq.getSettings" };
      } catch { /* try next */ }
    }
    // 3. Legacy/mock direct property fallback
    if (seq?.timebase != null) {
      const parsed = this.parseFpsValue(seq.timebase);
      if (parsed.fps != null) return { ...parsed, fps_source: "seq.timebase" };
    }
    if (seq?.videoFrameRate != null) {
      const parsed = this.parseFpsValue(seq.videoFrameRate);
      if (parsed.fps != null) return { ...parsed, fps_source: "seq.videoFrameRate" };
    }
    // Never silently lie with 24.0 — return null so callers know FPS was not exposed by Premiere
    return { fps: null, timebase: null, fps_source: "unknown" };
  }

  private async listSequencesFromProject(project: any, activeSeq?: any): Promise<SequenceSummary[]> {
    if (!project?.getSequences) return [];
    const seqs = Array.from((await project.getSequences()) || []) as any[];
    const active = activeSeq !== undefined ? activeSeq : (project.getActiveSequence ? await project.getActiveSequence() : null);
    const activeKey = active ? String(active.guid ?? active.name ?? "") : "";
    return seqs.map((s) => {
      const guid = String(s.guid ?? "");
      const name = String(s.name ?? "");
      const key = guid || name;
      return { name, guid, active: Boolean(activeKey && key === activeKey) };
    });
  }

  async listSequences(): Promise<{ sequences: SequenceSummary[] }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    return { sequences: await this.listSequencesFromProject(project) };
  }

  private async findSequence(project: any, query: { guid?: string; name?: string }): Promise<any> {
    if (!project?.getSequences) throw new Error("Este Premiere não expõe project.getSequences().");
    const seqs = Array.from((await project.getSequences()) || []) as any[];
    if (query.guid) {
      const wantGuid = String(query.guid).trim().toLowerCase();
      const byGuid = seqs.find((s) => String(s.guid ?? "").toLowerCase() === wantGuid);
      if (byGuid) return byGuid;
    }
    if (query.name) {
      const want = String(query.name).trim().toLowerCase();
      const exact = seqs.find((s) => String(s.name ?? "").trim().toLowerCase() === want);
      if (exact) return exact;
      const partial = seqs.find((s) => String(s.name ?? "").toLowerCase().includes(want));
      if (partial) return partial;
    }
    throw new Error(`Sequência não encontrada: ${query.name || query.guid || "(vazio)"}`);
  }

  private asFolderItem(item: any): any | null {
    const ppro = this.ppro;
    if (ppro?.FolderItem && typeof ppro.FolderItem.cast === "function") {
      try {
        const f = ppro.FolderItem.cast(item);
        if (f) return f;
      } catch {
        /* not a folder */
      }
    }
    if (item && typeof item.getItems === "function") return item;
    return null;
  }

  private asClipItem(item: any): any | null {
    const ppro = this.ppro;
    if (ppro?.ClipProjectItem && typeof ppro.ClipProjectItem.cast === "function") {
      try {
        const c = ppro.ClipProjectItem.cast(item);
        if (c) return c;
      } catch {
        /* not a clip */
      }
    }
    return item || null;
  }

  private async buildProjectItemMap(rootItem: any): Promise<{ byPath: Map<string, any>; byName: Map<string, any> }> {
    const byPath = new Map<string, any>();
    const byName = new Map<string, any>();
    const walk = async (folder: any) => {
      const items = folder.getItems ? Array.from((await folder.getItems()) || []) : folder.children || [];
      for (const it of items) {
        const clip = this.asClipItem(it);
        let hasPath = false;
        if (clip && typeof clip.getMediaFilePath === "function") {
          try {
            const mp = await clip.getMediaFilePath();
            if (mp) {
              const np = normPath(mp);
              if (!byPath.has(np)) byPath.set(np, it);
              hasPath = true;
            }
          } catch {
            /* ignore non-media items */
          }
        }
        const nm = String(it?.name || "").normalize("NFC").toLowerCase();
        // Names only identify items whose media path Premiere doesn't expose: cameras reuse file names (C0001.MP4)
        if (nm && !hasPath && !byName.has(nm)) byName.set(nm, it);

        const subFolder = this.asFolderItem(it);
        if (subFolder && subFolder !== folder) {
          await walk(subFolder);
        }
      }
    };
    const rootFolder = this.asFolderItem(rootItem) || rootItem;
    await walk(rootFolder);
    return { byPath, byName };
  }

  private async ensureImported(project: any, mediaPath: string, itemMap?: { byPath: Map<string, any>; byName: Map<string, any> }): Promise<{ item: any; reused: boolean }> {
    const want = normPath(mediaPath);
    const bn = baseNameOf(mediaPath);
    const root = await project.getRootItem();
    const before = itemMap ?? (await this.buildProjectItemMap(root));
    const hit = before.byPath.get(want) || (bn ? before.byName.get(bn) : null);
    if (hit) return { item: hit, reused: true };

    const imported = await project.importFiles([mediaPath], true, root, false);
    if (imported === false) throw new Error(`O Premiere recusou a importação: ${mediaPath}`);
    const after = await this.buildProjectItemMap(root);
    let item = after.byPath.get(want) || (bn ? after.byName.get(bn) : null);
    if (!item) {
      // Premiere may report the path in another spelling (symlink, mapped drive): accept only an item that is NEW
      const fresh = [...after.byPath.entries()].filter(([p]) => !before.byPath.has(p) && baseNameOf(p) === bn);
      if (fresh.length === 1) item = fresh[0][1];
    }
    if (!item) throw new Error(`Não foi possível importar no projeto: ${mediaPath}`);
    itemMap?.byPath.set(want, item);
    return { item, reused: false };
  }

  private async getComponents(trackItem: any): Promise<any[]> {
    // Real Premiere Pro 25.6+ / 2027 UXP exposes getComponentChain() -> getComponentCount() / getComponentAtIndex(i)
    if (trackItem.getComponentChain) {
      const chain = await trackItem.getComponentChain();
      if (chain && typeof chain.getComponentCount === "function" && typeof chain.getComponentAtIndex === "function") {
        const count = Number(await chain.getComponentCount()) || 0;
        const out = [];
        for (let i = 0; i < count; i++) {
          const comp = await chain.getComponentAtIndex(i);
          if (comp) out.push(comp);
        }
        return out;
      }
    }
    if (trackItem.getComponents) return (await trackItem.getComponents()) || [];
    return [];
  }

  private async getComponentParams(comp: any): Promise<any[]> {
    // Real Premiere Pro 25.6+ / 2027 UXP exposes comp.getParamCount() + comp.getParam(i)
    if (typeof comp.getParamCount === "function" && typeof comp.getParam === "function") {
      const count = Number(await comp.getParamCount()) || 0;
      const out = [];
      for (let i = 0; i < count; i++) {
        const p = await comp.getParam(i);
        if (p) out.push(p);
      }
      return out;
    }
    if (typeof comp.getParams === "function") return (await comp.getParams()) || [];
    return comp.params || [];
  }

  private async componentNamesOf(comp: any): Promise<string[]> {
    const names: string[] = [];
    if (typeof comp.getDisplayName === "function") {
      try { const v = await comp.getDisplayName(); if (v) names.push(String(v)); } catch { /* ignore */ }
    }
    if (typeof comp.getMatchName === "function") {
      try { const v = await comp.getMatchName(); if (v) names.push(String(v)); } catch { /* ignore */ }
    }
    if (typeof comp.displayName === "string" && comp.displayName) names.push(comp.displayName);
    if (typeof comp.matchName === "string" && comp.matchName) names.push(comp.matchName);
    if (typeof comp.name === "string" && comp.name) names.push(comp.name);
    return names;
  }

  private async paramNamesOf(param: any): Promise<string[]> {
    const names: string[] = [];
    if (typeof param.getDisplayName === "function") {
      try { const v = await param.getDisplayName(); if (v) names.push(String(v)); } catch { /* ignore */ }
    }
    if (typeof param.getMatchName === "function") {
      try { const v = await param.getMatchName(); if (v) names.push(String(v)); } catch { /* ignore */ }
    }
    if (typeof param.displayName === "string" && param.displayName) names.push(param.displayName);
    if (typeof param.name === "string" && param.name) names.push(param.name);
    return names;
  }

  private async describeComponentChain(trackItem: any): Promise<string> {
    const comps = await this.getComponents(trackItem);
    const parts: string[] = [];
    for (const c of comps) {
      const cn = (await this.componentNamesOf(c))[0] || "?";
      const ps = await this.getComponentParams(c);
      const pns = [];
      for (const p of ps) pns.push((await this.paramNamesOf(p))[0] || "?");
      parts.push(`${cn}[${pns.join(", ")}]`);
    }
    return parts.join("; ") || "(cadeia vazia)";
  }

  private async findComponentParam(trackItem: any, componentNames: RegExp, paramNames: RegExp): Promise<any | null> {
    const comps = await this.getComponents(trackItem);
    for (const comp of comps) {
      const cnames = await this.componentNamesOf(comp);
      if (!cnames.some((n) => componentNames.test(n))) continue;
      const params = await this.getComponentParams(comp);
      for (const p of params) {
        const pnames = await this.paramNamesOf(p);
        if (pnames.some((n) => paramNames.test(n))) return p;
      }
    }
    return null;
  }

  private async getTrack(seq: any, trackKind: TrackKind, trackIndex: number): Promise<any> {
    const method =
      trackKind === "video"
        ? "getVideoTrack"
        : trackKind === "audio"
          ? "getAudioTrack"
          : "getCaptionTrack";
    if (typeof seq[method] !== "function") {
      throw new Error(`Sequência não expõe ${method}().`);
    }
    const track = await seq[method](trackIndex);
    if (!track) throw new Error(`Trilha ${trackKind} #${trackIndex + 1} não encontrada.`);
    return track;
  }

  private async getTrackItems(seq: any, trackKind: TrackKind, trackIndex: number): Promise<any[]> {
    const track = await this.getTrack(seq, trackKind, trackIndex);
    if (track.getTrackItems) {
      const ppro = this.ensurePpro();
      const clipType = ppro.Constants?.TrackItemType?.CLIP ?? 1;
      return Array.from((await track.getTrackItems(clipType, false)) || []);
    }
    throw new Error("Track não expõe getTrackItems().");
  }

  private async getTrackItemAt(seq: any, trackKind: TrackKind, trackIndex: number, clipIndex: number): Promise<any> {
    const track = await this.getTrack(seq, trackKind, trackIndex);
    if (track.getTrackItems) {
      const ppro = this.ensurePpro();
      const clipType = ppro.Constants?.TrackItemType?.CLIP ?? 1;
      const items = await track.getTrackItems(clipType, false);
      if (!items || !items[clipIndex]) throw new Error(`Clipe #${clipIndex} não encontrado na trilha ${trackKind} #${trackIndex + 1}.`);
      return items[clipIndex];
    }
    if (track.getTrackItem) return track.getTrackItem(clipIndex);
    throw new Error("Track não expõe getTrackItems/getTrackItem.");
  }

  private createSingleItemSelection(item: any): any {
    const ppro = this.ensurePpro();
    if (!ppro.TrackItemSelection?.createEmptySelection) {
      throw new Error("Premiere não expõe TrackItemSelection.createEmptySelection().");
    }
    let selection: any = null;
    const created = ppro.TrackItemSelection.createEmptySelection((value: any) => {
      selection = value;
    });
    if (created !== true || !selection || typeof selection.addItem !== "function" || selection.addItem(item, false) !== true) {
      throw new Error("Premiere rejeitou a seleção de item para remoção.");
    }
    return selection;
  }

  async exportActiveXml(outPath: string): Promise<{ ok: boolean; path: string; sequence: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa no Premiere primeiro.");
    if (!ppro.ProjectConverter?.exportAsFinalCutProXML) {
      throw new Error("ProjectConverter.exportAsFinalCutProXML requer Premiere Pro 26.2+ (exporte o XML manualmente ou atualize o Premiere).");
    }
    const ok = await ppro.ProjectConverter.exportAsFinalCutProXML(seq, outPath, true);
    return { ok: Boolean(ok), path: outPath, sequence: seq.name || "" };
  }

  async importXml(xmlPath: string): Promise<{ ok: boolean; path: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    if (project.save) await project.save();
    const root = await project.getRootItem();
    const ok = await project.importFiles([xmlPath], false, root, false);
    return { ok: Boolean(ok), path: xmlPath };
  }

  async placeOverlay(movPath: string, atSeconds = 0): Promise<{ ok: boolean; track: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa antes de colocar o overlay.");

    const { item } = await this.ensureImported(project, movPath);
    const editor = await ppro.SequenceEditor.getEditor(seq);
    const newVideoTrackIndex = await seq.getVideoTrackCount();
    const atTime = await ppro.TickTime.createWithSeconds(atSeconds);

    this.runTransaction(project, "Cláudio: Colocar overlay", (compound: any) => {
      const act = editor.createOverwriteItemAction(item, atTime, newVideoTrackIndex, 0);
      compound.addAction(act);
    });
    return { ok: true, track: `V${newVideoTrackIndex + 1}` };
  }

  async addCaptionTrack(srtPath: string): Promise<{ ok: boolean; imported: boolean; track_created: boolean; note?: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa para importar legendas.");
    const { item } = await this.ensureImported(project, srtPath);
    if (seq.createCaptionTrack) {
      const ok = Boolean(await seq.createCaptionTrack(item, 0));
      return { ok, imported: true, track_created: ok };
    }
    return {
      ok: false,
      imported: true,
      track_created: false,
      note: "Esta build UXP do Premiere não expõe seq.createCaptionTrack(). O .srt foi importado no bin do projeto, mas a trilha C1 NÃO foi criada — arraste o .srt do bin para a timeline ou use Texto › Legendas › Importar legendas do arquivo.",
    };
  }

  async placeMogrts(plan: { style: string; mogrt: string; spacer?: string; blocks: Array<{ mogrt?: string; start: number; end: number; text: string; tempos: string }> }): Promise<{ ok: boolean; placed: number; imported?: boolean; track?: string; note?: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa para aplicar MOGRTs.");
    const editor = ppro.SequenceEditor?.getEditor ? await ppro.SequenceEditor.getEditor(seq) : null;
    if (typeof editor?.insertMogrtFromPath !== "function") {
      return { ok: false, placed: 0, note: `Este Premiere não deixa o plugin colocar MOGRTs na timeline. Arraste o arquivo para ela: ${plan.mogrt}` };
    }
    // Each caption is its own file with the text inside: a plugin that writes the text field leaves it blank (Premiere 27.0.1)
    if (!plan.blocks?.length || plan.blocks.some((b) => !b.mogrt)) {
      return { ok: false, placed: 0, note: "Este plano de legendas não tem os arquivos prontos (o modelo do After Effects ainda não existia, ou o plano é de uma versão antiga). Gere as legendas MOGRT de novo; nada foi colocado." };
    }
    const newVideoTrackIndex = await this.topEmptyVideoTrack(project, seq, editor, plan.spacer);
    const others = async () => ((await this.timelineSignature(project, seq)) ?? "").split("|").filter((x) => /^(video|audio)\d+:/.test(x) && !x.startsWith(`video${newVideoTrackIndex}:`)).join("|");
    const before = await others();
    let placed = 0;
    let filled = 0;
    const problems: string[] = [];
    const waiting: Array<{ item: any; blk: { start: number; text: string } }> = [];
    for (const blk of plan.blocks || []) {
      try {
        const startTick = await ppro.TickTime.createWithSeconds(blk.start);
        const endTick = await ppro.TickTime.createWithSeconds(blk.end);
        let items: any[] = [];
        project.lockedAccess
          ? project.lockedAccess(() => { items = Array.from(editor.insertMogrtFromPath(blk.mogrt, startTick, newVideoTrackIndex, 0) || []); })
          : (items = Array.from(editor.insertMogrtFromPath(blk.mogrt, startTick, newVideoTrackIndex, 0) || []));
        if (!items.length) throw new Error("o Premiere não devolveu o clipe");
        placed++;
        const item = items[0];
        if (item.createSetEndAction) {
          this.runTransaction(project, "Cláudio: Duração da legenda MOGRT", (compound: any) => compound.addAction(item.createSetEndAction(endTick)));
        }
        waiting.push({ item, blk });
      } catch (err: any) {
        problems.push(`${Number(blk.start).toFixed(2)}s: ${err?.message || err}`);
      }
    }
    // Read back only after every block is in: Premiere loads a template's fields a moment after inserting it
    let tries = 40;
    const canRead = typeof ppro.MogrtText !== "undefined"; // Premiere 27+
    for (const { item, blk } of canRead ? waiting : []) {
      try {
        await this.checkMogrtText(item, blk.text, tries);
        filled++;
      } catch (err: any) {
        tries = 3; // already waited 10 s once: do not repeat it for every caption
        problems.push(`${Number(blk.start).toFixed(2)}s: ${err?.message || err}`);
      }
    }
    if ((await others()) !== before) problems.unshift("clipes de outras trilhas mudaram de lugar: desfaça com Ctrl+Z / Cmd+Z");
    const total = (plan.blocks || []).length;
    const ok = placed > 0 && placed === total && (filled === placed || !canRead) && problems.length === 0;
    return {
      ok,
      placed,
      track: `V${newVideoTrackIndex + 1}`,
      ...(ok && !canRead ? { note: "Este Premiere não deixa o plugin ler o texto das legendas: confira na tela." } : {}),
      ...(ok ? {} : { note: `${placed}/${total} blocos colocados, ${filled} com o texto conferido.${problems.length ? ` ${problems.slice(0, 3).join("; ")}` : ""}` }),
    };
  }

  async openInSource(mediaPath: string, inS?: number, outS?: number): Promise<{ ok: boolean; name: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto.");
    const { item } = await this.ensureImported(project, mediaPath);
    const clipItem = this.asClipItem(item) || item;

    // Premiere UXP 25.6+ sets source In/Out via ClipProjectItem actions inside a transaction
    const ti = inS != null ? await ppro.TickTime.createWithSeconds(Math.max(0, Number(inS))) : null;
    const to = outS != null ? await ppro.TickTime.createWithSeconds(Math.max(0, Number(outS))) : null;
    if (ti || to) {
      let setViaAction = false;
      const anyMT = ppro.Constants?.MediaType?.ANY ?? 0;
      if (
        (ti && to && typeof clipItem.createSetInOutPointsAction === "function") ||
        (ti && typeof clipItem.createSetInPointAction === "function") ||
        (to && typeof clipItem.createSetOutPointAction === "function")
      ) {
        this.runTransaction(project, "Cláudio: Marcar In/Out no Source", (compound: any) => {
          if (ti && to && typeof clipItem.createSetInOutPointsAction === "function") {
            try {
              compound.addAction(clipItem.createSetInOutPointsAction(ti, to));
            } catch {
              compound.addAction(clipItem.createSetInOutPointsAction(ti, to, anyMT));
            }
            setViaAction = true;
          } else {
            if (ti && typeof clipItem.createSetInPointAction === "function") {
              compound.addAction(clipItem.createSetInPointAction(ti));
              setViaAction = true;
            }
            if (to && typeof clipItem.createSetOutPointAction === "function") {
              compound.addAction(clipItem.createSetOutPointAction(to));
              setViaAction = true;
            }
          }
        });
      }
      if (!setViaAction) {
        if (ti && typeof clipItem.setInPoint === "function") await clipItem.setInPoint(ti);
        if (to && typeof clipItem.setOutPoint === "function") await clipItem.setOutPoint(to);
      }
    }
    if (ppro.SourceMonitor?.openProjectItem) {
      await ppro.SourceMonitor.openProjectItem(item);
    }
    return { ok: true, name: item.name || mediaPath };
  }

  async executeOps(
    label: string,
    operations: PremiereOperation[]
  ): Promise<{ ok: boolean; applied: number; notes: string[]; failed?: string[]; verified?: boolean; sequences?: SequenceSummary[] }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    let seq = await project.getActiveSequence();
    let editor = seq && ppro.SequenceEditor ? await ppro.SequenceEditor.getEditor(seq) : null;

    // Phase 1: Resolve EVERY async handle BEFORE entering lockedAccess / executeTransaction
    const prepared: Array<Record<string, any>> = [];
    const notes: string[] = [];
    const failed: string[] = [];
    let shouldSaveAfter = false;
    let listedSequences: SequenceSummary[] | undefined;

    for (const op of operations) {
      if (op.op === "import_xml") {
        const r = await this.importXml(op.path);
        if (r.ok) notes.push(`XML importado: ${op.path}`);
        else failed.push(`O Premiere recusou importar o XML: ${op.path}`);
        continue;
      }
      if (op.op === "export_xml") {
        const r = await this.exportActiveXml(op.path);
        if (r.ok) notes.push(`XML exportado: ${op.path}`);
        else failed.push(`O Premiere não exportou o XML: ${op.path}`);
        continue;
      }
      if (op.op === "add_caption_track") {
        const r = await this.addCaptionTrack(op.path);
        if (r.ok) notes.push(`Legenda adicionada: ${op.path}`);
        else failed.push(r.note || `O Premiere não criou a trilha de legenda: ${op.path}`);
        continue;
      }
      if (op.op === "open_in_source") {
        await this.openInSource(op.path, op.in_s, op.out_s);
        notes.push(`Aberto no Source: ${op.path}`);
        continue;
      }
      if (op.op === "import_media") {
        await this.ensureImported(project, op.path);
        notes.push(`Importado: ${op.path}`);
        continue;
      }
      if (op.op === "list_sequences") {
        listedSequences = await this.listSequencesFromProject(project, seq);
        notes.push(`Sequências no projeto: ${listedSequences.length}`);
        continue;
      }
      if (op.op === "set_active_sequence") {
        const target = await this.findSequence(project, { guid: op.guid, name: op.name });
        if (project.setActiveSequence) await project.setActiveSequence(target);
        if (project.openSequence) {
          try {
            await project.openSequence(target);
          } catch {
            /* openSequence is optional when setActiveSequence already activates it */
          }
        }
        seq = target;
        editor = seq && ppro.SequenceEditor ? await ppro.SequenceEditor.getEditor(seq) : null;
        notes.push(`Sequência ativa: ${target.name || op.name || op.guid}`);
        continue;
      }
      if (op.op === "set_playhead") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_playhead.");
        if (!seq.setPlayerPosition) throw new Error("Sequência não expõe setPlayerPosition().");
        const t = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        await seq.setPlayerPosition(t);
        notes.push(`Playhead movido para ${Number(op.at_s ?? 0).toFixed(2)}s`);
        continue;
      }
      if (op.op === "save_project") {
        shouldSaveAfter = true;
        continue;
      }
      if (op.op === "set_track_state") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_track_state.");
        const kind = (op.track_kind || "video") as TrackKind;
        const idx = Number(op.track_index ?? 0);
        const track = await this.getTrack(seq, kind, idx);
        const changes: string[] = [];
        if (op.muted != null) {
          if (!track.setMute) throw new Error(`Trilha ${kind} #${idx + 1} não expõe setMute().`);
          await track.setMute(Boolean(op.muted));
          changes.push(op.muted ? "muted" : "unmuted");
        }
        if (op.locked != null) {
          if (typeof track.setLocked === "function") {
            await track.setLocked(Boolean(op.locked));
            changes.push(op.locked ? "locked" : "unlocked");
          } else {
            changes.push("lock não suportado nesta build UXP");
          }
        }
        notes.push(`Trilha ${kind} #${idx + 1}: ${changes.join(", ") || "sem alterações"}`);
        continue;
      }

      if (op.op === "duplicate_sequence") {
        const targetSeq = op.name || op.guid
          ? await this.findSequence(project, { guid: op.guid, name: op.name })
          : seq;
        if (!targetSeq) throw new Error("Nenhuma sequência para duplicar.");
        if (typeof targetSeq.createCloneAction !== "function") {
          throw new Error("Este Premiere não expõe sequence.createCloneAction().");
        }
        prepared.push({ op, targetSeq });
      } else if (op.op === "overwrite_clip" || op.op === "insert_clip") {
        if (!editor) throw new Error(`Nenhuma sequência ativa para ${op.op}.`);
        const { item } = await this.ensureImported(project, op.path);
        const time = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        prepared.push({ op, item, time });
      } else if (op.op === "move_clip") {
        if (!seq) throw new Error("Nenhuma sequência ativa para move_clip.");
        const kind = (op.track_kind || "video") as TrackKind;
        const clip = await this.getTrackItemAt(seq, kind, Number(op.track_index ?? 0), Number(op.clip_index ?? 0));
        let deltaS: number;
        if (op.delta_s != null) {
          deltaS = Number(op.delta_s);
        } else if (op.new_start_s != null) {
          const cur = clip.getStartTime ? await clip.getStartTime() : clip.start;
          deltaS = Number(op.new_start_s) - Number(cur?.seconds ?? 0);
        } else {
          throw new Error("move_clip exige delta_s ou new_start_s.");
        }
        const offsetTick = await ppro.TickTime.createWithSeconds(deltaS);
        prepared.push({ op, clip, offsetTick });
      } else if (op.op === "trim_clip") {
        if (!seq) throw new Error("Nenhuma sequência ativa para trim_clip.");
        const kind = (op.track_kind || "video") as TrackKind;
        const clip = await this.getTrackItemAt(seq, kind, Number(op.track_index ?? 0), Number(op.clip_index ?? 0));
        const edits: Array<{ method: string; tick: any }> = [];
        if (op.new_start_s != null) edits.push({ method: "createSetStartAction", tick: await ppro.TickTime.createWithSeconds(Number(op.new_start_s)) });
        if (op.new_end_s != null) edits.push({ method: "createSetEndAction", tick: await ppro.TickTime.createWithSeconds(Number(op.new_end_s)) });
        if (op.new_in_s != null) edits.push({ method: "createSetInPointAction", tick: await ppro.TickTime.createWithSeconds(Number(op.new_in_s)) });
        if (op.new_out_s != null) edits.push({ method: "createSetOutPointAction", tick: await ppro.TickTime.createWithSeconds(Number(op.new_out_s)) });
        if (edits.length === 0) throw new Error("trim_clip exige ao menos um de new_start_s, new_end_s, new_in_s ou new_out_s.");
        prepared.push({ op, clip, edits });
      } else if (op.op === "remove_clip") {
        if (!seq) throw new Error("Nenhuma sequência ativa para remove_clip.");
        const kind = (op.track_kind || "video") as TrackKind;
        const clip = await this.getTrackItemAt(seq, kind, Number(op.track_index ?? 0), Number(op.clip_index ?? 0));
        const mediaType =
          ppro.Constants?.MediaType?.[kind.toUpperCase()] ??
          ppro.Constants?.MediaType?.ANY ??
          0;
        prepared.push({ op, clip, mediaType });
      } else if (op.op === "set_clip_enabled") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_clip_enabled.");
        const kind = (op.track_kind || "video") as TrackKind;
        const clip = await this.getTrackItemAt(seq, kind, Number(op.track_index ?? 0), Number(op.clip_index ?? 0));
        prepared.push({ op, clip, disabled: !Boolean(op.enabled) });
      } else if (op.op === "add_marker") {
        if (!seq) throw new Error("Nenhuma sequência ativa para add_marker.");
        const seqMarkers =
          ppro.Markers && typeof ppro.Markers.getMarkers === "function"
            ? await ppro.Markers.getMarkers(seq)
            : seq?.markers;
        if (!seqMarkers || typeof seqMarkers.createAddMarkerAction !== "function") {
          throw new Error("Sequência não expõe Markers.createAddMarkerAction().");
        }
        const time = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        const durTick = op.duration_s
          ? await ppro.TickTime.createWithSeconds(Math.max(0, Number(op.duration_s)))
          : (ppro.TickTime.TIME_ZERO ?? (await ppro.TickTime.createWithSeconds(0)));
        const markerType = ppro.Marker?.MARKER_TYPE_COMMENT ?? "Comment";
        prepared.push({ op, seqMarkers, time, durTick, markerType });
      } else if (op.op === "set_motion") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_motion.");
        const clip = await this.getTrackItemAt(seq, "video", Number(op.video_track ?? 0), Number(op.clip_index ?? 0));
        const params: Array<{ param: any; value: any }> = [];
        const missing: string[] = [];
        if (op.scale_pct != null) {
          const p = await this.findComponentParam(clip, /(Motion|Movimento)/i, /^(Scale|Escala)$/i);
          if (p) params.push({ param: p, value: Number(op.scale_pct) });
          else missing.push("escala");
        }
        if (op.rotation_deg != null) {
          const p = await this.findComponentParam(clip, /(Motion|Movimento)/i, /^(Rotation|Rota[çc][ãa]o)$/i);
          if (p) params.push({ param: p, value: Number(op.rotation_deg) });
          else missing.push("rotação");
        }
        if (op.position_x != null || op.position_y != null) {
          const p = await this.findComponentParam(clip, /(Motion|Movimento)/i, /^(Position|Posi[çc][ãa]o)$/i);
          if (p) {
            let curX = 0.5;
            let curY = 0.5;
            try {
              const cur = p.getStartValue ? await p.getStartValue() : null;
              const val = cur?.value ?? cur;
              if (val && typeof val.x === "number") curX = val.x;
              if (val && typeof val.y === "number") curY = val.y;
            } catch {
              /* fallback to center 0.5, 0.5 */
            }
            const x = op.position_x != null ? Number(op.position_x) : curX;
            const y = op.position_y != null ? Number(op.position_y) : curY;
            const pt = typeof ppro.PointF === "function" ? new ppro.PointF(x, y) : { x, y };
            params.push({ param: p, value: pt });
          } else {
            missing.push("posição");
          }
        }
        if (op.opacity_pct != null) {
          const p = await this.findComponentParam(clip, /(Opacity|Opacidade)/i, /^(Opacity|Opacidade)$/i);
          if (p) params.push({ param: p, value: Number(op.opacity_pct) });
          else missing.push("opacidade");
        }
        if (missing.length > 0) {
          throw new Error(`set_motion: parâmetro não encontrado no clipe (${missing.join(", ")}; componentes: ${await this.describeComponentChain(clip)}). Nada desta edição foi aplicado.`);
        }
        if (params.length === 0) throw new Error("set_motion exige ao menos um de scale_pct, rotation_deg, position_x/y ou opacity_pct.");
        prepared.push({ op, params });
      } else if (op.op === "set_clip_volume") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_clip_volume.");
        const trackIdx = Number(op.audio_track ?? 0);
        const clips =
          op.clip_index == null || op.clip_index === "all"
            ? await this.getTrackItems(seq, "audio", trackIdx)
            : [await this.getTrackItemAt(seq, "audio", trackIdx, Number(op.clip_index))];
        if (clips.length === 0) throw new Error(`Nenhum clipe encontrado na trilha audio #${trackIdx + 1}.`);
        const level = dbToPremiereLevel(Number(op.gain_db ?? 0));
        const targets: Array<{ levelParam: any; level: number; wasTimeVarying: boolean }> = [];
        for (const clip of clips) {
          const levelParam = await this.findComponentParam(clip, /(Volume|AUVolume)/i, /^(Level|N[ií]vel|Volume)$/i);
          if (!levelParam) {
            const chainDesc = await this.describeComponentChain(clip);
            throw new Error(`Parâmetro Volume › Level não encontrado no clipe (componentes: ${chainDesc}).`);
          }
          const wasTimeVarying = levelParam.isTimeVarying ? Boolean(await levelParam.isTimeVarying()) : false;
          targets.push({ levelParam, level, wasTimeVarying });
        }
        prepared.push({ op, targets });
      } else if (op.op === "set_volume_keyframes") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_volume_keyframes.");
        const clip = await this.getTrackItemAt(seq, "audio", Number(op.audio_track ?? 0), Number(op.clip_index ?? 0));
        const levelParam = await this.findComponentParam(clip, /(Volume|AUVolume)/i, /^(Level|N[ií]vel|Volume)$/i);
        if (!levelParam) {
          const chainDesc = await this.describeComponentChain(clip);
          throw new Error(`Parâmetro Volume › Level não encontrado no clipe (componentes: ${chainDesc}).`);
        }
        const kfs = [];
        const toMedia = await this.mediaClock(clip);
        for (const kf of op.keyframes || []) {
          const tick = await ppro.TickTime.createWithSeconds(toMedia(Number(kf.time_s)));
          kfs.push({ tick, level: dbToPremiereLevel(Number(kf.db)) });
        }
        if (kfs.length === 0) throw new Error("set_volume_keyframes exige ao menos um keyframe.");
        prepared.push({ op, levelParam, kfs });
      } else if (op.op === "fill_channel") {
        // One-sided audio (a lav on L or R) → both sides, in place, with Premiere's own audio effect
        if (!seq) throw new Error("Nenhuma sequência ativa para fill_channel.");
        const clip = await this.getTrackItemAt(seq, "audio", Number(op.audio_track ?? 0), Number(op.clip_index ?? 0));
        const live = String(op.live_side || "").toUpperCase();
        if (live !== "L" && live !== "R") throw new Error("fill_channel exige live_side 'L' ou 'R' (lado que tem som).");
        const pattern = live === "L"
          ? /^(Fill Right with Left|Preencher (a |o )?direit[ao] com (a |o )?esquerd[ao])$/i
          : /^(Fill Left with Right|Preencher (a |o )?esquerd[ao] com (a |o )?direit[ao])$/i;
        const present = [];
        for (const comp of await this.getComponents(clip)) present.push(...(await this.componentNamesOf(comp)));
        if (present.some((n) => pattern.test(n))) {
          notes.push(`Clipe ${op.clip_index} de A${Number(op.audio_track ?? 0) + 1}: já estava preenchido nos dois lados.`);
          continue;
        }
        const names: string[] = ppro.AudioFilterFactory?.getDisplayNames
          ? Array.from((await ppro.AudioFilterFactory.getDisplayNames()) || []) as string[]
          : [];
        const effect = names.find((n) => pattern.test(String(n)));
        if (!effect) throw new Error("Este Premiere não listou o efeito de preencher canal (Fill Left/Right).");
        const component = await ppro.AudioFilterFactory.createComponentByDisplayName(effect, clip);
        const chain = await clip.getComponentChain();
        if (!component || !chain?.createAppendComponentAction) throw new Error(`Não consegui criar o efeito "${effect}".`);
        prepared.push({ op, chain, component });
      } else {
        throw new Error(`Operação desconhecida em executeOps: ${String((op as any).op)}`);
      }
    }

    // Phase 2: Execute all DOM actions inside ONE atomic Undo transaction
    let applied = notes.length;
    let verified: boolean | undefined;
    if (prepared.length > 0) {
      if (!seq && !prepared.every((e) => e.op.op === "duplicate_sequence")) {
        throw new Error("Nenhuma sequência ativa para aplicar operações.");
      }
      const structural = prepared.some((e) => STRUCTURAL_OPS.has(e.op.op));
      const beforeSig = structural ? await this.timelineSignature(project, seq) : null;
      this.runTransaction(project, `Cláudio: ${label}`, (compound: any) => {
        for (const entry of prepared) {
          const { op } = entry;
          if (op.op === "duplicate_sequence") {
            compound.addAction(entry.targetSeq.createCloneAction());
            applied++;
          } else if (op.op === "overwrite_clip" && editor) {
            compound.addAction(
              editor.createOverwriteItemAction(entry.item, entry.time, Number(op.video_track ?? 0), Number(op.audio_track ?? 0))
            );
            applied++;
          } else if (op.op === "insert_clip" && editor) {
            compound.addAction(
              editor.createInsertProjectItemAction(
                entry.item, entry.time, Number(op.video_track ?? 0), Number(op.audio_track ?? 0), Boolean(op.limit_shift ?? false)
              )
            );
            applied++;
          } else if (op.op === "move_clip") {
            compound.addAction(entry.clip.createMoveAction(entry.offsetTick));
            applied++;
          } else if (op.op === "trim_clip") {
            for (const { method, tick } of entry.edits || []) {
              if (typeof entry.clip[method] !== "function") {
                throw new Error(`Clipe não expõe ${method}().`);
              }
              compound.addAction(entry.clip[method](tick));
              applied++;
            }
          } else if (op.op === "remove_clip") {
            if (!editor?.createRemoveItemsAction) {
              throw new Error("SequenceEditor não expõe createRemoveItemsAction().");
            }
            const sel = this.createSingleItemSelection(entry.clip);
            compound.addAction(editor.createRemoveItemsAction(sel, Boolean(op.ripple ?? false), entry.mediaType, false));
            applied++;
          } else if (op.op === "set_clip_enabled") {
            if (typeof entry.clip.createSetDisabledAction !== "function") {
              throw new Error("Clipe não expõe createSetDisabledAction().");
            }
            compound.addAction(entry.clip.createSetDisabledAction(entry.disabled));
            applied++;
          } else if (op.op === "add_marker" && entry.seqMarkers?.createAddMarkerAction) {
            compound.addAction(
              entry.seqMarkers.createAddMarkerAction(
                String(op.name || "Cláudio"),
                entry.markerType,
                entry.time,
                entry.durTick,
                String(op.comment || "")
              )
            );
            applied++;
          } else if (op.op === "set_motion") {
            for (const { param, value } of entry.params || []) {
              const kf = param.createKeyframe(value);
              compound.addAction(param.createSetValueAction(kf, true));
              applied++;
            }
          } else if (op.op === "set_clip_volume") {
            for (const { levelParam, level, wasTimeVarying } of entry.targets || []) {
              if (wasTimeVarying && levelParam.createSetTimeVaryingAction) {
                compound.addAction(levelParam.createSetTimeVaryingAction(false));
              }
              const kf = levelParam.createKeyframe(level);
              compound.addAction(levelParam.createSetValueAction(kf, true));
              applied++;
            }
          } else if (op.op === "fill_channel") {
            compound.addAction(entry.chain.createAppendComponentAction(entry.component));
            applied++;
          } else if (op.op === "set_volume_keyframes") {
            const p = entry.levelParam;
            if (p.createSetTimeVaryingAction) {
              compound.addAction(p.createSetTimeVaryingAction(true));
            }
            for (const { tick, level } of entry.kfs || []) {
              const kf = p.createKeyframe(level);
              if (kf && typeof kf === "object") kf.position = tick;
              compound.addAction(p.createAddKeyframeAction(kf));
              applied++;
            }
          }
        }
      });
      if (beforeSig !== null) {
        // Premiere can report success without committing: re-read the timeline and say so when nothing moved
        const afterSig = await this.timelineSignature(project, seq);
        if (afterSig !== null) {
          verified = afterSig !== beforeSig;
          if (!verified) notes.push("Atenção: o Premiere aceitou a operação, mas a timeline relida está igual à de antes. Confira antes de continuar.");
        }
      }
    }

    if (shouldSaveAfter) {
      if (project.save) await project.save();
      notes.push("Projeto salvo.");
      applied++;
    }

    return {
      ok: failed.length === 0,
      applied,
      notes,
      ...(failed.length > 0 ? { failed } : {}),
      ...(verified !== undefined ? { verified } : {}),
      ...(listedSequences ? { sequences: listedSequences } : {}),
    };
  }

  /**
   * Read the active Premiere timeline natively via UXP DOM — zero XML export needed.
   */
  /** Timeline seconds → the clip's own media seconds, which is the clock Premiere keyframes live on. */
  private async mediaClock(item: any): Promise<(timelineS: number) => number> {
    const st = item.getStartTime ? await item.getStartTime() : item.start;
    const inp = item.getInPoint ? await item.getInPoint() : null;
    const speed = item.getSpeed ? Number(await item.getSpeed()) || 1 : 1;
    const start = Number(st?.seconds ?? 0);
    const srcIn = Number(inp?.seconds ?? 0);
    return (t) => srcIn + (t - start) * speed;
  }

  private async rememberInOut(saved: Map<string, { clipItem: any; inS: number; outS: number }>, path: string, clipItem: any): Promise<void> {
    if (saved.has(path) || typeof clipItem.getInPoint !== "function" || typeof clipItem.getOutPoint !== "function") return;
    try {
      const mt = this.ensurePpro().Constants?.MediaType?.ANY ?? 0;
      const a = Number((await clipItem.getInPoint(mt))?.seconds);
      const b = Number((await clipItem.getOutPoint(mt))?.seconds);
      if (Number.isFinite(a) && Number.isFinite(b)) saved.set(path, { clipItem, inS: a, outS: b });
    } catch {
      /* no marks to preserve */
    }
  }

  /** The build borrows each bin clip's In/Out; put back the marks the editor had there. */
  private async restoreInOut(project: any, saved: Map<string, { clipItem: any; inS: number; outS: number }>): Promise<void> {
    const ppro = this.ensurePpro();
    const mt = ppro.Constants?.MediaType?.ANY ?? 0;
    const todo: Array<{ clipItem: any; a: any; b: any }> = [];
    for (const { clipItem, inS, outS } of saved.values()) {
      try {
        const a = Number((await clipItem.getInPoint(mt))?.seconds);
        const b = Number((await clipItem.getOutPoint(mt))?.seconds);
        // After clearing, a clip without marks reads back exactly what it had before
        if (outS > inS && (Math.abs(a - inS) > 0.001 || Math.abs(b - outS) > 0.001)) {
          todo.push({ clipItem, a: await ppro.TickTime.createWithSeconds(inS), b: await ppro.TickTime.createWithSeconds(outS) });
        }
      } catch {
        /* clip vanished meanwhile */
      }
    }
    if (todo.length === 0) return;
    try {
      this.runTransaction(project, "Cláudio: Devolver In/Out do editor", (compound: any) => {
        for (const { clipItem, a, b } of todo) {
          if (typeof clipItem.createSetInOutPointsAction === "function") compound.addAction(clipItem.createSetInOutPointsAction(a, b));
        }
      });
    } catch {
      /* marks are a courtesy; the build itself is fine */
    }
  }

  /** A clone is born as "<name> Copy"; give it the edit's name (best effort: the build doesn't depend on it). */
  private async renameSequence(project: any, seq: any, name: string): Promise<void> {
    try {
      const item = seq.getProjectItem ? await seq.getProjectItem() : null;
      if (!item || typeof item.createSetNameAction !== "function") return;
      this.runTransaction(project, "Cláudio: Nomear sequência", (compound: any) => {
        compound.addAction(item.createSetNameAction(name));
      });
    } catch {
      /* keeps the default name */
    }
  }

  private async clearSequenceMarkers(project: any, seq: any): Promise<void> {
    try {
      const ms = await this.ensurePpro().Markers.getMarkers(seq);
      const list = Array.from((await ms.getMarkers()) || []) as any[];
      if (list.length === 0 || typeof ms.createRemoveMarkerAction !== "function") return;
      this.runTransaction(project, "Cláudio: Limpar marcadores herdados", (compound: any) => {
        for (const m of list) compound.addAction(ms.createRemoveMarkerAction(m));
      });
    } catch {
      /* inherited markers are only noise */
    }
  }

  private async disableAllVideo(project: any, seq: any): Promise<void> {
    const items: any[] = [];
    const count = Number(await seq.getVideoTrackCount());
    for (let i = 0; i < count; i++) items.push(...(await this.getTrackItems(seq, "video", i)));
    if (items.length === 0) return;
    this.runTransaction(project, "Cláudio: Desativar ângulos originais", (compound: any) => {
      for (const it of items) compound.addAction(it.createSetDisabledAction(true));
    });
  }

  private async sequenceFormat(seq: any): Promise<{ width: number; height: number; fps: number | null; ticks_per_frame: number | null }> {
    const size = seq.getFrameSize ? await seq.getFrameSize() : null;
    const info = await this.readSequenceFps(seq);
    const tb = Number(info.timebase);
    return {
      width: Number(size?.width ?? 0),
      height: Number(size?.height ?? 0),
      fps: info.fps,
      ticks_per_frame: Number.isFinite(tb) && tb > 1e8 ? tb : null,
    };
  }

  /** Give the target sequence the requested size/FPS, or refuse: a silent mismatch rotates and rescales the whole edit. */
  private async applySequenceFormat(
    project: any,
    seq: any,
    want: { width: number; height: number; fps_num: number; fps_den: number } | undefined,
    empty: boolean
  ): Promise<{ width: number; height: number; fps: number | null; ticks_per_frame: number | null; applied: boolean }> {
    const ppro = this.ensurePpro();
    const now = await this.sequenceFormat(seq);
    if (!want) return { ...now, applied: false };
    const wantTpf = Math.round((TICKS_PER_SECOND * want.fps_den) / want.fps_num);
    const label = (f: { width: number; height: number; fps: number | null }) => `${f.width}x${f.height} @ ${f.fps ?? "?"} fps`;
    const wantLabel = label({ width: want.width, height: want.height, fps: Math.round((want.fps_num / want.fps_den) * 1000) / 1000 });
    const matches = (f: { width: number; height: number; fps: number | null; ticks_per_frame: number | null }) =>
      (f.width === 0 || (f.width === want.width && f.height === want.height)) &&
      (f.ticks_per_frame != null ? Math.abs(f.ticks_per_frame - wantTpf) < 2 : f.fps == null || Math.abs(f.fps - want.fps_num / want.fps_den) < 0.002);
    if (matches(now)) return { ...now, applied: true };
    if (!empty) {
      throw new Error(`A sequência "${seq.name}" é ${label(now)} e a montagem pede ${wantLabel}. Ela já tem clipes, então não mudei o formato: use target="new".`);
    }
    if (typeof seq.getSettings !== "function" || typeof seq.createSetSettingsAction !== "function") {
      throw new Error(`Este Premiere não deixa mudar o formato da sequência (está em ${label(now)}, a montagem pede ${wantLabel}).`);
    }
    const settings = await seq.getSettings();
    const rect = await settings.getVideoFrameRect();
    rect.width = want.width;
    rect.height = want.height;
    await settings.setVideoFrameRect(rect);
    const rate = ppro.FrameRate.createWithValue(want.fps_num / want.fps_den);
    try { rate.ticksPerFrame = wantTpf; } catch { /* some builds expose it read-only */ }
    await settings.setVideoFrameRate(rate);
    this.runTransaction(project, `Cláudio: Formato ${wantLabel}`, (compound: any) => {
      compound.addAction(seq.createSetSettingsAction(settings));
    });
    const after = await this.sequenceFormat(seq);
    if (!matches(after)) {
      throw new Error(`Pedi ${wantLabel}, mas a sequência "${seq.name}" ficou em ${label(after)}. Montagem cancelada antes de colocar clipes.`);
    }
    return { ...after, applied: true };
  }

  /** Motion, opacity, volume and the names of any other effect on a placed clip. */
  private async readClipEffects(item: any, kind: "video" | "audio"): Promise<Record<string, any>> {
    const out: Record<string, any> = {};
    const num = async (comp: RegExp, param: RegExp): Promise<any> => {
      const p = await this.findComponentParam(item, comp, param);
      return p?.getStartValue ? { p, v: unwrapValue(await p.getStartValue()) } : null;
    };
    const animated: string[] = [];
    const isAnimated = async (p: any) => (p?.isTimeVarying ? Boolean(await p.isTimeVarying()) : false);
    if (kind === "video") {
      const fields: Array<[string, RegExp, RegExp]> = [
        ["scale_pct", /(Motion|Movimento)/i, /^(Scale|Escala)$/i],
        ["rotation_deg", /(Motion|Movimento)/i, /^(Rotation|Rota[çc][ãa]o)$/i],
        ["opacity_pct", /(Opacity|Opacidade)/i, /^(Opacity|Opacidade)$/i],
      ];
      for (const [key, comp, param] of fields) {
        const r = await num(comp, param);
        if (r && Number.isFinite(Number(r.v))) out[key] = Number(r.v);
        if (r && (await isAnimated(r.p))) animated.push(key);
      }
      const pos = await num(/(Motion|Movimento)/i, /^(Position|Posi[çc][ãa]o)$/i);
      const pt = Array.isArray(pos?.v) ? { x: pos!.v[0], y: pos!.v[1] } : pos?.v;
      if (pt && Number.isFinite(Number(pt.x)) && Number.isFinite(Number(pt.y))) {
        out.position_x = Number(pt.x);
        out.position_y = Number(pt.y);
      }
      if (pos && (await isAnimated(pos.p))) animated.push("position");
    } else {
      const vol = await num(/(Volume|AUVolume)/i, /^(Level|N[ií]vel|Volume)$/i);
      if (vol) {
        if (await isAnimated(vol.p)) {
          const st = item.getStartTime ? await item.getStartTime() : item.start;
          const inp = item.getInPoint ? await item.getInPoint() : null;
          const speed = item.getSpeed ? Number(await item.getSpeed()) || 1 : 1;
          const kfs = [];
          for (const t of Array.from((await vol.p.getKeyframeListAsTickTimes()) || []) as any[]) {
            const level = Number(unwrapValue(await vol.p.getKeyframePtr(t)));
            const at = Number(st?.seconds ?? 0) + (Number(t.seconds) - Number(inp?.seconds ?? 0)) / speed;
            if (Number.isFinite(level)) kfs.push({ time_s: Math.round(at * 10000) / 10000, db: Math.round(premiereLevelToDb(level) * 100) / 100 });
          }
          out.volume_keyframes = kfs;
        } else if (Number.isFinite(Number(vol.v))) {
          out.gain_db = Math.round(premiereLevelToDb(Number(vol.v)) * 100) / 100;
        }
      }
    }
    const extra: string[] = [];
    for (const comp of await this.getComponents(item)) {
      const names = await this.componentNamesOf(comp);
      if (names.length > 0 && !names.some((n) => FIXED_EFFECTS.test(n.trim()) || /^AE\.ADBE (Motion|Opacity)|AUVolume|TimeRemap/i.test(n))) extra.push(names[0]);
    }
    if (extra.length > 0) out.effects = extra;
    if (animated.length > 0) out.animated = animated;
    return out;
  }

  async readTimeline(opts: { effects?: boolean; nests?: boolean } = {}, nested?: { seq: any; depth: number }): Promise<Record<string, any>> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    const seq = nested?.seq ?? (await project.getActiveSequence());
    if (!seq) throw new Error("Nenhuma sequência ativa no Premiere Pro.");

    const frameSize = seq.getFrameSize ? await seq.getFrameSize() : null;
    const pos = seq.getPlayerPosition ? await seq.getPlayerPosition() : null;
    const vCount = seq.getVideoTrackCount ? Number(await seq.getVideoTrackCount()) : 0;
    const aCount = seq.getAudioTrackCount ? Number(await seq.getAudioTrackCount()) : 0;
    let cCount = 0;
    if (seq.getCaptionTrackCount) {
      try { cCount = Number(await seq.getCaptionTrackCount()) || 0; } catch { cCount = 0; }
    }

    const nests: Record<string, any> = {};
    const clips: Array<Record<string, any>> = [];
    const readTrackKind = async (kind: "video" | "audio", count: number) => {
      for (let tIdx = 0; tIdx < count; tIdx++) {
        let items: any[] = [];
        try {
          items = await this.getTrackItems(seq, kind, tIdx);
        } catch {
          continue;
        }
        for (let cIdx = 0; cIdx < items.length; cIdx++) {
          const it = items[cIdx];
          const st = it.getStartTime ? await it.getStartTime() : it.start;
          const en = it.getEndTime ? await it.getEndTime() : it.end;
          const inp = it.getInPoint ? await it.getInPoint() : null;
          const outp = it.getOutPoint ? await it.getOutPoint() : null;
          const nm = it.getName ? await it.getName() : (it.name || "");
          const disabled = it.isDisabled ? Boolean(await it.isDisabled()) : false;
          const speed = it.getSpeed ? Number(await it.getSpeed()) : 1.0;
          const reversed = it.isSpeedReversed ? Boolean(await it.isSpeedReversed()) : false;
          const adj = it.isAdjustmentLayer ? Boolean(await it.isAdjustmentLayer()) : false;

          let mediaPath: string | null = null;
          let isNested = false;
          let nestGuid: string | null = null;
          if (typeof it.getProjectItem === "function") {
            try {
              const pi = await it.getProjectItem();
              const ci = this.asClipItem(pi);
              if (ci && typeof ci.getMediaFilePath === "function") {
                mediaPath = (await ci.getMediaFilePath()) || null;
              }
              if (ci && typeof ci.isSequence === "function") {
                isNested = Boolean(await ci.isSequence());
              }
              if (isNested && opts.nests && typeof ci.getSequence === "function" && (nested?.depth ?? 0) < 6) {
                const inner = await ci.getSequence();
                if (inner) {
                  nestGuid = String(inner.guid ?? inner.name ?? "");
                  if (!nests[nestGuid]) nests[nestGuid] = await this.readTimeline(opts, { seq: inner, depth: (nested?.depth ?? 0) + 1 });
                }
              }
            } catch {
              /* non-media track item */
            }
          }

          const tlIn = Number(st?.seconds ?? 0);
          const tlOut = Number(en?.seconds ?? tlIn);
          clips.push({
            kind,
            track_index: tIdx + 1, // 1-based matching TimelineIR
            clip_index: cIdx,      // 0-based matching premiere_ops
            name: String(nm || ""),
            path: mediaPath,
            tl_in_s: Math.round(tlIn * 10000) / 10000,
            tl_out_s: Math.round(tlOut * 10000) / 10000,
            src_in_s: Math.round(Number(inp?.seconds ?? 0) * 10000) / 10000,
            src_out_s: Math.round(Number(outp?.seconds ?? Math.max(0, tlOut - tlIn)) * 10000) / 10000,
            duration_s: Math.round(Math.max(0, tlOut - tlIn) * 10000) / 10000,
            enabled: !disabled,
            speed,
            reversed,
            is_adjustment_layer: adj,
            is_nested: isNested,
            ...(nestGuid ? { nest: nestGuid } : {}),
            ...(opts.effects ? await this.readClipEffects(it, kind) : {}),
          });
        }
      }
    };

    await readTrackKind("video", vCount);
    await readTrackKind("audio", aCount);

    // Premiere's track.getTrackItems() can return clips in insertion order rather than chronological order;
    // sort chronologically while preserving each clip's raw 0-based `clip_index` for premiere_ops.
    clips.sort((a, b) => {
      const ka = a.kind === "video" ? 0 : 1;
      const kb = b.kind === "video" ? 0 : 1;
      if (ka !== kb) return ka - kb;
      if (a.track_index !== b.track_index) return a.track_index - b.track_index;
      return a.tl_in_s - b.tl_in_s;
    });

    const markers: Array<Record<string, any>> = [];
    if (ppro.Markers && typeof ppro.Markers.getMarkers === "function") {
      try {
        const ms = await ppro.Markers.getMarkers(seq);
        const list = ms?.getMarkers ? Array.from((await ms.getMarkers()) || []) : [];
        for (const m of list as any[]) {
          const st = m.getStart ? await m.getStart() : m.start;
          const dur = m.getDuration ? await m.getDuration() : m.duration;
          markers.push({
            name: String((m.getName ? await m.getName() : m.name) || ""),
            comment: String((m.getComments ? await m.getComments() : m.comment) || ""),
            start_s: Number(st?.seconds ?? 0),
            duration_s: Number(dur?.seconds ?? 0),
          });
        }
      } catch {
        /* markers optional */
      }
    }

    const fpsInfo = await this.readSequenceFps(seq);

    return {
      project: project.path || null,
      sequence: seq.name || "",
      guid: String(seq.guid ?? ""),
      width: Number(frameSize?.width ?? 1920),
      height: Number(frameSize?.height ?? 1080),
      fps: fpsInfo.fps,
      fps_source: fpsInfo.fps_source,
      timebase: fpsInfo.timebase,
      playhead_s: Number(pos?.seconds ?? 0),
      video_tracks: vCount,
      audio_tracks: aCount,
      caption_tracks: cCount,
      clips,
      markers,
      effects_read: Boolean(opts.effects),
      ...(Object.keys(nests).length > 0 ? { nests } : {}),
    };
  }

  /** Compact fingerprint of clip positions + project sequences, to confirm that an edit really landed. */
  private async timelineSignature(project: any, seq: any): Promise<string | null> {
    try {
      const parts: string[] = (await this.listSequencesFromProject(project, null)).map((s) => s.guid || s.name);
      if (!seq) return parts.join("|");
      for (const kind of ["video", "audio"] as const) {
        const count = Number(kind === "video" ? await seq.getVideoTrackCount() : await seq.getAudioTrackCount());
        for (let i = 0; i < count; i++) {
          const rows: string[] = [];
          for (const it of await this.getTrackItems(seq, kind, i)) {
            const st = it.getStartTime ? await it.getStartTime() : it.start;
            const en = it.getEndTime ? await it.getEndTime() : it.end;
            const inp = it.getInPoint ? await it.getInPoint() : null;
            const nm = it.getName ? await it.getName() : it.name;
            const off = it.isDisabled ? await it.isDisabled() : false;
            rows.push([nm, st?.seconds, en?.seconds, inp?.seconds, off].join(","));
          }
          parts.push(`${kind}${i}:${rows.sort().join(";")}`);
        }
      }
      return parts.join("|");
    } catch {
      return null; // unreadable timeline: no verdict rather than a wrong one
    }
  }

  /** First track (0-based) at or after `from` that holds no clips; the index past the last track makes Premiere create one. */
  private async findEmptyTrack(seq: any, kind: "video" | "audio", from: number): Promise<number> {
    const count = Number(kind === "video" ? await seq.getVideoTrackCount() : await seq.getAudioTrackCount()) || 0;
    for (let i = from; i < count; i++) {
      try {
        if ((await this.getTrackItems(seq, kind, i)).length === 0) return i;
      } catch {
        /* unreadable track: treat as occupied */
      }
    }
    return Math.max(from, count);
  }

  /** Wait for the placed caption to load and make sure it carries the text we asked for. */
  private async checkMogrtText(item: any, text: string, tries: number): Promise<void> {
    let seen: string | undefined;
    for (let attempt = 0; attempt < tries; attempt++) {
      if (attempt > 0) await new Promise((done) => setTimeout(done, 250));
      const param = await this.findComponentParam(item, /./, /^Texto$/);
      const value = await Promise.resolve(param?.getStartValue()).catch(() => null);
      if (typeof value?.getText === "function") seen = value.getText();
      if (seen === text) return;
    }
    throw new Error(seen === undefined ? "a legenda não carregou no Premiere" : `a legenda ficou com outro texto ("${seen}")`);
  }

  /**
   * Empty video track above every clip. insertMogrtFromPath answers "Invalid parameter" for a track that does not exist
   * yet (createOverwriteItemAction creates it), so a tiny transparent still opens the track and is removed right after.
   */
  private async topEmptyVideoTrack(project: any, seq: any, editor: any, spacer?: string): Promise<number> {
    const count = Number(await seq.getVideoTrackCount());
    let top = count;
    while (top > 0 && (await this.getTrackItems(seq, "video", top - 1)).length === 0) top--;
    if (top < count) return top;
    if (!spacer) throw new Error("Todas as trilhas de vídeo têm clipes. Crie uma trilha vazia no topo e tente de novo.");
    const ppro = this.ensurePpro();
    const { item } = await this.ensureImported(project, spacer);
    const at = await ppro.TickTime.createWithSeconds(0);
    this.runTransaction(project, "Cláudio: Criar trilha para legendas", (compound: any) => {
      compound.addAction(editor.createOverwriteItemAction(item, at, top, 0));
    });
    if (Number(await seq.getVideoTrackCount()) <= top) throw new Error("O Premiere não criou a trilha nova para as legendas.");
    for (const it of await this.getTrackItems(seq, "video", top)) {
      this.runTransaction(project, "Cláudio: Limpar trilha das legendas", (compound: any) => {
        const sel = this.createSingleItemSelection(it); // Premiere refuses selections made outside the transaction
        compound.addAction(editor.createRemoveItemsAction(sel, false, ppro.Constants?.MediaType?.VIDEO ?? ppro.Constants?.MediaType?.ANY ?? 0, false));
      });
    }
    return top;
  }

  private async countClipsInSequence(seq: any): Promise<number> {
    let total = 0;
    const vCount = seq.getVideoTrackCount ? Number(await seq.getVideoTrackCount()) : 0;
    const aCount = seq.getAudioTrackCount ? Number(await seq.getAudioTrackCount()) : 0;
    for (let i = 0; i < vCount; i++) {
      try { total += (await this.getTrackItems(seq, "video", i)).length; } catch { /* ignore */ }
    }
    for (let i = 0; i < aCount; i++) {
      try { total += (await this.getTrackItems(seq, "audio", i)).length; } catch { /* ignore */ }
    }
    return total;
  }

  private async clearSequenceClips(project: any, seq: any): Promise<number> {
    const ppro = this.ensurePpro();
    const editor = await ppro.SequenceEditor.getEditor(seq);
    if (!editor?.createRemoveItemsAction) return 0;
    const vCount = seq.getVideoTrackCount ? Number(await seq.getVideoTrackCount()) : 0;
    const aCount = seq.getAudioTrackCount ? Number(await seq.getAudioTrackCount()) : 0;
    const toRemove: Array<{ item: any; mediaType: any }> = [];
    const vMT = ppro.Constants?.MediaType?.VIDEO ?? ppro.Constants?.MediaType?.ANY ?? 0;
    const aMT = ppro.Constants?.MediaType?.AUDIO ?? ppro.Constants?.MediaType?.ANY ?? 0;
    for (let i = 0; i < vCount; i++) {
      try {
        for (const it of await this.getTrackItems(seq, "video", i)) toRemove.push({ item: it, mediaType: vMT });
      } catch { /* ignore */ }
    }
    for (let i = 0; i < aCount; i++) {
      try {
        for (const it of await this.getTrackItems(seq, "audio", i)) toRemove.push({ item: it, mediaType: aMT });
      } catch { /* ignore */ }
    }
    if (toRemove.length === 0) return 0;
    this.runTransaction(project, "Cláudio: Limpar cópia da sequência", (compound: any) => {
      for (const { item, mediaType } of toRemove) {
        const sel = this.createSingleItemSelection(item);
        compound.addAction(editor.createRemoveItemsAction(sel, false, mediaType, false));
      }
    });
    return toRemove.length;
  }

  private async findTrackItemNear(seq: any, kind: "video" | "audio", trackIdx0: number, targetStartS: number): Promise<any | null> {
    try {
      const items = await this.getTrackItems(seq, kind, trackIdx0);
      let best: any = null;
      let bestDiff = 0.12;
      for (const it of items) {
        const st = it.getStartTime ? await it.getStartTime() : it.start;
        const diff = Math.abs(Number(st?.seconds ?? -999) - targetStartS);
        if (diff < bestDiff) {
          bestDiff = diff;
          best = it;
        }
      }
      return best;
    } catch {
      return null;
    }
  }

  /**
   * Build a full edit natively inside Premiere Pro via UXP — ZERO XML import, ZERO duplicate clips!
   * Reuses existing ProjectItems from the editor's bins, places cuts with exact source In/Out,
   * and applies motion, opacity, volume/keyframes, disabled alternates, and markers.
   */
  async buildSequence(plan: {
    name?: string;
    target?: "auto" | "active" | "new" | "clone_clean" | "duplicate";
    clear_existing?: boolean;
    clips: Array<{
      kind: "video" | "audio" | "still";
      path: string;
      track_index: number;
      tl_in_s: number;
      tl_out_s: number;
      src_in_s: number;
      src_out_s: number;
      enabled?: boolean;
      with_audio?: boolean;
      audio_track_index?: number;
      scale_pct?: number;
      rotation_deg?: number;
      position_x?: number;
      position_y?: number;
      opacity_pct?: number;
      gain_db?: number;
      volume_keyframes?: Array<{ time_s: number; db: number }>;
      tl_in_f?: number;
      tl_out_f?: number;
    }>;
    /** Requested sequence format. Omitted = keep whatever the target sequence has. */
    format?: { width: number; height: number; fps_num: number; fps_den: number };
    /** With target "duplicate": switch off the copied video clips (they stay below the new cut). */
    disable_video?: boolean;
    markers?: Array<{ at_s: number; name: string; comment?: string }>;
  }): Promise<Record<string, any>> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");

    const targetMode = plan.target || "auto";
    let seq = await project.getActiveSequence();
    const seqName = String(plan.name || "Cláudio — Montagem");
    const notes: string[] = [];

    // 1. Resolve target sequence (never clobber an existing edit unexpectedly in 'auto' mode)
    const existingCount = seq ? await this.countClipsInSequence(seq) : 0;
    const needsNew =
      !seq ||
      targetMode === "new" ||
      targetMode === "clone_clean" ||
      targetMode === "duplicate" ||
      (targetMode === "auto" && existingCount > 0);

    let freshTarget = false;
    if (needsNew) {
      if (seq && typeof seq.createCloneAction === "function") {
        // Clone active sequence so we inherit exact resolution, FPS, and audio sample rate!
        const beforeGuids = new Set(
          (Array.from((await project.getSequences?.()) || []) as any[]).map((s) => String(s.guid ?? s.name ?? ""))
        );
        this.runTransaction(project, `Cláudio: Duplicar sequência base`, (compound: any) => {
          compound.addAction(seq.createCloneAction());
        });
        let cloned: any = null;
        for (let attempt = 0; attempt < 10 && !cloned; attempt++) {
          if (attempt > 0) await new Promise((r) => setTimeout(r, 100));
          const afterSeqs = Array.from((await project.getSequences?.()) || []) as any[];
          cloned = afterSeqs.find((s) => !beforeGuids.has(String(s.guid ?? s.name ?? ""))) ?? null;
        }
        if (cloned) {
          if (project.setActiveSequence) await project.setActiveSequence(cloned);
          if (project.openSequence) {
            try { await project.openSequence(cloned); } catch { /* optional */ }
          }
          seq = cloned;
          await this.renameSequence(project, seq, seqName);
          if (targetMode === "duplicate") {
            freshTarget = true;
            notes.push(`Sequência duplicada com tudo dentro (${seq.name || seqName})`);
          }
        }
        if (cloned && targetMode !== "duplicate") {
          await this.clearSequenceClips(project, seq);
          const left = await this.countClipsInSequence(seq);
          if (left > 0) throw new Error(`A cópia "${seq.name}" não ficou vazia (${left} clipes restantes). Montagem cancelada; a sequência original não foi alterada.`);
          await this.clearSequenceMarkers(project, seq);
          freshTarget = true;
          notes.push(`Sequência clonada e limpa herdando formato (${seq.name || seqName})`);
        }
      } else if (typeof project.createSequence === "function") {
        const created = await project.createSequence(seqName);
        if (created) {
          seq = created;
          freshTarget = true;
          if (project.setActiveSequence) await project.setActiveSequence(seq);
          if (project.openSequence) {
            try { await project.openSequence(seq); } catch { /* optional */ }
          }
          notes.push(`Sequência nova criada: ${seq.name || seqName}`);
        }
      }
      // Never fall back to the editor's own sequence when a new one was asked for
      if (seq && !freshTarget) {
        throw new Error(`Não consegui criar uma sequência nova; montagem cancelada para não sobrescrever "${seq.name || "a sequência ativa"}".`);
      }
    } else if (plan.clear_existing && existingCount > 0) {
      await this.clearSequenceClips(project, seq);
      notes.push("Clipes anteriores limpos na sequência ativa.");
    }

    if (!seq) throw new Error("Crie ou abra uma sequência no Premiere antes de montar.");

    // Format before any clip goes in: scale and frame grid depend on it
    const format = await this.applySequenceFormat(project, seq, plan.format, freshTarget || (await this.countClipsInSequence(seq)) === 0);
    const tpf = format.ticks_per_frame;
    if (targetMode === "duplicate" && plan.disable_video) await this.disableAllVideo(project, seq);

    const editor = await ppro.SequenceEditor.getEditor(seq);
    if (!editor?.createOverwriteItemAction) {
      throw new Error("SequenceEditor não expõe createOverwriteItemAction().");
    }

    // 2. Index existing ProjectItems across all bins ONCE (zero duplicate clips!)
    const root = await project.getRootItem();
    const itemMap = await this.buildProjectItemMap(root);

    const clips = plan.clips || [];
    const maxVideoIdx = Math.max(
      1,
      ...clips.filter((c) => c.kind !== "audio").map((c) => Number(c.track_index || 1))
    );
    const maxAudioIdx = Math.max(
      2,
      ...clips.map((c) => (c.kind === "audio" ? Number(c.track_index || 1) : Number(c.audio_track_index ?? 0)))
    );
    const scratchVideoTrack0 = await this.findEmptyTrack(seq, "video", maxVideoIdx); // verified-empty scratch track for stripping video from audio-only J/L-cut clips
    const scratchAudioTrack0 = await this.findEmptyTrack(seq, "audio", maxAudioIdx); // verified-empty scratch track for stripping b-roll camera audio

    let placed = 0;
    const failures: string[] = [];
    let reusedCount = 0;
    let importedCount = 0;
    const touchedClipItems = new Set<any>();
    const savedInOut = new Map<string, { clipItem: any; inS: number; outS: number }>();
    const videoMT = ppro.Constants?.MediaType?.VIDEO ?? ppro.Constants?.MediaType?.ANY ?? 0;
    const audioMT = ppro.Constants?.MediaType?.AUDIO ?? ppro.Constants?.MediaType?.ANY ?? 0;
    const anyMT = ppro.Constants?.MediaType?.ANY ?? 0;

    // 3. Place each clip using existing ProjectItem + exact source In/Out
    for (const c of clips) {
      try {
        const { item, reused } = await this.ensureImported(project, c.path, itemMap);
        if (reused) reusedCount++;
        else importedCount++;

        const clipItem = this.asClipItem(item) || item;
        const isAudio = c.kind === "audio";
        const isStill = c.kind === "still";
        const vTrack0 = isAudio ? scratchVideoTrack0 : Math.max(0, Number(c.track_index || 1) - 1);
        const aTrack0 = isAudio
          ? Math.max(0, Number(c.track_index || 1) - 1)
          : c.with_audio
            ? Math.max(0, Number(c.audio_track_index || c.track_index || 1) - 1)
            : scratchAudioTrack0;

        // Everything on the timeline sits on the REAL sequence's frame grid, never on rounded decimals
        const gridTicks = (frame: any, seconds: any) =>
          tpf ? (format.applied && Number.isInteger(frame) ? Number(frame) : Math.round((Number(seconds || 0) * TICKS_PER_SECOND) / tpf)) * tpf : null;
        const tickAt = async (ticks: number | null, seconds: number) =>
          ticks != null && typeof ppro.TickTime.createWithTicks === "function"
            ? await ppro.TickTime.createWithTicks(String(ticks))
            : await ppro.TickTime.createWithSeconds(seconds);
        const inTicks = gridTicks(c.tl_in_f, Math.max(0, Number(c.tl_in_s || 0)));
        const outTicks = gridTicks(c.tl_out_f, Number(c.tl_out_s || 0));
        const wantTlIn = inTicks != null ? inTicks / TICKS_PER_SECOND : Math.max(0, Number(c.tl_in_s || 0));
        const wantTlOut = Math.max(wantTlIn, outTicks != null ? outTicks / TICKS_PER_SECOND : Number(c.tl_out_s || wantTlIn));
        const wantSrcIn = Math.max(0, Number(c.src_in_s || 0));
        const wantSrcOut = Math.max(wantSrcIn, Number(c.src_out_s || wantSrcIn));

        const tlInTick = await tickAt(inTicks, wantTlIn);
        const tlOutTick = await tickAt(outTicks, wantTlOut);
        const hasSrcTrim = !isStill && wantSrcOut > wantSrcIn;
        const srcInTick = hasSrcTrim ? await ppro.TickTime.createWithSeconds(wantSrcIn) : null;
        const srcOutTick = hasSrcTrim ? await ppro.TickTime.createWithSeconds(wantSrcOut) : null;

        // Transaction A (MUST commit BEFORE createOverwriteItemAction!):
        // Premiere's createOverwriteItemAction snapshots ProjectItem In/Out before a same-transaction
        // createSetInOutPointsAction commits, causing untrimmed src=0 overwrites and holes.
        if (hasSrcTrim && srcInTick && srcOutTick) {
          await this.rememberInOut(savedInOut, c.path, clipItem);
          let setViaAction = false;
          if (
            typeof clipItem.createSetInOutPointsAction === "function" ||
            typeof clipItem.createSetInPointAction === "function"
          ) {
            this.runTransaction(project, `Cláudio: Marcar In/Out`, (compound: any) => {
              if (typeof clipItem.createSetInOutPointsAction === "function") {
                try {
                  compound.addAction(clipItem.createSetInOutPointsAction(srcInTick, srcOutTick));
                } catch {
                  compound.addAction(clipItem.createSetInOutPointsAction(srcInTick, srcOutTick, anyMT));
                }
                touchedClipItems.add(clipItem);
                setViaAction = true;
              } else {
                if (typeof clipItem.createSetInPointAction === "function") {
                  compound.addAction(clipItem.createSetInPointAction(srcInTick));
                  touchedClipItems.add(clipItem);
                  setViaAction = true;
                }
                if (typeof clipItem.createSetOutPointAction === "function") {
                  compound.addAction(clipItem.createSetOutPointAction(srcOutTick));
                  touchedClipItems.add(clipItem);
                  setViaAction = true;
                }
              }
            });
          }
          if (!setViaAction) {
            if (typeof clipItem.setInPoint === "function") {
              await clipItem.setInPoint(srcInTick);
              touchedClipItems.add(clipItem);
            }
            if (typeof clipItem.setOutPoint === "function") {
              await clipItem.setOutPoint(srcOutTick);
              touchedClipItems.add(clipItem);
            }
          }
        }

        // Transaction B: Overwrite onto the target timeline position using the freshly committed In/Out
        this.runTransaction(project, `Cláudio: ${seqName}`, (compound: any) => {
          compound.addAction(editor.createOverwriteItemAction(item, tlInTick, vTrack0, aTrack0));
        });

        // Strip unwanted linked stream on scratch tracks:
        // - video-only / b-roll clips strip linked camera audio from scratchAudioTrack0
        // - audio-only clips (e.g. J/L-cut from MP4) strip linked video from scratchVideoTrack0
        if (!isAudio && !isStill && !c.with_audio && editor.createRemoveItemsAction) {
          const strayAudio = await this.findTrackItemNear(seq, "audio", scratchAudioTrack0, wantTlIn);
          if (strayAudio) {
            this.runTransaction(project, `Cláudio: Remover áudio de b-roll`, (compound: any) => {
              const sel = this.createSingleItemSelection(strayAudio);
              compound.addAction(editor.createRemoveItemsAction(sel, false, audioMT, false));
            });
          }
        } else if (isAudio && editor.createRemoveItemsAction) {
          const strayVideo = await this.findTrackItemNear(seq, "video", scratchVideoTrack0, wantTlIn);
          if (strayVideo) {
            this.runTransaction(project, `Cláudio: Remover vídeo de faixa só-áudio`, (compound: any) => {
              const sel = this.createSingleItemSelection(strayVideo);
              compound.addAction(editor.createRemoveItemsAction(sel, false, videoMT, false));
            });
          }
        }

        // Post-placement verification & adjustments on the placed TrackItem
        const placedItem = await this.findTrackItemNear(seq, isAudio ? "audio" : "video", isAudio ? aTrack0 : vTrack0, wantTlIn);
        if (!placedItem) throw new Error("o clipe não apareceu na timeline depois de inserido");
        placed++;
        {
          // Safety net: verify placed clip's source In and timeline End match the plan (guards against
          // Premiere ignoring ProjectItem In/Out on certain audio/media formats or overshooting next clip).
          let needEndTrim = isStill && wantTlOut > wantTlIn;
          if (hasSrcTrim && wantTlOut > wantTlIn) {
            const curEnd = placedItem.getEndTime ? await placedItem.getEndTime() : placedItem.end;
            const curIn = placedItem.getInPoint ? await placedItem.getInPoint() : null;
            const actualEnd = Number(curEnd?.seconds ?? wantTlOut);
            const actualIn = curIn != null ? Number(curIn?.seconds ?? wantSrcIn) : wantSrcIn;

            if (
              Math.abs(actualIn - wantSrcIn) > 0.08 &&
              typeof placedItem.createSetInPointAction === "function" &&
              typeof placedItem.createMoveAction === "function" &&
              typeof placedItem.createSetEndAction === "function"
            ) {
              // Two-step TrackItem slip/trim fallback if ProjectItem In/Out was ignored
              const wantDur = wantTlOut - wantTlIn;
              const curStart = placedItem.getStartTime ? await placedItem.getStartTime() : placedItem.start;
              const curStartS = Number(curStart?.seconds ?? wantTlIn);
              const fallbackEndTick = await ppro.TickTime.createWithSeconds(curStartS + Math.max(wantSrcOut, wantSrcIn + wantDur));
              const fallbackInTick = await ppro.TickTime.createWithSeconds(wantSrcIn);
              this.runTransaction(project, `Cláudio: Ajustar margem de clipe`, (compound: any) => {
                compound.addAction(placedItem.createSetEndAction(fallbackEndTick));
              });
              this.runTransaction(project, `Cláudio: Ajustar ponto In do clipe`, (compound: any) => {
                compound.addAction(placedItem.createSetInPointAction(fallbackInTick));
              });
              const afterInStart = placedItem.getStartTime ? await placedItem.getStartTime() : placedItem.start;
              const deltaS = wantTlIn - Number(afterInStart?.seconds ?? wantTlIn);
              const deltaTick = await ppro.TickTime.createWithSeconds(deltaS);
              const exactOutTick = tlOutTick;
              this.runTransaction(project, `Cláudio: Reposicionar clipe`, (compound: any) => {
                if (Math.abs(deltaS) > 0.005) compound.addAction(placedItem.createMoveAction(deltaTick));
              });
              this.runTransaction(project, `Cláudio: Cravar duração do clipe`, (compound: any) => {
                compound.addAction(placedItem.createSetEndAction(exactOutTick));
              });
              needEndTrim = false;
            } else if (Math.abs(actualEnd - wantTlOut) > 0.001) {
              needEndTrim = true;
            }
          }

          const postParams: Array<{ param: any; value: any }> = [];
          let volParam: any = null;
          let volLevel: number | null = null;
          let volWasTV = false;
          const volKfs: Array<{ tick: any; level: number }> = [];
          const endTrimTick = needEndTrim && wantTlOut > wantTlIn ? tlOutTick : null;

          if (!isAudio) {
            if (c.scale_pct != null && Math.abs(Number(c.scale_pct) - 100) > 0.05) {
              const p = await this.findComponentParam(placedItem, /(Motion|Movimento)/i, /^(Scale|Escala)$/i);
              if (p) postParams.push({ param: p, value: Number(c.scale_pct) });
            }
            if (c.rotation_deg != null && Math.abs(Number(c.rotation_deg)) > 0.05) {
              const p = await this.findComponentParam(placedItem, /(Motion|Movimento)/i, /^(Rotation|Rota[çc][ãa]o)$/i);
              if (p) postParams.push({ param: p, value: Number(c.rotation_deg) });
            }
            if (c.position_x != null || c.position_y != null) {
              const p = await this.findComponentParam(placedItem, /(Motion|Movimento)/i, /^(Position|Posi[çc][ãa]o)$/i);
              if (p) {
                const x = c.position_x != null ? Number(c.position_x) : 0.5;
                const y = c.position_y != null ? Number(c.position_y) : 0.5;
                const pt = typeof ppro.PointF === "function" ? new ppro.PointF(x, y) : { x, y };
                postParams.push({ param: p, value: pt });
              }
            }
            if (c.opacity_pct != null && Math.abs(Number(c.opacity_pct) - 100) > 0.05) {
              const p = await this.findComponentParam(placedItem, /(Opacity|Opacidade)/i, /^(Opacity|Opacidade)$/i);
              if (p) postParams.push({ param: p, value: Number(c.opacity_pct) });
            }
          } else {
            if (Array.isArray(c.volume_keyframes) && c.volume_keyframes.length > 0) {
              volParam = await this.findComponentParam(placedItem, /(Volume|AUVolume)/i, /^(Level|N[ií]vel|Volume)$/i);
              if (volParam) {
                const toMedia = await this.mediaClock(placedItem);
                for (const kf of c.volume_keyframes) {
                  volKfs.push({ tick: await ppro.TickTime.createWithSeconds(toMedia(Number(kf.time_s))), level: dbToPremiereLevel(Number(kf.db)) });
                }
              }
            } else if (c.gain_db != null && Math.abs(Number(c.gain_db)) > 0.05) {
              volParam = await this.findComponentParam(placedItem, /(Volume|AUVolume)/i, /^(Level|N[ií]vel|Volume)$/i);
              if (volParam) {
                volWasTV = volParam.isTimeVarying ? Boolean(await volParam.isTimeVarying()) : false;
                volLevel = dbToPremiereLevel(Number(c.gain_db));
              }
            }
          }

          const needDisable = c.enabled === false && typeof placedItem.createSetDisabledAction === "function";
          if (endTrimTick || needDisable || postParams.length > 0 || volKfs.length > 0 || volLevel !== null) {
            this.runTransaction(project, `Cláudio: Ajustes de clipe`, (compound: any) => {
              if (endTrimTick && typeof placedItem.createSetEndAction === "function") {
                compound.addAction(placedItem.createSetEndAction(endTrimTick));
              }
              if (needDisable) {
                compound.addAction(placedItem.createSetDisabledAction(true));
              }
              for (const { param, value } of postParams) {
                compound.addAction(param.createSetValueAction(param.createKeyframe(value), true));
              }
              if (volParam && volKfs.length > 0) {
                if (volParam.createSetTimeVaryingAction) compound.addAction(volParam.createSetTimeVaryingAction(true));
                for (const { tick, level } of volKfs) {
                  const kf = volParam.createKeyframe(level);
                  if (kf && typeof kf === "object") kf.position = tick;
                  compound.addAction(volParam.createAddKeyframeAction(kf));
                }
              } else if (volParam && volLevel !== null) {
                if (volWasTV && volParam.createSetTimeVaryingAction) compound.addAction(volParam.createSetTimeVaryingAction(false));
                compound.addAction(volParam.createSetValueAction(volParam.createKeyframe(volLevel), true));
              }
            });
          }
        }
      } catch (err: any) {
        failures.push(`${baseNameOf(c.path)} em ${Number(c.tl_in_s || 0).toFixed(2)}s: ${err?.message || err}`);
      }
    }
    if (clips.length > 0 && placed === 0) {
      try {
        this.runTransaction(project, `Cláudio: Limpar In/Out`, (compound: any) => {
          for (const ci of touchedClipItems) {
            if (typeof ci.createClearInOutPointsAction === "function") compound.addAction(ci.createClearInOutPointsAction());
          }
        });
      } catch {
        /* the build error below matters more */
      }
      await this.restoreInOut(project, savedInOut);
      throw new Error(`Nenhum clipe foi montado. ${failures.slice(0, 3).join(" | ")}`);
    }

    // 4. Clear temporary In/Out marks on ProjectItems so bins stay clean + add sequence markers
    const markerTicks: Array<{ m: any; tick: any }> = [];
    for (const m of plan.markers || []) {
      markerTicks.push({ m, tick: await ppro.TickTime.createWithSeconds(Math.max(0, Number(m.at_s || 0))) });
    }
    const seqMarkers =
      markerTicks.length > 0
        ? (ppro.Markers && typeof ppro.Markers.getMarkers === "function"
            ? await ppro.Markers.getMarkers(seq)
            : seq?.markers)
        : null;
    const zeroDurTick =
      markerTicks.length > 0
        ? (ppro.TickTime.TIME_ZERO ?? (await ppro.TickTime.createWithSeconds(0)))
        : null;
    const markerType = ppro.Marker?.MARKER_TYPE_COMMENT ?? "Comment";
    let markersAdded = 0;
    if (touchedClipItems.size > 0 || (markerTicks.length > 0 && seqMarkers?.createAddMarkerAction)) {
      try {
        this.runTransaction(project, `Cláudio: Marcadores e limpeza`, (compound: any) => {
          for (const ci of touchedClipItems) {
            if (typeof ci.createClearInOutPointsAction === "function") {
              compound.addAction(ci.createClearInOutPointsAction());
            }
          }
          if (seqMarkers?.createAddMarkerAction) {
            for (const { m, tick } of markerTicks) {
              compound.addAction(
                seqMarkers.createAddMarkerAction(String(m.name || "Cláudio"), markerType, tick, zeroDurTick, String(m.comment || ""))
              );
              markersAdded++;
            }
          }
        });
      } catch (err: any) {
        markersAdded = 0;
        failures.push(`Marcadores/limpeza de In/Out: ${err?.message || err}`);
      }
    }
    await this.restoreInOut(project, savedInOut);

    // 5. Post-build V1 gap audit so callers know immediately whether the spine is 100% gapless
    const v1Gaps: Array<{ from_s: number; to_s: number; gap_s: number }> = [];
    try {
      const v1Items = await this.getTrackItems(seq, "video", 0);
      const spans: Array<{ s: number; e: number }> = [];
      for (const it of v1Items) {
        const st = it.getStartTime ? await it.getStartTime() : it.start;
        const en = it.getEndTime ? await it.getEndTime() : it.end;
        spans.push({ s: Number(st?.seconds ?? 0), e: Number(en?.seconds ?? 0) });
      }
      spans.sort((a, b) => a.s - b.s);
      let cursor = 0;
      for (const sp of spans) {
        if (sp.s - cursor > 0.05) {
          v1Gaps.push({
            from_s: Math.round(cursor * 1000) / 1000,
            to_s: Math.round(sp.s * 1000) / 1000,
            gap_s: Math.round((sp.s - cursor) * 1000) / 1000,
          });
        }
        if (sp.e > cursor) cursor = sp.e;
      }
    } catch {
      /* optional audit */
    }

    return {
      ok: failures.length === 0,
      mode: "native_uxp",
      sequence: seq.name || seqName,
      guid: String(seq.guid ?? ""),
      placed,
      reused_from_project: reusedCount,
      newly_imported: importedCount,
      markers: markersAdded,
      v1_gaps: v1Gaps,
      format: { width: format.width, height: format.height, fps: format.fps },
      notes,
      ...(failures.length > 0 ? { failures } : {}),
    };
  }

  async handleRpc(method: string, params: Record<string, any>): Promise<any> {
    switch (method) {
      case "getState":
        return this.getState(Boolean(params?.include_sequences ?? false));
      case "listSequences":
        return this.listSequences();
      case "readTimeline":
        return this.readTimeline({ effects: Boolean(params?.effects), nests: Boolean(params?.nests) });
      case "buildSequence":
        return this.buildSequence(params as any);
      case "exportXml":
        return this.exportActiveXml(params.path);
      case "importXml":
        return this.importXml(params.path);
      case "placeOverlay":
        return this.placeOverlay(params.path, Number(params.at_s ?? 0));
      case "addCaptionTrack":
        return this.addCaptionTrack(params.path);
      case "placeMogrts":
        return this.placeMogrts(params.plan || params);
      case "openInSource":
        return this.openInSource(params.path, params.in_s, params.out_s);
      case "executeOps":
        return this.executeOps(String(params.label || "Edição"), params.operations || []);
      default:
        throw new Error(`Método RPC desconhecido no UXP: ${method}`);
    }
  }
}
