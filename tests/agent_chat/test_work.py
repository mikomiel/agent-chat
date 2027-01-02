"""the per-instance work declaration and the roster activity/PR fields."""

from __future__ import annotations

import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agent_chat import feed, rooms, sessions
from agent_chat.models import LEASE_SECONDS, ChatError, Publication, WorkDeclaration
from agent_chat.publication import publish
from agent_chat.retention import prune


def _instance(http_api: Any, credentials: Any, name: str) -> str:
    token = secrets.token_hex(32)
    status, _binding = http_api(
        "POST",
        "/v1/sessions",
        {
            "native_session_id": name,
            "boot_id": str(uuid4()),
            "instance_token_hash": sha256(token.encode()).hexdigest(),
        },
        credentials.agent,
    )
    assert status == 200
    return token


def _declare(http_api: Any, token: str, repositories: Any) -> tuple[int, dict[str, Any]]:
    return http_api("POST", "/v1/instance/work", {"repositories": repositories}, token)


def test_a_live_instance_declares_both_forges(http_api: Any, credentials: Any) -> None:
    token = _instance(http_api, credentials, "worker-declares")
    repositories = {"forgejo": ["owner/project"], "github": ["owner/project"]}
    status, body = _declare(http_api, token, repositories)
    assert status == 200 and body["repositories"] == repositories
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert status == 200 and own["repositories"] == repositories
    status, page = http_api("GET", f"/v1/rooms/{credentials.room}/participants?limit=100", token=token)
    assert status == 200
    row = next(item for item in page["participants"] if item["session_id"] == own["session_id"])
    assert row["repositories"] == repositories


def test_a_declaration_replaces_the_previous_one(http_api: Any, credentials: Any) -> None:
    token = _instance(http_api, credentials, "worker-replaces")
    assert _declare(http_api, token, {"forgejo": ["owner/project"]})[0] == 200
    status, body = _declare(http_api, token, {"github": ["owner/project"]})
    assert status == 200 and body["repositories"] == {"github": ["owner/project"]}
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert own["repositories"] == {"github": ["owner/project"]}


def test_an_empty_map_clears_the_declaration(http_api: Any, credentials: Any) -> None:
    token = _instance(http_api, credentials, "worker-clears")
    assert _declare(http_api, token, {"forgejo": ["owner/project"]})[0] == 200
    status, body = _declare(http_api, token, {})
    assert status == 200 and body["repositories"] == {}
    assert http_api("GET", "/v1/instance/status", token=token)[1]["repositories"] == {}


def test_a_new_instance_starts_empty(http_api: Any, credentials: Any) -> None:
    first = _instance(http_api, credentials, "worker-first")
    assert _declare(http_api, first, {"forgejo": ["owner/project"]})[0] == 200
    second = _instance(http_api, credentials, "worker-second")
    assert http_api("GET", "/v1/instance/status", token=second)[1]["repositories"] == {}


def test_an_offline_instance_reports_no_work(http_api: Any, db: Any, credentials: Any) -> None:
    token = _instance(http_api, credentials, "worker-offline")
    repositories = {"forgejo": ["owner/project"]}
    assert _declare(http_api, token, repositories)[0] == 200
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert status == 200 and own["repositories"] == repositories
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s)"
        " WHERE session_id = %s",
        (LEASE_SECONDS + 1, own["session_id"]),
    )
    status, page = http_api(
        "GET", f"/v1/rooms/{credentials.room}/participants?limit=100", token=credentials.operator
    )
    assert status == 200
    row = next(item for item in page["participants"] if item["session_id"] == own["session_id"])
    assert row["online"] is False
    assert row["repositories"] == {}


