"""Config fail-fast behavior (architecture.md section 5.2)."""

import json
import re

import pytest
from pydantic import ValidationError
from scripts.airgap.tunables import TUNABLES

from rosetta import answer_settings
from rosetta.answer_settings import (
    ANSWER_SETTINGS,
    OTHER_SETTINGS,
    answer_settings_away_from_default,
    answer_settings_digest,
    unclassed_settings,
)
from rosetta.config import Settings


def test_reasoning_model_required():
    s = Settings(llm_model_reasoning=None, _env_file=None)
    with pytest.raises(RuntimeError, match="reasoning"):
        s.require_reasoning_model()


def test_env_loads(monkeypatch):
    monkeypatch.setenv("DENSE_DIM", "768")
    s = Settings(_env_file=None)
    assert s.require_dense_dim() == 768
    assert s.qdrant_collection == "mainframe_manuals"


def test_collection_policy_env_override(monkeypatch):
    """Unset keeps the server default (None)."""
    s = Settings(_env_file=None)
    assert s.collection_distribution_kwargs() == {}
    monkeypatch.setenv("QDRANT_SHARD_NUMBER", "6")
    monkeypatch.setenv("QDRANT_REPLICATION_FACTOR", "2")
    monkeypatch.setenv("QDRANT_WRITE_CONSISTENCY_FACTOR", "1")
    s = Settings(_env_file=None)
    assert s.qdrant_shard_number == 6
    assert s.qdrant_replication_factor == 2
    assert s.qdrant_write_consistency_factor == 1
    assert s.collection_distribution_kwargs() == {
        "shard_number": 6,
        "replication_factor": 2,
        "write_consistency_factor": 1,
    }


def test_peer_endpoints_env_override(monkeypatch):
    """Unset means unconfigured, never inferred."""
    assert Settings(_env_file=None).qdrant_peer_endpoints() == ()
    monkeypatch.setenv(
        "QDRANT_PEER_URLS", "http://qdrant-0:6333,http://qdrant-1:6333"
    )
    s = Settings(_env_file=None)
    assert s.qdrant_peer_endpoints() == (
        "http://qdrant-0:6333",
        "http://qdrant-1:6333",
    )


def test_collection_policy_rejects_non_positive(monkeypatch):
    monkeypatch.setenv("QDRANT_REPLICATION_FACTOR", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.delenv("QDRANT_REPLICATION_FACTOR")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, qdrant_shard_number=0)


def test_require_context_llm_fails_closed():
    """Never a silent fallback to header-only embeddings."""
    s = Settings(
        _env_file=None,
        contextual_embed_enabled=True,
        context_llm_base_url=None,
        context_llm_model=None,
    )
    with pytest.raises(RuntimeError, match="CONTEXT_LLM_BASE_URL"):
        s.require_context_llm()


@pytest.mark.parametrize("field", ["llm_reasoning_effort_simple", "llm_reasoning_effort_complex"])
@pytest.mark.parametrize("effort", ["xhigh"])
@pytest.mark.parametrize("from_env", [False, True])
def test_reasoning_effort_round_trips_configuration(monkeypatch, field, effort, from_env):
    monkeypatch.delenv(field.upper(), raising=False)
    domain = "low,medium,high,xhigh"  # every value is a member of the served set
    if from_env:
        monkeypatch.setenv(field.upper(), effort)
        monkeypatch.setenv("LLM_REASONING_EFFORTS", domain)
        settings = Settings(_env_file=None)
    else:
        settings = Settings(_env_file=None, **{field: effort, "llm_reasoning_efforts": domain})
    assert getattr(settings, field) == effort


@pytest.mark.parametrize(("efforts", "simple", "complex_", "expected"), [
    ("low,medium,high", "low", "high", ("low", "medium", "high")),
    (" xhigh , low,medium ", "low", "xhigh", ("low", "medium", "xhigh")),  # ascending, stripped
])
def test_served_efforts_parse_in_vocabulary_order(monkeypatch, efforts, simple, complex_, expected):
    for name in ("LLM_REASONING_EFFORTS", "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, llm_reasoning_efforts=efforts,
                        llm_reasoning_effort_simple=simple, llm_reasoning_effort_complex=complex_)
    assert settings.reasoning_efforts() == expected


