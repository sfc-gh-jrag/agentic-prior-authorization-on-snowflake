// Packet review: what a coordinator (or clinician) needs to decide. One row per payer criterion with the
// question, the answer, where it came from and the exact quote; payer checks with their data; and a short list of
// things worth a second look (computed deterministically by pa-hub-api, not by the LLM).
import React, { useEffect, useMemo, useState } from "react";
import { api, Pill, post } from "./lib.jsx";
import PdfView from "../PdfView.jsx";

// Where an answer came from: DTR information-origin for EHR answers, agent/staff for answers added in the hub.
const ORIGIN = { auto: "pre-filled by EHR (DTR/CQL)", override: "pre-filled, edited by clinician in EHR",
  manual: "entered by clinician in EHR", agent: "AI evidence agent", staff: "entered in the hub" };

const LVL = { bad: ["p-bad", "!"], warn: ["p-warn", "!"], info: ["p-mute", "i"] };
const CRIT = { met: ["p-ok", "Met"], attention: ["p-warn", "Met · check"], not_met: ["p-bad", "Not met"], unknown: ["p-mute", "Not graded"] };
const fmtDate = (d) => (d && d !== "None" ? new Date(`${d}T00:00:00`).toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" }) : "");

function SourceChip({ s, onOpen }) {
  if (!s) return <Pill c="p-bad">no source</Pill>;
  if (s.kind === "unresolved") return <Pill c="p-bad" title="Not in this patient's chart or on the order">{s.id} · unresolved</Pill>;
  return (
    <button className="srcchip" onClick={() => onOpen(s.id)} title="Open the source">
      <span className="k">{s.kind === "note" ? "Note" : "Doc"}</span>
      <b>{s.title}</b><span className="mute">{fmtDate(s.date)}{s.author ? ` · ${s.author}` : ""}</span>
    </button>
  );
}

function ItemRow({ r, picked, onPick, onOpen, pickable }) {
  const worst = r.flags.find((f) => f.level === "bad") || r.flags.find((f) => f.level === "warn");
  return (
    <div className={`rv-item ${worst ? `lv-${worst.level}` : ""}`} id={`rv-${r.item_id}`}>
      <div className="rv-q">
        {pickable && <input type="checkbox" checked={picked} onChange={onPick} title="Ask the agents to re-check this item" />}
        <span className="qid">{r.item_id}</span>
        <span>{r.question}{r.required ? "" : <span className="mute"> (optional)</span>}</span>
      </div>
      <div className="rv-a">
        {r.answered ? <b>{r.answer}</b> : <Pill c={r.required ? "p-bad" : "p-warn"}>not answered</Pill>}
        {r.answered_by && <span className="mute xs"> · {ORIGIN[r.origin] || (/AGENT|coco/i.test(r.answered_by) ? "AI evidence agent" : r.answered_by)}
          {r.confidence != null ? ` · confidence ${Number(r.confidence).toFixed(2)}` : ""}</span>}
      </div>
      {r.answered && (
        <div className="rv-src">
          <SourceChip s={r.source} onOpen={onOpen} />
          {r.quote && <span className={`rv-quote ${r.quote_found === false ? "nf" : ""}`}>
            “{r.quote}”{r.quote_found === true && <span className="ok xs"> ✓ found in note</span>}
            {r.quote_found === false && <span className="warn xs"> not found verbatim</span>}</span>}
        </div>)}
      {r.flags.filter((f) => f.level !== "info" || /AI evidence/.test(f.text)).map((f, i) => (
        <div key={i} className={`rv-flag ${f.level}`}>{LVL[f.level][1]} {f.text}</div>))}
    </div>
  );
}

export function SourceDrawer({ caseId, docId, onClose }) {
  const [d, setD] = useState(null);
  const [err, setErr] = useState("");
  useEffect(() => { setD(null); setErr("");
    api(`/api/cases/${caseId}/sources/${encodeURIComponent(docId)}`).then(setD).catch((e) => setErr(String(e))); }, [caseId, docId]);
  const parts = useMemo(() => {
    if (!d?.text) return null;
    const frags = (d.quotes || []).flatMap((q) => q.split(/\.\.\.|…/)).map((q) => q.trim()).filter((q) => q.length > 3);
    if (!frags.length) return [d.text];
    const re = new RegExp(`(${frags.map((f) => f.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi");
    return d.text.split(re);
  }, [d]);
  return (
    <div className="drawer-bg" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="row"><h3>{d ? d.title : docId}</h3><span className="sp" /><button className="btn sm ghost" onClick={onClose}>Close</button></div>
        {err && <div className="err">{err}</div>}
        {!d && !err && <p className="mute">Loading…</p>}
        {d && <>
          <div className="mute">{d.kind === "note" ? `Clinical note ${d.id}` : d.doc_type} · {fmtDate(d.date)}{d.author ? ` · ${d.author}` : ""}{d.origin ? ` · ${d.origin}` : ""}</div>
          {parts && <p className="drawer-text">{parts.map((p, i) => (i % 2 ? <mark key={i}>{p}</mark> : <React.Fragment key={i}>{p}</React.Fragment>))}</p>}
          {d.kind === "attachment" && (d.url
            ? <><PdfView src={d.url} />
                <p className="mute xs"><a href={d.url} download>Download</a></p></>
            : <p className="mute mt10">The document file could not be linked from here.</p>)}
          {d.quotes?.length > 0 && <><h3 className="mt14">Cited in this packet</h3>{d.quotes.map((q, i) => <div key={i} className="rv-quote">“{q}”</div>)}</>}
        </>}
      </aside>
    </div>
  );
}

// Evidence already in the patient's chart but not on this order: answer the payer's request for information, a
// missing attachment or a criterion the critic found unsupported by attaching the right file. Ranking is the hub's
// keyword match; the coordinator decides.
function ChartDocs({ caseId, onAttached, onOpen, disabled }) {
  const [d, setD] = useState(null);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const load = () => api(`/api/cases/${caseId}/chart-docs`).then(setD).catch((e) => setErr(String(e)));
  useEffect(() => { load(); }, [caseId]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!d) return err ? <div className="err mt8">Chart documents: {err}</div> : null;
  const attach = (doc, ask) => { setBusy(doc.path); setErr("");
    post(`/api/cases/${caseId}/attach`, { path: doc.path, ask })
      .then((r) => { setD(r); onAttached && onAttached(); })
      .catch((e) => { const m = String(e).match(/"detail":"([^"]+)"/); setErr(m ? m[1] : String(e)); })
      .finally(() => setBusy("")); };
  const asks = d.asks.filter((a) => !a.answered);
  const Doc = ({ doc, ask }) => (
    <div className="rv-pay">
      <b>{doc.title}</b><span className="mute">{doc.date ? fmtDate(doc.date) : ""}{doc.why ? ` · ${doc.why}` : ""}</span>
      <span className="sp" />
      <button className="lnk" onClick={() => onOpen(doc.path)}>Preview</button>
      <button className="btn sm ok" disabled={disabled || !!busy} onClick={() => attach(doc, ask)}>
        {busy === doc.path ? "Attaching…" : "Attach"}</button>
    </div>);
  return (
    <div className="rv-crit">
      <div className="rv-ch"><b>Add from the chart</b>
        <span className="mute xs"> · files in the patient's chart that are not on this order yet</span></div>
      {asks.map((a) => {
        const best = d.documents.find((x) => x.suggested_for === a.key);
        return (
          <div key={a.key} className="mt8">
            <div className="mute xs">{a.source === "payer" ? "Payer asked for" : a.source === "critic" ? "Not supported by the chart yet" : "Missing attachment"}: <b>{a.text}</b></div>
            {best ? <Doc doc={best} ask={a.key} />
              : <div className="mute xs">No matching file in the chart. Pick one below, or take it over (Interactive).</div>}
          </div>);
      })}
      {d.asks.filter((a) => a.answered).map((a) => (
        <div key={a.key} className="mute xs mt8">Answered by an attached chart file: {a.text}</div>))}
      {d.documents.filter((x) => !asks.some((a) => a.key === x.suggested_for)).length > 0 && (
        <details className="mt8" open={!asks.length}>
          <summary className="mute xs">Other files in the chart</summary>
          {d.documents.filter((x) => !asks.some((a) => a.key === x.suggested_for)).map((x) => <Doc key={x.path} doc={x} />)}
        </details>)}
      {!d.documents.length && <div className="mute xs">No unattached files in this patient's chart. Clinical notes are cited directly, not attached.</div>}
      {err && <div className="err mt8">Could not attach: {err}</div>}
    </div>);
}

// mode: "review" (coordinator gate) | "cosign" (clinician) | "view" (read-only)
export function PacketReview({ c, mode = "view", onChange, live }) {
  const [rv, setRv] = useState(null);
  const [err, setErr] = useState("");        // loading the review failed
  const [actErr, setActErr] = useState("");  // an approve/refine/cosign click was rejected
  const [open, setOpen] = useState(null);
  const [picked, setPicked] = useState(new Set());
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [showPolicy, setShowPolicy] = useState(false);
  const load = () => api(`/api/cases/${c.case_id}/review`).then((r) => { setRv(r); setErr(""); }).catch((e) => setErr(String(e)));
  useEffect(() => { load(); }, [c.case_id, c.status, c.updated_at, live]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!rv?.gate?.grading) return undefined;
    const t = setTimeout(load, 4000);
    return () => clearTimeout(t);
  }, [rv]); // eslint-disable-line react-hooks/exhaustive-deps

  if (err) return <div className="card flat mt14"><div className="err">Could not load the packet review: {err}</div></div>;
  if (!rv) return <div className="card flat mt14"><p className="mute">Loading packet review…</p></div>;

  const pick = (id) => { const s = new Set(picked); s.has(id) ? s.delete(id) : s.add(id); setPicked(s); };
  const issues = rv.flags.filter((f) => f.level !== "info");
  const infos = rv.flags.filter((f) => f.level === "info");
  const nCrit = rv.criteria.length;
  const nMet = rv.criteria.filter((x) => x.status === "met" || x.status === "attention").length;
  const nPay = rv.payer_checks.length;
  const nPass = rv.payer_checks.filter((x) => x.result === "PASS").length;
  const jump = (id) => document.getElementById(`rv-${id}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
  const pickable = mode === "review" || mode === "cosign";

  const send = (path, action, extra = {}) => { setBusy(action); setActErr("");
    post(`/api/cases/${c.case_id}/${path}`, { action, comment: note || undefined, ...extra })
      .then(() => { setPicked(new Set()); setNote(""); setConfirm(false); onChange && onChange(); })
      .catch((e) => { const m = String(e).match(/"detail":"([^"]+)"/); setActErr(m ? m[1] : String(e)); load(); onChange && onChange(); })
      .finally(() => setBusy("")); };
  const approve = () => (issues.length && !confirm ? setConfirm(true) : send("review", "approve"));
  // The release gate's own blocking gaps (unanswered / uncited items, missing attachments, payer hard fails). Approving
  // or co-signing can't clear them, so those buttons wait until a refine or an Interactive edit resolves them.
  const blockers = rv.gate.blocking ? (rv.gate.blockers || []) : [];
  const grading = rv.gate.grading === true;
  const held = rv.gate.blocking === true && !grading;
  const heldWhy = "Release gate is blocking: " + (blockers.map((b) => `${b.label} ${b.items.join(", ")}`).join("; ") || "structural gap");
  const Blocked = () => held && (
    <div className="rv-flag bad">! <b>Release blocked.</b> Approval and co-sign can't override these; the release gate will send the case back until they are fixed.
      {blockers.map((b) => (
        <div key={b.kind}>• {b.label}: {b.items.map((id) => (
          <span key={id}> <span className="qid">{id}</span>
            {b.kind !== "payer_check" && <button className="lnk" onClick={() => jump(id)}>show</button>}
            {b.kind !== "payer_check" && pickable && !picked.has(id) && <button className="lnk" onClick={() => pick(id)}>add to refine</button>}</span>))}</div>))}
      <div className="mute xs">Fix: tick the item(s) and Refine with a note, or Take it over (Interactive) and answer them yourself.</div>
    </div>);
  const refine = () => send("review", "refine", { items: [...picked], comment: note || `Re-check ${[...picked].join(", ")}` });
  const pickedText = [...picked].join(", ");

  return (
    <div className="card flat mt14 rv">
      <div className="rv-head">
        <div>
          <h3 className="pur">{mode === "cosign" ? "Clinician co-sign · confirm each claim against the chart" : mode === "review" ? "Your review · is this packet ready to send?" : "Packet contents"}</h3>
          <div className="mute">{rv.service} (CPT {rv.cpt}) · {rv.patient} · dx {rv.dx.join(", ")} · ordered by {rv.clinician}
            · payer policy <button className="lnk" onClick={() => setShowPolicy(!showPolicy)}>{rv.policy.id} v{rv.policy.version}</button></div>
        </div>
      </div>
      {showPolicy && <div className="rv-policy"><b>{rv.policy.title}</b><p>{rv.policy.text}</p></div>}

      <div className="rv-sum">
        <div><b>{nMet}/{nCrit}</b><span>policy criteria met</span></div>
        <div><b>{nPass}/{nPay}</b><span>payer data checks pass</span></div>
        <div className={issues.length ? "warn" : "ok"}><b>{issues.length}</b><span>{issues.length === 1 ? "item needs a look" : "items need a look"}</span></div>
        <div className={rv.gate.blocking ? "warn" : ""}><b>{rv.gate.blocking ? "Held" : rv.gate.readiness != null ? Number(rv.gate.readiness).toFixed(2) : "—"}</b>
          <span>{rv.gate.blocking ? `release gate: ${(rv.gate.blocking_why || []).join("; ") || "blocking gap"}` : "gate readiness (release ≥ 0.85)"}</span></div>
      </div>

      {(issues.length > 0 || infos.length > 0) && (
        <div className="rv-attn">
          <h4>{issues.length ? "Check before you approve" : "Worth knowing"}</h4>
          {issues.map((f, i) => (
            <div key={i} className={`rv-flag ${f.level}`}>{LVL[f.level][1]} {f.text}
              {f.item_id && <button className="lnk" onClick={() => jump(f.item_id)}>show</button>}
              {f.item_id && pickable && !picked.has(f.item_id) && <button className="lnk" onClick={() => pick(f.item_id)}>add to refine</button>}</div>))}
          {infos.map((f, i) => (
            <div key={`i${i}`} className="rv-flag info">i {f.text}{f.source && <button className="lnk" onClick={() => setOpen(f.source)}>open note</button>}</div>))}
        </div>)}

      {(rv.payer_rounds || []).filter((p) => p.status === "info_requested").slice(-1).map((p) => (
        <div key={p.seq} className="rv-payer">
          <b>The payer asked for more information on submission #{p.seq}</b>
          {(p.requests || []).map((q, i) => <div key={i}>• {q.linkId && <span className="qid">{q.linkId}</span>} {q.text || q.doc_type}</div>)}
          {p.disposition && <div className="mute">Note: {p.disposition}</div>}
          <div className="mute xs">The agents re-gathered the items above. Approving sends a follow-up submission linked to the payer's claim.</div>
        </div>))}

      {rv.criteria.map((cr) => (
        <div key={cr.id} className="rv-crit">
          <div className="rv-ch"><span className="qid">{cr.id}</span><b>{cr.text}</b><span className="sp" /><Pill c={CRIT[cr.status][0]}>{CRIT[cr.status][1]}</Pill></div>
          {cr.critic?.reason && <div className="rv-why"><span className="mute">Critic:</span> {cr.critic.reason}</div>}
          {cr.items.map((r) => <ItemRow key={r.item_id} r={r} picked={picked.has(r.item_id)} onPick={() => pick(r.item_id)} onOpen={setOpen} pickable={pickable} />)}
          {!cr.items.length && <div className="mute xs">No questionnaire item maps to this criterion.</div>}
        </div>))}

      {rv.supporting.length > 0 && (
        <div className="rv-crit"><div className="rv-ch"><b>Supporting items &amp; attachments</b></div>
          {rv.supporting.map((r) => <ItemRow key={r.item_id} r={r} picked={picked.has(r.item_id)} onPick={() => pick(r.item_id)} onOpen={setOpen} pickable={pickable} />)}
        </div>)}

      <div className="rv-crit"><div className="rv-ch"><b>Payer data checks</b><span className="mute xs"> · from the payer's shared eligibility, network, benefit and claims data</span></div>
        {rv.payer_checks.map((k) => (
          <div key={k.id} className={`rv-pay ${k.result === "PASS" ? "" : "lv-bad"}`}>
            <Pill c={k.result === "PASS" ? "p-ok" : k.result === "FAIL" ? "p-bad" : "p-warn"}>{k.result === "PASS" ? "Pass" : k.result}</Pill>
            <b>{k.name}</b><span className="mute">{k.evidence}</span></div>))}
        {!rv.payer_checks.length && <div className="mute xs">No payer checks available for this order.</div>}
      </div>

      {rv.reviewer_notes?.length > 0 && <div className="rv-crit"><div className="rv-ch"><b>Earlier review notes</b></div>
        {rv.reviewer_notes.map((n, i) => <div key={i} className="mute">{i + 1}. {n}</div>)}</div>}

      {mode === "review" && <ChartDocs caseId={c.case_id} onOpen={setOpen} disabled={!!busy} onAttached={load} />}

      {mode === "review" && (
        <div className="rv-act">
          {grading && <div className="rv-flag info">i Re-grading the packet with the new attachment… the release gate updates in a moment.</div>}
          <textarea className="note-in" value={note} onChange={(e) => setNote(e.target.value)}
            placeholder={picked.size ? `What should the agents re-check in ${pickedText}?` : "Note for the record, or tick items above and say what to re-check"} />
          <Blocked />
          {confirm && !held && <div className="rv-flag warn">! {issues.length} item(s) above still need a look. Approve anyway? The clinician co-sign and the release gate still apply.</div>}
          <div className="row gap mt10">
            <button className="btn ok" disabled={!!busy || held || grading} title={held ? heldWhy : grading ? "Waiting for the re-grade" : undefined} onClick={approve}>{busy === "approve" ? "…" : confirm ? "Yes, approve → clinician co-sign" : "Approve → clinician co-sign"}</button>
            <button className="btn" disabled={!!busy || (!picked.size && !note) || c.sendback_count >= 3} onClick={refine}
              title="Re-runs the evidence agent on the ticked items, then the critic and the gate">
              {busy === "refine" ? "…" : picked.size ? `Refine ${picked.size} item${picked.size > 1 ? "s" : ""}` : "Refine with note"}</button>
            <button className="btn" disabled={!!busy} onClick={() => send("review", "handoff")}>Take it over (Interactive)</button>
            <button className="btn ghost" disabled={!!busy} onClick={() => send("review", "cancel")}>Cancel case</button>
            <span className="sp" /><span className="mute xs">{c.sendback_count || 0} of 3 refinements used</span>
          </div>
        </div>)}

      {mode === "cosign" && (
        <div className="rv-act">
          <Blocked />
          <textarea className="note-in" value={note} onChange={(e) => setNote(e.target.value)}
            placeholder={picked.size ? `What is wrong with ${pickedText}? (sent back to the coordinator)` : "Reason (required to return)"} />
          <div className="row gap mt10">
            <button className="btn ok" disabled={!!busy || held} title={held ? heldWhy : undefined} onClick={() => send("cosign", "cosign")}>{busy === "cosign" ? "…" : "I confirm these claims → release gate"}</button>
            <button className="btn" disabled={!!busy || (!note && !picked.size)}
              onClick={() => send("cosign", "return", { comment: note || `Clinician questioned ${pickedText}` })}>Return to coordinator</button>
          </div>
        </div>)}

      {actErr && <div className="err mt8">Action not accepted: {actErr}</div>}
      {open && <SourceDrawer caseId={c.case_id} docId={open} onClose={() => setOpen(null)} />}
    </div>
  );
}
