// The idle waiter: `node '<directory>/wait.js' '<id>' [max_disconnected_seconds]`. The model runs it in the background,
// inside the terminal sandbox, and the end of the command starts a turn. The sandbox does not show the plugin directory, so
// lib/wake.js puts a copy of this file next to the socket. No package.json is there, so the file must run as CommonJS and as
// an ES module: hence `import()`.
//
// It reads no config, no token and no environment. A closed link or a failed connect is tried again without a limit and
// without a text, because an end without a message would start a turn for nothing. An optional positive max disconnected
// time instead writes a private marker and ends with a retirement text after that much continuous disconnect.
const RETRY_MS = 1_000 // below RECONNECT_MS in lib/receiver.js
const WAKE = '"wake"\n'
const TEXT = "SessionYard: a message is waiting. The native adapter adds it to this turn. If this turn shows no SessionYard message, end your turn.\n"
const EXPIRED = "SessionYard: idle waiter expired after continuous disconnect. Do not start the waiter again until asked.\n"
const [, script, id, maxArg] = process.argv

function maxDisconnectedMS() {
  if (maxArg === undefined) return 0
  if (!/^\d+$/.test(maxArg)) process.exit(0) // an invalid limit asks for no wait and starts no turn
  const seconds = Number(maxArg)
  if (!Number.isSafeInteger(seconds) || seconds > Math.floor(Number.MAX_SAFE_INTEGER / 1_000)) process.exit(0)
  return seconds * 1_000
}

function run({ createConnection }, fs, crypto, maxMS) {
  const socketPath = script.replace(/wait\.js$/, `${id}.sock`)
  let disconnectedSince = performance.now()
  let expired = false

  const expire = () => {
    if (expired) return
    expired = true
    try {
      const marker = `${socketPath}.expired`
      const temporary = `${marker}.${crypto.randomBytes(8).toString("hex")}`
      const fd = fs.openSync(temporary, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_NOFOLLOW, 0o600)
      fs.closeSync(fd)
      try { fs.renameSync(temporary, marker) } catch { try { fs.unlinkSync(temporary) } catch { /* gone */ } }
    } catch { /* the marker is best effort */ }
    process.stdout.write(EXPIRED, () => process.exit(0))
  }

  const retry = () => {
    if (expired) return
    if (maxMS > 0 && performance.now() - disconnectedSince >= maxMS) return expire()
    let delay = RETRY_MS
    if (maxMS > 0) delay = Math.min(delay, Math.max(0, maxMS - (performance.now() - disconnectedSince)))
    setTimeout(attempt, delay)
  }

  const attempt = () => {
    if (expired) return
    let connected = false
    let received = ""
    const socket = createConnection(socketPath, () => {
      connected = true
      disconnectedSince = performance.now()
      socket.write("{}\n")
    })
    socket.setEncoding("utf8")
    socket.on("data", chunk => {
      received += chunk
      if (received === WAKE) process.stdout.write(TEXT, () => process.exit(0))
    })
    socket.on("error", () => {}) // "close" follows
    socket.on("close", () => {
      if (connected) disconnectedSince = performance.now()
      retry()
    })
  }

  attempt()
}

const maxMS = maxDisconnectedMS()
Promise.all([import("node:net"), import("node:fs"), import("node:crypto")]).then(([net, fs, crypto]) => run(net, fs, crypto, maxMS))
