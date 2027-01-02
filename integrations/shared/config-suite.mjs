// The config suite. Each package runs it from test/config.test.js against its own lib/config.js, so one set of pins
// covers every copy of the loader (#250). A package passes the variable its loader reads, the URL of its lib/config.js
// and the optional keys its record takes; nothing here is detected from the module, so a loader that takes one key
// more or one key less fails instead of skipping its tests. Tests of a key that only one package takes stay in that
// package's test/config.test.js.
import test from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawnSync } from "node:child_process"
import { chmodSync, linkSync, mkdtempSync, realpathSync, rmSync, statSync, symlinkSync, unlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join, relative } from "node:path"

const MAX_BYTES = 16 * 1024
const base = {
  chatEnabled: true,
  directory: "/tmp/agent-chat-state",
  serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token",
  python: "/usr/bin/python3",
}
// One valid value for each optional key that some package takes. A record takes exactly the keys its package names.
const OPTIONAL_VALUES = {
  noticeBodies: true,
  codexProgram: "/usr/bin/codex",
  toolRoute: "mcp",
  forgeHosts: { "git.example.invalid": "forgejo" },
  idleReleaseSeconds: 3600,
  idleWakeHoldSeconds: 60,
  appServer: "unix:///tmp/sessionyard-app.sock",
  delivery: true,
  harness: "pi",
  planEntries: [{ customType: "example-orchestrator", field: "phase", values: ["planning"] }],
  mcpUrl: "https://mcp.example.invalid/mcp",
  mcpSessionArgument: true,
}

function fixture(content, mode = 0o600) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), "sessionyard-config-")))
  const file = join(dir, "chat.json")
  writeFileSync(file, typeof content === "string" || Buffer.isBuffer(content) ? content : JSON.stringify(content))
  chmodSync(file, mode)
  return { dir, file }
}

// The record padded with spaces after the closing brace to `size` bytes: still the same JSON value.
const padded = size => {
  const record = JSON.stringify(base)
  return record + " ".repeat(size - Buffer.byteLength(record, "utf8"))
}

