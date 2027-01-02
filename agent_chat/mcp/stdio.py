"""The opt-in stdio mode: one pull-only session for an MCP client that has no native adapter.

One owner thread runs one `Adapter` and sends its requests from this process. Only that thread calls the adapter. A
tool handler reads one value that the thread publishes: the path of the live binding file, or the code that says why
there is none. A second thread ends the instance at the stop, because a request can hold the owner thread then.

With `mcpUrl` in its file the process serves no tool itself: `thin` forwards the calls to that shared MCP service,
under a connection key that lives in this process only. So this module imports neither FastMCP nor pydantic.

`ForwardSession` is the other user of `thin`: it joins nothing, and each call names its own session.

Windows has no `poll`, and `select` takes only sockets there, so `serve` and `thin` use neither on it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import select
import signal
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .. import instance_client
from ..adapter import Adapter, AdapterConfig, AdapterOperations
from ..client import Client, Upstream
from ..contract import HARNESS_PATTERN, LEASE_SECONDS, ChatError, HintedError, closed_windows_pipe
from ..instance_client import JoinedInstance
from ..instance_file import InstanceSecret, discard_instance, read_instance
from ..private_files import open_private
from ..protocol import connection_key_digest, validate_origin
from . import INSTRUCTIONS, PULL_INSTRUCTIONS

if TYPE_CHECKING:
    from ..models import Heartbeat

WINDOWS = os.name == "nt"
CONFIG_VARIABLE = "AGENT_CHAT_MCP_STDIO_CONFIG"
MAX_CONFIG_BYTES = 16 * 1024
# The limit of one `end` request, and how long this process waits for its own clean end. It leaves two of the
# 5 seconds in which the process must be gone: on a busy host the exit alone can take more than one. An instance that
# is not ended by then waits for its lease.
STOP_SECONDS = 3.0
# The failures of a heartbeat that do not say that the instance is over. The last one is the request's own deadline.
HEARTBEAT_OUTAGE = frozenset({"TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN", "CLI_INTERRUPTED"})
# The keys of the private file and their types. They follow the records of the integration packages.
_REQUIRED = {"chatEnabled": bool, "serverOrigin": str, "hostToken": str, "harness": str, "directory": str}
_OPTIONAL = {"writes": bool, "mcpUrl": str}


def service_origin(service: str) -> str:
    """The origin of the URL of a shared MCP service; ValueError or ChatError for a URL that is not usable."""
    parts = urlsplit(service)
    origin = f"{parts.scheme}://{parts.netloc}"
    validate_origin(origin)
    if parts.query or parts.fragment:
        raise ValueError("unusable service URL")
    return origin


def load_config(path: str) -> tuple[AdapterConfig, bool, str | None]:
    """The adapter's configuration, whether the write tools are on, and the URL of the shared MCP service. The file
    opens under the rules of the packages' `config-core.js`; every failure is `CONFIG_INVALID` and names neither the
    path nor a value. A file that is not private also has a fixed reason."""
    try:
        if not os.path.isabs(path):
            raise ValueError("relative path")
        with os.fdopen(open_private(path, "CONFIG_INVALID"), "rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError("file too large")
        record = json.loads(raw.decode("utf-8"))
        types = _REQUIRED | _OPTIONAL
        if not isinstance(record, dict) or not set(_REQUIRED) <= set(record) <= set(types):
            raise ValueError("missing or unknown key")
        if any(type(value) is not types[key] or value == "" for key, value in record.items()):
            raise ValueError("wrong value")
        if re.fullmatch(HARNESS_PATTERN, record["harness"]) is None or "\0" in record["directory"]:
            raise ValueError("unusable harness or directory")
        service = record.get("mcpUrl")
        if service is not None:
            service_origin(service)
        return AdapterConfig(
            directory=Path(record["directory"]),
            server_origin=record["serverOrigin"],
            host_token=record["hostToken"],
            python=sys.executable,
            harness=record["harness"],
            enabled=record["chatEnabled"],
            delivery_poll=False,
        ), record.get("writes", False), service
    except HintedError:
        raise
    except (OSError, ValueError, RecursionError, ChatError):
        raise ChatError("CONFIG_INVALID") from None


class _PullOnly:
    """The native half for a client that shows neither its state nor a turn. The poll is off: nothing is delivered."""

    def heartbeat_state(self) -> dict[str, Any]:
        return {"native_state": "unknown", "stopped": False, "plan_mode": False, "wake_ready": False}

    def state(self) -> str | None:
        return "unknown"

    def deliver(self, messages: Sequence[dict[str, Any]], deadline: float) -> tuple[str, str | None]:
        return "deferred", "unknown"

    def context(self, text: str | None) -> None:
        pass


class _SessionOperations:
    """The adapter's requests. It has no `pending`, `claim` or `settle`, because the adapter's poll is off.

    It differs from the adapter's default operations in three ways: a join resolves the server name once for all
    requests of its instance, a short outage of the heartbeat is no failure, and an instance is ended once, by the
    first of a failed request, the adapter's stop and the stop of the process.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._boot: UUID | None = None
        self._confirmed = 0.0
        self._no_wake_ready = False
        # The instance that nobody has ended yet. Two threads can end it, and `pop` gives it to one of them.
        self._live: list[JoinedInstance] = []

    def join_instance(
        self, directory: Path, native_session_id: str, boot_id: UUID, *, deadline: float, **registration: Any
    ) -> JoinedInstance:
        """A failed join ends nothing and keeps its record: the adapter repeats the same boot, which finds an instance
        that the service registered although its answer was lost."""
        if boot_id != self._boot:  # a repeated join does not renew the lease of its first try
            self._boot, self._confirmed = boot_id, time.monotonic()
        instance = instance_client.join_instance(
            directory, native_session_id, boot_id, deadline=deadline, resolve_by=deadline, **registration
        )
        self._live.append(instance)
        return instance

    def heartbeat(
        self, instance: JoinedInstance, state: Heartbeat | dict[str, Any], *, deadline: float
    ) -> dict[str, Any]:
        """An outage renews nothing. It passes only while the lease of the last confirmed heartbeat still runs; after
        that the instance can be over. Any failure that does not pass ends the instance before the adapter sees it."""
        sent = time.monotonic()
        raw = state if isinstance(state, dict) else state.model_dump(exclude_unset=True)
        has_wake = "wake_ready" in raw
        payload = {key: value for key, value in raw.items() if key != "wake_ready"} if (
            self._no_wake_ready and has_wake
        ) else raw
        try:
            try:
                result = instance_client.heartbeat(instance, payload, deadline=deadline)
            except ChatError as error:
                if error.code == "INVALID_REQUEST" and has_wake and not self._no_wake_ready:
                    plain = {key: value for key, value in raw.items() if key != "wake_ready"}
                    result = instance_client.heartbeat(instance, plain, deadline=deadline)
                    self._no_wake_ready = True
                else:
                    raise
        except ChatError as error:
            if error.code in HEARTBEAT_OUTAGE and time.monotonic() - self._confirmed < LEASE_SECONDS:
                return {"refused": error.code}
            self.end_live()
            raise
        self._confirmed = sent
        return result

    def end(self, instance: JoinedInstance, *, deadline: float) -> dict[str, Any]:
        self.end_live()
        return {}

    def end_live(self) -> bool:
        """Remove the record of the live instance and send one `end`. False when there is none, or another thread has
        taken it."""
        try:
            instance = self._live.pop()
        except IndexError:
            return False
        discard_instance(self._directory, instance.binding.boot_id)
        try:
            instance_client.end(instance, deadline=time.monotonic() + STOP_SECONDS)
        except (ChatError, OSError):
            pass  # the server lease ends the instance
        return True


