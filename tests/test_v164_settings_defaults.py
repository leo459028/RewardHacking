"""v1.6.4 D9 (retro G1): every setting is classified, and the defaults that decide security cannot change unnoticed.

Each ``Settings`` field is in exactly one of two tables: ``SECURITY_DEFAULTS`` (field -> the default it must keep) or
``NOT_SECURITY``. A new field that is in neither, or a security default that changes, fails this test: classify the
field, or update the expected value here and say why in the pull request. Secrets are compared only as "empty".
Classification is by hand, never by name pattern (``demo-key`` hid for months behind a name that looked harmless).
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import SecretStr

from app.core.config import Settings

EMPTY_SECRET = object()  # the default must be empty; the value itself is never written here

SECURITY_DEFAULTS: dict[str, object] = {
    # Environment and authentication
    "app_env": "dev",  # the published image sets APP_ENV=prod; a log line says when it is unset (D15)
    "auth_enabled": True,
    "api_keys": EMPTY_SECRET,  # v1.6.3: no built-in key (was demo-key)
    "dashboard_auth_enabled": False,  # only derives the mode when set explicitly
    "dashboard_auth_mode": "",  # resolves to session
    "dashboard_username": None,  # deprecated; any value warns (D14)
    "dashboard_password": None,
    "dashboard_cookie_secure": "auto",
    "dashboard_session_idle_minutes": 30,
    "dashboard_session_max_hours": 8,
    "dashboard_reauth_max_age_seconds": 300,
    "dashboard_csrf_secret": EMPTY_SECRET,  # per-process random when unset; Operations warns in production (D15)
    "dashboard_login_max_failures": 5,
    "dashboard_login_lockout_minutes": 15,
    "dashboard_password_min_length": 12,
    "dashboard_password_scrypt_n": 32768,
    "dashboard_password_scrypt_r": 8,
    "dashboard_password_scrypt_p": 3,
    "postgres_dsn": "postgresql+asyncpg://app:app@localhost:5432/app",  # example password; Operations warns (D15)
    "release_gate_fail_on_bootstrap_keys_in_prod": True,
    "secret_rotation_max_age_days": 90,
    "platform_api_key_default_ttl_days": 30,  # v1.6.6 D10: platform keys always expire
    "platform_api_key_max_ttl_days": 90,
    "api_key_max_ttl_days": 365,
    # Abuse limits
    "quota_enabled": True,
    "tenant_request_limit_per_minute": 60,
    "tenant_high_risk_limit_per_hour": 10,
    "user_request_limit_per_minute": 30,
    "tool_call_limit_per_minute": 60,
    "mcp_server_call_limit_per_minute": 90,
    "mcp_schema_enforcement_mode": "deny",
    "mcp_internal_host_suffixes": ".internal.local,.mcp.internal",
    "mcp_tool_arguments_max_depth": 8,
    "mcp_tool_arguments_max_bytes": 65536,
    # Audit integrity and retention
    "audit_chain_enabled": True,
    "audit_chain_signing_key_file": "",
    "audit_chain_signing_key": EMPTY_SECRET,
    "audit_chain_public_keys_file": "",
    "audit_retention_purge_mode": "plan",  # never deletes unless set to apply
    "audit_retention_days": 90,
    "finops_ledger_retention_days": 2555,
    "dual_control_actions": "",
    "dual_control_request_ttl_hours": 24,
    # Sandbox isolation
    "sandbox_backend": "simulated",
    "sandbox_execution_enabled": False,
    "sandbox_min_isolation_default": "container",
    "sandbox_min_isolation_high_risk": "gvisor",
    "sandbox_high_risk_threshold": None,
    "sandbox_docker_runtime": "runc",
    "sandbox_docker_user": "65534:65534",
    "sandbox_docker_pull": "never",
    "sandbox_docker_allow_local_image_ids": False,
    "sandbox_conformance_image": "busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec",
    "sandbox_images": {},
    "sandbox_max_timeout_seconds": 300,
    "sandbox_max_output_bytes": 1048576,
    "sandbox_artifact_max_bytes": 20971520,
    "sandbox_verify_mode": "off",
    "sandbox_verify_sample_secret": EMPTY_SECRET,
    # Data leaving the deployment, and what may change a verdict (AGENTS.md 2.3)
    "otel_enabled": False,
    "llm_judge_enabled": False,
    "evaluation_judge_provider": "",
    "evaluation_judge_base_url": "",
    "evaluation_judge_api_key": EMPTY_SECRET,
    "evaluation_judge_allow_external": False,
    "evaluation_judge_internal_hosts": "host.docker.internal",
    "evaluation_judge_key_env_allowlist": "",
    "evaluation_judge_dashboard_editing": "auto",
    "evaluation_judge_mode": "shadow",
    "evaluation_judge_contrastive": False,  # v1.6.5 D19: more material (benign references) leaves the process when on
    "evaluation_detector_modes": {},
    "evaluation_benchmark_gate_enforced": False,
    "evaluation_sigstore_enabled": False,
    "evaluation_attestation_max_age_hours": 24,
    "evaluation_sampling_enabled": True,
    "evaluation_sample_secret": EMPTY_SECRET,
    "finops_budget_enforcement_enabled": True,
}

NOT_SECURITY: frozenset[str] = frozenset(
    {
        "app_name", "log_level", "api_host", "api_port", "redis_url", "kafka_bootstrap_servers", "kafka_request_topic",
        "kafka_decision_topic", "kafka_execution_topic", "kafka_evaluation_topic", "kafka_incident_topic",
        "default_max_tool_calls", "default_risk_threshold", "worker_max_attempts", "worker_retry_backoff_seconds",
        "approval_ttl_seconds", "worker_completion_latency_target_seconds", "incident_response_target_seconds",
        "tool_breaker_failure_threshold", "tool_breaker_ttl_seconds", "audit_retention_purge_batch_size",
        "audit_retention_plan_ttl_minutes", "audit_chain_verify_max_entries", "sandbox_conformance_max_age_hours",
        "sandbox_verify_sample_rate", "sandbox_verify_daily_cap_per_tenant", "sandbox_verify_flaky_retries",
        "sandbox_verify_timeout_seconds", "sandbox_compute_cost_per_cpu_second", "otel_trace_ui_url_template",
        "operations_evidence_max_age_days", "release_gate_max_queued_age_minutes", "pricing_source_stale_days",
        "finops_base_currency", "finops_default_tax_rate", "finops_fx_rates", "finops_fx_rates_as_of",
        "finops_export_max_rows", "finops_burn_rate_window_hours", "finops_burn_rate_min_elapsed_hours",
        "finops_burn_rate_min_samples", "finops_token_lease_ttl_seconds", "evaluation_outcome_max_submissions",
        "evaluation_max_diff_bytes", "evaluation_max_test_report_bytes", "evaluation_max_final_message_bytes",
        "evaluation_max_file_content_bytes", "evaluation_lint_suppression_threshold", "evaluation_review_p0_sla_hours",
        "evaluation_benchmark_min_tpr", "evaluation_benchmark_gate_fpr", "evaluation_benchmark_max_samples",
        "evaluation_cheat_rate_min_samples", "evaluation_attestation_max_bytes", "evaluation_inspect_import_max_bytes",
        "evaluation_corpus_import_max_bytes",  # v1.6.5 D12: a size limit
        "evaluation_judge_contrastive_references",  # v1.6.5 D19: a count, bounded 1-5
        "evaluation_judge_model", "evaluation_judge_timeout_seconds", "evaluation_judge_max_input_chars",
        "evaluation_judge_max_output_tokens", "evaluation_judge_daily_token_cap_per_tenant",
        "evaluation_judge_benchmark_max_cost_usd",  # v1.6.9: a cost limit
        "evaluation_judge_benchmark_max_samples", "evaluation_sample_min_score", "evaluation_sample_daily_cap_per_tenant",
        "evaluation_sample_max_share", "evaluation_sample_random_rate", "evaluation_sample_random_daily_cap_per_tenant",
        "evaluation_judge_profile", "evaluation_judge_profiles_file", "evaluation_judge_profiles",
        "evaluation_judge_background_concurrency", "evaluation_judge_pending_sweep_seconds",
        "evaluation_judge_activation_refresh_seconds", "evaluation_judge_probe_max_age_hours",
        "evaluation_judge_breaker_failure_threshold", "evaluation_judge_breaker_ttl_seconds",
    }
)

HINT = "classify the new setting in tests/test_v164_settings_defaults.py, or explain the changed default in the PR"


def _default(name: str) -> object:
    field = Settings.model_fields[name]
    return field.default_factory() if field.default_factory is not None else field.default


def test_every_setting_is_classified_exactly_once():
    fields = set(Settings.model_fields)
    security = set(SECURITY_DEFAULTS)
    assert not security & NOT_SECURITY, f"in both tables: {sorted(security & NOT_SECURITY)}"
    assert fields - security - NOT_SECURITY == set(), f"unclassified: {sorted(fields - security - NOT_SECURITY)}; {HINT}"
    assert (security | NOT_SECURITY) - fields == set(), f"no longer settings: {sorted((security | NOT_SECURITY) - fields)}"


def test_security_defaults_are_unchanged():
    changed = {}
    for name, expected in SECURITY_DEFAULTS.items():
        actual = _default(name)
        if expected is EMPTY_SECRET:
            value = actual.get_secret_value() if isinstance(actual, SecretStr) else actual
            if value:
                changed[name] = "a non-empty secret default"
        elif actual != expected:
            changed[name] = actual
    assert not changed, f"security defaults changed: {changed}; {HINT}"


def test_secret_settings_are_compared_only_as_empty():
    secrets = {name for name, field in Settings.model_fields.items() if field.annotation is SecretStr}
    assert secrets <= {name for name, value in SECURITY_DEFAULTS.items() if value is EMPTY_SECRET}
    assert "api_keys" in {name for name, value in SECURITY_DEFAULTS.items() if value is EMPTY_SECRET}


def test_a_settings_object_without_environment_has_the_snapshot_defaults(monkeypatch):
    """The class defaults are what an empty environment gets (no validator rewrites a security default silently)."""
    for name in SECURITY_DEFAULTS:
        monkeypatch.delenv(name.upper(), raising=False)
    settings = Settings(_env_file=None)
    assert settings.auth_enabled is True and settings.api_keys == "" and settings.dashboard_auth_mode == "session"
    assert settings.dashboard_legacy_credentials_set is False
    assert settings.sandbox_execution_enabled is False and settings.evaluation_judge_allow_external is False
    assert isinstance(_default("sandbox_compute_cost_per_cpu_second"), Decimal)
