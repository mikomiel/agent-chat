"""Tests for room map, join by name, join on use, cross-room roster and actionable errors (#651)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from agent_chat import feed, rooms
from agent_chat.api import create_app
from agent_chat.cli import _room_map
from agent_chat.instance_file import prepare_instance
from agent_chat.mcp import tools as mcp_tools
from agent_chat.models import Actor, ChatError, Publication, RoomRoute
from agent_chat.publication import publish
from tests.agent_chat.test_mcp import call, serve_mcp


def _make_room(db: Any, slug: str, label: str, *principal_ids: Any) -> UUID:
    room_id = uuid4()
    db.execute("INSERT INTO agent_chat.rooms (id, slug, label) VALUES (%s, %s, %s)", (room_id, slug, label))
    for principal_id in principal_ids:
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal_id, room_id))
    return room_id


def _new_agent(db: Any, host: str, harness: str, *room_ids: Any) -> tuple[UUID, str]:
    principal_id = uuid4()
    token = secrets.token_hex(32)
    db.execute(
        "INSERT INTO agent_chat.principals (id, kind, host, harness, credential_hash) "
        "VALUES (%s, 'agent', %s, %s, %s)",
        (principal_id, host, harness, sha256(token.encode()).hexdigest()),
    )
    for room_id in room_ids:
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal_id, room_id))
    return principal_id, token


def _register_client(client: TestClient, agent_token: str, native: str) -> tuple[str, dict[str, Any]]:
    inst_token = secrets.token_hex(32)
    resp = client.post(
        "/v1/sessions",
        headers={"Authorization": f"Bearer {agent_token}"},
        json={
            "native_session_id": native,
            "boot_id": str(uuid4()),
            "instance_token_hash": sha256(inst_token.encode()).hexdigest(),
        },
    )
    assert resp.status_code == 200, resp.text
    return inst_token, resp.json()


def _register_http(process_api: Any, agent_token: str, native: str) -> tuple[str, dict[str, Any]]:
    inst_token = secrets.token_hex(32)
    status, body = process_api.request(
        "POST",
        "/v1/sessions",
        {
            "native_session_id": native,
            "boot_id": str(uuid4()),
            "instance_token_hash": sha256(inst_token.encode()).hexdigest(),
        },
        agent_token,
    )
    assert status == 200, body
    return inst_token, body


def _operator_principal(db: Any) -> UUID:
    row = db.execute("SELECT id FROM agent_chat.principals WHERE kind = 'operator' LIMIT 1").fetchone()
    assert row is not None
    return row["id"]


def test_room_map_shows_granted_rooms_and_keeps_event_stream_joined_only(
    db: Any, database: str, credentials: Any
) -> None:
    op_principal = _operator_principal(db)
    alpha = _make_room(db, "alpha", "Alpha", credentials.principal, op_principal)
    secret = _make_room(db, "secret", "Secret", op_principal)
    other_principal, other_agent = _new_agent(db, "peer-host", "codex", UUID(credentials.room), alpha, secret)
    app = create_app(
        database,
        enabled=True,
        room_routes={
            "alpha": RoomRoute(repositories=["acme/alpha"], forges=["github"]),
        },
    )
    with TestClient(app) as client:
        caller_token, caller = _register_client(client, credentials.agent, "map-caller")
        peer_token, peer = _register_client(client, other_agent, "map-peer")
        assert client.post(
            "/v1/instance/rooms",
            headers={"Authorization": f"Bearer {peer_token}"},
            json={"rooms": ["alpha", "secret"]},
        ).status_code == 200
        op_actor = Actor(
            op_principal, None, None, credential_hash=sha256(credentials.operator.encode()).hexdigest()
        )
        publish(db, op_actor, alpha, uuid4(), Publication(kind="message", body="alpha message"))
        publish(db, op_actor, secret, uuid4(), Publication(kind="message", body="secret message"))
        publish(
            db,
            Actor(other_principal, UUID(peer["session_id"]), UUID(peer["instance_id"])),
            UUID(credentials.room),
            uuid4(),
            Publication(kind="question", body="need answer", recipients=(UUID(caller["session_id"]),)),
        )

        # Default room map: homelab first, then alpha; secret absent.
        plain = client.get("/v1/rooms", headers={"Authorization": f"Bearer {caller_token}"})
        assert plain.status_code == 200
        for item in plain.json()["rooms"]:
            assert set(item) == {"id", "slug", "label", "joined", "repositories", "forges"}
        resp = client.get("/v1/rooms?details=true", headers={"Authorization": f"Bearer {caller_token}"})
        assert resp.status_code == 200
        by_slug = {item["slug"]: item for item in resp.json()["rooms"]}
        assert list(by_slug) == ["homelab", "alpha"]
        assert by_slug["homelab"]["joined"] is True
        assert by_slug["homelab"]["live_sessions"] == 2
        assert by_slug["homelab"]["unread_addressed"] == 1
        assert by_slug["homelab"]["attention_operator"] == 0
        assert by_slug["homelab"]["attention_questions"] == 1
        assert by_slug["homelab"]["closed_consultations"] == 0
        assert by_slug["homelab"]["last_message_at"] is not None
        assert by_slug["alpha"]["joined"] is False
        assert by_slug["alpha"]["repositories"] == ["acme/alpha"]
        assert by_slug["alpha"]["forges"] == ["github"]
        assert by_slug["alpha"]["live_sessions"] == 1
        assert by_slug["alpha"]["last_message_at"] is not None
        assert by_slug["alpha"]["unread_addressed"] == 0
        assert by_slug["alpha"]["attention_operator"] == 0
        assert by_slug["alpha"]["attention_questions"] == 0
        assert by_slug["alpha"]["closed_consultations"] == 0
        assert "sessions" not in by_slug["alpha"]

        # include_sessions=true returns live sessions per granted room; session_limit caps previews only.
        with_sessions = client.get(
            "/v1/rooms?include_sessions=true", headers={"Authorization": f"Bearer {caller_token}"}
        )
        assert with_sessions.status_code == 200
        alpha_sessions = {item["slug"]: item["sessions"] for item in with_sessions.json()["rooms"]}["alpha"]
        assert [row["session_id"] for row in alpha_sessions] == [peer["session_id"]]
        assert set(alpha_sessions[0]) == {
            "session_id", "label", "host", "harness", "title", "native_state", "wake_ready",
            "muted", "stopped", "plan_mode", "model", "lane",
        }
        refused_limit = client.get(
            "/v1/rooms?details=true&session_limit=2", headers={"Authorization": f"Bearer {caller_token}"}
        )
        assert refused_limit.status_code == 422
        assert refused_limit.json()["error"]["code"] == "INVALID_REQUEST"

        # Event stream stays strictly joined-only: caller does NOT receive alpha's event until joining.
        actor = Actor(credentials.principal, UUID(caller["session_id"]), UUID(caller["instance_id"]))
        batch = feed.events(db, actor, 0)
        assert batch["rooms"] == (UUID(credentials.room),)
        assert all(frame["data"]["room_id"] != alpha for frame in batch["events"])

        # Who `rooms` field is strictly scoped to caller's grants: peer's secret membership never appears.
        roster = rooms.participants(db, actor, UUID(credentials.room), fields="session_id,rooms")
        peer_row = next(row for row in roster["participants"] if row["session_id"] == UUID(peer["session_id"]))
        assert peer_row["rooms"] == ["homelab", "alpha"]


def test_room_map_reports_attention_and_closed_consultations(
    db: Any, database: str, credentials: Any, make_viewer: Any
) -> None:
    from agent_chat import threads as thread_store
    from agent_chat.models import REPLY_LIMIT

    op_principal = _operator_principal(db)
    alpha = _make_room(db, "alpha", "Alpha", credentials.principal, op_principal)
    peer_principal, peer_agent = _new_agent(db, "peer-host", "codex", UUID(credentials.room), alpha)
    third_principal, third_agent = _new_agent(db, "third-host", "pi", UUID(credentials.room), alpha)
    op_actor = Actor(op_principal, None, None, credential_hash=sha256(credentials.operator.encode()).hexdigest())
    viewer = make_viewer(UUID(credentials.room), alpha)
    app = create_app(database, enabled=True)
    with TestClient(app) as client:
        caller_token, caller = _register_client(client, credentials.agent, "att-caller")
        peer_token, peer = _register_client(client, peer_agent, "att-peer")
        third_token, third = _register_client(client, third_agent, "att-third")
        for member_token in (caller_token, peer_token, third_token):
            assert client.post(
                "/v1/instance/rooms",
                headers={"Authorization": f"Bearer {member_token}"},
                json={"rooms": ["alpha"]},
            ).status_code == 200
        caller_actor = Actor(credentials.principal, UUID(caller["session_id"]), UUID(caller["instance_id"]))
        peer_actor = Actor(peer_principal, UUID(peer["session_id"]), UUID(peer["instance_id"]))
        third_actor = Actor(third_principal, UUID(third["session_id"]), UUID(third["instance_id"]))

        # Open decision waiting on operator in homelab; resolved blocker excluded.
        blocker = publish(db, caller_actor, UUID(credentials.room), uuid4(),
                          Publication(kind="decision_needed", body="need approval"))
        resolved = publish(db, caller_actor, UUID(credentials.room), uuid4(),
                           Publication(kind="blocked_on", body="done blocker"))
        thread_store.resolve(db, op_actor, resolved["thread_id"], True)

        # Open question in homelab.
        publish(db, peer_actor, UUID(credentials.room), uuid4(),
                Publication(kind="question", body="q?", recipients=(UUID(caller["session_id"]),)))

        # Non-direct thread (3 sessions) reaching REPLY_LIMIT closes consultation in alpha.
        root = publish(db, peer_actor, alpha, uuid4(),
                       Publication(kind="message", body="start", recipients=(UUID(third["session_id"]),)))
        sender_cycle = (third_actor, peer_actor, caller_actor)
        for index in range(REPLY_LIMIT):
            publish(db, sender_cycle[index % 3], alpha, uuid4(),
                    Publication(kind="reply", body=f"r-{index}", thread_id=root["thread_id"], reply_to=root["id"]))

        # Operator sees exact counts across granted rooms.
        details = client.get(
            "/v1/rooms?details=true&include_sessions=true",
            headers={"Authorization": f"Bearer {credentials.operator}"},
        )
        assert details.status_code == 200
        by_slug = {item["slug"]: item for item in details.json()["rooms"]}
        assert by_slug["homelab"]["attention_operator"] == 1
        assert by_slug["homelab"]["attention_questions"] == 1
        assert by_slug["homelab"]["closed_consultations"] == 0
        assert by_slug["alpha"]["attention_operator"] == 0
        assert by_slug["alpha"]["attention_questions"] == 0
        assert by_slug["alpha"]["closed_consultations"] == 1
        assert all(
            {"muted", "stopped", "plan_mode", "model", "lane"} <= set(s)
            for s in by_slug["alpha"]["sessions"]
        )
        assert by_slug["alpha"]["live_sessions"] == 3
        assert len(by_slug["alpha"]["sessions"]) == 3

        # session_limit caps the per-room preview list while keeping live_sessions exact.
        limited = client.get(
            "/v1/rooms?details=true&include_sessions=true&session_limit=2",
            headers={"Authorization": f"Bearer {credentials.operator}"},
        )
        assert limited.status_code == 200
        limited_alpha = {item["slug"]: item for item in limited.json()["rooms"]}["alpha"]
        assert limited_alpha["live_sessions"] == 3
        assert len(limited_alpha["sessions"]) == 2
        assert [s["session_id"] for s in limited_alpha["sessions"]] == [
            s["session_id"] for s in by_slug["alpha"]["sessions"][:2]
        ]

        # Operator messages clear the blocker and reopen the consultation.
        publish(db, op_actor, UUID(credentials.room), uuid4(),
                Publication(kind="message", body="ack decision", thread_id=blocker["thread_id"]))
        publish(db, op_actor, alpha, uuid4(),
                Publication(kind="message", body="reopen", thread_id=root["thread_id"]))
        after = client.get(
            "/v1/rooms?details=true",
            headers={"Authorization": f"Bearer {credentials.operator}"},
        )
        after_by_slug = {item["slug"]: item for item in after.json()["rooms"]}
        assert after_by_slug["homelab"]["attention_operator"] == 0
        assert after_by_slug["alpha"]["closed_consultations"] == 0

        # Viewers still receive minimal {id, slug, label} rows even with details=true and include_sessions=true.
        from agent_chat import browser

        viewer_session = browser.login(db, viewer.token)
        viewer_actor = browser.authenticate_cookie(db, viewer_session.token)
        viewer_rows = rooms.catalog(db, viewer_actor, read=True, details=True, include_sessions=True)
        assert [set(row) for row in viewer_rows] == [{"id", "slug", "label"}, {"id", "slug", "label"}]


def test_join_two_rooms_is_additive_and_refuses_ungranted_and_unknown_identically(
    db: Any, database: str, credentials: Any
) -> None:
    _make_room(db, "room-a", "Room A", credentials.principal)
    _make_room(db, "room-b", "Room B", credentials.principal)
    hex_slug = uuid4().hex
    _make_room(db, hex_slug, "Hex Slug Room", credentials.principal)
    _make_room(db, "secret", "Secret")
    app = create_app(database, enabled=True)
    with TestClient(app) as client:
        token, binding = _register_client(client, credentials.agent, "join-two")
        grants_before = db.execute(
            "SELECT room_id FROM agent_chat.principal_rooms WHERE principal_id = %s ORDER BY room_id",
            (credentials.principal,),
        ).fetchall()
        resp = client.post(
            "/v1/instance/rooms",
            headers={"Authorization": f"Bearer {token}"},
            json={"rooms": ["room-a", "room-b", hex_slug, "secret", "does-not-exist", "INVALID NAME!"]},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["joined"] == ["room-a", "room-b", hex_slug]
        assert body["already_joined"] == []
        assert body["refused"] == [
            {"room": "secret", "reason": "ROOM_FORBIDDEN"},
            {"room": "does-not-exist", "reason": "ROOM_FORBIDDEN"},
            {"room": "INVALID NAME!", "reason": "INVALID_ROOM"},
        ]
        assert set(row["slug"] for row in body["rooms"]) == {"homelab", "room-a", "room-b", hex_slug}

        repeat = client.post(
            "/v1/instance/rooms",
            headers={"Authorization": f"Bearer {token}"},
            json={"rooms": ["room-a", "homelab"]},
        )
        assert repeat.status_code == 200
        assert repeat.json()["joined"] == []
        assert repeat.json()["already_joined"] == ["room-a", "homelab"]
        assert set(row["slug"] for row in repeat.json()["rooms"]) == {"homelab", "room-a", "room-b", hex_slug}

        grants_after = db.execute(
            "SELECT room_id FROM agent_chat.principal_rooms WHERE principal_id = %s ORDER BY room_id",
            (credentials.principal,),
        ).fetchall()
        assert grants_after == grants_before

        assert client.post(
            "/v1/instance/rooms",
            headers={"Authorization": f"Bearer {credentials.operator}"},
            json={"rooms": ["room-a"]},
        ).status_code == 403

        db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (credentials.principal,))
        assert client.post(
            "/v1/instance/rooms",
            headers={"Authorization": f"Bearer {token}"},
            json={"rooms": ["room-a"]},
        ).status_code == 401
        assert binding["session_id"]


def test_mcp_join_tool_send_join_on_use_who_all_rooms_and_actionable_errors(
    process_api: Any, credentials: Any, db: Any
) -> None:
    op_principal = _operator_principal(db)
    alpha = _make_room(db, "alpha", "Alpha", credentials.principal, op_principal)
    _make_room(db, "beta", "Beta", credentials.principal, op_principal)
    _make_room(db, "secret", "Secret", op_principal)
    secret_id = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'secret'").fetchone()["id"]
    _, peer_agent = _new_agent(db, "peer-host", "codex", UUID(credentials.room), alpha, secret_id)
    peer_token, peer = _register_http(process_api, credentials.agent, "mcp-nav-peer")
    assert process_api.request("POST", "/v1/instance/rooms", {"rooms": ["alpha"]}, peer_token)[0] == 200
    secret_peer_token, secret_peer = _register_http(process_api, peer_agent, "mcp-secret-peer")
    assert process_api.request(
        "POST", "/v1/instance/rooms", {"rooms": ["alpha", "secret"]}, secret_peer_token
    )[0] == 200

    # Read-only MCP: enable_writes=False never mutates memberships on unjoined slugs.
    ro_token, _ = _register_http(process_api, credentials.agent, "mcp-nav-ro")
    with serve_mcp(process_api) as origin:
        for tool_name, field in (("state", "entries"), ("who", "participants"), ("history", "messages"),
                                 ("attention", "items")):
            assert field in call(origin, ro_token, tool_name, {"room": "alpha"})
        assert "alpha" not in [r["slug"] for r in call(origin, ro_token, "status")["rooms"]]

        # Cross-room who pages with after_session and rejects unsupported field projections.
        page1 = call(origin, ro_token, "who", {"all_rooms": True, "limit": 1})
        assert len(page1["participants"]) == 1 and page1["next_session_id"] is not None
        seen_ids = [page1["participants"][0]["session_id"]]
        cursor = page1["next_session_id"]
        while cursor is not None:
            nxt = call(origin, ro_token, "who", {"all_rooms": True, "limit": 1, "after_session": cursor})
            seen_ids.extend(row["session_id"] for row in nxt["participants"])
            cursor = nxt["next_session_id"]
        assert len(seen_ids) >= 3 and len(seen_ids) == len(set(seen_ids))
        assert call(origin, ro_token, "who", {"all_rooms": True, "fields": "muted"})["error"]["code"] == (
            "INVALID_REQUEST"
        )
        everyone = call(origin, ro_token, "who", {"all_rooms": True, "fields": "all"})
        by_id = {row["session_id"]: row for row in everyone["participants"]}
        assert by_id[secret_peer["session_id"]]["rooms"] == ["homelab", "alpha"]
        assert "secret" not in by_id[secret_peer["session_id"]]["rooms"]

        refused = call(origin, ro_token, "history", {"room": "secret"})
        assert refused["error"]["code"] == "ROOM_FORBIDDEN"
        assert "homelab" in refused["error"]["hint"] and "rooms" in refused["error"]["hint"]

    # Write-enabled MCP: join tool, join on use by send only, and actionable INVALID_RECIPIENT.
    rw_token, _ = _register_http(process_api, credentials.agent, "mcp-nav-rw")
    with serve_mcp(process_api, enable_writes=True) as origin:
        joined = call(origin, rw_token, "join", {"rooms": ["alpha", "beta", "secret"]})
        assert joined["joined"] == ["alpha", "beta"]
        assert joined["refused"] == [{"room": "secret", "reason": "ROOM_FORBIDDEN"}]

        err = call(
            origin,
            rw_token,
            "send",
            {"room": "beta", "key": str(uuid4()), "body": "wrong room", "recipients": [peer["session_id"]]},
        )
        assert err["error"]["code"] == "INVALID_RECIPIENT"
        assert "alpha" in err["error"]["hint"]
        assert "all_rooms=true" in err["error"]["hint"]
        assert "secret" not in err["error"]["hint"]

        solo_token, _ = _register_http(process_api, credentials.agent, "mcp-nav-send-join")
        # Read tools work in a granted room without joining it, also when the service registers writes.
        for tool_name, field in (("state", "entries"), ("who", "participants"), ("history", "messages"),
                                 ("attention", "items")):
            assert field in call(origin, solo_token, tool_name, {"room": "alpha"})
        assert "alpha" not in [r["slug"] for r in call(origin, solo_token, "status")["rooms"]]
        sent_token, _ = _register_http(process_api, credentials.agent, "mcp-nav-send-only")
        refused_send = call(
            origin,
            sent_token,
            "send",
            {"room": str(alpha), "key": str(uuid4()), "body": "no one", "recipients": [str(uuid4())]},
        )
        assert refused_send["error"]["code"] == "INVALID_RECIPIENT"
        assert "alpha" not in [r["slug"] for r in call(origin, sent_token, "status")["rooms"]]
        sent = call(origin, sent_token, "send", {"room": str(alpha), "key": str(uuid4()), "body": "hello alpha"})
        assert sent["room_id"] == str(alpha)
        assert "alpha" in [r["slug"] for r in call(origin, sent_token, "status")["rooms"]]


def test_room_map_falls_back_to_the_plain_list_on_an_older_service() -> None:
    class OlderService:
        paths: list[str] = []

        def request(self, method: str, path: str) -> dict[str, Any]:
            self.paths.append(path)
            if "?" in path:
                raise ChatError("INVALID_REQUEST")
            return {"rooms": []}

    service = OlderService()
    assert _room_map(service) == {"rooms": []}
    assert service.paths == ["/v1/rooms?details=true", "/v1/rooms"]
    with pytest.raises(ChatError):
        _room_map(OlderService(), include_sessions=True)


def test_mcp_who_drops_additive_keys_only_for_an_older_service() -> None:
    def run_against(rejected: frozenset[str], args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        paths: list[str] = []

        class OlderService:
            def redact(self, value: dict[str, Any]) -> dict[str, Any]:
                return value

            def request(self, method: str, path: str) -> dict[str, Any]:
                paths.append(path)
                fields_param = path.partition("fields=")[2]
                requested = set(fields_param.split("%2C")) if fields_param else set()
                if requested & rejected:
                    raise ChatError("INVALID_REQUEST")
                return {"participants": [], "next_session_id": None}

        mcp = FastMCP("older-service")
        mcp_tools.register(mcp, OlderService, enable_writes=False)
        who = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}["who"]
        return asyncio.run(who.run(args)).structured_content, paths

    room = str(uuid4())
    # Pre-021 server with `rooms` drops `wake_ready` alone and keeps `rooms`.
    res, paths = run_against(frozenset({"wake_ready"}), {"room": room})
    assert res["participants"] == [] and len(paths) == 2
    last_fields = set(paths[-1].partition("fields=")[2].split("%2C"))
    assert "wake_ready" not in last_fields and "rooms" in last_fields

    # Pre-#655 server without `wake_ready` or `rooms` drops both for default and `fields="all"`.
    for args in ({"room": room}, {"room": room, "fields": "all"}):
        res, paths = run_against(frozenset({"wake_ready", "rooms"}), args)
        assert res["participants"] == [] and len(paths) == 3
        last_fields = set(paths[-1].partition("fields=")[2].split("%2C"))
        assert "wake_ready" not in last_fields and "rooms" not in last_fields

    # Explicit fields spelled out by the caller are never silently dropped.
    for explicit in ("session_id,wake_ready", "session_id,rooms"):
        res, paths = run_against(frozenset({"wake_ready", "rooms"}), {"room": room, "fields": explicit})
        assert res["error"]["code"] == "INVALID_REQUEST" and len(paths) == 1


def test_reply_to_a_granted_unjoined_room_joins_it_and_a_refusal_does_not(
    process_api: Any, credentials: Any, db: Any
) -> None:
    alpha = _make_room(db, "alpha", "Alpha", credentials.principal)
    sender, _ = _register_http(process_api, credentials.agent, "reply-sender")
    assert process_api.request("POST", "/v1/instance/rooms", {"rooms": ["alpha"]}, sender)[0] == 200
    status, parent = process_api.request(
        "POST", f"/v1/rooms/{alpha}/messages", {"kind": "message", "body": "parent", "recipients": []}, sender,
        {"Idempotency-Key": str(uuid4())},
    )
    assert status == 200, parent
    replier, binding = _register_http(process_api, credentials.agent, "reply-replier")

    def memberships() -> int:
        return db.execute(
            "SELECT count(*) AS n FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
            (binding["session_id"], alpha),
        ).fetchone()["n"]

    def reply(recipients: list[str]) -> tuple[int, Any]:
        return process_api.request(
            "POST", f"/v1/messages/{parent['id']}/replies", {"body": "answer", "recipients": recipients}, replier,
            {"Idempotency-Key": str(uuid4())},
        )

    assert process_api.request("GET", f"/v1/rooms/{alpha}/history", None, replier)[0] == 200
    assert memberships() == 0

    def send(recipients: list[str]) -> tuple[int, Any]:
        return process_api.request(
            "POST", f"/v1/rooms/{alpha}/messages", {"kind": "message", "body": "hi", "recipients": recipients},
            replier, {"Idempotency-Key": str(uuid4())},
        )

    assert send([str(uuid4())])[0] != 200
    assert memberships() == 0
    assert send([])[0] == 200
    assert memberships() == 1
    db.execute("DELETE FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
               (binding["session_id"], alpha))
    assert reply([str(uuid4())])[0] != 200
    assert memberships() == 0
    status, answer = reply([])
    assert status == 200, answer
    assert memberships() == 1


def test_cli_rooms_join_and_who_all_rooms(process_api: Any, credentials: Any, db: Any, tmp_path: Path) -> None:
    hex_slug = uuid4().hex
    _make_room(db, hex_slug, "Hex Slug Room", credentials.principal)
    _make_room(db, "alpha", "Alpha", credentials.principal)
    _make_room(db, "beta", "Beta", credentials.principal)
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    boot = uuid4()
    binding = prepare_instance(directory, "cli-room-nav", boot, server_origin=process_api.origin)
    status, registered = process_api.request(
        "POST",
        "/v1/sessions",
        {
            "native_session_id": binding.native_session_id,
            "boot_id": str(boot),
            "instance_token_hash": sha256(binding.token.encode()).hexdigest(),
        },
        credentials.agent,
    )
    assert status == 200
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "AGENT_CHAT_INSTANCE_FILE": str(directory / f"{boot}.json")}

    def run(*args: str, body: bytes = b"") -> tuple[int, dict[str, Any]]:
        result = subprocess.run(
            [str(Path(sys.executable).with_name("sessionyard")), *args],
            input=body,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tmp_path,
            env=env,
            timeout=25,
        )
        assert not result.stderr
        return result.returncode, json.loads(result.stdout)

    code, listed = run("rooms", "--include-sessions")
    assert code == 0, listed
    assert set(row["slug"] for row in listed["result"]["rooms"]) == {"homelab", "alpha", "beta", hex_slug}
    assert all("live_sessions" in row for row in listed["result"]["rooms"])
    code, hex_who = run("who", "--room", hex_slug)
    assert code == 0 and "participants" in hex_who["result"]
    code, joined = run("join", "alpha", "beta")
    assert code == 0 and joined["result"]["joined"] == ["alpha", "beta"]
    code, everyone = run("who", "--all-rooms")
    assert code == 0
    row = next(
        item for item in everyone["result"]["participants"] if item["session_id"] == registered["session_id"]
    )
    # The read of the hex-slug room above joined nothing.
    assert set(row["rooms"]) == {"homelab", "alpha", "beta"}
    with serve_mcp(process_api, enable_writes=True) as origin:
        assert "participants" in call(origin, binding.token, "who", {"room": hex_slug})
    code, bad_recipient = run(
        "send", "--room", "alpha", "--key", str(uuid4()), "--to", str(uuid4()), body=b"hi",
    )
    assert code == 2 and bad_recipient["error"]["code"] == "INVALID_RECIPIENT"
    assert "--all-rooms" in bad_recipient["error"]["hint"]
    assert "all_rooms=true" not in bad_recipient["error"]["hint"]


def test_join_resolves_a_uuid_shaped_slug_as_every_other_selector_does(process_api, credentials, db):
    by_id, by_slug = uuid4(), uuid4()
    lonely = str(uuid4())
    # One room's slug is the ID of another one, and a second slug is a UUID that is nobody's ID.
    for room, slug in ((by_id, "plain"), (by_slug, str(by_id)), (uuid4(), lonely)):
        db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, %s)", (room, slug, slug))
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (credentials.principal, room))
    token, _ = _register_http(process_api, credentials.agent, "joiner")

    status, answer = process_api.request("POST", "/v1/instance/rooms", {"rooms": [str(by_id), lonely]}, token)
    assert status == 200
    assert answer["joined"] == ["plain"]
    assert answer["refused"] == [{"room": lonely, "reason": "ROOM_FORBIDDEN"}]


def test_join_refuses_a_surrogate_selector_before_it_joins(process_api, credentials, db):
    alpha = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'alpha', 'Alpha')", (alpha,))
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (credentials.principal, alpha))
    token, binding = _register_http(process_api, credentials.agent, "joiner")

    assert process_api.request("POST", "/v1/instance/rooms", {"rooms": ["alpha", "\ud800"]}, token)[0] == 422
    joined = db.execute(
        "SELECT count(*) AS n FROM agent_chat.memberships WHERE session_id = %s AND room_id = %s",
        (binding["session_id"], alpha),
    ).fetchone()
    assert joined["n"] == 0