export function runConfigSuite(label, { loadConfig, env, url, optional } = {}) {
  if (typeof label !== "string" || !label || typeof loadConfig !== "function" || !/^AGENT_CHAT_[A-Z]+_CONFIG$/.test(env) ||
    !(url instanceof URL) || !Array.isArray(optional) || !optional.every(key => key in OPTIONAL_VALUES)) {
    throw new TypeError("runConfigSuite needs a label, loadConfig, the variable, the module URL and the optional keys")
  }
  const it = (name, fn) => test(`${label}: ${name}`, fn)
  const load = path => loadConfig({ [env]: path })
  const withFile = (content, mode, check) => {
    const { dir, file } = fixture(content, mode)
    try { return check(file, dir) } finally { rmSync(dir, { recursive: true, force: true }) }
  }
  const withConfig = (content, mode = 0o600) => withFile(content, mode, load)
  // The loader in a child process with only `vars` in its environment and its default arguments. A loader that blocks
  // is killed after ten seconds, so the test fails instead of hanging.
  const loadInChild = vars => {
    const script = `import { loadConfig } from ${JSON.stringify(url.href)}\nprocess.stdout.write(JSON.stringify(loadConfig()))`
    const run = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      env: vars, encoding: "utf8", timeout: 10_000, killSignal: "SIGKILL",
    })
    return { error: run.error?.code, signal: run.signal, status: run.status, stdout: run.stdout }
  }

  it("the loader reads the documented variable when it is called without arguments", () => {
    withFile(base, 0o600, file => {
      assert.deepEqual(loadInChild({ [env]: file }), { error: undefined, signal: null, status: 0, stdout: JSON.stringify(base) })
    })
  })

  it("a private complete record is accepted, also when it is read-only", () => {
    assert.deepEqual(withConfig(base), base)
    assert.deepEqual(withConfig(base, 0o400), base)
  })

  it("each optional key some package takes loads here exactly when this package takes it", () => {
    for (const [key, value] of Object.entries(OPTIONAL_VALUES)) {
      const record = { ...base, [key]: value }
      assert.deepEqual(withConfig(record), optional.includes(key) ? record : null, key)
    }
  })

  it("a record with an unknown key is refused", () => {
    assert.equal(withConfig({ ...base, extra: true }), null)
    assert.equal(withConfig({ ...base, ChatEnabled: true }), null)
  })

  it("a record with a missing key is refused", () => {
    for (const key of Object.keys(base)) {
      const { [key]: _omitted, ...rest } = base
      assert.equal(withConfig(rest), null, key)
    }
  })

  it("an empty or non-string required value is refused", () => {
    for (const key of ["directory", "serverOrigin", "hostToken", "python"]) {
      for (const value of ["", 1, null, true, ["/usr/bin/python3"], {}]) {
        assert.equal(withConfig({ ...base, [key]: value }), null, `${key}: ${JSON.stringify(value)}`)
      }
    }
  })

  it("a relative interpreter or directory is refused", () => {
    assert.equal(withConfig({ ...base, python: "python3" }), null)
    assert.equal(withConfig({ ...base, directory: "state" }), null)
  })

  it("a relative or empty config path is refused, though it names a private record from here", () => {
    withFile(base, 0o600, file => {
      const path = relative(process.cwd(), file)
      assert.ok(statSync(path).isFile(), "the relative path reaches the record")
      assert.equal(load(path), null)
    })
    assert.equal(load(""), null)
  })

  it("chat must be enabled explicitly", () => {
    for (const chatEnabled of [false, "true", 1, null]) assert.equal(withConfig({ ...base, chatEnabled }), null)
  })

  it("a delegated child and a missing variable stay off", () => {
    withFile(base, 0o600, file => {
      assert.equal(loadConfig({ [env]: file, AGENT_CHAT_DELEGATED_CHILD: "1" }), null)
      assert.deepEqual(loadConfig({ [env]: file, AGENT_CHAT_DELEGATED_CHILD: "0" }), base)
      assert.equal(loadConfig({}), null)
    })
  })

  it("a record that its group or anyone else may read, write or run is refused", () => {
    for (const mode of [0o640, 0o620, 0o610, 0o604, 0o602, 0o601, 0o644, 0o666]) {
      assert.equal(withConfig(base, mode), null, mode.toString(8))
    }
  })

  it("a record that another user owns is refused", () => {
    withFile(base, 0o600, file => {
      const geteuid = process.geteuid
      const uid = geteuid()
      try {
        process.geteuid = () => uid + 1
        assert.equal(load(file), null)
      } finally { process.geteuid = geteuid }
      assert.deepEqual(load(file), base)
    })
  })

  it("a symlinked record is refused", () => {
    withFile(base, 0o600, (file, dir) => {
      const link = join(dir, "link.json")
      symlinkSync(file, link)
      assert.equal(load(link), null)
    })
  })

  it("a record with a second hard link is refused", () => {
    withFile(base, 0o600, (file, dir) => {
      const second = join(dir, "second.json")
      linkSync(file, second)
      assert.equal(load(file), null)
      assert.equal(load(second), null)
      unlinkSync(second)
      assert.deepEqual(load(file), base)
    })
  })

  it("a directory, malformed JSON or JSON that is not an object is refused", () => {
    withFile(base, 0o600, (_file, dir) => { assert.equal(load(dir), null) })
    for (const text of ["", "{not json", "null", "[]", "\"chat\"", "1", "true"]) {
      assert.equal(withConfig(text), null, JSON.stringify(text))
    }
  })

  // worker-core.js gives this path to the worker on macOS, which checks the access list of the file.
  it("a record keeps the path that the reader opened, out of sight of its keys, its copies and JSON", async () => {
    const { CONFIG_FILE, readerFor } = await import(new URL("./config-core.js", url).href)
    withFile(base, 0o600, (file, dir) => {
      const record = load(file)
      assert.equal(record[CONFIG_FILE], file)
      assert.equal(Object.assign(record, { directory: "/other" })[CONFIG_FILE], record[CONFIG_FILE])
      assert.deepEqual([Reflect.ownKeys({ ...record }), JSON.stringify(record).includes(dir)], [Object.keys(base), false])
      const { dev, ino } = statSync(file, { bigint: true })
      const located = readerFor([])(join(dir, "another-name"), () => ({ path: file, dev, ino }))
      assert.equal(located[CONFIG_FILE], file)
    })
    assert.equal(withConfig({ ...base, configFile: "/tmp/other.json" }), null)
    assert.equal(withConfig({ ...base, [CONFIG_FILE.description]: "/tmp/other.json" }), null)
  })

  it("a record that is not valid UTF-8 is refused", () => {
    const [before, after] = JSON.stringify(base).split("synthetic-host-token")
    assert.equal(withConfig(Buffer.concat([Buffer.from(before), Buffer.from([0x73, 0xff, 0x74]), Buffer.from(after)])), null)
  })

  it("a record of 16 KiB loads; one byte more is refused, though its first 16 KiB parse", () => {
    assert.deepEqual(withConfig(padded(MAX_BYTES)), base)
    assert.equal(withConfig(`${padded(MAX_BYTES)}x`), null)
  })

  it("locate identity accepts both bigint and numeric dev/ino and rejects mismatched bigint inodes", async () => {
    const { readerFor } = await import(new URL("./config-core.js", url).href)
    const read = readerFor([])
    withFile(base, 0o600, file => {
      const real = statSync(file, { bigint: true })
      assert.deepEqual(read(file, () => ({ path: file, dev: real.dev, ino: real.ino })), base)
      assert.deepEqual(read(file, () => ({ path: file, dev: Number(real.dev), ino: Number(real.ino) })), base)
      assert.equal(read(file, () => ({ path: file, dev: real.dev, ino: real.ino + 1n })), null)
    })
  })

  it("bounded reads reject files that grow past 16 KiB after fstat", async () => {
    const code = [
      `import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"`,
      `import { syncBuiltinESMExports } from "node:module"`,
      `import { tmpdir } from "node:os"`,
      `import { join } from "node:path"`,
      `import fs from "node:fs"`,
      `const dir = mkdtempSync(join(tmpdir(), "cfg-grow-"))`,
      `const file = join(dir, "chat.json")`,
      `const body = ${JSON.stringify(padded(MAX_BYTES))} + "x"`,
      `writeFileSync(file, body); chmodSync(file, 0o600)`,
      `const realFstat = fs.fstatSync`,
      `let fakeSize = "none"`,
      `fs.fstatSync = (fd, opts) => {`,
      `  const s = realFstat(fd, opts)`,
      `  if (!opts?.bigint) return s`,
      `  fakeSize = "10"`,
      `  return { ...s, isFile: () => s.isFile(), size: 10n }`,
      `}`,
      `syncBuiltinESMExports()`,
      `try {`,
      `  const { readerFor } = await import(${JSON.stringify(new URL("./config-core.js", url).href)})`,
      `  const result = readerFor([])(file)`,
      `  process.stdout.write("fstat=" + fakeSize + ":result=" + String(result))`,
      `} finally { fs.fstatSync = realFstat; syncBuiltinESMExports(); rmSync(dir, { recursive: true, force: true }) }`,
    ].join("\n")
    const run = spawnSync(process.execPath, ["--input-type=module", "-e", code], { encoding: "utf8", timeout: 10_000 })
    assert.equal(run.status, 0, run.stderr)
    assert.equal(run.stdout, "fstat=10:result=null")
  })

  it("a FIFO is refused without blocking", t => {
    const dir = mkdtempSync(join(tmpdir(), "sessionyard-config-"))
    const fifo = join(dir, "chat.json")
    try {
      try { execFileSync("mkfifo", [fifo]) } catch (error) {
        if (error.code === "ENOENT") return t.skip("mkfifo is not available")
        throw error
      }
      assert.ok(statSync(fifo).isFIFO())
      assert.deepEqual(loadInChild({ [env]: fifo }), { error: undefined, signal: null, status: 0, stdout: "null" })
    } finally { rmSync(dir, { recursive: true, force: true }) }
  })

  if (optional.includes("noticeBodies")) {
    it("noticeBodies takes a boolean only", () => {
      for (const noticeBodies of [true, false]) {
        assert.deepEqual(withConfig({ ...base, noticeBodies }), { ...base, noticeBodies })
      }
      for (const noticeBodies of ["yes", "true", 1, 0, null, [true], {}]) {
        assert.equal(withConfig({ ...base, noticeBodies }), null, JSON.stringify(noticeBodies))
      }
    })
  }

  // Issue #371: a count of whole seconds, and 0 for never.
  if (optional.includes("idleReleaseSeconds")) {
    it("idleReleaseSeconds takes 0 or a positive integer only", () => {
      for (const idleReleaseSeconds of [0, 1, 43_200]) {
        assert.deepEqual(withConfig({ ...base, idleReleaseSeconds }), { ...base, idleReleaseSeconds })
      }
      for (const idleReleaseSeconds of [-1, 0.5, "3600", null, true]) {
        assert.equal(withConfig({ ...base, idleReleaseSeconds }), null, JSON.stringify(idleReleaseSeconds))
      }
    })
  }

  // Issue #131: the tool route is one optional key with a closed enum. Absent means "cli".
  if (optional.includes("toolRoute")) {
    it("toolRoute is optional and takes exactly cli, mcp or mcp-with-cli-fallback", () => {
      assert.equal(withConfig(base).toolRoute, undefined)
      for (const toolRoute of ["cli", "mcp", "mcp-with-cli-fallback"]) {
        assert.deepEqual(withConfig({ ...base, toolRoute }), { ...base, toolRoute })
      }
    })

    it("any other toolRoute keeps chat off and logs nothing", () => {
      const writes = []
      const saved = { error: console.error, warn: console.warn, log: console.log, stderr: process.stderr.write, stdout: process.stdout.write }
      try {
        console.error = console.warn = console.log = (...args) => { writes.push(args) }
        for (const toolRoute of ["MCP", "CLI", "Mcp", "", "http", "mcp-with-fallback", " mcp", null, 1, 0, true, false, ["mcp"], {}]) {
          process.stderr.write = process.stdout.write = chunk => { writes.push(chunk); return true }
          const loaded = withConfig({ ...base, toolRoute })
          process.stderr.write = saved.stderr
          process.stdout.write = saved.stdout
          assert.equal(loaded, null, JSON.stringify(toolRoute))
        }
      } finally {
        Object.assign(console, { error: saved.error, warn: saved.warn, log: saved.log })
        process.stderr.write = saved.stderr
        process.stdout.write = saved.stdout
      }
      assert.deepEqual(writes, [])
    })

    it("a valid toolRoute does not open the key set: an unknown sibling key still keeps chat off", () => {
      assert.equal(withConfig({ ...base, toolRoute: "mcp", toolRouteFallback: "cli" }), null)
      assert.equal(withConfig({ ...base, toolRoute: "cli", mcpServer: "sessionyard" }), null)
    })
  }
}
