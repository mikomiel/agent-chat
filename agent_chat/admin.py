"""Server launcher and administration: `python -m agent_chat.admin <subcommand> --config PATH`.

Every expected failure prints one `sessionyard-admin: <CODE>` line to stderr and exits nonzero
(2 for configuration or usage, 1 for operational). A `migrate` that applies waits for a database that does not
answer, and prints one `sessionyard-admin: WAITING_FOR_DATABASE (attempt N)` line per retry before that line.
Nothing here prints a DSN, token, digest, message body or raw database exception text. The DSN comes only from the
systemd credential named by the configuration; there is no argv or environment fallback.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from time import monotonic, sleep
from typing import Any, LiteralString, TextIO
from uuid import UUID, uuid4, uuid5

import psycopg
import psycopg.errors
import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import deliveries, events, retention
from .api import create_app
from .config_file import parse_config
from .models import (
    HARNESS_PATTERN,
    MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    REPOSITORY_PATTERN,
    ROOM_SLUG_PATTERN,
    ChatError,
    RoomCreation,
    RoomRoute,
    repository_slug,
)
from .protocol import token_digest, validate_origin
from .storage import (
    DEFAULT_POOL_MAX_SIZE,
    LOCK_TIMEOUT_MS,
    BoundedConnection,
    connect,
    migrate,
    review_digest,
    review_lines,
    wrong_encoding,
)

PROGRAM = "sessionyard-admin"
USAGE_EXIT = 2
OPERATIONAL_EXIT = 1
MAX_CONFIG_BYTES = 65536
MAX_CREDENTIAL_BYTES = 4096
# Seconds uvicorn waits for open connections after SIGTERM before it cancels them. Its listener is already closed
# for that whole wait, so the wait is the restart outage. Without a limit one open `/v1/events` stream, which
# ignores shutdown for the rest of its 60 s lifetime, kept the listener closed for up to a minute. A client
# heartbeats every 30 s against a 90 s lease and lapses only when two consecutive beats fail, so an outage under
# 30 s lapses no lease: this limit plus about 2 s of start-up stays well below it. It is twice the 5 s statement
# limit of `storage.connect`, so a request cut at the deadline is the rare case. A cut stream reconnects with its
# last event id.
GRACEFUL_SHUTDOWN_SECONDS = 10

# An applying `migrate` waits for a database that does not answer yet, for example one that starts after the migrate
# unit at boot. The budget is wall-clock seconds from the first attempt. One attempt can take longer than the 3 s
# connect timeout, which `storage.connect` applies per address while name resolution has no bound of its own, so a
# retry starts only when an attempt as long as the last one still ends inside the budget. It is a constant, not a
# configuration field, because the migrate unit's TimeoutStartSec must stay above it (`tests/test_deploy.py` pins
# that) and the three deployment guides state it as 5 minutes. The delay between attempts doubles from the first
# value up to the limit.
MIGRATE_WAIT_SECONDS = 300
MIGRATE_RETRY_FIRST_SECONDS = 1.0
MIGRATE_RETRY_LIMIT_SECONDS = 10.0

# The statement limit of an applying `migrate`. An index build or a table rewrite on a large history outlasts the
# request limit of `storage.connect`. The lock limit stays the request one, so a migration does not queue behind a
# held lock and block later requests. The migrate unit's TimeoutStartSec must leave room for one statement of this
# length after the wait above (`tests/test_deploy.py` pins that), and docs/self-hosting.md states it as 10 minutes.
MIGRATE_STATEMENT_TIMEOUT_MS = 600_000

# The schema stores no principal name, so a name maps to the deterministic id uuid5(PRINCIPAL_NAMESPACE, name).
# The primary key then backs the name's uniqueness. NEVER change this constant: every provisioned id would move
# and `revoke --name` would stop finding the principals this tool created.
PRINCIPAL_NAMESPACE = UUID("6b5a50e4-028b-4409-874a-46b9e4a3b372")
# Serializes principal provisioning and `room ensure` across processes. Distinct from storage.migrate's key
# (617204831095).
PRINCIPAL_LOCK = 617204831096
NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
HOST_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
HOMELAB_ROOM = "homelab"
REVIEWED_PATTERN = re.compile(r"[0-9a-f]{64}")
_RECONCILE_BATCH_SIZE = 100


class _ListenerErrorFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn logs the bind OSError before exiting; _serve emits the fixed code.
        return not isinstance(record.msg, OSError)


# systemd (SyslogLevelPrefix=yes) turns a leading `<N>` on a stderr line into the journal PRIORITY. Python's
# levels map onto syslog's; every line of a multi-line record carries the prefix, so a traceback keeps its level.
_SYSLOG_PRIORITY = (
    (logging.CRITICAL, 2),
    (logging.ERROR, 3),
    (logging.WARNING, 4),
    (logging.INFO, 6),
    (logging.NOTSET, 7),
)


class _JournalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        priority = next(value for level, value in _SYSLOG_PRIORITY if record.levelno >= level)
        return "\n".join(f"<{priority}>{line}" for line in super().format(record).splitlines())


# Stderr only, no uvicorn.access handler: access lines would carry raw request URLs.
LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"()": _JournalFormatter, "format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "filters": {"listener_errors": {"()": _ListenerErrorFilter}},
    "handlers": {"stderr": {"class": "logging.StreamHandler", "stream": "ext://sys.stderr", "formatter": "plain"}},
    "loggers": {
        "uvicorn": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO", "filters": ["listener_errors"]},
        "uvicorn.access": {"handlers": [], "level": "CRITICAL", "propagate": False},
        "agent_chat.api": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
    },
}

# `LOG_CONFIG` with the stock formatter, for stderr that is not the journal stream. `_serve` picks between the two.
PLAIN_LOG_CONFIG: dict[str, Any] = {
    **LOG_CONFIG,
    "formatters": {
        "plain": {key: value for key, value in LOG_CONFIG["formatters"]["plain"].items() if key != "()"},
    },
}


def _on_journal_stream(stderr: TextIO, environ: Mapping[str, str]) -> bool:
    # systemd names the journal stream it connected in JOURNAL_STREAM; matching it to stderr keeps the priority
    # prefix out of a terminal, a pipe, a container log and a captured stream, where it would be noise.
    try:
        status = os.fstat(stderr.fileno())
        return environ.get("JOURNAL_STREAM") == f"{status.st_dev}:{status.st_ino}"
    except (OSError, ValueError):
        return False


def _diagnose(stderr: TextIO, environ: Mapping[str, str], text: str, priority: int = 3) -> None:
    # Uvicorn's formatter is installed only once it runs, so a failure before that (and every prune or migrate
    # failure) prefixes its own line.
    print(f"<{priority}>{text}" if _on_journal_stream(stderr, environ) else text, file=stderr)


class AdminError(Exception):
    """An expected failure: a fixed code, never a message that could carry a secret."""

    def __init__(self, code: str, status: int = USAGE_EXIT, hint: str | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.hint = hint


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    bind_host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1024, le=65535)
    public_origin: str | None = None
    enabled: bool = False
    delivery_enabled: bool = False
    max_live_instances_per_principal: int = Field(default=MAX_LIVE_INSTANCES_PER_PRINCIPAL, ge=1, le=256)
    pool_max_size: int = Field(default=DEFAULT_POOL_MAX_SIZE, ge=4, le=64)
    dsn_credential: str = Field(default="agent-chat-dsn", max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    room_routes: dict[str, RoomRoute] = Field(default_factory=dict)

    @field_validator("room_routes")
    @classmethod
    def valid_room_routes(cls, value: dict[str, RoomRoute]) -> dict[str, RoomRoute]:
        for slug in value:
            if re.fullmatch(ROOM_SLUG_PATTERN, slug) is None:
                raise ValueError("keys must be valid room slugs")
            if slug == HOMELAB_ROOM:
                raise ValueError("cannot route homelab")
        return value

    @field_validator("public_origin")
    @classmethod
    def canonical_https_origin(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                validate_origin(value, https_only=True)
            except ChatError:
                raise ValueError("public_origin must be a canonical HTTPS origin") from None
        return value


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse messages quote the offending argument; none is echoed.
        raise AdminError("USAGE", USAGE_EXIT, "see --help")


def _reviewed_digest(value: str) -> str:
    if REVIEWED_PATTERN.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("not a sha256 digest")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m agent_chat.admin", description="SessionYard server launcher and administration.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("serve", "Run the HTTP server. Inert unless the configuration sets enabled=true."),
        (
            "migrate",
            "Apply the schema migrations; idempotent. An apply waits for an unreachable database. --check applies "
            "nothing, lists the pending ones and does not wait; --reviewed refuses to apply any other pending set.",
        ),
        ("prune", "Run bounded retention batches."),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
        if name == "migrate":
            command.add_argument(
                "--check",
                action="store_true",
                help="run no DDL: print pending=<n>, one line per pending file and reviewed=<sha256>",
            )
            command.add_argument(
                "--reviewed",
                type=_reviewed_digest,
                metavar="SHA256",
                help="the reviewed=<sha256> of --check; under the migration lock, run nothing (REVIEW_MISMATCH) "
                "unless the pending set has this digest",
            )
        if name == "prune":
            command.add_argument("--limit", type=int, default=100, help="rows per batch, 1-1000 (default 100)")
            command.add_argument("--max-batches", type=int, default=50, help="batch bound, at least 1 (default 50)")
    principal = commands.add_parser("principal", help="Provision, list or revoke a principal.")
    actions = principal.add_subparsers(dest="action", required=True)
    ensure = actions.add_parser(
        "ensure",
        help="Create or update a principal; the raw token is read from stdin.",
        description="Create, rotate or restore a principal. The raw token (64 lowercase hex characters) is read "
        "from stdin only. Rotating or restoring a principal ends its browser sessions. Rotating an active agent token "
        "keeps its running instances live; clearing revocation on a revoked agent principal (same token or new) ends "
        "any unended instances so re-registration is required.",
    )
    ensure.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
    ensure.add_argument("--name", required=True, help="principal name; maps to a deterministic id")
    ensure.add_argument("--kind", required=True, choices=("operator", "agent", "producer", "viewer"))
    ensure.add_argument("--host", help="agent or producer host")
    ensure.add_argument("--harness", help="agent harness name (agent only)")
    ensure.add_argument("--producer", help="producer namespace (producer only)")
    ensure.add_argument(
        "--room", action="append", type=UUID, default=[], help="existing room UUID; repeat for viewer grants"
    )
    ensure.add_argument("--json", action="store_true", help="Return principal_id, room_id(s) and outcome as JSON")
    revoke = actions.add_parser(
        "revoke",
        help="Revoke a principal by name or UUID and end its active instances.",
        description="Revoke a principal without deleting its history. Ends active instances and browser sessions; "
        "restoring later requires re-registration. Use --name for principals created by `principal ensure`, or "
        "--id with a UUID printed by `principal list`.",
    )
    revoke.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
    revoke_target = revoke.add_mutually_exclusive_group(required=True)
    revoke_target.add_argument("--name", help="principal name passed to `principal ensure`")
    revoke_target.add_argument(
        "--id", dest="principal_id", type=UUID, help="principal UUID as printed by `principal list`"
    )
    listing = actions.add_parser(
        "list",
        help="List the principals, also the revoked ones.",
        description="Print one line per principal: id, kind, host, harness, producer, active or revoked, and the "
        "slugs of its rooms. A missing value is -. Names are not stored: the id is derived from the name.",
    )
    listing.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
    room = commands.add_parser("room", help="Open a repository's room, or list the rooms.")
    room_actions = room.add_subparsers(dest="action", required=True)
    listing = room_actions.add_parser(
        "list",
        help="List the rooms.",
        description="Print one line per room: slug, id, the number of principals that are not revoked and have a "
        "grant, and the label as a JSON string.",
    )
    listing.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
    room_ensure = room_actions.add_parser(
        "ensure",
        help="Open a repository or named room to every operator and agent principal.",
        description="Create the room for a repository name or explicit slug, or use the existing room of that slug "
        "with its retained history, and grant it to every operator and agent principal that is not revoked. Repeat "
        "it after adding a principal.",
    )
    room_ensure.add_argument("--config", required=True, metavar="PATH", help="JSON configuration file")
    target = room_ensure.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--repository",
        metavar="OWNER/NAME",
        help="the slug ignores owner/group prefix; separator-equivalent names share one room (use --slug with "
        "room_routes to separate them)",
    )
    target.add_argument("--slug", metavar="SLUG", help="explicit room slug; refuses homelab")
    room_ensure.add_argument("--label", metavar="LABEL", help="display label (only with --slug; defaults to SLUG)")
    return parser


def _read_regular(path: str | Path, limit: int) -> bytes:
    # O_NONBLOCK avoids blocking on a FIFO before fstat rejects it. Do not require st_uid == geteuid() because
    # production runs as an unprivileged service user reading root-owned 0640 server.json and systemd credentials.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("not a regular file")
        return handle.read(limit + 1)


def load_config(path: str) -> Config:
    try:
        raw = _read_regular(path, MAX_CONFIG_BYTES)
    except OSError:
        raise AdminError("CONFIG_UNREADABLE") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise AdminError("CONFIG_INVALID", hint=f"the file is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        return parse_config(Config, raw)
    except ValueError as error:  # the text names fields and rules, never a value
        raise AdminError("CONFIG_INVALID", hint=str(error)) from None


def read_dsn(config: Config, environ: Mapping[str, str]) -> str:
    directory = environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise AdminError("CREDENTIALS_DIRECTORY_MISSING")
    try:
        raw = _read_regular(Path(directory) / config.dsn_credential, MAX_CREDENTIAL_BYTES)
        value = raw.decode("utf-8")
    except (OSError, ValueError):
        raise AdminError("DSN_CREDENTIAL_UNREADABLE") from None
    if len(raw) > MAX_CREDENTIAL_BYTES:
        raise AdminError("DSN_CREDENTIAL_UNREADABLE")
    value = value.rstrip("\r\n")
    if not value:
        raise AdminError("DSN_CREDENTIAL_UNREADABLE")
    return value


def _serve(config: Config, environ: Mapping[str, str], stderr: TextIO) -> int:
    if not config.enabled:
        # A deployed unit stays inert until inventory enables it: no DSN read, no listener.
        _diagnose(stderr, environ, f"{PROGRAM}: DISABLED", 6)
        return 0
    dsn = read_dsn(config, environ)
    # No database connection here: create_app connects per request, so liveness survives a database outage.
    app = create_app(
        dsn,
        enabled=True,
        public_origin=config.public_origin,
        delivery_enabled=config.delivery_enabled,
        max_live_instances_per_principal=config.max_live_instances_per_principal,
        pool_max_size=config.pool_max_size,
        room_routes=config.room_routes,
    )
    # proxy_headers=False is deliberate. Origin and CSRF checks compare against the configured public_origin
    # (RequestBoundary) and the login limit is global (browser.login, table agent_chat.login_guard), so no client
    # IP or forwarded header is trusted.
    try:
        uvicorn.run(
            app,
            host=config.bind_host,
            port=config.port,
            access_log=False,
            proxy_headers=False,
            server_header=False,
            log_config=LOG_CONFIG if _on_journal_stream(stderr, environ) else PLAIN_LOG_CONFIG,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        )
    except (OSError, SystemExit) as error:
        if isinstance(error, SystemExit) and error.code in (None, 0):
            return 0
        raise AdminError("LISTENER_UNAVAILABLE", OPERATIONAL_EXIT) from None
    return 0


def _connect_when_reachable(
    dsn: str, environ: Mapping[str, str], stderr: TextIO
) -> BoundedConnection:
    """`connect`, retried while the database refuses it, for at most `MIGRATE_WAIT_SECONDS`.

    Only the connect is retried. It has run no statement, so a retry cannot repeat or half-apply a migration. Whatever
    fails after it (a lock timeout, a connection lost mid-apply) is outside this loop and ends the run as before.
    `psycopg.OperationalError` is what `connect` raises for an unreachable server, a server that is starting up and a
    rejected login. Those are not told apart, because the code never reads libpq's text, so a wrong password waits out
    the whole budget. A DSN that libpq cannot parse raises another class and fails at once. When the budget is spent,
    the last attempt's error propagates and the caller reports `DATABASE_UNAVAILABLE` as after a single attempt. A
    budget of 0 is that single attempt: no retry line and no sleep.
    """
    deadline = monotonic() + MIGRATE_WAIT_SECONDS
    delay = MIGRATE_RETRY_FIRST_SECONDS
    attempt = 1
    while True:
        started = monotonic()
        try:
            return connect(dsn)
        except psycopg.OperationalError:
            took = monotonic() - started
            remaining = deadline - monotonic()
            # Retry only if an attempt as long as this one still ends inside the budget: a DSN with many addresses
            # or a slow name lookup ends the wait early instead of overrunning it.
            if remaining <= took:
                raise
        # N is the number of attempts made. The line carries no host, user or error: libpq's text can hold them.
        _diagnose(stderr, environ, f"{PROGRAM}: WAITING_FOR_DATABASE (attempt {attempt})", 6)
        sleep(min(delay, remaining - took))
        delay = min(delay * 2, MIGRATE_RETRY_LIMIT_SECONDS)
        attempt += 1


def _migrate(
    config: Config,
    environ: Mapping[str, str],
    stdout: TextIO,
    stderr: TextIO,
    *,
    check: bool = False,
    reviewed: str | None = None,
) -> int:
    dsn = read_dsn(config, environ)
    # An apply waits for a database that is not up yet. `--check` is an inspection and fails at once.
    connection = connect(dsn) if check else _connect_when_reachable(dsn, environ, stderr)
    with connection as db:
        _require_utf8(db)
        if not check:
            db.set_limits(LOCK_TIMEOUT_MS, MIGRATE_STATEMENT_TIMEOUT_MS)
        try:
            pending = migrate(db, check=check, reviewed=reviewed)
        except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable) as error:
            if check:
                raise
            # `migrate` is one transaction, so the timeout rolled back every pending file.
            hint = "lock wait" if isinstance(error, psycopg.errors.LockNotAvailable) else "statement"
            raise AdminError("MIGRATE_TIMEOUT", OPERATIONAL_EXIT, hint) from None
        if check:
            # The printed lines and the reviewed digest come from the same list, in the printed order. With
            # nothing pending there is nothing to review, so no `reviewed=` line is printed.
            print(f"pending={len(pending)}", file=stdout)
            for line in review_lines(pending):
                print(line, file=stdout)
            if pending:
                print(f"reviewed={review_digest(pending)}", file=stdout)
            return 0
        after = _applied_versions(db)
    applied = [entry["version"] for entry in pending]
    current = after[-1] if after else "none"
    print(f"applied={','.join(map(str, applied)) or 'none'} current={current}", file=stdout)
    return 0


def _require_utf8(db: psycopg.Connection[dict[str, Any]]) -> None:
    if (encoding := wrong_encoding(db)) is not None:
        raise AdminError(
            "DATABASE_ENCODING", OPERATIONAL_EXIT, f"server_encoding is {encoding}; create the database with UTF8"
        )


def _applied_versions(db: psycopg.Connection[dict[str, Any]]) -> list[int]:
    try:
        rows = db.execute("SELECT version FROM agent_chat.schema_migrations ORDER BY version").fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        return []
    return [row["version"] for row in rows]


def _prune(config: Config, environ: Mapping[str, str], limit: int, max_batches: int, stdout: TextIO) -> int:
    if not 1 <= limit <= 1000 or max_batches < 1:
        raise _usage()
    totals = dict.fromkeys(
        (
            "events",
            "redacted",
            "deleted",
            "ended_instances",
            "memberships",
            "expired_undelivered",
            "reservations",
            "delivery_batches",
            "browser_sessions",
            "room_state",
            "principal_toggle_ledger",
        ),
        0,
    )
    batches = 0
    with connect(read_dsn(config, environ)) as db:
        while batches < max_batches:
            removed = retention.prune(db, limit=limit)
            batches += 1
            for key, count in removed.items():
                totals[key] += count
            if not any(removed.values()):
                break
    # One line, the original keys first in their original order: a LogQL parser reads it by key.
    print(f"batches={batches} " + " ".join(f"{key}={count}" for key, count in totals.items()), file=stdout)
    return 0


def _usage() -> AdminError:
    return AdminError("USAGE", USAGE_EXIT, "see --help")


def _principal_id(name: str) -> UUID:
    if NAME_PATTERN.fullmatch(name) is None:
        raise _usage()
    return uuid5(PRINCIPAL_NAMESPACE, name)


def _read_token(stdin: TextIO) -> str:
    """The raw token: 64 lowercase hex characters and at most one trailing newline, from stdin only."""
    raw = stdin.read(67)
    digest_source = raw.removesuffix("\n")
    try:
        token_digest(digest_source)
    except ChatError:
        raise AdminError("TOKEN_INVALID") from None
    return digest_source


def _ensure_principal(
    config: Config, environ: Mapping[str, str], args: argparse.Namespace, stdin: TextIO, stdout: TextIO
) -> int:
    principal_id = _principal_id(args.name)
    if args.kind == "agent":
        if (
            args.host is None
            or args.harness is None
            or args.producer is not None
            or HOST_PATTERN.fullmatch(args.host) is None
            or re.fullmatch(HARNESS_PATTERN, args.harness) is None
        ):
            raise _usage()
    elif args.kind == "producer":
        if (
            args.host is None
            or args.producer is None
            or args.harness is not None
            or HOST_PATTERN.fullmatch(args.host) is None
            or HOST_PATTERN.fullmatch(args.producer) is None
        ):
            raise _usage()
    elif args.host is not None or args.harness is not None or args.producer is not None:
        raise _usage()
    room_ids = sorted(set(args.room))
    if (args.kind == "viewer") != bool(room_ids):
        raise _usage()
    digest = token_digest(_read_token(stdin))
    was_revoked = False
    with connect(read_dsn(config, environ)) as db:
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(%s)", (PRINCIPAL_LOCK,))
            row = db.execute(
                """SELECT kind, host, harness, producer, credential_hash, revoked
                FROM agent_chat.principals WHERE id = %s FOR UPDATE""",
                (principal_id,),
            ).fetchone()
            if db.execute(
                "SELECT 1 FROM agent_chat.instances WHERE token_hash = %s", (digest,)
            ).fetchone() is not None:
                raise AdminError("TOKEN_IN_USE", OPERATIONAL_EXIT)
            try:
                if row is None:
                    db.execute(
                        """INSERT INTO agent_chat.principals(id, kind, credential_hash, host, harness, producer)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                        (principal_id, args.kind, digest, args.host, args.harness, args.producer),
                    )
                    outcome = "created"
                elif (row["kind"], row["host"], row["harness"], row["producer"]) != (
                    args.kind,
                    args.host,
                    args.harness,
                    args.producer,
                ):
                    raise AdminError("PRINCIPAL_CONFLICT", OPERATIONAL_EXIT)
                elif row["credential_hash"] != digest:
                    was_revoked = bool(row["revoked"])
                    db.execute(
                        "UPDATE agent_chat.principals SET credential_hash = %s, revoked = false WHERE id = %s",
                        (digest, principal_id),
                    )
                    outcome = "rotated"
                elif row["revoked"]:
                    was_revoked = True
                    db.execute("UPDATE agent_chat.principals SET revoked = false WHERE id = %s", (principal_id,))
                    outcome = "restored"
                else:
                    outcome = "unchanged"
            except psycopg.errors.UniqueViolation as error:
                if error.diag.constraint_name != "principals_credential_hash_key":
                    raise
                raise AdminError("TOKEN_IN_USE", OPERATIONAL_EXIT) from None
            if outcome in ("rotated", "restored"):
                db.execute("DELETE FROM agent_chat.browser_sessions WHERE principal_id = %s", (principal_id,))
            if was_revoked and args.kind == "agent":
                _end_principal_instances(db, principal_id)
            if args.kind == "viewer":
                existing = db.execute(
                    "SELECT id FROM agent_chat.rooms WHERE id = ANY(%s::uuid[]) ORDER BY id FOR SHARE", (room_ids,)
                ).fetchall()
                if [room["id"] for room in existing] != room_ids:
                    raise AdminError("ROOM_NOT_FOUND", OPERATIONAL_EXIT)
                removed = db.execute(
                    "DELETE FROM agent_chat.principal_rooms "
                    "WHERE principal_id = %s AND NOT (room_id = ANY(%s::uuid[]))",
                    (principal_id, room_ids),
                ).rowcount
                added = 0
                for room_id in room_ids:
                    added += db.execute(
                        "INSERT INTO agent_chat.principal_rooms VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (principal_id, room_id),
                    ).rowcount
                if outcome == "unchanged" and (removed or added):
                    outcome = "updated"
                scope = {"room_ids": [str(room_id) for room_id in room_ids]}
            else:
                room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = %s", (HOMELAB_ROOM,)).fetchone()
                if room is None:
                    raise ChatError("SCHEMA_MISMATCH")
                db.execute(
                    "INSERT INTO agent_chat.principal_rooms VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (principal_id, room["id"]),
                )
                scope = {"room_id": str(room["id"])}
        if args.kind == "agent" and outcome != "created":
            _reconcile_ended_instances(db, principal_id)
    if args.json:
        print(json.dumps({"principal_id": str(principal_id), **scope, "outcome": outcome}), file=stdout)
    else:
        print(f"{args.name} {principal_id} {outcome}", file=stdout)
    return 0


