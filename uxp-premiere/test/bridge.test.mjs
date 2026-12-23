import test from "node:test";
import assert from "node:assert/strict";
import esbuild from "esbuild";

const built = await esbuild.build({
  entryPoints: ["src/premiere/bridge.ts"],
  bundle: true,
  write: false,
  format: "esm",
  platform: "node",
});
const modUrl = "data:text/javascript;base64," + Buffer.from(built.outputFiles[0].text).toString("base64");
const { PremiereBridge } = await import(modUrl);

function makeMockPremiere() {
  const actions = [];
  const log = [];
  let locked = false;
  let txLabel = null;
  let exportedXml = null;
  let savedCount = 0;
  let playheadS = 4.5;
  const trackMutes = { video: false, audio: false, caption: false };
  const imported = [];

  class MockPointF {
    constructor(x, y) {
      this.x = x;
      this.y = y;
    }
  }

  const mockItem = { name: "overlay.mov", getMediaFilePath: async () => "/job/overlays/overlay.mov" };
  const rootItem = { getItems: async () => imported };

  const makeParam = (name, startValue = null, timeVarying = false) => ({
    displayName: name,
    isTimeVarying: async () => timeVarying,
    getStartValue: async () => startValue,
    createKeyframe: (val) => ({ value: val }),
    createSetValueAction: (kf) => ({ kind: "set_value", param: name, kf }),
    createSetTimeVaryingAction: (on) => ({ kind: "time_varying", param: name, on }),
    createAddKeyframeAction: (kf) => ({ kind: "add_kf", param: name, kf }),
  });

  const makeComponent = (displayName, matchName, params) => ({
    getDisplayName: async () => displayName,
    getMatchName: async () => matchName,
    getParamCount: () => params.length,
    getParam: (i) => params[i],
  });

  const makeChain = (comps) => ({
    getComponentCount: () => comps.length,
    getComponentAtIndex: (i) => comps[i],
  });

  const makeClip = (kind, startS = 10.0) => ({
    kind,
    getStartTime: async () => ({ seconds: startS }),
    createMoveAction: (offset) => ({ kind: "move", offset }),
    createSetStartAction: (t) => ({ kind: "set_start", t }),
    createSetEndAction: (t) => ({ kind: "set_end", t }),
    createSetInPointAction: (t) => ({ kind: "set_in", t }),
    createSetOutPointAction: (t) => ({ kind: "set_out", t }),
    createSetDisabledAction: (disabled) => ({ kind: "set_disabled", disabled }),
    getComponentChain: async () =>
      kind === "video"
        ? makeChain([
            makeComponent("Motion", "AE.ADBE Motion", [
              makeParam("Scale"),
              makeParam("Rotation"),
              makeParam("Position", { value: { x: 0.5, y: 0.5 } }),
            ]),
            makeComponent("Opacity", "AE.ADBE Opacity", [makeParam("Opacity")]),
          ])
        : makeChain([
            makeComponent("Volume", "AE.ADBE Volume", [makeParam("Bypass"), makeParam("Level", null, true)]),
          ]),
  });

  const mockVideoClip = makeClip("video", 10.0);
  const mockAudioClips = [makeClip("audio", 0.0), makeClip("audio", 5.0)];
  const mockCaptionClip = makeClip("caption", 1.0);

  const makeTrack = (kind, items) => ({
    getTrackItems: async () => items,
    setMute: async (m) => {
      trackMutes[kind] = m;
      return true;
    },
  });

  const seq1 = {
    name: "INC — Estela v2",
    guid: "seq-guid-1",
    timebase: "24000/1001",
    getPlayerPosition: async () => ({ seconds: playheadS }),
    setPlayerPosition: async (t) => {
      playheadS = t.seconds;
      return true;
    },
    getFrameSize: async () => ({ width: 1080, height: 1920 }),
    getVideoTrackCount: async () => 3,
    getAudioTrackCount: async () => 2,
    getCaptionTrackCount: async () => 1,
    getSelection: async () => [],
    getVideoTrack: async () => makeTrack("video", [mockVideoClip]),
    getAudioTrack: async () => makeTrack("audio", mockAudioClips),
    getCaptionTrack: async () => makeTrack("caption", [mockCaptionClip]),
    createCloneAction: () => ({ kind: "clone_sequence", from: "seq-guid-1" }),
    markers: {
      createAddMarkerAction: (name, _type, time, _dur, comment) => ({ kind: "marker", name, time, comment }),
    },
  };
  const seq2 = {
    ...seq1,
    name: "INC — Estela v3",
    guid: "seq-guid-2",
    createCloneAction: () => ({ kind: "clone_sequence", from: "seq-guid-2" }),
  };

  let activeSeq = seq1;
  const project = {
    path: "/job/projeto/INC.prproj",
    getActiveSequence: async () => activeSeq,
    getSequences: async () => [seq1, seq2],
    setActiveSequence: async (s) => {
      activeSeq = s;
      return true;
    },
    openSequence: async (s) => {
      activeSeq = s;
      return true;
    },
    getRootItem: async () => rootItem,
    importFiles: async (paths) => {
      imported.push(mockItem);
      return paths.length > 0;
    },
    save: async () => {
      savedCount++;
      log.push("save");
      return true;
    },
    lockedAccess: (fn) => {
      locked = true;
      try { return fn(); } finally { locked = false; }
    },
    executeTransaction: (fn, label) => {
      assert.equal(locked, true, "executeTransaction MUST run inside project.lockedAccess()");
      txLabel = label;
      log.push("tx");
      fn({ addAction: (a) => actions.push(a) });
    },
  };
  const ppro = {
    Constants: {
      TrackItemType: { CLIP: 1 },
      MediaType: { VIDEO: "VIDEO", AUDIO: "AUDIO", ANY: "ANY" },
    },
    PointF: MockPointF,
    TrackItemSelection: {
      createEmptySelection: (cb) => {
        const items = [];
        cb({
          items,
          addItem: (it) => {
            items.push(it);
            return true;
          },
        });
        return true;
      },
    },
    Project: { getActiveProject: async () => project },
    ProjectConverter: {
      exportAsFinalCutProXML: async (_seq, outPath) => {
        exportedXml = outPath;
        return true;
      },
    },
    TickTime: { createWithSeconds: async (s) => ({ seconds: s }) },
    SequenceEditor: {
      getEditor: async () => ({
        createOverwriteItemAction: (item, time, vTrack, aTrack) => ({ kind: "overwrite", item, time, vTrack, aTrack }),
        createInsertProjectItemAction: (item, time, vTrack, aTrack, limit) => ({ kind: "insert", item, time, vTrack, aTrack, limit }),
        createRemoveItemsAction: (sel, ripple, mediaType, shift) => ({ kind: "remove", count: sel.items.length, ripple, mediaType, shift }),
      }),
    },
  };
  return {
    ppro,
    actions,
    log,
    trackMutes,
    getTxLabel: () => txLabel,
    getExportedXml: () => exportedXml,
    getPlayheadS: () => playheadS,
    getSavedCount: () => savedCount,
    getActiveSeq: () => activeSeq,
    MockPointF,
  };
}

