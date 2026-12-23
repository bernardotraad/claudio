import test from "node:test";
import assert from "node:assert/strict";
import esbuild from "esbuild";

const built = await esbuild.build({ entryPoints: ["src/premiere/bridge.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { PremiereBridge } = await import("data:text/javascript;base64," + Buffer.from(built.outputFiles[0].text).toString("base64"));

const TPS = 254016000000;
const tick = (s) => ({ seconds: s, ticks: String(Math.round(s * TPS)) });

/** Stateful Premiere: overwrites land on tracks, settings change the sequence, In/Out live on the bin clip. */
function premiere({ width = 1920, height = 1080, fps = 24, sticky = true } = {}) {
  const state = { width, height, tpf: Math.round(TPS / fps) };
  const tracks = { video: [[], [], []], audio: [[], [], []] };
  const bin = { inS: 2, outS: 5 };
  const run = (a) => a?.();
  const param = (name, value) => {
    const p = {
      displayName: name, value, kfs: [], varying: false,
      isTimeVarying: async () => p.varying,
      getStartValue: async () => ({ value: { value: p.value } }),
      createKeyframe: (v) => ({ value: v }),
      createSetValueAction: (kf) => () => { p.value = kf.value; },
      createSetTimeVaryingAction: (on) => () => { p.varying = on; },
      createAddKeyframeAction: (kf) => () => { p.kfs.push({ at: kf.position.seconds, level: kf.value }); },
      getKeyframeListAsTickTimes: async () => p.kfs.map((k) => tick(k.at)),
      getKeyframePtr: async (t) => ({ value: { value: p.kfs.find((k) => k.at === t.seconds).level } }),
    };
    return p;
  };
  const comp = (name, params) => ({ getDisplayName: async () => name, getMatchName: async () => name, getParamCount: () => params.length, getParam: (i) => params[i] });
  const place = (kind, t, start, dur, inS) => {
    const comps = kind === "video"
      ? [comp("Motion", [param("Scale", 100), param("Rotation", 0), param("Position", { x: 0.5, y: 0.5 })])]
      : [comp("Volume", [param("Level", 10 ** (-15 / 20))])];
    const it = {
      start, end: start + dur, inS, comps, disabled: false,
      getName: async () => "a.mp4", getStartTime: async () => tick(it.start), getEndTime: async () => tick(it.end),
      getInPoint: async () => tick(it.inS), getOutPoint: async () => tick(it.inS + it.end - it.start), getSpeed: async () => 1,
      isDisabled: async () => it.disabled, getProjectItem: async () => clip,
      createSetEndAction: (e) => () => { it.end = Number(e.ticks) / TPS; },
      createSetDisabledAction: (d) => () => { it.disabled = d; },
      getComponentChain: async () => ({
        getComponentCount: () => comps.length, getComponentAtIndex: (i) => comps[i],
        createAppendComponentAction: (c) => () => { comps.push(c); },
      }),
    };
    (tracks[kind][t] ??= []).push(it);
    return it;
  };
  const clip = {
    name: "a.mp4", getMediaFilePath: async () => "/job/a.mp4",
    getInPoint: async () => tick(bin.inS), getOutPoint: async () => tick(bin.outS),
    createSetInOutPointsAction: (a, b) => () => { bin.inS = a.seconds; bin.outS = b.seconds; },
    createClearInOutPointsAction: () => () => { bin.inS = 0; bin.outS = 60; },
  };
  const seq = {
    name: "Seq", guid: "g1",
    getFrameSize: async () => ({ width: state.width, height: state.height }),
    getTimebase: async () => String(state.tpf),
    getPlayerPosition: async () => tick(0),
    getVideoTrackCount: async () => tracks.video.length, getAudioTrackCount: async () => tracks.audio.length,
    getVideoTrack: async (i) => ({ getTrackItems: async () => [...tracks.video[i]] }),
    getAudioTrack: async (i) => ({ getTrackItems: async () => [...tracks.audio[i]] }),
    getSettings: async () => {
      const s = { rect: { width: state.width, height: state.height }, tpf: state.tpf };
      return {
        s, getVideoFrameRect: async () => s.rect, setVideoFrameRect: async (r) => { s.rect = r; return true; },
        getVideoFrameRate: async () => ({ ticksPerFrame: s.tpf }), setVideoFrameRate: (r) => { s.tpf = r.ticksPerFrame; return true; },
      };
    },
    createSetSettingsAction: ({ s }) => () => { if (sticky) Object.assign(state, { width: s.rect.width, height: s.rect.height, tpf: s.tpf }); },
  };
  let locked = false;
  const project = {
    path: "/job/p.prproj", getActiveSequence: async () => seq, getSequences: async () => [seq],
    getRootItem: async () => ({ getItems: async () => [clip] }),
    lockedAccess: (fn) => { locked = true; try { return fn(); } finally { locked = false; } },
    executeTransaction: (fn) => { assert.ok(locked); const q = []; fn({ addAction: (a) => q.push(a) }); q.forEach(run); return true; },
  };
  const ppro = {
    Constants: { TrackItemType: { CLIP: 1 }, MediaType: { VIDEO: "V", AUDIO: "A", ANY: "ANY" } },
    Project: { getActiveProject: async () => project },
    PointF: class { constructor(x, y) { this.x = x; this.y = y; } },
    FrameRate: { createWithValue: (v) => ({ value: v, ticksPerFrame: Math.round(TPS / v) }) },
    TickTime: { createWithSeconds: async (s) => tick(s), createWithTicks: async (t) => ({ seconds: Number(t) / TPS, ticks: t }) },
    TrackItemSelection: { createEmptySelection: (cb) => { cb({ items: [], addItem(i) { this.items.push(i); return true; } }); return true; } },
    AudioFilterFactory: {
      getDisplayNames: async () => ["Reverb", "Fill Left with Right", "Fill Right with Left"],
      createComponentByDisplayName: async (n) => comp(n, []),
    },
    SequenceEditor: {
      getEditor: async () => ({
        createOverwriteItemAction: (_i, t, v, a) => () => {
          const s = Number(t.ticks) / TPS;
          place("video", v, s, bin.outS - bin.inS, bin.inS);
          place("audio", a, s, bin.outS - bin.inS, bin.inS);
        },
        createRemoveItemsAction: (sel) => () => {
          for (const k of ["video", "audio"]) tracks[k] = tracks[k].map((t) => t.filter((i) => !sel.items.includes(i)));
        },
      }),
    },
  };
  return { ppro, state, tracks, bin, place };
}

const FMT = { width: 1080, height: 1920, fps_num: 24000, fps_den: 1001 };
const videoClip = (o = {}) => ({ kind: "video", path: "/job/a.mp4", track_index: 1, tl_in_s: 0, tl_out_s: 1.0427, tl_in_f: 0, tl_out_f: 25, src_in_s: 10, src_out_s: 11.04, ...o });

test("build gives the empty sequence the requested size and FPS and reports the real one", async () => {
  const p = premiere();
  const res = await new PremiereBridge(p.ppro).buildSequence({ target: "active", format: FMT, clips: [videoClip()] });
  assert.equal(res.ok, true, res.failures?.join());
  assert.deepEqual([p.state.width, p.state.height], [1080, 1920]);
  assert.deepEqual([res.format.width, res.format.height], [1080, 1920]);
  // Exact frame boundary, not the 4-decimal seconds
  assert.ok(Math.abs(p.tracks.video[0][0].end - (25 * 1001) / 24000) < 1e-9);
});

test("build stops before placing clips when the format can't be applied", async () => {
  const ignored = premiere({ sticky: false });
  await assert.rejects(new PremiereBridge(ignored.ppro).buildSequence({ target: "active", format: FMT, clips: [videoClip()] }), /cancelada/);
  assert.equal(ignored.tracks.video.flat().length, 0);

  const busy = premiere();
  busy.place("video", 0, 0, 3, 0);
  await assert.rejects(new PremiereBridge(busy.ppro).buildSequence({ target: "active", format: FMT, clips: [videoClip()] }), /target="new"/);
  assert.equal(busy.state.width, 1920);
});

test("build puts back the editor's own In/Out marks on the bin clip", async () => {
  const p = premiere();
  await new PremiereBridge(p.ppro).buildSequence({ target: "active", clips: [videoClip()] });
  assert.deepEqual(p.bin, { inS: 2, outS: 5 });
});

test("volume keyframes go to the clip's media clock and read back on the timeline clock", async () => {
  const p = premiere();
  p.place("audio", 0, 100, 10, 30);
  const bridge = new PremiereBridge(p.ppro);
  await bridge.executeOps("t", [{ op: "set_volume_keyframes", audio_track: 0, clip_index: 0, keyframes: [{ time_s: 103, db: -6 }, { time_s: 105, db: 0 }] }]);
  const level = p.tracks.audio[0][0].comps[0].getParam(0);
  assert.deepEqual(level.kfs.map((k) => k.at), [33, 35]);
  const tl = await bridge.readTimeline({ effects: true });
  assert.equal(tl.effects_read, true);
  assert.deepEqual(tl.clips.find((c) => c.kind === "audio").volume_keyframes, [{ time_s: 103, db: -6 }, { time_s: 105, db: 0 }]);
});

test("fill_channel adds the effect that copies the live side, only once", async () => {
  const p = premiere();
  const it = p.place("audio", 0, 0, 5, 0);
  const bridge = new PremiereBridge(p.ppro);
  const op = { op: "fill_channel", audio_track: 0, clip_index: 0, live_side: "R" };
  await bridge.executeOps("t", [op]);
  await bridge.executeOps("t", [op]).catch(() => {});
  assert.deepEqual(await Promise.all(it.comps.slice(1).map((c) => c.getDisplayName())), ["Fill Left with Right"]);
  const tl = await bridge.readTimeline({ effects: true });
  assert.deepEqual(tl.clips.find((c) => c.kind === "audio").effects, ["Fill Left with Right"]);
});
