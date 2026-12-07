// Provider PA hub (r2). The payer account ships the same bundle and gets the payer UM hub (side from /healthz).
import React, { useEffect, useMemo, useState } from "react";
import Arch from "./Arch.jsx";
import Orders from "./Orders.jsx";
import PayerApp from "./payer/PayerApp.jsx";
import CaseView from "./pa/CaseView.jsx";
import { Chips, ProviderDashboard } from "./pa/Dashboard.jsx";
import { api, clock, DONE, dur, initials, LANE, NAV_ICON, NavToggle, NEEDS_ME, Pill, post, span, StatusPill, useEvents, useLive, useNavRail, useTheme } from "./pa/lib.jsx";

const VIEWS = [["dash", "Dashboard"], ["tasks", "My tasks"], ["all", "All prior auths"]];
const TASK = { approve: ["Approve", "Coordinator review of a Supervised packet", "p-warn"], cosign: ["Co-sign", "Clinician sign-off on each AI claim", "p-pur"],
  takeover: ["Take over", "Human-led Interactive work", "p-pur"], fix: ["Fix", "Payer data blocks submission", "p-bad"] };

function Mini({ c }) {
  const stage = { DECIDING: 1, BUILDING: 2, AWAITING_COORDINATOR: 2, AWAITING_COSIGN: 2, INTERACTIVE: 2, FINALIZING: 3, RELEASING: 4, SUBMITTED: 5, PENDED: 5, APPROVED: 6, DENIED: 6 }[c.status] ?? 0;
  const stop = c.lane === "fix" || c.lane === "no_pa";
  return <div className="mini">{Array.from({ length: 6 }, (_, i) => {
    let k = stop ? (i === 0 ? "d" : i === 1 ? (c.lane === "fix" ? "x" : "d") : "") : i < stage ? "d" : i === stage ? (NEEDS_ME.has(c.status) ? "w" : "a") : "";
    return <i key={i} className={k} />;
  })}</div>;
}

// Status-aware timing: turnaround for closed cases, current wait (and on whom) for open ones.
const WAIT_WARN_S = 300;
const WAIT_ON = { AWAITING_COORDINATOR: "Coordinator review", AWAITING_COSIGN: "Clinician co-sign", INTERACTIVE: "Interactive work", NEEDS_FIX: "Fix before submit" };
function TimeCell({ c }) {
  const now = new Date().toISOString(), hub = span(c.created_at, c.submitted_at);
  let main, sub = "", warn = false;
  if (c.decided_at && (c.status === "APPROVED" || c.status === "DENIED")) {
    main = `Decided in ${dur(span(c.created_at, c.decided_at))}`;
    sub = [hub != null && `Hub ${dur(hub)}`, c.submitted_at && `Payer ${dur(span(c.submitted_at, c.decided_at))}`].filter(Boolean).join(" · ");
  } else if (c.status === "NO_PA_REQUIRED" || c.status === "CANCELLED") {
    const end = c.last_event_at || c.updated_at;
    main = `${c.status === "CANCELLED" ? "Cancelled after" : "Cleared in"} ${dur(span(c.created_at, end))}`;
  } else if (c.submitted_at && (c.status === "SUBMITTED" || c.status === "PENDED")) {
    main = `${c.status === "PENDED" ? "Pended" : "At payer"} since ${clock(c.submitted_at)}`;
    sub = hub != null ? `Hub ${dur(hub)}` : "";
  } else if (NEEDS_ME.has(c.status)) {
    const since = c.waiting_since || c.updated_at;
    warn = span(since, now) > WAIT_WARN_S;
    main = `Waiting since ${clock(since)}`;
    sub = WAIT_ON[c.status] || "";
  } else {
    main = `Opened ${clock(c.created_at)}`;
    sub = c.last_step || "";
  }
  const title = [`Created ${clock(c.created_at)}`, c.submitted_at && `Submitted ${clock(c.submitted_at)}`, c.decided_at && `Decided ${clock(c.decided_at)}`].filter(Boolean).join(" · ");
  return <td title={title}><b className={warn ? "t-warn" : ""}>{main}</b>{sub && <><br /><span className="mute xs">{sub}</span></>}</td>;
}

