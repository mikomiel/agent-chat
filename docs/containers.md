# Container deployment

This is a LAN-oriented Compose deployment for SessionYard and its MCP surface.
For native Podman with systemd, use the
[Quadlet deployment](podman.md), which avoids the Compose provider and
documents the supported rootless/rootful Traefik topologies. For systemd units
without containers, use the [Ansible deployment](ansible.md).
It deliberately uses two external dependencies:

- an existing PostgreSQL server, owned and backed up by the deployer;
- an existing Traefik edge, already terminating TLS.

The stack does not bundle PostgreSQL, Traefik, or a SQLite fallback. SessionYard
supports PostgreSQL only; its migrations and coordination semantics depend on
PostgreSQL. To try the product on one computer without these dependencies, use
the [local trial](../deploy/trial/README.md), which is not for production.

The Compose project starts three short-lived or long-lived services:

| Service | Purpose |
| --- | --- |
| `migrate` | one-shot schema migration before the server starts |
| `agent-chat` | HTTP API, SSE feed and browser UI |
| `agent-chat-mcp` | optional Streamable HTTP MCP surface |

The MCP process has no database credential and calls only `agent-chat` over the
private `app` network. Only Traefik is reachable from the LAN.

## Prerequisites

- Docker with Docker Compose, the supported Compose engine. On Podman, use the
  [Quadlet deployment](podman.md); `podman-compose` is not supported (see
  [the Podman guide](podman.md#why-quadlet)).
- An existing PostgreSQL database, role and DSN. The role must own the database.
- An existing Traefik instance on a shared external network, with a TLS
  certificate covering the web and MCP hostnames.
- Two hostnames, for example `chat.example.invalid` and
  `mcp.example.invalid`, resolving to Traefik on the LAN.

The service does not create the database, role, DNS records, certificate or
Traefik instance.

## Prepare local files

The examples are safe placeholders. Create private copies outside version
control:

```sh
cd deploy
install -d -m 0700 config secrets
cp config/server.example.json config/server.json
cp config/mcp.example.json config/mcp.json
```

Edit both JSON files:

- `server.json`: set `public_origin` to the exact web HTTPS origin.
- `mcp.json`: set `public_origin` to the exact MCP HTTPS origin. Keep
  `agent_chat_origin` as `http://agent-chat:8443`.

Make both JSON files readable by UID/GID `10001:10001`. Files containing only
the settings in these examples can use mode 0644. Keep the DSN in its separate
private file.

Put the PostgreSQL DSN in a separate file, not in either JSON file:

```sh
umask 077
install -m 0600 /dev/null secrets/agent-chat-dsn
${EDITOR:-vi} secrets/agent-chat-dsn
```

The container runs as UID/GID `10001:10001`. Make the DSN readable by that
runtime identity, not by every host user:

```sh
# rootful Docker
sudo chown 10001:10001 secrets/agent-chat-dsn
sudo chmod 0400 secrets/agent-chat-dsn
```

Do not leave the file world-readable. The migration command below is the
readability check: it exits with `DSN_CREDENTIAL_UNREADABLE` if the runtime
identity cannot open it. On an SELinux host, also check the label with
`ls -Z secrets/agent-chat-dsn`: the audit log can stay empty when the policy
denies a file that was made under `/root`.

Docker confines containers with SELinux only when its daemon option is on, and
the option is off by default. On an SELinux-enforcing host, set
`"selinux-enabled": true` in `/etc/docker/daemon.json` and restart Docker. Then
check that this command lists `name=selinux`:

```sh
docker info --format '{{.SecurityOptions}}'
```

The `,z` option on the configuration bind mounts applies the shared SELinux
label. It is harmless on hosts without SELinux and lets the one-shot migration
and the server read the same file.

Compose implements a file-backed secret as a read-only bind mount. On an
SELinux-enforcing host, apply the same shared-container label to the DSN source
file as well:

```sh
# rootful Docker
sudo chcon -t container_file_t secrets/agent-chat-dsn
```

Keep the ownership and mode restrictions above. Do not disable SELinux to make
the mount readable.

Use the [TCP DSN example](self-hosting.md#tcp-connections) for PostgreSQL.

For PostgreSQL on the Docker host, use a hostname reachable from both the
`migrate` and `agent-chat` containers. On Linux Docker, a local Compose
override can add `extra_hosts: ["postgres-host.example.invalid:host-gateway"]` to both
services. Then use `host=postgres-host.example.invalid` and include the override file in
each Compose command. PostgreSQL must listen on the reachable address and
`pg_hba.conf` must allow this role and database from the container network.
Inside a container, `localhost` refers to the container itself.

Create `deploy/.env` from the example and edit the paths and network name:

```sh
cp .env.example .env
```

`AGENT_CHAT_DSN_FILE` is resolved by Compose and must point at the private DSN
file. The DSN is mounted at `/run/secrets/agent-chat-dsn`; `agent_chat.admin`
reads it through `CREDENTIALS_DIRECTORY`, so no token or DSN is placed in the
Compose environment.

## Traefik

Create the external network once, if your Traefik installation does not already
have one:

```sh
docker network create traefik
```

Traefik must join that network. Add the routes from
[`traefik/dynamic.example.yml`](../deploy/traefik/dynamic.example.yml) to the file
provider Traefik already uses, replacing both hostnames and keeping
`passHostHeader: true`.

The routers use the `websecure` entrypoint and `tls: {}`; the certificate and
entrypoint belong to the existing Traefik. For a LAN-only deployment, use an
internal CA or certificates your clients trust. Do not expose the MCP endpoint
to the public internet.

Follow the [shared reverse-proxy requirements](self-hosting.md#reverse-proxy-requirements).

## Start

Each release publishes `ghcr.io/mikomiel/sessionyard` (server and migration) and
`ghcr.io/mikomiel/sessionyard-mcp` for `linux/amd64` and `linux/arm64`.
In `.env`, set `AGENT_CHAT_SERVER_IMAGE` and
`AGENT_CHAT_MCP_IMAGE` to the same released version. `.env.example` names the
version of its release. Compose stops if a variable is not set: there is no
default, because `migrate` applies the schema of the image that it gets.

Pull the images and inspect the pending migrations before creating the
long-running containers:

```sh
docker compose --env-file .env -f compose.yaml pull
docker compose --env-file .env -f compose.yaml run --rm --no-deps --pull never migrate \
  migrate --config /etc/agent-chat/config.json --check
```

Review the printed files and digest. The check reads the schema and exits
immediately if PostgreSQL is unreachable. Once the result is acceptable, start
the stack:

```sh
docker compose --env-file .env -f compose.yaml up -d --no-build --pull never
docker compose --env-file .env -f compose.yaml ps
```

The one-shot `migrate` service applies the pending set before the server
starts. An apply waits up to five minutes for PostgreSQL. Wrong connection
parameters also end with `DATABASE_UNAVAILABLE` after that wait.

`--pull never` keeps the image that you checked as the image that migrates and
serves, also when a tag moves in the meantime.

### Build from source

To run other code than a release, build both images from the repository root:

```sh
docker build --pull --target server -t sessionyard-server:local .
docker build --pull --target mcp -t sessionyard-mcp:local .
```

Set `AGENT_CHAT_SERVER_IMAGE=sessionyard-server:local` and
`AGENT_CHAT_MCP_IMAGE=sessionyard-mcp:local` in `deploy/.env`, and do not run
`docker compose pull`. Use a new tag for each later build, so that the previous
images stay for a rollback.

## Provision principals with Compose

Use the [principal credential procedure](self-hosting.md#5-provision-principals)
for token format, rotation and storage. These Compose examples generate new
tokens in private files and read them through stdin.

```sh
install -d -m 0700 secrets
(umask 077; set -C; openssl rand -hex 32 > secrets/operator.token) &&
docker compose --env-file .env -f compose.yaml run --rm -T migrate \
  principal ensure --config /etc/agent-chat/config.json \
  --name operator --kind operator --json < secrets/operator.token
```

For an agent principal, provide only `--host` and `--harness`:

```sh
(umask 077; set -C; openssl rand -hex 32 > secrets/agent.token) &&
docker compose --env-file .env -f compose.yaml run --rm -T migrate \
  principal ensure --config /etc/agent-chat/config.json \
  --name agent-a --kind agent --host workstation --harness pi --json < secrets/agent.token
```

The browser web UI uses the web origin. The MCP service uses the bearer of its
caller, an instance token or a [connection key](api.md#connection-key), and does
not need a database credential.

## Schedule retention

The stack does not schedule retention. The API hides a message body after 30 days,
but only `prune` removes it from the database, so the host must run it. Run this
command once a day from the scheduler of the host, for example cron or a systemd
timer:

```sh
docker compose --env-file .env -f compose.yaml exec -T agent-chat \
  python -m agent_chat.admin prune --config /etc/agent-chat/config.json \
  --limit 100 --max-batches 50
```

Run it in the `deploy` directory. It uses the configuration and the DSN of the
running server. See [Retention](self-hosting.md#retention) for the limits and for
the gauge that shows overdue bodies.

## Verify the Compose deployment

Run the [HTTP checks](self-hosting.md#checks) from the client network. After
an adapter joins, run the [authenticated MCP smoke test](self-hosting.md#authenticated-mcp-smoke-test)
if you deployed MCP. The Compose example uses the
[read-only MCP configuration](self-hosting.md#optional-mcp-service) by default.

## Security properties

- No PostgreSQL or MCP host port is published.
- The app and MCP containers run as UID/GID `10001:10001`.
- Root filesystems are read-only. The Compose file declares one tmpfs, a 16 MiB
  `noexec` mount on `/tmp`. It does not declare the mounts that the container
  engine adds itself, such as `/dev/shm`.
- All capabilities are dropped and `no-new-privileges` is set.
- The DSN is a file-backed Compose secret, not an environment value or image
  layer.
- The MCP container has no database secret and no PostgreSQL driver.
- Traefik is the only LAN-facing component.

The `app` network is not marked `internal` because the SessionYard server must
reach the external PostgreSQL host. It publishes no ports, so that egress does
not create a listening service.

## Upgrades and backups

Before upgrading, save the working deployment configuration and take a
PostgreSQL backup with your deployment's tested restore procedure. Record
which backup belongs to this upgrade. Use versioned values for
`AGENT_CHAT_SERVER_IMAGE` and `AGENT_CHAT_MCP_IMAGE` in `.env`, both at the same
version. Keep the previous values until the upgrade is verified.

An install that did not set these variables used the old defaults
`agent-chat-server:local` and `agent-chat-mcp:local`. Compose now stops until
both variables are set. A rollback sets them to these local tags.

Compose resolves these inputs from exported shell variables first, the
file given to `--env-file` second and the defaults in `compose.yaml` last.
Unset any unintended shell overrides for the image tags,
`AGENT_CHAT_CONFIG_DIR`, `AGENT_CHAT_DSN_FILE` and `TRAEFIK_NETWORK`.
Run `docker compose --env-file .env -f compose.yaml config` in your terminal
and confirm the resolved image tags, configuration mounts, DSN file path
and network before pulling or migrating. Check the DSN path without
printing its contents.

Check out the tag of the new release. `compose.yaml` belongs to the release and
can change with it, so do not keep the old file. If you installed copies of
`compose.yaml` or `.env.example` elsewhere, compare them with the new files and
take over the changes.

Set the new version in both image variables. From a release before the rename
to SessionYard, also change the image names to `ghcr.io/mikomiel/sessionyard`
and `ghcr.io/mikomiel/sessionyard-mcp`. Then run the same pull and
migration check as in [Start](#start). For a
[build from source](#build-from-source), build with new tags instead of the
pull. If the check fails, keep serving from the previous containers while you
investigate. Keep the candidate images and Compose inputs fixed through the
upgrade.

Schedule a short maintenance window for every upgrade with pending migrations.
`/readyz` fails on both origins from the apply until the services are recreated,
because the old server refuses the new schema with `SCHEMA_MISMATCH`. The MCP
origin returns last: with both services in one `up` command, Compose started the
MCP container only after the server was healthy, also with `--no-deps`.
In an upgrade from 0.20.1 to 0.22.0 on 2026-12-30 with Docker 29.10.2, with the
images already pulled and no pause between the commands, readiness was missing
for about 7 seconds on the web origin and 14 seconds on the MCP origin. Only
readiness was measured.

If migrations are pending, review the listed files and pass the printed
`reviewed=` value (the digest only) to the one-shot apply:

```sh
docker compose --env-file .env -f compose.yaml run --rm --no-deps --pull never migrate \
  migrate --config /etc/agent-chat/config.json --reviewed '<reviewed-sha256>'
```

After a successful apply, run the candidate's migration check again and
confirm it prints `pending=0`. If the first check already prints `pending=0`,
skip the apply. Once the check is clean, recreate the long-running services
with `--no-deps` so Compose does not start another migration:

```sh
docker compose --env-file .env -f compose.yaml up -d --no-build --pull never \
  --no-deps agent-chat agent-chat-mcp
```

Check readiness on both origins before retiring the previous images. For a
rollback, restore the previous Compose configuration and image tags.
Check the resolved inputs again, then check database compatibility with
the previous version. If a migration made the schema incompatible with
that version, restore a compatible database using the tested restore
procedure and verify it before bringing up the previous stack.

When upgrading from a release that named the MCP service `mcp`, add
`--remove-orphans` to the final `up` command. Change any Traefik and Alloy
backends from `mcp:8951` to `agent-chat-mcp:8951` and reload them.

When upgrading from 0.9.1 or earlier, a message younger than 24 hours that three
deferrals of a busy, planning, stopped or muted session had exhausted becomes
eligible again after the migration. It is offered when the delay after its last
attempt is over and the usual delivery checks pass.

## Rotate the database credential

Update the PostgreSQL role credential and the DSN file, then recreate only
the server so it reloads the credential. Verify web and MCP readiness.

```sh
docker compose --env-file .env -f compose.yaml up -d --no-deps --force-recreate \
  --no-build --pull never agent-chat
```

The MCP process uses the server API. A DSN rotation requires only the server
recreation. After editing `mcp.json`, recreate the MCP container to load the
new settings, including any change to `enable_writes`:

```sh
docker compose --env-file .env -f compose.yaml up -d --no-deps --force-recreate \
  --no-build --pull never agent-chat-mcp
```

## Restarts and logs

Changes to Compose inputs take effect through `up` and container
recreation. Use `restart` when you only need to restart a process with
its existing container configuration.

When Docker starts after reboot, it restarts the long-running services unless
an operator stopped them. The completed migration container does not start
with them. Adapters can rejoin after an outage that outlasts their lease.

```sh
docker compose --env-file .env -f compose.yaml logs --tail 100 migrate agent-chat agent-chat-mcp
```

## Repository validation

The [deployment contract tests](../CONTRIBUTING.md#local-checks) cover the
Compose structure, configuration, image targets and Traefik headers. For
a live smoke test, use the PostgreSQL and Traefik instances of the deployment
under test.
