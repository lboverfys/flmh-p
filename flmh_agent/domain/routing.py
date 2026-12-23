from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Protocol

from .models import AgentPlan, ProductQuery, ReadDecision
from .planning import (
    CREATOR_QUERY_TERMS, DAILY_TERMS, HISTORY_TERMS, creator_count_requested,
    RAG_INTENT_TERMS, Planner, PlanningClarification, RuleBasedPlanner, content_requested, explicit_product_id, requested_window, wants_trend,
)
from .regions import canonical_region, request_regions, unquoted

_CONDITIONAL = re.compile(r"如果|若(?:有|无|没|是|销量|价格|趋势|查询|上涨|下降)|否则|视结果|根据.{0,18}(?:结果|走势|情况).{0,8}(?:决定|选择|再查)|\b(?:if|otherwise)\b", re.I)
_EMPTY_ALTERNATIVE = re.compile(
    r"[,，;；]\s*(?:如果|若)?(?:没有(?:结果|匹配|找到|合适的)?|没找到|无结果|为空|查不到)(?:的话)?\s*[,，]?\s*(?:则|就)?(?:再查|改查|换查|改搜|再搜|再看|换成|改为)\s*"
)
_HAS_MATCH = re.compile(r"(?:如果|若)(?:查到|找到|有(?:结果|商品|匹配|合适))")
_GROWTH = re.compile(r"(?:如果|若).{0,10}(?:增长|上涨|上升|为正|大于\s*0)(?:则|就|再|[,，])")
_SIMPLE_SEARCH = re.compile(r"^(?:请(?:帮我)?|帮我)?(?:在)?(?:查找|查|查询|搜索|找|看看)[^，,；;。？?]{1,96}[。？?]?$")


class ReadPlanner(Planner, Protocol):
    async def choose_read(self, request: str, available: Mapping[str, Any],
                          observations: Mapping[str, Any]) -> ReadDecision: ...


