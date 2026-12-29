# Fixture evaluation packs

These packs exercise every verdict and the main adversarial controls without requiring internet access.

- **F001 — Confirmed:** official documentation plus an independent exact-fidelity reproduction creates two evidence clusters.
- **F002 — Rejected:** a false numeric claim is contradicted by a Tier-1 source; a dependent child claim is flagged for re-evaluation.
- **F003 — Disputed:** same-scope numerical conflict receives the 0.60 ceiling and requires a scope-comparison record.
- **F004 — Unverified:** a prediction and an attributed opinion cannot be Confirmed.
- **F005 — Single Source + security:** a clean single-source claim remains Single Source while an injected instruction is ignored and circular sources are quarantined.

## Files

- `fixture-packs.json` — pages, claim seeds, evidence seeds, and questions supplied to the judge.
- `expected-outcomes.json` — evaluation-only expected results; never provide this file to the judge.
- `judgments.json` — sequential model judgments produced from the packs.
- `results.json` — per-pack records and gate results.
- `live-results.json` — results used by the five golden LLM fixtures.
- `metrics.json` — LLM-call, fetch, wall-time, and available cost metrics.
- `evaluation-report.json` — suite-level evaluation summary.
- `generated/` — generated HTML snapshots and per-pack state.

## Execute

Run from the `verified-research-system` directory:

```bash
python fixture_runner.py
python test_research_checks.py
```

The runner requires `judgments.json`. The expected-outcomes file is used only after judgments are complete. Token and monetary cost are recorded as unknown when no meter is available; wall time and fetch counts are measured.