function RouteCell({ c }) {
  const L = LANE[c.lane];
  if (!L) return <Pill c="p-mute">deciding</Pill>;
  const p = c.escalation_path || [];
  return <>{<Pill c={L.pill}>{L.n}</Pill>}{p.length > 1 && <Pill c="p-warn" title="Escalated"> ↧ {p.map((l) => LANE[l].n[0]).join("→")}</Pill>}</>;
}

function Worklist({ cases, onOpen }) {
  const [f, setF] = useState("all");
  const match = { all: () => true, need: (c) => NEEDS_ME.has(c.status), fix: (c) => c.lane === "fix", done: (c) => DONE.has(c.status) };
  const rows = cases.filter(match[f]);
  const chips = [["all", "All"], ["need", "Needs me", 0, true], ["fix", "Fix before submit"], ["done", "Released / submitted"]]
    .map(([k, l, , hot]) => [k, l, cases.filter(match[k]).length, hot]);
  return (
    <section className="wrap">
      <Chips items={chips} value={f} onChange={setF} />
      <div className="card tight">
        <table><thead><tr><th>Case</th><th>Patient · Service</th><th>Route</th><th>Journey</th><th>Status</th><th>Time</th></tr></thead>
          <tbody>{rows.map((c) => (
            <tr key={c.case_id} className={`row ${c.demo_batch ? "demo" : ""}`} onClick={() => onOpen(c.case_id)}>
              <td><b>{c.case_id}</b><br /><span className="mute">{c.order_id}</span></td>
              <td><b>{c.patient_name}</b>{c.urgent && <Pill c="p-bad">urgent</Pill>}<br /><span className="mute">{c.service} · CPT {c.cpt}</span></td>
              <td><RouteCell c={c} /><br /><span className="mute xs">{(c.route_reason || "").slice(0, 70)}</span></td>
              <td><Mini c={c} /></td><td><StatusPill s={c.status} />{(c.open_tasks || []).length > 0 && <div className="mute xs">needs: {c.open_tasks.join(", ")}</div>}</td>
              <TimeCell c={c} /></tr>))}
            {!rows.length && <tr><td colSpan="6" className="mute empty">Nothing here. Start a case from EHR orders, or start Demo mode from the admin menu.</td></tr>}
          </tbody></table>
      </div>
    </section>
  );
}

function Tasks({ tasks, onOpen }) {
  const t = tasks || { counts: {}, tasks: [] };
  return (
    <section className="wrap">
      <div className="grid g4">{Object.entries(TASK).map(([k, [n, d, c]]) => (
        <div key={k} className="card kpi"><small>{d}</small><b>{n} {t.counts[k] || 0}</b></div>))}</div>
      <div className="card tight"><table><thead><tr><th>Task</th><th>Case</th><th>Patient · Service</th><th>Detail</th></tr></thead>
        <tbody>{t.tasks.map((x) => (
          <tr key={x.task_id} className="row" onClick={() => onOpen(x.case_id)}>
            <td><Pill c={TASK[x.kind][2]}>{TASK[x.kind][0]}</Pill></td><td><b>{x.case_id}</b>{x.demo_batch && <Pill c="p-mute">demo</Pill>}</td>
            <td><b>{x.patient_name}</b><br /><span className="mute">{x.service}</span></td>
            <td className="mute xs">{x.kind === "approve" ? `readiness ${Number(x.detail?.readiness || 0).toFixed(2)}${x.detail?.blocking ? " · blocking" : ""}`
              : x.kind === "cosign" ? `${(x.detail?.claims || []).length} claims to verify` : x.kind === "takeover" ? (x.detail?.reason || "").slice(0, 80)
              : (x.detail?.checks || []).map((c) => c.detail).join("; ").slice(0, 90)}</td></tr>))}
          {!t.tasks.length && <tr><td colSpan="4" className="mute empty">No open tasks — the agents are handling everything in flight.</td></tr>}</tbody></table></div>
    </section>
  );
}

