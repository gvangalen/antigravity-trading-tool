from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from backend.infrastructure.repositories.finn_v2_execution_repository import FinnV2ExecutionRepository
from backend.infrastructure.repositories.finn_v2_conversation_repository import FinnV2ConversationRepository
from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository
from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import FinnV2RuntimeContractRepository
from backend.schemas.finn_v2_execution_schema import ExecutionResult
from backend.schemas.finn_v2_policy_schema import StepUpProof
from backend.services.finn_v2_action_adapter_registry import FinnV2ActionAdapterRegistry
from backend.services.finn_v2_execution_gate_service import FinnV2ExecutionGateService
from backend.services.finn_v2_flag_service import FinnV2FlagService
from backend.services.finn_v2_json_safety import to_json_safe
from backend.services.platform_metrics import increment_execution_safety_counter, record_latency_sample

logger = logging.getLogger(__name__)


class FinnV2ExecutionService:
    def __init__(self, session: AsyncSession, *, flag_service: Optional[FinnV2FlagService] = None):
        self.session = session
        self.flags = flag_service or FinnV2FlagService()
        self.repo = FinnV2ExecutionRepository(session)
        self.proposals = FinnV2ProposalRepository(session)
        self.runtime_contracts = FinnV2RuntimeContractRepository(session)
        self.conversations = FinnV2ConversationRepository(session)
        self.gates = FinnV2ExecutionGateService(session, flag_service=self.flags)
        self.adapters = FinnV2ActionAdapterRegistry(session, flag_service=self.flags)

    async def execute(self, *, proposal_id: str, user_id: int, idempotency_key: str, expected_payload_hash: str, expected_review_target_name: str | None = None, step_up_proof: StepUpProof | None = None) -> ExecutionResult:
        existing = await self.repo.get_by_idempotency_key_for_user(idempotency_key=idempotency_key, user_id=user_id)
        if existing is not None:
            conversation_id = await self._conversation_id_for_run(getattr(existing, "run_id", None))
            next_step = (await self._task_continuation(conversation_id, user_id, execution_id=existing.id)
                         if existing.status == "succeeded" else None)
            journey_next_step = (await self._journey_next_step(
                user_id, existing.operation_type, getattr(existing, "result_json", None),
            ) if existing.status == "succeeded" and not next_step else None)
            return ExecutionResult(
                execution_id=existing.id,
                proposal_id=existing.proposal_id,
                user_id=existing.user_id,
                operation_type=existing.operation_type,
                status="already_executed" if existing.status == "succeeded" else existing.status,
                idempotency_key=existing.idempotency_key,
                precondition_hash=existing.precondition_hash,
                postcondition_hash=existing.postcondition_hash,
                error_codes=existing.error_codes_json,
                started_at=existing.started_at,
                completed_at=existing.completed_at,
                conversation_id=conversation_id,
                task_continuation=next_step,
                journey_next_step=journey_next_step,
                continuation_run_id=await self._dispatch_task_continuation(
                    conversation_id, user_id, existing.id, next_step,
                ),
            )
        existing_for_proposal = await self.repo.get_for_proposal(proposal_id=proposal_id, user_id=user_id)
        if existing_for_proposal is not None:
            conversation_id = await self._conversation_id_for_run(getattr(existing_for_proposal, "run_id", None))
            next_step = (await self._task_continuation(
                conversation_id, user_id, execution_id=existing_for_proposal.id,
            ) if existing_for_proposal.status == "succeeded" else None)
            journey_next_step = (await self._journey_next_step(
                user_id, existing_for_proposal.operation_type,
                getattr(existing_for_proposal, "result_json", None),
            ) if existing_for_proposal.status == "succeeded" and not next_step else None)
            return ExecutionResult(
                execution_id=existing_for_proposal.id,
                proposal_id=existing_for_proposal.proposal_id,
                user_id=existing_for_proposal.user_id,
                operation_type=existing_for_proposal.operation_type,
                status="already_executed" if existing_for_proposal.status == "succeeded" else existing_for_proposal.status,
                idempotency_key=existing_for_proposal.idempotency_key,
                precondition_hash=existing_for_proposal.precondition_hash,
                postcondition_hash=existing_for_proposal.postcondition_hash,
                error_codes=existing_for_proposal.error_codes_json,
                started_at=existing_for_proposal.started_at,
                completed_at=existing_for_proposal.completed_at,
                conversation_id=conversation_id,
                task_continuation=next_step,
                journey_next_step=journey_next_step,
                continuation_run_id=await self._dispatch_task_continuation(
                    conversation_id, user_id, existing_for_proposal.id, next_step,
                ),
            )
        proposal = await self.proposals.get_by_id_for_user(proposal_id=proposal_id, user_id=user_id)
        if proposal is None:
            raise LookupError("proposal_not_owned")
        if proposal.payload_hash != expected_payload_hash:
            raise ValueError("proposal_payload_hash_mismatch")
        # Historical proposals predate the envelope. Every proposal created by
        # the current public V2 verifier includes one and is hash-validated.
        if (proposal.payload_json or {}).get("action_envelope"):
            self._validate_sealed_action_envelope(proposal=proposal, user_id=user_id)
        gate = await self.gates.check_execution_eligibility(
            user_id=user_id,
            run_id=proposal.run_id,
            proposal_id=proposal_id,
            step_up_proof=step_up_proof,
        )
        if not gate.eligible:
            gate_payload = to_json_safe(gate.dict())
            execution = await self.repo.create(
                id=f"finn-v2-execution-{uuid.uuid4().hex}",
                proposal_id=proposal_id,
                run_id=proposal.run_id,
                user_id=user_id,
                operation_type=proposal.operation_type,
                status="blocked",
                idempotency_key=idempotency_key,
                precondition_hash=self._hash({"proposal": proposal.payload_json, "gate": gate_payload}),
                postcondition_hash=None,
                result_json=gate_payload,
                error_codes_json=gate.blocking_codes,
                completed_at=datetime.now(timezone.utc),
            )
            increment_execution_safety_counter(f"finn_v2_executions_total:{proposal.operation_type}:blocked")
            await self._record_workflow_event(
                proposal,
                event="execution_blocked",
                execution_id=execution.id,
            )
            return ExecutionResult(
                execution_id=execution.id,
                proposal_id=proposal_id,
                user_id=user_id,
                operation_type=proposal.operation_type,
                status="blocked",
                idempotency_key=idempotency_key,
                precondition_hash=execution.precondition_hash,
                postcondition_hash=None,
                error_codes=execution.error_codes_json,
                started_at=execution.started_at,
                completed_at=execution.completed_at,
                conversation_id=(await self._conversation_id_for_run(proposal.run_id)
                                 if hasattr(self.session, "execute") else None),
                task_continuation=await self._task_continuation(
                    (await self._conversation_id_for_run(proposal.run_id)
                     if hasattr(self.session, "execute") else None), user_id,
                ),
            )
        adapter = self.adapters.get(proposal.operation_type)
        if adapter is None:
            raise ValueError("execution_adapter_unavailable")
        started_at = datetime.now(timezone.utc)
        gate_payload = to_json_safe(gate.dict())
        precondition_hash = self._hash({"proposal": proposal.payload_json, "gate": gate_payload})
        execution = await self.repo.create(
            id=f"finn-v2-execution-{uuid.uuid4().hex}",
            proposal_id=proposal_id,
            run_id=proposal.run_id,
            user_id=user_id,
            operation_type=proposal.operation_type,
            status="started",
            idempotency_key=idempotency_key,
            precondition_hash=precondition_hash,
            result_json=None,
            error_codes_json=[],
            started_at=started_at,
        )
        await self._record_workflow_event(
            proposal,
            event="execution_started",
            execution_id=execution.id,
        )
        # Profile preferences must share the terminal execution transaction.
        # Their owner-locked repository update flushes without committing; a
        # savepoint lets the failure record commit without that failed write.
        profile_savepoint = (
            await self.session.begin_nested()
            if proposal.operation_type == "save_trader_profile" else None
        )
        profile_write_released = False
        terminal_committed = False
        try:
            prior_entity = await self._owned_entity_reference(proposal=proposal)
            self._assert_reviewed_target_name(
                proposal=proposal,
                current_entity=prior_entity,
                expected_name=expected_review_target_name,
            )
            self._assert_target_revision(proposal=proposal, current_entity=prior_entity)
            if proposal.operation_type == "save_trader_profile":
                from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
                change = ((proposal.payload_json or {}).get("change") or {})
                await FinnMemoryCandidateService(self.session).preflight_execution(
                    user_id=user_id, proposal_run_id=proposal.run_id,
                    saved_note=str((change.get("profile_fields") or {}).get("trader_context") or ""),
                    context_update_mode=str(change.get("context_update_mode") or ""),
                )
            result_payload = await adapter(user_id, proposal.payload_json)
            # Adapters expose existing domain-service results. Normalize them at
            # the execution boundary so values such as Decimal are safe for the
            # persisted JSONB result and its deterministic postcondition hash.
            safe_result_payload = to_json_safe(result_payload)
            postcondition_hash = await self.adapters.postcondition_hash(
                proposal.operation_type,
                user_id=user_id,
                payload=safe_result_payload,
            )
            execution.status = "succeeded"
            execution.postcondition_hash = postcondition_hash
            execution.result_json = safe_result_payload
            execution.completed_at = datetime.now(timezone.utc)
            await self.proposals.update_status(proposal, status="executed")
            await self.session.flush()
            record_action_result = getattr(self.runtime_contracts, "record_action_result", None)
            runtime_contract = None
            if callable(record_action_result):
                runtime_contract = await record_action_result(
                    run_id=proposal.run_id,
                    action_result=self._action_result(
                        proposal=proposal,
                        execution=execution,
                        result=safe_result_payload,
                        prior_entity=prior_entity,
                    ),
                )
            if runtime_contract is not None:
                await self._record_verified_conversation_target(runtime_contract)
            record_latency_sample(f"finn_v2_execution_latency_ms:{proposal.operation_type}", int((execution.completed_at - started_at).total_seconds() * 1000))
            increment_execution_safety_counter(f"finn_v2_executions_total:{proposal.operation_type}:succeeded")
            await self._record_workflow_event(
                proposal,
                event="execution_succeeded",
                execution_id=execution.id,
            )
            if proposal.operation_type == "save_trader_profile":
                from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
                await FinnMemoryCandidateService(self.session).confirm_execution(
                    user_id=user_id, proposal_run_id=proposal.run_id,
                    proposal_id=proposal.id,
                    saved_note=str(((proposal.payload_json or {}).get("change") or {}).get("profile_fields", {}).get("trader_context") or ""),
                    context_update_mode=str(((proposal.payload_json or {}).get("change") or {}).get("context_update_mode") or ""),
                )
            if profile_savepoint is not None:
                await profile_savepoint.commit()
                profile_write_released = True
            # The execute endpoint can return before FastAPI closes its
            # request-scoped session. Commit the execution, action result and
            # terminal lifecycle together here so an immediate replay observes
            # ``already_executed`` rather than a transient ``started`` row.
            await self._commit_terminal_execution()
            terminal_committed = True
            await self._reconcile_journey_feed_after_commit(
                user_id=user_id,
                operation_type=proposal.operation_type,
                result=safe_result_payload,
            )
            if proposal.operation_type in {"watchlist_add", "watchlist_remove"}:
                if proposal.operation_type == "watchlist_remove" or safe_result_payload.get("created"):
                    from backend.services.finn_coach_feed_service import record_watchlist_feed_change
                    await record_watchlist_feed_change(
                        self.session, user_id=user_id,
                        symbol=str(safe_result_payload.get("asset") or "").upper(),
                        market_id=safe_result_payload.get("market_id"),
                        added=proposal.operation_type == "watchlist_add",
                        discussed_in_chat=True,
                    )
            # The two domain services dispatch their own committed writes.
            # A combined plan uses commit=False for both writes and therefore
            # needs this single post-commit notification.
            if proposal.operation_type == "create_setup" and safe_result_payload.get("strategy_id"):
                saved_setup = safe_result_payload.get("setup") or {}
                symbol = str(saved_setup.get("symbol") or "").strip().upper()
                market_id = saved_setup.get("market_id")
                if symbol:
                    from backend.services.setup_service import SetupService
                    SetupService._notify_coach_feed(user_id, symbol, market_id)
            # ``record_action_result`` normally returns the locked runtime
            # contract, but that is a persistence convenience rather than an
            # API guarantee. Resolve the run binding independently so the
            # first confirmed execution and an idempotency replay expose the
            # same conversation authority to the next chat turn.
            conversation_id = getattr(runtime_contract, "conversation_id", None)
            if not conversation_id:
                # The action is already atomically committed. A best-effort
                # delivery lookup must not recast that durable success as a
                # failed execution when an older test double or a transient
                # post-commit reader cannot reload the row.
                try:
                    conversation_id = await self._conversation_id_for_run(proposal.run_id)
                except Exception:
                    conversation_id = None
            next_step = await self._task_continuation(
                conversation_id, user_id, execution_id=execution.id,
            )
            journey_next_step = (await self._journey_next_step(
                user_id, proposal.operation_type, safe_result_payload,
            ) if not next_step else None)
            continuation_run_id = await self._dispatch_task_continuation(
                conversation_id, user_id, execution.id, next_step,
            )
            return ExecutionResult(
                execution_id=execution.id,
                proposal_id=proposal_id,
                user_id=user_id,
                operation_type=proposal.operation_type,
                status="succeeded",
                idempotency_key=idempotency_key,
                precondition_hash=precondition_hash,
                postcondition_hash=postcondition_hash,
                error_codes=[],
                started_at=started_at,
                completed_at=execution.completed_at,
                conversation_id=conversation_id,
                task_continuation=next_step,
                journey_next_step=journey_next_step,
                continuation_run_id=continuation_run_id,
            )
        except Exception as exc:
            if terminal_committed or profile_write_released:
                # A post-commit delivery failure cannot undo the confirmed
                # profile write or turn its durable success into a failed run.
                raise
            if profile_savepoint is not None and profile_savepoint.is_active:
                await profile_savepoint.rollback()
                await self.session.refresh(execution)
                await self.session.refresh(proposal)
            execution.status = "failed"
            await self.proposals.update_status(proposal, status="failed")
            execution.error_codes_json = [str(exc)]
            execution.completed_at = datetime.now(timezone.utc)
            await self.session.flush()
            increment_execution_safety_counter(f"finn_v2_executions_total:{proposal.operation_type}:failed")
            await self._record_workflow_event(
                proposal,
                event="execution_failed",
                execution_id=execution.id,
            )
            await self._commit_terminal_execution()
            return ExecutionResult(
                execution_id=execution.id,
                proposal_id=proposal_id,
                user_id=user_id,
                operation_type=proposal.operation_type,
                status="failed",
                idempotency_key=idempotency_key,
                precondition_hash=precondition_hash,
                postcondition_hash=None,
                error_codes=[str(exc)],
                started_at=started_at,
                completed_at=execution.completed_at,
                conversation_id=(await self._conversation_id_for_run(proposal.run_id)
                                 if hasattr(self.session, "execute") else None),
                task_continuation=await self._task_continuation(
                    (await self._conversation_id_for_run(proposal.run_id)
                     if hasattr(self.session, "execute") else None), user_id,
                ),
            )

    async def _journey_next_step(
        self, user_id: int, operation_type: str, result: dict | None,
    ) -> Optional[dict]:
        """Read the committed owner's setup before offering an optional chat step."""
        if operation_type == "save_trader_profile" and isinstance(result, dict) and result.get("ok"):
            return {"step": "choose_approach"}
        if operation_type not in {"create_setup", "create_strategy"} or not isinstance(result, dict):
            return None
        setup_id = result.get("setup_id") or (result.get("setup") or {}).get("id")
        if type(setup_id) is not int or setup_id <= 0:
            return None
        expected_strategy_id = result.get("strategy_id")
        if operation_type == "create_strategy" and (
            type(expected_strategy_id) is not int or expected_strategy_id <= 0
        ):
            return None
        try:
            row = (await self.session.execute(text("""
                SELECT s.id, s.name, s.symbol, s.setup_type, s.dca_trigger_mode,
                       tm.quote_currency,
                       (SELECT st.id FROM strategies st
                        WHERE st.user_id=s.user_id AND st.setup_id=s.id
                          AND (CAST(:expected_strategy_id AS INTEGER) IS NULL
                               OR st.id=CAST(:expected_strategy_id AS INTEGER))
                        ORDER BY st.created_at DESC, st.id DESC LIMIT 1) AS strategy_id,
                       EXISTS(SELECT 1 FROM bot_configs b
                              JOIN strategies st ON st.id=b.strategy_id AND st.user_id=b.user_id
                              WHERE b.user_id=s.user_id AND st.setup_id=s.id
                                AND (CAST(:expected_strategy_id AS INTEGER) IS NULL
                                     OR b.strategy_id=CAST(:expected_strategy_id AS INTEGER))) AS has_bot
                FROM setups s LEFT JOIN trading_markets tm ON tm.id=s.market_id
                WHERE s.user_id=:user_id AND s.id=:setup_id
            """), {"user_id": user_id, "setup_id": setup_id,
                   "expected_strategy_id": expected_strategy_id})).mappings().first()
        except Exception:
            logger.warning("FINN journey follow-up lookup failed", exc_info=True)
            return None
        if not row:
            return None
        symbol = str(row.get("symbol") or "").upper()
        quote = str(row.get("quote_currency") or "").upper()
        if not symbol:
            return None
        pair = f"{symbol}/{quote}" if quote else symbol
        if operation_type == "create_strategy" and not row.get("strategy_id"):
            return None
        if not row.get("strategy_id"):
            return {"step": "strategy", "setup_id": setup_id,
                    "setup_name": str(row.get("name") or ""), "pair": pair}
        if not row.get("has_bot"):
            return {"step": "paper", "setup_id": setup_id,
                    "strategy_id": int(row["strategy_id"]),
                    "setup_name": str(row.get("name") or ""), "pair": pair,
                    "setup_type": row.get("setup_type"),
                    "dca_trigger_mode": row.get("dca_trigger_mode")}
        return None

    async def _task_continuation(
        self, conversation_id: Optional[str], user_id: int,
        *, execution_id: Optional[str] = None,
    ) -> Optional[dict]:
        if not conversation_id or not hasattr(self.session, "execute"):
            return None
        from backend.services.finn_v2_task_chain_service import STATE_KEY, continuation

        try:
            context = await self.conversations.get_context(
                conversation_id=conversation_id, user_id=user_id,
            )
        except Exception:
            # An optional continuation read happens after the write commit.
            # Its failure must never recast that verified write as failed.
            logger.warning("FINN task continuation lookup failed", exc_info=True)
            return None
        task = dict(context.get(STATE_KEY) or {})
        if execution_id and not any(
            dict(step or {}).get("execution_id") == execution_id
            for step in dict(task.get("completed_steps") or {}).values()
        ):
            return None
        return continuation(task)

    async def _dispatch_task_continuation(
        self, conversation_id: Optional[str], user_id: int,
        execution_id: str, next_step: Optional[dict],
    ) -> Optional[str]:
        if not conversation_id or not next_step or not hasattr(self.session, "execute"):
            return None
        from backend.services.finn_v2_task_chain_service import continuation_message

        message = continuation_message(next_step)
        if not message:
            return None
        key = f"finn-v2-task-chain-{execution_id}"
        try:
            from backend.services.finn_v2_gateway_service import FinnV2GatewayService

            # The execution has already committed. A deterministic idempotency
            # key makes a replay return the same continuation run, while the
            # gateway's outbox recovers a broker handoff after a short outage.
            return await FinnV2GatewayService(self.session, flag_service=self.flags).run_foundation_now(
                user_id=user_id,
                request_payload={
                    "message": message,
                    "conversation_id": conversation_id,
                    "idempotency_key": key,
                    "client_context": {"surface": "finn_task_chain_v1"},
                    "transport": "chat",
                },
                request_path="/assistant/v2/task-chain",
                request_id=f"finn-v2-task-chain-{execution_id}",
                trace_id=f"finn-v2-chain-trace-{uuid.uuid4().hex}",
            )
        except Exception:
            # Delivery failure cannot change the committed write. The client
            # should poll an already-created run if the handoff failed after
            # its commit, rather than creating a second continuation.
            logger.warning("FINN task continuation dispatch failed", exc_info=True)
            try:
                from backend.infrastructure.repositories.finn_v2_run_repository import FinnV2RunRepository

                existing = await FinnV2RunRepository(self.session).get_by_idempotency_key_for_user(
                    idempotency_key=key, user_id=user_id,
                )
                if existing is not None:
                    return existing.id
            except Exception:
                logger.warning("FINN task continuation recovery lookup failed", exc_info=True)
            return None

    async def _conversation_id_for_run(self, run_id: Optional[str]) -> Optional[str]:
        """Return the verified conversation binding for a replayed execution."""
        if not run_id:
            return None
        get_for_run = getattr(self.runtime_contracts, "get_for_run", None)
        if not callable(get_for_run):
            return None
        runtime_contract = await get_for_run(run_id=run_id)
        return getattr(runtime_contract, "conversation_id", None)

    async def _record_workflow_event(self, proposal, *, event: str, execution_id: str) -> None:
        """Mirror a completed workflow step into the safe run projection."""
        await self.runtime_contracts.record_proposal_lifecycle(
            run_id=proposal.run_id,
            proposal_id=proposal.id,
            operation_id=proposal.operation_type,
            payload_hash=proposal.payload_hash,
            event=event,
            execution_id=execution_id,
        )

    async def _commit_terminal_execution(self) -> None:
        """Commit terminal execution state before returning it to the client.

        Unit-test sessions intentionally implement only ``flush``. Production
        sessions always expose ``commit`` through the request dependency.
        """
        commit = getattr(self.session, "commit", None)
        if callable(commit):
            await commit()

    async def _reconcile_journey_feed_after_commit(
        self, *, user_id: int, operation_type: str, result: dict,
    ) -> None:
        """Publish the verified next step without waiting for a scoring worker.

        The domain services also queue reconciliation for other write routes.
        This owner-scoped pass makes a confirmed FINN action visible in the
        feed immediately; stable event keys make the queued pass idempotent.
        A feed failure cannot turn a committed setup or strategy into a failed
        execution response.
        """
        if operation_type not in {"create_setup", "create_strategy"}:
            return
        if not isinstance(self.session, AsyncSession):
            return
        saved = result.get("setup") if operation_type == "create_setup" else result
        if not isinstance(saved, dict):
            return
        symbol = str(saved.get("symbol") or "").strip().upper()
        market_id = saved.get("market_id")
        if not symbol or (market_id is not None and (type(market_id) is not int or market_id <= 0)):
            return
        try:
            from backend.infrastructure.database import async_session_factory
            from backend.services.finn_coach_feed_service import FinnCoachFeedService

            async with async_session_factory() as feed_session:
                await FinnCoachFeedService(feed_session).reconcile_journey_next_steps(
                    user_id=user_id, symbol=symbol, market_id=market_id,
                )
                await feed_session.commit()
        except Exception:
            logger.warning("FINN journey feed reconciliation failed after confirmed action", exc_info=True)

    async def _record_verified_conversation_target(self, runtime_contract) -> None:
        """Publish the confirmed postcondition for an immediate next turn.

        A proposal is projected into a conversation before confirmation.  Its
        execution happens later in a separate request, so leaving that older
        projection in place can make a direct ``deze setup`` continuation
        race the durable runtime-contract lookup.  Mirror only the verified
        action result and its target while holding the same transaction.
        """
        state = dict(getattr(runtime_contract, "state_json", {}) or {})
        action_result = dict(state.get("action_result") or {})
        identity = dict(state.get("identity") or {})
        conversation_id = str(action_result.get("conversation_id") or identity.get("conversation_id") or "")
        user_id = action_result.get("owner_user_id") or identity.get("user_id")
        if (
            not conversation_id
            or user_id is None
            or action_result.get("result_status") != "succeeded"
            or str(action_result.get("operation_id") or "").startswith("delete_")
        ):
            return
        await self.conversations.record_verified_action_result(
            conversation_id=conversation_id,
            user_id=int(user_id),
            action_result=action_result,
            active_target=dict(state.get("canonical_entity_target") or {}),
            contract_revision=int(getattr(runtime_contract, "revision", 0) or 0),
        )

    def _hash(self, payload: dict) -> str:
        canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_sealed_action_envelope(*, proposal, user_id: int) -> None:
        envelope = dict((proposal.payload_json or {}).get("action_envelope") or {})
        claimed_hash = str(envelope.pop("envelope_hash", ""))
        canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), default=str)
        if not claimed_hash or hashlib.sha256(canonical.encode("utf-8")).hexdigest() != claimed_hash:
            raise ValueError("resolved_action_envelope_hash_mismatch")
        if envelope.get("proposal_status") != "sealed":
            raise ValueError("resolved_action_envelope_not_sealed")
        if int(envelope.get("user_id") or 0) != int(user_id):
            raise LookupError("proposal_not_owned")
        if envelope.get("operation_id") != proposal.operation_type:
            raise ValueError("resolved_action_envelope_operation_mismatch")
        if dict(envelope.get("proposal_target") or {}) != dict((proposal.payload_json or {}).get("target") or {}):
            raise ValueError("resolved_action_envelope_target_mismatch")
        if dict(envelope.get("proposal_change") or {}) != dict((proposal.payload_json or {}).get("change") or {}):
            raise ValueError("resolved_action_envelope_change_mismatch")

    async def _owned_entity_reference(self, *, proposal) -> dict:
        """Capture a scoped object reference before an update or delete.

        The execution result from established domain services is not uniform:
        some mutations return their object and some return only a message.
        This narrow, owner-scoped lookup preserves the existing canonical
        object identity in the runtime contract without adding a second store.
        """
        operation = proposal.operation_type
        entity_type = {
            "update_setup": "setup", "delete_setup": "setup",
            "update_strategy": "strategy", "delete_strategy": "strategy",
            "update_bot": "bot", "delete_bot": "bot", "deactivate_bot": "bot",
            "activate_paper_bot": "bot", "activate_live_bot": "bot",
        }.get(operation)
        if entity_type is None or not hasattr(self.session, "execute"):
            return {}
        change = dict((proposal.payload_json or {}).get("change") or {})
        entity_id = change.get(f"{entity_type}_id") or (proposal.payload_json or {}).get("target", {}).get("target_id")
        if entity_id is None:
            return {}
        queries = {
            "setup": "SELECT *, NULL::text AS parent_entity_type, NULL::text AS parent_entity_id FROM setups WHERE id = :entity_id AND user_id = :user_id FOR UPDATE",
            "strategy": "SELECT *, 'setup' AS parent_entity_type, setup_id::text AS parent_entity_id FROM strategies WHERE id = :entity_id AND user_id = :user_id FOR UPDATE",
            "bot": "SELECT *, 'strategy' AS parent_entity_type, strategy_id::text AS parent_entity_id FROM bot_configs WHERE id = :entity_id AND user_id = :user_id FOR UPDATE",
        }
        result = await self.session.execute(text(queries[entity_type]), {"entity_id": int(entity_id), "user_id": proposal.user_id})
        row = result.mappings().one_or_none()
        return dict(row) if row else {}

    @staticmethod
    def _assert_reviewed_target_name(*, proposal, current_entity: dict, expected_name: str | None) -> None:
        if proposal.operation_type not in {
            "delete_setup", "delete_strategy", "delete_bot", "deactivate_bot",
            "activate_paper_bot", "activate_live_bot",
        }:
            return
        if not expected_name or not expected_name.strip() or not current_entity:
            raise ValueError("proposal_target_changed")
        if str(current_entity.get("name") or "").strip() != expected_name.strip():
            raise ValueError("proposal_target_changed")

    @staticmethod
    def _assert_target_revision(*, proposal, current_entity: dict) -> None:
        change = dict((proposal.payload_json or {}).get("change") or {})
        expected = str(change.get("target_revision") or "")
        before_state = dict(change.get("before_state") or {})
        if not expected or not before_state:
            return
        entity_type = {
            "update_setup": "setup", "update_strategy": "strategy", "update_bot": "bot",
            "deactivate_bot": "bot",
        }.get(proposal.operation_type)
        if not entity_type or not current_entity:
            raise ValueError("proposal_target_changed")
        nested = current_entity.get("data")
        if isinstance(nested, str):
            try:
                nested = json.loads(nested)
            except (TypeError, ValueError):
                nested = {}
        nested = dict(nested or {}) if isinstance(nested, dict) else {}
        actual_before = {
            field: current_entity[field] if field in current_entity else nested.get(field)
            for field in before_state
        }
        entity_id = change.get(f"{entity_type}_id") or current_entity.get("id")
        payload = {
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "owner_user_id": int(proposal.user_id),
            "before_state": to_json_safe(actual_before),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if actual != expected:
            raise ValueError("proposal_target_changed")

    @staticmethod
    def _action_result(*, proposal, execution, result: dict, prior_entity: dict | None = None) -> dict:
        change = dict((proposal.payload_json or {}).get("change") or {})
        target = dict((proposal.payload_json or {}).get("target") or {})
        # Action contracts own the persisted object type.  A proposal target can
        # describe a parent asset (for example SOL for a strategy), so it must
        # never redefine the action result's entity type.
        entity_type = {
            "select_asset": "asset",
            "watchlist_add": "watchlist",
            "watchlist_remove": "watchlist",
            "deactivate_bot": "bot",
        }.get(
            proposal.operation_type,
            proposal.operation_type.removeprefix("create_").removeprefix("update_").removeprefix("delete_"),
        )
        prior_entity = dict(prior_entity or {})
        nested_entity = result.get(entity_type)
        result_entity = dict(nested_entity) if isinstance(nested_entity, dict) else {}
        entity_id = result.get("id") or result.get(f"{entity_type}_id") or result_entity.get("id") or prior_entity.get("id") or change.get(f"{entity_type}_id") or target.get("target_id")
        canonical_name = result.get("name") or result.get("title") or result_entity.get("name") or prior_entity.get("name") or change.get("name") or (change.get("setup_fields") or change.get("strategy_fields") or change.get("bot_fields") or {}).get("name") or result.get("asset")
        fields = change.get("strategy_fields") or change.get("bot_fields") or {}
        # Only domain relationships are parents. Updating a setup's own ID is
        # an identity selector, never a setup->setup lineage edge.
        parent_type = (
            "setup" if entity_type == "strategy" and (fields.get("setup_id") or change.get("setup_id"))
            else "strategy" if entity_type == "bot" and (fields.get("strategy_id") or change.get("strategy_id"))
            else None
        )
        parent_id = fields.get(f"{parent_type}_id") if parent_type else None
        parent_id = parent_id or (change.get(f"{parent_type}_id") if parent_type else None)
        parent_type = parent_type or prior_entity.get("parent_entity_type")
        parent_id = parent_id or prior_entity.get("parent_entity_id")
        completed_at = execution.completed_at.astimezone(timezone.utc).isoformat() if execution.completed_at else None
        canonical_entity = {
            **prior_entity,
            **result_entity,
            **{key: result.get(key) for key in (
                "id", "name", "symbol", "timeframe", "setup_type",
                "setup_id", "strategy_id", "bot_id", "execution_mode",
                "budget_total_eur", "mode", "is_live", "is_active",
            ) if result.get(key) is not None},
        }
        return {
            "operation_id": proposal.operation_type,
            "entity_type": entity_type,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "canonical_name": canonical_name,
            **({"previous_name": prior_entity["name"]}
               if proposal.operation_type.startswith("update_")
               and prior_entity.get("name")
               and prior_entity.get("name") != canonical_name else {}),
            "canonical_entity": canonical_entity,
            "owner_user_id": proposal.user_id,
            "parent_entity_type": parent_type,
            "parent_entity_id": str(parent_id) if parent_id is not None else None,
            "proposal_id": proposal.id,
            "execution_id": execution.id,
            "result_status": execution.status,
            "created_at": completed_at,
            "updated_at": completed_at,
            "conversation_id": None,
            "run_id": proposal.run_id,
        }
