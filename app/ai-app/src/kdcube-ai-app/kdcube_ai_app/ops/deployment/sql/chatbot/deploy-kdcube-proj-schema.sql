-- =========================================
-- deploy-chatbot.sql
-- =========================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA IF NOT EXISTS <SCHEMA>;

CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_messages (
                                                      id               BIGSERIAL PRIMARY KEY,
                                                      user_id          TEXT NOT NULL,
                                                      bundle_id        TEXT,
                                                      agent_id         TEXT,                           -- owning agent; NULL when no agent_id is provided
                                                      conversation_id  TEXT NOT NULL,
                                                      message_id       TEXT,                           -- ConversationStore id; present for artifacts
                                                      role             TEXT NOT NULL,                  -- 'user' | 'assistant' | 'artifact'
                                                      text             TEXT NOT NULL,
                                                      hosted_uri           TEXT NOT NULL,
                                                      ts               TIMESTAMPTZ NOT NULL DEFAULT now(),
    ttl_days         INT NOT NULL DEFAULT 365,
    user_type        TEXT NOT NULL DEFAULT 'anonymous',
    tags             TEXT[] NOT NULL DEFAULT '{}',
    embedding        VECTOR(1536),
    turn_id          TEXT,
    anchors_text     TEXT NOT NULL DEFAULT '',
    search_tsv       TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple',  coalesce(anchors_text, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(text,         '')), 'B')
    ) STORED
    );

-- Idempotent column upgrades for existing deployments
-- (agent_id retrofit for existing schemas lives in the temporary
--  conv-messages-agent-id.sql migration, applied before this provision.)
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = '<SCHEMA>' AND table_name = 'conv_messages'
      AND column_name = 'anchors_text'
  ) THEN
    ALTER TABLE <SCHEMA>.conv_messages
      ADD COLUMN anchors_text TEXT NOT NULL DEFAULT '';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = '<SCHEMA>' AND table_name = 'conv_messages'
      AND column_name = 'search_tsv'
  ) THEN
    ALTER TABLE <SCHEMA>.conv_messages
      ADD COLUMN search_tsv TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple',  coalesce(anchors_text, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(text,         '')), 'B')
      ) STORED;
  END IF;
END $$;

-- Handle historical rename of table column s3_uri -> hosted_uri
DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = '<SCHEMA>'
      AND table_name = 'conv_messages'
      AND column_name = 's3_uri'
  ) AND NOT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = '<SCHEMA>'
      AND table_name = 'conv_messages'
      AND column_name = 'hosted_uri'
  ) THEN
    ALTER TABLE <SCHEMA>.conv_messages
      RENAME COLUMN s3_uri TO hosted_uri;
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_user_conversation_ts
  ON <SCHEMA>.conv_messages (user_id, conversation_id, ts DESC);

-- 0.2) Helpful indexes
CREATE INDEX IF NOT EXISTS conv_messages_bundle_id_idx
  ON <SCHEMA>.conv_messages (bundle_id);

-- If you often combine with user & conversation scope:
CREATE INDEX IF NOT EXISTS conv_messages_user_conv_bundle_ts_idx
  ON <SCHEMA>.conv_messages (user_id, conversation_id, bundle_id, ts DESC);

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_user_conv_turn
  ON <SCHEMA>.conv_messages (user_id, conversation_id, turn_id);

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_user_type_ts
  ON <SCHEMA>.conv_messages (user_type, ts DESC);

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_tags
  ON <SCHEMA>.conv_messages USING GIN (tags);

-- speed up recency & scope
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cm_scope_time ON <SCHEMA>.conv_messages
  (user_id, conversation_id, role, ts DESC);

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cm_text_trgm
ON <SCHEMA>.conv_messages USING gin (text gin_trgm_ops);

-- BM25-style lexical (anchors A, body B); see anchors_text + search_tsv columns above
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cm_search_tsv
ON <SCHEMA>.conv_messages USING gin (search_tsv);

-- ANN (embeddings)
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_embedding
  ON <SCHEMA>.conv_messages USING ivfflat (embedding vector_cosine_ops) WITH (lists=100);

-- Handle historical rename of view column s3_uri -> hosted_uri
DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = '<SCHEMA>'
      AND table_name = 'conv_messages_expired'
      AND column_name = 's3_uri'
  ) THEN
    ALTER VIEW <SCHEMA>.conv_messages_expired
      RENAME COLUMN s3_uri TO hosted_uri;
  END IF;
END $$;

CREATE OR REPLACE VIEW <SCHEMA>.conv_messages_expired AS
SELECT * FROM <SCHEMA>.conv_messages
WHERE ts + (ttl_days || ' days')::interval < now();

CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_track_tickets (
                                                           ticket_id   TEXT PRIMARY KEY,
                                                           user_id     TEXT NOT NULL,
                                                           conversation_id TEXT NOT NULL,
                                                           turn_id     TEXT,
                                                           title       TEXT NOT NULL,
                                                           description TEXT NOT NULL DEFAULT '',
                                                           status      TEXT NOT NULL DEFAULT 'open',
                                                           priority    SMALLINT NOT NULL DEFAULT 3,
                                                           assignee    TEXT,
                                                           tags        TEXT[] NOT NULL DEFAULT '{}',
                                                           created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    embedding   VECTOR(1536),
    data JSONB NOT NULL DEFAULT '{}'::jsonb
    );
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_tickets_status
  ON <SCHEMA>.conv_track_tickets (status, priority DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_tickets_embedding
  ON <SCHEMA>.conv_track_tickets USING ivfflat (embedding vector_cosine_ops) WITH (lists=50);

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_tickets_conv_user
  ON <SCHEMA>.conv_track_tickets (conversation_id, user_id, updated_at DESC);  -- NEW

CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_tickets_turn
  ON <SCHEMA>.conv_track_tickets (turn_id);


CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_artifact_edges (
                                                            from_id    BIGINT NOT NULL REFERENCES <SCHEMA>.conv_messages(id) ON DELETE CASCADE,
    to_id      BIGINT NOT NULL REFERENCES <SCHEMA>.conv_messages(id) ON DELETE CASCADE,
    policy     TEXT   NOT NULL DEFAULT 'none',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (from_id, to_id)
    );

-- (edges)
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_edge_from_id ON <SCHEMA>.conv_artifact_edges (from_id);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_edge_to_id   ON <SCHEMA>.conv_artifact_edges (to_id);

-- One conversation-state row per (user, conversation). The row registers a
-- conversation (owner, application) for Connection Hub, and inserts use
-- ON CONFLICT DO NOTHING against this index, so two first writers can no longer
-- create two rows. Before the index exists, older duplicate state rows are
-- removed (the newest is kept; readers already read only the newest), except a
-- row an artifact edge references; if such a duplicate remains the index is not
-- created and a warning names the schema, and inserts keep the old behaviour.
DO $$
BEGIN
  IF to_regclass('<SCHEMA>.idx_<SCHEMA>_conv_state_one') IS NULL THEN
    DELETE FROM <SCHEMA>.conv_messages d
    USING (
      SELECT id,
             row_number() OVER (PARTITION BY user_id, conversation_id ORDER BY ts DESC, id DESC) AS rn
      FROM <SCHEMA>.conv_messages
      WHERE role = 'artifact' AND tags @> ARRAY['artifact:conversation.state']::text[]
    ) ranked
    WHERE d.id = ranked.id
      AND ranked.rn > 1
      AND NOT EXISTS (
        SELECT 1 FROM <SCHEMA>.conv_artifact_edges e WHERE e.from_id = d.id OR e.to_id = d.id
      );
    IF EXISTS (
      SELECT 1
      FROM <SCHEMA>.conv_messages
      WHERE role = 'artifact' AND tags @> ARRAY['artifact:conversation.state']::text[]
      GROUP BY user_id, conversation_id
      HAVING COUNT(*) > 1
    ) THEN
      RAISE WARNING 'conversation-state rows referenced by artifact edges are duplicated in schema <SCHEMA>; one-state-row index not created';
    ELSE
      CREATE UNIQUE INDEX idx_<SCHEMA>_conv_state_one
        ON <SCHEMA>.conv_messages (user_id, conversation_id)
        WHERE role = 'artifact' AND tags @> ARRAY['artifact:conversation.state']::text[];
    END IF;
  END IF;
END $$;

-- === cold tier ledger ===
-- One row per archived batch. Hot rows are deleted only after the batch is
-- read back and matches its manifest (state 'verified' -> 'pruned').
CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_archive_batches (
    batch_id     TEXT PRIMARY KEY,
    day          DATE NOT NULL,
    row_count    INTEGER NOT NULL,
    min_id       BIGINT NOT NULL,
    max_id       BIGINT NOT NULL,
    min_ts       TIMESTAMPTZ,
    max_ts       TIMESTAMPTZ,
    part_key     TEXT NOT NULL,
    manifest_key TEXT NOT NULL,
    sha256       TEXT,
    state        TEXT NOT NULL CHECK (state IN ('written', 'verified', 'pruned', 'retired')),
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_archive_state ON <SCHEMA>.conv_archive_batches (state, day);

-- Which conversations each archived batch holds, so listing archived
-- conversations reads only this table and opening one reads only the parts
-- that hold it. Rows of a batch count only while the batch is 'pruned'.
CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_archive_conversations (
    batch_id        TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    bundle_id       TEXT NOT NULL DEFAULT '',
    agent_id        TEXT NOT NULL DEFAULT '',
    row_count       INTEGER NOT NULL,
    min_ts          TIMESTAMPTZ NOT NULL,
    max_ts          TIMESTAMPTZ NOT NULL,
    expires_at      TIMESTAMPTZ,
    start_min_ts    TIMESTAMPTZ,
    start_last_ts   TIMESTAMPTZ,
    start_last_text TEXT,
    PRIMARY KEY (batch_id, user_id, conversation_id, bundle_id, agent_id)
    );
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_archive_conv_user ON <SCHEMA>.conv_archive_conversations (user_id, max_ts);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_archive_conv_app_age
    ON <SCHEMA>.conv_archive_conversations (bundle_id, min_ts);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_app_age
    ON <SCHEMA>.conv_messages (bundle_id, ts);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_archive_conv_conversation ON <SCHEMA>.conv_archive_conversations (user_id, conversation_id);
-- Each conversation start with its own expiry (a scope can mix TTLs), so the
-- list never shows an expired start. Added after the table first shipped.
ALTER TABLE <SCHEMA>.conv_archive_conversations ADD COLUMN IF NOT EXISTS start_ts_list      TIMESTAMPTZ[];
ALTER TABLE <SCHEMA>.conv_archive_conversations ADD COLUMN IF NOT EXISTS start_expires_list TIMESTAMPTZ[];
ALTER TABLE <SCHEMA>.conv_archive_conversations ADD COLUMN IF NOT EXISTS start_text_list    TEXT[];

-- Every explicit conversation deletion: who, when, what and how much. The row
-- is written before anything is deleted and finishes 'completed' or 'failed'.
CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_archive_deletions (
    deletion_id  TEXT PRIMARY KEY,
    actor        TEXT NOT NULL,
    reason       TEXT,
    scope        JSONB NOT NULL,
    state        TEXT NOT NULL DEFAULT 'started' CHECK (state IN ('started', 'completed', 'failed')),
    hot_rows     INTEGER NOT NULL DEFAULT 0,
    body_objects INTEGER NOT NULL DEFAULT 0,
    cold_rows    INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
    );

-- An open whole-conversation deletion marks a conversation that is being
-- deleted. While one exists the conversation is hidden and frozen (no turn
-- token, no capability seeding); the resume job finishes the deletion.
-- Only open rows are indexed, so the check stays cheap however long the
-- deletion history grows.
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_deletions_open
    ON <SCHEMA>.conv_archive_deletions ((scope->>'user_id'), (scope->>'conversation_id'))
    WHERE state IN ('started', 'failed');
-- Every deletion of a conversation, to tell whether a queued message predates it.
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_deletions_conversation
    ON <SCHEMA>.conv_archive_deletions ((scope->>'user_id'), (scope->>'conversation_id'), created_at);

-- Every stored object a deletion removes: a message body or an attachment.
-- All of a deletion's objects are planned here before the first is deleted,
-- then marked one by one, 'deleted' or 'absent' (already gone). A deletion
-- is 'completed' only when none of its objects is still 'planned'; a rerun
-- finishes the planned objects of the earlier, unfinished one first.
CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_archive_deletion_objects (
    deletion_id TEXT NOT NULL REFERENCES <SCHEMA>.conv_archive_deletions (deletion_id) ON DELETE CASCADE,
    key         TEXT NOT NULL,              -- the storage path, or a body's hosted URI
    kind        TEXT NOT NULL CONSTRAINT conv_deletion_object_kind CHECK (kind IN ('attachment', 'body', 'archive')),
    size        BIGINT,                     -- bytes, when the listing gave it
    sha256      TEXT,                       -- when known
    state       TEXT NOT NULL DEFAULT 'planned' CHECK (state IN ('planned', 'deleted', 'absent')),
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),  -- planned, then when it was marked
    PRIMARY KEY (deletion_id, key)
    );
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_conv_deletion_objects_planned
    ON <SCHEMA>.conv_archive_deletion_objects (deletion_id) WHERE state = 'planned';
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = '<SCHEMA>.conv_archive_deletion_objects'::regclass
          AND conname = 'conv_archive_deletion_objects_kind_check'
    ) THEN
        ALTER TABLE <SCHEMA>.conv_archive_deletion_objects
            DROP CONSTRAINT IF EXISTS conv_archive_deletion_objects_kind_check;
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = '<SCHEMA>.conv_archive_deletion_objects'::regclass
              AND conname = 'conv_deletion_object_kind'
        ) THEN
            ALTER TABLE <SCHEMA>.conv_archive_deletion_objects
                ADD CONSTRAINT conv_deletion_object_kind CHECK (kind IN ('attachment', 'body', 'archive'));
        END IF;
    END IF;
END $$;

