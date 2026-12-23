"""claudio.extras.grammar — guarded pt-BR caption proofreading via local Ollama (zero API credits).

Every suggestion from Ollama passes through `guard(spoken, corrected, keep)` before being offered:
only agreement, regência, crase, punctuation, capitalization of proper nouns, currency/percentage
in digits, and hyphenation ("dia a dia") are accepted; any sneaky rewrite or dropped proper noun
is refused with an explicit reason. Never wakes the remote desktop automatically.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Callable

from claudio.extras import ollama_wol
from claudio.media.store import normalize_pt

SYSTEM = (
    "Você é revisor de legendas de vídeo em português do Brasil. A legenda transcreve a fala de uma pessoa. Corrija SÓ "
    "o que é erro de escrita: concordância (verbal e nominal), regência, crase, pontuação (vírgulas, ponto final, "
    "interrogação), maiúsculas em nomes próprios e marcas, e valores em dinheiro com algarismos (\"setecentos e cinquenta "
    "reais\" → \"R$ 750\", \"cinquenta e cinco mil reais\" → \"R$ 55 mil\") e porcentagem com algarismos (\"cem por cento\" → \"100%\"); "
    "outros números ficam como foram ditos. \"Dia a dia\" sem hífen. Imperativo dirigido ao espectador fica na forma "
    "padrão (\"clica aqui\" → \"clique aqui\", \"fala comigo\" → \"fale comigo\"). NÃO troque palavras por sinônimos, NÃO "
    "reescreva, NÃO resuma, NÃO tire gírias nem marcas de fala (\"pra\", \"a gente\", \"tá\", \"né\" ficam), NÃO acrescente "
    "informação. Se a frase já está certa, devolva igual."
)

NUM = {
    "zero", "um", "uma", "dois", "duas", "tres", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez", "onze",
    "doze", "treze", "quatorze", "catorze", "quinze", "dezesseis", "dezessete", "dezoito", "dezenove", "vinte",
    "trinta", "quarenta", "cinquenta", "sessenta", "setenta", "oitenta", "noventa", "cem", "cento", "duzentos",
    "trezentos", "quatrocentos", "quinhentos", "seiscentos", "setecentos", "oitocentos", "novecentos", "mil",
    "milhao", "milhoes", "reais", "real", "r", "porcento", "por", "e",
}
SMALL = {
    "a", "o", "as", "os", "e", "de", "do", "da", "dos", "das", "que", "se", "em", "no", "na", "pra", "pro",
    "um", "uma", "ao", "com", "por", "mas", "ja", "so",
}

ONE_SCHEMA = {"type": "object", "required": ["legenda"], "properties": {"legenda": {"type": "string"}}}


UNITS = {w: k for k, w in enumerate((
    "zero um dois tres quatro cinco seis sete oito nove dez onze doze treze quatorze quinze dezesseis dezessete dezoito dezenove").split())}
UNITS |= {"uma": 1, "duas": 2, "catorze": 14}
UNITS |= {w: 10 * k for k, w in enumerate("vinte trinta quarenta cinquenta sessenta setenta oitenta noventa".split(), 2)}
UNITS |= {w: 100 * k for k, w in enumerate(
    "cem duzentos trezentos quatrocentos quinhentos seiscentos setecentos oitocentos novecentos".split(), 1)}
UNITS |= {"cento": 100, **{w[:-2] + "as": v for w, v in UNITS.items() if v >= 200}}
SCALES = {"mil": 1e3, "milhao": 1e6, "milhoes": 1e6, "bilhao": 1e9, "bilhoes": 1e9}
MONEY = {"r", "real", "reais", "de"}


def numbers_in(text: str) -> list[float]:
    """Values said or written: 'setecentos e cinquenta' and '750' are both [750]. A lone 'um/uma' is an article."""
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"\bpor\s*cento\b", " % ", s)
    toks = re.findall(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:,\d+)?|[a-z]+|%", s)
    out: list[float] = []
    total = cur = 0.0
    last: float | None = None  # size of the previous number word; None = no number open

    def close() -> None:
        nonlocal total, cur, last
        if last is not None:
            out.append(total + cur)
        total, cur, last = 0.0, 0.0, None

    for i, t in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if t[0].isdigit():
            close()
            cur, last = float(t.replace(".", "").replace(",", ".")), 1.0
        elif t in SCALES:
            total, cur, last = total + (cur if last is not None and cur else 1.0) * SCALES[t], 0.0, SCALES[t]
        elif t in UNITS:
            if last is None and t in ("um", "uma") and nxt not in SCALES and nxt not in ("real", "%"):
                continue
            if last is not None and not (last >= 20 and UNITS[t] < last):
                close()
            cur, last = cur + UNITS[t], float(UNITS[t])
        elif not (t == "e" and last is not None and nxt in UNITS | SCALES):
            close()
    close()
    return out


def _toks(s: str) -> list[str]:
    out: list[str] = []
    for raw in s.split():
        n = normalize_pt(raw)
        if n:
            out.extend(n.split())
    return out


def _numberish(ws: list[str]) -> bool:
    return bool(ws) and all(w in NUM or w.isdigit() or bool(re.fullmatch(r"\d+(mil)?", w)) for w in ws)


def _inflection(p: str, q: str) -> bool:
    n = 0
    while n < min(len(p), len(q)) and p[n] == q[n]:
        n += 1
    return n >= 3 and n >= 0.6 * min(len(p), len(q))


def _keep_terms(keep: tuple[str, ...] | list[str]) -> set[str]:
    out: set[str] = set()
    for t in keep:
        n = normalize_pt(t)
        if n:
            out.add(n.replace(" ", ""))
            out.update(n.split())
    return out


def guard(spoken: str, corrected: str, keep: tuple[str, ...] | list[str] = ()) -> str | None:
    """Return None when `corrected` is a safe proofreading edit of `spoken`, else the refusal reason."""
    a, b = _toks(spoken), _toks(corrected)
    if not b:
        return "legenda vazia"
    names = _keep_terms(keep)
    if numbers_in(spoken) != numbers_in(corrected):
        return "mudou número"
    small_edits = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        x, y = a[i1:i2], b[j1:j2]
        if "".join(x) == "".join(y):
            continue
        # Values were compared above; here only the way of writing them changes
        if set(x + y) - {"um", "uma", "por", "e", "de"} and all(_numberish([w]) or w in MONEY for w in x + y):
            continue
        if op == "replace" and len(x) == len(y) and all(p == q or _inflection(p, q) for p, q in zip(x, y)):
            continue
        if op == "replace" and y and all(w in names for w in y) and len(x) <= len(y) + 1:
            continue
        if all(w in SMALL for w in x + y) and len(x + y) <= 2:
            small_edits += 1
            continue
        return f'mudou palavras: "{" ".join(x)}" → "{" ".join(y)}"'
    if small_edits > 2:
        return "mexeu demais em palavras pequenas"
    caps = [w for w in spoken.split()[1:] if w[:1].isupper()]
    lost = [w for w in caps if normalize_pt(w) and normalize_pt(w) not in b and not (names & (set(b) - set(a)))]
    if lost:
        return f'sumiu nome: {", ".join(lost)}'
    return None


def _finish(spoken: str, new: str) -> str:
    if not new:
        return new
    new = re.sub(r"\bdia\s*-\s*a\s*-\s*dia\b", "dia a dia", new, flags=re.I)
    if spoken[:1].islower() and new[:1].isupper() and new.split()[0].lower() == spoken.split()[0].lower():
        new = new[:1].lower() + new[1:]
    return new


def suggest(
    sentences: list[dict[str, Any]],
    *,
    keep: tuple[str, ...] | list[str] = (),
    progress: Callable[[float, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """Proofread caption sentences one by one with neighbor context via local Ollama (no WoL)."""
    if not ollama_wol.is_alive(timeout=2.0):
        return {
            "fixes": {},
            "refused": {},
            "offline": True,
            "note": "Ollama indisponível no momento (revisão gramatical local não acorda o PC).",
        }
    hint = f'Grafias exatas destes nomes: {", ".join(keep)}.\n' if keep else ""
    note: str | None = None
    fixes: dict[Any, str] = {}
    refused: dict[Any, str] = {}
    for k, s in enumerate(sentences):
        if s.get("remembered_correction") or not s.get("text"):
            continue
        progress(k / max(len(sentences), 1), f"revisando legendas: {k + 1} de {len(sentences)}")
        prev = sentences[k - 1]["text"] if k else ""
        nxt = sentences[k + 1]["text"] if k + 1 < len(sentences) else ""
        prompt = (
            hint
            + (f'(frase anterior, só contexto: "{prev}")\n' if prev else "")
            + (f'(frase seguinte, só contexto: "{nxt}")\n' if nxt else "")
            + f'Revise esta frase: {s["text"]}'
        )
        try:
            ans = ollama_wol.chat_json(prompt, ONE_SCHEMA, system=SYSTEM)
        except Exception as e:  # keep what was already reviewed
            note = f"Ollama caiu na frase {k + 1} de {len(sentences)}: {str(e)[:120]}. O resto ficou sem revisão."
            break
        new = _finish(s["text"], str(ans.get("legenda") or "").strip())
        if not new or new == s["text"]:
            continue
        why = guard(s["text"], new, keep)
        if why:
            refused[s["id"]] = f"{why} (sugeriu: {new})"
        else:
            fixes[s["id"]] = new
    return {"fixes": fixes, "refused": refused, "offline": False, **({"note": note} if note else {})}
