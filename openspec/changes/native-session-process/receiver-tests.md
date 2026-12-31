# Tests of the Claude Code receiver in JavaScript and in Go

This list belongs to task 3.4. It names each JavaScript test of `integrations/claude-code/test/`, with the Go test or the shared suite that covers the same behaviour, or the reason why there is none.

- `receiver.TestEnd` is the test `TestEnd` in the Go package `internal/receiver`. `agent-chat-session.` is the package `cmd/agent-chat-session`. Text in parentheses names the case, or what the Go test shows.
- A long JavaScript title ends with `...`. A title with `${...}` stands for each value of its table.
- `receiver-conformance.test.js` and `wait-conformance.test.js` run on the Node program, and on the native one when `AGENT_CHAT_TEST_SESSION` or `AGENT_CHAT_TEST_WAIT` names it. `tests/agent_chat/test_worker_conformance.py` does the same for the worker, with `AGENT_CHAT_WORKER_CMD`.
- The hook stays JavaScript, so its tests need no Go test.

## Whole files

| File | Covered by | Reason if none |
|---|---|---|
| `receiver-conformance.test.js` | The same file, on the native program |  |
| `wait-conformance.test.js` | The same file, on the native program |  |
| `hook.test.js` |  | It tests the hook, which stays JavaScript. The Go waiter has its own tests in internal/wait and runs wait-conformance.test.js. |
| `native-receiver.test.js` |  | It tests which program the JavaScript hook starts. The Go side of the probe is in `agent-chat-session.TestCommands`. |
| `plugin.test.js` |  | It tests the plugin manifest and the hook declarations. The native program does not change them. |
| `wait-launcher.test.js` |  | It tests the shell launcher that selects the native or the Node waiter, not Go code. |

