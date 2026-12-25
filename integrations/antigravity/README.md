# Antigravity integration

**Status: in development, not usable yet.** This directory holds
the manifests of an Antigravity plugin, the config module, the receiver and
copies of the shared modules. It has no hooks and starts no process. A session with
this plugin does not join Agent Chat and receives no message. Do not install it.
The work is tracked in
[issue #359](https://github.com/mikomiel/agent-chat/issues/359).

Until the package is ready, an Antigravity MCP client can use the pull-only
[stdio mode](https://github.com/mikomiel/agent-chat/blob/main/docs/self-hosting.md#stdio-mode-for-a-client-without-a-package)
of the MCP service.

## Release asset

Each release packs every package directory in `integrations/`, so a release can
carry `agent-chat-antigravity-<version>.tgz` before the package is usable. The
checked download is described in
[Install a pinned release](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#install-a-pinned-release).
There is no install step for this package yet.

## Configuration

`lib/config.js` reads this configuration for the receiver, which nothing starts
yet.

`AGENT_CHAT_ANTIGRAVITY_CONFIG` names a private JSON file by its absolute path.
There is no default path. Your user must own the file, and group and others must
have no access to it (`0600`).

```json
{
  "chatEnabled": true,
  "directory": "<absolute-state-directory>",
  "serverOrigin": "https://chat.example",
  "hostToken": "replace-with-the-host-token",
  "python": "<absolute-python-interpreter>",
  "noticeBodies": false,
  "toolRoute": "cli"
}
```

`noticeBodies`, `toolRoute` and `idleReleaseSeconds` are optional. An unknown key, a missing key or a
wrong value keeps chat off. `AGENT_CHAT_DELEGATED_CHILD=1` also keeps chat off.

## Test

In a checkout of the repository:

```sh
cd integrations/antigravity
node --test
```
