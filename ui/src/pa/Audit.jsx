// Audit replay: walk a case step by step as it was recorded. Each step shows what it saw (input), what it decided
// (output), why, which versions were in force, and its place in the SHA-256 chain. Data: GET /api/cases/{id}/audit
// (timeline + verdict) and /audit/{seq} (one step exactly as recorded in AUDIT.EVENT_LEDGER).
import React, { useEffect, useMemo, useState } from "react";
import { agentName, api, clock, ms, Pill } from "./lib.jsx";

const VERDICT = {
  verified: ["Chain verified", "p-ok", "Every step's hash matches its record and links to the step before it."],
  broken: ["Chain broken", "p-bad", "At least one step was changed, removed or is missing from the ledger."],
  legacy: ["Not chained", "p-mute", "This case was recorded before the audit ledger was enabled."],
  empty: ["No ledger entries", "p-mute", "Nothing has been written to the audit ledger for this case yet."],
};
const short = (h) => (h ? `${h.slice(0, 10)}…` : "—");
const who = (e) => (e.agent_fqn ? agentName(e.agent_fqn) : e.actor);

function Json({ v }) {
  return <pre className="out au-json">{typeof v === "string" ? v : JSON.stringify(v, null, 2)}</pre>;
}

// Readable rendering of the payload shapes the hub records; anything else falls back to raw JSON.
function Payload({ p }) {
  if (!p) return <p className="mute">No input/output was recorded for this step.</p>;
  if (p.model_call !== undefined || p.facts) {
    const call = p.model_call;
    return <>
      <h4>Checks</h4>
      <table className="au-t"><tbody>{(p.checks || []).map((c) => (
        <tr key={c.id}><td>{c.pass ? "✓" : "✗"}</td><td className="mono">{c.id}</td><td>{c.detail}</td></tr>))}</tbody></table>
      {call ? <><h4>Model request</h4><Json v={call.request} /><h4>Model response</h4><Json v={call.response} /></>
        : <p className="mute">No model call (stopped before triage).</p>}
      <details><summary>Facts the checks used</summary><Json v={p.facts} /></details>
    </>;
  }
  if (p.prompt !== undefined) {
    return <>
      <h4>Prompt sent to the agent</h4><Json v={p.prompt} />
      <h4>Agent answer</h4>{p.json && Object.keys(p.json).length ? <Json v={p.json} /> : <Json v={p.text} />}
      {p.tool_uses?.length > 0 && <details><summary>{p.tool_uses.length} tool call(s) made by the agent</summary><Json v={p.tool_uses} /></details>}
    </>;
  }
  if (p.tool_input !== undefined || p.tool_result !== undefined) {
    return <><h4>Tool input</h4><Json v={p.tool_input ?? "(not reported by the agent runtime)"} /><h4>Tool result</h4><Json v={p.tool_result} /></>;
  }
  if (p.checks && p.gate) {
    return <>
      <h4>Release checks</h4>
      <table className="au-t"><tbody>{p.checks.map((c) => (
        <tr key={c.id}><td>{c.pass ? "✓" : "✗"}</td><td className="mono">{c.id}</td><td>{c.detail}</td></tr>))}</tbody></table>
      {p.critic?.criteria && <><h4>Criteria as judged at release</h4>
        <table className="au-t"><tbody>{p.critic.criteria.map((c) => (
          <tr key={c.id}><td>{c.met ? "✓" : "✗"}</td><td className="mono">{c.id}</td><td>{c.reason}</td><td className="mono">{c.citation}</td></tr>))}</tbody></table></>}
      <p className="mute xs">Human approvals present: {(p.approvals || []).join(", ") || "none"} · lane {p.lane}</p>
      <details><summary>Full gate output</summary><Json v={p.gate} /></details>
    </>;
  }
  if (p.snapshot) {
    const s = p.snapshot;
    return <>
      <p>Frozen at submission. Bundle SHA-256 <span className="mono">{s.bundle_sha256}</span></p>
      <h4>Answers as sent</h4>
      <table className="au-t"><tbody>{(s.answers || []).map((a) => (
        <tr key={a.linkId}><td className="mono">{a.linkId}</td><td>{a.text}</td><td>{JSON.stringify(a.answer?.map?.((x) => Object.values(x)[0]) ?? a.answer)}</td></tr>))}</tbody></table>
      <h4>Documents fingerprinted</h4>
      <table className="au-t"><tbody>{(s.documents || []).map((d) => (
        <tr key={d.id}><td className="mono">{d.id}</td><td>{d.path || d.url}</td><td className="mono">{d.md5 ? `md5 ${d.md5.slice(0, 12)}…` : d.error || "inline note"}</td><td>{d.size ? `${Math.round(d.size / 1024)} KB` : ""}</td></tr>))}</tbody></table>
      <details><summary>Full PAS bundle as submitted</summary><Json v={p.bundle} /></details>
    </>;
  }
  if (p.request) return <><h4>Request</h4><Json v={p.request} /></>;
  if (p.output) return <><h4>Output</h4><Json v={p.output} /></>;
  return <Json v={p} />;
}

