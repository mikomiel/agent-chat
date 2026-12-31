# Design

## Facts from the probe

A probe of codex-cli 0.180.0 on 2026-12-31 ran the command by hand:

- An idle TUI started the turn 2 to 7 seconds after the command.
- A message queued during a turn ran as its own turn after it.
- Exit code 0 means only stored. A message for a closed session ran at the next resume.
- There is no command that lists or removes a stored message.
- The message is visible in the process list.
- The queued turn looks like a user prompt, and a `UserPromptSubmit` hook fired on it.

## Decisions

**Key.** `codexProgram` names the program. A boolean would need a search of `PATH`, which the receiver does not have. With `appServer` the key is not used, also while the app-server route cannot wake: one route for each session.

**Hook turn delivers.** The command carries a fixed text and no rows. The receiver claims nothing, so a wake that runs late, twice or never costs no attempt. The alternative, a claim with identifiers in the message, would hold a reservation for a turn that may run at a later resume.

**One stored wake.** A file `codex-<digest>.wake` with the pending message ids is created in the state directory before the command. It stays after every result, because a failure does not prove that nothing is stored. A receiver restart finds it.

**Proof that the turn ran.** The hook marks a prompt whose text is the wake text and nothing else. Another hook event proves nothing: the queued message waits while another turn runs, and that turn has its own events.

**Idle.** Only hooks say what the session does. A wake needs a `Stop` as the newest event, with a `permission_mode` that is not `plan`. A start, a resume and an `Interrupt` give no wake.

**Mode.** At `rust-v0.180.0`, `hook_permission_mode` in `codex-rs/core/src/hook_runtime.rs` returns only `default` or `bypassPermissions`. So the receiver reads the session file that the `Stop` names: the newest `turn_context` or `thread_settings_applied` record. A `turn_context` without `collaboration_mode` is a turn before the first Plan turn. Anything that cannot be read gives no wake.

**No loop.** The prompt hook of the queued turn renames the file to `codex-<digest>.wake.ran`, in one step. So the ids of the last wake stay known after the turn and after a restart. The receiver wakes again only for an id that is not among them.

**Program.** The path passes the trust rule of the config file. The file is a regular executable of the user or root that group and others cannot write. A link is refused. The check runs before each command.

**Credential boundary.** The command gets `HOME` and `CODEX_HOME` and no chat config, host token, key or binding. Its arguments are the session id and the fixed text.

## Plan Mode and closed sessions

The hooks give no knowledge of either.

- The hooks never report Plan Mode, so the mode comes from the session file. Its format is not a stable interface: a change can stop the wake, or let it run in Plan Mode. A switch to Plan Mode after the command, or one during a turn that a later record of that turn hides, is not seen. The queued turn then runs and its hook can deliver a peer message in Plan Mode. A peer message grants no authority. The route is off by default, and the README names the case.
- The receiver wakes only while the Codex process that it watches runs. A session that outlives its TUI in a daemon can still run a turn with nobody attached ([#219](https://github.com/mikomiel/sessionyard/issues/219)).
- A wake stored just before a session closes runs at its next resume. It claims nothing by itself.

The alternatives were no queue wake at all, or a wake that ignores Plan Mode. The explicit key leaves the rest of the choice to the operator of the host.

## Failure behavior

A program that fails the check starts nothing and leaves no mark. A command that fails or runs longer than 5 seconds leaves the mark, and the session gets no further queue wake until the queued turn runs or the user renames the file as that turn does. A muted session, a server that does not deliver and an unknown mute state start nothing.

## Evidence gaps

Not run against a real Codex: the package, the command with only `HOME` and `CODEX_HOME`, a plugin's hook on a queued turn, whether its `prompt` is exactly the wake text, the mode records of a real session file, and whether a queued turn keeps Plan Mode.
