// Lane workspaces: Automated transcript, Supervised review + clinician co-sign, Interactive chat + packet panel.
import React, { useEffect, useRef, useState } from "react";
import { agentName, api, clock, LANE, ms, Pill, plain, post } from "./lib.jsx";
import { PacketReview, SourceDrawer } from "./Review.jsx";

export function Timeline({ events, biz }) {
  return (
    <div className="tl">{events.map((e) => (
      <div key={e.event_id} className={`ev ${e.kind === "handoff" ? "esc" : e.kind === "review" ? "hu" : e.kind === "error" ? "err" : ""}`}>
        <span className="t">{clock(e.ts)}</span><span className="ag">{e.agent_fqn ? agentName(e.agent_fqn) : e.actor}</span> {plain(e.summary, biz)}
        {!biz && (e.duration_ms || e.tokens) ? <span className="mute xs"> · {ms(e.duration_ms)}{e.tokens ? ` · ${e.tokens.toLocaleString()} tok` : ""}</span> : null}
        {e.why && <div className="sub">{e.why}</div>}
        {e.citations?.length > 0 && <div className="sub">{e.citations.map((c) => <span key={c} className="cite">{c}</span>)}</div>}
      </div>))}</div>
  );
}

function Attempts({ c }) {
  const a = c.context?.attempts || [];
  if (!a.length) return null;
  return (
    <div className="card flat mt14"><h3>Escalation history · context carried forward</h3>
      <div className="tl">{a.map((x, i) => (<div key={i} className="ev esc"><b>{LANE[x.lane]?.n || x.lane}</b> {x.outcome}{x.reason ? ` — ${String(x.reason).slice(0, 220)}` : ""}</div>))}</div>
    </div>
  );
}

export function LaneAuto({ c, events, biz, tech }) {
  const ev = events.filter((e) => e.stage === "auto");
  return (
    <>
      <div className="banner a-b">⚙ Automated · human on the loop <span className="sp" />
        {tech && <Pill c="p-mute">Managed CoCo · Cortex Agent SDK · skill pa_automated_packet/v1</Pill>}</div>
      {ev.length ? <Timeline events={ev} biz={biz} /> : <p className="mute">Waiting for the managed coding agent to start…</p>}
      <Attempts c={c} />
    </>
  );
}

const SUP_NODES = [["coverage", "Coverage Rules"], ["evidence", "Evidence"], ["critic", "Packet Critic"], ["review", "Coordinator"], ["cosign", "Clinician co-sign"]];

export function LaneSup({ c, detail, events, biz, onChange }) {
  const ev = events.filter((e) => e.stage === "sup");
  const seen = new Set(ev.map((e) => e.node));
  const waiting = c.status === "AWAITING_COORDINATOR" ? "review" : c.status === "AWAITING_COSIGN" ? "cosign" : null;
  const lastCritic = [...ev].reverse().find((e) => e.node === "critic");
  // after a refine/return: the agents are re-working; say so instead of looking idle or waiting on the coordinator
  const lastHuman = [...ev].reverse().find((e) => e.kind === "review" && /refine|return/i.test(e.summary || ""));
  const working = c.status === "BUILDING" && lastHuman;
  const since = working ? ev.filter((e) => e.seq > lastHuman.seq) : [];
  const step = since.length ? since[since.length - 1].node : "evidence";
  return (
    <>
      <div className="banner s-b">🧭 Supervised · human in the loop <span className="sp" />
        {(c.escalation_path || [])[0] === "auto" && <Pill c="p-warn">carried context from Automated</Pill>}</div>
      <div className="graph">{SUP_NODES.map(([k, t]) => (
        <div key={k} className={`node ${waiting === k ? "wait" : working && k === step ? "run" : seen.has(k) ? "done" : ""}`}><b>{t}</b>
          <small>{waiting === k ? "waiting on you" : working && k === step ? "re-working…" : k === "critic" && lastCritic ? plain(lastCritic.summary, biz).slice(0, 48) : seen.has(k) ? "done" : "next"}</small></div>))}</div>
      {working && <div className="card flat mt8 reworking"><span className="dots"><i /><i /><i /></span>
        <span><b>{lastHuman.summary}</b> · agents are re-checking {/\(([^)]+)\)/.exec(lastHuman.summary)?.[1] || "the packet"}
        ({since.length ? `now: ${since[since.length - 1].node}` : "starting"}). Review options return when the packet is re-graded, usually 1–2 minutes.</span></div>}
      {detail.tasks.some((t) => t.kind === "approve" && t.state === "open") ? <PacketReview c={c} mode="review" onChange={onChange} live={ev.length} />
        : detail.tasks.some((t) => t.kind === "cosign" && t.state === "open") ? <PacketReview c={c} mode="cosign" onChange={onChange} live={ev.length} />
        : seen.has("critic") ? <PacketReview c={c} mode="view" live={ev.length} /> : null}
      <div className="card flat mt14"><h3>Supervised steps</h3><Timeline events={ev} biz={biz} /></div>
      <Attempts c={c} />
    </>
  );
}

