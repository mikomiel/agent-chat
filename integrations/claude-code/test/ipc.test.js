// The transport tests are shared: integrations/shared/ipc-suite.mjs runs them against this package's lib/ipc.js.
import * as ipc from "../lib/ipc.js"
import { processStartTime } from "../lib/process.js"
import { runIpcSuite } from "../../shared/ipc-suite.mjs"

runIpcSuite("claude", ipc, { longestDirectory: 71, moduleUrl: new URL("../lib/ipc.js", import.meta.url), processStartTime })
