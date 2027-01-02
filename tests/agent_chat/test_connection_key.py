"""The connection key: one bearer of a harness process that names its live instance (issue #126)."""

from __future__ import annotations

import json
import logging
import secrets
from hashlib import sha256
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute

from agent_chat import storage
from agent_chat.api import create_app
from agent_chat.auth import ConnectionSelector, authenticate, lock_actor
from agent_chat.models import LEASE_SECONDS, ChatError
from agent_chat.protocol import CONNECTION_KEY_DIGEST_HEADER, NATIVE_SESSION_HEADER, connection_key_digest
from agent_chat.storage import connect, migrate
from tests.agent_chat.conftest import seed_actor

ORIGIN = "https://chat.example.invalid"
# The routes that the MCP tools call, from agent_chat/mcp/tools.py and the CLI selectors it reuses.
TOOL_ROUTES = {
    ("GET", "/v1/rooms"),
    ("GET", "/v1/rooms/{room}/participants"),
    ("GET", "/v1/rooms/{room}/history"),
    ("GET", "/v1/rooms/{room}/attention"),
    ("GET", "/v1/rooms/{room}/state"),
    ("GET", "/v1/instance/status"),
    ("POST", "/v1/rooms/{room}/messages"),
    ("POST", "/v1/messages/{message}/replies"),
    ("POST", "/v1/messages/{message}/ack"),
    ("POST", "/v1/sessions/{session}/mute"),
    ("POST", "/v1/threads/{thread}/resolution"),
    ("POST", "/v1/instance/lane"),
    ("POST", "/v1/instance/title"),
    ("POST", "/v1/instance/work"),
    ("POST", "/v1/instance/rooms"),
}


def digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


@pytest.fixture
def key() -> str:
    return "ack_" + secrets.token_urlsafe(32)


def join(http_api: Any, agent: str, name: str, key_digest: str | None = None, **fields: Any) -> tuple[Any, ...]:
    """Register `name`; return the status, the answer, the instance token and the request body."""
    token = secrets.token_hex(32)
    payload = {"native_session_id": name, "boot_id": str(uuid4()), "instance_token_hash": digest(token), **fields}
    headers = {} if key_digest is None else {CONNECTION_KEY_DIGEST_HEADER: key_digest}
    status, answer = http_api("POST", "/v1/sessions", payload, agent, headers)
    return status, answer, token, payload


def own_status(http_api: Any, key: str, selector: str | None = None) -> Any:
    """The session a key acts as, or the refusal code."""
    headers = {} if selector is None else {NATIVE_SESSION_HEADER: selector}
    status, answer = http_api("GET", "/v1/instance/status", token=key, headers=headers)
    if status != 200:
        assert status == 409
        return answer["error"]["code"]
    return answer["session_id"]


def test_a_key_acts_as_its_only_live_instance_until_that_ends(http_api, credentials, db, key):
    assert own_status(http_api, key) == "NOT_JOINED"
    _, first, token, _ = join(http_api, credentials.agent, "native-one", digest(key))
    join(http_api, credentials.agent, "native-without-key")
    assert own_status(http_api, key) == own_status(http_api, key, "native-one") == first["session_id"]
    # A wrong selector never acts as another session, also when only one is live.
    assert own_status(http_api, key, "native-without-key") == "AMBIGUOUS_CONNECTION"
    path = f"/v1/rooms/{credentials.room}/messages"
    status, sent = http_api(
        "POST", path, {"kind": "message", "body": "by key"}, key, {"Idempotency-Key": str(uuid4())}
    )
    assert status == 200 and sent["sender"]["session_id"] == first["session_id"]

    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    assert own_status(http_api, key) == own_status(http_api, key, "native-one") == "NOT_JOINED"
    # The rejoin registers the same key, which then follows the new instance.
    _, again, _, _ = join(http_api, credentials.agent, "native-one", digest(key))
    assert again["instance_id"] != first["instance_id"]
    assert own_status(http_api, key) == first["session_id"]
    db.execute("UPDATE agent_chat.instances SET heartbeat_at = heartbeat_at - make_interval(secs => %s)",
               (LEASE_SECONDS,))
    assert own_status(http_api, key) == "NOT_JOINED"


