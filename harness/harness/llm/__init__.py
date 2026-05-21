"""LLM subsystem — OpenAI-compatible client with retry + lazy SDK import."""

from harness.llm.client import LLMClient, classify_error, jittered_backoff

__all__ = [
    "LLMClient",
    "classify_error",
    "jittered_backoff",
]
