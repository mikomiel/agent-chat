"""Opt-in API factory. No credential loading, migrations, listener or activation on import."""

# Keep annotations eager: FastAPI's route dependencies refer to the factory-local connection function.
import asyncio
import json
import logging
import secrets
import time
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from hashlib import sha256
from http import HTTPStatus
from importlib.resources import files
from typing import Annotated, Any, Literal
from urllib.parse import unquote
from uuid import UUID

import anyio.to_thread
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from psycopg import Connection
from psycopg import Error as DatabaseError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import StreamingResponse
from starlette.routing import Route

from . import browser, deliveries, feed, receipts, roles, sessions, state, threads
from . import events as event_store
from . import rooms as room_store
from .auth import ConnectionSelector, authenticate, authenticate_producer, lock_actor
from .http_boundary import LOG, UNMATCHED, RequestBoundary, error_response, log_error
from .metrics import Metrics
from .models import (
    DELIVERY_MAX_AGE_SECONDS,
    HTTP_ERROR_STATUS,
    LEASE_SECONDS,
    MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    REF_KEY_PATTERN,
    REPOSITORY_PATTERN,
    STATE_KEY_PATTERN,
    Actor,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    EmptyRequest,
    Heartbeat,
    LaneDeclaration,
    Login,
    Membership,
    MessageKind,
    Mute,
    PmMark,
    Publication,
    ReceiptDelivery,
    Registration,
    Reply,
    Resolution,
    RoleMark,
    RoomCreation,
    RoomJoin,
    RoomRoute,
    StateUpsert,
    ThreadStatus,
    TitleDeclaration,
    WorkDeclaration,
)
from .protocol import (
    CONNECTION_KEY_DIGEST_HEADER,
    JOIN_NAMES_HEADER,
    NATIVE_SESSION_HEADER,
    cursor,
    validate_origin,
)
from .publication import publish
from .storage import (
    CONNECT_TIMEOUT_SECONDS,
    DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS,
    DEFAULT_POOL_MAX_SIZE,
    BoundedConnection,
    ConnectionPool,
    PoolSlot,
    connect,
    schema_current,
    wrong_encoding,
)

