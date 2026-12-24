"""claudio.motion.mogrt — editable Premiere Pro Motion Graphics Templates (.mogrt) via After Effects."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

from claudio import config

TPL_VERSION = 2
SAFE = {"16x9": (80, 110, 90, 110), "1x1": (90, 90, 90, 90), "4x5": (110, 90, 120, 90), "9x16": (260, 150, 460, 150)}
SIZES = {"16x9": (1920, 1080), "1x1": (1080, 1080), "4x5": (1080, 1350), "9x16": (1080, 1920)}
GENERIC_FONT = {900: "Montserrat-Black", 800: "Montserrat-ExtraBold", 700: "Montserrat-Bold", 600: "Montserrat-SemiBold"}
BRAND_DEFAULT = {
    "font": "Montserrat-ExtraBold",
    "size": 52,
    "color": "#FFFFFF",
    "bg": "#0B1220",
    "y": 0.74,
    "pad_x": 28,
    "pad_y": 14,
    "radius": 14,
    "line_height": 0.95,
    "pop": {"dur": 0.14, "scale": 0.9, "rise": 12, "opacity": 0.4},
}
AE_SCRIPT_PATH = Path(__file__).parent / "ae" / "captions.jsx"

_PRE = r'''var _r=String(thisComp.layer("TEMPOS").text.sourceText).split("|");
var T=_r[0].split(",").map(function(x){return parseFloat(x);}).filter(function(x){return !isNaN(x);});
var EM=(_r[1]||"").split(",").filter(function(x){return x!=="";}).map(Number);
var D=parseFloat(_r[2]||"")||30;
var WS=String(thisComp.layer("TEXTO").text.sourceText).replace(/\s+/g," ").replace(/^ | $/g,"").split(" ");
function seg(t,a,b){return Math.min(1,Math.max(0,(t-a)/(b-a)));}
function cl(x){return Math.min(1,Math.max(0,x));}
function oB(x){var c=1.70158,c3=c+1;return 1+c3*Math.pow(x-1,3)+c*Math.pow(x-1,2);}
function o3(x){return 1-Math.pow(1-x,3);}
function spr(x){return x>=1?1:1-Math.cos(x*Math.PI*1.25)*Math.exp(-x*4.2);}
function ts(i){return T[i]!==undefined?T[i]:(T.length?T[T.length-1]:0);}
function nvis(t){var n=0;for(var i=0;i<WS.length;i++){if(i===0||t>=ts(i)-0.04)n=i+1;}return n;}
'''


def _expr(body: str) -> str:
    return _PRE + body


def _rgb(hexs: str) -> list[float]:
    h = hexs.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return [round(int(h[i : i + 2], 16) / 255.0, 4) for i in (0, 2, 4)]


def aspect_key(aspect: str) -> str:
    """'16:9', '16x9' or a sequence size such as '3840x2160' -> the template that fits it."""
    a = aspect.replace(":", "x")
    m = re.fullmatch(r"(\d+)x(\d+)", a)
    if a in SIZES or not m or not int(m.group(2)):
        return a if a in SIZES else "9x16"
    ratio = int(m.group(1)) / int(m.group(2))
    return min(SIZES, key=lambda k: abs(SIZES[k][0] / SIZES[k][1] - ratio))


def layout(aspect: str) -> tuple[int, int, dict[str, float], dict[str, dict[str, float]], bool]:
    a = aspect_key(aspect)
    W, H = SIZES[a]
    t, r, b, l = SAFE[a]
    sb = {"x": float(l), "y": float(t), "w": float(W - l - r), "h": float(H - t - b)}
    sb["cx"], sb["cy"] = sb["x"] + sb["w"] / 2, sb["y"] + sb["h"] / 2
    tall = H / W > 1.2
    cap = 190.0 if tall else 150.0
    head = round(sb["h"] * (0.25 if tall else 0.28))
    zones = {
        "HEAD": {"x": sb["x"], "y": sb["y"], "w": sb["w"], "h": float(head)},
        "CAP": {"x": sb["x"], "y": sb["y"] + sb["h"] - cap, "w": sb["w"], "h": cap},
    }
    return W, H, sb, zones, tall


def style_spec(
    style: str,
    aspect: str = "9x16",
    accent: str = "#4ea1ff",
    look: dict[str, Any] | None = None,
    position: str = "bottom",
) -> dict[str, Any]:
    W, H, sb, Z, tall = layout(aspect)
    if style == "marca":
        L = {**BRAND_DEFAULT, **(look or {}), "pop": {**BRAND_DEFAULT["pop"], **((look or {}).get("pop") or {})}}
        k = W / 1080.0
        dyn = bool(L.get("dynamic"))
        return {
            "style": "marca_dinamica" if dyn else "marca",
            "W": W, "H": H, "font": L["font"], "size": L["size"] * k,
            "color": _rgb(L["color"]), "caps": False, "stroke": (L.get("stroke") or 0) * k, "stroke_color": _rgb(L["color"]),
            "x": W / 2, "y": H * L["y"], "maxw": W * 0.92, "mode": "grow" if dyn else "fixed",
            "box": {"color": _rgb(L["bg"]), "alpha": 1, "pad_x": L["pad_x"] * k, "pad_y": L["pad_y"] * k, "radius": L["radius"] * k, "hug": "all"},
            "appear": "brand_dynamic" if dyn else "none", "current": None, "dim": None,
            "entry": "spring" if dyn else "pop", "pop": L["pop"], "exit": "brand" if dyn else "cut",
            "chips": (
                {"bg": _rgb(L.get("emphasis_bg") or "#ffffff"), "text": _rgb(L.get("emphasis_color") or L["bg"]),
                 "pad_x": L["pad_x"] * k * 0.55, "pad_y": L["pad_y"] * k * 0.55, "n": 3}
                if dyn else None
            ),
            "shadow": None, "line_height": L.get("line_height", 0.9),
        }
    acc = _rgb(accent)
    if style == "social":
        fs = 60 if tall else 48
        return {
            "style": "social", "W": W, "H": H, "font": GENERIC_FONT[800], "size": fs, "color": [1, 1, 1], "caps": False,
            "stroke": 0, "x": sb["cx"], "y": Z["CAP"]["y"] + Z["CAP"]["h"] / 2, "maxw": Z["CAP"]["w"], "mode": "fixed",
            "box": {"color": [5 / 255, 8 / 255, 23 / 255], "alpha": 0.62, "pad_x": fs * 0.45, "pad_y": fs * 0.45 * 0.45, "radius": 22, "hug": "visible"},
            "appear": "rise", "current": acc, "dim": None, "entry": "none", "exit": "fade", "chips": None,
            "shadow": {"opacity": 35, "distance": 2, "softness": 10}, "line_height": 1.1,
        }
    mult = {"bold": 1.35, "minimal": 0.72, "clean": 0.95, "karaoke": 1.0, "box": 1.0}.get(style, 1.0)
    fs = (60 if tall else 48) * mult
    weight = {"bold": 900, "minimal": 600, "clean": 700}.get(style, 800)
    y = (
        Z["HEAD"]["y"] + Z["HEAD"]["h"] * 0.35 if position == "top"
        else sb["cy"] + sb["h"] * 0.12 if position == "center"
        else Z["CAP"]["y"] + Z["CAP"]["h"] * 0.5
    )
    spec: dict[str, Any] = {
        "style": style, "W": W, "H": H, "font": GENERIC_FONT[weight], "size": fs, "color": [1, 1, 1], "caps": style == "bold",
        "stroke": fs * 0.075 if style == "bold" else 0, "stroke_color": [0, 0, 0], "x": sb["cx"], "y": y, "maxw": sb["w"],
        "mode": "fixed", "box": None, "appear": "none", "current": None, "dim": None, "entry": "none", "exit": "fade",
        "chips": None, "shadow": None, "line_height": 1.12,
    }
    if style == "bold":
        spec.update(appear="instant", current=acc, current_pop=0.12, shadow={"opacity": 45, "distance": 6, "softness": 18})
    elif style == "clean":
        spec.update(appear="fade", shadow={"opacity": 65, "distance": 2, "softness": 12})
    elif style == "karaoke":
        spec.update(dim=0.45, current=acc, shadow={"opacity": 65, "distance": 2, "softness": 12})
    elif style == "box":
        spec.update(color=_rgb("#111111"), box={"color": acc, "alpha": 1, "pad_x": fs * 0.55, "pad_y": fs * 0.24, "radius": 16, "hug": "all"}, entry="back", exit="fade")
    elif style == "minimal":
        spec.update(box={"color": [0, 0, 0], "alpha": 0.58, "pad_x": fs * 0.5, "pad_y": fs * 0.21, "radius": 6, "hug": "all"}, entry="o3")
    return spec


def expressions(spec: dict[str, Any]) -> dict[str, str]:
    e: dict[str, str] = {}
    grow = spec["mode"] == "grow"
    e["legenda_text"] = _expr('WS.slice(0, nvis(time)).join(" ")' if grow else 'WS.join(" ")')
    e["visivel_text"] = _expr('WS.slice(0, nvis(time)).join(" ")')
    e["medida_text"] = _expr('WS.join(" ")')
    e["anchor"] = _expr('var m=thisComp.layer("MEDIDA").sourceRectAtTime(time,false), r=thisLayer.sourceRectAtTime(time,false);[r.left+r.width/2, m.top+m.height/2]')
    padx = (spec["box"] or {}).get("pad_x", 0)
    fit = f'var m=thisComp.layer("MEDIDA").sourceRectAtTime(time,false); var f=Math.min(1,{spec["maxw"]:.1f}/Math.max(1,m.width+{2 * padx:.1f}));'
    entry = spec["entry"]
    if entry == "pop":
        p = spec["pop"]
        e["scale"] = _expr(fit + f'var p=o3(seg(time,0,{p["dur"]})); var s=f*({p["scale"]}+(1-{p["scale"]})*p)*100; [s,s]')
        e["position"] = _expr(f'var p=o3(seg(time,0,{p["dur"]})); [{spec["x"]:.1f}, {spec["y"]:.1f}+(1-p)*{p["rise"] * spec["W"] / 1080:.2f}]')
        e["opacity"] = _expr(f'var p=o3(seg(time,0,{p["dur"]})); ({p["opacity"]}+(1-{p["opacity"]})*p)*100')
    elif entry == "spring":
        k = spec["W"] / 1080
        e["scale"] = _expr(fit + "var pin=spr(seg(time,0,0.3)), o=seg(time,D-0.07,D); var s=f*(0.88+0.12*pin)*(1-0.08*o)*100; [s,s]")
        e["position"] = _expr(f'var pin=spr(seg(time,0,0.3)); [{spec["x"]:.1f}, {spec["y"]:.1f}+(1-pin)*{20 * k:.2f}]')
        e["opacity"] = _expr("cl(seg(time,0,0.06))*(1-seg(time,D-0.07,D))*100")
    elif entry == "back":
        e["scale"] = _expr(fit + "var p=oB(seg(time,0,0.22)); var s=f*(0.85+0.15*p)*100; [s,s]")
        e["position"] = f'[{spec["x"]:.1f}, {spec["y"]:.1f}]'
        e["opacity"] = _expr("var p=oB(seg(time,0,0.22)); cl(p*1.5)*(1-seg(time,D-0.06,D))*100")
    elif entry == "o3":
        e["scale"] = _expr(fit + "[f*100,f*100]")
        e["position"] = f'[{spec["x"]:.1f}, {spec["y"]:.1f}]'
        e["opacity"] = _expr("cl(o3(seg(time,0,0.08))*1.5)*(1-seg(time,D-0.06,D))*100")
    else:
        e["scale"] = _expr(fit + "[f*100,f*100]")
        e["position"] = f'[{spec["x"]:.1f}, {spec["y"]:.1f}]'
        e["opacity"] = _expr("(1-seg(time,D-0.06,D))*100" if spec["exit"] == "fade" else "100")
    W1 = "var i=textIndex-1, t=ts(i), on=(i===0&&" + ("true" if grow else "false") + ")||time>=t-0.02, nx=T[i+1];"
    if spec["appear"] == "rise":
        e["sel_appear"] = _expr(W1 + "var p=oB(seg(time,t-0.02,t+0.18)); var v=100*(1-cl(p*2.4)); [v,v,v]")
    elif spec["appear"] == "instant":
        e["sel_appear"] = _expr(W1 + "var v=on?0:100; [v,v,v]")
    elif spec["appear"] == "fade":
        e["sel_appear"] = _expr(W1 + "var v=100*(1-cl(seg(time,t-0.02,t+0.14))); [v,v,v]")
    elif spec["appear"] == "brand_dynamic":
        e["sel_appear"] = _expr("var i=textIndex-1, t=ts(i); if(EM.indexOf(i+1)>=0){[0,0,0]}else{var p=spr(seg(time,t-0.04,t+0.26)); var v=100*(1-p); [v,v,v]}")
    if spec["current"]:
        e["sel_current"] = _expr(W1 + "var cur=on&&(nx===undefined||time<nx-0.02); var v=cur?100:0; [v,v,v]")
        if spec.get("current_pop"):
            e["sel_current_pop"] = _expr(W1 + "var cur=on&&(nx===undefined||time<nx-0.02); var v=cur?100*(1-seg(time,t,t+0.2)):0; [v,v,v]")
    if spec["dim"]:
        e["sel_dim"] = _expr(W1 + "var v=on?0:100; [v,v,v]")
    if spec["chips"]:
        e["sel_em_color"] = _expr("var i=textIndex-1, t=ts(i); var v=(EM.indexOf(i+1)>=0&&time>=t-0.04)?100:0; [v,v,v]")
        e["sel_em_pop"] = _expr("var i=textIndex-1, t=ts(i); var v=0; if(EM.indexOf(i+1)>=0&&time>=t-0.04){var p=spr(seg(time,t-0.04,t+0.26)); v=100*(1-p);} [v,v,v]")
    return e


def box_expressions(spec: dict[str, Any]) -> dict[str, str]:
    b = spec["box"]
    head = (
        'var L=thisComp.layer("LEGENDA").sourceRectAtTime(time,false), m=thisComp.layer("MEDIDA").sourceRectAtTime(time,false);'
        + ('var v=thisComp.layer("VISIVEL").sourceRectAtTime(time,false), w=v.width;' if b["hug"] == "visible" else "var w=L.width;")
    )
    return {
        "size": _expr(head + f'[w+{2 * b["pad_x"]:.1f}, m.height+{2 * b["pad_y"]:.1f}]'),
        "pos": _expr(head + "[L.left+w/2, m.top+m.height/2]"),
    }


def chip_expressions(spec: dict[str, Any], k: int) -> dict[str, str]:
    c = spec["chips"]
    geo = (
        f'var e=EM[{k - 1}], L=thisComp.layer("LEGENDA").sourceRectAtTime(time,false), m=thisComp.layer("MEDIDA").sourceRectAtTime(time,false);'
        f'var a=thisComp.layer("INC{k}").sourceRectAtTime(time,false), w=thisComp.layer("PAL{k}").sourceRectAtTime(time,false);'
        f"var x1=L.left+a.left+a.width, x0=x1-w.width;"
    )
    return {
        "word": _expr(f'var e=EM[{k - 1}]; (e&&e<=nvis(time))?WS[e-1]:""'),
        "inc": _expr(f'var e=EM[{k - 1}]; (e&&e<=nvis(time))?WS.slice(0,e).join(" "):""'),
        "size": _expr(geo + f'(e&&e<=nvis(time))?[w.width+{2 * c["pad_x"]:.1f}, m.height+{2 * c["pad_y"]:.1f}]:[0,0]'),
        "pos": _expr(geo + "[(x0+x1)/2, m.top+m.height/2]"),
        "scale": _expr(f"var e=EM[{k - 1}], t=e?ts(e-1):0; var p=spr(seg(time,t-0.04,t+0.26)); var s=(0.7+0.3*p+0.06*Math.max(0,1-seg(time,t,t+0.5)))*100; [s,s]"),
        "rot": _expr(f"var e=EM[{k - 1}], t=e?ts(e-1):0; -3*(1-seg(time,t,t+0.45))"),
    }


def generate_jsx(specs: list[tuple[str, dict[str, Any]]], out_dir: str | Path, result_path: str | Path) -> str:
    data = []
    for name, sp in specs:
        data.append({
            "name": name,
            "spec": sp,
            "ex": expressions(sp),
            "box": box_expressions(sp) if sp["box"] else None,
            "chips": [chip_expressions(sp, k) for k in range(1, (sp["chips"] or {}).get("n", 0) + 1)],
        })
    return (
        "var CLAUDIO_JOBS = " + json.dumps(data, ensure_ascii=False) + ";\n"
        f"var CLAUDIO_OUT = {json.dumps(config.nle_path(out_dir))};\n"
        f"var CLAUDIO_RESULT = {json.dumps(config.nle_path(result_path))};\n"
        + AE_SCRIPT_PATH.read_text(encoding="utf-8")
    )


def _find_afterfx() -> str | None:
    env_ae = config.env("AFTERFX")
    if env_ae and os.path.isfile(str(env_ae)):
        return str(env_ae)
    if config.IS_MAC:
        apps = sorted(Path("/Applications").glob("Adobe After Effects */Adobe After Effects *.app/Contents/MacOS/After Effects"), reverse=True)
        if apps:
            return str(apps[0])
    elif config.IS_WIN:
        apps = sorted(Path("C:/Program Files/Adobe").glob("Adobe After Effects */Support Files/AfterFX.exe"), reverse=True)
        if apps:
            return str(apps[0])
    return shutil.which("AfterFX") or shutil.which("afterfx")


def _ae_running() -> bool:
    cmd = ["tasklist", "/FI", "IMAGENAME eq AfterFX.exe"] if config.IS_WIN else ["pgrep", "-f", "After Effects( .*)?/Contents/MacOS/After Effects|AfterFX"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=config.NO_WINDOW)
    except OSError:
        return False
    return "AfterFX.exe" in r.stdout if config.IS_WIN else r.returncode == 0


def _scripts_may_write(ae: str) -> bool:
    """False only when After Effects' own preferences say scripts cannot write files (the factory setting)."""
    base = Path(os.environ.get("APPDATA", "")) if config.IS_WIN else Path.home() / "Library/Preferences"
    year = re.search(r"After Effects.*?20(\d\d)", ae)
    for p in sorted((base / "Adobe/After Effects").glob(f"{year.group(1) if year else ''}*/*.txt")):
        m = re.search(rb'"Pref_SCRIPTING_FILE_NETWORK_SECURITY"\s*=\s*"(\d)"', p.read_bytes())
        if m:
            return m.group(1) != b"0"
    return True