test("getState returns live Premiere sequence metadata and optional sequences list", async () => {
  const { ppro } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);
  const st = await bridge.getState();
  assert.equal(st.sequence, "INC — Estela v2");
  assert.equal(st.frame_size, "1080x1920");
  assert.equal(st.video_tracks, 3);
  assert.equal(st.caption_tracks, 1);
  assert.equal(st.sequences, undefined);

  const stFull = await bridge.handleRpc("getState", { include_sequences: true });
  assert.equal(stFull.sequences.length, 2);
  assert.equal(stFull.sequences[0].active, true);
  assert.equal(stFull.sequences[1].active, false);
});

test("placeOverlay creates a brand-new top video track inside lockedAccess + executeTransaction", async () => {
  const { ppro, actions, getTxLabel } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);
  const res = await bridge.placeOverlay("/job/overlays/overlay.mov", 0);
  assert.equal(res.ok, true);
  assert.equal(res.track, "V4");
  assert.equal(actions.length, 1);
  assert.equal(actions[0].vTrack, 3);
  assert.equal(getTxLabel(), "Cláudio: Colocar overlay");
});

test("executeOps supports set_motion (including PointF position), set_volume_keyframes, and exportActiveXml", async () => {
  const { ppro, actions, getExportedXml, MockPointF } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);

  const exp = await bridge.exportActiveXml("/tmp/seq.xml");
  assert.equal(exp.ok, true);
  assert.equal(getExportedXml(), "/tmp/seq.xml");

  const res = await bridge.handleRpc("executeOps", {
    label: "Ajuste completo",
    operations: [
      { op: "set_motion", video_track: 0, clip_index: 0, scale_pct: 115, rotation_deg: 90, position_y: 0.42, opacity_pct: 80 },
      { op: "set_volume_keyframes", audio_track: 0, clip_index: 0, keyframes: [{ time_s: 0.0, db: -18 }, { time_s: 2.0, db: -6 }] },
      { op: "add_marker", at_s: 2.0, name: "QC", comment: "ok" },
    ],
  });
  assert.equal(res.ok, true);
  // 4 motion params + 1 time_varying + 2 volume kfs + 1 marker = 8 actions in ONE Undo step!
  assert.equal(actions.length, 8);
  const posAction = actions.find((a) => a.param === "Position");
  assert.ok(posAction.kf.value instanceof MockPointF);
  assert.equal(posAction.kf.value.x, 0.5);
  assert.equal(posAction.kf.value.y, 0.42);
});

