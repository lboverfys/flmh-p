from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from flmh_agent.config import Settings
from flmh_agent.application.read_execution import ReadBudget, ReadFailure, failure_kind, repair_binding
from flmh_agent.domain.content import (
    RULE_VERSION, ContentBusinessError, bind_brief, build_content_request, fact_reference, matches_text_task, traceable,
)
from flmh_agent.domain.media_production import MediaOptions, MediaProductionRequest, matches_media_run, media_status, summarize_media, without_media_fields
from flmh_agent.domain.models import AgentPlan, AgentState, ContentBrief, ProductQuery, ReadDecision
from flmh_agent.domain.routing import execution_route, needs_candidates, next_read
from flmh_agent.domain.planning import (
    CREATOR_COUNT_TERMS, PlanningClarification, conflicting_fields, creative_requirements, explicit_product_id,
    language_directives, money_fields, requested_window,
)
from flmh_agent.domain.regions import request_regions
from flmh_agent.domain.product_trend import compare_product_snapshots
from flmh_agent.domain.selection import binding_issue, search_term
from flmh_agent.domain.market import RULE_VERSION as SELECTION_RULE, candidate_group, complete_choice, market_decision, required_metrics, same_choice
from flmh_agent.domain.slots import (
    INVALIDATION_ORDER, SLOT_NAMES, SLOT_DEPENDENCIES,
    default_language_for_region, invalidated_conclusions, normalize_slots, slot_changes,
)
from flmh_agent.ports.workflow import BiQueryPort, KnowledgeQueryPort, PlannerPort, ProductContentPort


