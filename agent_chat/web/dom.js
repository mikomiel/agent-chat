// Inert-text DOM utilities. Server-supplied values always enter via textContent or text nodes.

export const el = (id) => document.getElementById(id);

export function text(tag, value, className) {
  const node = document.createElement(tag);
  node.textContent = value == null ? "—" : String(value);
  if (className) node.className = className;
  return node;
}

// Isolates a session- or room-controlled label so bidirectional controls cannot reorder text around it.
export function bdi(value, className) {
  return text("bdi", value, className);
}

const FORBIDDEN_PROPS = new Set(["innerHTML", "outerHTML", "insertAdjacentHTML"]);

function appendChild(node, child) {
  if (child === null || child === undefined || child === false) return;
  if (Array.isArray(child)) {
    for (const item of child) appendChild(node, item);
    return;
  }
  if (typeof child === "string" || typeof child === "number") {
    node.append(document.createTextNode(String(child)));
    return;
  }
  node.append(child);
}

export function h(tag, attrs = null, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (FORBIDDEN_PROPS.has(key)) throw new Error(`FORBIDDEN_DOM_PROP:${key}`);
      if (key === "className" || key === "class") {
        node.className = String(value);
      } else if (key === "dataset" && typeof value === "object") {
        for (const [dKey, dValue] of Object.entries(value)) {
          if (dValue !== null && dValue !== undefined) node.dataset[dKey] = String(dValue);
        }
      } else if (key === "for" || key === "htmlFor") {
        node.htmlFor = String(value);
      } else if (key === "datetime" || key === "dateTime") {
        node.dateTime = String(value);
      } else if (key === "colSpan" || key === "tabIndex" || key === "maxLength" || key === "rows") {
        node[key] = value;
      } else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === "hidden" || key === "disabled" || key === "open" || key === "required") {
        node[key] = Boolean(value);
      } else if (key === "type" || key === "value" || key === "id" || key === "title" || key === "role" || key === "scope") {
        node[key] = String(value);
      } else {
        node.setAttribute(key, value === true ? "" : String(value));
      }
    }
  }
  for (const child of children) appendChild(node, child);
  return node;
}

function identifier(value) {
  return text("code", value == null ? "—" : String(value), "identifier");
}

export function definition(term, value) {
  const dt = text("dt", term);
  const dd = document.createElement("dd");
  dd.append(identifier(value));
  return [dt, dd];
}

// The markup that each shown row was built with.
const rowMarkup = new WeakMap();
const rowKey = (row) => row.dataset.messageId ?? row.dataset.sessionId;

// Shows the freshly built `rows` in `list`. A row that was built with the same markup before keeps its node, and with
// it a text selection, the focus and an open disclosure; only the other rows are inserted, replaced or removed. The
// builders therefore leave out view state (open, disabled, hidden, selected), which the callers set on the shown rows.
export function reconcileRows(list, rows) {
  const old = new Map(Array.from(list.children, (row) => [rowKey(row), row]));
  const focused = list.contains(document.activeElement) ? document.activeElement : null;
  let focus = focused;
  const next = rows.map((row) => {
    const markup = row.outerHTML;
    const shown = old.get(rowKey(row));
    if (shown && rowMarkup.get(shown) === markup) return shown;
    rowMarkup.set(row, markup);
    if (typeof shown?.querySelectorAll === "function" && typeof row?.querySelectorAll === "function") {
      const nextDetails = Array.from(row.querySelectorAll("details"));
      Array.from(shown.querySelectorAll("details")).forEach((detail, index) => {
        if (!detail.open) return;
        const match = detail.className
          ? nextDetails.find((candidate) => candidate.className === detail.className)
          : nextDetails[index];
        if (match) match.open = true;
      });
    }
    if (typeof shown?.querySelector === "function" && shown.querySelector(".body.is-expanded")) {
      const body = row.querySelector?.(".body");
      if (body) {
        body.classList?.remove("is-clamped");
        body.classList?.add("is-expanded");
      }
      const toggle = row.querySelector?.(".body-toggle");
      if (toggle) {
        toggle.setAttribute?.("aria-expanded", "true");
        if (toggle.dataset?.collapseLabel) toggle.textContent = toggle.dataset.collapseLabel;
      }
    }
    if (shown?.contains(focused)) {
      focus = Array.from(row.querySelectorAll("button, summary")).find((control) =>
        control.className === focused.className && control.dataset.role === focused.dataset.role);
    }
    return row;
  });
  const kept = new Set(next);
  for (const row of Array.from(list.children)) if (!kept.has(row)) row.remove();
  next.forEach((row, index) => {
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] ?? null);
  });
  // After the last row: focus lays the page out, and a shorter list would cut the scroll position.
  focus?.focus({ preventScroll: true });
}
