// Entry point of the detached per-conversation receiver, started by a turn hook: `node receiver.js <conversation id> <owner
// pid>`. It stays up until the idle release, a changed setup or the owner check ends it.
import { runReceiver } from "../lib/receiver.js"

const code = await runReceiver(process.argv.slice(2), process.env).catch(() => 1)
if (code !== 0) process.exit(code)
