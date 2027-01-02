"""Explicit adapter lifecycle calls, not a scheduler, launcher or native sender.

The native adapter owns eligibility, a fresh boot UUID, context fencing and the
outer process/request deadline. These synchronous calls perform no retry,
credential discovery, automatic join or model work.

A claim, a settlement and a receipt mark take the value of `contract` or the
model of the same name in `models`; only its attributes are read.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from .client import Address, Client, resolve_origin
from .contract import (
    HARNESS_PATTERN,
    RECEIPT_FEED_LIMIT,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    ReceiptDelivery,
    check_heartbeat,
)
from .instance_file import InstanceSecret, prepare_instance
from .private_files import touch
from .protocol import CONNECTION_KEY_DIGEST_HEADER, JOIN_NAMES_HEADER, cursor, token_digest

#: The names the service adds to the registration answer for a client that asks: all of them, or none.
_JOIN_NAMES = ("room_slug", "room_label", "session_label", "session_title")


@dataclass(frozen=True)
class JoinedInstance:
    binding: InstanceSecret = field(repr=False)
    session_id: UUID
    instance_id: UUID
    room_id: UUID
    host: str
    harness: str
    # The server's addresses when the join resolved them (`resolve_by`), else empty. A binding with addresses
    # connects only to them for its whole lifetime and never resolves the host again; only a new join does.
    addresses: tuple[Address, ...] = field(default=(), repr=False)
    # `_JOIN_NAMES` as the service sent them, else empty: an older service sends none. Not part of equality or hash.
    names: dict[str, str | None] = field(default_factory=dict, compare=False)


def _client(instance: JoinedInstance, deadline: float | None, submit_seconds: float = 0.0) -> Client:
    """A binding's client: fixed to its join-time addresses, or resolving per request when it has none."""
    origin, token = instance.binding.server_origin, instance.binding.token
    addresses = getattr(instance, "addresses", ())  # a stand-in instance without the field has none
    if addresses:
        return Client(origin, token, deadline=deadline, submit_seconds=submit_seconds, addresses=addresses)
    return Client(origin, token, deadline=deadline, submit_seconds=submit_seconds)


def _uuid(value: Any) -> UUID:
    if not isinstance(value, str):
        raise ValueError("invalid binding ID")
    result = UUID(value)
    if str(result) != value:
        raise ValueError("noncanonical binding ID")
    return result


def _not_refused(result: Any) -> None:
    # Only the native worker writes `refused`, for an outage it tolerates. The server never sends it, so one in a
    # server reply is a protocol violation and must not pass through as that tolerated outage.
    if isinstance(result, dict) and "refused" in result:
        raise ValueError("refused in a server reply")


def _mark_live(directory: Path, boot_id: UUID) -> None:
    """Refresh the record's mtime before the lookup, so the whole sweep age limit is ahead of it.

    `prepare_instance` alone decides whether a record is safe to use, and has just created or refreshed it, so
    nothing depends on this second refresh. Best effort like `touch_instance`, except that a timeout, the caller's
    alarm included, ends the join: the lookup that follows must not start, and the registration must not be sent,
    once the deadline has passed.
    """
    try:
        touch(directory / f"{boot_id}.json")
    except TimeoutError:
        raise
    except OSError:
        pass


