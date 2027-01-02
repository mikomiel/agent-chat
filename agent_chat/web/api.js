// Pure URL builders and refusal allowlist. No DOM or window dependency so Node tests import directly.

const identity = (value) => value;

// Exact list from agent_chat/rooms.py ROSTER_FIELDS; requested only by operators in the roster drawer.
export const ROSTER_OPERATOR_FIELDS = [
  "session_id", "label", "title", "host", "harness", "native_session_id", "muted", "instance_id",
  "heartbeat_at", "online", "native_state", "stopped", "plan_mode", "wake_ready", "lane", "lane_since",
  "lane_age_seconds", "repositories", "last_published_at", "messages_24h", "announced_prs",
  "last_seen_at", "recent_refs", "model", "recent_counterparts", "rooms",
].join(",");

export const OVERVIEW_SESSION_LIMIT = 6;

export const THREAD_STATUS_FILTERS = Object.freeze([
  "all", "open", "attention", "consultation_closed", "resolved",
]);

export function buildThreadsUrl(roomId, { status = "all", refOnly = false, before = null, limit = 50 } = {}) {
  const query = new URLSearchParams({ limit: String(limit) });
  if (THREAD_STATUS_FILTERS.includes(status) && status !== "all") query.set("status", status);
  if (refOnly) query.set("ref_only", "true");
  if (before !== null && before !== undefined) query.set("before", String(before));
  return `/v1/rooms/${encodeURIComponent(roomId)}/threads?${query}`;
}

export function buildRoomsUrl(
  access,
  { details = false, includeSessions = false, sessionLimit = OVERVIEW_SESSION_LIMIT } = {},
) {
  if (access !== "operator" || (!details && !includeSessions)) return "/v1/rooms";
  const query = new URLSearchParams();
  if (details) query.set("details", "true");
  if (includeSessions) {
    query.set("include_sessions", "true");
    if (sessionLimit != null) query.set("session_limit", String(sessionLimit));
  }
  return `/v1/rooms?${query}`;
}

export function buildParticipantsUrl(roomId, { access, limit = 50, after = null, extended = false } = {}) {
  const query = new URLSearchParams({ limit: String(limit) });
  if (after !== null) query.set("after_session", after);
  if (extended && access === "operator") query.set("fields", ROSTER_OPERATOR_FIELDS);
  return `/v1/rooms/${encodeURIComponent(roomId)}/participants?${query}`;
}

// Safe, allowlisted server refusals. An unknown code keeps the generic fallback.
export const REFUSAL_TEXT = Object.freeze({
  ROLE_CONFLICT: "Ta sesja ma już inną rolę w tym pokoju. Zdejmij obecną rolę i spróbuj ponownie.",
  ROOM_CONFLICT: "Nie można utworzyć pokoju o tym identyfikatorze.",
  INVALID_REQUEST: "Serwer odrzucił żądanie. Sprawdź wybrane wartości.",
  INVALID_RECIPIENT: "Wybrany odbiorca nie jest już dostępny w tym pokoju.",
  MESSAGE_EXPIRED: "Wiadomość wygasła; nie można wykonać tej operacji.",
  STALE_INSTANCE: "Ta sesja nie jest już aktywna. Odśwież widok.",
  ROOM_FORBIDDEN: "Brak dostępu do tego pokoju.",
  SESSION_FORBIDDEN: "Brak uprawnień do tej zmiany.",
  NOT_FOUND: "Nie znaleziono obiektu. Odśwież widok.",
});

// Only a refusal that cannot mask a revoked scope may keep the loaded view.
// NOT_FOUND can deliberately mask ROOM_FORBIDDEN for a message-derived room.
export const PRESERVE_ON_REFUSAL = new Set(["ROLE_CONFLICT"]);

export function refusalMessage(error, t = identity) {
  const code = error?.code;
  const detail = typeof code === "string" && Object.prototype.hasOwnProperty.call(REFUSAL_TEXT, code)
    ? REFUSAL_TEXT[code]
    : null;
  return detail ? `${code}: ${t(detail)}` : "";
}
