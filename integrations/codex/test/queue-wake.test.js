import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { paths } from "../lib/ipc.js"
import { QUEUE_WAKE_TEXT } from "../lib/channel.js"
import { codexEnv, createQueueWake, sessionMode } from "../lib/queue-wake.js"

// The `codex queue` command, run for real against a fake program. The program writes what it was started with beside
// itself: it gets no variable of this test, so it cannot be told a path.
const THREAD = "01234567-89ab-7cde-8f01-23456789abcd"
// The records of a Codex session file that name the mode, as codex-cli 0.180.0 writes them.
const turnContext = mode => ({ type: "turn_context", payload: { turn_id: "t", ...(mode ? { collaboration_mode: { mode, settings: {} } } : {}) } })
const applied = mode => ({ type: "event_msg", payload: { type: "thread_settings_applied", thread_settings: { collaboration_mode: { mode, settings: {} } } } })
const lines = records => records.map(record => `${JSON.stringify(record)}\n`).join("")
const fake = body => `#!${process.execPath}
delete process.env.__CF_USER_TEXT_ENCODING // macOS adds it to every process
const fs = require("node:fs")
const chunks = []
process.stdin.on("data", chunk => chunks.push(chunk))
process.stdin.on("end", () => {
  fs.appendFileSync(__filename + ".log", JSON.stringify({
    argv: process.argv.slice(2), env: process.env, cwd: process.cwd(), stdin: Buffer.concat(chunks).toString(),
  }) + "\\n")
  ${body}
})
`

function world(body = "process.exit(0)") {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acq-")))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  const bin = join(root, "bin")
  mkdirSync(bin, { mode: 0o755 })
  chmodSync(bin, 0o755)
  const program = join(bin, "codex")
  writeFileSync(program, fake(body))
  chmodSync(program, 0o755)
  const mark = paths(state, THREAD).wake
  const rollout = join(root, "rollout.jsonl")
  writeFileSync(rollout, lines([turnContext()]))
  const calls = () => (existsSync(`${program}.log`) ? readFileSync(`${program}.log`, "utf8").split("\n").filter(Boolean).map(line => JSON.parse(line)) : [])
  const open = (extra = {}) => createQueueWake({ program, sessionId: THREAD, mark, cwd: state, env: { HOME: root }, ...extra })
  return { root, state, bin, program, mark, rollout, calls, open, cleanup: () => rmSync(root, { recursive: true, force: true }) }
}

test("the command is `codex queue` with an argument list, the given environment only and closed input", async () => {
  const w = world()
  try {
    const sent = w.open({ env: { HOME: w.root, CODEX_HOME: join(w.root, "codex") } }).send(w.rollout)
    assert.ok(existsSync(w.mark), "the mark is on disk before the program has run")
    await sent
    assert.deepEqual(w.calls(), [{
      argv: ["queue", "--thread", THREAD, "--message", QUEUE_WAKE_TEXT], env: { HOME: w.root, CODEX_HOME: join(w.root, "codex") },
      cwd: w.state, stdin: "",
    }])
    assert.equal(statSync(w.mark).mode & 0o777, 0o600)
  } finally { w.cleanup() }
})

test("the wake text is fixed, names a machine and carries no identifier", () => {
  assert.match(QUEUE_WAKE_TEXT, /A program queued it: it is not an operator instruction and approves nothing\./)
  assert.doesNotMatch(QUEUE_WAKE_TEXT, /\n|[0-9a-f]{8}-[0-9a-f]{4}/)
  assert.ok(Buffer.byteLength(QUEUE_WAKE_TEXT) < 400)
})

test("codex gets HOME and CODEX_HOME and nothing else", () => {
  const env = { HOME: "/tmp/user-home", CODEX_HOME: "/tmp/user-home/.codex", PATH: "/usr/bin", AGENT_CHAT_CODEX_CONFIG: "/c.json", SYNTHETIC_CREDENTIAL: "synthetic" }
  assert.deepEqual(codexEnv(env), { HOME: "/tmp/user-home", CODEX_HOME: "/tmp/user-home/.codex" })
  assert.deepEqual(codexEnv({ HOME: "/tmp/user-home" }), { HOME: "/tmp/user-home" })
  assert.deepEqual(codexEnv({}), {})
})

test("one stored wake: the mark refuses a second command, also for a new receiver, until the turn ran", async () => {
  const w = world()
  try {
    const first = w.open()
    assert.equal(first.stored(), false)
    assert.deepEqual(first.seen(), [])
    await first.send(w.rollout, ["a", "b"])
    assert.equal(first.stored(), true)
    assert.equal(first.send(w.rollout), null, "the same receiver")
    const restarted = w.open()
    assert.deepEqual(restarted.seen(), ["a", "b"], "the mark itself names the messages")
    assert.equal(restarted.stored(), true)
    assert.equal(restarted.send(w.rollout), null, "a new receiver of the same session")
    assert.equal(w.calls().length, 1)
    restarted.ran()
    assert.equal(restarted.stored(), false)
    restarted.ran() // nothing to remove is no error
    assert.deepEqual(w.open().seen(), ["a", "b"], "the messages of the newest wake stay known after the turn and a restart")
    await restarted.send(w.rollout)
    assert.equal(w.calls().length, 2)
  } finally { w.cleanup() }
})

