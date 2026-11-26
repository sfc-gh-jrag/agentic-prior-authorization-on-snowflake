import React, { useEffect, useMemo, useState } from "react";
import Arch from "./Arch.jsx";
import PdfView from "./PdfView.jsx";
import Orders from "./Orders.jsx";

// One bundle for both accounts; side comes from /healthz.
const SIDES = {
  provider: {
    org: "Lakeside Health", title: "Provider Auth Workbench", who: "Priya Shah", role: "PA coordinator · provider account",
    steps: ["coverage_rules", ["evidence", "document"], "packet_critic", "coordinator_gate", "pas_submit"],
    gate: [
      { action: "approved", label: "Approve & submit", cls: "p" },
      { action: "sent_back", label: "Send back to agents", cls: "" },
      { action: "cancelled", label: "Cancel", cls: "" },
    ],
    email: "priya.shah@lakeside.org", newLabel: "New PA from order", orders: true, wait: /AWAITING/, final: /APPROVED|DENIED|CANCELLED|PENDED/,
  },
  payer: {
    org: "Meridian Health", title: "Payer UM Review", who: "R. Okafor, RN", role: "UM nurse reviewer · payer account",
    steps: ["eligibility", ["policy_adjudication", "clinical_summary"], "provider_context", "nurse_gate", "decision"],
    gate: [
      { action: "approved", label: "Approve", cls: "p" },
      { action: "pend_info", label: "Pend for info", cls: "" },
      { action: "refer_md", label: "Refer to medical director", cls: "" },
    ],
    email: "rn.okafor@meridian.org", newLabel: null, wait: /AWAITING/, final: /APPROVED|DENIED|PENDED/,
  },
};
const QUEUES = [["all", "Live · all auths"], ["need", "Needs me"], ["flight", "In flight"], ["done", "Completed"]];
const LBL = { done: "✓ Done", run: "Running", wait: "Waiting on you", todo: "Queued", skip: "Skipped", error: "Error" };
const ini = (s) => s.replace(/[^A-Za-z ]/g, "").split(" ").filter(Boolean).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
const nice = (s) => (s || "").replace(/_/g, " ");

async function api(path, opts) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

function summary(step, out) {
  if (!out) return "";
  switch (step) {
    case "coverage_rules": return out.pa_required ? `PA required · ${out.policy_id} v${out.version} · ${out.criteria?.length} criteria` : "No PA required";
    case "evidence": return `${out.criteria?.reduce((a, c) => a + (c.notes?.length || 0), 0)} chart citations across ${out.criteria?.length} criteria`;
    case "document": return out.count ? `${out.count} outside documents parsed` : "No outside documents on file";
    case "packet_critic": return `Readiness ${out.readiness}% · ${out.summary || ""}`;
    case "coordinator_gate": case "nurse_gate": return out.action ? `${nice(out.action)} by ${out.reviewer || ""}` : out.prompt || "";
    case "pas_submit": return out.queued ? "FHIR PAS Claim bundle queued to payer" : "";
    default: return out.summary || out.result || "";
  }
}

// Items the provider submitted (PAS bundle QuestionnaireResponse), so the nurse can ask for something specific.
function submittedItems(bundle) {
  const qr = (bundle?.entry || []).map((e) => e.resource || {}).find((r) => r.resourceType === "QuestionnaireResponse");
  return (qr?.item || []).map((it) => {
    const a = (it.answer || [{}])[0];
    const k = Object.keys(a).find((x) => x.startsWith("value"));
    return { linkId: it.linkId, text: it.text, answer: k ? String(a[k]) : "" };
  });
}

