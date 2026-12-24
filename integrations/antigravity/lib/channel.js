// The Antigravity parts of the notice channel. The renderer is lib/notice.js, a byte-identical copy of
// integrations/shared/notice.js: it knows nothing about the prefix, the limit or the delivery call.
//
// Antigravity documents no limit for the text of an injected step, so MAX_OUTPUT_BYTES is this package's own. The receiver
// subtracts the bytes of its own prefix (a binding that is due, then CHAT_PREFIX) from it to get the notice bound.
export const CHAT_PREFIX = "Agent Chat message(s) delivered by the native adapter.\n"
export const MAX_OUTPUT_BYTES = 10_000
