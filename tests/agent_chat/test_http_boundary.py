import asyncio
import json

import pytest

from agent_chat.http_boundary import RequestBoundary


@pytest.mark.parametrize("disconnect", [False, True])
def test_incomplete_request_never_reaches_application(disconnect):
    async def exercise():
        events = asyncio.Queue()
        events.put_nowait({"type": "http.request", "body": b'{"partial":', "more_body": True})
        if disconnect:
            events.put_nowait({"type": "http.disconnect"})
        sent = []

        async def unexpected_app(_scope, _receive, _send):
            pytest.fail("incomplete request reached mutation handler")

        async def send(message):
            sent.append(message)

        async with asyncio.timeout(8):
            await RequestBoundary(unexpected_app)(
                {"type": "http", "headers": [], "method": "POST", "path": "/v1/sessions", "query_string": b""},
                events.get,
                send,
            )
        if disconnect:
            assert sent == []
        else:
            assert sent[0]["status"] == 408
            assert json.loads(sent[1]["body"])["error"]["code"] == "REQUEST_TIMEOUT"

    asyncio.run(exercise())


ORIGIN = "https://chat.test"
ROOM = "/v1/rooms/00000000-0000-4000-8000-000000000001"


def cross(*, method="GET", path="/v1/events", query=b"", headers=(), body=b""):
    """Drive one request through the real boundary; report the response and whether the application saw it."""
    sent = []
    reached = []

    async def application(_scope, _receive, send):
        reached.append(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query,
        "headers": [(name.encode(), value.encode()) for name, value in headers],
    }
    asyncio.run(RequestBoundary(application, ORIGIN)(scope, receive, send))
    code = json.loads(sent[1]["body"])["error"]["code"] if sent[0]["status"] != 200 else None
    return sent[0]["status"], code, bool(reached)


def refused(response, status, code):
    assert response == (status, code, False)


def test_boundary_passes_a_clean_request_so_the_refusals_below_can_fail():
    assert cross() == (200, None, True)
    assert cross(query=b"after=1") == (200, None, True)


def test_get_with_a_body_is_refused_before_the_application():
    refused(cross(body=b"{}"), 422, "INVALID_REQUEST")
    refused(cross(method="HEAD", body=b"x"), 422, "INVALID_REQUEST")


@pytest.mark.parametrize(
    "name",
    [
        "cookie", "authorization", "last-event-id",
        "agent-chat-native-session", "agent-chat-connection-key-digest",
    ],
)
def test_a_duplicated_credential_or_cursor_header_is_refused(name):
    refused(cross(headers=[(name, "a"), (name, "b")]), 401, "UNAUTHENTICATED")
    assert cross(headers=[(name, "a")])[2] is True


@pytest.mark.parametrize(
    "method,path,status,expected",
    [
        ("GET", "/ui/chat.js", 200, b"no-cache"),
        ("GET", "/ui/chat.js", 304, b"no-cache"),
        ("GET", "/ui/chat.js", 404, b"no-store"),
        ("HEAD", "/ui/chat.js", 200, b"no-store"),
        ("GET", "/", 200, b"no-store"),
        ("GET", "/v1/events", 200, b"no-store"),
        ("GET", "/metrics", 304, b"no-store"),
    ],
)
def test_only_a_ui_asset_may_be_revalidated_whatever_the_route_sends(method, path, status, expected):
    sent = []

    async def application(_scope, _receive, send):
        await send({"type": "http.response.start", "status": status, "headers": [(b"Cache-Control", b"no-cache")]})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "query_string": b"", "headers": []}
    asyncio.run(RequestBoundary(application)(scope, receive, send))
    assert [value for name, value in sent[0]["headers"] if name.lower() == b"cache-control"] == [expected]


def test_query_string_is_bounded_in_bytes_and_in_fields():
    exact = b"after=" + b"1" * (4096 - len(b"after="))
    assert cross(query=exact) == (200, None, True)
    refused(cross(query=exact + b"1"), 422, "INVALID_REQUEST")
    four = b"after=1&before=2&limit=3&thread_id=4"
    assert cross(path=ROOM + "/history", query=four) == (200, None, True)
    refused(cross(path=ROOM + "/history", query=four + b"&extra=5"), 422, "INVALID_REQUEST")


