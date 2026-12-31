import { fileURLToPath } from "node:url"
import { nativeReceiverSuite } from "../../shared/native-receiver-suite.mjs"

nativeReceiverSuite({
  packageRoot: fileURLToPath(new URL("..", import.meta.url)),
  command: "antigravity-receiver",
  config: { AGENT_CHAT_ANTIGRAVITY_CONFIG: "/synthetic/chat.json", TMPDIR: "/synthetic/tmp" },
})
