from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Protocol

from .models import AgentPlan, ProductQuery, validated_amount
from .media_production import explicit_media_options, without_media_fields
from .slots import normalize_slots
from .regions import REGION_ALIASES, REGION_NAME as _REGION_NAME, canonical_region, request_regions


_REGION_GROUP = re.compile(_REGION_NAME + r"(?:\s*(?:和|与|及|以及|、)\s*" + _REGION_NAME + ")*")
CONTENT_TERMS = ("文案", "口播", "脚本", "内容", "视频", "图片")
BI_TERMS = ("销量", "销售额", "gmv", "增长", "排名", "top", "趋势", "机会分", "风险分", "排行榜", "类目统计", "数据分析")
_LABELED_ID = re.compile(r"(?:(?:商品|产品)\s*(?:ID|编号|标识)|product\s*ID(?![A-Za-z]))\s*[:：=]?\s*"
                         r"([A-Za-z0-9][A-Za-z0-9_.:-]{0,95})(?![A-Za-z0-9_.:-])", re.I)
CREATOR_COUNT_TERMS = ("关联达人数", "关联达人数量")
CREATOR_QUERY_TERMS = ("带货达人", "关联达人", "达人列表", "推荐达人", "达人")
TREND_QUERY_TERMS = ("走势", "趋势图")
_WINDOW = re.compile(r"(?<![\d年月/.-])(?:最近|过去|近|last|past)?\s*(\d+)\s*(?:天|日(?!期)|days?\b)"
                     r"(?=\s*(?:的)?(?:销售|销量|价格|单价|售价|商品|趋势|走势|增长|增速|涨幅|达人覆盖|trend|growth|coverage))"
                     r"|(?:最近|过去|近|last|past)\s*(\d+)\s*(?:天|日(?!期)|days?\b)", re.I)
RAG_INTENT_TERMS = (
    "知识库", "检索资料", "运营规范", "达人建联话术", "建联话术", "封号", "违禁词",
    "合规", "冷启动", "起号", "直播话术", "选品sop", "申诉", "佣金策略", "运营手册",
)
HISTORY_TERMS = ("历史", "趋势", "快照", "history", "trend", *CREATOR_COUNT_TERMS)
DETAIL_TERMS = ("详情", "detail")
DAILY_TERMS = ("日统计", "日报", "每日统计", "日评分", "daily")
_LANGUAGE_ALIASES = (
    ("美式英语", "en-US"), ("英文", "en-US"), ("英语", "en-US"),
    ("印尼语", "id-ID"), ("印度尼西亚语", "id-ID"), ("印尼文", "id-ID"),
    ("泰语", "th-TH"), ("泰文", "th-TH"),
    ("越南语", "vi-VN"), ("越语", "vi-VN"),
    ("马来语", "ms-MY"), ("马来西亚语", "ms-MY"),
    ("日语", "ja-JP"), ("日文", "ja-JP"),
    ("中文", "zh-CN"), ("汉语", "zh-CN"), ("普通话", "zh-CN"),
)
_BCP47_TAG = re.compile(r"(?<![A-Za-z])(en-US|en-GB|id-ID|th-TH|vi-VN|ms-MY|ja-JP|zh-CN|en|id|th|vi|ms|ja|zh)(?![A-Za-z])")

_AMOUNT = r"\s*(人民币|美元|美金|[A-Z]{3}|¥|￥)?\s*(\d+(?:\.\d+)?)\s*(人民币|美元|美金|[A-Z]{3}(?![A-Z])|元)?"
_CHANGE = r"\s*(?:改为|改成|修改为|修改成|调整为|调整成|[:：=]|为)?\s*"
_LIMIT = r"(?:不超过|不高于|最多)"
_BUDGET = re.compile(r"(?:创作|内容(?:生产)?|制作|生产)?预算(?:上限)?" + _CHANGE + _LIMIT + "?" + _AMOUNT, re.I)
_PRICE = re.compile(r"(?:(?:商品|产品)?(?:价格|单价|售价|限价)|(?:商品|产品|选品|采购|购买)预算)(?:上限)?"
                    + _CHANGE + _LIMIT + "?" + _AMOUNT, re.I)
_BARE_LIMIT = re.compile(_LIMIT + _AMOUNT, re.I)