function PendForm({ bundle, busy, onSend, onCancel }) {
  const items = submittedItems(bundle);
  const [pick, setPick] = useState({});
  const [docType, setDocType] = useState("");
  const [note, setNote] = useState("");
  const requested = [
    ...items.filter((i) => pick[i.linkId]).map((i) => ({ linkId: i.linkId, text: `${i.text}: ${note || "please clarify / substantiate"}` })),
    ...(docType ? [{ docType, text: `Please send: ${docType}` }] : []),
  ];
  return (
    <div className="pend">
      <b>Request additional information from the provider</b>
      {items.length > 0 && <div className="pend-items">{items.map((i) => (
        <label key={i.linkId}><input type="checkbox" checked={!!pick[i.linkId]} onChange={() => setPick({ ...pick, [i.linkId]: !pick[i.linkId] })} />
          <span className="chip">{i.linkId}</span> {i.text} <i>({i.answer || "no answer"})</i></label>))}</div>}
      <input placeholder="Document needed (e.g. Imaging report, PT notes)" value={docType} onChange={(e) => setDocType(e.target.value)} />
      <textarea placeholder="What exactly do you need? (sent to the provider)" value={note} onChange={(e) => setNote(e.target.value)} />
      <div className="a">
        <button className="b p" disabled={busy || (!requested.length && !note)} onClick={() => onSend(note, requested.length ? requested : [{ text: note }])}>
          Send request to provider</button>
        <button className="b" onClick={onCancel}>Back</button>
      </div>
    </div>
  );
}

function TextView({ src }) {
  const [t, setT] = useState("Loading…");
  useEffect(() => { fetch(src).then((r) => r.text()).then(setT).catch((e) => setT(String(e))); }, [src]);
  return <pre className="out">{t}</pre>;
}

// documents the provider sent with the claim (saved to @CLAIM_DOCS by the gateway; links are short-lived)
function Documents({ bundle }) {
  const docs = (bundle?.entry || []).map((e) => e.resource).filter((r) => r?.resourceType === "DocumentReference")
    .map((r) => ({ id: r.id, type: r.type?.text, att: r.content?.[0]?.attachment || {} }));
  const [view, setView] = useState(null);
  if (!docs.length) return null;
  const src = (url) => `/api/cases/${(url.split("/CLAIM_DOCS/")[1] || "").split("/")[0]}/document?path=${encodeURIComponent(url)}`;
  const open = (d) => setView(view?.id === d.id ? null : { id: d.id, url: src(d.att.url), title: d.att.title });
  return (
    <div className="docs"><b>Documents from the provider</b>
      {docs.map((d) => {
        const stored = d.att.url?.includes("/CLAIM_DOCS/");
        return (
          <div key={d.id}>
            {stored ? <button className="lnk" onClick={() => open(d)}>{d.att.title || d.id}</button>
              : <span title="Reference only (not embedded)">{d.att.title || d.id}</span>}
            <span className="chip">{d.type}</span>
            {d.att.size ? <span className="sb"> {Math.max(1, Math.round(d.att.size / 1024))} KB</span> : <span className="sb"> reference only</span>}
          </div>
        );
      })}
      {view && (view.url.includes(".txt") ? <TextView src={view.url} /> : <PdfView src={view.url} />)}
      {view && <span className="sb"><a href={view.url} download>Download</a></span>}
    </div>
  );
}

