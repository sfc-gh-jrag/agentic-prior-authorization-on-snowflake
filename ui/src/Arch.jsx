// Reference architecture, one per app: this side's account in full, the cross-account contracts in the middle, and the
// counterpart's account collapsed (click to expand). Icons are official Snowflake brand icons (public/icons).
// Source of truth for the content: docs/ARCHITECTURE.md and the service docstrings.

// Long identifiers (CHART_EVIDENCE_SEARCH) may wrap only after an underscore or dot, never mid-word.
const brk = (s) => String(s).split(/(?<=[_.])/).flatMap((p, i) => (i ? [<wbr key={i} />, p] : [p]));
const N = ({ icon, t, d, sor, pg, me, rule, ai }) => (
  <div className={`an ${sor ? "sor" : ""} ${pg ? "pg" : ""} ${me ? "me" : ""} ${rule ? "rule" : ""} ${ai ? "ai" : ""}`}>
    <img src={`/icons/${icon}.png`} alt="" />
    <div><b>{t}</b><small>{brk(d)}</small></div>
  </div>
);
const D = ({ n, t }) => (<div className="ad"><span className="num">{n}</span>{t}</div>);
const X = ({ t }) => (<div className="aexit">↳ {t}</div>);

function Provider({ me }) {
  return (<>
    <N icon="patient_data" t="EHR · CRD + DTR done upstream" d="POST /pas/requests: FHIR bundle (ServiceRequest · coverage-information · QuestionnaireResponse · DocumentReference)" />
    <D n="1" t="Intake ↓" />
    <N icon="table_main" t="CLINICAL.PA_REQUEST → INGEST_PA_REQUEST" d="request of record → ORDER_REQUEST · QUESTIONNAIRE_RESPONSE · DOCUMENT_ATTACHMENT · @CHART_DOCS" sor />
    <D n="2" t="Pre-route ↓" />
    <N icon="secure_data" t="CRD result + pre-submission validation" d="V_PRESUBMISSION_FINDINGS over the payer's PA_VBC share: coverage · network · dx · benefit · frequency · duplicate auth" rule />
    <X t="CRD no-auth → No PA required, released to scheduling" />
    <X t="Hard FAIL → Fix before submit, nothing sent to the payer" />
    <D n="3" t="Triage ↓" />
    <div className="fork">
      <N icon="task" t="Deterministic gate" d="required docs on file · questionnaire-only · answered · cited · not urgent" rule />
      <N icon="snowflake_cortex" t="snowflake-decision" d="AI Gateway REST · ~0.5 s · confirming signal only" ai />
    </div>
    <X t="Required document not in the chart → Interactive (rule decides, no model vote)" />
    <D n="4" t="Lane ↓ · escalates Automated → Supervised → Interactive, context carried" />
    <div className="fork3">
      <N icon="user_composed" t="Automated" d="Managed CoCo + skill pa_automated_packet v3 · no human" ai />
      <N icon="users_composed" t="Supervised" d="LangGraph + PostgresSaver · coordinator refine / approve · clinician co-sign" ai />
      <N icon="web_app" t="Interactive" d="Cortex Agent thread per case · coordinator leads, agents draft" ai />
    </div>
    <div className="fork">
      <N icon="snowflake_cortex" t="Specialist Cortex Agents" d="PA_COVERAGE_RULES · PA_EVIDENCE · PA_PACKET_CRITIC (rubric r4) · PA_COORDINATOR" ai />
      <N icon="universal_search" t="Cortex Search" d="CHART_EVIDENCE_SEARCH (notes) · PA_POLICY_SEARCH (criteria)" ai />
    </div>
    <D n="5" t="Release gate ↓" />
    <N icon="task" t="AI.PA_GATE + release.py" d="every citation resolves · readiness ≥ 0.85 · human policy proven · PAS bundle validated → pa.pa_outbox" rule />
    <X t="Blocked → back to the lane with the reasons" />
    <D n="6" t="Outbox relay → payer · decision ← /pas/notify" />
    <N icon="process_general_s66" t="Response handling" d="A1 approved · A3 denied · A4 pended for info → new Supervised round, submission n+1 · status to the EHR as a FHIR Task" />
    <D n="7" t="Every step records ↓" />
    <div className="fork">
      <N icon="unistore" t="Postgres · PA_PROVIDER_PG" d="pa.pa_case · pa_event · pa_task · pa_outbox · operational truth · NOTIFY → SSE" pg />
      <N icon="table_main" t="AUDIT.EVENT_LEDGER · WORKFLOW.PA_EVENT" d="hash-chained, append-only · analytics mirror · PHI split to PA_EVENT_PAYLOAD" sor />
    </div>
    <N icon="snowpark_containers" t="SPCS · PA_HUB_API → Provider PA Hub" d="FastAPI controller · React UI · SSE /api/events" me={me} />
  </>);
}

