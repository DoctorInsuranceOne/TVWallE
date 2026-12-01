"use strict";
// TVWallE controller: the Network page. Every request the kiosk's Firefox
// makes, as controller.py records it over WebDriver BiDi (GET /api/network).

const $ = (id) => document.getElementById(id);
const PROBLEM_WAIT_MS = 5000;
const SHOW_ROWS = 500;

const entries = new Map(); // key -> entry
let seq = 0;
let logSize = 1000;
let clockOffset = 0; // the kiosk's clock minus this browser's
let paused = false;
let open = null; // key of the row whose detail is shown
let last = null; // the last /api/network answer

async function api(path, body) {
  const options = { credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const res = await fetch(path, options);
  let data = {};
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) {
    const err = new Error(data.error || `The kiosk answered with error ${res.status}.`);
    err.status = res.status;
    throw err;
  }
  return data;
}

function say(text, kind) {
  $("message").textContent = text || "";
  $("message").className = kind || "";
}

const now = () => Date.now() + clockOffset;

function clock(ms) {
  if (!ms) return "";
  return new Date(ms - clockOffset).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit", second: "2-digit" });
}

function duration(ms) {
  if (ms === null || ms === undefined || ms < 0) return "";
  if (ms < 1000) return ms + " ms";
  if (ms < 60000) return (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + " s";
  const m = Math.floor(ms / 60000);
  return m + " min " + Math.round((ms % 60000) / 1000) + " s";
}

function bytes(n) {
  if (n === null || n === undefined) return "";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " kB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function pending(e) { return (e.state === "waiting" || e.state === "receiving") && !e.early; }
function took(e) {
  if (pending(e)) return now() - e.started;
  return e.ended && e.started ? e.ended - e.started : null;
}

function problem(e) {
  if (e.state === "failed") return true;
  if (pending(e)) return took(e) > PROBLEM_WAIT_MS;
  return typeof e.status === "number" && e.status >= 400;
}

// Split as given (new URL() would re-encode the "…" of a hidden value).
function split(url) {
  const m = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]*)(.*)$/i.exec(url || "");
  return m ? { domain: m[1], path: m[2] || "/" } : { domain: "", path: url || "" };
}

function statusText(e) {
  if (e.state === "failed") return "failed";
  if (e.state === "lost") return "no answer recorded";
  if (e.early && (e.state === "waiting" || e.state === "receiving")) return "started before recording";
  if (pending(e)) return (e.state === "receiving" ? "receiving " : "waiting ") + duration(took(e));
  let t = e.status === undefined || e.status === null ? "" : String(e.status);
  if (e.from_cache) t += " (cache)";
  return t;
}

function cell(text, cls) {
  const td = document.createElement("td");
  td.textContent = text;
  if (cls) td.className = cls;
  return td;
}

// The phases Firefox reports (milliseconds, all on one clock).
function phases(t) {
  if (!t) return [];
  const span = (a, b) => (t[a] !== undefined && t[b] !== undefined && t[b] >= t[a] && t[a] > 0 ? t[b] - t[a] : null);
  const tls = t.tlsStart > 0;
  return [
    ["Looking up the address (DNS)", span("dnsStart", "dnsEnd")],
    ["Connecting", tls ? span("connectStart", "tlsStart") : span("connectStart", "connectEnd")],
    ["Securing the connection (TLS)", tls ? span("tlsStart", "tlsEnd") : null],
    ["Waiting for the server", span("requestStart", "responseStart")],
    ["Receiving the answer", span("responseStart", "responseEnd")],
  ].filter(([, v]) => v !== null);
}