def requested_window(text: str) -> int | None:
    request = without_media_fields(text)
    if not any(term in request.casefold() for term in ("走势", "趋势", "增长", "涨幅", "增速", "覆盖", "trend", "growth", "coverage")):
        return None
    windows = {int(match[1] or match[2]) for match in _WINDOW.finditer(request)}
    if not windows:
        return None
    if len(windows) != 1 or not 1 <= next(iter(windows)) <= 90:
        raise ValueError("请指定一个 1 至 90 天的可比观测窗口")
    return windows.pop()


def wants_trend(text: str) -> bool:
    return (any(term in text for term in TREND_QUERY_TERMS)
            or ("趋势" in text or "trend" in text.casefold()) and requested_window(text) is not None)


class Planner(Protocol):
    async def plan(self, user_request: str, slots: Mapping[str, object]) -> AgentPlan: ...


class RuleBasedPlanner:
    """Deterministic local fallback. It never labels rules output as model output."""

    def __init__(self, *, default_region: str = "ID", max_queries: int = 6) -> None:
        self.default_region = canonical_region(default_region or "ID")
        self.max_queries = max(1, min(int(max_queries), 6))

    async def plan(self, user_request: str, slots: Mapping[str, object]) -> AgentPlan:
        text = user_request.strip()
        if not text:
            raise ValueError("user_request is required")
        normalized = normalize_slots(dict(slots))
        ranking = re.fullmatch(r"(?:请|请帮我)?(?:查询|查看|查|看)?\s*(" + "|".join(REGION_ALIASES) + r"|[A-Z]{2})\s*(?:地区)?商品榜单(?:前\s*(\d{1,3})\s*(?:名|个|件)?)?[。？?]?", text, re.I)
        if ranking:
            region = normalized["region"] if slots.get("region") else canonical_region(ranking[1])
            return AgentPlan(summary="按地区读取已发布榜单索引。", queries=[ProductQuery(region=region, ranking_limit=int(ranking[2] or 20))],
                             create_content=False, content_type="", source="RULES")
        folded = text.casefold()
        has_rag_intent = any(term in folded for term in RAG_INTENT_TERMS)
        knowledge_query = text if has_rag_intent else None
        filters = without_media_fields(text)
        intent = _BUDGET.sub("", filters)
        wants_content = any(term in intent for term in CONTENT_TERMS)
        wants_media = "视频" in filters and not any(term in filters for term in ("脚本", "文案", "口播"))
        target_language = normalized["target_language"] if "target_language" in slots else find_target_language(text)
        daily_id = find_daily_product_id(text, slots)
        if daily_id is not None and not wants_content:
            return AgentPlan(summary="本地规则规划；读取指定商品的来源日统计与评分，不临时编造或写入统计。",
                             queries=[], create_content=False, content_type="", product_daily_id=daily_id, source="RULES")
        markets = request_regions(filters)
        explicit_kb = "知识库" in text or "检索资料" in text
        wants_trend_dag = wants_trend(filters)
        wants_creators_dag = (any(term in text for term in CREATOR_QUERY_TERMS)
                              and not any(term in text for term in (*CREATOR_COUNT_TERMS, "达人覆盖")))
        compound_rag_and_search = has_rag_intent and not explicit_kb and (wants_trend_dag or wants_creators_dag or (bool(markets) and any(k in text for k in ("查", "找", "选品"))))
        if knowledge_query and not wants_content and not compound_rag_and_search:
            return AgentPlan(summary="本地规则规划；检索已配置知识库并保留来源。", queries=[], create_content=False,
                             content_type="", knowledge_query=knowledge_query, source="RULES")
        history_id = find_history_product_id(text, slots)
        if history_id is not None and not (wants_content or wants_trend_dag or wants_creators_dag):
            return AgentPlan(summary="本地规则规划；查询指定商品的指标快照，保留采集时间与来源。",
                             queries=[], create_content=False, content_type="", product_history_id=history_id, source="RULES")
        detail_id = find_detail_product_id(text, slots)
        if detail_id is not None and not (wants_content or wants_trend_dag or wants_creators_dag):
            return AgentPlan(summary="本地规则规划；查询指定商品详情，保留来源与未知字段。",
                             queries=[], create_content=False, content_type="", product_detail_id=detail_id, source="RULES")
        pure_bi_agg_terms = ("统计", "gmv", "排行", "排行榜", "类目统计", "数据分析", "机会分", "风险分", "top", "销售额")
        is_bi_intent = any(term in folded for term in BI_TERMS) and (
            any(term in folded for term in pure_bi_agg_terms)
            or not (wants_content or wants_trend_dag or wants_creators_dag)
        )
        if (is_bi_intent and not normalized["product_id"] and len(markets) < 2
                and not any(term in text for term in ("选品", "推荐", "对比", "比较"))):
            return AgentPlan(
                summary="本地规则规划；将问题交给受控 BI SQL 服务。",
                queries=[],
                create_content=False,
                content_type="",
                budget_max=normalized["budget_max"],
                analysis_question=text,
                source="RULES",
            )
        fallback_region = normalized["region"] if slots.get("region") else self.default_region
        regions = markets if len(markets) > 1 else [fallback_region] if "region" in slots else markets or [fallback_region]
        if len(regions) > self.max_queries:
            raise ValueError(f"at most {self.max_queries} independent region queries are allowed")
        amounts = request_amounts(filters, wants_content)
        budget = slots.get("budget_max", amounts.get("budget_max"))
        price = amounts.get("product_max_price")
        keyword = normalized["product"] if "product" in slots or normalized["product_id"] else _find_keyword(filters)
        regional = _regional_filters(filters, markets, wants_content)
        regional_keywords = "product" not in slots and any(word is not None for word, _ in regional.values())
        regional_limits = any(limit is not None for _, limit in regional.values())
        attach_dag_children = bool((wants_trend_dag or wants_creators_dag) and len(regions) == 1)
        if attach_dag_children and 1 + int(wants_trend_dag) + int(wants_creators_dag) > self.max_queries:
            raise ValueError("the requested dependencies exceed the configured query limit")
        queries = []
        for idx, region in enumerate(regions):
            local_keyword, local_price = regional.get(region, (None, None))
            query_keyword = local_keyword if regional_keywords else keyword
            query_price = local_price if regional_limits else price
            q_kwargs: dict[str, object] = {
                "region": region,
                "keyword": query_keyword,
                "max_price": slots.get("product_max_price", query_price),
            }
            if attach_dag_children and idx == 0:
                q_kwargs["query_id"] = "q_catalog"
            queries.append(ProductQuery(**q_kwargs))
        if attach_dag_children:
            if wants_trend_dag and len(queries) < self.max_queries:
                queries.append(ProductQuery(
                    region=regions[0],
                    tool_kind="product_trend",
                    query_id="q_trend",
                    depends_on=["q_catalog"],
                    product_id_from_query="q_catalog",
                    trend_days=requested_window(filters) or 30,
                ))
            if wants_creators_dag and len(queries) < self.max_queries:
                queries.append(ProductQuery(
                    region=regions[0],
                    tool_kind="product_creators",
                    query_id="q_creators",
                    depends_on=["q_catalog"],
                    product_id_from_query="q_catalog",
                    creator_limit=20,
                ))
        return AgentPlan(
            summary="本地规则规划；未调用模型。",
            queries=queries,
            create_content=wants_content,
            content_type="product_media" if wants_media else "product_script" if wants_content else "",
            target_language=target_language if wants_content else normalized.get("target_language"),
            budget_max=budget,
            budget_currency=find_budget_currency(text, create_content=wants_content) if "budget_max" in amounts else None,
            media_options=explicit_media_options(text) if wants_media else {},
            analysis_question=None,
            knowledge_query=knowledge_query,
            source="RULES",
        )


