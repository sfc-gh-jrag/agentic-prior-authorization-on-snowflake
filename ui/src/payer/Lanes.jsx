// Review-level workspaces: Auto (transcript), UM nurse (criteria + approve / request info / refer), physician
// (agent thread with live auth request state, validated proposals, draft determination, live gate preview, sign).
import React, { useEffect, useRef, useState } from "react";
import PdfView from "../PdfView.jsx";
import { api, clock, ms, Pill, post } from "../pa/lib.jsx";
import { Md, Timeline, Working } from "../pa/Lanes.jsx";
import { docSrc, LEVEL, OUTCOME } from "./lib.jsx";

const CRIT = { met: ["p-ok", "Met"], not_met: ["p-bad", "Not met"], unclear: ["p-warn", "Unclear"] };

export function Attempts({ c }) {
  const a = c.context?.attempts || [];
  if (!a.length) return null;
  return (
    <div className="card flat mt14"><h3>Escalation history · context carried forward</h3>
      <div className="tl">{a.map((x, i) => (<div key={i} className="ev esc"><b>{LEVEL[x.lane]?.n || x.lane}</b> {x.outcome}{x.reason ? ` — ${String(x.reason).slice(0, 220)}` : ""}</div>))}</div>
    </div>
  );
}

// What the provider submitted: questionnaire answers (with chart citations) and documents, each with the ref the agent cites.
export function Evidence({ c, focus, onFocus }) {
  const f = c.context?.facts || {};
  const [doc, setDoc] = useState(null);
  const ev = f.evidence || [];
  const docs = Object.fromEntries((f.documents || []).map((d) => [d.ref, d]));
  return (
    <div className="grid g2">
      <div className="card flat"><h3>Submitted evidence <Pill c="p-mute">{ev.length} items · submission {c.submission_seq}</Pill></h3>
        {f.response_to && <div className="note">Follow-up answering: {f.response_to}</div>}
        <table className="ev-t"><tbody>{ev.map((e) => (
          <tr key={e.ref} className={focus && focus.split(", ").includes(e.ref) ? "on" : ""} onClick={() => { onFocus && onFocus(e.ref); if (docs[e.ref]) setDoc(docs[e.ref]); }}>
            <td className="mono xs">{e.ref}</td>
            <td>{e.kind === "answer" ? <><b>{e.question}</b><div>{typeof e.answer === "string" ? e.answer : JSON.stringify(e.answer)}</div>
              {e.source && <div className="mute xs">chart source {e.source}{e.quote ? ` · “${String(e.quote).slice(0, 140)}”` : ""}</div>}</>
              : <><b>{e.title}</b><div className="mute xs">{e.doc_type} · {e.date || "undated"}</div></>}</td>
            <td>{e.kind === "document" ? <button className="btn sm" onClick={(x) => { x.stopPropagation(); setDoc(docs[e.ref]); }}>View</button>
              : <Pill c={e.source ? "p-ok" : "p-warn"}>{e.origin || "answer"}</Pill>}</td></tr>))}
          {!ev.length && <tr><td className="mute">Nothing submitted.</td></tr>}</tbody></table>
      </div>
      <div className="card flat"><h3>{doc ? doc.title : "Document"}</h3>
        {doc ? (doc.store_error ? <p className="err">Not stored: {doc.store_error}</p>
          : (doc.url || "").endsWith(".txt") ? <TextDoc src={docSrc(c.auth_id, doc.url)} /> : <PdfView src={docSrc(c.auth_id, doc.url)} />)
          : <p className="mute">Pick a document to open the exact file the provider sent (stored in @AUTH_DOCS on receipt).</p>}
      </div>
    </div>
  );
}

function TextDoc({ src }) {
  const [t, setT] = useState("…");
  useEffect(() => { fetch(src).then((r) => r.text()).then(setT).catch((e) => setT(String(e))); }, [src]);
  return <pre className="out">{t}</pre>;
}

