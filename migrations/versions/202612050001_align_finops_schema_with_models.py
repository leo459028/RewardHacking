"""align the FinOps schema with the models (v1.6.4 D2-D4)

Revision ID: 202612050001
Revises: 202611180002
Create Date: 2026-12-05 10:26:36

202606010004 widened these columns in the models but never altered the tables, so Postgres overflows above 10^10 and
rounds prices to 8 decimal places while SQLite tests (create_all) do not. Widening rewrites usage_events, cost_events,
pricing_catalog, budget_policies and budget_violations under an ACCESS EXCLUSIVE lock (VARCHAR lengthening does not);
see docs/runbook.md for the measured duration. Every value the application writes today fits both shapes, so no
stored value changes. Of the 47 indexes the models declared but the database lacked, only the one on
budget_violations.resolution_status is used by a query; the models dropped the other 46.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "202612050001"
down_revision = "202611180002"
branch_labels = None
depends_on = None

# table -> [(column, type before v1.6.4, type from v1.6.4)]
_CHANGES: dict[str, list[tuple[str, str, str]]] = {
    "pricing_catalog": [("unit_price", "NUMERIC(18,8)", "NUMERIC(24,12)")],
    "usage_events": [("quantity", "NUMERIC(18,6)", "NUMERIC(24,8)")],
    "cost_events": [
        ("estimated_cost", "NUMERIC(18,8)", "NUMERIC(24,12)"),
        ("actual_cost", "NUMERIC(18,8)", "NUMERIC(24,12)"),
        ("calculation_method", "VARCHAR(32)", "VARCHAR(64)"),
    ],
    "budget_policies": [("limit_amount", "NUMERIC(18,8)", "NUMERIC(24,12)")],
    "budget_violations": [
        ("actual_amount", "NUMERIC(18,8)", "NUMERIC(24,12)"),
        ("limit_amount", "NUMERIC(18,8)", "NUMERIC(24,12)"),
    ],
}

# Rows the old types cannot hold: an integer part that overflows once rounded to the old scale, or more decimal places
# than the old scale (the ALTER would round them silently; code review finding 7). Downgrade refuses instead of
# failing half-way or changing values.
def _lossy(column: str, scale: int, limit: str) -> str:
    return f"abs(round({column}, {scale})) >= {limit} OR {column} <> round({column}, {scale})"


_DOWNGRADE_GUARDS: dict[str, str] = {
    "pricing_catalog": _lossy("unit_price", 8, "10000000000"),
    "usage_events": _lossy("quantity", 6, "1000000000000"),
    "cost_events": (
        f"{_lossy('estimated_cost', 8, '10000000000')} OR {_lossy('actual_cost', 8, '10000000000')}"
        " OR length(calculation_method) > 32"
    ),
    "budget_policies": _lossy("limit_amount", 8, "10000000000"),
    "budget_violations": f"{_lossy('actual_amount', 8, '10000000000')} OR {_lossy('limit_amount', 8, '10000000000')}",
}

_INDEX = "ix_budget_violations_resolution_status"


def _alter(table: str, position: int) -> None:
    # One ALTER TABLE per table, so each table is rewritten at most once.
    clauses = ", ".join(f"ALTER COLUMN {column} TYPE {types[position]}" for column, *types in _CHANGES[table])
    op.execute(f"ALTER TABLE {table} {clauses}")


def upgrade() -> None:
    for table in _CHANGES:
        _alter(table, 1)
    op.create_index(_INDEX, "budget_violations", ["resolution_status"], if_not_exists=True)


def downgrade() -> None:
    bind = op.get_bind()
    for table, condition in _DOWNGRADE_GUARDS.items():
        count = bind.execute(sa.text(f"SELECT count(*) FROM {table} WHERE {condition}")).scalar_one()
        if count:
            raise RuntimeError(f"downgrade_refused: {count} row(s) in {table} do not fit the pre-v1.6.4 column types")
    op.drop_index(_INDEX, table_name="budget_violations", if_exists=True)
    for table in _CHANGES:
        _alter(table, 0)
