"""How a call of the HTTP MCP service names its session: the header, `params._meta` and the argument `session`."""

from __future__ import annotations

import asyncio
import logging
import secrets
from urllib.parse import quote
from uuid import uuid4

import pytest
from fastmcp.client import Client
from fastmcp.client.transports import StreamableHttpTransport

from agent_chat.mcp.app import create_mcp
from agent_chat.metrics import Metrics
from agent_chat.protocol import NATIVE_SESSION_HEADER

from .test_mcp import get_text, join, record_requests, refusal, serve_mcp

ONE, TWO = "native-one", "native/za\u017c\u00f3\u0142\u0107 100%"
CODEX, OPENCODE = ("sessionId", "threadId"), ("ai.opencode/sessionID",)
ANTIGRAVITY = ("antigravity.google/conversation_id", "antigravity.google/root_conversation_id")


@pytest.fixture
def key():
    return "ack_" + secrets.token_urlsafe(32)


def ask(origin, bearer, *, header=None, meta=None, tool="status", **arguments):
    """The answer of one tool call: its result, with the code of an error in place of the error."""
    async def run():
        headers = {"Authorization": "Bearer " + bearer}
        if header is not None:
            headers[NATIVE_SESSION_HEADER] = quote(header, safe="")
        async with Client(StreamableHttpTransport(f"{origin}/mcp", headers=headers)) as client:
            return (await client.call_tool(tool, arguments, meta=meta, raise_on_error=False)).structured_content
    return asyncio.run(run())


def acts_as(origin, bearer, **named):
    """The session that a call acts as, or the code and the hint of its refusal."""
    answer = ask(origin, bearer, **named)
    return answer["session_id"] if "error" not in answer else (answer["error"]["code"], answer["error"]["hint"])


def fields(names, value):
    return dict.fromkeys(names, value)


def test_each_source_selects_its_session_and_different_names_are_refused(process_api, credentials, key, caplog):
    caplog.set_level(logging.INFO)
    sessions = {name: join(process_api, credentials, name, key)[1] for name in (ONE, TWO)}
    with serve_mcp(process_api) as origin:
        for name, session in sessions.items():
            for source in (
                {"header": name}, {"session": name}, {"meta": fields(CODEX, name)}, {"meta": fields(OPENCODE, name)},
                {"meta": fields(ANTIGRAVITY, name)},
                {"header": name, "session": name, "meta": fields(CODEX, name)},
            ):
                assert acts_as(origin, key, **source) == session, source
        for source in (
            {"header": ONE, "session": TWO}, {"session": ONE, "meta": fields(OPENCODE, TWO)},
            {"header": TWO, "meta": fields(CODEX, ONE)},
            # A subagent of Codex sends the root session and its own thread.
            {"meta": {"sessionId": ONE, "threadId": "native-child"}},
            # So does a subagent of Antigravity.
            {"meta": dict(zip(ANTIGRAVITY, ("native-child", ONE), strict=True))},
        ):
            assert acts_as(origin, key, **source)[0] == "SESSION_MISMATCH", source
        # A subagent of OpenCode sends only its own ID.
        for source in ({"session": "native-child"}, {"meta": fields(OPENCODE, "native-child")}):
            assert acts_as(origin, key, **source)[0] == "AMBIGUOUS_CONNECTION", source
        shown = caplog.text + get_text(origin, "/metrics")[1]
    assert 'tool="status"' in shown
    for name in (ONE, TWO, quote(TWO, safe=""), "native-child"):
        assert name not in shown


def test_a_malformed_name_is_refused_and_an_unknown_field_is_not_read(process_api, credentials, key, monkeypatch):
    _, session = join(process_api, credentials, ONE, key)
    with serve_mcp(process_api) as origin:
        seen = record_requests(monkeypatch)
        for value in ("", "a" * 257, "native\none", 7, [ONE]):
            for source in ({"session": value}, {"meta": {"threadId": value}}):
                code, hint = acts_as(origin, key, **source)
                assert code == "INVALID_REQUEST" and "must be a native session ID" in hint, source
        for value in ("a" * 257, "native\none"):
            code, hint = acts_as(origin, key, header=value)
            assert code == "INVALID_REQUEST" and "header must be a native session ID" in hint
        assert seen == []
        assert acts_as(origin, key, meta={"example.invalid/sessionId": 7, "progressToken": 1}) == session


def test_a_required_name_is_missing_before_any_request(process_api, credentials, key, db, monkeypatch):
    token, session = join(process_api, credentials, ONE, key)
    message = {"tool": "send", "body": "synthetic", "key": str(uuid4())}
    with serve_mcp(process_api, enable_writes=True, require_session=True) as origin:
        seen = record_requests(monkeypatch)
        refused = ask(origin, key, **message)["error"]
        assert refused["code"] == "SESSION_REQUIRED" and "continue without chat" in refused["hint"]
        assert seen == []
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 0
        sent = ask(origin, key, session=ONE, **message)
        assert sent["sender"]["session_id"] == session
        # An instance token names its session itself.
        assert acts_as(origin, token) == session


def test_an_instance_token_acts_only_as_its_own_session(process_api, credentials, key):
    token, session = join(process_api, credentials, ONE, key)
    join(process_api, credentials, TWO, key)
    with serve_mcp(process_api) as origin:
        assert acts_as(origin, token) == acts_as(origin, token, session=ONE) == session
        for source in ({"header": TWO}, {"session": TWO}, {"meta": fields(OPENCODE, TWO)}):
            assert acts_as(origin, token, **source)[0] == "AMBIGUOUS_CONNECTION", source


def test_concurrent_calls_keep_their_own_names(process_api, credentials, key):
    sessions = [join(process_api, credentials, name, key)[1] for name in (ONE, TWO)]

    async def run(origin):
        transport = StreamableHttpTransport(f"{origin}/mcp", headers={"Authorization": "Bearer " + key})
        async with Client(transport) as client:
            calls = [
                {"arguments": {"session": ONE}}, {"meta": fields(OPENCODE, TWO)}, {},
            ]
            answers = await asyncio.gather(
                *(client.call_tool("status", raise_on_error=False, **call) for call in calls * 8)
            )
            return [answer.structured_content.get("session_id") for answer in answers]

    with serve_mcp(process_api) as origin:
        assert asyncio.run(run(origin)) == [*sessions, None] * 8


def test_every_tool_declares_the_argument_as_optional(process_api, key):
    async def run(origin):
        transport = StreamableHttpTransport(f"{origin}/mcp", headers={"Authorization": "Bearer " + key})
        async with Client(transport) as client:
            return await client.list_tools()

    with serve_mcp(process_api, enable_writes=True, require_session=True) as origin:
        tools = asyncio.run(run(origin))
        assert {"status", "send"} <= {tool.name for tool in tools}
        for tool in tools:
            declared = tool.input_schema["properties"]["session"]
            assert declared["type"] == "string" and "omit it when unknown" in declared["description"], tool.name
            assert "session" not in tool.input_schema.get("required", []), tool.name
        assert refusal(origin, key, "rooms", {"other": ONE}) == (
            "INVALID_REQUEST: unknown argument; this tool takes include_sessions, session"
        )
    # The server of the stdio mode has one session, so its tools have no such argument.
    for tool in asyncio.run(create_mcp(lambda: None, True, Metrics()).list_tools()):
        assert "session" not in tool.parameters["properties"], tool.name