test("executeOps supports all 6 surgical Premiere ops atomically and saves after transaction", async () => {
  const { ppro, actions, log, trackMutes, getPlayheadS, getSavedCount, getActiveSeq } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);

  const res = await bridge.handleRpc("executeOps", {
    label: "Cirurgia Instagram",
    operations: [
      { op: "list_sequences" },
      { op: "set_active_sequence", name: "INC — Estela v3" },
      { op: "duplicate_sequence" },
      { op: "set_clip_volume", audio_track: 0, clip_index: "all", gain_db: -6 },
      { op: "move_clip", track_kind: "video", track_index: 0, clip_index: 0, new_start_s: 12.5 },
      { op: "trim_clip", track_kind: "video", track_index: 0, clip_index: 0, new_end_s: 18.0, new_in_s: 1.0 },
      { op: "remove_clip", track_kind: "video", track_index: 0, clip_index: 0, ripple: true },
      { op: "set_track_state", track_kind: "caption", track_index: 0, muted: true },
      { op: "set_clip_enabled", track_kind: "caption", track_index: 0, clip_index: 0, enabled: false },
      { op: "set_playhead", at_s: 12.5 },
      { op: "save_project" },
    ],
  });

  assert.equal(res.ok, true);
  assert.equal(res.sequences.length, 2);
  assert.equal(getActiveSeq().guid, "seq-guid-2");
  assert.equal(trackMutes.caption, true);
  assert.equal(getPlayheadS(), 12.5);
  assert.equal(getSavedCount(), 1);
  // Save MUST happen AFTER executeTransaction so mutations are persisted
  assert.deepEqual(log, ["tx", "save"]);

  // Verify specific atomic actions inside the single Undo step
  assert.ok(actions.some((a) => a.kind === "clone_sequence" && a.from === "seq-guid-2"));
  // 2 audio clips had timeVarying=true -> cleared + set_value for each
  const volSets = actions.filter((a) => a.kind === "set_value" && a.param === "Level");
  assert.equal(volSets.length, 2);
  assert.ok(Math.abs(volSets[0].kf.value - Math.pow(10, (-6 - 15) / 20)) < 1e-6);
  const moveAct = actions.find((a) => a.kind === "move");
  assert.equal(moveAct.offset.seconds, 2.5); // 12.5 - 10.0
  assert.ok(actions.some((a) => a.kind === "set_end" && a.t.seconds === 18.0));
  assert.ok(actions.some((a) => a.kind === "set_in" && a.t.seconds === 1.0));
  assert.ok(actions.some((a) => a.kind === "remove" && a.count === 1 && a.ripple === true && a.mediaType === "VIDEO"));
  assert.ok(actions.some((a) => a.kind === "set_disabled" && a.disabled === true));
});

