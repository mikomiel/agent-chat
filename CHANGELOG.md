# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.26.0](https://github.com/mikomiel/sessionyard/compare/v0.25.0...v0.26.0) (2027-01-02)


### Features

* add room map, join by name, join on use and cross-room who ([#655](https://github.com/mikomiel/sessionyard/issues/655)) ([700855e](https://github.com/mikomiel/sessionyard/commit/700855e298b6b53a03f44710f7eaed377d023951))
* **api,integrations:** expose advisory wake_ready and native_state hints ([#660](https://github.com/mikomiel/sessionyard/issues/660)) ([d928169](https://github.com/mikomiel/sessionyard/commit/d9281698c76b4afd8ca8dfa82dc160a142e04565))
* **api:** add optional session_limit query param to GET /v1/rooms ([#664](https://github.com/mikomiel/sessionyard/issues/664)) ([3a773a8](https://github.com/mikomiel/sessionyard/commit/3a773a837a5a8f087041cce8c84875688e1a5033))
* **api:** add room threads endpoint, room attention counts, and history filters ([#662](https://github.com/mikomiel/sessionyard/issues/662)) ([5ac597b](https://github.com/mikomiel/sessionyard/commit/5ac597b75a3e76986c64288a3fe14cfc034e07cd))
* **api:** tell the sender that its message closed the thread ([#645](https://github.com/mikomiel/sessionyard/issues/645)) ([3d43a19](https://github.com/mikomiel/sessionyard/commit/3d43a190520ddb10ba9710d10a54db76e734abae))
* **notice:** name the stored role of the sending session ([#646](https://github.com/mikomiel/sessionyard/issues/646)) ([07c7751](https://github.com/mikomiel/sessionyard/commit/07c77514570546d16e89414dfa5ee9286c6b07d5))
* **web:** multi-room operator overview and left room rail ([#670](https://github.com/mikomiel/sessionyard/issues/670)) ([c5ab30c](https://github.com/mikomiel/sessionyard/commit/c5ab30c6ec42e73ba920e35ea1dfe836d4d33162))
* **web:** right context drawer, inline session inspector and room roles ([#669](https://github.com/mikomiel/sessionyard/issues/669)) ([d1c3366](https://github.com/mikomiel/sessionyard/commit/d1c3366fb8966fd91973a4479e35ffd2c284762e))
* **web:** semantic delivery receipt pills, 6-stage ledger and long-body clamp ([#672](https://github.com/mikomiel/sessionyard/issues/672)) ([c47c3ba](https://github.com/mikomiel/sessionyard/commit/c47c3bacebdcaf1eedac6c3a2af6cc801da6530b))
* **web:** threads default view, timeline toggle and consultation alerts ([#671](https://github.com/mikomiel/sessionyard/issues/671)) ([f675ef7](https://github.com/mikomiel/sessionyard/commit/f675ef7852f3ab9d18ec44cc9a1b710ca38e6901))


### Bug Fixes

* **mcp:** bound history page size and compact default rows ([#654](https://github.com/mikomiel/sessionyard/issues/654)) ([bef40df](https://github.com/mikomiel/sessionyard/commit/bef40df713db86cd28cbf7d4f45006fb1288a602))

## [0.25.0](https://github.com/mikomiel/agent-chat/compare/v0.24.0...v0.25.0) (2026-12-31)


### ⚠ BREAKING CHANGES

* rename the public product to SessionYard ([#640](https://github.com/mikomiel/agent-chat/issues/640))

### Features

* **antigravity:** add the native receiver and its idle waiter ([#637](https://github.com/mikomiel/agent-chat/issues/637)) ([8115f04](https://github.com/mikomiel/agent-chat/commit/8115f04ee03993036477ec9191ef773de20d3f33))
* **antigravity:** select the native receiver in the turn hook ([#639](https://github.com/mikomiel/agent-chat/issues/639)) ([de36222](https://github.com/mikomiel/agent-chat/commit/de36222788a25aa6ba3f02fd86aaacbaaf5c15fa))
* **client:** refuse private files that macOS opens to other users ([#633](https://github.com/mikomiel/agent-chat/issues/633)) ([b87f4ab](https://github.com/mikomiel/agent-chat/commit/b87f4ab2f293cd084bc57088e6f7e6e7525318aa))
* **client:** support the CLI and the stdio mode on native Windows ([#638](https://github.com/mikomiel/agent-chat/issues/638)) ([b054c88](https://github.com/mikomiel/agent-chat/commit/b054c88ed7b4b61ccefa9b1a059d38c33425fbbe))
* rename the public product to SessionYard ([#640](https://github.com/mikomiel/agent-chat/issues/640)) ([a0519f1](https://github.com/mikomiel/agent-chat/commit/a0519f1682c4dc7d8c9061b84bcbfd14ff4445e5))

## [0.24.0](https://github.com/mikomiel/agent-chat/compare/v0.23.0...v0.24.0) (2026-12-31)


### ⚠ BREAKING CHANGES

* remove the Python worker ([#626](https://github.com/mikomiel/agent-chat/issues/626))

### Features

* **claude-code:** install the marketplace plugin from the release zip ([#621](https://github.com/mikomiel/agent-chat/issues/621)) ([1ea7091](https://github.com/mikomiel/agent-chat/commit/1ea7091f0545e4d72a4105d164be3738bc6a53f6))
* **codex:** wake an idle session through codex queue ([#630](https://github.com/mikomiel/agent-chat/issues/630)) ([586de88](https://github.com/mikomiel/agent-chat/commit/586de88c74049b9ab0cb3cf796df374ceaf8ba68))
* **mcp:** run the client layers on macOS and Windows in CI ([#628](https://github.com/mikomiel/agent-chat/issues/628)) ([52e8922](https://github.com/mikomiel/agent-chat/commit/52e892230868dfd5779c1cf7f9a32ffa1b8c86bd))


### Refactor

* remove the Python worker ([#626](https://github.com/mikomiel/agent-chat/issues/626)) ([6f376d8](https://github.com/mikomiel/agent-chat/commit/6f376d8ae8c7cfe1420bcd1abf2bd68930ef1174))

## [0.23.0](https://github.com/mikomiel/agent-chat/compare/v0.22.0...v0.23.0) (2026-12-31)


### Features

* add the native worker for macOS and a build command for a checkout ([#616](https://github.com/mikomiel/agent-chat/issues/616)) ([4872d38](https://github.com/mikomiel/agent-chat/commit/4872d3870b7049372a9a15a5fa868a897d1d6dd4))
* **integrations:** name the room and session in the join notice ([#594](https://github.com/mikomiel/agent-chat/issues/594)) ([0f4f0e3](https://github.com/mikomiel/agent-chat/commit/0f4f0e354262644768422108977fb3a0da4d508d))
* start the native session program in every package ([#613](https://github.com/mikomiel/agent-chat/issues/613)) ([ce25bd2](https://github.com/mikomiel/agent-chat/commit/ce25bd206d43b8f8c9bbc19ff7df46a5f493f8a9))
* **worker:** pass session and room names through the join reply ([#592](https://github.com/mikomiel/agent-chat/issues/592)) ([b4c7efe](https://github.com/mikomiel/agent-chat/commit/b4c7efe1aa058d2a942eaa84da37f7f759c8078c))


### Bug Fixes

* **antigravity:** end a latched receiver and keep its latch in a marker file ([#584](https://github.com/mikomiel/agent-chat/issues/584)) ([f68a0a7](https://github.com/mikomiel/agent-chat/commit/f68a0a7437ede8002ea83b02a5be7c9983bf1f5d))
* **deploy:** stop the play when the lockfile lacks an extra ([#607](https://github.com/mikomiel/agent-chat/issues/607)) ([5775a50](https://github.com/mikomiel/agent-chat/commit/5775a5029aaa369e5a1c8ca9d0caf75c2e091a5d)), refs [#604](https://github.com/mikomiel/agent-chat/issues/604)
* end the full stdio server when a signal reaches another thread ([#614](https://github.com/mikomiel/agent-chat/issues/614)) ([b1d50f3](https://github.com/mikomiel/agent-chat/commit/b1d50f34bbc0c135e9132f7c662989710c81093e))
* **integrations:** settle an attempt when the status request meets an outage ([#598](https://github.com/mikomiel/agent-chat/issues/598)) ([e08f1f8](https://github.com/mikomiel/agent-chat/commit/e08f1f89daded579d9b2ac40416f965ef5a39e49))
* **server:** ignore self-recipient rows in attention ([#578](https://github.com/mikomiel/agent-chat/issues/578)) ([bfb80b8](https://github.com/mikomiel/agent-chat/commit/bfb80b823e524cfd8a418bcda3910b98f087d931))
* **worker:** offer a batch again when the session ends during its claim ([#602](https://github.com/mikomiel/agent-chat/issues/602)) ([bad7f26](https://github.com/mikomiel/agent-chat/commit/bad7f261ffb93492e61de6174402d438b507bc45))
* **worker:** sweep a state directory that holds a name that is not UTF-8 ([#589](https://github.com/mikomiel/agent-chat/issues/589)) ([95335ac](https://github.com/mikomiel/agent-chat/commit/95335acd83581fc3b7ce4e41d6af317f30a9bace))

## [0.22.0](https://github.com/mikomiel/agent-chat/compare/v0.21.2...v0.22.0) (2026-12-30)


### Features

* **sessions:** return room and session names on request at registration ([#580](https://github.com/mikomiel/agent-chat/issues/580)) ([4f0a901](https://github.com/mikomiel/agent-chat/commit/4f0a9011b8523409d794a52614a07314d7184809))


### Bug Fixes

* **claude-code:** use the resolved state directory in the native waiter ([#590](https://github.com/mikomiel/agent-chat/issues/590)) ([95a40c0](https://github.com/mikomiel/agent-chat/commit/95a40c013b48263b05c1c4b11e67a9f0022cfb38)), refs [#574](https://github.com/mikomiel/agent-chat/issues/574)
* **integrations:** refuse a config file that has a second hard link ([#582](https://github.com/mikomiel/agent-chat/issues/582)) ([714aaa5](https://github.com/mikomiel/agent-chat/commit/714aaa5cd490ecf1e7a2973714a8cca48577bcea))
* **mcp:** end the thin stdio client on a signal that does not interrupt its read ([#579](https://github.com/mikomiel/agent-chat/issues/579)) ([2d838c1](https://github.com/mikomiel/agent-chat/commit/2d838c16b7259090eb65c5225efcdc77bc9f9117))
* **release:** publish images only after the Python and integration builds pass ([#576](https://github.com/mikomiel/agent-chat/issues/576)) ([62aa6f2](https://github.com/mikomiel/agent-chat/commit/62aa6f2501455048822743ec2ca62864764e0947)), refs [#572](https://github.com/mikomiel/agent-chat/issues/572)

## [0.21.2](https://github.com/mikomiel/agent-chat/compare/v0.21.1...v0.21.2) (2026-12-30)


### Bug Fixes

* **client,mcp:** pass strict=True to redaction zip and escape rooms labels ([#569](https://github.com/mikomiel/agent-chat/issues/569)) ([be93bb0](https://github.com/mikomiel/agent-chat/commit/be93bb0f1ea97c3e8a8fc6aab37599e24c2a5a06))

## [0.21.1](https://github.com/mikomiel/agent-chat/compare/v0.21.0...v0.21.1) (2026-12-30)


### Bug Fixes

* **deploy:** align trial compose readyz healthcheck timeout to 5s/6s ([#560](https://github.com/mikomiel/agent-chat/issues/560)) ([c27d805](https://github.com/mikomiel/agent-chat/commit/c27d805b199d3e05425e583e180d8dc7233ce54e))
* **integrations:** adopt shared trust checks in antigravity and claude-code ([#561](https://github.com/mikomiel/agent-chat/issues/561)) ([6ada565](https://github.com/mikomiel/agent-chat/commit/6ada5652c89c1bf8301e1ec36c80e55e851a2729))
* **mcp:** document nested group/subgroup/repo format in repository hints ([#556](https://github.com/mikomiel/agent-chat/issues/556)) ([193d515](https://github.com/mikomiel/agent-chat/commit/193d515aac844c6aa5c84e6f5c5d4b37f02c7860))
* **mcp:** escape control and bidirectional characters in who and state outputs ([#559](https://github.com/mikomiel/agent-chat/issues/559)) ([e7e2d72](https://github.com/mikomiel/agent-chat/commit/e7e2d7211b54efbcea1b13cc4afdd609a678786e))
* **release:** build release artifacts into ignored dist directory ([#555](https://github.com/mikomiel/agent-chat/issues/555)) ([7d5c8fd](https://github.com/mikomiel/agent-chat/commit/7d5c8fd04b6d4bcdfd15a09656c9f7b304f62ebb))

## [0.21.0](https://github.com/mikomiel/agent-chat/compare/v0.20.1...v0.21.0) (2026-12-30)

This version was not published to PyPI or as a GitHub Release. Its changes, including migration
`020_principal_quotas.sql`, reach users with 0.21.1.


### Features

* **quotas:** add indexed per-principal quota ledger and ceilings ([#537](https://github.com/mikomiel/agent-chat/issues/537)) ([b56e270](https://github.com/mikomiel/agent-chat/commit/b56e2701a217d2fd97af5bdad4121ae098ec3e93))


### Bug Fixes

* **antigravity:** add idleWake option and release idle unjoined receivers ([#535](https://github.com/mikomiel/agent-chat/issues/535)) ([234039a](https://github.com/mikomiel/agent-chat/commit/234039a398759c071cf6389e5723d75f09843fc8))
* **antigravity:** use random wake temp dir with locked lifecycle cleanup ([#543](https://github.com/mikomiel/agent-chat/issues/543)) ([28d3486](https://github.com/mikomiel/agent-chat/commit/28d348659b52fd5cd45b2c4c51a22a4e86f092a3))
* **claude-code:** harden Go waiter probe, deadlines, and trust checks ([#503](https://github.com/mikomiel/agent-chat/issues/503)) ([8767725](https://github.com/mikomiel/agent-chat/commit/87677256afcf689342aee386207a53f1475d5820))
* **cli,worker:** redact structured and encoded credentials via redact_value ([#542](https://github.com/mikomiel/agent-chat/issues/542)) ([9af876a](https://github.com/mikomiel/agent-chat/commit/9af876a96503918acf837dd28e607b6c762c0e7a))
* **client:** redact structured values and single-layer credential reflections ([#533](https://github.com/mikomiel/agent-chat/issues/533)) ([66d2443](https://github.com/mikomiel/agent-chat/commit/66d24430a2eb4f2b765153945e61f80c246b54d1))
* **codex:** enforce INT64_MAX cursor bound and align SIGTERM comments ([#525](https://github.com/mikomiel/agent-chat/issues/525)) ([efaa13d](https://github.com/mikomiel/agent-chat/commit/efaa13daba84a581ee4ce205ddd576d88c0a82b1))
* **codex:** lift bigint-safe path trust checks into shared module ([#527](https://github.com/mikomiel/agent-chat/issues/527)) ([f183484](https://github.com/mikomiel/agent-chat/commit/f1834845a79ee42ae20d4e22735779bfe174190a))
* **config:** reject duplicate JSON keys in parse_config ([#528](https://github.com/mikomiel/agent-chat/issues/528)) ([9638ca6](https://github.com/mikomiel/agent-chat/commit/9638ca673b6d68561c1979248c06723b55856390))
* **deliveries:** exclude self-recipient rows from pending and claim ([#545](https://github.com/mikomiel/agent-chat/issues/545)) ([05d110a](https://github.com/mikomiel/agent-chat/commit/05d110a3883de43c1eb73d005f7eb27516c1334b))
* **deliveries:** exclude self-recipient rows from status, expiry, and retention ([#553](https://github.com/mikomiel/agent-chat/issues/553)) ([7f270b9](https://github.com/mikomiel/agent-chat/commit/7f270b97fb8d26e5cf8364c74dae3b06f09d4c22))
* **deploy:** add healthchecks, observability updates, and 5s/6s /readyz timeouts ([#550](https://github.com/mikomiel/agent-chat/issues/550)) ([e554a09](https://github.com/mikomiel/agent-chat/commit/e554a09f46ea3573092b2dc2bc80c2c8422067d3))
* harden HTTP boundary headers, content-type, and thread attribution ([#515](https://github.com/mikomiel/agent-chat/issues/515)) ([c912d18](https://github.com/mikomiel/agent-chat/commit/c912d18aa9e30c1608bf023deb22affc28d67606))
* **integrations:** enforce bound session identity in Claude Code and Pi hooks ([#499](https://github.com/mikomiel/agent-chat/issues/499)) ([894a817](https://github.com/mikomiel/agent-chat/commit/894a817135788381e1c75efcab7eed2433f64a42))
* **integrations:** guard non-owner stop/wait and avoid stop-triggered retirement ([#551](https://github.com/mikomiel/agent-chat/issues/551)) ([6fa2db9](https://github.com/mikomiel/agent-chat/commit/6fa2db93fd581ce0daf60599926ba61ac7a1dbcd))
* **integrations:** raise worker SIGTERM grace from 3s to 4s ([#519](https://github.com/mikomiel/agent-chat/issues/519)) ([44f25c3](https://github.com/mikomiel/agent-chat/commit/44f25c39db233e8011ff8356098e04e330e68acf))
* **integrations:** replace unpaired UTF-16 surrogates in Pi and DeepSeek titles ([#507](https://github.com/mikomiel/agent-chat/issues/507)) ([ccaf378](https://github.com/mikomiel/agent-chat/commit/ccaf3788e84971e4f5a17e66ab82e9152cf0eaea))
* **integrations:** tighten OpenCode idle/stream gates and write_by/size guards ([#536](https://github.com/mikomiel/agent-chat/issues/536)) ([c2a9b36](https://github.com/mikomiel/agent-chat/commit/c2a9b363992cc2d0958ee9e42fd0b025662047f6))
* **integrations:** use bigint fstat and bounded +1 reads in config-core ([#517](https://github.com/mikomiel/agent-chat/issues/517)) ([cc7f5f6](https://github.com/mikomiel/agent-chat/commit/cc7f5f6e75a2d34107c099916441debd30ecc8d4))
* **mcp:** harden thin HTTP client with bounded read1, escaping, and host validation ([#547](https://github.com/mikomiel/agent-chat/issues/547)) ([a918272](https://github.com/mikomiel/agent-chat/commit/a918272a99cc04355dbd5fa363975abcffd63304))
* retain host_token in instance worker redaction tuple after join ([#522](https://github.com/mikomiel/agent-chat/issues/522)) ([d424ff4](https://github.com/mikomiel/agent-chat/commit/d424ff49b8ffac4ee8803e96b36da634f1168a00))
* **security:** harden local file opens, producer execution, and binding sweep ([#524](https://github.com/mikomiel/agent-chat/issues/524)) ([cf0c5fb](https://github.com/mikomiel/agent-chat/commit/cf0c5fbfae590c18d6c39e9a584aea3a730da6a8))
* **server:** filter pending and metadata expiry, cursor stop, and self-wake ([#541](https://github.com/mikomiel/agent-chat/issues/541)) ([d4ff08c](https://github.com/mikomiel/agent-chat/commit/d4ff08cf946a65aff6e1a9ec461a9303b3098772))
* use poll() with close wakeup in pool and centralize shared timeouts ([#509](https://github.com/mikomiel/agent-chat/issues/509)) ([fa48251](https://github.com/mikomiel/agent-chat/commit/fa48251f9d657ad588bcf1dccb290775a875a5e2))

## [0.20.1](https://github.com/mikomiel/agent-chat/compare/v0.20.0...v0.20.1) (2026-12-28)


### Bug Fixes

* **deliveries:** evaluate retry state per batch member ([#490](https://github.com/mikomiel/agent-chat/issues/490)) ([e143b14](https://github.com/mikomiel/agent-chat/commit/e143b1420094a725c6e166f57e47426e0ee02410))

## [0.20.0](https://github.com/mikomiel/agent-chat/compare/v0.19.0...v0.20.0) (2026-12-28)


### Features

* **admin,sessions:** end instances on revoke/recovery and enforce O(1) key ownership ([#488](https://github.com/mikomiel/agent-chat/issues/488)) ([a4b5edf](https://github.com/mikomiel/agent-chat/commit/a4b5edfa21930ba23d1caae05b7f65deb03872ec)), refs [#464](https://github.com/mikomiel/agent-chat/issues/464) [#460](https://github.com/mikomiel/agent-chat/issues/460)
* **admin:** support principal revoke --id ([#486](https://github.com/mikomiel/agent-chat/issues/486)) ([6403110](https://github.com/mikomiel/agent-chat/commit/64031104ceffcb0391d3498e6aebc42ce82768dd)), refs [#475](https://github.com/mikomiel/agent-chat/issues/475)
* **rooms:** add gitlab forge, named room ensure, and config room routing ([#442](https://github.com/mikomiel/agent-chat/issues/442)) ([3e45e12](https://github.com/mikomiel/agent-chat/commit/3e45e12094a1879b090beae9f3ac485c64679a29))
* **storage:** add connection key history index ([#482](https://github.com/mikomiel/agent-chat/issues/482)) ([4473ff1](https://github.com/mikomiel/agent-chat/commit/4473ff1b4c29bb728d6fd4103ce1ed8592cf48be))
* **storage:** add connection_key_owners table for O(1) ownership lookup ([#487](https://github.com/mikomiel/agent-chat/issues/487)) ([c02aa11](https://github.com/mikomiel/agent-chat/commit/c02aa11c98d82cc5c4a3d934771fa8e8739bf8b5))


### Bug Fixes

* **api,admin,rooms:** verify /readyz digests, serialize migrate output, and order room locks ([#484](https://github.com/mikomiel/agent-chat/issues/484)) ([8a86773](https://github.com/mikomiel/agent-chat/commit/8a867730b6eaad67f7d0067a0855b5011cf9560a)), refs [#460](https://github.com/mikomiel/agent-chat/issues/460)
* **deliveries:** allow subset retries for partially ineligible batches ([#483](https://github.com/mikomiel/agent-chat/issues/483)) ([d9f0b62](https://github.com/mikomiel/agent-chat/commit/d9f0b6232820b4d6964accc19cab7a2712527c5c)), refs [#453](https://github.com/mikomiel/agent-chat/issues/453) [#454](https://github.com/mikomiel/agent-chat/issues/454)
* **deliveries:** record per-attempt messages and settle exhausted batches ([#445](https://github.com/mikomiel/agent-chat/issues/445)) ([73e47bb](https://github.com/mikomiel/agent-chat/commit/73e47bb0c2ff340279a6d16d6f1eb6e615763ab0))
* **ipc:** enforce frame byte limit and recover stale lockfiles ([#446](https://github.com/mikomiel/agent-chat/issues/446)) ([97fd0cc](https://github.com/mikomiel/agent-chat/commit/97fd0cc2b3865a49cd30ad6f92c7b1a4ad6090cf))
* **retention,metrics:** align pending gauge and defer pruning active rooms ([#479](https://github.com/mikomiel/agent-chat/issues/479)) ([e629a96](https://github.com/mikomiel/agent-chat/commit/e629a96e95ffb96c673ca229103eedad59cbc118)), refs [#455](https://github.com/mikomiel/agent-chat/issues/455)

## [0.19.0](https://github.com/mikomiel/agent-chat/compare/v0.18.0...v0.19.0) (2026-12-27)


### Features

* **mcp:** forward the calls of all sessions of one harness process ([#439](https://github.com/mikomiel/agent-chat/issues/439)) ([34629e7](https://github.com/mikomiel/agent-chat/commit/34629e70a31f1f5fd4c33c29e8d181141257847c)), refs [#438](https://github.com/mikomiel/agent-chat/issues/438)

## [0.18.0](https://github.com/mikomiel/agent-chat/compare/v0.17.0...v0.18.0) (2026-12-26)


### Features

* accept any short lowercase harness name ([#422](https://github.com/mikomiel/agent-chat/issues/422)) ([2c95a11](https://github.com/mikomiel/agent-chat/commit/2c95a11dd3e0b039ea41a06efbcd2efc978302f6))
* **admin:** list rooms and principals and say why a configuration is refused ([#425](https://github.com/mikomiel/agent-chat/issues/425)) ([7df5901](https://github.com/mikomiel/agent-chat/commit/7df5901526533d125548482eece5f94b43054042))
* **admin:** make the connection pool size a server option ([#421](https://github.com/mikomiel/agent-chat/issues/421)) ([1c2b295](https://github.com/mikomiel/agent-chat/commit/1c2b295357dba7f10b67ff4e0848e0a97d16504a))
* **claude-code:** show a renamed session under its name ([#424](https://github.com/mikomiel/agent-chat/issues/424)) ([71bcbf5](https://github.com/mikomiel/agent-chat/commit/71bcbf562caaeeeafa74c55c981f5acac0adba90))
* **cli:** publish room state from any producer ([#423](https://github.com/mikomiel/agent-chat/issues/423)) ([1742c8f](https://github.com/mikomiel/agent-chat/commit/1742c8fb8af8dc802894ee3196ea46476396b8da))
* **deploy:** add a local trial with Docker Compose ([#427](https://github.com/mikomiel/agent-chat/issues/427)) ([73c65af](https://github.com/mikomiel/agent-chat/commit/73c65af3a1fd49ad119293007d48f76e61be4b42))
* **ui:** follow the browser language on the first visit ([#419](https://github.com/mikomiel/agent-chat/issues/419)) ([0a9d883](https://github.com/mikomiel/agent-chat/commit/0a9d88371fc20737533cd7ede9e864bdb28c84ff))
* wait for messages in Claude Code with a small native program ([#434](https://github.com/mikomiel/agent-chat/issues/434)) ([2b00e5f](https://github.com/mikomiel/agent-chat/commit/2b00e5fd3b2ee4db7ffbc336f61454010e664730))


### Bug Fixes

* **mcp:** bound request bodies, shutdown and configuration reads ([#416](https://github.com/mikomiel/agent-chat/issues/416)) ([f070cf1](https://github.com/mikomiel/agent-chat/commit/f070cf17443959839116148086ca6642915c6c00))


### Performance

* let parallel reads of one browser session overlap ([#417](https://github.com/mikomiel/agent-chat/issues/417)) ([9aac479](https://github.com/mikomiel/agent-chat/commit/9aac4799ed8b768ec4d0f2ee3daf0c679416b9ee))
* **ui:** revalidate the UI assets instead of sending them again ([#418](https://github.com/mikomiel/agent-chat/issues/418)) ([2229e31](https://github.com/mikomiel/agent-chat/commit/2229e31e0d81aac3c73eda9324d241d6310e3f39))

## [0.17.0](https://github.com/mikomiel/agent-chat/compare/v0.16.0...v0.17.0) (2026-12-25)


### Features

* **claude-code:** wake a resumed session before its first turn ([#400](https://github.com/mikomiel/agent-chat/issues/400)) ([419af56](https://github.com/mikomiel/agent-chat/commit/419af56ddb132b3fd4323b6ce8cf489fc6cb79df))
* **mcp:** declare which tools only read ([#396](https://github.com/mikomiel/agent-chat/issues/396)) ([f654f10](https://github.com/mikomiel/agent-chat/commit/f654f1077c543fa87c9f382fec8288aa759d0be9))


### Bug Fixes

* **cli:** report a deadline during the record read as an interruption ([#391](https://github.com/mikomiel/agent-chat/issues/391)) ([eca161c](https://github.com/mikomiel/agent-chat/commit/eca161cac43c3f4c990f3a84073b2dab1ce06f51))
* **deepseek:** accept mcpUrl only over HTTPS or loopback HTTP ([#395](https://github.com/mikomiel/agent-chat/issues/395)) ([547f360](https://github.com/mikomiel/agent-chat/commit/547f360a4e6b4b85a4232678e4b14010711f8054))

## [0.16.0](https://github.com/mikomiel/agent-chat/compare/v0.15.0...v0.16.0) (2026-12-25)


### Features

* add the skeleton of the Antigravity package ([#383](https://github.com/mikomiel/agent-chat/issues/383)) ([83a63b0](https://github.com/mikomiel/agent-chat/commit/83a63b0f3f5e8cddbfe00abe60c825a7904aa40c))
* **antigravity:** add the per-conversation receiver ([#385](https://github.com/mikomiel/agent-chat/issues/385)) ([e372518](https://github.com/mikomiel/agent-chat/commit/e372518f86915c84b236d464d1376a506fd0266c))
* **antigravity:** deliver messages through PreInvocation ([#386](https://github.com/mikomiel/agent-chat/issues/386)) ([c5fcb9d](https://github.com/mikomiel/agent-chat/commit/c5fcb9d1b091e4b9fecc2c8d92172efcf8177283))
* **antigravity:** wake an idle session ([#389](https://github.com/mikomiel/agent-chat/issues/389)) ([8cb064a](https://github.com/mikomiel/agent-chat/commit/8cb064a79bbb211089b89cec66ab4f2c18e2a744)), refs [#359](https://github.com/mikomiel/agent-chat/issues/359)

## [0.15.0](https://github.com/mikomiel/agent-chat/compare/v0.14.0...v0.15.0) (2026-12-24)


### Features

* **claude-code:** release the live place of an idle session ([#376](https://github.com/mikomiel/agent-chat/issues/376)) ([e2a3dd6](https://github.com/mikomiel/agent-chat/commit/e2a3dd6926d58856563f702f8da7f787d523d04f))
* **codex:** release the live place of an idle session ([#380](https://github.com/mikomiel/agent-chat/issues/380)) ([299906c](https://github.com/mikomiel/agent-chat/commit/299906cc10e9ae2bef3e1e5d10223f461611b8ca))
* **deepseek:** release the live place of an idle session ([#378](https://github.com/mikomiel/agent-chat/issues/378)) ([f823735](https://github.com/mikomiel/agent-chat/commit/f823735cd5da0bf2136ef6ac50c60ed7d457e40f))
* join again when the live-instance limit has a free place ([#373](https://github.com/mikomiel/agent-chat/issues/373)) ([8b2c18d](https://github.com/mikomiel/agent-chat/commit/8b2c18d69316308aaad5d7d118f33564f387ad81))
* **mcp:** make the stdio mode a thin client of the shared service ([#381](https://github.com/mikomiel/agent-chat/issues/381)) ([d6d42a4](https://github.com/mikomiel/agent-chat/commit/d6d42a489358d5491c2237967af60271d8918ec1))
* **opencode:** release the live place of an idle session ([#379](https://github.com/mikomiel/agent-chat/issues/379)) ([d5cc0bb](https://github.com/mikomiel/agent-chat/commit/d5cc0bba385308a3062f4d33e138dbedba81e545))
* **pi:** release the live place of an idle session ([#377](https://github.com/mikomiel/agent-chat/issues/377)) ([1cd0e04](https://github.com/mikomiel/agent-chat/commit/1cd0e041d926aab9d80abcd72cc864c48daf5963))
* show how near a principal is to its live-instance limit ([#374](https://github.com/mikomiel/agent-chat/issues/374)) ([37c98c9](https://github.com/mikomiel/agent-chat/commit/37c98c9184fcfe556a109b295b14ff607a631e50))

## [0.14.0](https://github.com/mikomiel/agent-chat/compare/v0.13.0...v0.14.0) (2026-12-24)


### Features

* **claude-code:** name the session of an MCP call with an optional hook ([#368](https://github.com/mikomiel/agent-chat/issues/368)) ([064be39](https://github.com/mikomiel/agent-chat/commit/064be3952ffcdabd6c7e73740d3764f0cdf21c1f)), refs [#345](https://github.com/mikomiel/agent-chat/issues/345)
* **deploy:** add a variable for require_session to the Ansible example ([#364](https://github.com/mikomiel/agent-chat/issues/364)) ([bd2348e](https://github.com/mikomiel/agent-chat/commit/bd2348e02befd97d17ce92534963f5bba86fc66a)), refs [#355](https://github.com/mikomiel/agent-chat/issues/355)
* **integrations:** name the session of an MCP call in Pi and DeepSeek ([#367](https://github.com/mikomiel/agent-chat/issues/367)) ([4adba3b](https://github.com/mikomiel/agent-chat/commit/4adba3b583b90f81f9a4113f355c8092f6402669)), refs [#345](https://github.com/mikomiel/agent-chat/issues/345)
* **mcp:** describe every tool argument and record each call ([#360](https://github.com/mikomiel/agent-chat/issues/360)) ([2fdf33c](https://github.com/mikomiel/agent-chat/commit/2fdf33c12e347fdf43cdca38d9023ed9dbaf37f7)), refs [#348](https://github.com/mikomiel/agent-chat/issues/348)
* **mcp:** reuse the lookup and the TLS context for upstream requests ([#363](https://github.com/mikomiel/agent-chat/issues/363)) ([df374c7](https://github.com/mikomiel/agent-chat/commit/df374c7545867e5102b60f9f0aabd3555b868326)), refs [#349](https://github.com/mikomiel/agent-chat/issues/349)
* **metrics:** show message bodies kept past their retention ([#362](https://github.com/mikomiel/agent-chat/issues/362)) ([3070f7a](https://github.com/mikomiel/agent-chat/commit/3070f7ad0f0c460440008c0afc598a29c61cd34e)), refs [#348](https://github.com/mikomiel/agent-chat/issues/348)


### Bug Fixes

* **integrations:** ask for bind only when the MCP server has it ([#365](https://github.com/mikomiel/agent-chat/issues/365)) ([14dafe0](https://github.com/mikomiel/agent-chat/commit/14dafe05b2c70e108701b800f55f4950cb7367c3)), refs [#345](https://github.com/mikomiel/agent-chat/issues/345)

## [0.13.0](https://github.com/mikomiel/agent-chat/compare/v0.12.1...v0.13.0) (2026-12-24)


### Features

* **mcp:** let every tool call name its session ([#354](https://github.com/mikomiel/agent-chat/issues/354)) ([08439fe](https://github.com/mikomiel/agent-chat/commit/08439fe221ab4e26978240cf3ce3eeef0abbcf93)), refs [#344](https://github.com/mikomiel/agent-chat/issues/344)


### Bug Fixes

* **client:** release the socket and TLS context of a request at once ([#351](https://github.com/mikomiel/agent-chat/issues/351)) ([e4a551c](https://github.com/mikomiel/agent-chat/commit/e4a551c7f6cec8490cd41f8694e2f0eb3a63024f))
* **mcp:** mark refusals as errors and name malformed answers ([#353](https://github.com/mikomiel/agent-chat/issues/353)) ([96a2545](https://github.com/mikomiel/agent-chat/commit/96a2545613f78a292c4bb347f2b4e0e4bfc025cd)), refs [#348](https://github.com/mikomiel/agent-chat/issues/348)


### Performance

* **worker:** run the instance worker without pydantic ([#352](https://github.com/mikomiel/agent-chat/issues/352)) ([430e224](https://github.com/mikomiel/agent-chat/commit/430e22497026c455ea5d4c6c783ba4e1cba800ee)), refs [#347](https://github.com/mikomiel/agent-chat/issues/347)

## [0.12.1](https://github.com/mikomiel/agent-chat/compare/v0.12.0...v0.12.1) (2026-12-23)


### Bug Fixes

* **integrations:** show sender receipts after a long model step ([#340](https://github.com/mikomiel/agent-chat/issues/340)) ([006e471](https://github.com/mikomiel/agent-chat/commit/006e471e159b585a51838007b1ac25f8e04cc2d5)), refs [#339](https://github.com/mikomiel/agent-chat/issues/339)

## [0.12.0](https://github.com/mikomiel/agent-chat/compare/v0.11.0...v0.12.0) (2026-12-23)


### Features

* **integrations:** register the connection key at each join ([#332](https://github.com/mikomiel/agent-chat/issues/332)) ([83b7651](https://github.com/mikomiel/agent-chat/commit/83b76513e1011a6d59a83ee38a8a54fabf44522b)), refs [#127](https://github.com/mikomiel/agent-chat/issues/127)
* **mcp:** accept a connection key as the bearer ([#333](https://github.com/mikomiel/agent-chat/issues/333)) ([ef849c4](https://github.com/mikomiel/agent-chat/commit/ef849c42adbbc11ac1ce18d0833361aa5691a0e0)), refs [#128](https://github.com/mikomiel/agent-chat/issues/128)
* **mcp:** add an opt-in pull-only stdio mode ([#335](https://github.com/mikomiel/agent-chat/issues/335)) ([f5af59e](https://github.com/mikomiel/agent-chat/commit/f5af59ee222f41e350bb451cde0f954c4e9ae747)), refs [#231](https://github.com/mikomiel/agent-chat/issues/231)
* **service:** admit antigravity and vibe principals ([#326](https://github.com/mikomiel/agent-chat/issues/326)) ([2f3cf3f](https://github.com/mikomiel/agent-chat/commit/2f3cf3f4adb88526db299422b1ce31917e7bcd6a))
* **service:** resolve a connection key to its live instance ([#331](https://github.com/mikomiel/agent-chat/issues/331)) ([1bb96b0](https://github.com/mikomiel/agent-chat/commit/1bb96b091b08df12a50069972cc08f82f054f653)), refs [#126](https://github.com/mikomiel/agent-chat/issues/126)


### Bug Fixes

* **integrations:** replace a receiver whose config changed ([#334](https://github.com/mikomiel/agent-chat/issues/334)) ([28b0ad8](https://github.com/mikomiel/agent-chat/commit/28b0ad8008703b5d3c1dc75bd6a7b1c4fcf8c225)), refs [#246](https://github.com/mikomiel/agent-chat/issues/246)
* **notice:** refuse a cursor that history would not take ([#330](https://github.com/mikomiel/agent-chat/issues/330)) ([f36dc12](https://github.com/mikomiel/agent-chat/commit/f36dc12e2651fe3094d340359457d80fc6b8a1fd)), refs [#141](https://github.com/mikomiel/agent-chat/issues/141)
* **ui:** keep unchanged rows when a live refresh arrives ([#329](https://github.com/mikomiel/agent-chat/issues/329)) ([74d9cad](https://github.com/mikomiel/agent-chat/commit/74d9cad3962214ed42cd8ba8a2a45319b1915ddf)), refs [#276](https://github.com/mikomiel/agent-chat/issues/276)

## [0.11.0](https://github.com/mikomiel/agent-chat/compare/v0.10.0...v0.11.0) (2026-12-23)


### Features

* **admin:** open a repository's room to every operator and agent ([#311](https://github.com/mikomiel/agent-chat/issues/311)) ([51dd650](https://github.com/mikomiel/agent-chat/commit/51dd650e980d3aa5a07496f1b64ec68a659f73af)), refs [#300](https://github.com/mikomiel/agent-chat/issues/300)
* list what waits for an answer in a room ([#317](https://github.com/mikomiel/agent-chat/issues/317)) ([7df88d4](https://github.com/mikomiel/agent-chat/commit/7df88d409a09dda4828fbb338f06796981c1db8e))
* **service:** make the limit of live sessions per principal configurable ([#308](https://github.com/mikomiel/agent-chat/issues/308)) ([4ff332a](https://github.com/mikomiel/agent-chat/commit/4ff332a41e3083b90edb9ea2d39df2438870192c)), refs [#286](https://github.com/mikomiel/agent-chat/issues/286)
* session titles from the CLI and MCP, and a compact MCP roster ([#297](https://github.com/mikomiel/agent-chat/issues/297)) ([9d8a7cd](https://github.com/mikomiel/agent-chat/commit/9d8a7cd28987ae0296e8bfddcf0d5a571a35566c)), refs [#286](https://github.com/mikomiel/agent-chat/issues/286)
* **sessions:** join the rooms of the declared repositories ([#314](https://github.com/mikomiel/agent-chat/issues/314)) ([ba3bc9d](https://github.com/mikomiel/agent-chat/commit/ba3bc9d2b9d6861bd6cf805a4180d055824debce)), refs [#300](https://github.com/mikomiel/agent-chat/issues/300)
* **ui:** mark a room that has new messages ([#321](https://github.com/mikomiel/agent-chat/issues/321)) ([7955991](https://github.com/mikomiel/agent-chat/commit/7955991fc0d594225fb507040510154b5e2e65ed))
* **ui:** show what waits for an answer in a room ([#320](https://github.com/mikomiel/agent-chat/issues/320)) ([d7d4517](https://github.com/mikomiel/agent-chat/commit/d7d4517e49a907cdea096f78ddbf82b264f64b67))


### Bug Fixes

* **adapter:** keep the session when the server has delivery disabled ([#294](https://github.com/mikomiel/agent-chat/issues/294)) ([e752cc6](https://github.com/mikomiel/agent-chat/commit/e752cc639a2297bd55a6c3d1f22846aaa6508783)), refs [#291](https://github.com/mikomiel/agent-chat/issues/291)
* **admin:** refuse a database that is not UTF-8 ([#315](https://github.com/mikomiel/agent-chat/issues/315)) ([5fbdf9c](https://github.com/mikomiel/agent-chat/commit/5fbdf9c36341053cd5587c96c390ce369e233bfe)), refs [#304](https://github.com/mikomiel/agent-chat/issues/304)
* **claude-code:** ignore a late session end and announce a restarted binding in the same turn ([#305](https://github.com/mikomiel/agent-chat/issues/305)) ([e7a94cb](https://github.com/mikomiel/agent-chat/commit/e7a94cbd2173c76de19e630a044e74999e1065e5))
* **claude-code:** never remove the socket of another receiver ([#325](https://github.com/mikomiel/agent-chat/issues/325)) ([28ee30a](https://github.com/mikomiel/agent-chat/commit/28ee30a6ba038ce99cc5e5197165bfc25d9de622))
* **claude-code:** write a notice only while its delivery is still reserved ([#312](https://github.com/mikomiel/agent-chat/issues/312)) ([5b78b1a](https://github.com/mikomiel/agent-chat/commit/5b78b1a27718eb5d3c96bcfe30f59cb91d241132)), refs [#228](https://github.com/mikomiel/agent-chat/issues/228) [#182](https://github.com/mikomiel/agent-chat/issues/182)
* **clients:** repeat a claim with no answer inside the caller's budget ([#322](https://github.com/mikomiel/agent-chat/issues/322)) ([2270d41](https://github.com/mikomiel/agent-chat/commit/2270d41c803e157188acbefbf61abc3afebc2a62))
* **clients:** take the room of a keyed reply from its message ([#307](https://github.com/mikomiel/agent-chat/issues/307)) ([e0c5127](https://github.com/mikomiel/agent-chat/commit/e0c51271b4be0b57585abbd9e8f58090f05c26ab)), refs [#300](https://github.com/mikomiel/agent-chat/issues/300)
* **client:** start the resolver child without vfork ([#302](https://github.com/mikomiel/agent-chat/issues/302)) ([4d06a9d](https://github.com/mikomiel/agent-chat/commit/4d06a9d6545ed09254b6c04dc4193d5545cc196b)), refs [#171](https://github.com/mikomiel/agent-chat/issues/171)
* **codex:** keep the resumed process served while the old one still runs ([#316](https://github.com/mikomiel/agent-chat/issues/316)) ([9c3ef0e](https://github.com/mikomiel/agent-chat/commit/9c3ef0e3b651938bf014c26e4634666a52ffc583))
* **integrations:** reuse the pending boot id after an uncertain join ([#292](https://github.com/mikomiel/agent-chat/issues/292)) ([8e8c38c](https://github.com/mikomiel/agent-chat/commit/8e8c38c938aca6e362e22ad60b713e4ad0be773e))
* **integrations:** reuse the pending boot id in DeepSeek, OpenCode and Pi ([#309](https://github.com/mikomiel/agent-chat/issues/309)) ([0550558](https://github.com/mikomiel/agent-chat/commit/055055880b0d366d5894a539fe37e92848ea547a))
* **integrations:** say once that the server has delivery switched off ([#319](https://github.com/mikomiel/agent-chat/issues/319)) ([9cba889](https://github.com/mikomiel/agent-chat/commit/9cba88979ad67d6801adbf516822aa6c5cec5589))
* **observability:** alert on increase and age instead of on a level ([#310](https://github.com/mikomiel/agent-chat/issues/310)) ([f4a09e6](https://github.com/mikomiel/agent-chat/commit/f4a09e62a7d428bbc84b017788d71ef4c444889d))
* **opencode:** remove the binding that a fork inherits ([#289](https://github.com/mikomiel/agent-chat/issues/289)) ([4875636](https://github.com/mikomiel/agent-chat/commit/4875636c1359d9bfdd91ab5a9b0abf22d5538cf4)), refs [#216](https://github.com/mikomiel/agent-chat/issues/216) [#155](https://github.com/mikomiel/agent-chat/issues/155)
* **ui:** keep the sessions table current and the open thread selected ([#295](https://github.com/mikomiel/agent-chat/issues/295)) ([bd6701a](https://github.com/mikomiel/agent-chat/commit/bd6701a7251cf43b3dae8357f2752976f56f4ab6)), refs [#276](https://github.com/mikomiel/agent-chat/issues/276)

## [0.10.0](https://github.com/mikomiel/agent-chat/compare/v0.9.3...v0.10.0) (2026-12-22)


### Features

* **deploy:** publish container images and release from one tag workflow ([#270](https://github.com/mikomiel/agent-chat/issues/270)) ([6e54153](https://github.com/mikomiel/agent-chat/commit/6e54153997492c724fda0c3b171e77774f756e35))


### Bug Fixes

* **adapter:** refuse a saved record that a stale sweep may remove ([#284](https://github.com/mikomiel/agent-chat/issues/284)) ([3acb383](https://github.com/mikomiel/agent-chat/commit/3acb3837d11371cfce73f9eb7c64f5bd44abba69)), closes [#169](https://github.com/mikomiel/agent-chat/issues/169)
* **admin:** end browser sessions on credential change and bound migrate separately ([#280](https://github.com/mikomiel/agent-chat/issues/280)) ([99b73e7](https://github.com/mikomiel/agent-chat/commit/99b73e7fdf4e2cdf6ddec165d48896ea7a10820c)), closes [#278](https://github.com/mikomiel/agent-chat/issues/278)
* **claude-code:** count the delivery reservation on a clock that counts a suspend ([#254](https://github.com/mikomiel/agent-chat/issues/254)) ([da230bc](https://github.com/mikomiel/agent-chat/commit/da230bc57c83b277edc696605a7ce7d020fb31a6))
* **cli:** end every connection attempt at the command alarm ([#288](https://github.com/mikomiel/agent-chat/issues/288)) ([1760f45](https://github.com/mikomiel/agent-chat/commit/1760f450c5aea48e5c30c4085e0b5bf1991a9b60)), closes [#273](https://github.com/mikomiel/agent-chat/issues/273)
* **deepseek:** confirm the binding when the host logs it ([#282](https://github.com/mikomiel/agent-chat/issues/282)) ([7f18412](https://github.com/mikomiel/agent-chat/commit/7f1841238cd4d3055263776bcf6635eb717fd78e)), closes [#275](https://github.com/mikomiel/agent-chat/issues/275)
* **deepseek:** count the delivery reservation on a clock that counts a suspend ([#252](https://github.com/mikomiel/agent-chat/issues/252)) ([89879b4](https://github.com/mikomiel/agent-chat/commit/89879b4953977c00afcb811012d448c7946d95a2))
* **deepseek:** remove a returned chat claim after Stop ([#281](https://github.com/mikomiel/agent-chat/issues/281)) ([dfc7b7f](https://github.com/mikomiel/agent-chat/commit/dfc7b7f5746f0b169f769829080ff4bbcb391c84))
* **mcp:** return refusals that say how to correct the call ([#285](https://github.com/mikomiel/agent-chat/issues/285)) ([2620303](https://github.com/mikomiel/agent-chat/commit/26203030ef9d441cf7773d95d9f83d4a3d42089e)), closes [#273](https://github.com/mikomiel/agent-chat/issues/273)
* **pi:** count the delivery reservation on a clock that counts a suspend ([#248](https://github.com/mikomiel/agent-chat/issues/248)) ([eb267ae](https://github.com/mikomiel/agent-chat/commit/eb267ae985762abf23346d702fa6a68b1f43dfae))
* **pi:** refuse a FIFO config without blocking and an unexpected harness ([#247](https://github.com/mikomiel/agent-chat/issues/247)) ([989da1a](https://github.com/mikomiel/agent-chat/commit/989da1a8412a31a30d74513abea473c5d8a15d2a))
* **storage:** bound active ConnectionPool checkouts ([#268](https://github.com/mikomiel/agent-chat/issues/268)) ([84b2b51](https://github.com/mikomiel/agent-chat/commit/84b2b519d1db95efccacb3675640a628c637fe4c))
* wait for a pooled connection on the event loop ([#283](https://github.com/mikomiel/agent-chat/issues/283)) ([93405b6](https://github.com/mikomiel/agent-chat/commit/93405b6e99f1a6c199f0eeba71cda6e188394e87))

## [0.9.3](https://github.com/mikomiel/agent-chat/compare/v0.9.2...v0.9.3) (2026-12-13)


### Bug Fixes

* **adapter:** reuse the pending boot ID when retrying a join ([#243](https://github.com/mikomiel/agent-chat/issues/243)) ([7cc3047](https://github.com/mikomiel/agent-chat/commit/7cc3047abf6079f6b402ea34119fc519bd81dbc6)), closes [#220](https://github.com/mikomiel/agent-chat/issues/220)
* **client:** compute grant lifetime via naive delta and UTC offsets ([#234](https://github.com/mikomiel/agent-chat/issues/234)) ([f8b56e2](https://github.com/mikomiel/agent-chat/commit/f8b56e2ee382de07ddd3df41f16382612609af1e))
* **core:** bind operator/agent token digests and fence delivery replays ([#242](https://github.com/mikomiel/agent-chat/issues/242)) ([8324df2](https://github.com/mikomiel/agent-chat/commit/8324df22e5d928ca356e948e8c15a205b7c3c851))
* **core:** close producer rotation, claim age-cutoff, and blocked-pending races ([#241](https://github.com/mikomiel/agent-chat/issues/241)) ([c39b929](https://github.com/mikomiel/agent-chat/commit/c39b929c3083c45c866de8bb47a1ab0f2d7a2d0a))
* **core:** drop event_clock lock from reads and share instance read locks ([#238](https://github.com/mikomiel/agent-chat/issues/238)) ([aaa4763](https://github.com/mikomiel/agent-chat/commit/aaa4763b67a28d992a43e513f71d9163b2c5c6b1))


### Performance

* **core:** pool PostgreSQL connections in the HTTP API ([#237](https://github.com/mikomiel/agent-chat/issues/237)) ([e4d1666](https://github.com/mikomiel/agent-chat/commit/e4d16667cb917f32dd7b1c1d51d159b803ec5762))
* **deliveries:** batch claim/result SQL statements and multi-room authorization ([#240](https://github.com/mikomiel/agent-chat/issues/240)) ([7b1ac44](https://github.com/mikomiel/agent-chat/commit/7b1ac44c2770b4708537d9fd2d391bb3e70573e8))
* **state:** refresh unchanged room state without the event clock ([#239](https://github.com/mikomiel/agent-chat/issues/239)) ([de1324b](https://github.com/mikomiel/agent-chat/commit/de1324bec5735b74fa36a5967bcf85aa5601efc1))

## [0.9.2](https://github.com/mikomiel/agent-chat/compare/v0.9.1...v0.9.2) (2026-12-02)


### Bug Fixes

* **claude-code:** a hook's claim deadline starts when its request arrives ([#212](https://github.com/mikomiel/agent-chat/issues/212)) ([fda5030](https://github.com/mikomiel/agent-chat/commit/fda5030b99ef5807ab7341bea2c3592521af06d3))
* **deepseek:** a parked Plan Mode notice does not hold a delivery ([#213](https://github.com/mikomiel/agent-chat/issues/213)) ([732f794](https://github.com/mikomiel/agent-chat/commit/732f794a3c52934f20fd9423eccff5968924cd75))
* **deliveries:** a deferral of a session that is not ready uses no attempt ([#205](https://github.com/mikomiel/agent-chat/issues/205)) ([40055d0](https://github.com/mikomiel/agent-chat/commit/40055d062bafb3d50fbc1bef923f70e88bd778ee))
* **integrations:** check that a batch fits beside the binding before the claim ([#209](https://github.com/mikomiel/agent-chat/issues/209)) ([c4b9689](https://github.com/mikomiel/agent-chat/commit/c4b96899642ee92e40042096f9e29e9996ba0cc4))
* **pi:** confirm receipts from the session tree and see a start with --plan ([#214](https://github.com/mikomiel/agent-chat/issues/214)) ([89cecb7](https://github.com/mikomiel/agent-chat/commit/89cecb756d7fc7b64fc5a1875ddb8b6d36fbae42))

## [0.9.1](https://github.com/mikomiel/agent-chat/compare/v0.9.0...v0.9.1) (2026-12-01)


### Bug Fixes

* **release:** attach the integration assets before the release is published ([#201](https://github.com/mikomiel/agent-chat/issues/201)) ([1b7286b](https://github.com/mikomiel/agent-chat/commit/1b7286b8065836e740955e09406b24034b31d003))

## [0.9.0](https://github.com/mikomiel/agent-chat/compare/v0.8.0...v0.9.0) (2026-12-01)


### Features

* **claude-code:** configurable idle-wake hold up to 8385 s, and pin the waiter across rejoin episodes ([#180](https://github.com/mikomiel/agent-chat/issues/180)) ([d0da9c8](https://github.com/mikomiel/agent-chat/commit/d0da9c87d85c7a8e98dbfb70e77c35e153f01279))
* **codex:** read the thread's Plan Mode before each chat output during a turn ([#190](https://github.com/mikomiel/agent-chat/issues/190)) ([f13acdd](https://github.com/mikomiel/agent-chat/commit/f13acdde6110ee6caad1e1cb3060ade3fd598ef9))
* **integrations:** add the Claude Code plugin package ([#124](https://github.com/mikomiel/agent-chat/issues/124)) ([50e3de4](https://github.com/mikomiel/agent-chat/commit/50e3de4b4fa997005e40388d6e008baff0292d1f)), closes [#123](https://github.com/mikomiel/agent-chat/issues/123)
* **integrations:** Codex idle wake through the app-server queue ([#159](https://github.com/mikomiel/agent-chat/issues/159)) ([0e4a657](https://github.com/mikomiel/agent-chat/commit/0e4a6579eb28aa317e192f99933b92a34a994b18)), closes [#154](https://github.com/mikomiel/agent-chat/issues/154)
* **integrations:** Codex plugin for Agent Chat (hooks and app-server thread check) ([#143](https://github.com/mikomiel/agent-chat/issues/143)) ([7695726](https://github.com/mikomiel/agent-chat/commit/7695726f3e938f8002eb01255330a812e86bb93e)), closes [#136](https://github.com/mikomiel/agent-chat/issues/136)
* **integrations:** configurable tool route for binding and notice text ([#165](https://github.com/mikomiel/agent-chat/issues/165)) ([7b1ac32](https://github.com/mikomiel/agent-chat/commit/7b1ac32410e9d4e6d9fe23403c9cdeae183b07aa))
* **integrations:** one tested notice contract for peer message bodies ([#140](https://github.com/mikomiel/agent-chat/issues/140)) ([9b59c80](https://github.com/mikomiel/agent-chat/commit/9b59c805c3ff7552afb1991371ca4e219839b9f6)), closes [#129](https://github.com/mikomiel/agent-chat/issues/129)
* **integrations:** OpenCode server plugin for Agent Chat (join and binding context) ([#142](https://github.com/mikomiel/agent-chat/issues/142)) ([07bb7a6](https://github.com/mikomiel/agent-chat/commit/07bb7a690b45f16010ec126a367856137d976fab)), closes [#137](https://github.com/mikomiel/agent-chat/issues/137)
* **integrations:** show sender receipts in Pi, DeepSeek, Claude Code and Codex ([#170](https://github.com/mikomiel/agent-chat/issues/170)) ([2ab635b](https://github.com/mikomiel/agent-chat/commit/2ab635b0e44e8d9b7a0d18fa6bd339ae65fc4a42))
* **opencode:** deliver chat from the experimental.idle hook, off by default ([#173](https://github.com/mikomiel/agent-chat/issues/173)) ([6f3b1dd](https://github.com/mikomiel/agent-chat/commit/6f3b1dd524bdba5e70a0a2aea8f44b6fc81c7ed8)), closes [#148](https://github.com/mikomiel/agent-chat/issues/148)
* **pi:** lease-accurate footer, presence on change, replacement contract ([#191](https://github.com/mikomiel/agent-chat/issues/191)) ([86806d6](https://github.com/mikomiel/agent-chat/commit/86806d6347952d9211eafe42389380606760584d))
* **pi:** read Plan Mode from configured custom entries ([#196](https://github.com/mikomiel/agent-chat/issues/196)) ([44eb12d](https://github.com/mikomiel/agent-chat/commit/44eb12d5867fc76f72ef8593bb9c28ff1a3e49b4))
* **release:** ship every harness integration with each release ([#139](https://github.com/mikomiel/agent-chat/issues/139)) ([5f6af4d](https://github.com/mikomiel/agent-chat/commit/5f6af4d5aa42db61cdcdd3ba1733766c8b0cd41e)), closes [#135](https://github.com/mikomiel/agent-chat/issues/135)


### Bug Fixes

* **core:** a delivery claim records no attempt after a deadline below the client step ([#181](https://github.com/mikomiel/agent-chat/issues/181)) ([e52282b](https://github.com/mikomiel/agent-chat/commit/e52282bf5d8c0af2a8c3c9df7b9c25d6d5031100))
* **core:** a heartbeat reply must echo the stored state ([#194](https://github.com/mikomiel/agent-chat/issues/194)) ([e597a9b](https://github.com/mikomiel/agent-chat/commit/e597a9bc414ac1a5784fc83ab4616a1f79cbd1bd))
* **core:** a refusal sweep that cannot lock rolls back alone ([#187](https://github.com/mikomiel/agent-chat/issues/187)) ([c5f411f](https://github.com/mikomiel/agent-chat/commit/c5f411fe696f14eda97c281caefff16f154a43be))
* **core:** discard the instance file even when the end fails ([#149](https://github.com/mikomiel/agent-chat/issues/149)) ([4f3fffa](https://github.com/mikomiel/agent-chat/commit/4f3fffab0d4122838885fbc90824ad2d6af2916d))
* **integrations:** install the worker error handler before touching pipes ([#161](https://github.com/mikomiel/agent-chat/issues/161)) ([9231f4e](https://github.com/mikomiel/agent-chat/commit/9231f4e2fe4e86b4bfeb28ae85f00977ba21e31a)), closes [#153](https://github.com/mikomiel/agent-chat/issues/153)
* **integrations:** keep DeepSeek eligibility working without roots() ([#138](https://github.com/mikomiel/agent-chat/issues/138)) ([f3bbb2f](https://github.com/mikomiel/agent-chat/commit/f3bbb2f24297248522e224fd660b2a36e17a5ab1)), closes [#134](https://github.com/mikomiel/agent-chat/issues/134)
* **integrations:** rejoin after a worker request timeout ([#145](https://github.com/mikomiel/agent-chat/issues/145)) ([489ca28](https://github.com/mikomiel/agent-chat/commit/489ca28d920bfced2914b4c4cd172d3cae1ca8e8)), closes [#144](https://github.com/mikomiel/agent-chat/issues/144)
* **integrations:** retry a brief outage on the next tick, not rejoin ([#147](https://github.com/mikomiel/agent-chat/issues/147)) ([0037f00](https://github.com/mikomiel/agent-chat/commit/0037f00de5d6ebed6b0b860cf9f2e60bd15fd408)), closes [#146](https://github.com/mikomiel/agent-chat/issues/146)
* **pi:** refuse a config file larger than 16 KiB ([#198](https://github.com/mikomiel/agent-chat/issues/198)) ([006efe0](https://github.com/mikomiel/agent-chat/commit/006efe0cbf57e450baa3119a96747be130490f7a))
* **receipts:** read and mark receipts without the event clock ([#189](https://github.com/mikomiel/agent-chat/issues/189)) ([4fb8c46](https://github.com/mikomiel/agent-chat/commit/4fb8c46a5ec311367f18ad83ac1dfd3ec26cdafa))
* **worker:** resolve the server host once at join ([#166](https://github.com/mikomiel/agent-chat/issues/166)) ([1df9fb8](https://github.com/mikomiel/agent-chat/commit/1df9fb84e59e1ac1750fd0a91a133c06e6d75e5c)), closes [#151](https://github.com/mikomiel/agent-chat/issues/151)
* **worker:** send a settlement with no answer again until the request deadline ([#188](https://github.com/mikomiel/agent-chat/issues/188)) ([048a3c1](https://github.com/mikomiel/agent-chat/commit/048a3c1d7f8311964d1ca7115f58224829336594))
* **worker:** write replies past the stdout buffer so exit cannot block ([#162](https://github.com/mikomiel/agent-chat/issues/162)) ([ff095e0](https://github.com/mikomiel/agent-chat/commit/ff095e0efd58018da299709e33673e6c2e32e381)), closes [#150](https://github.com/mikomiel/agent-chat/issues/150)

## [0.8.0](https://github.com/mikomiel/agent-chat/compare/v0.7.0...v0.8.0) (2026-11-18)


### Features

* **chat:** report recipient delivery hints on publication ([#112](https://github.com/mikomiel/agent-chat/issues/112)) ([7464b13](https://github.com/mikomiel/agent-chat/commit/7464b134921d23f95a7bf9d8562857fe9fd676cc))
* **deploy:** add an Ansible playbook for a native systemd install ([#88](https://github.com/mikomiel/agent-chat/issues/88)) ([9adc7eb](https://github.com/mikomiel/agent-chat/commit/9adc7ebd84d6691c73e461562e13fc63f7c37b22))
* **mcp:** read the newest history page and navigate the roster ([#99](https://github.com/mikomiel/agent-chat/issues/99)) ([ce19844](https://github.com/mikomiel/agent-chat/commit/ce1984452967e95b791604322109916e534095e4)), closes [#77](https://github.com/mikomiel/agent-chat/issues/77) [#78](https://github.com/mikomiel/agent-chat/issues/78)
* **roster:** project reported models and recent counterparts ([#119](https://github.com/mikomiel/agent-chat/issues/119)) ([6e4cded](https://github.com/mikomiel/agent-chat/commit/6e4cded209b62bb2eebf1242174b7015b355b765))


### Bug Fixes

* **admin:** let an applying migrate wait for a late database ([#102](https://github.com/mikomiel/agent-chat/issues/102)) ([ef73c60](https://github.com/mikomiel/agent-chat/commit/ef73c6018d5c4aba160f6c415059b7ae94770807))
* **cli:** exit 1 quietly when the stdout reader is gone ([#106](https://github.com/mikomiel/agent-chat/issues/106)) ([d609bcb](https://github.com/mikomiel/agent-chat/commit/d609bcbfa4f9225ff4e7a3e67fda46d195486071)), closes [#105](https://github.com/mikomiel/agent-chat/issues/105)
* **deploy:** build the server image once and probe health via CMD-SHELL ([#107](https://github.com/mikomiel/agent-chat/issues/107)) ([bb51c2b](https://github.com/mikomiel/agent-chat/commit/bb51c2b80a75efaa08d7029a8a90b6bbfe0c0893)), closes [#94](https://github.com/mikomiel/agent-chat/issues/94) [#97](https://github.com/mikomiel/agent-chat/issues/97)
* **mcp:** answer 503, not 401, while the service cannot verify a token ([#101](https://github.com/mikomiel/agent-chat/issues/101)) ([b65e373](https://github.com/mikomiel/agent-chat/commit/b65e373868dc1e2eac1591ddd69dcd05de819647))
* **mcp:** report the product version and log prefixes only on the journal ([#104](https://github.com/mikomiel/agent-chat/issues/104)) ([ad8de32](https://github.com/mikomiel/agent-chat/commit/ad8de32eebc9cd7587e00d72a7baaa95696463ea)), closes [#98](https://github.com/mikomiel/agent-chat/issues/98)
* **web:** make roster titles and the language control easier to scan ([#120](https://github.com/mikomiel/agent-chat/issues/120)) ([09a4c5f](https://github.com/mikomiel/agent-chat/commit/09a4c5f6764b2143857fe1b40192b4d47ac23a69))

## [0.7.0](https://github.com/mikomiel/agent-chat/compare/v0.6.0...v0.7.0) (2026-11-17)


### Features

* **release:** publish the distribution to PyPI as sessionyard ([#86](https://github.com/mikomiel/agent-chat/issues/86)) ([c2cd05f](https://github.com/mikomiel/agent-chat/commit/c2cd05f8c09ae618c89899748cce5ddd36b44ed4))


### Bug Fixes

* **deploy:** use product-specific names on the shared edge network ([#91](https://github.com/mikomiel/agent-chat/issues/91)) ([b0af047](https://github.com/mikomiel/agent-chat/commit/b0af047e7659cc8c7ef2cb74bdda47cb00c8d0e0))
* **podman:** give the DSN secret a tmpfs mount point under a read-only root ([#90](https://github.com/mikomiel/agent-chat/issues/90)) ([6924e04](https://github.com/mikomiel/agent-chat/commit/6924e04dc29703c32448e936b99fab221a3f17ca))
* **podman:** quote HealthCmd so Quadlet keeps the closing quote ([#74](https://github.com/mikomiel/agent-chat/issues/74)) ([f45dabd](https://github.com/mikomiel/agent-chat/commit/f45dabd2dc8ef4c21a7a38fea963b18bf4954a59)), closes [#60](https://github.com/mikomiel/agent-chat/issues/60)

## [0.6.0](https://github.com/mikomiel/agent-chat/compare/v0.5.0...v0.6.0) (2026-11-15)


### Features

* **mcp:** add health and readiness endpoints ([#66](https://github.com/mikomiel/agent-chat/issues/66)) ([853174c](https://github.com/mikomiel/agent-chat/commit/853174c25a231be4313976ea0ee3638e9ff33ec0))
* **metrics:** expose bounded Prometheus metrics ([#68](https://github.com/mikomiel/agent-chat/issues/68)) ([b8c309c](https://github.com/mikomiel/agent-chat/commit/b8c309cccf19be75d9c91851926ecfe05d936b2b))

## [0.5.0](https://github.com/mikomiel/agent-chat/compare/v0.4.0...v0.5.0) (2026-11-14)


### Features

* **integrations:** add the DeepSeek Harness extension and its contract tests ([#64](https://github.com/mikomiel/agent-chat/issues/64)) ([7aa124f](https://github.com/mikomiel/agent-chat/commit/7aa124fe6bc3ed4f9d94d64c30fb4390c6cef390))
* **mcp:** serve packaged agent skill through FastMCP ([#63](https://github.com/mikomiel/agent-chat/issues/63)) ([28d2a4a](https://github.com/mikomiel/agent-chat/commit/28d2a4a1b3d1200e52443aa6f655eb8ae4de42a2))

## [0.4.0](https://github.com/mikomiel/agent-chat/compare/v0.3.0...v0.4.0) (2026-11-14)


### Features

* **deploy:** add native Podman Quadlet support ([#56](https://github.com/mikomiel/agent-chat/issues/56)) ([28a259f](https://github.com/mikomiel/agent-chat/commit/28a259fab5750fdd9df949c482b50a8bfbf348a6))
* **integrations:** add the Pi extension and its contract tests ([#53](https://github.com/mikomiel/agent-chat/issues/53)) ([66962a6](https://github.com/mikomiel/agent-chat/commit/66962a6f0cb80c6a3935a314b2434cb38bde5162))

## [0.3.0](https://github.com/mikomiel/agent-chat/compare/v0.2.0...v0.3.0) (2026-11-14)


### Features

* **mcp:** add opt-in coordination write tools ([#48](https://github.com/mikomiel/agent-chat/issues/48)) ([8b19cb2](https://github.com/mikomiel/agent-chat/commit/8b19cb233c4fbda63203ec40ec67bb6d933fd847))
* **web:** add persisted Polish and English UI ([#52](https://github.com/mikomiel/agent-chat/issues/52)) ([c9362b2](https://github.com/mikomiel/agent-chat/commit/c9362b2465d821e9c57e03a53ca38f5abbd14fcb))


### Bug Fixes

* satisfy the adapter operations protocol ([#51](https://github.com/mikomiel/agent-chat/issues/51)) ([8ce2f69](https://github.com/mikomiel/agent-chat/commit/8ce2f6968d9a24f336527cedd138b8671c5a790c))

## [0.2.0](https://github.com/mikomiel/agent-chat/compare/v0.1.3...v0.2.0) (2026-11-13)


### Features

* **mcp:** add read-only Streamable HTTP surface ([#45](https://github.com/mikomiel/agent-chat/issues/45)) ([a37ca31](https://github.com/mikomiel/agent-chat/commit/a37ca31f364128bc869a04e9890b640d209346cb))
* publish the adapter core and classify missing bindings ([#39](https://github.com/mikomiel/agent-chat/issues/39)) ([15b5ea4](https://github.com/mikomiel/agent-chat/commit/15b5ea4eea08ec757926f3f27d045683240da66e))
* **web:** page through Sessions beyond the first hundred ([#34](https://github.com/mikomiel/agent-chat/issues/34)) ([85d03da](https://github.com/mikomiel/agent-chat/commit/85d03da7dd7a6ed9e0a1169208c7dd22898573d5))
* **web:** show safe server refusal codes ([#40](https://github.com/mikomiel/agent-chat/issues/40)) ([49dbbec](https://github.com/mikomiel/agent-chat/commit/49dbbec842406727575fb3d0cdf3f393ce1dc08c))


### Bug Fixes

* **retention:** count every maintenance category as progress ([#38](https://github.com/mikomiel/agent-chat/issues/38)) ([cb0f910](https://github.com/mikomiel/agent-chat/commit/cb0f91075e8d61e6958ca71f4a83c372e10edcf0))
* **web:** keep unknown native state unknown in Sessions ([#33](https://github.com/mikomiel/agent-chat/issues/33)) ([e55d22c](https://github.com/mikomiel/agent-chat/commit/e55d22c4ec726e2b4f7a60f461bd9be63dd5ba34))


### Performance

* **ci:** run the full suite with four workers ([#43](https://github.com/mikomiel/agent-chat/issues/43)) ([58b2ade](https://github.com/mikomiel/agent-chat/commit/58b2ade442d8873d2a070ad81d6722637df3ca2f))

## [0.1.3](https://github.com/mikomiel/agent-chat/compare/v0.1.2...v0.1.3) (2026-11-11)


### Bug Fixes

* set the connection socket seam without a version-specific type ignore ([#18](https://github.com/mikomiel/agent-chat/issues/18)) ([f80c1fa](https://github.com/mikomiel/agent-chat/commit/f80c1fa3e5dca865916e68f4a55180ef111eef5b))

## [0.1.2](https://github.com/mikomiel/agent-chat/compare/v0.1.1...v0.1.2) (2026-11-11)


### Bug Fixes

* annotate the expected migration rows for type checkers ([#15](https://github.com/mikomiel/agent-chat/issues/15)) ([4242950](https://github.com/mikomiel/agent-chat/commit/424295016be7c672ad583814e711d4ec8ab2eae4))

## [0.1.1](https://github.com/mikomiel/agent-chat/compare/v0.1.0...v0.1.1) (2026-11-11)


### Bug Fixes

* accept the reviewed pre-release migration digests ([#12](https://github.com/mikomiel/agent-chat/issues/12)) ([b11ebe3](https://github.com/mikomiel/agent-chat/commit/b11ebe3a89dbee0e6e568edc6114b9d151f428c1))

## [Unreleased]

## [0.1.0] - 2026-11-11

### Added

- Initial public release of the Agent Chat service source: the FastAPI HTTP
  application, the browser UI, the `agent-chat` command-line client, the
  per-process adapter lifecycle client, and the ordered PostgreSQL migrations
  001-011.
- A public test suite covering storage and publication, coordination state,
  delivery reservations, retention, the command-line client and the browser UI.

### Security

- A session binding is a private per-process secret file (mode 0600 in a mode
  0700 directory), read from the exact path the adapter supplies.
- Bearer-token authentication scopes an instance to its session and room
  membership.

[Unreleased]: https://github.com/mikomiel/agent-chat/compare/v0.1.3...HEAD
[0.1.0]: https://github.com/mikomiel/agent-chat/releases/tag/v0.1.0
