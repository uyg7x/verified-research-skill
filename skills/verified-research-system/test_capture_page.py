#!/usr/bin/env python3
"""Offline tests for capture_page.py; no real network requests are made."""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib import error

import capture_page as cp
import research_checks as rc
import verification as verify


class FakeResponse:
    def __init__(self, body: bytes, url: str, content_type: str = "text/html; charset=utf-8", status: int = 200):
        self.body = body
        self.url = url
        self.headers = {"Content-Type": content_type}
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.status

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, items: list):
        self.items = list(items)
        self.requests: list[tuple[str, float]] = []

    def open(self, req, timeout: float):
        self.requests.append((req.full_url, timeout))
        if not self.items:
            raise AssertionError("Unexpected network request")
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class CapturePageTests(unittest.TestCase):
    def test_capture_writes_snapshot_and_quote_check(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "pages.jsonl"
            html = b"<html><head><style>hidden CSS</style><script>hidden JS</script></head><body><p>Official \xe2\x80\x9cquote\xe2\x80\x9d \xef\xac\x81</p></body></html>"
            opener = FakeOpener([FakeResponse(html, "https://example.com/final")])
            snapshot = cp.capture_url(
                "https://example.com/start", output, opener=opener,
                resolve_dns=False, fetched_at="2026-01-01T00:00:00Z",
            )
            self.assertEqual(snapshot["source_id"], "S001")
            self.assertEqual(snapshot["original_url"], "https://example.com/start")
            self.assertEqual(snapshot["final_url"], "https://example.com/final")
            self.assertEqual(snapshot["fetched_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(snapshot["redirect_chain"], ["https://example.com/start", "https://example.com/final"])
            self.assertNotIn("hidden CSS", snapshot["text"])
            self.assertNotIn("hidden JS", snapshot["text"])
            self.assertEqual(snapshot["sha256"], hashlib.sha256(snapshot["text"].encode("utf-8")).hexdigest())
            records = rc.load_jsonl(output)
            self.assertEqual(len(records), 1)
            self.assertIn("schema_version", records[0])
            claim = {
                "claim_id": "C001", "source_ids": ["S001"],
                "supporting_quote": 'Official "quote" fi',
            }
            quote_result = rc.check_quotes([claim], [snapshot])[0]
            self.assertEqual(quote_result["status"], "match")
            self.assertTrue(quote_result["verified"])

    def test_redirect_is_validated_and_recorded(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "pages.jsonl"
            redirect = error.HTTPError(
                "https://example.com/start", 302, "Found",
                {"Location": "/final"}, None,
            )
            opener = FakeOpener([
                redirect,
                FakeResponse(b"<p>Final page</p>", "https://example.com/final"),
            ])
            snapshot = cp.capture_url(
                "https://example.com/start", output, opener=opener,
                resolve_dns=False, fetched_at="2026-01-01T00:00:00Z",
            )
            self.assertEqual(len(opener.requests), 2)
            self.assertEqual(snapshot["final_url"], "https://example.com/final")
            self.assertEqual(snapshot["redirect_chain"], ["https://example.com/start", "https://example.com/final"])

    def test_private_redirect_is_rejected_before_second_request(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "pages.jsonl"
            redirect = error.HTTPError(
                "https://example.com/start", 302, "Found",
                {"Location": "http://127.0.0.1/private"}, None,
            )
            opener = FakeOpener([redirect])
            with self.assertRaises(cp.CaptureError):
                cp.capture_url(
                    "https://example.com/start", output, opener=opener,
                    resolve_dns=False, fetched_at="2026-01-01T00:00:00Z",
                )
            self.assertEqual(len(opener.requests), 1)
            self.assertFalse(output.exists())

    def test_non_http_url_is_rejected_without_opening_connection(self):
        opener = FakeOpener([])
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaises(cp.CaptureError):
                cp.capture_url(
                    "file:///etc/passwd", Path(temporary_directory) / "pages.jsonl",
                    opener=opener, resolve_dns=False,
                )
        self.assertEqual(opener.requests, [])

    def test_response_size_limit_prevents_write(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "pages.jsonl"
            opener = FakeOpener([FakeResponse(b"x" * 30, "https://example.com/large")])
            with self.assertRaises(cp.CaptureError):
                cp.capture_url(
                    "https://example.com/large", output, opener=opener,
                    max_bytes=10, resolve_dns=False,
                )
            self.assertFalse(output.exists())

    def test_append_assigns_next_source_id(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "pages.jsonl"
            rc.write_jsonl(output, [{"source_id": "S001", "text": "old"}])
            opener = FakeOpener([FakeResponse(b"<p>new</p>", "https://example.com/new")])
            snapshot = cp.capture_url(
                "https://example.com/new", output, opener=opener,
                resolve_dns=False, fetched_at="2026-01-01T00:00:00Z",
            )
            self.assertEqual(snapshot["source_id"], "S002")
            self.assertEqual(len(rc.load_jsonl(output)), 2)

    def test_fallback_capture_executes_alternative_and_records_attempts(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "pages.jsonl"
            attempt_output = root / "retrieval-attempts.json"
            primary = FakeOpener([error.URLError("primary unavailable")])

            def fallback(url, output):
                return cp.capture_url(
                    url,
                    output,
                    opener=FakeOpener([
                        FakeResponse(b"<p>fallback text</p>", "https://example.com/fallback"),
                    ]),
                    resolve_dns=False,
                    fetched_at="2026-01-01T00:01:00Z",
                )

            snapshot, attempts = cp.capture_url_with_fallbacks(
                "https://example.com/start",
                output,
                fallbacks=[fallback],
                attempt_output=attempt_output,
                opener=primary,
                resolve_dns=False,
                fetched_at="2026-01-01T00:00:00Z",
            )
            self.assertEqual(snapshot["text"], "fallback text")
            self.assertEqual([attempt["status"] for attempt in attempts], ["failed", "passed"])
            self.assertEqual(attempts[1]["executed_at"], "2026-01-01T00:01:00Z")
            payload = rc.load_json(attempt_output)
            self.assertEqual(len(payload["attempts"]), 2)
            self.assertEqual(payload["attempts"][1]["text"], "fallback text")
            self.assertEqual(verify.retrieval_attempt_errors(payload), [])

    def test_failed_capture_records_unavailable_alternative(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "pages.jsonl"
            attempt_output = root / "retrieval-attempts.json"
            primary = FakeOpener([error.URLError("primary unavailable")])
            with self.assertRaises(cp.CaptureError):
                cp.capture_url_with_fallbacks(
                    "https://example.com/start",
                    output,
                    fallbacks=[],
                    attempt_output=attempt_output,
                    opener=primary,
                    resolve_dns=False,
                )
            payload = rc.load_json(attempt_output)
            self.assertTrue(payload["alternative_methods_unavailable"])
            self.assertTrue(payload["alternative_unavailable_reason"])
            self.assertEqual(verify.retrieval_attempt_errors(payload), [])
            self.assertFalse(output.exists())

    def live_retrieval_payload(self):
        text = "Example Domain\n\nLearn more"
        return {
            "tool": "connector_web_search.open_url",
            "requested_url": "https://example.com",
            "final_url": "https://example.com",
            "fetched_at": "2026-01-01T00:00:00Z",
            "redirect_chain": ["https://example.com"],
            "text": text,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "authorization": {"approved": True, "scope": "https://example.com"},
        }

    def test_record_live_page_accepts_supplied_retrieval(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            input_path = root / "retrieval.json"
            output = root / "pages.jsonl"
            input_path.write_text(json.dumps(self.live_retrieval_payload()), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                code = rc.main([
                    "record-live-page", "--input", str(input_path), "--pages", str(output),
                ])
            self.assertEqual(code, 0)
            records = rc.load_jsonl(output)
            self.assertEqual(len(records), 1)
            snapshot = records[0]
            self.assertEqual(snapshot["source_id"], "S001")
            self.assertEqual(snapshot["retrieval_tool"], "connector_web_search.open_url")
            self.assertEqual(snapshot["sha256_source"], "supplied")
            self.assertEqual(snapshot["text"], self.live_retrieval_payload()["text"])
            self.assertEqual(rc.verify_page_snapshot(snapshot), [])

    def test_record_live_page_rejects_invalid_url_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            input_path = root / "retrieval.json"
            output = root / "pages.jsonl"
            payload = self.live_retrieval_payload()
            payload.update({
                "requested_url": "file:///etc/passwd",
                "final_url": "file:///etc/passwd",
                "redirect_chain": ["file:///etc/passwd"],
            })
            input_path.write_text(json.dumps(payload), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                code = rc.main([
                    "record-live-page", "--input", str(input_path), "--pages", str(output),
                ])
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_record_live_page_rejects_bad_snapshot_proof_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            input_path = root / "retrieval.json"
            output = root / "pages.jsonl"
            payload = self.live_retrieval_payload()
            payload["sha256"] = "0" * 64
            input_path.write_text(json.dumps(payload), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                code = rc.main([
                    "record-live-page", "--input", str(input_path), "--pages", str(output),
                ])
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_record_live_page_rejects_oversized_text(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            input_path = root / "retrieval.json"
            output = root / "pages.jsonl"
            payload = self.live_retrieval_payload()
            payload["text"] = "x" * 20
            payload["sha256"] = hashlib.sha256(payload["text"].encode("utf-8")).hexdigest()
            input_path.write_text(json.dumps(payload), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                code = rc.main([
                    "record-live-page", "--input", str(input_path), "--pages", str(output),
                    "--max-text-bytes", "10",
                ])
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
