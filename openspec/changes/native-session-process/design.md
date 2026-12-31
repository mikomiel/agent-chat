# Design

## Context

The facts below describe the source at `c101dcf`.

- A package starts `python -I -m agent_chat.instance_worker` with an empty environment and sends one request at a time (`integrations/shared/worker-core.js`). The worker arms a 20-second alarm for each request. The package waits 22 seconds, then closes stdin, sends SIGTERM after 4 seconds and SIGKILL after 5.
- When its parent dies, the worker reads the end of stdin, removes the binding record and ends the instance. This is why a killed Node receiver costs no lease today. A single process has no such child.
- `sessions.register` refuses a second boot identifier with `BINDING_CONFLICT` while the instance of the first one is live, and its lease is 90 seconds.
- `POST /v1/instance/end` needs only the instance token, can be repeated, and closes only the instance of that token. The token is in the binding record `<boot id>.json`, which a kill leaves on disk.
- `serve` in `ipc-core.js` probes the session socket only when the socket path exists. A missing path therefore does not prove that the old receiver is gone.
- At a clean end the Node receiver releases its listener before its worker ends the instance.

"Boot identifier" always means the `boot_id` of one join, never the boot identifier of the kernel.

## Goals / Non-Goals

**Goals:** the same behaviour as today with fewer processes; recovery after a kill without a wait for the lease; a hard limit for each operation; a way back at every step.

**Non-goals:** see `proposal.md`.

## Decision 1: Two tracks, one program

Track A puts the native worker into every package behind the existing worker protocol, and ends with the removal of the Python worker. Track B puts the receiver of Claude Code and that same worker into one process. Neither track waits for the other, with one exception: the takeover and the switch of track B need the native worker and the packaging of track A.

The pointer, the takeover and the 22-second limit apply to track B only. In track A the JavaScript parent keeps its present limits, and the end of stdin still ends the instance.

Each requirement of the delta belongs to one track:

| Track | Requirements |
|---|---|
| A | The native worker answers the worker protocol |
| A | The native worker opens one connection for each request |
| A | A package selects the native worker by its file |
| A | A package starts at most one worker for a join |
| A | The package tarballs carry the native session program |
| A | The marketplace entry installs the release archive |
| A | The stdio mode sends its requests in its own process |
| A | All MODIFIED, REMOVED and RENAMED requirements |
| B | `claude-code` selects the native receiver by a probe |
| B | The native receiver behaves as the Node receiver does |
| B | The native receiver names its process and its boot identifier in a pointer file |
| B | The native receiver ends the instance of a killed process before it joins |
| B | A takeover needs the socket and a process that is gone |
| B | The native receiver removes only its own pointer |
| B | A signal ends the instance of the native receiver |
| B | The native receiver exits when an operation does not return |
| B | The native receiver keeps its credentials in the process |

## Decision 2: Parity of the worker

- Frames, requests, codes, records and limits stay as in the Python worker, and the conformance suite pins them. `AGENT_CHAT_WORKER_CMD` selects the program that the suite tests, and no case may be skipped.
- Each HTTP request opens one connection and closes it, as `Client.request` does. The prototype reused connections and repeated a GET on a reused one. That adds a failure that Python does not have, so it is not ported. Go's `http.Transport` is not used, because it can repeat a request by itself.
- A join resolves the server name once. All later requests of that instance use those addresses.
- The program disables core dumps before it reads a credential, as `sessionyard-wait` does.

## Decision 3: Selection

**Worker (track A).** `worker-core.js` selects the program by its exact platform file name, and only when it is a regular file with execute permission. There is no probe: OpenCode, Pi and DeepSeek run this code inside the harness process, and a probe would block it.

`start` writes the join frame to the pipe at once, before Node can report a failed start. So "the join frame was not sent" is not a usable test. The rule is: no second worker follows for a join, because the join may have been sent. A program that starts and then fails is handled as a failed worker is today. Without a usable program, or when the operating system starts no process, the package reports `CHAT_WORKER_UNAVAILABLE` and turns chat off. While the packages still had the Python worker, it followed once in these two cases, and `AGENT_CHAT_NATIVE_WORKER=0` selected it.

**Receiver (track B).** The program takes the arguments of the Node script: `sessionyard-session receiver <native session id> <owner pid>`. The hook runs `probe` with a limit of 1 second inside the start lock, and starts Node when the answer is not exact. The Node receiver then starts the same program as its worker, and chat is off when that fails too. There is no automatic fallback after a good probe.

**Variables.** Claude Code, Codex and Antigravity start their receiver with a fixed environment: the config path and the key digest, for Antigravity also `TMPDIR`, and for Codex with the queue wake (`codexProgram` without `appServer`) also `HOME` and `CODEX_HOME`. The worker's own environment stays empty.

## Decision 4: Pointer and takeover (track B)

**Pointer.** The file `claude-<digest>.boot` is next to the session socket. It has mode 0600 and holds one line, `<pid> <start time> <boot id>`: the process and the boot identifier of its newest join. It holds no token. The receiver writes it through a temporary file and a rename before each join, while it holds the bind lock. Another process holds that lock only while it probes and binds, so a lock that is taken is tried again for up to 2 seconds. A write that still fails is handled as a failed write of the binding record.

