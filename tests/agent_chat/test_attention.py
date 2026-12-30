"""The attention view: what still waits for an answer in a room."""

from uuid import uuid4

import psycopg
import pytest

from agent_chat import feed, receipts, threads
from agent_chat.models import ChatError, Publication
from agent_chat.publication import publish


def post(db, actor, room, kind, *recipients, body="synthetic", **fields):
    request = Publication(kind=kind, body=body, recipients=tuple(item.session_id for item in recipients), **fields)
    return publish(db, actor, room, uuid4(), request)


def listed(db, actor, room, **query):
    return [item["id"] for item in feed.attention(db, actor, room, **query)["items"]]


@pytest.mark.parametrize("kind", ["decision_needed", "blocked_on"])
def test_a_decision_or_blocker_waits_for_an_operator_or_a_resolution(db, actors, kind):
    room, sender, peer, operator = actors
    post(db, operator, room, "message", ref_key="pr:owner/repo#1")
    answered = post(db, sender, room, kind, ref_key="pr:owner/repo#1")
    resolved = post(db, sender, room, kind)
    # An earlier operator message and a later message of another session close nothing.
    post(db, peer, room, "message", thread_id=answered["thread_id"])
    assert listed(db, operator, room) == [answered["id"], resolved["id"]]
    item = feed.attention(db, operator, room)["items"][0]
    row = next(row for row in feed.history(db, operator, room)["messages"] if row["id"] == answered["id"])
    same = ("id", "kind", "sender", "thread_id", "thread_ref_key", "created_at")
    assert item == {**{key: row[key] for key in same}, "excerpt": "synthetic"}
    assert item["thread_ref_key"] == "pr:owner/repo#1"

    post(db, operator, room, "message", thread_id=answered["thread_id"])
    assert listed(db, operator, room) == [resolved["id"]]
    threads.resolve(db, sender, resolved["thread_id"], True)
    assert listed(db, operator, room) == []
    # A decision after the operator's answer is a new item, and an item returns when its thread is reopened.
    again = post(db, sender, room, kind, thread_id=answered["thread_id"])
    threads.resolve(db, sender, resolved["thread_id"], False)
    assert listed(db, operator, room) == [resolved["id"], again["id"]]


@pytest.mark.parametrize("kind", ["question", "consultation"])
def test_a_question_lists_only_the_recipients_that_did_not_answer(db, actors, actor_factory, kind):
    room, sender, first, operator = actors
    second = actor_factory(room)
    question = post(db, sender, room, kind, first, second)
    post(db, sender, room, kind)  # addressed to nobody, so nobody owes an answer
    db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds' "
               "WHERE id = %s", (second.instance_id,))

    def open_recipients():
        items = feed.attention(db, operator, room)["items"]
        assert [item["id"] for item in items] == [question["id"]]
        return {row["session_id"]: row["online"] for row in items[0]["open_recipients"]}

    # An operator's message in the thread does not answer for a recipient.
    post(db, operator, room, "message", thread_id=question["thread_id"])
    assert open_recipients() == {first.session_id: True, second.session_id: False}
    recipient = feed.attention(db, operator, room)["items"][0]["open_recipients"][0]
    assert set(recipient) == {"session_id", "title", "harness", "host", "native_session_id", "online"}
    receipts.acknowledge(db, first, question["id"])
    assert open_recipients() == {second.session_id: False}
    db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() WHERE id = %s",
               (second.instance_id,))
    post(db, second, room, "reply", reply_to=question["id"])
    assert listed(db, operator, room) == []

    unanswered = post(db, sender, room, kind, first)
    assert listed(db, operator, room) == [unanswered["id"]]
    threads.resolve(db, operator, unanswered["thread_id"], True)
    assert listed(db, operator, room) == []


@pytest.mark.parametrize("kind", ["question", "consultation"])
def test_the_sender_never_waits_for_its_own_answer(db, actors, actor_factory, kind):
    room, sender, first, operator = actors
    second = actor_factory(room)
    post(db, sender, room, kind, sender)
    assert listed(db, operator, room) == []
    question = post(db, sender, room, kind, sender, first, second)
    post(db, first, room, "reply", reply_to=question["id"])
    item, = feed.attention(db, operator, room)["items"]
    assert item["id"] == question["id"]
    assert [row["session_id"] for row in item["open_recipients"]] == [second.session_id]
    assert listed(db, sender, room, waiting_for="me") == []
    assert listed(db, sender, room, waiting_for="others") == [question["id"]]
    post(db, second, room, "reply", reply_to=question["id"])
    assert listed(db, operator, room) == []


@pytest.mark.parametrize("change", [
    "DELETE FROM agent_chat.memberships WHERE session_id = %(session)s",
    "DELETE FROM agent_chat.principal_rooms WHERE principal_id = %(principal)s",
    "UPDATE agent_chat.principals SET revoked = true WHERE id = %(principal)s",
])
def test_a_live_recipient_outside_the_room_stays_listed_as_offline(db, actors, change):
    room, sender, recipient, operator = actors
    question = post(db, sender, room, "question", recipient)
    db.execute(change, {"session": recipient.session_id, "principal": recipient.principal_id})
    item, = feed.attention(db, operator, room)["items"]
    assert item["id"] == question["id"]
    assert [(row["session_id"], row["online"]) for row in item["open_recipients"]] == [(recipient.session_id, False)]