test("buildSequence reuses clips in nested bins with zero imports, trims In/Out, cleans up, and readTimeline reads them back", async () => {
  const { ppro, actions } = makeMockPremiere();
  let importCalls = 0;
  let clearedInOut = 0;
  const placedVideo = [];
  const placedAudio = [];

  const nestedClip = {
    name: "BER_5752.MP4",
    getMediaFilePath: async () => "/job/VIDEOS/01/BER_5752.MP4",
    createSetInOutPointsAction: (i, o) => ({ kind: "set_in_out", in_s: i.seconds, out_s: o.seconds }),
    createClearInOutPointsAction: () => {
      clearedInOut++;
      return { kind: "clear_in_out" };
    },
  };
  const nestedFolder = {
    _isFolder: true,
    name: "VIDEOS",
    getItems: async () => [nestedClip],
  };

  ppro.FolderItem = { cast: (it) => (it && it._isFolder ? it : null) };
  ppro.ClipProjectItem = { cast: (it) => (it && it.getMediaFilePath ? it : null) };

  const project = await ppro.Project.getActiveProject();
  const seq = await project.getActiveSequence();
  project.getRootItem = async () => ({ _isFolder: true, getItems: async () => [nestedFolder] });
  project.importFiles = async () => {
    importCalls++;
    return true;
  };
  seq.getVideoTrack = async () => ({ getTrackItems: async () => placedVideo });
  seq.getAudioTrack = async () => ({ getTrackItems: async () => placedAudio });
  seq.getVideoTrackCount = async () => 1;
  seq.getAudioTrackCount = async () => 1;

  ppro.SequenceEditor.getEditor = async () => ({
    createOverwriteItemAction: (item, time, vTrack, aTrack) => {
      placedVideo.push({
        name: item.name,
        getStartTime: async () => time,
        getEndTime: async () => ({ seconds: time.seconds + 3.0 }),
        getInPoint: async () => ({ seconds: 2.0 }),
        getOutPoint: async () => ({ seconds: 5.0 }),
        getProjectItem: async () => item,
        isDisabled: async () => false,
        createSetDisabledAction: (d) => ({ kind: "set_disabled", d }),
        getComponentChain: async () => ({ getComponentCount: () => 0, getComponentAtIndex: () => null }),
      });
      return { kind: "overwrite", item: item.name, time: time.seconds, vTrack, aTrack };
    },
    createRemoveItemsAction: (sel, ripple, mediaType, shift) => ({ kind: "remove", count: sel.items.length, ripple, mediaType, shift }),
  });

  const bridge = new PremiereBridge(ppro);
  const res = await bridge.handleRpc("buildSequence", {
    name: "ONZE20 — Nativa",
    target: "auto",
    clips: [
      {
        kind: "video",
        path: "/job/VIDEOS/01/BER_5752.MP4",
        track_index: 1,
        tl_in_s: 0.0,
        tl_out_s: 3.0,
        src_in_s: 2.0,
        src_out_s: 5.0,
        with_audio: true,
        audio_track_index: 1,
      },
    ],
    markers: [{ at_s: 0.0, name: "Abertura", comment: "Hero shot" }],
  });

  assert.equal(res.ok, true);
  assert.equal(res.mode, "native_uxp");
  assert.equal(res.placed, 1);
  assert.equal(res.reused_from_project, 1);
  assert.equal(res.newly_imported, 0);
  assert.equal(importCalls, 0);
  assert.equal(clearedInOut, 1);
  assert.ok(actions.some((a) => a.kind === "set_in_out" && a.in_s === 2.0 && a.out_s === 5.0));
  assert.ok(actions.some((a) => a.kind === "overwrite" && a.item === "BER_5752.MP4"));
  assert.ok(actions.some((a) => a.kind === "marker" && a.name === "Abertura"));

  const tl = await bridge.handleRpc("readTimeline", {});
  assert.equal(tl.clips.length, 1);
  assert.equal(tl.clips[0].path, "/job/VIDEOS/01/BER_5752.MP4");
  assert.equal(tl.clips[0].tl_in_s, 0.0);
  assert.equal(tl.clips[0].src_in_s, 2.0);
});

