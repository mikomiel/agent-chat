// Left multi-room navigation rail and operator multi-room Overview dashboard.

import { bdi, h, text } from "./dom.js";
import {
  fleetSummary,
  formatTimestamp,
  roomAttentionCounts,
  roomHasNews,
  sessionName,
} from "./format.js";

function railBadge(value, label, className) {
  if (!value) return null;
  const badge = text("span", String(value), `rail-badge ${className}`);
  badge.title = `${label}: ${value}`;
  badge.setAttribute("aria-label", `${label}: ${value}`);
  return badge;
}

export function renderRoomRail(container, rooms, {
  selectedRoom,
  roomNews,
  roomRead,
  access,
  onSelectRoom,
  t,
}) {
  const show = access === "operator" && rooms.length > 1;
  container.hidden = !show;
  if (!show) {
    container.replaceChildren();
    return;
  }
  const heading = h("p", { className: "rail-heading" }, t("Pokoje"));
  const list = h("ul", { className: "room-rail-list" });
  for (const room of rooms) {
    const counts = roomAttentionCounts(room);
    const live = Number(room.live_sessions) || 0;
    const isSelected = room.id === selectedRoom;
    const unread = roomHasNews(room.id, selectedRoom, roomNews, roomRead);
    const button = h(
      "button",
      {
        type: "button",
        className: `room-rail-item${isSelected ? " is-selected" : ""}${unread ? " has-news" : ""}`,
        dataset: { roomId: room.id },
        "aria-current": isSelected ? "page" : null,
        onClick: () => onSelectRoom(room.id),
      },
      h(
        "span",
        { className: "room-rail-name" },
        bdi(room.label || room.slug, "room-rail-label"),
        room.label && room.label !== room.slug ? text("span", room.slug, "room-rail-slug") : null,
      ),
      h(
        "span",
        { className: "room-rail-meta" },
        h(
          "span",
          {
            className: `rail-live${live > 0 ? " is-online" : ""}`,
            title: `${t("Sesje online")}: ${live}`,
          },
          h("span", { className: "rail-live-dot", "aria-hidden": "true" }),
          String(live),
        ),
        railBadge(counts.operator, t("Wymaga operatora"), "is-operator"),
        railBadge(counts.questions, t("Otwarte pytania"), "is-question"),
        railBadge(counts.closed, t("Zamknięte konsultacje"), "is-closed"),
        unread ? h("span", { className: "rail-news-dot", title: t("Nowe wiadomości"), "aria-label": t("Nowe wiadomości") }) : null,
      ),
    );
    list.append(h("li", null, button));
  }
  container.replaceChildren(heading, list);
}

function summaryStat(label, value, tone = "") {
  return h(
    "div",
    { className: `overview-stat${tone ? ` is-${tone}` : ""}` },
    text("span", String(value), "overview-stat-value"),
    text("span", label, "overview-stat-label"),
  );
}

function sessionPreviewChip(session, t) {
  const warnings = [];
  if (session.stopped) warnings.push("stop");
  if (session.plan_mode) warnings.push("Plan Mode");
  if (session.muted) warnings.push("mute");
  if (session.wake_ready === false) warnings.push(t("niebudzalna"));
  const label = sessionName(session);
  const chip = h(
    "li",
    {
      className: `overview-session-chip${warnings.length ? " has-warning" : ""}`,
      dataset: { harness: session.harness ?? "" },
      title: session.title || label,
    },
    h("span", { className: "overview-session-dot", "aria-hidden": "true" }),
    bdi(label, "overview-session-name"),
    session.native_state ? text("span", session.native_state, "overview-session-state") : null,
    session.lane ? h("span", { className: "overview-session-lane" }, bdi(session.lane)) : null,
    warnings.length ? text("span", warnings.join(" · "), "overview-session-warn") : null,
  );
  return chip;
}

function countPill(label, value, tone = "") {
  return h(
    "span",
    { className: `overview-pill${value > 0 && tone ? ` is-${tone}` : ""}` },
    text("span", label, "overview-pill-label"),
    text("strong", String(value), "overview-pill-value"),
  );
}

