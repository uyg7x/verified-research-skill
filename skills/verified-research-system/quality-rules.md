# Verified Research System — Quality Rules

## Coverage
- Maintain a question-to-evidence matrix for every original research question.
- Report total, investigated, answered, unanswered, insufficient-evidence, and skipped questions.
- A question is covered only when it has an assigned task and a documented outcome; unanswered outcomes must be explicit.
- Never silently drop a subtopic or research task.

## Deterministic confidence
- Use `confidence-rubric.json` version 2; never assign confidence by intuition.
- Apply tier-weighted supporting clusters, scope-matched contradiction penalties, the Disputed 0.60 ceiling, evidence-specific quarantine, and numerical N/A rules.
- Record every rule fired and the scoring as-of date.
- `evidence_confidence`, `claim_confidence`, and `verdict_confidence` have different meanings and must not be interchanged.
- Same inputs and as-of date must produce the same score. Deterministic scoring is not statistically calibrated accuracy; evaluate it against live benchmark results.

## Citation and evidence code checks
- Validate every record against its schema on write.
- Exact quote matches can earn points; fuzzy matches require human review; no match quarantines the claim.
- A quotation's presence does not prove claim support. `Confirmed` requires fresh-context `supports` votes for every supporting quotation; missing, partial, unrelated, mismatched, or shared-context votes block it.
- A contradiction penalty or `Disputed` verdict requires a filled claim-versus-evidence scope table with matching dimensions and a rationale.
- Every important factual statement needs a source and, where applicable, an exact quotation and precise location.
- Final code checks must confirm that every report claim ID exists, every cited URL was retrieved, and every reported number matches the audited value.
- Run `check-scraper-handoffs` before verification roles consume scraper output; require matching page hashes, approved authorization for ready packages, valid IDs/cards, and exact quotations. A handoff is not a verdict.
- Count independent evidence clusters, not repeated articles.

## Numerical and reproduction quality
- Record formulas, inputs, recalculated values, discrepancies, and explicit `passed` status.
- Distinguish reported results, independently recalculated results, and independently reproduced experiments.
- Do not claim reproduction without commands, environment, inputs, outputs, and safe authorization.

## Consistency and freshness
- Resolve entity aliases before comparing records.
- Check cross-source contradictions, scope match, and missing context.
- Distinguish publication, modification, retrieval, `valid_as_of`, and `needs_recheck_after` dates.
- Volatile claims require recheck dates and must be rechecked when due.

## Visual quality
- Prefer self-made charts from audited numbers.
- Verify license, attribution, provenance, and factual relevance.
- Label AI-generated diagrams and do not use images as proof unless they are valid evidence.

## Golden tests and evaluation
- Run `test_research_checks.py`, `test_hardening.py`, and `test_capture_page.py` after every skill edit; report 59 original tests, 47 hardening tests, and 12 capture tests separately.
- Execute the five local fixture packs with `fixture_runner.py` and review `fixtures/evaluation-report.json`; include deliberately invalid prediction, opinion, Disputed-score, fabricated-citation, and stored-score outputs. Keep independent quote-support reviews separate from expected outcomes.
- Use `golden-tests.json` for known-answer traps and expected outcomes.
- Measure verdict accuracy, citation validity percentage, false confirmation rate, false rejection rate, calibration error, and cost per report when data and a cost meter are available; otherwise record the metric as unknown.
- General live-LLM research accuracy remains pending; fixture results are not a general accuracy benchmark. Never claim accuracy without real evaluation results.

## Quality gate results
- `PASS`: all required checks are supported by evidence.
- `FAIL`: specific requirements are not met.
- `BLOCKED`: required tools, access, or information are unavailable.
- `INCOMPLETE`: research or verification has not finished.