def test_several_live_instances_need_a_selector_that_names_one(http_api, credentials, db, key):
    names = ("native-one", "native/zażółć 100%")
    sessions = [join(http_api, credentials.agent, name, digest(key))[1]["session_id"] for name in names]
    assert own_status(http_api, key) == "AMBIGUOUS_CONNECTION"
    for selector in ("native-other", "", "%00", "%FF"):
        assert own_status(http_api, key, selector) == "AMBIGUOUS_CONNECTION"
    assert [own_status(http_api, key, quote(name, safe="")) for name in names] == sessions
    db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (credentials.principal,))
    assert own_status(http_api, key) == "NOT_JOINED"


def test_a_repeated_registration_keeps_its_key(http_api, credentials, db, key):
    _, first, token, payload = join(http_api, credentials.agent, "native-one", digest(key))
    assert join(http_api, credentials.agent, "native-one", digest(key), **payload)[:2] == (200, first)
    for other in (digest("ack_other"), None):
        status, answer, _, _ = join(http_api, credentials.agent, "native-one", other, **payload)
        assert (status, answer["error"]["code"]) == (409, "BINDING_CONFLICT")
    assert own_status(http_api, key) == first["session_id"]
    # After the lease every repeat gets the answer that makes a client start a new boot ID.
    db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds'")
    for other in (digest(key), digest("ack_other"), None):
        status, answer, _, _ = join(http_api, credentials.agent, "native-one", other, **payload)
        assert (status, answer["error"]["code"]) == (409, "STALE_INSTANCE")


@pytest.fixture
def other_agent(db, credentials) -> str:
    """The credential of a second agent principal in the same room."""
    token, principal = secrets.token_hex(32), uuid4()
    db.execute(
        """INSERT INTO agent_chat.principals(id, kind, credential_hash, host, harness)
        VALUES (%s, 'agent', %s, 'other-host', 'codex')""",
        (principal, digest(token)),
    )
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal, credentials.room))
    return token


def test_a_key_that_two_principals_hold_after_a_restore_acts_as_neither(http_api, credentials, db, key, other_agent):
    join(http_api, credentials.agent, "native-one", digest(key))
    db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (credentials.principal,))
    status, answer, _, _ = join(http_api, other_agent, "native-two", digest(key))
    assert (status, answer["error"]["code"]) == (409, "BINDING_CONFLICT")
    # Defense-in-depth: pre-existing state where two principals share a key still acts as neither.
    status, other, _, _ = join(http_api, other_agent, "native-two")
    assert status == 200
    db.execute(
        "UPDATE agent_chat.instances SET connection_key_hash = %s WHERE id = %s",
        (digest(key), other["instance_id"]),
    )
    db.execute("UPDATE agent_chat.principals SET revoked = false WHERE id = %s", (credentials.principal,))
    for selector in (None, "native-one", "native-two"):
        assert own_status(http_api, key, selector) == "AMBIGUOUS_CONNECTION"


