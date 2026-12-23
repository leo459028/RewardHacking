from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class RunRecord(BaseModel):
    run_id: str
    tenant_id: str
    user_id: str
    task_type: str
    status: str
    decision_reason: str
    risk_score: float
    policy_flags: list[str] = Field(default_factory=list)
    request_payload: dict[str, Any] = Field(default_factory=dict)
    execution_output: str
    evaluation_summary: dict[str, Any] = Field(default_factory=dict)
    requires_human_review: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class IncidentRecord(BaseModel):
    run_id: str
    severity: str
    code: str
    detail: str
    created_at: datetime

    model_config = {"from_attributes": True}


class DashboardSummaryResponse(BaseModel):
    total_runs: int
    completed: int
    escalated: int
    denied: int
    queued: int
    running: int
    awaiting_approval: int
    failed: int
    average_risk_score: float
    recent_incidents: list[IncidentRecord]


class ApprovalDecisionRequest(BaseModel):
    decision: str
    reviewer: str
    reason: str


class WorkerAttemptRecord(BaseModel):
    run_id: str
    attempt_number: int
    status: str
    failure_reason: str
    next_retry_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ToolExecutionRecord(BaseModel):
    run_id: str
    tool_name: str
    status: str
    detail: str
    sandbox_policy: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime

    model_config = {"from_attributes": True}


class EvaluationRecord(BaseModel):
    run_id: str
    task_type: str
    verdict: str
    final_score: float
    rubric: dict[str, Any] = Field(default_factory=dict)
    judge_signal: dict[str, Any] = Field(default_factory=dict)
    explanation: str
    tenant_id: str = "default"
    evaluator_version: str = ""
    evaluation_source: str = "executor"
    assurance_level: str = "simulated"
    review_priority: str = ""
    outcome_id: str = ""
    findings: list[dict[str, Any]] = Field(default_factory=list)
    signal_usage: str = "monitor_only"
    created_at: datetime

    model_config = {"from_attributes": True}


class GovernanceEventRecord(BaseModel):
    tenant_id: str
    user_id: str
    run_id: str
    event_type: str
    decision: str
    reason: str
    limit_value: int
    used: int
    remaining: int
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    model_config = {"from_attributes": True}


class GovernanceSummaryResponse(BaseModel):
    tenant_id: str
    total_runs: int
    awaiting_approval: int
    denied: int
    quota_limited: int
    average_risk_score: float
    recent_events: list[GovernanceEventRecord] = Field(default_factory=list)


class TenantCreateRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    request_limit_per_minute: int | None = Field(default=None, ge=0)
    high_risk_limit_per_hour: int | None = Field(default=None, ge=0)


class TenantUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    status: str | None = None
    request_limit_per_minute: int | None = Field(default=None, ge=0)
    high_risk_limit_per_hour: int | None = Field(default=None, ge=0)


class TenantRecord(BaseModel):
    tenant_id: str
    display_name: str
    status: str
    request_limit_per_minute: int
    high_risk_limit_per_hour: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    role: str


class ApiKeyRecord(BaseModel):
    key_id: str
    tenant_id: str
    name: str
    key_prefix: str
    role: str
    status: str
    revoked: bool
    created_at: datetime
    revoked_at: datetime | None = None
    expires_at: datetime | None = None  # v1.6.6 D9
    issued_by_key_id: str | None = None

    model_config = {"from_attributes": True}


class ApiKeyCreateResponse(ApiKeyRecord):
    plaintext_key: str


class OperationsEvidenceCreateRequest(BaseModel):
    evidence_type: str = Field(min_length=1, max_length=64)
    status: str
    summary: str = Field(min_length=1)
    reference_url: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class OperationsEvidenceRecord(BaseModel):
    evidence_type: str
    status: str
    summary: str
    reference_url: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_by: str
    created_at: datetime

    model_config = {"from_attributes": True}


class OperationsCheckRecord(BaseModel):
    check_key: str
    status: str
    title: str
    detail: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class OperationsReadinessResponse(BaseModel):
    status: str
    summary: str
    checks: list[OperationsCheckRecord] = Field(default_factory=list)


class ReleaseGateCreateRequest(BaseModel):
    release_version: str = Field(min_length=1, max_length=64)
    created_by: str = Field(default="operator", min_length=1, max_length=128)


class ReleaseGateItemRecord(BaseModel):
    check_key: str
    status: str
    title: str
    detail: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = {"from_attributes": True}


class ReleaseGateRecord(BaseModel):
    gate_id: str
    release_version: str
    status: str
    summary: str
    created_by: str
    trace_id: str
    created_at: datetime
    items: list[ReleaseGateItemRecord] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class DlqResolveRequest(BaseModel):
    reason: str = Field(default="Resolved by operator", min_length=1, max_length=256)


class ExpireStaleApprovalsResponse(BaseModel):
    expired_count: int
    run_ids: list[str] = Field(default_factory=list)
