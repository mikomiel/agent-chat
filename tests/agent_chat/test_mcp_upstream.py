"""The MCP service's own way to the server: one lookup for many calls, one TLS context, and the same refusals.

The resolver child is replaced by one that prints fixed addresses. No test needs a database.
"""

from __future__ import annotations

import json
import secrets
import socket
import ssl
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import pytest

from agent_chat import client as client_module
from agent_chat.client import Client, Upstream
from agent_chat.instance_file import prepare_instance
from agent_chat.mcp import thin
from agent_chat.mcp.stdio import StdioSession
from agent_chat.models import ChatError

from .test_client_deadline import _JsonHandler
from .test_client_deadline import resolver_process as resolver_process
from .test_client_deadline import tls_port as tls_port
from .test_mcp import call, http_server, serve_mcp
from .test_ui import tls_cert as tls_cert

Install = Callable[[str], list[subprocess.Popen[bytes]]]
#: An answer that the token verifier and the `status` tool both accept.
STATUS = {"session_id": str(uuid4()), "instance_id": str(uuid4()), "online": True}
TOKEN = secrets.token_hex(32)
KEY = "ack_" + secrets.token_urlsafe(32)


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps(STATUS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def _answer(*ports: int) -> str:
    """The source of a resolver child that lists 127.0.0.1 with each of `ports`."""
    rows = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)) for port in ports]
    return f"print({json.dumps(rows)!r})"


def _request(origin: str, upstream: Upstream, seconds: float = 10.0) -> Any:
    client = Client(
        origin, TOKEN, deadline=time.monotonic() + seconds, allow_service_http=True, upstream=upstream
    )
    try:
        return client.request("GET", "/v1/instance/status")
    except ChatError as error:
        return error.code


def _wait_for_a_lookup(children: list[subprocess.Popen[bytes]], count: int = 1) -> None:
    until = time.monotonic() + 5
    while len(children) < count and time.monotonic() < until:
        time.sleep(0.01)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[ssl.SSLContext]:
    """Each TLS context that loads the CA certificates."""
    loaded: list[ssl.SSLContext] = []
    load = ssl.SSLContext.load_default_certs

    def counted(self: ssl.SSLContext, *args: Any) -> None:
        loaded.append(self)
        load(self, *args)

    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", counted)
    return loaded


@pytest.fixture
def status_port(tls_port: int, monkeypatch: pytest.MonkeyPatch) -> int:
    """The TLS server, with the answer of `_StatusHandler`. Its certificate holds the name `agent-chat`."""
    monkeypatch.setattr(_JsonHandler, "do_GET", _StatusHandler.do_GET)
    return tls_port


@pytest.mark.parametrize(("host", "lookups"), [("127.0.0.1", 0), ("agent-chat", 1)])
def test_tool_calls_start_no_child_for_an_ip_origin_and_share_one_lookup_for_a_name(
    host: str, lookups: int, status_port: int, resolver_process: Install
) -> None:
    children = resolver_process(_answer(status_port))
    with serve_mcp(None, agent_chat_origin=f"https://{host}:{status_port}") as origin:
        # An instance token makes two requests for each call, the check of the token and the tool's own.
        for bearer in (TOKEN, KEY, TOKEN):
            assert call(origin, bearer, "status")["session_id"] == STATUS["session_id"]
    assert len(children) == lookups


@pytest.mark.parametrize(("scheme", "lifetime", "lookups"), [("https", 30.0, 1), ("https", 0.0, 3), ("http", 30.0, 3)])
def test_an_address_is_used_again_only_over_tls_and_for_its_lifetime(
    scheme: str, lifetime: float, lookups: int, status_port: int, resolver_process: Install,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "ADDRESS_SECONDS", lifetime)
    upstream = Upstream()
    with http_server(_StatusHandler) as service:
        children = resolver_process(_answer(status_port if scheme == "https" else service.server_port))
        for _ in range(3):
            assert _request(f"{scheme}://agent-chat:8443", upstream) == STATUS
    assert len(children) == lookups


def test_a_failed_connection_makes_the_next_call_resolve_again(status_port: int, resolver_process: Install) -> None:
    upstream = Upstream()
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # bound and not listening: it refuses every connection
        resolver_process(_answer(closed.getsockname()[1]))
        assert _request("https://agent-chat:8443", upstream) == "TRANSPORT_UNAVAILABLE"
        children = resolver_process(_answer(status_port))
        assert [_request("https://agent-chat:8443", upstream) for _ in range(2)] == [STATUS] * 2
    assert len(children) == 2


def test_a_host_with_the_wrong_certificate_is_refused_and_its_address_dropped(
    tls_port: int, tmp_path: Path, resolver_process: Install, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = tmp_path / "tls-keys"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keys))
    children = resolver_process(_answer(tls_port))
    upstream = Upstream()
    # The control: the same context trusts this certificate for the name that it holds.
    assert _request(f"https://127.0.0.1:{tls_port}", upstream) == {}
    for lookups in (1, 2):
        assert _request("https://chat.example.test:8443", upstream) == "TRANSPORT_UNAVAILABLE"
        assert len(children) == lookups
    assert not keys.exists()


