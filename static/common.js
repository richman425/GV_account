// Shared by the GV accounts and Clients pages: helpers, copy, toast, detail pop-up, live updates.

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

async function api(url, options) {
  const res = await fetch(url, options);
  if (res.status === 401) {
    window.location.assign("/login");
    throw new Error("Login required");
  }
  return res;
}

async function sendJSON(url, method, body) {
  return api(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

// Error text from a failed save: FastAPI sends either a string or a list of field errors.
async function errorMessage(res, fallback) {
  const detail = (await res.json().catch(() => ({}))).detail;
  const message = Array.isArray(detail)
    ? detail.map((d) => String(d.msg || "").replace(/^Value error, /, "")).join(" ")
    : detail;
  return message || fallback;
}

function toast(text, tone) {
  const el = document.getElementById("toast");
  el.textContent = text;
  el.className = "toast" + (tone ? " " + tone : "");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { el.textContent = ""; }, 3500);
}

function setStatus(tone, text) {
  document.getElementById("status-dot").className = "dot" + (tone ? " " + tone : "");
  document.getElementById("status").textContent = text;
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const el = document.createElement("textarea");
  el.value = text;
  el.setAttribute("readonly", "");
  el.style.position = "fixed";
  el.style.left = "-9999px";
  document.body.appendChild(el);
  el.select();
  document.execCommand("copy");
  el.remove();
}

// Copy and flash "Copied" on the clicked element for a moment.
async function copyFrom(button, text) {
  try {
    await copyText(text);
    if (!button.dataset.shown) button.dataset.shown = button.textContent;
    button.textContent = "Copied";
    button.classList.add("copied");
    clearTimeout(button.copyTimer);
    button.copyTimer = setTimeout(() => {
      button.textContent = button.dataset.shown;
      button.classList.remove("copied");
    }, 1200);
  } catch (err) {
    toast("Copy failed: " + err.message, "bad");
  }
}

// A table cell value that copies itself when clicked ("—" when empty, "********" when secret).
function copyCell(row, key, { secret = false, label = key, shown = null } = {}) {
  const value = row[key] || "";
  if (!value) return `<div class="cell"><span class="val none">—</span></div>`;
  const hint = secret ? `Click to copy ${label}` : `${value} (click to copy)`;
  return `<div class="cell"><button class="val${secret ? " masked" : ""}" type="button"
    data-action="copy" data-id="${esc(row.id)}" data-field="${esc(key)}" title="${esc(hint)}"
    >${secret ? "********" : esc(shown ?? value)}</button></div>`;
}

// A web address that is safe to link to: http(s) only; "site.com/x" becomes "https://site.com/x".
function safeHref(value) {
  const text = String(value || "").trim();
  if (!text || /\s/.test(text)) return "";
  const withScheme = /^[a-z][a-z0-9+.-]*:/i.test(text) ? text : (/^[^/]+\.[a-z]{2,}/i.test(text) ? "https://" + text : "");
  try {
    const url = new URL(withScheme);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : "";
  } catch { return ""; }
}

// ---- Detail pop-up (job content, client info): read-only ---------------------------
// openDetail({ rowId, title, sub, fields: [{key, label, value}], onEdit }) and refreshDetail(rows)
const Detail = {
  rowId: null,
  shown: "",
  spec: null,
  el: () => document.getElementById("detail-modal"),

  open(spec) {
    this.rowId = spec.rowId;
    this.shown = "";
    this.spec = spec;
    this.paint(spec);
    this.el().hidden = false;
    document.getElementById("detail-close").focus();
  },

  paint(spec) {
    this.spec = spec;
    document.getElementById("detail-title").textContent = spec.title;
    document.getElementById("detail-sub").textContent = spec.sub || "";
    document.getElementById("detail-edit").textContent = spec.editLabel || "Edit";
    const shown = JSON.stringify(spec.fields.map((f) => [f.label, f.value]));
    if (shown === this.shown) return; // unchanged: don't disturb a text selection
    this.shown = shown;
    // Read-only text (no click-to-copy here); it can still be selected by hand. Link fields open in a new tab.
    document.getElementById("detail-body").innerHTML = spec.fields.map((f) => {
      const href = f.link ? safeHref(f.value) : "";
      const body = !f.value ? "—"
        : href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(f.value)}</a>`
        : esc(f.value);
      return `<div class="job-field">
        <div class="job-label">${esc(f.label)}</div>
        <div class="job-value${f.value ? "" : " empty-value"}">${body}</div>
      </div>`;
    }).join("");
  },

  close() {
    this.rowId = null;
    this.shown = "";
    this.spec = null;
    this.el().hidden = true;
  },

  init() {
    const modal = this.el();
    modal.addEventListener("click", (event) => {
      if (event.target === modal || event.target.closest("[data-close]")) return this.close();
      if (!this.spec) return;
      if (event.target.closest("#detail-edit")) {
        const onEdit = this.spec.onEdit;
        this.close();
        onEdit();
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !modal.hidden) this.close();
    });
  },
};

// ---- Live updates ------------------------------------------------------------------
// The server pushes {type: "snapshot", accounts, clients} on connect and after every change.
function connectLive(onSnapshot) {
  let retryMs = 1000;
  let pingTimer = null;
  const connect = () => {
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const socket = new WebSocket(`${scheme}://${location.host}/ws`);
    socket.onopen = () => {
      retryMs = 1000;
      setStatus("", "Live: changes from other users appear automatically");
      clearInterval(pingTimer);
      pingTimer = setInterval(() => { if (socket.readyState === 1) socket.send("ping"); }, 25000);
    };
    socket.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.type === "snapshot") onSnapshot(message);
    };
    socket.onclose = (event) => {
      clearInterval(pingTimer);
      if (event.code === 4401) { window.location.assign("/login"); return; }
      setStatus("warn", "Reconnecting… (changes from others will appear when back)");
      setTimeout(connect, retryMs);
      retryMs = Math.min(retryMs * 2, 15000);
    };
  };
  connect();
}

// "Someone else changed/deleted the row you have open" checks, shared by both pages.
function checkOpenRows(previousRows, nextRows, { editingId, closeForm, refreshDetail, what }) {
  const before = new Map(previousRows.map((r) => [r.id, JSON.stringify(r)]));
  if (editingId) {
    const row = nextRows.find((r) => r.id === editingId);
    if (!row) {
      closeForm();
      toast(`The ${what} you were editing was deleted by another user.`, "bad");
    } else if (before.has(editingId) && before.get(editingId) !== JSON.stringify(row)) {
      toast(`Someone else just changed the ${what} you are editing. Saving will replace their change.`, "bad");
    }
  }
  if (Detail.rowId) {
    const row = nextRows.find((r) => r.id === Detail.rowId);
    if (row) refreshDetail(row);
    else { Detail.close(); toast(`That ${what} was deleted by another user.`, "bad"); }
  }
}
