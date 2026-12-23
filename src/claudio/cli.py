"""claudio.cli — unified CLI entry point: daemon, mcp, doctor, bench, install-uxp, autostart."""
from __future__ import annotations

import argparse
import json
import shutil
import sys

from claudio import __version__, config, install
from claudio.extras import gpu_workers, ollama_wol
from claudio.knowledge import bench, recipes
from claudio.motion import browser


def cmd_doctor() -> int:
    checks = {
        "version": __version__,
        "python": sys.version.split()[0],
        "ffmpeg": shutil.which("ffmpeg"),
        "ffprobe": shutil.which("ffprobe"),
        "node": shutil.which("node"),
        "claude_cli": shutil.which("claude"),
        "agy_cli": shutil.which("agy"),
        "codex_cli": shutil.which("codex"),
        "profile_nle": config.load_profile().nle,
        "clients_dir": str(config.clients_dir()),
        "recipes_count": len(recipes.listing()),
        "ollama_configured": ollama_wol.ollama_url(),
        "overlay_browser": browser.status(),
        "gpu_extras": gpu_workers.status(),
    }
    print(json.dumps(checks, indent=2, ensure_ascii=False))
    return 0 if checks["ffmpeg"] and checks["ffprobe"] else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="claudio", description="Cláudio, o Editor v2")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="Sobe o daemon local (FastAPI + WebSocket 127.0.0.1:7788)")
    sub.add_parser("mcp", help="Roda o servidor MCP stdio enxuto (16 tools)")
    sub.add_parser("doctor", help="Verifica ambiente, ffmpeg, perfil, receitas e extras")
    p_bench = sub.add_parser("bench", help="Roda benchmark local sem IA")
    p_bench.add_argument("--recipe", default=None)
    p_uxp = sub.add_parser("install-uxp", help="Empacota o plugin UXP em .ccx para instalar no Premiere 25.6+")
    p_uxp.add_argument("--out", default=None)
    p_auto = sub.add_parser("autostart", help="Configura o daemon para subir automaticamente no login")
    p_auto.add_argument("--disable", action="store_true")

    args = parser.parse_args()
    if args.cmd == "daemon":
        from claudio.daemon.app import main as daemon_main
        daemon_main()
    elif args.cmd == "mcp":
        from claudio.daemon.mcp_server import main as mcp_main
        mcp_main()
    elif args.cmd == "doctor":
        raise SystemExit(cmd_doctor())
    elif args.cmd == "bench":
        print(json.dumps(bench.run_benchmark(only_recipe=args.recipe), indent=2, ensure_ascii=False))
    elif args.cmd == "install-uxp":
        print(json.dumps(install.package_uxp_ccx(args.out), indent=2, ensure_ascii=False))
    elif args.cmd == "autostart":
        print(json.dumps(install.install_autostart(enable=not args.disable), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