def _end_principal_instances(db: psycopg.Connection[dict[str, Any]], principal_id: UUID) -> None:
    """End unended instances of a principal; caller holds `principals` row lock first (`auth.lock_actor`)."""
    db.execute(
        """UPDATE agent_chat.instances
        SET ended_at = clock_timestamp(), native_state = 'unknown', stopped = true, plan_mode = true,
            wake_ready = false
        WHERE id IN (
            SELECT i.id FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
            WHERE s.principal_id = %s AND i.ended_at IS NULL ORDER BY i.id FOR UPDATE OF i
        )""",
        (principal_id,),
    )


def _reconcile_ended_instances(db: psycopg.Connection[dict[str, Any]], principal_id: UUID) -> None:
    """Settle open attempts of ended instances in bounded clock-first transactions (avoids AB-BA with `principals`)."""
    after: UUID | None = None
    while True:
        open_instances = [
            row["instance_id"]
            for row in db.execute(
                """SELECT DISTINCT a.instance_id FROM agent_chat.delivery_attempts a
                JOIN agent_chat.instances i ON i.id = a.instance_id
                JOIN agent_chat.sessions s ON s.id = i.session_id
                WHERE s.principal_id = %s AND i.ended_at IS NOT NULL AND a.outcome IS NULL
                  AND (%s::uuid IS NULL OR a.instance_id > %s)
                ORDER BY a.instance_id LIMIT %s""",
                (principal_id, after, after, _RECONCILE_BATCH_SIZE),
            ).fetchall()
        ]
        if not open_instances:
            return
        for inst_id in open_instances:
            while True:
                with db.transaction():
                    events.lock(db)
                    settled = deliveries.reconcile(db, limit=_RECONCILE_BATCH_SIZE, instance_id=inst_id)
                if settled < _RECONCILE_BATCH_SIZE:
                    break
        after = open_instances[-1]


