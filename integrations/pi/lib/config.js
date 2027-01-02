// The one explicit SessionYard opt-in for a Pi process. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_PI_CONFIG. There is no default path and no credential on a command
// line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it: every
// failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A delegated
// child never joins, even when it inherits the variable.
import { readerFor } from "./config-core.js"

export const PI_CHAT_CONFIG_ENV = "AGENT_CHAT_PI_CONFIG"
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

// `harness` may only name this package (#250 decision 4: kept, and checked here).
const readConfig = readerFor(["idleReleaseSeconds", "noticeBodies", "toolRoute", "forgeHosts"], {
  harness: value => value === "pi",
  planEntries: planEntriesValid,
})

export function loadConfig(env = process.env, name = PI_CHAT_CONFIG_ENV) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name])
}