function Admin({ demo, onDone }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState("");
  const d = demo || {};
  const run = (k, p) => { setBusy(k); setMsg(""); p.then((r) => { setMsg(k === "reset" ? `Reset done · ${r.agent_threads_deleted ?? 0} threads removed · payer: ${typeof r.payer === "object" ? "ok" : r.payer || "skipped"}` : ""); onDone(); })
    .catch((e) => setMsg(String(e))).finally(() => setBusy("")); };
  const reset = () => { if (window.confirm("Reset ALL cases, events, tasks and demo orders on both provider and payer?\nThis returns the demo to its seeded state.")) run("reset", post("/api/admin/reset", { confirm: "RESET" })); };
  const ctl = (action, extra) => run(action, post("/api/admin/demo", { action, ...extra }));
  return (
    <div className="admin">
      <button className="btn ghost" onClick={() => setOpen(!open)}>Admin ▾</button>
      {open && <div className="menu card">
        <h3>Demo mode</h3>
        <div className="mute xs">Stream: one new case on a timer</div>
        <div className="row gap">{d.running && d.mode !== "burst" ? <button className="btn" disabled={!!busy} onClick={() => ctl("stop")}>■ Stop</button>
          : <button className="btn pri" disabled={!!busy || d.running} onClick={() => ctl("start", { interval_s: d.interval_s, speed: d.speed })}>▶ Start</button>}
          <select className="btn sm" value={d.speed || 1} onChange={(e) => ctl("configure", { speed: +e.target.value })}><option value="1">1×</option><option value="2">2×</option></select>
          <select className="btn sm" value={d.interval_s || 10} onChange={(e) => ctl("configure", { interval_s: +e.target.value })}>{[10, 20, 30, 45, 60].map((s) => <option key={s} value={s}>every {s}s</option>)}</select></div>
        <div className="mute xs mt8">Burst: all 7 scenarios at once, then stops</div>
        <div className="row gap"><button className="btn" disabled={!!busy || d.running} onClick={() => ctl("burst")}>
          {d.mode === "burst" ? "Launching 7…" : "⚡ Quick burst (7)"}</button></div>
        <label className="row gap mt8"><input type="checkbox" checked={!!d.persona} onChange={(e) => ctl("configure", { persona: e.target.checked })} />
          Demo persona acts on human steps <span className="mute xs">(off = you act)</span></label>
        {d.replay && <div className="note">DEMO_REPLAY=1 · recorded traces, no LLM cost</div>}
        <div className="mute xs mt8">{d.launched || 0} launched{d.batch ? ` · ${d.batch}` : ""}</div>
        <div className="log">{(d.log || []).slice(-6).map((l, i) => <div key={i}>{l}</div>)}</div>
        <h3 className="mt14">Reset</h3>
        <button className="btn bad" disabled={!!busy} onClick={reset}>{busy === "reset" ? "Resetting…" : "Reset"}</button>
        {msg && <div className="note mt8">{msg}</div>}
      </div>}
    </div>
  );
}

