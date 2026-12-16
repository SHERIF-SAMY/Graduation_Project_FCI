import asyncio
import time
import hashlib

from agents.intent_agent import aclassify_intent
from agents.entity_extractor import aextract_entities
from agents.sql_builder import build_sql
from sql.executor import execute_query
from ranking.ranker import rank_products
from agents.response_generator import agenerate_response
from cache.query_cache import get_cached, set_cache
from formatter.response_formatter import format_chat_response
from memory.session_store import (
    get_history, add_turn, get_booking_context, get_ui_history,
    save_last_products, get_last_products, clear_last_products
)
from agents.rental_booking_agent import handle_booking_flow
from agents.platform_knowledge import aanswer_platform_question
from observability.tracing import observe, span, trace_attributes, update_current

# Intents that should trigger a product search in the database
SEARCH_INTENTS = {"search", "filter", "recommend"}
BOOKING_INTENTS = {"book_initiate", "book_continue", "book_confirm", "book_cancel", "view_orders"}


# capture_input=False: the arguments include the user's auth token, which must not leave the server
@observe(name="chat_request", capture_input=False, capture_output=False)
async def run_chat_pipeline(query: str, session_id: str = "default", user_id: str = None, auth_token: str = None) -> dict:
    """One Langfuse trace per message (when tracing is configured), grouped by session and user."""
    with trace_attributes(session_id=session_id, user_id=user_id):
        update_current(input={"query": query})
        result = await _run_chat_pipeline(query, session_id, user_id, auth_token)
        update_current(
            output={"answer": result.get("answer")},
            metadata={"intent": result.get("intent"), "cached": result.get("cached"),
                      "products": len(result.get("products") or [])},
        )
        return result


async def _search_products(entities: dict) -> list:
    """SQL search + ranking, traced as its own step."""
    with span("db_search", input={"entities": entities}) as s:
        sql_query, sql_params = build_sql(entities)
        try:
            raw_products = await asyncio.to_thread(execute_query, sql_query, sql_params)
        except Exception as e:
            print(f"[Orchestrator] SQL Error: {e}")
            raw_products = []
        ranked = rank_products(raw_products, entities)
        s.update(output={"rows": len(raw_products), "top": [p.get("Name") for p in ranked[:5]]})
        return ranked


async def _run_chat_pipeline(query: str, session_id: str, user_id: str, auth_token: str) -> dict:
    start_time = time.perf_counter()

    # 1. Retrieve conversation history for this session (needed for context-aware cache key)
    chat_history = get_history(session_id)

    # 2. Cache check (session-aware and history-aware key)
    # Skip cache if the session has an active booking/cancel flow
    # to avoid stale cached responses being returned for stateful interactions.
    booking_ctx = get_booking_context(session_id)
    is_active_booking = booking_ctx.state not in ("IDLE", "CONFIRMED", "CANCELLED")

    # Generate history hash to make the cache key sensitive to conversation context
    history_str = "".join([f"{type(m).__name__}:{m.content}" for m in chat_history])
    history_hash = hashlib.md5(history_str.encode("utf-8")).hexdigest()
    cache_key = hashlib.md5(f"{session_id}:{history_hash}:{query}".encode("utf-8")).hexdigest()

    if not is_active_booking:
        cached = get_cached(cache_key)
        if cached:
            cached["cached"] = True
            cached["latency_ms"] = int((time.perf_counter() - start_time) * 1000)
            # ✅ FIX: Always add to history even for cached responses,
            # otherwise the model loses track of prior user messages.
            cached_answer = cached.get("answer", "")  # key is "answer" per format_chat_response
            add_turn(session_id, query, cached_answer, response_dict=cached.copy())
            return cached

    # 4. Intent + context-aware entity extraction, concurrently.
    # ainvoke + gather: total = the slower call, and the event loop stays free for
    # other users while Groq answers (the old RunnableParallel.invoke() blocked it).
    intent_result, entities = await asyncio.gather(
        aclassify_intent(query, booking_ctx.state),
        aextract_entities(query, chat_history),
    )
    intent = intent_result.get("intent", "search")

    # 5. Routing based on intent and state
    booking_action = None

    # Escape hatch: if user sends a non-booking intent while stuck in a booking state,
    # reset the booking context so they're not trapped forever.
    ESCAPE_INTENTS = {"greet", "search", "filter", "recommend", "question", "platform_question", "out_of_scope"}
    if booking_ctx.state not in ("IDLE", "CONFIRMED", "CANCELLED") and intent in ESCAPE_INTENTS:
        from memory.session_store import reset_booking_context
        reset_booking_context(session_id)
        booking_ctx = get_booking_context(session_id)  # refresh to IDLE

    if intent in BOOKING_INTENTS or booking_ctx.state not in ("IDLE", "CONFIRMED", "CANCELLED"):
        # First, run a DB search if we are initiating booking and we need product context
        if intent == "book_initiate" and booking_ctx.state == "IDLE":
            stored_products = get_last_products(session_id)
            if stored_products:
                ranked_products = stored_products
            else:
                ranked_products = await _search_products(entities)
        else:
            ranked_products = [] # Context already holds product, or we don't need a DB search

        booking_result = await handle_booking_flow(
            session_id=session_id,
            user_query=query,
            intent=intent,
            search_entities=entities,
            products=ranked_products,
            user_id=user_id,
            auth_token=auth_token,
            chat_history=chat_history
        )
        final_answer = booking_result["agent_message"]
        _state_to_input = {
            "AWAITING_DATES": "dates",
            "AWAITING_DELIVERY_METHOD": "delivery",
            "AWAITING_ADDRESS": "address",
            "AWAITING_CONFIRMATION": "confirmation",
        }
        booking_action = {
            "state": booking_result["state"],
            "order_id": booking_result["order_id"],
            "requires_input": _state_to_input.get(booking_result["state"]),
            "summary": booking_result["summary"],
            "orders": booking_result.get("orders")
        }
        
        # Clear products if state ends up in confirmed or cancelled
        if booking_result["state"] in ("CONFIRMED", "CANCELLED"):
            clear_last_products(session_id)
        
    elif intent == "platform_question":
        ranked_products = []
        final_answer = await aanswer_platform_question(query, chat_history=chat_history)
    elif intent in SEARCH_INTENTS:
        ranked_products = await _search_products(entities)
        save_last_products(session_id, ranked_products)
        final_answer = await agenerate_response(query, intent, ranked_products, chat_history=chat_history)
    else:
        ranked_products = []
        final_answer = await agenerate_response(query, intent, ranked_products, chat_history=chat_history)

    latency_ms = int((time.perf_counter() - start_time) * 1000)

    # 6. Format into response schema
    response_dict = format_chat_response(
        final_answer, 
        intent, 
        ranked_products, 
        latency_ms, 
        cached=False,
        booking_action=booking_action
    )

    # 7. Save this turn to session memory (after response_dict is built so we can store it for UI)
    add_turn(session_id, query, final_answer, response_dict=response_dict.copy())

    # 8. Cache (only for pure search responses, never for booking/cancel flows)
    if booking_action is None:
        set_cache(cache_key, response_dict.copy())
    return response_dict
