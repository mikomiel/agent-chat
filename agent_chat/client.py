"""One credential-bound HTTP destination; no redirect, proxy, retry or native delivery."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from .models import HTTP_ERROR_STATUS, ChatError
from .protocol import EXPIRES_HEADER, MAX_EPOCH_MS, SERVER_TIME_HEADER, epoch_ms, token_digest, validate_origin


class Interrupted(TimeoutError):
    """Raised by a caller's alarm handler; the client never retries past it.

    It is a TimeoutError, so every handler that maps a timeout still maps it the same way. Only a loop that would
    otherwise go on to its next attempt tells it apart, and stops.
    """


def _time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise ChatError("CLI_INTERRUPTED")
    return left


#: One stream address as getaddrinfo lists it: family, type, protocol and socket address.
Address = tuple[int, int, int, tuple[Any, ...]]

#: The resolver child's lookup. It prints the getaddrinfo list as JSON and nothing else.
_RESOLVER = (
    "import json,socket,sys; print(json.dumps(socket.getaddrinfo("
    "sys.argv[1],int(sys.argv[2]),type=socket.SOCK_STREAM)))"
)
#: Run first on every POSIX system: the child arms its own kernel alarm for the time its parent has left (argv[4]).
#: SIGALRM's default action ends the process even inside a libc lookup, so the child is bounded with no parent.
_OWN_DEADLINE = (
    "import math,signal,sys\n"
    "signal.signal(signal.SIGALRM,signal.SIG_DFL); signal.alarm(max(1,math.ceil(float(sys.argv[4]))))\n"
)
#: Then, on Linux, the faster bound. PR_SET_PDEATHSIG has the kernel send the child SIGKILL when its parent dies,
#: even by SIGKILL. A parent that died before prctl ran is no longer the child's parent, so the child then exits.
#: Without ctypes, or when prctl is refused, the child's own alarm still ends it.
_DIE_WITH_PARENT = (
    "import os,sys\n"
    "try:\n import ctypes; ctypes.CDLL(None).prctl(1,9,0,0,0)\n"
    "except (ImportError, OSError, AttributeError): pass\n"
    "if os.getppid()!=int(sys.argv[3]): os._exit(1)\n"
)
#: The longest that `_resolve` waits for a child it has killed. A child that is still alive then, such as one stuck in
#: uninterruptible I/O, is abandoned. The worker exits soon after and init reaps the child; in a longer-lived caller
#: the subprocess module reaps it once it ends.
_REAP_SECONDS = 1.0


def _resolve(hostname: str, port: int, *, deadline: float) -> list[Address]:
    """Resolve in a private stdlib-only child that is killed at the deadline.

    getaddrinfo has no cancellation API. A child can be killed; abandoning a resolver thread would leave expired work
    behind. The child receives only the destination, never the credential. The kill is followed by a wait of at most
    `_REAP_SECONDS`; a child that is still alive then is abandoned, so one stuck in uninterruptible I/O cannot hold
    the caller past its deadline. The pipe is closed on every path. A caller killed while the lookup is pending leaves
    no process behind for long: the child's own alarm ends it at the deadline, rounded up to a whole second, and on
    Linux it also ends with its parent.
    """
    left = _time_left(deadline)
    source = (
        (_OWN_DEADLINE if os.name == "posix" else "")
        + (_DIE_WITH_PARENT if sys.platform.startswith("linux") else "")
        + _RESOLVER
    )
    # Not a context manager: its exit waits for the child with no bound.
    resolver = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", source, hostname, str(port), str(os.getpid()), repr(left)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        try:
            output, _ = resolver.communicate(timeout=_time_left(deadline))
        except subprocess.TimeoutExpired:
            raise ChatError("CLI_INTERRUPTED") from None
        finally:
            if resolver.poll() is None:
                resolver.kill()
                try:
                    resolver.wait(timeout=_REAP_SECONDS)
                except subprocess.TimeoutExpired:
                    pass  # still alive: abandoned, as `_REAP_SECONDS` says
    finally:
        if resolver.stdout is not None:
            resolver.stdout.close()
    if resolver.returncode:
        raise OSError("hostname resolution failed")
    return [(family, kind, protocol, tuple(sockaddr)) for family, kind, protocol, _, sockaddr in json.loads(output)]


def _connect(
    addresses: Sequence[Address],
    timeout: float,
    source_address: tuple[str, int] | None,
    *,
    deadline: float | None,
) -> socket.socket:
    """Try each address in order, as create_connection does, without resolving anything.

    With a deadline every attempt gets only the remaining budget. Without one, the caller's alarm is the bound.
    """
    last_error = OSError("no resolved addresses")
    for family, kind, protocol, sockaddr in addresses:
        left = timeout if deadline is None else min(timeout, _time_left(deadline))
        transport: socket.socket | None = None
        connected = False
        try:
            transport = socket.socket(family, kind, protocol)
            transport.settimeout(left)
            if source_address is not None:
                transport.bind(source_address)
            transport.connect(sockaddr)
            # HTTPSConnection wraps this socket next. Its TLS handshake must
            # get only the remaining budget, not the pre-connect timeout.
            if deadline is not None:
                transport.settimeout(min(timeout, _time_left(deadline)))
            connected = True
            return transport
        except Interrupted:
            raise  # the caller's alarm ends the whole request, not just this address
        except OSError as error:
            last_error = error
        finally:
            if transport is not None and not connected:
                transport.close()
    if deadline is not None:
        _time_left(deadline)
    raise last_error


def _connect_before_deadline(
    address: tuple[str, int],
    timeout: float,
    source_address: tuple[str, int] | None,
    *,
    deadline: float,
) -> socket.socket:
    """Replace HTTPConnection's socket factory, not its HTTP or TLS semantics."""
    return _connect(_resolve(address[0], address[1], deadline=deadline), timeout, source_address, deadline=deadline)


