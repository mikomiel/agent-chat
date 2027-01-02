"""Request models and limits shared by the server, the CLI and the storage boundary.

What a client process needs too is in `contract.py`, which loads no pydantic, and is re-exported here.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from .contract import (
    CLAIM_LIMIT,
    METADATA_LENGTH,
    NATIVE_SESSION_ID_LENGTH,
    NATIVE_SESSION_ID_PATTERN,
    RECEIPT_FEED_LIMIT,
    NativeState,
    check_metadata,
    check_native_session_id,
    check_result,
    unique_ids,
)
from .contract import DELIVERY_REASONS as DELIVERY_REASONS
from .contract import HARNESS_PATTERN as HARNESS_PATTERN
from .contract import HTTP_ERROR_STATUS as HTTP_ERROR_STATUS
from .contract import JOIN_REJOIN_CODES as JOIN_REJOIN_CODES
from .contract import LEASE_SECONDS as LEASE_SECONDS
from .contract import REJOIN_BACKOFF_BASE_S as REJOIN_BACKOFF_BASE_S
from .contract import REJOIN_BACKOFF_CAP_S as REJOIN_BACKOFF_CAP_S
from .contract import REJOIN_BUDGET_WINDOW_S as REJOIN_BUDGET_WINDOW_S
from .contract import REJOIN_CODES as REJOIN_CODES
from .contract import REJOIN_EPISODE_S as REJOIN_EPISODE_S
from .contract import REJOIN_JITTER_MIN as REJOIN_JITTER_MIN
from .contract import REJOIN_PER_HOUR as REJOIN_PER_HOUR
from .contract import ChatError as ChatError

# Agent replies a thread accepts before an operator reply resets the count.
REPLY_LIMIT = 6
# Wake admissions per session in a rolling window; admissions are never refunded.
WAKE_LIMIT = 20
WAKE_WINDOW_SECONDS = 3600
# A direct 1:1 thread (exactly two sessions, created after 008_direct_threads.sql) has its own reply limit and its
# own wake allowance per session in the same window.
DIRECT_REPLY_LIMIT = 20
DIRECT_WAKE_LIMIT = 60
# Loop detector of a direct thread: this many consecutive agent replies within this many seconds refuse further
# replies and wakes in it until an operator reset.
LOOP_REPLIES = 10
LOOP_WINDOW_SECONDS = 120
# A batch is offered again only while fewer than this many of its attempts count; UNCOUNTED_DEFERRALS names the ones
# that do not. 013_delivery_attempts.sql holds the rule.
COUNTED_ATTEMPT_LIMIT = 3
# Wait after a failed or deferred attempt: element n after attempt n, counted or not, and the last element after every
# later one. Every claim is a wake admission, so the growth keeps a batch that is always deferred at 9 admissions in an
# hour: two of them in one session stay below WAKE_LIMIT.
BACKOFF_SECONDS = (1, 5, 30, 120, 300, 900)
# An addressed item not handed within this time after it was stored is never offered again.
DELIVERY_MAX_AGE_SECONDS = 86400
# Volume caps that bound what one credential can create; hard refusals, never queued. The hourly windows roll.
QUOTA_WINDOW_SECONDS = 3600
# The live cap is the default of the server setting `max_live_instances_per_principal`.
MAX_LIVE_INSTANCES_PER_PRINCIPAL = 32
MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR = 120
MAX_MESSAGES_PER_SESSION_HOUR = 120
MAX_MESSAGES_PER_PRINCIPAL_HOUR = 600
MAX_WAKES_PER_PRINCIPAL_HOUR = 160
MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR = 480
MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR = 120
# A room role mark lapses after this many hours without its holder's own publication or acknowledgement.
# roles.py applies it; no SQL file holds a copy.
ROLE_EXPIRY_HOURS = 48
# The closed role set. `pm` is the Forgejo PM mark and wire value, so existing messages, `--from pm` and
# the skills keep their meaning; the other two stamps are their own names.
ROLE_NAMES = ("pm", "github_pm", "delivery_manager")
# The names the CLI and the browser accept. `forgejo-pm`/`forgejo_pm` and `dm` are aliases.
# The history filter accepts this same table: every name resolves to its canonical role, which is
# also the wire stamp. One definition, so the parser and the filter cannot drift apart.
ROLE_SELECTORS = {
    "pm": "pm",
    "forgejo-pm": "pm",
    "forgejo_pm": "pm",
    "github-pm": "github_pm",
    "github_pm": "github_pm",
    "delivery-manager": "delivery_manager",
    "delivery_manager": "delivery_manager",
    "dm": "delivery_manager",
}
ROLE_FILTER_STAMPS = ROLE_SELECTORS

# The attention filter: the questions that the calling session has not answered, or the open ones it asked.
WAITING_FOR = ("me", "others")

# The closed set of message kinds and thread-list status filters.
MESSAGE_KINDS = (
    "message", "status", "question", "consultation", "reply",
    "heads_up", "blocked_on", "decision_needed", "intent",
)
MessageKind = Literal[
    "message", "status", "question", "consultation", "reply",
    "heads_up", "blocked_on", "decision_needed", "intent",
]
THREAD_STATUSES = ("all", "open", "resolved", "attention", "consultation_closed")
ThreadStatus = Literal["all", "open", "resolved", "attention", "consultation_closed"]

# Kinds that record coordination material. Delivery lists its kinds explicitly, so none of these is ever
# pending, claimed or woken; like `status`, they never count toward the reply cap.
COORDINATION_KINDS = ("heads_up", "blocked_on", "decision_needed", "intent")
# Kinds that never count toward, reset or are refused at a thread's reply limit.
UNCOUNTED_KINDS = ("status", *COORDINATION_KINDS)
# The only exact grammar of a thread key; the database checks a coarser shape (002_coordination.sql).
REF_KEY_PATTERN = (
    r"^(pr:[A-Za-z0-9_.-]{1,40}/[A-Za-z0-9_.-]{1,80}#[1-9][0-9]{0,9}"
    r"|lane:[A-Za-z0-9_./-]{1,80}::[A-Za-z0-9-]{1,40}"
    r"|resource:[a-z0-9][a-z0-9-]{0,62}:[a-z0-9][a-z0-9-]{0,62})$"
)
# Deliberately looser than the gate's lane reference; the gate stays the only exact owner of that grammar.
LANE_PATTERN = r"^[A-Za-z0-9_./-]{1,80}::[A-Za-z0-9-]{1,40}$"
LANE_MAX_LENGTH = 120
# Supported forge names for work declarations and room routing.
FORGES = ("forgejo", "github", "gitlab")
Forge = Literal["forgejo", "github", "gitlab"]
ROOM_SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
# A work declaration names at most these many `owner/name` (or nested `group/sub/name`) repositories,
# bounded by the stored JSON text too.
REPOSITORY_PATTERN = r"^[A-Za-z0-9_.-]{1,40}(?:/[A-Za-z0-9_.-]{1,40}){0,3}/[A-Za-z0-9_.-]{1,80}$"
MAX_REPOSITORIES_PER_FORGE = 16
MAX_REPOSITORIES = 32
WORK_BYTES = 4096
PR_REF = re.compile(r"^pr:(?P<repository>[A-Za-z0-9_.-]{1,40}/[A-Za-z0-9_.-]{1,80})#(?P<number>[1-9][0-9]{0,9})$")


def repository_slug(repository: str) -> str:
    """The slug of a repository's room: its final path segment without owner or group prefix."""
    return re.sub(r"[^a-z0-9]+", "-", repository.rpartition("/")[2].lower()).strip("-")


