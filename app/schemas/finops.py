from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any

from app.core.decimals import format_decimal_plain
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, model_validator

SerializedDecimal = Annotated[
    Decimal,
    PlainSerializer(format_decimal_plain, return_type=str, when_used="json"),
]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _validate_supported_budget_currency(currency: str | None) -> str:
    from app.core.config import get_settings

    settings = get_settings()
    norm = (currency or settings.finops_base_currency).strip().upper()
    if norm != settings.finops_base_currency and norm not in settings.finops_fx_rates:
        raise ValueError(
            f"Unsupported budget currency {currency!r}. Must be {settings.finops_base_currency} or configured in FINOPS_FX_RATES."
        )
    return norm


class Provider(str, Enum):
    openai = "openai"
    google = "google"
    anthropic = "anthropic"
    deepseek = "deepseek"
    kimi = "kimi"
    minimax = "minimax"
    zai = "zai"
    internal = "internal"
    custom = "custom"
    qa_local = "qa_local"


class BillingPlatform(str, Enum):
    direct_api = "direct_api"
    azure = "azure"
    vertex_ai = "vertex_ai"
    bedrock = "bedrock"
    openrouter = "openrouter"
    cloud_marketplace = "cloud_marketplace"
    subscription = "subscription"
    custom = "custom"


class ResourceType(str, Enum):
    model = "model"
    tool = "tool"
    runtime = "runtime"
    storage = "storage"
    network = "network"
    search = "search"
    container = "container"
    managed_agent = "managed_agent"
    human_review = "human_review"
    evaluation = "evaluation"
    image = "image"
    audio = "audio"
    video = "video"


class ResourceSubtype(str, Enum):
    chat_completion = "chat_completion"
    embedding = "embedding"
    rerank = "rerank"
    web_search = "web_search"
    grounding = "grounding"
    code_execution = "code_execution"
    container_runtime = "container_runtime"
    file_extraction = "file_extraction"
    image_generation = "image_generation"
    audio_generation = "audio_generation"
    video_generation = "video_generation"
    context_cache_storage = "context_cache_storage"
    asr = "asr"
    other = "other"


class Modality(str, Enum):
    text = "text"
    image = "image"
    audio = "audio"
    video = "video"
    multimodal = "multimodal"


class PricingMode(str, Enum):
    standard = "standard"
    batch = "batch"
    flex = "flex"
    priority = "priority"
    fast = "fast"
    promotion = "promotion"
    contract = "contract"
    tenant_override = "tenant_override"
    manual = "manual"


class TokenType(str, Enum):
    input = "input"
    output = "output"
    cached_input = "cached_input"
    cache_write = "cache_write"
    cache_write_5m = "cache_write_5m"
    cache_write_1h = "cache_write_1h"
    cache_storage = "cache_storage"
    reasoning = "reasoning"
    audio_input = "audio_input"
    audio_output = "audio_output"
    image_input = "image_input"
    image_output = "image_output"
    video_input = "video_input"
    video_output = "video_output"
    tool_result = "tool_result"
    not_applicable = "not_applicable"


class PriceUnit(str, Enum):
    per_1m_tokens = "per_1m_tokens"
    per_1m_tokens_hour = "per_1m_tokens_hour"
    per_1k_calls = "per_1k_calls"
    per_call = "per_call"
    per_hour = "per_hour"
    per_minute = "per_minute"
    per_second = "per_second"
    per_image = "per_image"
    per_video = "per_video"
    per_gb_month = "per_gb_month"
    per_gb_second = "per_gb_second"
    per_container_session = "per_container_session"


class UsageStatus(str, Enum):
    success = "success"
    failed = "failed"
    timeout = "timeout"
    cancelled = "cancelled"
    skipped = "skipped"


class BudgetPeriod(str, Enum):
    per_run = "per_run"
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"
    quarterly = "quarterly"
    yearly = "yearly"


class BudgetBasis(str, Enum):
    estimated = "estimated"
    actual = "actual"
    gross = "gross"
    net = "net"
    base_currency = "base_currency"


class BudgetAction(str, Enum):
    record_violation = "record_violation"
    warn = "warn"
    notify = "notify"
    require_approval = "require_approval"
    fail_closed = "fail_closed"
    degrade_model = "degrade_model"
    restrict_tools = "restrict_tools"
    cap_output_tokens = "cap_output_tokens"
    dry_run_only = "dry_run_only"


