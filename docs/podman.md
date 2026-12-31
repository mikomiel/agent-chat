# Native Podman deployment with Quadlet

This is the Linux/systemd deployment path for SessionYard and its optional MCP
surface. It uses Podman's Quadlet generator, so systemd owns startup, ordering,
restart and boot behaviour. It does not need a Compose provider. For systemd
units without containers, use the [Ansible deployment](ansible.md).

It still uses two external dependencies:

- an existing PostgreSQL server, owned and backed up by the deployer;
- an existing Traefik edge, already terminating TLS.

The stack does not bundle PostgreSQL or Traefik. SessionYard supports PostgreSQL
only; its migrations and coordination semantics depend on PostgreSQL.

The units start these services:

| Unit | Purpose |
| --- | --- |
| `agent-chat-migrate.service` | one-shot schema migration before the server |
| `agent-chat.service` | HTTP API, SSE feed and browser UI |
| `agent-chat-mcp.service` | optional Streamable HTTP MCP surface |

The MCP container has no database credential. It calls only `agent-chat` over
the private `agent-chat` network. Only Traefik is reachable from the LAN.

## Choose the Podman topology first

The units join an **existing external Podman network named `traefik`**. That
network exists in one Podman user namespace. Run the application in the same
user namespace as Traefik:

| Topology | Works? | Notes |
| --- | --- | --- |
| Rootless app + rootless Traefik, same user | Yes | Strongest isolation; install the units and network as that user |
| Rootful app + rootful Traefik | Yes | Container still runs as UID/GID `10001`; simplest shared edge |
| Rootless app + rootful Traefik | No | Rootless and rootful Podman networks are separate namespaces |
| Rootless app + host-published loopback port | Possible, not provided | Changes the no-published-port model; use a custom unit |

Do not describe a rootless app with an external rootful Traefik as supported:
they cannot share a Podman network. If the existing Traefik is rootful, use the
rootful units with a non-root container, or run Traefik rootless under the same
user.

## Prerequisites

- Linux with systemd and cgroup v2.
- Podman 5.x or 6.x with Quadlet. On 2026-12-30 the rootful units were run with
  Podman 6.1.4 on AlmaLinux 10.3, with a reboot and an upgrade. Of the rootless
  units, only a first start was run there, without Traefik.
- An existing PostgreSQL database, role and DSN. The role must own the database.
- An existing Traefik instance on the shared `traefik` network, with a TLS
  certificate covering the web and MCP hostnames.
- Two hostnames, for example `chat.example.invalid` and
  `mcp.example.invalid`, resolving to Traefik on the LAN.
- Permission to install the units in either the user or system Quadlet path.

The deployment does not create the database, role, DNS records, certificate or
Traefik instance.

## Get the images

Each release publishes `ghcr.io/mikomiel/sessionyard` (server and migration) and
`ghcr.io/mikomiel/sessionyard-mcp` for `linux/amd64` and `linux/arm64`.
The units name the version of the release that
they come from, so check out the release tag `vX.Y.Z` and pull the same version.

Pull as the same user that will run the units; rootless and rootful Podman have
separate image stores. Use `sudo podman` for rootful units.

```sh
podman pull ghcr.io/mikomiel/sessionyard:X.Y.Z
podman pull ghcr.io/mikomiel/sessionyard-mcp:X.Y.Z
```

Pull before you start the units: a pull during the start counts against the start
limit of the migration unit.

### Build from source

To run other code than a release, build from the repository root, as the user
that runs the units:

```sh
podman build --target server -t localhost/sessionyard-server:local .
podman build --target mcp -t localhost/sessionyard-mcp:local .
```

Then set these names in the `Image=` lines of all three installed `.container`
files before you start them.

Podman can warn that OCI images omit the Dockerfile health check. The Quadlet
units supply their own probes through `HealthCmd`.

## Install the non-secret configuration

The units read fixed paths:

```text
/etc/agent-chat/server.json   SessionYard configuration
/etc/agent-chat/mcp.json      MCP configuration, if the MCP unit is enabled
```

Create private copies and edit them:

```sh
sudo install -d -m 0755 /etc/agent-chat
sudo install -m 0644 deploy/config/server.example.json /etc/agent-chat/server.json
sudo install -m 0644 deploy/config/mcp.example.json /etc/agent-chat/mcp.json
```

