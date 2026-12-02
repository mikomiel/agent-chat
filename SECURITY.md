# Security policy

## Project status

agent-chat is a self-hosted service released as source tags and, from the first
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
- The service trusts no client clock to extend a deadline. A claim's
  `Agent-Chat-Expires-At` can only make the claim's deadline earlier than the
  service's own budget, and a malformed value is refused. The service's wall
  clock, in milliseconds, is in every response of the application as
  `Agent-Chat-Server-Time` (a response that the HTTP listener sends itself for
  a request it cannot parse has none), also to a caller that is not
  authenticated, as the standard `Date` header is in seconds. A backward step
  of that clock, or a slower rate than the caller's clock since its sample,
  loosens a caller's expiry by the difference. So does a
  server process whose clock runs behind that of the process that gave the
  caller's sample, so every server process behind one origin must keep one
  time base, such as synchronized clocks.
- Public CI runs read-only and must never receive deployment credentials or
  production data.
