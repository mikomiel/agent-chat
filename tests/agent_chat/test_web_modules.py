"""Fast Node ESM checks and asset-allowlist invariants for agent_chat/web/ (no Postgres or Chromium)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_chat.web_assets import SERVED_ASSET_NAMES, UI_ASSETS

ROOT = Path(__file__).parents[2]
WEB = ROOT / "agent_chat" / "web"

NODE_MODULE_TESTS = r"""
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  PRESERVE_ON_REFUSAL,
  REFUSAL_TEXT,
  ROSTER_OPERATOR_FIELDS,
  THREAD_STATUS_FILTERS,
  buildParticipantsUrl,
  buildRoomsUrl,
  buildThreadsUrl,
  refusalMessage,
} from "./api.js";
import { bdi, definition, el, h, reconcileRows, text } from "./dom.js";
import {
  BODY_COLLAPSE_CHARS,
  BODY_COLLAPSE_LINES,
  NEWEST,
  QUESTION_KINDS,
  RECEIPT_INLINE_LIMIT,
  REF_KEY,
  ROLE_LABELS,
  ROLE_ORDER,
  buildParticipantSearchText,
  classifyReceipt,
  cursorValid,
  fleetSummary,
  formatAge,
  formatDeliveryAttempt,
  formatTimestamp,
  isLongBody,
  noticeTone,
  roomAttentionCounts,
  roomDisplayName,
  roomHasNews,
  senderInitial,
  sessionIdentity,
  sessionName,
  slotLine,
  sortParticipantsOnlineFirst,
  summarizeReceipts,
  threadConsultationClosed,
  threadTitle,
  uuid,
} from "./format.js";

test("uuid, cursorValid, and shared constants enforce strict server formats", () => {
  assert.equal(uuid("12345678-1234-1234-1234-123456789abc"), true);
  assert.equal(uuid("12345678-1234-1234-1234-123456789ABC"), false);
  assert.equal(uuid("not-a-uuid"), false);
  assert.equal(cursorValid("0"), true);
  assert.equal(cursorValid(NEWEST), true);
  assert.equal(cursorValid("9223372036854775808"), false);
  assert.equal(cursorValid("01"), false);
  assert.equal(cursorValid("-1"), false);
  assert.equal(REF_KEY.test("pr:acme/widget#12"), true);
  assert.equal(REF_KEY.test("invalid key"), false);
  assert.deepEqual([...QUESTION_KINDS], ["question", "consultation"]);
  assert.deepEqual([...ROLE_ORDER], ["pm", "github_pm", "delivery_manager"]);
  assert.equal(ROLE_LABELS.pm, "Forgejo PM");
});

test("session naming, age, timestamp, and room display formatting", () => {
  const untitled = { session_id: "abcdef12-0000-0000-0000-000000000000", harness: "opencode", host: "node-a" };
  assert.equal(sessionIdentity(untitled), "opencode · node-a · abcdef12");
  assert.equal(sessionName(untitled), "opencode · node-a · abcdef12");
  assert.equal(sessionName({ ...untitled, title: "Alpha worker" }), "Alpha worker");
  assert.equal(formatAge(-1), "");
  assert.equal(formatAge(42), "42 s");
  assert.equal(formatAge(125), "2 min");
  assert.equal(formatAge(7200), "2 h");
  assert.equal(formatAge(172800), "2 d");
  const fakeFormatter = { format: (d) => `FMT:${d.toISOString()}` };
  assert.equal(formatTimestamp("not-a-date", fakeFormatter), "not-a-date");
  assert.equal(formatTimestamp("2027-01-01T00:00:00.000Z", fakeFormatter), "FMT:2027-01-01T00:00:00.000Z");
  assert.equal(roomDisplayName({ slug: "homelab", label: "Homelab" }), "Homelab — homelab");
  assert.equal(roomDisplayName({ slug: "homelab", label: "homelab" }), "homelab");
});