function ProviderApp({ hz }) {
  const [theme, toggleTheme] = useTheme();
  const live = useLive();
  const [aud, setAud] = useState(() => localStorage.getItem("pa-aud") || "biz");
  const [navRail, toggleNav] = useNavRail();
  const [view, setView] = useState("dash");
  const [sel, setSel] = useState(null);
  const [cases, setCases] = useState([]);
  const [tasks, setTasks] = useState(null);
  const [metrics, setMetrics] = useState(null);
  const [demo, setDemo] = useState(null);
  const [err, setErr] = useState("");
  const biz = aud === "biz", tech = !biz;
  useEffect(() => { document.body.dataset.aud = aud; localStorage.setItem("pa-aud", aud); if (aud === "biz" && view === "arch") setView("dash"); }, [aud]);
  const load = () => {
    api("/api/cases").then((r) => { setCases(r); setErr(""); }).catch((e) => setErr(String(e)));
    api("/api/tasks").then(setTasks).catch(() => {});
    api("/api/metrics").then(setMetrics).catch(() => {});
    api("/api/admin/demo").then(setDemo).catch(() => {});
  };
  useEffect(load, []);
  useEvents(load, (ev) => ["pa_case", "pa_task"].includes(ev.table) || ev.kind === "decision", []);
  useEffect(() => { if (!demo?.running) return undefined; const t = setInterval(() => api("/api/admin/demo").then(setDemo), 4000); return () => clearInterval(t); }, [demo?.running]);
  const counts = useMemo(() => ({
    tasks: tasks ? Object.values(tasks.counts).reduce((a, b) => a + b, 0) : 0, all: cases.length }), [cases, tasks]);
  const open = (id) => { setSel(id); setView("case"); };
  const recent = cases.slice(0, 6);
  const title = view === "case" ? sel : view === "orders" ? "EHR orders" : view === "arch" ? "E2E Architecture" : VIEWS.find((v) => v[0] === view)?.[1];
  return (
    <div className={`app2 ${navRail ? "nav-rail" : ""}`}>
      <aside className="side">
        <div className="ws"><NavToggle onClick={toggleNav} /><div><b>PA Hub</b><small>Lakeside Health · Provider</small></div></div>
        <div className="lbl">Worklist</div>
        {VIEWS.map(([k, t]) => <button key={k} className={`it ${view === k ? "on" : ""}`} onClick={() => { setView(k); setSel(null); }}>
          {NAV_ICON[k]}<span className="tx">{t}</span>{counts[k] != null && <span className={`c ${k === "tasks" && counts[k] ? "h" : ""}`}>{counts[k]}</span>}</button>)}
        <div className="lbl">Intake</div>
        <button className={`it ${view === "orders" ? "on" : ""}`} onClick={() => { setView("orders"); setSel(null); }}>{NAV_ICON.orders}<span className="tx">EHR orders</span></button>
        <div className="lbl">Recent cases</div>
        {recent.map((c) => <button key={c.case_id} className={`it ${sel === c.case_id && view === "case" ? "on" : ""}`} onClick={() => open(c.case_id)}>
          {c.lane && <span className={`pill ${LANE[c.lane].pill} tiny`}>{LANE[c.lane].n[0]}</span>}<span className="tx">{c.case_id}</span></button>)}
        {tech && <><div className="lbl">Platform</div>
          <button className={`it ${view === "arch" ? "on" : ""}`} onClick={() => { setView("arch"); setSel(null); }}>{NAV_ICON.arch}<span className="tx">E2E Architecture</span></button></>}
        <div className="persona"><b>PA coordinator</b>{hz?.user || "Lakeside Health · Ortho & Imaging"}
          <div className="live"><span className={`pulse ${live ? "" : "off"}`} />{live ? "Live · Postgres LISTEN/NOTIFY" : "Connecting…"}</div></div>
      </aside>
      <main className="main">
        <div className="top">
          
          <div><h1>{title}</h1><div className="crumb">Agentic PA submission · controller → Automated / Supervised / Interactive → release gate</div></div>
          <div className="sp" />
          {demo?.running && <span className="pill p-acc demo-pill">● DEMO MODE · {demo.in_flight} in flight</span>}
          <div className="seg"><button className={biz ? "on" : ""} onClick={() => setAud("biz")}>Business</button><button className={tech ? "on" : ""} onClick={() => setAud("tech")}>Technical</button></div>
          <button className="btn ghost" onClick={toggleTheme} aria-label="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
          <Admin demo={demo} onDone={load} />
        </div>
        {err && <div className="wrap"><div className="card bad">{err}</div></div>}
        {view === "case" && sel ? <CaseView caseId={sel} biz={biz} tech={tech} lanes={metrics?.lanes} onBack={() => { setView("all"); setSel(null); }} onGone={() => { setView("dash"); setSel(null); load(); }} />
          : view === "dash" ? <ProviderDashboard cases={cases} ai={metrics?.ai} tech={tech} />
          : view === "tasks" ? <Tasks tasks={tasks} onOpen={open} />
          : view === "orders" ? <section className="wrap legacy"><Orders onOpenCase={(id) => { load(); if (id) open(id); else setView("all"); }} /></section>
          : view === "arch" && tech ? <section className="wrap legacy"><Arch side="provider" /></section>
          : <Worklist cases={cases} onOpen={open} />}
      </main>
    </div>
  );
}

export default function App() {
  const [hz, setHz] = useState(null);
  useEffect(() => { api("/healthz").then(setHz).catch(() => setHz({ side: "provider" })); }, []);
  if (!hz) return null;
  document.title = hz.side === "payer" ? "Prior Authorization Payer" : "Prior Authorization Provider";
  return hz.side === "payer" ? <PayerApp hz={hz} /> : <ProviderApp hz={hz} />;
}

export { initials };
