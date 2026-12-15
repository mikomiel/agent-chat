// The policy tests are shared: integrations/shared/policy-suite.mjs runs them against this package's lib/policy.js.
import * as policy from "../lib/policy.js"
import { runPolicySuite } from "../../shared/policy-suite.mjs"

runPolicySuite("claude-code", policy)
