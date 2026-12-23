from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Protocol

from .models import AgentPlan, ProductQuery, validated_amount
from .media_production import explicit_media_options, without_media_fields
from .slots import normalize_slots
from .regions import (
    LABELED_ID as _LABELED_ID, QUOTED, REGION_ALIASES,
    canonical_region, region_matches, request_regions, unquoted,
)


_CONTENT = r"(?:文案|口播|脚本|内容|视频|图片)"
_CREATION = re.compile(
    r"(?:写|创作|撰写|生成|制作|生产|拍摄|做|输出|转成)[^，,。；;\n]{0,80}" + _CONTENT
    + "|" + _CONTENT + r"(?=$|[\s，,。；;！？!?、]|介绍|要求|时长|提示词|配音|字幕|带货|推广|创作|制作|生成|生产|用|为|版)"
)
BI_TERMS = ("销量", "销售额", "gmv", "增长", "排名", "top", "趋势", "机会分", "风险分", "排行榜", "类目统计", "数据分析")
CREATOR_QUERY_TERMS = ("带货达人", "关联达人", "达人列表", "推荐达人", "达人")
TREND_QUERY_TERMS = ("走势", "趋势图")
_WINDOW = re.compile(r"(?<![\d年月/.-])(?:最近|过去|近|last|past)?\s*(\d+)\s*(?:天|日(?!期)|days?\b)"
                     r"(?=\s*(?:的)?(?:销售|销量|价格|单价|售价|商品|趋势|走势|增长|增速|涨幅|达人覆盖|trend|growth|coverage))"
                     r"|(?:最近|过去|近|last|past)\s*(\d+)\s*(?:天|日(?!期)|days?\b)", re.I)
RAG_INTENT_TERMS = (
    "知识库", "检索资料", "运营规范", "达人建联话术", "建联话术", "封号", "违禁词",
    "合规", "冷启动", "起号", "直播话术", "选品sop", "申诉", "佣金策略", "运营手册",
)
HISTORY_TERMS = ("历史", "趋势", "快照", "history", "trend")
DETAIL_TERMS = ("详情", "detail")
DAILY_TERMS = ("日统计", "日报", "每日统计", "日评分", "daily")
_LANGUAGE_ALIASES = (
    ("英式英语", "en-GB"), ("美式英语", "en-US"), ("英文", "en-US"), ("英语", "en-US"),
    ("印尼语", "id-ID"), ("印度尼西亚语", "id-ID"), ("印尼文", "id-ID"),
    ("泰语", "th-TH"), ("泰文", "th-TH"),
    ("越南语", "vi-VN"), ("越语", "vi-VN"),
    ("马来语", "ms-MY"), ("马来西亚语", "ms-MY"),
    ("日语", "ja-JP"), ("日文", "ja-JP"),
    ("中文", "zh-CN"), ("汉语", "zh-CN"), ("普通话", "zh-CN"),
    ("西班牙语", "es-ES"), ("西语", "es-ES"), ("法语", "fr-FR"), ("韩语", "ko-KR"),
    ("德语", "de-DE"), ("葡萄牙语", "pt-PT"), ("意大利语", "it-IT"), ("俄语", "ru-RU"),
    ("菲律宾语", "tl-PH"), ("阿拉伯语", "ar-SA"), ("韩文", "ko-KR"), ("法文", "fr-FR"),
    ("English", "en-US"), ("Chinese", "zh-CN"), ("Thai", "th-TH"), ("Indonesian", "id-ID"),
    ("Japanese", "ja-JP"), ("Vietnamese", "vi-VN"), ("Spanish", "es-ES"),
    ("Malay", "ms-MY"), ("German", "de-DE"), ("French", "fr-FR"), ("Korean", "ko-KR"),
)
_LANGUAGE_CODES = {name.casefold(): code for name, code in _LANGUAGE_ALIASES}
_KNOWN_TAGS = {tag.lower() for tag in _LANGUAGE_CODES.values()}
_LANGUAGE_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:" + "|".join(name for name, _ in _LANGUAGE_ALIASES if name.isascii())
    + r"|[a-z]{2}-[a-z]{2}|(?-i:en|id|th|vi|ms|ja|zh|es|fr|ko|de|pt|it|ru|tl|ar))(?![A-Za-z0-9_-])|"
    + "|".join(name for name, _ in _LANGUAGE_ALIASES if not name.isascii()), re.I,
)
_LANGUAGE_PREFIX = re.compile(
    r"(?:目标语种|语种|语言|要求|全程|全篇|全文|全片|通篇|全部|统一|只用|仅用|使用|采用|改用|用|以|翻译|"
    r"口播|字幕|配音|旁白|输出|写成|换成|改为|改成|撰写|只说|仅限|纯|language|\bin)\s*(?:改为|改成|换成|为|是|用|成|[:：=])?\s*$", re.I)