@pytest.mark.parametrize(
    "path,query,allowed",
    [
        ("/v1/events", b"after=1", True),
        ("/v1/events", b"after=1&limit=5", False),
        ("/v1/events", b"after=1&after=2", False),
        (ROOM + "/participants", b"after_session=00000000-0000-4000-8000-000000000002&limit=5", True),
        (ROOM + "/participants", b"online=true&limit=5", True),
        (ROOM + "/participants", b"online=true&online=false", False),
        (ROOM + "/history", b"online=true", False),
        (ROOM + "/participants", b"after=1", False),
        (ROOM + "/participants", b"limit=1&limit=2", False),
        (ROOM + "/participants", b"thread_id=1", False),
        (ROOM + "/history", b"after_session=1", False),
        (ROOM + "/attention", b"after=1&limit=5&waiting_for=me", True),
        (ROOM + "/attention", b"before=1", False),
    ],
)
def test_each_route_accepts_only_its_own_query_names(path, query, allowed):
    response = cross(path=path, query=query)
    assert response == ((200, None, True) if allowed else (422, "INVALID_REQUEST", False))


def test_a_query_string_is_refused_on_a_mutation():
    refused(
        cross(method="POST", path="/v1/events", query=b"after=1", headers=[("origin", ORIGIN)]), 422, "INVALID_REQUEST"
    )


ROSTER_QUERY = (
    b"after_session=00000000-0000-4000-8000-000000000002&limit=5&online=true&sort=session&harness=pi&host=a"
    b"&repository=owner%2Frepo&ref=pr%3Aowner%2Frepo%231&q=text&fields=label"
)


def test_the_roster_accepts_its_filters_and_no_other_route_does():
    assert cross(path=ROOM + "/participants", query=ROSTER_QUERY) == (200, None, True)
    for name in (b"sort", b"harness", b"host", b"repository", b"ref", b"q", b"fields"):
        assert cross(path=ROOM + "/participants", query=name + b"=x") == (200, None, True)
        refused(cross(path=ROOM + "/participants", query=name + b"=x&" + name + b"=y"), 422, "INVALID_REQUEST")
        refused(cross(path=ROOM + "/history", query=name + b"=x"), 422, "INVALID_REQUEST")
        refused(cross(path=ROOM + "/state", query=name + b"=x"), 422, "INVALID_REQUEST")
        refused(cross(path="/v1/events", query=name + b"=x"), 422, "INVALID_REQUEST")
    # A name the roster does not know stays refused, and so does every route's own name on the wrong route.
    refused(cross(path=ROOM + "/participants", query=b"sort=activity&role=pm"), 422, "INVALID_REQUEST")
    refused(cross(path=ROOM + "/participants", query=b"thread_id=1&sort=activity"), 422, "INVALID_REQUEST")


class _Cursor:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, responder):
        self.queries = []
        self._responder = responder

    def transaction(self):
        from contextlib import nullcontext

        return nullcontext()

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        return self._responder(sql, params)


def test_single_headers_content_type_csp_and_hsts():
    from agent_chat.http_boundary import SECURITY_HEADERS, SINGLE_HEADERS

    assert "worker-src 'none'" in SECURITY_HEADERS["content-security-policy"]
    assert "strict-transport-security" in SECURITY_HEADERS
    for name in ("idempotency-key", "x-csrf-token", "content-type"):
        assert name.encode("ascii") in SINGLE_HEADERS
        refused(cross(headers=[(name, "a"), (name, "b")]), 401, "UNAUTHENTICATED")
    origin = ("origin", ORIGIN)
    refused(
        cross(method="POST", path="/v1/login", headers=[origin, ("content-type", "text/plain")], body=b"{}"),
        415,
        "UNSUPPORTED_MEDIA_TYPE",
    )
    refused(cross(method="POST", path="/v1/login", headers=[origin], body=b""), 415, "UNSUPPORTED_MEDIA_TYPE")
    refused(cross(method="POST", path="/v1/sessions", headers=[origin], body=b"{}"), 415, "UNSUPPORTED_MEDIA_TYPE")
    assert cross(
        method="POST",
        path="/v1/login",
        headers=[origin, ("content-type", "application/json; charset=utf-8")],
        body=b"{}",
    ) == (200, None, True)
    assert cross(method="POST", path="/v1/logout", headers=[origin], body=b"") == (200, None, True)