def _revoke_principal(
    config: Config,
    environ: Mapping[str, str],
    stdout: TextIO,
    *,
    name: str | None = None,
    principal_id: UUID | None = None,
) -> int:
    if (name is None) == (principal_id is None):
        raise _usage()
    resolved_id = _principal_id(name) if name is not None else principal_id
    assert resolved_id is not None
    with connect(read_dsn(config, environ)) as db:
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(%s)", (PRINCIPAL_LOCK,))
            row = db.execute(
                "SELECT revoked, kind FROM agent_chat.principals WHERE id = %s FOR UPDATE", (resolved_id,)
            ).fetchone()
            if row is None:
                raise AdminError("PRINCIPAL_NOT_FOUND", OPERATIONAL_EXIT)
            # History stays; ending instances prevents quick restores from reactivating old tokens/keys.
            db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (resolved_id,))
            db.execute("DELETE FROM agent_chat.browser_sessions WHERE principal_id = %s", (resolved_id,))
            if row["kind"] == "agent":
                _end_principal_instances(db, resolved_id)
        if row["kind"] == "agent":
            _reconcile_ended_instances(db, resolved_id)
    print(f"{name or '-'} {resolved_id} {'already_revoked' if row['revoked'] else 'revoked'}", file=stdout)
    return 0