function Payer({ me }) {
  return (<>
    <N icon="snowpark_containers" t="SPCS · PAS_GATEWAY · /fhir/Claim/$submit" d="shared token or ingress auth · embedded files → @WORKFLOW.CLAIM_DOCS · durable um.job" />
    <D n="1" t="Facts ↓" />
    <div className="fork">
      <N icon="secure_data" t="Eligibility + administrative edits" d="MEMBER · BENEFIT · POLICY_EDITS · CLAIM_HISTORY · AUTH_ON_FILE · the same six checks the provider runs" rule />
      <N icon="snowflake_cortex" t="PA_UM_CRITERIA_AGENT" d="per-criterion verdict, citation into the submission, confidence" ai />
    </div>
    <D n="2" t="Triage ↓" />
    <div className="fork">
      <N icon="task" t="Deterministic gate" d="eligible · edits pass · criteria met (or gold card) · none contradicted · policy limits · review level" rule />
      <N icon="snowflake_cortex" t="snowflake-decision" d="AI Gateway REST · confirming signal only" ai />
    </div>
    <D n="3" t="Review level ↓ · escalates Auto → Nurse → MD, context carried" />
    <div className="fork3">
      <N icon="user_composed" t="Auto (L0)" d="approves only on met / exempt criteria · pends for admin info · else stalls" ai />
      <N icon="users_composed" t="UM nurse (L1)" d="LangGraph + PostgresSaver · approve · request info · refer" ai />
      <N icon="web_app" t="Physician (L2)" d="PA_UM_REVIEWER_AGENT thread · only level that may deny or modify · peer-to-peer" ai />
    </div>
    <D n="4" t="Determination gate ↓" />
    <N icon="task" t="determination.py" d="authority · human policy · basis · within request · request-info cap · notice complete · CMS-0057-F clock" rule />
    <D n="5" t="Notice ↓" />
    <N icon="process_general_s66" t="PAS ClaimResponse → um.outbox relay" d="A1 certified · A2 modified · A3 denied · A4 pended (communicationRequest) · retried until delivered" />
    <X t="Follow-up submission (sequence n+1) re-runs review from administrative edits" />
    <D n="6" t="Every step records ↓" />
    <div className="fork">
      <N icon="unistore" t="Postgres · PA_PAYER_PG" d="um.auth_request · event · task · outbox · source of truth · NOTIFY → SSE" pg />
      <N icon="table_main" t="AUDIT.EVENT_LEDGER · WORKFLOW.UM_EVENT" d="hash-chained, append-only · analytics mirror" sor />
    </div>
    <N icon="web_app" t="Payer UM Review" d="queues · nurse and physician workspaces · SSE /api/events" me={me} />
  </>);
}

const SIDES = {
  provider: { name: "Provider account · Lakeside Health", db: "PA_PROVIDER", icon: "provider", Body: Provider,
              brief: "EHR intake → pre-route → triage → Automated / Supervised / Interactive → release gate → PAS submit" },
  payer: { name: "Payer account · Meridian Health", db: "PA_PAYER", icon: "payer", Body: Payer,
           brief: "$submit → eligibility + edits + criteria → triage → Auto / Nurse / MD → determination gate → notice" },
};