test("buildSequence commits In/Out in a separate transaction BEFORE overwrite and isolates audio-only J-cuts from V1", async () => {
  const { ppro } = makeMockPremiere();
  const txHistory = [];
  const placedByVideoTrack = new Map();
  const placedByAudioTrack = new Map();
  const getList = (map, idx) => {
    if (!map.has(idx)) map.set(idx, []);
    return map.get(idx);
  };

  let curClipIn = 0;
  let curClipOut = 10;
  const clipA = {
    name: "BER_5936.MP4",
    getMediaFilePath: async () => "/job/VIDEOS/BER_5936.MP4",
    createSetInOutPointsAction: (i, o) => ({ kind: "set_in_out", in_s: i.seconds, out_s: o.seconds }),
    createClearInOutPointsAction: () => ({ kind: "clear_in_out" }),
  };

  ppro.FolderItem = { cast: (it) => (it && it._isFolder ? it : null) };
  ppro.ClipProjectItem = { cast: (it) => (it && it.getMediaFilePath ? it : null) };

  const project = await ppro.Project.getActiveProject();
  const seq = await project.getActiveSequence();
  project.getRootItem = async () => ({ _isFolder: true, getItems: async () => [clipA] });
  // Simulate real Premiere behavior: In/Out only takes effect AFTER its transaction commits!
  project.executeTransaction = (fn, label) => {
    const batch = [];
    fn({ addAction: (a) => batch.push(a) });
    txHistory.push({ label, actions: batch });
    for (const act of batch) {
      if (act.kind === "set_in_out") {
        curClipIn = act.in_s;
        curClipOut = act.out_s;
      } else if (act.kind === "clear_in_out") {
        curClipIn = 0;
        curClipOut = 10;
      } else if (act.kind === "remove") {
        for (const rm of act.items) {
          for (const list of [...placedByVideoTrack.values(), ...placedByAudioTrack.values()]) {
            const idx = list.indexOf(rm);
            if (idx >= 0) list.splice(idx, 1);
          }
        }
      }
    }
  };

  seq.getVideoTrackCount = async () => 4;
  seq.getAudioTrackCount = async () => 4;
  seq.getVideoTrack = async (idx) => ({ getTrackItems: async () => getList(placedByVideoTrack, idx) });
  seq.getAudioTrack = async (idx) => ({ getTrackItems: async () => getList(placedByAudioTrack, idx) });

  ppro.SequenceEditor.getEditor = async () => ({
    createOverwriteItemAction: (item, time, vTrack, aTrack) => {
      // Snapshot the ALREADY-COMMITTED In/Out at action-creation time (exactly like real Premiere!)
      const snapIn = curClipIn;
      const snapOut = curClipOut;
      const dur = Math.max(0.1, snapOut - snapIn);
      const makeTI = () => ({
        name: item.name,
        getStartTime: async () => ({ seconds: time.seconds }),
        getEndTime: async () => ({ seconds: time.seconds + dur }),
        getInPoint: async () => ({ seconds: snapIn }),
        getOutPoint: async () => ({ seconds: snapOut }),
        getProjectItem: async () => item,
        isDisabled: async () => false,
        getComponentChain: async () => ({ getComponentCount: () => 0, getComponentAtIndex: () => null }),
      });
      getList(placedByVideoTrack, vTrack).push(makeTI());
      getList(placedByAudioTrack, aTrack).push(makeTI());
      return { kind: "overwrite", vTrack, aTrack, snapIn, snapOut };
    },
    createRemoveItemsAction: (sel, ripple, mediaType, shift) => ({
      kind: "remove",
      items: [...sel.items],
      ripple,
      mediaType,
      shift,
    }),
  });

  const bridge = new PremiereBridge(ppro);
  const res = await bridge.handleRpc("buildSequence", {
    name: "J-Cut Test",
    target: "active",
    clips: [
      {
        kind: "video",
        path: "/job/VIDEOS/BER_5936.MP4",
        track_index: 1,
        tl_in_s: 0.0,
        tl_out_s: 2.0,
        src_in_s: 3.0,
        src_out_s: 5.0,
        with_audio: false,
      },
      {
        kind: "audio",
        path: "/job/VIDEOS/BER_5936.MP4",
        track_index: 1,
        tl_in_s: 1.5,
        tl_out_s: 3.5,
        src_in_s: 2.5,
        src_out_s: 4.5,
      },
    ],
  });

  assert.equal(res.ok, true);
  assert.deepEqual(res.v1_gaps, []);

  // Verify set_in_out and overwrite NEVER share the same transaction!
  const setTxIdx = txHistory.findIndex((t) => t.actions.some((a) => a.kind === "set_in_out" && a.in_s === 3.0));
  const owTxIdx = txHistory.findIndex((t) => t.actions.some((a) => a.kind === "overwrite" && a.vTrack === 0));
  assert.ok(setTxIdx >= 0 && owTxIdx > setTxIdx, "set_in_out MUST commit in an earlier transaction than overwrite");
  assert.equal(txHistory[owTxIdx].actions[0].snapIn, 3.0);
  assert.equal(txHistory[owTxIdx].actions[0].snapOut, 5.0);

  // Verify V1 has ONLY the video clip (standalone audio J-cut used scratch video track and stripped it!)
  assert.equal(getList(placedByVideoTrack, 0).length, 1);
  assert.equal(getList(placedByVideoTrack, 2).length, 0);
  // Verify A1 has the J-cut audio with exact committed src_in=2.5..4.5, and scratch audio track is clean!
  assert.equal(getList(placedByAudioTrack, 0).length, 1);
  assert.equal((await getList(placedByAudioTrack, 0)[0].getInPoint()).seconds, 2.5);
  assert.equal(getList(placedByAudioTrack, 3).length, 0);
});

