// Payer UM hub shell (Meridian Health Plan). Same layout and design system as the provider PA hub (App.jsx ProviderApp).
import React, { useEffect, useMemo, useState } from "react";
import Arch from "../Arch.jsx";
import { api, dur, NAV_ICON, NavToggle, Pill, post, useEvents, useLive, useNavRail, useTheme } from "../pa/lib.jsx";
import { Chips, PayerDashboard } from "../pa/Dashboard.jsx";
import AuthView from "./AuthView.jsx";
import { DONE, IN_REVIEW, LEVEL, LevelPill, Mini, OUTCOME, Path, SlaCell, StatusPill } from "./lib.jsx";
import "./payer.css";

const VIEWS = [["dash", "Dashboard"], ["tasks", "My review queue"], ["all", "All requests"]];
const TASK = { nurse_review: ["Nurse review", "UM nurse: approve, request info or refer", "p-acc"],
  md_review: ["Physician review", "Physician: decide and sign (only level that can deny)", "p-pur"],
  p2p: ["Peer-to-peer", "Offered to the ordering provider", "p-warn"] };

function Worklist({ cases, onOpen }) {
  const [f, setF] = useState("all");
  const soon = (c) => !DONE.has(c.status) && c.status !== "PENDED_INFO" && new Date(c.due_at) - Date.now() < 86400e3;
  const match = { all: () => true, due: soon, review: (c) => IN_REVIEW.has(c.status), pended: (c) => c.status === "PENDED_INFO", done: (c) => DONE.has(c.status) };
  const rows = cases.filter(match[f])
    .sort((a, b) => (f === "done" ? new Date(b.decided_at) - new Date(a.decided_at) : f === "all" ? 0 : new Date(a.due_at) - new Date(b.due_at)));
  const chips = [["all", "All"], ["due", "Due within 24h", 0, true], ["review", "In review"], ["pended", "Pended for info"], ["done", "Decided"]]
    .map(([k, l, , hot]) => [k, l, cases.filter(match[k]).length, hot]);
  return (
    <section className="wrap">
      <Chips items={chips} value={f} onChange={setF} />
      <div className="card tight">
        <table><thead><tr><th>Auth request</th><th>Member · Service</th><th>Review level</th><th>Journey</th><th>Status</th><th>Clock</th></tr></thead>
          <tbody>{rows.map((c) => (
            <tr key={c.auth_id} className={`row ${c.demo_batch ? "demo" : ""}`} onClick={() => onOpen(c.auth_id)}>
              <td><b>{c.auth_id}</b><br /><span className="mute">{c.provider_case}{c.submission_seq > 1 ? ` · sub ${c.submission_seq}` : ""}</span></td>
              <td><b>{c.member_name || c.member_id}</b>{c.review_type === "expedited" && <Pill c="p-bad">expedited</Pill>}<br />
                <span className="mute">{c.service || c.cpt} · {c.policy_id || `CPT ${c.cpt}`}</span></td>
              <td><LevelPill l={c.lane} /><Path c={c} /><br /><span className="mute xs">{(c.route_reason || "").slice(0, 70)}</span></td>
              <td><Mini c={c} /></td>
              <td><StatusPill s={c.status} />{c.outcome && DONE.has(c.status) && <div className="mute xs">{(OUTCOME[c.outcome] || [c.outcome])[0]}{c.auth_number ? ` · ${c.auth_number}` : ""}</div>}
                {(c.open_tasks || []).length > 0 && <div className="mute xs">needs: {c.open_tasks.map((t) => TASK[t]?.[0] || t).join(", ")}</div>}</td>
              <SlaCell c={c} /></tr>))}
            {!rows.length && <tr><td colSpan="6" className="mute empty">Nothing here. Requests arrive over PAS from the provider; to demo the plan side alone, use Admin → Burst.</td></tr>}
          </tbody></table>
      </div>
    </section>
  );
}

