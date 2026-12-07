// Auth request view (payer): header, journey rail, tabs, metrics + trust. Same layout as the provider's pa/CaseView.jsx.
import React, { useEffect, useState } from "react";
import Audit from "../pa/Audit.jsx";
import { AiCaseUsage } from "../pa/AiUsage.jsx";
import { api, clock, dur, initials, jsonish, ms, Pill, post, useEvents } from "../pa/lib.jsx";
import { Edits, Evidence, LaneAuto, LaneNurse, LanePhysician } from "./Lanes.jsx";
import { LEVEL, LevelPill, OUTCOME, Path, SlaCell, STAGE_OF, StatusPill } from "./lib.jsx";
import UmPlayback from "./Playback.jsx";

function Rail({ c }) {
  const stage = STAGE_OF[c.status] ?? 0;
  const steps = [["Intake", "PAS $submit · stored"], ["Triage", "edits + criteria + gate"], ["Review", "Auto · nurse · physician"],
    ["Determination", "gate + authority"], ["Notice", "ClaimResponse · outbox"], ["Provider", c.status === "PENDED_INFO" ? "info requested" : "notified"]];
  const path = c.escalation_path || [];
  return (
    <div className="rail">{steps.map(([t, s], i) => {
      const k = c.status === "ERROR" && i === stage ? "stop" : i < stage ? "done" : i === stage ? "cur" : "";
      return (
        <div key={t} className={`st ${k}`}><div className="dot">{k === "done" ? "✓" : k === "stop" ? "!" : i + 1}</div><b>{t}</b><small>{s}</small>
          {i === 2 && <div className="ladder">{["auto", "nurse", "md"].map((l) => {
            const on = path.includes(l), past = on && l !== path[path.length - 1];
            return <span key={l} className={`lad ${on ? `on ${LEVEL[l].cls}` : ""} ${past ? "past" : ""}`}>{LEVEL[l].n}</span>;
          })}</div>}
          {i === 5 && c.submission_seq > 1 && <div className="ladder"><span className="lad on s">submission {c.submission_seq}</span></div>}
        </div>);
    })}</div>
  );
}

function Triage({ c, triage }) {
  const t = (triage || [])[triage?.length - 1] || {};
  const checks = jsonish(t.GATE_CHECKS, []);
  const probs = jsonish(t.PROBS, {});
  const p = probs.auto, adv = probs.adverse;
  const L = LEVEL[c.lane] || {};
  return (
    <>
      <div className={`verdict ${L.cls || "s"}`}>
        <div className="big-ic">{c.lane === "auto" ? "⚙" : c.lane === "md" ? "👩‍⚕️" : "🩺"}</div>
        <div><div className="big">{L.long || "Triage running"}</div>
          <small>{c.route_reason || "—"} · deterministic gate decides; snowflake-decision is a confirming signal only{t.CONFIG_VERSION ? ` · config ${t.CONFIG_VERSION}` : ""}</small></div>
      </div>
      <div className="grid g2 mt14">
        <div className="card flat"><h3>Routing checks <Pill c="p-mute">policy-first</Pill></h3>
          {checks.map((k) => (<div key={k.id} className="chk"><span className={`ic ${k.pass ? "ok" : "bad"}`}>{k.pass ? "✓" : "✕"}</span>
            <div><span className="mono xs">{k.id}</span> {k.detail}</div><Pill c={k.pass ? "p-ok" : "p-warn"}>{k.pass ? "PASS" : "GAP"}</Pill></div>))}
          {!checks.length && <p className="mute">No triage recorded yet.</p>}
          {(triage || []).length > 1 && <p className="note">{triage.length} triage runs (one per submission) · showing the latest</p>}
        </div>
        <div className="card flat"><h3>snowflake-decision · AI Gateway</h3>
          {p == null ? <p className="mute">{t.PATH === "pre_route" ? "Not invoked — a pre-route stop (incomplete request or no coverage) decided the level." : "Unavailable — the gate decided on deterministic checks alone."}</p> : <>
            <div className="gauge"><div className="fill" style={{ width: `${p * 100}%` }} /><div className="th" style={{ left: "50%" }}><span>auto ≥ 0.50</span></div></div>
            <div className="row sb mute"><span>p(auto) <b className="big2">{p.toFixed(2)}</b></span>{adv != null && <span>adverse risk {adv.toFixed(2)}</span>}<span>latency {t.LATENCY_MS} ms</span></div>
            <p className="note">The model only confirms. A contradicted criterion routes to a physician and any failed check routes to a reviewer, whatever p(auto) says.</p></>}
          <h3 className="mt14">Who can decide what</h3>
          {Object.entries(LEVEL).map(([k, v]) => <div key={k} className="chk"><span className={`ic ${c.lane === k ? "ok" : ""}`}>{c.lane === k ? "●" : ""}</span><div><b>{v.long}</b> — {v.who}</div><span /></div>)}
        </div>
      </div>
      <div className="mt14"><Edits c={c} /></div>
    </>
  );
}