def _launch_script(ae: str, script: Path, timeout: int) -> subprocess.Popen[bytes]:
    """Windows runs `AfterFX -r file`; the Mac app opens but ignores -r, so it is asked through its AppleScript command."""
    if config.IS_WIN:
        cmd = [ae, "-r", config.nle_path(script)]
    else:
        app = next((str(p) for p in Path(ae).parents if p.suffix == ".app"), ae)
        cmd = ["osascript", "-e", "on run {appPath, scriptPath}", "-e", f"with timeout of {timeout} seconds",
               "-e", f"using terms from application {json.dumps(app, ensure_ascii=False)}",
               "-e", "tell application appPath to DoScriptFile scriptPath", "-e", "end using terms from",
               "-e", "end timeout", "-e", "end run", app, str(script)]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=config.NO_WINDOW)


def template_name(spec: dict[str, Any], aspect: str) -> str:
    h = hashlib.sha1(json.dumps({**spec, "v": TPL_VERSION}, sort_keys=True).encode()).hexdigest()[:6]
    return f"Claudio legenda {spec['style']} {aspect_key(aspect)} {h}"


def cached_mogrt_path(style: str, aspect: str = "9x16", accent: str = "#4ea1ff", look: dict[str, Any] | None = None, position: str = "bottom") -> Path:
    sp = style_spec(style, aspect, accent, look, position)
    d = Path(config.local_path(str(config.env("MOGRT_DIR")))) if config.env("MOGRT_DIR") else (config.cache_dir() / "mogrt")
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{template_name(sp, aspect)}.mogrt"


