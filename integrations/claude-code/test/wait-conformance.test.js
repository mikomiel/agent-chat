import { describe, test } from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { createHash } from "node:crypto"
import { chmodSync, linkSync, mkdirSync, mkdtempSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import net from "node:net"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { fileURLToPath } from "node:url"
import { loadConfig } from "../lib/config.js"
import { setupHash, sinceReader } from "../lib/ipc.js"
import { connectionKey } from "../lib/worker.js"

// What `node hook.js wait` does, seen from outside: exit code, output, and the frames that the receiver gets. Each case
// states its expected result. AGENT_CHAT_TEST_WAIT names a program that replaces the Node waiter, as in e2e.test.js.
// Accepted differences of the Go program, which no case asserts: `-0` or a lone surrogate in the config gives another
// setup hash; it counts the line limit in UTF-8 bytes where Node counts UTF-16 units (tested with ASCII only); SIGQUIT
// ends it as SIGABRT; and it ignores SIGUSR2. Nothing sends these two signals, and neither wakes the model.
const HOOK = fileURLToPath(new URL("../scripts/hook.js", import.meta.url))
const WAITER = process.env.AGENT_CHAT_TEST_WAIT
const [PROGRAM, ARGS] = WAITER ? [WAITER, []] : [process.execPath, [HOOK, "wait"]]
const since = sinceReader(process.platform)
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

const KEY = `ack_${"k".repeat(43)}`
// The token holds characters that two JSON writers can escape differently; the setup hash covers it.
const BASE = { chatEnabled: true, serverOrigin: "https://chat.example", hostToken: "synthetic<&>\u2028\u00e9\u0001\\\"", python: "/usr/bin/python3" }

const config = extra => ({ config: extra })
// A config file as bytes: `tail` goes before the closing brace, so a key can repeat one.
const rawConfig = (tail = "", head = "", pad = "") => ({
  raw: json => Buffer.concat([Buffer.from(head), Buffer.from(json.slice(0, -1)), Buffer.from(tail, "latin1"), Buffer.from(`}${pad}`)]),
})
const stdin = text => ({ stdin: Buffer.from(text, "latin1") })
const env = extra => ({ env: extra })
const send = (...parts) => ({ send: parts })
const frame = value => send(`${JSON.stringify(value)}\n`)
const notice = (context, extra = {}) => ({ ...frame({ context, ...extra }), notice: context })
// A reply line of exactly `length` characters before the newline.
const line = length => send(`{"context":"hi","p":"${"y".repeat(length - 23)}"}\n`)
const writeBy = offset => send(() => `${JSON.stringify({ context: "hi", write_by: since() + offset })}\n`)

// The notice reaches stderr, the exit code is 2 and the receipt says `written`.
const WAKES = {
  "plain": {},
  "a connection key": env({ AGENT_CHAT_CONNECTION_KEY: KEY }),
  "a short connection key": env({ AGENT_CHAT_CONNECTION_KEY: "ack_x" }),
  "a connection key with a newline": env({ AGENT_CHAT_CONNECTION_KEY: `${KEY}\n` }),
  "a repeated session_id, the last wins": stdin('{"session_id":"z","session_id":"m"}'),
  "a payload with invalid UTF-8": stdin('{"session_id":"m","p":"\xff"}'),
  "a payload with a lone surrogate": stdin('{"session_id":"m","p":"\\ud800"}'),
  "a payload of 5 MiB": stdin(`{"session_id":"m","p":"${"x".repeat(5 << 20)}"}`),
  "a non-ASCII session_id": { session: "za\u017c\u00f3\u0142\u0107" },
  "a config of mode 0400": { mode: 0o400 },
  "a state directory behind a short symlink": { parent: "p" },
  "a state directory behind a symlink that is over the path limit": { parent: "p".repeat(120) },
  "a state directory below a sticky directory that others can write": { rootMode: 0o1777 },
  "a state directory behind 8 links": { parent: "p", links: 8 },
  "a config with a BOM": rawConfig("", "\ufeff"),
  "a config with a repeated key": rawConfig(',"hostToken":"u"'),
  "every optional key": config({ idleReleaseSeconds: 0, noticeBodies: true, mcpSessionArgument: false, toolRoute: "mcp" }),
  "a hold below the minimum": { ...config({ idleWakeHoldSeconds: 1 }), hold: 10_000 },
  "a hold written as 60.0": { ...rawConfig(',"idleWakeHoldSeconds":60.0'), hold: 60_000 },
  "a hold above the maximum": { ...config({ idleWakeHoldSeconds: 1e21 }), hold: 8_385_000 },
  "a reply in parts": { ...send('{"con', 100, 'text":"hi"}', 100, "\n") },
  "a reply at the line limit": line(64 * 1024),
  "a notice of 10000 bytes": notice("x".repeat(10_000)),
  "a non-ASCII notice": notice("za\u017c\u00f3\u0142\u0107 \u{1f600}\n\u0000"),
  "a notice with a lone surrogate": { ...send('{"context":"a\\ud800b"}\n'), notice: "a\ufffdb" },
  "a repeated context, the last wins": send('{"context":"a","context":"hi"}\n'),
  "write_by in the future": writeBy(5_000),
  "a close after the notice": { closes: true, receipt: null },
}

// The waiter leaves with code 0 and no output, and never sends a frame.
const NEVER_ASKS = {
  "a delegated child": env({ AGENT_CHAT_DELEGATED_CHILD: "1" }),
  "agent_id": stdin('{"session_id":"m","agent_id":"a"}'),
  "agent_id null": stdin('{"session_id":"m","agent_id":null}'),
  "no session_id": stdin('{"x":1}'),
  "an empty session_id": stdin('{"session_id":""}'),
  "a number as session_id": stdin('{"session_id":5}'),
  "another case of session_id": stdin('{"Session_id":"m"}'),
  "an array payload": stdin("[1]"),
  "a null payload": stdin("null"),
  "a cut payload": stdin('{"session_id":"m"'),
  "a payload with trailing data": stdin('{"session_id":"m"} x'),
  "a payload with a BOM": stdin('\xef\xbb\xbf{"session_id":"m"}'),
  "a payload over 32 MiB": stdin(`{"session_id":"m","p":"${"x".repeat(33 << 20)}"}`),
  "no config variable": env({ AGENT_CHAT_CLAUDE_CONFIG: undefined }),
  "a relative config path": env({ AGENT_CHAT_CLAUDE_CONFIG: "c.json" }),
  "a symlink to the config": { link: true },
  "a config with a second hard link": { hardLink: true },
  "a config of mode 0640": { mode: 0o640 },
  "a config over 16 KiB": rawConfig("", "", " ".repeat(17_000)),
  "a config with invalid UTF-8": rawConfig(',"hostToken":"\xff"'),
  "a null config": { raw: () => "null" },
  "an unknown key": config({ x: 1 }),
  "chat off": config({ chatEnabled: false }),
  "no token": config({ hostToken: undefined }),
  "an empty token": config({ hostToken: "" }),
  "a relative python": config({ python: "p" }),
  "a fractional hold": config({ idleWakeHoldSeconds: 1.5 }),
  "a zero hold": config({ idleWakeHoldSeconds: 0 }),
  "a hold as a string": config({ idleWakeHoldSeconds: "9" }),
  "a null hold": config({ idleWakeHoldSeconds: null }),
  "a negative release": config({ idleReleaseSeconds: -1 }),
  "an unknown tool route": config({ toolRoute: "x" }),
  "noticeBodies as a string": config({ noticeBodies: "y" }),
  "a state directory of mode 0750": { dirMode: 0o750 },
  "a state directory below a directory that its group can write": { rootMode: 0o770 },
  "a state directory below a directory that others can write": { rootMode: 0o707 },
  "a state directory behind a link in a directory that its group can write": { rootMode: 0o770, parent: "p" },
  "a state directory behind 9 links": { parent: "p", links: 9 },
  "a state directory whose name holds U+FFFD": { state: "\ufffd" },
  "a socket name that is a symlink": { linkedSocket: true },
  "no receiver": { deaf: true },
}

// The waiter asks, gets this reply, and leaves with code 0, no output and no receipt.
const STAYS_QUIET = {
  "no context": frame({ context: null }),
  "cancelled": frame({ cancelled: true }),
  "disabled": frame({ disabled: true }),
  "retired": frame({ retired: true }),
  "retired with a context": frame({ retired: true, context: "x" }),
  "an empty context": frame({ context: "" }),
  "a number as context": frame({ context: 5 }),
  "another case of context": frame({ Context: "a" }),
  "an array reply": send("[1]\n"),
  "a null reply": send("null\n"),
  "a reply that is not JSON": send("{x\n"),
  "a reply above the line limit": line(64 * 1024 + 1),
  "a close without a reply": { ...send(), closes: true },
  "the hold runs out": { ...config({ idleWakeHoldSeconds: 1 }), ...send(), hold: 10_000, lasts: 10_000 },
}

// The waiter writes nothing and answers `refused`.
const REFUSES = {
  "a notice of 10001 bytes": frame({ context: "x".repeat(10_001) }),
  "a notice of 5001 two-byte characters": frame({ context: "\u017c".repeat(5_001) }),
  "write_by in the past": writeBy(-5),
  "write_by as a string": frame({ context: "hi", write_by: "1" }),
  "write_by null": frame({ context: "hi", write_by: null }),
}

// A signal ends the waiter while it holds, without output.
const SIGNALS = Object.fromEntries(["SIGTERM", "SIGINT", "SIGHUP"].map(signal => [signal, { ...send(), signal }]))

async function run(t, options) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "wc-"))) // the cases count the links
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const name = options.state ?? "s"
  const state = join(root, name)
  mkdirSync(state)
  chmodSync(state, options.dirMode ?? 0o700)
  const file = join(root, "c.json")
  if (options.parent) {
    const links = [...Array.from({ length: (options.links ?? 1) - 1 }, (_, index) => join(root, `l${index}`)), join(root, options.parent)]
    links.forEach((link, index) => symlinkSync(links[index - 1] ?? root, link))
  }
  const directory = options.parent ? join(root, options.parent, name) : state
  const json = JSON.stringify({ ...BASE, directory, ...options.config })
  writeFileSync(file, options.raw?.(json) ?? json)
  chmodSync(file, options.mode ?? 0o600)
  if (options.link) symlinkSync(file, join(root, "l"))
  if (options.hardLink) linkSync(file, join(root, "h"))
  const childEnv = { PATH: process.env.PATH, AGENT_CHAT_CLAUDE_CONFIG: options.link ? join(root, "l") : file, ...options.env }
  const session = options.session ?? "m"

  const frames = []
  const sockets = []
  let child
  const server = net.createServer(socket => {
    sockets.push(new Promise(resolve => socket.on("close", resolve)))
    socket.on("error", () => {})
    let buffer = ""
    socket.setEncoding("utf8")
    socket.on("data", async chunk => {
      const lines = (buffer + chunk).split("\n")
      buffer = lines.pop()
      for (const text of lines) {
        if (frames.push(JSON.parse(text)) > 1) continue
        if (options.signal) child.kill(options.signal)
        for (const part of options.send ?? ['{"context":"hi"}\n']) {
          if (typeof part === "number") await sleep(part)
          else socket.write(typeof part === "function" ? part() : part)
        }
        if (options.closes) socket.destroy() // no receipt can arrive
      }
    })
  })
  const socket = join(state, `claude-${createHash("sha256").update(session).digest("hex").slice(0, 16)}.sock`)
  const bound = options.linkedSocket ? join(root, "bound.sock") : socket
  if (options.linkedSocket) symlinkSync(bound, socket)
  if (!options.deaf) await new Promise(resolve => server.listen(bound, resolve))
  if (options.rootMode) chmodSync(root, options.rootMode)
  t.after(() => server.close())

  const before = since()
  child = spawn(PROGRAM, ARGS, { cwd: root, env: childEnv, timeout: 15_000, killSignal: "SIGKILL" })
  const out = [[], []]
  child.stdout.on("data", chunk => out[0].push(chunk))
  child.stderr.on("data", chunk => out[1].push(chunk))
  child.stdin.on("error", () => {}) // the waiter may leave before it has read a large payload
  child.stdin.end(options.stdin ?? JSON.stringify({ session_id: session }))
  const [code, signal] = await new Promise((resolve, reject) => {
    child.on("error", reject)
    child.on("close", (...ended) => resolve(ended))
  })
  const after = since()
  await sleep(20) // a connection that the dead child left in the backlog is accepted first
  await Promise.all(sockets)
  const [stdout, stderr] = out.map(chunks => Buffer.concat(chunks).toString("utf8"))
  return { code, signal, stdout, stderr, frames, before, after, env: childEnv }
}