def join_instance(
    directory: Path,
    native_session_id: str,
    boot_id: UUID,
    *,
    server_origin: str,
    host_token: str,
    harness: str,
    enabled: bool = False,
    connection_key_hash: str | None = None,
    deadline: float | None = None,
    resolve_by: float | None = None,
    repositories: Mapping[str, Sequence[str]] | None = None,
) -> JoinedInstance:
    """Persist the instance secret before sending its digest with host authority.

    On uncertainty the owner may explicitly repeat this exact boot/origin/ID.
    It must not rotate the secret or turn a retry into a replacement process.
    A malformed response remains uncertain even if registration committed.
    `STALE_INSTANCE` ends the repeats: the boot is over, or its record is one that a sibling's sweep may be removing.
    The owner mints a new boot.

    `connection_key_hash` is the digest of the harness process's connection key, never the key. It goes to the server
    only, not into the record, so a retry of the same boot must pass the same one: the server refuses another.

    With `resolve_by`, a monotonic time, the server host is resolved once before that time, after the record's own
    checks. The registration and every later request of the binding connect only to those addresses.

    `repositories` is the optional forge-to-repositories map sent in the registration, only when non-empty. A server of
    an earlier release refuses it with 422 (`INVALID_REQUEST`), so the registration is retried once without it.

    `TRANSPORT_UNAVAILABLE` here means nothing was sent: the lookup failed or no address accepted a connection. The
    record stays, as on every other failure, and this call never removes it. A retry of the same boot may already
    use it, so a removal here could take it from a live registration. The retry reuses it, or the stale sweep of the
    next start removes it.
    """
    if enabled is not True:
        raise ChatError("INTEGRATION_DISABLED")
    if re.fullmatch(HARNESS_PATTERN, harness) is None:
        raise ChatError("INVALID_REQUEST")
    if connection_key_hash is not None and re.fullmatch(r"[0-9a-f]{64}", connection_key_hash) is None:
        raise ChatError("INVALID_REQUEST")
    registration_client = Client(server_origin, host_token, deadline=deadline)
    secret = prepare_instance(directory, native_session_id, boot_id, server_origin=server_origin)
    addresses: tuple[Address, ...] = ()
    if resolve_by is not None:
        _mark_live(directory, boot_id)
        addresses = resolve_origin(server_origin, deadline=resolve_by)
        registration_client = Client(server_origin, host_token, deadline=deadline, addresses=addresses)
    payload: dict[str, Any] = {
        "native_session_id": secret.native_session_id,
        "boot_id": str(secret.boot_id),
        "instance_token_hash": token_digest(secret.token),
    }
    asked = {forge: list(names) for forge, names in repositories.items()} if repositories else None
    if asked:
        payload["repositories"] = asked
    headers = {JOIN_NAMES_HEADER: "1"} | (
        {} if connection_key_hash is None else {CONNECTION_KEY_DIGEST_HEADER: connection_key_hash}
    )
    try:
        result = registration_client.request("POST", "/v1/sessions", payload, headers=headers)
    except ChatError as error:
        if asked is None or error.code != "INVALID_REQUEST":
            raise
        plain = {key: value for key, value in payload.items() if key != "repositories"}
        result = registration_client.request("POST", "/v1/sessions", plain, headers=headers)
    try:
        base = {"session_id", "instance_id", "room_id", "host", "harness"}
        if (
            not isinstance(result, dict)
            or set(result) not in (base, base.union(_JOIN_NAMES))
            or result["harness"] != harness
            or not isinstance(result["host"], str)
            or _PRINCIPAL_FIELD.fullmatch(result["host"]) is None
        ):
            raise ValueError("invalid registration response")
        names = {key: result[key] for key in _JOIN_NAMES if key in result}
        # Characters are not restricted: whoever displays a name must escape it.
        if names and not (
            isinstance(names["room_slug"], str)
            and _PRINCIPAL_FIELD.fullmatch(names["room_slug"])  # the room slug has the same grammar
            and all(isinstance(names[key], str) and names[key] for key in ("room_label", "session_label"))
            and isinstance(names["session_title"], str | None)
        ):
            raise ValueError("invalid registration names")
        return JoinedInstance(
            secret,
            _uuid(result["session_id"]),
            _uuid(result["instance_id"]),
            _uuid(result["room_id"]),
            result["host"],
            result["harness"],
            addresses,
            names,
        )
    except (ValueError, TypeError, KeyError):
        raise ChatError("REQUEST_UNCERTAIN") from None


def _request(
    instance: JoinedInstance, method: str, path: str, payload=None, *,
    invalid: str | None = None, deadline: float | None = None,
) -> dict[str, Any]:
    # Each lifecycle operation has its own bounded response budget. Never retain
    # the host credential here or reopen/discover a different binding file.
    client = _client(instance, deadline)
    result = client.request(method, path, payload, invalid=invalid)
    try:
        if not isinstance(result, dict) or _uuid(result.get("instance_id")) != instance.instance_id:
            raise ValueError("different binding in response")
        _not_refused(result)
        if method == "GET":
            if _uuid(result.get("session_id")) != instance.session_id:
                raise ValueError("different logical session in response")
    except (ValueError, TypeError):
        # A caller can tolerate a short outage on heartbeat, pending and status, so those three name a
        # foreign or malformed binding `invalid`: a protocol violation is never an outage.
        raise ChatError(invalid or ("REQUEST_UNCERTAIN" if method == "POST" else "TRANSPORT_UNAVAILABLE")) from None
    return result


