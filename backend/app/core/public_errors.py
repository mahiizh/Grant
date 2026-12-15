"""Stable, non-sensitive error payloads for API and SSE responses.

Exception strings may contain SQL, filesystem paths, or credentials. They are
logged server-side with a trace ID, while clients receive only a stable code.
"""

from __future__ import annotations

import logging
import uuid
from enum import StrEnum
from typing import Any

PUBLIC_ERROR_MESSAGE = "The request could not be completed."


class PublicErrorCode(StrEnum):
    INTERNAL_ERROR = "internal_error"
    ASK_BUDGET_EXCEEDED = "ask_budget_exceeded"


def public_error_payload(code: PublicErrorCode) -> dict[str, Any]:
    """Return the only error shape safe to send to a client."""
    return {"code": code.value, "message": PUBLIC_ERROR_MESSAGE}


def new_error_trace_id() -> str:
    """Correlate a sanitized client error with the server-side log entry."""
    return f"tr-{uuid.uuid4().hex[:8]}"


def log_server_error(
    logger: logging.Logger,
    exc: BaseException,
    *,
    operation: str,
    trace_id: str,
) -> None:
    """Log the raw exception and trace ID; never put either in a response."""
    logger.exception("%s failed trace_id=%s error=%s", operation, trace_id, exc)