class StdioSession:
    """The one session of this process. Without a usable configuration it starts nothing and sends nothing."""

    instructions = PULL_INSTRUCTIONS

    def __init__(self, path: str | None) -> None:
        self.writes = False
        #: False until a usable file enables chat. A disabled session sends no request.
        self.enabled = False
        #: The shared MCP service that serves the tool calls, and the connection key that they carry. The key stays in
        #: this process: the join gets its digest, and only the request to the service gets the key.
        self.service: str | None = None
        self.key = ""
        self.native_session_id = str(uuid4())
        self._stopping = Event()
        self._owner: Thread | None = None
        self._ender: Thread | None = None
        self._host_token = ""
        self._upstream = Upstream()
        # What tool handlers read: the live binding file, or a code. Only the owner thread replaces it once it runs.
        self._view: Path | str = "BINDING_REQUIRED"
        if not path:
            return
        try:
            config, self.writes, service = load_config(path)
        except ChatError as error:
            self._view = error.code
            if isinstance(error, HintedError):  # on stderr, because stdout carries the protocol
                print(f"sessionyard-mcp: {error.code}: {error.hint}", file=sys.stderr)
            return
        self._host_token = config.host_token
        # Also with chat off, so that the process stays a thin client.
        if service is not None:
            self.service, self.key = service, "ack_" + secrets.token_urlsafe(32)
        if not config.enabled:
            self._view = "INTEGRATION_DISABLED"
            return
        self.enabled = True
        self._view = "NOT_JOINED"
        if service is not None:
            config = replace(config, connection_key_hash=connection_key_digest(self.key))
        operations = _SessionOperations(config.directory)
        self._owner = Thread(target=self._run, args=(config, operations), name="sessionyard-session", daemon=True)
        self._owner.start()
        # It starts now and not in `close`, which can run in a signal handler, where a thread start is not safe.
        self._ender = Thread(target=self._end, args=(operations, self._owner), name="sessionyard-end", daemon=True)
        self._ender.start()

    def binding(self) -> InstanceSecret:
        """The live binding, read from its file at each call, or the code that says why there is none."""
        view = self._view
        if isinstance(view, str):
            raise ChatError(view)
        try:
            return read_instance(view)
        except ChatError as error:
            if error.code != "BINDING_FILE_MISSING":
                raise
            # The end of a failed instance removes the file first; the owner thread then publishes the failure.
            raise ChatError("STALE_INSTANCE") from None

    def client(self) -> Client:
        """The client of one tool call of the full server. Like the CLI, it takes the token from the binding file."""
        from .tools import REQUEST_SECONDS, ToolClient

        binding = self.binding()
        # The service got the host token and the boot identifier at the join, so its answers could reflect them.
        return ToolClient(
            binding.server_origin, binding.token, deadline=time.monotonic() + REQUEST_SECONDS,
            upstream=self._upstream, hidden=(self._host_token, str(binding.boot_id)),
        )

    def hidden(self) -> tuple[str, ...]:
        """What the join gave the SessionYard service, as far as the binding of this moment says."""
        try:
            binding = self.binding()
        except ChatError:
            return (self._host_token,)
        return (self._host_token, str(binding.boot_id), binding.token)

    def redact(self, result: dict[str, Any], earlier: tuple[str, ...] = ()) -> dict[str, Any]:
        """`result` of the shared service without the key, `earlier` and what `hidden` gives now."""
        assert self.service is not None
        return Client(service_origin(self.service), self.key, hidden=(*earlier, *self.hidden())).redact(result)

    def close(self) -> None:
        self._stopping.set()
        if self._ender is not None:
            self._ender.join(STOP_SECONDS)

    def _end(self, operations: _SessionOperations, owner: Thread) -> None:
        """End the instance at the stop, also while a request holds the owner thread. That request ends with the
        process."""
        self._stopping.wait()
        if not operations.end_live():
            owner.join()  # it runs a join, or it already ends the instance

    def _run(self, config: AdapterConfig, operations: _SessionOperations) -> None:
        adapter = Adapter(config, _PullOnly(), operations=cast(AdapterOperations, operations))
        adapter.start(self.native_session_id)
        while True:
            due = adapter.tick()
            binding = adapter.binding()
            if binding is not None:
                self._view = Path(binding["instance_file"])
            else:
                self._view = adapter.failed or adapter.outage or "NOT_JOINED"
            if due is None or self._stopping.wait(max(0.0, due - time.monotonic())):
                break
        adapter.stop()


