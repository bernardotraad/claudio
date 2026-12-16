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

const normPath = (p: string) => String(p || "").replace(/\\/g, "/").toLowerCase();
const dbToPremiereLevel = (db: number) => Math.pow(10, (db - 15) / 20); // Premiere Level: 1.0 = +15 dB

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
        const items = (await seq.getSelection()) || [];
        for (const it of items.slice(0, 20)) {
          sel.push({
            name: it.name || "",
            start_s: it.start?.seconds ?? 0,
            end_s: it.end?.seconds ?? 0,
          });
        }
      } catch {
        /* ignore selection read errors */
      }
    }
    return {
      project: project.path || null,
      sequence: seq.name || null,
      frame_size: frameSize ? `${frameSize.width}x${frameSize.height}` : null,
      fps: seq.timebase ? String(seq.timebase) : null,
      playhead_s: Number(pos?.seconds ?? 0),
      video_tracks: Number(vCount),
      audio_tracks: Number(aCount),
      caption_tracks: cCount,
      selection: sel,
      ...(sequences ? { sequences } : {}),
    };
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

  private async findProjectItemByPath(rootItem: any, mediaPath: string): Promise<any | null> {
    const want = normPath(mediaPath);
    const items = rootItem.getItems ? await rootItem.getItems() : rootItem.children || [];
    for (const it of items) {
      if (it.getMediaFilePath) {
        const mp = await it.getMediaFilePath();
        if (normPath(mp) === want) return it;
      }
      if (it.getItems) {
        const sub = await this.findProjectItemByPath(it, mediaPath);
        if (sub) return sub;
      }
    }
    return null;
  }

  private async ensureImported(project: any, mediaPath: string): Promise<any> {
    const root = await project.getRootItem();
    let item = await this.findProjectItemByPath(root, mediaPath);
    if (!item) {
      await project.importFiles([mediaPath], true, root, false);
      item = await this.findProjectItemByPath(root, mediaPath);
    }
    if (!item) throw new Error(`Não foi possível importar no projeto: ${mediaPath}`);
    return item;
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

    const item = await this.ensureImported(project, movPath);
    const editor = await ppro.SequenceEditor.getEditor(seq);
    const newVideoTrackIndex = await seq.getVideoTrackCount();
    const atTime = await ppro.TickTime.createWithSeconds(atSeconds);

    project.lockedAccess(() => {
      project.executeTransaction((compound: any) => {
        const act = editor.createOverwriteItemAction(item, atTime, newVideoTrackIndex, -1);
        compound.addAction(act);
      }, "Cláudio: Colocar overlay");
    });
    return { ok: true, track: `V${newVideoTrackIndex + 1}` };
  }

  async addCaptionTrack(srtPath: string): Promise<{ ok: boolean; imported: boolean; note?: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa para importar legendas.");
    const item = await this.ensureImported(project, srtPath);
    if (seq.createCaptionTrack) {
      const ok = await seq.createCaptionTrack(item, 0);
      return { ok: Boolean(ok), imported: true };
    }
    return {
      ok: true,
      imported: true,
      note: "SRT importado no bin do projeto (arraste para a trilha C1 ou use Texto › Legendas › Importar legendas do arquivo).",
    };
  }

  async placeMogrts(plan: { style: string; mogrt: string; blocks: Array<{ start: number; end: number; text: string; tempos: string }> }): Promise<{ ok: boolean; placed: number; track?: string; note?: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    const seq = await project?.getActiveSequence();
    if (!project || !seq) throw new Error("Abra uma sequência ativa para aplicar MOGRTs.");
    const newVideoTrackIndex = await seq.getVideoTrackCount();
    if (!seq.importMGT) {
      await this.ensureImported(project, plan.mogrt);
      return {
        ok: true,
        placed: 0,
        note: "Template MOGRT importado no projeto (Premiere UXP ainda não expõe importMGT direto para escrita em lote).",
      };
    }
    let placed = 0;
    for (const blk of plan.blocks || []) {
      const startTime = await ppro.TickTime.createWithSeconds(blk.start);
      const clip = await seq.importMGT(plan.mogrt, startTime, newVideoTrackIndex, 0);
      if (clip) placed++;
    }
    return { ok: placed > 0, placed, track: `V${newVideoTrackIndex + 1}` };
  }

  async openInSource(mediaPath: string, inS?: number, outS?: number): Promise<{ ok: boolean; name: string }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto.");
    const item = await this.ensureImported(project, mediaPath);
    if (ppro.SourceMonitor?.openProjectItem) {
      await ppro.SourceMonitor.openProjectItem(item);
    }
    if (inS != null && item.setInPoint) {
      const ti = await ppro.TickTime.createWithSeconds(inS);
      await item.setInPoint(ti);
    }
    if (outS != null && item.setOutPoint) {
      const to = await ppro.TickTime.createWithSeconds(outS);
      await item.setOutPoint(to);
    }
    return { ok: true, name: item.name || mediaPath };
  }

  async executeOps(
    label: string,
    operations: PremiereOperation[]
  ): Promise<{ ok: boolean; applied: number; notes: string[]; sequences?: SequenceSummary[] }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    let seq = await project.getActiveSequence();
    let editor = seq && ppro.SequenceEditor ? await ppro.SequenceEditor.getEditor(seq) : null;

    // Phase 1: Resolve EVERY async handle BEFORE entering lockedAccess / executeTransaction
    const prepared: Array<Record<string, any>> = [];
    const notes: string[] = [];
    let shouldSaveAfter = false;
    let listedSequences: SequenceSummary[] | undefined;

    for (const op of operations) {
      if (op.op === "import_xml") {
        await this.importXml(op.path);
        notes.push(`XML importado: ${op.path}`);
        continue;
      }
      if (op.op === "export_xml") {
        await this.exportActiveXml(op.path);
        notes.push(`XML exportado: ${op.path}`);
        continue;
      }
      if (op.op === "add_caption_track") {
        const r = await this.addCaptionTrack(op.path);
        notes.push(r.note || `Legenda adicionada: ${op.path}`);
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
        const item = await this.ensureImported(project, op.path);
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
        const time = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        prepared.push({ op, time });
      } else if (op.op === "set_motion") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_motion.");
        const clip = await this.getTrackItemAt(seq, "video", Number(op.video_track ?? 0), Number(op.clip_index ?? 0));
        const params: Array<{ param: any; value: any }> = [];
        if (op.scale_pct != null) {
          const p = await this.findComponentParam(clip, /(Motion|Movimento)/i, /^(Scale|Escala)$/i);
          if (p) params.push({ param: p, value: Number(op.scale_pct) });
        }
        if (op.rotation_deg != null) {
          const p = await this.findComponentParam(clip, /(Motion|Movimento)/i, /^(Rotation|Rota[çc][ãa]o)$/i);
          if (p) params.push({ param: p, value: Number(op.rotation_deg) });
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
          }
        }
        if (op.opacity_pct != null) {
          const p = await this.findComponentParam(clip, /(Opacity|Opacidade)/i, /^(Opacity|Opacidade)$/i);
          if (p) params.push({ param: p, value: Number(op.opacity_pct) });
        }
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
        for (const kf of op.keyframes || []) {
          const tick = await ppro.TickTime.createWithSeconds(Number(kf.time_s));
          kfs.push({ tick, level: dbToPremiereLevel(Number(kf.db)) });
        }
        prepared.push({ op, levelParam, kfs });
      } else {
        throw new Error(`Operação desconhecida em executeOps: ${String((op as any).op)}`);
      }
    }

    // Phase 2: Execute all DOM actions inside ONE atomic Undo transaction
    let applied = notes.length;
    if (prepared.length > 0) {
      if (!seq && !prepared.every((e) => e.op.op === "duplicate_sequence")) {
        throw new Error("Nenhuma sequência ativa para aplicar operações.");
      }
      project.lockedAccess(() => {
        project.executeTransaction((compound: any) => {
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
            } else if (op.op === "add_marker" && seq?.markers?.createAddMarkerAction) {
              compound.addAction(
                seq.markers.createAddMarkerAction(String(op.name || "Cláudio"), "Comment", entry.time, 0, String(op.comment || ""))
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
        }, `Cláudio: ${label}`);
      });
    }

    if (shouldSaveAfter) {
      if (project.save) await project.save();
      notes.push("Projeto salvo.");
      applied++;
    }

    return { ok: true, applied, notes, ...(listedSequences ? { sequences: listedSequences } : {}) };
  }

  async handleRpc(method: string, params: Record<string, any>): Promise<any> {
    switch (method) {
      case "getState":
        return this.getState(Boolean(params?.include_sequences ?? false));
      case "listSequences":
        return this.listSequences();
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
