# Customize

The solution is meant to be adapted. Each change below says which files to edit and how to apply it. To reload a side's data after editing its SQL, run `./install.sh --from payer_sql` or `./install.sh --from provider_sql`. Those steps are idempotent, and the later ones just re-check.

## Payer policy and rules (payer side)

| What | Where | Apply |
|---|---|---|
| Medical policy text and criteria (for example `CARD-05`) | `payer/sql/10_data.sql` -> `UM.MEDICAL_POLICY` | `--from payer_sql`. The policy flows to the provider through the share automatically. |
| Which CPT codes need PA, gold-card eligibility | `payer/sql/10_data.sql` -> `UM.BENEFIT` | same |
| Administrative edits (valid diagnosis prefixes, units, frequency) | `payer/sql/10_data.sql` -> `UM.POLICY_EDITS` | same. These drive the provider's **Fix before submit** checks. |
| Members, eligibility, accumulators, claims, auths on file | `payer/sql/12_vbc_data.sql` | same |
| UM routing thresholds (auto-confirm probability, nurse and MD rules) | `PA_PAYER.AI.UM_CONFIG` (seeded by `payer/sql/46_um.sql`) | `UPDATE PA_PAYER.AI.UM_CONFIG SET VALUE = PARSE_JSON('0.6') WHERE KEY = 'auto_threshold';`. Takes effect on the next case. |
| Reviewer and criteria agent instructions | `payer/sql/30_agents.sql` | `--from payer_sql` |

## Provider orders, chart and lanes (provider side)

| What | Where | Apply |
|---|---|---|
| Orders, questionnaires, coverage requirements discovery (CRD) results | `provider/sql/42_order_model.sql` | `--from provider_sql` |
| The seven demo templates (orders, notes, pre-answered questionnaire items) | `provider/sql/43_vbc_scenarios.sql`; template list in `services/pa-hub-api/demo.py` (`SCRIPT`) | SQL: `--from provider_sql`. Code: `--from images` (rebuilds with `--build-local`). |
| Patients, notes, imaging | `provider/sql/10_data.sql`; chart PDFs: `provider/docs/generate_chart_docs.py` | `--from provider_sql` |
| Packet, evidence and critic agent instructions (critic rubric) | `provider/sql/30_agents.sql` | `--from provider_sql` |
| Automated-lane skill (managed Cortex Code) | `skills/pa_automated_packet/SKILL.md` | `--from provider_sql` (uploads to `@PA_PROVIDER.AI.PA_SKILLS/.../v3/`) |
| Readiness gate (`AI.PA_GATE`) | `provider/sql/46_gate.sql` | `--from provider_sql` |

### Runtime thresholds

These are read from environment variables in the provider service:

| Variable | Default | Meaning |
|---|---|---|
| `RELEASE_THRESHOLD` | `0.85` | Gate readiness a packet needs before release |
| `TRIAGE_AUTO_THRESHOLD` | `0.50` | `snowflake-decision` p(auto) needed for the Automated lane |
| `AUTO_TIMEOUT_S` | `360` | Automated-lane time budget before escalating to Supervised |

Add them under `env:` in the `ALTER SERVICE` block of `provider/sql/60_service.sql`, then run `./install.sh --from restart`.

## Models

- `LLM_MODEL` in `pa.conf` sets the model for the Cortex Agents and the UM reviewers. Use a model your region serves, or enable cross-region inference. Apply it with `./install.sh --from state`.
- Both triage gates call `snowflake-decision` through AI Gateway (`services/*/triage.py`, `MODEL`). If it isn't reachable, the gate falls back to its deterministic rules and logs "decision model unavailable".

## Branding

- Organization names and personas are in `ui/src/App.jsx` (provider) and `ui/src/payer/PayerApp.jsx` (payer), and in the seed data (`PROVIDER_ORG` in `payer/sql/12_vbc_data.sql`).
- Logos and icons are in `ui/public/icons/`.
- UI changes need a rebuild: set `IMAGE_SOURCE=local` in `pa.conf`, then `./install.sh --from images`.

## Code changes

After editing anything under `services/` or `ui/`, set `IMAGE_SOURCE=local` and run `./install.sh --from images`. The images are rebuilt, pushed and rolled out, and the URLs don't change.

To publish your own prebuilt images, push a `v*` tag in your fork. `.github/workflows/images.yml` builds both images into your GHCR. Then point `IMAGE_REGISTRY` and `IMAGE_VERSION` at them.

## Integration seams

`services/pa-hub-api/contracts.py` defines the interfaces a health system replaces when it adopts this:

- **`PayerChannel`:** how a PAS bundle reaches the payer. The default is Da Vinci PAS `$submit` to the payer gateway; a clearinghouse or an X12 278 bridge are alternatives.
- **`StatusSink`:** how status and the auth number go back to the EHR.
- **EHR intake:** `intake.py` and `fhir_pas.parse_request`.

Each is selected by an environment variable (`PAYER_CHANNEL`, `STATUS_SINK`).