## receiver.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| a session start joins, reports unknown and stopped, and announces the binding | `receiver.TestStartAnnounces`, `receiver.TestBindingText` |  |
| the join notice names the room and the session, and the model context does not | `receiver.TestJoinNamesStayOutOfContext` |  |
| the binding is announced once, then re-announced by every later start event | `receiver.TestBindingIsAnnouncedOnce` |  |
| a binding whose write was not confirmed is announced again | `receiver.TestUnconfirmedBindingIsAnnouncedAgain` |  |
| a start whose announcement is not confirmed leaves the binding to the next tool hook | `receiver.TestUnconfirmedBindingIsAnnouncedAgain` |  |
| after a start whose announcement is not confirmed a hook does not claim a batch that does not fit beside the binding | `receiver.TestBindingAfterCompaction` |  |
| a hook that waits for the candidates while another hook confirms the binding claims the batch whole | `receiver.TestBindingConfirmedDuringPendingRead` |  |
| a receipt that lands after a start reset does not mark the binding announced | `receiver.TestReceiptThatLandsAfterStart` |  |
| a turn that arrived before a start does not mark the binding announced, even when it announces after the start | `receiver.TestTurnThatArrivedBeforeStart` |  |
| a turn that arrives while a start still waits for the join marks the binding announced | `receiver.TestTurnThatArrivedDuringStart` |  |
| a start event does not wait past its budget for a join that is still pending | `receiver.TestStartWaitsForJoinWithinItsBudget` |  |
| a prompt that started the receiver waits for the join, then announces the new binding without a delivery request | `receiver.TestFirstPromptWaitsForJoin`; `receiver.TestFirstPromptLeavesMessagesToTheNextHook` |  |
| a prompt that started the receiver still reports busy when the first heartbeat left before it arrived | `receiver.TestFirstPromptReportsBusy` |  |
| a prompt's wait for the join ends with its patience, and the next hook announces | `receiver.TestPromptWaitEndsWithItsPatience` |  |
| a prompt that found a running receiver does not wait for its join, and a join that fails ends the wait | `receiver.TestTurnDoesNotWaitForJoin`, `receiver.TestFailedJoinEndsThePromptWait` |  |
| a prompt event reports busy and delivers a claimed batch before it settles handed | `receiver.TestTurnDelivers` |  |
| a tool event delivers the same way, with bodies when the config asks for them | `receiver.TestBodies` (frame) |  |
| bodies mode hands the body over inside a nonce frame with its sender and age | `receiver.TestBodies` (frame); `receiver.TestNoticeVectors` |  |
| a body that imitates the frame stays inside it, one prefixed line at a time | `receiver.TestBodies` (imitated frame) |  |
| an unannounced binding and a notice share one output under the 10,000-byte cap | `receiver.TestBindingAndNoticeShareOneOutput` |  |
| a maximum batch with no sizes is claimed whole, cut to fit and still handed over once | `receiver.TestBodies` (without sizes) |  |
| a retry batch is claimed whole even when it cannot be sent uncut | `receiver.TestBodies` (retry) |  |
| a candidate list larger than one notice is estimated to fit is split before the claim, and no claimed plain-text body is cut | `receiver.TestBodies` (split) |  |
| the notice bound leaves room for the delivery line | `receiver.TestNoticeBound` (due false) |  |
| the notice bound leaves room for the announcement and the delivery line | `receiver.TestNoticeBound` (due true) |  |
| a grant the renderer refuses is deferred offline and nothing is written | `receiver.TestBatchThatDoesNotRender` |  |
| a batch that cannot fit even as metadata is deferred and never handed | `receiver.TestBatchThatDoesNotRender` |  |
| a write the hook refused settles failed, never handed | `receiver.TestReceiptOfNotice` (refused) |  |
| a write that failed or went unconfirmed settles uncertain, never handed | `receiver.TestReceiptOfNotice`, `receiver.TestWriteThatFails` |  |
| a hook that goes during the ${request} request is sent nothing, and the batch settles deferred and reaches the next hook | `receiver.TestHookThatLeaves` |  |
| a connection that closes once the notice was written settles uncertain, and the batch is not offered again | `receiver.TestReceiptOfNotice` |  |
| Plan Mode is reported and nothing is claimed | `receiver.TestStateWithoutDelivery`; `receiver.TestStatesOfTurnAndStop` |  |
| a missing or unusable permission mode is unknown and claims nothing | `receiver.TestStatesOfTurnAndStop` (each value); `receiver.TestStateWithoutDelivery` |  |
| a muted session settles deferred and writes nothing | `receiver.TestMute` |  |
| a reservation too short to write inside is uncertain and asks for no status | `receiver.TestShortReservation` |  |
| the reservation clock is the uptime in milliseconds, and on macOS the high-resolution clock | `local.TestSinceIsHostUptime`; `receiver.TestHostClocks` (Linux half; the native receiver is not used on macOS: `agent-chat-session.TestReceiverRefusesThisSystem`) |  |
| by default a receiver counts a reservation on that clock: a suspend that only it shows writes nothing | `receiver.TestHostClocks`, `receiver.TestReservationAcrossSuspend` |  |
| by default a receiver checks the reservation clock against performance.now: one that stands while it runs on is stuck | `receiver.TestHostClocks`, `receiver.TestReservationAcrossSuspend` |  |
| a refused claim writes nothing and settles nothing | `receiver.TestClaimThatIsRefused` |  |
| a hook that is gone before the claim, or has too little time left, claims nothing | `receiver.TestHookThatLeaves`, `receiver.TestTimeOfTurn` |  |
| a slow heartbeat leaves no time for the hook, so no claim starts, and one that leaves time does not stop it | `receiver.TestTimeOfTurn` |  |
| a hook whose heartbeat used up its time announces the binding without claiming | `receiver.TestTimeOfTurn` |  |
| parallel tool events never stack a second claim behind a slow request | `receiver.TestParallelTurns` |  |
| a stop event reports idle and starts no delivery | `receiver.TestStatesOfTurnAndStop`; `receiver.TestStateWithoutDelivery` |  |
| a title from a start or a prompt stays in every later heartbeat, and an unchanged one sends none | `receiver.TestTitle` |  |
| a claim carries the time its consumer has left, and only to a worker that names claim-budget | `receiver.TestClaimBudget` |  |
| an idle waiter wakes the session with an addressed batch, then settles handed | `receiver.TestWake` |  |
| route: on ${toolRoute} a waiter registered before the join succeeded hands a self-contained notice, and the next hook shows the binding | `receiver.TestWakeBeforeTheBindingIsShown` |  |
| an idle waiter in Plan Mode never claims | `receiver.TestStateWithoutDelivery` |  |
| a waiter registered before the stop is reported does not claim until the session is idle | `receiver.TestWaiterBeforeTheStop` |  |
| the next turn event cancels the waiter and ends its polling | `receiver.TestTurnCancelsTheWaiter`; `receiver.TestPollEndsWithTheWaiter` |  |
| a newer waiter replaces the older one | `receiver.TestNewerWaiterReplacesTheOlder` |  |
| a waiter whose hook was killed stops the polling | `receiver.TestWaiterThatLeaves`; `receiver.TestPollEndsWithTheWaiter` |  |
| a wake whose write failed settles uncertain and leaves no waiter | `receiver.TestReceiptOfNotice` |  |
| an idle waiter that goes during the claim request is sent nothing, and the batch reaches the next waiter | `receiver.TestHookThatLeaves` |  |
| a worker refusal that proves the lease gone starts the bounded rejoin and re-announces the binding | `receiver.TestLeaseGoneRejoins` |  |
| a binding retired while the first turn runs is never announced, and the rejoin announces the new one | `receiver.TestRetiredBindingIsNotAnnounced` |  |
| a turn announces nothing when ${label} | `receiver.TestRetiredBindingIsNotAnnounced`; `receiver.TestFailedDeliveryAnnouncesNothing` |  |
| a join conflict is the previous lease and rejoins; any other conflict fails closed | `receiver.TestJoinConflict` |  |
| a session start says that the join waits for a free place, and INSTANCE_LIMIT at a claim starts no rejoin | `receiver.TestNoFreePlace`; `receiver.TestClaimThatIsRefused` |  |
| a refused join latches chat off, and the session start says so once | `receiver.TestRefusedJoinTurnsChatOff` |  |
| a malformed worker answer fails closed once and the hooks fall silent | `receiver.TestFatalFailureTurnsChatOff`; `receiver.TestFailureDuringDelivery` |  |
| an exhausted rejoin budget fails closed instead of retrying forever | `receiver.TestRejoinBudgetEndsTheEpisode` |  |
| brief heartbeat and pending refusals keep the worker and the binding and spend no rejoin budget | `receiver.TestBriefOutage`; `receiver.TestBriefOutageOfPending` |  |
| a brief outage of the status request after a grant settles deferred once, with no rejoin | `receiver.TestBriefOutageOfStatus` |  |
| a thrown worker error on a heartbeat still rejoins, even with a code that a refused reply would not rejoin on | `receiver.TestFailedHeartbeatRejoins` |  |
| the heartbeat repeats on the core cadence | `receiver.TestHeartbeatCadence` |  |
| a session end closes the listener first, ends the worker and exits | `receiver.TestEnd` |  |
| a receiver whose owner is gone and that nothing has contacted ends itself | `receiver.TestReceiverWithoutOwnerEnds` |  |
| a registered waiter counts as contact | `receiver.TestWaiterIsContact` |  |
| an idle session ends its instance at the limit, and heartbeats and waiter polls do not extend the time | `receiver.TestIdleSessionIsReleased` |  |
| an idle wake that was handed over restarts the idle time, because it starts a turn | `receiver.TestWakeRestartsTheIdleTime` |  |
| a session is released after 12 hours by default, and never with 0 | `receiver.TestIdleSessionIsReleased`; `local.TestConfigValues` |  |
| a start, a turn and a stop each restart the idle time, and a turn that sends no more events is released | `receiver.TestHooksRestartTheIdleTime` |  |
| an open claim blocks the release until it is settled | `receiver.TestOpenAttemptBlocksTheRelease` |  |
| a session whose chat is latched off is not released: a new receiver would forget the latch | `receiver.TestReceiverThatIsOffIsNotReleased` |  |
| a session resumed by a new Claude Code process hands the owner watch to it | `receiver.TestResumeMovesTheOwner` |  |
| a late session end from a replaced owner leaves the receiver to the new one, after ${between} | `receiver.TestLateEndOfReplacedProcess` |  |
| an end that names no owner still ends the receiver after a resume: an older hook sends none | `receiver.TestEndWithoutOwner` |  |
| a late session end does not count as contact: the quiet window runs from the last real one | `receiver.TestLateEndIsNoContact` |  |
| an end that comes after its Claude Code process is gone ends the receiver, whatever parent the hook names | `receiver.TestEndAfterTheOwnerIsGone` |  |
| a turn adopts its process when the watched owner is gone, so a resume whose start was missed keeps its receiver | `receiver.TestTurnAdoptsItsProcess` |  |
| an owner hint that is not a live process never displaces the owner being watched | `receiver.TestHintThatDoesNotRun` |  |
| an owner whose pid another process now holds is gone, and the receiver ends after the quiet window | `receiver.TestPidThatAnotherProcessTook` |  |
| an adopted owner is followed by its start time as well as its pid | `receiver.TestPidThatAnotherProcessTook` |  |
| a live owner is never mistaken for a reused pid, even when its start time cannot be read | `receiver.TestPidThatAnotherProcessTook` |  |
| the start time is field 22 of /proc stat, counted after the last parenthesis | `receiver.TestStartTimeIn` |  |
| the real reader returns this process's start time on Linux, and nothing for a pid nobody holds | `receiver.TestOwnStartTime` |  |
| an unknown operation is refused without touching the worker | `receiver.TestUnknownOperation` |  |
| a worker request that outlives its deadline takes the rejoin path through the real worker | `receiver.TestFailedHeartbeatRejoins` (the outcome; the Node pipe to a child worker has no Go counterpart) |  |
| a spawn that makes no pipes latches chat off, and the receiver's end settles | `receiver.TestWorkerThatDoesNotStart` (the outcome; Go starts no child) |  |
| route: with ${label} the announced binding is the route lines before toolRoute plus the receipts sentence, byte for byte | `receiver.TestBindingText`; `receiver.TestRouteParity` |  |
| route: toolRoute mcp announces the mcp lines and no CLI instruction | `receiver.TestBindingText`; `receiver.TestRouteParity` |  |
| route: toolRoute mcp-with-cli-fallback announces the mcp lines, the CLI only if MCP is unavailable, and the retry rule | `receiver.TestBindingText`; `receiver.TestRouteParity` |  |
| route: every route's widest binding fits MAX_BINDING_BYTES | `receiver.TestRoomForPaths` |  |
| route: each route leaves the documented room for interpreter and state paths; one byte more refuses with CHAT_BINDING_TOO_LONG | `receiver.TestRoomForPaths` |  |
| route: the room for the paths does not depend on how the state directory is spelled in the config | `local.TestStateDirectory`; `receiver.TestRun` (run resolves the directory before the receiver measures it) |  |
| a receiver that refused at start tells the first hook once, answers a waiter and a later hook with the bare refusal, and sends nothing | `receiver.TestReceiverThatIsOffFromTheStart` |  |
| a join whose own binding does not fit, or lacks a field, is ended at once and says so | `receiver.TestJoinWithoutUsableBinding` |  |
| a waiter that registered before a join whose binding does not fit is cancelled with the refusal | `receiver.TestJoinWithoutUsableBinding` |  |
| route: on ${toolRoute} a retry batch that fits beside the new binding goes out with it | `receiver.TestBatchBesideBinding` |  |
| route: on ${toolRoute} a retry batch on its last attempt that fit beside the binding before #130 is handed with that binding, not deferred | `receiver.TestBatchBesideBinding` |  |
| route: on ${toolRoute} ${mode} that cannot fit beside the new binding is not claimed; the next hook claims it once and hands it | `receiver.TestBatchBesideBinding` |  |
| route: on ${toolRoute} ${mode} stays unclaimed at the next hook when the binding write was not confirmed | `receiver.TestBatchBesideBinding` |  |
| route: on ${toolRoute} ${mode} that fits only beside the binding without the receipts sentence is claimed and handed with it | `receiver.TestBatchBesideBinding` (fits without the receipts sentence) |  |
| route: a rejoin on ${toolRoute} announces the new instance_file, the supersede sentence and bind again, never the old file | `receiver.TestLeaseGoneRejoins` |  |
| route: a notice on ${toolRoute} carries the route's lines, and its bind line for a changed instance_file | `receiver.TestRouteOfNotice` |  |
| route: on ${toolRoute} an unannounced binding and a notice of sixteen big bodies share one output under the cap | `receiver.TestBindingAndNoticeShareOneOutput` |  |
| a server with delivery switched off is named to the user once, and a message is delivered after it is turned on | `receiver.TestDeliveryOff` |  |
| a start or a turn with another setup retires the receiver, and a turn of a replaced process or without a digest does not | `receiver.TestOtherSetupRetires` |  |
| another setup during a delivery leaves the receiver to settle it, and the next hook retires the receiver | `receiver.TestSetupChangesDuringDelivery`; `receiver.TestOtherSetupDuringDelivery` |  |
| a turn of a replaced process with another setup gets no message, no binding and changes nothing | `receiver.TestReplacedProcessGetsNoMessage` |  |
| a stop and a wait of a replaced process with another setup change nothing, and the waiter of the watched one gets the message | `receiver.TestStopAndWaitOfReplacedProcess`; `receiver.TestReplacedProcessGetsNoMessage` |  |
| a stop and a wait of a replaced process with a matching setup change nothing while the watched owner runs | `receiver.TestStopAndWaitOfReplacedProcess`; `receiver.TestReplacedProcessGetsNoMessage` |  |
| a non-owner stop marks that pid so a delayed resume wait leaves plan mode and the waiter intact | `receiver.TestStopAndWaitOfReplacedProcess` |  |
| a waiter of a process with another setup ends when the first process takes the session back | `receiver.TestWaiterEndsWhenTheFirstProcessComesBack`; `receiver.TestReplacedProcessGetsNoMessage` |  |
| a stop and a wait of the watched process with a changed config go on with the setup of its turn | `receiver.TestStopAndWaitWithAChangedConfig`; `receiver.TestReplacedProcessGetsNoMessage` |  |
| a ${op} with another setup during a poll gets nothing of the old one, and the poll claims nothing | `receiver.TestSetupChangesDuringDelivery` |  |
| a resume wait ${order} the start claims a pending message and hands it to the waiter | `receiver.TestResumeDelivers`; `receiver.TestResumeIsIdle` |  |
| a resume wait that arrives before the join reports idle with the join and then claims | `receiver.TestResumeDelivers`; `receiver.TestResumeIsIdle` |  |
| a resume wait in a process that had a turn changes no state and claims nothing | `receiver.TestResumeAfterATurn`; `receiver.TestResumeDelivers` |  |
| a resume wait leaves in place the waiter that a Stop of the same process registered | `receiver.TestResumeAfterATurn` |  |
| a resume wait that names Plan Mode claims nothing | `receiver.TestStateWithoutDelivery`; `receiver.TestResumeIsIdle` |  |
| a receiver from before the resume follows the new process when ${first} arrives first | `receiver.TestResumeInANewProcess`; `receiver.TestResumeDelivers` |  |
| a prompt ends the resume waiter | `receiver.TestTurnCancelsTheWaiter` |  |
| a prompt during a poll of the resume waiter lets the first Stop register its own | `receiver.TestWaiterDuringDelivery` |  |
| a resume wait with another setup replaces the receiver, as a start does | `receiver.TestResumeWithOtherSetup` |  |
| a receiver with another setup tells both hooks of a resume that it is retired; ${first} arrives first | `receiver.TestRetiredReceiverTellsEachHook` |  |
| a resume wait during a poll of the old waiter, whose process ${process}, gets the message; ${first} arrives first | `receiver.TestResumeDelivers` |  |
| a batch that the old waiter is claiming at the resume is not written to it, and the new waiter gets it | `receiver.TestResumeDelivers` |  |
| a write to the old waiter that is confirmed after the resume does not mark the new process busy | `receiver.TestWaiterDuringDelivery` |  |
| a resume wait with another setup during ${sequence} replaces the receiver when it ends | `receiver.TestSetupChangesDuringDelivery`; `receiver.TestResumeWithOtherSetupDuringDelivery` |  |
| a prompt during that sequence ends the held resume wait, so that no next receiver takes the busy process as idle | `receiver.TestSetupChangesDuringDelivery` |  |