def test_principal_publication_and_wake_ceilings():
    from unittest.mock import patch
    from uuid import uuid4

    from agent_chat import deliveries, publication
    from agent_chat.models import (
        MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR,
        MAX_MESSAGES_PER_PRINCIPAL_HOUR,
        MAX_MESSAGES_PER_SESSION_HOUR,
        MAX_WAKES_PER_PRINCIPAL_HOUR,
        Actor,
        ChatError,
        DeliveryClaim,
        Publication,
    )

    actor = Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4())
    room = uuid4()

    def pub_db(used_principal):
        return _FakeDB(
            lambda sql, _p: _Cursor(
                row={"session_count": MAX_MESSAGES_PER_SESSION_HOUR - 1, "principal_count": used_principal}
            )
            if "principal_count" in sql
            else _Cursor()
        )

    with (
        patch.object(publication.events, "lock"),
        patch.object(publication, "authorize_room", return_value="agent"),
        patch.object(publication, "_conversation", side_effect=RuntimeError("passed-quota")) as conv,
    ):
        with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
            publication.publish(pub_db(MAX_MESSAGES_PER_PRINCIPAL_HOUR), actor, room, uuid4(),
                                Publication(kind="status", body="x"))
        conv.assert_not_called()
        with pytest.raises(RuntimeError, match="^passed-quota$"):
            publication.publish(pub_db(MAX_MESSAGES_PER_PRINCIPAL_HOUR - 1), actor, room, uuid4(),
                                Publication(kind="status", body="x"))
        conv.assert_called_once()

    msg_id, thread_id = uuid4(), uuid4()
    target_row = {
        "id": msg_id, "room_id": room, "thread_id": thread_id, "reply_to": None, "body": "q",
        "kind": "question", "created_at": "t", "position": 1, "sender_principal_id": uuid4(),
        "sender_session_id": uuid4(), "delivery_batch_id": None, "handed_at": None,
        "acknowledged_at": None, "replying_message_id": None, "uncertainty_reason": None, "too_old": False,
    }
    attempt_row = {
        "id": uuid4(), "batch_id": uuid4(), "instance_id": actor.instance_id, "ordinal": 1,
        "admitted_at": "t", "expires_at": "t", "outcome": None, "reason": None, "completed_at": None,
    }
    for direct, cap in ((False, MAX_WAKES_PER_PRINCIPAL_HOUR), (True, MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR)):
        key = "direct" if direct else "other"
        for used, should_fail in ((cap, True), (cap - 1, False)):
            db_wake = _FakeDB(
                lambda sql, _p: _Cursor(row=attempt_row) if "RETURNING *" in sql else _Cursor()
            )
            with (
                patch.object(deliveries.events, "lock"),
                patch.object(deliveries.events, "append_many"),
                patch.object(deliveries, "lock_agent"),
                patch.object(deliveries, "_blocked", return_value=False),
                patch.object(deliveries, "_targets", return_value=[dict(target_row)]),
                patch.object(deliveries, "reconcile"),
                patch.object(deliveries, "expire_undelivered"),
                patch.object(deliveries, "_recipient_state", return_value=[dict(target_row)]),
                patch.object(deliveries, "_refusal_sweep"),
                patch.object(deliveries, "deadline_spent", return_value=False),
                patch.object(deliveries, "consultations", return_value={thread_id: {"direct": direct, "open": True}}),
                patch.object(
                    deliveries, "_budget", return_value=({"remaining": 5, "direct": {"remaining": 5}}, {key: used})
                ),
            ):
                if should_fail:
                    with pytest.raises(ChatError, match="^WAKE_LIMIT$"):
                        deliveries.claim(db_wake, actor, uuid4(), DeliveryClaim(messages=(msg_id,)))
                    assert not any("delivery_batches" in q for q, _ in db_wake.queries)
                else:
                    result = deliveries.claim(db_wake, actor, uuid4(), DeliveryClaim(messages=(msg_id,)))
                    assert result["dispatch"] is True
                    assert any("delivery_batches" in q for q, _ in db_wake.queries)
    budget_db = _FakeDB(
        lambda _sql, _p: _Cursor(rows=[{"allowance": "other", "used": 2, "next_release_at": "t", "principal_used": 9}])
    )
    allowances, principal_used = deliveries._budget(budget_db, actor.session_id)
    assert len(budget_db.queries) == 1
    assert allowances["used"] == 2 and allowances["direct"]["used"] == 0 and principal_used == {"other": 9}


