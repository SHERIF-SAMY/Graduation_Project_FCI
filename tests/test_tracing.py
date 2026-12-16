"""Langfuse tracing: one trace per message, steps nested inside, and the auth token never exported.

No network: spans go to an in-memory exporter instead of a Langfuse server, the LLM is the
fixed-latency fake from benchmarks/fake_llm.py, and the DB call is faked.
"""
import asyncio
import json
import os
import uuid

os.environ.setdefault("GROQ_API_KEY", "test-key")  # agents build LLM clients at import time
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

import pytest
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from benchmarks import fake_llm
from observability import tracing
from pipeline import orchestrator

TOKEN = "secret-jwt-token-do-not-export"
ROWS = [{"Id": 1, "Name": "Canon EOS 250D", "CategoryName": "Cameras", "Brand": "Canon", "Condition": 1,
         "PricePerDay": 300, "LocationArea": "Cairo", "RentalGuarantee": 1, "Status": 1}]


async def _instant(seconds):
    return None


@pytest.fixture(scope="module")
def langfuse_client():
    """One client for the module: Langfuse keeps a single client per public key per process."""
    from langfuse import Langfuse

    exporter = InMemorySpanExporter()
    client = Langfuse(public_key="pk-lf-test", secret_key="sk-lf-test", base_url="http://localhost:9",
                      span_exporter=exporter)
    yield client, exporter
    client.shutdown()


@pytest.fixture
def exported_spans(monkeypatch, langfuse_client):
    """Turns tracing on; spans stay in memory instead of going to a Langfuse server."""
    client, exporter = langfuse_client
    exporter.clear()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    for cls in (ChatGroq, ChatGoogleGenerativeAI):
        monkeypatch.setattr(cls, "_generate", fake_llm._generate)
        monkeypatch.setattr(cls, "_agenerate", fake_llm._agenerate)
    monkeypatch.setattr(fake_llm, "LATENCY_S", {k: 0 for k in fake_llm.LATENCY_S})
    monkeypatch.setattr(orchestrator, "execute_query", lambda sql, params: ROWS)

    def collect():
        client.flush()
        return exporter.get_finished_spans()

    yield collect


def test_chat_message_is_one_trace_without_the_token(exported_spans):
    session = f"trace_{uuid.uuid4().hex[:8]}"
    result = asyncio.run(orchestrator.run_chat_pipeline("عايز كاميرا", session_id=session,
                                                        user_id="user_42", auth_token=TOKEN))
    assert result["answer"]

    spans = exported_spans()
    names = [s.name for s in spans]
    for step in ("chat_request", "intent_agent", "entity_extractor", "db_search", "response_generator"):
        assert step in names, f"missing span {step}: {names}"

    root = next(s for s in spans if s.name == "chat_request")
    assert {s.context.trace_id for s in spans} == {root.context.trace_id}, "steps must nest under one trace"

    root_attrs = {k: str(v) for k, v in root.attributes.items()}
    assert session in root_attrs.values(), "trace must carry the session id"
    assert "user_42" in root_attrs.values(), "trace must carry the user id"
    assert json.loads(root_attrs["langfuse.observation.input"]) == {"query": "عايز كاميرا"}  # query only, no token

    leaked = [(s.name, k) for s in spans for k, v in s.attributes.items() if TOKEN in str(v)]
    assert not leaked, f"auth token exported in: {leaked}"


def test_tracing_is_off_without_keys(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert not tracing.enabled()
    assert tracing.run_config("x") == {"run_name": "x"}


def test_booking_flow_span_has_no_token(exported_spans):
    from agents.rental_booking_agent import handle_booking_flow
    from memory.session_store import reset_booking_context, update_booking_context

    session = f"trace_book_{uuid.uuid4().hex[:8]}"
    reset_booking_context(session)
    update_booking_context(session, state="AWAITING_CONFIRMATION", product_id=1, product_name="Test Camera")
    res = asyncio.run(handle_booking_flow(session_id=session, user_query="لا الغي", intent="book_cancel",
                                          search_entities={}, products=[], user_id="user_42", auth_token=TOKEN))
    assert res["state"] == "CANCELLED"

    spans = exported_spans()
    assert "booking_flow" in [s.name for s in spans]
    leaked = [(s.name, k) for s in spans for k, v in s.attributes.items() if TOKEN in str(v)]
    assert not leaked, f"auth token exported in: {leaked}"