function Tasks({ tasks, onOpen }) {
  const t = tasks || { counts: {}, tasks: [] };
  return (
    <section className="wrap">
      <div className="grid g3">{Object.entries(TASK).map(([k, [n, d, c]]) => (
        <div key={k} className="card kpi"><small>{d}</small><b><Pill c={c}>{n}</Pill> {t.counts[k] || 0}</b></div>))}</div>
      <div className="card tight"><table><thead><tr><th>Task</th><th>Auth request</th><th>Member · Service</th><th>Detail</th><th>Clock</th></tr></thead>
        <tbody>{t.tasks.map((x) => (
          <tr key={x.task_id} className="row" onClick={() => onOpen(x.case_id)}>
            <td><Pill c={(TASK[x.kind] || [])[2] || "p-mute"}>{(TASK[x.kind] || [x.kind])[0]}</Pill></td>
            <td><b>{x.case_id}</b>{x.demo_batch && <Pill c="p-mute">demo</Pill>}</td>
            <td><b>{x.member_name}</b>{x.review_type === "expedited" && <Pill c="p-bad">expedited</Pill>}<br /><span className="mute">{x.service || x.cpt}</span></td>
            <td className="mute xs">{x.kind === "nurse_review" ? `criteria ${x.detail?.score?.met ?? "?"}/${x.detail?.score?.total ?? "?"} met${(x.detail?.unmet || []).length ? ` · open ${x.detail.unmet.join(", ")}` : ""}${x.detail?.blocked ? " · gate blocked last decision" : ""}`
              : (x.detail?.reason || x.detail?.note || "").slice(0, 90)}</td>
            <SlaCell c={{ ...x, created_at: x.created_at, waiting_since: x.created_at }} /></tr>))}
          {!t.tasks.length && <tr><td colSpan="5" className="mute empty">No open reviews — Auto is handling everything in flight.</td></tr>}</tbody></table></div>
    </section>
  );
}

function Admin({ demo, onDone }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState("");
  const d = demo || {};
  const run = (k, p) => { setBusy(k); setMsg(""); p.then((r) => { setMsg(k === "reset" ? `Reset done · ${r.agent_threads_deleted ?? 0} threads removed · audit ledger kept` : ""); onDone(); })
    .catch((e) => setMsg(String(e))).finally(() => setBusy("")); };
  const reset = () => { if (window.confirm("Reset ALL payer auth requests, events, tasks and notices?\nThe audit ledger is kept. The provider side is not touched (its admin reset fans out here).")) run("reset", post("/api/admin/reset", { confirm: "RESET" })); };
  const ctl = (action, extra) => run(action, post("/api/admin/demo", { action, ...extra }));
  return (
    <div className="admin">
      <button className="btn ghost" onClick={() => setOpen(!open)}>Admin ▾</button>
      {open && <div className="menu card">
        <h3>Demo mode</h3>
        <div className="mute xs">Burst: {(d.templates || []).length} PAS requests through the same $submit door (payer-only cases; a provider simulator answers requests for information)</div>
        <div className="row gap"><button className="btn" disabled={!!busy || d.running} onClick={() => ctl("burst")}>{d.mode === "burst" ? "Sending…" : `⚡ Burst (${(d.templates || []).length || 4})`}</button>
          <select className="btn sm" value={d.speed || 1} onChange={(e) => ctl("configure", { speed: +e.target.value })}><option value="1">1×</option><option value="2">2×</option></select></div>
        <ul className="xs mute">{(d.templates || []).map((t) => <li key={t.cpt}>{t.cpt}: {t.label}</li>)}</ul>
        <label className="row gap mt8"><input type="checkbox" checked={!!d.persona} onChange={(e) => ctl("configure", { persona: e.target.checked })} />
          Demo persona acts on reviews <span className="mute xs">(R. Okafor RN, Dr. L. Chen · off = you act)</span></label>
        <div className="mute xs mt8">{d.launched || 0} launched{d.batch ? ` · ${d.batch}` : ""} · {d.in_flight ?? 0} in flight</div>
        <div className="log">{(d.log || []).slice(-6).map((l, i) => <div key={i}>{l}</div>)}</div>
        <h3 className="mt14">Reset</h3>
        <button className="btn bad" disabled={!!busy} onClick={reset}>{busy === "reset" ? "Resetting…" : "Reset"}</button>
        {msg && <div className="note mt8">{msg}</div>}
      </div>}
    </div>
  );
}