export function LaneInt({ c, detail, events, biz, tech, onChange }) {
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [ans, setAns] = useState({ item_id: "", answer: "", source_doc: "" });
  const [rel, setRel] = useState(null);
  const [big, setBig] = useState(false);
  const [more, setMore] = useState("");   // "form" | "packet" | "" : secondary panels, collapsed by default
  const [rd, setRd] = useState(null);      // live readiness from the hub (same gate as release)
  const [showRd, setShowRd] = useState(false);
  const [doc, setDoc] = useState(null);    // source drawer
  const [pending, setPending] = useState(null);   // { text, t0, n } : the question shown before the reply lands
  const chat = events.filter((e) => e.stage === "int" && e.node === "chat");
  const handoff = [...events].reverse().find((e) => e.stage === "int" && e.node === "takeover");
  const seedT0 = !chat.length && c.status === "INTERACTIVE" && handoff ? new Date(handoff.ts).getTime() : null;
  const recorded = events.filter((e) => e.stage === "int" && e.node === "answer");
  const gaps = Object.entries(rd?.gaps || c.context?.gate?.structural_gaps || {}).filter(([, v]) => (v || []).length);
  const errText = (e) => { const m = String(e).match(/"detail":"([^"]+)"/); return m ? m[1] : String(e); };
  const check = () => api(`/api/cases/${c.case_id}/readiness`).then(setRd).catch(() => {});
  useEffect(() => { check(); }, [c.case_id, recorded.length, chat.length]); // eslint-disable-line react-hooks/exhaustive-deps
  // a grade runs on the server: while it does, poll so the result shows up even after leaving and coming back
  useEffect(() => { if (!rd?.grading) return; const t = setInterval(() => { check(); onChange(); }, 4000); return () => clearInterval(t); },
    [rd?.grading, c.case_id]); // eslint-disable-line react-hooks/exhaustive-deps
  const send = () => { if (!msg || busy) return; const text = msg; setBusy("chat"); setErr(""); setMsg("");
    setPending({ text, t0: Date.now(), n: chat.length });
    post(`/api/cases/${c.case_id}/chat`, { message: text }).then(() => onChange())
      .catch((e) => { setErr(errText(e)); setMsg(text); setPending(null); }).finally(() => setBusy("")); };
  // drop the placeholder once the recorded turn arrives in the event stream
  useEffect(() => { if (pending && chat.length > pending.n) setPending(null); }, [chat.length]); // eslint-disable-line react-hooks/exhaustive-deps
  const record = () => { setBusy("ans"); setErr("");
    post(`/api/cases/${c.case_id}/chat`, { answer: ans }).then(() => { setAns({ item_id: "", answer: "", source_doc: "" }); onChange(); check(); })
      .catch((e) => setErr(errText(e))).finally(() => setBusy("")); };
  const pkey = (p) => `${p.type}|${p.item_id}|${p.source_doc}`;
  const apply = (p) => { setBusy(`p-${pkey(p)}`); setErr("");
    return post(`/api/cases/${c.case_id}/apply`, { proposal: p }).then((r) => { setRd((x) => ({ ...(x || {}), ...r })); onChange(); })
      .catch((e) => setErr(errText(e))).finally(() => setBusy("")); };
  // live: a proposal is applied when the item now cites that source (and, for attachments, the file is on the order)
  const isApplied = (p) => { const it = (rd?.items || []).find((i) => i.item_id === p.item_id);
    if (!it || it.source_doc !== p.source_doc) return false;
    if (p.type === "attach_document") return (rd.attached_to_order || []).includes(p.source_doc);
    return !p.answer || String(it.answer ?? "") === String(p.answer); };   // re-recorded answers must match the new text
  const regrade = () => { setBusy("grade"); setErr("");
    post(`/api/cases/${c.case_id}/regrade`).then((r) => { setRd(r); setShowRd(true); }).catch((e) => setErr(errText(e))).finally(() => setBusy("")); };
  const pending_grade = rd && rd.ready && rd.readiness == null;
  // one request for the whole list: the hub applies attachments first and refreshes readiness once
  const applyAll = (ps) => { const todo = (ps || []).filter((x) => x.source_ok && !isApplied(x)); if (!todo.length) return;
    setBusy("all"); setErr("");
    return post(`/api/cases/${c.case_id}/apply-all`, { proposals: todo }).then((r) => {
      setRd((x) => ({ ...(x || {}), ...r })); setShowRd(true); onChange();
      const bad = (r.results || []).filter((x) => !x.ok);
      if (bad.length) setErr(bad.map((x) => `${x.proposal.item_id}: ${x.error}`).join("; "));
    }).catch((e) => setErr(errText(e))).finally(() => setBusy("")); };
  const signoff = () => { setBusy("sign"); setErr("");
    post(`/api/cases/${c.case_id}/sign-off`).then((r) => { setRel(r); onChange(); check(); }).catch((e) => setErr(String(e))).finally(() => setBusy("")); };
  const active = c.status === "INTERACTIVE";
  const input = (
    <div className="inp"><input value={msg} disabled={!active} onChange={(e) => setMsg(e.target.value)} onKeyDown={(e) => e.key === "Enter" && send()}
      placeholder={active ? "Ask about evidence, policy or the payer data…" : "Session closed"} /><button className="btn pri" disabled={!active || !!busy || !msg} onClick={send}>{busy === "chat" ? "…" : "Send"}</button></div>);
  return (
    <>
      <div className="banner i-b">💬 Interactive · human-led <span className="sp" />{tech && <Pill c="p-mute">Cortex Agents thread · {c.run_id}</Pill>}</div>
      <div className="card flat int-status">
        {rd ? <Pill c={!active && DONE_OK.has(c.status) ? "p-ok" : pending_grade ? "p-info" : rd.ready ? "p-ok" : "p-warn"}>
          {!active && DONE_OK.has(c.status) ? "✓ Released" : pending_grade ? "No gaps · grade pending" : rd.ready ? "✓ Ready for release" : "Not ready"}</Pill>
          : <span className="mute xs">Checking…</span>}
        {!rd?.ready && gaps.map(([k, v]) => <Pill key={k} c="p-warn">{GAP_LABEL[k] || k.replace(/_/g, " ")}: {v.join(", ")}</Pill>)}
        <span className="mute xs">Readiness <b>{!rd ? "—" : rd.readiness == null ? (rd.stale_grade ? "not graded since your changes" : "not graded yet") : Number(rd.readiness).toFixed(2)}</b></span>
        {recorded.length > 0 && <span className="mute xs">{recorded.length} added this session</span>}
        <span className="sp" />
        <button className="btn sm" onClick={() => { check(); setShowRd(!showRd); }}>{showRd ? "Hide check" : "Check readiness"}</button>
        {active && (rd?.readiness == null || rd?.grading) && <button className={`btn sm ${pending_grade ? "pri" : ""}`} disabled={!!busy || rd?.grading} onClick={regrade}
          title="Run the packet critic on the current packet without releasing (about 30-60 s). Runs on the server, so you can leave this case.">
          {rd?.grading || busy === "grade" ? <><span className="dots" /> Grading… (you can leave this case)</> : "Grade now"}</button>}
        {rd?.grade_error && <span className="t-warn xs">Grade failed: {rd.grade_error}</span>}
        <button className="btn sm" onClick={() => setMore(more === "form" ? "" : "form")}>{more === "form" ? "Hide" : "Enter answer manually"}</button>
        <button className="btn sm" onClick={() => setMore(more === "packet" ? "" : "packet")}>{more === "packet" ? "Hide packet" : "View packet"}</button>
        {active ? <button className={`btn ${rd?.ready ? "pri" : ""}`} disabled={!!busy || rd?.grading} onClick={signoff}>{busy === "sign" ? "Running gate…" : "Sign off → release gate"}</button>
          : <Pill c={DONE_OK.has(c.status) ? "p-ok" : "p-mute"}>{OUTCOME[c.status] || `Session closed · ${c.status}`}{c.payer_ref ? ` · ${c.payer_ref}` : ""}</Pill>}
      </div>
      {showRd && rd && <div className={`card flat mt8 rd ${rd.ready ? "ok" : ""}`}>
        <div className="row"><b>{rd.verdict}</b><span className="sp" /><span className="mute xs">Same gate as the release check · {rd.note}</span></div>
        {!rd.ready && (rd.proposals || []).length > 0 && <>
          <div className="row mt8"><span className="mute xs">Changes that close the remaining gaps</span><span className="sp" />
            <button className="btn pri sm" disabled={!active || !!busy} onClick={() => applyAll(rd.proposals)}>{busy === "all" ? "Applying all…" : "Apply all"}</button></div>
          {rd.proposals.map((p) => <Proposal key={pkey(p)} p={p} done={isApplied(p)} disabled={!active || !!busy} busy={busy === `p-${pkey(p)}`}
            onApply={() => apply(p)} onView={() => setDoc(p.source_doc)} />)}</>}
        {!rd.ready && !(rd.proposals || []).length && <div className="mute xs mt8">{(rd.critic_unmet || []).length
          ? "The critic's unmet criteria are listed above. Ask the agent to fix them; it will propose corrected answers."
          : "No automatic fix found. Ask the agent which source closes each gap."}</div>}
      </div>}
      {doc && <SourceDrawer caseId={c.case_id} docId={doc} onClose={() => setDoc(null)} />}
      {rel && !rel.released && <div className="err mt8">Held: {(rel.reason || []).map((r) => r.detail).join("; ")}</div>}
      {err && <div className="err mt8">{err}</div>}
      {more === "form" && <div className="card flat mt8"><h3>Record an answer (chart source required)</h3>
        <div className="ansrow">
          <input placeholder="item (q2)" value={ans.item_id} onChange={(e) => setAns({ ...ans, item_id: e.target.value })} />
          <input placeholder="answer (blank = keep current)" value={ans.answer} onChange={(e) => setAns({ ...ans, answer: e.target.value })} />
          <input placeholder="source (N-0105)" value={ans.source_doc} onChange={(e) => setAns({ ...ans, source_doc: e.target.value })} />
          <button className="btn" disabled={!active || !!busy || !ans.item_id || !ans.source_doc} onClick={() => record()}>Save</button></div>
        {recorded.length > 0 && <ul className="rec mt8">{recorded.map((e) => <li key={e.event_id}><span>{plain(e.summary, biz)}</span><span className="who-s">{e.actor}</span></li>)}</ul>}</div>}
      {more === "packet" && <PacketReview c={c} mode="view" live={chat.length} />}
      <div className="card flat mt8 int-main"><div className="row"><h3>Conversation with the PA coordinator agent</h3><span className="sp" />
        <button className="btn sm" onClick={() => setBig(true)} title="Open the full conversation">⤢ Expand</button></div>
        <Thread chat={chat} tech={tech} full active={active} busy={busy} onApply={apply} onApplyAll={applyAll} isApplied={isApplied} onView={setDoc} pkey={pkey} live={rd} pending={pending} seedT0={seedT0} onGrade={regrade} onSignoff={signoff} />
        {input}
      </div>
      {big && <div className="modal-bg" onClick={() => setBig(false)}>
        <div className="modal int-modal" role="dialog" aria-label="Conversation with the PA coordinator agent" onClick={(e) => e.stopPropagation()}>
          <div className="row"><h3>Conversation with the PA coordinator agent · {c.case_id}</h3><span className="sp" />
            <button className="btn sm" onClick={() => setBig(false)}>✕ Close</button></div>
          <Thread chat={chat} tech={tech} full active={active} busy={busy} onApply={apply} onApplyAll={applyAll} isApplied={isApplied} onView={setDoc} pkey={pkey} live={rd} pending={pending} seedT0={seedT0} onGrade={regrade} onSignoff={signoff} onEsc={() => setBig(false)} />
          {input}
        </div></div>}
      <Attempts c={c} />
    </>
  );
}

