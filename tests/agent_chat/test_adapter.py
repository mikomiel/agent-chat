import os
import secrets
import time
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agent_chat import instance_client, instance_file
from agent_chat.adapter import ADAPTER_REQUEST_SECONDS, Adapter, AdapterConfig
from agent_chat.auth import authenticate
from agent_chat.instance_client import JoinedInstance
from agent_chat.instance_file import InstanceSecret, prepare_instance
from agent_chat.models import (
    MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    Heartbeat,
    Registration,
)
from agent_chat.sessions import register


class FixedRandom:
    def uniform(self, low: float, _high: float) -> float:
        return low


class FakeOperations:
    def __init__(self, directory: Path):
        self.directory = directory
        self.joins = 0
        self.join_keys: list[tuple[UUID, str | None]] = []
        self.heartbeats: list[Heartbeat] = []
        self.pending_calls = 0
        self.claims: list[tuple[DeliveryClaim, bool]] = []
        self.settles: list[DeliveryResult] = []
        self.ends = 0
        self.deadlines: list[float | None] = []
        self.deadline_pairs: list[tuple[float | None, float]] = []
        self.on_call = None
        self.join_errors: list[str] = []
        self.claim_errors: list[str] = []
        self.heartbeat_errors: list[str] = []
        self.pending_errors: list[str] = []
        self.settle_errors: list[str] = []
        self.pending_result: dict[str, object] = {"messages": []}
        self.grant: dict[str, object] | None = None
        self.last_joined: JoinedInstance | None = None

    def _record(self, deadline: float | None) -> None:
        self.deadlines.append(deadline)
        self.deadline_pairs.append((deadline, time.monotonic()))

    def join_instance(self, directory: Path, native_session_id: str, boot_id: UUID, *,
                      server_origin: str, host_token: str, harness: str, enabled: bool,
                      connection_key_hash: str | None = None, deadline: float | None = None) -> JoinedInstance:
        self._record(deadline)
        assert directory == self.directory
        assert server_origin == "https://chat.test"
        assert host_token == "host-token"
        assert enabled is True
        self.joins += 1
        self.join_keys.append((boot_id, connection_key_hash))
        secret = prepare_instance(directory, native_session_id, boot_id, server_origin=server_origin)
        if self.join_errors:
            raise ChatError(self.join_errors.pop(0))
        joined = JoinedInstance(secret, uuid4(), uuid4(), uuid4(), "host", harness)
        self.last_joined = joined
        return joined

    def heartbeat(self, instance: JoinedInstance, state: Heartbeat, *,
                  deadline: float | None = None) -> dict[str, object]:
        self._record(deadline)
        if self.on_call is not None:
            self.on_call("heartbeat")
        assert instance is self.last_joined
        if self.heartbeat_errors:
            raise ChatError(self.heartbeat_errors.pop(0))
        self.heartbeats.append(state)
        return {"session_id": str(instance.session_id), "instance_id": str(instance.instance_id)}

    def pending(self, instance: JoinedInstance, sizing: bool = False, *,
                deadline: float | None = None) -> dict[str, object]:
        self._record(deadline)
        if self.on_call is not None:
            self.on_call("pending")
        assert instance is self.last_joined
        assert sizing is True
        self.pending_calls += 1
        if self.pending_errors:
            raise ChatError(self.pending_errors.pop(0))
        return self.pending_result

    def claim(self, instance: JoinedInstance, key: UUID, request: DeliveryClaim,
              bodies: bool = False, *, deadline: float | None = None) -> dict[str, object]:
        self._record(deadline)
        if self.on_call is not None:
            self.on_call("claim")
        assert instance is self.last_joined
        self.claims.append((request, bodies))
        if self.claim_errors:
            raise ChatError(self.claim_errors.pop(0))
        assert self.grant is not None
        return self.grant

    def settle(self, instance: JoinedInstance, attempt: UUID, request: DeliveryResult, *,
               deadline: float | None = None) -> dict[str, object]:
        self._record(deadline)
        assert instance is self.last_joined
        if self.settle_errors:
            raise ChatError(self.settle_errors.pop(0))
        self.settles.append(request)
        return {"id": str(attempt), "instance_id": str(instance.instance_id),
                "outcome": request.outcome, "reason": request.reason}

    def end(self, instance: JoinedInstance, *, deadline: float | None = None) -> dict[str, object]:
        self._record(deadline)
        self.ends += 1
        return {"instance_id": str(instance.instance_id)}