def heartbeat(instance: JoinedInstance, state: Any, *, deadline: float | None = None) -> dict[str, Any]:
    """Only publish the owner's explicit observation; never clear stop implicitly.

    `state` is the JSON object of a heartbeat or a `models.Heartbeat`.
    """
    try:
        sent = check_heartbeat(state if isinstance(state, dict) else state.model_dump(exclude_unset=True))
    except (AttributeError, TypeError, ValueError):
        raise ChatError("INVALID_REQUEST") from None
    result = _request(
        instance,
        "POST",
        "/v1/instance/heartbeat",
        sent,
        invalid="INVALID_RESPONSE",
        deadline=deadline,
    )
    # A harness treats a clean return as the confirmation that the lease renewed and the sent state is stored.
    # The server returns the stored row, so a reply without a timestamp, or one that stored other values, is not that.
    heartbeat_at = result.get("heartbeat_at")
    if (
        not isinstance(heartbeat_at, str)
        or not heartbeat_at
        or result.get("native_state") != sent["native_state"]
        or result.get("stopped") is not sent["stopped"]
        or result.get("plan_mode") is not sent["plan_mode"]
        or (
            "wake_ready" in sent
            and ("wake_ready" not in result or result.get("wake_ready") is not sent["wake_ready"])
        )
    ):
        raise ChatError("INVALID_RESPONSE")
    return result


def status(instance: JoinedInstance, *, deadline: float | None = None) -> dict[str, Any]:
    """Observe this binding without renewing its lease or acknowledging messages."""
    return _request(instance, "GET", "/v1/instance/status", invalid="INVALID_RESPONSE", deadline=deadline)


def end(instance: JoinedInstance, *, deadline: float | None = None) -> dict[str, Any]:
    """Explicitly end this exact binding, including a safe same-binding retry."""
    return _request(instance, "POST", "/v1/instance/end", {}, deadline=deadline)


def pending(instance: JoinedInstance, sizing: bool = False, *, deadline: float | None = None) -> dict[str, Any]:
    """Candidate IDs; `sizing` adds the server's body sizes and retry marker, but only when it sent them."""
    result = _request(
        instance, "GET", "/v1/instance/deliveries/pending", invalid="INVALID_RESPONSE", deadline=deadline
    )
    try:
        ids = result["messages"]
        if not isinstance(ids, list) or len(ids) > 16 or len({_uuid(value) for value in ids}) != len(ids):
            raise ValueError("invalid candidates")
        if not sizing or not ids or ("sizes" not in result and "retry" not in result):
            return {"messages": ids}
        sizes, retry = result["sizes"], result["retry"]
        if (
            type(retry) is not bool
            or not isinstance(sizes, dict)
            or set(sizes) != set(ids)
            or any(type(size) is not int or size < 0 for size in sizes.values())
        ):
            raise ValueError("invalid sizing")
    except (ValueError, TypeError, KeyError):
        raise ChatError("INVALID_RESPONSE") from None
    return {"messages": ids, "sizes": sizes, "retry": retry}


#: The most UTF-8 bytes of one body that may cross IPC: the notice's own per-body bound.
NOTICE_BODY_BYTES = 4096
#: The worker frame is at most 128 KiB of ASCII-escaped JSON (maxFrame in internal/worker). A character escapes to
#: up to six bytes, so a claimed batch of bodies could overflow it; the bodies share this part of the frame.
IPC_BODY_WIRE_BYTES = 96 * 1024

#: A sender role that a notice header can show: the grammar of `_ROLE` in `notice`.
_ROLE_FIELD = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _bounded_body(body: str, wire_bytes: int) -> tuple[str, bool]:
    """Cut at a code point so the body fits both bounds: `(text, whether it was cut)`."""
    used = wire = 0
    for index, char in enumerate(body):
        used += len(char.encode("utf-8"))
        wire += len(json.dumps(char, ensure_ascii=True)) - 2
        if used > NOTICE_BODY_BYTES or wire > wire_bytes:
            return body[:index], True
    return body, False


