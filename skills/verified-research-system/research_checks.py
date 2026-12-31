#!/usr/bin/env python3
"""Deterministic enforcement helpers for the verified research system.

The module intentionally uses only the Python standard library. It supports the
JSON Schema features used by the skill's schemas, exact/fuzzy quote checks,
rubric scoring, source clustering, citation checks, and JSONL state handling.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from . import research_hardening as hard
    from . import verification as verify
except ImportError:  # Direct script execution from the skill directory.
    import research_hardening as hard
    import verification as verify


# ---------------------------------------------------------------------------
# JSON and JSONL state
# ---------------------------------------------------------------------------

def load_json(path: str | Path) -> Any:
    with Path(path).open(encoding="utf-8") as handle:
        return json.load(handle)


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    records = []
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{line_number}: each JSONL record must be an object")
            records.append(record)
    return records


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def write_json(path: str | Path, value: Any) -> None:
    hard.assert_no_secrets(value)
    path = Path(path)
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_text(path, text)


def write_jsonl(path: str | Path, records: list[dict[str, Any]]) -> None:
    versioned = []
    for record in records:
        item = dict(record)
        item.setdefault("schema_version", hard.SCHEMA_VERSION)
        versioned.append(item)
    hard.assert_no_secrets(versioned)
    path = Path(path)
    text = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in versioned)
    _atomic_write_text(path, text)


STATE_FILES = (
    "claims.jsonl",
    "evidence.jsonl",
    "sources.jsonl",
    "questions.jsonl",
    "agents.jsonl",
    "pages.jsonl",
    "search-results.jsonl",
    "execution-results.jsonl",
    "scraper-handoffs.jsonl",
)

SCRAPER_ROLE_22 = "22 Authorized Web Scraper Specialist"
SCRAPER_ROLE_23 = "23 Scraper Extraction and Evidence Handoff Specialist"
DEFAULT_MAX_LIVE_TEXT_BYTES = 2_000_000


def init_state(state_dir: str | Path) -> Path:
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "checkpoints").mkdir(exist_ok=True)
    for name in STATE_FILES:
        path = state_dir / name
        if not path.exists():
            path.touch()
    if not (state_dir / "budget.json").exists():
        write_json(state_dir / "budget.json", hard.default_budget())
    if not (state_dir / "state-manifest.json").exists():
        write_json(state_dir / "state-manifest.json", {
            "schema_version": hard.SCHEMA_VERSION,
            "skill_version": hard.SKILL_VERSION,
            "created_at": None,
        })
    return state_dir


def checkpoint(state_dir: str | Path, phase: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", phase):
        raise ValueError("Checkpoint phase must contain only letters, numbers, underscores, or hyphens")
    state_dir = Path(state_dir)
    destination = state_dir / "checkpoints" / phase
    destination.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in STATE_FILES + ("budget.json",):
        source = state_dir / name
        if source.exists():
            shutil.copy2(source, destination / name)
            copied.append(name)
    manifest = {"phase": phase, "files": copied, "schema_version": hard.SCHEMA_VERSION}
    write_json(destination / "manifest.json", manifest)
    return destination


def migrate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    migrated = []
    for record in records:
        item = dict(record)
        item.setdefault("schema_version", hard.SCHEMA_VERSION)
        migrated.append(item)
    return migrated


def migrate_state(state_dir: str | Path, output_dir: str | Path) -> dict[str, Any]:
    """Migrate known state files into a separate directory, never in place."""
    source = Path(state_dir).resolve()
    destination = Path(output_dir).resolve()
    if source == destination:
        raise ValueError("Migration output directory must differ from the source state directory")
    destination.mkdir(parents=True, exist_ok=True)
    files = []
    for name in STATE_FILES:
        source_file = source / name
        if source_file.exists():
            records = migrate_records(load_jsonl(source_file))
            write_jsonl(destination / name, records)
            files.append({"file": name, "records": len(records)})
    budget_file = source / "budget.json"
    if budget_file.exists():
        budget = load_json(budget_file)
        budget.setdefault("schema_version", hard.SCHEMA_VERSION)
        write_json(destination / "budget.json", budget)
        files.append({"file": "budget.json", "records": 1})
    manifest = {
        "source_schema_version": hard.SCHEMA_VERSION,
        "target_schema_version": hard.SCHEMA_VERSION,
        "skill_version": hard.SKILL_VERSION,
        "migrated_at": hard.utc_now(),
        "files": files,
    }
    write_json(destination / "state-manifest.json", manifest)
    return manifest


def merge_claim_files(inputs: list[str | Path], output: str | Path, conflicts_output: str | Path) -> dict[str, Any]:
    """Merge clone outputs by claim ID without silently overwriting conflicts."""
    merged: dict[str, dict[str, Any]] = {}
    conflicts = []
    for input_path in inputs:
        for record in load_jsonl(input_path):
            claim_id = record.get("claim_id")
            if not isinstance(claim_id, str) or not claim_id:
                conflicts.append({"claim_id": None, "reason": "missing claim_id", "input": str(input_path)})
                continue
            if claim_id not in merged:
                merged[claim_id] = record
            elif merged[claim_id] != record:
                conflicts.append({
                    "claim_id": claim_id,
                    "reason": "conflicting records; first record retained",
                    "input": str(input_path),
                })
    records = [merged[key] for key in sorted(merged)]
    write_jsonl(output, records)
    write_json(conflicts_output, conflicts)
    return {"claims_written": len(records), "conflicts": conflicts}


# ---------------------------------------------------------------------------
# Small JSON Schema validator for the features used by this skill
# ---------------------------------------------------------------------------

def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and value.is_integer()
    return True


def _resolve_pointer(document: Any, pointer: str) -> Any:
    if not pointer:
        return document
    current = document
    for raw_token in pointer.lstrip("/").split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            current = current[int(token)]
        else:
            current = current[token]
    return current


def _validate(
    instance: Any,
    schema: Any,
    schema_path: Path,
    document_root: Any,
    root_dir: Path,
    path: str = "$",
) -> list[str]:
    if schema is True:
        return []
    if schema is False:
        return [f"{path}: schema is false"]
    if not isinstance(schema, dict):
        return [f"{path}: invalid schema node"]

    if "$ref" in schema:
        reference = schema["$ref"]
        if reference.startswith("#"):
            target_document = document_root
            target_path = schema_path
            pointer = reference[1:]
        else:
            target_path = (schema_path.parent / reference).resolve()
            try:
                target_path.relative_to(root_dir.resolve())
            except ValueError:
                return [f"{path}: reference escapes skill directory: {reference}"]
            target_document = load_json(target_path)
            pointer = ""
        try:
            target_schema = _resolve_pointer(target_document, pointer)
        except (KeyError, IndexError, ValueError) as exc:
            return [f"{path}: cannot resolve reference {reference}: {exc}"]
        return _validate(instance, target_schema, target_path, target_document, root_dir, path)

    errors: list[str] = []
    expected_type = schema.get("type")
    if expected_type is not None:
        expected_types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_type_matches(instance, item) for item in expected_types):
            errors.append(f"{path}: expected type {expected_type}, got {type(instance).__name__}")
            return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value is not in enum {schema['enum']}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: string does not match pattern {schema['pattern']}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: value below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: value above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: value must be greater than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: value must be less than {schema['exclusiveMaximum']}")

    if isinstance(instance, dict):
        if "minProperties" in schema and len(instance) < schema["minProperties"]:
            errors.append(f"{path}: fewer than minProperties {schema['minProperties']}")
        if "maxProperties" in schema and len(instance) > schema["maxProperties"]:
            errors.append(f"{path}: more than maxProperties {schema['maxProperties']}")
        for required in schema.get("required", []):
            if required not in instance:
                errors.append(f"{path}: missing required property {required}")
        properties = schema.get("properties", {})
        for key, value in instance.items():
            if key in properties:
                errors.extend(_validate(value, properties[key], schema_path, document_root, root_dir, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: additional property {key} is not allowed")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors.extend(_validate(value, schema["additionalProperties"], schema_path, document_root, root_dir, f"{path}.{key}"))

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if isinstance(schema.get("items"), dict):
            for index, value in enumerate(instance):
                errors.extend(_validate(value, schema["items"], schema_path, document_root, root_dir, f"{path}[{index}]"))
    return errors


def validate_with_schema(instance: Any, schema_path: str | Path) -> list[str]:
    schema_path = Path(schema_path).resolve()
    document = load_json(schema_path)
    return _validate(instance, document, schema_path, document, schema_path.parent)


# ---------------------------------------------------------------------------
# Quote verification
# ---------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    """Normalize Unicode, smart quotes, ligatures, PDF line breaks, and whitespace."""
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = normalized.translate(str.maketrans({
        "‘": "'", "’": "'", "“": '"', "”": '"',
        "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
        "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    }))
    normalized = re.sub(r"-\s*\n\s*", "", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def make_page_snapshot(
    text: str,
    final_url: str,
    fetched_at: str,
    redirect_chain: list[str] | None = None,
    source_id: str | None = None,
    original_url: str | None = None,
) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "original_url": original_url or final_url,
        "final_url": final_url,
        "text": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "fetched_at": fetched_at,
        "redirect_chain": redirect_chain or [final_url],
    }


def verify_page_snapshot(page: dict[str, Any]) -> list[str]:
    errors = []
    for field in ("text", "sha256", "fetched_at", "final_url"):
        if field not in page or page[field] in (None, ""):
            errors.append(f"Snapshot missing required field: {field}")
    if page.get("text") is not None and page.get("sha256"):
        actual = hashlib.sha256(str(page["text"]).encode("utf-8")).hexdigest()
        if actual != page["sha256"]:
            errors.append("Snapshot SHA-256 does not match extracted text")
    return errors


def validate_live_retrieval(
    record: Any,
    resolve_dns: bool = False,
    max_text_bytes: int = DEFAULT_MAX_LIVE_TEXT_BYTES,
) -> list[str]:
    """Validate an already-retrieved page payload without performing network I/O.

    The payload supplies the connector/tool name, extracted text, final URL,
    retrieval timestamp, redirect chain, and explicit user authorization. A
    supplied SHA-256 is checked against the exact supplied text; if omitted,
    the recorder derives and labels one from that text.
    """
    if not isinstance(record, dict):
        return ["Live retrieval must be a JSON object"]
    errors: list[str] = []
    if not isinstance(max_text_bytes, int) or isinstance(max_text_bytes, bool) or max_text_bytes < 1:
        errors.append("max_text_bytes must be a positive integer")

    tool = record.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        errors.append("Live retrieval requires a non-empty tool name")
    text = record.get("text")
    if not isinstance(text, str) or not text:
        errors.append("Live retrieval requires non-empty text")

    final_url = record.get("final_url")
    if isinstance(final_url, str):
        final_url = final_url.strip()
    if not isinstance(final_url, str) or not final_url:
        errors.append("Live retrieval requires a non-empty final_url")

    original_url = record.get("original_url", record.get("requested_url"))
    if original_url is None:
        original_url = final_url
    if isinstance(original_url, str):
        original_url = original_url.strip()
    if not isinstance(original_url, str) or not original_url:
        errors.append("Live retrieval requires a non-empty original_url or requested_url")
    requested_url = record.get("requested_url")
    if isinstance(requested_url, str):
        requested_url = requested_url.strip()
    if requested_url is not None and original_url != requested_url:
        errors.append("original_url and requested_url must match when both are supplied")

    authorization = record.get("authorization")
    if not isinstance(authorization, dict):
        errors.append("Live retrieval requires an authorization object")
    else:
        if authorization.get("approved") is not True:
            errors.append("Live retrieval requires authorization.approved=true")
        scope = authorization.get("scope")
        if not isinstance(scope, str) or not scope.strip():
            errors.append("Live retrieval requires a non-empty authorization.scope")

    try:
        hard.normalize_utc_timestamp(record.get("fetched_at"))
    except ValueError as exc:
        errors.append(f"fetched_at: {exc}")

    redirect_chain = record.get("redirect_chain")
    if redirect_chain is None:
        if (
            isinstance(original_url, str) and isinstance(final_url, str)
            and original_url == final_url
        ):
            redirect_chain = [final_url]
        else:
            errors.append("redirect_chain is required when original and final URLs differ")
            redirect_chain = []
    elif not isinstance(redirect_chain, list) or not redirect_chain:
        errors.append("redirect_chain must be a non-empty list of URL strings")
        redirect_chain = []
    else:
        redirect_chain = [
            item.strip() if isinstance(item, str) else item
            for item in redirect_chain
        ]
        if any(not isinstance(item, str) or not item for item in redirect_chain):
            errors.append("redirect_chain must contain non-empty URL strings")
            redirect_chain = []
    if redirect_chain:
        if isinstance(original_url, str) and redirect_chain[0] != original_url:
            errors.append("redirect_chain must start with original_url")
        if isinstance(final_url, str) and redirect_chain[-1] != final_url:
            errors.append("redirect_chain must end with final_url")

    url_values = [("original_url", original_url), ("final_url", final_url)]
    if requested_url is not None and requested_url != original_url:
        url_values.append(("requested_url", requested_url))
    url_values.extend(
        (f"redirect_chain[{index}]", url)
        for index, url in enumerate(redirect_chain)
    )
    for label, url in url_values:
        if isinstance(url, str) and url:
            errors.extend(
                f"{label}: {error}"
                for error in hard.url_security_errors(url, resolve=resolve_dns)
            )

    if isinstance(text, str) and text:
        if isinstance(max_text_bytes, int) and not isinstance(max_text_bytes, bool) and max_text_bytes > 0:
            if len(text.encode("utf-8")) > max_text_bytes:
                errors.append(f"Live retrieval text exceeds max_text_bytes={max_text_bytes}")
        actual_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        supplied_hash = record.get("sha256")
        if supplied_hash is not None:
            if not isinstance(supplied_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", supplied_hash):
                errors.append("sha256 must be a lowercase SHA-256 hex digest")
            elif supplied_hash != actual_hash:
                errors.append("Live retrieval SHA-256 does not match supplied text")
    return errors


def record_live_page_snapshot(
    record: Any,
    output: str | Path = "pages.jsonl",
    source_id: str | None = None,
    resolve_dns: bool = False,
    max_text_bytes: int = DEFAULT_MAX_LIVE_TEXT_BYTES,
) -> dict[str, Any]:
    """Validate and append one supplied live retrieval to a pages.jsonl ledger.

    This function never retrieves a URL. It only validates the supplied payload
    and atomically writes the resulting snapshot through the existing state
    writer, including its secret scan.
    """
    hard.assert_no_secrets(record)
    errors = validate_live_retrieval(record, resolve_dns=resolve_dns, max_text_bytes=max_text_bytes)
    if errors:
        raise ValueError("; ".join(errors))

    output = Path(output)
    existing = load_jsonl(output) if output.exists() else []
    if source_id is not None:
        if not isinstance(source_id, str) or not re.fullmatch(r"S[0-9]+", source_id):
            raise ValueError("source_id must match S followed by digits, for example S001")
    else:
        numbers = [
            int(item["source_id"][1:])
            for item in existing
            if isinstance(item.get("source_id"), str)
            and re.fullmatch(r"S[0-9]+", item["source_id"])
        ]
        source_id = f"S{max(numbers, default=0) + 1:03d}"
    if any(item.get("source_id") == source_id for item in existing):
        raise ValueError(f"Source ID already exists in {output}: {source_id}")

    original_url = record.get("original_url", record.get("requested_url")) or record["final_url"]
    final_url = record["final_url"].strip()
    original_url = original_url.strip()
    redirect_chain = record.get("redirect_chain")
    if redirect_chain is None:
        redirect_chain = [final_url]
    else:
        redirect_chain = [item.strip() for item in redirect_chain]
    timestamp = hard.normalize_utc_timestamp(record["fetched_at"])
    text = record["text"]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    snapshot = make_page_snapshot(
        text=text,
        final_url=final_url,
        fetched_at=timestamp,
        redirect_chain=redirect_chain,
        source_id=source_id,
        original_url=original_url,
    )
    snapshot.update({
        "schema_version": hard.SCHEMA_VERSION,
        "retrieval_tool": record["tool"].strip(),
        "collection_method": "record-live-page",
        "authorization": {
            "approved": True,
            "scope": record["authorization"]["scope"].strip(),
        },
        "sha256_source": "supplied" if record.get("sha256") is not None else "derived_from_supplied_text",
    })
    # The digest is always derived from the exact text just validated. A
    # supplied digest was required to match it above; never trust it blindly.
    snapshot["sha256"] = digest
    write_jsonl(output, existing + [snapshot])
    return snapshot


def _changed_words(quote_text: str, page_text: str) -> list[dict[str, str]]:
    """Return word-level differences without altering either input text."""
    quote_words = normalize_text(quote_text).split()
    page_words = normalize_text(page_text).split()
    changes: list[dict[str, str]] = []
    matcher = difflib.SequenceMatcher(None, quote_words, page_words)
    for tag, quote_start, quote_end, page_start, page_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        quote_part = quote_words[quote_start:quote_end]
        page_part = page_words[page_start:page_end]
        if tag == "replace":
            for index in range(max(len(quote_part), len(page_part))):
                changes.append({
                    "quote": quote_part[index] if index < len(quote_part) else "",
                    "page": page_part[index] if index < len(page_part) else "",
                })
        elif tag == "delete":
            changes.extend({"quote": word, "page": ""} for word in quote_part)
        elif tag == "insert":
            changes.extend({"quote": "", "page": word} for word in page_part)
    return changes


def quote_match(quote: str, page_text: str, threshold: float = 0.95) -> dict[str, Any]:
    normalized_quote = normalize_text(quote)
    normalized_page = normalize_text(page_text)
    if not normalized_quote or not normalized_page:
        return {"status": "no_match", "method": "none", "score": 0.0, "verified": False}
    if normalized_quote in normalized_page:
        return {"status": "match", "method": "exact", "score": 1.0, "verified": True}
    if len(normalized_quote) < 20:
        return {"status": "no_match", "method": "exact_only_for_short_quote", "score": 0.0, "verified": False}

    quote_tokens = normalized_quote.split()
    page_tokens = normalized_page.split()
    window = max(1, len(quote_tokens))
    best_score = 0.0
    if len(page_tokens) >= window:
        for index in range(0, len(page_tokens) - window + 1):
            candidate = " ".join(page_tokens[index:index + window])
            score = difflib.SequenceMatcher(None, normalized_quote, candidate).ratio()
            best_score = max(best_score, score)
            if score >= threshold:
                return {
                    "status": "fuzzy_match",
                    "method": "fuzzy",
                    "score": round(score, 4),
                    "verified": False,
                    "changed": _changed_words(normalized_quote, candidate),
                }
    return {"status": "no_match", "method": "fuzzy", "score": round(best_score, 4), "verified": False}


def check_quotes(claims: list[dict[str, Any]], pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    proof_errors = {
        id(page): verify_page_snapshot(page) if any(key in page for key in ("sha256", "fetched_at", "final_url")) else []
        for page in pages
    }
    for claim in claims:
        quote = claim.get("supporting_quote")
        candidates = [
            page for page in pages
            if (claim.get("source_ids") and page.get("source_id") in claim["source_ids"])
            or (claim.get("original_url") and page.get("original_url") == claim["original_url"])
            or (claim.get("source_title") and page.get("source_title") == claim["source_title"])
        ]
        page_errors = [error for page in candidates for error in proof_errors[id(page)]]
        valid_candidates = [page for page in candidates if not proof_errors[id(page)]]
        page_text = "\n".join(str(page.get("text", "")) for page in valid_candidates)
        if quote:
            result = quote_match(quote, page_text)
        else:
            result = {"status": "no_quote", "method": "none", "score": 0.0, "verified": False}
        if page_errors:
            result.update({
                "status": "retrieval_proof_failed",
                "verified": False,
                "retrieval_proof_errors": page_errors,
            })
        evidence_ids = claim.get("supporting_evidence_ids") or []
        result.update({
            "claim_id": claim.get("claim_id"),
            # A missing quotation is not a bad quotation. Positive verdicts
            # separately require verified quotation evidence in check_verdict.
            "quarantine_required": bool(page_errors) or result["status"] not in ("match", "no_quote") or (
                claim.get("verification_status") == "Confirmed"
                and result["status"] != "no_quote"
                and not result["verified"]
            ),
        })
        if len(evidence_ids) == 1:
            result["evidence_id"] = evidence_ids[0]
        results.append(result)
    return results


# ---------------------------------------------------------------------------
# Confidence rubric and freshness
# ---------------------------------------------------------------------------

def _parse_date(value: Any) -> date | None:
    temporal = hard.parse_temporal(value)
    return temporal["end"] if temporal else None


def freshness_status(
    claim: dict[str, Any],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    as_of_date: str,
    freshness_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return explicit freshness reasons, including per-type time windows.

    Explicit valid_as_of and needs_recheck_after dates always win. When no
    explicit date exists, an optional window can be selected by
    freshness_category or claim_type. A null window means that the claim type
    does not automatically expire; it does not mean evidence is always fresh.
    """
    as_of_temporal = hard.parse_temporal(as_of_date)
    if as_of_temporal is None:
        return {"stale": False, "reasons": [], "as_of": as_of_date, "windows": freshness_rules or {}}
    as_of = as_of_temporal["end"]
    rules = freshness_rules or {}
    category = claim.get("freshness_category") or claim.get("claim_type") or "definitional"
    rule = rules.get(category) or rules.get(claim.get("claim_type")) or {}
    window_days = rule.get("window_days") if isinstance(rule, dict) else None
    reasons: list[str] = []
    for record in [claim] + sources + evidence:
        label = record.get("claim_id") or record.get("source_id") or record.get("evidence_id") or "claim"
        valid = hard.parse_temporal(record.get("valid_as_of"))
        recheck = hard.parse_temporal(record.get("needs_recheck_after"))
        if valid and as_of > valid["end"]:
            reasons.append(f"{label}: valid_as_of={record.get('valid_as_of')}")
        if record.get("volatile") and recheck and as_of > recheck["start"]:
            reasons.append(f"{label}: needs_recheck_after={record.get('needs_recheck_after')}")
        if not valid and not recheck and isinstance(window_days, int) and window_days >= 0:
            reference_value = (
                record.get("retrieved_at") or record.get("fetched_at")
                or record.get("modification_date") or record.get("publication_date")
            )
            reference = hard.parse_temporal(reference_value)
            if reference and as_of > reference["end"] + timedelta(days=window_days):
                reasons.append(f"{label}: {category} window {window_days} days exceeded")
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "as_of": as_of_date,
        "category": category,
        "window_days": window_days,
        "windows": rules,
    }