def _ensure_room(
    config: Config,
    environ: Mapping[str, str],
    stdout: TextIO,
    *,
    repository: str | None = None,
    slug: str | None = None,
    label: str | None = None,
) -> int:
    if (repository is None) == (slug is None):
        raise _usage()
    if repository is not None:
        if label is not None:
            raise _usage()
        target_slug = repository_slug(repository)
        # 63 is the longest slug that the rooms table accepts; a repository name can be longer.
        if re.fullmatch(REPOSITORY_PATTERN, repository) is None or not 1 <= len(target_slug) <= 63:
            raise _usage()
        target_label = target_slug
        update_label = False
    else:
        assert slug is not None
        if slug == HOMELAB_ROOM:
            raise _usage()
        target_label = slug if label is None else label
        try:
            validated = RoomCreation(slug=slug, label=target_label)
        except ValidationError:
            raise _usage() from None
        target_slug = validated.slug
        target_label = validated.label
        update_label = label is not None
    with connect(read_dsn(config, environ)) as db, db.transaction():
        # The lock of `principal ensure` and `principal revoke`: no principal changes while the grants are chosen.
        db.execute("SELECT pg_advisory_xact_lock(%s)", (PRINCIPAL_LOCK,))
        created = db.execute(
            "INSERT INTO agent_chat.rooms(id, slug, label) VALUES (%s, %s, %s) ON CONFLICT (slug) DO NOTHING",
            (uuid4(), target_slug, target_label),
        ).rowcount
        label_updated = 0
        if not created and update_label:
            label_updated = db.execute(
                "UPDATE agent_chat.rooms SET label = %s WHERE slug = %s AND label IS DISTINCT FROM %s",
                (target_label, target_slug, target_label),
            ).rowcount
        room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = %s", (target_slug,)).fetchone()
        assert room is not None  # inserted above or already there; no code deletes a room
        granted = db.execute(
            """INSERT INTO agent_chat.principal_rooms(principal_id, room_id)
            SELECT id, %s FROM agent_chat.principals WHERE kind IN ('operator', 'agent') AND NOT revoked
            ON CONFLICT DO NOTHING""",
            (room["id"],),
        ).rowcount
    outcome = "created" if created else "updated" if (label_updated or granted) else "unchanged"
    print(f"{target_slug} {room['id']} {outcome}", file=stdout)
    return 0


