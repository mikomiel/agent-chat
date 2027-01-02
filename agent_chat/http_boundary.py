"""Bound request bytes before FastAPI parses JSON; never reflect submitted values."""

import asyncio
import logging
import re
from collections.abc import Mapping
from urllib.parse import parse_qsl

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .protocol import CONNECTION_KEY_DIGEST_HEADER, JOIN_NAMES_HEADER, NATIVE_SESSION_HEADER

SECURITY_HEADERS = {
    "cache-control": "no-store",
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; "
        "worker-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
}


LOG = logging.getLogger("agent_chat.api")
UNMATCHED = "unmatched"
# A request that repeats one of these is refused: the framework would read only one of the values.
SINGLE_HEADERS = (
    b"authorization",
    b"cookie",
    b"last-event-id",
    b"idempotency-key",
    b"x-csrf-token",
    b"content-type",
    CONNECTION_KEY_DIGEST_HEADER.lower().encode("ascii"),
    NATIVE_SESSION_HEADER.lower().encode("ascii"),
    JOIN_NAMES_HEADER.lower().encode("ascii"),
)


def log_error(
    level: int, code: str, route: str, status: int, exc: str, *, mid_stream: bool = False, fields: str = ""
) -> None:
    # The one format for every logged error: a fixed vocabulary of four fields. The route is the matched template
    # or UNMATCHED, so a path value, query, body, header and exception message never reach the journal.
    # A failure after the event stream started has no handler to log it: its status is the 200 already sent,
    # and the extra `phase=stream` marks it. `fields` is `ChatError.log_fields`.
    suffix = (" phase=stream" if mid_stream else "") + (f" {fields}" if fields else "")
    LOG.log(level, "code=%s route=%s status=%d exc=%s%s", code, route, status, exc, suffix)


def error_response(code: str, status: int, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": code}}, status_code=status, headers={**(headers or {}), **SECURITY_HEADERS}
    )


async def refuse(code: str, status: int, scope: Scope, receive: Receive, send: Send) -> None:
    # Refused before routing, so there is no route and no exception object.
    log_error(logging.WARNING, code, UNMATCHED, status, "none")
    await error_response(code, status)(scope, receive, send)


class RequestBoundary:
    def __init__(self, app: ASGIApp, public_origin: str | None = None, metrics=None):
        self.app = app
        self.metrics = metrics
        self.public_origin = public_origin.encode("ascii") if public_origin is not None else None

    async def _refuse(self, code: str, status: int, scope: Scope, receive: Receive, send: Send) -> None:
        if self.metrics is not None:
            self.metrics.inc(
                "agent_chat_http_errors_total",
                {"route": UNMATCHED, "status": str(status), "code": code},
            )
        await refuse(code, status, scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = [name.lower() for name, _ in scope["headers"]]
        origins = [value for name, value in scope["headers"] if name.lower() == b"origin"]
        cookie = b"cookie" in headers
        mutation = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        if (
            (origins and (len(origins) != 1 or self.public_origin is None or origins[0] != self.public_origin))
            or (cookie and self.public_origin is None)
            or (mutation and (cookie or scope["path"] == "/v1/login") and origins != [self.public_origin])
        ):
            await self._refuse("SESSION_FORBIDDEN", 403, scope, receive, send)
            return
        if cookie and b"authorization" in headers:
            await self._refuse("UNAUTHENTICATED", 401, scope, receive, send)
            return
        if scope["query_string"]:
            allowed = set()
            if scope["method"] == "GET":
                if scope["path"] == "/v1/events":
                    allowed = {"after"}
                elif scope["path"] == "/v1/rooms":
                    allowed = {"include_sessions", "details", "session_limit"}
                elif re.fullmatch(r"/v1/rooms/[^/]+/history", scope["path"]):
                    allowed = {
                        "after", "before", "limit", "thread_id", "ref_key",
                        "sender_role", "kind", "sender_session_id",
                    }
                elif re.fullmatch(r"/v1/rooms/[^/]+/threads", scope["path"]):
                    allowed = {"status", "ref_only", "before", "limit"}
                elif re.fullmatch(r"/v1/rooms/[^/]+/attention", scope["path"]):
                    allowed = {"after", "limit", "waiting_for"}
                elif re.fullmatch(r"/v1/rooms/[^/]+/state", scope["path"]):
                    allowed = {"ref_key", "after_key", "limit"}
                elif re.fullmatch(r"/v1/rooms/[^/]+/participants", scope["path"]):
                    allowed = {
                        "after_session", "limit", "online",
                        "sort", "harness", "host", "repository", "ref", "q", "fields",
                    }
            elif scope["method"] == "POST" and re.fullmatch(r"/v1/rooms/[^/]+/messages", scope["path"]):
                allowed = {"route_by_ref"}
            try:
                if len(scope["query_string"]) > 4096:
                    raise ValueError
                pairs = parse_qsl(
                    scope["query_string"].decode("ascii"),
                    keep_blank_values=True,
                    strict_parsing=True,
                    errors="strict",
                    # One field per accepted key, so the cap cannot drift below the allowlist above.
                    max_num_fields=max(len(allowed), 1),
                )
                keys = [key for key, _ in pairs]
                if set(keys) - allowed or len(set(keys)) != len(keys):
                    raise ValueError
            except (ValueError, UnicodeError):
                await self._refuse("INVALID_REQUEST", 422, scope, receive, send)
                return
        if any(headers.count(name) > 1 for name in SINGLE_HEADERS):
            await self._refuse("UNAUTHENTICATED", 401, scope, receive, send)
            return
        body = bytearray()
        oversized = False
        try:
            async with asyncio.timeout(5):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > 131072:
                        oversized = True
                        break
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await self._refuse("REQUEST_TIMEOUT", 408, scope, receive, send)
            return
        if oversized:
            await self._refuse("REQUEST_TOO_LARGE", 413, scope, receive, send)
            return
        if body and scope["method"] in ("GET", "HEAD"):
            await self._refuse("INVALID_REQUEST", 422, scope, receive, send)
            return
        if mutation and (body or scope["path"] == "/v1/login"):
            ct_values = [value for name, value in scope["headers"] if name.lower() == b"content-type"]
            media = ct_values[0].split(b";", 1)[0].strip().lower() if len(ct_values) == 1 else b""
            if media != b"application/json":
                await self._refuse("UNSUPPORTED_MEDIA_TYPE", 415, scope, receive, send)
                return
        consumed = False

        async def buffered_receive() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                security = SECURITY_HEADERS
                # The UI assets are public package files with an ETag, so a browser may keep them and revalidate.
                # The boundary chooses the value itself: a route cannot relax no-store with its own header.
                if (
                    scope["method"] == "GET"
                    and scope["path"].startswith("/ui/")
                    and message["status"] in (200, 304)
                ):
                    security = {**SECURITY_HEADERS, "cache-control": "no-cache"}
                message["headers"] = [
                    (name, value)
                    for name, value in message["headers"]
                    if name.decode("latin-1").lower() not in SECURITY_HEADERS
                ] + [(name.encode("ascii"), value.encode("ascii")) for name, value in security.items()]
            await send(message)

        await self.app(scope, buffered_receive, private_send)