_LANGUAGE_SUFFIX = re.compile(r"\s*(?:的)?(?:版|口播|脚本|文案|视频|内容|输出|字幕|配音|旁白|解说|撰写|创作|only\b)", re.I)
_KEEP_LANGUAGE = re.compile(r"(?:保留|沿用|维持|引用|照录|原样|不要翻译|无需翻译|不翻译|keep|retain|quote)[^，,。；;\n并但]{0,16}$", re.I)

_CURRENCY = r"(?:人民币|美元|美金|泰铢|英镑|欧元|日元|印尼盾|越南盾|[A-Z]{3}(?![A-Z])|¥|￥|元)"
_AMOUNT = rf"\s*({_CURRENCY})?\s*(\d+(?:\.\d+)?)\s*({_CURRENCY})?"
_CHANGE = r"\s*(?:改为|改成|修改为|修改成|调整为|调整成|[:：=]|为)?\s*"
_LIMIT = r"(?:不超过|不高于|最多)"
_BUDGET = re.compile(r"(?:创作|内容(?:生产)?|制作|生产)?预算(?:上限)?" + _CHANGE + _LIMIT + "?" + _AMOUNT, re.I)
_PRICE = re.compile(r"(?:(?:商品|产品)?(?:价格|单价|售价|限价)|(?:商品|产品|选品|采购|购买)预算)(?:上限)?"
                    + _CHANGE + _LIMIT + "?" + _AMOUNT, re.I)
_BARE_LIMIT = re.compile(_LIMIT + _AMOUNT, re.I)
_CATEGORY = re.compile(r"(?:类目|品类|分类)(?:\s*[:：=为是]\s*|\s+)")


class PlanningClarification(ValueError):
    def __init__(self, message: str, *fields: str):
        super().__init__(message)
        self.fields = list(fields or ("user_request",))


def content_requested(text: str) -> bool:
    return bool(_CREATION.search(_BUDGET.sub(" ", unquoted(without_media_fields(text)))))


def requested_window(text: str) -> int | None:
    request = unquoted(without_media_fields(text))
    if not any(term in request.casefold() for term in ("走势", "趋势", "增长", "涨幅", "增速", "覆盖", "trend", "growth", "coverage")):
        return None
    windows = {int(match[1] or match[2]) for match in _WINDOW.finditer(request)}
    if not windows:
        return None
    if len(windows) != 1 or not 1 <= next(iter(windows)) <= 90:
        raise PlanningClarification("请指定一个 1 至 90 天的可比观测窗口。")
    return windows.pop()


def creator_count_requested(text: str) -> bool:
    # “关联达人数据”请求达人资料，“关联达人数”和“关联达人数量”才是计数。
    return re.search(r"关联达人数(?!据)", text) is not None