function Node({ s, cfg, onDecide, busy, bundle }) {
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const out = s.output;
  const body = s.state === "run" ? "Working…" : s.state === "todo" ? "Queued" : summary(s.step, out);
  return (
    <div className={`n ${s.kind} ${s.state}`}>
      <span className="av">{s.kind === "human" ? "👤" : ini(nice(s.agent))}</span>
      <div style={{ minWidth: 0, flex: 1 }}>
        <div className="nh"><b>{nice(s.agent)}</b><span className="sb">{LBL[s.state] || s.state}</span></div>
        <div className="o">{nice(s.step)}{body ? ` · ${body}` : ""}</div>
        {s.tools?.length > 0 && s.state !== "todo" && (
          <div className="tl">{s.tools.map((t) => <span key={t} className="chip">⚙ {t}</span>)}</div>
        )}
        {s.step === "packet_critic" && out?.criteria && (
          <div className="crit">{out.criteria.map((c) => (
            <div key={c.id}><span className={c.status}>{c.status === "met" ? "●" : c.status === "partial" ? "◐" : "○"}</span>
              <span><b>{c.id}</b> {c.why} {c.cite?.length ? <span className="chip">{c.cite.join(", ")}</span> : null}</span></div>
          ))}</div>
        )}
        {s.state === "wait" && s.kind === "human" && (
          <div className="askbox">
            <b>Human checkpoint · {out?.prompt || "review required"}</b>
            {out?.response_to && <div className="resp">Follow-up submission #{out.submission}: the provider is answering “{out.response_to}”</div>}
            <Documents bundle={bundle} />
            {pending ? <PendForm bundle={bundle} busy={busy} onCancel={() => setPending(false)}
              onSend={(n, req) => { setPending(false); onDecide("pend_info", n, req); }} /> : <>
            <textarea placeholder="Note to the agents or the record (optional)" value={note} onChange={(e) => setNote(e.target.value)} />
            <div className="a">{cfg.gate.map((g, i) => (
              <button key={g.action} disabled={busy} className={`b ${g.cls}`}
                onClick={() => (g.action === "pend_info" ? setPending(true) : onDecide(g.action, note))}>
                {g.label}{i === 0 && <span className="kbd inv">A</span>}
              </button>
            ))}</div></>}
          </div>
        )}
        {out && s.state !== "todo" && <button className="more" onClick={() => setOpen(!open)}>{open ? "Hide" : "Show"} output</button>}
        {open && <pre className="out">{JSON.stringify(out, null, 2)}</pre>}
      </div>
    </div>
  );
}

function Graph({ steps, cfg, onDecide, busy, bundle }) {
  const by = Object.fromEntries(steps.map((s) => [s.step, s]));
  const ph = (step) => by[step] || { step, agent: step, kind: step.endsWith("_gate") ? "human" : "agent", state: "todo", tools: [] };
  const groups = cfg.steps.map((g) => (Array.isArray(g) ? g.map(ph) : [ph(g)]));
  const settled = (st) => st === "done" || st === "skip";
  return (
    <div className="g1">
      {groups.map((grp, i) => {
        const prev = i ? groups[i - 1] : null;
        const edge = !prev ? null : prev.every((p) => settled(p.state))
          ? (grp.some((n) => n.state === "run") ? "run" : grp.every((n) => n.state === "todo") ? "" : "done") : "";
        return (
          <React.Fragment key={i}>
            {prev && <div className={`ed ${edge}`} />}
            {grp.length > 1
              ? <div className="fork">{grp.map((n) => <Node key={n.step} s={n} cfg={cfg} onDecide={onDecide} busy={busy} bundle={bundle} />)}</div>
              : <Node s={grp[0]} cfg={cfg} onDecide={onDecide} busy={busy} bundle={bundle} />}
          </React.Fragment>
        );
      })}
    </div>
  );
}

const STEPS_TOTAL = 6;
function Dots({ r, cfg }) {
  const done = Math.min(r.done_steps || 0, STEPS_TOTAL);
  const need = cfg.wait.test(r.status), fin = cfg.final.test(r.status);
  return (
    <span className="dots">{Array.from({ length: STEPS_TOTAL }, (_, i) => {
      const cl = i < done || fin ? "d" : i === done ? (need ? "h" : "r") : "";
      return <i key={i} className={cl} />;
    })}</span>
  );
}

export default function PayerApp() {
  const [hz, setHz] = useState(null);
  const [cases, setCases] = useState([]);
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);
  const [live, setLive] = useState(false);
  const [busy, setBusy] = useState(false);
  const [queue, setQueue] = useState("all");
  const [view, setView] = useState("queue");
  const [q, setQ] = useState("");
  const [ans, setAns] = useState("");
  const [err, setErr] = useState("");
  const [theme, setTheme] = useState("light");
  const cfg = SIDES[hz?.side || "provider"];

  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);

  const loadCases = () => api("/api/cases").then((r) => { setCases(r); setErr(""); }).catch((e) => setErr(String(e)));
  const loadDetail = (id) => id && api(`/api/cases/${id}`).then(setDetail).catch((e) => setErr(String(e)));

  useEffect(() => { api("/healthz").then(setHz).catch(() => setHz({ side: "provider" })); loadCases(); }, []);
  useEffect(() => { setDetail(null); setAns(""); loadDetail(sel); }, [sel]);
  useEffect(() => {
    const es = new EventSource("/api/events");
    es.onopen = () => setLive(true);
    es.onerror = () => setLive(false);
    es.onmessage = (m) => {
      const ev = JSON.parse(m.data || "{}");
      loadCases();
      if (ev.case_id && ev.case_id === window.__sel) loadDetail(ev.case_id);
    };
    return () => es.close();
  }, []);
  useEffect(() => { window.__sel = sel; }, [sel]);

  const inQ = (r, k) => k === "need" ? cfg.wait.test(r.status)
    : k === "flight" ? !cfg.wait.test(r.status) && !cfg.final.test(r.status)
    : k === "done" ? cfg.final.test(r.status) : true;
  const rows = useMemo(() => cases.filter((r) => inQ(r, queue))
    .sort((a, b) => cfg.wait.test(b.status) - cfg.wait.test(a.status)), [cases, queue, cfg]);
  const idOf = (r) => r.case_id || r.claim_id;

  const decide = async (action, comment, requested) => {
    setBusy(true);
    try { await api(`/api/cases/${sel}/decide`, { method: "POST", body: JSON.stringify({ action, comment, requested, reviewer: cfg.email }) }); }
    catch (e) { setErr(String(e)); } finally { setBusy(false); }
  };

  useEffect(() => {
    const k = (e) => {
      if (/INPUT|TEXTAREA/.test(e.target.tagName)) return;
      if (e.key === "Escape") return setSel(null);
      const ids = rows.map(idOf), i = ids.indexOf(sel);
      if (e.key === "j" && i < ids.length - 1) setSel(ids[i + 1]);
      if (e.key === "k" && i > 0) setSel(ids[i - 1]);
      if (e.key === "a" && detail?.steps?.some((s) => s.kind === "human" && s.state === "wait")) decide(cfg.gate[0].action, "");
    };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  });

  const startNew = () => { setView("orders"); setSel(null); };
  const ask = async (e) => {
    e.preventDefault();
    setAns("Thinking…");
    const c = detail?.case || {};
    try { setAns((await api("/api/ask", { method: "POST", body: JSON.stringify({ question: q, case_id: sel, mrn: c.mrn || c.member_id }) })).answer); }
    catch (e2) { setAns(String(e2)); }
  };

  const needN = cases.filter((r) => cfg.wait.test(r.status)).length;
  const finN = cases.filter((r) => cfg.final.test(r.status)).length;
  const c = detail?.case;

  return (
    <div className={`app ${sel && view === "queue" ? "open" : ""}`}>
      <aside className="side">
        <div className="ws"><img src="/snowflake.png" alt="Snowflake" /><div><span>{cfg.org}</span><small>on Snowflake</small></div></div>
        <div className="lbl">Workspace</div>
        <div className={`it ${view !== "orders" && view !== "arch" ? "on" : ""}`}>{cfg.title}</div>
        {cfg.orders && (
          <button className={`it ${view === "orders" ? "on" : ""}`} onClick={() => { setView("orders"); setSel(null); }}>EHR orders</button>
        )}
        <div className="lbl">Queues</div>
        {QUEUES.map(([k, label]) => {
          const n = cases.filter((r) => inQ(r, k)).length;
          return (
            <button key={k} className={`it ${view === "queue" && queue === k ? "on" : ""}`} onClick={() => { setQueue(k); setView("queue"); }}>
              {label}<span className={`c ${k === "need" && n ? "h" : ""}`}>{n}</span>
            </button>
          );
        })}
        <div className="lbl">Platform</div>
        <button className={`it ${view === "arch" ? "on" : ""}`} onClick={() => { setView("arch"); setSel(null); }}>E2E Architecture</button>
        <div className="persona"><b>{cfg.who}</b>{cfg.role}</div>
        <div className="live"><span className={`dot ${live ? "on" : ""}`} />{live ? "Live" : "Connecting"} · {hz?.orchestrator === "langgraph" ? "LangGraph" : "Cortex Workflow"}</div>
      </aside>

      {view === "orders" ? (
        <section className="main">
          <div className="mh"><h1>EHR orders</h1><span className="s">CRD → DTR → pre-submission validation → triage</span>
            <div className="r"><button className="b" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>{theme === "dark" ? "☀ Light" : "☾ Dark"}</button></div>
          </div>
          <Orders onOpenCase={() => { setQueue("all"); setView("queue"); setTimeout(loadCases, 4000); }} />
        </section>
      ) : view === "arch" ? (
        <section className="main">
          <div className="mh"><h1>E2E Architecture</h1><span className="s">Data flow · provider ⇄ payer</span>
            <div className="r"><button className="b" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>{theme === "dark" ? "☀ Light" : "☾ Dark"}</button></div>
          </div>
          <Arch side={hz?.side || "provider"} />
        </section>
      ) : (
      <section className="main">
        <div className="mh">
          <h1>{QUEUES.find((x) => x[0] === queue)[1]}</h1>
          <span className="s">{rows.length} auths · {needN} need you</span>
          <div className="r">
            <span className="s keys"><span className="kbd">J</span>/<span className="kbd">K</span> move · <span className="kbd">A</span> approve · <span className="kbd">Esc</span> close</span>
            {cfg.newLabel && <button className="b p" disabled={busy} onClick={startNew}>{cfg.newLabel}</button>}
            <button className="b" onClick={loadCases}>Refresh</button>
            <button className="b" onClick={() => setTheme(theme === "dark" ? "light" : "dark")} aria-label="Toggle theme">
              {theme === "dark" ? "☀ Light" : "☾ Dark"}
            </button>
          </div>
        </div>
        <div className="list">
          {err && <div className="empty bad">{err}</div>}
          {!rows.length && !err && <div className="empty">Nothing here — the workflow is handling everything in flight.</div>}
          {rows.map((r) => {
            const id = idOf(r), need = cfg.wait.test(r.status);
            return (
              <div key={id} className={`ln ${sel === id ? "on" : ""}`} onClick={() => setSel(id)}>
                <span className={`pri ${r.urgent ? "u" : need ? "h" : ""}`} />
                <span className="id">{id}</span>
                <span className="nm">{r.patient_name || r.member_id}</span>
                <span className="sv">{r.service || `CPT ${r.cpt}`}</span>
                <Dots r={r} cfg={cfg} />
                <span className={`st ${need ? "h" : /APPROVED/.test(r.status) ? "o" : /DENIED|CANCELLED/.test(r.status) ? "x" : ""}`}>
                  {need ? "Waiting on you" : nice(r.status).toLowerCase().replace(/^\w/, (m) => m.toUpperCase())}
                </span>
              </div>
            );
          })}
        </div>
        {!sel && <div className="hint">Select an auth to open its agentic workflow{` · ${finN} completed`}.</div>}
      </section>
      )}

      {sel && view === "queue" && (
        <aside className="det">
          {!c ? <div className="empty">Loading…</div> : (
            <>
              <div className="dh">
                <div>
                  <h2>{c.patient_name || c.member_id}{c.urgent && <span className="chip urg">Urgent</span>}</h2>
                  <div className="m">{idOf(c)} · CPT {c.cpt} {c.service || ""}{c.policy_id ? ` · ${c.policy_id}` : ""} · {c.clinician || c.provider_npi || ""}</div>
                </div>
                <button className="b x" onClick={() => setSel(null)} title="Close (Esc)">✕</button>
              </div>
              <div className="db">
                <div className="kv">
                  <span className={`pill ${c.status}`}>{nice(c.status)}</span>
                  {c.mrn && <span className="chip">MRN {c.mrn}</span>}
                  {c.member_id && <span className="chip">Member {c.member_id}</span>}
                  {c.readiness != null && <span className="chip">Readiness {c.readiness}%</span>}
                  {c.payer_ref && <span className="chip">Payer ref {c.payer_ref}</span>}
                  {c.decision && <span className="chip">Decision {c.decision}</span>}
                </div>
                <div className="orch">Orchestrator <b>{hz?.orchestrator === "langgraph" ? "LangGraph" : "Cortex Workflow"}</b>
                  <span className="chip">Cortex Agents</span>
                  <span className="chip">{detail.steps.filter((s) => s.kind === "agent").length} agents · 1 human gate</span></div>
                <Graph steps={detail.steps} cfg={cfg} onDecide={decide} busy={busy} bundle={detail.case?.bundle} />
                <div className="assist">
                  <div className="lbl">Ask the case assistant</div>
                  <form onSubmit={ask}>
                    <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="e.g. Which criteria are still partial?" />
                    <button className="b p" disabled={!q}>Ask</button>
                  </form>
                  {ans && <div className="ans">{ans}</div>}
                </div>
              </div>
            </>
          )}
        </aside>
      )}
    </div>
  );
}