def _utc(moment: datetime) -> str:
    """A server time as UTC text with a plain `+00:00` offset: the Node renderer reads no offset with seconds."""
    return moment.astimezone(UTC).isoformat()


def _body_fields(row: dict[str, Any], wire_bytes: int) -> dict[str, Any]:
    """The named extra fields of one claimed message that bodies mode passes on."""
    body, sender = row["body"], row["sender"]
    if not isinstance(body, str) or not body or not isinstance(sender, dict):
        raise ValueError("invalid content")
    session = sender["session_id"]  # an operator or browser publication has no sending session
    created = datetime.fromisoformat(row["created_at"])
    if created.utcoffset() is None:
        raise ValueError("invalid creation time")
    text, cut = _bounded_body(body, wire_bytes)
    return {
        "body": text,
        "body_truncated": cut,
        "sender_session_id": None if session is None else str(_uuid(session)),
        "sender_principal_id": str(_uuid(sender["principal_id"])),
        "created_at": _utc(created),
        "thread_id": str(_uuid(row["thread_id"])),
    }


def claim(
    instance: JoinedInstance, key: UUID, request: DeliveryClaim, bodies: bool = False, *,
    deadline: float | None = None, submit_seconds: float = 0.0,
) -> dict[str, Any]:
    """Validate a grant and return metadata only; bodies stay in explicit history unless `bodies` asks."""
    result = _client(instance, deadline, submit_seconds).request(
        "POST",
        "/v1/instance/deliveries/claim",
        {"messages": [str(message) for message in request.messages]},
        str(key),
    )
    try:
        _not_refused(result)
        attempt = result["attempt"]
        if _uuid(attempt["instance_id"]) != instance.instance_id or type(result["dispatch"]) is not bool:
            raise ValueError("invalid grant identity")
        attempt_id = _uuid(attempt["id"])
        admitted, expires = (datetime.fromisoformat(attempt[field]) for field in ("admitted_at", "expires_at"))
        admitted_offset, expires_offset = admitted.utcoffset(), expires.utcoffset()
        if admitted_offset is None or expires_offset is None:
            raise ValueError("invalid grant clock")
        reservation_ms = (
            (expires.replace(tzinfo=None) - admitted.replace(tzinfo=None))
            - (expires_offset - admitted_offset)
        ).total_seconds() * 1000
        if not 0 < reservation_ms <= 30_000:
            raise ValueError("invalid grant lifetime")
        messages = result["messages"]
        if not isinstance(messages, list) or len(messages) > 16:
            raise ValueError("invalid batch")
        if result["dispatch"]:
            if (
                attempt["outcome"] is not None
                or {_uuid(row["id"]) for row in messages} != set(request.messages)
                or len(messages) != len(request.messages)
            ):
                raise ValueError("invalid dispatch")
        elif messages:
            raise ValueError("replayed content")
        metadata = []
        for row in messages:
            if row["kind"] not in ("question", "consultation", "reply"):
                raise ValueError("ineligible kind")
            # Whitelist, not a shallow copy: no body or upstream extras cross IPC unless a field is named.
            item = {
                "id": str(_uuid(row["id"])),
                "room_id": str(_uuid(row["room_id"])),
                "history_after": str(cursor(row["history_after"])),
                "kind": row["kind"],
            }
            if bodies:
                item.update(_body_fields(row, IPC_BODY_WIRE_BYTES // len(messages)))
                role = row["sender"].get("role")  # absent without a stored role, and from an older server
                if isinstance(role, str) and _ROLE_FIELD.fullmatch(role):
                    item["sender_role"] = role
            metadata.append(item)
        grant = {
            "dispatch": result["dispatch"],
            "attempt_id": str(attempt_id),
            "reservation_ms": reservation_ms,
            "messages": metadata,
        }
        if bodies:
            grant["admitted_at"] = _utc(admitted)
        return grant
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, ChatError):
        raise ChatError("REQUEST_UNCERTAIN") from None


#: A server-controlled principal field (harness or host): the administration owner's host grammar.
_PRINCIPAL_FIELD = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _receipt(row: dict[str, Any]) -> dict[str, str]:
    """Whitelist one sender receipt: IDs, state, the recipient's harness and host, creation time. No free text."""
    created = datetime.fromisoformat(row["created_at"])
    if (
        row["state"] not in ("handed", "acked")
        or created.utcoffset() is None
        or not all(
            isinstance(row[key], str) and _PRINCIPAL_FIELD.fullmatch(row[key])
            for key in ("recipient_harness", "recipient_host")
        )
    ):
        raise ValueError("invalid receipt")
    return {
        "id": str(_uuid(row["id"])),
        "message_id": str(_uuid(row["message_id"])),
        "state": row["state"],
        "recipient_session_id": str(_uuid(row["recipient_session_id"])),
        "recipient_harness": row["recipient_harness"],
        "recipient_host": row["recipient_host"],
        "created_at": created.isoformat(),
    }


def receipts(instance: JoinedInstance, *, deadline: float | None = None) -> dict[str, Any]:
    """The session's own undelivered sender receipts, oldest first, and its `muted` flag.

    Reading marks nothing delivered. It reads `GET /v1/instance/receipts/feed`, which carries the flag, so no `status`
    request is needed for it. The flag is required and must be a boolean, else the answer is INVALID_RESPONSE. A server
    of an earlier release has no such route and answers NOT_FOUND at once, before it reads the database or takes the
    event clock. There is no fallback.
    """
    result = _request(
        instance, "GET", "/v1/instance/receipts/feed", invalid="INVALID_RESPONSE", deadline=deadline
    )
    try:
        rows = result["receipts"]
        if not isinstance(rows, list) or len(rows) > RECEIPT_FEED_LIMIT:
            raise ValueError("invalid receipts")
        items = [_receipt(row) for row in rows]
        if len({item["id"] for item in items}) != len(items):
            raise ValueError("duplicate receipt")
        muted = result["muted"]
        if type(muted) is not bool:
            raise ValueError("invalid muted flag")
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ChatError("INVALID_RESPONSE") from None
    return {"receipts": items, "muted": muted}


def receipts_delivered(
    instance: JoinedInstance, request: ReceiptDelivery, *, deadline: float | None = None
) -> dict[str, Any]:
    """Mark receipts the adapter output as delivered; only the session's own are marked, and a repeat is safe.

    It posts to `POST /v1/instance/receipts/feed/delivered`, the mark that goes with the feed. A server of an earlier
    release has no such route and answers NOT_FOUND at once, before it reads the database or takes the event clock, so
    a mark kept until after a rollback of the server takes no clock either. There is no fallback to the released route.
    """
    try:
        asked = [str(value) for value in ReceiptDelivery(receipts=request.receipts).receipts]
    except (AttributeError, ValueError):
        raise ChatError("INVALID_REQUEST") from None
    result = _request(
        instance, "POST", "/v1/instance/receipts/feed/delivered", {"receipts": asked}, deadline=deadline
    )
    try:
        delivered = result["delivered"]
        if not isinstance(delivered, list):
            raise ValueError("invalid delivered list")
        ids = [str(_uuid(value)) for value in delivered]
        if len(set(ids)) != len(ids) or not set(ids) <= set(asked):
            raise ValueError("delivered receipts were not requested")
    except (ValueError, TypeError, KeyError):
        raise ChatError("REQUEST_UNCERTAIN") from None
    return {"delivered": ids}


def settle(
    instance: JoinedInstance, attempt: UUID, request: DeliveryResult, *, deadline: float | None = None
) -> dict[str, Any]:
    result = _client(instance, deadline).request(
        "POST",
        f"/v1/instance/deliveries/{attempt}/result",
        {"outcome": request.outcome, "reason": request.reason},
    )
    try:
        _not_refused(result)
        if (
            _uuid(result["instance_id"]) != instance.instance_id
            or _uuid(result["id"]) != attempt
            or (result["outcome"], result["reason"]) != (request.outcome, request.reason)
        ):
            raise ValueError("invalid settlement")
    except (ValueError, TypeError, KeyError):
        raise ChatError("REQUEST_UNCERTAIN") from None
    return {"attempt_id": str(attempt), "outcome": request.outcome, "reason": request.reason}