export function Criteria({ c, onCite }) {
  const crit = c.context?.criteria || [];
  const s = c.context?.score || {};
  const pol = c.context?.facts?.policy || {};
  return (
    <div className="card flat"><h3>Medical policy {pol.policy_id} v{pol.version} <Pill c={s.all_met ? "p-ok" : "p-warn"}>{s.met ?? 0}/{s.total ?? 0} met</Pill></h3>
      <p className="note">Agent grades · hub validates citations · AI.UM_CRITERIA_SCORE decides (confidence ≥ {s.min_confidence ?? 0.7})</p>
      {crit.map((x) => { const [pc, pt] = CRIT[x.status] || ["p-mute", x.status]; const counted = x.status === "met" && x.citation && x.confidence >= (s.min_confidence ?? 0.7);
        return (<div key={x.id} className="chk"><span className={`ic ${counted ? "ok" : x.status === "not_met" ? "bad" : "warn"}`}>{counted ? "✓" : x.status === "not_met" ? "✕" : "?"}</span>
          <div><b>{x.id}</b> {x.text}<div className="mute xs">{x.why}</div>
            {x.quote && <div className="xs">“{x.quote}”</div>}
            <div className="xs">{x.citation ? x.citation.split(", ").map((r) => <span key={r} className="cite" onClick={() => onCite && onCite(x.citation)}>{r}</span>) : <span className="mute">no supporting evidence cited</span>}
              <span className="mute"> · confidence {Number(x.confidence || 0).toFixed(2)}</span></div></div>
          <Pill c={pc}>{pt}</Pill></div>); })}
      {!crit.length && <p className="mute">Criteria not graded yet.</p>}
    </div>
  );
}

export function Edits({ c }) {
  const e = c.context?.facts?.edits || [];
  return (
    <div className="card flat"><h3>Eligibility &amp; administrative edits <Pill c="p-mute">SQL · plan data</Pill></h3>
      {e.map((x) => (<div key={x.id} className="chk"><span className={`ic ${x.pass ? "ok" : x.hard ? "bad" : "warn"}`}>{x.pass ? "✓" : "✕"}</span>
        <div><span className="mono xs">{x.id}</span> {x.detail}</div><Pill c={x.pass ? "p-ok" : x.hard ? "p-bad" : "p-warn"}>{x.pass ? "PASS" : x.hard ? "FAIL" : "LIMIT"}</Pill></div>))}
      {!e.length && <p className="mute">Not run yet.</p>}
    </div>
  );
}

export function LaneAuto({ c, events, biz }) {
  const ev = events.filter((e) => ["auto", "determine", "notice"].includes(e.stage));
  return (
    <>
      <div className="banner a-b">⚙ Auto (L0) · no reviewer: approves only on met (or gold-card-exempt) criteria with clean edits, or pends for missing administrative data. Never denies.</div>
      {ev.length ? <Timeline events={ev} biz={biz} /> : <p className="mute">Waiting for triage to finish…</p>}
      <div className="grid g2 mt14"><Criteria c={c} /><Edits c={c} /></div>
      <Attempts c={c} />
    </>
  );
}

