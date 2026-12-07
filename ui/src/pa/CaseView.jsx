// Case view: header, journey rail, tabs (playback / decide / lane workspace / release / trail), metrics + trust.
import React, { useEffect, useState } from "react";
import Playback from "./Playback.jsx";
import Audit from "./Audit.jsx";
import { AiCaseUsage } from "./AiUsage.jsx";
import { LaneAuto, LaneInt, LaneSup } from "./Lanes.jsx";
import { agentName, ago, api, clock, initials, jsonish, LANE, ms, Pill, plain, post, StatusPill, useEvents } from "./lib.jsx";

const STAGE_OF = { DECIDING: 1, BUILDING: 2, AWAITING_COORDINATOR: 2, AWAITING_COSIGN: 2, INTERACTIVE: 2, FINALIZING: 3, RELEASING: 4,
  SUBMITTED: 5, PENDED: 5, INFO_REQUESTED: 3, APPROVED: 6, DENIED: 6, NEEDS_FIX: 1, NO_PA_REQUIRED: 1, CANCELLED: 2, ERROR: 2 };

function Rail({ c }) {
  const stop = c.lane === "fix" || c.lane === "no_pa";
  const stage = STAGE_OF[c.status] ?? 0;
  const steps = [["Request", "EHR order · CRD · DTR"], ["Decide", "Deterministic gate + snowflake-decision"], ["Build packet", "Escalation ladder"],
    ["Release", "PA_GATE + human policy"], ["Submit", "Da Vinci PAS $submit"], ["Payer", "UM: edits → decision"]];
  const path = c.escalation_path || [];
  return (
    <div className="rail">{steps.map(([t, s], i) => {
      const k = stop ? (i === 0 ? "done" : i === 1 ? "stop" : "") : i < stage ? "done" : i === stage ? "cur" : "";
      return (
        <div key={t} className={`st ${k}`}><div className="dot">{k === "done" ? "✓" : k === "stop" ? "!" : i + 1}</div><b>{t}</b><small>{s}</small>
          {i === 2 && !stop && <div className="ladder">{["auto", "sup", "int"].map((l) => {
            const on = path.includes(l), past = on && l !== path[path.length - 1];
            return <span key={l} className={`lad ${on ? `on ${LANE[l].cls}` : ""} ${past ? "past" : ""}`}>{LANE[l].n}</span>;
          })}</div>}
          {i === 1 && stop && <div className="ladder"><span className="lad on x">{c.lane === "fix" ? "Not sent" : "No PA"}</span></div>}
        </div>);
    })}</div>
  );
}

function Decide({ c, order }) {
  const t = order?.triage;
  const checks = jsonish(t?.GATE_CHECKS, []);
  const p = jsonish(t?.PROBS, {}).auto;
  const L = LANE[c.lane] || {};
  return (
    <>
      <div className={`verdict ${L.cls || "s"}`}>
        <div className="big-ic">{c.lane === "fix" ? "⛔" : c.lane === "no_pa" ? "✓" : c.lane === "auto" ? "⚙" : "🧭"}</div>
        <div><div className="big">{c.lane === "fix" ? "Fix before submit — not sent to payer" : `${L.n || "—"}`}</div>
          <small>{c.route_reason || "—"} · deterministic gate decides; snowflake-decision is a confirming signal only</small></div>
      </div>
      <div className="grid g2 mt14">
        <div className="card flat"><h3>Deterministic checks <Pill c="p-mute">policy-first</Pill></h3>
          {checks.map((k) => (<div key={k.id} className="chk"><span className={`ic ${k.pass ? "ok" : "bad"}`}>{k.pass ? "✓" : "✕"}</span>
            <div>{k.detail}{k.source && <div className="mute xs">source · {k.source}</div>}</div><Pill c={k.pass ? "p-ok" : "p-warn"}>{k.pass ? "PASS" : "GAP"}</Pill></div>))}
          {!checks.length && <p className="mute">No triage recorded.</p>}
          {order?.presubmission?.length > 0 && <><h3 className="mt14">Payer readiness · PA_VBC share</h3>
            {order.presubmission.map((f) => (<div key={f.CHECK_ID} className="chk"><span className={`ic ${f.RESULT === "PASS" ? "ok" : "bad"}`}>{f.RESULT === "PASS" ? "✓" : "✕"}</span>
              <div>{f.CHECK_NAME}<div className="mute xs">{f.EVIDENCE}</div></div><Pill c={f.RESULT === "PASS" ? "p-ok" : "p-bad"}>{f.RESULT}</Pill></div>))}</>}
        </div>
        <div className="card flat"><h3>snowflake-decision · AI Gateway</h3>
          {p == null ? <p className="mute">{t?.PATH === "pre_route" ? "Not invoked — a pre-route stop ends the case before any model runs." : "Unavailable — gate decided on deterministic checks alone."}</p> : <>
            <div className="gauge"><div className="fill" style={{ width: `${p * 100}%` }} /><div className="th" style={{ left: "50%" }}><span>auto ≥ 0.50</span></div></div>
            <div className="row sb mute"><span>p(auto) <b className="big2">{p.toFixed(2)}</b></span><span>latency {t.LATENCY_MS} ms</span></div>
            <p className="note">The model only confirms; any failed check routes to Supervised regardless of p(auto).</p></>}
          <h3 className="mt14">Questionnaire (DTR)</h3>
          {(order?.questionnaire || []).map((q) => (<div key={q.ITEM_ID} className="pk"><span><b>{q.ITEM_ID}</b> {q.TEXT}{q.REQUIRED ? " *" : ""}</span>
            {q.ANSWER != null ? <Pill c={q.SOURCE_DOC ? "p-ok" : "p-warn"}>{q.SOURCE_DOC ? `${q.ANSWERED_BY === "CQL" ? "" : `${q.ANSWERED_BY} · `}${q.SOURCE_DOC}` : "uncited"}</Pill> : <Pill c="p-bad">open</Pill>}</div>))}
        </div>
      </div>
    </>
  );
}

