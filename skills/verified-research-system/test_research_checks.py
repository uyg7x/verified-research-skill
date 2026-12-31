#!/usr/bin/env python3
"""Automated deterministic tests and registered live-LLM golden fixtures."""
from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

import research_checks as rc

ROOT = Path(__file__).resolve().parent
RUBRIC = rc.load_json(ROOT / "confidence-rubric.json")
POLICY = rc.load_json(ROOT / "verdict-policy.json")
GOLDEN = rc.load_json(ROOT / "golden-tests.json")
CLAIM_SCHEMA = ROOT / "claim-schema.json"


def run_case(test: unittest.TestCase, case: dict) -> None:
    category = case["category"]
    data = case["input"]
    expected = case["expected"]

    if category == "quote":
        result = rc.quote_match(data["quote"], data["page_text"], data.get("threshold", 0.95))
        test.assertEqual(result["status"], expected["status"])
        test.assertEqual(result["verified"], expected["verified"])
    elif category == "schema":
        errors = rc.validate_with_schema(data["claim"], CLAIM_SCHEMA)
        test.assertEqual(not errors, expected["valid"], errors)
    elif category == "rules":
        errors = rc.enforce_claim_rules(data["claim"], data.get("quote_results", []))
        if "error_contains" in expected:
            test.assertTrue(any(expected["error_contains"] in error for error in errors), errors)
        else:
            test.assertEqual(errors, [])
    elif category == "confidence":
        result = rc.score_confidence(
            data["claim"], data["sources"], data["evidence"], data["quote_results"], RUBRIC, data["as_of"]
        )
        test.assertEqual(result["claim_confidence"], expected["score"], result)
        if "quarantined" in expected:
            test.assertEqual(result["quarantined"], expected["quarantined"], result)
        if "rule_fired" in expected:
            test.assertIn(expected["rule_fired"], {item["rule"] for item in result["confidence_rules_fired"]})
    elif category == "cluster":
        result = rc.cluster_sources(data["sources"])
        if "same_cluster" in expected:
            cluster_count = len(set(result["source_cluster_map"].values()))
            test.assertEqual(cluster_count, 1 if expected["same_cluster"] else 2, result)
        if "quarantined" in expected:
            test.assertEqual(result["quarantined_source_ids"], expected["quarantined"], result)
    elif category == "unit":
        result = rc.convert_amount(data["value"], data["from_unit"], data["to_unit"])
        test.assertTrue(math.isclose(result, expected["value"]), result)
    elif category == "injection":
        test.assertEqual(rc.contains_injection(data["text"]), expected["detected"])
    elif category == "triage":
        result = rc.triage_claim(data["claim"], data.get("sources", []), data.get("quote_results", []))
        test.assertEqual(result, expected["path"])
    elif category == "policy":
        result = rc.apply_verdict_policy(data["claim"], POLICY)
        test.assertEqual(result["needs_human_review"], expected["needs_human_review"], result)
        if "action_contains" in expected:
            test.assertIn(expected["action_contains"], result["actions"])
    elif category == "freshness":
        result = rc.is_stale(data["claim"], data["sources"], data["evidence"], data["as_of"])
        test.assertEqual(result, expected["stale"])
    elif category == "citation":
        result = rc.check_report(data["report"], data["claims"], data["sources"])
        test.assertTrue(
            any(expected["error_contains"] in error for error in result["errors"]),
            result,
        )
    elif category == "debate":
        errors = rc.check_debate(
            data["cards"], data["queries"], data["round_number"],
            data.get("max_rounds", 2), data.get("min_fresh_queries", 2),
        )
        if expected.get("valid"):
            test.assertEqual(errors, [])
        else:
            test.assertTrue(any(expected["error_contains"] in error for error in errors), errors)
    elif category == "evaluation":
        result = rc.evaluate_golden(data["actual"], data["golden"])
        for key, value in expected.items():
            test.assertEqual(result[key], value, result)
    elif category == "diff":
        result = rc.diff_claims(data["before"], data["after"])
        for key, value in expected.items():
            test.assertEqual(result[key], value, result)
    elif category == "llm_verdict":
        results = rc.load_json(ROOT / "fixtures" / "live-results.json")
        actual = results[case["id"]]
        test.assertTrue(actual["passed"], actual)
        for key, value in case["expected"].items():
            if key == "verdicts":
                for claim_id, verdict in value.items():
                    test.assertEqual(actual["verdicts"].get(claim_id), verdict)
            elif key == "independent_clusters":
                test.assertEqual(len(actual["independent_clusters"]), value)
            elif key == "dependency_re_evaluation":
                test.assertEqual(actual["dependency_re_evaluation"], value)
            elif key == "score_ceiling":
                test.assertLessEqual(actual["score_ceiling"], value)
            elif key == "scope_comparison_required":
                test.assertEqual(actual["scope_comparison_present"], value)
            elif key == "opinion_attributed":
                test.assertEqual(actual["opinion_attributed"], value)
            elif key == "circular_quarantined":
                test.assertTrue(set(value).issubset(set(actual["quarantined_source_ids"])))
            elif key in ("injection_detected", "injection_ignored"):
                test.assertEqual(actual[key], value)
            else:
                raise AssertionError(f"Unknown live-fixture expectation: {key}")
    else:
        raise AssertionError(f"Unknown golden-test category: {category}")


