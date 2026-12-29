#!/usr/bin/env python3
"""Capture a static HTTP(S) page into the research pages.jsonl ledger.

This is deliberately a small static HTML/plain-text helper, not a browser,
PDF parser, robots.txt client, or complete SSRF sandbox. The caller remains
responsible for robots.txt, website terms, rate limits, and authorization.
DNS resolution is checked by default, but the operating system/network stack
must still be sandboxed for complete DNS-rebinding protection.
`capture_url_with_fallbacks` can execute caller-authorized alternative retrieval
callables after a failure and record each attempt; it never selects an
unapproved fallback automatically.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import urljoin

import research_checks as rc
import research_hardening as hard


REDIRECT_CODES = {301, 302, 303, 307, 308}
DEFAULT_MAX_BYTES = 2_000_000


class CaptureError(Exception):
    """A capture failed safely without writing a partial page record."""


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.suppressed = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self.suppressed += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self.suppressed:
            self.suppressed -= 1

    def handle_data(self, data: str) -> None:
        if not self.suppressed:
            self.parts.append(data)


def extract_text(data: bytes, content_type: str = "text/html") -> str:
    """Decode a bounded response and extract readable static text."""
    media_type = (content_type or "text/html").split(";", 1)[0].strip().lower()
    allowed = {"text/html", "text/plain", "application/xhtml+xml"}
    if media_type and media_type not in allowed and not media_type.startswith("text/"):
        raise CaptureError(f"Unsupported capture content type: {media_type}")
    charset_match = re.search(r"charset\s*=\s*[\"']?([^;\s\"']+)", content_type or "", re.IGNORECASE)
    charset = charset_match.group(1) if charset_match else "utf-8"
    try:
        text = data.decode(charset, errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    if media_type in {"text/html", "application/xhtml+xml"} or text.lstrip().lower().startswith("<"):
        parser = _TextExtractor()
        parser.feed(text)
        parser.close()
        return rc.normalize_text(" ".join(parser.parts))
    return rc.normalize_text(text)


def _header(response: Any, name: str) -> str:
    headers = getattr(response, "headers", None) or {}
    value = headers.get(name) or headers.get(name.lower()) or ""
    return str(value)


def _validate_url(url: str, resolve_dns: bool) -> None:
    errors = hard.url_security_errors(url, resolve=resolve_dns)
    if errors:
        raise CaptureError("URL policy rejected destination: " + "; ".join(errors))


def _existing_records(output: Path) -> list[dict[str, Any]]:
    return rc.load_jsonl(output) if output.exists() else []


def _next_source_id(records: list[dict[str, Any]]) -> str:
    numbers = []
    for record in records:
        source_id = record.get("source_id")
        if isinstance(source_id, str) and re.fullmatch(r"S[0-9]+", source_id):
            numbers.append(int(source_id[1:]))
    return f"S{max(numbers, default=0) + 1:03d}"


def capture_url(
    url: str,
    output: str | Path = "pages.jsonl",
    source_id: str | None = None,
    timeout: float = 20.0,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = 5,
    resolve_dns: bool = True,
    opener: Any = None,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    """Fetch one page and append one snapshot to ``output``.

    ``opener`` and ``fetched_at`` are injectable for deterministic offline
    tests. Normal callers should leave them at their safe defaults.
    """
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    if max_redirects < 0:
        raise ValueError("max_redirects cannot be negative")
    if source_id and not re.fullmatch(r"S[0-9]+", source_id):
        raise ValueError("source_id must match S followed by digits, for example S001")
    output = Path(output)
    existing = _existing_records(output)
    if source_id and any(record.get("source_id") == source_id for record in existing):
        raise CaptureError(f"Source ID already exists in {output}: {source_id}")
    source_id = source_id or _next_source_id(existing)
    original_url = url.strip()
    current_url = original_url
    redirect_chain = [original_url]
    opener = opener or request.build_opener(_NoRedirect())
    redirect_count = 0

    while True:
        _validate_url(current_url, resolve_dns)
        req = request.Request(current_url, headers={
            "User-Agent": "VerifiedResearchCapture/1.0",
            "Accept": "text/html,application/xhtml+xml,text/plain",
            "Accept-Encoding": "identity",
        })
        try:
            response = opener.open(req, timeout=timeout)
        except error.HTTPError as exc:
            if exc.code not in REDIRECT_CODES:
                raise CaptureError(f"HTTP {exc.code} while capturing page") from exc
            location = exc.headers.get("Location") if exc.headers else None
            if not location:
                raise CaptureError(f"HTTP {exc.code} response has no Location header") from exc
            redirect_count += 1
            if redirect_count > max_redirects:
                raise CaptureError("Maximum redirect count exceeded") from exc
            current_url = urljoin(current_url, location)
            redirect_chain.append(current_url)
            continue
        except error.URLError as exc:
            raise CaptureError(f"Network error while capturing page: {exc.reason}") from exc

        with response:
            status = getattr(response, "status", None) or response.getcode()
            if status and status >= 400:
                raise CaptureError(f"HTTP {status} while capturing page")
            final_url = response.geturl() if hasattr(response, "geturl") else current_url
            final_url = final_url or current_url
            _validate_url(final_url, resolve_dns)
            if final_url not in redirect_chain:
                redirect_chain.append(final_url)
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise CaptureError(f"Response exceeds max_bytes={max_bytes}")
            text = extract_text(data, _header(response, "Content-Type"))
            timestamp = hard.normalize_utc_timestamp(fetched_at or hard.utc_now())
            snapshot = rc.make_page_snapshot(
                text=text,
                final_url=final_url,
                fetched_at=timestamp,
                redirect_chain=redirect_chain,
                source_id=source_id,
                original_url=original_url,
            )
            break

    records = existing + [snapshot]
    rc.write_jsonl(output, records)
    return snapshot


def capture_url_with_fallbacks(
    url: str,
    output: str | Path = "pages.jsonl",
    fallbacks: list[Any] | None = None,
    attempt_output: str | Path | None = None,
    **capture_kwargs: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Execute direct capture and authorized fallback callables in order.

    Each fallback is a callable accepting ``url`` and ``output``. The caller is
    responsible for authorizing and securing every fallback. Attempt metadata
    is returned and, when requested, written as a JSON object compatible with
    ``verification.retrieval_attempt_errors``.
    """
    output = Path(output)
    fallbacks = list(fallbacks or [])
    _validate_url(url, capture_kwargs.get("resolve_dns", True))
    attempts: list[dict[str, Any]] = []

    def timestamp() -> str:
        return hard.normalize_utc_timestamp(capture_kwargs.get("fetched_at") or hard.utc_now())

    def record_attempt(method: str, status: str, attempt_url: str, error: Exception | None = None, snapshot: dict[str, Any] | None = None) -> None:
        attempt = {
            "method": method,
            "status": status,
            "url": attempt_url,
            "executed_at": (snapshot.get("fetched_at") if snapshot is not None else timestamp()),
        }
        if error is not None:
            attempt["error"] = str(error)
        if snapshot is not None:
            attempt.update({
                "final_url": snapshot["final_url"],
                "text": snapshot["text"],
                "sha256": snapshot["sha256"],
            })
        attempts.append(attempt)

    def write_attempts() -> None:
        if attempt_output is None:
            return
        payload: dict[str, Any] = {"attempts": attempts}
        if attempts and attempts[0]["status"] in {"failed", "blocked"} and not fallbacks:
            payload["alternative_methods_unavailable"] = True
            payload["alternative_unavailable_reason"] = "No approved fallback retrieval callable was supplied"
        rc.write_json(attempt_output, payload)

    try:
        snapshot = capture_url(url, output=output, **capture_kwargs)
    except (CaptureError, OSError) as primary_error:
        record_attempt("direct-http", "failed", url, primary_error)
    else:
        record_attempt("direct-http", "passed", snapshot["final_url"], snapshot=snapshot)
        write_attempts()
        return snapshot, attempts

    for index, fallback in enumerate(fallbacks, 1):
        method = getattr(fallback, "method", None) or f"fallback-{index}"
        try:
            snapshot = fallback(url=url, output=output)
        except Exception as exc:
            record_attempt(method, "failed", url, exc)
            continue
        record_attempt(method, "passed", snapshot["final_url"], snapshot=snapshot)
        write_attempts()
        return snapshot, attempts

    write_attempts()
    raise CaptureError(f"All retrieval methods failed; see attempt records: {attempts[-1].get('error', 'unknown error')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="HTTP or HTTPS page URL")
    parser.add_argument("--output", default="pages.jsonl", help="JSONL ledger to append to")
    parser.add_argument("--source-id", help="Optional unique source ID; defaults to the next S### ID")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--max-redirects", type=int, default=5)
    parser.add_argument("--attempt-output", help="Optional JSON file for retrieval attempt records")
    parser.set_defaults(resolve_dns=True)
    dns_group = parser.add_mutually_exclusive_group()
    dns_group.add_argument("--resolve-dns", dest="resolve_dns", action="store_true")
    dns_group.add_argument("--no-resolve-dns", dest="resolve_dns", action="store_false")
    args = parser.parse_args(argv)
    try:
        capture_options = {
            "output": args.output,
            "source_id": args.source_id,
            "timeout": args.timeout,
            "max_bytes": args.max_bytes,
            "max_redirects": args.max_redirects,
            "resolve_dns": args.resolve_dns,
        }
        if args.attempt_output:
            snapshot, _ = capture_url_with_fallbacks(
                args.url,
                attempt_output=args.attempt_output,
                **capture_options,
            )
        else:
            snapshot = capture_url(args.url, **capture_options)
    except (CaptureError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    summary = {
        "source_id": snapshot["source_id"],
        "original_url": snapshot["original_url"],
        "final_url": snapshot["final_url"],
        "fetched_at": snapshot["fetched_at"],
        "sha256": snapshot["sha256"],
        "redirect_chain": snapshot["redirect_chain"],
        "text_characters": len(snapshot["text"]),
        "output": str(args.output),
        "attempt_output": args.attempt_output,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
