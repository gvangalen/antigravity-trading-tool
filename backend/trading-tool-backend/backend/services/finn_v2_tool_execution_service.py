from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text

from backend.infrastructure.database import async_session_factory
from backend.infrastructure.models import TradingMarket
from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
from backend.domain.finn_v2_tools import FINN_V2_TOOL_ORDER, ToolExecutionResult
from backend.infrastructure.repositories.finn_v2_evidence_repository import FinnV2EvidenceRepository
from backend.infrastructure.repositories.finn_v2_run_repository import FinnV2RunRepository
from backend.infrastructure.repositories.finn_v2_state_repository import FinnV2StateRepository
from backend.infrastructure.repositories.finn_v2_tool_call_repository import FinnV2ToolCallRepository
from backend.infrastructure.repositories.finn_v2_trace_repository import FinnV2TraceRepository
from backend.infrastructure.repositories.finn_v2_validation_repository import FinnV2ValidationRepository
from backend.schemas.finn_v2_tool_schema import ToolExecutionEnvelope
from backend.schemas.finn_v2_evidence_schema import LinkedStrategyCollectionData, SetupMarketMatchesData
from backend.schemas.finn_v2_orchestrator_schema import ToolPlan
from backend.services.finn_v2_evidence_ingestion_service import FinnV2EvidenceIngestionService
from backend.services.finn_v2_entity_resolution_service import FinnV2EntityResolutionService
from backend.services.finn_v2_evidence_validator_service import FinnV2EvidenceValidatorService
from backend.services.finn_v2_flag_service import FinnV2FlagService
from backend.services.finn_v2_freshness_service import FinnV2FreshnessService
from backend.services.finn_v2_state_assembly_service import FinnV2StateAssemblyService
from backend.services.finn_v2_tool_adapters.asset_tool_adapter import AssetToolAdapter
from backend.services.finn_v2_tool_adapters.bot_tool_adapter import BotToolAdapter
from backend.services.finn_v2_tool_adapters.indicator_tool_adapter import IndicatorToolAdapter
from backend.services.finn_v2_tool_adapters.macro_tool_adapter import MacroToolAdapter
from backend.services.finn_v2_tool_adapters.market_tool_adapter import MarketToolAdapter
from backend.services.finn_v2_tool_adapters.forward_returns_tool_adapter import ForwardReturnsToolAdapter
from backend.services.finn_v2_tool_adapters.portfolio_tool_adapter import PortfolioToolAdapter
from backend.services.finn_v2_tool_adapters.preferences_tool_adapter import PreferencesToolAdapter
from backend.services.finn_v2_tool_adapters.profile_tool_adapter import ProfileToolAdapter
from backend.services.finn_v2_tool_adapters.report_tool_adapter import ReportToolAdapter
from backend.services.finn_v2_tool_adapters.review_tool_adapter import ReviewToolAdapter
from backend.services.finn_v2_tool_adapters.score_tool_adapter import ScoreToolAdapter
from backend.services.finn_v2_tool_adapters.setup_tool_adapter import SetupToolAdapter
from backend.services.finn_v2_tool_adapters.setup_inventory_tool_adapter import SetupInventoryToolAdapter
from backend.services.finn_v2_tool_adapters.strategy_tool_adapter import StrategyToolAdapter
from backend.services.finn_v2_tool_adapters.technical_tool_adapter import TechnicalToolAdapter
from backend.services.finn_v2_tool_adapters.watchlist_tool_adapter import WatchlistToolAdapter
from backend.services.finn_shared_context_service import FinnSharedContextService
from backend.services.finn_v2_tool_redaction_service import FinnV2ToolRedactionService
from backend.services.finn_v2_tool_registry_service import FinnV2ToolRegistryService
from backend.services.platform_metrics import increment_execution_safety_counter, record_latency_sample


logger = logging.getLogger(__name__)


def _selected_report_scope(item: dict | None) -> tuple[dict[str, str], str | None]:
    """Use only the already owner-verified feed item as a dated report target."""
    if not item or item.get("event_type") not in {"daily_report_ready", "periodic_report_ready"}:
        return {}, None
    facts = item.get("evidence") or {}
    report_type = str(facts.get("report_type") or "")
    report_date = str(facts.get("report_date") or "")
    if report_type not in {"daily", "weekly", "monthly", "quarterly"} or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", report_date):
        return {}, None
    pair = str(facts.get("attention_pair") or "").upper()
    asset = pair.split("/", 1)[0] if re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,19}(?:/[A-Z]{2,12})?", pair) else None
    return {"report_type": f"{report_type}_reports", "report_date": report_date}, asset


