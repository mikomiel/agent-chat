import test from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import { chmodSync, copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { delimiter, dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

// scripts/wait.sh in a private copy of the package layout. A small script stands in for the native waiter and
// another for hook.js; each reports the process that it runs in, so no Go toolchain is needed.
const LAUNCHER = fileURLToPath(new URL("../scripts/wait.sh", import.meta.url))
const NAME = `sessionyard-wait-${["-s", "-m"].map(flag => execFileSync("uname", [flag], { encoding: "utf8" }).trim()).join("-")}`
const PAYLOAD = '{"session_id":"synthetic"}'

const native = `#!/bin/sh
if [ "$1" = probe ]; then echo sessionyard-wait; exit 0; fi
read -r input
echo "native pid=$$ ppid=$PPID args=$# trace=$GOTRACEBACK procs=$GOMAXPROCS core=$(ulimit -c) input=$input"
echo notice >&2
exit 2
`
const hook = `const input = require("node:fs").readFileSync(0, "utf8")
const trace = process.env.GOTRACEBACK ?? "unset"
console.log(\`node pid=\${process.pid} ppid=\${process.ppid} args=\${process.argv.slice(2)} trace=\${trace} input=\${input}\`)
process.stderr.write("notice\\n")
process.exitCode = 2
`

const program = (content, mode = 0o755) => file => { writeFileSync(file, content); chmodSync(file, mode) }
const CASES = [
  { name: "a usable program", install: program(native), runs: "native" },
  { name: "no program", install: () => {}, runs: "node" },
  { name: "a program that is not executable", install: program(native, 0o644), runs: "node" },
  { name: "a text file", install: program("not a program\n"), runs: "node" },
  { name: "an empty file", install: program(""), runs: "node" },
  { name: "a damaged binary", install: program("\x7fELF\0\0\0\0"), runs: "node" },
  { name: "a wrong answer to the probe", install: program(native.replace("echo sessionyard-wait", "echo something-else")), runs: "node" },
  { name: "the switch off", install: program(native), env: { AGENT_CHAT_NATIVE_WAIT: "0" }, runs: "node" },
]

function run(launcher, env) {
  return new Promise((resolve, reject) => {
    const child = spawn("sh", [launcher, "wait"], { env, stdio: ["pipe", "pipe", "pipe"], timeout: 20_000 })
    let stdout = ""
    let stderr = ""
    child.stdout.on("data", chunk => { stdout += chunk })
    child.stderr.on("data", chunk => { stderr += chunk })
    child.on("error", reject)
    child.on("close", code => resolve({ pid: child.pid, code, stdout, stderr }))
    child.stdin.end(`${PAYLOAD}\n`)
  })
}

for (const { name, install, env, runs } of CASES) {
  test(`the launcher starts ${runs === "native" ? "the native waiter" : "the Node waiter"} with ${name}`, async t => {
    const root = mkdtempSync(join(tmpdir(), "wait launcher-"))
    t.after(() => rmSync(root, { recursive: true, force: true }))
    mkdirSync(join(root, "scripts"))
    mkdirSync(join(root, "lib", "native"), { recursive: true })
    const launcher = join(root, "scripts", "wait.sh")
    copyFileSync(LAUNCHER, launcher)
    writeFileSync(join(root, "scripts", "hook.js"), hook)
    install(join(root, "lib", "native", NAME))

    const result = await run(launcher, { PATH: `${process.env.PATH}${delimiter}${dirname(process.execPath)}`, ...env })

    // The same pid and this test as the parent: the launcher was replaced, and no process stays between.
    const who = `pid=${result.pid} ppid=${process.pid}`
    const expected = runs === "native"
      ? `native ${who} args=0 trace=crash procs=1 core=0 input=${PAYLOAD}\n`
      : `node ${who} args=wait trace=unset input=${PAYLOAD}\n\n`
    assert.deepEqual(
      { code: result.code, stdout: result.stdout, stderr: result.stderr },
      { code: 2, stdout: expected, stderr: "notice\n" },
    )
  })
}