export default function Arch({ side }) {
  const own = SIDES[side] ? side : "provider", peer = own === "provider" ? "payer" : "provider";
  const O = SIDES[own], P = SIDES[peer];
  // arrows point toward the column the message goes to (own account on the left)
  const toPeer = "r", toOwn = "l";
  const xch = own === "provider" ? [
    { dir: toOwn, sh: true, t: "Secure share PA_VBC_SHARE", d: "payer → provider, row-filtered by account: eligibility · edits · accumulators · outside claims · auths on file · policy" },
    { dir: toPeer, n: "6", t: "FHIR Claim/$submit", d: "Da Vinci PAS bundle: Claim + effective answers with citations + documents embedded at the edge" },
    { dir: toOwn, n: "6", t: "/pas/notify", d: "ClaimResponse: approved · modified · denied · pended with what the plan needs" },
  ] : [
    { dir: toOwn, t: "FHIR Claim/$submit", d: "Da Vinci PAS bundle from the provider; follow-ups carry Claim.related" },
    { dir: toPeer, n: "5", t: "/pas/notify", d: "ClaimResponse to the provider: A1 · A2 · A3 · A4 (communicationRequest)" },
    { dir: toPeer, sh: true, t: "Secure share PA_VBC_SHARE", d: "payer → provider: the data behind the administrative edits, so the provider can fix issues before submitting" },
  ];
  return (
    <div className="arch">
      <div className="ah">
        <h1>{own === "provider" ? "Provider" : "Payer"} reference architecture</h1>
        <p>{own === "provider"
          ? <>The PA hub is the PAS step: it receives a PA-ready request from the EHR, routes it by deterministic checks to the
              lowest lane that can finish it, builds and gates the packet, and manages the payer&rsquo;s response. Agents draft;
              rules and people decide.</>
          : <>The UM gateway receives PAS submissions, grades every policy criterion against the submitted evidence, and routes
              each request to the lowest review level allowed to decide it. Only a physician may deny or modify, and every
              determination passes the same gate before a notice goes out.</>}</p>
        <div className="lg">
          <span><i className="k sor" />Snowflake table · system of record</span>
          <span><i className="k rule" />Deterministic check</span>
          <span><i className="k ai" />Model / agent</span>
          <span><i className="k pg" />Snowflake Postgres</span>
          <span><i className="k me" />You are here</span>
        </div>
      </div>

      <div className="acols focus">
        <section className="acct">
          <header><img src={`/icons/${O.icon}.png`} alt="" />{O.name}<small>{O.db}</small></header>
          <O.Body me />
        </section>

        <section className="xch">
          <div className="xl">Cross-account contracts</div>
          {xch.map((x) => (
            <div key={x.t} className={`xa ${x.dir} ${x.sh ? "sh" : ""}`}>
              {x.sh ? <img src="/icons/sharing.png" alt="" /> : x.n && <span className="num">{x.n}</span>}{x.t}<small>{x.d}</small>
            </div>))}
          <div className="xg"><img src="/icons/snowflake_horizon.png" alt="" />Horizon RBAC · secrets · egress network rules</div>
        </section>

        <details className="acct peer">
          <summary><img src={`/icons/${P.icon}.png`} alt="" /><span>{P.name}<small>{P.brief}</small></span><em /></summary>
          <P.Body />
        </details>
      </div>

      <div className="ans2">
        {own === "provider"
          ? <><b>Why the share matters.</b> A duplicate auth held by another organisation, or a service already paid to an
              outside practice, never appears in the provider&rsquo;s chart. Reading the payer&rsquo;s own data through{" "}
              <code>PA_VBC_SHARE</code> lets the hub stop those orders at <b>Fix before submit</b> instead of waiting for a pend.</>
          : <><b>Why share with providers.</b> The administrative edits run on data only the plan holds. Sharing it through{" "}
              <code>PA_VBC_SHARE</code>, row-filtered to each provider&rsquo;s account, lets providers fix those issues before
              submitting, so fewer requests pend for administrative reasons.</>}
      </div>
      <div className="ans2">
        <b>Where does state live?</b> Snowflake Postgres is the operational record for cases, events and tasks, and pushes live
        updates to this UI. Each event is hash-chained into the append-only <code>AUDIT.EVENT_LEDGER</code> in Snowflake and
        mirrored to <code>WORKFLOW.*_EVENT</code> for analytics; clinical and policy data stay in Snowflake tables.
      </div>
    </div>
  );
}
