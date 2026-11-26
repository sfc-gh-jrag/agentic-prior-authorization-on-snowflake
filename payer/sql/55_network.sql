-- pas-gateway egress + placeholder link secret. Rendered by install.sh; re-run after the provider's
-- ingress URL is known (the egress list then includes it). Postgres networking: lib/pg.py.
USE ROLE ACCOUNTADMIN;
-- Egress: this side's Postgres and the provider pa-hub-api ingress (decision notices).
CREATE NETWORK RULE IF NOT EXISTS <% PA_DB %>.APP.PA_PAYER_EGRESS MODE = EGRESS TYPE = HOST_PORT
  VALUE_LIST = (<% EGRESS_HOSTS %>) COMMENT = 'pas-gateway egress: SPG and provider callback';
ALTER NETWORK RULE <% PA_DB %>.APP.PA_PAYER_EGRESS SET VALUE_LIST = (<% EGRESS_HOSTS %>);
CREATE EXTERNAL ACCESS INTEGRATION IF NOT EXISTS <% PA_EAI %> ALLOWED_NETWORK_RULES = (<% PA_DB %>.APP.PA_PAYER_EGRESS)
  ENABLED = TRUE COMMENT = 'pas-gateway egress to SPG and provider callback';
GRANT USAGE ON INTEGRATION <% PA_EAI %> TO ROLE <% PA_ADMIN_ROLE %>;

USE ROLE <% PA_ADMIN_ROLE %>;
USE SCHEMA <% PA_DB %>.APP;
CREATE IMAGE REPOSITORY IF NOT EXISTS IMAGES;
-- Replaced with the real PAT by the link step; the service needs the secret to exist at create time.
CREATE SECRET IF NOT EXISTS PROVIDER_KEY TYPE = GENERIC_STRING SECRET_STRING = 'pending-link'
  COMMENT = 'RSA key for provider user PA_PAYER_CALLER (written by install.sh link)';