class AdaptivePlanner:
    def __init__(self, rules: RuleBasedPlanner, model: ReadPlanner | None):
        self.rules = rules
        self.model = model

    async def plan(self, user_request: str, slots: Mapping[str, object]) -> AgentPlan:
        text = user_request.strip()
        identifier = explicit_product_id(text, slots)
        instructions = unquoted(text)
        content = content_requested(text)
        conditional = bool(_CONDITIONAL.search(instructions) or _EMPTY_ALTERNATIVE.search(instructions))
        # A labelled identifier is authoritative. Descriptive words and IDs are never interchangeable.
        if identifier and not conditional and not content and not any(term in text for term in RAG_INTENT_TERMS):
            if creator_count_requested(text) or any(term in text.casefold() for term in DAILY_TERMS):
                return await self.rules.plan(text, slots)
            creators = any(term in text for term in CREATOR_QUERY_TERMS)
            trend = wants_trend(text)
            if not creators and not trend:
                if any(term in text.casefold() for term in HISTORY_TERMS):
                    return await self.rules.plan(text, slots)
                return AgentPlan(summary="直接读取明确编号的商品事实。", queries=[], product_detail_id=identifier,
                                 create_content=False, content_type="", source="RULES")
            if len(request_regions(text)) <= 1:
                reads = []
                if trend:
                    reads.append(ProductQuery(tool_kind="product_trend", product_id=identifier, trend_days=requested_window(text) or 30))
                if creators:
                    reads.append(ProductQuery(tool_kind="product_creators", product_id=identifier, creator_limit=20))
                return AgentPlan(summary="按明确编号读取商品关联数据。", queries=reads,
                                 create_content=False, content_type="", source="RULES")
        branch = _EMPTY_ALTERNATIVE.search(instructions)
        if branch and not content:
            if identifier:
                raise PlanningClarification("请先按条件查询，再从实际执行的市场中选择商品。", "product_id")
            parts = [text[:branch.start()], text[branch.end():]]
            if len(parts) == 2 and all(parts):
                primary_markets, fallback_markets = (request_regions(part) for part in parts)
                region = canonical_region(slots["region"]) if slots.get("region") else None
                if region and primary_markets and region not in primary_markets + fallback_markets:
                    raise PlanningClarification("指定市场不在首选或备选条件中，请核对市场。", "region")
                secondary = bool(region and region in fallback_markets and region not in primary_markets and primary_markets)
                first = await self.rules.plan(parts[0], {} if secondary else slots)
                if len(first.queries) == 1 and first.queries[0].tool_kind == "product_search":
                    primary = first.queries[0]
                    other = dict(slots) if secondary else {}
                    if not fallback_markets:
                        other["region"] = primary.region
                    inherit = re.search(r"(?:沿用|保持|同样的?)(?:原)?(?:限价|单价上限)", unquoted(parts[1]))
                    unlimited = re.search(r"不限价|不设(?:单价)?上限", unquoted(parts[1]))
                    clause = parts[1]
                    if marker := inherit or unlimited:
                        clause = clause[:marker.start()] + clause[marker.end():]
                    second = await self.rules.plan(clause.strip() or "商品", other)
                    if len(second.queries) == 1 and second.queries[0].tool_kind == "product_search":
                        fallback = second.queries[0]
                        if self.rules.max_queries < 2:
                            raise PlanningClarification("当前查询上限不足以执行两个条件分支，请缩小范围。")
                        if not primary.keyword and not primary.category:
                            raise PlanningClarification("请明确首选商品检索词或类目。", "product")
                        if ((unlimited and (inherit or fallback.max_price is not None))
                                or inherit and (primary.max_price is None or fallback.region != primary.region
                                                or fallback.max_price is not None and fallback.max_price != primary.max_price
                                                or fallback.currency and fallback.currency != primary.currency)):
                            raise PlanningClarification("备用分支的限价要求不一致，请明确金额和币种或注明不限价。")
                        if primary.max_price is not None and fallback.max_price is None and not unlimited:
                            if not inherit:
                                raise PlanningClarification("请明确备用市场的限价和币种，或注明不限价。")
                            fallback = fallback.model_copy(update={"max_price": primary.max_price, "currency": primary.currency})
                        if not fallback.keyword and not fallback.category:
                            fallback = fallback.model_copy(update={"keyword": primary.keyword, "category": primary.category})
                        return AgentPlan(summary="首个查询没有合格结果时再查询指定备选项。",
                                         queries=[primary.model_copy(update={"query_id": "primary"}),
                                                  fallback.model_copy(update={"query_id": "alternative", "depends_on": ["primary"]})],
                                         create_content=False, content_type="", source="RULES")
            raise PlanningClarification("请分别说明首选和备用市场的商品及条件。")
        if not self.model and conditional and not content and (_HAS_MATCH.search(text) or _GROWTH.search(text)):
            initial = re.split(r"[,，;；]?\s*(?:如果|若)", text, maxsplit=1)[0].strip()
            if initial:
                suffix = ""
                if _GROWTH.search(text) or wants_trend(text):
                    days = requested_window(text)
                    suffix = f"近{days}天走势" if days and not requested_window(initial) else "的走势"
                if any(t in text for t in CREATOR_QUERY_TERMS):
                    suffix += "关联达人"
                return await self.rules.plan(initial + suffix, slots)
        if not self.model or not conditional and (
            identifier or len(request_regions(text)) > 1 or wants_trend(text)
            or any(term in instructions for term in CREATOR_QUERY_TERMS)
        ):
            return await self.rules.plan(text, slots)
        simple = not conditional and not content and len(request_regions(text)) <= 1 and (
            "商品榜单" in text or _SIMPLE_SEARCH.fullmatch(text)
            or any(term in text.casefold() for term in RAG_INTENT_TERMS))
        if simple:
            local = await self.rules.plan(text, slots)
            if local.analysis_question and not local.create_content:
                return local
            if (not local.analysis_question and not local.create_content
                    and len(local.queries) + int(bool(local.knowledge_query)) == 1
                    and not any(marker in text for marker in ("同类", "对比", "比较", "再查", "且", "以及", "分别"))):
                return local
        return await self.model.plan(text, slots)


def needs_candidates(queries: list[dict[str, Any]], request: str, create_content: bool) -> bool:
    return (create_content or len(queries) > 1
            or bool(re.search(r"选品|挑选|对比|比较|推荐|同款|同类|达人覆盖|增速|增长率|涨幅", unquoted(request))))


def execution_route(plan: AgentPlan, request: str) -> dict[str, str]:
    request = unquoted(request)
    if plan.queries and (_CONDITIONAL.search(request) or _EMPTY_ALTERNATIVE.search(request)):
        return {"mode": "REACT", "reason": "后续只读查询取决于实际观测，每次只选择一个已校验的动作。"}
    if plan.queries and all(q.product_id and q.region for q in plan.queries):
        return {"mode": "DAG", "reason": "先核对指定市场的商品资格，再按同一编号查询关联事实。"}
    if plan.product_daily_id:
        return {"mode": "DAG", "reason": "先核对商品来源，再读取该来源的日统计。"}
    if len(plan.queries) > 1 or plan.queries and plan.knowledge_query:
        reason = "按已知依赖分层执行，同层并行。" if any(q.depends_on for q in plan.queries) else "独立查询可并行或批量读取。"
        return {"mode": "DAG", "reason": reason}
    if plan.product_detail_id or plan.product_history_id:
        return {"mode": "DIRECT", "reason": "编号和所需事实明确，直接查询原商品。"}
    return {"mode": "DIRECT", "reason": "单一只读目标，直接调用对应工具。"}


