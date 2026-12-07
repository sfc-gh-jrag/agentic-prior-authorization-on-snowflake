import React, { useEffect, useState } from "react";
import { jsonish } from "./pa/lib.jsx";

// EHR order screen (spec §6): CRD card -> DTR questionnaire -> pre-submission validation -> triage -> start.
// Every routing decision on this screen is backed by a named check from the API; nothing is decided in the browser.

const OUTCOME = {
  NO_PA_REQUIRED: { label: "No PA required", cls: "o-nopa", note: "CRD returned no-auth. Released to scheduling; DTR never launches." },
  FIX_BEFORE_SUBMIT: { label: "Fix before submit", cls: "o-fix", note: "A payer-data check failed. Submitting now would pend at the payer." },
  A_AUTOMATED: { label: "Automated Agentic Flow", cls: "o-auto", note: "Managed CoCo (Agent SDK) assembles the packet; the common release gate re-grades it independently. Stalls escalate to Supervised." },
  B_SUPERVISED: { label: "Supervised Agentic Flow", cls: "o-sup", note: "LangGraph supervisor calls the agents; a coordinator reviews before submit." },
  C_INTERACTIVE: { label: "Interactive", cls: "o-int", note: "A required document is not in the chart, so staff obtain it and finish the packet with the AI assistant." },
};
const CHECK_LABEL = {
  crd: "CRD says auth needed", required_docs_on_file: "Required documents are in the chart", questionnaire_only: "Payer form needs no attachments", required_answered: "Required questions answered",
  answers_cited: "Every answer cites the chart", not_urgent: "Not urgent", model_confidence: "snowflake-decision confidence",
};

async function api(path, opts) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}
const d = (v) => (v ? String(v).slice(0, 10) : "—");
const fmtAns = (a) => (a == null ? null : String(a).replace(/^"|"$/g, ""));

function Outcome({ k, small }) {
  const o = OUTCOME[k];
  if (!o) return <span className="oc">Not triaged</span>;
  return <span className={`oc ${o.cls}${small ? " sm" : ""}`}>{o.label}</span>;
}

function Crd({ crd }) {
  const pa = crd?.pa_needed;
  return (
    <div className="ocard">
      <div className="oh"><b>CRD · order-sign card</b><span className="chip">Da Vinci CRD</span></div>
      <div className="kv">
        <span className={`oc ${pa === "no-auth" ? "o-nopa" : "o-sup"} sm`}>{pa === "no-auth" ? "No prior auth" : pa === "satisfied" ? "PA satisfied" : "Prior auth needed"}</span>
        <span className="chip">Coverage: {crd?.coverage || "—"}</span>
        {crd?.doc_needed && <span className="chip">Documentation: {crd.doc_needed}</span>}
        {crd?.policy_id && <span className="chip">Policy {crd.policy_id}</span>}
      </div>
    </div>
  );
}