test("room news detection, participant ordering, and slot formatting", () => {
  const rooms = [
    { id: "r1", live_sessions: 2, attention_operator: 1, attention_questions: 3, closed_consultations: 0 },
    { id: "r2", live_sessions: 0, attention_operator: 0, attention_questions: 0, closed_consultations: 2 },
    { id: "r3", live_sessions: 1, attention_operator: 0, attention_questions: 0, closed_consultations: 0 },
  ];
  assert.deepEqual(roomAttentionCounts(rooms[0]), { operator: 1, questions: 3, closed: 0, total: 4 });
  assert.deepEqual(fleetSummary(rooms), {
    roomCount: 3,
    totalLiveSessions: 3,
    totalOperatorAttention: 1,
    totalQuestionAttention: 3,
    totalClosedConsultations: 2,
    roomsNeedingAttention: 2,
  });
  const news = new Map([["r1", "5"], ["r2", "10"]]);
  const read = new Map([["r1", "5"], ["r2", "9"]]);
  assert.equal(roomHasNews("r1", "r3", news, read), false);
  assert.equal(roomHasNews("r2", "r3", news, read), true);
  assert.equal(roomHasNews("r2", "r2", news, read), false);
  const rows = [
    { session_id: "1", online: false },
    { session_id: "2", online: true },
    { session_id: "3", online: false },
    { session_id: "4", online: true },
  ];
  assert.deepEqual(sortParticipantsOnlineFirst(rows).map((r) => r.session_id), ["2", "4", "1", "3"]);
  assert.equal(slotLine({ slot: 1, state: "free" }, "now"), "Slot 1: wolny");
  assert.equal(slotLine({ slot: 2, state: "stuck" }, "now"), "Slot 2: zablokowany (stuck)");
  assert.equal(
    slotLine({ slot: 3, state: "held", lane: "lane-a" }, "12:00", (s) => s.toUpperCase()),
    "Slot 3: ZAJĘTY ({WHO}) OD {SINCE}",
  );
});

