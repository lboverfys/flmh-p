from __future__ import annotations

import asyncio
import re
import hashlib
import json
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any, Callable

from langgraph.types import Command
from langgraph.graph import START

from flmh_agent.application.workflow import build_workflow, selected_query_region, upgrade_slot_checkpoint
from flmh_agent.config import Settings
from flmh_agent.domain.content import RULE_VERSION, ContentBusinessError, approved_draft_digest, matches_text_task
from flmh_agent.domain.market import choose_market_product, complete_choice
from flmh_agent.domain.models import AgentInput, AgentState, ConfirmationInput, MediaHandoff, RevisionInput
from flmh_agent.domain.media_production import (
    MEDIA_TERMINAL_STATUSES, MediaProductionRequest, explicit_media_options, matches_media_run, media_status,
)
from flmh_agent.domain.planning import (
    PlanningClarification, conflicting_fields, content_requested, explicit_revision_slots, money_fields, revision_fields,
    find_target_language, replacement_bindings, transferable_requirements,
)
from flmh_agent.domain.slots import default_language_for_region, normalize_slots, slot_patch
from flmh_agent.domain.identity import UserIdentity, bind_identity, current_identity, run_resource_key
from flmh_agent.domain.sessions import SessionCursor, SessionNotFoundError, SessionRecord, session_title
from flmh_agent.ports.observability import TraceHandlerFactory
from flmh_agent.ports.coordination import RunCoordinatorPort
from flmh_agent.ports.sessions import SessionDirectoryPort
from flmh_agent.ports.workflow import BiQueryPort, KnowledgeQueryPort, PlannerPort, ProductContentPort
from flmh_agent.resources import complete_cleanup


RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class RunConflictError(RuntimeError):
    pass


class RunNotFoundError(LookupError):
    pass


