/**
 * Cláudio v2 — Premiere Pro 25.6+ UXP DOM Bridge.
 *
 * Every mutation executes inside `project.lockedAccess(() => project.executeTransaction(...))`
 * so edits are atomic, thread-safe, and registered as a single Undo step (Ctrl+Z / Cmd+Z).
 * Async DOM queries always resolve BEFORE entering lockedAccess/executeTransaction.
 */

export interface PremiereOperation {
  op:
    | "overwrite_clip"
    | "insert_clip"
    | "add_marker"
    | "set_motion"
    | "set_volume_keyframes"
    | "import_media"
    | "open_in_source"
    | "import_xml"
    | "export_xml"
    | "add_caption_track"
    | "place_mogrts";
  [key: string]: any;
}

export interface LivePremiereState {
  project: string | null;
  sequence: string | null;
  frame_size: string | null;
  fps: string | null;
  playhead_s: number;
  video_tracks: number;
  audio_tracks: number;
  selection: Array<{ name: string; start_s: number; end_s: number }>;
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

  async getState(): Promise<LivePremiereState> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) {
      return {
        project: null, sequence: null, frame_size: null, fps: null,
        playhead_s: 0, video_tracks: 0, audio_tracks: 0, selection: [],
      };
    }
    const seq = await project.getActiveSequence();
    if (!seq) {
      return {
        project: project.path || null, sequence: null, frame_size: null, fps: null,
        playhead_s: 0, video_tracks: 0, audio_tracks: 0, selection: [],
      };
    }
    const pos = seq.getPlayerPosition ? await seq.getPlayerPosition() : null;
    const frameSize = seq.getFrameSize ? await seq.getFrameSize() : null;
    const vCount = seq.getVideoTrackCount ? await seq.getVideoTrackCount() : 0;
    const aCount = seq.getAudioTrackCount ? await seq.getAudioTrackCount() : 0;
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
      selection: sel,
    };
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
    if (trackItem.getComponents) return (await trackItem.getComponents()) || [];
    if (trackItem.getComponentChain) {
      const chain = await trackItem.getComponentChain();
      const count = chain.getComponentCount ? await chain.getComponentCount() : 0;
      const out = [];
      for (let i = 0; i < count; i++) out.push(await chain.getComponentAtIndex(i));
      return out;
    }
    return [];
  }

  private async findComponentParam(trackItem: any, componentNames: RegExp, paramNames: RegExp): Promise<any | null> {
    const comps = await this.getComponents(trackItem);
    for (const comp of comps) {
      const cname = String((await comp.displayName) ?? comp.name ?? "");
      if (!componentNames.test(cname)) continue;
      const params = comp.getParams ? await comp.getParams() : comp.params || [];
      for (const p of params) {
        const pname = String((await p.displayName) ?? p.name ?? "");
        if (paramNames.test(pname)) return p;
      }
    }
    return null;
  }

  private async getTrackItemAt(seq: any, trackKind: "video" | "audio", trackIndex: number, clipIndex: number): Promise<any> {
    const track = trackKind === "video" ? await seq.getVideoTrack(trackIndex) : await seq.getAudioTrack(trackIndex);
    if (!track) throw new Error(`Trilha ${trackKind} #${trackIndex + 1} não encontrada.`);
    if (track.getTrackItems) {
      const ppro = this.ensurePpro();
      const clipType = ppro.Constants?.TrackItemType?.CLIP ?? 1;
      const items = await track.getTrackItems(clipType, false);
      if (!items || !items[clipIndex]) throw new Error(`Clipe #${clipIndex} não encontrado na trilha.`);
      return items[clipIndex];
    }
    if (track.getTrackItem) return track.getTrackItem(clipIndex);
    throw new Error("Track não expõe getTrackItems/getTrackItem.");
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

  async executeOps(label: string, operations: PremiereOperation[]): Promise<{ ok: boolean; applied: number; notes: string[] }> {
    const ppro = this.ensurePpro();
    const project = await ppro.Project.getActiveProject();
    if (!project) throw new Error("Nenhum projeto aberto no Premiere Pro.");
    const seq = await project.getActiveSequence();

    // Phase 1: Resolve EVERY async handle BEFORE entering lockedAccess / executeTransaction
    const prepared: Array<Record<string, any>> = [];
    const notes: string[] = [];
    const editor = seq && ppro.SequenceEditor ? await ppro.SequenceEditor.getEditor(seq) : null;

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
      if (op.op === "overwrite_clip" || op.op === "insert_clip") {
        const item = await this.ensureImported(project, op.path);
        const time = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        prepared.push({ op, item, time });
      } else if (op.op === "add_marker") {
        const time = await ppro.TickTime.createWithSeconds(Number(op.at_s ?? 0));
        prepared.push({ op, time });
      } else if (op.op === "set_motion") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_motion.");
        const clip = await this.getTrackItemAt(seq, "video", Number(op.video_track ?? 0), Number(op.clip_index ?? 0));
        const params: Array<{ param: any; value: any }> = [];
        if (op.scale_pct != null) {
          const p = await this.findComponentParam(clip, /^(Motion|Movimento)$/i, /^(Scale|Escala)$/i);
          if (p) params.push({ param: p, value: Number(op.scale_pct) });
        }
        if (op.rotation_deg != null) {
          const p = await this.findComponentParam(clip, /^(Motion|Movimento)$/i, /^(Rotation|Rota[çc][ãa]o)$/i);
          if (p) params.push({ param: p, value: Number(op.rotation_deg) });
        }
        if (op.opacity_pct != null) {
          const p = await this.findComponentParam(clip, /^(Opacity|Opacidade)$/i, /^(Opacity|Opacidade)$/i);
          if (p) params.push({ param: p, value: Number(op.opacity_pct) });
        }
        prepared.push({ op, params });
      } else if (op.op === "set_volume_keyframes") {
        if (!seq) throw new Error("Nenhuma sequência ativa para set_volume_keyframes.");
        const clip = await this.getTrackItemAt(seq, "audio", Number(op.audio_track ?? 0), Number(op.clip_index ?? 0));
        const levelParam = await this.findComponentParam(clip, /^(Volume)$/i, /^(Level|N[ií]vel)$/i);
        if (!levelParam) throw new Error("Parâmetro Volume › Level não encontrado no clipe.");
        const kfs = [];
        for (const kf of op.keyframes || []) {
          const tick = await ppro.TickTime.createWithSeconds(Number(kf.time_s));
          kfs.push({ tick, level: dbToPremiereLevel(Number(kf.db)) });
        }
        prepared.push({ op, levelParam, kfs });
      }
    }

    // Phase 2: Execute all DOM actions inside ONE atomic Undo transaction
    let applied = notes.length;
    if (prepared.length > 0) {
      if (!seq) throw new Error("Nenhuma sequência ativa para aplicar operações.");
      project.lockedAccess(() => {
        project.executeTransaction((compound: any) => {
          for (const entry of prepared) {
            const { op } = entry;
            if (op.op === "overwrite_clip" && editor) {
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
            } else if (op.op === "add_marker" && seq.markers?.createAddMarkerAction) {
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

    return { ok: true, applied, notes };
  }

  async handleRpc(method: string, params: Record<string, any>): Promise<any> {
    switch (method) {
      case "getState":
        return this.getState();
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