def _connect_pinned(
    addresses: tuple[Address, ...],
    _destination: tuple[str, int],
    timeout: float,
    source_address: tuple[str, int] | None,
    *,
    deadline: float | None,
) -> socket.socket:
    """The socket factory of a client with fixed addresses: the destination's name is never resolved."""
    return _connect(addresses, timeout, source_address, deadline=deadline)


def resolve_origin(server_origin: str, *, deadline: float) -> tuple[Address, ...]:
    """The stream addresses of a validated origin's host, resolved once, in getaddrinfo order.

    An IP literal is not resolved. A name is resolved in the bounded child of `_resolve`. A lookup that fails,
    lists nothing or does not end before `deadline` is `TRANSPORT_UNAVAILABLE`, the code of any other failed
    connection, so a caller's rejoin policy treats it like one.
    """
    validate_origin(server_origin)
    origin = urlsplit(server_origin)
    hostname = origin.hostname
    assert hostname is not None
    port = origin.port or (443 if origin.scheme == "https" else 80)
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if isinstance(literal, ipaddress.IPv4Address):
        return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (hostname, port)),)
    if isinstance(literal, ipaddress.IPv6Address) and literal.scope_id is None:
        return ((socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, (hostname, port, 0, 0)),)
    try:
        addresses = tuple(_resolve(hostname, port, deadline=deadline))
    except (ChatError, OSError, ValueError, TypeError):
        # OSError includes the caller's alarm cutting the wait short; `_resolve` kills the child on its way out.
        raise ChatError("TRANSPORT_UNAVAILABLE") from None
    if not addresses:
        raise ChatError("TRANSPORT_UNAVAILABLE")
    return addresses


#: The signals that handlers gave to `defer_signal` while `_deferring_signals` ran: each once, in the order it came.
#: None at every other time, and on every thread but the main one, which is the only thread that runs a handler.
_deferred: list[int] | None = None


def defer_signal(signum: int) -> bool:
    """Call this first in a signal handler that raises; when it answers True, return at once and change nothing.

    True means that the client is starting a watchdog timer on the main thread, where an exception from a handler is
    not safe, and that `signum` is recorded. The client runs the handler again with `signal.raise_signal` as soon as
    the start is over. That run gets False, so the handler does its work, and raises, once, where an exception is
    safe. A signal that comes twice meanwhile is recorded once, as the kernel does for a standard signal.
    """
    if _deferred is None:
        return False
    if signum not in _deferred:
        _deferred.append(signum)
    return True


