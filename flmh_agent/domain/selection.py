from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import re
from typing import Any
import unicodedata

from .content import traceable


def binding_issue(product: Any, slots: Mapping[str, Any]) -> tuple[str, list[str]] | None:
    if not isinstance(product, Mapping) or product.get("id") != slots["product_id"]:
        return "指定商品不存在或编号不符", ["product_id"]
    if not slots.get("region") or product.get("region") != slots["region"]:
        return "商品不属于指定市场", ["product_id", "region"]
    if product.get("offShelf") is not False:
        return "商品已下架或在售状态未知", ["product_id"]
    currency = product.get("currency")
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        return "商品币种未知", ["product_id"]
    if slots.get("product_currency") and currency != slots["product_currency"]:
        return "商品币种与指定币种不符，无法直接比较", ["product_currency", "product_id"]
    price = _price(product.get("price"))
    if price is None:
        return "商品单价未知或无效", ["product_id"]
    limit = slots.get("product_max_price")
    if limit is not None and not slots.get("product_currency"):
        return "请明确商品单价上限的币种", ["product_currency"]
    if limit is not None and price > Decimal(str(limit)):
        return "商品单价超过上限", ["product_max_price", "product_id"]
    if not isinstance(product.get("title"), str) or not product["title"].strip():
        return "商品标题缺失", ["product_id"]
    return None


_UNIT = {
    "l": ("ml", 1000), "升": ("ml", 1000), "ml": ("ml", 1), "毫升": ("ml", 1),
    "kg": ("g", 1000), "千克": ("g", 1000), "g": ("g", 1), "克": ("g", 1),
    "cm": ("mm", 10), "厘米": ("mm", 10), "mm": ("mm", 1), "毫米": ("mm", 1),
    "gb": ("gb", 1), "tb": ("tb", 1), "mah": ("mah", 1), "毫安时": ("mah", 1),
    "件": ("pcs", 1), "个": ("pcs", 1), "pcs": ("pcs", 1), "片": ("片", 1),
}
_SPEC = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*(" + "|".join(sorted(_UNIT, key=len, reverse=True)) + r")(?![a-z])")


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).lower().split())


def search_term(keyword: str | None) -> str | None:
    """Keep the requested units for validation even when broadening candidate retrieval."""
    if not keyword:
        return None
    name = _normalized(keyword)
    return " ".join(_SPEC.sub(" ", name).split()) or name


def _specifications(text: str) -> dict[str, set[Decimal]]:
    result: dict[str, set[Decimal]] = {}
    for number, unit in _SPEC.findall(_normalized(text)):
        canonical, scale = _UNIT[unit]
        result.setdefault(canonical, set()).add(Decimal(number) * scale)
    return result


