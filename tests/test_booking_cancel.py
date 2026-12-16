"""Saying "no / cancel" in the middle of a booking must cancel that booking.

Before the fix, book_cancel was always treated as "cancel one of my past orders":
the agent called the orders API and never cancelled the booking in progress.
No Groq and no network: the extractor and the orders API are faked.
"""
import asyncio
import os

os.environ.setdefault("GROQ_API_KEY", "test-key")  # agents build LLM clients at import time
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

import pytest

from agents import rental_booking_agent as agent
from memory.session_store import get_booking_context, reset_booking_context, update_booking_context


async def _no_entities(query, chat_history=None):
    return {"confirmed": None}


async def _orders_api_must_not_be_called(*args, **kwargs):
    raise AssertionError("cancelling an in-progress booking must not look up past orders")


@pytest.mark.parametrize("state", ["AWAITING_DATES", "AWAITING_DELIVERY_METHOD", "AWAITING_CONFIRMATION"])
def test_cancel_during_booking_cancels_it(monkeypatch, state):
    session = f"cancel_{state}"
    reset_booking_context(session)
    update_booking_context(session, state=state, product_id=1, product_name="Test Camera", price_per_day=100)
    monkeypatch.setattr(agent, "aextract_booking_entities", _no_entities)
    monkeypatch.setattr("agents.net_api_proxy.get_my_orders", _orders_api_must_not_be_called)

    res = asyncio.run(agent.handle_booking_flow(
        session_id=session, user_query="لا الغي", intent="book_cancel", search_entities={},
        products=[], user_id="user_1", auth_token="token",
    ))

    assert res["state"] == "CANCELLED"
    assert get_booking_context(session).state == "IDLE"


def test_cancel_with_order_number_still_asks_to_confirm(monkeypatch):
    session = "cancel_order_40"
    reset_booking_context(session)
    monkeypatch.setattr(agent, "aextract_booking_entities", _no_entities)

    res = asyncio.run(agent.handle_booking_flow(
        session_id=session, user_query="عايز الغي اوردر 40", intent="book_cancel", search_entities={},
        products=[], user_id="user_1", auth_token="token",
    ))

    assert res["state"] == "AWAITING_CANCEL_CONFIRM"
    assert get_booking_context(session).pending_cancel_order_id == 40