function Release({ c, detail, onChange }) {
  const g = c.context?.gate || {};
  const [dry, setDry] = useState(null);
  const [busy, setBusy] = useState(false);
  const r = Math.round(100 * Number((dry?.gate || g).readiness || 0));
  const gate = dry?.gate || g;
  const gaps = gate.structural_gaps || {};
  const ok = !gate.blocking && r >= 85;
  const col = ok ? "var(--ok)" : "var(--warn-dot)";
  const out = detail.outbox?.[0];
  const policy = { auto: "none (human on the loop)", sup: "coordinator approve + clinician co-sign", int: "clinician sign-off" }[c.lane] || "—";
  const run = () => { setBusy(true); post(`/api/cases/${c.case_id}/release`).then(setDry).finally(() => { setBusy(false); onChange(); }); };
  if (c.lane === "fix" || c.lane === "no_pa") return <p className="mute">Nothing to release — the case stopped at Decide.</p>;
  return (
    <div className="grid g2">
      <div className="card flat"><h3>Validate &amp; release · common to every lane</h3>
        <div className="row gap18">
          <div className="ring" style={{ background: `conic-gradient(${col} ${r * 3.6}deg,var(--line) 0)` }}><div><span><b>{r}</b><small>readiness</small></span></div></div>
          <div className="f1">{[
            ["Fresh Packet Critic run (independent)", gate.criteria_total > 0],
            [`Criteria met with citations: ${gate.criteria_met ?? 0}/${gate.criteria_total ?? 0}`, gate.criteria_met === gate.criteria_total && gate.criteria_total > 0],
            [`Required items answered + cited${(gaps.unanswered || []).length + (gaps.uncited || []).length ? ` — open: ${[...(gaps.unanswered || []), ...(gaps.uncited || [])].join(", ")}` : ""}`, !(gaps.unanswered || []).length && !(gaps.uncited || []).length],
            [`Required attachments on file${(gaps.attachments_missing || []).length ? ` — missing: ${gaps.attachments_missing.join(", ")}` : ""}`, !(gaps.attachments_missing || []).length],
            [`No payer hard fails${(gaps.payer_hard_fails || []).length ? ` — ${gaps.payer_hard_fails.join(", ")}` : ""}`, !(gaps.payer_hard_fails || []).length],
            ["Readiness ≥ 0.85 (PA_GATE, deterministic)", r >= 85],
            [`Human policy: ${policy}`, ["RELEASING", "SUBMITTED", "PENDED", "APPROVED", "DENIED"].includes(c.status) || c.lane === "auto"],
          ].map(([t, s]) => (<div key={t} className="chk"><span className={`ic ${s ? "ok" : "warn"}`}>{s ? "✓" : "!"}</span><div>{t}</div><Pill c={s ? "p-ok" : "p-warn"}>{s ? "PASS" : "HOLD"}</Pill></div>))}
          </div>
        </div>
        <div className="row gap mt10">{out ? <Pill c="p-ok">Released · outbox {out.status.toLowerCase()}{out.sent_at ? ` ${clock(out.sent_at)}` : ""}</Pill>
          : <button className="btn" disabled={busy} onClick={run}>{busy ? "Re-checking…" : "Re-run gate (dry run)"}</button>}
          <span className="note">rubric {gate.rubric_version || "r3"} · LLM grades, SQL scores</span></div>
      </div>
      <div className="card flat"><h3>PAS bundle preview <Pill c="p-mute">Da Vinci PAS · Claim/$submit</Pill></h3>
        {out ? <pre>{JSON.stringify(out.payload, null, 2)}</pre> : <p className="mute">The bundle is assembled deterministically from the order and cited answers once the gate passes.</p>}
      </div>
    </div>
  );
}

