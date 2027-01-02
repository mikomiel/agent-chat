"""The wire rules, limits and error codes that a client process needs, on the standard library alone.

A session can run a thin MCP client (`agent_chat.mcp.thin`) for its whole life, so that process must not load a
third-party module: this module imports none, and a test pins that. `agent_chat.models` re-exports these names and its
pydantic models apply the same rules and constants, so each rule is written once. The server stays the authority. A
value that breaks a rule here raises ValueError or TypeError.
"""

import errno
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, get_args
from uuid import UUID

BIDI_CONTROLS = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))

# The name of an agent's harness, for re.fullmatch. The constraint `principal_shape` holds the same pattern.
HARNESS_PATTERN = r"^[a-z][a-z0-9-]{0,31}$"
NativeState = Literal["idle", "busy", "unknown"]

# An instance is online while its last heartbeat is younger than this.
LEASE_SECONDS = 90
# PostgreSQL session lock limit and claim margin shared across server, HTTP client, worker, and thin MCP client.
# The server admits a claim for up to LOCK_TIMEOUT_MS / 1000 - REQUEST_MARGIN_SECONDS (2.25 s); client and worker
# request steps use CLIENT_STEP_SECONDS (3.0 s) so an admitted claim does not race client abort.
LOCK_TIMEOUT_MS = 3000
REQUEST_MARGIN_SECONDS = 0.75
CLIENT_STEP_SECONDS = LOCK_TIMEOUT_MS / 1000
NATIVE_SESSION_ID_LENGTH = 256
NATIVE_SESSION_ID_PATTERN = r"^[^\x00-\x1f\x7f]+$"
METADATA_LENGTH = 128
# The adapter core rejoins a lapsed instance only for these worker codes.
REJOIN_CODES = frozenset({"STALE_INSTANCE", "SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"})
# Only a join may retry these: another instance holds the session, or the principal
# has no free place. Both end by themselves.
JOIN_REJOIN_CODES = frozenset({"BINDING_CONFLICT", "INSTANCE_LIMIT"})
REJOIN_BACKOFF_BASE_S = 5.0
REJOIN_BACKOFF_CAP_S = 120.0
REJOIN_JITTER_MIN = 0.5
# One episode may run this long, and a session may complete this many rejoins in the budget window.
REJOIN_EPISODE_S = 7200.0
REJOIN_PER_HOUR = 3
REJOIN_BUDGET_WINDOW_S = 3600.0
# The most messages one claim names.
CLAIM_LIMIT = 16
# Undelivered sender receipts one feed read returns, and the most one delivered mark names.
RECEIPT_FEED_LIMIT = 50
# Every outcome and the reasons it may carry; the only vocabulary a settlement is checked against.
DELIVERY_REASONS: dict[str, frozenset[str | None]] = {
    "handed": frozenset({None}),
    "failed": frozenset({"native_unavailable"}),
    "deferred": frozenset({"busy", "muted", "stopped", "plan", "unknown", "offline", "stale_binding"}),
    "uncertain": frozenset({"transport_ambiguous"}),
}


def check_native_session_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > NATIVE_SESSION_ID_LENGTH
        or re.fullmatch(NATIVE_SESSION_ID_PATTERN, value) is None
    ):
        raise ValueError("invalid native_session_id")
    value.encode("utf-8")
    # Bidirectional controls would let a stored label visually reorder the flags rendered beside it.
    if BIDI_CONTROLS.intersection(value):
        raise ValueError("native_session_id must not contain bidirectional controls")
    return value


def check_metadata(value: Any) -> str:
    """A session title or model name."""
    if (not isinstance(value, str) or len(value) > METADATA_LENGTH
            or not value.strip() or value != value.strip() or len(value.encode("utf-8")) > 512
            or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)
            or (BIDI_CONTROLS | frozenset("\u061c\u200e\u200f\u2028\u2029")).intersection(value)):
        raise ValueError("invalid session metadata")
    return value