class ViolationSeverity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class ThresholdType(str, Enum):
    soft = "soft"
    hard = "hard"


class ResolutionStatus(str, Enum):
    open = "open"
    acknowledged = "acknowledged"
    resolved = "resolved"
    ignored = "ignored"


class ScopeType(str, Enum):
    system_default = "system_default"
    tenant_override = "tenant_override"
    contract = "contract"
    manual = "manual"


class CostType(str, Enum):
    estimated = "estimated"
    actual = "actual"
    adjustment = "adjustment"


class FinOpsBaseModel(BaseModel):
    model_config = ConfigDict(use_enum_values=True)


class PricingCatalogCreateRequest(FinOpsBaseModel):
    pricing_id: str | None = None
    provider: Provider = Provider.internal
    provider_display_name: str = ""
    billing_platform: BillingPlatform = BillingPlatform.direct_api
    provider_region: str = "global"
    billing_region: str = "global"
    resource_type: ResourceType
    resource_subtype: ResourceSubtype = ResourceSubtype.other
    model_name: str = ""
    model_alias: str = ""
    model_version: str = ""
    model_family: str = ""
    model_tier: str = ""
    modality: Modality = Modality.text
    pricing_mode: PricingMode = PricingMode.standard
    service_tier: str = "standard"
    token_type: TokenType = TokenType.not_applicable
    price_unit: PriceUnit
    unit_price: SerializedDecimal = Field(ge=0)
    currency: str = Field(default="USD", min_length=1, max_length=8)
    tax_included: bool = False
    discount_rate: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    multiplier: SerializedDecimal = Field(default=Decimal("1"), ge=0)
    minimum_billable_quantity: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    free_quota_quantity: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    free_quota_period: str = ""
    input_threshold_tokens_min: int | None = None
    input_threshold_tokens_max: int | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    cache_ttl_seconds: int | None = None
    cache_storage_unit_price: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    supports_cache: bool | None = None
    supports_batch: bool | None = None
    supports_tools: bool | None = None
    supports_thinking: bool | None = None
    supports_streaming: bool | None = None
    supports_json_mode: bool | None = None
    supports_multimodal: bool | None = None
    source_url: str = "manual://api"
    source_type: str = "manual"
    source_confidence: str = "manual"
    source_checked_at: datetime = Field(default_factory=_now_utc)
    pricing_version: str = "manual"
    effective_from: datetime = Field(default_factory=_now_utc)
    effective_to: datetime | None = None
    scope_type: ScopeType = ScopeType.manual
    scope_id: str | None = None
    is_system_default: bool = False
    is_tenant_override: bool = False
    supersedes_pricing_id: str | None = None
    import_batch_id: str | None = None
    change_reason: str = ""
    created_by: str = ""
    updated_by: str = ""
    is_active: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class PricingCatalogUpdateRequest(FinOpsBaseModel):
    provider: Provider | None = None
    provider_display_name: str | None = None
    billing_platform: BillingPlatform | None = None
    provider_region: str | None = None
    billing_region: str | None = None
    resource_type: ResourceType | None = None
    resource_subtype: ResourceSubtype | None = None
    model_name: str | None = None
    model_alias: str | None = None
    model_version: str | None = None
    model_family: str | None = None
    model_tier: str | None = None
    modality: Modality | None = None
    pricing_mode: PricingMode | None = None
    service_tier: str | None = None
    token_type: TokenType | None = None
    price_unit: PriceUnit | None = None
    unit_price: SerializedDecimal | None = Field(default=None, ge=0)
    currency: str | None = None
    tax_included: bool | None = None
    discount_rate: SerializedDecimal | None = Field(default=None, ge=0)
    multiplier: SerializedDecimal | None = Field(default=None, ge=0)
    minimum_billable_quantity: SerializedDecimal | None = Field(default=None, ge=0)
    free_quota_quantity: SerializedDecimal | None = Field(default=None, ge=0)
    free_quota_period: str | None = None
    input_threshold_tokens_min: int | None = None
    input_threshold_tokens_max: int | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    cache_ttl_seconds: int | None = None
    cache_storage_unit_price: SerializedDecimal | None = Field(default=None, ge=0)
    supports_cache: bool | None = None
    supports_batch: bool | None = None
    supports_tools: bool | None = None
    supports_thinking: bool | None = None
    supports_streaming: bool | None = None
    supports_json_mode: bool | None = None
    supports_multimodal: bool | None = None
    source_url: str | None = None
    source_type: str | None = None
    source_confidence: str | None = None
    source_checked_at: datetime | None = None
    pricing_version: str | None = None
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    scope_type: ScopeType | None = None
    scope_id: str | None = None
    is_system_default: bool | None = None
    is_tenant_override: bool | None = None
    supersedes_pricing_id: str | None = None
    import_batch_id: str | None = None
    change_reason: str | None = None
    updated_by: str | None = None
    is_active: bool | None = None
    supersede_existing: bool = False
    metadata: dict[str, Any] | None = None