function Trail({ c, events, detail }) {
  const milestones = events.filter((e) => ["decision", "handoff", "review", "error"].includes(e.kind) || ["request", "submit", "payer"].includes(e.stage));
  return (
    <>
      <div className="trail">{milestones.map((e) => (
        <div key={e.event_id} className={`tr ${e.kind === "error" ? "x" : e.kind === "handoff" ? "w" : e.kind === "review" ? "h" : ""}`}>
          <b>{e.stage} · {e.node}</b><small>{clock(e.ts)} · {e.summary}</small></div>))}</div>
      <div className="card flat mt14"><h3>Reviews &amp; send-backs <span className="note">sendback_count {c.sendback_count}</span></h3>
        {detail.reviews.length ? detail.reviews.map((r) => (<div key={r.review_id} className="chk"><span className={`ic ${/approved|cosigned/.test(r.action) ? "ok" : "warn"}`}>{/approved|cosigned/.test(r.action) ? "✓" : "↺"}</span>
          <div><b>{r.action}</b> · {r.reviewer}{r.comment ? ` — “${r.comment}”` : ""}</div><span className="mute xs">{clock(r.created_at)}</span></div>))
          : <p className="mute">No human reviews{c.lane === "auto" ? " — human on the loop." : " yet."}</p>}
      </div>
    </>
  );
}

function Metrics({ m, tech }) {
  if (!m?.business) return null;
  const b = m.business, t = m.technical, a = b.assumptions || {};
  return (
    <div className="card"><h3>Case metrics</h3>
      <div className="grid g3">
        <div className="kpi"><small>Time to submit</small><b>{b.time_to_submit_s == null ? "—" : b.time_to_submit_s < 120 ? `${b.time_to_submit_s}s` : `${Math.round(b.time_to_submit_s / 60)} min`}</b></div>
        <div className="kpi" title="One per human intervention: each coordinator or clinician decision, each fix, and one per Interactive session however many answers it took."><small>Human touches</small><b>{b.human_touches}</b></div>
        <div className="kpi" title="From the payer's first response: Yes if it was a decision (approved or denied), No if it was pended or asked for more information."><small>Pend avoided</small><b>{b.pend_avoided == null ? "—" : b.pend_avoided ? "Yes" : "No"}</b>{b.pend_avoided == null && <span className="mute xs">awaiting payer response</span>}</div>
      </div>
      <AiCaseUsage ai={m.ai} tech={tech} label={(s) => LANE[s]?.n || s}
        note="Automated-lane agent calls are read from AI observability traces (~10 s behind). Managed CoCo's own model usage (managed_coco) is added when its run finishes." />
      {tech && <>
        <p className="mute xs mt6">Retries / send-backs: {t.retries} · events {t.events}</p>
        <table className="mt10"><thead><tr><th>Step</th><th>Calls</th><th>Total latency</th></tr></thead>
          <tbody>{t.steps.slice(0, 8).map((s) => <tr key={s.step}><td className="mono">{s.step}</td><td>{s.calls}</td><td>{ms(s.ms)}</td></tr>)}</tbody></table>
      </>}
    </div>
  );
}

function Trust({ c, hist }) {
  const g = c.context?.gate || {};
  // the critic's own verdicts: clinical criteria need a chart note citation; payer checks cite a finding row
  const crit = c.context?.critic?.criteria || [];
  const cited = (x) => x.met && x.citation && !String(x.citation).startsWith("finding:");
  const isCheck = (x) => String(x.citation || "").startsWith("finding:") || /^[a-z][a-z_]+$/.test(x.id || "");
  const clin = crit.filter((x) => !isCheck(x));
  const checks = crit.length - clin.length, checksOk = crit.filter((x) => isCheck(x) && x.met).length;
  const h = hist || {};
  return (
    <div className="card"><h3>Trust signals</h3>
      <div className="grid g3">
        <div className="kpi" title="An independent critic agent grades each criterion; the score is then computed by AI.PA_READINESS (share of criteria met with a citation, minus 0.1 per missing required attachment). The model never sets the number."><small>Readiness score</small><b>{g.readiness != null ? Number(g.readiness).toFixed(2) : "—"}</b><span className="mute xs">{g.criteria_met ?? 0}/{g.criteria_total ?? 0} criteria met · rubric {g.rubric_version || "—"}</span></div>
        <div className="kpi" title="Payer clinical criteria the critic accepted, each backed by a cited chart note; plus the payer's pre-submission checks that passed."><small>Chart-cited criteria</small><b>{clin.length ? `${clin.filter(cited).length}/${clin.length}` : "—"}</b><span className="mute xs">{checks ? `payer pre-checks passed ${checksOk}/${checks}` : "from the last critic run"}</span></div>
        <div className="kpi" title="Other cases that finished in this lane and have a payer decision. Cases still in flight are not counted."><small>{LANE[c.lane]?.n || "Lane"} lane track record</small><b>{h.n ? `${h.approved}/${h.n}` : "—"}</b><span className="mute xs">{h.n ? "other cases approved by the payer" : "no other decided cases yet"}</span></div>
      </div>
    </div>
  );
}

