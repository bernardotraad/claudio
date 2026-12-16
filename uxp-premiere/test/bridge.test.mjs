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
  let locked = false;
  let txLabel = null;
  let exportedXml = null;
  const imported = [];

  const mockItem = { name: "overlay.mov", getMediaFilePath: async () => "/job/overlays/overlay.mov" };
  const rootItem = { getItems: async () => imported };

  const makeParam = (name) => ({
    displayName: name,
    createKeyframe: (val) => ({ value: val }),
    createSetValueAction: (kf) => ({ kind: "set_value", param: name, kf }),
    createSetTimeVaryingAction: (on) => ({ kind: "time_varying", param: name, on }),
    createAddKeyframeAction: (kf) => ({ kind: "add_kf", param: name, kf }),
  });

  const mockVideoClip = {
    getComponents: async () => [
      { displayName: "Motion", getParams: async () => [makeParam("Scale"), makeParam("Rotation")] },
      { displayName: "Opacity", getParams: async () => [makeParam("Opacity")] },
    ],
  };
  const mockAudioClip = {
    getComponents: async () => [
      { displayName: "Volume", getParams: async () => [makeParam("Level")] },
    ],
  };

  const sequence = {
    name: "INC — Estela v2",
    timebase: "24000/1001",
    getPlayerPosition: async () => ({ seconds: 4.5 }),
    getFrameSize: async () => ({ width: 1080, height: 1920 }),
    getVideoTrackCount: async () => 3,
    getAudioTrackCount: async () => 2,
    getSelection: async () => [],
    getVideoTrack: async () => ({ getTrackItems: async () => [mockVideoClip] }),
    getAudioTrack: async () => ({ getTrackItems: async () => [mockAudioClip] }),
    markers: {
      createAddMarkerAction: (name, _type, time, _dur, comment) => ({ kind: "marker", name, time, comment }),
    },
  };
  const project = {
    path: "/job/projeto/INC.prproj",
    getActiveSequence: async () => sequence,
    getRootItem: async () => rootItem,
    importFiles: async (paths) => {
      imported.push(mockItem);
      return paths.length > 0;
    },
    save: async () => true,
    lockedAccess: (fn) => {
      locked = true;
      try { return fn(); } finally { locked = false; }
    },
    executeTransaction: (fn, label) => {
      assert.equal(locked, true, "executeTransaction MUST run inside project.lockedAccess()");
      txLabel = label;
      fn({ addAction: (a) => actions.push(a) });
    },
  };
  const ppro = {
    Constants: { TrackItemType: { CLIP: 1 } },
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
      }),
    },
  };
  return { ppro, actions, getTxLabel: () => txLabel, getExportedXml: () => exportedXml };
}

test("getState returns live Premiere sequence metadata", async () => {
  const { ppro } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);
  const st = await bridge.getState();
  assert.equal(st.sequence, "INC — Estela v2");
  assert.equal(st.frame_size, "1080x1920");
  assert.equal(st.video_tracks, 3);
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

test("executeOps supports set_motion, set_volume_keyframes, and exportActiveXml", async () => {
  const { ppro, actions, getExportedXml } = makeMockPremiere();
  const bridge = new PremiereBridge(ppro);

  const exp = await bridge.exportActiveXml("/tmp/seq.xml");
  assert.equal(exp.ok, true);
  assert.equal(getExportedXml(), "/tmp/seq.xml");

  const res = await bridge.handleRpc("executeOps", {
    label: "Ajuste completo",
    operations: [
      { op: "set_motion", video_track: 0, clip_index: 0, scale_pct: 115, rotation_deg: 90, opacity_pct: 80 },
      { op: "set_volume_keyframes", audio_track: 0, clip_index: 0, keyframes: [{ time_s: 0.0, db: -18 }, { time_s: 2.0, db: -6 }] },
      { op: "add_marker", at_s: 2.0, name: "QC", comment: "ok" },
    ],
  });
  assert.equal(res.ok, true);
  // 3 motion params + 1 time_varying + 2 volume kfs + 1 marker = 7 actions in ONE Undo step!
  assert.equal(actions.length, 7);
});
