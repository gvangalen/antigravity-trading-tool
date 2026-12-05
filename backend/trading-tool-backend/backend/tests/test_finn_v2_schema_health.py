from pathlib import Path

import pytest

from backend.scripts.check_finn_v2_schema import (
    FinnV2SchemaHealthError,
    REQUIRED_FINN_V2_COLUMNS,
    assert_finn_v2_schema,
)


RUNTIME_CONTRACT_METADATA = {
    ("daily_reports", "score_source_snapshot"): ("jsonb", "jsonb", "YES", None),
    ("daily_scores", "calculated_at"): ("timestamp with time zone", "timestamptz", "YES", None),
    ("daily_scores", "indicator_evidence"): ("jsonb", "jsonb", "YES", None),
    ("market_data", "source_observed_at"): ("timestamp without time zone", "timestamp", "YES", None),
    ("macro_data", "source_observed_at"): ("timestamp without time zone", "timestamp", "YES", None),
    ("market_data_indicators", "source_observed_at"): ("timestamp without time zone", "timestamp", "YES", None),
    ("technical_indicators", "source_observed_at"): ("timestamp without time zone", "timestamp", "YES", None),
    ("finn_v2_runtime_contracts", "contract_id"): ("text", "text", "NO", None),
    ("finn_v2_runtime_contracts", "run_id"): ("text", "text", "NO", None),
    ("finn_v2_runtime_contracts", "conversation_id"): ("text", "text", "NO", None),
    ("finn_v2_runtime_contracts", "trace_id"): ("text", "text", "NO", None),
    ("finn_v2_runtime_contracts", "user_id"): ("integer", "int4", "NO", None),
    ("finn_v2_runtime_contracts", "contract_version"): ("text", "text", "NO", None),
    ("finn_v2_runtime_contracts", "revision"): ("integer", "int4", "NO", "0"),
    ("finn_v2_runtime_contracts", "state_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
    ("finn_v2_runtime_contracts", "terminal_projection_json"): ("jsonb", "jsonb", "YES", None),
    ("finn_v2_runtime_contracts", "created_at"): ("timestamp with time zone", "timestamptz", "NO", "now()"),
    ("finn_v2_runtime_contracts", "updated_at"): ("timestamp with time zone", "timestamptz", "NO", "now()"),
    ("finn_memory_candidates", "id"): ("text", "text", "NO", None),
    ("finn_memory_candidates", "user_id"): ("integer", "int4", "NO", None),
    ("finn_memory_candidates", "source_run_id"): ("text", "text", "NO", None),
    ("finn_memory_candidates", "status"): ("text", "text", "NO", "'offered'::text"),
    ("finn_memory_items", "id"): ("text", "text", "NO", None),
    ("finn_memory_items", "user_id"): ("integer", "int4", "NO", None),
    ("finn_memory_items", "saved_text"): ("text", "text", "NO", None),
    ("finn_memory_items", "status"): ("text", "text", "NO", "'active'::text"),
    ("finn_advice_decisions", "id"): ("text", "text", "NO", None),
    ("finn_advice_decisions", "user_id"): ("integer", "int4", "NO", None),
    ("finn_advice_decisions", "market_id"): ("bigint", "int8", "NO", None),
    ("finn_advice_trade_links", "user_id"): ("integer", "int4", "NO", None),
    ("finn_advice_trade_links", "decision_id"): ("text", "text", "NO", None),
    ("finn_advice_trade_links", "order_id"): ("integer", "int4", "NO", None),
}


def test_local_bootstrap_preserves_the_canonical_runtime_contract_identifier_types():
    source = (Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_local_finn_schema.py").read_text(encoding="utf-8")

    for column in ("contract_id", "run_id", "conversation_id", "trace_id", "contract_version"):
        assert f"ALTER COLUMN {column} TYPE TEXT" in source


def test_local_bootstrap_expands_bot_ledger_for_portfolio_reads():
    source = (Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_local_finn_schema.py").read_text(encoding="utf-8")

    for column in ("bot_id", "symbol", "cash_delta_eur", "qty_delta", "price_eur", "ts"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in source


def test_local_bootstrap_converts_score_evidence_to_the_production_jsonb_type():
    source = (Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_local_finn_schema.py").read_text(encoding="utf-8")
    assert "ALTER COLUMN indicator_evidence TYPE JSONB" in source


class _Cursor:
    def __init__(
        self,
        metadata,
        *,
        constraints=True,
        indexes=True,
        bot_mode_constraint="CHECK (mode IN ('manual', 'semi-auto', 'auto'))",
    ):
        self.metadata = metadata
        self.constraints = constraints
        self.indexes = indexes
        self.bot_mode_constraint = bot_mode_constraint
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, statement, parameters=None):
        self.executed.append((statement, parameters))

    def fetchone(self):
        statement, parameters = self.executed[-1]
        if "information_schema.table_constraints" in statement:
            return (1,) if self.constraints else None
        if "FROM pg_indexes" in statement:
            return (1,) if self.indexes else None
        if "FROM pg_constraint" in statement:
            return (self.bot_mode_constraint,) if self.bot_mode_constraint else None
        if parameters:
            if isinstance(self.metadata, dict) and len(parameters) == 2:
                return self.metadata.get((parameters[0], parameters[1]), RUNTIME_CONTRACT_METADATA.get((parameters[0], parameters[1])))
            if isinstance(self.metadata, dict):
                return None
            return self.metadata
        return None


class _Connection:
    def __init__(
        self,
        metadata,
        *,
        constraints=True,
        indexes=True,
        bot_mode_constraint="CHECK (mode IN ('manual', 'semi-auto', 'auto'))",
    ):
        self.cursor_instance = _Cursor(
            metadata,
            constraints=constraints,
            indexes=indexes,
            bot_mode_constraint=bot_mode_constraint,
        )

    def cursor(self):
        return self.cursor_instance


def test_schema_health_accepts_the_conversation_context_contract():
    connection = _Connection({
        ("finn_v2_evidence_artifacts", "information_scope"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_conversations", "context_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("user_indicator_configs", "config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("user_indicator_configs", "provenance"): ("text", "text", "NO", "'product_api'::text"),
        ("user_indicator_configs", "source_record_id"): ("bigint", "int8", "YES", None),
        ("user_indicator_configs", "updated_at"): ("timestamp without time zone", "timestamp", "NO", "CURRENT_TIMESTAMP"),
        ("finn_v2_indicator_config_reconciliations", "source_record_ids"): ("jsonb", "jsonb", "NO", None),
        ("finn_v2_indicator_config_reconciliations", "legacy_config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("finn_v2_indicator_config_reconciliations", "status"): ("text", "text", "NO", "'asset_scope_required'::text"),
        ("strategies", "canonical_name"): ("character varying", "varchar", "YES", None),
        ("strategies", "symbol"): ("character varying", "varchar", "YES", None),
        ("strategies", "timeframe"): ("character varying", "varchar", "YES", None),
    })

    assert_finn_v2_schema(connection)

    assert any("SELECT context_json FROM finn_v2_conversations" in statement for statement, _ in connection.cursor_instance.executed)
    assert any("SELECT operation_id, operation_contract_version FROM finn_v2_tool_calls" in statement for statement, _ in connection.cursor_instance.executed)
    assert any("SELECT canonical_name, symbol, timeframe FROM strategies" in statement for statement, _ in connection.cursor_instance.executed)
    constraint_queries = [
        statement
        for statement, _ in connection.cursor_instance.executed
        if "information_schema.table_constraints" in statement
    ]
    assert constraint_queries
    assert all(" AS constraint" not in statement for statement in constraint_queries)
    assert all(" AS table_constraint" in statement for statement in constraint_queries)


def test_schema_health_rejects_the_legacy_bot_mode_constraint():
    metadata = {
        (required.table_name, required.column_name):
            ("", required.udt_name, "YES" if required.nullable else "NO", required.default_fragment)
        for required in REQUIRED_FINN_V2_COLUMNS
    }
    connection = _Connection(metadata, bot_mode_constraint="CHECK (mode IN ('manual', 'semi', 'auto'))")
    with pytest.raises(FinnV2SchemaHealthError, match="finn_v2_schema_invalid_bot_mode_constraint"):
        assert_finn_v2_schema(connection)


def test_bot_mode_migration_runs_before_schema_health():
    deploy_script = (Path(__file__).resolve().parents[4] / "ops/deploy/deploy_env.sh").read_text(encoding="utf-8")
    assert deploy_script.index("2026_10_10_bot_mode_semi_auto.py") < deploy_script.index(
        "advance_deploy_step 'schema_health'"
    )


@pytest.mark.parametrize(
    ("metadata", "error_code"),
    [
        (None, "finn_v2_schema_missing_column"),
        (("json", "json", "NO", "'{}'::jsonb"), "finn_v2_schema_invalid_type"),
        (("jsonb", "jsonb", "YES", "'{}'::jsonb"), "finn_v2_schema_invalid_nullability"),
        (("jsonb", "jsonb", "NO", None), "finn_v2_schema_invalid_default"),
    ],
)
def test_schema_health_rejects_incompatible_context_contract(metadata, error_code):
    connection = _Connection({
        ("finn_v2_evidence_artifacts", "information_scope"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_conversations", "context_json"): metadata,
        ("user_indicator_configs", "config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("user_indicator_configs", "provenance"): ("text", "text", "NO", "'product_api'::text"),
        ("user_indicator_configs", "source_record_id"): ("bigint", "int8", "YES", None),
        ("user_indicator_configs", "updated_at"): ("timestamp without time zone", "timestamp", "NO", "CURRENT_TIMESTAMP"),
        ("finn_v2_indicator_config_reconciliations", "source_record_ids"): ("jsonb", "jsonb", "NO", None),
        ("finn_v2_indicator_config_reconciliations", "legacy_config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("finn_v2_indicator_config_reconciliations", "status"): ("text", "text", "NO", "'asset_scope_required'::text"),
        ("strategies", "canonical_name"): ("character varying", "varchar", "YES", None),
        ("strategies", "symbol"): ("character varying", "varchar", "YES", None),
        ("strategies", "timeframe"): ("character varying", "varchar", "YES", None),
    })

    with pytest.raises(FinnV2SchemaHealthError, match=error_code):
        assert_finn_v2_schema(connection)


@pytest.mark.parametrize(
    ("constraints", "indexes", "error_code"),
    [
        (False, True, "finn_v2_schema_missing_constraint"),
        (True, False, "finn_v2_schema_missing_index"),
    ],
)
def test_schema_health_rejects_runtime_contract_without_required_relational_contract(constraints, indexes, error_code):
    metadata = {
        ("finn_v2_evidence_artifacts", "information_scope"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_tool_calls", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_id"): ("text", "text", "YES", None),
        ("finn_v2_evidence_artifacts", "operation_contract_version"): ("text", "text", "YES", None),
        ("finn_v2_conversations", "context_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("user_indicator_configs", "config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("user_indicator_configs", "provenance"): ("text", "text", "NO", "'product_api'::text"),
        ("user_indicator_configs", "source_record_id"): ("bigint", "int8", "YES", None),
        ("user_indicator_configs", "updated_at"): ("timestamp without time zone", "timestamp", "NO", "CURRENT_TIMESTAMP"),
        ("finn_v2_indicator_config_reconciliations", "source_record_ids"): ("jsonb", "jsonb", "NO", None),
        ("finn_v2_indicator_config_reconciliations", "legacy_config_json"): ("jsonb", "jsonb", "NO", "'{}'::jsonb"),
        ("finn_v2_indicator_config_reconciliations", "status"): ("text", "text", "NO", "'asset_scope_required'::text"),
        ("strategies", "canonical_name"): ("character varying", "varchar", "YES", None),
        ("strategies", "symbol"): ("character varying", "varchar", "YES", None),
        ("strategies", "timeframe"): ("character varying", "varchar", "YES", None),
    }

    with pytest.raises(FinnV2SchemaHealthError, match=error_code):
        assert_finn_v2_schema(_Connection(metadata, constraints=constraints, indexes=indexes))
