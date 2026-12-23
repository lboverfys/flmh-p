import hashlib
import json
import sqlite3
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from starlette.testclient import TestClient
from pydantic import ValidationError

from flmh_agent.adapters.outbound.bge_http import ElasticsearchHybridStore
from flmh_agent.adapters.outbound.coordination import InMemoryRunCoordinator
from flmh_agent.adapters.outbound.mysql_sql import AsyncMysqlReadOnlyRunner
from flmh_agent.adapters.outbound.sessions import InMemorySessionDirectory
from flmh_agent.application.rag import LocalCorpusFallbackKnowledgeService
from flmh_agent.application.service import AgentApplication, RunConflictError
from flmh_agent.application.text2sql import SqlValidationError, validate_readonly_sql
from flmh_agent.adapters.outbound.mcp_client import McpProductContentAdapter
from flmh_agent.domain.models import AgentPlan, ProductQuery
from flmh_agent.evaluate_agent import FixtureTools, load_cases, score_nodes
from flmh_agent.config import Settings
from flmh_agent.domain.planning import RuleBasedPlanner
from flmh_agent.domain.slots import invalidated_conclusions
from flmh_agent.application.workflow import selected_query_region, upgrade_slot_checkpoint
from identity_support import FixtureIdentityVerifier, IdentityTestCase
from content_support import ContentTools, candidate_batch, digest, media_input, product, selected
from flmh_agent.domain.content import RULE_VERSION


class _TraceFactory:
    def create(self):
        return None


class _FakeTools(ContentTools):
    def __init__(self) -> None:
        super().__init__()
        self.catalog = {key: product(key, "旅行保温杯", price=19.9) for key in ("prod-us-1", "us-cup")}
        self.search_calls = []
        self.trend_calls = []
        self.creator_calls = []
        self.quote_calls = []
        self.media_quote_calls = []
        self.script = "已生成的带货脚本"

    async def get_product_detail(self, product_id):
        self.search_calls.append(product_id)
        return await super().get_product_detail(product_id)

    async def product_candidates(self, filters, days):
        self.search_calls.append(filters)
        return candidate_batch([[self.catalog["prod-us-1"]] for _ in filters], days)

    async def get_product_trend(self, product_id, *, days=30):
        self.trend_calls.append((product_id, days))
        return {"productId": product_id, "product": self.catalog[product_id], "days": days,
                "points": [{"date": "2026-11-20", "sales7d": 120}]}

    async def get_product_creators(self, product_id, *, limit=20):
        self.creator_calls.append((product_id, limit))
        return {"productId": product_id, "product": self.catalog[product_id],
                "creators": [{"creatorId": "cr-1", "handle": "@outdoor_pro"}]}

    async def create_quote(self, request):
        self.quote_calls.append(dict(request))
        return await super().create_quote(request)

    async def get_task(self, task_id):
        task = await super().get_task(task_id)
        if task["status"] == "SUCCEEDED":
            quote = self.offers[task["quoteId"]]
            review = {"status": "PASSED", "ruleVersion": RULE_VERSION, "attempt": task["attempt"],
                      "findings": [], "draftDigest": hashlib.sha256(self.script.encode()).hexdigest(),
                      "evidenceVersion": quote["snapshot"]["reference"]["evidenceVersion"]}
            task.update(submissionStatus="ACCEPTED", generatedContent=self.script, claimReview=review)
        return task

    async def create_media_quote(self, request):
        self.media_quote_calls.append(dict(request))
        return self.offer(request, f"mq-{len(self.media_quote_calls)}", amount=6, executionMode="MOCK_ONLY",
                          input=media_input(request), inputFingerprint=digest(media_input(request)))


