from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from .content import fact_reference
from .regions import unquoted
from .selection import compare_candidates, identify_variants, screen_candidate

RULE_VERSION = "market-selection-v3"


def _evidence_time(value: Any, cutoff: datetime) -> datetime:
    if not isinstance(value, str):
        raise ValueError("candidate evidence lacks its observation time")
    observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if observed.tzinfo is None or observed > cutoff:
        raise ValueError("candidate evidence is outside the snapshot")
    return observed


def _check_window(metrics: Mapping[str, Any], cutoff: datetime, days: int) -> None:
    end = cutoff.astimezone(timezone.utc).date()
    start = end - timedelta(days=days)
    if metrics["startDate"] != start.isoformat() or metrics["endExclusive"] != end.isoformat():
        raise ValueError("candidate metrics use a different observation window")
    sales, coverage = metrics["sales"], metrics["coverage"]
    if not isinstance(sales, Mapping) or not isinstance(coverage, Mapping):
        raise ValueError("candidate indicators must include their observation metadata")
    window = sales["window"]
    count = window["validPoints"]
    if type(count) is not int or not 0 <= count <= days:
        raise ValueError("invalid number of daily observations")
    if count:
        first, last = date.fromisoformat(window["firstDate"]), date.fromisoformat(window["lastDate"])
        span = (last - first).days
        if (not start <= first <= last < end or span != window["spanDays"] or count > span + 1
                or (count == 1) != (span == 0) or sales["first"]["date"] != window["firstDate"]
                or sales["latest"]["date"] != window["lastDate"]):
            raise ValueError("inconsistent candidate sales window")
    elif (sales.get("first") or sales.get("latest") or window["spanDays"] != 0
          or window.get("firstDate") or window.get("lastDate")):
        raise ValueError("missing observations cannot supply sales points")
    if sales.get("growthRate") is not None and (count < 2 or sales["first"]["sales7d"] <= 0):
        raise ValueError("growth requires distinct dates and a positive baseline")
    if coverage.get("rate") is not None:
        numerator, denominator = coverage["linkedActive"], coverage["comparableActive"]
        if (type(coverage["rate"]) not in (float, int) or type(numerator) is not int
                or type(denominator) is not int or denominator <= 0
                or not 0 <= numerator <= denominator or coverage.get("unavailableReason")
                or not coverage.get("sourceRef") or not coverage.get("snapshotId")
                or _evidence_time(coverage.get("observedAt"), cutoff).astimezone(timezone.utc).date() < end
                or Decimal(str(coverage["rate"])) != (Decimal(numerator) / denominator).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP)):
            raise ValueError("creator coverage lacks a consistent active population")


def required_metrics(request: str) -> list[str]:
    text = unquoted(request)
    return [name for name, terms in (("coverage", ("达人覆盖",)), ("growth", ("增长率", "增速", "涨幅")))
            if any(term in text for term in terms)]


def candidate_group(query: dict[str, Any], batch: Mapping[str, Any], index: int, days: int,
                    required: list[str]) -> dict[str, Any]:
    as_of = batch["asOf"]
    cutoff = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    group = batch["groups"][index]
    if (cutoff.tzinfo is None or not isinstance(group, Mapping) or type(group.get("filterIndex")) is not int
            or group["filterIndex"] != index or type(group.get("truncated")) is not bool
            or not isinstance(group.get("candidates"), list) or len(group["candidates"]) > 50):
        raise ValueError("candidate response does not match requested snapshot")
    screened = []
    seen = set()
    for entry in group["candidates"]:
        if (not isinstance(entry, Mapping) or not isinstance(entry.get("product"), Mapping)
                or not isinstance(entry.get("metrics"), Mapping)
                or entry.get("identity") is not None and not isinstance(entry["identity"], Mapping)):
            raise ValueError("incomplete candidate entry")
        product = entry["product"]
        if not isinstance(product.get("id"), str) or not product["id"] or product["id"] in seen:
            raise ValueError("missing or duplicate candidate ID")
        seen.add(product["id"])
        if entry.get("identity") is not None:
            # The catalogue verifies the reviewed snapshot by ID. Local record numbers do not order observations.
            _evidence_time(entry["identity"].get("reviewedAt"), cutoff)
        _check_window(entry["metrics"], cutoff, days)
        item = screen_candidate(entry, query)
        for name, observed, reason in (
            ("coverage", entry["metrics"]["coverage"].get("rate"), "缺少完整的同窗口达人覆盖证据"),
            ("growth", entry["metrics"]["sales"].get("growthRate"), "缺少可计算增长的有效观测或正基准"),
        ):
            if name in required and observed is None:
                item["eligible"] = False
                item["checks"][name] = "UNKNOWN"
                item["missing"].append(name)
                item["reasons"].append(reason)
        if item["checks"]["provenance"] == "PASS":
            _evidence_time(product["observedAt"], cutoff)
        screened.append({**item, "facts": fact_reference(product), "metrics": entry["metrics"],
                         "as_of": as_of, "query": query, "windowDays": days, "requiredMetrics": required})
    return {"products": [entry["product"] for entry, item in zip(group["candidates"], screened) if item["eligible"]],
            "market": {"as_of": as_of, "versions": batch["versions"], "truncated": group["truncated"],
                       "query": query, "candidates": screened}}