@pytest.mark.parametrize(("overrides", "field"), [
    # A served domain without a selected effort must not start; medium is the default
    # and in every shipped domain, so the counterexample selects xhigh explicitly.
    ({"llm_reasoning_efforts": "low,medium,high", "llm_reasoning_effort_simple": "xhigh"},
     "LLM_REASONING_EFFORT_SIMPLE"),
    ({"llm_reasoning_efforts": "low,medium,high", "llm_reasoning_effort_simple": "low",
      "llm_reasoning_effort_complex": "xhigh"}, "LLM_REASONING_EFFORT_COMPLEX"),
    ({"llm_reasoning_efforts": "low,high"}, "LLM_REASONING_EFFORT_SIMPLE"),  # default medium not served
    ({"llm_reasoning_efforts": "low,low,high"}, "LLM_REASONING_EFFORTS"),
    ({"llm_reasoning_efforts": "low,maximal-private,high"}, "LLM_REASONING_EFFORTS"),
    ({"llm_reasoning_efforts": ""}, "LLM_REASONING_EFFORTS"),
    # The planning effort: an effort the served set does not list, or one no transport sends.
    ({"tool_research_plan_effort": "high"}, "TOOL_RESEARCH_PLAN_EFFORT must be one of LLM_REASONING_EFFORTS"),
    ({"tool_research_plan_effort": "medium", "llm_effort_transport": "none"},
     "TOOL_RESEARCH_PLAN_EFFORT other than lowest needs LLM_EFFORT_TRANSPORT"),
])
def test_efforts_outside_the_served_set_refuse_startup(monkeypatch, overrides, field):
    from pydantic import ValidationError

    for name in ("LLM_REASONING_EFFORTS", "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **overrides)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert field in message and "maximal-private" not in message


def test_dense_reuse_takes_fresh_report_or_reuse_and_defaults_to_fresh(monkeypatch):
    """The key defaults to fresh; any value outside the three refuses start-up."""
    from pydantic import ValidationError

    assert Settings(_env_file=None).ingest_dense_reuse == "fresh"
    for value in ("report", "reuse"):
        monkeypatch.setenv("INGEST_DENSE_REUSE", value)
        assert Settings(_env_file=None).ingest_dense_reuse == value
    monkeypatch.setenv("INGEST_DENSE_REUSE", "on")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(("key", "default", "low", "high"), [
    ("INGEST_SEAL_READERS", 1, 1, 16),
    ("INGEST_COPY_STREAMS", 1, 1, 16),
    ("INGEST_CARRY_BATCH", 1, 1, 256),
    ("INGEST_SWAP_INDEX_WAIT_S", 0, 0, 172800),
])
def test_publish_pass_keys_default_to_todays_run_and_refuse_out_of_range(monkeypatch, key, default, low, high):
    monkeypatch.delenv(key, raising=False)
    assert getattr(Settings(_env_file=None), key.lower()) == default
    for value in (low, high):
        monkeypatch.setenv(key, str(value))
        assert getattr(Settings(_env_file=None), key.lower()) == value
    for value in (low - 1, high + 1):
        monkeypatch.setenv(key, str(value))
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


def test_reasoning_effort_validation():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_reasoning_effort_simple="ultra")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_reasoning_effort_complex="extreme")  # type: ignore[arg-type]


def test_rerank_endpoint_order_validation():
    """Fails at startup, never as a silent score-first at request time."""
    from pydantic import ValidationError

    assert Settings(_env_file=None, rerank_endpoint_order="rerank_first").rerank_endpoint_order == "rerank_first"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rerank_endpoint_order="bogus")  # type: ignore[arg-type]


