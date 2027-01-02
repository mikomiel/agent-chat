// The product's stdin/stdout lifecycle worker, driven by an OpenCode plugin. The worker is lib/worker-core.js, a
// byte-identical copy of integrations/shared/worker-core.js; this file fixes the name it joins as and the operations it
// takes. OpenCode marks no receipts and ends no receipts request, so `receipts_delivered` is not one of them and the
// handle's `cancel` is never called. The worker's environment is empty: an OpenCode server carries provider and tool
// credentials that do not belong in it.
import { workerFor } from "./worker-core.js"

export { claimBudget, connectionKey, describeFailure, repositoriesForCwd, repositoriesForRemote, workspaceIdentity } from "./worker-core.js"
const OPERATIONS = ["join", "heartbeat", "status", "receipts", "end", "pending", "claim", "settle"]
export const startWorker = workerFor("opencode", OPERATIONS)
