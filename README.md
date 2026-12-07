# Agentic Prior Authorization on Snowflake

An end-to-end prior authorization (PA) solution built entirely on Snowflake. It has two sides:

- **Provider: Lakeside Health.** A PA hub that assembles each request with AI agents, checks it against the payer's rules before submitting, and submits it as a Da Vinci PAS bundle.
- **Payer: Meridian Health.** A utilization management (UM) gateway that triages each request and decides it at auto, nurse or physician level.

The two sides are connected by a secure data share and service-to-service calls.

Each side runs as a React + FastAPI app on Snowpark Container Services, with Snowflake Postgres as its system of record. Cortex Agents, Cortex Search, managed Cortex Code and AI Gateway models do the work. All patient and member data is synthetic.

```
 Provider account (Lakeside Health)                        Payer account (Meridian Health)
 +---------------------------------------+   PAS $submit   +--------------------------------------+
 | PA hub (SPCS)    Postgres: pa.*       | --------------> | UM gateway (SPCS)   Postgres: um.*   |
 | lanes: Automated (managed Cortex Code)|                 | auto L0 -> nurse L1 -> physician L2  |
 |        Supervised (LangGraph)         | <-------------- | determination gate, notice outbox    |
 |        Interactive (Cortex Agent)     |  ClaimResponse  | criteria + reviewer Cortex Agents    |
 | readiness gate, audit hash chain      |                 |                                      |
 |        ^ pre-submission checks        |  secure share   |                                      |
 |        +------------------------------ <-------------- | PA_VBC_SHARE (row-filtered per org)  |
 +---------------------------------------+                 +--------------------------------------+
```

## Quickstart (about 30 minutes, mostly waiting)

```bash
git clone https://github.com/sfc-gh-jrag/agentic-prior-authorization-on-snowflake.git
cd agentic-prior-authorization-on-snowflake
./install.sh
```

The installer asks two questions: one account or two, and which Snowflake CLI connection to use for each side. It then:

1. checks prerequisites;
2. deploys the payer side, then the provider side;
3. creates the two Postgres instances;
4. links the accounts;
5. runs a smoke test of all seven demo paths;
6. prints the two app URLs.

If it stops, fix what it reports and run `./install.sh` again. It picks up at the step that failed.

**No local setup at all:** open the repo in **GitHub Codespaces** (Code -> Codespaces -> Create), which comes with the Snowflake CLI, Python and Docker installed. Then run `snow connection add` once per account, followed by `./install.sh`.

## What you need

| | |
|---|---|
| Snowflake | One account, or two accounts in the same organization and region. Each needs Snowpark Container Services, Snowflake Postgres and Cortex AI (Cortex Agents and the `claude-sonnet-5` model, or cross-region inference enabled). |
| Snowflake access | A user who can use the `ACCOUNTADMIN` role in each account. The installer creates its own roles, and every app object is owned by `PA_PROVIDER_ADMIN` / `PA_PAYER_ADMIN`. |
| Your machine | Snowflake CLI (`pip install snowflake-cli`), Python 3.9+, Docker. Or use Codespaces. |

Run `./install.sh doctor` to check all of this, with a fix line for anything that's missing.

## Everyday commands

| Command | What it does |
|---|---|
| `./install.sh status` | Service, compute pool and Postgres state, plus the two URLs |
| `./install.sh demo` | Reset, run the 7-case burst, and check that every case took its expected path |
| `./install.sh reset` | Clear all cases on both sides |
| `./install.sh pause` / `resume` | Suspend everything between demos so you pay for storage only, then bring it back |
| `./install.sh link` | Rotate the cross-side key pairs and restart both services |
| `./install.sh uninstall` | Drop everything the installer created and nothing else. Asks you to confirm |
| `./install.sh --dry-run` | Render all SQL into `build/` and list the objects it would create, without running anything |

**Upgrading an existing install** to a newer release: set `IMAGE_VERSION` in `pa.conf` to the new tag (for example `v1.1.0`), then run `./install.sh --from state`. New installs pick up the latest release automatically.

## The demo

In the provider app, open **Admin -> Demo mode -> Burst**, or run `./install.sh demo`. Seven orders are created at once. The table shows the path each one should take on each side:

| Order | Provider (hub) | Payer (UM) | Why |
|---|---|---|---|
| DEMO-0001 | Automated | auto approve | Questionnaire-only, every answer cited |
| DEMO-0002 | Supervised | auto approve | Needs a clinician answer |
| DEMO-0003 | Automated -> Supervised | auto approve | The critic finds a gap; a fresh intake note resolves it |
| DEMO-0004 | Fix before submit | - | The payer share shows a hard edit failure |
| DEMO-0005 | No PA required | - | Coverage requirements discovery says no auth needed |
| DEMO-0006 | Automated -> Supervised | nurse -> nurse | The payer pends for more information, and the provider answers |
| DEMO-0007 | Interactive | physician, modified | A required document is missing, so the coordinator works it with the agent |

These paths come from the data and the models, not from hardcoded routing. A demo persona clears the human review tasks so every case finishes on its own; set `DEMO_PERSONA=0` in `pa.conf` to act on them yourself.

## Docs

- **[docs/SE_DEMO_GUIDE.pdf](docs/SE_DEMO_GUIDE.pdf): how to demo this to a customer.** The story, a prep checklist, the 7 scenarios, scene-by-scene clicks and talk track with screenshots, 15/30/45-minute cuts, objection handling and troubleshooting.
- [docs/QUICKSTART.md](docs/QUICKSTART.md): a walk through the install, step by step, with what each step creates
- [docs/CUSTOMIZE.md](docs/CUSTOMIZE.md): your own policies, orders, thresholds, models and branding
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): fixes for the common errors
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the lanes, gates, outboxes and share fit together

## Notes

- This is a reference solution and demo, not a certified clinical product. All data is synthetic.
- Cost: while running, each side uses one small SPCS compute pool, one `STANDARD_M` Postgres instance and an XS warehouse that auto-suspends. AI usage is per case. The provider app's **AI usage** page shows the live credits.
- License: see [LICENSE](LICENSE).
