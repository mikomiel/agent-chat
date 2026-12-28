// The transport suite (#323). Each package with a receiver runs it from test/ipc.test.js against its own lib/ipc.js, so one
// set of pins covers the framing, the ownership of the socket path, the bind lock and the connect-or-start handshake in both.
// A package passes its harness name, the longest state directory that its README documents, in bytes, the URL of its
// lib/ipc.js and `processStartTime` of its lib/process.js. Tests of a rule that only one package has (Codex's trust in the path) stay in that package.
import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { createHash } from "node:crypto"
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync, unlinkSync, utimesSync, writeFileSync } from "node:fs"
import net from "node:net"
import { createInterface } from "node:readline"
import { tmpdir } from "node:os"
import { join } from "node:path"

export function privateDirectory() {
  const dir = mkdtempSync(join(tmpdir(), "acc-"))
  chmodSync(dir, 0o700)
  return dir
}
export const cleanup = dir => rmSync(dir, { recursive: true, force: true })

// A socket file with no listener behind it: what a killed receiver leaves.
async function staleSocket(socket) {
  const child = spawn(process.execPath, ["-e",
    "require('node:net').createServer().listen(process.argv[1], () => console.log('up'))", socket],
  { stdio: ["ignore", "pipe", "ignore"] })
  await new Promise(resolve => child.stdout.once("data", resolve))
  const exited = new Promise(resolve => child.once("exit", resolve))
  child.kill("SIGKILL")
  await exited
  assert.ok(statSync(socket).isSocket(), "a killed process leaves its socket file")
}

// A private directory below `base` for which `<directory>/<name>` is exactly `bytes` bytes long, or null when the
// temporary directory leaves no room for it.
export function directoryFor(base, bytes, name) {
  const room = bytes - Buffer.byteLength(base) - Buffer.byteLength(name) - 2
  if (room < 1 || room > 255) return null
  const directory = join(base, "d".repeat(room))
  mkdirSync(directory, { mode: 0o700 })
  chmodSync(directory, 0o700)
  return { directory, socket: join(directory, name) }
}
export const baseDirectory = () => realpathSync(privateDirectory())

// A connect double: it refuses until `start` ran, then answers.
function startable() {
  const state = { started: 0, up: false, connects: 0 }
  return {
    state,
    start: () => { state.started += 1; setImmediate(() => { state.up = true }) },
    connectImpl: async () => {
      state.connects += 1
      if (!state.up) throw Object.assign(new Error("absent"), { code: "ENOENT" })
      return { call() {}, close() {}, link: true }
    },
  }
}
export const fastClock = () => {
  let clock = 0
  return { now: () => clock, sleep: async ms => { clock += ms; await new Promise(resolve => setImmediate(resolve)) } }
}

// Real processes: the reading and the removal are separate system calls, so only real contention shows the race.
// The contenders stay up between rounds and are told when to start, so a round costs milliseconds.
// One long-lived child that runs `script` and answers each command line on its standard output. `next` resolves its next
// reply, and rejects when the child has exited without one or says nothing for `waitMs`, so a contender that dies
// fails its round instead of leaving the test to wait for the runner's timeout.
function contender(script, waitMs = 10_000) {
  const child = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["pipe", "pipe", "ignore"] })
  const lines = []
  const waiting = []
  let gone = null
  createInterface({ input: child.stdout }).on("line", line => { const reader = waiting.shift(); if (reader) reader.resolve(line); else lines.push(line) })
  child.once("close", (code, signal) => { // after its output was read to the end
    gone = new Error(`contender ${child.pid} exited (${code ?? signal}) without replying`)
    for (const reader of waiting.splice(0)) reader.reject(gone)
  })
  const next = () => new Promise((resolve, reject) => {
    const line = lines.shift()
    if (line !== undefined) return resolve(line)
    if (gone) return reject(gone)
    const timer = setTimeout(() => reject(new Error(`contender ${child.pid} did not reply within ${waitMs} ms`)), waitMs)
    waiting.push({ resolve: reply => { clearTimeout(timer); resolve(reply) }, reject: error => { clearTimeout(timer); reject(error) } })
  })
  return { child, next }
}

