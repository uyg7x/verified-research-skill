#!/usr/bin/env python3
"""Standard-library security, provenance, budget, and recovery helpers.

This module contains policy checks only. It does not fetch URLs, execute code,
or claim that an external agent or reproduction occurred. Callers must supply
real execution records and must run the checks before accepting them.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import re
import socket
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


SCHEMA_VERSION = "1.0"
SKILL_VERSION = "3.1.0"
VERDICTS = ("Confirmed", "Single Source", "Disputed", "Rejected", "Unverified")


def utc_now() -> str:
    """Return an actual UTC timestamp for a newly recorded event."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_utc_timestamp(value: Any) -> str:
    """Require a timezone-bearing ISO timestamp and normalize it to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO 8601 string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid ISO timestamp: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone; use UTC")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_temporal(value: Any) -> dict[str, Any] | None:
    """Parse full, month, or year dates without inventing a exact day.

    The returned start/end dates make partial-date handling explicit. Freshness
    checks should use ``end`` for a validity date and ``start`` for a recheck
    date, so a partial date is not treated as an exact day.
    """
    if value is None or value == "":
        return None
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}", text):
            year, month = (int(part) for part in text.split("-"))
            start = date(year, month, 1)
            if month == 12:
                end = date(year, 12, 31)
            else:
                end = date(year, month + 1, 1) - timedelta(days=1)
            return {"start": start, "end": end, "precision": "month"}
        if re.fullmatch(r"\d{4}", text):
            year = int(text)
            return {"start": date(year, 1, 1), "end": date(year, 12, 31), "precision": "year"}
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            parsed = date.fromisoformat(text)
            return {"start": parsed, "end": parsed, "precision": "day"}
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed_datetime = datetime.fromisoformat(normalized)
        if parsed_datetime.tzinfo is not None:
            parsed_datetime = parsed_datetime.astimezone(timezone.utc)
        parsed = parsed_datetime.date()
        return {"start": parsed, "end": parsed, "precision": "day"}
    except (ValueError, TypeError):
        return None


def _blocked_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
    )


def url_security_errors(url: Any, resolve: bool = False) -> list[str]:
    """Return fail-closed URL policy errors without performing a fetch.

    Set ``resolve=True`` only inside a fetch wrapper that also enforces the
    resulting addresses. This catches DNS results that are local/private and
    therefore helps reduce DNS-rebinding risk; it is not a complete sandbox.
    """
    if not isinstance(url, str) or not url.strip():
        return ["URL must be a non-empty string"]
    try:
        parsed = urlsplit(url.strip())
        hostname = parsed.hostname
        # Accessing port also validates malformed ports.
        _ = parsed.port
    except ValueError as exc:
        return [f"Invalid URL: {exc}"]
    errors: list[str] = []
    if parsed.scheme.lower() not in ("http", "https"):
        errors.append("URL scheme must be http or https")
    if parsed.username is not None or parsed.password is not None:
        errors.append("URL must not contain embedded credentials")
    if not hostname:
        errors.append("URL must contain a hostname")
        return errors
    host = hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        errors.append("Local hostname destinations are not allowed")
    if host in {"metadata.google.internal", "metadata", "instance-data"}:
        errors.append("Cloud metadata hostname destinations are not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and _blocked_ip(literal):
        errors.append("Private, loopback, link-local, metadata, or otherwise non-public IP destinations are not allowed")
    if resolve and not errors:
        try:
            addresses = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            errors.append(f"URL host could not be resolved safely: {exc}")
        else:
            for entry in addresses:
                try:
                    address = ipaddress.ip_address(entry[4][0])
                except ValueError:
                    errors.append("URL host resolved to an invalid IP address")
                    continue
                if _blocked_ip(address):
                    errors.append("URL host resolves to a private, loopback, link-local, metadata, or otherwise non-public IP")
                    break
    return errors


def check_url_chain(urls: list[Any], resolve: bool = False) -> list[dict[str, Any]]:
    """Validate every URL in a redirect chain, including the original URL."""
    return [
        {"url": url, "errors": url_security_errors(url, resolve=resolve)}
        for url in urls
    ]


_SECRET_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|github_pat|gho|ghs|ghr)_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|secret)[\"']?\s*[:=]\s*[\"'][^\"']{8,}[\"']"
        ),
    ),
)


def scan_secret_text(text: Any) -> list[dict[str, str]]:
    """Return secret *types* only; never return the detected secret value."""
    if not isinstance(text, str):
        return []
    return [{"kind": kind} for kind, pattern in _SECRET_PATTERNS if pattern.search(text)]


def scan_secrets(value: Any) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    if isinstance(value, str):
        findings.extend(scan_secret_text(value))
    elif isinstance(value, dict):
        for key, child in value.items():
            findings.extend(scan_secret_text(str(key)))
            findings.extend(scan_secrets(child))
    elif isinstance(value, (list, tuple)):
        for child in value:
            findings.extend(scan_secrets(child))
    # Also scan serialized JSON so quoted credential assignments are covered.
    if isinstance(value, (dict, list, tuple)):
        findings.extend(scan_secret_text(json.dumps(value, ensure_ascii=False, default=str)))
    # Deduplicate while preserving deterministic order.
    unique = []
    seen = set()
    for finding in findings:
        kind = finding["kind"]
        if kind not in seen:
            seen.add(kind)
            unique.append(finding)
    return unique


def assert_no_secrets(value: Any) -> None:
    findings = scan_secrets(value)
    if findings:
        kinds = sorted({item["kind"] for item in findings})
        raise ValueError(f"State write refused: potential secret material detected ({', '.join(kinds)})")


def default_budget() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "limits": {
            "max_tool_calls": 500,
            "max_search_requests": 60,
            "max_pages_extracted": 40,
            "max_parallel_agents": 4,
            "max_searches_per_subtopic": 6,
            "max_debate_rounds": 2,
            "max_expansion_depth": 1,
            "max_total_questions": 20,
            "max_retries": 2,
            "max_research_time_seconds": 1800,
        },
        "usage": {
            "tool_calls": 0,
            "search_requests": 0,
            "pages_extracted": 0,
            "llm_calls": 0,
            "tokens_in": None,
            "tokens_out": None,
            "wall_time_seconds": 0.0,
            "verified_claims": 0,
        },
        "cost": {
            "status": "unavailable",
            "amount": None,
            "reason": "No provider usage and price meter is configured",
        },
    }


def record_budget_usage(budget: dict[str, Any], usage: dict[str, Any]) -> dict[str, Any]:
    """Increment measured usage; unknown token/cost values remain null."""
    updated = copy.deepcopy(budget)
    usage = usage or {}
    for key, value in usage.items():
        if key == "cost":
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                updated.setdefault("cost", {})["status"] = "metered"
                updated["cost"]["amount"] = float(value)
                updated["cost"]["reason"] = None
            continue
        if key == "cost_status":
            if value not in ("metered", "unavailable"):
                raise ValueError("cost_status must be metered or unavailable")
            updated.setdefault("cost", {})["status"] = value
            if value == "unavailable":
                updated["cost"]["amount"] = None
                updated["cost"]["reason"] = usage.get("cost_reason") or "Cost meter unavailable"
            continue
        if key == "cost_reason":
            continue
        if key not in updated.setdefault("usage", {}):
            raise ValueError(f"Unknown budget usage field: {key}")
        if value is None:
            updated["usage"][key] = None
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ValueError(f"Budget usage {key} must be a non-negative number or null")
        current = updated["usage"].get(key)
        updated["usage"][key] = (current or 0) + value
    return updated


def budget_status(budget: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    limits = budget.get("limits") or {}
    usage = budget.get("usage") or {}
    limit_fields = {
        "tool_calls": "max_tool_calls",
        "search_requests": "max_search_requests",
        "pages_extracted": "max_pages_extracted",
        "llm_calls": "max_llm_calls",
        "wall_time_seconds": "max_research_time_seconds",
    }
    for usage_key, limit_key in limit_fields.items():
        if limit_key in limits and usage.get(usage_key) is not None and usage[usage_key] > limits[limit_key]:
            errors.append(f"Budget exceeded: {usage_key}={usage[usage_key]} > {limit_key}={limits[limit_key]}")
    cost = budget.get("cost") or {}
    if cost.get("status") not in ("metered", "unavailable"):
        errors.append("Cost status must be metered or unavailable")
    if cost.get("status") == "metered" and (
        not isinstance(cost.get("amount"), (int, float)) or isinstance(cost.get("amount"), bool)
    ):
        errors.append("Metered cost must include a numeric amount")
    if cost.get("status") == "unavailable" and not cost.get("reason"):
        errors.append("Unavailable cost must include a reason")
    return {"valid": not errors, "errors": errors, "cost_status": cost.get("status"), "usage": usage}


def fetch_policy_decision(policy: dict[str, Any], url: str, now: str | None = None) -> dict[str, Any]:
    """Check URL, allowed-path, and per-host rate-limit policy before fetch."""
    errors = url_security_errors(url, resolve=bool(policy.get("resolve_dns", False)))
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
    except ValueError:
        host, path = "", "/"
    host_policy = (policy.get("hosts") or {}).get(host) or {}
    allowed_paths = host_policy.get("allowed_paths") or []
    if allowed_paths and not any(
        path == allowed or path.startswith(allowed.rstrip("/") + "/")
        for allowed in allowed_paths
    ):
        errors.append(f"Path is not allowed for host {host}")
    minimum_interval = float(host_policy.get("min_interval_seconds", policy.get("min_interval_seconds", 0)) or 0)
    last_fetch = host_policy.get("last_fetch_at")
    if minimum_interval and last_fetch and now:
        try:
            last = datetime.fromisoformat(str(last_fetch).replace("Z", "+00:00"))
            current = datetime.fromisoformat(normalize_utc_timestamp(now).replace("Z", "+00:00"))
            if last.tzinfo is None:
                errors.append("last_fetch_at must include a timezone")
            elif (current - last).total_seconds() < minimum_interval:
                errors.append(f"Minimum request interval of {minimum_interval} seconds has not elapsed")
        except ValueError:
            errors.append("Invalid last_fetch_at or current timestamp")
    return {"allowed": not errors, "errors": errors, "host": host, "path": path}


def apply_fetch_policy(policy: dict[str, Any], url: str, fetched_at: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an updated policy and decision; never performs network I/O."""
    fetched_at = normalize_utc_timestamp(fetched_at)
    decision = fetch_policy_decision(policy, url, now=fetched_at)
    updated = copy.deepcopy(policy)
    if decision["allowed"]:
        host = decision["host"]
        updated.setdefault("hosts", {}).setdefault(host, {})
        host_policy = updated["hosts"][host]
        host_policy["last_fetch_at"] = fetched_at
        host_policy["fetch_count"] = int(host_policy.get("fetch_count", 0)) + 1
    return updated, decision


