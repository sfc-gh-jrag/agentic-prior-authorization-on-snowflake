// Live AI usage (tokens, credits, approximate cost) from /api/metrics `ai` (services/*/ai_usage.py), and the
// pricing posture editor. Shared by provider and payer. Credits and cost are estimates from the configured posture.
import { useEffect, useState } from "react";
import { api, put } from "./lib.jsx";

const n0 = (v) => Number(v || 0);
export const tok = (v) => { const x = n0(v); return x >= 1e6 ? `${(x / 1e6).toFixed(2)}M` : x >= 1e3 ? `${Math.round(x / 1e3)}k` : `${x}`; };
export const cr = (v) => { const x = n0(v); return x === 0 ? "0" : x < 0.01 ? x.toFixed(4) : x < 10 ? x.toFixed(2) : x.toFixed(1); };
export const usd = (v, cur = "USD") => { const x = n0(v); return `${cur === "USD" ? "$" : `${cur} `}${x < 0.01 && x > 0 ? x.toFixed(3) : x.toFixed(2)}`; };

const Live = ({ on }) => on ? <span className="live-dot" title="Agents ran in the last minute">live</span> : null;
const basis = (p) => p ? `${p.edition} · ${usd(p.price_per_credit, p.currency)}/credit` : "";
const EstTag = ({ p }) => <em className="est" title={`Approximate: live tokens x credit rates per token type; cost at ${basis(p)}. Not a bill.`}>approx</em>;

// Per auth request / case: one line in Business view, tiles + per-agent table in Technical view.
export function AiCaseUsage({ ai, tech, label = (s) => s, note }) {
  if (!ai) return null;
  const p = ai.pricing;
  if (!tech) return (
    <p className="mute xs mt10">AI cost so far: <b>~{usd(ai.cost, p?.currency)}</b> ({cr(ai.credits)} credits · {tok(ai.tokens)} tokens · {ai.calls} agent calls) <Live on={ai.live} /></p>);
  return <>
    <div className="grid g3 mt10">
      <div className="kpi"><small>Agent calls <Live on={ai.live} /></small><b>{ai.calls}</b></div>
      <div className="kpi" title="Uncached input + output + cache read + cache write, summed over every LLM step of each agent call">
        <small>Tokens</small><b>{tok(ai.tokens)}</b><span className="mute xs">in {tok(ai.input)} · out {tok(ai.output)} · {ai.cached_pct}% cache read</span></div>
      <div className="kpi"><small>Credits · cost <EstTag p={p} /></small><b>{cr(ai.credits)} · ~{usd(ai.cost, p?.currency)}</b>
        <span className="mute xs">{basis(p)}</span></div>
    </div>
    {ai.by_agent?.length > 0 && <table className="mt10"><thead><tr><th>Lane / step</th><th>Agent</th><th>Calls</th><th>Tokens</th><th>Credits</th><th>~Cost</th></tr></thead>
      <tbody>{ai.by_agent.map((r) => <tr key={`${r.stage}-${r.agent}`}><td>{label(r.stage)}</td><td className="mono">{(r.agent || "").replace(/^PA_|_AGENT$/g, "").toLowerCase()}</td>
        <td>{r.calls}</td><td>{tok(r.tokens)}</td><td>{cr(r.credits)}</td><td>{usd(r.cost, p?.currency)}</td></tr>)}</tbody></table>}
    {note && <p className="mute xs mt6">{note}</p>}
  </>;
}

// Worklist summary tile: AI cost today.
export function AiTodayTile({ ai, tech, unit = "request" }) {
  const t = ai?.today, p = ai?.pricing;
  return (
    <div className="card kpi" title={`Cortex Agent usage today across every lane: live tokens priced at ${basis(p)}. Approximate, not a bill.`}>
      <small>AI cost today <Live on={t?.live} /></small>
      <b>{t?.calls ? `~${usd(t.cost, p?.currency)}` : "—"}</b>
      <span className="mute xs">{t?.calls ? (tech ? `${cr(t.credits)} credits · ${tok(t.tokens)} tokens · ${t.calls} calls · ~${usd(t.cost_per_request, p?.currency)} per ${unit}`
        : `about ${usd(t.cost_per_request, p?.currency)} per ${unit}`) : "no agent calls yet today"}</span>
    </div>);
}

