// The notice tests are shared: integrations/shared/notice-suite.mjs runs them against this package's lib/notice.js.
import * as notice from "../lib/notice.js"
import { runNoticeSuite } from "../../shared/notice-suite.mjs"

runNoticeSuite("antigravity", notice, new URL("../lib/notice.js", import.meta.url))
