"""Context assembly (Stage 3.8.5): authorised retrieval results -> untrusted, budgeted context.

Internal service only (no endpoint): the future agent orchestration calls
``retrieval.search.search`` and then ``assemble_context``. See ``builder`` for the steps.
"""

from app.modules.rag.context.builder import (
    ContextAssemblyError,
    InvalidRetrievalResultError,
    assemble_context,
    context_token_limit,
)
from app.modules.rag.context.models import (
    CONTEXT_VERSION,
    AssembledContext,
    ContextSegment,
    ContextStatus,
    ExclusionReason,
)

__all__ = [
    "CONTEXT_VERSION",
    "AssembledContext",
    "ContextAssemblyError",
    "ContextSegment",
    "ContextStatus",
    "ExclusionReason",
    "InvalidRetrievalResultError",
    "assemble_context",
    "context_token_limit",
]
