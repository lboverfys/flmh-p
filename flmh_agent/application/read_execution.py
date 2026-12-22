from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

import httpx

from flmh_agent.domain.models import AgentPlan, ProductQuery

T = TypeVar("T")


class ReadFailure(RuntimeError):
    """Safe, stable failure code for a single read. Original failures remain in the exception chain."""


class ReadBudget:
    def __init__(self, limit: int, seconds: float, saved: Mapping[str, Any]):
        self.limit = min(limit, 6)
        # One tool and at most one decision per plan node, plus catalog/binding and corpus snapshot reads.
        self.max_calls = 2 * self.limit + 5
        self.calls = int(saved.get("calls", 0))
        self.reads = int(saved.get("reads", 0))
        self.decisions = int(saved.get("decisions", 0))
        remaining = min(seconds, saved.get("remainingMs", seconds * 1000) / 1000)
        self.deadline = asyncio.get_running_loop().time() + remaining

    def snapshot(self) -> dict[str, int]:
        remaining = max(0, math.floor((self.deadline - asyncio.get_running_loop().time()) * 1000))
        return {"calls": self.calls, "reads": self.reads, "decisions": self.decisions, "maxCalls": self.max_calls,
                "maxQueries": self.limit, "remainingMs": remaining}

    def check(self) -> None:
        if asyncio.get_running_loop().time() >= self.deadline:
            raise ReadFailure("READ_TIME_EXHAUSTED")
        if self.calls >= self.max_calls:
            raise ReadFailure("READ_CALLS_EXHAUSTED")

    async def run(self, operation: Callable[[], Awaitable[T]], *, kind: str = "read") -> T:
        self.check()
        if kind in {"read", "bi"}:
            if self.reads >= self.limit:
                raise ReadFailure("READ_CALLS_EXHAUSTED")
            self.reads += 1
        elif kind == "decision":
            if self.decisions >= self.limit:
                raise ReadFailure("READ_CALLS_EXHAUSTED")
            self.decisions += 1
        self.calls += 1
        try:
            async with asyncio.timeout_at(self.deadline):
                value = await operation()
            if asyncio.get_running_loop().time() >= self.deadline:
                raise ReadFailure("READ_TIME_EXHAUSTED")
            if kind == "corpus" and not isinstance(value, str):
                raise ReadFailure("TOOL_RESPONSE_INVALID:corpus")
            if kind in {"read", "bi", "metadata", "evidence"} and not isinstance(value, Mapping):
                raise ReadFailure("TOOL_RESPONSE_INVALID:" + kind)
            return value
        except (PermissionError, ReadFailure):
            raise
        except httpx.HTTPStatusError as failure:
            status = failure.response.status_code
            if status in (401, 403):
                raise
            raise ReadFailure(f"TOOL_HTTP_{status}") from failure
        except TimeoutError as failure:
            expired = asyncio.get_running_loop().time() >= self.deadline
            raise ReadFailure("READ_TIME_EXHAUSTED" if expired else "TOOL_TIMEOUT") from failure
        except ExceptionGroup as failure:
            if failure.subgroup(lambda exc: isinstance(exc, PermissionError) or
                                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403)):
                raise
            raise ReadFailure("TOOL_FAILED:" + type(failure).__name__) from failure
        except (KeyError, ValueError, TypeError, IndexError) as failure:
            if kind == "bi":
                raise
            if kind == "decision":
                raise ReadFailure("READ_ACTION_NOT_ALLOWED") from failure
            raise ReadFailure("TOOL_RESPONSE_INVALID:" + type(failure).__name__) from failure
        except (httpx.RequestError, OSError, RuntimeError) as failure:
            raise ReadFailure("TOOL_FAILED:" + type(failure).__name__) from failure

    def validate_graph(self, queries: list[dict[str, Any]]) -> None:
        self.check()
        if not 1 <= len(queries) <= self.limit:
            raise ReadFailure("READ_PLAN_LIMIT")
        nodes = {query.get("query_id") or f"query-{i}": set(query.get("depends_on", []))
                 for i, query in enumerate(queries, 1)}
        depth = 0
        if len(nodes) != len(queries) or any(deps - nodes.keys() for deps in nodes.values()):
            raise ValueError("query dependencies must reference distinct validated nodes")
        complete = set()
        while nodes:
            ready = [name for name, dependencies in nodes.items() if dependencies <= complete]
            if not ready:
                raise ValueError("cyclic query dependencies")
            depth += 1
            if depth > self.limit:
                raise ReadFailure("READ_DEPTH_EXHAUSTED")
            complete.update(ready)
            for name in ready:
                del nodes[name]


def repair_binding(name: str, queries: list[dict[str, Any]], repairs: dict[str, str],
                   budget: ReadBudget) -> bool:
    """Only fill a missing binding from a unique, compatible upstream. Never alter filters or IDs."""
    if name in repairs:
        return False
    names = [q.get("query_id") or f"query-{i}" for i, q in enumerate(queries, 1)]
    index = names.index(name)
    query = queries[index]
    if (query.get("tool_kind") not in {"product_trend", "product_creators"}
            or query.get("product_id") or query.get("product_id_from_query")):
        return False
    dependencies = query.get("depends_on", [])
    candidates = [key for key, parent in zip(names, queries)
                  if (not dependencies or key in dependencies) and parent.get("tool_kind") in {"product_search", "product_ranking"}
                  and (not query.get("region") or query["region"] == parent.get("region"))]
    if len(candidates) != 1:
        return False
    budget.check()
    if budget.reads >= budget.limit:
        raise ReadFailure("READ_CALLS_EXHAUSTED")
    fixed = ProductQuery.model_validate({**query, "depends_on": dependencies or candidates,
                                         "product_id_from_query": candidates[0]})
    rebuilt = list(queries)
    rebuilt[index] = fixed.model_dump()
    try:
        AgentPlan(summary="核对修复后的只读依赖", queries=rebuilt, create_content=False, content_type="", source="RULES")
    except ValueError as failure:
        raise ReadFailure("READ_REPAIR_INVALID") from failure
    budget.validate_graph(rebuilt)
    queries[index] = rebuilt[index]
    repairs[name] = candidates[0]
    return True


def failure_kind(code: str) -> str:
    if code.startswith("READ_"):
        return "LIMIT_REACHED" if code.endswith(("_EXHAUSTED", "_LIMIT")) else "INVALID_DECISION"
    if code == "DEPENDENCY_FAILED":
        return "DEPENDENCY_UNMET"
    if "_BINDING_" in code or code == "CANDIDATE_CHANGED":
        return "MISSING_BINDING"
    return "TOOL_FAILED"