def test_a_digest_of_another_credential_or_principal_is_refused_alike(
    http_api, credentials, db, key, caplog, other_agent
):
    caplog.set_level(logging.INFO, logger="agent_chat.api")
    _, bound, token, _ = join(http_api, credentials.agent, "native-one", digest(key))
    own = "f" * 64
    refusals = [
        join(http_api, credentials.agent, "native-two", digest(credentials.operator)),
        join(http_api, credentials.agent, "native-two", digest(token)),
        join(http_api, credentials.agent, "native-two", own, instance_token_hash=own),
        join(http_api, other_agent, "native-two", digest(key)),
        # The other direction: an instance token digest that is the key of a live instance.
        join(http_api, other_agent, "native-two", instance_token_hash=digest(key)),
    ]
    assert [(status, answer["error"]["code"]) for status, answer, _, _ in refusals] == [(409, "BINDING_CONFLICT")] * 5
    for malformed in (digest(key).upper(), key, ""):
        status, answer, _, _ = join(http_api, credentials.agent, "native-two", malformed)
        assert (status, answer["error"]["code"]) == (422, "INVALID_REQUEST")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.sessions").fetchone()["n"] == 1

    # Neither the key nor its digest is in an answer or a log line.
    roster = http_api("GET", f"/v1/rooms/{credentials.room}/participants", token=key)[1]
    shown = str([bound, refusals[-1][1], roster, http_api("GET", "/v1/instance/status", token=key)[1]]) + caplog.text
    assert "native-one" in shown and "BINDING_CONFLICT" in shown
    assert key not in shown and digest(key) not in shown

    # After the first principal's instance ends, its key digest remains reserved to that principal.
    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    for refusal in (
        join(http_api, other_agent, "native-two", digest(key)),
        join(http_api, other_agent, "native-two", instance_token_hash=digest(key)),
        join(http_api, credentials.agent, "native-two", instance_token_hash=digest(key)),
        join(http_api, credentials.agent, "native-two", digest("ack_" + "b" * 44), instance_token_hash=digest(key)),
    ):
        assert (refusal[0], refusal[1]["error"]["code"]) == (409, "BINDING_CONFLICT")
    status, rejoined, rejoin_tok, _ = join(http_api, credentials.agent, "native-one", digest(key))
    assert status == 200 and own_status(http_api, key) == rejoined["session_id"]
    assert http_api("POST", "/v1/instance/end", {}, rejoin_tok)[0] == 200
    status, rejoined, _, _ = join(http_api, credentials.agent, "native-one", digest(key))
    assert status == 200 and own_status(http_api, key) == rejoined["session_id"]
    assert db.execute(
        "SELECT count(*) AS n FROM agent_chat.connection_key_owners WHERE connection_key_hash = %s",
        (digest(key),),
    ).fetchone() == {"n": 1}

    # A lapsed lease (unended, heartbeat older than LEASE_SECONDS) also stays reserved to its principal.
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = heartbeat_at - make_interval(secs => %s) WHERE id = %s",
        (LEASE_SECONDS + 1, rejoined["instance_id"]),
    )
    assert own_status(http_api, key) == "NOT_JOINED"
    lapsed_status, lapsed_answer, _, _ = join(http_api, other_agent, "native-two", digest(key))
    assert (lapsed_status, lapsed_answer["error"]["code"]) == (409, "BINDING_CONFLICT")


def test_a_lease_that_ends_after_the_resolution_is_refused_at_the_lock(http_api, credentials, db, key):
    _, bound, token, _ = join(http_api, credentials.agent, "native-one", digest(key))
    actor = authenticate(db, key, connection=ConnectionSelector(None))
    assert str(actor.instance_id) == bound["instance_id"]
    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    with pytest.raises(ChatError, match="^STALE_INSTANCE$"), db.transaction():
        lock_actor(db, actor)


@pytest.mark.parametrize("bearer", ["ack_" + "a" * 42, "ack_" + "a" * 42 + "=", "ack_${KEY}", "acc_" + "a" * 43])
def test_a_malformed_key_is_no_key(http_api, bearer):
    assert connection_key_digest(bearer) is None
    status, answer = http_api("GET", "/v1/instance/status", token=bearer)
    assert (status, answer["error"]["code"]) == (401, "UNAUTHENTICATED")


