-- Provider Cortex Agent: the "Ask" panel in the coordinator UI.
-- Workflow nodes (Coverage Rules, Evidence, Document, Packet Critic) run inside the
-- PA_PACKET_ORCHESTRATOR automation; this agent answers free-form questions over the
-- same tools under the same least-privilege app role.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.AI;

CREATE OR REPLACE AGENT PA_COORDINATOR_AGENT
  COMMENT = 'Provider prior-auth coordinator assistant: chart evidence + approval history'
  PROFILE = '{"display_name":"PA Coordinator Assistant","color":"blue"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
instructions:
  orchestration: >
    You help a provider prior-authorization coordinator. Use chart_evidence for anything about a
    specific patient's documentation (filter by MRN when one is given). Use approvals for questions
    about historic approval, denial, touchless or turnaround rates. Never invent clinical facts.
  response: >
    Be brief. Cite note ids (e.g. N-0003) for every clinical statement. When evidence for a policy
    criterion is missing, say exactly which criterion and what document would close the gap.
  sample_questions:
    - question: "What conservative therapy is documented for MRN LH-0048213?"
    - question: "What is our approval rate for imaging requests by CPT?"
tools:
  - tool_spec:
      type: cortex_search
      name: chart_evidence
      description: Clinical notes from the provider chart (office visits, PT notes, home exercise logs).
  - tool_spec:
      type: cortex_analyst_text_to_sql
      name: approvals
      description: Twelve months of submitted prior authorizations and payer outcomes.
tool_resources:
  chart_evidence:
    search_service: <% PA_DB %>.AI.CHART_EVIDENCE_SEARCH
    id_column: NOTE_ID
    title_column: NOTE_TYPE
    max_results: 5
  approvals:
    semantic_view: <% PA_DB %>.AI.SV_PA_APPROVALS
    execution_environment:
      type: warehouse
      warehouse: <% PA_WH %>
$$;

GRANT USAGE ON AGENT PA_COORDINATOR_AGENT TO ROLE <% PA_APP_ROLE %>;

-- ============================================================
-- Specialist agents (Coverage Rules, Evidence, Packet Critic).
-- Used by all three lanes: Automated (managed CoCo + skill),
-- Supervised (LangGraph), Interactive (coordinator in thread).
-- Data mechanics stay in SQL; only judgment runs through agents.
-- ============================================================

