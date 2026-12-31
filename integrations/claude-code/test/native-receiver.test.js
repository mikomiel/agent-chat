import { fileURLToPath } from "node:url"
import { nativeReceiverSuite } from "../../shared/native-receiver-suite.mjs"

nativeReceiverSuite({
  packageRoot: fileURLToPath(new URL("..", import.meta.url)),
  command: "receiver",
  config: { AGENT_CHAT_CLAUDE_CONFIG: "/synthetic/chat.json" },
})
