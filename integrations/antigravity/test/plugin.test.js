import test from "node:test"
import assert from "node:assert/strict"
import { existsSync, readFileSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { LIMITS_MS } from "../lib/hook.js"

// The plugin surface is pinned here because Antigravity reads it, not this package: a renamed event, a command without
// `exec` or a hook timeout that the code outruns would break delivery without failing any other test.
const root = fileURLToPath(new URL("..", import.meta.url))
const read = path => JSON.parse(readFileSync(`${root}${path}`, "utf8"))
const manifest = read("plugin.json")
const pkg = read("package.json")
const hooks = read("hooks.json")

test("the manifest holds only keys of the plugin schema and the package version", () => {
  assert.equal(manifest.name, "sessionyard")
  assert.equal(manifest.version, pkg.version)
  assert.deepEqual(Object.keys(manifest).sort(), ["$schema", "author", "description", "keywords", "license", "name", "version"])
})

// The command starts with `exec`: Antigravity runs it through `sh`, and without it the parent of the hook is that shell, not
// the harness process that the receiver watches. A hook runs with the plugin root as its working directory.
test("the two hooks run the packaged script with exec, below their timeouts", () => {
  assert.deepEqual(hooks, {
    "sessionyard": {
      PreInvocation: [{ type: "command", command: "exec node ./scripts/hook.js turn", timeout: 10 }],
      Stop: [{ type: "command", command: "exec node ./scripts/hook.js stop", timeout: 5 }],
    },
  })
  assert.ok(LIMITS_MS.turn < 10_000)
  assert.ok(LIMITS_MS.stop < 5_000)
  assert.deepEqual(Object.keys(LIMITS_MS), ["turn", "stop"])
  for (const script of ["scripts/hook.js", "scripts/receiver.js"]) assert.equal(existsSync(`${root}${script}`), true, script)
})

test("the package ships the hooks, has no runtime dependency and tests with node --test", () => {
  for (const entry of ["hooks.json", "lib/", "plugin.json", "scripts/"]) assert.ok(pkg.files.includes(entry), entry)
  assert.equal(pkg.type, "module")
  assert.equal("dependencies" in pkg, false)
  assert.equal("devDependencies" in pkg, false)
  assert.equal(pkg.scripts.test, "node --test")
})
