-- Provider foundation: roles, warehouse, database, schemas.
-- Rendered by deploy/render.py; run as ACCOUNTADMIN (or a role with CREATE ROLE/DB/WAREHOUSE).
USE ROLE ACCOUNTADMIN;

CREATE ROLE IF NOT EXISTS <% PA_ADMIN_ROLE %> COMMENT = 'Owns all prior-auth provider objects';
CREATE ROLE IF NOT EXISTS <% PA_APP_ROLE %>   COMMENT = 'Runtime role for pa-hub-api, agents and the PA_PACKET_ORCHESTRATOR automation';
GRANT ROLE <% PA_APP_ROLE %> TO ROLE <% PA_ADMIN_ROLE %>;
GRANT ROLE <% PA_ADMIN_ROLE %> TO ROLE SYSADMIN;
SET me = CURRENT_USER();
GRANT ROLE <% PA_ADMIN_ROLE %> TO USER IDENTIFIER($me);

CREATE WAREHOUSE IF NOT EXISTS <% PA_WH %> WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE;
GRANT USAGE ON WAREHOUSE <% PA_WH %> TO ROLE <% PA_APP_ROLE %>;
GRANT OWNERSHIP ON WAREHOUSE <% PA_WH %> TO ROLE <% PA_ADMIN_ROLE %> COPY CURRENT GRANTS;

CREATE DATABASE IF NOT EXISTS <% PA_DB %> COMMENT = 'Prior authorization - provider (health system) side';
GRANT OWNERSHIP ON DATABASE <% PA_DB %> TO ROLE <% PA_ADMIN_ROLE %> COPY CURRENT GRANTS;

-- Account-level privileges the solution needs
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <% PA_APP_ROLE %>;
-- Live AI usage (services/*/ai_usage.py): billed credits from ACCOUNT_USAGE.CORTEX_AGENT_USAGE_HISTORY
GRANT DATABASE ROLE SNOWFLAKE.USAGE_VIEWER TO ROLE <% PA_APP_ROLE %>;
-- ... and live token counts for the Automated lane, whose agent turns are only visible in observability traces
-- (the turn is matched to its case by the order id in the prompt, so the content must be readable).
GRANT READ UNREDACTED AI OBSERVABILITY EVENTS TABLE ON ACCOUNT TO ROLE <% PA_APP_ROLE %>;
GRANT CREATE COMPUTE POOL ON ACCOUNT TO ROLE <% PA_ADMIN_ROLE %>;
GRANT CREATE INTEGRATION ON ACCOUNT TO ROLE <% PA_ADMIN_ROLE %>;
GRANT BIND SERVICE ENDPOINT ON ACCOUNT TO ROLE <% PA_ADMIN_ROLE %>;

-- Least-privilege runner for the managed CoCo (Automated) lane (ACCOUNTADMIN creates it).
CREATE ROLE IF NOT EXISTS PA_AGENT_RUNNER
  COMMENT = 'Managed CoCo Automated lane: read-only clinical data + specialist agents';
CREATE USER IF NOT EXISTS PA_COCO_RUNNER
  COMMENT = 'Service user for the managed coding agent (Automated lane)'
  DEFAULT_ROLE = PA_AGENT_RUNNER
  DEFAULT_WAREHOUSE = <% PA_WH %>;
GRANT ROLE PA_AGENT_RUNNER TO USER PA_COCO_RUNNER;
GRANT USAGE ON WAREHOUSE <% PA_WH %> TO ROLE PA_AGENT_RUNNER;
-- Technical playback mode: may read full (PHI) event payloads.
CREATE ROLE IF NOT EXISTS PA_TECH_VIEWER COMMENT = 'Reads WORKFLOW.PA_EVENT_PAYLOAD (Technical mode playback)';
GRANT ROLE PA_TECH_VIEWER TO ROLE <% PA_ADMIN_ROLE %>;

USE ROLE <% PA_ADMIN_ROLE %>;
USE DATABASE <% PA_DB %>;
CREATE SCHEMA IF NOT EXISTS CLINICAL COMMENT = 'Chart mirror: patients, orders, notes, imaging, approvals history';
CREATE SCHEMA IF NOT EXISTS AI       COMMENT = 'Cortex Search services, semantic views, Cortex Agents';
CREATE SCHEMA IF NOT EXISTS WORKFLOW COMMENT = 'Cortex Workflow automation, stages, run-step mirror';
CREATE SCHEMA IF NOT EXISTS APP      COMMENT = 'SPCS image repo, specs, services';

GRANT USAGE ON DATABASE <% PA_DB %> TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON ALL SCHEMAS IN DATABASE <% PA_DB %> TO ROLE <% PA_APP_ROLE %>;
-- Future grants need MANAGE GRANTS on some accounts; issue them as ACCOUNTADMIN.
USE ROLE ACCOUNTADMIN;
GRANT SELECT ON FUTURE TABLES IN SCHEMA <% PA_DB %>.CLINICAL TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON FUTURE VIEWS  IN SCHEMA <% PA_DB %>.CLINICAL TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT, UPDATE, DELETE ON FUTURE TABLES IN SCHEMA <% PA_DB %>.WORKFLOW TO ROLE <% PA_APP_ROLE %>;
GRANT READ ON FUTURE STAGES IN SCHEMA <% PA_DB %>.CLINICAL TO ROLE <% PA_APP_ROLE %>;
GRANT READ ON FUTURE STAGES IN SCHEMA <% PA_DB %>.WORKFLOW TO ROLE <% PA_APP_ROLE %>;
