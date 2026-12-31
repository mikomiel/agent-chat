# Design

## Context

The facts below describe the source at `7d727f5`. The design assumes that the Python worker is gone (task 2.11 of `native-session-process`), so the native program is the only worker. Short paths are below `integrations/antigravity/`.

- Antigravity has no session start or end event. It runs `hook.js turn` before each model call and `hook.js stop` at the end of a turn (`hooks.json`).
- The terminal sandbox shows a command the system temp directory, but not the state directory and not the plugin (`lib/wake.js:1-3`).
- The release tarball of `antigravity` already holds the program (`scripts/check_release_artifacts.py`). A stripped static Linux amd64 build of this source has 6,492,320 bytes.
- The memory figures in `proposal.md` are from the measurement of release 0.23.0 in issue #350. They were not measured again for this design.

"Native receiver of Claude Code" is the Go code of the change `native-session-process`.

## Goals / Non-Goals

**Goals:** the behaviour of the Node receiver with one process for the receiver and the worker; one native program for the receiver and the waiter; a way back.

**Non-goals:** see `proposal.md`.

## Decision 1: The differences from Claude Code stay

The native receiver keeps each behaviour of this table.

| Behaviour of `antigravity` | Source |
|---|---|
| The only operations are `turn` and `stop`. Another one gets `bad_op`. There is no start, end, wait, title or resume | `lib/receiver.js:447-450` |
| Any turn hook starts a missing receiver, also in the middle of a turn | `lib/hook.js:81-91` |
| Plan Mode comes from `/plan` in the last user input, and stays through `Stop` | `lib/hook.js:29,80`, `lib/receiver.js:404-407` |
| `USER_CANCELED` reports stopped | `lib/hook.js:71`, `lib/receiver.js:408` |
| The `stop` reply asks the model to run a waiter. The hook gives the text only after `NO_TOOL_CALL`, else it refuses it | `lib/hook.js:72-76`, `lib/receiver.js:409-418`, `lib/channel.js:10-17` |
| A wake is one word and claims nothing. Each message id wakes once in 24 hours. The newest of several waiters is woken | `lib/receiver.js:350-378` |
| A waiter is asked for once until a wake, and not in the first 2 seconds of a receiver | `lib/receiver.js:34,103,413-417` |
| The waiter has a second socket and a script copy in a private temp directory, with `wake.id` and `wake.lock` in the state directory | `lib/wake.js:186-247`, `scripts/wait.js` |
| The config path is in `AGENT_CHAT_ANTIGRAVITY_CONFIG`. The config has `idleWake` | `lib/config.js:9,14` |
| Socket and lock names start with `antigravity-` | `lib/ipc.js:34-35` |
| The binding text has no receipts sentence, and there are no sender receipts | `lib/receiver.js:150-170` |
| No notice reaches the user: chat goes off without a text | `lib/receiver.js:81,216-223` |
| A stopped chat writes a latch record with the identity of the config file, and the receiver ends. The hook then starts none | `lib/receiver.js:476-483,494`, `lib/latch.js`, `lib/hook.js:87` |
| A gone owner ends the receiver at the next 30-second check, unless a delivery is open. Claude Code also waits 3 minutes without contact | `lib/receiver.js:483`, `claude-code/lib/receiver.js:865-869` |
| Only a turn moves the owner watch, and only when the watched owner is gone | `lib/receiver.js:451-468` |
| A differing setup digest, or a move while chat is off, retires the receiver. There is no outdated state and no resume hold | `lib/receiver.js:453-465` |
| The idle release also applies without a join, but not while a join is open or uncertain | `lib/receiver.js:476`, `claude-code/lib/receiver.js:861` |
| Output is `injectSteps`. The hook limits are 9 and 4 seconds | `lib/hook.js:19,58` |
| The receiver gets an absolute `TMPDIR` | `lib/hook.js:129-135` |

## Decision 2: One receiver, with a package profile

No new layer and no copy of the receiver. `internal/receiver` gets one value that names the package, set by the command.

**Used as they are:** frames, listener and locks (`socket.go`, `lock.go`), the pointer and the takeover (`takeover.go`), the operation limit (`process.go`), the worker in the process (`inprocess.go`, `worker.go`, `internal/worker`), boot, policy, reservation and notice rules, claim and settle (`deliver.go`), and the trust, clock, core dump and setup digest code of `internal/local`.

**Seams:**

| Seam | Today | For `antigravity` |
|---|---|---|
| Config variable and keys | `internal/local/config.go:71-73,102` | Own variable; `idleWake`, without `idleWakeHoldSeconds` and `mcpSessionArgument` |
| Socket prefix | `internal/local/config.go:187` | `antigravity-`; the pointer name follows |
| Harness name | `internal/receiver/process.go:57`, `binding.go:61` | `antigravity` |
| Receipts sentence and passes | `binding.go:41`, `pass.go:35` | Off |
| Hook operations | `hooks.go` | Own file for `turn` and `stop` |
| Wake | `waiter.go` | Own file: temp directory, second listener, wake word. `waiter.go` is not used |
| Latch record | None | Own file, write only. The Node hook reads it |
| Idle release and owner watch | `hooks.go` | The rules of the profile |

