# Native deployment with Ansible

This page installs SessionYard as systemd services on one Linux host. It is the
supported native path. The example playbook in `deploy/ansible/` creates the
service users, installs a tagged release from PyPI into a versioned virtual environment,
checks and applies reviewed migrations, writes the configuration and the units,
and waits for `/readyz`. PostgreSQL, TLS termination, secret storage, network
policy and backups stay with the deployer.

The container paths are [Compose](containers.md) and
[Podman Quadlet](podman.md). [self-hosting.md](self-hosting.md) is the manual
first run; it explains each step that this playbook automates.

## What the playbook installs

| Item | Where |
| --- | --- |
| Service user and group | `agent-chat`, no login shell; also `agent-chat-mcp` when MCP is enabled |
| Release | `/usr/local/lib/agent-chat/venvs/<tag>-<extras>` (or `-req-<digest>` appended when `agent_chat_requirements_file` is set), selected by the `current` link in `/usr/local/lib/agent-chat`; `<extras>` is `server`, or `server-mcp` when MCP is enabled |
| Configuration | `/etc/agent-chat/server.json` (owner root, group `agent-chat`) and, when MCP is enabled, `/etc/agent-chat/mcp.json` (owner root, group `agent-chat-mcp`); both mode 0640 |
| Server | `agent-chat.service` |
| Retention | `agent-chat-prune.service`, started daily by `agent-chat-prune.timer` |
| MCP, optional | `agent-chat-mcp.service` |

The server and the prune unit run as `agent-chat`, and the MCP unit runs as
`agent-chat-mcp`. All units have an empty capability set, a read-only file
system, a private `/tmp` and `/dev`, and a system-call filter.
`systemd-analyze security agent-chat.service` reports the exposure. The server
and the prune unit receive the DSN through `LoadCredential=`. The MCP unit has
no credential and its own user, because a process that runs as the server's
user could read the DSN through `/proc/<server pid>/root`. The server's
processes are invisible to a different user. The unit also hides
`/run/credentials` as a second layer.

## Prerequisites

On the control host:

- ansible-core. The playbook uses only `ansible.builtin` modules and was run
  with 2.18.
- A checkout of this repository that contains `deploy/ansible/`. Use the tag of
  the release you install, so that the units and the product match. Two cases
  need a newer playbook than the release: a rollback uses the playbook of the
  release that you leave, and a lockfile needs the playbook of 0.21.0 or newer.
  Releases that predate the playbook are not covered: an older MCP service, for example,
  has no `/readyz`, so the readiness check fails.

On the target host:

- Linux with systemd 247 or newer, which is the first release with
  `LoadCredential=`.
- `/usr/bin/python3` 3.11 or newer with the `venv` module (Debian and Ubuntu:
  `python3-venv`). The install needs no `git`.
- Outbound HTTPS to the Python package index (`pypi.org` and
  `files.pythonhosted.org`) during the install.
- Root access through `become`.
- A PostgreSQL **16+** server that the host can reach, with an empty UTF-8
  database and the role that owns it. The playbook creates neither; see section
  1 of [self-hosting.md](self-hosting.md). Note the peer-auth role-name note
  below (`agent-chat` vs `agent_chat`).

## Provide the DSN

The playbook never creates, reads or prints the DSN. Create the file before the
first run, with your secret manager or a private editor:

```sh
install -d -m 0700 /etc/agent-chat/credentials
install -m 0600 /dev/null /etc/agent-chat/credentials/agent-chat-dsn
${EDITOR:-vi} /etc/agent-chat/credentials/agent-chat-dsn
```

