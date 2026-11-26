# Architecture

## Sources of truth

| Store | Holds | Notes |
|---|---|---|
| Postgres `pa.*` (`PA_PROVIDER_PG`) | `pa_case` (status, lane, `context` jsonb), `pa_event`, `pa_task`, `pa_outbox`, `pa_request`, `pa_status_out` | Operational truth. A trigger NOTIFYs `pa_events`; the hub streams that to the UI over SSE. |
| Snowflake `CLINICAL.PA_REQUEST` | raw FHIR request bundle from the EHR + normalized JSON | Request of record. `INGEST_PA_REQUEST` maps it into the clinical tables. |
| Snowflake `CLINICAL.*` | orders, notes, questionnaires, DTR answers (with `ORIGIN`), chart attachments | DTR answers are the EHR's; the hub never edits them. |
| `CLINICAL.ANSWER_OVERLAY` + `V_EFFECTIVE_RESPONSE` | agent and human answers layered over the seed | `RESET_DEMO()` truncates the overlay. |
| `WORKFLOW.PA_EVENT` | analytics mirror of `pa.pa_event` | PHI is split out to `PA_EVENT_PAYLOAD` (readable only by `PA_TECH_VIEWER`). |

## Integration contracts

The hub is the PAS step. CRD and DTR happen in the EHR; the hub receives a PA-ready request, finishes and
checks the packet, submits it, and manages the payer's response. Each seam is a contract in `contracts.py`
(`fhir_pas.py` holds the FHIR shapes):

| Seam | Contract | Reference implementation | Swap for |
|---|---|---|---|
| EHR → hub | `POST /pas/requests` (FHIR Bundle) | `ehr_mock.py` builds it from seeded orders | interface engine, SMART app, FHIR Subscription |
| chart evidence | agent tools over `CLINICAL.*` + Cortex Search | seeded notes and PDFs | your clinical data in Snowflake |
| hub → payer | `PayerChannel.submit / inquire` | `DaVinciPasChannel` (`$submit`, `$inquire`) | clearinghouse, X12 278 bridge (`PAYER_CHANNEL`) |
| hub → EHR | `StatusSink.publish` | `OutboxStatusSink`: `GET /pas/requests/{id}` + webhook (`EHR_STATUS_WEBHOOK` or `X-Callback-URL`) | EHR inbox / Task API |

**Request** (`fhir_pas.parse_request`): one `ServiceRequest`/`MedicationRequest`/`DeviceRequest` with the
CRD `coverage-information` extension (its questionnaire canonical names the policy), `Patient`, `Coverage`,
`Practitioner`, `Organization`s, the DTR `QuestionnaireResponse` (each answer's `information-origin`:
`auto`/`override`/`manual`), and `DocumentReference`s. A bundle that cannot be accepted gets a 422
`OperationOutcome` listing every problem. A request for an order with an open case refreshes its data.

**Submission** (`fhir_pas.build_claim_bundle`): a `Claim` (`use=preauthorization`) that references the EHR's
own resources, plus a `QuestionnaireResponse` of the effective answers (EHR answers keep their origin; hub
answers are `agent`/`staff` and carry the chart citation) and the documents. `validate_claim_bundle` must
pass before release; a failure blocks release with a `pas_bundle` reason.

**Response** (`fhir_pas.parse_claim_response`): a `ClaimResponse` with the PAS review action (A1 approved,
A3 denied, A4 pended), `preAuthRef`, `preAuthPeriod`, approved units, and `communicationRequest` for
pend-for-info. Status reaches the EHR through the `StatusSink` as a FHIR `Task`.

## Pend for information

1. The payer nurse picks **Pend for info**, ticks the questionnaire items to re-check and/or names a document.
   `NURSE_DECIDE(..., P_REQUESTED)` stores them; the callback is an A4 `ClaimResponse` with a `communicationRequest`.
2. The hub sets `INFO_REQUESTED`, records the round in `CaseContext.payer_rounds`, and starts a new
   Supervised thread (`sup:{case}:r{n}`) whose first evidence pass re-asks exactly the requested items.
3. The coordinator's review panel shows the payer's request on top and flags each requested item.
   Approve + co-sign releases a follow-up submission: `pas_update`, sequence n+1, `Claim.related` = the payer's claim.