The latch name must hold the same process start time and config identity as `lib/latch.js` computes, and `wake.lock` must have the same holder line, because Node code reads both. A Go parity test compares the constants with `lib/receiver.js`, as `parity_test.go` does for Claude Code.

## Decision 3: Commands, selection and fallback

**Command.** `sessionyard-session antigravity-receiver <native session id> <owner pid>`. A second command leaves `receiver` of Claude Code unchanged.

**Selection.** `startReceiver` in `lib/hook.js:154-161` takes the rules of `claude-code/lib/hook.js`:

- Linux only, `AGENT_CHAT_NATIVE_RECEIVER` not `0`, and `nativeWorker()` gives a path.
- `probe` answers exactly within 1 second, inside the start lock.
- The probe and the program get the config path, the digest of the connection key, an absolute `TMPDIR` and `GOMAXPROCS=1`. That is `receiverEnv` without `AGENT_CHAT_NATIVE_WORKER`, which goes away with the Python worker.
- Both hooks use one function for these rules, `launchReceiver` in `integrations/shared/process.js`.
- After a bad probe, or when the system cannot start the program, Node follows once. It tries the same program as its worker, so chat goes off when the program is really broken. After a native start, no Node receiver follows.

The probe runs inside the turn hook limit. The time of the connect and the start already comes off the reply wait (`lib/hook.js:92-93`).

On macOS the hook starts the Node receiver with no probe, with the native worker and the Node waiter. The program refuses to run there, as for Claude Code.

A hook keeps a receiver that runs, of either kind. A probe does not show that the program knows the new command. A tarball holds a matching pair; a checkout needs the build command again after an update. Until then chat stays off, and each turn hook waits its start limit of 2.5 seconds.

## Decision 4: The idle mode

**Copy.** The receiver copies its own executable to `<temp>/agent-chat-<token>/sessionyard-session` with mode 0700. The directory, token, lock and socket rules of `lib/wake.js` do not change. It keeps an existing copy that is a regular file of the user with mode 0700, one link and the same bytes. Otherwise it writes a new file and renames it into place. A new file at each receiver start would give each running waiter its own copy of the program, and a temp directory can be in memory.

**Never run the copy outside the sandbox.** A sandboxed command can write to the temp directory, so it can replace the copy between a check and a start. No process outside the sandbox runs or reads the copy as code: not the receiver, not the hook, and not with `probe`. The hook probes only the program in the package directory.

**A temp directory that runs no program.** The receiver reads the mount flags of the directory (`statfs`, `ST_NOEXEC`). When programs cannot run there, or the call fails, it copies `scripts/wait.js` from the package and asks for the Node command of today. This does not detect a sandbox that refuses the program.

**Start.** The model runs `'<dir>/sessionyard-session' idle '<dir>/<id>.sock'`. The other words of the request stay as in `lib/channel.js:10-17`: `run_command`, `IsDaemon` true, no `BypassSandbox`.

