// The one explicit SessionYard opt-in for a Codex session. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_CODEX_CONFIG. There is no default path and no credential on a command
// line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it: every
// failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A delegated
// child never joins, even when it inherits the variable.
import { isAbsolute } from "node:path"
import { readerFor } from "./config-core.js"
import { trustedFile } from "./trust.js"

// The harness this package joins as. The join frame and the socket name prefix both read it, so the code that
// was copied from another package carries no harness name of its own.
export const HARNESS = "codex"
export const CODEX_CHAT_CONFIG_ENV = "AGENT_CHAT_CODEX_CONFIG"
// The digest of the harness process's connection key, never the key: what a hook gives the receiver that it starts.
export const CONNECTION_KEY_DIGEST_ENV = "AGENT_CHAT_CONNECTION_KEY_DIGEST"

// The app-server control socket named as unix://PATH: an absolute path and no other scheme. Null when it is not.
// This only parses the path. `trustedSocket` in trust.js decides before every connection whether the socket and its
// directories can be trusted (CHAT_APPSERVER_UNTRUSTED), so a path that anyone else could replace is never connected to.
export function appServerPath(value) {
  if (typeof value !== "string" || !value.startsWith("unix://")) return null
  const path = value.slice("unix://".length)
  return path && !path.includes("\0") && isAbsolute(path) ? path : null
}

// `codexProgram` turns the queue wake on (lib/queue-wake.js), which checks the program itself before each command.
const readConfig = readerFor(["idleReleaseSeconds", "noticeBodies", "toolRoute", "forgeHosts"], {
  appServer: value => appServerPath(value) !== null,
  codexProgram: value => typeof value === "string" && !value.includes("\0") && isAbsolute(value),
})

// The way to the file is checked before the open, by the rule for the socket directories (trust.js): every directory on
// it is owned by the user or root and nobody else can change it, so no entry on the way can be replaced to point at
// another file. The file's own name is not followed. Its refusal (CHAT_CONFIG_UNTRUSTED) is a null like every other
// failure. `trust` is for tests: the file-system seams of trust.js (lstat, realpath, uid).
export function loadConfig(env = process.env, name = CODEX_CHAT_CONFIG_ENV, trust = {}) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name], path => trustedFile(path, { ...trust, refuse: "CHAT_CONFIG_UNTRUSTED" }))
}