test("API URL builders keep viewer queries minimal and sessions queries exact", () => {
  assert.equal(buildRoomsUrl("viewer"), "/v1/rooms");
  assert.equal(buildRoomsUrl("viewer", { details: true, includeSessions: true }), "/v1/rooms");
  assert.equal(buildRoomsUrl("operator"), "/v1/rooms");
  assert.equal(buildRoomsUrl("operator", { details: false, includeSessions: false }), "/v1/rooms");
  assert.equal(buildRoomsUrl("operator", { details: true, includeSessions: false }), "/v1/rooms?details=true");
  assert.equal(
    buildRoomsUrl("operator", { details: true, includeSessions: true }),
    "/v1/rooms?details=true&include_sessions=true&session_limit=6",
  );
  assert.equal(
    buildRoomsUrl("operator", { details: false, includeSessions: true, sessionLimit: 3 }),
    "/v1/rooms?include_sessions=true&session_limit=3",
  );
  assert.equal(
    buildRoomsUrl("operator", { details: false, includeSessions: true, sessionLimit: null }),
    "/v1/rooms?include_sessions=true",
  );
  assert.equal(buildParticipantsUrl("r1"), "/v1/rooms/r1/participants?limit=50");
  assert.equal(
    buildParticipantsUrl("r1", { limit: 100, after: "abc" }),
    "/v1/rooms/r1/participants?limit=100&after_session=abc",
  );
  assert.equal(
    buildParticipantsUrl("room/a", { limit: 50 }),
    "/v1/rooms/room%2Fa/participants?limit=50",
  );
  assert.equal(
    buildParticipantsUrl("r1", { access: "operator", limit: 50, extended: true }),
    `/v1/rooms/r1/participants?limit=50&fields=${encodeURIComponent(ROSTER_OPERATOR_FIELDS)}`,
  );
  assert.equal(
    buildParticipantsUrl("r1", { access: "viewer", limit: 50, extended: true }),
    "/v1/rooms/r1/participants?limit=50",
  );
  assert.equal(
    buildParticipantsUrl("r1", { access: "operator", limit: 50, extended: false }),
    "/v1/rooms/r1/participants?limit=50",
  );
  const rosterFields = ROSTER_OPERATOR_FIELDS.split(",");
  assert.equal(rosterFields.length, new Set(rosterFields).size);
  for (const field of [
    "wake_ready", "model", "last_seen_at", "repositories", "recent_refs", "recent_counterparts", "rooms",
  ]) {
    assert.ok(rosterFields.includes(field), `missing ${field}`);
  }
  assert.ok(Object.prototype.hasOwnProperty.call(REFUSAL_TEXT, "ROLE_CONFLICT"));
  assert.equal(
    refusalMessage({ code: "ROLE_CONFLICT" }),
    "ROLE_CONFLICT: Ta sesja ma już inną rolę w tym pokoju. Zdejmij obecną rolę i spróbuj ponownie.",
  );
  assert.equal(refusalMessage({ code: "UNKNOWN_SERVER_CODE" }), "");
  assert.equal(refusalMessage({ code: "toString" }), "");
  assert.equal(refusalMessage(null), "");
  assert.equal(PRESERVE_ON_REFUSAL.has("ROLE_CONFLICT"), true);
  assert.equal(PRESERVE_ON_REFUSAL.has("NOT_FOUND"), false);
  assert.deepEqual(
    [...THREAD_STATUS_FILTERS],
    ["all", "open", "attention", "consultation_closed", "resolved"],
  );
  assert.equal(buildThreadsUrl("r1"), "/v1/rooms/r1/threads?limit=50");
  assert.equal(
    buildThreadsUrl("room/a", { status: "attention", refOnly: true, before: "42", limit: 25 }),
    "/v1/rooms/room%2Fa/threads?limit=25&status=attention&ref_only=true&before=42",
  );
  assert.equal(
    buildThreadsUrl("r1", { status: "all", refOnly: false, before: null }),
    "/v1/rooms/r1/threads?limit=50",
  );
  assert.equal(
    buildThreadsUrl("r1", { status: "invalid", refOnly: true }),
    "/v1/rooms/r1/threads?limit=50&ref_only=true",
  );
  assert.equal(buildThreadsUrl("r1", { before: 0 }), "/v1/rooms/r1/threads?limit=50&before=0");
});

test("threadTitle and threadConsultationClosed handle thread summary and message shapes", () => {
  assert.equal(
    threadTitle({ ref_key: "pr:acme/widget#7", thread_id: "12345678-0000-0000-0000-000000000000" }),
    "pr:acme/widget#7",
  );
  assert.equal(
    threadTitle({ root: { sender: { session_id: null } }, thread_id: "12345678-0000-0000-0000-000000000000" }),
    "Operator",
  );
  assert.equal(
    threadTitle({
      root: { sender: { session_id: "abcdef12-0000-0000-0000-000000000000", title: "Thread author" } },
      thread_id: "12345678-0000-0000-0000-000000000000",
    }),
    "Thread author",
  );
  assert.equal(threadTitle({ thread_id: "12345678-0000-0000-0000-000000000000" }), "12345678");
  assert.equal(threadTitle(null), "");
  assert.equal(threadConsultationClosed({ consultation_open: false }), true);
  assert.equal(threadConsultationClosed({ thread_consultation_open: false }), true);
  assert.equal(threadConsultationClosed({ consultation_open: false, resolved_at: "2027-01-01T00:00:00Z" }), false);
  assert.equal(
    threadConsultationClosed({ thread_consultation_open: false, thread_resolved_at: "2027-01-01T00:00:00Z" }),
    false,
  );
  assert.equal(threadConsultationClosed({ consultation_open: true }), false);
  assert.equal(threadConsultationClosed(null), false);
});

