"""Room and session names in the registration answer, only for a client that asks (issue #534)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from tests.agent_chat.test_connection_key import join

# The wire name is a literal on purpose: a rename breaks every released client.
JOIN_NAMES_HEADER = "Agent-Chat-Join-Names"
PLAIN_KEYS = {"session_id", "instance_id", "room_id", "host", "harness"}


def named_join(http_api: Any, agent: str, payload: dict[str, Any], value: str = "1") -> tuple[int, Any]:
    return http_api("POST", "/v1/sessions", payload, agent, {JOIN_NAMES_HEADER: value})


def names(answer: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in answer.items() if key not in PLAIN_KEYS}


def expected(title: str | None) -> dict[str, Any]:
    return {
        "room_slug": "homelab",
        "room_label": "Homelab",
        "session_label": "pi@synthetic-host/native-one",
        "session_title": title,
    }


def test_a_join_without_the_header_answers_exactly_the_five_keys(http_api, credentials):
    status, answer, _, _ = join(http_api, credentials.agent, "native-one")
    assert status == 200
    assert set(answer) == PLAIN_KEYS


def test_a_join_with_the_header_adds_the_names(http_api, credentials):
    _, plain, _, payload = join(http_api, credentials.agent, "native-one")
    status, answer = named_join(http_api, credentials.agent, payload)
    assert status == 200
    # A repeat of the same live boot keeps the binding and adds only the names.
    assert names(answer) == expected(None)
    assert {key: answer[key] for key in PLAIN_KEYS} == plain


def test_a_first_registration_with_the_header_adds_the_names(http_api, credentials):
    payload = {"native_session_id": "native-one", "boot_id": str(uuid4()), "instance_token_hash": "a" * 64}
    status, answer = named_join(http_api, credentials.agent, payload)
    assert status == 200
    assert set(answer) == PLAIN_KEYS | set(expected(None))
    assert names(answer) == expected(None)


def test_a_new_boot_of_the_same_native_session_returns_the_declared_title(http_api, credentials):
    _, first, token, _ = join(http_api, credentials.agent, "native-one")
    assert http_api("POST", "/v1/instance/title", {"title": "Repair queue"}, token)[0] == 200
    assert http_api("POST", "/v1/instance/end", {}, token)[0] == 200
    _, _, _, payload = join(http_api, credentials.agent, "native-one")
    status, answer = named_join(http_api, credentials.agent, payload)
    assert status == 200
    assert answer["session_id"] == first["session_id"]
    assert names(answer) == expected("Repair queue")


def test_another_header_value_is_refused(http_api, credentials):
    _, _, _, payload = join(http_api, credentials.agent, "native-one")
    status, answer = named_join(http_api, credentials.agent, payload, "0")
    assert (status, answer["error"]["code"]) == (422, "INVALID_REQUEST")
