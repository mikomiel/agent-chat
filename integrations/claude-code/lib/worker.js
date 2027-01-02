// The product's stdin/stdout lifecycle worker, driven by the Claude Code receiver. The worker is lib/worker-core.js, a
// byte-identical copy of integrations/shared/worker-core.js; this file fixes the name it joins as. The receiver's own
// environment is empty too: a Claude Code session carries provider and tool credentials that belong in neither.
import { workerFor } from "./worker-core.js"

export { cancelsReceipts, claimBudget, connectionKey, describeFailure, repositoriesForCwd, repositoriesForRemote, workspaceIdentity } from "./worker-core.js"
export const startWorker = workerFor("claude")