**Conditions.** A new process ends the old instance only when both hold:

1. It has won the session socket under the bind lock.
2. The exact process that the pointer names is gone: the pid does not run, or it runs with another start time. This is the rule of `holderGone` in `ipc-core.js`. A start time that cannot be read proves nothing.

The socket alone is not enough, because its path can be missing while its owner lives. In that case the new process gets `BINDING_CONFLICT` and waits with the normal back-off.

**Sequence.**

1. After it has won the socket and before its first join, the process reads the pointer once, and the record that it names. It checks owner, mode, link count, native session identifier and origin, and keeps the token in memory.
2. Before each join until its own first join succeeds, it checks condition 2 again and sends `end` with the old token to the origin in the record, for at most 3 seconds. A confirmed `end` is not repeated.
3. `UNAUTHENTICATED` does not finish the takeover. The registration of the killed process can still commit after it, and only the old token can end that instance.
4. It removes the old record after its own first join.
5. A rejoin never reads the pointer. Otherwise two live processes could end each other's instances in turn.

**Clean end.** The process removes the pointer under the bind lock, only while it still names its own boot identifier, and before it releases the listener. Every write holds that lock too, so no successor can write its pointer between the check and the removal, also when it won the socket because the path of this process was missing. Without the bind lock, the process leaves the pointer: it does no harm once the record is gone.

SIGTERM, SIGINT and SIGHUP cause a clean end.

## Decision 5: The limit of one operation (track B)

Network input and output of an operation end after 20 seconds. This is an ordinary failure, and the receiver handles it as today.

A call can also block outside the network, for example in a file system that hangs, and Go cannot stop a blocked thread. When an operation has not returned after 22 seconds, the process:

1. closes the listener descriptor and leaves the socket file,
2. sends `end` with the token in memory for at most 3 seconds, on another thread and without file access,
3. exits, whatever the result is.

It takes no lock and removes no file, because those calls can block in the same directory. The server settles an open claim as uncertain, as at every end of an instance.

This is a regression: the Node receiver stops its worker and rejoins by itself, but after this exit the session has no chat until its next prompt or session start. The recovery needs a working state directory, because the socket, the lock, the pointer and the records are all in it. A thread in an uninterruptible call can also delay the end of the process; until it ends, it counts as running and there is no takeover.

## Decision 6: Delivery

The program ships in `lib/native/` of each package tarball, as `sessionyard-wait` does, with mode 0755 and the Go licence. This replaces the rule of 2026-12-25 for platform wheels. The targets are Linux amd64 and arm64, and macOS arm64 for the worker only. Intel Macs have no program, so chat stays off there. The native receiver has no suspend-aware clock on macOS, so the hook starts the Node receiver there, with the native worker, and `sessionyard-session receiver` refuses to run.

A marketplace install from git has no native program, so the marketplace entry is an `archive` source: the zip `sessionyard-claude-code.zip` of the release, at the URL of its tag. The pack step writes it from the `claude-code` tarball, and release-please moves the version in the URL. Claude Code has this source since 2.1.224.

A trial on 2026-12-31 with Claude Code 2.1.358, in an empty configuration directory and against a local HTTPS server, showed:

- An install keeps the mode of a Unix zip entry. The programs had mode 0755, and both probes answered from the installed place. A zip without Unix attributes gave mode 0644.
- Claude Code takes a zip, not a `.tgz`, and refuses a plain HTTP or loopback URL.
- `sha256` is optional. With a wrong value the install fails.
- An update whose download fails keeps the installed version.

The entry has no `sha256`. The zip is built from the tag that holds the entry, so the digest would have to be known before the tag exists. That needs a reproducible zip and a step that writes the digest into the release pull request after each rebuild of it. A published release of this repository is immutable and its tag cannot move, so the URL of a tag keeps one file. A marketplace that names the previous release was rejected, because a tag then does not pin its own version. An `npm` source with a link to the tarball is not possible: Claude Code refuses a tarball link on github.com.

Two limits stay. Claude Code checks no digest of the download. From the merge of a release pull request until the release is public, the URL on `main` does not exist; the same holds on `main` from the merge of this entry until the first release with the zip. Tags up to v0.23.0 keep the install from git.

