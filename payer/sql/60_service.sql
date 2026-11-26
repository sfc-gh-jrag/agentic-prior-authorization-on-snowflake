-- pas-gateway SPCS service + networking (payer). Image pushed by deploy to <% PA_DB %>.APP.IMAGES.
-- Networking (egress rule + EAI) and placeholder secrets are created by 55_network.sql.
USE ROLE ACCOUNTADMIN;
CREATE ROLE IF NOT EXISTS PA_PROVIDER_CALLER COMMENT = 'Provider pa-hub-api submitting PAS claims';

USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.APP;
CREATE IMAGE REPOSITORY IF NOT EXISTS IMAGES;

CREATE SERVICE IF NOT EXISTS PAS_GATEWAY
  IN COMPUTE POOL <% PA_POOL %>
  EXTERNAL_ACCESS_INTEGRATIONS = (<% PA_EAI %>)
  QUERY_WAREHOUSE = <% PA_WH %>
  MIN_INSTANCES = 1 MAX_INSTANCES = 1
  COMMENT = 'Payer UM hub: PAS endpoint, controller (Auto / UM nurse / physician), determination gate, notice outbox, UI'
  FROM SPECIFICATION $$
spec:
  containers:
  - {name: api, image: /<% PA_DB_LOWER %>/app/images/pas-gateway:<% IMAGE_TAG %>}
  endpoints:
  - {name: ui, port: 8080, public: true}
serviceRoles:
- {name: nurse, endpoints: [ui]}
- {name: caller, endpoints: [ui]}
$$;
-- ALTER keeps the ingress URL stable and applies spec/image changes (bump BUILD to re-pull)
ALTER SERVICE PAS_GATEWAY FROM SPECIFICATION $$
spec:
  containers:
  - name: api
    image: /<% PA_DB_LOWER %>/app/images/pas-gateway:<% IMAGE_TAG %>
    env:
      BUILD: "<% BUILD %>"
      PA_DB: <% PA_DB %>
      PA_WH: <% PA_WH %>
      SIDE: payer
      PA_APP_ROLE: <% PA_APP_ROLE %>
      LLM_MODEL: <% LLM_MODEL %>
      PG_HOST: <% PG_HOST %>
      PROVIDER_NOTIFY_URL: "<% PROVIDER_NOTIFY_URL %>"
      PROVIDER_ACCOUNT: "<% PROVIDER_JWT_ACCOUNT %>"
      PROVIDER_USER: PA_PAYER_CALLER
      DEMO_PERSONA: "<% DEMO_PERSONA %>"
    secrets:
    - {snowflakeSecret: <% PA_DB %>.APP.PG_CREDS, secretKeyRef: username, envVarName: PG_USER}
    - {snowflakeSecret: <% PA_DB %>.APP.PG_CREDS, secretKeyRef: password, envVarName: PG_PASSWORD}
    - {snowflakeSecret: <% PA_DB %>.APP.PROVIDER_KEY, secretKeyRef: secret_string, envVarName: PROVIDER_KEY}
    readinessProbe: {port: 8080, path: /healthz}
  endpoints:
  - {name: ui, port: 8080, public: true}
serviceRoles:
- {name: nurse, endpoints: [ui]}
- {name: caller, endpoints: [ui]}
$$;
GRANT SERVICE ROLE PAS_GATEWAY!NURSE TO ROLE <% PA_APP_ROLE %>;
GRANT SERVICE ROLE PAS_GATEWAY!CALLER TO ROLE PA_PROVIDER_CALLER;
CREATE OR REPLACE FUNCTION GATEWAY_HEALTH() RETURNS VARIANT SERVICE = PAS_GATEWAY ENDPOINT = ui AS '/fn/health';
-- install.sh drives reset / demo / smoke through this (SELECT PA_API('GET', '/api/cases', NULL)).
CREATE OR REPLACE FUNCTION PA_API(METHOD STRING, PATH STRING, BODY VARIANT) RETURNS VARIANT
  SERVICE = PAS_GATEWAY ENDPOINT = ui MAX_BATCH_ROWS = 1 AS '/fn/call';