The file holds exactly one libpq DSN line, for example
`host=db.example.invalid dbname=agent_chat user=agent_chat sslmode=require`,
plus whatever authentication your server needs. A database on another host
needs TLS: libpq's default, `prefer`, falls back to plain text and never checks
the server. `require` encrypts but does not check the server. To check it, use
`sslmode=verify-full` and `sslrootcert=/etc/agent-chat/db-ca.crt` (owner root,
group `agent-chat`, mode 0640). Always name the CA file: the service user has
no home directory, so libpq finds no `~/.postgresql/root.crt`, and the 0700
credentials directory is closed to that user. The playbook checks the metadata
of the file and never its content: the file must be a regular file owned by
`root:root` with mode 0600, and the play stops when it is not. systemd reads the
file as root and hands each unit a private copy through
`LoadCredential=agent-chat-dsn:<path>`. The DSN never appears in an argument, an
environment variable, a configuration file, a template or a log.

Keep the file outside the paths that the play writes: the install tree
`/usr/local/lib/agent-chat`, `/etc/agent-chat/server.json`,
`/etc/agent-chat/mcp.json` and `/etc/systemd`. The play writes to these paths
and would replace the credential. It refuses such a path, and a link that leads
into one, before it changes anything. The path has no segment `.` or `..`. The
play compares path names and does not resolve its own directories: if one of
them is a symlink on your host, keep the file out of its target too. The default
path is fine.

Keep every directory on the way to the file out of reach of other users. systemd
opens the path as root every time it starts a unit, so anyone who can write to
one of those directories could replace the file, or a link on the way, after the
check, and the service would receive whatever the path then names. The play
checks every directory on the path from `/` down, both as you wrote it and after
it resolves links: each must be a real directory owned by root that neither its
group nor others can write to. A sticky bit does not make a writable directory
acceptable, and a link in place of a directory is refused, so write the real
path. The default path passes on a normal host after the commands above. The play
stops before it changes anything, with a message that names
`agent_chat_dsn_file` and the directory, and it never changes these directories.
A final link must point directly at the canonical file. A chain of links fails this check.