function Questionnaire({ items, docs }) {
  if (!items.length) return null;
  const qs = items.filter((i) => i.ITEM_TYPE !== "attachment"), att = items.filter((i) => i.ITEM_TYPE === "attachment");
  const answered = qs.filter((i) => i.ANSWER != null).length;
  return (
    <div className="ocard">
      <div className="oh"><b>DTR questionnaire</b><span className="chip">{answered}/{qs.length} answered</span>
        <span className="chip">{att.filter((i) => i.REQUIRED).length ? `${att.filter((i) => i.REQUIRED).length} required attachment(s)` : "No attachments required"}</span></div>
      <table className="qt"><tbody>
        {items.map((i) => {
          const ans = fmtAns(i.ANSWER), isAtt = i.ITEM_TYPE === "attachment";
          const st = ans == null ? (i.REQUIRED ? "miss" : "opt") : i.SOURCE_DOC ? "ok" : "unc";
          return (
            <tr key={i.ITEM_ID} className={st}>
              <td className="qn">{i.SEQ}</td>
              <td>{isAtt && <span className="chip att">📎 attachment</span>} {i.TEXT}{!i.REQUIRED && <span className="mute"> (optional)</span>}
                {i.CRITERION_ID && <span className="mute"> · {i.CRITERION_ID}</span>}</td>
              <td className="qa">{ans == null ? <span className="mute">{i.REQUIRED ? "Unanswered" : "—"}</span> : isAtt ? "Linked" : ans}</td>
              <td className="qs">{i.SOURCE_DOC
                ? <span title={i.SOURCE_SPAN || ""}>{isAtt ? i.SOURCE_DOC.split("/").pop() : i.SOURCE_DOC}{i.SOURCE_SPAN && !isAtt ? ` · “${i.SOURCE_SPAN}”` : ""}</span>
                : ans != null ? <span className="warnt">No chart source ({(i.ANSWERED_BY || "").toLowerCase()})</span> : null}</td>
            </tr>
          );
        })}
      </tbody></table>
      {docs.length > 0 && (
        <div className="docs">{docs.map((x) => <span key={x.RELATIVE_PATH} className="chip" title={`${x.SOURCE} · ${x.AUTHOR}`}>📄 {x.TITLE} · {d(x.DOC_DATE)}</span>)}</div>
      )}
    </div>
  );
}

function PreSubmission({ checks }) {
  if (!checks.length) return null;
  const fails = checks.filter((c) => c.RESULT === "FAIL").length;
  return (
    <div className="ocard pay">
      <div className="oh"><b>Pre-submission validation</b><span className="chip pur">Payer VBC share</span>
        <span className={`oc sm ${fails ? "o-fix" : "o-auto"}`}>{fails ? `${fails} would pend at payer` : "Clean"}</span></div>
      <table className="qt"><tbody>
        {checks.map((c) => (
          <tr key={c.CHECK_ID} className={c.RESULT === "FAIL" ? "miss" : c.RESULT === "PASS" ? "ok" : "opt"}>
            <td className="qn">{c.RESULT === "FAIL" ? "✕" : c.RESULT === "PASS" ? "✓" : "?"}</td>
            <td>{c.CHECK_NAME}</td><td className="qs">{c.EVIDENCE}</td><td className="qs mute">{c.SOURCE}</td>
          </tr>
        ))}
      </tbody></table>
    </div>
  );
}

function Triage({ t }) {
  if (!t) return null;
  const lane = t.lane || t.LANE, checks = jsonish(t.checks || t.GATE_CHECKS, []), probs = jsonish(t.probs || t.PROBS, null);
  const ms = t.latency_ms ?? t.LATENCY_MS, path = t.path || t.PATH;
  return (
    <div className="ocard">
      <div className="oh"><b>Routing decision</b><Outcome k={lane} />
        {path === "rest" && <span className="chip">snowflake-decision · {ms} ms</span>}
        {path === "gate_only" && <span className="chip warnt">snowflake-decision unavailable · gate only</span>}
        {probs && <span className="chip">p(auto) {Number(probs.auto ?? 0).toFixed(2)}</span>}</div>
      <p className="mute note">{OUTCOME[lane]?.note}</p>
      <div className="checks">{checks.map((c) => (
        <div key={c.id} className={`ck ${c.pass ? "ok" : "bad"}`}><span>{c.pass ? "✓" : "✕"}</span>
          <div><b>{CHECK_LABEL[c.id] || c.id.replace(/_/g, " ")}</b><small>{c.detail}</small></div></div>
      ))}</div>
    </div>
  );
}

