"""KMS audit trail (``knowledge_audit_logs``).

Reuses the Stage 2 rule that credentials never reach audit rows (``audit.service``'s
forbidden keys) and adds content keys: audit rows record *that* content changed, never the
content itself, so extracted document text and chunk text are never duplicated into logs.
"""

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.logging import request_id_ctx
from app.modules.audit.service import _FORBIDDEN_DETAIL_KEYS
from app.modules.knowledge.constants import AuditEntity
from app.modules.knowledge.models import KnowledgeAuditLog

logger = logging.getLogger("app.audit.knowledge")

_CONTENT_KEYS = frozenset({"content", "text", "extracted_text", "chunk_text", "transcript", "body", "raw"})
REDACTED_KEYS = _FORBIDDEN_DETAIL_KEYS | _CONTENT_KEYS
_MAX_VALUE_LENGTH = 500


def redact(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop forbidden keys (recursively) and truncate long strings."""
    if values is None:
        return None
    safe: dict[str, Any] = {}
    for key, value in values.items():
        if key.lower() in REDACTED_KEYS:
            continue
        if isinstance(value, dict):
            safe[key] = redact(value)
        elif isinstance(value, str) and len(value) > _MAX_VALUE_LENGTH:
            safe[key] = value[:_MAX_VALUE_LENGTH] + "…"
        elif isinstance(value, uuid.UUID):
            safe[key] = str(value)
        elif isinstance(value, datetime):
            safe[key] = value.isoformat()
        else:
            safe[key] = value
    return safe


def record_knowledge_event(
    session: AsyncSession,
    action: str,
    entity_type: AuditEntity,
    entity_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None,
    client: ClientInfo | None = None,
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
) -> None:
    """Add an audit row to the caller's transaction (committed or rolled back with it)."""
    session.add(
        KnowledgeAuditLog(
            action=action,
            entity_type=entity_type.value,
            entity_id=entity_id,
            actor_id=actor_id,
            old_values=redact(old_values),
            new_values=redact(new_values),
            ip_address=client.ip_address if client else None,
            user_agent=client.user_agent if client else None,
            request_id=request_id_ctx.get(),
        )
    )
    logger.info("knowledge audit %s %s=%s actor=%s", action, entity_type.value, entity_id, actor_id)
