"""claudio.knowledge.bench — local non-AI benchmark checking delivered timelines against recipe rules."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from claudio import config
from claudio.dsp.qc import qc_timeline
from claudio.knowledge import recipes
from claudio.timeline.fcp7 import read_fcp7


def run_benchmark(bench_file: str | Path | None = None, only_recipe: str | None = None) -> dict[str, Any]:
    bp = Path(bench_file) if bench_file else (config.CONFIG_DIR / "benchmark.json")
    if not bp.is_file():
        return {"ok": False, "error": f"Arquivo de benchmark não encontrado: {bp}"}
    data = json.loads(bp.read_text(encoding="utf-8"))
    cases = data.get("casos") or []
    results = []
    for c in cases:
        rec_name = c.get("receita")
        if only_recipe and rec_name != only_recipe:
            continue
        xml_ref = Path(config.local_path(c["xml"]))
        if xml_ref.is_dir():
            xmls = sorted(xml_ref.glob("*.xml"), key=lambda x: x.stat().st_mtime, reverse=True)
            if not xmls:
                results.append({"nota": c.get("nota"), "ok": False, "error": "nenhum XML na pasta"})
                continue
            xml_ref = xmls[0]
        try:
            ir = read_fcp7(xml_ref)
        except Exception as e:  # one missing/bad delivery must not hide the others
            results.append({"receita": rec_name, "nota": c.get("nota"), "xml": config.nle_path(xml_ref), "ok": False, "error": str(e)[:200]})
            continue
        rec = recipes.load(rec_name) if rec_name else {"meta": {}}
        ver = rec.get("meta", {}).get("verificar") or {}
        platform = c.get("plataforma", ver.get("plataforma"))
        qc = qc_timeline(ir, platform=platform, check_audio_files=False)

        checks: dict[str, bool] = {
            "sem_erros_qc": qc["summary"]["erros"] == 0,
            "sem_aninhadas": not bool(ir.metadata.get("nested_expanded")),
        }
        dur_range = c.get("duracao")
        if dur_range and len(dur_range) == 2:
            checks["duracao_ok"] = float(dur_range[0]) <= ir.duration_s <= float(dur_range[1])

        results.append({
            "receita": rec_name,
            "nota": c.get("nota"),
            "xml": config.nle_path(xml_ref),
            "duration_s": ir.duration_s,
            "checks": checks,
            "passed": sum(checks.values()),
            "total": len(checks),
            "ok": all(checks.values()),
        })

    hist = bp.with_name("benchmark-results.jsonl")
    entry = {"at": dt.datetime.now().isoformat(timespec="seconds"), "results": results}
    with open(hist, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"ok": all(r.get("ok") for r in results), "cases": len(results), "results": results}