def test_otel_bounds_are_enforced():
    """Bounded so a dead collector cannot grow the heap."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_sample_ratio=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_export_queue_size=32)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_export_timeout_ms=50)  # type: ignore[arg-type]


def test_chat_bounds_are_enforced():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_body_chars=500)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_body_chars=2_000_000)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_turns=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_turns=201)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_prior_turn_chars=100)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_prior_turn_chars=200_001)


def test_request_body_bounds_are_enforced():
    """The budget must hold one capped body, or no body could ever be admitted."""
    mib = 1024 * 1024
    with pytest.raises(ValidationError, match="REQUEST_BODY_BUDGET_BYTES must be at least"):
        Settings(_env_file=None, request_max_body_bytes=32 * mib, request_body_budget_bytes=16 * mib)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, request_max_body_bytes=mib - 1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, request_max_body_bytes=256 * mib + 1, request_body_budget_bytes=1024 * mib)
    equal = Settings(_env_file=None, request_max_body_bytes=8 * mib, request_body_budget_bytes=8 * mib)
    assert (equal.request_max_body_bytes, equal.request_body_budget_bytes) == (8 * mib, 8 * mib)


@pytest.mark.parametrize("field,low,high", [
    ("answer_hit_limit", 1, 100), ("retrieve_max_chunks_per_doc", 1, 100),
    ("answer_expand_budget", 0, 128), ("answer_expand_per_hit", 1, 16),
    ("answer_window_per_side", 1, 32), ("answer_window_budget", 0, 1024),
    ("answer_window_hits", 1, 100), ("answer_near_tokens", 0, 32000), ("answer_document_front_chunks", 0, 128),
    # Research mode's hard ceilings in code (ADR-0013 D4).
    ("research_max_rounds", 1, 6), ("research_max_searches", 1, 7), ("research_max_packed_excerpts", 1, 256),
    ("research_plan_max_excerpts", 1, 64), ("research_plan_excerpt_chars", 100, 4000),
    ("research_plan_max_tokens", 32, 32768),
])
def test_answer_depth_bounds_are_enforced(field, low, high):
    """The air-gap mapper and chart schema mirror these ranges; neighbour-expansion
    bounds are Settings-only."""
    for value in (low, high):
        assert getattr(Settings(_env_file=None, **{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})


def test_bearer_auth_headers_matrix():
    """Blank keys yield no header (never `Bearer None`); a pasted key is stripped."""
    from rosetta.config import bearer_auth_headers

    assert bearer_auth_headers(None) == {}
    assert bearer_auth_headers("") == {}
    assert bearer_auth_headers("   ") == {}
    assert bearer_auth_headers("sk-test-key") == {"Authorization": "Bearer sk-test-key"}
    assert bearer_auth_headers("  sk-test-key\n") == {"Authorization": "Bearer sk-test-key"}


@pytest.mark.parametrize("reserve", [16384])
def test_simple_thinking_reserve_loads_from_env(monkeypatch, reserve):
    monkeypatch.setenv("LLM_THINKING_RESERVE_TOKENS_SIMPLE", str(reserve))
    settings = Settings(_env_file=None)
    assert settings.llm_thinking_reserve_tokens_simple == reserve
    assert settings.llm_thinking_reserve_tokens_complex == 8192
    assert settings.llm_max_model_len == 262144


@pytest.mark.parametrize("reserve", [-1, 65537])
def test_simple_thinking_reserve_rejects_out_of_range(reserve):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_thinking_reserve_tokens_simple=reserve)


def test_gateway_api_keys_load_from_env(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-llm")
    monkeypatch.setenv("EMBED_API_KEY", "sk-embed")
    monkeypatch.setenv("RERANK_API_KEY", "sk-rerank")
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "sk-context")
    s = Settings(_env_file=None)
    assert s.llm_api_key == "sk-llm"
    assert s.embed_api_key == "sk-embed"
    assert s.rerank_api_key == "sk-rerank"
    assert s.context_llm_api_key == "sk-context"


def test_model_validation_error_hides_secret_input(monkeypatch):
    """A model-level failure must not echo the settings repr, which holds gateway keys."""
    key = "synthetic-key-abcdefghijklmnop"
    monkeypatch.setenv("LLM_API_KEY", key)
    for name in ("LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_REASONING_EFFORTS", "low")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    message = str(caught.value)
    assert key not in message
    assert key[:6] not in message
    assert "input_value" not in message


def test_field_validation_error_hides_input_value(monkeypatch):
    monkeypatch.setenv("ANSWER_TIMEOUT_S", "not-a-number")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    assert "not-a-number" not in str(caught.value)


# AGENTS.md: no silent default changes. Every Settings field is pinned here so a change
# fails CI; host-dependent `ingest_workers` pins its factory (asserted separately).
PINNED_SETTING_DEFAULTS: dict[str, object] = {
    "qdrant_url": "http://localhost:6333",
    "qdrant_api_key": None,
    "qdrant_collection": "mainframe_manuals",
    "qdrant_timeout_s": 30,
    "qdrant_ingest_timeout_s": 120,
    "qdrant_shard_number": None,
    "qdrant_replication_factor": None,
    "qdrant_write_consistency_factor": None,
    "qdrant_peer_urls": None,
    "embed_mode": "vllm",
    "embed_base_url": None,
    "embed_model": None,
    "embed_api_key": None,
    "dense_dim": 4096,
    "embed_timeout_s": 60.0,
    "embed_request_max_chars": 48_000,
    "embed_request_max_inputs": 16,
    "embed_request_streams": 1,
    "embed_model_revision": "",
    "llm_base_url": None,
    "llm_model_reasoning": None,
    "llm_model_id": "",
    "llm_models": "",
    "llm_levels": "",
    "llm_menu": "",
    "llm_max_concurrent": 0,
    "llm_reasoning_effort_quick": "lowest",
    "llm_reasoning_effort_thorough": "highest",
    "llm_tools": "",
    "llm_modes": "",
    "llm_api_key": None,
    "answer_timeout_s": 300.0,
    "prompt_max_context_chars": 32000,
    "prompt_max_context_chars_complex": 32000,
    "prompt_max_chunk_chars": 4000,
    "prompt_max_chunk_chars_complex": 4000,
    "query_max_chars": 2000,
    "splunk_context_max_chars": 4000,
    "prompt_order": "retrieval",
    "answer_coding_mode_enabled": True,
    "answer_spl_mode_enabled": False,  # off pending maintainer sign-off
    "chat_compact_at_tokens": 0,
    "state_of_play_enabled": False,
    "state_of_play_max_tokens": 900,
    "state_of_play_zos_strip_enabled": False,
    "dense_query_prefix": (
        "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
    ),
    "dense_query_instruction": "",
    "query_hebrew_prefix_variants_enabled": False,
    "query_hebrew_prefixes": "ה,ב,ל,מ,ש,ו,כ,וה,שה,מה,וב,ול,ומ,וש,וכ,שב,של,שמ,כש,מש",
    "query_hebrew_markers_enabled": False,
    "query_hebrew_trap_screen_enabled": False,
    "retrieve_name_phrase_enabled": False,
    "retrieve_identifier_fill_enabled": False,
    "retrieve_heading_entries_enabled": False,
    "word_search_fallback_enabled": False,
    "retrieve_split_merge": "by_document",
    "retrieve_name_phrase_timeout_ms": 2000,
    "ingest_text_phrase_index_enabled": False,
    "rrf_k": 60,
    "dense_hnsw_ef": 128,
    "dense_quant_rescore": True,
    "dense_quant_oversampling": 2.0,
    "rrf_weight_dense_nl": 1.0,
    "rrf_weight_sparse_nl": 1.0,
    "rrf_weight_dense_identifier": 1.0,
    "rrf_weight_sparse_identifier": 3.0,
    "rrf_sparse_boost_syntax": 1.0,
    "rrf_sparse_boost_table": 1.0,
    "retrieve_max_chunks_per_page": 1,
    "retrieve_prefetch_limit": 40,
    "retrieve_max_chunks_per_doc": 5,
    "answer_hit_limit": 16,
    "llm_reasoning_effort_simple": "medium",
    "llm_reasoning_effort_complex": "medium",
    "answer_select_enabled": True,
    "answer_select_identifiers_enabled": False,
    "answer_not_filed_enabled": False,
    "answer_select_by_need_enabled": False,
    "answer_select_candidates": 40,
    "answer_select_timeout_s": 0,
    "answer_select_excerpt_chars": 600,
    "answer_expand_enabled": True,
    "answer_expand_budget": 16,
    "answer_expand_per_hit": 4,
    "answer_window_enabled": False,
    "answer_window_per_side": 8,
    "answer_window_budget": 256,
    "answer_window_hits": 8,
    "answer_near_tokens": 0,
    "answer_document_front_chunks": 0,
    "answer_currency_line_enabled": False,
    "answer_script_check_enabled": False,
    "answer_script_places_enabled": False,
    "answer_observation_evidence_enabled": True,
    "answer_excerpt_numbers_enabled": False,
    "identifier_lookups_enabled": False,
    "identifier_lookups_max": 24,
    "identifier_lookups_concurrency": 4,
    "identifier_lookups_budget_s": 10.0,
    "identifier_lookups_packed_excerpts": 32,
    "read_whole_enabled": False,
    "read_whole_token_budget": 65536,
    "read_whole_max_documents": 4,
    "read_whole_max_chunks": 256,
    "read_whole_page_size": 64,
    "read_whole_budget_s": 10.0,
    "read_whole_libraries": "",
    "read_whole_companions": "",
    "research_mode_enabled": False,
    "research_max_rounds": 2,
    "research_max_searches": 3,
    "research_stage_budget_s": 30.0,
    "research_max_packed_excerpts": 24,
    "research_plan_max_excerpts": 16,
    "research_plan_excerpt_chars": 2000,
    "research_plan_max_tokens": 8192,
    "research_select_enabled": False,
    "chat_stream_progress_enabled": False,
    "tool_research_enabled": False,
    "tool_research_tools": "",
    "tool_research_entry_secret": None,
    "zos_tool_groups": "",
    "splunk_tool_groups": "",
    "gitlab_tool_groups": "",
    "site_tool_groups": "",
    "site_tool_author_groups": "",
    "group_statement_key": None,
    "previous_group_statement_key": None,
    "caller_model_keys_enabled": False,
    "department_key_groups": "",
    "department_keys_path": "",
    "tool_research_max_steps": 6,
    "tool_research_max_zos_calls": 2,
    "tool_research_max_source_calls": 12,
    "tool_research_listing_rows": 50,
    "tool_research_max_searches": 2,
    "tool_research_without_excerpts_enabled": True,
    "tool_research_code_lookups_enabled": False,
    "tool_research_splunk_url": None,
    "site_tools_url": None,
    "tool_research_splunk_secret": None,
    "tool_research_max_splunk_calls": 2,
    "tool_research_max_splunk_templates": 12,
    "tool_research_splunk_timeout_s": 60.0,
    "tool_research_splunk_paced_check": False,
    "tool_research_gitlab_url": None,
    "tool_research_gitlab_secret": None,
    "tool_research_max_gitlab_calls": 2,
    "tool_research_gitlab_timeout_s": 30.0,
    "tool_research_stage_budget_s": 20.0,
    "tool_research_answer_reserve_s": 232.0,
    "tool_research_deadline_s": 0.0,
    "tool_research_plan_max_tokens": 8192,
    "tool_research_plan_effort": "lowest",
    "tool_research_earlier_reads_enabled": False,
    "tool_research_earlier_reads_max": 12,
    "tool_research_reads_per_step": 1,
    "tool_research_replan_enabled": False,
    "tool_research_guidance_enabled": False,
    "tool_research_notes_enabled": False,
    "investigation_reads": 0,
    "tool_research_listed_libraries": "",
    "tool_research_listed_datasets": "",
    "tool_research_site_map": "",
    "manual_access": "",
    "tool_research_follow_enabled": False,
    "tool_research_zos_in_flight": 2,
    "tool_research_splunk_in_flight": 1,
    "tool_research_gitlab_in_flight": 1,
    "tool_research_searches_in_flight": 2,
    "llm_reasoning_efforts": "low,medium,xhigh",
    "llm_temperature": 0.2,
    "llm_extra_body": "",
    "llm_effort_transport": "top_level",
    "llm_max_model_len": 262144,
    "llm_reserved_output_tokens": 2560,
    "llm_thinking_reserve_tokens_simple": 8192,
    "llm_thinking_reserve_tokens_complex": 8192,
    "llm_answer_output_ceiling": 0,
    "llm_large_prompt_budget_enabled": False,
    "llm_length_retry_enabled": False,
    "llm_token_safety_margin": 128,
    "llm_max_chunk_tokens_narrative": 1200,
    "llm_tokenize_timeout_s": 5.0,
    "llm_token_count_source": "auto",
    "llm_stream": False,
    "chat_followup_anchor_enabled": True,
    "chat_followup_topic_enabled": False,
    "chat_max_body_chars": 131072,
    "chat_max_turns": 10,
    "chat_max_prior_turn_chars": 60_000,
    "chat_images_enabled": False,  # off until the site's --probe-image passes
    "chat_image_max_bytes": 5242880,
    "chat_image_max_count": 3,
    "chat_image_max_pixels": 4194304,
    "chat_image_types": "png,jpeg,webp",
    "chat_image_read_max_tokens": 4096,
    "chat_image_read_max_chars": 4000,
    "chat_image_read_timeout_s": 60.0,
    "llm_image_token_reserve": 6144,
    "feedback_enabled": False,
    "feedback_live_and_failed_enabled": False, "feedback_replay_enabled": False,
    "feedback_url": None,
    "feedback_api_key": None,
    "feedback_queue_size": 256,
    "feedback_timeout_s": 2.0,
    "feedback_drain_timeout_s": 2.0,
    "feedback_store_path": "/data/feedback.sqlite3",
    "feedback_service_token": None,
    "feedback_retention_days": 180,
    "feedback_purge_first_delay_s": 30.0,
    "feedback_purge_interval_s": 86400.0,
    "request_max_concurrent": 0,
    "request_queue_max": 0,
    "request_queue_wait_s": 5.0,
    "request_deadline_s": 0.0,
    "request_max_body_bytes": 25165824,  # 24 MiB
    "request_body_budget_bytes": 134217728,  # 128 MiB
    "embed_max_input_chars": 0,
    "ingest_max_pdf_bytes": 0,
    "ingest_max_doc_pages": 0,
    "ingest_max_doc_chunks": 0,
    "ingest_text_md_enabled": True,
    "ingest_text_txt_enabled": False,
    "ingest_max_text_bytes": 8388608,  # 8 MiB
    "ingest_max_text_line_chars": 16384,
    "ingest_hold_before_switch": False,
    "ingest_parse_tmp_dir": "",
    "http_connect_retries": 2,
    "http_max_connections": 200,
    "http_max_keepalive_connections": 100,
    "health_qdrant_timeout_s": 5.0,
    "health_embed_timeout_s": 10.0,
    "health_rerank_timeout_s": 5.0,
    "health_rerank_ttl_s": 15.0,
    "representation_cache_ttl_s": 5.0,
    "allow_hash_mode": False,
    "log_level": "INFO",
    "otel_exporter_otlp_endpoint": None,
    "otel_sample_ratio": 1.0,
    "otel_export_queue_size": 2048,
    "otel_export_timeout_ms": 5000,
    "metrics_enabled": False,
    "batch_size": 128,
    "ingest_upsert_streams": 4,
    "ingest_scan_page_size": 1000,
    "ingest_copy_request_bytes": 25165824,  # 24 MiB, under the 32 MiB server limit
    "ingest_seal_readers": 1,
    "ingest_seal_schema": 1,
    "ingest_copy_streams": 1,
    "ingest_finish_interrupted_copy": True,
    "ingest_copy_passthrough": False,
    "ingest_direct_writes": False,
    "ingest_uncompressed_reads": False,
    "ingest_copy_server_side": False,
    "ingest_carry_batch": 1,
    "ingest_swap_index_wait_s": 0,
    "ingest_drop_old_snapshots": False,
    "ingest_defer_optimizers": True,
    "dense_quantization": "scalar_int8",
    "ingest_dense_reuse": "fresh",
    "bm25_model": "Qdrant/bm25",
    "bm25_cache_dir": None,
    "bm25_weights_revision": "22b8d2af71a76161e18dd432d2cee0eefa66e412",
    "rerank_enabled": False,
    "rerank_model": "BAAI/bge-reranker-v2-m3",
    "rerank_base_url": None,
    "rerank_api_key": None,
    "rerank_endpoint_order": "score_first",
    "rerank_candidates": 50,
    "rerank_identifiers_enabled": False,
    "rerank_batch_size": 32,
    "rerank_timeout_s": 5.0,
    "rerank_concurrency": 1,
    "rerank_prompt": "none",
    "rerank_fusion_alpha": 1.0,
    "zowe_mcp_enabled": False,
    "zowe_mcp_base_url": None,
    "zowe_mcp_auth_token": None,
    "zowe_mcp_pipe_secret": None,
    "zowe_mcp_timeout_s": 15.0,
    "zowe_mcp_max_bytes": 262144,
    "zowe_mcp_dry_run": False,
    "zowe_mcp_security_product_decides": "",
    "zowe_mcp_spool_dds": "",
    "zowe_mcp_program_reader": False,
    "zowe_mcp_java_reader": False,
    "zowe_mcp_program_map": False,
    "zowe_mcp_program_c": False,
    "zos_systems": "",
    "goals_url": "",
    "goals_token": None,
    "goals_store_path": "/data/goals.sqlite3",
    "goals_search_url": "",
    "goals_keep_reads": False,
    "goals_model": "",
    "llm_goal_window_tokens": 0,
    "llm_goal_compact_at_tokens": 0,
    "evidence_max_bytes": 65536,
    "evidence_timeout_s": 10.0,
    "contextual_embed_enabled": False,
    "context_llm_base_url": None,
    "context_llm_model": None,
    "context_llm_api_key": None,
    "context_llm_timeout_s": 30.0,
    "context_max_chars": 500,
    "context_cache_path": None,
    "name_sweep_enabled": False,
    "name_sweep_max_chunks": 2000,
    "name_sweep_timeout_s": 10.0,
}


_MODEL_ARG_KEYS = ("LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT")


@pytest.mark.parametrize("from_env", [False, True])
def test_model_request_arguments_round_trip_configuration(monkeypatch, from_env):
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    raw = '{"top_k": 20, "chat_template_kwargs": {"enable_thinking": false, "nested": {"a": [1, 2.5, null]}}}'
    if from_env:
        monkeypatch.setenv("LLM_EXTRA_BODY", raw)
        monkeypatch.setenv("LLM_EFFORT_TRANSPORT", "chat_template")
        settings = Settings(_env_file=None)
    else:
        settings = Settings(_env_file=None, llm_extra_body=raw, llm_effort_transport="chat_template")
    args = settings.model_request_args()
    assert args.effort_transport == "chat_template"
    assert args.extra_body == {
        "top_k": 20, "chat_template_kwargs": {"enable_thinking": False, "nested": {"a": [1, 2.5, None]}}}
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    unset = Settings(_env_file=None, llm_extra_body="  ").model_request_args()
    assert (dict(unset.extra_body), unset.effort_transport) == ({}, "top_level")


@pytest.mark.parametrize(("overrides", "named"), [
    # Protected: the application builds these.
    *[({"llm_extra_body": json.dumps({key: 1})}, key) for key in ("model", "messages", "stream", "stream_options")],
    # Owned by another setting: refused, never a second owner.
    ({"llm_extra_body": '{"max_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"llm_extra_body": '{"max_completion_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"llm_extra_body": '{"temperature": 1.5}'}, "LLM_TEMPERATURE"),
    ({"llm_extra_body": '{"reasoning_effort": "low"}'}, "LLM_EFFORT_TRANSPORT"),
    # A fixed template effort competes with a sent effort on both transports.
    ({"llm_extra_body": '{"chat_template_kwargs": {"reasoning_effort": "low"}}'}, "LLM_EFFORT_TRANSPORT=none"),
    ({"llm_extra_body": '{"chat_template_kwargs": {"reasoning_effort": "low"}}',
      "llm_effort_transport": "chat_template"}, "LLM_EFFORT_TRANSPORT=none"),
    ({"llm_extra_body": '{"chat_template_kwargs": "private-text"}'}, "chat_template_kwargs must be a JSON object"),
    ({"llm_extra_body": '["private-text"]'}, "one JSON object"),
    ({"llm_extra_body": '"private-text"'}, "one JSON object"),
    ({"llm_extra_body": '{"top_k": 1, "top_k": 2}'}, "unique"),
    ({"llm_extra_body": '{"": 1}'}, "nonempty keys"),
    ({"llm_extra_body": '{"top_p": NaN}'}, "finite"),
    ({"llm_extra_body": '{"top_p": 1e999}'}, "finite"),
    ({"llm_extra_body": '{"private-text": '}, "one JSON object"),
    ({"llm_extra_body": json.dumps({"pad": "x" * 4096})}, "at most 4096"),
    ({"llm_effort_transport": "private-text"}, "top_level"),
])
def test_refused_model_request_arguments_stop_startup(monkeypatch, overrides, named):
    """The message names the field, never the supplied text."""
    from pydantic import ValidationError

    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **overrides)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert named in message and "private-text" not in message


def test_fixed_template_effort_is_accepted_when_no_effort_is_sent(monkeypatch):
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, llm_effort_transport="none",
                        llm_extra_body='{"chat_template_kwargs": {"reasoning_effort": "minimal"}}')
    assert settings.model_request_args().extra_fields("high") == {
        "chat_template_kwargs": {"reasoning_effort": "minimal"}}


@pytest.mark.parametrize("source", ["tokenize", "completion_usage", "auto", "estimate"])
def test_token_count_source_round_trips_from_the_environment(monkeypatch, source):
    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", source)
    assert Settings(_env_file=None).llm_token_count_source == source


def test_unknown_token_count_source_stops_startup(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", "private-text")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert "completion_usage" in message and "private-text" not in message


def test_every_setting_default_is_pinned(tmp_path, monkeypatch):
    import os

    from rosetta import config

    fields = Settings.model_fields
    factory_fields = {name for name, f in fields.items() if f.default_factory is not None}
    assert factory_fields == {"ingest_workers"}, (
        f"unexpected default_factory fields: {factory_fields - {'ingest_workers'}}"
    )
    assert set(fields) == set(PINNED_SETTING_DEFAULTS) | factory_fields
    for name, want in PINNED_SETTING_DEFAULTS.items():
        got = fields[name].get_default()
        assert got == want, f"{name} default changed: {got!r} != pinned {want!r}"
    # A search without settings uses the retrieval module's constants: each is its Setting's default.
    from rosetta.retrieve import query

    assert (fields["rrf_k"].default, fields["retrieve_prefetch_limit"].default) == (query.RRF_K, query.PREFETCH_LIMIT)
    # Without a cgroup quota the default stays CPU-1.
    monkeypatch.setattr(config, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(config, "_PROC_CGROUP", tmp_path / "absent")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8)
    assert fields["ingest_workers"].get_default(call_default_factory=True) == 7


def _cgroup(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.mark.parametrize(
    ("files", "affinity", "expected"),
    [
        ({}, 64, 64),  # no cgroup files: affinity/cpu_count only
        ({"cpu.max": "max 100000\n"}, 64, 64),  # v2, unlimited
        ({"cpu.max": "200000 100000\n"}, 64, 2),  # v2, 2 CPUs
        ({"cpu.max": "150000 100000\n"}, 64, 1),  # fractional quota rounds down
        ({"cpu.max": "50000 100000\n"}, 64, 1),  # never below one
        ({"cpu.max": "800000 100000\n"}, 4, 4),  # affinity lower than quota
        ({"cpu.max": "garbage\n"}, 64, 64),  # unreadable quota is ignored
        ({"cpu.max": "200000 0\n"}, 64, 64),  # a zero period is unreadable too
        ({"cpu/cpu.cfs_quota_us": "300000\n", "cpu/cpu.cfs_period_us": "100000\n"}, 64, 3),  # v1
        ({"cpu/cpu.cfs_quota_us": "-1\n", "cpu/cpu.cfs_period_us": "100000\n"}, 64, 64),  # v1, unlimited
        # Not namespaced: this process's own cgroup, where a parent's quota binds.
        ({"proc": "0::/pods/job\n", "pods/cpu.max": "300000 100000\n",
          "pods/job/cpu.max": "max 100000\n", "cpu.max": "max 100000\n"}, 64, 3),
        ({"proc": "0::/pods/job\n", "pods/job/cpu.max": "200000 100000\n"}, 64, 2),
        # Quotas on both levels: the tighter one binds, wherever it sits.
        ({"proc": "0::/pods/job\n", "pods/cpu.max": "300000 100000\n",
          "pods/job/cpu.max": "400000 100000\n"}, 64, 3),
    ],
)
def test_available_cpus_takes_the_lowest_of_quota_and_affinity(
    tmp_path, monkeypatch, files, affinity, expected
):
    import os

    from rosetta.config import available_cpus

    monkeypatch.setattr(os, "process_cpu_count", lambda: affinity)
    root = _cgroup(tmp_path / "cgroup", {k: v for k, v in files.items() if k != "proc"})
    proc = tmp_path / "proc-self-cgroup"
    if "proc" in files:
        proc.write_text(files["proc"])
    assert available_cpus(root, proc) == expected


def test_two_cpu_quota_bounds_the_default_not_an_explicit_count(tmp_path, monkeypatch):
    """The operator may oversubscribe a network-bound ingest."""
    import multiprocessing
    import os

    from rosetta import config
    from rosetta.ingest.run_ingest import resolve_workers

    monkeypatch.setattr(config, "_CGROUP_ROOT", _cgroup(tmp_path, {"cpu.max": "200000 100000\n"}))
    monkeypatch.setattr(config, "_PROC_CGROUP", tmp_path / "absent")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 64)
    monkeypatch.delenv("INGEST_WORKERS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.ingest_workers == 1
    assert resolve_workers(None, settings) == 1
    monkeypatch.setattr(multiprocessing, "cpu_count", lambda: 64)  # the node
    monkeypatch.setenv("INGEST_WORKERS", "8")
    assert resolve_workers(None, Settings(_env_file=None)) == 8


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("0", False), ("true", True)])
def test_followup_anchor_is_on_by_default_and_one_env_line_toggles_it(monkeypatch, raw, expected):
    assert Settings(_env_file=None).chat_followup_anchor_enabled is True
    monkeypatch.setenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", raw)
    assert Settings(_env_file=None).chat_followup_anchor_enabled is expected


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("0", False), ("true", True)])
def test_coding_mode_is_on_by_default_and_one_env_line_turns_it_off(monkeypatch, raw, expected):
    assert Settings(_env_file=None).answer_coding_mode_enabled is True
    monkeypatch.setenv("ANSWER_CODING_MODE_ENABLED", raw)
    assert Settings(_env_file=None).answer_coding_mode_enabled is expected


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("1", True), ("false", False)])
def test_spl_mode_is_off_by_default_and_one_env_line_toggles_it(monkeypatch, raw, expected):
    assert Settings(_env_file=None).answer_spl_mode_enabled is False
    monkeypatch.setenv("ANSWER_SPL_MODE_ENABLED", raw)
    assert Settings(_env_file=None).answer_spl_mode_enabled is expected


def test_chat_images_are_off_by_default_and_one_env_line_turns_them_on(monkeypatch):
    assert Settings(_env_file=None).chat_images_enabled is False
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "true")
    assert Settings(_env_file=None).chat_images_enabled is True
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "false")
    assert Settings(_env_file=None).chat_images_enabled is False


@pytest.mark.parametrize(("raw", "accepted"), [
    ("255", False), ("256", True), ("6144", True), ("65536", True), ("65537", False), ("0", False)])
def test_image_token_reserve_bounds_match_the_operator_key(monkeypatch, raw, accepted):
    """256..65536, the bounds the mapper and the chart schema use."""
    monkeypatch.setenv("LLM_IMAGE_TOKEN_RESERVE", raw)
    if accepted:
        assert Settings(_env_file=None).llm_image_token_reserve == int(raw)
    else:
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.parametrize(("raw", "accepted"), [("131072", True), ("131073", False)])
def test_answer_output_ceiling_tops_at_the_largest_cap_the_reserves_send(monkeypatch, raw, accepted):
    """65536 + 65536: the largest max_tokens the two reserves can already send; the operator
    range lies inside this one."""
    monkeypatch.setenv("LLM_ANSWER_OUTPUT_CEILING", raw)
    if accepted:
        assert Settings(_env_file=None).llm_answer_output_ceiling == int(raw)
    else:
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.parametrize(("efforts", "default", "lowest"), [
    ("medium,high", "medium", "medium"),
    ("high,xhigh", "high", "high"),
    ("high", "high", "high"),
    ("xhigh,medium", "xhigh", "medium"),
])
def test_chat_images_start_with_any_offered_effort_list(monkeypatch, efforts, default, lowest):
    """The read takes the lowest offered effort, so there is no read effort to mismatch."""
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "true")
    monkeypatch.setenv("LLM_REASONING_EFFORTS", efforts)
    monkeypatch.setenv("LLM_REASONING_EFFORT_SIMPLE", default)
    monkeypatch.setenv("LLM_REASONING_EFFORT_COMPLEX", default)
    monkeypatch.setenv("CHAT_IMAGE_READ_EFFORT", "low")  # not a setting: ignored
    loaded = Settings(_env_file=None)
    assert loaded.chat_images_enabled is True
    assert loaded.reasoning_depth_effort("quick") == lowest
    assert not hasattr(loaded, "chat_image_read_effort")


@pytest.mark.parametrize("raw", ["", "png,bmp", "png,png", "svg"])
def test_chat_image_types_refuse_unknown_or_duplicate_entries(raw):
    with pytest.raises(ValueError, match="CHAT_IMAGE_TYPES must list distinct types"):
        Settings(_env_file=None, chat_image_types=raw)


@pytest.mark.parametrize("field,low,high", [
    ("identifier_lookups_max", 1, 64),
    ("identifier_lookups_concurrency", 1, 16),
    ("identifier_lookups_packed_excerpts", 1, 64),
])
def test_identifier_lookup_bounds_are_enforced(field, low, high):
    """No value means "no limit": every lookup bound starts at 1."""
    for value in (low, high):
        assert getattr(Settings(_env_file=None, **{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})
    for bad in (0.0, -1.0, 60.1, float("inf")):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, identifier_lookups_budget_s=bad)


def test_the_query_instruction_owns_the_dense_query_prefix():
    """Set alone it fills the prefix's form; beside a different explicit prefix neither could win."""
    told = Settings(_env_file=None, dense_query_instruction="Find the manual section")
    assert told.dense_query_prefix == "Instruct: Find the manual section\nQuery: "
    with pytest.raises(ValidationError, match="DENSE_QUERY_INSTRUCTION and DENSE_QUERY_PREFIX cannot both be set"):
        Settings(_env_file=None, dense_query_instruction="Find the manual section", dense_query_prefix="Q: ")