test("dom helpers insert untrusted text as text nodes and reject raw HTML props", () => {
  class FakeNode {
    constructor(tag) {
      this.tagName = tag;
      this.children = [];
      this.attrs = {};
      this.dataset = {};
      this.listeners = {};
      this.textContent = "";
      this._className = "";
      this.open = false;
      this.classList = {
        contains: (name) => this._className.split(/\s+/).filter(Boolean).includes(name),
        add: (...names) => {
          const set = new Set(this._className.split(/\s+/).filter(Boolean));
          for (const name of names) set.add(name);
          this._className = [...set].join(" ");
        },
        remove: (...names) => {
          const drop = new Set(names);
          this._className = this._className.split(/\s+/).filter((c) => c && !drop.has(c)).join(" ");
        },
      };
    }
    get className() { return this._className; }
    set className(value) { this._className = String(value ?? ""); }
    append(...items) { this.children.push(...items); }
    setAttribute(key, value) { this.attrs[key] = value; }
    addEventListener(event, fn) { this.listeners[event] = fn; }
    contains(target) {
      if (this === target) return true;
      return this.children.some((child) => typeof child?.contains === "function" && child.contains(target));
    }
    _matches(selector) {
      return selector.split(",").some((part) => {
        const trimmed = part.trim();
        const tagMatch = trimmed.match(/^[a-z0-9-]+/i);
        if (tagMatch && this.tagName !== tagMatch[0]) return false;
        const classes = [...trimmed.matchAll(/\.([A-Za-z0-9_-]+)/g)].map((m) => m[1]);
        return classes.every((name) => this.classList.contains(name));
      });
    }
    querySelectorAll(selector) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children ?? []) {
          if (!child || typeof child._matches !== "function") continue;
          if (child._matches(selector)) out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
    remove() {}
    insertBefore(node, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx === -1) this.children.push(node);
      else this.children.splice(idx, 0, node);
    }
    focus() { document.activeElement = this; }
    get outerHTML() {
      return `<${this.tagName} class="${this._className}">${this.textContent}</${this.tagName}>`;
    }
  }
  const byId = new Map();
  globalThis.document = {
    activeElement: null,
    getElementById: (id) => byId.get(id) ?? null,
    createElement: (tag) => new FakeNode(tag),
    createTextNode: (value) => ({ nodeType: 3, textContent: value }),
  };
  const payload = '<img src=x onerror="alert(1)">';
  const span = text("span", payload, "safe");
  byId.set("sample", span);
  assert.equal(el("sample"), span);
  const isolated = bdi(payload, "safe");
  assert.equal(isolated.tagName, "bdi");
  assert.equal(isolated.className, "safe");
  assert.equal(isolated.textContent, payload);
  const [dt, dd] = definition("ID", null);
  assert.equal(dt.tagName, "dt");
  assert.equal(dt.textContent, "ID");
  assert.equal(dd.children[0].tagName, "code");
  assert.equal(dd.children[0].textContent, "—");
  const node = h(
    "div",
    { className: "box", dataset: { roomId: "r1" }, "aria-label": "Room" },
    payload,
    null,
    false,
    3,
  );
  assert.equal(node.tagName, "div");
  assert.equal(node.className, "box");
  assert.equal(node.dataset.roomId, "r1");
  assert.equal(node.attrs["aria-label"], "Room");
  assert.deepEqual(node.children, [
    { nodeType: 3, textContent: payload },
    { nodeType: 3, textContent: "3" },
  ]);
  const list = new FakeNode("ul");
  const first = new FakeNode("li");
  first.dataset.sessionId = "s1";
  first.textContent = "one";
  reconcileRows(list, [first]);
  const same = new FakeNode("li");
  same.dataset.sessionId = "s1";
  same.textContent = "one";
  reconcileRows(list, [same]);
  assert.equal(list.children[0], first);

  const msgList = new FakeNode("ol");
  const buildMsg = (tag, bodyText) => {
    const row = new FakeNode("li");
    row.dataset.messageId = "m1";
    row.textContent = tag;
    const body = new FakeNode("p");
    body.className = "body is-clamped";
    body.textContent = bodyText;
    const toggle = new FakeNode("button");
    toggle.className = "ghost compact body-toggle";
    toggle.dataset.collapseLabel = "Zwiń";
    toggle.setAttribute("aria-expanded", "false");
    toggle.textContent = "Pokaż całość";
    const ledger = new FakeNode("details");
    ledger.className = "receipt-ledger";
    const ledgerSummary = new FakeNode("summary");
    ledgerSummary.className = "receipt-ledger-summary";
    ledger.append(ledgerSummary);
    const evidence = new FakeNode("details");
    evidence.className = "message-evidence";
    const evidenceSummary = new FakeNode("summary");
    evidenceSummary.className = "message-evidence-summary";
    evidence.append(evidenceSummary);
    row.append(body, toggle, ledger, evidence);
    return { row, body, toggle, ledger, evidence, evidenceSummary };
  };
  const oldMsg = buildMsg("v1", "long body");
  reconcileRows(msgList, [oldMsg.row]);
  oldMsg.body.classList.remove("is-clamped");
  oldMsg.body.classList.add("is-expanded");
  oldMsg.ledger.open = true;
  oldMsg.evidence.open = true;
  globalThis.document.activeElement = oldMsg.evidenceSummary;

  const newMsg = buildMsg("v2", "long body");
  reconcileRows(msgList, [newMsg.row]);
  assert.equal(msgList.children[0], newMsg.row);
  assert.equal(newMsg.ledger.open, true);
  assert.equal(newMsg.evidence.open, true);
  assert.equal(newMsg.body.classList.contains("is-expanded"), true);
  assert.equal(newMsg.body.classList.contains("is-clamped"), false);
  assert.equal(newMsg.toggle.attrs["aria-expanded"], "true");
  assert.equal(newMsg.toggle.textContent, "Zwiń");
  assert.equal(globalThis.document.activeElement, newMsg.evidenceSummary);

  assert.throws(() => h("div", { innerHTML: payload }), /FORBIDDEN_DOM_PROP:innerHTML/);
  assert.throws(() => h("div", { outerHTML: payload }), /FORBIDDEN_DOM_PROP:outerHTML/);
  assert.throws(() => h("div", { insertAdjacentHTML: payload }), /FORBIDDEN_DOM_PROP:insertAdjacentHTML/);
});