class FinnV2ToolExecutionService:
    def __init__(self, session: AsyncSession, flag_service: Optional[FinnV2FlagService] = None):
        self.session = session
        # Unit tests can provide a lightweight fake session. Production uses a
        # separate short-lived session for each durable tool-call record.
        self.persistence_session_factory = async_session_factory if isinstance(session, AsyncSession) else None
        self.flags = flag_service or FinnV2FlagService()
        self.registry = FinnV2ToolRegistryService()
        self.redaction = FinnV2ToolRedactionService()
        self.freshness = FinnV2FreshnessService()
        self.resolver = FinnV2EntityResolutionService(session)
        self.runs = FinnV2RunRepository(session)
        self.calls = FinnV2ToolCallRepository(session)
        self.traces = FinnV2TraceRepository(session)
        self.evidence = FinnV2EvidenceIngestionService(session, self.flags)
        self.snapshots = FinnV2StateAssemblyService(session, self.flags)
        self.validator = FinnV2EvidenceValidatorService(session)
        self.evidence_repo = FinnV2EvidenceRepository(session)
        self.state_repo = FinnV2StateRepository(session)
        self.validation_repo = FinnV2ValidationRepository(session)
        self.profile_adapter = ProfileToolAdapter(session)
        self.preferences_adapter = PreferencesToolAdapter(session)
        self.asset_adapter = AssetToolAdapter(session)
        self.indicator_adapter = IndicatorToolAdapter(session)
        self.score_adapter = ScoreToolAdapter(session)
        self.market_adapter = MarketToolAdapter(session)
        self.forward_returns_adapter = ForwardReturnsToolAdapter(session)
        self.macro_adapter = MacroToolAdapter(session)
        self.technical_adapter = TechnicalToolAdapter(session)
        self.setup_adapter = SetupToolAdapter()
        self.setup_inventory_adapter = SetupInventoryToolAdapter()
        self.strategy_adapter = StrategyToolAdapter()
        self.bot_adapter = BotToolAdapter(session)
        self.watchlist_adapter = WatchlistToolAdapter(session)
        self.portfolio_adapter = PortfolioToolAdapter(session)
        self.report_adapter = ReportToolAdapter(session)
        self.review_adapter = ReviewToolAdapter(session)

    async def execute_shadow_tool_chain(self, *, run_id: str, user_id: int) -> List[ToolExecutionResult]:
        if not self.flags.is_tool_shadow_execution_enabled():
            return []
        if not self.flags.is_tool_shadow_canary_user(user_id):
            return []
        # Preserve the legacy shadow chain's 15-read budget when new
        # opt-in analysis sources are introduced.
        shadow_tools = [name for name in FINN_V2_TOOL_ORDER if name not in {
            "read_forward_returns", "read_confirmed_lessons",
        }]
        plan = ToolPlan(
            run_id=run_id,
            interaction_mode="UNAVAILABLE",
            required_domains=[],
            optional_domains=[],
            tool_names=shadow_tools,
            tool_inputs={tool_name: {} for tool_name in shadow_tools},
            max_tool_calls=15,
            read_only=True,
            planning_reasons=["legacy_shadow_chain"],
        )
        results = await self.execute_tool_plan(run_id=run_id, user_id=user_id, tool_plan=plan)
        if self.flags.should_run_block3_shadow(user_id):
            await self._run_state_pipeline(run_id=run_id, user_id=user_id)
        return results

    async def execute_tool_plan(self, *, run_id: str, user_id: int, tool_plan: ToolPlan) -> List[ToolExecutionResult]:
        started = monotonic()
        results: List[ToolExecutionResult] = []
        shared_state: Dict[str, Any] = {}
        for tool_name in tool_plan.tool_names:
            if monotonic() - started > 20.0:
                results.append(
                    ToolExecutionResult(
                        tool_name=tool_name,
                        status="failed",
                        success=False,
                        error_codes=["tool_timeout"],
                    )
                )
                continue
            result = await self.execute_tool(
                run_id=run_id,
                user_id=user_id,
                tool_name=tool_name,
                selector=tool_plan.tool_inputs.get(tool_name, {}),
                shared_state=shared_state,
                timeout_seconds=2.0,
                operation_id=getattr(getattr(tool_plan, "request_plan", None), "operation_id", None),
                operation_contract_version=getattr(getattr(tool_plan, "request_plan", None), "operation_contract_version", None),
            )
            results.append(result)
        return results

    async def run_state_pipeline(self, *, run_id: str, user_id: int) -> Tuple[Optional[object], Optional[object]]:
        return await self._run_state_pipeline(run_id=run_id, user_id=user_id)

    async def execute_tool(
        self,
        *,
        run_id: str,
        user_id: int,
        tool_name: str,
        selector: Dict[str, Any],
        shared_state: Optional[Dict[str, Any]] = None,
        timeout_seconds: float = 2.0,
        operation_id: Optional[str] = None,
        operation_contract_version: Optional[str] = None,
    ) -> ToolExecutionResult:
        if not self.flags.is_tool_registry_enabled():
            return ToolExecutionResult(tool_name=tool_name, status="failed", success=False, error_codes=["tool_feature_disabled"])
        if not self.flags.is_tool_registry_readonly():
            return ToolExecutionResult(tool_name=tool_name, status="failed", success=False, error_codes=["tool_readonly_violation"])
        try:
            self.registry.get_tool(tool_name)
        except KeyError:
            return ToolExecutionResult(tool_name=tool_name, status="failed", success=False, error_codes=["tool_unknown"])

        run = await self.runs.get_by_id_for_user(run_id=run_id, user_id=user_id)
        if run is None:
            return ToolExecutionResult(tool_name=tool_name, status="failed", success=False, error_codes=["tool_run_not_owned"])
        if run.status not in {"collecting", "planned"}:
            return ToolExecutionResult(tool_name=tool_name, status="failed", success=False, error_codes=["tool_run_invalid_state"])
        if self._session_requires_rollback():
            await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=getattr(run, "trace_id", None),
                tool_name=tool_name,
                failure_stage="tool_preflight",
                primary_exception=RuntimeError("tool_session_requires_rollback_before_execution"),
            )

        # A later persistence rollback expires ORM entities. Only immutable data
        # crosses that boundary so cleanup cannot cause a second DB failure.
        run_context = SimpleNamespace(
            id=run.id,
            trace_id=run.trace_id,
            message=str(getattr(run, "message", "") or ""),
            workspace_hints_json=dict(getattr(run, "workspace_hints_json", {}) or {}),
            client_context_json=dict(getattr(run, "client_context_json", {}) or {}),
        )

        selector = self.redaction.redact_selector(selector or {})
        if tool_name in {"read_active_setup", "read_linked_strategies", "read_linked_strategy", "read_linked_bot", "read_bot_status"}:
            selector = await self.resolver.enrich_tool_selector_from_message(
                user_id=user_id,
                selector=selector,
                message=run_context.message,
                prefer_explicit_strategy_parent=tool_name == "read_linked_strategy",
                **({"skip_entities": frozenset({"strategy"})}
                   if tool_name in {"read_active_setup", "read_linked_strategies"} else {}),
            )
        selector = self._with_workspace_setup_reference(
            selector=selector,
            tool_name=tool_name,
            run=run_context,
        )
        if shared_state is not None:
            self._reset_relation_cache_for_selector(selector, shared_state)
        # Resolver enrichment may query owner-scoped entities and therefore
        # opens a new transaction after the run preflight. Release that final
        # read transaction immediately before the short-lived durable tool-call
        # session. Interactive workers intentionally use a single-connection
        # pool, so doing this any earlier lets enrichment reacquire the only
        # connection and deadlocks tool-call persistence behind itself.
        await self._release_primary_connection()
        tool_call = None
        tool_call_id = None
        if self.flags.is_tool_call_logging_enabled():
            tool_call, tool_call_id = await self._create_tool_call(
                run_id=run_context.id,
                user_id=user_id,
                trace_id=run_context.trace_id,
                tool_name=tool_name,
                selector=selector,
                operation_id=operation_id,
                operation_contract_version=operation_contract_version,
            )
        if tool_call_id is not None:
            result_tool_call_id = tool_call_id
        else:
            result_tool_call_id = None

        started = monotonic()
        session_rolled_back = False
        try:
            payload = await asyncio.wait_for(
                self._dispatch_tool(
                    tool_name=tool_name,
                    user_id=user_id,
                    selector=selector,
                    run=run_context,
                    shared_state=shared_state if shared_state is not None else {},
                ),
                timeout=timeout_seconds,
            )
            as_of = payload.get("as_of")
            freshness_status = payload.get("freshness_status") or self.freshness.freshness_for(tool_name, as_of)
            result_summary = self.redaction.redact_result_summary(payload.get("summary") or {})
            result = ToolExecutionResult(
                tool_name=tool_name,
                status="completed",
                success=True,
                result=payload.get("data"),
                result_summary=result_summary,
                selector=selector,
                resolution_source=payload.get("resolution_source"),
                freshness_status=freshness_status,
                as_of=as_of,
                source=payload.get("source", "internal"),
                schema_name=payload.get("schema_name"),
                availability="stale" if freshness_status == "stale" else "available",
                entity_type=payload.get("entity_type"),
                entity_id=payload.get("entity_id"),
                asset=payload.get("asset"),
            )
        except asyncio.TimeoutError:
            # wait_for cancels the adapter while it may be using this session.
            # Roll back before any completion or evidence persistence reuses it.
            session_rolled_back = await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=run_context.trace_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                failure_stage="tool_timeout",
                primary_exception=asyncio.TimeoutError("tool_timeout"),
            )
            result = ToolExecutionResult(
                tool_name=tool_name,
                status="failed",
                success=False,
                selector=selector,
                error_codes=["tool_timeout"],
                schema_name=tool_name,
                availability="unavailable",
            )
        except LookupError as exc:
            code = str(exc)
            result = ToolExecutionResult(
                tool_name=tool_name,
                status="failed",
                success=False,
                selector=selector,
                error_codes=[code],
                schema_name=tool_name,
                availability="ambiguous" if code.endswith("_ambiguous") else "unavailable",
            )
        except Exception as exc:
            session_rolled_back = await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=run_context.trace_id,
                tool_name=tool_name,
                failure_stage="tool_execution",
                primary_exception=exc,
            )
            logger.exception("FINN V2 tool execution failed", extra={"tool_name": tool_name, "run_id": run_id})
            result = ToolExecutionResult(
                tool_name=tool_name,
                status="failed",
                success=False,
                selector=selector,
                error_codes=["tool_internal_error"],
                schema_name=tool_name,
                availability="unavailable",
            )

        persisted_tool_call = None
        if tool_call is not None:
            # Read adapters use the primary session. Their result is already a
            # plain payload, so commit and release that connection before the
            # durable completion session acquires the pool's only slot.
            await self._release_primary_connection()
            if not session_rolled_back and self._session_requires_rollback():
                session_rolled_back = await self._rollback_failed_session(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=run_context.trace_id,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    failure_stage="tool_call_pre_complete",
                    primary_exception=RuntimeError("tool_session_requires_rollback_before_completion"),
                )
            if session_rolled_back:
                logger.warning(
                    "FINN V2 skipped tool-call completion after session rollback",
                    extra={
                        "trace_id": run_context.trace_id,
                        "run_id": run_id,
                        "user_id": user_id,
                        "tool_name": tool_name,
                        "tool_call_id": tool_call_id,
                        "failure_stage": "tool_call_complete_skipped",
                    },
                )
            else:
                duration_ms = int((monotonic() - started) * 1000)
                persisted_tool_call, completion_rolled_back = await self._complete_tool_call(
                    tool_call=tool_call,
                    tool_call_id=tool_call_id,
                    result=result,
                    duration_ms=max(duration_ms, 0),
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=run_context.trace_id,
                )
                session_rolled_back = session_rolled_back or completion_rolled_back
                result.tool_call_id = tool_call_id
                if persisted_tool_call is not None and tool_call_id is None:
                    result.tool_call_id = getattr(persisted_tool_call, "id", result.tool_call_id)
        record_latency_sample("finn_v2_tool_execution_duration_ms", int((monotonic() - started) * 1000))
        result.operation_id = operation_id
        result.operation_contract_version = operation_contract_version
        if (
            self.flags.should_run_block3_shadow(user_id)
            and tool_call is not None
            and persisted_tool_call is not None
            and not session_rolled_back
            and result.tool_call_id is not None
        ):
            await self._ingest_evidence(run_id=run_id, user_id=user_id, trace_id=run_context.trace_id, result=result)
        return result

    async def _release_primary_connection(self) -> None:
        if self.persistence_session_factory is not None and self.session.in_transaction():
            await self.session.commit()

    async def _create_tool_call(
        self,
        *,
        run_id: str,
        user_id: int,
        trace_id: str,
        tool_name: str,
        selector: Dict[str, Any],
        operation_id: Optional[str] = None,
        operation_contract_version: Optional[str] = None,
    ):
        tool_call = None
        tool_call_id = None
        try:
            if self.persistence_session_factory is not None:
                async with self.persistence_session_factory() as persistence_session:
                    calls = FinnV2ToolCallRepository(persistence_session)
                    row = await calls.create(
                        run_id=run_id,
                        user_id=user_id,
                        trace_id=trace_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        operation_contract_version=operation_contract_version,
                        status="requested",
                        selector_json=selector,
                        error_codes_json=[],
                    )
                    await calls.update(row, status="executing")
                    await persistence_session.commit()
                    tool_call_id = row.id
                return SimpleNamespace(id=tool_call_id), tool_call_id
            tool_call = await self.calls.create(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=tool_name,
                operation_id=operation_id,
                operation_contract_version=operation_contract_version,
                status="requested",
                selector_json=selector,
                error_codes_json=[],
            )
            tool_call_id = getattr(tool_call, "id", None)
            await self.calls.update(tool_call, status="executing")
            return tool_call, tool_call_id
        except Exception as primary_exc:
            await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                failure_stage="tool_call_create",
                primary_exception=primary_exc,
            )
            self._log_tool_transaction_exception(
                message="FINN V2 tool-call persistence failed before execution",
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                failure_stage="tool_call_create",
                primary_exception=primary_exc,
            )
            return None, tool_call_id

    async def _complete_tool_call(
        self,
        *,
        tool_call,
        tool_call_id: Optional[int],
        result: ToolExecutionResult,
        duration_ms: int,
        run_id: str,
        user_id: int,
        trace_id: str,
    ) -> Tuple[Optional[object], bool]:
        try:
            if self.persistence_session_factory is not None:
                if tool_call_id is None:
                    raise ValueError("tool_call_id_missing")
                async with self.persistence_session_factory() as persistence_session:
                    calls = FinnV2ToolCallRepository(persistence_session)
                    row = await calls.get_by_id(tool_call_id)
                    if row is None:
                        raise LookupError("tool_call_not_found")
                    await calls.update(
                        row,
                        status=result.status,
                        success=result.success,
                        resolution_source=result.resolution_source,
                        freshness_status=result.freshness_status,
                        result_summary_json=result.result_summary,
                        error_codes_json=result.error_codes,
                        completed_at=datetime.now(timezone.utc),
                        duration_ms=duration_ms,
                    )
                    await persistence_session.commit()
                return SimpleNamespace(id=tool_call_id), False
            await self.calls.update(
                tool_call,
                status=result.status,
                success=result.success,
                resolution_source=result.resolution_source,
                freshness_status=result.freshness_status,
                result_summary_json=result.result_summary,
                error_codes_json=result.error_codes,
                completed_at=datetime.now(timezone.utc),
                duration_ms=duration_ms,
            )
            return tool_call, False
        except Exception as cleanup_exc:
            rolled_back = await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=result.tool_name,
                tool_call_id=tool_call_id,
                failure_stage="tool_call_complete",
                primary_exception=cleanup_exc,
            )
            self._log_tool_transaction_exception(
                message="FINN V2 tool-call persistence failed after execution",
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=result.tool_name,
                tool_call_id=tool_call_id,
                failure_stage="tool_call_complete",
                cleanup_exception=cleanup_exc,
            )
            return None, rolled_back

    async def apply_retention(self) -> Dict[str, int]:
        if not hasattr(self.calls, "redact_results_older_than") or not hasattr(self.calls, "delete_metadata_older_than"):
            return {
                "tool_results_redacted": 0,
                "tool_metadata_deleted": 0,
                "evidence_payloads_redacted": 0,
                "state_payloads_redacted": 0,
                "validation_payloads_redacted": 0,
            }
        now = datetime.now(timezone.utc)
        result_retention_days = self.flags.tool_result_retention_days()
        metadata_retention_days = self.flags.tool_metadata_retention_days()
        try:
            redacted = await self.calls.redact_results_older_than(now - timedelta(days=result_retention_days))
            deleted = await self.calls.delete_metadata_older_than(now - timedelta(days=metadata_retention_days))
            evidence_redacted = await self.evidence_repo.redact_payloads_older_than(now - timedelta(days=self.flags.evidence_payload_retention_days()))
            state_redacted = await self.state_repo.redact_payloads_older_than(now - timedelta(days=self.flags.state_payload_retention_days()))
            validation_redacted = await self.validation_repo.redact_payloads_older_than(now - timedelta(days=self.flags.validation_payload_retention_days()))
        except AttributeError:
            return {
                "tool_results_redacted": 0,
                "tool_metadata_deleted": 0,
                "evidence_payloads_redacted": 0,
                "state_payloads_redacted": 0,
                "validation_payloads_redacted": 0,
            }
        return {
            "tool_results_redacted": redacted,
            "tool_metadata_deleted": deleted,
            "evidence_payloads_redacted": evidence_redacted,
            "state_payloads_redacted": state_redacted,
            "validation_payloads_redacted": validation_redacted,
        }

    async def _dispatch_tool(self, *, tool_name: str, user_id: int, selector: Dict[str, Any], run, shared_state: Dict[str, Any]) -> Dict[str, Any]:
        workspace_hints = getattr(run, "workspace_hints_json", {}) or {}
        client_context = getattr(run, "client_context_json", {}) or {}

        if tool_name == "read_profile":
            return await self.profile_adapter.execute(user_id=user_id)
        if tool_name == "read_user_preferences":
            return await self.preferences_adapter.execute(user_id=user_id)
        if tool_name == "read_active_asset":
            resolved = await self.resolver.resolve_asset(user_id=user_id, selector=selector, workspace_hints=workspace_hints, client_context=client_context)
            shared_state.update(resolved)
            try:
                scope = await self._resolve_read_market_scope(user_id=user_id, asset=resolved["asset"], selector=selector, run=run, shared_state=shared_state)
            except LookupError as exc:
                if str(exc) not in {
                    "market_pair_ambiguous", "market_quote_not_supported", "market_pair_not_supported",
                }:
                    raise
                # The base asset is still verified. A pair-specific price or
                # score read remains unavailable until the owner chooses one.
                scope = {"market_id": None, "quote_currency": None}
            return await self.asset_adapter.execute(**resolved, **scope)
        if tool_name == "read_indicator_configuration":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            scope = await self._resolve_read_market_scope(user_id=user_id, asset=asset_state["asset"], selector=selector, run=run, shared_state=shared_state)
            return await self.indicator_adapter.execute(user_id=user_id, asset=asset_state["asset"], **scope)
        if tool_name == "read_asset_scores":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            scope = await self._resolve_read_market_scope(user_id=user_id, asset=asset_state["asset"], selector=selector, run=run, shared_state=shared_state)
            return await self.score_adapter.execute(user_id=user_id, asset=asset_state["asset"], **scope)
        if tool_name == "read_setup_market_matches":
            context_service = FinnSharedContextService(self.session)
            requested_asset = (selector.get("asset") if isinstance(selector, dict) else None) or shared_state.get("asset")
            exact_target = bool(
                selector.get("setup_id") or selector.get("setup_name")
                or selector.get("quote_currency")
                or (isinstance(requested_asset, str) and "/" in requested_asset)
            )
            if exact_target:
                asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
                scope = await self._resolve_read_market_scope(user_id=user_id, asset=asset_state["asset"], selector=selector, run=run, shared_state=shared_state)
                assessment = await context_service.benchmark_for_asset(
                    user_id, asset_state["asset"],
                    **({"market_id": scope["market_id"]} if scope["market_id"] is not None else {}))
            else:
                # An asset name can have several independently scored markets.
                # A workspace hint (for example BTC/USDT) must not turn a
                # question about BTC plans into that one pair's score.
                assessment = await context_service.matches.for_all_assets(user_id)
                scope = {"market_id": None, "quote_currency": None}
                if requested_asset:
                    asset = str(requested_asset).upper().split("/", 1)[0]
                    assessment = {**assessment, "symbol": asset, "matches": [
                        match for match in assessment["matches"]
                        if str(match.get("symbol") or "").upper() == asset
                    ]}
            selected_setup_id = (
                self.resolver._coerce_int(selector.get("setup_id"))
                if selector.get("setup_id") is not None else None
            )
            if selected_setup_id:
                selected_matches = [
                    match for match in assessment["matches"]
                    if self.resolver._coerce_int(match.get("setup_id")) == selected_setup_id
                ]
                if len(selected_matches) != 1:
                    raise LookupError("setup_not_resolved")
                assessment = {**assessment, "matches": selected_matches}
            payload = SetupMarketMatchesData(
                **{**assessment, "market_id": scope["market_id"]},
                quote_currency=scope["quote_currency"],
                pair=(f"{assessment['symbol']}/{scope['quote_currency']}"
                      if scope["market_id"] is not None else None))
            return {
                "data": payload,
                "summary": {"title": "setup_market_matches", "symbol": assessment["symbol"],
                            "count": len(assessment["matches"])},
                "as_of": assessment["as_of"],
                "resolution_source": "owner_setup_market_match",
                "source": "daily_scores_and_source_indicators",
                "schema_name": "SetupMarketMatchesData",
                "entity_type": "setup_collection",
                "entity_id": None,
                "asset": assessment["symbol"],
            }
        if tool_name == "read_market_snapshot":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            scope = await self._resolve_read_market_scope(user_id=user_id, asset=asset_state["asset"], selector=selector, run=run, shared_state=shared_state)
            return await self.market_adapter.execute(asset=asset_state["asset"], user_id=user_id, **scope)
        if tool_name == "read_forward_returns":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            return await self.forward_returns_adapter.execute(asset=asset_state["asset"])
        if tool_name == "read_macro_snapshot":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            return await self.macro_adapter.execute(user_id=user_id, asset=asset_state["asset"])
        if tool_name == "read_technical_snapshot":
            asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            scope = await self._resolve_read_market_scope(user_id=user_id, asset=asset_state["asset"], selector=selector, run=run, shared_state=shared_state)
            return await self.technical_adapter.execute(user_id=user_id, asset=asset_state["asset"], **scope)
        if tool_name == "read_active_setup":
            # A newly persisted setup is still a valid owner-scoped read even
            # when the user has not selected a workspace asset yet. An
            # explicitly selected asset remains a resolver filter.
            explicit_asset = str(selector.get("asset") or "").strip().upper() or None
            resolved = await self.resolver.resolve_setup(user_id=user_id, selector=selector, asset=explicit_asset)
            shared_state.update(resolved)
            if explicit_asset:
                shared_state["asset"] = explicit_asset
            elif resolved.get("setup", {}).get("symbol"):
                shared_state["asset"] = str(resolved["setup"]["symbol"]).upper()
            return await self.setup_adapter.execute(**resolved)
        if tool_name == "read_saved_setup_inventory":
            # Inventory ownership and completeness come from one repository
            # query. Workspace hints and active-setup selection do not apply.
            asset_filter = str(selector.get("asset") or "").strip().upper() or None
            if asset_filter and "/" in asset_filter:
                # Setups store the base symbol. A valid crypto pair selects
                # every setup for that asset; consumers then check the exact
                # market/quote on each returned owner-bound row.
                base, quote = asset_filter.split("/", 1)
                catalog_asset = DEFAULT_ASSET_CATALOG.get(base) or {}
                if (catalog_asset.get("asset_class") != "crypto"
                        or quote not in {"EUR", "USDT"}):
                    raise LookupError("market_quote_not_supported")
                asset_filter = base
            timeframe_filter = str(selector.get("timeframe") or "").strip().upper() or None
            rows = [dict(row) for row in await self.resolver.setups.get_user_setups(user_id)]
            complete = len(rows) < 200  # repository caps this read at 200
            reference_ids = selector.get("setup_ids")
            if isinstance(reference_ids, list) and all(
                isinstance(value, int) and value > 0 for value in reference_ids
            ):
                requested_ids = set(reference_ids)
                rows = [row for row in rows if (row.get("setup_id") or row.get("id")) in requested_ids]
            if asset_filter:
                rows = [row for row in rows if str(row.get("symbol") or "").upper() == asset_filter]
            if timeframe_filter:
                rows = [row for row in rows if str(row.get("timeframe") or "").upper() == timeframe_filter]
            # One owner-scoped collection includes relationships for every
            # returned setup. A broad comparison can then answer from one
            # typed read instead of depending on a second model tool choice.
            setup_ids = {row.get("setup_id") or row.get("id") for row in rows}
            strategies = [
                row for row in await self.resolver.strategies.query_strategies(user_id, {})
                if row.get("user_id") == user_id and row.get("setup_id") in setup_ids
            ] if setup_ids else []
            strategy_ids = {row.get("strategy_id") or row.get("id") for row in strategies}
            bots = [
                row for row in await self.resolver.bots.get_bot_configs(user_id)
                if row.get("strategy_id") in strategy_ids
            ] if strategy_ids else []
            return await self.setup_inventory_adapter.execute(
                setups=rows, asset_filter=asset_filter,
                timeframe_filter=timeframe_filter, strategies=strategies,
                bots=bots, complete=complete,
            )
        if tool_name == "read_linked_strategy":
            setup_state = await self._ensure_setup(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            resolved = await self.resolver.resolve_strategy(user_id=user_id, selector=selector, setup=setup_state["setup"])
            shared_state.update(resolved)
            return await self.strategy_adapter.execute(**resolved)
        if tool_name == "read_linked_strategies":
            setup_state = await self._ensure_setup(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            setup = setup_state["setup"]
            setup_id = int(setup.get("setup_id") or setup["id"])
            rows = [
                row for row in await self.resolver.strategies.query_strategies(user_id, {"setup_id": setup_id})
                if row.get("setup_id") == setup_id and row.get("user_id") == user_id
            ]
            strategies = [
                (await self.strategy_adapter.execute(strategy=row, resolution_source="setup_collection"))["data"]
                for row in rows
            ]
            return {
                "data": LinkedStrategyCollectionData(
                    setup_id=setup_id, setup_name=setup.get("name"),
                    strategies=strategies, strategy_count=len(strategies), complete=True,
                ),
                "summary": {"title": "linked_strategies", "setup_id": setup_id, "strategy_count": len(strategies)},
                "as_of": None,
                "resolution_source": setup_state.get("resolution_source"),
                "source": "strategies",
                "schema_name": "LinkedStrategyCollectionData",
                "entity_type": "setup",
                "entity_id": str(setup_id),
                "asset": setup.get("symbol"),
            }
        if tool_name == "read_linked_bot":
            strategy_state = await self._ensure_strategy(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            resolved = await self.resolver.resolve_bot(user_id=user_id, selector=selector, strategy=strategy_state["strategy"])
            shared_state.update(resolved)
            return await self.bot_adapter.execute_linked_bot(**resolved)
        if tool_name == "read_bot_status":
            bot_state = await self._ensure_bot(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
            return await self.bot_adapter.execute_status(bot=bot_state["bot"], user_id=user_id)
        if tool_name == "read_watchlist":
            # A collection read is owner-scoped and does not need an active
            # asset. Resolve only an explicitly selected target for the
            # separate contains_target_asset fact.
            target = None
            if selector.get("asset"):
                asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
                target = asset_state["asset"]
            return await self.watchlist_adapter.execute(user_id=user_id, asset=target)
        if tool_name == "read_portfolio":
            # ``asset`` is an optional slot on the resolved portfolio
            # contract. It originates from the persisted contract-derived
            # selector view, never a client-supplied user identity.
            return await self.portfolio_adapter.execute(
                user_id=user_id, asset=selector.get("asset"),
                environment=selector.get("environment"),
            )
        if tool_name == "read_latest_report":
            feed_context = getattr(run, "client_context_json", {}) or {}
            feed_item_id = str(feed_context.get("feed_item_id") or "").strip()
            selected_asset = None
            if feed_item_id and feed_context.get("feed_draft_edited") is not True:
                from backend.services.finn_coach_feed_service import FinnCoachFeedService
                selected = await FinnCoachFeedService(self.session).detail(
                    user_id=user_id, item_id=feed_item_id,
                )
                selected_scope, selected_asset = _selected_report_scope(selected)
                selector = {**selector, **selected_scope}
            if selected_asset is None:
                asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
                selected_asset = asset_state["asset"]
            return await self.report_adapter.execute(user_id=user_id, asset=selected_asset, selector=selector)
        if tool_name == "read_review_history":
            message = str(getattr(run, "message", "") or "")
            message_review_id = self.review_adapter.requested_review_id(message)
            asks_weekly_reflection = any(
                not re.match(r"\s*#\s*\d", message[subject.end():])
                for subject in ReviewToolAdapter.positive_week_subjects(message)
            )
            feed_context = getattr(run, "client_context_json", {}) or {}
            selected_week = None
            if feed_context.get("page") == "/report":
                try:
                    candidate = date.fromisoformat(str(feed_context.get("reflection_week") or ""))
                    if candidate.weekday() == 0:
                        selected_week = candidate
                except ValueError:
                    pass
            invalid_requested_week = False
            try:
                requested_week_start = self.review_adapter.requested_week_start(
                    message, reference_year=selected_week.year if selected_week else None)
            except ValueError:
                requested_week_start = None
                invalid_requested_week = True
            verified_review_id = selector.get("_verified_review_id")
            if asks_weekly_reflection and not invalid_requested_week and requested_week_start is None:
                requested_week_start = selected_week
            feed_item_id = str(feed_context.get("feed_item_id") or "").strip()
            if not feed_item_id and getattr(run, "conversation_id", None):
                from backend.infrastructure.repositories.finn_v2_conversation_repository import FinnV2ConversationRepository
                saved_context = await FinnV2ConversationRepository(self.session).get_context(
                    conversation_id=run.conversation_id, user_id=user_id,
                )
                selected_event = saved_context.get("feed_event") or {}
                if isinstance(selected_event, dict) and selected_event.get("read_only_context") is True:
                    feed_item_id = str(selected_event.get("item_id") or "").strip()
            selected_decision_id = None
            selected_feed_snapshot = None
            if feed_item_id:
                from backend.services.finn_coach_feed_service import FinnCoachFeedService
                feed_item = await FinnCoachFeedService(self.session).detail(
                    user_id=user_id, item_id=feed_item_id,
                )
                if feed_item and feed_item.get("event_type") == "bot_decision":
                    raw_id = (feed_item.get("evidence") or {}).get("decision_id")
                    if str(raw_id).isdigit() and 0 < int(raw_id) <= 999999999999:
                        selected_decision_id = int(raw_id)
                        selected_feed_snapshot = feed_item
            return await self.review_adapter.execute(
                user_id=user_id, asset=selector.get("asset"), selector=selector,
                selected_feed_decision_id=selected_decision_id,
                selected_feed_snapshot=selected_feed_snapshot,
                include_weekly_reflection=asks_weekly_reflection and not invalid_requested_week,
                requested_week_start=requested_week_start,
                invalid_requested_week=invalid_requested_week,
                review_id=message_review_id or (
                    verified_review_id if type(verified_review_id) is int and verified_review_id > 0 else None
                ),
            )
        if tool_name == "read_confirmed_lessons":
            return await self.review_adapter.confirmed_lessons(
                user_id=user_id, asset=selector.get("asset"),
                pair=selector.get("pair"),
            )
        raise LookupError("tool_unknown")

    @staticmethod
    def _with_workspace_setup_reference(*, selector: Dict[str, Any], tool_name: str, run) -> Dict[str, Any]:
        """Carry a selected setup through a read graph without overriding intent.

        The browser sends the active setup as trusted, user-scoped workspace
        context.  The structured selector intentionally remains responsible
        for operation selection, but it need not repeat that opaque identifier
        in every natural-language read.  Entity resolution still verifies
        ownership before using the value.
        """
        relation_tools = {
            "read_active_asset",
            "read_active_setup",
            "read_linked_strategy",
            "read_linked_bot",
            "read_bot_status",
        }
        if tool_name not in relation_tools:
            return selector
        if selector.get("setup_collection_requested"):
            # A collection contract is already the authoritative target. A
            # workspace singleton would collapse that collection and make the
            # executed evidence disagree with the persisted runtime contract.
            return selector
        if any(selector.get(field) is not None for field in ("setup_id", "strategy_id", "bot_id")):
            # An owner-scoped relation is more specific than the browser's
            # possibly stale workspace asset. Derive the canonical symbol
            # from that relation instead of mixing contexts across assets.
            selector = dict(selector)
            selector.pop("asset", None)
        if tool_name == "read_active_asset":
            return selector
        if selector.get("setup_id") is not None:
            return selector
        if any(
            selector.get(field) is not None
            for field in ("strategy_id", "strategy_name", "bot_id", "bot_name", "setup_name")
        ):
            # The explicit child identifies its owner-scoped parent setup.
            # A stale workspace setup must never outrank that relation.
            return selector

        # The bot selected in Automation is the most specific page context.
        # Its stored links identify both strategy and setup without guessing
        # among other plans for the same asset.
        for context in (
            getattr(run, "workspace_hints_json", {}) or {},
            getattr(run, "client_context_json", {}) or {},
        ):
            try:
                bot_id = int(context.get("bot_id"))
            except (TypeError, ValueError):
                continue
            if bot_id > 0:
                enriched = dict(selector)
                enriched["bot_id"] = bot_id
                return enriched

        for context in (
            getattr(run, "workspace_hints_json", {}) or {},
            getattr(run, "client_context_json", {}) or {},
        ):
            value = context.get("setup_id")
            try:
                setup_id = int(value)
            except (TypeError, ValueError):
                continue
            if setup_id > 0:
                enriched = dict(selector)
                enriched["setup_id"] = setup_id
                return enriched
        return selector

    @staticmethod
    def _reset_relation_cache_for_selector(selector: Dict[str, Any], shared_state: Dict[str, Any]) -> None:
        """Never reuse an earlier plan graph for a different owner-scoped selector."""
        identity = tuple(str(selector.get(key) or "").strip().casefold() for key in (
            "asset", "setup_id", "setup_name", "strategy_id", "strategy_name", "bot_id", "bot_name",
        ))
        if not any(identity) and "_relation_selector_identity" not in shared_state:
            return
        if shared_state.get("_relation_selector_identity") == identity:
            return
        for key in ("asset", "setup", "strategy", "bot", "setups", "resolution_source"):
            shared_state.pop(key, None)
        shared_state["_relation_selector_identity"] = identity

    async def _ensure_asset(self, *, user_id: int, selector: Dict[str, Any], run, shared_state: Dict[str, Any]) -> Dict[str, Any]:
        if "asset" in shared_state:
            return {"asset": shared_state["asset"], "resolution_source": shared_state.get("resolution_source")}
        resolved = await self.resolver.resolve_asset(
            user_id=user_id,
            selector=selector,
            workspace_hints=getattr(run, "workspace_hints_json", {}) or {},
            client_context=getattr(run, "client_context_json", {}) or {},
        )
        shared_state.update(resolved)
        return resolved

    async def _resolve_read_market_scope(self, *, user_id: int, asset: str,
                                         selector: Dict[str, Any], run,
                                         shared_state: Dict[str, Any]) -> Dict[str, Any]:
        """Bind factual reads to one owner-selected pair, never a base-asset substitute."""
        asset = str(asset or "").upper()
        requested_asset = str(selector.get("asset") or "").upper()
        pair_quote = requested_asset.split("/", 1)[1] if "/" in requested_asset else None
        hints = dict(getattr(run, "workspace_hints_json", {}) or {})
        context = dict(getattr(run, "client_context_json", {}) or {})
        hinted_asset = str(hints.get("symbol") or context.get("symbol") or "").upper()
        hinted_quote = (hints.get("quote_currency") or context.get("quote_currency")) \
            if hinted_asset == asset and (not requested_asset or requested_asset.split("/", 1)[0] == asset) else None
        requested_quote = str(selector.get("quote_currency") or pair_quote or "").upper() or None
        catalog_asset = DEFAULT_ASSET_CATALOG.get(asset) or {}
        stock_source_quote = (str(catalog_asset.get("quote_currency") or "").upper()
                              if catalog_asset.get("asset_class") in {"stock", "etf"} else None)
        if requested_quote and requested_quote not in {"EUR", "USDT", stock_source_quote}:
            raise LookupError("market_quote_not_supported")

        selected_setup = shared_state.get("setup")
        if selected_setup is None and (selector.get("setup_id") or selector.get("setup_name")):
            selected_setup = (await self.resolver.resolve_setup(
                user_id=user_id, selector=selector, asset=asset))["setup"]
        if selected_setup is None and selector.get("strategy_id"):
            strategy = await self.resolver.strategies.get_raw_strategy_with_setup(
                int(selector["strategy_id"]), user_id)
            if strategy:
                selected_setup = await self.resolver.setups.get_setup_by_id(
                    int(strategy["setup_id"]), user_id)
        if selected_setup is None and selector.get("bot_id"):
            bot = await self.resolver.bots.get_bot_config(user_id, int(selector["bot_id"]))
            if bot and bot.get("setup_id"):
                selected_setup = await self.resolver.setups.get_setup_by_id(
                    int(bot["setup_id"]), user_id)
        if selected_setup is not None:
            if str(selected_setup.get("symbol") or "").upper() != asset:
                raise LookupError("market_asset_mismatch")
            market_id = selected_setup.get("market_id")
            quote = str(selected_setup.get("quote_currency") or "").upper() or None
            if stock_source_quote and market_id is None:
                if ((quote and quote != stock_source_quote)
                        or (hinted_quote and str(hinted_quote).upper() != stock_source_quote)):
                    raise LookupError("market_quote_mismatch")
                quote = stock_source_quote
            if requested_quote and quote != requested_quote:
                raise LookupError("market_quote_mismatch")
            return {"market_id": int(market_id) if market_id is not None else None,
                    "quote_currency": quote}

        explicit_quote = requested_quote or str(hinted_quote or "").upper() or None
        if stock_source_quote and explicit_quote:
            # A security's USD source unit is not a Binance trading pair.
            # Keep the expected unit for the adapter to verify against the
            # provider-dated base quote instead of looking up a market ID.
            if explicit_quote != stock_source_quote:
                raise LookupError("market_quote_not_supported")
            return {"market_id": None, "quote_currency": explicit_quote}
        if explicit_quote and explicit_quote not in {"EUR", "USDT"}:
            raise LookupError("market_quote_not_supported")
        if explicit_quote:
            result = await self.session.execute(select(TradingMarket).where(
                TradingMarket.asset_symbol == asset,
                TradingMarket.quote_currency == explicit_quote,
                TradingMarket.venue == "BINANCE",
                TradingMarket.is_active.is_(True),
            ).limit(1))
            market = result.scalars().first()
            if market is None:
                raise LookupError("market_pair_not_supported")
            return {"market_id": int(market.id), "quote_currency": explicit_quote}

        # A base symbol alone is insufficient when this owner has evidence for
        # more than one saved market. Include configured indicators as well as
        # setups, because a pair can be analysed before its first plan exists.
        scopes = {row.get("market_id") for row in
                  await self.resolver.setups.get_all_setups(user_id)
                  if str(row.get("symbol") or "").upper() == asset}
        result = await self.session.execute(text("""
            SELECT DISTINCT market_id FROM user_indicator_configs
            WHERE user_id=:user_id AND symbol=:asset AND enabled=TRUE
        """), {"user_id": user_id, "asset": asset})
        scopes.update(row[0] for row in result.fetchall())
        if len(scopes) > 1:
            raise LookupError("market_pair_ambiguous")
        market_id = next(iter(scopes)) if scopes else None
        if market_id is None:
            return {"market_id": None, "quote_currency": None}
        result = await self.session.execute(select(TradingMarket).where(
            TradingMarket.id == int(market_id), TradingMarket.is_active.is_(True)).limit(1))
        market = result.scalars().first()
        if market is None or str(market.asset_symbol or "").upper() != asset:
            raise LookupError("market_pair_not_supported")
        return {"market_id": int(market_id), "quote_currency": str(market.quote_currency).upper()}

    async def _ensure_setup(self, *, user_id: int, selector: Dict[str, Any], run, shared_state: Dict[str, Any]) -> Dict[str, Any]:
        if "setup" in shared_state:
            return {"setup": shared_state["setup"], "resolution_source": shared_state.get("resolution_source")}
        asset_state = await self._ensure_asset(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
        resolved = await self.resolver.resolve_setup(user_id=user_id, selector=selector, asset=asset_state["asset"])
        shared_state.update(resolved)
        return resolved

    async def _ensure_strategy(self, *, user_id: int, selector: Dict[str, Any], run, shared_state: Dict[str, Any]) -> Dict[str, Any]:
        if "strategy" in shared_state:
            return {"strategy": shared_state["strategy"], "resolution_source": shared_state.get("resolution_source")}
        setup_state = await self._ensure_setup(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
        resolved = await self.resolver.resolve_strategy(user_id=user_id, selector=selector, setup=setup_state["setup"])
        shared_state.update(resolved)
        return resolved

    async def _ensure_bot(self, *, user_id: int, selector: Dict[str, Any], run, shared_state: Dict[str, Any]) -> Dict[str, Any]:
        if "bot" in shared_state:
            return {"bot": shared_state["bot"], "resolution_source": shared_state.get("resolution_source")}
        strategy_state = await self._ensure_strategy(user_id=user_id, selector=selector, run=run, shared_state=shared_state)
        resolved = await self.resolver.resolve_bot(user_id=user_id, selector=selector, strategy=strategy_state["strategy"])
        shared_state.update(resolved)
        return resolved

    async def _ingest_evidence(self, *, run_id: str, user_id: int, trace_id: str, result: ToolExecutionResult) -> None:
        started = monotonic()
        if self._session_requires_rollback():
            await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=result.tool_name,
                tool_call_id=result.tool_call_id,
                failure_stage="evidence_ingestion_preflight",
                primary_exception=RuntimeError("evidence_ingestion_session_requires_rollback"),
            )
            logger.warning(
                "FINN V2 skipped evidence ingestion on poisoned session",
                extra={
                    "trace_id": trace_id,
                    "run_id": run_id,
                    "user_id": user_id,
                    "tool_name": result.tool_name,
                    "tool_call_id": result.tool_call_id,
                    "failure_stage": "evidence_ingestion_preflight",
                },
            )
            return
        await self._append_trace(
            run_id=run_id,
            user_id=user_id,
            trace_id=trace_id,
            event_type="evidence_ingestion_started",
            payload_json={"run_id": run_id, "user_id": user_id, "tool_call_id": result.tool_call_id, "tool_name": result.tool_name},
        )
        try:
            envelope = ToolExecutionEnvelope(
                tool_name=result.tool_name,
                status=result.status,
                success=result.success,
                selector=result.selector,
                result=result.result,
                result_summary=result.result_summary,
                resolution_source=result.resolution_source,
                freshness_status=result.freshness_status,
                error_codes=result.error_codes,
                source=result.source,
                schema_name=result.schema_name,
                schema_version=result.schema_version,
                availability=result.availability,
                entity_type=result.entity_type,
                entity_id=result.entity_id,
                asset=result.asset,
                tool_call_id=result.tool_call_id,
                information_scope=result.information_scope,
                operation_id=getattr(result, "operation_id", None),
                operation_contract_version=getattr(result, "operation_contract_version", None),
            )
            artifact = await self.evidence.ingest_tool_result(
                user_id=user_id,
                run_id=run_id,
                trace_id=trace_id,
                tool_call_id=int(result.tool_call_id or 0),
                result=envelope,
            )
            result.artifact_id = artifact.artifact_id
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="evidence_ingestion_completed",
                payload_json={
                    "run_id": run_id,
                    "user_id": user_id,
                    "tool_call_id": result.tool_call_id,
                    "tool_name": result.tool_name,
                    "artifact_id": artifact.artifact_id,
                    "duration_ms": int((monotonic() - started) * 1000),
                },
            )
            increment_execution_safety_counter(f"finn_v2_evidence_artifacts_total:{result.tool_name}:{artifact.availability}")
        except Exception as exc:
            if str(exc) == "evidence_scope_mismatch":
                # Evidence that cannot prove the request's owner and asset is
                # not a partial success. Preserve the typed boundary failure
                # so later validation/verifier stages fail closed.
                result.success = False
                result.status = "failed"
                result.availability = "unavailable"
                result.error_codes = list(dict.fromkeys([*result.error_codes, "evidence_scope_mismatch"]))
            increment_execution_safety_counter(f"finn_v2_evidence_ingestion_failures_total:{result.tool_name}:{type(exc).__name__}")
            await self._rollback_failed_session(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=result.tool_name,
                tool_call_id=result.tool_call_id,
                failure_stage="evidence_ingestion",
                primary_exception=exc,
            )
            self._log_tool_transaction_exception(
                message="FINN V2 evidence ingestion failed",
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                tool_name=result.tool_name,
                tool_call_id=result.tool_call_id,
                failure_stage="evidence_ingestion",
                primary_exception=exc,
            )
            try:
                await self._append_trace(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    event_type="evidence_ingestion_failed",
                    payload_json={
                        "run_id": run_id,
                        "user_id": user_id,
                        "tool_call_id": result.tool_call_id,
                        "tool_name": result.tool_name,
                        "issue_codes": [str(exc)],
                        "duration_ms": int((monotonic() - started) * 1000),
                    },
                )
            except Exception:
                logger.exception(
                    "FINN V2 evidence-ingestion failure trace append failed",
                    extra={
                        "trace_id": trace_id,
                        "run_id": run_id,
                        "user_id": user_id,
                        "tool_name": result.tool_name,
                        "tool_call_id": result.tool_call_id,
                        "failure_stage": "evidence_ingestion_trace_append",
                    },
                )

    async def _run_state_pipeline(self, *, run_id: str, user_id: int) -> Tuple[Optional[object], Optional[object]]:
        run = await self.runs.get_by_id_for_user(run_id=run_id, user_id=user_id)
        if run is None:
            return None, None
        started = monotonic()
        await self._append_trace(
            run_id=run_id,
            user_id=user_id,
            trace_id=run.trace_id,
            event_type="state_assembly_started",
            payload_json={"run_id": run_id, "user_id": user_id},
        )
        try:
            snapshot = await self.snapshots.assemble_for_run(run_id=run_id, user_id=user_id)
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=run.trace_id,
                event_type="state_assembly_completed",
                payload_json={
                    "run_id": run_id,
                    "user_id": user_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "duration_ms": int((monotonic() - started) * 1000),
                },
            )
        except Exception as exc:
            await self.session.rollback()
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=run.trace_id,
                event_type="state_assembly_failed",
                payload_json={"run_id": run_id, "user_id": user_id, "issue_codes": [str(exc)], "duration_ms": int((monotonic() - started) * 1000)},
            )
            return None, None

        validation_started = monotonic()
        await self._append_trace(
            run_id=run_id,
            user_id=user_id,
            trace_id=run.trace_id,
            event_type="evidence_validation_started",
            payload_json={"run_id": run_id, "user_id": user_id, "snapshot_id": snapshot.snapshot_id},
        )
        try:
            validation = await self.validator.validate_snapshot(snapshot)
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=run.trace_id,
                event_type="evidence_validation_completed",
                payload_json={
                    "run_id": run_id,
                    "user_id": user_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "validation_id": validation.validation_id,
                    "integrity_status": validation.integrity_status,
                    "domain_statuses": {domain.domain: domain.status for domain in validation.domains},
                    "duration_ms": int((monotonic() - validation_started) * 1000),
                },
            )
            if validation.integrity_status == "invalid":
                await self._append_trace(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=run.trace_id,
                    event_type="evidence_integrity_invalid",
                    payload_json={
                        "run_id": run_id,
                        "user_id": user_id,
                        "snapshot_id": snapshot.snapshot_id,
                        "validation_id": validation.validation_id,
                        "integrity_status": validation.integrity_status,
                        "issue_codes": [issue.code for issue in validation.issues],
                    },
                )
        except Exception as exc:
            logger.exception(
                "FINN V2 evidence validation failed",
                extra={
                    "trace_id": run.trace_id,
                    "user_id": user_id,
                    "conversation_id": getattr(run, "conversation_id", None),
                    "run_id": run_id,
                    "failure_stage": "evidence_validation",
                    "service": "FinnV2ToolExecutionService",
                    "method": "_run_state_pipeline",
                    "exception_class": exc.__class__.__name__,
                    "exception_message": str(exc),
                    "transaction_status": self._transaction_status(),
                    "snapshot_id": snapshot.snapshot_id,
                },
            )
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=run.trace_id,
                event_type="evidence_validation_failed",
                payload_json={"run_id": run_id, "user_id": user_id, "snapshot_id": snapshot.snapshot_id, "issue_codes": [str(exc)], "duration_ms": int((monotonic() - validation_started) * 1000)},
            )
            return snapshot, None
        return snapshot, validation

    async def _append_trace(self, *, run_id: str, user_id: int, trace_id: str, event_type: str, payload_json: Dict[str, Any]) -> None:
        await self.traces.append_event(
            run_id=run_id,
            user_id=user_id,
            trace_id=trace_id,
            event_type=event_type,
            payload_json=payload_json,
        )

    def _transaction_status(self) -> Dict[str, Any]:
        transaction = self.session.get_transaction()
        return {
            "in_transaction": self.session.in_transaction(),
            "transaction_present": transaction is not None,
            "transaction_is_active": getattr(transaction, "is_active", None),
            "sync_session_active": getattr(getattr(self.session, "sync_session", None), "is_active", None),
        }

    def _session_requires_rollback(self) -> bool:
        sync_session = getattr(self.session, "sync_session", None)
        if sync_session is not None and getattr(sync_session, "is_active", True) is False:
            return True
        try:
            transaction = self.session.get_transaction() if hasattr(self.session, "get_transaction") else None
        except NotImplementedError:
            # Some SQLAlchemy async proxy combinations cannot materialize the
            # transaction wrapper; the underlying sync session is authoritative.
            transaction = getattr(sync_session, "get_transaction", lambda: None)()
        return bool(transaction is not None and getattr(transaction, "is_active", True) is False)

    async def _rollback_failed_session(
        self,
        *,
        run_id: str,
        user_id: int,
        trace_id: Optional[str],
        tool_name: str,
        failure_stage: str,
        primary_exception: Exception,
        tool_call_id: Optional[int] = None,
    ) -> bool:
        if not hasattr(self.session, "rollback"):
            return False
        try:
            await self.session.rollback()
            logger.warning(
                "FINN V2 rolled back failed tool session",
                extra={
                    "trace_id": trace_id,
                    "run_id": run_id,
                    "user_id": user_id,
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "failure_stage": failure_stage,
                    "primary_exception_class": primary_exception.__class__.__name__,
                    "primary_exception_message": str(primary_exception),
                },
            )
            return True
        except Exception as cleanup_exc:
            logger.exception(
                "FINN V2 tool session rollback failed",
                extra={
                    "trace_id": trace_id,
                    "run_id": run_id,
                    "user_id": user_id,
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "failure_stage": failure_stage,
                    "primary_exception_class": primary_exception.__class__.__name__,
                    "primary_exception_message": str(primary_exception),
                    "cleanup_exception_class": cleanup_exc.__class__.__name__,
                    "cleanup_exception_message": str(cleanup_exc),
                },
            )
            return False

    def _log_tool_transaction_exception(
        self,
        *,
        message: str,
        run_id: str,
        user_id: int,
        trace_id: Optional[str],
        tool_name: str,
        tool_call_id: Optional[int] = None,
        failure_stage: str,
        primary_exception: Optional[Exception] = None,
        cleanup_exception: Optional[Exception] = None,
    ) -> None:
        exc = cleanup_exception or primary_exception
        if exc is None:
            return
        logger.exception(
            message,
            extra={
                "trace_id": trace_id,
                "run_id": run_id,
                "user_id": user_id,
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "failure_stage": failure_stage,
                "service": "FinnV2ToolExecutionService",
                "method": "execute_tool",
                "primary_exception_class": primary_exception.__class__.__name__ if primary_exception else None,
                "primary_exception_message": str(primary_exception) if primary_exception else None,
                "cleanup_exception_class": cleanup_exception.__class__.__name__ if cleanup_exception else None,
                "cleanup_exception_message": str(cleanup_exception) if cleanup_exception else None,
                "transaction_status": self._transaction_status(),
            },
        )