@pytest.mark.parametrize("bad_budget", [0.0, -1.0, 900.1])
def test_research_stage_budget_bounds(bad_budget):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, research_stage_budget_s=bad_budget)


def test_research_mode_requires_request_deadline_and_strict_overrun_margin():
    """ADR-0013 D4."""
    assert Settings(_env_file=None).research_mode_enabled is False
    with pytest.raises(ValidationError, match="REQUEST_DEADLINE_S"):
        Settings(_env_file=None, research_mode_enabled=True, request_deadline_s=0.0)

    # Default overrun without rerank: embed 60 s + qdrant 30 s = 90 s; budget 30 + 90 = 120 s
    # must fail (strictly below).
    with pytest.raises(ValidationError, match="RESEARCH_STAGE_BUDGET_S"):
        Settings(
            _env_file=None,
            research_mode_enabled=True,
            research_stage_budget_s=30.0,
            request_deadline_s=120.0,
        )
    # Strictly below succeeds (and the supported 270s deployment deadline fits easily).
    ok = Settings(
        _env_file=None,
        research_mode_enabled=True,
        research_stage_budget_s=30.0,
        request_deadline_s=120.1,
    )
    assert ok.research_mode_enabled is True
    assert ok.research_search_overrun_s() == 90.0
    assert Settings(_env_file=None, research_mode_enabled=True, request_deadline_s=270.0).research_mode_enabled is True

    # Rerank enabled adds rerank_timeout_s (5s) -> overrun 95s; 30 + 95 = 125s must fail at 125.0.
    with pytest.raises(ValidationError, match="RESEARCH_STAGE_BUDGET_S"):
        Settings(
            _env_file=None,
            research_mode_enabled=True,
            rerank_enabled=True,
            research_stage_budget_s=30.0,
            request_deadline_s=125.0,
        )
    ok_rerank = Settings(
        _env_file=None,
        research_mode_enabled=True,
        rerank_enabled=True,
        research_stage_budget_s=30.0,
        request_deadline_s=125.1,
    )
    assert ok_rerank.research_search_overrun_s() == 95.0