const GAP_LABEL = { uncited: "Uncited answers", unanswered: "Unanswered questions", payer_hard_fails: "Payer hard fails",
  attachments_missing: "Missing attachments" };
const DONE_OK = new Set(["RELEASING", "SUBMITTED", "PENDED", "APPROVED", "DENIED"]);
const OUTCOME = { RELEASING: "Released · queued to payer", SUBMITTED: "Released · submitted to payer", PENDED: "Released · payer pended",
  APPROVED: "Released · approved", DENIED: "Released · denied", CANCELLED: "Cancelled" };

// The chat thread. Bubbles use msg-u / msg-a (a bare .b class collides with the global button style).
// The card shows a shortened reply; full (the expanded view) shows the whole reply.
const SHORT = 600;
function Thread({ chat, tech, full, onEsc, active, busy, onApply, onApplyAll, isApplied, onView, pkey, live, pending, seedT0, onGrade, onSignoff }) {
  const end = useRef(null);
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [chat.length, !!pending]);
  useEffect(() => {
    if (!onEsc) return undefined;
    const k = (e) => e.key === "Escape" && onEsc();
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  }, [onEsc]);
  return (
    <div className={`chat ${full ? "full" : ""}`}>{chat.map((e) => {
      const seeded = e.actor === "system";
      const text = e.why || "…";
      const cut = !full && text.length > SHORT;
      return (
        <React.Fragment key={e.event_id}>
          {seeded ? <div className="handoff-note">Handed to Interactive · the agent was given everything earlier lanes did</div>
            : <div className="msg-u"><span className="who">{e.actor === "demo-bot" ? "Coordinator (demo)" : e.actor}</span>{e.summary}</div>}
          <div className="msg-a"><span className="who">Coordinator agent{e.tool ? ` · ${e.tool}` : ""}{tech && e.duration_ms ? ` · ${ms(e.duration_ms)}` : ""}</span>
            <Md text={cut ? text.slice(0, SHORT).replace(/\s+\S*$/, "") + " …" : text} />
            {cut && <span className="mute xs">Shortened · open Expand for the full reply</span>}
            {(e.context?.proposals || []).length > 1 && onApplyAll && !e.context.proposals.every((p) => isApplied(p)) &&
              <div className="row mt8"><span className="mute xs">{e.context.proposals.length} changes proposed</span><span className="sp" />
                <button className="btn sm" disabled={!active || !!busy} onClick={() => onApplyAll(e.context.proposals)}>{busy === "all" ? "Applying all…" : "Apply all"}</button></div>}
            {(e.context?.proposals || []).map((p, j) => <Proposal key={j} p={p} done={isApplied && isApplied(p)}
              disabled={!active || !!busy} busy={pkey && busy === `p-${pkey(p)}`} onApply={() => onApply && onApply(p)} onView={() => onView && onView(p.source_doc)} />)}
            {/* one verdict only: the live check, under the latest reply (per-reply snapshots went stale after Apply) */}
            {live && e === chat[chat.length - 1] && !seeded &&
              <div className={`verdict ${live.ready ? "ok" : ""}`}>Hub check now: {live.verdict || (live.ready ? "Ready for release" : "Not ready")}
                {/* act where the answer is: no scrolling back up to the status bar */}
                {active && live.ready && (onGrade || onSignoff) && <div className="row gap mt8">
                  {onGrade && (live.readiness == null || live.grading) && <button className="btn sm pri" disabled={!!busy || live.grading} onClick={onGrade}>
                    {live.grading || busy === "grade" ? <><span className="dots" /> Grading…</> : "Grade now"}</button>}
                  {onSignoff && <button className={`btn sm ${live.readiness != null && !live.grading ? "pri" : ""}`} disabled={!!busy || live.grading} onClick={onSignoff}>
                    {busy === "sign" ? "Running gate…" : "Sign off → release gate"}</button>}</div>}</div>}</div>
        </React.Fragment>);
    })}
      {pending && <><div className="msg-u"><span className="who">You</span>{pending.text}</div><Working t0={pending.t0} /></>}
      {!chat.length && !pending && (seedT0 ? <Working t0={seedT0} seed />
        : <p className="mute">The thread opens with everything the earlier lanes did.</p>)}
      <div ref={end} /></div>
  );
}

