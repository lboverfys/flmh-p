from __future__ import annotations

import json
import re
from typing import Any

from .models import ProductLookupQuery, validated_amount
from .regions import canonical_region


PRODUCT_SLOTS = ("product", "product_id", "region", "product_max_price", "product_currency")
CONTENT_SLOTS = (*PRODUCT_SLOTS, "target_language")
SLOT_NAMES = (*PRODUCT_SLOTS, "target_language", "budget_max", "budget_currency")
INVALIDATION_ORDER = (
    "product_results", "product_trends", "product_creators", "selected_product", "knowledge_result", "rule_cache",
    "content_brief", "quote", "confirmation",
    "confirmed_quote", "content_task", "task_status", "summary", "product_history", "product_detail",
    "media_request", "media_run", "media_status", "product_daily",
)
SLOT_DEPENDENCIES = {
    "product_results": PRODUCT_SLOTS,
    "product_trends": PRODUCT_SLOTS,
    "product_creators": PRODUCT_SLOTS,
    "selected_product": PRODUCT_SLOTS,
    "knowledge_result": CONTENT_SLOTS,
    "rule_cache": CONTENT_SLOTS,
    "content_brief": CONTENT_SLOTS,
    "quote": SLOT_NAMES,
    "confirmation": SLOT_NAMES,
    "confirmed_quote": SLOT_NAMES,
    "content_task": SLOT_NAMES,
    "task_status": SLOT_NAMES,
    "summary": SLOT_NAMES,
    "product_history": PRODUCT_SLOTS,
    "product_detail": PRODUCT_SLOTS,
    "media_request": SLOT_NAMES,
    "media_run": SLOT_NAMES,
    "media_status": SLOT_NAMES,
    "product_daily": PRODUCT_SLOTS,
}
DEFAULT_REGION_LANGUAGE_MAP = {
    "US": "en-US", "GB": "en-US", "CA": "en-US",
    "ID": "id-ID", "TH": "th-TH", "VN": "vi-VN", "MY": "ms-MY", "PH": "en-US", "JP": "ja-JP",
}
_LANGUAGE_RE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")


def normalize_slots(values: dict[str, Any] | None = None) -> dict[str, Any]:
    source = values or {}
    unknown = set(source) - set(SLOT_NAMES)
    if unknown:
        raise ValueError(f"unknown slot names: {sorted(unknown)}")
    normalized: dict[str, Any] = {
        "product": None,
        "product_id": None,
        "product_currency": None,
        "region": "ID",
        "product_max_price": None,
        "target_language": None,
        "budget_max": None,
        "budget_currency": None,
    }
    for name in SLOT_NAMES:
        if name not in source:
            continue
        value = source[name]
        if name == "product_id":
            normalized[name] = ProductLookupQuery(product_id=value).product_id if value is not None else None
        elif name in {"product_currency", "budget_currency"}:
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3}", value)):
                raise ValueError(f"{name} must be a three-letter currency code")
            normalized[name] = value.upper() if value else None
        elif name == "product":
            if value is not None and not isinstance(value, str):
                raise ValueError("product slot must be a string")
            normalized[name] = value.strip() or None if value is not None else None
            if normalized[name] is not None and len(normalized[name]) > 80:
                raise ValueError("product slot must be at most 80 characters")
        elif name == "region":
            if value is not None and not isinstance(value, str):
                raise ValueError("region slot must be a string")
            normalized[name] = canonical_region(value) if value and value.strip() else None
        elif name == "target_language":
            if value is not None and not isinstance(value, str):
                raise ValueError("target_language slot must be a string")
            lang = value.strip() if value is not None else ""
            if not lang:
                normalized[name] = None
            else:
                parts = lang.split("-", 1)
                canonical = f"{parts[0].lower()}-{parts[1].upper()}" if len(parts) == 2 else parts[0].lower()
                if not _LANGUAGE_RE.fullmatch(canonical):
                    raise ValueError("target_language must be a BCP-47 tag such as en-US, id-ID, th-TH")
                normalized[name] = canonical
        else:
            normalized[name] = _number_or_none(name, value)
    return normalized


def default_language_for_region(region: str | None, mapping_json: str | None = None, default_language: str = "en-US") -> str:
    table = dict(DEFAULT_REGION_LANGUAGE_MAP)
    if mapping_json and mapping_json.strip():
        parsed = json.loads(mapping_json)
        if not isinstance(parsed, dict):
            raise ValueError("region language map must be an object")
        for key, val in parsed.items():
            if not isinstance(val, str) or not val.strip():
                raise ValueError("region language map needs non-blank language tags")
            table[canonical_region(key)] = val.strip()
    code = canonical_region(region) if region else ""
    return table.get(code) or default_language or "en-US"


def slot_changes(current: dict[str, Any] | None, updates: dict[str, Any] | None) -> tuple[dict[str, Any], set[str]]:
    before = normalize_slots(current)
    after = normalize_slots({**before, **(updates or {})})
    return after, {name for name in SLOT_NAMES if before[name] != after[name]}


def slot_patch(current: dict[str, Any], supplied: dict[str, Any]) -> dict[str, Any]:
    """Compare only supplied keys. A changed key with None clears even an inferred value."""
    after, changed = slot_changes(current, supplied)
    return {name: after[name] for name in supplied if name in changed}


def invalidated_conclusions(changed: set[str]) -> list[str]:
    return [name for name in INVALIDATION_ORDER if changed.intersection(SLOT_DEPENDENCIES[name])]


def update_slots(current: dict[str, Any] | None, updates: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    after, changed = slot_changes(current, updates)
    return after, invalidated_conclusions(changed)


def _number_or_none(name: str, value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(validated_amount(value))
    except ValueError as failure:
        raise ValueError(f"{name} must be a valid non-negative amount") from failure