def wants_trend(text: str) -> bool:
    text = unquoted(text)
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
        folded = unquoted(text).casefold()
        has_rag_intent = any(term in folded for term in RAG_INTENT_TERMS)
        knowledge_query = text if has_rag_intent else None
        filters = without_media_fields(text)
        intent = _BUDGET.sub("", unquoted(filters))
        wants_content = content_requested(text)
        wants_media = wants_content and "视频" in intent and not any(term in intent for term in ("脚本", "文案", "口播"))
        target_language = normalized["target_language"] if "target_language" in slots else find_target_language(text)
        daily_id = find_daily_product_id(text, slots)
        if daily_id is not None and not wants_content:
            return AgentPlan(summary="本地规则规划；读取指定商品的来源日统计与评分，不临时编造或写入统计。",
                             queries=[], create_content=False, content_type="", product_daily_id=daily_id, source="RULES")
        markets = request_regions(filters)
        explicit_kb = "知识库" in text or "检索资料" in text
        wants_trend_dag = wants_trend(filters)
        wants_creators_dag = (any(term in intent for term in CREATOR_QUERY_TERMS)
                              and not creator_count_requested(intent) and "达人覆盖" not in intent)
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
        if len(regions) * (1 + int(wants_trend_dag) + int(wants_creators_dag)) > self.max_queries:
            raise PlanningClarification(f"所需市场及关联查询超过 {self.max_queries} 个节点，请缩小范围。")
        amounts = request_amounts(filters, wants_content)
        budget = slots.get("budget_max", amounts.get("budget_max"))
        price = amounts.get("product_max_price")
        regional = _regional_filters(filters, markets, wants_content)
        category, search = _category_filter(filters) if not regional else (None, "")
        keyword = normalized["product"] if "product" in slots or explicit_product_id(text, slots) else (
            None if regional else _find_keyword(search))
        currency = find_product_currency(filters, create_content=wants_content)
        attach_dag_children = wants_trend_dag or wants_creators_dag
        same_category = "同类" in intent and len(regions) > 1
        queries = []
        for idx, region in enumerate(regions):
            local_keyword, local_category, local_price, unit = regional.get(region, (keyword, category, price, currency))
            suffix = f"_{idx + 1}" if len(regions) > 1 else ""
            parent = "q_catalog" + suffix
            scope = slots if not slots.get("region") or normalized["region"] == region else {}
            origin = "q_catalog_1" if same_category and idx > 0 else None
            if origin and local_category:
                raise PlanningClarification("请明确使用上游商品类目还是指定的固定类目。")
            queries.append(ProductQuery(
                region=region, keyword=normalized["product"] if "product" in scope else local_keyword,
                category=local_category,
                max_price=scope.get("product_max_price", local_price),
                currency=scope.get("product_currency", unit),
                query_id=parent if attach_dag_children or same_category else None,
                depends_on=[origin] if origin else [], category_from_query=origin,
            ))
            if wants_trend_dag:
                queries.append(ProductQuery(
                    region=region,
                    tool_kind="product_trend",
                    query_id="q_trend" + suffix,
                    depends_on=[parent],
                    product_id_from_query=parent,
                    trend_days=requested_window(filters) or 30,
                ))
            if wants_creators_dag:
                queries.append(ProductQuery(
                    region=region,
                    tool_kind="product_creators",
                    query_id="q_creators" + suffix,
                    depends_on=[parent],
                    product_id_from_query=parent,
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
    if creator_count_requested(text):
        return explicit_product_id(text, slots)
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
    labeled = _LABELED_ID.findall(unquoted(text))
    if labeled:
        unique = list(dict.fromkeys(labeled))
        if len(unique) != 1:
            raise PlanningClarification("请逐个指定商品编号及所属市场。", "product_id", "region")
        return unique[0]
    return None


def _money_matches(text: str, create_content: bool) -> tuple[re.Match | None, re.Match | None]:
    text = unquoted(without_media_fields(text))
    label = r"(?:预算|价格|单价|售价|限价)(?:上限)?" + _CHANGE + _LIMIT + "?"
    if not create_content:
        label = "(?:" + label + "|" + _LIMIT + ")"
    if re.search(label + rf"\s*{_CURRENCY}?\s*"
                 r"(?:[−－-]\s*\d|NaN|Infinity|\d+(?:\.\d+)?[eE][+-]?\d|\d+\.\d+[.,]\d|\d+,\d)", text, re.I):
        raise ValueError("金额必须是无分组符的非负十进制数")
    prices = list(_PRICE.finditer(text))
    remaining = _PRICE.sub(" ", text)
    budgets = []
    for match in _BUDGET.finditer(remaining):
        if not create_content and match[0].startswith("预算"):
            prices.append(match)
        else:
            budgets.append(match)
    rest = _BUDGET.sub(" ", remaining)
    if not create_content:
        prices.extend(_BARE_LIMIT.finditer(rest))
    elif any(m[1] or m[3] for m in _BARE_LIMIT.finditer(rest)):
        raise PlanningClarification("请说明金额用于商品单价上限还是创作预算。")
    for match in (*prices, *budgets):
        tail = match.string[match.end():]
        if (match[3] and re.match(rf"\s*{_CURRENCY}", tail, re.I)
                or re.match(r"\s*(?:百|千|万|亿|以上|起售|至\s*\d|[-~～]\s*\d|[$€£฿])", tail)):
            raise PlanningClarification("请用一个十进制金额和一种币种明确上限。")
    if re.search(r"(?:商品|产品)?(?:单价|限价|售价|价格|预算)(?:上限)?" + _CHANGE + _LIMIT
                 + r"|(?:单价|限价|售价|价格|预算)" + _CHANGE + r"(?:[A-Za-z]{1,3}\s*)?[$€£฿零〇一二三四五六七八九十百千万两]", rest):
        raise PlanningClarification("未能核对金额，请用十进制数和三字母币种填写限价或预算。")
    if len({(_amount(m), _currency(m)) for m in budgets}) > 1:
        raise PlanningClarification("请指定唯一的创作预算及币种。")
    if (len(prices) > 1 and len(request_regions(text)) <= 1 and not re.search(r"如果|若|改查|再查", text)
            and len({(_amount(m), _currency(m)) for m in prices}) > 1):
        raise PlanningClarification("同一商品存在多个限价或币种，请明确适用条件。")
    return next(iter(prices), None), next(iter(budgets), None)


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


def money_fields(text: str, create_content: bool) -> dict[str, object]:
    price, budget = _money_matches(text, create_content)
    fields = {}
    for match, amount, unit in ((price, "product_max_price", "product_currency"), (budget, "budget_max", "budget_currency")):
        if match:
            fields[amount] = _amount(match)
            if currency := _currency(match):
                fields[unit] = currency
    return fields


def conflicting_fields(text: str, supplied: Mapping[str, object], create_content: bool) -> set[str]:
    text = without_media_fields(text)
    structured = normalize_slots(dict(supplied))
    natural = money_fields(text, create_content)
    markets = request_regions(text)
    conflicts = set()
    if len(markets) > 1 and {"product_max_price", "product_currency"}.intersection(supplied):
        natural.pop("product_max_price", None)
        natural.pop("product_currency", None)
        for region, (_, _, limit, currency) in _regional_filters(text, markets, create_content).items():
            if supplied.get("region") and structured["region"] != region:
                continue
            for key, value in (("product_max_price", limit), ("product_currency", currency)):
                if key in supplied and value is not None and structured[key] != value:
                    conflicts.add(key)
    if identifier := explicit_product_id(text, {}):
        natural["product_id"] = identifier
    if create_content and "target_language" in supplied and (language := find_target_language(text)):
        natural["target_language"] = language
    if len(markets) == 1:
        natural["region"] = markets[0]
    elif markets and supplied.get("region") and structured["region"] not in markets:
        conflicts.add("region")
    return conflicts | {name for name in supplied if name in natural and structured[name] != natural[name]}


def _category_filter(text: str) -> tuple[str | None, str]:
    labels = list(_CATEGORY.finditer(unquoted(text)))
    if not labels:
        return None, text
    label = labels[0]
    quoted = QUOTED.match(text, label.end())
    value = quoted or re.compile(r"[^\s，,。；;、?？]+").match(text, label.end())
    if len(labels) != 1 or not value:
        raise PlanningClarification("请为每个市场指定一个明确的类目。")
    category = (value[0][1:-1] if quoted else value[0]).strip()
    if not category or len(category) > 100 or not quoted and re.search(r"单价|限价|预算|走势|达人|价格", category):
        raise PlanningClarification("请用引号标明类目，并将其他条件分开。")
    return category, text[:label.start()] + " " + text[value.end():]


def _regional_filters(text: str, regions: list[str], create_content: bool) -> dict[str, tuple[str | None, str | None, float | None, str | None]]:
    if len(regions) < 2:
        return {}
    groups: list[list[re.Match]] = []
    for match in region_matches(text):
        if groups and re.fullmatch(r"\s*(?:和|与|及|以及|、|/|,|，)\s*", text[groups[-1][-1].end():match.start()]):
            groups[-1].append(match)
        else:
            groups.append([match])
    scoped = {}
    for index, group in enumerate(groups):
        start = group[0].start() if index else 0
        end = groups[index + 1][0].start() if index + 1 < len(groups) else len(text)
        part = text[start:end]
        if index + 1 < len(groups):
            part = re.sub(r"(?:以及|和|与|及|对比|比较|并|再查|再搜|再|改查|查询|查看)\s*$", "", part)
        price, _ = _money_matches(part, create_content)
        category, search = _category_filter(part)
        values = (_find_keyword(search), category, _amount(price) if price else None, _currency(price))
        for member in group:
            code = canonical_region(member[0])
            if code in scoped and scoped[code] != values:
                raise PlanningClarification("同一市场的条件不唯一，请分别说明商品和限价。")
            scoped[code] = values
    return scoped


def money_revision_slots(text: str, create_content: bool) -> dict[str, float]:
    remaining = _BUDGET.sub("", _PRICE.sub("", text))
    if not create_content:
        remaining = _BARE_LIMIT.sub("", remaining)
    if re.fullmatch(r"(?:[\s，,；;。！!、]|请|把|将|并且|并|和|以及)*", remaining):
        return request_amounts(text, create_content)
    return {}


def _language_spans(text: str, product: str | None = None) -> list[re.Match]:
    masked = _LABELED_ID.sub(lambda m: " " * len(m[0]), unquoted(text))
    if product and product != "已选商品" and not _LANGUAGE_TOKEN.fullmatch(product):
        masked = masked.replace(product, "\ufffc" * len(product))
    result = []
    for match in _LANGUAGE_TOKEN.finditer(masked):
        before, after = masked[:match.start()], masked[match.end():]
        if (_KEEP_LANGUAGE.search(before) or re.match(r"\s*(?:原文|原句|商标|品牌|名称|商品名|单词|学习|教材|课程|词典|不变|照旧)", after)
                or re.search(r"(?:不要|禁止|不用|不使用|别用)\s*$", before)):
            continue
        standalone = re.search(r"(?:^|[，,；;。\n])\s*(?:请)?\s*$", before) and re.match(r"\s*(?:[，,；;。！!\n]|$)", after)
        tagged = match[0].lower() in _KNOWN_TAGS
        if standalone or _LANGUAGE_PREFIX.search(before) or _LANGUAGE_SUFFIX.match(after) or tagged:
            result.append(match)
    return result


def find_target_language(text: str) -> str | None:
    languages = set()
    for match in _language_spans(text):
        code = _LANGUAGE_CODES.get(match[0].casefold(), match[0])
        languages.add(normalize_slots({"target_language": code})["target_language"])
    if len(languages) > 1:
        raise PlanningClarification("存在多个输出语种，请明确本次目标语种。", "target_language")
    return next(iter(languages), None)


def language_revision_slots(text: str) -> dict[str, str | None]:
    stripped = (text or "").strip()
    if not stripped:
        return {}
    if re.fullmatch(r"(?:请)?(?:清空|取消|重置)(?:目标)?(?:语种|语言)|(?:目标)?(?:语种|语言)(?:改为|恢复)?(?:默认|跟随市场)", stripped):
        return {"target_language": None}
    lang = find_target_language(stripped)
    if not lang:
        return {}
    cleaned = _LANGUAGE_TOKEN.sub("", stripped)
    cleaned = re.sub(r"\b(?:only|in|language)\b", "", cleaned, flags=re.I)
    for filler in ("目标语种", "目标语言", "语种", "语言", "换成", "改为", "改成", "修改为", "修改成", "调整为", "调整成", "脚本", "口播", "文案", "请", "把", "将", "为", "要求", "全程", "全文", "使用", "改用", "仅用", "用", "输出"):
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
            if re.search(r"(?:写|制作|生成|创作).{0,24}(?:文案|口播|脚本|内容|视频|图片)", unquoted(part)):
                return {}
            clause = explicit_revision_slots(part)
            if not {"product_id", "region", "target_language"}.intersection(clause):
                return {}
        fields.update(clause)
    return fields


def replacement_bindings(text: str, current: Mapping[str, object]) -> dict[str, object]:
    """A replacement request can name a new product. Do not silently carry an older ID across it."""
    source = without_media_fields(text)
    updates = {}
    markets = request_regions(source)
    if len(markets) == 1:
        updates["region"] = markets[0]
    if identifier := explicit_product_id(source, {}):
        updates["product_id"] = identifier
    elif current.get("product_id") or current.get("product"):
        change = re.search(r"(?:^|[，,；;。\n])\s*(?:请)?(?:把)?(?:商品|产品)(?:改为|改成|换成|调整为)\s*", unquoted(source))
        if change:
            keyword = _find_keyword(source[change.end():])
            if not keyword:
                raise PlanningClarification("请明确新商品关键词或商品编号。", "product")
            updates.update(product=keyword, product_id=None)
        elif re.search(r"(?:为|给)[^，,。；;\n]{1,80}(?:写|制作|生成)|(?:写|制作|生成).{0,6}关于", unquoted(source)):
            keyword = _find_keyword(source)
            if keyword and keyword != current.get("product"):
                updates.update(product=keyword, product_id=None)
    return updates


def _replace_spans(text: str, replacements: list[tuple[int, int, str]]) -> str:
    for start, end, value in sorted(replacements, reverse=True):
        text = text[:start] + value + text[end:]
    return text


def creative_requirements(text: str, language: str, binding: Mapping[str, object]) -> str:
    # Work on spans of the original input so quoted copy and product names stay literal.
    masked = unquoted(text)
    changes = []
    for pattern in (_PRICE, _BUDGET, _LABELED_ID):
        for match in pattern.finditer(masked):
            changes.append((*match.span(), "已选商品" if pattern is _LABELED_ID else ""))
        masked = pattern.sub(lambda m: " " * len(m[0]), masked)
    text = _replace_spans(text, changes)
    if binding.get("product_id") and binding.get("region"):
        markets = region_matches(text)
        if len({canonical_region(m[0]) for m in markets}) == 1:
            text = _replace_spans(text, [(*m.span(), str(binding["region"])) for m in markets
                                         if canonical_region(m[0]) != binding["region"]])
    product = str(binding.get("product") or "")
    return language_directives(text, language, product).strip(" ，,；;。")


def language_directives(text: str, language: str, product: str | None = None) -> str:
    return _replace_spans(text, [(*m.span(), language) for m in _language_spans(text, product)])


_CREATIVE_FORMAT = re.compile(
    r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百两]+)\s*(?:分钟|秒|字|段式|个镜头|句|幕)(?:左右|以内)?"
    r"|口播脚本|短视频|分镜脚本|口播|脚本|文案|字幕|旁白|竖屏|横屏|三段式|第一人称|第三人称"
    r"|轻松|活泼|幽默|简洁|简短|温馨|温柔|专业|自然|亲切|有趣|口语化|俏皮|正式|快节奏|慢节奏|悬念开头|问答式")
