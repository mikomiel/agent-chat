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

export function senderInitial(sender) {
  return sender.session_id === null ? "OP" : (sender.harness ?? "A").slice(0, 2).toUpperCase();
}

export function formatAge(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h`;
  return `${Math.floor(seconds / 86400)} d`;
}

export function formatTimestamp(value, formatter) {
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

export function threadTitle(thread, t = identity) {
  if (thread?.ref_key) return thread.ref_key;
  const sender = thread?.root?.sender;
  if (sender?.session_id === null) return t("Operator");
  if (sender?.session_id) return sessionName(sender);
  return String(thread?.thread_id ?? "").slice(0, 8);
}

export function threadConsultationClosed(item) {
  return Boolean(
    item
    && !item.resolved_at
    && !item.thread_resolved_at
    && (item.consultation_open === false || item.thread_consultation_open === false),
  );
}

export function roomAttentionCounts(room) {
  const operator = Number(room?.attention_operator) || 0;
  const questions = Number(room?.attention_questions) || 0;
  const closed = Number(room?.closed_consultations) || 0;
  return { operator, questions, closed, total: operator + questions };
}

export function fleetSummary(rooms) {
  let totalLiveSessions = 0;
  let totalOperatorAttention = 0;
  let totalQuestionAttention = 0;
  let totalClosedConsultations = 0;
  let roomsNeedingAttention = 0;
  for (const room of rooms) {
    totalLiveSessions += Number(room?.live_sessions) || 0;
    const counts = roomAttentionCounts(room);
    totalOperatorAttention += counts.operator;
    totalQuestionAttention += counts.questions;
    totalClosedConsultations += counts.closed;
    if (counts.total > 0 || counts.closed > 0) roomsNeedingAttention += 1;
  }
  return {
    roomCount: rooms.length,
    totalLiveSessions,
    totalOperatorAttention,
    totalQuestionAttention,
    totalClosedConsultations,
    roomsNeedingAttention,
  };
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

export function buildParticipantSearchText(p) {
  return `${sessionName(p)} ${sessionIdentity(p)} ${p.session_id} ${p.lane ?? ""} ${p.model ?? ""}`.toLowerCase();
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

export function noticeTone(message, kind = null) {
  if (kind === "error" || kind === "warn" || kind === "success" || kind === "info") return kind;
  const text = String(message ?? "");
  if (!text) return "info";
  if (/niepotwierdz|odrzucon|błąd|wygasł|cofnięt|nie udało|brak dostępu|nie jest już dostępny|niepoprawn|musi zawierać|wybierz konkretnego|podaj dokładny|podaj poprawny|zbyt wiele|unconfirmed|refused|expired|revoked|could not|no access|no longer available|invalid|too many/i.test(text)) {
    return "error";
  }
  if (/nieaktualne|usunięto klucz|już nie istnieje|maksymalnie|najwyżej|out of date|removed:|no longer exists|at most/i.test(text)) {
    return "warn";
  }
  if (/potwierdzono|zapisano|pokój zapisany|członkostwo zapisane|wylogowano|confirmed|stored|logged out/i.test(text)) {
    return "success";
  }
  return "info";
}