function Determination({ c, detail, events }) {
  const gates = events.filter((e) => e.stage === "determine" && e.node === "gate");
  const g = gates[gates.length - 1];
  const d = c.determination;
  const outs = detail.outbox || [];
  return (
    <div className="grid g2">
      <div className="card flat"><h3>Determination gate · common to every level</h3>
        {g ? <>{(g.context?.checks || []).map((x) => (<div key={x.id} className="chk"><span className={`ic ${x.pass ? "ok" : x.blocking === false ? "warn" : "bad"}`}>{x.pass ? "✓" : "!"}</span>
          <div><span className="mono xs">{x.id}</span> {x.detail}</div><Pill c={x.pass ? "p-ok" : x.blocking === false ? "p-warn" : "p-bad"}>{x.pass ? "PASS" : x.blocking === false ? "LATE" : "HOLD"}</Pill></div>))}
          <p className="note">{gates.length} gate run(s) · last {clock(g.ts)} · {g.summary.split(" - ")[0]}</p></>
          : <p className="mute">The gate runs when a level proposes a determination.</p>}
        {d && <><h3 className="mt14">Determination</h3>
          <div className="row gap"><Pill c={(OUTCOME[d.outcome] || [])[1]}>{(OUTCOME[d.outcome] || [d.outcome])[0]}</Pill>
            {d.auth_number && <Pill c="p-mute">{d.auth_number}</Pill>}<span className="mute xs">by {d.decided_by} · {LEVEL[d.lane]?.long}</span></div>
          <p>{d.rationale}</p>
          {d.approved_units != null && <p className="xs">Approved {d.approved_units} unit(s){d.approved_period ? `, ${d.approved_period.start} → ${d.approved_period.end}` : ""}</p>}
          {(d.requested || []).map((q, i) => <div key={i} className="xs">• {q.text}</div>)}</>}
      </div>
      <div className="card flat"><h3>Notices <Pill c="p-mute">PAS ClaimResponse · um.outbox</Pill></h3>
        {outs.map((o) => (<details key={o.msg_id} open={o === outs[outs.length - 1]}><summary>Submission {o.submission_seq} · <b>{o.status}</b>
          {o.sent_at ? ` ${clock(o.sent_at)}` : ""}{o.attempts > 1 ? ` · ${o.attempts} attempts` : ""}{o.last_error ? ` · ${o.last_error.slice(0, 80)}` : ""}</summary>
          <pre>{JSON.stringify(o.payload, null, 2)}</pre>
          {o.status === "FAILED" && <button className="btn sm" onClick={() => post(`/api/cases/${c.auth_id}/notice/retry`)}>Retry delivery</button>}</details>))}
        {!outs.length && <p className="mute">No notice yet. A notice is queued only together with a passing gate.</p>}
      </div>
    </div>
  );
}

