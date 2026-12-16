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
