## ADDED Requirements

### Requirement: codex wakes an idle session with `codex queue` only by explicit configuration
The `codex` package MUST run `codex queue` only when its config names `codexProgram`, an absolute path, and names no `appServer`. Before each command that path MUST pass the path rule of the config file and name a regular executable file of the current user or root that group and others cannot write. A wake MUST need a `Stop` as the newest hook event.

#### Scenario: An idle session with a pending message
- **WHEN** `codexProgram` is set without `appServer`, the newest hook event is a `Stop`, the session file says that the session is not in Plan Mode, the server offers a pending message, the session is not muted and the Codex process runs
- **THEN** the receiver runs the command once

#### Scenario: Both routes are configured
- **WHEN** the config names `appServer` and `codexProgram`, whether or not the app-server route can wake
- **THEN** the receiver runs no `codex queue` command

#### Scenario: A program that cannot be trusted
- **WHEN** the path is a link, is missing, is not executable, can be written by group or others, or belongs to another user
- **THEN** nothing is started and no wake is recorded
- **AND** delivery by hooks works as without the key

#### Scenario: A muted or working session
- **WHEN** the session is muted, its mute state cannot be read, the newest hook gave no `permission_mode`, an `Interrupt` holds, or a turn runs as far as the hooks tell
- **THEN** the receiver runs no command

#### Scenario: A hook event while the receiver asks
- **WHEN** a hook event arrives after the receiver asked for pending messages and before it started the command
- **THEN** no command runs for that answer

### Requirement: codex queues no wake in Plan Mode
The hooks of codex-cli 0.180.0 never report Plan Mode. So before each command the receiver MUST read the newest `turn_context` or `thread_settings_applied` record of the session file that the `Stop` named. That record MUST say that the session is not in Plan Mode. A mode that cannot be read MUST give no command.

#### Scenario: A session in Plan Mode
- **WHEN** the newest record says Plan Mode, after a Plan turn or a switch with no turn, or the newest hook said `plan`
- **THEN** the receiver runs no command

#### Scenario: A mode that cannot be read
- **WHEN** the `Stop` named no session file, or the file cannot be read or holds no such record in the part that is read
- **THEN** the receiver runs no command and records no wake

### Requirement: The codex queue wake carries a fixed text and claims nothing
The command MUST be `queue --thread <thread id> --message <text>`, an argument list without a shell, with closed input, a time limit and no environment variable but `HOME` and `CODEX_HOME`. The text MUST be fixed and say that a program queued it. It MUST NOT carry a body, an identifier, peer text, a credential or binding data. The receiver MUST NOT claim or settle anything for this wake.

#### Scenario: The queued turn delivers
- **WHEN** the queued turn runs
- **THEN** its prompt hook delivers what is pending at that time by the rules of a turn that runs

#### Scenario: A wake that runs at a later resume
- **WHEN** a stored wake for a closed session runs at its next resume
- **THEN** the wake has claimed nothing
- **AND** the hook of that turn delivers only what is pending then

#### Scenario: A session id that is not a thread id
- **WHEN** the session id of the hooks is not a thread id
- **THEN** nothing is started and no wake is recorded

### Requirement: codex holds at most one stored queue wake for a session
Before the command the receiver MUST record on disk that a wake may be stored. While the record exists it MUST NOT run a second command, after any result and after a restart. Only a prompt hook whose prompt is the wake text and nothing else MUST remove it. A later wake MUST need a pending message that was not pending at the last one, also after a restart. The package README MUST say when a queued turn can still run in Plan Mode and that a stored wake cannot be taken back.

#### Scenario: A command whose result is not known
- **WHEN** the command fails or runs out of time, or the receiver restarts after it
- **THEN** no second command runs while the record exists

#### Scenario: The queued turn ran
- **WHEN** the prompt hook of the queued turn arrives, and after a later `Stop` a new message is pending
- **THEN** the record is removed and one new wake runs

#### Scenario: Another hook event
- **WHEN** a tool event, a `Stop`, a session start or a prompt with another text arrives while the record exists
- **THEN** the record stays