-- Policy corpus search (Criteria Rules agent's tool)
CREATE OR REPLACE CORTEX SEARCH SERVICE PA_POLICY_SEARCH
  ON POLICY_TEXT ATTRIBUTES POLICY_ID, CPT, TITLE, VERSION
  WAREHOUSE = <% PA_WH %> TARGET_LAG = '1 day'
  COMMENT = 'Payer policy / LCD criteria for the Coverage Rules agent'
AS SELECT POLICY_ID, CPT, TITLE, VERSION,
   TITLE || ' (' || POLICY_ID || ' v' || VERSION || ', CPT ' || CPT || ')\nCriteria: ' ||
   ARRAY_TO_STRING(CRITERIA, '; ') || '\n' || COALESCE(POLICY_TEXT,'') AS POLICY_TEXT
FROM <% PA_DB %>.WORKFLOW.V_POLICY_CRITERIA;

CREATE OR REPLACE AGENT PA_COVERAGE_RULES_AGENT
  COMMENT = 'Specialist: which payer policy criteria apply to an order (Cortex Search over policy corpus)'
  PROFILE = '{"display_name":"PA Coverage Rules","color":"teal"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
orchestration:
  budget:
    seconds: 120
    tokens: 60000
instructions:
  orchestration: "Always search the policy corpus by CPT and policy id. Return only criteria found in the corpus."
  response: "Return compact JSON: {policy_id, version, criteria:[{id, text, citation}]}. Citation = POLICY_ID + version. If nothing is found return criteria: []."
tools:
  - tool_spec:
      type: cortex_search
      name: policy_search
      description: "Payer prior-auth policies and LCD-anchored criteria, keyed by POLICY_ID and CPT."
tool_resources:
  policy_search:
    search_service: <% PA_DB %>.AI.PA_POLICY_SEARCH
    max_results: 3
    title_column: TITLE
    id_column: POLICY_ID
$$;

CREATE OR REPLACE AGENT PA_EVIDENCE_AGENT
  COMMENT = 'Specialist: chart evidence with citations per PA criterion / questionnaire item'
  PROFILE = '{"display_name":"PA Evidence","color":"green"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
orchestration:
  budget:
    seconds: 180
    tokens: 80000
instructions:
  orchestration: "Search chart notes filtered by the patient MRN. Answer every requested item in one pass. Never answer from general knowledge."
  response: "Return only JSON: {mrn, items:[{id, answer, citation (NOTE_ID or null), quote (<=25 words), confidence 0-1}]}. If no supporting note exists set answer 'unknown' and citation null."
tools:
  - tool_spec:
      type: cortex_search
      name: chart_search
      description: "Clinical notes for the patient. Filter on MRN; NOTE_TYPE and CPT_CONTEXT help narrow."
tool_resources:
  chart_search:
    search_service: <% PA_DB %>.AI.CHART_EVIDENCE_SEARCH
    max_results: 8
    title_column: NOTE_TYPE
    id_column: NOTE_ID
$$;

CREATE OR REPLACE AGENT PA_PACKET_CRITIC_AGENT
  COMMENT = 'Specialist: independent readiness grading of a draft PA packet (policy criteria + cited evidence only)'
  PROFILE = '{"display_name":"PA Packet Critic","color":"red"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
orchestration:
  budget:
    seconds: 150
    tokens: 60000
instructions:
  orchestration: "You grade a draft packet you did not write. Look up the policy criteria yourself with policy_search. Be skeptical."
  response: "Return only JSON: {criteria:[{id, met true|false, citation, reason}], missing_attachments:[...], rubric_version: 'r4'}. Two kinds of criteria. (1) Clinical policy criteria: met ONLY if the draft answer has a chart citation AND you judge the cited source to support it; an 'unknown' or uncited answer is NOT met. A chart citation is either a NOTE_ID or the path of a document attached to this order (e.g. an outside pathology or biomarker report the payer requires); set citation to that NOTE_ID or path exactly as given. (2) Payer pre-submission checks from the context 'findings' list: emit one criterion per finding with id = its CHECK_ID; met = true only if RESULT is PASS, and then citation = 'finding:' + CHECK_ID; if RESULT is FAIL or WARN, met = false and citation = null. Never mark a check met without a finding row. List every required attachment that is not present in missing_attachments. Do not compute readiness; the caller does that deterministically."
tools:
  - tool_spec:
      type: cortex_search
      name: policy_search
      description: "Payer policy criteria by POLICY_ID and CPT."
tool_resources:
  policy_search:
    search_service: <% PA_DB %>.AI.PA_POLICY_SEARCH
    max_results: 3
    title_column: TITLE
    id_column: POLICY_ID
$$;

-- Deterministic readiness from the critic's per-criterion verdicts.
-- The LLM never emits the score; it cannot inflate it.
CREATE OR REPLACE FUNCTION <% PA_DB %>.AI.PA_READINESS(critic_json VARIANT)
RETURNS VARIANT
COMMENT = 'Readiness 0-1 from PA_PACKET_CRITIC criteria verdicts: share met with citations, minus 0.1 per missing required attachment. blocking=true if readiness < 0.85 or any missing attachment.'
AS
$$
  WITH m AS (
    SELECT
      COUNT(*) AS n,
      IFF(COUNT(*)=0, 0, SUM(IFF(f.value:met::boolean AND f.value:citation::STRING IS NOT NULL AND f.value:citation::STRING <> '', 1, 0)) / COUNT(*)) AS share
    FROM TABLE(FLATTEN(input => critic_json:criteria)) f
  ),
  a AS (
    SELECT ARRAY_SIZE(critic_json:missing_attachments) AS miss
  )
  SELECT OBJECT_CONSTRUCT(
    'readiness', GREATEST(0, m.share - 0.1 * IFF(a.miss IS NULL, 0, a.miss))::FLOAT,
    'criteria_total', m.n,
    'criteria_met', (m.share * m.n)::INT,
    'missing_attachments', IFF(a.miss IS NULL, 0, a.miss),
    'blocking', IFF(GREATEST(0, m.share - 0.1 * IFF(a.miss IS NULL, 0, a.miss)) < 0.85
                    OR IFF(a.miss IS NULL, 0, a.miss) > 0, TRUE, FALSE),
    'rubric_version', COALESCE(critic_json:rubric_version::STRING, 'r3')
  )::VARIANT FROM m, a
$$;

-- Least-privilege role for the managed CoCo (Automated) runner (role/user created in 00_setup by ACCOUNTADMIN).
GRANT USAGE ON DATABASE <% PA_DB %> TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON SCHEMA <% PA_DB %>.AI TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON SCHEMA <% PA_DB %>.CLINICAL TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON SCHEMA <% PA_DB %>.WORKFLOW TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON AGENT PA_COORDINATOR_AGENT TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON AGENT PA_COVERAGE_RULES_AGENT TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON AGENT PA_EVIDENCE_AGENT TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON AGENT PA_PACKET_CRITIC_AGENT TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON CORTEX SEARCH SERVICE PA_POLICY_SEARCH TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON CORTEX SEARCH SERVICE CHART_EVIDENCE_SEARCH TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON FUNCTION <% PA_DB %>.AI.PA_READINESS(VARIANT) TO ROLE PA_AGENT_RUNNER;
GRANT SELECT ON ALL TABLES IN SCHEMA <% PA_DB %>.CLINICAL TO ROLE PA_AGENT_RUNNER;
-- READ on AI.PA_SKILLS is granted in 47_skills.sql, which creates the stage.
GRANT USAGE ON WAREHOUSE <% PA_WH %> TO ROLE PA_AGENT_RUNNER;

-- App role (LangGraph Supervised + Interactive) also needs the specialists.
GRANT USAGE ON AGENT PA_COVERAGE_RULES_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON AGENT PA_EVIDENCE_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON AGENT PA_PACKET_CRITIC_AGENT TO ROLE <% PA_APP_ROLE %>;
-- MONITOR: read each specialist's observability traces (live tokens for turns managed CoCo makes)
GRANT MONITOR ON AGENT PA_COVERAGE_RULES_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT MONITOR ON AGENT PA_EVIDENCE_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT MONITOR ON AGENT PA_PACKET_CRITIC_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON CORTEX SEARCH SERVICE PA_POLICY_SEARCH TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON FUNCTION <% PA_DB %>.AI.PA_READINESS(VARIANT) TO ROLE <% PA_APP_ROLE %>;
