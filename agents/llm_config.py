"""Single place for the LLM provider and model names, so a switch is a one-line change in .env.

LLM_PROVIDER picks who serves every agent:
  gemini (default): Google Gemini, needs GOOGLE_API_KEY
  groq:             Groq (gpt-oss), needs GROQ_API_KEY. Kept for switching back:
                    its free tier allows only 100 requests per model per day.

Override the models with FAST_MODEL / SMART_MODEL (or GROQ_FAST_MODEL / GROQ_SMART_MODEL for Groq).
Groq removed llama-3.1-8b-instant and llama-3.3-70b-versatile, and Google removed
gemini-2.5-flash / gemini-2.5-pro for new users: both returned 404.
"""
import os

from dotenv import load_dotenv

load_dotenv()

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()

_DEFAULT_MODELS = {
    #          fast: intent, entities, FAQ    smart: final answers, explanations
    "gemini": ("gemini-3.5-flash-lite",       "gemini-3.8-flash"),
    "groq":   ("openai/gpt-oss-20b",          "openai/gpt-oss-120b"),
}
if LLM_PROVIDER not in _DEFAULT_MODELS:
    raise ValueError(f"LLM_PROVIDER must be one of {sorted(_DEFAULT_MODELS)}, got {LLM_PROVIDER!r}")

if LLM_PROVIDER == "groq":
    FAST_MODEL = os.environ.get("GROQ_FAST_MODEL", _DEFAULT_MODELS["groq"][0])
    SMART_MODEL = os.environ.get("GROQ_SMART_MODEL", _DEFAULT_MODELS["groq"][1])
else:
    FAST_MODEL = os.environ.get("FAST_MODEL", _DEFAULT_MODELS["gemini"][0])
    SMART_MODEL = os.environ.get("SMART_MODEL", _DEFAULT_MODELS["gemini"][1])

# Gemini 3.x models "think" before answering. Low thinking keeps answers ~1.5 s instead of ~5 s
# (measured on gemini-3.8-flash), like reasoning_effort="low" for gpt-oss on Groq.
GEMINI_THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "low")
# Settings that change model output; the evaluation puts this in its cache keys
LLM_TUNING = "reasoning=low" if LLM_PROVIDER == "groq" else f"thinking={GEMINI_THINKING_LEVEL}"


def make_llm(model: str, temperature: float = 0):
    """Returns a LangChain chat model for the configured provider (same interface for both)."""
    if LLM_PROVIDER == "groq":
        from langchain_groq import ChatGroq

        extra = {}
        if model.startswith("openai/gpt-oss"):
            extra["reasoning_effort"] = "low"  # short hidden reasoning keeps latency low
        return ChatGroq(
            model=model,
            temperature=temperature,
            api_key=os.environ.get("GROQ_API_KEY"),
            **extra,
        )

    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=model,
        temperature=temperature,
        google_api_key=os.environ.get("GOOGLE_API_KEY"),
        thinking_level=GEMINI_THINKING_LEVEL,
        max_retries=2,  # the default (6, exponential) hangs for minutes once a quota is used up
    )
