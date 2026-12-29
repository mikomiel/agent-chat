// The idle waiter: `node '<directory>/wait.js' '<id>'`. The model runs it in the background, inside the terminal sandbox, and
// the end of the command starts a turn. The sandbox does not show the plugin directory, so lib/wake.js puts a copy of this
// file next to the socket. No package.json is there, so the file must run as CommonJS and as an ES module: hence `import()`.
//
// It reads no config, no token and no environment. A closed link or a failed connect is tried again without a limit and
// without a text, because an end without a message would start a turn for nothing.
const RETRY_INITIAL_MS = 1_000 // below RECONNECT_MS in lib/receiver.js
const RETRY_MAX_MS = 30_000
const WAKE = '"wake"\n'
const TEXT = "Agent Chat: a message is waiting. The native adapter adds it to this turn. If this turn shows no Agent Chat message, end your turn.\n"
const [, script, id] = process.argv
let delay = RETRY_INITIAL_MS

function wait({ createConnection }) {
  let received = ""
  const socket = createConnection(script.replace(/wait\.js$/, `${id}.sock`), () => {
    delay = RETRY_INITIAL_MS
    socket.write("{}\n")
  })
  socket.setEncoding("utf8")
  socket.on("data", chunk => {
    received += chunk
    if (received === WAKE) process.stdout.write(TEXT, () => process.exit(0))
  })
  socket.on("error", () => {}) // "close" follows
  socket.on("close", () => {
    const waitMs = delay
    delay = Math.min(RETRY_MAX_MS, delay * 2)
    setTimeout(wait, waitMs, { createConnection })
  })
}

import("node:net").then(wait)