## receiver-episode.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| a waiter armed before an episode stays registered through the back-off and wakes after the join, naming the new boot id | `receiver.TestWakeAfterRejoin`; `receiver.TestWaiterStaysDuringAnEpisode` |  |
| a waiter armed during a lease-lost episode wakes after the join | `receiver.TestWakeAfterRejoin` |  |
| a waiter that is gone mid-episode because ${how} causes no claim after the join | `receiver.TestWakeAfterRejoin` |  |
| an episode that spends the rejoin budget sends disabled to a registered waiter and claims nothing afterwards | `receiver.TestRejoinBudgetEndsTheEpisode` |  |
| an episode that outlives its window sends disabled to a registered waiter and claims nothing afterwards | `receiver.TestRejoinWindowEndsTheEpisode` |  |
| a rejoin that starts just before the episode window ends and completes after it joins, and a registered waiter wakes | `receiver.TestRejoinThatEndsAfterTheWindow`; `receiver.TestWakeAfterTheWindow` |  |
| a waiter whose connection closes mid-hold exits 0 at once, with no output and no receipt | `wait.TestLeavesWithoutReply` (connection closes) |  |
| a waiter that leaves after the claim but before the notice is written defers the batch, and ${later} can claim it again | `receiver.TestHookThatLeaves` |  |
| a waiter that closes while the claim is in flight settles the batch deferred without a status call, and a later turn claims it again | `receiver.TestHookThatLeaves` |  |
| ${branch} and the waiter's link is ${link}: the batch settles ${expected.outcome}, with no write attempted | `receiver.TestShortReservation` |  |
| a poll that nothing disturbs looks at the budget four times and writes the notice | `receiver.TestReservationAcrossSuspend` |  |
| a suspend of 35 s before look ${look} at the budget writes nothing | `receiver.TestReservationAcrossSuspend` |  |
| a suspend of 35 s before look 4, the wait for the receipt, leaves that wait no time | `receiver.TestWriteBy` |  |
| a suspend during the claim call counts: the baseline is read before the claim is sent | `receiver.TestReservationAcrossSuspend` |  |
| a wall clock stepped 35 s while the status call runs changes nothing: the notice is written | `receiver.TestReservationAcrossSuspend` |  |
| a suspend that a wall clock set back hides in the same call still spends the reservation: nothing is written | `receiver.TestReservationAcrossSuspend` |  |
| a reservation clock that stands while the monotonic clock runs on is stuck: nothing is written | `receiver.TestReservationAcrossSuspend` |  |
| a delivery names the end of the wait for its receipt, on the reservation clock | `receiver.TestWriteBy` |  |
| a waiter whose hold ends while ${where} and whose close is not yet observed gets no write, and a later claim gets the batch | `receiver.TestHoldOfWaiter` |  |
| a write that was attempted to a waiter with hold left and never confirmed still settles uncertain | `receiver.TestReceiptOfNotice` |  |
| a wait frame that is handled late does not extend the hold: no claim for a hook that is about to leave | `receiver.TestHoldOfWaiter` |  |
| a waiter with exactly or less than the floor left at the poll claims or starts no claim (hold_ms ${holdMs}) | `receiver.TestHoldOfWaiter` |  |
| a pending read of ${pendingMs} ms that leaves exactly or less than the floor is followed by a claim or by none | `receiver.TestHoldOfWaiter` |  |
| a wall-clock step back while the hold runs out does not hide that the waiter is gone: no write, and a later claim gets the batch | `receiver.TestHoldOfWaiter` |  |
| a wait with hold_ms ${String(holdMs)} is treated as no known deadline: the write happens as before | `receiver.TestHoldOfWaiter` |  |

