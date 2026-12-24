// Regression tests for v2.2.3: never touch the wrong media/sequence/track, never report a refused edit as done.
import test from "node:test";
import assert from "node:assert/strict";
import esbuild from "esbuild";

const b = await esbuild.build({ entryPoints: ["src/premiere/bridge.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { PremiereBridge } = await import("data:text/javascript;base64," + Buffer.from(b.outputFiles[0].text).toString("base64"));
const T = (s) => ({ seconds: s });

/** Premiere stand-in that really places/removes clips, creating tracks on demand. */
function world({ media = [], clone = true, refuse = false, silent = false, ripple = false, oldText = false, blank = false, v = 3, a = 2 } = {}) {
  const overwrites = [], imports = [];
  let io = [0, 5], inside = false; // real Premiere refuses a selection made outside a transaction
  const ti = (name, st, dur = 5, inS = 0) => ({
    name, getStartTime: async () => T(st), getEndTime: async () => T(st + dur), getInPoint: async () => T(inS),
    getComponentChain: async () => ({ getComponentCount: () => 0, getComponentAtIndex: () => null }),
  });
  const mkSeq = (name, nv, na) => {
    const s = { name, guid: name, V: Array.from({ length: nv }, () => []), A: Array.from({ length: na }, () => []) };
    const get = (k) => async (i) => { if (!s[k][i]) throw new Error("sem trilha"); return { getTrackItems: async () => s[k][i] }; };
    return Object.assign(s, {
      getVideoTrackCount: async () => s.V.length, getAudioTrackCount: async () => s.A.length,
      getVideoTrack: get("V"), getAudioTrack: get("A"), createCloneAction: () => ({ run: () => clone && seqs.push(mkSeq(name + " Copy", nv, na)) }),
    });
  };
  const user = mkSeq("EDICAO", v, a);
  const seqs = [user];
  let active = user;
  const item = (p) => ({
    name: p.split("/").pop(), p, getMediaFilePath: async () => p,
    createSetInOutPointsAction: (i, o) => ({ run: () => { io = [i.seconds, o.seconds]; } }), createClearInOutPointsAction: () => ({ run() {} }),
  });
  const bin = media.map(item);
  const project = {
    path: "/x.prproj", getActiveSequence: async () => active, getSequences: async () => seqs, setActiveSequence: async (s) => { active = s; },
    getRootItem: async () => ({ folder: true, getItems: async () => bin }),
    importFiles: async (ps) => { imports.push(...ps); bin.push(...ps.map(item)); return true; },
    lockedAccess: (f) => f(),
    executeTransaction: (f) => { const q = []; inside = true; try { f({ addAction: (x) => { q.push(x); return true; } }); } finally { inside = false; } if (refuse) return false; if (!silent) q.forEach((x) => x.run()); return true; },
  };
  const ppro = {
    Project: { getActiveProject: async () => project }, TickTime: { createWithSeconds: async (s) => T(s) }, Constants: {},
    FolderItem: { cast: (i) => (i?.folder ? i : null) }, ClipProjectItem: { cast: (i) => (i?.p ? i : null) },
    ...(oldText ? {} : { MogrtText: class {} }),
    TrackItemSelection: { createEmptySelection: (cb) => { const s = { items: [], addItem(i) { if (!inside) return false; s.items.push(i); return true; } }; cb(s); return true; } },
    SequenceEditor: { getEditor: async (s) => ({
      createOverwriteItemAction: (i, t, vi, ai) => ({ run() {
        overwrites.push({ seq: s.name, media: i.p, v: vi, a: ai });
        for (const [k, idx] of [["V", vi], ["A", ai]]) { if (k === "A" && /png$/.test(i.p)) continue; // stills have no audio
          while (s[k].length <= idx) s[k].push([]); s[k][idx] = s[k][idx].filter((x) => x.st !== t.seconds); s[k][idx].push(ti(i.name, t.seconds, io[1] - io[0], io[0])); }
      } }),
      insertMogrtFromPath: (p, t, vi, ai) => {
        if (vi >= s.V.length || ai >= s.A.length) throw new Error("Invalid parameter."); // real Premiere 27 behaviour
        const it = ti(p.split("/").pop(), t.seconds);
        let reads = 0; // the field name shows up first and its text a moment later
        const text = blank ? "" : p.split("/").pop().replace(".mogrt", "");
        const param = { displayName: "Texto", getStartValue: async () => (reads++ < 3 ? null : { getText: () => text }) };
        it.getComponentChain = async () => ({ getComponentCount: () => 1, getComponentAtIndex: () => ({ getDisplayName: async () => "Graphic Parameters", getParamCount: () => 1, getParam: () => param }) });
        if (ripple) s.V[0].forEach((x) => { x.getStartTime = async () => T(99); });
        s.V[vi].push(it); return [it];
      },
      createRemoveItemsAction: (sel) => ({ run() { for (const k of ["V", "A"]) s[k] = s[k].map((l) => l.filter((x) => !sel.items.includes(x))); } }),
    }) },
  };
  return { rpc: (m, p) => new PremiereBridge(ppro).handleRpc(m, p), overwrites, imports, user, seqs, ti };
}
const clip = (path) => ({ kind: "video", path, track_index: 1, tl_in_s: 0, tl_out_s: 2, src_in_s: 1, src_out_s: 3 });

test("same file name from another card is imported, never swapped for the clip already in the bin", async () => {
  const w = world({ media: ["/cartao_A/C0001.MP4"] });
  const r = await w.rpc("buildSequence", { target: "active", clips: [clip("/cartao_B/C0001.MP4"), { ...clip("/cartao_A/C0001.MP4"), tl_in_s: 2, tl_out_s: 4 }] });
  assert.deepEqual(w.overwrites.map((o) => o.media), ["/cartao_B/C0001.MP4", "/cartao_A/C0001.MP4"]);
  assert.deepEqual(w.imports, ["/cartao_B/C0001.MP4"]);
  assert.equal(r.ok, true);
});

test("a new sequence that can't be created cancels the build instead of writing on the user's edit", async () => {
  const w = world({ media: ["/a.mp4"], clone: false });
  w.user.V[0].push(w.ti("corte do usuario", 0));
  for (const target of ["new", "auto", "clone_clean"]) {
    await assert.rejects(w.rpc("buildSequence", { target, clips: [clip("/a.mp4")] }), /não sobrescrever "EDICAO"/);
  }
  assert.equal(w.overwrites.length, 0);
  const ok = world({ media: ["/a.mp4"] });
  ok.user.V[0].push(ok.ti("corte do usuario", 0));
  await ok.rpc("buildSequence", { target: "auto", clips: [clip("/a.mp4")] });
  assert.deepEqual(ok.overwrites.map((o) => o.seq), ["EDICAO Copy"]);
});

test("scratch tracks skip every track that already holds clips", async () => {
  const w = world({ media: ["/a.mp4"], v: 6, a: 6 });
  w.user.A.forEach((l, i) => l.push(w.ti(`audio ${i}`, 0)));
  w.user.V.forEach((l, i) => i && l.push(w.ti(`video ${i}`, 0)));
  await w.rpc("buildSequence", { target: "active", clips: [clip("/a.mp4"), { ...clip("/a.mp4"), kind: "audio", track_index: 1, tl_in_s: 10, tl_out_s: 12 }] });
  assert.deepEqual(w.overwrites.map((o) => [o.v, o.a]), [[0, 6], [6, 0]]);
  for (let i = 1; i < 6; i++) { assert.equal(w.user.A[i][0].name, `audio ${i}`); assert.equal(w.user.V[i][0].name, `video ${i}`); }
  assert.equal(w.user.A[6].length + w.user.V[6].length, 0);
});

test("refused transactions fail loudly in ops and builds", async () => {
  const w = world({ media: ["/a.mp4"], refuse: true });
  await assert.rejects(w.rpc("executeOps", { operations: [{ op: "overwrite_clip", path: "/a.mp4", at_s: 0 }] }), /recusou/);
  await assert.rejects(w.rpc("buildSequence", { target: "active", clips: [clip("/a.mp4")] }), /Nenhum clipe foi montado.*recusou/);
});

test("accepted-but-not-committed edits are flagged after re-reading the timeline", async () => {
  const op = { operations: [{ op: "overwrite_clip", path: "/a.mp4", at_s: 0 }] };
  const bad = await world({ media: ["/a.mp4"], silent: true }).rpc("executeOps", op);
  assert.equal(bad.verified, false);
  assert.match(bad.notes.join(" "), /igual à de antes/);
  assert.equal((await world({ media: ["/a.mp4"] }).rpc("executeOps", op)).verified, true);
});

test("set_motion without a matching parameter and captions without a track are not successes", async () => {
  const w = world({ media: ["/a.srt"] });
  w.user.V[0].push(w.ti("x", 0));
  await assert.rejects(w.rpc("executeOps", { operations: [{ op: "set_motion", scale_pct: 50 }] }), /escala/);
  const r = await w.rpc("executeOps", { operations: [{ op: "add_caption_track", path: "/a.srt" }] });
  assert.equal(r.ok, false);
  assert.equal(r.applied, 0);
  assert.match(r.failed[0], /NÃO foi criada/);
});

const mogrts = { plan: { style: "social", mogrt: "/m.mogrt", spacer: "/nova_trilha.png", blocks: [{ mogrt: "/p/oi.mogrt", start: 1, end: 2, text: "oi", tempos: "0||1" }, { mogrt: "/p/tchau.mogrt", start: 2, end: 3, text: "tchau", tempos: "0||1" }] } };

test("MOGRTs use an empty top track, or open one first when every track has clips", async () => {
  const free = world({ v: 3 });
  free.user.V[1].push(free.ti("clipe", 0));
  const r1 = await free.rpc("placeMogrts", mogrts);
  assert.deepEqual([r1.ok, r1.placed, r1.track, free.imports.length], [true, 2, "V3", 0], r1.note);
  assert.deepEqual(free.user.V[2].map((x) => x.name), ["oi.mogrt", "tchau.mogrt"]);

  const full = world({ v: 1 });
  full.user.V[0].push(full.ti("clipe", 0));
  const r2 = await full.rpc("placeMogrts", mogrts);
  assert.deepEqual([r2.ok, r2.track, full.user.V.length], [true, "V2", 2], r2.note);
  assert.deepEqual(full.user.V[1].map((x) => x.name), ["oi.mogrt", "tchau.mogrt"], "the helper still must not stay in the timeline");
  assert.equal(full.user.V[0].length, 1);
});

test("MOGRTs that push the editor's clips are reported, not called done", async () => {
  const w = world({ v: 2, ripple: true });
  w.user.V[0].push(w.ti("clipe", 0));
  const r = await w.rpc("placeMogrts", mogrts);
  assert.equal(r.ok, false);
  assert.match(r.note, /Ctrl\+Z/);
});

test("MOGRT captions that came out blank are reported; a plan without ready files places nothing", async () => {
  const blank = await world({ blank: true }).rpc("placeMogrts", mogrts);
  assert.equal(blank.ok, false);
  assert.match(blank.note, /0 com o texto conferido.*outro texto/);
  const old = await world({ oldText: true }).rpc("placeMogrts", mogrts);
  assert.equal(old.ok, true);
  assert.match(old.note, /confira na tela/);
  const w = world();
  const r = await w.rpc("placeMogrts", { plan: { ...mogrts.plan, blocks: [{ start: 1, end: 2, text: "oi", tempos: "0||1" }] } });
  assert.deepEqual([r.ok, r.placed, w.user.V.flat().length], [false, 0, 0]);
  assert.match(r.note, /Gere as legendas MOGRT de novo/);
});