def test_toggle_throttle_and_resolved_by_attribution():
    from unittest.mock import patch
    from uuid import uuid4

    from agent_chat import feed, sessions, threads
    from agent_chat.models import MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR, Actor, ChatError

    actor = Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4())
    room, thread_id = uuid4(), uuid4()
    assert "t.resolved_by_principal_id AS thread_resolved_by_principal_id" in feed._HISTORY_HEAD
    assert "t.resolved_by_principal_id AS thread_resolved_by_principal_id" in feed._EVENTS
    viewed = feed.message_view({
        "sender_principal_id": actor.principal_id,
        "sender_session_id": actor.session_id,
        "thread_resolved_by_principal_id": actor.principal_id,
    })
    assert viewed["thread_resolved_by_principal_id"] == actor.principal_id

    db_mute = _FakeDB(
        lambda sql, _p: _Cursor(row={"principal_id": actor.principal_id, "muted": False})
        if "SELECT principal_id, muted" in sql
        else _Cursor(rows=[{"room_id": room}])
        if "FROM agent_chat.memberships" in sql
        else _Cursor(row={"n": MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR})
        if "e.kind = 'control'" in sql
        else _Cursor()
    )
    with (
        patch.object(sessions.events, "lock"),
        patch.object(sessions, "lock_actor", return_value="agent"),
        patch.object(sessions, "require_current"),
    ):
        with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
            sessions.mute(db_mute, actor, actor.session_id, True)
        assert sessions.mute(db_mute, actor, actor.session_id, False) == {
            "session_id": actor.session_id,
            "muted": False,
        }

    db_res = _FakeDB(
        lambda sql, _p: _Cursor(row={"room_id": room, "root_message_id": uuid4()})
        if "SELECT room_id" in sql
        else _Cursor(row={"ref_key": "pr:o/r#1", "resolved_at": None, "resolved_by_principal_id": None})
        if "SELECT ref_key" in sql
        else _Cursor(row={"n": MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR})
        if "e.kind = 'thread'" in sql
        else _Cursor()
    )
    with (
        patch.object(threads.events, "lock"),
        patch.object(threads, "lock_actor", return_value="agent"),
        patch.object(threads, "authorize_message_room"),
        patch.object(threads, "require_current"),
    ):
        with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
            threads.resolve(db_res, actor, thread_id, True)
        res = threads.resolve(db_res, actor, thread_id, False)
        assert res["resolved_by_principal_id"] is None


def test_two_worker_auto_reply_loop_terminates_at_reply_caps():
    from unittest.mock import patch
    from uuid import uuid4

    from agent_chat import deliveries, publication
    from agent_chat.models import DIRECT_REPLY_LIMIT, LOOP_REPLIES, LOOP_WINDOW_SECONDS, REPLY_LIMIT, Actor, ChatError

    params = deliveries.consultation_params()
    assert (params["reply_limit"], params["direct_reply_limit"], params["loop_replies"], params["loop_window"]) == (
        REPLY_LIMIT,
        DIRECT_REPLY_LIMIT,
        LOOP_REPLIES,
        LOOP_WINDOW_SECONDS,
    )
    workers = (
        Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4()),
        Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4()),
    )
    for direct, step_s, expected in (
        (False, 1, REPLY_LIMIT),
        (True, 1, LOOP_REPLIES),
        (True, LOOP_WINDOW_SECONDS + 1, DIRECT_REPLY_LIMIT),
    ):
        thread_id = uuid4()
        state = {"replies": 0, "stamps": [], "now": 0}

        def responder(sql, _p, st=state):
            if "SET agent_replies = agent_replies + 1" in sql:
                st["replies"] += 1
                st["stamps"].append(st["now"])
            return _Cursor()

        def fake_consult(_db, ids, _joining=(), is_direct=direct, st=state):
            limit = DIRECT_REPLY_LIMIT if is_direct else REPLY_LIMIT
            recent = [t for t in st["stamps"] if st["now"] - t <= LOOP_WINDOW_SECONDS]
            is_open = st["replies"] < limit and len(recent) < LOOP_REPLIES
            return {tid: {"direct": is_direct, "open": is_open} for tid in ids}

        db = _FakeDB(responder)
        with patch.object(publication.deliveries, "consultations", side_effect=fake_consult):
            accepted = 0
            for turn in range(expected + 1):
                state["now"] = turn * step_s
                sender, peer = workers[turn % 2], workers[(turn + 1) % 2]
                if turn < expected:
                    publication._count_reply(db, thread_id, sender, False, (peer.session_id,))
                    accepted += 1
                else:
                    with pytest.raises(ChatError, match="^CONSULTATION_LIMIT$"):
                        publication._count_reply(db, thread_id, sender, False, (peer.session_id,))
        assert accepted == state["replies"] == expected