class FakeDelivery:
    def __init__(self) -> None:
        self.contexts: list[str | None] = []
        self.delivered: list[tuple[tuple[dict[str, object], ...], float]] = []
        self.native_state = "idle"
        self.reason: str | None = None
        self.outcome = "handed"

    def heartbeat_state(self) -> Heartbeat:
        return Heartbeat(native_state="idle", stopped=False, plan_mode=False)

    def state(self) -> str | None:
        return self.reason

    def deliver(self, messages, deadline: float) -> tuple[str, str | None]:
        self.delivered.append((tuple(messages), deadline))
        return self.outcome, None

    def context(self, text: str | None) -> None:
        self.contexts.append(text)


def make_adapter(tmp_path: Path, *, enabled: bool = True, clock=None):
    operations = FakeOperations(tmp_path)
    delivery = FakeDelivery()
    config = AdapterConfig(
        directory=tmp_path,
        server_origin="https://chat.test",
        host_token="host-token",
        python="/usr/bin/python3",
        harness="pi",
        enabled=enabled,
    )
    adapter = Adapter(config, delivery, operations=operations, clock=clock or (lambda: 0.0), rng=FixedRandom())
    return adapter, operations, delivery


def test_join_exposes_binding_and_poll_claims_and_settles(tmp_path):
    adapter, operations, delivery = make_adapter(tmp_path)
    message_id = uuid4()
    operations.pending_result = {"messages": [str(message_id)]}
    operations.grant = {
        "dispatch": True,
        "attempt_id": str(uuid4()),
        "reservation_ms": 5000,
        "messages": [{"id": str(message_id)}],
    }

    adapter.start("native-a")

    assert operations.joins == 1
    assert adapter.available
    binding = adapter.binding()
    assert binding is not None
    assert binding["native_session_id"] == "native-a"
    assert binding["harness"] == "pi"
    assert binding["instance_file"].endswith(f"{adapter.joined.binding.boot_id}.json")
    assert delivery.contexts[-1] is not None
    assert "supersedes every earlier SessionYard binding" in delivery.contexts[-1]

    assert adapter.tick(0.0) == 2.0
    assert operations.claims[0][0].messages == (message_id,)
    assert operations.claims[0][1] is True
    assert operations.settles == [DeliveryResult(outcome="handed", reason=None)]
    assert delivery.delivered[0][1] == 5.0


