"""Phase 2 knowledge tests: built-in recipes, user recipe override, and client profiles."""
from __future__ import annotations

from pathlib import Path

from claudio.knowledge import clients, recipes


def test_builtin_recipes_load_with_common_rules():
    items = recipes.listing()
    names = {r["nome"] for r in items}
    assert {"depoimento", "recap-evento", "show-multicam", "recital"} <= names

    dep = recipes.load("depoimento")
    assert "Regras de gosto" in dep["text"]
    assert "Entregar no Premiere" in dep["text"]  # merged from _comum.md

    sec = recipes.load("depoimento", section="brief")
    assert "## Brief" in sec["text"]


def test_client_profile_save_load_and_path_detection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDIO_CLIENTS", str(tmp_path))
    clients.save_client("INC", {"receita": "depoimento", "vocabulary": "INC, Reserva das Bromélias", "pronuncia": {"INC": "Ink"}})

    prof = clients.load_client("inc")
    assert prof is not None
    assert prof["receita"] == "depoimento"
    assert prof["pronuncia"]["INC"] == "Ink"

    detected = clients.detect_client_for_path("/Volumes/HD/2026-12 INC 10/brutos")
    assert detected is not None and detected["receita"] == "depoimento"
