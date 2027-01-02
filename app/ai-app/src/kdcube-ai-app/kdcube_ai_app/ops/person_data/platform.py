# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform's own places: every table of the project's schema that KDCube makes, and what a deletion does there.

Payments are kept, because bookkeeping has to show them. Usage stays only as sums that name nobody.
"""

from __future__ import annotations

from .declaration import ADDRESS, CLEAR, DELETE, ID, KEEP, PERSON, Declaration, Match, Rule, Table, Via

_THEIRS = "their own data"
_PRESSED = "somebody else's record; only the name of who made or changed it goes"
_USAGE = "usage counted for one person; the project's sums stay"
_SUMS = "the amount belongs to the project's sums; only the person's id goes"
_PAID = "a payment, which bookkeeping has to show"


def _matches(columns: str, form: str = ID) -> tuple[Match, ...]:
    return tuple(Match(column, form=form) for column in columns.split())


def _delete(columns: str, why: str = _THEIRS, form: str = ID) -> Rule:
    return Rule(DELETE, why, _matches(columns, form))


def _clear(columns: str, why: str = _PRESSED) -> Rule:
    return Rule(CLEAR, why, _matches(columns))


def _table(name: str, *rules: Rule, may: str = "", never: str = "") -> Table:
    return Table(name, rules, tuple(may.split()), tuple(never.split()))


def _hangs(column: str, parent: str, parent_column: str, why: str) -> Rule:
    return Rule(DELETE, why, (Via(column, parent, parent_column),))


CONVERSATIONS = (
    _table("conv_messages", _delete("user_id"), may="text hosted_uri tags anchors_text search_tsv conversation_id",
           never="bundle_id agent_id message_id role user_type turn_id"),
    _table("conv_artifact_edges", Rule(DELETE, "hangs on their messages", (
        Via("from_id", "conv_messages", "id"), Via("to_id", "conv_messages", "id"))), never="policy"),
    _table("conv_track_tickets", _delete("user_id"), _clear("assignee"),
           may="title description tags data conversation_id", never="ticket_id turn_id status"),
    _table("conv_prefs", _delete("user_id"), may="value_json reason tags key conversation_id", never="turn_id scope"),
    _table("conv_archive_conversations", _delete("user_id"), may="conversation_id",
           never="batch_id bundle_id agent_id start_last_text start_ts_list start_expires_list start_text_list"),
    # A batch holds many people's conversations. The archive's own deletion writes it anew without this person's.
    _table("conv_archive_batches", may="part_key manifest_key error", never="batch_id sha256 state"),
    _table("conv_archive_deletions",
           Rule(CLEAR, "the proof that an archive was cleaned stays; whose it was goes", (
               Match("actor"), Match("scope", ("user_id",)))),
           may="reason error", never="deletion_id state"),
    _table("conv_archive_deletion_objects",
           Rule(CLEAR, "the proof that a file of the archive went stays; the name in its path goes", (
               Via("deletion_id", "conv_archive_deletions", "deletion_id"),)),
           may="key", never="kind sha256 state"),
)

MEMORY = (
    _table("user_memory", _delete("user_id"), may="fact source tags"),
    _table("user_memory_entries", _delete("user_id"),
           may="canonical_key memory context labels keywords search_text source metadata search_tsv",
           never="id tenant project bundle_id kind status visibility embedding_model merged_into_id"),
    _table("user_memory_events", _delete("user_id"),
           may="signal_text context originator labels keywords source metadata idempotency_key conversation_id",
           never="id memory_id tenant project bundle_id turn_id event_type"),
    _table("user_memory_aliases", _hangs("memory_id", "user_memory_entries", "id", "hangs on their memories"),
           may="value", never="alias_type"),
    _table("user_memory_maintenance_artifacts", _delete("user_id"), may="scope_filter summary artifacts artifact_id",
           never="id tenant project bundle_id artifact_type status storage_bundle_id"),
)

SETTINGS = (
    _table("user_bundle_props", _delete("user_id"), may="key value_json", never="bundle_id subsystem"),
    _table("agentic_instructions", _clear("created_by updated_by"),
           may="name description items tags signals body_ref", never="instruction_id status"),
    _table("application_budget_policies", _clear("created_by"), may="notes", never="tenant project provider"),
    _table("plan_quota_policies", _clear("created_by"), may="notes", never="tenant project plan_id"),
    _table("plans", _clear("created_by"), may="notes metadata",
           never="tenant project plan_id provider stripe_price_id"),
)

ECONOMICS = (
    _table("external_economics_events", Rule(KEEP, _PAID, _matches("user_id")), may="external_id error metadata",
           never="source kind tenant project currency status stripe_event_id"),
    _table("user_plans", Rule(KEEP, _PAID, _matches("user_id"), (("stripe_customer_id", None),)), _delete("user_id"),
           never="tenant project plan_id status provider stripe_subscription_id"),
    _table("user_lifetime_credits", Rule(KEEP, _PAID, _matches("user_id"), (("last_purchase_id", None),)),
           _delete("user_id"), may="last_purchase_notes", never="tenant project"),
    _table("user_credit_reservations", _delete("user_id", _USAGE), may="notes",
           never="tenant project reservation_id bundle_id status"),
    _table("user_plan_overrides", _delete("user_id"), may="grant_notes", never="tenant project grant_id"),
    _table("user_plan_period_budget", _delete("user_id", _USAGE), may="notes",
           never="tenant project period_key status"),
    _table("user_plan_period_ledger", _delete("user_id", _USAGE), may="note",
           never="tenant project period_key kind bundle_id provider request_id"),
    _table("user_plan_period_reservations", _delete("user_id", _USAGE), may="notes",
           never="tenant project period_key bundle_id provider request_id status"),
    _table("tenant_project_budget", may="notes", never="tenant project"),
    _table("tenant_project_budget_ledger", _clear("user_id", _SUMS), may="note",
           never="tenant project kind bundle_id provider request_id"),
    _table("tenant_project_budget_reservations", _clear("user_id", _SUMS), may="notes",
           never="tenant project bundle_id provider request_id status"),
    # One row for each day and person, agent or app. The person's id stands in a column that doesn't say so.
    _table("spend_rollup_totals", Rule(DELETE, _USAGE, _matches("dim_id"), (("dimension", "user"),)),
           never="dimension"),
    _table("spend_rollup_lines", Rule(DELETE, _USAGE, _matches("dim_id"), (("dimension", "user"),)),
           never="dimension service provider model"),
    _table("spend_rollup_coverage", never="dimension"),
)

# A sign-in that was removed for good leaves this mark: the id and the time, and for a while who is still to be deleted
# at the identity provider. Without it an old sign-in would bring the account back, and that deletion would never come.
_MARK = Rule(KEEP, "the mark that keeps a removed sign-in out; it holds the id and the time", (Match("subject"),),
             (("state", "deleted"),), tuple(Match("record", (field,)) for field in (
                 "email", "name", "username", "provider_subject", "metadata")))

SIGN_IN = (
    # Their agents' records name the person as the owner in the record. The person's own record goes last.
    _table("kdcube_bundle_session_users", _MARK, Rule(DELETE, "their account and their agents' accounts", (
        Match("subject"), Match("record", ("provider_subject",), PERSON))), never="tenant project"),
    _table("kdcube_bundle_sessions", Rule(DELETE, "their sign-ins and their agents'", (
        Match("subject"), Match("record", ("provider_subject",), PERSON))), never="session_id token_sha256 state"),
    _table("kdcube_bundle_session_issuances", _delete("subject", "sign-ins under way"),
           may="session_record user_record",
           never="identity inputs_digest session_id secret_ref activation_digest state"),
    _table("kdcube_bundle_session_issuance_terminals", _hangs(
        "identity", "kdcube_bundle_session_issuances", "identity", "hangs on their sign-ins under way"),
        never="plan_digest terminal_digest reason"),
    _table("kdcube_platform_sessions", _delete("user_id", "their browser sessions"), may="record",
           never="authority_key tenant project session_id user_type fingerprint state"),
    _table("kdcube_oauth_original_code_exchanges", may="plan",
           never="identity tenant project code_sha256 proof_digest binding_digest payload_digest "
                 "original_input_digest decision_request_id"),
    _table("kdcube_oauth_original_refresh_issuances", may="binding claims",
           never="identity inputs_digest secret_ref bearer_sha256 original_digest state applied_receipt "
                 "terminal_digest"),
)

_KEPT_OUT = "whoever was taken off the list keeps one entry, or they could come in again"
_LIST_LOG = "the list's log stays; whom it names goes"

FIRST_SIGN_IN = (
    _table("first_sign_in_settings", _clear("updated_by")),
    _table("first_sign_in_people",
           Rule(KEEP, _KEPT_OUT, (Match("subject"), Match("email_norm", form=ADDRESS)), (("kept_out", "true"),)),
           Rule(DELETE, _THEIRS, (Match("subject"), Match("email_norm", form=ADDRESS))),
           _clear("kept_out_by"), never="admitted_by"),
    _table("first_sign_in_addresses",
           Rule(KEEP, _KEPT_OUT, (Match("address_norm", form=ADDRESS),), (("state", "kept_out"),)),
           _delete("address_norm", form=ADDRESS), _clear("added_by")),
    _table("first_sign_in_requests", _delete("address_norm", form=ADDRESS), _clear("decided_by"), never="state"),
    _table("first_sign_in_log", Rule(CLEAR, _LIST_LOG, (
        Match("who"), Match("what", ("subject",)), Match("what", ("person",)),
        Match("what", ("address",), ADDRESS)))),
)

# The knowledge base belongs to the project. Its log of events names who did something.
KNOWLEDGE = (
    _table("datasource", may="title uri system_uri metadata", never="id rn source_type provider status"),
    _table("retrieval_segment", may="content summary title entities tags lineage extensions search_vector",
           never="id rn provider resource_id"),
    _table("content_hash", may="name", never="value type provider"),
    _table("events", _clear("actor_id"), may="entity_id event service_metadata", never="entity_type event_type"),
    _table("rag_chunks", may="source_id chunk metadata", never="corpus chunk_sha1"),
)

PLATFORM = Declaration("KDCube", CONVERSATIONS + MEMORY + SETTINGS + ECONOMICS + SIGN_IN + FIRST_SIGN_IN + KNOWLEDGE)


def with_elsewhere(prefixes: dict[str, str]) -> Declaration:
    """Tables other components delete by a command of their own: the beginning of their names, and whose they are."""
    return Declaration("elsewhere", (), dict(prefixes))
