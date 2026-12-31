"""The thin stdio client: JSON-RPC between stdin/stdout and the shared MCP service.

This process answers the handshake itself, so a client starts also while the service is down, and keeps the two things
that the service cannot know: the instructions and whether this session may write. Everything else that it forwards is
one HTTP request with the connection key of the session. It loads neither FastMCP nor pydantic.

A `ForwardSession` has no `native_session_id`: its calls name their session in `params._meta`.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from threading import Lock, Thread
from typing import Any, TypeGuard
from urllib.parse import quote, urlsplit

from ..client import _DeadlineWatchdog
from ..contract import CLIENT_STEP_SECONDS, ChatError
from ..protocol import NATIVE_SESSION_HEADER
from . import (
    CALL_LOG,
    CONNECTION_HINTS,
    RETRY_HINT,
    canonical_uuid,
    log_call,
    product_version,
    registered_tool_names,
    stdio,
)
from .stdio import ForwardSession, StdioSession

Session = StdioSession | ForwardSession

CONNECT_SECONDS = CLIENT_STEP_SECONDS
# Longer than the service takes for one tool call.
ANSWER_SECONDS = 30.0
# FastMCP duplicates escaped history pages across structuredContent and double-JSON-escaped content[0].text.
# Worst-case 100 messages (16 recipients + sender each): 26_214_400-byte bodies (100 * 16_384 * (7 + 9)),
# 7_398_400-byte native_session_id/title pairs (100 * 17 * (256 * (2 + 4) + 128 * (10 + 12))), plus remaining
# metadata fields exceeds 32 MiB (33_612_800 bytes before remaining fields), so cap at 64 MiB.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_HTTP_REFUSAL_CODES = {401: "UNAUTHENTICATED", 403: "FORBIDDEN", 413: "PAYLOAD_TOO_LARGE"}
NO_ANSWER = "the shared MCP service gave no usable answer; try again later"
# The sent writes that are no publication set a state, so a repeat changes nothing more.
UNSURE_CHANGE = (
    "the change may or may not be stored; repeating the same call with the same arguments is safe while the status "
    "tool still names the same session"
)
# The protocol revisions of the initialize handshake, oldest first.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
RESOURCE_METHODS = frozenset({"resources/list", "resources/templates/list", "resources/read"})
# The form of an error code. The log is not redacted, so no other text of the service reaches it.
ERROR_CODE = re.compile(r"[A-Z][A-Z_]{1,62}")
# The tool list of this installation, for a client that starts while the service is down. A child builds it and exits,
# so this process stays without FastMCP.
LIST_TOOLS = """
import asyncio, json
from agent_chat.mcp.app import create_mcp
from agent_chat.metrics import Metrics
tools = asyncio.run(create_mcp(None, True, Metrics()).list_tools())
print(json.dumps([tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]))
"""


class _NoAnswer(Exception):
    def __init__(self, *, sent: bool, code: str | None = None):
        super().__init__()
        self.sent = sent
        self.code = code


def _sse_frames(data: bytes) -> list[bytes]:
    """Extract non-empty SSE event payloads, joining multiline `data:` lines per event."""
    frames: list[bytes] = []
    buf: list[bytes] = []
    for raw_line in data.splitlines():
        if not raw_line:
            if buf:
                payload = b"\n".join(buf)
                if payload:
                    frames.append(payload)
                buf = []
        elif raw_line.startswith(b"data:"):
            value = raw_line[5:]
            buf.append(value[1:] if value.startswith(b" ") else value)
    if buf:
        payload = b"\n".join(buf)
        if payload:
            frames.append(payload)
    return frames


def _objects(value: Any) -> TypeGuard[list[dict[str, Any]]]:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def _usable(method: str, result: dict[str, Any]) -> bool:
    """Whether what this process reads of `result` has the expected types."""
    if method == "tools/list":
        tools = result.get("tools")
        return _objects(tools) and all(
            isinstance(tool.get("name"), str)
            and isinstance(schema := tool.get("inputSchema"), dict)
            and isinstance(schema.get("properties", {}), dict)
            for tool in tools
        )
    if method != "tools/call":
        return True
    content, failed = result.get("content"), result.get("isError", False)
    envelope = result.get("structuredContent") or {}
    if not _objects(content) or not isinstance(failed, bool) or not isinstance(envelope, dict):
        return False
    if not all(isinstance(block.get("type"), str) for block in content):
        return False
    if "error" not in envelope:
        return True
    # A refusal that is not marked as one would read as a success.
    error = envelope["error"]
    return failed and isinstance(error, dict) and isinstance(error.get("code"), str)


def _member(method: str, message: dict[str, Any]) -> dict[str, Any]:
    """The one `result` or `error` member of a JSON-RPC answer; ValueError for another form."""
    result, error = message.get("result"), message.get("error")
    if message.get("jsonrpc") == "2.0":
        if "error" not in message and isinstance(result, dict) and _usable(method, result):
            return {"result": result}
        if "result" not in message and isinstance(error, dict):
            if type(error.get("code")) is int and isinstance(error.get("message"), str):
                return {"error": error}
    raise ValueError("unusable answer")


def _forward(session: Session, request_id: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """The `result` or `error` member of the service's answer to one request."""
    assert session.service is not None
    if not session.enabled:  # a disabled session sends no request
        raise _NoAnswer(sent=False)
    url = urlsplit(session.service)
    assert url.hostname is not None
    if url.scheme == "https":
        connection = http.client.HTTPSConnection(url.hostname, url.port or 443, context=session._upstream.context())
    else:
        connection = http.client.HTTPConnection(url.hostname, url.port or 80)
    connection.timeout = CONNECT_SECONDS
    headers = {
        "Authorization": "Bearer " + session.key,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if session.native_session_id is not None:  # also for a service that refuses a call which names no session
        headers[NATIVE_SESSION_HEADER] = quote(session.native_session_id, safe="")
    sent = False
    watchdog = None
    try:
        connection.connect()
        connection.sock.settimeout(ANSWER_SECONDS)
        # The socket timeout bounds only silence. This also ends a stream of keepalives.
        watchdog = _DeadlineWatchdog(time.monotonic() + ANSWER_SECONDS, connection.sock)
        sent = True
        connection.request(
            "POST",
            url.path or "/",
            body=json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode(),
            headers=headers,
        )
        # A redirect is not followed, so the key reaches no other destination.
        response = connection.getresponse()
        if response.status in _HTTP_REFUSAL_CODES:
            raise _NoAnswer(sent=sent, code=_HTTP_REFUSAL_CODES[response.status])
        if response.status != 200:
            raise ValueError("refused")
        chunks: list[bytes] = []
        total = 0
        while True:
            # read1 returns after one receive instead of buffering up to MAX_RESPONSE_BYTES + 1 before failing.
            chunk = response.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
        data = b"".join(chunks)
        if response.length not in (None, 0):
            raise http.client.IncompleteRead(data, response.length)
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        frames = _sse_frames(data) if content_type == "text/event-stream" else [data]
        for message in map(json.loads, frames):
            if isinstance(message, dict) and message.get("id") == request_id:
                return _member(method, message)
        raise ValueError("no answer in the stream")
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise _NoAnswer(sent=sent) from None
    finally:
        if watchdog is not None:
            watchdog.cancel()
        connection.close()


def _failure(code: str, hint: str | None = None, **beside: str) -> dict[str, Any]:
    """A failed tool result, in the envelope that the tools of the full server use."""
    hint = hint or CONNECTION_HINTS.get(code)
    envelope = {"error": {"code": code} if hint is None else {"code": code, "hint": hint}, **beside}
    content = [{"type": "text", "text": json.dumps(envelope)}]
    return {"content": content, "structuredContent": envelope, "isError": True}


def _caller_key(arguments: dict[str, Any]) -> dict[str, str]:
    """The caller's idempotency key. Only the service knows the key that it derives for a reply without one."""
    key = canonical_uuid(arguments.get("key"))
    return {} if key is None else {"idempotency_key": key}


def _code(result: dict[str, Any]) -> str | None:
    """The code of a failed result: in its envelope, or before the colon of a refused argument."""
    if not result.get("isError"):
        return None
    envelope = result.get("structuredContent") or {}
    if "error" in envelope:
        code = envelope["error"]["code"]
    else:
        refused = re.match(r"([A-Z_]+):", str((result.get("content") or [{}])[0].get("text")))
        code = refused[1] if refused else ""
    return code if ERROR_CODE.fullmatch(code) else "INTERNAL_ERROR"


def _offered(session: Session, name: str) -> bool:
    return session.native_session_id is None or name in registered_tool_names(session.writes)


def _call(session: Session, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = str(params.get("name"))
    started = time.monotonic()
    raw_arguments = params.get("arguments")
    arguments = {} if raw_arguments is None else raw_arguments
    if not _offered(session, name):
        answer = {"result": _failure("UNKNOWN_TOOL")}
    elif not isinstance(arguments, dict):
        answer = {"result": _failure("INVALID_REQUEST", "arguments must be an object")}
    else:
        # This process or the harness names the session, so an argument could only contradict that.
        arguments = {key: value for key, value in arguments.items() if key != "session"}
        call = {"name": name, "arguments": arguments}
        if session.native_session_id is None and "_meta" in params:
            call["_meta"] = params["_meta"]
        try:
            session.binding()
            answer = _forward(session, request_id, "tools/call", call)
        except ChatError as error:
            answer = {"result": _failure(error.code)}
        except _NoAnswer as error:
            if error.code is not None:
                beside = _caller_key(arguments) if name in ("send", "reply") else {}
                answer = {"result": _failure(error.code, **beside)}
            # A write that was sent may be stored.
            elif error.sent and name not in registered_tool_names(False):
                publication = name in ("send", "reply")
                beside = _caller_key(arguments) if publication else {}
                hint = RETRY_HINT if publication else UNSURE_CHANGE
                answer = {"result": _failure("REQUEST_UNCERTAIN", hint, **beside)}
            else:
                answer = {"result": _failure("TRANSPORT_UNAVAILABLE", NO_ANSWER)}
    result = answer.get("result")
    known = name in registered_tool_names(session.writes)
    log_call(name if known else "unknown", "INTERNAL_ERROR" if result is None else _code(result), started)
    return answer


def _tools(session: Session, request_id: Any) -> dict[str, Any]:
    """The service's tool list, or this installation's, cut to what this session may call."""
    try:
        tools = _forward(session, request_id, "tools/list", {})["result"]["tools"]
    except (_NoAnswer, KeyError) as error:
        if isinstance(error, _NoAnswer) and error.code is not None:
            return {"error": {"code": -32000, "message": error.code}}
        # The child gets no variable, so no key. A Windows process needs this one to open a socket.
        kept = ("SYSTEMROOT",) if stdio.WINDOWS else ()
        env: dict[str, str] = {name: os.environ[name] for name in kept if name in os.environ}
        # A Windows child that inherits a stdin pipe can hang while this process reads from it, so it gets none.
        listed = subprocess.run(
            [sys.executable, "-I", "-c", LIST_TOOLS], stdin=subprocess.DEVNULL, env=env, capture_output=True,
            timeout=ANSWER_SECONDS, check=True,
        )
        tools = json.loads(listed.stdout)
    tools = [tool for tool in tools if _offered(session, tool["name"])]
    for tool in tools:
        tool["inputSchema"].get("properties", {}).pop("session", None)
    return {"result": {"tools": tools}}


def _answer(session: Session, request: dict[str, Any]) -> dict[str, Any]:
    request_id, method = request["id"], request["method"]
    raw_params = request.get("params")
    if raw_params is None:
        raw_params = {}
    elif not isinstance(raw_params, dict):
        return {"error": {"code": -32602, "message": "Invalid params"}}
    params = {key: value for key, value in raw_params.items() if key != "_meta"}
    if method == "initialize":
        requested = params.get("protocolVersion")
        return {"result": {
            "protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "sessionyard", "version": product_version()},
            "instructions": session.instructions,
        }}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return _tools(session, request_id)
    if method == "tools/call":
        return _call(session, request_id, raw_params)
    if method in RESOURCE_METHODS:
        try:
            return _forward(session, request_id, method, params)
        except _NoAnswer as error:
            return {"error": {"code": -32000, "message": error.code or NO_ANSWER}}
    return {"error": {"code": -32601, "message": "Method not found"}}


@contextmanager
def _signal_wake() -> Generator[int | None]:
    """A descriptor that each signal makes readable; None on Windows, where `select` takes no such descriptor."""
    if stdio.WINDOWS:
        yield None
        return
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    os.set_blocking(wake_write, False)
    previous = signal.set_wakeup_fd(wake_write, warn_on_full_buffer=False)
    try:
        yield wake_read
    finally:
        signal.set_wakeup_fd(previous)
        os.close(wake_read)
        os.close(wake_write)


def _lines(stdin_fd: int, wake_fd: int | None) -> Iterator[bytearray]:
    """The lines of stdin until it closes, also an unterminated last one.

    A signal for another thread does not interrupt a read, so this waits for `wake_fd` too: its Python handler runs
    only when the main thread leaves the wait. Without `wake_fd` it is a plain blocking read."""
    buffer = bytearray()
    while True:
        if wake_fd is not None and wake_fd in select.select([stdin_fd, wake_fd], [], [])[0]:
            with suppress(BlockingIOError):
                os.read(wake_fd, 64)
            continue
        if not (chunk := os.read(stdin_fd, 65536)):
            break
        buffer += chunk
        if b"\n" in chunk:  # a long line is split once, not at every chunk
            *lines, buffer = buffer.split(b"\n")
            yield from lines
    if buffer:
        yield buffer


def serve(session: Session, stop: Callable[[], None]) -> None:
    """Answer each request in its own thread until stdin closes; `stop` ends the process when stdout has no reader."""
    writing = Lock()

    def answer(request: dict[str, Any]) -> None:
        try:
            # The binding can end or change during the call, so the values of its start are removed too.
            hidden = session.hidden()
            message = session.redact({"jsonrpc": "2.0", "id": request["id"], **_answer(session, request)}, hidden)
        except Exception:  # every request gets an answer, and no exception text or traceback leaves the process
            CALL_LOG.error("a request failed with an internal error")
            error = {"code": -32603, "message": "Internal error"}
            message = {"jsonrpc": "2.0", "id": request["id"], "error": error}
        view = memoryview(json.dumps(message).encode() + b"\n")
        try:
            with writing:
                while view:
                    view = view[os.write(sys.stdout.fileno(), view):]
        except OSError:
            stop()

    with _signal_wake() as wake_fd:
        for line in _lines(sys.stdin.buffer.fileno(), wake_fd):
            try:
                request = json.loads(line)
            except ValueError:
                continue
            # A notification has no `id`, and the service keeps no state that one could change.
            if isinstance(request, dict) and "id" in request and "method" in request:
                Thread(target=answer, args=(request,), name="sessionyard-call", daemon=True).start()
