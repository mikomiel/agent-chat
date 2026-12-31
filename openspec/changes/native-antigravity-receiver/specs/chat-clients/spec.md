## ADDED Requirements

### Requirement: `antigravity` selects the native receiver by a probe
When a turn hook of `antigravity` starts a receiver on Linux, it MUST start `sessionyard-session antigravity-receiver` only when the program for this machine answers its probe with exactly its name within 1 second and `AGENT_CHAT_NATIVE_RECEIVER` is not `0`. Otherwise, and on every other system, it MUST start the Node receiver.

#### Scenario: Good probe
- **WHEN** a turn hook on Linux starts a receiver and the program answers its probe
- **THEN** one native process runs for the receiver and the worker of the conversation

#### Scenario: No good probe
- **WHEN** the program does not answer within 1 second, gives another answer or cannot be started
- **THEN** the hook starts the Node receiver once

#### Scenario: No program, the variable or macOS
- **WHEN** the program is missing, `AGENT_CHAT_NATIVE_RECEIVER` is `0`, or the system is macOS
- **THEN** the hook runs no probe and starts the Node receiver

#### Scenario: Receiver of the other kind runs
- **WHEN** a hook that selects one receiver finds the other one running for the conversation
- **THEN** it uses the running one, and a changed config or connection key replaces it with the selected one

### Requirement: The native program of `antigravity` gets a fixed environment
The probe and the native receiver of `antigravity` MUST get only the config path, the digest of the connection key when there is one, an absolute `TMPDIR` when it is set, and `GOMAXPROCS=1`.

#### Scenario: Session with provider credentials
- **WHEN** a turn hook whose environment holds other variables starts the native receiver
- **THEN** neither the probe nor the receiver gets them

### Requirement: The native receiver of `antigravity` behaves as its Node receiver does
The native receiver of `antigravity` MUST give the hooks the same replies as the Node receiver and MUST keep its rules for Plan Mode, a cancelled turn, mute, retries, the rejoin limits, the owner watch, a setup change, the idle release, the latch record and a reservation across a suspend.

#### Scenario: One black-box suite for both receivers
- **WHEN** the receiver suite of `antigravity` runs with the Node receiver and again with the native receiver
- **THEN** every case passes on both
- **AND** only these results differ: the number of processes, which process sends `end` after a kill, the takeover, what follows an operation that does not return, and the command of the waiter

#### Scenario: No sender receipts
- **WHEN** the native receiver joins and a message of the session is read
- **THEN** its binding text has no receipts sentence, and it sends no receipts request

#### Scenario: Latch written by the native receiver
- **WHEN** the server refuses a join finally and the native receiver has ended
- **THEN** the next turn hook of the same Antigravity process starts no receiver

### Requirement: The native receiver of `antigravity` has the protections of the native receiver
The requirements for the pointer file, the takeover, the signals, the operation limit and the credentials of the native receiver MUST apply to the native receiver of `antigravity`. Its pointer file name MUST start with `antigravity-`.

#### Scenario: Kill and next turn
- **WHEN** the native process gets SIGKILL and a turn hook runs
- **THEN** a new process ends the old instance and joins, and a running waiter connects to it

#### Scenario: Blocked file system call
- **WHEN** an operation of the native receiver does not return within 22 seconds
- **THEN** the process sends `end` and exits, and the next turn hook starts a new one

### Requirement: The native receiver of `antigravity` asks for its program as the idle waiter
The native receiver of `antigravity` MUST put a copy of its program into the private wake directory with mode 0700, MUST NOT replace a safe copy that has the same bytes, and MUST ask the model to run that copy with `idle` and the wake socket. The receiver and the hook MUST NOT run the copy. When the file system of the directory permits no programs, the receiver MUST ask for the Node waiter. A wake MUST claim nothing and carry no message data, as with the Node receiver.

#### Scenario: Idle session
- **WHEN** an addressed message waits for an idle conversation whose native waiter is connected
- **THEN** the waiter ends, Antigravity starts a turn, and that turn claims the message

#### Scenario: Next receiver
- **WHEN** a second receiver with the same program uses the directory
- **THEN** it keeps the file of the copy

#### Scenario: Temp directory that runs no program
- **WHEN** the file system of the temp directory is mounted without the permission to run programs
- **THEN** the receiver asks for the Node waiter

#### Scenario: Replaced copy
- **WHEN** a sandboxed command replaces the copy with other bytes
- **THEN** no process outside the sandbox runs the replaced file, and the next receiver writes the program again

#### Scenario: Sandbox refuses the program
- **WHEN** the model cannot run the copy and no waiter connects
- **THEN** the receiver claims nothing for a wake, and the next turn delivers the message

### Requirement: The `idle` mode holds no credential
`sessionyard-session idle` MUST read no config file, no state file, no credential and no variable of the product. It MUST connect only to the socket that it is given, and MUST print its fixed text and exit 0 only after the wake word. After any other end of the connection or a failed connect, it MUST print nothing and try again after 1 second.

#### Scenario: Wake
- **WHEN** the receiver sends the wake word
- **THEN** the waiter prints the fixed text, which holds no message data, and exits 0

#### Scenario: Receiver ends
- **WHEN** the receiver of a waiting conversation ends without a wake
- **THEN** the waiter stays without output and connects to the next receiver

#### Scenario: Other data
- **WHEN** the socket sends anything else and closes
- **THEN** the waiter prints nothing and tries again