def test_an_expired_message_and_another_room_are_not_listed(db, actors):
    room, sender, _peer, operator = actors
    other = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'other', 'Other')", (other,))
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (operator.principal_id, other))
    post(db, operator, other, "decision_needed")
    blocker = post(db, sender, room, "blocked_on")
    assert listed(db, operator, room) == [blocker["id"]]
    db.execute("UPDATE agent_chat.messages SET expires_at = clock_timestamp() WHERE id = %s", (blocker["id"],))
    assert listed(db, operator, room) == []


def test_waiting_for_selects_my_unanswered_questions_or_the_ones_i_asked(db, actors):
    room, me, peer, operator = actors
    to_me = post(db, peer, room, "question", me)
    mine = post(db, me, room, "consultation", peer)
    decision = post(db, me, room, "decision_needed", peer)
    assert listed(db, me, room) == [to_me["id"], mine["id"], decision["id"]]
    assert listed(db, me, room, waiting_for="me") == [to_me["id"]]
    assert listed(db, me, room, waiting_for="others") == [mine["id"]]
    receipts.acknowledge(db, me, to_me["id"])
    receipts.acknowledge(db, peer, mine["id"])
    assert listed(db, me, room, waiting_for="me") == listed(db, me, room, waiting_for="others") == []
    with pytest.raises(ChatError, match="^SESSION_FORBIDDEN$"):
        feed.attention(db, operator, room, waiting_for="me")


def test_pages_hold_each_item_once_and_the_last_one_has_no_cursor(db, actors):
    room, sender, _peer, operator = actors
    expected = []
    for _ in range(5):
        expected.append(post(db, sender, room, "blocked_on")["id"])
        post(db, sender, room, "message")
    found, after = [], None
    for size in (2, 2, 1):
        page = feed.attention(db, operator, room, after=after, limit=2)
        assert len(page["items"]) == size
        found += [item["id"] for item in page["items"]]
        after = None if page["next_cursor"] is None else int(page["next_cursor"])
    assert found == expected and after is None


def test_a_long_body_is_cut_on_a_character(db, actors):
    room, sender, _peer, operator = actors
    limit = feed.EXCERPT_CHARS
    for body in ("\u017c" * limit, "\u017c" * (limit + 1)):
        post(db, sender, room, "blocked_on", body=body)
    whole, cut = (item["excerpt"] for item in feed.attention(db, operator, room)["items"])
    assert whole == "\u017c" * limit
    assert cut == "\u017c" * (limit - 1) + "\u2026"


def test_the_route_refuses_what_history_refuses_and_an_unknown_filter(http_api, credentials, register, make_viewer):
    path = f"/v1/rooms/{credentials.room}/attention"
    assert http_api("GET", path, token=credentials.operator) == (200, {"items": [], "next_cursor": None})
    for query, token, status, code in (
        ("", None, 401, "UNAUTHENTICATED"),
        ("", make_viewer(credentials.room).token, 401, "UNAUTHENTICATED"),  # a viewer signs in with a cookie only
        ("?waiting_for=me", credentials.operator, 403, "SESSION_FORBIDDEN"),
        ("?waiting_for=all", credentials.operator, 422, "INVALID_REQUEST"),
        ("?limit=101", credentials.operator, 422, "INVALID_REQUEST"),
        ("?after=9", credentials.operator, 422, "INVALID_CURSOR"),
    ):
        answer = http_api("GET", path + query, token=token)
        assert (answer[0], answer[1]["error"]["code"]) == (status, code), query
        if "waiting_for" not in query:
            assert http_api("GET", path.replace("attention", "history") + query, token=token) == answer


def test_the_query_reads_only_the_events_of_its_room_by_index(db, actors, monkeypatch):
    room, sender, _peer, operator = actors
    post(db, sender, room, "blocked_on")
    other = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'busy', 'Busy')", (other,))
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (operator.principal_id, other))
    root = post(db, operator, other, "message")
    db.execute(
        "INSERT INTO agent_chat.events(position, room_id, kind, message_id) "
        "SELECT 100 + n, %s, 'message', %s FROM generate_series(1, 5000) n",
        (other, root["id"]),
    )
    db.execute("UPDATE agent_chat.event_clock SET position = 5100")
    db.execute("ANALYZE agent_chat.events")
    statements = []
    execute = psycopg.Connection.execute

    def record(connection, query, params=None, **options):
        statements.append((query, params))
        return execute(connection, query, params, **options)

    monkeypatch.setattr(type(db), "execute", record)
    assert len(feed.attention(db, operator, room)["items"]) == 1
    query, params = next(item for item in statements if "AS online" in item[0])
    plan = "\n".join(row["QUERY PLAN"] for row in execute(db, "EXPLAIN " + query, params).fetchall())
    assert "events_room_position" in plan and "Seq Scan on events" not in plan, plan
    # One pass finds the open decisions. A lookup per decision would read a long thread again for each of them.
    assert "CTE undecided" in plan and "hashed SubPlan" in plan and "messages_thread" not in plan, plan