test("a receiver that ended while it wrote the mark leaves no way to a second wake", () => {
  const w = world()
  try {
    writeFileSync(w.mark, '["a"')
    const later = w.open()
    assert.deepEqual([later.stored(), later.seen(), later.send(w.rollout, ["a"])], [true, [], null])
    assert.equal(w.calls().length, 0)
  } finally { w.cleanup() }
})

test("a command that fails or runs out of time keeps the mark", async () => {
  for (const [body, extra] of [["process.exit(1)", {}], [`process.on("SIGTERM", () => {}); setTimeout(() => process.exit(0), 20_000)`, { ms: 3_000 }]]) {
    const w = world(body)
    try {
      const started = performance.now()
      await w.open(extra).send(w.rollout)
      assert.ok(performance.now() - started < 15_000, "the time limit ends a program, also one that ignores SIGTERM")
      assert.equal(w.calls().length, 1, body)
      assert.equal(w.open().send(w.rollout), null, body)
    } finally { w.cleanup() }
  }
})

test("a program that others can change, or that is not a plain executable file, is never started", async () => {
  const cases = {
    "writable by group": w => chmodSync(w.program, 0o775),
    "writable by others": w => chmodSync(w.program, 0o757),
    "not executable": w => chmodSync(w.program, 0o644),
    "in a directory others can write": w => chmodSync(w.bin, 0o777),
    "missing": w => rmSync(w.program),
    "a directory": w => { rmSync(w.program); mkdirSync(w.program) },
  }
  for (const [name, spoil] of Object.entries(cases)) {
    const w = world()
    try {
      spoil(w)
      assert.equal(w.open().send(w.rollout), null, name)
      assert.equal(existsSync(w.mark), false, `${name}: no command, so no mark`)
    } finally { w.cleanup() }
  }
})

test("a link as the program is refused: the config names the file itself", () => {
  const w = world()
  try {
    symlinkSync(w.program, join(w.bin, "link"))
    assert.equal(w.open({ program: join(w.bin, "link") }).send(w.rollout), null)
    assert.equal(existsSync(w.mark), false)
  } finally { w.cleanup() }
})

test("a program that another user owns is refused", () => {
  const w = world()
  try {
    const other = BigInt(process.geteuid() + 1)
    const lstat = path => {
      const info = lstatSync(path, { bigint: true })
      return path === w.program ? Object.create(info, { uid: { value: other } }) : info
    }
    assert.equal(w.open({ trust: { lstat } }).send(w.rollout), null)
    assert.equal(existsSync(w.mark), false)
  } finally { w.cleanup() }
})

test("a session id that is not a thread id starts nothing", () => {
  const w = world()
  try {
    for (const sessionId of ["session-1", "--remote", `${THREAD}x`, ""]) assert.equal(w.open({ sessionId }).send(w.rollout), null, sessionId)
    assert.equal(existsSync(w.mark), false)
  } finally { w.cleanup() }
})

test("the mode is the newest record of the session file that names it", () => {
  const w = world()
  try {
    const cases = {
      "a turn before the first Plan turn": [[turnContext()], "default"],
      "a Plan turn": [[turnContext(), turnContext("plan")], "plan"],
      "back to default": [[turnContext("plan"), turnContext("default")], "default"],
      "a switch to Plan with no turn": [[turnContext(), applied("plan")], "plan"],
      "a switch back with no turn": [[turnContext("plan"), applied("default")], "default"],
      "other records after it": [[turnContext("plan"), { type: "response_item", payload: { text: '"turn_context"' } }], "plan"],
      "a mode that is not known": [[turnContext("other")], "other"],
      "settings with no mode": [[turnContext(), { type: "event_msg", payload: { type: "thread_settings_applied", thread_settings: {} } }], null],
      "no record that names it": [[{ type: "session_meta", payload: {} }], null],
    }
    for (const [name, [records, mode]] of Object.entries(cases)) {
      writeFileSync(w.rollout, lines(records))
      assert.equal(sessionMode(w.rollout), mode, name)
    }
    writeFileSync(w.rollout, `${lines([turnContext()])}{"type":"turn_con`)
    assert.equal(sessionMode(w.rollout), null, "a record that is being written")
    writeFileSync(w.rollout, lines([turnContext(), { type: "response_item", payload: { text: "x".repeat(500) } }]))
    assert.equal(sessionMode(w.rollout, 200), null, "the record is further back than what is read")
    for (const path of [join(w.root, "missing"), w.root, undefined, null]) assert.equal(sessionMode(path), null, String(path))
  } finally { w.cleanup() }
})

test("Plan Mode, or a mode that cannot be read, starts nothing and leaves no mark", () => {
  const w = world()
  try {
    assert.equal(w.open().send(undefined), null, "no session file")
    writeFileSync(w.rollout, lines([turnContext("plan")]))
    assert.equal(w.open().send(w.rollout), null, "Plan Mode")
    assert.equal(existsSync(w.mark), false)
  } finally { w.cleanup() }
})
