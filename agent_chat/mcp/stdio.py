"""The opt-in stdio mode: one pull-only session for an MCP client that has no native adapter.

One owner thread runs one `Adapter`, whose requests go to an `agent_chat.instance_worker` child. Only that thread
calls the adapter. A tool handler reads one value that the thread publishes: the path of the live binding file, or the
code that says why there is none.

With `mcpUrl` in its file the process serves no tool itself: `thin` forwards the calls to that shared MCP service,
under a connection key that lives in this process only. So this module imports neither FastMCP nor pydantic.

`ForwardSession` is the other user of `thin`: it joins nothing, and each call names its own session.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from ..adapter import Adapter, AdapterConfig, AdapterOperations
from ..client import Client, Upstream
from ..contract import HARNESS_PATTERN, LEASE_SECONDS, ChatError
from ..instance_client import JoinedInstance
from ..instance_file import InstanceSecret, read_instance
from ..protocol import connection_key_digest, validate_origin
from . import INSTRUCTIONS, PULL_INSTRUCTIONS

if TYPE_CHECKING:
    from ..models import Heartbeat

CONFIG_VARIABLE = "AGENT_CHAT_MCP_STDIO_CONFIG"
MAX_CONFIG_BYTES = 16 * 1024
# How long a worker whose stdin is closed may take to end its instance before it is killed.
WORKER_CLOSE_SECONDS = 5.0
# How long this process waits for its own clean end. A worker that is still busy then finishes on its own, because its
# stdin closes with this process.
STOP_SECONDS = 5.0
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
    path nor a value."""
    try:
        if not os.path.isabs(path):
            raise ValueError("relative path")
        # O_NONBLOCK keeps a FIFO from blocking the start before the check below refuses it.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                raise ValueError("unsafe file")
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
    except (OSError, ValueError, RecursionError, ChatError):
        raise ChatError("CONFIG_INVALID") from None


class _PullOnly:
    """The native half for a client that shows neither its state nor a turn. The poll is off: nothing is delivered."""

    def heartbeat_state(self) -> dict[str, Any]:
        return {"native_state": "unknown", "stopped": False, "plan_mode": False}

    def state(self) -> str | None:
        return "unknown"

    def deliver(self, messages: Sequence[dict[str, Any]], deadline: float) -> tuple[str, str | None]:
        return "deferred", "unknown"

    def context(self, text: str | None) -> None:
        pass