References: [plugin sources](https://code.claude.com/docs/en/plugins/marketplace-reference#plugin-sources), [download limits](https://code.claude.com/docs/en/plugins/host-marketplace#stay-within-the-download-limits-for-hosted-files), [versions](https://code.claude.com/docs/en/plugins/loading#versions-and-updates).

Each package README also documents a start from a checkout, which has no native program either. One build command, with the Go version of `go.mod`, writes the program for this machine into `lib/native/` of a package. That directory stays out of git. The pack step leaves it out of the copy that it packs and fills that copy with programs that it builds itself, so no locally built file gets into a tarball. In a checkout without this build chat stays off.

## Decision 7: Stdio mode without a worker

The mode uses in-process operations, but not the default ones of `Adapter`. Those send a heartbeat failure to the rejoin policy at once, so a short server restart would cost the instance. The new operations keep three rules of today:

- A heartbeat outage is tolerated until the 90-second lease of the last confirmed heartbeat can have ended.
- The join resolves the name once, and later requests use its addresses.
- After any other failure of a joined instance, the record is removed and one `end` is sent before the adapter plans a rejoin. A failed join is no such failure: its record and its boot identifier stay for the next try, because the registration can have committed, and only the same boot identifier adopts it.

The worker child could finish its `end` after its parent was killed. One process cannot: after SIGKILL the instance waits for its lease.

## Decision 8: Removal of the Python worker

The Python worker is removed only when all of these are true:

1. Every package uses the native worker by default.
2. macOS has a tested native worker.
3. The stdio mode starts no worker.
4. Every documented install has the program: the tarball, the marketplace install, and a checkout after the one build command of its README.
5. One full release had the native worker as the default in all packages.

The removal follows 0.23.0, which is the release of condition 5 and the last version with the Python worker. Task 2.8 met condition 4 for the marketplace install.

`instance_client.py`, `instance_file.py` and `client.py` stay for the CLI, the `Adapter` and the MCP service. The Node receiver of Claude Code stays, with the native worker, for macOS and as the fallback.

## Rejected alternatives

- **Supervisor or parent-death signal:** a second process gives back part of the saving, and one kill of the process group can end both.
- **Replacement at join on the server:** weakens `BINDING_CONFLICT`, which protects a session that is live in two processes.
- **Adoption of the old boot identifier:** works only while the lease and the record are fresh and the connection key is the same. An `end` has no such conditions.
- **Takeover on the socket alone:** ends the instance of a live process whose socket path was removed.
- **Worker as a child of the native receiver:** solves the kill and the limit, but gives back part of the saving.
- **Platform wheels:** need a new build matrix, and no Python consumer needs the program after Decision 7.
- **Binaries in git, or a download at run time:** nobody can review the bytes, or session start gets a new network dependency.
- **One process for all sessions:** one crash ends every session, and all instance tokens share one process.

## Failure behaviour (track B)

| Case | Result |
|---|---|
| Process killed, next prompt arrives | The next process ends the old instance and joins |
| Process killed, no next process | The lease ends the instance |
| Socket path missing, owner lives | No takeover; the new process meets `BINDING_CONFLICT` and backs off |
| Server does not answer the `end` | The join is still tried; before each later join the `end` is sent again |
| Pointer or record missing, unsafe or of another session | No takeover; a live old instance waits for its lease |
| Operation blocked for 22 seconds | `end` for at most 3 seconds, then exit |

## Credential boundary

The native receiver holds the host token and the instance token in one process. Today the receiver holds the first, and the worker holds both. Neither token goes into an argument, an environment, the pointer, an output or a log. The takeover sends the old token only to the origin in its own record. A crash writes no core file.

## Risks and limits

- **Way back to Node:** the Node receiver does not read the pointer. After a switch back, the instance of a killed native process waits for its lease, up to 90 seconds.
- **Kill before the first join:** when the new process is killed before the old instance is ended, its pointer has replaced the old one. The old instance then waits for its lease. The same holds for a new process that overwrote the pointer of a live owner.
- **Kill during a clean end:** the record and the pointer can already be gone, so the instance waits for its lease.
- **Process check:** it is valid in one PID namespace. A state directory that containers share can show a live process as gone, as the present locks do. A dead process that nobody reaps counts as running.
- **Leftover pointers:** the pointer of a killed session that never starts again stays on disk. It is one line without a secret.
- **Name lookup:** a static Go program reads `/etc/hosts` and `resolv.conf` but loads no NSS modules. A server name that only such a module resolves fails with `TRANSPORT_UNAVAILABLE`.
- **CA selection:** Go reads the CA bundle of the system. A private CA that only the configured Python trusts does not work.

## Stop points

1. **After the native worker passes the suite:** stop when parity needs behaviour that the Python worker does not have.
2. **After the switch of Claude Code and a measurement in real use:** stop when the saving is far below the prototype.

The comment that sets the scope and the order names no stop points. These two come from the decision comment before it, mapped to the tracks. The figure of 25 MiB there includes the waiter, which is already native; the reference is now about 17 MiB.

## Migration and rollback

Each switch is one small pull request that can be reverted alone. A user goes back to the Node receiver with `AGENT_CHAT_NATIVE_RECEIVER=0` and a new session process. For the worker, the way back is the exact version of the last release with the Python worker.

The main specification describes shipped behaviour. Each pull request that ships a requirement of this change writes it into `openspec/specs/chat-clients/spec.md`. The archive then does not apply the delta a second time.

## Open Questions

- Which measured saving counts as "far below the prototype" at stop point 2?
- Does a downloaded program for macOS need more than the ad hoc signature of the Go linker, for example a notarization? No test covers a downloaded tarball on macOS yet. This blocks the removal.