# A free-text roster filter: bounded, and free of control characters, so a NUL never reaches the database.
RosterText = Annotated[str | None, Query(max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")]


def _recipients_are_members(
    db: Connection[dict[str, Any]], room: UUID, recipients: tuple[UUID, ...]
) -> bool:
    """Whether every named session is still a member of `room`; the publication validates them again."""
    rows = db.execute(
        """
        SELECT s.id FROM agent_chat.sessions s
        JOIN agent_chat.principals p ON p.id = s.principal_id AND NOT p.revoked
        JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id AND pr.room_id = %s
        JOIN agent_chat.memberships m ON m.session_id = s.id AND m.room_id = %s
        WHERE s.id = ANY(%s::uuid[])
        """,
        (room, room, list(recipients)),
    ).fetchall()
    return len(rows) == len(set(recipients))


def _log_handled(
    level: int, request: Request, code: str, status: int, error: Exception, *, mid_stream: bool = False
) -> None:
    route = getattr(request.scope.get("route"), "path", UNMATCHED)
    fields = error.log_fields if isinstance(error, ChatError) else ""
    log_error(level, code, route, status, type(error).__name__, mid_stream=mid_stream, fields=fields)


def create_app(
    dsn: str,
    *,
    enabled: bool = False,
    public_origin: str | None = None,
    delivery_enabled: bool = False,
    max_live_instances_per_principal: int = MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    stream_lifetime: float = 60,
    stream_poll: float = 1,
    pool_max_size: int = DEFAULT_POOL_MAX_SIZE,
    pool_acquire_timeout: float = DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS,
    room_routes: Mapping[str, RoomRoute] | None = None,
) -> FastAPI:
    if not enabled:
        raise ChatError("INTEGRATION_DISABLED")
    if stream_lifetime <= 0 or stream_poll <= 0:
        raise ValueError("event stream lifetime and poll interval must be positive")
    if public_origin is not None:
        try:
            validate_origin(public_origin, https_only=True)
        except ChatError:
            raise ValueError("public_origin must be a canonical HTTPS origin") from None
    metrics = Metrics()
    metrics.gauge("agent_chat_sse_connections_active", 0)
    metrics.gauge("agent_chat_instances_principal_limit", max_live_instances_per_principal)
    metrics.inc("agent_chat_pool_acquire_timeouts_total", value=0)
    pool = ConnectionPool(
        lambda: connect(dsn),
        max_size=pool_max_size,
        acquire_timeout=pool_acquire_timeout,
        on_timeout=lambda: metrics.inc("agent_chat_pool_acquire_timeouts_total"),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Each request that holds a connection needs a worker thread to use it, so a pool above the thread limit
        # (40 by default) would leave connections idle.
        threads = anyio.to_thread.current_default_thread_limiter()
        threads.total_tokens = max(threads.total_tokens, pool_max_size)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    app.state.db_pool = pool
    weakref.finalize(app, pool.close)
    app.add_middleware(RequestBoundary, public_origin=public_origin, metrics=metrics)

    @app.exception_handler(ChatError)
    async def chat_error(request: Request, error: ChatError):
        status = HTTP_ERROR_STATUS.get(error.code, 503)
        _log_handled(logging.WARNING, request, error.code, status, error)
        metrics.inc(
            "agent_chat_http_errors_total",
            {
                "route": getattr(request.scope.get("route"), "path", UNMATCHED),
                "status": str(status),
                "code": error.code,
            },
        )
        return error_response(error.code, status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError):
        # FastAPI's default includes the submitted input, which can be private.
        _log_handled(logging.WARNING, request, "INVALID_REQUEST", 422, error)
        metrics.inc(
            "agent_chat_http_errors_total",
            {
                "route": getattr(request.scope.get("route"), "path", UNMATCHED),
                "status": "422",
                "code": "INVALID_REQUEST",
            },
        )
        return error_response("INVALID_REQUEST", 422)

    @app.exception_handler(DatabaseError)
    async def database_error(request: Request, error: DatabaseError):
        _log_handled(logging.ERROR, request, "DATABASE_UNAVAILABLE", 503, error)
        metrics.inc(
            "agent_chat_http_errors_total",
            {
                "route": getattr(request.scope.get("route"), "path", UNMATCHED),
                "status": "503",
                "code": "DATABASE_UNAVAILABLE",
            },
        )
        return error_response("DATABASE_UNAVAILABLE", 503)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        # Unknown routes and methods. FastAPI's default {"detail": ...} is not this API's envelope.
        code = HTTPStatus(error.status_code).name
        _log_handled(logging.WARNING, request, code, error.status_code, error)
        metrics.inc(
            "agent_chat_http_errors_total",
            {
                "route": getattr(request.scope.get("route"), "path", UNMATCHED),
                "status": str(error.status_code),
                "code": code,
            },
        )
        return error_response(code, error.status_code, error.headers)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, _error: Exception):
        # Runs outside RequestBoundary, so the security headers come from error_response itself.
        # The body names nothing; the server still logs the traceback. Starlette also calls this for a failure after
        # the response started, and then drops the answer: the client saw a 200 stream end, not a 500.
        if getattr(request.state, "streaming", False):
            metrics.inc("agent_chat_sse_failures_total", {"code": "INTERNAL_ERROR"})
        else:
            route = getattr(request.scope.get("route"), "path", UNMATCHED)
            metrics.inc("agent_chat_http_errors_total", {"route": route, "status": "500", "code": "INTERNAL_ERROR"})
        return error_response("INTERNAL_ERROR", 500)

    async def pool_slot() -> AsyncIterator[PoolSlot]:
        """Wait for a connection on the event loop: a wait in a worker thread starves the requests that hold one."""
        async with pool.reserve() as slot:
            yield slot

    def connection(slot: Annotated[PoolSlot, Depends(pool_slot)]) -> Iterator[BoundedConnection]:
        with pool.acquire(slot) as db:
            yield db

    async def accepted() -> float:
        """When the request reached its route: on the event loop, before the wait for a pool slot, connect or auth."""
        return time.monotonic()

    def bearer(request: Request) -> str:
        authorization = request.headers.get("authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator:
            raise ChatError("UNAUTHENTICATED")
        return token

    async def connection_selector(
        native: Annotated[
            str | None,
            Header(
                alias=NATIVE_SESSION_HEADER,
                description="With a connection key as the bearer: the percent-encoded native session ID of one of its "
                "live instances. With an instance token: when given, it must name the session of the token. Only the "
                "operations with this parameter accept a connection key.",
            ),
        ] = None,
    ) -> ConnectionSelector:
        # Bytes that are not UTF-8 become surrogates, which no stored ID holds: they match nothing.
        return ConnectionSelector(None if native is None else unquote(native, errors="surrogateescape"))

    # The opt-in of a route to connection keys. Only the routes that the MCP tools call have it; a route without it
    # refuses a key as UNAUTHENTICATED.
    ByConnectionKey = Annotated[ConnectionSelector, Depends(connection_selector)]

    def current_actor(
        request: Request, db: Connection[dict[str, Any]], selector: ConnectionSelector | None = None
    ) -> Actor:
        cookie = request.cookies.get(browser.SESSION_COOKIE)
        if cookie is None:
            return authenticate(db, bearer(request), connection=selector)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            browser.check_csrf(cookie, request.headers.get("x-csrf-token", ""))
        return browser.authenticate_cookie(db, cookie)

    if public_origin is not None:
        # No generic directory mount, path joining from arbitrary input or index listing.
        assets: dict[str, tuple[bytes, str, str]] = {}
        for name, media_type in (
            ("chat.js", "text/javascript"),
            ("i18n.js", "text/javascript"),
            ("chat.css", "text/css"),
            ("Manrope-Variable.ttf", "font/ttf"),
        ):
            content = files("agent_chat").joinpath("web", name).read_bytes()
            assets[name] = (content, media_type, f'"{sha256(content).hexdigest()}"')

        @app.get("/")
        def viewer():
            return Response(files("agent_chat").joinpath("web/index.html").read_bytes(), media_type="text/html")

        @app.get("/ui/{asset}")
        def viewer_asset(asset: str, request: Request):
            if asset not in assets:
                raise ChatError("NOT_FOUND")
            content, media_type, etag = assets[asset]
            # Weak comparison: a compressing proxy can turn the strong tag into a weak one.
            known = {
                tag.strip().removeprefix("W/")
                for value in request.headers.getlist("if-none-match")
                for tag in value.split(",")
            }
            if etag in known or "*" in known:
                return Response(status_code=304, headers={"ETag": etag})
            return Response(content, media_type=media_type, headers={"ETag": etag})

        @app.get("/v1/login")
        def login_challenge(response: Response):
            nonce = secrets.token_hex(32)
            response.set_cookie(
                browser.LOGIN_COOKIE, nonce, max_age=600, path="/", secure=True, httponly=True, samesite="strict"
            )
            return {"csrf_token": browser.csrf(nonce)}

        @app.post("/v1/login")
        def login(
            payload: Login,
            request: Request,
            response: Response,
            db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        ):
            browser.check_csrf(request.cookies.get(browser.LOGIN_COOKIE, ""), request.headers.get("x-csrf-token", ""))
            session = browser.login(db, payload.token, request.cookies.get(browser.SESSION_COOKIE))
            response.set_cookie(
                browser.SESSION_COOKIE,
                session.token,
                max_age=session.expires_in,
                path="/",
                secure=True,
                httponly=True,
                samesite="strict",
            )
            response.delete_cookie(browser.LOGIN_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return {
                "csrf_token": browser.csrf(session.token),
                "expires_in": session.expires_in,
                "access": session.access,
            }

        @app.get("/v1/browser/session")
        def browser_session(request: Request, db: Annotated[Connection[dict[str, Any]], Depends(connection)]):
            actor = current_actor(request, db)
            if actor.browser_session_hash is None:
                raise ChatError("UNAUTHENTICATED")
            with db.transaction():
                access = lock_actor(db, actor, read=True)
            return {
                "principal_id": actor.principal_id,
                "access": access,
                "csrf_token": browser.csrf(request.cookies[browser.SESSION_COOKIE]),
            }

        @app.post("/v1/logout")
        def logout(
            request: Request,
            response: Response,
            db: Annotated[Connection[dict[str, Any]], Depends(connection)],
            payload: EmptyRequest = EmptyRequest(),
        ):
            browser.logout(db, current_actor(request, db))
            response.delete_cookie(browser.SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return {"status": "logged_out"}

    @app.get("/healthz")
    async def health():
        # On the event loop: liveness needs neither a worker thread nor a pool slot.
        return {"status": "ok"}

    @app.get("/readyz")
    def ready(db: Annotated[BoundedConnection, Depends(connection)]):
        # Readiness requires the application schema, not merely a reachable PostgreSQL.
        # Bound client-side I/O to match connect_timeout on reused pooled sockets.
        with db.io_timeout(CONNECT_TIMEOUT_SECONDS):
            ready_schema = schema_current(db)
        if wrong_encoding(db) is not None:
            raise ChatError("DATABASE_ENCODING")
        if not ready_schema:
            raise ChatError("SCHEMA_MISMATCH")
        return {"status": "ready"}

    @app.post("/v1/sessions")
    def register(
        payload: Registration,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        connection_key_hash: Annotated[
            str | None,
            Header(
                alias=CONNECTION_KEY_DIGEST_HEADER,
                pattern=r"^[0-9a-f]{64}$",
                description="Lowercase hexadecimal SHA-256 digest of the connection key of the harness process. "
                "Never send the key itself.",
            ),
        ] = None,
        join_names: Annotated[
            Literal["1"] | None,
            Header(
                alias=JOIN_NAMES_HEADER,
                description="Set to 1 to add the room and session names to the answer.",
            ),
        ] = None,
    ):
        return sessions.register(
            db,
            authenticate(db, token, registration=True),
            payload,
            connection_key_hash=connection_key_hash,
            names=join_names is not None,
            live_limit=max_live_instances_per_principal,
        )

    @app.post("/v1/instance/heartbeat")
    def heartbeat(
        payload: Heartbeat,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.heartbeat(db, authenticate(db, token), payload)

    @app.post("/v1/instance/lane")
    def declare_lane(
        payload: LaneDeclaration,
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.declare_lane(db, authenticate(db, token, connection=selector), payload)

    @app.post("/v1/instance/title")
    def declare_title(
        payload: TitleDeclaration,
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.declare_title(db, authenticate(db, token, connection=selector), payload)

    @app.post("/v1/instance/work")
    def declare_work(
        payload: WorkDeclaration,
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.declare_work(
            db, authenticate(db, token, connection=selector), payload, room_routes=room_routes
        )

    @app.post("/v1/instance/rooms")
    def join_instance_rooms(
        payload: RoomJoin,
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.join_rooms(db, authenticate(db, token, connection=selector), payload)

    @app.post("/v1/instance/end")
    def end(
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        payload: EmptyRequest = EmptyRequest(),
    ):
        return sessions.end(db, authenticate(db, token))

    @app.get("/v1/instance/status")
    def instance_status(
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.status(db, authenticate(db, token, connection=selector), delivery_enabled=delivery_enabled)

    @app.get("/v1/instance/deliveries/pending")
    def pending_deliveries(
        token: Annotated[str, Depends(bearer)], db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        actor = authenticate(db, token)
        if not delivery_enabled:
            raise ChatError("DELIVERY_DISABLED")
        return deliveries.pending(db, actor)

    # A claim whose admission ends past its deadline records no attempt (issue #177): the claim carries one deadline
    # from `accepted`, declared first so it is read before the connection is made, and `deliveries.claim` refuses an
    # admission that ends past it. An admission inside the deadline can still commit after the client gave up, when
    # its commit, response and transit outlast `REQUEST_MARGIN_SECONDS`; that is the accepted limit. A result is not
    # bounded so: a late settle commits the outcome the worker reported, and `/end` then finds it settled.
    @app.post("/v1/instance/deliveries/claim")
    def claim_delivery(
        started: Annotated[float, Depends(accepted)],
        payload: DeliveryClaim,
        token: Annotated[str, Depends(bearer)],
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
        db: Annotated[BoundedConnection, Depends(connection)],
    ):
        with db.request_deadline(started):
            actor = authenticate(db, token)
            if not delivery_enabled:
                raise ChatError("DELIVERY_DISABLED")
            return deliveries.claim(db, actor, key, payload)

    @app.post("/v1/instance/deliveries/{attempt}/result")
    def delivery_result(
        attempt: UUID,
        payload: DeliveryResult,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        # Disabling new admissions must not discard an already-issued reservation's evidence.
        return deliveries.result(db, authenticate(db, token), attempt, payload)

    @app.get("/v1/instance/receipts")
    def sender_receipts(
        token: Annotated[str, Depends(bearer)], db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        # The sender's non-waking receipt ledger is independent of delivery admission: an ack needs no claim.
        return receipts.sender_feed(db, authenticate(db, token))

    @app.get("/v1/instance/receipts/feed")
    def sender_receipts_feed(
        token: Annotated[str, Depends(bearer)], db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        # The same ledger with the session's `muted` flag. A server of an earlier release answers NOT_FOUND here from
        # its router, while the route above keeps its released answer for the workers of those releases.
        return receipts.sender_feed(db, authenticate(db, token), with_muted=True)

    @app.post("/v1/instance/receipts/delivered")
    def sender_receipts_delivered(
        payload: ReceiptDelivery,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return receipts.mark_delivered(db, authenticate(db, token), payload)

    @app.post("/v1/instance/receipts/feed/delivered")
    def sender_receipts_feed_delivered(
        payload: ReceiptDelivery,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        # The same mark as the route above, under a name that a server of an earlier release lacks. That server answers
        # NOT_FOUND from its router, so a mark kept across a rollback of the server never reaches the route that takes
        # its clock.
        return receipts.mark_delivered(db, authenticate(db, token), payload)

    @app.post("/v1/sessions/{session}/mute")
    def mute(
        session: UUID,
        payload: Mute,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return sessions.mute(db, current_actor(request, db, selector), session, payload.muted)

    @app.post("/v1/threads/{thread}/resolution")
    def resolve_thread(
        thread: UUID,
        payload: Resolution,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return threads.resolve(db, current_actor(request, db, selector), thread, payload.resolved)

    @app.post("/v1/messages/{message}/ack")
    def acknowledge(
        message: UUID,
        token: Annotated[str, Depends(bearer)],
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        payload: EmptyRequest = EmptyRequest(),
    ):
        return receipts.acknowledge(db, authenticate(db, token, connection=selector), message)

    @app.post("/v1/messages/{message}/replies")
    def reply(
        message: UUID,
        payload: Reply,
        request: Request,
        selector: ByConnectionKey,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        actor = current_actor(request, db, selector)
        with db.transaction():
            event_store.lock(db)
            # Check idempotency before locating the parent so a replay survives parent pruning;
            # `publish` still checks room authorization before revealing a conflict or message.
            scope = actor.session_id or actor.principal_id
            previous = db.execute(
                """
                SELECT m.room_id FROM agent_chat.requests req
                JOIN agent_chat.messages m ON m.id = req.message_id
                WHERE req.principal_id = %s AND req.scope_id = %s AND req.key = %s
                """,
                (actor.principal_id, scope, key),
            ).fetchone()
            if previous is None and actor.instance_id is not None:
                parent = db.execute("SELECT room_id FROM agent_chat.messages WHERE id = %s", (message,)).fetchone()
                if parent is not None:
                    sessions.join_for_publication(db, actor, parent["room_id"])
            room_id = previous["room_id"] if previous is not None else receipts.locate(db, actor, message)["room_id"]
            publication = Publication(
                kind="reply",
                body=payload.body,
                recipients=payload.recipients,
                reply_to=message,
                receipts=payload.receipts,
            )
            return feed.message_view(publish(db, actor, room_id, key, publication))

    @app.get("/v1/rooms")
    def rooms(
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        include_sessions: bool = False,
        details: bool = False,
    ):
        return {
            "rooms": room_store.catalog(
                db,
                current_actor(request, db, selector),
                read=True,
                room_routes=room_routes,
                include_sessions=include_sessions,
                details=details,
            )
        }

    @app.post("/v1/rooms")
    def create_room(
        payload: RoomCreation, request: Request, db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        return room_store.create(db, current_actor(request, db), payload)

    @app.post("/v1/rooms/{room}/memberships")
    def join_room(
        room: UUID,
        payload: Membership,
        request: Request,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        return room_store.join(db, current_actor(request, db), room, payload.session_id)

    @app.post("/v1/rooms/{room}/pm")
    def pm_mark(
        room: UUID, payload: PmMark, request: Request, db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        # Operator only: the domain call refuses every other credential before it reads or writes the mark.
        change = roles.assign if payload.pm else roles.clear
        result = change(db, current_actor(request, db), room, "pm", payload.session_id)
        # The domain call has committed. A refused or rolled-back call raised and never logs. The line holds
        # identifiers only; it is the audit trail of the mark, which has no event or history table of its own.
        LOG.info("pm_mark action=%s room=%s session=%s", "set" if payload.pm else "clear", room, payload.session_id)
        return {"room_id": result["room_id"], "pm": result["roles"]["pm"]}

    @app.post("/v1/rooms/{room}/roles")
    def role_mark(
        room: UUID, payload: RoleMark, request: Request, db: Annotated[Connection[dict[str, Any]], Depends(connection)]
    ):
        # Operator only: the domain call refuses every other credential before it reads or writes a mark.
        change = roles.assign if payload.assigned else roles.clear
        result = change(db, current_actor(request, db), room, payload.role, payload.session_id)
        LOG.info(
            "role_mark action=%s role=%s room=%s session=%s",
            "set" if payload.assigned else "clear",
            payload.role,
            room,
            payload.session_id,
        )
        return result

    @app.get("/v1/rooms/{room}/participants")
    def participants(
        room: UUID,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        after_session: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        online: bool = False,
        sort: Literal["session", "activity"] = "session",
        harness: RosterText = None,
        host: RosterText = None,
        repository: Annotated[str | None, Query(pattern=REPOSITORY_PATTERN)] = None,
        ref: Annotated[str | None, Query(pattern=REF_KEY_PATTERN)] = None,
        q: RosterText = None,
        fields: str | None = None,
    ):
        return room_store.participants(
            db, current_actor(request, db, selector), room, after_session, limit, online,
            sort=sort, harness=harness, host=host, repository=repository, ref=ref, q=q, fields=fields,
        )

    @app.get("/v1/rooms/{room}/history")
    def history(
        room: UUID,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        after: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        thread_id: UUID | None = None,
        before: str | None = None,
        ref_key: Annotated[str | None, Query(pattern=REF_KEY_PATTERN)] = None,
        sender_role: Literal[
            "pm", "forgejo_pm", "forgejo-pm", "github_pm", "github-pm", "delivery_manager", "delivery-manager", "dm"
        ]
        | None = None,
        kind: MessageKind | None = None,
        sender_session_id: UUID | None = None,
    ):
        return feed.history(
            db,
            current_actor(request, db, selector),
            room,
            cursor(after) if after is not None else None,
            limit,
            thread_id,
            cursor(before) if before is not None else None,
            ref_key,
            sender_role,
            kind,
            sender_session_id,
        )

    @app.get("/v1/rooms/{room}/threads")
    def room_threads(
        room: UUID,
        request: Request,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        status: ThreadStatus = "all",
        ref_only: bool = False,
        before: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ):
        return feed.threads(
            db,
            current_actor(request, db),
            room,
            status=status,
            ref_only=ref_only,
            before=cursor(before) if before is not None else None,
            limit=limit,
        )

    @app.get("/v1/rooms/{room}/attention")
    def attention(
        room: UUID,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        after: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        waiting_for: Literal["me", "others"] | None = None,
    ):
        position = cursor(after) if after is not None else None
        return feed.attention(db, current_actor(request, db, selector), room, position, limit, waiting_for)

    @app.post("/v1/rooms/{room}/state")
    def upsert_state(
        room: UUID,
        payload: StateUpsert,
        token: Annotated[str, Depends(bearer)],
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
    ):
        # A producer credential, never a cookie: authenticate_producer is the only door it opens.
        return state.upsert(db, authenticate_producer(db, token), room, payload)

    @app.get("/v1/rooms/{room}/state")
    def read_state(
        room: UUID,
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        ref_key: Annotated[str | None, Query(pattern=REF_KEY_PATTERN)] = None,
        after_key: Annotated[str | None, Query(pattern=STATE_KEY_PATTERN)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
    ):
        return state.read(db, current_actor(request, db, selector), room, ref_key, after_key, limit)

    @app.get("/v1/events")
    async def events(request: Request, after: str = "0"):
        position = cursor(after)
        header = request.headers.get("last-event-id")
        if header is not None:
            position = cursor(header)  # Both inputs are validated; header wins.

        def read_events(slot: PoolSlot, cursor: int, expected: tuple[UUID, ...] | None):
            # Never suspend an HTTP stream with a database connection or row lock held.
            with pool.acquire(slot) as db:
                return feed.events(db, current_actor(request, db), cursor, expected)

        async def read_batch(cursor: int, expected: tuple[UUID, ...] | None):
            async with pool.reserve() as slot:
                return await run_in_threadpool(read_events, slot, cursor, expected)

        batch = await read_batch(position, None)

        async def _stream():
            nonlocal batch
            started = last_comment = time.monotonic()
            yield ": connected\n\n"
            while True:
                for event in batch["events"]:
                    data = json.dumps(jsonable_encoder(event["data"]), separators=(",", ":"))
                    yield f"id: {event['id']}\nevent: {event['event']}\ndata: {data}\n\n"
                # Bound each connection lifetime; reconnect uses the last durable event ID.
                if time.monotonic() - started >= stream_lifetime:
                    return
                # A full page means the client is behind; poll only once it has caught up.
                if not batch["full"]:
                    await asyncio.sleep(stream_poll)
                try:
                    batch = await read_batch(batch["next_cursor"], batch["rooms"])
                except (ChatError, DatabaseError) as error:
                    code = error.code if isinstance(error, ChatError) else "DATABASE_UNAVAILABLE"
                    level = logging.WARNING if isinstance(error, ChatError) else logging.ERROR
                    _log_handled(level, request, code, 200, error, mid_stream=True)
                    metrics.inc("agent_chat_sse_failures_total", {"code": code})
                    # Headers already went out. This control has no id and cannot advance replay.
                    yield "event: control\ndata: " + json.dumps({"error": {"code": code}}) + "\n\n"
                    return
                if time.monotonic() - last_comment >= 15:
                    yield ": keepalive\n\n"
                    last_comment = time.monotonic()

        async def stream():
            request.state.streaming = True
            metrics.adjust("agent_chat_sse_connections_active", 1)
            try:
                async for chunk in _stream():
                    yield chunk
            finally:
                metrics.adjust("agent_chat_sse_connections_active", -1)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )

    @app.post("/v1/rooms/{room}/messages")
    def message(
        room: UUID,
        payload: Publication,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
        request: Request,
        selector: ByConnectionKey,
        db: Annotated[Connection[dict[str, Any]], Depends(connection)],
        route_by_ref: Annotated[
            bool,
            Query(
                description=(
                    "Route a pr: or lane: key to its granted repository room when every recipient is a member"
                )
            ),
        ] = False,
    ):
        actor = current_actor(request, db, selector)
        with db.transaction():
            event_store.lock(db)
            scope = actor.session_id or actor.principal_id
            effective_room = room
            suggested_room = None
            is_replay = False
            if route_by_ref:
                previous = db.execute(
                    """
                    SELECT m.room_id FROM agent_chat.requests req
                    JOIN agent_chat.messages m ON m.id = req.message_id
                    WHERE req.principal_id = %s AND req.scope_id = %s AND req.key = %s
                    """,
                    (actor.principal_id, scope, key),
                ).fetchone()
                if previous is not None:
                    effective_room = previous["room_id"]
                    is_replay = True
                elif payload.ref_key is not None:
                    target = room_store.routed_room_for_ref(db, actor, payload.ref_key, room_routes)
                    if target is not None and target["id"] != room:
                        if payload.recipients and _recipients_are_members(db, target["id"], payload.recipients):
                            effective_room = target["id"]
                        else:
                            suggested_room = {
                                "id": str(target["id"]),
                                "slug": target["slug"],
                                "label": target["label"],
                            }
            if not is_replay and actor.instance_id is not None:
                sessions.join_for_publication(db, actor, effective_room)
            view = feed.message_view(publish(db, actor, effective_room, key, payload))
            if suggested_room is not None:
                view["suggested_room"] = suggested_room
            return view

    def database_counts(db: Connection[dict[str, Any]]) -> dict[str, Any] | None:
        return db.execute(
            """
            SELECT
              live.instances,
              live.principal_max,
              backlog.pending,
              backlog.oldest_pending,
              (SELECT count(*) FROM agent_chat.recipients r
                 JOIN agent_chat.messages m ON m.id = r.message_id
                WHERE r.uncertainty_reason IS NOT NULL
                  AND r.acknowledged_at IS NULL
                  AND r.replying_message_id IS NULL
                  AND m.sender_session_id IS DISTINCT FROM r.session_id
                  AND m.expires_at > clock_timestamp()) AS uncertain,
              -- The bodies that retention.prune still has to redact. The time is not in WHERE: a volatile clock is no
              -- index condition, so with nothing overdue the scan would also read every retained message.
              (SELECT GREATEST(EXTRACT(EPOCH FROM clock_timestamp() - min(m.expires_at)), 0)::float8
                 FROM agent_chat.messages m WHERE m.body IS NOT NULL) AS retention_overdue
              FROM (SELECT COALESCE(sum(n), 0)::bigint AS instances, COALESCE(max(n), 0) AS principal_max
                      FROM (SELECT count(*) AS n
                              FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
                             WHERE i.ended_at IS NULL
                               AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s)
                             GROUP BY s.principal_id) AS by_principal) AS live,
                   (WITH eligible AS MATERIALIZED (
                  SELECT r.message_id, r.session_id, r.delivery_batch_id, r.stored_at
                    FROM agent_chat.recipients r
                    JOIN agent_chat.messages m ON m.id = r.message_id
                    JOIN agent_chat.threads t ON t.id = m.thread_id
                    JOIN agent_chat.sessions s ON s.id = r.session_id
                    JOIN agent_chat.principals p ON p.id = s.principal_id
                    JOIN agent_chat.memberships member
                      ON member.room_id = m.room_id AND member.session_id = r.session_id
                    JOIN agent_chat.principal_rooms grant_row ON grant_row.room_id = m.room_id
                                                             AND grant_row.principal_id = s.principal_id
            """
            + deliveries.CONSULTATION
            + """
                   WHERE m.kind IN ('question', 'consultation', 'reply')
                     AND NOT p.revoked
                     AND consultation.open
                     AND m.sender_session_id IS DISTINCT FROM r.session_id
                     AND m.body IS NOT NULL
                     AND m.expires_at > clock_timestamp()
                     AND r.handed_at IS NULL
                     AND r.acknowledged_at IS NULL
                     AND r.replying_message_id IS NULL
                     AND r.uncertainty_reason IS NULL
                     AND r.stored_at > clock_timestamp() - make_interval(secs => %(max_age)s)
                )
                -- A recipient in its retry delay is not claimable, so only the age includes it.
                SELECT count(*) FILTER (WHERE r.delivery_batch_id IS NULL OR retry.refusal IS NULL) AS pending,
                       COALESCE(EXTRACT(EPOCH FROM clock_timestamp() - min(r.stored_at) FILTER (
                         WHERE r.session_id IN (
                           SELECT s.id FROM agent_chat.sessions s JOIN agent_chat.instances i ON i.session_id = s.id
                            WHERE NOT s.muted AND i.ended_at IS NULL
                              AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s)
                         )
                       )), 0)::float8 AS oldest_pending
                  FROM eligible AS r
            """
            + deliveries.MEMBER_RETRY
            + """
                 WHERE r.delivery_batch_id IS NULL
                    OR retry.refusal IS NULL
                    OR retry.refusal = 'DELIVERY_BACKOFF') AS backlog
            """,
            {
                **deliveries.consultation_params(),
                **deliveries.retry_params(),
                "lease": LEASE_SECONDS,
                "max_age": DELIVERY_MAX_AGE_SECONDS,
            },
        ).fetchone()

    @app.get("/metrics")
    async def metrics_route(request: Request):
        # The process metrics need no database, so an outage or a full pool leaves out only the database gauges. Those
        # belong to this scrape alone: in `metrics` they would repeat their last value during the outage.
        scrape = Metrics()
        scrape.gauge("agent_chat_pool_slots_in_use", pool.slots_in_use)  # before this scrape takes a slot itself

        def read(slot: PoolSlot) -> dict[str, Any] | None:
            with pool.acquire(slot) as db:
                return database_counts(db)

        counts = None
        try:
            async with pool.reserve() as slot:
                counts = await run_in_threadpool(read, slot)
        except DatabaseError as error:
            _log_handled(logging.ERROR, request, "DATABASE_UNAVAILABLE", 200, error)
        scrape.gauge("agent_chat_database_up", int(counts is not None))
        if counts is not None:
            scrape.gauge("agent_chat_instances_active", counts["instances"])
            scrape.gauge("agent_chat_instances_principal_max", counts["principal_max"])
            scrape.gauge("agent_chat_delivery_pending", counts["pending"])
            scrape.gauge("agent_chat_delivery_oldest_pending_seconds", counts["oldest_pending"])
            scrape.gauge("agent_chat_delivery_uncertain", counts["uncertain"])
            scrape.gauge("agent_chat_retention_overdue_seconds", counts["retention_overdue"])
        return Response(metrics.render() + scrape.render(), media_type="text/plain; version=0.0.4")

    # The two errors that an alert watches exist from the start: increase() cannot see the error that creates a series.
    for route in sorted({UNMATCHED, *(route.path for route in app.routes if isinstance(route, Route))}):
        metrics.inc(
            "agent_chat_http_errors_total", {"route": route, "status": "500", "code": "INTERNAL_ERROR"}, value=0
        )
    metrics.inc(
        "agent_chat_http_errors_total",
        {"route": "/v1/sessions", "status": str(HTTP_ERROR_STATUS["INSTANCE_LIMIT"]), "code": "INSTANCE_LIMIT"},
        value=0,
    )

    return app
