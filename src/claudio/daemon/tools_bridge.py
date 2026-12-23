"""claudio.daemon.tools_bridge — In-process dispatcher exposing Cláudio's 16 MCP tools to any LLM provider.

Allows Gemini API, OpenAI/ChatGPT API, Anthropic API, and local Ollama (RTX 3060) to invoke the
exact same 16 tools as Claude Code MCP, while capturing typed `artifact` dicts and base64 images
(Cut-Edge Strips, contact sheets, caption previews) structurally with zero regex.
"""
from __future__ import annotations

import base64
import json
from typing import Any

from mcp.server.fastmcp import Image as FastMCPImage

from claudio.daemon.mcp_server import INSTRUCTIONS, mcp


MAX_TEXT = 24000


def list_tool_specs() -> list[dict[str, Any]]:
    """Return canonical [{name, description, parameters}] for all 16 Cláudio tools."""
    specs: list[dict[str, Any]] = []
    for t in mcp._tool_manager.list_tools():
        params = json.loads(json.dumps(t.parameters or {"type": "object", "properties": {}}))
        specs.append({
            "name": t.name,
            "description": t.description or "",
            "parameters": params,
        })
    return specs


def openai_tools() -> list[dict[str, Any]]:
    """Convert the 16 tools to OpenAI / Ollama Chat Completions tool schema."""
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            },
        }
        for s in list_tool_specs()
    ]


def _free_form(node: Any) -> bool:
    """An object without declared fields, or a list of them."""
    if not isinstance(node, dict):
        return False
    if "anyOf" in node:
        return any(_free_form(x) for x in node["anyOf"])
    if node.get("type") == "object":
        return not node.get("properties")
    return node.get("type") == "array" and _free_form(node.get("items"))


def _clean_gemini_schema(node: Any) -> Any:
    """Sanitize JSON Schema into Google Gemini's strict OpenAPI subset (no anyOf/additionalProperties/default)."""
    if not isinstance(node, dict):
        return node
    if _free_form(node):
        # Gemini has no "any object" type: the model writes JSON text and execute_tool parses it
        desc = str(node.get("description") or "").strip()
        return {"type": "STRING", "description": (desc + " " if desc else "") + "JSON em texto (objeto ou lista)."}
    if "anyOf" in node:
        non_null = [x for x in node["anyOf"] if isinstance(x, dict) and x.get("type") != "null"]
        chosen = non_null[0] if non_null else {"type": "string"}
        merged = {**chosen, **{k: v for k, v in node.items() if k not in ("anyOf", "default")}}
        return _clean_gemini_schema(merged)
    out: dict[str, Any] = {}
    t = node.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t:
        out["type"] = str(t).upper()
    if "description" in node:
        out["description"] = str(node["description"])
    if "enum" in node:
        out["enum"] = list(node["enum"])
    if out.get("type") == "OBJECT":
        props = node.get("properties") or {}
        out["properties"] = {k: _clean_gemini_schema(v) for k, v in props.items()}
        if node.get("required"):
            out["required"] = [r for r in node["required"] if r in out["properties"]]
    elif out.get("type") == "ARRAY":
        items = node.get("items") or {"type": "string"}
        out["items"] = _clean_gemini_schema(items)
    if not out:
        out = {"type": "STRING"}
    return out


def gemini_tools() -> list[dict[str, Any]]:
    """Convert the 16 tools to Gemini REST `functionDeclarations` format."""
    decls = []
    for s in list_tool_specs():
        decls.append({
            "name": s["name"],
            "description": s["description"],
            "parameters": _clean_gemini_schema(s["parameters"]),
        })
    return [{"functionDeclarations": decls}]


def _extract_artifacts(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if isinstance(obj.get("artifact"), dict):
            found.append(obj["artifact"])
        if isinstance(obj.get("artifacts"), list):
            found.extend(a for a in obj["artifacts"] if isinstance(a, dict))
    return found


def execute_tool(name: str, arguments: dict[str, Any]) -> tuple[str, list[dict[str, Any]], list[dict[str, str]]]:
    """Execute one Cláudio tool synchronously; returns (json_text, artifacts, images[{media_type, data}])."""
    clean_name = name.replace("mcp__claudio__", "")
    tool = next((t for t in mcp._tool_manager.list_tools() if t.name == clean_name), None)
    if not tool:
        return json.dumps({"error": f"Ferramenta desconhecida: {name}"}, ensure_ascii=False), [], []

    try:
        # Same conversion and checks Claude gets through MCP: other models send "5", '{"a": 1}' or wrong names
        args = {k: v for k, v in (arguments or {}).items() if v is not None}
        valid = tool.fn_metadata.arg_model.model_fields
        unknown = [k for k in args if k not in valid]
        if unknown:
            raise ValueError(f"argumento desconhecido: {', '.join(unknown)} (aceita: {', '.join(valid)})")
        parsed = tool.fn_metadata.arg_model.model_validate(tool.fn_metadata.pre_parse_json(args))
        res = tool.fn(**parsed.model_dump_one_level())
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), [], []

    artifacts: list[dict[str, Any]] = []
    images: list[dict[str, str]] = []
    text_parts: list[str] = []

    items = res if isinstance(res, list) else [res]
    for it in items:
        if isinstance(it, FastMCPImage):
            b64 = base64.b64encode(it.data).decode("ascii") if isinstance(it.data, (bytes, bytearray)) else ""
            fmt = getattr(it, "_format", None) or getattr(it, "format", "jpeg") or "jpeg"
            images.append({"media_type": f"image/{fmt}", "data": b64})
        elif isinstance(it, str):
            text_parts.append(it)
            if it.strip().startswith("{"):
                try:
                    artifacts.extend(_extract_artifacts(json.loads(it)))
                except ValueError:
                    pass
        else:
            artifacts.extend(_extract_artifacts(it))
            text_parts.append(json.dumps(it, ensure_ascii=False, default=str))

    text_out = "\n".join(text_parts) if text_parts else json.dumps({"ok": True})
    if len(text_out) > MAX_TEXT:
        text_out = text_out[:MAX_TEXT] + f"\n[cortado: {len(text_out) - MAX_TEXT} caracteres a mais; peça um trecho menor]"
    return text_out, artifacts, images


def system_prompt(context_header: str) -> str:
    return INSTRUCTIONS + "\n\n" + context_header
