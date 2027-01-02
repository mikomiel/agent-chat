// The product's stdin/stdout lifecycle worker, driven by a Pi process. The worker is lib/worker-core.js, a
// byte-identical copy of integrations/shared/worker-core.js; this file fixes the name it joins as.
import { workerFor } from "./worker-core.js"

export { CLOSE_MS, cancelsReceipts, claimBudget, connectionKey, describeFailure, repositoriesForCwd, repositoriesForRemote, workspaceIdentity } from "./worker-core.js"
export const startWorker = workerFor("pi")