def _price(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def screen_candidate(candidate: Mapping[str, Any], query: Mapping[str, Any]) -> dict[str, Any]:
    product = candidate["product"]
    identity = candidate.get("identity") or {}
    title = product.get("title") or ""
    category = product.get("category")
    keyword = query.get("keyword") or ""
    term = search_term(keyword)
    requested = _specifications(keyword)
    reviewed = bool(identity.get("sourceRef") and identity.get("modelKey") and identity.get("specification")
                    and identity.get("category") == category and type(identity.get("revision")) is int
                    and identity["revision"] > 0 and type(identity.get("factVersion")) is int and identity["factVersion"] > 0
                    and type(product.get("factVersion")) is int and product["factVersion"] > 0)
    alias = reviewed and term and term in identity.get("aliases", [])
    literal = bool(term and term in _normalized(title))
    observed = _specifications(title)
    reviewed_specs = _specifications(identity["specification"]) if reviewed else {}
    contradictory = any(unit in observed and values != observed[unit] for unit, values in reviewed_specs.items())
    if not contradictory:
        for unit, values in reviewed_specs.items():
            observed.setdefault(unit, set()).update(values)
    checks: dict[str, str] = {}
    reasons: list[str] = []
    missing: list[str] = []

    def check(name: str, passed: bool | None, reason: str, field: str | None = None) -> None:
        checks[name] = "PASS" if passed else "UNKNOWN" if passed is None else "FAIL"
        if not passed:
            reasons.append(reason)
            if passed is None and field:
                missing.append(field)

    check("region", product.get("region") == query["region"], "市场不符")
    check("category", (not query.get("category") or query["category"] == category) if category else None,
          "类目不符" if category else "缺少可比类目", "category")
    check("availability", product["offShelf"] is False if isinstance(product.get("offShelf"), bool) else None,
          "已下架" if product.get("offShelf") is True else "在售状态未知", "availability")
    check("provenance", True if traceable(product) else None, "商品事实缺少可追溯版本或来源", "facts")
    price, limit = _price(product.get("price")), query.get("max_price")
    currency, expected = product.get("currency"), query.get("currency")
    comparable = isinstance(currency, str) and bool(re.fullmatch("[A-Z]{3}", currency))
    comparable = comparable and (expected == currency if expected else limit is None)
    check("currency", True if comparable else None, "币种不明或不同，缺少可核对的汇率，不能比较上限", "product_currency")
    check("unit_price", (limit is None or price <= Decimal(str(limit))) if price is not None and comparable else None,
          "缺少有效商品单价" if price is None else "商品单价超过上限" if comparable else "单价无法按同币种核对",
          "price" if price is None else "product_currency")
    check("name", True if alias or literal or not term and query.get("category") else None,
          "名称、别称与指定品类不足以确定可比关系", "product")
    conflict = any(unit in observed and not values.issubset(observed[unit]) for unit, values in requested.items())
    unproven = any(observed.get(unit) != values for unit, values in requested.items())
    check("specification", None if contradictory else False if conflict else None if unproven else True,
          "标题与已核对规格矛盾" if contradictory else "关键规格冲突" if conflict else "关键规格缺失或包含多个版本", "specification")
    match = "COMPARABLE" if all(checks[name] == "PASS" for name in ("name", "category", "specification")) else "UNCERTAIN"
    if alias:
        reasons.append("已核对的别称与类目一致")
    elif literal:
        reasons.append("标题包含检索词，未据此认定同款")
    elif match == "COMPARABLE":
        reasons.append("按指定类目比较")
    return {"productId": product.get("id"), "region": product.get("region"), "match": match,
            "checks": checks, "eligible": all(value == "PASS" for value in checks.values()),
            "reasons": reasons, "missing": list(dict.fromkeys(missing)),
            "identity": dict(identity) if reviewed else None}


def identify_variants(screened: list[dict[str, Any]]) -> None:
    by_variant: dict[tuple[str, str, str], set[str]] = {}
    for item in screened:
        identity = item["identity"]
        if item["eligible"] and identity and item["match"] == "COMPARABLE":
            key = (identity["category"], identity["modelKey"], _normalized(identity["specification"]))
            by_variant.setdefault(key, set()).add(item["productId"])
    for item in screened:
        identity = item["identity"]
        if item["eligible"] and identity and item["match"] == "COMPARABLE":
            key = (identity["category"], identity["modelKey"], _normalized(identity["specification"]))
            if len(by_variant[key]) > 1:
                item["match"] = "SAME_MODEL"
                item["sameModelCount"] = len(by_variant[key])
                item["reasons"].append("有来源的型号、类目和关键规格一致")


def compare_candidates(items: list[dict[str, Any]]) -> None:
    """Midrank among eligible candidates only. Never pool raw money, link counts or different observed spans."""
    groups: dict[tuple[Any, ...], dict[str, tuple[Decimal, list[dict[str, Any]]]]] = defaultdict(dict)
    for item in items:
        item["percentiles"] = {}
        if not item["eligible"]:
            continue
        facts, metrics = item["facts"], item["metrics"]
        sales, coverage = metrics["sales"], metrics["coverage"]
        window = sales["window"]
        scope = (facts["source"], facts["region"], facts["category"], facts["currency"],
                 metrics["startDate"], metrics["endExclusive"])
        measures = {
            "sales7d": ((sales.get("latest") or {}).get("sales7d"), (window.get("lastDate"),)),
            "growth": (sales.get("growthRate"), (window.get("firstDate"), window.get("lastDate"))),
            "coverage": (coverage.get("rate"), (coverage.get("snapshotId"),)),
        }
        for name, (value, period) in measures.items():
            if value is None or not all(period):
                continue
            amount = Decimal(str(value))
            if not amount.is_finite():
                raise ValueError("non-finite comparison metric")
            cohort = groups[(*scope, name, period)]
            existing, targets = cohort.setdefault(item["productId"], (amount, []))
            if existing != amount:
                raise ValueError("inconsistent metric for the same product and observation period")
            targets.append(item)

    for key, group in groups.items():
        ordered = sorted(group.values(), key=lambda pair: pair[0])
        count = len(ordered)
        start = 0
        while start < count:
            end = start + 1
            while end < count and ordered[end][0] == ordered[start][0]:
                end += 1
            percentile = round((start + end - 1) / (2 * (count - 1)), 6) if count > 1 else None
            for _, targets in ordered[start:end]:
                for target in targets:
                    target["percentiles"][key[-2]] = {"value": percentile, "sampleSize": count,
                                                       "scope": "ELIGIBLE_CANDIDATES"}
            start = end