test("addCaptionTrack reports honest ok=false and track_created=false when Premiere lacks createCaptionTrack", async () => {
  const { ppro } = makeMockPremiere();
  const project = await ppro.Project.getActiveProject();
  const seq = await project.getActiveSequence();
  const srtItem = { name: "legenda.srt", getMediaFilePath: async () => "/job/legendas/legenda.srt" };
  project.getRootItem = async () => ({ getItems: async () => [srtItem] });
  ppro.ClipProjectItem = { cast: (it) => (it && it.getMediaFilePath ? it : null) };

  const bridge = new PremiereBridge(ppro);
  const resNoApi = await bridge.addCaptionTrack("/job/legendas/legenda.srt");
  assert.equal(resNoApi.ok, false);
  assert.equal(resNoApi.imported, true);
  assert.equal(resNoApi.track_created, false);

  seq.createCaptionTrack = async () => true;
  const resWithApi = await bridge.addCaptionTrack("/job/legendas/legenda.srt");
  assert.equal(resWithApi.ok, true);
  assert.equal(resWithApi.imported, true);
  assert.equal(resWithApi.track_created, true);
});

test("readTimeline and getState read 25 fps via UXP getTimebase() or getSettings().getVideoFrameRate() and never silently lie with 24", async () => {
  const { ppro } = makeMockPremiere();
  const project = await ppro.Project.getActiveProject();
  const seq = await project.getActiveSequence();
  delete seq.timebase;

  const bridge = new PremiereBridge(ppro);

  // 1. Missing timebase -> returns fps: null (never silently 24!)
  const tlNull = await bridge.readTimeline();
  assert.equal(tlNull.fps, null);
  assert.equal(tlNull.fps_source, "unknown");

  // 2. UXP async seq.getTimebase() returning Premiere ticks/frame for 25 fps (254016000000 / 25 = 10160640000)
  seq.getTimebase = async () => "10160640000";
  const tl25 = await bridge.readTimeline();
  assert.equal(tl25.fps, 25);
  assert.equal(tl25.fps_source, "seq.getTimebase");
  const st25 = await bridge.getState();
  assert.equal(st25.fps, "25");

  // 3. UXP seq.getSettings().getVideoFrameRate() returning FrameRate object
  delete seq.getTimebase;
  seq.getSettings = async () => ({
    getVideoFrameRate: () => ({ value: 25, ticksPerFrame: 10160640000 }),
  });
  const tlSettings = await bridge.readTimeline();
  assert.equal(tlSettings.fps, 25);
  assert.equal(tlSettings.fps_source, "seq.getSettings");
});

