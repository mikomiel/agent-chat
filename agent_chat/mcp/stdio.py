"""The opt-in stdio mode: one pull-only session for an MCP client that has no native adapter.

One owner thread runs one `Adapter`, whose requests go to an `agent_chat.instance_worker` child. Only that thread
calls the adapter. A tool handler reads one value that the thread publishes: the path of the live binding file, or the
code that says why there is none.
"""

from __future__ import annotations

import json
import os
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from ..adapter import Adapter, AdapterConfig, AdapterOperations
from ..client import Client, Upstream
from ..instance_client import JoinedInstance
from ..instance_file import read_instance
from ..metrics import Metrics
from ..models import LEASE_SECONDS, ChatError, Harness, Heartbeat
from .app import INSTRUCTIONS, create_mcp
from .tools import REQUEST_SECONDS, ToolClient

CONFIG_VARIABLE = "AGENT_CHAT_MCP_STDIO_CONFIG"
MAX_CONFIG_BYTES = 16 * 1024
# How long a worker whose stdin is closed may take to end its instance before it is killed.
WORKER_CLOSE_SECONDS = 5.0
# How long this process waits for its own clean end. A worker that is still busy then finishes on its own, because its
# stdin closes with this process.
STOP_SECONDS = 5.0
PULL_INSTRUCTIONS = (
    f"{INSTRUCTIONS} Nothing is delivered to this session: `pending` in status counts the messages addressed to it "
    "that wait, and history reads them."
)


class _Record(BaseModel):
    """The private file. Its keys follow the records of the integration packages."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    chatEnabled: bool
    serverOrigin: str = Field(min_length=1)
    hostToken: str = Field(min_length=1, repr=False)
    harness: Harness
    directory: Path
    writes: bool = False


def load_config(path: str) -> tuple[AdapterConfig, bool]:
    """The adapter's configuration, and whether the write tools are on. The file opens under the rules of the
    packages' `config-core.js`; every failure is `CONFIG_INVALID` and names neither the path nor a value."""
    try:
        if not os.path.isabs(path):
            raise ValueError("relative path")
        # O_NONBLOCK keeps a FIFO from blocking the start before the check below refuses it.
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("unsafe file")
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError("file too large")
        record = _Record.model_validate_json(raw)
        if "\0" in str(record.directory):
            raise ValueError("unusable directory")
        return AdapterConfig(
            directory=record.directory,
            server_origin=record.serverOrigin,
            host_token=record.hostToken,
            python=sys.executable,
            harness=record.harness,
            enabled=record.chatEnabled,
            delivery_poll=False,
        ), record.writes
    except (OSError, ValueError):
        raise ChatError("CONFIG_INVALID") from None


class _PullOnly:
    """The native half for a client that shows neither its state nor a turn. The poll is off: nothing is delivered."""

    def heartbeat_state(self) -> Heartbeat:
        return Heartbeat(native_state="unknown", stopped=False, plan_mode=False)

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
        harness: str, enabled: bool, deadline: float, connection_key_hash: None = None,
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
        )
        return JoinedInstance(
            read_instance(directory / f"{boot_id}.json"),  # the answer carries no token
            UUID(joined["session_id"]), UUID(joined["instance_id"]), UUID(joined["room_id"]),
            joined["host"], joined["harness"],
        )

    def heartbeat(self, instance: JoinedInstance, state: Heartbeat, *, deadline: float) -> dict[str, Any]:
        """A heartbeat that the worker answers `refused` renewed nothing. It passes only while the lease of the last
        confirmed one still runs; after that the instance can be over, and the outage is a failure."""
        sent = time.monotonic()
        result = self._ask("heartbeat", deadline, state=state.model_dump(mode="json", exclude_unset=True))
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

    def __init__(self, path: str | None) -> None:
        self.writes = False
        self._stopping = Event()
        self._owner: Thread | None = None
        self._host_token = ""
        self._upstream = Upstream()
        # What tool handlers read: the live binding file, or a code. Only the owner thread replaces it once it runs.
        self._view: Path | str = "BINDING_REQUIRED"
        if not path:
            return
        try:
            config, self.writes = load_config(path)
        except ChatError as error:
            self._view = error.code
            return
        if not config.enabled:
            self._view = "INTEGRATION_DISABLED"
            return
        self._view = "NOT_JOINED"
        self._host_token = config.host_token
        self._owner = Thread(target=self._run, args=(config,), name="agent-chat-session", daemon=True)
        self._owner.start()

    def client(self) -> Client:
        """The client of one tool call. Like the CLI, it reads the token from the binding file at each call."""
        view = self._view
        if isinstance(view, str):
            raise ChatError(view)
        try:
            binding = read_instance(view)
        except ChatError as error:
            if error.code != "BINDING_FILE_MISSING":
                raise
            # A worker that ends removes the file first; the owner thread publishes the failure once it has exited.
            raise ChatError("STALE_INSTANCE") from None
        # The service got the host token and the boot identifier at the join, so its answers could reflect them.
        return ToolClient(
            binding.server_origin, binding.token, deadline=time.monotonic() + REQUEST_SECONDS,
            upstream=self._upstream, hidden=(self._host_token, str(binding.boot_id)),
        )

    def close(self) -> None:
        self._stopping.set()
        if self._owner is not None:
            self._owner.join(STOP_SECONDS)

    def _run(self, config: AdapterConfig) -> None:
        operations = _WorkerOperations()
        adapter = Adapter(config, _PullOnly(), operations=cast(AdapterOperations, operations))
        adapter.start(str(uuid4()))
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


def serve() -> None:
    """Serve MCP on stdin and stdout until the client closes either or a signal comes, then end the session."""
    session = StdioSession(os.environ.get(CONFIG_VARIABLE))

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
