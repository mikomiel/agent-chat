"""Which session a tool call of the HTTP service names.

One connection key can serve many live sessions, so a call can name its own: in the header
`Agent-Chat-Native-Session`, in the `params._meta` that its harness sets, or in the tool argument `session`. The name
selects among the live sessions of the bearer and proves nothing. It goes to the service in the header, and to no log
or metric. The stdio mode has one session and none of this.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote, unquote

from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools.base import Tool
from fastmcp.utilities.versions import VersionSpec

from ..cli import HintedError
from ..protocol import NATIVE_SESSION_HEADER, connection_key_digest

ARGUMENT = "session"
SCHEMA = {
    "type": "string",
    "description": "Native session ID of the calling session. The harness normally fills it; omit it when unknown.",
}
# The fields that a harness with an integration package is known to send, with the ID that the package registers.
# Codex sends both of its fields: `sessionId` is the root session, also in a call of a subagent, and `threadId` is the
# calling thread. So a call of a subagent names two sessions and is refused. The two fields of Antigravity work in the
# same way: they are equal, except in a call of a subagent.
META_FIELDS = (
    "sessionId", "threadId", "ai.opencode/sessionID",
    "antigravity.google/conversation_id", "antigravity.google/root_conversation_id",
)

# What the `_meta` fields and the argument of the current call hold, unchecked, each with the name of its source.
_named: ContextVar[tuple[tuple[str, Any], ...]] = ContextVar("agent_chat_mcp_named_sessions", default=())


def native_session(token: str, require_session: bool) -> str | None:
    """The session that the current call names, as the value of the header to the service, or None."""
    header = get_http_headers().get(NATIVE_SESSION_HEADER.lower())
    named = _named.get()
    if header is not None:
        # A native session ID has at most 256 characters, each at most 4 bytes of UTF-8 and so 12 characters here.
        if re.fullmatch(r"[!-~]{1,3072}", header) is None:
            raise HintedError(
                "INVALID_REQUEST", f"the {NATIVE_SESSION_HEADER} header must be a percent-encoded native session ID"
            )
        named += ((f"the {NATIVE_SESSION_HEADER} header", unquote(header, errors="surrogateescape")),)
    names = set()
    for source, name in named:
        if not isinstance(name, str) or re.fullmatch(r"[^\x00-\x1f\x7f\ud800-\udfff]{1,256}", name) is None:
            raise HintedError(
                "INVALID_REQUEST",
                f"{source} must be a native session ID, 1 to 256 characters without control characters",
            )
        names.add(name)
    if len(names) > 1:
        raise HintedError(
            "SESSION_MISMATCH",
            "the header, the _meta fields and the session argument of this call name different sessions; a subagent "
            "cannot act as the session that started it",
        )
    # An instance token names its session itself.
    if not names and require_session and connection_key_digest(token) is not None:
        raise HintedError(
            "SESSION_REQUIRED",
            "each call must name its session here; pass the native_session_id of this session's own binding as "
            "session, or continue without chat",
        )
    if header is not None:
        return header
    return quote(names.pop(), safe="") if names else None


def _with_argument(tool: Tool) -> Tool:
    properties = {**tool.parameters.get("properties", {}), ARGUMENT: SCHEMA}
    return tool.model_copy(update={"parameters": {**tool.parameters, "properties": properties}})


class SessionArgument(Transform):
    """Declare the argument `session` on each tool. `NamedSession` takes it out of a call again."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [_with_argument(tool) for tool in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return None if tool is None else _with_argument(tool)


class NamedSession(Middleware):
    """Keep what a tool call names as its session for the time of the call, and hide the argument from the tool."""

    async def on_call_tool(self, context, call_next):
        # `context.message` does not hold the `_meta` of the request.
        meta = context.fastmcp_context.request_context.meta or {}
        named = [(f"the _meta field {field}", meta[field]) for field in META_FIELDS if field in meta]
        arguments = dict(context.message.arguments or {})
        if ARGUMENT in arguments:
            named.append((ARGUMENT, arguments.pop(ARGUMENT)))
        reset = _named.set(tuple(named))
        try:
            message = context.message.model_copy(update={"arguments": arguments})
            return await call_next(context.copy(message=message))
        finally:
            _named.reset(reset)
