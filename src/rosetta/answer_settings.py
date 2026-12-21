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
# rerank, selection, expansion, window, research and tool stages, packing, effort and output.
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
})

# The Settings that do not enter the digest and that no rule below covers: capacity, request
# limits that refuse instead of shaping, how a stored corpus is built (an answer names its
# corpus build apart), and operations.
OTHER_SETTINGS: Final[frozenset[str]] = frozenset({
    "qdrant_collection", "qdrant_shard_number", "qdrant_replication_factor",
    "qdrant_write_consistency_factor", "qdrant_peer_urls", "embed_request_max_chars",
    "embed_request_max_inputs", "embed_request_streams", "embed_max_input_chars",
    "identifier_lookups_concurrency", "read_whole_page_size", "rerank_batch_size",
    "tool_research_zos_in_flight", "tool_research_splunk_in_flight",
    "tool_research_gitlab_in_flight", "tool_research_searches_in_flight",
    "tool_research_splunk_paced_check", "chat_stream_progress_enabled", "llm_stream",
    "chat_max_body_chars", "chat_image_max_bytes", "chat_image_max_count",
    "chat_image_max_pixels", "chat_image_types", "evidence_max_bytes",
    "request_max_concurrent", "request_queue_max",
    "request_max_body_bytes", "request_body_budget_bytes",
    "allow_hash_mode", "log_level", "metrics_enabled", "batch_size", "dense_quantization",
    "bm25_cache_dir", "contextual_embed_enabled", "context_llm_model", "context_max_chars",
    "context_cache_path",
})
# Whole families that never enter it, so a new one needs no entry: another process or route by
# prefix; secrets, addresses and time limits by suffix (a time limit that expires can change one
# answer, but the operator reads that from the answer's own times and counts).
_OTHER_PREFIXES: Final = ("ingest_", "feedback_", "otel_", "health_", "http_", "name_sweep_",
                          "state_of_play_")
_OTHER_SUFFIXES: Final = ("_api_key", "_secret", "_token", "_url", "_endpoint", "_timeout_s",
                          "_timeout_ms", "_budget_s", "_deadline_s", "_reserve_s", "_ttl_s", "_wait_s")


def unclassed_settings(names: Iterable[str]) -> list[str]:
    """The names neither listed above nor covered by a family rule: each needs a decision."""
    return sorted(
        name for name in names
        if name not in ANSWER_SETTINGS and name not in OTHER_SETTINGS
        and not name.startswith(_OTHER_PREFIXES) and not name.endswith(_OTHER_SUFFIXES)
    )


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