test("noticeTone, senderInitial, and buildParticipantSearchText handle roster helpers", () => {
  assert.equal(noticeTone("Zapisano abc", null), "success");
  assert.equal(noticeTone("Zmiana niepotwierdzona", null), "error");
  assert.equal(noticeTone("Wybrany wątek już nie istnieje", null), "warn");
  assert.equal(noticeTone("Migawka historii.", null), "info");
  assert.equal(noticeTone("", null), "info");
  assert.equal(noticeTone("Zapisano", "error"), "error");
  assert.equal(noticeTone("anything", "warn"), "warn");
  assert.equal(noticeTone("anything", "success"), "success");
  assert.equal(noticeTone("anything", "info"), "info");
  assert.equal(senderInitial({ session_id: null }), "OP");
  assert.equal(senderInitial({ session_id: "s1", harness: "antigravity" }), "AN");
  assert.equal(senderInitial({ session_id: "s2", harness: "opencode" }), "OP");
  assert.equal(senderInitial({ session_id: "s3" }), "A");
  const search = buildParticipantSearchText({
    session_id: "abcdef12-0000-0000-0000-000000000000",
    harness: "claude",
    host: "node-a",
    title: "Roster Worker",
    lane: "org/repo::lane-1",
    model: "claude-test",
  });
  assert.ok(search.includes("roster worker"));
  assert.ok(search.includes("claude · node-a · abcdef12"));
  assert.ok(search.includes("org/repo::lane-1"));
  assert.ok(search.includes("claude-test"));
});