def test_every_setting_is_classed_as_shaping_answers_or_not():
    """A new Setting, whatever its prefix or ending, fails here until answer_settings.py names it
    as shaping a live answer or not. No secret, address or path shapes one; every measured key of
    the agent does. Any other Setting does too, time limits, batches and queues included, unless it
    belongs to ingest, feedback, telemetry or health, or is one of the few named below."""
    fields = set(Settings.model_fields)
    assert unclassed_settings(fields) == []
    new = {"answer_new_key", "ingest_new_key", "new_budget_s", "new_timeout_ms", "new_url"}
    assert unclassed_settings(fields | new) == sorted(new)
    assert fields == ANSWER_SETTINGS | OTHER_SETTINGS and not ANSWER_SETTINGS & OTHER_SETTINGS
    outside = re.compile(r"_(key|secret|token|urls?|endpoint|dir|path)$")
    assert [name for name in ANSWER_SETTINGS if outside.search(name)] == []
    measured = {t.setting for t in TUNABLES if "agent" in t.pods and t.klass == "measured"}
    assert measured - ANSWER_SETTINGS == set()
    apart = re.compile(r"^(ingest|context|feedback|otel|health)_")
    assert {name for name in OTHER_SETTINGS if not outside.search(name) and not apart.search(name)} == {
        # only refuse
        "chat_image_max_bytes", "chat_image_max_count", "chat_image_max_pixels", "chat_image_types",
        # other routes, a start-up check, telemetry
        "evidence_max_bytes", "name_sweep_enabled", "name_sweep_max_chunks", "name_sweep_timeout_s",
        "tool_research_splunk_paced_check", "log_level", "metrics_enabled", "site_tool_author_groups",
        # whose key a model call carries
        "caller_model_keys_enabled", "department_key_groups",
        # the operator's name for the settings, and the other served models, whose answers have
        # their own digests; the settings themselves are in the digest
        "llm_model_id", "llm_models",
        # of the goals' worker, which is not the agent that answers
        "goals_keep_reads", "goals_model", "llm_goal_window_tokens", "llm_goal_compact_at_tokens",
        # ingest
        "qdrant_ingest_timeout_s", "qdrant_shard_number", "qdrant_replication_factor",
        "qdrant_write_consistency_factor", "batch_size", "dense_quantization",
        "contextual_embed_enabled"}