function Trail({ c, events, detail }) {
  const milestones = events.filter((e) => ["decision", "handoff", "review", "error"].includes(e.kind) || ["intake", "notice"].includes(e.stage));
  return (
    <>
      <div className="trail">{milestones.map((e) => (
        <div key={e.event_id} className={`tr ${e.kind === "error" ? "x" : e.kind === "handoff" ? "w" : e.kind === "review" ? "h" : ""}`}>
          <b>{e.stage} · {e.node}</b><small>{clock(e.ts)} · {e.summary}</small></div>))}</div>
      <div className="grid g2 mt14">
        <div className="card flat"><h3>Reviews</h3>
          {detail.reviews.length ? detail.reviews.map((r) => (<div key={r.review_id} className="chk"><span className={`ic ${/approve|sign/.test(r.action) ? "ok" : "warn"}`}>{/approve|sign/.test(r.action) ? "✓" : "↺"}</span>
            <div><b>{r.role} · {r.action}{r.outcome ? ` (${r.outcome})` : ""}</b> · {r.reviewer}{r.comment ? ` — “${r.comment}”` : ""} <span className="mute xs">submission {r.submission_seq}</span></div>
            <span className="mute xs">{clock(r.created_at)}</span></div>))
            : <p className="mute">No human reviews{c.lane === "auto" ? " — decided without a reviewer." : " yet."}</p>}
        </div>
        <div className="card flat"><h3>PAS messages received</h3>
          {(detail.inbox || []).map((m) => (<div key={m.msg_id} className="chk"><span className="ic ok">↓</span>
            <div><b>{m.kind}</b> · submission {m.submission_seq} · {m.outcome}{m.bundle_sha256 ? <span className="mono xs"> · sha256 {m.bundle_sha256.slice(0, 12)}…</span> : ""}</div>
            <span className="mute xs">{clock(m.received_at)}</span></div>))}
          {(c.context?.rfi || []).length > 0 && <><h3 className="mt14">Requests for information</h3>{c.context.rfi.map((r, i) => (
            <div key={i} className="xs">Round {i + 1} (submission {r.seq}) by {r.by}: {(r.items || []).map((q) => q.text).join("; ")}</div>))}</>}
        </div>
      </div>
    </>
  );
}

function Metrics({ m, tech }) {
  if (!m?.business) return null;
  const b = m.business, t = m.technical, a = b.assumptions || {};
  return (
    <div className="card"><h3>Auth request metrics</h3>
      <div className="grid g3">
        <div className="kpi" title="Receipt to determination, excluding time pended for information"><small>Turnaround</small><b>{b.turnaround_s == null ? "—" : dur(b.turnaround_s)}</b>
          <span className="mute xs">{b.within_sla == null ? `due ${new Date(b.due_at).toLocaleString()}` : b.within_sla ? "within CMS-0057-F limit" : "past the limit"}</span></div>
        <div className="kpi"><small>Reviewer touches</small><b>{b.reviewer_touches}</b></div>
        <div className="kpi" title="Decided on the first submission without a request for information"><small>First-pass determination</small><b>{b.first_pass ? "Yes" : "No"}</b><span className="mute xs">{b.rfi_rounds} RFI round(s)</span></div>
      </div>
      <AiCaseUsage ai={m.ai} tech={tech} label={(s) => LEVEL[s]?.n || s} />
      {tech && <>
        <p className="mute xs mt6">Gate blocks / errors: {t.gate_blocks} / {t.errors}</p>
        <table className="mt10"><thead><tr><th>Step</th><th>Calls</th><th>Total latency</th></tr></thead>
          <tbody>{t.steps.slice(0, 8).map((s) => <tr key={s.step}><td className="mono">{s.step}</td><td>{s.calls}</td><td>{ms(s.ms)}</td></tr>)}</tbody></table>
      </>}
    </div>
  );
}

function Trust({ c, hist }) {
  const s = c.context?.score || {};
  const p = c.context?.facts?.provider || {};
  const h = hist || {};
  return (
    <div className="card"><h3>Trust signals</h3>
      <div className="grid g3">
        <div className="kpi" title="Criteria counted as met by AI.UM_CRITERIA_SCORE: verdict met, a citation into the submission, confidence above the configured threshold"><small>Criteria met with evidence</small>
          <b>{s.total ? `${s.met}/${s.total}` : "—"}</b><span className="mute xs">{s.not_met ? `${s.not_met} contradicted · ` : ""}{s.unclear ? `${s.unclear} unclear` : "agent grades, SQL scores"}</span></div>
        <div className="kpi"><small>Requesting provider</small><b>{p.gold_card ? "Gold card" : p.vbc_tier || "—"}</b>
          <span className="mute xs">{p.name}{p.approval_rate_12m != null ? ` · ${Math.round(100 * p.approval_rate_12m)}% approved (12 mo)` : ""}</span></div>
        <div className="kpi"><small>{LEVEL[c.lane]?.n || "Level"} track record</small><b>{h.n ? `${h.approved}/${h.n}` : "—"}</b><span className="mute xs">{h.n ? "other auth requests approved at this level" : "no other decided auth requests yet"}</span></div>
      </div>
    </div>
  );
}

