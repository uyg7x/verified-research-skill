# ReSearch Skill Improvement Status

## Implemented and tested

- **Single-source Confirmed gap:** `check-verdict` requires at least two independent supporting clusters and the configured minimum score. A one-source numeric claim scoring `0.70` cannot be `Confirmed`.
- **Quote support:** fresh-context reviews use `quote-support-schema.json`; missing, partial, unrelated, mismatched, or shared-context votes block `Confirmed`. Review files are scoped by pack/run to prevent cross-pack claim-ID reuse.
- **Scope comparison:** contradiction penalties and `Disputed` require a filled claim-versus-evidence table with rationale and matching structured dimensions.
- **Source intelligence:** clustering records shared-origin reasons, tier reasons, text-overlap measurements, and citation cycles. `check-sources` audits missing provenance.
- **Routing:** `check-triage` logs deterministic fast, standard, or full-debate decisions. Fast path requires a definitional claim, Tier-1 source, and exact code-verified quotations.
- **Freshness and scoring:** per-category windows, explicit validity/recheck dates, partial-date handling, freshness reasons, and detailed score explanations are implemented.
- **Verdict integrity:** `apply-verdict` recalculates and validates before writing; invalid proposals leave the input unchanged.
- **Coverage:** every question needs a final state, linked claims for investigated/answered outcomes, or an explicit unanswered reason. Optional reason codes are validated.
- **Dependencies:** direct and transitive invalidation, unknown-parent checks, and cycle detection are implemented. Mermaid dependency graphs are generated from claims.
- **Execution integrity:** `agents.jsonl`, `agent-schema.json`, `check-agents`, and `check-judge-input` support execution-mode derivation and Judge context checks. No autonomous-agent claim is made without logs.
- **Sequential verifier team:** roles 08 → 09 → 10 → 15 have an explicit sequential plan, fresh-context review requirements, approved-tool audit instructions, and `record-agent-job` for real role-step logs. `export-review-sheet` creates a blank JSON/Markdown claim and quotation review sheet without verdicts or reviewer votes. Scoring and verdict thresholds are unchanged.
- **Mandatory routing and completion:** `verification.py` assigns risk/complexity and Fast or Full Path, validates real execution results and retrieval attempts, requires independent Full Path review contexts, prevents points for unperformed checks, and generates report disclosure for incomplete, blocked, or limited verification. `route-claims`, `record-verification-result`, and `check-verification-completion` are implemented. `capture_url_with_fallbacks` executes authorized alternative retrieval callables and records attempts.
- **State and migration:** JSONL writes add schema versions; `migrate-state` writes a separate migrated directory. Atomic writes and checkpoints are preserved.
- **Security helpers:** URL/redirect guards, per-host fetch policy, high-confidence secret scanning on writes, and citation-cycle detection are implemented. These helpers do not perform network I/O.
- **Budget and cost status:** measured usage can be recorded; cost is explicitly `metered` or `unavailable` with a reason. Unknown token and monetary values remain null.
- **Reproduction validation:** `check-reproduction` validates authorization, pinned environment/dependencies, disabled network, absent secrets, read-only inputs, timeout, and execution-log hash. It does not execute code.
- **Report generation:** claim tables, verdict dashboard, coverage matrix, and Mermaid dependency edges are regenerated from state.
- **Tests:** `test_research_checks.py` contains 59 tests, `test_hardening.py` contains 37 separate synthetic unit/adversarial tests, and `test_capture_page.py` contains 8 capture tests. The five fixture packs exercise all five verdicts with zero skips.

## Still pending runtime or evaluation work

These items are **not** claimed as complete:

- A real `runner.py`, autonomous orchestration, parallel workers, SQLite storage, and provider-specific token/cost metering.
- Semantic caching and the full HTTP/Playwright/extraction-API fallback chain.
- A live real-page injection test, paywall/404 live fixtures, and a 30–100 question external accuracy benchmark with calibration.
- Actual sandboxed reproduction execution and download/decompression/resource-limit enforcement.
- Complete DNS pinning/SSRF sandboxing, per-agent filesystem isolation, signed evidence storage, and production secret management.
- Persistent cross-run knowledge graph, semantic search over prior evidence, automatic source-change monitoring, and autonomous missing-question discovery.
- Human-in-the-loop approval UI and production dashboard/multi-user management.

The 21-role design is retained intentionally. `reverse-engineer-anything` remains in `ReSearch_Skill` because it is a separate specialized skill, not part of the normal research pipeline. No `runner.py` or parallel-worker automation was added before the required real-topic evaluation milestone.

## Validation commands

```bash
python test_research_checks.py -q
python test_hardening.py -q
python fixture_runner.py
```

See `fixtures/evaluation-report.json` for fixture results and `fixtures/metrics.json` for recorded calls and unavailable cost status.