@contextmanager
def _deferring_signals() -> Generator[None]:
    """Make `defer_signal` answer True until the block ends, then run each handler that it held back.

    Only on the main thread; a handler never runs on another thread, so there nothing changes. Every recorded
    handler runs even when an earlier one raises: a cancel that raised first must not hide a SIGTERM behind it, whose
    handler records that it came. The first exception then leaves the block; a later one is dropped.
    """
    global _deferred
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    recorded: list[int] = []
    _deferred = recorded
    try:
        yield
    finally:
        # Clear first: a signal that comes from here on runs its handler at once, which is safe outside the start.
        _deferred = None
        failure: BaseException | None = None
        for signum in recorded:
            try:
                signal.raise_signal(signum)
            except BaseException as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure


def _start_timer(timer: threading.Timer) -> None:
    """Start `timer` so that no signal handler raises inside `Thread.start`, whose wait is not safe against one.

    Two guards, because each covers what the other cannot:

    - A handler that calls `defer_signal` waits until the start is over, then runs once. This holds when the process
      has another thread. The kernel gives a signal that is aimed at the process to any thread that does not block
      it, and the interpreter then runs the handler on the main thread at its next check, which can be inside the
      start. Blocking signals on the main thread does not stop that.
    - With every signal blocked on this thread, a handler runs only inside the `pthread_sigmask` call that unblocks
      them, after the start. This covers a handler that does not call `defer_signal`, such as the default SIGINT
      handler, but only while no other thread can take the signal.
    """
    with _deferring_signals():
        if not hasattr(signal, "pthread_sigmask"):
            timer.start()
            return
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        try:
            timer.start()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class _DeadlineWatchdog:
    """Interrupt blocked transport I/O when the whole-operation deadline expires.

    ``http.client`` parses the status line, the headers and chunked framing with
    blocking reads that never return to the caller, so an inactivity timeout on
    the socket cannot bound elapsed time: a peer that drips one byte inside
    every timeout keeps each receive short while the operation continues. This
    timer shuts the connected transport down instead, which fails the blocked
    read at once. That interrupts the real I/O rather than abandoning a waiting
    caller, and the socket timeout still bounds a silent peer.

    The transport is held directly, not read from the connection when the timer
    fires: ``getresponse`` handles a ``Connection: close`` response by closing
    the HTTPConnection and clearing its ``sock``, while the response's file
    object keeps the same socket open.
    """

    def __init__(self, deadline: float, transport: socket.socket) -> None:
        self._transport = transport
        self._expired = threading.Event()
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._interrupt)
        self._timer.daemon = True
        # A signal handler that raises (the worker's receipts cancel, its alarm, SIGTERM) must not raise inside
        # `Thread.start`, whose wait on an internal condition is not safe against an asynchronous exception;
        # `_start_timer` keeps it out. The caller never gets the watchdog of a constructor that raises, so nobody else
        # can cancel a timer that is already running when a handler raises after the start.
        try:
            _start_timer(self._timer)
        except BaseException:
            self._timer.cancel()
            raise

    def _interrupt(self) -> None:
        self._expired.set()
        try:
            self._transport.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    @property
    def expired(self) -> bool:
        return self._expired.is_set()

    def cancel(self) -> None:
        self._timer.cancel()


#: The one request that tells the server until when its client waits for the answer at least (#177): a claim must not
#: record an attempt after that. A late settle or end is still wanted, so no other request says it.
_EXPIRING = ("POST", "/v1/instance/deliveries/claim")
#: Seconds a clock sample stays in use after its response came.
SAMPLE_SECONDS = 300.0
#: The most samples kept for one server origin, and the most origins kept. The store cannot grow with the number of
#: requests, nor with the number of servers that one process talks to.
MAX_SAMPLES = 16
MAX_ORIGINS = 64


@dataclass(frozen=True)
class ClockSample:
    """One reading of a server's clock: its `Agent-Chat-Server-Time` and the request's span on `time.monotonic()`."""

    server_ms: int
    sent: float  # just before the request was sent
    received: float  # once the status line and headers were read


