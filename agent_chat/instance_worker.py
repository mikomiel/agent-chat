"""One private stdin/stdout lifecycle worker; no launcher or native send. It repeats only a settlement and a claim.

The parent supplies one explicit join, then serial heartbeat, pending, claim, settle,
status, receipts, receipts_delivered and end requests. EOF, idle expiry and failure end only this
instance. All I/O runs under a real process deadline, including pipe backpressure. Imports start
nothing.

The join resolves the server host once, after the binding record is written, in a child process that
the join's deadline bounds, that arms its own alarm for that deadline and that, on Linux, dies with the
worker. A join that sends nothing keeps its record, for a retry of the same boot or for the next start's
stale sweep. Every later request connects only to those addresses, in order, and performs no name
resolution; TLS still verifies the host name. When none of them accepts a connection the request fails
with TRANSPORT_UNAVAILABLE. Only the next join, the parent's rejoin, resolves again.

The join reply names what this worker can do beyond the base requests (`capabilities`). `receipts-cancel` means
that SIGUSR1 ends a receipts request that is running, which then answers `refused`, so that a delivery never waits
in this worker behind advisory work; the server finishes the request. Nothing else ends on it, and it never ends the
worker. A signal that lands after a receipts request has its answer and before the next frame is read may be late for
that request, and is dropped. Anywhere else outside a receipts request it is remembered once: a receipts request
read next answers `refused` without asking, and any other request read next forgets it. A signal names no request, so a
parent repeats it every few milliseconds until the request answers: the first one that lands after this worker read the
request ends it, and one that crosses the answer is dropped.

`claim-budget` means that a claim may carry `budget_ms`: for how many milliseconds, from the receipt of the frame, the
parent can still use an answer. A claim that gets no answer is then sent once more, inside that time (`_claim`).
Without the field a claim is sent once, and one that gets no answer ends the worker.

A parent that leaves (it closes its end of stdin, or SIGTERM ends the worker) has certainly shown nothing of a granted
batch in two places: before the worker begins to write the grant, and while the `status` request runs that came next
after the grant, because a parent that asks it hands nothing over before the answer. There the worker writes no answer,
settles the attempt `deferred` itself, once, and ends the instance, and the ledger offers the batch again (#599).
Anywhere else it settles nothing by itself: the parent may have shown the batch, and the packages of `opencode` up to
0.20.1 did so without a `status` request.
"""

import json
import os
import select
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from uuid import UUID

from . import instance_client, instance_file
from .client import Interrupted, defer_signal, redact_value
from .contract import (
    CLIENT_STEP_SECONDS,
    LEASE_SECONDS,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    ReceiptDelivery,
    check_heartbeat,
)

