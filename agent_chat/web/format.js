// Pure formatting and view-model helpers. No DOM or window dependency so Node tests import directly.

const identity = (value) => value;

// The server reads any `before` cursor above the event clock as "now", i.e. the newest page.
export const NEWEST = "9223372036854775807";

// The same grammar the server enforces on a thread key; the server stays the authority.
export const REF_KEY = /^(pr:[A-Za-z0-9_.-]{1,40}\/[A-Za-z0-9_.-]{1,80}#[1-9][0-9]{0,9}|lane:[A-Za-z0-9_.\/-]{1,80}::[A-Za-z0-9-]{1,40}|resource:[a-z0-9][a-z0-9-]{0,62}:[a-z0-9][a-z0-9-]{0,62})$/;

export const ROLE_LABELS = Object.freeze({
  pm: "Forgejo PM",
  github_pm: "GitHub PM",
  delivery_manager: "Delivery manager",
});

export const ROLE_ORDER = Object.freeze(["pm", "github_pm", "delivery_manager"]);

export const QUESTION_KINDS = new Set(["question", "consultation"]);

export function uuid(value) {
  return typeof value === "string"
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
}

export function cursorValid(value) {
  return typeof value === "string"
    && /^(0|[1-9][0-9]{0,18})$/.test(value)
    && BigInt(value) <= 9223372036854775807n;
}

export function sessionIdentity(p) {
  return `${p.harness ?? "Agent"}${p.host ? ` · ${p.host}` : ""} · ${p.session_id.slice(0, 8)}`;
}

export function sessionName(p) {
  return p.title || sessionIdentity(p);
}

export function formatAge(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h`;
  return `${Math.floor(seconds / 86400)} d`;
}

export function formatTimestamp(value, formatter) {
  if (value == null) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : formatter.format(parsed);
}

export function roomDisplayName(room) {
  return room.label && room.label !== room.slug ? `${room.label} — ${room.slug}` : room.slug;
}

export function roomHasNews(roomId, selectedRoom, roomNews, roomRead) {
  if (!roomId || roomId === selectedRoom) return false;
  return BigInt(roomNews.get(roomId) ?? "0") > BigInt(roomRead.get(roomId) ?? "0");
}

// Online sessions first, preserving server order within each group.
export function sortParticipantsOnlineFirst(rows) {
  const online = [];
  const offline = [];
  for (const row of rows) {
    if (row.online) online.push(row);
    else offline.push(row);
  }
  return [...online, ...offline];
}

// One slot of a validation-lease observation, as text.
export function slotLine(slot, since, t = identity) {
  const who = [slot.lane ?? slot.owner, slot.branch, slot.profile].filter(Boolean).join(", ");
  const state = {
    free: t("wolny"),
    held: t("zajęty ({who}) od {since}", { who, since }),
    stuck: t("zablokowany (stuck)"),
  }[slot.state];
  return `Slot ${slot.slot ?? "?"}: ${state ?? t("nieznany")}`;
}