// Technical view: cost ladder by lane.
export function AiLaneTable({ ai, label = (s) => s }) {
  const rows = (ai?.lanes || []).filter((r) => r.calls), p = ai?.pricing;
  if (!rows.length) return null;
  return (
    <div className="card tight"><h3>AI usage by lane <span className="note">all requests since reset · approximate, {basis(p)}</span></h3>
      <table><thead><tr><th>Lane / step</th><th>Requests</th><th>Agent calls</th><th>Avg tokens</th><th>Avg credits</th><th>Avg ~cost</th><th>Total ~cost</th><th>Cache read</th></tr></thead>
        <tbody>{rows.map((r) => <tr key={r.stage}><td>{label(r.stage)}</td><td>{r.requests}</td><td>{r.calls}</td><td>{tok(r.avg_tokens)}</td>
          <td>{cr(r.avg_credits)}</td><td>{usd(r.avg_cost, p?.currency)}</td><td>{usd(r.cost, p?.currency)}</td><td>{r.cached_pct}%</td></tr>)}</tbody></table>
    </div>);
}

// Admin -> AI pricing: edition / price per credit and per-model credit rates (credits per 1M tokens).
export function AiPricing({ onSaved }) {
  const [p, setP] = useState(null);
  const [msg, setMsg] = useState("");
  const [sel, setSel] = useState(null);
  useEffect(() => { api("/api/settings/ai-pricing").then(setP).catch((e) => setMsg(String(e))); }, []);
  if (!p) return <div className="mute xs">{msg || "Loading pricing…"}</div>;
  const model = sel || p.default_model, r = p.rates?.[model] || {};
  const setRate = (k, v) => setP({ ...p, rates: { ...p.rates, [model]: { ...r, [k]: v } } });
  const save = () => { setMsg(""); put("/api/settings/ai-pricing", { ...p, price_per_credit: +p.price_per_credit,
      rates: { ...p.rates, [model]: Object.fromEntries(Object.entries(r).map(([k, v]) => [k, +v])) } })
    .then((x) => { setP(x); setMsg("Saved · all requests re-priced"); onSaved?.(); }).catch((e) => setMsg(String(e))); };
  return <div className="pricing">
    <div className="row gap"><select className="btn sm" value={p.edition} onChange={(e) => setP({ ...p, edition: e.target.value,
        price_per_credit: p.editions?.[e.target.value] ?? p.price_per_credit })}>
      {Object.keys(p.editions || {}).concat(p.editions?.[p.edition] == null ? [p.edition] : []).map((k) => <option key={k}>{k}</option>)}</select>
      <label className="xs">$/credit <input className="num" type="number" step="0.01" min="0" value={p.price_per_credit}
        onChange={(e) => setP({ ...p, edition: "Custom", price_per_credit: e.target.value })} /></label></div>
    <div className="row gap mt8 xs"><span className="mute">Credits per 1M tokens for</span>
      <select className="btn sm" value={model} onChange={(e) => setSel(e.target.value)}>{Object.keys(p.rates || {}).map((m) => <option key={m}>{m}</option>)}</select></div>
    <div className="grid g2 xs">{[["input", "Input"], ["output", "Output"], ["cache_read", "Cache read"], ["cache_write", "Cache write"]].map(([k, l]) =>
      <label key={k}>{l} <input className="num" type="number" step="0.001" min="0" value={r[k] ?? ""} onChange={(e) => setRate(k, e.target.value)} /></label>)}</div>
    <div className="row gap mt8"><button className="btn sm pri" onClick={save}>Save pricing</button>
      <span className="mute xs">Defaults: on-demand list price by edition; set your contract $/credit.</span></div>
    {msg && <div className="note mt8">{msg}</div>}
  </div>;
}