def check_uuid(value: Any) -> UUID:
    """A UUID, or its text with or without hyphens. `UUID` alone also takes text such as `+` signs or stray hyphens."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        result = UUID(value)
        if value.lower() in (str(result), result.hex):
            return result
    raise ValueError("invalid UUID")


def unique_ids(values: Iterable[UUID]) -> tuple[UUID, ...]:
    return tuple(sorted(set(values)))


def _ids(values: Any, limit: int) -> tuple[UUID, ...]:
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= limit:
        raise ValueError("invalid ID list")
    return unique_ids(map(check_uuid, values))


def check_result(outcome: Any, reason: Any) -> None:
    if reason not in DELIVERY_REASONS.get(outcome, frozenset()):
        raise ValueError("delivery outcome and reason must be a known pair")


def check_heartbeat(value: Any) -> dict[str, Any]:
    """The JSON object of one heartbeat, unchanged: an omitted title or model keeps the stored one, null clears it."""
    required = {"native_state", "stopped", "plan_mode"}
    if not isinstance(value, dict) or not required <= set(value) <= required | {"title", "model", "wake_ready"}:
        raise ValueError("invalid heartbeat fields")
    if (
        value["native_state"] not in get_args(NativeState)
        or type(value["stopped"]) is not bool
        or type(value["plan_mode"]) is not bool
    ):
        raise ValueError("invalid native state")
    if "wake_ready" in value and value["wake_ready"] is not None and type(value["wake_ready"]) is not bool:
        raise ValueError("invalid wake_ready")
    for name in ("title", "model"):
        if value.get(name) is not None:
            check_metadata(value[name])
    return value


@dataclass(frozen=True)
class DeliveryClaim:
    messages: tuple[UUID, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "messages", _ids(self.messages, CLAIM_LIMIT))


@dataclass(frozen=True)
class ReceiptDelivery:
    receipts: tuple[UUID, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipts", _ids(self.receipts, RECEIPT_FEED_LIMIT))


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str
    reason: str | None = None

    def __post_init__(self) -> None:
        check_result(self.outcome, self.reason)


HTTP_ERROR_STATUS = {
    "UNAUTHENTICATED": 401,
    "SESSION_FORBIDDEN": 403,
    "CSRF_FORBIDDEN": 403,
    "LOGIN_RATE_LIMITED": 429,
    "ROOM_FORBIDDEN": 403,
    "STATE_KEY_FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "BINDING_CONFLICT": 409,
    "ROOM_CONFLICT": 409,
    "ROLE_CONFLICT": 409,
    "STALE_INSTANCE": 409,
    # A connection key with no live instance, and one that does not name exactly one. Not 401: the key is well formed,
    # and an MCP client drops a server that answers 401.
    "NOT_JOINED": 409,
    "AMBIGUOUS_CONNECTION": 409,
    "IDEMPOTENCY_CONFLICT": 409,
    "CONSULTATION_LIMIT": 409,
    "DELIVERY_DISABLED": 403,
    "DELIVERY_BLOCKED": 409,
    "DELIVERY_INELIGIBLE": 409,
    "DELIVERY_IN_FLIGHT": 409,
    "DELIVERY_BATCH_CONFLICT": 409,
    "DELIVERY_CLOSED": 409,
    "DELIVERY_EXHAUSTED": 409,
    "DELIVERY_BACKOFF": 409,
    "WAKE_LIMIT": 429,
    "INSTANCE_LIMIT": 429,
    "REGISTRATION_LIMIT": 429,
    "PUBLICATION_LIMIT": 429,
    "MESSAGE_EXPIRED": 410,
    "CURSOR_EXPIRED": 410,
    "INVALID_REQUEST": 422,
    "INVALID_RECIPIENT": 422,
    "INVALID_CURSOR": 422,
}


def closed_windows_pipe(error: OSError) -> bool:
    """Whether a failed write on Windows means that nobody reads the pipe. Python can give EINVAL for that instead of
    a `BrokenPipeError` (https://github.com/python/cpython/issues/79935)."""
    return sys.platform == "win32" and error.errno == errno.EINVAL


class ChatError(Exception):
    """A failure with a stable code.

    `unanswered` is True only when the request got no status or a 5xx. The client has no status when the connection
    failed before the status line and headers were read, or ended before a three-digit status code. The request may
    or may not have been applied. Only the HTTP client sets it. A reply below 500 leaves it False even when the
    client cannot accept it, such as a redirect, a body that is not the service's or is cut, and so does a reply the
    parser rejects (a bad status line, too many headers).

    `log_fields` is what the server's log line adds for this refusal: identifiers and limits, never request content.
    No response carries it.
    """

    def __init__(self, code: str, *, unanswered: bool = False, log_fields: str = ""):
        super().__init__(code)
        self.log_fields = log_fields
        self.code = code
        self.unanswered = unanswered


class HintedError(ChatError):
    """A refusal with a fixed, value-free `hint`: it may name flags, commands and rules, never a supplied value."""

    def __init__(self, code: str, hint: str) -> None:
        super().__init__(code)
        self.hint = hint
