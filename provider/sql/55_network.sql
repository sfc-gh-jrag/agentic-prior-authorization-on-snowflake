-- pa-hub-api egress + placeholder link secret. Rendered by install.sh; re-run after the payer's
-- ingress URL is known (the egress list then includes it). Postgres networking: lib/pg.py.
USE ROLE ACCOUNTADMIN;
-- Egress: this side's Postgres, the payer PAS gateway ingress, the payer account host (key-pair token
-- exchange) and this account's own host (Cortex Agent / coding-agent REST).
CREATE NETWORK RULE IF NOT EXISTS <% PA_DB %>.APP.PA_PROVIDER_EGRESS MODE = EGRESS TYPE = HOST_PORT
  VALUE_LIST = (<% EGRESS_HOSTS %>) COMMENT = 'pa-hub-api egress: SPG, payer PAS gateway, Snowflake REST';
ALTER NETWORK RULE <% PA_DB %>.APP.PA_PROVIDER_EGRESS SET VALUE_LIST = (<% EGRESS_HOSTS %>);
CREATE EXTERNAL ACCESS INTEGRATION IF NOT EXISTS <% PA_EAI %> ALLOWED_NETWORK_RULES = (<% PA_DB %>.APP.PA_PROVIDER_EGRESS)
  ENABLED = TRUE COMMENT = 'pa-hub-api egress to SPG and payer PAS gateway';
GRANT USAGE ON INTEGRATION <% PA_EAI %> TO ROLE <% PA_ADMIN_ROLE %>;

USE ROLE <% PA_ADMIN_ROLE %>;
USE SCHEMA <% PA_DB %>.APP;
CREATE IMAGE REPOSITORY IF NOT EXISTS IMAGES;
-- Replaced with the real key by the link step; the service needs the secret to exist at create time.
CREATE SECRET IF NOT EXISTS PAYER_KEY TYPE = GENERIC_STRING SECRET_STRING = 'pending-link'
  COMMENT = 'RSA key for payer user PA_PROVIDER_CALLER (written by install.sh link)';