#: Held by every writer of `_clock_samples`, from its read of the store to its assignment of the replacement. A
#: writer that finds it held skips its sample: no request waits on another's bookkeeping past its deadline.
_clock_lock = threading.Lock()
#: The clock samples of each server origin, kept for the whole process: every request makes a new `Client`. Only
#: `_record_sample` writes it. Writers serialize on `_clock_lock`, so none builds from a store that another has since
#: replaced and no kept sample is lost to a race. A writer never changes the dict it finds: it builds a new one and
#: replaces this name in one assignment. A reader takes no lock and takes the name once, so it sees the old store or
#: the new one, never a mix. An origin that the origin cap drops loses its samples: its next claim carries no expiry,
#: and has only the server's own budget, until a response gives it a new sample. That is a loss of protection, not
#: only of precision.
_clock_samples: dict[str, tuple[ClockSample, ...]] = {}


def _record_sample(origin: str, header: str | None, sent: float, received: float) -> None:
    """Keep a sample of a response that carries a valid server time; ignore an absent or malformed one.

    A writer holds `_clock_lock` from its read of the store to its assignment of the replacement, and skips its
    sample when another writer holds it. Responses can be
    recorded in another order than they were received in. The round-trip rule below keeps the same samples either way;
    the window and the caps apply at every write, so after a cap the order can still decide which samples are left.
    The new store holds what a later estimate can still use, counted from this response's receipt:

    - A sample of any origin received more than `SAMPLE_SECONDS` before it is dropped, and so is an origin left with
      none.
    - Of an origin's samples, one stays only when its round trip is shorter than that of every newer one that stays:
      an older sample that is no closer leaves the window first, so it would not be chosen. A newer sample is never
      dropped for an older one.
    - At most the `MAX_SAMPLES` newest of those, and the `MAX_ORIGINS` origins whose newest samples are the newest,
      are kept. An origin that the cap drops loses its samples, so its next claim carries no expiry until a response
      gives it a new one. The round trips of an origin's kept samples rise from the oldest to the newest, so the cap on
      samples drops the shortest one first. That is safe, because every sample's estimate is at or before the
      server's clock: the estimate then comes from a longer round trip, and is earlier by up to the difference.

    The store is replaced, not changed: see `_clock_samples`.
    """
    global _clock_samples
    if header is None:
        return
    try:
        server_ms = epoch_ms(header)
    except ValueError:
        return
    if not _clock_lock.acquire(blocking=False):
        return
    try:
        kept: dict[str, tuple[ClockSample, ...]] = {}
        for name, samples in _clock_samples.items():
            fresh = tuple(sample for sample in samples if received - sample.received <= SAMPLE_SECONDS)
            if fresh:
                kept[name] = fresh
        # This origin's samples from the newest to the oldest. A tie in `received` goes to the shorter round trip.
        newest_first = sorted(
            (*kept.get(origin, ()), ClockSample(server_ms, sent, received)),
            key=lambda sample: (sample.received, sample.sent),
            reverse=True,
        )
        shortest = math.inf
        stays: list[ClockSample] = []
        for sample in newest_first:
            trip = sample.received - sample.sent
            if trip < shortest:
                stays.append(sample)
                shortest = trip
        kept[origin] = tuple(reversed(stays[:MAX_SAMPLES]))
        if len(kept) > MAX_ORIGINS:
            by_newest = sorted(kept.items(), key=lambda item: item[1][-1].received)
            kept = dict(by_newest[-MAX_ORIGINS:])
        _clock_samples = kept
    finally:
        _clock_lock.release()


def server_time_at(origin: str, moment: float) -> int | None:
    """The server's clock, in epoch milliseconds, at the monotonic `moment`; None without a sample.

    The estimate uses the sample with the shortest round trip among the kept ones received in the last
    `SAMPLE_SECONDS`. The server read its clock at some point between the sample's send and its receipt, and the
    estimate counts from the receipt, so it lacks the response's one-way delay and is never later than the server's
    clock: a deadline written with it falls before the client's true one. The time since the sample is counted on the
    client's monotonic clock: a server wall clock that falls behind it after the sample, by a step back or a slower
    rate, loosens the bound by the difference. So does a server process whose clock runs behind that of the process
    that gave the sample, when several answer behind one origin.
    """
    now = time.monotonic()
    fresh = [sample for sample in _clock_samples.get(origin, ()) if now - sample.received <= SAMPLE_SECONDS]
    if not fresh:
        return None
    best = min(fresh, key=lambda sample: sample.received - sample.sent)
    value = best.server_ms + math.floor((moment - best.received) * 1000)
    return value if 0 <= value <= MAX_EPOCH_MS else None