def test_heartbeat_runs_on_its_own_interval(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")

    adapter.tick(30.0)
    assert len(operations.heartbeats) == 1
    assert adapter.available


def test_the_poll_option_off_sends_heartbeats_and_no_delivery_request(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    assert adapter.config.delivery_poll is True
    adapter.config = replace(adapter.config, delivery_poll=False)
    operations.pending_result = {"messages": [str(uuid4())]}
    adapter.start("native-a")
    assert adapter.tick(0.0) == 30.0
    assert adapter.tick(30.0) == 60.0
    assert len(operations.heartbeats) == 1
    assert operations.pending_calls == 0 and not operations.claims and not operations.settles


def _pending_join(tmp_path, code="REQUEST_UNCERTAIN", *, clock=None):
    adapter, operations, delivery = make_adapter(tmp_path, clock=clock)
    operations.join_errors = [code]
    adapter.start("native-a")
    assert delivery.contexts[-1] is None
    (record,) = tmp_path.glob("*.json")
    return adapter, operations, record


@pytest.mark.parametrize("code", [
    "BINDING_CONFLICT", "INSTANCE_LIMIT", "REQUEST_UNCERTAIN", "CLI_INTERRUPTED", "TRANSPORT_UNAVAILABLE",
    "SERVICE_UNAVAILABLE",
])
def test_join_retries_the_pending_boot_after_backoff(tmp_path, code):
    adapter, operations, record = _pending_join(tmp_path, code)
    assert operations.joins == 1
    assert not adapter.available
    assert adapter.joined is None
    assert adapter.tick(2.4) == pytest.approx(2.5)

    assert adapter.tick(2.5) is not None
    assert operations.joins == 2
    assert adapter.available
    assert Path(adapter.binding()["instance_file"]) == record
    assert not operations.heartbeats
    adapter.tick(30.0)
    assert len(operations.heartbeats) == 1


def test_a_repeated_join_brings_the_connection_key_digest_again(tmp_path):
    adapter, operations, _ = make_adapter(tmp_path)
    digest = "a" * 64
    adapter.config = replace(adapter.config, connection_key_hash=digest)
    assert digest not in repr(adapter.config)
    operations.join_errors = ["REQUEST_UNCERTAIN"]
    adapter.start("native-a")
    adapter.tick(2.5)
    first, second = operations.join_keys
    assert first == second and first[1] == digest


@pytest.mark.parametrize("now", [None, 29.0])
def test_slow_join_replay_heartbeats_before_polling(tmp_path, monkeypatch, now):
    clock = [0.0]
    adapter, operations, _record = _pending_join(tmp_path, clock=lambda: clock[0])
    join = operations.join_instance
    calls = []
    operations.on_call = calls.append

    def slow_join(*args, **kwargs):
        clock[0] += 2.0
        return join(*args, **kwargs)

    monkeypatch.setattr(operations, "join_instance", slow_join)
    # An explicit tick supplies the start time. The injected clock only measures the two seconds spent joining.
    clock[0] = 29.0 if now is None else 0.0
    assert adapter.tick(now) == 33.0
    assert calls == ["heartbeat", "pending"]


def test_a_long_join_episode_keeps_the_pending_record_live_for_the_sweep(tmp_path):
    adapter, operations, record = _pending_join(tmp_path, "TRANSPORT_UNAVAILABLE")
    operations.join_errors = ["REQUEST_UNCERTAIN"]
    age = instance_file.SWEEP_STALE_SECONDS // 2 - 60
    old = time.time() - age
    os.utime(record, (old, old))

    retry = adapter.tick(age)
    assert retry == age + 5
    assert record.stat().st_mtime > time.time() - 60
    instance_file.sweep_stale(tmp_path, uuid4())
    assert record.exists()
    adapter.tick(retry)
    assert Path(adapter.binding()["instance_file"]) == record


def test_a_retry_drops_a_pending_record_that_a_paused_sweep_is_about_to_remove(tmp_path, monkeypatch):
    adapter, operations, record = _pending_join(tmp_path, "TRANSPORT_UNAVAILABLE")
    old = time.time() - instance_file.SWEEP_STALE_SECONDS - 60
    os.utime(record, (old, old))
    held = []
    with monkeypatch.context() as patch:  # the sweep read the old time and stops before its unlink
        patch.setattr(os, "unlink", lambda name, *, dir_fd: held.append(Path(name).name))
        instance_file.sweep_stale(tmp_path, uuid4())
    assert held == [record.name]

    retry = adapter.tick(2.5)
    record.unlink()  # the sweep goes on
    if adapter.joined is None:
        assert adapter.failed is None and retry == pytest.approx(7.5)
        adapter.tick(retry)
    assert adapter.available
    assert adapter.joined.binding.boot_id != UUID(record.stem)
    assert Path(adapter.binding()["instance_file"]).exists()


@pytest.mark.parametrize("reason", ["missing", "stale"])
def test_replacement_boot_starts_a_new_heartbeat_interval(tmp_path, reason):
    adapter, operations, record = _pending_join(tmp_path)
    if reason == "missing":
        record.unlink()
    else:
        operations.join_errors = ["STALE_INSTANCE"]
        assert adapter.tick(2.5) == pytest.approx(7.5)
        assert adapter.binding() is None
    adapter.tick(64.0)
    assert adapter.available
    assert adapter.joined.binding.boot_id != UUID(record.stem)
    assert not operations.heartbeats


def test_unsafe_pending_record_stops_the_retry(tmp_path, open_to_others):
    adapter, _operations, record = _pending_join(tmp_path)
    open_to_others(record)

    assert adapter.tick(2.5) is None
    assert adapter.failed == "BINDING_FILE_UNSAFE"
    assert adapter.binding() is None
    assert list(tmp_path.glob("*.json")) == [record]


def test_stop_during_a_pending_join_leaves_the_unconfirmed_record(tmp_path):
    adapter, operations, record = _pending_join(tmp_path)
    adapter.stop()
    assert adapter.tick(2.5) is None
    assert operations.joins == 1 and operations.ends == 0
    assert record.exists()


@pytest.mark.parametrize("delivery_enabled", [True])
@pytest.mark.parametrize("retry_at", [2.5, 64.0])
def test_retry_adopts_the_live_instance_after_a_lost_join_reply(tmp_path, process_api, credentials, db, retry_at):
    config = AdapterConfig(
        directory=tmp_path, server_origin=process_api.origin, host_token=credentials.agent,
        python="python3", harness="pi", enabled=True,
    )
    delivery = FakeDelivery()
    adapter = Adapter(config, delivery, clock=lambda: 0.0, rng=FixedRandom())

    def lose_reply(*args, **kwargs):
        instance_client.join_instance(*args, **kwargs)
        raise ChatError("REQUEST_UNCERTAIN")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(adapter.operations, "join_instance", lose_reply)
        adapter.start("native-a")

    assert adapter.binding() is None and delivery.contexts == [None]
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = heartbeat_at - make_interval(secs => %s)", (retry_at,)
    )
    query = "SELECT id, boot_id, heartbeat_at, ended_at FROM agent_chat.instances"
    (committed,) = db.execute(query).fetchall()
    assert committed["ended_at"] is None
    adapter.tick(retry_at)
    assert adapter.available
    assert adapter.joined.instance_id == committed["id"]
    assert adapter.joined.binding.boot_id == committed["boot_id"]
    assert list(tmp_path.glob("*.json")) == [Path(adapter.binding()["instance_file"])]
    (recovered,) = db.execute(query).fetchall()
    assert recovered["id"] == committed["id"] and recovered["ended_at"] is None
    if retry_at < config.heartbeat_seconds:
        assert recovered == committed
    else:
        assert recovered["heartbeat_at"] > committed["heartbeat_at"]
    adapter.stop()


def test_a_session_that_finds_no_free_place_joins_when_another_instance_ends(tmp_path, process_api, credentials, db):
    actor = authenticate(db, credentials.agent, registration=True)
    others = [
        register(db, actor, Registration(
            native_session_id=f"other-{n}", boot_id=uuid4(), instance_token_hash=secrets.token_hex(32),
        ))["instance_id"]
        for n in range(MAX_LIVE_INSTANCES_PER_PRINCIPAL)
    ]
    config = AdapterConfig(
        directory=tmp_path, server_origin=process_api.origin, host_token=credentials.agent,
        python="python3", harness="pi", enabled=True,
    )
    adapter = Adapter(config, FakeDelivery(), clock=lambda: 0.0, rng=FixedRandom())
    adapter.start("native-a")
    assert adapter.binding() is None and adapter.failed is None
    assert adapter.outage == "INSTANCE_LIMIT"
    adapter.tick(2.5)
    assert adapter.binding() is None and adapter.failed is None

    db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s", (others[0],))
    adapter.tick(7.5)
    assert adapter.available
    assert list(tmp_path.glob("*.json")) == [Path(adapter.binding()["instance_file"])]
    adapter.stop()


@pytest.mark.parametrize("code", ["BINDING_CONFLICT", "INSTANCE_LIMIT"])
def test_a_join_keeps_trying_until_the_last_back_off_before_the_end_of_the_window(tmp_path, code):
    adapter, operations, _delivery = make_adapter(tmp_path)
    operations.join_errors = [code] * 1000
    adapter.start("native-a")
    now = 0.0
    while (due := adapter.tick(now)) is not None:
        now = due
    assert adapter.failed == "REJOIN_WINDOW"
    assert 7200.0 - 120.0 <= now < 7200.0


@pytest.mark.parametrize("operation", ["heartbeat", "claim"])
def test_an_instance_limit_after_the_join_starts_no_rejoin(tmp_path, operation):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.pending_result = {"messages": [str(uuid4())]}
    setattr(operations, f"{operation}_errors", ["INSTANCE_LIMIT"])
    assert adapter.tick(30.0) is None
    assert adapter.failed == "INSTANCE_LIMIT"
    assert operations.joins == 1


@pytest.mark.parametrize("code", ["STALE_INSTANCE", "TRANSPORT_UNAVAILABLE"])
def test_failed_heartbeat_rejoins_with_a_new_boot_id(tmp_path, code):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    first = adapter.joined.binding.boot_id
    operations.heartbeat_errors = [code]

    adapter.tick(30.0)
    assert adapter.joined is None
    assert delivery.contexts[-1] is None
    assert adapter.tick(32.4) == pytest.approx(32.5)
    assert adapter.tick(32.5) is not None
    assert adapter.available
    assert operations.joins == 2
    assert adapter.joined.binding.boot_id != first
    assert "supersedes every earlier SessionYard binding" in delivery.contexts[-1]


@pytest.mark.parametrize("code", ["UNAUTHENTICATED", "REGISTRATION_LIMIT"])
def test_a_final_join_refusal_fails_closed_without_a_retry(tmp_path, code):
    adapter, operations, _delivery = make_adapter(tmp_path)
    operations.join_errors = [code]

    adapter.start("native-a")
    assert adapter.failed == code
    assert not adapter.available
    assert adapter.tick(10_000.0) is None
    assert operations.joins == 1


def test_a_busy_native_state_defers_without_claiming(tmp_path):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.pending_result = {"messages": [str(uuid4())]}
    delivery.reason = "busy"

    assert adapter.tick(0.0) == 2.0
    assert operations.claims == []
    assert adapter.available


def test_a_settlement_refusal_keeps_the_binding(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 1000,
                        "messages": []}
    operations.settle_errors = ["DELIVERY_CLOSED"]

    adapter.tick(0.0)
    assert adapter.available
    assert adapter.joined is not None


def test_stop_ends_the_binding_and_discards_its_record(tmp_path):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    path = tmp_path / f"{adapter.joined.binding.boot_id}.json"
    assert path.exists()

    adapter.stop()

    assert operations.ends == 1
    assert not path.exists()
    assert delivery.contexts[-1] is None
    assert not adapter.available


@pytest.mark.parametrize("error", [ChatError("TRANSPORT_UNAVAILABLE"), OSError("unreachable")])
def test_stop_discards_the_record_even_when_the_end_fails(tmp_path, error):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    path = tmp_path / f"{adapter.joined.binding.boot_id}.json"

    def failing_end(instance, *, deadline=None):
        operations.ends += 1
        assert not path.exists()  # the record went before the end call, so a kill during it leaves nothing usable
        raise error

    operations.end = failing_end
    adapter.stop()

    assert operations.ends == 1
    assert not path.exists()  # the server lease ends the instance; nothing local can use it
    assert delivery.contexts[-1] is None


def test_stop_still_discards_and_ends_when_the_context_callback_fails(tmp_path):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    path = tmp_path / f"{adapter.joined.binding.boot_id}.json"

    def broken(text):
        assert not path.exists()  # the record went before the callback, which may stall or be killed
        raise RuntimeError("context store closed")

    delivery.context = broken
    with pytest.raises(RuntimeError):
        adapter.stop()

    assert not path.exists()
    assert operations.ends == 1


@pytest.mark.parametrize("error", [TimeoutError("stalled mount"), OSError("read-only")])
def test_stop_still_withdraws_and_ends_when_the_removal_fails(tmp_path, monkeypatch, error):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    path = tmp_path / f"{adapter.joined.binding.boot_id}.json"

    def failing_unlink(*args, **kwargs):
        raise error

    monkeypatch.setattr(instance_file.os, "unlink", failing_unlink)
    adapter.stop()

    assert path.exists()  # the removal failed and left the file
    assert delivery.contexts[-1] is None
    assert operations.ends == 1


def test_four_failures_in_one_hour_fail_the_rejoin_budget(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    now = adapter._next_heartbeat

    for _ in range(3):
        operations.heartbeat_errors = ["STALE_INSTANCE"]
        adapter.tick(now)
        assert adapter.available is False
        now = adapter._next_join
        adapter.tick(now)
        assert adapter.available is True
        now = adapter._next_heartbeat

    operations.heartbeat_errors = ["STALE_INSTANCE"]
    adapter.tick(now)
    assert adapter.failed == "REJOIN_BUDGET"
    assert adapter.tick(10_000.0) is None


def test_every_operation_receives_a_whole_operation_deadline(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 1000}
    adapter.start("native-a")
    adapter.tick(0.0)
    adapter.tick(30.0)
    adapter.stop()
    assert operations.deadlines
    for deadline, called in operations.deadline_pairs:
        assert deadline is not None
        assert 0 < deadline - called <= ADAPTER_REQUEST_SECONDS + 0.5


def test_deadline_expiry_is_an_outage_and_rejoins(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.heartbeat_errors = ["CLI_INTERRUPTED"]
    adapter.tick(30.0)
    assert adapter.failed is None
    assert adapter.joined is None
    assert adapter.tick(32.4) == pytest.approx(32.5)


def test_successful_heartbeat_keeps_the_record_alive_for_the_sweep(tmp_path):
    adapter, _operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    path = tmp_path / f"{adapter.joined.binding.boot_id}.json"
    old = time.time() - 2 * 60 * 60
    os.utime(path, (old, old))
    adapter.tick(30.0)
    assert path.stat().st_mtime > time.time() - 60
    instance_file.sweep_stale(tmp_path, uuid4())
    assert path.exists()


def test_disabled_delivery_keeps_the_session_and_delivers_once_it_is_on(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.pending_errors = ["DELIVERY_DISABLED"]
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 1000}
    adapter.tick(0.0)
    assert adapter.available
    assert operations.claims == []
    adapter.tick(adapter.config.poll_seconds)
    assert len(operations.settles) == 1
    assert operations.joins == 1


@pytest.mark.parametrize("code", ["MESSAGE_EXPIRED", "DELIVERY_INELIGIBLE", "DELIVERY_BLOCKED"])
def test_a_claim_refusal_does_not_disable_the_adapter(tmp_path, code):
    adapter, operations, delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.claim_errors = [code]
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 1000}
    adapter.tick(0.0)
    assert adapter.available
    assert adapter.joined is not None
    assert len(operations.claims) == 1

    adapter.tick(adapter._next_poll)
    assert len(operations.claims) == 2
    assert len(operations.settles) == 1
    assert len(delivery.delivered) == 1


def test_the_episode_window_is_checked_before_a_join_attempt(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    operations.heartbeat_errors = ["STALE_INSTANCE"]
    adapter.tick(30.0)
    assert adapter._next_join is not None
    adapter._episode_started = 0.0
    adapter.tick(7200.0)
    assert adapter.failed == "REJOIN_WINDOW"
    assert operations.joins == 1


def test_a_rejoin_delay_crossing_the_window_fails_immediately(tmp_path):
    adapter, operations, _delivery = make_adapter(tmp_path)
    adapter.start("native-a")
    adapter._episode_started = 30.0 - (7200.0 - 1.0)
    operations.heartbeat_errors = ["STALE_INSTANCE"]
    adapter.tick(30.0)
    assert adapter.failed == "REJOIN_WINDOW"
    assert operations.joins == 1


def test_instance_client_forwards_the_deadline(monkeypatch):
    seen: list[float | None] = []

    class Client:
        def __init__(self, _origin, _token, *, deadline=None, **_options):
            seen.append(deadline)

        def request(self, *_args, **_kwargs):
            raise ChatError("CLI_INTERRUPTED")

    monkeypatch.setattr(instance_client, "Client", Client)
    instance = JoinedInstance(
        InstanceSecret("native-a", uuid4(), "0" * 64, "https://chat.test"),
        uuid4(), uuid4(), uuid4(), "host", "pi",
    )
    with pytest.raises(ChatError, match="CLI_INTERRUPTED"):
        instance_client.heartbeat(
            instance, Heartbeat(native_state="unknown", stopped=True, plan_mode=True), deadline=123.0,
        )
    assert seen == [123.0]


def test_delivery_deadline_is_anchored_at_the_claim(tmp_path):
    clock = [30.0]
    adapter, operations, delivery = make_adapter(tmp_path, clock=lambda: clock[0])
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 30_000}

    def advance(operation: str) -> None:
        if operation in ("heartbeat", "pending", "claim"):
            clock[0] += 19.0

    operations.on_call = advance
    adapter.start("native-a")
    clock[0] = 60.0
    adapter.tick()

    assert delivery.delivered[0][1] == pytest.approx(128.0)


def test_an_expired_reservation_is_not_delivered(tmp_path):
    clock = [30.0]
    adapter, operations, delivery = make_adapter(tmp_path, clock=lambda: clock[0])
    operations.pending_result = {"messages": [str(uuid4())]}
    operations.grant = {"dispatch": True, "attempt_id": str(uuid4()), "reservation_ms": 13_000}

    def advance(operation: str) -> None:
        if operation in ("heartbeat", "pending", "claim"):
            clock[0] += 19.0

    operations.on_call = advance
    adapter.start("native-a")
    clock[0] = 60.0
    adapter.tick()

    assert delivery.delivered == []
    assert operations.settles == [DeliveryResult(outcome="uncertain", reason="transport_ambiguous")]
    assert adapter.available
