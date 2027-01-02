"""Tests for routing a `pr:` or `lane:` send to its granted repository room (#651 item 4)."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import contextmanager
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID, uuid4

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from agent_chat.api import create_app
from agent_chat.cli import execute
from agent_chat.cli import parser as cli_parser
from agent_chat.contract import HintedError
from agent_chat.mcp import tools as mcp_tools
from agent_chat.models import ChatError, RoomRoute, ref_key_repository
from agent_chat.openapi import build_openapi


def _make_room(db: Any, slug: str, label: str, *principal_ids: Any) -> UUID:
    room_id = uuid4()
    db.execute("INSERT INTO agent_chat.rooms (id, slug, label) VALUES (%s, %s, %s)", (room_id, slug, label))
    for principal_id in principal_ids:
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal_id, room_id))
    return room_id


def _register(client: TestClient, agent_token: str, native: str) -> tuple[str, dict[str, Any]]:
    inst_token = secrets.token_hex(32)
    response = client.post(
        "/v1/sessions",
        headers={"Authorization": f"Bearer {agent_token}"},
        json={
            "native_session_id": native,
            "boot_id": str(uuid4()),
            "instance_token_hash": sha256(inst_token.encode()).hexdigest(),
        },
    )
    assert response.status_code == 200, response.text
    return inst_token, response.json()


def _send(
    client: TestClient,
    token: str,
    room: str,
    payload: dict[str, Any],
    key: UUID,
    *,
    route_by_ref: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    path = f"/v1/rooms/{room}/messages"
    if route_by_ref is not None:
        path += f"?route_by_ref={'true' if route_by_ref else 'false'}"
    response = client.post(
        path,
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(key)},
        json=payload,
    )
    return response.status_code, response.json()


@contextmanager
def _routed_client(database: str, routes: dict[str, RoomRoute]):
    with TestClient(create_app(database, enabled=True, room_routes=routes)) as client:
        yield client


def _join(client: TestClient, token: str, *rooms: str) -> None:
    response = client.post(
        "/v1/instance/rooms",
        headers={"Authorization": f"Bearer {token}"},
        json={"rooms": list(rooms)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["refused"] == []


@pytest.mark.parametrize("ref_key", ["pr:acme/widgets#7", "lane:acme/widgets::task-7"])
def test_ref_key_routes_to_repository_room_and_joins_sender(
    db: Any, database: str, credentials: Any, ref_key: str
) -> None:
    target = _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal))
    routes = {"widgets-room": RoomRoute(repositories=["Acme/Widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, sender = _register(client, credentials.agent, "routed-sender")
        recipient_token, recipient = _register(client, credentials.agent, "routed-recipient")
        _join(client, recipient_token, "widgets-room")

        status, body = _send(
            client,
            sender_token,
            credentials.room,
            {
                "kind": "message",
                "body": "repository message",
                "recipients": [recipient["session_id"]],
                "ref_key": ref_key,
            },
            uuid4(),
            route_by_ref=True,
        )
        assert status == 200, body
        assert body["room_id"] == str(target)
        assert "suggested_room" not in body
        membership = db.execute(
            "SELECT count(*) AS n FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
            (sender["session_id"], target),
        ).fetchone()
        assert membership["n"] == 1


def test_repository_room_is_suggested_when_recipients_are_empty_or_not_members(
    db: Any, database: str, credentials: Any
) -> None:
    target = _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal))
    routes = {"widgets-room": RoomRoute(repositories=["acme/widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, sender = _register(client, credentials.agent, "fallback-sender")
        _, nonmember = _register(client, credentials.agent, "fallback-nonmember")
        member_token, member = _register(client, credentials.agent, "fallback-member")
        _join(client, member_token, "widgets-room")
        suggested = {"id": str(target), "slug": "widgets-room", "label": "Widgets"}

        for recipients in ([nonmember["session_id"]], [], [member["session_id"], nonmember["session_id"]]):
            status, body = _send(
                client,
                sender_token,
                credentials.room,
                {
                    "kind": "message",
                    "body": "stay in default",
                    "recipients": recipients,
                    "ref_key": "pr:acme/widgets#7",
                },
                uuid4(),
                route_by_ref=True,
            )
            assert status == 200, body
            assert body["room_id"] == credentials.room
            assert body["suggested_room"] == suggested
        membership = db.execute(
            "SELECT count(*) AS n FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
            (sender["session_id"], target),
        ).fetchone()
        assert membership["n"] == 0


def test_explicit_room_or_no_flag_keeps_default_room_without_suggestion(
    db: Any, database: str, credentials: Any
) -> None:
    _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal))
    routes = {"widgets-room": RoomRoute(repositories=["acme/widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "explicit-sender")
        recipient_token, recipient = _register(client, credentials.agent, "explicit-recipient")
        _join(client, recipient_token, "widgets-room")
        payload = {
            "kind": "message",
            "body": "explicit room",
            "recipients": [recipient["session_id"]],
            "ref_key": "pr:acme/widgets#7",
        }
        for route_by_ref in (None, False):
            status, body = _send(
                client, sender_token, credentials.room, payload, uuid4(), route_by_ref=route_by_ref
            )
            assert status == 200, body
            assert body["room_id"] == credentials.room
            assert "suggested_room" not in body


def test_ungranted_repository_room_never_routes_or_appears_in_suggestion(
    db: Any, database: str, credentials: Any
) -> None:
    _make_room(db, "secret-room", "Secret")
    routes = {"secret-room": RoomRoute(repositories=["acme/secret"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "ungranted-sender")
        status, body = _send(
            client,
            sender_token,
            credentials.room,
            {"kind": "message", "body": "not leaked", "recipients": [], "ref_key": "pr:acme/secret#1"},
            uuid4(),
            route_by_ref=True,
        )
        assert status == 200, body
        assert body["room_id"] == credentials.room
        assert "suggested_room" not in body


def test_ambiguous_repository_rooms_keep_default_without_suggestion(
    db: Any, database: str, credentials: Any
) -> None:
    first = _make_room(db, "widgets-a", "Widgets A", UUID(credentials.principal))
    second = _make_room(db, "widgets-b", "Widgets B", UUID(credentials.principal))
    routes = {
        "widgets-a": RoomRoute(repositories=["acme/widgets"]),
        "widgets-b": RoomRoute(repositories=["acme/widgets"]),
    }
    with _routed_client(database, routes) as client:
        sender_token, sender = _register(client, credentials.agent, "ambiguous-sender")
        recipient_token, recipient = _register(client, credentials.agent, "ambiguous-recipient")
        _join(client, recipient_token, "widgets-a", "widgets-b")
        status, body = _send(
            client,
            sender_token,
            credentials.room,
            {
                "kind": "message",
                "body": "ambiguous",
                "recipients": [recipient["session_id"]],
                "ref_key": "pr:acme/widgets#7",
            },
            uuid4(),
            route_by_ref=True,
        )
        assert status == 200, body
        assert body["room_id"] == credentials.room
        assert "suggested_room" not in body
        rows = db.execute(
            "SELECT count(*) AS n FROM agent_chat.memberships WHERE session_id = %s AND room_id = ANY(%s::uuid[])",
            (sender["session_id"], [first, second]),
        ).fetchone()
        assert rows["n"] == 0


def test_resource_key_does_not_route(db: Any, database: str, credentials: Any) -> None:
    _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal))
    routes = {"widgets-room": RoomRoute(repositories=["acme/widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "resource-sender")
        recipient_token, recipient = _register(client, credentials.agent, "resource-recipient")
        _join(client, recipient_token, "widgets-room")
        status, body = _send(
            client,
            sender_token,
            credentials.room,
            {
                "kind": "message",
                "body": "resource key",
                "recipients": [recipient["session_id"]],
                "ref_key": "resource:host:name",
            },
            uuid4(),
            route_by_ref=True,
        )
        assert status == 200, body
        assert body["room_id"] == credentials.room
        assert "suggested_room" not in body


def test_ref_key_repository_parses_pr_and_lane_only() -> None:
    assert ref_key_repository("pr:Acme/Widgets#12") == "Acme/Widgets"
    assert ref_key_repository("lane:group/sub/widgets::task-3") == "group/sub/widgets"
    assert ref_key_repository("resource:host:name") is None
    assert ref_key_repository("pr:missing-number") is None
    assert ref_key_repository("lane:noseparator") is None
    assert ref_key_repository("lane:not-a-repository::task-3") is None
    assert ref_key_repository("other:value") is None


def test_idempotent_replay_returns_original_room_after_recipient_membership_changes(
    db: Any, database: str, credentials: Any
) -> None:
    target = _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal))
    routes = {"widgets-room": RoomRoute(repositories=["acme/widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "replay-sender")
        recipient_token, recipient = _register(client, credentials.agent, "replay-recipient")
        _join(client, recipient_token, "widgets-room")
        key = uuid4()
        payload = {
            "kind": "message",
            "body": "once",
            "recipients": [recipient["session_id"]],
            "ref_key": "pr:acme/widgets#7",
        }
        status, first = _send(client, sender_token, credentials.room, payload, key, route_by_ref=True)
        assert status == 200, first
        assert first["room_id"] == str(target)

        db.execute(
            "DELETE FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
            (recipient["session_id"], target),
        )
        status, replay = _send(client, sender_token, credentials.room, payload, key, route_by_ref=True)
        assert status == 200, replay
        assert replay["id"] == first["id"]
        assert replay["room_id"] == str(target)
        assert "suggested_room" not in replay
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 1


class _FakeClient:
    """The small HTTP surface the CLI and MCP send paths use, recording every request path."""

    def __init__(self, *, reject_query: bool = False) -> None:
        self.paths: list[tuple[str, str]] = []
        self.reject_query = reject_query
        self.homelab = str(uuid4())

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        key: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        self.paths.append((method, path))
        if self.reject_query and method == "POST" and "?" in path:
            raise ChatError("INVALID_REQUEST")
        if method == "GET" and path == "/v1/rooms":
            return {
                "rooms": [
                    {
                        "id": self.homelab,
                        "slug": "homelab",
                        "label": "Homelab",
                        "joined": True,
                        "repositories": [],
                        "forges": [],
                    }
                ]
            }
        if method == "GET" and "/participants" in path:
            return {"participants": [], "next_session_id": None, "roles": {}, "pm": None}
        if method == "POST":
            return {"id": str(uuid4()), "room_id": self.homelab, "body": (payload or {}).get("body")}
        raise AssertionError((method, path))

    def redact(self, value: dict[str, Any]) -> dict[str, Any]:
        return value


def _cli_send(client: _FakeClient, *arguments: str) -> dict[str, Any]:
    args = cli_parser().parse_args(["send", "--key", str(uuid4()), *arguments])
    return execute(args, client, body="hello")


def test_cli_send_routes_only_an_omitted_room_with_pr_or_lane_key() -> None:
    recipient = str(uuid4())
    for argument in (["--ref", "pr:acme/widgets#1"], ["--ref", "lane:acme/widgets::task-1"]):
        client = _FakeClient()
        _cli_send(client, *argument, "--to", recipient)
        assert client.paths[-1] == ("POST", f"/v1/rooms/{client.homelab}/messages?route_by_ref=true")

    explicit = _FakeClient()
    _cli_send(explicit, "--room", "homelab", "--ref", "pr:acme/widgets#1", "--to", recipient)
    assert explicit.paths[-1] == ("POST", f"/v1/rooms/{explicit.homelab}/messages")

    resource = _FakeClient()
    _cli_send(resource, "--ref", "resource:host:name", "--to", recipient)
    assert resource.paths[-1] == ("POST", f"/v1/rooms/{resource.homelab}/messages")


def test_cli_send_falls_back_for_an_older_server_rejecting_the_query() -> None:
    client = _FakeClient(reject_query=True)
    result = _cli_send(client, "--ref", "pr:acme/widgets#1", "--to", str(uuid4()))
    assert result["id"]
    posts = [path for method, path in client.paths if method == "POST"]
    assert posts == [
        f"/v1/rooms/{client.homelab}/messages?route_by_ref=true",
        f"/v1/rooms/{client.homelab}/messages",
    ]


def _mcp_send(client: _FakeClient, arguments: dict[str, Any]) -> dict[str, Any]:
    mcp = FastMCP("room-ref-routing")
    mcp_tools.register(mcp, lambda: client, enable_writes=True)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    return asyncio.run(tools["send"].run(arguments)).structured_content


def test_mcp_send_routes_only_an_omitted_room_with_pr_or_lane_key() -> None:
    key = str(uuid4())
    recipient = str(uuid4())
    for ref_key in ("pr:acme/widgets#1", "lane:acme/widgets::task-1"):
        client = _FakeClient()
        result = _mcp_send(client, {"body": "hello", "key": key, "recipients": [recipient], "ref_key": ref_key})
        assert "error" not in result, result
        assert client.paths[-1] == ("POST", f"/v1/rooms/{client.homelab}/messages?route_by_ref=true")

    explicit = _FakeClient()
    result = _mcp_send(
        explicit,
        {"room": "homelab", "body": "hello", "key": key, "recipients": [recipient],
         "ref_key": "pr:acme/widgets#1"},
    )
    assert "error" not in result, result
    assert explicit.paths[-1] == ("POST", f"/v1/rooms/{explicit.homelab}/messages")

    resource = _FakeClient()
    result = _mcp_send(
        resource,
        {"body": "hello", "key": key, "recipients": [recipient], "ref_key": "resource:host:name"},
    )
    assert "error" not in result, result
    assert resource.paths[-1] == ("POST", f"/v1/rooms/{resource.homelab}/messages")


def test_mcp_send_falls_back_for_an_older_server_rejecting_the_query() -> None:
    client = _FakeClient(reject_query=True)
    result = _mcp_send(
        client,
        {"body": "hello", "key": str(uuid4()), "recipients": [str(uuid4())], "ref_key": "pr:acme/widgets#1"},
    )
    assert "error" not in result, result
    posts = [path for method, path in client.paths if method == "POST"]
    assert posts == [
        f"/v1/rooms/{client.homelab}/messages?route_by_ref=true",
        f"/v1/rooms/{client.homelab}/messages",
    ]


class _AliasFakeClient(_FakeClient):
    """A granted repository room with its own participants and PM mark, distinct from homelab."""

    def __init__(self, *, reject_query: bool = False) -> None:
        super().__init__(reject_query=reject_query)
        self.widgets = str(uuid4())
        self.widgets_peer = str(uuid4())
        self.widgets_pm = str(uuid4())
        self.widgets_shared = str(uuid4())
        self.default_peer = str(uuid4())
        self.default_pm = str(uuid4())
        self.default_shared = str(uuid4())
        self.widgets_roles: dict[str, Any] | None = None
        self.widgets_extra: list[dict[str, Any]] = []
        self.payloads: list[dict[str, Any] | None] = []

    @staticmethod
    def _row(session_id: str, label: str, native: str) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "label": label,
            "title": None,
            "host": "box",
            "harness": "claude",
            "native_session_id": native,
            "online": True,
        }

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        key: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        self.paths.append((method, path))
        if method == "POST":
            self.payloads.append(payload)
        if self.reject_query and method == "POST" and "?" in path:
            raise ChatError("INVALID_REQUEST")
        if method == "GET" and path in ("/v1/rooms", "/v1/rooms?include_sessions=true"):
            return {
                "rooms": [
                    {
                        "id": self.homelab,
                        "slug": "homelab",
                        "label": "Homelab",
                        "joined": True,
                        "repositories": [],
                        "forges": [],
                        "sessions": [
                            self._row(self.default_peer, "default-peer", "d1"),
                        ],
                    },
                    {
                        "id": self.widgets,
                        "slug": "widgets",
                        "label": "Widgets",
                        "joined": False,
                        "repositories": ["acme/widgets"],
                        "forges": [],
                        "sessions": [
                            self._row(self.widgets_peer, "widgets-peer", "w1"),
                        ],
                    },
                ]
            }
        if method == "GET" and "/participants" in path:
            if f"/v1/rooms/{self.widgets}/participants" in path:
                return {
                    "participants": [
                        self._row(self.widgets_peer, "widgets-peer", "w1"),
                        self._row(self.widgets_shared, "shared-peer", "w2"),
                        self._row(self.widgets_pm, "widgets-pm", "w3"),
                        *self.widgets_extra,
                    ],
                    "next_session_id": None,
                    "roles": (
                        self.widgets_roles
                        if self.widgets_roles is not None
                        else {"pm": {"session_id": self.widgets_pm}}
                    ),
                }
            return {
                "participants": [
                    self._row(self.default_peer, "default-peer", "d1"),
                    self._row(self.default_shared, "shared-peer", "d2"),
                    self._row(self.default_pm, "default-pm", "d3"),
                ],
                "next_session_id": None,
                "roles": {"pm": {"session_id": self.default_pm}},
            }
        if method == "POST":
            return {"id": str(uuid4()), "room_id": self.homelab, "body": (payload or {}).get("body")}
        raise AssertionError((method, path))


def test_cli_send_resolves_aliases_in_the_routed_repository_room() -> None:
    for selector, attribute in (("widgets-peer", "widgets_peer"), ("pm", "widgets_pm")):
        client = _AliasFakeClient()
        _cli_send(client, "--ref", "pr:acme/widgets#1", "--to", selector)
        assert client.paths[-1] == ("POST", f"/v1/rooms/{client.homelab}/messages?route_by_ref=true")
        assert client.payloads[-1] is not None
        assert client.payloads[-1]["recipients"] == [getattr(client, attribute)]

    fallback = _AliasFakeClient()
    with pytest.raises(HintedError) as refused:
        _cli_send(fallback, "--ref", "lane:acme/widgets::task-1", "--to", "default-peer")
    assert refused.value.code == "INVALID_RECIPIENT"
    assert [path for method, path in fallback.paths if method == "POST"] == []

    explicit = _AliasFakeClient()
    _cli_send(explicit, "--room", "homelab", "--ref", "pr:acme/widgets#1", "--to", "pm")
    assert explicit.payloads[-1] is not None
    assert explicit.payloads[-1]["recipients"] == [explicit.default_pm]


def test_cli_send_mixed_recipients_resolve_aliases_in_the_room_the_message_keeps() -> None:
    homelab_only = str(uuid4())
    client = _AliasFakeClient()
    _cli_send(client, "--ref", "pr:acme/widgets#1", "--to", "pm", "--to", homelab_only)
    assert client.payloads[-1] is not None
    assert client.payloads[-1]["recipients"] == sorted([client.default_pm, homelab_only])

    routed = _AliasFakeClient()
    _cli_send(routed, "--ref", "pr:acme/widgets#1", "--to", "pm", "--to", routed.widgets_peer)
    assert routed.payloads[-1] is not None
    assert routed.payloads[-1]["recipients"] == sorted([routed.widgets_pm, routed.widgets_peer])


def test_cli_refuses_a_missing_repository_room_role_instead_of_using_homelab_alias() -> None:
    client = _AliasFakeClient()
    client.widgets_roles = {}
    client.widgets_extra = [client._row(client.default_pm, "default-pm", "d3")]
    with pytest.raises(HintedError) as refused:
        _cli_send(client, "--ref", "pr:acme/widgets#1", "--to", "pm")
    assert refused.value.code == "INVALID_RECIPIENT"
    assert [path for method, path in client.paths if method == "POST"] == []


def test_mcp_refuses_a_missing_repository_room_role_instead_of_using_homelab_alias() -> None:
    client = _AliasFakeClient()
    client.widgets_roles = {}
    client.widgets_extra = [client._row(client.default_pm, "default-pm", "d3")]
    result = _mcp_send(
        client,
        {"body": "hello", "key": str(uuid4()), "recipients": ["pm"], "ref_key": "pr:acme/widgets#1"},
    )
    assert result["error"]["code"] == "INVALID_RECIPIENT"
    assert [path for method, path in client.paths if method == "POST"] == []


def test_mcp_send_resolves_aliases_in_the_routed_repository_room() -> None:
    key = str(uuid4())
    for selector, attribute in (("widgets-peer", "widgets_peer"), ("pm", "widgets_pm")):
        client = _AliasFakeClient()
        result = _mcp_send(
            client, {"body": "hello", "key": key, "recipients": [selector], "ref_key": "pr:acme/widgets#1"}
        )
        assert "error" not in result, result
        assert client.paths[-1] == ("POST", f"/v1/rooms/{client.homelab}/messages?route_by_ref=true")
        assert client.payloads[-1] is not None
        assert client.payloads[-1]["recipients"] == [getattr(client, attribute)]

    fallback = _AliasFakeClient()
    result = _mcp_send(
        fallback,
        {"body": "hello", "key": key, "recipients": ["default-peer"], "ref_key": "pr:acme/widgets#1"},
    )
    assert result["error"]["code"] == "INVALID_RECIPIENT"
    assert [path for method, path in fallback.paths if method == "POST"] == []


def test_mcp_send_mixed_recipients_resolve_aliases_in_the_room_the_message_keeps() -> None:
    key = str(uuid4())
    homelab_only = str(uuid4())
    client = _AliasFakeClient()
    result = _mcp_send(
        client,
        {"body": "hello", "key": key, "recipients": ["pm", homelab_only], "ref_key": "pr:acme/widgets#1"},
    )
    assert "error" not in result, result
    assert client.payloads[-1] is not None
    assert client.payloads[-1]["recipients"] == sorted([client.default_pm, homelab_only])

    routed = _AliasFakeClient()
    result = _mcp_send(
        routed,
        {
            "body": "hello",
            "key": key,
            "recipients": ["pm", routed.widgets_peer],
            "ref_key": "pr:acme/widgets#1",
        },
    )
    assert "error" not in result, result
    assert routed.payloads[-1] is not None
    assert routed.payloads[-1]["recipients"] == sorted([routed.widgets_pm, routed.widgets_peer])


def test_cli_send_older_server_fallback_resolves_aliases_in_the_requested_room() -> None:
    for selector, attribute in (("pm", "default_pm"), ("shared-peer", "default_shared")):
        client = _AliasFakeClient(reject_query=True)
        _cli_send(client, "--ref", "pr:acme/widgets#1", "--to", selector)
        posts = [path for method, path in client.paths if method == "POST"]
        assert posts == [
            f"/v1/rooms/{client.homelab}/messages?route_by_ref=true",
            f"/v1/rooms/{client.homelab}/messages",
        ]
        assert client.payloads[0] is not None and client.payloads[1] is not None
        assert client.payloads[0]["recipients"] == [
            getattr(client, "widgets_pm" if selector == "pm" else "widgets_shared")
        ]
        assert client.payloads[1]["recipients"] == [getattr(client, attribute)]

    explicit = str(uuid4())
    uuid_client = _AliasFakeClient(reject_query=True)
    _cli_send(uuid_client, "--ref", "pr:acme/widgets#1", "--to", explicit)
    assert uuid_client.payloads[-1] is not None
    assert uuid_client.payloads[-1]["recipients"] == [explicit]


def test_mcp_send_older_server_fallback_resolves_aliases_in_the_requested_room() -> None:
    key = str(uuid4())
    for selector, attribute in (("pm", "default_pm"), ("shared-peer", "default_shared")):
        client = _AliasFakeClient(reject_query=True)
        result = _mcp_send(
            client, {"body": "hello", "key": key, "recipients": [selector], "ref_key": "pr:acme/widgets#1"}
        )
        assert "error" not in result, result
        posts = [path for method, path in client.paths if method == "POST"]
        assert posts == [
            f"/v1/rooms/{client.homelab}/messages?route_by_ref=true",
            f"/v1/rooms/{client.homelab}/messages",
        ]
        assert client.payloads[0] is not None and client.payloads[1] is not None
        assert client.payloads[0]["recipients"] == [
            getattr(client, "widgets_pm" if selector == "pm" else "widgets_shared")
        ]
        assert client.payloads[1]["recipients"] == [getattr(client, attribute)]

    explicit = str(uuid4())
    uuid_client = _AliasFakeClient(reject_query=True)
    result = _mcp_send(
        uuid_client,
        {"body": "hello", "key": key, "recipients": [explicit], "ref_key": "pr:acme/widgets#1"},
    )
    assert "error" not in result, result
    assert uuid_client.payloads[-1] is not None
    assert uuid_client.payloads[-1]["recipients"] == [explicit]


class _TestClientAdapter:
    """The small Client surface over a Starlette TestClient, for real CLI and MCP integration paths."""

    def __init__(self, test_client: TestClient, token: str) -> None:
        self.test_client = test_client
        self.token = token

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        key: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        base, _, query = path.partition("?")
        params = dict(parse_qsl(query)) if query else None
        headers = {"Authorization": f"Bearer {self.token}"}
        if key is not None:
            headers["Idempotency-Key"] = key
        if method == "GET":
            response = self.test_client.get(base, headers=headers, params=params)
        else:
            response = self.test_client.request(method, base, headers=headers, params=params, json=payload)
        if response.status_code >= 400:
            error = response.json().get("error", {})
            raise ChatError(str(error.get("code", "INVALID_REQUEST")))
        return response.json()

    def redact(self, value: dict[str, Any]) -> dict[str, Any]:
        return value


def test_cli_and_mcp_route_aliases_resolved_in_the_repository_room(
    db: Any, database: str, credentials: Any
) -> None:
    operator_principal = db.execute(
        "SELECT id FROM agent_chat.principals WHERE kind = 'operator' LIMIT 1"
    ).fetchone()["id"]
    target = _make_room(db, "widgets-room", "Widgets", UUID(credentials.principal), operator_principal)
    routes = {"widgets-room": RoomRoute(repositories=["acme/widgets"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "alias-sender")
        member_token, member = _register(client, credentials.agent, "alias-member")
        _join(client, member_token, "widgets-room")
        _, other = _register(client, credentials.agent, "alias-other")
        for room_id, holder in ((target, member["session_id"]), (UUID(credentials.room), other["session_id"])):
            response = client.post(
                f"/v1/rooms/{room_id}/roles",
                headers={"Authorization": f"Bearer {credentials.operator}"},
                json={"role": "pm", "session_id": holder, "assigned": True},
            )
            assert response.status_code == 200, response.text
        adapter = _TestClientAdapter(client, sender_token)

        args = cli_parser().parse_args(
            ["send", "--key", str(uuid4()), "--ref", "pr:acme/widgets#9", "--to", "pm"]
        )
        routed = execute(args, adapter, body="routed alias")
        assert routed["room_id"] == str(target)
        assert {
            str(row["session_id"])
            for row in db.execute(
                "SELECT session_id FROM agent_chat.recipients WHERE message_id = %s", (routed["id"],)
            ).fetchall()
        } == {member["session_id"]}

        mcp_result = _mcp_send(
            adapter,
            {"body": "routed alias", "key": str(uuid4()), "recipients": ["pm"], "ref_key": "pr:acme/widgets#9"},
        )
        assert "error" not in mcp_result, mcp_result
        assert mcp_result["room_id"] == str(target)

        fallback_args = cli_parser().parse_args(
            ["send", "--key", str(uuid4()), "--ref", "pr:acme/widgets#9", "--to", other["session_id"]]
        )
        stayed = execute(fallback_args, adapter, body="stays in homelab")
        assert stayed["room_id"] == credentials.room
        assert stayed["suggested_room"] == {"id": str(target), "slug": "widgets-room", "label": "Widgets"}

        _, homelab_only = _register(client, credentials.agent, "alias-homelab-only")
        mixed_args = cli_parser().parse_args(
            [
                "send", "--key", str(uuid4()), "--ref", "pr:acme/widgets#9",
                "--to", "pm", "--to", homelab_only["session_id"],
            ]
        )
        mixed = execute(mixed_args, adapter, body="mixed recipients")
        assert mixed["room_id"] == credentials.room
        assert {
            str(row["session_id"])
            for row in db.execute(
                "SELECT session_id FROM agent_chat.recipients WHERE message_id = %s", (mixed["id"],)
            ).fetchall()
        } == {other["session_id"], homelab_only["session_id"]}



def test_openapi_documents_the_route_flag_and_suggested_room() -> None:
    spec = build_openapi()
    parameters = spec["paths"]["/v1/rooms/{room}/messages"]["post"]["parameters"]
    assert any(
        parameter["name"] == "route_by_ref" and parameter["in"] == "query" and parameter["schema"]["type"] == "boolean"
        for parameter in parameters
    )
    suggested = spec["components"]["schemas"]["PublicationMessage"]["properties"]["suggested_room"]
    assert suggested["required"] == ["id", "slug", "label"]


def test_cli_and_mcp_refuse_missing_repository_role_when_homelab_pm_is_a_member(
    db: Any, database: str, credentials: Any
) -> None:
    operator_principal = db.execute(
        "SELECT id FROM agent_chat.principals WHERE kind = 'operator' LIMIT 1"
    ).fetchone()["id"]
    _make_room(db, "widgets-room-2", "Widgets 2", UUID(credentials.principal), operator_principal)
    routes = {"widgets-room-2": RoomRoute(repositories=["acme/widgets2"])}
    with _routed_client(database, routes) as client:
        sender_token, _sender = _register(client, credentials.agent, "inverse-sender")
        holder_token, holder = _register(client, credentials.agent, "inverse-holder")
        _join(client, holder_token, "widgets-room-2")
        response = client.post(
            f"/v1/rooms/{credentials.room}/roles",
            headers={"Authorization": f"Bearer {credentials.operator}"},
            json={"role": "pm", "session_id": holder["session_id"], "assigned": True},
        )
        assert response.status_code == 200, response.text
        adapter = _TestClientAdapter(client, sender_token)

        args = cli_parser().parse_args(
            ["send", "--key", str(uuid4()), "--ref", "pr:acme/widgets2#1", "--to", "pm"]
        )
        with pytest.raises(HintedError) as refused:
            execute(args, adapter, body="inverse role")
        assert refused.value.code == "INVALID_RECIPIENT"

        mcp_result = _mcp_send(
            adapter,
            {"body": "inverse role", "key": str(uuid4()), "recipients": ["pm"], "ref_key": "pr:acme/widgets2#1"},
        )
        assert mcp_result["error"]["code"] == "INVALID_RECIPIENT"
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 0


