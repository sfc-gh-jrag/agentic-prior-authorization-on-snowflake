// Dashboard tab (provider and payer): outcome scorecard + cost and time per route. Business and Technical see the same
// layout; Technical adds token / cache / credit columns. Every number is measured:
// case timestamps and statuses from /api/cases, AI usage from /api/metrics `ai` (approximate cost, see Admin -> AI pricing).
import { cr, tok, usd } from "./AiUsage.jsx";
import { dur, Pill } from "./lib.jsx";

const secs = (a, b) => (a && b ? (new Date(b) - new Date(a)) / 1000 : null);
const median = (xs) => { const v = xs.filter((x) => x != null && x >= 0).sort((a, b) => a - b);
  return v.length ? (v.length % 2 ? v[(v.length - 1) / 2] : (v[v.length / 2 - 1] + v[v.length / 2]) / 2) : null; };
const pct = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : "—");
const t = (s) => (s == null ? "—" : dur(Math.round(s)));

function Tile({ k, v, s, good, title }) {
  return <div className="card kpi" title={title}><small>{k}</small><b>{v}</b><span className={good ? "d" : "mute xs"}>{s}</span></div>;
}

// Per-route table. `rows`: [{ lane, pill, name, n, time, timeLabel, touches, outcome }]; AI columns come from ai.lanes.
function RouteTable({ rows, ai, tech, timeHead }) {
  const p = ai?.pricing, by = Object.fromEntries((ai?.lanes || []).map((l) => [l.stage, l]));
  const total = rows.reduce((a, r) => a + r.n, 0);
  return (
    <div className="card tight">
      <h3>Cost and time per route <span className="note">approximate · {p ? `${p.edition} · ${usd(p.price_per_credit, p.currency)}/credit` : ""}</span></h3>
      <table><thead><tr><th>Route</th><th className="n">Requests</th><th className="n">~AI cost / request</th>
        {tech && <><th className="n">Tokens / req</th><th className="n">Cache read</th><th className="n">Credits / req</th><th className="n">Total ~cost</th></>}
        <th className="n">{timeHead}</th><th>Human sign-offs</th><th>Outcome</th></tr></thead>
        <tbody>{rows.map((r) => { const a = by[r.lane] || {};
          return <tr key={r.lane}><td><Pill c={r.pill}>{r.name}</Pill></td><td className="n">{r.n}</td>
            <td className="n"><b>{a.requests ? `~${usd(a.avg_cost, p?.currency)}` : "—"}</b></td>
            {tech && <><td className="n">{a.requests ? tok(a.avg_tokens) : "—"}</td><td className="n">{a.calls ? `${a.cached_pct}%` : "—"}</td>
              <td className="n">{a.requests ? cr(a.avg_credits) : "—"}</td><td className="n">{a.calls ? usd(a.cost, p?.currency) : "—"}</td></>}
            <td className="n" title={r.timeLabel}>{t(r.time)}</td><td className="mute">{r.touches}</td><td>{r.outcome}</td></tr>; })}</tbody></table>
      {total > 0 && <>
        <div className="routebar">{rows.filter((r) => r.n).map((r) => <span key={r.lane} className={`rb-${r.lane}`} style={{ width: `${(100 * r.n) / total}%` }} title={`${r.name} ${pct(r.n, total)}`} />)}</div>
        <div className="legend xs mute">{rows.map((r) => <span key={r.lane}><i className={`rb-${r.lane}`} />{r.name} {pct(r.n, total)}</span>)}<span>· route mix</span></div>
      </>}
    </div>);
}

const LANES_P = [["auto", "Automated", "p-teal", "none"], ["sup", "Supervised", "p-acc", "coordinator + clinician"], ["int", "Interactive", "p-pur", "clinician sign-off"]];

