// The worker tests are shared: integrations/shared/worker-suite.mjs runs them against this package's lib/worker.js.
import * as worker from "../lib/worker.js"
import { runWorkerSuite } from "../../shared/worker-suite.mjs"

runWorkerSuite("antigravity", worker, { harness: "antigravity", receipts: true })