## receiver-receipts.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| the first poll waits one cadence from the start, and a poll is made after the reply of a busy event | `receiver.TestReceiptsCadence` |  |
| a poll is made only while a turn runs: not in Plan Mode, not before a turn event, not after a stop | `receiver.TestReceiptsCadence` |  |
| an event that cannot poll does not use up the cadence: the first busy event after it makes the poll that was due | `receiver.TestReceiptsCadence` |  |
| at most one poll every five seconds, however many events arrive | `receiver.TestReceiptsCadence` |  |
| the event after a poll carries the notice alone, with the shared renderer's text, once | `receiver.TestReceiptsAreShownOnceAndMarked`; `receiver.TestReceiptVectors` |  |
| ten rows at most are shown at a time, oldest first, and the rest follow | `receiver.TestReceiptsAreShownOnceAndMarked` |  |
| receipts are held, not staged and not tracked, while ${name} | `receiver.TestReceiptsHeldWithoutClearMute` |  |
| a row that fails the notice's checks is never shown, and an answer that is not a list shows nothing | `receiver.TestReceiptsThatAreNotValid` |  |
| a notice is shown only by an event that has nothing else to carry: never in a delivery or an announcement | `receiver.TestReceiptsWaitForReplyWithoutText` |  |
| a Stop event replies with nothing but its acknowledgement and drops the staged notice; the waiter never carries one | `receiver.TestReceiptsWaitForReplyWithoutText` |  |
| Plan Mode holds a staged notice: it is shown only by an event of a running turn | `receiver.TestReceiptsWaitForReplyWithoutText` |  |
| (two tests) two events at once: the notice goes to one of them, and is marked once | `receiver.TestReceiptsGoToOneHook` |  |
| only a notice the hook confirmed written is marked, at once, and with exactly the ids shown | `receiver.TestReceiptsAreShownOnceAndMarked` |  |
| the notice that delivery is switched off goes to the user with a staged receipts notice, which is confirmed as usual | `receiver.TestReceiptsAreShownOnceAndMarked` |  |
| no poll is made while a notice is out and unconfirmed, and polling resumes once it is confirmed | `receiver.TestReceiptsGoToOneHook` |  |
| a poll while a notice waits replaces it with what the feed offers now: no row is lost and none is shown twice | `receiver.TestReceiptsRefresh` |  |
| a staged notice is not handed while chat is down, and is shown and marked through the new instance after the rejoin | `receiver.TestReceiptsAfterRejoin` |  |
| ${name} is not a confirmation: nothing is marked, and the same rows are offered again | `receiver.TestUnconfirmedReceiptsAreOfferedAgain` |  |
| a mark that did not land keeps its ids and is sent again at the next pass; a row is not shown twice | `receiver.TestMarkIsRepeated` |  |
| a request invalid error on a mark is held and the mark is retried | `receiver.TestMarkIsRepeated` (with a double) | The worker in Go never gives this error: see "a request the worker cannot take" below. |
| a ${code} refusal of either receipts operation changes nothing else: heartbeat, claim and settle run and chat stays on | `receiver.TestRefusedReceiptsChangeNothing` |  |
| a thrown transport error on a poll takes the rejoin path, like any request | `receiver.TestFailedReceiptsRequest` |  |
| a thrown transport error on a mark takes the rejoin path, like any request | `receiver.TestFailedReceiptsRequest` |  |
| a fault inside the receipts pass is held: it never reaches the rejoin path or disables chat | `receiver.TestFailedReceiptsRequest` |  |
| an answer that arrives after the turn ended is not staged, and the next turn does not inherit it | `receiver.TestHooksBehindCancelledReceipts` |  |
| after a rejoin the unmarked ids are marked through the new instance, and only through it | `receiver.TestReceiptsAfterRejoin` |  |
| a hook that arrives while a poll is in flight ends the poll and delivers at once: it waits for nothing and skips nothing | `receiver.TestReceiptsRequestGivesWay` |  |
| no receipts request is made once chat is disabled | `receiver.TestFailedReceiptsRequest` |  |
| isolation (${toolRoute}): deliveries, announcements and their requests are byte-identical with receipts pending and with none | `receiver.TestReceiptsChangeNothingElse` |  |
| isolation: hostile receipts answers change no delivery either | `receiver.TestReceiptsChangeNothingElse` |  |
| isolation: no receipts request sits between a claim and its settle | `receiver.TestReceiptsChangeNothingElse` |  |
| a notice is dropped at output when a later answer says muted: nothing is shown or marked, the hook is still answered, and the row comes ... | `receiver.TestMuteAfterThePoll` |  |
| a notice is dropped at output when a later status answer carries no muted flag: nothing is shown or marked, and the row comes back | `receiver.TestMuteAfterThePoll` |  |
| a notice whose refreshes are refused is shown only at most two cadences after the poll that staged it; an older one is dropped and offered again | `receiver.TestAgeOfReceipts` |  |
| a notice is as old as the request that asked for it: an answer read after a suspend is not fresher than its request | `receiver.TestAgeOfReceipts` |  |
| events ${seconds} s apart: the next event shows the receipt, once, and nothing is asked while no notice waits | `receiver.TestReceiptsRefresh` |  |
| a refresh that finds the session muted, or no row, drops the staged notice; the rows are shown once a later poll offers them | `receiver.TestReceiptsRefresh` |  |
| a refresh in flight gives way to a heartbeat and to a hook's delivery, and the notice it would replace stays | `receiver.TestReceiptsRefresh` |  |
| a refresh answered while a hook writes the notice, or after its receipt, changes nothing: shown once, marked once | `receiver.TestReceiptsRefresh` |  |
| a pass with a mark waiting sends no feed request: the mark takes it, and the feed waits for the next cadence | `receiver.TestMarkIsRepeated` |  |
| a feed request is due one cadence after the write of the last one, not after the queuing of its pass: a heartbeat holds the queue | `receiver.TestReceiptsCadenceBehindHeartbeat` |  |
| a pass that sends nothing uses up no cadence: it gave way to a Stop queued behind it, and the next prompt polls at once | `receiver.TestReceiptsPassGivesWay` |  |
| a heartbeat that falls due while a poll is in flight ends the poll and is sent at once | `receiver.TestReceiptsRequestGivesWay` |  |
| a Stop's state report ends a poll in flight: the Stop answers at once, and the next prompt delivers | `receiver.TestReceiptsRequestGivesWay` |  |
| a worker that holds every receipts read until it is cancelled delays no hook: each hook ends the read it finds and delivers | `receiver.TestReceiptsRequestGivesWay` |  |
| a heartbeat queued behind a poll does not make a hook skip its claim: the delivery queues behind it, and is made | `receiver.TestHooksBehindCancelledReceipts` |  |
| a claim sequence queued behind a poll counts at once: a second hook returns without waiting behind that delivery | `receiver.TestHooksBehindCancelledReceipts` |  |
| a hook's state report queued behind a mark is counted at once: the first hook claims, and a second one that goes away loses nothing | `receiver.TestHooksBehindCancelledReceipts` |  |
| a read that the worker answers for real after the turn ended is not staged, although the Stop asked it to end; the Stop does not wait for it | `receiver.TestHooksBehindCancelledReceipts` |  |
| a pass at the head of the queue sends nothing when a counted sequence is queued behind it, and else sends its request | `receiver.TestReceiptsPassGivesWay` |  |
| a mark that a delivery ended keeps its ids, and the next pass sends it again | `receiver.TestReceiptsRequestGivesWay` |  |
| a session whose requests never overlap a receipts request cancels nothing | `receiver.TestReceiptsChangeNothingElse` |  |
| a worker whose join reply has ${name} is sent no receipts request at all: no poll, no mark, no cancel | `receiver.TestWorkerWithoutReceiptsCancel`; `receiver.TestCapabilities` |  |
| a worker that names the capability among others is asked for receipts | `receiver.TestReceiptsCadence` (its worker names another capability too) |  |
| the capability is the join reply's of the worker that serves: a worker that rejoined without it is asked for no receipts | `receiver.TestReceiptsAfterRejoin` |  |
| a notice staged before a rejoin is released with the retired worker (capable and not capable) | `receiver.TestReceiptsAfterRejoin` |  |
| wire order: a ${event} hook that ends a poll in flight sends a pending first, and its claim after it | `receiver.TestReceiptsRequestGivesWay` |  |
| wire order: a turn event that changes the state ends the poll with its state report first, and the next claim follows a pending | `receiver.TestReceiptsRequestGivesWay` |  |
| wire order: a Stop that ends a poll in flight sends its state report first, and the next prompt claims after a pending | `receiver.TestReceiptsRequestGivesWay` |  |
| wire order: a heartbeat that falls due ends a poll in flight and goes first, and the next claim follows a pending | `receiver.TestReceiptsRequestGivesWay` |  |
| wire order: a hook that ends a mark in flight sends a pending first, and its claim after it | `receiver.TestReceiptsRequestGivesWay` |  |
| wire order: a wake poll that queues behind a read the worker has not yet ended goes after the state report, and claims after a pending | `receiver.TestHooksBehindCancelledReceipts` |  |

## boot.test.js