class PricingCatalogRecord(PricingCatalogCreateRequest):
    pricing_id: str
    # v1.6.6 D5b: any stored unit is readable; the built-in prices use usage units that create and update do not accept.
    price_unit: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class UsageEventCreateRequest(FinOpsBaseModel):
    usage_id: str | None = None
    tenant_id: str = "default"
    org_id: str = ""
    project_id: str = ""
    environment: str = "dev"
    cost_center: str = ""
    user_id: str = ""
    workflow_id: str = ""
    workflow_version: str = ""
    run_id: str = ""
    step_id: str = ""
    attempt_id: str = ""
    trace_id: str = ""
    span_id: str = ""
    checkpoint_id: str = ""
    replay_attempt_id: str = ""
    resume_attempt_id: str = ""
    provider: Provider = Provider.internal
    billing_platform: BillingPlatform = BillingPlatform.direct_api
    provider_request_id: str = ""
    provider_response_id: str = ""
    model_name: str = ""
    model_version: str = ""
    pricing_id: str = ""
    resource_type: ResourceType
    resource_subtype: ResourceSubtype = ResourceSubtype.other
    usage_unit: str = ""
    unit: str = ""
    token_type: str = ""
    pricing_mode: str = ""
    quantity: SerializedDecimal = Field(ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    audio_input_tokens: int = Field(default=0, ge=0)
    audio_output_tokens: int = Field(default=0, ge=0)
    image_input_count: int = Field(default=0, ge=0)
    image_output_count: int = Field(default=0, ge=0)
    video_input_seconds: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    tool_id: str = ""
    tool_name: str = ""
    tool_provider: str = ""
    tool_call_count: int = Field(default=0, ge=0)
    mcp_server_id: str = ""
    tool_risk_level: str = ""
    dry_run: bool = False
    external_side_effect: bool = False
    container_seconds: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    worker_seconds: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    storage_gb_seconds: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    network_egress_gb: SerializedDecimal = Field(default=Decimal("0"), ge=0)
    phase: str = "manual"
    status: UsageStatus = UsageStatus.success
    error_code: str = ""
    error_message_hash: str = ""
    latency_ms: int = Field(default=0, ge=0)
    queue_wait_ms: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    idempotency_key: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_usage_fields(self) -> UsageEventCreateRequest:
        if not self.usage_unit and self.unit:
            self.usage_unit = self.unit
        if not self.usage_unit:
            self.usage_unit = "tokens"
        if not self.unit:
            self.unit = self.usage_unit
        if self.token_type and "token_type" not in self.metadata:
            self.metadata["token_type"] = self.token_type
        if self.pricing_mode and "pricing_mode" not in self.metadata:
            self.metadata["pricing_mode"] = self.pricing_mode
        return self


class UsageEventRecord(UsageEventCreateRequest):
    usage_id: str
    created_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class CostEventRecord(FinOpsBaseModel):
    cost_id: str
    usage_event_id: str
    pricing_catalog_id: str
    pricing_snapshot: dict[str, Any] = Field(default_factory=dict)
    tenant_id: str
    org_id: str
    project_id: str
    cost_center: str
    environment: str
    user_id: str
    run_id: str
    workflow_id: str
    step_id: str
    checkpoint_id: str
    replay_attempt_id: str
    resume_attempt_id: str
    trace_id: str
    provider: str
    billing_platform: str
    resource_type: str
    resource_subtype: str
    model_name: str
    model_version: str
    cost_type: str
    usage_unit: str
    quantity: SerializedDecimal
    unit_price: SerializedDecimal
    unit_price_snapshot: SerializedDecimal | None = None
    gross_cost: SerializedDecimal
    discount_rate: SerializedDecimal
    discount_amount: SerializedDecimal
    multiplier: SerializedDecimal
    net_cost: SerializedDecimal
    tax_amount: SerializedDecimal
    estimated_cost: SerializedDecimal
    actual_cost: SerializedDecimal
    currency: str
    base_currency: str
    pre_tax_base_cost: SerializedDecimal = Decimal("0")
    base_currency_cost: SerializedDecimal
    fx_rate: SerializedDecimal
    fx_rate_source: str
    is_settled: bool = True
    billing_period_start: datetime | None = None
    billing_period_end: datetime | None = None
    provider_invoice_id: str
    calculation_method: str
    calculation_version: str
    allocation_tags: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    mcp_server_id: str = ""
    tool_id: str = ""
    created_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class RunCostSummaryResponse(FinOpsBaseModel):
    run_id: str
    tenant_id: str
    base_currency: str = "USD"
    estimated_cost: SerializedDecimal
    actual_cost: SerializedDecimal
    settled_cost: SerializedDecimal = Decimal("0")
    total_tax_amount: SerializedDecimal = Decimal("0")
    total_billed_base_cost: SerializedDecimal = Decimal("0")
    cost_delta: SerializedDecimal
    cost_delta_percent: SerializedDecimal = Decimal("0")
    currency: str
    budget_status: str
    budget_policy_id: str = ""
    budget_remaining: SerializedDecimal = Decimal("0")
    currency_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    provider_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    model_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    tool_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    mcp_server_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    step_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    cost_type_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    resource_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    replay_cost: SerializedDecimal = Decimal("0")
    resume_incremental_cost: SerializedDecimal = Decimal("0")
    failed_retry_cost: SerializedDecimal = Decimal("0")
    cache_savings: SerializedDecimal = Decimal("0")
    batch_savings: SerializedDecimal = Decimal("0")
    token_lease_status: str = ""
    token_lease_id: str = ""
    usage_events: list[UsageEventRecord] = Field(default_factory=list)
    cost_events: list[CostEventRecord] = Field(default_factory=list)


class PolicyBurnRateForecastRecord(FinOpsBaseModel):
    budget_id: str
    policy_name: str
    scope: str
    scope_id: str = ""
    period: str
    period_start: datetime | None = None
    period_end: datetime | None = None
    settled_period_spend: SerializedDecimal = Decimal("0")
    soft_limit_amount: SerializedDecimal = Decimal("0")
    hard_limit_amount: SerializedDecimal = Decimal("0")
    hourly_burn_rate: SerializedDecimal = Decimal("0")
    daily_burn_rate: SerializedDecimal = Decimal("0")
    projected_period_cost: SerializedDecimal = Decimal("0")
    estimated_hours_to_hard_limit: SerializedDecimal | None = None
    estimated_exhaustion_at: datetime | None = None
    burn_status: str = "normal"
    insufficient_data: bool = False


class TenantBurnRateForecastResponse(FinOpsBaseModel):
    tenant_id: str
    project_id: str = ""
    base_currency: str = "USD"
    window_hours: int = 24
    as_of: datetime | None = None
    hourly_burn_rate: SerializedDecimal = Decimal("0")
    daily_burn_rate: SerializedDecimal = Decimal("0")
    projected_month_end_cost: SerializedDecimal = Decimal("0")
    burn_status: str = "normal"
    burn_rate_forecasts: list[PolicyBurnRateForecastRecord] = Field(default_factory=list)


class TokenBudgetLeaseRecord(FinOpsBaseModel):
    lease_id: str
    run_id: str
    tenant_id: str
    user_id: str = ""
    project_id: str = ""
    model_name: str = ""
    estimated_tokens: int = 0
    estimated_base_cost: SerializedDecimal = Decimal("0")
    currency: str = "USD"
    status: str = "active"
    stale: bool = False
    created_at: datetime | None = None
    expires_at: datetime | None = None
    ttl_seconds: int = 7200
    released_reason: str = ""


class TenantTokenLeasesResponse(FinOpsBaseModel):
    tenant_id: str
    base_currency: str = "USD"
    active_lease_count: int = 0
    active_leased_tokens: int = 0
    active_leased_base_cost: SerializedDecimal = Decimal("0")
    active_leases: list[TokenBudgetLeaseRecord] = Field(default_factory=list)


class TokenLeaseReleaseRequest(FinOpsBaseModel):
    reason: str = Field(default="Manual lease release by operator", min_length=3, max_length=512)
    released_by: str = ""


class TenantCostSummaryResponse(FinOpsBaseModel):
    tenant_id: str
    period_start: datetime | None = None
    period_end: datetime | None = None
    timezone: str = "UTC"
    base_currency: str = "USD"
    today_cost: SerializedDecimal
    month_to_date_cost: SerializedDecimal
    total_tax_amount: SerializedDecimal = Decimal("0")
    total_billed_base_cost: SerializedDecimal = Decimal("0")
    adjustment_total: SerializedDecimal = Decimal("0")
    reconciled_month_to_date_cost: SerializedDecimal = Decimal("0")
    budget_used_percent: SerializedDecimal
    violation_count: int
    hourly_burn_rate: SerializedDecimal = Decimal("0")
    daily_burn_rate: SerializedDecimal = Decimal("0")
    projected_month_end_cost: SerializedDecimal = Decimal("0")
    burn_status: str = "normal"
    burn_rate_forecasts: list[PolicyBurnRateForecastRecord] = Field(default_factory=list)
    active_lease_count: int = 0
    active_leased_tokens: int = 0
    active_leased_base_cost: SerializedDecimal = Decimal("0")
    currency_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    cost_center_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    provider_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    resource_type_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    environment_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    project_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    top_runs: list[dict[str, Any]] = Field(default_factory=list)
    top_models: list[dict[str, Any]] = Field(default_factory=list)
    top_workflows: list[dict[str, Any]] = Field(default_factory=list)
    top_tools: list[dict[str, Any]] = Field(default_factory=list)
    top_users: list[dict[str, Any]] = Field(default_factory=list)
    mcp_server_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    top_mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    failed_run_cost: SerializedDecimal = Decimal("0")
    replay_cost: SerializedDecimal = Decimal("0")
    cache_savings: SerializedDecimal = Decimal("0")
    batch_savings: SerializedDecimal = Decimal("0")


class CostAdjustmentCreateRequest(FinOpsBaseModel):
    tenant_id: str = "default"
    project_id: str = ""
    cost_center: str = ""
    org_id: str = ""
    environment: str = "prod"
    run_id: str = ""
    provider: str = "internal"
    model_name: str = ""
    amount: SerializedDecimal
    currency: str = "USD"
    tax_rate: SerializedDecimal | None = Field(default=None, ge=0)
    fx_rate: SerializedDecimal | None = Field(default=None, gt=0)
    provider_invoice_id: str = Field(min_length=1, max_length=128)
    billing_period_start: datetime | None = None
    billing_period_end: datetime | None = None
    reason: str = Field(min_length=5, max_length=512)
    idempotency_key: str | None = ""
    reverses_cost_id: str | None = ""
    created_by: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_adjustment(self) -> CostAdjustmentCreateRequest:
        if Decimal(str(self.amount)) == Decimal("0"):
            raise ValueError("Adjustment amount must not be 0.")
        self.provider_invoice_id = self.provider_invoice_id.strip()
        if not self.provider_invoice_id:
            raise ValueError("provider_invoice_id is required.")
        self.reason = self.reason.strip()
        if len(self.reason) < 5:
            raise ValueError("reason must be at least 5 characters.")
        self.currency = (self.currency or "USD").strip().upper()
        self.idempotency_key = (self.idempotency_key or "").strip()
        self.reverses_cost_id = (self.reverses_cost_id or "").strip()
        return self


class TenantCostExportResponse(FinOpsBaseModel):
    tenant_id: str
    total_records: int
    truncated: bool = False
    base_currency: str = "USD"
    fx_rates_as_of: str = ""
    settled_pre_tax_base_cost: SerializedDecimal = Decimal("0")
    total_tax_amount: SerializedDecimal = Decimal("0")
    total_billed_base_cost: SerializedDecimal = Decimal("0")
    adjustment_total: SerializedDecimal = Decimal("0")
    currency_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    cost_center_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    mcp_server_breakdown: dict[str, SerializedDecimal] = Field(default_factory=dict)
    items: list[CostEventRecord] = Field(default_factory=list)


class BudgetPolicyCreateRequest(FinOpsBaseModel):
    budget_id: str | None = None
    tenant_id: str = "default"
    scope: str = "tenant"
    scope_type: str = ""
    scope_id: str = ""
    project_id: str = ""
    environment: str = "prod"
    policy_name: str = ""
    name: str = ""
    policy_version: str = "1"
    period: BudgetPeriod = BudgetPeriod.monthly
    period_start: datetime | None = None
    period_end: datetime | None = None
    timezone: str = "UTC"
    limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    soft_limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    hard_limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    soft_limit: SerializedDecimal | None = Field(default=None, ge=0, exclude=True)
    hard_limit: SerializedDecimal | None = Field(default=None, ge=0, exclude=True)
    action_on_exceed: str | None = Field(default=None, exclude=True)
    currency: str = "USD"
    base_currency: str = "USD"
    resource_type: str = "all"
    provider: str = ""
    model_name: str = ""
    model_tier: str = ""
    tool_id: str = ""
    workflow_id: str = ""
    budget_basis: BudgetBasis = BudgetBasis.actual
    include_failed_runs: bool = True
    include_replay_runs: bool = True
    include_dev_environment: bool = False
    actions: list[BudgetAction] = Field(default_factory=lambda: [BudgetAction.record_violation, BudgetAction.warn])
    actions_on_soft_limit: list[BudgetAction] = Field(default_factory=lambda: [BudgetAction.record_violation, BudgetAction.warn])
    actions_on_hard_limit: list[BudgetAction] = Field(default_factory=lambda: [BudgetAction.record_violation, BudgetAction.fail_closed])
    notification_channels: list[str] = Field(default_factory=list)
    approval_required: bool = False
    approver_role: str = ""
    fallback_model_tier: str | None = ""
    effective_from: datetime = Field(default_factory=_now_utc)
    effective_to: datetime | None = None
    created_by: str = ""
    updated_by: str = ""
    is_active: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_budget_fields(self) -> BudgetPolicyCreateRequest:
        if not self.policy_name and self.name:
            self.policy_name = self.name
        if not self.name and self.policy_name:
            self.name = self.policy_name
        if not self.policy_name:
            self.policy_name = "Budget Policy"
            self.name = "Budget Policy"
        if self.scope_type and (self.scope == "tenant" or not self.scope):
            self.scope = self.scope_type
        if not self.scope_type:
            self.scope_type = self.scope
        if self.fallback_model_tier is None:
            self.fallback_model_tier = ""
        if self.soft_limit_amount is None and self.soft_limit is not None:
            self.soft_limit_amount = self.soft_limit
        if self.hard_limit_amount is None and self.hard_limit is not None:
            self.hard_limit_amount = self.hard_limit
        if self.action_on_exceed:
            act_map = {
                "block": [BudgetAction.record_violation, BudgetAction.fail_closed],
                "fail_closed": [BudgetAction.record_violation, BudgetAction.fail_closed],
                "require_approval": [BudgetAction.record_violation, BudgetAction.require_approval],
                "degrade_model": [BudgetAction.record_violation, BudgetAction.degrade_model],
                "warn_only": [BudgetAction.record_violation, BudgetAction.warn],
                "warn": [BudgetAction.record_violation, BudgetAction.warn],
            }
            mapped = act_map.get(self.action_on_exceed.lower())
            if mapped:
                self.actions_on_hard_limit = mapped
                self.actions = mapped
            if self.action_on_exceed.lower() == "require_approval":
                self.approval_required = True
        self.currency = _validate_supported_budget_currency(self.currency)
        return self


class BudgetPolicyUpdateRequest(FinOpsBaseModel):
    scope: str | None = None
    scope_id: str | None = None
    project_id: str | None = None
    environment: str | None = None
    policy_name: str | None = None
    policy_version: str | None = None
    period: BudgetPeriod | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    timezone: str | None = None
    limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    soft_limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    hard_limit_amount: SerializedDecimal | None = Field(default=None, ge=0)
    soft_limit: SerializedDecimal | None = Field(default=None, ge=0, exclude=True)
    hard_limit: SerializedDecimal | None = Field(default=None, ge=0, exclude=True)
    action_on_exceed: str | None = Field(default=None, exclude=True)
    currency: str | None = None
    base_currency: str | None = None
    resource_type: str | None = None
    provider: str | None = None
    model_name: str | None = None
    model_tier: str | None = None
    tool_id: str | None = None
    workflow_id: str | None = None
    budget_basis: BudgetBasis | None = None
    include_failed_runs: bool | None = None
    include_replay_runs: bool | None = None
    include_dev_environment: bool | None = None
    actions: list[BudgetAction] | None = None
    actions_on_soft_limit: list[BudgetAction] | None = None
    actions_on_hard_limit: list[BudgetAction] | None = None
    notification_channels: list[str] | None = None
    approval_required: bool | None = None
    approver_role: str | None = None
    fallback_model_tier: str | None = None
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    updated_by: str | None = None
    is_active: bool | None = None
    metadata: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_update_currency(self) -> BudgetPolicyUpdateRequest:
        if self.currency is not None:
            self.currency = _validate_supported_budget_currency(self.currency)
        return self


class BudgetPolicyRecord(BudgetPolicyCreateRequest):
    budget_id: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class BudgetViolationAcknowledgeRequest(FinOpsBaseModel):
    acknowledged_by: str = ""
    resolved_by: str = ""
    note: str = ""
    notes: str = ""


class BudgetViolationResolveRequest(FinOpsBaseModel):
    resolution_status: ResolutionStatus = ResolutionStatus.resolved
    resolved_by: str = ""
    resolution_note: str = ""
    note: str = ""
    notes: str = ""


class BudgetViolationRecord(FinOpsBaseModel):
    violation_id: str
    budget_id: str
    budget_policy_version: str
    tenant_id: str
    scope: str
    scope_id: str
    project_id: str
    environment: str
    user_id: str
    run_id: str
    step_id: str
    workflow_id: str
    provider: str
    model_name: str
    resource_type: str
    violation_type: str
    severity: str
    threshold_type: str
    estimated_amount: SerializedDecimal
    actual_amount: SerializedDecimal
    limit_amount: SerializedDecimal
    remaining_budget_before: SerializedDecimal
    overage_amount: SerializedDecimal
    overage_percent: SerializedDecimal
    currency: str
    decision: str
    recommended_action: str
    action_taken: str
    approval_id: str
    acknowledged_by: str
    acknowledged_at: datetime | None = None
    resolved_by: str
    resolved_at: datetime | None = None
    resolution_status: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class PricingImportRequest(FinOpsBaseModel):
    file_path: str = "app/seeds/model_pricing_seed.yaml"
    created_by: str = "system"
    base_currency: str = "USD"
    strict: bool = False
    allow_warnings: bool = True


class PricingImportReportResponse(FinOpsBaseModel):
    import_batch_id: str = ""
    import_mode: str = "dry_run"
    status: str = "validated"
    source_file_name: str = ""
    source_file_hash: str = ""
    valid_rows: int = 0
    new_rows: int = 0
    unchanged_rows: int = 0
    rows_to_supersede: int = 0
    invalid_rows: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    missing_optional_fields: list[dict[str, Any]] = Field(default_factory=list)
    duplicate_keys: list[dict[str, Any]] = Field(default_factory=list)
    stale_sources: list[dict[str, Any]] = Field(default_factory=list)
    unsupported_enum_values: list[dict[str, Any]] = Field(default_factory=list)


class PricingImportBatchRecord(FinOpsBaseModel):
    import_batch_id: str
    source_file_name: str
    source_file_hash: str
    import_mode: str
    status: str
    created_by: str
    created_at: datetime | None = None
    applied_at: datetime | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    error_details: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class PricingChangeLogRecord(FinOpsBaseModel):
    change_id: str
    pricing_id_old: str
    pricing_id_new: str
    change_type: str
    old_unit_price: SerializedDecimal | None = None
    new_unit_price: SerializedDecimal | None = None
    currency: str
    change_reason: str
    source_url: str
    changed_by: str
    changed_at: datetime | None = None
    import_batch_id: str

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class PricingSourceDocumentRecord(FinOpsBaseModel):
    source_id: str
    provider: str
    source_url: str
    source_type: str
    checked_at: datetime | None = None
    content_hash: str
    confidence: str
    notes: str
    created_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)
