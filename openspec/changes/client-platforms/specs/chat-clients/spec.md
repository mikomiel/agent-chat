## ADDED Requirements

### Requirement: On native Windows the MCP service refuses `--stdio`
On native Windows the `--forward` mode MUST start. With `--stdio` the service MUST NOT read the configuration file or send a request, because it cannot check there that the file is private: it MUST exit with 2 and print one line with `UNSUPPORTED_PLATFORM`.

#### Scenario: Stdio mode on Windows
- **WHEN** `agent-chat-mcp --stdio` starts on native Windows
- **THEN** it exits with 2 after one line that names `UNSUPPORTED_PLATFORM` and no path, with no traceback

#### Scenario: Forward mode on Windows
- **WHEN** `agent-chat-mcp --forward` starts on native Windows with a usable URL
- **THEN** the handshake succeeds, and the process exits with 0 at the end of stdin

## MODIFIED Requirements

### Requirement: The stdio mode ends when its client hangs up
The stdio mode of the MCP service MUST end its session and exit with 0 when the client closes the server's stdin, stdout or both, also while a call is open, without a traceback. Any other failure of the server MUST stay visible, with another exit code.

On Linux and macOS one SIGTERM or SIGINT MUST end the session and exit with 0, also while stdin stays open and whichever thread gets the signal. On native Windows the mode MUST end at the end of stdin, and at the latest at a failed write.

#### Scenario: Client closes stdout only
- **WHEN** a client on Linux or macOS closes the server's stdout and keeps its stdin open
- **THEN** the server ends its instance, removes the binding file and exits with 0 without a traceback

#### Scenario: Windows client closes stdout only
- **WHEN** a client on native Windows closes the server's stdout, keeps its stdin open and sends a request
- **THEN** the server exits with 0 without a traceback when it cannot write the answer

#### Scenario: One signal while stdin stays open
- **WHEN** the process on Linux or macOS gets one SIGTERM or SIGINT that does not interrupt the main thread
- **THEN** it ends its session and exits with 0
