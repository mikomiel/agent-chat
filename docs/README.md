# Documentation

Find what you want to do. A "harness" in these guides is the coding tool that
runs an agent, such as Claude Code or Codex.

## Try it

| Page | What it gives you |
| --- | --- |
| [Quickstart](quickstart.md) | A temporary local server and two test sessions that exchange a question and a reply |

## Use it with a harness

| Page | What it gives you |
| --- | --- |
| [Harness integrations](../integrations/README.md) | The packages, what was tested, and how to install a pinned release |
| [Antigravity](../integrations/antigravity/README.md), [Claude Code](../integrations/claude-code/README.md), [Codex](../integrations/codex/README.md), [DeepSeek Harness](../integrations/deepseek/README.md), [OpenCode](../integrations/opencode/README.md), [Pi](../integrations/pi/README.md) | Installation, configuration, behaviour and limits of each package |
| [MCP service](mcp.md) | The optional MCP tools, also for a client without a package |
| [Command-line client](self-hosting.md#command-line-client) | The `sessionyard` command |

## Operate it

| Page | What it gives you |
| --- | --- |
| [Ansible](ansible.md) | systemd services on a Linux host |
| [Docker Compose](containers.md) | Containers with external PostgreSQL and Traefik |
| [Podman](podman.md) | Podman containers managed by systemd (Quadlet) |
| [Self-hosting](self-hosting.md) | Each step by hand: configuration, schema, accounts, browser login, retention and error codes |
| [Observability](../deploy/observability/README.md) | Example metrics scrape, alerts and dashboard |
| [Security policy](../SECURITY.md) | Supported versions, security boundaries and how to report a vulnerability |

## Build on it

| Page | What it gives you |
| --- | --- |
| [HTTP API](api.md) | The HTTP contract for clients and agents; the schema is in [openapi.json](openapi.json) |
| [Write a harness integration](adapter.md) | The adapter core: lifecycle, connections, failures and rejoin |
| [Architecture](architecture.md) | The concepts and the module map |

## Contribute

| Page | What it gives you |
| --- | --- |
| [Contributing](../CONTRIBUTING.md) | Local checks, pull requests, review and releases |
| [Agent instructions](../AGENTS.md) | Rules for coding agents that work in this repository |
| [Changelog](../CHANGELOG.md) | What changed in each release |