class Stage4AlignmentTests(IdentityTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tools = _FakeTools()

        @asynccontextmanager
        async def factory():
            yield self.tools

        self.app = AgentApplication(
            settings=Settings(agent_default_region="US"),
            planner=RuleBasedPlanner(default_region="US", max_queries=6),
            checkpointer=InMemorySaver(),
            tool_session_factory=factory,
            trace_factory=_TraceFactory(),
            run_coordinator=InMemoryRunCoordinator(),
            session_directory=InMemorySessionDirectory(),
        )

    async def test_target_language_slot_invalidation_and_parallel_trend_creator_dag(self):
        first = await self.app.start(
            "dag-lang-1",
            selected("查美国旅行保温杯并分析近30天走势和带货达人，写一份英文口播脚本，预算25", "prod-us-1"),
        )
        self.assertEqual(first["status"], "awaiting_confirmation")
        self.assertEqual(first["targetLanguage"], "en-US")
        self.assertEqual(first["executionBatches"], [["q_catalog"], ["q_trend", "q_creators"]])
        self.assertEqual(first["productTrends"]["prod-us-1"]["points"][0]["date"], "2026-11-20")
        self.assertIn("prod-us-1", first["productCreators"])
        self.assertEqual(self.tools.trend_calls, [("prod-us-1", 30)])
        self.assertEqual(self.tools.creator_calls, [("prod-us-1", 20)])
        self.assertEqual(self.tools.quote_calls[0]["target_language"], "en-US")

        # Switching ONLY target_language preserves product_results/trends/creators without re-searching catalog
        switched = await self.app.revise(
            "dag-lang-1",
            {"expected_revision": 0, "user_request": "换成印尼语脚本"},
        )
        self.assertEqual(switched["slotValues"]["target_language"], "id-ID")
        self.assertEqual(switched["targetLanguage"], "id-ID")
        self.assertIn("content_brief", switched["invalidated"])
        self.assertNotIn("product_results", switched["invalidated"])
        self.assertNotIn("selected_product", switched["invalidated"])
        self.assertEqual(len(self.tools.search_calls), 1)
        self.assertEqual(self.tools.quote_calls[1]["target_language"], "id-ID")

    async def test_four_slot_checkpoint_upgrades_cleanly_to_five_slots(self):
        first = await self.app.start("legacy-4slot", selected("查美国保温杯写英文口播，预算15", "prod-us-1"))
        graph = self.app._graph(self.tools)
        config = self.app._config("legacy-4slot")
        old_slots = {k: v for k, v in first["slotValues"].items() if k != "target_language"}
        old_versions = {k: v for k, v in first["slotVersions"].items() if k != "target_language"}
        await graph.aupdate_state(
            config,
            {"slot_values": old_slots, "slot_versions": old_versions},
            as_node="create_quote",
        )
        upgraded = await self.app.observe("legacy-4slot")
        self.assertIn("target_language", upgraded["slotValues"])
        self.assertEqual(upgraded["slotVersions"]["target_language"], 0)
        self.assertEqual(upgraded["slotValues"]["target_language"], "en-US")

    async def test_script_run_handoffs_cleanly_to_new_media_production_run(self):
        script_run = await self.app.start("script-done", selected("查美国保温杯写英文口播，预算20", "prod-us-1"))
        final_text = "异步终稿标记" + "旅行杯" * 110
        self.tools.script = final_text
        self.tools.status = "SUBMITTING"
        await self.app.confirm("script-done", {"quote_id": script_run["quote"]["quoteId"], "confirmed": True,
                                              "expected_revision": 0})
        with self.assertRaises(RunConflictError):
            await self.app.handoff_media("script-done", {"new_run_id": "too-early"})
        self.assertIsNone(await self.app.observe("too-early"))
        self.assertEqual(self.tools.media_quote_calls, [])
        self.tools.status = "SUCCEEDED"
        completed = await self.app.get("script-done")
        self.assertTrue(completed["handoffAllowed"])
        for bad in ({"budget_max": -1}, {"duration_seconds": 0}):
            with self.assertRaises(ValueError):
                await self.app.handoff_media("script-done", bad)
        handed = await self.app.handoff_media(
            "script-done",
            {"aspect_ratio": "9:16", "duration_seconds": 8, "budget_max": 30, "new_run_id": "media-from-script"},
        )
        self.assertEqual(handed["sourceRunId"], "script-done")
        stored = await self.app.observe("media-from-script")
        self.assertEqual(stored["sourceTaskId"], "t-1")
        self.assertEqual(stored["sourceContentSha256"], hashlib.sha256(final_text.encode()).hexdigest())
        for key in ("image_prompt", "video_prompt"):
            self.assertIn(final_text[:220], self.tools.media_quote_calls[0][key])
        self.assertEqual(handed["runId"], "media-from-script")
        self.assertEqual(handed["status"], "awaiting_confirmation")
        self.assertEqual(handed["plan"]["content_type"], "product_media")
        self.assertEqual(len(self.tools.media_quote_calls), 1)
        self.assertEqual(self.tools.media_quote_calls[0]["duration_seconds"], 8)
        self.assertEqual(self.tools.media_quote_calls[0]["target_language"], "en-US")
        replay = await self.app.handoff_media("script-done", {
            "aspect_ratio": "9:16", "duration_seconds": 8, "budget_max": 30, "new_run_id": "media-from-script"})
        self.assertEqual(replay["quote"], handed["quote"])
        self.assertEqual(len(self.tools.media_quote_calls), 1)
        zero = await self.app.handoff_media("script-done", {"budget_max": 0, "new_run_id": "media-zero-budget"})
        self.assertEqual(self.tools.media_quote_calls[-1]["budget_max"], 0)
        self.assertEqual(zero["status"], "needs_input")
        self.assertEqual(zero["businessCode"], "BUDGET_EXCEEDED")
        self.assertFalse(zero["quote"])
        self.assertFalse(zero["mediaRun"])

    def test_mysql_text2sql_validation_and_runner(self):
        sql = validate_readonly_sql(
            "SELECT p.product_id, p.title, c.handle FROM flmh_product.product_master p "
            "JOIN product_creator_link l ON p.product_id = l.product_id "
            "JOIN creator_profile c ON l.creator_id = c.creator_id WHERE p.region = 'US'",
            dialect="mysql",
            allowed_tables=["product_master", "product_creator_link", "creator_profile"],
            max_rows=50,
        )
        self.assertIn("LIMIT 20", sql)

        for dangerous in (
            "SELECT SLEEP(5) FROM product_master LIMIT 1",
            "SELECT BENCHMARK(1000, MD5('a')) FROM product_master LIMIT 1",
            "SELECT * FROM product_master LIMIT 5",
        ):
            with self.subTest(dangerous=dangerous), self.assertRaises(SqlValidationError):
                validate_readonly_sql(dangerous, dialect="mysql", allowed_tables=["product_master"], max_rows=50)

    async def test_missing_mysql_drivers_reports_the_installable_project_extra(self):
        runner = AsyncMysqlReadOnlyRunner(Settings(sql_dialect="mysql", bi_database_uri="mysql://reader@127.0.0.1/flmh_product"))
        with patch.dict(sys.modules, {"aiomysql": None, "pymysql": None}), self.assertRaisesRegex(RuntimeError, r"pip install .*\.\[mysql\]"):
            await runner.open()

    async def test_mysql_runner_enforces_readonly_and_max_execution_time(self):
        executed: list[str] = []

        class _FakeCursor:
            description = [("product_id",), ("title",)]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, sql):
                executed.append(sql)

            async def fetchall(self):
                return [("p-1", "Travel Mug")]

        class _FakeConn:
            def cursor(self, *_args):
                return _FakeCursor()

        class _ConnCtx:
            async def __aenter__(self):
                return _FakeConn()

            async def __aexit__(self, *args):
                return False

        class _FakePool:
            def acquire(self):
                return _ConnCtx()

        runner = AsyncMysqlReadOnlyRunner(Settings(sql_dialect="mysql"), pool=_FakePool())
        rows = await runner.fetch("SELECT product_id, title FROM product_master LIMIT 5", max_rows=10, timeout_ms=2500)
        self.assertEqual(rows, [{"product_id": "p-1", "title": "Travel Mug"}])
        self.assertEqual(executed[0], "SET SESSION TRANSACTION READ ONLY")
        self.assertEqual(executed[1], "SET SESSION MAX_EXECUTION_TIME = 2500")

    def test_rag_local_fallback_api_and_bi_validate_route(self):
        from flmh_agent.api import create_app

        # 1. Default Settings stays 503 for RAG (fail-closed)
        with TestClient(create_app(Settings(), identity_verifier=FixtureIdentityVerifier()), headers={"authorization": "Bearer unit-user"}) as client:
            self.assertEqual(client.post("/v1/rag/search", json={"query": "选品雷达"}).status_code, 503)

        # 2. Explicit opt-in enables local corpus fallback and /v1/bi/validate
        enabled = Settings(
            rag_local_corpus_fallback=True,
            sql_dialect="mysql",
            bi_database_uri="mysql://reader:secret@127.0.0.1:3306/flmh_product",
            bi_sql_role_tables_json=json.dumps({"USER": ["product_master", "creator_profile"]}),
        )
        with TestClient(create_app(enabled, identity_verifier=FixtureIdentityVerifier()), headers={"authorization": "Bearer unit-user"}) as client:
            rag_resp = client.post("/v1/rag/search", json={"query": "选品雷达", "limit": 3})
            self.assertEqual(rag_resp.status_code, 200)
            body = rag_resp.json()
            self.assertEqual(body["source"], "LOCAL_CORPUS_FALLBACK")
            self.assertGreaterEqual(len(body["chunks"]), 1)

            val_ok = client.post("/v1/bi/validate", json={"sql": "SELECT product_id, title FROM product_master LIMIT 10"})
            self.assertEqual(val_ok.status_code, 200)
            self.assertTrue(val_ok.json()["valid"])

            val_bad = client.post("/v1/bi/validate", json={"sql": "SELECT SLEEP(1) FROM product_master LIMIT 1"})
            self.assertEqual(val_bad.status_code, 422)
            self.assertFalse(val_bad.json()["valid"])

    async def test_extended_cases_execute_and_score_by_node_and_actual_product(self):
        directory = Path(__file__).resolve().parents[1] / "examples" / "agent-evaluation"
        suites, catalog, _ = load_cases(directory, "planning_dag_extended", set())
        self.assertEqual(len(suites["planning_dag_extended"]), 8)
        for task in suites["planning_dag_extended"]:
            with self.subTest(task=task.id):
                tools = FixtureTools(catalog)
                tools.track_nodes = True
                queries = [target.query for target in task.checks]
                answer = {target.query.query_id: target.ids for target in task.checks}
                await tools.execute(queries)
                self.assertTrue(score_nodes(task, answer, tools, queries)["correct"])
                events = tools.observations()
                event = next((e for e in events if "product_id" in e["arguments"]), events[0])
                field = "product_id" if "product_id" in event["arguments"] else "region"
                event["arguments"][field] = "wrong-upstream-product"
                self.assertFalse(score_nodes(task, answer, tools, queries)["correct"])

    async def test_trend_and_creator_queries_allow_missing_region_without_losing_dag_offsets(self):
        trend = ProductQuery.model_validate({"tool_kind": "product_trend", "product_id": "us-cup",
                                             "trend_days": 30, "query_id": "trend"})
        creators = ProductQuery.model_validate({"tool_kind": "product_creators", "product_id_from_query": "catalog",
                                                "depends_on": ["catalog"], "query_id": "creators"})
        with self.assertRaises(ValidationError):
            ProductQuery.model_validate({"tool_kind": "product_search", "keyword": "旅行杯"})
        with self.assertRaises(ValidationError):
            ProductQuery.model_validate({"tool_kind": "product_ranking", "ranking_limit": 1})

        plan = AgentPlan.model_validate({"summary": "按商品 ID 查询趋势和达人", "queries": [
            {"region": "US", "tool_kind": "product_search", "keyword": "旅行保温杯", "query_id": "catalog"},
            trend.model_dump(), creators.model_dump()], "create_content": False, "content_type": "",
            "source": "MODEL_GATEWAY"})
        self.assertIsNone(plan.queries[1].region)
        self.assertIsNone(plan.queries[2].region)

        directory = Path(__file__).resolve().parents[1] / "examples" / "agent-evaluation"
        suites, catalog, _ = load_cases(directory, "planning_dag_extended", set())
        task = next(case for case in suites["planning_dag_extended"] if case.id == "us-cup-trend-and-creators-parallel")
        queries = [target.query for target in task.checks]
        trend_target = next(i for i, target in enumerate(task.checks) if target.query.tool_kind == "product_trend")
        queries[trend_target] = ProductQuery.model_validate({
            **queries[trend_target].model_dump(), "region": None, "depends_on": [],
            "product_id": "us-cup", "product_id_from_query": None,
        })
        creator_target = next(i for i, target in enumerate(task.checks) if target.query.tool_kind == "product_creators")
        queries[creator_target] = ProductQuery.model_validate({**queries[creator_target].model_dump(), "region": None})
        dag = AgentPlan.model_validate({"summary": "核对无 region 的 DAG 节点", "queries": [q.model_dump() for q in queries],
                                        "create_content": False, "content_type": "", "source": "MODEL_GATEWAY"})
        static_task = task.model_copy(update={
            "checks": [target.model_copy(update={"query": query}) for target, query in zip(task.checks, queries, strict=True)],
            "expected_batches": [["q_catalog", "q_trend"], ["q_creators"]],
        })
        tools = FixtureTools(catalog)
        tools.track_nodes = True
        await tools.execute(dag.queries)
        answer = {target.query.query_id: target.ids for target in static_task.checks}
        self.assertTrue(score_nodes(static_task, answer, tools, dag.queries)["correct"])
        self.assertEqual(tools.observations()[1]["arguments"]["product_id"], "us-cup")
        self.assertEqual(tools.observations()[2]["arguments"]["product_id"], "us-cup")

        self.app.planner.plan = AsyncMock(return_value=dag)
        result = await self.app.start("regionless-dag", {"user_request": task.request})
        self.assertEqual(result["slotValues"]["region"], "US")
        self.assertEqual(result["executionBatches"], [["q_catalog", "q_trend"], ["q_creators"]])
        self.assertIsNone(result["plan"]["queries"][1]["region"])
        self.assertIsNone(result["plan"]["queries"][2]["region"])

        selected = {"id": "selected"}
        state = {"plan": {"queries": [{"tool_kind": "product_trend"}, {"tool_kind": "product_search", "region": "CA"}]},
                 "selected_product": selected, "product_results": [{"products": [selected]}, {}], "slot_values": {"region": "GB"}}
        self.assertEqual(selected_query_region(state), "CA")
        self.assertEqual(selected_query_region({**state, "plan": {"queries": [{"tool_kind": "product_trend"}]},
                                                "product_results": [{"products": [selected]}]}), "GB")
        aligned_state = {
            "plan": {"queries": [
                {"tool_kind": "product_trend", "product_id": "us-cup"},
                {"tool_kind": "product_search", "region": "US"},
                {"tool_kind": "product_search", "region": "CA"},
            ]},
            "selected_product": selected,
            "product_results": [{"products": [{"id": "us-cup"}]}, {"products": [selected]}],
            "slot_values": {"region": "GB"},
        }
        self.assertEqual(selected_query_region(aligned_state), "CA")
        upgraded = upgrade_slot_checkpoint({"user_request": "查询", "plan": {"queries": [
            {"tool_kind": "product_trend", "product_id": "us-cup"},
            {"tool_kind": "product_search", "region": "CA", "keyword": "旅行杯"}]}})
        self.assertEqual(upgraded["slot_values"]["region"], "CA")
        self.assertEqual(upgraded["slot_values"]["product"], "旅行杯")

    async def test_budget_language_and_corpus_have_independent_reuse_boundaries(self):
        self.app.planner.plan = AsyncMock(return_value=AgentPlan(
            summary="目录与运营证据", queries=[ProductQuery(region="US", keyword="旅行杯")],
            knowledge_query="美区退件", create_content=True, content_type="product_script",
            target_language="en-US", budget_max=20, source="RULES"))
        self.app.knowledge_query = SimpleNamespace(retrieve=AsyncMock(return_value={
            "source": "CONFIGURED_HYBRID_RETRIEVAL", "chunks": [{"id": "returns-us", "text": "退件证明",
            "documentId": "returns", "version": "v1", "sourceRef": "fixture:returns", "kind": "PUBLISHED_PARENT"}]}))
        self.app.settings = self.app.settings.model_copy(update={"rag_corpus_version": "edition-one"})
        await self.app.start("reuse", selected("查美国旅行杯并根据退件规则写脚本", "prod-us-1"))
        for revision, change, counts in [(0, {"budget_max": 25}, (1, 1)),
                                         (1, {"target_language": "id-ID"}, (1, 2)),
                                         (2, {"budget_max": 30}, (1, 3))]:
            if revision == 2:
                self.app.settings = self.app.settings.model_copy(update={"rag_corpus_version": "edition-two"})
            await self.app.revise("reuse", {"expected_revision": revision, "slot_updates": change})
            self.assertEqual((len(self.tools.search_calls), self.app.knowledge_query.retrieve.await_count), counts)

    async def test_auto_corpus_version_depends_on_sealed_indices_not_alias_order(self):
        targets = [{"a": {}, "b": {}}, {"b": {}, "a": {}}, {"a": {}, "c": {}}]
        def aliases(request):
            self.assertEqual(request.url.path, "/_alias/flmh-knowledge-active-*")
            return httpx.Response(200, json=targets.pop(0))
        async with httpx.AsyncClient(transport=httpx.MockTransport(aliases)) as client:
            store = ElasticsearchHybridStore(Settings(elasticsearch_url="http://fixture", elasticsearch_index="flmh-knowledge"), client)
            first = await store.active_corpus_version()
            self.assertEqual(first, await store.active_corpus_version())
            self.assertNotEqual(first, await store.active_corpus_version())

    async def test_tool_kind_conflicts_fail_before_dispatch_and_legacy_is_normalized(self):
        adapter = McpProductContentAdapter(Settings())
        adapter._call = AsyncMock(return_value={"products": []})
        for fields in ({"tool_kind": "product_search", "ranking_limit": 3}, {"tool_kind": "product_ranking"}):
            with self.assertRaises(ValueError):
                await adapter.search_products({"region": "US", **fields})
        adapter._call.assert_not_awaited()
        for fields, kind, arguments in [({"ranking_limit": 3}, "product_ranking", {"region": "US", "limit": 3}),
                                        ({"keyword": "杯"}, "product_search", {"region": "US", "keyword": "杯"})]:
            legacy = {"region": "US", **fields}
            self.assertEqual(ProductQuery.model_validate(legacy).tool_kind, kind)
            for query in (legacy, {**legacy, "tool_kind": kind}):
                await adapter.search_products(query)
                adapter._call.assert_awaited_with(kind, arguments)

    async def test_invalid_source_and_legacy_zero_never_create_a_handoff(self):
        run_id = "handoff-boundaries"
        quoted = await self.app.start(run_id, selected("查美国保温杯写英文口播，预算20", "prod-us-1"))
        self.tools.script = "原始正文"
        await self.app.confirm(run_id, {"quote_id": quoted["quote"]["quoteId"], "confirmed": True, "expected_revision": 0})
        graph, cfg = self.app._graph(self.tools), self.app._config(run_id)
        original = (await graph.aget_state(cfg)).values
        final = original["task_status"]
        async def reject(update, error):
            await graph.aupdate_state(cfg, {"content_task": final, "task_status": final, "slot_values": original["slot_values"],
                                           "plan": original["plan"], **update}, as_node="summarize")
            with self.assertRaises(error):
                await self.app.handoff_media(run_id, {"new_run_id": "must-not-exist"})
            self.assertIsNone(await self.app.observe("must-not-exist"))
        for status in ("QUEUED", "RUNNING", "FAILED", "CANCELLED"):
            await reject({"task_status": {**final, "status": status}}, RunConflictError)
        for invalid in ({"generatedContent": "  "}, {"taskId": "different-task"}):
            await reject({"task_status": {**final, **invalid}}, RunConflictError)
        await reject({"task_status": {**final, "claimReview": {**final["claimReview"], "status": "BLOCKED"}}},
                     RunConflictError)
        await reject({"task_status": {**final, "generatedContent": "核验后被偷换的稿件"}}, RunConflictError)
        await reject({"slot_values": {**original["slot_values"], "budget_max": 0}}, RunConflictError)
        await reject({"slot_values": {**original["slot_values"], "duration_seconds": 0}}, ValueError)
        for field in ("budget_max", "duration_seconds"):
            await reject({"slot_values": {}, "plan": {**original["plan"], field: 0}}, RunConflictError)
        self.assertEqual(self.tools.media_quote_calls, [])
        await graph.aupdate_state(cfg, {"content_task": final, "task_status": final, "plan": original["plan"],
                                        "slot_values": original["slot_values"]}, as_node="summarize")
        handed = await self.app.handoff_media(run_id, {"new_run_id": "verified-receipt"})
        self.assertEqual(handed["sourceContentSha256"], hashlib.sha256("原始正文".encode()).hexdigest())

    def test_score_versions_return_rows_from_each_actual_schema(self):
        with sqlite3.connect(":memory:") as db:
            for table, version in [("product_daily_stat", "radar-v2-exact-date"), ("market_radar_metrics", "v2")]:
                db.execute(f"CREATE TABLE {table} (product_id TEXT, score_version TEXT)")
                db.executemany(f"INSERT INTO {table} VALUES (?,?)", [("expected", version), ("stale", "v1")])
                query = f"SELECT product_id FROM {table} WHERE score_version = '{version}'"
                sql = validate_readonly_sql(query, dialect="mysql", allowed_tables=[table])
                self.assertEqual(db.execute(sql).fetchall(), [("expected",)])
                with self.assertRaises(SqlValidationError):
                    validate_readonly_sql(query.replace(version, "v1"), dialect="mysql", allowed_tables=[table])


if __name__ == "__main__":
    unittest.main()
