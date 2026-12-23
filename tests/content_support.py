"""In-memory Java test double for scoped quotes, receipts and product facts."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json


def selected(text, product_id="p-1", region="US", **slots):
    return {"user_request": text, "slot_updates": {"product_id": product_id, "region": region, **slots}}


def product(product_id, title, region="US", **changes):
    return {"id": product_id, "title": title, "region": region, "currency": "USD", "price": 5,
            "source": "LOCAL_FIXTURE", "sourceRef": f"fixture:{product_id}:{region}", "offShelf": False,
            "category": "camping", "observedAt": "2026-11-10T00:00:00Z", "factVersion": 1,
            "snapshotCutoff": 1, "categoryVersion": 1, "scoreVersion": "fixture-v1", **changes}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def media_input(request):
    return {key: request[field] for key, field in (
        ("productId", "product_id"), ("imagePrompt", "image_prompt"), ("videoPrompt", "video_prompt"),
        ("aspectRatio", "aspect_ratio"), ("durationSeconds", "duration_seconds"),
        ("targetLanguage", "target_language"))}


def candidate_batch(groups, days):
    now = datetime.now(timezone.utc)
    end = now.date()
    metrics = {"startDate": (end - timedelta(days=days)).isoformat(), "endExclusive": end.isoformat(),
               "sales": {"window": {"validPoints": 0, "spanDays": 0}}, "coverage": {}}
    return {"asOf": now.isoformat(), "versions": {"catalog": 1, "ranking": 1},
            "groups": [{"filterIndex": index, "truncated": False,
                        "candidates": [{"product": copy.deepcopy(item), "metrics": copy.deepcopy(metrics)}
                                       for item in group]} for index, group in enumerate(groups)]}


class ContentTools:
    def __init__(self):
        self.calls = []
        self.catalog = {"p-1": product("p-1", "Fixture product")}
        self.offers = {}
        self.tasks = {}
        self.receipts = {}
        self.status = "SUCCEEDED"

    async def product_versions(self):
        return {"catalog": 1, "ranking": 1}

    async def get_product_detail(self, product_id):
        self.calls.append("detail")
        return {"product": copy.deepcopy(self.catalog.get(product_id))}

    def offer(self, request, quote_id, amount=5, currency="USD", **fields):
        scope = request["scope"]
        reference = request["reference"]
        assert reference["facts"]["id"] == request["product_id"]
        assert reference["targetLanguage"] == request["target_language"]
        assert self.catalog[request["product_id"]]["sourceRef"] == reference["facts"]["sourceRef"]
        snapshot = {"inputDigest": digest(request), "pricingVersion": "test-v1", "budgetCurrency": currency,
                    "product": reference["facts"], "reference": reference}
        result = {"quoteId": quote_id, "productId": request["product_id"], "scope": scope, "snapshot": snapshot,
                  "status": "PENDING_CONFIRMATION", "expiresAt": "2099-01-01T00:00:00Z",
                  "amount": amount, "currency": currency, **fields}
        self.offers[quote_id] = copy.deepcopy(result)
        self.receipts[quote_id] = {**scope, "quoteId": quote_id, "inputDigest": digest(request),
                                   "contentType": request.get("content_type", "product_media"),
                                   "status": "PENDING_CONFIRMATION"}
        return copy.deepcopy(result)

    async def create_quote(self, request):
        self.calls.append("quote")
        return self.offer(request, f"q-{len(self.offers) + 1}")

    async def invalidate_quote(self, scope, quote_id):
        for key, offer in self.offers.items():
            if offer["scope"] == scope and (quote_id is None or key == quote_id):
                assert offer["status"] == "PENDING_CONFIRMATION"
                offer["status"] = self.receipts[key]["status"] = "CANCELLED"
                return copy.deepcopy(offer)
        assert quote_id is None
        return {"status": "CANCELLED", "scope": scope}

    async def confirm_quote(self, quote_id, *, scope):
        self.calls.append("confirm")
        return self.confirmed(quote_id, scope)

    def confirmed(self, quote_id, scope):
        offer = self.offers[quote_id]
        assert offer["scope"] == scope and offer["status"] in {"PENDING_CONFIRMATION", "CONFIRMED", "CONSUMED"}
        if offer["status"] != "CONSUMED":
            offer["status"] = self.receipts[quote_id]["status"] = "CONFIRMED"
        return {**copy.deepcopy(offer), "confirmed": True}

    async def quote_receipt(self, quote_id, scope):
        assert self.offers[quote_id]["scope"] == scope
        return dict(self.receipts[quote_id])

    def consume(self, quote_id, key, **receipt):
        assert quote_id == key
        assert self.offers[quote_id]["status"] == "CONFIRMED"
        self.offers[quote_id]["status"] = "CONSUMED"
        self.receipts[quote_id].update(status="CONSUMED", **receipt)

    async def submit_task(self, request, idempotency_key):
        self.calls.append("submit")
        task_id = f"t-{len(self.tasks) + 1}"
        self.consume(request["quote_id"], idempotency_key, taskId=task_id)
        task = {"taskId": task_id, "quoteId": request["quote_id"], "status": "QUEUED", "attempt": 0,
                "productId": request["product_id"], "contentType": request["content_type"], "brief": request["brief"],
                "targetLanguage": request["target_language"], "requestFingerprint": digest(request)}
        self.tasks[task_id] = task
        return dict(task)

    async def get_task(self, task_id):
        self.calls.append("get")
        return {**self.tasks[task_id], "status": self.status}

    def media_result(self, quote_id, run_id, status, nodes):
        quote = self.offers[quote_id]
        return {"runId": run_id, "quoteId": quote_id, "status": status, "executionMode": quote["executionMode"],
                "inputFingerprint": quote["inputFingerprint"], "input": quote["input"], "artifacts": [],
                "nodes": [{"attempt": 0, "requestId": f"{run_id}-{node['nodeKey']}",
                           "inputFingerprint": digest([quote["input"], node["nodeKey"]]), **node} for node in nodes]}