// ---------------- UM nurse ----------------
export function LaneNurse({ c, detail, events, biz, onChange }) {
  const task = (detail.tasks || []).find((t) => t.kind === "nurse_review" && t.state === "open");
  const active = c.status === "NURSE_REVIEW" && !!task;
  const unmet = (c.context?.criteria || []).filter((x) => !(x.status === "met" && x.citation));
  const [mode, setMode] = useState(null);
  const [note, setNote] = useState("");
  const [items, setItems] = useState("");
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [cite, setCite] = useState(null);
  useEffect(() => { setItems(unmet.map((x) => `Documentation supporting ${x.id}: ${x.text}`).join("\n")); }, [c.auth_id, unmet.length]); // eslint-disable-line
  const act = (action) => {
    setBusy(action); setErr("");
    const requested = action === "request_info" ? items.split("\n").map((t) => t.trim()).filter(Boolean).map((text) => ({ text })) : undefined;
    post(`/api/cases/${c.auth_id}/nurse`, { action, comment: note || undefined, requested }).then(() => { setMode(null); setNote(""); onChange(); })
      .catch((e) => setErr(String(e))).finally(() => setBusy(""));
  };
  const takeover = () => { setBusy("takeover"); post(`/api/cases/${c.auth_id}/takeover`, { reason: note || "physician took over from nurse review" })
    .then(onChange).catch((e) => setErr(String(e))).finally(() => setBusy("")); };
  const ev = events.filter((e) => e.stage === "nurse" || (e.stage === "determine") || (e.stage === "notice"));
  return (
    <>
      <div className="banner s-b">🩺 UM nurse (L1) · human in the loop (LangGraph interrupt / resume). A nurse can approve, request information or refer — never deny.
        <span className="sp" />{task && <Pill c="p-warn">waiting {clock(task.created_at)}</Pill>}</div>
      {task?.detail?.blocked && <div className="banner bad-b">Determination gate blocked the last decision: {task.detail.blocked.map((x) => x.detail).join("; ")}</div>}
      <div className="card flat"><h3>Case brief</h3><p>{task?.detail?.brief || c.route_reason}</p>
        <div className="row gap">
          {active ? <>
            <button className="btn pri" disabled={!!busy || unmet.some((x) => x.status === "not_met")} title={unmet.some((x) => x.status === "not_met") ? "A criterion is contradicted: refer to a physician" : ""}
              onClick={() => setMode("approve")}>Approve</button>
            <button className="btn" disabled={!!busy} onClick={() => setMode("request_info")}>Request information</button>
            <button className="btn" disabled={!!busy} onClick={() => setMode("refer")}>Refer to physician</button>
            <button className="btn ghost" disabled={!!busy} onClick={() => act("regrade")}>{busy === "regrade" ? "Re-running…" : "Re-run criteria"}</button>
            <span className="sp" /><button className="btn ghost sm" disabled={!!busy} onClick={takeover}>Physician take over</button>
          </> : <span className="mute">{c.status === "NURSE_REVIEW" ? "Preparing the review…" : `Not waiting for a nurse (${c.status}).`}</span>}
        </div>
        {mode && <div className="nform mt10">
          {mode === "request_info" && <><label className="mute xs">What the plan needs (one item per line, sent to the provider as a CommunicationRequest)</label>
            <textarea rows={4} value={items} onChange={(e) => setItems(e.target.value)} /></>}
          <label className="mute xs">{mode === "refer" ? "Reason for the physician (required)" : "Note (optional; becomes the rationale on the notice)"}</label>
          <textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} />
          <div className="row gap"><button className="btn pri" disabled={!!busy || (mode === "refer" && !note.trim()) || (mode === "request_info" && !items.trim())}
            onClick={() => act(mode)}>{busy ? "Sending…" : { approve: "Approve & send to gate", request_info: "Send request", refer: "Refer" }[mode]}</button>
            <button className="btn ghost" onClick={() => setMode(null)}>Cancel</button></div>
        </div>}
        {err && <div className="err mt8">{err}</div>}
      </div>
      <div className="grid g2 mt14"><Criteria c={c} onCite={setCite} /><Edits c={c} /></div>
      <div className="mt14"><Evidence c={c} focus={cite} onFocus={setCite} /></div>
      <h4 className="lbl2 mt14">Nurse lane events</h4>
      {ev.length ? <Timeline events={ev} biz={biz} /> : <p className="mute">No nurse activity yet.</p>}
      <Attempts c={c} />
    </>
  );
}

// ---------------- physician ----------------
const PHASES = [[0, "Refreshing the live auth request state"], [3, "Review assistant is reading the policy and submission"],
  [15, "Still working (policy searches can take 20-40 s)"], [35, "Validating proposed determinations against the gate"]];
const SEED_PHASES = [[0, "Handing over everything earlier review levels did"], [5, "Review assistant is summarizing the auth request"],
  [20, "Still summarizing (the first reply takes about 30 s)"]];
const blank = { outcome: "approved", units: "", period_end: "", reason_code: "", criteria: [], rationale: "", requested: "" };

function Proposal({ p, onUse, disabled }) {
  const [t, c] = OUTCOME[p.outcome] || [p.outcome, "p-mute"];
  const fails = (p.gate?.checks || []).filter((x) => !x.pass && x.blocking !== false);
  return (
    <div className="prop">
      <div><Pill c={c}>{t}</Pill>{p.units != null && <> · {p.units} unit(s)</>}{p.period && <> · through {p.period.end}</>}
        {p.criteria?.length > 0 && <> · {p.criteria.map((x) => <span key={x} className="cite">{x}</span>)}</>}
        <div className="xs">{p.rationale}</div>
        {(p.requested || []).map((q, i) => <div key={i} className="mute xs">• {q.text}</div>)}
        <div className={`xs ${fails.length ? "err" : "mute"}`}>{fails.length ? `Gate would block: ${fails.map((x) => x.detail).join("; ")}` : "Gate would pass once signed"}</div></div>
      <button className="btn pri sm" disabled={disabled} onClick={onUse}>Use as draft</button>
    </div>
  );
}

