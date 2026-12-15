// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. DeepSeek takes no key of its own.
import test from "node:test"
import assert from "node:assert/strict"
import { loadConfig } from "../lib/config.js"
import { readerFor } from "../lib/config-core.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("deepseek", {
  loadConfig,
  env: "AGENT_CHAT_DEEPSEEK_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["noticeBodies", "toolRoute"],
})

// The core is byte-identical in every package that ships it, so its own contract is tested once, here.
test("deepseek: readerFor takes only the shared optional keys and lets no own key replace a required or shared one", () => {
  assert.equal(typeof readerFor(["noticeBodies", "toolRoute"]), "function")
  assert.equal(typeof readerFor([], { delivery: value => typeof value === "boolean" }), "function")
  for (const shared of [["delivery"], ["toolroute"], ["chatEnabled"], ["noticeBodies", "appServer"]]) {
    assert.throws(() => readerFor(shared), TypeError, JSON.stringify(shared))
  }
  for (const key of ["chatEnabled", "directory", "serverOrigin", "hostToken", "python", "noticeBodies", "toolRoute"]) {
    assert.throws(() => readerFor([], { [key]: () => true }), TypeError, key)
  }
  assert.throws(() => readerFor([], { delivery: true }), TypeError)
})
