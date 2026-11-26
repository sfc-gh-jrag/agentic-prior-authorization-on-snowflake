-- Payer Cortex Agent: the "Ask" panel in the nurse reviewer UI.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.AI;

CREATE OR REPLACE AGENT PA_UM_REVIEWER_AGENT
  COMMENT = 'Payer UM nurse/medical-director assistant: medical policy + UM operations'
  PROFILE = '{"display_name":"UM Review Assistant","color":"green"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
instructions:
  orchestration: >
    You help a utilization-management nurse reviewer. Use policy for medical-necessity criteria
    (filter by POLICY_ID or CPT when known). Use um_ops for questions about auto-approval, denial,
    overturn rates and turnaround. Never decide a case; summarize criteria and evidence only.
  response: >
    Be brief. Quote the policy id and version for every criterion. Flag any criterion not clearly met.
  sample_questions:
    - question: "What are the LBP-04 criteria for lumbar MRI?"
    - question: "What is our appeal overturn rate by CPT?"
tools:
  - tool_spec:
      type: cortex_search
      name: policy
      description: Medical policy text and criteria.
  - tool_spec:
      type: cortex_analyst_text_to_sql
      name: um_ops
      description: Twelve months of UM determinations, appeals and turnaround.
tool_resources:
  policy:
    search_service: <% PA_DB %>.AI.POLICY_SEARCH
    id_column: POLICY_ID
    title_column: TITLE
    max_results: 4
  um_ops:
    semantic_view: <% PA_DB %>.AI.SV_UM_OPERATIONS
    execution_environment:
      type: warehouse
      warehouse: <% PA_WH %>
$$;

GRANT USAGE ON AGENT PA_UM_REVIEWER_AGENT TO ROLE <% PA_APP_ROLE %>;