test("reconcileRows matches details disclosures by className without swapping", () => {
  class DisclosureNode {
    constructor(tag, className = "") {
      this.tagName = tag;
      this.className = className;
      this.children = [];
      this.dataset = {};
      this.open = false;
      this.textContent = "";
    }
    append(...items) { this.children.push(...items); }
    contains() { return false; }
    querySelectorAll(selector) {
      if (selector !== "details") return [];
      return this.children.filter((child) => child.tagName === "details");
    }
    querySelector() { return null; }
    remove() {}
    insertBefore(node, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx === -1) this.children.push(node);
      else this.children.splice(idx, 0, node);
    }
    get outerHTML() { return `<${this.tagName}>${this.textContent}</${this.tagName}>`; }
  }
  globalThis.document = { activeElement: null };
  const list = new DisclosureNode("ol");
  const oldRow = new DisclosureNode("li");
  oldRow.dataset.messageId = "m2";
  oldRow.textContent = "old";
  const oldLedger = new DisclosureNode("details", "receipt-ledger");
  oldLedger.open = true;
  const oldEvidence = new DisclosureNode("details", "message-evidence");
  oldRow.append(oldLedger, oldEvidence);
  reconcileRows(list, [oldRow]);

  const newRow = new DisclosureNode("li");
  newRow.dataset.messageId = "m2";
  newRow.textContent = "new";
  const newEvidence = new DisclosureNode("details", "message-evidence");
  newRow.append(newEvidence);
  reconcileRows(list, [newRow]);
  assert.equal(newEvidence.open, false);

  const fallbackOld = new DisclosureNode("li");
  fallbackOld.dataset.messageId = "m3";
  fallbackOld.textContent = "old";
  const unnamedOld = new DisclosureNode("details", "");
  unnamedOld.open = true;
  fallbackOld.append(unnamedOld);
  reconcileRows(list, [fallbackOld]);
  const fallbackNew = new DisclosureNode("li");
  fallbackNew.dataset.messageId = "m3";
  fallbackNew.textContent = "new";
  const unnamedNew = new DisclosureNode("details", "");
  fallbackNew.append(unnamedNew);
  reconcileRows(list, [fallbackNew]);
  assert.equal(unnamedNew.open, true);
});

