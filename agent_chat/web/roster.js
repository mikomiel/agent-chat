// Right-hand context drawer renderers: room roles, roster, inline Session Inspector, and Resource State.

import { bdi, h, reconcileRows, text } from "./dom.js";
import {
  ROLE_LABELS,
  ROLE_ORDER,
  buildParticipantSearchText,
  formatTimestamp,
  sessionIdentity,
  sessionName,
  slotLine,
  sortParticipantsOnlineFirst,
} from "./format.js";

// A chip names only what needs attention: a confirmed "off" stays quiet, anything else (on, unknown) shows.
function attentionChip(label, value) {
  return value === false ? null
    : text("span", value === true ? label : `${label}: ${value ?? "unknown"}`, "chip chip-flag");
}

// The visible word is short; the exact session UUID stays in the accessible name for assistive tools.
function rosterButton(className, shown, accessibleName, onClick) {
  const button = text("button", shown, className);
  button.type = "button";
  button.setAttribute("aria-label", accessibleName);
  button.addEventListener("click", onClick);
  return button;
}

const ROLE_SHORT = Object.freeze({ pm: "PM", github_pm: "GH PM", delivery_manager: "DM" });

// The room's PM and coordination role marks grant no authority.
export function renderRoomRoles({
  pmEl,
  rolesEl,
  pm,
  roles,
  participantNames,
  pmDetailsOpen,
  onPmToggle,
  formatTime,
  t,
}) {
  pmEl.replaceChildren();
  pmEl.hidden = false;
  pmEl.classList.toggle("is-set", pm !== null && pm !== undefined);
  if (!pm) {
    pmEl.append(t("Znacznik PM: brak."));
  } else {
    const holder = participantNames.get(pm.session_id);
    const more = document.createElement("details");
    more.className = "pm-mark-details";
    more.open = pmDetailsOpen;
    more.addEventListener("toggle", () => onPmToggle(more.open));
    const times = text("p", t("{session} · ustawiony {set} · ostatnia aktywność {activity} · wygasa {expires}.", {
      session: pm.session_id,
      set: formatTimestamp(pm.set_at, formatTime),
      activity: formatTimestamp(pm.last_activity_at, formatTime),
      expires: formatTimestamp(pm.expires_at, formatTime),
    }), "pm-mark-times");
    // The text shows local times; the tooltip keeps the exact server values.
    times.title = t("ustawiony: {set} · ostatnia aktywność: {activity} · wygasa: {expires}", {
      set: pm.set_at,
      activity: pm.last_activity_at,
      expires: pm.expires_at,
    });
    more.append(text("summary", t("Znacznik nie nadaje uprawnień.")), times);
    pmEl.append(t("Znacznik PM: "), holder ? bdi(sessionName(holder)) : t("sesja z innej strony listy"), more);
  }

  if (!rolesEl) return;
  const secondary = ["github_pm", "delivery_manager"]
    .map((role) => [role, roles?.[role] ?? null])
    .filter(([, block]) => block !== null && block !== undefined);
  rolesEl.hidden = secondary.length === 0;
  if (!secondary.length) {
    rolesEl.replaceChildren();
    return;
  }
  const chips = secondary.map(([role, block]) => {
    const holder = participantNames.get(block.session_id);
    const tip = block.set_at
      ? `${ROLE_LABELS[role]}: ${block.session_id} · ${t("ustawiony: {set} · ostatnia aktywność: {activity} · wygasa: {expires}", {
        set: block.set_at, activity: block.last_activity_at ?? "—", expires: block.expires_at ?? "—",
      })}`
      : `${ROLE_LABELS[role]}: ${block.session_id}`;
    return h(
      "span",
      { className: "room-role-chip", dataset: { role }, title: tip },
      text("strong", `${ROLE_LABELS[role]}: `, "room-role-label"),
      holder ? bdi(sessionName(holder)) : text("span", t("sesja z innej strony listy")),
    );
  });
  rolesEl.replaceChildren(...chips);
}

