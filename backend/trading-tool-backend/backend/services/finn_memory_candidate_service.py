"""Owner-bound invitations to save an explicit preference from ordinary chat."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class FinnMemoryCandidateService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def offer(self, *, user_id: int, source_run_id: str,
                    conversation_id: str, candidate_text: str) -> dict | None:
        value = candidate_text.strip()
        if not value or len(value) > 240:
            return None
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        # Serialize offers for one owner and bind the invitation to the exact
        # current run. A second model result on retry cannot create a second
        # candidate for that run.
        owner = (await self.session.execute(text("""
            SELECT ai_preferences FROM users WHERE id=:user_id FOR UPDATE
        """), {"user_id": user_id})).mappings().one_or_none()
        if owner is None:
            return None
        source = (await self.session.execute(text("""
            SELECT conversation_id,status FROM finn_v2_runs
            WHERE id=:source_run_id AND user_id=:user_id
        """), {"source_run_id": source_run_id, "user_id": user_id})).mappings().one_or_none()
        if (source is None or source["conversation_id"] != conversation_id
                or source["status"] not in {"planned", "reasoning", "verifying"}):
            return None
        from backend.services.trader_profile_service import normalize_trader_context
        profile_text = normalize_trader_context((owner["ai_preferences"] or {}).get("trader_context"))
        if any(line.strip().casefold() == value.casefold() for line in profile_text.splitlines()):
            return None
        existing_item = (await self.session.execute(text("""
            SELECT 1 FROM finn_memory_items
            WHERE user_id=:user_id AND status='active'
              AND LOWER(saved_text)=LOWER(:candidate_text) LIMIT 1
        """), {"user_id": user_id, "candidate_text": value})).scalar_one_or_none()
        if existing_item is not None:
            return None
        existing = (await self.session.execute(text("""
            SELECT id,candidate_text,version,status,expires_at
            FROM finn_memory_candidates
            WHERE user_id=:user_id AND source_run_id=:source_run_id
            ORDER BY created_at ASC LIMIT 1
        """), {"user_id": user_id,
                "source_run_id": source_run_id})).mappings().one_or_none()
        if existing is not None:
            if (existing["candidate_text"] != value or existing["status"] != "offered"
                    or existing["expires_at"] <= datetime.now(timezone.utc)):
                return None
            return {"id": existing["id"], "text": value, "version": existing["version"]}
        recent_count = (await self.session.execute(text("""
            SELECT COUNT(*) FROM finn_memory_candidates
            WHERE user_id=:user_id AND created_at>=NOW()-INTERVAL '1 day'
        """), {"user_id": user_id})).scalar_one()
        if recent_count >= 10:
            return None
        candidate_id = "finn-memory-" + hashlib.sha256(
            f"{user_id}:{source_run_id}".encode("utf-8")
        ).hexdigest()[:32]
        result = await self.session.execute(text("""
            INSERT INTO finn_memory_candidates
              (id,user_id,source_run_id,conversation_id,candidate_text,text_hash)
            VALUES (:id,:user_id,:source_run_id,:conversation_id,:candidate_text,:text_hash)
            ON CONFLICT DO NOTHING
            RETURNING id,candidate_text,version,status,expires_at
        """), {"id": candidate_id, "user_id": user_id,
                "source_run_id": source_run_id, "conversation_id": conversation_id,
                "candidate_text": value, "text_hash": digest})
        row = result.mappings().one_or_none()
        if row is None:
            result = await self.session.execute(text("""
                SELECT id,candidate_text,version,status,expires_at
                FROM finn_memory_candidates
                WHERE id=:id AND user_id=:user_id AND source_run_id=:source_run_id
                  AND text_hash=:text_hash
            """), {"id": candidate_id, "user_id": user_id,
                    "source_run_id": source_run_id, "text_hash": digest})
            row = result.mappings().one_or_none()
        if (row is None or row["candidate_text"] != value or row["status"] != "offered"
                or row["expires_at"] <= datetime.now(timezone.utc)):
            return None
        return {"id": row["id"], "text": row["candidate_text"], "version": row["version"]}

    async def validate_acceptance(self, *, user_id: int, conversation_id: str,
                                  candidate_id: str, version: int, message: str) -> str:
        result = await self.session.execute(text("""
            SELECT candidate_text,version,status,expires_at
            FROM finn_memory_candidates
            WHERE id=:id AND user_id=:user_id AND conversation_id=:conversation_id
            FOR UPDATE
        """), {"id": candidate_id, "user_id": user_id, "conversation_id": conversation_id})
        row = result.mappings().one_or_none()
        if (row is None or row["status"] != "offered" or row["version"] != version
                or row["expires_at"] <= datetime.now(timezone.utc)
                or row["candidate_text"] != message.strip()):
            raise ValueError("memory_candidate_unavailable")
        return row["candidate_text"]

    async def preflight_execution(self, *, user_id: int, proposal_run_id: str,
                                  saved_note: str, context_update_mode: str) -> None:
        """Prevent a candidate from claiming ownership of an older profile line."""
        from backend.services.trader_profile_service import normalize_trader_context

        result = await self.session.execute(text("""
            SELECT client_context_json,conversation_id FROM finn_v2_runs
            WHERE id=:run_id AND user_id=:user_id
        """), {"run_id": proposal_run_id, "user_id": user_id})
        run = result.mappings().one_or_none()
        context = dict(run["client_context_json"] or {}) if run else {}
        candidate_id = context.get("memory_candidate_id")
        if context_update_mode != "append" and not isinstance(candidate_id, str):
            return
        note = normalize_trader_context(saved_note)
        if not isinstance(candidate_id, str) and "\n" in note:
            return
        version = context.get("memory_candidate_version")
        if (context_update_mode != "append" or not note or "\n" in note
                or len(note) > (240 if isinstance(candidate_id, str) else 1000)):
            raise ValueError("memory_candidate_profile_append_required")
        if isinstance(candidate_id, str):
            if not isinstance(version, int) or run is None:
                raise ValueError("memory_candidate_unavailable")
            candidate = (await self.session.execute(text("""
                SELECT version,status,expires_at FROM finn_memory_candidates
                WHERE id=:id AND user_id=:user_id AND conversation_id=:conversation_id
                FOR UPDATE
            """), {"id": candidate_id, "user_id": user_id,
                    "conversation_id": run["conversation_id"]})).mappings().one_or_none()
            if (candidate is None or candidate["status"] != "offered"
                    or candidate["version"] != version
                    or candidate["expires_at"] <= datetime.now(timezone.utc)):
                raise ValueError("memory_candidate_unavailable")
        user = (await self.session.execute(text("""
            SELECT ai_preferences FROM users WHERE id=:user_id FOR UPDATE
        """), {"user_id": user_id})).mappings().one_or_none()
        if user is None:
            raise ValueError("memory_candidate_unavailable")
        prior = normalize_trader_context((user["ai_preferences"] or {}).get("trader_context"))
        if any(line.strip().casefold() == note.casefold() for line in prior.splitlines()):
            raise ValueError("memory_candidate_already_in_profile")

    async def confirm_execution(self, *, user_id: int, proposal_run_id: str,
                                proposal_id: str, saved_note: str,
                                context_update_mode: str) -> None:
        result = await self.session.execute(text("""
            SELECT client_context_json,conversation_id FROM finn_v2_runs
            WHERE id=:run_id AND user_id=:user_id
        """), {"run_id": proposal_run_id, "user_id": user_id})
        row = result.mappings().one_or_none()
        context = dict(row["client_context_json"] or {}) if row else {}
        candidate_id = context.get("memory_candidate_id")
        version = context.get("memory_candidate_version")
        if context_update_mode != "append" and not isinstance(candidate_id, str):
            return
        from backend.services.trader_profile_service import normalize_trader_context
        note = normalize_trader_context(saved_note)
        if not isinstance(candidate_id, str) and "\n" in note:
            return
        if (context_update_mode != "append" or not note or "\n" in note
                or len(note) > (240 if isinstance(candidate_id, str) else 1000)):
            raise ValueError("memory_candidate_profile_append_required")
        confirmed_id = None
        if isinstance(candidate_id, str):
            if not isinstance(version, int) or row is None:
                raise ValueError("memory_candidate_unavailable")
            updated = await self.session.execute(text("""
                UPDATE finn_memory_candidates SET status='confirmed',proposal_id=:proposal_id,
                    candidate_text='[redacted]',
                    version=version+1,updated_at=NOW(),decided_at=NOW()
                WHERE id=:id AND user_id=:user_id AND conversation_id=:conversation_id
                  AND status='offered' AND version=:version AND expires_at>NOW()
                RETURNING id
            """), {"proposal_id": proposal_id, "id": candidate_id,
                    "user_id": user_id, "conversation_id": row["conversation_id"],
                    "version": version})
            confirmed_id = updated.scalar_one_or_none()
            if confirmed_id is None:
                raise ValueError("memory_candidate_unavailable")
        await self.session.execute(text("""
            INSERT INTO finn_memory_items
              (id,user_id,source_candidate_id,saved_text)
            VALUES (:id,:user_id,:source_candidate_id,:saved_text)
            ON CONFLICT DO NOTHING
        """), {"id": f"finn-memory-item-{uuid.uuid4().hex}", "user_id": user_id,
                "source_candidate_id": confirmed_id, "saved_text": note})

    async def get(self, *, user_id: int, candidate_id: str) -> dict:
        row = (await self.session.execute(text("""
            SELECT id,candidate_text,version,status,expires_at
            FROM finn_memory_candidates WHERE id=:id AND user_id=:user_id
        """), {"id": candidate_id, "user_id": user_id})).mappings().one_or_none()
        if row is None:
            raise LookupError("memory_candidate_not_found")
        status = row["status"]
        if status == "offered" and row["expires_at"] <= datetime.now(timezone.utc):
            status = "expired"
        return {"id": row["id"], "text": row["candidate_text"],
                "version": row["version"], "status": status}

    async def dismiss(self, *, user_id: int, candidate_id: str, version: int) -> dict:
        row = (await self.session.execute(text("""
            UPDATE finn_memory_candidates
            SET status='dismissed',candidate_text='[redacted]',
                version=version+1,updated_at=NOW(),decided_at=NOW()
            WHERE id=:id AND user_id=:user_id AND status='offered'
              AND version=:version AND expires_at>NOW()
            RETURNING id,version
        """), {"id": candidate_id, "user_id": user_id,
                "version": version})).mappings().one_or_none()
        if row is None:
            raise ValueError("memory_candidate_unavailable")
        await self.session.commit()
        return {"id": row["id"], "version": row["version"], "status": "dismissed"}

    async def list_items(self, *, user_id: int, offset: int = 0) -> list[dict]:
        rows = (await self.session.execute(text("""
            SELECT id,saved_text,version,created_at,updated_at
            FROM finn_memory_items
            WHERE user_id=:user_id AND status='active'
            ORDER BY updated_at DESC,id DESC LIMIT 51 OFFSET :offset
        """), {"user_id": user_id, "offset": offset})).mappings().all()
        return [dict(row) for row in rows]

    async def change_item(self, *, user_id: int, item_id: str,
                          version: int, new_text: str | None) -> dict:
        from backend.infrastructure.repositories.user_repository import UserRepository
        from backend.services.trader_profile_service import normalize_trader_context

        note = normalize_trader_context(new_text) if new_text is not None else None
        if note is not None and (not note or "\n" in note or len(note) > 1000):
            raise ValueError("memory_item_text_invalid")
        user_row = (await self.session.execute(text("""
            SELECT ai_preferences FROM users WHERE id=:user_id FOR UPDATE
        """), {"user_id": user_id})).mappings().one_or_none()
        item = (await self.session.execute(text("""
            SELECT saved_text,version,status FROM finn_memory_items
            WHERE id=:id AND user_id=:user_id FOR UPDATE
        """), {"id": item_id, "user_id": user_id})).mappings().one_or_none()
        if (user_row is None or item is None or item["status"] != "active"
                or item["version"] != version):
            raise ValueError("memory_item_unavailable")
        prior = normalize_trader_context((user_row["ai_preferences"] or {}).get("trader_context"))
        lines = prior.splitlines()
        matches = [index for index, line in enumerate(lines)
                   if line.strip().casefold() == item["saved_text"].casefold()]
        if len(matches) != 1:
            raise ValueError("memory_item_profile_changed")
        if note is not None and any(
            line.strip().casefold() == note.casefold() for index, line in enumerate(lines)
            if index not in matches
        ):
            raise ValueError("memory_item_duplicate")
        if matches:
            if note is None:
                del lines[matches[0]]
            else:
                lines[matches[0]] = note
            combined = "\n".join(lines)
            if len(combined) > 1000:
                raise ValueError("profile_context_too_long")
        if note is None:
            result = await self.session.execute(text("""
                UPDATE finn_memory_items
                SET status='withdrawn',saved_text='[redacted]',version=version+1,
                    updated_at=NOW(),withdrawn_at=NOW()
                WHERE id=:id AND user_id=:user_id AND status='active' AND version=:version
                RETURNING version
            """), {"id": item_id, "user_id": user_id, "version": version})
        else:
            result = await self.session.execute(text("""
                UPDATE finn_memory_items
                SET saved_text=:note,version=version+1,updated_at=NOW()
                WHERE id=:id AND user_id=:user_id AND status='active' AND version=:version
                RETURNING version
            """), {"id": item_id, "user_id": user_id, "version": version,
                    "note": note})
        new_version = result.scalar_one_or_none()
        if new_version is None:
            raise ValueError("memory_item_unavailable")
        # Update the item first: the users trigger retires only items absent
        # from the new profile. The two writes commit in one transaction.
        await UserRepository(self.session).update_ai_preferences(
            user_id, {"trader_context": combined}, commit=False,
        )
        await self.session.commit()
        return {"id": item_id, "version": new_version,
                "status": "active" if note is not None else "withdrawn",
                **({"text": note} if note is not None else {})}