def test_an_ended_instance_reports_no_work(http_api: Any, credentials: Any) -> None:
    token = _instance(http_api, credentials, "worker-ended")
    assert _declare(http_api, token, {"forgejo": ["owner/project"]})[0] == 200
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert status == 200
    status, _body = http_api("POST", "/v1/instance/end", {}, token)
    assert status == 200
    status, page = http_api(
        "GET", f"/v1/rooms/{credentials.room}/participants?limit=100", token=credentials.operator
    )
    assert status == 200
    row = next(item for item in page["participants"] if item["session_id"] == own["session_id"])
    assert row["online"] is False
    assert row["repositories"] == {}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"repositories": None},
        {"repositories": {"bitbucket": ["owner/repo"]}},
        {"repositories": {"forgejo": ["not-a-repository"]}},
        {"repositories": {"forgejo": ["owner/repo#1"]}},
        {"repositories": {"forgejo": ["owner/repo"] * 17}},
        {"repositories": {"forgejo": ["owner/repo"] * 16, "github": ["owner/repo"] * 17}},
    ],
    ids=["missing", "null", "unknown-forge", "no-slash", "ref-in-name", "17-in-one-forge", "33-total"],
)
def test_an_invalid_declaration_is_refused(http_api: Any, credentials: Any, payload: dict[str, Any]) -> None:
    token = _instance(http_api, credentials, "worker-invalid")
    status, body = http_api("POST", "/v1/instance/work", payload, token)
    assert (status, body["error"]["code"]) == (422, "INVALID_REQUEST")
    assert http_api("GET", "/v1/instance/status", token=token)[1]["repositories"] == {}


def test_registration_with_repositories_joins_granted_rooms_at_start(
    db: Any, database: str, credentials: Any
) -> None:
    from starlette.testclient import TestClient

    from agent_chat.api import create_app
    from agent_chat.models import RoomRoute

    widgets = _room(db, "widgets", credentials.principal)
    team = _room(db, "team-a", credentials.principal)
    ungranted = _room(db, "ungranted")
    grants_before = db.execute(
        "SELECT principal_id, room_id FROM agent_chat.principal_rooms ORDER BY room_id"
    ).fetchall()
    app = create_app(
        database,
        enabled=True,
        room_routes={"team-a": RoomRoute(repositories=["acme/routed"])},
    )
    token = secrets.token_hex(32)
    repositories = {
        "github": ["acme/widgets", "acme/routed", "acme/ungranted"],
        "gitlab": ["group/sub/service"],
    }
    with TestClient(app) as client:
        resp = client.post(
            "/v1/sessions",
            headers={"Authorization": f"Bearer {credentials.agent}"},
            json={
                "native_session_id": "worker-at-registration",
                "boot_id": str(uuid4()),
                "instance_token_hash": sha256(token.encode()).hexdigest(),
                "repositories": repositories,
            },
        )
        assert resp.status_code == 200, resp.text
        binding = resp.json()
        assert set(binding) == {"session_id", "instance_id", "room_id", "host", "harness"}
        assert _joined(db) == ["homelab", "team-a", "widgets"]
        # Registration stores the map without creating or widening any grant.
        assert db.execute(
            "SELECT principal_id, room_id FROM agent_chat.principal_rooms ORDER BY room_id"
        ).fetchall() == grants_before
        assert db.execute(
            "SELECT 1 FROM agent_chat.principal_rooms WHERE room_id = %s", (ungranted,)
        ).fetchone() is None
        assert db.execute(
            "SELECT 1 FROM agent_chat.memberships WHERE room_id = %s", (ungranted,)
        ).fetchone() is None
        own = client.get("/v1/instance/status", headers={"Authorization": f"Bearer {token}"})
        assert own.status_code == 200
        assert own.json()["repositories"] == {k: sorted(v) for k, v in repositories.items()}
        assert {row["id"] for row in own.json()["rooms"]} == {
            credentials.room, str(widgets), str(team),
        }


def test_registration_without_repositories_keeps_the_old_behavior(
    http_api: Any, db: Any, credentials: Any
) -> None:
    _room(db, "widgets", credentials.principal)
    token = secrets.token_hex(32)
    status, binding = http_api(
        "POST",
        "/v1/sessions",
        {
            "native_session_id": "worker-no-work",
            "boot_id": str(uuid4()),
            "instance_token_hash": sha256(token.encode()).hexdigest(),
        },
        credentials.agent,
    )
    assert status == 200 and set(binding) == {"session_id", "instance_id", "room_id", "host", "harness"}
    assert _joined(db) == ["homelab"]
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert status == 200 and own["repositories"] == {}
    assert {row["id"] for row in own["rooms"]} == {credentials.room}