// A write the agent proposed. Applying it records the answer under the person's name; nothing is written until then.
function Proposal({ p, done, disabled, busy, onApply, onView }) {
  const attach = p.type === "attach_document";
  return (
    <div className={`prop ${done ? "done" : ""}`}>
      <div><b>{attach ? "Attach document" : "Record answer"}</b>{p.by === "hub" && <span className="mute xs"> · found by the hub</span>} · <b>{p.item_id}</b>
        {attach ? <> ← <span className="cite">{p.title || p.source_doc.split("/").pop()}</span></>
          : <>{p.answer ? <> = “{p.answer}”</> : null} citing <span className="cite">{p.source_doc}</span></>}
        {p.why && <div className="mute xs">{p.why}</div>}
        {!p.source_ok && <div className="err xs">{p.source_doc} is not a note for this patient, an attachment on this order, or a file in the chart folder</div>}</div>
      <div className="row gap">
        <button className="btn sm" onClick={onView} title="Open the document">View</button>
        {done ? <Pill c="p-ok">applied</Pill>
          : <button className="btn pri sm" disabled={disabled || !p.source_ok} onClick={onApply}>{busy ? "Applying…" : "Apply"}</button>}</div>
    </div>);
}

// What the hub is doing while the agent works. The phases follow lane_int.chat; timings are approximate.
const PHASES = [[0, "Refreshing the live case state"], [3, "Coordinator agent is reading the chart and policy"],
  [15, "Agent is still working (chart searches can take 20-40 s)"], [35, "Checking proposed changes against the chart"]];
