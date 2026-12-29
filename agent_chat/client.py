"""One credential-bound HTTP destination; no redirect, proxy, retry or native delivery."""

from __future__ import annotations

import base64
import codecs
import hashlib
import html
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from .contract import HTTP_ERROR_STATUS, ChatError
from .protocol import NATIVE_SESSION_HEADER, connection_key_digest, token_digest, validate_origin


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
    """Resolve in a private stdlib-only child that is killed at the deadline; an IP literal needs none.

    getaddrinfo has no cancellation API. A child can be killed; abandoning a resolver thread would leave expired work
    behind. The child receives only the destination, never the credential. The kill is followed by a wait of at most
    `_REAP_SECONDS`; a child that is still alive then is abandoned, so one stuck in uninterruptible I/O cannot hold
    the caller past its deadline. The pipe is closed on every path. A caller killed while the lookup is pending leaves
    no process behind for long: the child's own alarm ends it at the deadline, rounded up to a whole second, and on
    Linux it also ends with its parent.

    The start itself can block, when the interpreter's file system stalls inside exec. vfork would suspend the calling
    thread for that time, and no signal handler could run. So on Linux the child starts with fork, and the caller waits
    in a read that its alarm interrupts. Only a caller with such an alarm, as the worker has, is bounded there. That
    child is left behind, and it ends by the rules above when the stall is over.
    """
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if isinstance(literal, ipaddress.IPv4Address):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (hostname, port))]
    if isinstance(literal, ipaddress.IPv6Address) and literal.scope_id is None:
        return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, (hostname, port, 0, 0))]
    left = _time_left(deadline)
    source = (
        (_OWN_DEADLINE if os.name == "posix" else "")
        + (_DIE_WITH_PARENT if sys.platform.startswith("linux") else "")
        + _RESOLVER
    )
    # CPython uses neither vfork nor posix_spawn for a child that sets its group. The group is the one it has already.
    # `subprocess._USE_VFORK` would change the whole process, and Python 3.14 removed it.
    group = os.getegid() if sys.platform.startswith("linux") else None
    # Not a context manager: its exit waits for the child with no bound.
    resolver = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", source, hostname, str(port), str(os.getpid()), repr(left)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        group=group,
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
            last_error = error.with_traceback(None)  # its traceback leads back to this frame and to the caller's
        finally:
            if transport is not None and not connected:
                transport.close()
    if deadline is not None:
        _time_left(deadline)
    try:
        raise last_error
    finally:
        del last_error  # or the error and this frame hold each other, and with them the caller's TLS context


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

    `_resolve` does the lookup. One that fails, lists nothing or does not end before `deadline` is
    `TRANSPORT_UNAVAILABLE`, the code of any other failed connection, so a caller's rejoin policy treats it like one.
    """
    validate_origin(server_origin)
    origin = urlsplit(server_origin)
    hostname = origin.hostname
    assert hostname is not None
    port = origin.port or (443 if origin.scheme == "https" else 80)
    try:
        addresses = tuple(_resolve(hostname, port, deadline=deadline))
    except (ChatError, OSError, ValueError, TypeError):
        # OSError includes the caller's alarm cutting the wait short; `_resolve` kills the child on its way out.
        raise ChatError("TRANSPORT_UNAVAILABLE") from None
    if not addresses:
        raise ChatError("TRANSPORT_UNAVAILABLE")
    return addresses


def _tls_context() -> ssl.SSLContext:
    # Unlike create_default_context, this does not enable SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


#: How long `Upstream` uses the addresses of one lookup for HTTPS. A failed connection, which includes a host with the
#: wrong certificate, ends that time early. One lookup in 30 seconds costs next to nothing, so a longer time would gain
#: nothing.
ADDRESS_SECONDS = 30.0


class _Lookup:
    """One name lookup. A caller that finds it running keeps this object, so a later one cannot change its result."""

    def __init__(self) -> None:
        self.ended = threading.Event()
        #: None: the caller that ran the lookup came to its deadline. Empty: the lookup failed.
        self.addresses: tuple[Address, ...] | None = None
        #: The monotonic time from which a new caller resolves again. A failed connection sets it back to zero.
        self.until = 0.0


class Upstream:
    """What the clients of one long-lived process share: the addresses of a recent lookup, and one TLS context.

    Without it a client starts a resolver child for each request with a deadline, and loads the CA certificates for
    each HTTPS request. Threads can share it. Callers that come together start one lookup and share its result, also a
    failure, and each waits no longer than its own deadline. A later caller uses the addresses again only when `keep`
    allows it. The certificates are read once: a changed CA bundle needs a new process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()  # never held during a lookup
        self._context: ssl.SSLContext | None = None
        self._lookups: dict[tuple[str, int], _Lookup] = {}

    def context(self) -> ssl.SSLContext:
        with self._lock:
            if self._context is None:
                self._context = _tls_context()
            return self._context

    def resolve(self, hostname: str, port: int, deadline: float, *, keep: bool) -> tuple[_Lookup, tuple[Address, ...]]:
        """The lookup of `hostname` and its addresses. `keep` them for later callers only when TLS proves who answers
        there: over plain HTTP a service that took over an old address would get the token."""
        while True:
            with self._lock:
                lookup = self._lookups.get((hostname, port))
                running = lookup is not None and not lookup.ended.is_set()
                if lookup is None or not (running or time.monotonic() < lookup.until):
                    lookup = self._lookups[hostname, port] = _Lookup()
                    own = True
                else:
                    own = False
            if own:
                try:
                    lookup.addresses = tuple(_resolve(hostname, port, deadline=deadline))
                    lookup.until = time.monotonic() + ADDRESS_SECONDS if keep else 0.0
                except (OSError, ValueError):
                    lookup.addresses = ()
                finally:
                    lookup.ended.set()
            elif not lookup.ended.wait(_time_left(deadline)):
                raise ChatError("CLI_INTERRUPTED")
            if lookup.addresses is None:
                continue  # the deadline of the other caller; this one can have more time
            if not lookup.addresses:
                raise OSError("hostname resolution failed")
            return lookup, lookup.addresses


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
            try:
                raise failure
            finally:
                del failure  # the same cycle as in `_connect`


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
            self.cancel()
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
        # The timer's bound method closes a reference cycle that keeps the socket and its TLS context until the cyclic
        # collector runs. Not None: a timer that expires at this moment can still call its function.
        self._timer.function = lambda: None