export default function AuthView({ caseId, biz, tech, onBack, onGone }) {
  const [detail, setDetail] = useState(null);
  const [events, setEvents] = useState([]);
  const [triage, setTriage] = useState(null);
  const [metrics, setMetrics] = useState(null);
  const [tab, setTab] = useState("play");
  const [err, setErr] = useState("");
  const load = () => {
    api(`/api/cases/${caseId}`).then((d) => { setDetail(d); setErr(""); }).catch((e) => (String(e).includes("404") && onGone ? onGone() : setErr(String(e))));
    api(`/api/cases/${caseId}/events`).then(setEvents).catch(() => {});
    api(`/api/cases/${caseId}/metrics`).then(setMetrics).catch(() => {});
  };
  useEffect(() => { setDetail(null); setEvents([]); setTriage(null); setTab("play"); load(); }, [caseId]); // eslint-disable-line
  useEffect(() => { api(`/api/cases/${caseId}/triage`).then(setTriage).catch(() => {}); }, [caseId, detail?.case?.lane, detail?.case?.submission_seq]);
  useEvents(load, (ev) => ev.auth_id === caseId || ev.case_id === caseId, [caseId]);
  if (err) return <div className="wrap"><div className="card bad">{err}</div></div>;
  if (!detail) return <div className="wrap"><div className="card mute">Loading auth request…</div></div>;
  const c = detail.case;
  const tabs = [["play", "▶ Orchestration playback"], ["req", "Request & evidence"], ["triage", "Triage details"], ["review", "Review workspace"],
    ["det", "Determination & notice"], ["trail", "Authorization trail"], ["audit", "Audit replay"]];
  const L = { auto: LaneAuto, nurse: LaneNurse, md: LanePhysician }[c.lane];
  return (
    <section className="wrap">
      <div className="card"><div className="casehd">
        <div className="av">{initials(c.member_name)}</div>
        <div><h2>{c.member_name || c.member_id} — {c.service || c.cpt}</h2>
          <div className="kv"><div><span>Auth request</span> <b>{c.auth_id}</b></div><div><span>Provider case</span> <b>{c.provider_case}</b></div>
            <div><span>CPT</span> <b>{c.cpt}</b></div><div><span>Policy</span> <b>{c.policy_id || "—"}</b></div>
            {tech && <div><span>Member</span> <b>{c.member_id}</b></div>}<div><span>Requesting</span> <b>{c.provider_name || c.provider_npi}</b></div>
            <div><span>Review</span> <Pill c={c.review_type === "expedited" ? "p-bad" : "p-mute"}>{c.review_type}</Pill></div>
            <div><span>Level</span> <LevelPill l={c.lane} /><Path c={c} /></div>
            <div><span>Clock</span> <SlaCell c={c} td={false} /></div>
            {c.demo_batch && <div><Pill c="p-mute">demo</Pill></div>}</div></div>
        <div className="sp" /><StatusPill s={c.status} />{detail.busy && <Pill c="p-acc">working…</Pill>}
        {c.status === "ERROR" && <button className="btn sm" onClick={() => post(`/api/cases/${c.auth_id}/retry`).then(load)}>Retry</button>}
        <button className="btn sm" onClick={onBack}>← Worklist</button>
      </div></div>
      <div className="card"><h3>Auth request journey</h3><Rail c={c} /></div>
      <div className="card tabcard">
        <div className="tabs">{tabs.map(([k, t]) => <button key={k} className={`tab ${tab === k ? "on" : ""}`} onClick={() => setTab(k)}>{t}</button>)}</div>
        <div className="tabbody">
          {tab === "play" && <UmPlayback caseId={caseId} lane={c.lane} biz={biz} tech={tech} events={events} status={c.status} busy={detail.busy} />}
          {tab === "req" && <Evidence c={c} />}
          {tab === "triage" && <Triage c={c} triage={triage} />}
          {tab === "review" && (L ? <L c={c} detail={detail} events={events} biz={biz} tech={tech} onChange={load} />
            : <div className="banner s-b">Triage is still running — the review level is decided after the edits and criteria checks.</div>)}
          {tab === "det" && <Determination c={c} detail={detail} events={events} />}
          {tab === "trail" && <Trail c={c} events={events} detail={detail} />}
          {tab === "audit" && <Audit caseId={caseId} />}
        </div>
      </div>
      <div className="grid g2"><Metrics m={metrics} tech={tech} /><Trust c={c} hist={metrics?.business?.lane_history} /></div>
    </section>
  );
}
