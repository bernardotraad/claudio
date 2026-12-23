"""claudio.dsp.captions — PT-BR phrase-aware subtitle segmentation and frame-accurate timing.

Dynamic programming over word break points: never ends on articles/prepositions/conjunctions,
never splits spoken numbers or currency amounts ("R$ 750"), respects ~17 CPS reading speed,
chains close blocks with a 2-frame gap, and snaps in/out to picture cuts.
"""
from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

_GLUE = {
    3.0: (
        "o a os as um uma uns umas de do da dos das em no na nos nas num numa dum duma por pelo pela pelos pelas "
        "para pra pro pras pros com sem sob sobre até ao aos à às entre contra desde após "
        "e ou mas que se porque pois quando como onde nem me te lhe nos vos não"
    ),
    2.0: (
        "meu minha meus minhas teu tua teus tuas seu sua seus suas nosso nossa nossos nossas "
        "esse essa esses essas este esta estes estas aquele aquela aqueles aquelas eu tu "
        "é são foi era vai vou vamos vão pode posso podem quer quero está estou estão estava tem tenho têm ter "
        "ser estar fazer muito muita muitos muitas mais menos tão"
    ),
    1.0: "você vocês ele ela eles elas nós já ainda só bem também sempre nunca",
}
GLUE: dict[str, float] = {w: p for p, ws in _GLUE.items() for w in ws.split()}
OPENERS = set("que mas porque pois quando onde enquanto então como se ou e nem para pra com sem".split())
NUMBER_WORDS = set((
    "zero um uma dois duas três quatro cinco seis sete oito nove dez onze doze treze catorze quatorze "
    "quinze dezesseis dezessete dezoito dezenove vinte trinta quarenta cinquenta sessenta setenta oitenta "
    "noventa cem cento duzentos duzentas trezentos quatrocentos quinhentos seiscentos setecentos "
    "oitocentos novecentos mil milhão milhões bilhão bilhões reais real centavos vezes "
    "por cento metros m² mês meses anos dias horas"
).split())
_MAGNITUDE = {"mil", "milhão", "milhões", "bilhão", "bilhões"}

SET_WORDS = {"ação", "acao", "valendo", "gravando", "rodando", "corta", "cortou", "claquete"}
COUNTDOWN = {"um", "dois", "três", "tres", "quatro", "cinco", "e"}
EMPHATIC = {"muito", "muita", "bem", "mais", "nunca", "sempre", "não", "sim", "nada", "super", "tão", "é", "isso"}

CPS = 17.0
MIN_DUR = 5 / 6
MAX_DUR = 7.0
HOLD = 0.25
CHAIN = 0.5
GAP_FRAMES = 2
SNAP_FRAMES = 8

STYLE_LIMITS: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "social": ((26, 1), (32, 1)),
    "bold": ((18, 1), (22, 1)),
    "clean": ((30, 1), (40, 1)),
    "box": ((24, 1), (30, 1)),
    "karaoke": ((28, 1), (36, 1)),
    "minimal": ((30, 2), (42, 2)),
    "srt": ((26, 1), (42, 2)),
}


def limits(
    style: str | None = None,
    vertical: bool = True,
    look: dict[str, Any] | None = None,
    max_chars: int | None = None,
    lines: int | None = None,
) -> tuple[int, int]:
    if style == "marca" or look:
        c = int((look or {}).get("max_chars") or 22)
        n = int((look or {}).get("lines") or 1)
    else:
        c, n = STYLE_LIMITS.get(style or "srt", STYLE_LIMITS["srt"])[0 if vertical else 1]
    return max_chars or c, lines or n


def _bare(w: str) -> str:
    return re.sub(r"[^\w$%²]", "", (w or "").lower())


def _is_num(w: str) -> bool:
    b = _bare(w)
    return bool(b) and (any(ch.isdigit() for ch in b) or b in NUMBER_WORDS or b in ("r$", "$"))