def pr_ref_parts(ref: str) -> tuple[str, int] | None:
    """The repository and number of a `pr:` ref, or None when the stored text does not parse."""
    match = PR_REF.fullmatch(ref)
    return None if match is None else (match["repository"], int(match["number"]))


def validate_repositories(value: dict[Forge, tuple[str, ...]]) -> dict[Forge, tuple[str, ...]]:
    """Bound and normalize one forge-to-repositories map, as work declarations and joins accept it."""
    total = 0
    bounded: dict[Forge, tuple[str, ...]] = {}
    for forge, repositories in value.items():
        if len(repositories) > MAX_REPOSITORIES_PER_FORGE:
            raise ValueError(f"at most {MAX_REPOSITORIES_PER_FORGE} repositories per forge")
        for repository in repositories:
            if not re.fullmatch(REPOSITORY_PATTERN, repository):
                raise ValueError("a repository must be owner/name or group/subgroup/name")
        total += len(repositories)
        bounded[forge] = tuple(sorted(set(repositories)))
    if total > MAX_REPOSITORIES:
        raise ValueError(f"at most {MAX_REPOSITORIES} repositories")
    # PostgreSQL measures the jsonb text form, which separates with ", " and ": ".
    rendered = json.dumps(bounded, ensure_ascii=True, separators=(", ", ": "))
    if len(rendered.encode("utf-8")) > WORK_BYTES:
        raise ValueError("the declaration is larger than 4 KiB")
    return bounded


