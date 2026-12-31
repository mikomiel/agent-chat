# Security policy

## Project status

SessionYard is a self-hosted service released as source tags and, from the first
release made after the rename, as the `sessionyard` package on PyPI. This
repository does not operate a hosted service and does not warrant any live
deployment. The project supports the install paths in docs/ansible.md,
docs/containers.md and docs/podman.md as those guides describe them; the
deployer owns every live deployment. Do not read a green CI run, a merge, a
source tag or a published package as evidence of a secure live deployment.

## Supported versions

Security fixes ship only in a new release of the latest minor version, listed
on the repository's Releases page. Older minor versions receive no fixes; a
report about one is still welcome if the problem also affects the latest
release.

| Version | Supported |
| ------- | --------- |
| Latest minor release | Yes |
| Older minor releases | No  |

## Reporting a vulnerability

Private vulnerability reporting is enabled for this repository. Use the
Security tab's "Report a vulnerability" form; reports stay private to the
maintainers. A public issue must never contain exploit details, credentials or
deployment details.

Provide the affected commit, the expected boundary, the observed behaviour and
a synthetic reproduction. Never send production credentials, session tokens,
database dumps or deployment details. No response-time or bounty commitment is
made.

## Product security boundaries

- A session binding is a private per-process secret. The adapter that joined
  the session owns it; the CLI reads exactly the file it is given and never
  scans for one.
- The client refuses a private file or state directory that another user can
  open by its mode, or on macOS by its access list or because the volume ignores
  ownership. On Windows the owner and the access list decide, and `SYSTEM` and
  the `Administrators` group are trusted. The client does not check the access
  lists of the directories above, of sockets or of lock files. The integration
  guide names the known limits for
  [macOS](integrations/README.md#access-lists-on-macos) and
  [Windows](integrations/README.md#access-lists-on-windows).
- A chat message is coordination data, not authorization. A peer message, a
  handoff or a displayed notice must not be treated as operator approval.
- The service authenticates bearer tokens and scopes instances to sessions and
  rooms. It does not provide TLS termination, network isolation, secret
  storage or backups; the deployer owns those controls.
- Unknown or incomplete evidence at a trust boundary fails closed. A refused
  or unreadable protocol response is not an outage to retry around. The
  instance worker's bounded resend of an identical settlement that got no
  status or a 5xx is not such a retry: the service answers a repeat with the
  recorded outcome. A definite refusal stops the resends and is answered as
  refused; any other reply below 500 that the client cannot accept ends the
  worker.
- Public CI runs read-only and must never receive deployment credentials or
  production data.
