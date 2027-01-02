// Room threads index filters and card list. All server-supplied values render as inert text.

import { THREAD_STATUS_FILTERS } from "./api.js";
import { bdi, h, text } from "./dom.js";
import { formatTimestamp, sessionName, threadConsultationClosed } from "./format.js";

const STATUS_LABELS = Object.freeze({
  all: "Wszystkie",
  open: "Otwarte",
  attention: "Wymagają uwagi",
  consultation_closed: "Zamknięte konsultacje",
  resolved: "Rozwiązane",
});

function senderLabel(sender, t) {
  if (sender?.session_id === null) return text("span", t("Operator"), "thread-sender-name");
  if (sender?.session_id) return bdi(sessionName(sender), "thread-sender-name");
  return text("span", "—", "thread-sender-name");
}

export function renderThreadsFilters(container, {
  status = "all",
  refOnly = false,
  count = 0,
  hasMore = false,
  disabled = false,
  onSelectStatus,
  onToggleRefOnly,
  t,
}) {
  const buttons = THREAD_STATUS_FILTERS.map((key) => h(
    "button",
    {
      type: "button",
      className: "thread-filter-chip",
      dataset: { status: key },
      "aria-pressed": String(status === key),
      disabled: Boolean(disabled),
      onClick: () => onSelectStatus(key),
    },
    t(STATUS_LABELS[key] ?? key),
  ));
  const refToggle = h(
    "button",
    {
      type: "button",
      className: "thread-filter-chip thread-ref-toggle",
      dataset: { filter: "ref-only" },
      "aria-pressed": String(Boolean(refOnly)),
      disabled: Boolean(disabled),
      onClick: () => onToggleRefOnly(),
    },
    t("Z kluczem"),
  );
  const countPill = text("span", `${count}${hasMore ? "+" : ""}`, "count threads-count");
  container.replaceChildren(...buttons, refToggle, countPill);
}

export function renderThreadsList(container, threads, {
  kindLabels,
  onOpenThread,
  formatTime,
  t,
}) {
  const cards = threads.map((thread) => {
    const root = thread.root ?? null;
    const latest = thread.latest ?? null;
    const closed = threadConsultationClosed(thread);
    const resolved = Boolean(thread.resolved_at);
    const classes = ["thread-card"];
    if (thread.needs_operator) classes.push("needs-operator");
    if (closed) classes.push("is-closed-consultation");
    if (resolved) classes.push("is-resolved");

    const rootKind = root?.kind;
    const kindBadge = rootKind && rootKind !== "message" && rootKind !== "reply"
      ? text("span", kindLabels?.[rootKind] ?? rootKind, `kind-badge kind-${rootKind}`)
      : null;

    const badges = [
      thread.needs_operator ? text("span", t("Wymaga operatora"), "thread-badge is-operator") : null,
      closed ? text("span", t("Konsultacja zamknięta ({used}/{limit})", {
        used: thread.agent_replies ?? 0,
        limit: thread.reply_limit ?? 0,
      }), "thread-badge is-closed") : null,
      thread.open_questions_count > 0 ? text("span", t("Otwarte pytania: {count}", {
        count: thread.open_questions_count,
      }), "thread-badge is-question") : null,
      thread.direct ? text("span", t("Bezpośredni"), "thread-badge is-direct") : null,
      resolved ? text("span", t("Rozwiązany"), "thread-badge is-resolved") : null,
    ];

    const timeEl = latest?.created_at
      ? h("time", {
        className: "thread-card-time",
        datetime: latest.created_at,
        title: latest.created_at,
      }, formatTimestamp(latest.created_at, formatTime))
      : null;

    const header = h(
      "div",
      { className: "thread-card-header" },
      thread.ref_key ? h("code", { className: "thread-key" }, bdi(thread.ref_key)) : null,
      senderLabel(root?.sender ?? null, t),
      kindBadge,
      ...badges,
      timeEl,
    );

    const rootExcerpt = root ? text("p", root.excerpt ?? "", "thread-root-excerpt") : null;
    const latestPreview = latest && root && latest.id !== root.id
      ? h("p", { className: "thread-latest-preview" }, senderLabel(latest.sender, t), ": ", latest.excerpt ?? "")
      : null;

    const participants = Array.isArray(thread.participants) ? thread.participants.slice(0, 8) : [];
    const participantCount = Math.max(Number(thread.participant_count) || 0, participants.length);
    const overflow = Math.max(0, participantCount - participants.length);
    const participantList = participants.length
      ? h(
        "ul",
        { className: "thread-participants" },
        ...participants.map((p) => h(
          "li",
          { className: "thread-participant", dataset: { harness: p.harness ?? "" } },
          h("span", {
            className: `thread-participant-dot${p.online ? " is-online" : " is-offline"}`,
            "aria-hidden": "true",
          }),
          bdi(sessionName(p)),
        )),
        overflow > 0 ? text("li", `+${overflow}`, "thread-participant-more") : null,
      )
      : null;

    const footer = h(
      "div",
      { className: "thread-card-footer" },
      text("span", t("{count} wiad.", { count: Number(thread.message_count) || 0 }), "thread-msg-count"),
      participantList,
      h(
        "button",
        {
          type: "button",
          className: "secondary compact open-thread-btn",
          onClick: () => onOpenThread(thread.thread_id),
        },
        t("Otwórz wątek"),
      ),
    );

    return h(
      "li",
      { className: classes.join(" "), dataset: { threadId: thread.thread_id } },
      header,
      rootExcerpt,
      latestPreview,
      footer,
    );
  });
  container.replaceChildren(...cards);
}