// Client-side narrowing of the rows already loaded; it never asks the server and never selects a recipient.
// CSS draws a heading from the data attributes of the first shown row of each group.
export function applyRosterFilter({
  listEl,
  filterInput,
  toggleBtn = null,
  onlineOnly = false,
  access = "viewer",
  partial = false,
  t,
}) {
  const query = filterInput.value.trim().toLowerCase();
  const rows = [...listEl.children];
  const sizes = { true: 0, false: 0 };
  for (const row of rows) sizes[row.dataset.online] += 1;
  const offlineCount = sizes.false;

  if (toggleBtn) {
    const showToggle = access === "operator" && offlineCount > 0;
    toggleBtn.hidden = !showToggle;
    if (showToggle) {
      toggleBtn.setAttribute("aria-pressed", String(onlineOnly));
      toggleBtn.textContent = onlineOnly
        ? t("Pokaż offline ({count})", { count: offlineCount })
        : t("Ukryj offline ({count})", { count: offlineCount });
    }
  }

  const headed = new Set();
  for (const row of rows) {
    const matchesQuery = query === "" || (row.dataset.search ?? "").includes(query);
    const hiddenByOnlineToggle = onlineOnly && query === "" && row.dataset.online === "false";
    row.hidden = !matchesQuery || hiddenByOnlineToggle;
    delete row.dataset.group;
    delete row.dataset.count;
    if (row.hidden || headed.has(row.dataset.online)) continue;
    headed.add(row.dataset.online);
    row.dataset.group = row.dataset.online === "true" ? "Online" : "Offline";
    row.dataset.count = `${sizes[row.dataset.online]}${partial ? t(" na stronie") : ""}`;
  }
}

function inspectorRepositories(repositories, t) {
  const work = repositories && typeof repositories === "object" ? repositories : {};
  const forges = Object.entries(work).filter(([, repos]) => Array.isArray(repos) && repos.length > 0);
  if (!forges.length) return null;
  const wrap = h("div", { className: "inspector-section participant-repositories" }, text("span", `${t("Repozytoria")}: `, "inspector-key"));
  const list = h("ul", { className: "inspector-chips" });
  for (const [forge, repos] of forges) {
    for (const repo of repos.slice(0, 8)) {
      list.append(h("li", { className: "inspector-chip" }, text("span", `${forge}:`, "inspector-forge"), bdi(repo)));
    }
    if (repos.length > 8) list.append(text("li", `+${repos.length - 8}`, "inspector-chip"));
  }
  wrap.append(list);
  return wrap;
}

function inspectorRefs(refs, onOpenRef, t) {
  if (!Array.isArray(refs) || !refs.length) return null;
  const wrap = h("div", { className: "inspector-section participant-recent-refs" }, text("span", `${t("Ostatnie wątki")}: `, "inspector-key"));
  const list = h("div", { className: "inspector-ref-list" });
  for (const entry of refs.slice(0, 5)) {
    const key = typeof entry === "string" ? entry : entry?.ref_key;
    if (!key) continue;
    const btn = h(
      "button",
      {
        type: "button",
        className: "inspector-ref show-thread",
        title: entry?.last_at ? String(entry.last_at) : key,
        onClick: () => onOpenRef(key),
      },
      bdi(key),
    );
    list.append(btn);
  }
  wrap.append(list);
  return wrap;
}

function inspectorCounterparts(counterparts, participantNames, t) {
  if (!Array.isArray(counterparts) || !counterparts.length) return null;
  const wrap = h("div", { className: "inspector-section participant-counterparts" }, text("span", `${t("Ostatni rozmówcy")}: `, "inspector-key"));
  const list = h("ul", { className: "inspector-chips" });
  for (const entry of counterparts.slice(0, 5)) {
    const id = typeof entry === "string" ? entry : entry?.session_id;
    if (!id) continue;
    const peer = participantNames.get(id);
    const label = peer ? sessionName(peer) : id.slice(0, 8);
    list.append(h("li", { className: "inspector-chip", title: id }, bdi(label)));
  }
  wrap.append(list);
  return wrap;
}

