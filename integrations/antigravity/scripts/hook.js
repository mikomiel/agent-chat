// Entry point of both hooks in hooks.json: `node hook.js <turn|stop>`.
import { nodeIo, runHook } from "../lib/hook.js"

const code = await runHook(process.argv[2], nodeIo()).catch(() => 0)
process.exit(code)
