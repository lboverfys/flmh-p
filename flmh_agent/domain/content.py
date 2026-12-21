from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from flmh_agent.domain.models import ContentBrief


RULE_VERSION = "marketing-claims-v2"
EVIDENCE_FIELDS = ("id", "documentId", "version", "sourceRef", "text", "kind")


def approved_draft_digest(task: Mapping[str, Any]) -> str | None:
    report = task.get("claimReview") or {}
    text = task.get("generatedContent")
    if (task.get("status") != "SUCCEEDED" or task.get("submissionStatus") != "ACCEPTED"
            or not isinstance(text, str) or not text.strip() or not isinstance(report, Mapping)
            or report.get("status") != "PASSED" or report.get("ruleVersion") != RULE_VERSION
            or type(task.get("attempt")) is not int or report.get("attempt") != task["attempt"]
            or not report.get("evidenceVersion") or not isinstance(report.get("findings"), list)
            or any(not isinstance(item, Mapping) or item.get("verdict") != "SUPPORTED" for item in report["findings"])):
        return None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return digest if digest == report.get("draftDigest") else None


def _evidence_digest(values: list[str | None]) -> str:
    # Match Java String.length() and the length-prefixed quote digest, including supplementary characters.
    encoded = "".join("|-1:" if value is None else f"|{len(value.encode('utf-16-le')) // 2}:{value}" for value in values)
    return hashlib.sha256(("-" + encoded).encode()).hexdigest()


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
    source = knowledge.get("source") or "BUILTIN_ONLY"
    corpus = knowledge.get("corpusVersion") or None
    chunks = knowledge.get("chunks", [])
    evidence = []
    for chunk in chunks[:20]:
        if (not all(isinstance(chunk.get(field), str) and chunk[field].strip() for field in EVIDENCE_FIELDS)
                or len(chunk["text"].encode("utf-16-le")) > 32768):
            raise ValueError("rule evidence is incomplete or exceeds the parent limit")
        if source == "CONFIGURED_HYBRID_RETRIEVAL":
            if not corpus or chunk["kind"] != "PUBLISHED_PARENT":
                raise ValueError("published rule parent is missing a stable corpus version")
        elif source != "LOCAL_CORPUS_FALLBACK" or chunk["kind"] != "LOCAL_CONTEXT":
            raise ValueError("unknown rule publication source")
        evidence.append({field: chunk[field] for field in EVIDENCE_FIELDS})
    version = _evidence_digest([RULE_VERSION, source, corpus, *(item[key] for item in evidence for key in EVIDENCE_FIELDS)])
    return brief.model_copy(update={
        "facts": facts, "rule_version": RULE_VERSION, "evidence": evidence, "retrieval_source": source,
        "corpus_version": corpus, "evidence_version": version,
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