def find_history_product_id(text: str, slots: Mapping[str, object]) -> str | None:
    return _find_product_id(text, slots, HISTORY_TERMS)


def find_detail_product_id(text: str, slots: Mapping[str, object]) -> str | None:
    return _find_product_id(text, slots, DETAIL_TERMS)


def find_daily_product_id(text: str, slots: Mapping[str, object]) -> str | None:
    return _find_product_id(text, slots, DAILY_TERMS)


def _find_product_id(text: str, slots: Mapping[str, object], intent_terms: tuple[str, ...]) -> str | None:
    if not any(term in text.casefold() for term in intent_terms):
        return None
    return explicit_product_id(text, slots)


def explicit_product_id(text: str, slots: Mapping[str, object]) -> str | None:
    if "product_id" in slots:
        return normalize_slots(dict(slots))["product_id"]
    if "product" in slots:
        return None
    labeled = _LABELED_ID.findall(text)
    if labeled:
        unique = list(dict.fromkeys(labeled))
        return unique[0] if len(unique) == 1 else None
    return None


def _money_matches(text: str, create_content: bool) -> tuple[re.Match | None, re.Match | None]:
    text = without_media_fields(text)
    label = r"(?:预算|价格|单价|售价|限价)(?:上限)?" + _CHANGE + _LIMIT + "?"
    if not create_content:
        label = "(?:" + label + "|" + _LIMIT + ")"
    if re.search(label + r"\s*(?:人民币|美元|美金|[A-Z]{3}|¥|￥)?\s*"
                 r"(?:[−－-]\s*\d|NaN|Infinity|\d+(?:\.\d+)?[eE][+-]?\d|\d+\.\d+[.,]\d|\d+,\d)", text, re.I):
        raise ValueError("金额必须是无分组符的非负十进制数")
    price = _PRICE.search(text)
    remaining = _PRICE.sub(" ", text)
    budget = None
    for match in _BUDGET.finditer(remaining):
        if not create_content and match[0].startswith("预算"):
            price = price or match
        elif budget is None:
            budget = match
    if price is None and not create_content:
        price = _BARE_LIMIT.search(_BUDGET.sub(" ", remaining))
    return price, budget