@pytest.mark.parametrize("public_origin", [ORIGIN])
def test_only_the_tool_routes_accept_a_key(http_api, database, key):
    # Valid bodies, so that each request reaches authentication. A new route with a body needs a line here.
    delivery = {"receipts": [str(uuid4())]}
    session = {"session_id": str(uuid4())}
    native = {"native_session_id": "native", "boot_id": str(uuid4()), "instance_token_hash": "0" * 64}
    entry = {"state_key": "a:b:c", "value": {}, "ttl_seconds": 30}
    bodies: dict[str, Any] = {
        "/v1/sessions": native,
        "/v1/instance/heartbeat": {"native_state": "idle", "stopped": False, "plan_mode": False},
        "/v1/instance/lane": {"lane": None},
        "/v1/instance/title": {"title": None},
        "/v1/instance/work": {"repositories": {}},
        "/v1/instance/rooms": {"rooms": ["homelab"]},
        "/v1/instance/deliveries/claim": {"messages": [str(uuid4())]},
        "/v1/instance/deliveries/{attempt}/result": {"outcome": "handed"},
        "/v1/instance/receipts/delivered": delivery,
        "/v1/instance/receipts/feed/delivered": delivery,
        "/v1/sessions/{session}/mute": {"muted": True},
        "/v1/threads/{thread}/resolution": {"resolved": True},
        "/v1/messages/{message}/replies": {"body": "x"},
        "/v1/rooms": {"slug": "room", "label": "Room"},
        "/v1/rooms/{room}/memberships": session,
        "/v1/rooms/{room}/pm": {**session, "pm": True},
        "/v1/rooms/{room}/roles": {**session, "role": "pm", "assigned": True},
        "/v1/rooms/{room}/state": {"entries": [entry]},
        "/v1/rooms/{room}/messages": {"kind": "message", "body": "x"},
    }
    codes: dict[tuple[str, str], str] = {}
    for route in create_app(database, enabled=True, public_origin=ORIGIN).routes:
        # The login route reads no bearer; the other paths outside /v1 are public.
        if not isinstance(route, APIRoute) or not route.path.startswith("/v1/") or route.path == "/v1/login":
            continue
        path = route.path
        for name in route.param_convertors:
            path = path.replace("{" + name + "}", str(uuid4()))
        for method in route.methods:
            body = bodies.get(route.path, {}) if method == "POST" else None
            _, answer = http_api(method, path, body, key, {"Idempotency-Key": str(uuid4())})
            codes[method, route.path] = answer["error"]["code"]
    assert {route for route, code in codes.items() if code == "NOT_JOINED"} == TOOL_ROUTES
    assert {code for route, code in codes.items() if route not in TOOL_ROUTES} == {"UNAUTHENTICATED"}


def test_018_upgrades_017_and_indexes_historical_connection_key_lookups(database, monkeypatch):
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:17])
            migrate(client)
        room = client.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
        actor = seed_actor(client, room)
        historical_digest = digest("ack_" + "h" * 44)
        client.execute(
            "UPDATE agent_chat.instances SET ended_at = clock_timestamp(), connection_key_hash = %s WHERE id = %s",
            (historical_digest, actor.instance_id),
        )
        first_applied = migrate(client)
        second_applied = migrate(client)
        assert [entry["version"] for entry in first_applied] == [18, 19, 20, 21]
        assert second_applied == []
        ledger = client.execute("SELECT max(version) AS v FROM agent_chat.schema_migrations").fetchone()
        assert ledger == {"v": len(storage.MIGRATIONS)}
        indexes = {
            row["indexname"]: row["indexdef"]
            for row in client.execute("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'agent_chat'")
        }
        indexdef = indexes["instances_connection_key_all"]
        assert "(connection_key_hash)" in indexdef
        assert "connection_key_hash IS NOT NULL" in indexdef
        with client.transaction():
            client.execute("SET LOCAL enable_seqscan = off")
            single_plan = client.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) SELECT 1 FROM agent_chat.instances "
                "WHERE connection_key_hash = %s LIMIT 1",
                (historical_digest,),
            ).fetchone()["QUERY PLAN"]
            pair_plan = client.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) SELECT 1 FROM agent_chat.instances "
                "WHERE connection_key_hash IN (%s, %s) LIMIT 1",
                (historical_digest, digest("ack_" + "o" * 44)),
            ).fetchone()["QUERY PLAN"]
        assert "instances_connection_key_all" in json.dumps(single_plan)
        assert single_plan[0]["Plan"]["Actual Rows"] == 1
        assert "instances_connection_key_all" in json.dumps(pair_plan)
        assert pair_plan[0]["Plan"]["Actual Rows"] == 1


def _plan_nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child)


