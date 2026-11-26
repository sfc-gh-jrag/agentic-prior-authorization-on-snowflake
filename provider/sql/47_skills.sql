-- Skill stage for the managed CoCo (Automated) lane. deploy.sh PUTs skills/pa_automated_packet/SKILL.md
-- into @AI.PA_SKILLS/pa_automated_packet/v1/ after this runs. Versioned folders: bump to v2/ rather than overwrite.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.AI;

CREATE STAGE IF NOT EXISTS PA_SKILLS
  DIRECTORY = (ENABLE = TRUE)
  ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
  COMMENT = 'Versioned CoCo skills for the Automated PA lane (read-only to PA_AGENT_RUNNER)';

GRANT READ ON STAGE <% PA_DB %>.AI.PA_SKILLS TO ROLE PA_AGENT_RUNNER;
GRANT READ ON STAGE <% PA_DB %>.AI.PA_SKILLS TO ROLE <% PA_APP_ROLE %>;