def _amount(match: re.Match) -> float:
    exact = Decimal(match[2])
    number = float(exact)
    if exact.as_tuple().exponent < -4 or Decimal(str(number)) != exact:
        raise ValueError("金额超出可表示精度，最多保留四位小数")
    _currency(match)
    return validated_amount(number)


def request_amounts(text: str, create_content: bool) -> dict[str, float]:
    price, budget = _money_matches(text, create_content)
    amounts = {"product_max_price": _amount(price)} if price else {}
    if budget:
        amounts["budget_max"] = _amount(budget)
    return amounts


def regional_currencies(text: str, create_content: bool) -> dict[str, str | None]:
    currencies: dict[str, str | None] = {}
    _regional_filters(text, request_regions(text), create_content, currencies)
    return currencies


def _regional_filters(text: str, regions: list[str], create_content: bool,
                      currencies: dict[str, str | None] | None = None) -> dict[str, tuple[str | None, float | None]]:
    if len(regions) < 2:
        return {}
    scoped = {}
    active = []
    # Enumeration commas inside a region list join its members; elsewhere they separate filters.
    text = _REGION_GROUP.sub(lambda m: m[0].replace("、", "和"), text)
    for clause in re.split(r"[，,；;。、\n]", text):
        boundaries = [match.start() for match in _REGION_GROUP.finditer(clause)][1:]
        for start, end in zip([0, *boundaries], [*boundaries, len(clause)]):
            part = clause[start:end]
            local = request_regions(part)
            if local:
                active = local
            keyword = _find_keyword(part) if local else None
            price = request_amounts(part, create_content).get("product_max_price")
            for region in active:
                if currencies is not None and price is not None:
                    currencies[region] = find_product_currency(part, create_content=create_content)
                previous_keyword, previous_price = scoped.get(region, (None, None))
                scoped[region] = (keyword or previous_keyword, price if price is not None else previous_price)
    return scoped


def money_revision_slots(text: str, create_content: bool) -> dict[str, float]:
    remaining = _BUDGET.sub("", _PRICE.sub("", text))
    if not create_content:
        remaining = _BARE_LIMIT.sub("", remaining)
    if re.fullmatch(r"(?:[\s，,；;。！!、]|请|把|将|并且|并|和|以及)*", remaining):
        return request_amounts(text, create_content)
    return {}


def find_target_language(text: str) -> str | None:
    if not text:
        return None
    text = _LABELED_ID.sub(" ", text)
    for phrase, code in _LANGUAGE_ALIASES:
        if phrase in text:
            return code
    match = _BCP47_TAG.search(text)
    if match:
        return normalize_slots({"target_language": match.group(1)})["target_language"]
    return None


def language_revision_slots(text: str) -> dict[str, str]:
    stripped = (text or "").strip()
    if not stripped:
        return {}
    lang = find_target_language(stripped)
    if not lang:
        return {}
    cleaned = stripped
    for phrase, _ in _LANGUAGE_ALIASES:
        cleaned = cleaned.replace(phrase, "")
    cleaned = _BCP47_TAG.sub("", cleaned)
    for filler in ("目标语种", "目标语言", "语种", "语言", "换成", "改为", "改成", "修改为", "修改成", "调整为", "调整成", "脚本", "口播", "文案", "请", "把", "将", "为"):
        cleaned = cleaned.replace(filler, "")
    if re.fullmatch(r"[\s，,；;。！!：:=]*", cleaned):
        return {"target_language": lang}
    return {}