4. The gateway routes a higher sequence on a `PENDED_INFO` claim to `RECEIVE_PAS_UPDATE`, which re-runs review
   from administrative edits; the nurse sees that it answers their request.

## Moving documents

Rule: **embed at the edges, store references inside.** Base64 exists only on the wire; every table, outbox row and
event holds a stage reference. Code: `services/pa-hub-api/docstore.py`, `store_documents` in `services/pas-gateway/app.py`.

| Hop | How a document travels | Checks |
| --- | --- | --- |
| EHR → hub (`POST /pas/requests`) | `DocumentReference.content.attachment` is either a stage reference (`url` = `snowflake://PA_PROVIDER.CLINICAL.CHART_DOCS/<path>`, `@PA_PROVIDER.CLINICAL.CHART_DOCS/<path>`, or a bare `<path>`) or inline `data` (base64). Inline files are written to `@CHART_DOCS/<MRN>/<request>/`. | Allow-listed stage only; file must exist (`LIST`); `size` must match if given. Inline: type in pdf/txt/png/jpeg/tiff, ≤ `MAX_DOC_BYTES` (10 MB), `hash` (base64 SHA-1, FHIR R4) must match. Any problem → 422 OperationOutcome. |
| hub → payer (outbox relay) | `docstore.hydrate` embeds each referenced file, and each chart note cited by an answer (`text/plain`), just before `PayerChannel.submit`. | Total ≤ `MAX_EMBED_BYTES` (5 MB); the rest stay references flagged `urn:pa-hub:not-embedded`. |
| payer gateway → UM | `$submit` saves embedded files to `@PA_PAYER.WORKFLOW.CLAIM_DOCS/<claim>/s<seq>/` before `RECEIVE_PAS_CLAIM` / `RECEIVE_PAS_UPDATE`; the stored bundle keeps the reference, size and hash. The nurse opens them from the review checkpoint (15-minute presigned URL, `GET /api/cases/{id}/document`). | Path must belong to the claim. |

Extensions, not built: text extraction of payer-side PDFs for the UM agents (`AI_PARSE_DOCUMENT` on `CLAIM_DOCS`),
malware scanning on intake, Da Vinci CDex for attachments requested after submission, X12 275 through a clearinghouse.

**Data sharing instead of the wire** (both sides on Snowflake): rather than embedding, the provider shares a secure view
of scoped file URLs for the documents of submitted cases; the payer reads them with `GET` through the share.

```sql
-- provider
CREATE SECURE VIEW PA_PROVIDER.SHARE.CLAIM_DOCUMENTS AS
  SELECT a.ORDER_ID, a.RELATIVE_PATH, a.DOC_TYPE,
         BUILD_SCOPED_FILE_URL(@PA_PROVIDER.CLINICAL.CHART_DOCS, a.RELATIVE_PATH) AS FILE_URL
  FROM PA_PROVIDER.CLINICAL.DOCUMENT_ATTACHMENT a
  JOIN PA_PROVIDER.CLINICAL.PA_REQUEST r ON r.ORDER_ID = a.ORDER_ID;   -- restrict to released cases in practice
CREATE SHARE PA_CLAIM_DOCS;
GRANT USAGE ON DATABASE PA_PROVIDER TO SHARE PA_CLAIM_DOCS;
GRANT USAGE ON SCHEMA PA_PROVIDER.SHARE TO SHARE PA_CLAIM_DOCS;
GRANT SELECT ON VIEW PA_PROVIDER.SHARE.CLAIM_DOCUMENTS TO SHARE PA_CLAIM_DOCS;
ALTER SHARE PA_CLAIM_DOCS ADD ACCOUNTS = <payer_account>;
```

Scoped URLs expire after 24 hours, so the payer should copy what it needs at receipt; the PAS bundle then carries the
view's key instead of `data`. This fits payer–provider pairs that already share data; the FHIR path stays the default
because it works with any payer.

## Audit trail

Every step a case takes, human or AI, can be replayed and proven unaltered (case view → **Audit replay**).

- **What each step records** (`db.emit`): who, what it decided, a plain-language *why*, citations, and the **versions**
  in force: build, model, skill, agent, rubric, policy, thresholds, human-approval policy. The full **input and output**
  is kept as the payload:
  - triage: the facts, the six checks, and the exact `snowflake-decision` request and response;
  - agents: prompt, answer and the agent's tool calls;
  - CoCo: request, each tool's input and result, and the final output;
  - release gate: every check, the critic's per-criterion verdicts, and the approvals present. It also explains criteria
    that were unmet but not blocking.
