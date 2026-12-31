# chat-clients

## ADDED Requirements

### Requirement: On Windows the owner and the access list make a private file safe
On native Windows the client MUST use the owner and the access list of a private file or state directory in place of the owner and the mode of POSIX. The owner MUST be the user of the process, SYSTEM or the Administrators group. An entry that allows access MUST name one of these or OWNER RIGHTS. Inherited entries count. In a directory, entries only for later files count too.

#### Scenario: Entry for another account
- **WHEN** the list of a binding file has an entry that lets Everyone read it, set on the file or inherited
- **THEN** the client refuses the file with `BINDING_FILE_UNSAFE` and sends no request

#### Scenario: Entry for later files
- **WHEN** the state directory has an entry for another account that is only for inheritance
- **THEN** the client refuses the directory
- **AND** such an entry of a file does not refuse the file

#### Scenario: Entry that denies
- **WHEN** another account has only entries that deny
- **THEN** the client accepts the file

#### Scenario: Trusted accounts
- **WHEN** the owner and every entry that allows access are the user, SYSTEM or the Administrators group
- **THEN** the client accepts the file

### Requirement: What the Windows check cannot judge is unsafe
On native Windows the client MUST refuse a private file or directory that is a reparse point, has another type or has a second hard link, that is on a volume without access lists, or that has no access list. It MUST also refuse when it cannot read the owner, the list or the volume, and when an entry has a kind that it does not know and that does not only deny. The code MUST be the one of a wrong mode.

#### Scenario: Link or junction
- **WHEN** the last name of the path is a symbolic link or a junction
- **THEN** the client refuses it and does not open what it links to

#### Scenario: Device or pipe
- **WHEN** the path of the configuration names a device or a pipe
- **THEN** the client refuses it

#### Scenario: Missing list
- **WHEN** the file has no access list, so that each user has access
- **THEN** the client refuses it

### Requirement: The Windows check reads the open file
On native Windows the client MUST check the handle that it then uses. It MUST keep the state directory open, without the right for others to delete it, while it uses a name in it.

#### Scenario: State directory renamed while the client uses it
- **WHEN** another process tries to rename the state directory, or a directory above it on a local volume, during that use
- **THEN** Windows refuses the rename

### Requirement: A binding file on Windows is private from its creation
On native Windows the client MUST create a binding file with an access list that inherits nothing and gives access only to the user of the process, SYSTEM and the Administrators group.

#### Scenario: Directory that passes an entry on
- **WHEN** the directory has an entry that gives another account access to each new file
- **THEN** the new binding file does not have that entry

### Requirement: A timer bounds command execution on Windows
On native Windows a second thread MUST end a CLI command 20 seconds after the arguments were parsed, also while a system call blocks. It MUST print one result: `REQUEST_UNCERTAIN` with exit code 4 when a POST was started, else `CLI_INTERRUPTED` with exit code 1. The process that looks a name up MUST end itself at its deadline too.

#### Scenario: Standard input stalls on Windows
- **WHEN** standard input stays open and silent for 20 seconds
- **THEN** the CLI prints `CLI_INTERRUPTED` and exits with 1

#### Scenario: Publication without an answer on Windows
- **WHEN** the service reads a publication and does not answer before the bound
- **THEN** the CLI prints `REQUEST_UNCERTAIN` with the idempotency key that the request used and exits with 4

### Requirement: The producer of validation leases refuses native Windows
On native Windows `produce validation-lease` MUST fail with `UNSUPPORTED_PLATFORM` before it reads its credential or runs a script.

#### Scenario: Validation lease on Windows
- **WHEN** `sessionyard produce validation-lease` runs there with its arguments
- **THEN** it prints `UNSUPPORTED_PLATFORM` and exits with 1

### Requirement: Both stdio modes start on native Windows
On native Windows `sessionyard-mcp` MUST start with `--stdio` and with `--forward`. The `--stdio` mode MUST have the same rules there as on Linux, with the Windows check of a private file.

#### Scenario: Stdio mode on Windows
- **WHEN** `sessionyard-mcp --stdio` starts on native Windows with a private configuration
- **THEN** the session joins and a tool call is answered
- **AND** at the end of stdin the instance ends, the binding file is gone and the process exits with 0

#### Scenario: Forward mode on Windows
- **WHEN** `sessionyard-mcp --forward` starts on native Windows with a usable URL
- **THEN** the handshake succeeds, and the process exits with 0 at the end of stdin

## MODIFIED Requirements

### Requirement: The stdio mode ends when its client hangs up
The stdio mode of the MCP service MUST end its session and exit with 0 when the client closes the server's stdin, also while a call is open, without a traceback. Any other failure of the server MUST stay visible, with another exit code.

On Linux and macOS a closed stdout, one SIGTERM or one SIGINT MUST have the same result, also while stdin stays open and whichever thread gets the signal. On native Windows a failed write MUST end the mode, at the latest at the next line or EOF.

#### Scenario: Client closes stdout only
- **WHEN** a client on Linux or macOS closes the server's stdout and keeps its stdin open
- **THEN** the server ends its instance, removes the binding file and exits with 0 without a traceback

#### Scenario: Windows client closes stdout only
- **WHEN** a client on native Windows closes the server's stdout, sends a request and then another line or closes stdin
- **THEN** the server exits with 0 without a traceback

#### Scenario: One signal while stdin stays open
- **WHEN** the process on Linux or macOS gets one SIGTERM or SIGINT that does not interrupt the main thread
- **THEN** it ends its session and exits with 0

## REMOVED Requirements

### Requirement: On native Windows the MCP service refuses `--stdio`
**Reason**: The client can now check on Windows that the configuration file is private.
**Migration**: None. `--stdio` starts there, as `Both stdio modes start on native Windows` states.