@pytest.mark.parametrize(
    ("repositories", "accepted"),
    [
        (None, True),
        ({"bitbucket": ["owner/repo"]}, False),
        ({"forgejo": ["not-a-repository"]}, False),
        ({"forgejo": ["owner/repo"] * 17}, False),
    ],
)
def test_registration_validates_an_optional_repository_map(
    http_api: Any, credentials: Any, repositories: Any, accepted: bool
) -> None:
    token = secrets.token_hex(32)
    payload: dict[str, Any] = {
        "native_session_id": "worker-at-registration-validated",
        "boot_id": str(uuid4()),
        "instance_token_hash": sha256(token.encode()).hexdigest(),
        "repositories": repositories,
    }
    status, body = http_api("POST", "/v1/sessions", payload, credentials.agent)
    if accepted:
        assert status == 200 and "error" not in body
    else:
        assert (status, body["error"]["code"]) == (422, "INVALID_REQUEST")


def test_roster_activity_and_announced_prs(http_api: Any, db: Any, credentials: Any, actors: Any) -> None:
    room, first, second, operator = actors
    root = feed.message_view(
        publish(
            db,
            first,
            room,
            uuid4(),
            Publication(kind="message", body="announce", ref_key="pr:owner/project#7"),
        )
    )
    publish(db, second, room, uuid4(), Publication(kind="message", body="join", thread_id=root["thread_id"]))
    publish(db, second, room, uuid4(), Publication(kind="message", body="unrelated"))

    page = rooms.participants(db, operator, room)
    rows = {row["session_id"]: row for row in page["participants"]}
    mine, theirs = rows[first.session_id], rows[second.session_id]
    assert mine["announced_prs"] == [
        {
            "ref_key": "pr:owner/project#7",
            "repository": "owner/project",
            "number": 7,
            "created_at": mine["announced_prs"][0]["created_at"],
        }
    ]
    assert theirs["announced_prs"] == []
    assert mine["messages_24h"] == 1 and theirs["messages_24h"] == 2
    assert mine["last_published_at"] is not None and theirs["last_published_at"] is not None
    assert set(mine) >= {"repositories", "last_published_at", "messages_24h", "announced_prs"}
    assert page["roles"]["pm"] is None


def test_a_reply_in_a_pr_thread_does_not_announce_it(http_api: Any, db: Any, credentials: Any, actors: Any) -> None:
    room, first, second, operator = actors
    root = feed.message_view(
        publish(db, first, room, uuid4(), Publication(kind="message", body="announce", ref_key="pr:owner/repo#9"))
    )
    feed.message_view(
        publish(
            db, second, room, uuid4(), Publication(kind="message", body="reply", thread_id=root["thread_id"])
        )
    )
    rows = {row["session_id"]: row for row in rooms.participants(db, operator, room)["participants"]}
    assert rows[first.session_id]["announced_prs"][0]["number"] == 9
    assert rows[second.session_id]["announced_prs"] == []


def test_announced_prs_are_capped_at_twenty(http_api: Any, db: Any, credentials: Any, actors: Any) -> None:
    room, first, _second, operator = actors
    for number in range(1, 22):
        feed.message_view(
            publish(
                db, first, room, uuid4(), Publication(kind="message", body="p", ref_key=f"pr:owner/repo#{number}")
            )
        )
    row = next(
        item
        for item in rooms.participants(db, operator, room)["participants"]
        if item["session_id"] == first.session_id
    )
    assert len(row["announced_prs"]) == 20
    assert row["announced_prs"][0]["number"] == 21


def _room(db: Any, slug: str, *principals: Any) -> str:
    room = str(uuid4())
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, %s)", (room, slug, slug))
    for principal in principals:
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal, room))
    return room


