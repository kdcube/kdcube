-- =========================================
-- drop-chatbot.sql
-- Companion to deploy-chatbot.sql
-- =========================================

-- ---------- Views ----------
DROP VIEW IF EXISTS <SCHEMA>.rag_chunks_active;
DROP VIEW IF EXISTS <SCHEMA>.conv_messages_expired;

-- ---------- Indexes: conv_messages ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_embedding;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_tags;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_user_conversation_ts;
-- DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_user_conv_track_ts;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_user_conv_turn;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_conv_user_type_ts;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cm_scope_time;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cm_text_trgm;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cm_search_tsv;

DROP INDEX IF EXISTS <SCHEMA>.conv_messages_bundle_id_idx;
DROP INDEX IF EXISTS <SCHEMA>.conv_messages_user_conv_bundle_ts_idx;

-- ---------- Indexes: conv_artifact_edges ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_edge_from_id;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_edge_to_id;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_edges_to_id;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_edges_policy;

-- ---------- Indexes: user_memory ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_um_user_created;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_um_user_lastseen;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_um_fact_tsv;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_um_tags_gin;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_um_emb_ivf;

-- ---------- Indexes: user_memory_entries / events / aliases ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_canonical;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_scope;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_hotset;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_visible;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_labels;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_keywords;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_tsv;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_entries_embedding;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_events_scope;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_events_scope_bundle;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_events_memory;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_aliases_value;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_maintenance_scope;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_maintenance_scope_bundle;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_user_memory_maintenance_artifact;

-- ---------- Indexes: conv_prefs ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cp_user_conv_key_ts;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cp_scope_ts;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cp_value_gin;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_cp_tags_gin;

-- ---------- Indexes: user_bundle_props ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_ubp_user_bundle_updated;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_ubp_bundle_updated;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_ubp_subsystem_updated;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_ubp_value_gin;

-- ---------- Indexes: rag_chunks ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_rag_uni;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_rag_corpus_created;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_rag_meta_gin;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_rag_chunk_tsv;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_rag_emb_ivf;

-- ---------- Indexes: conv_track_tickets ----------
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_tickets_status;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_tickets_embedding;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_tickets_conv_user;
DROP INDEX IF EXISTS <SCHEMA>.idx_<SCHEMA>_tickets_turn;

-- ---------- Tables ----------
DROP TABLE IF EXISTS <SCHEMA>.conv_artifact_edges CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_archive_conversations CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_archive_deletion_objects CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_archive_deletions CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_archive_batches CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_track_tickets CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.rag_chunks CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_pref_exceptions CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_prefs CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_bundle_props CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_memory_maintenance_artifacts CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_memory_aliases CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_memory_events CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_memory_entries CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_memory CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.conv_messages CASCADE;

-- ---------- Economics tables ----------
DROP VIEW IF EXISTS <SCHEMA>.tenant_project_budget_absorption_detail;
DROP VIEW IF EXISTS <SCHEMA>.tenant_project_budget_absorption;
DROP VIEW IF EXISTS <SCHEMA>.tenant_project_budget_status;
DROP TABLE IF EXISTS <SCHEMA>.external_economics_events CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_plans CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.plans CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_plan_period_ledger CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_plan_period_reservations CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_plan_period_budget CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.tenant_project_budget_ledger CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.tenant_project_budget_reservations CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.tenant_project_budget CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.application_budget_policies CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.plan_quota_policies CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_credit_reservations CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_lifetime_credits CASCADE;
DROP TABLE IF EXISTS <SCHEMA>.user_plan_overrides CASCADE;
DROP TYPE  IF EXISTS <SCHEMA>.budget_reservation_status;
DROP FUNCTION IF EXISTS <SCHEMA>.update_updated_at();

-- ---------- (Optional) Drop schema ----------
-- Note: Extensions (pg_trgm, vector, pgcrypto) are shared and intentionally not dropped.
-- Uncomment the line below if you want to remove the schema entirely.
-- DROP SCHEMA IF EXISTS <SCHEMA> CASCADE;

-- Drop schema (only if empty)
-- DROP SCHEMA IF EXISTS <SCHEMA>;