def test_the_settings_digest_follows_exactly_the_settings_that_shape_answers(monkeypatch):
    """The digest names values, not the order or the process that read them; a Setting classed
    out never moves it, and a default that changes does (it is a different configuration)."""
    plain = Settings(_env_file=None)
    digest = answer_settings_digest(plain)
    assert re.fullmatch(r"[0-9a-f]{12}", digest)
    assert answer_settings_digest(Settings(_env_file=None)) == digest
    # One request form has one digest, as the chart and a further model of the models file spell it.
    escaped = '{"b": 1, "a": "' + "\\" + 'u003c"}'
    empty, no_fields, one, same = (answer_settings_digest(Settings(_env_file=None, llm_extra_body=form))
                                   for form in ("", "{}", '{"a":"<","b":1}', escaped))
    assert empty == no_fields == digest and one == same != digest
    moved = {name for name in Settings.model_fields
             if answer_settings_digest(plain.model_copy(update={name: "another value"})) != digest}
    # Of the address of the site's tools it counts that there is one, and not which.
    assert moved == ANSWER_SETTINGS | {"site_tools_url"}
    here, there = (plain.model_copy(update={"site_tools_url": f"http://{host}:8080"}) for host in ("a", "b"))
    assert answer_settings_digest(here) == answer_settings_digest(there) and answer_settings_away_from_default(here) == ["SITE_TOOLS_URL"]
    # A site without a key of these has the digest that it had before there was one.
    with monkeypatch.context() as patch:
        patch.setattr(answer_settings, "ANSWER_SETTINGS", ANSWER_SETTINGS - answer_settings.WHILE_SET)
        assert answer_settings_digest(plain) == digest
    # A changed limit that is no Setting makes another configuration too.
    monkeypatch.setenv("LIMIT_READS_PLANNER_CHARS", "8000")
    assert answer_settings_digest(plain) != digest


@pytest.mark.parametrize("held", ["GROUP_STATEMENT_KEY", "PREVIOUS_GROUP_STATEMENT_KEY"])
@pytest.mark.parametrize("other", ["ZOWE_MCP_PIPE_SECRET", "TOOL_RESEARCH_ENTRY_SECRET"])
def test_a_group_statement_key_that_is_another_pipe_secret_stops_the_agent(monkeypatch, held, other):
    """One value with two uses would let one request pass as the other (docs/agent.md#user-groups)."""
    monkeypatch.setenv(held, "k" * 40)
    monkeypatch.setenv(other, "k" * 40 + " ")
    with pytest.raises(ValidationError, match="must not hold the value of another secret") as refused:
        Settings()
    assert "k" * 40 not in str(refused.value).split("input_value")[0]
