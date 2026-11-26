# Troubleshooting

Start with `./install.sh doctor`. It checks everything the install needs and prints a fix line for each failure. Every install step can be resumed: fix the cause, then run `./install.sh` again.

| Symptom | Cause | Fix |
|---|---|---|
| `connection '<name>' as ACCOUNTADMIN` fails | The user can't use ACCOUNTADMIN, or the connection is broken | `snow connection test -c <name>`. Use a user granted ACCOUNTADMIN. |
| `Snowflake Postgres` check fails | Postgres isn't available in the account or region | Use an account in a region with Snowflake Postgres. |
| `Cortex model ... ` check fails | The model isn't served in your region | `ALTER ACCOUNT SET CORTEX_ENABLED_CROSS_REGION = 'ANY_REGION';`, or set `LLM_MODEL` in `pa.conf`. |
| `same organization` / `same region` check fails | A direct share needs the same org and region | Use two accounts in one org and region, or `MODE=single`. |
| `Sharing is not allowed from a provider account on BUSINESS_CRITICAL+ edition to target accounts on lower edition` | The payer account is Business Critical and the provider is a lower edition | Use accounts of the same edition, or set `ALLOW_SHARE_TO_LOWER_EDITION=1` in `pa.conf` (all data is synthetic) and run `./install.sh --from state`. |
| `Docker is not running` | Docker Desktop isn't started | `open -a Docker` (macOS), or use Codespaces. |
| `prebuilt ... not available; building from source` | The release images can't be pulled | Nothing to fix; the installer builds them locally (a few minutes). |
| A service isn't READY after 15 minutes | Container error | `SELECT SYSTEM$GET_SERVICE_LOGS('PA_PROVIDER.APP.PA_HUB_API', 0, 'api', 200);` (or `PA_PAYER.APP.PAS_GATEWAY`). Then `./install.sh --from services`. |
| `pg_error` in `SELECT PA_PROVIDER.APP.HUB_HEALTH()` | The service can't reach Postgres | Check that the instance is `READY` (`SHOW POSTGRES INSTANCES`), then re-run `./install.sh --from postgres`. |
| No ingress URL after 15 minutes | The endpoint is still provisioning, or the role lacks `BIND SERVICE ENDPOINT` | `SHOW ENDPOINTS IN SERVICE PA_PROVIDER.APP.PA_HUB_API;`, then `./install.sh --from endpoints`. |
| Cases sit at **Submitting** | The provider -> payer link failed (key pair or egress) | `./install.sh link`. The outbox error shows on the case timeline. |
| Payer decisions don't reach the provider | The payer -> provider link (key pair or egress) is broken | `./install.sh link` (new key pairs, restarts both services). |
| **Fix before submit** checks show `UNKNOWN` | The provider can't see the payer's VBC views | `./install.sh --from link` (re-mounts the share, or re-grants in single-account mode). |
| Smoke test mismatch | A model chose a different, valid path on this run | Run `./install.sh demo` again. Paths depend on model outputs, so one-off variation can happen. The Playback view on each case shows why it routed where it did. |
| The UI asks for a login again and again | You're signed in with a role that has no access | Sign in as the installing user, or `GRANT ROLE PA_PROVIDER_APP TO USER <you>`. |

## Useful SQL

```sql
SELECT PA_PROVIDER.APP.HUB_HEALTH();                       -- provider: cases, events, open tasks, relay state
SELECT PA_PAYER.APP.GATEWAY_HEALTH();                      -- payer: auth requests, jobs, open tasks
SELECT PA_PROVIDER.APP.PA_API('GET', '/api/cases', NULL);  -- the provider's case list, as the UI sees it
SELECT SYSTEM$GET_SERVICE_STATUS('PA_PROVIDER.APP.PA_HUB_API');
```

## Starting over

`./install.sh uninstall` drops every object the installer created, in dependency order, and prints the list before asking you to confirm. Nothing else in the account is touched. After that, `./install.sh` installs from scratch.