All tests are in `integrations/shared/boot-suite.mjs`.

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| a join that registered and lost its answer is adopted by the retry, and the first heartbeat goes out at once | `receiver.TestJoinWithoutAnswerIsRepeated`; `receiver.TestStartAnnounces` (the heartbeat after a join) |  |
| a join that failed with ${code} is repeated with its boot id and its token, every time | `receiver.TestBootIdentifiers`; `receiver.TestJoinWithoutAnswerIsRepeated`; `receiver.TestLifecycleParity` (the list of codes) |  |
| a join that finds no free place says so once and has no binding, and the same session joins when a place is free | `receiver.TestNoFreePlace` |  |
| another failure in the same wait does not remove the notice before the session shows it | `receiver.TestNoFreePlaceIsToldAfterAnotherFailure` |  |
| a session that lost its instance and then finds no free place is told again | `receiver.TestNoFreePlace` |  |
| REGISTRATION_LIMIT at a join, and INSTANCE_LIMIT at a heartbeat, start no rejoin | `receiver.TestRejoinBudget` (REGISTRATION_LIMIT); `receiver.TestJoinConflict` (INSTANCE_LIMIT at a heartbeat) |  |
| a retry waits until the worker that used the boot id has closed | `receiver.TestRetryWaitsForTheWorker` |  |
| STALE_INSTANCE drops the boot id: its file goes and the next join uses a new one | `receiver.TestBootIdentifiers` |  |
| any other refusal drops the boot id and removes its file, and no other | `receiver.TestBindingFileOfAnotherSessionStays` (refused join) |  |
| a rejoin episode that runs out drops the boot id when chat latches off | `receiver.TestEndOfEpisodeDropsTheBindingFile` |  |
| a caller that does not wait gets a new boot id, never the one of a process that runs | `receiver.TestStartWhileTheWorkerRuns` |  |
| a boot id whose binding file is gone is not repeated | `receiver.TestBootIdentifiers` (REQUEST_UNCERTAIN without a file) |  |
| a binding file that was replaced is refused by the worker, and only its name is removed | `receiver.TestBindingFileOfAnotherSessionStays` (file that was replaced by a link); `worker.TestPrepareAnswers`; test_worker_conformance.py `test_a_join_refuses_an_unsafe_or_stale_record_and_changes_nothing` (the refusal) |  |
| a confirmed boot id is never repeated, an adopted one included, whatever ends its instance | `receiver.TestAdoptedIdentifierIsNotRepeated` |  |
| a session end during the back-off removes the binding file, and nothing revives the boot id | `receiver.TestBindingFileOfAnotherSessionStays` (session end during the back-off) |  |
| a session end ${when} removes the binding file only after the process has closed | `receiver.TestRetryWaitsForTheWorker` (session ends), `receiver.TestDropOfBindingFile`, `receiver.TestEndDoesNotWaitForeverForTheWorker` |  |
| a worker that dies leaves no binding file, and its sibling's stays (#192) | `receiver.TestBindingFileOfAnotherSessionStays` (worker that ends by itself), `receiver.TestWorkerThatEndsByItself` |  |

## policy.test.js

All tests are in `integrations/shared/policy-suite.mjs`.

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| the rejoin constants match the product core | `receiver.TestNumberParity`, `receiver.TestTextParity` |  |
| a join that keeps meeting ${code} is tried again until the last back-off before the end of the window | `receiver.TestRejoinBackoff`, `receiver.TestRejoinWindow` |  |
| the wait starts at the base, doubles and stays inside the jitter band | `receiver.TestRejoinBackoff` |  |
| the cap bounds a long episode | `receiver.TestRejoinBackoff` |  |
| four completed rejoins inside the window fail the budget | `receiver.TestRejoinBudget` |  |
| an episode that outlives its window fails, including a wait that would cross it | `receiver.TestRejoinWindow` |  |
| check refuses a retry entered after the episode expired | `receiver.TestRejoinWindow` |  |
| the initial join is not a rejoin | `receiver.TestRejoinBudget` |  |
| a completed rejoin leaves the budget once the window has passed | `receiver.TestRejoinBudget` |  |
| a success ends the episode: the next wait starts at the base and the window starts again | `receiver.TestRejoinWindow` |  |
| a non-rejoin refusal fails closed | `receiver.TestRejoinBudget` |  |

## receipts.test.js

All tests are in `integrations/shared/notice-suite.mjs`.

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| lib/receipts.js is a byte-identical copy of integrations/shared/receipts.js |  | Check of JavaScript copies. Go has one copy. |
| the shared receipts state machine uses no import, builtin, global or clock of its own |  | Rule for the JavaScript source only. |
| the constants are the contract's: poll every 5 s, 10 rows, 50 ids a mark, about 200 ids seen | `receiver.TestNumberParity` |  |
| a poll is due when none was made, after POLL_MS, or when the clock went back; never earlier | `receiver.TestReceiptsClock` |  |
| every function returns a new state and leaves its argument alone |  | The Go state changes in place under the lock of the receiver, by design. |
| rows are offered only when the answer says muted is false | `receiver.TestReceiptsOffer`; `receiver.TestReceiptsHeldWithoutClearMute` |  |
| an offer is at most ten rows, oldest first, and skips a row without a lowercase UUID id | `receiver.TestReceiptsOffer` |  |
| a row in flight, shown or marked is not offered again; a released one is | `receiver.TestReceiptsOffer` |  |
| only confirmed output is marked: in flight is not, and confirmed ids are, oldest first | `receiver.TestReceiptsMark` |  |
| a mark that did not land keeps its ids, and one that landed forgets them for the next mark | `receiver.TestReceiptsMark`; `receiver.TestMarkIsRepeated` |  |
| a mark carries at most 50 ids, never an empty list, and never an id that is not confirmed | `receiver.TestReceiptsMark` |  |
| an id never moves back: a late issue does not undo a confirmation or a mark | `receiver.TestReceiptsMark` |  |
| a mark leaves an id whose output was never confirmed alone, so it can still be released and offered again | `receiver.TestReceiptsMark` |  |
| an offer that takes the state past the limit forgets no id that still waits for a mark | `receiver.TestReceiptsLimit` |  |
| the state forgets only marked ids above the seen limit, and offers nothing while the limit is unmarked | `receiver.TestReceiptsLimit` |  |
| a mark answer is a success only with a delivered list and no refusal | `receiver.TestMarkIsRepeated`, `receiver.TestRefusedReceiptsChangeNothing` |  |
| a state that has heard no answer with a mute flag shows nothing | `receiver.TestReceiptsClock` |  |
| an answer with a muted key sets the latest flag, whatever its value; every other answer leaves it | `receiver.TestMuteAfterThePoll`, `receiver.TestReceiptsHeldWithoutClearMute` |  |
| a notice is showable only while the latest flag is false and it is at most two polls old | `receiver.TestReceiptsClock` |  |
| a feed answer, muted or empty too, replaces a staged notice, whose released ids it may offer again | `receiver.TestReceiptsRefresh` |  |
| the latest flag survives a poll, an issue, a confirmation, a release, a mark and a trim, and an offer does not read it | `receiver.TestReceiptsClock`, `receiver.TestReceiptsOffer`; `receiver.TestReceiptsAreShownOnceAndMarked` (the flag is one field that only muteSeen writes) |  |

## reservation.test.js

All tests are in `integrations/shared/notice-suite.mjs`.

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| lib/reservation.js is a byte-identical copy of integrations/shared/reservation.js |  | Check of JavaScript copies. Go has one copy. |
| the shared reservation clock uses no import, builtin, global or clock of its own |  | Rule for the JavaScript source only. |
| the guards' margins are the contract's: 1.5 s of lag, 10 ms of steps, 1 s of whole seconds | `receiver.TestNumberParity` |  |
| the count starts at the baseline, holds no state, and keeps back 10 ms | `receiver.TestReservation` (fine clock) |  |
| a suspend counts: the clock moves while the monotonic one stops | `receiver.TestReservation` (suspend counts) |  |
| the baseline and each look read since, then mono; reserving reads nothing | `receiver.TestReservation`; `receiver.TestReservationAcrossSuspend` (the baseline before the claim; the read order itself is an internal detail) |  |
| a reservation or a reading that is no finite number, or a clock that ran backwards, gives -Infinity | `receiver.TestReservation` |  |
| a clock that stands while the monotonic one runs more than 1.5 s ahead is stuck | `receiver.TestReservation` (largest lag, stuck clock) |  |
| a clock read in whole seconds keeps back 1 s, one in steps keeps back 10 ms | `receiver.TestReservation` (coarse clock) |  |

## notice.test.js

