# chat-clients

## ADDED Requirements

### Requirement: A macOS access list that allows access makes a private file unsafe
On macOS the client MUST refuse a private file or state directory whose access list has an entry that is not a denial, or whose list it cannot read to its end. This holds for the binding file, the state directory, the config of the stdio mode, the credential of `produce` and the config file of a package. The code MUST be the one of a wrong mode, except `CONFIG_FILE_UNSAFE` for the config file of a package.

#### Scenario: Entry that allows access
- **WHEN** a file with mode 0600 has the entry `everyone allow read`, set on it or inherited from its directory
- **THEN** the client refuses the file and sends no request

#### Scenario: Entry that denies
- **WHEN** the only entries of the file or directory are denials, such as `everyone deny delete`
- **THEN** the client accepts it

#### Scenario: List cannot be read
- **WHEN** the system call or the library of the system fails, or its answer has a form that the client does not know
- **THEN** the client refuses the file

#### Scenario: Entry removed
- **WHEN** `/bin/chmod -N` has removed the list
- **THEN** the client accepts the file

#### Scenario: Another system
- **WHEN** the client runs on Linux
- **THEN** its checks of owner, mode, type and links are the only ones, as before

### Requirement: The macOS check reads the open file
The client MUST read the access list and the options of the volume from the descriptor that it uses for the file. For the config file of a package, the worker MUST instead check the file that has the name at the join.

#### Scenario: File replaced after the open
- **WHEN** another file takes the name of a binding file after the client opened it
- **THEN** the check and the read are both of the file that the client opened

### Requirement: A macOS volume that ignores ownership makes a private file unsafe
On macOS the client MUST refuse a private file or state directory on a volume that ignores ownership, or whose options it cannot read. The codes are those of the access list.

#### Scenario: Volume that ignores ownership
- **WHEN** a file with mode 0600 is on a macOS volume that is mounted with `noowners`
- **THEN** the client refuses the file

### Requirement: The lease script of produce has the macOS check
On macOS `produce` MUST NOT run a lease script when the script or its directory fails the check of the access list or of the volume.

#### Scenario: Lease script that others can change
- **WHEN** the lease script of `produce` or its directory has the entry `everyone allow write`
- **THEN** the client does not run the script

### Requirement: The refusal of a private file has a fixed reason
When the Python client refuses a private file for its type, owner, mode, links, access list or volume, it MUST give a fixed reason that names the rule. The CLI MUST print the reason as `hint`. The stdio mode MUST write one line with the code and the reason on stderr. The reason MUST NOT hold the path or a value of the file.

#### Scenario: CLI
- **WHEN** a command runs with a binding file of mode 0644
- **THEN** it prints `BINDING_FILE_UNSAFE` with a `hint` that says that the file must have mode 0600

#### Scenario: Stdio mode
- **WHEN** the stdio mode starts with a config file that others can read
- **THEN** stderr has one line with `CONFIG_INVALID` and the reason, and stdout has only the protocol

### Requirement: On macOS a package names its config file to the worker
On macOS a package MUST give the path of the config file that it opened as `config_file` in the `join` frame. The worker MUST require it there and MUST check that file before it writes a binding record or sends a request. It MUST answer `CONFIG_FILE_UNSAFE` when the file is not private or the path is missing. On Linux a package MUST NOT send the field, and the worker MUST refuse it as an unknown field.

#### Scenario: Unsafe config file
- **WHEN** a session joins on macOS and an access list lets another user read the config file
- **THEN** the join fails with `CONFIG_FILE_UNSAFE`, and there is no binding record and no request
- **AND** the package does not join again by itself

#### Scenario: MCP client of a package
- **WHEN** the config file of `deepseek` names `mcpUrl` on macOS
- **THEN** the package sends the connection key to that URL only after a join, so never when the worker refuses the file

#### Scenario: Path missing
- **WHEN** a `join` frame on macOS has no `config_file`
- **THEN** the join fails with `CONFIG_FILE_UNSAFE`

#### Scenario: Linux
- **WHEN** a session joins on Linux
- **THEN** the `join` frame has no `config_file`