class Client:
    def __init__(
        self,
        server_origin: str,
        token: str,
        *,
        deadline: float | None = None,
        allow_service_http: bool = False,
        addresses: Sequence[Address] = (),
    ):
        validate_origin(server_origin, allow_service_http=allow_service_http)
        token_digest(token)
        self._origin = server_origin
        self._token = token
        # A monotonic timestamp bounding the whole operation, or None for the CLI's signal bound.
        self._deadline = deadline
        # Addresses `resolve_origin` returned earlier. When set, a request connects only to these and resolves
        # nothing; TLS still verifies the origin's host name and the Host header still carries it.
        self._addresses = tuple(addresses)
        # Whole-command response budget, not an unbounded allowance per page.
        self._remaining = 16 * 1024 * 1024

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        key: str | None = None,
        *,
        invalid: str | None = None,
        refused: str | None = None,
    ) -> Any:
        origin = urlsplit(self._origin)
        assert origin.hostname is not None
        connection: http.client.HTTPConnection | None = None
        watchdog: _DeadlineWatchdog | None = None
        submitted = False
        status: int | None = None

        def check() -> float | None:
            """The time left in the whole-operation budget, or None when unbounded."""
            if self._deadline is None:
                return None
            return _time_left(self._deadline)

        # Always an explicit port. Given none, http.client reads a trailing `:<digits>` of the host as one, so an
        # IPv6 literal such as 2001:db8::1:2 would connect to, and verify, a different address. The Host header
        # still omits a default port, as http.client does whenever the port is its default.
        port = origin.port or (443 if origin.scheme == "https" else 80)
        try:
            left = check()
            timeout = 3.0 if left is None else max(0.001, min(3.0, left))
            if origin.scheme == "https":
                # Unlike create_default_context, this does not enable SSLKEYLOGFILE.
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_default_certs()
                connection = http.client.HTTPSConnection(origin.hostname, port, timeout=timeout, context=context)
            else:
                connection = http.client.HTTPConnection(origin.hostname, port, timeout=timeout)
            # http.client's runtime socket-factory seam is private and absent from typeshed. It replaces only how
            # the socket is made: server_hostname and the Host header come from connection.host, the origin's host.
            if self._addresses:
                factory = partial(_connect_pinned, self._addresses, deadline=self._deadline)
                setattr(connection, "_create_connection", factory)
            elif self._deadline is not None:
                setattr(connection, "_create_connection", partial(_connect_before_deadline, deadline=self._deadline))
            connection.connect()
            check()
            # From here on every transport phase is under the absolute deadline,
            # including the blocking header and chunk-framing reads below. Hold
            # the connected socket itself: getresponse() detaches a will-close
            # response by clearing connection.sock, but the response keeps it.
            transport = connection.sock
            if self._deadline is not None and transport is not None:
                watchdog = _DeadlineWatchdog(self._deadline, transport)
            headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
            body = None
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if key is not None:
                headers["Idempotency-Key"] = key
            submitted = method == "POST"
            # No publication starts after the budget has already run out.
            check()
            sent = time.monotonic()
            if (method, path) == _EXPIRING:
                # The client waits for the answer until 3 s after the send (the socket step set below) or until its
                # deadline, whichever comes first. Its own step timeout and deadline end the wait no earlier, but it
                # can wait longer: the step restarts with every read. Without a clock sample the server keeps its own
                # budget alone.
                waits_until = sent + 3.0 if self._deadline is None else min(sent + 3.0, self._deadline)
                expires = server_time_at(self._origin, waits_until)
                if expires is not None:
                    headers[EXPIRES_HEADER] = str(expires)
            connection.request(method, path, body=body, headers=headers)
            left = check()
            if left is not None and connection.sock is not None:
                connection.sock.settimeout(max(0.001, min(3.0, left)))
            response = connection.getresponse()
            _record_sample(self._origin, response.getheader(SERVER_TIME_HEADER), sent, time.monotonic())
            status = response.status
            # Never inspect a redirect destination or relay a credential to it.
            if 300 <= response.status < 400:
                raise ChatError("REQUEST_UNCERTAIN" if submitted else "REDIRECT_REFUSED")
            chunks: list[bytes] = []
            total = 0
            while True:
                # read1 returns after one receive, so the budget is checked between chunks instead
                # of only when a slow-dripping peer finally closes or fills the buffer.
                left = check()
                if left is not None and connection.sock is not None:
                    connection.sock.settimeout(max(0.001, min(3.0, left)))
                chunk = response.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > self._remaining:
                    break
            check()
            if watchdog is not None and watchdog.expired:
                raise ChatError("CLI_INTERRUPTED")
            data = b"".join(chunks)
            self._remaining -= len(data)
            if self._remaining < 0:
                raise ValueError("response too large")
            if response.length not in (None, 0):
                # The peer closed before the declared length: a read failure, not a malformed body.
                raise http.client.IncompleteRead(data, response.length)
            if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("not JSON")
            result = json.loads(data.decode("utf-8"))
            # Decoding and parsing can exhaust the budget after the last read.
            check()
            if not isinstance(result, dict):
                raise ValueError("invalid response object")
            if response.status != 200:
                # Any other complete 2xx is a protocol violation, for a caller that names one (`invalid`).
                if invalid is not None and 200 <= response.status < 300:
                    raise ChatError(invalid)
                error = result.get("error", {})
                code = error.get("code") if isinstance(error, dict) else None
                if isinstance(code, str) and HTTP_ERROR_STATUS.get(code) == response.status:
                    raise ChatError(code)
                if response.status >= 500:
                    raise ChatError(
                        "REQUEST_UNCERTAIN" if submitted else "SERVICE_UNAVAILABLE", unanswered=response.status < 600
                    )
                # A caller that tells refusals from outages (`refused`) reads an unnamed 408 or 429 as an outage.
                if refused is not None and response.status in (408, 429) and not submitted:
                    raise ChatError("SERVICE_UNAVAILABLE")
                raise ChatError("REQUEST_UNCERTAIN" if submitted else "HTTP_REFUSED")
            return result
        except ChatError:
            raise
        except (OSError, http.client.HTTPException, ValueError, RecursionError, KeyboardInterrupt) as error:
            # The watchdog shut the socket down, so this failure is the deadline,
            # not a peer or protocol fault.
            if watchdog is not None and watchdog.expired:
                raise ChatError("CLI_INTERRUPTED") from None
            if self._deadline is not None and time.monotonic() >= self._deadline:
                raise ChatError("CLI_INTERRUPTED") from None
            # A complete 2xx whose body breaks the protocol is not an outage. A caller that tolerates
            # outages names it `invalid`; every other caller keeps the classification below.
            if (
                invalid is not None
                and status is not None
                and 200 <= status < 300
                and isinstance(error, (ValueError, RecursionError))
            ):
                raise ChatError(invalid) from None
            # Likewise a complete 4xx whose body is not this service's envelope, such as a proxy's HTML 403, is a
            # refusal. A caller that must tell refusals from outages names it `refused`. 408 and 429 stay outages.
            if (
                refused is not None
                and status is not None
                and 400 <= status < 500
                and status not in (408, 429)
                and isinstance(error, (ValueError, RecursionError))
            ):
                raise ChatError(refused) from None
            # `unanswered`: the try got no status, or a 5xx. http.client gives the status only once it has read the
            # status line and headers, so no status means the connection failed before then (an OSError, which
            # includes a peer that closed before the status line or reset it inside the headers) or ended before a
            # three-digit status code (a BadStatusLine without a line end). The service sends a status below 500 only
            # once a request is committed or definitely refused, so such a reply is an answer even when its body is
            # cut or breaks the protocol, as is any reply the parser rejects (a bad status line, too many headers).
            # http.client cannot show the end of a header block, a chunked trailer or an unframed body, so the status
            # is the boundary.
            # BadStatusLine carries the line it read (typeshed omits its `line` attribute); a cut one has no newline.
            cut_status = isinstance(error, http.client.BadStatusLine) and not str(error.args[0]).endswith("\n")
            no_status = status is None and (isinstance(error, OSError) or cut_status)
            unanswered = no_status or (status is not None and 500 <= status < 600)
            raise ChatError(
                "REQUEST_UNCERTAIN" if submitted else "TRANSPORT_UNAVAILABLE", unanswered=unanswered
            ) from None
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if connection is not None:
                connection.close()