function inspectorRooms(roomSlugs, t) {
  if (!Array.isArray(roomSlugs) || !roomSlugs.length) return null;
  const wrap = h("div", { className: "inspector-section participant-rooms" }, text("span", `${t("Pokoje")}: `, "inspector-key"));
  const list = h("ul", { className: "inspector-chips" });
  for (const slug of roomSlugs) list.append(h("li", { className: "inspector-chip" }, bdi(slug)));
  wrap.append(list);
  return wrap;
}

function inspectorRoleControls(person, roles, access, onSetRole, t) {
  if (access !== "operator") return null;
  const wrap = h("div", { className: "inspector-roles" });
  for (const role of ["github_pm", "delivery_manager"]) {
    const held = roles?.[role]?.session_id === person.session_id;
    const label = ROLE_LABELS[role];
    const verb = held ? t("Zdejmij") : t("Nadaj");
    const button = h(
      "button",
      {
        type: "button",
        className: "inspector-role-btn",
        dataset: { role },
        "aria-label": `${verb} ${label} ${person.session_id}`,
        onClick: () => onSetRole(person.session_id, role, !held),
      },
      `${verb} ${label}`,
    );
    wrap.append(button);
  }
  return wrap;
}

export function renderParticipantsPanel({
  listEl,
  countEl,
  pmEl,
  rolesEl,
  rows,
  pm = null,
  roles = null,
  partial = false,
  access = "viewer",
  participantNames,
  targets,
  openRows,
  pmDetailsOpen,
  onPmToggle,
  onChoose,
  onMute,
  onSetPm,
  onSetRole,
  onOpenRef,
  formatTime,
  t,
}) {
  participantNames.clear();
  for (const p of rows) participantNames.set(p.session_id, p);
  const effectiveRoles = roles ?? { pm: pm ?? null, github_pm: null, delivery_manager: null };
  renderRoomRoles({
    pmEl,
    rolesEl,
    pm,
    roles: effectiveRoles,
    participantNames,
    pmDetailsOpen,
    onPmToggle,
    formatTime,
    t,
  });

  const ordered = sortParticipantsOnlineFirst(rows);
  const onlineCount = ordered.filter((p) => p.online).length;
  countEl.textContent = `${partial ? t("na stronie: ") : ""}${onlineCount} online · ${rows.length}`;
  if (partial) countEl.title = t("Liczby dotyczą załadowanej strony uczestników, nie całego pokoju.");
  else countEl.removeAttribute("title");

  reconcileRows(listEl, ordered.map((p) => {
    const label = sessionName(p);
    if (targets.has(p.session_id)) targets.set(p.session_id, label);
    const item = document.createElement("li");
    item.dataset.sessionId = p.session_id;
    item.dataset.online = String(Boolean(p.online));
    item.dataset.harness = p.harness ?? "";
    item.dataset.search = buildParticipantSearchText(p);

    const holder = pm !== null && pm.session_id === p.session_id;
    item.classList.toggle("is-pm", holder);
    const dot = text("span", "", `status-dot ${p.online ? "status-online" : "status-offline"}`);
    dot.setAttribute("role", "img");
    dot.setAttribute("aria-label", p.online ? "online" : "offline");
    dot.title = p.online ? "online" : "offline";
    item.append(dot);

    const top = document.createElement("div");
    top.className = "participant-top";
    const name = text("bdi", label, p.title ? "session-title" : "session-title participant-identity");
    if (p.title) name.title = p.title;
    top.append(name);
    for (const role of ROLE_ORDER) {
      const held = effectiveRoles[role]?.session_id === p.session_id;
      if (!held) continue;
      const badge = text("span", ROLE_SHORT[role], `status-pill ${role === "pm" ? "pm-badge" : `role-pill role-${role}`}`);
      badge.title = ROLE_LABELS[role];
      top.append(badge);
    }
    const nativeState = text("span", p.native_state, "native-state");
    item.append(top);

    const sub = document.createElement("div");
    sub.className = "participant-sub";
    if (p.title) {
      sub.append(text("bdi", sessionIdentity(p), "participant-identity"), nativeState);
    } else {
      top.append(nativeState);
    }
    for (const [flag, value] of [["mute", p.muted], ["stop", p.stopped], ["Plan Mode", p.plan_mode]]) {
      const chip = attentionChip(flag, value);
      if (chip) sub.append(chip);
    }
    // Flag wake_ready only when an online session explicitly reports it cannot wake, keeping calm/unreported rows quiet.
    if (p.online && p.wake_ready === false) {
      const chip = text("span", t("niebudzalna"), "chip chip-flag chip-wake");
      chip.title = "wake_ready: false";
      sub.append(chip);
    }
    // Advisory only: the declaration is neither an entitlement nor evidence of what the session is doing.
    const laneNote = p.lane
      ? ` · ${t("zadeklarowany {minutes} min temu · deklaracja, nie uprawnienie", { minutes: Math.floor((p.lane_age_seconds ?? 0) / 60) })}`
      : "";
    if (p.lane) {
      const chip = document.createElement("span");
      chip.className = "chip chip-lane";
      chip.title = `lane: ${p.lane}${laneNote}`;
      chip.append("lane: ", bdi(p.lane));
      sub.append(chip);
    }
    if (sub.childElementCount) item.append(sub);

    const actions = document.createElement("div");
    actions.className = "participant-actions";
    actions.append(rosterButton("choose-target", t("Wybierz"), t("Wybierz {id}", { id: p.session_id }), () => onChoose(p.session_id, label)));
    if (typeof p.muted === "boolean") {
      const verb = p.muted ? t("Cofnij wyciszenie") : t("Wycisz");
      actions.append(rosterButton("mute-session", verb, `${verb} ${p.session_id}`, () => onMute(p.session_id, !p.muted)));
    }
    const mark = holder ? t("Zdejmij PM") : t("Ustaw PM");
    actions.append(rosterButton("pm-session", mark, `${mark} ${p.session_id}`, () => onSetPm(p.session_id, !holder)));
    item.append(actions);

    // Inline Session Inspector: exact selector stays one disclosure away, never replaced by the title.
    const details = document.createElement("details");
    details.className = "participant-details";
    details.addEventListener("toggle", () => {
      if (details.open) openRows.add(p.session_id);
      else openRows.delete(p.session_id);
    });
    const selector = document.createElement("div");
    selector.className = "participant-label";
    selector.append(bdi(p.label));
    const wakeSuffix = typeof p.wake_ready === "boolean" ? ` · wake_ready: ${p.wake_ready}` : "";
    details.append(
      text("summary", t("Szczegóły")),
      text("div", p.session_id, "participant-id"),
      selector,
      text("div", `${p.online ? "online" : "offline"} · ${p.native_state} · `
        + `mute: ${p.muted} · stop: ${p.stopped} · Plan Mode: ${p.plan_mode}${wakeSuffix}`, "participant-flags"),
    );
    if (p.lane) {
      const lane = document.createElement("div");
      lane.className = "participant-lane";
      lane.append("lane: ", bdi(p.lane), laneNote);
      details.append(lane);
    }
    if (p.model) {
      details.append(h("div", { className: "inspector-row participant-model" },
        text("span", `${t("Model")}: `, "inspector-key"),
        bdi(p.model)));
    }
    if (p.last_seen_at) {
      details.append(h("div", { className: "inspector-row participant-seen" },
        text("span", `${t("Ostatnio widziana")}: `, "inspector-key"),
        h("time", { dateTime: p.last_seen_at, title: p.last_seen_at }, formatTimestamp(p.last_seen_at, formatTime))));
    }
    const reposEl = inspectorRepositories(p.repositories, t);
    if (reposEl) details.append(reposEl);
    const refsEl = inspectorRefs(p.recent_refs, onOpenRef, t);
    if (refsEl) details.append(refsEl);
    const counterpartsEl = inspectorCounterparts(p.recent_counterparts, participantNames, t);
    if (counterpartsEl) details.append(counterpartsEl);
    const roomsEl = inspectorRooms(p.rooms, t);
    if (roomsEl) details.append(roomsEl);
    const roleBtns = inspectorRoleControls(p, effectiveRoles, access, onSetRole, t);
    if (roleBtns) details.append(roleBtns);

    item.append(details);
    return item;
  }));

  for (const row of listEl.children) row.querySelector("details").open = openRows.has(row.dataset.sessionId);
  return { onlineCount, offlineCount: ordered.length - onlineCount };
}

