"""Claim routing and execution-result enforcement for verified research.

This module validates records; it does not fetch pages, spawn agents, or claim
that a check ran. Callers must supply real tool results and audit records.
"""
from __future__ import annotations

import copy
from typing import Any

try:
    from . import research_hardening as hard
except ImportError:  # Direct script execution from the skill directory.
    import research_hardening as hard

FAST_PATH = "fast_verification"
FULL_PATH = "full_verification"
ROUTING_VERSION = "1.0"
EXECUTION_STATUSES = {"passed", "failed", "blocked", "incomplete", "not_attempted"}
BASE_CHECKS = (
    "schema_validation",
    "retrieval_proof",
    "source_independence_audit",
    "quote_verification",
)
FULL_CHECKS = (
    "independent_defender_review",
    "independent_prosecutor_review",
    "fresh_counterevidence_search",
)
FINAL_CHECKS = ("confidence_scoring", "verdict_gate")
INDEPENDENT_CHECKS = ("independent_defender_review", "independent_prosecutor_review")


def _true(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().casefold() in {"true", "yes", "1"})


def _missing_result(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (dict, list, tuple)) and not value:
        return True
    return False


def _tier1_source(source: dict[str, Any]) -> bool:
    return bool(
        source.get("primary_source")
        or source.get("tier") == "Tier-1"
        or source.get("source_tier") == "Tier-1"
    )


def mandatory_checks_for_claim(claim: dict[str, Any], include_final: bool = True) -> list[str]:
    """Return checks required by the claim's assigned path, without changing them."""
    path = claim.get("verification_path")
    if path not in (FAST_PATH, FULL_PATH):
        return []
    checks = list(BASE_CHECKS)
    claim_type = claim.get("claim_type")
    if path == FULL_PATH:
        checks.extend(FULL_CHECKS)
        if (
            claim_type in {"causal", "prediction", "predictive", "opinion"}
            or _true(claim.get("high_stakes"))
            or _true(claim.get("technically_complex"))
            or _true(claim.get("technical_complex"))
        ):
            checks.append("methodology_review")
        if claim_type == "numeric" or _true(claim.get("numerical_audit_required")):
            checks.append("numerical_audit")
    if claim.get("contradicting_evidence_ids") or _true(claim.get("has_contradictions")):
        checks.append("scope_comparison")
    if include_final:
        checks.extend(FINAL_CHECKS)
    return list(dict.fromkeys(checks))


