/* Cláudio v2 Motion Kit — self-contained deterministic seek(t) runtime for transparent NLE overlays.
   Compatible with custom motion-designer animations (W, H, AR, SB, ZONES, E, seg, clamp, lerp, spr, fade, T, div)
   plus built-in Captions (social, bold, clean, karaoke, box, minimal, marca), LowerThird, and EndCard. */
(function () {
  const Q = new URLSearchParams(location.search);
  const AR = Q.get("ar") || "9x16";
  const SIZES = { "16x9": [1920, 1080], "9x16": [1080, 1920], "1x1": [1080, 1080], "4x5": [1080, 1350] };
  const SAFE = { "16x9": [80, 110, 90, 110], "9x16": [260, 150, 460, 150], "1x1": [90, 90, 90, 90], "4x5": [110, 90, 120, 90] };

  let W = 1080, H = 1920;
  if (SIZES[AR]) { [W, H] = SIZES[AR]; }
  else if (/^\d+x\d+$/.test(AR)) { [W, H] = AR.split("x").map(Number); }

  const [st, sr, sb_, sl] = SAFE[AR] || SAFE[W > H * 1.05 ? "16x9" : H > W * 1.4 ? "9x16" : H > W * 1.05 ? "4x5" : "1x1"];
  const SB = { x: sl, y: st, w: W - sl - sr, h: H - st - sb_, cx: sl + (W - sl - sr) / 2, cy: st + (H - st - sb_) / 2 };
  const tall = H / W > 1.2;
  const capH = tall ? 200 : 150;
  const headH = Math.round(SB.h * (tall ? 0.24 : 0.28));
  const ZONES = {
    HEAD: { x: SB.x, y: SB.y, w: SB.w, h: headH },
    VIS: { x: SB.x, y: SB.y + headH, w: SB.w, h: SB.h - headH - capH },
    CAP: { x: SB.x, y: SB.y + SB.h - capH, w: SB.w, h: capH },
  };

  const clamp = (v, a = 0, b = 1) => Math.max(a, Math.min(b, v));
  const lerp = (a, b, u) => a + (b - a) * u;
  const seg = (t, a, b) => clamp((t - a) / Math.max(b - a, 1e-6));
  const E = {
    lin: (u) => u,
    o3: (u) => 1 - Math.pow(1 - clamp(u), 3),
    io3: (u) => (u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2),
    arrive: (u) => { u = clamp(u); return u >= 1 ? 1 : 1 - Math.pow(2, -9 * u); },
    settle: (u) => { u = clamp(u); return u * u * (3 - 2 * u); },
    back: (u) => { const c1 = 1.70158, c3 = c1 + 1; return 1 + c3 * Math.pow(clamp(u) - 1, 3) + c1 * Math.pow(clamp(u) - 1, 2); },
    spring: (u) => { u = clamp(u); return 1 - Math.exp(-6.5 * u) * Math.cos(10 * u); },
  };
  const spr = E.spring;
  const travel = (t, a, b) => E.settle(seg(t, a, b));
  const arc = (p, p0, p1, p2) => {
    const u = clamp(p), inv = 1 - u;
    return [
      inv * inv * p0[0] + 2 * inv * u * p1[0] + u * u * p2[0],
      inv * inv * p0[1] + 2 * inv * u * p1[1] + u * u * p2[1],
    ];
  };
  const readingTime = (text) => {
    const words = String(text || "").trim().split(/\s+/).filter(Boolean).length;
    return Math.max(1.2, words / 3.0 + 0.5);
  };

  function T(el, o) {
    const parts = [];
    if (o.x != null || o.y != null) parts.push(`translate3d(${o.x || 0}px, ${o.y || 0}px, 0)`);
    if (o.s != null) parts.push(`scale(${o.s})`);
    if (o.r != null) parts.push(`rotate(${o.r}deg)`);
    if (parts.length) el.style.transform = parts.join(" ");
    if (o.o != null) el.style.opacity = String(clamp(o.o));
  }
  function fade(el, t, a, b, dur = 0.22) {
    const fi = E.o3(seg(t, a, a + dur));
    const fo = 1 - E.o3(seg(t, b - dur, b));
    el.style.opacity = String(clamp(Math.min(fi, fo)));
  }
  function div(parent, cls, css) {
    const el = document.createElement("div");
    if (cls) el.className = cls;
    if (css) el.style.cssText = css;
    if (parent) parent.appendChild(el);
    return el;
  }

  const esc = (s) => String(s).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

  function Captions(stage, words, cues, opts) {
    const o = Object.assign({ style: "social", accent: "#4ea1ff", position: "bottom", look: null }, opts || {});
    const wrap = div(stage, "cl-cap-wrap");
    const yPos = o.position === "top" ? ZONES.HEAD.y + 40 : o.position === "center" ? SB.cy : ZONES.CAP.y + ZONES.CAP.h * 0.52;
    wrap.style.cssText = `position:absolute;left:${SB.x}px;width:${SB.w}px;top:${yPos}px;transform:translateY(-50%);display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;pointer-events:none;`;

    const fsBase = tall ? 58 : 46;
    const styleDefs = {
      social: `font:800 ${fsBase}px/1.12 Montserrat,Inter,system-ui,sans-serif;color:#fff;background:rgba(5,8,23,0.68);padding:14px 26px;border-radius:20px;text-shadow:0 2px 10px rgba(0,0,0,0.45);`,
      bold: `font:900 ${Math.round(fsBase * 1.28)}px/1.05 Montserrat,Inter,system-ui,sans-serif;color:#fff;text-transform:uppercase;-webkit-text-stroke:3px #000;paint-order:stroke fill;text-shadow:0 6px 18px rgba(0,0,0,0.65);`,
      clean: `font:700 ${Math.round(fsBase * 0.95)}px/1.15 Montserrat,Inter,system-ui,sans-serif;color:#fff;text-shadow:0 2px 12px rgba(0,0,0,0.75);`,
      karaoke: `font:800 ${fsBase}px/1.15 Montserrat,Inter,system-ui,sans-serif;color:#fff;-webkit-text-stroke:2px rgba(0,0,0,0.85);paint-order:stroke fill;text-shadow:0 3px 14px rgba(0,0,0,0.65);`,
      box: `font:800 ${fsBase}px/1.12 Montserrat,Inter,system-ui,sans-serif;color:#111;background:${o.accent};padding:12px 24px;border-radius:16px;`,
      minimal: `font:600 ${Math.round(fsBase * 0.72)}px/1.2 Montserrat,Inter,system-ui,sans-serif;color:#fff;background:rgba(0,0,0,0.6);padding:10px 20px;border-radius:8px;`,
    };
    if (o.style === "marca" && o.look) {
      const L = o.look;
      styleDefs.marca = `font:800 ${Math.round((L.size || 56) * (W / 1080))}px/${L.line_height || 1.05} "${L.font || "Montserrat"}",Inter,sans-serif;color:${L.color || "#fff"};background:${L.bg || "#111"};padding:${L.pad_y || 12}px ${L.pad_x || 24}px;border-radius:${L.radius || 16}px;`;
    }

    const lineEl = div(wrap, "cl-cap-line", styleDefs[o.style] || styleDefs.social);
    const nextEl = o.style === "karaoke" ? div(wrap, "cl-cap-next", `margin-top:12px;font:700 ${Math.round(fsBase * 0.72)}px/1.15 Montserrat,Inter,sans-serif;color:rgba(255,255,255,0.48);text-shadow:0 2px 10px rgba(0,0,0,0.6);`) : null;

    return function seekCaptions(t) {
      const idx = cues.findIndex((c) => t >= c.s && t < c.e);
      if (idx < 0) {
        wrap.style.opacity = "0";
        lineEl.innerHTML = "";
        if (nextEl) nextEl.textContent = "";
        return;
      }
      const c = cues[idx];
      wrap.style.opacity = "1";
      const ws = words.slice(c.word_start, c.word_end + 1);
      const entryU = E.o3(seg(t, c.s, c.s + 0.14));
      lineEl.style.transform = `translateY(${lerp(12, 0, entryU)}px) scale(${lerp(0.95, 1, entryU)})`;

      if (ws.length && (o.style === "social" || o.style === "bold" || o.style === "karaoke")) {
        lineEl.innerHTML = ws.map((w) => {
          const active = t >= w.s && t <= w.e + 0.04;
          const sung = t > w.e;
          if (o.style === "karaoke") {
            const fill = sung ? o.accent : active ? o.accent : "#ffffff";
            return `<span style="color:${fill};transition:none">${esc(w.w)}</span>`;
          }
          const col = active ? o.accent : "inherit";
          const sc = active && o.style === "bold" ? "display:inline-block;transform:scale(1.1);" : "";
          return `<span style="color:${col};${sc}">${esc(w.w)}</span>`;
        }).join(" ");
      } else {
        lineEl.textContent = c.text;
      }

      if (nextEl) {
        const nxt = cues[idx + 1];
        nextEl.textContent = nxt && (nxt.s - c.e < 4.0) ? nxt.text : "";
      }
    };
  }

  function LowerThird(stage, opts) {
    const o = Object.assign({ title: "", subtitle: "", preset: "territorios", accent: "#f5efe6", dur: 4.0 }, opts || {});
    const plate = o.preset === "territorios_placa";
    const box = div(
      stage,
      "cl-lt",
      `position:absolute;left:${SB.x}px;bottom:${Math.round(H * 0.12)}px;display:flex;align-items:stretch;gap:16px;` +
        (plate ? "background:rgba(10,12,18,0.78);padding:18px 28px;border-radius:10px;" : "")
    );
    if (plate) div(box, "cl-lt-bar", `width:5px;background:${o.accent};border-radius:3px;`);
    const col = div(box, "cl-lt-col");
    const tEl = div(col, "cl-lt-title", `font:700 ${Math.round(H * 0.04)}px/1.1 Montserrat,Inter,sans-serif;color:${o.accent};text-shadow:0 3px 16px rgba(0,0,0,0.65);`);
    tEl.textContent = o.title;
    const sEl = div(col, "cl-lt-sub", `margin-top:6px;font:500 ${Math.round(H * 0.024)}px/1.15 Montserrat,Inter,sans-serif;color:rgba(245,239,230,0.85);letter-spacing:0.08em;text-transform:uppercase;text-shadow:0 2px 12px rgba(0,0,0,0.65);`);
    sEl.textContent = o.subtitle || "";
    return function seekLT(t) {
      const uIn = E.o3(seg(t, 0.0, 0.45));
      const uOut = 1 - E.o3(seg(t, o.dur - 0.45, o.dur));
      T(box, { x: lerp(-36, 0, uIn), o: Math.min(uIn, uOut) });
    };
  }

  function EndCard(stage, opts) {
    const o = Object.assign({ title: "", subtitle: "", cta: "", accent: "#4ea1ff", dur: 4.0 }, opts || {});
    const box = div(stage, "cl-ec", `position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:${SB.y}px ${SB.x}px;text-align:center;`);
    const h = div(box, "cl-ec-h", `font:800 ${Math.round(W * 0.068)}px/1.08 Montserrat,Inter,sans-serif;color:#fff;text-shadow:0 4px 20px rgba(0,0,0,0.6);`);
    h.textContent = o.title;
    const sub = div(box, "cl-ec-s", `margin-top:18px;font:500 ${Math.round(W * 0.036)}px/1.25 Montserrat,Inter,sans-serif;color:rgba(255,255,255,0.86);`);
    sub.textContent = o.subtitle;
    const cta = o.cta ? div(box, "cl-ec-c", `margin-top:30px;font:700 ${Math.round(W * 0.034)}px/1 Montserrat,Inter,sans-serif;color:#111;background:${o.accent};padding:16px 32px;border-radius:999px;`) : null;
    if (cta) cta.textContent = o.cta;
    return function seekEC(t) {
      const uIn = E.spring(seg(t, 0.0, 0.55));
      const uOut = 1 - E.o3(seg(t, o.dur - 0.4, o.dur));
      T(box, { s: lerp(0.92, 1.0, uIn), o: Math.min(uIn, uOut) });
    };
  }

  function RiseLine(stage, opts) {
    const o = Object.assign({ title: "", subtitle: "", accent: "#4ea1ff", position: "center", dur: 3.0 }, opts || {});
    const lines = String(o.title || "").split("\n").map((s) => s.trim()).filter(Boolean);
    if (o.subtitle) lines.push(String(o.subtitle).trim());
    const yPos = o.position === "top" ? ZONES.HEAD.y + ZONES.HEAD.h * 0.5 : o.position === "bottom" ? ZONES.CAP.y : SB.cy;
    const wrap = div(stage, "cl-rl", `position:absolute;left:${SB.x}px;width:${SB.w}px;top:${yPos}px;transform:translateY(-50%);display:flex;flex-direction:column;align-items:center;gap:14px;text-align:center;pointer-events:none;`);
    const fsMain = Math.round(W * (tall ? 0.072 : 0.048));
    const fsSub = Math.round(fsMain * 0.52);
    const items = lines.map((txt, idx) => {
      const isSub = Boolean(o.subtitle) && idx === lines.length - 1;
      const mask = div(wrap, "cl-rl-mask", "overflow:hidden;padding:4px 8px;");
      const el = div(
        mask,
        "cl-rl-line",
        `font:${isSub ? 500 : 700} ${isSub ? fsSub : fsMain}px/1.12 Montserrat,Inter,system-ui,sans-serif;` +
          `color:${isSub ? "rgba(255,255,255,0.88)" : "#ffffff"};text-shadow:0 4px 22px rgba(0,0,0,0.58);letter-spacing:${isSub ? "0.02em" : "-0.02em"};`
      );
      el.textContent = txt;
      return { el, idx };
    });
    return function seekRL(t) {
      const exitU = E.o3(seg(t, o.dur - 0.35, o.dur));
      items.forEach(({ el, idx }) => {
        const uIn = E.arrive(seg(t, idx * 0.11, idx * 0.11 + 0.52));
        const yIn = lerp(115, 0, uIn);
        const yOut = lerp(0, -110, exitU);
        el.style.transform = `translate3d(0, ${yIn + yOut}%, 0)`;
        el.style.opacity = String(clamp(Math.min(uIn * 1.4, 1 - exitU)));
      });
    };
  }

  function SplitWord(stage, opts) {
    const o = Object.assign({ title: "", subtitle: "", accent: "#4ea1ff", accentWord: "", position: "center", dur: 3.0 }, opts || {});
    const words = String(o.title || "").trim().split(/\s+/).filter(Boolean);
    const want = String(o.accentWord || o.subtitle || "").trim().toLowerCase();
    const yPos = o.position === "top" ? ZONES.HEAD.y + ZONES.HEAD.h * 0.5 : o.position === "bottom" ? ZONES.CAP.y : SB.cy;
    const wrap = div(stage, "cl-sw", `position:absolute;left:${SB.x}px;width:${SB.w}px;top:${yPos}px;transform:translateY(-50%);display:flex;flex-wrap:wrap;justify-content:center;align-items:baseline;gap:14px 22px;text-align:center;pointer-events:none;`);
    const fs = Math.round(W * (tall ? 0.082 : 0.054));
    const spans = words.map((w, idx) => {
      const clean = w.replace(/[.,!?;:]/g, "").toLowerCase();
      const hi = want ? clean === want : idx === words.length - 1;
      const el = div(
        wrap,
        "cl-sw-word",
        `font:800 ${fs}px/1.06 Montserrat,Inter,system-ui,sans-serif;letter-spacing:-0.025em;` +
          `color:${hi ? o.accent : "#ffffff"};text-shadow:0 5px 24px rgba(0,0,0,0.62);`
      );
      el.textContent = w;
      return { el, idx };
    });
    const step = Math.min(0.11, Math.max(0.055, 0.55 / Math.max(words.length, 1)));
    return function seekSW(t) {
      const exitU = E.o3(seg(t, o.dur - 0.32, o.dur));
      spans.forEach(({ el, idx }) => {
        const uIn = E.arrive(seg(t, idx * step, idx * step + 0.38));
        T(el, { y: lerp(42, 0, uIn) + lerp(0, -24, exitU), s: lerp(0.88, 1.0, uIn), o: Math.min(uIn * 1.6, 1 - exitU) });
      });
    };
  }

  function MarkPhrase(stage, opts) {
    const o = Object.assign({ title: "", subtitle: "", accent: "#4ea1ff", position: "center", dur: 3.2 }, opts || {});
    const phrase = String(o.title || "").trim();
    const mark = String(o.subtitle || "").trim();
    const yPos = o.position === "top" ? ZONES.HEAD.y + ZONES.HEAD.h * 0.5 : o.position === "bottom" ? ZONES.CAP.y : SB.cy;
    const fs = Math.round(W * (tall ? 0.064 : 0.044));
    const box = div(stage, "cl-mp", `position:absolute;left:${SB.x}px;width:${SB.w}px;top:${yPos}px;transform:translateY(-50%);text-align:center;font:700 ${fs}px/1.28 Montserrat,Inter,system-ui,sans-serif;color:#ffffff;text-shadow:0 4px 20px rgba(0,0,0,0.62);pointer-events:none;`);
    let hlBg = null;
    if (mark && phrase.toLowerCase().includes(mark.toLowerCase())) {
      const idx = phrase.toLowerCase().indexOf(mark.toLowerCase());
      const pre = phrase.slice(0, idx);
      const hit = phrase.slice(idx, idx + mark.length);
      const post = phrase.slice(idx + mark.length);
      box.appendChild(document.createTextNode(pre));
      const span = document.createElement("span");
      span.style.cssText = "position:relative;display:inline-block;padding:0 12px;";
      hlBg = document.createElement("span");
      hlBg.style.cssText = `position:absolute;left:0;right:0;bottom:4px;top:6px;background:${o.accent};border-radius:8px;transform-origin:left center;transform:scaleX(0);z-index:-1;opacity:0.92;`;
      span.appendChild(hlBg);
      const fg = document.createElement("span");
      fg.style.cssText = "position:relative;color:#0b0c10;text-shadow:none;";
      fg.textContent = hit;
      span.appendChild(fg);
      box.appendChild(span);
      box.appendChild(document.createTextNode(post));
    } else {
      box.textContent = phrase;
    }
    return function seekMP(t) {
      const uIn = E.arrive(seg(t, 0.0, 0.42));
      const uMark = E.arrive(seg(t, 0.32, 0.82));
      const uOut = E.o3(seg(t, o.dur - 0.35, o.dur));
      T(box, { y: lerp(26, 0, uIn) + lerp(0, -18, uOut), o: Math.min(uIn * 1.4, 1 - uOut) });
      if (hlBg) hlBg.style.transform = `scaleX(${uMark.toFixed(4)})`;
    };
  }

  Object.assign(window, {
    Q, AR, W, H, SB, ZONES, E, clamp, lerp, seg, spr, travel, arc, readingTime, T, fade, div,
    Captions, LowerThird, EndCard, RiseLine, SplitWord, MarkPhrase,
  });
})();
