from unittest.mock import AsyncMock, MagicMock

import pytest

from invest_monitor.config import Settings
from invest_monitor.gemini import GeminiChat


async def test_gemini_sends_only_chat_and_keeps_context_per_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        telegram_bot_token="example-telegram-token",
        tinvest_token="example-broker-token",
        allowed_telegram_user_ids={12345678},
        gemini_api_key="example-ai-key",
    )
    reply = MagicMock(status=200)
    reply.json = AsyncMock(
        return_value={"candidates": [{"content": {"parts": [{"text": "Купон — выплата."}]}}]}
    )
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = reply
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr("invest_monitor.gemini.aiohttp.ClientSession", factory)

    first = GeminiChat()
    second = GeminiChat()
    assert await first.answer(settings, "Что такое купон?") == "Купон — выплата."
    request = session.post.call_args.kwargs
    assert request["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "Что такое купон?"}]}
    ]
    assert "tools" not in request["json"]
    assert request["headers"] == {"x-goog-api-key": "example-ai-key"}
    assert not request["allow_redirects"]
    assert len(first.history) == 2 and not second.history
    assert "токен" in await second.answer(settings, "example-broker-token")
    session.post.assert_called_once()


def test_snapshot_contains_class_weights_without_account_metadata() -> None:
    import json
    from zoneinfo import ZoneInfo

    from invest_monitor.gemini import portfolio_context

    snapshot = portfolio_context(
        "2026-12-01T10:00:00+00:00",
        {
            "private-account-id": {
                "account": {"name": "private-account-name"},
                "portfolio": {
                    "totalAmountPortfolio": {"units": 100, "nano": 0, "currency": "rub"},
                    "totalAmountBonds": {"units": 60, "nano": 0, "currency": "rub"},
                    "totalAmountEtf": {"units": 20, "nano": 0, "currency": "rub"},
                },
                "positions": [],
            }
        },
        ZoneInfo("UTC"),
    )
    assert "private-account" not in snapshot
    classes = json.loads(snapshot)["классы_по_валютам"]
    assert classes["Облигации"]["RUB"]["доля_в_капитале_проц"] == "60.00"
    assert classes["Фонды"]["RUB"]["доля_в_капитале_проц"] == "20.00"
    assert not classes["Акции"]