export default function CaseView({ caseId, biz, tech, onBack, onGone, lanes }) {
  const [detail, setDetail] = useState(null);
  const [events, setEvents] = useState([]);
  const [order, setOrder] = useState(null);
  const [tab, setTab] = useState("play");
  const [version, setVersion] = useState(0);
  const [err, setErr] = useState("");
  const [metrics, setMetrics] = useState(null);
  useEffect(() => { api(`/api/cases/${caseId}/metrics`).then(setMetrics).catch(() => {}); }, [caseId, version]);
  const load = () => {
    api(`/api/cases/${caseId}`).then((d) => { setDetail(d); setErr(""); }).catch((e) => (String(e).includes("404") && onGone ? onGone() : setErr(String(e))));
    api(`/api/cases/${caseId}/events`).then(setEvents).catch(() => {});
    setVersion((v) => v + 1);
  };
  useEffect(() => { setDetail(null); setEvents([]); setOrder(null); setTab("play"); load(); }, [caseId]); // eslint-disable-line
  useEffect(() => { if (detail?.case?.order_id) api(`/api/ehr/orders/${detail.case.order_id}`).then(setOrder).catch(() => {}); }, [detail?.case?.order_id, detail?.case?.status]);
  useEvents(load, (ev) => ev.case_id === caseId, [caseId]);
  if (err) return <div className="wrap"><div className="card bad">{err}</div></div>;
  if (!detail) return <div className="wrap"><div className="card mute">Loading case…</div></div>;
  const c = detail.case;
  const tabs = [["play", "▶ Orchestration playback"], ["decide", "Decide details"], ["build", "Lane workspace"], ["release", "Release gate"], ["trail", "Authorization trail"], ["audit", "Audit replay"]];
  const laneView = { auto: LaneAuto, sup: LaneSup, int: LaneInt }[c.lane];
  const L = laneView;
  return (
    <section className="wrap">
      <div className="card"><div className="casehd">
        <div className="av">{initials(c.patient_name)}</div>
        <div><h2>{c.patient_name} — {c.service}</h2>
          <div className="kv"><div><span>Case</span> <b>{c.case_id}</b></div><div><span>Order</span> <b>{c.order_id}</b></div>
            <div><span>CPT</span> <b>{c.cpt}</b></div><div><span>Policy</span> <b>{c.policy_id || "—"}</b></div>
            {tech && <div><span>MRN</span> <b>{c.mrn}</b></div>}<div><span>Clinician</span> <b>{c.clinician || "—"}</b></div>
            <div><span>Route</span> {c.lane ? <Pill c={LANE[c.lane].pill}>{LANE[c.lane].n}</Pill> : "—"}{(c.escalation_path || []).length > 1 && <Pill c="p-warn" title="Escalated">↧ {c.escalation_path.map((l) => LANE[l].n[0]).join("→")}</Pill>}</div>
            {c.demo_batch && <div><Pill c="p-mute">demo</Pill></div>}</div></div>
        <div className="sp" /><StatusPill s={c.status} />{detail.busy && <Pill c="p-acc">working…</Pill>}
        <button className="btn sm" onClick={onBack}>← Worklist</button>
      </div></div>
      <div className="card"><h3>Case journey</h3><Rail c={c} /></div>
      <div className="card tabcard">
        <div className="tabs">{tabs.map(([k, t]) => <button key={k} className={`tab ${tab === k ? "on" : ""}`} onClick={() => setTab(k)}>{t}</button>)}</div>
        <div className="tabbody">
          {tab === "play" && <Playback caseId={caseId} lane={c.lane} biz={biz} tech={tech} events={events} status={c.status} busy={detail.busy} />}
          {tab === "decide" && <Decide c={c} order={order} />}
          {tab === "build" && (L ? <L c={c} detail={detail} events={events} biz={biz} tech={tech} onChange={load} />
            : <div className="banner bad-b">No packet built — case stopped at Decide ({LANE[c.lane]?.n || c.status}).</div>)}
          {tab === "release" && <Release c={c} detail={detail} onChange={load} />}
          {tab === "trail" && <Trail c={c} events={events} detail={detail} />}
          {tab === "audit" && <Audit caseId={caseId} />}
        </div>
      </div>
      <div className="grid g2"><Metrics m={metrics} tech={tech} /><Trust c={c} hist={metrics?.business?.lane_history} /></div>
    </section>
  );
}

export { agentName, ago, plain };
