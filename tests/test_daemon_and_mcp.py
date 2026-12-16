"""Phase 4 tests: lean 16-tool MCP budget, typed artifact capture, and FastAPI + WebSocket Premiere/Panel hub."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from claudio.daemon.app import create_app
from claudio.daemon.chat import _extract_typed_artifacts
from claudio.daemon.mcp_server import mcp
from claudio.media.probe import MediaInfo
from claudio.media.store import JobStore


def test_mcp_tool_count_and_schema_budget():
    tools = mcp._tool_manager.list_tools()
    assert len(tools) == 16, f"Esperava exatamente 16 tools enxutas, achei {len(tools)}: {[t.name for t in tools]}"

    desc_chars = sum(len(t.description or "") for t in tools)
    schema_chars = sum(len(json.dumps(t.parameters)) for t in tools)
    # Massive reduction vs v1 (~40k claudio + ~320k premiere-pro-mcp chars!)
    assert desc_chars < 4000, f"Descrições muito longas: {desc_chars} chars"
    assert schema_chars < 22000, f"Schemas muito grandes: {schema_chars} chars"
    # Verify redundant pydantic string "title": "..." keys were stripped (argument named `title` stays as dict)
    for t in tools:
        raw = json.dumps(t.parameters)
        assert '"title": "' not in raw


def test_typed_artifact_extraction_without_regex():
    content = [
        {
            "type": "text",
            "text": json.dumps({
                "path": "/job/projeto/Corte v1.xml",
                "artifact": {"kind": "sequence_xml", "label": "Corte v1", "path": "/job/projeto/Corte v1.xml"},
            }),
        }
    ]
    arts = _extract_typed_artifacts(content)
    assert len(arts) == 1
    assert arts[0]["kind"] == "sequence_xml"
    assert arts[0]["label"] == "Corte v1"


def test_daemon_websocket_premiere_and_panel_sync(tmp_path: Path):
    app = create_app()
    client = TestClient(app)

    assert client.get("/health").json()["premiere_connected"] is False

    with client.websocket_connect("/ws/panel") as panel_ws:
        init_msg = panel_ws.receive_json()
        assert init_msg["type"] == "premiere_state"
        assert init_msg["state"]["connected"] is False

        with client.websocket_connect("/ws/premiere") as ppro_ws:
            connected_ev = panel_ws.receive_json()
            assert connected_ev["type"] == "premiere_state"
            assert connected_ev["state"]["connected"] is True

            # Premiere pushes live sequence state
            ppro_ws.send_json({
                "type": "state",
                "state": {
                    "project": str(tmp_path / "proj.prproj"),
                    "sequence": "INC — Estela v1",
                    "frame_size": "1080x1920",
                    "playhead_s": 12.5,
                },
            })
            st_ev = panel_ws.receive_json()
            assert st_ev["state"]["sequence"] == "INC — Estela v1"
            assert st_ev["state"]["playhead_s"] == 12.5

            assert client.get("/health").json()["premiere_connected"] is True

    # Instant FTS5 search endpoint
    store = JobStore(tmp_path / "job")
    info = MediaInfo(
        clip_id="c1", path=str(tmp_path / "job" / "A001.mp4"), nle_path=str(tmp_path / "job" / "A001.mp4"),
        name="A001.mp4", size_bytes=10, mtime_ns=1, duration=5.0, has_video=True,
    )
    store.upsert_clip(info, indexed=True)
    store.replace_words("c1", [{"w": "varanda", "s": 1.2, "e": 1.7}])

    r = client.post("/api/search", json={"job_root": str(tmp_path / "job"), "query": "varanda"})
    assert r.status_code == 200
    assert len(r.json()["speech"]) == 1


def test_multi_provider_bridge_and_status():
    from claudio.daemon import tools_bridge

    oai = tools_bridge.openai_tools()
    gem = tools_bridge.gemini_tools()
    assert len(oai) == 16
    assert len(gem[0]["functionDeclarations"]) == 16

    out_txt, arts, imgs = tools_bridge.execute_tool("recipe", {"action": "list"})
    parsed = json.loads(out_txt)
    assert len(parsed["receitas"]) >= 10
    assert arts == [] and imgs == []

    app = create_app()
    client = TestClient(app)
    r = client.get("/api/providers")
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()["providers"]]
    assert ids == ["claude", "gemini", "openai", "ollama"]


def test_per_project_chat_history_persists_and_resets(tmp_path: Path):
    proj = tmp_path / "meu_projeto.prproj"
    proj.write_bytes(b"")

    app1 = create_app()
    app1.state.chat.load_for_project(str(proj))
    app1.state.chat.session_id = "sess-abc-123"
    app1.state.chat._record_event({"kind": "user", "text": "faz um qc"})
    app1.state.chat._record_event({"kind": "assistant", "text": "Tudo limpo!"})

    chat_file = proj.with_suffix(".claudio-chat.json")
    assert chat_file.is_file()

    # Fresh daemon instance reloads exact conversation + Claude session_id
    app2 = create_app()
    c2 = TestClient(app2)
    res = c2.get("/api/chat/history", params={"project": str(proj)}).json()
    assert res["session_id"] == "sess-abc-123"
    assert [e["text"] for e in res["events"]] == ["faz um qc", "Tudo limpo!"]

    # Reset clears conversation & session_id
    c2.post("/api/chat/reset", json={"project": str(proj)})
    res2 = c2.get("/api/chat/history", params={"project": str(proj)}).json()
    assert res2["session_id"] is None and res2["events"] == []


def test_windows_native_cli_wrapping_and_mcp_command():
    from claudio.daemon.chat import _cli_exec_argv, _mcp_server_command

    # npm .cmd shims on Windows get wrapped via cmd.exe /c; native .exe and POSIX pass through untouched
    wrapped = _cli_exec_argv([r"C:\Users\b\AppData\Roaming\npm\gemini.cmd", "-p", "oi"], is_win=True)
    assert wrapped[0].lower().endswith("cmd.exe") and wrapped[1] == "/c" and wrapped[2].endswith("gemini.cmd")

    direct_exe = _cli_exec_argv([r"C:\Users\b\.local\bin\claude.exe", "-p"], is_win=True)
    assert direct_exe == [r"C:\Users\b\.local\bin\claude.exe", "-p"]

    posix = _cli_exec_argv(["/opt/homebrew/bin/gemini", "-p", "oi"], is_win=False)
    assert posix == ["/opt/homebrew/bin/gemini", "-p", "oi"]

    cmd, args = _mcp_server_command()
    assert cmd and isinstance(args, list)