def amounts_at_once(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make multi-token amounts ('R$ 750', 'R$ 55 mil') enter/exit together."""
    out = [dict(w) for w in words]
    money = lambda k: out[k]["w"].strip().upper() in ("R$", "$", "US$") or any(ch.isdigit() for ch in out[k]["w"])
    i = 0
    while i < len(out):
        j = i
        while j < len(out) and (money(j) or (j > i and _bare(out[j]["w"]) in _MAGNITUDE)):
            j += 1
            if re.search(r"[,.;:?!…]$", out[j - 1]["w"]):
                break
        if j - i > 1:
            s, e = out[i]["s"], max(w["e"] for w in out[i:j])
            for w in out[i:j]:
                w["s"], w["e"] = s, e
        i = max(j, i + 1)
    return out


def _in_number(W: list[dict[str, Any]], i: int) -> bool:
    a, b = W[i]["w"], W[i + 1]["w"]
    if re.search(r"[,.;:?!]$", a):
        return False
    if a.strip().upper() in ("R$", "$"):
        return True
    if _is_num(a) and (_is_num(b) or _bare(b) in ("%", "por")):
        return True
    if _bare(a) == "e" and i > 0 and _is_num(W[i - 1]["w"]) and _is_num(b):
        return True
    if _bare(b) == "e" and i + 2 < len(W) and _is_num(a) and _is_num(W[i + 2]["w"]):
        return True
    return False


def break_cost(W: list[dict[str, Any]], i: int) -> float:
    a, b = W[i], W[i + 1]
    if _in_number(W, i):
        return 8.0
    c = 0.0
    if re.search(r"[,;:—–-]$", a["w"]):
        c -= 1.5
    elif re.search(r"[.?!…]$", a["w"]):
        c -= 3.0
    else:
        c += GLUE.get(_bare(a["w"]), 0.0)
        if a["w"][:1].isupper() and b["w"][:1].isupper() and i > 0 and not re.search(r"[.?!…]$", W[i - 1]["w"]):
            c += 3.0
    if _bare(b["w"]) in OPENERS:
        c -= 0.6
    gap = b["s"] - a["e"]
    c -= 4.0 * min(max(gap, 0.0), 0.6)
    return c


def _text(W: list[dict[str, Any]], b: int, e: int) -> str:
    return " ".join(w["w"] for w in W[b:e])


def wrap(words: list[dict[str, Any]], max_chars: int) -> str:
    t = " ".join(w["w"] for w in words)
    if len(t) <= max_chars or len(words) < 2:
        return t
    best, bk = None, 1
    for k in range(1, len(words)):
        l1, l2 = _text(words, 0, k), _text(words, k, len(words))
        over = max(0, len(l1) - max_chars) + max(0, len(l2) - max_chars)
        c = over * 10 + break_cost(words, k - 1) + abs(len(l1) - len(l2)) * 0.08 + (0.3 if len(l1) > len(l2) else 0)
        if best is None or c < best:
            best, bk = c, k
    return _text(words, 0, bk) + "\n" + _text(words, bk, len(words))


def _sentences(W: list[dict[str, Any]], pause: float = 1.0) -> list[tuple[int, int]]:
    out, b = [], 0
    for i, w in enumerate(W):
        if i == len(W) - 1 or re.search(r"[.?!…]$", w["w"]) or W[i + 1]["s"] - w["e"] >= pause:
            out.append((b, i + 1))
            b = i + 1
    return out


def group_sentences(words: list[dict[str, Any]], pause: float = 1.0) -> list[dict[str, Any]]:
    """Whole sentences with their times: [{id, s, e, text}]."""
    return [{"id": k, "s": round(words[b]["s"], 3), "e": round(words[e - 1]["e"], 3), "text": _text(words, b, e)}
            for k, (b, e) in enumerate(_sentences(words, pause), 1)]


def blocks(W: list[dict[str, Any]], max_chars: int = 26, lines: int = 1, max_words: int | None = None) -> list[tuple[int, int]]:
    cap = max_chars * lines
    out: list[tuple[int, int]] = []
    for s0, s1 in _sentences(W):
        n = s1 - s0
        whole = len(_text(W, s0, s1))
        best = [0.0] + [float("inf")] * n
        frm = [0] * (n + 1)
        for e in range(1, n + 1):
            for b in range(e - 1, -1, -1):
                L = len(_text(W, s0 + b, s0 + e))
                k = e - b
                last = e == n
                if L > cap * 1.12 + (0.05 * cap if last else 0) and k > 1:
                    break
                if max_words and k > max_words + 3:
                    break
                ws = W[s0 + b : s0 + e]
                c = 1.0
                if max_words and k > max_words:
                    c += (k - max_words) * 0.7
                if L > cap:
                    c += (L - cap) * 0.8
                if L < cap * 0.45 and whole > L:
                    c += (cap * 0.45 - L) * 0.12 + (1.5 if k == 1 else 0)
                if not last:
                    c += break_cost(W, s0 + e - 1)
                inner = max((ws[j + 1]["s"] - ws[j]["e"] for j in range(k - 1)), default=0.0)
                if inner > 0.7:
                    c += (inner - 0.7) * 6.0
                nxt = W[s0 + e]["s"] if s0 + e < len(W) else ws[-1]["e"] + HOLD
                span = min(nxt, ws[-1]["e"] + CHAIN) - ws[0]["s"]
                if L / max(span, 0.3) > CPS + 3:
                    c += (L / max(span, 0.3) - CPS - 3) * 0.4
                if span > MAX_DUR:
                    c += (span - MAX_DUR) * 2.0
                if best[b] + c < best[e]:
                    best[e], frm[e] = best[b] + c, b
        cut, e = [], n
        while e > 0:
            cut.append((s0 + frm[e], s0 + e))
            e = frm[e]
        out.extend(reversed(cut))
    return out


def timed(
    W: list[dict[str, Any]],
    bl: list[tuple[int, int]],
    fps: str | float = 30,
    cuts: tuple[float, ...] | list[float] = (),
    duration: float | None = None,
) -> list[tuple[float, float]]:
    fd = 1.0 / float(Fraction(str(fps or 30)))
    q = lambda t: round(round(t / fd) * fd, 3)
    scuts = sorted(c for c in cuts if c > 0)
    near = lambda t, lo, hi: next((c for c in scuts if t - lo <= c <= t + hi), None)
    ins = []
    for b, _ in bl:
        a = W[b]["s"]
        c = near(a, SNAP_FRAMES * fd, 4 * fd)
        if c is not None and c <= W[b]["e"]:
            a = c
        ins.append(a)
    out = []
    for k, (b, e) in enumerate(bl):
        a, last = ins[k], W[e - 1]["e"]
        chars = len(_text(W, b, e))
        z = max(last + HOLD, a + MIN_DUR, a + min(chars / CPS, MAX_DUR))
        z = min(z, max(a + MAX_DUR, last))
        c = near(z, 12 * fd, 12 * fd)
        if c is not None and c >= last and c - a >= MIN_DUR * 0.8:
            z = c - GAP_FRAMES * fd
        if k + 1 < len(bl):
            nx = ins[k + 1]
            if nx - z < CHAIN:
                z = nx - GAP_FRAMES * fd
            z = min(z, nx - GAP_FRAMES * fd)
        if duration:
            z = min(z, duration)
        out.append((q(a), q(max(z, a + fd))))
    return out


def build_cues(
    W: list[dict[str, Any]],
    max_chars: int = 26,
    lines: int = 1,
    max_words: int | None = None,
    fps: str | float = 30,
    cuts: tuple[float, ...] | list[float] = (),
    duration: float | None = None,
) -> list[dict[str, Any]]:
    if not W:
        return []
    bl = blocks(W, max_chars, lines, max_words)
    tm = timed(W, bl, fps, cuts, duration)
    return [
        {
            "word_start": b,
            "word_end": e - 1,
            "s": a,
            "e": z,
            "text": wrap(W[b:e], max_chars) if lines > 1 else _text(W, b, e),
        }
        for (b, e), (a, z) in zip(bl, tm)
    ]


def utterances(W: list[dict[str, Any]], gap: float = 0.3) -> list[tuple[int, int]]:
    out, b = [], 0
    for i in range(len(W)):
        if i == len(W) - 1 or W[i + 1]["s"] - W[i]["e"] >= gap or re.search(r"[.?!…]$", W[i]["w"]):
            out.append((b, i + 1))
            b = i + 1
    return out


def set_commands(W: list[dict[str, Any]]) -> list[int]:
    out = []
    for b, e in utterances(W):
        bare = [_bare(w["w"]) for w in W[b:e]]
        if any(x in SET_WORDS for x in bare) and all(x in SET_WORDS or x in COUNTDOWN for x in bare):
            out.extend(range(b, e))
    return out


def clean_for_reading(W: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from claudio.dsp.cleanup import is_filler

    drop = set(set_commands(W))
    for i, w in enumerate(W):
        b = _bare(w["w"])
        if not b:
            continue
        prev_e = W[i - 1]["e"] if i else w["s"] - 1.0
        next_s = W[i + 1]["s"] if i + 1 < len(W) else w["e"] + 1.0
        if is_filler(w, prev_e, next_s) or (re.search(r"\w(-|–|—|\.\.\.?|…)$", w["w"]) and i + 1 < len(W)):
            drop.add(i)
            continue
        if i + 1 < len(W) and not re.search(r"[,.;:?!…]$", w["w"]) and W[i + 1]["s"] - w["e"] < 0.6:
            n = _bare(W[i + 1]["w"])
            if n == b and b not in EMPHATIC and not _is_num(w["w"]):
                drop.add(i)
            elif 2 <= len(b) <= 4 and len(n) > len(b) + 2 and n.startswith(b) and b not in GLUE and b not in NUMBER_WORDS:
                drop.add(i)
    out = []
    for i, w in enumerate(W):
        if i in drop:
            continue
        if i - 1 in drop and W[i - 1]["w"][:1].isupper() and not w["w"][:1].isupper() and _bare(W[i - 1]["w"]) not in SET_WORDS:
            w = {**w, "w": w["w"][:1].upper() + w["w"][1:]}
        out.append(w)
    return out


def mark_emphasis(words: list[dict[str, Any]], extra: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Flag caption keywords (prices, numbers, percentages, brand terms) for dynamic pop & SFX."""
    extra_l = {e.lower() for e in extra}
    out = []
    for w in words:
        t = w["w"]
        em = (
            any(ch.isdigit() for ch in t)
            or "%" in t
            or t.strip().upper() in ("R$", "US$", "$")
            or _bare(t) in extra_l
        )
        out.append({**w, "em": em})
    return out
