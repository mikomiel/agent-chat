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
        "agent-chat-join-names",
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
        ("/v1/rooms", b"details=true&include_sessions=true&session_limit=6", True),
        ("/v1/rooms", b"session_limit=6&session_limit=2", False),
        ("/v1/rooms", b"unknown=1", False),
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
        (ROOM + "/threads", b"status=open&ref_only=true&before=10&limit=5", True),
        (ROOM + "/threads", b"after=1", False),
        (ROOM + "/threads", b"kind=message", False),
        (ROOM + "/threads", b"online=true", False),
        (ROOM + "/threads", b"status=open&status=all", False),
        (ROOM + "/history", b"kind=decision_needed&sender_session_id=00000000-0000-4000-8000-000000000002", True),
        (ROOM + "/history", b"kind=message&kind=status", False),
        (ROOM + "/attention", b"kind=message", False),
        (ROOM + "/participants", b"kind=message", False),
        (ROOM + "/state", b"kind=message", False),
        ("/v1/events", b"kind=message", False),
        (ROOM + "/threads", b"sender_session_id=00000000-0000-4000-8000-000000000002", False),
        (ROOM + "/attention", b"sender_session_id=00000000-0000-4000-8000-000000000002", False),
        (ROOM + "/participants", b"sender_session_id=00000000-0000-4000-8000-000000000002", False),
        (ROOM + "/state", b"sender_session_id=00000000-0000-4000-8000-000000000002", False),
        ("/v1/events", b"sender_session_id=00000000-0000-4000-8000-000000000002", False),
    ],
)
def test_each_route_accepts_only_its_own_query_names(path, query, allowed):
    response = cross(path=path, query=query)
    assert response == ((200, None, True) if allowed else (422, "INVALID_REQUEST", False))


def test_a_query_string_is_refused_on_a_mutation():
    refused(
        cross(method="POST", path="/v1/events", query=b"after=1", headers=[("origin", ORIGIN)]), 422, "INVALID_REQUEST"
    )
    assert cross(method="POST", path=ROOM + "/messages", query=b"route_by_ref=true") == (200, None, True)
    for query in (b"after=1", b"route_by_ref=true&route_by_ref=false"):
        refused(cross(method="POST", path=ROOM + "/messages", query=query), 422, "INVALID_REQUEST")
    refused(cross(method="POST", path="/v1/sessions", query=b"route_by_ref=true"), 422, "INVALID_REQUEST")
    refused(cross(method="GET", path=ROOM + "/messages", query=b"route_by_ref=true"), 422, "INVALID_REQUEST")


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


def test_resolved_by_attribution():
    from unittest.mock import patch
    from uuid import uuid4

    from agent_chat import feed, threads
    from agent_chat.models import Actor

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

    def respond(sql, _params):
        if "FROM agent_chat.threads t" in sql:
            return _Cursor(row={"room_id": room, "root_message_id": uuid4(), "live": True})
        if "SELECT ref_key" in sql:
            return _Cursor(row={"ref_key": "pr:o/r#1", "resolved_at": None, "resolved_by_principal_id": None})
        if "SELECT count(*) AS n FROM agent_chat.principal_toggle_ledger" in sql:
            return _Cursor(row={"n": 0})
        if "UPDATE agent_chat.threads" in sql:
            return _Cursor(
                row={"ref_key": "pr:o/r#1", "resolved_at": "t", "resolved_by_principal_id": actor.principal_id}
            )
        return _Cursor()

    db_res = _FakeDB(respond)
    with (
        patch.object(threads.events, "lock"),
        patch.object(threads.events, "append"),
        patch.object(threads, "lock_actor", return_value="agent"),
        patch.object(threads, "authorize_message_room"),
        patch.object(threads, "require_current"),
    ):
        resolved = threads.resolve(db_res, actor, thread_id, True)
        assert resolved["resolved_by_principal_id"] == actor.principal_id
        assert threads.resolve(db_res, actor, thread_id, False)["resolved_by_principal_id"] is None