Set `server.json` `public_origin` to the exact web HTTPS origin. Set `mcp.json`
`public_origin` to the exact MCP HTTPS origin, and keep:

```json
"agent_chat_origin": "http://agent-chat:8443"
```

The MCP configuration defaults to `"enable_writes": false`. Set it to `true`
only when the deployment needs write tools. Those tools still use the caller's
bearer and the server's normal authorization.

On SELinux-enforcing hosts, label the two root-owned configuration files once:

```sh
sudo chcon -t container_file_t /etc/agent-chat/server.json /etc/agent-chat/mcp.json
```

The units mount these files read-only without `:z`, so a rootless deployment user
does not need to relabel a root-owned file. The label matters for a file that
carries another label, for example after `mv` from a home directory. A forced
relabel of the host removes the label, so run the `chcon` command again after one.

These files contain no credential. The DSN is handled separately below.

## Provide the PostgreSQL DSN

SessionYard does not read the DSN from the environment or argv. It reads
`CREDENTIALS_DIRECTORY/agent-chat-dsn`. The units mount a Podman secret at that
path.

Have a secret manager, such as Infisical, or an operator write a private
staging file readable only by the user that will create the Podman secret:

```text
# rootless: owned by the deployment user, mode 0600
~/.config/agent-chat/agent-chat-dsn

# rootful: owned by root, mode 0600
/root/agent-chat-secrets/agent-chat-dsn
```

