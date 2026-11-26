-- pa-hub-api SPCS service (networking + placeholder secrets: 55_network.sql). Image is pushed by deploy (docker build/push to <% PA_DB %>.APP.IMAGES).
-- CREATE IF NOT EXISTS keeps the ingress URL stable (the payer calls back to it); the ALTER below
-- applies spec changes and forces an image re-pull (bump BUILD).
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.APP;

-- The service owner role runs SQL as the service user; give it the app role's data access.
GRANT ROLE <% PA_APP_ROLE %> TO ROLE <% PA_ADMIN_ROLE %>;

CREATE SERVICE IF NOT EXISTS PA_HUB_API
  IN COMPUTE POOL <% PA_POOL %>
  EXTERNAL_ACCESS_INTEGRATIONS = (<% PA_EAI %>)
  QUERY_WAREHOUSE = <% PA_WH %>
  MIN_INSTANCES = 1 MAX_INSTANCES = 1
  COMMENT = 'Provider PA hub: React UI + API + SPG mirror + PAS outbox relay'
  FROM SPECIFICATION $$
spec:
  containers:
  - name: api
    image: /<% PA_DB_LOWER %>/app/images/pa-hub-api:<% IMAGE_TAG %>
  endpoints:
  - {name: ui, port: 8080, public: true}
serviceRoles:
- {name: pa_user, endpoints: [ui]}
$$;

ALTER SERVICE PA_HUB_API FROM SPECIFICATION $$
spec:
  containers:
  - name: api
    image: /<% PA_DB_LOWER %>/app/images/pa-hub-api:<% IMAGE_TAG %>
    env:
      BUILD: "<% BUILD %>"
      IMAGE_TAG: "<% IMAGE_TAG %>"
      SIDE: provider
      PA_DB: <% PA_DB %>
      PA_WH: <% PA_WH %>
      PA_APP_ROLE: <% PA_APP_ROLE %>
      ORCHESTRATOR: <% ORCHESTRATOR %>
      PG_HOST: <% PG_HOST %>
      PG_DB: postgres
      PAYER_PAS_URL: "<% PAYER_PAS_URL %>"
      PAYER_ACCOUNT: "<% PAYER_ACCOUNT %>"
      PAYER_USER: PA_PROVIDER_CALLER
      LLM_MODEL: <% LLM_MODEL %>
    secrets:
    - {snowflakeSecret: <% PA_DB %>.APP.PG_CREDS, secretKeyRef: username, envVarName: PG_USER}
    - {snowflakeSecret: <% PA_DB %>.APP.PG_CREDS, secretKeyRef: password, envVarName: PG_PASSWORD}
    - {snowflakeSecret: <% PA_DB %>.APP.PAYER_KEY, secretKeyRef: secret_string, envVarName: PAYER_KEY}
    readinessProbe: {port: 8080, path: /healthz}
  endpoints:
  - {name: ui, port: 8080, public: true}
serviceRoles:
- {name: pa_user, endpoints: [ui]}
$$;

GRANT SERVICE ROLE PA_HUB_API!PA_USER TO ROLE <% PA_APP_ROLE %>;
CREATE OR REPLACE FUNCTION HUB_HEALTH() RETURNS VARIANT SERVICE = PA_HUB_API ENDPOINT = ui AS '/fn/health';
-- install.sh drives reset / demo / smoke through this (SELECT PA_API('GET', '/api/cases', NULL)).
CREATE OR REPLACE FUNCTION PA_API(METHOD STRING, PATH STRING, BODY VARIANT) RETURNS VARIANT
  SERVICE = PA_HUB_API ENDPOINT = ui MAX_BATCH_ROWS = 1 AS '/fn/call';
