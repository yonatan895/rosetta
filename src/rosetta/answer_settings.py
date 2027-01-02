"""Which Settings shape a live answer, and the digest that names them
(docs/agent.md#settings-digest).

The one owner of that classification. The agent logs the digest at start beside the settings it
stands for and puts it on every answer's log line and feedback record, so answers can be
grouped by the configuration that produced them. Settings are fixed at start: nothing here is
read per request, and nothing here changes an answer.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Iterable
from typing import Final

from rosetta import limits
from rosetta.config import Settings

# The Settings whose value can change what a successful answer rests on or says, also only when a
# service is slow, away or refuses a call: the models, retrieval, rerank, selection, expansion,
# window, research and tool stages with their limits, transport, packing, effort and output.
ANSWER_SETTINGS: Final[frozenset[str]] = frozenset({
    # Models and the vectors they make.
    "embed_mode", "embed_model", "embed_model_revision", "dense_dim", "dense_query_prefix",
    "dense_query_instruction",
    "bm25_model", "bm25_weights_revision", "llm_model_reasoning",
    # Retrieval and fusion.
    "query_hebrew_prefix_variants_enabled", "query_hebrew_prefixes", "query_hebrew_markers_enabled",
    "query_hebrew_trap_screen_enabled", "retrieve_name_phrase_enabled", "query_max_chars",
    "rrf_k", "dense_hnsw_ef", "dense_quant_rescore", "dense_quant_oversampling",
    "rrf_weight_dense_nl", "rrf_weight_sparse_nl", "rrf_weight_dense_identifier",
    "rrf_weight_sparse_identifier", "rrf_sparse_boost_syntax", "rrf_sparse_boost_table",
    "retrieve_max_chunks_per_page", "retrieve_prefetch_limit", "retrieve_max_chunks_per_doc",
    "retrieve_identifier_fill_enabled", "retrieve_heading_entries_enabled", "retrieve_split_merge",
    "word_search_fallback_enabled", "health_embed_timeout_s",  # the fallback's wait for the vector
    "answer_hit_limit", "chat_followup_anchor_enabled", "chat_followup_topic_enabled",
    # Rerank.
    "rerank_enabled", "rerank_model", "rerank_endpoint_order", "rerank_candidates",
    "rerank_fusion_alpha", "rerank_identifiers_enabled", "rerank_prompt",
    # Selection, expansion, window, lookups, whole reads.
    "answer_select_enabled", "answer_select_candidates", "answer_select_excerpt_chars",
    "answer_select_identifiers_enabled", "answer_select_by_need_enabled", "answer_expand_enabled",
    "answer_expand_budget", "answer_expand_per_hit", "answer_window_enabled",
    "answer_window_per_side", "answer_window_budget", "answer_window_hits",
    "answer_near_tokens", "answer_document_front_chunks",
    "identifier_lookups_enabled", "identifier_lookups_max",
    "identifier_lookups_packed_excerpts", "read_whole_enabled", "read_whole_token_budget",
    "read_whole_max_documents", "read_whole_max_chunks",
    "read_whole_libraries", "read_whole_companions",
    # Research and tool research.
    "research_mode_enabled", "research_max_rounds", "research_max_searches",
    "research_max_packed_excerpts", "research_plan_max_excerpts",
    "research_plan_excerpt_chars", "research_plan_max_tokens", "research_select_enabled",
    "tool_research_enabled", "tool_research_tools", "tool_research_max_steps",
    "tool_research_max_zos_calls", "tool_research_max_source_calls", "tool_research_listing_rows", "tool_research_max_searches",
    "tool_research_without_excerpts_enabled", "tool_research_code_lookups_enabled",
    "tool_research_plan_max_tokens", "tool_research_plan_effort", "llm_tools", "llm_modes",
    "tool_research_earlier_reads_enabled", "tool_research_earlier_reads_max",
    "tool_research_reads_per_step", "tool_research_replan_enabled",
    "tool_research_guidance_enabled", "tool_research_listed_libraries", "tool_research_listed_datasets",
    "tool_research_site_map", "tool_research_follow_enabled", "tool_research_notes_enabled",
    "investigation_reads",
    "tool_research_max_splunk_calls", "tool_research_max_splunk_templates", "tool_research_max_gitlab_calls",
    "zowe_mcp_enabled", "zowe_mcp_max_bytes", "zowe_mcp_dry_run", "zowe_mcp_security_product_decides", "zowe_mcp_spool_dds", "zowe_mcp_program_reader",
    "zowe_mcp_java_reader", "zowe_mcp_program_map", "zowe_mcp_program_c",
    # Whose turns may use a live source: they decide what such a turn read.
    "zos_tool_groups", "splunk_tool_groups", "gitlab_tool_groups", "site_tool_groups", "zos_systems", "manual_access",
    # Prompt, packing and the model call.
    "prompt_max_context_chars", "prompt_max_context_chars_complex", "prompt_max_chunk_chars",
    "prompt_max_chunk_chars_complex", "prompt_order", "splunk_context_max_chars",
    "answer_coding_mode_enabled", "answer_spl_mode_enabled", "answer_currency_line_enabled",
    "answer_observation_evidence_enabled", "answer_excerpt_numbers_enabled",
    "answer_script_check_enabled", "answer_script_places_enabled", "answer_not_filed_enabled",
    "llm_reasoning_effort_simple", "llm_reasoning_effort_complex", "llm_reasoning_effort_quick",
    "llm_reasoning_effort_thorough", "llm_levels", "llm_menu", "llm_reasoning_efforts", "llm_temperature", "llm_extra_body",
    "llm_effort_transport", "llm_max_model_len", "llm_reserved_output_tokens",
    "llm_thinking_reserve_tokens_simple", "llm_thinking_reserve_tokens_complex",
    "llm_answer_output_ceiling", "llm_length_retry_enabled", "llm_token_safety_margin",
    "llm_max_chunk_tokens_narrative", "llm_token_count_source", "llm_large_prompt_budget_enabled",
    # Chat history and images.
    "chat_max_turns", "chat_max_prior_turn_chars", "chat_compact_at_tokens", "chat_images_enabled",
    "chat_image_read_max_tokens", "chat_image_read_max_chars", "llm_image_token_reserve",
    # Limits an answered turn runs into: the text searched is cut to them (the first two), or a
    # stage or read that reaches one ends and the turn is answered from what it holds by then.
    "embed_max_input_chars", "chat_max_body_chars", "qdrant_timeout_s", "answer_timeout_s",
    "request_deadline_s", "retrieve_name_phrase_timeout_ms", "answer_select_timeout_s",
    "identifier_lookups_budget_s", "identifier_lookups_concurrency", "evidence_timeout_s",
    "read_whole_budget_s", "read_whole_page_size", "research_stage_budget_s",
    "tool_research_stage_budget_s", "tool_research_answer_reserve_s", "tool_research_deadline_s",
    "tool_research_zos_in_flight", "tool_research_splunk_in_flight",
    "tool_research_gitlab_in_flight", "tool_research_searches_in_flight", "zowe_mcp_timeout_s",
    "tool_research_splunk_timeout_s", "tool_research_gitlab_timeout_s",
    "chat_image_read_timeout_s", "llm_tokenize_timeout_s",
    # Transport, batches and queues: which endpoint or copy of a text is scored, whether an
    # optional call succeeds, and how much of the deadline is left once a turn is admitted.
    "rerank_batch_size", "rerank_timeout_s", "rerank_concurrency", "http_connect_retries", "http_max_connections",
    "http_max_keepalive_connections", "embed_timeout_s", "embed_request_max_chars",
    "embed_request_max_inputs", "embed_request_streams", "llm_stream",
    "chat_stream_progress_enabled", "representation_cache_ttl_s", "request_max_concurrent", "llm_max_concurrent",
    "request_queue_max", "request_queue_wait_s", "request_body_budget_bytes",
    "request_max_body_bytes",  # what a body of undeclared length takes of that budget
    # The hash stand-in for a missing reranker, and the alias an answer is retrieved from.
    "allow_hash_mode", "qdrant_collection",
    # A state of play is a chat reply, and part of the history of the turns after it.
    "state_of_play_enabled", "state_of_play_max_tokens", "state_of_play_zos_strip_enabled",
})

# The Settings that do not enter the digest. A Setting is counted unless no value of it can change
# a successful answer, and each group says why none can. A timeout, a batch or a queue is no such
# case by itself: the rerank falls back to its other endpoint or cuts a refused batch, an optional
# stage is dropped, and time spent queued is taken from the request deadline.
OTHER_SETTINGS: Final[frozenset[str]] = frozenset({
    # Secrets, addresses and paths: where a service is, not what it is asked.
    "qdrant_url", "qdrant_api_key", "qdrant_peer_urls", "embed_base_url", "embed_api_key",
    "llm_base_url", "llm_api_key", "rerank_base_url", "rerank_api_key", "zowe_mcp_base_url",
    "zowe_mcp_auth_token", "zowe_mcp_pipe_secret", "tool_research_entry_secret",
    "group_statement_key", "previous_group_statement_key",
    "tool_research_splunk_url", "tool_research_splunk_secret", "tool_research_gitlab_url",
    "tool_research_gitlab_secret", "site_tools_url", "feedback_url", "feedback_api_key", "feedback_service_token",
    "feedback_store_path", "goals_url", "goals_token", "goals_store_path", "goals_search_url", "goals_keep_reads", "goals_model", "llm_goal_window_tokens", "llm_goal_compact_at_tokens", "context_llm_base_url", "context_llm_api_key", "context_cache_path",
    "otel_exporter_otlp_endpoint", "bm25_cache_dir", "ingest_parse_tmp_dir",
    # Whose key pays for a turn's model calls: the same model answers, or the turn is refused.
    "caller_model_keys_enabled", "department_key_groups", "department_keys_path",
    # Only refuse the request (422): the image limits.
    "chat_image_max_bytes", "chat_image_max_count", "chat_image_max_pixels", "chat_image_types",
    # Routes no answer passes through: the evidence read and the where-used sweep.
    "evidence_max_bytes", "name_sweep_enabled", "name_sweep_max_chunks", "name_sweep_timeout_s",
    # Read by a start-up check only; the deadline it admits is counted.
    "tool_research_splunk_paced_check",
    # Health probes.
    "health_qdrant_timeout_s", "health_rerank_timeout_s",
    "health_rerank_ttl_s",
    # Logs, metrics, traces and the feedback record, written about an answer.
    "llm_model_id", "llm_models", "log_level", "metrics_enabled", "otel_sample_ratio", "otel_export_queue_size",
    "otel_export_timeout_ms", "feedback_enabled", "feedback_live_and_failed_enabled",
    "feedback_replay_enabled", "feedback_queue_size", "feedback_timeout_s",
    "feedback_drain_timeout_s", "feedback_retention_days", "feedback_purge_first_delay_s",
    "feedback_purge_interval_s",
    # Read by the ingest process only: they shape a stored corpus, whose build an answer names apart.
    "qdrant_ingest_timeout_s", "qdrant_shard_number", "qdrant_replication_factor",
    "qdrant_write_consistency_factor", "ingest_text_phrase_index_enabled", "ingest_max_pdf_bytes",
    "ingest_max_doc_pages", "ingest_max_doc_chunks", "ingest_text_md_enabled",
    "ingest_text_txt_enabled", "ingest_max_text_bytes", "ingest_max_text_line_chars",
    "ingest_hold_before_switch", "ingest_workers", "batch_size", "ingest_upsert_streams",
    "ingest_scan_page_size", "ingest_copy_request_bytes", "ingest_seal_readers",
    "ingest_seal_schema", "ingest_copy_streams", "ingest_finish_interrupted_copy",
    "ingest_copy_passthrough", "ingest_direct_writes", "ingest_uncompressed_reads",
    "ingest_carry_batch", "ingest_swap_index_wait_s", "ingest_drop_old_snapshots", "ingest_copy_server_side",
    "ingest_defer_optimizers", "dense_quantization", "ingest_dense_reuse",
    "contextual_embed_enabled", "context_llm_model", "context_llm_timeout_s", "context_max_chars",
    # Who may try a tool that is not live: no question sees it.
    "site_tool_author_groups",
})


# Addresses that say by being set whether answers have a source: that one is set counts, and not which.
SET_OR_NOT: Final[frozenset[str]] = frozenset({"site_tools_url"})
# Of ANSWER_SETTINGS, these count only while they are set, so that the digest of a site without them stays as it was.
WHILE_SET: Final[frozenset[str]] = frozenset({"site_tool_groups", "manual_access"})


def unclassed_settings(names: Iterable[str]) -> list[str]:
    """The names in neither set: each needs a decision. No name is classed by its form."""
    return sorted(set(names) - ANSWER_SETTINGS - OTHER_SETTINGS)


def answer_settings_digest(settings: Settings) -> str:
    """12 hex characters over the effective values of ANSWER_SETTINGS, defaults included, so a
    release that changes a default or adds a counted Setting gives a new digest too. A changed limit
    of limits.yaml that is no Setting counts as well; without one the digest is of the Settings alone."""
    values = {name: getattr(settings, name) for name in ANSWER_SETTINGS if getattr(settings, name) or name not in WHILE_SET}
    values |= {name: True for name in SET_OR_NOT if getattr(settings, name)}
    values |= {name: value for name, value in limits.changed("agent", os.environ).items()
               if limits.BY_NAME[name].env["agent"].lower() not in Settings.model_fields}
    # One request form has one digest, however the deployment spells its JSON.
    with contextlib.suppress(ValueError):
        values["llm_extra_body"] = json.loads(settings.llm_extra_body or "{}")
    text = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:12]


def answer_settings_away_from_default(settings: Settings) -> list[str]:
    """The entries of `Settings.away_from_default` that enter the digest, in its form: a text
    is named without its value."""
    return [entry for entry in settings.away_from_default()
            if entry.partition("=")[0].lower() in ANSWER_SETTINGS | SET_OR_NOT]