function renderStateValue(entry, formatTime, t) {
  const box = h("div", { className: `state-entry ${entry.stale ? "state-entry-stale" : "state-entry-fresh"}` });
  const value = entry.value;
  if (entry.stale) {
    box.append(text("p", entry.stale_reason === "revoked"
      ? t("nieznany (producent odwołany)")
      : t("nieznany, ostatnio widziany {seconds} s temu", { seconds: entry.age_seconds }), "state-status-stale"));
  } else if (value.schema === "agent-chat.validation-lease.v1") {
    if (value.scan === "unknown") {
      box.append(text("p", t("nieznany ({reason})", { reason: value.reason ?? "—" }), "state-status-stale"));
    } else {
      for (const slot of (Array.isArray(value.slots) ? value.slots : []).slice(0, 16)) {
        const record = slot && typeof slot === "object" ? slot : {};
        const tone = { free: "free", held: "held", stuck: "stuck" }[record.state] ?? "unknown";
        const line = text("p", slotLine(record, formatTimestamp(entry.changed_at, formatTime), t), `state-slot state-slot-${tone}`);
        if (record.state === "held") line.title = `od: ${entry.changed_at}`;
        box.append(line);
      }
      for (const waiter of (Array.isArray(value.waiters) ? value.waiters : []).slice(0, 16)) {
        const w = waiter && typeof waiter === "object" ? waiter : {};
        const line = text("p", t("Oczekuje: {who} od {since}", {
          who: [w.lane ?? w.owner, w.branch].filter(Boolean).join(", "),
          since: w.waiting_since ? formatTimestamp(w.waiting_since, formatTime) : "—",
        }), "state-waiter");
        if (w.waiting_since) line.title = `od: ${w.waiting_since}`;
        box.append(line);
      }
    }
  } else {
    box.append(text("pre", JSON.stringify(value, null, 1).slice(0, 2000)));
  }
  return box;
}