function expectRequest(request, result, hold = 3_540_000) {
  const { started_at: startedAt, ...rest } = request
  assert.ok(Number.isFinite(startedAt), "started_at is a number")
  assert.ok(startedAt >= result.before && startedAt <= result.after, `started_at ${startedAt}`)
  const config = loadConfig(result.env)
  // The receiver hashes the resolved directory, so both waiters must.
  const setup_hash = setupHash({ ...config, directory: realpathSync(config.directory) }, connectionKey(result.env).hash)
  assert.deepEqual(rest, { op: "wait", hold_ms: hold, owner_pid: process.pid, setup_hash })
}

describe(`the idle-wake waiter (${WAITER ? "AGENT_CHAT_TEST_WAIT" : "Node"})`, { concurrency: 8 }, () => {
  const group = (cases, expected) => {
    for (const [name, options] of Object.entries(cases)) {
      test(name, async t => {
        const result = await run(t, options)
        const { code = 0, stderr = "", receipt = null, asks = true } = expected(options)
        // As JSON, so that a failure report never holds a raw NUL, which the TAP parser of an older `node --test` refuses.
        assert.deepEqual(
          { code: result.code, signal: result.signal, stdout: result.stdout, stderr: JSON.stringify(result.stderr) },
          { code: options.signal ? null : code, signal: options.signal ?? null, stdout: "", stderr: JSON.stringify(stderr) },
        )
        assert.equal(result.frames.length, asks ? (receipt ? 2 : 1) : 0, "frames")
        if (asks) expectRequest(result.frames[0], result, options.hold)
        if (options.lasts) assert.ok(result.after - result.before >= options.lasts, `left after ${result.after - result.before} ms`)
        if (receipt) assert.deepEqual(result.frames[1], { op: "done", outcome: receipt })
      })
    }
  }
  group(WAKES, ({ notice: text = "hi", receipt = "written" }) => ({ code: 2, stderr: text, receipt }))
  group(NEVER_ASKS, () => ({ asks: false }))
  group(STAYS_QUIET, () => ({}))
  group(REFUSES, () => ({ receipt: "refused" }))
  group(SIGNALS, () => ({}))
})
