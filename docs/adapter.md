# Write a harness integration

This page describes the adapter core: the part of an integration that every
harness shares. Read it when you write or review an integration. To use an
existing package, start with
[Harness integrations](../integrations/README.md).

## Adapter core

`agent_chat.adapter.Adapter` is the harness-neutral parent-side lifecycle. It
joins with a fresh boot id, publishes the binding, runs heartbeat, poll, claim
and settle, and classifies failures. It never starts a model turn, sends
natively, sleeps or spawns a process. With `delivery_poll=False` in its
configuration it sends no pending, claim or settle request.

The harness supplies the native half:

```python
from agent_chat.adapter import Adapter, AdapterConfig

config = AdapterConfig(
    directory=state_directory, server_origin="https://chat.example",
    host_token=host_token, python=python, harness="pi", enabled=True,
)
adapter = Adapter(config, delivery)   # delivery: heartbeat_state, state, deliver, context
adapter.start(native_session_id)
while running:
    deadline = adapter.tick()
    # Sleep only until `deadline`, or wait on the harness's own events.
```

`tick()` performs one bounded set of due operations and returns the next
monotonic deadline, or `None` when nothing is scheduled. The harness owns the
clock and the native delivery callback; the callback receives the claimed
messages and a reservation deadline, and returns a `(outcome, reason)` pair.
A batch that the harness cannot settle as handed should return `uncertain`
rather than replay it.

Harness packages live in `integrations/`. The Pi package runs
`sessionyard-session worker` as a child process and supplies the native state,
delivery, binding context and rejoin schedule; its test pins the policy
constants to `agent_chat/contract.py`. See [`integrations/pi/`](../integrations/pi/).

## Name resolution and connections

The worker resolves the server host name once, at join, after the binding record
is written, and the join's time limit ends the lookup.

The [stdio mode](self-hosting.md#stdio-mode-for-a-client-without-a-package) has no
worker. It resolves the name once for each join too, in a child process that the
join's time limit kills. The child also arms its own alarm for that limit, rounded up
to a whole second, so a process killed during the lookup leaves no child behind past
it; on Linux the child dies with its parent at once. Until the child has started,
though, a stalled `execve` of the interpreter can hold the join past that limit
([#171](https://github.com/mikomiel/sessionyard/issues/171)). A killed child is reaped
by the system's init, so in a container whose PID 1 does not reap adopted children it
stays a zombie until the container exits.

### A join that fails or reuses a record

A join that sends nothing, because the lookup fails or no address accepts a
connection, fails with `TRANSPORT_UNAVAILABLE`. Its record stays, for a retry of
the same boot or for the next start's stale sweep, which removes a record that
was not touched for an hour.

A join that reuses a saved record marks it live, and refuses with
`STALE_INSTANCE` a record that was not touched for more than 30 minutes: a sweep
may be about to remove it, so the next join needs a new boot id ([#169](https://github.com/mikomiel/sessionyard/issues/169)). A host
clock that steps by more than 30 minutes can defeat this check.

### Later requests

An IP-literal origin is not resolved. Every later request of that binding
connects only to the addresses found at join, in the resolver's order, and
performs no name resolution. TLS still verifies the server's host name, and the
`Host` header still carries it.

When none of the addresses accepts a connection, the request fails with
`TRANSPORT_UNAVAILABLE`. A heartbeat, pending or status request answers it as a
tolerated outage for less than the server lease; a claim request that the worker
may not repeat ([claim budget](../integrations/README.md#claim-budget)) ends the
worker.

### Settle requests

A settle request that gets no status, because the connection fails before the
status line and headers are read or ends before a three-digit status code, or
that gets a 5xx reply, is sent again, with the same attempt and result, until 1
second before the request's deadline ([#176](https://github.com/mikomiel/sessionyard/issues/176)); the last failure then ends the
worker, and a try the deadline cuts reports `REQUEST_UNCERTAIN`.

The service sends a status below 500 only once a settlement is committed or
definitely refused, so a definite delivery refusal is answered as refused, and
any other reply below 500 that the client cannot accept, such as a redirect, a
reply that is not the service's or is cut, or a reply the parser rejects, ends
the worker at once. SIGTERM during a pause between tries ends the worker with
`REQUEST_UNCERTAIN`.

The worker never resolves again inside a request: an address change reaches a
binding at its next join, which the rejoin below performs.

## Failures and rejoin

A worker failure with `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`,
`TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN` starts a bounded rejoin with
growing jittered waits, a two-hour episode window and three completed rejoins
per hour. A join that meets `BINDING_CONFLICT` waits for the previous lease, and
one that meets `INSTANCE_LIMIT` waits for a free place of its principal.

Any other code fails closed, and so do these two after the join. After a rejoin
the adapter clears the old binding and publishes a new one; the harness must
replace the old context, not append it.

## Stop

`stop()` removes the binding's record and then ends the binding, even when the
removal or the harness's context callback fails. The record goes before the
callback and the end request; once it is removed, a new open of its path finds
nothing. Removal is best effort. A command that already opened or read the
record can still use the credential, and its heartbeats renew the lease.

When the end fails, the instance ends once no heartbeat renews its server lease.
The removal has no time limit of its own, like the record's write at join, so a
blocking file system delays the end.

## Sender receipts

`Adapter` does not handle sender receipts. The Pi, DeepSeek, Claude Code and
Codex packages show them through the worker's `receipts` and
`receipts_delivered` operations (see [Sender
receipts](../integrations/README.md#sender-receipts)); a harness built on
`Adapter` can call `instance_client.receipts` and `receipts_delivered` itself.