_REDACTED = "[REDACTED]"
_MAX_DECODE_PASSES = 16
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_JSON_ESC = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')
_JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HTML_ENTITY = re.compile(r"&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]+;)")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")
_HEX_RUN = re.compile(r"[0-9a-fA-F]+")
_WHITESPACE = re.compile(r"\s")
_WS_BYTES = re.compile(rb"\s")
_URL_TOKEN = re.compile(r"%[0-9a-fA-F]{2}|\+")


def _decode_json_escapes(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[tuple[int, int]], bool]:
    if "\\" not in text:
        return text, spans, False
    out, out_spans, pos = [], [], 0
    for m in _JSON_ESC.finditer(text):
        s, e = m.span()
        if s < pos:
            continue
        out.extend(text[pos:s])
        out_spans.extend(spans[pos:s])
        tok = m.group(0)[1:]
        if tok[0] != "u":
            out.append(_JSON_ESCAPES[tok])
        else:
            u = int(tok[1:], 16)
            if 0xD800 <= u <= 0xDBFF and text[e : e + 2] == "\\u" and _HEX_DIGITS.issuperset(text[e + 2 : e + 6]):
                lo = int(text[e + 2 : e + 6], 16) if e + 6 <= len(text) else -1
                if 0xDC00 <= lo <= 0xDFFF:
                    u, e = 0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00), e + 6
            out.append(chr(u))
        out_spans.append((spans[s][0], spans[e - 1][1]))
        pos = e
    return ("".join(out) + text[pos:], out_spans + spans[pos:], True) if pos else (text, spans, False)