def _select(config: Config, environ: Mapping[str, str], query: LiteralString) -> list[dict[str, Any]]:
    """The rows of one read-only statement for a list. It takes no advisory and no row lock, so the server does not
    wait for it."""
    with connect(read_dsn(config, environ)) as db:
        _require_utf8(db)
        try:
            return db.execute(query).fetchall()
        except psycopg.errors.UndefinedColumn:
            raise ChatError("SCHEMA_MISMATCH") from None


def _quoted(text: str) -> str:
    """`text` as a JSON string that stays on one line: each character that does not print, such as a line separator or
    a bidirectional control, is escaped too."""
    encoded = json.dumps(text, ensure_ascii=False)
    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in encoded)


def _list_rooms(config: Config, environ: Mapping[str, str], stdout: TextIO) -> int:
    rows = _select(
        config,
        environ,
        """SELECT r.slug, r.id, count(p.id) AS principals, r.label FROM agent_chat.rooms r
        LEFT JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
        LEFT JOIN agent_chat.principals p ON p.id = pr.principal_id AND NOT p.revoked
        GROUP BY r.id ORDER BY r.slug COLLATE "C" """,
    )
    for row in rows:
        # The label is free text: it comes last, so a script splits at the first three spaces.
        print(f"{row['slug']} {row['id']} {row['principals']} {_quoted(row['label'])}", file=stdout)
    return 0