The last tests are in `integrations/shared/notice-suite.mjs`, from "lib/notice.js is a byte-identical copy of integrations/shared/notice.js".

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| the cap is the documented 10,000 characters | `receiver.TestLifecycleParity` |  |
| metadata mode carries ids and cursors, never bodies or senders | `receiver.TestNoticeVectors` (metadata-mode-carries-ids-and-cursors-never-bodies) |  |
| bodies mode frames the body and names the sender in the message header | `receiver.TestNoticeVectors` (session-body) |  |
| an empty batch renders nothing | `receiver.TestNoticeVectors` (empty-batch, metadata-mode-empty-batch) |  |
| a maximum batch has no metadata fallback: every message keeps its frame inside the same whole-notice cap | `receiver.TestBodies` (without sizes) |  |
| bodies share what is left of the bound: one halved cap for every body | `receiver.TestNoticeVectors` (an-even-halving-gives-every-body-the-same-cap) |  |
| a batch whose metadata alone does not fit renders nothing | `receiver.TestNoticeVectors` (metadata-mode-one-byte-over); `receiver.TestBatchThatDoesNotRender` |  |
| the budget is bytes, so multi-byte bodies never push the notice over the cap | `receiver.TestBindingAndNoticeShareOneOutput` (three-byte bodies) |  |
| a smaller bound is honoured, and a bound the notice cannot meet renders nothing | `receiver.TestNoticeVectors` (a-batch-whose-pointers-do-not-fit-is-refused; the NaN bound does not apply, the Go bound is an int) |  |
| a body over the per-body cap is cut and pointed at, never passed on as a full copy | `receiver.TestNoticeVectors` (default-cap-is-4096-bytes) |  |
| lib/notice.js is a byte-identical copy of integrations/shared/notice.js |  | Check of JavaScript copies. Go has one copy, and the parity tests compare it with the shared source. |
| the shared renderer and its copy use no Node-only builtin |  | Rule for the JavaScript source only. |
| a join without both names gives the sentence with the ids | `receiver.TestJoinNotice` |  |
| a join with names gives the room, the session and the title | `receiver.TestJoinNotice` |  |
| a name from a peer stays text on one line and cannot close the quotes of the title | `receiver.TestJoinNotice` (hostile text) |  |
| long names are cut between code points and the widest notice stays under 500 characters | `receiver.TestJoinNotice` (long names, cut between code points) |  |
| the vectors have unique names |  | Check of the shared vector file, not of the renderer. |
| notice vector: ${vector.name} | `receiver.TestNoticeVectors` (two vectors with unpaired surrogates have a stated exception) |  |
| pack vector: ${vector.name} | `receiver.TestPackVectors` |  |
| the escaped ranges are the vector ranges, in order and apart | `receiver.TestEscapedRangesParity` |  |
| each range is escaped at both ends and not beyond them | `receiver.TestNoticeVectors` (code-points-next-to-the-escaped-ranges); `receiver.TestEscapedRangesParity` |  |
| the default body cap is the core's NOTICE_BODY_BYTES | `receiver.TestNumberParity`; `worker.TestWorkerParity` |  |
| a generated nonce has at least 64 bits and is new each time | `receiver.TestNonceIsNew` |  |
| a bad bound, cap or nonce is a caller error |  | Go types exclude these arguments: the bound and the cap are int, and the notice makes its own nonce. |
| a bound that cannot hold the notice gives null | `receiver.TestNoticeVectors` (a-batch-whose-pointers-do-not-fit-is-refused) |  |
| property: peer text never leaves its frame | `receiver.FuzzCutText`, `receiver.TestNoticeVectors` (lines-that-imitate-the-notice-are-prefixed) |  |
| budget: the notice is within the bound and every claimed ID keeps its header | `receiver.TestNoticeVectors` (halving and pointer vectors); `receiver.TestNoticeBound`, `receiver.TestBodies` |  |
| sixteen pointer-only frames fit a bound of eight KiB |  | 8 KiB is the bound of other packages. The bound of this package is covered by `receiver.TestBodies` (without sizes, retry). |
| the worst frame is the widest frame the renderer writes | `receiver.TestFits`, `receiver.TestPackVectors` (one byte short vectors pin the size) |  |
| (two tests) sixteen frames at their widest fit the package bound |  | The Claude Code package passes no noticeBound, so these two tests do not run for it. |
| pack: the reply shapes of instance_client.pending | `receiver.TestPackVectors` |  |
| pack: a pack of several messages renders without cutting text bodies | `receiver.TestBodies` (split) |  |
| the tool routes are the config enum, in the JavaScript and the Python reference alike | `receiver.TestRouteParity`; `local.TestConfigAndConstantParity` |  |
| a route outside the enum is a caller error, and no route means "cli" | `receiver.TestNewNoticesRefuses`; `local.TestConfigValues` |  |
| the cli route's binding and wake text are the text before toolRoute | `receiver.TestRouteParity` (the binding; this package does not use wakeInstructions) |  |
| the mcp binding lines are the issue's text: bind, bind again, the tools, and no CLI | `receiver.TestRouteParity` |  |
| the fallback binding is the mcp bind line, the tools with the CLI only if MCP is unavailable, then the retry rule | `receiver.TestRouteParity` |  |
| ${mode} notice on the mcp route: the MCP lines, no CLI instruction, the same binding and rows | `receiver.TestNoticeVectors` (route-mcp vectors) |  |
| ${mode} notice on the fallback route: the mcp lines, with its own CLI only if MCP is unavailable and the no-replay rule | `receiver.TestNoticeVectors` (route-mcp-with-cli-fallback vectors) |  |
| ${mode} notice: no route's preamble or pointer is longer than the cli route's | `receiver.TestNoticeVectors`, `receiver.TestPackVectors` (the route vectors pin the same text, whose length the JavaScript test compares) |  |
| the wake text of every route is one line with no binding in it |  | wakeInstructions is for other packages. The Claude Code receiver, in Node or Go, does not use it. |
| pack: on every route a pack renders inside the bound it was packed for | `receiver.TestPackVectors` (route vectors), `receiver.TestFits` |  |
| batchFits: without bodies it is the renderer on the widest rows, so yes at the exact bound and no one byte below | `receiver.TestFits` |  |
| batchFits: with bodies it is the lines before the first frame and a worst frame each, exact on cli and never under a real render | `receiver.TestFits`; `receiver.TestBatchBesideBinding` (fails when a frame counts five bytes more) |  |
| batchFits: property: yes means renderNotice returns a notice, for 1 to 16 rows of any valid shape | `receiver.TestFits` (widest rows) |  |
| batchFits: no message never fits, a bound that is not above zero never fits, and a caller error is the renderer's | `receiver.TestFits` (count 0), `receiver.TestNewNoticesRefuses` (Go types exclude the other bad values) |  |
| batchFits: two or more candidates that packCandidates picks fit the bound that it was given | `receiver.TestBodies` (split), `receiver.TestBatchBesideBinding` (examples, not the property) |  |
| the receipt vectors have unique names |  | Check of the shared vector file, not of the renderer. |
| receipt vector: ${vector.name} | `receiver.TestReceiptVectors` |  |
| a receipt notice shows at most ${10} rows, the oldest first | `receiver.TestReceiptVectors` (only the first ten of twelve rows) |  |
| a receipt row is whole or not shown, and the notice never exceeds its budget | `receiver.TestReceiptVectors` (budget vectors) |  |
| no control, bidirectional or invisible character, and no line break, can come from a receipt row | `receiver.TestReceiptVectors` (rows that are not strictly valid are skipped); `receiver.TestTextParity` (the same patterns) |  |
| a bad budget is a caller error, and the other input is not | `receiver.TestReceiptVectors` (no rows, rows that are not a list; the Go budget is an int) |  |
| a receipt notice says it is data, asks for no action and carries no instruction word of a peer | `receiver.TestReceiptVectors` |  |
| the receipts sentence is one short line per route, outside the binding route lines | `receiver.TestRouteParity` |  |

## ipc.test.js