- **Frozen submission**: the "queued for payer" step stores the exact PAS bundle, its SHA-256, every answer as sent, and
  a size + md5 fingerprint of each document on the stage. Later chart edits can't change what a reviewer sees.
- **Hash chain**: each event's canonical record (including its payload hash and `prev_hash`) is SHA-256 hashed. The
  first event links to 64 zeros.
- **Append-only ledger** (`49_audit.sql`): `AUDIT.EVENT_LEDGER` holds the record text, hash, link and exact payload
  text.
  - The app role can only `INSERT` and `SELECT`, and `RESET_DEMO` never touches it.
  - Payload text is PHI: readable by the app and `PA_TECH_VIEWER`.
- **Verification**:
  - `audit.verify` (`GET /api/cases/{id}/audit`) recomputes every hash and link from the ledger and cross-checks the
    hub's own log. It reports edits, deletions, gaps and drift.
  - `AUDIT.V_LEDGER_BREAKS` does the same in SQL, independent of the app.
  - `GET /api/cases/{id}/audit/export` gives auditors a self-contained JSON they can re-verify with any SHA-256 tool.
- Cases recorded before the ledger existed show as **Not chained** rather than broken.

Production extensions, not built: a single signed chain across cases (or periodic anchoring of each case's head hash in
an external store), and an account-level protected backup of the `AUDIT` schema.

## Controller and lanes

`controller.submit_order` triages the order (`triage.py`: snowflake-decision via the Cortex REST
endpoint, falling back to deterministic rules) and picks a lane. `force_lane` overrides it for
demos.

- **Automated**: managed CoCo (`coding_agent.stream`) loads `@AI.PA_SKILLS/pa_automated_packet/<ver>`.
  The skill calls the specialists and `AI.PA_GATE`. A run that stalls or is not ready writes no
  answers and escalates to Supervised.
- **Supervised**: a LangGraph graph checkpointed with `PostgresSaver`. Side effects (tasks,
  events) run in the `ask_*` nodes before each `interrupt()`, so a resume never repeats them.
  Humans refine, approve and co-sign.
- **Interactive**: a Cortex Agent conversation per case (`ConversationsResource`). The
  coordinator chats with the agents; sourced answers come back with their citations.

Specialists are `AI.PA_COVERAGE_RULES_AGENT`, `PA_EVIDENCE_AGENT`, `PA_PACKET_CRITIC_AGENT` and
`PA_COORDINATOR_AGENT`, called through `AgentResponseView.from_stream(client.agent.stream_data(...))`.
Evidence answers are persisted only at confidence ≥ 0.7 (`steps.MIN_ANSWER_CONFIDENCE`).

## The gate

`AI.PA_GATE(critic, V_GATE_INPUT)` is deterministic. The critic LLM lists findings (rubric r3)
but never scores readiness. The gate:

1. requires every required question to have an effective answer;
2. requires every citation to resolve to a `CLINICAL_NOTE` for the patient's MRN, or to an
   attachment on the order;
3. computes readiness and passes at ≥ 0.85.

## Release

`release.py` builds and validates the PAS bundle, inserts the `pa.pa_outbox` row (one per submission
sequence), then sets the status to `RELEASING`. A second release returns `already_released` unless the payer
has asked for information since the last submission. The relay sends through the `PayerChannel`; the
payer's `ClaimResponse` comes back on `/pas/notify`.

## Reset and demo

The hub's **Admin → Reset** (`POST /api/admin/reset`) is the complete reset: `WORKFLOW.RESET_DEMO()`,
`pa.reset_demo()`, LangGraph checkpoints, Interactive agent threads, and the payer's `/admin/reset`.
`./install.sh reset` calls the same endpoint through the `PA_API` service function, so no browser login or
Postgres access is needed. Demo mode (`demo.py`) clones the seeded demo orders (`CLONE_DEMO_ORDER`) and posts
each one through intake as the FHIR request the mock EHR would send. `./install.sh demo` (`lib/pa.py smoke`) checks that each case takes its expected path on both sides.

## Metrics

`metrics.py` counts human touches only from human actors (agent and system events are
excluded). A case counts as "clean" when it reaches `RELEASING` or later without a human touch.