function detail(e) {
  const tr = document.createElement("tr");
  tr.className = "detail";
  const td = document.createElement("td");
  td.colSpan = 8;
  const lines = [["Address", e.url]];
  if (e.error) lines.push(["Firefox's reason", e.error]);
  if (e.state === "lost") lines.push(["Note", "Still waiting when the browser connection ended (a browser restart, usually); its end was never recorded."]);
  if (e.early && e.state !== "done" && e.state !== "failed") lines.push(["Note", "It started just before recording began, so Firefox may never report its end."]);
  if (e.status_text) lines.push(["Answer", `${e.status} ${e.status_text}`]);
  if (e.mime) lines.push(["Content type", e.mime]);
  if (e.type) lines.push(["Kind", e.type + (e.document ? " (a page)" : "")]);
  lines.push(["Started", clock(e.started)]);
  if (!pending(e) && e.ended) lines.push(["Ended", clock(e.ended)]);
  for (const [name, value] of phases(e.timings)) lines.push([name, duration(Math.round(value))]);
  if (e.from_cache) lines.push(["From cache", "yes"]);
  if (e.by_page) lines.push(["Note", "Firefox didn't report its end; the page's own record shows it finished (times are approximate)."]);
  const dl = document.createElement("dl");
  for (const [k, v] of lines) {
    const dt = document.createElement("dt");
    dt.textContent = k;
    const dd = document.createElement("dd");
    dd.textContent = v;
    dl.append(dt, dd);
  }
  td.append(dl);
  tr.append(td);
  return tr;
}

function render() {
  if (!last) return;
  $("net-state").textContent = last.connected
    ? "Recording since " + clock(last.connected_at)
    : "Not recording: " + (last.error || "not connected to the browser");
  $("net-state").className = last.connected ? "title" : "title bad";

  const all = [...entries.values()];
  const waiting = all.filter(pending).length;
  const problems = all.filter(problem).length;
  $("net-counts").textContent = `${all.length} requests · ${waiting} waiting · ${problems} problems` +
    (paused ? " · paused" : "");

  const text = $("net-filter").value.trim().toLowerCase();
  const onlyProblems = $("net-problems").checked;
  const shown = all
    .filter((e) => !onlyProblems || problem(e))
    .filter((e) => !text || `${e.method} ${statusText(e)} ${e.url} ${e.type || ""} ${e.error || ""}`.toLowerCase().includes(text))
    .sort((a, b) => (b.started || 0) - (a.started || 0));

  const body = $("net-rows");
  body.replaceChildren();
  for (const e of shown.slice(0, SHOW_ROWS)) {
    const { domain, path } = split(e.url);
    const tr = document.createElement("tr");
    tr.className = problem(e) ? "bad" : pending(e) ? "waiting" : "";
    tr.append(cell(clock(e.started)), cell(statusText(e), "status"), cell(e.method), cell(domain),
      cell(path, "path"), cell(e.type || (e.document ? "page" : "")), cell(bytes(e.size), "num"),
      cell(duration(took(e)), "num"));
    tr.addEventListener("click", () => { open = open === e.key ? null : e.key; render(); });
    body.append(tr);
    if (open === e.key) body.append(detail(e));
  }
  $("net-more").textContent = shown.length > SHOW_ROWS
    ? `Showing the newest ${SHOW_ROWS} of ${shown.length}. Use the filter to narrow it down.`
    : shown.length ? "" : "No requests match.";
}

async function poll() {
  if (paused) { render(); return; }
  try {
    const r = await api("/api/network?since=" + seq);
    clockOffset = r.now - Date.now();
    if (r.reset) entries.clear();
    for (const e of r.entries) entries.set(e.key, e);
    seq = r.seq;
    logSize = r.size || logSize;
    if (entries.size > logSize) {
      const oldest = [...entries.values()].sort((a, b) => (a.started || 0) - (b.started || 0));
      for (const e of oldest.slice(0, entries.size - logSize)) entries.delete(e.key);
    }
    last = r;
    $("signin").hidden = true;
    $("net").hidden = false;
    say("");
  } catch (e) {
    if (e.status === 401) {
      $("signin").hidden = false;
      $("net").hidden = true;
      return;
    }
    say("Can't reach the kiosk. " + e.message, "error");
  }
  render();
}

$("net-filter").addEventListener("input", render);
$("net-problems").addEventListener("change", render);
$("net-pause").addEventListener("click", () => {
  paused = !paused;
  $("net-pause").textContent = paused ? "Resume" : "Pause";
  if (!paused) poll(); else render();
});
$("net-clear").addEventListener("click", async () => {
  try {
    await api("/api/network/clear", {});
    entries.clear();
    open = null;
    seq = 0;
    poll();
  } catch (e) {
    say(e.message, "error");
  }
});

$("host").textContent = location.host;
poll();
setInterval(() => { if (!document.hidden) poll(); }, 2000);