const SEED_PHASES = [[0, "Handing over everything the earlier lanes did"], [5, "Coordinator agent is reviewing the case and chart"],
  [20, "Agent is still reviewing (the first summary takes about 30 s)"]];
export function Working({ t0, seed, who = "Coordinator agent", phases }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 500); return () => clearInterval(t); }, []);
  const s = Math.max(0, Math.floor((now - t0) / 1000));
  const label = [...(phases || (seed ? SEED_PHASES : PHASES))].reverse().find(([at]) => s >= at)[1];
  return <div className="msg-a working"><span className="who">{who}</span>
    <span className="dots"><i /><i /><i /></span> {label}… <span className="mute xs">{s}s</span></div>;
}

// Minimal markdown: paragraphs, "- " bullets, **bold**. Builds React elements only (no HTML injection).
export function Md({ text }) {
  const bold = (s, k) => s.split(/(\*\*[^*]+\*\*)/g).map((p, i) => (p.startsWith("**") && p.endsWith("**") && p.length > 4
    ? <b key={`${k}-${i}`}>{p.slice(2, -2)}</b> : p));
  const out = [];
  let list = [];
  const flush = (k) => { if (list.length) { out.push(<ul key={`u${k}`}>{list}</ul>); list = []; } };
  String(text).split("\n").forEach((line, i) => {
    const t = line.trim();
    const b = t.match(/^[-*•]\s+(.*)/);
    if (b) { list.push(<li key={i}>{bold(b[1], i)}</li>); return; }
    flush(i);
    if (t) out.push(<p key={i}>{bold(t.replace(/^#+\s*/, ""), i)}</p>);
  });
  flush("end");
  return <div className="md">{out}</div>;
}