**Work.** `idle` runs before the program disables core dumps or opens another file, and it holds no credential. It reads no config and no variable of the product. It uses one processor. It connects, sends the empty frame, and waits for the wake word. After that word it prints the fixed text of `scripts/wait.js` and exits 0. After any other end of the connection, or a failed connect, it tries again after 1 second, without a longer wait (#531).

**End.** Only a wake, or Antigravity, the terminal or the sandbox, ends it. The end of a receiver does not: the waiter connects to the next one.

**Cleanup.** Both receivers remove the directory only when it holds no socket and nothing but the two waiter files. `lib/wake.js:186-197` must learn the program name.

The waiter protocol does not change, so either waiter works with either receiver.

## Before the code: one live check

The Node waiter reaches the socket from the sandbox without an approval (README, live check with Antigravity CLI 1.6.3). That a native program runs there was unknown until this check. It passed on 2026-12-31. Task 2.1 in `tasks.md` has the results.

The program of the repository has no `idle` command yet. The check uses a throwaway `cmd/sessionyard-session` that has only `idle` and `probe`. It is not for merge.

1. Outside Antigravity: `d=$(mktemp -d "${TMPDIR:-/tmp}/sessionyard-check.XXXXXX")`, then `CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o "$d/sessionyard-session" ./cmd/sessionyard-session` in the throwaway tree.
2. Start a listener that sends the wake word 60 seconds after the frame:
   `node -e 'require("net").createServer(c => c.once("data", () => setTimeout(() => c.end("\"wake\"\n"), 60000))).listen(process.argv[1])' "$d/check.sock"`
3. In an Antigravity session with the terminal sandbox on, ask the model to run `'<d>/sessionyard-session' probe` with `run_command`, and then `'<d>/sessionyard-session' idle '<d>/check.sock'` with `IsDaemon` true and `WaitMsBeforeAsync` 500. Neither call sets `BypassSandbox`.

It passes only when all of these hold:

- No approval prompt appears for either call.
- `probe` prints `sessionyard-session` and exits 0.
- The waiter stays after the turn ends. At the wake word it prints its text and exits 0, and Antigravity starts a turn.
- After a closed terminal, and in a second run after `/exit`, no waiter process is left.

Record the Antigravity version, the sandbox setting and each result. Also record PSS and swap of this waiter and of `node wait.js`, from `/proc/<pid>/smaps_rollup`.

## The black-box suite

`antigravity` has no black-box suite: `test/e2e.test.js` uses a fake worker. The new `test/receiver-conformance.test.js` follows the suite of Claude Code: real hook commands and a real receiver against `integrations/shared/scripted-server.mjs`, started for `antigravity`. The package-independent helpers of the Claude Code suite move to `integrations/shared/`.

It runs the armed command as text, so it tests whichever waiter the receiver asks for. It passes on the Node receiver first. The only permitted differences between the two receivers are the number of processes, who sends `end` after a kill, the takeover, what follows an operation that does not return, and the armed command.

## Failure behaviour

| Case | Result |
|---|---|
| Bad probe, `AGENT_CHAT_NATIVE_RECEIVER=0`, or macOS | Node receiver and Node waiter |
| No program for the system | Chat stays off, as in every package |
| Receiver killed | The next turn hook starts one, which ends the old instance. The waiter connects again |
| Operation blocked for 22 seconds | `end`, then exit. An idle session gets no wake until its next turn |
| Wake directory unsafe or not writable | No wake; turn delivery goes on |
| Temp directory is mounted `noexec` | The Node waiter is asked for |
| Sandbox refuses the copy | No waiter connects, and this receiver asks no more (`lib/receiver.js:417-418`). Turn delivery goes on. The receiver does not learn why |
| Latch record cannot be written | The latched receiver stays |

The operation limit and the takeover are new for `antigravity`. The limit is a regression against the Node receiver, which stops its worker and joins again.

## Credential boundary

The native receiver holds the host token and the instance token in one process, under the rules of the native receiver of Claude Code. The waiter, its command line, the copy and the wake socket hold no credential and no message data. The socket takes no operation, and the mode 0700 directory limits it to the user.

## Rejected alternatives

- **A second program for the waiter:** more bytes to ship and review, and #531 decided on one program. `sessionyard-wait` also reads the config and the state directory, which the sandbox does not show.
- **Run the program from the plugin directory:** the sandbox does not show it.
- **A hard link to the program:** needs the plugin and the temp directory on one file system.
- **Keep `scripts/wait.js` with the native receiver:** one Node process stays for each idle session.
- **A second Go package for this receiver:** copies the join, delivery and takeover rules.

## Risks and limits

- A native waiter does not remove the process that the sandbox starts around a background command. It took about 71 MiB (PSS) in the live check, for the Go waiter and for the Node waiter. So the Go waiter saves about 6 MiB of about 80.
- The copy adds about 6.5 MB to the temp directory for each state directory.
- A sandboxed command can write to the temp directory, so it can replace the copy, as it can replace `wait.js` today. The replaced file then runs only where the model runs it: in the sandbox.
- The shared Antigravity server was never tested live.
- A switch back to Node leaves a killed native instance to its lease, up to 90 seconds.
- A Node receiver tries to open the wake place once. A native receiver that gives up a blocked operation keeps its wake socket until its last `end` has returned, up to 3 seconds. A Node receiver that starts in that time has no wake, which a test run showed. After an ordinary end the socket goes about 50 ms after the session socket, and 15 of 15 Node receivers that started then had their wake. The Node receiver gets no second try: the case needs a state directory that hangs for 22 seconds, comes back in those 3 seconds, and a hook that selects Node. Turn delivery goes on.

## Stop points

0. **The live check fails:** do not build the idle mode. The maintainer decides whether the receiver still moves to Go with the Node waiter.
1. **Pull request 2:** stop when parity needs behaviour that the Node receiver does not have.
2. **After the switch and a measurement:** stop when the receiver stays far above the about 7 MiB of a native Claude Code session. The sandbox process around a waiter does not count, because no waiter can remove it.

## Migration and rollback

Each pull request can be reverted alone. A user goes back with `AGENT_CHAT_NATIVE_RECEIVER=0` and a new Antigravity process, after the old receiver has ended, about 30 seconds after its process is gone. A conversation that is resumed earlier with the same setup keeps the old receiver, because the owner watch follows it (Decision 1). The pull request that switches writes the requirements into `openspec/specs/chat-clients/spec.md`. The archive then does not apply the delta a second time.

## Open Questions

- Does the same hold for a session on a shared Antigravity server? The live check used a standalone session.
- Does every documented install keep the executable mode of the program? Issue #350 shows installed sessions with the native worker. The install from a release archive has not been run (README).
- Which result counts as "far above" at stop point 2?