def _decode_url(
    text: str, spans: list[tuple[int, int]], *, plus_as_space: bool = False
) -> tuple[str, list[tuple[int, int]], bool]:
    if "%" not in text and (not plus_as_space or "+" not in text):
        return text, spans, False
    out, out_spans = [], []
    decoder, pending, changed, pos = codecs.getincrementaldecoder("utf-8")("replace"), None, False, 0

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            tail = decoder.decode(b"", final=True)
            out.append(tail)
            out_spans.extend([pending] * len(tail))
            pending = None

    for match in _URL_TOKEN.finditer(text):
        start, end, raw = match.start(), match.end(), match.group(0)
        if start > pos:
            flush()
            out.append(text[pos:start])
            out_spans.extend(spans[pos:start])
        if raw == "+":
            flush()
            out.append(" " if plus_as_space else "+")
            out_spans.append(spans[start])
            changed = changed or plus_as_space
        else:
            span = (spans[start][0] if pending is None else pending[0], spans[end - 1][1])
            decoded = decoder.decode(bytes((int(raw[1:], 16),)))
            out.extend(decoded)
            out_spans.extend([span] * len(decoded))
            pending, changed = (None if decoded else span), True
        pos = end
    flush()
    out.append(text[pos:])
    out_spans.extend(spans[pos:])
    return ("".join(out), out_spans, True) if changed else (text, spans, False)


def _decode_html_entities(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[tuple[int, int]], bool]:
    if "&" not in text:
        return text, spans, False
    out, out_spans, changed, pos = [], [], False, 0
    for match in _HTML_ENTITY.finditer(text):
        start, end, raw = match.start(), match.end(), match.group(0)
        decoded = html.unescape(raw)
        out.extend(text[pos:start] + decoded)
        piece = spans[start:end] if decoded == raw else [(spans[start][0], spans[end - 1][1])] * len(decoded)
        out_spans.extend(spans[pos:start] + piece)
        changed, pos = changed or decoded != raw, end
    return ("".join(out) + text[pos:], out_spans + spans[pos:], True) if changed else (text, spans, False)


def _replace_spans(text: str, matches: list[tuple[int, int]]) -> str:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(matches):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts, pos = [], 0
    for start, end in merged:
        parts.extend((text[pos:start], _REDACTED))
        pos = end
    return "".join(parts) + text[pos:]