def _sort_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
    facts = item["facts"]
    ranks = item["percentiles"]
    metrics = item["metrics"]
    window = metrics["sales"]["window"]
    # Never compare a short observed interval with a longer one via their within-group ranks.
    scores = [ranks.get(name, {}).get("value") for name in ("growth", "sales7d", "coverage")]
    return (not item["eligible"], facts.get("region") or "", facts.get("category") or "", facts.get("currency") or "",
            facts.get("source") or "", metrics["startDate"], metrics["endExclusive"],
            window.get("firstDate") is None, window.get("firstDate"), window.get("lastDate"),
            *((value is None, -value if value is not None else 0) for value in scores),
            item["productId"])


def market_decision(results: list[dict[str, Any]]) -> dict[str, Any]:
    groups = [row["market"] for row in results if "market" in row]
    if not groups:
        return {}
    items = [{**row, "reasons": list(row["reasons"]), "missing": list(row["missing"]), "checks": dict(row["checks"])}
             for group in groups for row in group["candidates"]]
    identify_variants(items)
    compare_candidates(items)
    items.sort(key=_sort_key)
    eligible = [item for item in items if item["eligible"]]
    categories: dict[str, set[str]] = defaultdict(set)
    for item in eligible:
        if not item["query"].get("category"):
            categories[item["query"]["query_id"]].add(item["facts"]["category"])
    ambiguous = any(len(options) > 1 for options in categories.values())
    missing = sorted({field for item in items if "FAIL" not in item["checks"].values() for field in item["missing"]})
    truncated = any(group["truncated"] for group in groups)
    if ambiguous:
        action, reason, missing = "CLARIFY", "同一检索词命中多个类目，请补充品类或明确选中具体商品。", ["product"]
    elif eligible:
        action, missing = "RECOMMEND", []
        reason = f"有 {len(set(row['productId'] for row in eligible))} 件商品符合条件。按组内增长、销量和达人覆盖分位依次比较，缺测值不计分。"
    elif missing:
        action, reason = "CLARIFY", "关键条件或商品证据不足，请补充条件或重新选择。"
    elif truncated:
        action, reason, missing = "CLARIFY", "已展示的候选均不合格，请缩小检索范围。", ["product"]
    else:
        action, reason = "ABSTAIN", "没有符合全部硬约束的候选，暂不推荐。"
    scopes = [{key: group[key] for key in ("query", "versions", "as_of", "truncated")} for group in groups]
    return {"action": action, "reason": reason, "missing": missing, "ruleVersion": RULE_VERSION,
            "as_of": max(group["as_of"] for group in groups), "scopes": scopes, "truncated": truncated,
            "candidateIds": list(dict.fromkeys(row["productId"] for row in eligible)), "candidates": items}


def choose_market_product(decision: Mapping[str, Any], product_id: str, region: str | None,
                          query_id: str | None = None) -> dict[str, Any]:
    matches = [item for item in decision.get("candidates", []) if item["productId"] == product_id and item["eligible"]
               and (not region or item["region"] == region) and (not query_id or query_id == item["query"]["query_id"])]
    if not matches:
        raise ValueError("该商品未通过当前选品条件，请先修订条件或选择合格商品。")
    if len(matches) != 1:
        raise ValueError("该商品属于多个查询，请从对应市场的候选记录中选择。")
    choice = matches[0]
    scope = next((scope for scope in decision.get("scopes", []) if scope["query"] == choice["query"]
                  and scope["as_of"] == choice["as_of"]), None)
    verified = {**choice, "versions": (scope or {}).get("versions"), "ruleVersion": decision.get("ruleVersion")}
    if not complete_choice(verified):
        raise ValueError("候选缺少当前筛选规则或快照版本，请先刷新选品结果。")
    return verified


def complete_choice(choice: Mapping[str, Any]) -> bool:
    query = choice.get("query") or {}
    facts = choice.get("facts") or {}
    return bool(choice.get("ruleVersion") == RULE_VERSION and type((choice.get("versions") or {}).get("catalog")) is int
                and choice.get("eligible") is True and choice.get("as_of") and query.get("query_id")
                and choice.get("region") == query.get("region") and choice.get("productId")
                and choice.get("productId") == facts.get("id") and choice.get("region") == facts.get("region")
                and choice.get("checks") and "identity" in choice
                and choice.get("metrics") and isinstance(choice.get("requiredMetrics"), list)
                and type(choice.get("windowDays")) is int and 1 <= choice["windowDays"] <= 90)


def same_choice(choice: Mapping[str, Any], product: Mapping[str, Any]) -> bool:
    current = fact_reference(product)
    return (complete_choice(choice)
            and all(choice["facts"].get(key) == value for key, value in current.items() if key != "buildId"))