def cost_language_revision(text: str, create_content: bool) -> dict[str, object]:
    """Treat a request as a patch only when no new creative instruction remains."""
    remaining = _BUDGET.sub("", _PRICE.sub("", text))
    if not create_content:
        remaining = _BARE_LIMIT.sub("", remaining)
    language = language_revision_slots(re.sub(r"并且|以及|并|和", "", remaining))
    updates = (request_amounts(text, create_content) if language else money_revision_slots(text, create_content))
    result: dict[str, object] = {**updates, **language}
    if "budget_max" in updates and (unit := find_budget_currency(text, create_content=create_content)):
        result["budget_currency"] = unit
    if "product_max_price" in updates and (unit := find_product_currency(text, create_content=create_content)):
        result["product_currency"] = unit
    return result


def revision_fields(text: str, create_content: bool) -> dict[str, object]:
    """Accept field-only clauses; leave new free-form requests to the planner."""
    fields = cost_language_revision(text, create_content)
    if fields:
        return fields
    for part in re.split(r"[，,；;。\n]", without_media_fields(text)):
        if not part.strip():
            continue
        clause = cost_language_revision(part, create_content)
        if not clause:
            clause = explicit_revision_slots(part)
            if not {"product_id", "region", "target_language"}.intersection(clause):
                return {}
        fields.update(clause)
    return fields


def creative_requirements(text: str, language: str, binding: Mapping[str, object]) -> str:
    # The verified brief carries the current identity. Old search instructions must not rebind it.
    text = _BUDGET.sub("", _PRICE.sub("", text))
    if binding.get("product_id"):
        text = _LABELED_ID.sub("已选商品", text)
        markets = request_regions(text)
        if binding.get("region") and len(markets) == 1 and markets[0] != binding["region"]:
            field = r"((?:目标)?(?:地区|市场|国家)" + _CHANGE + ")" + _REGION_NAME
            text = re.sub(field, lambda m: m[1] + str(binding["region"]), text)
            text = re.sub(_REGION_NAME + r"(?=市场|地区)", lambda _: str(binding["region"]), text)
    return language_directives(text, language).strip(" ，,；;。")


def language_directives(text: str, language: str) -> str:
    aliases = "|".join(re.escape(term) for term, _ in _LANGUAGE_ALIASES)
    tag = r"[A-Za-z]{2}(?:-[A-Za-z]{2})?"
    language_field = r"(?:目标)?(?:语种|语言)" + _CHANGE + f"(?:{aliases}|{tag})(?![A-Za-z])"
    text = re.sub(language_field, lambda _: f"目标语种 {language}", text)
    target = f"(?:{aliases}|{_BCP47_TAG.pattern})"
    text = re.sub(rf"((?:使用|采用|改用|用|以)\s*){target}(?![A-Za-z])", lambda m: m[1] + language, text)
    return re.sub(rf"{target}(?=\s*(?:的)?(?:版|口播|脚本|文案|视频|内容|字幕|配音|旁白|解说))",
                  lambda _: language, text)


def explicit_revision_slots(text: str) -> dict[str, object]:
    updates: dict[str, object] = {}
    text = without_media_fields(text)
    start = r"(?:^|[，,；;。\n])\s*(?:请)?(?:把)?\s*"
    product = re.search(start + r"(?:商品|产品)\s*(?:改为|改成|修改为|修改成|换成|调整为|调整成|[:：=])\s*([^，,；;。\n]+)", text)
    identifier = re.search(start + r"(?:商品|产品)\s*(?:ID|编号)\s*(?:改为|改成|换成|[:：=])\s*([^，,；;。\n]+)", text, re.I)
    if identifier:
        updates["product_id"] = identifier.group(1).strip()
    elif product:
        updates.update(product=product.group(1).strip(), product_id=None)
    region = re.search(start + r"(?:地区|市场|国家)\s*(?:改为|改成|修改为|修改成|换成|调整为|调整成|[:：=])\s*([^，,；;。\n]+)", text)
    if region:
        raw = region.group(1).strip()
        updates["region"] = canonical_region(raw)
    lang_match = re.search(start + r"(?:目标)?(?:语种|语言)\s*(?:改为|改成|修改为|修改成|换成|调整为|调整成|[:：=])\s*([^，,；;。\n]+)", text)
    if lang_match:
        lang = find_target_language(lang_match.group(1).strip())
        if lang:
            updates["target_language"] = lang
    updates.update(request_amounts(text, create_content=True))
    normalized = normalize_slots(updates)
    return {key: normalized[key] for key in updates}


def find_budget_currency(text: str, *, create_content: bool = True) -> str | None:
    _, match = _money_matches(text, create_content)
    return _currency(match)