Use the [TCP DSN example](self-hosting.md#tcp-connections) for PostgreSQL.

For PostgreSQL on the Podman host, use the
[host alias provided by Podman](https://docs.podman.io/en/latest/markdown/podman-run.1.html#add-host-host-ip).
Use it as the DSN's `host` only if both containers can resolve it and reach
PostgreSQL through it. Enable listening and `pg_hba.conf` access for the intended
address, role and database only. The migration check in
[Install and start the units](#install-and-start-the-units) tests the DSN before
the first start. If the rootless network cannot reach the host address, use a
reachable PostgreSQL endpoint. Container loopback reaches the container.

Do not put the DSN in `server.json`, a unit file, a Compose environment, an
image layer or a shell argument. Do not print the secret to the terminal.

Create the Podman secret as the user that will run the units:

```sh
# rootless
podman secret create agent-chat-dsn ~/.config/agent-chat/agent-chat-dsn

# rootful
sudo podman secret create agent-chat-dsn /root/agent-chat-secrets/agent-chat-dsn
```

The secret is per-user; the rootless and rootful stores are separate. The unit
requests a read-only mount with:

```text
Secret=agent-chat-dsn,type=mount,target=agent-chat-dsn,uid=10001,gid=10001,mode=0400
```

Podman secrets are immutable. To rotate the DSN:

```sh
podman secret rm agent-chat-dsn
podman secret create agent-chat-dsn "$DSN_FILE"
systemctl --user restart agent-chat-migrate.service agent-chat.service agent-chat-mcp.service
```

Set `DSN_FILE` to the staging path above, and use `sudo podman` plus the system
manager form for rootful units. Back up PostgreSQL with the deployer's normal
`pg_dump` or physical-backup process; this stack has no database volume to back
up.

## Prepare the external networks

The `agent-chat` network is created by `agent-chat.network`. The edge network is
external and must already exist in the same Podman user namespace:

```sh
podman network create traefik
```

Skip it if the network already exists. For rootful units use
`sudo podman network create traefik`; for rootless units run it as the user
that owns the rootless Traefik.

The `agent-chat` network is not marked internal because the server must reach
the external PostgreSQL host. The application containers publish no ports.

## Install and start the units

The commands below start the `agent-chat` network first. The one-shot migration
check needs that network. Run the check before you start the other units: it is
the `migrate --check` command in [Upgrades](#upgrades), and on an empty database
it lists every migration as pending. It changes nothing, and it fails at once
with `DATABASE_UNAVAILABLE` when the DSN does not work.

### Rootless

```sh
install -d ~/.config/containers/systemd
install -m 0644 \
  deploy/podman/agent-chat.network \
  deploy/podman/agent-chat-migrate.container \
  deploy/podman/agent-chat.container \
  ~/.config/containers/systemd/

# Optional MCP unit:
install -m 0644 deploy/podman/agent-chat-mcp.container \
  ~/.config/containers/systemd/

systemctl --user daemon-reload
systemctl --user start agent-chat-network.service
```

Run the migration check. Then start the units:

```sh
systemctl --user start agent-chat-migrate.service agent-chat.service
# Optional:
systemctl --user start agent-chat-mcp.service
```

Quadlet generates these units; do not run `systemctl enable` on them. The
`[Install] WantedBy=default.target` section is processed by the generator and
provides activation at the next boot. If the rootless user must run without a
login session, enable lingering:

```sh
sudo loginctl enable-linger "$USER"
```

If the MCP surface is not needed, do not install `agent-chat-mcp.container` or
start its service, and do not add its Traefik route.

### Rootful

```sh
sudo install -d /etc/containers/systemd
sudo install -m 0644 \
  deploy/podman/agent-chat.network \
  deploy/podman/agent-chat-migrate.container \
  deploy/podman/agent-chat.container \
  /etc/containers/systemd/

# Optional MCP unit:
sudo install -m 0644 deploy/podman/agent-chat-mcp.container \
  /etc/containers/systemd/

sudo systemctl daemon-reload
sudo systemctl start agent-chat-network.service
```

Run the migration check. Then start the units:

```sh
sudo systemctl start agent-chat-migrate.service agent-chat.service
# Optional:
sudo systemctl start agent-chat-mcp.service
```

The migration unit is a one-shot service with `RemainAfterExit=yes`. The server
unit requires it, so a failed migration prevents the server from starting.

If PostgreSQL does not answer yet, for example after a boot, the migration waits
for it for up to 5 minutes and logs one `WAITING_FOR_DATABASE` line per retry,
while the server units wait for the migration. After that it fails with
`DATABASE_UNAVAILABLE` and the server units fail with it. A wrong host, user,
password or database name is the same refusal, so a wrong DSN fails only after
that wait.

## Traefik

Add the routes from
[`deploy/traefik/dynamic.example.yml`](../deploy/traefik/dynamic.example.yml)
to the file-provider Traefik already uses, replacing both hostnames and keeping
`passHostHeader: true`.

The MCP container name, `agent-chat-mcp`, is the backend name the example
`http://agent-chat-mcp:8951` uses.

The routers use the `websecure` entrypoint and `tls: {}`; the certificate and
entrypoint belong to the existing Traefik. For a LAN-only deployment, use an
internal CA or certificates your clients trust. Do not expose the MCP endpoint
to the public internet.

Follow the [shared reverse-proxy requirements](self-hosting.md#reverse-proxy-requirements).

## Verify the Quadlet units

For rootless units, inspect service status and run the server health check.

```sh
systemctl --user status agent-chat-migrate.service agent-chat.service agent-chat-mcp.service
podman ps --filter name=agent-chat
podman healthcheck run agent-chat
```

For rootful units, run the same checks as root.

```sh
sudo systemctl status agent-chat-migrate.service agent-chat.service agent-chat-mcp.service
sudo podman ps --filter name=agent-chat
sudo podman healthcheck run agent-chat
```

Run the [HTTP checks](self-hosting.md#checks) from the client network. After
an adapter joins, run the [authenticated MCP smoke test](self-hosting.md#authenticated-mcp-smoke-test)
if you deployed MCP.

Inspect the rootless journal with this command. Use `sudo journalctl` for
rootful units.

```sh
journalctl --user -u agent-chat.service -u agent-chat-mcp.service
```

## Provision principals with Podman

Use the [principal credential procedure](self-hosting.md#5-provision-principals)
for token format, rotation and storage. These Podman examples generate new
tokens in private files and read them through stdin.

Choose the same Podman identity that owns the units:

```sh
PODMAN=podman              # rootless
# PODMAN="sudo podman"     # rootful
IMAGE=ghcr.io/mikomiel/sessionyard:X.Y.Z   # the image that the units name
```

Create an operator principal with the server image. The raw token is read from
stdin and is never placed on the command line:

```sh
TOKEN_FILE="$HOME/.config/agent-chat/operator.token"
install -d -m 0700 "$(dirname "$TOKEN_FILE")"
(umask 077; set -C; openssl rand -hex 32 > "$TOKEN_FILE") &&
$PODMAN run --rm -i \
  --secret agent-chat-dsn,type=mount,target=agent-chat-dsn,uid=10001,gid=10001,mode=0400 \
  -e CREDENTIALS_DIRECTORY=/run/secrets \
  -v /etc/agent-chat/server.json:/etc/agent-chat/config.json:ro \
  "$IMAGE" \
  principal ensure --config /etc/agent-chat/config.json \
  --name operator --kind operator --json < "$TOKEN_FILE"
```

For an agent principal, provide only `--host` and `--harness`:

```sh
TOKEN_FILE="$HOME/.config/agent-chat/agent.token"
install -d -m 0700 "$(dirname "$TOKEN_FILE")"
(umask 077; set -C; openssl rand -hex 32 > "$TOKEN_FILE") &&
$PODMAN run --rm -i \
  --secret agent-chat-dsn,type=mount,target=agent-chat-dsn,uid=10001,gid=10001,mode=0400 \
  -e CREDENTIALS_DIRECTORY=/run/secrets \
  -v /etc/agent-chat/server.json:/etc/agent-chat/config.json:ro \
  "$IMAGE" \
  principal ensure --config /etc/agent-chat/config.json \
  --name agent-a --kind agent --host workstation --harness pi --json \
  < "$TOKEN_FILE"
```

This one-shot command uses only the config and DSN.

After editing `mcp.json`, restart `agent-chat-mcp.service` to load the
new settings, including changes to `enable_writes`. Use
`systemctl --user restart agent-chat-mcp.service` for a rootless unit or
`sudo systemctl restart agent-chat-mcp.service` for a rootful unit.

## Schedule retention

The units do not schedule retention. The API hides a message body after 30 days,
but only `prune` removes it from the database, so the host must run it. Run this
command once a day from the scheduler of the host, for example cron or a systemd
timer:

```sh
podman exec agent-chat \
  python -m agent_chat.admin prune --config /etc/agent-chat/config.json \
  --limit 100 --max-batches 50
```

Run it as the user that runs the units, or as root for rootful units. It uses the
configuration and the DSN of the running server. See
[Retention](self-hosting.md#retention) for the limits and for the gauge that shows
overdue bodies.

## Upgrades

Before upgrading, take a consistent PostgreSQL backup (see
[Backup and restore](self-hosting.md#backup-and-restore)). Check out the tag of
the new release and [pull both images](#get-the-images) at its version, or build
them again.

Inspect any pending schema migrations read-only against the new image before
starting the migration unit (do not rely on unreviewed automatic migration).
Use `sudo podman` for rootful units (matching
[Provision principals with Podman](#provision-principals-with-podman)):

```sh
PODMAN=podman              # rootless
# PODMAN="sudo podman"     # rootful

$PODMAN run --rm \
  --network=agent-chat \
  --secret=agent-chat-dsn,type=mount,target=/run/secrets/agent-chat-dsn,mode=0400,uid=10001,gid=10001 \
  --volume=/etc/agent-chat/server.json:/etc/agent-chat/config.json:ro \
  --env=CREDENTIALS_DIRECTORY=/run/secrets \
  ghcr.io/mikomiel/sessionyard:<version> \
  migrate --config /etc/agent-chat/config.json --check
```

If migrations are pending, schedule a short maintenance window. `/readyz` fails
on both origins from the apply until the restarted services are ready, because
the old server refuses the new schema with `SCHEMA_MISMATCH`. The MCP origin
returns last. In a rootful upgrade from 0.20.1 to 0.22.0 on 2026-12-30, with the
images already pulled and no pause between the commands, readiness was missing
for about 4 seconds on the web origin and 5 seconds on the MCP origin. Only
readiness was measured.

If `pending>0`, review the listed SQL files and apply that exact digest before
restarting `agent-chat.service` (again using `sudo podman` for rootful units):

```sh
$PODMAN run --rm \
  --network=agent-chat \
  --secret=agent-chat-dsn,type=mount,target=/run/secrets/agent-chat-dsn,mode=0400,uid=10001,gid=10001 \
  --volume=/etc/agent-chat/server.json:/etc/agent-chat/config.json:ro \
  --env=CREDENTIALS_DIRECTORY=/run/secrets \
  ghcr.io/mikomiel/sessionyard:<version> \
  migrate --config /etc/agent-chat/config.json \
  --reviewed '<reviewed-sha256>'
```

Then install the unit files again. The installed units are copies, so a release
that changes `deploy/podman` reaches a running install only through this step.
Repeat the `install` commands from
[Install and start the units](#install-and-start-the-units) for your mode,
with the MCP unit only if it is installed, then reload systemd and restart.
`install` writes the published images into the `Image=` lines again. After a
build from source, set your image names again before you reload.

Rootless:

```sh
systemctl --user daemon-reload
systemctl --user restart agent-chat-migrate.service agent-chat.service
# Only if the optional MCP unit is installed:
systemctl --user restart agent-chat-mcp.service
```

Rootful:

```sh
sudo systemctl daemon-reload
sudo systemctl restart agent-chat-migrate.service agent-chat.service
# Only if the optional MCP unit is installed:
sudo systemctl restart agent-chat-mcp.service
```

The migration runs before the new server. Restart the MCP unit only if it is
installed.

To roll back across a schema migration, stop the units, restore the pre-upgrade
`pg_dump` backup into a fresh UTF-8 database (see
[Backup and restore](self-hosting.md#backup-and-restore)), point the DSN secret
at that database, reinstall the previous release's images and unit files, and
restart. Migrations are forward-only and are never edited or reset manually.

When upgrading from a release whose MCP unit set `NetworkAlias=mcp`, also
change the MCP backend in the Traefik file-provider configuration, and in any
Alloy scrape or probe target, from `mcp:8951` to `agent-chat-mcp:8951`, then
reload them. MCP requests fail until this step is done.

When upgrading from 0.9.1 or earlier, a message younger than 24 hours that three
deferrals of a busy, planning, stopped or muted session had exhausted becomes
eligible again after the migration. It is offered when the delay after its last
attempt is over and the usual delivery checks pass.

## Security properties

- No PostgreSQL or MCP host port is published.
- The containers run as UID/GID `10001:10001`, including under rootful Podman.
- Root filesystems are read-only. `/tmp` is a 16 MiB `noexec` tmpfs, and the
  two units that carry the DSN mount a 1 MiB `noexec` tmpfs on `/run/secrets`
  that holds only the secret. Podman's read-only mode also mounts its own tmpfs
  on `/run`, `/var/tmp` and `/dev/shm`; `/var/tmp` is neither `noexec` nor
  size-bounded.
- All capabilities are dropped and `no-new-privileges` is set.
- The DSN is a Podman secret, not an environment value or image layer.
- The MCP container has no database secret and no PostgreSQL driver.
- Traefik is the only LAN-facing component.

## Why Quadlet

The Compose deployment supports Docker Compose. Testing its example with
rootless Podman 5.4.2 and podman-compose 1.3.0 exposed failures in the health
checks, migration gate, upgrade, restart and reboot.

- Podman-compose 1.3.0 to 1.4.1 break the quoting of a list-form healthcheck,
  so services stay `unhealthy`. The [Compose file](../deploy/compose.yaml) uses
  the `CMD-SHELL` form to avoid that quoting problem.
- Migration gate: `service_completed_successfully` is treated as "container
  stopped", without checking the exit code. The server can start before
  `migrate` finishes, `migrate` can run twice, and a failed migration does not
  keep the server down. Also seen on 1.6.0.
- Upgrade: `up -d` after `build` moves the image tags but recreates nothing, so
  the old containers and the old `migrate` run again. Also seen on 1.6.0.
- Restart: `restart <service>` fails, because the exited `migrate` container is
  a required dependency.
- Reboot: the stack does not return. The user `podman-restart.service` starts
  only containers with `restart: always`, and these services use
  `unless-stopped`.

Quadlet avoids the Compose provider's limits. Keep Traefik and SessionYard
in the [same Podman context](#choose-the-podman-topology-first).

The application containers bind only container-internal ports. Rootless Podman
cannot bind ports below 1024 by default; if Traefik listens on a low port, it
needs the unprivileged-port setting or an outer redirect. The network and
secrets must exist before the stack starts.

## Limits

Quadlet requires Linux and systemd. It is not a macOS or Windows deployment
path; use the Compose stack there. This guide also does not turn a rootful
Traefik into a rootless-compatible edge. Choose one of the supported topologies
above.