class AgentApplication:
    def __init__(
        self,
        *,
        settings: Settings,
        planner: PlannerPort,
        checkpointer: Any,
        tool_session_factory: Callable[[], AbstractAsyncContextManager[ProductContentPort]],
        trace_factory: TraceHandlerFactory,
        run_coordinator: RunCoordinatorPort,
        session_directory: SessionDirectoryPort,
        bi_query: BiQueryPort | None = None,
        knowledge_query: KnowledgeQueryPort | None = None,
    ) -> None:
        self.settings = settings
        self.planner = planner
        self.checkpointer = checkpointer
        self.tool_session_factory = tool_session_factory
        self.trace_factory = trace_factory
        self.run_coordinator = run_coordinator
        self.bi_query = bi_query
        self.knowledge_query = knowledge_query
        self.session_directory = session_directory

    async def start(self, run_id: str, request: Mapping[str, Any], *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            return await self._start_locked(run_id, request)

    async def _start_locked(self, run_id: str, request: Mapping[str, Any], *, source: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = AgentInput.model_validate(request)
        normalize_slots(payload.slot_updates)
        state: AgentState = {
            "run_id": run_id,
            "user_request": payload.user_request,
            "original_user_request": payload.user_request,
            "creative_request": payload.user_request,
            "slot_updates": payload.slot_updates,
            "revision": 0,
        }
        if payload.ranking_selection:
            ranking = payload.ranking_selection
            slots = normalize_slots(payload.slot_updates)
            if (payload.candidate_source or not payload.slot_updates.get("region")
                    or ranking.productId != slots["product_id"] or ranking.region != slots["region"]):
                raise ValueError("榜单引用必须与点选的商品和市场一致。")
            state["ranking_selection"] = ranking.model_dump(mode="json")
        omitted = {key for key in ("candidate_source", "ranking_selection") if getattr(payload, key) is None}
        fingerprint_data = payload.model_dump(mode="json", exclude=omitted)
        if source is not None:
            state.update(source)
            fingerprint_data.update(source)
        fingerprint = _request_fingerprint(fingerprint_data)
        graph_config = self._config(run_id)
        graph = self._graph(_DisconnectedTools())
        previous = await graph.aget_state(graph_config)
        if previous.values:
            original = previous.values.get("initial_request_fingerprint", previous.values.get("request_fingerprint"))
            if original != fingerprint:
                raise RunConflictError("run_id already belongs to a different request")
            if _checkpoint_gap(run_id, previous):
                return _snapshot_response(run_id, previous)
            if tuple(previous.next) == ("create_quote",) and previous.values.get("run_id") == run_id:
                async with self._tool_session() as tools:
                    result = await self._graph(tools).ainvoke(None, config=graph_config, **self._production_checkpoint_options())
                return _response(run_id, result)
            return _snapshot_response(run_id, previous)
        if payload.candidate_source:
            ref = payload.candidate_source
            supplied = normalize_slots(payload.slot_updates)
            if (ref.run_id == run_id or source or not supplied["product_id"] or not payload.slot_updates.get("region")
                    or "product" in payload.slot_updates):
                raise ValueError("候选起草需要独立运行、原市场和明确的商品编号。")
            # Read a single immutable checkpoint scoped by the authenticated owner and the displayed revision.
            record = await self.session_directory.find(current_identity().user_id, ref.run_id)
            if record is None or record.deleted_at is not None:
                raise RunNotFoundError("候选来源运行不存在")
            origin = await graph.aget_state(self._config(ref.run_id, trace=False))
            saved = origin.values
            if (origin.next or saved.get("run_id") != ref.run_id or saved.get("revision") != ref.revision
                    or saved.get("query_failures") or saved.get("read_incomplete") or saved.get("input_conflicts")
                    or saved.get("business_code") == "CANDIDATE_REFRESH_REQUIRED"
                    or (saved.get("plan") or {}).get("create_content") or not saved.get("market_decision")):
                raise RunConflictError("原候选运行已变化或未完成，请刷新后重新选择。")
            choice = choose_market_product(saved["market_decision"], supplied["product_id"], supplied["region"], ref.query_id)
            prior = saved.get("market_choices", {}).get(ref.query_id)
            if prior and prior.get("productId") == choice["productId"]:
                if not complete_choice(prior):
                    raise RunConflictError("原商品选择缺少可核对的依据，请刷新后重新选择。")
                choice = {**prior, "appliedLimit": choice["query"].get("max_price"),
                          "appliedCurrency": choice["query"].get("currency"),
                          "requiredMetrics": list(dict.fromkeys([*prior["requiredMetrics"], *choice["requiredMetrics"]]))}
            state.update(candidate_source=ref.model_dump(), market_choice=choice,
                         market_choices={ref.query_id: choice}, market_decision=saved["market_decision"])
        await self.session_directory.reserve(current_identity().user_id, run_id,
                                             " ".join(payload.user_request.split())[:80])
        state["initial_request_fingerprint"] = state["request_fingerprint"] = fingerprint
        async with self._tool_session() as tools:
            graph = self._graph(tools)
            result = await graph.ainvoke(state, config=graph_config, **self._production_checkpoint_options())
        return _response(run_id, result)

    async def start_new(self, request: Mapping[str, Any], *, identity: UserIdentity | None = None) -> dict[str, Any]:
        run_id = str(uuid4())
        return await self.start(run_id, request, identity=identity)

    async def confirm(self, run_id: str, request: Mapping[str, Any], *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            return await self._confirm_locked(run_id, request)

    async def _confirm_locked(self, run_id: str, request: Mapping[str, Any]) -> dict[str, Any]:
        decision = ConfirmationInput.model_validate(request)
        graph_config = self._config(run_id)
        graph = self._graph(_DisconnectedTools())
        previous = await graph.aget_state(graph_config)
        if not previous.values:
            raise RunNotFoundError("run_id does not exist")
        quote = previous.values.get("quote") or {}
        scope = {"runId": run_id, "revision": decision.expected_revision}
        if (decision.expected_revision is None or previous.values.get("revision") != decision.expected_revision
                or previous.values.get("run_id") != run_id or quote.get("scope") != scope
                or not previous.values.get("budget_ok") or previous.values.get("required_slots")
                or quote.get("quoteId") != decision.quote_id):
            raise RunConflictError("confirmation refers to a stale or different quote")
        current = previous.values.get("confirmation", {}).get("confirmed")
        if "request_confirmation" not in previous.next:
            if current is decision.confirmed:
                if not previous.next:
                    return _snapshot_response(run_id, previous)
                if decision.confirmed and set(previous.next) <= {
                    "confirm_quote", "submit_content_task", "submit_media_run", "read_task_status", "read_media_status", "summarize",
                }:
                    return await self._resume_locked(run_id, previous)
            raise RunConflictError("run is not waiting for this confirmation")
        if decision.confirmed and _checkpoint_gap(run_id, previous):
            return _snapshot_response(run_id, previous)
        if decision.confirmed and not _valid_pending_quote(previous.values, run_id):
            raise RunConflictError("quote expired or stale; obtain a new quote")
        async with self._tool_session() as tools:
            graph = self._graph(tools)
            result = await graph.ainvoke(
                Command(resume={"confirmed": decision.confirmed}),
                config=graph_config, **self._production_checkpoint_options(),
            )
        return _response(run_id, result)

    async def retry(self, run_id: str, *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            graph_config = self._config(run_id)
            graph = self._graph(_DisconnectedTools())
            previous = await graph.aget_state(graph_config)
            if not previous.values:
                raise RunNotFoundError("run_id does not exist")
            return await self._resume_locked(run_id, previous)

    async def _resume_locked(self, run_id: str, previous: Any) -> dict[str, Any]:
        if _checkpoint_gap(run_id, previous):
            return _snapshot_response(run_id, previous)
        graph_config = self._config(run_id)
        if "request_confirmation" in previous.next:
            raise RunConflictError("waiting for confirmation; use the confirmation endpoint")
        if previous.values.get("read_incomplete"):
            return _snapshot_response(run_id, previous)
        failed_queries = previous.values.get("query_failures")
        if not previous.next and not failed_queries:
            return await self._refresh_task(run_id, previous)
        async with self._tool_session() as tools:
            graph = self._graph(tools, recover_submission=True)
            write_options = self._production_checkpoint_options()
            if write_options and "plan_request" in previous.next:
                # Planning failed or was interrupted. Its replacement plan may be read-only.
                result = await graph.ainvoke(None, config=graph_config, interrupt_before=["create_quote"])
                if result.get("required_slots") or not result["plan"]["create_content"]:
                    return _response(run_id, result)
                previous = await graph.aget_state(graph_config)
                if "create_quote" not in previous.next:
                    return _snapshot_response(run_id, previous)
            elif failed_queries:
                await graph.aupdate_state(graph_config, {"query_failures": {}, "error": "", "required_slots": []},
                                          as_node="plan_request")
            read_only_tail = {"read_task_status", "read_media_status", "summarize"}
            can_write = previous.values.get("plan", {}).get("create_content") and (
                failed_queries or any(step not in read_only_tail for step in previous.next))
            options = write_options if can_write else {}
            result = await graph.ainvoke(None, config=graph_config, **options)
        return _response(run_id, result)

    async def get(self, run_id: str, *, identity: UserIdentity | None = None) -> dict[str, Any] | None:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            graph = self._graph(_DisconnectedTools())
            snapshot = await graph.aget_state(self._config(run_id, trace=False))
            if not snapshot.values:
                return None
            return await self._refresh_task(run_id, snapshot)

    async def observe(self, run_id: str, *, identity: UserIdentity | None = None) -> dict[str, Any] | None:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity, synchronize=False):
            snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
            return _snapshot_response(run_id, snapshot) if snapshot.values else None

    async def list_sessions(self, *, limit: int = 20, cursor: str | None = None,
                            identity: UserIdentity | None = None) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("session page size must be between 1 and 50")
        owner = identity or current_identity()
        return (await self.session_directory.list(owner.user_id, limit, SessionCursor.decode(cursor))).view()

    async def get_session(self, run_id: str, *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity, synchronize=False) as record:
            snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
            if snapshot.values:
                record = await self._synchronize_snapshot(run_id, snapshot, record)
            if record is None:
                raise RunNotFoundError("session does not exist")
            return {"session": record.view(), "run": _snapshot_response(run_id, snapshot) if snapshot.values else None}

    async def rename_session(self, run_id: str, title: str, expected_version: int,
                             *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        _validate_session_version(expected_version)
        title = session_title(title)
        async with self._run_scope(run_id, identity, synchronize=False) as record:
            await self._ensure_session(run_id, record)
            return (await self.session_directory.rename(current_identity().user_id, run_id, title, expected_version)).view()

    async def delete_session(self, run_id: str, expected_version: int,
                             *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        _validate_session_version(expected_version)
        async with self._run_scope(run_id, identity, synchronize=False, allow_deleted=True) as record:
            await self._ensure_session(run_id, record)
            return (await self.session_directory.delete(current_identity().user_id, run_id, expected_version)).view()

    async def _ensure_session(self, run_id: str, record: SessionRecord | None) -> SessionRecord:
        if record is not None:
            return record
        snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
        if not snapshot.values:
            raise RunNotFoundError("session does not exist")
        return await self._synchronize_snapshot(run_id, snapshot, record)

    async def _synchronize_snapshot(self, run_id: str, snapshot: Any, record: SessionRecord | None) -> SessionRecord:
        owner = current_identity().user_id
        if not snapshot.values.get("user_request"):
            if record is not None:
                return record
            raise RunConflictError("历史运行缺少原始请求，请补充信息后重新发起")
        if record is None:
            title = " ".join(snapshot.values["user_request"].split())[:80]
            await self.session_directory.reserve(owner, run_id, title)
        result = _snapshot_response(run_id, snapshot)
        preview = " ".join((result["summary"] or snapshot.values["user_request"]).split())[:280]
        return await self.session_directory.synchronize(owner, run_id, preview, result["status"])

    async def _synchronize_session(self, run_id: str, record: SessionRecord | None) -> None:
        snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
        if snapshot.values:
            await self._synchronize_snapshot(run_id, snapshot, record)

    async def revise(self, run_id: str, request: Mapping[str, Any], *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        revision = RevisionInput.model_validate(request)
        normalize_slots(revision.slot_updates)
        async with self._run_scope(run_id, identity):
            graph_config = self._config(run_id)
            previous = await self._graph(_DisconnectedTools()).aget_state(graph_config)
            if not previous.values:
                raise RunNotFoundError("run_id does not exist")
            if not previous.values.get("user_request") or previous.values.get("run_id") != run_id:
                raise RunConflictError("历史运行缺少可核对的输入，请补充信息后重新发起")
            if previous.values.get("revision") != revision.expected_revision:
                raise RunConflictError("revision changed; reload the current run before editing")
            values = upgrade_slot_checkpoint(previous.values)
            media = values.get("media_run")
            if media and (previous.next or _checkpoint_gap(run_id, previous)):
                raise RunConflictError("请先核实原媒体运行与报价")
            if values.get("content_task") or values.get("task_status") or (not media and (
                values.get("confirmed_quote") or values.get("confirmation", {}).get("confirmed") is True
                or set(previous.next).intersection({"confirm_quote", "submit_content_task", "submit_media_run"})
            )):
                raise RunConflictError("confirmed production cannot be rewritten; create a new run")
            media_updates = revision.media_updates.model_dump(exclude_none=True)
            if media_updates and values.get("plan", {}).get("content_type") != "product_media":
                raise ValueError("media_updates require an existing product_media plan")
            text = revision.user_request or ""
            plan = values.get("plan", {})
            current_slots = values.get("slot_values", {})
            if revision.creative_requirements is not None and (
                not values.get("creative_confirmation") or values.get("source_task_id") or text
            ):
                raise ValueError("只有换品待确认时可以单独补充本次创作要求。")
            try:
                parsed = revision_fields(text, plan["create_content"]) if text and plan else {}
                creation = plan.get("create_content", False) if parsed else content_requested(text)
                money = money_fields(text, creation) if text else {}
                conflicts = conflicting_fields(text, revision.slot_updates, creation) if text else set()
                replacement = replacement_bindings(text, current_slots) if text and not parsed else {}
                language = find_target_language(text) if text and "target_language" not in revision.slot_updates else None
            except PlanningClarification as clarification:
                # Reject an ambiguous edit without invalidating a still usable quote.
                return {**_snapshot_response(run_id, previous), "status": "needs_input",
                        "requiredSlots": clarification.fields, "error": str(clarification),
                        "confirmationRequest": None, "quote": {}}
            rerun = bool(re.fullmatch(r"(?:请)?(?:重跑|重试)(?:失败的?)?(?:图片|视频|媒体|任务|节点|子图|流程)?[。！!]?", text))
            contextual_media_edit = bool(plan.get("content_type") == "product_media" and (
                media or values.get("media_origin_run") or media_updates or revision.slot_updates or parsed or rerun
                or revision.creative_requirements is not None
                or text and re.search(r"改为|改成|修改为|修改成|调整为|调整成|提示词|时长|比例", text)
            ))
            if contextual_media_edit and text:
                parsed = {**explicit_revision_slots(text), **money_fields(text, True), **parsed}
                media_updates = {**explicit_media_options(text).model_dump(exclude_none=True), **media_updates}
                if not (parsed or media_updates or revision.slot_updates or rerun):
                    raise ValueError("media revision requires explicit product, region, price, budget or media fields; arbitrary text is not a video prompt")
            user_request = values["user_request"] if parsed or contextual_media_edit else text or values["user_request"]
            supplied = {**parsed, **revision.slot_updates}
            inherited = dict(values.get("slot_overrides", {}))
            if user_request != values["user_request"]:
                conflicts.update(k for k, value in replacement.items() if k in supplied and normalize_slots(supplied)[k] != value)
                supplied = {**replacement, **supplied}
                if "target_language" not in supplied and language:
                    inherited.pop("target_language", None)
                if "product" in replacement or replacement.get("product_id"):
                    inherited.pop("product", None)
                for amount, unit in (("product_max_price", "product_currency"), ("budget_max", "budget_currency")):
                    if amount in money:
                        inherited.pop(amount, None)
                        inherited.pop(unit, None)
            else:
                conflicts.update(set(values.get("input_conflicts", [])) - supplied.keys())
            patch = normalize_slots(supplied)
            updates = slot_patch(current_slots, supplied)
            if "input_conflicts" not in values:
                # Older selections filled this slot from the product price without a user-specified cap unit.
                inherited.pop("product_currency", None)
                if "product_currency" in supplied:
                    updates["product_currency"] = patch["product_currency"]
                elif (supplied.get("product_max_price", current_slots.get("product_max_price")) is not None
                      or "product_max_price" not in supplied and any(q.get("max_price") is not None for q in plan.get("queries", []))):
                    conflicts.add("product_currency")
            for field in supplied:
                if field in values.get("input_conflicts", []) or field in conflicts or (
                    user_request != values["user_request"] and field not in inherited
                ):
                    updates[field] = patch[field]
            searches = [q for q in plan.get("queries", []) if q.get("tool_kind") == "product_search"]
            requested_region = patch["region"] if supplied.get("region") else None
            clear_all = all(k in supplied and supplied[k] is None for k in ("product_max_price", "product_currency"))
            prior_query = (values.get("market_choice") or {}).get("query", {}).get("query_id")
            if requested_region and len(searches) > 1 and user_request == values["user_request"]:
                targets = [q for q in searches if q.get("region") == requested_region]
                if len(targets) == 1 and not conflicts and not values.get("input_conflicts"):
                    for field, key in (("product_max_price", "max_price"), ("product_currency", "currency")):
                        if field in supplied and not clear_all:
                            value = patch[field]
                            if value == targets[0].get(key):
                                updates.pop(field, None)
                            else:
                                updates[field] = value
                if targets and requested_region != current_slots.get("region"):
                    for field in ("product", "product_max_price", "product_currency"):
                        inherited.pop(field, None)
                if {"product", "product_max_price", "product_currency"}.intersection(updates):
                    updates["region"] = requested_region
            if supplied.get("region") and not values.get("slot_overrides", {}).get("region") and (
                updates.get("product_id") or current_slots.get("product_id") or "region" in values.get("required_slots", [])
            ):
                # An inferred default does not qualify as a confirmed market for an explicit ID.
                updates["region"] = requested_region
            if "product_max_price" in supplied:
                capped = [q for q in searches if q.get("max_price") is not None]
                scope = updates.get("region", inherited.get("region"))
                scoped_caps = [q for q in capped if clear_all or not scope or q.get("region") == scope]
                if not clear_all and prior_query and any(q.get("query_id") == prior_query for q in searches):
                    scoped_caps = [q for q in scoped_caps if q.get("query_id") == prior_query]
                if supplied["product_max_price"] is None and (scoped_caps or not searches and current_slots.get("product_max_price") is not None):
                    # A null amount paired with a null unit clears all market caps, even on a selected branch.
                    updates["product_max_price"] = None
                    if clear_all or not scope and "product_currency" not in supplied:
                        updates["product_currency"] = None
                    elif "product_currency" not in supplied:
                        inherited.pop("product_currency", None)
                elif (updates.get("product_max_price") is not None and "product_currency" not in supplied
                      and not (updates.get("region") or inherited.get("region"))
                      and len({q.get("currency") for q in capped}) > 1):
                    conflicts.add("product_currency")
            binding_changed = any(key in updates and updates[key] != current_slots.get(key)
                                  for key in ("product_id", "region", "product"))
            if values.get("source_task_id") and (binding_changed or user_request != values["user_request"]):
                raise RunConflictError("转交运行必须沿用原成稿与商品，换品或更改市场需要重新选品并生成成稿")
            previous_options = {key: value for key, value in (plan.get("media_options") or {}).items() if value is not None}
            current_media = {**(values.get("media_request") or {}), **previous_options}
            media_updates = {key: value for key, value in media_updates.items() if value != current_media.get(key)}
            choice = values.get("market_choice", {})
            choices = dict(values.get("market_choices", {}))
            candidate_source = values.get("candidate_source", {})
            decision = values.get("market_decision", {})
            if values.get("business_code") == "CANDIDATE_REFRESH_REQUIRED" and "product_id" in supplied and not supplied["product_id"]:
                choices = {}
                choice = {}
                candidate_source = {}
                updates["product_id"] = None
            if revision.candidate_query_id and (not decision or not supplied.get("product_id")):
                raise ValueError("候选选择必须提供当前查询的商品编号。")
            if (updates.get("product_id") or revision.candidate_query_id and
                    revision.candidate_query_id != choice.get("query", {}).get("query_id")) and decision and not candidate_source:
                if "region" in supplied and not supplied["region"]:
                    raise ValueError("选定商品时请同时提供市场")
                updates["product_id"] = supplied["product_id"]
                choice = choose_market_product(decision, updates["product_id"],
                                               requested_region,
                                               revision.candidate_query_id)
                choices[choice["query"]["query_id"]] = choice
                updates["region"] = choice["region"]
                if choice["region"] != current_slots.get("region") or prior_query != choice["query"]["query_id"]:
                    for field in ("product", "product_max_price", "product_currency"):
                        inherited.pop(field, None)
            elif binding_changed:
                if choice and updates.get("product_id", current_slots.get("product_id")):
                    raise ValueError("更换候选商品或市场前，请先清空原商品编号并刷新候选。")
                if choice:
                    choices.pop(choice["query"]["query_id"], None)
                choice = {}
                candidate_source = {}
            if user_request != values["user_request"]:
                # A new creative request may retain the selected product but never bypass its evidence.
                choices = {choice["query"]["query_id"]: choice} if choice and complete_choice(choice) else {}
            if "product" in updates and current_slots.get("product_id") and "product_id" not in updates:
                raise ValueError("更换搜索词时请清空原商品编号，或同时选择新编号")
            if (updates.get("product_id") and updates["product_id"] != current_slots.get("product_id")
                    and not choice and "product" not in supplied and current_slots.get("product")):
                # Direct replacement is not a selection from the old search.
                updates["product"] = None
            changed_item = bool(
                ("product_id" in updates and current_slots.get("product_id") and updates["product_id"] != current_slots["product_id"])
                or ("product" in updates and current_slots.get("product") and updates["product"] != current_slots["product"])
                or ("region" in updates and current_slots.get("region") and updates["region"] != current_slots["region"])
                or (choice and updates.get("product_id") and len({q.get("region") for q in plan.get("queries", [])
                                                                if q.get("tool_kind") == "product_search"}) > 1)
            )
            if changed_item and revision.creative_requirements is not None:
                raise ValueError("请先完成商品和市场的修订，再确认当前创作要求。")
            creative = values.get("creative_request", values["user_request"])
            clarify = values.get("creative_confirmation", False)
            if user_request != values["user_request"]:
                creative, clarify = user_request, False
            elif revision.creative_requirements is not None:
                creative, clarify = revision.creative_requirements, False
            elif plan.get("create_content") and not values.get("source_task_id") and (
                changed_item or "creative_request" not in values and values.get("revision", 0) > 0
            ):
                old_names = {current_slots.get("product"), current_slots.get("product_id"),
                             values.get("selected_product", {}).get("title")}
                old_names.update(q.get("keyword") for q in plan.get("queries", []))
                creative, uncertain = transferable_requirements(
                    creative, {name for name in old_names if name}, plan["content_type"] == "product_media"
                )
                clarify = clarify or uncertain or any(k in previous_options and k not in media_updates
                                                      for k in ("image_prompt", "video_prompt"))
            overrides = {**inherited, **updates}
            currency = values.get("budget_currency_override") if user_request == values["user_request"] else None
            if "budget_currency" in updates:
                currency = updates["budget_currency"]
            needs_requote = (bool(values.get("quote")) and not media and not _valid_pending_quote(values, run_id)
                             or plan.get("create_content") and not media and "effective_requirements" not in values
                             or bool(values.get("content_brief")) and not media and values["content_brief"].get("rule_version") != RULE_VERSION
                             or "quote" in values.get("required_slots", [])
                             or values.get("business_code") == "PRODUCT_FACTS_CHANGED")
            if (not needs_requote and user_request == values["user_request"] and not updates and not media_updates
                    and revision.creative_requirements is None
                    and conflicts == set(values.get("input_conflicts", []))
                    and not (media and rerun)):
                return _snapshot_response(run_id, previous)
            state = {"run_id": run_id, "user_request": user_request, "slot_updates": updates, "budget_currency_override": currency,
                     "original_user_request": values.get("original_user_request", values["user_request"]),
                     "creative_request": creative, "creative_confirmation": clarify,
                     "market_choice": choice, "market_choices": choices, "candidate_source": candidate_source,
                     "ranking_selection": (values.get("ranking_selection", {}) if
                         overrides.get("product_id") == values.get("ranking_selection", {}).get("productId") else {}),
                     "slot_overrides": inherited, "input_conflicts": sorted(conflicts),
                     "revision": revision.expected_revision + 1}
            fingerprint_input = {"user_request": user_request, "slot_updates": overrides}
            if creative != user_request:
                fingerprint_input["creative_request"] = creative
            if currency:
                fingerprint_input["budget_currency"] = currency
            async with self._tool_session() as tools:
                if contextual_media_edit:
                    origin = media or values.get("media_origin_run")
                    prior_context = values.get("media_revision_context", {})
                    quoted_request = values.get("media_request")
                    base_request = dict(quoted_request or prior_context.get("request", {}))
                    base_slots = prior_context.get("slots", values.get("slot_values", {}))
                    if quoted_request:
                        base_slots = {**values["slot_values"], "region": selected_query_region(values)}
                    base_request.pop("origin_run_id", None)
                    if origin:
                        saved_origin = origin
                        origin = media_status(await tools.get_media_run(origin["runId"]), origin["runId"])
                        if (media and not matches_media_run(values, origin)
                                or not saved_origin.get("inputFingerprint") or not saved_origin.get("quoteId")
                                or any(origin.get(key) != saved_origin[key] for key in ("inputFingerprint", "quoteId"))):
                            raise RunConflictError("原媒体运行与已保存的报价或输入不符")
                        if origin["status"] == "SUBMISSION_UNKNOWN" or any(
                            node.get("status") == "SUBMISSION_UNKNOWN" for node in origin.get("nodes", [])
                        ):
                            raise RunConflictError("submission outcome is unknown; verify before revising")
                        if origin["status"] != "FAILED":
                            raise RunConflictError("media production cannot be rewritten; only verified FAILED runs support revision")
                        if media:
                            source = origin["input"]
                            base_request = MediaProductionRequest(
                                product_id=source["productId"], image_prompt=source["imagePrompt"],
                                video_prompt=source["videoPrompt"], aspect_ratio=source["aspectRatio"],
                                duration_seconds=source["durationSeconds"], budget_max=plan["budget_max"],
                            ).model_dump(mode="json")
                    if changed_item:
                        previous_options = {k: v for k, v in previous_options.items() if k in {"aspect_ratio", "duration_seconds"}}
                    media_updates = {**previous_options, **media_updates}
                    if changed_item or "target_language" in updates or revision.creative_requirements is not None:
                        # Rebuild generated prompts using the new brief. Keep only explicit media choices.
                        base_request = {}
                    state.update({
                        "slot_updates": updates,
                        "media_origin_run": origin or {},
                        "media_revision_context": {
                            "request": base_request, "slots": base_slots, "plan": plan, "updates": media_updates,
                            "budget_currency": updates.get("budget_currency", plan.get("budget_currency")),
                        },
                    })
                    fingerprint_input["media_updates"] = media_updates
                else:
                    state.update({"media_revision_context": {}, "media_origin_run": {}})
                state["request_fingerprint"] = _request_fingerprint(fingerprint_input)
                if not media and (values.get("quote") or "create_quote" in previous.next):
                    scope = {"runId": run_id, "revision": revision.expected_revision}
                    quote = values.get("quote", {})
                    if quote and quote.get("scope") != scope:
                        raise RunConflictError("legacy quote has no verified run binding; start a new run")
                    closed = await tools.invalidate_quote(scope, quote.get("quoteId"))
                    if closed.get("status") != "CANCELLED":
                        raise RuntimeError("previous quote was not invalidated")
                state.update(quote={}, confirmation_request={}, budget_ok=False, confirmation={}, confirmed_quote={},
                             idempotency_key="", media_run={}, media_status={}, read_incomplete=False, query_failures={})
                graph = self._graph(tools)
                await graph.aupdate_state(graph_config, state, as_node=START)
                result = await graph.ainvoke(None, config=graph_config, **self._production_checkpoint_options())
            return _response(run_id, result)

    async def _refresh_task(self, run_id: str, snapshot: Any) -> dict[str, Any]:
        if snapshot.next or _checkpoint_gap(run_id, snapshot):
            return _snapshot_response(run_id, snapshot)
        media = snapshot.values.get("media_run")
        if media:
            if snapshot.values.get("media_status", {}).get("status") in MEDIA_TERMINAL_STATUSES:
                return _snapshot_response(run_id, snapshot)
            async with self._tool_session() as tools:
                current = media_status(await tools.get_media_run(media["runId"]), media["runId"])
                return await self._save_media_status(run_id, tools, snapshot.values, current)
        task = snapshot.values.get("content_task") or {}
        status = snapshot.values.get("task_status", {}).get("status")
        if (not task or status in {"CANCELLED", "CONTENT_BLOCKED"}
                or status == "FAILED" and not _can_retry_task(snapshot.values["task_status"])
                or status == "SUCCEEDED" and snapshot.values["task_status"].get("submissionStatus")):
            return _snapshot_response(run_id, snapshot)
        task_id = task["taskId"]
        async with self._tool_session() as tools:
            return await self._save_task_status(run_id, tools, snapshot.values, await tools.get_task(task_id))

    async def text_action(self, run_id: str, action: str, *, expected_attempt: int | None = None,
                          identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
            if not snapshot.values:
                raise RunNotFoundError("run_id does not exist")
            task = snapshot.values.get("content_task") or {}
            current = snapshot.values.get("task_status") or task
            task_id = task.get("taskId")
            if (snapshot.next or _checkpoint_gap(run_id, snapshot) or not task_id or not matches_text_task(snapshot.values, current)
                    or snapshot.values.get("media_run") or not task.get("quoteId")
                    or current.get("quoteId") != task["quoteId"]
                    or snapshot.values.get("confirmed_quote", {}).get("quoteId") != task["quoteId"]
                    or snapshot.values.get("confirmation", {}).get("confirmed") is not True):
                raise RunConflictError("a confirmed text task is required")
            async with self._tool_session() as tools:
                if action == "verify":
                    updated = await tools.verify_task(task_id)
                elif action == "retry" and _can_retry_task(current) and current.get("attempt") == expected_attempt:
                    updated = await tools.retry_task(task_id, current["requestFingerprint"], current["attempt"])
                else:
                    raise RunConflictError("only a verified non-acceptance of the current attempt can be retried")
                return await self._save_task_status(run_id, tools, snapshot.values, updated)

    async def _save_task_status(self, run_id: str, tools: ProductContentPort, state: Mapping[str, Any],
                                current: Mapping[str, Any]) -> dict[str, Any]:
        if not matches_text_task(state, current):
            raise RunConflictError("content task response does not match the original submission")
        if current == state.get("task_status"):
            return _response(run_id, state)
        graph = self._graph(tools)
        config = self._config(run_id, trace=False)
        await graph.aupdate_state(config, {"task_status": dict(current)}, as_node="read_task_status")
        return _response(run_id, await graph.ainvoke(None, config, **self._production_checkpoint_options()))

    async def advance_media(self, run_id: str, *, verify: bool = False, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        async with self._run_scope(run_id, identity):
            snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
            if not snapshot.values:
                raise RunNotFoundError("run_id does not exist")
            media = snapshot.values.get("media_run")
            if (snapshot.next or _checkpoint_gap(run_id, snapshot) or not media or not media.get("quoteId")
                    or snapshot.values.get("confirmed_quote", {}).get("quoteId") != media["quoteId"]
                    or snapshot.values.get("confirmation", {}).get("confirmed") is not True):
                raise RunConflictError("a confirmed media run must finish its current Agent step first")
            async with self._tool_session() as tools:
                current = media_status(await tools.get_media_run(media["runId"]), media["runId"])
                if not matches_media_run(snapshot.values, current):
                    raise RunConflictError("媒体回执与原报价不一致，请先核实")
                if current["status"] in MEDIA_TERMINAL_STATUSES:
                    return await self._save_media_status(run_id, tools, snapshot.values, current)
                if verify:
                    storage_only = any(node.get("status") in {"GENERATED", "VIDEO_GENERATED"}
                                       for node in current.get("nodes", []))
                    if current["status"] != "SUBMISSION_UNKNOWN" and not storage_only:
                        raise RunConflictError("only an unknown submission or an unstored result can be verified")
                    result = await tools.verify_media_run(media["runId"])
                else:
                    if current["status"] == "SUBMISSION_UNKNOWN":
                        raise RunConflictError("submission outcome is unknown; verify before advancing")
                    result = await tools.advance_media_run(media["runId"])
                return await self._save_media_status(run_id, tools, snapshot.values, media_status(result, media["runId"]))

    async def _save_media_status(self, run_id: str, tools: ProductContentPort, state: Mapping[str, Any],
                                 current: dict[str, Any]) -> dict[str, Any]:
        if not matches_media_run(state, current):
            raise RunConflictError("媒体回执与原报价或节点不符，请先核实")
        if current == state.get("media_status"):
            return _response(run_id, state)
        graph = self._graph(tools)
        config = self._config(run_id, trace=False)
        await graph.aupdate_state(config, {"media_status": current}, as_node="read_media_status")
        return _response(run_id, await graph.ainvoke(None, config, **self._production_checkpoint_options()))

    async def handoff_media(self, run_id: str, request: Mapping[str, Any] | None = None, *, identity: UserIdentity | None = None) -> dict[str, Any]:
        self._validate_run_id(run_id)
        req = MediaHandoff.model_validate(request or {}).model_dump(exclude_none=True)
        user = identity or current_identity()
        if req.get("new_run_id") == run_id:
            raise RunConflictError("source and media runs must be different")
        async with self._run_scope(run_id, user, synchronize=False):
            snapshot = await self._graph(_DisconnectedTools()).aget_state(self._config(run_id, trace=False))
            if not snapshot.values:
                raise RunNotFoundError("run_id does not exist")
            values = upgrade_slot_checkpoint(snapshot.values)
            task = values.get("content_task") or {}
            final = values.get("task_status") or task
            task_id = task.get("taskId")
            digest = _handoff_digest(run_id, values, final)
            if snapshot.next or _checkpoint_gap(run_id, snapshot) or not digest:
                raise RunConflictError("请先刷新原任务，仅可转交已通过本次核验的稿件")
            async with self._tool_session() as tools:
                current = await tools.get_task(task_id)
            if (_handoff_digest(run_id, values, current) != digest or current.get("attempt") != final.get("attempt")
                    or current["claimReview"]["evidenceVersion"] != final["claimReview"]["evidenceVersion"]):
                raise RunConflictError("原稿或核验依据已变化，请重新核对")
            raw_script = current["generatedContent"]
            source = {"source_run_id": run_id, "source_task_id": task_id, "source_content_sha256": digest}
            if values.get("ranking_selection"):
                source["ranking_selection"] = values["ranking_selection"]
            selected = dict(values.get("selected_product") or {})
            product_id = selected.get("id")
            if not product_id or current.get("productId") != product_id or req.get("product_id", product_id) != product_id:
                raise RunConflictError("media handoff must use the product bound to the source script")
            plan = values.get("plan") or {}
            region = (
                selected_query_region(values)
                if plan.get("queries")
                else values.get("slot_values", {}).get("region") or self.settings.agent_default_region
            )
            slots = dict(values.get("slot_values") or {})
            budget = req.get("budget_max")
            if budget is None:
                budget = slots.get("budget_max")
            if budget is None:
                budget = plan.get("budget_max")
            budget_num = normalize_slots({"budget_max": budget})["budget_max"]
            budget_currency = req.get("budget_currency", plan.get("budget_currency"))
            aspect_ratio = str(req.get("aspect_ratio") or "9:16")
            if aspect_ratio not in {"1:1", "3:4", "4:3", "9:16", "16:9"}:
                raise ValueError("aspect_ratio must be one of 1:1, 3:4, 4:3, 9:16, 16:9")
            duration = req.get("duration_seconds")
            if duration is None:
                duration = slots.get("duration_seconds")
            if duration is None:
                duration = (plan.get("media_options") or {}).get("duration_seconds")
            if duration is None:
                duration = plan.get("duration_seconds")
            if duration is None:
                duration = 6
            if not isinstance(duration, int) or not 2 <= duration <= 15:
                raise ValueError("duration_seconds must be between 2 and 15")
            title = str(selected.get("title") or product_id)
            compact_script = re.sub(r"[，,；;。\n]+", " ", raw_script).strip()[:220]
            clean_title = re.sub(r"[，,；;。\n]+", " ", title).strip()
            source["handoff_options"] = {
                "aspect_ratio": aspect_ratio, "duration_seconds": duration,
                "image_prompt": req.get("image_prompt") or f"{clean_title} 商业棚拍展示图 参考要点 {compact_script}",
                "video_prompt": req.get("video_prompt") or f"围绕 {clean_title} 拍摄短视频展示画面 卖点参考 {compact_script}",
            }
            slot_updates: dict[str, Any] = {"product_id": product_id, "region": region, "budget_max": budget_num,
                                            "budget_currency": budget_currency}
            slot_updates.update(product_currency=slots.get("product_currency"), product_max_price=slots.get("product_max_price"))
            requested_language = normalize_slots({"target_language": req.get("target_language")})["target_language"]
            slot_updates["target_language"] = (
                requested_language or values.get("content_brief", {}).get("target_language")
                or slots.get("target_language") or plan.get("target_language")
                or default_language_for_region(region, self.settings.agent_region_language_map_json,
                                               self.settings.agent_default_language)
            )
            intent = _request_fingerprint({"owner": user.user_id, **source, "slots": slot_updates,
                                           "parameters": {k: v for k, v in req.items() if k != "new_run_id"}})
            source["handoff_fingerprint"] = intent
            new_run_id = req.get("new_run_id") or f"media-{intent}"
            media_user_request = f"为{region}商品 {product_id} 按已核对的成稿制作图片和视频"
        self._validate_run_id(new_run_id)
        async with self._run_scope(new_run_id, user):
            return await self._start_locked(new_run_id, {"user_request": media_user_request, "slot_updates": slot_updates}, source=source)

    def _graph(self, tools: ProductContentPort, *, recover_submission: bool = False):
        return build_workflow(
            recover_submission=recover_submission,
            planner=self.planner,
            tools=tools,
            bi_query=self.bi_query,
            bi_principal=current_identity().role,
            knowledge_query=self.knowledge_query,
            checkpointer=self.checkpointer,
            settings=self.settings,
        )

    def _tool_session(self) -> _LazyToolSession:
        return _LazyToolSession(self.tool_session_factory)

    def _production_checkpoint_options(self) -> dict[str, Any]:
        return {"durability": "sync"} if self.settings.checkpointer_backend == "postgres" else {}

    @asynccontextmanager
    async def _run_scope(self, run_id: str, identity: UserIdentity | None, *, synchronize: bool = True,
                         allow_deleted: bool = False):
        user = identity or current_identity()
        with bind_identity(user):
            async with self.run_coordinator.acquire(run_resource_key(user, run_id)):
                record = await self.session_directory.find(user.user_id, run_id)
                if record is not None and record.deleted_at is not None and not allow_deleted:
                    raise RunNotFoundError("run does not exist")
                original = None
                try:
                    yield record
                except ContentBusinessError as failure:
                    original = failure
                    if failure.status == 409:
                        raise RunConflictError(failure.code) from failure
                    raise
                except SessionNotFoundError as failure:
                    original = failure
                    raise RunNotFoundError("session does not exist") from failure
                except BaseException as failure:
                    original = failure
                    raise
                finally:
                    if synchronize:
                        await complete_cleanup(self._synchronize_session(run_id, record), original)

    def _config(self, run_id: str, *, trace: bool = True) -> dict[str, Any]:
        config: dict[str, Any] = {
            "configurable": {"thread_id": run_resource_key(current_identity(), run_id)},
            "recursion_limit": 32,
        }
        handler = self.trace_factory.create() if trace else None
        if handler is not None:
            config["callbacks"] = [handler]
        return config

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise ValueError("run_id must be 1 to 128 letters, digits, dots, underscores, colons, or hyphens")


class _DisconnectedTools:
    async def product_versions(self) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def product_candidates(self, filters: list[dict[str, Any]], days: int) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def search_products(self, query: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_product_history(self, product_id: str, *, limit: int = 30, before_version: int | None = None) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_creator_observations(self, product_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_product_detail(self, product_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_product_daily(self, product_id: str, source: str, *, limit: int = 30, before_date: str | None = None) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_product_trend(self, product_id: str, *, days: int = 30) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def get_product_creators(self, product_id: str, *, limit: int = 20) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def search_creators(self, region: str = "US", *, keyword: str | None = None, category: str | None = None, limit: int = 20) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the product tools")

    async def create_quote(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def confirm_quote(self, quote_id: str, *, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def invalidate_quote(self, scope: Mapping[str, Any], quote_id: str | None) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def quote_receipt(self, quote_id: str, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def submit_task(self, request: Mapping[str, Any], idempotency_key: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def get_task(self, task_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def verify_task(self, task_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def retry_task(self, task_id: str, fingerprint: str, attempt: int) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the content tools")

    async def create_media_quote(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")

    async def submit_media_run(self, quote_id: str, idempotency_key: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")

    async def get_media_run(self, run_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")

    async def advance_media_run(self, run_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")

    async def verify_media_run(self, run_id: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")

    async def revise_media_run(self, run_id: str, quote_id: str, idempotency_key: str) -> Mapping[str, Any]:
        raise RuntimeError("state lookup does not use the media tools")


class _LazyToolSession:
    def __init__(self, factory: Callable[[], AbstractAsyncContextManager[ProductContentPort]]) -> None:
        self._factory = factory
        self._tools: ProductContentPort | None = None
        self._lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._owner: asyncio.Task[None] | None = None
        self._startup_failure_delivered = False

    async def __aenter__(self) -> _LazyToolSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self._owner is not None and not self._startup_failure_delivered:
            self._stop.set()
            if not self._ready.is_set():
                self._owner.cancel()
            await complete_cleanup(self._owner, exc)

    async def _own_session(self) -> None:
        try:
            async with self._factory() as tools:
                self._tools = tools
                self._ready.set()
                await self._stop.wait()
        except asyncio.CancelledError:
            if not self._stop.is_set():
                raise
        finally:
            self._tools = None
            self._ready.set()

    async def _connected(self) -> ProductContentPort:
        if self._tools is not None:
            return self._tools
        async with self._lock:
            if self._owner is None:
                self._owner = asyncio.create_task(self._own_session())
            await self._ready.wait()
            if self._tools is None:
                try:
                    await self._owner
                except Exception:
                    # The completed owner has already exited its context. Report startup only to the waiting read.
                    self._startup_failure_delivered = True
                    raise
                raise RuntimeError("MCP tool session closed before becoming available")
        return self._tools

    async def product_versions(self) -> Mapping[str, Any]:
        return await (await self._connected()).product_versions()

    async def product_candidates(self, filters: list[dict[str, Any]], days: int) -> Mapping[str, Any]:
        return await (await self._connected()).product_candidates(filters, days)

    async def search_products(self, query: Mapping[str, Any]) -> Mapping[str, Any]:
        return await (await self._connected()).search_products(query)

    async def get_product_history(self, product_id: str, *, limit: int = 30, before_version: int | None = None) -> Mapping[str, Any]:
        return await (await self._connected()).get_product_history(product_id, limit=limit, before_version=before_version)

    async def get_creator_observations(self, product_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).get_creator_observations(product_id)

    async def get_product_detail(self, product_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).get_product_detail(product_id)

    async def get_product_daily(self, product_id: str, source: str, *, limit: int = 30, before_date: str | None = None) -> Mapping[str, Any]:
        return await (await self._connected()).get_product_daily(product_id, source, limit=limit, before_date=before_date)

    async def get_product_trend(self, product_id: str, *, days: int = 30) -> Mapping[str, Any]:
        return await (await self._connected()).get_product_trend(product_id, days=days)

    async def get_product_creators(self, product_id: str, *, limit: int = 20) -> Mapping[str, Any]:
        return await (await self._connected()).get_product_creators(product_id, limit=limit)

    async def search_creators(self, region: str = "US", *, keyword: str | None = None, category: str | None = None, limit: int = 20) -> Mapping[str, Any]:
        return await (await self._connected()).search_creators(region, keyword=keyword, category=category, limit=limit)

    async def create_quote(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return await (await self._connected()).create_quote(request)

    async def confirm_quote(self, quote_id: str, *, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        return await (await self._connected()).confirm_quote(quote_id, scope=scope)

    async def invalidate_quote(self, scope: Mapping[str, Any], quote_id: str | None) -> Mapping[str, Any]:
        return await (await self._connected()).invalidate_quote(scope, quote_id)

    async def quote_receipt(self, quote_id: str, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        return await (await self._connected()).quote_receipt(quote_id, scope)

    async def submit_task(self, request: Mapping[str, Any], idempotency_key: str) -> Mapping[str, Any]:
        return await (await self._connected()).submit_task(request, idempotency_key)

    async def get_task(self, task_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).get_task(task_id)

    async def verify_task(self, task_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).verify_task(task_id)

    async def retry_task(self, task_id: str, fingerprint: str, attempt: int) -> Mapping[str, Any]:
        return await (await self._connected()).retry_task(task_id, fingerprint, attempt)

    async def create_media_quote(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return await (await self._connected()).create_media_quote(request)

    async def submit_media_run(self, quote_id: str, idempotency_key: str) -> Mapping[str, Any]:
        return await (await self._connected()).submit_media_run(quote_id, idempotency_key)

    async def get_media_run(self, run_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).get_media_run(run_id)

    async def advance_media_run(self, run_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).advance_media_run(run_id)

    async def verify_media_run(self, run_id: str) -> Mapping[str, Any]:
        return await (await self._connected()).verify_media_run(run_id)

    async def revise_media_run(self, run_id: str, quote_id: str, idempotency_key: str) -> Mapping[str, Any]:
        return await (await self._connected()).revise_media_run(run_id, quote_id, idempotency_key)


def _handoff_digest(run_id: str, values: Mapping[str, Any], task: Mapping[str, Any]) -> str | None:
    confirmed = values.get("confirmed_quote") or {}
    if (values.get("run_id") != run_id or type(values.get("revision")) is not int
            or values.get("confirmation", {}).get("confirmed") is not True or confirmed.get("confirmed") is not True
            or confirmed.get("scope") != {"runId": run_id, "revision": values["revision"]}
            or confirmed.get("status") not in {"CONFIRMED", "CONSUMED"} or not matches_text_task(values, task)):
        return None
    return approved_draft_digest(task)


def _can_retry_task(task: Mapping[str, Any]) -> bool:
    return bool(task.get("status") == "FAILED" and str(task.get("failureReason") or "").startswith("NOT_ACCEPTED:")
                and task.get("requestFingerprint") and type(task.get("attempt")) is int)


def _response(run_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
    interrupts = result.get("__interrupt__", ())
    action = None
    if interrupts:
        first = interrupts[0]
        action = getattr(first, "value", first)
    values = upgrade_slot_checkpoint({key: value for key, value in result.items() if key != "__interrupt__"})
    current = values.get("media_status") or values.get("task_status") or values.get("media_run") or values.get("content_task") or {}
    quote = {} if values.get("required_slots") else dict(values.get("quote") or {})
    confirmed = values.get("confirmed_quote") or {}
    if (quote.get("quoteId") and confirmed.get("confirmed") is True and confirmed.get("status") in {"CONFIRMED", "CONSUMED"}
            and confirmed.get("quoteId") == quote["quoteId"]):
        quote["status"] = "CONSUMED" if current.get("quoteId") == quote["quoteId"] else confirmed["status"]
    pending_confirmation = bool(not values.get("required_slots") and values.get("budget_ok")
                                and (action or values.get("confirmation_request") and not values.get("confirmation")))
    plan = values.get("plan") or {}
    product_results = values.get("product_results") or []
    products = [
        product
        for item in product_results
        for product in _extract_products(item)
    ]
    return {
        "runId": run_id,
        "recoveryPending": False,
        "status": ("incomplete" if values.get("read_incomplete")
                   else "needs_configuration" if values.get("configuration_todos") else "retryable" if values.get("query_failures") else "needs_input" if values.get("required_slots") else "awaiting_confirmation" if pending_confirmation
                   else "needs_verification" if values.get("media_status", {}).get("status") == "SUBMISSION_UNKNOWN"
                   or values.get("task_status", {}).get("status") in {"SUBMISSION_UNKNOWN", "VERIFYING_CONTENT"}
                   else "content_blocked" if values.get("task_status", {}).get("status") == "CONTENT_BLOCKED"
                   else "retryable" if _can_retry_task(values.get("task_status", {}))
                   else "failed" if current.get("status") == "FAILED"
                   else "cancelled" if current.get("status") == "CANCELLED" or quote.get("status") == "CANCELLED"
                   else "processing" if values.get("media_run") and values.get("media_status", {}).get("status") not in MEDIA_TERMINAL_STATUSES
                   else "processing" if values.get("content_task") and values.get("task_status", {}).get("status") not in {"SUCCEEDED", "FAILED", "CANCELLED"}
                   else "completed"),
        "plan": plan,
        "executionRoute": values.get("execution_route", {}),
        "readDecisions": values.get("read_decisions", []),
        "executionBatches": values.get("execution_batches", []),
        "slotValues": values.get("slot_values", {}),
        "creativeRequirements": values.get("effective_requirements", ""),
        "targetLanguage": values.get("content_brief", {}).get("target_language") or values.get("slot_values", {}).get("target_language"),
        "slotVersion": values.get("slot_version", 0),
        "slotVersions": values.get("slot_versions", {}),
        "revision": values.get("revision", 0),
        "conclusionDependencies": values.get("conclusion_dependencies", {}),
        "reusedQueries": values.get("reused_queries", []),
        "failedQueries": values.get("query_failures", {}),
        "queryOutcomes": values.get("query_outcomes", {}),
        "queryRepairs": values.get("query_repairs", {}),
        "readBudget": values.get("read_budget", {}),
        "slotSnapshot": values.get("slot_snapshot", ""),
        "invalidated": values.get("invalidated", []),
        "products": products,
        "productTrends": values.get("product_trends", {}),
        "productCreators": values.get("product_creators", {}),
        "productHistory": values.get("product_history", {}),
        "productDetail": values.get("product_detail", {}),
        "productDaily": values.get("product_daily", {}),
        "contentBrief": values.get("content_brief", {}),
        "decisionFacts": values.get("decision_facts", {}),
        "rankingSelection": values.get("ranking_selection") or None,
        "marketDecision": values.get("market_decision", {}),
        "marketChoice": values.get("market_choice", {}).get("productId"),
        "marketChoices": {name: row["productId"] for name, row in values.get("market_choices", {}).items()},
        "candidateSource": values.get("candidate_source") or None,
        "dataVersions": values.get("data_versions", {}),
        "quote": quote,
        "businessCode": values.get("business_code") or None,
        "contentTask": values.get("content_task", {}),
        "taskStatus": values.get("task_status", {}),
        "taskRetryable": _can_retry_task(values.get("task_status", {})),
        "handoffAllowed": _handoff_digest(run_id, values, values.get("task_status") or {}) is not None,
        **({"sourceRunId": values["source_run_id"], "sourceTaskId": values["source_task_id"],
            "sourceContentSha256": values["source_content_sha256"]} if values.get("source_run_id") else {}),
        "mediaRequest": values.get("media_request", {}),
        "mediaRun": values.get("media_run", {}),
        "mediaStatus": values.get("media_status", {}),
        "mediaOriginRun": values.get("media_origin_run", {}),
        "confirmationRequest": (action or values.get("confirmation_request")) if pending_confirmation else None,
        "summary": values.get("summary", ""),
        "error": values.get("error", ""),
        "biResult": values.get("bi_result", {}),
        "requiredSlots": values.get("required_slots", []),
        "knowledgeResult": values.get("knowledge_result", {}),
        "configurationTodos": values.get("configuration_todos", []),
    }


def _extract_products(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    value = result.get("products", result.get("data", []))
    if isinstance(value, dict):
        value = value.get("products", [])
    return [dict(item) for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _request_fingerprint(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_session_version(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 9223372036854775807:
        raise ValueError("session version must be a positive integer")


def _checkpoint_gap(run_id: str, snapshot: Any) -> str | None:
    state = snapshot.values
    pending = set(snapshot.next)
    text = state.get("content_task") or {}
    media = state.get("media_run") or {}
    if text or state.get("task_status"):
        pending.add("read_task_status")
    if media or state.get("media_status"):
        pending.add("read_media_status")
    if not pending and not state.get("query_failures"):
        return None
    if (state.get("run_id") != run_id or type(state.get("revision")) is not int
            or not state.get("request_fingerprint") or not state.get("user_request")):
        return "user_request"
    if ((state.get("plan") or {}).get("create_content") and "effective_requirements" not in state
            and not text and not media and state.get("confirmation", {}).get("confirmed") is not True
            and not pending.intersection({"plan_request", "confirm_quote", "submit_content_task", "submit_media_run"})):
        return "quote"
    if not pending.intersection({"create_quote", "request_confirmation", "confirm_quote",
                                 "submit_content_task", "submit_media_run", "read_task_status", "read_media_status"}):
        return None
    plan = state.get("plan") or {}
    product = state.get("selected_product") or {}
    brief = state.get("content_brief") or {}
    slots = state.get("slot_values") or {}
    if not product.get("id") or slots.get("product_id") != product["id"] or slots.get("region") != product.get("region"):
        return "product_id"
    if pending.intersection({"create_quote", "request_confirmation"}) and (
        state.get("input_conflicts") or slots.get("product_max_price") is not None and (
            "input_conflicts" not in state or slots.get("product_currency") != product.get("currency")
        )
    ):
        return "product_currency"
    if pending.intersection({"create_quote", "request_confirmation"}) and (
        state.get("candidate_source") or state.get("market_choice") or state.get("market_choices")
    ):
        choice = state.get("market_choice") or {}
        if (not complete_choice(choice) or choice["productId"] != product["id"] or choice["region"] != product.get("region")
                or state.get("market_choices", {}).get(choice["query"]["query_id"]) != choice):
            return "product_id"
    if plan.get("budget_max") is None or plan.get("budget_max") != slots.get("budget_max"):
        return "budget_max"
    if pending.intersection({"create_quote", "request_confirmation"}) and brief.get("rule_version") != RULE_VERSION:
        return "quote"
    if (not brief.get("body") or not brief.get("target_language") or not brief.get("draft_digest")
            or not brief.get("evidence_version") or not brief.get("facts") or brief["facts"] != state.get("decision_facts")
            or (brief.get("ranking_selection") or {}) != (state.get("ranking_selection") or {})
            or not state.get("content_input_snapshot") or plan.get("content_type") != brief.get("content_type")):
        return "user_request"
    if pending == {"create_quote"}:
        return None
    quote = state.get("quote") or {}
    frozen = quote.get("snapshot") or {}
    scope = {"runId": run_id, "revision": state["revision"]}
    if (not state.get("budget_ok") or state.get("required_slots") or not frozen.get("inputDigest")
            or not quote.get("quoteId") or quote.get("scope") != scope or quote.get("productId") != product["id"]
            or quote.get("quoteId") != state.get("idempotency_key")
            or (frozen.get("reference") or {}).get("draftDigest") != brief["draft_digest"]
            or (frozen.get("reference") or {}).get("ruleVersion") != brief.get("rule_version")
            or (frozen.get("reference") or {}).get("evidenceVersion") != brief["evidence_version"]
            or (frozen.get("reference") or {}).get("targetLanguage") != brief["target_language"]
            or (frozen.get("reference") or {}).get("rankingSelection") != brief.get("ranking_selection")
            or plan.get("content_type") == "product_media" and not quote.get("inputFingerprint")):
        return "quote"
    if (text or media) and pending.intersection({"request_confirmation", "create_quote", "confirm_quote",
                                                "submit_content_task", "submit_media_run"}):
        return "quote"
    if "request_confirmation" in pending:
        return None
    if state.get("confirmation", {}).get("confirmed") is not True:
        return "quote"
    if "confirm_quote" not in pending:
        confirmed = state.get("confirmed_quote") or {}
        if (confirmed.get("confirmed") is not True or confirmed.get("quoteId") != quote["quoteId"]
                or confirmed.get("status") not in {"CONFIRMED", "CONSUMED"} or confirmed.get("scope") != scope
                or (confirmed.get("snapshot") or {}).get("inputDigest") != frozen["inputDigest"]):
            return "quote"
    if "read_task_status" in pending:
        if (plan.get("content_type") != "product_script" or not text.get("taskId") or text.get("quoteId") != quote["quoteId"]
                or "read_task_status" not in snapshot.next and not matches_text_task(state, state.get("task_status") or {})):
            return "quote"
    if "read_media_status" in pending:
        if (plan.get("content_type") != "product_media" or not media.get("runId") or media.get("quoteId") != quote["quoteId"]
                or "read_media_status" not in snapshot.next and not matches_media_run(state, state.get("media_status") or {})):
            return "quote"
    return None


def _valid_pending_quote(values: Mapping[str, Any], run_id: str) -> bool:
    quote = values.get("quote") or {}
    if (not values.get("budget_ok") or quote.get("status") != "PENDING_CONFIRMATION"
            or not (quote.get("snapshot") or {}).get("inputDigest")
            or quote.get("scope") != {"runId": run_id, "revision": values.get("revision")}
            or quote.get("quoteId") != values.get("confirmation_request", {}).get("quoteId")
            or not isinstance(quote.get("expiresAt"), str)):
        return False
    try:
        expiry = datetime.fromisoformat(quote["expiresAt"])
    except ValueError:
        return False
    return expiry.tzinfo is not None and expiry > datetime.now(timezone.utc)


def _snapshot_response(run_id: str, snapshot: Any) -> dict[str, Any]:
    response = _response(run_id, snapshot.values)
    if missing := _checkpoint_gap(run_id, snapshot):
        return {**response, "status": "needs_input", "requiredSlots": [missing],
                "quote": {}, "confirmationRequest": None, "handoffAllowed": False, "taskRetryable": False,
                "contentTask": {}, "taskStatus": {}, "mediaRun": {}, "mediaStatus": {}, "summary": "",
                "error": "历史运行的关键信息缺失或不符，请补充输入并重新发起。已有提交需先核实原报价。"}
    if snapshot.next:
        interrupted = "request_confirmation" in snapshot.next
        response["status"] = "awaiting_confirmation" if interrupted else "retryable"
        response["recoveryPending"] = not interrupted
        if not interrupted:
            response.update(taskRetryable=False, handoffAllowed=False)
        response["confirmationRequest"] = snapshot.values.get("confirmation_request") if interrupted else None
        if interrupted and not _valid_pending_quote(snapshot.values, run_id):
            response.update(status="needs_input", requiredSlots=["quote"], quote={}, confirmationRequest=None,
                            error="报价已过期或缺少修订信息，请重新报价。无法核对归属的历史运行需重新发起。")
    return response