-- ---------- User memory (stable, consented facts/preferences) ----------
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_memory (
                                                    id            BIGSERIAL PRIMARY KEY,
                                                    user_id       TEXT NOT NULL,
                                                    fact          TEXT NOT NULL,
                                                    source        TEXT NOT NULL DEFAULT 'user_said',        -- 'user_said' | 'system' | 'import' | ...
                                                    strength      REAL NOT NULL DEFAULT 0.90,               -- 0..1, decay/refresh over time
                                                    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ,
    embedding     VECTOR(1536),
    tags          TEXT[] NOT NULL DEFAULT '{}'
    );
-- fast filters
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_um_user_created   ON <SCHEMA>.user_memory (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_um_user_lastseen  ON <SCHEMA>.user_memory (user_id, last_seen_at DESC);
-- hybrid search
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_um_fact_tsv       ON <SCHEMA>.user_memory USING gin (to_tsvector('simple', fact));
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_um_tags_gin       ON <SCHEMA>.user_memory USING gin (tags);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_um_emb_ivf        ON <SCHEMA>.user_memory USING ivfflat (embedding vector_cosine_ops) WITH (lists=50);

-- ---------- Cross-conversation user memory v1 ----------
-- Current aggregate row. Evidence lives in user_memory_events.
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_memory_entries (
    id                  TEXT PRIMARY KEY,
    tenant              TEXT NOT NULL,
    project             TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    bundle_id           TEXT NOT NULL DEFAULT '',
    canonical_key       TEXT NOT NULL,
    memory              TEXT NOT NULL,
    context             TEXT NOT NULL DEFAULT '',
    kind                TEXT NOT NULL DEFAULT 'fact',
    status              TEXT NOT NULL DEFAULT 'active',
    visibility          TEXT NOT NULL DEFAULT 'user',
    visible_to_user     BOOLEAN NOT NULL DEFAULT TRUE,
    labels              TEXT[] NOT NULL DEFAULT '{}',
    keywords            TEXT[] NOT NULL DEFAULT '{}',
    pinned              BOOLEAN NOT NULL DEFAULT FALSE,
    search_text         TEXT NOT NULL DEFAULT '',
    search_tsv          TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', coalesce(search_text, ''))) STORED,
    embedding           VECTOR(1536),
    embedding_model     TEXT NOT NULL DEFAULT '',
    evidence_count      INTEGER NOT NULL DEFAULT 0,
    update_count        INTEGER NOT NULL DEFAULT 0,
    confirmation_count  INTEGER NOT NULL DEFAULT 0,
    contradiction_count INTEGER NOT NULL DEFAULT 0,
    positive_weight     DOUBLE PRECISION NOT NULL DEFAULT 0,
    negative_weight     DOUBLE PRECISION NOT NULL DEFAULT 0,
    confidence_score    DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    importance_score    DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    freshness_score     DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    salience_score      DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    confirmation_rate   DOUBLE PRECISION NOT NULL DEFAULT 0,
    tier                INTEGER NOT NULL DEFAULT 3,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_event_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_confirmed_at   TIMESTAMPTZ,
    source              JSONB NOT NULL DEFAULT '{}'::jsonb,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    revision            INTEGER NOT NULL DEFAULT 1,
    merged_into_id      TEXT REFERENCES <SCHEMA>.user_memory_entries(id)
);

CREATE TABLE IF NOT EXISTS <SCHEMA>.user_memory_events (
    id              TEXT PRIMARY KEY,
    memory_id       TEXT NOT NULL REFERENCES <SCHEMA>.user_memory_entries(id) ON DELETE CASCADE,
    tenant          TEXT NOT NULL,
    project         TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    bundle_id       TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    turn_id         TEXT NOT NULL DEFAULT '',
    event_type      TEXT NOT NULL,
    signal_text     TEXT NOT NULL DEFAULT '',
    context         TEXT NOT NULL DEFAULT '',
    originator      TEXT NOT NULL DEFAULT 'agent',
    confidence      DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    importance      DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    labels          TEXT[] NOT NULL DEFAULT '{}',
    keywords        TEXT[] NOT NULL DEFAULT '{}',
    source          JSONB NOT NULL DEFAULT '{}'::jsonb,
    metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
    idempotency_key TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE <SCHEMA>.user_memory_events
  ADD COLUMN IF NOT EXISTS idempotency_key TEXT NOT NULL DEFAULT '';

ALTER TABLE <SCHEMA>.user_memory_entries
  ADD COLUMN IF NOT EXISTS pinned BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS <SCHEMA>.user_memory_aliases (
    memory_id  TEXT NOT NULL REFERENCES <SCHEMA>.user_memory_entries(id) ON DELETE CASCADE,
    alias_type TEXT NOT NULL,
    value      TEXT NOT NULL,
    weight     DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (memory_id, alias_type, value)
);

-- User-scoped maintenance artifact registry.
-- The artifact bytes still live in the bundle storage that created them; this
-- table makes jobs/snapshots discoverable from any bundle allowed to inspect
-- all memories for the same user.
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_memory_maintenance_artifacts (
    id                TEXT PRIMARY KEY,
    tenant            TEXT NOT NULL,
    project           TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    bundle_id         TEXT NOT NULL DEFAULT '',
    artifact_type     TEXT NOT NULL,
    artifact_id       TEXT NOT NULL,
    scope_filter      TEXT NOT NULL DEFAULT 'current_bundle',
    status            TEXT NOT NULL DEFAULT '',
    storage_bundle_id TEXT NOT NULL DEFAULT '',
    summary           JSONB NOT NULL DEFAULT '{}'::jsonb,
    artifacts         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_canonical
  ON <SCHEMA>.user_memory_entries (tenant, project, user_id, canonical_key)
  WHERE merged_into_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_scope
  ON <SCHEMA>.user_memory_entries (tenant, project, user_id, status, tier, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_hotset
  ON <SCHEMA>.user_memory_entries (tenant, project, user_id, status, tier, pinned DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_visible
  ON <SCHEMA>.user_memory_entries (tenant, project, user_id, visible_to_user, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_labels
  ON <SCHEMA>.user_memory_entries USING GIN (labels);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_keywords
  ON <SCHEMA>.user_memory_entries USING GIN (keywords);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_tsv
  ON <SCHEMA>.user_memory_entries USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_entries_embedding
  ON <SCHEMA>.user_memory_entries USING ivfflat (embedding vector_cosine_ops) WITH (lists=50);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_events_scope
  ON <SCHEMA>.user_memory_events (tenant, project, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_events_scope_bundle
  ON <SCHEMA>.user_memory_events (tenant, project, user_id, bundle_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_events_memory
  ON <SCHEMA>.user_memory_events (memory_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_events_idempotency
  ON <SCHEMA>.user_memory_events (tenant, project, user_id, idempotency_key)
  WHERE idempotency_key <> '';
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_aliases_value
  ON <SCHEMA>.user_memory_aliases (alias_type, value);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_maintenance_scope
  ON <SCHEMA>.user_memory_maintenance_artifacts (tenant, project, user_id, artifact_type, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_maintenance_scope_bundle
  ON <SCHEMA>.user_memory_maintenance_artifacts (tenant, project, user_id, bundle_id, artifact_type, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_<SCHEMA>_user_memory_maintenance_artifact
  ON <SCHEMA>.user_memory_maintenance_artifacts (tenant, project, user_id, artifact_type, artifact_id);

-- ---------- Turn-level preferences extracted from NL (assertions + exceptions) ----------
CREATE TABLE IF NOT EXISTS <SCHEMA>.conv_prefs (
                                                   id               BIGSERIAL PRIMARY KEY,
                                                   user_id          TEXT NOT NULL,
                                                   conversation_id  TEXT NOT NULL,
                                                   turn_id          TEXT,
                                                   key              TEXT NOT NULL,                 -- dotted key, e.g., 'focus.edr'
                                                   value_json       JSONB,                         -- arbitrary JSON
                                                   desired          BOOLEAN NOT NULL DEFAULT TRUE, -- positive/negative rule
                                                   scope            TEXT NOT NULL DEFAULT 'conversation', -- 'conversation' | 'user'
                                                   confidence       REAL NOT NULL DEFAULT 0.60,
                                                   reason           TEXT NOT NULL DEFAULT 'nl-extracted',
                                                   ts               TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at       TIMESTAMPTZ,
    tags             TEXT[] NOT NULL DEFAULT '{}'
    );
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cp_user_conv_key_ts
  ON <SCHEMA>.conv_prefs (user_id, conversation_id, key, ts DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cp_scope_ts
  ON <SCHEMA>.conv_prefs (scope, ts DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cp_value_gin
  ON <SCHEMA>.conv_prefs USING gin (value_json);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_cp_tags_gin
  ON <SCHEMA>.conv_prefs USING gin (tags);

-- ---------- Persistent user-scoped bundle props (non-secret) ----------
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_bundle_props (
    user_id    TEXT NOT NULL,
    bundle_id  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    subsystem  TEXT NOT NULL DEFAULT 'bundle',
    PRIMARY KEY (user_id, bundle_id, key)
);
ALTER TABLE <SCHEMA>.user_bundle_props
  ADD COLUMN IF NOT EXISTS subsystem TEXT NOT NULL DEFAULT 'bundle';
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_ubp_user_bundle_updated
  ON <SCHEMA>.user_bundle_props (user_id, bundle_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_ubp_bundle_updated
  ON <SCHEMA>.user_bundle_props (bundle_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_ubp_subsystem_updated
  ON <SCHEMA>.user_bundle_props (user_id, subsystem, bundle_id, key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_ubp_value_gin
  ON <SCHEMA>.user_bundle_props USING gin (value_json);

-- ---------- Agentic instructions (stored, versioned instruction sets) ----------
-- The agentic_config store: one row per (instruction_id, version); versions are
-- IMMUTABLE (an edit inserts the next version) so an agent pinned to
-- instr:custom:<id>:<n> never shifts. Rows carry provenance; writes are
-- admin-gated at the service layer. items = the ordered composer-token list;
-- body_ref is reserved for offloading oversized literal bodies to bundle storage.
CREATE TABLE IF NOT EXISTS <SCHEMA>.agentic_instructions (
    instruction_id TEXT NOT NULL,
    version        INT  NOT NULL,
    name           TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    items          JSONB NOT NULL,
    tags           TEXT[] NOT NULL DEFAULT '{}',
    signals        TEXT[] NOT NULL DEFAULT '{}',
    body_ref       TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by     TEXT NOT NULL DEFAULT '',
    updated_at     TIMESTAMPTZ,
    PRIMARY KEY (instruction_id, version)
);
ALTER TABLE <SCHEMA>.agentic_instructions
  ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE <SCHEMA>.agentic_instructions
  ADD COLUMN IF NOT EXISTS signals TEXT[] NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_agentic_instructions_status
  ON <SCHEMA>.agentic_instructions (instruction_id, status);

-- ---------- RAG index (hybrid: vector + BM25 + filters) ----------
CREATE TABLE IF NOT EXISTS <SCHEMA>.rag_chunks (
                                                   id          BIGSERIAL PRIMARY KEY,
                                                   corpus      TEXT NOT NULL,                 -- logical collection id (e.g., 'docs', 'faq', 'tickets')
                                                   source_id   TEXT,                          -- per-document/source identifier
                                                   chunk       TEXT NOT NULL,
                                                   chunk_sha1  TEXT NOT NULL,
                                                   metadata    JSONB NOT NULL DEFAULT '{}',   -- {url, title, product_id, section, ...}
                                                   created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ,
    embedding   VECTOR(1536)
    );
CREATE UNIQUE INDEX IF NOT EXISTS idx_<SCHEMA>_rag_uni
  ON <SCHEMA>.rag_chunks (corpus, source_id, chunk_sha1);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_rag_corpus_created
  ON <SCHEMA>.rag_chunks (corpus, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_rag_meta_gin
  ON <SCHEMA>.rag_chunks USING gin (metadata);
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_rag_chunk_tsv
  ON <SCHEMA>.rag_chunks USING gin (to_tsvector('english', chunk));
CREATE INDEX IF NOT EXISTS idx_<SCHEMA>_rag_emb_ivf
  ON <SCHEMA>.rag_chunks USING ivfflat (embedding vector_cosine_ops) WITH (lists=500);
CREATE OR REPLACE VIEW <SCHEMA>.rag_chunks_active AS
SELECT * FROM <SCHEMA>.rag_chunks
WHERE expires_at IS NULL OR expires_at > now();

-- =========================================
-- ECONOMICS TABLES (tenant/project-scoped)
-- =========================================

-- =========================================
-- Common updated_at trigger function
-- =========================================
CREATE OR REPLACE FUNCTION <SCHEMA>.update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_cp_user_bundle_props_updated_at ON <SCHEMA>.user_bundle_props;
CREATE TRIGGER trg_cp_user_bundle_props_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_bundle_props
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- USER PLAN OVERRIDES (temporary plan quota overrides)
--  - expires
--  - does NOT store lifetime credits
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_plan_overrides (
    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,

    -- Tier Override Limits (NULL = use base plan)
    max_concurrent     INTEGER DEFAULT NULL,
    requests_per_day   INTEGER DEFAULT NULL,
    requests_per_month INTEGER DEFAULT NULL,
    total_requests     INTEGER DEFAULT NULL,
    tokens_per_hour    BIGINT  DEFAULT NULL,
    tokens_per_day     BIGINT  DEFAULT NULL,
    tokens_per_month   BIGINT  DEFAULT NULL,

    -- Expiry
    expires_at TIMESTAMPTZ DEFAULT NULL,

    -- Optional grant tracking (separate from credits purchases!)
    grant_id         VARCHAR(255) DEFAULT NULL,
    grant_amount_usd NUMERIC(10, 2) DEFAULT NULL,
    grant_notes      TEXT DEFAULT NULL,

    -- Status + metadata
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    PRIMARY KEY (tenant, project, user_id)
);

COMMENT ON TABLE <SCHEMA>.user_plan_overrides IS
  'Temporary plan overrides (admin grants). Expires via expires_at.';

CREATE INDEX IF NOT EXISTS idx_cp_upo_lookup
  ON <SCHEMA>.user_plan_overrides(tenant, project, user_id)
  WHERE active = TRUE;

CREATE INDEX IF NOT EXISTS idx_cp_upo_expires
  ON <SCHEMA>.user_plan_overrides(expires_at)
  WHERE active = TRUE AND expires_at IS NOT NULL;

DROP TRIGGER IF EXISTS trg_cp_upo_updated_at ON <SCHEMA>.user_plan_overrides;
CREATE TRIGGER trg_cp_upo_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_plan_overrides
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- USER LIFETIME CREDITS (personal funds)
--  - NEVER expire
--  - deplete on use
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_lifetime_credits (
    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,

    -- USD-native balance (cents).
    -- available = purchased_cents - spent_cents - SUM(usd_reserved_cents).
    purchased_cents BIGINT NOT NULL DEFAULT 0,
    spent_cents     BIGINT NOT NULL DEFAULT 0,

    -- Aggregate lifetime purchase (for reporting)
    lifetime_usd_purchased NUMERIC(10, 2) NOT NULL DEFAULT 0,

    -- Last purchase snapshot (for debugging / UI)
    last_purchase_id         VARCHAR(255) DEFAULT NULL,
    last_purchase_amount_usd NUMERIC(10, 2) DEFAULT NULL,
    last_purchase_notes      TEXT DEFAULT NULL,

    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    PRIMARY KEY (tenant, project, user_id),

    CONSTRAINT chk_cp_ulc_cents_nonneg
        CHECK (purchased_cents >= 0 AND spent_cents >= 0)
);

COMMENT ON TABLE <SCHEMA>.user_lifetime_credits IS
  'Personal lifetime credits (USD, cents): purchased_cents deplete via spent_cents on use. Never expire.';

CREATE INDEX IF NOT EXISTS idx_cp_ulc_lookup
  ON <SCHEMA>.user_lifetime_credits(tenant, project, user_id)
  WHERE active = TRUE;

DROP TRIGGER IF EXISTS trg_cp_ulc_updated_at ON <SCHEMA>.user_lifetime_credits;
CREATE TRIGGER trg_cp_ulc_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_lifetime_credits
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- USER CREDIT RESERVATIONS (Personal Credits)
-- Prevent concurrent overspending of lifetime credits. USD-in-cents holds.
-- FK -> user_lifetime_credits
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_credit_reservations (
    tenant VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,

    reservation_id VARCHAR(255) NOT NULL,  -- your turn_id

    bundle_id VARCHAR(255) DEFAULT NULL,
    notes TEXT DEFAULT NULL,

    -- USD-native hold (cents). usd_reserved_cents = amount held,
    -- actual_spent_cents = committed spend.
    usd_reserved_cents BIGINT NOT NULL DEFAULT 0 CHECK (usd_reserved_cents >= 0),
    actual_spent_cents BIGINT DEFAULT NULL CHECK (actual_spent_cents IS NULL OR actual_spent_cents >= 0),

    status VARCHAR(32) NOT NULL DEFAULT 'reserved'
      CHECK (status IN ('reserved', 'committed', 'released')),

    expires_at TIMESTAMPTZ NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    committed_at TIMESTAMPTZ DEFAULT NULL,
    released_at TIMESTAMPTZ DEFAULT NULL,

    PRIMARY KEY (tenant, project, user_id, reservation_id),

    CONSTRAINT chk_cp_utr_actual_le_reserved
      CHECK (actual_spent_cents IS NULL OR actual_spent_cents <= usd_reserved_cents),

    CONSTRAINT fk_cp_utr_user_credits
      FOREIGN KEY (tenant, project, user_id)
      REFERENCES <SCHEMA>.user_lifetime_credits(tenant, project, user_id)
      ON DELETE CASCADE
);

COMMENT ON TABLE <SCHEMA>.user_credit_reservations IS
  'In-flight USD (cents) reservations for lifetime credits to prevent concurrent overspend.';

CREATE INDEX IF NOT EXISTS idx_cp_utr_active
  ON <SCHEMA>.user_credit_reservations(tenant, project, user_id, expires_at)
  WHERE status = 'reserved';

CREATE INDEX IF NOT EXISTS idx_cp_utr_reservation_id
  ON <SCHEMA>.user_credit_reservations(tenant, project, reservation_id);

CREATE INDEX IF NOT EXISTS idx_cp_utr_expires
  ON <SCHEMA>.user_credit_reservations(expires_at)
  WHERE status = 'reserved';

DROP TRIGGER IF EXISTS trg_cp_utr_updated_at ON <SCHEMA>.user_credit_reservations;
CREATE TRIGGER trg_cp_utr_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_credit_reservations
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- PLAN QUOTA POLICIES (base limits per plan_id)
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.plan_quota_policies (
    tenant VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    plan_id VARCHAR(255) NOT NULL,

    max_concurrent INTEGER DEFAULT NULL,
    requests_per_day INTEGER DEFAULT NULL,
    requests_per_month INTEGER DEFAULT NULL,
    total_requests INTEGER DEFAULT NULL,
    tokens_per_hour BIGINT DEFAULT NULL,
    tokens_per_day BIGINT DEFAULT NULL,
    tokens_per_month BIGINT DEFAULT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) DEFAULT NULL,
    notes TEXT DEFAULT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,

    PRIMARY KEY (tenant, project, plan_id)
);


CREATE INDEX IF NOT EXISTS idx_cp_pqp_lookup
  ON <SCHEMA>.plan_quota_policies(tenant, project, plan_id)
  WHERE active = TRUE;

DROP TRIGGER IF EXISTS trg_cp_pqp_updated_at ON <SCHEMA>.plan_quota_policies;
CREATE TRIGGER trg_cp_pqp_updated_at
  BEFORE UPDATE ON <SCHEMA>.plan_quota_policies
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- APPLICATION BUDGET POLICIES (limits per provider)
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.application_budget_policies (
    tenant VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    provider VARCHAR(255) NOT NULL,

    usd_per_hour NUMERIC(10, 2) DEFAULT NULL,
    usd_per_day NUMERIC(10, 2) DEFAULT NULL,
    usd_per_month NUMERIC(10, 2) DEFAULT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) DEFAULT NULL,
    notes TEXT DEFAULT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,

    PRIMARY KEY (tenant, project, provider)
);

CREATE INDEX IF NOT EXISTS idx_cp_abp_lookup
  ON <SCHEMA>.application_budget_policies(tenant, project, provider)
  WHERE active = TRUE;

DROP TRIGGER IF EXISTS trg_cp_abp_updated_at ON <SCHEMA>.application_budget_policies;
CREATE TRIGGER trg_cp_abp_updated_at
  BEFORE UPDATE ON <SCHEMA>.application_budget_policies
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- Tenant/Project Budget Balance + Reservations + Ledger
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.tenant_project_budget (
    tenant VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,

    balance_cents BIGINT NOT NULL DEFAULT 0,

    lifetime_added_cents BIGINT NOT NULL DEFAULT 0,
    lifetime_spent_cents BIGINT NOT NULL DEFAULT 0,

    reserved_cents BIGINT NOT NULL DEFAULT 0,
    overdraft_limit_cents BIGINT DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    notes TEXT DEFAULT NULL,

    PRIMARY KEY (tenant, project),

    CONSTRAINT chk_cp_budget_reserved_nonneg CHECK (reserved_cents >= 0)
);

-- Backfill columns for existing schemas
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '<SCHEMA>'
          AND table_name = 'tenant_project_budget'
          AND column_name = 'reserved_cents'
    ) THEN
        ALTER TABLE <SCHEMA>.tenant_project_budget
            ADD COLUMN reserved_cents BIGINT NOT NULL DEFAULT 0;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '<SCHEMA>'
          AND table_name = 'tenant_project_budget'
          AND column_name = 'overdraft_limit_cents'
    ) THEN
        ALTER TABLE <SCHEMA>.tenant_project_budget
            ADD COLUMN overdraft_limit_cents BIGINT DEFAULT 0;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_cp_budget_reserved_nonneg'
          AND conrelid = '<SCHEMA>.tenant_project_budget'::regclass
    ) THEN
        ALTER TABLE <SCHEMA>.tenant_project_budget
            ADD CONSTRAINT chk_cp_budget_reserved_nonneg CHECK (reserved_cents >= 0);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_cp_budget_balance
  ON <SCHEMA>.tenant_project_budget(tenant, project, balance_cents);

DROP TRIGGER IF EXISTS trg_cp_budget_updated_at ON <SCHEMA>.tenant_project_budget;
CREATE TRIGGER trg_cp_budget_updated_at
  BEFORE UPDATE ON <SCHEMA>.tenant_project_budget
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- Reservation status enum
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type
                   WHERE typname = 'budget_reservation_status'
                     AND typnamespace = (SELECT oid FROM pg_namespace WHERE nspname = '<SCHEMA>')) THEN
        CREATE TYPE <SCHEMA>.budget_reservation_status AS ENUM (
            'active',
            'committed',
            'released',
            'expired'
        );
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS <SCHEMA>.tenant_project_budget_reservations (
    reservation_id UUID PRIMARY KEY,

    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,

    bundle_id VARCHAR(255) DEFAULT NULL,
    provider  VARCHAR(255) DEFAULT NULL,
    user_id   VARCHAR(255) DEFAULT NULL,
    request_id VARCHAR(255) DEFAULT NULL,

    amount_cents BIGINT NOT NULL,
    actual_spent_cents BIGINT DEFAULT NULL,

    status <SCHEMA>.budget_reservation_status NOT NULL DEFAULT 'active',

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    committed_at TIMESTAMPTZ DEFAULT NULL,
    released_at  TIMESTAMPTZ DEFAULT NULL,
    notes        TEXT  DEFAULT NULL,

    CONSTRAINT fk_cp_budget_resv_budget
      FOREIGN KEY (tenant, project)
      REFERENCES <SCHEMA>.tenant_project_budget (tenant, project)
      ON DELETE CASCADE,

    CONSTRAINT chk_cp_budget_resv_amount_pos CHECK (amount_cents > 0),
    CONSTRAINT chk_cp_budget_resv_actual_nonneg CHECK (actual_spent_cents IS NULL OR actual_spent_cents >= 0)
);

CREATE INDEX IF NOT EXISTS idx_cp_budget_resv_active
  ON <SCHEMA>.tenant_project_budget_reservations (tenant, project, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_cp_budget_resv_lookup
  ON <SCHEMA>.tenant_project_budget_reservations (tenant, project, reservation_id);

CREATE TABLE IF NOT EXISTS <SCHEMA>.tenant_project_budget_ledger (
    id BIGSERIAL PRIMARY KEY,

    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,

    amount_cents BIGINT NOT NULL, -- signed
    kind VARCHAR(64) NOT NULL,
    note TEXT DEFAULT NULL,

    reservation_id UUID DEFAULT NULL,
    bundle_id VARCHAR(255) DEFAULT NULL,
    provider  VARCHAR(255) DEFAULT NULL,
    user_id   VARCHAR(255) DEFAULT NULL,
    request_id VARCHAR(255) DEFAULT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_cp_budget_ledger_budget
      FOREIGN KEY (tenant, project)
      REFERENCES <SCHEMA>.tenant_project_budget (tenant, project)
      ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_tenant_project_time
  ON <SCHEMA>.tenant_project_budget_ledger (tenant, project, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_reservation
  ON <SCHEMA>.tenant_project_budget_ledger (reservation_id);

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_request
  ON <SCHEMA>.tenant_project_budget_ledger (tenant, project, request_id);

CREATE INDEX IF NOT EXISTS idx_cp_budget_resv_request
  ON <SCHEMA>.tenant_project_budget_reservations (tenant, project, request_id);

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_shortfall
  ON <SCHEMA>.tenant_project_budget_ledger (tenant, project, created_at DESC)
  WHERE note LIKE 'shortfall:%';

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_shortfall_user
  ON <SCHEMA>.tenant_project_budget_ledger (tenant, project, user_id, created_at DESC)
  WHERE note LIKE 'shortfall:%';

CREATE INDEX IF NOT EXISTS idx_cp_budget_ledger_shortfall_bundle
  ON <SCHEMA>.tenant_project_budget_ledger (tenant, project, bundle_id, created_at DESC)
  WHERE note LIKE 'shortfall:%';

CREATE OR REPLACE VIEW <SCHEMA>.tenant_project_budget_absorption AS
SELECT
    tenant,
    project,
    date_trunc('day', created_at) AS day,
    date_trunc('month', created_at) AS month,
    CASE
        WHEN note LIKE 'shortfall:wallet_subscription%' THEN 'wallet_subscription'
        WHEN note LIKE 'shortfall:wallet_plan%' THEN 'wallet_plan'
        WHEN note LIKE 'shortfall:subscription_overage%' THEN 'subscription_overage'
        WHEN note LIKE 'shortfall:free_plan%' THEN 'free_plan'
        ELSE 'shortfall'
    END AS reason,
    SUM(-amount_cents) AS absorbed_cents,
    COUNT(*) AS events
FROM <SCHEMA>.tenant_project_budget_ledger
WHERE kind='spend' AND note LIKE 'shortfall:%'
GROUP BY tenant, project, day, month, reason;

CREATE OR REPLACE VIEW <SCHEMA>.tenant_project_budget_absorption_detail AS
SELECT
    tenant,
    project,
    user_id,
    bundle_id,
    date_trunc('day', created_at) AS day,
    date_trunc('month', created_at) AS month,
    CASE
        WHEN note LIKE 'shortfall:wallet_subscription%' THEN 'wallet_subscription'
        WHEN note LIKE 'shortfall:wallet_plan%' THEN 'wallet_plan'
        WHEN note LIKE 'shortfall:subscription_overage%' THEN 'subscription_overage'
        WHEN note LIKE 'shortfall:free_plan%' THEN 'free_plan'
        ELSE 'shortfall'
    END AS reason,
    SUM(-amount_cents) AS absorbed_cents,
    COUNT(*) AS events
FROM <SCHEMA>.tenant_project_budget_ledger
WHERE kind='spend' AND note LIKE 'shortfall:%'
GROUP BY tenant, project, user_id, bundle_id, day, month, reason;

CREATE OR REPLACE VIEW <SCHEMA>.tenant_project_budget_status AS
SELECT
    tenant,
    project,
    balance_cents,
    reserved_cents,
    (balance_cents - reserved_cents) AS available_cents,
    overdraft_limit_cents,
    GREATEST(0, -(balance_cents - reserved_cents)) AS overdraft_used_cents,
    lifetime_added_cents,
    lifetime_spent_cents,
    created_at,
    updated_at,
    notes
FROM <SCHEMA>.tenant_project_budget;

-- =========================================
-- USER SUBSCRIPTION PERIOD BUDGET (per-billing-cycle)
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_plan_period_budget (
    tenant VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,
    period_key TEXT NOT NULL,

    period_start TIMESTAMPTZ NOT NULL,
    period_end   TIMESTAMPTZ NOT NULL,

    status TEXT NOT NULL DEFAULT 'open'
      CHECK (status IN ('open','closed')),

    balance_cents BIGINT NOT NULL DEFAULT 0,
    reserved_cents BIGINT NOT NULL DEFAULT 0,

    topup_cents BIGINT NOT NULL DEFAULT 0,
    rolled_over_cents BIGINT NOT NULL DEFAULT 0,

    closed_at TIMESTAMPTZ NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    notes TEXT DEFAULT NULL,

    PRIMARY KEY (tenant, project, user_id, period_key),

    CONSTRAINT chk_cp_sub_period_reserved_nonneg CHECK (reserved_cents >= 0)
);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_budget_lookup
  ON <SCHEMA>.user_plan_period_budget(tenant, project, user_id, period_end DESC);

DROP TRIGGER IF EXISTS trg_cp_sub_period_budget_updated_at ON <SCHEMA>.user_plan_period_budget;
CREATE TRIGGER trg_cp_sub_period_budget_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_plan_period_budget
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

CREATE TABLE IF NOT EXISTS <SCHEMA>.user_plan_period_reservations (
    reservation_id UUID PRIMARY KEY,

    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,
    period_key TEXT NOT NULL,

    bundle_id VARCHAR(255) DEFAULT NULL,
    provider  VARCHAR(255) DEFAULT NULL,
    request_id VARCHAR(255) DEFAULT NULL,

    amount_cents BIGINT NOT NULL,
    actual_spent_cents BIGINT DEFAULT NULL,

    status <SCHEMA>.budget_reservation_status NOT NULL DEFAULT 'active',

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    committed_at TIMESTAMPTZ DEFAULT NULL,
    released_at  TIMESTAMPTZ DEFAULT NULL,
    notes        TEXT  DEFAULT NULL,

    CONSTRAINT fk_cp_sub_period_resv_budget
      FOREIGN KEY (tenant, project, user_id, period_key)
      REFERENCES <SCHEMA>.user_plan_period_budget (tenant, project, user_id, period_key)
      ON DELETE CASCADE,

    CONSTRAINT chk_cp_sub_period_resv_amount_pos CHECK (amount_cents > 0),
    CONSTRAINT chk_cp_sub_period_resv_actual_nonneg CHECK (actual_spent_cents IS NULL OR actual_spent_cents >= 0)
);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_resv_active
  ON <SCHEMA>.user_plan_period_reservations (tenant, project, user_id, period_key, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_resv_lookup
  ON <SCHEMA>.user_plan_period_reservations (tenant, project, user_id, period_key, reservation_id);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_resv_request
  ON <SCHEMA>.user_plan_period_reservations (tenant, project, request_id);

CREATE TABLE IF NOT EXISTS <SCHEMA>.user_plan_period_ledger (
    id BIGSERIAL PRIMARY KEY,

    tenant  VARCHAR(255) NOT NULL,
    project VARCHAR(255) NOT NULL,
    user_id VARCHAR(255) NOT NULL,
    period_key TEXT NOT NULL,

    amount_cents BIGINT NOT NULL, -- signed
    kind VARCHAR(64) NOT NULL,
    note TEXT DEFAULT NULL,

    reservation_id UUID DEFAULT NULL,
    bundle_id VARCHAR(255) DEFAULT NULL,
    provider  VARCHAR(255) DEFAULT NULL,
    request_id VARCHAR(255) DEFAULT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_cp_sub_period_ledger_budget
      FOREIGN KEY (tenant, project, user_id, period_key)
      REFERENCES <SCHEMA>.user_plan_period_budget (tenant, project, user_id, period_key)
      ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_ledger_tp_user_time
  ON <SCHEMA>.user_plan_period_ledger (tenant, project, user_id, period_key, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_ledger_reservation
  ON <SCHEMA>.user_plan_period_ledger (reservation_id);

CREATE INDEX IF NOT EXISTS idx_cp_sub_period_ledger_request
  ON <SCHEMA>.user_plan_period_ledger (tenant, project, request_id);

-- =========================================
-- SUBSCRIPTION PLANS (TIER + PRICE MAPPING)
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.plans (
    tenant text NOT NULL,
    project text NOT NULL,
    plan_id text NOT NULL,

    provider text NOT NULL DEFAULT 'internal',
    stripe_price_id text NULL,
    monthly_price_cents int NOT NULL DEFAULT 0,

    active BOOLEAN NOT NULL DEFAULT TRUE,
    metadata JSONB NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    created_by text NULL,
    notes text NULL,

    PRIMARY KEY (tenant, project, plan_id),

    CONSTRAINT chk_cp_pl_provider CHECK (provider IN ('internal','stripe')),
    CONSTRAINT chk_cp_pl_price_nonneg CHECK (monthly_price_cents >= 0),
    CONSTRAINT chk_cp_pl_stripe_price_req CHECK (
      provider <> 'stripe' OR stripe_price_id IS NOT NULL
    )
);

CREATE INDEX IF NOT EXISTS idx_cp_pl_provider_active
  ON <SCHEMA>.plans (tenant, project, provider, active);

DROP INDEX IF EXISTS uq_cp_pl_stripe_price_id;
CREATE UNIQUE INDEX IF NOT EXISTS uq_cp_pl_stripe_price_id
  ON <SCHEMA>.plans (tenant, project, stripe_price_id)
  WHERE provider='stripe' AND stripe_price_id IS NOT NULL;

DROP TRIGGER IF EXISTS trg_cp_pl_updated_at ON <SCHEMA>.plans;
CREATE TRIGGER trg_cp_pl_updated_at
  BEFORE UPDATE ON <SCHEMA>.plans
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- SUBSCRIPTIONS (PLAN RESOLUTION SNAPSHOT)
--  - plan_id points to plans
--  - plan/monthly_price_cents are denormalized from plan
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.user_plans (
    tenant text NOT NULL,
    project text NOT NULL,
    user_id text NOT NULL,

    plan_id text NULL,
    status text NOT NULL,
    monthly_price_cents int NOT NULL DEFAULT 0,

    started_at timestamptz NOT NULL DEFAULT now(),
    next_charge_at timestamptz NULL,
    last_charged_at timestamptz NULL,

    rl_month_anchor_at timestamptz NULL,

    provider text NOT NULL DEFAULT 'internal',
    stripe_customer_id text NULL,
    stripe_subscription_id text NULL,

    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (tenant, project, user_id),

    CONSTRAINT chk_cp_us_provider CHECK (provider IN ('internal','stripe')),
    CONSTRAINT chk_cp_us_status CHECK (status IN ('active','canceled','suspended')),
    CONSTRAINT chk_cp_us_price_nonneg CHECK (monthly_price_cents >= 0),

    -- On an internal subscription only the Stripe *subscription* id must be NULL;
    -- a stripe_customer_id is a pre-payment artifact (the user is known to Stripe)
    -- that may be attached while the row is still internal. provider flips to
    -- 'stripe' only when a real Stripe subscription exists (invoice-paid webhook).
    CONSTRAINT chk_cp_us_stripe_ids_internal_null CHECK (
      provider <> 'internal'
      OR stripe_subscription_id IS NULL
    ),

    CONSTRAINT fk_cp_us_plan
      FOREIGN KEY (tenant, project, plan_id)
      REFERENCES <SCHEMA>.plans (tenant, project, plan_id)
      ON DELETE SET NULL
);

DROP TRIGGER IF EXISTS trg_cp_us_updated_at ON <SCHEMA>.user_plans;
CREATE TRIGGER trg_cp_us_updated_at
  BEFORE UPDATE ON <SCHEMA>.user_plans
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

CREATE INDEX IF NOT EXISTS idx_cp_us_due_internal
  ON <SCHEMA>.user_plans (tenant, project, next_charge_at)
  WHERE provider='internal' AND status='active' AND next_charge_at IS NOT NULL AND monthly_price_cents > 0;

CREATE INDEX IF NOT EXISTS idx_cp_us_provider_status
  ON <SCHEMA>.user_plans (tenant, project, provider, status);

DROP INDEX IF EXISTS uq_cp_us_stripe_sub_id;
CREATE UNIQUE INDEX IF NOT EXISTS uq_cp_us_stripe_sub_id
  ON <SCHEMA>.user_plans (stripe_subscription_id)
  WHERE provider='stripe' AND stripe_subscription_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_cp_us_stripe_customer
  ON <SCHEMA>.user_plans (stripe_customer_id)
  WHERE provider='stripe' AND stripe_customer_id IS NOT NULL;

-- =========================================
-- Stripe idempotency / external economics events
-- =========================================
CREATE TABLE IF NOT EXISTS <SCHEMA>.external_economics_events (
  source       TEXT NOT NULL,
  kind         TEXT NOT NULL,
  external_id  TEXT NOT NULL,

  tenant       TEXT NOT NULL,
  project      TEXT NOT NULL,
  user_id      TEXT NULL,

  amount_cents BIGINT NULL,
  tokens       BIGINT NULL,
  currency     TEXT NULL,

  status       TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','applied','failed','ignored')),

  stripe_event_id TEXT NULL,
  error        TEXT NULL,
  metadata     JSONB NULL,

  created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  applied_at   TIMESTAMPTZ NULL,

  PRIMARY KEY (source, kind, external_id)
);

CREATE INDEX IF NOT EXISTS idx_cp_ext_econ_events_lookup
  ON <SCHEMA>.external_economics_events (tenant, project, kind, status, created_at DESC);

DROP TRIGGER IF EXISTS trg_cp_ext_econ_events_updated_at ON <SCHEMA>.external_economics_events;
CREATE TRIGGER trg_cp_ext_econ_events_updated_at
  BEFORE UPDATE ON <SCHEMA>.external_economics_events
  FOR EACH ROW EXECUTE FUNCTION <SCHEMA>.update_updated_at();

-- =========================================
-- Spend rollup: derived reporting index over the accounting aggregates.
-- Written ONLY by the aggregation routines (nightly cron, today-refresh,
-- admin rebuild) at the moment they write the analytics JSON files — never by
-- the live turn path. The files remain the source of truth; these tables are
-- rebuildable from them at any time ("Rebuild aggregates" repopulates them),
-- and a price-table change is repriced by the same rebuild because tokens
-- stay in the rows. Daily granularity only: any report window is a SUM over
-- days.
-- =========================================

-- One row per (day, dimension, principal): the page the Cost Report sorts.
CREATE TABLE IF NOT EXISTS <SCHEMA>.spend_rollup_totals (
  day              DATE NOT NULL,
  dimension        TEXT NOT NULL CHECK (dimension IN ('user','agent','app')),
  dim_id           TEXT NOT NULL,
  input_tokens     BIGINT NOT NULL DEFAULT 0,
  output_tokens    BIGINT NOT NULL DEFAULT 0,
  embedding_tokens BIGINT NOT NULL DEFAULT 0,
  events           BIGINT NOT NULL DEFAULT 0,
  cost_usd         NUMERIC(16,6) NOT NULL DEFAULT 0,
  computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (day, dimension, dim_id)
);

CREATE INDEX IF NOT EXISTS idx_spend_rollup_totals_dim_day
  ON <SCHEMA>.spend_rollup_totals (dimension, day);

-- Per-line detail (service/provider/model) behind each totals row: feeds the
-- expandable by-model breakdown. Empty provider/model recorded as '' so the
-- primary key stays total.
CREATE TABLE IF NOT EXISTS <SCHEMA>.spend_rollup_lines (
  day              DATE NOT NULL,
  dimension        TEXT NOT NULL CHECK (dimension IN ('user','agent','app')),
  dim_id           TEXT NOT NULL,
  service          TEXT NOT NULL,
  provider         TEXT NOT NULL DEFAULT '',
  model            TEXT NOT NULL DEFAULT '',
  input_tokens     BIGINT NOT NULL DEFAULT 0,
  output_tokens    BIGINT NOT NULL DEFAULT 0,
  embedding_tokens BIGINT NOT NULL DEFAULT 0,
  requests         BIGINT NOT NULL DEFAULT 0,
  cost_usd         NUMERIC(16,6) NOT NULL DEFAULT 0,
  computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (day, dimension, dim_id, service, provider, model)
);

CREATE INDEX IF NOT EXISTS idx_spend_rollup_lines_dim_day
  ON <SCHEMA>.spend_rollup_lines (dimension, day);

-- Coverage marker: a (day, dimension) row exists once that day was rolled up,
-- even when it had zero usage. The reader serves a window from SQL ONLY when
-- every day of the window is covered; otherwise it falls back to the file
-- aggregates. Distinguishes "no usage" from "never computed".
CREATE TABLE IF NOT EXISTS <SCHEMA>.spend_rollup_coverage (
  day         DATE NOT NULL,
  dimension   TEXT NOT NULL CHECK (dimension IN ('user','agent','app')),
  computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (day, dimension)
);
