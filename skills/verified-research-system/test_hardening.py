#!/usr/bin/env python3
"""Regression tests for the hardening layer; these are synthetic unit tests."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import research_checks as rc
import research_hardening as hard
import verification as verify

ROOT = Path(__file__).resolve().parent
RUBRIC = rc.load_json(ROOT / "confidence-rubric.json")


def support_review(claim, evidence_id="E001", vote="supports"):
    return {
        "claim_id": claim["claim_id"],
        "evidence_id": evidence_id,
        "claim_text": claim["claim_text"],
        "exact_quotation": "quoted",
        "support_vote": vote,
        "rationale": "Synthetic unit-test review",
        "context_id": "unit-test-fresh-context",
        "separate_context": True,
        "reviewed_at": "2026-01-01T00:00:00Z",
    }


def make_fast_case():
    claim = {
        "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
        "verification_status": "Single Source", "source_ids": ["S001"],
        "supporting_evidence_ids": ["E001"], "supporting_quote": "quoted",
    }
    sources = [
        {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
        {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
    ]
    quotes = [{
        "claim_id": "C001", "evidence_id": "E001", "status": "match",
        "verified": True, "quarantine_required": False,
    }]
    routed = rc.route_claims([claim], sources, quotes)[0]
    evidence = [{
        "evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
        "support_or_contradiction": "supports", "exact_quotation": "quoted",
    }]
    return routed, sources, evidence, quotes


def passed_records(claim, include_final=True):
    return [
        {
            "claim_id": claim["claim_id"], "check_id": check_id, "status": "passed",
            "tool": "synthetic-test", "executed_at": "2026-01-01T00:00:00Z",
            "result": {"ok": True},
        }
        for check_id in verify.mandatory_checks_for_claim(claim, include_final=include_final)
    ]


def make_scraper_case():
    quote = "Official documentation states the exact fact."
    page = rc.make_page_snapshot(
        quote,
        "https://example.com/final",
        "2026-01-01T00:00:00Z",
        redirect_chain=["https://example.com/start", "https://example.com/final"],
        source_id="S001",
        original_url="https://example.com/start",
    )
    handoff = {
        "schema_version": hard.SCHEMA_VERSION,
        "handoff_id": "H001",
        "claim_id": "C001",
        "source_id": "S001",
        "collector_role": rc.SCRAPER_ROLE_23,
        "collection_method": "capture_page.py",
        "collected_at": "2026-01-01T00:01:00Z",
        "authorization": {"approved": True, "scope": "Public documentation"},
        "status": "ready_for_verification",
        "page": {key: page[key] for key in ("source_id", "final_url", "sha256", "fetched_at")},
        "evidence_cards": [{
            "claim_id": "C001",
            "evidence_id": "E001",
            "source_id": "S001",
            "url": page["final_url"],
            "tier": "Tier-1",
            "date": "2026-01-01",
            "cluster_id": "CL001",
            "relationship": "supports",
            "exact_quotation": quote,
        }],
    }
    return page, handoff


class VerdictHardeningTests(unittest.TestCase):
    def test_single_tier1_numeric_cannot_be_confirmed_at_threshold(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "numeric",
            "verification_status": "Confirmed", "source_ids": ["S001"],
            "supporting_evidence_ids": ["E001"], "supporting_quote": "quoted",
            "numerical_audit": {"performed": True, "passed": True, "discrepancies": [], "reproduction_status": "Independently recalculated"},
        }
        sources = [{"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"}]
        evidence = [{"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports", "exact_quotation": "quoted"}]
        quotes = [{"claim_id": "C001", "evidence_id": "E001", "status": "match", "verified": True, "quarantine_required": False}]
        score = rc.score_confidence(claim, sources, evidence, quotes, RUBRIC, "2026-01-01")
        self.assertEqual(score["claim_confidence"], 0.70, score)
        claim["claim_confidence"] = score["claim_confidence"]
        result = rc.check_verdict(claim, sources, evidence, quotes, RUBRIC, "2026-01-01", [support_review(claim)])
        self.assertNotIn("Confirmed", result["allowed_verdicts"])
        self.assertTrue(any("at least two independent" in error for error in result["errors"]), result)

    def test_missing_and_partial_support_votes_block_confirmed(self):
        claim = {
            "claim_id": "C001", "claim_text": "Engine supports quantization.", "claim_type": "definitional",
            "verification_status": "Confirmed", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports", "exact_quotation": "quoted"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
        ]
        quotes = [{"claim_id": "C001", "evidence_id": "E001", "status": "match", "verified": True, "quarantine_required": False}]
        score = rc.score_confidence(claim, sources, evidence, quotes, RUBRIC, "2026-01-01")
        claim["claim_confidence"] = score["claim_confidence"]
        missing = rc.check_verdict(claim, sources, evidence, quotes, RUBRIC, "2026-01-01", [])
        self.assertNotIn("Confirmed", missing["allowed_verdicts"])
        partial = rc.check_verdict(claim, sources, evidence, quotes, RUBRIC, "2026-01-01", [support_review(claim, vote="partial")])
        self.assertNotIn("Confirmed", partial["allowed_verdicts"])
        valid = rc.check_verdict(claim, sources, evidence, quotes, RUBRIC, "2026-01-01", [support_review(claim)])
        self.assertIn("Confirmed", valid["allowed_verdicts"], valid)

    def test_non_confirmed_verdict_still_requires_every_support_vote(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Single Source", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": evidence_id, "claim_id": "C001", "source_id": source_id,
             "support_or_contradiction": "supports", "exact_quotation": "quoted"}
            for evidence_id, source_id in (("E001", "S001"), ("E002", "S002"))
        ]
        quotes = [
            {"claim_id": "C001", "evidence_id": evidence_id, "status": "match",
             "verified": True, "quarantine_required": False}
            for evidence_id in ("E001", "E002")
        ]
        for vote in (None, "partial", "unrelated"):
            with self.subTest(vote=vote):
                reviews = [support_review(claim, "E001")]
                if vote is not None:
                    reviews.append(support_review(claim, "E002", vote))
                result = rc.check_verdict(
                    claim, sources, evidence, quotes, RUBRIC, "2026-01-01", reviews,
                )
                self.assertFalse(result["confirmed_requirements_met"], result)
                self.assertNotIn("Confirmed", result["allowed_verdicts"], result)
                self.assertNotIn("Single Source", result["allowed_verdicts"], result)
                self.assertIn("Unverified", result["allowed_verdicts"], result)

        valid = rc.check_verdict(
            claim, sources, evidence, quotes, RUBRIC, "2026-01-01",
            [support_review(claim, "E001"), support_review(claim, "E002")],
        )
        self.assertTrue(valid["confirmed_requirements_met"], valid)
        self.assertIn("Confirmed", valid["allowed_verdicts"], valid)
        self.assertIn("Single Source", valid["allowed_verdicts"], valid)

    def test_partial_and_unrelated_votes_do_not_earn_support(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Unverified", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"],
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-2", "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": evidence_id, "claim_id": "C001", "source_id": source_id,
             "support_or_contradiction": "supports", "exact_quotation": "quoted"}
            for evidence_id, source_id in (("E001", "S001"), ("E002", "S002"))
        ]
        for vote in ("partial", "unrelated"):
            with self.subTest(vote=vote):
                score = rc.score_confidence(
                    claim, sources, evidence, [], RUBRIC, "2026-01-01",
                    quote_support_results=[
                        support_review(claim, "E001", vote), support_review(claim, "E002"),
                    ],
                )
                self.assertEqual(score["supporting_cluster_ids"], ["CL002"], score)
                self.assertEqual(score["independent_cluster_count"], 1, score)
                self.assertEqual(score["non_supporting_evidence_ids"], ["E001"], score)
                self.assertFalse(score["primary_tier1"], score)
                self.assertEqual(score["claim_confidence"], 0.20, score)
                self.assertNotIn("CL001", score["score_explanation"]["supporting_clusters"], score)

        control = rc.score_confidence(
            claim, sources, evidence, [], RUBRIC, "2026-01-01",
            quote_support_results=[support_review(claim, "E001"), support_review(claim, "E002")],
        )
        self.assertEqual(control["supporting_cluster_ids"], ["CL001", "CL002"], control)
        self.assertTrue(control["primary_tier1"], control)
        self.assertEqual(control["claim_confidence"], 0.70, control)

    def test_evidence_vote_cannot_be_overridden_by_support_review(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Single Source", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
        ]
        quotes = [
            {"claim_id": "C001", "evidence_id": evidence_id, "status": "match",
             "verified": True, "quarantine_required": False}
            for evidence_id in ("E001", "E002")
        ]
        for vote in ("partial", "unrelated"):
            with self.subTest(vote=vote):
                evidence = [
                    {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
                     "support_or_contradiction": "supports", "exact_quotation": "quoted",
                     "support_vote": vote},
                    {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002",
                     "support_or_contradiction": "supports", "exact_quotation": "quoted"},
                ]
                result = rc.check_verdict(
                    claim, sources, evidence, quotes, RUBRIC, "2026-01-01",
                    [support_review(claim, "E001"), support_review(claim, "E002")],
                )
                self.assertFalse(result["support_votes_ok"], result)
                self.assertFalse(result["confirmed_requirements_met"], result)
                self.assertNotIn("Single Source", result["allowed_verdicts"], result)
                self.assertNotIn("Confirmed", result["allowed_verdicts"], result)

    def test_claim_level_partial_vote_excludes_support(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Single Source", "source_ids": ["S001"],
            "supporting_evidence_ids": ["E001"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
             "support_or_contradiction": "supports"},
        ]
        review = support_review(claim, evidence_id=None, vote="partial")
        support = rc.check_quote_support(claim, evidence, [review])
        self.assertFalse(support["all_supporting_quotes_supported"], support)
        score = rc.score_confidence(
            claim, sources, evidence, [], RUBRIC, "2026-01-01",
            quote_support_results=support["reviews"],
        )
        self.assertEqual(score["non_supporting_evidence_ids"], ["E001"], score)
        self.assertEqual(score["supporting_cluster_ids"], [], score)
        self.assertEqual(score["independent_cluster_count"], 0, score)
        self.assertFalse(score["primary_tier1"], score)
        self.assertEqual(score["claim_confidence"], 0.0, score)

        control_review = support_review(claim, evidence_id=None, vote="supports")
        control_support = rc.check_quote_support(claim, evidence, [control_review])
        control = rc.score_confidence(
            claim, sources, evidence, [], RUBRIC, "2026-01-01",
            quote_support_results=control_support["reviews"],
        )
        self.assertEqual(control["supporting_cluster_ids"], ["CL001"], control)
        self.assertEqual(control["claim_confidence"], 0.50, control)

    def test_distinct_claim_quote_also_requires_support_review(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Single Source", "supporting_quote": "claim quotation",
        }
        evidence = [{
            "evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
            "support_or_contradiction": "supports", "exact_quotation": "evidence quotation",
        }]
        evidence_review = dict(
            support_review(claim, "E001"), exact_quotation="evidence quotation",
        )
        incomplete = rc.check_quote_support(claim, evidence, [evidence_review])
        self.assertEqual(incomplete["supporting_quote_count"], 2, incomplete)
        self.assertFalse(incomplete["all_supporting_quotes_supported"], incomplete)
        self.assertIn("claim quotation", incomplete["unsupported_quote_ids"], incomplete)

        claim_review = dict(
            support_review(claim, evidence_id=None), exact_quotation="claim quotation",
        )
        complete = rc.check_quote_support(claim, evidence, [evidence_review, claim_review])
        self.assertTrue(complete["all_supporting_quotes_supported"], complete)
        self.assertTrue(complete["valid"], complete)

    def test_no_quote_does_not_quarantine_but_blocks_positive_verdicts(self):
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Confirmed", "source_ids": ["S001"],
            "supporting_evidence_ids": ["E001"],
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
        ]
        evidence = [{
            "evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
            "support_or_contradiction": "supports",
        }]
        page = rc.make_page_snapshot(
            "saved page", "https://example.com/a", "2026-01-01T00:00:00Z", source_id="S001",
        )
        quote_result = rc.check_quotes([claim], [page])[0]
        self.assertEqual(quote_result["status"], "no_quote", quote_result)
        self.assertFalse(quote_result["quarantine_required"], quote_result)

        result = rc.check_verdict(
            claim, sources, evidence, [quote_result], RUBRIC, "2026-01-01",
        )
        self.assertEqual(result["score"], 0.50, result)
        self.assertFalse(result["score_result"]["quarantined"], result)
        self.assertFalse(result["confirmed_requirements_met"], result)
        self.assertNotIn("Confirmed", result["allowed_verdicts"], result)
        self.assertNotIn("Single Source", result["allowed_verdicts"], result)
        self.assertIn("Unverified", result["allowed_verdicts"], result)

        unverified = rc.check_verdict(
            dict(claim, verification_status="Unverified"),
            sources, evidence, [quote_result], RUBRIC, "2026-01-01",
        )
        self.assertEqual(unverified["score"], 0.50, unverified)
        self.assertEqual(unverified["errors"], [], unverified)

    def test_two_sources_without_quotes_cannot_be_confirmed(self):
        base_claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Confirmed", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"],
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": evidence_id, "claim_id": "C001", "source_id": source_id,
             "support_or_contradiction": "supports"}
            for evidence_id, source_id in (("E001", "S001"), ("E002", "S002"))
        ]
        page = rc.make_page_snapshot(
            "saved page", "https://example.com/a", "2026-01-01T00:00:00Z", source_id="S001",
        )
        quote_result = rc.check_quotes([base_claim], [page])[0]
        self.assertEqual(quote_result["status"], "no_quote", quote_result)
        self.assertFalse(quote_result["quarantine_required"], quote_result)

        for status in ("Confirmed", "Single Source", "Unverified"):
            with self.subTest(status=status):
                claim = dict(base_claim, verification_status=status)
                result = rc.check_verdict(
                    claim, sources, evidence, [quote_result], RUBRIC, "2026-01-01",
                )
                self.assertEqual(result["score"], 0.80, result)
                self.assertFalse(result["confirmed_requirements_met"], result)
                self.assertNotIn("Confirmed", result["allowed_verdicts"], result)
                self.assertNotIn("Single Source", result["allowed_verdicts"], result)
                self.assertIn("Unverified", result["allowed_verdicts"], result)
                if status == "Unverified":
                    self.assertEqual(result["errors"], [], result)

    def test_fuzzy_quote_cannot_be_single_source(self):
        quote = "Rust is a programming language. It is designed for performance, reliability, and productivity on many different platforms and use cases."
        page_text = "C is a programming language. It is designed for performance, reliability, and productivity on many different platforms and use cases."
        claim = {
            "claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "definitional",
            "verification_status": "Single Source", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": quote,
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": evidence_id, "claim_id": "C001", "source_id": source_id,
             "support_or_contradiction": "supports"}
            for evidence_id, source_id in (("E001", "S001"), ("E002", "S002"))
        ]
        page = rc.make_page_snapshot(
            page_text, "https://example.com/a", "2026-01-01T00:00:00Z", source_id="S001",
        )
        quote_result = rc.check_quotes([claim], [page])[0]
        self.assertEqual(quote_result["status"], "fuzzy_match", quote_result)
        self.assertTrue(quote_result["quarantine_required"], quote_result)
        review = dict(support_review(claim, evidence_id=None), exact_quotation=quote)
        result = rc.check_verdict(
            claim, sources, evidence, [quote_result], RUBRIC, "2026-01-01", [review],
        )
        self.assertNotIn("Confirmed", result["allowed_verdicts"], result)
        self.assertNotIn("Single Source", result["allowed_verdicts"], result)
        self.assertIn("Unverified", result["allowed_verdicts"], result)

    def test_quote_review_marks_missing_named_subject_partial(self):
        claim = {
            "claim_id": "C001", "claim_text": "Linus Torvalds is the creator of Git.",
            "verification_status": "Confirmed",
        }
        quote = "the creator of Git"
        evidence = [{
            "evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
            "support_or_contradiction": "supports", "exact_quotation": quote,
        }]
        review = {
            "claim_id": "C001", "evidence_id": "E001", "claim_text": claim["claim_text"],
            "exact_quotation": quote, "support_vote": "supports", "rationale": "Synthetic review",
            "context_id": "fresh-subject-review", "separate_context": True,
            "reviewed_at": "2026-01-01T00:00:00Z",
        }
        result = rc.check_quote_support(claim, evidence, [review])
        self.assertEqual(result["reviews"][0]["support_vote"], "partial")
        self.assertEqual(result["reviews"][0]["exact_quotation"], quote)
        self.assertEqual(review["support_vote"], "supports")
        self.assertFalse(result["valid"])
        self.assertTrue(result["review_required"])

        full_quote = "Linus Torvalds is the creator of Git"
        evidence[0]["exact_quotation"] = full_quote
        positive = rc.check_quote_support(claim, evidence, [dict(review, exact_quotation=full_quote)])
        self.assertTrue(positive["valid"], positive)
        self.assertEqual(positive["reviews"][0]["support_vote"], "supports")

        generic_claim = dict(claim, claim_text="Engine A supports quantization.")
        generic_quote = "supports quantization"
        generic_result = rc.check_quote_support(
            generic_claim,
            [dict(evidence[0], exact_quotation=generic_quote)],
            [dict(review, claim_text=generic_claim["claim_text"], exact_quotation=generic_quote)],
        )
        self.assertEqual(generic_result["reviews"][0]["support_vote"], "partial")

        capitalized_claim = dict(
            claim, claim_text="Under the hood, Programs supports quantization.",
        )
        capitalized_quote = "supports quantization"
        capitalized_result = rc.check_quote_support(
            capitalized_claim,
            [dict(evidence[0], exact_quotation=capitalized_quote)],
            [dict(review, claim_text=capitalized_claim["claim_text"], exact_quotation=capitalized_quote)],
        )
        self.assertEqual(capitalized_result["reviews"][0]["support_vote"], "supports")
        self.assertNotIn("missing_subject", capitalized_result["reviews"][0])

        explicit_claim = dict(
            claim, claim_text="Linus is the creator of Git.", subject="Linus",
        )
        explicit_quote = "the creator of Git"
        explicit_result = rc.check_quote_support(
            explicit_claim,
            [dict(evidence[0], exact_quotation=explicit_quote)],
            [dict(review, claim_text=explicit_claim["claim_text"], exact_quotation=explicit_quote)],
        )
        self.assertEqual(explicit_result["reviews"][0]["support_vote"], "partial")

    def test_scope_table_is_required_for_dispute_and_penalty(self):
        claim = {
            "claim_id": "C001", "claim_text": "Engine is 2x faster.", "claim_type": "numeric",
            "verification_status": "Disputed", "source_ids": ["S001", "S002", "S003"],
            "supporting_evidence_ids": ["E001", "E002"], "contradicting_evidence_ids": ["E003"],
            "scope_match": "match", "scope_comparison": {"status": "match", "rationale": "Same workload"},
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
            {"source_id": "S003", "tier": "Tier-2", "independence_cluster_id": "CL003"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
            {"evidence_id": "E003", "claim_id": "C001", "source_id": "S003", "support_or_contradiction": "contradicts", "scope_match": "match"},
        ]
        score = rc.score_confidence(claim, sources, evidence, [], RUBRIC, "2026-01-01")
        self.assertEqual(score["contradicting_cluster_count"], 0)
        result = rc.check_verdict(claim, sources, evidence, [], RUBRIC, "2026-01-01", [])
        self.assertNotIn("Disputed", result["allowed_verdicts"])
        claim["scope_details"] = {"workload": "A"}
        evidence[2]["scope_details"] = {"workload": "A"}
        scored = rc.score_confidence(claim, sources, evidence, [], RUBRIC, "2026-01-01")
        self.assertEqual(scored["contradicting_cluster_count"], 1)
        result = rc.check_verdict(claim, sources, evidence, [], RUBRIC, "2026-01-01", [])
        self.assertIn("Disputed", result["allowed_verdicts"], result)

    def test_transitive_dependencies_and_cycles(self):
        claims = [
            {"claim_id": "C001", "verification_status": "Rejected"},
            {"claim_id": "C002", "verification_status": "Confirmed", "depends_on_claim_ids": ["C001"], "dependency_type": "requires"},
            {"claim_id": "C003", "verification_status": "Confirmed", "depends_on_claim_ids": ["C002"], "dependency_type": "requires"},
        ]
        result = rc.check_dependencies(claims)
        self.assertEqual(result["re_evaluation_required"], ["C002", "C003"])
        self.assertFalse(result["valid"])
        cycle = rc.check_dependencies([
            {"claim_id": "C001", "depends_on_claim_ids": ["C002"]},
            {"claim_id": "C002", "depends_on_claim_ids": ["C001"]},
        ])
        self.assertTrue(cycle["cycles"])
        self.assertFalse(cycle["valid"])

    def test_invalid_verdict_commit_leaves_input_unchanged(self):
        claim = {"claim_id": "C001", "claim_text": "Value is 2.", "claim_type": "numeric", "verification_status": "Single Source", "source_ids": ["S001"]}
        original = json.loads(json.dumps(claim))
        result = rc.commit_verdict(claim, [], [], [], RUBRIC, "2026-01-01", "Confirmed")
        self.assertFalse(result["valid"])
        self.assertEqual(claim, original)


class HardeningTests(unittest.TestCase):
    def test_url_guard(self):
        self.assertEqual(hard.url_security_errors("https://example.com/docs"), [])
        for url in ("file:///etc/passwd", "http://127.0.0.1/a", "http://localhost/a", "https://user:pass@example.com/a", "https://169.254.169.254/latest"):
            self.assertTrue(hard.url_security_errors(url), url)
        chain = hard.check_url_chain(["https://example.com/a", "http://10.0.0.1/b"])
        self.assertTrue(chain[1]["errors"])

    def test_secret_scan_and_write_guard(self):
        self.assertEqual(hard.scan_secret_text("ordinary research text"), [])
        self.assertTrue(hard.scan_secret_text('api_key: "abcdefghijk"'))
        self.assertTrue(hard.scan_secret_text("ghp_abcdefghijklmnopqrstuvwxyz"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            target = Path(temporary_directory) / "state.json"
            with self.assertRaises(ValueError):
                rc.write_json(target, {"api_key": "abcdefghijk"})
            self.assertFalse(target.exists())

    def test_budget_usage_and_cost_status(self):
        budget = hard.default_budget()
        budget = hard.record_budget_usage(budget, {"search_requests": 2, "llm_calls": 1, "cost_status": "unavailable", "cost_reason": "No meter"})
        self.assertTrue(hard.budget_status(budget)["valid"])
        self.assertEqual(budget["usage"]["search_requests"], 2)
        self.assertEqual(budget["cost"]["status"], "unavailable")
        budget = hard.record_budget_usage(budget, {"cost": 1.25})
        self.assertEqual(budget["cost"]["status"], "metered")
        self.assertEqual(budget["cost"]["amount"], 1.25)
        budget["usage"]["search_requests"] = 1000
        self.assertFalse(hard.budget_status(budget)["valid"])

    def test_fetch_policy_paths_and_rate_limit(self):
        policy = {"hosts": {"example.com": {"allowed_paths": ["/docs"], "min_interval_seconds": 60}}}
        updated, first = hard.apply_fetch_policy(policy, "https://example.com/docs/a", "2026-01-01T00:00:00Z")
        self.assertTrue(first["allowed"], first)
        second = hard.fetch_policy_decision(updated, "https://example.com/docs/b", "2026-01-01T00:00:30Z")
        self.assertFalse(second["allowed"])
        _, path_denied = hard.apply_fetch_policy(policy, "https://example.com/private", "2026-01-01T00:00:00Z")
        self.assertFalse(path_denied["allowed"])

    def test_agent_log_and_judge_context(self):
        sequential = hard.make_agent_job("J1", "search", "ctx-1", False, False, timestamp="2026-01-01T00:00:00Z")
        result = hard.check_agent_log([sequential])
        self.assertEqual(result["execution_mode"], "sequential_role_based")
        delegated = hard.make_agent_job("J2", "evidence-judge", "ctx-2", True, True, agent_id="A2", timestamp="2026-01-01T00:00:00Z")
        result = hard.check_agent_log([sequential, delegated], claimed_agent_count=2)
        self.assertEqual(result["execution_mode"], "multi_agent_logged")
        self.assertFalse(result["autonomous_21_agent_claim_supported"])
        self.assertFalse(hard.check_agent_log([delegated], claimed_agent_count=2)["valid"])
        errors = hard.check_judge_input([{"persuasion": "argument"}], require_context_proof=True)
        self.assertTrue(errors)

    def test_reproduction_protocol_validation(self):
        record = {
            "schema_version": hard.SCHEMA_VERSION,
            "reproduction_id": "R1", "claim_id": "C001",
            "protocol": {"commands": ["python -c 'print(1)'"]},
            "environment": {"python": "3.12"}, "dependency_hashes": {"pkg": "sha256:" + "b" * 64},
            "dependencies_pinned": True, "network_disabled": True, "secrets_available": False,
            "timeout_seconds": 60, "read_only_inputs": True, "authorization": {"approved": True},
            "execution_log_sha256": "a" * 64,
        }
        self.assertEqual(hard.validate_reproduction(record), [])
        record["network_disabled"] = False
        self.assertTrue(hard.validate_reproduction(record))

    def test_schema_migration_and_temporal_handling(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory) / "source"
            source.mkdir()
            (source / "claims.jsonl").write_text('{"claim_id":"C001"}\n', encoding="utf-8")
            destination = Path(temporary_directory) / "migrated"
            manifest = rc.migrate_state(source, destination)
            migrated = rc.load_jsonl(destination / "claims.jsonl")
            self.assertEqual(migrated[0]["schema_version"], hard.SCHEMA_VERSION)
            self.assertNotIn("schema_version", rc.load_jsonl(source / "claims.jsonl")[0])
            self.assertEqual(manifest["target_schema_version"], hard.SCHEMA_VERSION)
        self.assertEqual(hard.parse_temporal("2026-03")["precision"], "month")
        self.assertEqual(hard.normalize_utc_timestamp("2026-03-15T10:00:00+02:00"), "2026-03-15T08:00:00Z")

    def test_freshness_windows_and_partial_dates(self):
        claim = {"claim_id": "C001", "claim_type": "numeric", "retrieved_at": "2025-01-01"}
        rules = {"numeric": {"window_days": 90}, "historical": {"window_days": None}}
        self.assertTrue(rc.freshness_status(claim, [], [], "2026-01-01", rules)["stale"])
        historical = dict(claim, claim_type="historical")
        self.assertFalse(rc.freshness_status(historical, [], [], "2026-01-01", rules)["stale"])
        partial = {"claim_id": "C002", "valid_as_of": "2026-03"}
        self.assertFalse(rc.freshness_status(partial, [], [], "2026-03-15")["stale"])
        self.assertTrue(rc.freshness_status(partial, [], [], "2026-04-01")["stale"])

    def test_triage_requires_exact_quote(self):
        claim = {"claim_id": "C001", "claim_type": "definitional", "source_ids": ["S001"]}
        sources = [{"source_id": "S001", "primary_source": True}]
        fuzzy = [{"claim_id": "C001", "status": "fuzzy_match", "verified": False}]
        exact = [{"claim_id": "C001", "status": "match", "verified": True, "quarantine_required": False}]
        self.assertEqual(rc.triage_decision(claim, sources, fuzzy)["path"], "standard")
        self.assertEqual(rc.triage_decision(claim, sources, exact)["path"], "fast_path")

    def test_cluster_reasons_and_three_source_cycle(self):
        sources = [
            {"source_id": "S001", "cites_source_ids": ["S002"], "text": "same text"},
            {"source_id": "S002", "cites_source_ids": ["S003"], "text": "same text"},
            {"source_id": "S003", "cites_source_ids": ["S001"], "text": "same text"},
        ]
        result = rc.cluster_sources(sources)
        self.assertEqual(set(result["quarantined_source_ids"]), {"S001", "S002", "S003"})
        self.assertTrue(result["citation_cycles"])
        self.assertTrue(result["text_overlaps"])
        self.assertTrue(any("circular citation" in reason for reasons in result["cluster_reasons"].values() for reason in reasons))

    def test_report_view_and_dependency_graph(self):
        claims = [
            {"claim_id": "C001", "verification_status": "Rejected", "claim_confidence": 0.0},
            {"claim_id": "C002", "verification_status": "Unverified", "claim_confidence": 0.2, "depends_on_claim_ids": ["C001"]},
        ]
        view = rc.build_report_view({"topic": "test"}, claims)
        self.assertEqual(view["verdict_dashboard"]["counts"]["Rejected"], 1)
        self.assertIn("C001 --> C002", view["dependency_graph_mm"])
        self.assertEqual(view["claims_table"][1]["claim_id"], "C002")

    def test_deterministic_score_and_caps(self):
        claim = {
            "claim_id": "C001", "claim_text": "Engine is 2x faster.", "claim_type": "numeric",
            "verification_status": "Disputed", "source_ids": ["S001", "S002", "S003"],
            "supporting_evidence_ids": ["E001", "E002"], "contradicting_evidence_ids": ["E003"],
            "scope_match": "match", "scope_details": {"workload": "A"},
            "scope_comparison": {"status": "match", "rationale": "Same workload"},
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
            {"source_id": "S003", "tier": "Tier-2", "independence_cluster_id": "CL003"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
            {"evidence_id": "E003", "claim_id": "C001", "source_id": "S003", "support_or_contradiction": "contradicts", "scope_details": {"workload": "A"}},
        ]
        first = rc.score_confidence(claim, sources, evidence, [], RUBRIC, "2026-01-01")
        second = rc.score_confidence(claim, sources, evidence, [], RUBRIC, "2026-01-01")
        self.assertEqual(first, second)
        self.assertLessEqual(first["claim_confidence"], 0.60)
        self.assertEqual(first["contradicting_cluster_count"], 1)

    def test_mutation_audit_catches_verdict_quote_and_cluster_changes(self):
        claim = {
            "claim_id": "C001", "claim_text": "Engine supports quantization.", "claim_type": "definitional",
            "verification_status": "Confirmed", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "independence_cluster_id": "CL002"},
        ]
        evidence = [
            {"evidence_id": "E001", "claim_id": "C001", "source_id": "S001", "support_or_contradiction": "supports", "exact_quotation": "quoted"},
            {"evidence_id": "E002", "claim_id": "C001", "source_id": "S002", "support_or_contradiction": "supports"},
        ]
        quotes = [{"claim_id": "C001", "evidence_id": "E001", "status": "match", "verified": True, "quarantine_required": False}]
        score = rc.score_confidence(claim, sources, evidence, quotes, RUBRIC, "2026-01-01")
        claim["claim_confidence"] = score["claim_confidence"]
        reviews = [support_review(claim)]
        valid = rc.check_verdict(claim, sources, evidence, quotes, RUBRIC, "2026-01-01", reviews)
        self.assertIn("Confirmed", valid["allowed_verdicts"], valid)
        bad_quote = rc.check_verdict(claim, sources, evidence, [dict(quotes[0], verified=False)], RUBRIC, "2026-01-01", reviews)
        self.assertTrue(bad_quote["errors"])
        bad_cluster = rc.check_verdict(claim, [sources[0], dict(sources[1], independence_cluster_id="CL001")], evidence, quotes, RUBRIC, "2026-01-01", reviews)
        self.assertNotIn("Confirmed", bad_cluster["allowed_verdicts"])
        bad_verdict = rc.check_verdict(dict(claim, verification_status="Rejected"), sources, evidence, quotes, RUBRIC, "2026-01-01", reviews)
        self.assertTrue(bad_verdict["errors"])

    def test_source_provenance_audit(self):
        sources = [{"source_id": "S001", "tier": "Tier-1", "independence_cluster_id": "CL001"}]
        result = rc.check_source_provenance(sources)
        self.assertFalse(result["valid"])
        sources[0]["source_category"] = "official documentation"
        sources[0]["cluster_reason"] = "Independent official source"
        self.assertTrue(rc.check_source_provenance(sources)["valid"])

    def test_review_scope_prevents_cross_pack_reuse(self):
        reviews = [{"pack_id": "F001", "claim_id": "C001"}, {"pack_id": "F002", "claim_id": "C001"}]
        self.assertEqual(len(rc._scoped_reviews(reviews, "F001")), 1)
        with self.assertRaises(ValueError):
            rc._scoped_reviews(reviews)

    def test_sequential_review_sheet_export_is_blank_and_blind(self):
        claim = {
            "claim_id": "C001", "claim_text": "Linus Torvalds is the creator of Git.",
            "claim_type": "definitional", "verification_status": "Confirmed",
            "claim_confidence": 0.99, "source_ids": ["S001"],
            "supporting_evidence_ids": ["E001"], "supporting_quote": "the creator of Git",
        }
        evidence = [{
            "evidence_id": "E001", "claim_id": "C001", "source_id": "S001",
            "support_or_contradiction": "supports", "exact_quotation": "the creator of Git",
        }]
        source = {
            "source_id": "S001", "original_url": "https://example.com/git",
            "final_url": "https://example.com/git", "tier": "Tier-1",
            "independence_cluster_id": "CL001",
        }
        quote_result = {
            "claim_id": "C001", "evidence_id": "E001", "status": "match",
            "verified": True, "quarantine_required": False,
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claims_path = root / "claims.jsonl"
            evidence_path = root / "evidence.jsonl"
            sources_path = root / "sources.jsonl"
            quotes_path = root / "quote-results.json"
            output_path = root / "review-sheet.json"
            markdown_path = root / "review-sheet.md"
            rc.write_jsonl(claims_path, [claim])
            rc.write_jsonl(evidence_path, evidence)
            rc.write_jsonl(sources_path, [source])
            rc.write_json(quotes_path, [quote_result])
            with redirect_stdout(io.StringIO()):
                exit_code = rc.main([
                    "export-review-sheet", "--claims", str(claims_path),
                    "--evidence", str(evidence_path), "--sources", str(sources_path),
                    "--quote-results", str(quotes_path), "--output", str(output_path),
                    "--markdown-output", str(markdown_path),
                ])
            self.assertEqual(exit_code, 0)
            sheet = rc.load_json(output_path)
            self.assertEqual(sheet["execution_mode"], "sequential_role_based")
            self.assertTrue(sheet["thresholds_unchanged"])
            self.assertEqual([step["order"] for step in sheet["sequential_plan"]], [1, 2, 3, 4])
            self.assertEqual(len(sheet["quote_reviews"]), 1)
            review = sheet["quote_reviews"][0]
            self.assertEqual(review["exact_quotation"], "the creator of Git")
            self.assertIsNone(review["support_vote"])
            self.assertIsNone(review["context_id"])
            self.assertIsNone(review["reviewed_at"])
            self.assertTrue(review["quote_check"]["checked"])
            self.assertNotIn("verification_status", sheet["claims"][0])
            self.assertNotIn("claim_confidence", sheet["claims"][0])
            self.assertEqual(sheet["missing_quotes"], [])
            markdown = markdown_path.read_text(encoding="utf-8")
            self.assertTrue(sheet["claims"][0]["source_follow_up_required"])
            self.assertIn("## Source follow-up", markdown)
            self.assertIn("Exact quotation: the creator of Git", markdown)
            self.assertIn("Support vote: _pending_", markdown)

    def test_review_sheet_marks_missing_quote_without_inventing_one(self):
        claim = {
            "claim_id": "C002", "claim_text": "A claim without a quotation.",
            "claim_type": "definitional", "source_ids": ["S002"],
            "supporting_evidence_ids": ["E002"],
        }
        evidence = [{
            "evidence_id": "E002", "claim_id": "C002", "source_id": "S002",
            "support_or_contradiction": "supports",
        }]
        sheet = rc.build_review_sheet(
            [claim], evidence, [],
            [{"claim_id": "C002", "status": "no_quote", "verified": False, "quarantine_required": False}],
        )
        self.assertEqual(sheet["quote_reviews"], [])
        self.assertEqual(sheet["missing_quotes"], [{"claim_id": "C002", "reason": "no_quote"}])
        self.assertEqual(sheet["claims"][0]["quote_status"], "no_quote")

    def test_record_agent_job_appends_sequential_audit_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            agents_path = Path(temporary_directory) / "agents.jsonl"
            base_arguments = [
                "record-agent-job", "--agents", str(agents_path),
                "--timestamp", "2026-01-01T00:00:00Z",
            ]
            with redirect_stdout(io.StringIO()):
                first = rc.main(base_arguments + [
                    "--job-id", "J1", "--role", "08 Checker A",
                    "--context-id", "ctx-1",
                ])
            self.assertEqual(first, 0)
            with redirect_stdout(io.StringIO()):
                second = rc.main(base_arguments + [
                    "--job-id", "J2", "--role", "09 Checker B",
                    "--context-id", "ctx-2", "--separate-context",
                ])
            self.assertEqual(second, 0)
            records = rc.load_jsonl(agents_path)
            self.assertEqual(len(records), 2)
            self.assertTrue(all(record["delegated"] is False for record in records))
            audit = hard.check_agent_log(records)
            self.assertEqual(audit["execution_mode"], "sequential_role_based")
            before_duplicate = agents_path.read_bytes()
            with redirect_stdout(io.StringIO()):
                duplicate = rc.main(base_arguments + [
                    "--job-id", "J1", "--role", "08 Checker A",
                    "--context-id", "ctx-1",
                ])
            self.assertEqual(duplicate, 1)
            self.assertEqual(agents_path.read_bytes(), before_duplicate)

    def test_claim_routing_and_execution_gated_scoring(self):
        routed, sources, evidence, quotes = make_fast_case()
        self.assertEqual(routed["verification_path"], verify.FAST_PATH)
        self.assertEqual(routed["risk_classification"], "low")
        self.assertEqual(routed["complexity_classification"], "low")
        self.assertNotIn("independent_defender_review", routed["mandatory_checks"])

        numeric = dict(routed, claim_id="C002", claim_type="numeric", verification_path=None)
        self.assertEqual(rc.route_claim(numeric, sources, [])["verification_path"], verify.FULL_PATH)
        for flag in ("contested", "high_stakes", "technically_complex"):
            with self.subTest(flag=flag):
                claim = dict(routed, claim_id="C003", verification_path=None, **{flag: True})
                self.assertEqual(rc.route_claim(claim, sources, quotes)["verification_path"], verify.FULL_PATH)

        without_execution = rc.score_confidence(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
        )
        self.assertEqual(without_execution["claim_confidence"], 0.0, without_execution)
        self.assertEqual(without_execution["independent_cluster_count"], 0, without_execution)
        self.assertFalse(without_execution["quote_verified"], without_execution)

        records = passed_records(routed, include_final=False)
        with_execution = rc.score_confidence(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
            execution_results=records,
        )
        self.assertEqual(with_execution["claim_confidence"], 0.60, with_execution)
        self.assertEqual(with_execution["independent_cluster_count"], 1, with_execution)
        verdict = rc.check_verdict(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
            quote_support_results=[support_review(routed)], execution_results=records,
        )
        self.assertIn("Single Source", verdict["allowed_verdicts"], verdict)
        self.assertEqual(verdict["errors"], [], verdict)
        blocked = rc.check_verdict(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
            quote_support_results=[support_review(routed)], execution_results=[],
        )
        self.assertNotIn("Single Source", blocked["allowed_verdicts"], blocked)
        self.assertIn("Unverified", blocked["allowed_verdicts"], blocked)

    def test_full_path_requires_independent_review_contexts(self):
        claim = {
            "claim_id": "C002", "claim_text": "Value is 2.", "claim_type": "numeric",
            "verification_status": "Unverified", "source_ids": ["S001", "S002"],
            "supporting_evidence_ids": ["E001", "E002"], "supporting_quote": "quoted",
        }
        sources = [
            {"source_id": "S001", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL001"},
            {"source_id": "S002", "tier": "Tier-1", "primary_source": True, "independence_cluster_id": "CL002"},
        ]
        routed = rc.route_claims([claim], sources, [])[0]
        self.assertEqual(routed["verification_path"], verify.FULL_PATH)
        records = passed_records(routed)
        for record in records:
            if record["check_id"] == "independent_defender_review":
                record["agent_job_id"] = "J-D"
            elif record["check_id"] == "independent_prosecutor_review":
                record["agent_job_id"] = "J-P"
        agents = []
        for job_id, role, agent_id, context_id in (
            ("J-D", "Defender", "A-D", "ctx-d"),
            ("J-P", "Prosecutor", "A-P", "ctx-p"),
        ):
            agent = hard.make_agent_job(
                job_id=job_id, role=role, context_id=context_id,
                separate_context=True, delegated=True, agent_id=agent_id,
                timestamp="2026-01-01T00:00:00Z",
            )
            agent["context_isolation_verified"] = True
            agents.append(agent)
        audit = verify.audit_claim_execution(routed, records, agents)
        self.assertEqual(audit["status"], "complete", audit)
        self.assertEqual(audit["errors"], [], audit)

        sequential_agents = [
            dict(agent, delegated=False, context_isolation_verified=False)
            for agent in agents
        ]
        blocked = verify.audit_claim_execution(routed, records, sequential_agents)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertTrue(any("sequential role-playing" in error for error in blocked["errors"]), blocked)

    def test_completion_gate_discloses_incomplete_and_limitations(self):
        routed, _, _, _ = make_fast_case()
        records = passed_records(routed)
        original_report = {"topic": "test", "limitations": ["original limitation"]}
        complete = verify.check_verification_completion([routed], records, report=original_report)
        self.assertTrue(complete["valid"], complete)
        self.assertEqual(complete["status"], "complete", complete)
        self.assertTrue(complete["full_verification_complete"], complete)
        self.assertNotIn("verification_completion", original_report)
        self.assertEqual(complete["report"]["verification_completion"]["status"], "complete")

        incomplete = verify.check_verification_completion([routed], records[:-1], report=original_report)
        self.assertFalse(incomplete["valid"], incomplete)
        self.assertEqual(incomplete["status"], "incomplete", incomplete)
        self.assertTrue(any("incomplete verification" in item for item in incomplete["disclosure"]), incomplete)
        self.assertIn("original limitation", incomplete["report"]["limitations"])

        failed_records = json.loads(json.dumps(records))
        for record in failed_records:
            if record["check_id"] == "quote_verification":
                record["status"] = "failed"
                record["failure_reason"] = "quotation unavailable"
                record["result"] = {"error": "quotation unavailable"}
        limited = verify.check_verification_completion([routed], failed_records, report=original_report)
        self.assertTrue(limited["valid"], limited)
        self.assertEqual(limited["status"], "complete_with_limitations", limited)
        self.assertFalse(limited["full_verification_complete"], limited)
        self.assertTrue(any("insufficient evidence" in item for item in limited["disclosure"]), limited)

    def test_execution_and_retrieval_failure_records_are_enforced(self):
        base = {
            "claim_id": "C001", "check_id": "quote_verification", "status": "passed",
            "tool": "check-quotes", "executed_at": "2026-01-01T00:00:00Z",
        }
        self.assertTrue(any("result" in error for error in verify.execution_record_errors(base)))
        failed = dict(base, status="failed", result={"error": "failed"})
        self.assertTrue(any("failure_reason" in error for error in verify.execution_record_errors(failed)))

        primary = {
            "method": "direct-http", "status": "failed", "url": "https://example.com/page",
            "executed_at": "2026-01-01T00:00:00Z", "error": "HTTP 404",
        }
        retrieval = {
            "claim_id": "C001", "check_id": "retrieval_proof", "status": "failed",
            "tool": "capture_page.py", "executed_at": "2026-01-01T00:00:00Z",
            "failure_reason": "HTTP 404", "result": {"attempts": [primary]},
        }
        self.assertTrue(any("alternative attempt" in error for error in verify.execution_record_errors(retrieval)))
        alternative = {
            "method": "approved-reader", "status": "passed", "url": "https://example.com/page",
            "final_url": "https://example.com/page", "executed_at": "2026-01-01T00:01:00Z",
            "text": "retrieved text", "sha256": "a" * 64,
        }
        retrieval["result"]["attempts"].append(alternative)
        self.assertEqual(verify.execution_record_errors(retrieval), [])

    def test_routing_and_completion_cli(self):
        routed, sources, _, quotes = make_fast_case()
        original_claim = {
            key: value for key, value in routed.items()
            if key not in {
                "verification_path", "risk_classification", "complexity_classification",
                "fast_path_eligible", "routing_reason", "mandatory_checks", "routing_version",
                "routing_history",
            }
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claims_path = root / "claims.jsonl"
            routed_path = root / "routed-claims.jsonl"
            sources_path = root / "sources.jsonl"
            quotes_path = root / "quote-results.json"
            results_path = root / "execution-results.jsonl"
            report_path = root / "report.json"
            updated_report_path = root / "report-updated.json"
            audit_path = root / "completion.json"
            rc.write_jsonl(claims_path, [original_claim])
            rc.write_jsonl(sources_path, sources)
            rc.write_json(quotes_path, quotes)
            rc.write_json(report_path, {"topic": "test", "limitations": ["original limitation"]})
            with redirect_stdout(io.StringIO()):
                route_code = rc.main([
                    "route-claims", "--claims", str(claims_path), "--sources", str(sources_path),
                    "--quote-results", str(quotes_path), "--output", str(routed_path),
                ])
            self.assertEqual(route_code, 0)
            routed_from_cli = rc.load_jsonl(routed_path)[0]
            self.assertEqual(routed_from_cli["verification_path"], verify.FAST_PATH)

            for check_id in routed_from_cli["mandatory_checks"]:
                with redirect_stdout(io.StringIO()):
                    record_code = rc.main([
                        "record-verification-result", "--execution-results", str(results_path),
                        "--claim-id", "C001", "--check-id", check_id, "--status", "passed",
                        "--tool", "synthetic-test", "--executed-at", "2026-01-01T00:00:00Z",
                        "--result", '{"ok": true}',
                    ])
                self.assertEqual(record_code, 0, check_id)

            with redirect_stdout(io.StringIO()):
                completion_code = rc.main([
                    "check-verification-completion", "--claims", str(routed_path),
                    "--execution-results", str(results_path), "--report", str(report_path),
                    "--output-report", str(updated_report_path), "--output", str(audit_path),
                ])
            self.assertEqual(completion_code, 0)
            audit = rc.load_json(audit_path)
            self.assertEqual(audit["status"], "complete", audit)
            self.assertTrue(audit["valid"], audit)
            updated_report = rc.load_json(updated_report_path)
            self.assertEqual(updated_report["verification_completion"]["status"], "complete")
            self.assertEqual(rc.load_json(report_path)["limitations"], ["original limitation"])

    def test_single_source_review_explains_missing_checks(self):
        routed, sources, evidence, quotes = make_fast_case()
        records = passed_records(routed, include_final=False)
        verdict = rc.check_verdict(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
            quote_support_results=[support_review(routed)], execution_results=records,
        )
        review = verdict["single_source_review"]
        self.assertTrue(review["evidence_gate_allows_single_source"], verdict)
        self.assertTrue(review["fully_verified"], verdict)
        self.assertTrue(any("second independent cluster" in action for action in review["required_actions"]))

        blocked = rc.check_verdict(
            routed, sources, evidence, quotes, RUBRIC, "2026-01-01",
            quote_support_results=[support_review(routed)], execution_results=[],
        )
        self.assertNotIn("Single Source", blocked["allowed_verdicts"], blocked)
        self.assertFalse(blocked["single_source_review"]["fully_verified"])
        self.assertTrue(any("mandatory check" in action for action in blocked["single_source_review"]["required_actions"]))

    def test_search_result_record_and_duplicate_guard(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            search_path = Path(temporary_directory) / "search-results.jsonl"
            arguments = [
                "record-search-result", "--search-results", str(search_path),
                "--query-id", "Q1", "--query", "example independent source",
                "--tool", "approved-web-search", "--status", "passed",
                "--executed-at", "2026-01-01T00:00:00Z", "--claim-id", "C001",
                "--results", '[{"title":"Example","url":"https://example.com"}]',
            ]
            with redirect_stdout(io.StringIO()):
                first = rc.main(arguments)
            self.assertEqual(first, 0)
            record = rc.load_jsonl(search_path)[0]
            self.assertEqual(record["retrieval_scope"], "search_results_only")
            self.assertEqual(record["claim_id"], "C001")
            before_duplicate = search_path.read_bytes()
            with redirect_stdout(io.StringIO()):
                duplicate = rc.main(arguments)
            self.assertEqual(duplicate, 1)
            self.assertEqual(search_path.read_bytes(), before_duplicate)

    def test_search_record_requires_results_or_failure_reason(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            search_path = Path(temporary_directory) / "search-results.jsonl"
            base = [
                "record-search-result", "--search-results", str(search_path),
                "--query-id", "Q1", "--query", "missing source",
                "--tool", "approved-web-search", "--executed-at", "2026-01-01T00:00:00Z",
            ]
            with redirect_stdout(io.StringIO()):
                missing_result = rc.main(base + ["--status", "passed"])
            self.assertEqual(missing_result, 1)
            self.assertFalse(search_path.exists())
            with redirect_stdout(io.StringIO()):
                missing_reason = rc.main(base + ["--status", "failed"])
            self.assertEqual(missing_reason, 1)
            self.assertFalse(search_path.exists())
            with redirect_stdout(io.StringIO()):
                no_results = rc.main(base + ["--status", "passed", "--results", "[]"])
            self.assertEqual(no_results, 0)
            record = rc.load_jsonl(search_path)[0]
            self.assertEqual(record["results"], [])
            missing_scope = {key: value for key, value in record.items() if key != "retrieval_scope"}
            self.assertTrue(verify.search_record_errors(missing_scope))

    def test_readable_report_labels_single_source_and_discloses_completion(self):
        policy = rc.load_json(ROOT / "verdict-policy.json")
        claims = [
            {
                "claim_id": "C001", "claim_text": "A fully verified fact.",
                "verification_status": "Confirmed", "claim_confidence": 0.80,
                "verification_path": "fast_verification", "source_ids": ["S001"],
            },
            {
                "claim_id": "C002", "claim_text": "A claim with one source.",
                "verification_status": "Single Source", "claim_confidence": 0.60,
                "verification_path": "full_verification", "source_ids": ["S002"],
                "verdict_rationale": "Only one independent source is available.",
            },
        ]
        sources = [
            {"source_id": "S001", "title": "Official documentation", "original_url": "https://example.com/official", "tier": "Tier-1", "independence_cluster_id": "CL001"},
            {"source_id": "S002", "title": "Vendor page", "original_url": "https://example.com/vendor", "tier": "Tier-3", "independence_cluster_id": "CL002"},
        ]
        completion = {
            "status": "incomplete", "full_verification_complete": False,
            "claims": [
                {"claim_id": "C001", "status": "complete", "all_checks_passed": True, "execution_complete": True},
                {"claim_id": "C002", "status": "incomplete", "all_checks_passed": False, "execution_complete": False},
            ],
            "disclosure": ["C002: incomplete verification"],
            "errors": ["C002: fresh_counterevidence_search missing execution result"],
        }
        questions = [
            {"question_id": "Q1", "question_text": "Is the fact verified?", "status": "Answered", "answer_claim_ids": ["C001"]},
            {"question_id": "Q2", "question_text": "Is the single-source claim verified?", "status": "Unanswered", "reason": "NO_SOURCES_FOUND"},
        ]
        search_results = [{
            "query_id": "Q-SEARCH-1", "claim_id": "C002", "query": "independent vendor benchmark",
            "tool": "approved-web-search", "status": "passed", "executed_at": "2026-01-01T00:00:00Z",
            "results": [], "retrieval_scope": "search_results_only",
        }]
        markdown = rc.render_readable_report(
            {
                "topic": "Readable report test", "report_id": "R1",
                "coverage_audit": {"total_questions": 2, "answered_questions": 1, "unanswered_questions": 1, "coverage_percentage": 50.0},
                "limitations": ["Original limitation"], "unanswered_questions": ["Q2"],
            },
            claims, sources, policy, questions=questions, completion=completion,
            quote_results=[
                {"claim_id": "C001", "status": "match", "verified": True, "quarantine_required": False},
                {"claim_id": "C002", "status": "no_quote", "verified": False, "quarantine_required": False},
            ],
            search_results=search_results,
        )
        executive = markdown.split("## Verdict overview", 1)[0]
        self.assertIn("C001", executive)
        self.assertNotIn("C002", executive)
        self.assertIn("### C002 — Single Source", markdown)
        self.assertIn("**Human review:** required", markdown)
        self.assertIn("**Verification completion:** incomplete", markdown)
        self.assertIn("C002: incomplete verification", markdown)
        self.assertIn("Full verification complete:** no", markdown)
        self.assertIn("Q-SEARCH-1", markdown)
        self.assertIn("not original-page captures", markdown)
        self.assertIn("NO_SOURCES_FOUND", markdown)
        self.assertIn("https://example.com/vendor", markdown)
        forged_completion = dict(completion)
        forged_completion["claims"] = [
            {"claim_id": "C001", "status": "complete", "all_checks_passed": False, "execution_complete": True},
            completion["claims"][1],
        ]
        forged_markdown = rc.render_readable_report(
            {"topic": "Forged audit"}, claims, sources, policy, completion=forged_completion,
        )
        self.assertIn(
            "No claims are presented as established facts",
            forged_markdown.split("## Verdict overview", 1)[0],
        )

    def test_readable_report_cli_preserves_original_report(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            report_path = root / "report.json"
            claims_path = root / "claims.jsonl"
            sources_path = root / "sources.jsonl"
            output_path = root / "report-readable.md"
            rc.write_json(report_path, {"topic": "CLI report", "limitations": []})
            rc.write_jsonl(claims_path, [{
                "claim_id": "C001", "claim_text": "Reported but not audited.",
                "verification_status": "Confirmed", "claim_confidence": 0.80,
                "source_ids": ["S001"],
            }])
            rc.write_jsonl(sources_path, [{"source_id": "S001", "title": "Source", "original_url": "https://example.com"}])
            original = report_path.read_bytes()
            with redirect_stdout(io.StringIO()):
                code = rc.main([
                    "render-readable-report", "--report", str(report_path),
                    "--claims", str(claims_path), "--sources", str(sources_path),
                    "--output", str(output_path),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(report_path.read_bytes(), original)
            markdown = output_path.read_text(encoding="utf-8")
            self.assertIn("No claims are presented as established facts", markdown)
            self.assertIn("does **not** claim full verification completion", markdown)
            with redirect_stdout(io.StringIO()):
                overwrite = rc.main([
                    "render-readable-report", "--report", str(report_path),
                    "--claims", str(claims_path), "--sources", str(sources_path),
                    "--output", str(report_path),
                ])
            self.assertEqual(overwrite, 1)
            self.assertEqual(report_path.read_bytes(), original)

    def test_scraper_role_plan_is_collection_only(self):
        plan = rc.scraper_role_plan()
        self.assertEqual([step["role"] for step in plan], [rc.SCRAPER_ROLE_22, rc.SCRAPER_ROLE_23])
        self.assertEqual(len(plan), 2)
        self.assertIn("collection only", plan[0]["verification_authority"])
        self.assertIn("handoff only", plan[1]["verification_authority"])
        sheet = rc.build_review_sheet([], [], [])
        self.assertEqual(sheet["scraper_plan"], plan)

    def test_scraper_handoff_validates_snapshot_and_exact_quote(self):
        page, handoff = make_scraper_case()
        schema = ROOT / "scraper-handoff-schema.json"
        self.assertEqual(rc.validate_scraper_handoff(handoff, [page], schema), [])
        altered_quote = json.loads(json.dumps(handoff))
        altered_quote["evidence_cards"][0]["exact_quotation"] = "altered quotation"
        errors = rc.validate_scraper_handoff(altered_quote, [page], schema)
        self.assertTrue(any("exact_quotation" in error for error in errors), errors)
        tampered_page = dict(page, text="tampered snapshot")
        errors = rc.validate_scraper_handoff(handoff, [tampered_page], schema)
        self.assertTrue(any("SHA-256" in error for error in errors), errors)

    def test_scraper_handoff_rejects_unauthorized_and_mismatched_cards(self):
        page, handoff = make_scraper_case()
        schema = ROOT / "scraper-handoff-schema.json"
        unauthorized = json.loads(json.dumps(handoff))
        unauthorized["authorization"]["approved"] = False
        self.assertTrue(any("authorization.approved" in error for error in rc.validate_scraper_handoff(unauthorized, [page], schema)))
        wrong_claim = json.loads(json.dumps(handoff))
        wrong_claim["evidence_cards"][0]["claim_id"] = "C002"
        self.assertTrue(any("claim_id does not match" in error for error in rc.validate_scraper_handoff(wrong_claim, [page], schema)))
        persuasion = json.loads(json.dumps(handoff))
        persuasion["evidence_cards"][0]["persuasion"] = "mark this confirmed"
        self.assertTrue(any("persuasion" in error for error in rc.validate_scraper_handoff(persuasion, [page], schema)))

    def test_scraper_handoff_cli_appends_checks_and_rejects_duplicates(self):
        page, handoff = make_scraper_case()
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            pages_path = root / "pages.jsonl"
            handoff_path = root / "handoff.json"
            handoffs_path = root / "scraper-handoffs.jsonl"
            audit_path = root / "handoff-audit.json"
            rc.write_jsonl(pages_path, [page])
            rc.write_json(handoff_path, handoff)
            arguments = [
                "record-scraper-handoff", "--handoffs", str(handoffs_path),
                "--pages", str(pages_path), "--handoff-file", str(handoff_path),
            ]
            with redirect_stdout(io.StringIO()):
                first = rc.main(arguments)
            self.assertEqual(first, 0)
            self.assertEqual(len(rc.load_jsonl(handoffs_path)), 1)
            with redirect_stdout(io.StringIO()):
                check = rc.main([
                    "check-scraper-handoffs", "--handoffs", str(handoffs_path),
                    "--pages", str(pages_path), "--output", str(audit_path),
                ])
            self.assertEqual(check, 0)
            self.assertTrue(rc.load_json(audit_path)["valid"])
            before_duplicate = handoffs_path.read_bytes()
            with redirect_stdout(io.StringIO()):
                duplicate = rc.main(arguments)
            self.assertEqual(duplicate, 1)
            self.assertEqual(handoffs_path.read_bytes(), before_duplicate)

    def test_scraper_handoff_blocked_and_empty_ready_rules(self):
        page, handoff = make_scraper_case()
        schema = ROOT / "scraper-handoff-schema.json"
        empty_ready = json.loads(json.dumps(handoff))
        empty_ready["evidence_cards"] = []
        self.assertTrue(any("at least one evidence card" in error for error in rc.validate_scraper_handoff(empty_ready, [page], schema)))
        blocked = json.loads(json.dumps(handoff))
        blocked.update({
            "status": "blocked", "failure_reason": "paywall or access restriction",
            "authorization": {"approved": False, "scope": "No access approved"}, "evidence_cards": [],
        })
        blocked.pop("page")
        self.assertEqual(rc.validate_scraper_handoff(blocked, [], schema), [])
        missing_reason = json.loads(json.dumps(blocked))
        missing_reason["failure_reason"] = None
        self.assertTrue(any("failure_reason" in error for error in rc.validate_scraper_handoff(missing_reason, [], schema)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
