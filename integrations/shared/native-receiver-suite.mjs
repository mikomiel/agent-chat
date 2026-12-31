import test from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawnSync } from "node:child_process"
import { chmodSync, closeSync, constants, cpSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, readSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { pathToFileURL } from "node:url"

// As the pack step names it, from uname itself: the package asks Node.
const uname = option => execFileSync("uname", [option], { encoding: "utf8" }).trim()
const NAME = `sessionyard-session-${uname("-s")}-${uname("-m")}`
const KEY = "synthetic-connection-key"
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const alive = pid => { try { process.kill(pid, 0); return true } catch { return false } }
// macOS adds a variable of its own to every process, so both doubles leave it out.
const record = who => `delete process.env.__CF_USER_TEXT_ENCODING; require("node:fs").appendFileSync("starts", JSON.stringify({ who: ${JSON.stringify(who)}, pid: process.pid, args: process.argv.slice(2), cwd: process.cwd(), env: process.env }) + "\\n")\n`
// The native double. `probe` is what it does when it is asked for its name, after it has written down that it was asked.
const double = (probe, start = "") => `#!${process.execPath}
if (process.argv[2] === "probe") {
  delete process.env.__CF_USER_TEXT_ENCODING
  require("node:fs").appendFileSync("probes", JSON.stringify({ pid: process.pid, args: process.argv.slice(2), cwd: process.cwd(), env: process.env }) + "\\n")
  ${probe}
} else {
  ${record("native")}${start}
}
`
const ANSWER = 'process.stdout.write("sessionyard-session\\n")'
const NATIVE = double(ANSWER)
// The first page of a program of this system, with the number of another machine in its ELF header.
function foreign() {
  const file = openSync(process.execPath, constants.O_RDONLY)
  const page = Buffer.alloc(4096)
  readSync(file, page)
  closeSync(file)
  page.writeUInt16LE(uname("-m") === "aarch64" ? 62 : 183, 18)
  return page
}

// Issue #350: which program a hook starts as the receiver. Each test runs the hook's own start code in a copy of the package,
// with a script in place of each receiver that writes down how it was started. receiver-conformance.test.js runs the real ones.
// `packageRoot` is the directory of the package, `command` starts its native receiver, and `config` is what its hook passes on.
export function nativeReceiverSuite({ packageRoot, command, config }) {
  // Starts one receiver. `arrange` changes the program first, and may return a cleanup for after the start. `platform` is what
  // the hook sees as its system: Linux by default, so that these tests also run where the native receiver is not used.
  async function start(t, { name = NAME, content = NATIVE, mode = 0o755, env = {}, platform = "linux", arrange = () => {} } = {}) {
    const root = realpathSync(mkdtempSync(join(tmpdir(), "acn-")))
    t.after(() => rmSync(root, { recursive: true, force: true }))
    const native = join(root, "lib", "native")
    const program = join(native, name)
    cpSync(join(packageRoot, "lib"), join(root, "lib"), { recursive: true })
    rmSync(native, { recursive: true, force: true }) // a checkout can hold the program
    mkdirSync(native)
    mkdirSync(join(root, "scripts"))
    mkdirSync(join(root, "s"))
    writeFileSync(join(root, "package.json"), '{"type":"module"}')
    writeFileSync(join(root, "scripts", "receiver.js"), `import { createRequire } from "node:module"\nconst require = createRequire(import.meta.url)\n${record("node")}`)
    writeFileSync(join(native, "package.json"), '{"type":"commonjs"}')
    writeFileSync(program, content)
    chmodSync(program, mode)
    const restore = arrange(program)
    const code = `Object.defineProperty(process, "platform", { value: ${JSON.stringify(platform)} })
  const { nodeIo } = await import(${JSON.stringify(pathToFileURL(join(root, "lib", "hook.js")).href)})
  nodeIo().startReceiver({ directory: ${JSON.stringify(join(root, "s"))} }, "session-1", "digest-1")`
    const began = performance.now()
    const hook = spawnSync(process.execPath, ["--input-type=module", "-e", code], {
      env: { ...config, HOME: root, AGENT_CHAT_CONNECTION_KEY: KEY, SYNTHETIC_CREDENTIAL: "synthetic", ...env }, encoding: "utf8", timeout: 20_000,
    })
    const elapsed = performance.now() - began
    restore?.()
    assert.deepEqual([hook.status, hook.stderr], [0, ""])
    const file = join(root, "s", "starts")
    for (const end = performance.now() + 15_000; !(existsSync(file) && readFileSync(file, "utf8").endsWith("\n")); await sleep(20)) {
      if (performance.now() > end) assert.fail("no receiver started")
    }
    await sleep(300) // a second receiver would show itself in this time
    const starts = readFileSync(file, "utf8").trim().split("\n").map(line => JSON.parse(line))
    assert.equal(starts.length, 1, "one start, one receiver")
    const [{ who, pid, args, cwd, env: received }] = starts
    assert.ok(pid !== process.pid && cwd === join(root, "s"))
    const asked = join(root, "s", "probes")
    const probes = existsSync(asked) ? readFileSync(asked, "utf8").trim().split("\n").map(line => JSON.parse(line)) : []
    const base = { ...config, AGENT_CHAT_CONNECTION_KEY_DIGEST: "digest-1" }
    for (const probe of probes) {
      assert.deepEqual([probe.args, probe.cwd, probe.env], [["probe"], cwd, { ...base, GOMAXPROCS: "1" }], "the probe gets no more than the receiver")
      assert.equal(alive(probe.pid), false, "no probe stays")
    }
    return { who, args, received, base, elapsed, probes: probes.length }
  }

  for (const env of [{}, { AGENT_CHAT_NATIVE_RECEIVER: "1" }]) {
    test(`the native program is the receiver, with AGENT_CHAT_NATIVE_RECEIVER ${env.AGENT_CHAT_NATIVE_RECEIVER ?? "unset"}`, async t => {
      const { who, args, received, base, probes } = await start(t, { env })
      assert.deepEqual([who, probes], ["native", 1])
      assert.deepEqual(args, [command, "session-1", String(process.pid)])
      assert.deepEqual(received, { ...base, GOMAXPROCS: "1" }, "nothing else of the environment, and no key")
    })
  }

  // Off Linux the native receiver has no clock that counts a suspend, and hands nothing over. The Node receiver has one, and
  // starts the native worker, which works there.
  for (const env of [{}, { AGENT_CHAT_NATIVE_RECEIVER: "1" }]) {
    test(`the Node receiver starts with the native worker on macOS, with AGENT_CHAT_NATIVE_RECEIVER ${env.AGENT_CHAT_NATIVE_RECEIVER ?? "unset"}`, async t => {
      const { who, args, received, base, probes } = await start(t, { platform: "darwin", env })
      assert.deepEqual([who, probes], ["node", 0])
      assert.deepEqual(args, ["session-1", String(process.pid)])
      assert.deepEqual(received, base)
    })
  }

  const busy = program => { const held = openSync(program, "r+"); return () => closeSync(held) }
  for (const [name, setup] of [
    ["the program is missing", { arrange: program => rmSync(program) }],
    ["the program is a link", { arrange: program => { renameSync(program, `${program}.real`); symlinkSync(`${program}.real`, program) } }],
    ["the program is a directory", { arrange: program => { rmSync(program); mkdirSync(program) } }],
    ["the program has no execute permission", { mode: 0o644 }],
    ["only the program of another machine exists", { name: `sessionyard-session-${uname("-s")}-other` }],
    ["only the program of another system exists", { name: `sessionyard-session-Other-${uname("-m")}` }],
    ["AGENT_CHAT_NATIVE_RECEIVER is 0", { env: { AGENT_CHAT_NATIVE_RECEIVER: "0" } }],
  ]) {
    test(`the Node receiver starts once, without a probe, when ${name}`, async t => {
      const { who, args, received, base, probes } = await start(t, setup)
      assert.deepEqual([who, probes], ["node", 0])
      assert.deepEqual(args, ["session-1", String(process.pid)])
      assert.deepEqual(received, base)
    })
  }

  // The file is there, but it is no usable receiver. The Node receiver then tries the same file as its worker, and says so when
  // that fails too.
  for (const [name, setup] of [
    ["gives another answer", { content: double('process.stdout.write("something-else\\n")') }],
    ["gives more than the answer", { content: double(`${ANSWER}; process.stdout.write("more\\n")`) }],
    ["gives no answer", { content: double("") }],
    ["answers and exits with an error", { content: double(`${ANSWER}; process.exitCode = 1`) }],
    ["answers and does not end", { content: double(`${ANSWER}; process.on("SIGTERM", () => {}); setInterval(() => {}, 1000)`), slow: true }],
    ["is a damaged file", { content: "\x7fELF\0\0\0\0" }],
    ["is empty", { content: "" }],
    ["is for another architecture", { content: foreign(), skip: process.platform !== "linux" }],
    ["cannot start", { content: "#!/nonexistent/interpreter\n" }],
    ["is being written", { arrange: busy, skip: process.platform !== "linux" }],
    // The probe is good, and then the operating system starts no process: Node reports ENOENT as an event, and throws on ELOOP.
    ["is gone after its probe", { content: double(`${ANSWER}; require("node:fs").unlinkSync(__filename)`), probed: 1 }],
    ["is a loop of links after its probe", { content: double(`${ANSWER}; const fs = require("node:fs"); fs.unlinkSync(__filename); fs.symlinkSync(__filename, __filename)`), probed: 1 }],
  ]) {
    test(`the Node receiver starts once when the program ${name}`, { skip: setup.skip }, async t => {
      const { who, args, received, base, elapsed, probes } = await start(t, setup)
      assert.equal(who, "node")
      assert.deepEqual(args, ["session-1", String(process.pid)])
      assert.deepEqual(received, base)
      if (setup.probed) assert.equal(probes, setup.probed)
      if (setup.slow) assert.ok(probes === 1 && elapsed >= 1000 && elapsed < 2500, `the probe has 1 second (${elapsed} ms)`)
    })
  }

  test("no other receiver follows a program that answered its probe, started and then failed", async t => {
    assert.equal((await start(t, { content: double(ANSWER, "process.exit(1)") })).who, "native")
  })
}
