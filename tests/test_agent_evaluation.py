"""脚本化网关只用于核对计量与评分协议。"""
import argparse
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from flmh_agent.config import Settings
from flmh_agent.domain.models import ProductQuery
from flmh_agent.evaluate_agent import (
    DATA_DIR, ENDPOINT, HISTORY_CHARS, MAX_TOKENS, MEMORY_PROMPT, PURPOSE, REACT_PROMPT, Dialogue, EvalError, MeasuredGateway,
    evaluate, history_window, load_cases, measure, summarize, usage_fields,
)


def reply(content, **overrides):
    return {"content": json.dumps(content, ensure_ascii=False), "source": "OPENAI_COMPATIBLE", "provider": "unit",
            "model": "unit-model", "usage": {"inputTokens": 10, "outputTokens": 2}, **overrides}


def plan(queries):
    return {"summary": "按市场查询", "queries": queries, "create_content": False, "content_type": ""}


class AgentEvaluationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cases, self.catalog, _ = load_cases(DATA_DIR, "all", set())
        self.samples = {case.id: case for items in cases.values() for case in items}

    def test_memory_fixture_has_long_dialogues_and_scored_coverage(self):
        cases, _, _ = load_cases(DATA_DIR, "memory", set())
        dialogues = cases["memory"]
        self.assertEqual(len(dialogues), 12)
        self.assertTrue(all(12 <= len(dialogue.turns) <= 16 for dialogue in dialogues))
        labeled_fields = sum(len(turn.check.model_fields_set) for dialogue in dialogues
                             for turn in dialogue.turns if turn.check is not None)
        self.assertGreaterEqual(labeled_fields, 180)
        self.assertTrue(all(150 <= len(t.assistant) <= 350 for d in dialogues for t in d.turns))
        self.assertEqual(HISTORY_CHARS, 2400)
        evicted, clipped = set(), set()
        for dialogue in dialogues:
            history = []
            for turn in dialogue.turns:
                _, info = history_window(history, "message", HISTORY_CHARS)
                if info["dropped_messages"]:
                    evicted.add(dialogue.id)
                if info["dropped_chars"]:
                    clipped.add(dialogue.id)
                history.extend(("用户：" + turn.user, "助手：" + turn.assistant))
        self.assertGreaterEqual(len(evicted), 6)
        self.assertTrue({"character-cutoff", "long-script-edit"} <= clipped)

    def test_handoffs_score_hidden_constraints_and_recently_updated_controls(self):
        dialogues = load_cases(DATA_DIR, "memory", set())[0]["memory"]
        regions = {"US":"美国", "CA":"加拿大", "GB":"英国", "TH":"泰国", "VN":"越南", "ID":"印尼"}
        hidden, controls = set(), set()
        for d in dialogues:
            prior = [line for t in d.turns[:-1] for line in ("用户：" + t.user, "助手：" + t.assistant)]
            visible = history_window(prior, "message", HISTORY_CHARS)[0] + "\n" + d.turns[-1].user
            values = d.turns[-1].check.model_dump(exclude_unset=True)
            self.assertEqual(set(values), {"product", "region", "product_max_price", "budget_max"})
            # 测字面证据是否可见，不推断模型是否能猜对。撤销(null)不当成“丢失的值”。
            patterns = [re.escape(values["product"]), rf'{values["region"]}|{regions[values["region"]]}']
            patterns += [rf'(?<!\d){v:g}(?!\d)' for key in ("product_max_price", "budget_max")
                         if (v := values[key]) is not None]
            if any(not re.search(p, visible) for p in patterns):
                hidden.add(d.id)
            elif all(v is not None for v in values.values()):
                controls.add(d.id)
        self.assertGreaterEqual(len(hidden), 8)
        self.assertTrue({"budget-is-not-price", "multi-market-handoff"} <= controls)

    async def test_react_prompts_require_flat_query_objects_and_reject_wrappers(self):
        self.assertIn("扁平对象", REACT_PROMPT)
        self.assertIn('"tool"', REACT_PROMPT)
        self.assertIn('"arguments"', REACT_PROMPT)
        self.assertIn('{"query":{"tool_kind":"product_search","region":"US","keyword":"露营灯"}}', REACT_PROMPT)
        self.assertIn('{"query":{"tool_kind":"product_ranking","region":"CA","ranking_limit":1}}', REACT_PROMPT)
        with self.assertRaises(ValidationError) as raised:
            ProductQuery.model_validate({"tool": "product_search", "arguments": {"region": "US"}})
        self.assertIn("extra_forbidden", {error["type"] for error in raised.exception.errors()})

        suites, _, _ = load_cases(DATA_DIR, "planning_dag_extended", set())
        task = next(case for case in suites["planning_dag_extended"] if case.id == "us-cup-trend-and-creators-parallel")
        final = {"answer": {target.query.query_id: target.ids for target in task.checks}}
        _, requests = await self.play(task, "react", [reply(final)])
        prompt = requests[0]["messages"][0]["content"]
        for text in ("扁平对象", "tool_kind", "product_id", "trend_days", "creator_limit", "query_id",
                     '"tool"', '"arguments"', '"depends_on"', '"category_from_query"', '"product_id_from_query"', "target_language", "knowledge_query"):
            self.assertIn(text, prompt)
        self.assertIn('{"query":{"tool_kind":"product_trend"', prompt)

    async def test_memory_language_prompt_uses_region_subtag_examples_only_for_labeled_suite(self):
        async def capture_prompt(dialogue):
            requests = []

            def handler(request):
                requests.append(request)
                return httpx.Response(200, json=reply({"updates": {"target_language": "id-ID"},
                                                       "constraints": {"target_language": "id-ID"}}))

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://evaluation.test") as client:
                gateway = MeasuredGateway(Settings(), client, "unit", "unit-model")
                result = await measure(dialogue, "slots", gateway, self.catalog, "message", HISTORY_CHARS)
            self.assertEqual(result["status"], "completed")
            return json.loads(requests[0].content)["messages"][0]["content"]

        language = Dialogue.model_validate({"id": "language-prompt", "turns": [
            {"user": "请记住我使用印尼语。", "assistant": "已记录。", "check": {"target_language": "id-ID"}}]})
        regular = Dialogue.model_validate({"id": "regular-memory-prompt", "turns": [
            {"user": "商品是露营灯。", "assistant": "已记录。", "check": {"product": "露营灯"}}]})
        language_prompt = await capture_prompt(language)
        regular_prompt = await capture_prompt(regular)
        self.assertIn("五个", language_prompt)
        self.assertIn("id-ID", language_prompt)
        self.assertIn("th-TH", language_prompt)
        self.assertEqual(regular_prompt, MEMORY_PROMPT)

    def test_planning_fixture_has_market_breadth_and_dependency_chains(self):
        cases, catalog, _ = load_cases(DATA_DIR, "planning", set())
        tasks = {task.id: task for task in cases["planning"]}
        self.assertEqual(len(tasks), 16)
        self.assertGreaterEqual(len(catalog), 25)
        self.assertEqual({product.region for product in catalog}, {"US", "CA", "ID", "GB", "TH", "VN"})
        self.assertGreaterEqual(len({product.category for product in catalog}), 5)
        self.assertTrue(all(target.after_region is None for target in tasks["four-market-independent"].checks))
        chain = tasks["two-level-category-chain"].checks
        self.assertEqual([target.after_region for target in chain], [None, "US", "CA"])
        self.assertEqual([len(tasks[name].checks) for name in ("single-price", "simple-market-baseline")], [1, 1])

    async def play(self, case, arm, replies):
        requests = []

        def handler(request):
            self.assertEqual((request.method, request.url.path), ("POST", ENDPOINT))
            payload = json.loads(request.content)
            self.assertEqual((payload["purpose"], payload["temperature"], payload["maxTokens"], payload["responseFormat"]),
                             (PURPOSE, 0.0, MAX_TOKENS, "json_object"))
            requests.append(payload)
            response = replies[len(requests) - 1]
            return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://evaluation.test") as client:
            gateway = MeasuredGateway(Settings(), client, "unit", "unit-model")
            row = await measure(case, arm, gateway, self.catalog, "message", HISTORY_CHARS)
        self.assertEqual(len(requests), len(replies))
        return row, requests

    async def test_cross_market_same_observations_but_distinct_model_and_dispatch_counts(self):
        task = self.samples["bound-category"]
        origin = {"region": "US", "keyword": "露营灯"}
        ranking = {"region": "CA", "ranking_limit": 1}
        destination = {"region": "ID", "max_price": 35}
        final = {"answer": {t.query.region: t.ids for t in task.checks}}
        dag = plan([{**origin, "query_id": "a"}, ranking,
                    {**destination, "category_from_query": "a", "depends_on": ["a"]}])
        planned, requests = await self.play(task, "planner", [reply(dag), reply(final)])
        serial, _ = await self.play(task, "react", [reply({"query": origin}), reply({"query": ranking}),
                                    reply({"query": {**destination, "category": "LT-07"}}), reply(final)])
        self.assertNotIn("us-a4", requests[0]["messages"][-1]["content"])
        self.assertEqual(json.loads(requests[0]["messages"][-1]["content"]), {"request": task.request, "slots": {}})
        self.assertIn("可用只读查询", requests[0]["messages"][0]["content"])
        for row, expected in [(planned, (2, 3, 2, 1)), (serial, (4, 3, 3, 0))]:
            self.assertTrue(row["correct"])
            self.assertEqual(tuple(row["metrics"][k] for k in ("model_calls", "tool_calls", "tool_batches", "parallel_batches")), expected)
            self.assertEqual(row["metrics"]["decision_and_tool_rounds"], expected[0] + expected[2])
            self.assertEqual(row["metrics"]["total_tokens"], expected[0] * 12)
        self.assertEqual([len(batch) for batch in planned["tool_trace"]], [2, 1])
        self.assertEqual([event for batch in planned["tool_trace"] for event in batch],
                         [event for batch in serial["tool_trace"] for event in batch])

    async def test_answer_alone_or_simultaneous_category_guess_has_no_dependency_evidence(self):
        task = self.samples["bound-category"]
        final = {"answer": {t.query.region: t.ids for t in task.checks}}
        guess, _ = await self.play(task, "react", [reply(final)])
        self.assertFalse(guess["correct"])
        self.assertEqual(guess["metrics"]["tool_calls"], 0)
        self.assertTrue(guess["early_stop"])
        flat = [t.query.model_dump(exclude_unset=True) for t in task.checks]
        concurrent, _ = await self.play(task, "planner", [reply(plan(flat)), reply(final)])
        self.assertFalse(concurrent["correct"])
        self.assertEqual(concurrent["query_evidence"], {"US": True, "CA": True, "ID": False})
        flat[0]["query_id"] = "origin"
        flat[-1]["depends_on"] = ["origin"]
        unbound, _ = await self.play(task, "planner", [reply(plan(flat)), reply(final)])
        self.assertEqual(unbound["metrics"]["tool_batches"], 2)
        self.assertFalse(unbound["query_evidence"]["ID"])

    async def test_failed_binding_and_react_limit_count_only_dispatched_tools(self):
        task = self.samples["bound-category"]
        dag = plan([{"region": "US", "keyword": "没有这个商品", "query_id": "x"},
                    {"region": "ID", "depends_on": ["x"], "category_from_query": "x"}])
        row, _ = await self.play(task, "planner", [reply(dag)])
        self.assertEqual(row["status"], "failed")
        self.assertIn("CATEGORY_BINDING_SOURCE_EMPTY", row["error"])
        self.assertEqual(row["metrics"]["tool_calls"], 1)
        limited, _ = await self.play(task, "react", [reply({"query": {"region": "US"}})] * 5)
        self.assertEqual(limited["status"], "failed")
        self.assertTrue(limited["early_stop"])
        self.assertEqual((limited["metrics"]["model_calls"], limited["metrics"]["tool_calls"]), (5, 4))

    async def test_measured_gateway_accepts_three_remote_sources(self):
        for source in ("OPENAI_RESPONSES", "OPENAI_COMPATIBLE", "ANTHROPIC_MESSAGES"):
            with self.subTest(source=source):
                transport = httpx.MockTransport(lambda request: httpx.Response(200, json=reply({}, source=source)))
                async with httpx.AsyncClient(transport=transport, base_url="http://evaluation.test") as client:
                    gateway = MeasuredGateway(Settings(), client, "unit", "unit-model")
                    result = await gateway.complete(purpose=PURPOSE, messages=[{"role": "user", "content": "test"}])
                self.assertEqual(result["source"], source)
                self.assertEqual(gateway.calls[0]["source"], source)
                self.assertTrue(gateway.calls[0]["pinned_response"])

    async def test_rejected_gateway_response_or_identity_is_never_counted_as_verified_usage(self):
        for bad in [httpx.Response(401), reply({}, source="LOCAL_DETERMINISTIC"), reply({}, source="RULES"),
                    reply({}, source=""), reply({}, source=None),
                    reply({}, provider="fallback"), reply({}, model="other")]:
            with self.subTest(bad=bad):
                row, _ = await self.play(self.samples["single-price"], "planner", [bad])
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["metrics"]["model_calls"], 1)
                self.assertEqual(row["metrics"]["pinned_model_responses"], 0)
                self.assertIsNone(row["metrics"]["total_tokens"])
                self.assertIn("error", row["model_trace"][0])

    async def test_usage_partials_real_zero_and_invalid_json(self):
        self.assertEqual(usage_fields(None)["usage_status"], "missing")
        for value in (True, -1, "9", 1.5):
            self.assertEqual(usage_fields({"inputTokens": value})["usage_status"], "invalid")
        task = self.samples["single-price"]
        query = task.checks[0].query.model_dump(exclude_unset=True)
        final = {"answer": {"US": task.checks[0].ids}}
        row, _ = await self.play(task, "react", [reply({"query": query}, usage={"inputTokens": 0, "outputTokens": 2}),
                                                  reply(final, usage={"inputTokens": 0})])
        self.assertTrue(row["correct"])
        self.assertEqual(row["metrics"]["input_tokens"], 0)
        self.assertIsNone(row["metrics"]["output_tokens"])
        self.assertIsNone(row["metrics"]["total_tokens"])
        self.assertEqual(row["metrics"]["usage_status"], "partial")
        malformed, _ = await self.play(task, "react", [{**reply({}), "content": "这不是 JSON"}])
        self.assertEqual(malformed["status"], "failed")
        self.assertEqual(malformed["metrics"]["total_tokens"], 12)

    def test_window_counts_current_message_and_truncates_history_from_left(self):
        messages = [f"message {i}" for i in range(26)]
        for unit, count in [("message", 11), ("turn", 24)]:
            text, info = history_window(messages, unit, 1000)
            self.assertEqual(text, "\n".join(messages[-count:]))
            self.assertEqual(info, {"dropped_messages": 26 - count, "dropped_chars": 0})
        dialogue = self.samples["character-cutoff"]
        history = [line for t in dialogue.turns[:2] for line in (t.user, t.assistant)]
        text, info = history_window(history, "message", HISTORY_CHARS)
        self.assertIn("收纳盒", text)
        self.assertEqual(info, {"dropped_messages": 0, "dropped_chars": 0})
        long_history = ["x" * 1800, "y" * 1800]
        text, info = history_window(long_history, "message", HISTORY_CHARS)
        self.assertEqual(text, ("\n".join(long_history))[-HISTORY_CHARS:])
        self.assertEqual(info, {"dropped_messages": 0, "dropped_chars": 1201})
        self.assertGreater(len(self.samples["window-eviction"].turns), 13)

    async def test_slots_only_store_model_updates_and_missing_is_not_an_explicit_clear(self):
        case = Dialogue.model_validate({"id": "unit-memory", "turns": [
            {"user": "美国，商品最多40，制作预算20。", "assistant": "已记录。", "check": {"region": "US"}},
            {"user": "只改制作预算到10。", "assistant": "收到改动。", "check": {"budget_max": 10, "product_max_price": 40}},
            {"user": "撤销商品限价。", "assistant": "好。", "check": {"region": "US", "product_max_price": None}}]})
        wrong_region = {"region": "GB", "product_max_price": 40, "budget_max": 20}
        replies = [reply({"updates": wrong_region, "constraints": wrong_region}),
                   reply({"updates": {"budget_max": 10}, "constraints": {**wrong_region, "budget_max": 10}}),
                   reply({"updates": {"product_max_price": None}, "constraints": {"region": "GB"}})]
        stored, slot_requests = await self.play(case, "slots", replies)
        _, window_requests = await self.play(case, "history12", replies)
        for req_a, req_b, turn in zip(slot_requests, window_requests, case.turns):
            self.assertEqual(req_a["messages"][0], req_b["messages"][0])
            for req in (req_a, req_b):
                body = json.loads(req["messages"][-1]["content"])
                self.assertEqual(set(body), {"context", "user"})
                self.assertEqual(body["user"], turn.user)
        third = json.loads(slot_requests[2]["messages"][-1]["content"])["context"]
        self.assertEqual(third["slots"], {**wrong_region, "budget_max": 10})
        self.assertEqual(third["versions"], {"region": 1, "product_max_price": 1, "budget_max": 2})
        history = json.loads(window_requests[2]["messages"][-1]["content"])["context"]["history"]
        self.assertIn("助手：收到改动。", history)
        self.assertNotIn("GB", history)
        self.assertEqual(stored["constraints"]["matched"], 2)
        self.assertEqual(stored["constraints"]["expected"], 5)
        self.assertEqual(stored["turns"][-1]["matched_fields"], [])

    async def test_failed_turn_preserves_all_labels_and_marks_unscored_followups(self):
        case = self.samples["budget-is-not-price"]
        first = case.turns[0].check.model_dump(exclude_unset=True)
        row, _ = await self.play(case, "slots", [reply({"updates": first, "constraints": first}), httpx.Response(503)])
        self.assertEqual(row["status"], "failed")
        self.assertEqual([t["status"] for t in row["turns"]],
                         ["completed", "failed"] + ["skipped_after_error"] * (len(case.turns) - 2))
        counts = row["constraints"]
        self.assertEqual(counts["matched"], len(first))
        self.assertEqual(counts["expected"], sum(len(t.check.model_fields_set) for t in case.turns))
        self.assertTrue(row["early_stop"])
        self.assertEqual(counts["unscored"], counts["expected"] - len(first))
        self.assertIsNone(counts["retention_rate"])
        self.assertEqual(row["metrics"]["usage_complete_calls"], 1)
        self.assertIsNone(row["metrics"]["total_tokens"])

    async def test_summary_keeps_failed_and_missing_usage_out_of_paired_statistics(self):
        task = self.samples["single-price"]
        query = task.checks[0].query.model_dump(exclude_unset=True)
        final = {"answer": {"US": task.checks[0].ids}}
        planner, _ = await self.play(task, "planner", [reply(plan([query])), reply(final)])
        react, _ = await self.play(task, "react", [reply({"query": query}), reply(final, usage=None)])
        failed, _ = await self.play(task, "planner", [httpx.Response(429)])
        records = [planner, react, {**failed, "case_id": "failed"}, {**react, "case_id": "failed"}]
        summary = summarize("planning", records)
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["paired_ids"], [task.id])
        self.assertEqual(summary["usage_paired_ids"], [])
        self.assertIsNone(summary["paired_token_reduction"]["total_tokens"])
        self.assertEqual(summary["arms"]["planner"]["failed_ids"], ["failed"])
        self.assertEqual(summary["arms"]["planner"]["early_stop_ids"], ["failed"])
        self.assertEqual(summary["arms"]["planner"]["attempted"], 2)
        self.assertEqual(summary["arms"]["react"]["paired_means"]["tool_calls"], 1)
        self.assertEqual(summary["arms"]["planner"]["paired_means"]["decision_and_tool_rounds"], 3)
        self.assertEqual(summary["arms"]["react"]["paired_means"]["decision_and_tool_rounds"], 3)
        full_react, _ = await self.play(task, "react", [reply({"query": query}, usage={"inputTokens": 30, "outputTokens": 2}), reply(final)])
        complete = summarize("planning", [planner, full_react])
        self.assertEqual(complete["usage_paired_ids"], [task.id])
        self.assertEqual(complete["paired_token_reduction"]["input_tokens"], 0.5)

    async def test_file_entry_records_incomplete_usage_and_preserves_existing_delivery(self):
        task = self.samples["single-price"]
        query = task.checks[0].query.model_dump(exclude_unset=True)
        final = {"answer": {"US": task.checks[0].ids}}
        replies = iter([reply(plan([query])), reply(final), reply({"query": query}), reply(final, usage=None)])

        def handler(request):
            self.assertEqual(json.loads(request.content)["maxTokens"], 8192)
            self.assertEqual(request.headers["Authorization"], "Bearer unit-user-token")
            self.assertEqual(request.headers["X-Service-Key"], "unit-service-key")
            return httpx.Response(200, json=next(replies))

        real_client = httpx.AsyncClient

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "AGENT_EVAL_BEARER_TOKEN": "unit-user-token", "MODEL_GATEWAY_API_KEY": "unit-service-key",
            "MODEL_GATEWAY_URL": "http://evaluation.test"}, clear=True), patch.object(httpx, "AsyncClient", client):
            path = Path(tmp) / "run.jsonl"
            args = argparse.Namespace(data_dir=DATA_DIR, suite="planning", case=[task.id], output=path,
                                      model="unit-model", provider="unit", history_unit="message", history_chars=HISTORY_CHARS)
            self.assertEqual(await evaluate(args), 1)
            saved = path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in saved.splitlines()]
            self.assertEqual([r["kind"] for r in records], ["metadata", "case", "case", "summary"])
            self.assertEqual(records[0]["expected_sources"], ["ANTHROPIC_MESSAGES", "OPENAI_COMPATIBLE", "OPENAI_RESPONSES"])
            self.assertEqual(records[-1]["suites"]["planning"]["usage_paired_ids"], [])
            self.assertNotIn("unit-user-token", saved)
            self.assertNotIn("unit-service-key", saved)
            with self.assertRaises(FileExistsError):
                await evaluate(args)
            self.assertEqual(path.read_text(encoding="utf-8"), saved)

    async def test_custom_max_tokens_propagates_consistently_across_arms(self):
        task = self.samples["single-price"]
        query = task.checks[0].query.model_dump(exclude_unset=True)
        final = {"answer": {"US": task.checks[0].ids}}
        seen_max_tokens = []
        replies = iter([reply(plan([query])), reply(final), reply({"query": query}), reply(final)])

        def handler(request):
            payload = json.loads(request.content)
            seen_max_tokens.append(payload["maxTokens"])
            return httpx.Response(200, json=next(replies))

        real_client = httpx.AsyncClient

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "AGENT_EVAL_BEARER_TOKEN": "unit-user-token", "MODEL_GATEWAY_API_KEY": "unit-service-key",
            "MODEL_GATEWAY_URL": "http://evaluation.test"}, clear=True), patch.object(httpx, "AsyncClient", client):
            path = Path(tmp) / "run-4096.jsonl"
            args = argparse.Namespace(data_dir=DATA_DIR, suite="planning", case=[task.id], output=path,
                                      model="unit-model", provider="unit", history_unit="message",
                                      history_chars=HISTORY_CHARS, max_tokens=4096)
            self.assertEqual(await evaluate(args), 0)
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(records[0]["max_tokens"], 4096)
            self.assertEqual(seen_max_tokens, [4096, 4096, 4096, 4096])

        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=reply({}))),
                                     base_url="http://evaluation.test") as http_client:
            gateway = MeasuredGateway(Settings(), http_client, "unit", "unit-model", max_tokens=8192)
            with self.assertRaises(EvalError):
                await gateway.complete(purpose=PURPOSE, messages=[{"role": "user", "content": "x"}], max_tokens=2048)
