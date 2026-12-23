import unittest

from langgraph.types import Command

from content_support import ContentTools, selected
from flmh_agent.application.workflow import build_workflow
from flmh_agent.domain.content import ContentBusinessError
from flmh_agent.domain.models import AgentPlan, ProductQuery
from flmh_agent.domain.planning import RuleBasedPlanner


class FakeProductContent(ContentTools):
    def __init__(self, quote_amount=3.99):
        super().__init__()
        self.quote_amount = quote_amount
        self.submissions = []

    async def search_products(self, query):
        self.calls.append(("search", query))
        return {"source": "FIXTURE", "products": [{"id": "p-1", "title": "Fixture 耳机", "region": query["region"]}]}

    async def create_quote(self, request):
        self.calls.append("quote")
        return self.offer(request, "q-1", amount=self.quote_amount, currency="CNY", source="LOCAL")

    async def submit_task(self, request, idempotency_key):
        self.submissions.append((request, idempotency_key))
        return await super().submit_task(request, idempotency_key)


def creation(run, text):
    return {**selected(text), "run_id": run, "revision": 0}


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_dependency_layers_wait_for_parents_and_strip_planner_metadata(self):
        completed = set()
        class Planner:
            async def plan(self, request, slots):
                return AgentPlan(summary="layers", queries=[
                    ProductQuery(region="US", ranking_limit=1, query_id="parent"),
                    ProductQuery(region="CA", ranking_limit=1, query_id="child", depends_on=["parent"]),
                ], create_content=False, content_type="", source="RULES")
        class Tools(FakeProductContent):
            async def search_products(self, query):
                if query["region"] == "CA":
                    self_test.assertIn("US", completed)
                self_test.assertNotIn("depends_on", query)
                completed.add(query["region"])
                return await super().search_products(query)
        self_test = self
        result = await build_workflow(planner=Planner(), tools=Tools()).ainvoke(
            {"user_request": "compare"}, {"configurable": {"thread_id": "dag"}})
        self.assertEqual(len(result["product_results"]), 2)

    def build(self, tools):
        return build_workflow(
            planner=RuleBasedPlanner(),
            tools=tools,
        )

    async def test_content_task_is_gated_by_confirmation_and_status_is_read_back(self):
        tools = FakeProductContent()
        graph = self.build(tools)
        config = {"configurable": {"thread_id": "confirm-flow"}}
        request = creation("confirm-flow", "给我蓝牙耳机写口播脚本，预算不超过 50")

        paused = await graph.ainvoke(request, config=config)
        self.assertIn("__interrupt__", paused)
        self.assertEqual(tools.calls, ["detail", "quote"])

        finished = await graph.ainvoke(Command(resume={"confirmed": True}), config=config)
        self.assertEqual(tools.calls, ["detail", "quote", "confirm", "submit", "get"])
        self.assertEqual(len(tools.submissions), 1)
        submitted, key = tools.submissions[0]
        self.assertEqual(key, paused["quote"]["quoteId"])
        self.assertEqual(submitted["quote_id"], key)
        self.assertEqual(finished["task_status"]["status"], "SUCCEEDED")
        self.assertEqual(finished["content_brief"]["source"], "INPUT_REQUEST")

    async def test_rejection_never_confirms_or_submits(self):
        tools = FakeProductContent()
        graph = self.build(tools)
        config = {"configurable": {"thread_id": "reject-flow"}}
        await graph.ainvoke(creation("reject-flow", "写口播脚本预算不超过 50"), config=config)
        finished = await graph.ainvoke(Command(resume={"confirmed": False}), config=config)
        self.assertIn("用户已拒绝报价", finished["summary"])
        self.assertEqual(tools.calls, ["detail", "quote"])

    async def test_over_budget_quote_stops_before_confirmation(self):
        tools = FakeProductContent(quote_amount=51)
        result = await self.build(tools).ainvoke(
            creation("over-budget", "给我耳机写口播，预算不超过 50"),
            config={"configurable": {"thread_id": "over-budget"}},
        )
        self.assertNotIn("__interrupt__", result)
        self.assertEqual(tools.calls, ["detail", "quote"])
        self.assertFalse(result["budget_ok"])
        self.assertEqual(result["business_code"], "BUDGET_EXCEEDED")
        self.assertEqual(tools.receipts["q-1"]["status"], "CANCELLED")
        self.assertFalse(result["quote"])
        self.assertFalse(tools.submissions)

    async def test_independent_product_queries_run_in_parallel(self):
        class ParallelTools(FakeProductContent):
            def __init__(self):
                super().__init__()
                self.active = 0
                self.max_active = 0
                import asyncio
                self.both_started = asyncio.Event()

            async def search_products(self, query):
                import asyncio
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                if self.active == 2:
                    self.both_started.set()
                await asyncio.wait_for(self.both_started.wait(), timeout=2)
                self.active -= 1
                return {"products": [{"id": query["region"], "title": "Product", "region": query["region"]}]}

        tools = ParallelTools()
        class Planner:
            async def plan(self, request, slots):
                return AgentPlan(summary="parallel rankings", queries=[
                    ProductQuery(region=region, ranking_limit=1) for region in ("ID", "US")],
                    create_content=False, content_type="", source="RULES")

        result = await build_workflow(planner=Planner(), tools=tools).ainvoke(
            {"user_request": "比较印尼和美国榜单"},
            config={"configurable": {"thread_id": "parallel-search"}},
        )
        self.assertEqual(tools.max_active, 2)
        self.assertEqual([item["products"][0]["region"] for item in result["product_results"]], ["ID", "US"])

    async def test_changed_slot_increments_snapshot_version_and_invalidates_downstream(self):
        tools = FakeProductContent()
        result = await self.build(tools).ainvoke(
            {"user_request": "查蓝牙耳机", "slot_values": {"region": "ID"}, "slot_updates": {"region": "US"}},
            config={"configurable": {"thread_id": "slot-version"}},
        )
        self.assertEqual(result["slot_values"]["region"], "US")
        self.assertEqual(result["slot_version"], 1)
        self.assertIn("content_task", result["invalidated"])
        self.assertTrue(result["slot_snapshot"])


    async def test_inconsistent_legacy_key_never_submits_another_task(self):
        tools = FakeProductContent()
        graph = self.build(tools)
        config = {"configurable": {"thread_id": "preexisting-quote"}}
        await graph.ainvoke(creation("preexisting-quote", "写口播脚本预算不超过 50"), config)
        await graph.aupdate_state(config, {"idempotency_key": "prior-release-key"}, as_node="create_quote")
        await graph.ainvoke(None, config)
        with self.assertRaises(ContentBusinessError) as conflict:
            await graph.ainvoke(Command(resume={"confirmed": True}), config)
        self.assertEqual((conflict.exception.status, conflict.exception.code), (409, "QUOTE_REVISION_CONFLICT"))
        self.assertFalse(tools.submissions)

    async def test_preexisting_consistent_key_submits_exactly_once(self):
        tools = FakeProductContent()
        graph = self.build(tools)
        config = {"configurable": {"thread_id": "preexisting-valid"}}
        offered = await graph.ainvoke(creation("preexisting-valid", "写口播脚本预算不超过 50"), config)
        await graph.ainvoke(None, config)
        await graph.ainvoke(Command(resume={"confirmed": True}), config)
        self.assertEqual([key for _, key in tools.submissions], [offered["quote"]["quoteId"]])