def build_mogrt_with_ae(
    style: str,
    aspect: str = "9x16",
    accent: str = "#4ea1ff",
    *,
    look: dict[str, Any] | None = None,
    position: str = "bottom",
    timeout: int = 300,
) -> dict[str, Any]:
    """Compile a cached .mogrt template using After Effects if installed, reusing cached files."""
    sp = style_spec(style, aspect, accent, look, position)
    out = cached_mogrt_path(style, aspect, accent, look, position)
    if out.is_file():
        return {"mogrt": config.nle_path(out), "cached": True, "name": out.stem}
    ae = _find_afterfx()
    if not ae:
        return {"error": "After Effects não encontrado nesta máquina (defina CLAUDIO_AFTERFX ou use captions overlay MOV).", "mogrt": config.nle_path(out)}
    if _ae_running():
        # The script starts a new project and quits: with the editor's project open that would throw work away
        return {"error": "O After Effects está aberto. Salve, feche o programa e peça de novo: criar o modelo fecha o projeto aberto.", "mogrt": config.nle_path(out)}
    if not _scripts_may_write(ae):
        return {
            "error": "O After Effects não deixa scripts gravarem arquivos. Ligue em Ajustes > Scripts e expressões > "
            "'Permitir que scripts gravem arquivos e acessem a rede', feche o programa e peça de novo.",
            "mogrt": config.nle_path(out),
        }
    out_dir = out.parent
    res_p = out_dir / f"_result_{int(time.time())}.json"
    script_p = out_dir / "_claudio_captions.jsx"
    script_p.write_text(generate_jsx([(out.stem, sp)], out_dir, res_p), encoding="utf-8")
    _launch_script(ae, script_p, timeout)
    t0 = time.time()
    while time.time() - t0 < timeout and not res_p.is_file():
        time.sleep(1.5)
    if not res_p.is_file():
        return {"error": f"After Effects não terminou em {timeout}s — confira se há diálogo aguardando clique no AE."}
    res = json.loads(res_p.read_text(encoding="utf-8"))
    errs = [x for x in res.get("templates", []) if not x.get("ok")]
    if errs or not out.is_file():
        return {"error": "; ".join(f"{x.get('name')}: {x.get('error')}" for x in errs) or "MOGRT não gerado."}
    return {"mogrt": config.nle_path(out), "cached": False, "name": out.stem, "ae": res.get("ae")}