The server, the prune run and the admin commands connect to PostgreSQL as the
OS user `agent-chat`. Its home directory is `/nonexistent` and the units set no
`PG*` variable, so `~/.pgpass` and `PGPASSWORD` are not available. Put every
connection setting in the DSN line, including `password=` when the server needs
one. If the server uses `peer` authentication for local sockets, a DSN with
`host=/run/postgresql` is accepted only when the role name equals the OS user
name, so the role `agent_chat` from section 1 of
[self-hosting.md](self-hosting.md) is refused. Name the role `agent-chat`, add a
`pg_ident.conf` map, or connect over TCP with a password. A refused login, an
empty file and a credential that systemd could not deliver show only as a code
in the task "List the pending migrations": `DATABASE_UNAVAILABLE` for the first,
`DSN_CREDENTIAL_UNREADABLE` for the other two. systemd can fail to deliver the
credential, for example inside a container whose root mount is private:
`LoadCredential=` then yields an empty directory. The product prints no cause
for the first; the PostgreSQL server log names it. See
[Logs and refusals](self-hosting.md#logs-and-refusals).

## Variables

Set them in the inventory. A copy of `deploy/ansible/inventory.example.yml`
lists all of them.

| Variable | Default | Meaning |
| --- | --- | --- |
| `agent_chat_version` | none, required | Release tag `vX.Y.Z`, with X.Y.Z at least 0.7.0: it is installed from PyPI as `sessionyard`, and earlier releases are not published there. Any other form is refused. The playbook never picks a version. |
| `agent_chat_public_origin` | none, required | Canonical HTTPS origin that browsers use, with no path and no default port: `:443` is refused. The host name uses lowercase letters, digits, dots and hyphens; an optional port is at most 65535. |
| `agent_chat_bind_host` | `127.0.0.1` | Listener address of both services: `127.0.0.1` or `0.0.0.0`. |
| `agent_chat_port` | `8443` | Server port, 1024-65535. |
| `agent_chat_delivery_enabled` | `false` | Enables the HTTP delivery-reservation routes. |
| `agent_chat_max_live_instances_per_principal` | none | Live sessions that one agent principal can have, 1-256: [`max_live_instances_per_principal`](self-hosting.md#2-write-the-configuration) in the server configuration. Unset keeps the server default. A value needs release 0.11.0 or newer: the play refuses it for an older `agent_chat_version` before it changes the host. An older playbook ignores this variable without a message. |
| `agent_chat_pool_max_size` | none | PostgreSQL connection pool size, 4-64. Unset keeps the server default. A value needs release 0.18.0 or newer: the play refuses it for an older `agent_chat_version` before it changes the host. Rolling back to a release older than 0.18.0 requires unsetting this variable first. |
| `agent_chat_requirements_file` | none | Absolute path to a root-owned hash-pinned requirements lockfile (not writable by group or others) outside the paths that the play writes. When set, the play hashes it into the virtual-environment path (`-req-<digest>`), installs with `pip install --require-hashes --only-binary=:all: -r`, and verifies that the installed `sessionyard` version matches `agent_chat_version`. |
| `agent_chat_dsn_file` | `/etc/agent-chat/credentials/agent-chat-dsn` | The DSN file that you provide. An absolute path of letters, digits, `.`, `_`, `/` and `-` only, with no segment `.` or `..`. It must sit outside the paths that the play writes: `/usr/local/lib/agent-chat`, `/etc/agent-chat/server.json`, `/etc/agent-chat/mcp.json` and `/etc/systemd`. The play resolves links and applies the same rule to the real path, so a link into one of them is refused too. |
| `agent_chat_prune_limit` | `100` | Rows per retention batch, 1-1000. |
| `agent_chat_prune_max_batches` | `50` | Batches per retention run, at least 1. |
| `agent_chat_mcp_enabled` | `false` | Installs and starts the MCP service. `false` stops and disables an installed one. Either change installs another virtual environment and activates it like an upgrade, so the server restarts too. |
| `agent_chat_mcp_public_origin` | none, required with MCP | HTTPS origin of the MCP hostname on your reverse proxy, in the same form as `agent_chat_public_origin`. A request with a browser `Origin` header must carry exactly this origin. |
| `agent_chat_mcp_port` | `8951` | MCP port, 1024-65535. Must differ from `agent_chat_port` when MCP is enabled. |
| `agent_chat_mcp_enable_writes` | `false` | Adds the coordination write tools to MCP. |
| `agent_chat_mcp_require_session` | `false` | Refuses an MCP call that has a connection key and names no session. It is a condition for [one key for several processes](self-hosting.md#one-key-for-several-processes). `true` needs release 0.13.0 or newer: the play refuses it for an older `agent_chat_version` before it changes the host. The playbook must come from release 0.14.0 or newer, also when it installs 0.13.0: an older playbook ignores this variable without a message. |
| `agent_chat_migrate_reviewed` | none | The digest of the migration set you reviewed; see below. |

The MCP service reaches the server on `http://127.0.0.1:<agent_chat_port>`.
Flags must be real booleans. In the inventory write `true` or `false`; with
`-e` pass JSON, for example `-e '{"agent_chat_mcp_enabled": true}'`, because
`-e name=true` passes a string and the playbook refuses it. Numbers and
strings can use the plain `-e name=value` form.

### Create the requirements lockfile

`agent_chat_requirements_file` needs a lockfile with hashes for one release. Use
a playbook of 0.21.0 or newer, also to install an older release: an older
playbook ignores the variable without a message and installs without hashes.
Create the file with [uv](https://docs.astral.sh/uv/) on a machine with the operating
system and the processor architecture of the target:

```sh
echo 'sessionyard[server]==X.Y.Z' |
  uv pip compile --generate-hashes --only-binary :all: --python-version 3.12 \
    - -o requirements-X.Y.Z.lock
```

- Use the extras that match `agent_chat_mcp_enabled`: `[server]` for `false`,
  `[server,mcp]` for `true`. The play stops before the review gate when the
  packages of an extra are missing. A playbook of 0.22.0 or older does not check
  this: it activates the release, and the MCP service does not start.
- Set `--python-version` to the version of `/usr/bin/python3` on the target.

Install the file on the target as root, and name it in
`agent_chat_requirements_file`:

```sh
install -d -m 0755 /etc/agent-chat
install -o root -g root -m 0644 requirements-X.Y.Z.lock /etc/agent-chat/
```

Create a new file for each release, and keep the old one for a rollback.

## Run

```sh
git checkout vX.Y.Z   # the release that you install
cp deploy/ansible/inventory.example.yml inventory.yml
${EDITOR:-vi} inventory.yml
ansible-playbook -i inventory.yml deploy/ansible/playbook.yml
```

The play targets the group `agent_chat`. An ad hoc list such as `-i host,` has
no group and matches nothing, so Ansible exits without doing anything. Check
mode is not supported and the playbook refuses it.

The migration review comes before every change to the live host. The tasks run
in this order:

1. Check the variables, the Python version and the DSN file, and resolve the
   links on the DSN path.
2. Create the service user and any install directory that is missing, and
   install the release into its own virtual environment. An install directory
   that exists keeps its owner and mode, but the `agent-chat` user must be able
   to enter it: mode 0755, or mode 0750 with group `agent-chat`. The play
   refuses one that the user cannot enter, before it creates a directory or
   installs the release, with the message
   `<directory> must stay traversable by the agent-chat user`. The check judges
   the plain mode bits for the owner, the primary group `agent-chat` and others.
   It does not model ACLs, supplementary groups or symlinked roots, so such a
   layout is unsupported. Only root may write to the install root, to `venvs`
   and to an existing release environment: each is a real directory owned by
   root that neither its group nor others can write to, for example `root:root`
   with mode 0755 or `root:agent-chat` with mode 0750. The play refuses one that
   is not, before it creates a directory or installs the release, with the
   message
   `<directory> must be a real directory owned by root that neither its group nor others can write to`.
   It does not trust or repair a release environment that it refuses: remove it
   by hand and rerun. The old release keeps serving.
3. Render the new configuration into that environment and check it with the
   release's own loader.
4. Run `migrate --check` from the new release against that configuration, and
   stop unless the reviewed digest matches.
5. Only then change the live host: record the activation marker, apply the
   reviewed migrations, set the install directories to `root:root` with mode
   0755, write the configuration and the units, stop the MCP service if MCP is
   turned off, switch `current`, restart what changed, enable and start the
   services, wait for `/readyz`, and remove the marker.

A second run with the same variables reports `changed=0`.

## Review the migrations

The service never runs DDL at startup, and neither does the playbook without
your review. It runs `migrate --check` from the new release, against the
configuration that it has rendered but not yet installed, before it changes
anything live. When migrations are pending the play stops, lists the files and
shows the digest:

```text
fatal: [chat-host.example.invalid]: FAILED! => {... "msg": "11 migration(s) are pending and have not been reviewed. Read the files listed above in the release you are installing, then rerun with -e agent_chat_migrate_reviewed=<digest>"}
```

Read the `agent_chat/*.sql` files of the tag you checked out, then rerun with
the digest:

```sh
ansible-playbook -i inventory.yml deploy/ansible/playbook.yml \
  -e agent_chat_migrate_reviewed=<digest>
```

A refusal changes nothing that runs: the live configuration, the units, the
`current` link, the schema and the running services stay as they were. The play
has only installed the new release next to the old one and rendered the new
configuration inside it, and it has created the service user and any install
directory that was missing. A rerun starts from there.

The playbook applies the set with `migrate --reviewed`. A digest that does not
match the pending set stops the play before anything runs. The product checks
the same digest again under its migration lock: if the pending set changes
between the check and the apply, it refuses with `REVIEW_MISMATCH` and runs
nothing. Only the apply counts as a change. When the schema is current the
digest is ignored, so a stale value in the inventory cannot apply a different
set later: the next release with pending migrations stops again and prints its
own digest.

## Provision the first principal

The admin commands need the DSN. Run `systemd-run` as root: it starts the
command as the service user with the credential, and `--pipe` passes your stdin
through, so the token comes from a private file. This is the operator example of
section 5 of [self-hosting.md](self-hosting.md) under systemd:

```sh
cat operator.token | systemd-run --wait --pipe --collect --quiet \
  -p User=agent-chat \
  -p LoadCredential=agent-chat-dsn:/etc/agent-chat/credentials/agent-chat-dsn \
  /usr/local/lib/agent-chat/current/bin/python -I -m agent_chat.admin \
  principal ensure --config /etc/agent-chat/server.json \
  --kind operator --name operator --json
```

Keep the pipe from `cat`. With `< operator.token`, `systemd-run` passes the open
file to PID 1. On an SELinux host, PID 1 cannot read a file with the label
`admin_home_t`, which files in `/root` have, and the command fails. The same
applies when you redirect the output to a file in `/root`.

The token is 64 lowercase hexadecimal characters in a mode-0600 file, as in the
walkthrough. Agents, viewers and producers use the same pattern with their own
arguments.

## Reverse proxy

SessionYard does not terminate TLS. [deploy/traefik/dynamic.example.yml](../deploy/traefik/dynamic.example.yml)
shows the routes and the header handling. For this path change the two `url`
values from the container names to an address of this host that Traefik can
reach:

- Traefik running directly on this host, or in a container with host networking:
  `http://127.0.0.1:8443` and `http://127.0.0.1:8951`, with the default
  `agent_chat_bind_host`.
- Traefik on another host, or in a container with its own network on this host:
  `http://<host address>:8443` and `http://<host address>:8951`, with
  `agent_chat_bind_host: 0.0.0.0`. `<host address>` is the address at which the
  proxy reaches this host; inside such a container `127.0.0.1` is the container
  itself. The services have no access list of their own, so let a host firewall
  admit the proxy only.

The MCP service does not check the `Host` header. It checks the bearer, which is
a connection key or an instance token, and the `Origin` header of a request that
has one. Keep `/metrics` off the public routers as the example does; both
services answer it without authentication, so scrape it from the private network
only.

## Upgrade and roll back

Check out the new tag, set `agent_chat_version`, and run the playbook. If it
stops at the review gate on a database that already holds data, back up
PostgreSQL with your normal `pg_dump` or physical-backup process before you
rerun with the digest. The apply cannot be reverted, and the rollback below
needs that backup.

The new release installs next to the old one, in its own virtual environment
`venvs/<tag>-<extras>` (or `venvs/<tag>-<extras>-req-<digest>` when
`agent_chat_requirements_file` is set). Locked-mode upgrades and rollbacks must
pair `agent_chat_version` with a matching requirements file; the play checks
that the installed `sessionyard` version matches `agent_chat_version` before
stamping and before activation. The play installs the packages of an environment once
and never runs `pip` in it again. The configuration is rendered inside the new
environment, and `migrate --check` runs from there while the old release still
serves. Nothing live changes until the review gate passes: a refusal leaves
`current`, the schema, the live configuration, the units, the owner and mode of
an existing install directory and the running services alone.

`migrate --check` runs as the `agent-chat` user, so an existing install
directory must stay traversable by that user: mode 0755, or mode 0750 with group
`agent-chat`. The play refuses a directory that is not, before the gate, with
the message `<directory> must stay traversable by the agent-chat user`. It does
not change the mode for you: change it by hand and rerun.

The check judges the plain mode bits for the owner, the primary group
`agent-chat` and others. It does not model ACLs, supplementary groups or
symlinked roots, and in those cases it can be wrong in either direction. For
example, with `agent-chat` in the supplementary group `deployment`, a directory
`root:deployment` with mode 0705 passes the check and the kernel still denies the
user. Such a layout is unsupported.

The play also runs code from the new release environment as root before the
gate: it validates each staged configuration file with that environment's own
Python. So the install root, the `venvs` directory and an existing release
environment must each be a real directory owned by root that neither its group
nor others can write to, for example `root:root` with mode 0755 or
`root:agent-chat` with mode 0750. Otherwise the `agent-chat` user, or anyone
else who can write there, could plant an environment with a forged install stamp
and a `bin/python` of its own, and root would run it. The play refuses such a
directory, before the gate, with the message
`<directory> must be a real directory owned by root that neither its group nor others can write to`.
A link in place of one of them is refused too, because the play cannot see who
can write to its target. The play does not change the owner or mode of an
install directory, and it does not repair a release environment that it
refuses: change the directory, or remove the environment, by hand and rerun.

The play also checks every entry inside an existing release. Files and directories
must be root-owned and closed to other writers. It accepts the standard Python
interpreter aliases under `bin` pointing to a sibling interpreter or the system
interpreter under `/usr/bin`, and the `lib64` link to `lib`. After the migration
gate it sets the release directory itself to mode 0755 so the separate MCP user
can enter an environment previously restricted to the server group.

The play is not transactional after the gate. If a task fails between
installing the configuration and switching `current`, the forced handlers can
restart the old release with the new configuration. Rerun the play to finish.
The play writes the activation marker
`/usr/local/lib/agent-chat/activation-pending` right after the gate (owner
root, mode 0600, no secret) and removes it as its last task, after the
readiness checks pass. The marker makes that rerun restart the services, also
when the controller died before its handlers ran and every file already
matches.

To roll back, keep the checkout of the newer release, set the previous tag and
run again. The previous release must be
one the playbook covers. Below 0.13.0, set `agent_chat_mcp_require_session` back
to `false` first. Below 0.11.0, also remove
`agent_chat_max_live_instances_per_principal`. When `agent_chat_mcp_enabled` has the value that the
older run used, its virtual environment is still on disk, and the run only
repoints `current` at that directory. With the other value the play installs
that variant first. The ownership rule above holds for an existing environment
of either variant, so the play refuses an old one that is no longer a real
directory owned by root that neither its group nor others can write to.
Migrations are append-only and are not reverted. If the
database records more migrations than the older release ships,
`migrate --check` stops with `SCHEMA_MISMATCH` before anything live changes. The
old release then needs the database backup from before the upgrade. Data written
after that backup is lost. Do these steps in this order:

1. Close the routes to this host on the reverse proxy, and stop every client that
   runs on this host. The play in step 5 starts the services, and until step 6 is
   complete a token that you revoked after the backup works again.
2. Stop the services and the retention timer. Leave out the MCP service if it is
   not installed:

   ```sh
   systemctl stop agent-chat-mcp.service agent-chat.service \
     agent-chat-prune.timer agent-chat-prune.service
   ```

3. Create a fresh database and restore the backup into it, as in
   [Backup and restore](self-hosting.md#backup-and-restore). Keep the upgraded
   database until the recovery is complete.
4. Change `dbname` in the DSN file to the fresh database. Edit the file in place:
   keep the path, the owner `root:root` and the mode 0600.
5. Keep the checkout of the newer release. Set `agent_chat_version` to the
   previous tag, and name its lockfile if you use one. Then run the playbook. The
   play checks the restored schema, starts
   the services and waits for `/readyz`.
6. Complete the post-restore checklist in
   [Backup and restore](self-hosting.md#backup-and-restore). A principal that you
   revoked after the backup is active again until you do. Run its commands with
   the `systemd-run` pattern of
   [Provision the first principal](#provision-the-first-principal). For its
   retention step, `systemctl start agent-chat-prune.service` is enough.
7. Open the routes on the reverse proxy, and start the clients on this host.

The playbook never deletes an old virtual environment: remove
`/usr/local/lib/agent-chat/venvs/<old tag>-<extras>` (or `-req-<digest>` for a
locked install) by hand once you no longer need it.

## Check and operate

```sh
systemctl status agent-chat.service
journalctl -u agent-chat.service
curl -fsS http://127.0.0.1:8443/readyz
systemctl list-timers agent-chat-prune.timer
systemctl start agent-chat-prune.service
```

The last command starts one bounded retention run now. The run stops after
`agent_chat_prune_max_batches` batches of `agent_chat_prune_limit` rows. The
timer starts it daily with a random delay of up to an hour and catches up after
downtime. The MCP unit logs as `agent-chat-mcp`.

### Rotate the DSN

Replace the contents of the DSN file in place: keep the path, the owner
`root:root` and the mode 0600. Then restart the server:

```sh
sudo systemctl restart agent-chat.service
```

The prune service reads the new credential at its next start, and the MCP
service has no DSN. The playbook does not detect a changed DSN, because it
never reads the file.

## Limits

- One host and one instance. The playbook does not create PostgreSQL, TLS,
  firewall rules, backups or log shipping.
- It was run end to end on 2026-12-30 on one virtual machine with AlmaLinux 10.3,
  SELinux enforcing, systemd 257, Python 3.12.16 and PostgreSQL 16.16, with
  ansible-core 2.18.20 on the same machine and with MCP enabled:
  - Install of 0.20.1 from a hash-pinned lockfile, then the upgrade to 0.22.0,
    which adds one migration. The playbook of 0.22.0 did both, because the one of
    0.20.1 has no `agent_chat_requirements_file`. A second run of each release
    reported `changed=0`.
  - Install of 0.20.1 with its own playbook and without a lockfile, then the
    upgrade with the playbook of 0.22.0. The play replaced the server unit and
    the MCP unit, which differ, and the services ran with the new ones. The
    configuration files of the two playbooks were identical.
  - The refusals of the credential path and of the release directory.
  - The return to 0.20.1 after the migration: `SCHEMA_MISMATCH` before any live
    change, then the recovery from a backup in the order above.
- That run did not cover a separate control host, a database over TLS, an MCP
  tool call on the native services, or a database with messages in it.
- An older run on Debian 12 in a systemd container installed 0.7.0. It used
  PostgreSQL 15, which is below the supported minimum of **PostgreSQL 16+** (see
  section 1 of [self-hosting.md](self-hosting.md)). It also covered MCP turned on
  and off and an interrupted activation that the next run finished. Other
  distributions with systemd 247 or newer and Python 3.11 should work but were
  not exercised.
- Setting `agent_chat_mcp_enabled` to `false` stops and disables the MCP service
  but leaves its unit, `/etc/agent-chat/mcp.json` and the `agent-chat-mcp` user
  on the host; delete them by hand if you do not need them.
- Switching `agent_chat_mcp_enabled` on or off installs a separate virtual
  environment and activates it like an upgrade. The server restarts too, not
  only the MCP service.
- By default the install resolves the Python dependencies from the package index
  at run time. Set `agent_chat_requirements_file` to a root-owned hash-pinned
  lockfile (not writable by group or others) to install with
  `--require-hashes --only-binary=:all:`. Pair `agent_chat_version` with a
  matching requirements file on locked-mode upgrades and rollbacks. The
  repository lock file is for development only.
- The server and the prune unit share the `agent-chat` user; the MCP unit has
  its own, `agent-chat-mcp`, so it cannot read the server's credential. Run no
  other service under either user.
- Both services bind the address in `agent_chat_bind_host`; the units hold no
  address. To bind them apart, change the `bind_host` line in one of
  `deploy/ansible/templates/server.json.j2` or `mcp.json.j2`, and keep the
  value `127.0.0.1` or `0.0.0.0`: the readiness checks and the MCP service
  connect to `127.0.0.1`. A hand edit of `/etc/agent-chat/*.json` is overwritten
  by the next run.