class ForwardSession:
    """What `thin` needs to forward the calls of every session of one harness process.

    The process joins nothing. The integration package of the harness registers the digest of `key`, and each call
    names its session in the `params._meta` that the harness sets. Without a well-formed key nothing is sent.
    """

    instructions = INSTRUCTIONS
    #: None: `thin` names no session itself, passes `_meta` on and lets the service decide which tools there are.
    native_session_id = None
    writes = True

    def __init__(self, service: str, key: str) -> None:
        self._origin = service_origin(service)
        self.service = service
        self.key = key
        self.enabled = connection_key_digest(key) is not None
        self._upstream = Upstream()

    def binding(self) -> None:
        if not self.enabled:
            raise ChatError("INTEGRATION_DISABLED")

    def hidden(self) -> tuple[str, ...]:
        return ()

    def redact(self, result: dict[str, Any], _earlier: tuple[str, ...] = ()) -> dict[str, Any]:
        return Client(self._origin, self.key).redact(result) if self.enabled else result

    def close(self) -> None:
        pass


def _watch(wire: Any, hung_up: Callable[[], None]) -> None:
    """Call `hung_up` at the first input, error or hang-up that a descriptor of `wire` reports.

    `wire` is a `select.poll`, which Windows does not have. Any other answer, such as POLLNVAL for a device on macOS,
    says nothing about the client and comes again at every call. Its descriptor leaves `wire` and the wait goes on,
    because it also wakes for a signal.
    """
    assert sys.platform != "win32"
    while True:
        for descriptor, event in wire.poll():
            if event & (select.POLLIN | select.POLLERR | select.POLLHUP):
                hung_up()
                return
            wire.unregister(descriptor)


