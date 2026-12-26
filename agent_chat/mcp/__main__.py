"""Launch the optional Agent Chat MCP service over Streamable HTTP, or its stdio mode for one session."""

from __future__ import annotations

import argparse
import logging
import sys

from . import CALL_LOG
from .stdio import CONFIG_VARIABLE, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-chat-mcp",
        description="Agent Chat MCP service: Streamable HTTP (bearer connection keys or instance tokens) or stdio.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", metavar="PATH", help="serve Streamable HTTP with this JSON configuration file")
    mode.add_argument(
        "--stdio", action="store_true", help=f"serve one pull-only session; {CONFIG_VARIABLE} names its private file"
    )
    args = parser.parse_args(argv)
    # On stderr, because stdout carries the protocol in the stdio mode.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    CALL_LOG.addHandler(handler)
    CALL_LOG.setLevel(logging.INFO)
    if args.stdio:
        serve()
        return 0
    # Only here: the stdio mode may run as a thin client, which loads none of these.
    import uvicorn

    from .app import create_app
    from .config import load_config

    try:
        config = load_config(args.config)
    except OSError:
        print("agent-chat-mcp: CONFIG_UNREADABLE", file=sys.stderr)
        return 2
    except ValueError as error:  # `load_config` names the code, the field and the rule, never a value
        print(f"agent-chat-mcp: {error}", file=sys.stderr)
        return 2
    uvicorn.run(
        create_app(config),
        host=config.bind_host,
        port=config.port,
        log_config=None,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=10,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
