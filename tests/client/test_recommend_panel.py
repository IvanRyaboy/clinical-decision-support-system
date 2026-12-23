"""Рендер блока «Источники» (без запуска GUI)."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("qasync")

from client.widgets.recommend_panel import _format_recommendation, _render_sources  # noqa: E402


def test_render_sources_lists_every_source() -> None:
    text = _render_sources(["A", "B"])
    assert "A" in text
    assert "B" in text


def test_render_sources_empty() -> None:
    assert _render_sources([]) == ""


def test_sources_are_not_duplicated_in_summary() -> None:
    text = _format_recommendation({"summary": "Резюме", "sources": ["Документ"]})
    assert "Документ" not in text
