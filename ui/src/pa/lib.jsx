// Shared helpers for the provider PA hub UI (r2). Data comes only from pa-hub-api.
import { useEffect, useRef, useState } from "react";

export async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json", ...(opts.headers || {}) }, ...opts });
  if (!r.ok) throw new Error(`${r.status} ${(await r.text()).slice(0, 300)}`);
  return r.json();
}
export const post = (path, body, headers) => api(path, { method: "POST", body: JSON.stringify(body || {}), headers });
export const put = (path, body, headers) => api(path, { method: "PUT", body: JSON.stringify(body || {}), headers });

// One EventSource for the app; subscribers get every pa_events NOTIFY payload.
const subs = new Set();
let es = null;
let liveState = false;
const liveSubs = new Set();
function setLive(v) { liveState = v; liveSubs.forEach((f) => f(v)); }
function ensureES() {
  if (es) return;
  es = new EventSource("/api/events");
  es.onopen = () => setLive(true);
  // The SPCS ingress can drop the stream (idle cut, expired session). The browser retries by itself unless it gave
  // up (readyState CLOSED); then open a fresh one. useEvents also polls, so a dead stream never freezes the screen.
  es.onerror = () => {
    setLive(false);
    if (es && es.readyState === EventSource.CLOSED) { es = null; setTimeout(ensureES, 3000); }
  };
  es.onmessage = (m) => { let d = {}; try { d = JSON.parse(m.data || "{}"); } catch { /* ping */ } subs.forEach((f) => f(d)); };
}
export function useLive() {
  const [on, setOn] = useState(liveState);
  useEffect(() => { ensureES(); liveSubs.add(setOn); return () => liveSubs.delete(setOn); }, []);
  return on;
}
// Debounced refetch on any matching event. filter(ev) -> bool.
export function useEvents(onEvent, filter, deps = []) {
  const fn = useRef(onEvent);
  fn.current = onEvent;
  useEffect(() => {
    ensureES();
    let t = null;
    const h = (ev) => { if (!filter || filter(ev)) { clearTimeout(t); t = setTimeout(() => fn.current(ev), 250); } };
    subs.add(h);
    // Safety net for missed or buffered events: refetch on a timer (faster while the stream is down) and whenever
    // the tab comes back into view.
    let poll = null;
    const tick = () => { if (!document.hidden) fn.current({ kind: "poll" }); poll = setTimeout(tick, liveState ? 15000 : 5000); };
    poll = setTimeout(tick, liveState ? 15000 : 5000);
    const vis = () => { if (!document.hidden) fn.current({ kind: "poll" }); };
    document.addEventListener("visibilitychange", vis);
    window.addEventListener("focus", vis);
    return () => {
      subs.delete(h); clearTimeout(t); clearTimeout(poll);
      document.removeEventListener("visibilitychange", vis); window.removeEventListener("focus", vis);
    };
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps
}

export const LANE = {
  auto: { n: "Automated", cls: "a", pill: "p-teal", tag: "Human on the loop", biz: "AI prepares automatically" },
  sup: { n: "Supervised", cls: "s", pill: "p-acc", tag: "Human in the loop", biz: "AI prepares, staff review" },
  int: { n: "Interactive", cls: "i", pill: "p-pur", tag: "Human-led", biz: "Staff work with AI assistant" },
  fix: { n: "Fix before submit", cls: "x", pill: "p-bad", tag: "Stopped", biz: "Fix before sending" },
  no_pa: { n: "No PA required", cls: "x", pill: "p-mute", tag: "Released", biz: "No authorization needed" },
};

export const STATUS = {
  DECIDING: ["Deciding route", "p-mute"], BUILDING: ["Agents building packet", "p-acc"],
  AWAITING_COORDINATOR: ["Awaiting coordinator", "p-warn"], AWAITING_COSIGN: ["Awaiting clinician co-sign", "p-warn"],
  FINALIZING: ["Co-signed · releasing", "p-acc"],
  INTERACTIVE: ["Human-led (Interactive)", "p-pur"], NEEDS_FIX: ["Fix before submit", "p-bad"],
  NO_PA_REQUIRED: ["No PA required", "p-mute"], RELEASING: ["Released · queued to payer", "p-ok"],
  SUBMITTED: ["Submitted to payer", "p-acc"], PENDED: ["Pended at payer", "p-warn"], INFO_REQUESTED: ["Payer asked for info", "p-warn"], APPROVED: ["Approved", "p-ok"],
  DENIED: ["Denied", "p-bad"], CANCELLED: ["Cancelled", "p-mute"], ERROR: ["Error", "p-bad"],
};
export const NEEDS_ME = new Set(["AWAITING_COORDINATOR", "AWAITING_COSIGN", "INTERACTIVE", "NEEDS_FIX"]);
export const DONE = new Set(["RELEASING", "SUBMITTED", "PENDED", "APPROVED", "DENIED", "CANCELLED", "NO_PA_REQUIRED"]);

export const Pill = ({ c, children, title }) => <span className={`pill ${c}`} title={title}>{children}</span>;
export const StatusPill = ({ s }) => { const [t, c] = STATUS[s] || [s, "p-mute"]; return <Pill c={c}>{t}</Pill>; };

export function ago(ts) {
  if (!ts) return "";
  return dur((Date.now() - new Date(ts).getTime()) / 1000);
}
// seconds -> "9s" | "4m 10s" | "2h 5m" | "3d"
export function dur(s) {
  s = Math.max(0, s || 0);
  return s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.floor(s / 60)}m${s < 600 ? ` ${Math.round(s % 60)}s` : ""}`
    : s < 86400 ? `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m` : `${Math.floor(s / 86400)}d`;
}
export const span = (a, b) => (a && b ? (new Date(b) - new Date(a)) / 1000 : null);
export const clock = (ts) => (ts ? new Date(ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) : "");
export const ms = (v) => (v == null ? "" : v < 1000 ? `${v} ms` : `${(v / 1000).toFixed(1)} s`);
export const initials = (s) => (s || "").split(/\s+/).filter(Boolean).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
export const agentName = (fqn) => (fqn || "").split(".").pop().replace(/^PA_/, "").replace(/_AGENT$/, "").replace(/_/g, " ").toLowerCase().replace(/\b\w/g, (m) => m.toUpperCase());

// Business wording for event summaries (Technical mode shows them verbatim).
const PLAIN = [
  [/Managed CoCo started with skill .*/i, "AI assistant started preparing the request"],
  [/snowflake_sql_execute -> PA_(\w+)_AGENT: (\w+)/, (m, a, s) => `${agentName(a)} check ${s === "success" ? "done" : s}`],
  [/snowflake_sql_execute: \w+/, "Looked up records"], [/skill: \w+/, "Loaded instructions"],
  [/CoCo returned status=(\w+), readiness ([\d.]+)/, (m, s, r) => (s === "ready" ? `AI finished: ready (${Math.round(r * 100)}%)` : "AI could not finish on its own")],
  [/Dispatched to (\w+): (.*)/, (m, l, r) => `Handed to ${LANE[l]?.biz || l}: ${r}`], [/Dispatched to (\w+)/, (m, l) => `Sent to ${LANE[l]?.biz || l}`],
  [/Lane (\w+) via (\w+).*/, (m, l) => `Routed to ${LANE[l]?.biz || l}`],
  [/readiness ([\d.]+), (\d+)\/(\d+) met, (\d+) structural gap\(s\)( - BLOCKING)?/, (m, r, a, b, g, blk) =>
    `Quality check ${Math.round(r * 100)}%: ${a} of ${b} criteria met${+g ? `, ${g} gap(s)` : ""}${blk ? " — blocked" : ""}`],
  [/(\d+)\/(\d+) items cited from chart/, "$1 of $2 answers backed by chart notes"],
  [/PASS - .*/, "Final check passed"], [/BLOCKED - .*/, "Final check: not ready to send"],
  [/PAS bundle queued for payer/, "Request ready to send to the payer"], [/Submitted to payer PAS.*/, "Sent to the payer"],
];
export const plain = (s, biz) => (biz && s ? PLAIN.reduce((t, [r, v]) => t.replace(r, v), s) : s);

// Theme: light default, persisted.
export function useTheme() {
  const [t, setT] = useState(() => localStorage.getItem("pa-theme") || "light");
  useEffect(() => { document.documentElement.dataset.theme = t; localStorage.setItem("pa-theme", t); }, [t]);
  return [t, () => setT(t === "dark" ? "light" : "dark")];
}

// VARIANT columns can reach the UI as JSON text (Snowflake connector); parse those, pass anything else through.
export const jsonish = (v, d) => { if (typeof v !== "string") return v ?? d; try { return JSON.parse(v) ?? d; } catch { return d; } };

// Sidebar: full or icon rail, persisted. The logo turns into the toggle on hover.
export function useNavRail() {
  const [rail, setRail] = useState(() => localStorage.getItem("pa-nav") === "rail");
  useEffect(() => { localStorage.setItem("pa-nav", rail ? "rail" : "open"); }, [rail]);
  return [rail, () => setRail((r) => !r)];
}
// SPCS ingress logout: ends the Snowflake session for this endpoint; the next visit asks to sign in again.
export const SignOut = () => (
  <a className="it signout" href="/sfc-endpoint/logout" onClick={(e) => { if (!window.confirm("Sign out of this app?")) e.preventDefault(); }}>
    <svg className="nav-ic" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" /><path d="M16 17l5-5-5-5M21 12H9" /></svg>
    <span className="tx">Sign out</span></a>
);
export const NavToggle = ({ onClick }) => (
  <button className="ws-tog" onClick={onClick} aria-label="Toggle sidebar"><img src="/icons/Snowflake_Icon.png" alt="Snowflake" />
    <svg className="exp" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 5v14" /><path d="M20 12H9" /><path d="m13 8-4 4 4 4" /></svg></button>
);
export const NAV_ICON = {
  dash: <svg className="nav-ic" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="3" /><path d="M8 16v-4M12 16V8M16 16v-6" /></svg>,
  tasks: <svg className="nav-ic" viewBox="0 0 24 24"><rect x="5" y="4" width="14" height="17" rx="2" /><path d="M9 4V3h6v1M9 13l2 2 4-4" /></svg>,
  all: <svg className="nav-ic" viewBox="0 0 24 24"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z" /><path d="M14 3v6h6M8 13h8M8 17h5" /></svg>,
  orders: <svg className="nav-ic" viewBox="0 0 24 24"><path d="M4 13l2-8h12l2 8v6a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z" /><path d="M4 13h4l1 2h6l1-2h4" /></svg>,
  arch: <svg className="nav-ic" viewBox="0 0 24 24"><circle cx="12" cy="5" r="2" /><circle cx="5" cy="19" r="2" /><circle cx="19" cy="19" r="2" /><path d="M12 7v5M12 12l-5 5M12 12l5 5" /></svg>,
};
