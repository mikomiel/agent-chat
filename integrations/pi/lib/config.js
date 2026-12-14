// The one explicit Agent Chat opt-in for a Pi process. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_PI_CONFIG. There is no default
// path and no credential on the command line. Every failure returns null: chat
// stays off, and nothing is logged, so the host token never reaches a log line.
// A delegated child never joins, even when it inherits the variable.
import { closeSync, constants, fstatSync, openSync, readSync } from "node:fs"
import { isAbsolute } from "node:path"
import { TOOL_ROUTES } from "./notice.js"

export const PI_CHAT_CONFIG_ENV = "AGENT_CHAT_PI_CONFIG"
const MAX_BYTES = 16 * 1024
const REQUIRED = ["chatEnabled", "directory", "serverOrigin", "hostToken", "python"]
const OPTIONAL = ["noticeBodies", "harness", "toolRoute", "planEntries"]
const PLAN_ENTRY_KEYS = ["customType", "field", "values"]

// Extra custom entries that count as Plan Mode: 1 to 8 items, each with exactly these keys. `customType` is counted in
// Unicode code points, as the README states characters.
function planEntriesValid(items) {
  return Array.isArray(items) && items.length >= 1 && items.length <= 8 && items.every(item =>
    item !== null && typeof item === "object" && !Array.isArray(item) &&
    Object.keys(item).length === PLAN_ENTRY_KEYS.length && PLAN_ENTRY_KEYS.every(key => key in item) &&
    typeof item.customType === "string" && item.customType.length >= 1 && [...item.customType].length <= 128 &&
    typeof item.field === "string" && item.field.length >= 1 &&
    Array.isArray(item.values) && item.values.length >= 1 && item.values.length <= 16 &&
    item.values.every(value => typeof value === "boolean" || typeof value === "string"))
}

export function loadConfig(env = process.env, name = PI_CHAT_CONFIG_ENV) {
  const raw = env[name]
  if (typeof raw !== "string" || !raw || env.AGENT_CHAT_DELEGATED_CHILD === "1" || !isAbsolute(raw)) return null
  let descriptor
  try {
    // O_NONBLOCK keeps a FIFO from blocking the Pi process before fstat can
    // refuse it; the regular-file check below is still the gate.
    descriptor = openSync(raw, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  } catch { return null }
  let data
  try {
    const info = fstatSync(descriptor)
    if (!info.isFile() || info.uid !== process.geteuid() || (info.mode & 0o077) !== 0 || info.size > MAX_BYTES) return null
    const buffer = Buffer.alloc(MAX_BYTES)
    const length = readSync(descriptor, buffer, 0, MAX_BYTES, 0)
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer.subarray(0, length)))
  } catch { return null }
  finally {
    try { closeSync(descriptor) } catch { /* nothing to recover */ }
  }
  if (
    data === null || typeof data !== "object" || Array.isArray(data) ||
    !REQUIRED.every(key => key in data) ||
    !Object.keys(data).every(key => REQUIRED.includes(key) || OPTIONAL.includes(key)) ||
    (OPTIONAL.includes("noticeBodies") && "noticeBodies" in data && typeof data.noticeBodies !== "boolean") ||
    ("toolRoute" in data && !TOOL_ROUTES.includes(data.toolRoute)) ||
    ("harness" in data && data.harness !== "pi") ||
    ("planEntries" in data && !planEntriesValid(data.planEntries)) ||
    data.chatEnabled !== true ||
    !REQUIRED.slice(1).every(key => typeof data[key] === "string" && data[key]) ||
    !["python", "directory"].every(key => isAbsolute(data[key]))
  ) return null
  return data
}