def test_the_requests_of_the_http_service_share_one_tls_context(tls_port: int, loads: list[ssl.SSLContext]) -> None:
    with serve_mcp(None, agent_chat_origin=f"https://127.0.0.1:{tls_port}") as origin:
        for _ in range(2):
            # The peer answers `{}`, which the tool names malformed: the request went through.
            assert call(origin, KEY, "status")["error"]["code"] == "INVALID_RESPONSE"
    assert len(loads) == 1


def test_the_tool_calls_of_the_stdio_mode_share_one_tls_context(
    tls_port: int, tmp_path: Path, loads: list[ssl.SSLContext]
) -> None:
    tmp_path.chmod(0o700)
    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin=f"https://127.0.0.1:{tls_port}")
    session = StdioSession(None)
    session._view = tmp_path / f"{boot}.json"
    for _ in range(2):
        assert session.client().request("GET", "/v1/instance/status") == {}
    assert len(loads) == 1


def test_the_thin_client_shares_one_tls_context(tls_port: int, loads: list[ssl.SSLContext]) -> None:
    session = StdioSession(None)
    session.service, session.enabled = f"https://127.0.0.1:{tls_port}/mcp", True
    for request in (1, 2):
        with pytest.raises(thin._NoAnswer) as refused:
            thin._forward(session, request, "tools/list", {})
        assert refused.value.sent  # the handshake passed; the peer is no MCP service
    assert len(loads) == 1


def test_concurrent_callers_share_a_lookup_and_each_keeps_its_own_deadline(resolver_process: Install) -> None:
    upstream = Upstream()
    with http_server(_StatusHandler) as service, ThreadPoolExecutor(5) as pool:
        children = resolver_process("import time; time.sleep(1.5); " + _answer(service.server_port))
        waiting = [pool.submit(_request, "http://agent-chat:8443", upstream)]
        _wait_for_a_lookup(children)
        waiting += [pool.submit(_request, "http://agent-chat:8443", upstream) for _ in range(3)]
        started = time.monotonic()
        assert _request("http://agent-chat:8443", upstream, seconds=0.2) == "CLI_INTERRUPTED"
        assert time.monotonic() - started < 1
        assert not any(future.done() for future in waiting)  # the lookup was still running
        assert [future.result() for future in waiting] == [STATUS] * 4
    assert len(children) == 1


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_concurrent_callers_share_a_failed_lookup_and_a_later_call_resolves_again(
    scheme: str, resolver_process: Install
) -> None:
    upstream = Upstream()
    with ThreadPoolExecutor(5) as pool:
        children = resolver_process("import time; time.sleep(1.5); raise SystemExit(1)")
        waiting = [pool.submit(_request, f"{scheme}://agent-chat:8443", upstream)]
        _wait_for_a_lookup(children)
        waiting += [pool.submit(_request, f"{scheme}://agent-chat:8443", upstream) for _ in range(4)]
        assert [future.result() for future in waiting] == ["TRANSPORT_UNAVAILABLE"] * 5
        assert len(children) == 1
        assert _request(f"{scheme}://agent-chat:8443", upstream) == "TRANSPORT_UNAVAILABLE"
    assert len(children) == 2


def test_a_later_lookup_does_not_change_the_result_that_a_caller_waited_for(resolver_process: Install) -> None:
    upstream = Upstream()
    with ThreadPoolExecutor(3) as pool:
        children = resolver_process("import time; time.sleep(1.5); raise SystemExit(1)")
        first = pool.submit(_request, "http://agent-chat:8443", upstream)
        _wait_for_a_lookup(children)
        ended = upstream._lookups["agent-chat", 8443].ended
        wait, later_runs = ended.wait, Event()

        def slow_wait(timeout: float | None = None) -> bool:
            return wait(timeout) and later_runs.wait(5)

        ended.wait = slow_wait  # ty: ignore[invalid-assignment]
        waiting = pool.submit(_request, "http://agent-chat:8443", upstream)
        assert first.result() == "TRANSPORT_UNAVAILABLE"
        later = pool.submit(_request, "http://agent-chat:8443", upstream)
        _wait_for_a_lookup(children, 2)
        later_runs.set()
        assert waiting.result() == "TRANSPORT_UNAVAILABLE"
        assert not later.done()
    assert len(children) == 2


def test_a_waiting_caller_resolves_itself_when_the_first_one_runs_out_of_time(resolver_process: Install) -> None:
    upstream = Upstream()
    with http_server(_StatusHandler) as service, ThreadPoolExecutor(2) as pool:
        children = resolver_process("import time; time.sleep(1); " + _answer(service.server_port))
        first = pool.submit(_request, "http://agent-chat:8443", upstream, 0.5)
        _wait_for_a_lookup(children)
        waiting = pool.submit(_request, "http://agent-chat:8443", upstream)
        assert first.result() == "CLI_INTERRUPTED"
        assert waiting.result() == STATUS
    assert len(children) == 2
