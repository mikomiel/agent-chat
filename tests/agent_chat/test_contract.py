"""One table for the standard-library rules of the instance worker and the pydantic models of the server."""

from typing import Any
from uuid import UUID

import pytest

from agent_chat import contract, models

ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
OTHER = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
BEAT = {"native_state": "idle", "stopped": False, "plan_mode": False}


def ids(count: int) -> list[str]:
    return [str(UUID(int=number)) for number in range(count)]


# For each value: the rule, the model, and what each accepted value looks like on the wire.
PAIRS: dict[str, tuple[Any, Any]] = {
    "heartbeat": (
        contract.check_heartbeat,
        lambda value: models.Heartbeat.model_validate(value).model_dump(mode="json", exclude_unset=True),
    ),
    "result": (
        lambda value: vars(contract.DeliveryResult(**value)),
        lambda value: models.DeliveryResult.model_validate(value).model_dump(mode="json"),
    ),
    "claim": (
        lambda value: contract.DeliveryClaim(messages=value).messages,
        lambda value: models.DeliveryClaim.model_validate({"messages": value}).messages,
    ),
    "receipts": (
        lambda value: contract.ReceiptDelivery(receipts=value).receipts,
        lambda value: models.ReceiptDelivery.model_validate({"receipts": value}).receipts,
    ),
    "native_session_id": (
        contract.check_native_session_id,
        lambda value: models.Registration(
            native_session_id=value, boot_id=UUID(ID), instance_token_hash="0" * 64
        ).native_session_id,
    ),
}
VALID = {
    "heartbeat": [
        BEAT, BEAT | {"native_state": "busy", "stopped": True}, BEAT | {"native_state": "unknown", "plan_mode": True},
        BEAT | {"wake_ready": True}, BEAT | {"wake_ready": False}, BEAT | {"wake_ready": None},
        BEAT | {"title": None}, BEAT | {"title": "Repair queue", "model": "model-a"}, BEAT | {"title": "é" * 128},
        BEAT | {"title": "\U0001f600" * 128}, BEAT | {"model": None},
    ],
    "result": [
        {"outcome": "handed"},
        *({"outcome": outcome, "reason": reason} for outcome in contract.DELIVERY_REASONS
          for reason in contract.DELIVERY_REASONS[outcome]),
    ],
    "claim": [[ID], [OTHER, ID, ID], [ID.upper()], [ID.replace("-", "")], ids(16)],
    "receipts": [[ID], [OTHER, ID, ID], ids(50)],
    "native_session_id": ["a", "session 1", "é" * 256, "\x80"],
}
INVALID = {
    "heartbeat": [
        None, [], "idle", {}, {"native_state": "idle", "stopped": False}, BEAT | {"unexpected": True},
        BEAT | {"native_state": "offline"}, BEAT | {"native_state": None}, BEAT | {"native_state": ["idle"]},
        BEAT | {"stopped": 0}, BEAT | {"stopped": "false"}, BEAT | {"stopped": None}, BEAT | {"plan_mode": 1},
        BEAT | {"wake_ready": 0}, BEAT | {"wake_ready": 1}, BEAT | {"wake_ready": "true"}, BEAT | {"wake_ready": []},
        *(BEAT | {name: value} for name in ("title", "model") for value in (
            "", " ", " a", "a\n", "a\tb", "\x00", "\x7f", "\x85", "x" * 129, "\ud800",
            "a\u202eb", "a\u200eb", "a\u2028b", 5, True, ["a"],
        )),
    ],
    "result": [
        None, [], "handed", {}, {"reason": None}, {"outcome": "handed", "reason": None, "unexpected": True},
        {"outcome": "handed", "reason": "busy"}, {"outcome": "failed"}, {"outcome": "deferred", "reason": "other"},
        {"outcome": "other"}, {"outcome": None}, {"outcome": ["handed"]}, {"outcome": "deferred", "reason": ["busy"]},
    ],
    "claim": [
        None, [], ID, {ID: 1}, ids(17), [ID] * 17, [None], [5], [[ID]], ["x"], [ID, "x"], [ID[:-1]], [f" {ID}"],
        [f"{ID}\n"], [ID.replace("-", "", 1)], ["+" + ID.replace("-", "")[1:]],
    ],
    "receipts": [None, [], ID, ids(51), ["x"], [None]],
    "native_session_id": [None, 5, True, "", "a\n", "a\x00", "\x7f", "x" * 257, "\ud800", "a\u2066b"],
}


@pytest.mark.parametrize(("name", "value"), [(name, value) for name, values in VALID.items() for value in values])
def test_the_rule_and_the_model_accept_a_value_and_send_the_same(name: str, value: Any) -> None:
    rule, model = PAIRS[name]
    assert rule(value) == model(value)


@pytest.mark.parametrize(("name", "value"), [(name, value) for name, values in INVALID.items() for value in values])
def test_the_rule_and_the_model_refuse_a_value(name: str, value: Any) -> None:
    for check in PAIRS[name]:
        with pytest.raises((ValueError, TypeError)):  # the worker answers INVALID_REQUEST for both
            check(value)