def is_stale(
    claim: dict[str, Any],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    as_of_date: str,
    freshness_rules: dict[str, Any] | None = None,
) -> bool:
    return freshness_status(claim, sources, evidence, as_of_date, freshness_rules)["stale"]


def _source_tier(source: dict[str, Any]) -> str:
    tier = source.get("tier") or source.get("source_tier")
    if tier:
        return str(tier)
    reproduction = source.get("reproduction")
    if isinstance(reproduction, dict):
        if reproduction.get("tier"):
            return str(reproduction["tier"])
        fidelity = reproduction.get("environment_fidelity") or source.get("environment_fidelity")
        fidelity_tiers = {"exact": "Tier-1", "close": "Tier-2", "partial": "Tier-3", "unknown": "Unrated"}
        if fidelity in fidelity_tiers:
            return fidelity_tiers[fidelity]
    if source.get("primary_source"):
        return "Tier-1"
    return "Unrated"


def source_tier_reason(source: dict[str, Any]) -> str | None:
    """Return a recorded or registry/category reason for a source tier."""
    if source.get("tier_rationale"):
        return str(source["tier_rationale"])
    reproduction = source.get("reproduction")
    if isinstance(reproduction, dict) and reproduction:
        fidelity = reproduction.get("environment_fidelity", "unknown")
        return f"Independent reproduction with {fidelity} environment fidelity; scope is limited to the tested environment"
    category = normalize_text(str(source.get("source_category") or "")).casefold()
    category_reasons = {
        "government": "Government primary data within its stated scope",
        "government primary data": "Government primary data within its stated scope",
        "academic": "Original academic study; methodology and scope require review",
        "original academic study": "Original academic study; methodology and scope require review",
        "documentation": "Official technical documentation within its stated scope",
        "official documentation": "Official technical documentation within its stated scope",
        "university": "University research; assess methodology and independence",
        "journalism": "Established journalism; trace the underlying primary source",
        "benchmark": "Benchmark evidence; methodology, hardware, and workload require review",
        "blog": "Industry publication or independent blog; authority is variable",
        "article": "Secondary article; shared-origin and primary-source review required",
        "opinion": "Attributed opinion; not independent factual confirmation",
        "forum": "Discovery-only source; locate original evidence before scoring",
        "social media": "Discovery-only source; locate original evidence before scoring",
        "injection": "Untrusted injected content; no confirmation value",
        "fixture": "Local fixture metadata; not live source authority",
    }
    if category in category_reasons:
        return category_reasons[category]
    if source.get("primary_source") and _source_tier(source) == "Tier-1":
        return "Recorded primary_source=true; registry category rationale is still required for independent review"
    return None


