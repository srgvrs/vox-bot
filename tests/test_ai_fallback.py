"""Tests de los mensajes de fallo de IA según la causa real."""
from __future__ import annotations

import pytest

from ai.client import (
    AI_CONNECT_ERROR_MESSAGE,
    AI_QUOTA_BOTH_MESSAGE,
    AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE,
    AIChain,
    AIError,
    ProviderFailure,
    _classify_failure,
)
from cogs.chat import _ai_error_message


def _failures(**kwargs: ProviderFailure) -> dict[str, ProviderFailure]:
    return dict(kwargs)


def test_classify_quota_both() -> None:
    failures = _failures(
        groq_qwen=ProviderFailure("groq_qwen", status=429, quota=True),
        groq_openai=ProviderFailure("groq_openai", status=429, quota=True),
        deepseek=ProviderFailure("deepseek", status=402, quota=True),
    )
    assert _classify_failure(failures, deepseek_on=True) == "quota_both"


def test_classify_quota_groq_deepseek_off() -> None:
    failures = _failures(
        groq_qwen=ProviderFailure("groq_qwen", status=429, quota=True),
        groq_openai=ProviderFailure("groq_openai", status=429, quota=True),
    )
    assert (
        _classify_failure(failures, deepseek_on=False)
        == "quota_groq_deepseek_off"
    )


def test_classify_other() -> None:
    failures = _failures(
        groq_qwen=ProviderFailure("groq_qwen", status=500, quota=False),
        deepseek=ProviderFailure("deepseek", status=500, quota=False),
    )
    assert _classify_failure(failures, deepseek_on=True) == "other"


def test_ai_error_message_quota_both() -> None:
    exc = AIError(AI_QUOTA_BOTH_MESSAGE, kind="quota_both")
    assert _ai_error_message(exc) == AI_QUOTA_BOTH_MESSAGE


def test_ai_error_message_quota_groq_deepseek_off() -> None:
    exc = AIError(
        AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE,
        kind="quota_groq_deepseek_off",
    )
    assert _ai_error_message(exc) == AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE


def test_ai_error_message_other() -> None:
    exc = AIError(AI_CONNECT_ERROR_MESSAGE, kind="other")
    assert _ai_error_message(exc) == AI_CONNECT_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_ask_raises_quota_both_when_both_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si Groq y DeepSeek fallan por cuota, AIError.kind == 'quota_both'."""
    chain = AIChain(
        entries=[
            _make_entry("groq_qwen"),
            _make_entry("deepseek"),
        ]
    )

    async def fake_ask_entry(entry, messages, session, tools=None):
        raise _RateLimited(60, status=429, detail="quota")

    monkeypatch.setattr(chain, "_ask_entry", fake_ask_entry)
    monkeypatch.setattr("ai.client.deepseek_activo", lambda: True)

    with pytest.raises(AIError) as excinfo:
        await chain.ask([], session=None)  # type: ignore[arg-type]
    assert excinfo.value.kind == "quota_both"


@pytest.mark.asyncio
async def test_ask_raises_quota_groq_deepseek_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si Groq falla por cuota y DeepSeek está desactivado."""
    chain = AIChain(entries=[_make_entry("groq_qwen")])

    async def fake_ask_entry(entry, messages, session, tools=None):
        raise _RateLimited(60, status=429, detail="quota")

    monkeypatch.setattr(chain, "_ask_entry", fake_ask_entry)
    monkeypatch.setattr("ai.client.deepseek_activo", lambda: False)

    with pytest.raises(AIError) as excinfo:
        await chain.ask([], session=None)  # type: ignore[arg-type]
    assert excinfo.value.kind == "quota_groq_deepseek_off"


@pytest.mark.asyncio
async def test_ask_raises_other_on_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un fallo transitorio (5xx) produce kind == 'other'."""
    chain = AIChain(entries=[_make_entry("groq_qwen")])

    async def fake_ask_entry(entry, messages, session, tools=None):
        raise _TransientError("HTTP 500", status=500)

    monkeypatch.setattr(chain, "_ask_entry", fake_ask_entry)
    monkeypatch.setattr("ai.client.deepseek_activo", lambda: True)

    with pytest.raises(AIError) as excinfo:
        await chain.ask([], session=None)  # type: ignore[arg-type]
    assert excinfo.value.kind == "other"


def _make_entry(provider: str):
    from ai.client import AIEntry

    return AIEntry(
        provider=provider,
        base_url="https://example.invalid",
        api_key="test-key",
        model="test-model",
    )


# Importar aquí para no romper el orden de los tests.
from ai.client import _RateLimited, _TransientError  # noqa: E402