MAX_FRAME = 128 * 1024
REQUEST_SECONDS = 20
# A receipts request holds the parent's one request slot. A parent that has a delivery, a heartbeat or a state
# report to send ends it with CANCEL_SIGNAL; this deadline, well inside the alarm's REQUEST_SECONDS, is what ends
# one that nobody asks to end. A request that runs out answers `refused` like any other receipts failure, and the
# parent asks again at its next poll.
RECEIPT_SECONDS = 2.0
IDLE_SECONDS = 90
# A server restart fails a poll or a heartbeat without ending the session. Each op tolerates its own
# unbroken failure streak for less than the server lease; one success of that op ends the streak.
# A repeated heartbeat is safe. A settle is safe only as the same attempt with the same result, which `_settle` sends
# again itself, and a claim only as the same key inside its parent's budget, which `_claim` does once: neither has a
# streak. Receipts are advisory and have no streak: a receipt
# read or mark that fails, whatever the code or the length of the failure, answers `refused` and never ends the
# worker, because the parent offers the receipt again at its next poll. Liveness stays with heartbeat, pending
# and claim, which fail closed. The receipts read carries the session's mute flag, so a parent never asks `status`
# for it, and `status` stays what a parent asks between a granted claim and the hand-over. A `status` that gets no
# answer read nothing and changed nothing, so it follows the rule and the codes of `pending`: `refused`, and the parent
# settles the attempt `deferred` (#597). It is asked only after a grant, so a claim that the server answered ends its
# streak too: brief outages that lie far apart must not add up to a long one.
PENDING_OUTAGE = frozenset({"TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"})
HEARTBEAT_OUTAGE = PENDING_OUTAGE | {"REQUEST_UNCERTAIN"}
RECEIPTS_OPERATIONS = frozenset({"receipts", "receipts_delivered"})
# The signal that ends a receipts request, fixed at import: the worker names it in its join reply, and a parent
# signals only a worker that did, because a process without the handler would die of it.
CANCEL_SIGNAL = signal.SIGUSR1
CAPABILITIES = ("receipts-cancel", "claim-budget")
# A settlement with no answer is sent again after this pause. One try can take 3 s (the client's step), so the
# pause only keeps a refused connection from spinning; it is not a back-off.
SETTLE_PAUSE_SECONDS = 0.5
# The tries end this long before the alarm that is armed, so the worker answers its parent before the alarm fires.
SETTLE_MARGIN_SECONDS = 1.0
# A claim is sent again only while its budget still holds both: this long for the repeat, and this long kept back for
# the settlement that may follow it. The repeat must still have `CLAIM_SUBMIT_SECONDS` once it is connected: the 3 s
# that an ordinary claim has from its submission. The server admits a claim for up to 2.25 s of them
# (`storage.REQUEST_MARGIN_SECONDS`), so one with less could be admitted after this worker gave it up.
CLAIM_RETRY_SECONDS = 3.5
CLAIM_SUBMIT_SECONDS = CLIENT_STEP_SECONDS
CLAIM_SETTLE_SECONDS = 1.0
# The one settlement for a parent that left. A package sends SIGTERM 4 s after it closed the pipe, and SIGKILL 1 s
# later (`TERM_MS` and `CLOSE_MS` in integrations/shared/worker-core.js). The rest is for the request that the parent
# left and for the end.
LEFT_SETTLE_SECONDS = 1.0


def _interrupt(_signum: int, _frame: Any) -> None:
    raise Interrupted("worker interrupted")


class _ReceiptsCancelled(Interrupted):
    """What CANCEL_SIGNAL raises inside a receipts request. SIGTERM and the alarm raise a plain `Interrupted`."""


def _deferrable(
    handler: Callable[[int, Any], None], arrived: Callable[[], None] | None = None
) -> Callable[[int, Any], None]:
    """Wrap a handler that raises, so that the client can hold a call back while it starts a request's timer thread.

    An exception from a handler is not safe inside `Thread.start`. The wrapper asks the client first
    (`defer_signal`). A call that the client holds back is recorded and returns with nothing changed; the client calls
    the handler again once the start is over. Only that call latches or raises, so a cancel's latch is set once. With
    nothing held back, a call goes straight to the handler.

    `arrived` runs first on every call, held back or not, and only records that the signal came, which is safe inside
    the start. A signal that ends the worker needs it: the replay of a held signal can be cut short by a cancel that
    runs first, and the worker must have recorded the signal by then.
    """

    def run(signum: int, frame: Any) -> None:
        if arrived is not None:
            arrived()
        if not defer_signal(signum):
            handler(signum, frame)

    return run


_WAKE_READ_FD: int | None = None
_STDIN_BUF = bytearray()


