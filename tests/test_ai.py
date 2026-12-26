import httpx
import pytest

from app import support


@pytest.mark.asyncio
async def test_model_cannot_choose_order_or_supply_facts(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test")

    async def answer(self, url, **kw):
        assert kw["json"]["tool_choice"] == "required"
        tools = [
            {"function": {"name": "get_payment_status", "arguments": "wrong_order"}},
            {"function": {"name": "overwrite_order", "arguments": "DELIVERED"}},
        ]
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": "DELIVERED", "tool_calls": tools}}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", answer)
    selected, mode = await support.select_tools("Where is my order?")
    assert (
        mode == "model" and "get_payment_status" in selected and "overwrite_order" not in selected
    )

    async def offline(*a, **kw):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.AsyncClient, "post", offline)
    selected, mode = await support.select_tools("Why is my order late?")
    assert mode == "local" and "classify_delay_reason" in selected
