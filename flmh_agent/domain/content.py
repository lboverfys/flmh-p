from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from flmh_agent.domain.models import ContentBrief, RankingSelection


RULE_VERSION = "marketing-claims-v2"
EVIDENCE_LIMITS = {"id": 256, "documentId": 256, "version": 128, "sourceRef": 2048, "text": 16384, "kind": 32}


_TASK_STAGES = {"QUEUED": 0, "SUBMITTING": 1, "SUBMISSION_UNKNOWN": 2, "VERIFYING_CONTENT": 3,
                "SUCCEEDED": 4, "CONTENT_BLOCKED": 4, "FAILED": 4}


def matches_text_task(state: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    submitted = state.get("content_task") or {}
    confirmed = state.get("confirmed_quote") or {}
    brief = state.get("content_brief") or {}
    previous = state.get("task_status") or submitted
    attempt = current.get("attempt")
    status = current.get("status")
    if type(attempt) is not int or attempt < 0 or not isinstance(status, str) or status not in _TASK_STAGES:
        return False
    if "attempt" in previous:
        last = previous["attempt"]
        before = previous.get("status")
        if type(last) is not int or attempt < last or not isinstance(before, str) or before not in _TASK_STAGES:
            return False
        if last == attempt and before != status and _TASK_STAGES[before] >= _TASK_STAGES[status]:
            return False
    return bool(submitted.get("taskId") and current.get("taskId") == submitted["taskId"]
                and submitted.get("quoteId") and current.get("quoteId") == submitted["quoteId"] == confirmed.get("quoteId")
                and current.get("productId") and current["productId"] == (state.get("selected_product") or {}).get("id")
                and current.get("contentType") == brief.get("content_type") == "product_script"
                and brief.get("body") and current.get("brief") == brief["body"].strip()
                and brief.get("target_language") and current.get("targetLanguage") == brief["target_language"]
                and current.get("requestFingerprint")
                and (not submitted.get("requestFingerprint") or current["requestFingerprint"] == submitted["requestFingerprint"]))


def approved_draft_digest(task: Mapping[str, Any]) -> str | None:
    report = task.get("claimReview") or {}
    text = task.get("generatedContent")
    if (task.get("status") != "SUCCEEDED" or task.get("submissionStatus") != "ACCEPTED"
            or not isinstance(text, str) or not text.strip() or not isinstance(report, Mapping)
            or report.get("status") != "PASSED" or report.get("ruleVersion") != RULE_VERSION
            or type(task.get("attempt")) is not int or type(report.get("attempt")) is not int
            or task["attempt"] < 0 or report["attempt"] != task["attempt"]
            or not isinstance(report.get("evidenceVersion"), str) or not re.fullmatch("[0-9a-f]{64}", report["evidenceVersion"])
            or not isinstance(report.get("findings"), list)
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
               source_digest: str | None, ranking: Mapping[str, Any] | None = None) -> ContentBrief:
    source = knowledge.get("source") or "BUILTIN_ONLY"
    corpus = knowledge.get("corpusVersion") or None
    chunks = knowledge.get("chunks", [])
    kinds = {"CONFIGURED_HYBRID_RETRIEVAL": "PUBLISHED_PARENT", "LOCAL_CORPUS_FALLBACK": "LOCAL_CONTEXT",
             "BUILTIN_ONLY": None}
    if (not isinstance(source, str) or source not in kinds or not isinstance(chunks, list)
            or corpus is not None and (not isinstance(corpus, str) or not corpus.strip()
                                       or len(corpus.encode("utf-16-le")) > 512)):
        raise ValueError("invalid rule retrieval source or corpus version")
    evidence = []
    ids: set[str] = set()
    for chunk in chunks[:20]:
        if (not isinstance(chunk, Mapping) or not corpus or chunk.get("kind") != kinds[source]
                or not all(isinstance(chunk.get(key), str) and chunk[key].strip()
                           and len(chunk[key].encode("utf-16-le")) <= 2 * limit
                           for key, limit in EVIDENCE_LIMITS.items())
                or chunk["id"] in ids):
            raise ValueError("rule evidence is incomplete, duplicated or exceeds the parent limit")
        ids.add(chunk["id"])
        evidence.append({field: chunk[field] for field in EVIDENCE_LIMITS})
    version = _evidence_digest([RULE_VERSION, source, corpus, *(item[key] for item in evidence for key in EVIDENCE_LIMITS)])
    return brief.model_copy(update={
        "facts": facts, "rule_version": RULE_VERSION, "evidence": evidence, "retrieval_source": source,
        "ranking_selection": RankingSelection.model_validate(ranking) if ranking else None,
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
    body = (f"商品：{title}\n商品编号：{product['id']}\n目标市场：{product['region']}\n"
            f"用户需求：{user_request.strip()}")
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