The last tests are in `integrations/shared/ipc-suite.mjs`, from "socket and lock paths are stable per session and stay inside the directory".

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| assertPrivateDirectory resolves canonical paths and rejects unsafe ancestors | `local.TestStateDirectory`, `local.TestStateDirectoryJudgesTheWay` |  |
| connect and connectOrStart refuse sockets under untrusted ancestors | `local.TestTrustedSocket`, `local.TestStateDirectoryJudgesTheWay` (connect of the native waiter; connectOrStart is hook code and stays JavaScript) |  |
| socket and lock paths are stable per session and stay inside the directory | `local.TestSocketPath` |  |
| a directory that leaves no room for a socket name is refused | `local.TestSocketPath` |  |
| only a private directory owned by this user may hold the socket | `local.TestStateDirectory`, `local.TestForeignOwner` |  |
| a socket serves one request per connection and is owner-only | `receiver.TestConversation` |  |
| a handler can read follow-up frames from the same connection | `receiver.TestConversation` |  |
| a client that connected just before the close still gets its reply | `receiver.TestCloseServesBacklog` |  |
| a malformed, non-object or oversized frame ends the connection | `receiver.TestBadPeer`, `receiver.TestFrames` |  |
| a live receiver is never taken over | `receiver.TestListenOverPath` (a live listener) |  |
| a path that is not a socket is never replaced | `receiver.TestListenOverPath` (a file) |  |
| the socket left by a killed receiver is replaced | `receiver.TestListenOverPath` (a dead socket) |  |
| two receivers that start at once on ${found} leave exactly one live listener | `receiver.TestRaceWithNode` |  |
| only a refused connection proves the listener gone: any other probe result is a running receiver | `receiver.TestFullBacklogIsLive`; `receiver.TestRaceWithNode` |  |
| a probe that times out does not remove the socket of a live receiver | `receiver.TestRaceWithNode` |  |
| a receiver that closes after its successor bound the path leaves the successor's socket | `receiver.TestCloseLeavesSuccessor` |  |
| a close that finds the bind lock held leaves the public path and the lock alone, and still closes the listener | `receiver.TestCloseWithoutLock` |  |
| a close takes the bind lock only for its own check and releases it | `receiver.TestCloseStep` |  |
| a listener leaves only its socket in the directory while it runs, and nothing once it is closed | `receiver.TestConversation` |  |
| a lock whose holder line cannot be read counts as held, whatever its age | `receiver.TestBindLock` |  |
| a lock held by a running process is never taken over, however old it is | `receiver.TestBindLock` (a live holder) |  |
| a lock whose holder is gone is taken over at once, and leaves nothing behind | `receiver.TestBindLock` (a dead holder), `receiver.TestCloseStep` |  |
| a retired name left by a killed takeover makes later receivers stand back, and nothing is removed | `receiver.TestRetiredNameStandsBack` |  |
| a pid that now belongs to another process is not the holder: the start time tells them apart | `receiver.TestBindLock` (a pid of another process) |  |
| a contender with an old reading of the lock cannot remove its successor's lock | `receiver.TestRetireWithOldReading` |  |
| a contender that exits without replying, or stays silent, fails its round instead of hanging |  | It tests the helper of the JavaScript suite, not the product. |
| receivers in separate processes that all find the same dead lock and dead socket leave exactly one live listener | `receiver.TestRaceWithNode` |  |
| closing the listener removes the socket so a resumed session can bind another | `receiver.TestConversation`, `receiver.TestCloseLeavesSuccessor` |  |
| a connect to nothing fails with a code the caller can read | `local.TestTrustedSocket` (no socket) |  |
| an existing receiver is used without starting another |  | connectOrStart is hook code. The hook stays JavaScript. |
| a missing receiver is started once and the hook connects to it |  | connectOrStart is hook code. The hook stays JavaScript. |
| concurrent hooks start one receiver between them |  | connectOrStart is hook code. The hook stays JavaScript. |
| a stale start lock is taken over, a fresh one is respected |  | The start lock belongs to the hook. The hook stays JavaScript. |
| a two-chunk oversized line destroys the socket before JSON.parse runs | `receiver.TestFramesStopAtLimit`, `receiver.TestFrames`, `receiver.TestBadPeer` |  |
| a PID-owned start lock ignores wall-clock jumps in both directions |  | The start lock belongs to the hook. The hook stays JavaScript. |
| a stale start lock contender cannot unlink a successor's lock on takeover or exit |  | The start lock belongs to the hook. The hook stays JavaScript. |
| a receiver that never appears ends the wait with a fixed code |  | connectOrStart is hook code. The hook stays JavaScript. |
| an unexpected connect error is not retried as absence |  | connectOrStart is hook code. The hook stays JavaScript. |
| serve measures the private name it binds too, not only the public path, and refuses before it listens | `receiver.TestSocketPathLimit` (private) |  |
| the session socket path is held to the limit: the documented longest directory leaves room for it, one byte more does not | `local.TestSocketPath`; `local.TestConfigAndConstantParity` |  |

## config.test.js

The last tests are in `integrations/shared/config-suite.mjs`, from "the loader reads the documented variable when it is called without arguments".

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| the variable name is the documented one | `local.TestConfigAndConstantParity` |  |
| idleWakeHoldSeconds is optional and takes a positive integer | `local.TestConfigHold` |  |
| any other idleWakeHoldSeconds keeps chat off | `local.TestConfigRefusesContent` |  |
| a literal that JSON parses to a whole number is accepted as that number | `local.TestConfigHold` |  |
| a valid idleWakeHoldSeconds does not open the key set: a misspelled sibling still keeps chat off | `local.TestConfigRefusesContent` (unknown key) |  |
| mcpSessionArgument is optional and takes a boolean, and any other value keeps chat off | `local.TestConfigRefusesContent`, `local.TestSetupHash` |  |
| the loader reads the documented variable when it is called without arguments | `local.TestConfigHold` |  |
| a private complete record is accepted, also when it is read-only | `local.TestConfigHold`; wait-conformance.test.js case 'a config of mode 0400' (native waiter, same loader) |  |
| each optional key some package takes loads here exactly when this package takes it | `local.TestConfigAndConstantParity` |  |
| a record with an unknown key is refused | `local.TestConfigRefusesContent` |  |
| a record with a missing key is refused | `local.TestConfigRequires` |  |
| an empty or non-string required value is refused | `local.TestConfigRequires` |  |
| a relative interpreter or directory is refused | `local.TestConfigRefusesContent` |  |
| a relative or empty config path is refused, though it names a private record from here | `local.TestConfigRefusesPlace` (relative path); `receiver.TestRunRefuses` (empty) |  |
| chat must be enabled explicitly | `local.TestConfigRefusesContent` |  |
| a delegated child and a missing variable stay off | `local.TestConfigRefusesPlace`, `local.TestConfigDelegatedChild` |  |
| a record that its group or anyone else may read, write or run is refused | `local.TestConfigRefusesMode` |  |
| a record that another user owns is refused | `local.TestConfigRefusesOwner` (it needs root, and else it is skipped) |  |
| a symlinked record is refused | `local.TestConfigRefusesPlace` (symlink) |  |
| a record with a second hard link is refused | `local.TestConfigRefusesPlace` (hard link) |  |
| a directory, malformed JSON or JSON that is not an object is refused | `local.TestConfigRefusesContent`; `local.TestConfigRefusesPlace` (FIFO, the same check for a regular file) |  |
| a record that is not valid UTF-8 is refused | `local.TestConfigRefusesContent` |  |
| a record of 16 KiB loads; one byte more is refused, though its first 16 KiB parse | `local.TestConfigHold`, `local.TestConfigRefusesContent` |  |
| locate identity accepts both bigint and numeric dev/ino and rejects mismatched bigint inodes |  | The locate argument and the bigint numbers exist only in config-core.js. The Go loader has no such step. |
| bounded reads reject files that grow past 16 KiB after fstat | `local.TestConfigThatIsLargerAtTheRead` |  |
| a FIFO is refused without blocking | `local.TestConfigRefusesPlace` (FIFO) |  |
| noticeBodies takes a boolean only | `local.TestConfigValues`, `local.TestConfigRefusesContent` |  |
| idleReleaseSeconds takes 0 or a positive integer only | `local.TestConfigValues`, `local.TestConfigRefusesContent` |  |
| toolRoute is optional and takes exactly cli, mcp or mcp-with-cli-fallback | `local.TestConfigValues`; `local.TestConfigAndConstantParity` |  |
| any other toolRoute keeps chat off and logs nothing | `local.TestConfigRefusesContent`; `agent-chat-session.TestReceiverRefuses` (no output without a usable config) |  |
| a valid toolRoute does not open the key set: an unknown sibling key still keeps chat off | `local.TestConfigRefusesContent` (unknown key) |  |

## worker.test.js