export function runIpcSuite(harness, ipc, { longestDirectory, moduleUrl, processStartTime }) {
  const { assertPrivateDirectory, connect, connectOrStart, MAX_LINE, paths, serve } = ipc
  const limit = longestDirectory + Buffer.byteLength(`/${harness}-0123456789abcdef.sock`)

  test("socket and lock paths are stable per session and stay inside the directory", () => {
    const dir = privateDirectory()
    try {
      const first = paths(dir, "session-1")
      assert.deepEqual(paths(dir, "session-1"), first)
      assert.notEqual(paths(dir, "session-2").socket, first.socket)
      assert.ok(first.socket.startsWith(`${dir}/${harness}-`) && first.socket.endsWith(".sock"))
      assert.ok(first.lock.startsWith(`${dir}/${harness}-`) && first.lock.endsWith(".lock"))
      assert.doesNotMatch(first.socket, /session-1/)
    } finally { cleanup(dir) }
  })

  test("a directory that leaves no room for a socket name is refused", () => {
    assert.throws(() => paths(`/tmp/${"d".repeat(120)}`, "session-1"), { code: "CHAT_SOCKET_PATH" })
  })

  test("only a private directory owned by this user may hold the socket", () => {
    const dir = privateDirectory()
    try {
      assertPrivateDirectory(dir)
      chmodSync(dir, 0o755)
      assert.throws(() => assertPrivateDirectory(dir), { code: "CHAT_SOCKET_DIRECTORY" })
      chmodSync(dir, 0o770)
      assert.throws(() => assertPrivateDirectory(dir), { code: "CHAT_SOCKET_DIRECTORY" })
      chmodSync(dir, 0o700)
      const link = join(dir, "link")
      symlinkSync(dir, link)
      assert.throws(() => assertPrivateDirectory(link), { code: "CHAT_SOCKET_DIRECTORY" })
      assert.throws(() => assertPrivateDirectory(join(dir, "missing")), { code: "ENOENT" })
    } finally { cleanup(dir) }
  })

  test("a socket serves one request per connection and is owner-only", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const listener = await serve(socket, async (first, link) => { await link.send({ echo: first.value }) })
    try {
      assert.equal(statSync(socket).mode & 0o777, 0o600)
      const link = await connect(socket)
      assert.deepEqual(await link.call({ value: 7 }, 2000), { echo: 7 })
      link.close()
    } finally { listener.close(); cleanup(dir) }
  })

  test("a handler can read follow-up frames from the same connection", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    let seen
    const listener = await serve(socket, async (first, link) => {
      await link.send({ ready: first.op })
      seen = await link.next(2000)
      await link.send({ ok: true })
    })
    try {
      const link = await connect(socket)
      assert.deepEqual(await link.call({ op: "turn" }, 2000), { ready: "turn" })
      assert.deepEqual(await link.call({ op: "done" }, 2000), { ok: true })
      assert.deepEqual(seen, { op: "done" })
      link.close()
    } finally { listener.close(); cleanup(dir) }
  })

  test("a client that connected just before the close still gets its reply", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const listener = await serve(socket, async (first, link) => { await link.send({ echo: first.value }) })
    try {
      const connecting = connect(socket) // in the backlog: the event loop has not accepted it yet
      listener.close()
      const link = await connecting
      assert.deepEqual(await link.call({ value: 7 }, 2000), { echo: 7 })
      link.close()
      await assert.rejects(connect(socket), { code: "ENOENT" }, "the path is gone at once")
    } finally { cleanup(dir) }
  })

  test("a malformed, non-object or oversized frame ends the connection", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    let handled = 0
    const listener = await serve(socket, async () => { handled += 1 })
    const closes = payload => new Promise(resolve => {
      const raw = net.createConnection(socket)
      raw.on("error", () => {})
      raw.on("close", () => resolve(true))
      raw.on("connect", () => raw.write(payload))
    })
    try {
      assert.equal(await closes("{not json\n"), true)
      assert.equal(await closes("[1,2]\n"), true)
      assert.equal(await closes("null\n"), true)
      assert.equal(await closes(`{"pad":"${"x".repeat(MAX_LINE + 10)}"}\n`), true)
      assert.equal(handled, 0)
    } finally { listener.close(); cleanup(dir) }
  })

  test("a live receiver is never taken over", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const listener = await serve(socket, async () => {})
    try {
      await assert.rejects(serve(socket, async () => {}), { code: "CHAT_RECEIVER_RUNNING" })
      const link = await connect(socket)
      link.close()
    } finally { listener.close(); cleanup(dir) }
  })

  test("a path that is not a socket is never replaced", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      writeFileSync(socket, "not a socket")
      await assert.rejects(serve(socket, async () => {}), { code: "CHAT_SOCKET_UNSAFE" })
    } finally { cleanup(dir) }
  })

  test("the socket left by a killed receiver is replaced", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      await staleSocket(socket)
      const listener = await serve(socket, async (first, link) => { await link.send({ fresh: true }) })
      try {
        const link = await connect(socket)
        assert.deepEqual(await link.call({}, 2000), { fresh: true })
        link.close()
      } finally { listener.close() }
    } finally { cleanup(dir) }
  })

  // The path is free on a first start, and holds a dead socket file after a killed receiver.
  for (const found of ["a free path", "one dead socket"]) {
    test(`two receivers that start at once on ${found} leave exactly one live listener`, async () => {
      const dir = privateDirectory()
      const { socket } = paths(dir, "session-1")
      try {
        if (found === "one dead socket") await staleSocket(socket)
        const answers = ["first", "second"]
        const attempts = await Promise.allSettled(answers.map(name => serve(socket, async (_request, link) => { await link.send({ name }) })))
        const won = attempts.filter(attempt => attempt.status === "fulfilled")
        const lost = attempts.filter(attempt => attempt.status === "rejected")
        try {
          assert.equal(won.length, 1, "one receiver binds")
          assert.equal(lost[0].reason.code, "CHAT_RECEIVER_RUNNING", "the other stops as a running receiver")
          const link = await connect(socket)
          assert.ok(answers.includes((await link.call({}, 2000)).name), "the surviving listener is the one that answers")
          link.close()
        } finally { for (const attempt of won) attempt.value.close() }
        assert.throws(() => statSync(`${socket}.bind`), { code: "ENOENT" }, "the bind lock is released")
      } finally { cleanup(dir) }
    })
  }

  test("only a refused connection proves the listener gone: any other probe result is a running receiver", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      await staleSocket(socket)
      for (const code of ["CHAT_RECEIVER_TIMEOUT", "EAGAIN", "EACCES", "ECONNRESET"]) {
        const inconclusive = async () => { throw Object.assign(new Error(code), { code }) }
        await assert.rejects(serve(socket, async () => {}, { connectImpl: inconclusive }), { code: "CHAT_RECEIVER_RUNNING" }, code)
        assert.ok(statSync(socket).isSocket(), `${code}: the path was not unlinked`)
        assert.throws(() => statSync(`${socket}.bind`), { code: "ENOENT" }, `${code}: the bind lock is released`)
      }
      const listener = await serve(socket, async () => {})
      listener.close()
    } finally { cleanup(dir) }
  })

  // A real probe of a live receiver that does not answer within the probe's limit. The probe and the listener share this
  // process, which is blocked for longer than that limit from inside a `setImmediate` callback: the event loop runs its
  // timers before it polls for the connection, so the probe always times out.
  test("a probe that times out does not remove the socket of a live receiver", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const listener = await serve(socket, async (_request, link) => { await link.send({ owner: "live" }) })
    let probed
    const connectImpl = (...args) => connect(...args).catch(error => { probed = error.code; throw error })
    try {
      const second = await new Promise(resolve => setImmediate(() => {
        const started = serve(socket, async () => {}, { connectImpl })
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 700)
        resolve(started.then(late => { late.close(); return "bound" }, error => error.code))
      }))
      assert.equal(second, "CHAT_RECEIVER_RUNNING")
      assert.equal(probed, "CHAT_RECEIVER_TIMEOUT", "the probe really timed out")
      const link = await connect(socket)
      assert.deepEqual(await link.call({}, 2000), { owner: "live" }, "the live receiver keeps its socket")
      link.close()
    } finally { listener.close(); cleanup(dir) }
  })

  // ---- closing a listener ----------------------------------------------------------------------------------------
  // A Node listener unlinks, when it closes, the name it was bound under. The receiver binds under a private name, so
  // a receiver that closes after its successor took the path cannot remove the successor's socket.

  test("a receiver that closes after its successor bound the path leaves the successor's socket", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      const old = await serve(socket, async (_request, link) => { await link.send({ owner: "old" }) })
      unlinkSync(socket) // the old path goes (a cleaner, an operator), and a successor takes it while the old receiver still runs
      const successor = await serve(socket, async (_request, link) => { await link.send({ owner: "successor" }) })
      try {
        old.close()
        const link = await connect(socket)
        assert.deepEqual(await link.call({}, 2000), { owner: "successor" }, "the successor's socket still exists and answers")
        link.close()
      } finally { successor.close() }
      assert.deepEqual(readdirSync(dir), [], "and its own close removes it")
    } finally { cleanup(dir) }
  })

  // Removing the path takes two system calls, a check and an unlink, and a successor publishes its socket under the bind
  // lock. So the old receiver removes under that lock too, and when the lock is held it removes nothing.
  test("a close that finds the bind lock held leaves the public path and the lock alone, and still closes the listener", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      const old = await serve(socket, async (_request, link) => { await link.send({ owner: "old" }) })
      const line = `${process.pid} ${processStartTime(process.pid) ?? "-"} successor` // a successor is publishing: it holds the lock
      writeFileSync(gate, line)
      old.close()
      assert.ok(statSync(socket).isSocket(), "the path is left for the lock holder: it may already be the successor's")
      assert.equal(readFileSync(gate, "utf8"), line, "and the lock is not the old receiver's to remove")
      await new Promise(resolve => setImmediate(() => setImmediate(resolve))) // the turn that a close gives its backlog
      await assert.rejects(connect(socket), { code: "ECONNREFUSED" }, "the listener itself is closed")
      unlinkSync(gate) // the lock holder is done; the dead socket file it leaves is the next serve's to recover
      const next = await attempt(socket)
      try { assert.ok(next.listener, next.code) } finally { next.listener?.close() }
    } finally { cleanup(dir) }
  })

  test("a close takes the bind lock only for its own check and releases it", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      const old = await serve(socket, async (_request, link) => { await link.send({ owner: "old" }) })
      old.close()
      assert.deepEqual(readdirSync(dir), [], "no socket and no lock are left")
      const next = await attempt(socket)
      try { assert.ok(next.listener, "a successor takes the path at once") } finally { next.listener?.close() }
    } finally { cleanup(dir) }
  })

  test("a listener leaves only its socket in the directory while it runs, and nothing once it is closed", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      const listener = await serve(socket, async (_request, link) => { await link.send({ ok: true }) })
      assert.deepEqual(readdirSync(dir), [socket.split("/").pop()], "no private bind name and no lock are left")
      assert.equal(statSync(socket).mode & 0o777, 0o600)
      const link = await connect(socket)
      assert.deepEqual(await link.call({}, 2000), { ok: true })
      link.close()
      listener.close()
      listener.close() // closing twice is harmless, and still removes nothing that is not its own
      assert.deepEqual(readdirSync(dir), [])
    } finally { cleanup(dir) }
  })

  // ---- the bind lock ---------------------------------------------------------------------------------------------
  // The lock line is `<pid> <start time, or -> <token>`; a lock is taken over only when that exact process is gone.

  const age = (path, ms = 60_000) => { const old = new Date(Date.now() - ms); utimesSync(path, old, old) }
  const attempt = (socket, options) => serve(socket, async (_request, link) => { await link.send({ pid: process.pid }) }, options)
    .then(listener => ({ listener }), error => ({ code: error.code }))
  async function deadPid() {
    const child = spawn(process.execPath, ["-e", ""], { stdio: "ignore" })
    await new Promise(resolve => child.once("exit", resolve))
    return child.pid
  }
  const leftovers = dir => readdirSync(dir).filter(name => name.includes(".bind"))

  test("a lock whose holder line cannot be read counts as held, whatever its age", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      for (const line of ["", "not a holder line", "1234", "0 - t", "abc - t", `${process.pid} - t extra`]) {
        writeFileSync(gate, line)
        for (const old of [false, true]) {
          if (old) age(gate)
          const result = await attempt(socket)
          try { assert.equal(result.code, "CHAT_RECEIVER_RUNNING", JSON.stringify(line)) } finally { result.listener?.close() }
          assert.equal(readFileSync(gate, "utf8"), line, "the other receiver's lock is not ours to remove")
        }
        unlinkSync(gate)
      }
    } finally { cleanup(dir) }
  })

  test("a lock held by a running process is never taken over, however old it is", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      const line = `${process.pid} ${processStartTime(process.pid) ?? "-"} token`
      writeFileSync(gate, line)
      age(gate, 3_600_000)
      const result = await attempt(socket)
      try { assert.equal(result.code, "CHAT_RECEIVER_RUNNING") } finally { result.listener?.close() }
      assert.equal(readFileSync(gate, "utf8"), line)
    } finally { cleanup(dir) }
  })

  test("a lock whose holder is gone is taken over at once, and leaves nothing behind", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      writeFileSync(gate, `${await deadPid()} - token`) // fresh: the holder's death is the proof, not the age
      const result = await attempt(socket)
      assert.ok(result.listener, result.code)
      try {
        const link = await connect(socket)
        assert.deepEqual(await link.call({}, 2000), { pid: process.pid })
        link.close()
      } finally { result.listener.close() }
      assert.deepEqual(leftovers(dir), [], "no lock and no retired name is left")
    } finally { cleanup(dir) }
  })

  // The documented limit: a receiver killed between linking the retired name and unlinking the lock leaves both behind.
  // Age does not clear them, because an age rule is what let two receivers hold the lock.
  test("a retired name left by a killed takeover makes later receivers stand back, and nothing is removed", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      const line = `${await deadPid()} - token`
      const retired = `${gate}.retired-${createHash("sha256").update(line).digest("hex").slice(0, 16)}`
      writeFileSync(gate, line)
      writeFileSync(retired, line)
      age(gate, 3_600_000)
      age(retired, 3_600_000)
      const result = await attempt(socket)
      try { assert.equal(result.code, "CHAT_RECEIVER_RUNNING") } finally { result.listener?.close() }
      assert.equal(readFileSync(gate, "utf8"), line)
      assert.equal(readFileSync(retired, "utf8"), line)
    } finally { cleanup(dir) }
  })

  test("a pid that now belongs to another process is not the holder: the start time tells them apart", async t => {
    const start = processStartTime(process.pid)
    if (start === null) return t.skip("no /proc: the holder is checked by pid alone")
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      writeFileSync(`${socket}.bind`, `${process.pid} ${Number(start) + 1} token`)
      const result = await attempt(socket)
      try { assert.ok(result.listener, result.code) } finally { result.listener?.close() }
    } finally { cleanup(dir) }
  })

  // The contender decides from a reading of the lock, and a successor can take over before it acts. `alive` runs between
  // the reading and the removal, so the swap happens exactly there.
  test("a contender with an old reading of the lock cannot remove its successor's lock", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const gate = `${socket}.bind`
    try {
      writeFileSync(gate, `${await deadPid()} - old`)
      const successor = `${process.pid} - successor`
      let swapped = false
      const alive = pid => {
        if (!swapped) { swapped = true; unlinkSync(gate); writeFileSync(gate, successor); return false }
        return pid === process.pid
      }
      const result = await attempt(socket, { alive })
      try { assert.equal(result.code, "CHAT_RECEIVER_RUNNING") } finally { result.listener?.close() }
      assert.ok(swapped)
      assert.equal(readFileSync(gate, "utf8"), successor, "the successor's lock is still there, whole")
      assert.deepEqual(leftovers(dir), [`${socket.split("/").pop()}.bind`], "and nothing else is")
    } finally { cleanup(dir) }
  })

  test("a contender that exits without replying, or stays silent, fails its round instead of hanging", async () => {
    const dies = contender("process.stdin.once('data', () => process.exit(3))", 2000)
    const silent = contender("setInterval(() => {}, 1000)", 200)
    try {
      dies.child.stdin.write("go\n")
      await assert.rejects(dies.next(), /exited \(3\) without replying/)
      await assert.rejects(dies.next(), /exited \(3\) without replying/, "a later wait on the dead child fails at once too")
      await assert.rejects(silent.next(), /did not reply within 200 ms/)
    } finally {
      for (const { child } of [dies, silent]) child.kill("SIGKILL")
    }
  })

  test("receivers in separate processes that all find the same dead lock and dead socket leave exactly one live listener", async () => {
    const script = `
      import { createInterface } from "node:readline"
      import { serve } from ${JSON.stringify(moduleUrl.href)}
      let listener = null
      for await (const line of createInterface({ input: process.stdin })) {
        const [command, socket, goAt] = line.split(" ")
        if (command === "release") { listener?.close(); listener = null; console.log("released"); continue }
        while (Date.now() < Number(goAt)) { /* every contender leaves the gate together */ }
        try { listener = await serve(socket, async (_request, link) => { await link.send({ pid: process.pid }) }); console.log("bound") }
        catch (error) { console.log(error.code ?? "error") }
      }
    `
    const ROUNDS = 30
    const dir = privateDirectory()
    const contenders = []
    try {
      // One killed process leaves a dead socket file for every round.
      const sockets = Array.from({ length: ROUNDS }, (_unused, round) => join(dir, `round-${round}.sock`))
      const killed = spawn(process.execPath, ["-e",
        "const net = require('node:net'); const paths = process.argv.slice(1); let up = 0; for (const path of paths) net.createServer().listen(path, () => { if (++up === paths.length) console.log('up') })",
        ...sockets], { stdio: ["ignore", "pipe", "ignore"] })
      await new Promise(resolve => killed.stdout.once("data", resolve))
      const exited = new Promise(resolve => killed.once("exit", resolve))
      killed.kill("SIGKILL")
      await exited
      const dead = await deadPid()
      for (let index = 0; index < 8; index += 1) contenders.push(contender(script))
      for (const [round, socket] of sockets.entries()) {
        writeFileSync(`${socket}.bind`, `${dead} - token`)
        age(`${socket}.bind`)
        const goAt = Date.now() + 25
        for (const { child } of contenders) child.stdin.write(`go ${socket} ${goAt}\n`)
        const said = await Promise.all(contenders.map(({ next }) => next()))
        const winners = contenders.filter((_contender, index) => said[index] === "bound")
        assert.equal(winners.length, 1, `round ${round}: ${JSON.stringify(said)}`)
        assert.ok(said.every(word => word === "bound" || word === "CHAT_RECEIVER_RUNNING"), JSON.stringify(said))
        const link = await connect(socket)
        assert.deepEqual(await link.call({}, 2000), { pid: winners[0].child.pid }, `round ${round}: the listener on the path is the winner's`)
        link.close()
        for (const { child } of contenders) child.stdin.write("release\n")
        await Promise.all(contenders.map(({ next }) => next()))
      }
    } finally {
      for (const { child } of contenders) { child.stdin.end(); child.kill("SIGKILL") }
      await Promise.all(contenders.map(({ child }) => new Promise(resolve => (child.exitCode === null && child.signalCode === null ? child.once("exit", resolve) : resolve()))))
      cleanup(dir)
    }
  })

  test("closing the listener removes the socket so a resumed session can bind another", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    try {
      const first = await serve(socket, async () => {})
      first.close()
      assert.throws(() => statSync(socket), { code: "ENOENT" })
      const second = await serve(socket, async () => {})
      second.close()
    } finally { cleanup(dir) }
  })

  test("a connect to nothing fails with a code the caller can read", async () => {
    const dir = privateDirectory()
    try { await assert.rejects(connect(paths(dir, "session-1").socket), { code: "ENOENT" }) }
    finally { cleanup(dir) }
  })

  test("an existing receiver is used without starting another", async () => {
    const dir = privateDirectory()
    const { state, start, connectImpl } = startable()
    state.up = true
    try {
      const link = await connectOrStart(paths(dir, "s"), { start, connectImpl, ...fastClock() })
      assert.equal(link.link, true)
      assert.equal(state.started, 0)
    } finally { cleanup(dir) }
  })

  test("a missing receiver is started once and the hook connects to it", async () => {
    const dir = privateDirectory()
    const { state, start, connectImpl } = startable()
    try {
      const link = await connectOrStart(paths(dir, "s"), { start, connectImpl, ...fastClock() })
      assert.equal(link.link, true)
      assert.equal(state.started, 1)
    } finally { cleanup(dir) }
  })

  test("concurrent hooks start one receiver between them", async () => {
    const dir = privateDirectory()
    const { state, start, connectImpl } = startable()
    const clock = fastClock()
    try {
      const where = paths(dir, "s")
      const links = await Promise.all([1, 2, 3].map(() => connectOrStart(where, { start, connectImpl, ...clock })))
      assert.equal(links.length, 3)
      assert.equal(state.started, 1)
    } finally { cleanup(dir) }
  })

  test("a stale start lock is taken over, a fresh one is respected", async () => {
    const dir = privateDirectory()
    const where = paths(dir, "s")
    try {
      writeFileSync(where.lock, "")
      const old = new Date(Date.now() - 120_000)
      utimesSync(where.lock, old, old)
      const stale = startable()
      await connectOrStart(where, { ...stale, ...fastClock(), now: Date.now })
      assert.equal(stale.state.started, 1)

      writeFileSync(where.lock, "")
      const fresh = startable()
      await assert.rejects(
        connectOrStart(where, { ...fresh, ...fastClock(), now: (() => { let t = Date.now(); return () => (t += 1000) })(), startMs: 3000 }),
        { code: "CHAT_RECEIVER_UNAVAILABLE" },
      )
      assert.equal(fresh.state.started, 0, "a fresh lock means another hook is already starting it")
    } finally { cleanup(dir) }
  })

  test("a two-chunk oversized line destroys the socket before JSON.parse runs", async () => {
    const dir = privateDirectory()
    const { socket } = paths(dir, "session-1")
    const listener = await serve(socket, async () => {})
    const origParse = JSON.parse
    const lengths = []
    JSON.parse = function wrapped(text, reviver) {
      if (typeof text === "string") lengths.push(text.length)
      return origParse.call(this, text, reviver)
    }
    try {
      const payload = JSON.stringify({ a: "x".repeat(MAX_LINE + 4096) }) + "\n"
      const chunk1 = payload.slice(0, MAX_LINE)
      const chunk2 = payload.slice(MAX_LINE)
      let sentSecond = false
      await new Promise(resolve => {
        let timer = null
        const raw = net.createConnection(socket, () => {
          raw.write(chunk1)
          timer = setTimeout(() => { sentSecond = true; raw.write(chunk2) }, 20)
        })
        raw.on("error", () => {})
        raw.on("close", () => { if (timer) clearTimeout(timer); resolve() })
      })
      assert.equal(sentSecond, true)
      assert.deepEqual(lengths, [])
    } finally {
      JSON.parse = origParse
      listener.close()
      cleanup(dir)
    }
  })

  test("a PID-owned start lock ignores wall-clock jumps in both directions", async () => {
    const dir = privateDirectory()
    const where = paths(dir, "s")
    try {
      const liveLine = `${process.pid} ${processStartTime(process.pid) ?? "-"} live-tok`
      writeFileSync(where.lock, liveLine, { mode: 0o600 })
      const live = startable()
      await assert.rejects(
        connectOrStart(where, {
          ...live, ...fastClock(),
          now: (() => { let t = Date.now() + 3_600_000; return () => (t += 1000) })(),
          startMs: 3000,
        }),
        { code: "CHAT_RECEIVER_UNAVAILABLE" },
      )
      assert.equal(live.state.started, 0)
      assert.equal(readFileSync(where.lock, "utf8"), liveLine)

      const gone = await deadPid()
      writeFileSync(where.lock, `${gone} - dead-tok`, { mode: 0o600 })
      const recovered = startable()
      await connectOrStart(where, {
        ...recovered, ...fastClock(),
        now: (() => { let t = Date.now() - 3_600_000; return () => (t += 1000) })(),
        startMs: 3000,
      })
      assert.equal(recovered.state.started, 1)
    } finally { cleanup(dir) }
  })

  test("a stale start lock contender cannot unlink a successor's lock on takeover or exit", async () => {
    const dir = privateDirectory()
    const where = paths(dir, "s")
    try {
      const gone = await deadPid()
      writeFileSync(where.lock, `${gone} - old-tok`, { mode: 0o600 })
      const successor = `${process.pid} ${processStartTime(process.pid) ?? "-"} successor-tok`
      let swapped = false
      const alive = pid => {
        if (!swapped) {
          swapped = true
          unlinkSync(where.lock)
          writeFileSync(where.lock, successor, { mode: 0o600 })
          return false
        }
        return pid === process.pid
      }
      const racing = startable()
      await assert.rejects(
        connectOrStart(where, { ...racing, ...fastClock(), alive, startMs: 3000 }),
        { code: "CHAT_RECEIVER_UNAVAILABLE" },
      )
      assert.equal(racing.state.started, 0)
      assert.equal(readFileSync(where.lock, "utf8"), successor)

      unlinkSync(where.lock)
      let replaced = false
      await assert.rejects(
        connectOrStart(where, {
          ...fastClock(),
          start: () => {
            replaced = true
            unlinkSync(where.lock)
            writeFileSync(where.lock, successor, { mode: 0o600 })
          },
          connectImpl: async () => { throw Object.assign(new Error("absent"), { code: "ENOENT" }) },
          startMs: 200,
        }),
        { code: "CHAT_RECEIVER_UNAVAILABLE" },
      )
      assert.ok(replaced)
      assert.equal(readFileSync(where.lock, "utf8"), successor)
    } finally { cleanup(dir) }
  })

  test("a receiver that never appears ends the wait with a fixed code", async () => {
    const dir = privateDirectory()
    try {
      await assert.rejects(
        connectOrStart(paths(dir, "s"), {
          start: () => {}, connectImpl: async () => { throw Object.assign(new Error("absent"), { code: "ECONNREFUSED" }) },
          ...fastClock(), startMs: 1000,
        }),
        { code: "CHAT_RECEIVER_UNAVAILABLE" },
      )
    } finally { cleanup(dir) }
  })

  test("an unexpected connect error is not retried as absence", async () => {
    const dir = privateDirectory()
    let started = 0
    try {
      await assert.rejects(
        connectOrStart(paths(dir, "s"), {
          start: () => { started += 1 },
          connectImpl: async () => { throw Object.assign(new Error("denied"), { code: "EACCES" }) },
          ...fastClock(),
        }),
        { code: "EACCES" },
      )
      assert.equal(started, 0)
    } finally { cleanup(dir) }
  })

  test("serve measures the private name it binds too, not only the public path, and refuses before it listens", async t => {
    const base = baseDirectory()
    const short = directoryFor(base, limit, "s.sock") // the public name fits; the private name next to it is six bytes longer
    if (!short) return t.skip("the temporary directory leaves no room for a path of this length")
    try {
      const attempt = await serve(short.socket, async () => {}).then(late => { late.close(); return null }, error => error)
      assert.equal(attempt?.code, "CHAT_SOCKET_PATH")
      assert.deepEqual(readdirSync(short.directory), [], "nothing was created: no lock, no socket")
    } finally { cleanup(base) }
  })

  test("the session socket path is held to the limit: the documented longest directory leaves room for it, one byte more does not", () => {
    const directory = bytes => `/${"d".repeat(bytes - 1)}`
    assert.equal(Buffer.byteLength(paths(directory(longestDirectory), "session-1").socket), limit)
    assert.throws(() => paths(directory(longestDirectory + 1), "session-1"), { code: "CHAT_SOCKET_PATH" })
  })
}
