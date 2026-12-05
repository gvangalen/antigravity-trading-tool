"""Owner-bound FINN memory offers and explicit Paper advice decisions."""

SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS ux_finn_v2_runs_owner_id
ON finn_v2_runs(user_id,id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_bot_orders_owner_id
ON bot_orders(user_id,id);

CREATE TABLE IF NOT EXISTS finn_memory_candidates (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_run_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    candidate_text TEXT NOT NULL CHECK (char_length(candidate_text) BETWEEN 1 AND 240),
    text_hash TEXT NOT NULL CHECK (char_length(text_hash)=64),
    status TEXT NOT NULL DEFAULT 'offered'
      CHECK (status IN ('offered','proposed','confirmed','dismissed','expired')),
    proposal_id TEXT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '30 days'),
    decided_at TIMESTAMPTZ NULL,
    FOREIGN KEY (user_id,source_run_id)
      REFERENCES finn_v2_runs(user_id,id) ON DELETE CASCADE,
    UNIQUE (user_id,source_run_id,text_hash)
);
CREATE INDEX IF NOT EXISTS ix_finn_memory_candidates_owner_status
ON finn_memory_candidates(user_id,status,created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS ux_finn_memory_candidates_owner_id
ON finn_memory_candidates(user_id,id);

CREATE TABLE IF NOT EXISTS finn_memory_items (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_candidate_id TEXT NULL REFERENCES finn_memory_candidates(id) ON DELETE SET NULL,
    saved_text TEXT NOT NULL CHECK (char_length(saved_text) BETWEEN 1 AND 1000),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','withdrawn')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    withdrawn_at TIMESTAMPTZ NULL,
    UNIQUE (user_id,source_candidate_id)
);
CREATE INDEX IF NOT EXISTS ix_finn_memory_items_owner_active
ON finn_memory_items(user_id,status,updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS ux_finn_memory_items_owner_active_text
ON finn_memory_items(user_id,lower(saved_text)) WHERE status='active';

-- The profile JSON remains the source FINN reads. If any existing profile
-- writer removes a managed line, retire the corresponding item atomically.
CREATE OR REPLACE FUNCTION finn_retire_removed_memory_items()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.ai_preferences IS DISTINCT FROM NEW.ai_preferences THEN
        UPDATE finn_memory_items AS item
        SET status='withdrawn',saved_text='[redacted]',
            version=item.version+1,updated_at=NOW(),withdrawn_at=NOW()
        WHERE item.user_id=NEW.id AND item.status='active'
          AND NOT EXISTS (
            SELECT 1 FROM regexp_split_to_table(
              COALESCE(NEW.ai_preferences->>'trader_context',''), E'\\n'
            ) AS line
            WHERE lower(btrim(line))=lower(item.saved_text)
          );
    END IF;
    RETURN NEW;
END;
$$;
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname='trg_finn_retire_removed_memory_items'
          AND tgrelid='users'::regclass AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_finn_retire_removed_memory_items
        AFTER UPDATE OF ai_preferences ON users
        FOR EACH ROW EXECUTE FUNCTION finn_retire_removed_memory_items();
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS finn_advice_decisions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_run_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    market_id BIGINT NOT NULL REFERENCES trading_markets(id),
    trading_pair TEXT NOT NULL CHECK (char_length(trading_pair) BETWEEN 3 AND 40),
    advice_snapshot TEXT NOT NULL CHECK (char_length(advice_snapshot) BETWEEN 1 AND 1000),
    evidence_hash TEXT NOT NULL CHECK (char_length(evidence_hash)=64),
    choice TEXT NOT NULL CHECK (choice IN ('consider','skip','depart')),
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 8 AND 128),
    -- A decision keeps its bounded evidence snapshot after old chat runs are
    -- pruned. The owner/run relation is checked when the decision is made.
    UNIQUE (user_id,idempotency_key),
    UNIQUE (user_id,source_run_id),
    UNIQUE (user_id,id)
);
CREATE INDEX IF NOT EXISTS ix_finn_advice_decisions_owner_market
ON finn_advice_decisions(user_id,market_id,decided_at DESC);

CREATE TABLE IF NOT EXISTS finn_advice_trade_links (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    decision_id TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    market_id BIGINT NOT NULL REFERENCES trading_markets(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id,decision_id),
    UNIQUE (user_id,order_id),
    FOREIGN KEY (user_id,decision_id)
      REFERENCES finn_advice_decisions(user_id,id) ON DELETE CASCADE,
    FOREIGN KEY (user_id,order_id)
      REFERENCES bot_orders(user_id,id) ON DELETE CASCADE
);
"""