export function ProviderDashboard({ cases, ai, tech }) {
  const sent = cases.filter((c) => c.submitted_at);
  const decided = sent.filter((c) => c.status === "APPROVED" || c.status === "DENIED");
  const firstPass = decided.filter((c) => c.status === "APPROVED" && Number(c.submissions || 1) === 1);
  const approved = decided.filter((c) => c.status === "APPROVED");
  const auto = sent.filter((c) => c.lane === "auto" && (c.escalation_path || []).length === 1);
  const fix = cases.filter((c) => c.lane === "fix");
  const rows = LANES_P.map(([lane, name, pill, touches]) => { const cs = sent.filter((c) => c.lane === lane);
    const ok = cs.filter((c) => c.status === "APPROVED").length, done = cs.filter((c) => c.decided_at).length;
    return { lane, name, pill, touches, n: cs.length, time: median(cs.map((c) => secs(c.created_at, c.submitted_at))),
      timeLabel: "median order signed → sent to payer", outcome: cs.length ? `${ok} of ${done || cs.length} approved` : "—" }; });
  return (
    <section className="wrap">
      <div className="grid g4">
        <Tile k="Payer approval" v={pct(approved.length, decided.length)} good s={`${approved.length} of ${decided.length} decided · ${firstPass.length} on first submission`}
          title="Of requests the payer has decided: approved. First submission = approved without a request for more information." />
        <Tile k="Released with no staff review" v={pct(auto.length, sent.length)} s={`${auto.length} of ${sent.length} sent · Automated end to end`} />
        <Tile k="Payer pends avoided" v={fix.length} good s="stopped to fix before submit (PA_VBC readiness)" />
        <Tile k="Order → payer decision" v={t(median(decided.map((c) => secs(c.created_at, c.decided_at))))}
          s={`median · payer part ${t(median(decided.map((c) => secs(c.submitted_at, c.decided_at))))}`} />
      </div>
      <RouteTable rows={rows} ai={ai} tech={tech} timeHead="Time to submit" />
    </section>);
}

const LANES_Y = [["auto", "Automated", "p-teal", "none"], ["nurse", "Supervised", "p-acc", "UM nurse"], ["md", "Interactive", "p-pur", "physician"]];
const DECIDED = new Set(["APPROVED", "MODIFIED", "DENIED", "WITHDRAWN"]);

export function PayerDashboard({ cases, kpis, ai, tech }) {
  const k = kpis || {};
  const decided = cases.filter((c) => DECIDED.has(c.status));
  const rfi = cases.filter((c) => (c.submission_seq || 1) > 1 || c.status === "PENDED_INFO");
  const rows = LANES_Y.map(([lane, name, pill, touches]) => { const cs = decided.filter((c) => c.lane === lane);
    const ap = cs.filter((c) => c.status === "APPROVED").length, md = cs.filter((c) => c.status === "MODIFIED").length, dn = cs.filter((c) => c.status === "DENIED").length;
    return { lane, name, pill, touches, n: cs.length, time: median(cs.map((c) => secs(c.created_at, c.decided_at) - Number(c.clock_paused_s || 0))),
      timeLabel: "median receipt → determination, excluding time pended for information",
      outcome: cs.length ? [ap && `${ap} approved`, md && `${md} with changes`, dn && `${dn} denied`].filter(Boolean).join(" · ") : "—" }; });
  return (
    <section className="wrap">
      <div className="grid g4">
        <Tile k="Decided automatically" v={pct(k.auto_decided || 0, k.decided)} good s={`${k.auto_decided ?? 0} of ${k.decided ?? 0} decided · no reviewer`} />
        <Tile k="Within CMS-0057-F time limit" v={pct(k.within_sla || 0, k.with_decision)} good s={`${k.within_sla ?? 0} of ${k.with_decision ?? 0} decisions · ${k.due_24h ?? 0} due in 24h`}
          title="72h expedited / 7 days standard" />
        <Tile k="Average decision time" v={k.avg_tat_s != null ? dur(Number(k.avg_tat_s)) : "—"} s="PAS receipt → notice, excluding pended time" />
        <Tile k="Requests for information" v={rfi.length} s={`${decided.filter((c) => (c.submission_seq || 1) > 1).length} answered and decided · ${k.pended ?? 0} pended now`} />
      </div>
      <RouteTable rows={rows} ai={ai} tech={tech} timeHead="Decision time" />
    </section>);
}

// Filter chips above the request table (replaces the per-status sidebar tabs).
export function Chips({ items, value, onChange }) {
  return <div className="chips">{items.map(([k, label, n, hot]) =>
    <button key={k} className={`chip ${value === k ? "on" : ""}`} onClick={() => onChange(k)}>{label}<span className={`c ${hot && n ? "h" : ""}`}>{n}</span></button>)}</div>;
}