export default function PayerApp({ hz }) {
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
  useEvents(load, (ev) => ["auth_request", "task"].includes(ev.table) || ev.kind === "decision", []);
  useEffect(() => { if (!demo?.running && !demo?.persona) return undefined; const t = setInterval(() => api("/api/admin/demo").then(setDemo), 4000); return () => clearInterval(t); }, [demo?.running, demo?.persona]);
  const counts = useMemo(() => ({
    tasks: tasks ? tasks.tasks.length : 0, all: cases.length }), [cases, tasks]);
  const open = (id) => { setSel(id); setView("case"); };
  const title = view === "case" ? sel : view === "arch" ? "E2E Architecture" : VIEWS.find((v) => v[0] === view)?.[1];
  return (
    <div className={`app2 payer ${navRail ? "nav-rail" : ""}`}>
      <aside className="side">
        <div className="ws"><NavToggle onClick={toggleNav} /><div><b>UM Hub</b><small>Meridian Health Plan · Payer</small></div></div>
        <div className="lbl">Worklist</div>
        {VIEWS.map(([k, t]) => <button key={k} className={`it ${view === k ? "on" : ""}`} onClick={() => { setView(k); setSel(null); }}>
          {NAV_ICON[k]}<span className="tx">{t}</span>{counts[k] != null && <span className={`c ${k === "tasks" && counts[k] ? "h" : ""}`}>{counts[k]}</span>}</button>)}
        <div className="lbl">Recent requests</div>
        {cases.slice(0, 6).map((c) => <button key={c.auth_id} className={`it ${sel === c.auth_id && view === "case" ? "on" : ""}`} onClick={() => open(c.auth_id)}>
          {c.lane && <span className={`pill ${LEVEL[c.lane].pill} tiny`}>{LEVEL[c.lane].s}</span>}<span className="tx">{c.auth_id}</span></button>)}
        {tech && <><div className="lbl">Platform</div>
          <button className={`it ${view === "arch" ? "on" : ""}`} onClick={() => { setView("arch"); setSel(null); }}>{NAV_ICON.arch}<span className="tx">E2E Architecture</span></button></>}
        <div className="persona"><b>UM reviewer</b>{hz?.user || "Meridian Health Plan · Utilization Management"}
          <div className="live"><span className={`pulse ${live ? "" : "off"}`} />{live ? "Live · Postgres LISTEN/NOTIFY" : "Connecting…"}</div></div>
      </aside>
      <main className="main">
        <div className="top">
          <div><h1>{title}</h1><div className="crumb">Utilization management · triage → Auto / UM nurse / physician → determination gate → PAS notice</div></div>
          <div className="sp" />
          {(demo?.running || demo?.persona) && <span className="pill p-acc demo-pill">● DEMO{demo.persona ? " · persona on" : ""} · {demo.in_flight} in flight</span>}
          <div className="seg"><button className={biz ? "on" : ""} onClick={() => setAud("biz")}>Business</button><button className={tech ? "on" : ""} onClick={() => setAud("tech")}>Technical</button></div>
          <button className="btn ghost" onClick={toggleTheme} aria-label="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
          <Admin demo={demo} onDone={load} />
        </div>
        {err && <div className="wrap"><div className="card bad">{err}</div></div>}
        {view === "case" && sel ? <AuthView caseId={sel} biz={biz} tech={tech} onBack={() => { setView("all"); setSel(null); }} />
          : view === "dash" ? <PayerDashboard cases={cases} kpis={metrics?.kpis} ai={metrics?.ai} tech={tech} />
          : view === "tasks" ? <Tasks tasks={tasks} onOpen={open} />
          : view === "arch" && tech ? <section className="wrap legacy"><Arch side="payer" /></section>
          : <Worklist cases={cases} onOpen={open} />}
      </main>
    </div>
  );
}
