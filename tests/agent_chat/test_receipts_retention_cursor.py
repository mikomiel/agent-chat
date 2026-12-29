"""Unit tests for deliverable pending filtering, retention expiry guards, cursors, self-replies, and reply replays."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute

from agent_chat import api, deliveries, feed, publication, rooms, sessions, threads
from agent_chat.models import DELIVERY_MAX_AGE_SECONDS, Actor, ChatError, Publication, Reply


class _Cursor:
    def __init__(self, row: Any = None, rows: list[Any] | None = None) -> None:
        self._row = row
        self._rows = rows or []

    def fetchone(self) -> Any:
        return self._row

    def fetchall(self) -> list[Any]:
        return self._rows


class _FakeDB:
    def __init__(self, responder: Any) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._responder = responder

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        self.queries.append((sql, params))
        return self._responder(sql, params)


def _agent_actor() -> Actor:
    return Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4())


def test_status_pending_filters_non_deliverable_handed_aged_closed_and_exhausted() -> None:
    actor = _agent_actor()
    room_id = uuid4()

    def respond(sql: str, _params: Any) -> _Cursor:
        if "FROM agent_chat.sessions s JOIN agent_chat.instances i" in sql:
            return _Cursor(row={"session_id": actor.session_id, "instance_id": actor.instance_id, "muted": False})
        if "AS pending" in sql:
            return _Cursor(row={"pending": 1, "uncertain": 2})
        return _Cursor()

    db = _FakeDB(respond)
    with (
        patch.object(sessions, "lock_agent"),
        patch.object(sessions, "visible", return_value=[{"id": room_id}]),
        patch.object(sessions, "require_live"),
        patch.object(deliveries, "budget", return_value={}),
    ):
        result = sessions.status(db, actor, delivery_enabled=True)

    assert (result["pending"], result["uncertain"]) == (1, 2)
    sql, params = next((q, p) for q, p in db.queries if "AS pending" in q)
    for fragment in (
        "m.kind IN ('question', 'consultation', 'reply')",
        "r.handed_at IS NULL",
        "r.uncertainty_reason IS NULL",
        "make_interval(secs => %(max_age)s)",
        "consultation.open",
        "retry.refusal IS DISTINCT FROM 'DELIVERY_CLOSED'",
        "retry.refusal IS DISTINCT FROM 'DELIVERY_EXHAUSTED'",
    ):
        assert fragment in sql, fragment
    assert params["max_age"] == DELIVERY_MAX_AGE_SECONDS
    assert params["session"] == actor.session_id
    assert params["rooms"] == [room_id]


def test_participants_and_delivery_hints_filter_expired_and_redacted_metadata() -> None:
    actor = _agent_actor()
    room_id = uuid4()
    db_rooms = _FakeDB(lambda _sql, _params: _Cursor(rows=[]))
    with (
        patch.object(rooms, "authorize_room", return_value="agent"),
        patch.object(rooms, "require_current"),
        patch.object(rooms.roles, "current_all", return_value={"pm": None}),
    ):
        rooms.participants(db_rooms, actor, room_id, fields="session_id,last_published_at,last_seen_at,announced_prs")
    sql_rooms = db_rooms.queries[0][0]
    assert sql_rooms.count("m.expires_at > clock_timestamp()") >= 2
    assert "root.body IS NOT NULL AND root.expires_at > clock_timestamp()" in sql_rooms
    assert "b.heartbeat_at > clock_timestamp() - interval '720 hours'" in sql_rooms

    msg_id = uuid4()

    def respond_msg(sql: str, _params: Any) -> _Cursor:
        if "FROM agent_chat.messages m" in sql:
            return _Cursor(row={"id": msg_id, "room_id": room_id})
        return _Cursor(rows=[])

    db_pub = _FakeDB(respond_msg)
    publication._message(db_pub, msg_id)
    hint_sql = db_pub.queries[1][0]
    assert "m.body IS NOT NULL AND m.expires_at > clock_timestamp()" in hint_sql
    assert "b.heartbeat_at > clock_timestamp() - interval '720 hours'" in hint_sql


def test_threads_resolve_refuses_state_change_on_expired_or_redacted_root() -> None:
    actor = _agent_actor()
    room_id, thread_id, root_id = uuid4(), uuid4(), uuid4()

    def respond(sql: str, _params: Any) -> _Cursor:
        if "FROM agent_chat.threads t" in sql:
            return _Cursor(row={"room_id": room_id, "root_message_id": root_id, "live": False})
        return _Cursor(row={"ref_key": "pr:owner/repo#1", "resolved_at": None})

    db = _FakeDB(respond)
    with (
        patch.object(threads.events, "lock"),
        patch.object(threads, "lock_actor", return_value="operator"),
        patch.object(threads, "authorize_message_room"),
        patch.object(threads, "require_current"),
        patch.object(threads.events, "append") as append_mock,
    ):
        with pytest.raises(ChatError, match="^MESSAGE_EXPIRED$"):
            threads.resolve(db, actor, thread_id, True)
        append_mock.assert_not_called()
        # Repeating the existing state stays idempotent and appends no event.
        res = threads.resolve(db, actor, thread_id, False)
        assert res["resolved"] is False
        append_mock.assert_not_called()


def test_history_empty_backward_page_returns_safe_stop_cursor() -> None:
    actor = _agent_actor()
    room_id = uuid4()
    clock = {"position": 25, "retained_floor": 4}
    db = _FakeDB(lambda _sql, _params: _Cursor())
    with (
        patch.object(feed, "authorize_room", return_value="agent"),
        patch.object(feed, "_snapshot", return_value=(clock, [])),
    ):
        page_at_1 = feed.history(db, actor, room_id, before=1, limit=10)
        page_above_floor = feed.history(db, actor, room_id, before=10, limit=10)
    assert page_at_1["next_cursor"] == "1" and page_at_1["has_more"] is False
    assert page_above_floor["next_cursor"] == "4" and page_above_floor["has_more"] is False
    assert int(page_at_1["next_cursor"]) < clock["position"]


def test_self_reply_excludes_sender_from_implicit_recipients() -> None:
    actor = _agent_actor()
    room_id, thread_id, parent_id, reply_id = uuid4(), uuid4(), uuid4(), uuid4()
    inserted_recipients: list[Any] = []

    def respond(sql: str, params: Any) -> _Cursor:
        if "FROM agent_chat.requests" in sql:
            return _Cursor(row=None)
        if "count(*) AS n" in sql:
            return _Cursor(row={"n": 0})
        if "INSERT INTO agent_chat.recipients" in sql:
            inserted_recipients.append(params)
        return _Cursor()

    db = _FakeDB(respond)
    with (
        patch.object(publication.events, "lock"),
        patch.object(publication, "authorize_room", return_value="agent"),
        patch.object(publication, "_conversation", return_value=(thread_id, actor.session_id, True)),
        patch.object(publication, "member", return_value=True),
        patch.object(publication, "_count_reply"),
        patch.object(publication.roles, "stamp", return_value=None),
        patch.object(publication.events, "append"),
        patch.object(publication.receipts, "replied"),
        patch.object(publication, "require_current"),
        patch.object(publication, "_message", return_value={"id": reply_id, "recipients": []}),
    ):
        result = publication.publish(
            db,
            actor,
            room_id,
            uuid4(),
            Publication(kind="reply", body="note", reply_to=parent_id, recipients=(), receipts=True),
        )
    assert result["recipients"] == []
    assert inserted_recipients == []


def test_api_reply_checks_idempotency_before_locating_absent_parent() -> None:
    actor = _agent_actor()
    stored_room, missing_parent, key = uuid4(), uuid4(), uuid4()
    db = _FakeDB(
        lambda sql, _params: _Cursor(row={"room_id": stored_room}) if "FROM agent_chat.requests" in sql else _Cursor()
    )
    app = api.create_app("postgresql://unused", enabled=True)
    route = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/v1/messages/{message}/replies")
    fake_request = SimpleNamespace(cookies={}, headers={"authorization": "Bearer synthetic-token"})
    with (
        patch.object(api, "authenticate", return_value=actor),
        patch.object(api.event_store, "lock"),
        patch.object(api.receipts, "locate", side_effect=ChatError("NOT_FOUND")) as locate_mock,
        patch.object(api, "publish", side_effect=ChatError("IDEMPOTENCY_CONFLICT")) as publish_mock,
    ):
        with pytest.raises(ChatError, match="^IDEMPOTENCY_CONFLICT$"):
            route.endpoint(missing_parent, Reply(body="replay"), fake_request, None, key, db)
    locate_mock.assert_not_called()
    assert publish_mock.call_args.args[2] == stored_room