export function renderStatePanel({ container, data, formatTime, onOpenThread, t }) {
  const groups = new Map();
  for (const entry of data.entries) {
    const key = entry.ref_key ?? "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(entry);
  }
  if (!data.entries.length) {
    container.replaceChildren(text("p", t("Brak obserwacji stanu."), "meta"));
    return;
  }
  container.replaceChildren(...Array.from(groups, ([key, entries]) => {
    const group = h("div", { className: "state-group" });
    group.append(key ? bdi(key) : text("span", t("Bez klucza wątku")));
    if (key) {
      const show = text("button", t("Pokaż wątek"), "show-thread");
      show.type = "button";
      show.setAttribute("aria-label", t("Pokaż wątek {key}", { key }));
      show.addEventListener("click", () => onOpenThread(key));
      group.append(" ", show);
    }
    const list = h("ul", { className: "state-entry-list" });
    for (const entry of entries) {
      const meta = text("p", `${entry.state_key} · ${entry.producer.producer}@${entry.producer.host} · `
        + t("zmiana: {changed} · obserwacja: {observed}", {
          changed: formatTimestamp(entry.changed_at, formatTime),
          observed: formatTimestamp(entry.observed_at, formatTime),
        }), "meta");
      meta.title = t("zmiana: {changed} · obserwacja: {observed}", {
        changed: entry.changed_at,
        observed: entry.observed_at,
      });
      list.append(h("li", { className: entry.stale ? "is-stale" : "is-fresh" }, meta, renderStateValue(entry, formatTime, t)));
    }
    group.append(list);
    return group;
  }));
  if (data.next_key) {
    container.append(text("p", t("Wyświetlono pierwsze wpisy; reszta wymaga sessionyard state."), "meta"));
  }
}