export function LanePhysician({ c, detail, events, tech, onChange }) {
  const active = c.status === "MD_REVIEW";
  const chat = events.filter((e) => e.stage === "md" && e.node === "chat");
  const [msg, setMsg] = useState("");
  const [pending, setPending] = useState(null);
  const [d, setD] = useState(blank);
  const [gate, setGate] = useState(null);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const end = useRef(null);
  const f = c.context?.facts || {};
  const crit = f.policy?.criteria || [];
  const seedT0 = (events.find((e) => e.stage === "md" && e.node === "takeover") || {}).ts;
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [chat.length, !!pending]);
  useEffect(() => {
    const x = c.context?.draft;
    if (x?.outcome) setD({ ...blank, ...x, units: x.units ?? "", period_end: x.period?.end || "", reason_code: x.reason_code || "",
      requested: (x.requested || []).map((q) => q.text).join("\n") });
  }, [c.auth_id, JSON.stringify(c.context?.draft || {})]); // eslint-disable-line
  const body = () => ({ outcome: d.outcome, units: d.units === "" ? null : +d.units, period_end: d.period_end || null,
    reason_code: d.reason_code || null, criteria: d.criteria, rationale: d.rationale,
    requested: String(d.requested || "").split("\n").map((t) => t.trim()).filter(Boolean).map((text) => ({ text })) });
  useEffect(() => {
    if (!active) return undefined;
    const t = setTimeout(() => post(`/api/cases/${c.auth_id}/gate-preview`, { lane: "md", draft: body() }).then(setGate).catch(() => {}), 400);
    return () => clearTimeout(t);
  }, [JSON.stringify(d), active]); // eslint-disable-line
  const send = () => {
    const text = msg.trim(); if (!text) return;
    setPending({ text, t0: Date.now() }); setMsg(""); setErr("");
    post(`/api/cases/${c.auth_id}/md/chat`, { message: text }).then(onChange).catch((e) => setErr(String(e))).finally(() => setPending(null));
  };
  const use = (p) => setD({ ...blank, ...p, units: p.units ?? "", period_end: p.period?.end || "", reason_code: p.reason_code || "",
    requested: (p.requested || []).map((q) => q.text).join("\n") });
  const run = (k, path, b) => { setBusy(k); setErr(""); post(`/api/cases/${c.auth_id}/${path}`, b).then((r) => { onChange(); if (r?.sent === false) setErr("Gate blocked: " + r.checks.filter((x) => !x.pass).map((x) => x.detail).join("; ")); })
    .catch((e) => setErr(String(e))).finally(() => setBusy("")); };
  const sign = () => { setBusy("sign"); setErr("");
    post(`/api/cases/${c.auth_id}/md/draft`, { draft: body() }).then(() => post(`/api/cases/${c.auth_id}/md/sign`, { comment: "Signed in the physician workspace" }))
      .then((r) => { if (r && r.sent === false) setErr("Gate blocked: " + r.checks.filter((x) => !x.pass).map((x) => x.detail).join("; ")); onChange(); })
      .catch((e) => setErr(String(e))).finally(() => setBusy("")); };
  const adverse = ["denied", "modified"].includes(d.outcome);
  const g = gate?.checks || [];
  return (
    <>
      <div className="banner i-b">👩‍⚕️ Physician (L2) · human-led. The review assistant has read-only tools and proposes; you decide and sign. Only this level can deny or approve with changes.
        <span className="sp" />{tech && <Pill c="p-mute">PA_UM_REVIEWER_AGENT · thread {String(c.thread_id || "").slice(0, 8)}</Pill>}</div>
      <div className="grid g2">
        <div className="card flat"><h3>Review assistant</h3>
          <div className="chat">{chat.map((e) => (
            <React.Fragment key={e.event_id}>
              {e.actor === "system" ? <div className="handoff-note">Referred to physician review · the assistant was given everything earlier levels did</div>
                : <div className="msg-u"><span className="who">{e.actor}</span>{e.summary}</div>}
              <div className="msg-a"><span className="who">Review assistant{e.tool ? ` · ${e.tool}` : ""}{tech && e.duration_ms ? ` · ${ms(e.duration_ms)}` : ""}</span>
                <Md text={e.why || "…"} />
                {(e.context?.proposals || []).map((p, j) => <Proposal key={j} p={p} disabled={!active} onUse={() => use(p)} />)}</div>
            </React.Fragment>))}
            {pending && <><div className="msg-u"><span className="who">You</span>{pending.text}</div><Working t0={pending.t0} who="Review assistant" phases={PHASES} /></>}
            {!chat.length && !pending && (seedT0 ? <Working t0={new Date(seedT0).getTime()} who="Review assistant" phases={SEED_PHASES} /> : <p className="mute">The thread opens with the auth request summary.</p>)}
            <div ref={end} /></div>
          <div className="row gap mt8"><input className="f1" value={msg} disabled={!active || !!pending} placeholder="Ask about the policy, the evidence, or a determination…"
            onChange={(e) => setMsg(e.target.value)} onKeyDown={(e) => e.key === "Enter" && send()} />
            <button className="btn pri" disabled={!active || !!pending || !msg.trim()} onClick={send}>Send</button></div>
        </div>
        <div className="card flat"><h3>Draft determination</h3>
          <div className="dform">
            <label>Outcome<select value={d.outcome} disabled={!active} onChange={(e) => setD({ ...d, outcome: e.target.value })}>
              {Object.entries(OUTCOME).map(([k, [t]]) => <option key={k} value={k}>{t}</option>)}</select></label>
            {["approved", "modified"].includes(d.outcome) && <div className="row gap">
              <label>Units <span className="mute xs">(requested {f.units}{f.max_units ? `, policy ${f.max_units}` : ""})</span>
                <input type="number" value={d.units} disabled={!active} onChange={(e) => setD({ ...d, units: e.target.value })} placeholder={String(f.units ?? "")} /></label>
              <label>Through <span className="mute xs">(requested {f.end})</span><input type="date" value={d.period_end} disabled={!active} onChange={(e) => setD({ ...d, period_end: e.target.value })} /></label></div>}
            {adverse && <label>Reason code<select value={d.reason_code} disabled={!active} onChange={(e) => setD({ ...d, reason_code: e.target.value })}>
              <option value="">—</option>{["medical_necessity", "insufficient_info", "quantity_limit", "not_eligible", "not_covered", "duplicate"].map((k) => <option key={k}>{k}</option>)}</select></label>}
            {adverse && <div><span className="mute xs">Policy criteria this rests on</span><div className="row gap">{crit.map((x) => (
              <label key={x.id} className="row gap xs"><input type="checkbox" disabled={!active} checked={d.criteria.includes(x.id)}
                onChange={(e) => setD({ ...d, criteria: e.target.checked ? [...d.criteria, x.id] : d.criteria.filter((y) => y !== x.id) })} />{x.id}</label>))}</div></div>}
            {d.outcome === "pended" && <label>Information needed (one per line)<textarea rows={3} value={d.requested} disabled={!active} onChange={(e) => setD({ ...d, requested: e.target.value })} /></label>}
            <label>Rationale (the provider reads this)<textarea rows={3} value={d.rationale} disabled={!active} onChange={(e) => setD({ ...d, rationale: e.target.value })} /></label>
          </div>
          <h4 className="lbl2 mt10">Determination gate · live preview</h4>
          {g.map((x) => (<div key={x.id} className="chk"><span className={`ic ${x.pass ? "ok" : x.blocking === false ? "warn" : "bad"}`}>{x.pass ? "✓" : "!"}</span>
            <div><span className="mono xs">{x.id}</span> {x.detail}</div><Pill c={x.pending ? "p-mute" : x.pass ? "p-ok" : "p-bad"}>{x.pending ? "ON SIGN" : x.pass ? "PASS" : "HOLD"}</Pill></div>))}
          {!g.length && <p className="mute">{active ? "Checking…" : "Not in physician review."}</p>}
          <div className="row gap mt10">
            <button className="btn" disabled={!active || !!busy} onClick={() => run("draft", "md/draft", { draft: body() })}>{busy === "draft" ? "Saving…" : "Save draft"}</button>
            <button className="btn pri" disabled={!active || !!busy || !gate?.ok} onClick={sign}>{busy === "sign" ? "Signing…" : "Sign & send"}</button>
            {adverse && <button className="btn ghost" disabled={!active || !!busy} onClick={() => run("p2p", "md/p2p", { note: "Peer-to-peer offered before final determination" })}>Offer peer-to-peer</button>}
          </div>
          {err && <div className="err mt8">{err}</div>}
        </div>
      </div>
      <div className="grid g2 mt14"><Criteria c={c} /><Edits c={c} /></div>
      <div className="mt14"><Evidence c={c} /></div>
      <Attempts c={c} />
    </>
  );
}