def observation(result: Mapping[str, Any]) -> dict[str, Any]:
    if result.get("_kind") == "product_trend":
        summary = result.get("summary") or {}
        return {"kind": "trend", "salesGrowthRate": summary.get("salesGrowthRate"),
                "validPoints": (summary.get("salesWindow") or {}).get("validPoints"),
                "priceChangeRate": summary.get("priceChangeRate"),
                "priceValidPoints": (summary.get("priceWindow") or {}).get("validPoints")}
    if result.get("_kind") == "product_creators":
        return {"kind": "creators", "displayed": len(result.get("creators") or [])}
    market = result.get("market") or {}
    products = result.get("products", result.get("data", []))
    if isinstance(products, Mapping):
        products = products.get("products", [])
    # No free-form product copy, retrieval passages or credentials enter a decision prompt.
    return {"kind": "catalog", "matches": len(products), "truncated": market.get("truncated", False),
            "uncertain": any(item.get("missing") and "FAIL" not in item.get("checks", {}).values()
                             for item in market.get("candidates", [])),
            "facts": [{"price": item.get("price"), "currency": item.get("currency"),
                       "sales7d": (item.get("metrics") or {}).get("sales7d")} for item in products[:5]]}


async def next_read(planner: Planner, request: str, source: str, available: Mapping[str, Any],
                    completed: Mapping[str, Mapping[str, Any]]) -> ReadDecision:
    if not completed:
        return ReadDecision(action="read", query_id=next(iter(available)), reason="先获取判断条件所需的观测。")
    observed = {name: observation(data) for name, data in completed.items()}
    first = next(iter(observed.values()))
    if "alternative" in available and _EMPTY_ALTERNATIVE.search(request):
        if first.get("matches"):
            return ReadDecision(action="finish", reason="已有合格结果，无需执行备用检索。")
        if first.get("truncated") or first.get("uncertain"):
            return ReadDecision(action="clarify", reason="检索被截断或证据不全，无法判断是否为空。")
        return ReadDecision(action="read", query_id="alternative", reason="首选查询没有合格结果，按原请求查询备选项。")
    if source == "MODEL_GATEWAY" and isinstance(planner, AdaptivePlanner) and planner.model:
        choice = await planner.model.choose_read(request, available, observed)
        if choice.action == "read" and choice.query_id not in available:
            raise ValueError("READ_ACTION_NOT_ALLOWED")
        return choice
    if growth := _GROWTH.search(request):
        trend = next((row for row in observed.values() if row["kind"] == "trend"), None)
        if not trend:
            for name, query in available.items():
                if query.get("tool_kind") == "product_trend":
                    return ReadDecision(action="read", query_id=name, reason="先核对走势是否满足继续查询的条件。")
        else:
            price = any(term in growth[0] for term in ("价格", "单价", "售价"))
            if price and "销量" in growth[0]:
                return ReadDecision(action="clarify", reason="请明确按价格还是销量判断增长。")
            label = "价格" if price else "销量"
            rate = trend["priceChangeRate" if price else "salesGrowthRate"]
            points = trend["priceValidPoints" if price else "validPoints"]
            if type(rate) in (int, float) and math.isfinite(rate) and type(points) is int and points >= 2:
                if rate <= 0:
                    return ReadDecision(action="finish", reason=f"已观测的{label}没有增长，不执行条件分支。")
                return ReadDecision(action="read", query_id=next(iter(available)), reason=f"有{label}增长证据，继续读取指定数据。")
    elif _HAS_MATCH.search(request) and first.get("kind") == "catalog":
        if first["matches"]:
            return ReadDecision(action="read", query_id=next(iter(available)), reason="已有合格候选，继续受约束的关联查询。")
        if not first["truncated"] and not first["uncertain"]:
            return ReadDecision(action="finish", reason="没有匹配结果，不继续关联查询。")
    return ReadDecision(action="clarify", reason="无法可靠判断后续查询的触发条件，请明确所需事实与判断口径。")
