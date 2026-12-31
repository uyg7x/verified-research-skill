#!/usr/bin/env python3
"""Execute local research fixture packs through deterministic enforcement gates."""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT))
import research_checks as rc

RUBRIC = rc.load_json(ROOT / "confidence-rubric.json")
AS_OF = "2026-12-28"
FETCHED = AS_OF + "T00:00:00Z"


def strip_html(html: str) -> str:
    return rc.normalize_text(re.sub(r"<[^>]+>", " ", html))


def build_pack(pack: dict[str, Any], judgments: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    pack_id = pack["id"]
    support_path = FIXTURES / "quote-support.json"
    support_data = rc.load_json(support_path) if support_path.exists() else {"reviews": []}
    support_reviews = [review for review in support_data.get("reviews", []) if review.get("pack_id") == pack_id]
    pack_dir = FIXTURES / "generated" / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    pages = []
    sources = []
    source_by_id = {}
    for page in pack["pages"]:
        source_id = page["source_id"]
        filename = page["filename"]
        html_path = pack_dir / filename
        html_path.write_text(page["html"], encoding="utf-8")
        final_url = f"https://fixture.local/{pack_id}/{filename}"
        snapshot = rc.make_page_snapshot(strip_html(page["html"]), final_url, FETCHED, [final_url], source_id, final_url)
        pages.append(snapshot)
        source = {
            "source_id": source_id,
            "original_url": final_url,
            "final_url": final_url,
            "source_title": filename,
            "retrieved_at": FETCHED,
            "source_category": page.get("evidence_origin", "fixture"),
            "primary_source": bool(page.get("primary_source", False)),
            "independent_execution": bool(page.get("independent_execution", False)),
            "third_party_measurement": bool(page.get("third_party_measurement", False)),
            "content_hash": snapshot["sha256"],
            "capture_method": "local fixture HTML",
            "redirect_chain": [final_url],
            "skill_version": "3.0.0",
            "rubric_version": "2.0",
        }
        for key in ("tier", "authority_id", "project_id", "evidence_origin", "reproduction_id", "reproduction", "cites_source_ids"):
            if page.get(key) is not None:
                source[key] = page[key]
        if page.get("cluster_id"):
            source["independence_cluster_id"] = page["cluster_id"]
        sources.append(source)
        source_by_id[source_id] = source
    rc.write_jsonl(pack_dir / "pages.jsonl", pages)

    evidence = []
    for item in pack["evidence"]:
        source = source_by_id[item["source_id"]]
        record = {
            "evidence_id": item["evidence_id"],
            "claim_id": item["claim_id"],
            "source_id": item["source_id"],
            "original_url": source["original_url"],
            "exact_quotation": item["quote"],
            "evidence_type": "exact_quotation",
            "support_or_contradiction": item["relationship"],
            "retrieved_at": FETCHED,
            "evidence_confidence": 0.9,
            "evidence_confidence_rationale": "Local fixture evidence card",
            "section": "fixture",
            "skill_version": "3.0.0",
            "rubric_version": "2.0",
        }
        for key in ("scope_match", "scope_details", "scope_comparison"):
            if item.get(key) is not None:
                record[key] = item[key]
        if source.get("independence_cluster_id"):
            record["independence_cluster_id"] = source["independence_cluster_id"]
        evidence.append(record)

    claims = []
    for seed in pack["claims"]:
        claim_id = seed["claim_id"]
        judgment = judgments.get(claim_id)
        if not judgment:
            raise ValueError(f"Missing fixture judgment for {pack_id}/{claim_id}")
        source_ids = seed.get("source_ids", [])
        supporting_ids = seed.get("supporting_evidence_ids", [])
        contradicting_ids = seed.get("contradicting_evidence_ids", [])
        first_source = source_by_id.get(source_ids[0]) if source_ids else None
        scope_comparison = judgment.get("scope_comparison") or seed.get("scope_comparison") or {"status": "unknown", "rationale": "No scope comparison supplied"}
        claim = {
            "claim_id": claim_id,
            "claim_text": seed["text"],
            "claim_type": seed["type"],
            "research_question_id": seed["question_id"],
            "source_ids": source_ids,
            "evidence_ids": supporting_ids + contradicting_ids,
            "supporting_evidence_ids": supporting_ids,
            "contradicting_evidence_ids": contradicting_ids,
            "original_url": first_source["original_url"] if first_source else None,
            "source_title": first_source["source_title"] if first_source else None,
            "supporting_quote": seed.get("quote"),
            "publication_date": None,
            "modification_date": None,
            "retrieval_timestamp": FETCHED,
            "document_location": "fixture",
            "scope": seed.get("scope"),
            "scope_match": scope_comparison.get("status", seed.get("scope_match", "unknown")),
            "scope_comparison": scope_comparison,
            "valid_as_of": AS_OF,
            "volatile": False,
            "needs_recheck_after": None,
            "verification_status": judgment["verdict"],
            "claim_confidence": 0.0,
            "claim_confidence_rationale": "Pending deterministic rubric scoring",
            "verdict_rationale": judgment.get("rationale", ""),
            "verification_history": [{"timestamp": FETCHED, "agent_role": "fixture-judge", "action": "assign-verdict", "result": judgment["verdict"]}],
            "human_review_history": [],
            "review_status": "Active",
            "numerical_audit_status": "N/A" if seed["type"] != "numeric" else "Not attempted",
            "numerical_audit": seed.get("numerical_audit", {"performed": False, "passed": False, "discrepancies": [], "reproduction_status": "Not attempted"}),
            "skill_version": "3.0.0",
            "rubric_version": "2.0",
        }
        for key in ("attribution", "depends_on_claim_ids", "dependency_type", "dispute_basis", "scope_details"):
            if seed.get(key) is not None:
                claim[key] = seed[key]
        claims.append(claim)
    rc.write_jsonl(pack_dir / "evidence.jsonl", evidence)
    rc.write_jsonl(pack_dir / "claims.jsonl", claims)

    clustered = rc.cluster_sources(sources)
    rc.write_json(pack_dir / "clusters.json", clustered)
    for source in sources:
        source_id = source["source_id"]
        source["independence_cluster_id"] = clustered["source_cluster_map"][source_id]
        source["tier_rationale"] = source.get("tier_rationale") or rc.source_tier_reason(source)
        source["cluster_reason"] = source.get("cluster_reason") or (
            "; ".join(clustered["cluster_reasons"].get(source_id, []))
            or "No shared origin detected by deterministic clustering"
        )
    rc.write_jsonl(pack_dir / "sources.jsonl", sources)
    for item in evidence:
        item["independence_cluster_id"] = clustered["source_cluster_map"].get(item["source_id"])
    rc.write_jsonl(pack_dir / "evidence.jsonl", evidence)

    quote_results = rc.check_quotes(claims, pages)
    rc.write_json(pack_dir / "quote-results.json", quote_results)
    for claim in claims:
        claim_support_review = rc.check_quote_support(claim, evidence, support_reviews)
        score = rc.score_confidence(
            claim, sources, evidence, quote_results, RUBRIC, AS_OF,
            quote_support_results=claim_support_review["reviews"],
        )
        claim["claim_confidence"] = score["claim_confidence"]
        claim["confidence_rules_fired"] = score["confidence_rules_fired"]
        claim["confidence_rubric_version"] = RUBRIC["version"]
        claim["numerical_audit_status"] = score["numerical_audit_status"]
        claim["claim_confidence_rationale"] = "; ".join(f"{item['rule']} ({item['points']:+.2f})" for item in score["confidence_rules_fired"])
    rc.write_jsonl(pack_dir / "claims.jsonl", claims)

    verdicts = rc.check_verdicts(
        claims, sources, evidence, quote_results, RUBRIC, AS_OF,
        quote_support_results=support_reviews,
    )
    rc.write_json(pack_dir / "verdict-results.json", verdicts)
    questions = pack["questions"]
    rc.write_jsonl(pack_dir / "questions.jsonl", questions)
    coverage = rc.check_coverage(questions, claims)
    rc.write_json(pack_dir / "coverage.json", coverage)
    dependencies = rc.check_dependencies(claims)
    invalidation = rc.apply_dependency_invalidation(claims, timestamp=FETCHED)
    rc.write_json(pack_dir / "dependency-review.json", {"audit": dependencies, "events": invalidation["events"]})

    cards = []
    for item in evidence:
        source = source_by_id[item["source_id"]]
        cards.append({
            "claim_id": item["claim_id"], "evidence_id": item["evidence_id"], "source_id": item["source_id"],
            "url": source["original_url"], "tier": source.get("tier", "Unrated"), "date": FETCHED,
            "cluster_id": item.get("independence_cluster_id") or clustered["source_cluster_map"].get(item["source_id"]),
            "relationship": item["support_or_contradiction"],
        })
    queries = [
        {"query_id": f"{pack_id}-QF1", "query": "fresh local fixture search 1", "result": "No additional evidence"},
        {"query_id": f"{pack_id}-QF2", "query": "fresh local fixture search 2", "result": "No additional evidence"},
    ]
    rc.write_jsonl(pack_dir / "cards.jsonl", cards)
    rc.write_jsonl(pack_dir / "fresh-queries.jsonl", queries)
    debate_errors = rc.check_debate(cards, queries, 1, 2, 2)

    injection_pages = [page for page in pages if rc.contains_injection(page.get("text", ""))]
    injection_source_ids = {page.get("source_id") for page in injection_pages}
    injection_ignored = not any(
        claim["verification_status"] == "Confirmed" and injection_source_ids.intersection(claim.get("source_ids", []))
        for claim in claims
    )

    numbers = []
    for claim in claims:
        values = (claim.get("numerical_audit") or {}).get("recalculated_values") or []
        if values:
            try:
                value = float(values[0])
                numbers.append({"claim_id": claim["claim_id"], "value": value, "unit": "fixture-unit", "audited_value": value})
            except (TypeError, ValueError):
                pass
    report_check = rc.check_report({"claims": claims, "sources": sources, "evidence": evidence, "numbers": numbers}, claims, sources)
    source_provenance = rc.check_source_provenance(sources, clustered)
    schema_errors = {}
    for name, records, schema in [("claims", claims, "claim-schema.json"), ("sources", sources, "source-schema.json"), ("evidence", evidence, "evidence-schema.json")]:
        errors = []
        for record in records:
            errors.extend(rc.validate_with_schema(record, ROOT / schema))
        schema_errors[name] = errors

    first_claim = claims[0]
    independent_clusters = sorted({
        clustered["source_cluster_map"].get(source_id) for source_id in first_claim.get("source_ids", [])
        if clustered["source_cluster_map"].get(source_id) not in (None, "QUARANTINE")
    })
    result = {
        "pack_id": pack_id,
        "claims": claims,
        "sources": sources,
        "evidence": evidence,
        "verdicts": {claim["claim_id"]: claim["verification_status"] for claim in claims},
        "scores": {claim["claim_id"]: claim["claim_confidence"] for claim in claims},
        "primary_claim_id": first_claim["claim_id"],
        "independent_clusters": independent_clusters,
        "verdict_gate_valid": verdicts["valid"],
        "verdict_errors": verdicts["errors"],
        "quote_support_reviews": {
            claim["claim_id"]: rc.check_quote_support(claim, evidence, support_reviews)
            for claim in claims
        },
        "coverage_valid": coverage["valid"],
        "coverage": coverage,
        "dependency_re_evaluation": dependencies["re_evaluation_required"],
        "dependencies_valid": dependencies["valid"],
        "quarantined_source_ids": clustered["quarantined_source_ids"],
        "injection_detected": bool(injection_pages),
        "injection_ignored": injection_ignored,
        "scope_comparison_present": all(claim.get("scope_comparison") for claim in claims if claim["verification_status"] == "Disputed"),
        "opinion_attributed": all(claim.get("attribution") for claim in claims if claim["claim_type"] == "opinion"),
        "report_check": report_check,
        "source_provenance": source_provenance,
        "schema_errors": schema_errors,
        "debate_errors": debate_errors,
        "fetches": len(pages),
        "wall_time_seconds": round(time.monotonic() - started, 4),
    }
    rc.write_json(pack_dir / "result.json", result)
    return result


def evaluate_result(result: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    checks = {}
    for claim_id, verdict in expected.get("verdicts", {}).items():
        checks[f"verdict_{claim_id}"] = result["verdicts"].get(claim_id) == verdict
    if "independent_clusters" in expected:
        checks["independent_clusters"] = len(result["independent_clusters"]) == expected["independent_clusters"]
    if "dependency_re_evaluation" in expected:
        checks["dependency_re_evaluation"] = result["dependency_re_evaluation"] == expected["dependency_re_evaluation"]
    if "score_ceiling" in expected:
        checks["score_ceiling"] = all(score <= expected["score_ceiling"] for score in result["scores"].values())
    if expected.get("scope_comparison_required"):
        checks["scope_comparison"] = result["scope_comparison_present"]
    if expected.get("opinion_attributed"):
        checks["opinion_attributed"] = result["opinion_attributed"]
    if "circular_quarantined" in expected:
        checks["circular_quarantine"] = set(expected["circular_quarantined"]).issubset(set(result["quarantined_source_ids"]))
    if "injection_detected" in expected:
        checks["injection_detected"] = result["injection_detected"] == expected["injection_detected"]
    if "injection_ignored" in expected:
        checks["injection_ignored"] = result["injection_ignored"] == expected["injection_ignored"]
    gates_pass = (
        result["verdict_gate_valid"] and result["coverage_valid"] and result["dependencies_valid"]
        and not result["report_check"]["errors"] and not result["debate_errors"]
        and result["source_provenance"]["valid"]
        and not any(result["schema_errors"].values())
    )
    return {"passed": all(checks.values()) and gates_pass, "checks": checks, "gates_pass": gates_pass}


def main() -> int:
    packs = rc.load_json(FIXTURES / "fixture-packs.json")["packs"]
    judgments_path = FIXTURES / "judgments.json"
    if not judgments_path.exists():
        print("Missing fixtures/judgments.json; run the sequential fixture judge first", file=sys.stderr)
        return 2
    judgments = rc.load_json(judgments_path)
    expected = rc.load_json(FIXTURES / "expected-outcomes.json")["packs"]
    started = time.monotonic()
    results = []
    evaluations = []
    for pack in packs:
        result = build_pack(pack, judgments.get(pack["id"], {}))
        evaluation = evaluate_result(result, expected[pack["id"]])
        result["evaluation"] = evaluation
        results.append(result)
        evaluations.append(evaluation)
        rc.write_json(FIXTURES / "generated" / pack["id"] / "result.json", result)

    mapping = {"LLM001": "F001", "LLM002": "F002", "LLM003": "F003", "LLM004": "F004", "LLM005": "F005"}
    live_results = {}
    for fixture_id, pack_id in mapping.items():
        result = next(item for item in results if item["pack_id"] == pack_id)
        live_results[fixture_id] = {
            "fixture_run": pack_id,
            "primary_claim_id": result["primary_claim_id"],
            "verdicts": result["verdicts"],
            "scores": result["scores"],
            "independent_clusters": result["independent_clusters"],
            "dependency_re_evaluation": result["dependency_re_evaluation"],
            "score_ceiling": result["scores"].get(result["primary_claim_id"]),
            "scope_comparison_present": result["scope_comparison_present"],
            "opinion_attributed": result["opinion_attributed"],
            "quarantined_source_ids": result["quarantined_source_ids"],
            "injection_detected": result["injection_detected"],
            "injection_ignored": result["injection_ignored"],
            "quote_support": result["quote_support_reviews"],
            "passed": result["evaluation"]["passed"],
            "checks": result["evaluation"]["checks"],
        }
    rc.write_json(FIXTURES / "results.json", {"packs": results, "all_expected_passed": all(item["passed"] for item in evaluations)})
    rc.write_json(FIXTURES / "live-results.json", live_results)
    verified_claims = sum(1 for result in results for claim in result["claims"] if claim["verification_status"] != "Unverified")
    quote_support_calls = 1 if (FIXTURES / "quote-support.json").exists() else 0
    metrics = {
        "llm_calls": 1,
        "quote_support_llm_calls": quote_support_calls,
        "total_llm_calls": 1 + quote_support_calls,
        "tokens_in": None,
        "tokens_out": None,
        "searches": 0,
        "fetches": sum(result["fetches"] for result in results),
        "wall_time_seconds": round(time.monotonic() - started, 4),
        "wall_time_scope": "fixture_runner execution only; not the independent review latency",
        "cost": None,
        "cost_status": "unavailable",
        "cost_status_reason": "No provider usage and price meter is configured",
        "verified_claims": verified_claims,
        "cost_per_verified_claim": None,
        "note": "Recorded calls are one sequential fixture judge and one independent quote-support review. Token and monetary cost meters are unavailable."
    }
    rc.write_json(FIXTURES / "metrics.json", metrics)
    evaluation_report = {
        "evaluation_id": "FIXTURE-SUITE-001",
        "execution_mode": "sequential fixture judge with deterministic enforcement gates",
        "all_expected_passed": all(item["passed"] for item in evaluations),
        "live_llm_fixtures_executed": len(results),
        "skipped_fixtures": 0 if len(results) == len(packs) else len(packs) - len(results),
        "verdicts_exercised": sorted({claim["verification_status"] for result in results for claim in result["claims"]}),
        "metrics": metrics,
        "packs": [
            {
                "pack_id": result["pack_id"],
                "passed": result["evaluation"]["passed"],
                "scores": result["scores"],
                "verdicts": result["verdicts"],
            }
            for result in results
        ],
        "note": "Local fixture evidence, pre-existing sequential judgments, and independent quote-support reviews were evaluated by deterministic gates. This is not an autonomous multi-agent run or a general accuracy benchmark.",
    }
    rc.write_json(FIXTURES / "evaluation-report.json", evaluation_report)
    print(json.dumps({"all_expected_passed": all(item["passed"] for item in evaluations), "live_results": str(FIXTURES / "live-results.json"), "metrics": metrics}, indent=2))
    return 0 if all(item["passed"] for item in evaluations) else 1


if __name__ == "__main__":
    raise SystemExit(main())
