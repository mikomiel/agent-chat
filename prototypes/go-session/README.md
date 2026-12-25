# Prototype: one Go process per Claude Code session

**No package uses this code.** It answers one question from issue #350: how much memory does one Go process per
session save, and how much of the behaviour must it repeat?

Today an idle session has three processes: the Node receiver, its Python worker and the Node `wait` hook. Here one
binary does all three jobs in two processes. The other hook commands stay in Node and talk to it unchanged.

- `receiver/` ports `integrations/claude-code/lib/receiver.js` and its libraries, and the `wait` hook.
- `worker/` ports `agent_chat.instance_worker` and its client. The receiver calls it in its own process.
- `cmd/worker` is the same worker as a separate process, for comparison.

## Build and run

Go 1.27, standard library only, Linux only.

    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o agent-chat-session ./cmd/agent-chat-session
    agent-chat-session receiver <native-session-id> <owner-pid>
    agent-chat-session wait < stop-hook-payload.json

Both read the file that `AGENT_CHAT_CLAUDE_CONFIG` names. `AGENT_CHAT_PROTOTYPE_WORKER=process` starts the `python` of
that file as a child worker instead. `-ldflags "-X main.workerMode=process"` makes that the default of a build.

## Result

Per idle session, 10 sessions, two runs each. MiB, private memory plus swap share, and PSS plus swap share:

| Server | Variant | Private | PSS | Processes | Threads | CPU ms/min |
|---|---|---|---|---|---|---|
| HTTPS | Node and Python | 34.7 / 34.7 | 37.6 / 37.5 | 3 | 15 | 72 / 70 |
| HTTPS | Go | 9.2 / 9.1 | 9.8 / 9.7 | 2 | 26 | 33 / 30 |
| HTTPS | Go, `GOMAXPROCS=1` | 7.1 / 7.1 | 7.7 / 7.7 | 2 | 10 | 16 / 16 |
| HTTPS | Go, `GOGC=50` | 8.0 / 8.0 | 8.5 / 8.6 | 2 | 26 | 35 / 29 |
| HTTP | Node and Python | 33.2 / 33.2 | 35.9 / 36.4 | 3 | 15 | 25 / 25 |
| HTTP | Go | 5.8 / 5.7 | 6.1 / 6.0 | 2 | 20 | 22 / 21 |

- With 30 sessions over HTTP: 33.2 / 33.2 MiB private for Node and Python, and 5.7 / 5.8 MiB for Go.
- `GOGC=50` over HTTP was worse than the default: 6.6 MiB private. `GOMAXPROCS=1` over HTTP gave 3.8 MiB.
- Conditions: a disposable server on loopback, no messages, 45 s to settle, 60 s for CPU, Node 24, Python 3.11, a
  shared machine with other load. Over HTTPS both workers load the system CA bundle. CPU counts only these processes.
- Go caused about 10 % fewer database transactions per minute (26 against 29). The cause is not known.
- Size: a binary of 6.9 MB, and 4,671 lines of Go without tests.

## What passes

- The 9 end-to-end tests of the Claude Code package, unchanged, with the Go receiver and a fake child worker, and again
  with the Go `wait`. They need a copy of the package whose spawn call starts the Go binary; it is not in this directory.
- One run with the real server and the in-process worker: join, a message in a turn, a wake, both settled `handed`, a
  sender receipt, session end, a refused token. No token was in argv, the environment, hook output or the server log.
- 60 existing Python worker tests against `cmd/worker`, with `scripts/python-tests.sh`, and 42 direct comparisons of both
  workers, with `scripts/compare.py`.
- A second, independent measurement: 34.7 / 34.6 MiB private for Node and Python and 9.4 / 9.4 MiB for Go over HTTPS.
- `go vet ./...` and `go test ./...`. The race detector did not run: it needs a C compiler.

## What is missing or different

- **A killed receiver loses its chat for the lease time.** After SIGKILL no worker is left to end the instance, so the
  server refuses the next join. The next binding came after 91 s; with Node and Python it came at the first prompt (0.3 s).
  SIGHUP has the same effect (105 s). A panic should have it too, but was not tested. SIGTERM is handled.
- **No hard limit on one worker operation.** Python has an alarm after 20 s and its parent stops it after 22 s. In one
  process, a file operation that hangs would hang the receiver. This comes from reading the code, not from a test.
- **No packaging.** A release would need a binary per platform, and the plugin has no build step today.
- Go polled 60 times where Node and Python polled 68 to 73 times (10 sessions, 60 s). The cause is not known.
- `hook.js resume-wait` has no Go command, so a resumed session keeps that Node process until its first Stop.
- No macOS support.
- Name lookup has no process of its own. Without cgo, Go does not use the name service modules of the system.
- Unpaired surrogates in JSON become U+FFFD: 2 of 87 shared notice vectors differ.
- The unit tests of the Node receiver import the JavaScript and were not ported. So Plan Mode, mute, retries, rejoin limits, a
  suspended host and changes of the owner process are ported but mostly not tested in Go.
- The JavaScript libraries are copies that other packages share. A Go port only for Claude Code would be a second owner
  of the notice text, the receipts state and the rejoin rules.