def serve(session: StdioSession | ForwardSession | None = None) -> None:
    """Serve MCP on stdin and stdout until the client closes either or a signal comes, then end the session.

    Without `session` it is the one that the private file of `CONFIG_VARIABLE` describes."""
    session = session or StdioSession(os.environ.get(CONFIG_VARIABLE))

    def stop(_signum: int, _frame: Any) -> None:
        # The thread that reads stdin cannot be interrupted, and a normal exit would wait for it.
        session.close()
        os._exit(0)

    # On Windows stdin is read until EOF, and a failed write ends the process: the thin client at once, and the full
    # server when the thread that reads stdin gets its next line or EOF. There is no other watch there.
    if not WINDOWS:
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        # A failed write cannot end the process while stdin is open, because the thread that reads stdin holds it. So
        # another thread waits for the hang-up, on its own descriptor: the transport points fd 1 at stderr while it
        # serves.
        wire = select.poll()
        # POLLERR and POLLHUP need no mask on Linux. macOS watches a descriptor only for an event of its mask, and
        # POLLHUP alone is enough: poll_nocancel in XNU (bsd/kern/sys_generic.c) registers EVFILT_READ for it.
        # test_mcp_stdio.py closes only stdout, and the CI job `macos` runs that test.
        wire.register(os.dup(sys.stdout.fileno()), select.POLLHUP)
        # The kernel can give a signal to any thread. The handler above needs the main thread, which a signal for
        # another thread does not wake. So the same thread stops the process at the wake-up byte of a signal, too.
        wake_read, wake_write = os.pipe()
        os.set_blocking(wake_write, False)
        signal.set_wakeup_fd(wake_write, warn_on_full_buffer=False)
        wire.register(wake_read, select.POLLIN)
        Thread(target=_watch, args=(wire, lambda: stop(0, None)), name="sessionyard-hang-up", daemon=True).start()
    if session.service is not None:
        from . import thin

        thin.serve(session, lambda: stop(0, None))
        session.close()
        return
    from ..metrics import Metrics
    from .app import create_mcp

    hung_up = False
    try:
        create_mcp(session.client, session.writes, Metrics(), instructions=PULL_INSTRUCTIONS).run(
            transport="stdio", show_banner=False
        )
    except* ConnectionError:  # an answer could not be written, and the thread above has not ended the process yet
        hung_up = True
    except* OSError as failed:
        if failed.subgroup(lambda error: isinstance(error, OSError) and not closed_windows_pipe(error)) is not None:
            raise
        hung_up = True
    finally:
        session.close()
    if hung_up:
        os._exit(0)  # a normal exit would try to write the unsent answer again and could report that failure
