import "./i18n.js";
import {
  PRESERVE_ON_REFUSAL,
  buildParticipantsUrl,
  buildRoomsUrl,
  buildThreadsUrl,
  refusalMessage,
} from "./api.js";
import { bdi, definition, el, reconcileRows, text } from "./dom.js";
import {
  NEWEST,
  QUESTION_KINDS,
  RECEIPT_INLINE_LIMIT,
  REF_KEY,
  ROLE_LABELS,
  ROLE_ORDER,
  classifyReceipt,
  cursorValid,
  formatAge,
  formatDeliveryAttempt,
  formatTimestamp,
  isLongBody,
  noticeTone,
  roomDisplayName,
  roomHasNews,
  senderInitial,
  sessionIdentity,
  sessionName,
  summarizeReceipts,
  threadConsultationClosed,
  uuid,
} from "./format.js";
import { renderOverview, renderRoomRail } from "./overview.js";
import { applyRosterFilter, renderParticipantsPanel, renderStatePanel } from "./roster.js";
import { renderThreadsFilters, renderThreadsList } from "./threads.js";

const t = window.AgentChatI18n.t;
const UI_LOCALE = window.AgentChatI18n.locale;

// Operator publications use an immutable in-memory attempt. No ACK or automatic retry.
(() => {
  let csrf = null;
  let principal = null;
  let access = null;

  function setNotice(message, tone = null) {
    const node = el("notice");
    node.textContent = message;
    node.dataset.tone = noticeTone(message, tone);
  }

  function acceptSession(data) {
    if (!uuid(data.principal_id) || typeof data.csrf_token !== "string" || !/^[0-9a-f]{64}$/.test(data.csrf_token)
        || !["operator", "viewer"].includes(data.access)) {
      const error = new Error("INVALID_SESSION");
      error.status = 401;
      throw error;
    }
    if (principal !== data.principal_id || access !== data.access) {
      scopeEpoch += 1;
      chatMode = data.access === "operator" ? "threads" : "timeline";
      clearThreads({ resetFilters: true });
      clearRoom();
      clearCatalog({ clearSelector: true });
      selectThread(null);
    }
    principal = data.principal_id;
    csrf = data.csrf_token;
    access = data.access;
    el("viewer").dataset.access = access;
    el("read-only-indicator").hidden = access !== "viewer";
    syncChatModeView();
  }

  async function assertBoundSession(expectedPrincipal, expectedCsrf, expectedAccess, { signal } = {}) {
    if (!expectedPrincipal || !expectedCsrf || !expectedAccess) {
      throw Object.assign(new Error("BINDING_CHANGED"), { status: 401 });
    }
    const session = await request("/v1/browser/session", { signal });
    if (!uuid(session.principal_id) || typeof session.csrf_token !== "string"
        || !/^[0-9a-f]{64}$/.test(session.csrf_token) || !["operator", "viewer"].includes(session.access)
        || session.principal_id !== expectedPrincipal
        || session.csrf_token !== expectedCsrf
        || session.access !== expectedAccess) {
      throw Object.assign(new Error("BINDING_CHANGED"), { status: 401 });
    }
    return session;
  }
  let generation = 0;
  // Bumped only when the authenticated scope really changes (login/logout, room switch, SSE scope
  // invalidation), never by a harmless live-refresh cycle. Sessions reads and their deferred request
  // fence on this, so a refresh restart cannot discard work the operator already asked for.
  let scopeEpoch = 0;
  let requestController = new AbortController();
  // History pages hold the newest messages below a cursor; a null page start is the newest page.
  let historyCursor = null;
  let historyPageStart = null;
  let participantCursor = null;
  let participantPageStart = null;
  // True while the loaded roster page is not the whole room: a next page exists, or this page is not the first. The
  // server sends a page and a cursor, never a room-wide total, so the roster counts describe the loaded page only.
  let rosterPartial = false;
  let rosterOnlineOnly = false;
  let rosterOnlineExplicit = false;
  let selectedRoom = "";
  let availableRooms = [];
  let overviewSessionsFresh = false;
  let catalogEpoch = 0;
  // Event positions by room id: the newest message event of a room, and the last history read while it was open. A
  // room that is not selected is marked while the first is above the second.
  const roomNews = new Map();
  const roomRead = new Map();
  let selectedThread = null;
  let selectedRef = null;
  let chatMode = "timeline";
  let threadsPage = null;
  let threadsStatus = "all";
  let threadsRefOnly = false;
  let threadsEpoch = 0;
  let threadsLoadingMore = false;
  // True once the selected thread has shown a message, so an empty newest page later means that the thread is gone.
  let threadSeen = false;
  let lostThread = "";
  let lastMessages = [];
  const participantNames = new Map();
  // Which roster rows, and whether the PM line, have their details open. A reload clears both, so the reader's
  // choice lives here and not in the nodes.
  const openRows = new Set();
  let pmDetailsOpen = false;
  // Bumped whenever the room view is dropped, so a late expiry timer or state read never paints another room.
  let stateEpoch = 0;
  let stateTimer = null;
  let composerReady = false;
  let controlsReady = false;
  const targets = new Map();
  let replyTarget = null;
  let pending = null;
  let sending = false;
  let controlRequest = null;
  let live = null;
  let view = "chat";
  let viewEpoch = 0;
  // The narrow layout scrolls the document and hiding the tall conversation clamps that position, so the
  // reading position is saved when the conversation is hidden and restored once it is visible again.
  let savedChatScroll = null;
  let sessionsPage = null;
  let sessionsLoading = false;
  let sessionsLoadingMore = false;
  // "Kolejne sesje" pressed while a refresh is reading; the next page follows when that read settles.
  let sessionsMoreWanted = false;
  let sessionsTimer = null;
  let catalogTimer = null;
  // Join, heartbeat, end, lane and work changes emit no event, so an open table is also re-read on a timer. A live
  // session heartbeats every 30 s against a 90 s lease: a shorter interval would mostly re-read unchanged rows, and
  // this one shows a lapsed lease at most about 30 s late for two refreshes a minute per open table.
  const SESSIONS_REFRESH_MS = 30000;
  // A first visit to Sesje can arrive while a write or a live refresh is in flight; remember the request
  // and satisfy it when that operation settles instead of leaving the view empty.
  let sessionsDeferred = null;
  // A flush asked for while a sessions read is already in flight runs when that read settles.
  let sessionsFlushPending = false;
  // The loaded items that wait for an answer: { items, next_cursor, at }, or null while nothing is known.
  let attentionPage = null;
  let attentionFailed = false;
  // How many pages a read from the start loads: one more after each "Kolejne wpisy".
  let attentionPages = 1;
  // A room, write or live refresh reads the list again only while it is owed.
  let attentionOwed = true;
  let attentionLoadingMore = false;
  // The one value this page keeps in browser storage: a per-browser request to start live events after a load or a
  // login. It carries no credential, draft or scope, and grants nothing; every start still revalidates the binding.
  const LIVE_KEY = "agent-chat.live";
  // The page reads the choice from storage once, when it loads, and acts on this value from then on: only the
  // switch changes it. A refresh, a logout and a new login keep it whether or not storage works, and a change that
  // another tab stores is adopted at the next load, never in the middle of this page.
  let liveWanted = (() => {
    try { return window.localStorage.getItem(LIVE_KEY) === "1"; } catch { return false; }
  })();
  function rememberLive(on) {
    liveWanted = on;
    try {
      if (on) window.localStorage.setItem(LIVE_KEY, "1");
      else window.localStorage.removeItem(LIVE_KEY);
    } catch { /* Storage may be blocked; the choice then lasts for this page only. */ }
  }
  let reads = 0;
  let historyEventCursor = "0";
  let historyFloor = "0";
  const KIND_LABELS = {
    message: t("Wiadomość"), status: t("Status"), question: t("Pytanie"), consultation: t("Konsultacja"), reply: t("Odpowiedź"),
    heads_up: t("Uwaga"), blocked_on: t("Zablokowany przez"), decision_needed: t("Potrzebna decyzja"), intent: t("Zamiar"),
  };
  const refusal = (error) => refusalMessage(error, t);
  const TIME_FORMAT = new Intl.DateTimeFormat(UI_LOCALE, { dateStyle: "short", timeStyle: "short" });
  const UPDATED_FORMAT = new Intl.DateTimeFormat(UI_LOCALE, { dateStyle: "short", timeStyle: "medium" });
  const displayTimestamp = (value) => formatTimestamp(value, TIME_FORMAT);

  // Secondary panels are disclosures where they would crowd the conversation: below 821 px the roster and the resource
  // observations stack under the app bar and start collapsed.
  for (const [id, query] of [["participants-details", "(max-width: 820px)"], ["room-state", "(max-width: 820px)"]]) {
    const panel = el(id);
    const media = window.matchMedia(query);
    const sync = () => { if (panel) panel.open = !media.matches; };
    sync();
    media.addEventListener("change", sync);
  }

  // Writes block the draft fields; a live refresh blocks navigation and controls but never typing.
  function writesBusy() { return pending !== null || sending || controlRequest !== null; }
  function busy() { return writesBusy() || live?.loading === true; }
  // True while `held` is no longer the owner that started the work, or the view moved on.
  function stale(held, expected, current) { return held !== expected || current !== generation; }

  function composerDraft() { return el("body").value || el("ref-key").value || targets.size || replyTarget; }

  // A live read must not blur a focused row control. The handlers themselves
  // refuse while busy(); only a write or a missing composer disables these controls.
  function syncRowControls() {
    const writable = access === "operator";
    for (const button of document.querySelectorAll(
      ".reply, .mute-session, .pm-session, .role-session, .inspector-role-btn, .resolve-thread, .choose-target",
    )) {
      button.disabled = !writable || writesBusy() || !composerReady;
      button.hidden = !writable;
    }
    for (const button of document.querySelectorAll(".show-thread, .thread-filter-chip, .open-thread-btn"))
      button.disabled = writesBusy() || !composerReady;
  }

  function syncComposer() {
    const writable = access === "operator";
    el("composer").hidden = !writable || (!composerReady && !composerDraft());
    el("room-admin").hidden = !writable;
    el("draft-fields").disabled = !writable || writesBusy();
    el("send").disabled = !writable || busy() || !composerReady;
    el("room-fields").disabled = !writable || busy() || !controlsReady;
    el("membership-fields").disabled = !writable || busy() || !composerReady;
    el("kind").disabled = !writable || replyTarget !== null;
    // A keyed thread opens only through a new post; a question or consultation (wake-eligible) never names one.
    const question = QUESTION_KINDS.has(el("kind").value);
    el("ref-key").disabled = !writable || writesBusy() || replyTarget !== null || question;
    el("ref-key-hint").textContent = replyTarget
      ? t("Odpowiedź dziedziczy wątek; klucz wątku jest niedostępny.")
      : question
        ? t("Pytanie i konsultacja nie przyjmują klucza wątku.")
        : t("Opcjonalny klucz nowego wątku.");
    el("ref-key-hint").hidden = replyTarget === null && !question;
    el("pending").hidden = pending === null;
    el("retry-write").disabled = el("abandon-write").disabled = !writable || sending;
    for (const id of ["room", "refresh", "more-messages", "more-participants", "latest"])
      el(id).disabled = busy();
    // Like the message actions below: a background read must not blur this control.
    el("more-sessions").disabled = sessionsLoadingMore || writesBusy();
    el("more-attention").disabled = attentionLoadingMore || writesBusy();
    el("more-threads").disabled = threadsLoadingMore || busy() || !composerReady;
    el("latest").hidden = historyPageStart === null || showingThreadsIndex();
    for (const id of ["thread", "apply-thread", "all-history", "mode-threads", "mode-timeline"])
      el(id).disabled = busy() || !composerReady;
    const backToThreadsBtn = el("back-to-threads");
    if (backToThreadsBtn) backToThreadsBtn.disabled = busy() || !composerReady;
    syncRowControls();
    el("targets").replaceChildren(...Array.from(targets, ([id, label]) => {
      const item = document.createElement("li");
      item.append(bdi(label), ` · ${id}`);
      return item;
    }));
    for (const row of el("participants").children) row.classList.toggle("is-target", targets.has(row.dataset.sessionId));
    const hasComposerDraft = Boolean(composerDraft());
    el("composer").classList.toggle("has-draft", hasComposerDraft);
    el("clear-draft").hidden = !hasComposerDraft;
    el("reply-target").classList.toggle("is-reply", replyTarget !== null);
    el("reply-target").textContent = replyTarget
      ? t("Odpowiedź na {id} · wątek {thread}", { id: replyTarget.id, thread: replyTarget.thread_id })
      : t("Nowy wątek");
    const roomOption = el("room").selectedOptions[0];
    el("room-title").textContent = selectedRoom && roomOption
      ? (roomOption.dataset.label || roomOption.textContent)
      : t("Wybierz pokój");
    el("live-toggle").hidden = csrf === null || el("viewer").hidden;
    el("live-toggle").disabled = live === null && (busy() || !composerReady);
    scheduleLive(live);
  }

  function clearDraft() {
    targets.clear();
    replyTarget = null;
    el("body").value = "";
    el("ref-key").value = "";
    el("kind").value = "message";
    syncComposer();
  }

  function hasDraft() {
    return composerDraft() || el("room-slug").value || el("room-label").value || el("member-session").value;
  }

  function mayDiscard() {
    if (pending) return window.confirm(t("Zapis mógł już powstać. Usunąć wyłącznie lokalną kopię próby? To nie cofa zapisu na serwerze."));
    if (controlRequest && !window.confirm(t("Zmiana administracyjna może zostać zapisana mimo opuszczenia widoku. Kontynuować?"))) return false;
    return !hasDraft() || window.confirm(t("Usunąć niezapisany szkic?"));
  }

  function invalidate(abort = true) {
    generation += 1;
    catalogEpoch += 1;
    threadsEpoch += 1;
    if (abort) requestController.abort();
    requestController = new AbortController();
    return generation;
  }

  function clearThreads({ resetFilters = false } = {}) {
    threadsPage = null;
    threadsLoadingMore = false;
    threadsEpoch += 1;
    el("threads-list").replaceChildren();
    el("threads-note").hidden = true;
    el("threads-note").textContent = "";
    el("more-threads").hidden = true;
    if (resetFilters) {
      threadsStatus = "all";
      threadsRefOnly = false;
    }
  }

  function clearSnapshot(keepSessions = false) {
    lastMessages = [];
    participantNames.clear();
    clearThreads({ resetFilters: false });
    el("messages").replaceChildren();
    el("participants").replaceChildren();
    el("pm-mark").hidden = true;
    el("room-roles").hidden = true;
    el("room-roles").replaceChildren();
    el("roster-online-toggle").hidden = true;
    if (keepSessions) markSessionsStale();
    else clearSessions();
    clearAttention();
    clearState();
    el("thread-header").hidden = true;
    el("more-messages").hidden = true;
    el("more-participants").hidden = true;
    composerReady = controlsReady = false;
    syncComposer();
  }

  // The sessions table is scope-sensitive too: clear its page and DOM with the rest of the snapshot.
  function clearSessions() {
    sessionsPage = null;
    sessionsDeferred = null;
    sessionsMoreWanted = false;
    // A read already in flight will settle against the old scope; the flush after it must run again.
    if (sessionsLoading) sessionsFlushPending = true;
    armSessions();
    el("sessions-table").querySelector("tbody").replaceChildren();
    el("sessions-count").textContent = "";
    el("sessions-updated").textContent = "";
    el("sessions-note").hidden = true;
    el("more-sessions").hidden = true;
  }

  // Drops the loaded content. The thread filter stays: only `selectThread` changes it.
  function clearRoom() {
    scopeEpoch += 1;
    clearSnapshot();
    historyCursor = historyPageStart = participantCursor = participantPageStart = null;
    composerReady = controlsReady = false;
    syncComposer();
  }

  function clearCatalog({ clearSelector = false, clearOptions = false } = {}) {
    catalogEpoch += 1;
    availableRooms = [];
    overviewSessionsFresh = false;
    el("tab-overview").hidden = true;
    el("room-rail").hidden = true;
    el("room-rail").replaceChildren();
    el("overview-view").replaceChildren();
    if (view === "overview") selectView("chat");
    if (clearSelector || clearOptions) {
      el("room-news").textContent = "";
      el("room").replaceChildren();
    }
    if (clearSelector) {
      selectedRoom = "";
      roomNews.clear();
      roomRead.clear();
    }
    armCatalog();
  }

  function lock() {
    stopLive();
    clearState();
    invalidate();
    chatMode = "timeline";
    clearThreads({ resetFilters: true });
    clearRoom();
    selectThread(null);
    syncChatModeView();
    csrf = principal = access = null;
    delete el("viewer").dataset.access;
    el("read-only-indicator").hidden = true;
    pending = controlRequest = null;
    clearDraft();
    el("write-key").textContent = el("write-status").textContent = "";
    clearCatalog({ clearSelector: true });
    el("token").value = "";
    el("room-slug").value = el("room-label").value = el("member-session").value = "";
    el("viewer").hidden = true;
    el("logout").hidden = el("live-toggle").hidden = true;
    el("app-room").hidden = true;
    el("roster-filter").value = "";
    el("roster-count").textContent = "";
    el("roster-count").removeAttribute("title");
    rosterPartial = false;
    rosterOnlineOnly = false;
    rosterOnlineExplicit = false;
    el("login").hidden = false;
    el("login-view").hidden = false;
    selectView("chat");
    savedChatScroll = null;
    el("sessions-filter").value = "";
  }

  function showSession() {
    el("viewer").hidden = false;
    el("app-room").hidden = false;
    el("logout").hidden = false;
    el("login").hidden = true;
    el("login-view").hidden = true;
  }

  async function request(path, { method = "GET", body, csrfToken, key, signal = requestController.signal } = {}) {
    const reading = method === "GET";
    if (!reading && access !== "operator" && path !== "/v1/login" && path !== "/v1/logout")
      throw new Error("READ_ONLY");
    if (reading) reads += 1;
    try {
      const response = await fetch(path, {
        method, credentials: "same-origin", cache: "no-store", redirect: "error",
        signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
        headers: body === undefined ? {} : {
          "Content-Type": "application/json", "X-CSRF-Token": csrfToken,
          ...(key ? { "Idempotency-Key": key } : {}),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      if (!response.ok) {
        const error = new Error("REQUEST_FAILED");
        error.status = response.status;
        try {
          const payload = await response.json();
          const code = payload?.error?.code;
          if (typeof code === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(code)) error.code = code;
        } catch { /* A non-JSON refusal keeps the generic message. */ }
        throw error;
      }
      return await response.json();
    } finally { if (reading) reads -= 1; scheduleLive(live); }
  }

  // A failed read discards potentially stale scope-sensitive content, never the operator's draft.
  // `saved` is a confirmed write that this read followed: the failure is appended, not substituted.
  function failed(error, current, { saved = "", denied = null } = {}) {
    if (current !== generation || pending || controlRequest) return false;
    invalidate();
    clearRoom();
    const prefix = saved ? `${saved} ` : "";
    if (error.status === 401 || error.status === 403) {
      lock();
      const reason = denied ?? (error.message === "BINDING_CHANGED"
        ? t("Sesja lub zakres zmieniły się. Zaloguj się ponownie; nie przyjmujemy innego powiązania automatycznie.")
        : t("Sesja wygasła lub dostęp został cofnięty. Zaloguj się ponownie."));
      setNotice(prefix + reason, "error");
    } else {
      clearCatalog({ clearSelector: false });
      if (error.status === 429) {
        setNotice(prefix + t("Zbyt wiele żądań lub nieudanych prób logowania. Spróbuj ponownie za minutę."), "error");
      } else {
        setNotice(prefix + t(saved
          ? "Nie udało się odczytać danych. Odśwież widok; nie wysyłaj wiadomości ponownie."
          : "Nie udało się odczytać danych. Odśwież widok lub zaloguj się ponownie."), "error");
      }
    }
    return true;
  }

  // Runs one read; returns whether it failed and was reported.
  async function read(work, current, options) {
    try { await work(); return false; } catch (error) { return failed(error, current, options); }
  }

  function roomPath(room = selectedRoom) { return `/v1/rooms/${encodeURIComponent(room)}`; }

  function senderInfo(m) {
    return participantNames.get(m.sender.session_id) ?? m.sender;
  }

  function senderName(m) {
    return m.sender.session_id === null ? "Operator" : sessionName(senderInfo(m));
  }

  // Desktop scrolls #messages; the narrow layout scrolls the document instead.
  const mobileLayout = () => window.matchMedia("(max-width: 820px)").matches;
  function messageScrollTop() { return mobileLayout() ? window.scrollY : el("messages").scrollTop; }
  function setMessageScrollTop(value) {
    if (mobileLayout()) window.scrollTo({ top: value, behavior: "auto" });
    else el("messages").scrollTop = value;
  }
  function scrollMessagesToBottom() {
    if (mobileLayout()) window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "auto" });
    else el("messages").scrollTop = el("messages").scrollHeight;
  }
  function atBottom() {
    if (mobileLayout())
      return window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 80;
    const list = el("messages");
    return list.scrollHeight - list.scrollTop - list.clientHeight < 80;
  }

  function receiptState(label, present) {
    return text("span", `${t(label)}: ${present ? t("tak") : "—"}`,
      `receipt-state ${present ? "is-present" : "is-missing"}`);
  }

  function receiptPeer(receipt) {
    const peer = participantNames.get(receipt.session_id) ?? receipt;
    return text("bdi", peer.title ? `${peer.title} · ${sessionIdentity(peer)}` : sessionIdentity(peer), "receipt-session");
  }

  function receiptLedgerRow(receipt) {
    const item = document.createElement("li");
    item.append(receiptPeer(receipt));
    item.append(receiptState(t("zapis"), Boolean(receipt.stored_at)));
    item.append(receiptState(t("przekazanie"), Boolean(receipt.handed_at)));
    item.append(receiptState("ACK", Boolean(receipt.acknowledged_at)));
    item.append(receiptState(t("odpowiedź"), Boolean(receipt.replying_message_id)));
    // Every stage renders in the expandable ledger, absent ones as "—".
    // `browser_verify_checks.py` asserts this exact set against the API row.
    item.append(text("span", t("niepewność: {reason}", { reason: receipt.uncertainty_reason ?? "—" }),
      `receipt-state ${receipt.uncertainty_reason ? "is-uncertain" : "is-missing"}`));
    item.append(text("span", t("próba: {outcome}", { outcome: formatDeliveryAttempt(receipt.delivery) }),
      "receipt-state"));
    return item;
  }

  function renderReceiptsBlock(receipts) {
    const block = document.createElement("div");
    block.className = "receipts-block";
    const summary = document.createElement("ul");
    summary.className = "receipt-summary";
    summary.setAttribute("aria-label", t("Potwierdzenia dostarczenia"));
    if (receipts.length <= RECEIPT_INLINE_LIMIT) {
      for (const receipt of receipts) {
        const status = classifyReceipt(receipt, t);
        const row = document.createElement("li");
        const pill = text("span", status.label, `receipt-pill ${status.tone}`);
        pill.dataset.receiptCode = status.code;
        row.append(receiptPeer(receipt), pill);
        summary.append(row);
      }
    } else {
      const rollup = summarizeReceipts(receipts, t);
      const row = document.createElement("li");
      row.className = "receipt-aggregate";
      const pill = text("span", rollup.label, `receipt-pill ${rollup.tone}`);
      pill.dataset.receiptCode = "aggregate";
      row.append(pill);
      summary.append(row);
    }
    block.append(summary);
    const ledger = document.createElement("details");
    ledger.className = "receipt-ledger";
    ledger.append(text("summary", t("Etapy dostarczenia ({count})", { count: receipts.length }),
      "receipt-ledger-summary"));
    const ledgerList = document.createElement("ul");
    ledgerList.className = "receipt-ledger-list";
    for (const receipt of receipts) ledgerList.append(receiptLedgerRow(receipt));
    ledger.append(ledgerList);
    block.append(ledger);
    return block;
  }

  function syncRosterFilter() {
    applyRosterFilter({
      listEl: el("participants"),
      filterInput: el("roster-filter"),
      toggleBtn: el("roster-online-toggle"),
      onlineOnly: rosterOnlineOnly,
      access,
      partial: rosterPartial,
      t,
    });
  }

  function captureReadingPosition() {
    const list = el("messages");
    // The newest page is capped, so a live read can evict the oldest entry above
    // the reader. Anchor to the first visible message, not to a raw scroll offset.
    const listBox = list.getBoundingClientRect();
    const listTop = listBox.top;
    // On a narrow viewport the document scrolls and the list box starts above
    // the viewport; "visible" means the viewport, not the list box.
    const visibleTop = Math.max(listTop, 0);
    const visibleBottom = Math.min(listBox.bottom, window.innerHeight);
    const children = Array.from(list.children);
    // Rows are flat, so a sliver of the row above is usually still in view. If that sliver were
    // the anchor and were evicted with its neighbours, the nearest survivor would land rows too
    // high. Anchor to the first row that starts in view; a row taller than the view keeps itself.
    const inView = children.filter((item) => {
      const box = item.getBoundingClientRect();
      return box.bottom > visibleTop + 1 && box.top < visibleBottom;
    });
    const anchor = inView.find((item) => item.getBoundingClientRect().top >= visibleTop - 1) ?? inView[0];
    return {
      top: messageScrollTop(),
      anchor: anchor ? {
        id: anchor.dataset.messageId,
        index: children.indexOf(anchor),
        offset: anchor.getBoundingClientRect().top - listTop,
      } : null,
    };
  }

  function restoreReadingPosition(view, follow) {
    if (follow) {
      scrollMessagesToBottom();
      return;
    }
    const list = el("messages");
    const items = Array.from(list.children);
    let anchor = null;
    let desiredOffset = 0;
    if (view.anchor) {
      anchor = items.find((node) => node.dataset.messageId === view.anchor.id);
      if (anchor) desiredOffset = view.anchor.offset;
      else if (items.length) {
        // The anchored message itself was evicted. The page is ordered oldest
        // first, so the first surviving entry is the nearest one after the
        // removed front block; anchor there at the same visual offset.
        anchor = items[0];
        desiredOffset = view.anchor.offset;
      }
    }
    if (!anchor) {
      setMessageScrollTop(view.top);
      return;
    }
    const currentOffset = anchor.getBoundingClientRect().top - list.getBoundingClientRect().top;
    setMessageScrollTop(messageScrollTop() + currentOffset - desiredOffset);
  }

  // Who, when, which kind and which thread key: the same line for a message and for an attention item.
  function messageHeader(m) {
    const operator = m.sender.session_id === null;
    const header = document.createElement("header");
    header.className = "message-header";
    header.append(text("bdi", senderName(m), "sender-name"));
    // An untitled session is already named by its identity; repeating it would only add noise.
    if (m.sender.session_id !== null && senderInfo(m).title)
      header.append(text("bdi", sessionIdentity(senderInfo(m)), "sender-identity"));
    // Only an operator publishes without a session; an agent cannot produce this shape.
    if (operator) header.append(text("span", "operator", "operator-label"));
    const time = text("time", displayTimestamp(m.created_at), "timestamp");
    time.dateTime = m.created_at;
    time.title = m.created_at; // the text is the local format; the tooltip is the exact server value
    header.append(time);
    // A plain message or reply carries no badge ("Odpowiedź na ..." already marks a reply): only the kinds that
    // mean something else (question, status, ...) are marked.
    if (m.kind !== "message" && m.kind !== "reply") header.append(text("span", KIND_LABELS[m.kind] ?? m.kind, `kind-badge kind-${m.kind}`));
    if (m.thread_ref_key) header.append(text("bdi", m.thread_ref_key, "thread-key"));
    if (m.thread_resolved_at) header.append(text("span", t("rozwiązany"), "resolved-badge"));
    return header;
  }

  function renderMessages(rows, { follow = false } = {}) {
    const position = captureReadingPosition();
    lastMessages = rows;
    reconcileRows(el("messages"), rows.map((m) => {
      const receipts = Array.isArray(m.receipts) ? m.receipts : [];
      const operator = m.sender.session_id === null;
      const item = document.createElement("li");
      item.dataset.messageId = m.id;
      item.className = `${operator ? "message-operator " : ""}msg-${m.kind}`;
      item.dataset.harness = operator ? "operator" : (senderInfo(m).harness ?? "");
      item.append(text("span", senderInitial(m.sender.session_id === null ? m.sender : senderInfo(m)), "message-avatar"));
      const main = document.createElement("div");
      main.className = "message-main";
      main.append(messageHeader(m));
      if (m.reply_to) main.append(text("p", t("Odpowiedź na {id}", { id: `${String(m.reply_to).slice(0, 8)}…` }), "reply-context"));
      const longBody = isLongBody(m.body);
      const bodyEl = text("p", m.body, longBody ? "body is-clamped" : "body");
      main.append(bodyEl);
      if (longBody) {
        const toggle = text("button", t("Pokaż całość"), "ghost compact body-toggle");
        toggle.type = "button";
        toggle.setAttribute("aria-expanded", "false");
        toggle.dataset.expandLabel = t("Pokaż całość");
        toggle.dataset.collapseLabel = t("Zwiń");
        toggle.addEventListener("click", () => {
          const expanded = bodyEl.classList.toggle("is-expanded");
          bodyEl.classList.toggle("is-clamped", !expanded);
          toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
          toggle.textContent = expanded ? toggle.dataset.collapseLabel : toggle.dataset.expandLabel;
        });
        main.append(toggle);
      }
      if (receipts.length) main.append(renderReceiptsBlock(receipts));
      const actions = document.createElement("div");
      actions.className = "message-actions";
      // The identifier belongs in the evidence disclosure, not in the label: a
      // full UUID as button text was the single loudest thing on the page.
      const button = text("button", t("Odpowiedz"), "reply");
      button.type = "button";
      button.addEventListener("click", () => {
        if (access !== "operator" || busy() || !composerReady || !mayDiscard()) return;
        clearDraft();
        replyTarget = { id: m.id, thread_id: m.thread_id, senderSession: m.sender.session_id };
        if (m.sender.session_id) targets.set(m.sender.session_id, senderName(m));
        syncComposer();
        el("body").focus();
      });
      actions.append(button);
      const show = text("button", t("Wątek"), "show-thread");
      show.type = "button";
      show.addEventListener("click", () => filterThread(m.thread_id));
      actions.append(show);
      main.append(actions);
      const evidence = document.createElement("details");
      evidence.className = "message-evidence";
      evidence.append(text("summary", t("Szczegóły techniczne"), "message-evidence-summary"));
      const grid = document.createElement("dl");
      grid.className = "evidence-grid";
      grid.append(...definition(t("ID wiadomości"), m.id));
      grid.append(...definition(t("Wątek"), m.thread_id));
      grid.append(...definition(t("Odpowiedź na"), m.reply_to ?? "—"));
      grid.append(...definition(t("Nadawca"), m.sender.session_id ?? m.sender.principal_id));
      if (m.sender.session_id && senderInfo(m).native_session_id)
        grid.append(...definition(t("Sesja natywna"), senderInfo(m).native_session_id));
      grid.append(...definition(t("Czas"), m.created_at));
      evidence.append(grid);
      if (receipts.length) {
        const full = document.createElement("ul");
        full.className = "evidence-receipts";
        for (const receipt of receipts) full.append(text("li",
          `${receipt.session_id} · ${t("zapis:")} ${receipt.stored_at ?? "—"} · ${t("przekazanie:")} ${receipt.handed_at ?? "—"} · ` +
          `ACK: ${receipt.acknowledged_at ?? "—"} · ${t("odpowiedź:")} ${receipt.replying_message_id ?? "—"} · ` +
          `${t("niepewność:")} ${receipt.uncertainty_reason ?? "—"} · ${t("próba:")} ${formatDeliveryAttempt(receipt.delivery)}`,
        ));
        evidence.append(full);
      }
      main.append(evidence);
      item.append(main);
      return item;
    }));
    restoreReadingPosition(position, follow);
    syncComposer();
  }

  function clearState() {
    stateEpoch += 1;
    clearTimeout(stateTimer);
    stateTimer = null;
    el("state-groups").replaceChildren();
  }

  function renderState(data) {
    clearTimeout(stateTimer);
    stateTimer = null;
    renderStatePanel({
      container: el("state-groups"),
      data,
      formatTime: TIME_FORMAT,
      onOpenThread: filterThread,
      t,
    });
    // Staleness comes from the server's flags; this timer only asks it again just after the soonest fresh entry lapses.
    const lives = data.entries.filter((entry) => !entry.stale).map((entry) => entry.expires_in_seconds);
    if (lives.length) {
      const epoch = stateEpoch;
      const room = selectedRoom;
      stateTimer = setTimeout(async () => {
        stateTimer = null;
        if (epoch !== stateEpoch || room !== selectedRoom) return;
        try {
          const fresh = await request(`${roomPath(room)}/state?limit=100`);
          if (epoch === stateEpoch && room === selectedRoom) renderState(fresh);
        } catch (error) {
          if (epoch !== stateEpoch) return;
          if (error.status === 401 || error.status === 403) failed(error, generation);
          else el("state-groups").replaceChildren(text("p", t("Stan zasobów niedostępny."), "meta"));
        }
      }, Math.min(...lives) * 1000 + 1500);
    }
  }

  async function roomState(current) {
    const roomId = selectedRoom;
    const epoch = stateEpoch;
    try {
      const data = await request(`${roomPath(roomId)}/state?limit=100`);
      if (current === generation && epoch === stateEpoch && roomId === selectedRoom) renderState(data);
    } catch (error) {
      // The card is advisory: only a lost session ends the view; any other failure leaves the rest readable.
      if (error.status === 401 || error.status === 403) throw error;
      if (current === generation && epoch === stateEpoch && roomId === selectedRoom)
        el("state-groups").replaceChildren(text("p", t("Stan zasobów niedostępny."), "meta"));
    }
  }

  async function participants(current, after = null) {
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    const data = await request(buildParticipantsUrl(roomId, {
      access,
      limit: 50,
      after,
      extended: access === "operator",
    }));
    if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) return;
    rosterPartial = after !== null || data.next_session_id !== null;
    const counts = renderParticipantsPanel({
      listEl: el("participants"),
      countEl: el("roster-count"),
      pmEl: el("pm-mark"),
      rolesEl: el("room-roles"),
      rows: data.participants,
      pm: data.pm ?? null,
      roles: data.roles ?? null,
      partial: rosterPartial,
      access,
      participantNames,
      targets,
      openRows,
      pmDetailsOpen,
      onPmToggle: (open) => { pmDetailsOpen = open; },
      onChoose: (sessionId, label) => {
        if (access !== "operator" || writesBusy() || !composerReady) return;
        if (targets.size === 16 && !targets.has(sessionId)) {
          setNotice(t("Można wybrać najwyżej 16 sesji."), "warn");
          return;
        }
        targets.set(sessionId, label);
        syncComposer();
      },
      onMute: muteSession,
      onSetPm: setPm,
      onSetRole: setRole,
      onOpenRef: (refKey) => filterThread(refKey),
      formatTime: TIME_FORMAT,
      t,
    });
    if (!rosterOnlineExplicit) {
      rosterOnlineOnly = access === "operator" && counts.onlineCount > 0 && counts.offlineCount > 5;
    }
    syncRosterFilter();
    // Participant names make a sender identity readable; repaint the current page once they are known.
    if (lastMessages.length) renderMessages(lastMessages, { follow: atBottom() });
    renderAttention();
    syncComposer();
    participantPageStart = after;
    participantCursor = data.next_session_id;
    el("more-participants").hidden = participantCursor === null;
  }

  function clearAttention() {
    attentionPage = null;
    attentionFailed = false;
    attentionPages = 1;
    attentionOwed = true;
    renderAttention();
  }

  // Reads the list from its start, or with `more` the page after the loaded ones. It runs inside the reads of a room,
  // write or live refresh, so their generation fences it, and a live refresh waits for a read in flight: two of these
  // never overlap. Like the state card it is advisory: only a lost session ends the view.
  async function attention(current, more = false) {
    if (!more && !attentionOwed) return;
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    if (!more) attentionOwed = false;
    const at = new Date();
    let { items, next_cursor: after } = more ? attentionPage : { items: [], next_cursor: null };
    let pages = more ? 1 : attentionPages;
    try {
      do {
        const query = new URLSearchParams({ limit: "100" });
        if (after !== null) query.set("after", after);
        const data = await request(`${roomPath(roomId)}/attention?${query}`);
        if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) break;
        if (!Array.isArray(data.items) || !(data.next_cursor === null || cursorValid(data.next_cursor)))
          throw new Error("INVALID_RESPONSE");
        items = [...items, ...data.items];
        after = data.next_cursor;
        pages -= 1;
      } while (after !== null && pages > 0);
    } catch (error) {
      if (current === generation && epoch === scopeEpoch && roomId === selectedRoom) {
        if (error.status === 401 || error.status === 403) throw error;
        attentionOwed = attentionFailed = true;
        renderAttention();
        return;
      }
    }
    if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) {
      if (roomId === selectedRoom) attentionOwed = true;
      return;
    }
    attentionPage = { items, next_cursor: after, at: more ? attentionPage.at : at };
    attentionFailed = false;
    renderAttention();
    syncComposer();
  }

  async function loadMoreAttention() {
    if (attentionLoadingMore || writesBusy() || !attentionPage?.next_cursor) return;
    attentionPages += 1;
    if (busy()) {
      // A live refresh is reading; the one after it loads the page too.
      attentionOwed = live.dirty = true;
      return;
    }
    attentionLoadingMore = true;
    syncComposer();
    // A list that is out of date is read again from its start: only that clears its warning.
    await read(() => attention(generation, !attentionFailed), generation);
    attentionLoadingMore = false;
    syncComposer();
  }

  // The count always follows the loaded items; the rows exist only while the view is open.
  function renderAttention() {
    const items = attentionPage?.items ?? [];
    const count = el("attention-count");
    count.hidden = attentionPage === null && !attentionFailed;
    count.textContent = attentionFailed ? "?" : `${items.length}${attentionPage?.next_cursor ? "+" : ""}`;
    count.title = attentionFailed ? t("Lista niedostępna. Odśwież widok.") : "";
    count.classList.toggle("chip-flag", attentionFailed || items.length > 0);
    const updated = el("attention-updated");
    updated.classList.toggle("is-stale", attentionFailed);
    updated.textContent = attentionPage === null ? "" : t(attentionFailed
      ? "Nie udało się odświeżyć listy. Dane są nieaktualne; ostatnia aktualizacja: {time}."
      : "Ostatnia aktualizacja listy: {time}.", { time: UPDATED_FORMAT.format(attentionPage.at) });
    el("attention-note").hidden = items.length > 0 || count.hidden;
    el("attention-note").textContent = attentionPage === null
      ? t("Lista niedostępna. Odśwież widok.") : t("Nic nie czeka na odpowiedź.");
    el("more-attention").hidden = !attentionPage?.next_cursor;
    const list = el("attention-list");
    const focused = list.contains(document.activeElement) ? document.activeElement.closest("li").dataset.messageId : null;
    list.replaceChildren(...(view === "attention" ? items : []).map(attentionItem));
    if (focused) list.querySelector(`li[data-message-id="${focused}"] button`)?.focus({ preventScroll: true });
  }

  function attentionItem(m) {
    const item = document.createElement("li");
    item.dataset.messageId = m.id;
    item.dataset.harness = m.sender.session_id === null ? "operator" : (senderInfo(m).harness ?? "");
    item.className = `msg-${m.kind}`;
    const main = document.createElement("div");
    main.className = "message-main";
    main.append(messageHeader(m), text("p", m.excerpt, "attention-excerpt"));
    if (m.open_recipients) {
      const waiting = document.createElement("ul");
      waiting.className = "receipt-summary";
      waiting.append(text("li", t("Nie odpowiedzieli:")), ...m.open_recipients.map((recipient) => {
        const row = document.createElement("li");
        row.append(receiptPeer(recipient), text("span", recipient.online ? "online" : "offline",
          `receipt-state ${recipient.online ? "is-present" : "is-missing"}`));
        return row;
      }));
      main.append(waiting);
    }
    const open = text("button", t("Pokaż wątek"), "secondary compact show-thread");
    open.type = "button";
    open.disabled = writesBusy() || !composerReady;
    open.addEventListener("click", () => {
      if (busy() || !composerReady) return;
      showView("chat");
      filterThread(m.thread_id);
      el("tab-chat").focus(); // the pressed button is hidden with its view
    });
    main.append(open);
    item.append(text("span", senderInitial(m.sender.session_id === null ? m.sender : senderInfo(m)), "message-avatar"), main);
    return item;
  }

  function showingThreadsIndex() {
    return chatMode === "threads" && selectedThread === null && selectedRef === null;
  }

  function syncChatModeView() {
    const indexVisible = showingThreadsIndex();
    const threadsMode = chatMode === "threads";
    el("mode-threads").classList.toggle("is-active", threadsMode);
    el("mode-threads").setAttribute("aria-pressed", String(threadsMode));
    el("mode-timeline").classList.toggle("is-active", !threadsMode);
    el("mode-timeline").setAttribute("aria-pressed", String(!threadsMode));
    el("threads-panel").hidden = !indexVisible;
    el("messages").hidden = indexVisible;
    const historyFooter = el("messages").nextElementSibling;
    if (historyFooter?.classList.contains("history-footer")) historyFooter.hidden = indexVisible;
    const activeThread = selectedThread ?? selectedRef;
    el("thread-scope").textContent = activeThread
      ? t("Wątek: {thread}", { thread: activeThread })
      : indexVisible
        ? t("Wątki pokoju")
        : t("Cała historia pokoju");
  }

  function renderThreads() {
    const items = threadsPage?.threads ?? [];
    const hasMore = Boolean(threadsPage?.has_more);
    const disabled = writesBusy() || !composerReady;
    renderThreadsFilters(el("threads-filters"), {
      status: threadsStatus,
      refOnly: threadsRefOnly,
      count: items.length,
      hasMore,
      disabled,
      onSelectStatus: (next) => {
        if (busy() || !composerReady || threadsStatus === next) return;
        threadsStatus = next;
        renderThreads();
        reloadThreadsStandalone();
      },
      onToggleRefOnly: () => {
        if (busy() || !composerReady) return;
        threadsRefOnly = !threadsRefOnly;
        renderThreads();
        reloadThreadsStandalone();
      },
      t,
    });
    renderThreadsList(el("threads-list"), items, {
      kindLabels: KIND_LABELS,
      onOpenThread: (threadId) => {
        if (busy() || !composerReady) return;
        filterThread(threadId);
      },
      formatTime: TIME_FORMAT,
      t,
    });
    const note = el("threads-note");
    if (threadsPage !== null && items.length === 0) {
      note.hidden = false;
      note.textContent = threadsStatus === "all" && !threadsRefOnly
        ? t("Brak wątków w tym pokoju.")
        : t("Brak wątków pasujących do filtra.");
    } else {
      note.hidden = true;
      note.textContent = "";
    }
    const more = el("more-threads");
    more.hidden = !hasMore;
    more.disabled = threadsLoadingMore || busy() || !composerReady;
    syncRowControls();
  }

  async function loadThreads(current, { before = null, verifyBefore = false, signal } = {}) {
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    const tEpoch = ++threadsEpoch;
    const expectedPrincipal = principal;
    const expectedCsrf = csrf;
    const expectedAccess = access;
    const status = threadsStatus;
    const refOnly = threadsRefOnly;
    if (!expectedPrincipal || !expectedCsrf || !expectedAccess) {
      throw Object.assign(new Error("BINDING_CHANGED"), { status: 401 });
    }
    const staleThreads = () => current !== generation || epoch !== scopeEpoch || tEpoch !== threadsEpoch
      || roomId !== selectedRoom || principal !== expectedPrincipal
      || csrf !== expectedCsrf || access !== expectedAccess;
    if (verifyBefore) {
      await assertBoundSession(expectedPrincipal, expectedCsrf, expectedAccess, { signal });
      if (staleThreads()) return;
    }
    const data = await request(buildThreadsUrl(roomId, { status, refOnly, before, limit: 50 }), { signal });
    if (staleThreads()) return;
    await assertBoundSession(expectedPrincipal, expectedCsrf, expectedAccess, { signal });
    if (staleThreads()) return;
    if (!Array.isArray(data.threads) || !(data.next_cursor === null || cursorValid(data.next_cursor))) {
      throw new Error("INVALID_THREADS_RESPONSE");
    }
    if (before !== null && threadsPage) {
      const seen = new Set(threadsPage.threads.map((item) => item.thread_id));
      threadsPage = {
        ...data,
        threads: [...threadsPage.threads, ...data.threads.filter((item) => !seen.has(item.thread_id))],
      };
    } else {
      threadsPage = data;
    }
    renderThreads();
  }

  async function reloadThreadsStandalone() {
    if (!selectedRoom || busy() || !composerReady) return;
    const current = generation;
    const expectedEpoch = scopeEpoch;
    const expectedRoom = selectedRoom;
    const expectedPrincipal = principal;
    const expectedCsrf = csrf;
    const myEpoch = threadsEpoch + 1;
    try {
      await loadThreads(current, { verifyBefore: true });
    } catch (error) {
      if (error.message === "BINDING_CHANGED" && !pending && !controlRequest
          && principal === expectedPrincipal && csrf === expectedCsrf) {
        lock();
        setNotice(t("Sesja lub zakres zmieniły się. Zaloguj się ponownie; nie przyjmujemy innego powiązania automatycznie."), "error");
        return;
      }
      if (current !== generation || expectedEpoch !== scopeEpoch || expectedRoom !== selectedRoom) return;
      if (error.status !== 401 && error.status !== 403 && myEpoch !== threadsEpoch) return;
      if (error.name === "AbortError") return;
      failed(error, current);
    }
  }

  async function loadMoreThreads() {
    if (!selectedRoom || !threadsPage?.has_more || !threadsPage.next_cursor
        || threadsLoadingMore || busy() || !composerReady) return;
    const current = generation;
    const expectedEpoch = scopeEpoch;
    const expectedRoom = selectedRoom;
    const expectedPrincipal = principal;
    const expectedCsrf = csrf;
    const basePage = threadsPage;
    threadsLoadingMore = true;
    renderThreads();
    try {
      await loadThreads(current, { before: basePage.next_cursor, verifyBefore: true });
    } catch (error) {
      if (error.message === "BINDING_CHANGED" && !pending && !controlRequest
          && principal === expectedPrincipal && csrf === expectedCsrf) {
        lock();
        setNotice(t("Sesja lub zakres zmieniły się. Zaloguj się ponownie; nie przyjmujemy innego powiązania automatycznie."), "error");
        return;
      }
      if (current !== generation || expectedEpoch !== scopeEpoch || expectedRoom !== selectedRoom) return;
      if (error.status === 401 || error.status === 403) {
        failed(error, current);
        return;
      }
      setNotice(t("Nie udało się pobrać kolejnej strony wątków. Spróbuj ponownie."), "error");
    } finally {
      threadsLoadingMore = false;
      if (threadsPage) renderThreads();
    }
  }

  function setChatMode(next) {
    if (busy() || !composerReady) return;
    if (next === "threads") {
      if (selectedThread !== null || selectedRef !== null) {
        backToThreads();
        return;
      }
      chatMode = "threads";
      syncChatModeView();
      syncComposer();
      reloadThreadsStandalone();
      return;
    }
    chatMode = "timeline";
    syncChatModeView();
    syncComposer();
    if (selectedThread === null && selectedRef === null && historyPageStart === null) {
      scrollMessagesToBottom();
    }
  }

  function backToThreads() {
    if (busy() || !composerReady) return;
    chatMode = "threads";
    return filterThread(null);
  }

  function selectThread(thread) {
    const isRef = thread !== null && REF_KEY.test(thread);
    selectedThread = isRef ? null : thread;
    selectedRef = isRef ? thread : null;
    threadSeen = false;
    el("thread").value = thread ?? "";
    syncChatModeView();
  }

  // Reports a settled read. A thread that this read found gone stays part of the report.
  function settled(message, tone = null) {
    setNotice(lostThread ? `${message} ${lostThread}` : message, lostThread ? "warn" : tone);
  }

  async function history(current, before = null) {
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    lostThread = "";
    const query = new URLSearchParams({ limit: "50", before: before ?? NEWEST });
    if (selectedThread !== null) query.set("thread_id", selectedThread);
    else if (selectedRef !== null) query.set("ref_key", selectedRef);
    const data = await request(`${roomPath(roomId)}/history?${query}`);
    if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) return;
    if (![data.next_cursor, data.retained_floor, data.position].every(cursorValid)) throw new Error("INVALID_HISTORY_CURSOR");
    if (threadSeen && before === null && !data.messages.length) {
      // Retention or expiry removed every message of the selected thread.
      selectThread(null);
      await history(current);
      if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) return;
      if (showingThreadsIndex()) await loadThreads(current);
      if (current !== generation || epoch !== scopeEpoch || roomId !== selectedRoom) return;
      lostThread = t("Wybrany wątek już nie istnieje w tym pokoju. Pokazano całą historię pokoju.");
      setNotice(lostThread, "warn");
      return;
    }
    threadSeen ||= data.messages.length > 0 && (selectedThread !== null || selectedRef !== null);
    historyEventCursor = data.position;
    roomRead.set(roomId, data.position);
    historyFloor = data.retained_floor;
    const follow = before === null && atBottom();
    renderMessages(data.messages, { follow });
    renderThreadHeader(data.messages);
    historyPageStart = before;
    historyCursor = data.has_more ? data.next_cursor : null;
    el("more-messages").hidden = historyCursor === null;
    el("latest").hidden = historyPageStart === null;
  }

  // One thread, shown with its key and resolution state. The button posts the opposite state through `control`.
  function renderThreadHeader(messages) {
    const header = el("thread-header");
    header.replaceChildren();
    header.hidden = selectedThread === null && selectedRef === null;
    if (header.hidden) return;
    if (chatMode === "threads") {
      const back = text("button", t("← Wątki"), "ghost compact back-to-threads");
      back.id = "back-to-threads";
      back.type = "button";
      back.disabled = busy() || !composerReady;
      back.addEventListener("click", backToThreads);
      header.append(back);
    }
    const first = messages[0];
    if (!first) {
      header.append(t("Brak wiadomości w tym wątku."));
      return;
    }
    const resolved = Boolean(first.thread_resolved_at);
    const threadState = resolved
      ? t("rozwiązany {time}", { time: first.thread_resolved_at })
      : t("otwarty");
    header.append(`${t("Klucz:")} `, first.thread_ref_key ? bdi(first.thread_ref_key) : t("brak"),
      ` · ${t("stan:")} ${threadState} `);
    const button = text("button", resolved ? t("Otwórz ponownie") : t("Oznacz jako rozwiązany"), "resolve-thread");
    button.type = "button";
    button.disabled = access !== "operator" || busy() || !composerReady;
    button.hidden = access !== "operator";
    button.addEventListener("click", () => control(`/v1/threads/${first.thread_id}/resolution`, { resolved: !resolved }, {
      matches: (data) => data.thread_id === first.thread_id && data.resolved === !resolved,
      success: () => t("Potwierdzono zapis: wątek {state}. Rozwiązanie nie blokuje pisania.", {
        state: resolved ? t("otwarty ponownie") : t("oznaczony jako rozwiązany"),
      }),
      label: "rozwiązania wątku",
    }));
    header.append(button);
    if (threadConsultationClosed(first)) {
      const alert = document.createElement("div");
      alert.className = "thread-consultation-alert";
      alert.setAttribute("role", "status");
      alert.textContent = t(
        "Konsultacja zamknięta ({used} odpowiedzi agentów) — dalsze wybudzenia wymagają wiadomości operatora.",
        { used: first.thread_agent_replies ?? 0 },
      );
      header.append(alert);
    }
  }

  async function filterThread(thread) {
    if (busy() || !composerReady) return;
    if (thread !== null && !uuid(thread) && !REF_KEY.test(thread)) {
      setNotice(t("Podaj poprawny UUID wątku, klucz wątku albo pozostaw puste pole."), "error");
      return;
    }
    const current = invalidate();
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    selectThread(thread);
    el("thread-header").hidden = true;
    el("messages").replaceChildren();
    historyCursor = historyPageStart = null;
    el("more-messages").hidden = true;
    el("latest").hidden = true;
    syncComposer();
    setNotice(t("Odczyt historii…"), "info");
    await read(async () => {
      const tasks = [history(current)];
      if (showingThreadsIndex()) tasks.push(loadThreads(current));
      await Promise.all(tasks);
      if (current === generation && epoch === scopeEpoch && roomId === selectedRoom)
        setNotice(t("Migawka historii. Filtr nie zmienia szkicu ani odbiorców."), "info");
    }, current);
  }

  async function latestHistory() {
    if (busy() || !composerReady || historyPageStart === null) return;
    const current = invalidate();
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    el("latest").disabled = true;
    setNotice(t("Powrót do najnowszych…"), "info");
    await read(async () => {
      await history(current);
      if (current === generation && epoch === scopeEpoch && roomId === selectedRoom) {
        scrollMessagesToBottom();
        settled(t("Migawka historii. Filtr nie zmienia szkicu ani odbiorców."), "info");
      }
    }, current);
    syncComposer();
  }

  async function control(path, payload, { matches, success, label, updateRooms = false }) {
    if (access !== "operator" || busy() || !controlsReady) return;
    const current = invalidate();
    const attempt = Object.freeze({ csrfToken: csrf });
    const after = participantPageStart;
    const historyAfter = historyPageStart;
    controlRequest = attempt;
    attentionOwed = true;
    syncComposer();
    let confirmed = false;
    setNotice(t("Zapisywanie zmiany…"), "info");
    try {
      const data = await request(path, { method: "POST", body: payload, csrfToken: attempt.csrfToken });
      if (stale(controlRequest, attempt, current)) return;
      if (!matches(data)) throw new Error("UNCONFIRMED_CONTROL");
      confirmed = true;
      if (updateRooms) {
        await roomOptions(current, { details: false, includeSessions: false });
        if (stale(controlRequest, attempt, current)) return;
        if (access === "operator" && availableRooms.length > 1) {
          await roomOptions(current, { details: true, includeSessions: view === "overview", verifyBefore: false });
        }
      } else if (access === "operator" && availableRooms.length > 1) {
        await roomOptions(current, { details: true, includeSessions: view === "overview" });
      } else {
        overviewSessionsFresh = false;
      }
      if (stale(controlRequest, attempt, current)) return;
      if (selectedRoom) await Promise.all([
        participants(current, after),
        history(current, historyAfter),
        roomState(current),
        attention(current),
        ...(showingThreadsIndex() ? [loadThreads(current)] : []),
      ]);
      if (stale(controlRequest, attempt, current)) return;
      controlsReady = true;
      settled(success(data), "success");
      return data;
    } catch (error) {
      if (stale(controlRequest, attempt, current)) return;
      controlRequest = null;
      const result = confirmed
        ? t("Zapis {label} potwierdzony, ale odczyt stanu niedostępny.", { label: t(label) })
        : t("Zmiana {label} niepotwierdzona.", { label: t(label) });
      const detail = !confirmed && error.status !== 401 && error.status !== 403 ? refusal(error) : "";
      if (error.status === 401 || error.status === 403) {
        failed(error, current);
        setNotice(`${result} ${t("Dostęp wygasł lub został cofnięty. Zaloguj się ponownie.")}`, "error");
      } else if (detail && PRESERVE_ON_REFUSAL.has(error.code)) {
        // These refusals cannot mask a revoked room or session scope.
        setNotice(`${result} ${detail}`, "error");
      } else {
        invalidate();
        clearRoom();
        clearCatalog({ clearOptions: true });
        setNotice(detail
          ? `${result} ${detail} ${t("Odśwież stan przed następną decyzją.")}`
          : `${result} ${t("Odśwież stan przed następną decyzją; nie ponawiamy operacji automatycznie.")}`, "error");
      }
    } finally {
      if (controlRequest === attempt) controlRequest = null;
      flushSessions();
      syncComposer();
    }
  }

  function muteSession(session, muted) {
    if (access !== "operator" || !composerReady || !uuid(session) || typeof muted !== "boolean") return;
    return control(`/v1/sessions/${session}/mute`, { muted }, {
      matches: (data) => data.session_id === session && data.muted === muted,
      success: () => t("Potwierdzono zapis mute={muted} dla {session}. Lista pokazuje późniejszy odczyt; stop i Plan Mode pozostają niezależne.", { muted, session }),
      label: "mute",
    });
  }

  // Operator only, through the existing login. The route is idempotent per call and carries no authority.
  function setPm(session, pm) {
    if (access !== "operator" || !composerReady || !uuid(session) || typeof pm !== "boolean") return;
    const targetRoom = selectedRoom;
    return control(`${roomPath(targetRoom)}/pm`, { session_id: session, pm }, {
      matches: (data) => data.room_id === targetRoom && (pm ? data.pm?.session_id === session : data.pm === null),
      success: () => pm
        ? t("Potwierdzono zapis: znacznik PM ma {session}. Znacznik nie nadaje uprawnień.", { session })
        : t("Potwierdzono zapis: znacznik PM zdjęty z {session}.", { session }),
      label: "znacznika PM",
    });
  }

  function selectView(next) {
    viewEpoch += 1;
    const effective = next === "overview" && (access !== "operator" || availableRooms.length <= 1) ? "chat" : next;
    view = effective;
    for (const name of ["overview", "chat", "sessions", "attention"]) {
      el(`${name}-view`).hidden = name !== effective;
      el(`tab-${name}`).setAttribute("aria-selected", String(name === effective));
    }
    renderAttention();
  }

  async function refreshOverviewSnapshot() {
    const current = generation;
    const catalogCurrent = catalogEpoch + 1;
    const expectedPrincipal = principal;
    const expectedCsrf = csrf;
    try {
      await roomOptions(current, { details: true, includeSessions: true });
    } catch (error) {
      if (error.message === "BINDING_CHANGED" && !pending && !controlRequest
          && principal === expectedPrincipal && csrf === expectedCsrf) {
        lock();
        setNotice(t("Sesja lub zakres zmieniły się. Zaloguj się ponownie; nie przyjmujemy innego powiązania automatycznie."), "error");
        return;
      }
      if (catalogCurrent !== catalogEpoch) return;
      failed(error, current);
    }
  }

  function showView(next) {
    if (view === "chat" && next !== "chat") savedChatScroll = messageScrollTop();
    selectView(next);
    if (next === "chat" && savedChatScroll !== null) {
      setMessageScrollTop(savedChatScroll);
      savedChatScroll = null;
    }
    if (next === "sessions") requestSessions();
    else armSessions();
    armCatalog();
    if (next === "overview" && access === "operator" && availableRooms.length > 1) {
      if (live !== null) {
        live.catalogDirty = true;
        scheduleLive(live, 0);
      } else if (!overviewSessionsFresh && !busy() && controlsReady) {
        refreshOverviewSnapshot();
      }
    }
  }

  // Join, heartbeat, end, lane and work emit no event, so refresh the multi-room catalog periodically while visible.
  function catalogLive() {
    return live !== null && access === "operator" && availableRooms.length > 1
      && !document.hidden && (view === "overview" || view === "chat");
  }

  function armCatalog({ reset = false } = {}) {
    if (!catalogLive()) {
      clearTimeout(catalogTimer);
      catalogTimer = null;
      return;
    }
    if (reset || catalogTimer === null) {
      clearTimeout(catalogTimer);
      catalogTimer = setTimeout(refreshCatalog, SESSIONS_REFRESH_MS);
    }
  }

  function refreshCatalog() {
    clearTimeout(catalogTimer);
    catalogTimer = null;
    if (!catalogLive()) return;
    live.catalogDirty = true;
    scheduleLive(live);
  }

  // The open table follows live events only while the page is visible; otherwise it stays a dated snapshot.
  function sessionsLive() {
    return live !== null && view === "sessions" && !document.hidden && sessionsPage !== null;
  }

  function armSessions() {
    clearTimeout(sessionsTimer);
    sessionsTimer = sessionsLive() ? setTimeout(refreshSessions, SESSIONS_REFRESH_MS) : null;
  }

  // Asks for the loaded pages again; the flush after the next successful live refresh reads them. The page count is
  // taken when that read starts, because the operator can load another page before it. A visit that is still owed
  // stays a visit.
  function queueSessions() {
    if (sessionsLive()) sessionsDeferred = { room: selectedRoom, automatic: sessionsDeferred?.automatic ?? true };
  }

  // Goes through the live refresh, which revalidates the binding and scope before anything is shown.
  function refreshSessions() {
    if (!sessionsLive()) return;
    queueSessions();
    live.dirty = true;
    scheduleLive(live);
  }

  function markSessionsStale() {
    if (!sessionsPage) return;
    sessionsPage.stale = true;
    renderSessionsUpdated();
  }

  function requestSessions(pages = 1) {
    if (!selectedRoom) return;
    sessionsMoreWanted = false;
    // The request belongs to the room, not to the read that happened to be in flight when the operator
    // opened the tab: stopping or retrying a live refresh must not discard it.
    sessionsDeferred = { room: selectedRoom, pages, automatic: false };
    flushSessions();
  }

  async function flushSessions() {
    if (view !== "sessions" || !selectedRoom) {
      sessionsDeferred = null;
      return;
    }
    if (sessionsDeferred && sessionsDeferred.room !== selectedRoom) sessionsDeferred = null;
    if (busy()) return;
    if (sessionsLoading) {
      sessionsFlushPending = true;
      return;
    }
    // Only a visit may read by itself. Every other read needs an open stream, which exists only after a live refresh
    // has revalidated the binding and the scope; none is owed while the table still belongs to this scope.
    if (sessionsDeferred?.automatic === false
      || (live !== null && live.source !== null && (sessionsDeferred || sessionsPage === null))) {
      const owed = sessionsDeferred;
      const done = await loadSessions(selectedRoom, scopeEpoch, owed?.pages ?? sessionsPage?.pages ?? 1);
      // A request made while this read was in flight is still owed.
      if (done && sessionsDeferred === owed) sessionsDeferred = null;
    }
    if (sessionsMoreWanted) loadMoreSessions();
  }

  // Reads the first `pages` pages and shows them together. Returns whether the request is settled: shown, or failed
  // with the older table kept.
  async function loadSessions(room, epoch, pages) {
    if (!selectedRoom || room !== selectedRoom || sessionsLoading) return false;
    sessionsLoading = true;
    const current = generation;
    const at = new Date();
    let done = false;
    let reported = false;
    try {
      const participants = [];
      let data;
      let count = 0;
      do {
        data = await request(buildParticipantsUrl(room, { limit: 100, after: count ? data.next_session_id : null }));
        // A harmless live-refresh restart bumps the generation; only a real scope change discards this read.
        if (room !== selectedRoom || epoch !== scopeEpoch) return false;
        if (!Array.isArray(data.participants)) throw new Error("INVALID_RESPONSE");
        participants.push(...data.participants);
        count += 1;
      } while (data.next_session_id && count < pages);
      sessionsPage = { ...data, participants, pages: count, at, stale: false };
      renderSessions();
      done = true;
    } catch (error) {
      const superseded = current !== generation || room !== selectedRoom || epoch !== scopeEpoch;
      if (!superseded && sessionsPage !== null && error.status !== 401 && error.status !== 403) {
        // The older table is still useful while it says that it is old. The timer or the next event reads again.
        markSessionsStale();
        done = reported = true;
      } else {
        reported = failed(error, current);
      }
    } finally {
      sessionsLoading = false;
      armSessions();
      if (reported) {
        // The failure already told the operator to refresh; enqueuing its own replacement here would
        // loop on the same failing endpoint, so the next attempt needs that explicit refresh.
        sessionsFlushPending = false;
      } else if (sessionsFlushPending) {
        sessionsFlushPending = false;
        flushSessions();
      }
    }
    return done;
  }

  async function loadMoreSessions() {
    sessionsMoreWanted = false;
    if (!selectedRoom || !sessionsPage?.next_session_id || sessionsLoadingMore) return;
    if (sessionsLoading || busy()) {
      sessionsMoreWanted = true;
      return;
    }
    const room = selectedRoom;
    const epoch = scopeEpoch;
    const basePage = sessionsPage;
    const after = basePage.next_session_id;
    sessionsLoadingMore = true;
    renderSessions();
    try {
      const data = await request(buildParticipantsUrl(room, { limit: 100, after }));
      // Append only to the exact snapshot this request extended. A revisit of
      // Sessions may have replaced it while the request was in flight.
      if (room !== selectedRoom || epoch !== scopeEpoch || sessionsPage !== basePage) return;
      if (!Array.isArray(data.participants)) throw new Error("INVALID_RESPONSE");
      const seen = new Set(basePage.participants.map((person) => person.session_id));
      sessionsPage = {
        ...basePage,
        participants: [
          ...basePage.participants,
          ...data.participants.filter((person) => !seen.has(person.session_id)),
        ],
        next_session_id: data.next_session_id,
        pages: basePage.pages + 1,
        roles: data.roles ?? basePage.roles,
        pm: data.pm ?? basePage.pm,
      };
      renderSessions();
    } catch (error) {
      // A failed later page is not a failed snapshot. Ignore it when a newer
      // snapshot replaced this one; keep access refusals fail-closed.
      if (room !== selectedRoom || epoch !== scopeEpoch || sessionsPage !== basePage) return;
      if (error.status === 401 || error.status === 403) {
        failed(error, generation);
        return;
      }
      setNotice(t("Nie udało się pobrać kolejnej strony sesji. Spróbuj ponownie."), "error");
    } finally {
      sessionsLoadingMore = false;
      if (sessionsPage) renderSessions();
    }
  }

  async function setRole(session, role, assigned) {
    if (access !== "operator" || busy() || !uuid(session) || !ROLE_ORDER.includes(role)) return;
    const targetRoom = selectedRoom;
    const label = ROLE_LABELS[role] ?? role;
    const result = await control(`${roomPath(targetRoom)}/roles`, { role, session_id: session, assigned }, {
      matches: (data) => data.room_id === targetRoom
        && (assigned ? data.roles?.[role]?.session_id === session : data.roles?.[role] === null),
      success: () => assigned
        ? t("Potwierdzono: {label} ma {session}. Znacznik nie nadaje uprawnień.", { label, session })
        : t("Potwierdzono: znacznik {label} zdjęty z {session}.", { label, session }),
      label: t("znacznika {role}", { role: label }),
    });
    if (result && view === "sessions") requestSessions(sessionsPage?.pages);
  }

  function sessionCell(person) {
    const cell = document.createElement("td");
    const name = document.createElement("span");
    name.className = "session-name";
    name.append(bdi(sessionName(person)));
    cell.append(name, text("span", person.session_id, "session-id"));
    if (person.label && person.label !== person.session_id) {
      cell.append(text("span", person.label, "session-meta"));
    }
    return cell;
  }

  function workCell(person) {
    const cell = document.createElement("td");
    const work = person.repositories && typeof person.repositories === "object" ? person.repositories : {};
    const forges = Object.entries(work).filter(([, repos]) => Array.isArray(repos) && repos.length > 0);
    if (!forges.length) {
      cell.append(text("span", "—", "session-meta"));
      return cell;
    }
    for (const [forge, repos] of forges) {
      cell.append(text("span", forge, "work-forge"));
      const list = document.createElement("ul");
      list.className = "work-list";
      for (const repo of repos.slice(0, 8)) {
        const item = document.createElement("li");
        item.append(bdi(repo));
        list.append(item);
      }
      if (repos.length > 8) list.append(text("li", `+${repos.length - 8}`, "session-meta"));
      cell.append(list);
    }
    return cell;
  }

  function rolesCell(person, roles) {
    const cell = document.createElement("td");
    cell.className = "role-cell";
    for (const role of ROLE_ORDER) {
      const block = roles?.[role];
      if (block && block.session_id === person.session_id) {
        cell.append(text("span", ROLE_LABELS[role], `role-badge${role === "pm" ? " is-pm" : ""}`));
      }
    }
    if (!cell.childNodes.length) cell.append(text("span", "—", "session-meta"));
    if (access !== "operator") return cell;
    const details = document.createElement("details");
    details.className = "role-controls";
    details.append(text("summary", t("Zmień rolę")));
    for (const role of ROLE_ORDER) {
      const held = roles?.[role]?.session_id === person.session_id;
      const row = document.createElement("div");
      row.className = "role-row";
      row.append(text("span", ROLE_LABELS[role]));
      const button = document.createElement("button");
      button.type = "button";
      button.className = "role-session";
      button.dataset.role = role;
      button.textContent = held ? t("Zdejmij") : t("Nadaj");
      button.setAttribute("aria-label", `${held ? t("Zdejmij") : t("Nadaj")} ${ROLE_LABELS[role]}`);
      button.addEventListener("click", () => setRole(person.session_id, role, !held));
      row.append(button);
      details.append(row);
    }
    cell.append(details);
    return cell;
  }

  function stateCell(person) {
    const cell = document.createElement("td");
    // Liveness and the observed native state are separate facts. A live lease
    // with `unknown` must not be rendered as a positive idle claim.
    const state = !person.online
      ? t("offline")
      : { busy: t("online, pracuje"), idle: t("online, bezczynna") }[person.native_state] ?? t("online, stan nieznany");
    cell.append(text("span", state, "state-line"));
    const flags = [];
    if (person.stopped) flags.push("stop");
    if (person.plan_mode) flags.push("Plan Mode");
    if (person.muted) flags.push(t("wyciszona"));
    if (flags.length) cell.append(text("span", flags.join(" · "), "state-line"));
    return cell;
  }

  function laneCell(person) {
    const cell = document.createElement("td");
    if (!person.lane) {
      cell.append(text("span", "—", "session-meta"));
      return cell;
    }
    cell.append(bdi(person.lane));
    const age = formatAge(person.lane_age_seconds);
    if (age) cell.append(text("span", t("od {age}", { age }), "session-meta"));
    return cell;
  }

  function activityCell(person) {
    const cell = document.createElement("td");
    cell.append(text("span", person.last_published_at ? displayTimestamp(person.last_published_at) : "—", "state-line"));
    const count = Number(person.messages_24h) || 0;
    cell.append(text("span", t("{count} w 24 h", { count }), "session-meta"));
    return cell;
  }

  function prsCell(person) {
    const cell = document.createElement("td");
    const prs = Array.isArray(person.announced_prs) ? person.announced_prs : [];
    if (!prs.length) {
      cell.append(text("span", "—", "session-meta"));
      return cell;
    }
    const list = document.createElement("ul");
    list.className = "pr-list";
    for (const pr of prs.slice(0, 3)) {
      const item = document.createElement("li");
      item.append(text("bdi", `${pr.repository}#${pr.number}`, ""));
      list.append(item);
    }
    if (prs.length > 3) list.append(text("li", `+${prs.length - 3}`, "session-meta"));
    cell.append(list);
    return cell;
  }

  function renderSessionsUpdated() {
    const line = el("sessions-updated");
    const time = UPDATED_FORMAT.format(sessionsPage.at);
    line.classList.toggle("is-stale", sessionsPage.stale);
    line.textContent = sessionsPage.stale
      ? t("Nie udało się odświeżyć listy. Dane są nieaktualne; ostatnia aktualizacja: {time}.", { time })
      : t("Ostatnia aktualizacja listy: {time}.", { time });
  }

  function renderSessions() {
    if (!sessionsPage) return;
    renderSessionsUpdated();
    const query = el("sessions-filter").value.trim().toLowerCase();
    const roles = sessionsPage.roles ?? { pm: sessionsPage.pm ?? null, github_pm: null, delivery_manager: null };
    const rows = Array.isArray(sessionsPage.participants) ? sessionsPage.participants : [];
    const ordered = [...rows].sort((a, b) => {
      if (a.online !== b.online) return a.online ? -1 : 1;
      return sessionName(a).localeCompare(sessionName(b), UI_LOCALE);
    });
    const body = el("sessions-table").querySelector("tbody");
    const visible = new Set();
    const built = ordered.map((person) => {
      const repositories = person.repositories && typeof person.repositories === "object" ? person.repositories : {};
      const search = [
        sessionName(person), sessionIdentity(person), person.session_id, person.harness ?? "", person.host ?? "",
        person.lane ?? "", ...Object.values(repositories).flat().filter((repo) => typeof repo === "string"),
      ].join(" ").toLowerCase();
      const row = document.createElement("tr");
      row.dataset.sessionId = person.session_id;
      if (search.includes(query)) visible.add(person.session_id);
      row.append(
        sessionCell(person),
        (() => { const cell = document.createElement("td"); cell.append(text("span", person.harness ?? "—", "chip")); return cell; })(),
        (() => { const cell = document.createElement("td"); cell.append(text("span", person.host ?? "—", "")); return cell; })(),
        stateCell(person),
        laneCell(person),
        workCell(person),
        rolesCell(person, roles),
        activityCell(person),
        prsCell(person),
      );
      return row;
    });
    if (!ordered.length) {
      const row = document.createElement("tr");
      row.className = "empty-row";
      const cell = document.createElement("td");
      cell.colSpan = 9;
      cell.textContent = t("Brak sesji w tym pokoju.");
      row.append(cell);
      built.push(row);
    }
    reconcileRows(body, built);
    for (const row of body.querySelectorAll("tr[data-session-id]")) row.hidden = !visible.has(row.dataset.sessionId);
    syncRowControls();
    el("sessions-count").textContent = t("{shown} z {total}", { shown: visible.size, total: rows.length });
    const note = el("sessions-note");
    const next = Boolean(sessionsPage.next_session_id);
    note.hidden = !next;
    note.textContent = next
      ? t("Wczytano {count} sesji. Filtr obejmuje wczytane wiersze; pobierz kolejną stronę, aby szukać dalej.", { count: rows.length })
      : "";
    const more = el("more-sessions");
    more.hidden = !next;
    more.disabled = sessionsLoadingMore || writesBusy();
  }

  el("create-room").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (access !== "operator" || busy() || !controlsReady) return;
    const slug = el("room-slug").value;
    const label = el("room-label").value;
    if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(slug) || !label || [...label].length > 128 || /[\x00-\x1f\x7f]/.test(label)) {
      setNotice(t("Niepoprawny identyfikator lub nazwa pokoju."), "error");
      return;
    }
    const result = await control("/v1/rooms", { slug, label }, {
      matches: (data) => uuid(data.id) && data.slug === slug && data.label === label,
      success: (data) => t("Pokój zapisany: {id}. Wybierz go na liście pokoi.", { id: data.id }),
      label: "pokoju",
      updateRooms: true,
    });
    if (result) { el("room-slug").value = el("room-label").value = ""; }
  });

  el("join-room").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (access !== "operator" || busy() || !composerReady) return;
    const session = el("member-session").value.trim().toLowerCase();
    const targetRoom = selectedRoom;
    if (!uuid(session)) { setNotice(t("Podaj dokładny UUID sesji."), "error"); return; }
    const result = await control(`${roomPath(targetRoom)}/memberships`, { session_id: session }, {
      matches: (data) => data.room_id === targetRoom && data.session_id === session,
      success: () => t("Członkostwo zapisane: {session}. Uprawnienia poświadczenia nie zostały rozszerzone.", { session }),
      label: "członkostwa",
    });
    if (result) el("member-session").value = "";
  });

  async function openRoom(roomId, targetView = "chat") {
    if (!roomId) return;
    if (roomId === selectedRoom) {
      showView(targetView);
      return;
    }
    if (busy() || !mayDiscard()) return;
    const navEpoch = viewEpoch;
    el("room").value = roomId;
    const loaded = await room();
    if (loaded && navEpoch === viewEpoch && selectedRoom === roomId) showView(targetView);
  }

  // Reads the room chosen in the list. `saved` reports a write that this read follows;
  // `keep` re-reads the same room without discarding its draft.
  async function room(saved = "", keep = false) {
    const current = invalidate();
    const changed = selectedRoom !== el("room").value;
    if (changed) {
      selectThread(null);
      clearThreads({ resetFilters: true });
      rosterOnlineOnly = false;
      rosterOnlineExplicit = false;
      savedChatScroll = null;
    }
    selectedRoom = el("room").value;
    markRooms();
    clearRoom();
    if (!keep) clearDraft();
    if (!selectedRoom) {
      stopLive();
      controlsReady = true;
      syncComposer();
      return false;
    }
    const roomId = selectedRoom;
    const epoch = scopeEpoch;
    setNotice(saved ? `${saved} ${t("Odczyt pokoju…")}` : t("Odczyt pokoju…"), "info");
    const failedRead = await read(async () => {
      await Promise.all([
        participants(current),
        history(current),
        roomState(current),
        attention(current),
        ...(showingThreadsIndex() ? [loadThreads(current)] : []),
      ]);
      if (current === generation && epoch === scopeEpoch && roomId === selectedRoom) {
        el("viewer").hidden = false;
        composerReady = controlsReady = true;
        syncComposer();
        // The composer changes the list height; keep the newest page at its true bottom.
        if (historyPageStart === null) scrollMessagesToBottom();
        settled(saved || t("Migawka historii. Odczyt nie potwierdza przetworzenia wiadomości."), saved ? "success" : "info");
        if (view === "sessions") requestSessions();
        resumeLive();
        if (view === "overview" && access === "operator" && availableRooms.length > 1
            && live === null && !overviewSessionsFresh) {
          refreshOverviewSnapshot();
        }
      }
    }, current, { saved });
    return !failedRead && current === generation && epoch === scopeEpoch && roomId === selectedRoom
      && csrf !== null && selectedRoom !== "";
  }

  function renderNavigation() {
    const showOverview = access === "operator" && availableRooms.length > 1;
    el("tab-overview").hidden = !showOverview;
    renderRoomRail(el("room-rail"), availableRooms, {
      selectedRoom,
      roomNews,
      roomRead,
      access,
      onSelectRoom: (id) => openRoom(id, "chat"),
      t,
    });
    if (showOverview) {
      renderOverview(el("overview-view"), availableRooms, {
        selectedRoom,
        roomNews,
        roomRead,
        onOpenRoom: (id) => openRoom(id, "chat"),
        onOpenAttention: (id) => openRoom(id, "attention"),
        formatTime: TIME_FORMAT,
        t,
      });
    } else {
      el("overview-view").replaceChildren();
    }
  }

  // The mark is text in the option, so it needs neither colour nor sight. The room title reads `dataset.label`.
  // The closed list hides the marks, so a line beside it counts them.
  function markRooms() {
    let count = 0;
    for (const option of el("room").options) {
      const id = option.value;
      if (!id) continue;
      const marked = roomHasNews(id, selectedRoom, roomNews, roomRead);
      option.textContent = marked ? t("{room} · nowe wiadomości", { room: option.dataset.name }) : option.dataset.name;
      if (marked) count += 1;
    }
    const line = count ? t("Nowe w innych pokojach: {count}", { count }) : "";
    if (el("room-news").textContent !== line) el("room-news").textContent = line;
    renderNavigation();
  }

  async function roomOptions(current, { details = false, includeSessions = false, signal, verifyBefore = true } = {}) {
    const catalogCurrent = ++catalogEpoch;
    const expectedPrincipal = principal;
    const expectedCsrf = csrf;
    const expectedAccess = access;
    if (!expectedPrincipal || !expectedCsrf || !expectedAccess) {
      throw Object.assign(new Error("BINDING_CHANGED"), { status: 401 });
    }
    const staleCatalog = () => current !== generation || catalogCurrent !== catalogEpoch
      || principal !== expectedPrincipal || csrf !== expectedCsrf || access !== expectedAccess;
    if (verifyBefore) {
      await assertBoundSession(expectedPrincipal, expectedCsrf, expectedAccess, { signal });
      if (staleCatalog()) return;
    }
    const data = await request(buildRoomsUrl(expectedAccess, { details, includeSessions }), { signal });
    if (staleCatalog()) return;
    await assertBoundSession(expectedPrincipal, expectedCsrf, expectedAccess, { signal });
    if (staleCatalog()) return;
    const incoming = Array.isArray(data.rooms) ? data.rooms : [];
    if (expectedAccess !== "operator") {
      availableRooms = incoming;
      overviewSessionsFresh = false;
    } else if (includeSessions) {
      availableRooms = incoming;
      overviewSessionsFresh = true;
    } else if (details) {
      availableRooms = incoming.map((row) => ({ ...row, sessions: [] }));
      overviewSessionsFresh = false;
    } else {
      const prevById = new Map(availableRooms.map((row) => [row.id, row]));
      const detailKeys = [
        "live_sessions",
        "last_message_at",
        "unread_addressed",
        "attention_operator",
        "attention_questions",
        "closed_consultations",
        "sessions",
      ];
      availableRooms = incoming.map((row) => {
        const prev = prevById.get(row.id);
        if (!prev) return row;
        const merged = { ...row };
        for (const key of detailKeys) {
          if (Object.prototype.hasOwnProperty.call(prev, key)) merged[key] = prev[key];
        }
        return merged;
      });
    }
    const empty = text("option", t("Wybierz pokój"));
    empty.value = "";
    el("room").replaceChildren(empty, ...availableRooms.map((r) => {
      const option = document.createElement("option");
      option.value = r.id;
      option.dataset.name = roomDisplayName(r);
      option.dataset.slug = r.slug;
      option.dataset.label = r.label || r.slug;
      option.title = `${r.label || r.slug} (${r.slug})`;
      return option;
    }));
    if (selectedRoom && !availableRooms.some((r) => r.id === selectedRoom)) {
      // Never move the operator, or a draft written for that room, into another room unasked.
      selectedRoom = "";
      clearRoom();
      selectThread(null);
      setNotice(t("Wybrany pokój nie jest już dostępny. Wybierz pokój z listy.")
        + (composerDraft() ? ` ${t("Szkic został zachowany.")}` : ""), "error");
    }
    markRooms();
    el("room").value = selectedRoom;
    if (view === "overview" && (access !== "operator" || availableRooms.length <= 1)) {
      selectView("chat");
    }
    armCatalog({ reset: details || includeSessions });
    return availableRooms;
  }

  // Initial session loading selects the default room (and opens Overview for multi-room operators).
  // A refresh preserves the operator's room and current view; a room that disappeared from scope is
  // reported and never replaced by another one unasked.
  async function rooms(current, { initial = false, keepDraft = false } = {}) {
    const navEpoch = viewEpoch;
    const hadSelection = Boolean(selectedRoom);
    let available = await roomOptions(current, { details: false, includeSessions: false, verifyBefore: false });
    if (current !== generation || !available) return;
    if (access === "operator" && available.length > 1) {
      available = await roomOptions(current, {
        details: true,
        includeSessions: initial || view === "overview",
        verifyBefore: false,
      });
      if (current !== generation || !available) return;
    }
    if (!available.length) {
      clearRoom();
      controlsReady = true;
      syncComposer();
      setNotice(access === "operator"
        ? t("Brak dostępnych pokoi. Możesz utworzyć pokój.") : t("Brak dostępnych pokoi."), "info");
      return;
    }
    if (selectedRoom) {
      await room("", keepDraft);
      return;
    }
    if (initial) {
      el("room").value = available[0].id;
      const loaded = await room();
      if (loaded && navEpoch === viewEpoch && access === "operator" && available.length > 1) {
        showView("overview");
      }
      return;
    }
    controlsReady = true;
    syncComposer();
    if (view === "overview" && access === "operator" && availableRooms.length > 1
        && live === null && !overviewSessionsFresh) {
      refreshOverviewSnapshot();
    }
    if (!hadSelection)
      setNotice(t("Wybierz pokój, aby otworzyć rozmowę. Szkic pozostaje w pamięci tej strony."), "info");
  }

  function stopLive(message = t("Zdarzenia na żywo wyłączone.")) {
    const owner = live;
    live = null;
    if (owner) {
      owner.source?.close();
      clearTimeout(owner.timer);
      owner.controller.abort();
      if (owner.loading) invalidate();
    }
    armSessions();
    armCatalog();
    el("live-toggle").textContent = t("Włącz zdarzenia na żywo");
    el("live-status").textContent = message;
    el("live-count").textContent = "";
    el("live-indicator").dataset.live = "off";
  }

  function scheduleLive(owner, delay = 500) {
    if (!owner || live !== owner || (!owner.dirty && !owner.catalogDirty) || owner.loading || owner.timer !== null || reads || writesBusy()) return;
    owner.timer = setTimeout(() => { owner.timer = null; refreshLive(owner); }, delay);
  }

  function disconnectLive(owner, resync = false) {
    if (live !== owner) return;
    owner.source?.close();
    owner.source = null;
    owner.resync ||= resync;
    owner.dirty = true;
    if (access === "operator" && (availableRooms.length > 1 || owner.rooms.includes(","))) owner.catalogDirty = true;
    // Fence old reads without aborting an outstanding, immutable mutation.
    invalidate(false);
    scopeEpoch += 1;
    // A lost connection leaves the sessions table readable but marked old; a changed scope clears it too.
    clearSnapshot(!owner.resync);
    clearCatalog({ clearOptions: Boolean(owner.resync) });
    queueSessions();
    if (pending) el("viewer").hidden = true;
    if (controlRequest) setNotice(t("Zmiana administracyjna niepotwierdzona; wymagany świeży odczyt."), "error");
    el("live-indicator").dataset.live = "off";
    el("live-status").textContent = resync ? t("Wymagana resynchronizacja historii i zakresu.") : t("Połączenie przerwane; ponowny odczyt przed połączeniem.");
    scheduleLive(owner, 1000);
  }

  // The server ends every stream after a bounded lifetime. Reconnect from the retained cursor, after the
  // usual binding and scope revalidation, but keep showing the last snapshot until that read replaces it.
  function reconnectLive(owner) {
    if (live !== owner) return;
    owner.source?.close();
    owner.source = null;
    owner.dirty = attentionOwed = true;
    if (access === "operator" && availableRooms.length > 1) owner.catalogDirty = true;
    el("live-indicator").dataset.live = "off";
    el("live-status").textContent = t("Strumień zakończony; ponowne łączenie od zapamiętanego kursora.");
    scheduleLive(owner, 1000);
  }

  function connectLive(owner) {
    const source = new EventSource(`/v1/events?after=${owner.cursor}`);
    owner.source = source;
    owner.opened = false;
    source.onopen = () => {
      if (live === owner && owner.source === source) {
        owner.opened = true;
        el("live-indicator").dataset.live = "on";
        el("live-status").textContent = t("Połączenie zdarzeń aktywne; odczyty nie wysyłają ACK.");
      }
    };
    source.onerror = () => {
      if (live !== owner || owner.source !== source) return;
      // A stream that opened and is being re-established ended normally; a refused or never-opened one did not.
      if (owner.opened && source.readyState === EventSource.CONNECTING) reconnectLive(owner);
      else disconnectLive(owner);
    };
    // `state` and `thread` are invalidations like the rest: the refresh reads the tables, never the event body.
    for (const kind of ["message", "receipt", "control", "state", "thread"]) source.addEventListener(kind, (event) => {
      if (live !== owner || owner.source !== source) return;
      try {
        const data = JSON.parse(event.data);
        // ID-less errors can inherit the previous EventSource lastEventId.
        if (data.error) {
          disconnectLive(owner, ["ROOM_SCOPE_CHANGED", "CURSOR_EXPIRED"].includes(data.error.code));
          return;
        }
        if (!cursorValid(event.lastEventId) || !uuid(data.room_id)) throw new Error("INVALID_EVENT");
        if (BigInt(event.lastEventId) <= BigInt(owner.cursor)) return;
        owner.cursor = event.lastEventId;
        if (BigInt(event.lastEventId) <= BigInt(owner.seen.get(data.room_id) ?? "0")) return;
        owner.seen.set(data.room_id, event.lastEventId);
        owner.received += 1;
        el("live-count").textContent = t("Odebrane zdarzenia: {received} · kursor: {cursor}", {
          received: owner.received, cursor: owner.cursor,
        });
        // A resync replays retained events; a message from before live events started is not news.
        if (kind === "message" && BigInt(event.lastEventId) > BigInt(owner.start)) {
          roomNews.set(data.room_id, event.lastEventId);
          markRooms();
        }
        if (data.room_id === selectedRoom) {
          // Receipt, state and thread events change nothing that the sessions table shows.
          if (kind === "message" || kind === "control") queueSessions();
          if (["message", "receipt", "thread"].includes(kind)) attentionOwed = true;
          if (access === "operator" && availableRooms.length > 1
              && ["message", "receipt", "control", "thread"].includes(kind)) {
            owner.catalogDirty = true;
          }
          owner.dirty = true;
          scheduleLive(owner);
        } else if (access === "operator" && ["message", "receipt", "control", "thread"].includes(kind)) {
          // Refresh the multi-room catalog (Overview cards and room rail) without re-reading the selected room.
          owner.catalogDirty = true;
          scheduleLive(owner);
        }
      } catch {
        disconnectLive(owner);
        stopLive(t("Niepoprawna ramka zdarzeń. Odśwież widok ręcznie."));
        syncComposer();
      }
    });
  }

  async function refreshLive(owner) {
    if (live !== owner || reads || writesBusy()) { scheduleLive(owner); return; }
    owner.loading = true;
    const fullRead = owner.dirty || owner.resync || !owner.source || !composerReady || !controlsReady;
    const wantCatalog = owner.catalogDirty;
    owner.dirty = false;
    owner.catalogDirty = false;
    const current = invalidate();
    syncComposer();
    let delay = 500;
    try {
      await assertBoundSession(owner.principal, owner.csrf, access, { signal: owner.controller.signal });
      if (stale(live, owner, current)) return;
      let available = await roomOptions(current, {
        details: wantCatalog && access === "operator",
        includeSessions: wantCatalog && access === "operator" && view === "overview",
        signal: owner.controller.signal,
        verifyBefore: false,
      });
      if (stale(live, owner, current) || !available) return;
      const scope = available.map((r) => r.id).sort().join(",");
      const scopeChanged = scope !== owner.rooms;
      if (scopeChanged) {
        owner.rooms = scope;
        owner.resync = true;
      }
      const missingDetails = access === "operator" && available.length > 1
        && available.some((r) => r.live_sessions === undefined);
      if ((scopeChanged || missingDetails) && access === "operator" && available.length > 1 && !wantCatalog) {
        available = await roomOptions(current, {
          details: true,
          includeSessions: view === "overview",
          signal: owner.controller.signal,
          verifyBefore: false,
        });
        if (stale(live, owner, current) || !available) return;
      }
      if (!selectedRoom) {
        stopLive(available.length ? t("Nie wybrano pokoju; zdarzenia wyłączone.") : t("Brak dostępnych pokoi; zdarzenia wyłączone."));
        controlsReady = true;
        return;
      }
      if (fullRead || owner.resync) {
        if (owner.resync) {
          historyPageStart = participantPageStart = null;
          attentionOwed = true;
        }
        await Promise.all([
          history(current, historyPageStart),
          participants(current, participantPageStart),
          roomState(current),
          attention(current),
          ...(showingThreadsIndex() ? [loadThreads(current)] : []),
        ]);
        if (stale(live, owner, current)) return;
        if (BigInt(owner.cursor) < BigInt(historyFloor)) owner.resync = true;
        if (owner.resync) {
          owner.source?.close();
          owner.source = null;
          owner.cursor = historyFloor;
          owner.resync = false;
          el("live-status").textContent = t("Odtworzono zachowaną historię; wznawianie zdarzeń.");
        }
        // Detect HTTP cursor refusals before EventSource, whose error hides the status.
        if (!owner.source) await request(`${roomPath()}/history?after=${owner.cursor}&limit=1`);
        if (stale(live, owner, current)) return;
        composerReady = controlsReady = true;
      }
      el("viewer").hidden = false;
      owner.backoff = 1000;
      if (!owner.source) connectLive(owner);
    } catch (error) {
      if (stale(live, owner, current)) return;
      if (error.status === 401 || error.status === 403) {
        stopLive();
        lock();
        setNotice(t("Sesja lub zakres zmieniły się. Zaloguj się ponownie; nie przyjmujemy innego powiązania automatycznie."), "error");
      } else if (error.status === 422) {
        disconnectLive(owner);
        stopLive(t("Niepoprawny kursor. Odśwież widok ręcznie."));
      } else {
        if (error.status === 410) owner.resync = true;
        disconnectLive(owner, owner.resync);
        delay = owner.backoff;
        owner.backoff = Math.min(10000, owner.backoff * 2);
      }
    } finally {
      owner.loading = false;
      armCatalog();
      flushSessions();
      scheduleLive(owner, delay);
      syncComposer();
    }
  }

  function startLive() {
    if (live || busy() || !composerReady) return false;
    // The history read below can be newer than the list, and the stream starts after it.
    attentionOwed = true;
    live = {
      // The history read just rendered is current up to this event position; nothing older is replayed.
      principal, csrf, cursor: historyEventCursor, start: historyEventCursor,
      rooms: Array.from(el("room").options, (option) => option.value).filter(Boolean).sort().join(","), received: 0,
      source: null, opened: false, timer: null, controller: new AbortController(), seen: new Map(),
      loading: false, dirty: true, catalogDirty: false, resync: false, backoff: 1000,
    };
    el("live-toggle").textContent = t("Wyłącz zdarzenia na żywo");
    el("live-status").textContent = t("Sprawdzanie powiązania i zakresu…");
    queueSessions();
    scheduleLive(live, 0);
    return true;
  }

  // A remembered opt-in starts the same bound, revalidated path as the toggle once a room snapshot is in place.
  // Only the toggle changes the choice: logout, expiry, a room switch or a stream error never clear it.
  function resumeLive() {
    if (!live && csrf !== null && liveWanted) startLive();
  }

  el("live-toggle").addEventListener("click", () => {
    if (live) { rememberLive(false); stopLive(); syncComposer(); return; }
    if (startLive()) rememberLive(true);
  });

  // Initial load selects the first authorized room. A refresh revalidates the session and scope
  // without moving the operator to another room or discarding the draft.
  async function start({ preserve = false } = {}) {
    if (!preserve) {
      lock();
    } else {
      stopLive();
      invalidate();
      clearState();
      composerReady = controlsReady = false;
      syncComposer();
    }
    el("login").hidden = true;
    el("login-view").hidden = true;
    const current = generation;
    const reported = await read(async () => {
      const data = await request("/v1/browser/session");
      if (current !== generation) return;
      acceptSession(data);
      showSession();
      await rooms(current, { initial: !preserve, keepDraft: preserve });
    }, current, { denied: t("Brak aktywnej sesji. Zaloguj się tokenem operatora lub podglądu.") });
    if (reported) {
      el("login").hidden = csrf !== null;
      el("login-view").hidden = csrf !== null;
    }
  }

  el("login").addEventListener("submit", async (event) => {
    event.preventDefault();
    const token = el("token").value;
    el("token").value = ""; // Never retain the entered credential in the DOM or browser storage.
    const current = invalidate();
    el("login").hidden = true;
    el("login-view").hidden = true;
    setNotice(t("Logowanie…"), "info");
    const reported = await read(async () => {
      const challenge = await request("/v1/login");
      if (current !== generation) return;
      const data = await request("/v1/login", { method: "POST", body: { token }, csrfToken: challenge.csrf_token });
      if (current !== generation) return;
      const session = await request("/v1/browser/session");
      if (current !== generation) return;
      if (session.csrf_token !== data.csrf_token || !["operator", "viewer"].includes(data.access)
          || session.access !== data.access) {
        const error = new Error("SESSION_CHANGED");
        error.status = 401;
        throw error;
      }
      acceptSession(session);
      showSession();
      await rooms(current, { initial: true });
    }, current, { denied: t("Logowanie odrzucone. Sprawdź token i spróbuj ponownie.") });
    if (reported) {
      el("login").hidden = csrf !== null;
      el("login-view").hidden = csrf !== null;
    }
  });

  el("logout").addEventListener("click", async () => {
    if (!mayDiscard()) return;
    const oldCsrf = csrf;
    lock(); // Hide private data immediately, even if the network is unavailable.
    const current = generation;
    el("login").hidden = true;
    setNotice(t("Wylogowywanie…"), "info");
    try {
      await request("/v1/logout", { method: "POST", body: {}, csrfToken: oldCsrf });
      if (current !== generation) return;
      setNotice(t("Wylogowano."), "success");
      el("login").hidden = false;
    } catch (error) {
      if (current !== generation) return;
      if (error.status === 401) {
        setNotice(t("Sesja nie jest już aktywna."), "warn");
        el("login").hidden = false;
      } else {
        csrf = oldCsrf;
        el("logout").hidden = false;
        setNotice(t("Wylogowanie niepotwierdzone. Ponów wylogowanie; nie zamykaj tego okna jako potwierdzenia."), "error");
      }
    }
  });

  el("room").addEventListener("change", async () => {
    if (busy() || !mayDiscard()) { el("room").value = selectedRoom; return; }
    const navEpoch = viewEpoch;
    const loaded = await room();
    if (loaded && navEpoch === viewEpoch && selectedRoom && view === "overview") showView("chat");
  });
  el("refresh").addEventListener("click", async () => {
    if (busy()) return;
    // A refresh always revalidates in place. When revocation has already cleared the
    // selection, the preserving path still keeps the draft and never chooses a room.
    await start({ preserve: true });
    if (view === "sessions") requestSessions();
  });
  for (const name of ["overview", "chat", "sessions", "attention"])
    el(`tab-${name}`).addEventListener("click", () => showView(name));
  // A hidden page stops the timer; a page that becomes visible again catches up at once.
  document.addEventListener("visibilitychange", () => {
    armSessions();
    refreshSessions();
    armCatalog();
    refreshCatalog();
  });
  el("sessions-filter").addEventListener("input", renderSessions);
  el("more-sessions").addEventListener("click", loadMoreSessions);
  el("more-attention").addEventListener("click", loadMoreAttention);
  el("thread-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    const value = el("thread").value.trim();
    filterThread((uuid(value.toLowerCase()) ? value.toLowerCase() : value) || null);
  });
  el("all-history").addEventListener("click", () => {
    if (busy() || !composerReady) return;
    chatMode = "timeline";
    filterThread(null);
  });
  el("mode-threads").addEventListener("click", () => setChatMode("threads"));
  el("mode-timeline").addEventListener("click", () => setChatMode("timeline"));
  el("more-threads").addEventListener("click", loadMoreThreads);
  el("latest").addEventListener("click", latestHistory);
  for (const [id, load, cursor] of [
    ["more-messages", history, () => historyCursor],
    ["more-participants", participants, () => participantCursor],
  ]) el(id).addEventListener("click", async () => {
    const page = cursor();
    if (page === null || busy()) return;
    const current = generation;
    el(id).disabled = true;
    await read(() => load(current, page), current);
    if (id === "more-messages") {
      if (mobileLayout()) el("messages").scrollIntoView({ block: "start" });
      else el("messages").scrollTop = 0;
    }
    syncComposer();
  });

  async function sendPending() {
    if (!pending || sending) return;
    const attempt = pending;
    sending = true;
    syncComposer();
    el("write-status").textContent = t("Wysyłanie…");
    try {
      const data = await request(attempt.path, attempt.options);
      if (pending !== attempt) return;
      const expected = attempt.options.body;
      if (!uuid(data.id) || !uuid(data.thread_id) || data.sender?.principal_id !== attempt.principal ||
          data.sender?.session_id !== null || data.room_id !== attempt.room || data.body !== expected.body || data.kind !== expected.kind ||
          data.reply_to !== expected.reply_to || !Array.isArray(data.recipients) ||
          JSON.stringify([...data.recipients].sort()) !== JSON.stringify(expected.recipients) ||
          (expected.thread_id !== null && data.thread_id !== expected.thread_id) ||
          (expected.ref_key !== undefined && data.thread_ref_key !== expected.ref_key))
        throw new Error("UNCONFIRMED_RECEIPT");
      pending = null;
      overviewSessionsFresh = false;
      clearDraft();
      // The message is committed: report it before the read-back, which can only add to that report.
      const elsewhere = selectedThread !== null ? data.thread_id !== selectedThread
        : selectedRef !== null && data.thread_ref_key !== selectedRef;
      const saved = t("Zapisano {id}. To nie jest potwierdzenie wybudzenia ani ACK.", { id: data.id }) +
        (elsewhere ? ` ${t("Wiadomość jest poza wybranym wątkiem; filtr pozostał bez zmian.")}` : "");
      setNotice(saved, "success");
      let roomAvailable = false;
      const readback = invalidate();
      const failedCatalog = await read(async () => {
        let available = await roomOptions(readback, { details: false, includeSessions: false });
        if (readback !== generation || !available) return;
        if (access === "operator" && available.length > 1) {
          available = await roomOptions(readback, {
            details: true,
            includeSessions: view === "overview",
            verifyBefore: false,
          });
          if (readback !== generation || !available) return;
        }
        roomAvailable = available.some((r) => r.id === attempt.room);
        if (roomAvailable) el("room").value = attempt.room;
      }, readback, { saved });
      if (failedCatalog || readback !== generation) return;
      if (!roomAvailable) {
        el("viewer").hidden = false;
        controlsReady = true;
        syncComposer();
        setNotice(`${saved} ${t("Wybrany pokój nie jest już dostępny. Wybierz pokój z listy.")}`, "warn");
        return;
      }
      await room(saved);
      scrollMessagesToBottom();
    } catch (error) {
      if (pending !== attempt) return;
      // Even a refusal on a retry cannot disprove an earlier committed attempt.
      el("write-status").textContent = t("Zapis niepotwierdzony. Ponów tę samą próbę lub sprawdź historię w osobnym oknie.");
      if (error.status === 401 || error.status === 403) {
        clearRoom();
        clearCatalog({ clearSelector: true });
        el("viewer").hidden = true;
        el("body").value = "";
        el("write-status").textContent += " " + t("Brak dostępu; nie zmieniamy tożsamości ani klucza próby.");
      }
    } finally {
      sending = false;
      flushSessions();
      syncComposer();
    }
  }

  el("composer").addEventListener("submit", (event) => {
    event.preventDefault();
    if (access !== "operator" || busy() || !composerReady) return;
    const body = el("body").value;
    const kind = replyTarget ? "reply" : el("kind").value;
    if (!body || body.includes("\u0000") || new TextEncoder().encode(body).length > 16384) {
      setNotice(t("Treść musi zawierać od 1 do 16384 bajtów UTF-8, bez NUL."), "error");
      return;
    }
    // Empty replies otherwise implicitly address the parent sender on the server.
    if ((["question", "consultation"].includes(kind) || replyTarget?.senderSession) && !targets.size) {
      setNotice(t("Wybierz konkretnego odbiorcę."), "error");
      return;
    }
    const refKey = el("ref-key").value.trim();
    if (refKey && (replyTarget || ["question", "consultation"].includes(kind) || !REF_KEY.test(refKey))) {
      setNotice(t("Niepoprawny klucz wątku albo rodzaj wiadomości, który go nie przyjmuje."), "error");
      return;
    }
    const key = crypto.randomUUID();
    pending = Object.freeze({
      principal, room: selectedRoom, path: `${roomPath()}/messages`,
      options: Object.freeze({ method: "POST", key, csrfToken: csrf,
        body: Object.freeze({ body, kind, recipients: Object.freeze([...targets.keys()].sort()),
          thread_id: replyTarget?.thread_id ?? null, reply_to: replyTarget?.id ?? null,
          ...(refKey ? { ref_key: refKey } : {}) }),
      }),
    });
    el("write-key").textContent = t("Klucz: {key} · pokój: {room}", { key, room: selectedRoom });
    sendPending();
  });
  el("kind").addEventListener("change", () => {
    // A question or consultation cannot carry a thread key. Clear an existing one instead of
    // leaving a disabled but submitted value that the server would refuse.
    if (QUESTION_KINDS.has(el("kind").value) && el("ref-key").value) {
      el("ref-key").value = "";
      setNotice(t("Usunięto klucz wątku: pytanie i konsultacja nie przyjmują klucza wątku."), "warn");
    }
    syncComposer();
  });
  el("retry-write").addEventListener("click", sendPending);
  el("abandon-write").addEventListener("click", () => {
    if (sending || !mayDiscard()) return;
    pending = null;
    start(); // Revalidate scope before allowing another publication.
  });
  el("clear-draft").addEventListener("click", () => { if (!writesBusy() && mayDiscard()) clearDraft(); });
  el("clear-targets").addEventListener("click", () => { if (!writesBusy()) { targets.clear(); syncComposer(); } });
  el("roster-filter").addEventListener("input", syncRosterFilter);
  el("roster-online-toggle").addEventListener("click", () => {
    rosterOnlineExplicit = true;
    rosterOnlineOnly = !rosterOnlineOnly;
    syncRosterFilter();
  });
  let languageUnload = false;
  window.agentChatMayDiscardForLanguage = () => {
    if (!writesBusy() && !hasDraft()) return true;
    if (!mayDiscard()) return false;
    languageUnload = true;
    return true;
  };
  window.addEventListener("beforeunload", (event) => {
    if (!languageUnload && (writesBusy() || hasDraft())) { event.preventDefault(); event.returnValue = ""; }
  });
  window.addEventListener("pagehide", lock);
  // pagehide has already locked the page, so a bfcache restore reloads like a first load: it selects a room
  // and holds no draft. Only the in-page Refresh control preserves the room and the draft.
  window.addEventListener("pageshow", (event) => { if (event.persisted) start(); });
  el("targets").dataset.empty = t("Bez odbiorcy: wiadomość ogólna, nie budzi sesji. Odbiorcę wybierzesz przyciskiem „Wybierz” przy uczestniku.");
  start();
})();
