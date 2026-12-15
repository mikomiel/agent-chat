// The worker tests are shared: integrations/shared/worker-suite.mjs runs them against this package's lib/worker.js.
import test from "node:test"
import assert from "node:assert/strict"
import * as worker from "../lib/worker.js"
import { workerFor } from "../lib/worker-core.js"
import { runWorkerSuite } from "../../shared/worker-suite.mjs"

runWorkerSuite("opencode", worker, { harness: "opencode", receipts: false })

// opencode is the package whose lib/worker.js narrows the worker's operations (#250): a narrowing may drop an
// operation, never add one, and a list with a name the worker does not have fails when the package loads.
test("opencode: workerFor takes a subset of the worker's operations and refuses any other name", () => {
  assert.equal(typeof workerFor("opencode", ["join", "heartbeat"]), "function")
  for (const operations of [["join", "shell"], ["receipts_cancel"], ["Join"]]) {
    assert.throws(() => workerFor("opencode", operations), TypeError, JSON.stringify(operations))
  }
})
