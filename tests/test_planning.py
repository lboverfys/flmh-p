import unittest

from flmh_agent.domain.planning import RuleBasedPlanner
from flmh_agent.domain.routing import AdaptivePlanner
from flmh_agent.domain.slots import update_slots
from flmh_agent.domain.models import AgentPlan, ProductQuery


class PlanningTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_dependencies_reject_cycles_unknown_and_duplicate_ids(self):
        base = {"summary": "DAG", "create_content": False, "content_type": "", "source": "RULES"}
        for queries in (
            [ProductQuery(region="US", query_id="a", depends_on=["b"]), ProductQuery(region="CA", query_id="b", depends_on=["a"])],
            [ProductQuery(region="US", query_id="a", depends_on=["missing"])],
            [ProductQuery(region="US", query_id="a"), ProductQuery(region="CA", query_id="a")],
        ):
            with self.assertRaises(ValueError):
                AgentPlan(**base, queries=queries)
    async def test_creator_data_is_not_a_creator_count(self):
        slots = {"product_id": "cam-01", "region": "TH"}
        for planner in (RuleBasedPlanner(), AdaptivePlanner(RuleBasedPlanner(), None)):
            with self.subTest(planner=type(planner).__name__):
                data = await planner.plan("查看所选商品近30天趋势和关联达人数据", slots)
                self.assertEqual({"product_trend", "product_creators"},
                                 {q.tool_kind for q in data.queries if q.tool_kind != "product_search"})
                self.assertIsNone(data.product_history_id)
                for noun in ("关联达人数", "关联达人数量"):
                    counts = await planner.plan("查看所选商品的" + noun, slots)
                    self.assertEqual("cam-01", counts.product_history_id)
                    self.assertEqual([], counts.queries)

    async def test_local_planner_parses_product_content_budget_and_region(self):
        plan = await RuleBasedPlanner().plan(
            "请帮我在美国查露营灯并写口播脚本，预算不超过 30", {}
        )
        self.assertEqual(plan.source, "RULES")
        self.assertEqual(plan.queries[0].region, "US")
        self.assertEqual(plan.queries[0].keyword, "露营灯")
        self.assertEqual(plan.budget_max, 30)
        self.assertTrue(plan.create_content)

    async def test_purchase_and_creation_limits_are_scoped_by_intent_and_label(self):
        planner = RuleBasedPlanner()
        for text in ("查美国露营灯，预算不超过50元", "查美国露营灯，不高于50", "查美国露营灯，商品限价50"):
            with self.subTest(text=text):
                plan = await planner.plan(text, {})
                self.assertFalse(plan.create_content)
                self.assertIsNone(plan.budget_max)
                self.assertIsNone(plan.budget_currency)
                self.assertEqual((plan.queries[0].keyword, plan.queries[0].max_price), ("露营灯", 50))
        for fields in ("商品价格不超过100元，创作预算上限10美元", "内容预算10美元，商品单价最多100元",
                       "商品预算100元，制作预算10美元"):
            with self.subTest(fields=fields):
                plan = await planner.plan("查美国露营灯并写口播，" + fields, {})
                self.assertEqual((plan.budget_max, plan.budget_currency), (10, "USD"))
                self.assertEqual((plan.queries[0].keyword, plan.queries[0].max_price), ("露营灯", 100))
        plan = await planner.plan("查露营灯写口播，口播不超过100字", {})
        self.assertIsNone(plan.queries[0].max_price)
        self.assertIsNone(plan.budget_max)

    async def test_regional_price_limits_and_explicit_null(self):
        request = "查美国露营灯单价10元，印尼帐篷单价20元，写口播，创作预算30美元"
        plan = await RuleBasedPlanner().plan(request, {})
        self.assertEqual([(q.region, q.keyword, q.max_price) for q in plan.queries], [("US", "露营灯", 10), ("ID", "帐篷", 20)])
        self.assertEqual((plan.budget_max, plan.budget_currency), (30, "USD"))
        cleared = await RuleBasedPlanner().plan(request, {"product_max_price": None, "budget_max": 5})
        self.assertEqual([q.max_price for q in cleared.queries], [None, None])
        self.assertEqual(cleared.budget_max, 5)
        joined = await RuleBasedPlanner().plan("查美国灯限价10元、印尼帐篷限价20元", {})
        self.assertEqual([(q.region, q.keyword, q.max_price) for q in joined.queries], [("US", "灯", 10), ("ID", "帐篷", 20)])
        mixed = await RuleBasedPlanner().plan("查美国商品，预算10元、印尼帐篷限价20元，创作预算30美元", {})
        self.assertEqual([(q.keyword, q.max_price) for q in mixed.queries], [(None, 10), ("帐篷", 20)])
        self.assertEqual((mixed.budget_max, mixed.budget_currency), (30, "USD"))
        shared = await RuleBasedPlanner().plan("查美国和印尼露营灯，限价15元", {})
        self.assertEqual([(q.keyword, q.max_price) for q in shared.queries], [("露营灯", 15)] * 2)
        scoped = await RuleBasedPlanner().plan(request, {"region": "ID"})
        self.assertEqual([(q.region, q.keyword, q.max_price) for q in scoped.queries],
                         [("US", "露营灯", 10), ("ID", "帐篷", 20)])

    async def test_catalog_search_keeps_product_words_separate_from_the_market(self):
        for request, market, term in (("请帮我检索印尼目录的「户外灯」, 只查商品", "ID", "户外灯"),
                                      ("检索 UK 目录的“目录架”", "GB", "目录架"),
                                      ("查越南目录架", "VN", "目录架")):
            with self.subTest(request=request):
                plan = await RuleBasedPlanner().plan(request, {})
                self.assertEqual([(q.region, q.keyword) for q in plan.queries], [(market, term)])

    async def test_market_before_selection_verb_keeps_the_quoted_name_and_price_limit(self):
        slots = {"region": "TH", "product_max_price": 25, "product_currency": "THB"}
        for text, expected in (("泰国选品“Travel Camera C1”", "Travel Camera C1"),
                               ("泰国推荐一款「相机」", "相机"), ("泰国“选品助手”", "选品助手")):
            with self.subTest(text=text):
                plan = await RuleBasedPlanner().plan(text, slots)
                self.assertEqual([(q.region, q.keyword, q.max_price, q.currency) for q in plan.queries],
                                 [("TH", expected, 25, "THB")])

    async def test_english_find_only_strips_the_command_and_preserves_quoted_product_names(self):
        planner = RuleBasedPlanner()
        for text, expected in (("Find an LED lamp", "LED lamp"), ('find "Find a Way"', "Find a Way"),
                               ("find the cam-01", "cam-01"), ("Findaway", "Findaway")):
            with self.subTest(text=text):
                plan = await planner.plan(text, {})
                self.assertEqual(plan.queries[0].keyword, expected)

    async def test_independent_region_queries_and_bi_intent(self):
        planner = RuleBasedPlanner()
        products = await planner.plan("比较印尼和美国蓝牙耳机", {})
        self.assertEqual([query.region for query in products.queries], ["ID", "US"])
        bi = await planner.plan("统计美国最近销量和 GMV 增长排行", {})
        self.assertEqual(bi.analysis_question, "统计美国最近销量和 GMV 增长排行")
        self.assertEqual(bi.queries, [])

    async def test_slots_reject_unknown_names_and_normalize_region(self):
        slots, invalidated = update_slots({"region": "ID"}, {"region": "us"})
        self.assertEqual(slots["region"], "US")
        self.assertIn("quote", invalidated)
        with self.assertRaisesRegex(ValueError, "unknown slot"):
            update_slots({}, {"tenant": "x"})
        with self.assertRaisesRegex(ValueError, "at most 80"):
            update_slots({}, {"product": "x" * 81})

    def test_only_price_invalidates_selection_and_both_amounts_validate(self):
        slots, affected = update_slots({"product_max_price": 0}, {"budget_max": 10})
        self.assertEqual(slots["product_max_price"], 0)
        for name in ("product_results", "selected_product", "content_brief", "product_history"):
            self.assertNotIn(name, affected)
        self.assertTrue({"quote", "confirmation", "content_task"} <= set(affected))
        _, affected = update_slots(slots, {"product_max_price": None})
        self.assertTrue({"product_results", "selected_product", "quote"} <= set(affected))
        self.assertTrue({"product_history", "product_detail", "product_daily"} <= set(affected))
        for field in ("product_max_price", "budget_max"):
            for invalid in (True, -1, "10", float("inf"), float("nan")):
                with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, field):
                    update_slots({}, {field: invalid})