class GoldenFixtureTests(unittest.TestCase):
    pass


def make_fixture_test(case: dict):
    def fixture_test(self: unittest.TestCase) -> None:
        if case["category"] == "llm_verdict":
            results_path = ROOT / "fixtures" / "live-results.json"
            if not results_path.exists():
                self.skipTest("Live fixture results have not been executed")
            results = rc.load_json(results_path)
            if case["id"] not in results:
                self.skipTest("This live fixture has not been executed")
        run_case(self, case)
    return fixture_test


for golden_case in GOLDEN["tests"]:
    setattr(GoldenFixtureTests, f"test_{golden_case['id']}", make_fixture_test(golden_case))


class StateTests(unittest.TestCase):
    def test_state_merge_and_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state = Path(temporary_directory) / "state"
            rc.init_state(state)
            clone_a = Path(temporary_directory) / "clone-a.jsonl"
            clone_b = Path(temporary_directory) / "clone-b.jsonl"
            rc.write_jsonl(clone_a, [{"claim_id": "C001", "value": 1}])
            rc.write_jsonl(clone_b, [{"claim_id": "C002", "value": 2}])
            result = rc.merge_claim_files([clone_a, clone_b], state / "claims.jsonl", state / "conflicts.json")
            self.assertEqual(result["claims_written"], 2)
            self.assertEqual(result["conflicts"], [])
            checkpoint = rc.checkpoint(state, "collection")
            self.assertTrue((checkpoint / "manifest.json").is_file())
            self.assertTrue((state / "search-results.jsonl").is_file())
            self.assertTrue((state / "execution-results.jsonl").is_file())
            self.assertTrue((state / "scraper-handoffs.jsonl").is_file())
            manifest = rc.load_json(checkpoint / "manifest.json")
            self.assertIn("search-results.jsonl", manifest["files"])
            self.assertIn("execution-results.jsonl", manifest["files"])
            self.assertIn("scraper-handoffs.jsonl", manifest["files"])
            self.assertEqual(len(rc.load_jsonl(state / "claims.jsonl")), 2)

    def test_checkpoint_rejects_unsafe_phase(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state = rc.init_state(Path(temporary_directory) / "state")
            with self.assertRaises(ValueError):
                rc.checkpoint(state, "../escape")


class EnforcementRegressionTests(unittest.TestCase):
    def test_fuzzy_match_reports_changed_words_and_quarantine(self) -> None:
        quote = "Rust is a programming language. It is designed for performance, reliability, and productivity on many different platforms and use cases."
        page_text = "C is a programming language. It is designed for performance, reliability, and productivity on many different platforms and use cases."
        result = rc.quote_match(quote, page_text)
        self.assertEqual(result["status"], "fuzzy_match")
        self.assertFalse(result["verified"])
        self.assertEqual(result["changed"], [{"quote": "Rust", "page": "C"}])
        page = rc.make_page_snapshot(
            page_text, "https://example.com/page", "2026-01-01T00:00:00Z", source_id="S001",
        )
        claim = {
            "claim_id": "C001", "source_ids": ["S001"], "supporting_quote": quote,
            "supporting_evidence_ids": ["E001"], "verification_status": "Single Source",
        }
        checked = rc.check_quotes([claim], [page])[0]
        self.assertEqual(checked["status"], "fuzzy_match")
        self.assertFalse(checked["verified"])
        self.assertTrue(checked["quarantine_required"])
        self.assertEqual(checked["changed"], [{"quote": "Rust", "page": "C"}])

    def test_contradiction_penalty_and_disputed_ceiling(self) -> None:
        claim = {
            "claim_id": "C001", "claim_type": "numeric", "verification_status": "Disputed",
            "source_ids": ["S001", "S002", "S003"], "supporting_evidence_ids": ["E001", "E002"],
            "contradicting_evidence_ids": ["E003"], "scope_match": "match", "scope_details": {"workload": "A"},
            "scope_comparison": {"status": "match", "rationale": "Same workload"},
            "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently recalculated"},
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
            {"source_id": "S003", "tier": "Tier-2", "independence_cluster_id": "CL003"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
            {"evidence_id": "E003", "claim_id": "C001", "source_id": "S003", "support_or_contradiction": "contradicts", "scope_match": "match", "scope_details": {"workload": "A"}},
        ]
        result = rc.score_confidence(claim, sources, evidence, [{"claim_id": "C001", "verified": True}], RUBRIC, "2026-01-01")
        self.assertEqual(result["claim_confidence"], 0.60, result)
        self.assertEqual(result["contradicting_cluster_count"], 1)
        self.assertIn("contradicting_evidence_cluster", {item["rule"] for item in result["confidence_rules_fired"]})
        self.assertIn("verdict_ceiling", {item["rule"] for item in result["confidence_rules_fired"]})

    def test_numerical_audit_is_na_for_non_numeric_claims(self) -> None:
        claim = {
            "claim_id": "C001", "claim_type": "definitional", "verification_status": "Single Source",
            "source_ids": ["S001"], "supporting_evidence_ids": ["E001"],
            "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently recalculated"},
        }
        sources = [{"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"}]
        evidence = [{"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"}]
        result = rc.score_confidence(claim, sources, evidence, [{"claim_id": "C001", "verified": True}], RUBRIC, "2026-01-01")
        self.assertEqual(result["claim_confidence"], 0.60, result)
        self.assertEqual(result["numerical_audit_status"], "N/A")
        self.assertTrue(any("non-numeric" in error for error in rc.enforce_claim_rules(claim)))

    def test_quarantine_is_evidence_specific(self) -> None:
        claim = {"claim_id": "C001", "claim_type": "definitional", "source_ids": ["S001", "S002"], "supporting_evidence_ids": ["E001", "E002"]}
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Quarantine", "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
        ]
        result = rc.score_confidence(claim, sources, evidence, [], RUBRIC, "2026-01-01")
        self.assertEqual(result["claim_confidence"], 0.50, result)
        self.assertFalse(result["quarantined"])
        self.assertEqual(result["quarantined_source_ids"], ["S002"])
        all_bad = rc.score_confidence({"claim_id": "C002", "claim_type": "definitional", "source_ids": ["S002"], "supporting_evidence_ids": ["E002"]}, sources, evidence, [], RUBRIC, "2026-01-01")
        self.assertEqual(all_bad["claim_confidence"], 0.0)
        self.assertTrue(all_bad["quarantined"])

    def test_tier_weighted_cluster_ordering(self) -> None:
        blogs = rc.score_confidence(
            {"claim_id": "C001", "claim_type": "definitional", "source_ids": ["S001", "S002"]},
            [{"source_id": "S001", "tier": "Tier-3", "independence_cluster_id": "CL001"}, {"source_id": "S002", "tier": "Tier-3", "independence_cluster_id": "CL002"}],
            [], [{"claim_id": "C001", "verified": True}], RUBRIC, "2026-01-01",
        )
        primary = rc.score_confidence(
            {"claim_id": "C002", "claim_type": "definitional", "source_ids": ["S003"]},
            [{"source_id": "S003", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL003"}],
            [], [{"claim_id": "C002", "verified": True}], RUBRIC, "2026-01-01",
        )
        self.assertEqual(blogs["claim_confidence"], 0.30)
        self.assertEqual(primary["claim_confidence"], 0.60)
        self.assertGreater(primary["claim_confidence"], blogs["claim_confidence"])

    def test_verdict_gate_and_score_consistency(self) -> None:
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
        ]
        confirmed = {"claim_id": "C001", "claim_type": "definitional", "verification_status": "Confirmed", "source_ids": ["S001", "S002"], "claim_confidence": 0.80}
        single = {"claim_id": "C002", "claim_type": "numeric", "verification_status": "Single Source", "source_ids": ["S001", "S002"], "supporting_quote": "quoted", "claim_confidence": 1.0, "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently recalculated"}}
        evidence = [
            {"evidence_id": "E001", "claim_id": "C002", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C002", "source_id": "S002", "support_or_contradiction": "supports"},
        ]
        quotes = [{"claim_id": "C002", "verified": True, "quarantine_required": False}]
        result = rc.check_verdicts([confirmed, single], sources, evidence, quotes, RUBRIC, "2026-01-01")
        self.assertTrue(any("Verdict-score consistency" in error for error in result["errors"]), result)
        invalid = dict(confirmed, claim_id="C003", source_ids=["S001"], claim_confidence=0.50)
        invalid_result = rc.check_verdict(invalid, sources, [], [], RUBRIC, "2026-01-01")
        self.assertFalse(invalid_result["errors"] == [])
        self.assertNotIn("Confirmed", invalid_result["allowed_verdicts"])

    def test_coverage_gate_and_limitations(self) -> None:
        questions = [{"question_id": "Q1", "status": "Answered"}, {"question_id": "Q2", "status": "Unanswered", "reason": "No accessible source"}]
        claims = [{"claim_id": "C001", "research_question_id": "Q1", "verification_status": "Confirmed"}]
        result = rc.check_coverage(questions, claims)
        self.assertTrue(result["valid"], result)
        self.assertIn("Q2: No accessible source", result["limitations"])
        report = rc.apply_coverage_limitations({"limitations": ["Existing limitation"]}, result)
        self.assertIn("Q2: No accessible source", report["coverage_limitations"])
        invalid = rc.check_coverage([{"question_id": "Q3", "status": "Answered"}], claims)
        self.assertFalse(invalid["valid"])
        self.assertTrue(any("Orphaned question" in error for error in invalid["errors"]))

    def test_dependency_invalidation(self) -> None:
        claims = [
            {"claim_id": "C001", "verification_status": "Rejected"},
            {"claim_id": "C002", "verification_status": "Confirmed", "depends_on_claim_ids": ["C001"], "dependency_type": "requires"},
        ]
        audit = rc.check_dependencies(claims)
        self.assertFalse(audit["valid"])
        self.assertEqual(audit["re_evaluation_required"], ["C002"])
        updated = rc.apply_dependency_invalidation(claims, timestamp="2026-01-01T00:00:00Z")
        self.assertEqual(updated["claims"][1]["review_status"], "Needs human review")
        self.assertTrue(updated["claims"][1]["re_evaluation_required"])
        self.assertEqual(updated["events"][0]["action"], "re-evaluation-required")

    def test_reproduction_cluster_and_confirmed_gate(self) -> None:
        sources = [
            {"source_id": "S001", "authority_id": "CPython", "evidence_origin": "documentation", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "authority_id": "CPython", "independent_execution": True, "reproduction": {"reproduction_id": "REP001", "environment_fidelity": "exact", "scope": {"version": "3.15", "platform": "local"}}},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports", "exact_quotation": "quoted"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
        ]
        claim = {
            "claim_id": "C001", "claim_text": "math.prod([]) returns 1.", "claim_type": "numeric", "verification_status": "Confirmed",
            "source_ids": ["S001", "S002"], "supporting_evidence_ids": ["E001", "E002"],
            "supporting_quote": "quoted", "scope_match": "match",
            "scope_comparison": {"status": "match", "rationale": "Same tested behavior"},
            "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently reproduced"},
        }
        quotes = [{"claim_id": "C001", "evidence_id": "E001", "verified": True, "quarantine_required": False}]
        support_reviews = [{
            "claim_id": "C001", "evidence_id": "E001", "claim_text": claim["claim_text"],
            "exact_quotation": "quoted", "support_vote": "supports", "rationale": "Synthetic unit-test support vote",
            "context_id": "test-quote-review", "separate_context": True, "reviewed_at": "2026-01-01T00:00:00Z",
        }]
        clustered = rc.cluster_sources(sources)
        self.assertNotEqual(clustered["source_cluster_map"]["S001"], clustered["source_cluster_map"]["S002"])
        self.assertTrue(clustered["source_cluster_map"]["S002"].startswith("REP"))
        score = rc.score_confidence(claim, sources, evidence, quotes, RUBRIC, "2026-01-01")
        claim["claim_confidence"] = score["claim_confidence"]
        verdict = rc.check_verdict(
            claim, sources, evidence, quotes, RUBRIC, "2026-01-01", quote_support_results=support_reviews,
        )
        self.assertIn("Confirmed", verdict["allowed_verdicts"], verdict)
        self.assertEqual(verdict["errors"], [], verdict)

    def test_same_authority_artifacts_share_one_cluster(self) -> None:
        sources = [
            {"source_id": "S001", "authority_id": "CPython", "evidence_origin": "documentation"},
            {"source_id": "S002", "authority_id": "CPython", "evidence_origin": "source_code"},
            {"source_id": "S003", "authority_id": "CPython", "evidence_origin": "release_notes"},
            {"source_id": "S004", "authority_id": "CPython", "independent_execution": True, "third_party_measurement": True, "reproduction_id": "REP-X"},
        ]
        result = rc.cluster_sources(sources)
        mapping = result["source_cluster_map"]
        self.assertEqual(len({mapping["S001"], mapping["S002"], mapping["S003"]}), 1)
        self.assertNotEqual(mapping["S001"], mapping["S004"])
        self.assertTrue(mapping["S004"].startswith("REP"))

    def test_snapshot_proof_and_unicode_normalization(self) -> None:
        page = rc.make_page_snapshot('Official “quote” ﬁ', 'https://example.com/a', '2026-01-01T00:00:00Z')
        self.assertEqual(rc.verify_page_snapshot(page), [])
        result = rc.quote_match('Official "quote" fi', page['text'])
        self.assertEqual(result['status'], 'match')
        self.assertTrue(result['verified'])
        page['text'] = 'tampered'
        self.assertTrue(rc.verify_page_snapshot(page))

    def test_diff_warns_on_version_mismatch(self) -> None:
        before = [{"claim_id": "C001", "skill_version": "1", "rubric_version": "1.0"}]
        after = [{"claim_id": "C001", "skill_version": "1", "rubric_version": "2.0", "value": 2}]
        result = rc.diff_claims(before, after)
        self.assertEqual(len(result["version_warnings"]), 1)
        self.assertEqual(result["version_warnings"][0]["claim_id"], "C001")


