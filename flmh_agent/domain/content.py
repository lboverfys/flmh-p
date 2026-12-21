from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from flmh_agent.domain.models import ContentBrief


RULE_VERSION = "marketing-claims-v1"


def fact_reference(product: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("id", "source", "sourceRef", "region", "title", "price", "currency", "category", "offShelf",
              "factVersion", "observedAt", "snapshotCutoff", "categoryVersion", "scoreVersion", "buildId")
    return {key: product.get(key) for key in fields}


def traceable(facts: Mapping[str, Any]) -> bool:
    if any(not isinstance(facts.get(key), str) or not facts[key].strip()
           for key in ("id", "region", "title", "currency", "source", "sourceRef", "scoreVersion", "observedAt")):
        return False
    if any(type(facts.get(key)) is not int or facts[key] < minimum
           for key, minimum in (("factVersion", 1), ("snapshotCutoff", 1), ("categoryVersion", 0))):
        return False
    try:
        return datetime.fromisoformat(facts["observedAt"].replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def bind_brief(brief: ContentBrief, facts: dict[str, Any], knowledge: Mapping[str, Any],
               source_digest: str | None) -> ContentBrief:
    evidence = [
        {key: str(chunk[key]) for key in ("id", "documentId", "sourceRef", "version", "text")}
        for chunk in knowledge.get("chunks", [])[:20]
        if all(isinstance(chunk.get(key), str) and chunk[key].strip()
               for key in ("id", "documentId", "sourceRef", "version", "text"))
    ]
    evidence_input = {"corpus": knowledge.get("corpusVersion"), "references": evidence}
    encoded = json.dumps(evidence_input, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return brief.model_copy(update={
        "facts": facts, "rule_version": RULE_VERSION, "evidence": evidence,
        "evidence_version": hashlib.sha256(encoded).hexdigest(),
        "draft_digest": source_digest or hashlib.sha256(brief.body.strip().encode()).hexdigest(),
    })


class ContentBusinessError(RuntimeError):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(f"content service returned {status} ({code})")


def build_content_request(
    product: Mapping[str, Any],
    user_request: str,
    content_type: str,
    target_language: str | None = None,
) -> ContentBrief:
    title = str(product.get("title") or product["id"])
    body = f"商品：{title}\n用户需求：{user_request.strip()}"
    if target_language:
        body += f"\n目标语种：{target_language}"
    return ContentBrief(
        content_type=content_type,
        title=f"{title} 内容生产请求"[:200],
        body=body,
        target_language=target_language,
        source="INPUT_REQUEST",
        provider="NONE",
    )
