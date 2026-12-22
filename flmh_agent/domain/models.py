from __future__ import annotations

from typing import Annotated, Any, Literal, TypedDict
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, ValidationInfo, field_validator, with_config

from flmh_agent.domain.media_production import MediaOptions
from flmh_agent.domain.regions import canonical_region


def validated_amount(value: Any) -> int | float:
    if type(value) not in (int, float):
        raise ValueError("amounts must be numeric")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or amount >= 10**14 or amount.as_tuple().exponent < -4:
        raise ValueError("amounts must be finite, non-negative and fit 14 integer and 4 fractional digits")
    return value


SlotAmount = Annotated[int | float, BeforeValidator(validated_amount)]
MarketCode = Annotated[str, BeforeValidator(canonical_region)]


class ProductLookupQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    product_id: str = Field(min_length=1, max_length=96)

    @field_validator("product_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        if value != value.strip() or value in {".", ".."} or any(ord(char) < 32 for char in value):
            raise ValueError("product_id must be a non-blank product identifier without surrounding whitespace or control characters")
        return value


class ProductHistoryQuery(ProductLookupQuery):
    limit: int = Field(default=30, strict=True, ge=1, le=100)
    before_version: int | None = Field(default=None, strict=True, ge=1, le=9223372036854775807)


class ProductDailyQuery(ProductLookupQuery):
    source: str = Field(min_length=1, max_length=96)
    limit: int = Field(default=30, strict=True, ge=1, le=100)
    before_date: date | None = None


class CandidateFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    region: MarketCode
    term: str | None = Field(default=None, min_length=1, max_length=128)
    category: str | None = Field(default=None, min_length=1, max_length=128)
    max_price: SlotAmount | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")

    def model_post_init(self, __context: Any) -> None:
        if not (self.term or "").strip() and not (self.category or "").strip():
            raise ValueError("candidate search requires a term or category")
        if self.max_price is not None and not self.currency:
            raise ValueError("candidate price limit requires an explicit currency")


class ProductQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    region: MarketCode | None = None
    tool_kind: Literal["product_search", "product_ranking", "product_trend", "product_creators"] | None = None
    ranking_limit: int | None = Field(default=None, strict=True, ge=1, le=50)
    keyword: str | None = Field(default=None, min_length=1, max_length=80)
    category: str | None = Field(default=None, min_length=1, max_length=100)
    max_price: SlotAmount | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    product_id: str | None = Field(default=None, min_length=1, max_length=96)
    product_id_from_query: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    trend_days: int | None = Field(default=None, strict=True, ge=1, le=90)
    creator_limit: int | None = Field(default=None, strict=True, ge=1, le=50)
    query_id: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    depends_on: list[str] = Field(default_factory=list, max_length=5)
    category_from_query: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

    def model_post_init(self, __context: Any) -> None:
        if self.tool_kind is None:
            object.__setattr__(self, "tool_kind", "product_ranking" if self.ranking_limit is not None else "product_search")
        if self.tool_kind in {"product_search", "product_ranking"} and self.region is None:
            raise ValueError("region is required for product_search and product_ranking")
        if (self.tool_kind == "product_ranking") != (self.ranking_limit is not None):
            raise ValueError("ranking_limit is required exclusively for product_ranking")
        if self.ranking_limit is not None and any(
            x is not None for x in (self.keyword, self.category, self.max_price, self.currency, self.category_from_query, self.product_id, self.product_id_from_query)
        ):
            raise ValueError("the ranking index accepts region and limit, not catalog filters")
        if self.category_from_query is not None:
            if self.category_from_query not in self.depends_on:
                raise ValueError("category_from_query must reference a direct depends_on query")
            if self.category is not None:
                raise ValueError("category_from_query cannot be combined with a static category")
        if self.product_id_from_query is not None:
            if self.product_id_from_query not in self.depends_on:
                raise ValueError("product_id_from_query must reference a direct depends_on query")
            if self.product_id is not None:
                raise ValueError("product_id_from_query cannot be combined with a static product_id")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("query dependencies may not be repeated")
        if self.product_id is not None:
            ProductLookupQuery(product_id=self.product_id)
        if self.tool_kind in {"product_search", "product_ranking"}:
            if self.product_id is not None or self.product_id_from_query is not None:
                raise ValueError("a catalog query cannot bind a product identifier")
        elif any(value is not None for value in (self.keyword, self.max_price, self.currency, self.category, self.category_from_query)):
            raise ValueError("trend and creator queries only accept an identifier binding")
        if self.tool_kind != "product_trend" and self.trend_days is not None:
            raise ValueError("trend_days requires product_trend")
        if self.tool_kind != "product_creators" and self.creator_limit is not None:
            raise ValueError("creator_limit requires product_creators")
        if any(value is not None and not value.strip() for value in (self.keyword, self.category)):
            raise ValueError("blank catalog filters must be omitted")


class PlanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str = Field(min_length=1, max_length=500)
    queries: list[ProductQuery] = Field(max_length=6)
    create_content: StrictBool
    content_type: Literal["", "product_script", "product_media"]
    target_language: str | None = Field(default=None, pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$")
    budget_max: SlotAmount | None = None
    budget_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    media_options: MediaOptions = Field(default_factory=MediaOptions)
    analysis_question: str | None = Field(default=None, max_length=4000)
    knowledge_query: str | None = Field(default=None, min_length=1, max_length=4000)
    product_history_id: str | None = Field(default=None, min_length=1, max_length=96)
    product_detail_id: str | None = Field(default=None, min_length=1, max_length=96)
    product_daily_id: str | None = Field(default=None, min_length=1, max_length=96)

    @field_validator("media_options", mode="before")
    @classmethod
    def optional_media(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None and info.data.get("content_type") in {"", "product_script"}:
            return {}
        return value


class AgentPlan(PlanResponse):
    source: Literal["RULES", "MODEL_GATEWAY"]

    def model_post_init(self, __context: Any) -> None:
        if self.media_options.model_dump(exclude_none=True) and self.content_type != "product_media":
            raise ValueError("media options require a product_media plan")
        if self.product_daily_id is not None:
            ProductLookupQuery(product_id=self.product_daily_id)
            if self.queries or self.analysis_question or self.knowledge_query or self.create_content or self.product_detail_id or self.product_history_id:
                raise ValueError("product daily statistics must be an independent read-only plan")
        if self.product_history_id is not None:
            ProductHistoryQuery(product_id=self.product_history_id)
            if self.queries or self.analysis_question or self.knowledge_query or self.create_content or self.product_detail_id:
                raise ValueError("product history must be an independent read-only plan")
        if self.product_detail_id is not None:
            ProductLookupQuery(product_id=self.product_detail_id)
            if self.queries or self.analysis_question or self.knowledge_query or self.create_content or self.product_history_id:
                raise ValueError("product detail must be an independent read-only plan")
        if not (self.analysis_question or self.queries or self.knowledge_query or self.product_history_id or self.product_detail_id or self.product_daily_id):
            raise ValueError("a plan must contain a product, history, detail, BI, or knowledge query")
        if self.analysis_question and (self.queries or self.knowledge_query):
            raise ValueError("BI analysis cannot share a plan with product or knowledge queries")
        if self.analysis_question and self.create_content:
            raise ValueError("BI analysis plans cannot create content in the same action")
        if self.create_content and not self.queries:
            raise ValueError("content production requires a product query")
        identifiers = [query.query_id or f"query-{index + 1}" for index, query in enumerate(self.queries)]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("query IDs must be unique")
        remaining = {identifier: set(query.depends_on) for identifier, query in zip(identifiers, self.queries)}
        if any(dependencies - set(identifiers) for dependencies in remaining.values()):
            raise ValueError("query dependencies must reference an existing query")
        by_id = dict(zip(identifiers, self.queries))
        for query in self.queries:
            source = query.category_from_query or query.product_id_from_query
            if source and by_id[source].tool_kind not in {"product_search", "product_ranking"}:
                raise ValueError("a binding must reference a product-producing query")
            if (query.product_id_from_query and query.region and query.region != by_id[source].region):
                raise ValueError("the identifier source must be in the same market")
        completed: set[str] = set()
        while remaining:
            ready = [identifier for identifier, dependencies in remaining.items() if dependencies <= completed]
            if not ready:
                raise ValueError("query dependencies must not contain a cycle")
            completed.update(ready)
            for identifier in ready:
                del remaining[identifier]


class RankingSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    productId: str = Field(min_length=1, max_length=96)
    region: str = Field(pattern=r"^[A-Z]{2}$")
    buildId: str = Field(pattern=r"^[0-9a-f]{32}$")
    projectionVersion: int = Field(ge=1, le=9223372036854775807)
    metricVersion: int = Field(ge=1, le=9223372036854775807)
    scoreVersion: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    capturedAt: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z$")
    title: str = Field(min_length=1, max_length=1024)
    category: str | None = Field(default=None, max_length=256)
    price: SlotAmount
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    source: str = Field(min_length=1, max_length=96)
    sourceRef: str = Field(min_length=1, max_length=2048)
    sales7d: int | None = None
    trendScore: float | None = None

    @field_validator("capturedAt")
    @classmethod
    def validate_capture_time(cls, value: str) -> str:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value


class ContentBrief(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content_type: Literal["product_script", "product_media"]
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=10000)
    target_language: str | None = Field(default=None, pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$")
    source: Literal["INPUT_REQUEST"]
    provider: str
    facts: dict[str, Any] = Field(default_factory=dict)
    ranking_selection: RankingSelection | None = None
    rule_version: str | None = None
    retrieval_source: str | None = None
    corpus_version: str | None = None
    evidence_version: str | None = None
    evidence: list[dict[str, str]] = Field(default_factory=list)
    draft_digest: str | None = None


@with_config(ConfigDict(extra="forbid"))
class SlotUpdates(TypedDict, total=False):
    product_id: str | None
    product_currency: str | None
    product: str | None
    region: str | None
    product_max_price: SlotAmount | None
    target_language: str | None
    budget_max: SlotAmount | None
    budget_currency: str | None


class CandidateSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    revision: int = Field(ge=0)
    query_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_request: str = Field(min_length=1, max_length=4000)
    slot_updates: SlotUpdates = Field(default_factory=dict)
    candidate_source: CandidateSource | None = None
    ranking_selection: RankingSelection | None = None

    @field_validator("user_request")
    @classmethod
    def trim_request(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("user_request must not be blank")
        return normalized


class AgentStartRequest(AgentInput):
    run_id: str | None = Field(default=None, max_length=128)


class MediaHandoff(MediaOptions):
    new_run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    product_id: str | None = Field(default=None, min_length=1, max_length=96)
    target_language: str | None = None
    budget_max: SlotAmount | None = None
    budget_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


class TextToSqlInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)


class ConfirmationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: StrictBool
    expected_revision: int | None = Field(default=None, strict=True, ge=0)
    quote_id: str = Field(min_length=1, max_length=128)


class RevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=0)
    user_request: str | None = Field(default=None, min_length=1, max_length=4000)
    creative_requirements: str | None = Field(default=None, min_length=1, max_length=4000)
    slot_updates: SlotUpdates = Field(default_factory=dict)
    candidate_query_id: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    media_updates: MediaOptions = Field(default_factory=MediaOptions)

    @field_validator("user_request", "creative_requirements")
    @classmethod
    def trim_request(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("user_request must not be blank")
        return value.strip() if value is not None else None


class AgentState(TypedDict, total=False):
    run_id: str
    source_run_id: str
    source_task_id: str
    source_content_sha256: str
    user_request: str
    original_user_request: str
    creative_request: str
    effective_requirements: str
    creative_confirmation: bool
    slot_values: dict[str, Any]
    slot_updates: dict[str, Any]
    slot_version: int
    slot_snapshot: str
    input_snapshot: str
    invalidated: list[str]
    plan: dict[str, Any]
    execution_route: dict[str, str]
    read_decisions: list[dict[str, str]]
    execution_batches: list[list[str]]
    product_results: list[dict[str, Any]]
    product_trends: dict[str, Any]
    product_creators: dict[str, Any]
    product_history: dict[str, Any]
    product_detail: dict[str, Any]
    product_daily: dict[str, Any]
    selected_product: dict[str, Any]
    decision_facts: dict[str, Any]
    market_decision: dict[str, Any]
    market_choice: dict[str, Any]
    market_choices: dict[str, dict[str, Any]]
    candidate_source: dict[str, Any]
    ranking_selection: dict[str, Any]
    rule_cache: dict[str, Any]
    data_versions: dict[str, Any]
    content_brief: dict[str, Any]
    quote: dict[str, Any]
    budget_ok: bool
    confirmation: dict[str, Any]
    confirmed_quote: dict[str, Any]
    content_task: dict[str, Any]
    task_status: dict[str, Any]
    media_request: dict[str, Any]
    media_run: dict[str, Any]
    media_status: dict[str, Any]
    media_origin_run: dict[str, Any]
    media_revision_context: dict[str, Any]
    idempotency_key: str
    summary: str
    error: str
    bi_result: dict[str, Any]
    confirmation_request: dict[str, Any]
    request_fingerprint: str
    initial_request_fingerprint: str
    handoff_options: dict[str, Any]
    handoff_fingerprint: str
    required_slots: list[str]
    business_code: str
    revision: int
    slot_versions: dict[str, int]
    slot_overrides: dict[str, Any]
    input_conflicts: list[str]
    budget_currency_override: str | None
    last_user_request: str
    query_cache: dict[str, dict[str, Any]]
    product_results_snapshot: str
    conclusion_dependencies: dict[str, dict[str, int]]
    reused_queries: list[str]
    query_failures: dict[str, str]
    query_outcomes: dict[str, str]
    query_repairs: dict[str, str]
    read_budget: dict[str, int]
    read_incomplete: bool
    decision_cache: dict[str, dict[str, str]]
    binding_cache: dict[str, Any]
    knowledge_cache_key: str
    knowledge_result: dict[str, Any]
    configuration_todos: list[str]
    content_input_snapshot: str


class ReadDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["read", "finish", "clarify"]
    query_id: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    reason: str = Field(min_length=1, max_length=240)

    def model_post_init(self, __context: Any) -> None:
        if (self.action == "read") != (self.query_id is not None) or not self.reason.strip():
            raise ValueError("only a read action can select a query")