export function renderOverview(container, rooms, {
  selectedRoom,
  roomNews,
  roomRead,
  onOpenRoom,
  onOpenAttention,
  formatTime,
  t,
}) {
  const summary = fleetSummary(rooms);
  const header = h(
    "header",
    { className: "overview-header" },
    h(
      "div",
      null,
      h("h2", null, t("Przegląd pokoi")),
      text("p", t("Stan wszystkich pokoi, do których masz dostęp. Wybierz pokój, aby otworzyć rozmowę."), "meta"),
    ),
    h(
      "div",
      { className: "overview-summary" },
      summaryStat(t("Pokoje"), summary.roomCount),
      summaryStat(t("Sesje online"), summary.totalLiveSessions, summary.totalLiveSessions > 0 ? "online" : ""),
      summaryStat(t("Wymaga operatora"), summary.totalOperatorAttention, summary.totalOperatorAttention > 0 ? "operator" : ""),
      summaryStat(t("Otwarte pytania"), summary.totalQuestionAttention, summary.totalQuestionAttention > 0 ? "question" : ""),
      summaryStat(t("Zamknięte konsultacje"), summary.totalClosedConsultations, summary.totalClosedConsultations > 0 ? "closed" : ""),
    ),
  );

  const grid = h("div", { className: "overview-grid" });
  for (const room of rooms) {
    const counts = roomAttentionCounts(room);
    const live = Number(room.live_sessions) || 0;
    const unread = roomHasNews(room.id, selectedRoom, roomNews, roomRead);
    const sessions = Array.isArray(room.sessions) ? room.sessions : [];
    const lastAt = room.last_message_at;
    const timeEl = lastAt
      ? h("time", { className: "overview-card-time", dateTime: lastAt, title: lastAt }, formatTimestamp(lastAt, formatTime))
      : text("span", t("Brak wiadomości"), "overview-card-time");

    const shown = Math.min(sessions.length, 6);
    const overflow = Math.max(0, live - shown);
    const sessionArea = sessions.length
      ? h(
        "ul",
        { className: "overview-session-list" },
        ...sessions.slice(0, 6).map((session) => sessionPreviewChip(session, t)),
        overflow > 0 ? text("li", `+${overflow}`, "overview-session-more") : null,
      )
      : live > 0
        ? text("p", `${t("Sesje online")}: ${live}`, "meta overview-empty-sessions")
        : text("p", t("Brak aktywnych sesji online"), "meta overview-empty-sessions");

    const card = h(
      "article",
      {
        className: `room-card${room.id === selectedRoom ? " is-selected" : ""}${counts.operator > 0 ? " needs-operator" : ""}`,
        dataset: { roomId: room.id, slug: room.slug },
      },
      h(
        "div",
        { className: "room-card-head" },
        h(
          "div",
          { className: "room-card-title-wrap" },
          h("h3", { className: "room-card-title" }, bdi(room.label || room.slug)),
          room.label && room.label !== room.slug ? text("code", room.slug, "room-card-slug") : null,
        ),
        unread ? text("span", t("Nowe wiadomości"), "chip chip-news") : null,
      ),
      h(
        "div",
        { className: "room-card-activity meta" },
        text("span", `${t("Ostatnia wiadomość")}: `),
        timeEl,
      ),
      h(
        "div",
        { className: "room-card-metrics" },
        countPill(t("Wymaga operatora"), counts.operator, "operator"),
        countPill(t("Otwarte pytania"), counts.questions, "question"),
        countPill(t("Zamknięte konsultacje"), counts.closed, "closed"),
        countPill(t("Online"), live, "online"),
      ),
      sessionArea,
      h(
        "div",
        { className: "room-card-actions" },
        h(
          "button",
          {
            type: "button",
            className: "primary compact open-room-btn",
            onClick: () => onOpenRoom(room.id),
          },
          t("Otwórz pokój"),
        ),
        h(
          "button",
          {
            type: "button",
            className: `${counts.total > 0 ? "accent" : "secondary"} compact open-attention-btn`,
            onClick: () => onOpenAttention(room.id),
          },
          counts.total > 0 ? `${t("Wymaga uwagi")} (${counts.total})` : t("Wymaga uwagi"),
        ),
      ),
    );
    grid.append(card);
  }

  container.replaceChildren(header, grid);
}