def _read(expected: int) -> dict[str, Any] | None:
    if _WAKE_READ_FD is not None:
        stdin_fd = sys.stdin.buffer.fileno()
        while (newline := _STDIN_BUF.find(b"\n")) == -1 and len(_STDIN_BUF) <= MAX_FRAME:
            ready, _, _ = select.select([stdin_fd, _WAKE_READ_FD], [], [])
            if _WAKE_READ_FD in ready:
                try:
                    os.read(_WAKE_READ_FD, 64)
                except BlockingIOError:
                    pass
                continue
            chunk = os.read(stdin_fd, MAX_FRAME + 1 - len(_STDIN_BUF))
            if not chunk:
                break
            _STDIN_BUF.extend(chunk)
        if newline != -1:
            raw = bytes(_STDIN_BUF[: newline + 1])
            del _STDIN_BUF[: newline + 1]
        else:
            raw = bytes(_STDIN_BUF)
            _STDIN_BUF.clear()
    else:
        raw = sys.stdin.buffer.readline(MAX_FRAME + 1)
    if not raw:
        return None
    if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
        raise ChatError("INVALID_REQUEST")
    request = json.loads(raw.decode("utf-8"))
    if not isinstance(request, dict) or type(request.get("id")) is not int or request["id"] != expected:
        raise ChatError("INVALID_REQUEST")
    return request


def _parent_left() -> bool:
    """The parent closed its pipe while this worker works on a request. It sends nothing before the answer, so a pipe
    that can be read now is at its end."""
    return bool(select.select([sys.stdin.buffer], [], [], 0)[0])


