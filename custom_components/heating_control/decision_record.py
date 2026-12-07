"""Structured, compact decision record (pure): what was decided, why, and what is real.

One record per planner cycle: deterministic plan id, input freshness, selected strategy and
reason, overrides with expiry, pending/failed commands and desired-versus-actual per device.
It is published as diagnostics so any device change can be matched to a plan or flagged as
unexplained. It contains no secrets and no raw device payloads.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

FRESH, STALE, MISSING = "fresh", "stale", "missing"
AS_PLANNED, PENDING, DIVERGED, UNKNOWN = "as_planned", "pending", "diverged", "unknown"


def input_status(age_seconds, max_age_seconds) -> str:
    """fresh / stale / missing for one input given its age."""
    if age_seconds is None:
        return MISSING
    try:
        age = float(age_seconds)
    except (TypeError, ValueError):
        return MISSING
    if age != age or age < -300:  # NaN or clock-skewed far into the future
        return STALE
    return FRESH if age <= max_age_seconds else STALE


def device_state(desired, actual, pending: bool, failed_attempts: int = 0) -> str:
    if actual is None or actual in ("unavailable", "unknown"):
        return UNKNOWN
    if desired is None or actual == desired:
        return AS_PLANNED
    return PENDING if pending and not failed_attempts else DIVERGED


def build_record(
    *,
    now: float,
    inputs: dict[str, dict[str, Any]],
    strategy: str,
    reason: str,
    overrides: dict[str, dict[str, Any]] | None = None,
    desired: dict[str, str] | None = None,
    actual: dict[str, str] | None = None,
    pending: dict[str, dict[str, Any]] | None = None,
    failed: dict[str, dict[str, Any]] | None = None,
    capabilities: dict[str, str] | None = None,
) -> dict[str, Any]:
    desired = desired or {}
    actual = actual or {}
    pending = pending or {}
    failed = failed or {}
    devices = {}
    for entity in sorted(set(desired) | set(actual)):
        devices[entity] = {
            "desired": desired.get(entity),
            "actual": actual.get(entity),
            "state": device_state(
                desired.get(entity),
                actual.get(entity),
                entity in pending,
                (failed.get(entity) or {}).get("attempts", 0),
            ),
        }
        if capabilities and entity in capabilities:
            devices[entity]["off_mode"] = capabilities[entity]
    body = {
        "now": int(now),
        "inputs": inputs,
        "strategy": strategy,
        "reason": reason,
        "overrides": overrides or {},
        "pending": pending,
        "failed": failed,
        "devices": devices,
    }
    digest = hashlib.sha1(
        json.dumps(
            {k: v for k, v in body.items() if k != "now"}, sort_keys=True, default=str
        ).encode()
    ).hexdigest()[:12]
    return {"plan_id": digest, **body, "healthy": _healthy(body)}


def _healthy(body) -> bool:
    if any(i.get("status") != FRESH for i in body["inputs"].values()):
        return False
    return not body["failed"] and all(
        d["state"] == AS_PLANNED for d in body["devices"].values()
    )
