// The config core: reads and checks the private JSON record that opts a host process into SessionYard. Node builtins
// only. Each package ships a byte-identical copy as lib/config-core.js; its lib/config.js names the variable, keeps the
// delegated-child opt-out and fixes the optional keys its record takes with readerFor (#250).
//
// There is no default path and no credential on a command line. Every failure returns null: chat stays off and nothing
// is logged, so the host token never reaches a log line.
import { closeSync, constants, fstatSync, lstatSync, openSync, readSync } from "node:fs"
import { isAbsolute } from "node:path"
import { TOOL_ROUTES } from "./notice.js"

const MAX_BYTES = 16 * 1024
// The property of a record that holds the path that the reader opened. worker-core.js gives it to the worker on macOS. No
// file can set a symbol, and the setup hash and JSON leave it out. A copy such as `{ ...record }` loses it, and the worker
// then refuses the join there: change the record in place.
export const CONFIG_FILE = Symbol.for("sessionyard.configFile")
// How long a session has no native activity before its package ends the instance, for a record without idleReleaseSeconds:
// 12 hours. 0 in the record means never.
export const IDLE_RELEASE_SECONDS = 43_200
const REQUIRED = ["chatEnabled", "directory", "serverOrigin", "hostToken", "python"]
const FORGES = ["forgejo", "github", "gitlab"]
const FORGE_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$/
const UNSAFE_FORGE_HOSTS = new Set(["__proto__", "constructor", "prototype"])
// Optional map from lowercase hostname to forge, extending the built-in github.com and gitlab.com.
export function validForgeHosts(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value) || Object.getPrototypeOf(value) !== Object.prototype) return false
  const keys = Object.keys(value)
  if (keys.length > 32) return false
  for (const host of keys) {
    if (UNSAFE_FORGE_HOSTS.has(host) || host.length > 253 || !FORGE_HOST.test(host)) return false
    if (typeof value[host] !== "string" || !FORGES.includes(value[host])) return false
  }
  return true
}
// The optional keys that more than one package takes, each with the test of its value. A key that only one package
// takes is tested in that package's lib/config.js.
const SHARED = new Map([
  ["idleReleaseSeconds", value => Number.isInteger(value) && value >= 0],
  ["noticeBodies", value => typeof value === "boolean"],
  ["toolRoute", value => TOOL_ROUTES.includes(value)],
  ["forgeHosts", validForgeHosts],
])

const HARD_LINKED = "SessionYard is off (CONFIG_HARD_LINKED): the config file has more than one hard link. Use a separate copy of the file."

// The text for the user when the record that `env[name]` names is private and is refused for its hard links, else null.
// It judges the file's metadata only and never opens it, so it does not know whether the record enables chat.
export function linkRefusal(env, name) {
  const path = env[name]
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1" || typeof path !== "string" || !isAbsolute(path)) return null
  try {
    const info = lstatSync(path, { bigint: true })
    return info.isFile() && info.uid === BigInt(process.geteuid()) && (Number(info.mode) & 0o077) === 0 &&
      info.size <= BigInt(MAX_BYTES) && info.nlink > 1n ? HARD_LINKED : null
  } catch { return null }
}

// A reader for a package's record: `shared` names the shared optional keys it takes, and `own` maps each key that only
// this package takes to the test of its value. Neither may replace a required or a shared key. The reader takes the
// path and, optionally, `locate`: a check of the way to the file that runs before the open and returns the path to
// open with the file's dev and ino, or throws. Anything else it returns is a refusal too. codex passes its directory
// check (lib/trust.js) there.
export function readerFor(shared, own = {}) {
  const optional = new Map()
  for (const key of shared) {
    if (!SHARED.has(key)) throw new TypeError(`readerFor: ${key} is not a shared optional key`)
    optional.set(key, SHARED.get(key))
  }
  for (const [key, valid] of Object.entries(own)) {
    if (REQUIRED.includes(key) || SHARED.has(key) || typeof valid !== "function") {
      throw new TypeError(`readerFor: ${key} cannot be a package's own key`)
    }
    optional.set(key, valid)
  }
  return (path, locate) => read(path, optional, locate)
}

function read(path, optional, locate) {
  if (typeof path !== "string" || !path || !isAbsolute(path)) return null
  let located = null
  let target
  let descriptor
  try {
    if (locate) {
      located = locate(path)
      if (located === null || typeof located !== "object" || typeof located.path !== "string") return null
    }
    // O_NONBLOCK keeps a FIFO from blocking the host process before fstat can refuse it; the regular-file check below
    // is still the gate.
    target = located ? located.path : path
    descriptor = openSync(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  } catch { return null }
  let data
  try {
    const info = fstatSync(descriptor, { bigint: true })
    // What was opened must be the file that was located: one swapped in between has another identity.
    // Match exactly for bigint located identities, and compare via Number() while older callers pass numbers.
    const sameId = (expected, actual) => (typeof expected === "bigint" ? expected === actual : Number(actual) === expected)
    if (located && (!sameId(located.dev, info.dev) || !sameId(located.ino, info.ino))) return null
    if (
      !info.isFile() ||
      info.nlink !== 1n ||
      info.uid !== BigInt(process.geteuid()) ||
      (Number(info.mode) & 0o077) !== 0 ||
      info.size > BigInt(MAX_BYTES)
    ) return null
    const buffer = Buffer.alloc(MAX_BYTES + 1)
    let length = 0
    while (length < buffer.length) {
      const count = readSync(descriptor, buffer, length, buffer.length - length, null)
      if (count === 0) break
      length += count
    }
    if (length > MAX_BYTES) return null
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer.subarray(0, length)))
  } catch { return null }
  finally {
    try { closeSync(descriptor) } catch { /* nothing to recover */ }
  }
  if (data === null || typeof data !== "object" || Array.isArray(data)) return null
  if (!REQUIRED.every(key => key in data)) return null
  if (!Object.keys(data).every(key => REQUIRED.includes(key) || optional.has(key))) return null
  if (data.chatEnabled !== true) return null
  for (const [key, valid] of optional) {
    if (key in data && valid(data[key]) !== true) return null
  }
  if (!REQUIRED.slice(1).every(key => typeof data[key] === "string" && data[key])) return null
  if (!["python", "directory"].every(key => isAbsolute(data[key]))) return null
  return Object.defineProperty(data, CONFIG_FILE, { value: target })
}