def _track_spacer() -> Path:
    """Transparent still the plugin uses to open a new video track (Premiere only puts MOGRTs on existing ones)."""
    p = config.cache_dir() / "mogrt" / "claudio_nova_trilha.png"
    if not p.is_file():
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", (16, 16), (0, 0, 0, 0)).save(p)
    return p


def write_caption(template: Path, out: Path, text: str, tempos: str) -> None:
    """Copy of the template that already carries one caption.

    Premiere 27.0.1 accepts text written by a plugin and leaves the field blank, so the words go inside the file.
    The value Premiere reads is `textEditValue`; the other spots repeat it. The preview video is left out (800 KB each).
    """
    new = {"Texto": text, "Tempos": tempos}
    done = set()
    with zipfile.ZipFile(template) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for entry in src.infolist():
            if entry.filename == "thumb.mp4":
                continue
            data = src.read(entry)
            if entry.filename == "definition.json":
                d = json.loads(data)
                # Premiere files the media by this id: the same id for another caption would reuse the first one
                d["capsuleID"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "\n".join((template.stem, out.stem, text, tempos))))
                d["capsuleName"] = out.stem  # the clip name in the timeline
                for x in d.get("capsuleNameLocalized", {}).get("strDB", []):
                    x["str"] = out.stem
                for control in d["clientControls"]:
                    names = {x["str"] for x in control["uiName"]["strDB"]}
                    for field in names & new.keys():
                        for x in control["value"]["strDB"]:
                            x["str"] = new[field]
                for info in d["sourceInfoLocalized"].values():
                    for param in info["capsuleparams"]["capParams"]:
                        value = new.get(param["capPropUIName"])
                        if value is not None:
                            param["capPropDefault"] = param["textEditValue"] = value
                            param["fontTextRunLength"] = [len(value.encode("utf-16-le")) // 2]
                            done.add(param["capPropUIName"])
                data = json.dumps(d, ensure_ascii=False).encode("utf-8")
            dst.writestr(entry, data)
    if done != new.keys():
        out.unlink()
        raise ValueError(f"O modelo {template.name} não tem os campos Texto e Tempos. Apague-o para o Cláudio criar de novo.")


def build_mogrt_plan(
    cues: list[dict[str, Any]],
    *,
    mogrt_path: str | Path,
    style: str = "social",
    out_plan: str | Path,
) -> dict[str, Any]:
    """Write a typed JSON placement plan consumed directly by our UXP plugin."""
    p = Path(config.local_path(str(out_plan)))
    p.parent.mkdir(parents=True, exist_ok=True)
    template = Path(config.local_path(str(mogrt_path)))
    ready = template.is_file()
    folder = p.parent / p.stem.replace(".", "_")
    if ready:
        folder.mkdir(exist_ok=True)
    blocks = []
    for i, c in enumerate(cues, 1):
        toks = c["text"].split()
        dur = max(0.2, float(c["e"]) - float(c["s"]))
        step = dur / max(len(toks), 1)
        rel_times = [round(i * step, 3) for i in range(len(toks))]
        tempos = ",".join(str(t) for t in rel_times) + f"||{dur:.3f}"
        own = {}
        if ready:
            label = re.sub(r"[^\w &-]", "", c["text"])[:40].strip()
            f = folder / f"{i:03d} {label}.mogrt"
            write_caption(template, f, c["text"], tempos)
            own = {"mogrt": config.nle_path(f)}
        blocks.append({
            **own,
            "start": round(float(c["s"]), 3),
            "end": round(float(c["e"]), 3),
            "text": c["text"],
            "tempos": tempos,
        })
    plan = {
        "kind": "mogrt_plan",
        "version": TPL_VERSION,
        "style": style,
        "mogrt": config.nle_path(mogrt_path),
        "spacer": config.nle_path(_track_spacer()),
        "texto_control": "Texto",
        "tempos_control": "Tempos",
        "blocks": blocks,
    }
    p.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "plan": config.nle_path(p),
        "mogrt": config.nle_path(mogrt_path),
        "style": style,
        "blocks": len(blocks),
        "afterfx_available": _find_afterfx() is not None,
    }