test("getState reads TrackItemSelection via getTrackItems(), add_marker uses ppro.Markers.getMarkers + TickTime duration, and openInSource sets In/Out in transaction", async () => {
  const { ppro, actions } = makeMockPremiere();
  const project = await ppro.Project.getActiveProject();
  const seq = await project.getActiveSequence();

  // 1. TrackItemSelection (Premiere 25.6+ UXP) instead of plain array
  seq.getSelection = async () => ({
    getTrackItems: async () => [
      {
        getName: async () => "BER_001.MP4",
        getStartTime: async () => ({ seconds: 4.0 }),
        getEndTime: async () => ({ seconds: 8.5 }),
      },
    ],
  });

  // 2. Static ppro.Markers.getMarkers(seq) instead of legacy seq.markers
  delete seq.markers;
  ppro.Marker = { MARKER_TYPE_COMMENT: "Comment" };
  ppro.TickTime.TIME_ZERO = { seconds: 0, _isTickTime: true };
  ppro.Markers = {
    getMarkers: async () => ({
      createAddMarkerAction: (name, type, start, dur, comment) => ({
        kind: "uxp_marker",
        name,
        type,
        start,
        dur,
        comment,
      }),
    }),
  };

  // 3. openInSource uses createSetInOutPointsAction inside lockedAccess/executeTransaction
  let openedInSource = null;
  const srcClip = {
    name: "CLIP.MP4",
    getMediaFilePath: async () => "/job/VIDEOS/CLIP.MP4",
    createSetInOutPointsAction: (i, o) => ({ kind: "src_set_in_out", in_s: i.seconds, out_s: o.seconds }),
  };
  project.getRootItem = async () => ({ getItems: async () => [srcClip] });
  ppro.ClipProjectItem = { cast: (it) => (it && it.getMediaFilePath ? it : null) };
  ppro.SourceMonitor = { openProjectItem: async (it) => { openedInSource = it.name; } };

  const bridge = new PremiereBridge(ppro);
  const st = await bridge.getState();
  assert.equal(st.selection.length, 1);
  assert.equal(st.selection[0].name, "BER_001.MP4");
  assert.equal(st.selection[0].start_s, 4.0);
  assert.equal(st.selection[0].end_s, 8.5);

  const mk = await bridge.executeOps("Marcar", [{ op: "add_marker", at_s: 12.0, name: "Drop", comment: "Refrão" }]);
  assert.equal(mk.ok, true);
  const mAct = actions.find((a) => a.kind === "uxp_marker");
  assert.ok(mAct, "add_marker MUST use ppro.Markers.getMarkers(seq)");
  assert.equal(mAct.dur._isTickTime, true, "duration MUST be a TickTime, not raw number 0");

  await bridge.openInSource("/job/VIDEOS/CLIP.MP4", 3.5, 6.0);
  assert.equal(openedInSource, "CLIP.MP4");
  assert.ok(actions.some((a) => a.kind === "src_set_in_out" && a.in_s === 3.5 && a.out_s === 6.0));
});
