// The Antigravity parts of the notice channel. The renderer is lib/notice.js, a byte-identical copy of
// integrations/shared/notice.js: it knows nothing about the prefix, the limit or the delivery call.
//
// Antigravity documents no limit for the text of an injected step, so MAX_OUTPUT_BYTES is this package's own. The receiver
// subtracts the bytes of its own prefix (a binding that is due, then CHAT_PREFIX) from it to get the notice bound.
export const CHAT_PREFIX = "SessionYard message(s) delivered by the native adapter.\n"
export const MAX_OUTPUT_BYTES = 10_000

// The `reason` of a Stop hook that asks the model to start the idle waiter (scripts/wait.js).
export const armText = command => [
  "SessionYard can wake this idle session only while its waiter runs in the background.",
  `Call run_command once with CommandLine exactly \`${command}\`, IsDaemon true and WaitMsBeforeAsync 500.`,
  "Do not set BypassSandbox or NotificationTimeoutSeconds.",
  "Do not change, poll or mention the command. Then end your turn.",
  "When the command ends, a new turn starts: read the new SessionYard messages in it. Start the command again only when you are asked again.",
  "If the command is refused or fails, do not try it again or in another way.",
].join(" ")