def _joined(db: Any) -> list[str]:
    """The slug of every membership; a test here has one session."""
    rows = db.execute(
        "SELECT r.slug FROM agent_chat.memberships m JOIN agent_chat.rooms r ON r.id = m.room_id ORDER BY r.slug"
    ).fetchall()
    return [row["slug"] for row in rows]


def test_a_declaration_joins_only_the_granted_rooms_of_its_repositories(
    http_api: Any, db: Any, credentials: Any
) -> None:
    room = _room(db, "widgets", credentials.principal)
    _room(db, "other", credentials.principal)
    _room(db, "ungranted")
    token = _instance(http_api, credentials, "worker-joins")
    grants = db.execute("SELECT * FROM agent_chat.principal_rooms ORDER BY room_id").fetchall()
    # Two owners on two forges name one room; a repository without a grant or a room is stored and is no error.
    repositories = {"forgejo": ["acme/ungranted", "acme/widgets"], "github": ["acme/roomless", "mirror/Widgets"]}
    status, body = _declare(http_api, token, repositories)
    assert status == 200 and body["repositories"] == repositories
    assert [item["slug"] for item in body["rooms"]] == ["homelab", "widgets"]
    assert body["rooms"][1] == {"id": room, "slug": "widgets", "label": "widgets"}
    assert _joined(db) == ["homelab", "widgets"]
    assert db.execute("SELECT * FROM agent_chat.principal_rooms ORDER BY room_id").fetchall() == grants

    # Neither another declaration nor a cleared one leaves the room.
    for declared in ({"github": ["acme/ungranted"]}, {}):
        status, body = _declare(http_api, token, declared)
        assert status == 200 and [item["slug"] for item in body["rooms"]] == ["homelab", "widgets"]

    db.execute("DELETE FROM agent_chat.principal_rooms WHERE room_id = %s", (room,))
    status, body = http_api("GET", f"/v1/rooms/{room}/history", token=token)
    assert (status, body["error"]["code"]) == (403, "ROOM_FORBIDDEN")


def test_a_joined_room_survives_a_new_boot_and_work_restores_a_pruned_one(
    http_api: Any, db: Any, credentials: Any, register: Any
) -> None:
    _room(db, "widgets", credentials.principal)
    service = SimpleNamespace(request=http_api)
    work = {"github": ["acme/widgets"]}
    token, binding = register(service, credentials, "worker-returns")
    assert set(binding) == {"session_id", "instance_id", "room_id", "host", "harness"}
    assert _declare(http_api, token, work)[0] == 200
    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    token, _binding = register(service, credentials, "worker-returns")
    assert _joined(db) == ["homelab", "widgets"]

    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '169 hours'")
    prune(db)
    assert _joined(db) == []
    token, _binding = register(service, credentials, "worker-returns")
    assert _joined(db) == ["homelab"]
    assert _declare(http_api, token, work)[0] == 200
    assert _joined(db) == ["homelab", "widgets"]


def test_a_lease_that_expires_during_the_grant_wait_writes_nothing(
    process_api: Any, db: Any, credentials: Any, register: Any, lock_wait: Any, expiry_margin: int
) -> None:
    _room(db, "widgets", credentials.principal)
    token, _binding = register(process_api, credentials, "worker-lapses")
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s)",
        (LEASE_SECONDS - expiry_margin,),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.principal_rooms FOR UPDATE")
            call = pool.submit(_declare, process_api.request, token, {"github": ["acme/widgets"]})
            lock_wait("FOR SHARE OF pr", timeout=expiry_margin)
            time.sleep(expiry_margin)
        status, body = call.result(timeout=8)
    assert (status, body["error"]["code"]) == (409, "STALE_INSTANCE")
    assert db.execute("SELECT repositories FROM agent_chat.instances").fetchone()["repositories"] in (None, {})
    assert _joined(db) == ["homelab"]


