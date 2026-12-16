"""Optional Langfuse tracing for the chat pipeline.

Off unless LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set (LANGFUSE_BASE_URL picks the
region or a self-hosted server; LANGFUSE_TRACING_ENABLED=false turns it off). Without keys every
helper here is a no-op, so the app, the tests and the evaluation run exactly as before.

What a /chat request looks like in Langfuse:
    chat_request (session_id, user_id, intent tag)
      intent_agent      -> LLM generation
      entity_extractor  -> LLM generation
      db_search         (entities in, product count out)
      booking_flow      -> booking_entity_extractor -> LLM generation
      response_generator / platform_faq -> LLM generation

Never sent: the auth token. Functions that receive it are traced with capture_input=False.
"""
import functools
import os
from contextlib import contextmanager

from dotenv import load_dotenv

load_dotenv()


def enabled() -> bool:
    """Read on every call, so the keys can be set after import (tests do this)."""
    if os.environ.get("LANGFUSE_TRACING_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        return False
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def run_config(name: str) -> dict:
    """LangChain config for one chain call: a readable run name plus the Langfuse handler.
    Created per call; it attaches to whatever span is current, so calls nest under their request."""
    if not enabled():
        return {"run_name": name}
    from langfuse.langchain import CallbackHandler

    return {"run_name": name, "callbacks": [CallbackHandler()]}


def observe(name: str, capture_input: bool = True, capture_output: bool = True):
    """Async-function decorator: a Langfuse span when tracing is on, a plain call when it is off."""

    def decorator(fn):
        traced = None

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            nonlocal traced
            if not enabled():
                return await fn(*args, **kwargs)
            if traced is None:
                from langfuse import observe as lf_observe

                traced = lf_observe(name=name, capture_input=capture_input, capture_output=capture_output)(fn)
            return await traced(*args, **kwargs)

        return wrapper

    return decorator


@contextmanager
def trace_attributes(**attributes):
    """Sets user_id / session_id / tags on the current trace and everything created inside."""
    if not enabled():
        yield
        return
    from langfuse import propagate_attributes

    clean = {k: v for k, v in attributes.items() if v is not None}
    with propagate_attributes(**clean):
        yield


@contextmanager
def span(name: str, input=None):
    """A child span for a non-LLM step (e.g. the DB search). Yields an object with .update(output=...)."""
    if not enabled():
        yield _NoSpan()
        return
    from langfuse import get_client

    with get_client().start_as_current_observation(name=name, as_type="span", input=input) as obs:
        yield obs


def update_current(**fields) -> None:
    """Sets input/output/metadata on the span currently being traced."""
    if enabled():
        from langfuse import get_client

        get_client().update_current_span(**fields)


def flush() -> None:
    """Sends buffered spans (call on shutdown; spans are exported in the background otherwise)."""
    if enabled():
        from langfuse import get_client

        get_client().flush()


class _NoSpan:
    def update(self, **kwargs):
        pass
