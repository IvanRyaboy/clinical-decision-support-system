"""Fail-closed: сбой маскирования блокирует запрос, немаскированный текст никуда не уходит."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from services.gateway.app import pii
from services.gateway.app.graph import initial_state, node_extract
from shared.settings import settings

NOTE = "Иванов И.И., кашель"
PATIENT = "00000000-0000-0000-0000-000000000001"


class _Runtime:
    context = None


def _runtime() -> _Runtime:
    return _Runtime()


@pytest.fixture
def broken_engine(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Presidio падает с сообщением, цитирующим заметку; возвращает подменённый лог."""

    def broken() -> None:
        raise RuntimeError(f"simulated engine failure on: {NOTE}")

    log = MagicMock()
    monkeypatch.setattr(pii, "_get_engines", broken)
    monkeypatch.setattr(pii, "log", log)
    return log


def test_mask_pii_raises_on_engine_failure(broken_engine: MagicMock) -> None:
    with pytest.raises(pii.PIIMaskingError) as caught:
        pii.mask_pii(NOTE)
    assert str(caught.value) == "PII masking failed: RuntimeError"
    assert caught.value.__suppress_context__
    broken_engine.warning.assert_called_once_with(
        "pii_masking_failed", error_type="RuntimeError", error_category="fail_closed"
    )
    assert "Иванов" not in repr(broken_engine.mock_calls)


def test_mask_pii_raises_on_anonymizer_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    recognizers, _ = pii._get_engines()
    anonymizer = MagicMock()
    anonymizer.anonymize.side_effect = ValueError(NOTE)
    monkeypatch.setattr(pii, "_get_engines", lambda: (recognizers, anonymizer))
    with pytest.raises(pii.PIIMaskingError, match="ValueError"):
        pii.mask_pii(NOTE)


def test_disabled_masking_returns_original(
    broken_engine: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Маскирование выключено явно: Presidio не вызывается, и падать нечему."""
    monkeypatch.setattr(settings, "pii_masking_enabled", False)
    assert pii.mask_for_llm(NOTE) == (
        NOTE,
        {"pii_masked_count": 0, "pii_types": {}, "disabled": True},
    )
    broken_engine.warning.assert_not_called()


async def test_node_extract_does_not_call_extraction(
    broken_engine: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []

    async def fake_post(
        url: str,
        payload: dict[str, Any],
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
    ):
        del url, timeout, headers
        sent.append(payload)
        return {}

    monkeypatch.setattr("services.gateway.app.graph._post_json", fake_post)
    with pytest.raises(pii.PIIMaskingError):
        await node_extract(initial_state(PATIENT, NOTE), _runtime())
    assert sent == []


async def test_node_extract_uses_premasked_text(
    broken_engine: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSE-эндпоинт уже замаскировал текст: узел не маскирует повторно."""
    sent: list[dict[str, Any]] = []

    async def fake_post(
        url: str,
        payload: dict[str, Any],
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
    ):
        del url, timeout, headers
        sent.append(payload)
        return {"request_id": PATIENT, "facts": [], "model": "stub-extraction"}

    monkeypatch.setattr("services.gateway.app.graph._post_json", fake_post)
    state = initial_state(PATIENT, NOTE)
    state["masked_text"] = "<PERSON>, кашель"
    state["pii_stats"] = {"pii_masked_count": 1, "pii_types": {"PERSON": 1}}
    update = await node_extract(state, _runtime())
    assert sent[0]["text"] == "<PERSON>, кашель"
    assert update["pii_stats"] == state["pii_stats"]