class _WorkerOperations:
    """The adapter's requests, sent to one worker process at a time.

    It has no `pending`, `claim` or `settle`, because the adapter's poll is off.

    Every failed request ends its worker, and waits for that, before the adapter plans the next join. So two workers
    of the session never overlap. The worker removes the binding file of an instance that it ends, and the adapter
    reads that file to choose between the same boot and a new one, so it must not read it earlier.
    """

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._sequence = 0
        self._boot: UUID | None = None
        self._confirmed = 0.0

    def join_instance(
        self, directory: Path, native_session_id: str, boot_id: UUID, *, server_origin: str, host_token: str,
        harness: str, enabled: bool, deadline: float, connection_key_hash: str | None = None,
    ) -> JoinedInstance:
        if boot_id != self._boot:  # a repeated join does not renew the lease of its first try
            self._boot, self._confirmed = boot_id, time.monotonic()
        # As in the packages, the worker gets an empty environment. An OSError here, such as a missing directory, goes
        # to the adapter, which reports BINDING_FILE_UNSAFE.
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-m", "agent_chat.instance_worker"],
            cwd=directory, env={}, bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self._sequence = 0
        joined = self._ask(
            "join", deadline, enabled=enabled, directory=str(directory), native_session_id=native_session_id,
            boot_id=str(boot_id), server_origin=server_origin, host_token=host_token, harness=harness,
            **({} if connection_key_hash is None else {"connection_key_hash": connection_key_hash}),
        )
        return JoinedInstance(
            read_instance(directory / f"{boot_id}.json"),  # the answer carries no token
            UUID(joined["session_id"]), UUID(joined["instance_id"]), UUID(joined["room_id"]),
            joined["host"], joined["harness"],
        )

    def heartbeat(
        self, instance: JoinedInstance, state: Heartbeat | dict[str, Any], *, deadline: float
    ) -> dict[str, Any]:
        """A heartbeat that the worker answers `refused` renewed nothing. It passes only while the lease of the last
        confirmed one still runs; after that the instance can be over, and the outage is a failure."""
        sent = time.monotonic()
        sent_state = state if isinstance(state, dict) else state.model_dump(mode="json", exclude_unset=True)
        result = self._ask("heartbeat", deadline, state=sent_state)
        if "refused" not in result:
            self._confirmed = sent
        elif time.monotonic() - self._confirmed >= LEASE_SECONDS:
            self.close()
            raise ChatError(result["refused"])
        return result

    def end(self, instance: JoinedInstance, *, deadline: float) -> dict[str, Any]:
        return self._ask("end", deadline)

    def close(self) -> None:
        """Close the worker's stdin, which ends its instance, and wait until it has exited."""
        process, self._process = self._process, None
        if process is None:
            return
        assert process.stdin is not None and process.stdout is not None
        process.stdin.close()
        try:
            process.wait(WORKER_CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()

    def _ask(self, operation: str, deadline: float, **fields: Any) -> dict[str, Any]:
        try:
            answer = self._exchange({"id": self._sequence, "op": operation, **fields}, deadline)
        except (OSError, ValueError):  # no answer in time, or a worker that died: the request may have been sent
            answer = {"error": {"code": "REQUEST_UNCERTAIN"}}
        if "error" in answer:
            self.close()
            raise ChatError(answer["error"]["code"])
        self._sequence += 1
        return answer["result"]

    def _exchange(self, frame: dict[str, Any], deadline: float) -> dict[str, Any]:
        """One frame and its one-line answer."""
        process = self._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        line = b""
        while not line.endswith(b"\n"):
            if not select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))[0]:
                raise TimeoutError
            chunk = process.stdout.read(65536)
            if not chunk:
                raise ConnectionError
            line += chunk
        return json.loads(line)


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
        self._owner = Thread(target=self._run, args=(config,), name="agent-chat-session", daemon=True)
        self._owner.start()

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
            # A worker that ends removes the file first; the owner thread publishes the failure once it has exited.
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
        """What the join gave the Agent Chat service, as far as the binding of this moment says."""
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
        if self._owner is not None:
            self._owner.join(STOP_SECONDS)

    def _run(self, config: AdapterConfig) -> None:
        operations = _WorkerOperations()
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
        operations.close()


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


def serve(session: StdioSession | ForwardSession | None = None) -> None:
    """Serve MCP on stdin and stdout until the client closes either or a signal comes, then end the session.

    Without `session` it is the one that the private file of `CONFIG_VARIABLE` describes."""
    session = session or StdioSession(os.environ.get(CONFIG_VARIABLE))

    def stop(_signum: int, _frame: Any) -> None:
        # The thread that reads stdin cannot be interrupted, and a normal exit would wait for it.
        session.close()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # A failed write cannot end the process while stdin is open, because the thread that reads stdin holds it. So
    # another thread waits for the hang-up, on its own descriptor: the transport points fd 1 at stderr while it serves.
    wire = select.poll()
    wire.register(os.dup(sys.stdout.fileno()), 0)

    def stop_at_hang_up() -> None:
        if any(event & (select.POLLERR | select.POLLHUP) for _fd, event in wire.poll()):
            stop(0, None)

    Thread(target=stop_at_hang_up, name="agent-chat-hang-up", daemon=True).start()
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
    finally:
        session.close()
    if hung_up:
        os._exit(0)  # a normal exit would try to write the unsent answer again and could report that failure