test("receipt classification, aggregation, delivery attempts, and body collapse boundaries", () => {
  assert.equal(RECEIPT_INLINE_LIMIT, 3);
  assert.equal(BODY_COLLAPSE_CHARS, 700);
  assert.equal(BODY_COLLAPSE_LINES, 12);

  assert.equal(isLongBody(null), false);
  assert.equal(isLongBody(""), false);
  assert.equal(isLongBody("a".repeat(700)), false);
  assert.equal(isLongBody("a".repeat(701)), true);
  assert.equal(isLongBody("x\n".repeat(11) + "x"), false);
  assert.equal(isLongBody("x\n".repeat(12) + "x"), true);

  assert.equal(formatDeliveryAttempt(null), "—");
  assert.equal(formatDeliveryAttempt({}), "—");
  assert.equal(formatDeliveryAttempt({ outcome: "handed", reason: null }), "handed");
  assert.equal(formatDeliveryAttempt({ outcome: "deferred", reason: "busy" }), "deferred (busy)");

  const enMap = {
    "Odpowiedziano": "Replied",
    "Potwierdzono (ACK)": "Acknowledged (ACK)",
    "Przekazano": "Handed",
    "W trakcie przekazywania": "Delivering",
    "Zapisano": "Stored",
    "Oczekuje": "Pending",
    "Niepewne": "Uncertain",
    "Niepewne ({reason})": "Uncertain ({reason})",
    "Błąd dostarczenia": "Delivery failed",
    "Błąd dostarczenia ({reason})": "Delivery failed ({reason})",
    "Odroczone": "Deferred",
    "Odroczone ({reason})": "Deferred ({reason})",
    "Potwierdzenia: {confirmed}/{total}": "Confirmed: {confirmed}/{total}",
    "przekazano: {count}": "handed: {count}",
    "problemy: {count}": "issues: {count}",
  };
  const en = (s, values = {}) =>
    (enMap[s] ?? s).replace(/\{([A-Za-z0-9_]+)\}/g, (m, k) => (k in values ? String(values[k]) : m));

  assert.deepEqual(
    classifyReceipt({
      replying_message_id: "r1",
      acknowledged_at: "t2",
      uncertainty_reason: "u",
      handed_at: "t1",
      stored_at: "t0",
      delivery: { outcome: "failed", reason: "native_unavailable" },
    }),
    { code: "replied", tone: "is-replied", reason: null, label: "Odpowiedziano" },
  );
  assert.deepEqual(
    classifyReceipt({
      acknowledged_at: "t2",
      uncertainty_reason: "u",
      handed_at: "t1",
      stored_at: "t0",
      delivery: { outcome: "deferred", reason: "busy" },
    }, en),
    { code: "acknowledged", tone: "is-acked", reason: null, label: "Acknowledged (ACK)" },
  );
  assert.deepEqual(
    classifyReceipt({
      uncertainty_reason: "delivery_exhausted",
      handed_at: "t1",
      stored_at: "t0",
      delivery: { outcome: "failed", reason: "native_unavailable" },
    }, en),
    { code: "uncertain", tone: "is-uncertain", reason: "delivery_exhausted", label: "Uncertain (delivery_exhausted)" },
  );
  assert.deepEqual(
    classifyReceipt({ handed_at: "t1", stored_at: "t0", delivery: { outcome: "deferred", reason: "busy" } }),
    { code: "handed", tone: "is-handed", reason: null, label: "Przekazano" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "uncertain", reason: "transport_ambiguous" } }),
    {
      code: "uncertain",
      tone: "is-uncertain",
      reason: "transport_ambiguous",
      label: "Niepewne (transport_ambiguous)",
    },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "uncertain", reason: null } }, en),
    { code: "uncertain", tone: "is-uncertain", reason: null, label: "Uncertain" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "failed", reason: "native_unavailable" } }),
    {
      code: "failed",
      tone: "is-failed",
      reason: "native_unavailable",
      label: "Błąd dostarczenia (native_unavailable)",
    },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "failed", reason: null } }, en),
    { code: "failed", tone: "is-failed", reason: null, label: "Delivery failed" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "deferred", reason: "busy" } }),
    { code: "deferred", tone: "is-deferred", reason: "busy", label: "Odroczone (busy)" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "deferred", reason: null } }, en),
    { code: "deferred", tone: "is-deferred", reason: null, label: "Deferred" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: { outcome: "claimed", reason: null } }, en),
    { code: "claimed", tone: "is-claimed", reason: null, label: "Delivering" },
  );
  assert.deepEqual(
    classifyReceipt({ stored_at: "t0", delivery: null }),
    { code: "stored", tone: "is-stored", reason: null, label: "Zapisano" },
  );
  assert.deepEqual(
    classifyReceipt({}),
    { code: "pending", tone: "is-stored", reason: null, label: "Oczekuje" },
  );

  const emptySummary = summarizeReceipts([]);
  assert.equal(emptySummary.total, 0);
  assert.equal(emptySummary.tone, "is-stored");
  assert.equal(emptySummary.hasWarning, false);
  assert.equal(emptySummary.label, "Potwierdzenia: 0/0");

  const acked = summarizeReceipts([{ replying_message_id: "r1" }, { acknowledged_at: "t1" }]);
  assert.equal(acked.tone, "is-acked");
  assert.equal(acked.confirmed, 2);
  assert.equal(acked.label, "Potwierdzenia: 2/2");

  const handedAll = summarizeReceipts([{ acknowledged_at: "t1" }, { handed_at: "t2" }]);
  assert.equal(handedAll.tone, "is-handed");
  assert.equal(handedAll.label, "Potwierdzenia: 1/2 · przekazano: 1");

  const deferredOnly = summarizeReceipts([
    { stored_at: "t0", delivery: { outcome: "deferred", reason: "busy" } },
    { stored_at: "t0" },
  ]);
  assert.equal(deferredOnly.tone, "is-deferred");
  assert.equal(deferredOnly.hasWarning, true);
  assert.equal(deferredOnly.pending, 1);
  assert.equal(deferredOnly.label, "Potwierdzenia: 0/2 · problemy: 1");

  const uncertainBeatsDeferred = summarizeReceipts([
    { stored_at: "t0", delivery: { outcome: "deferred", reason: "busy" } },
    { stored_at: "t0", uncertainty_reason: "claim_expired" },
  ]);
  assert.equal(uncertainBeatsDeferred.tone, "is-uncertain");

  const mixed = summarizeReceipts([
    { replying_message_id: "r1" },
    { handed_at: "t1" },
    { stored_at: "t0", uncertainty_reason: "claim_expired" },
    { stored_at: "t0", delivery: { outcome: "failed", reason: "native_unavailable" } },
    { stored_at: "t0", delivery: { outcome: "claimed" } },
  ], en);
  assert.equal(mixed.total, 5);
  assert.equal(mixed.confirmed, 1);
  assert.equal(mixed.handed, 1);
  assert.equal(mixed.issues, 2);
  assert.equal(mixed.pending, 1);
  assert.equal(mixed.hasWarning, true);
  assert.equal(mixed.tone, "is-failed");
  assert.equal(mixed.label, "Confirmed: 1/5 · handed: 1 · issues: 2");
});
"""


def test_web_assets_allowlist_matches_files_on_disk() -> None:
    declared = [name for name, _, _ in UI_ASSETS]
    assert len(declared) == 10
    assert len(declared) == len(set(declared))
    assert SERVED_ASSET_NAMES == ("index.html", *declared)
    assert len(SERVED_ASSET_NAMES) == 11
    # Every JS/CSS/font file in agent_chat/web/ must be explicitly allowlisted (no orphans or undeclared assets).
    on_disk = sorted(
        path.name for path in WEB.iterdir()
        if path.is_file() and path.suffix in {".js", ".css", ".ttf"}
    )
    assert sorted(declared) == on_disk


def test_web_js_files_avoid_unsafe_html_sinks() -> None:
    # Assignment to outerHTML is forbidden; read-only row.outerHTML in reconcileRows is permitted.
    # dom.js names the forbidden props strictly inside its FORBIDDEN_PROPS guard set.
    guard_line = 'const FORBIDDEN_PROPS = new Set(["innerHTML", "outerHTML", "insertAdjacentHTML"]);'
    forbidden = (
        (re.compile(r"\binnerHTML\b"), "innerHTML"),
        (re.compile(r"\bouterHTML\s*="), "outerHTML assignment"),
        (re.compile(r"\binsertAdjacentHTML\b"), "insertAdjacentHTML"),
        (re.compile(r"\bdocument\.write\b"), "document.write"),
        (re.compile(r"\beval\s*\("), "eval("),
    )
    violations: list[str] = []
    for path in sorted(WEB.glob("*.js")):
        source = path.read_text(encoding="utf-8")
        if path.name == "dom.js":
            assert guard_line in source
            source = source.replace(guard_line, "", 1)
        for pattern, label in forbidden:
            if pattern.search(source):
                violations.append(f"{path.name}: {label}")
    assert violations == []


def test_web_es_modules_pass_node_syntax_and_unit_tests(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is required to check agent_chat/web/*.js ES modules")

    mod_dir = tmp_path / "web"
    mod_dir.mkdir()
    (mod_dir / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
    for path in sorted(WEB.glob("*.js")):
        target = mod_dir / path.name
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        checked = subprocess.run(
            [node, "--check", str(target)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        assert checked.returncode == 0, f"{path.name}: {checked.stderr}"

    test_file = mod_dir / "modules.test.js"
    test_file.write_text(NODE_MODULE_TESTS, encoding="utf-8")
    run = subprocess.run(
        [node, "--test", str(test_file)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert run.returncode == 0, f"{run.stdout}\n{run.stderr}"