export default function Audit({ caseId }) {
  const [t, setT] = useState(null);
  const [err, setErr] = useState(null);
  const [sel, setSel] = useState(null);
  const [step, setStep] = useState(null);
  useEffect(() => { setT(null); setSel(null); api(`/api/cases/${caseId}/audit`).then(setT).catch((e) => setErr(String(e))); }, [caseId]);
  useEffect(() => {
    if (sel == null) return setStep(null);
    setStep("loading");
    api(`/api/cases/${caseId}/audit/${sel}`).then(setStep).catch(() => setStep({ missing: true }));
  }, [caseId, sel]);
  const breaks = useMemo(() => new Map((t?.verification?.breaks || []).map((b) => [b.seq, b.problem])), [t]);
  if (err) return <p className="mute">Could not load the audit trail: {err}</p>;
  if (!t) return <p className="mute">Loading audit trail…</p>;
  const v = t.verification;
  const [vt, vc, vd] = VERDICT[v.status] || [v.status, "p-mute", ""];
  const ev = t.events.find((e) => e.seq === sel);
  return (
    <div className="au">
      <div className="au-head">
        <Pill c={vc}>{vt}</Pill>
        <span className="mute">{vd} {v.ledger_events} of {v.hub_events} step(s) in the ledger{v.head ? ` · head ${short(v.head)}` : ""}.</span>
        <a className="btn sm" href={`/api/cases/${caseId}/audit/export`} download>Export for audit (JSON)</a>
      </div>
      {v.breaks.length > 0 && <div className="au-breaks">{v.breaks.map((b, i) => <div key={i}>Step {b.seq}: {b.problem}</div>)}</div>}
      <div className="au-grid">
        <ol className="au-list">
          {t.events.map((e) => (
            <li key={e.seq} className={`${sel === e.seq ? "on" : ""} ${breaks.has(e.seq) ? "bad" : ""}`} onClick={() => setSel(e.seq)}>
              <span className="mono xs">{e.seq}</span>
              <span className="mono xs mute">{clock(e.ts)}</span>
              <span><b>{who(e)}</b> · {e.summary}</span>
              <span className="au-ic" title={e.in_ledger ? "in ledger" : "not in ledger"}>{e.in_ledger ? "⛓" : "·"}{e.has_payload ? " ▤" : ""}</span>
            </li>))}
        </ol>
        <div className="au-step">
          {!ev && <p className="mute">Pick a step to see what it saw, what it decided and why.</p>}
          {ev && <>
            <h3>{who(ev)} · {ev.node}</h3>
            <p className="mute xs">{new Date(ev.ts).toLocaleString()} · {ev.kind}{ev.duration_ms ? ` · ${ms(ev.duration_ms)}` : ""}{ev.tokens ? ` · ${ev.tokens} tokens` : ""}</p>
            <p><b>{ev.summary}</b></p>
            {ev.why && <p className="au-why"><span className="mute xs">Why</span><br />{ev.why}</p>}
            {ev.citations?.length > 0 && <p className="xs">Cited: {ev.citations.map((c) => <span key={c} className="chip">{c}</span>)}</p>}
            {ev.versions && <table className="au-t au-v"><tbody>{Object.entries(ev.versions).map(([k, val]) => (
              <tr key={k}><td className="mute">{k}</td><td className="mono">{Array.isArray(val) ? val.join(", ") || "none" : String(val)}</td></tr>))}</tbody></table>}
            <p className="mono xs mute">hash {short(ev.event_hash)} ← prev {short(ev.prev_hash)}{breaks.has(ev.seq) ? ` · ${breaks.get(ev.seq)}` : ""}</p>
            {step === "loading" && <p className="mute">Loading recorded input/output…</p>}
            {step?.missing && <p className="mute">This step is not in the audit ledger{ev.event_hash ? "" : " (recorded before the ledger was enabled)"}.</p>}
            {step && step !== "loading" && !step.missing && <>
              {step.payload_hash_ok === false && <div className="au-breaks">Recorded input/output does not match its hash.</div>}
              {step.payload_hash_ok && <p className="xs mute">Input/output matches its hash {short(step.payload_hash)}.</p>}
              <Payload p={step.payload} />
            </>}
          </>}
        </div>
      </div>
    </div>
  );
}