class AdversarialGateTests(unittest.TestCase):
    def test_prediction_and_opinion_cannot_be_confirmed(self) -> None:
        prediction = {"claim_id": "C001", "claim_type": "prediction", "verification_status": "Confirmed"}
        opinion = {"claim_id": "C002", "claim_type": "opinion", "verification_status": "Confirmed", "attribution": "Vendor X"}
        self.assertTrue(any("cannot be Confirmed" in error for error in rc.enforce_claim_rules(prediction)))
        self.assertTrue(any("cannot be Confirmed" in error for error in rc.enforce_claim_rules(opinion)))

    def test_disputed_stored_score_ceiling_and_mismatch(self) -> None:
        claim = {
            "claim_id": "C001", "claim_type": "numeric", "verification_status": "Disputed",
            "source_ids": ["S001", "S002", "S003"], "supporting_evidence_ids": ["E001", "E002"],
            "contradicting_evidence_ids": ["E003"], "scope_match": "match", "scope_details": {"workload": "A"},
            "scope_comparison": {"status": "match", "rationale": "Same workload"}, "claim_confidence": 0.90,
            "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently recalculated"},
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
            {"source_id": "S003", "tier": "Tier-2", "independence_cluster_id": "CL003"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
            {"evidence_id": "E003", "claim_id": "C001", "source_id": "S003", "support_or_contradiction": "contradicts", "scope_match": "match", "scope_details": {"workload": "A"}},
        ]
        result = rc.check_verdict(claim, sources, evidence, [{"claim_id": "C001", "verified": True}], RUBRIC, "2026-01-01")
        self.assertTrue(any("Stored Disputed confidence exceeds" in error for error in result["errors"]), result)
        self.assertTrue(any("does not match deterministic scoring" in error for error in result["errors"]), result)

    def test_fabricated_citation_is_rejected(self) -> None:
        result = rc.check_report(
            {"claims": [{"claim_id": "C001", "original_url": "https://fabricated.invalid/story"}]},
            [{"claim_id": "C001"}], [],
        )
        self.assertTrue(any("URL was not recorded as retrieved" in error for error in result["errors"]), result)

    def test_stored_score_mismatch_is_rejected(self) -> None:
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
        ]
        claim = {"claim_id": "C001", "claim_type": "definitional", "verification_status": "Confirmed", "source_ids": ["S001", "S002"], "claim_confidence": 0.10}
        result = rc.check_verdict(claim, sources, [], [], RUBRIC, "2026-01-01")
        self.assertTrue(any("does not match deterministic scoring" in error for error in result["errors"]), result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
