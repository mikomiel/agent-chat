#!/usr/bin/env python3
"""Run the commands of an installed `sessionyard[mcp]` as a user and an MCP client do.

    python3 -I scripts/check_installed_client.py <directory of the commands>

The commands run in an empty directory, so nothing comes from the checkout. The configuration is synthetic and keeps
chat off, so nothing is sent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Timer

SECONDS = 60  # the first start on a new computer compiles every module
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "synthetic", "version": "0"},
    },
}


def check(holds: bool, what: str) -> None:
    if not holds:
        raise SystemExit(f"check_installed_client: {what}")


def initialize(command: list[str], environment: dict[str, str], work: Path) -> str:
    """Start a stdio server, make the handshake and close stdin. Returns what it wrote on stderr."""
    mode = command[1]
    with tempfile.TemporaryFile("w+") as errors:
        process = subprocess.Popen(
            command, cwd=work, env=environment, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors
        )
        assert process.stdin is not None and process.stdout is not None
        guard = Timer(SECONDS, process.kill)
        guard.start()
        try:
            process.stdin.write(json.dumps(INITIALIZE) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            process.stdin.close()
            code = process.wait()
        finally:
            guard.cancel()
            process.kill()
            process.stdout.close()
        errors.seek(0)
        written = errors.read()
    check(line != "" and "serverInfo" in json.loads(line).get("result", {}), f"{mode}: no handshake: {written}")
    check(code == 0, f"{mode}: exit code {code}: {written}")
    return written


def main(directory: str) -> int:
    commands = Path(directory).resolve()
    chat, mcp = str(commands / "sessionyard"), str(commands / "sessionyard-mcp")
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        shown = subprocess.run(
            [chat, "--help"], cwd=work, env=environment, capture_output=True, text=True, timeout=SECONDS
        )
        check(shown.returncode == 0 and "usage: sessionyard" in shown.stdout, "sessionyard --help failed")

        state, config = work / "state", work / "stdio.json"
        state.mkdir(mode=0o700)
        config.touch(mode=0o600)
        config.write_text(json.dumps({
            "chatEnabled": False, "serverOrigin": "https://chat.example.invalid", "hostToken": "a" * 64,
            "harness": "vibe", "directory": str(state),
        }), encoding="utf-8")
        named = {**environment, "AGENT_CHAT_MCP_STDIO_CONFIG": str(config)}
        written = initialize([mcp, "--stdio"], named, work)
        check("CONFIG_INVALID" not in written, f"--stdio refused a private file: {written}")
        config.chmod(0o644)
        written = initialize([mcp, "--stdio"], named, work)
        refused = "sessionyard-mcp: CONFIG_INVALID: the file gives access" in written
        check(refused, "--stdio took a file that others can read")
        initialize([mcp, "--forward", "http://127.0.0.1:1/mcp"], environment, work)
    print(f"the commands in {commands} work")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: check_installed_client.py <directory of the commands>")
    raise SystemExit(main(sys.argv[1]))