def test_an_operator_join_of_the_same_session_does_not_deadlock_a_declaration(
    http_api: Any, db: Any, credentials: Any, register: Any, lock_wait: Any
) -> None:
    operator = db.execute("SELECT id FROM agent_chat.principals WHERE kind = 'operator'").fetchone()["id"]
    room = _room(db, "widgets", credentials.principal, operator)
    token, binding = register(SimpleNamespace(request=http_api), credentials, "worker-contended")
    join = f"/v1/rooms/{room}/memberships"
    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            # Lets the declaration insert its membership, then holds it open where it lists the rooms. The join
            # shares the principal, session and grant locks and waits for that membership.
            db.execute("SELECT 1 FROM agent_chat.rooms WHERE id = %s FOR NO KEY UPDATE", (room,))
            declared = pool.submit(_declare, http_api, token, {"github": ["acme/widgets"]})
            lock_wait("FOR SHARE OF r, pr")
            joined = pool.submit(http_api, "POST", join, {"session_id": binding["session_id"]}, credentials.operator)
            lock_wait("INSERT INTO agent_chat.memberships")
        status, body = declared.result(timeout=8)
        assert status == 200 and [item["slug"] for item in body["rooms"]] == ["homelab", "widgets"]
        assert joined.result(timeout=8)[0] == 200
    assert _joined(db) == ["homelab", "widgets"]


def test_gitlab_nested_work_declaration_and_roster_filter(http_api: Any, db: Any, credentials: Any) -> None:
    room = _room(db, "service", credentials.principal)
    token = _instance(http_api, credentials, "worker-gitlab")
    repositories = {"gitlab": ["group/subgroup/service"]}
    status, body = _declare(http_api, token, repositories)
    assert status == 200 and body["repositories"] == repositories
    assert [item["slug"] for item in body["rooms"]] == ["homelab", "service"]
    assert body["rooms"][1]["id"] == room
    status, own = http_api("GET", "/v1/instance/status", token=token)
    assert status == 200 and own["repositories"] == repositories
    status, page = http_api(
        "GET",
        f"/v1/rooms/{credentials.room}/participants?repository=group/subgroup/service",
        token=token,
    )
    assert status == 200 and [row["session_id"] for row in page["participants"]] == [own["session_id"]]


def test_room_routes_group_repositories_and_forges_with_precedence(
    db: Any, database: str, credentials: Any
) -> None:
    from starlette.testclient import TestClient

    from agent_chat.api import create_app
    from agent_chat.models import RoomRoute

    _room(db, "team-a", credentials.principal)
    _room(db, "github", credentials.principal)
    _room(db, "widgets", credentials.principal)
    _room(db, "other", credentials.principal)
    app = create_app(
        database,
        enabled=True,
        room_routes={
            "team-a": RoomRoute(repositories=["acme/widgets", "acme/docs"]),
            "github": RoomRoute(forges=["github"]),
        },
    )
    token = secrets.token_hex(32)
    with TestClient(app) as client:
        reg = client.post(
            "/v1/sessions",
            headers={"Authorization": f"Bearer {credentials.agent}"},
            json={
                "native_session_id": "worker-routed",
                "boot_id": str(uuid4()),
                "instance_token_hash": sha256(token.encode()).hexdigest(),
            },
        )
        assert reg.status_code == 200
        # Explicit repo route beats forge catch-all (acme/widgets under github joins team-a, not github or widgets).
        resp = client.post(
            "/v1/instance/work",
            headers={"Authorization": f"Bearer {token}"},
            json={"repositories": {"github": ["acme/widgets"]}},
        )
        assert resp.status_code == 200
        assert [item["slug"] for item in resp.json()["rooms"]] == ["homelab", "team-a"]

        # Forge catch-all applies when no explicit repo route matches.
        resp = client.post(
            "/v1/instance/work",
            headers={"Authorization": f"Bearer {token}"},
            json={"repositories": {"github": ["acme/app"]}},
        )
        assert resp.status_code == 200
        assert [item["slug"] for item in resp.json()["rooms"]] == ["homelab", "github", "team-a"]

        # Explicit repo route matches regardless of forge (gitlab), and unrouted repos fall back to repository_slug.
        resp = client.post(
            "/v1/instance/work",
            headers={"Authorization": f"Bearer {token}"},
            json={"repositories": {"gitlab": ["acme/docs", "acme/other"]}},
        )
        assert resp.status_code == 200
        assert [item["slug"] for item in resp.json()["rooms"]] == ["homelab", "github", "other", "team-a"]


