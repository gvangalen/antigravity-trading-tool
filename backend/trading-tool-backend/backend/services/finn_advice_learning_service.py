"""Explicit, owner-bound association of a FINN answer with a Paper decision.

This records what the user says they did. It does not infer that FINN caused
an order or improved its outcome.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


PAIR_RE = re.compile(r"\b([A-Z0-9]{2,15})/(EUR|USD|USDT|GBP|BTC|ETH)\b")
COACH_REQUEST_RE = re.compile(
    r"\b(?:wat vind|adviseer|advies|past|plan|setup|strategie|volgende stap|"
    r"zou ik|kan ik|moet ik|beoordeel|bespreek)\b", re.IGNORECASE,
)


class FinnAdviceLearningService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def exact_pair(message: str, answer: str) -> str | None:
        # A visible, single-pair read can be offered for explicit tagging. A
        # mixed-pair answer is never silently attached to one market.
        answer_pairs = {f"{a}/{q}" for a, q in PAIR_RE.findall(answer.upper())}
        message_pairs = {f"{a}/{q}" for a, q in PAIR_RE.findall(message.upper())}
        if len(answer_pairs) != 1 or (message_pairs and message_pairs != answer_pairs):
            return None
        return next(iter(answer_pairs))

    async def capture_for_answer(self, *, message: str, answer: str) -> dict | None:
        if not COACH_REQUEST_RE.search(message):
            return None
        pair = self.exact_pair(message, answer)
        if pair is None:
            return None
        asset, quote = pair.split("/", 1)
        row = (await self.session.execute(text("""
            SELECT id FROM trading_markets
            WHERE asset_symbol=:asset AND quote_currency=:quote
            ORDER BY id LIMIT 2
        """), {"asset": asset, "quote": quote})).all()
        if len(row) != 1:
            return None
        return {"market_id": int(row[0][0]), "trading_pair": pair}

    async def record_decision(self, *, user_id: int, source_run_id: str,
                              market_id: int, choice: str,
                              idempotency_key: str) -> dict:
        if choice not in {"consider", "skip", "depart"}:
            raise HTTPException(422, "Ongeldige keuze")
        source = (await self.session.execute(text("""
            SELECT id,conversation_id,message,response_json,status,completed_at
            FROM finn_v2_runs WHERE id=:id AND user_id=:user_id
            FOR SHARE
        """), {"id": source_run_id, "user_id": user_id})).mappings().one_or_none()
        if source is None or source["status"] != "completed":
            raise HTTPException(409, "Dit advies is niet meer beschikbaar")
        response = dict(source["response_json"] or {})
        if (response.get("verifier_status") != "passed" or response.get("mode") != "READ"
                or not isinstance(response.get("content"), str)
                or not response["content"].strip()
                or source["completed_at"] is None
                or source["completed_at"] < datetime.now(timezone.utc) - timedelta(days=30)):
            raise HTTPException(409, "Dit antwoord is geen bevestigd advies")
        capture = response.get("advice_capture")
        if not isinstance(capture, dict) or capture.get("market_id") != market_id:
            raise HTTPException(409, "Dit antwoord kan niet aan een Paper-keuze worden gekoppeld")
        exact_pair = self.exact_pair(source["message"], response["content"])
        market = (await self.session.execute(text("""
            SELECT asset_symbol,quote_currency FROM trading_markets WHERE id=:market_id
        """), {"market_id": market_id})).mappings().one_or_none()
        if market is None or exact_pair != f"{market['asset_symbol']}/{market['quote_currency']}":
            raise HTTPException(409, "Het handelspaar van dit antwoord is niet eenduidig")
        canonical = json.dumps({"run_id": source_run_id, "content": response["content"],
                                "pair": exact_pair}, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        decision_id = f"finn-advice-{uuid.uuid4().hex}"
        inserted = (await self.session.execute(text("""
                INSERT INTO finn_advice_decisions
                  (id,user_id,source_run_id,conversation_id,market_id,trading_pair,
                   advice_snapshot,evidence_hash,choice,idempotency_key)
                VALUES (:id,:user_id,:source_run_id,:conversation_id,:market_id,
                        :trading_pair,:advice_snapshot,:evidence_hash,:choice,:idempotency_key)
                ON CONFLICT DO NOTHING RETURNING id
            """), {"id": decision_id, "user_id": user_id, "source_run_id": source_run_id,
                    "conversation_id": source["conversation_id"], "market_id": market_id,
                    "trading_pair": exact_pair, "advice_snapshot": response["content"].strip()[:240],
                    "evidence_hash": digest, "choice": choice,
                    "idempotency_key": idempotency_key})).scalar_one_or_none()
        if inserted is None:
            rows = (await self.session.execute(text("""
                SELECT id,source_run_id,market_id,choice,evidence_hash,idempotency_key
                FROM finn_advice_decisions
                WHERE user_id=:user_id AND
                  (idempotency_key=:idempotency_key OR source_run_id=:source_run_id)
            """), {"user_id": user_id, "idempotency_key": idempotency_key,
                    "source_run_id": source_run_id})).mappings().all()
            if (len(rows) != 1 or rows[0]["source_run_id"] != source_run_id
                    or rows[0]["market_id"] != market_id or rows[0]["choice"] != choice
                    or rows[0]["evidence_hash"] != digest
                    or rows[0]["idempotency_key"] != idempotency_key):
                raise HTTPException(409, "Voor dit FINN-antwoord is al een andere keuze vastgelegd")
            decision_id = rows[0]["id"]
        await self.session.commit()
        return {"id": decision_id, "choice": choice, "trading_pair": exact_pair,
                "already_recorded": inserted is None}

    async def require_order_link(self, *, user_id: int, decision_id: str,
                                 market_id: int, order_side: str) -> None:
        row = (await self.session.execute(text("""
            SELECT d.id,d.choice,d.market_id,d.decided_at,r.completed_at,
                   r.status AS source_status,
                   l.order_id
            FROM finn_advice_decisions d
            LEFT JOIN finn_v2_runs r ON r.id=d.source_run_id AND r.user_id=d.user_id
            LEFT JOIN finn_advice_trade_links l ON l.user_id=d.user_id AND l.decision_id=d.id
            WHERE d.id=:id AND d.user_id=:user_id FOR UPDATE OF d
        """), {"id": decision_id, "user_id": user_id})).mappings().one_or_none()
        if (row is None or row["choice"] not in {"consider", "depart"}
                or int(row["market_id"]) != market_id or order_side != "buy"
                or row["order_id"] is not None
                or row["decided_at"] < datetime.now(timezone.utc) - timedelta(days=30)
                or row["source_status"] != "completed"
                or row["completed_at"] is None
                or row["decided_at"] <= row["completed_at"]):
            raise HTTPException(409, "Deze advieskeuze kan niet aan deze Paper-aankoop worden gekoppeld")

    async def link_order(self, *, user_id: int, decision_id: str,
                         market_id: int, order_id: int) -> None:
        await self.session.execute(text("""
            INSERT INTO finn_advice_trade_links(user_id,decision_id,order_id,market_id)
            VALUES (:user_id,:decision_id,:order_id,:market_id)
        """), {"user_id": user_id, "decision_id": decision_id,
                "order_id": order_id, "market_id": market_id})

    async def verify_replay_link(self, *, user_id: int, decision_id: str,
                                 order_id: int) -> None:
        row = (await self.session.execute(text("""
            SELECT 1 FROM finn_advice_trade_links
            WHERE user_id=:user_id AND decision_id=:decision_id AND order_id=:order_id
        """), {"user_id": user_id, "decision_id": decision_id,
                "order_id": order_id})).first()
        if row is None:
            raise HTTPException(409, "Deze herhaling hoort bij een andere advieskeuze")