def build_workflow(
    *,
    planner: PlannerPort,
    tools: ProductContentPort,
    bi_query: BiQueryPort | None = None,
    bi_principal: str = "",
    knowledge_query: KnowledgeQueryPort | None = None,
    checkpointer: Any | None = None,
    settings: Settings | None = None,
    recover_submission: bool = False,
):
    graph = StateGraph(AgentState)

    async def plan_request(state: AgentState) -> dict[str, Any]:
        try:
            return await resolve_plan(state)
        except PlanningClarification as clarification:
            overrides = {**state.get("slot_overrides", {}), **state.get("slot_updates", {})}
            return {**stale_facts(), "slot_values": normalize_slots(overrides), "slot_overrides": overrides,
                    "plan": {}, "slot_updates": {}, "required_slots": clarification.fields,
                    "effective_requirements": "", "summary": "", "business_code": "",
                    "error": str(clarification), "query_failures": {}, "configuration_todos": [],
                    "read_incomplete": False, "quote": {}, "budget_ok": False, "confirmation_request": {}}

    async def resolve_plan(state: AgentState) -> dict[str, Any]:
        state = upgrade_slot_checkpoint(state)
        previous_plan = state.get("plan", {})
        previous_queries = previous_plan.get("queries", [])
        _, previous_local_prices = _query_price_limits(previous_queries)
        updates = state.get("slot_updates", {})
        prior_overrides = state.get("slot_overrides", {})
        overrides = {**prior_overrides, **updates}
        normalized = normalize_slots(overrides)
        request_changed = state.get("last_user_request", state["user_request"]) != state["user_request"]
        # Preserve query IDs, edges and untouched markets for structured edits.
        keep_plan = bool(previous_plan and not request_changed and (
            previous_queries or not {"product", "product_id"}.intersection(updates)
            or any(previous_plan.get(k) for k in ("product_detail_id", "product_history_id", "product_daily_id"))
        ))
        media_context = state.get("media_revision_context")
        if media_context:
            plan = AgentPlan.model_validate({
                **media_context["plan"], "summary": "基于明确修订字段重新规划媒体生产；本次字段合并使用本地规则，未调用模型。",
                "media_options": media_context["updates"], "budget_currency": media_context["budget_currency"], "source": "RULES",
            })
        elif state.get("handoff_options") and not previous_plan:
            plan = AgentPlan(summary="沿用成稿商品和转交参数，报价后等待确认。",
                             queries=[ProductQuery(region=normalized["region"])],
                             create_content=True, content_type="product_media", source="RULES",
                             media_options=state["handoff_options"])
        elif keep_plan:
            plan = AgentPlan.model_validate(previous_plan)
        else:
            plan = await planner.plan(state["user_request"], {k: v for k, v in overrides.items() if k != "region" or v})
        conflicts = set(state.get("input_conflicts", []))
        if not state.get("last_user_request") and not state.get("handoff_options"):
            conflicts.update(conflicting_fields(state["user_request"], updates, plan.create_content))
        direct_id = plan.product_detail_id or plan.product_history_id or plan.product_daily_id
        only_ids = bool(plan.queries) and all(query.product_id for query in plan.queries)
        supplied_id = explicit_product_id(state["user_request"], overrides)
        if supplied_id and (direct_id or plan.queries):
            regions = request_regions(without_media_fields(state["user_request"]))
            if len(regions) == 1:
                overrides.setdefault("region", regions[0])
            if not only_ids and plan.queries:
                overrides["product_id"] = supplied_id
            normalized = normalize_slots(overrides)
        explicit = {key: normalized[key] for key in overrides}
        clear_caps = all(key in updates and updates[key] is None for key in ("product_max_price", "product_currency"))
        choice = state.get("market_choice") or {}
        plan = _bind_plan_slots(plan, explicit, currency=state.get("budget_currency_override"), clear_caps=clear_caps,
                                selected_query=choice.get("query", {}).get("query_id"),
                                previous_region=state.get("slot_values", {}).get("region"))
        _validate_plan_content(plan)
        if plan.queries:
            requested_window(state["user_request"])
        route = execution_route(plan, state["user_request"])
        effective = dict(overrides)
        # Candidate defaults are scoped to this selection and must not become permanent overrides.
        if (complete_choice(choice) and choice.get("productId") == effective.get("product_id")
                and choice.get("region") == effective.get("region")):
            effective.setdefault("product", choice["query"].get("keyword"))
            if (state.get("candidate_source") or request_changed) and not any(
                query.max_price is not None for query in plan.queries if query.region == choice["region"]
            ):
                effective.setdefault("product_max_price", choice.get("appliedLimit", choice["query"].get("max_price")))
                effective.setdefault("product_currency", choice.get("appliedCurrency", choice["query"].get("currency")))
                plan = plan.model_copy(update={"queries": [
                    query.model_copy(update={"max_price": effective["product_max_price"], "currency": effective["product_currency"]})
                    if query.tool_kind == "product_search" and query.region == choice["region"] else query
                    for query in plan.queries
                ]})
        bound_queries = [query.model_dump() for query in plan.queries]
        if direct_id or only_ids:
            # A direct ID lookup has no catalog filter from which to recover an explicit unit-price cap.
            amounts = money_fields(state["user_request"], plan.create_content)
            effective.setdefault("product_max_price", amounts.get("product_max_price"))
            effective.setdefault("product_currency", amounts.get("product_currency"))
            if not plan.create_content:
                effective.setdefault("region", None)
        if only_ids:
            identifiers = {query.product_id for query in plan.queries}
            if len(identifiers) == 1:
                effective.setdefault("product_id", next(iter(identifiers)))
        if plan.queries:
            first_region = next((query.region for query in plan.queries if query.region), None)
            first_keyword = next((query.keyword for query in plan.queries if query.keyword
                                  and (not effective.get("region") or query.region == effective["region"])), None)
            if first_region is not None:
                effective.setdefault("region", first_region)
            if first_keyword is not None:
                effective.setdefault("product", first_keyword)
        if plan.product_history_id is not None:
            effective.setdefault("product_id", plan.product_history_id)
        if plan.product_detail_id is not None:
            effective.setdefault("product_id", plan.product_detail_id)
        if plan.product_daily_id is not None:
            effective.setdefault("product_id", plan.product_daily_id)
        effective.setdefault("budget_max", plan.budget_max)
        effective.setdefault("budget_currency", plan.budget_currency)
        effective.setdefault("target_language", plan.target_language)
        price, local_prices = _query_price_limits(bound_queries)
        filters = _active_searches(bound_queries, effective.get("region") if effective.get("product_id") else None, choice)
        units = {q.get("currency") for q in filters}
        if effective.get("product_id") and local_prices:
            branch = [q["max_price"] for q in filters if q.get("max_price") is not None]
            if branch and len(units) > 1:
                conflicts.add("product_currency")
            price = min(branch) if branch and len(units) == 1 else None
        effective.setdefault("product_max_price", price)
        effective.setdefault("product_currency", next(iter(units)) if len(units) == 1 else None)
        for field in conflicts:
            effective[field] = None
        slots, changed = slot_changes(state.get("slot_values"), normalize_slots(effective))
        requirements = ""
        if plan.create_content:
            source = state.get("creative_request", state["user_request"])
            if plan.content_type == "product_media":
                source = without_media_fields(source)
            language = content_language(slots)
            requirements = creative_requirements(source, language, slots)
            if plan.knowledge_query:
                # The original query can contain an obsolete product, language or price instruction.
                if len(requirements) > 4000:
                    raise PlanningClarification("请缩短创作要求后再检索规则。")
                plan = plan.model_copy(update={"knowledge_query": requirements or "商品营销合规"})
            if state.get("creative_request", state["user_request"]) != state["user_request"] or "target_language" in updates:
                plan = plan.model_copy(update={"summary": "沿用当前查询关系，按已修订的商品和创作要求核对。"})
        for index, key in enumerate(("product_max_price", "product_currency")):
            if ({q: values[index] for q, values in local_prices.items()}
                    != {q: values[index] for q, values in previous_local_prices.items()}):
                changed.add(key)
        versions = {name: state.get("slot_versions", {}).get(name, 0) + int(name in changed) for name in SLOT_NAMES}
        invalidated = set(invalidated_conclusions(changed))
        if previous_plan and [ProductQuery.model_validate(q).model_dump() for q in previous_queries] != bound_queries:
            invalidated.update(invalidated_conclusions({"product_id"}))
        if state.get("slot_overrides", {}).get("product") != overrides.get("product"):
            invalidated.update(("selected_product", "content_brief"))
        creative_changed = requirements != state.get("effective_requirements", "")
        if request_changed or creative_changed:
            invalidated.update(("knowledge_result", "rule_cache", "content_brief"))
        if state.get("quote") or request_changed or creative_changed or media_context:
            invalidated.update(invalidated_conclusions({"budget_max"}))
        previous_request = state.get("last_user_request", state["user_request"])
        for name in ("product_history", "product_detail", "product_daily"):
            if previous_plan.get(name + "_id") != getattr(plan, name + "_id"):
                invalidated.add(name)
        if _creator_count_request(previous_request) != _creator_count_request(state["user_request"]):
            invalidated.add("product_history")
        slot_input = {**slots, "query_prices": local_prices} if local_prices else slots
        result = {
            "slot_values": slots,
            "slot_overrides": overrides,
            "slot_updates": {},
            "input_conflicts": sorted(conflicts),
            "slot_versions": versions,
            "invalidated": [name for name in INVALIDATION_ORDER if name in invalidated],
            "slot_version": int(state.get("slot_version", 0)) + int(bool(changed)),
            "slot_snapshot": _fingerprint(slot_input),
            "effective_requirements": requirements,
            "input_snapshot": _fingerprint({"request": state["user_request"], "slots": slot_input, "creative": requirements}),
            "last_user_request": state["user_request"],
            "plan": plan.model_dump(mode="json"),
            "execution_route": route,
            "read_decisions": [],
            "quote": {},
            "budget_ok": False,
            "confirmation": {},
            "confirmation_request": {},
            "confirmed_quote": {},
            "content_task": {},
            "task_status": {},
            "media_request": {},
            "media_run": {},
            "media_status": {},
            "idempotency_key": "",
            "error": "",
            "summary": "",
            "bi_result": {},
            "required_slots": [],
            "business_code": "",
            "decision_facts": {},
            "market_decision": state.get("market_decision", {}) if state.get("candidate_source") or (
                state.get("market_choices") and "product_results" not in invalidated) else {},
            "query_failures": {},
            "query_repairs": {},
            "query_outcomes": {} if "product_results" in invalidated else {
                name: code for name, code in state.get("query_outcomes", {}).items()
                if code in {"SUCCEEDED", "EMPTY"} and name != "knowledge"
            },
            "read_budget": {},
            "read_incomplete": False,
            "decision_cache": {} if request_changed or "product_results" in invalidated else state.get("decision_cache", {}),
            "reused_queries": [],
            "knowledge_result": state.get("knowledge_result", {}) if plan.knowledge_query and "knowledge_result" not in invalidated else {},
            "knowledge_cache_key": state.get("knowledge_cache_key", "") if plan.knowledge_query and "knowledge_result" not in invalidated else "",
            "content_input_snapshot": "" if "content_brief" in invalidated else state.get("content_input_snapshot", ""),
            "rule_cache": state.get("rule_cache", {}) if plan.content_type == "product_script" and "content_brief" not in invalidated else {},
            "configuration_todos": [],
            "conclusion_dependencies": {name: snapshot for name, snapshot in state.get("conclusion_dependencies", {}).items()
                                        if name not in invalidated},
        }
        for name in ("product_results", "selected_product", "content_brief"):
            if name not in state or name in invalidated or not plan.queries or name == "content_brief" and not plan.create_content:
                result[name] = [] if name == "product_results" else {}
        if "product_results" in invalidated or not plan.queries:
            result["product_trends"] = {}
            result["product_creators"] = {}
            result["execution_batches"] = []
            result["product_results_snapshot"] = ""
            result["data_versions"] = {}
        if state.get("candidate_source") and (
            not plan.create_content or plan.content_type != "product_script" or not choice
            or len({q.region for q in plan.queries if q.region}) != 1
        ):
            result.update(required_slots=["user_request"], error="请为已选市场和商品填写脚本需求。")
        elif conflicts:
            fields = {"product_currency": "商品限价币种", "product_max_price": "商品限价", "region": "商品市场",
                      "product_id": "商品编号", "budget_max": "创作预算", "budget_currency": "创作预算币种",
                      "target_language": "目标语种"}
            result.update(required_slots=sorted(conflicts),
                          error="条件冲突或缺少可靠依据，请明确" + "、".join(fields.get(k, k) for k in sorted(conflicts)) + "。尚未报价。")
        elif any(q.tool_kind == "product_search" and not (q.keyword or q.category or q.category_from_query)
                 and not (slots["product_id"] and q.region == slots["region"]) for q in plan.queries) and (
            plan.create_content or len(plan.queries) > 1
        ):
            result.update(required_slots=["product"], error="请为每个市场补充商品关键词、类目或明确的商品编号。")
        elif any(q.max_price is not None and not q.currency for q in plan.queries) or (
            slots["product_max_price"] is not None and not slots["product_currency"] and (direct_id or only_ids)
        ):
            result.update(required_slots=["product_currency"], error="请明确每个商品单价上限的币种，不能按商品币种猜测。尚未报价。")
        elif (plan.queries or direct_id) and "region" in explicit and not explicit["region"]:
            result.update(required_slots=["region"], error="已清空目标市场，请指定新市场后再查询。")
        elif (direct_id or plan.queries and all(q.product_id for q in plan.queries)) and (
            "product_id" in explicit and not explicit["product_id"]
        ):
            result.update(required_slots=["product_id"], error="已清空原商品编号，请补充要查询的商品编号。")
        for name in ("product_history", "product_detail", "product_daily"):
            if name in invalidated or not getattr(plan, name + "_id"):
                result[name] = {}
        return result

    def read_budget(state: AgentState) -> ReadBudget:
        options = settings or Settings()
        return ReadBudget(options.agent_max_queries_per_plan, options.request_timeout_seconds, state.get("read_budget", {}))

    def read_result(result: dict[str, Any], budget: ReadBudget) -> dict[str, Any]:
        spent = budget.snapshot()
        failures = result.get("query_failures", {})
        if failures:
            incomplete = (not spent["remainingMs"] or spent["calls"] >= spent["maxCalls"]
                          or spent["reads"] >= spent["maxQueries"]
                          or any(failure_kind(code) in {"LIMIT_REACHED", "INVALID_DECISION"} for code in failures.values()))
            result["read_incomplete"] = incomplete
            result["error"] = ("查询未完成，已到时间、调用或规划边界，请缩小范围后重新发起。"
                               if incomplete else "部分只读查询失败，已保留成功结果，可重试失败分支。")
            result["error"] += " 未完成节点 " + "、".join(failures)
            result["selected_product"] = {}
            result["market_decision"] = {}
            result["decision_facts"] = {}
            result["content_brief"] = {}
            if "knowledge" in failures or "content_rules" in failures:
                result.update(knowledge_result={}, knowledge_cache_key="", rule_cache={})
        return {**result, "read_budget": spent}

    async def guarded(name: str, operation: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        try:
            return await operation()
        except ReadFailure as failure:
            return {"query_failures": {name: str(failure)}, "query_outcomes": {name: failure_kind(str(failure))}}

    def direct_node(name: str, operation: Callable[[AgentState, ReadBudget], Awaitable[dict[str, Any]]]):
        async def read(state: AgentState) -> dict[str, Any]:
            budget = read_budget(state)
            result = await guarded(name, lambda: operation(state, budget))
            if result.get("query_failures") and name in {"product_history", "product_detail", "product_daily"}:
                result[name] = {}
                result["conclusion_dependencies"] = {k: v for k, v in state.get("conclusion_dependencies", {}).items()
                                                     if k != name}
            return read_result(result, budget)
        return read

    async def run_bi_query(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        if bi_query is None or not bi_principal:
            return {"configuration_todos": ["BI_DATABASE_URI", "SQL_PERMISSIONS"], "error": "缺少授权的只读分析配置。"}
        result = await budget.run(lambda: bi_query.query(state["plan"]["analysis_question"], bi_principal), kind="bi")
        return {"bi_result": dict(result), "query_outcomes": {"bi": "SUCCEEDED" if result.get("rows") else "EMPTY"}}

    def missing_product(name: str) -> dict[str, Any]:
        return {"required_slots": ["product_id"], "error": "指定商品不存在、编号不符或来源缺失，请重新选择商品。",
                "query_outcomes": {name: "MISSING_BINDING"}, name: {}}

    def direct_qualification(state: AgentState, product: Mapping[str, Any], name: str) -> dict[str, Any] | None:
        slots = state["slot_values"]
        if (not state.get("slot_overrides", {}).get("region") and slots.get("product_max_price") is None
                and not slots.get("product_currency")):
            return None
        if not state.get("slot_overrides", {}).get("region"):
            return {"required_slots": ["region"], "error": "请指定商品市场再核对商品限价。", name: {}}
        if slots.get("product_max_price") is not None and not slots.get("product_currency"):
            return {"required_slots": ["product_currency"], "error": "请指定商品单价的币种。", name: {}}
        if issue := binding_issue(product, slots):
            return {**missing_product(name), "required_slots": issue[1], "error": f"{issue[0]}，请核对条件或重新选择商品。"}
        return None

    async def read_product_history(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        product = state["plan"]["product_history_id"]
        counts = _creator_count_request(state["user_request"])
        versions = await budget.run(tools.product_versions, kind="metadata")
        if type(versions.get("catalog")) is not int or versions["catalog"] < 0:
            raise ReadFailure("TOOL_RESPONSE_INVALID:versions")
        dependencies = _dependencies(state, "product_history")
        key = _fingerprint({"historyProductId": product, "creatorCounts": counts, "catalog": versions["catalog"],
                            "filters": dependencies["product_history"], "selection_rule": SELECTION_RULE})
        if state.get("product_history") and state.get("binding_cache", {}).get("key") == key:
            return {"reused_queries": ["product_history"], "conclusion_dependencies": dependencies}
        fetch = tools.get_creator_observations if counts else tools.get_product_history
        history = dict(await budget.run(lambda: fetch(product)))
        if not isinstance(history.get("product"), Mapping) or history["product"].get("id") != product:
            return missing_product("product_history")
        if problem := direct_qualification(state, history["product"], "product_history"):
            return problem
        if not isinstance(history.get("metrics"), list) or any(not isinstance(row, Mapping) for row in history["metrics"]):
            raise ReadFailure("TOOL_RESPONSE_INVALID:history")
        return {"product_history": history, "query_outcomes": {"product_history": "SUCCEEDED" if history["metrics"] else "EMPTY"},
                "binding_cache": {"key": key}, "conclusion_dependencies": dependencies}

    async def read_product_detail(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        product_id = state["plan"]["product_detail_id"]
        detail = dict(await budget.run(lambda: tools.get_product_detail(product_id)))
        if not isinstance(detail.get("product"), Mapping) or detail["product"].get("id") != product_id:
            return missing_product("product_detail")
        if problem := direct_qualification(state, detail["product"], "product_detail"):
            return problem
        return {"product_detail": detail, "query_outcomes": {"product_detail": "SUCCEEDED"},
                "conclusion_dependencies": _dependencies(state, "product_detail")}

    async def read_product_daily(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        product_id = state["plan"]["product_daily_id"]
        versions = await budget.run(tools.product_versions, kind="metadata")
        if type(versions.get("catalog")) is not int or versions["catalog"] < 0:
            raise ReadFailure("TOOL_RESPONSE_INVALID:versions")
        key = _fingerprint({"selection_rule": SELECTION_RULE, "dailyProductId": product_id, "catalog": versions["catalog"],
                            "filters": _dependencies(state, "product_daily")["product_daily"]})
        saved = state.get("binding_cache", {})
        if saved.get("key") == key:
            product = saved["product"]
        else:
            detail = await budget.run(lambda: tools.get_product_detail(product_id), kind="metadata")
            product = detail.get("product")
        if not isinstance(product, Mapping):
            return missing_product("product_daily")
        source = product.get("source")
        if product.get("id") != product_id or not isinstance(source, str) or not source.strip():
            return missing_product("product_daily")
        if problem := direct_qualification(state, product, "product_daily"):
            return problem
        cache = {"key": key, "product": product}
        try:
            result = dict(await budget.run(lambda: tools.get_product_daily(product_id, source)))
            if not isinstance(result.get("items"), list) or any(
                not isinstance(item, Mapping) or item.get("productId") != product_id
                or item.get("source") != source or item.get("region") != product.get("region")
                for item in result["items"]
            ):
                raise ReadFailure("TOOL_RESPONSE_INVALID:daily")
        except ReadFailure as failure:
            return {"binding_cache": cache, "query_failures": {"product_daily": str(failure)},
                    "query_outcomes": {"product_detail": "SUCCEEDED", "product_daily": failure_kind(str(failure))}}
        return {"product_daily": {**result, "productId": product_id, "source": source}, "binding_cache": cache,
                "query_outcomes": {"product_detail": "SUCCEEDED", "product_daily": "SUCCEEDED" if result["items"] else "EMPTY"},
                "conclusion_dependencies": _dependencies(state, "product_daily")}

    async def retrieve_knowledge(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        if knowledge_query is None:
            return {"error": "知识库适配尚未配置；未生成检索结果。", "configuration_todos": [
                "BGE_M3_URL", "BGE_M3_MODEL", "BGE_M3_DIMENSION", "BGE_RERANKER_URL", "BGE_RERANKER_MODEL", "ELASTICSEARCH_URL", "ELASTICSEARCH_INDEX"
            ]}
        query = state["plan"]["knowledge_query"]
        if state["plan"]["create_content"]:
            slots = state["slot_values"]
            query = f"{slots['region']} {slots.get('product') or slots.get('product_id') or ''} 目标语种 {content_language(slots)} {query}"
        loaded = await load_evidence(state, query, state.get("knowledge_cache_key"), state.get("knowledge_result"), budget)
        return {"knowledge_result": loaded["result"], "knowledge_cache_key": loaded["key"],
                "query_outcomes": {"knowledge": "SUCCEEDED" if loaded["result"]["chunks"] else "EMPTY"}}

    async def load_evidence(state: AgentState, query: str, previous_key: str | None,
                            previous: Mapping[str, Any] | None, budget: ReadBudget) -> dict[str, Any]:
        slots = state["slot_values"]
        read_version = getattr(knowledge_query, "active_corpus_version", None)
        version = (await budget.run(read_version, kind="corpus") if read_version
                   else getattr(knowledge_query, "corpus_version", "") or (settings.rag_corpus_version if settings else ""))
        key = _fingerprint({"query": query, "corpus_version": version, "rule": RULE_VERSION,
                            "deps": {k: slots.get(k) for k in ("product_id", "product", "region", "target_language")}})
        if version and key == previous_key and previous:
            return {"key": key, "result": dict(previous)}
        result = dict(await budget.run(lambda: knowledge_query.retrieve(query), kind="evidence"))
        if read_version and await budget.run(read_version, kind="corpus") != version:
            raise ReadFailure("CORPUS_VERSION_CHANGED")
        if not isinstance(result.get("chunks"), list):
            raise ReadFailure("TOOL_RESPONSE_INVALID:knowledge")
        return {"result": {**result, "corpusVersion": version or None}, "key": key if version else ""}

    async def search_products(state: AgentState) -> dict[str, Any]:
        budget = read_budget(state)
        products = guarded("products", lambda: query_products(state, budget))
        if not state["plan"].get("knowledge_query") or state.get("creative_confirmation"):
            return read_result(await products, budget)
        # These reads are independent. Only the content brief combines product facts with rule evidence.
        knowledge = guarded("knowledge", lambda: retrieve_knowledge(state, budget))
        parts = await asyncio.gather(products, knowledge, return_exceptions=True)
        for part in parts:
            if isinstance(part, BaseException):
                raise part
        result, evidence = parts
        merged = {**result, **evidence}
        for key in ("query_outcomes", "query_failures"):
            merged[key] = {**result.get(key, {}), **evidence.get(key, {})}
        return read_result(merged, budget)

    async def query_products(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        queries = [dict(query) for query in state["plan"]["queries"]]
        budget.validate_graph(queries)
        slots = state["slot_values"]
        product_id = slots.get("product_id")
        if (product_id and not state.get("slot_overrides", {}).get("region") and not state["plan"]["create_content"]
                and slots.get("product_max_price") is None and not slots.get("product_currency")
                and all(q.get("product_id") == product_id for q in queries)):
            # An ID-only historical read does not implicitly bind the default market.
            product_id = None
        adaptive = state.get("execution_route", {}).get("mode") == "REACT"
        choices = state.get("market_choices", {})
        active = state.get("market_choice") or {}
        if (state.get("candidate_source") and not active or any(not complete_choice(row) for row in choices.values()) or active and (
            not complete_choice(active) or choices.get(active["query"]["query_id"]) != active
            or active["productId"] != product_id or active["region"] != slots["region"]
        )):
            return {"required_slots": ["product_id"], "business_code": "CANDIDATE_REFRESH_REQUIRED",
                    "error": "缺少可核对的原选品记录，请刷新并重新选择。"}
        if adaptive and len(queries) < 2:
            return {"required_slots": ["user_request"], "error": "请明确条件所需的只读查询和命中后的动作。"}
        compare = needs_candidates(queries, state["user_request"], state["plan"]["create_content"])
        single_read = (len(queries) == 1 and not product_id and not choices and not state["plan"]["create_content"]
                       and not state["plan"].get("knowledge_query")
                       and (not compare or queries[0].get("tool_kind") == "product_ranking" or queries[0].get("product_id")))
        versions = {} if single_read else dict(await budget.run(tools.product_versions, kind="metadata"))
        if not single_read and any(type(versions.get(key)) is not int or versions[key] < 0 for key in ("catalog", "ranking")):
            raise ReadFailure("TOOL_RESPONSE_INVALID:versions")
        if any(q.get("tool_kind") in {"product_trend", "product_search"} for q in queries):
            versions["utcDate"] = datetime.now(timezone.utc).date().isoformat()
        days = requested_window(state["user_request"]) or next((q["trend_days"] for q in queries if q.get("trend_days")), 30)
        required = required_metrics(state["user_request"])
        snapshot = _fingerprint({"selection_rule": SELECTION_RULE, "queries": queries, "days": days, "condition": state["user_request"] if adaptive else None,
                                 "product_id": product_id, "versions": versions, "compare": compare, "required": required,
                                 "choices": {key: row.get("productId") for key, row in choices.items()},
                                 "region": slots.get("region"), "currency": slots.get("product_currency"),
                                 "limit": slots.get("product_max_price")})
        if (not single_read and not adaptive and state.get("product_results") and state.get("product_results_snapshot") == snapshot
                and not state.get("query_failures")):
            return {
                "data_versions": versions, "market_decision": market_decision(state["product_results"])
                if not product_id else state.get("market_decision", {}),
                "query_outcomes": {name: status for name, status in state.get("query_outcomes", {}).items()
                                   if status in {"EMPTY", "SUCCEEDED"}},
                "reused_queries": [query.get("query_id") or f"query-{index}" for index, query in enumerate(queries, 1)],
                "execution_batches": state.get("execution_batches") or [[query.get("query_id") or f"query-{index}" for index, query in enumerate(queries, 1)]],
            }
        bound = None
        binding_cache = {}

        async def verify_binding() -> dict[str, Any] | None:
            nonlocal bound, binding_cache
            if not state.get("slot_overrides", {}).get("region"):
                return {"required_slots": ["region"], "error": "请补充点选商品的目标市场后再查询。"}
            key = _fingerprint({"selection_rule": SELECTION_RULE, "product": product_id, "region": slots["region"],
                                "catalog": versions["catalog"],
                                "limit": slots.get("product_max_price"), "currency": slots.get("product_currency"),
                                "filters": [q for q in queries if q.get("region") == slots["region"] and q.get("tool_kind") == "product_search"]})
            saved = state.get("binding_cache", {})
            if key == saved.get("key"):
                bound = saved["product"]
            else:
                detail = await budget.run(lambda: tools.get_product_detail(product_id), kind="metadata")
                bound = detail.get("product")
            filters = _active_searches(queries, slots["region"], active)
            limits = [q["max_price"] for q in filters if q.get("max_price") is not None]
            if limits and any(q.get("currency") != slots.get("product_currency") for q in filters if q.get("max_price") is not None):
                return {"required_slots": ["product_currency"], "error": "所选市场限价币种不唯一，请核对对应查询。"}
            limit = min(limits) if limits else slots["product_max_price"]
            if limit is not None and not slots.get("product_currency"):
                return {"required_slots": ["product_currency"], "error": "请明确商品单价上限的币种，尚未报价。"}
            issue = binding_issue(bound, {**slots, "product_max_price": limit})
            categories = {q["category"] for q in filters if q.get("category")}
            if not issue and categories and categories != {bound.get("category")}:
                issue = "商品与指定类目不符", ["product_id"]
            if not issue and active and not same_choice(active, bound):
                issue = "商品事实与原选品依据不同，请刷新候选", ["product_id"]
            ranking = state.get("ranking_selection")
            if not issue and ranking and (
                ranking["productId"] != bound["id"] or any(ranking.get(field) != bound.get(field)
                    for field in ("title", "region", "source", "category", "price", "currency"))
            ):
                issue = "榜单点选时的商品或售价已变化，请重新核对榜单", ["product_id"]
            if issue:
                return {"selected_product": {}, "product_results": [], "product_results_snapshot": "", "binding_cache": {},
                        "query_outcomes": {"product_detail": "MISSING_BINDING"}, "required_slots": issue[1],
                        "error": f"{issue[0]}，请核对条件或重新选择商品。尚未报价。"}
            binding_cache = {"key": key, "product": bound}
            return None

        if product_id and not (adaptive and active):
            if issue := await verify_binding():
                return issue
        catalog_ids = {q.get("query_id") or f"query-{i}" for i, q in enumerate(queries, 1)
                       if q["tool_kind"] == "product_search"}
        reuse_origin = bool(state.get("candidate_source") or active and active["query"]["query_id"] not in catalog_ids)
        if reuse_origin and len(catalog_ids) == 1:
            choices = {next(iter(catalog_ids)): active}
            days = active["windowDays"]
        elif reuse_origin or choices.keys() - catalog_ids:
            return {"required_slots": ["product_id"], "error": "原市场的查询已改变，请重新选择商品。"}
        batches: list[list[str]] = []
        decisions: list[dict[str, str]] = []
        decision_cache = {}
        statuses: dict[str, str] = {}
        repairs = dict(state.get("query_repairs", {}))
        binding_failure = None

        async def decide(available: Mapping[str, Any], completed: Mapping[str, Any]) -> ReadDecision:
            nonlocal binding_failure
            key = _fingerprint({"request": state["user_request"], "available": available,
                                "completed": completed, "versions": versions})
            cached = state.get("decision_cache", {}).get(key)
            if cached:
                choice = ReadDecision.model_validate(cached)
            else:
                choice = await budget.run(lambda: next_read(
                    planner, state["user_request"], state["plan"]["source"], available, completed), kind="decision")
            # A saved alternative is still conditional. Check the selected ID only on entering its branch.
            if choice.action == "read" and active and choices.get(choice.query_id) == active:
                binding_failure = await verify_binding()
                if binding_failure:
                    return ReadDecision(action="clarify", reason=binding_failure["error"])
            decision_cache[key] = choice.model_dump(exclude_none=True)
            decisions.append(choice.model_dump(exclude_none=True))
            return choice

        raw_results, cache, reused, failures = await _layered_search(
            queries, tools, {} if single_read else state.get("query_cache", {}), budget=budget, repairs=repairs, statuses=statuses,
            batches_out=batches, bound=bound if not active else None, decide=decide if adaptive else None, selection={
                "versions": versions, "binding": binding_cache.get("key"), "compare": compare,
                "choices": choices, "required": required, "days": days})
        if binding_failure:
            return binding_failure
        catalog_results: list[dict[str, Any]] = []
        trends: dict[str, Any] = {}
        creators: dict[str, Any] = {}
        for item in raw_results:
            kind = item.get("_kind")
            if kind == "product_trend":
                cleaned = {k: v for k, v in item.items() if k != "_kind"}
                trends[str(cleaned.get("productId") or "default")] = cleaned
            elif kind == "product_creators":
                cleaned = {k: v for k, v in item.items() if k != "_kind"}
                creators[str(cleaned.get("productId") or "default")] = cleaned
            else:
                catalog_results.append(item)
        if active and not failures and not any(row.get("chosen") and product.get("id") == product_id
                                               for row in catalog_results for product in _extract_products(row)):
            return {"required_slots": ["product_id"], "error": "所选商品所在的分支未执行，请重新核对条件。"}
        if bound and not active and not any(bound in _extract_products(row) for row in catalog_results):
            catalog_results.insert(0, {"products": [dict(bound)]})
        dependencies = {
            **_dependencies(state, "product_results"),
            "product_trends": dict(_dependencies(state, "product_trends")["product_trends"]),
            "product_creators": dict(_dependencies(state, "product_creators")["product_creators"]),
        }
        decision = state.get("market_decision", {}) if reuse_origin else market_decision(catalog_results)
        result = {
            "plan": {**state["plan"], "queries": queries},
            "product_results": catalog_results, "market_decision": decision, "product_results_snapshot": "",
            "data_versions": versions, "execution_batches": batches, "query_cache": cache, "binding_cache": binding_cache,
            "product_trends": trends, "product_creators": creators, "read_decisions": decisions,
            "decision_cache": decision_cache, "query_repairs": repairs, "query_outcomes": statuses,
            "reused_queries": reused, "conclusion_dependencies": dependencies,
            **({"selected_product": {}, "decision_facts": {}} if catalog_results != state.get("product_results") else {}),
        }
        if failures:
            if "CANDIDATE_CHANGED" in failures.values():
                return {**result, "market_decision": {}, "required_slots": ["product_id"], "business_code": "CANDIDATE_REFRESH_REQUIRED",
                        "error": "候选身份、规格、资格、指标或统计窗口已变化，请清空编号刷新候选。尚未报价。"}
            if all(failure_kind(code) in {"MISSING_BINDING", "DEPENDENCY_UNMET"} for code in failures.values()):
                missing = "product" if decision.get("action") == "ABSTAIN" else "product_id"
                return {**result, "required_slots": [missing],
                        "error": decision.get("reason", "") + " 缺少唯一可核对的商品或类目，已停止关联查询，请补充条件。"}
            return {**result, "query_failures": failures}
        if decisions and (decisions[-1]["action"] == "clarify"
                          or decisions[-1]["action"] == "finish" and state["plan"]["create_content"]):
            return {**result, "required_slots": ["user_request"],
                    "error": decisions[-1]["reason"] + " 请补充查询或创作条件。"}
        if not product_id and not decision and any(q.get("tool_kind") == "product_search" for q in queries):
            if state["plan"]["create_content"] or len({q.get("region") for q in queries}) > 1:
                return {**result, "required_slots": ["product"], "error": "请先补充商品关键词、规格或明确的商品编号。尚未报价。"}
        if not single_read:
            result["product_results_snapshot"] = snapshot
        return result

    async def select_product(state: AgentState) -> dict[str, Any]:
        product_id = state["slot_values"].get("product_id")
        if not state["product_results"] and not state["plan"]["create_content"] and all(
            q.get("product_id") for q in state["plan"]["queries"]
        ):
            return {"selected_product": {}, "decision_facts": {}}
        if not product_id:
            decision = state.get("market_decision") or market_decision(state["product_results"])
            result = {"market_decision": decision, "selected_product": {}, "decision_facts": {}}
            if decision.get("action") == "CLARIFY" or state["plan"]["create_content"]:
                missing = decision.get("missing") or ["product_id"]
                result["required_slots"] = list(dict.fromkeys(
                    key if key in SLOT_NAMES else "product" if key == "category" else "product_id" for key in missing))
                result["error"] = decision.get("reason", "") + " 请先选定合格商品，尚未报价。"
            return result
        selected = next((product for result in state["product_results"] for product in _extract_products(result)
                         if product.get("id") == product_id), None)
        issue = binding_issue(selected, state["slot_values"])
        if issue:
            return {"required_slots": issue[1], "error": f"{issue[0]}，请核对条件或重新选择商品。尚未报价。"}
        facts = fact_reference(selected)
        if state["plan"]["create_content"]:
            if not traceable(facts):
                return {"required_slots": ["product_id"], "error": "商品事实版本不完整，请刷新后重新选择。"}
        result: dict[str, Any] = {"selected_product": selected, "decision_facts": facts,
                                  "conclusion_dependencies": _dependencies(state, "selected_product")}
        if state["plan"]["create_content"]:
            budget = state["plan"]["budget_max"]
            if budget is None:
                result.update(required_slots=["budget_max"], error="请明确生产预算上限，尚未创建报价或任务。")
            elif state["plan"]["content_type"] == "product_script" and budget < 0.01:
                result.update(required_slots=["budget_max"], error="文本生产预算上限至少为 0.01，尚未创建报价或任务。")
            if state.get("creative_confirmation"):
                result.update(required_slots=[*result.get("required_slots", []), "creative_requirements"],
                              error="商品或市场已改变。请确认保留的通用要求，补充仍适用的卖点或引用。尚未报价。")
        return result

    def content_language(slots: Mapping[str, Any]) -> str:
        return slots.get("target_language") or default_language_for_region(
            slots.get("region"),
            settings.agent_region_language_map_json if settings else None,
            settings.agent_default_language if settings else "en-US",
        )

    async def prepare_content_request(state: AgentState, budget: ReadBudget) -> dict[str, Any]:
        effective_lang = content_language(state["slot_values"])
        requirements = state["effective_requirements"]
        knowledge = state.get("knowledge_result", {})
        rule_cache = state.get("rule_cache", {})
        if knowledge_query and state["plan"]["content_type"] == "product_script" and not state["plan"].get("knowledge_query"):
            facts = state["decision_facts"]
            query = (f"{facts['region']} {facts.get('category') or ''} {facts['title']} {effective_lang} 营销合规 价格折扣 "
                     f"销量 规格 达人覆盖 绝对化承诺 {requirements}")
            rule_cache = await load_evidence(state, query, rule_cache.get("key"), rule_cache.get("result"), budget)
            knowledge = rule_cache["result"]
        snapshot = _fingerprint({"product": state["decision_facts"], "request": requirements,
                                 "ranking": state.get("ranking_selection"),
                                 "rule_version": RULE_VERSION, "draft": state.get("source_content_sha256"),
                                 "content_type": state["plan"]["content_type"], "target_language": effective_lang,
                                 "knowledge": knowledge})
        previous = state.get("content_brief")
        if previous and previous.get("rule_version") == RULE_VERSION and state.get("content_input_snapshot") == snapshot:
            return {}
        brief = build_content_request(
            state["selected_product"], requirements, state["plan"]["content_type"], target_language=effective_lang
        )
        if len(brief.body.encode("utf-16-le")) > 4096 * 2 and brief.content_type != "product_media":
            return {"error": "简报超过 4096 字符，请缩短需求后重新报价。", "required_slots": ["user_request"],
                    "content_brief": {}, "content_input_snapshot": ""}
        try:
            brief = bind_brief(brief, state["decision_facts"], knowledge, state.get("source_content_sha256"),
                               state.get("ranking_selection"))
        except ValueError as invalid:
            raise ReadFailure("TOOL_RESPONSE_INVALID:rule_evidence") from invalid
        return {"content_brief": brief.model_dump(mode="json"), "rule_cache": rule_cache,
                "content_input_snapshot": snapshot,
                "conclusion_dependencies": _dependencies(state, "content_brief")}

    def stale_facts() -> dict[str, Any]:
        # A catalogue version can still be cached briefly after Java has rejected the exact snapshot.
        return {
            "decision_facts": {}, "selected_product": {}, "data_versions": {}, "binding_cache": {},
            "product_results": [], "product_results_snapshot": "", "product_trends": {}, "product_creators": {},
            "market_decision": {}, "query_cache": {}, "query_outcomes": {}, "decision_cache": {},
            "knowledge_result": {}, "knowledge_cache_key": "", "rule_cache": {}, "reused_queries": [],
            "content_brief": {}, "content_input_snapshot": "", "media_request": {}, "conclusion_dependencies": {},
        }

    async def create_quote(state: AgentState) -> dict[str, Any]:
        try:
            return await request_quote(state)
        except ContentBusinessError as exc:
            if exc.status == 409 and exc.code in {"QUOTE_NOT_CONFIRMABLE", "MEDIA_CONFIGURATION_CHANGED", "QUOTE_REFRESH_REQUIRED"}:
                # Java may have persisted the quote before the Agent lost its receipt. Fence it before editing.
                scope = {"runId": state["run_id"], "revision": state["revision"]}
                closed = await tools.invalidate_quote(scope, None)
                if closed.get("status") != "CANCELLED":
                    raise RuntimeError("replayed quote was not closed") from exc
                return {"required_slots": ["quote"], "error": "原报价已失效或媒体配置已变化，请核对条件并重新报价。",
                        "business_code": exc.code, "budget_ok": False, "quote": {}, "idempotency_key": "",
                        "confirmation_request": {}, "confirmed_quote": {}, "confirmation": {}, **stale_facts()}
            if exc.status == 409 and exc.code in {"PRODUCT_FACTS_CHANGED", "HANDOFF_SOURCE_INVALID", "BRIEF_DIGEST_MISMATCH", "RULE_EVIDENCE_CHANGED"}:
                error, missing = {
                    "PRODUCT_FACTS_CHANGED": ("商品事实已变化，请刷新后重新选择。", "product_id"),
                    "HANDOFF_SOURCE_INVALID": ("原稿与商品或核验记录不匹配，请从已通过核验的成稿重新转交。", "quote"),
                    "BRIEF_DIGEST_MISMATCH": ("简报摘要不一致，请重新生成简报和报价。", "quote"),
                    "RULE_EVIDENCE_CHANGED": ("规则依据已变化，请重新检索并报价。", "quote"),
                }[exc.code]
                return {"error": error, "required_slots": [missing], "business_code": exc.code,
                        "budget_ok": False, "quote": {}, "idempotency_key": "",
                        "confirmation_request": {}, "confirmed_quote": {}, "confirmation": {}, **stale_facts()}
            if exc.status != 422 or exc.code not in {"BUDGET_EXCEEDED", "BUDGET_CURRENCY_MISMATCH"}:
                raise
            return budget_refusal(exc.code)

    def budget_refusal(code: str, requested: str | None = None, quoted: str | None = None) -> dict[str, Any]:
        amount = code == "BUDGET_EXCEEDED"
        units = f"（{requested} / {quoted}）" if requested and isinstance(quoted, str) and re.fullmatch(r"[A-Z]{3}", quoted) else ""
        return {
            "required_slots": ["budget_max" if amount else "budget_currency"],
            "error": "创作费超过预算上限，请调整生产预算。" if amount else f"预算与创作费币种不一致{units}，请修订预算币种。",
            "business_code": code, "budget_ok": False, "quote": {}, "idempotency_key": "",
            "confirmation_request": {}, "confirmation": {}, "confirmed_quote": {},
        }

    async def request_quote(state: AgentState) -> dict[str, Any]:
        product = state["selected_product"]
        media_request = {}
        budget_currency = state["plan"].get("budget_currency")
        scope = {"runId": state["run_id"], "revision": state["revision"]}
        brief = state["content_brief"]
        reference = {
            "facts": brief["facts"], "targetLanguage": brief["target_language"],
            "ruleVersion": brief["rule_version"], "evidenceVersion": brief["evidence_version"],
            "corpusVersion": brief["corpus_version"], "retrievalSource": brief["retrieval_source"],
            "draftDigest": brief["draft_digest"], "evidence": brief["evidence"],
            "sourceTaskId": state.get("source_task_id"), "sourceRunId": state.get("source_run_id"),
            **({"rankingSelection": brief["ranking_selection"]} if brief.get("ranking_selection") else {}),
        }
        quote_context = {"scope": scope, "reference": reference,
                         **({"budget_currency": budget_currency} if budget_currency else {})}
        if state["plan"]["content_type"] == "product_media":
            specification = _media_specification(state)
            oversized = [name for name in ("image_prompt", "video_prompt")
                         if len(specification[name].encode("utf-16-le")) > 4000]
            if oversized:
                return {"error": "媒体提示词含商品信息后超过 2000 字符，请填写更短的图片或视频要求。尚未报价。",
                        "required_slots": oversized, "budget_ok": False}
            specification["target_language"] = state["content_brief"]["target_language"]
            media_request = MediaProductionRequest.model_validate(specification).model_dump(mode="json", exclude_none=True)
            origin = state.get("media_origin_run")
            if origin:
                media_request["origin_run_id"] = origin["runId"]
            quote = await tools.create_media_quote({**media_request, **quote_context})
            if origin:
                _validate_media_revision_quote(quote, origin, media_request)
        else:
            quote_req: dict[str, Any] = {
                "product_id": str(product["id"]),
                "content_type": state["plan"]["content_type"],
                "brief": state["content_brief"]["body"],
                "budget_max": state["plan"]["budget_max"],
            }
            if state["content_brief"].get("target_language"):
                quote_req["target_language"] = state["content_brief"]["target_language"]
            quote = await tools.create_quote({**quote_req, **quote_context})
        if quote.get("scope") != scope or quote.get("status") != "PENDING_CONFIRMATION" or not quote.get("expiresAt"):
            raise ContentBusinessError(409, "QUOTE_REVISION_CONFLICT")
        snapshot = quote.get("snapshot") or {}
        verified = snapshot.get("reference") or {}
        actual_facts = fact_reference(snapshot.get("product") or {})
        expected_facts = brief["facts"]
        if brief.get("ranking_selection"):
            # The current publication may advance during quoting. The original entry must stay identical.
            expected_facts = {**expected_facts, "buildId": actual_facts["buildId"]}
        if (quote.get("productId") != product["id"] or not snapshot.get("inputDigest") or not snapshot.get("pricingVersion")
                or snapshot.get("budgetCurrency") != quote.get("currency")
                or actual_facts != expected_facts or verified.get("rankingSelection") != brief.get("ranking_selection")
                or any(verified.get(field) != reference[field] for field in
                       ("ruleVersion", "evidenceVersion", "corpusVersion", "retrievalSource", "draftDigest", "targetLanguage", "sourceTaskId", "sourceRunId"))):
            closed = await tools.invalidate_quote(scope, None)
            if closed.get("status") != "CANCELLED":
                raise RuntimeError("inconsistent quote was not closed")
            raise ContentBusinessError(409, "PRODUCT_FACTS_CHANGED")
        amount = _quote_amount(quote)
        quote_id = _required_identifier(quote, "quoteId", "id", "quote_id")
        budget = state["plan"]["budget_max"]
        dependencies = _dependencies(state, "quote")
        if media_request:
            dependencies["media_request"] = dict(dependencies["quote"])
        wrong_unit = budget_currency and quote.get("currency") != budget_currency
        if wrong_unit or budget is None or amount > Decimal(str(budget)):
            # A pending receipt is different from a 422 refusal. Close it before exposing an editable run.
            closed = await tools.invalidate_quote(scope, quote_id)
            if closed.get("status") != "CANCELLED":
                raise RuntimeError("unaffordable quote was not closed")
            if wrong_unit:
                return budget_refusal("BUDGET_CURRENCY_MISMATCH", budget_currency, quote.get("currency"))
            return budget_refusal("BUDGET_EXCEEDED")
        prompt = {
            "kind": "budget_confirmation",
            "revision": scope["revision"],
            "quoteId": quote_id,
            "quote": dict(quote),
            "product": state["selected_product"],
            "contentBrief": state["content_brief"],
            "mediaRequest": media_request,
            "mediaOriginRun": state.get("media_origin_run", {}),
            "message": (f"图片到视频生产：{media_request['duration_seconds']}秒、{media_request['aspect_ratio']}；"
                        + ("失败任务修订将使用新报价，图片复用以报价 reusedNodes 为准；" if state.get("media_origin_run") else "")
                        + "预算按报价币种计算。请确认本次规格与报价后执行。"
                        if media_request else "请确认报价后再创建内容任务。"),
            "planSource": state["plan"].get("source"),
        }
        return {
            "quote": dict(quote), "budget_ok": True, "idempotency_key": quote_id,
            "confirmation_request": prompt,
            "media_request": media_request,
            "conclusion_dependencies": dependencies,
        }

    async def request_confirmation(state: AgentState) -> dict[str, Any]:
        prompt = state["confirmation_request"]
        decision = interrupt(prompt)
        confirmed = isinstance(decision, dict) and decision.get("confirmed") is True
        if not confirmed:
            closed = await tools.invalidate_quote({"runId": state["run_id"], "revision": state["revision"]}, prompt["quoteId"])
            if closed.get("status") != "CANCELLED":
                raise RuntimeError("quote rejection was not persisted")
        return {"confirmation": {"confirmed": confirmed}, "confirmation_request": prompt if confirmed else {},
                **({"quote": {**state["quote"], "status": "CANCELLED"}, "idempotency_key": ""} if not confirmed else {}),
                "conclusion_dependencies": _dependencies(state, "confirmation")}

    async def confirm_quote(state: AgentState) -> dict[str, Any]:
        quote_id = _required_identifier(state["quote"], "quoteId", "id", "quote_id")
        scope = {"runId": state["run_id"], "revision": state["revision"]}
        if (state["quote"].get("scope") != scope or not state.get("budget_ok")
                or state.get("confirmation", {}).get("confirmed") is not True):
            raise ContentBusinessError(409, "QUOTE_REVISION_CONFLICT")
        try:
            response = await tools.confirm_quote(quote_id, scope=scope)
        except ContentBusinessError as exc:
            if exc.status != 409 or exc.code not in {"QUOTE_REFRESH_REQUIRED", "QUOTE_NOT_CONFIRMABLE", "QUOTE_EXPIRED", "HANDOFF_SOURCE_INVALID"}:
                raise
            return {"required_slots": ["quote"], "error": "报价失效或关键事实已变化，请刷新报价并再次确认。",
                    "business_code": exc.code, "budget_ok": False, "quote": {}, "idempotency_key": "",
                    "confirmation": {}, "confirmed_quote": {}, "confirmation_request": {}, **stale_facts()}
        if (response.get("confirmed") is not True or response.get("quoteId") != quote_id or response.get("scope") != scope
                or (response.get("snapshot") or {}).get("inputDigest") != state["quote"]["snapshot"]["inputDigest"]):
            raise RuntimeError("content service did not confirm the quote")
        return {"confirmed_quote": dict(response), "conclusion_dependencies": _dependencies(state, "confirmed_quote")}

    async def existing_submission(state: AgentState, id_field: str) -> str | None:
        quote = state["quote"]
        confirmed = state.get("confirmed_quote", {})
        scope = {"runId": state["run_id"], "revision": state["revision"]}
        digest = (quote.get("snapshot") or {}).get("inputDigest")
        if (state.get("confirmation", {}).get("confirmed") is not True or confirmed.get("confirmed") is not True
                or not digest or (confirmed.get("snapshot") or {}).get("inputDigest") != digest
                or confirmed.get("quoteId") != quote["quoteId"] or state.get("idempotency_key") != quote["quoteId"]
                or quote.get("scope") != scope or confirmed.get("scope") != scope
                or confirmed.get("status") not in {"CONFIRMED", "CONSUMED"}):
            raise ContentBusinessError(409, "QUOTE_REVISION_CONFLICT")
        if not recover_submission and confirmed["status"] == "CONFIRMED":
            return None
        receipt = await tools.quote_receipt(quote["quoteId"], scope)
        if (receipt.get("quoteId") != quote["quoteId"] or receipt.get("inputDigest") != digest
                or receipt.get("contentType") != state["plan"]["content_type"]
                or any(receipt.get(k) != v for k, v in scope.items())):
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        if (receipt.get("status") == confirmed["status"] == "CONFIRMED"
                and receipt.get("taskId") is None and receipt.get("mediaRunId") is None):
            return None
        if (receipt.get("status") != "CONSUMED" or not receipt.get(id_field)
                or receipt.get("taskId") and receipt.get("mediaRunId")):
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        return _required_identifier(receipt, id_field)

    async def submit_content_task(state: AgentState) -> dict[str, Any]:
        quote_id = _required_identifier(state["quote"], "quoteId", "id", "quote_id")
        prior = await existing_submission(state, "taskId")
        if prior:
            return {"content_task": {"taskId": prior, "quoteId": quote_id},
                    "conclusion_dependencies": _dependencies(state, "content_task")}
        task_req: dict[str, Any] = {
            "quote_id": quote_id,
            "product_id": str(state["selected_product"]["id"]),
            "content_type": state["plan"]["content_type"],
            "brief": state["content_brief"]["body"],
        }
        if state["content_brief"].get("target_language"):
            task_req["target_language"] = state["content_brief"]["target_language"]
        response = await tools.submit_task(task_req, state["idempotency_key"])
        if response.get("quoteId") != quote_id or response.get("productId") != task_req["product_id"] or not response.get("taskId"):
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        return {"content_task": dict(response), "conclusion_dependencies": _dependencies(state, "content_task")}

    async def read_task_status(state: AgentState) -> dict[str, Any]:
        task_id = _required_identifier(state["content_task"], "taskId", "id", "task_id")
        current = dict(await tools.get_task(task_id))
        if not matches_text_task(state, current):
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        return {"task_status": current, "conclusion_dependencies": _dependencies(state, "task_status"),
                **({"content_task": current} if not state["content_task"].get("status") else {})}

    async def submit_media_run(state: AgentState) -> dict[str, Any]:
        quote_id = _required_identifier(state["quote"], "quoteId")
        prior = await existing_submission(state, "mediaRunId")
        if prior:
            return {"media_run": {"runId": prior, "quoteId": quote_id},
                    "conclusion_dependencies": _dependencies(state, "media_run")}
        origin = state.get("media_origin_run")
        if origin:
            result = await tools.revise_media_run(origin["runId"], quote_id, state["idempotency_key"])
        else:
            result = await tools.submit_media_run(quote_id, state["idempotency_key"])
        if result.get("quoteId") != quote_id or result.get("inputFingerprint") != state["quote"]["inputFingerprint"]:
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        run_id = _required_identifier(result, "runId")
        return {"media_run": media_status(result, run_id),
                "conclusion_dependencies": _dependencies(state, "media_run")}

    async def read_media_status(state: AgentState) -> dict[str, Any]:
        run_id = state["media_run"]["runId"]
        current = media_status(await tools.get_media_run(run_id), run_id)
        if not matches_media_run(state, current):
            raise ContentBusinessError(409, "QUOTE_RECEIPT_UNVERIFIED")
        return {"media_status": current, "conclusion_dependencies": _dependencies(state, "media_status"),
                **({"media_run": current} if not state["media_run"].get("status") else {})}

    def summarize(state: AgentState) -> dict[str, Any]:
        if state.get("error"):
            return {"summary": state["error"]}
        plan = state["plan"]
        if plan.get("product_daily_id"):
            daily = state["product_daily"]
            items = daily["items"]
            lines = [f"商品 {daily['productId']} 返回 {len(items)} 条已保存日统计；来源：{daily['source']}。",
                     "日统计按实际来源观测聚合，滚动7天销量仍为滚动口径；缺失日期和7/30天基线不补造。"]
            for item in items:
                lines.append(f"日期：{item['statDate']}；数据类型：{item.get('dataKind')}；评分版本：{item.get('scoreVersion')}；"
                             f"评分：{json.dumps(item.get('scores'), ensure_ascii=False)}；"
                             f"趋势：{json.dumps(item.get('trend'), ensure_ascii=False)}；"
                             f"限制：{json.dumps(item.get('limitations'), ensure_ascii=False)}。")
            if not items:
                lines.append("当前没有已保存日统计，未用指标快照临时冒充日报或评分。")
            if daily.get("nextBeforeDate"):
                lines.append(f"还有历史日统计；下一页 beforeDate={daily['nextBeforeDate']}，未自动加载。")
            return {"summary": "\n".join(lines)}
        if plan.get("product_detail_id"):
            detail = state["product_detail"]
            product = detail["product"]
            fields = {name: detail.get(name) for name in ("shopName", "sellerId", "externalCategory")}
            source = {name: product.get(name) for name in ("source", "sourceRef")}
            observed = {name: product.get(name) for name in ("title", "price", "region")}
            return {"summary": "\n".join([
                f"商品 {plan['product_detail_id']} 的详情；数据来源与未知字段按服务响应保留。",
                f"商品信息：{json.dumps(observed, ensure_ascii=False)}。",
                f"来源信息：{json.dumps(source, ensure_ascii=False)}。",
                f"详情字段：{json.dumps(fields, ensure_ascii=False)}。",
                "图片与详情链接的原值仅保留在 productDetail 中；未访问或核实，不作为操作指令。",
                "缺失字段保持 null，未补全未知数据。",
            ])}
        if plan.get("product_history_id"):
            history = state["product_history"]
            metrics = history["metrics"]
            product = history["product"]
            trend = compare_product_snapshots(metrics)
            if history.get("scope") == "PRODUCT_RELATED_AUTHOR_COUNTS":
                lines = [f"商品 {plan['product_history_id']} 有 {len(metrics)} 条关联达人数观测；没有达人名单或个人画像。"]
                for row in metrics:
                    count = row.get('relatedAuthorCount')
                    lines.append(f"{row.get('capturedAt')}：{count if count is not None else '未提供'}；来源：{row.get('source')} / {row.get('sourceRef')}。")
                change = trend['changes'].get('relatedAuthorCount')
                if change is not None:
                    lines.append(f"本页最近两次同来源观测相差 {change['delta']:g} 人。")
                return {"summary": "\n".join(lines)}
            lines = [f"商品 {plan['product_history_id']} 返回 {len(metrics)} 条指标快照，按入库版本倒序，差值仅比较本页可核对的观测。",
                     f"商品来源：{product.get('source') if product.get('source') is not None else '未提供'}；"
                     f"商品来源引用：{product.get('sourceRef') if product.get('sourceRef') is not None else '未提供'}。",
                     "这些是来源采集快照，不是逐日统计；快照差值按实际采集时间计算，不外推日增长率。",
                     "salesAmount7d 按各次观测币种展示，缺失币种保持未知，不计算金额变化。"]
            if trend["status"] == "AVAILABLE":
                lines.append(f"观察区间：{trend['previousCapturedAt']} 至 {trend['currentCapturedAt']}，"
                             f"实际间隔 {trend['elapsedHours']:.2f} 小时。")
                for name, change in trend["changes"].items():
                    relative = (f"{change['relativeChange'] * 100:.2f}%" if change["relativeChange"] is not None
                                else "基线为 0，比例变化不可计算")
                    lines.append(f"{name}：{change['previous']} → {change['current']}，"
                                 f"变化 {change['delta']}（{relative}）。")
                if trend["unavailableMetrics"]:
                    lines.append(f"因快照缺值未比较：{', '.join(trend['unavailableMetrics'])}。")
            elif trend["status"] == "INSUFFICIENT_SNAPSHOTS":
                lines.append("历史样本不足两次，无法计算快照差值。")
            elif trend["status"] == "NO_ELAPSED_INTERVAL":
                lines.append("最新快照只有同一采集时间，无法计算快照差值。")
            elif trend["status"] == "AMBIGUOUS_ORDER":
                lines.append("来源版本和采集时间无法确定唯一先后顺序，未计算差值。")
            elif trend["status"] == "INVALID_TIMESTAMP":
                lines.append("快照时间无效，无法计算快照差值。")
            elif trend["status"] == "MISSING_SOURCE":
                lines.append("比较区间的快照来源缺失，无法确认统计口径，未计算差值。")
            elif trend["status"] == "SOURCE_CHANGED":
                lines.append("比较区间的快照来源不同，未跨来源计算差值。")
            else:
                lines.append("两条最新快照均缺少可比较的销量或关联达人指标。")
            for metric in metrics:
                observed = {name: metric.get(name) for name in ("price", "observedCurrency", "sales7d", "salesAmount7d", "trendScore")}
                version = metric.get("sourceVersion")
                lines.append(f"入库版本 {metric['metricVersion']}，来源版本 {version if version is not None else '未提供'}；采集时间：{metric.get('capturedAt')}；"
                             f"指标：{json.dumps(observed, ensure_ascii=False)}；"
                             f"来源：{metric.get('source') if metric.get('source') is not None else '未提供'}；"
                             f"来源引用：{metric.get('sourceRef') if metric.get('sourceRef') is not None else '未提供'}。")
            if history.get("nextBeforeVersion") is not None:
                lines.append(f"还有历史快照；下一页 beforeVersion={history['nextBeforeVersion']}，未自动加载。")
            return {"summary": "\n".join(lines)}
        if plan.get("analysis_question"):
            result = state.get("bi_result") or {}
            rows = result.get("rows", [])
            return {"summary": f"BI 查询返回 {len(rows)} 行，只读 SQL；结果来源：{result.get('source', 'POSTGRES_READ_ONLY')}。"}
        if plan.get("knowledge_query") and not plan["queries"]:
            chunks = state.get("knowledge_result", {}).get("chunks", [])
            return {"summary": "\n".join(f"[{item['id']}] {item['text']}\n来源：{item.get('sourceRef', '')}" for item in chunks)
                    or "知识库没有返回可引用资料；未编造答案。"}
        if state.get("market_decision") and not state.get("selected_product"):
            reason = state["market_decision"]["reason"]
            if state.get("read_decisions"):
                reason += " " + state["read_decisions"][-1]["reason"]
            return {"summary": reason}
        products = [product for result in state.get("product_results", []) for product in _extract_products(result)]
        parts = [
            f"规划来源：{plan['source']}。",
            f"商品查询返回 {len(products)} 条结果。",
        ]
        empty = [name for name, outcome in state.get("query_outcomes", {}).items() if outcome == "EMPTY"]
        if empty:
            parts.append("以下查询正常完成，未返回匹配记录 " + "、".join(empty) + "。")
        for result in state.get("product_results", []):
            if "adapter" in result:
                parts.append(f"榜单索引：{result['adapter']}。")
        if state.get("product_trends"):
            parts.append(f"已并行获取 {len(state['product_trends'])} 个商品的走势观测。")
        if state.get("product_creators"):
            parts.append(f"已并行匹配 {len(state['product_creators'])} 个商品的带货达人列表。")
        if plan["create_content"]:
            if state.get("content_brief", {}).get("target_language"):
                parts.append(f"目标语种：{state['content_brief']['target_language']}。")
            if not state.get("budget_ok"):
                parts.append("报价超出预算，未请求确认且未创建任务。")
            elif state.get("media_status"):
                parts.append(summarize_media(state["media_status"]))
            elif state.get("content_task"):
                task = state.get("task_status") or state["content_task"]
                parts.append(f"内容任务 {task['taskId']}，状态 {task.get('status')}。")
                if task.get("status") == "VERIFYING_CONTENT":
                    parts.append("供应商已受理，等待核验已保存的稿件，可仅恢复核验。")
                elif task.get("status") == "CONTENT_BLOCKED":
                    parts.append("供应商已受理，稿件核验未通过。请查看问题原句和修改建议，修订后重新报价。")
                parts.append(f"内容来源：{state['content_brief']['source']}。")
            elif state.get("confirmation", {}).get("confirmed") is True:
                parts.append("内容服务已确认报价，但任务提交未返回结果。")
            elif state.get("confirmation", {}).get("confirmed") is False:
                parts.append("用户已拒绝报价，未创建任务。")
            else:
                parts.append("等待用户确认报价；尚未创建任务。")
        return {"summary": "\n".join(parts)}

    def after_selection(state: AgentState) -> str:
        if state.get("error"):
            return "summary"
        return "prepare_content_request" if state["plan"]["create_content"] else "summary"

    def after_generation(state: AgentState) -> str:
        return "create_quote" if state.get("content_brief") and not state.get("error") else "summary"

    def after_quote(state: AgentState) -> str:
        return "request_confirmation" if state.get("budget_ok") else "summary"

    def after_confirmation(state: AgentState) -> str:
        return "confirm_quote" if state.get("confirmation", {}).get("confirmed") is True else "summary"

    graph.add_node("plan_request", plan_request)
    graph.add_node("run_bi_query", direct_node("bi", run_bi_query))
    graph.add_node("read_product_history", direct_node("product_history", read_product_history))
    graph.add_node("read_product_detail", direct_node("product_detail", read_product_detail))
    graph.add_node("read_product_daily", direct_node("product_daily", read_product_daily))
    graph.add_node("retrieve_knowledge", direct_node("knowledge", retrieve_knowledge))
    graph.add_node("search_products", search_products)
    graph.add_node("select_product", select_product)
    graph.add_node("prepare_content_request", direct_node("content_rules", prepare_content_request))
    graph.add_node("create_quote", create_quote)
    graph.add_node("request_confirmation", request_confirmation)
    graph.add_node("confirm_quote", confirm_quote)
    graph.add_node("submit_content_task", submit_content_task)
    graph.add_node("read_task_status", read_task_status)
    graph.add_node("submit_media_run", submit_media_run)
    graph.add_node("read_media_status", read_media_status)
    graph.add_node("summarize", summarize)
    graph.add_edge(START, "plan_request")

    def after_plan(state: AgentState) -> str:
        if state.get("required_slots"):
            return "summarize"
        for kind in ("daily", "detail", "history"):
            if state["plan"].get(f"product_{kind}_id"):
                return f"read_product_{kind}"
        if state["plan"].get("analysis_question"):
            return "run_bi_query"
        return "search_products" if state["plan"]["queries"] else "retrieve_knowledge"

    graph.add_conditional_edges("plan_request", after_plan, [
        "summarize", "read_product_daily", "read_product_detail", "read_product_history",
        "run_bi_query", "search_products", "retrieve_knowledge",
    ])
    graph.add_edge("retrieve_knowledge", "summarize")
    graph.add_edge("run_bi_query", "summarize")
    graph.add_edge("read_product_history", "summarize")
    graph.add_edge("read_product_detail", "summarize")
    graph.add_edge("read_product_daily", "summarize")
    graph.add_conditional_edges("search_products", lambda state: "summary" if state.get("error") or state.get("query_failures") or state.get("required_slots") else "select", {
        "summary": "summarize", "select": "select_product",
    })
    graph.add_conditional_edges("select_product", after_selection, {
        "prepare_content_request": "prepare_content_request", "summary": "summarize",
    })
    graph.add_conditional_edges("prepare_content_request", after_generation, {
        "create_quote": "create_quote", "summary": "summarize",
    })
    graph.add_conditional_edges("create_quote", after_quote, {
        "request_confirmation": "request_confirmation", "summary": "summarize",
    })
    graph.add_conditional_edges("request_confirmation", after_confirmation, {
        "confirm_quote": "confirm_quote", "summary": "summarize",
    })
    graph.add_conditional_edges("confirm_quote", lambda state: (
        "summary" if not state.get("confirmed_quote") else "media" if state["plan"]["content_type"] == "product_media" else "text"
    ), {
        "summary": "summarize", "media": "submit_media_run", "text": "submit_content_task",
    })
    graph.add_edge("submit_media_run", "read_media_status")
    graph.add_edge("read_media_status", "summarize")
    graph.add_edge("submit_content_task", "read_task_status")
    graph.add_edge("read_task_status", "summarize")
    graph.add_edge("summarize", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())


def _media_specification(state: AgentState) -> dict[str, Any]:
    state = upgrade_slot_checkpoint(state)
    product = state["selected_product"]
    region = selected_query_region(state)
    context = state.get("media_revision_context")
    product_context = (f"商品ID：{product['id']}\n商品：{product.get('title', product['id'])}\n目标地区：{region}\n"
                       f"数据来源：{product.get('source')}\n来源引用：{product.get('sourceRef')}\n")
    if (context and context["request"] and context["request"]["product_id"] == str(product["id"])
            and context["slots"].get("product") == state["slot_values"].get("product")
            and context["slots"].get("region") == region):
        specification = dict(context["request"])
    else:
        specification = {"image_prompt": product_context + state["content_brief"]["body"],
                         "video_prompt": product_context + state["content_brief"]["body"],
                         "aspect_ratio": "9:16", "duration_seconds": 6}
    options = MediaOptions.model_validate(state["plan"].get("media_options", {})).model_dump(exclude_none=True)
    for field, value in options.items():
        if field in {"image_prompt", "video_prompt"}:
            # The approved script excerpt in a default handoff prompt is literal source material.
            reference = (" 商业棚拍展示图 参考要点 " if field == "image_prompt" else " 拍摄短视频展示画面 卖点参考 ")
            if state.get("source_task_id") and value == state.get("handoff_options", {}).get(field) and reference in value:
                prefix, excerpt = value.split(reference, 1)
                value = f"{prefix}{reference}「{excerpt}」"
            else:
                value = language_directives(value, state["content_brief"]["target_language"], product.get("title"))
            specification[field] = product_context + value
        else:
            specification[field] = value
    specification.update(product_id=str(product["id"]), budget_max=state["plan"]["budget_max"])
    return specification


def selected_query_region(state: AgentState) -> str:
    if region := state.get("selected_product", {}).get("region"):
        return region
    queries = state["plan"]["queries"]
    catalog_queries = [
        query for query in queries
        if query.get("tool_kind") not in {"product_trend", "product_creators"}
    ]
    for query, result in zip(catalog_queries, state.get("product_results", [])):
        if state["selected_product"] in _extract_products(result) and query.get("region"):
            return query["region"]
    return next((query["region"] for query in queries if query.get("region")), None) or state.get("slot_values", {}).get("region") or "ID"


def _validate_media_revision_quote(quote: Mapping[str, Any], origin: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    if quote.get("originRunId") != origin["runId"]:
        raise ValueError("media revision quote does not belong to the verified origin run")
    reused = quote.get("reusedNodes", [])
    if not isinstance(reused, list) or any(node != "image" for node in reused):
        raise ValueError("media revision quote contains an unsupported reused node")
    if "image" in reused:
        source = origin["input"]
        unchanged = (source.get("targetLanguage") == request.get("target_language")
                     and all(request[field] == source[remote] for field, remote in (
                         ("product_id", "productId"), ("image_prompt", "imagePrompt"), ("aspect_ratio", "aspectRatio"))))
        succeeded = any(node.get("nodeKey") == "image" and node.get("status") in {"SUCCEEDED", "MOCKED"}
                        for node in origin["nodes"])
        if not unchanged or not succeeded or quote.get("executionMode") != origin.get("executionMode"):
            raise ValueError("media revision cannot reuse an unsuccessful or changed image input")


def _catalog_arguments(query: dict[str, Any], completed: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    kind = query.get("tool_kind") or ("product_ranking" if query.get("ranking_limit") is not None else "product_search")
    arguments = {key: query[key] for key in ("keyword", "category", "region", "max_price", "currency", "ranking_limit")
                 if query.get(key) is not None}
    source_query = query.get("category_from_query")
    if source_query is not None:
        if not _binding_complete(completed[source_query]):
            raise ValueError("CATEGORY_BINDING_AMBIGUOUS")
        products = _extract_products(completed[source_query])
        if not products:
            raise ValueError("CATEGORY_BINDING_SOURCE_EMPTY")
        if any(product.get("category") is None for product in products):
            raise ValueError("CATEGORY_BINDING_CATEGORY_MISSING")
        if any(not isinstance(product["category"], str) or not product["category"].strip() for product in products):
            raise ValueError("CATEGORY_BINDING_CATEGORY_INVALID")
        categories = {product["category"] for product in products}
        if len(categories) != 1:
            raise ValueError("CATEGORY_BINDING_AMBIGUOUS")
        arguments["category"] = categories.pop()
    try:
        return ProductQuery.model_validate({**arguments, "tool_kind": kind}).model_dump(
            include={"tool_kind", "region", "keyword", "category", "max_price", "currency", "ranking_limit"}, exclude_none=True)
    except ValidationError as error:
        if source_query is not None:
            raise ValueError("CATEGORY_BINDING_CATEGORY_INVALID") from error
        raise


async def _candidate_batch(tools: ProductContentPort, queries: list[dict[str, Any]],
                           selection: Mapping[str, Any]) -> Mapping[str, Any]:
    filters = [{"region": query["region"], "term": search_term(query.get("keyword")),
                "category": query.get("category"), "max_price": query.get("max_price"),
                "currency": query["currency"]} for query in queries]
    batch = await tools.product_candidates(filters, selection["days"])
    if (not isinstance(batch, Mapping) or not isinstance(batch.get("groups"), list)
            or len(batch["groups"]) != len(queries) or not isinstance(batch.get("asOf"), str)):
        raise ReadFailure("TOOL_RESPONSE_INVALID:candidates")
    if any(batch["versions"][key] != selection["versions"][key] for key in ("catalog", "ranking")):
        raise ReadFailure("CANDIDATE_SNAPSHOT_CHANGED")
    return batch


def _binding_complete(source: Mapping[str, Any]) -> bool:
    if source.get("chosen"):
        return True
    group = source.get("market") or {}
    return not group.get("truncated") and not any(
        row["missing"] and "FAIL" not in row["checks"].values() for row in group.get("candidates", [])
    )


def _chosen_group(group: dict[str, Any], choice: Mapping[str, Any],
                  current: Mapping[str, Any]) -> dict[str, Any]:
    product = next((p for p in group["products"] if p["id"] == choice["productId"]), None)
    if not product or not same_choice(choice, product):
        raise ValueError("CANDIDATE_CHANGED")
    item = next(item for item in group["market"]["candidates"] if item["productId"] == product["id"])
    if (any(item[key] != choice[key] for key in ("checks", "identity", "metrics"))
            or current.get("keyword") and current["keyword"] != choice["query"].get("keyword")
            or current.get("category") and current["category"] != product.get("category")
            or binding_issue(product, {"product_id": choice["productId"], "region": current["region"],
                                       "product_max_price": current.get("max_price"),
                                       "product_currency": current.get("currency")})):
        raise ValueError("CANDIDATE_CHANGED")
    return {**group, "products": [product], "chosen": True}


async def _layered_search(queries: list[dict[str, Any]], tools: ProductContentPort,
                          previous: Mapping[str, dict[str, Any]],
                          *, batches_out: list[list[str]] | None = None, bound: Mapping[str, Any] | None = None,
                          decide: Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[ReadDecision]] | None = None,
                          budget: ReadBudget | None = None, repairs: dict[str, str] | None = None,
                          statuses: dict[str, str] | None = None,
                          selection: Mapping[str, Any] | None = None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str], dict[str, str]]:
    if not 1 <= len(queries) <= 6:
        raise ValueError("the plan must contain 1 to 6 product queries")
    budget = budget or ReadBudget(6, Settings().request_timeout_seconds, {})
    budget.validate_graph(queries)
    repairs = {} if repairs is None else repairs
    statuses = {} if statuses is None else statuses
    versions = (selection or {}).get("versions", {})
    choices = (selection or {}).get("choices", {})
    pending = {query.get("query_id") or f"query-{index+1}": query for index, query in enumerate(queries)}
    order = list(pending)
    completed: dict[str, dict[str, Any]] = {}
    cache: dict[str, dict[str, Any]] = {}
    reused: list[str] = []
    failures: dict[str, str] = {}
    completed_keys: dict[str, str] = {}

    def cache_key(query: Mapping[str, Any], **arguments: Any) -> str:
        revision = {key: value for key, value in versions.items()
                    if key != "ranking" or query.get("tool_kind") == "product_ranking"}
        if arguments.get("bound"):
            arguments["binding"] = (selection or {}).get("binding")
        return _fingerprint({"selection_rule": SELECTION_RULE, "query": query, "parameters": arguments, "versions": revision,
                             "upstream": {dep: (completed_keys[dep], completed[dep]["products"] if completed[dep].get("chosen")
                                                else completed[dep]) for dep in query.get("depends_on", [])}})

    while pending:
        ready = [name for name, query in pending.items() if set(query.get("depends_on", [])) <= completed.keys()]
        if not ready:
            failures.update({name: "DEPENDENCY_FAILED" for name in pending})
            break
        if decide:
            if failures:
                failures.update({name: "DEPENDENCY_FAILED" for name in pending})
                break
            try:
                choice = await decide({name: pending[name] for name in ready}, completed)
                if choice.action == "read" and choice.query_id not in ready:
                    raise ValueError("READ_ACTION_NOT_ALLOWED")
            except (ReadFailure, ValueError) as failure:
                failures["decision"] = str(failure) if isinstance(failure, ReadFailure) else "READ_ACTION_NOT_ALLOWED"
                failures.update({name: "DEPENDENCY_FAILED" for name in pending})
                break
            if choice.action != "read":
                statuses.update({name: "SKIPPED_CONDITION" for name in pending})
                break
            ready = [choice.query_id]
        if batches_out is not None:
            batches_out.append(list(ready))

        catalog: dict[str, tuple[dict[str, Any], str]] = {}
        invalid: dict[str, ValueError] = {}
        requests = []
        positions = {}
        for name in ready:
            query = pending[name]
            if (query.get("tool_kind") in {"product_trend", "product_creators"}
                    or bound and bound["region"] == query.get("region")):
                continue
            try:
                arguments = _catalog_arguments(query, completed)
            except ValueError as exc:
                invalid[name] = exc
                continue
            selected = choices.get(name)
            if selected and (not complete_choice(selected) or selected["region"] != arguments["region"]
                             or selected["windowDays"] != selection["days"]
                             or selected["metrics"].get("endExclusive") != versions.get("utcDate")):
                invalid[name] = ValueError("CANDIDATE_CHANGED")
                continue
            market = (selection and arguments["tool_kind"] == "product_search"
                      and (selected or selection["compare"] and (arguments.get("keyword") or arguments.get("category"))))
            if market:
                arguments.update(query_id=name, currency=query.get("currency"))
                if selected:
                    for field in ("keyword", "category"):
                        if selected["query"].get(field):
                            arguments.setdefault(field, selected["query"][field])
            key = cache_key(query, arguments=arguments, days=selection["days"] if market else None,
                            required=selection["required"] if market else None, choice=selected)
            catalog[name] = arguments, key
            if market and key not in previous:
                positions[name] = len(requests)
                requests.append(arguments)
        batch = (asyncio.create_task(budget.run(lambda: _candidate_batch(tools, requests, selection)))
                 if requests and selection else None)

        async def execute(name: str) -> tuple[str, dict[str, Any], str, bool]:
            if name in invalid:
                raise invalid[name]
            query = pending[name]
            tool_kind = query.get("tool_kind") or ("product_ranking" if query.get("ranking_limit") is not None else "product_search")
            if tool_kind in {"product_trend", "product_creators"}:
                pid = query.get("product_id")
                src_q = query.get("product_id_from_query")
                expected = bound
                if src_q is not None:
                    src = completed[src_q]
                    prods = _extract_products(src)
                    if not prods:
                        raise ValueError("PRODUCT_BINDING_SOURCE_EMPTY")
                    if len(prods) != 1 or not _binding_complete(src):
                        raise ValueError("PRODUCT_BINDING_AMBIGUOUS")
                    product = prods[0]
                    expected = product
                    if bound and product.get("region") == bound["region"] and product.get("id") != bound["id"]:
                        raise ValueError("PRODUCT_BINDING_ID_MISMATCH")
                    if query.get("region") and product.get("region") != query["region"]:
                        raise ValueError("PRODUCT_BINDING_MARKET_MISMATCH")
                    pid = product.get("id")
                    if not isinstance(pid, str) or not pid.strip():
                        raise ValueError("PRODUCT_BINDING_ID_MISSING")
                elif bound:
                    if query.get("region") and query["region"] != bound["region"]:
                        raise ValueError("PRODUCT_BINDING_MARKET_MISMATCH")
                    if pid is not None and pid != bound["id"]:
                        raise ValueError("PRODUCT_BINDING_ID_MISMATCH")
                    pid = bound["id"]
                if not isinstance(pid, str) or not pid.strip():
                    raise ValueError("PRODUCT_BINDING_ID_MISSING")
                is_trend = tool_kind == "product_trend"
                limit = (query.get("trend_days") or 30) if is_trend else (query.get("creator_limit") or 20)
                key = cache_key(query, product_id=pid, limit=limit, bound=bound if bound and pid == bound["id"] else None)
                if key in previous:
                    return name, dict(previous[key]), key, True
                if is_trend:
                    resp = dict(await budget.run(lambda: tools.get_product_trend(pid, days=limit)))
                else:
                    resp = dict(await budget.run(lambda: tools.get_product_creators(pid, limit=limit)))
                product = resp.get("product")
                if resp.get("code") == "PRODUCT_NOT_FOUND":
                    raise ValueError("PRODUCT_BINDING_SOURCE_EMPTY")
                if not isinstance(product, Mapping) or product.get("id") != pid or resp.get("productId", pid) != pid:
                    raise ValueError("PRODUCT_BINDING_ID_MISMATCH")
                market = query.get("region") or (expected or {}).get("region")
                if market and product.get("region") != market:
                    raise ValueError("PRODUCT_BINDING_MARKET_MISMATCH")
                if expected and any(expected.get(field) is not None and product.get(field) != expected[field]
                                    for field in ("source", "factVersion", "categoryVersion")):
                    raise ValueError("PRODUCT_BINDING_VERSION_MISMATCH")
                items = resp.get("points" if is_trend else "creators")
                if not isinstance(items, list) or (is_trend and resp.get("days") != limit) or (not is_trend and len(items) > limit):
                    raise ReadFailure("TOOL_RESPONSE_INVALID")
                return name, {**resp, "_kind": tool_kind, "productId": pid}, key, False

            if bound and query.get("region") == bound["region"]:
                if query.get("category_from_query") and _catalog_arguments(query, completed)["category"] != bound.get("category"):
                    raise ValueError("CATEGORY_BINDING_CATEGORY_INVALID")
                key = cache_key(query, bound=bound)
                return name, {"products": [dict(bound)]}, key, key in previous

            arguments, key = catalog[name]
            if key in previous:
                return name, dict(previous[key]), key, True
            if batch is not None and name in positions:
                # A malformed market group does not invalidate other groups from the same verified batch.
                selected = choices.get(name)
                required = selection["required"]
                if selected:
                    required = list(dict.fromkeys([*selected["requiredMetrics"], *required]))
                # Re-screen every visible candidate under the current filters. The pinned selection retains
                # its original, verified checks and must still match the same identity, facts and metrics.
                group = candidate_group(arguments, await batch, positions[name], selection["days"], required)
                if selected:
                    group = _chosen_group(group, selected, arguments)
                return name, group, key, False
            result = dict(await budget.run(lambda: tools.search_products(arguments)))
            entries = result.get("products", result.get("data"))
            if isinstance(entries, Mapping):
                entries = entries.get("products")
            if not isinstance(entries, list) or any(not isinstance(entry, Mapping) for entry in entries):
                raise ReadFailure("TOOL_RESPONSE_INVALID")
            return name, result, key, False

        tasks = [asyncio.create_task(execute(name), name=name) for name in ready]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        for name, outcome in zip(ready, outcomes):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception) or isinstance(outcome, PermissionError):
                    raise outcome
                if isinstance(outcome, ReadFailure):
                    failures[name] = str(outcome)
                    del pending[name]
                    continue
                if not isinstance(outcome, (ValueError, KeyError, TypeError, IndexError, ArithmeticError)):
                    raise outcome
                if str(outcome) == "PRODUCT_BINDING_ID_MISSING" and not bound:
                    try:
                        if repair_binding(name, queries, repairs, budget):
                            pending[name] = queries[order.index(name)]
                            continue
                    except ReadFailure as failure:
                        failures[name] = str(failure)
                        del pending[name]
                        continue
                failures[name] = str(outcome) if str(outcome) in {
                    "CATEGORY_BINDING_SOURCE_EMPTY", "CATEGORY_BINDING_CATEGORY_MISSING", "CATEGORY_BINDING_CATEGORY_INVALID",
                    "PRODUCT_BINDING_SOURCE_EMPTY", "PRODUCT_BINDING_ID_MISSING",
                    "PRODUCT_BINDING_AMBIGUOUS", "CATEGORY_BINDING_AMBIGUOUS", "CANDIDATE_SNAPSHOT_CHANGED", "CANDIDATE_CHANGED",
                    "PRODUCT_BINDING_MARKET_MISMATCH", "PRODUCT_BINDING_ID_MISMATCH", "PRODUCT_BINDING_VERSION_MISMATCH",
                } else "TOOL_RESPONSE_INVALID:" + type(outcome).__name__
                del pending[name]
                continue
            name, result, key, was_reused = outcome
            completed[name] = result
            completed_keys[name] = key
            items = (result.get("points") if result.get("_kind") == "product_trend" else
                     result.get("creators") if result.get("_kind") == "product_creators" else _extract_products(result))
            statuses[name] = "SUCCEEDED" if items else "EMPTY"
            cache[key] = result
            if was_reused:
                reused.append(name)
            del pending[name]
    statuses.update({name: failure_kind(code) for name, code in failures.items()})
    return [completed[name] for name in order if name in completed], cache, reused, failures


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _creator_count_request(text: str) -> bool:
    return any(term in text for term in CREATOR_COUNT_TERMS)


def _bind_plan_slots(plan: AgentPlan, explicit: dict[str, Any], *, currency: str | None,
                     previous_region: str | None = None, selected_query: str | None = None,
                     clear_caps: bool = False) -> AgentPlan:
    markets = list(dict.fromkeys(q.region for q in plan.queries if q.region))
    market = explicit.get("region")
    conditional = any(q.query_id == "alternative" and q.depends_on == ["primary"] for q in plan.queries)
    if conditional:
        market = market or plan.queries[0].region
        if not selected_query:
            selected_query = "alternative" if market in markets and market != plan.queries[0].region else "primary"
    # A selection targets its own branch. Moving that branch keeps other markets and their local caps intact.
    moved = previous_region if previous_region in markets else next(iter(markets), None)
    fields = {field: explicit[slot] for slot, field in (
        ("product", "keyword"), ("product_max_price", "max_price"), ("product_currency", "currency")) if slot in explicit}
    queries = []
    for query in plan.queries:
        region = query.region
        if market and (not conditional or query.query_id == selected_query) and (
            len(markets) <= 1 or market not in markets and region == moved
        ):
            region = market
        overrides = {"region": region}
        if query.tool_kind == "product_search":
            if (not market or market == region) and (not conditional or query.query_id == selected_query):
                overrides.update(fields)
                if not market and len(markets) > 1 and previous_region and region != previous_region:
                    overrides.pop("keyword", None)
                if "keyword" in overrides and overrides["keyword"] != query.keyword:
                    overrides["category"] = None
                if "max_price" in fields and fields["max_price"] is None and "currency" not in fields and query.max_price is not None:
                    overrides["currency"] = None
            if clear_caps and query.max_price is not None:
                overrides.update(max_price=None, currency=None)
        elif query.product_id and explicit.get("product_id") and (not market or not region or market == region):
            overrides["product_id"] = explicit["product_id"]
        queries.append({**query.model_dump(), **overrides})
    return AgentPlan.model_validate({
        **plan.model_dump(),
        "queries": queries,
        **{key: explicit.get("product_id") or value for key, value in plan.model_dump().items()
           if key in {"product_detail_id", "product_daily_id", "product_history_id"} and value},
        "target_language": explicit.get("target_language", plan.target_language),
        "budget_max": explicit.get("budget_max", plan.budget_max),
        "budget_currency": explicit.get("budget_currency", currency or plan.budget_currency),
    })


def _active_searches(queries: list[dict[str, Any]], region: str | None, choice: Mapping[str, Any]) -> list[dict[str, Any]]:
    selected = choice.get("query", {}).get("query_id")
    filters = [(q.get("query_id") or f"query-{i}", q) for i, q in enumerate(queries, 1)
               if q.get("tool_kind") == "product_search" and (not region or q.get("region") == region)]
    return [q for key, q in filters if key == selected] or [q for _, q in filters]


def _query_price_limits(queries: list[dict[str, Any]]) -> tuple[float | None, dict[str, tuple[float | None, str | None]]]:
    prices = {q.get("query_id") or f"query-{i}": (q.get("max_price"), q.get("currency"))
              for i, q in enumerate(queries, 1)
              if q.get("ranking_limit") is None and q.get("tool_kind") in (None, "product_search")}
    distinct = set(prices.values())
    if len(distinct) > 1:
        return None, prices
    return next(iter(distinct), (None, None))[0], {}


def upgrade_slot_checkpoint(state: AgentState) -> AgentState:
    """Project three-slot and four-slot checkpoints on read, including resumes that skip plan_request."""
    saved = state.get("slot_values", {})
    plan = state.get("plan", {})
    versions_in_state = state.get("slot_versions", {})
    if (not saved and not plan) or (
        set(SLOT_NAMES) <= saved.keys()
        and set(SLOT_NAMES) <= versions_in_state.keys()
    ):
        return state
    queries = plan.get("queries", [])
    price, local_prices = _query_price_limits(queries)
    inferred = {
        "product_max_price": price,
        "target_language": plan.get("target_language"),
        "budget_max": plan.get("budget_max"),
        "budget_currency": plan.get("budget_currency"),
    }
    if queries:
        first_region = next((query.get("region") for query in queries if query.get("region")), None)
        first_keyword = next((query.get("keyword") for query in queries if query.get("keyword")), None)
        if first_region is not None:
            inferred["region"] = first_region
        inferred["product"] = first_keyword
    else:
        inferred["product_id"] = plan.get("product_history_id") or plan.get("product_detail_id") or plan.get("product_daily_id")
    # Old checkpoints used one field for free text and long catalog IDs.
    if "product_id" not in saved and len(saved.get("product") or "") > 80:
        saved = {**saved, "product": None}
    slots = normalize_slots({**inferred, **saved})
    versions = dict.fromkeys(SLOT_NAMES, 0) | state.get("slot_versions", {})
    dependencies = {name: {slot: snapshot.get(slot, versions[slot]) for slot in SLOT_DEPENDENCIES[name]}
                    for name, snapshot in state.get("conclusion_dependencies", {}).items() if name in SLOT_DEPENDENCIES}
    slot_input = {**slots, "query_prices": local_prices} if local_prices else slots
    return {**state, "slot_values": slots, "slot_versions": versions, "conclusion_dependencies": dependencies,
            "slot_snapshot": _fingerprint(slot_input),
            "input_snapshot": _fingerprint({"request": state.get("user_request"), "slots": slot_input})}


def _dependencies(state: AgentState, conclusion: str) -> dict[str, dict[str, int]]:
    state = upgrade_slot_checkpoint(state)
    return {**state.get("conclusion_dependencies", {}), conclusion: {
        name: state["slot_versions"][name] for name in SLOT_DEPENDENCIES[conclusion]
    }}


def _validate_plan_content(plan: AgentPlan) -> None:
    if plan.create_content != (plan.content_type in {"product_script", "product_media"}):
        raise ValueError("content_type must be product_script or product_media only when create_content is true")


def _extract_products(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    value = result.get("products", result.get("data", []))
    if isinstance(value, dict):
        value = value.get("products", [])
    return [dict(item) for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _quote_amount(quote: Mapping[str, Any]) -> Decimal:
    for key in ("totalAmount", "total_amount", "amount", "estimatedCost", "estimated_cost"):
        value = quote.get(key)
        if value is not None:
            try:
                amount = Decimal(str(value))
            except InvalidOperation as error:
                raise ValueError("quote amount must be numeric") from error
            if not amount.is_finite() or amount < 0:
                raise ValueError("quote amount must be a finite non-negative number")
            return amount
    raise ValueError("quote response is missing a numeric amount")


def _required_identifier(value: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        result = value.get(key)
        if result is not None and str(result).strip():
            return str(result).strip()
    raise ValueError(f"service response is missing identifier ({', '.join(keys)})")