def _write(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
    # Lifecycle replies contain metadata only. Never pass a reflected credential
    # to the parent even if an upstream response contains it in a label.
    if any(credentials):
        frame = redact_value(frame, credentials)
    rendered = json.dumps(frame, ensure_ascii=True)
    data = (rendered + "\n").encode("ascii")
    if len(data) > MAX_FRAME:
        raise ChatError("INVALID_RESPONSE")
    # Write past the buffer, straight to the stdout descriptor: a buffered byte that the alarm strands would be
    # flushed again at interpreter exit with no deadline, against a parent that no longer reads. The alarm may
    # interrupt a write after part of the frame; that frame is abandoned, because the stream is already broken.
    stdout = sys.stdout.buffer
    out = getattr(stdout, "raw", stdout)  # the unbuffered file; an in-memory stream has no buffer to bypass
    view = memoryview(data)
    while view:
        written = out.write(view)
        if not written:
            raise OSError("stdout accepted no bytes")
        view = view[written:]


def _join(request: dict[str, Any]) -> instance_client.JoinedInstance:
    if (
        set(request) - {"connection_key_hash"}
        != {
            "id",
            "op",
            "enabled",
            "directory",
            "native_session_id",
            "boot_id",
            "server_origin",
            "host_token",
            "harness",
        }
        or request["op"] != "join"
        # The optional digest of the harness process's connection key; the key itself never reaches this worker. No
        # capability can announce the field before a join, and an older worker refuses it. A null is not an absent one.
        or not isinstance(request.get("connection_key_hash", ""), str)
    ):
        raise ChatError("INVALID_REQUEST")
    if not isinstance(request["directory"], str) or not Path(request["directory"]).is_absolute():
        raise ChatError("INVALID_REQUEST")
    return instance_client.join_instance(
        Path(request["directory"]),
        request["native_session_id"],
        UUID(request["boot_id"]),
        server_origin=request["server_origin"],
        host_token=request["host_token"],
        harness=request["harness"],
        enabled=request["enabled"],
        connection_key_hash=request.get("connection_key_hash"),
        # The lookup gets what is left of the alarm armed before the join frame, not a fresh budget, so a resolver
        # whose death signal is refused cannot outlive the join's own deadline.
        resolve_by=monotonic() + (signal.getitimer(signal.ITIMER_REAL)[0] or REQUEST_SECONDS),
    )


def _end(
    instance: instance_client.JoinedInstance, directory: Path, unshown: UUID | None = None
) -> dict[str, Any]:
    """Drop this binding's record, settle the attempt `unshown` if there is one, then end the instance.

    The record goes first. Once its removal succeeds, a new open of its path finds nothing while the end is in
    flight, or after an end that fails or is cut short by a kill; the instance then ends when no heartbeat renews its
    server lease. Removal is best effort. A caller that already holds the file open or has read the credential can
    still use it, and its heartbeats renew the lease. A removal that fails or runs out of time is not raised. The
    worker's alarm is armed again after it, because the removal may have used it up: the end request, everything it
    loads first and the reply that follows stay under one hard limit, like every other worker request. The end uses
    the credential held in memory.

    `unshown` is the attempt of a grant whose parent left before it could show the batch. Its settlement gets one try
    of at most `LEFT_SETTLE_SECONDS`, and its failure changes nothing: the server then closes the attempt with the
    instance. When the claim was slow, the parent's SIGTERM can come before the end is done. It is ignored from the
    first line on, because the worker is ending already; the alarm and the parent's SIGKILL stay.
    """
    if unshown is not None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    instance_file.discard_instance(directory, instance.binding.boot_id)
    signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
    if unshown is not None:
        deferred = DeliveryResult(outcome="deferred", reason="unknown")
        try:
            instance_client.settle(instance, unshown, deferred, deadline=monotonic() + LEFT_SETTLE_SECONDS)
        except (ChatError, OSError, KeyboardInterrupt):
            pass
    return instance_client.end(instance)


def _asks_bodies(request: dict[str, Any]) -> bool:
    """The optional `bodies` flag of pending and claim: absent is false, and only a JSON boolean is accepted."""
    flag = request.get("bodies", False)
    if type(flag) is not bool:
        raise ChatError("INVALID_REQUEST")
    return flag


def _budget(request: dict[str, Any]) -> float | None:
    """The optional `budget_ms` of a claim, in seconds: absent is None, and only a JSON integer from 0 is accepted."""
    if "budget_ms" not in request:
        return None
    budget = request["budget_ms"]
    if type(budget) is not int or budget < 0:
        raise ChatError("INVALID_REQUEST")
    return min(budget, REQUEST_SECONDS * 1000) / 1000


def _is_pending(request: dict[str, Any]) -> bool:
    return request.get("op") == "pending" and {"id", "op"} <= set(request) <= {"id", "op", "bodies"}


def _alarm_deadline() -> float:
    """`SETTLE_MARGIN_SECONDS` before the request's alarm (`REQUEST_SECONDS` when none is armed, as in `_join`)."""
    return monotonic() + (signal.getitimer(signal.ITIMER_REAL)[0] or REQUEST_SECONDS) - SETTLE_MARGIN_SECONDS


def _no_answer(error: ChatError) -> bool:
    """The try got no status, or a 5xx: it may have committed, and nothing says that it did not."""
    return error.unanswered and error.code in HEARTBEAT_OUTAGE


def _settle(
    instance: instance_client.JoinedInstance,
    attempt: UUID,
    result: DeliveryResult,
    stopping: Callable[[], bool],
    deadline: float | None = None,
) -> dict[str, Any]:
    """Settle, and send the same attempt and result again while the request has no answer and has time left.

    A try has no answer when the client marks its error `unanswered` (it got no status, or a 5xx) and its code is
    one of `HEARTBEAT_OUTAGE` (`_no_answer`). Such a settlement may have committed, and a server that waits too
    long for a lock answers it with a 5xx that did not. The client reports both as `REQUEST_UNCERTAIN`. Ending the
    worker there would leave the reservation to lapse as `uncertain`, and the message would never be offered again
    (#176). The server answers a repeat of the same outcome with the recorded one, and another outcome or a lapsed
    reservation with `DELIVERY_CLOSED`, so a repeat can neither settle twice nor change the record. The service
    sends a status below 500 only once the settlement is committed or definitely refused, so a reply below 500 that
    cannot be accepted (a redirect, a body that is not the service's or is cut, a 200 that names another attempt) is
    an answer even where its code is `REQUEST_UNCERTAIN`. It is never sent again, and neither are a definite
    refusal, any other code and a stop (`stopping`, the worker's SIGTERM). A stop during a pause ends the worker with
    `REQUEST_UNCERTAIN`, as it ends any request it interrupts; a pause that ends after the deadline starts no try,
    and the last failure propagates.

    All tries share one deadline: the one that `_claim` passes for its own settlement, else `_alarm_deadline`. When it
    is spent the last error propagates and ends the worker. The client ends a try that crosses the deadline with
    `CLI_INTERRUPTED`, which the parent does not know, so it leaves as `REQUEST_UNCERTAIN`, the code of a request that
    may have been sent (`Adapter._failed_operation` maps it the same way).
    """
    if deadline is None:
        deadline = _alarm_deadline()
    while True:
        try:
            return instance_client.settle(instance, attempt, result, deadline=deadline)
        except ChatError as error:
            if error.code == "CLI_INTERRUPTED":
                raise ChatError("REQUEST_UNCERTAIN") from None
            if stopping() or not _no_answer(error) or monotonic() + SETTLE_PAUSE_SECONDS >= deadline:
                raise
            last = error
        # SIGTERM's handler raises, so a stop ends the pause at once and leaves as `REQUEST_UNCERTAIN` (`main`).
        sleep(SETTLE_PAUSE_SECONDS)
        # A pause that overslept the deadline starts no try: the client would refuse it before sending, and its
        # CLI_INTERRUPTED would replace the last failure.
        if monotonic() >= deadline:
            raise last


def _claim(
    instance: instance_client.JoinedInstance,
    request: dict[str, Any],
    stopping: Callable[[], bool],
    abandoned: Callable[[], bool],
) -> dict[str, Any]:
    """Claim, and inside the parent's budget send a claim that got no answer (`_no_answer`) once more.

    The budget ends `end`, or `_alarm_deadline` when that comes first. The repeat carries the same key and messages, so
    the ledger never makes a second attempt for them. It starts only when `CLAIM_RETRY_SECONDS` are left for it before
    the `CLAIM_SETTLE_SECONDS` kept back, and it ends where they begin. When nothing had committed, it is an ordinary
    claim: its grant or its refusal is the answer.

    When the first try had committed, the repeat answers `dispatch: false` and no messages, because a grant is the
    permission to start one native turn and is given at most once. Nobody handed that attempt, so it is settled
    `deferred` before `end`, and the parent gets `DELIVERY_BACKOFF`: the ledger offers the batch again after its delay.
    The reason is `unknown`, since nothing says why the answer was lost. A settlement that the ledger refuses (the
    reservation is over) gives the parent that refusal. The answer of the first try is returned as it is, also a late
    one: the parent checks its own time and settles a grant that it cannot use.

    A parent that shuts down closes its pipe and sends SIGTERM only later, so `abandoned` (`_parent_left`) is asked
    too: no repeat starts for a parent that left, and a grant that a repeat brings after it left is settled `deferred`.

    A repeat with no answer by its deadline ends the worker with `REQUEST_UNCERTAIN`, and a settlement as in `_settle`.
    """
    budget = _budget(request)
    key, wanted, bodies = UUID(request["key"]), DeliveryClaim(messages=request["messages"]), _asks_bodies(request)
    if budget is None:
        return instance_client.claim(instance, key, wanted, bodies)
    end = min(monotonic() + budget, _alarm_deadline())
    retry_by = end - CLAIM_SETTLE_SECONDS
    try:
        return instance_client.claim(instance, key, wanted, bodies)
    except ChatError as error:
        too_late = retry_by - monotonic() < CLAIM_RETRY_SECONDS
        if stopping() or not _no_answer(error) or too_late or abandoned():
            raise
    try:
        grant = instance_client.claim(
            instance, key, wanted, bodies, deadline=retry_by, submit_seconds=CLAIM_SUBMIT_SECONDS
        )
    except ChatError as error:
        if error.code == "CLI_INTERRUPTED" or _no_answer(error):
            # The first try may have committed, whatever the repeat met.
            raise ChatError("REQUEST_UNCERTAIN") from None
        raise
    if grant["dispatch"] and not abandoned():
        return grant
    _settle(instance, UUID(grant["attempt_id"]), DeliveryResult(outcome="deferred", reason="unknown"), stopping, end)
    raise ChatError("DELIVERY_BACKOFF")


def _delivery(
    instance: instance_client.JoinedInstance,
    request: dict[str, Any],
    stopping: Callable[[], bool] = lambda: False,
    abandoned: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    operation = request.get("op")
    try:
        if _is_pending(request):
            return instance_client.pending(instance, _asks_bodies(request))
        if operation == "claim" and {"id", "op", "key", "messages"} <= set(request) <= {
            "id",
            "op",
            "key",
            "messages",
            "bodies",
            "budget_ms",
        }:
            return _claim(instance, request, stopping, abandoned)
        if operation == "settle" and set(request) == {"id", "op", "attempt", "result"}:
            return _settle(instance, UUID(request["attempt"]), DeliveryResult(**request["result"]), stopping)
    except ChatError as error:
        # A definite refusal is the ledger's answer, not a failed transport, and that holds for settlement
        # too: a reservation that lapsed while the native send ran answers DELIVERY_CLOSED, and the server has
        # already settled the attempt as uncertain. Ending the worker there would disable chat for the whole
        # session over an ordinary race. Only an uncertain or unavailable transport ends the worker, and a
        # settlement's only after `_settle` has sent it again until its deadline, a claim's only after `_claim` has
        # sent it again where its budget allows.
        if error.code in {
            "DELIVERY_DISABLED",
            "DELIVERY_BLOCKED",
            "DELIVERY_IN_FLIGHT",
            "DELIVERY_BATCH_CONFLICT",
            "DELIVERY_CLOSED",
            "DELIVERY_EXHAUSTED",
            "DELIVERY_BACKOFF",
            "DELIVERY_INELIGIBLE",
            "CONSULTATION_LIMIT",
            "WAKE_LIMIT",
            "NOT_FOUND",
            "MESSAGE_EXPIRED",
        }:
            return {"refused": error.code}
        raise
    raise ChatError("INVALID_REQUEST")


def main() -> int:
    instance = None
    directory: Path | None = None
    ended = False
    sequence = 0
    code = 0
    credentials: tuple[str, ...] = ()
    pending_at: float | None = None
    pending_delay = 2.0
    published_state: dict[str, Any] | None = None
    failing_since: dict[str, float] = {}
    granted: UUID | None = None  # the attempt of a grant that was written, until the next request
    unshown: UUID | None = None  # the attempt of a grant that its parent cannot have shown now
    terminated = False
    alarmed = False  # the alarm fired in the receipts request that runs; the client reports it as a failed transport
    # What CANCEL_SIGNAL does now. "open": a receipts request runs, and the signal ends it. "answered": a receipts
    # request has its answer and the next frame is not read yet, so the signal may be late for that request and is
    # dropped; a parent that meant it for the next request repeats it until that one answers. "latch": anywhere else,
    # the signal is remembered for a receipts request that comes next. One store moves between them, so no signal can
    # land between two of them.
    cancel_window = "latch"
    cancel_latched = False  # a cancel arrived that no request has answered; a receipts request that follows answers it

    def _note_terminated() -> None:
        # SIGTERM makes the blocked request fail like a transport error. Record it so it is never tolerated.
        nonlocal terminated
        terminated = True

    def _note_alarmed() -> None:
        # The alarm also reaches a receipts request as a failed transport. Record it, so that `_receipt` ends the
        # worker on it instead of answering `refused`.
        nonlocal alarmed
        alarmed = True

    def _outage(op: str, error: ChatError, codes: frozenset[str]) -> bool:
        if terminated or error.code not in codes:
            return False
        return monotonic() - failing_since.setdefault(op, monotonic()) < LEASE_SECONDS

    def _cancel(_signum: int, _frame: Any) -> None:
        nonlocal cancel_window, cancel_latched
        if cancel_window == "answered":
            return
        cancel_latched = True
        if cancel_window == "open":
            cancel_window = "latch"  # one interrupt per request: a second signal latches, it never raises again
            raise _ReceiptsCancelled("receipts request cancelled")

    def _receipt(call: Callable[..., Any], *arguments: Any) -> Any:
        nonlocal alarmed, cancel_window, cancel_latched
        alarmed = False  # only an alarm inside this receipts request counts; other requests keep their outage rules
        try:
            try:
                try:
                    # From this store until the `finally`, everything is inside the outer `try`, so a cancel that
                    # lands anywhere in the request, or in its clean-up, is answered below. Before it, the handler only
                    # latches.
                    cancel_window = "open"
                    if cancel_latched:
                        raise _ReceiptsCancelled("receipts request cancelled before it began")
                    return call(*arguments, deadline=monotonic() + RECEIPT_SECONDS)
                finally:
                    # The request has its answer. A signal from here until the next frame is read was sent for it, and
                    # must not reach the next request, which can be a retry the server has never seen.
                    cancel_window = "answered"
            except _ReceiptsCancelled:
                if terminated or alarmed:  # SIGTERM or the alarm came with it: either still ends the worker
                    raise
                return {"refused": "CLI_INTERRUPTED"}
            except ChatError as error:
                if terminated or alarmed:  # SIGTERM or the alarm interrupted the call: either still ends the worker
                    raise
                if cancel_latched:  # the cancel interrupted the client, which reported it as a failed transport
                    return {"refused": "CLI_INTERRUPTED"}
                return {"refused": error.code}
        finally:
            cancel_latched = False  # whatever this request's signal was, it is answered

    # A fatal signal records itself when it arrives, also when the client holds its raise back: a cancel that runs
    # first in the replay would otherwise leave `_receipt` with no fatal flag, and it would answer `refused`.
    signal.signal(signal.SIGALRM, _deferrable(_interrupt, _note_alarmed))
    signal.signal(signal.SIGTERM, _deferrable(_interrupt, _note_terminated))
    signal.signal(CANCEL_SIGNAL, _deferrable(_cancel))
    global _WAKE_READ_FD
    wake_r: int | None = None
    wake_w: int | None = None
    prev_wakeup = -1
    _STDIN_BUF.clear()
    if hasattr(signal, "set_wakeup_fd") and callable(getattr(sys.stdin.buffer, "fileno", None)):
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        prev_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        _WAKE_READ_FD = wake_r
    signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
    try:
        request = _read(0)
        if request is None:
            return 0
        instance = _join(request)
        directory = Path(request["directory"])
        credentials = (request["host_token"], instance.binding.token)
        _write(
            {
                "id": 0,
                "result": {
                    "session_id": str(instance.session_id),
                    "instance_id": str(instance.instance_id),
                    "room_id": str(instance.room_id),
                    "host": instance.host,
                    "harness": instance.harness,
                    "instance_file": str(directory / f"{instance.binding.boot_id}.json"),
                    "capabilities": list(CAPABILITIES),
                    **instance.names,
                },
            },
            credentials,
        )
        # Keep host_token beside the binding token for the worker lifetime so
        # post-join replies, including claim bodies, cannot reflect it.
        request = None
        # Local housekeeping after the join reply: peers' records untouched for an hour. No content, no network.
        instance_file.sweep_stale(directory, instance.binding.boot_id)
        while True:
            # Housekeeping helpers swallow OSError, which includes Interrupted(TimeoutError).
            if terminated:
                raise Interrupted("worker interrupted")
            sequence += 1
            signal.setitimer(signal.ITIMER_REAL, IDLE_SECONDS)
            request = _read(sequence)
            signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
            cancel_window = "latch"  # a new request: a signal from now on is for a receipts request this one may be
            if request is None:
                break
            operation = request.get("op")
            if operation == "status":
                unshown = granted
            granted = None  # only the first `status` counts: the parent can hand the batch over after its answer
            if operation not in RECEIPTS_OPERATIONS:
                cancel_latched = False  # a cancel is for a receipts request; it never carries over to another kind
            if operation == "heartbeat" and set(request) == {"id", "op", "state"}:
                state = check_heartbeat(request["state"])
                try:
                    result = instance_client.heartbeat(instance, state)
                except ChatError as error:
                    if not _outage("heartbeat", error, HEARTBEAT_OUTAGE):
                        raise
                    # Nothing was published or renewed; the parent's next heartbeat is the retry.
                    result = {"refused": error.code}
                else:
                    failing_since.pop("heartbeat", None)
                    instance_file.touch_instance(directory, instance.binding.boot_id)
                    if state != published_state:
                        pending_at, pending_delay = None, 2.0
                    published_state = state
            elif _is_pending(request):
                if pending_at is not None and monotonic() < pending_at:
                    result = {"messages": []}
                else:
                    try:
                        result = _delivery(instance, request)
                    except ChatError as error:
                        if not _outage("pending", error, PENDING_OUTAGE):
                            raise
                        result = {"refused": error.code}
                    else:
                        # An admission refusal also proves the server answered.
                        failing_since.pop("pending", None)
                    if result == {"messages": []}:
                        pending_at = monotonic() + pending_delay
                        pending_delay = min(8.0, pending_delay * 2)
                    elif result.get("messages"):
                        pending_at, pending_delay = None, 2.0
            elif operation == "status" and set(request) == {"id", "op"}:
                try:
                    result = instance_client.status(instance)
                except ChatError as error:
                    if not _outage("status", error, PENDING_OUTAGE):
                        raise
                    result = {"refused": error.code}
                else:
                    failing_since.pop("status", None)
            elif operation == "receipts" and set(request) == {"id", "op"}:
                # Receipts never wake: the parent outputs them at its next native boundary, then marks them.
                result = _receipt(instance_client.receipts, instance)
            elif operation == "receipts_delivered" and set(request) == {"id", "op", "receipts"}:
                receipts = ReceiptDelivery(receipts=request["receipts"])
                # A refusal marks nothing: the parent keeps its evidence and marks again at its next poll.
                result = _receipt(instance_client.receipts_delivered, instance, receipts)
            elif operation == "end" and set(request) == {"id", "op"}:
                result = _end(instance, directory)
                ended = True
            else:
                result = _delivery(instance, request, lambda: terminated, _parent_left)
                if operation == "claim":
                    failing_since.pop("status", None)
                    attempt = result.get("attempt_id") if result.get("dispatch") else None
                    unshown = UUID(attempt) if attempt else None
            if unshown is not None:
                if _parent_left():
                    break  # with no answer: the parent can show the batch only after one
                # This was the last look. A parent that leaves from here on may have read the answer.
                if operation == "claim":
                    granted = unshown
                unshown = None  # before the first byte of the answer
            _write({"id": sequence, "result": result}, credentials)
            if ended:
                break
    except ChatError as error:
        code = 1
        _error(sequence, error.code)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        code = 1
        _error(sequence, "INVALID_REQUEST")
    except (OSError, KeyboardInterrupt):
        code = 1
        # Timeout or loss of the parent does not prove that a mutation failed.
        _error(sequence, "REQUEST_UNCERTAIN")
    finally:
        if instance is not None and directory is not None and not ended:
            signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
            try:
                if unshown is not None and not (terminated or _parent_left()):
                    unshown = None  # the worker failed, and its parent is still there
                _end(instance, directory, unshown)
            except (ChatError, OSError, KeyboardInterrupt):
                code = 1  # the server lease remains the fallback, not a success claim
        signal.setitimer(signal.ITIMER_REAL, 0)
        _WAKE_READ_FD = None
        _STDIN_BUF.clear()
        if wake_w is not None:
            signal.set_wakeup_fd(prev_wakeup)
            os.close(wake_w)
        if wake_r is not None:
            os.close(wake_r)
    return code


def _error(sequence: int, code: str) -> None:
    # Fixed codes only, no tracebacks, input, destination or upstream text.
    signal.setitimer(signal.ITIMER_REAL, 1)
    try:
        _write({"id": sequence, "error": {"code": code}}, ())
    except (ChatError, OSError):
        pass


if __name__ == "__main__":
    raise SystemExit(main())
