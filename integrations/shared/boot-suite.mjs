// The boot id suite (#265, #192). A package whose receiver uses lib/boot.js runs it from test/boot.test.js against its own
// receiver. The worker is a double that keeps real binding files in a temporary state directory and registers with a double
// of the server, which follows agent_chat/sessions.py: one live instance for a session, adopted by the same boot id and token.
import test from "node:test"
import assert from "node:assert/strict"
import { randomUUID } from "node:crypto"
import { existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"

const LEASE_MS = 90_000
const refusal = (workerCode, operation = "join") => Object.assign(new Error(workerCode), { code: "CHAT_WORKER_REFUSED", workerCode, operation })
export const settle = async () => { for (let turn = 0; turn < 5; turn += 1) await new Promise(resolve => setImmediate(resolve)) }

/**
 * `answers[n]` is what join n (0 is the first) answers: "lost" after it registered, a code before it did, "open" for never.
 * The process of join `held` ignores its stop: it ends with `exit()`. `r.notices` has what the user was told, and
 * `r.receiver.look()` returns the binding text that the session has now, or null.
 */
export async function bootRig(t, { createReceiver, harness }, { answers = [], held = null, config = {}, impls = {} } = {}) {
  const directory = mkdtempSync(join(tmpdir(), "boot-"))
  t.after(() => rmSync(directory, { recursive: true, force: true }))
  const file = id => join(directory, `${id}.json`)
  const sibling = file(randomUUID())
  writeFileSync(sibling, "sibling")
  const r = { directory, file, sibling, clock: 1_000_000, row: null, registered: 0, workers: [], beats: [], beat: () => ({}), notices: [], exitCode: null }
  const timers = new Map()
  let timer = 0
  r.retry = async () => { for (const [id, fn] of [...timers]) { timers.delete(id); fn() } await settle() }
  r.ids = () => r.workers.map(worker => worker.id)

  function register(id) {
    if (!existsSync(file(id))) writeFileSync(file(id), randomUUID())
    const token = readFileSync(file(id), "utf8")
    const live = r.row !== null && r.clock - r.row.beat < LEASE_MS
    if (r.row?.id === id) {
      if (r.row.token !== token) throw refusal("BINDING_CONFLICT")
      if (!live) throw refusal("STALE_INSTANCE")
    } else {
      if (live) throw refusal("BINDING_CONFLICT")
      r.row = { id, token, beat: r.clock }
      r.registered += 1
    }
  }
  const startProcess = (_config, { bootId: id }) => {
    const number = r.workers.length
    const answer = answers[number]
    let close
    const worker = { id, closed: new Promise(resolve => { close = resolve }) }
    worker.exit = async () => { close({ code: null, signal: "SIGKILL" }); await settle() }
    worker.stop = () => { if (number !== held) close({ code: 0, signal: null }); return worker.closed }
    worker.request = async (op, fields) => {
      if (op !== "heartbeat") return { messages: [] }
      r.beats.push(id)
      const reply = r.beat(fields)
      r.row.beat = r.clock
      return reply
    }
    worker.ready = (async () => {
      if (answer !== undefined && !["lost", "open"].includes(answer)) {
        writeFileSync(file(id), existsSync(file(id)) ? readFileSync(file(id)) : randomUUID())
        throw refusal(answer)
      }
      register(id)
      if (answer === "lost") throw Object.assign(new Error("deadline"), { code: "REQUEST_UNCERTAIN", operation: "join" })
      if (answer === "open") await new Promise(() => {})
      return { session_id: "session", instance_id: "instance", room_id: "room", host: "synthetic-host", harness, instance_file: file(id) }
    })()
    r.workers.push(worker)
    return worker
  }
  r.receiver = createReceiver(
    { python: "/usr/bin/python3", directory, serverOrigin: "https://chat.example", hostToken: "synthetic-host-token", ...config },
    { sessionId: "session-1", ownerPid: 4242 },
    {
      startProcess, now: () => r.clock, random: () => 0.5, alive: () => true, startTime: () => null,
      setTimeoutImpl: fn => { timers.set(++timer, fn); return timer }, clearTimeoutImpl: id => { timers.delete(id) },
      setIntervalImpl: () => 0, clearIntervalImpl: () => {}, exit: code => { r.exitCode = code },
      notice: text => { r.notices.push(text) }, ...impls,
    },
  )
  void r.receiver.start()
  await settle()
  return r
}

/** The `look` of a package that shows its text in the reply to a hook: what a turn hook gets now. */
export async function lookByHook(receiver, notice) {
  const sent = []
  const link = { closed: false, send: async reply => { sent.push(reply); return true }, next: async () => ({ op: "done", outcome: "written" }) }
  await receiver.handle({ op: "turn", event: "prompt", permission_mode: "default" }, link)
  if (sent[0].message) notice(sent[0].message)
  return sent[0].context ?? null
}

export function runBootSuite(label, options) {
  const it = (name, fn) => test(`${label}: ${name}`, fn)
  const rig = (t, answers, held) => bootRig(t, options, { answers, held })
  const has = (r, number) => existsSync(r.file(r.ids()[number]))

  it("a join that registered and lost its answer is adopted by the retry, and the first heartbeat goes out at once", async t => {
    const r = await rig(t, ["lost"])
    r.clock += 60_000 // inside the lease of the registration
    await r.retry()
    assert.equal(r.workers.length, 2)
    assert.equal(r.ids()[1], r.ids()[0])
    assert.equal(r.registered, 1, "the retry adopted the registration")
    assert.deepEqual(r.beats, [r.ids()[0]], "no timer ran between the adoption and this heartbeat")
    assert.ok(has(r, 0))
    assert.notEqual(r.receiver.state(), "offline")
  })

  for (const code of ["REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "BINDING_CONFLICT", "INSTANCE_LIMIT"]) {
    it(`a join that failed with ${code} is repeated with its boot id and its token, every time`, async t => {
      const r = await rig(t, [code, code])
      const token = readFileSync(r.file(r.ids()[0]), "utf8")
      await r.retry()
      await r.retry()
      assert.deepEqual(r.ids(), Array(3).fill(r.ids()[0]))
      assert.equal(r.row.token, token)
    })
  }

  it("a join that finds no free place says so once and has no binding, and the same session joins when a place is free", async t => {
    const full = "INSTANCE_LIMIT"
    const r = await rig(t, [full, full])
    const told = () => r.notices.filter(text => text.includes(full))
    for (const tries of [1, 2]) {
      assert.equal(await r.receiver.look(), null)
      assert.equal(await r.receiver.look(), null)
      assert.deepEqual([r.workers.length, r.registered], [tries, 0])
      assert.equal(told().length, 1)
      if (tries === 1) await r.retry()
    }
    await r.retry()
    assert.equal(r.registered, 1)
    assert.match(await r.receiver.look(), new RegExp(r.ids()[2]))
    assert.equal(told().length, 1)
    assert.notEqual(r.receiver.state(), "offline")
  })

  it("another failure in the same wait does not remove the notice before the session shows it", async t => {
    const r = await rig(t, ["INSTANCE_LIMIT", "TRANSPORT_UNAVAILABLE"])
    await r.retry()
    assert.equal(r.workers.length, 2)
    assert.equal(await r.receiver.look(), null)
    assert.equal(r.notices.filter(text => text.includes("INSTANCE_LIMIT")).length, 1)
  })

  it("a session that lost its instance and then finds no free place is told again", async t => {
    const r = await rig(t, ["INSTANCE_LIMIT", undefined, "INSTANCE_LIMIT"])
    await r.receiver.look()
    r.beat = () => { throw refusal("STALE_INSTANCE", "heartbeat") }
    await r.retry()
    await r.retry()
    assert.equal(await r.receiver.look(), null)
    assert.equal(r.workers.length, 3)
    assert.equal(r.notices.filter(text => text.includes("INSTANCE_LIMIT")).length, 2)
  })

  it("REGISTRATION_LIMIT at a join, and INSTANCE_LIMIT at a heartbeat, start no rejoin", async t => {
    const refused = await rig(t, ["REGISTRATION_LIMIT"])
    assert.equal(refused.receiver.state(), "offline")
    await refused.retry()
    assert.equal(refused.workers.length, 1)
    const joined = await rig(t, ["INSTANCE_LIMIT"])
    joined.beat = () => { throw refusal("INSTANCE_LIMIT", "heartbeat") }
    await joined.retry()
    assert.equal(joined.registered, 1)
    assert.equal(joined.receiver.state(), "offline")
    await joined.retry()
    assert.equal(joined.workers.length, 2)
  })

  it("a retry waits until the worker that used the boot id has closed", async t => {
    const r = await rig(t, ["lost"], 0)
    await r.retry()
    assert.equal(r.workers.length, 1, "the back-off is over, but the process still runs")
    await r.workers[0].exit()
    assert.deepEqual(r.ids(), [r.ids()[0], r.ids()[0]])
  })

  it("STALE_INSTANCE drops the boot id: its file goes and the next join uses a new one", async t => {
    const r = await rig(t, ["lost"])
    r.clock += LEASE_MS
    await r.retry()
    assert.equal(r.ids()[1], r.ids()[0])
    assert.equal(has(r, 0), false)
    await r.retry()
    assert.notEqual(r.ids()[2], r.ids()[0])
    assert.equal(r.registered, 2)
    assert.ok(has(r, 2))
  })

  it("any other refusal drops the boot id and removes its file, and no other", async t => {
    const r = await rig(t, ["REQUEST_UNCERTAIN", "UNAUTHENTICATED"])
    await r.retry()
    assert.equal(r.receiver.state(), "offline")
    assert.equal(has(r, 1), false)
    assert.equal(readFileSync(r.sibling, "utf8"), "sibling")
  })

  it("a rejoin episode that runs out drops the boot id when chat latches off", async t => {
    const r = await rig(t, ["lost"])
    r.clock += 7_200_000
    await r.retry()
    assert.equal(r.workers.length, 1)
    assert.equal(r.receiver.state(), "offline")
    assert.equal(has(r, 0), false)
  })

  it("a caller that does not wait gets a new boot id, never the one of a process that runs", async t => {
    const directory = mkdtempSync(join(tmpdir(), "boot-"))
    t.after(() => rmSync(directory, { recursive: true, force: true }))
    const boot = options.createBoot(directory)
    const running = () => ({ closed: new Promise(() => {}) })
    const first = boot.start(running)
    writeFileSync(join(directory, `${first.id}.json`), "token")
    boot.failed("REQUEST_UNCERTAIN")
    assert.notEqual(boot.start(running).id, first.id)
    await settle()
    assert.ok(existsSync(join(directory, `${first.id}.json`)))
  })

  it("a boot id whose binding file is gone is not repeated", async t => {
    const r = await rig(t, ["REQUEST_UNCERTAIN"])
    unlinkSync(r.file(r.ids()[0]))
    await r.retry()
    assert.notEqual(r.ids()[1], r.ids()[0])
  })

  it("a binding file that was replaced is refused by the worker, and only its name is removed", async t => {
    const r = await rig(t, ["REQUEST_UNCERTAIN", "BINDING_FILE_UNSAFE"])
    unlinkSync(r.file(r.ids()[0]))
    symlinkSync(r.sibling, r.file(r.ids()[0]))
    await r.retry()
    assert.equal(r.receiver.state(), "offline")
    assert.equal(has(r, 0), false)
    assert.ok(existsSync(r.sibling))
  })

  it("a confirmed boot id is never repeated, an adopted one included, whatever ends its instance", async t => {
    const r = await rig(t, ["lost"])
    r.beat = () => { throw refusal("REQUEST_UNCERTAIN", "heartbeat") }
    await r.retry()
    assert.equal(r.ids()[1], r.ids()[0])
    assert.equal(has(r, 1), false)
    r.clock += LEASE_MS
    r.beat = () => ({})
    await r.retry()
    assert.notEqual(r.ids()[2], r.ids()[1])
    assert.ok(has(r, 2))
  })

  it("a session end during the back-off removes the binding file, and nothing revives the boot id", async t => {
    const r = await rig(t, ["lost"])
    assert.ok(has(r, 0))
    await r.receiver.shutdown()
    assert.equal(r.exitCode, 0)
    assert.equal(has(r, 0), false)
    assert.ok(existsSync(r.sibling))
    await r.retry()
    assert.equal(r.workers.length, 1)
  })

  for (const [when, answer] of [["while a retry waits for the old worker", "lost"], ["during a join", "open"]]) {
    it(`a session end ${when} removes the binding file only after the process has closed`, async t => {
      const r = await rig(t, [answer], 0)
      if (answer === "lost") await r.retry()
      const ended = r.receiver.shutdown()
      await settle()
      assert.equal(r.exitCode, null)
      assert.ok(has(r, 0))
      await r.workers[0].exit()
      await ended
      assert.equal(r.exitCode, 0)
      assert.equal(has(r, 0), false)
      assert.equal(r.workers.length, 1)
    })
  }

  it("a worker that dies leaves no binding file, and its sibling's stays (#192)", async t => {
    const r = await rig(t)
    assert.ok(has(r, 0), "a live worker's file stays")
    await r.workers[0].exit()
    assert.equal(r.receiver.state(), "offline")
    assert.equal(has(r, 0), false)
    assert.ok(existsSync(r.sibling))
  })
}