def _list_principals(config: Config, environ: Mapping[str, str], stdout: TextIO) -> int:
    # Named columns only: the credential hash is never read.
    rows = _select(
        config,
        environ,
        """SELECT p.id, p.kind, p.host, p.harness, p.producer, p.revoked,
            array_remove(array_agg(r.slug ORDER BY r.slug COLLATE "C"), NULL) AS rooms
        FROM agent_chat.principals p
        LEFT JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id
        LEFT JOIN agent_chat.rooms r ON r.id = pr.room_id
        GROUP BY p.id
        ORDER BY p.kind COLLATE "C", p.host COLLATE "C", p.harness COLLATE "C", p.producer COLLATE "C", p.id""",
    )
    for row in rows:
        state = "revoked" if row["revoked"] else "active"
        fields = (row["id"], row["kind"], row["host"], row["harness"], row["producer"], state, ",".join(row["rooms"]))
        print(" ".join(str(field or "-") for field in fields), file=stdout)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    environ = environ if environ is not None else os.environ
    try:
        try:
            args = _parser().parse_args(argv)
        except SystemExit as stop:  # --help
            return stop.code if isinstance(stop.code, int) else 0
        config = load_config(args.config)
        if args.command == "serve":
            return _serve(config, environ, stderr)
        if args.command == "migrate":
            return _migrate(config, environ, stdout, stderr, check=args.check, reviewed=args.reviewed)
        if args.command == "prune":
            return _prune(config, environ, args.limit, args.max_batches, stdout)
        if args.command == "room":
            if args.action == "list":
                return _list_rooms(config, environ, stdout)
            return _ensure_room(config, environ, stdout, repository=args.repository, slug=args.slug, label=args.label)
        if args.action == "list":
            return _list_principals(config, environ, stdout)
        if args.action == "ensure":
            return _ensure_principal(config, environ, args, stdin, stdout)
        return _revoke_principal(config, environ, stdout, name=args.name, principal_id=args.principal_id)
    except AdminError as error:
        _diagnose(stderr, environ, f"{PROGRAM}: {error.code}" + (f" ({error.hint})" if error.hint else ""))
        return error.status
    except ChatError as error:
        _diagnose(stderr, environ, f"{PROGRAM}: {re.sub(r'[^A-Z_]', '', error.code) or 'INTERNAL_ERROR'}")
        return OPERATIONAL_EXIT
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        _diagnose(stderr, environ, f"{PROGRAM}: SCHEMA_MISSING (run migrate)")
        return OPERATIONAL_EXIT
    except psycopg.Error:
        # Connection errors can carry host and user details; print nothing from the exception.
        _diagnose(stderr, environ, f"{PROGRAM}: DATABASE_UNAVAILABLE")
        return OPERATIONAL_EXIT


if __name__ == "__main__":
    sys.exit(main())