def test_resolve_work_rooms_pure() -> None:
    from agent_chat.models import RoomRoute, resolve_work_rooms

    routes = {
        "team-a": RoomRoute(repositories=["Acme/App", "acme/web"]),
        "github": RoomRoute(forges=["github"]),
    }
    assert resolve_work_rooms({"github": ["acme/app"]}, routes) == {"team-a"}
    assert resolve_work_rooms({"github": ["acme/other"]}, routes) == {"github"}
    assert resolve_work_rooms({"gitlab": ["group/sub/widgets"]}, routes) == {"widgets"}
    assert resolve_work_rooms({"gitlab": ["acme/web"]}, routes) == {"team-a"}
    assert resolve_work_rooms({"forgejo": ["acme/tools"]}, {}) == {"tools"}


def _nested_work_payload(suffix_len: int, first_github_extra: int = 0) -> dict[str, list[str]]:
    prefix = f"{'a' * 40}/{'b' * 40}"
    github = [f"{prefix}/repo-{i:02d}-{'c' * (suffix_len + (first_github_extra if i == 0 else 0))}" for i in range(16)]
    gitlab = [f"{prefix}/repo-{i:02d}-{'c' * suffix_len}" for i in range(16)]
    return {"github": github, "gitlab": gitlab}


def test_work_declaration_size_limit_uses_jsonb_text_length() -> None:
    oversized = _nested_work_payload(34)
    assert len(json.dumps(oversized, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) == 4087
    assert len(json.dumps(oversized, ensure_ascii=True, separators=(", ", ": ")).encode("utf-8")) == 4120
    with pytest.raises(ValidationError, match="larger than 4 KiB"):
        WorkDeclaration(repositories=oversized)

    at_limit = _nested_work_payload(33, first_github_extra=8)
    assert len(json.dumps(at_limit, ensure_ascii=True, separators=(", ", ": ")).encode("utf-8")) == 4096
    assert WorkDeclaration(repositories=at_limit).repositories["github"][0].endswith("c" * 41)

    one_over = _nested_work_payload(33, first_github_extra=9)
    assert len(json.dumps(one_over, ensure_ascii=True, separators=(", ", ": ")).encode("utf-8")) == 4097
    with pytest.raises(ValidationError, match="larger than 4 KiB"):
        WorkDeclaration(repositories=one_over)


def test_work_declaration_size_limit_matches_database_jsonb_bound(
    http_api: Any, db: Any, credentials: Any
) -> None:
    token = _instance(http_api, credentials, "worker-size-bound")
    at_limit = _nested_work_payload(33, first_github_extra=8)
    status, body = _declare(http_api, token, at_limit)
    assert status == 200
    stored = db.execute(
        "SELECT octet_length(repositories::text) AS n FROM agent_chat.instances WHERE id = %s",
        (body["instance_id"],),
    ).fetchone()["n"]
    assert stored == 4096

    for payload in (_nested_work_payload(33, first_github_extra=9), _nested_work_payload(34)):
        status, err = _declare(http_api, token, payload)
        assert (status, err["error"]["code"]) == (422, "INVALID_REQUEST")


def test_declare_work_translates_residual_check_violation(db: Any, actors: Any) -> None:
    _room, first, _second, _operator = actors
    payload = _nested_work_payload(34)
    oversized = WorkDeclaration.model_construct(
        repositories={"github": tuple(payload["github"]), "gitlab": tuple(payload["gitlab"])}
    )
    with pytest.raises(ChatError) as exc:
        sessions.declare_work(db, first, oversized)
    assert exc.value.code == "INVALID_REQUEST"