All tests are in `integrations/shared/worker-suite.mjs`.

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| the join frame carries the binding on stdin, never on argv | `worker.TestInstanceJoin`; receiver-conformance.test.js 'no token or connection key is in an argument, an environment, an output or another file' (the frame and the child do not exist in Go) |  |
| a connection key reaches the join frame as its digest only, and a malformed one is named without its value | `local.TestSetupHash`; `receiver.TestRun`; receiver-conformance.test.js 'no token or connection key ...' (the text for a malformed key belongs to the hook) |  |
| a config with enabled false joins with enabled false | test_worker_conformance.py `test_invalid_join_refuses_before_http_or_disk_write` (enabled False); `local.TestConfigRefusesContent` (chatEnabled false) |  |
| one request is in flight and a well-formed reply resolves it | `worker.TestInstanceStop` (a second request), `worker.TestInstanceAnswersAsThePipe` |  |
| a worker error frame rejects with a fixed code | `receiver.TestWorkerFailure` |  |
| an unknown error code is not passed through as a label | `receiver.TestWorkerFailure`, `receiver.TestInProcessParity` |  |
| a malformed frame is refused and the worker is stopped |  | The parent side of the Node pipe. The Go worker runs in the same process and sends no frames. |
| a result that is ${name}, not an object, is refused and the worker is stopped |  | The parent side of the Node pipe. The Go worker runs in the same process. |
| bytes after a frame's newline are refused: a frame is one line, and nothing follows it |  | The parent side of the Node pipe. The Go worker runs in the same process. |
| a frame over 128 KiB is refused before its newline arrives, and the worker is stopped | `worker.TestInstanceAnswersAsThePipe` (too large); `worker.TestEncode` |  |
| a request the worker cannot take is refused and nothing is written: an unknown operation, fields that are not JSON, a frame over 128 KiB | `worker.TestInstanceAnswersAsThePipe` (refused, nothing is written) | A difference: the Node worker goes on after such a request, and the worker in Go ends. The receiver makes each request itself, from bounded values, and no hook input that reaches this case is known. |
| a worker without the receipts mark refuses receipts_delivered and writes nothing |  | It does not run for this package: its worker serves the receipts mark. |
| a frame for another request id is refused |  | The parent side of the Node pipe. A request in the Go process has no number. |
| a relative directory, an empty session or boot id, or any other harness is refused before spawn | `local.TestConfigRefusesContent` (directory); `worker.TestTextRules`, `worker.TestUUID` (empty identifiers); `worker.TestPrepareRefusesBeforeItWrites` (the harness is a constant in Go) |  |
| closing the worker ends its stdin and settles the request in flight as uncertain | `worker.TestInstanceStop`, `worker.TestInstanceLimitParity` |  |
| a request that outlives the parent-side deadline rejects with the core's REQUEST_UNCERTAIN and stops the worker | `receiver.TestOperationLimit`, `receiver.TestInProcessParity`; receiver-conformance.test.js 'an operation that does not return is given up after 22 seconds' (in Go the process ends) |  |
| a join that outlives the parent-side deadline is the same uncertain request | `receiver.TestOperationLimit` (one limit for each step, a join too) |  |
| a worker that exits with a request in flight settles it with the CHAT_ code, not the core's | `worker.TestInstanceStop`; `receiver.TestWorkerFailure` (ErrStopped); `receiver.TestWorkerThatEndsDuringDelivery` |  |
| a failure description carries fixed codes only | `receiver.TestDescribeFailure`; `receiver.TestWorkerFailure`, `receiver.TestInProcessParity` |  |
| a spawn with no ${missing} that then emits an error is a start failure, and the error is handled |  | Start of a Node child. The Go receiver starts no child; `receiver.TestWorkerThatDoesNotStart` covers the result of a start failure. |
| the native program for this system and machine is the worker, with AGENT_CHAT_NATIVE_WORKER ${variable} |  | worker.js of the Node receiver selects the program. The Go receiver has its worker inside. |
| Python is the worker when ${name} |  | worker.js of the Node receiver selects the program. The Go receiver has its worker inside. |
| a native start that ${name} is followed by Python once |  | worker.js of the Node receiver selects the program. The Go receiver has its worker inside. |
| a stop right after a failed native start ends the worker, and the late error starts nothing |  | worker.js of the Node receiver selects the program. The Go receiver has its worker inside. |
| a native worker that started and then ${name} is a failed worker: nothing else starts for that join |  | worker.js of the Node receiver selects the program. The Go receiver has its worker inside. |
| a real native process gets no variable of the harness |  | Start of a child by worker.js. native-receiver.test.js checks the environment of the native receiver. |
| the receipts operations are sent as the worker's frames and answer as the worker did | `worker.TestInstanceReceipts`; test_worker_conformance.py `test_worker_frame_conformance_cases` (receipts_ok, receipts_marked) |  |
| a failure of a receipts operation names the operation, and no other label | `receiver.TestFailedReceiptsRequest`; `receiver.TestWorkerFailure` |  |
| a worker is signalled only when its join reply lists the capability | `receiver.TestCapabilities`; `receiver.TestWorkerWithoutReceiptsCancel` |  |
| cancel signals at once and starts one repeat for each receipts request in flight, and the answer is read as any other | `worker.TestInstanceReceipts` (a context replaces the signal and its repeat) |  |
| a cancel that the worker drops before it reads the request is repeated, and a repeat ends the request | `worker.TestInstanceReceipts` (cancelled before), `worker.TestInstanceReceiptsRace` |  |
| the repeat ends however the request ends: a protocol failure, a stop or the worker's exit |  | The repeat timer of SIGUSR1 exists only for a child worker. Go cancels a context. |
| cancel signals nothing while no request is in flight, during the join, or for a request that is not a receipts request | `worker.TestInstanceReceipts` (the end of an earlier context reaches no later request) |  |
| a repeat that fires after the answer was read signals nothing |  | The repeat timer of SIGUSR1 exists only for a child worker. Go cancels a context. |
| cancel signals nothing once the answer has been read | `worker.TestInstanceReceipts` |  |
| a worker whose join reply has ${name} is never signalled: it would die of the signal | `receiver.TestCapabilities`; `receiver.TestWorkerWithoutReceiptsCancel` |  |
| a cancel while the answer is read in pieces changes nothing: one frame answers the request, and the next is served | `worker.TestInstanceReceiptsRace` |  |
| a signal that cannot be delivered is not a failure of the worker or of the request |  | The Go receiver sends no signal to its worker. |
| cancel signals nothing to a worker that is stopping |  | The Go receiver sends no signal to its worker. `worker.TestInstanceStop` covers a stop with a request in flight. |

## e2e.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| a session joins, receives in a turn and by wake, ignores a delegate and ends | receiver-conformance.test.js 'a session joins, shows its binding once and ends', 'a prompt and a tool event deliver what is pending, and settle it as handed', 'an idle session is woken with exit code 2 and the notice on stderr'; test_receiver_e2e.py `test_session_against_the_service` (the delegate is hook code) |  |
| a hook whose output pipe was closed exits 0, and the delivery it could not write settles uncertain | `receiver.TestReceiptOfNotice`; `wait.TestFailedNotice` (the turn hook is JavaScript) |  |
| the prompt that replaces a killed receiver announces the new binding in the same turn | receiver-conformance.test.js 'after a kill of the receiver, the next prompt joins in the same turn' |  |
| of two receivers that start at once, one joins and answers the hooks, and the other exits without a join or output | `agent-chat-session.TestReceiverThatLosesTheSocket`; `receiver.TestRaceWithNode` |  |
| a waiter configured for a one-second hold holds for the 10-second floor, then leaves quietly with no claim and no output | wait-conformance.test.js 'the hold runs out'; `local.TestConfigHold`; receiver-conformance.test.js 'nothing is asked for or claimed in Plan Mode, in a turn or while idle' |  |
| a waiter with the shortest configured hold delivers a message that was already queued, before the hold ends | `receiver.TestHoldOfWaiter`, `receiver.TestWake` |  |
| a start with another connection key replaces the receiver, and only digests leave the hook | `local.TestSetupHash`; `receiver.TestOtherSetupRetires`; receiver-conformance.test.js 'no token or connection key is in an argument, an environment, an output or another file' |  |
| a changed config replaces the receiver at the next hook, and an unchanged one keeps it | receiver-conformance.test.js 'a changed config ends the instance, and the same hook joins with the new one' |  |

## e2e-receipts.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| a receipts notice reaches the model through the hook's own output, and is marked once the hook confirmed it | receiver-conformance.test.js 'a sender receipt is shown in a turn, and marked once the hook has written it' |  |

## coexistence.test.js

| Test | Go test or shared suite | Reason if none |
|---|---|---|
| another asyncRewake hook wakes the session first, with no batch for this package's waiter: the waiter leaves quietly and the next hook ... | `receiver.TestTurnCancelsTheWaiter`; `receiver.TestPollEndsWithTheWaiter`, `receiver.TestTurnDelivers` |  |
| a foreign wake starts a turn in mode ${mode} while the waiter's claim is out: the claim settles deferred ${reason}, and a later hook hands ... | `receiver.TestStateChangesDuringDelivery`, `receiver.TestWaiterDuringDelivery` |  |
| a foreign turn starts between the notice's write and its receipt: the hook shows nothing, the waiter is not cancelled, and the batch ... | `receiver.TestWaiterDuringDelivery`, `receiver.TestParallelTurns` |  |
| both waiters exit 2 for the same Stop: this package's notice is its own, and the batch is handed once | receiver-conformance.test.js 'an idle session is woken with exit code 2 and the notice on stderr'; `receiver.TestWake`, `receiver.TestEveryAttemptIsSettledOnce` (the foreign hook does not reach the receiver) |  |
| another hook prints a full additionalContext of its own on the same event: this package prints what it prints alone, within its own bound | `receiver.TestNoticeBound` (the own bound; the foreign hook does not reach the receiver) |  |