def find_product_currency(text: str, *, create_content: bool) -> str | None:
    price, _ = _money_matches(text, create_content)
    return _currency(price)


def _currency(match: re.Match | None) -> str | None:
    if not match:
        return None
    aliases = {"人民币": "CNY", "RMB": "CNY", "¥": "CNY", "￥": "CNY", "元": "CNY", "美元": "USD", "美金": "USD"}
    units = {aliases.get(token.upper(), token.upper()) for token in (match[1], match[3]) if token}
    if len(units) > 1:
        raise ValueError("同一金额的前后币种不一致")
    return next(iter(units), None)


def original_query_terms(text: str, slots: Mapping[str, object], queries: list[ProductQuery],
                         create_content: bool) -> list[ProductQuery]:
    """Keep user spellings. Only the catalog may broaden retrieval with reviewed aliases."""
    request = without_media_fields(text)
    regions = request_regions(request)
    regional = _regional_filters(request, regions, create_content)
    explicit = normalize_slots(dict(slots))
    price = request_amounts(request, create_content).get("product_max_price")
    local_prices = any(limit is not None for _, limit in regional.values())
    quoted = re.findall(r'[“「"‘]([^”」"’]{1,80})[”」"’]', request)
    window = requested_window(request) if any(q.tool_kind == "product_trend" for q in queries) else None
    result = []
    for query in queries:
        if query.tool_kind == "product_trend" and window is not None:
            result.append(query.model_copy(update={"trend_days": window}))
            continue
        if query.tool_kind != "product_search":
            result.append(query)
            continue
        term = query.keyword
        if "product" in slots:
            term = explicit["product"]
        elif len(quoted) == 1 and not query.category_from_query and not query.category:
            term = quoted[0].strip()
        elif not query.category_from_query and not query.category and regional.get(query.region, (None, None))[0]:
            term = regional[query.region][0]
        elif term:
            original = re.search(re.escape(term.strip()), request, re.IGNORECASE)
            if original:
                term = original[0]
            else:
                term = regional.get(query.region, (None, None))[0] or _find_keyword(request)
                if not term or term not in request:
                    raise ValueError("catalog keyword must be grounded in the original request")
        elif not query.category_from_query and not query.category and not explicit_product_id(request, slots):
            term = _find_keyword(request)
        limit = regional.get(query.region, (None, None))[1] if local_prices else price
        if "product_max_price" in slots:
            limit = explicit["product_max_price"]
        elif limit is None and query.max_price is not None:
            raise ValueError("catalog price limit must match an explicit amount for the requested market")
        result.append(ProductQuery.model_validate({**query.model_dump(), "keyword": term, "max_price": limit}))
    return result


def _find_keyword(text: str) -> str | None:
    quoted = re.findall(r'[“「"‘]([^”」"’]{1,80})[”」"’]', text)
    if len(quoted) == 1 and quoted[0].strip():
        return quoted[0].strip()
    cleaned = _BARE_LIMIT.sub(" ", _BUDGET.sub(" ", _PRICE.sub(" ", text)))
    cleaned = re.sub(_REGION_NAME, " ", _BCP47_TAG.sub(" ", _WINDOW.sub(" ", cleaned)))
    for phrase in (
        "请帮我", "请给我", "分析", "挑选", "市场", "地区", "先查", "先搜", "帮我", "给我", "帮忙", "请问", "请", "在", "查找", "查询", "搜索", "查", "找",
        "生成", "制作", "写一段", "写一份", "写个", "写", "比较", "对比", "选品并", "选品", "商品", "产品",
        "文案", "口播", "脚本", "内容", "视频", "图片", "一份", "一款", "带货达人", "关联达人", "带货", "看看", "最近", "新品", "爆品", "热门", "推荐", "预算", "最多", "不超过", "不高于", "并且", "以及", "并",
        "销量趋势", "趋势图", "销售趋势", "销售走势", "销量走势", "价格走势", "价格趋势", "走势", "趋势", "达人覆盖率", "达人覆盖", "增长率", "增速", "涨幅",
        *(item[0] for item in _LANGUAGE_ALIASES),
    ):
        cleaned = cleaned.replace(phrase, " ")
    cleaned = re.sub(r"[，,。；;、?？]", " ", cleaned)
    keyword = " ".join(cleaned.split()).strip(" ，,。；;的和并为给看")
    if len(keyword) > 80:
        raise ValueError("请用引号标明不超过 80 个字符的检索词")
    return keyword or None