export default function Orders({ onOpenCase }) {
  const [orders, setOrders] = useState([]);
  const [sel, setSel] = useState(null);
  const [o, setO] = useState(null);
  const [tri, setTri] = useState(null);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");

  const load = () => api("/api/ehr/orders").then(setOrders).catch((e) => setErr(String(e)));
  useEffect(() => { load(); }, []);
  useEffect(() => {
    setO(null); setTri(null); setErr("");
    if (!sel) return;
    let live = true;   // ignore a slow response for an order that is no longer selected
    api(`/api/ehr/orders/${sel}`).then((r) => { if (live) { setO(r); setTri(r.triage); } }).catch((e) => live && setErr(String(e)));
    return () => { live = false; };
  }, [sel]);

  const triage = async () => {
    const id = sel;
    setBusy("triage"); setErr("");
    try { const t = await api(`/api/orders/${id}/triage`, { method: "POST" }); if (id === sel) setTri(t); load(); }
    catch (e) { setErr(String(e)); } finally { setBusy(""); }
  };
  const start = async () => {
    setBusy("start"); setErr("");
    try { const r = await api(`/api/orders/${sel}/start`, { method: "POST" }); load(); onOpenCase?.(r.case_id); }
    catch (e) { setErr(String(e)); } finally { setBusy(""); }
  };

  const lane = tri?.lane || tri?.LANE;
  const pa = o?.order?.CRD_RESULT?.pa_needed;
  const canStart = ["A_AUTOMATED", "B_SUPERVISED", "C_INTERACTIVE"].includes(lane) && !o?.case_id;

  return (
    <div className="orders">
      <div className="olist">
        {orders.map((r) => (
          <div key={r.ORDER_ID} className={`ln ${sel === r.ORDER_ID ? "on" : ""}`} onClick={() => setSel(r.ORDER_ID)}>
            <span className={`pri ${r.URGENT ? "u" : ""}`} />
            <span className="id">{r.ORDER_ID}</span>
            <span className="nm">{r.PATIENT}</span>
            <span className="sv">{r.SERVICE}</span>
            {r.PA_NEEDED === "no-auth" ? <Outcome k="NO_PA_REQUIRED" small /> : r.LAST_OUTCOME ? <Outcome k={r.LAST_OUTCOME} small /> : <span className="oc sm">Not triaged</span>}
          </div>
        ))}
      </div>
      <div className="odet">
        {!sel && <div className="empty">Select an order to see its CRD card, questionnaire, payer checks and route.</div>}
        {sel && !o && !err && <div className="empty">Loading…</div>}
        {err && <div className="empty bad">{err}</div>}
        {o && (
          <>
            <div className="ohead">
              <div>
                <h2>{o.order.PATIENT}{o.order.URGENT && <span className="chip urg">Urgent</span>}</h2>
                <div className="m">{o.order.ORDER_ID} · ServiceRequest <b>{o.order.STATUS}</b> · CPT {o.order.CPT} {o.order.SERVICE} · ICD-10 {(o.order.ICD10 || []).join(", ")}</div>
                <div className="m">MRN {o.order.MRN} · Member {o.order.MEMBER_ID} · service {d(o.order.SERVICE_START)} → {d(o.order.SERVICE_END)} · units {o.order.UNITS ?? "—"} · POS {o.order.PLACE_OF_SERVICE ?? "—"}</div>
              </div>
              <div className="acts">
                {pa === "no-auth"
                  ? <span className="oc o-nopa">No PA required</span>
                  : <>
                      <button className="b" disabled={!!busy} onClick={triage}>{busy === "triage" ? "Routing…" : "Run triage"}</button>
                      <button className="b p" disabled={!canStart || !!busy} onClick={start}
                        title={canStart ? "" : o.case_id ? "A case already exists" : "Triage must route this order into an agentic flow"}>
                        {busy === "start" ? "Starting…" : "⚡ Start agentic prior auth"}</button>
                    </>}
                {o.case_id && <span className="chip">Case {o.case_id}</span>}
              </div>
            </div>
            <Crd crd={o.order.CRD_RESULT} />
            {pa === "no-auth" ? (
              <div className="ocard"><p className="mute note">The payer requires no prior authorization for this service. No questionnaire, no payer-data checks and no triage run: the order is released to scheduling.</p></div>
            ) : (
              <>
                <Questionnaire items={o.questionnaire} docs={o.documents} />
                <PreSubmission checks={o.presubmission} />
                <Triage t={tri} />
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}