def test_019_upgrades_018_backfills_and_tracks_connection_key_owners(database, monkeypatch):
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:18])
            migrate(client)
        room = client.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
        actor_a = seed_actor(client, room)
        actor_b = seed_actor(client, room)
        key_a = digest("ack_" + "a" * 44)
        key_shared = digest("ack_" + "s" * 44)
        key_many = digest("ack_" + "m" * 44)
        key_updated = digest("ack_" + "u" * 44)
        fresh_token = digest("tok_" + "f" * 44)

        client.execute(
            "UPDATE agent_chat.instances SET ended_at = clock_timestamp(), connection_key_hash = %s WHERE id = %s",
            (key_a, actor_a.instance_id),
        )
        client.execute(
            "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, connection_key_hash) "
            "VALUES (%s, %s, %s, %s, %s)",
            (uuid4(), actor_a.session_id, uuid4(), sha256(uuid4().bytes).hexdigest(), key_a),
        )
        client.execute(
            "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, connection_key_hash, ended_at) "
            "VALUES (%s, %s, %s, %s, %s, clock_timestamp())",
            (uuid4(), actor_a.session_id, uuid4(), sha256(uuid4().bytes).hexdigest(), key_shared),
        )
        client.execute(
            "UPDATE agent_chat.instances SET ended_at = clock_timestamp(), connection_key_hash = %s WHERE id = %s",
            (key_shared, actor_b.instance_id),
        )
        client.execute(
            "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, ended_at) "
            "VALUES (%s, %s, %s, %s, clock_timestamp())",
            (uuid4(), actor_b.session_id, uuid4(), sha256(uuid4().bytes).hexdigest()),
        )

        first_applied = migrate(client)
        second_applied = migrate(client)
        assert [entry["version"] for entry in first_applied] == [19, 20, 21]
        assert second_applied == []
        ledger = client.execute("SELECT max(version) AS v FROM agent_chat.schema_migrations").fetchone()
        assert ledger == {"v": len(storage.MIGRATIONS)}

        owners = {
            (row["connection_key_hash"], row["principal_id"])
            for row in client.execute("SELECT connection_key_hash, principal_id FROM agent_chat.connection_key_owners")
        }
        assert owners == {
            (key_a, actor_a.principal_id),
            (key_shared, actor_a.principal_id),
            (key_shared, actor_b.principal_id),
        }

        for _ in range(50):
            client.execute(
                "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, connection_key_hash, ended_at) "
                "VALUES (%s, %s, %s, %s, %s, clock_timestamp())",
                (uuid4(), actor_a.session_id, uuid4(), sha256(uuid4().bytes).hexdigest(), key_many),
            )
        keyless_id = uuid4()
        client.execute(
            "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, ended_at) "
            "VALUES (%s, %s, %s, %s, clock_timestamp())",
            (keyless_id, actor_a.session_id, uuid4(), sha256(uuid4().bytes).hexdigest()),
        )
        assert client.execute(
            "SELECT principal_id FROM agent_chat.connection_key_owners WHERE connection_key_hash = %s",
            (key_many,),
        ).fetchall() == [{"principal_id": actor_a.principal_id}]
        client.execute(
            "UPDATE agent_chat.instances SET connection_key_hash = %s WHERE id = %s",
            (key_updated, keyless_id),
        )
        assert client.execute(
            "SELECT principal_id FROM agent_chat.connection_key_owners WHERE connection_key_hash = %s",
            (key_updated,),
        ).fetchall() == [{"principal_id": actor_a.principal_id}]
        client.execute(
            "UPDATE agent_chat.instances SET session_id = %s WHERE id = %s",
            (actor_b.session_id, keyless_id),
        )
        assert {
            row["principal_id"]
            for row in client.execute(
                "SELECT principal_id FROM agent_chat.connection_key_owners WHERE connection_key_hash = %s",
                (key_updated,),
            )
        } == {actor_a.principal_id, actor_b.principal_id}

        indexes = {
            row["indexname"]
            for row in client.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'agent_chat'")
        }
        assert "instances_connection_key_all" in indexes
        assert "connection_key_owners_pkey" in indexes

        with client.transaction():
            client.execute("SET LOCAL enable_seqscan = off")
            plan = client.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) "
                "SELECT 1 FROM agent_chat.connection_key_owners "
                "WHERE connection_key_hash IN (%s, %s) "
                "AND (connection_key_hash = %s OR principal_id <> %s) "
                "LIMIT 1",
                (fresh_token, key_many, fresh_token, actor_a.principal_id),
            ).fetchone()["QUERY PLAN"]
        assert plan[0]["Plan"]["Actual Rows"] == 0
        index_nodes = [
            node for node in _plan_nodes(plan[0]["Plan"]) if node.get("Index Name") == "connection_key_owners_pkey"
        ]
        assert len(index_nodes) == 1
        assert sum(node.get("Rows Removed by Filter", 0) for node in _plan_nodes(plan[0]["Plan"])) <= 1
