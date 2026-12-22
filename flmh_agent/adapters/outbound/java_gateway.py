from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from flmh_agent.config import Settings
from flmh_agent.domain.content import ContentBusinessError
from flmh_agent.domain.models import ProductDailyQuery, ProductHistoryQuery, ProductLookupQuery
from flmh_agent.domain.identity import current_identity


class JavaGatewayClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client

    async def product_versions(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/products/catalog/revisions")

    async def product_candidates(self, filters: list[dict[str, Any]], days: int) -> dict[str, Any]:
        return await self._request("POST", "/api/v1/products/candidates", json={
            "filters": [{("maxPrice" if key == "max_price" else key): value for key, value in item.items()
                         if value is not None} for item in filters], "days": days,
        })

    async def search_products(self, query: Mapping[str, Any]) -> dict[str, Any]:
        params = {"region": query["region"], "limit": query.get("limit", 20)}
        if query.get("keyword"):
            params["keyword"] = query["keyword"]
        if query.get("category"):
            params["category"] = query["category"]
        if query.get("currency"):
            params["currency"] = query["currency"]
        if query.get("max_price") is not None:
            params["maxPrice"] = query["max_price"]
        return await self._request("GET", "/api/v1/products", params=params)

    async def create_quote(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "productId": request["product_id"], "contentType": request["content_type"],
            "brief": request["brief"], "budgetMax": request.get("budget_max"),
        }
        if request.get("target_language"):
            payload["targetLanguage"] = request["target_language"]
        if request.get("scope") is not None:
            payload["scope"] = request["scope"]
        if request.get("reference") is not None:
            payload["reference"] = request["reference"]
        if request.get("budget_currency"):
            payload["budgetCurrency"] = request["budget_currency"]
        return await self._request("POST", "/api/v1/content/quotes", json=payload)

    async def product_ranking(self, region: str, limit: int) -> dict[str, Any]:
        data = await self._request("GET", "/api/v1/rankings", params={"region": region, "limit": limit})
        return {"adapter": data["adapter"], "products": [{**row, "id": row["productId"]} for row in data["products"]]}

    async def get_product_history(self, product_id: str, *, limit: int = 30, before_version: int | None = None) -> dict[str, Any]:
        query = ProductHistoryQuery(product_id=product_id, limit=limit, before_version=before_version)
        params = {"limit": query.limit}
        if query.before_version is not None:
            params["beforeVersion"] = query.before_version
        return await self._product_read(query.product_id, "history", params)

    async def get_product_detail(self, product_id: str) -> dict[str, Any]:
        query = ProductLookupQuery(product_id=product_id)
        return await self._product_read(query.product_id, "detail")

    async def _product_read(self, product_id: str, resource: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await self._request("GET", f"/api/v1/products/{quote(product_id, safe='')}/{resource}", params=params)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404 and "json" in exc.response.headers.get("content-type", ""):
                error = exc.response.json()
                if isinstance(error, dict) and error.get("code") == "PRODUCT_NOT_FOUND":
                    return {"product": None, "code": error["code"]}
            raise

    async def get_product_daily(self, product_id: str, source: str, *, limit: int = 30, before_date: str | None = None) -> dict[str, Any]:
        query = ProductDailyQuery(product_id=product_id, source=source, limit=limit, before_date=before_date)
        params = {"source": query.source, "limit": query.limit}
        if query.before_date is not None:
            params["beforeDate"] = query.before_date.isoformat()
        return await self._request("GET", f"/api/v1/products/{quote(query.product_id, safe='')}/daily-statistics", params=params)

    async def get_product_trend(self, product_id: str, *, days: int = 30) -> dict[str, Any]:
        query = ProductLookupQuery(product_id=product_id)
        bounded_days = max(1, min(int(days), 90))
        return await self._product_read(query.product_id, "trend", {"days": bounded_days})

    async def get_product_creators(self, product_id: str, *, limit: int = 20) -> dict[str, Any]:
        query = ProductLookupQuery(product_id=product_id)
        bounded_limit = max(1, min(int(limit), 50))
        return await self._product_read(query.product_id, "creators", {"limit": bounded_limit})

    async def search_creators(
        self,
        region: str = "US",
        *,
        keyword: str | None = None,
        category: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"region": region, "limit": max(1, min(int(limit), 50))}
        if keyword:
            params["keyword"] = keyword
        if category:
            params["category"] = category
        return await self._request("GET", "/api/v1/creators/search", params=params)

    async def invalidate_quote(self, scope: Mapping[str, Any], quote_id: str | None) -> dict[str, Any]:
        return await self._request("POST", "/api/v1/content/quotes/invalidate", json={"scope": scope, "quoteId": quote_id})

    async def confirm_quote(self, quote_id: str, *, scope: Mapping[str, Any]) -> dict[str, Any]:
        response = await self._request(
            "POST", f"/api/v1/content/quotes/{quote(quote_id, safe='')}/confirm", json={"confirmed": True, "scope": scope}
        )
        return {**response, "confirmed": response.get("status") in {"CONFIRMED", "CONSUMED"}}

    async def quote_receipt(self, quote_id: str, scope: Mapping[str, Any]) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/content/quotes/{quote(quote_id, safe='')}/receipt",
                                   params={"runId": scope["runId"], "revision": scope["revision"]})

    async def submit_task(self, request: Mapping[str, Any], idempotency_key: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "quoteId": request["quote_id"], "productId": request["product_id"],
            "contentType": request["content_type"], "brief": request["brief"],
            "idempotencyKey": idempotency_key,
        }
        if request.get("target_language"):
            payload["targetLanguage"] = request["target_language"]
        return await self._request(
            "POST", "/api/v1/content/tasks", json=payload,
            headers={"Idempotency-Key": idempotency_key},
        )

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/content/tasks/{quote(task_id, safe='')}")

    async def verify_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/content/tasks/{quote(task_id, safe='')}/verify")

    async def retry_task(self, task_id: str, fingerprint: str, attempt: int) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/content/tasks/{quote(task_id, safe='')}/retry",
                                   json={"requestFingerprint": fingerprint, "expectedAttempt": attempt})

    async def create_media_quote(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload = {"productId": request["product_id"], "imagePrompt": request["image_prompt"],
                   "videoPrompt": request["video_prompt"], "aspectRatio": request["aspect_ratio"],
                   "durationSeconds": request["duration_seconds"], "budgetMax": request["budget_max"]}
        if request.get("target_language"):
            payload["targetLanguage"] = request["target_language"]
        if request.get("scope") is not None:
            payload["scope"] = request["scope"]
        if request.get("reference") is not None:
            payload["reference"] = request["reference"]
        if request.get("budget_currency"):
            payload["budgetCurrency"] = request["budget_currency"]
        if request.get("origin_run_id"):
            payload["originRunId"] = request["origin_run_id"]
        return await self._request("POST", "/api/v1/content/media-productions/quotes", json=payload)

    async def submit_media_run(self, quote_id: str, idempotency_key: str) -> dict[str, Any]:
        return await self._request("POST", "/api/v1/content/media-productions/runs",
                                   json={"quoteId": quote_id}, headers={"Idempotency-Key": idempotency_key})

    async def get_media_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/content/media-productions/runs/{quote(run_id, safe='')}")

    async def advance_media_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/content/media-productions/runs/{quote(run_id, safe='')}/advance")

    async def verify_media_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/content/media-productions/runs/{quote(run_id, safe='')}/verify")

    async def revise_media_run(self, run_id: str, quote_id: str, idempotency_key: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/content/media-productions/runs/{quote(run_id, safe='')}/revisions",
                                   json={"quoteId": quote_id}, headers={"Idempotency-Key": idempotency_key})

    async def media_workflow_capabilities(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/content/media-workflows/meta/capabilities")

    async def start_media_workflow(self, request: Mapping[str, Any], idempotency_key: str) -> dict[str, Any]:
        return await self._request(
            "POST", "/api/v1/content/media-workflows/runs",
            json={"productId": request["product_id"], "prompt": request["prompt"],
                  "mockExecutionConfirmed": request["mock_execution_confirmed"]},
            headers={"Idempotency-Key": idempotency_key},
        )

    async def simulate_media_workflow(self, run_id: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/content/media-workflows/runs/{quote(run_id, safe='')}/simulate"
        )

    async def get_media_workflow(self, run_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/content/media-workflows/runs/{quote(run_id, safe='')}")

    async def cancel_media_workflow(self, run_id: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/content/media-workflows/runs/{quote(run_id, safe='')}/cancel"
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = current_identity().authorization
        headers["X-Client-Id"] = "flmh-agent"
        if self.settings.gateway_api_key:
            headers["X-Service-Key"] = self.settings.gateway_api_key
        kwargs["headers"] = headers
        if self._client is not None:
            response = await self._client.request(method, path, **kwargs)
        else:
            async with httpx.AsyncClient(
                base_url=self.settings.gateway_url,
                timeout=self.settings.request_timeout_seconds,
                trust_env=False,
            ) as client:
                response = await client.request(method, path, **kwargs)
        if path.startswith("/api/v1/content/") and response.status_code in (409, 422) and "json" in response.headers.get("content-type", ""):
            problem = response.json()
            code = problem.get("code") if isinstance(problem, dict) else None
            if isinstance(code, str) and code:
                raise ContentBusinessError(response.status_code, code)
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict):
            raise TypeError("Java Gateway returned a non-object response")
        return value
