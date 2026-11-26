# Quickstart: what `./install.sh` does

The installer runs twelve steps. Each one is idempotent and recorded in `.state/steps`, so a re-run skips finished steps and continues from the first unfinished one.

- `./install.sh steps` lists the steps.
- `./install.sh --from <step>` re-runs from a given step.

| # | Step | What happens | Objects |
|---|---|---|---|
| 1 | `doctor` | Checks the CLI, Docker, each connection as `ACCOUNTADMIN`, SPCS, Postgres, Cortex Agents and the LLM. In two-account mode it also checks that both accounts share an organization and region. | none |
| 2 | `state` | Reads each account's organization, account name, locator and Snowflake host, and writes `.state/provider.json` and `.state/payer.json`. | none |
| 3 | `payer_sql` | Creates roles, warehouse, database and schemas. Loads members, policy, benefits, claims and contracts. Creates Cortex Search, UM agents, the VBC secure views and the `PA_VBC_SHARE` share, plus the 1,000-case corpus. | `PA_PAYER`, `PA_PAYER_WH`, `PA_PAYER_ADMIN/APP`, `PA_VBC_SHARE`, `PA_PAYER_POOL` |
| 4 | `provider_sql` | Creates roles, warehouse, database and schemas. Loads the chart mirror (patients, orders, notes, imaging) and creates Cortex Search, the packet agents and critic, the readiness gate, the demo templates and reset, and the audit tables. Uploads the managed Cortex Code skill and the synthetic chart PDFs. | `PA_PROVIDER`, `PA_PROVIDER_WH`, `PA_PROVIDER_ADMIN/APP`, `PA_AGENT_RUNNER`, `PA_COCO_RUNNER`, `PA_PROVIDER_POOL` |
| 5 | `postgres` | Creates one Snowflake Postgres instance per side, reachable only from SPCS egress IPs. The admin login goes straight into the `APP.PG_CREDS` secret and is never shown. | `PA_PAYER_PG`, `PA_PROVIDER_PG`, network policies |
| 6 | `network` | Creates the egress network rule and external access integration (EAI) for each side, the image repository, and placeholder link secrets. | `*_EAI`, `APP.IMAGES` |
| 7 | `images` | Copies the released images into each account. With `IMAGE_SOURCE=local`, or if the release images aren't available, it builds them from this repo instead. | images |
| 8 | `services` | Creates the two SPCS services and their `PA_API` service functions, then waits until both are READY. | `PAS_GATEWAY`, `PA_HUB_API` |
| 9 | `endpoints` | Waits for both public URLs and adds each one to the other side's egress rule. | none |
| 10 | `link` | **Provider -> payer:** a key pair on payer service user `PA_PROVIDER_CALLER`. **Payer -> provider:** a key pair on provider service user `PA_PAYER_CALLER`. Both users are limited to SPCS egress IPs and one service role each. Then the payer VBC views are mounted on the provider: by share with two accounts, by grant with one. | caller users, `PA_VBC` |
| 11 | `restart` | Restarts both services with the final URLs and secrets. | none |
| 12 | `smoke` | Resets, runs the 7-case burst, and checks every case's provider and payer path. | none |

## Signing in

Open the URLs from the end of the install, or from `./install.sh urls`, and sign in with your Snowflake user. The installer grants `PA_PROVIDER_ADMIN` / `PA_PAYER_ADMIN` to the user who ran it. To give someone else access:

```sql
GRANT ROLE PA_PROVIDER_APP TO USER <name>;   -- provider hub
GRANT ROLE PA_PAYER_APP    TO USER <name>;   -- payer UM gateway (run in the payer account)
```

## Non-interactive installs (CI, repeat demos)

```bash
cp pa.conf.example pa.conf      # set MODE and the two connection names
./install.sh --yes
```

## Two accounts or one

| | Two accounts | One account |
|---|---|---|
| Realism | Real provider/payer separation, with a direct share filtered by `CURRENT_ACCOUNT()` | Both sides side by side |
| Payer data on the provider | `PA_VBC`, mounted from `PA_VBC_SHARE` | Grants on `PA_PAYER.VBC` views (same row filter) |
| Requirements | Same organization and region | None beyond one account |
