// The product's stdin/stdout lifecycle worker, driven by the Antigravity receiver. The worker is lib/worker-core.js, a
// byte-identical copy of integrations/shared/worker-core.js; this file fixes the name it joins as.
import { workerFor } from "./worker-core.js"

export { cancelsReceipts, claimBudget, connectionKey, describeFailure, repositoriesForCwd, repositoriesForRemote, workspaceIdentity } from "./worker-core.js"
export const startWorker = workerFor("antigravity")
