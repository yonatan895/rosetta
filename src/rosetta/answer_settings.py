"""Which Settings shape a live answer, and the digest that names them
(docs/agent.md#settings-digest).

The one owner of that classification. The agent logs the digest at start beside the settings it
stands for and puts it on every answer's log line and feedback record, so answers can be
grouped by the configuration that produced them. Settings are fixed at start: nothing here is
read per request, and nothing here changes an answer.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Final

from rosetta.config import Settings

# The Settings whose value can change what an answer rests on or says: the models, retrieval,
# rerank, selection, expansion, window, research and tool stages with their limits, packing,
# effort and output.
ANSWER_SETTINGS: Final[frozenset[str]] = frozenset({
    # Models and the vectors they make.
    "embed_mode", "embed_model", "embed_model_revision", "dense_dim", "dense_query_prefix",
    "bm25_model", "bm25_weights_revision", "llm_model_reasoning",
    # Retrieval and fusion.
    "query_hebrew_prefix_variants_enabled", "query_hebrew_prefixes", "query_hebrew_markers_enabled",
    "query_hebrew_trap_screen_enabled", "retrieve_name_phrase_enabled", "query_max_chars",
    "rrf_k", "dense_hnsw_ef", "dense_quant_rescore", "dense_quant_oversampling",
    "rrf_weight_dense_nl", "rrf_weight_sparse_nl", "rrf_weight_dense_identifier",
    "rrf_weight_sparse_identifier", "rrf_sparse_boost_syntax", "rrf_sparse_boost_table",
    "retrieve_max_chunks_per_page", "retrieve_prefetch_limit", "retrieve_max_chunks_per_doc",
    "answer_hit_limit", "chat_followup_anchor_enabled",
    # Rerank.
    "rerank_enabled", "rerank_model", "rerank_endpoint_order", "rerank_candidates",
    "rerank_fusion_alpha",
    # Selection, expansion, window, lookups, whole reads.
    "answer_select_enabled", "answer_select_candidates", "answer_expand_enabled",
    "answer_expand_budget", "answer_expand_per_hit", "answer_window_enabled",
    "answer_window_per_side", "answer_window_budget", "answer_window_hits",
    "identifier_lookups_enabled", "identifier_lookups_max",
    "identifier_lookups_packed_excerpts", "read_whole_enabled", "read_whole_token_budget",
    "read_whole_max_documents", "read_whole_max_chunks",
    "read_whole_libraries", "read_whole_companions",
    # Research and tool research.
    "research_mode_enabled", "research_max_rounds", "research_max_searches",
    "research_max_packed_excerpts", "research_plan_max_excerpts",
    "research_plan_excerpt_chars", "research_plan_max_tokens", "research_select_enabled",
    "tool_research_enabled", "tool_research_tools", "tool_research_max_steps",
    "tool_research_max_zos_calls", "tool_research_listing_rows", "tool_research_max_searches",
    "tool_research_without_excerpts_enabled",
    "tool_research_plan_max_tokens", "tool_research_plan_effort",
    "tool_research_earlier_reads_enabled", "tool_research_earlier_reads_max",
    "tool_research_reads_per_step", "tool_research_replan_enabled",
    "tool_research_max_splunk_calls", "tool_research_max_gitlab_calls",
    "zowe_mcp_enabled", "zowe_mcp_max_bytes", "zowe_mcp_dry_run",
    # Prompt, packing and the model call.
    "prompt_max_context_chars", "prompt_max_context_chars_complex", "prompt_max_chunk_chars",
    "prompt_max_chunk_chars_complex", "prompt_order", "splunk_context_max_chars",
    "answer_coding_mode_enabled", "answer_spl_mode_enabled", "answer_currency_line_enabled",
    "answer_observation_evidence_enabled", "llm_reasoning_effort_simple",
    "llm_reasoning_effort_complex", "llm_reasoning_efforts", "llm_temperature", "llm_extra_body",
    "llm_effort_transport", "llm_max_model_len", "llm_reserved_output_tokens",
    "llm_thinking_reserve_tokens_simple", "llm_thinking_reserve_tokens_complex",
    "llm_answer_output_ceiling", "llm_length_retry_enabled", "llm_token_safety_margin",
    "llm_max_chunk_tokens_narrative", "llm_token_count_source",
    # Chat history and images.
    "chat_max_turns", "chat_max_prior_turn_chars", "chat_images_enabled",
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
})

# The Settings that do not enter the digest, each by name. The question for a limit is what an
# ANSWERED turn that reaches it gets: less evidence or fewer steps counts above; a refused or
# failed request does not.
OTHER_SETTINGS: Final[frozenset[str]] = frozenset({
    # Secrets, addresses and paths.
    "qdrant_url", "qdrant_api_key", "qdrant_peer_urls", "embed_base_url", "embed_api_key",
    "llm_base_url", "llm_api_key", "rerank_base_url", "rerank_api_key", "zowe_mcp_base_url",
    "zowe_mcp_auth_token", "zowe_mcp_pipe_secret", "tool_research_entry_secret",
    "tool_research_splunk_url", "tool_research_splunk_secret", "tool_research_gitlab_url",
    "tool_research_gitlab_secret", "feedback_url", "feedback_api_key", "feedback_service_token",
    "feedback_store_path", "context_llm_base_url", "context_llm_api_key", "context_cache_path",
    "otel_exporter_otlp_endpoint", "bm25_cache_dir", "ingest_parse_tmp_dir",
    # Expiry or excess refuses or fails the request, so no answer rests on less: the embedding and
    # rerank calls (a failed one fails the search), admission, body and image limits.
    "embed_timeout_s", "rerank_timeout_s", "rerank_batch_size", "request_max_concurrent",
    "request_queue_max", "request_queue_wait_s", "request_max_body_bytes",
    "request_body_budget_bytes", "chat_image_max_bytes", "chat_image_max_count",
    "chat_image_max_pixels", "chat_image_types",
    # How a reply or a connection is carried, and a record that only start-up checks.
    "llm_stream", "chat_stream_progress_enabled", "http_connect_retries", "http_max_connections",
    "http_max_keepalive_connections", "representation_cache_ttl_s",
    "tool_research_splunk_paced_check",
    # Other routes: evidence reads, where-used, state of play (a draft, not an answer), health.
    "evidence_max_bytes", "name_sweep_enabled", "name_sweep_max_chunks", "name_sweep_timeout_s",
    "state_of_play_enabled", "state_of_play_max_tokens", "state_of_play_zos_strip_enabled",
    "health_qdrant_timeout_s", "health_embed_timeout_s", "health_rerank_timeout_s",
    "health_rerank_ttl_s",
    # Feedback, telemetry and operations.
    "feedback_enabled", "feedback_queue_size", "feedback_timeout_s", "feedback_drain_timeout_s",
    "feedback_retention_days", "feedback_purge_first_delay_s", "feedback_purge_interval_s",
    "allow_hash_mode", "log_level", "metrics_enabled", "otel_sample_ratio",
    "otel_export_queue_size", "otel_export_timeout_ms",
    # How the stored corpus is built and named: an answer names its corpus build apart.
    "qdrant_collection", "qdrant_ingest_timeout_s", "qdrant_shard_number",
    "qdrant_replication_factor", "qdrant_write_consistency_factor", "embed_request_max_chars",
    "embed_request_max_inputs", "embed_request_streams", "ingest_text_phrase_index_enabled",
    "ingest_max_pdf_bytes", "ingest_max_doc_pages", "ingest_max_doc_chunks",
    "ingest_text_md_enabled", "ingest_text_txt_enabled", "ingest_max_text_bytes",
    "ingest_max_text_line_chars", "ingest_hold_before_switch", "ingest_workers", "batch_size",
    "ingest_upsert_streams", "ingest_scan_page_size", "ingest_copy_request_bytes",
    "ingest_seal_readers", "ingest_seal_schema", "ingest_copy_streams",
    "ingest_finish_interrupted_copy", "ingest_copy_passthrough", "ingest_direct_writes",
    "ingest_uncompressed_reads", "ingest_carry_batch", "ingest_swap_index_wait_s",
    "ingest_copy_server_side", "ingest_defer_optimizers", "dense_quantization",
    "ingest_dense_reuse", "contextual_embed_enabled", "context_llm_model",
    "context_llm_timeout_s", "context_max_chars",
})


def unclassed_settings(names: Iterable[str]) -> list[str]:
    """The names in neither set: each needs a decision. No name is classed by its form."""
    return sorted(set(names) - ANSWER_SETTINGS - OTHER_SETTINGS)


def answer_settings_digest(settings: Settings) -> str:
    """12 hex characters over the effective values of ANSWER_SETTINGS, defaults included, so a
    release that changes a default or adds a counted Setting gives a new digest too."""
    values = {name: getattr(settings, name) for name in ANSWER_SETTINGS}
    text = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:12]


def answer_settings_away_from_default(settings: Settings) -> list[str]:
    """The entries of `Settings.away_from_default` that enter the digest, in its form: a text
    is named without its value."""
    return [entry for entry in settings.away_from_default()
            if entry.partition("=")[0].lower() in ANSWER_SETTINGS]