def _digest(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _mark_unstable_spans(
    cur_text: str, cur_spans: list[tuple[int, int]], cur_next: str,
    next_spans: list[tuple[int, int]], matches: list[tuple[int, int]],
) -> None:
    i = j = end_bound = 0
    while i < len(cur_spans) and j < len(next_spans):
        if cur_spans[i] == next_spans[j] and cur_text[i] == cur_next[j]:
            i, j = i + 1, j + 1
            continue
        left = right = j
        while left > end_bound and not cur_next[left - 1].isspace() and cur_next[left - 1] not in "\"',=":
            left -= 1
        while right + 1 < len(next_spans) and not cur_next[right + 1].isspace() and cur_next[right + 1] not in "\"',=":
            right += 1
        matches.append((next_spans[left][0], next_spans[right][1]))
        limit, end_bound = next_spans[right][1], right + 1
        while i < len(cur_spans) and cur_spans[i][1] <= limit:
            i += 1
        j = end_bound


class _Redactor:
    def __init__(self, secrets: tuple[str, ...]) -> None:
        self._literal = re.compile("|".join(re.escape(v) for v in secrets), re.IGNORECASE)
        compact = sorted({c for v in secrets if len(c := _WHITESPACE.sub("", v)) >= 6}, key=len, reverse=True)
        self._compact_literal = (
            re.compile("|".join(re.escape(v) for v in compact), re.IGNORECASE) if compact else None
        )
        self._has_space_secret = any(" " in v for v in secrets)
        byte_secrets = {
            var.encode("utf-8", errors="surrogatepass")
            for v in secrets if len(v.encode("utf-8", errors="surrogatepass")) >= 4
            for var in (v, v.lower(), v.upper())
        }
        ordered = sorted(byte_secrets, key=len, reverse=True)
        self._bytes = re.compile(b"|".join(re.escape(item) for item in ordered), re.IGNORECASE) if ordered else None
        self._min_b64 = (len(ordered[-1]) * 4 + 2) // 3 if ordered else 0
        self._min_hex = len(ordered[-1]) * 2 if ordered else 0
        self._layer_hint = re.compile(
            rb"%[0-9a-fA-F]{2}|\\[\"\\/bfnrtu]|&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]+;)"
            + rb"|[A-Za-z0-9+/_-]{" + str(self._min_b64).encode() + rb",}"
        ) if ordered else None

    def _scan_bytes(
        self, raw: bytes, spans: list[tuple[int, int]], base: int, end: int, is_b64: bool,
        matches: list[tuple[int, int]], pas: bool, depth: int,
        seen: set[tuple[bool, int, int, bytes]], budget: list[int],
    ) -> None:
        if not raw or self._bytes is None:
            return
        for h in self._bytes.finditer(raw):
            k0, k1 = h.start(), h.end() - 1
            matches.append(
                (spans[base + (k0 // 3) * 4][0], spans[min(end, base + (k1 // 3 + 1) * 4) - 1][1])
                if is_b64 else (spans[base + k0 * 2][0], spans[base + k1 * 2 + 1][1])
            )
        has_ws = bool(_WS_BYTES.search(raw))
        probe = _WS_BYTES.sub(b"", raw) if has_ws else raw
        has_text = b"%" in raw or b"\\" in raw or b"&" in raw or (pas and b"+" in raw)
        has_enc = bool((self._layer_hint and self._layer_hint.search(probe)) or (pas and b"+" in raw))
        plus_hit = self._has_space_secret and not pas and b"+" in raw
        if not has_enc and not plus_hit and not (self._compact_literal is not None and has_ws):
            return
        inner = raw.decode("latin-1")
        root_span = (spans[base][0], spans[end - 1][1])
        if (key := (pas, root_span[0], root_span[1], _digest(inner))) in seen:
            return
        if has_enc and (depth + 1 >= _MAX_DECODE_PASSES or budget[0] <= 0):
            matches.append(root_span)
            return
        seen.add(key)
        budget[0] -= 1
        if is_b64:
            q_end = (len(raw) + 2) // 3 * 4
            quanta = [(spans[base + i][0], spans[min(end, base + i + 4) - 1][1]) for i in range(0, q_end, 4)]
            inner_spans = [item for item in quanta for _ in range(3)][: len(raw)]
        else:
            inner_spans = [(spans[base + k * 2][0], spans[base + k * 2 + 1][1]) for k in range(len(raw))]
        self._scan_view(inner, inner_spans, matches, pas, depth + 1, seen, budget)
        for mode in ((pas,) if has_text else ()) + ((True,) if plus_hit else ()):
            decoded = self._scan_decoded(inner, inner_spans, matches, mode, depth + 1, seen, budget)
            if self._has_space_secret and not mode and not plus_hit and "+" in decoded:
                self._scan_decoded(inner, inner_spans, matches, True, depth + 1, seen, budget)

    def _scan_tokens(
        self, text: str, spans: list[tuple[int, int]], matches: list[tuple[int, int]], pas: bool,
        depth: int, seen: set[tuple[bool, int, int, bytes]], budget: list[int], *, compacted: bool = False,
    ) -> None:
        pat = self._compact_literal if compacted else self._literal
        if pat is not None:
            matches.extend((spans[m.start()][0], spans[m.end() - 1][1]) for m in pat.finditer(text))
        if self._bytes is None:
            return
        for match in _BASE64_RUN.finditer(text):
            run, (start, end) = match.group(0), match.span()
            for offset in (0, 1, 2, 3) if len(run) >= self._min_b64 else ():
                tail = run[offset:].rstrip("=")
                tail = tail[:-1] if len(tail) % 4 == 1 else tail
                if len(tail) < self._min_b64:
                    continue
                norm = tail.replace("-", "+").replace("_", "/")
                try:
                    raw = base64.b64decode(norm + "=" * (-len(norm) % 4), validate=True)
                except ValueError:
                    continue
                self._scan_bytes(raw, spans, start + offset, end, True, matches, pas, depth, seen, budget)
        for match in _HEX_RUN.finditer(text):
            run, (start, end) = match.group(0), match.span()
            for offset in (0, 1) if len(run) >= self._min_hex else ():
                even_len = len(run) - offset - ((len(run) - offset) % 2)
                if even_len >= self._min_hex:
                    raw = bytes.fromhex(run[offset : offset + even_len])
                    self._scan_bytes(raw, spans, start + offset, end, False, matches, pas, depth, seen, budget)

    def _scan_view(
        self, text: str, spans: list[tuple[int, int]], matches: list[tuple[int, int]],
        pas: bool, depth: int, seen: set[tuple[bool, int, int, bytes]], budget: list[int],
    ) -> None:
        self._scan_tokens(text, spans, matches, pas, depth, seen, budget)
        if _WHITESPACE.search(text):
            compact = "".join(ch for ch in text if not ch.isspace())
            if compact:
                compact_spans = [sp for ch, sp in zip(text, spans) if not ch.isspace()]
                self._scan_tokens(compact, compact_spans, matches, pas, depth, seen, budget, compacted=True)

    def _scan_decoded(
        self, text: str, identity: list[tuple[int, int]], matches: list[tuple[int, int]],
        pas: bool, depth: int, seen: set[tuple[bool, int, int, bytes]], budget: list[int],
    ) -> str:
        cur_text, cur_spans = text, identity
        span_key = (cur_spans[0][0], cur_spans[-1][1]) if cur_spans else (-1, -1)
        seen.add((pas, span_key[0], span_key[1], _digest(cur_text)))
        decoders = (_decode_json_escapes, lambda t, s: _decode_url(t, s, plus_as_space=pas), _decode_html_entities)
        for pass_idx in range(_MAX_DECODE_PASSES - depth):
            changed_any = False
            for fn in decoders:
                cur_next, next_spans, changed = fn(cur_text, cur_spans)
                if changed and (key := (pas, span_key[0], span_key[1], _digest(cur_next))) not in seen:
                    seen.add(key)
                    cur_text, cur_spans, changed_any = cur_next, next_spans, True
                    self._scan_view(cur_text, cur_spans, matches, pas, depth + pass_idx + 1, seen, budget)
            if not changed_any:
                return cur_text
        # Fail closed past _MAX_DECODE_PASSES: redact unstable tokens while keeping surrounding text intact.
        for fn in decoders:
            cur_next, next_spans, changed = fn(cur_text, cur_spans)
            if changed:
                _mark_unstable_spans(cur_text, cur_spans, cur_next, next_spans, matches)
        return cur_text

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        matches: list[tuple[int, int]] = []
        identity, seen, budget = [(i, i + 1) for i in range(len(text))], set(), [128]
        self._scan_view(text, identity, matches, False, 0, seen, budget)
        decoded = self._scan_decoded(text, identity, matches, False, 0, seen, budget)
        if self._has_space_secret and ("+" in text or "+" in decoded):
            self._scan_decoded(text, identity, matches, True, 0, seen, budget)
        return _replace_spans(text, matches) if matches else text

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for key, item in value.items():
                new_key = self.redact_text(key) if isinstance(key, str) else key
                if isinstance(key, str) and new_key != key and (new_key in out or new_key in value):
                    idx = 2
                    while f"{new_key}#{idx}" in out or f"{new_key}#{idx}" in value:
                        idx += 1
                    new_key = f"{new_key}#{idx}"
                out[new_key] = self.redact_value(item)
            return out
        if isinstance(value, (list, tuple)):
            items = [self.redact_value(item) for item in value]
            return items if isinstance(value, list) else tuple(items)
        return value


def redact_value(value: Any, secrets: Sequence[str]) -> Any:
    """Return `value` with active credential reflections redacted across nested keys and strings."""
    unique = tuple(sorted({item for item in secrets if item}, key=len, reverse=True))
    return _Redactor(unique).redact_value(value) if unique else value


class Client:
    def __init__(
        self,
        server_origin: str,
        token: str,
        *,
        deadline: float | None = None,
        submit_seconds: float = 0.0,
        allow_service_http: bool = False,
        addresses: Sequence[Address] = (),
        upstream: Upstream | None = None,
        native_session: str | None = None,
        hidden: Sequence[str] = (),
    ):
        validate_origin(server_origin, allow_service_http=allow_service_http)
        if connection_key_digest(token) is None:
            token_digest(token)
        self._origin = server_origin
        self._token = token
        # A monotonic timestamp bounding the whole operation, or None for the CLI's signal bound.
        self._deadline = deadline
        # A request is sent only while this much of the deadline is left once the connection stands.
        self._submit_seconds = submit_seconds
        # Addresses `resolve_origin` returned earlier. When set, a request connects only to these and resolves
        # nothing; TLS still verifies the origin's host name and the Host header still carries it.
        self._addresses = tuple(addresses)
        # Shared with the other clients of the process, and used only with a deadline.
        self._upstream = upstream
        # The percent-encoded native session ID that names one live instance under a connection key.
        self._native_session = native_session
        # Strings that this client never sends and that `redact` removes beside the token.
        self._hidden = tuple(hidden)
        # Whole-command response budget, not an unbounded allowance per page.
        self._remaining = 16 * 1024 * 1024

    def redact(self, result: dict[str, Any]) -> dict[str, Any]:
        """`result` without this client's token and hidden strings. An upstream answer can reflect them in any key or
        value."""
        return redact_value(result, (self._token, *self._hidden))

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        key: str | None = None,
        *,
        invalid: str | None = None,
        refused: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        origin = urlsplit(self._origin)
        assert origin.hostname is not None
        connection: http.client.HTTPConnection | None = None
        watchdog: _DeadlineWatchdog | None = None
        lookup: _Lookup | None = None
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
                if self._upstream is not None and self._deadline is not None:
                    context = self._upstream.context()
                else:
                    context = _tls_context()
                connection = http.client.HTTPSConnection(origin.hostname, port, timeout=timeout, context=context)
            else:
                connection = http.client.HTTPConnection(origin.hostname, port, timeout=timeout)
            # http.client's runtime socket-factory seam is private and absent from typeshed. It replaces only how
            # the socket is made: server_hostname and the Host header come from connection.host, the origin's host.
            if self._addresses:
                factory = partial(_connect_pinned, self._addresses, deadline=self._deadline)
                setattr(connection, "_create_connection", factory)
            elif self._deadline is not None:
                factory = partial(_connect_before_deadline, deadline=self._deadline)
                if self._upstream is not None:
                    keep = origin.scheme == "https"
                    lookup, found = self._upstream.resolve(origin.hostname, port, self._deadline, keep=keep)
                    factory = partial(_connect_pinned, found, deadline=self._deadline)
                setattr(connection, "_create_connection", factory)
            try:
                connection.connect()
            except Exception:
                if lookup is not None:
                    lookup.until = 0.0  # no address accepts a connection, or another host answers there
                raise
            check()
            # From here on every transport phase is under the absolute deadline,
            # including the blocking header and chunk-framing reads below. Hold
            # the connected socket itself: getresponse() detaches a will-close
            # response by clearing connection.sock, but the response keeps it.
            transport = connection.sock
            if self._deadline is not None and transport is not None:
                watchdog = _DeadlineWatchdog(self._deadline, transport)
            headers = {**(headers or {}), "Authorization": "Bearer " + self._token, "Accept": "application/json"}
            if self._native_session is not None:
                headers[NATIVE_SESSION_HEADER] = self._native_session
            body = None
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if key is not None:
                headers["Idempotency-Key"] = key
            # No publication starts after the budget has already run out, or with less left than its caller asks for.
            left = check()
            if left is not None and left < self._submit_seconds:
                raise ChatError("CLI_INTERRUPTED")
            submitted = method == "POST"
            connection.request(method, path, body=body, headers=headers)
            left = check()
            if left is not None and connection.sock is not None:
                connection.sock.settimeout(max(0.001, min(3.0, left)))
            response = connection.getresponse()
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