_AUDIENCE = re.compile(r"(?:面向|受众|目标人群|目标用户|针对)\s*[:：]?\s*[^，,。；;并且用讲写说推展]{1,30}")
_PRODUCT_DETAIL = re.compile(r"突出|强调|主打|表现|特性|功能|效果|材质|规格|卖点|限价|折扣|价格|型号|品牌|[0-9]+\s*(?:ml|kg|gb|毫升|克|瓦)", re.I)


def transferable_requirements(text: str, old_names: set[str], media: bool) -> tuple[str, bool]:
    """Keep identifiable production constraints. Unknown clauses require confirmation before quoting."""
    source = creative_requirements(without_media_fields(text) if media else text, "", {})
    source = _replace_spans(source, [(*m.span(), "") for m in region_matches(source)])
    retained = []
    uncertain = False
    for clause in re.split(r"[，,。；;！!\n]", unquoted(source)):
        part = clause.strip()
        if not part:
            continue
        if (_AUDIENCE.fullmatch(part) and not _PRODUCT_DETAIL.search(part) and "\ufffc" not in part
                and not any(name in part for name in old_names if name)):
            retained.append(part)
            continue
        for name in sorted(old_names, key=len, reverse=True):
            if name.isascii():
                part = re.sub(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", "", part)
            else:
                part = part.replace(name, "")
        if not re.search(r"不|避免|禁止|别", part):
            retained.extend(match[0] for match in _CREATIVE_FORMAT.finditer(part))
        rest = _CREATIVE_FORMAT.sub("", part)
        rest = re.sub(r"已选商品|当前商品|这款|一款|商品|产品|请帮我|帮我|口吻|写作|创作|撰写|制作|生成|一段|一份|"
                      r"要求|全程|全篇|全文|语种|语言|使用|采用|风格|语气|语调|文风|格式|时长|篇幅|图片|视频|内容|市场|地区|"
                      r"[请为给写做用以的和并及、:：\s]", "", rest)
        uncertain |= bool(rest)
    purpose = "为当前商品制作图片和视频" if media else "为当前商品撰写文案"
    return "，".join([purpose, *dict.fromkeys(retained)]), uncertain


def explicit_revision_slots(text: str) -> dict[str, object]:
    updates: dict[str, object] = {}
    text = without_media_fields(text)
    start = r"(?:^|[，,；;。\n])\s*(?:请)?(?:把)?\s*"
    product = re.search(start + r"(?:商品|产品)\s*(?:改为|改成|修改为|修改成|换成|调整为|调整成|[:：=])\s*([^，,；;。\n]+)", text)
    identifier = re.search(start + r"(?:商品|产品)\s*(?:ID|编号)\s*(?:改为|改成|换成|[:：=])\s*([A-Za-z0-9][A-Za-z0-9_.:-]{0,95})(?=$|[\s，,；;。])", text, re.I)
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
    aliases = {"人民币": "CNY", "RMB": "CNY", "¥": "CNY", "￥": "CNY", "元": "CNY", "美元": "USD", "美金": "USD",
               "泰铢": "THB", "英镑": "GBP", "欧元": "EUR", "日元": "JPY", "印尼盾": "IDR", "越南盾": "VND"}
    units = {aliases.get(token.upper(), token.upper()) for token in (match[1], match[3]) if token}
    if len(units) > 1:
        raise PlanningClarification("同一金额的前后币种不一致，请统一后重填。")
    return next(iter(units), None)


def original_query_terms(text: str, slots: Mapping[str, object], queries: list[ProductQuery],
                         create_content: bool, default_region: str = "US") -> list[ProductQuery]:
    """Only locally grounded catalog filters can cross the tool boundary."""
    request = without_media_fields(text)
    regions = request_regions(request)
    regional = _regional_filters(request, regions, create_content)
    explicit = normalize_slots(dict(slots))
    permitted = set(regions or [explicit["region"] if slots.get("region") else canonical_region(default_region)])
    if slots.get("region") and len(regions) <= 1:
        permitted = {explicit["region"]}
    price, _ = _money_matches(request, create_content)
    category, search = _category_filter(request) if not regional else (None, "")
    identifier = explicit_product_id(request, slots)
    by_id = {q.query_id or f"query-{i}": q for i, q in enumerate(queries, 1)}
    same_category = "同类" in unquoted(request) and len(regions) > 1
    window = requested_window(request) if any(q.tool_kind == "product_trend" for q in queries) else None
    result = []
    for query in queries:
        if query.region and query.region not in permitted:
            raise PlanningClarification("查询计划中的市场与需求不符，请明确市场。", "region")
        if query.tool_kind == "product_trend":
            result.append(query.model_copy(update={"trend_days": window or 30}))
            continue
        if query.tool_kind != "product_search":
            if query.tool_kind == "product_ranking" and "榜单" not in unquoted(request):
                raise ValueError("ranking must be explicitly requested")
            result.append(query)
            continue
        if query.region in regional:
            term, local_category, limit, unit = regional[query.region]
        else:
            local_category = category
            term = None if identifier else _find_keyword(search)
            limit, unit = _amount(price) if price else None, _currency(price)
        if query.category_from_query:
            parent = by_id.get(query.category_from_query)
            if not same_category or local_category or not parent or parent.region != regions[0] or query.region == parent.region:
                raise ValueError("unsupported category dependency")
        elif same_category and query.region != regions[0]:
            raise PlanningClarification("需要使用首选商品的类目，请明确同类查询的来源。")
        if query.category and query.category != local_category:
            raise ValueError("unsupported category filter")
        scope = slots if not slots.get("region") or explicit["region"] == query.region else {}
        if "product" in scope:
            term = explicit["product"]
        if query.keyword and not term and not identifier:
            raise PlanningClarification("请用引号标明原始商品检索词。", "product")
        if "product_max_price" in scope:
            limit = explicit["product_max_price"]
        if "product_currency" in scope:
            unit = explicit["product_currency"]
        if limit is not None and not unit and query.currency:
            raise PlanningClarification("请明确商品单价上限的币种，不能按市场猜测。", "product_currency")
        if (query.max_price is not None and limit is None or query.currency and query.currency != unit):
            raise ValueError("unsupported amount or currency for this market")
        result.append(ProductQuery.model_validate({**query.model_dump(), "keyword": term, "category": local_category,
                                                   "max_price": limit, "currency": unit}))
    if regions and {q.region for q in result if q.tool_kind in {"product_search", "product_ranking"}} not in (
        permitted, set()
    ):
        raise PlanningClarification("查询计划未覆盖全部指定市场，请缩小范围。")
    return result


_PREFIX = re.compile(r"^\s*(?:(?:请帮我|请给我|请问|请|帮我|帮忙|给我)\s*)?"
                     r"(?P<verb>(?i:find\s+(?:(?:a|an|the)\s+)?)|先查|先搜|查询|查找|搜索|检索|查看|看看|比较|对比|分析|推荐|挑选|选品|查|找|搜)?"
                     r"\s*(?:一款)?\s*")
_AFTER_MARKET = re.compile(r"^\s*(?:市场|地区|站点|目录(?=\s*的))?\s*(?:的(?!确|士|卢|$))?\s*")
_TRAILING_REQUEST = re.compile(
    r"(?:(?:并且|以及|并|再|和|的)\s*)?(?:分别)?(?:(?:查看|看看|查询|分析)\s*)?"
    r"(?:(?:撰写|写|制作|生成|创作|做)\s*(?:一段|一份|一个|个)?\s*[\w-]{0,12}\s*(?:文案|口播|脚本|内容|视频|图片)"
    r"|(?:销量|销售|价格)?(?:走势|趋势图?|增长率|增速|涨幅)|带货达人|关联达人|达人列表|达人覆盖率?|推荐达人)"
)


def _find_keyword(text: str) -> str | None:
    # Project instruction spans onto the source. Never trim individual Chinese characters from a name.
    context = unquoted(text)
    creation = content_requested(text)
    spans = [m.span() for pattern in (_PRICE, _BUDGET, _BARE_LIMIT, _WINDOW, _LABELED_ID)
             for m in pattern.finditer(context)]
    if creation:
        for match in _language_spans(text):
            before = re.search(r"(?:使用|采用|改用|全程|全篇|全文|用|以|\bin)\s*$", context[:match.start()], re.I)
            after = re.match(r"(?:版|\s+only\b)", context[match.end():], re.I)
            spans.append((before.start() if before else match.start(), match.end() + (after.end() if after else 0)))
    markets = region_matches(text)
    if markets:
        for left, right in zip(markets, markets[1:]):
            if re.fullmatch(r"\s*(?:和|与|及|以及|、|/|,|，)\s*", text[left.end():right.start()]):
                spans.append((left.end(), right.start()))
    chars = list(text)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    source = "".join(chars)
    prefix = _PREFIX.match(source)
    start = prefix.end()
    leading_market = markets and start <= markets[0].start() and re.fullmatch(
        r"(?:在|为|给)?\s*", source[start:markets[0].start()])
    if leading_market:
        start = markets[0].start()
    for market in markets:
        chars[market.start():market.end()] = " " * len(market[0])
    cleaned = "".join(chars[start:]).strip()
    if leading_market:
        cleaned = _AFTER_MARKET.sub("", cleaned, count=1)
        if not prefix["verb"]:
            command = _PREFIX.match(cleaned)
            if command["verb"]:
                cleaned = cleaned[command.end():]
    elif creation and not prefix["verb"]:
        cleaned = re.sub(r"^(?:为|给)\s*", "", cleaned, count=1)
    if creation and not prefix["verb"]:
        cleaned = re.sub(r"^(?:撰写|写|生成|制作|创作|做)\s*(?:一段|一份|一个|个)?\s*(?:关于|有关)?\s*", "", cleaned, count=1)
    plain = unquoted(cleaned)
    end = re.search(r"[，,。；;、?？\n]|" + _TRAILING_REQUEST.pattern, plain)
    if end:
        cleaned = cleaned[:end.start()].strip()
    if creation:
        cleaned = re.sub(r"(?:的)?\s*(?:口播脚本|口播|文案|脚本|视频|图片)$", "", cleaned).strip()
    if cleaned in {"商品", "产品", "这件商品", "该商品", "这款商品", "已选商品", "已选的商品", "当前商品", "选中商品", "同类", "同类商品", "同类选品"}:
        return None
    if len(list(QUOTED.finditer(cleaned))) > 1:
        raise PlanningClarification("存在多个商品词，请按市场分别指定。", "product")
    keyword = QUOTED.sub(lambda m: m[0][1:-1], cleaned).strip()
    if len(keyword) > 80:
        raise PlanningClarification("请用引号标明不超过 80 个字符的检索词。", "product")
    return keyword or None
