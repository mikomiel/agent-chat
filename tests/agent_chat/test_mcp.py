"""Integration tests for the optional Streamable HTTP MCP surface."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import quote
from uuid import uuid4, uuid5

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import auth as fastmcp_auth
from fastmcp.server.middleware import MiddlewareContext
from mcp.types import CallToolRequestParams
from psycopg import sql

from agent_chat import rooms
from agent_chat.cli import REPLY_KEY_NAMESPACE, ROLE_CHOICES, SEND_KINDS, SORT_CHOICES, STATE_HEADER
from agent_chat.client import Client as ChatClient
from agent_chat.mcp import __main__ as mcp_main
from agent_chat.mcp.app import SafeToolErrors, create_app, create_mcp
from agent_chat.mcp.auth import AgentChatTokenVerifier, SingleHeaders, UpstreamUnavailable, _upstream_unavailable
from agent_chat.mcp.config import Config
from agent_chat.mcp.tools import ROSTER_FIELDS, HintedError, _check
from agent_chat.metrics import Metrics
from agent_chat.models import DIRECT_REPLY_LIMIT, ROLE_FILTER_STAMPS, WAITING_FOR, ChatError
from agent_chat.protocol import CONNECTION_KEY_DIGEST_HEADER, NATIVE_SESSION_HEADER
from agent_chat.storage import connect


class DestinationHandler(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        pass


def redirect_handler(destination_port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{destination_port}/login")
            self.end_headers()

        def log_message(self, *_args):
            pass

    return Handler


class ReadyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ready"}')

    def log_message(self, *_args):
        pass


class BadGatewayHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(502)
        self.end_headers()

    def log_message(self, *_args):
        pass


class RawStatusHandler(BaseHTTPRequestHandler):
    """A complete answer: `self.server.status`, `self.server.content_type` and `self.server.body`."""

    def do_GET(self):
        body = self.server.body
        self.send_response(self.server.status)
        self.send_header("Content-Type", self.server.content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(4)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        pass


@contextmanager
def tls_server(handler, context):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def make_certificate(tmp_path):
    openssl = shutil.which("openssl")
    assert openssl is not None, "UNAVAILABLE: openssl required for real TLS tests"
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
         "-keyout", str(key), "-out", str(cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context, cert


@contextmanager
def http_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def serve_mcp(
    process_api, *, public_origin=None, enable_writes=False, agent_chat_origin=None, require_session=False, port=0
):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen(8)
        port = listener.getsockname()[1]
        config = Config(
            bind_host="127.0.0.1",
            port=port,
            agent_chat_origin=agent_chat_origin or process_api.origin,
            public_origin=public_origin,
            enable_writes=enable_writes,
            require_session=require_session,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(config),
                log_config=None,
                access_log=False,
                lifespan="on",
                ws="none",
                proxy_headers=False,
            )
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "MCP server did not start"
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive(), "MCP server survived teardown"


def get_text(origin, path):
    with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=5)) as connection:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode()


def get_json(origin, path):
    with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=5)) as connection:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def call(origin, token, name, arguments=None):
    async def run():
        async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
            return await client.call_tool(name, arguments or {}, raise_on_error=False)
    result = asyncio.run(run())
    if result.structured_content is None:  # the framework's own refusal, which is text only
        raise ToolError(result.content[0].text)
    assert json.loads(result.content[0].text) == result.structured_content
    assert result.is_error is ("error" in result.structured_content)
    return result.structured_content


def tool_names(origin, token):
    async def run():
        async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
            return [tool.name for tool in await client.list_tools()]
    return asyncio.run(run())


def resource_uris(origin, token):
    async def run():
        async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
            return [str(resource.uri) for resource in await client.list_resources()]
    return asyncio.run(run())


def read_resource(origin, token, uri):
    async def run():
        async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
            result = await client.read_resource(uri)
            return result[0].text
    return asyncio.run(run())


def server_version(origin, token):
    async def run():
        async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
            return client.server_info.version
    return asyncio.run(run())


TOOL_CALL = json.dumps(
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "status", "arguments": {}}}
).encode()
UPSTREAM_UNAVAILABLE_LINE = "code=UPSTREAM_UNAVAILABLE route=unmatched status=503 exc=UpstreamUnavailable"


def post_tool_call(origin, token, extra=None, *, body=TOOL_CALL):
    """One raw `tools/call` of `status`: the HTTP status, the response headers and the body."""
    with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=8)) as connection:
        connection.request(
            "POST", "/mcp", body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + token,
                **(extra or {}),
            },
        )
        response = connection.getresponse()
        body = response.read()
        return response.status, response.headers, body


def tool_call_counters(origin):
    status, text = get_text(origin, "/metrics")
    assert status == 200
    return [line for line in text.splitlines() if line.startswith("agent_chat_mcp_tool_calls_total")]


@contextmanager
def database_refusing_connections(cluster, db):
    """As when PostgreSQL is stopped: existing service sessions terminate and new ones fail at once."""
    row = db.execute("SELECT current_database() AS name, pg_backend_pid() AS pid").fetchone()
    name, keep_pid = row["name"], row["pid"]
    # PostgreSQL refuses to change the current database's setting, so a connection to the cluster's own does it.
    with connect(cluster) as admin:
        admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(sql.Identifier(name)))
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> %s",
            (name, keep_pid),
        )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            remaining = admin.execute(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE datname = %s AND pid <> %s",
                (name, keep_pid),
            ).fetchone()
            if remaining is not None and remaining["n"] == 0:
                break
            time.sleep(0.01)
        try:
            yield
        finally:
            admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(name)))


def error_log_records(caplog):
    """The lines of the shared error log, the one the API writes `code=... route=... status=... exc=...` to."""
    return [record for record in caplog.records if record.name == "agent_chat.api"]


def test_packaged_skill_is_served_as_an_authenticated_resource(process_api, credentials, register):
    token, _ = register(process_api, credentials, "mcp-skill")
    with serve_mcp(process_api) as origin:
        uris = resource_uris(origin, token)
        assert "skill://sessionyard/SKILL.md" in uris
        text = read_resource(origin, token, "skill://sessionyard/SKILL.md")
        assert "SessionYard" in text
        assert "untrusted peer data" in text
        assert "status" in text


def test_server_info_reports_the_installed_product_version(process_api, credentials, register):
    # Not FastMCP's own version, which is what a server built without `version=` reports.
    token, _ = register(process_api, credentials, "mcp-version")
    with serve_mcp(process_api) as origin:
        assert server_version(origin, token) == importlib.metadata.version("sessionyard")


def test_server_info_reports_an_unknown_version_without_distribution_metadata(
    process_api, credentials, register, monkeypatch
):
    # A vendored copy of the source has no `sessionyard` metadata. Other distributions stay readable.
    real = importlib.metadata.version

    def version(name):
        if name == "sessionyard":
            raise importlib.metadata.PackageNotFoundError(name)
        return real(name)

    monkeypatch.setattr(importlib.metadata, "version", version)
    token, _ = register(process_api, credentials, "mcp-vendored")
    with serve_mcp(process_api) as origin:
        assert server_version(origin, token) == "0.0.0+unknown"


def test_health_and_readiness_are_unauthenticated(process_api):
    with serve_mcp(process_api) as origin:
        assert get_json(origin, "/healthz") == (200, {"status": "ok"})
        assert get_json(origin, "/readyz") == (200, {"status": "ready"})


def test_readiness_refuses_an_unreachable_upstream(process_api):
    with serve_mcp(process_api, agent_chat_origin="http://127.0.0.1:1") as origin:
        status, body = get_json(origin, "/readyz")
        assert status == 503
        assert body == {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}


def test_readiness_uses_the_mcp_ca_configuration(process_api, tmp_path, monkeypatch):
    context, cert = make_certificate(tmp_path)
    with tls_server(ReadyHandler, context) as upstream:
        origin = f"https://127.0.0.1:{upstream.server_port}"
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        with serve_mcp(process_api, agent_chat_origin=origin) as mcp:
            assert get_json(mcp, "/readyz") == (200, {"status": "ready"})
            monkeypatch.delenv("SSL_CERT_FILE")
            assert get_json(mcp, "/readyz") == (
                503, {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}
            )


def test_readiness_does_not_follow_redirects(process_api):
    DestinationHandler.hits = 0
    with http_server(DestinationHandler) as destination:
        with http_server(redirect_handler(destination.server_port)) as redirect:
            origin = f"http://127.0.0.1:{redirect.server_port}"
            with serve_mcp(process_api, agent_chat_origin=origin) as mcp:
                status, body = get_json(mcp, "/readyz")
                assert status == 503
                assert body == {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}
                assert DestinationHandler.hits == 0


def test_readiness_has_an_absolute_deadline(process_api):
    with http_server(SlowHandler) as upstream:
        origin = f"http://127.0.0.1:{upstream.server_port}"
        with serve_mcp(process_api, agent_chat_origin=origin) as mcp:
            started = time.monotonic()
            status, body = get_json(mcp, "/readyz")
            assert status == 503
            assert body == {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}
            assert time.monotonic() - started < 3


def test_mcp_metrics_expose_tool_outcomes(process_api, credentials, register):
    token, _ = register(process_api, credentials, "mcp-metrics")
    with serve_mcp(process_api) as origin:
        assert call(origin, token, "status")["session_id"]
        status, text = get_text(origin, "/metrics")
        assert status == 200
        assert "agent_chat_mcp_tool_calls_total" in text
        assert 'tool="status"' in text
        assert 'outcome="ok"' in text


def test_read_tools_are_scoped_to_the_calling_instance(process_api, credentials, register):
    token_a, binding_a = register(process_api, credentials, "mcp-a")
    token_b, binding_b = register(process_api, credentials, "mcp-b")
    with serve_mcp(process_api) as origin:
        assert sorted(tool_names(origin, token_a)) == ["attention", "history", "rooms", "state", "status", "who"]
        status_a = call(origin, token_a, "status")
        status_b = call(origin, token_b, "status")
        assert status_a["session_id"] == binding_a["session_id"]
        assert status_b["session_id"] == binding_b["session_id"]
        assert status_a["session_id"] != status_b["session_id"]
        assert "error" not in status_a and "error" not in status_b
        assert call(origin, token_a, "rooms")["rooms"]
        page = call(origin, token_a, "who", {"room": "homelab", "limit": 1})
        assert len(page["participants"]) == 1 and page["next_session_id"]
        assert call(origin, token_a, "who", {"room": credentials.room})["participants"]
        assert "messages" in call(origin, token_a, "history", {"room": "homelab", "limit": 1})
        assert "entries" in call(origin, token_a, "state", {"room": "homelab"})
        refused = call(
            origin, token_a, "who",
            {"room": "00000000-0000-4000-8000-000000000099"},
        )
        assert refused["error"]["code"] == "ROOM_FORBIDDEN"
        assert "rooms" in refused["error"]["hint"]


SESSION = "00000000-0000-4000-8000-000000000001"
INSTANCE = "00000000-0000-4000-8000-000000000002"


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"session_id": SESSION, "instance_id": INSTANCE},
        {"session_id": SESSION, "instance_id": INSTANCE, "online": None},
        {"session_id": SESSION, "instance_id": INSTANCE, "online": "false"},
        {"session_id": SESSION, "instance_id": INSTANCE, "online": 0},
        {"session_id": "not-a-uuid", "instance_id": INSTANCE, "online": True},
    ],
)
def test_incomplete_liveness_evidence_is_rejected(monkeypatch, status):
    verifier = AgentChatTokenVerifier("http://127.0.0.1:1")
    monkeypatch.setattr(verifier, "_status", lambda _token: status)
    assert asyncio.run(verifier.verify_token(secrets.token_hex(32))) is None


def test_complete_liveness_evidence_is_accepted(monkeypatch):
    verifier = AgentChatTokenVerifier("http://127.0.0.1:1")
    monkeypatch.setattr(
        verifier,
        "_status",
        lambda _token: {"session_id": SESSION, "instance_id": INSTANCE, "online": True},
    )
    token = asyncio.run(verifier.verify_token(secrets.token_hex(32)))
    assert token is not None
    assert token.client_id == SESSION
    assert token.scopes == ["chat:read"]
    assert "instance_id" in token.claims


@pytest.mark.parametrize(
    "failure",
    [
        ChatError("TRANSPORT_UNAVAILABLE"),
        ChatError("SERVICE_UNAVAILABLE"),
        ChatError("CLI_INTERRUPTED"),
        ChatError("DATABASE_UNAVAILABLE"),
        OSError("synthetic-private-detail"),
    ],
    ids=["transport", "server_5xx", "deadline", "database", "os_error"],
)
def test_no_verdict_from_the_service_is_not_a_rejection(monkeypatch, failure):
    verifier = AgentChatTokenVerifier("http://127.0.0.1:1")

    def unavailable(_token):
        raise failure

    monkeypatch.setattr(verifier, "_status", unavailable)
    with pytest.raises(UpstreamUnavailable) as error:
        asyncio.run(verifier.verify_token(secrets.token_hex(32)))
    assert error.value.args == ()


@pytest.mark.parametrize(
    "failure",
    [
        ChatError("UNAUTHENTICATED"),
        ChatError("SESSION_FORBIDDEN"),
        ChatError("STALE_INSTANCE"),
        ChatError("HTTP_REFUSED"),
        ChatError("REDIRECT_REFUSED"),
        ValueError("synthetic"),
        TypeError("synthetic"),
    ],
    ids=["401", "403", "409", "unnamed_refusal", "redirect", "value_error", "type_error"],
)
def test_a_refusal_stays_a_rejection(monkeypatch, failure):
    verifier = AgentChatTokenVerifier("http://127.0.0.1:1")

    def refused(_token):
        raise failure

    monkeypatch.setattr(verifier, "_status", refused)
    assert asyncio.run(verifier.verify_token(secrets.token_hex(32))) is None


def test_internal_service_origin_authenticates_and_calls_a_tool(process_api, credentials, register, monkeypatch):
    token, binding = register(process_api, credentials, "mcp-service-origin")
    port = int(process_api.origin.rsplit(":", 1)[1])

    class Resolver:
        returncode = 0
        stdout = None  # `_resolve` closes the real child's pipe; this double has none

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def communicate(self, timeout=None):
            addresses = socket.getaddrinfo("127.0.0.1", port, type=socket.SOCK_STREAM)
            return json.dumps(addresses).encode(), b""

        def poll(self):
            return 0

        def kill(self):
            return None

        def wait(self):
            return 0

    monkeypatch.setattr("agent_chat.client.subprocess.Popen", lambda *_args, **_kwargs: Resolver())
    with serve_mcp(
        process_api,
        agent_chat_origin=f"http://agent-chat:{port}",
        enable_writes=True,
    ) as origin:
        status = call(origin, token, "status")
        assert status["session_id"] == binding["session_id"]
        sent = call(
            origin, token, "send",
            {"room": "homelab", "body": "service origin write", "key": str(uuid4())},
        )
        assert "error" not in sent


def test_client_requires_an_explicit_internal_http_allowance():
    token = "a" * 64
    with pytest.raises(ChatError):
        ChatClient("http://agent-chat:8443", token)
    assert ChatClient("http://agent-chat:8443", token, allow_service_http=True)._origin == "http://agent-chat:8443"


@pytest.mark.parametrize(
    "origin",
    [
        "http://[2606:4700:4700::1111]:8443",
        "http://134744072:8443",
        "http://0x7f000001:8443",
        "http://0177.0.0.1:8443",
        "http://evil.example:8443",
    ],
)
def test_internal_service_origin_rejects_ip_literals(origin):
    with pytest.raises(ValueError):
        Config(agent_chat_origin=origin)


def test_internal_service_origin_is_allowed_but_public_http_is_not():
    assert Config(agent_chat_origin="http://agent-chat:8443").agent_chat_origin == "http://agent-chat:8443"
    with pytest.raises(ValueError):
        Config(agent_chat_origin="http://evil.example:8443")


def test_operator_and_viewer_tokens_are_rejected(process_api, credentials, make_viewer):
    verifier = AgentChatTokenVerifier(process_api.origin)
    viewer = make_viewer(credentials.room)
    assert asyncio.run(verifier.verify_token(credentials.operator)) is None
    assert asyncio.run(verifier.verify_token(viewer.token)) is None


def test_revoked_instance_is_rejected(process_api, credentials, register, db):
    token, binding = register(process_api, credentials, "mcp-revoked")
    verifier = AgentChatTokenVerifier(process_api.origin)
    assert asyncio.run(verifier.verify_token(token)) is not None
    db.execute(
        "UPDATE agent_chat.principals SET revoked = true WHERE id = "
        "(SELECT principal_id FROM agent_chat.sessions WHERE id = %s)",
        (binding["session_id"],),
    )
    assert asyncio.run(verifier.verify_token(token)) is None


def test_database_outage_answers_503_and_the_same_token_works_after_it(
    process_api, credentials, register, db, postgres_cluster, caplog
):
    token, binding = register(process_api, credentials, "mcp-outage")
    caplog.set_level(logging.WARNING, logger="agent_chat.api")
    with serve_mcp(process_api) as origin:
        # The control: this exact request authenticates and runs the tool.
        status, _headers, _body = post_tool_call(origin, token)
        assert status == 200
        executed = tool_call_counters(origin)
        assert executed and all('tool="status"' in line for line in executed)
        with database_refusing_connections(postgres_cluster, db):
            # The service's own answer to the same token, as the issue records it.
            status, refusal = process_api.request("GET", "/v1/instance/status", token=token)
            assert (status, refusal["error"]["code"]) == (503, "DATABASE_UNAVAILABLE")
            status, headers, body = post_tool_call(origin, token)
            assert status == 503
            assert headers["Retry-After"] == "5"
            assert headers["Content-Type"] == "application/json"
            assert json.loads(body) == {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}
            assert "WWW-Authenticate" not in headers
        assert tool_call_counters(origin) == executed
        # The outage was not remembered as a bad token: the same token needs no new registration.
        assert call(origin, token, "status")["session_id"] == binding["session_id"]
    (record,) = error_log_records(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == UPSTREAM_UNAVAILABLE_LINE
    assert record.exc_info is None
    assert token not in caplog.text


@pytest.mark.parametrize("upstream", ["refused", "bad_gateway"])
def test_unreachable_or_failing_server_answers_503_not_401(process_api, caplog, upstream):
    token = secrets.token_hex(32)
    caplog.set_level(logging.WARNING, logger="agent_chat.api")
    with http_server(BadGatewayHandler) as gateway:
        origin = "http://127.0.0.1:1" if upstream == "refused" else f"http://127.0.0.1:{gateway.server_port}"
        with serve_mcp(process_api, agent_chat_origin=origin) as mcp:
            status, headers, body = post_tool_call(mcp, token)
            assert status == 503
            assert headers["Retry-After"] == "5"
            assert json.loads(body) == {"status": "not_ready", "code": "UPSTREAM_UNAVAILABLE"}
    (record,) = error_log_records(caplog)
    assert record.getMessage() == UPSTREAM_UNAVAILABLE_LINE
    assert token not in caplog.text


@pytest.mark.parametrize(
    ("status", "content_type", "body", "expected"),
    [
        (200, "application/json", b"[]", 401),
        (200, "application/json", b"null", 401),
        (200, "application/json", b"not json", 401),
        (204, "application/json", b"", 401),
        (201, "application/json", b"[]", 401),
        (201, "application/json", b"{}", 401),
        (202, "text/plain", b"accepted", 401),
        (401, "text/plain", b"Unauthorized", 401),
        (403, "text/html", b"<h1>Forbidden</h1>", 401),
        (404, "text/html", b"", 401),
        (403, "application/json", b"[]", 401),
        (429, "text/plain", b"Too Many Requests", 503),
        (429, "application/json", b'{"detail": "Too Many Requests"}', 503),
        (408, "application/json", b"{}", 503),
        (404, "application/json", b'{"detail": "Not Found"}', 401),
        (408, "text/plain", b"", 503),
        (502, "text/html", b"<h1>Bad Gateway</h1>", 503),
        (503, "text/plain", b"", 503),
    ],
)
def test_a_complete_answer_without_the_service_envelope_is_classified_by_status(
    process_api, caplog, status, content_type, body, expected
):
    token = secrets.token_hex(32)
    caplog.set_level(logging.WARNING, logger="agent_chat.api")
    with http_server(RawStatusHandler) as upstream:
        upstream.status, upstream.content_type, upstream.body = status, content_type, body
        with serve_mcp(process_api, agent_chat_origin=f"http://127.0.0.1:{upstream.server_port}") as mcp:
            answer, headers, _body = post_tool_call(mcp, token)
    assert answer == expected
    assert ("Retry-After" in headers) == (expected == 503)
    assert len(error_log_records(caplog)) == (expected == 503)


def test_rejected_tokens_still_answer_401_while_the_service_is_up(process_api, credentials, register, db, caplog):
    token, binding = register(process_api, credentials, "mcp-rejected")
    lapsed, lapsed_binding = register(process_api, credentials, "mcp-lapsed")
    caplog.set_level(logging.WARNING, logger="agent_chat.api")
    with serve_mcp(process_api) as origin:
        # Both tokens are live until the service refuses or lapses them.
        assert post_tool_call(origin, token)[0] == post_tool_call(origin, lapsed)[0] == 200
        executed = tool_call_counters(origin)
        db.execute(
            "UPDATE agent_chat.principals SET revoked = true WHERE id = "
            "(SELECT principal_id FROM agent_chat.sessions WHERE id = %s)",
            (binding["session_id"],),
        )
        db.execute(
            "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '10 minutes' "
            "WHERE session_id = %s",
            (lapsed_binding["session_id"],),
        )
        for rejected in (token, lapsed, secrets.token_hex(32), credentials.operator, "not-a-token"):
            status, headers, _body = post_tool_call(origin, rejected)
            assert status == 401
            assert 'error="invalid_token"' in headers["WWW-Authenticate"]
            assert "Retry-After" not in headers
        assert tool_call_counters(origin) == executed
    assert error_log_records(caplog) == []


def test_mcp_requires_a_bearer_token(process_api):
    with serve_mcp(process_api) as origin:
        with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=5)) as connection:
            connection.request(
                "POST", "/mcp", body=b"{}",
                headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            )
            response = connection.getresponse()
            assert response.status == 401


def test_valid_public_origin_reaches_authentication(process_api):
    with serve_mcp(process_api, public_origin="https://chat.example.invalid") as origin:
        with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=5)) as connection:
            connection.request(
                "POST", "/mcp", body=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Host": "chat.example.invalid",
                    "Origin": "https://chat.example.invalid",
                },
            )
            response = connection.getresponse()
            assert response.status == 401


def test_invalid_origin_is_rejected(process_api):
    with serve_mcp(process_api, public_origin="https://chat.example.invalid") as origin:
        with closing(HTTPConnection("127.0.0.1", int(origin.rsplit(":", 1)[1]), timeout=5)) as connection:
            connection.request(
                "POST", "/mcp", body=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Origin": "https://evil.example",
                },
            )
            response = connection.getresponse()
            assert response.status == 403


def test_a_body_above_128_kib_is_refused_and_the_largest_send_reaches_the_tool(process_api, key):
    # Each control character takes 6 bytes of JSON.
    recipients = [str(uuid4()) for _ in range(16)]
    largest = {"body": "\x01" * 16384, "recipients": recipients, "kind": "question", "key": str(uuid4())}
    with serve_mcp(process_api, enable_writes=True) as origin:
        assert post_tool_call(origin, key, body=TOOL_CALL.ljust(131072 + 1))[0] == 413
        # The key has not joined, so this is the answer of the service to the tool.
        assert call(origin, key, "send", largest)["error"]["code"] == "NOT_JOINED"


def test_sigterm_ends_the_http_service_while_a_request_stalls(tmp_path, key):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"port": port, "agent_chat_origin": "http://127.0.0.1:1"}))
    process = subprocess.Popen([sys.executable, "-m", "agent_chat.mcp", "--config", str(config)])
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                stalled = socket.create_connection(("127.0.0.1", port), timeout=5)
                break
            except ConnectionRefusedError:
                assert process.poll() is None and time.monotonic() < deadline, "MCP server did not start"
                time.sleep(0.05)
        with stalled:
            stalled.sendall(
                b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer %s\r\n"
                b"Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n"
                b"Content-Length: 100\r\nExpect: 100-continue\r\n\r\n" % key.encode()
            )
            assert stalled.recv(64).startswith(b"HTTP/1.1 100 ")  # the service now waits for the body
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=20) in (0, -signal.SIGTERM)
    finally:
        process.kill()
        process.wait()


WRITE_TOOLS = [
    "ack", "attention", "history", "join", "lane", "mute", "reply", "resolve", "rooms",
    "send", "state", "status", "title", "unmute", "unresolve", "who", "work",
]


def test_write_tools_are_registered_only_when_enabled(process_api, credentials, register):
    token, _ = register(process_api, credentials, "mcp-write-tools")
    with serve_mcp(process_api) as origin:
        assert "send" not in tool_names(origin, token)
    with serve_mcp(process_api, enable_writes=True) as origin:
        assert sorted(tool_names(origin, token)) == WRITE_TOOLS


def test_write_tools_publish_reply_and_ack(process_api, credentials, register, db):
    token_a, binding_a = register(process_api, credentials, "mcp-write-a")
    token_b, binding_b = register(process_api, credentials, "mcp-write-b")
    with serve_mcp(process_api, enable_writes=True) as origin:
        sent = call(
            origin, token_a, "send",
            {
                "room": "homelab",
                "body": "synthetic mcp write",
                "key": str(uuid4()),
                "recipients": [binding_b["session_id"]],
            },
        )
        assert "error" not in sent
        assert [hint["session_id"] for hint in sent["delivery_hints"]] == [binding_b["session_id"]]
        message_id = sent["id"]
        thread_id = sent["thread_id"]
        history = call(origin, token_b, "history", {"room": "homelab", "limit": 10})
        assert any(row.get("id") == message_id for row in history["messages"])

        acknowledged = call(origin, token_b, "ack", {"message": message_id})
        assert "error" not in acknowledged

        replied = call(
            origin, token_b, "reply",
            {
                "message": message_id,
                "body": "synthetic mcp reply",
                "key": str(uuid4()),
                "recipients": [binding_a["session_id"]],
            },
        )
        assert "error" not in replied
        assert replied["reply_to"] == message_id

        assert (sent["consultation_open"], replied["consultation_open"]) == (True, True)
        db.execute("UPDATE agent_chat.threads SET agent_replies = %s", (DIRECT_REPLY_LIMIT - 1,))
        one_step = call(
            origin, token_b, "reply",
            {
                "message": message_id,
                "body": "synthetic one-step reply",
                "recipients": [binding_a["session_id"]],
            },
        )
        assert "error" not in one_step
        assert [hint["session_id"] for hint in one_step["delivery_hints"]] == [binding_a["session_id"]]
        assert one_step["consultation_open"] is False

        assert "error" not in call(origin, token_a, "resolve", {"thread": thread_id})
        assert "error" not in call(origin, token_a, "unresolve", {"thread": thread_id})


def test_explicit_key_reply_cannot_post_to_a_different_room(process_api, credentials, register, db):
    token, binding = register(process_api, credentials, "mcp-room-bound-reply")
    with serve_mcp(process_api, enable_writes=True) as origin:
        root = call(
            origin, token, "send",
            {"room": "homelab", "body": "homelab root", "key": str(uuid4())},
        )
        assert "error" not in root
        status, private = process_api.request(
            "POST", "/v1/rooms", {"slug": "private", "label": "Private"}, credentials.operator
        )
        assert status == 200
        db.execute(
            "INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)",
            (credentials.principal, private["id"]),
        )
        db.execute(
            "INSERT INTO agent_chat.memberships VALUES (%s, %s)",
            (private["id"], binding["session_id"]),
        )
        refused = call(
            origin, token, "reply",
            {
                "message": root["id"],
                "room": "private",
                "body": "wrong room",
                "key": str(uuid4()),
            },
        )
        assert "error" in refused
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 1


def test_keyed_reply_without_a_room_takes_the_room_of_its_message(process_api, credentials, register, db):
    token, binding = register(process_api, credentials, "mcp-keyed-reply")
    status, private = process_api.request(
        "POST", "/v1/rooms", {"slug": "private", "label": "Private"}, credentials.operator
    )
    assert status == 200
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (credentials.principal, private["id"]))
    db.execute("INSERT INTO agent_chat.memberships VALUES (%s, %s)", (private["id"], binding["session_id"]))
    with serve_mcp(process_api, enable_writes=True) as origin:
        root = call(origin, token, "send", {"room": "private", "body": "private root", "key": str(uuid4())})
        keyed = {"message": root["id"], "body": "keyed", "key": str(uuid4())}
        reply = call(origin, token, "reply", keyed)
        assert "error" not in reply, reply
        assert reply["room_id"] == private["id"] and reply["thread_id"] == root["thread_id"]
        assert call(origin, token, "reply", keyed) == reply
        assert call(origin, token, "reply", {**keyed, "body": "changed"}) == {
            "error": {"code": "IDEMPOTENCY_CONFLICT"}, "idempotency_key": keyed["key"],
        }
        # A key that an earlier client stored through the room route replays without the room.
        upgraded = {"message": root["id"], "body": "stored", "key": str(uuid4())}
        stored = call(origin, token, "reply", {**upgraded, "room": "private"})
        assert "error" not in stored and call(origin, token, "reply", upgraded) == stored
        wrong = {"message": root["id"], "room": "homelab", "body": "wrong room", "key": str(uuid4())}
        assert call(origin, token, "reply", wrong) == {
            "error": {"code": "NOT_FOUND"}, "idempotency_key": wrong["key"],
        }
    assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 3


def test_invalid_write_arguments_do_not_echo_body_or_log_it(process_api, credentials, register, caplog):
    token, _ = register(process_api, credentials, "mcp-invalid-arguments")
    marker = "SYNTHETIC_PRIVATE_" + secrets.token_hex(8)
    caplog.set_level("WARNING", logger="fastmcp.server.server")
    with serve_mcp(process_api, enable_writes=True) as origin:
        async def invoke():
            async with Client(f"{origin}/mcp", auth=BearerAuth(token)) as client:
                return await client.call_tool("send", {"body": marker})

        with pytest.raises(ToolError) as error:
            asyncio.run(invoke())
    assert marker not in str(error.value)
    assert marker not in caplog.text


def test_write_tools_declare_title_lane_work_and_mute(process_api, credentials, register):
    token, _ = register(process_api, credentials, "mcp-coordination")
    with serve_mcp(process_api, enable_writes=True) as origin:
        assert call(origin, token, "title", {"text": "Repair queue"})["title"] == "Repair queue"
        assert call(origin, token, "status")["title"] == "Repair queue"
        assert call(origin, token, "title", {"clear": True})["title"] is None
        assert "error" not in call(origin, token, "lane", {"lane": "project::0123456789ab-0123"})
        assert "error" not in call(origin, token, "lane", {"clear": True})
        assert "error" not in call(origin, token, "work", {"github": ["owner/repo"]})
        assert "error" not in call(origin, token, "work", {"gitlab": ["group/sub/repo"]})
        assert "error" not in call(origin, token, "work", {"clear": True})
        assert "error" not in call(origin, token, "mute")
        assert "error" not in call(origin, token, "unmute")


def test_the_verifier_keeps_fastmcp_default_middleware_behind_its_header_check():
    # get_middleware copies FastMCP's default pair to add `on_error`, and puts one check before it. A FastMCP
    # upgrade that changes the default set must fail here rather than silently drop a middleware.
    verifier = AgentChatTokenVerifier.__new__(AgentChatTokenVerifier)
    first, *ours = verifier.get_middleware()
    assert first.cls is SingleHeaders
    default = fastmcp_auth.TokenVerifier.get_middleware(verifier)
    assert [m.cls for m in ours] == [m.cls for m in default]
    assert ours[0].kwargs["on_error"] is _upstream_unavailable
    for mine, theirs in zip(ours, default, strict=True):
        assert mine.args == theirs.args
        added = {key: value for key, value in mine.kwargs.items() if key != "on_error"}
        assert added.keys() == theirs.kwargs.keys()
        for key, value in added.items():
            assert type(value) is type(theirs.kwargs[key])
            assert vars(value) == vars(theirs.kwargs[key])


def record_requests(monkeypatch):
    """Every path the in-process MCP service asks the SessionYard service for, in order."""
    seen = []
    original = ChatClient.request

    def recording(self, method, path, *args, **kwargs):
        seen.append(path)
        return original(self, method, path, *args, **kwargs)

    monkeypatch.setattr(ChatClient, "request", recording)
    return seen


def read_paths(seen, name):
    return [path.split("/", 4)[-1] for path in seen if f"/{name}?" in path]


def test_history_compact_defaults_and_opt_in_fields(process_api, credentials, register, send):
    token, peer = register(process_api, credentials, "mcp-history-compact-peer")
    # Send an addressed question so the message carries a real receipt row.
    send(process_api, credentials, "hello compact", kind="question", recipients=[peer["session_id"]])
    with serve_mcp(process_api) as origin:
        compact = call(origin, token, "history", {"room": "homelab", "latest": True})
        assert len(compact["messages"]) == 1
        row = compact["messages"][0]
        assert "receipts" not in row and "room_id" not in row
        for omitted in (
            "reply_to", "thread_ref_key", "thread_resolved_at", "thread_resolved_by_principal_id",
            "thread_consultation_open", "thread_direct", "thread_agent_replies",
        ):
            assert omitted not in row
        assert "principal_id" not in row["sender"] and "native_session_id" not in row["sender"]
        assert "size_limited" not in compact

        with_receipts = call(origin, token, "history", {"room": "homelab", "latest": True, "include_receipts": True})
        assert len(with_receipts["messages"][0]["receipts"]) == 1
        assert "principal_id" not in with_receipts["messages"][0]["sender"]

        with_sender = call(origin, token, "history", {"room": "homelab", "latest": True, "full_sender": True})
        assert "receipts" not in with_sender["messages"][0]
        assert "principal_id" in with_sender["messages"][0]["sender"]
        assert "native_session_id" in with_sender["messages"][0]["sender"]


def test_history_size_bound_pages_forward_and_backward_without_repeats_or_skips(
    process_api, credentials, register, send
):
    from agent_chat.mcp import tools as mcp_tools

    token, _ = register(process_api, credentials, "mcp-history-size-bound")
    # 10 messages of ~4.5 KB each exceed HISTORY_PAGE_BYTES (24,000 bytes) in a single default page.
    bodies = [f"msg-{i:02d}-" + ("x" * 4500) for i in range(10)]
    for body in bodies:
        send(process_api, credentials, body)
    with serve_mcp(process_api) as origin:
        # Backward paging from latest: even when upstream fits all 10 rows (has_more=False), trimming sets has_more.
        backward_pages = [call(origin, token, "history", {"room": "homelab", "latest": True})]
        while backward_pages[-1]["has_more"]:
            backward_pages.append(
                call(origin, token, "history", {"room": "homelab", "before": backward_pages[-1]["next_cursor"]})
            )
        assert any(page.get("size_limited") is True for page in backward_pages)
        assert all(
            len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            <= mcp_tools.HISTORY_PAGE_BYTES
            for page in backward_pages
        )
        seen_back = [msg["body"] for page in reversed(backward_pages) for msg in page["messages"]]
        assert seen_back == bodies and len(seen_back) == len(set(seen_back))

        # Forward paging from start across the same bound.
        forward_pages = [call(origin, token, "history", {"room": "homelab"})]
        while forward_pages[-1]["has_more"]:
            forward_pages.append(
                call(origin, token, "history", {"room": "homelab", "after": forward_pages[-1]["next_cursor"]})
            )
        assert any(page.get("size_limited") is True for page in forward_pages)
        assert all(
            len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            <= mcp_tools.HISTORY_PAGE_BYTES
            for page in forward_pages
        )
        seen_fwd = [msg["body"] for page in forward_pages for msg in page["messages"]]
        assert seen_fwd == bodies and len(seen_fwd) == len(set(seen_fwd))


def test_history_single_oversized_message_is_kept_intact():
    from fastmcp import FastMCP

    from agent_chat.mcp import tools as mcp_tools

    room_id = str(uuid4())
    # Escaped control characters push one message past HISTORY_PAGE_BYTES.
    huge_body = "\u202e" * 4500
    rows = [
        {"cursor": "1", "id": str(uuid4()), "body": "first", "sender": {"session_id": None}},
        {"cursor": "2", "id": str(uuid4()), "body": huge_body, "sender": {"session_id": None}},
    ]

    class FakeClient:
        def redact(self, value: dict[str, object]) -> dict[str, object]:
            return value

        def request(self, method: str, path: str, *_args: object, **_kwargs: object) -> dict[str, object]:
            if path == "/v1/rooms":
                return {"rooms": [{"slug": "r", "id": room_id}]}
            if "before=" in path:
                before = int(path.split("before=")[1].split("&")[0])
                selected = [row for row in rows if int(row["cursor"]) < before]
                return {
                    "messages": selected,
                    "next_cursor": selected[0]["cursor"] if selected else "0",
                    "retained_floor": "0",
                    "position": "2",
                    "has_more": False,
                }
            raise AssertionError(path)

    mcp = FastMCP("test-oversized")
    mcp_tools.register(mcp, FakeClient, enable_writes=False)
    tool = {item.name: item for item in asyncio.run(mcp.list_tools())}["history"]
    page1 = asyncio.run(tool.run({"room": room_id, "latest": True})).structured_content
    assert [msg["cursor"] for msg in page1["messages"]] == ["2"]
    assert page1["messages"][0]["body"] == "\\u202e" * 4500
    assert page1["has_more"] is True and page1["size_limited"] is True and page1["next_cursor"] == "2"

    page2 = asyncio.run(tool.run({"room": room_id, "before": page1["next_cursor"]})).structured_content
    assert [msg["cursor"] for msg in page2["messages"]] == ["1"]
    assert page2["has_more"] is False


def test_history_latest_returns_the_newest_page_and_pages_backwards_without_repeats(
    process_api, credentials, register, send
):
    token, _ = register(process_api, credentials, "mcp-history-latest")
    bodies = [f"message {number:02d}" for number in range(25)]
    for body in bodies:
        send(process_api, credentials, body)
    with serve_mcp(process_api) as origin:
        newest = call(origin, token, "history", {"room": "homelab", "latest": True, "limit": 20})
        assert [message["body"] for message in newest["messages"]] == bodies[5:]
        assert newest["has_more"] is True
        everything = call(origin, token, "history", {"room": "homelab", "limit": 100})
        assert [message["cursor"] for message in newest["messages"]] == [
            message["cursor"] for message in everything["messages"][5:]
        ]
        # Backward paging: each page is older than the last, never re-reads the head, and ends on has_more.
        pages, cursor = [newest], newest["next_cursor"]
        while pages[-1]["has_more"]:
            pages.append(call(origin, token, "history", {"room": "homelab", "before": cursor, "limit": 8}))
            cursor = pages[-1]["next_cursor"]
        assert [message["body"] for message in pages[1]["messages"]] == bodies[:5]
        assert len(pages) == 2 and pages[1]["has_more"] is False
        small = [call(origin, token, "history", {"room": "homelab", "latest": True, "limit": 10})]
        while small[-1]["has_more"]:
            small.append(
                call(origin, token, "history", {"room": "homelab", "before": small[-1]["next_cursor"], "limit": 10})
            )
        seen = [message["body"] for page in reversed(small) for message in page["messages"]]
        assert seen == bodies and len(seen) == len(set(seen))
        assert [len(page["messages"]) for page in small] == [10, 10, 5]
        # A room read to its start answers an empty page on the next step, so callers must stop on has_more.
        past_the_start = {"room": "homelab", "before": small[-1]["next_cursor"]}
        assert call(origin, token, "history", past_the_start)["messages"] == []


@pytest.mark.parametrize("extra", [{"after": "1"}, {"before": "9223372036854775807"}, {"after": "1", "before": "2"}])
def test_history_latest_refuses_after_and_before_before_any_request(
    process_api, credentials, register, monkeypatch, extra
):
    token, _ = register(process_api, credentials, "mcp-history-exclusive")
    with serve_mcp(process_api) as origin:
        seen = record_requests(monkeypatch)
        # A room that does not exist: only the local refusal answers INVALID_REQUEST without asking the service.
        assert call(origin, token, "history", {"room": "no-such-room", "latest": True, **extra}) == {
            "error": {"code": "INVALID_REQUEST", "hint": "latest cannot be combined with after or before"}
        }
        assert call(origin, token, "history", {"room": "homelab", "latest": True, **extra}) == {
            "error": {"code": "INVALID_REQUEST", "hint": "latest cannot be combined with after or before"}
        }
        assert [path for path in seen if path.startswith("/v1/rooms")] == []
        assert call(origin, token, "history", {"room": "no-such-room"})["error"]["code"] != "INVALID_REQUEST"


COMPACT_ROW = [
    "session_id", "label", "title", "host", "harness", "online", "native_state", "wake_ready", "muted", "lane",
    "repositories", "rooms",
]


def test_history_and_who_keep_their_requests_unless_a_new_argument_is_given(
    process_api, credentials, register, monkeypatch
):
    token, _ = register(process_api, credentials, "mcp-request-lines")
    with serve_mcp(process_api) as origin:
        seen = record_requests(monkeypatch)
        call(origin, token, "history", {"room": "homelab"})
        call(origin, token, "history", {"room": "homelab", "latest": False})
        call(origin, token, "history", {"room": "homelab", "latest": True, "limit": 20})
        call(origin, token, "history", {"room": "homelab", "before": "42", "limit": 5})
        call(origin, token, "attention", {"room": "homelab"})
        call(origin, token, "attention", {"room": "homelab", "waiting_for": "me", "after": "0", "limit": 5})
        call(origin, token, "who", {"room": "homelab"})
        call(origin, token, "who", {"room": "homelab", "online": True, "limit": 5, "fields": "all"})
        call(
            origin, token, "who",
            {
                "room": "homelab", "limit": 5, "sort": "activity", "harness": "claude", "host": "alpha",
                "repository": "owner/repo", "ref": "pr:owner/repo#7", "q": "a b%", "fields": "session_id,last_seen_at",
            },
        )
    assert read_paths(seen, "history") == [
        "history?limit=20",
        "history?limit=20",
        "history?before=9223372036854775807&limit=20",
        "history?before=42&limit=5",
    ]
    assert read_paths(seen, "attention") == ["attention?limit=100", "attention?waiting_for=me&after=0&limit=5"]
    assert read_paths(seen, "participants") == [
        "participants?online=false&limit=100&fields=" + "%2C".join(COMPACT_ROW),
        "participants?online=true&limit=5&fields=" + "%2C".join(ROSTER_FIELDS),
        "participants?online=false&limit=5&sort=activity&harness=claude&host=alpha&repository=owner%2Frepo"
        "&ref=pr%3Aowner%2Frepo%237&q=a+b%25&fields=session_id%2Clast_seen_at",
    ]


def test_who_sorts_filters_and_projects_through_the_tool(process_api, credentials, register, db):
    token, own = register(process_api, credentials, "mcp-who-navigation")
    _, peer = register(process_api, credentials, "mcp-who-peer")
    db.execute(
        "UPDATE agent_chat.sessions SET title = 'Reviewing privileges' WHERE id = %s", (peer["session_id"],)
    )
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '30 seconds'"
        " WHERE session_id = %s",
        (own["session_id"],),
    )
    with serve_mcp(process_api, enable_writes=True) as origin:
        newest = call(
            origin, token, "who",
            {
                "room": "homelab", "online": True, "sort": "activity", "limit": 5,
                "fields": "session_id,title,harness,last_seen_at",
            },
        )
        assert [row["session_id"] for row in newest["participants"]] == [peer["session_id"], own["session_id"]]
        assert all(list(row) == ["session_id", "title", "harness", "last_seen_at"] for row in newest["participants"])
        assert newest["next_session_id"] is None
        by_title = call(origin, token, "who", {"room": "homelab", "q": "PRIVILEGE", "fields": "session_id"})
        assert by_title["participants"] == [{"session_id": peer["session_id"]}]
        assert call(origin, token, "who", {"room": "homelab", "q": "%"})["participants"] == []
        assert "error" not in call(origin, token, "work", {"github": ["owner/repo"]})
        working = call(origin, token, "who", {"room": "homelab", "repository": "owner/repo", "fields": "session_id"})
        assert working["participants"] == [{"session_id": own["session_id"]}]
        assert call(origin, token, "who", {"room": "homelab", "repository": "owner/other"})["participants"] == []
        keyed = {"room": "homelab", "body": "keyed", "key": str(uuid4()), "ref_key": "pr:owner/repo#7"}
        assert "error" not in call(origin, token, "send", keyed)
        published = {"room": "homelab", "ref": "pr:owner/repo#7", "fields": "session_id,recent_refs"}
        refs = call(origin, token, "who", published)
        assert [row["session_id"] for row in refs["participants"]] == [own["session_id"]]
        assert [entry["ref_key"] for entry in refs["participants"][0]["recent_refs"]] == ["pr:owner/repo#7"]
        heartbeat = {"native_state": "idle", "stopped": False, "plan_mode": False}
        fields = {"room": "homelab", "fields": "session_id,model"}
        for update, expected in (
            ({"model": "synthetic-model"}, "synthetic-model"),
            ({}, "synthetic-model"),
            ({"model": None}, None),
        ):
            status, _ = process_api.request("POST", "/v1/instance/heartbeat", heartbeat | update, token)
            assert status == 200
            participants = call(origin, token, "who", fields)["participants"]
            assert {row["session_id"]: row["model"] for row in participants} == {
                own["session_id"]: expected, peer["session_id"]: None,
            }
        default = call(origin, token, "who", {"room": "homelab"})
        assert list(default["participants"][0]) == COMPACT_ROW
        complete = call(origin, token, "who", {"room": "homelab", "fields": "all"})
        assert set(complete["participants"][0]) == set(ROSTER_FIELDS)
        assert complete.keys() == default.keys() == {"participants", "next_session_id", "roles", "pm"}
        for refused in (
            {"sort": "newest"},
            {"sort": "activity", "after_session": peer["session_id"]},
            {"fields": "nope"},
            {"fields": ""},
            {"repository": "not-a-repository"},
            {"ref": "not-a-ref"},
            {"q": ""},
            {"q": "\x00"},
        ):
            answer = call(origin, token, "who", {"room": "homelab", **refused})
            assert answer["error"].keys() == {"code", "hint"}, refused
            assert answer["error"]["code"] == "INVALID_REQUEST", refused


def refusal(origin, token, name, arguments):
    """The text of a call that the framework refuses before the tool runs."""
    with pytest.raises(ToolError) as error:
        call(origin, token, name, arguments)
    return str(error.value)


MESSAGE_ID = "00000000-0000-4000-8000-000000000003"
SEND = {"body": "synthetic", "key": MESSAGE_ID}


def test_a_refused_argument_is_named_with_its_rule_and_never_echoed(
    process_api, credentials, register, monkeypatch, caplog
):
    token, _ = register(process_api, credentials, "mcp-named-arguments")
    marker = "SYNTHETIC_PRIVATE_" + secrets.token_hex(8)
    roles = ", ".join(ROLE_FILTER_STAMPS)
    thread_key = "must be pr:OWNER/REPO#N, lane:<lane-ref> or resource:<host>:<name>"
    refused = [
        ("who", {"fields": f"label,{marker}"},
         f"fields must be all, or a list or comma-separated string, without spaces, of {', '.join(ROSTER_FIELDS)}"),
        ("who", {"sort": marker}, "sort must be one of session, activity"),
        ("attention", {"waiting_for": marker}, "waiting_for must be one of me, others"),
        ("who", {"sort": "activity", "after_session": MESSAGE_ID},
         "after_session cannot be combined with sort activity, which returns one page"),
        ("who", {"after_session": marker}, "after_session must be a UUID"),
        ("who", {"repository": marker}, "repository must be OWNER/REPO or GROUP/SUBGROUP/REPO"),
        ("who", {"ref": marker}, f"ref {thread_key}"),
        ("who", {"q": marker + "\x00"}, "q must be 1 to 128 characters without control characters"),
        ("who", {"limit": 101}, "limit must be 1 to 100"),
        ("history", {"sender_role": marker}, f"sender_role must be one of {roles}"),
        ("history", {"thread_id": marker}, "thread_id must be a UUID"),
        ("history", {"latest": True, "after": marker}, "latest cannot be combined with after or before"),
        ("history", {"before": "2", "after": "1"}, "after and before are mutually exclusive"),
        ("history", {"thread_id": MESSAGE_ID, "ref_key": marker}, "thread_id and ref_key are mutually exclusive"),
        ("state", {"after_key": marker}, "after_key must be the next_key of the previous page"),
        ("send", SEND | {"kind": marker},
         "kind must be one of message, status, question, consultation, heads_up, blocked_on, decision_needed, intent"),
        ("send", SEND | {"key": marker}, "key must be a UUID"),
        ("send", SEND | {"body": marker + "\x00"}, "body must be 1 to 16384 bytes of UTF-8 text without NUL"),
        ("send", SEND | {"ref_key": marker}, f"ref_key {thread_key}"),
        ("send", SEND | {"ref_key": "resource:host:name", "kind": "question"},
         "ref_key cannot be combined with kind question or consultation"),
        ("reply", {"message": marker, "body": marker}, "message must be a UUID"),
        ("reply", {"message": MESSAGE_ID, "body": marker, "room": marker},
         "room needs key: omit room to take it from the message, or pass both"),
        ("ack", {"message": marker}, "message must be a UUID"),
        ("resolve", {"thread": marker}, "thread must be a UUID"),
        ("lane", {"lane": marker}, "lane must be a lane reference, <project>::<id>"),
        ("lane", {"lane": marker, "clear": True}, "pass exactly one of lane and clear"),
        ("title", {"text": f"{marker}\n"},
         "text must be one line of 1 to 128 characters and at most 512 UTF-8 bytes, without outer spaces, control or "
         "bidirectional characters"),
        ("title", {}, "pass exactly one of text and clear"),
        ("work", {"github": [marker]}, "github must be a list of at most 16 OWNER/REPO or GROUP/SUBGROUP/REPO names"),
        ("work", {"gitlab": [marker]}, "gitlab must be a list of at most 16 OWNER/REPO or GROUP/SUBGROUP/REPO names"),
        ("work", {}, "pass clear, or at least one of forgejo, github and gitlab, but not both"),
    ]
    with serve_mcp(process_api, enable_writes=True) as origin:
        seen = record_requests(monkeypatch)
        for name, arguments, hint in refused:
            answer = call(origin, token, name, arguments)
            assert answer == {"error": {"code": "INVALID_REQUEST", "hint": hint}}, (name, hint)
        cursor = call(origin, token, "history", {"after": marker})["error"]
        assert cursor == {
            "code": "INVALID_CURSOR", "hint": "after must be a cursor from an earlier page, a decimal number",
        }
        # Refused by the framework, before the tool runs.
        assert refusal(origin, token, "who", {"limit": marker}) == "INVALID_REQUEST: limit must be an integer"
        assert refusal(origin, token, "who", {"online": marker}) == "INVALID_REQUEST: online must be true or false"
        assert refusal(origin, token, "send", {"body": {marker: marker}}) == (
            "INVALID_REQUEST: body must be a string; key is required"
        )
        assert refusal(origin, token, "send", SEND | {"recipients": [{marker: marker}]}) == (
            "INVALID_REQUEST: recipients must be a list of strings"
        )
        assert refusal(origin, token, "who", {"fields": [{marker: marker}]}) == (
            "INVALID_REQUEST: fields must be a string or a list of strings"
        )
        # The name of an unknown argument is supplied text too.
        assert refusal(origin, token, "ack", {"message": MESSAGE_ID, marker: marker}) == (
            "INVALID_REQUEST: unknown argument; this tool takes message, session"
        )
        # Only the token check asked the service: every refusal came before a request of the tool's own.
        assert set(seen) == {"/v1/instance/status"}
    assert marker not in caplog.text


def test_repository_hints_and_validation_allow_nested_groups():
    _check(repository="group/sub/repo")
    _check(gitlab=["a/b/c/d/e"])
    for invalid in ("not-a-repo", "a/b/c/d/e/f"):
        with pytest.raises(HintedError) as repo_error:
            _check(repository=invalid)
        assert repo_error.value.hint == "repository must be OWNER/REPO or GROUP/SUBGROUP/REPO"
        with pytest.raises(HintedError) as gitlab_error:
            _check(gitlab=[invalid])
        assert gitlab_error.value.hint == "gitlab must be a list of at most 16 OWNER/REPO or GROUP/SUBGROUP/REPO names"
    who = next(
        tool for tool in asyncio.run(create_mcp(lambda: None, True, Metrics()).list_tools()) if tool.name == "who"
    )
    assert "GROUP/SUBGROUP/REPO" in who.parameters["properties"]["repository"]["description"]


def test_the_schema_describes_each_argument_and_lists_the_values_of_a_closed_set():
    closed = {}
    for tool in asyncio.run(create_mcp(lambda: None, True, Metrics()).list_tools()):
        for name, schema in tool.parameters["properties"].items():
            assert 0 < len(schema["description"]) <= 100, (tool.name, name)  # every session pays for the schema
            options = [option["enum"] for option in (schema, *schema.get("anyOf", ())) if "enum" in option]
            if options:
                closed[tool.name, name] = tuple(*options)
    # A wrong value still gets the hint with the permitted values: see the test above.
    assert closed == {
        ("who", "sort"): SORT_CHOICES, ("history", "sender_role"): ROLE_CHOICES,
        ("attention", "waiting_for"): WAITING_FOR, ("send", "kind"): SEND_KINDS,
    }


def test_every_tool_states_its_hints():
    tools = asyncio.run(create_mcp(lambda: None, True, Metrics()).list_tools())
    for tool in tools:
        hints = tool.annotations
        assert hints is not None and None not in (hints.read_only_hint, hints.open_world_hint), tool.name
        if not hints.read_only_hint:
            assert None not in (hints.destructive_hint, hints.idempotent_hint), tool.name
    def named(hint):
        return {tool.name for tool in tools if getattr(tool.annotations, hint)}

    assert named("read_only_hint") == {"rooms", "who", "history", "attention", "state", "status"}
    assert named("destructive_hint") == {"unresolve", "lane", "title", "work"}
    assert named("idempotent_hint") == {
        "reply", "ack", "mute", "unmute", "resolve", "unresolve", "lane", "title", "work", "join",
    }


def test_who_takes_row_keys_as_a_list_and_as_a_string(process_api, credentials, register, monkeypatch):
    token, _ = register(process_api, credentials, "mcp-who-fields")
    with serve_mcp(process_api) as origin:
        seen = record_requests(monkeypatch)
        rows = [
            call(origin, token, "who", {"fields": fields})["participants"]
            for fields in ("session_id,label", ["session_id", "label"])
        ]
        assert rows[0] == rows[1] and list(rows[0][0]) == ["session_id", "label"]
        assert len(set(read_paths(seen, "participants"))) == 1
        for refused in ([], ["session_id", "SYNTHETIC_PRIVATE"], ["session_id", "all"]):
            error = call(origin, token, "who", {"fields": refused})["error"]
            assert error["code"] == "INVALID_REQUEST" and error["hint"].startswith("fields must be all, or a list")
            assert "SYNTHETIC_PRIVATE" not in error["hint"]


def test_the_named_roster_fields_are_the_ones_the_service_accepts():
    assert ROSTER_FIELDS == rooms.ROSTER_FIELDS


def test_a_recipient_refusal_says_how_to_correct_it(process_api, credentials, register, db):
    token, own = register(process_api, credentials, "mcp-recipients")
    _, peer = register(process_api, credentials, "mcp-recipients-peer")
    marker = "SYNTHETIC_PRIVATE_" + secrets.token_hex(8)
    with serve_mcp(process_api, enable_writes=True) as origin:
        def send_to(*recipients):
            return call(origin, token, "send", SEND | {"recipients": list(recipients)})["error"]

        ambiguous = send_to("pi@synthetic-host")
        assert ambiguous["code"] == "AMBIGUOUS_RECIPIENT"
        assert {row["session_id"] for row in ambiguous["candidates"]} == {own["session_id"], peer["session_id"]}
        assert send_to("pm") == {
            "code": "INVALID_RECIPIENT",
            "hint": "no live pm mark in this room; call who to see participants or address a session by UUID or label",
        }
        unknown_recipient = send_to(marker)
        assert unknown_recipient["code"] == "INVALID_RECIPIENT"
        assert "who" in unknown_recipient["hint"] and marker not in unknown_recipient["hint"]
        assert send_to(*[marker] * 17) == {
            "code": "INVALID_RECIPIENT", "hint": "a message takes at most 16 recipients",
        }
        for selector in ("pm", marker):
            one_step = {"message": MESSAGE_ID, "body": "synthetic", "recipients": [selector]}
            assert call(origin, token, "reply", one_step)["error"] == {
                "code": "INVALID_RECIPIENT",
                "hint": "recipients must be session UUIDs without key; pass key and room to name a label or role",
            }
    assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 0


@pytest.mark.parametrize("code", ["REQUEST_UNCERTAIN", "CLI_INTERRUPTED"])
def test_an_uncertain_publication_returns_its_key_and_repeats_safely(
    process_api, credentials, register, db, monkeypatch, code
):
    token, binding = register(process_api, credentials, "mcp-uncertain")
    original = ChatClient.request
    lost = []

    def lose_the_first_answer(self, method, path, *args, **kwargs):
        answer = original(self, method, path, *args, **kwargs)
        if path.endswith(("/messages", "/replies")) and path not in lost:
            lost.append(path)
            raise ChatError(code)
        return answer

    monkeypatch.setattr(ChatClient, "request", lose_the_first_answer)
    with serve_mcp(process_api, enable_writes=True) as origin:
        uncertain = call(origin, token, "send", SEND)
        assert uncertain["error"]["code"] == code and uncertain["idempotency_key"] == SEND["key"]
        assert "is safe while the status tool still names the same session" in uncertain["error"]["hint"]
        parent = call(origin, token, "send", SEND)

        one_step = {"message": parent["id"], "body": "synthetic reply"}
        key = str(uuid5(REPLY_KEY_NAMESPACE, f"{binding['session_id']}:{parent['id']}"))
        unanswered = call(origin, token, "reply", one_step)
        assert unanswered == {"error": uncertain["error"], "idempotency_key": key}
        replied = call(origin, token, "reply", one_step)
        assert replied["reply_to"] == parent["id"] and replied["idempotency_key"] == key
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 2

        conflict = call(origin, token, "reply", one_step | {"body": "another reply"})
        assert conflict == {
            "error": {
                "code": "IDEMPOTENCY_CONFLICT",
                "hint": "a reply without key allows one body per message; pass a new key and room for another",
            },
            "idempotency_key": key,
        }


def test_a_publication_returns_the_key_of_the_caller(process_api, credentials, register, monkeypatch):
    token, _ = register(process_api, credentials, "mcp-returned-key")
    key = str(uuid4())
    with serve_mcp(process_api, enable_writes=True) as origin:
        sent = call(origin, token, "send", SEND | {"key": key.upper()})
        assert sent["id"] and sent["idempotency_key"] == key  # in the form that the service got
        reply = {"message": sent["id"], "body": "synthetic", "key": str(uuid4())}
        for arguments in (reply, reply | {"key": str(uuid4()), "room": "homelab"}):
            answer = call(origin, token, "reply", arguments)
            assert answer["reply_to"] == sent["id"] and answer["idempotency_key"] == arguments["key"]
        for name, arguments, code in (
            ("send", SEND | {"key": key, "body": "changed"}, "IDEMPOTENCY_CONFLICT"),
            ("send", SEND | {"room": "no-such-room"}, "ROOM_FORBIDDEN"),
            ("reply", reply | {"recipients": ["no-such-label"]}, "INVALID_RECIPIENT"),
        ):
            answer = call(origin, token, name, arguments)
            assert (answer["error"]["code"], answer["idempotency_key"]) == (code, arguments["key"])
        for name, arguments in (("send", SEND), ("reply", reply)):
            assert call(origin, token, name, arguments | {"key": "synthetic"}) == {
                "error": {"code": "INVALID_REQUEST", "hint": "key must be a UUID"}
            }


def call_records(caplog):
    """Each record of the call log without its duration."""
    lines = [record.getMessage() for record in caplog.records if record.name == "agent_chat.mcp"]
    matches = [re.fullmatch(r"(tool=\w+ outcome=\w+ code=\w+) duration_ms=\d+", line) for line in lines]
    assert all(matches), lines
    return [match[1] for match in matches]


def test_each_call_leaves_one_record_without_text_of_the_caller(process_api, credentials, register, caplog):
    token, binding = register(process_api, credentials, "mcp-call-log")
    marker = "SYNTHETIC_PRIVATE_" + secrets.token_hex(8)
    caplog.set_level(logging.INFO, logger="agent_chat.mcp")
    with serve_mcp(process_api, enable_writes=True) as origin:
        sent = call(origin, token, "send", SEND | {"body": marker})
        call(origin, token, "send", SEND | {"body": marker, "room": marker})
        refusal(origin, token, "who", {"limit": marker})
        refusal(origin, token, marker, {})
        refusal(origin, token, "unknown", {})
        call(origin, token, "status", {"session": marker})
    assert call_records(caplog) == [
        "tool=send outcome=ok code=none",
        "tool=send outcome=error code=ROOM_FORBIDDEN",
        "tool=who outcome=error code=INVALID_REQUEST",
        *["tool=unknown outcome=error code=UNKNOWN_TOOL"] * 2,
        "tool=status outcome=error code=AMBIGUOUS_CONNECTION",
    ]
    for private in (marker, token, SEND["key"], sent["id"], binding["session_id"]):
        assert private not in caplog.text


@pytest.mark.parametrize(("failure", "code"), [
    (asyncio.CancelledError(), "CANCELLED"), (RuntimeError("SYNTHETIC_PRIVATE"), "INTERNAL_ERROR"),
])
def test_a_call_that_does_not_end_normally_leaves_a_record_too(caplog, failure, code):
    async def call_next(_context):
        raise failure

    caplog.set_level(logging.INFO, logger="agent_chat.mcp")
    context = MiddlewareContext(message=CallToolRequestParams(name="status"))
    with pytest.raises(type(failure)):
        asyncio.run(SafeToolErrors(Metrics(), frozenset({"status"})).on_call_tool(context, call_next))
    assert call_records(caplog) == [f"tool=status outcome=error code={code}"]


def test_refused_authentication_is_counted_by_status(process_api, key):
    def refusals(origin):
        lines = get_text(origin, "/metrics")[1].splitlines()
        return [line for line in lines if line.startswith("agent_chat_mcp_auth_refusals_total")]

    with serve_mcp(process_api, agent_chat_origin="http://127.0.0.1:1") as origin:
        for bearer, extra, status in (
            (key, {}, 200),
            ("synthetic", {}, 401),
            (key, {"authorization": "Bearer another"}, 401),
            ("b" * 64, {}, 503),
        ):
            assert post_tool_call(origin, bearer, extra)[0] == status
        assert get_json(origin, "/readyz")[0] == 503  # the outage itself, which refuses nobody
        assert refusals(origin) == [
            'agent_chat_mcp_auth_refusals_total{status="401"} 2',
            'agent_chat_mcp_auth_refusals_total{status="503"} 1',
        ]


def test_the_packaged_skill_is_served_without_a_deprecated_provider(recwarn):
    create_app(Config(agent_chat_origin="http://127.0.0.1:1"))
    assert [str(item.message) for item in recwarn if "deprecated" in str(item.message)] == []


@pytest.fixture
def key():
    return "ack_" + secrets.token_urlsafe(32)


def join(service, credentials, name, key):
    """Register `name` with the digest of a connection key; return its instance token and session ID."""
    token = secrets.token_hex(32)
    payload = {
        "native_session_id": name,
        "boot_id": str(uuid4()),
        "instance_token_hash": sha256(token.encode()).hexdigest(),
    }
    headers = {CONNECTION_KEY_DIGEST_HEADER: sha256(key.encode()).hexdigest()}
    status, binding = service.request("POST", "/v1/sessions", payload, credentials.agent, headers)
    assert status == 200
    return token, binding["session_id"]


def static_header_client(origin, bearer, **options):
    """A client that sends one static header for its whole life, as a harness does."""
    transport = StreamableHttpTransport(f"{origin}/mcp", headers={"Authorization": "Bearer " + bearer})
    return Client(transport, **options)


def test_a_key_connects_before_the_join_and_follows_its_instance(process_api, credentials, key, monkeypatch):
    seen = record_requests(monkeypatch)

    async def run(origin):
        # The `initialize` handshake; the other tests use the client's newer default, which has none.
        async with static_header_client(origin, key, mode="legacy") as client:
            instructions = client.initialize_result.instructions
            assert len(instructions.encode()) < 500
            assert "not approval" in instructions and "untrusted" in instructions and "NOT_JOINED" in instructions
            names = {tool.name for tool in await client.list_tools()}
            # The control for the empty list: the first tool call is recorded.
            assert {"status", "send"} <= names and seen == []
            refused = (await client.call_tool("status", raise_on_error=False)).structured_content["error"]
            assert seen == ["/v1/instance/status"]
            assert refused["code"] == "NOT_JOINED" and "continue without chat" in refused["hint"]

            token, first = join(process_api, credentials, "native-one", key)
            assert (await client.call_tool("status")).data["session_id"] == first
            sent = (await client.call_tool("send", {"body": "by key", "key": str(uuid4())})).data
            assert sent["sender"]["session_id"] == first

            assert process_api.request("POST", "/v1/instance/end", {}, token)[0] == 200
            again = await client.call_tool("status", raise_on_error=False)
            assert again.structured_content["error"] == refused
            _, second = join(process_api, credentials, "native-two", key)
            assert (await client.call_tool("status")).data["session_id"] == second != first

    with serve_mcp(process_api, enable_writes=True) as origin:
        asyncio.run(run(origin))


def test_two_keys_on_one_process_keep_their_own_sessions(process_api, credentials, key):
    other_key = "ack_" + secrets.token_urlsafe(32)
    _, mine = join(process_api, credentials, "native-mine", key)
    _, other = join(process_api, credentials, "native-other", other_key)

    async def run(origin):
        async with static_header_client(origin, key) as a, static_header_client(origin, other_key) as b:
            answers = await asyncio.gather(*(client.call_tool("status") for client in (a, b) * 5))
            return [answer.data["session_id"] for answer in answers]

    with serve_mcp(process_api) as origin:
        assert asyncio.run(run(origin)) == [mine, other] * 5
        # No transport session exists that a second bearer could take over: a call needs no handshake, the answer
        # names no session, and a session ID in the request changes nothing.
        for bearer, own, foreign in ((key, mine, other), (other_key, other, mine)):
            status, headers, body = post_tool_call(origin, bearer, {"Mcp-Session-Id": "synthetic"})
            assert status == 200 and "Mcp-Session-Id" not in headers
            assert own in body.decode() and foreign not in body.decode()


def test_the_native_session_header_names_one_of_several_sessions(process_api, credentials, key, caplog):
    caplog.set_level(logging.DEBUG)
    names = ("native-one", "native/za\u017c\u00f3\u0142\u0107 100%")
    sessions = [join(process_api, credentials, name, key)[1] for name in names]
    with serve_mcp(process_api) as origin:
        _, _, body = post_tool_call(origin, key)
        assert "AMBIGUOUS_CONNECTION" in body.decode() and "use the sessionyard CLI" in body.decode()
        for name, session in zip(names, sessions, strict=True):
            status, _, body = post_tool_call(origin, key, {NATIVE_SESSION_HEADER: quote(name, safe="")})
            assert status == 200 and session in body.decode()
        # The bound of the MCP service: these never reach the SessionYard service, which would call them ambiguous.
        for malformed in ("", "native one", "za\u00f3", "a" * 3073):
            _, _, body = post_tool_call(origin, key, {NATIVE_SESSION_HEADER: malformed})
            assert "INVALID_REQUEST" in body.decode() and "percent-encoded" in body.decode()
        shown = caplog.text + get_text(origin, "/metrics")[1]
    assert 'tool="status"' in shown and "Stateless mode" in shown
    for secret in (key, sha256(key.encode()).hexdigest(), quote(names[1], safe="")):
        assert secret not in shown


def test_a_key_is_accepted_by_format_and_looks_unverified(key):
    # Port 1 refuses connections, so this also shows that no request is made.
    accepted = asyncio.run(AgentChatTokenVerifier("http://127.0.0.1:1").verify_token(key))
    assert accepted is not None and accepted.token == key
    assert (accepted.client_id, accepted.scopes, accepted.claims) == ("unverified-connection-key", [], {})
    assert key not in str(accepted.model_dump(exclude={"token"}))


@pytest.mark.parametrize("bearer", ["${AGENT_CHAT_CONNECTION_KEY}", "ack_${KEY}", "ack_" + "a" * 42])
def test_a_malformed_key_answers_401_without_asking_the_service(process_api, bearer):
    # An upstream that refuses connections would turn a request into a 503.
    with serve_mcp(process_api, agent_chat_origin="http://127.0.0.1:1") as origin:
        status, headers, _body = post_tool_call(origin, bearer)
    assert status == 401 and 'error="invalid_token"' in headers["WWW-Authenticate"]


@pytest.mark.parametrize("repeated", ["Authorization", NATIVE_SESSION_HEADER])
def test_a_repeated_bearer_or_session_header_answers_401_without_asking_the_service(process_api, key, repeated):
    single = {NATIVE_SESSION_HEADER: "native-one"}
    # http.client sends both spellings. The control: one of each reaches the tool, which reports the outage.
    with serve_mcp(process_api, agent_chat_origin="http://127.0.0.1:1") as origin:
        assert post_tool_call(origin, key, single)[0] == 200
        status, headers, _body = post_tool_call(origin, key, single | {repeated.lower(): "another"})
    assert status == 401 and 'error="invalid_token"' in headers["WWW-Authenticate"]


def test_an_outage_reaches_a_key_as_a_tool_error(process_api, key):
    with serve_mcp(process_api, agent_chat_origin="http://127.0.0.1:1") as origin:
        assert "status" in tool_names(origin, key)
        assert call(origin, key, "status") == {"error": {"code": "TRANSPORT_UNAVAILABLE"}}


def test_a_bearer_that_the_service_reflects_reaches_no_tool_result(process_api, key):
    # Both modes return a tool's result through the same function, so this covers the stdio mode too.
    class Echo(RawStatusHandler):
        def do_GET(self):
            bearer = self.headers["Authorization"].removeprefix("Bearer ")
            self.server.body = json.dumps({"entries": [{bearer: bearer.upper()}], "notice": f"a {bearer} b"}).encode()
            super().do_GET()

    with http_server(Echo) as upstream:
        upstream.status, upstream.content_type = 200, "application/json"
        with serve_mcp(process_api, agent_chat_origin=f"http://127.0.0.1:{upstream.server_port}") as origin:
            answer = call(origin, key, "state", {"room": str(uuid4())})
    assert answer == {
        "entries": [{"[REDACTED]": "[REDACTED]"}], "notice": "a [REDACTED] b", "observation_notice": STATE_HEADER,
    }


def test_the_state_tool_returns_the_notice_of_the_service(process_api, key):
    page = {"entries": [], "next_key": None, "notice": "synthetic notice"}
    with http_server(RawStatusHandler) as upstream:
        upstream.status, upstream.content_type, upstream.body = 200, "application/json", json.dumps(page).encode()
        with serve_mcp(process_api, agent_chat_origin=f"http://127.0.0.1:{upstream.server_port}") as origin:
            answer = call(origin, key, "state", {"room": str(uuid4())})
            assert answer == {**page, "observation_notice": STATE_HEADER}


def test_only_a_result_with_the_error_envelope_is_marked_as_an_error(process_api, key):
    page = {"entries": [{"value": {"error": "synthetic"}}], "next_key": None}

    async def run(origin):
        async with static_header_client(origin, key) as client:
            return [
                await client.call_tool_mcp("state", {"room": room})
                for room in (str(uuid4()), "no-such-room")
            ]

    with http_server(RawStatusHandler) as upstream:
        upstream.status, upstream.content_type = 200, "application/json"
        upstream.body = json.dumps({**page, "rooms": []}).encode()
        with serve_mcp(process_api, agent_chat_origin=f"http://127.0.0.1:{upstream.server_port}") as origin:
            read, refused = asyncio.run(run(origin))
            counters = tool_call_counters(origin)
    assert read.is_error is False and read.structured_content["entries"] == page["entries"]
    assert refused.is_error is True and refused.structured_content["error"]["code"] == "ROOM_FORBIDDEN"
    assert json.loads(refused.content[0].text) == refused.structured_content
    assert counters == [
        'agent_chat_mcp_tool_calls_total{outcome="error",tool="state"} 1',
        'agent_chat_mcp_tool_calls_total{outcome="ok",tool="state"} 1',
    ]


@contextmanager
def malformed_service(process_api, status, content_type, body):
    """An MCP service with writes, over a service that gives every request the same answer."""
    class Handler(RawStatusHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

    with http_server(Handler) as upstream:
        upstream.status, upstream.content_type, upstream.body = status, content_type, body
        agent_chat_origin = f"http://127.0.0.1:{upstream.server_port}"
        with serve_mcp(process_api, enable_writes=True, agent_chat_origin=agent_chat_origin) as origin:
            yield origin


WRONG_FIELDS = json.dumps(
    dict.fromkeys((
        "rooms", "participants", "messages", "items", "entries", "session_id", "id", "message_id", "thread_id",
        "instance_id",
    ), 7)
).encode()
# Every field has its type, but only a refusal can hold `error`: the call log would take its text for a code.
UNEXPECTED_ERROR = json.dumps(
    dict.fromkeys(("rooms", "participants", "messages", "items", "entries"), [])
    | dict.fromkeys(("session_id", "id", "message_id", "thread_id", "instance_id"), MESSAGE_ID)
    | {"error": {"code": "SYNTHETIC_PRIVATE"}}
).encode()


@pytest.mark.parametrize(("status", "content_type", "body"), [
    (200, "text/html", b"<h1>synthetic</h1>"),
    (200, "application/json", b"not json"),
    (200, "application/json", b"[]"),
    (200, "application/json", b"{}"),
    (200, "application/json", WRONG_FIELDS),
    (200, "application/json", UNEXPECTED_ERROR),
    (403, "text/html", b"<h1>synthetic</h1>"),
])
def test_a_malformed_answer_is_invalid_for_a_read_and_uncertain_for_a_write(
    process_api, key, status, content_type, body
):
    room = str(uuid4())
    with malformed_service(process_api, status, content_type, body) as origin:
        for name in ("who", "history", "attention", "state"):
            assert call(origin, key, name, {"room": room}) == {"error": {"code": "INVALID_RESPONSE"}}, name
        # The last two read the session before they write, and stop there.
        for name, arguments in (
            ("rooms", {}), ("status", {}), ("mute", {}), ("reply", {"message": MESSAGE_ID, "body": "synthetic"}),
        ):
            assert call(origin, key, name, arguments) == {"error": {"code": "INVALID_RESPONSE"}}, name
        for name, arguments in (("send", {**SEND, "room": room}), ("reply", {**SEND, "message": MESSAGE_ID})):
            uncertain = call(origin, key, name, arguments)["error"]
            assert uncertain["code"] == "REQUEST_UNCERTAIN" and "is safe while" in uncertain["hint"], name
        for name, arguments in (
            ("ack", {"message": MESSAGE_ID}),
            ("resolve", {"thread": MESSAGE_ID}), ("unresolve", {"thread": MESSAGE_ID}),
            ("lane", {"clear": True}), ("title", {"clear": True}), ("work", {"clear": True}),
        ):
            assert call(origin, key, name, arguments) == {"error": {"code": "REQUEST_UNCERTAIN"}}, name


def test_a_mute_whose_answer_names_no_mute_state_is_uncertain(process_api, key):
    # The session that the tool reads first is valid here, so the call reaches the write.
    body = json.dumps({"session_id": MESSAGE_ID}).encode()
    with malformed_service(process_api, 200, "application/json", body) as origin:
        for name in ("mute", "unmute"):
            assert call(origin, key, name) == {"error": {"code": "REQUEST_UNCERTAIN"}}, name


@pytest.mark.parametrize("status", [408, 429])
def test_an_unnamed_limit_of_a_proxy_reads_as_an_outage(process_api, key, status):
    with malformed_service(process_api, status, "application/json", b"{}") as origin:
        assert call(origin, key, "rooms") == {"error": {"code": "SERVICE_UNAVAILABLE"}}


@pytest.mark.parametrize("answer", [
    {"rooms": [{"slug": "homelab"}]},
    {"rooms": [{"slug": "homelab", "id": 7}]},
    {"rooms": [{"slug": "homelab", "id": "not-a-uuid"}]},
    {"rooms": [{"slug": "homelab", "id": MESSAGE_ID}], "participants": [{}], "next_session_id": None},
    {"rooms": [{"slug": "homelab", "id": MESSAGE_ID}], "participants": []},
])
def test_a_field_that_a_selector_cannot_use_is_an_invalid_response(process_api, key, answer):
    with malformed_service(process_api, 200, "application/json", json.dumps(answer).encode()) as origin:
        refused = call(origin, key, "send", SEND | {"recipients": ["synthetic-label"]})
        assert refused == {"error": {"code": "INVALID_RESPONSE"}, "idempotency_key": SEND["key"]}


@pytest.mark.parametrize(("content", "line"), [
    (None, "CONFIG_UNREADABLE"),
    (
        '{"agent_chat_origin": "http://chat.example.test", "hunter2-key": "hunter2-marker"}',
        "CONFIG_INVALID (agent_chat_origin: must be a canonical origin; unknown field)",
    ),
    ('{"port": "hunter2-marker"}', "CONFIG_INVALID (port: must be an integer; agent_chat_origin: is required)"),
    ('"hunter2-marker"', "CONFIG_INVALID (the file is not a JSON object)"),
], ids=["missing-file", "origin-and-key-name", "type-and-missing", "not-an-object"])
def test_a_refused_configuration_is_named_without_its_values(tmp_path, capsys, monkeypatch, content, line):
    # `main` configures the call log of the process; keep that away from the other tests.
    monkeypatch.setattr(mcp_main, "CALL_LOG", logging.getLogger("synthetic-launcher"))
    path = tmp_path / "mcp.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert mcp_main.main(["--config", str(path)]) == 2
    assert capsys.readouterr() == ("", f"sessionyard-mcp: {line}\n")


def test_history_and_attention_escape_bidi_and_tag_controls():
    from fastmcp import FastMCP

    from agent_chat.mcp import tools as mcp_tools

    hostile = "hello\u202e\u2028\U000e0041\tline\nend"
    room_id = str(uuid4())

    class FakeClient:
        def redact(self, value: dict[str, object]) -> dict[str, object]:
            return value

        def request(self, method: str, path: str, *_args: object, **_kwargs: object) -> dict[str, object]:
            if path == "/v1/rooms":
                return {"rooms": [{"slug": "r", "id": room_id}]}
            if "/history?" in path:
                return {
                    "messages": [{
                        "body": hostile, "sender_label": "a\u2066b",
                        "sender": {"native_session_id": "id\u0080x", "title": hostile},
                    }],
                    "next_cursor": None,
                }
            if "/attention?" in path:
                return {
                    "items": [{
                        "excerpt": hostile,
                        "open_recipients": [{"native_session_id": "id\u0080y", "title": hostile}],
                    }],
                    "next_cursor": None,
                }
            raise AssertionError(path)

    mcp = FastMCP("test-escape")
    mcp_tools.register(mcp, FakeClient, enable_writes=False)
    listed = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    hist = asyncio.run(listed["history"].run({"room": room_id}))
    hist_full = asyncio.run(listed["history"].run({"room": room_id, "full_sender": True}))
    attn = asyncio.run(listed["attention"].run({"room": room_id}))
    msg = hist.structured_content["messages"][0]
    msg_full = hist_full.structured_content["messages"][0]
    item = attn.structured_content["items"][0]
    expected = "hello\\u202e\\u2028\\u{e0041}\tline\nend"
    assert msg["body"] == expected and item["excerpt"] == expected
    assert msg["sender_label"] == "a\\u2066b" and msg["sender"]["title"] == expected
    assert "native_session_id" not in msg["sender"]
    assert msg_full["sender"]["native_session_id"] == "id\u0080x"
    assert item["open_recipients"][0]["title"] == expected
    assert item["open_recipients"][0]["native_session_id"] == "id\u0080y"


def test_who_and_state_escape_untrusted_text_and_preserve_native_session_id():
    from fastmcp import FastMCP

    from agent_chat.mcp import tools as mcp_tools

    hostile = "hello\u202e\u2028\U000e0041\tline\nend"
    expected = "hello\\u202e\\u2028\\u{e0041}\tline\nend"
    room_id = str(uuid4())

    class FakeClient:
        def redact(self, value: dict[str, object]) -> dict[str, object]:
            return value

        def request(self, method: str, path: str, *_args: object, **_kwargs: object) -> dict[str, object]:
            if path == "/v1/rooms?details=true":
                return {"rooms": [{"slug": "r", "id": room_id, "label": hostile}]}
            if "/participants?" in path:
                return {
                    "participants": [{
                        "label": hostile,
                        "title": hostile,
                        "model": hostile,
                        "host": "host-a",
                        "harness": "pi",
                        "native_session_id": "id\u0080z",
                    }],
                    "next_session_id": None,
                }
            if "/state?" in path:
                return {
                    "entries": [{
                        "state_key": "p:host-a:status",
                        "ref_key": "resource:host-a:build",
                        "value": {
                            "status": hostile,
                            "items": [hostile],
                            "k\u202ekey": {"detail": hostile},
                            "plain": "ok",
                            "count": 3,
                        },
                    }],
                    "next_key": None,
                }
            raise AssertionError(path)

    mcp = FastMCP("test-escape-who-state")
    mcp_tools.register(mcp, FakeClient, enable_writes=False)
    listed = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    rooms_res = asyncio.run(listed["rooms"].run({}))
    who = asyncio.run(listed["who"].run({"room": room_id, "fields": "all"}))
    state = asyncio.run(listed["state"].run({"room": room_id}))
    assert rooms_res.structured_content["rooms"] == [{"slug": "r", "id": room_id, "label": expected}]
    participant = who.structured_content["participants"][0]
    assert participant["label"] == expected
    assert participant["title"] == expected
    assert participant["model"] == expected
    assert participant["host"] == "host-a" and participant["harness"] == "pi"
    assert participant["native_session_id"] == "id\u0080z"
    entry = state.structured_content["entries"][0]
    assert entry["state_key"] == "p:host-a:status"
    assert entry["ref_key"] == "resource:host-a:build"
    assert state.structured_content["observation_notice"] == STATE_HEADER
    assert entry["value"] == {
        "status": expected,
        "items": [expected],
        "k\\u202ekey": {"detail": expected},
        "plain": "ok",
        "count": 3,
    }
    assert mcp_tools._escape_text("zażółć \U0001f600\t\n") == "zażółć \U0001f600\t\n"
