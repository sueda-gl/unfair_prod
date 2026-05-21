"""Context-compression subsystem.

Vendored from Hermes' ``context_compressor.py`` /
``conversation_compression.py`` / ``model_metadata.py`` / ``redact.py``.
See ``docs/HERMES_MAPPING.md`` for the file-by-file lineage and
``compressor.py`` for the load-bearing class.

Public surface:
  - :class:`ContextCompressor` — the engine. One per
    :class:`harness.loop.runtime.AgentRuntime`.
  - :data:`SUMMARY_PREFIX` — the canonical handoff prefix the model is
    trained to recognise. Vendored verbatim.
  - :func:`build_aux_call_llm` — builds the cheap-summary LLM callable
    against the ``LLM_AUX_*`` env vars (falls back to the main config).
  - :func:`redact_sensitive_text` — secret scrubber, called along the
    summary path.
  - Token estimation helpers from :mod:`.model_metadata`.
"""

from harness.compression.aux_llm import build_aux_call_llm
from harness.compression.compressor import (
    LEGACY_SUMMARY_PREFIX,
    SUMMARY_PREFIX,
    ContextCompressor,
)
from harness.compression.model_metadata import (
    MINIMUM_CONTEXT_LENGTH,
    estimate_messages_tokens_rough,
    get_model_context_length,
)
from harness.compression.redact import redact_sensitive_text

__all__ = [
    "ContextCompressor",
    "SUMMARY_PREFIX",
    "LEGACY_SUMMARY_PREFIX",
    "MINIMUM_CONTEXT_LENGTH",
    "build_aux_call_llm",
    "estimate_messages_tokens_rough",
    "get_model_context_length",
    "redact_sensitive_text",
]