def route_claim(
    claim: dict[str, Any],
    sources: list[dict[str, Any]] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify risk/complexity and assign a conservative verification path."""
    sources = sources or []
    quote_results = quote_results or []
    claim_type = claim.get("claim_type")
    declared_ids = set(claim.get("source_ids") or [])
    related_sources = [
        source for source in sources
        if not declared_ids or source.get("source_id") in declared_ids
    ]
    claim_quotes = [result for result in quote_results if result.get("claim_id") == claim.get("claim_id")]
    quote_ok = bool(claim_quotes) and all(
        result.get("status") == "match"
        and result.get("verified") is True
        and not result.get("quarantine_required")
        for result in claim_quotes
    )

    full_factors: list[str] = []
    if claim_type in {"numeric", "causal", "prediction", "predictive", "opinion"}:
        full_factors.append(f"{claim_type} claims require full verification")
    if _true(claim.get("contested")):
        full_factors.append("contested claims require full verification")
    if _true(claim.get("high_stakes")):
        full_factors.append("high-stakes claims require full verification")
    if _true(claim.get("technically_complex")) or _true(claim.get("technical_complex")):
        full_factors.append("technically complex claims require full verification")

    risk = str(claim.get("risk_classification") or claim.get("risk") or "").casefold()
    if risk not in {"low", "medium", "high"}:
        risk = "high" if full_factors else ("medium" if claim_type == "numeric" else "low")
    complexity = str(claim.get("complexity_classification") or claim.get("complexity") or "").casefold()
    if complexity not in {"low", "medium", "high"}:
        complexity = "high" if full_factors else ("low" if claim_type == "definitional" else "medium")
    if complexity == "high" and "technically complex claims require full verification" not in full_factors:
        full_factors.append("high complexity requires full verification")
    if risk == "high" and not full_factors:
        full_factors.append("high risk requires full verification")

    fast_eligible = bool(
        claim_type == "definitional"
        and risk == "low"
        and complexity == "low"
        and not full_factors
        and any(_tier1_source(source) for source in related_sources)
        and quote_ok
    )
    path = FAST_PATH if fast_eligible else FULL_PATH
    if fast_eligible:
        reason = "Simple low-risk definitional claim with a Tier-1 source and exact code-verified quotations"
    elif full_factors:
        reason = "; ".join(full_factors)
    else:
        reason = "Claim does not meet the Fast Path eligibility requirements"

    routed_claim = dict(claim)
    routed_claim["verification_path"] = path
    return {
        "claim_id": claim.get("claim_id"),
        "risk_classification": risk,
        "complexity_classification": complexity,
        "verification_path": path,
        "fast_path_eligible": fast_eligible,
        "routing_reason": reason,
        "mandatory_checks": mandatory_checks_for_claim(routed_claim),
    }


def route_claims(
    claims: list[dict[str, Any]],
    sources: list[dict[str, Any]] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return routed copies while preserving verdicts, scores, and history."""
    routed = []
    for claim in claims:
        route = route_claim(claim, sources, quote_results)
        updated = dict(claim)
        previous_path = claim.get("verification_path")
        if previous_path and previous_path != route["verification_path"]:
            history = list(claim.get("routing_history") or [])
            history.append({
                "previous_path": previous_path,
                "new_path": route["verification_path"],
                "reason": route["routing_reason"],
            })
            updated["routing_history"] = history
        updated.update(route)
        updated["routing_version"] = ROUTING_VERSION
        routed.append(updated)
    return routed


def retrieval_attempt_errors(result: Any) -> list[str]:
    """Validate optional retrieval-attempt details inside a result object."""
    if not isinstance(result, dict) or "attempts" not in result:
        return []
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return ["retrieval result attempts must be a non-empty list"]
    errors: list[str] = []
    for index, attempt in enumerate(attempts, 1):
        if not isinstance(attempt, dict):
            errors.append(f"retrieval attempt {index} must be an object")
            continue
        for field in ("method", "status", "url", "executed_at"):
            if not attempt.get(field):
                errors.append(f"retrieval attempt {index} requires {field}")
        if attempt.get("status") not in {"passed", "failed", "blocked"}:
            errors.append(f"retrieval attempt {index} has invalid status")
        try:
            hard.normalize_utc_timestamp(attempt.get("executed_at"))
        except ValueError as exc:
            errors.append(f"retrieval attempt {index}: {exc}")
        if attempt.get("status") == "passed":
            if not attempt.get("text") and not attempt.get("text_ref"):
                errors.append(f"retrieval attempt {index} passed without retrieved text or text reference")
            if not attempt.get("final_url") and not attempt.get("url"):
                errors.append(f"retrieval attempt {index} passed without a final URL")
            if not attempt.get("sha256") and not attempt.get("content_fingerprint"):
                errors.append(f"retrieval attempt {index} passed without a content fingerprint")
        elif attempt.get("status") in {"failed", "blocked"}:
            if not attempt.get("error") and not attempt.get("reason"):
                errors.append(f"retrieval attempt {index} failed without a reason")
    if attempts and isinstance(attempts[0], dict) and attempts[0].get("status") in {"failed", "blocked"}:
        if len(attempts) == 1 and not result.get("alternative_methods_unavailable"):
            errors.append("failed primary retrieval requires an alternative attempt or documented unavailable alternatives")
        if result.get("alternative_methods_unavailable") and not result.get("alternative_unavailable_reason"):
            errors.append("unavailable alternative retrieval methods require a reason")
    return errors


def execution_record_errors(record: dict[str, Any]) -> list[str]:
    """Validate that an execution result is real, timestamped, and explained."""
    if not isinstance(record, dict):
        return ["execution record must be an object"]
    errors: list[str] = []
    if not record.get("claim_id"):
        errors.append("execution record requires claim_id")
    if not record.get("check_id"):
        errors.append("execution record requires check_id")
    status = record.get("status")
    if status not in EXECUTION_STATUSES:
        errors.append(f"invalid execution status: {status}")
        return errors
    attempted = status in {"passed", "failed", "blocked", "incomplete"}
    if attempted:
        if not record.get("tool"):
            errors.append(f"{status} check requires tool")
        try:
            hard.normalize_utc_timestamp(record.get("executed_at"))
        except ValueError as exc:
            errors.append(str(exc))
        if _missing_result(record.get("result")) and not record.get("result_ref"):
            errors.append(f"{status} check requires an execution result or result reference")
    elif record.get("executed_at"):
        try:
            hard.normalize_utc_timestamp(record.get("executed_at"))
        except ValueError as exc:
            errors.append(str(exc))
    if status != "passed" and not record.get("failure_reason"):
        errors.append(f"{status} check requires failure_reason")
    if record.get("check_id") == "retrieval_proof":
        errors.extend(retrieval_attempt_errors(record.get("result")))
    return errors


SEARCH_STATUSES = {"passed", "failed", "blocked", "incomplete"}


def search_record_errors(record: dict[str, Any]) -> list[str]:
    """Validate an actual authorized web-search audit record.

    This function validates supplied records; it does not perform a search. An
    empty results list is valid and means the completed search found no results.
    """
    if not isinstance(record, dict):
        return ["search record must be an object"]
    errors: list[str] = []
    for field in ("query_id", "query", "tool"):
        if not isinstance(record.get(field), str) or not record.get(field, "").strip():
            errors.append(f"search record requires {field}")
    status = record.get("status")
    if status not in SEARCH_STATUSES:
        errors.append(f"invalid search status: {status}")
    try:
        hard.normalize_utc_timestamp(record.get("executed_at"))
    except ValueError as exc:
        errors.append(str(exc))
    if status != "passed" and not record.get("failure_reason"):
        errors.append(f"{status} search requires failure_reason")
    has_results = "results" in record
    has_result_ref = bool(record.get("results_ref"))
    if status == "passed" and not has_results and not has_result_ref:
        errors.append("passed search requires results or a results reference")
    if has_results and not isinstance(record.get("results"), list):
        errors.append("search results must be a list; use an empty list when no results were found")
    if has_result_ref and not isinstance(record.get("results_ref"), str):
        errors.append("search results_ref must be a string")
    if record.get("retrieval_scope") != "search_results_only":
        errors.append("search records require retrieval_scope=search_results_only")
    return errors


def audit_claim_execution(
    claim: dict[str, Any],
    execution_records: list[dict[str, Any]],
    agent_records: list[dict[str, Any]] | None = None,
    include_final: bool = True,
) -> dict[str, Any]:
    """Audit mandatory checks and independent-review proof for one claim."""
    claim_id = claim.get("claim_id")
    path = claim.get("verification_path")
    required = mandatory_checks_for_claim(claim, include_final=include_final)
    related = [record for record in execution_records if record.get("claim_id") == claim_id]
    by_check: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    if path not in (FAST_PATH, FULL_PATH):
        errors.append("missing or unsupported verification_path; run route-claims first")
    for record in related:
        check_id = record.get("check_id")
        errors.extend(f"{check_id}: {error}" for error in execution_record_errors(record))
        if record.get("path") and record.get("path") != path:
            errors.append(f"{check_id}: execution path does not match claim path")
        if check_id in by_check:
            errors.append(f"{check_id}: duplicate execution results")
        by_check.setdefault(check_id, []).append(record)
    for check_id in required:
        if check_id not in by_check:
            errors.append(f"{check_id}: missing execution result")

    independence_errors: list[str] = []
    if path == FULL_PATH:
        agent_map = {record.get("job_id"): record for record in (agent_records or [])}
        review_agents: list[dict[str, Any]] = []
        for check_id in INDEPENDENT_CHECKS:
            records = by_check.get(check_id) or []
            if not records:
                continue
            record = records[0]
            agent = agent_map.get(record.get("agent_job_id"))
            if agent is None:
                independence_errors.append(f"{check_id}: requires a logged independent agent job")
                continue
            if not agent.get("delegated") or not agent.get("separate_context"):
                independence_errors.append(f"{check_id}: sequential role-playing is not independent review")
            if not agent.get("context_isolation_verified"):
                independence_errors.append(f"{check_id}: independent context isolation is not proven")
            if not agent.get("agent_id") or not agent.get("context_id"):
                independence_errors.append(f"{check_id}: independent agent and context IDs are required")
            review_agents.append(agent)
        if len(review_agents) == 2:
            if review_agents[0].get("agent_id") == review_agents[1].get("agent_id"):
                independence_errors.append("Defender and Prosecutor must use different independent agents")
            if review_agents[0].get("context_id") == review_agents[1].get("context_id"):
                independence_errors.append("Defender and Prosecutor must use different review contexts")
    errors.extend(independence_errors)

    required_records = [by_check[check_id][0] for check_id in required if check_id in by_check]
    if any(record.get("status") == "blocked" for record in required_records) or independence_errors:
        status = "blocked"
    elif errors or len(required_records) != len(required) or any(
        record.get("status") in {"incomplete", "not_attempted"} for record in required_records
    ):
        status = "incomplete"
    elif any(record.get("status") == "failed" for record in required_records):
        status = "complete_with_limitations"
    elif required_records and all(record.get("status") == "passed" for record in required_records):
        status = "complete"
    else:
        status = "incomplete"
    all_checks_passed = not errors and len(required_records) == len(required) and all(
        record.get("status") == "passed" for record in required_records
    )
    return {
        "claim_id": claim_id,
        "verification_path": path,
        "status": status,
        "mandatory_checks": required,
        "records": related,
        "errors": errors,
        "all_checks_passed": all_checks_passed,
        "execution_complete": not errors and status in {"complete", "complete_with_limitations"},
    }


def check_verification_completion(
    claims: list[dict[str, Any]],
    execution_records: list[dict[str, Any]],
    agent_records: list[dict[str, Any]] | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply the final completion gate and optionally add report disclosure."""
    audits = [
        audit_claim_execution(claim, execution_records, agent_records, include_final=True)
        for claim in claims
    ]
    errors: list[str] = []
    if not claims:
        errors.append("no claims supplied")
    for audit in audits:
        if audit["status"] in {"incomplete", "blocked"}:
            if audit["errors"]:
                errors.extend(f"{audit['claim_id']}: {error}" for error in audit["errors"])
            else:
                errors.append(f"{audit['claim_id']}: verification {audit['status']}")

    statuses = {audit["status"] for audit in audits}
    if not claims or "incomplete" in statuses:
        overall = "incomplete"
        limitation_type = "incomplete_verification"
    elif "blocked" in statuses:
        overall = "blocked"
        limitation_type = "blocked_verification"
    elif "complete_with_limitations" in statuses:
        overall = "complete_with_limitations"
        limitation_type = "insufficient_evidence"
    else:
        overall = "complete"
        limitation_type = "none"

    disclosure: list[str] = []
    for audit in audits:
        claim_id = audit["claim_id"]
        if audit["status"] == "complete":
            continue
        if audit["status"] == "complete_with_limitations":
            failed = [
                record.get("check_id") for record in audit["records"]
                if record.get("status") == "failed"
            ]
            disclosure.append(
                f"{claim_id}: insufficient evidence after executed verification; failed checks: {', '.join(failed) or 'see audit'}"
            )
        elif audit["status"] == "blocked":
            disclosure.append(f"{claim_id}: blocked verification; required retrieval or independent review could not be completed")
        else:
            disclosure.append(f"{claim_id}: incomplete verification; mandatory checks have no final result or were not attempted")
    if overall == "complete":
        disclosure = ["All mandatory verification checks passed."]

    updated_report = copy.deepcopy(report) if report is not None else None
    if updated_report is not None:
        updated_report["verification_completion"] = {
            "status": overall,
            "full_verification_complete": overall == "complete" and not errors,
            "limitation_type": limitation_type,
            "claims": audits,
            "errors": errors,
            "disclosure": disclosure,
        }
        limitations = updated_report.setdefault("limitations", [])
        for item in disclosure:
            if item not in limitations:
                limitations.append(item)

    valid = overall in {"complete", "complete_with_limitations"} and not errors
    return {
        "valid": valid,
        "status": overall,
        "full_verification_complete": overall == "complete" and not errors,
        "limitation_type": limitation_type,
        "claims": audits,
        "errors": errors,
        "disclosure": disclosure,
        "report": updated_report,
    }