STATE_KEY_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}:[a-z0-9][a-z0-9-]{0,62}:[a-z0-9][a-z0-9.-]{0,62}$"
STATE_REF_KEY_PATTERN = r"^resource:[a-z0-9][a-z0-9-]{0,62}:[a-z0-9][a-z0-9-]{0,62}$"
STATE_VALUE_BYTES = 4096
STATE_BATCH = 8


@dataclass(frozen=True)
class Actor:
    # Internal authentication result, never constructed from publication JSON.
    principal_id: UUID
    session_id: UUID | None
    instance_id: UUID | None
    browser_session_hash: str | None = field(default=None, repr=False)
    credential_hash: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ProducerActor:
    # A machine writer of room state. Deliberately not an Actor: it has no session, instance or browser binding,
    # and no route that takes an Actor can be handed one.
    principal_id: UUID
    host: str
    producer: str
    credential_hash: str = field(repr=False)


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: MessageKind
    body: str = Field(strict=True, min_length=1)
    recipients: tuple[UUID, ...] = Field(default=(), max_length=16)
    thread_id: UUID | None = None
    reply_to: UUID | None = None
    ref_key: str | None = Field(default=None, strict=True, pattern=REF_KEY_PATTERN)
    # The sender's opt-in to receipts on an addressed message or reply; `receipts.eligible` decides what it means.
    receipts: bool = Field(default=False, strict=True)

    @field_validator("body")
    @classmethod
    def bounded_body(cls, body: str) -> str:
        if "\x00" in body or len(body.encode("utf-8")) > 16384:
            raise ValueError("body must be valid PostgreSQL text of at most 16 KiB")
        return body

    @field_validator("recipients")
    @classmethod
    def unique_recipients(cls, recipients: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return tuple(sorted(set(recipients)))

    @model_validator(mode="after")
    def reply_shape(self) -> "Publication":
        if (self.kind == "reply") != (self.reply_to is not None):
            raise ValueError("reply kind and reply_to must occur together")
        if self.ref_key is not None:
            # A keyed thread is long-lived: it opens only through a new post, and a question or consultation
            # (wake-eligible, reply-capped) cannot open or join one.
            if self.thread_id is not None or self.reply_to is not None:
                raise ValueError("ref_key names a new or existing thread by itself")
            if self.kind in ("question", "consultation"):
                raise ValueError("a question or consultation cannot name a ref_key")
        return self


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    native_session_id: str = Field(
        strict=True, min_length=1, max_length=NATIVE_SESSION_ID_LENGTH, pattern=NATIVE_SESSION_ID_PATTERN
    )
    boot_id: UUID
    instance_token_hash: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$")
    lane: str | None = Field(default=None, strict=True, pattern=LANE_PATTERN, max_length=LANE_MAX_LENGTH)
    repositories: dict[Forge, tuple[str, ...]] | None = None

    @field_validator("native_session_id")
    @classmethod
    def native_utf8(cls, value: str) -> str:
        return check_native_session_id(value)

    @field_validator("repositories")
    @classmethod
    def bounded_repositories(
        cls, value: dict[Forge, tuple[str, ...]] | None
    ) -> dict[Forge, tuple[str, ...]] | None:
        return None if value is None else validate_repositories(value)


SessionMetadata = Annotated[
    str, Field(strict=True, min_length=1, max_length=METADATA_LENGTH), AfterValidator(check_metadata)
]


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    native_state: NativeState
    stopped: bool = Field(strict=True)
    plan_mode: bool = Field(strict=True)
    # Advisory: whether this instance can currently wake from idle (waiter attached or in-process/queue waker ready).
    # Omitting or passing null stores NULL (unreported).
    wake_ready: bool | None = Field(default=None, strict=True)
    # Omission preserves the stored title: the normal path for a harness without a native title (Codex) and
    # for a session without a custom one. JSON null clears it.
    title: SessionMetadata | None = None

    # Keep the last reported model on the logical session across rejoins.
    model: SessionMetadata | None = None


class TitleDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Required: null clears the title, so an omitted field is not a silent clear.
    title: SessionMetadata | None


class LaneDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Required: null clears the lane, so an omitted field is not a silent clear.
    lane: str | None = Field(strict=True, pattern=LANE_PATTERN, max_length=LANE_MAX_LENGTH)


class WorkDeclaration(BaseModel):
    """The live instance's advisory map from forge to repositories; `{}` clears it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Required: an omitted map is not a silent clear.
    repositories: dict[Forge, tuple[str, ...]]

    @field_validator("repositories")
    @classmethod
    def bounded(cls, value: dict[Forge, tuple[str, ...]]) -> dict[Forge, tuple[str, ...]]:
        return validate_repositories(value)


class RoomRoute(BaseModel):
    """Maps explicit repositories or whole forges into one granted room slug."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    repositories: list[str] = Field(default_factory=list)
    forges: list[Forge] = Field(default_factory=list)

    @field_validator("repositories")
    @classmethod
    def valid_repositories(cls, value: list[str]) -> list[str]:
        for repository in value:
            if not re.fullmatch(REPOSITORY_PATTERN, repository):
                raise ValueError("a repository must be owner/name or group/subgroup/name")
        return sorted(set(value))

    @field_validator("forges")
    @classmethod
    def valid_forges(cls, value: list[Forge]) -> list[Forge]:
        return sorted(set(value))

    @model_validator(mode="after")
    def non_empty(self) -> "RoomRoute":
        if not self.repositories and not self.forges:
            raise ValueError("must name at least one repository or forge")
        return self


def resolve_work_rooms(
    repositories: Mapping[Forge, Iterable[str]],
    room_routes: Mapping[str, RoomRoute] | None = None,
) -> set[str]:
    """Resolve declared repositories to room slugs.

    Precedence per declared repository:
    1. Explicit ``repositories`` match (case-insensitive, regardless of forge).
    2. Catch-all ``forges`` match for that repository's forge.
    3. Normalized repository name (``repository_slug``).
    """
    repo_to_rooms: dict[str, set[str]] = {}
    forge_to_rooms: dict[str, set[str]] = {}
    for slug, route in (room_routes or {}).items():
        for repo in route.repositories:
            repo_to_rooms.setdefault(repo.lower(), set()).add(slug)
        for forge in route.forges:
            forge_to_rooms.setdefault(forge, set()).add(slug)
    wanted: set[str] = set()
    for forge, names in repositories.items():
        for name in names:
            matched = repo_to_rooms.get(name.lower())
            if matched:
                wanted.update(matched)
            elif forge in forge_to_rooms:
                wanted.update(forge_to_rooms[forge])
            else:
                wanted.add(repository_slug(name))
    return wanted


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    resolved: bool = Field(strict=True)


def _bounded_state_value(value: dict[str, Any]) -> dict[str, Any]:
    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                walk(key)
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)
        elif isinstance(item, str) and "\x00" in item:
            raise ValueError("state values must be valid PostgreSQL text")

    walk(value)
    # PostgreSQL measures the jsonb text form, which separates with ", " and ": ".
    rendered = json.dumps(value, ensure_ascii=False, separators=(", ", ": "), allow_nan=False)
    if len(rendered.encode("utf-8")) > STATE_VALUE_BYTES:
        raise ValueError("state value is larger than 4 KiB")
    return value


class StateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state_key: str = Field(strict=True, pattern=STATE_KEY_PATTERN)
    value: dict[str, Any]
    ttl_seconds: int = Field(strict=True, ge=30, le=3600)
    ref_key: str | None = Field(default=None, strict=True, pattern=STATE_REF_KEY_PATTERN)

    @field_validator("value")
    @classmethod
    def bounded_value(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _bounded_state_value(value)


class StateUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entries: tuple[StateEntry, ...] = Field(min_length=1, max_length=STATE_BATCH)

    @field_validator("entries")
    @classmethod
    def unique_keys(cls, entries: tuple[StateEntry, ...]) -> tuple[StateEntry, ...]:
        if len({entry.state_key for entry in entries}) != len(entries):
            raise ValueError("a batch names each state_key once")
        return entries


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    token: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$", repr=False)


class RoomCreation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str = Field(strict=True, pattern=ROOM_SLUG_PATTERN)
    label: str = Field(strict=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")

    @field_validator("label")
    @classmethod
    def label_utf8(cls, value: str) -> str:
        value.encode("utf-8")
        return value


class Membership(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    session_id: UUID


MAX_JOIN_ROOMS = 16


class RoomJoin(BaseModel):
    """Join one or more granted rooms by slug or UUID; additive and creates no grants."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    rooms: tuple[str, ...] = Field(min_length=1, max_length=MAX_JOIN_ROOMS)

    @field_validator("rooms")
    @classmethod
    def valid_selectors(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            # A refused selector is echoed in the answer, so a lone surrogate would fail it after the join.
            unsafe = any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in item)
            if not item or len(item) > 63 or unsafe:
                raise ValueError("each room must be 1 to 63 characters without control or surrogate characters")
        return value


class Mute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    muted: bool = Field(strict=True)


class PmMark(BaseModel):
    """The operator's set (`pm: true`) or clear (`pm: false`) of the room's PM mark for one session."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    session_id: UUID
    pm: bool = Field(strict=True)


class RoleMark(BaseModel):
    """The operator's set or clear of one of the three role marks for one session."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    role: Literal["pm", "github_pm", "delivery_manager"]
    session_id: UUID
    assigned: bool = Field(strict=True)


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    body: str = Field(strict=True, min_length=1)
    recipients: tuple[UUID, ...] = Field(default=(), max_length=16)
    receipts: bool = Field(default=False, strict=True)

    @field_validator("body")
    @classmethod
    def bounded_body(cls, value: str) -> str:
        return Publication.bounded_body(value)


class DeliveryClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    messages: tuple[UUID, ...] = Field(min_length=1, max_length=CLAIM_LIMIT)

    @field_validator("messages")
    @classmethod
    def unique_messages(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return unique_ids(value)


class ReceiptDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    receipts: tuple[UUID, ...] = Field(min_length=1, max_length=RECEIPT_FEED_LIMIT)

    @field_validator("receipts")
    @classmethod
    def unique_receipts(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return unique_ids(value)


# A deferral with one of these reasons is not an attempt that counts: the session was not ready, and it becomes ready
# without a change to the batch. `offline`, `unknown` and `stale_binding` count, because a package also settles the
# first two for a batch it cannot render or a state it cannot read, which can repeat with no outside change.
UNCOUNTED_DEFERRALS = frozenset({"busy", "plan", "stopped", "muted"})


class DeliveryResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    outcome: str = Field(strict=True)
    reason: str | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def reason_matches_outcome(self) -> "DeliveryResult":
        check_result(self.outcome, self.reason)
        return self


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