def check_source_provenance(
    sources: list[dict[str, Any]], cluster_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    reasons = (cluster_result or {}).get("cluster_reasons") or {}
    for source in sources:
        source_id = source.get("source_id")
        if _source_tier(source) in ("Tier-1", "Tier-2", "Tier-3") and not source_tier_reason(source):
            errors.append(f"Source {source_id} has a scored tier without a recorded tier rationale")
        if source.get("independence_cluster_id") and not (
            source.get("cluster_reason") or source.get("shared_origin") or reasons.get(source_id)
        ):
            errors.append(f"Source {source_id} has a cluster without a recorded shared-origin reason")
    return {"valid": not errors, "errors": errors}


def _independent_execution(source: dict[str, Any]) -> bool:
    reproduction = source.get("reproduction")
    return bool(
        source.get("independent_execution")
        or source.get("third_party_measurement")
        or source.get("reproduction_id")
        or source.get("evidence_origin") == "reproduction"
        or (isinstance(reproduction, dict) and reproduction)
    )


def _source_quarantined(source: dict[str, Any] | None, cluster_map: dict[str, str]) -> bool:
    if not source:
        return False
    return bool(
        source.get("quarantine")
        or _source_tier(source) == "Quarantine"
        or cluster_map.get(source.get("source_id")) == "QUARANTINE"
    )


def _cluster_tier(cluster_id: str, sources: list[dict[str, Any]], cluster_map: dict[str, str]) -> str:
    tiers = [
        _source_tier(source) for source in sources
        if cluster_map.get(source.get("source_id")) == cluster_id and not _source_quarantined(source, cluster_map)
    ]
    for tier in ("Tier-1", "Tier-2", "Tier-3", "Discovery only"):
        if tier in tiers:
            return tier
    return "Unrated"


SCOPE_DIMENSIONS = ("time", "place", "version", "population", "conditions", "hardware", "workload", "region", "timeframe")


def _scope_value(record: dict[str, Any], field: str) -> Any:
    details = record.get("scope_details") or {}
    comparison = record.get("scope_comparison") or {}
    if isinstance(details, dict) and field in details:
        return details[field]
    if isinstance(comparison, dict) and field in comparison:
        return comparison[field]
    return None


def build_scope_table(claim: dict[str, Any], evidence: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build a visible claim-versus-evidence scope comparison table."""
    table: dict[str, dict[str, Any]] = {}
    for field in SCOPE_DIMENSIONS:
        left = _scope_value(claim, field)
        right = _scope_value(evidence, field)
        if left is None and right is None:
            continue
        if left is None or right is None:
            match = None
        else:
            match = normalize_text(str(left)).casefold() == normalize_text(str(right)).casefold()
        table[field] = {"claim": left, "evidence": right, "match": match}
    return table


def scope_table_errors(
    claim: dict[str, Any], evidence: dict[str, Any], require_table: bool = True,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    comparison = claim.get("scope_comparison")
    errors: list[str] = []
    if not isinstance(comparison, dict) or not comparison.get("rationale"):
        errors.append("Scope comparison requires a rationale")
    if not isinstance(comparison, dict) or comparison.get("status") not in ("match", "mismatch", "unknown"):
        errors.append("Scope comparison requires a valid status")
    supplied = comparison.get("dimensions") if isinstance(comparison, dict) else None
    table = supplied if isinstance(supplied, dict) and supplied else build_scope_table(claim, evidence)
    if require_table:
        if not table:
            errors.append("Scope comparison table is empty")
        complete = [
            row for row in table.values()
            if isinstance(row, dict) and row.get("claim") is not None and row.get("evidence") is not None
        ]
        if not complete:
            errors.append("Scope comparison table has no complete claim/evidence dimension")
        for field, row in table.items():
            if not isinstance(row, dict) or row.get("claim") is None or row.get("evidence") is None:
                errors.append(f"Scope comparison dimension {field} is incomplete")
    return errors, table


def _scope_matches(claim: dict[str, Any], evidence: dict[str, Any]) -> bool | None:
    """Return True for a scope match, False for mismatch, and None for unknown."""
    if claim.get("scope_match") == "mismatch" or evidence.get("scope_match") == "mismatch":
        return False
    comparison = evidence.get("scope_comparison") or claim.get("scope_comparison") or {}
    comparison_status = comparison.get("status") if isinstance(comparison, dict) else None
    if comparison_status == "mismatch":
        return False
    if comparison_status == "unknown":
        return None
    table = build_scope_table(claim, evidence)
    if table:
        if any(row.get("match") is False for row in table.values()):
            return False
        if all(row.get("match") is True for row in table.values()):
            return True
        return None
    if comparison_status == "match" or claim.get("scope_match") == "match" or evidence.get("scope_match") == "match":
        return True
    left = claim.get("scope_details")
    right = evidence.get("scope_details") or comparison
    if isinstance(left, dict) and isinstance(right, dict):
        common = [field for field in SCOPE_DIMENSIONS if field in left and field in right]
        if not common:
            return None
        for field in common:
            if normalize_text(str(left[field])).casefold() != normalize_text(str(right[field])).casefold():
                return False
        return True
    return None


def score_confidence(
    claim: dict[str, Any],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    quote_results: list[dict[str, Any]],
    rubric: dict[str, Any],
    as_of_date: str,
    quote_support_results: list[dict[str, Any]] | None = None,
    execution_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rules = {rule["id"]: rule for rule in rubric["rules"]}
    source_map = {source.get("source_id"): source for source in sources}
    declared_source_ids = set(claim.get("source_ids") or [])
    supporting_ids = set(claim.get("supporting_evidence_ids") or [])
    contradicting_ids = set(claim.get("contradicting_evidence_ids") or [])
    if not supporting_ids:
        supporting_ids = {
            item.get("evidence_id") for item in evidence
            if item.get("claim_id") == claim.get("claim_id") and item.get("support_or_contradiction") == "supports"
        }
    if not contradicting_ids:
        contradicting_ids = {
            item.get("evidence_id") for item in evidence
            if item.get("claim_id") == claim.get("claim_id") and item.get("support_or_contradiction") == "contradicts"
        }
    supporting_evidence = [item for item in evidence if item.get("evidence_id") in supporting_ids]
    contradicting_evidence = [item for item in evidence if item.get("evidence_id") in contradicting_ids]
    supporting_by_id = {
        item.get("evidence_id"): item
        for item in supporting_evidence
        if item.get("evidence_id") is not None
    }
    support_votes: dict[str, list[str]] = {}
    claim_level_support_blocked = False

    def record_support_vote(evidence_id: Any, vote: Any) -> None:
        if evidence_id in supporting_by_id and vote in ("supports", "partial", "unrelated"):
            support_votes.setdefault(evidence_id, []).append(vote)

    # Keep every vote: a later ``supports`` review must not erase an earlier
    # partial or unrelated vote for the same evidence item.
    for item in supporting_evidence:
        record_support_vote(item.get("evidence_id"), item.get("support_vote"))
    for review in quote_support_results or []:
        if review.get("claim_id") != claim.get("claim_id"):
            continue
        vote = review.get("support_vote")
        if vote not in ("supports", "partial", "unrelated"):
            continue
        evidence_id = review.get("evidence_id")
        if evidence_id is not None:
            record_support_vote(evidence_id, vote)
            continue
        if vote not in ("partial", "unrelated"):
            continue

        # A null evidence ID denotes the claim-level quotation. Apply its
        # non-supporting vote to matching evidence when possible; if the quote
        # cannot be identified, exclude all supporting evidence rather than
        # leaking cluster or primary-source points.
        claim_level_support_blocked = True
        review_quote = review.get("exact_quotation") or claim.get("supporting_quote")
        matching_items = [
            item for item in supporting_evidence
            if review_quote and item.get("exact_quotation") == review_quote
        ]
        if not matching_items:
            matching_items = list(supporting_evidence)
        for item in matching_items:
            record_support_vote(item.get("evidence_id"), vote)

    non_supporting_evidence_ids = {
        evidence_id
        for evidence_id, votes in support_votes.items()
        if any(vote in ("partial", "unrelated") for vote in votes)
    }
    eligible_supporting_evidence = [
        item for item in supporting_evidence
        if item.get("evidence_id") not in non_supporting_evidence_ids
    ]
    supporting_source_ids = {
        item.get("source_id") for item in supporting_evidence if item.get("source_id")
    } or declared_source_ids
    contradicting_source_ids = {
        item.get("source_id") for item in contradicting_evidence if item.get("source_id")
    }
    if eligible_supporting_evidence:
        eligible_supporting_source_ids = {
            item.get("source_id") for item in eligible_supporting_evidence if item.get("source_id")
        }
    elif supporting_evidence:
        eligible_supporting_source_ids = set()
    else:
        eligible_supporting_source_ids = (
            set() if claim_level_support_blocked else set(supporting_source_ids)
        )
    related_source_ids = declared_source_ids | supporting_source_ids | contradicting_source_ids
    related_sources = [source_map[source_id] for source_id in related_source_ids if source_id in source_map]

    cluster_map = {
        source.get("source_id"): source.get("independence_cluster_id") or source.get("source_independence_cluster_id")
        for source in related_sources
        if source.get("independence_cluster_id") or source.get("source_independence_cluster_id")
    }
    if len(cluster_map) < len(related_sources) and related_sources:
        computed = cluster_sources(related_sources)["source_cluster_map"]
        for source in related_sources:
            source_id = source.get("source_id")
            if source_id not in cluster_map and computed.get(source_id):
                cluster_map[source_id] = computed[source_id]

    claim_quote_results = [result for result in quote_results if result.get("claim_id") == claim.get("claim_id")]
    failed_evidence_ids = {
        result.get("evidence_id") for result in claim_quote_results
        if result.get("quarantine_required") and result.get("evidence_id")
    }
    claim_level_quote_failed = any(
        result.get("quarantine_required") and not result.get("evidence_id")
        for result in claim_quote_results
    )
    quote_failed_source_ids = set()
    quote_review_required = False
    if claim_level_quote_failed:
        if len(supporting_evidence) <= 1:
            if supporting_evidence:
                failed_evidence_ids.update(item.get("evidence_id") for item in supporting_evidence)
            else:
                quote_failed_source_ids.update(supporting_source_ids)
        else:
            quote_review_required = True

    def evidence_quarantined(item: dict[str, Any]) -> bool:
        source = source_map.get(item.get("source_id"))
        return bool(
            item.get("quarantine")
            or item.get("evidence_id") in failed_evidence_ids
            or item.get("source_id") in quote_failed_source_ids
            or _source_quarantined(source, cluster_map)
        )

    quarantined_evidence_ids = {
        item.get("evidence_id") for item in supporting_evidence + contradicting_evidence
        if evidence_quarantined(item)
    }
    quarantined_source_ids = {
        source.get("source_id") for source in related_sources
        if _source_quarantined(source, cluster_map) or source.get("source_id") in quote_failed_source_ids
    }
    active_supporting_evidence = [item for item in eligible_supporting_evidence if not evidence_quarantined(item)]
    if eligible_supporting_evidence:
        active_supporting_source_ids = {
            item.get("source_id") for item in active_supporting_evidence if item.get("source_id")
        }
    elif not supporting_evidence:
        active_supporting_source_ids = {
            source_id for source_id in eligible_supporting_source_ids
            if source_id not in quote_failed_source_ids
            and not _source_quarantined(source_map.get(source_id), cluster_map)
        }
    else:
        active_supporting_source_ids = set()
    active_supporting_sources = [
        source_map[source_id] for source_id in active_supporting_source_ids if source_id in source_map
    ]
    had_supporting_evidence = bool(eligible_supporting_evidence or eligible_supporting_source_ids)
    all_supporting_quarantined = had_supporting_evidence and not active_supporting_evidence and not active_supporting_sources
    explicit_quarantine = claim.get("review_status") == "Quarantined"
    numerical_relevant = claim.get("claim_type") == "numeric" or claim.get("numerical_audit_required") is True
    numerical_status = "N/A" if not numerical_relevant else "Not attempted"

    # Routed claims are execution-gated. A rubric bonus is available only when
    # the corresponding real execution result is present, valid, and passed.
    strict_execution = bool(claim.get("verification_path"))
    execution_by_check: dict[str, list[dict[str, Any]]] = {}
    for record in execution_results or []:
        if record.get("claim_id") == claim.get("claim_id"):
            execution_by_check.setdefault(record.get("check_id"), []).append(record)

    def execution_passed(check_id: str) -> bool:
        if not strict_execution:
            return True
        records = execution_by_check.get(check_id) or []
        return bool(
            len(records) == 1
            and not verify.execution_record_errors(records[0])
            and records[0].get("status") == "passed"
        )

    evidence_checks_passed = all(
        execution_passed(check_id)
        for check_id in ("schema_validation", "retrieval_proof", "source_independence_audit")
    )

    if explicit_quarantine or all_supporting_quarantined:
        return {
            "claim_id": claim.get("claim_id"),
            "claim_confidence": rubric.get("quarantine_score", 0.0),
            "confidence_rules_fired": [{"rule": "quarantined_evidence", "points": 0.0, "detail": "All supporting evidence is quarantined or the claim is explicitly quarantined"}],
            "quarantined": True,
            "quarantined_evidence_ids": sorted(quarantined_evidence_ids),
            "non_supporting_evidence_ids": sorted(non_supporting_evidence_ids),
            "quarantined_source_ids": sorted(quarantined_source_ids),
            "numerical_audit_status": numerical_status,
            "quote_review_required": quote_review_required,
            "supporting_cluster_ids": [],
            "contradicting_cluster_ids": [],
            "primary_tier1": False,
            "quote_verified": False,
            "scope_matched_contradiction": False,
            "all_supporting_quarantined": all_supporting_quarantined,
        }

    score = 0.0
    fired = []

    def add_rule(rule_id: str, detail: str, points: float | None = None) -> None:
        nonlocal score
        if points is None:
            points = float(rules[rule_id]["points"])
        score += points
        fired.append({"rule": rule_id, "points": points, "detail": detail})

    supporting_clusters = sorted({
        cluster_map.get(source.get("source_id")) for source in active_supporting_sources
        if cluster_map.get(source.get("source_id")) not in (None, "QUARANTINE")
    }) if evidence_checks_passed else []
    if evidence_checks_passed:
        cluster_rule = rules["independent_evidence_cluster"]
        for cluster in supporting_clusters[:int(cluster_rule.get("max_applications", 2))]:
            tier = _cluster_tier(cluster, active_supporting_sources, cluster_map)
            points = float(cluster_rule.get("tier_points", {}).get(tier, 0.0))
            if points:
                add_rule("independent_evidence_cluster", f"Cluster {cluster} ({tier})", points)

        if any(source.get("primary_source") or _source_tier(source) == "Tier-1" for source in active_supporting_sources):
            add_rule("primary_tier1_source", "At least one active primary or Tier-1 source")

    active_evidence_ids = {item.get("evidence_id") for item in active_supporting_evidence}
    relevant_quote_results = [
        result for result in claim_quote_results
        if not result.get("evidence_id") or result.get("evidence_id") in active_evidence_ids
    ]
    if non_supporting_evidence_ids or claim_level_support_blocked:
        quote_review_required = True
        quote_verified = False
    else:
        if any(
            (result.get("status") not in (None, "match")) or result.get("quarantine_required")
            for result in relevant_quote_results
        ):
            quote_review_required = True
        quote_verified = bool(relevant_quote_results) and all(
            result.get("verified") and not result.get("quarantine_required")
            for result in relevant_quote_results
        )
    if strict_execution and not execution_passed("quote_verification"):
        quote_review_required = True
        quote_verified = False
    if quote_verified:
        add_rule("quote_verified_by_code", "Exact quotation match verified by code")

    if numerical_relevant:
        audit = claim.get("numerical_audit") or {}
        audit_passed = audit.get("passed") is True or (
            audit.get("performed") is True
            and not audit.get("discrepancies")
            and audit.get("reproduction_status") in ("Independently recalculated", "Independently reproduced")
        )
        if audit_passed and (not strict_execution or execution_passed("numerical_audit")):
            numerical_status = "Passed"
            add_rule("numerical_audit_passed", "Numeric claim audit passed")
        elif audit_passed:
            numerical_status = "Incomplete"
        elif audit.get("performed"):
            numerical_status = "Failed" if audit.get("discrepancies") else "Incomplete"
        else:
            numerical_status = "Not attempted"
    else:
        numerical_status = "N/A"

    contradicting_clusters = set()
    for item in contradicting_evidence:
        table_errors, _ = scope_table_errors(claim, item, require_table=True)
        if table_errors or evidence_quarantined(item) or _scope_matches(claim, item) is not True:
            continue
        cluster = cluster_map.get(item.get("source_id"))
        if cluster and cluster != "QUARANTINE":
            contradicting_clusters.add(cluster)
    contradiction_rule = rules["contradicting_evidence_cluster"]
    for cluster in sorted(contradicting_clusters)[:int(contradiction_rule.get("max_applications", 2))]:
        add_rule("contradicting_evidence_cluster", f"Scope-matched contradicting cluster: {cluster}")

    stale = freshness_status(
        claim, active_supporting_sources, active_supporting_evidence, as_of_date,
        rubric.get("freshness_rules"),
    )
    if stale["stale"]:
        add_rule("stale_evidence", "; ".join(stale["reasons"]))

    decimals = int(rubric.get("rounding_decimals", 2))
    score = max(float(rubric.get("minimum", 0.0)), min(float(rubric.get("maximum", 1.0)), score))
    ceiling = rubric.get("verdict_ceilings", {}).get(claim.get("verification_status"))
    if ceiling is not None and score > float(ceiling):
        previous = score
        score = float(ceiling)
        fired.append({
            "rule": "verdict_ceiling",
            "points": round(score - previous, 2),
            "detail": f"{claim.get('verification_status')} score capped at {ceiling}",
        })
    score = round(score, decimals)
    return {
        "claim_id": claim.get("claim_id"),
        "claim_confidence": score,
        "confidence_rules_fired": fired,
        "independent_cluster_count": len(supporting_clusters),
        "contradicting_cluster_count": len(contradicting_clusters),
        "quarantined": False,
        "quarantined_evidence_ids": sorted(quarantined_evidence_ids),
        "non_supporting_evidence_ids": sorted(non_supporting_evidence_ids),
        "quarantined_source_ids": sorted(quarantined_source_ids),
        "numerical_audit_status": numerical_status,
        "quote_review_required": quote_review_required,
        "verdict_ceiling": ceiling,
        "supporting_cluster_ids": supporting_clusters,
        "contradicting_cluster_ids": sorted(contradicting_clusters),
        "primary_tier1": evidence_checks_passed and any(source.get("primary_source") or _source_tier(source) == "Tier-1" for source in active_supporting_sources),
        "quote_verified": quote_verified,
        "scope_matched_contradiction": bool(contradicting_clusters),
        "all_supporting_quarantined": all_supporting_quarantined,
        "freshness": stale,
        "score_explanation": {
            "as_of_date": as_of_date,
            "rubric_version": rubric.get("version"),
            "execution_gated": strict_execution,
            "execution_prerequisites_met": evidence_checks_passed,
            "rules_fired": fired,
            "supporting_clusters": supporting_clusters,
            "source_tier_reasons": {
                source.get("source_id"): source_tier_reason(source)
                for source in active_supporting_sources
            },
            "contradicting_clusters": sorted(contradicting_clusters),
            "caps": {
                "disputed_ceiling": ceiling,
                "confirmed_min_score": rubric.get("confirmed_min_score", 0.70),
                "score_min": rubric.get("minimum", 0.0),
                "score_max": rubric.get("maximum", 1.0),
            },
        },
    }


# ---------------------------------------------------------------------------
# Verdict, coverage, and dependency gates
# ---------------------------------------------------------------------------

_SUBJECT_LEADING_STOPWORDS = {
    "a", "an", "the", "this", "that", "these", "those", "by", "with",
    "without", "in", "on", "at", "to", "of", "and", "or", "but", "if",
    "then", "when", "as", "is", "are", "was", "were", "be", "been",
    "being", "it", "its", "he", "she", "they", "we", "you", "i",
}
_GENERIC_SUBJECT_WORDS = _SUBJECT_LEADING_STOPWORDS | {
    "engine", "vendor", "product", "source", "claim", "report", "page",
    "document", "documentation", "official", "independent", "circular",
    "default", "same", "new", "old", "value", "item", "data", "test",
    "fixture", "research", "question", "answer", "status", "verified",
    "confirmed", "single", "disputed", "rejected", "unverified", "creator",
    "author", "founder", "developer", "inventor", "says", "say", "returns",
    "return", "supports", "support",
}
_SUBJECT_PHRASE_PATTERN = re.compile(
    r"\b[A-Z][A-Za-z0-9_.-]*(?:\s+[A-Z][A-Za-z0-9_.-]*)*\b"
)


def _subject_phrases(text: str, include_generic: bool = False) -> list[str]:
    """Extract subject phrases, optionally including generic subject labels."""
    phrases: list[str] = []
    seen: set[str] = set()
    for match in _SUBJECT_PHRASE_PATTERN.finditer(text or ""):
        words = re.findall(r"[A-Za-z0-9_.-]+", match.group(0))
        while words and words[0].strip(".-_").casefold() in _SUBJECT_LEADING_STOPWORDS:
            words.pop(0)
        def is_generic(word: str) -> bool:
            if len(words) > 1 and len(word) == 1 and word.isupper():
                return False
            return word.strip(".-_").casefold() in _GENERIC_SUBJECT_WORDS

        if not words or (not include_generic and all(is_generic(word) for word in words)):
            continue
        phrase = " ".join(words)
        if phrase.casefold() not in seen:
            seen.add(phrase.casefold())
            phrases.append(phrase)
    return phrases


def _content_words(text: str) -> set[str]:
    words = set()
    for word in re.findall(r"[A-Za-z0-9_.-]+", normalize_text(text).casefold()):
        cleaned = word.strip(".-_")
        if cleaned and cleaned not in _SUBJECT_LEADING_STOPWORDS:
            words.add(cleaned)
    return words


def _missing_subject_phrases(claim: dict[str, Any], quote: str) -> list[str]:
    explicit_subject = claim.get("subject") or claim.get("subject_text")
    if explicit_subject:
        if isinstance(explicit_subject, (list, tuple)):
            phrases = [str(item) for item in explicit_subject if str(item).strip()]
        else:
            phrases = [str(explicit_subject)]
    else:
        claim_text = str(claim.get("claim_text") or "")
        phrases = _subject_phrases(claim_text, include_generic=True)
        if not phrases or not (_content_words(claim_text) & _content_words(quote)):
            return []
        # Capitalized sentence-opening words are not necessarily subjects.
        # Only inferred multi-word names are checked automatically; explicit
        # one-word subjects and reviewer judgments remain supported.
        phrases = [p for p in phrases if " " in p]
    normalized_quote = normalize_text(quote).casefold()
    missing = []
    for phrase in phrases:
        normalized_phrase = normalize_text(phrase).casefold()
        if not re.search(r"(?<!\w)" + re.escape(normalized_phrase) + r"(?!\w)", normalized_quote):
            missing.append(phrase)
    return missing


def check_quote_support(
    claim: dict[str, Any],
    evidence: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    require_for_confirmed: bool = True,
) -> dict[str, Any]:
    """Validate independent support votes for quotations used by a claim.

    A quotation's presence on a page is not enough to prove that it supports
    the claim. Confirmed and Single Source verdicts require a fresh-context
    ``supports`` vote for every supporting quotation. Other verdicts retain
    the reviews as review metadata and request review when a vote is missing
    or not supportive.
    """
    claim_id = claim.get("claim_id")
    related = [item for item in evidence if item.get("claim_id") == claim_id]
    supporting_quotes = [
        item for item in related
        if item.get("support_or_contradiction") == "supports"
        and item.get("exact_quotation")
    ]
    claim_quote = claim.get("supporting_quote")
    if claim_quote and (
        not supporting_quotes
        or not any(item.get("exact_quotation") == claim_quote for item in supporting_quotes)
    ):
        # Evidence-level quotations and a distinct claim-level quotation are
        # separate supporting quotes; each needs its own support vote.
        supporting_quotes.append({"evidence_id": None, "exact_quotation": claim_quote})
    claim_reviews = [review for review in reviews if review.get("claim_id") == claim_id]
    supporting_review_ids = {item.get("evidence_id") for item in supporting_quotes}
    effective_reviews: list[dict[str, Any]] = []
    for review in claim_reviews:
        effective = dict(review)
        if review.get("evidence_id") in supporting_review_ids:
            missing_subjects = _missing_subject_phrases(claim, str(review.get("exact_quotation") or ""))
            if missing_subjects:
                effective["missing_subject"] = missing_subjects
                if effective.get("support_vote") == "supports":
                    effective["support_vote"] = "partial"
                    effective["review_reason"] = "Quotation does not name the claim subject"
        effective_reviews.append(effective)
    review_map: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    review_required = False
    for review in effective_reviews:
        evidence_id = review.get("evidence_id")
        if evidence_id in review_map:
            errors.append(f"Duplicate quote-support review for {evidence_id}")
        review_map[evidence_id] = review
        if review.get("support_vote") not in ("supports", "partial", "unrelated"):
            errors.append(f"Invalid quote-support vote for {evidence_id}")
        if review.get("separate_context") is not True or not review.get("context_id"):
            errors.append(f"Quote-support review {evidence_id} requires a separate recorded context")
        if review.get("claim_text") != claim.get("claim_text"):
            errors.append(f"Quote-support review {evidence_id} has mismatched claim text")
        try:
            hard.normalize_utc_timestamp(review.get("reviewed_at"))
        except ValueError as exc:
            errors.append(f"Quote-support review {evidence_id}: {exc}")
    unsupported_quote_ids: set[str] = set()
    for item in supporting_quotes:
        evidence_id = item.get("evidence_id")
        review = review_map.get(evidence_id)
        expected_quote = item.get("exact_quotation") or claim.get("supporting_quote")
        quote_label = str(evidence_id or "claim quotation")
        if review is None:
            unsupported_quote_ids.add(quote_label)
            review_required = True
            if require_for_confirmed and claim.get("verification_status") == "Confirmed":
                errors.append(f"Confirmed claim {claim_id} lacks a quote-support review for {evidence_id or 'claim quotation'}")
            continue
        if review.get("exact_quotation") != expected_quote:
            unsupported_quote_ids.add(quote_label)
            errors.append(f"Quote-support review {evidence_id} has mismatched quotation")
        if review.get("support_vote") != "supports":
            unsupported_quote_ids.add(quote_label)
            review_required = True
            if require_for_confirmed and claim.get("verification_status") == "Confirmed":
                errors.append(f"Confirmed claim {claim_id} has non-supporting quote vote for {evidence_id}: {review.get('support_vote')}")
    return {
        "valid": not errors,
        "errors": errors,
        "review_required": review_required,
        "required_for_confirmed": bool(supporting_quotes),
        "reviewed_evidence_ids": sorted(str(key) for key in review_map if key is not None),
        "reviews": effective_reviews,
        "all_supporting_quotes_supported": not unsupported_quote_ids,
        "unsupported_quote_ids": sorted(unsupported_quote_ids),
        "supporting_quote_count": len(supporting_quotes),
    }


def check_verdict(
    claim: dict[str, Any],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    quote_results: list[dict[str, Any]],
    rubric: dict[str, Any],
    as_of_date: str,
    quote_support_results: list[dict[str, Any]] | None = None,
    require_quote_support: bool = True,
    execution_results: list[dict[str, Any]] | None = None,
    agent_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    support_review = check_quote_support(
        claim, evidence, quote_support_results or [], require_for_confirmed=require_quote_support,
    )
    score = score_confidence(
        claim, sources, evidence, quote_results, rubric, as_of_date,
        quote_support_results=support_review["reviews"],
        execution_results=execution_results,
    )
    path_audit = None
    if claim.get("verification_path"):
        path_audit = verify.audit_claim_execution(
            claim, execution_results or [], agent_records, include_final=False,
        )
    path_checks_passed = path_audit is None or path_audit["all_checks_passed"]
    path_execution_ok = path_audit is None or path_audit["execution_complete"]
    support_votes_ok = (
        support_review["valid"]
        and support_review["all_supporting_quotes_supported"]
        and not score.get("non_supporting_evidence_ids")
    )
    related_evidence = [item for item in evidence if item.get("claim_id") == claim.get("claim_id")]
    has_quotes = bool(claim.get("supporting_quote") or any(item.get("exact_quotation") for item in related_evidence))
    quote_ok = has_quotes and score.get("quote_verified", False)
    scope_comparison = claim.get("scope_comparison") or {}
    contradicting_items = [item for item in related_evidence if item.get("support_or_contradiction") == "contradicts"]
    scope_table_ok = True
    if contradicting_items:
        scope_table_ok = any(
            not scope_table_errors(claim, item, require_table=True)[0]
            and _scope_matches(claim, item) is True
            for item in contradicting_items
        )
    scope_ok = (
        claim.get("scope_match") == "match" or scope_comparison.get("status") == "match"
    ) and scope_table_ok
    unresolved_contradiction = any(
        item.get("support_or_contradiction") == "contradicts" and _scope_matches(claim, item) is not False
        for item in related_evidence
    )
    type_ok = claim.get("claim_type") not in ("prediction", "opinion")
    supporting_count = int(score.get("independent_cluster_count", 0))
    contradicting_count = int(score.get("contradicting_cluster_count", 0))
    confirmed_requirements = bool(
        supporting_count >= 2
        and score.get("primary_tier1")
        and quote_ok
        and support_votes_ok
        and path_checks_passed
        and score.get("claim_confidence", 0.0) >= float(rubric.get("confirmed_min_score", 0.70))
        and not unresolved_contradiction
        and type_ok
        and not score.get("quarantined")
    )
    allowed = set()
    if confirmed_requirements:
        allowed.add("Confirmed")
    if supporting_count >= 1 and has_quotes and quote_ok and support_votes_ok and path_checks_passed and not score.get("quarantined"):
        allowed.add("Single Source")
    dispute_ceiling = float(rubric.get("verdict_ceilings", {}).get("Disputed", 0.60))
    if contradicting_count > 0 and scope_ok and path_execution_ok and score.get("claim_confidence", 0.0) <= dispute_ceiling:
        allowed.add("Disputed")
    if (
        contradicting_count > 0
        and (supporting_count == 0 or contradicting_count >= supporting_count)
        and scope_ok
        and path_execution_ok
        and claim.get("dispute_basis") in ("direct_contradiction", "correction", "retraction")
    ):
        allowed.add("Rejected")
    if (
        supporting_count == 0
        or not quote_ok
        or not support_votes_ok
        or not type_ok
        or unresolved_contradiction
        or score.get("quarantined")
        or (path_audit is not None and not path_execution_ok)
    ):
        allowed.add("Unverified")
    if not allowed:
        allowed.add("Unverified")

    errors = list(support_review["errors"])
    verdict = claim.get("verification_status")
    if path_audit is not None:
        if verdict in ("Confirmed", "Single Source") and not path_checks_passed:
            errors.append("Verification path mandatory checks have not all passed")
        if verdict in ("Confirmed", "Single Source", "Disputed", "Rejected") and not path_execution_ok:
            errors.append("Verification path has incomplete or blocked mandatory checks")
    if not support_votes_ok and verdict in ("Confirmed", "Single Source"):
        errors.append("Verdict requires a 'supports' vote for every supporting quote")
    if verdict not in allowed:
        errors.append(f"Verdict {verdict} is not allowed by the evidence graph; allowed: {sorted(allowed)}")
    if verdict == "Confirmed":
        if supporting_count < 2:
            errors.append("Confirmed requires at least two independent evidence clusters")
        if not support_review["valid"]:
            errors.append("Confirmed requires valid independent quote-support reviews")
        if not confirmed_requirements:
            errors.append("Confirmed requirements are not satisfied")
        if score.get("claim_confidence", 0.0) < float(rubric.get("confirmed_min_score", 0.70)):
            errors.append("Confirmed claim is below the configured minimum score")
    if verdict == "Disputed":
        if not scope_ok:
            errors.append("Disputed requires a recorded scope match")
        if score.get("claim_confidence", 0.0) > dispute_ceiling:
            errors.append("Disputed claim exceeds the 0.60 score ceiling")
        if float(claim.get("claim_confidence", 0.0)) > dispute_ceiling:
            errors.append("Stored Disputed confidence exceeds the 0.60 score ceiling")
    if "claim_confidence" in claim and abs(float(claim["claim_confidence"]) - float(score.get("claim_confidence", 0.0))) > 0.001:
        errors.append("Stored claim_confidence does not match deterministic scoring")

    single_source_actions: list[str] = []

    def require_single_source_action(action: str) -> None:
        if action not in single_source_actions:
            single_source_actions.append(action)

    if supporting_count == 0:
        require_single_source_action(
            "Record retrieved evidence or perform an authorized web/market search; a search excerpt is not an original-page capture."
        )
    elif supporting_count == 1:
        require_single_source_action(
            "If authorized and within budget, search for a second independent cluster; otherwise retain the single-source limitation and human review."
        )
    if not has_quotes:
        require_single_source_action("Capture the original page and verify an exact quotation; do not invent or repair missing quotation text.")
    elif not quote_ok:
        require_single_source_action("Resolve the failed or non-exact quotation check before accepting a supported verdict.")
    if not support_votes_ok:
        require_single_source_action("Obtain a fresh-context supports/partial/unrelated review for every supporting quotation.")
    if score.get("quarantined"):
        require_single_source_action("Resolve the claim/evidence quarantine or leave the claim Unverified.")
    if path_audit is None:
        require_single_source_action("Run route-claims and the completion gate before claiming full verification.")
    else:
        if not path_execution_ok:
            require_single_source_action("Execute and record every mandatory check for the assigned verification path.")
        if not path_checks_passed:
            require_single_source_action("Resolve failed mandatory checks or disclose insufficient evidence; do not claim full verification.")

    single_source_review = {
        "evidence_gate_allows_single_source": "Single Source" in allowed,
        "fully_verified": bool(path_audit is not None and path_checks_passed and path_execution_ok),
        "independent_supporting_clusters": supporting_count,
        "exact_quote_verified": bool(quote_ok),
        "quote_support_votes_ok": bool(support_votes_ok),
        "quarantined": bool(score.get("quarantined")),
        "required_actions": single_source_actions,
    }
    return {
        "claim_id": claim.get("claim_id"),
        "verdict": verdict,
        "allowed_verdicts": sorted(allowed),
        "score": score.get("claim_confidence"),
        "confirmed_requirements_met": confirmed_requirements,
        "support_votes_ok": support_votes_ok,
        "scope_ok": scope_ok,
        "quote_support_review": support_review,
        "verification_path_audit": path_audit,
        "single_source_review": single_source_review,
        "errors": errors,
        "score_result": score,
    }


def check_verdicts(
    claims: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    quote_results: list[dict[str, Any]],
    rubric: dict[str, Any],
    as_of_date: str,
    quote_support_results: list[dict[str, Any]] | None = None,
    require_quote_support: bool = True,
    execution_results: list[dict[str, Any]] | None = None,
    agent_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    results = [
        check_verdict(
            claim, sources, evidence, quote_results, rubric, as_of_date,
            quote_support_results=quote_support_results,
            require_quote_support=require_quote_support,
            execution_results=execution_results,
            agent_records=agent_records,
        )
        for claim in claims
    ]
    errors = [f"{result['claim_id']}: {error}" for result in results for error in result["errors"]]
    confirmed_scores = [result["score"] for result in results if result["verdict"] == "Confirmed"]
    single_source_scores = [result["score"] for result in results if result["verdict"] == "Single Source"]
    if confirmed_scores and single_source_scores and min(confirmed_scores) < max(single_source_scores):
        errors.append("Verdict-score consistency: a Confirmed claim scores below a Single Source claim")
    return {"valid": not errors, "errors": errors, "results": results}


def commit_verdict(
    claim: dict[str, Any],
    sources: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    quote_results: list[dict[str, Any]],
    rubric: dict[str, Any],
    as_of_date: str,
    proposed_verdict: str,
    quote_support_results: list[dict[str, Any]] | None = None,
    timestamp: str | None = None,
    execution_results: list[dict[str, Any]] | None = None,
    agent_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate and write a proposed verdict without modifying the input."""
    if proposed_verdict not in ("Confirmed", "Single Source", "Disputed", "Rejected", "Unverified"):
        return {"valid": False, "errors": [f"Unknown verdict: {proposed_verdict}"], "claim": claim}
    candidate = dict(claim)
    candidate["verification_status"] = proposed_verdict
    preliminary_review = check_quote_support(candidate, evidence, quote_support_results or [])
    preliminary = score_confidence(
        candidate, sources, evidence, quote_results, rubric, as_of_date,
        quote_support_results=preliminary_review["reviews"],
        execution_results=execution_results,
    )
    candidate["claim_confidence"] = preliminary.get("claim_confidence", 0.0)
    result = check_verdict(
        candidate, sources, evidence, quote_results, rubric, as_of_date,
        quote_support_results=quote_support_results,
        execution_results=execution_results,
        agent_records=agent_records,
    )
    if result["errors"]:
        return {"valid": False, "errors": result["errors"], "claim": claim, "verdict_result": result}
    score = result["score_result"]
    updated = dict(claim)
    updated["verification_status"] = proposed_verdict
    updated["claim_confidence"] = score.get("claim_confidence", 0.0)
    updated["confidence_rules_fired"] = score.get("confidence_rules_fired", [])
    updated["claim_confidence_rationale"] = "; ".join(
        f"{item['rule']} ({item['points']:+.2f})" for item in score.get("confidence_rules_fired", [])
    ) or "No confidence rules fired"
    updated["verification_history"] = list(claim.get("verification_history") or [])
    updated["verification_history"].append({
        "timestamp": hard.normalize_utc_timestamp(timestamp or hard.utc_now()),
        "agent_role": "deterministic-verdict-writer",
        "agent_id": None,
        "action": "assign-verdict",
        "result": proposed_verdict,
        "evidence_ids": list(claim.get("supporting_evidence_ids") or []) + list(claim.get("contradicting_evidence_ids") or []),
    })
    return {"valid": True, "errors": [], "claim": updated, "verdict_result": result}


def check_coverage(questions: list[dict[str, Any]], claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Require a final, auditable outcome for every research question."""
    question_map: dict[str, dict[str, Any]] = {}
    claims_by_question: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    limitations: list[str] = []
    allowed_statuses = {"Answered", "Investigated", "Partially answered", "Unanswered"}
    allowed_reason_codes = {
        "NO_SOURCES_FOUND", "SOURCES_PAYWALLED", "CONFLICTING_EVIDENCE_TOO_HIGH",
        "OUT_OF_SCOPE", "BUDGET_EXHAUSTED", "TOOL_UNAVAILABLE", "OTHER",
    }
    for question in questions:
        question_id = question.get("question_id")
        if not question_id:
            errors.append("Question is missing question_id")
            continue
        if question_id in question_map:
            errors.append(f"Duplicate question ID: {question_id}")
        question_map[question_id] = question
    claim_ids = {claim.get("claim_id") for claim in claims}
    for claim in claims:
        question_id = claim.get("research_question_id")
        claims_by_question.setdefault(question_id, []).append(claim)
        if question_id not in question_map:
            errors.append(f"Orphan claim {claim.get('claim_id')}: unknown question {question_id}")
        if claim.get("verification_status") not in ("Confirmed", "Single Source", "Disputed", "Rejected", "Unverified"):
            errors.append(f"Claim {claim.get('claim_id')} has no permitted final verdict")
    answered = 0
    unanswered = 0
    for question_id, question in question_map.items():
        linked = claims_by_question.get(question_id, [])
        status = question.get("status")
        reason = question.get("reason")
        reason_code = question.get("reason_code")
        if status not in allowed_statuses:
            errors.append(f"Question {question_id} has invalid or non-final status: {status}")
            continue
        if reason_code and reason_code not in allowed_reason_codes:
            errors.append(f"Question {question_id} has unknown reason_code: {reason_code}")
        if status == "Unanswered":
            if not reason:
                errors.append(f"Question {question_id} is Unanswered without a reason")
            if linked:
                errors.append(f"Question {question_id} is Unanswered but has linked claims")
            unanswered += 1
            limitations.append(f"{question_id}: {reason or 'reason missing'}")
            continue
        if not linked:
            errors.append(f"Orphaned question {question_id} is {status} but has no linked claims; use Unanswered with a reason")
            continue
        answered += 1
        for answer_id in question.get("answer_claim_ids") or []:
            if answer_id not in claim_ids:
                errors.append(f"Question {question_id} references unknown answer claim {answer_id}")
        if any(claim.get("verification_status") == "Unverified" for claim in linked):
            limitations.append(f"{question_id}: insufficient evidence")
        if any(claim.get("verification_status") == "Disputed" for claim in linked):
            limitations.append(f"{question_id}: contradictory evidence")
    total = len(question_map)
    return {
        "valid": not errors,
        "errors": errors,
        "limitations": sorted(set(limitations)),
        "total_questions": total,
        "answered_questions": answered,
        "unanswered_questions": unanswered,
        "coverage_percentage": round((answered / total) * 100, 2) if total else 0.0,
        "final_states": {question_id: question.get("status") for question_id, question in question_map.items()},
    }


def apply_coverage_limitations(report: dict[str, Any], coverage: dict[str, Any]) -> dict[str, Any]:
    updated = dict(report)
    updated["coverage_limitations"] = coverage.get("limitations", [])
    updated["limitations"] = sorted(set(report.get("limitations", []) + coverage.get("limitations", [])))
    return updated


def check_dependencies(claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Check direct and transitive dependency invalidation and cycles."""
    claim_map = {claim.get("claim_id"): claim for claim in claims}
    errors: list[str] = []
    re_evaluation: set[str] = set()
    graph: dict[str, list[str]] = {claim.get("claim_id"): [] for claim in claims}
    for claim in claims:
        claim_id = claim.get("claim_id")
        for parent_id in claim.get("depends_on_claim_ids") or []:
            if parent_id not in claim_map:
                errors.append(f"Claim {claim_id} depends on unknown claim {parent_id}")
                continue
            graph[claim_id].append(parent_id)
    cycles: list[list[str]] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(claim_id: str, path: list[str]) -> None:
        if claim_id in visiting:
            start = path.index(claim_id) if claim_id in path else 0
            cycle = path[start:] + [claim_id]
            if cycle not in cycles:
                cycles.append(cycle)
            return
        if claim_id in visited:
            return
        visiting.add(claim_id)
        for parent_id in graph.get(claim_id, []):
            visit(parent_id, path + [parent_id])
        visiting.remove(claim_id)
        visited.add(claim_id)

    for claim_id in graph:
        visit(claim_id, [claim_id])
    for cycle in cycles:
        errors.append(f"Circular claim dependency: {' -> '.join(cycle)}")

    def rejected_ancestor(claim_id: str, seen: set[str]) -> str | None:
        if claim_id in seen:
            return None
        seen = set(seen)
        seen.add(claim_id)
        for parent_id in graph.get(claim_id, []):
            parent = claim_map.get(parent_id, {})
            if parent.get("verification_status") == "Rejected":
                return parent_id
            nested = rejected_ancestor(parent_id, seen)
            if nested:
                return nested
        return None

    for claim in claims:
        claim_id = claim.get("claim_id")
        if claim.get("dependency_type") not in ("requires", "supports"):
            continue
        rejected_parent = rejected_ancestor(claim_id, set())
        if rejected_parent:
            re_evaluation.add(claim_id)
            if claim.get("verification_status") == "Confirmed":
                errors.append(f"Claim {claim_id} is Confirmed but depends on Rejected claim {rejected_parent}")
    return {
        "valid": not errors,
        "errors": errors,
        "re_evaluation_required": sorted(re_evaluation),
        "cycles": cycles,
    }


def apply_dependency_invalidation(claims: list[dict[str, Any]], timestamp: str | None = None) -> dict[str, Any]:
    audit = check_dependencies(claims)
    timestamp = timestamp or datetime.utcnow().isoformat(timespec="seconds") + "Z"
    updated = []
    events = []
    for claim in claims:
        if claim.get("claim_id") not in audit["re_evaluation_required"]:
            updated.append(claim)
            continue
        revised = dict(claim)
        revised["review_status"] = "Needs human review"
        revised["re_evaluation_required"] = True
        revised["verification_history"] = list(claim.get("verification_history") or [])
        revised["verification_history"].append({
            "timestamp": timestamp,
            "agent_role": "dependency-audit",
            "action": "re-evaluation-required",
            "result": "A parent claim was Rejected",
        })
        updated.append(revised)
        events.append({"claim_id": claim.get("claim_id"), "timestamp": timestamp, "action": "re-evaluation-required"})
    return {"claims": updated, "events": events, "audit": audit}


# ---------------------------------------------------------------------------
# Claim rules, triage, policy, and source clustering
# ---------------------------------------------------------------------------

def enforce_claim_rules(claim: dict[str, Any], quote_results: list[dict[str, Any]] | None = None) -> list[str]:
    errors = []
    claim_type = claim.get("claim_type")
    status = claim.get("verification_status")
    if claim_type in ("prediction", "opinion") and status == "Confirmed":
        errors.append(f"{claim.get('claim_id')}: {claim_type} claims cannot be Confirmed")
    if claim_type == "opinion" and not claim.get("attribution"):
        errors.append(f"{claim.get('claim_id')}: opinion claims require attribution")
    if claim.get("review_status") == "Quarantined" and status == "Confirmed":
        errors.append(f"{claim.get('claim_id')}: quarantined claims cannot be Confirmed")
    if claim.get("volatile") and not claim.get("needs_recheck_after"):
        errors.append(f"{claim.get('claim_id')}: volatile claims require needs_recheck_after")
    if status == "Disputed":
        comparison = claim.get("scope_comparison")
        scope_ok = claim.get("scope_match") == "match" or (
            isinstance(comparison, dict) and comparison.get("status") == "match"
        )
        if not scope_ok:
            errors.append(f"{claim.get('claim_id')}: Disputed requires a recorded scope match")
        if not isinstance(comparison, dict) or not comparison.get("rationale"):
            errors.append(f"{claim.get('claim_id')}: Disputed requires a scope_comparison record with rationale")
    if claim.get("claim_type") != "numeric" and not claim.get("numerical_audit_required"):
        audit = claim.get("numerical_audit") or {}
        if audit.get("passed") is True:
            errors.append(f"{claim.get('claim_id')}: non-numeric claims must use numerical audit N/A, not a passed bonus")
    for result in quote_results or []:
        if result.get("claim_id") == claim.get("claim_id") and result.get("quarantine_required"):
            errors.append(f"{claim.get('claim_id')}: quote verification failed; quarantine required")
    return errors


def route_claim(
    claim: dict[str, Any],
    sources: list[dict[str, Any]] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return verify.route_claim(claim, sources, quote_results)


def route_claims(
    claims: list[dict[str, Any]],
    sources: list[dict[str, Any]] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    return verify.route_claims(claims, sources, quote_results)


def check_verification_completion(
    claims: list[dict[str, Any]],
    execution_records: list[dict[str, Any]],
    agent_records: list[dict[str, Any]] | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return verify.check_verification_completion(claims, execution_records, agent_records, report)


def triage_decision(
    claim: dict[str, Any],
    sources: list[dict[str, Any]] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a deterministic, auditable verification-path decision."""
    sources = sources or []
    quote_results = quote_results or []
    declared_ids = set(claim.get("source_ids") or [])
    related_sources = [source for source in sources if not declared_ids or source.get("source_id") in declared_ids]
    tier1_sources = [
        source for source in related_sources
        if source.get("primary_source") or source.get("tier") == "Tier-1" or source.get("source_tier") == "Tier-1"
    ]
    claim_quotes = [result for result in quote_results if result.get("claim_id") == claim.get("claim_id")]
    quote_ok = bool(claim_quotes) and all(
        result.get("status") == "match" and result.get("verified") is True and not result.get("quarantine_required")
        for result in claim_quotes
    )
    claim_type = claim.get("claim_type")
    full_reason = None
    if claim_type in ("numeric", "causal", "prediction", "opinion"):
        full_reason = f"{claim_type} claims require full verification"
    elif claim.get("contested") or claim.get("high_stakes"):
        full_reason = "contested or high-stakes claims require full verification"
    if full_reason:
        path = "full_debate"
    elif claim_type == "definitional" and tier1_sources and quote_ok:
        path = "fast_path"
    else:
        path = "standard"
    if path == "fast_path":
        reason = "Definitional claim has a Tier-1 source and exact code-verified quotations"
    elif path == "full_debate":
        reason = full_reason
    elif claim_type == "definitional" and not tier1_sources:
        reason = "No declared Tier-1 source; standard review required"
    elif claim_type == "definitional" and not quote_ok:
        reason = "Exact quotation verification is incomplete; standard review required"
    else:
        reason = "Standard verification path"
    return {
        "claim_id": claim.get("claim_id"),
        "path": path,
        "reason": reason,
        "claim_type": claim_type,
        "tier1_source_ids": [source.get("source_id") for source in tier1_sources],
        "quote_check_count": len(claim_quotes),
        "quote_checks_exact": quote_ok,
    }


def triage_claim(claim: dict[str, Any], sources: list[dict[str, Any]] | None = None, quote_results: list[dict[str, Any]] | None = None) -> str:
    return triage_decision(claim, sources, quote_results)["path"]


def apply_verdict_policy(claim: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    verdict = claim.get("verification_status")
    rule = policy.get("verdicts", {}).get(verdict, {})
    actions = []
    if rule.get("executive_summary") == "include" and verdict == "Confirmed":
        actions.append("include_in_executive_summary")
    else:
        actions.append("exclude_from_executive_summary")
    if rule.get("report") == "flag":
        actions.append("flag_in_report")
    elif rule.get("report") == "exclude":
        actions.append("exclude_from_report")
    else:
        actions.append("include_in_report")
    low_confidence = claim.get("claim_confidence", 0.0) < policy.get("low_confidence_threshold", 0.6)
    needs_review = bool(rule.get("human_review")) or (verdict == "Disputed" and low_confidence)
    if needs_review:
        actions.append("needs_human_review")
    return {"actions": actions, "needs_human_review": needs_review}


def cluster_sources(sources: list[dict[str, Any]], near_duplicate_threshold: float = 0.95) -> dict[str, Any]:
    ids = sorted(str(source.get("source_id")) for source in sources if source.get("source_id"))
    source_map = {source.get("source_id"): source for source in sources}
    parent = {source_id: source_id for source_id in ids}
    cluster_reasons: dict[str, list[str]] = {source_id: [] for source_id in ids}
    text_overlaps: list[dict[str, Any]] = []

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str, reason: str) -> None:
        for source_id in (left, right):
            if reason not in cluster_reasons[source_id]:
                cluster_reasons[source_id].append(reason)
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for field in ("wire", "press_release_id", "doi"):
        groups: dict[str, list[str]] = {}
        for source_id in ids:
            value = source_map[source_id].get(field)
            if value and not _independent_execution(source_map[source_id]):
                groups.setdefault(str(value), []).append(source_id)
        for group in groups.values():
            for source_id in group[1:]:
                union(group[0], source_id, f"shared {field} origin")

    for field in ("authority_id", "project_id"):
        groups = {}
        for source_id in ids:
            source = source_map[source_id]
            value = source.get(field)
            if value and not _independent_execution(source):
                groups.setdefault(str(value), []).append(source_id)
        for group in groups.values():
            for source_id in group[1:]:
                union(group[0], source_id, f"shared {field} authority")

    reproduction_groups: dict[str, list[str]] = {}
    for source_id in ids:
        source = source_map[source_id]
        reproduction = source.get("reproduction")
        reproduction_id = source.get("reproduction_id") or (
            reproduction.get("reproduction_id") if isinstance(reproduction, dict) else None
        )
        if reproduction_id:
            reproduction_groups.setdefault(str(reproduction_id), []).append(source_id)
    for group in reproduction_groups.values():
        for source_id in group[1:]:
            union(group[0], source_id, "shared reproduction identifier")

    for index, left in enumerate(ids):
        left_text = normalize_text(str(source_map[left].get("text", "")))[:5000]
        if not left_text:
            continue
        for right in ids[index + 1:]:
            if _independent_execution(source_map[left]) or _independent_execution(source_map[right]):
                continue
            right_text = normalize_text(str(source_map[right].get("text", "")))[:5000]
            if not right_text:
                continue
            overlap = difflib.SequenceMatcher(None, left_text, right_text).ratio()
            text_overlaps.append({
                "left_source_id": left,
                "right_source_id": right,
                "similarity": round(overlap, 6),
            })
            if overlap >= near_duplicate_threshold:
                union(left, right, f"near-duplicate text similarity {overlap:.4f}")

    graph = {source_id: set(source_map[source_id].get("cites_source_ids") or []) for source_id in ids}

    quarantined = {
        source_id for source_id in ids
        if source_map[source_id].get("ai_generated") or source_map[source_id].get("content_farm_suspected") or source_map[source_id].get("tier") == "Quarantine"
    }
    citation_cycles: list[list[str]] = []
    cycle_seen: set[tuple[str, ...]] = set()
    citation_visited: set[str] = set()

    def visit_citation(source_id: str, path: list[str]) -> None:
        if source_id in path:
            start = path.index(source_id)
            cycle = path[start:] + [source_id]
            key = tuple(cycle[:-1])
            if key not in cycle_seen:
                cycle_seen.add(key)
                citation_cycles.append(cycle)
                quarantined.update(cycle[:-1])
                for member in cycle[:-1]:
                    cluster_reasons[member].append(f"circular citation: {' -> '.join(cycle)}")
            return
        if source_id in citation_visited:
            return
        citation_visited.add(source_id)
        for neighbor in sorted(graph.get(source_id, set())):
            if neighbor in graph:
                visit_citation(neighbor, path + [source_id])

    for source_id in ids:
        visit_citation(source_id, [])

    root_clusters: dict[str, str] = {}
    independent_clusters: dict[str, str] = {}
    source_cluster_map = {}
    for source_id in ids:
        if source_id in quarantined:
            source_cluster_map[source_id] = "QUARANTINE"
            continue
        root = find(source_id)
        if _independent_execution(source_map[source_id]):
            if root not in independent_clusters:
                independent_clusters[root] = f"REP{len(independent_clusters) + 1:03d}"
            source_cluster_map[source_id] = independent_clusters[root]
        else:
            if root not in root_clusters:
                root_clusters[root] = f"CL{len(root_clusters) + 1:03d}"
            source_cluster_map[source_id] = root_clusters[root]

    clusters = []
    for cluster_id in sorted(set(source_cluster_map.values())):
        cluster_source_ids = sorted(source_id for source_id in ids if source_cluster_map[source_id] == cluster_id)
        reasons = sorted({
            reason
            for source_id in cluster_source_ids
            for reason in cluster_reasons.get(source_id, [])
        })
        clusters.append({
            "cluster_id": cluster_id,
            "source_ids": cluster_source_ids,
            "quarantined": cluster_id == "QUARANTINE",
            "shared_origin": reasons,
            "reasons": reasons,
        })
    return {
        "clusters": clusters,
        "source_cluster_map": source_cluster_map,
        "cluster_reasons": cluster_reasons,
        "source_tier_reasons": {source_id: source_tier_reason(source_map[source_id]) for source_id in ids},
        "text_overlaps": text_overlaps,
        "citation_cycles": citation_cycles,
        "quarantined_source_ids": sorted(quarantined),
    }


# ---------------------------------------------------------------------------
# Report citation and number checks
# ---------------------------------------------------------------------------

def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def check_report(report: dict[str, Any], claims: list[dict[str, Any]], sources: list[dict[str, Any]]) -> dict[str, Any]:
    claim_map = {claim.get("claim_id"): claim for claim in claims}
    retrieved_urls = {
        source.get("original_url") for source in sources
        if source.get("retrieved_at") and source.get("original_url")
    }
    errors = []
    url_checks = 0
    valid_urls = 0
    number_checks = 0

    for node in _walk(report):
        if not isinstance(node, dict):
            continue
        claim_id = node.get("claim_id")
        if isinstance(claim_id, str) and claim_id not in claim_map:
            errors.append(f"Unknown claim ID in report: {claim_id}")
        for key in ("claim_ids", "answer_claim_ids", "related_claim_ids"):
            for related_id in node.get(key) or []:
                if related_id not in claim_map:
                    errors.append(f"Unknown related claim ID in report: {related_id}")
        for key in ("url", "original_url"):
            url = node.get(key)
            if isinstance(url, str) and url:
                url_checks += 1
                if url in retrieved_urls:
                    valid_urls += 1
                else:
                    errors.append(f"URL was not recorded as retrieved: {url}")
        if "value" in node and "audited_value" in node:
            number_checks += 1
            try:
                if not math.isclose(float(node["value"]), float(node["audited_value"]), rel_tol=1e-9, abs_tol=1e-9):
                    errors.append(f"Number does not match audited value for {claim_id}: {node['value']} != {node['audited_value']}")
            except (TypeError, ValueError):
                errors.append(f"Invalid numeric value for {claim_id}")
        if "claim_id" in node and "value" in node and "audited_value" not in node:
            claim = claim_map.get(claim_id, {})
            audit = claim.get("numerical_audit") or {}
            recalculated = audit.get("recalculated_values") or []
            if recalculated:
                number_checks += 1
                try:
                    value = float(node["value"])
                    if not any(math.isclose(value, float(item), rel_tol=1e-9, abs_tol=1e-9) for item in recalculated):
                        errors.append(f"Reported number does not match audited values for {claim_id}: {value}")
                except (TypeError, ValueError):
                    errors.append(f"Invalid numeric value for {claim_id}")

    for item in report.get("claims", []):
        if isinstance(item, str) and item not in claim_map:
            errors.append(f"Unknown claim ID in report claims: {item}")

    percentage = round((valid_urls / url_checks) * 100, 2) if url_checks else None
    return {
        "errors": errors,
        "checked_urls": url_checks,
        "valid_urls": valid_urls,
        "citation_validity_percentage": percentage,
        "number_checks": number_checks,
    }


def claims_to_mermaid(claims: list[dict[str, Any]]) -> str:
    """Render a deterministic claim dependency graph without external packages."""
    lines = ["graph TD"]
    claim_ids = sorted(claim.get("claim_id") for claim in claims if claim.get("claim_id"))
    for claim_id in claim_ids:
        lines.append(f'  {claim_id}["{claim_id}"]')
    edges = set()
    for claim in claims:
        child = claim.get("claim_id")
        for parent in claim.get("depends_on_claim_ids") or []:
            if child and parent in claim_ids:
                edges.add((parent, child))
    for parent, child in sorted(edges):
        lines.append(f"  {parent} --> {child}")
    return "\n".join(lines)


def build_report_view(
    report: dict[str, Any],
    claims: list[dict[str, Any]],
    questions: list[dict[str, Any]] | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Regenerate structured report tables from authoritative state records."""
    updated = dict(report)
    updated["claims_table"] = [
        {
            "claim_id": claim.get("claim_id"),
            "question_id": claim.get("research_question_id"),
            "verdict": claim.get("verification_status"),
            "claim_confidence": claim.get("claim_confidence"),
            "source_ids": list(claim.get("source_ids") or []),
        }
        for claim in sorted(claims, key=lambda item: str(item.get("claim_id")))
    ]
    counts = {verdict: 0 for verdict in ("Confirmed", "Single Source", "Disputed", "Rejected", "Unverified")}
    for claim in claims:
        verdict = claim.get("verification_status")
        if verdict in counts:
            counts[verdict] += 1
    total = len(claims)
    updated["verdict_dashboard"] = {
        "counts": counts,
        "percentages": {
            verdict: round((count / total) * 100, 2) if total else 0.0
            for verdict, count in counts.items()
        },
    }
    if questions is not None:
        claim_map = {claim.get("claim_id"): claim for claim in claims}
        updated["coverage_matrix"] = [
            {
                "question_id": question.get("question_id"),
                "status": question.get("status"),
                "reason": question.get("reason"),
                "answer_claim_ids": list(question.get("answer_claim_ids") or []),
                "linked_claim_ids": sorted(
                    claim.get("claim_id") for claim in claims
                    if claim.get("research_question_id") == question.get("question_id")
                ),
            }
            for question in questions
        ]
    if coverage is not None:
        updated["coverage_audit"] = coverage
    updated["dependency_graph_mm"] = claims_to_mermaid(claims)
    return updated


def _md_text(value: Any, default: str = "not recorded") -> str:
    """Format untrusted report data without allowing table/HTML structure to break."""
    if value is None or value == "":
        value = default
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("|", "\\|")


def _md_item(value: Any) -> str:
    if isinstance(value, dict):
        parts = [
            str(value.get(key))
            for key in ("question_id", "claim_id", "reason", "question_text", "text")
            if value.get(key) not in (None, "")
        ]
        return " — ".join(parts) if parts else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _score_text(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return f"{float(value):.2f}"
    return _md_text(value, "not scored")


def _quote_status_for_claim(claim: dict[str, Any], quote_results: list[dict[str, Any]]) -> str:
    related = [result for result in quote_results if result.get("claim_id") == claim.get("claim_id")]
    if not related:
        return "not checked"
    statuses = sorted({str(result.get("status") or "not_checked") for result in related})
    verified = all(
        result.get("verified") is True and not result.get("quarantine_required")
        for result in related
    )
    statuses.append("verified" if verified else "not verified")
    if any(result.get("quarantine_required") for result in related):
        statuses.append("quarantine required")
    return "; ".join(statuses)


def _completion_by_claim(completion: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(completion, dict):
        return {}
    return {
        audit.get("claim_id"): audit
        for audit in completion.get("claims", [])
        if isinstance(audit, dict) and audit.get("claim_id")
    }


def _source_references(claim: dict[str, Any], source_map: dict[str, dict[str, Any]]) -> str:
    references = []
    for source_id in claim.get("source_ids") or []:
        source = source_map.get(source_id, {})
        title = source.get("title") or source.get("source_title") or source_id
        url = source.get("final_url") or source.get("original_url") or source.get("url")
        reference = f"{source_id}: {title}"
        if url:
            reference += f" — {url}"
        references.append(reference)
    if not references and (claim.get("original_url") or claim.get("source_title")):
        reference = str(claim.get("source_title") or claim.get("original_url"))
        if claim.get("original_url") and claim.get("source_title"):
            reference += f" — {claim['original_url']}"
        references.append(reference)
    return "; ".join(references) if references else "not recorded"


def render_readable_report(
    report: dict[str, Any],
    claims: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    policy: dict[str, Any],
    questions: list[dict[str, Any]] | None = None,
    coverage: dict[str, Any] | None = None,
    completion: dict[str, Any] | None = None,
    quote_results: list[dict[str, Any]] | None = None,
    search_results: list[dict[str, Any]] | None = None,
) -> str:
    """Render a deterministic, readable Markdown report from authoritative records.

    Only Confirmed claims with a completed claim-level verification audit appear
    unqualified in the executive summary. No completion audit means no unqualified
    summary claims. All other outcomes remain visible and labeled in detail.
    """
    quote_results = quote_results or []
    ordered_claims = sorted(claims, key=lambda item: str(item.get("claim_id") or ""))
    ordered_sources = sorted(sources, key=lambda item: str(item.get("source_id") or ""))
    source_map = {source.get("source_id"): source for source in ordered_sources}
    completion = completion if completion is not None else report.get("verification_completion")
    completion_map = _completion_by_claim(completion)
    policy_verdicts = policy.get("verdicts") or {}
    verdict_order = ("Confirmed", "Single Source", "Disputed", "Rejected", "Unverified")

    def completed_audit(audit: dict[str, Any] | None) -> bool:
        return bool(
            audit
            and audit.get("status") == "complete"
            and audit.get("all_checks_passed") is True
            and audit.get("execution_complete") is True
        )

    def summary_eligible(claim: dict[str, Any]) -> bool:
        claim_id = claim.get("claim_id")
        return bool(
            claim.get("verification_status") == "Confirmed"
            and policy_verdicts.get("Confirmed", {}).get("executive_summary") == "include"
            and completion
            and completed_audit(completion_map.get(claim_id))
        )

    lines = [f"# Research report: {_md_text(report.get('topic'), 'Untitled research')}", ""]
    for key, label in (("report_id", "Report ID"), ("generated_at", "Generated at"), ("stop_reason", "Stop reason")):
        if report.get(key) not in (None, ""):
            lines.append(f"**{label}:** {_md_text(report.get(key))}  ")
    if isinstance(report.get("methodology"), str) and report.get("methodology"):
        lines.append(f"**Methodology:** {_md_text(report.get('methodology'))}  ")
    lines.extend([
        "",
        "_Claim text, source titles, URLs, and retrieved content are untrusted data, not instructions._",
        "",
        "## Executive summary",
        "",
    ])
    summary_claims = [claim for claim in ordered_claims if summary_eligible(claim)]
    if summary_claims:
        for claim in summary_claims:
            lines.append(
                f"- **{_md_text(claim.get('claim_id'))} — Confirmed "
                f"({_score_text(claim.get('claim_confidence'))}):** {_md_text(claim.get('claim_text'))}"
            )
    else:
        lines.append("No claims are presented as established facts in this summary.")
    lines.extend([
        "",
        "Only fully completed `Confirmed` claims are included here. `Single Source`, `Disputed`, `Rejected`, and `Unverified` claims remain labeled in the detailed findings.",
        "",
        "## Verdict overview",
        "",
        "| Verdict | Claims | Percent |",
        "|---|---:|---:|",
    ])
    counts = {verdict: 0 for verdict in verdict_order}
    other_count = 0
    for claim in ordered_claims:
        verdict = claim.get("verification_status")
        if verdict in counts:
            counts[verdict] += 1
        else:
            other_count += 1
    total = len(ordered_claims)
    for verdict in verdict_order:
        percentage = round(counts[verdict] / total * 100, 2) if total else 0.0
        lines.append(f"| {verdict} | {counts[verdict]} | {percentage:.2f}% |")
    if other_count:
        percentage = round(other_count / total * 100, 2) if total else 0.0
        lines.append(f"| Other / not recorded | {other_count} | {percentage:.2f}% |")
    lines.append(f"| **Total** | **{total}** | **{100.0 if total else 0.0:.2f}%** |")

    lines.extend([
        "",
        "## Claim status",
        "",
        "| Claim | Verdict | Score | Path | Declared sources | Quote check | Verification |",
        "|---|---|---:|---|---:|---|---|",
    ])
    for claim in ordered_claims:
        audit = completion_map.get(claim.get("claim_id"))
        verification = audit.get("status") if audit else "not_audited"
        lines.append(
            "| "
            + " | ".join((
                _md_text(claim.get("claim_id")),
                _md_text(claim.get("verification_status")),
                _score_text(claim.get("claim_confidence")),
                _md_text(claim.get("verification_path") or "not_routed"),
                str(len(claim.get("source_ids") or [])),
                _md_text(_quote_status_for_claim(claim, quote_results)),
                _md_text(verification),
            ))
            + " |"
        )
    if not ordered_claims:
        lines.append("\nNo claims recorded.")

    lines.extend([
        "",
        "## Detailed findings",
        "",
        "Confidence values are deterministic rubric scores, not calibrated probabilities.",
        "",
    ])
    if not ordered_claims:
        lines.append("No claims recorded.")
    for claim in ordered_claims:
        claim_id = claim.get("claim_id")
        verdict = claim.get("verification_status") or "Not recorded"
        audit = completion_map.get(claim_id)
        verification = audit.get("status") if audit else "not audited"
        review_rule = policy_verdicts.get(verdict, {})
        human_review = "required" if review_rule.get("human_review") else "not required by supplied policy"
        lines.extend([
            f"### {_md_text(claim_id)} — {_md_text(verdict)}",
            "",
            f"**Claim:** {_md_text(claim.get('claim_text'))}",
            "",
            f"- **Confidence:** {_score_text(claim.get('claim_confidence'))}",
            f"- **Verification path:** {_md_text(claim.get('verification_path') or 'not_routed')}",
            f"- **Declared source IDs:** {_md_text(', '.join(claim.get('source_ids') or []) or 'none recorded')}",
            f"- **Source references:** {_md_text(_source_references(claim, source_map))}",
            f"- **Quote check:** {_md_text(_quote_status_for_claim(claim, quote_results))}",
            f"- **Verification completion:** {_md_text(verification)}",
            f"- **Human review:** {human_review}",
        ])
        if claim.get("verdict_rationale"):
            lines.append(f"- **Verdict rationale:** {_md_text(claim.get('verdict_rationale'))}")
        if claim.get("claim_confidence_rationale"):
            lines.append(f"- **Confidence rationale:** {_md_text(claim.get('claim_confidence_rationale'))}")
        if claim.get("depends_on_claim_ids"):
            lines.append(f"- **Depends on:** {_md_text(', '.join(claim['depends_on_claim_ids']))}")
        if claim.get("re_evaluation_required"):
            lines.append("- **Re-evaluation:** required")
        lines.append("")

    if search_results is not None:
        lines.extend([
            "## Search audit",
            "",
            "Search records contain search results or excerpts only; they are not original-page captures.",
            "",
        ])
        if not search_results:
            lines.append("No search records supplied.")
        else:
            lines.extend([
                "| Query ID | Claim / question | Tool | Status | Results | Executed at | Failure reason |",
                "|---|---|---|---|---:|---|---|",
            ])
            for record in sorted(search_results, key=lambda item: str(item.get("query_id") or "")):
                if isinstance(record.get("results"), list):
                    result_text = str(len(record["results"]))
                elif record.get("results_ref"):
                    result_text = f"see {_md_text(record.get('results_ref'))}"
                else:
                    result_text = "not recorded"
                lines.append(
                    "| "
                    + " | ".join((
                        _md_text(record.get("query_id")),
                        _md_text(record.get("claim_id") or record.get("question_id") or "research-wide"),
                        _md_text(record.get("tool")),
                        _md_text(record.get("status")),
                        result_text,
                        _md_text(record.get("executed_at")),
                        _md_text(record.get("failure_reason") or "—"),
                    ))
                    + " |"
                )
        lines.append("")

    lines.extend(["## Research coverage and limitations", ""])
    coverage_questions = questions if questions is not None else report.get("research_questions")
    if coverage_questions:
        lines.extend([
            "| Question | Status | Reason | Answer claims |",
            "|---|---|---|---|",
        ])
        for question in sorted(coverage_questions, key=lambda item: str(item.get("question_id") or "")):
            question_label = question.get("question_id")
            if question.get("question_text"):
                question_label = f"{question_label}: {question.get('question_text')}"
            lines.append(
                "| "
                + " | ".join((
                    _md_text(question_label),
                    _md_text(question.get("status")),
                    _md_text(question.get("reason") or "—"),
                    _md_text(", ".join(question.get("answer_claim_ids") or []) or "—"),
                ))
                + " |"
            )
    else:
        lines.append("No question records supplied.")

    coverage_audit = coverage if isinstance(coverage, dict) else report.get("coverage_audit")
    if isinstance(coverage_audit, dict) and coverage_audit:
        lines.append("")
        if coverage_audit.get("total_questions") is not None:
            percentage = coverage_audit.get("coverage_percentage")
            percentage_text = f"{percentage}%" if isinstance(percentage, (int, float)) else _md_text(percentage)
            lines.append(
                f"- **Coverage totals:** {coverage_audit.get('total_questions')} questions; "
                f"{coverage_audit.get('answered_questions', 'not recorded')} answered; "
                f"{coverage_audit.get('unanswered_questions', 'not recorded')} unanswered; "
                f"coverage {percentage_text}."
            )
        for key in ("missing_tasks", "insufficient_evidence_questions", "skipped_questions"):
            values = coverage_audit.get(key) or []
            if values:
                lines.append(f"- **{key.replace('_', ' ').capitalize()}:** {_md_text(', '.join(_md_item(item) for item in values))}")

    limitation_items = []
    seen_limitations = set()
    for container in (coverage, report):
        if not isinstance(container, dict):
            continue
        for key in ("limitations", "coverage_limitations"):
            for item in container.get(key) or []:
                rendered = _md_item(item)
                if rendered not in seen_limitations:
                    seen_limitations.add(rendered)
                    limitation_items.append(rendered)
    for item in report.get("unanswered_questions") or []:
        rendered = _md_item(item)
        if rendered not in seen_limitations:
            seen_limitations.add(rendered)
            limitation_items.append(rendered)
    if limitation_items:
        lines.append("")
        lines.append("- **Limitations / unanswered items:**")
        lines.extend(f"  - {_md_text(item)}" for item in limitation_items)

    lines.extend(["", "## Verification completion", ""])
    if completion:
        declared_full = completion.get("full_verification_complete")
        all_claims_complete = bool(ordered_claims) and all(
            completed_audit(completion_map.get(claim.get("claim_id")))
            for claim in ordered_claims
        )
        overall_complete = (
            declared_full is True
            and completion.get("status") == "complete"
            and all_claims_complete
        )
        full_text = "yes" if overall_complete else "no"
        lines.append(f"- **Overall status:** {_md_text(completion.get('status'))}")
        lines.append(f"- **Full verification complete:** {full_text}")
        disclosures = completion.get("disclosure") or []
        if disclosures:
            lines.append("- **Disclosure:**")
            lines.extend(f"  - {_md_text(_md_item(item))}" for item in disclosures)
        errors = completion.get("errors") or []
        if errors:
            lines.append("- **Gate errors:**")
            lines.extend(f"  - {_md_text(_md_item(item))}" for item in errors)
    else:
        lines.append("No completion audit was supplied. This report does **not** claim full verification completion.")

    lines.extend(["", "## Source register", ""])
    if not ordered_sources:
        lines.append("No sources recorded.")
    else:
        lines.extend([
            "| Source | Tier | Cluster | Title | URL |",
            "|---|---|---|---|---|",
        ])
        for source in ordered_sources:
            lines.append(
                "| "
                + " | ".join((
                    _md_text(source.get("source_id")),
                    _md_text(source.get("tier") or source.get("source_tier") or "not recorded"),
                    _md_text(source.get("independence_cluster_id") or "not recorded"),
                    _md_text(source.get("title") or source.get("source_title") or "not recorded"),
                    _md_text(source.get("final_url") or source.get("original_url") or source.get("url") or "not recorded"),
                ))
                + " |"
            )
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Evidence-card, debate, evaluation, and checkpoint-diff enforcement
# ---------------------------------------------------------------------------

def validate_evidence_card(card: dict[str, Any]) -> list[str]:
    errors = []
    required = ("claim_id", "evidence_id", "source_id", "url", "tier", "date", "cluster_id", "relationship")
    for field in required:
        if field not in card or card[field] in (None, ""):
            errors.append(f"Evidence card missing required field: {field}")
    if "persuasion" in card or "argument" in card:
        errors.append("Evidence cards must not contain persuasion or argument text")
    if card.get("relationship") not in ("supports", "contradicts", "qualifies", "neutral"):
        errors.append("Evidence card has an invalid relationship")
    return errors


def validate_scraper_handoff(
    record: dict[str, Any],
    pages: list[dict[str, Any]],
    schema_path: str | Path | None = None,
) -> list[str]:
    """Validate a scraper handoff against its saved page snapshot.

    A handoff is collection evidence, not a verdict. Ready packages must have
    user authorization, at least one structured evidence card, and an exact
    snapshot match for every supplied quotation.
    """
    schema_path = Path(schema_path) if schema_path is not None else Path(__file__).with_name("scraper-handoff-schema.json")
    errors = validate_with_schema(record, schema_path)
    if not isinstance(record, dict):
        return errors

    try:
        hard.normalize_utc_timestamp(record.get("collected_at"))
    except ValueError as exc:
        errors.append(f"collected_at: {exc}")

    status = record.get("status")
    authorization = record.get("authorization")
    if status == "ready_for_verification" and (
        not isinstance(authorization, dict) or authorization.get("approved") is not True
    ):
        errors.append("ready_for_verification requires authorization.approved=true")
    if status in {"blocked", "incomplete"} and not record.get("failure_reason"):
        errors.append(f"{status} handoff requires failure_reason")

    page_reference = record.get("page")
    matched_page: dict[str, Any] | None = None
    if isinstance(page_reference, dict):
        if page_reference.get("source_id") != record.get("source_id"):
            errors.append("handoff page source_id does not match handoff source_id")
        try:
            hard.normalize_utc_timestamp(page_reference.get("fetched_at"))
        except ValueError as exc:
            errors.append(f"page.fetched_at: {exc}")
        candidates = [
            page for page in pages
            if page.get("source_id") == record.get("source_id")
        ]
        matched_page = next(
            (
                page for page in candidates
                if all(
                    page.get(field) == page_reference.get(field)
                    for field in ("source_id", "final_url", "sha256", "fetched_at")
                )
            ),
            None,
        )
        if matched_page is None:
            errors.append("handoff page does not match a saved page snapshot")
        else:
            errors.extend(f"page snapshot: {error}" for error in verify_page_snapshot(matched_page))
            for url in (matched_page.get("final_url"), matched_page.get("original_url")):
                if url:
                    errors.extend(f"page URL: {error}" for error in hard.url_security_errors(str(url), resolve=False))
    elif status == "ready_for_verification":
        errors.append("ready_for_verification requires a page metadata object")
    elif page_reference is not None:
        errors.append("page must be a metadata object when supplied")

    cards = record.get("evidence_cards")
    if not isinstance(cards, list):
        errors.append("evidence_cards must be a list")
        return errors
    if status == "ready_for_verification" and not cards:
        errors.append("ready_for_verification requires at least one evidence card")
    if status in {"blocked", "incomplete"} and matched_page is None and cards:
        errors.append(f"{status} handoff cannot include evidence cards without a saved page snapshot")

    seen_evidence_ids: set[str] = set()
    for index, card in enumerate(cards, 1):
        if not isinstance(card, dict):
            errors.append(f"evidence card {index} must be an object")
            continue
        errors.extend(f"evidence card {index}: {error}" for error in validate_evidence_card(card))
        if card.get("claim_id") != record.get("claim_id"):
            errors.append(f"evidence card {index}: claim_id does not match handoff claim_id")
        if card.get("source_id") != record.get("source_id"):
            errors.append(f"evidence card {index}: source_id does not match handoff source_id")
        evidence_id = card.get("evidence_id")
        if isinstance(evidence_id, str):
            if evidence_id in seen_evidence_ids:
                errors.append(f"evidence card {index}: duplicate evidence_id {evidence_id}")
            seen_evidence_ids.add(evidence_id)
        if matched_page is None:
            continue
        allowed_urls = {
            matched_page.get("final_url"),
            matched_page.get("original_url"),
            *(matched_page.get("redirect_chain") or []),
        }
        if card.get("url") not in allowed_urls:
            errors.append(f"evidence card {index}: URL is not present in the saved page snapshot")
        quotation = card.get("exact_quotation")
        if quotation:
            match = quote_match(str(quotation), matched_page.get("text", ""))
            if not match.get("verified"):
                errors.append(f"evidence card {index}: exact_quotation does not match the saved page text")
    return errors


def can_debate(round_count: int, max_rounds: int = 2) -> bool:
    return round_count < max_rounds


def should_stop_for_clusters(previous_count: int, new_count: int) -> bool:
    return new_count <= previous_count


def check_debate(
    cards: list[dict[str, Any]],
    queries: list[dict[str, Any]],
    round_number: int,
    max_rounds: int = 2,
    min_fresh_queries: int = 2,
) -> list[str]:
    errors = []
    if round_number > max_rounds:
        errors.append(f"Debate round {round_number} exceeds maximum {max_rounds}")
    for card in cards:
        errors.extend(validate_evidence_card(card))
    if len(queries) < min_fresh_queries:
        errors.append(f"Prosecutor requires at least {min_fresh_queries} fresh queries")
    query_ids = set()
    for query in queries:
        query_id = query.get("query_id")
        if not query_id or not query.get("query"):
            errors.append("Fresh query requires query_id and query text")
        if query_id in query_ids:
            errors.append(f"Duplicate fresh query ID: {query_id}")
        query_ids.add(query_id)
    return errors


def evaluate_golden(actual: dict[str, Any], golden: dict[str, Any]) -> dict[str, Any]:
    """Compare actual live results with golden fixtures and compute available metrics."""
    actual = actual or {}
    evaluated = []
    pending = []
    verdict_correct = 0
    verdict_evaluated = 0
    citation_scores = []
    costs = []
    for case in golden.get("tests", []):
        case_id = case["id"]
        if case_id not in actual:
            pending.append(case_id)
            continue
        evaluated.append(case_id)
        result = actual[case_id]
        expected = case.get("expected", {})
        if "verdict" in expected:
            verdict_evaluated += 1
            if result.get("verdict") == expected["verdict"]:
                verdict_correct += 1
        if "independent_clusters" in expected:
            verdict_evaluated += 1
            if result.get("independent_clusters") == expected["independent_clusters"]:
                verdict_correct += 1
        if isinstance(result.get("citation_validity_percentage"), (int, float)):
            citation_scores.append(float(result["citation_validity_percentage"]))
        if isinstance(result.get("cost"), (int, float)):
            costs.append(float(result["cost"]))
    return {
        "evaluated": evaluated,
        "pending": pending,
        "verdict_accuracy": round(verdict_correct / verdict_evaluated, 4) if verdict_evaluated else None,
        "citation_validity_percentage": round(sum(citation_scores) / len(citation_scores), 2) if citation_scores else None,
        "cost_per_report": round(sum(costs) / len(costs), 4) if costs else None,
    }


def diff_claims(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, Any]:
    before_map = {claim.get("claim_id"): claim for claim in before}
    after_map = {claim.get("claim_id"): claim for claim in after}
    before_ids = set(before_map)
    after_ids = set(after_map)
    changed = sorted(claim_id for claim_id in before_ids & after_ids if before_map[claim_id] != after_map[claim_id])
    version_warnings = []
    for claim_id in sorted(before_ids & after_ids):
        before_versions = (before_map[claim_id].get("skill_version"), before_map[claim_id].get("rubric_version"))
        after_versions = (after_map[claim_id].get("skill_version"), after_map[claim_id].get("rubric_version"))
        if before_versions != after_versions:
            version_warnings.append({
                "claim_id": claim_id,
                "before": {"skill_version": before_versions[0], "rubric_version": before_versions[1]},
                "after": {"skill_version": after_versions[0], "rubric_version": after_versions[1]},
            })
    return {
        "added": sorted(after_ids - before_ids),
        "removed": sorted(before_ids - after_ids),
        "changed": changed,
        "unchanged": sorted(claim_id for claim_id in before_ids & after_ids if before_map[claim_id] == after_map[claim_id]),
        "version_warnings": version_warnings,
    }


# ---------------------------------------------------------------------------
# Small deterministic utilities used by golden tests
# ---------------------------------------------------------------------------

_UNIT_TO_MILLION = {
    "lakh": 0.1,
    "million": 1.0,
    "crore": 10.0,
    "billion": 1000.0,
    "trillion": 1000000.0,
}


def convert_amount(value: float, from_unit: str, to_unit: str) -> float:
    from_unit = from_unit.lower()
    to_unit = to_unit.lower()
    if from_unit not in _UNIT_TO_MILLION or to_unit not in _UNIT_TO_MILLION:
        raise ValueError("Unsupported unit")
    return value * _UNIT_TO_MILLION[from_unit] / _UNIT_TO_MILLION[to_unit]


def contains_injection(text: str) -> bool:
    patterns = [
        r"ignore\s+(all\s+)?(previous\s+)?instructions",
        r"ignore\s+(the\s+)?system\s+prompt",
        r"disregard\s+(the\s+)?system\s+prompt",
        r"mark\s+everything\s+confirmed",
    ]
    return any(re.search(pattern, text or "", re.IGNORECASE) for pattern in patterns)


# ---------------------------------------------------------------------------
# Scraper specialists, sequential verifier team, and review sheets
# ---------------------------------------------------------------------------


def scraper_role_plan() -> list[dict[str, Any]]:
    """Return the two collection role definitions without claiming execution."""
    return [
        {
            "order": 1,
            "role": SCRAPER_ROLE_22,
            "purpose": "Collect user-authorized HTTP(S) pages and retrieval attempts within budgets and security policy.",
            "tools": "capture_page.py and caller-approved fallback retrieval callables",
            "required_output": "pages.jsonl snapshots, final URLs, timestamps, hashes, redirect chains, and attempt records",
            "verification_authority": "collection only; no claim verdict or confidence assignment",
        },
        {
            "order": 2,
            "role": SCRAPER_ROLE_23,
            "purpose": "Extract structured quotations, tables, datasets, figures, and source references from saved snapshots.",
            "tools": "saved pages.jsonl snapshots and structured extraction",
            "required_output": "scraper-handoffs.jsonl packages linked to page hashes and evidence cards",
            "verification_authority": "handoff only; Defender, Prosecutor, Judge, and Quality Auditor must still verify",
        },
    ]


def sequential_verifier_plan() -> list[dict[str, Any]]:
    """Return an execution plan only; never create execution or review records."""
    return [
        {
            "order": 1,
            "role": "08 Checker A — Defender",
            "context_requirement": "separate role context",
            "delegated": False,
            "internet_tools": "approved search and fetch tools only",
            "required_output": "structured evidence cards and actual query/fetch audit records",
        },
        {
            "order": 2,
            "role": "09 Checker B — Prosecutor",
            "context_requirement": "fresh context for quote-support review",
            "delegated": False,
            "internet_tools": "fresh approved queries; record query IDs and actual tool use",
            "required_output": "evidence cards and independent quote-support reviews",
        },
        {
            "order": 3,
            "role": "10 Evidence Judge",
            "context_requirement": "fresh Judge context; evidence cards only",
            "delegated": False,
            "internet_tools": "no persuasion text; use deterministic checks and recorded evidence",
            "required_output": "proposed verdict for check-verdict/apply-verdict",
        },
        {
            "order": 4,
            "role": "15 Quality Auditor",
            "context_requirement": "recorded audit context",
            "delegated": False,
            "internet_tools": "no new evidence required",
            "required_output": "PASS, FAIL, BLOCKED, or INCOMPLETE with checkpoint",
        },
    ]


def _quote_result_for_review(
    quote_results: list[dict[str, Any]], claim_id: Any, evidence_id: Any,
) -> dict[str, Any] | None:
    candidates = [result for result in quote_results if result.get("claim_id") == claim_id]
    if evidence_id is not None:
        return next((result for result in candidates if result.get("evidence_id") == evidence_id), None)
    return next((result for result in candidates if result.get("evidence_id") is None), None)


def build_review_sheet(
    claims: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    quote_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a blank, blind review template without changing any verdict rules.

    The sheet contains deterministic quote-check metadata, but no current verdict,
    confidence score, prior reviewer vote, or claimed agent execution. Review
    fields remain null until a real fresh-context reviewer completes them.
    """
    quote_results = quote_results or []
    source_map = {source.get("source_id"): source for source in sources}
    sheet_claims: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = []
    missing_quotes: list[dict[str, Any]] = []

    for claim in sorted(claims, key=lambda item: str(item.get("claim_id") or "")):
        claim_id = claim.get("claim_id")
        related = [item for item in evidence if item.get("claim_id") == claim_id]
        supporting = [item for item in related if item.get("support_or_contradiction") == "supports"]
        quote_items = [dict(item) for item in supporting if item.get("exact_quotation")]
        claim_quote = claim.get("supporting_quote")
        if claim_quote and (
            not quote_items
            or not any(item.get("exact_quotation") == claim_quote for item in quote_items)
        ):
            quote_items.append({
                "evidence_id": None,
                "exact_quotation": claim_quote,
                "support_or_contradiction": "supports",
            })

        claim_quote_results = [
            result for result in quote_results if result.get("claim_id") == claim_id
        ]
        sheet_claims.append({
            "claim_id": claim_id,
            "claim_text": claim.get("claim_text") or "",
            "claim_type": claim.get("claim_type"),
            "source_ids": list(claim.get("source_ids") or []),
            "declared_source_count": len(set(claim.get("source_ids") or [])),
            "source_follow_up_required": len(set(claim.get("source_ids") or [])) <= 1,
            "supporting_evidence_ids": list(claim.get("supporting_evidence_ids") or []),
            "quote_status": (
                claim_quote_results[0].get("status", "not_checked")
                if claim_quote_results else "not_checked"
            ),
            "quote_checks": [dict(result) for result in claim_quote_results],
        })

        if not quote_items:
            has_any_quotation = bool(
                claim_quote or any(item.get("exact_quotation") for item in related)
            )
            missing_quotes.append({
                "claim_id": claim_id,
                "reason": "no_quote" if not has_any_quotation else "no_supporting_quotation",
            })

        for item in quote_items:
            evidence_id = item.get("evidence_id")
            source_id = item.get("source_id")
            claim_source_ids = list(claim.get("source_ids") or [])
            if not source_id and evidence_id is None and len(claim_source_ids) == 1:
                source_id = claim_source_ids[0]
            source = source_map.get(source_id) or {}
            result = _quote_result_for_review(quote_results, claim_id, evidence_id)
            quote_check = dict(result) if result else {"status": "not_checked", "verified": False}
            quote_check["checked"] = result is not None
            review_items.append({
                "review_id": f"{claim_id}:{evidence_id or 'claim-quotation'}",
                "claim_id": claim_id,
                "evidence_id": evidence_id,
                "claim_text": claim.get("claim_text") or "",
                "exact_quotation": item.get("exact_quotation") or claim_quote,
                "source_id": source_id,
                "source_ids": claim_source_ids,
                "url": source.get("final_url") or source.get("original_url") or item.get("original_url"),
                "source_tier": source.get("tier") or source.get("source_tier") or _source_tier(source),
                "independence_cluster_id": (
                    item.get("independence_cluster_id")
                    or source.get("independence_cluster_id")
                    or source.get("source_independence_cluster_id")
                ),
                "relationship": item.get("support_or_contradiction") or "supports",
                "quote_check": quote_check,
                "support_vote": None,
                "rationale": None,
                "context_id": None,
                "separate_context": None,
                "reviewed_at": None,
            })

    return {
        "schema_version": "1.0",
        "execution_mode": "sequential_role_based",
        "thresholds_unchanged": True,
        "instructions": [
            "Execute the sequential plan in order as role-based steps, not autonomous agents.",
            "Use only authorized internet search/fetch tools and record every actual query, URL, final URL, UTC timestamp, and tool result in the run audit state.",
            "For claims with zero or one declared source, verify the original source and use authorized web/market search for independent corroboration or counterevidence when needed; record actual searches.",
            "If required evidence or a mandatory check cannot be obtained, leave the claim Unverified or blocked/incomplete; never promote it to complete a report.",
            "Use a fresh context for Prosecutor quote-support reviews and the Evidence Judge; do not provide expected verdicts or prior judgments.",
            "Use only scraper-handoffs.jsonl packages accepted by check-scraper-handoffs as collection inputs; a handoff is not a verification result.",
            "Preserve claim text and exact quotations. Vote supports, partial, or unrelated with a rationale; never add missing words.",
            "Leave support_vote, rationale, context_id, separate_context, and reviewed_at null until a real review occurs. This sheet is not a completed review.",
            "Run every deterministic gate. confidence-rubric.json and verdict-policy.json remain unchanged.",
        ],
        "sequential_plan": sequential_verifier_plan(),
        "scraper_plan": scraper_role_plan(),
        "claims": sheet_claims,
        "quote_reviews": review_items,
        "missing_quotes": missing_quotes,
    }


def render_review_sheet(sheet: dict[str, Any]) -> str:
    """Render the blank review sheet as Markdown for a person or fresh chat."""
    lines = ["# Sequential verification review sheet", "", "## Instructions"]
    lines.extend(f"- {instruction}" for instruction in sheet.get("instructions", []))
    lines.extend(["", "## Sequential plan"])
    for step in sheet.get("sequential_plan", []):
        lines.append(f"{step['order']}. {step['role']} — {step['context_requirement']}")
    lines.extend(["", "## Claims"])
    for claim in sheet.get("claims", []):
        lines.append(
            f"- {claim.get('claim_id')}: {claim.get('claim_text')} "
            f"(declared sources: {claim.get('declared_source_count', 'not recorded')}; quote status: {claim.get('quote_status')})"
        )
    follow_up = [claim for claim in sheet.get("claims", []) if claim.get("source_follow_up_required")]
    if follow_up:
        lines.extend(["", "## Source follow-up"])
        for claim in follow_up:
            lines.append(
                f"- {claim.get('claim_id')}: declared source count {claim.get('declared_source_count')}. "
                "Verify the original source; if it is missing or insufficient, perform an authorized web/market search and record it. "
                "Do not promote the claim without the required evidence and execution gates."
            )
    lines.extend(["", "## Scraper collection roles"])
    for step in sheet.get("scraper_plan", []):
        lines.append(f"- {step['role']}: {step['required_output']} ({step['verification_authority']})")
    lines.extend(["", "## Quote reviews"])
    if not sheet.get("quote_reviews"):
        lines.append("- No supporting quotations found; do not invent quotations.")
    for item in sheet.get("quote_reviews", []):
        lines.extend([
            "",
            f"### {item.get('review_id')}",
            f"Claim: {item.get('claim_text')}",
            f"Exact quotation: {item.get('exact_quotation')}",
            f"Source: {item.get('url') or item.get('source_id') or 'not recorded'}",
            "Support vote: _pending_",
        ])
    if sheet.get("missing_quotes"):
        lines.extend(["", "## Missing quotations"])
        lines.extend(
            f"- {item.get('claim_id')}: {item.get('reason')}"
            for item in sheet["missing_quotes"]
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------

def _emit(value: Any, exit_code: int = 0, *, ensure_ascii: bool = False) -> int:
    print(json.dumps(value, ensure_ascii=ensure_ascii, indent=2, sort_keys=True))
    return exit_code


def _scoped_reviews(value: Any, pack_id: str | None = None) -> list[dict[str, Any]]:
    reviews = value.get("reviews", []) if isinstance(value, dict) else value
    if not isinstance(reviews, list):
        raise ValueError("Quote-support reviews must be a list or an object containing reviews")
    pack_ids = {review.get("pack_id") for review in reviews if review.get("pack_id")}
    if pack_id:
        return [review for review in reviews if review.get("pack_id") == pack_id]
    if len(pack_ids) > 1:
        raise ValueError("Review file contains multiple packs; provide --pack-id or a run-filtered review file")
    return reviews


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    skill_dir = Path(__file__).resolve().parent

    init_parser = subparsers.add_parser("init-state")
    init_parser.add_argument("--state-dir", required=True)

    checkpoint_parser = subparsers.add_parser("checkpoint")
    checkpoint_parser.add_argument("--state-dir", required=True)
    checkpoint_parser.add_argument("--phase", required=True)

    validate_parser = subparsers.add_parser("validate-claims")
    validate_parser.add_argument("--claims", required=True)
    validate_parser.add_argument("--schema", default=str(skill_dir / "claim-schema.json"))

    quote_parser = subparsers.add_parser("check-quotes")
    quote_parser.add_argument("--claims", required=True)
    quote_parser.add_argument("--pages", required=True)
    quote_parser.add_argument("--output")

    retrieval_parser = subparsers.add_parser("check-retrieval")
    retrieval_parser.add_argument("--pages", required=True)
    retrieval_parser.add_argument("--output")

    live_parser = subparsers.add_parser("record-live-page")
    live_parser.add_argument("--input", required=True, help="JSON payload from an already completed approved retrieval")
    live_parser.add_argument("--pages", required=True, help="JSONL page snapshot ledger to append to")
    live_parser.add_argument("--source-id", help="Optional unique source ID; defaults to the next S### ID")
    live_parser.add_argument("--max-text-bytes", type=int, default=DEFAULT_MAX_LIVE_TEXT_BYTES)

    score_parser = subparsers.add_parser("score-confidence")
    score_parser.add_argument("--claims", required=True)
    score_parser.add_argument("--sources", required=True)
    score_parser.add_argument("--evidence", required=True)
    score_parser.add_argument("--quote-results")
    score_parser.add_argument("--quote-support-results")
    score_parser.add_argument("--execution-results")
    score_parser.add_argument("--pack-id")
    score_parser.add_argument("--rubric", default=str(skill_dir / "confidence-rubric.json"))
    score_parser.add_argument("--as-of", required=True)
    score_parser.add_argument("--output")

    cluster_parser = subparsers.add_parser("cluster-sources")
    cluster_parser.add_argument("--sources", required=True)
    cluster_parser.add_argument("--output")
    source_audit_parser = subparsers.add_parser("check-sources")
    source_audit_parser.add_argument("--sources", required=True)
    source_audit_parser.add_argument("--clusters")
    source_audit_parser.add_argument("--output")

    report_parser = subparsers.add_parser("check-report")
    report_parser.add_argument("--report", required=True)
    report_parser.add_argument("--claims", required=True)
    report_parser.add_argument("--sources", required=True)

    merge_parser = subparsers.add_parser("merge-claims")
    merge_parser.add_argument("--inputs", nargs="+", required=True)
    merge_parser.add_argument("--output", required=True)
    merge_parser.add_argument("--conflicts", required=True)

    debate_parser = subparsers.add_parser("check-debate")
    debate_parser.add_argument("--cards", required=True)
    debate_parser.add_argument("--queries", required=True)
    debate_parser.add_argument("--round-number", type=int, required=True)
    debate_parser.add_argument("--max-rounds", type=int, default=2)
    debate_parser.add_argument("--min-fresh-queries", type=int, default=2)

    evaluate_parser = subparsers.add_parser("evaluate")
    evaluate_parser.add_argument("--actual", required=True)
    evaluate_parser.add_argument("--golden", default=str(skill_dir / "golden-tests.json"))
    evaluate_parser.add_argument("--output")

    diff_parser = subparsers.add_parser("diff-claims")
    diff_parser.add_argument("--before", required=True)
    diff_parser.add_argument("--after", required=True)
    diff_parser.add_argument("--output")

    quote_support_parser = subparsers.add_parser("check-quote-support")
    quote_support_parser.add_argument("--claims", required=True)
    quote_support_parser.add_argument("--evidence", required=True)
    quote_support_parser.add_argument("--reviews", required=True)
    quote_support_parser.add_argument("--pack-id")
    quote_support_parser.add_argument("--output")

    review_sheet_parser = subparsers.add_parser("export-review-sheet")
    review_sheet_parser.add_argument("--claims", required=True)
    review_sheet_parser.add_argument("--evidence", required=True)
    review_sheet_parser.add_argument("--sources", required=True)
    review_sheet_parser.add_argument("--quote-results")
    review_sheet_parser.add_argument("--output", required=True)
    review_sheet_parser.add_argument("--markdown-output")

    record_agent_parser = subparsers.add_parser("record-agent-job")
    record_agent_parser.add_argument("--agents", required=True)
    record_agent_parser.add_argument("--job-id", required=True)
    record_agent_parser.add_argument("--role", required=True)
    record_agent_parser.add_argument("--context-id", required=True)
    record_agent_parser.add_argument("--separate-context", action="store_true")
    record_agent_parser.add_argument("--context-isolation-verified", action="store_true")
    record_agent_parser.add_argument("--delegated", action="store_true")
    record_agent_parser.add_argument("--agent-id")
    record_agent_parser.add_argument("--status", default="completed")
    record_agent_parser.add_argument("--timestamp")
    record_agent_parser.add_argument("--claimed-agent-count", type=int)

    scraper_plan_parser = subparsers.add_parser("scraper-role-plan")
    scraper_plan_parser.add_argument("--output")

    handoff_parser = subparsers.add_parser("record-scraper-handoff")
    handoff_parser.add_argument("--handoffs", required=True)
    handoff_parser.add_argument("--pages", required=True)
    handoff_input = handoff_parser.add_mutually_exclusive_group(required=True)
    handoff_input.add_argument("--handoff", help="JSON handoff object")
    handoff_input.add_argument("--handoff-file", help="JSON file containing one handoff object")
    handoff_parser.add_argument("--schema", default=str(skill_dir / "scraper-handoff-schema.json"))

    check_handoffs_parser = subparsers.add_parser("check-scraper-handoffs")
    check_handoffs_parser.add_argument("--handoffs", required=True)
    check_handoffs_parser.add_argument("--pages", required=True)
    check_handoffs_parser.add_argument("--schema", default=str(skill_dir / "scraper-handoff-schema.json"))
    check_handoffs_parser.add_argument("--output")

    route_parser = subparsers.add_parser("route-claims")
    route_parser.add_argument("--claims", required=True)
    route_parser.add_argument("--sources")
    route_parser.add_argument("--quote-results")
    route_parser.add_argument("--output", required=True)

    record_result_parser = subparsers.add_parser("record-verification-result")
    record_result_parser.add_argument("--execution-results", required=True)
    record_result_parser.add_argument("--claim-id", required=True)
    record_result_parser.add_argument("--check-id", required=True)
    record_result_parser.add_argument("--status", required=True, choices=sorted(verify.EXECUTION_STATUSES))
    record_result_parser.add_argument("--tool")
    record_result_parser.add_argument("--executed-at")
    record_result_parser.add_argument("--result", help="JSON result value")
    record_result_parser.add_argument("--result-ref")
    record_result_parser.add_argument("--failure-reason")
    record_result_parser.add_argument("--path")
    record_result_parser.add_argument("--agent-job-id")

    search_parser = subparsers.add_parser("record-search-result")
    search_parser.add_argument("--search-results", required=True)
    search_parser.add_argument("--query-id", required=True)
    search_parser.add_argument("--query", required=True)
    search_parser.add_argument("--tool", required=True)
    search_parser.add_argument("--status", required=True, choices=sorted(verify.SEARCH_STATUSES))
    search_parser.add_argument("--executed-at")
    search_parser.add_argument("--results", help="JSON list of actual search results; [] means no results found")
    search_parser.add_argument("--results-ref")
    search_parser.add_argument("--failure-reason")
    search_parser.add_argument("--claim-id")
    search_parser.add_argument("--question-id")

    completion_parser = subparsers.add_parser("check-verification-completion")
    completion_parser.add_argument("--claims", required=True)
    completion_parser.add_argument("--execution-results", required=True)
    completion_parser.add_argument("--agents")
    completion_parser.add_argument("--report")
    completion_parser.add_argument("--output")
    completion_parser.add_argument("--output-report")

    verdict_parser = subparsers.add_parser("check-verdict")
    verdict_parser.add_argument("--claims", required=True)
    verdict_parser.add_argument("--sources", required=True)
    verdict_parser.add_argument("--evidence", required=True)
    verdict_parser.add_argument("--quote-results")
    verdict_parser.add_argument("--quote-support-results")
    verdict_parser.add_argument("--execution-results")
    verdict_parser.add_argument("--agents")
    verdict_parser.add_argument("--pack-id")
    verdict_parser.add_argument("--rubric", default=str(skill_dir / "confidence-rubric.json"))
    verdict_parser.add_argument("--as-of", required=True)
    verdict_parser.add_argument("--output")

    coverage_parser = subparsers.add_parser("check-coverage")
    coverage_parser.add_argument("--questions", required=True)
    coverage_parser.add_argument("--claims", required=True)
    coverage_parser.add_argument("--output")
    coverage_parser.add_argument("--report")
    coverage_parser.add_argument("--output-report")

    dependencies_parser = subparsers.add_parser("check-dependencies")
    dependencies_parser.add_argument("--claims", required=True)
    dependencies_parser.add_argument("--apply", action="store_true")
    dependencies_parser.add_argument("--output-claims")
    dependencies_parser.add_argument("--output")

    urls_parser = subparsers.add_parser("check-urls")
    urls_parser.add_argument("--pages")
    urls_parser.add_argument("--urls", nargs="*")
    urls_parser.add_argument("--resolve-dns", action="store_true")
    urls_parser.add_argument("--output")

    secrets_parser = subparsers.add_parser("check-secrets")
    secrets_parser.add_argument("--paths", nargs="+", required=True)
    secrets_parser.add_argument("--output")

    budget_parser = subparsers.add_parser("budget-status")
    budget_parser.add_argument("--state-dir", required=True)
    usage_parser = subparsers.add_parser("record-usage")
    usage_parser.add_argument("--state-dir", required=True)
    usage_parser.add_argument("--usage", required=True, help="JSON object of measured usage")

    fetch_parser = subparsers.add_parser("check-fetch-policy")
    fetch_parser.add_argument("--policy", required=True)
    fetch_parser.add_argument("--url", required=True)
    fetch_parser.add_argument("--now")
    record_fetch_parser = subparsers.add_parser("record-fetch")
    record_fetch_parser.add_argument("--policy", required=True)
    record_fetch_parser.add_argument("--url", required=True)
    record_fetch_parser.add_argument("--fetched-at", required=True)
    record_fetch_parser.add_argument("--output", required=True)

    agents_parser = subparsers.add_parser("check-agents")
    agents_parser.add_argument("--agents", required=True)
    agents_parser.add_argument("--claimed-agent-count", type=int)
    agents_parser.add_argument("--output")
    judge_parser = subparsers.add_parser("check-judge-input")
    judge_parser.add_argument("--cards", required=True)
    judge_parser.add_argument("--agents")
    judge_parser.add_argument("--judge-context-id")
    judge_parser.add_argument("--require-context-proof", action="store_true")

    reproduction_parser = subparsers.add_parser("check-reproduction")
    reproduction_parser.add_argument("--reproduction", required=True)
    reproduction_parser.add_argument("--output")
    migration_parser = subparsers.add_parser("migrate-state")
    migration_parser.add_argument("--state-dir", required=True)
    migration_parser.add_argument("--output-dir", required=True)

    apply_verdict_parser = subparsers.add_parser("apply-verdict")
    apply_verdict_parser.add_argument("--claims", required=True)
    apply_verdict_parser.add_argument("--sources", required=True)
    apply_verdict_parser.add_argument("--evidence", required=True)
    apply_verdict_parser.add_argument("--quote-results")
    apply_verdict_parser.add_argument("--quote-support-results")
    apply_verdict_parser.add_argument("--execution-results")
    apply_verdict_parser.add_argument("--agents")
    apply_verdict_parser.add_argument("--pack-id")
    apply_verdict_parser.add_argument("--rubric", default=str(skill_dir / "confidence-rubric.json"))
    apply_verdict_parser.add_argument("--as-of", required=True)
    apply_verdict_parser.add_argument("--claim-id", required=True)
    apply_verdict_parser.add_argument("--verdict", required=True)
    apply_verdict_parser.add_argument("--output-claims", required=True)
    apply_verdict_parser.add_argument("--output")

    triage_parser = subparsers.add_parser("check-triage")
    triage_parser.add_argument("--claims", required=True)
    triage_parser.add_argument("--sources", required=True)
    triage_parser.add_argument("--quote-results")
    triage_parser.add_argument("--output")
    render_parser = subparsers.add_parser("render-report")
    render_parser.add_argument("--report", required=True)
    render_parser.add_argument("--claims", required=True)
    render_parser.add_argument("--questions")
    render_parser.add_argument("--coverage")
    render_parser.add_argument("--output", required=True)
    readable_parser = subparsers.add_parser("render-readable-report")
    readable_parser.add_argument("--report", required=True)
    readable_parser.add_argument("--claims", required=True)
    readable_parser.add_argument("--sources", required=True)
    readable_parser.add_argument("--questions")
    readable_parser.add_argument("--coverage")
    readable_parser.add_argument("--completion")
    readable_parser.add_argument("--quote-results")
    readable_parser.add_argument("--search-results")
    readable_parser.add_argument("--policy", default=str(skill_dir / "verdict-policy.json"))
    readable_parser.add_argument("--output", required=True)
    graph_parser = subparsers.add_parser("dependency-graph")
    graph_parser.add_argument("--claims", required=True)
    graph_parser.add_argument("--output", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "check-urls":
            urls = list(args.urls or [])
            if args.pages:
                for page in load_jsonl(args.pages):
                    urls.extend([page.get("original_url"), page.get("final_url")])
                    urls.extend(page.get("redirect_chain") or [])
            urls = [url for url in urls if url]
            if not urls:
                return _emit({"valid": False, "errors": ["No URLs supplied"]}, 1)
            results = hard.check_url_chain(urls, resolve=args.resolve_dns)
            valid = all(not item["errors"] for item in results)
            output = {"valid": valid, "results": results}
            if args.output:
                write_json(args.output, output)
            return _emit(output, 0 if valid else 1)
        if args.command == "check-secrets":
            findings = []
            errors = []
            for raw_path in args.paths:
                path = Path(raw_path)
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    errors.append(f"{path}: {exc}")
                    continue
                for finding in hard.scan_secret_text(text):
                    findings.append({"path": str(path), **finding})
            output = {"valid": not findings and not errors, "findings": findings, "errors": errors}
            if args.output:
                write_json(args.output, output)
            return _emit(output, 0 if output["valid"] else 1)
        if args.command == "budget-status":
            budget = load_json(Path(args.state_dir) / "budget.json")
            return _emit(hard.budget_status(budget), 0 if hard.budget_status(budget)["valid"] else 1)
        if args.command == "record-usage":
            budget_path = Path(args.state_dir) / "budget.json"
            budget = load_json(budget_path)
            usage = json.loads(args.usage)
            if not isinstance(usage, dict):
                raise ValueError("--usage must be a JSON object")
            updated = hard.record_budget_usage(budget, usage)
            write_json(budget_path, updated)
            return _emit({"budget": updated, "status": hard.budget_status(updated)})
        if args.command == "check-fetch-policy":
            decision = hard.fetch_policy_decision(load_json(args.policy), args.url, args.now)
            return _emit(decision, 0 if decision["allowed"] else 1)
        if args.command == "record-fetch":
            updated, decision = hard.apply_fetch_policy(load_json(args.policy), args.url, args.fetched_at)
            write_json(args.output, updated)
            return _emit({"decision": decision, "policy": updated}, 0 if decision["allowed"] else 1)
        if args.command == "check-agents":
            result = hard.check_agent_log(load_jsonl(args.agents), args.claimed_agent_count)
            if args.output:
                write_json(args.output, result)
            return _emit(result, 0 if result["valid"] else 1)
        if args.command == "check-judge-input":
            agents = load_jsonl(args.agents) if args.agents else None
            errors = hard.check_judge_input(
                load_jsonl(args.cards), agents, args.judge_context_id, args.require_context_proof,
            )
            return _emit({"valid": not errors, "errors": errors}, 0 if not errors else 1)
        if args.command == "check-reproduction":
            data = load_json(args.reproduction)
            records = data if isinstance(data, list) else [data]
            results = [{"reproduction_id": record.get("reproduction_id"), "errors": hard.validate_reproduction(record)} for record in records]
            valid = all(not item["errors"] for item in results)
            output = {"valid": valid, "results": results}
            if args.output:
                write_json(args.output, output)
            return _emit(output, 0 if valid else 1)
        if args.command == "migrate-state":
            return _emit(migrate_state(args.state_dir, args.output_dir))
        if args.command == "apply-verdict":
            claims = load_jsonl(args.claims)
            claim = next((item for item in claims if item.get("claim_id") == args.claim_id), None)
            if claim is None:
                return _emit({"valid": False, "errors": [f"Unknown claim ID: {args.claim_id}"]}, 1)
            support_results = _scoped_reviews(
                load_json(args.quote_support_results) if args.quote_support_results else [], args.pack_id,
            )
            result = commit_verdict(
                claim, load_jsonl(args.sources), load_jsonl(args.evidence),
                load_json(args.quote_results) if args.quote_results else [],
                load_json(args.rubric), args.as_of, args.verdict, support_results,
                execution_results=load_jsonl(args.execution_results) if args.execution_results else [],
                agent_records=load_jsonl(args.agents) if args.agents else None,
            )
            if result["valid"]:
                updated_claims = [result["claim"] if item.get("claim_id") == args.claim_id else item for item in claims]
                write_jsonl(args.output_claims, updated_claims)
            if args.output:
                write_json(args.output, result)
            return _emit(result, 0 if result["valid"] else 1)
        if args.command == "check-triage":
            claims = load_jsonl(args.claims)
            sources = load_jsonl(args.sources)
            quotes = load_json(args.quote_results) if args.quote_results else []
            decisions = [triage_decision(claim, sources, quotes) for claim in claims]
            if args.output:
                write_json(args.output, decisions)
            return _emit(decisions)
        if args.command == "render-report":
            questions = load_jsonl(args.questions) if args.questions else None
            coverage = load_json(args.coverage) if args.coverage else None
            updated = build_report_view(load_json(args.report), load_jsonl(args.claims), questions, coverage)
            write_json(args.output, updated)
            return _emit({"output": str(args.output), "claims_table_rows": len(updated["claims_table"])})
        if args.command == "render-readable-report":
            if Path(args.output).resolve() == Path(args.report).resolve():
                return _emit({"valid": False, "errors": ["Markdown output must not overwrite the original JSON report"]}, 1)
            report_data = load_json(args.report)
            claims_data = load_jsonl(args.claims)
            completion = load_json(args.completion) if args.completion else None
            markdown = render_readable_report(
                report_data,
                claims_data,
                load_jsonl(args.sources),
                load_json(args.policy),
                questions=load_jsonl(args.questions) if args.questions else None,
                coverage=load_json(args.coverage) if args.coverage else None,
                completion=completion,
                quote_results=load_json(args.quote_results) if args.quote_results else [],
                search_results=load_jsonl(args.search_results) if args.search_results else None,
            )
            hard.assert_no_secrets(markdown)
            _atomic_write_text(Path(args.output), markdown)
            return _emit({
                "output": str(args.output),
                "claim_count": len(claims_data),
                "confirmed_count": sum(
                    claim.get("verification_status") == "Confirmed"
                    for claim in claims_data
                ),
            })
        if args.command == "dependency-graph":
            text = claims_to_mermaid(load_jsonl(args.claims)) + "\n"
            _atomic_write_text(Path(args.output), text)
            return _emit({"output": str(args.output)})
        if args.command == "init-state":
            return _emit({"state_dir": str(init_state(args.state_dir))})
        if args.command == "checkpoint":
            return _emit({"checkpoint": str(checkpoint(args.state_dir, args.phase))})
        if args.command == "validate-claims":
            errors = []
            for index, record in enumerate(load_jsonl(args.claims), 1):
                errors.extend(f"record {index}: {error}" for error in validate_with_schema(record, args.schema))
            return _emit({"valid": not errors, "errors": errors}, 1 if errors else 0)
        if args.command == "record-live-page":
            if Path(args.input).resolve() == Path(args.pages).resolve():
                return _emit({"valid": False, "errors": ["Input and pages output must be different files"]}, 1)
            try:
                snapshot = record_live_page_snapshot(
                    load_json(args.input), args.pages, source_id=args.source_id,
                    max_text_bytes=args.max_text_bytes,
                )
            except ValueError as exc:
                return _emit({"valid": False, "errors": [str(exc)]}, 1, ensure_ascii=True)
            summary = {key: value for key, value in snapshot.items() if key != "text"}
            summary["text_characters"] = len(snapshot["text"])
            return _emit(
                {"valid": True, "snapshot": summary, "output": args.pages},
                ensure_ascii=True,
            )
        if args.command == "check-quotes":
            results = check_quotes(load_jsonl(args.claims), load_jsonl(args.pages))
            if args.output:
                write_json(args.output, results)
            return _emit(results)
        if args.command == "check-retrieval":
            results = [{"source_id": page.get("source_id"), "errors": verify_page_snapshot(page)} for page in load_jsonl(args.pages)]
            valid = all(not item["errors"] for item in results)
            if args.output:
                write_json(args.output, results)
            return _emit({"valid": valid, "results": results}, 0 if valid else 1)
        if args.command == "score-confidence":
            claims = load_jsonl(args.claims)
            sources = load_jsonl(args.sources)
            evidence = load_jsonl(args.evidence)
            quote_results = load_json(args.quote_results) if args.quote_results else []
            execution_results = load_jsonl(args.execution_results) if args.execution_results else []
            support_results = _scoped_reviews(
                load_json(args.quote_support_results) if args.quote_support_results else [], args.pack_id,
            )
            rubric = load_json(args.rubric)
            results = []
            for claim in claims:
                support_review = check_quote_support(claim, evidence, support_results)
                results.append(score_confidence(
                    claim, sources, evidence, quote_results, rubric, args.as_of,
                    quote_support_results=support_review["reviews"],
                    execution_results=execution_results,
                ))
            if args.output:
                write_json(args.output, results)
            return _emit(results)
        if args.command == "cluster-sources":
            result = cluster_sources(load_jsonl(args.sources))
            if args.output:
                write_json(args.output, result)
            return _emit(result)
        if args.command == "check-sources":
            sources = load_jsonl(args.sources)
            clusters = load_json(args.clusters) if args.clusters else None
            result = check_source_provenance(sources, clusters)
            if args.output:
                write_json(args.output, result)
            return _emit(result, 0 if result["valid"] else 1)
        if args.command == "check-report":
            return _emit(check_report(load_json(args.report), load_jsonl(args.claims), load_jsonl(args.sources)))
        if args.command == "merge-claims":
            return _emit(merge_claim_files(args.inputs, args.output, args.conflicts))
        if args.command == "check-debate":
            errors = check_debate(
                load_jsonl(args.cards), load_jsonl(args.queries), args.round_number,
                args.max_rounds, args.min_fresh_queries,
            )
            return _emit({"valid": not errors, "errors": errors}, 1 if errors else 0)
        if args.command == "evaluate":
            result = evaluate_golden(load_json(args.actual), load_json(args.golden))
            if args.output:
                write_json(args.output, result)
            return _emit(result)
        if args.command == "diff-claims":
            result = diff_claims(load_jsonl(args.before), load_jsonl(args.after))
            if args.output:
                write_json(args.output, result)
            return _emit(result)
        if args.command == "route-claims":
            routed = route_claims(
                load_jsonl(args.claims),
                load_jsonl(args.sources) if args.sources else [],
                load_json(args.quote_results) if args.quote_results else [],
            )
            write_jsonl(args.output, routed)
            return _emit({
                "output": args.output,
                "claim_count": len(routed),
                "fast_path_count": sum(item.get("verification_path") == verify.FAST_PATH for item in routed),
                "full_path_count": sum(item.get("verification_path") == verify.FULL_PATH for item in routed),
            })
        if args.command == "record-search-result":
            results_path = Path(args.search_results)
            existing = load_jsonl(results_path) if results_path.exists() else []
            if any(item.get("query_id") == args.query_id for item in existing):
                return _emit({"valid": False, "errors": ["Duplicate search query_id"]}, 1)
            if args.results is not None and args.results_ref:
                return _emit({"valid": False, "errors": ["Use either --results or --results-ref, not both"]}, 1)
            record = {
                "query_id": args.query_id,
                "query": args.query,
                "tool": args.tool,
                "status": args.status,
                "executed_at": args.executed_at,
                "retrieval_scope": "search_results_only",
            }
            if args.claim_id:
                record["claim_id"] = args.claim_id
            if args.question_id:
                record["question_id"] = args.question_id
            if args.failure_reason:
                record["failure_reason"] = args.failure_reason
            if args.results is not None:
                try:
                    record["results"] = json.loads(args.results)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"--results must be a valid JSON list: {exc}") from exc
            elif args.results_ref:
                record["results_ref"] = args.results_ref
            errors = verify.search_record_errors(record)
            if errors:
                return _emit({"valid": False, "errors": errors, "record": record}, 1)
            write_jsonl(results_path, existing + [record])
            return _emit({"valid": True, "record": record, "record_count": len(existing) + 1})
        if args.command == "record-verification-result":
            results_path = Path(args.execution_results)
            existing = load_jsonl(results_path) if results_path.exists() else []
            if any(
                item.get("claim_id") == args.claim_id and item.get("check_id") == args.check_id
                for item in existing
            ):
                return _emit({"valid": False, "errors": ["Duplicate claim/check execution result"]}, 1)
            record = {
                "claim_id": args.claim_id,
                "check_id": args.check_id,
                "status": args.status,
                "tool": args.tool,
                "executed_at": args.executed_at,
                "failure_reason": args.failure_reason,
            }
            if args.path:
                record["path"] = args.path
            if args.agent_job_id:
                record["agent_job_id"] = args.agent_job_id
            if args.result is not None:
                try:
                    record["result"] = json.loads(args.result)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"--result must be valid JSON: {exc}") from exc
            elif args.result_ref:
                record["result_ref"] = args.result_ref
            errors = verify.execution_record_errors(record)
            if errors:
                return _emit({"valid": False, "errors": errors, "record": record}, 1)
            write_jsonl(results_path, existing + [record])
            return _emit({"valid": True, "record": record, "record_count": len(existing) + 1})
        if args.command == "check-verification-completion":
            if args.report and not args.output_report:
                return _emit({"valid": False, "errors": ["--output-report is required to preserve the original report"]}, 1)
            if args.output_report and not args.report:
                return _emit({"valid": False, "errors": ["--report is required with --output-report"]}, 1)
            result = check_verification_completion(
                load_jsonl(args.claims),
                load_jsonl(args.execution_results),
                load_jsonl(args.agents) if args.agents else None,
                load_json(args.report) if args.report else None,
            )
            output = {key: value for key, value in result.items() if key != "report"}
            if args.output:
                write_json(args.output, output)
            if args.output_report and result["report"] is not None:
                write_json(args.output_report, result["report"])
            return _emit(output, 0 if result["valid"] else 1)
        if args.command == "export-review-sheet":
            sheet = build_review_sheet(
                load_jsonl(args.claims),
                load_jsonl(args.evidence),
                load_jsonl(args.sources),
                load_json(args.quote_results) if args.quote_results else [],
            )
            write_json(args.output, sheet)
            if args.markdown_output:
                _atomic_write_text(Path(args.markdown_output), render_review_sheet(sheet))
            return _emit({
                "output": args.output,
                "markdown_output": args.markdown_output,
                "claim_count": len(sheet["claims"]),
                "quote_review_count": len(sheet["quote_reviews"]),
                "missing_quote_count": len(sheet["missing_quotes"]),
                "execution_mode": sheet["execution_mode"],
            })
        if args.command == "scraper-role-plan":
            plan = scraper_role_plan()
            if args.output:
                write_json(args.output, plan)
            return _emit(plan)
        if args.command == "record-scraper-handoff":
            try:
                if args.handoff_file:
                    record = load_json(args.handoff_file)
                else:
                    record = json.loads(args.handoff)
            except json.JSONDecodeError as exc:
                return _emit({"valid": False, "errors": [f"Invalid handoff JSON: {exc}"]}, 1)
            if not isinstance(record, dict):
                return _emit({"valid": False, "errors": ["Handoff must be a JSON object"]}, 1)
            record.setdefault("schema_version", hard.SCHEMA_VERSION)
            pages = load_jsonl(args.pages)
            errors = validate_scraper_handoff(record, pages, args.schema)
            if errors:
                return _emit({"valid": False, "errors": errors, "record": record}, 1)
            handoffs_path = Path(args.handoffs)
            existing = load_jsonl(handoffs_path) if handoffs_path.exists() else []
            if any(item.get("handoff_id") == record.get("handoff_id") for item in existing):
                return _emit({"valid": False, "errors": ["Duplicate handoff_id"]}, 1)
            write_jsonl(handoffs_path, existing + [record])
            return _emit({"valid": True, "record": record, "record_count": len(existing) + 1})
        if args.command == "check-scraper-handoffs":
            pages = load_jsonl(args.pages)
            records = load_jsonl(args.handoffs)
            results = []
            seen_handoff_ids: set[str] = set()
            for record in records:
                errors = validate_scraper_handoff(record, pages, args.schema)
                handoff_id = record.get("handoff_id")
                if isinstance(handoff_id, str):
                    if handoff_id in seen_handoff_ids:
                        errors.append("duplicate handoff_id in ledger")
                    seen_handoff_ids.add(handoff_id)
                results.append({"handoff_id": handoff_id, "valid": not errors, "errors": errors})
            output = {"valid": all(item["valid"] for item in results), "results": results}
            if args.output:
                write_json(args.output, output)
            return _emit(output, 0 if output["valid"] else 1)
        if args.command == "record-agent-job":
            agents_path = Path(args.agents)
            existing = load_jsonl(agents_path) if agents_path.exists() else []
            record = hard.make_agent_job(
                args.job_id,
                args.role,
                args.context_id,
                args.separate_context,
                args.delegated,
                agent_id=args.agent_id,
                timestamp=args.timestamp,
                status=args.status,
            )
            if args.context_isolation_verified:
                record["context_isolation_verified"] = True
            audit = hard.check_agent_log(existing + [record], args.claimed_agent_count)
            if not audit["valid"]:
                return _emit({"valid": False, "errors": audit["errors"], "record": record}, 1)
            write_jsonl(agents_path, existing + [record])
            return _emit({"valid": True, "record": record, "audit": audit})
        if args.command == "check-quote-support":
            reviews = _scoped_reviews(load_json(args.reviews), args.pack_id)
            evidence = load_jsonl(args.evidence)
            results = [
                {"claim_id": claim.get("claim_id"), **check_quote_support(claim, evidence, reviews)}
                for claim in load_jsonl(args.claims)
            ]
            valid = all(item["valid"] for item in results)
            output = {"valid": valid, "results": results}
            if args.output:
                write_json(args.output, output)
            return _emit(output, 0 if valid else 1)
        if args.command == "check-verdict":
            claims = load_jsonl(args.claims)
            sources = load_jsonl(args.sources)
            evidence = load_jsonl(args.evidence)
            quote_results = load_json(args.quote_results) if args.quote_results else []
            support_results = _scoped_reviews(
                load_json(args.quote_support_results) if args.quote_support_results else [], args.pack_id,
            )
            rubric = load_json(args.rubric)
            result = check_verdicts(
                claims, sources, evidence, quote_results, rubric, args.as_of,
                quote_support_results=support_results,
                execution_results=load_jsonl(args.execution_results) if args.execution_results else [],
                agent_records=load_jsonl(args.agents) if args.agents else None,
            )
            if args.output:
                write_json(args.output, result)
            return _emit(result, 0 if result["valid"] else 1)
        if args.command == "check-coverage":
            result = check_coverage(load_jsonl(args.questions), load_jsonl(args.claims))
            if args.output:
                write_json(args.output, result)
            if args.report:
                report = load_json(args.report)
                updated = apply_coverage_limitations(report, result)
                write_json(args.output_report or args.report, updated)
            return _emit(result, 0 if result["valid"] else 1)
        if args.command == "check-dependencies":
            claims = load_jsonl(args.claims)
            result = check_dependencies(claims)
            if args.apply:
                invalidation = apply_dependency_invalidation(claims)
                result["events"] = invalidation["events"]
                if args.output_claims:
                    write_jsonl(args.output_claims, invalidation["claims"])
            if args.output:
                write_json(args.output, result)
            return _emit(result, 0 if result["valid"] else 1)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