def make_agent_job(
    job_id: str,
    role: str,
    context_id: str,
    separate_context: bool,
    delegated: bool,
    agent_id: str | None = None,
    timestamp: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    if not job_id or not role or not context_id:
        raise ValueError("Agent job requires job_id, role, and context_id")
    return {
        "schema_version": SCHEMA_VERSION,
        "job_id": job_id,
        "role": role,
        "agent_id": agent_id,
        "context_id": context_id,
        "separate_context": bool(separate_context),
        "delegated": bool(delegated),
        "status": status,
        "timestamp": normalize_utc_timestamp(timestamp or utc_now()),
    }


def check_agent_log(records: list[dict[str, Any]], claimed_agent_count: int | None = None) -> dict[str, Any]:
    errors: list[str] = []
    job_ids = set()
    agent_ids = set()
    delegated_jobs = 0
    for index, record in enumerate(records, 1):
        job_id = record.get("job_id")
        if record.get("schema_version") != SCHEMA_VERSION:
            errors.append(f"Agent record {index} has a missing or unsupported schema_version")
        if not job_id or not record.get("role") or not record.get("context_id"): 
            errors.append(f"Agent record {index} requires job_id, role, and context_id")
        if job_id in job_ids:
            errors.append(f"Duplicate agent job ID: {job_id}")
        job_ids.add(job_id)
        if record.get("agent_id"):
            agent_ids.add(record["agent_id"])
        if record.get("delegated"):
            delegated_jobs += 1
            if not record.get("context_id") or record.get("separate_context") is not True:
                errors.append(f"Delegated job {job_id} requires an isolated context")
        timestamp = record.get("timestamp")
        if timestamp:
            try:
                normalize_utc_timestamp(timestamp)
            except ValueError as exc:
                errors.append(f"Agent record {job_id}: {exc}")
    if claimed_agent_count is not None and claimed_agent_count != len(agent_ids):
        errors.append(f"Claimed agent count {claimed_agent_count} does not match logged unique agent count {len(agent_ids)}")
    if not records:
        mode = "not_recorded"
    elif delegated_jobs:
        mode = "multi_agent_logged"
    else:
        mode = "sequential_role_based"
    return {
        "valid": not errors,
        "errors": errors,
        "execution_mode": mode,
        "delegated_jobs": delegated_jobs,
        "unique_agents": len(agent_ids),
        "autonomous_21_agent_claim_supported": bool(
            claimed_agent_count == 21 and len(agent_ids) == 21 and delegated_jobs == 21
        ),
    }


def check_judge_input(
    cards: list[dict[str, Any]],
    agent_records: list[dict[str, Any]] | None = None,
    judge_context_id: str | None = None,
    require_context_proof: bool = False,
) -> list[str]:
    """Reject persuasion text and, when requested, prove context separation."""
    errors: list[str] = []
    forbidden = {"persuasion", "argument", "defender_argument", "prosecutor_argument"}
    for card in cards:
        for field in ("claim_id", "evidence_id", "source_id", "url", "tier", "date", "cluster_id", "relationship"):
            if field not in card or card[field] in (None, ""):
                errors.append(f"Judge evidence card missing required field: {field}")
        if card.get("relationship") not in ("supports", "contradicts", "qualifies", "neutral"):
            errors.append("Judge evidence card has an invalid relationship")
        for key in forbidden:
            if key in card:
                errors.append(f"Judge input contains forbidden persuasion field: {key}")
        if judge_context_id and card.get("context_id") not in (None, judge_context_id):
            errors.append(f"Evidence card context does not match Judge context: {card.get('context_id')}")
    if agent_records is not None:
        judge_jobs = [r for r in agent_records if "judge" in str(r.get("role", "")).lower()]
        if require_context_proof:
            if not judge_jobs:
                errors.append("Judge execution context is not recorded")
            for job in judge_jobs:
                if job.get("separate_context") is not True:
                    errors.append(f"Judge job {job.get('job_id')} did not use a separate context")
                if judge_context_id and job.get("context_id") != judge_context_id:
                    errors.append(f"Judge job context mismatch: {job.get('job_id')}")
        for job in agent_records:
            if judge_context_id and job.get("context_id") == judge_context_id and "judge" not in str(job.get("role", "")).lower():
                errors.append(f"Non-Judge role shared the Judge context: {job.get('job_id')}")
    return errors


def validate_reproduction(record: dict[str, Any]) -> list[str]:
    """Validate the protocol metadata for an actually authorized reproduction."""
    errors: list[str] = []
    if record.get("schema_version") != SCHEMA_VERSION:
        errors.append("Reproduction has a missing or unsupported schema_version")
    for field in ("reproduction_id", "claim_id", "protocol", "environment", "dependency_hashes", "execution_log_sha256"):
        if not record.get(field):
            errors.append(f"Reproduction missing required field: {field}")
    protocol = record.get("protocol")
    if not isinstance(protocol, dict) or not protocol.get("commands"):
        errors.append("Reproduction protocol requires commands")
    if not isinstance(record.get("environment"), dict) or not record.get("environment"):
        errors.append("Reproduction environment must be a non-empty object")
    if not isinstance(record.get("dependency_hashes"), dict) or record.get("dependencies_pinned") is not True:
        errors.append("Reproduction dependencies must be explicitly pinned and hashed")
    if record.get("network_disabled") is not True:
        errors.append("Reproduction must have network_disabled=true")
    if record.get("secrets_available") is not False:
        errors.append("Reproduction must have secrets_available=false")
    if not isinstance(record.get("timeout_seconds"), (int, float)) or not 0 < record["timeout_seconds"] <= 3600:
        errors.append("Reproduction timeout_seconds must be greater than 0 and at most 3600")
    if record.get("read_only_inputs") is not True:
        errors.append("Reproduction inputs must be read-only")
    authorization = record.get("authorization")
    if not isinstance(authorization, dict) or authorization.get("approved") is not True:
        errors.append("Reproduction requires explicit authorization")
    log_hash = record.get("execution_log_sha256")
    if isinstance(log_hash, str) and not re.fullmatch(r"[0-9a-fA-F]{64}", log_hash):
        errors.append("Reproduction execution_log_sha256 must be a SHA-256 hash")
    return errors
