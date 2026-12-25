// The boot id of one native session's joins, shared by every package. This file is the source; each package that uses it
// ships a byte-identical copy as lib/boot.js (#265).
//
// A join whose answer was lost may have registered on the server. Only the same boot id, with the instance token in its
// binding file `<boot id>.json`, can adopt that registration while its lease runs; another id meets BINDING_CONFLICT until
// the lease ends. So a join that ended without a certain answer keeps its id for the next one, as `Adapter._join_boot` in
// agent_chat/adapter.py does. Every other id is used once, and its binding file is removed when its worker has closed: the
// worker removes the file itself when it ends an instance, but not when it was killed or its join failed (#192).
import { randomUUID } from "node:crypto"
import { existsSync, unlinkSync } from "node:fs"
import { join } from "node:path"

// BINDING_CONFLICT and INSTANCE_LIMIT are certain but keep the id too, as the Python adapter does: another instance still holds
// the session, or the principal has no free place. This id is not registered, and its file serves the retry.
const KEEP = new Set(["REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "BINDING_CONFLICT", "INSTANCE_LIMIT"])

export function createBoot(directory) {
  // The newest join attempt. `kept`: its join is unconfirmed, so the next one repeats its id. `open`: its process has not closed.
  let last = { id: null, kept: false, open: false, closed: Promise.resolve() }

  const file = id => join(directory, `${id}.json`)
  // Runs only once the attempt's process has closed. Best effort, like the core's own removal: a file that stays is left to the core's stale sweep.
  function clear(attempt) {
    if (attempt.id === null || attempt.kept) return
    try { unlinkSync(file(attempt.id)) } catch { /* gone, or not removable */ }
  }

  // The kept id will not be used again. Settles once the newest worker has closed and its binding file was removed.
  function drop() {
    const attempt = last
    attempt.kept = false
    return attempt.closed.then(() => clear(attempt))
  }

  return {
    drop,
    // Settles when the next join may start: a kept id waits until the process that used it has closed. Await it before `start`.
    ready: () => (last.kept ? last.closed : Promise.resolve()),
    // Starts a worker with `spawn(id)` and returns { id, worker }. The id is the kept one, unless its binding file is gone: a
    // new token under the same id would only meet BINDING_CONFLICT. An id whose process still runs is never given out again.
    start(spawn) {
      const repeat = last.kept && !last.open && existsSync(file(last.id))
      const id = repeat ? last.id : randomUUID()
      if (!repeat) void drop()
      const attempt = last = { id, kept: false, open: false, closed: Promise.resolve() }
      const worker = spawn(id)
      attempt.open = true
      const ended = () => { attempt.open = false; clear(attempt) }
      attempt.closed = Promise.resolve(worker.closed).then(ended, ended)
      return { id, worker }
    },
    // The newest join failed with `code`. Call it for a join only, before its worker is stopped: a confirmed join keeps nothing.
    failed(code) { last.kept = KEEP.has(code) },
  }
}
